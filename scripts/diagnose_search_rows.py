#!/usr/bin/env python3
"""WS0 read-only discovery diagnostic.

Dumps the e-GP search-results rows for a keyword EXACTLY as the crawler sees them,
WITHOUT applying persistence, opening detail pages, or touching the database. It
reuses the production browser path (launch_real_chrome -> connect -> search) so the
dump faithfully reproduces what discovery scans, then reports, per row:

  - the raw cell texts and the detected results-table header row (to expose any
    column-index drift behind a stale status-column assumption);
  - whether the row passes the strict ``status_matches_target()`` row filter;
  - whether the more permissive ``is_invitation_stage_status()`` persistence rule
    would have accepted it (divergence = a project the row filter wrongly drops);
  - any ``SKIP_KEYWORDS_IN_PROJECT`` hit;
  - the final eligibility decision.

It also highlights any --expect project numbers (the known-missed ones) so we can
see precisely why each was dropped. See the unified plan:
``coding-logs/2026-06-14-11-33-19 Coding Log (discovery-completeness-unified-plan).md`` (WS0).

This is a DIAGNOSTIC, not product code. Read-only against e-GP.

CAVEAT: ordinary diagnostic mode requires an isolated browser profile and an
unoccupied CDP port (never use ``--attach`` against a warmed/production Chrome).
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import secrets
import stat
import sys
import time  # noqa: F401 - preserved for test monkeypatch compatibility
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from playwright.sync_api import sync_playwright

from egp_crawler_core.document_collection import (
    sanitize_failure_reason,
    sanitize_provenance_text,
)
from egp_crawler_core.profile_lock import acquire_profile_lock, release_profile_lock
from egp_worker import browser_discovery as bd
from egp_worker.browser_discovery import (
    BrowserDiscoverySettings,
    PaginationAdvanceResult,
    ParsedResultsPage,
)
from egp_crawler_core.invitation_rules import is_invitation_stage_status
from egp_shared_types.enums import DiscoveryPaginationOutcome
from egp_shared_types.exact_canary import ExactIngestionCanaryTarget


ORDINARY_REPORT_SCHEMA_VERSION = 2

_ORDINARY_ALLOWED_REASONS: frozenset[str] = frozenset(
    {
        "keyword_no_results",
        "next_control_absent",
        "next_control_disabled",
        "max_pages_reached",
        "next_control_hidden",
        "next_click_failed",
        "page_change_timeout",
        "unexpected_no_results",
        "site_error",
        "pagination_incomplete_vs_found_count",
        "pagination_terminal_missing",
        "page_sequence_not_contiguous",
        "max_pages_before_cap",
        "cdp_port_occupied",
        "profile_locked",
        "chrome_launch_failed",
        "browser_start_failed",
        "navigation_timeout",
        "diagnostic_failed",
        "browser_close_failed",
        "playwright_stop_failed",
        "chrome_terminate_failed",
        "chrome_still_alive",
        "owned_page_close_failed",
        "profile_unlock_failed",
        *(reason.value for reason in bd.SearchFailureReason),
    }
)


KNOWN_MISSED_DEFAULT = [
    "69059071027",
    "69049396882",
    "69029301629",
    "69039582244",
    "68119364483",
]


def _read_exact_canary_target(target_file: Path) -> ExactIngestionCanaryTarget:
    """Read one private regular-canary target through a verified descriptor."""

    fd = -1
    try:
        if target_file.is_symlink():
            raise ValueError("target_file_symlink")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(os.fspath(target_file), flags)
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("target_file_not_regular")
        if metadata.st_uid != os.geteuid():
            raise ValueError("target_file_owner_invalid")
        if stat.S_IMODE(metadata.st_mode) != 0o600:
            raise ValueError("target_file_permissions_invalid")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            try:
                payload = json.load(handle)
            except (OSError, UnicodeError, json.JSONDecodeError):
                raise ValueError("target_file_json_invalid") from None
    except ValueError:
        raise
    except OSError:
        raise ValueError("target_file_not_private") from None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    try:
        return ExactIngestionCanaryTarget.from_mapping(payload)
    except (TypeError, ValueError):
        raise ValueError("target_file_schema_invalid") from None


def _safe_text(element) -> str:
    try:
        return re.sub(r"\s+", " ", (element.inner_text() or "")).strip()
    except Exception:
        return ""


def _build_settings(args: argparse.Namespace) -> BrowserDiscoverySettings:
    profile_dir = (
        args.profile_dir
        or os.environ.get("EGP_BROWSER_PERSISTENT_PROFILE_DIR")
        or os.environ.get("EGP_BROWSER_PROFILE_DIR")
    )
    if not profile_dir:
        raise SystemExit(
            "No browser profile dir. Pass --profile-dir or set "
            "EGP_BROWSER_PERSISTENT_PROFILE_DIR (run via scripts/run_remote_crawl.sh diagnose)."
        )
    # NOTE: BrowserDiscoverySettings is slots=True, so reading the class attribute
    # returns a slot descriptor, not the default. Use the literal default instead.
    chrome_path = (
        args.chrome_path
        or os.environ.get("EGP_CHROME_PATH")
        or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    )
    cdp_port = int(
        args.cdp_port
        or os.environ.get("EGP_BROWSER_WARMUP_CDP_PORT")
        or os.environ.get("EGP_CDP_PORT")
        or 9320
    )
    return BrowserDiscoverySettings(
        chrome_path=chrome_path,
        cdp_port=cdp_port,
        browser_profile_dir=Path(profile_dir).expanduser(),
        max_pages_per_keyword=int(args.max_pages),
        proxy_server=(os.environ.get("EGP_BROWSER_PROXY_SERVER", "").strip() or None),
        use_xvfb=str(os.environ.get("EGP_BROWSER_USE_XVFB", "")).strip().lower()
        in {"1", "true", "yes", "on"},
    )


def _parsed_page(page_or_snapshot) -> ParsedResultsPage:
    if isinstance(page_or_snapshot, ParsedResultsPage):
        return page_or_snapshot
    return bd.parse_results_page(page_or_snapshot)


def _dump_headers(page_or_snapshot) -> list[str]:
    return [
        sanitize_provenance_text(header, maximum=120)
        for header in _parsed_page(page_or_snapshot).headers
    ]


def _dump_rows(page_or_snapshot) -> list[dict]:
    parsed = _parsed_page(page_or_snapshot)
    out: list[dict] = []
    for row in parsed.rows:
        cell_texts = [sanitize_provenance_text(c, maximum=240) for c in row.cell_texts]
        status_text = sanitize_provenance_text(row.source_status_text, maximum=160)
        project_name = sanitize_provenance_text(row.project_name, maximum=240)
        organization = sanitize_provenance_text(row.organization_name, maximum=200)
        project_number = sanitize_provenance_text(row.project_number or "", maximum=40)
        full_text = sanitize_provenance_text(" ".join(cell_texts), maximum=400)
        passes_status = bd.status_matches_target(status_text) if status_text else False
        persist_ok = is_invitation_stage_status(status_text)
        skip_hit = row.skip_keyword_hit
        out.append(
            {
                "cell_count": len(cell_texts),
                "cells": cell_texts,
                # Retain the historical report key for ordinary diagnostics;
                # its value now comes from the shared named-column parser.
                "status_cell_idx4": status_text,
                "status_text": status_text,
                "organization": organization,
                "project_name": project_name,
                "project_number": project_number,
                "row_passes_status_filter": passes_status,
                "would_persist_invitation_rule": persist_ok,
                "status_filter_vs_persist_divergence": bool(
                    persist_ok and not passes_status
                ),
                "skip_keyword_hit": skip_hit,
                "eligible": bool(passes_status and not skip_hit),
                "full_text_sample": full_text,
            }
        )
    return out


def _results_found_count(page) -> str | None:
    """e-GP renders 'จำนวนโครงการที่พบ : N' — the ground-truth result count."""
    try:
        body = page.inner_text("body")
    except Exception:
        return None
    match = re.search(r"จำนวนโครงการที่พบ\s*:?\s*([0-9,]+)", body)
    return match.group(1) if match else None


def _parse_found_count_int(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(str(value).replace(",", "").strip())
    except ValueError:
        return None


def _dump_all_tables(page) -> list[dict]:
    """Summarize EVERY <table> structurally without dumping unrelated raw cell contents."""
    out: list[dict] = []
    try:
        tables = page.query_selector_all("table")
    except Exception:
        tables = []
    for idx, table in enumerate(tables):
        try:
            ths = [
                sanitize_provenance_text(_safe_text(th), maximum=80)
                for th in table.query_selector_all("th")
            ]
        except Exception:
            ths = []
        try:
            body_rows = table.query_selector_all("tbody tr")
        except Exception:
            body_rows = []
        try:
            matches = bool(bd._table_matches_results_headers(table))
        except Exception:
            matches = False
        out.append(
            {
                "table_index": idx,
                "matches_results_headers": matches,
                "tbody_row_count": len(body_rows),
                "header_ths": ths,
            }
        )
    return out


def _advance_page(
    page,
    settings: BrowserDiscoverySettings,
    *,
    page_num: int,
    expected_scope: str | None = None,
) -> PaginationAdvanceResult:
    """Advance using the production typed pagination state machine."""
    if expected_scope is not None and bd._callable_accepts_argument(
        bd.advance_results_page, "expected_scope"
    ):
        return bd.advance_results_page(
            page, settings, page_num=page_num, expected_scope=expected_scope
        )
    return bd.advance_results_page(page, settings, page_num=page_num)


OBSERVATION_MAX_PAGES = 15

_OBSERVATION_OUTCOME_ERRORS = {
    DiscoveryPaginationOutcome.KEYWORD_NO_RESULTS: "keyword_no_results",
    DiscoveryPaginationOutcome.NEXT_CONTROL_HIDDEN: "pagination_control_hidden",
    DiscoveryPaginationOutcome.NEXT_CLICK_FAILED: "pagination_next_click_failed",
    DiscoveryPaginationOutcome.PAGE_CHANGE_TIMEOUT: "pagination_page_change_timeout",
    DiscoveryPaginationOutcome.UNEXPECTED_NO_RESULTS: "pagination_unexpected_no_results",
    DiscoveryPaginationOutcome.SITE_ERROR: "pagination_site_error",
}


def _write_observation_receipt(
    path: str,
    *,
    release_sha: str,
    target_fingerprint: str,
    status: str,
    checks: dict[str, object],
    errors: list[str],
) -> None:
    """Write only the bounded, identifier-free observation contract."""
    receipt = {
        "schema_version": 1,
        "stage": "observation",
        "status": status,
        "release_sha": release_sha,
        "observed_at": datetime.datetime.now(datetime.UTC).isoformat(),
        "checks": checks,
        "errors": list(dict.fromkeys(errors)),
        "target_fingerprint": target_fingerprint,
    }
    receipt_path = Path(path)
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _observation_checks(
    *,
    browser_started: bool,
    eligible_invitation_page: int | None,
    keyword_exact: bool,
    page_sequence: list[int],
    terminal_outcome: DiscoveryPaginationOutcome | None,
) -> dict[str, object]:
    return {
        "browser_started": browser_started,
        "eligible_invitation_page": eligible_invitation_page,
        "keyword_exact": keyword_exact,
        "max_pages_per_keyword": OBSERVATION_MAX_PAGES,
        "page_sequence": list(page_sequence),
        "persistence_disabled": True,
        "shared_parser": bool(page_sequence),
        "terminal_outcome": terminal_outcome.value if terminal_outcome else None,
    }


def _run_observation_canary(
    args: argparse.Namespace,
    *,
    release_sha: str,
    target: ExactIngestionCanaryTarget,
) -> int:
    """Run the identifier-free browser observation and emit its receipt."""
    settings: BrowserDiscoverySettings | None = None
    page_sequence: list[int] = []
    eligible_invitation_page: int | None = None
    terminal_outcome: DiscoveryPaginationOutcome | None = None
    browser_started = False
    keyword = target.keyword
    keyword_exact = keyword == keyword.strip()
    errors: list[str] = []
    pw = browser = chrome_proc = None
    profile_lock = None

    def _observe() -> bool:
        nonlocal \
            browser_started, \
            browser, \
            chrome_proc, \
            eligible_invitation_page, \
            page_sequence
        nonlocal profile_lock, pw, settings, terminal_outcome

        try:
            settings = _build_settings(args)
        except SystemExit:
            errors.append("browser_start_failed")
            return False
        try:
            profile_lock = acquire_profile_lock(settings.browser_profile_dir)
        except Exception:
            errors.append("profile_locked")
            return False
        # Observation must always launch a fresh, real Chrome session. Argument
        # validation rejects --attach before this function is reached.
        try:
            chrome_proc = bd.launch_real_chrome(settings, clear_singleton_locks=True)
            pw = sync_playwright().start()
            browser, page = bd.connect_playwright_to_chrome(pw, settings)
            browser_started = True
        except Exception:
            errors.append("browser_start_failed")
            return False

        bd._goto_with_recovery(page, bd.MAIN_PAGE_URL, settings)
        if not bd.wait_for_cloudflare_or_operator(page, settings):
            errors.append("browser_navigation_failed")
            return False
        bd._goto_with_recovery(page, bd.SEARCH_URL, settings)
        if not bd.wait_for_cloudflare_or_operator(
            page, settings, require_search_controls=True
        ):
            errors.append("browser_navigation_failed")
            return False

        bd.search_keyword(page, keyword, settings)
        if bd.is_no_results_page(page):
            errors.append("keyword_no_results")
            return False

        page_num = 1
        while page_num <= settings.max_pages_per_keyword:
            parsed = bd.parse_results_page(page)
            page_sequence.append(page_num)
            for row in parsed.rows:
                if (
                    page_num >= 2
                    and row.status_eligible
                    and is_invitation_stage_status(row.source_status_text)
                    and eligible_invitation_page is None
                ):
                    eligible_invitation_page = page_num

            advance = bd.advance_results_page(page, settings, page_num=page_num)
            terminal_outcome = advance.outcome
            if advance.outcome is DiscoveryPaginationOutcome.ADVANCED:
                if advance.next_page_num != page_num + 1:
                    errors.append("page_sequence_not_contiguous")
                    return False
                page_num = advance.next_page_num
                terminal_outcome = None
                continue
            break

        if terminal_outcome is None:
            errors.append("pagination_terminal_missing")
            return False
        if terminal_outcome in _OBSERVATION_OUTCOME_ERRORS:
            errors.append(_OBSERVATION_OUTCOME_ERRORS[terminal_outcome])
            return False
        if terminal_outcome is DiscoveryPaginationOutcome.MAX_PAGES_REACHED:
            if page_sequence[-1] != OBSERVATION_MAX_PAGES:
                errors.append("max_pages_before_pinned_cap")
                return False
        elif terminal_outcome not in {
            DiscoveryPaginationOutcome.NEXT_CONTROL_ABSENT,
            DiscoveryPaginationOutcome.NEXT_CONTROL_DISABLED,
        }:
            errors.append("pagination_outcome_invalid")
            return False

        if page_sequence != list(range(1, page_sequence[-1] + 1)):
            errors.append("page_sequence_not_contiguous")
            return False
        if page_sequence[-1] < 5:
            errors.append("page_sequence_incomplete")
            return False
        if eligible_invitation_page is None:
            errors.append("eligible_invitation_page_missing")
            return False
        return True

    success = False
    try:
        success = _observe()
    except Exception:
        errors.append("observation_failed")
    finally:
        try:
            bd.safe_shutdown(browser=browser, pw=pw, chrome_proc=chrome_proc)
        except Exception:
            errors.append("browser_shutdown_failed")
            success = False
        if profile_lock is not None:
            try:
                release_profile_lock(profile_lock)
            except Exception:
                errors.append("profile_unlock_failed")
                success = False
        checks = _observation_checks(
            browser_started=browser_started,
            eligible_invitation_page=eligible_invitation_page,
            keyword_exact=keyword_exact,
            page_sequence=page_sequence,
            terminal_outcome=terminal_outcome,
        )
        _write_observation_receipt(
            args.receipt,
            release_sha=release_sha,
            target_fingerprint=target.canonical_digest(),
            status="accepted" if not errors else "rejected",
            checks=checks,
            errors=errors,
        )
    return 0 if success and not errors else 1


def _normalize_ordinary_reason(raw_reason: str | None) -> str:
    candidate = str(raw_reason or "").strip()
    if candidate in _ORDINARY_ALLOWED_REASONS:
        return candidate
    sanitized = sanitize_failure_reason(candidate)
    if sanitized in _ORDINARY_ALLOWED_REASONS:
        return sanitized
    return "diagnostic_failed"


def _write_private_json_atomic(out_dir: Path, payload: Mapping[str, object]) -> Path:
    """Write a private ``0o600`` JSON report atomically to a unique filename."""
    if out_dir.is_symlink():
        raise OSError("refusing to write diagnostic report into symlinked out_dir")
    if out_dir.exists():
        dir_stat = os.lstat(out_dir)
        if not stat.S_ISDIR(dir_stat.st_mode) or stat.S_ISLNK(dir_stat.st_mode):
            raise OSError("out_dir is not a real directory")
    else:
        out_dir.mkdir(parents=True, exist_ok=True)
        if out_dir.is_symlink():
            raise OSError("refusing to write diagnostic report into symlinked out_dir")

    encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d-%H%M%S-%f")
    nonce = secrets.token_hex(4)
    final_path = out_dir / f"search_rows_{stamp}_{nonce}.json"
    tmp_path = out_dir / f".search_rows_{stamp}_{nonce}.tmp"

    if final_path.is_symlink() or final_path.exists():
        raise FileExistsError(
            f"refusing to overwrite existing report {final_path.name}"
        )

    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(os.fspath(tmp_path), open_flags, 0o600)
        os.fchmod(fd, 0o600)
        view = memoryview(encoded)
        total_written = 0
        while total_written < len(view):
            written = os.write(fd, view[total_written:])
            if written <= 0:
                raise OSError("short write while publishing diagnostic report")
            total_written += written
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_path, final_path)
        meta = os.lstat(final_path)
        if not stat.S_ISREG(meta.st_mode) or stat.S_IMODE(meta.st_mode) != 0o600:
            raise OSError("published diagnostic report failed private mode check")
        return final_path
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if tmp_path.exists() or tmp_path.is_symlink():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _run_ordinary_diagnostic(args: argparse.Namespace) -> int:
    """Run an isolated, truthful ordinary read-only diagnostic."""
    settings = _build_settings(args)
    out_dir = Path(args.out_dir)
    entry_strategy = args.entry_strategy or bd.EntryStrategy.DIRECT_ANNOUNCEMENT.value
    declared_scope = {
        "keyword": str(args.keyword),
        "max_pages": int(args.max_pages),
        "entry_strategy": entry_strategy,
        "year": str(args.year).strip() if args.year is not None else None,
    }
    observed_scope: dict[str, object] = {
        "observed_keyword": "",
        "requested_year": declared_scope["year"],
        "observed_year": None,
        "year_filter_status": (
            "unavailable" if declared_scope["year"] is not None else "not_requested"
        ),
        "url_host_path": "",
    }
    report: dict[str, object] = {
        "schema_version": ORDINARY_REPORT_SCHEMA_VERSION,
        "report_kind": "ordinary_diagnostic",
        "outcome": "failed",
        "reason": "diagnostic_failed",
        "coverage": "unavailable",
        "declared_scope": declared_scope,
        "observed_scope": observed_scope,
        "keyword": str(args.keyword),
        "max_pages": int(args.max_pages),
        "cdp_port": settings.cdp_port,
        "page_sequence": [],
        "terminal_pagination_reason": None,
        "cleanup_errors": [],
        "pages": [],
        "status_buckets": {},
        "totals": {},
        "expected_lookup": {},
        "error": None,
    }
    status_counter: Counter[str] = Counter()
    all_rows: list[dict] = []
    page_sequence: list[int] = []
    outcome = "failed"
    reason = "diagnostic_failed"
    coverage = "unavailable"
    terminal_pagination_reason: str | None = None
    error_text: str | None = None
    cleanup_errors: list[str] = []

    pw = browser = chrome_proc = None
    profile_lock = None
    uninstall_fence = None
    owned_pages: list[object] = []
    owns_process_group = False

    def _apply_scope(scope_obj: object | None) -> None:
        if scope_obj is None:
            return
        raw_obs_year = getattr(scope_obj, "observed_year", None)
        safe_obs_year = (
            sanitize_provenance_text(raw_obs_year, maximum=32) or None
            if raw_obs_year is not None
            else None
        )
        observed_scope.update(
            {
                "observed_keyword": sanitize_provenance_text(
                    getattr(scope_obj, "observed_keyword", ""), maximum=200
                ),
                "requested_year": getattr(scope_obj, "requested_year", None),
                "observed_year": safe_obs_year,
                "year_filter_status": str(
                    getattr(scope_obj, "year_filter_status", "not_requested")
                ),
                "url_host_path": bd.sanitize_url_host_path(
                    getattr(scope_obj, "url_host_path", "")
                ),
            }
        )

    try:
        if bd.wait_for_local_tcp_listen(
            "127.0.0.1", settings.cdp_port, timeout_seconds=0.05
        ):
            reason = "cdp_port_occupied"
            error_text = f"cdp_port_occupied:{settings.cdp_port}"
        else:
            try:
                profile_lock = acquire_profile_lock(settings.browser_profile_dir)
            except Exception:
                reason = "profile_locked"
                error_text = "profile_locked"

        if error_text is None:
            try:
                launch_kwargs: dict[str, object] = {"clear_singleton_locks": False}
                if bd._callable_accepts_argument(
                    bd.launch_real_chrome, "start_new_session"
                ):
                    launch_kwargs["start_new_session"] = True
                    owns_process_group = True
                if bd._callable_accepts_argument(
                    bd.launch_real_chrome, "verify_port_free"
                ):
                    launch_kwargs["verify_port_free"] = True
                chrome_proc = bd.launch_real_chrome(settings, **launch_kwargs)
            except Exception as exc:
                msg = sanitize_provenance_text(str(exc), maximum=200)
                if "cdp_port_occupied" in msg:
                    reason = "cdp_port_occupied"
                    error_text = "cdp_port_occupied"
                else:
                    reason = "chrome_launch_failed"
                    error_text = f"chrome_launch_failed: {msg}"

        if error_text is None and chrome_proc is not None:
            poll_fn = getattr(chrome_proc, "poll", None)
            if callable(poll_fn) and poll_fn() is not None:
                reason = "chrome_launch_failed"
                error_text = "chrome_process_exited_before_cdp_connect"

        if error_text is None:
            try:
                pw = sync_playwright().start()
                browser, page = bd.connect_playwright_to_chrome(pw, settings)
                uninstall_fence = bd.install_allowed_navigation_fence(page)
            except Exception as exc:
                reason = "browser_start_failed"
                error_text = sanitize_provenance_text(
                    f"{type(exc).__name__}: {exc}", maximum=240
                )

        if error_text is None:
            nav_result = bd.navigate_to_procurement_search(
                page,
                settings,
                strategy=entry_strategy,
                expected_year=declared_scope["year"],
                requested_keyword=str(args.keyword),
            )
            active_page = nav_result.active_page
            if nav_result.opened_popup is not None:
                owned_pages.append(nav_result.opened_popup)
            _apply_scope(nav_result.observed_scope)

            verified = bd.search_keyword(
                active_page,
                args.keyword,
                settings,
                expected_year=declared_scope["year"],
            )
            _apply_scope(getattr(verified, "scope", None))

            is_empty = (
                verified is not None
                and getattr(verified, "state", None) == "no_results"
            ) or bd.is_no_results_page(active_page)
            if is_empty:
                outcome = "success"
                reason = "keyword_no_results"
                coverage = "complete"
                terminal_pagination_reason = "keyword_no_results"
                error_text = None
                print(
                    f"[diagnose] verified no results for "
                    f"{sanitize_provenance_text(args.keyword, maximum=120)!r}",
                    flush=True,
                )
            else:
                page_num = 1
                first_found_count_int: int | None = None
                loop_terminated_explicitly = False
                while page_num <= args.max_pages:
                    if bd.parse_results_page is bd._DEFAULT_PARSE_RESULTS_PAGE:
                        _, parsed = bd._parse_results_page_strict(active_page)
                    else:
                        parsed = bd.parse_results_page(active_page)
                    if not parsed.headers or not parsed.rows:
                        raise bd.SearchPageStateError(
                            f"results page {page_num} missing headers or rows",
                            reason=bd.SearchFailureReason.RESULTS_SCHEMA_MISMATCH,
                            stage=bd.SearchStage.RESULTS,
                        )
                    headers = _dump_headers(parsed) if page_num == 1 else None
                    rows = _dump_rows(parsed)
                    all_tables = _dump_all_tables(active_page)
                    found_count = _results_found_count(active_page)
                    if page_num == 1:
                        first_found_count_int = _parse_found_count_int(found_count)
                    all_rows.extend(rows)
                    eligible = sum(1 for r in rows if r["eligible"])
                    divergent = sum(
                        1 for r in rows if r["status_filter_vs_persist_divergence"]
                    )
                    for r in rows:
                        status_counter[r["status_cell_idx4"] or "<empty>"] += 1
                    page_entry: dict[str, object] = {
                        "page_num": page_num,
                        "egp_results_found_count": found_count,
                        "matched_table_row_count": len(rows),
                        "eligible_count": eligible,
                        "divergent_count": divergent,
                        "all_tables": all_tables,
                        "rows": rows,
                    }
                    if headers is not None:
                        page_entry["detected_headers"] = headers
                    report["pages"].append(page_entry)
                    page_sequence.append(page_num)
                    tables_brief = " ".join(
                        f"t{t['table_index']}:{t['tbody_row_count']}r"
                        f"{'*' if t['matches_results_headers'] else ''}"
                        for t in all_tables
                    )
                    print(
                        f"[diagnose] page {page_num}: egp_found={found_count} "
                        f"matched_table_rows={len(rows)} eligible={eligible} "
                        f"divergent={divergent} | tables[{tables_brief}] (*=matched)",
                        flush=True,
                    )
                    advance = _advance_page(
                        active_page,
                        settings,
                        page_num=page_num,
                        expected_scope=str(args.keyword),
                    )
                    page_entry["pagination_outcome"] = advance.outcome.value
                    terminal_pagination_reason = advance.outcome.value
                    if advance.outcome is DiscoveryPaginationOutcome.ADVANCED:
                        if advance.next_page_num != page_num + 1:
                            outcome = "partial"
                            coverage = "incomplete"
                            reason = "page_sequence_not_contiguous"
                            error_text = (
                                f"page_sequence_not_contiguous: expected {page_num + 1}, "
                                f"got {advance.next_page_num}"
                            )
                            loop_terminated_explicitly = True
                            break
                        page_num = advance.next_page_num
                        terminal_pagination_reason = None
                        continue
                    loop_terminated_explicitly = True
                    if advance.outcome is DiscoveryPaginationOutcome.MAX_PAGES_REACHED:
                        if page_num < args.max_pages:
                            outcome = "partial"
                            coverage = "incomplete"
                            reason = "max_pages_before_cap"
                            error_text = (
                                f"max_pages_before_cap: stopped at page {page_num} "
                                f"before max_pages={args.max_pages}"
                            )
                        else:
                            outcome = "success"
                            coverage = "bounded"
                            reason = "max_pages_reached"
                            error_text = None
                        break
                    if advance.outcome in {
                        DiscoveryPaginationOutcome.NEXT_CONTROL_ABSENT,
                        DiscoveryPaginationOutcome.NEXT_CONTROL_DISABLED,
                    }:
                        if (
                            first_found_count_int is not None
                            and first_found_count_int > len(all_rows)
                        ):
                            outcome = "partial"
                            coverage = "incomplete"
                            reason = "pagination_incomplete_vs_found_count"
                            error_text = (
                                f"pagination_incomplete_vs_found_count: "
                                f"found={first_found_count_int} scanned={len(all_rows)}"
                            )
                        else:
                            outcome = "success"
                            coverage = "complete"
                            reason = advance.outcome.value
                            error_text = None
                        break
                    outcome = "partial" if page_sequence else "failed"
                    coverage = "incomplete" if page_sequence else "unavailable"
                    reason = advance.outcome.value
                    error_text = advance.outcome.value
                    break

                if not loop_terminated_explicitly or (
                    outcome == "success"
                    and (
                        terminal_pagination_reason is None
                        or terminal_pagination_reason
                        == DiscoveryPaginationOutcome.ADVANCED.value
                    )
                ):
                    outcome = "partial" if page_sequence else "failed"
                    coverage = "incomplete" if page_sequence else "unavailable"
                    reason = "pagination_terminal_missing"
                    error_text = "pagination_terminal_missing"
                if (
                    outcome == "success"
                    and page_sequence
                    and page_sequence != list(range(1, len(page_sequence) + 1))
                ):
                    outcome = "partial"
                    coverage = "incomplete"
                    reason = "page_sequence_not_contiguous"
                    error_text = "page_sequence_not_contiguous"
    except bd.SearchPageStateError as exc:
        outcome = "partial" if page_sequence else "failed"
        coverage = "incomplete" if page_sequence else "unavailable"
        reason = _normalize_ordinary_reason(exc.reason.value)
        error_text = sanitize_provenance_text(str(exc), maximum=240)
        print(f"[diagnose] ERROR ({reason}): {error_text}", flush=True)
    except TimeoutError as exc:
        outcome = "partial" if page_sequence else "failed"
        coverage = "incomplete" if page_sequence else "unavailable"
        reason = "navigation_timeout"
        error_text = sanitize_provenance_text(
            f"{type(exc).__name__}: {exc}", maximum=240
        )
        print(f"[diagnose] ERROR ({reason}): {error_text}", flush=True)
    except Exception as exc:
        outcome = "partial" if page_sequence else "failed"
        coverage = "incomplete" if page_sequence else "unavailable"
        reason = "diagnostic_failed"
        error_text = sanitize_provenance_text(
            f"{type(exc).__name__}: {exc}", maximum=240
        )
        print(f"[diagnose] ERROR ({reason}): {error_text}", flush=True)
    finally:
        if uninstall_fence is not None:
            try:
                uninstall_fence()
            except Exception:
                pass
        if (
            browser is not None
            or pw is not None
            or chrome_proc is not None
            or owned_pages
        ):
            try:
                cleanup_errors.extend(
                    bd.close_owned_browser_session(
                        browser=browser,
                        pw=pw,
                        chrome_proc=chrome_proc,
                        owned_pages=owned_pages,
                        owns_process_group=owns_process_group,
                    )
                )
            except Exception:
                cleanup_errors.append("chrome_terminate_failed")
        if profile_lock is not None:
            try:
                release_profile_lock(profile_lock)
            except Exception:
                cleanup_errors.append("profile_unlock_failed")

    cleanup_errors = list(dict.fromkeys(cleanup_errors))
    if cleanup_errors:
        outcome = "failed"
        if reason in {
            "keyword_no_results",
            "next_control_absent",
            "next_control_disabled",
            "max_pages_reached",
        }:
            reason = _normalize_ordinary_reason(cleanup_errors[0])
        if error_text is None:
            error_text = ",".join(cleanup_errors)

    report["outcome"] = outcome
    report["reason"] = _normalize_ordinary_reason(reason)
    report["coverage"] = coverage
    report["page_sequence"] = list(page_sequence)
    report["terminal_pagination_reason"] = terminal_pagination_reason
    report["cleanup_errors"] = cleanup_errors
    report["error"] = (
        sanitize_provenance_text(error_text, maximum=240)
        if error_text is not None
        else None
    )
    report["status_buckets"] = dict(status_counter.most_common())
    report["totals"] = {
        "rows_scanned": len(all_rows),
        "eligible": sum(1 for r in all_rows if r["eligible"]),
        "divergent_row_drops": sum(
            1 for r in all_rows if r["status_filter_vs_persist_divergence"]
        ),
        "skip_keyword_hits": sum(1 for r in all_rows if r["skip_keyword_hit"]),
    }
    for num in args.expect:
        match = next(
            (
                r
                for r in all_rows
                if r["project_number"] == num
                or num in " ".join(r["cells"])
                or num in r["full_text_sample"]
            ),
            None,
        )
        report["expected_lookup"][num] = (
            {
                "found_in_scan": True,
                "status_cell_idx4": match["status_cell_idx4"],
                "row_passes_status_filter": match["row_passes_status_filter"],
                "would_persist_invitation_rule": match["would_persist_invitation_rule"],
                "skip_keyword_hit": match["skip_keyword_hit"],
                "eligible": match["eligible"],
            }
            if match
            else {"found_in_scan": False}
        )

    try:
        out_path = _write_private_json_atomic(out_dir, report)
    except Exception as exc:
        safe_pub_err = sanitize_provenance_text(
            f"{type(exc).__name__}: {exc}", maximum=200
        )
        print(
            f"[diagnose] ERROR: failed to publish private report: {safe_pub_err}",
            file=sys.stderr,
            flush=True,
        )
        return 1

    print("\n=== SUMMARY ===", flush=True)
    print(
        f"outcome={report['outcome']}  reason={report['reason']}  "
        f"coverage={report['coverage']}  "
        f"rows_scanned={report['totals']['rows_scanned']}  "
        f"eligible={report['totals']['eligible']}  "
        f"divergent_row_drops={report['totals']['divergent_row_drops']}  "
        f"skip_hits={report['totals']['skip_keyword_hits']}",
        flush=True,
    )
    print("status buckets (status-cell text -> count):", flush=True)
    for status, count in status_counter.most_common():
        print(f"  {count:4d}  {status}", flush=True)
    print("known-missed lookup:", flush=True)
    for num, info in report["expected_lookup"].items():
        print(f"  {num}: {info}", flush=True)
    print(f"\nfull dump written to: {out_path}", flush=True)
    return 0 if report["outcome"] == "success" and not cleanup_errors else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only e-GP search-row diagnostic."
    )
    parser.add_argument("--keyword", default="วิเคราะห์ข้อมูล")
    parser.add_argument("--max-pages", type=int, default=15)
    parser.add_argument(
        "--entry-strategy",
        default=None,
        choices=[strategy.value for strategy in bd.EntryStrategy],
        help="Ordinary diagnostic entry route strategy (default: direct_announcement).",
    )
    parser.add_argument(
        "--year",
        default=None,
        help="Optional expected Buddhist year filter for ordinary diagnostic verification.",
    )
    parser.add_argument(
        "--target-file",
        type=Path,
        default=None,
        help="Private exact-canary target file used by observation-canary.",
    )
    parser.add_argument("--profile-dir", default=None)
    parser.add_argument("--chrome-path", default=None)
    parser.add_argument("--cdp-port", default=None)
    parser.add_argument(
        "--expect",
        nargs="*",
        default=KNOWN_MISSED_DEFAULT,
        help="Project numbers to highlight (default: the 5 known-missed).",
    )
    parser.add_argument("--out-dir", default="artifacts/diagnostics")
    parser.add_argument(
        "--attach",
        action="store_true",
        help="Rejected in both observation-canary and ordinary diagnostic modes; "
        "ordinary diagnostics require an isolated owned browser session.",
    )
    parser.add_argument(
        "--observation-canary",
        action="store_true",
        help="Run the identifier-free, non-persisting browser observation canary.",
    )
    parser.add_argument(
        "--receipt",
        default=None,
        help="Path for the bounded observation-canary receipt.",
    )
    args = parser.parse_args(argv)

    if args.observation_canary:
        if args.profile_dir is not None:
            parser.error("--observation-canary cannot override --profile-dir")
        if args.attach:
            parser.error("--observation-canary cannot be used with --attach")
        if args.entry_strategy is not None:
            parser.error("--observation-canary cannot be used with --entry-strategy")
        if args.year is not None:
            parser.error("--observation-canary cannot be used with --year")
        if args.target_file is None:
            parser.error("--observation-canary requires --target-file")
        if not args.receipt:
            parser.error("--observation-canary requires --receipt")
        if args.max_pages != OBSERVATION_MAX_PAGES:
            parser.error("--observation-canary requires --max-pages 15")
        release_sha = os.environ.get("EGP_RELEASE_SHA", "")
        if not re.fullmatch(r"[0-9a-f]{40}", release_sha):
            parser.error(
                "--observation-canary requires a 40-character lower-hex EGP_RELEASE_SHA"
            )
        try:
            target = _read_exact_canary_target(args.target_file)
        except ValueError as exc:
            parser.error(str(exc))
        return _run_observation_canary(args, release_sha=release_sha, target=target)

    if args.attach:
        parser.error(
            "ordinary diagnostic mode does not permit --attach; "
            "use an isolated --profile-dir and free --cdp-port"
        )
    if args.receipt is not None:
        parser.error("--receipt is only valid with --observation-canary")
    if args.target_file is not None:
        parser.error("--target-file is only valid with --observation-canary")
    if args.max_pages < 1:
        parser.error("--max-pages must be >= 1")

    return _run_ordinary_diagnostic(args)


if __name__ == "__main__":
    raise SystemExit(main())
