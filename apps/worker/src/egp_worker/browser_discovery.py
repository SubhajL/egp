"""Focused browser-driven e-GP discovery extracted from the legacy crawler."""

from __future__ import annotations

import inspect
import logging
import math
import os
import re
import signal
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field as dataclass_field, replace
from datetime import date
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

from egp_crawler_core.document_collection import (
    DocumentCollectionResult,
    sanitize_failure_reason,
    sanitize_provenance_text,
)
from egp_crawler_core.rate_limiter import (
    CircuitOpenError,
    exponential_backoff_delay,
    get_default_rate_limiter,
)
from egp_crawler_core.invitation_rules import (
    is_discoverable_stage_status,
    is_preliminary_pricing_status,
)
from egp_document_classifier import summarize_artifact_evidence
from egp_document_classifier.artifact_validation import (
    ArtifactValidationError,
    validate_artifact,
)

try:
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    from playwright.sync_api import sync_playwright
except (
    ModuleNotFoundError
):  # pragma: no cover - exercised in CI import environments without Playwright

    class PlaywrightTimeout(Exception):
        pass

    def sync_playwright():
        raise ModuleNotFoundError("playwright is required for live browser discovery")


from egp_shared_types.enums import (
    CandidateTerminalReason,
    CrawlOutcomeReason,
    DiscoveryFailureCode,
    DiscoveryPaginationOutcome,
    ProcurementType,
    ProjectDetailReason,
    ProjectState,
)

from .browser_diagnostics import capture_detail_diagnostic, capture_keyword_diagnostic
from .browser_downloads import collect_downloaded_documents
from .browser_site_state import (
    clear_site_error_toast,
    has_cloudflare_interstitial_text,
    has_site_error_toast,
    probe_blank_spa_shell,
    probe_landing_page_ready,
    probe_site_error_toast,
)
from .workflows.document_ingest import sanitize_verification_metadata
from .profiles import resolve_profile_keywords

_logger = logging.getLogger("egp_worker.browser_discovery")

MAIN_PAGE_URL = "https://www.gprocurement.go.th/new_index.html"
SEARCH_URL = "https://process5.gprocurement.go.th/egp-agpc01-web/announcement"
TARGET_STATUS = "หนังสือเชิญชวน/ประกาศเชิญชวน"
SKIP_KEYWORDS_IN_PROJECT = [
    "ทางหลวง",
    "วิธีคัดเลือก",
    "บำรุงรักษา",
    "วิธีเฉพาะเจาะจง",
]
NEXT_PAGE_SELECTOR = (
    "a:has-text('ถัดไป'), "
    "button:has-text('ถัดไป'), "
    "button[aria-label='next'], "
    "a:has-text('»'), "
    "li.next:not(.disabled) a"
)
RESULTS_TABLE_REQUIRED_HEADERS = [
    "ลำดับ",
    "หน่วยจัดซื้อ",
    "ชื่อโครงการ",
    "วงเงินงบประมาณ",
    "สถานะโครงการ",
    "ดูข้อมูล",
]
SEARCH_CONTROLS_STABLE_SECONDS = 2.0
SEARCH_CONTROLS_SETTLE_TIMEOUT_S = 10.0
NO_RESULTS_MARKERS = ("ไม่พบข้อมูล", "จำนวนโครงการที่พบ : 0")
NO_RESULTS_STABLE_POLLS = 3
CLOUDFLARE_VERIFICATION_REQUIRED_MESSAGE = "Cloudflare verification required."
PROFILE_STATE_FILENAME = ".egp-profile-state.json"


@dataclass(frozen=True, slots=True)
class BrowserDiscoverySettings:
    chrome_path: str = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    cdp_port: int = 9222
    nav_timeout_ms: int = 60_000
    cloudflare_timeout_ms: int = 120_000
    cloudflare_reload_retries: int = 1
    cloudflare_operator_wait_timeout_ms: int = 600_000
    search_page_recovery_retries: int = 1
    max_pages_per_keyword: int = 15
    project_detail_timeout_s: float = 240.0
    browser_profile_dir: Path = Path.home() / "download" / "TOR" / ".browser_profile"
    proxy_server: str | None = None
    use_xvfb: bool = False
    diagnostics_dir: Path | None = None


@dataclass(frozen=True, slots=True)
class DiscoveryResumeState:
    keyword_index: int
    keyword: str
    page_num: int = 1


@dataclass(slots=True)
class DetailOutcomeSink:
    """Mutable out-parameter carrying the typed reason of one detail open (F3).

    Lets ``open_and_extract_project`` report *why* it returned ``None`` without
    changing its ``dict | None`` return contract (kept for ~28 existing callers /
    fakes). Carries no product data.
    """

    reason: ProjectDetailReason = ProjectDetailReason.UNKNOWN


# F3: transient detail reasons get exactly one bounded retry after restoring the
# search row; definitive refusal / out-of-scope / unknown reasons do not.
_TRANSIENT_RETRY_REASONS: frozenset[ProjectDetailReason] = frozenset(
    {
        ProjectDetailReason.NAVIGATION_FAILURE,
        ProjectDetailReason.RESULTS_PAGE_RETURNED,
        ProjectDetailReason.MISSING_REQUIRED_FIELDS,
    }
)
# Terminal reasons that are genuine anomalies worth a private diagnostic. A
# deliberate out-of-scope skip (preliminary pricing) and UNKNOWN are excluded.
_DIAGNOSTIC_REASONS: frozenset[ProjectDetailReason] = frozenset(
    _TRANSIENT_RETRY_REASONS
    | {ProjectDetailReason.REJECTION_PAGE, ProjectDetailReason.PLACEHOLDER_DETAIL}
)


class BrowserClosedDuringKeyword(RuntimeError):
    def __init__(self, *, page_num: int, message: str = "browser has been closed") -> None:
        super().__init__(message)
        self.page_num = page_num


class LiveDiscoveryPartialError(RuntimeError):
    """Raised when a live crawl must stop but already-streamed projects are valid."""


class BrowserStartError(RuntimeError):
    """Raised when the required Chrome/CDP browser session cannot start."""

    failure_code = DiscoveryFailureCode.BROWSER_START_FAILED


@dataclass(frozen=True, slots=True)
class ParsedResultsRow:
    """DOM-free, sanitized representation of one procurement result row."""

    row_ordinal: int
    project_name: str
    organization_name: str
    project_number: str | None
    source_status_text: str
    row_marker: dict[str, str]
    status_eligible: bool
    skip_keyword_hit: str | None
    cell_texts: tuple[str, ...]

    @property
    def search_name(self) -> str:
        return self.project_name

    @property
    def status(self) -> str:
        return self.source_status_text

    @property
    def marker(self) -> dict[str, str]:
        return self.row_marker


@dataclass(frozen=True, slots=True)
class ParsedResultsPage:
    """Immutable page snapshot used by discovery and diagnostics."""

    headers: tuple[str, ...]
    rows: tuple[ParsedResultsRow, ...]
    header_signature: str = ""
    columns: tuple[tuple[str, int], ...] = ()

    @property
    def row_count(self) -> int:
        return len(self.rows)


@dataclass(frozen=True, slots=True)
class PaginationAdvanceResult:
    outcome: DiscoveryPaginationOutcome
    next_page_num: int


class PaginationScanError(LiveDiscoveryPartialError):
    """Typed terminal pagination failure for a keyword scan."""

    def __init__(self, *, outcome: DiscoveryPaginationOutcome) -> None:
        self.outcome = outcome
        self.failure_code = {
            DiscoveryPaginationOutcome.NEXT_CONTROL_HIDDEN: (
                DiscoveryFailureCode.PAGINATION_CONTROL_HIDDEN
            ),
            DiscoveryPaginationOutcome.NEXT_CLICK_FAILED: (
                DiscoveryFailureCode.PAGINATION_NEXT_CLICK_FAILED
            ),
            DiscoveryPaginationOutcome.PAGE_CHANGE_TIMEOUT: (
                DiscoveryFailureCode.PAGINATION_PAGE_CHANGE_TIMEOUT
            ),
            DiscoveryPaginationOutcome.UNEXPECTED_NO_RESULTS: (
                DiscoveryFailureCode.PAGINATION_UNEXPECTED_NO_RESULTS
            ),
            DiscoveryPaginationOutcome.SITE_ERROR: DiscoveryFailureCode.PAGINATION_SITE_ERROR,
        }.get(outcome, DiscoveryFailureCode.WORKER_REPORTED_FAILURE)
        message = (
            "pagination site error"
            if outcome is DiscoveryPaginationOutcome.SITE_ERROR
            else f"pagination scan failed: {outcome.value}"
        )
        super().__init__(message)


class ResultsPageRecoveryError(RuntimeError):
    def __init__(
        self,
        *,
        keyword: str,
        target_page_num: int,
        row_marker: dict[str, object] | None = None,
        reason: str,
    ) -> None:
        marker_name = str((row_marker or {}).get("project_name") or "unknown-row")
        super().__init__(
            f"failed to restore results for keyword '{keyword}' page {target_page_num}: "
            f"{reason} ({marker_name})"
        )
        self.keyword = keyword
        self.target_page_num = target_page_num
        self.row_marker = row_marker
        self.reason = reason


ALLOWED_EGP_NAVIGATION_HOST_SUFFIXES = ("gprocurement.go.th",)


class SearchFailureReason(StrEnum):
    CLOUDFLARE_CHALLENGE = "cloudflare_challenge"
    SITE_ERROR_TOAST = "site_error_toast"
    BLANK_SHELL = "blank_shell"
    SEARCH_CONTROLS_UNAVAILABLE = "search_controls_unavailable"
    AMBIGUOUS_SEARCH_CONTROLS = "ambiguous_search_controls"
    SCOPE_MISMATCH = "scope_mismatch"
    SCOPE_YEAR_UNVERIFIED = "scope_year_unverified"
    STALE_RESULTS = "stale_results"
    RESULTS_TIMEOUT = "results_timeout"
    RESULTS_SCHEMA_MISMATCH = "results_schema_mismatch"
    PAGINATION_CONTROL_UNREADABLE = "pagination_control_unreadable"
    PAGINATION_PROGRESS_INVALID = "pagination_progress_invalid"
    DISALLOWED_NAVIGATION_HOST = "disallowed_navigation_host"
    POPUP_UNRESOLVED = "popup_unresolved"
    DOM_PROBE_FAILED = "dom_probe_failed"
    UNKNOWN = "search_page_state_error"


class SearchStage(StrEnum):
    LANDING = "landing"
    NAVIGATION = "navigation"
    CONTROLS = "controls"
    SUBMIT = "submit"
    RESULTS = "results"
    PAGINATION = "pagination"
    RESTORE = "restore"


class EntryStrategy(StrEnum):
    DIRECT_ANNOUNCEMENT = "direct_announcement"
    LANDING_PROCUREMENT_SEARCH = "landing_procurement_search"


_DETERMINISTIC_NON_RESTART_REASONS: frozenset[SearchFailureReason] = frozenset(
    {
        SearchFailureReason.RESULTS_SCHEMA_MISMATCH,
        SearchFailureReason.SCOPE_MISMATCH,
        SearchFailureReason.SCOPE_YEAR_UNVERIFIED,
        SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
        SearchFailureReason.AMBIGUOUS_SEARCH_CONTROLS,
        SearchFailureReason.PAGINATION_CONTROL_UNREADABLE,
    }
)


def _coerce_search_failure_reason(reason: SearchFailureReason | str) -> SearchFailureReason:
    if isinstance(reason, SearchFailureReason):
        return reason
    try:
        return SearchFailureReason(str(reason).strip())
    except ValueError:
        return SearchFailureReason.UNKNOWN


@dataclass(frozen=True, slots=True)
class ProcurementSearchControls:
    """Resolved, unambiguous procurement search form controls."""

    search_btn: Any
    search_input: Any
    form_root: Any = None
    year_control: Any = None
    form_signature: str = ""


@dataclass(frozen=True, slots=True)
class SubmissionEvidence:
    """Captures actual search submission state tying displayed results to a scope."""

    submitted_keyword: str
    previous_keyword: str
    same_scope_retry: bool
    had_previous_results: bool
    control_clicked: bool
    clean_page_reloaded: bool = False
    pre_submit_marker: dict[str, str | int] = dataclass_field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ObservedSearchScope:
    """Observed scope read back from bound controls and sanitized URL."""

    observed_keyword: str
    requested_year: str | None = None
    observed_year: str | None = None
    year_filter_status: Literal["not_requested", "matched", "mismatched", "unavailable"] = (
        "not_requested"
    )
    url_host_path: str = ""
    controls_present: bool = False


@dataclass(frozen=True, slots=True)
class VerifiedSearchResult:
    """Guaranteed-valid search result observation (rows or verified stable empty)."""

    state: Literal["rows", "no_results"]
    scope: ObservedSearchScope
    snapshot: ParsedResultsPage
    physical_page: int | None
    submission_evidence: SubmissionEvidence | None = None


@dataclass(frozen=True, slots=True)
class EntryNavigationResult:
    """Outcome of navigating to the procurement search form under one strategy."""

    strategy: str
    active_page: Any
    opened_popup: Any | None = None
    observed_scope: ObservedSearchScope | None = None
    controls: ProcurementSearchControls | None = None
    url_host_path: str = ""


class SearchPageStateError(RuntimeError):
    """Raised when e-GP search/pagination leaves the page in an unsafe state."""

    def __init__(
        self,
        message: str,
        *,
        reason: SearchFailureReason | str = SearchFailureReason.UNKNOWN,
        stage: SearchStage | str = SearchStage.NAVIGATION,
    ) -> None:
        safe_message = sanitize_provenance_text(message, maximum=300) or "search page state error"
        super().__init__(safe_message)
        self.reason: SearchFailureReason = _coerce_search_failure_reason(reason)
        self.stage: str = (
            stage.value
            if isinstance(stage, SearchStage)
            else str(stage or SearchStage.NAVIGATION.value)
        )


class ProjectExtractionTimeout(TimeoutError):
    """Raised when a project detail/documents phase exceeds the per-project budget."""


DOCUMENT_COLLECTION_SUCCEEDED = "succeeded"
DOCUMENT_COLLECTION_TIMEOUT = "timeout"
DOCUMENT_COLLECTION_NO_DOCUMENTS = "no_documents"

RECOVERY_BROWSER_ERROR_MARKERS = (
    "ERR_CONNECTION_TIMED_OUT",
    "ERR_DNS_NO_MATCHING_SUPPORTED_ALPN",
    "ERR_NAME_NOT_RESOLVED",
    "ERR_NETWORK_CHANGED",
    "ERR_NETWORK_ACCESS_DENIED",
    "ERR_INTERNET_DISCONNECTED",
    "ERR_TIMED_OUT",
    "Target page, context or browser has been closed",
    "has been closed",
)
DOCUMENT_COLLECTION_FAILED = "failed"
DOCUMENT_COLLECTION_EMPTY_REASON = "document_collection_empty"
DOCUMENT_COLLECTION_TIMEOUT_REASON = "document_collection_timeout"
DOCUMENT_COLLECTION_FAILED_REASON = "document_collection_failed"
DOCUMENT_COLLECTION_TIMEOUT_CAP_S = 45.0
LiveProgressCallback = Callable[[dict[str, object]], None]
_LIVE_PROGRESS_CALLBACK: ContextVar[LiveProgressCallback | None] = ContextVar(
    "live_progress_callback",
    default=None,
)

_NAV_DESTROYED_MARKERS = (
    "execution context was destroyed",
    "context was destroyed",
    "because of a navigation",
)


def run_with_navigation_retry(operation, *, retries: int = 2, on_retry=None):
    """Run ``operation`` and retry ONLY on Playwright's "execution context was
    destroyed ... because of a navigation" race — common when a one-shot query
    runs while the e-GP SPA re-navigates (frequent under slow residential-proxy
    latency).

    Additive by design: success on the first attempt returns immediately and
    unchanged; a non-navigation error re-raises immediately; the navigation
    error re-raises once ``retries`` is exhausted. ``on_retry`` (e.g. waiting
    for the page to settle) runs between attempts and its own errors are
    swallowed.
    """
    attempt = 0
    while True:
        try:
            return operation()
        except Exception as exc:
            message = str(exc).lower()
            if attempt >= retries or not any(m in message for m in _NAV_DESTROYED_MARKERS):
                raise
            attempt += 1
            if on_retry is not None:
                try:
                    on_retry()
                except Exception:
                    pass


def crawl_live_discovery(
    *,
    keyword: str | None = None,
    profile: str | None = None,
    settings: BrowserDiscoverySettings | None = None,
    include_documents: bool = False,
    project_callback: Callable[[dict[str, object]], None] | None = None,
    candidate_callback: Callable[[dict[str, object]], str | None] | None = None,
    candidate_terminal_callback: Callable[[str, str, str], None] | None = None,
    progress_callback: LiveProgressCallback | None = None,
) -> list[dict[str, object]]:
    resolved_settings = settings or BrowserDiscoverySettings()
    keywords = resolve_profile_keywords(profile=profile, keyword=keyword)

    pw = None
    browser = None
    chrome_proc = None
    page = None
    uninstall_fence = None
    discovered: list[dict[str, object]] = []
    seen_keys: set[str] = set()

    progress_token = _LIVE_PROGRESS_CALLBACK.set(progress_callback)
    try:
        try:
            chrome_proc = launch_real_chrome(resolved_settings, clear_singleton_locks=True)
            pw = sync_playwright().start()
            browser, page = connect_playwright_to_chrome(pw, resolved_settings)
            uninstall_fence = install_allowed_navigation_fence(page)
        except Exception as exc:
            if uninstall_fence is not None:
                try:
                    uninstall_fence()
                except Exception:
                    pass
                uninstall_fence = None
            safe_shutdown(browser=browser, pw=pw, chrome_proc=chrome_proc)
            raise BrowserStartError("browser session failed to start") from exc
        _log_live_progress(
            "browser_session_started",
            keyword="",
            extra={"browser_engine": "chrome_cdp", "browser_required": True},
        )
        _goto_with_recovery(page, MAIN_PAGE_URL, resolved_settings)
        _logged_sleep(3)
        ensure_search_page_ready(
            page,
            resolved_settings,
            require_search_controls=False,
            stage=SearchStage.LANDING,
        )
        _goto_with_recovery(page, SEARCH_URL, resolved_settings)
        _logged_sleep(5)
        ensure_search_page_ready(
            page,
            resolved_settings,
            require_search_controls=True,
            stage=SearchStage.CONTROLS,
        )

        keyword_index = 0
        resume_state: DiscoveryResumeState | None = None
        while keyword_index < len(keywords):
            active_keyword = keywords[keyword_index]
            try:
                _log_live_progress(
                    "keyword_start",
                    keyword=active_keyword,
                    extra={
                        "keyword_index": keyword_index + 1,
                        "keyword_count": len(keywords),
                    },
                )
                if resume_state is not None and resume_state.keyword_index == keyword_index:
                    restore_results_page(
                        page,
                        active_keyword,
                        resume_state.page_num,
                        resolved_settings,
                    )
                else:
                    if keyword_index > 0:
                        clear_search(page, resolved_settings)
                    search_keyword(page, active_keyword, resolved_settings)
                    # F3: `search_keyword`'s own no-results retry is gated to the
                    # fresh-page / same-keyword case, so a NEW keyword after a
                    # keyword that had rows would be terminal on the first empty hit
                    # despite remaining budget. Apply the recovery budget uniformly
                    # here before treating `keyword_no_results` as terminal.
                    no_results_recoveries = 0
                    while (
                        is_no_results_page(page)
                        and no_results_recoveries < resolved_settings.search_page_recovery_retries
                    ):
                        no_results_recoveries += 1
                        _log_live_progress(
                            "keyword_no_results_recovery",
                            keyword=active_keyword,
                            extra={
                                "attempt": no_results_recoveries,
                                "budget": resolved_settings.search_page_recovery_retries,
                            },
                        )
                        clear_search(page, resolved_settings)
                        search_keyword(page, active_keyword, resolved_settings)
                    if is_no_results_page(page):
                        log_results_debug_snapshot(
                            page,
                            active_keyword,
                            "keyword_no_results",
                        )
                        keyword_diag = capture_keyword_diagnostic(
                            page,
                            keyword=active_keyword,
                            diagnostics_dir=resolved_settings.diagnostics_dir,
                        )
                        _log_live_progress(
                            "keyword_no_results",
                            keyword=active_keyword,
                            extra={
                                "keyword_index": keyword_index + 1,
                                "keyword_count": len(keywords),
                                "diagnostic": str(keyword_diag.get("status") or "failed"),
                            },
                        )
                        _log_live_progress(
                            "keyword_scan_summary",
                            keyword=active_keyword,
                            extra={
                                "rows_scanned": 0,
                                "eligible": 0,
                                "accepted": 0,
                                "rejected_by_status": 0,
                                "unreadable_rows": 0,
                                "skip_hits": 0,
                                "dedup_hits": 0,
                                "pages_scanned": 0,
                                "page_sequence": [],
                                "terminal_page": 0,
                                "max_pages_per_keyword": resolved_settings.max_pages_per_keyword,
                                "pagination_outcome": DiscoveryPaginationOutcome.KEYWORD_NO_RESULTS.value,
                                "header_signature": "",
                                "header_signature_drift": False,
                                "status_buckets": {},
                                "outcome": "ok",
                                "reason_code": CrawlOutcomeReason.KEYWORD_NO_RESULTS.value,
                            },
                        )
                        keyword_index += 1
                        resume_state = None
                        continue
                collect_kwargs: dict[str, object] = {}
                if candidate_callback is not None:
                    # Forward only when set so the existing (candidate_callback-free)
                    # test fakes of _collect_keyword_projects keep their signature.
                    collect_kwargs["candidate_callback"] = candidate_callback
                if candidate_terminal_callback is not None:
                    collect_kwargs["candidate_terminal_callback"] = candidate_terminal_callback
                if resume_state is not None and resume_state.keyword_index == keyword_index:
                    collect_kwargs["start_page_num"] = resume_state.page_num
                keyword_projects = _collect_keyword_projects(
                    page=page,
                    keyword=active_keyword,
                    settings=resolved_settings,
                    seen_keys=seen_keys,
                    include_documents=include_documents,
                    project_callback=project_callback,
                    **collect_kwargs,
                )
                discovered.extend(keyword_projects)
                _log_live_progress(
                    "keyword_finished",
                    keyword=active_keyword,
                    extra={
                        "keyword_index": keyword_index + 1,
                        "keyword_count": len(keywords),
                        "keyword_project_count": len(keyword_projects),
                        "total_project_count": len(discovered),
                    },
                )
                keyword_index += 1
                resume_state = None
            except BrowserClosedDuringKeyword as exc:
                resume_state = DiscoveryResumeState(
                    keyword_index=keyword_index,
                    keyword=active_keyword,
                    page_num=exc.page_num,
                )
                if uninstall_fence is not None:
                    try:
                        uninstall_fence()
                    except Exception:
                        pass
                    uninstall_fence = None
                safe_shutdown(browser=browser, pw=pw, chrome_proc=chrome_proc)
                try:
                    chrome_proc = launch_real_chrome(resolved_settings)
                    pw = sync_playwright().start()
                    browser, page = connect_playwright_to_chrome(pw, resolved_settings)
                    uninstall_fence = install_allowed_navigation_fence(page)
                except Exception as exc:
                    if uninstall_fence is not None:
                        try:
                            uninstall_fence()
                        except Exception:
                            pass
                        uninstall_fence = None
                    safe_shutdown(browser=browser, pw=pw, chrome_proc=chrome_proc)
                    raise BrowserStartError("browser session failed to restart") from exc
                _log_live_progress(
                    "browser_session_started",
                    keyword="",
                    extra={"browser_engine": "chrome_cdp", "browser_required": True},
                )
                _goto_with_recovery(page, MAIN_PAGE_URL, resolved_settings)
                _logged_sleep(3)
                ensure_search_page_ready(
                    page,
                    resolved_settings,
                    require_search_controls=False,
                    stage=SearchStage.LANDING,
                )
                _goto_with_recovery(page, SEARCH_URL, resolved_settings)
                _logged_sleep(5)
                ensure_search_page_ready(
                    page,
                    resolved_settings,
                    require_search_controls=True,
                    stage=SearchStage.CONTROLS,
                )
        return discovered
    finally:
        _LIVE_PROGRESS_CALLBACK.reset(progress_token)
        if uninstall_fence is not None:
            try:
                uninstall_fence()
            except Exception:
                pass
        safe_shutdown(browser=browser, pw=pw, chrome_proc=chrome_proc)


@dataclass
class KeywordScanAccumulator:
    """Aggregates per-keyword scan telemetry across pages (WS2 canary).

    Makes silent discovery misses impossible to hide: when rows were scanned but
    none were eligible (`reason_code == no_eligible_rows`) the workflow surfaces a
    non-terminal anomaly instead of a plain `succeeded` run. Header-signature
    drift is recorded as an informational early-warning flag.
    """

    keyword: str
    egp_found: int | None = None
    rows_scanned: int = 0
    # status_eligible = rows whose status passed the discoverable-stage gate,
    # BEFORE skip-keyword / dedupe filtering. The canary keys off this (not the
    # post-filter accepted count) so an all-skipped or all-duplicate keyword is
    # NOT a false "no eligible rows" anomaly.
    status_eligible: int = 0
    accepted: int = 0
    rejected_by_status: int = 0
    unreadable_rows: int = 0
    skip_hits: int = 0
    dedup_hits: int = 0
    pages_scanned: int = 0
    page_sequence: list[int] = dataclass_field(default_factory=list)
    terminal_page: int | None = None
    max_pages_per_keyword: int | None = None
    pagination_outcome: DiscoveryPaginationOutcome | None = None
    header_signature: str = ""
    header_signature_drift: bool = False
    status_buckets: dict[str, int] = dataclass_field(default_factory=dict)

    def record_row_status(self, status_text: str | None) -> None:
        bucket = (status_text or "").strip() or "<unreadable>"
        self.status_buckets[bucket] = self.status_buckets.get(bucket, 0) + 1
        if status_text is None:
            self.unreadable_rows += 1
        elif not is_discoverable_stage_status(status_text):
            self.rejected_by_status += 1

    def record_status_eligible(self) -> None:
        self.status_eligible += 1

    def record_skip_hit(self) -> None:
        self.skip_hits += 1

    def record_dedup_hit(self) -> None:
        self.dedup_hits += 1

    def record_accepted(self) -> None:
        self.accepted += 1

    def record_page(
        self,
        *,
        rows: int,
        header_signature: str,
        page_num: int | None = None,
    ) -> None:
        self.pages_scanned += 1
        self.rows_scanned += rows
        if page_num is not None:
            self.page_sequence.append(page_num)
        if header_signature and not self.header_signature:
            self.header_signature = header_signature
        if header_signature and header_signature != EXPECTED_RESULTS_HEADER_SIGNATURE:
            self.header_signature_drift = True

    @property
    def reason_code(self) -> CrawlOutcomeReason:
        # Canary 1: rows were on the page but none had a discoverable status
        # (the column-drift signature, or a status-vocabulary gap).
        if self.rows_scanned > 0 and self.status_eligible == 0:
            return CrawlOutcomeReason.NO_ELIGIBLE_ROWS
        # Canary 2: e-GP reports projects but we scanned zero rows — the results
        # table was not recognized (e.g. a required header was renamed), which
        # would otherwise be a completely silent miss.
        if (self.egp_found or 0) > 0 and self.rows_scanned == 0:
            return CrawlOutcomeReason.NO_ELIGIBLE_ROWS
        return CrawlOutcomeReason.OK

    @property
    def outcome(self) -> str:
        if self.reason_code is not CrawlOutcomeReason.OK or self.header_signature_drift:
            return "anomaly"
        return "ok"

    def to_summary_event(self) -> dict[str, object]:
        event: dict[str, object] = {
            "rows_scanned": self.rows_scanned,
            "eligible": self.status_eligible,
            "accepted": self.accepted,
            "rejected_by_status": self.rejected_by_status,
            "unreadable_rows": self.unreadable_rows,
            "skip_hits": self.skip_hits,
            "dedup_hits": self.dedup_hits,
            "pages_scanned": self.pages_scanned,
            "page_sequence": list(self.page_sequence),
            "terminal_page": self.terminal_page,
            "max_pages_per_keyword": self.max_pages_per_keyword,
            "pagination_outcome": (
                self.pagination_outcome.value if self.pagination_outcome is not None else None
            ),
            "header_signature": self.header_signature,
            "header_signature_drift": self.header_signature_drift,
            "status_buckets": dict(self.status_buckets),
            "outcome": self.outcome,
            "reason_code": str(self.reason_code),
        }
        if self.egp_found is not None:
            event["egp_found"] = self.egp_found
        return event


def _extract_row_status_text(row, columns: dict[str, int]) -> str | None:
    """Best-effort read of a row's status cell for telemetry bucketing only."""
    try:
        cells = row.query_selector_all("td")
        status_index = columns["status"]
        if len(cells) <= status_index:
            return None
        return cells[status_index].inner_text().strip()
    except Exception:
        return None


def _read_egp_found_count(page) -> int | None:
    """Read e-GP's `จำนวนโครงการที่พบ : N` ground-truth result count, if present."""
    try:
        body = page.inner_text("body")
    except Exception:
        return None
    match = re.search(r"จำนวนโครงการที่พบ\s*:?\s*([0-9,]+)", body or "")
    if not match:
        return None
    try:
        return int(match.group(1).replace(",", ""))
    except ValueError:
        return None


_ANOMALY_STAGE_BY_REASON: dict[ProjectDetailReason, str] = {
    ProjectDetailReason.MISSING_REQUIRED_FIELDS: "project_detail_missing_required_fields",
    ProjectDetailReason.REJECTION_PAGE: "project_detail_invalid",
    ProjectDetailReason.PLACEHOLDER_DETAIL: "project_detail_invalid",
    ProjectDetailReason.RESULTS_PAGE_RETURNED: "project_detail_invalid",
    ProjectDetailReason.NAVIGATION_FAILURE: "project_detail_invalid",
}


def _emit_terminal_detail_anomaly(
    reason: ProjectDetailReason, keyword: str, row_info: dict[str, object]
) -> None:
    """Emit the anomaly progress stage ONCE, from the caller, only when a candidate
    is terminal (post-retry). Out-of-scope skips / UNKNOWN / VALID are not anomalies.
    Emitting per detail attempt (as the old code did) would poison a run whose
    transient failure recovered on the bounded retry."""
    stage = _ANOMALY_STAGE_BY_REASON.get(reason)
    if stage is None:
        return
    _log_live_progress(stage, keyword=keyword, row_marker=row_info, extra={"reason": reason.value})


def _safe_capture_detail_diagnostic(
    page,
    *,
    reason,
    marker: dict[str, object],
    keyword: str,
    diagnostics_dir: Path | None,
) -> None:
    """Capture one private diagnostic (fail-open at the call site too) and record a
    bounded ``browser_diagnostic`` status event so an absent diagnostic is itself a
    bounded flag, never a crawl failure."""
    try:
        result = capture_detail_diagnostic(
            page,
            reason=str(reason),
            marker=marker,
            keyword=keyword,
            diagnostics_dir=diagnostics_dir,
        )
    except Exception:  # noqa: BLE001 - fail-open: a diagnostic must never fail a crawl
        result = {"status": "failed"}
    _log_live_progress(
        "browser_diagnostic",
        keyword=keyword,
        row_marker=marker,
        extra={"reason": str(reason), "diagnostic": str(result.get("status") or "failed")},
    )


def _open_detail_attempt(
    *,
    page,
    settings: BrowserDiscoverySettings,
    keyword: str,
    open_project,
    row_info: dict[str, object],
    target_index: int,
    sink: DetailOutcomeSink,
    pass_sink: bool,
    include_documents: bool,
) -> dict[str, object] | None:
    open_project_kwargs: dict[str, object] = {
        "page": page,
        "row_index": target_index,
        "keyword": keyword,
        "include_documents": False if include_documents else include_documents,
        "source_status_text": str(row_info["source_status_text"]),
    }
    if _callable_accepts_argument(open_project, "search_name"):
        open_project_kwargs["search_name"] = str(row_info.get("search_name") or "")
    if pass_sink:
        open_project_kwargs["outcome_sink"] = sink
    return _run_project_extraction_with_timeout(
        lambda: open_project(**open_project_kwargs),
        timeout_s=settings.project_detail_timeout_s,
        keyword=keyword,
        row_marker=row_info,
    )


def _collect_keyword_projects(
    *,
    page,
    keyword: str,
    settings: BrowserDiscoverySettings,
    seen_keys: set[str],
    include_documents: bool,
    project_callback: Callable[[dict[str, object]], None] | None = None,
    candidate_callback: Callable[[dict[str, object]], str | None] | None = None,
    candidate_terminal_callback: Callable[[str, str, str], None] | None = None,
    start_page_num: int = 1,
) -> list[dict[str, object]]:
    results: list[dict[str, object]] = []
    scan = KeywordScanAccumulator(keyword=keyword)
    page_num = max(1, int(start_page_num))
    scan.max_pages_per_keyword = settings.max_pages_per_keyword

    def _terminalize_candidate(
        row_info: dict[str, object], *, status: str, reason: CandidateTerminalReason
    ) -> None:
        candidate_key = row_info.get("candidate_key")
        if candidate_terminal_callback is not None and candidate_key is not None:
            candidate_terminal_callback(str(candidate_key), status, reason.value)

    def _detail_terminal_reason(reason: ProjectDetailReason) -> CandidateTerminalReason:
        return {
            ProjectDetailReason.NAVIGATION_FAILURE: CandidateTerminalReason.NAVIGATION_FAILURE,
            ProjectDetailReason.RESULTS_PAGE_RETURNED: CandidateTerminalReason.RESULTS_PAGE_RETURNED,
            ProjectDetailReason.MISSING_REQUIRED_FIELDS: CandidateTerminalReason.MISSING_REQUIRED_FIELDS,
            ProjectDetailReason.REJECTION_PAGE: CandidateTerminalReason.REJECTION_PAGE,
            ProjectDetailReason.PLACEHOLDER_DETAIL: CandidateTerminalReason.PLACEHOLDER_DETAIL,
            ProjectDetailReason.OUT_OF_SCOPE_STAGE: CandidateTerminalReason.OUT_OF_SCOPE_STAGE,
            ProjectDetailReason.UNKNOWN: CandidateTerminalReason.DETAIL_UNKNOWN,
        }.get(reason, CandidateTerminalReason.DETAIL_UNKNOWN)

    while page_num <= settings.max_pages_per_keyword:
        try:
            # The search click navigates the SPA; under slow proxy latency the
            # one-shot table queries can race it ("execution context destroyed").
            # Retry only that race, after letting the page settle.
            parsed_page = run_with_navigation_retry(
                lambda: parse_results_page(page),
                retries=2,
                on_retry=lambda: page.wait_for_load_state(
                    "domcontentloaded", timeout=settings.nav_timeout_ms
                ),
            )
        except Exception as exc:
            _raise_browser_closed(exc, page_num)
            raise
        rows = parsed_page.rows
        header_signature = parsed_page.header_signature
        if page_num == 1 and scan.egp_found is None:
            scan.egp_found = _read_egp_found_count(page)
        eligible_rows: list[dict[str, object]] = []
        for parsed_row in rows:
            scan.record_row_status(parsed_row.source_status_text or None)
            if not parsed_row.status_eligible:
                continue
            scan.record_status_eligible()
            if parsed_row.skip_keyword_hit is not None:
                scan.record_skip_hit()
                continue
            dedupe_key = str(parsed_row.project_number or parsed_row.project_name).casefold()
            if dedupe_key in seen_keys:
                scan.record_dedup_hit()
                continue
            scan.record_accepted()
            eligible_rows.append(
                {
                    "project_name": parsed_row.project_name,
                    "search_name": parsed_row.search_name,
                    "organization_name": parsed_row.organization_name,
                    "project_number": parsed_row.project_number,
                    "source_status_text": parsed_row.source_status_text,
                    "row_marker": parsed_row.row_marker,
                    # F2: coordinates for the pre-detail candidate ledger write.
                    "page_number": page_num,
                    "eligible_ordinal": len(eligible_rows),
                }
            )
        scan.record_page(rows=len(rows), header_signature=header_signature, page_num=page_num)
        _log_live_progress(
            "page_scan_finished",
            keyword=keyword,
            extra={
                "page_num": page_num,
                "row_count": len(rows),
                "eligible_count": len(eligible_rows),
                "max_pages_per_keyword": settings.max_pages_per_keyword,
            },
        )

        for row_info in eligible_rows:
            if candidate_callback is not None:
                # F2: record durable candidate acceptance BEFORE any detail
                # navigation, so a timeout / browser death / invalid detail after
                # this point still leaves a queryable `accepted` row. This call is
                # intentionally OUTSIDE the per-row try: a ledger-write failure must
                # propagate un-wrapped and stop the crawl (fail-closed), never be
                # converted to BrowserClosedDuringKeyword and retried.
                candidate_key = candidate_callback(
                    {
                        "keyword": keyword,
                        "page_number": row_info["page_number"],
                        "eligible_ordinal": row_info["eligible_ordinal"],
                        "row_marker": row_info["row_marker"],
                        "project_name": row_info["project_name"],
                        "project_number": row_info.get("project_number"),
                        "source_status_text": row_info["source_status_text"],
                    }
                )
                if candidate_key is not None:
                    row_info["candidate_key"] = candidate_key
            try:
                resolved_row_index = _resolve_results_row_index(page, row_info)
                if resolved_row_index is None:
                    raise ResultsPageRecoveryError(
                        keyword=keyword,
                        target_page_num=page_num,
                        row_marker=row_info,
                        reason="results row marker missing on current page",
                    )
                _log_live_progress("project_open_start", keyword=keyword, row_marker=row_info)
                open_project = open_and_extract_project
                sink = DetailOutcomeSink()
                pass_sink = _callable_accepts_argument(open_project, "outcome_sink")
                payload = _open_detail_attempt(
                    page=page,
                    settings=settings,
                    keyword=keyword,
                    open_project=open_project,
                    row_info=row_info,
                    target_index=resolved_row_index,
                    sink=sink,
                    pass_sink=pass_sink,
                    include_documents=include_documents,
                )
                restored_to_results = False
                if payload is None and sink.reason in _TRANSIENT_RETRY_REASONS:
                    # F3: exactly one bounded retry after restoring the search row.
                    _return_to_results(
                        page,
                        settings,
                        keyword=keyword,
                        target_page_num=page_num,
                        row_marker=row_info,
                    )
                    retry_index = _resolve_results_row_index(page, row_info)
                    if retry_index is not None:
                        payload = _open_detail_attempt(
                            page=page,
                            settings=settings,
                            keyword=keyword,
                            open_project=open_project,
                            row_info=row_info,
                            target_index=retry_index,
                            sink=sink,
                            pass_sink=pass_sink,
                            include_documents=include_documents,
                        )
                    else:
                        # Restored but could not re-locate the row: already on the
                        # results page, so skip the second restore below.
                        restored_to_results = True
                if payload is not None and include_documents:
                    payload = _collect_documents_for_payload(
                        page,
                        payload=payload,
                        keyword=keyword,
                        timeout_s=settings.project_detail_timeout_s,
                    )
                _log_live_progress(
                    "project_open_finished", keyword=keyword, row_marker=payload or row_info
                )
                if payload is None:
                    # F3: terminal candidate anomaly — emit the anomaly stage ONCE
                    # here (post-retry) and capture at most one fail-open diagnostic.
                    # A deliberate out-of-scope skip / UNKNOWN is not an anomaly, so
                    # it neither emits a stage nor captures a diagnostic.
                    _emit_terminal_detail_anomaly(sink.reason, keyword, row_info)
                    if sink.reason in _DIAGNOSTIC_REASONS:
                        _safe_capture_detail_diagnostic(
                            page,
                            reason=sink.reason,
                            marker=row_info,
                            keyword=keyword,
                            diagnostics_dir=settings.diagnostics_dir,
                        )
                    seen_keys.add(
                        str(row_info.get("project_number") or row_info["project_name"]).casefold()
                    )
                    _terminalize_candidate(
                        row_info,
                        status="failed",
                        reason=_detail_terminal_reason(sink.reason),
                    )
                    if not restored_to_results:
                        _return_to_results(
                            page,
                            settings,
                            keyword=keyword,
                            target_page_num=page_num,
                            row_marker=row_info,
                        )
                    continue
                dedupe_key = str(
                    payload.get("project_number") or payload["project_name"]
                ).casefold()
                if dedupe_key not in seen_keys:
                    seen_keys.add(dedupe_key)
                    if row_info.get("candidate_key") is not None:
                        # F2: thread the pre-detail candidate_key onto the payload
                        # (authoritative — overwrite any stale detail value) so the
                        # workflow finalizes the exact accepted row.
                        payload["candidate_key"] = row_info["candidate_key"]
                    results.append(payload)
                    if project_callback is not None:
                        project_callback(payload)
                else:
                    _terminalize_candidate(
                        row_info,
                        status="dropped",
                        reason=CandidateTerminalReason.DUPLICATE_IN_RUN,
                    )
                _return_to_results(
                    page,
                    settings,
                    keyword=keyword,
                    target_page_num=page_num,
                    row_marker=payload,
                )
            except BrowserClosedDuringKeyword:
                _mark_row_seen(seen_keys, row_info)
                raise
            except TimeoutError as exc:
                _log_live_progress(
                    "project_timeout",
                    keyword=keyword,
                    row_marker=row_info,
                    extra={
                        "timeout_s": settings.project_detail_timeout_s,
                        "error": str(exc),
                    },
                )
                log_results_debug_snapshot(
                    page,
                    keyword,
                    f"project_timeout:{row_info.get('project_name') or 'unknown-row'}",
                    expected_marker=row_info,
                )
                # F3: a detail timeout is a terminal candidate anomaly — capture one
                # fail-open private diagnostic. The existing recovery below is unchanged.
                _safe_capture_detail_diagnostic(
                    page,
                    reason="project_timeout",
                    marker=row_info,
                    keyword=keyword,
                    diagnostics_dir=settings.diagnostics_dir,
                )
                try:
                    _return_to_results(
                        page,
                        settings,
                        keyword=keyword,
                        target_page_num=page_num,
                        row_marker=row_info,
                    )
                    _terminalize_candidate(
                        row_info,
                        status="failed",
                        reason=CandidateTerminalReason.UNCLASSIFIED,
                    )
                    continue
                except ResultsPageRecoveryError:
                    if _results_page_available(page, allow_no_results=False):
                        continue
                    _mark_row_seen(seen_keys, row_info)
                    raise BrowserClosedDuringKeyword(page_num=page_num, message=str(exc)) from exc
                except BrowserClosedDuringKeyword:
                    _mark_row_seen(seen_keys, row_info)
                    raise
            except ResultsPageRecoveryError:
                if _results_page_available(page, allow_no_results=False):
                    marker_name = str(row_info.get("project_name") or "unknown-row")
                    log_results_debug_snapshot(
                        page,
                        keyword,
                        f"project_restore_skipped:{marker_name}",
                        expected_marker=row_info,
                    )
                    _terminalize_candidate(
                        row_info,
                        status="failed",
                        reason=CandidateTerminalReason.UNCLASSIFIED,
                    )
                    continue
                raise
            except SearchPageStateError as exc:
                if exc.reason in _DETERMINISTIC_NON_RESTART_REASONS:
                    raise
                log_results_debug_snapshot(
                    page,
                    keyword,
                    f"project_restore_site_state_reset:{row_info.get('project_name') or 'unknown-row'}",
                    expected_marker=row_info,
                )
                try:
                    _return_to_results(
                        page,
                        settings,
                        keyword=keyword,
                        target_page_num=page_num,
                        row_marker=row_info,
                    )
                    _terminalize_candidate(
                        row_info,
                        status="failed",
                        reason=CandidateTerminalReason.UNCLASSIFIED,
                    )
                    continue
                except ResultsPageRecoveryError:
                    if _results_page_available(page, allow_no_results=False):
                        continue
                    _mark_row_seen(seen_keys, row_info)
                    raise BrowserClosedDuringKeyword(page_num=page_num, message=str(exc)) from exc
                except SearchPageStateError as nested_exc:
                    if nested_exc.reason in _DETERMINISTIC_NON_RESTART_REASONS:
                        raise
                    _mark_row_seen(seen_keys, row_info)
                    raise BrowserClosedDuringKeyword(page_num=page_num, message=str(exc)) from exc
                except BrowserClosedDuringKeyword:
                    _mark_row_seen(seen_keys, row_info)
                    raise BrowserClosedDuringKeyword(page_num=page_num, message=str(exc)) from exc
            except Exception as exc:
                _raise_browser_closed(exc, page_num)
                raise

        if page_num < settings.max_pages_per_keyword:
            _log_live_progress(
                "pagination_next_start",
                keyword=keyword,
                extra={"page_num": page_num, "next_page_num": page_num + 1},
            )
        advance_kwargs: dict[str, object] = {"page_num": page_num}
        if _callable_accepts_argument(advance_results_page, "expected_scope"):
            advance_kwargs["expected_scope"] = keyword
        advance = advance_results_page(page, settings, **advance_kwargs)
        if advance.outcome is DiscoveryPaginationOutcome.ADVANCED:
            page_num = advance.next_page_num
            _log_live_progress(
                "pagination_next_finished",
                keyword=keyword,
                extra={"page_num": page_num},
            )
            continue
        if advance.outcome in {
            DiscoveryPaginationOutcome.NEXT_CONTROL_HIDDEN,
            DiscoveryPaginationOutcome.NEXT_CLICK_FAILED,
            DiscoveryPaginationOutcome.PAGE_CHANGE_TIMEOUT,
            DiscoveryPaginationOutcome.UNEXPECTED_NO_RESULTS,
            DiscoveryPaginationOutcome.SITE_ERROR,
        }:
            pagination_error = PaginationScanError(outcome=advance.outcome)
            _log_live_progress(
                "pagination_failed",
                keyword=keyword,
                extra={
                    "page_num": page_num,
                    "pagination_outcome": advance.outcome.value,
                    "failure_code": pagination_error.failure_code.value,
                },
            )
            raise pagination_error
        scan.terminal_page = page_num
        scan.pagination_outcome = advance.outcome
        _log_live_progress(
            "pagination_terminal",
            keyword=keyword,
            extra={
                "page_num": page_num,
                "pagination_outcome": advance.outcome.value,
            },
        )
        break
    _log_live_progress(
        "keyword_scan_summary",
        keyword=keyword,
        extra=scan.to_summary_event(),
    )
    return results


def _raise_browser_closed(exc: Exception, page_num: int) -> None:
    if "has been closed" in str(exc):
        raise BrowserClosedDuringKeyword(page_num=page_num) from exc


def _callable_accepts_argument(func: Callable[..., object], argument_name: str) -> bool:
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        return True
    if argument_name in signature.parameters:
        return True
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    )


def _mark_row_seen(seen_keys: set[str], row_info: dict[str, object] | None) -> None:
    if not row_info:
        return
    seen_keys.add(
        str(row_info.get("project_number") or row_info.get("project_name") or "").casefold()
    )


def _is_recovery_browser_error(exc: Exception) -> bool:
    message = str(exc or "")
    return any(marker in message for marker in RECOVERY_BROWSER_ERROR_MARKERS)


def _run_project_extraction_with_timeout(
    action,
    *,
    timeout_s: float,
    keyword: str,
    row_marker: dict[str, object] | None = None,
):
    if timeout_s <= 0 or not _can_use_signal_timeout():
        return action()
    marker_name = str((row_marker or {}).get("project_name") or "unknown-row")
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)

    def _handle_timeout(signum, frame) -> None:
        raise ProjectExtractionTimeout(
            f"project detail extraction timed out after {timeout_s:.1f}s "
            f"for keyword '{keyword}' ({marker_name})"
        )

    signal.signal(signal.SIGALRM, _handle_timeout)
    signal.setitimer(signal.ITIMER_REAL, timeout_s)
    try:
        return action()
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_timer[0] > 0:
            signal.setitimer(signal.ITIMER_REAL, previous_timer[0], previous_timer[1])


def _can_use_signal_timeout() -> bool:
    return (
        threading.current_thread() is threading.main_thread()
        and hasattr(signal, "SIGALRM")
        and hasattr(signal, "setitimer")
        and hasattr(signal, "getitimer")
    )


def restore_results_page(
    page,
    keyword: str,
    target_page_num: int,
    settings: BrowserDiscoverySettings,
    *,
    deadline: float | None = None,
) -> None:
    if deadline is not None:
        verified = search_keyword(page, keyword, settings, deadline=deadline)
    else:
        verified = search_keyword(page, keyword, settings)
    if (
        isinstance(verified, VerifiedSearchResult) and verified.state == "no_results"
    ) or is_no_results_page(page):
        raise SearchPageStateError(
            f"results page returned no results while restoring page {target_page_num}",
            reason=SearchFailureReason.RESULTS_TIMEOUT,
            stage=SearchStage.RESTORE,
        )
    requested_page = max(target_page_num, 1)
    current_page = 1
    current_marker = _safe_results_page_marker(page)

    def _require_physical_page(
        marker: dict[str, str | int],
        *,
        expected_page: int,
    ) -> None:
        active_page = _parse_active_page_int(marker.get("active_page"))
        if active_page is None:
            return
        if active_page != expected_page:
            raise SearchPageStateError(
                f"results page marker {active_page!r} did not reach physical page "
                f"{expected_page} during restore page {target_page_num}",
                reason=SearchFailureReason.PAGINATION_PROGRESS_INVALID,
                stage=SearchStage.RESTORE,
            )

    _require_physical_page(current_marker, expected_page=current_page)
    if requested_page == 1:
        return

    restore_settings = replace(
        settings,
        max_pages_per_keyword=max(settings.max_pages_per_keyword, requested_page),
    )
    while current_page < requested_page:
        advance = advance_results_page(
            page,
            restore_settings,
            page_num=current_page,
            expected_scope=keyword,
            deadline=deadline,
        )
        if advance.outcome is DiscoveryPaginationOutcome.SITE_ERROR:
            raise SearchPageStateError(
                f"e-GP site error after restore page {target_page_num}: "
                "ระบบเกิดข้อผิดพลาด กรุณาตรวจสอบ",
                reason=SearchFailureReason.SITE_ERROR_TOAST,
                stage=SearchStage.RESTORE,
            )
        if advance.outcome is not DiscoveryPaginationOutcome.ADVANCED:
            raise SearchPageStateError(
                f"results page did not reach restore page {target_page_num} "
                f"(outcome={advance.outcome.value})",
                reason=SearchFailureReason.PAGINATION_PROGRESS_INVALID,
                stage=SearchStage.RESTORE,
            )
        next_page = current_page + 1
        if advance.next_page_num != next_page:
            raise SearchPageStateError(
                f"results page jumped to {advance.next_page_num} while restoring "
                f"page {target_page_num}",
                reason=SearchFailureReason.PAGINATION_PROGRESS_INVALID,
                stage=SearchStage.RESTORE,
            )
        current_marker = _safe_results_page_marker(page)
        _require_physical_page(current_marker, expected_page=next_page)
        current_page = next_page
    if current_page < requested_page:
        raise SearchPageStateError(
            f"results page did not reach restore page {target_page_num}",
            reason=SearchFailureReason.PAGINATION_PROGRESS_INVALID,
            stage=SearchStage.RESTORE,
        )


def _extract_search_row(row, columns: dict[str, int]) -> dict[str, object] | None:
    cells = row.query_selector_all("td")
    if len(cells) <= max(columns.values()):
        return None
    status_text = cells[columns["status"]].inner_text().strip()
    if not is_discoverable_stage_status(status_text):
        return None
    search_name = cells[columns["project_name"]].inner_text().strip()
    project_number = _extract_project_number_from_text(row.inner_text())
    row_marker = _build_results_row_marker(cells, columns)
    if project_number and not row_marker.get("project_number"):
        row_marker["project_number"] = project_number
    organization_name = (
        cells[columns["organization"]].inner_text().strip() if "organization" in columns else ""
    )
    return {
        "search_name": search_name,
        "project_name": search_name,
        "organization_name": organization_name,
        "project_number": project_number,
        "source_status_text": status_text,
        "row_marker": row_marker,
    }


def _build_results_row_marker(cells, columns: dict[str, int]) -> dict[str, str]:
    project_name = cells[columns["project_name"]].inner_text().strip()
    organization_name = (
        cells[columns["organization"]].inner_text().strip() if "organization" in columns else ""
    )
    budget_text = cells[columns["budget"]].inner_text().strip() if "budget" in columns else ""
    source_status_text = cells[columns["status"]].inner_text().strip()
    signature_indices = sorted(
        {
            columns[field]
            for field in ("organization", "purchasing_unit", "project_name", "budget", "status")
            if field in columns
        }
    )
    return {
        "organization_name": organization_name,
        "project_name": project_name,
        "project_number": _extract_project_number_from_text(project_name) or "",
        "budget_text": budget_text,
        "source_status_text": source_status_text,
        "visible_signature": " || ".join(
            _compact_visible_text(cells[i].inner_text().strip()) for i in signature_indices
        ),
    }


def _row_marker_matches(current: dict[str, str], expected: dict[str, object]) -> bool:
    current_project_number = _normalize_project_number(current.get("project_number"))
    expected_project_number = _normalize_project_number(str(expected.get("project_number") or ""))
    if current_project_number and expected_project_number:
        return current_project_number == expected_project_number
    current_signature = _compact_visible_text(current.get("visible_signature"))
    expected_signature = _compact_visible_text(str(expected.get("visible_signature") or ""))
    if current_signature and expected_signature:
        return current_signature == expected_signature
    return (
        _compact_visible_text(current.get("organization_name"))
        == _compact_visible_text(str(expected.get("organization_name") or ""))
        and _compact_visible_text(current.get("project_name"))
        == _compact_visible_text(str(expected.get("project_name") or ""))
        and _compact_visible_text(current.get("source_status_text"))
        == _compact_visible_text(str(expected.get("source_status_text") or ""))
    )


def _normalize_project_number(value: str | None) -> str:
    return re.sub(r"[^0-9A-Za-z-]+", "", value or "")


def _extract_project_number_from_text(value: str | None) -> str | None:
    match = re.search(r"เลขที่โครงการ\s*[:：]?\s*([0-9A-Za-z-]+)", value or "")
    if not match:
        return None
    project_number = _normalize_project_number(match.group(1))
    return project_number or None


def _score_row_marker_candidate(current: dict[str, str], expected: dict[str, object]) -> int:
    current_project_number = _normalize_project_number(current.get("project_number"))
    expected_project_number = _normalize_project_number(str(expected.get("project_number") or ""))
    if current_project_number and expected_project_number:
        return 100 if current_project_number == expected_project_number else 0
    score = 0
    if _compact_visible_text(current.get("project_name")) == _compact_visible_text(
        str(expected.get("project_name") or "")
    ):
        score += 40
    if _compact_visible_text(current.get("organization_name")) == _compact_visible_text(
        str(expected.get("organization_name") or "")
    ):
        score += 20
    if _compact_visible_text(current.get("source_status_text")) == _compact_visible_text(
        str(expected.get("source_status_text") or "")
    ):
        score += 20
    if _compact_visible_text(current.get("budget_text")) == _compact_visible_text(
        str(expected.get("budget_text") or "")
    ):
        score += 10
    return score


def _resolve_results_row_index(page, row_marker: dict[str, object]) -> int | None:
    table = find_results_table(page)
    if table is None:
        return None
    columns = resolve_results_columns(table)
    expected_marker = row_marker.get("row_marker")
    if isinstance(expected_marker, dict):
        marker_payload: dict[str, object] = expected_marker
    else:
        marker_payload = row_marker
    ranked_candidates: list[tuple[int, int]] = []
    eligible_index = 0
    for row in get_results_rows(page):
        row_payload = _extract_search_row(row, columns)
        if row_payload is None:
            continue
        current_marker = row_payload.get("row_marker")
        if isinstance(current_marker, dict) and _row_marker_matches(current_marker, marker_payload):
            return eligible_index
        if isinstance(current_marker, dict):
            ranked_candidates.append(
                (_score_row_marker_candidate(current_marker, marker_payload), eligible_index)
            )
        eligible_index += 1
    if not ranked_candidates:
        return None
    ranked_candidates.sort(reverse=True)
    best_score, best_index = ranked_candidates[0]
    if best_score < 70:
        return None
    if sum(1 for score, _ in ranked_candidates if score == best_score) > 1:
        return None
    return best_index


def _expected_marker_payload(expected_marker: dict[str, object] | None) -> dict[str, object] | None:
    if not expected_marker:
        return None
    nested_marker = expected_marker.get("row_marker")
    if isinstance(nested_marker, dict):
        return nested_marker
    return expected_marker


def _format_expected_marker(expected_marker: dict[str, object] | None) -> dict[str, str]:
    marker_payload = _expected_marker_payload(expected_marker)
    if not marker_payload:
        return {}
    fields = (
        "project_name",
        "organization_name",
        "project_number",
        "budget_text",
        "source_status_text",
        "visible_signature",
    )
    return {
        field: str(marker_payload.get(field) or "").strip()
        for field in fields
        if str(marker_payload.get(field) or "").strip()
    }


def _build_candidate_row_snapshot(
    page,
    expected_marker: dict[str, object] | None,
    *,
    candidate_limit: int = 3,
) -> list[dict[str, object]]:
    marker_payload = _expected_marker_payload(expected_marker)
    if not marker_payload:
        return []
    candidates: list[dict[str, object]] = []
    eligible_index = 0
    table = find_results_table(page)
    if table is None:
        return []
    try:
        columns = resolve_results_columns(table)
    except ResultsColumnsError:
        return []
    for row in get_results_rows(page):
        row_payload = _extract_search_row(row, columns)
        if row_payload is None:
            continue
        current_marker = row_payload.get("row_marker")
        if not isinstance(current_marker, dict):
            eligible_index += 1
            continue
        candidates.append(
            {
                "eligible_index": eligible_index,
                "score": _score_row_marker_candidate(current_marker, marker_payload),
                "project_name": str(current_marker.get("project_name") or ""),
                "organization_name": str(current_marker.get("organization_name") or ""),
                "project_number": str(current_marker.get("project_number") or ""),
                "budget_text": str(current_marker.get("budget_text") or ""),
                "source_status_text": str(current_marker.get("source_status_text") or ""),
            }
        )
        eligible_index += 1
    candidates.sort(
        key=lambda candidate: (int(candidate["score"]), -int(candidate["eligible_index"])),
        reverse=True,
    )
    return candidates[:candidate_limit]


def open_and_extract_project(
    *,
    page,
    row_index: int,
    keyword: str,
    search_name: str | None = None,
    include_documents: bool = False,
    source_status_text: str = TARGET_STATUS,
    outcome_sink: DetailOutcomeSink | None = None,
) -> dict[str, object] | None:
    def _record_reason(reason: ProjectDetailReason) -> None:
        if outcome_sink is not None:
            outcome_sink.reason = reason

    _log_live_progress(
        "project_detail_click_start",
        keyword=keyword,
        row_marker={"row_index": row_index, "source_status_text": source_status_text},
    )
    if not navigate_to_project_by_row(page, row_index):
        _log_live_progress(
            "project_detail_click_failed",
            keyword=keyword,
            row_marker={"row_index": row_index, "source_status_text": source_status_text},
        )
        _record_reason(ProjectDetailReason.NAVIGATION_FAILURE)
        return None
    _log_live_progress(
        "project_detail_click_finished",
        keyword=keyword,
        row_marker={"row_index": row_index, "source_status_text": source_status_text},
    )
    _logged_sleep(2)
    if status_indicates_preliminary_pricing(source_status_text):
        _log_live_progress(
            "project_detail_skipped_preliminary_pricing",
            keyword=keyword,
            row_marker={"row_index": row_index, "source_status_text": source_status_text},
        )
        _record_reason(ProjectDetailReason.OUT_OF_SCOPE_STAGE)
        return None
    _log_live_progress(
        "project_detail_extract_start",
        keyword=keyword,
        row_marker={"row_index": row_index, "source_status_text": source_status_text},
    )
    detail = extract_project_info(page)
    detail_reason = classify_detail_page(page, detail)
    if detail_reason is not ProjectDetailReason.VALID:
        # F3: the anomaly progress stage is emitted once, by the caller, only when
        # the row is terminal (post-retry). Emitting it here would poison a run
        # whose transient failure recovers on the bounded retry.
        _record_reason(detail_reason)
        return None
    project_name = detail.get("project_name") or ""
    organization_name = detail.get("organization") or ""
    project_number = detail.get("project_number") or ""
    if not project_name or not organization_name or not project_number:
        _record_reason(ProjectDetailReason.MISSING_REQUIRED_FIELDS)
        return None
    _record_reason(ProjectDetailReason.VALID)
    project_marker = {
        "row_index": row_index,
        "source_status_text": source_status_text,
        "project_name": str(project_name),
        "organization_name": str(organization_name),
        "project_number": str(detail.get("project_number") or ""),
    }
    _log_live_progress(
        "project_detail_extract_finished", keyword=keyword, row_marker=project_marker
    )
    proposal_submission_date = _normalize_buddhist_date(detail.get("proposal_submission_date"))
    budget_amount = _normalize_budget(detail.get("budget"))
    procurement_method_text = str(detail.get("procurement_method") or "")
    project_state = _infer_project_state(
        project_name=project_name,
        organization_name=organization_name,
        procurement_method_text=procurement_method_text,
    )
    source_page_text = _build_source_page_text(page)
    if include_documents:
        _log_live_progress("project_documents_start", keyword=keyword, row_marker=project_marker)
    collection_error: str | None = None
    if include_documents:
        try:
            downloaded_documents: Sequence[dict[str, object]] = collect_downloaded_documents(
                page,
                source_status_text=source_status_text,
                source_page_text=source_page_text,
                project_state=project_state,
            )
        except TimeoutError as exc:
            downloaded_documents = []
            document_collection_status: str | None = DOCUMENT_COLLECTION_TIMEOUT
            document_collection_reason: str | None = DOCUMENT_COLLECTION_TIMEOUT_REASON
            collection_error = sanitize_failure_reason(str(exc), maximum=256)
        except Exception as exc:
            downloaded_documents = []
            document_collection_status = DOCUMENT_COLLECTION_FAILED
            document_collection_reason = DOCUMENT_COLLECTION_FAILED_REASON
            collection_error = sanitize_failure_reason(str(exc), maximum=256)
        else:
            document_collection_status, document_collection_reason = (
                _resolve_document_collection_outcome(downloaded_documents)
            )
    else:
        downloaded_documents = []
        document_collection_status, document_collection_reason = (None, None)
    if include_documents:
        _log_live_progress(
            "project_documents_finished",
            keyword=keyword,
            row_marker=project_marker,
            extra={
                "document_count": len(downloaded_documents),
                "document_collection_status": document_collection_status,
                **(
                    {"document_collection_reason": document_collection_reason}
                    if document_collection_reason is not None
                    else {}
                ),
            },
        )
    resolved_search_name = str(search_name or "").strip() or project_name
    procurement_type = _infer_procurement_type(
        project_name=project_name,
        organization_name=organization_name,
        procurement_method_text=procurement_method_text,
    )
    payload: dict[str, object] = {
        "keyword": keyword,
        "project_name": project_name,
        "organization_name": organization_name,
        "project_number": detail.get("project_number") or None,
        "search_name": resolved_search_name,
        "detail_name": project_name,
        "proposal_submission_date": proposal_submission_date,
        "budget_amount": budget_amount,
        "procurement_type": procurement_type,
        "project_state": project_state,
        "downloaded_documents": downloaded_documents,
        "source_status_text": source_status_text,
        "raw_snapshot": {
            "keyword": keyword,
            "project_name": project_name,
            "search_name": resolved_search_name,
            "detail_name": project_name,
            "organization_name": organization_name,
            "project_number": detail.get("project_number") or None,
            "proposal_submission_date": proposal_submission_date,
            "budget_amount": budget_amount,
            "procurement_type": procurement_type,
            "project_state": project_state,
            "procurement_method": procurement_method_text,
            "source_status_text": source_status_text,
        },
    }
    return _project_downloaded_documents_to_payload(
        payload,
        downloaded_documents,
        include_collection_status=include_documents,
        status_override=document_collection_status if include_documents else None,
        reason_override=document_collection_reason if include_documents else None,
        error_override=collection_error if include_documents else None,
    )


def _document_snapshot_list(
    downloaded_documents: Sequence[dict[str, object]],
) -> list[dict[str, object]]:
    snapshots: list[dict[str, object]] = []
    for document in downloaded_documents:
        if not isinstance(document, Mapping):
            continue
        entry: dict[str, object] = {
            "file_name": (
                sanitize_provenance_text(document.get("file_name"), maximum=256)
                if document.get("file_name") is not None
                else None
            ),
            "source_label": (
                sanitize_provenance_text(document.get("source_label"), maximum=256)
                if document.get("source_label") is not None
                else None
            ),
            "source_status_text": (
                sanitize_provenance_text(document.get("source_status_text"), maximum=256)
                if document.get("source_status_text") is not None
                else None
            ),
            "source_page_text": (
                sanitize_provenance_text(document.get("source_page_text"), maximum=4096)
                if document.get("source_page_text") is not None
                else None
            ),
            "project_state": (
                sanitize_provenance_text(document.get("project_state"), maximum=64)
                if document.get("project_state") is not None
                else None
            ),
        }
        entry.update(sanitize_verification_metadata(document))
        for prov_key, max_len in (
            ("parent_section_label", 256),
            ("source_target_key", 128),
            ("original_file_name", 256),
        ):
            if prov_key in document and document.get(prov_key) is not None:
                entry[prov_key] = sanitize_provenance_text(document.get(prov_key), maximum=max_len)
        for enum_key in ("observed_phase_context", "acquisition_outcome"):
            if enum_key in document and document.get(enum_key) is not None:
                entry[enum_key] = sanitize_provenance_text(document.get(enum_key), maximum=32)
        snapshots.append(entry)
    return snapshots


def _resolve_document_collection_outcome(
    downloaded_documents: Sequence[dict[str, object]],
) -> tuple[str, str | None]:
    if isinstance(downloaded_documents, DocumentCollectionResult):
        status = downloaded_documents.status
        if status == DOCUMENT_COLLECTION_SUCCEEDED:
            return DOCUMENT_COLLECTION_SUCCEEDED, None
        if status == DOCUMENT_COLLECTION_TIMEOUT:
            return (
                DOCUMENT_COLLECTION_TIMEOUT,
                downloaded_documents.reason or DOCUMENT_COLLECTION_TIMEOUT_REASON,
            )
        if status == DOCUMENT_COLLECTION_FAILED:
            return (
                DOCUMENT_COLLECTION_FAILED,
                downloaded_documents.reason or DOCUMENT_COLLECTION_FAILED_REASON,
            )
        return (
            DOCUMENT_COLLECTION_NO_DOCUMENTS,
            downloaded_documents.reason or DOCUMENT_COLLECTION_EMPTY_REASON,
        )
    if not downloaded_documents:
        return DOCUMENT_COLLECTION_NO_DOCUMENTS, DOCUMENT_COLLECTION_EMPTY_REASON
    for document in downloaded_documents:
        if not isinstance(document, Mapping):
            return DOCUMENT_COLLECTION_FAILED, "invalid_input"
        if "file_bytes" in document:
            file_name = document.get("file_name")
            file_bytes = document.get("file_bytes")
            if not isinstance(file_name, str) or not isinstance(file_bytes, bytes):
                return DOCUMENT_COLLECTION_FAILED, "invalid_input"
            try:
                validate_artifact(file_bytes, file_name=file_name)
            except ArtifactValidationError as exc:
                return DOCUMENT_COLLECTION_FAILED, exc.reason
            except (TypeError, ValueError):
                return DOCUMENT_COLLECTION_FAILED, "invalid_input"
    return DOCUMENT_COLLECTION_SUCCEEDED, None


def _mark_document_collection_status(
    payload: dict[str, object],
    *,
    status: str,
    reason: str | None = None,
    error: str | None = None,
    target_outcomes: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    safe_reason = sanitize_failure_reason(reason, maximum=256) if reason else None
    safe_error = sanitize_failure_reason(error, maximum=256) if error else None
    updated = dict(payload)
    updated["document_collection_status"] = status
    if safe_reason:
        updated["document_collection_reason"] = safe_reason
    elif "document_collection_reason" in updated:
        updated.pop("document_collection_reason", None)
    if safe_error:
        updated["document_collection_error"] = safe_error
    elif "document_collection_error" in updated:
        updated.pop("document_collection_error", None)
    if target_outcomes is not None:
        updated["document_collection_targets"] = target_outcomes
    raw_snapshot = dict(updated.get("raw_snapshot") or {})
    raw_snapshot["document_collection_status"] = status
    if safe_reason:
        raw_snapshot["document_collection_reason"] = safe_reason
    else:
        raw_snapshot.pop("document_collection_reason", None)
    if safe_error:
        raw_snapshot["document_collection_error"] = safe_error
    else:
        raw_snapshot.pop("document_collection_error", None)
    if target_outcomes is not None:
        raw_snapshot["document_collection_targets"] = target_outcomes
    updated["raw_snapshot"] = raw_snapshot
    return updated


def _project_downloaded_documents_to_payload(
    payload: dict[str, object],
    downloaded_documents: Sequence[dict[str, object]],
    *,
    include_collection_status: bool = True,
    status_override: str | None = None,
    reason_override: str | None = None,
    error_override: str | None = None,
) -> dict[str, object]:
    updated = dict(payload)
    updated["downloaded_documents"] = downloaded_documents

    if status_override is not None:
        collection_status: str | None = status_override
        collection_reason: str | None = reason_override
    elif include_collection_status or isinstance(downloaded_documents, DocumentCollectionResult):
        collection_status, collection_reason = _resolve_document_collection_outcome(
            downloaded_documents
        )
    else:
        collection_status, collection_reason = (None, None)

    target_outcomes = (
        [
            {
                **summary_item,
                "reason": (
                    sanitize_failure_reason(summary_item["reason"], maximum=256) or None
                    if summary_item.get("reason") is not None
                    else None
                ),
            }
            for outcome in downloaded_documents.target_outcomes
            for summary_item in (outcome.to_summary_dict(),)
        ]
        if isinstance(downloaded_documents, DocumentCollectionResult)
        else None
    )

    raw_snapshot = dict(updated.get("raw_snapshot") or {})
    has_top_project_state = "project_state" in updated and updated.get("project_state") is not None
    top_project_state = str(updated.get("project_state") or "") if has_top_project_state else ""
    snapshot_project_state = (
        str(raw_snapshot.get("project_state") or "")
        if raw_snapshot.get("project_state") is not None
        else ""
    )
    effective_project_state = top_project_state or snapshot_project_state

    summary = summarize_artifact_evidence(
        documents=downloaded_documents,
        trust_classified_fields=False,
        default_source_status_text=str(updated.get("source_status_text") or ""),
        default_project_state=effective_project_state or None,
        collection_status=collection_status,
        target_outcomes=target_outcomes or (),
    )
    pre_tor_states = {
        "",
        ProjectState.DISCOVERED.value,
        ProjectState.OPEN_INVITATION.value,
        ProjectState.OPEN_CONSULTING.value,
        ProjectState.OPEN_PUBLIC_HEARING.value,
    }
    inferred_public_hearing = (
        summary.has_draft_tor
        and not summary.has_final_tor
        and effective_project_state in pre_tor_states
        and ("project_state" in updated or bool(effective_project_state))
    )
    if inferred_public_hearing:
        top_project_state = ProjectState.OPEN_PUBLIC_HEARING.value
        effective_project_state = ProjectState.OPEN_PUBLIC_HEARING.value

    evidence_dict = summary.to_dict()
    if inferred_public_hearing:
        updated["project_state"] = top_project_state
    elif top_project_state:
        updated["project_state"] = top_project_state
    updated["artifact_bucket"] = summary.artifact_bucket.value
    updated["artifact_evidence"] = evidence_dict

    if inferred_public_hearing:
        raw_snapshot["project_state"] = effective_project_state
    elif top_project_state:
        raw_snapshot["project_state"] = top_project_state
    raw_snapshot["artifact_bucket"] = summary.artifact_bucket.value
    raw_snapshot["artifact_evidence"] = dict(evidence_dict)
    raw_snapshot["downloaded_documents"] = _document_snapshot_list(downloaded_documents)
    updated["raw_snapshot"] = raw_snapshot

    if include_collection_status and collection_status is not None:
        updated = _mark_document_collection_status(
            updated,
            status=collection_status,
            reason=collection_reason,
            error=error_override,
            target_outcomes=target_outcomes,
        )
    return updated


def _apply_downloaded_documents_to_payload(
    payload: dict[str, object],
    downloaded_documents: Sequence[dict[str, object]],
) -> dict[str, object]:
    return _project_downloaded_documents_to_payload(
        payload,
        downloaded_documents,
        include_collection_status=False,
    )


def _collect_documents_for_payload(
    page,
    *,
    payload: dict[str, object],
    keyword: str,
    timeout_s: float,
) -> dict[str, object]:
    project_marker = {
        "project_name": str(payload.get("project_name") or ""),
        "organization_name": str(payload.get("organization_name") or ""),
        "project_number": str(payload.get("project_number") or ""),
        "source_status_text": str(payload.get("source_status_text") or ""),
    }
    _log_live_progress("project_documents_start", keyword=keyword, row_marker=project_marker)
    started_at = time.monotonic()
    try:
        downloaded_documents = collect_downloaded_documents(
            page,
            source_status_text=str(payload.get("source_status_text") or ""),
            source_page_text=_build_source_page_text(page),
            project_state=(
                str(payload["project_state"]) if payload.get("project_state") is not None else None
            ),
        )
    except TimeoutError as exc:
        elapsed_ms = int((time.monotonic() - started_at) * 1000)
        _log_live_progress(
            "project_documents_timeout",
            keyword=keyword,
            row_marker=project_marker,
            extra={
                "timeout_s": timeout_s,
                "elapsed_ms": elapsed_ms,
                "error": str(exc),
            },
        )
        return _project_downloaded_documents_to_payload(
            payload,
            [],
            include_collection_status=True,
            status_override=DOCUMENT_COLLECTION_TIMEOUT,
            reason_override=DOCUMENT_COLLECTION_TIMEOUT_REASON,
            error_override=str(exc),
        )
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - started_at) * 1000)
        _log_live_progress(
            "project_documents_failed",
            keyword=keyword,
            row_marker=project_marker,
            extra={
                "elapsed_ms": elapsed_ms,
                "error": str(exc),
            },
        )
        return _project_downloaded_documents_to_payload(
            payload,
            [],
            include_collection_status=True,
            status_override=DOCUMENT_COLLECTION_FAILED,
            reason_override=DOCUMENT_COLLECTION_FAILED_REASON,
            error_override=str(exc),
        )

    elapsed_ms = int((time.monotonic() - started_at) * 1000)
    updated_payload = _project_downloaded_documents_to_payload(
        payload,
        downloaded_documents,
        include_collection_status=True,
    )
    document_collection_status = str(updated_payload.get("document_collection_status") or "")
    document_collection_reason = (
        str(updated_payload["document_collection_reason"])
        if updated_payload.get("document_collection_reason") is not None
        else None
    )
    _log_live_progress(
        "project_documents_finished",
        keyword=keyword,
        row_marker=project_marker,
        extra={
            "document_count": len(downloaded_documents),
            "document_collection_status": document_collection_status,
            **(
                {"document_collection_reason": document_collection_reason}
                if document_collection_reason is not None
                else {}
            ),
            "elapsed_ms": elapsed_ms,
        },
    )
    return updated_payload


def classify_detail_page(page, detail: dict[str, str]) -> ProjectDetailReason:
    """Classify a project-detail page into a typed reason (F3).

    Replaces the boolean ``_detail_page_is_invalid``. Order matters: a definitive
    rejection page and a returned results page are checked *before* header-
    placeholder detection so blank fields on a results page classify
    ``RESULTS_PAGE_RETURNED`` (retryable), and truly-blank fields fall through to
    ``VALID`` so the caller's missing-required-fields check can classify them.
    ``""`` is deliberately NOT in the placeholder set.
    """
    try:
        body_text = page.inner_text("body")
    except Exception:
        body_text = ""
    if "ข้อความปฎิเสธ" in body_text or "E1530" in body_text:
        return ProjectDetailReason.REJECTION_PAGE
    if (
        _compact_visible_text(body_text)
        and "จำนวนโครงการที่พบ" in body_text
        and "/procurement/" not in page.url
    ):
        return ProjectDetailReason.RESULTS_PAGE_RETURNED
    placeholder_values = {
        "ชื่อโครงการ",
        "ชื่อหน่วยงาน",
        "เลขที่โครงการ",
        "วิธีการจัดชื้อจัดจ้าง",
    }
    project_name = str(detail.get("project_name") or "").strip()
    organization = str(detail.get("organization") or "").strip()
    project_number = str(detail.get("project_number") or "").strip()
    if (
        project_name in placeholder_values
        or organization in placeholder_values
        or project_number in placeholder_values
    ):
        return ProjectDetailReason.PLACEHOLDER_DETAIL
    if project_name and _compact_visible_text(project_name) in {
        _compact_visible_text("วงเงินงบประมาณ (บาท) สถานะโครงการ ดูข้อมูล"),
        _compact_visible_text("ชื่อโครงการ วงเงินงบประมาณ (บาท) สถานะโครงการ ดูข้อมูล"),
    }:
        return ProjectDetailReason.PLACEHOLDER_DETAIL
    return ProjectDetailReason.VALID


def _find_bundled_chromium() -> str | None:
    """Locate the Playwright-bundled Chromium binary, if installed."""
    configured_root = os.getenv("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    caches = [Path(configured_root)] if configured_root else []
    caches.append(Path.home() / ".cache" / "ms-playwright")
    patterns = (
        "chromium-*/chrome-linux64/chrome",
        "chromium-*/chrome-linux/chrome",
        "chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium",
    )
    for cache in caches:
        if not cache.is_dir():
            continue
        for pattern in patterns:
            for candidate in sorted(cache.glob(pattern)):
                if candidate.exists():
                    return str(candidate)
    return None


def resolve_chrome_binary(configured: str | None) -> str:
    """Resolve the Chrome/Chromium binary to launch.

    Priority: explicit EGP_BROWSER_CHROME_PATH env > the configured path if it
    actually exists > the Playwright-bundled Chromium > the configured path
    (so a clear "not found" error surfaces).
    """
    env_override = os.getenv("EGP_BROWSER_CHROME_PATH", "").strip()
    if env_override:
        return env_override
    if configured and Path(configured).exists():
        return configured
    bundled = _find_bundled_chromium()
    if bundled:
        return bundled
    return configured or ""


def build_chrome_launch_command(
    settings: BrowserDiscoverySettings,
    chrome_path: str,
) -> list[str]:
    """Build the Chrome launch argv, with optional proxy and Xvfb wrapping.

    Defaults reproduce the proven macOS-dev launch exactly. When ``use_xvfb`` is
    set (Linux/server), Chrome runs headful inside a virtual display and gains
    ``--no-sandbox`` (required when running as root in a container).
    """
    chrome_args = [
        chrome_path,
        f"--remote-debugging-port={settings.cdp_port}",
        f"--user-data-dir={settings.browser_profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--window-size=1280,900",
        "--disable-features=DownloadBubble",
    ]
    if settings.use_xvfb:
        # --no-sandbox: required when running as root in a container.
        # --disable-dev-shm-usage: Chrome's default /dev/shm is 64MB in Docker,
        # which crashes the renderer on heavy SPA pages; use /tmp instead.
        chrome_args[1:1] = ["--no-sandbox", "--disable-dev-shm-usage"]
    if settings.proxy_server:
        chrome_args.append(f"--proxy-server={settings.proxy_server}")
    if settings.use_xvfb:
        return ["xvfb-run", "-a", "-s", "-screen 0 1280x900x24", *chrome_args]
    return chrome_args


def redact_proxy_for_log(proxy: str | None) -> str | None:
    """Mask any ``user:pass@`` credentials in a proxy URL before logging.

    Handles both schemed (``http://user:pass@host``, ``socks5://...``) and
    schemeless (``user:pass@host``) forms.
    """
    if not proxy:
        return proxy
    value = str(proxy)
    if "@" not in value:
        return value
    match = re.match(r"^([a-zA-Z][a-zA-Z0-9+.\-]*://)?(.*)$", value)
    scheme = match.group(1) or ""
    host = match.group(2).split("@", 1)[1]
    return f"{scheme}***@{host}"


_SINGLETON_LOCK_NAMES = ("SingletonLock", "SingletonCookie", "SingletonSocket")


def clear_stale_singleton_locks(profile_dir: Path) -> list[str]:
    """Remove Chrome's leftover ``Singleton*`` lock files from a reused profile.

    Chrome killed under ``xvfb-run`` does not remove these (often dangling)
    symlinks, and they make the NEXT launch fail ("CDP port not reachable").
    Concurrent use of a single profile is prevented elsewhere (dispatcher
    persistent-mode flock; per-run dirs are unique), so any leftover is stale.
    Tolerant of a missing dir / missing files; returns the names removed.
    """
    removed: list[str] = []
    for name in _SINGLETON_LOCK_NAMES:
        path = profile_dir / name
        try:
            if path.is_symlink() or path.exists():
                path.unlink()
                removed.append(name)
        except OSError:
            pass
    return removed


def launch_real_chrome(
    settings: BrowserDiscoverySettings,
    *,
    clear_singleton_locks: bool = False,
    start_new_session: bool = False,
    verify_port_free: bool = False,
) -> subprocess.Popen:
    if verify_port_free and wait_for_local_tcp_listen(
        "127.0.0.1", settings.cdp_port, timeout_seconds=0.05
    ):
        raise RuntimeError(f"cdp_port_occupied:{settings.cdp_port}")
    settings.browser_profile_dir.mkdir(parents=True, exist_ok=True)
    # Only clear at workflow-entry launches (first discovery launch, warm-up,
    # close-check) — a previous RUN's lock is always stale there. The in-run
    # recovery relaunch keeps this off: a just-killed Chrome may not be reaped
    # yet, so its lock is not necessarily stale.
    if clear_singleton_locks:
        cleared = clear_stale_singleton_locks(settings.browser_profile_dir)
        if cleared:
            _logger.info(
                "Cleared stale Chrome singleton lock(s) %s in %s",
                cleared,
                settings.browser_profile_dir,
            )
    chrome_path = resolve_chrome_binary(settings.chrome_path)
    command = build_chrome_launch_command(settings, chrome_path)
    if settings.proxy_server:
        _logger.info(
            "Launching Chrome via proxy %s (xvfb=%s)",
            redact_proxy_for_log(settings.proxy_server),
            settings.use_xvfb,
        )
    popen_kwargs: dict[str, object] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if start_new_session:
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(command, **popen_kwargs)
    wait_for_local_tcp_listen("127.0.0.1", settings.cdp_port, timeout_seconds=15)
    return proc


def connect_playwright_to_chrome(pw, settings: BrowserDiscoverySettings):
    if not wait_for_local_tcp_listen("127.0.0.1", settings.cdp_port, timeout_seconds=15):
        raise RuntimeError(f"Chrome CDP port {settings.cdp_port} is not reachable")
    browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{settings.cdp_port}")
    context = browser.contexts[0] if browser.contexts else browser.new_context()
    context.set_default_timeout(settings.nav_timeout_ms)
    page = context.new_page()
    return browser, page


def wait_for_local_tcp_listen(host: str, port: int, timeout_seconds: float) -> bool:
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    while True:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(0.5)
        try:
            sock.connect((host, int(port)))
            return True
        except OSError:
            pass
        finally:
            sock.close()
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.15)


_FENCE_LOCK = threading.Lock()
_BLOCKED_NAV_URLS: dict[int, list[str]] = {}
_ACTIVE_FENCE_REFCOUNT: dict[int, int] = {}
_ACTIVE_FENCE_CLEANUP: dict[int, Callable[[], None]] = {}
_VALID_ASCII_DNS_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)


_WHATWG_SCHEME_PREFIX_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*):(.*)$", re.DOTALL)


def _resolve_whatwg_redirect_url(base_url: str, location: str) -> str:
    """Resolve an HTTP ``Location`` value using WHATWG special-scheme URL rules.

    Chromium treats backslashes ``\\`` as forward slashes ``/`` prior to ``?``/``#``
    for special schemes (``http``/``https``), strips ASCII C0 controls/spaces at
    boundaries and ASCII tab/CR/LF anywhere, and collapses excess leading slashes
    in special-authority contexts (e.g. ``/\\evil``, ``///evil``, ``http:///evil``,
    or cross-scheme ``https:/evil`` from ``http://``). Python's RFC 3986
    ``urllib.parse.urljoin`` does not normalize these forms, so this helper aligns
    redirect-fence resolution with Chromium's actual dispatch target.
    """
    raw = str(location or "")
    start = 0
    end = len(raw)
    while start < end and ord(raw[start]) <= 0x20:
        start += 1
    while end > start and ord(raw[end - 1]) <= 0x20:
        end -= 1
    cleaned = raw[start:end].replace("\t", "").replace("\r", "").replace("\n", "")
    if not cleaned:
        return urljoin(base_url, "")

    split_idx = len(cleaned)
    for sep in ("?", "#"):
        pos = cleaned.find(sep)
        if pos != -1 and pos < split_idx:
            split_idx = pos
    head = cleaned[:split_idx]
    tail = cleaned[split_idx:]
    norm_head = head.replace("\\", "/")

    base_scheme = urlsplit(base_url).scheme.casefold()
    scheme_match = _WHATWG_SCHEME_PREFIX_RE.match(norm_head)
    if scheme_match is not None:
        loc_scheme = scheme_match.group(1).casefold()
        after_colon = scheme_match.group(2)
        if loc_scheme in {"http", "https"}:
            if after_colon.startswith("//") or loc_scheme != base_scheme:
                return f"{loc_scheme}://{after_colon.lstrip('/')}{tail}"
            return urljoin(base_url, f"{loc_scheme}:{after_colon}{tail}")
        return f"{norm_head}{tail}"

    if norm_head.startswith("//"):
        stripped = norm_head.lstrip("/")
        if base_scheme in {"http", "https"}:
            return f"{base_scheme}://{stripped}{tail}"
        return f"//{stripped}{tail}"

    return urljoin(base_url, f"{norm_head}{tail}")


def is_allowed_egp_navigation_url(
    url: str | None,
    *,
    allow_about_blank: bool = False,
    extra_allowed_hosts: Sequence[str] = (),
) -> bool:
    """Strictly validate that a navigation URL targets an allowed gprocurement.go.th host."""
    raw = str(url or "").strip()
    if not raw:
        return False
    if allow_about_blank and raw.casefold() == "about:blank":
        return True
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return False
    try:
        parsed = urlsplit(raw)
        _ = parsed.port
    except ValueError:
        return False
    if parsed.scheme.casefold() not in {"http", "https"}:
        return False
    # Reject authority delimiter smuggling (e.g. `\` normalized to `/` by WHATWG URL parser,
    # percent-encoded delimiters `%2f`/`%23`/`%40`, or userinfo `@`).
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or "\\" in parsed.netloc
        or "%" in parsed.netloc
    ):
        return False
    hostname = (parsed.hostname or "").casefold()
    if not hostname or len(hostname) > 253 or not _VALID_ASCII_DNS_HOST_RE.fullmatch(hostname):
        return False
    allowed_suffixes = tuple(s.casefold() for s in ALLOWED_EGP_NAVIGATION_HOST_SUFFIXES)
    if any(hostname == suffix or hostname.endswith(f".{suffix}") for suffix in allowed_suffixes):
        return True
    extra = {h.strip().casefold() for h in extra_allowed_hosts if h and h.strip()}
    return hostname in extra


def sanitize_url_host_path(url: str | None) -> str:
    """Return scheme://host[:port]/path with userinfo, query, fragment, and matrix params stripped."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return ""
    scheme = parsed.scheme.casefold()
    hostname = (parsed.hostname or "").casefold()
    if scheme not in {"http", "https"} or not hostname:
        return ""
    host_part = f"{hostname}:{port}" if port is not None else hostname
    raw_path = parsed.path or "/"
    clean_segments: list[str] = []
    for segment in raw_path.split("/"):
        base_segment = segment.split(";", 1)[0]
        if base_segment:
            clean_segments.append(sanitize_provenance_text(base_segment, maximum=80))
    path = "/" + "/".join(clean_segments) if clean_segments else "/"
    return f"{scheme}://{host_part}{path}"


def _record_blocked_navigation(target_ids: Sequence[int], url: str) -> None:
    safe_url = sanitize_url_host_path(url) or "disallowed_url"
    with _FENCE_LOCK:
        for tid in target_ids:
            _BLOCKED_NAV_URLS.setdefault(tid, []).append(safe_url)


def _get_blocked_navigations(page: object) -> list[str]:
    target_ids = [id(page)]
    ctx = getattr(page, "context", None)
    if ctx is not None:
        target_ids.append(id(ctx))
    blocked: list[str] = []
    with _FENCE_LOCK:
        for tid in target_ids:
            blocked.extend(_BLOCKED_NAV_URLS.get(tid, ()))
    return blocked


def _clear_blocked_navigations(target_ids: Sequence[int]) -> None:
    with _FENCE_LOCK:
        for tid in target_ids:
            _BLOCKED_NAV_URLS.pop(tid, None)


def install_allowed_navigation_fence(
    target: Any,
    *,
    on_blocked: Callable[[str], None] | None = None,
    extra_allowed_hosts: Sequence[str] = (),
) -> Callable[[], None]:
    """Install a pre-dispatch navigation fence across main-frame navigations,
    HTTP redirect hops (via Chromium CDP ``Fetch.requestPaused`` at ``Response``
    stage), and popups.

    Reference-counted per context so nested callers reuse the active fence
    without spawning duplicate CDP sessions or wiping blocked-navigation state.
    """
    context = getattr(target, "context", None) or target
    ctx_id = id(context)
    target_ids = [id(target)]
    if ctx_id != id(target):
        target_ids.append(ctx_id)

    route_fn = getattr(context, "route", None)
    unroute_fn = getattr(context, "unroute", None)
    if not callable(route_fn):
        return lambda: None

    with _FENCE_LOCK:
        if ctx_id in _ACTIVE_FENCE_REFCOUNT and on_blocked is None and not extra_allowed_hosts:
            _ACTIVE_FENCE_REFCOUNT[ctx_id] += 1

            def _nested_uninstall() -> None:
                cleanup_to_run: Callable[[], None] | None = None
                with _FENCE_LOCK:
                    remaining = _ACTIVE_FENCE_REFCOUNT.get(ctx_id, 0) - 1
                    if remaining <= 0:
                        _ACTIVE_FENCE_REFCOUNT.pop(ctx_id, None)
                        cleanup_to_run = _ACTIVE_FENCE_CLEANUP.pop(ctx_id, None)
                    else:
                        _ACTIVE_FENCE_REFCOUNT[ctx_id] = remaining
                if cleanup_to_run is not None:
                    cleanup_to_run()

            return _nested_uninstall

    _clear_blocked_navigations(target_ids)
    cdp_sessions: list[Any] = []
    attached_pages: set[int] = set()

    def _is_url_allowed(url: str, *, allow_about_blank: bool = False) -> bool:
        return is_allowed_egp_navigation_url(
            url,
            allow_about_blank=allow_about_blank,
            extra_allowed_hosts=extra_allowed_hosts,
        )

    def _notify_blocked(url: str) -> None:
        _record_blocked_navigation(target_ids, url)
        if on_blocked is not None:
            try:
                on_blocked(url)
            except Exception:
                pass

    def _install_cdp_response_handler(cdp: Any, *, main_frame_id: str | None = None) -> None:
        def _on_request_paused(event: dict[str, Any]) -> None:
            req_id = event.get("requestId")
            if not req_id:
                return
            error_reason = event.get("responseErrorReason")
            if error_reason:
                try:
                    cdp.send(
                        "Fetch.failRequest",
                        {"requestId": req_id, "errorReason": str(error_reason)},
                    )
                except Exception:
                    try:
                        cdp.send("Fetch.continueRequest", {"requestId": req_id})
                    except Exception:
                        pass
                return

            req_obj = event.get("request") or {}
            req_headers = {
                str(k).casefold(): str(v) for k, v in (req_obj.get("headers") or {}).items()
            }
            sec_dest = req_headers.get("sec-fetch-dest", "").casefold()
            frame_id = str(event.get("frameId") or "")
            if sec_dest:
                is_main_frame = sec_dest == "document"
            else:
                is_main_frame = main_frame_id is None or not frame_id or frame_id == main_frame_id

            status = int(event.get("responseStatusCode") or 200)
            headers_list = event.get("responseHeaders") or []
            location_values = [
                str(item.get("value") or "")
                for item in headers_list
                if isinstance(item, Mapping)
                and str(item.get("name") or "").casefold() == "location"
                and str(item.get("value") or "").strip()
            ]
            if is_main_frame and status in {301, 302, 303, 307, 308} and location_values:
                req_url = str(req_obj.get("url") or "")
                for loc in location_values:
                    try:
                        whatwg_url = _resolve_whatwg_redirect_url(req_url, loc)
                        rfc_url = urljoin(req_url, loc.strip())
                        whatwg_allowed = _is_url_allowed(whatwg_url)
                        rfc_allowed = _is_url_allowed(rfc_url)
                    except Exception:
                        _notify_blocked(loc)
                        try:
                            cdp.send(
                                "Fetch.failRequest",
                                {"requestId": req_id, "errorReason": "BlockedByClient"},
                            )
                        except Exception:
                            pass
                        return
                    if not whatwg_allowed or not rfc_allowed:
                        blocked_target = whatwg_url if not whatwg_allowed else rfc_url
                        _notify_blocked(blocked_target)
                        try:
                            cdp.send(
                                "Fetch.failRequest",
                                {"requestId": req_id, "errorReason": "BlockedByClient"},
                            )
                        except Exception:
                            pass
                        return
            try:
                cdp.send("Fetch.continueResponse", {"requestId": req_id})
            except Exception:
                try:
                    cdp.send(
                        "Fetch.failRequest",
                        {"requestId": req_id, "errorReason": "Failed"},
                    )
                except Exception:
                    pass

        cdp.on("Fetch.requestPaused", _on_request_paused)
        cdp.send(
            "Fetch.enable",
            {
                "patterns": [
                    {"resourceType": "Document", "requestStage": "Response"},
                ]
            },
        )

    browser_level_cdp_active = False
    browser_obj = getattr(context, "browser", None)
    new_browser_cdp = getattr(browser_obj, "new_browser_cdp_session", None)
    if callable(new_browser_cdp):
        browser_cdp: Any = None
        try:
            browser_cdp = new_browser_cdp()
            _install_cdp_response_handler(browser_cdp, main_frame_id=None)
            cdp_sessions.append(browser_cdp)
            browser_level_cdp_active = True
        except Exception:
            if browser_cdp is not None:
                try:
                    browser_cdp.detach()
                except Exception:
                    pass
            browser_level_cdp_active = False

    def _attach_cdp_redirect_fence(page_obj: Any) -> bool:
        if browser_level_cdp_active:
            return True
        if page_obj is None:
            return False
        if id(page_obj) in attached_pages:
            return True
        new_cdp = getattr(context, "new_cdp_session", None)
        if not callable(new_cdp):
            return False
        try:
            cdp = new_cdp(page_obj)
        except Exception:
            return False
        main_frame_id: str | None = None
        try:
            tree = cdp.send("Page.getFrameTree")
            main_frame_id = str(tree["frameTree"]["frame"]["id"])
        except Exception:
            main_frame_id = None
        try:
            _install_cdp_response_handler(cdp, main_frame_id=main_frame_id)
        except Exception:
            try:
                cdp.detach()
            except Exception:
                pass
            return False
        cdp_sessions.append(cdp)
        attached_pages.add(id(page_obj))
        return True

    def _handle_route(route: Any) -> None:
        req = route.request
        url = str(req.url or "")
        try:
            is_nav = bool(req.is_navigation_request())
        except Exception:
            is_nav = getattr(req, "resource_type", "") == "document"
        is_main = False
        page_obj = None
        if is_nav:
            try:
                frame = req.frame
                page_obj = frame.page if frame is not None else None
                is_main = page_obj is None or frame == page_obj.main_frame
            except Exception:
                is_main = getattr(req, "resource_type", "") == "document"

        if is_nav and is_main:
            if not _is_url_allowed(url, allow_about_blank=True):
                _notify_blocked(url)
                try:
                    route.abort("blockedbyclient")
                except Exception:
                    pass
                return
            if url.strip().casefold() != "about:blank":
                redirect_fence_ready = browser_level_cdp_active or _attach_cdp_redirect_fence(
                    page_obj
                )
                if not redirect_fence_ready:
                    _notify_blocked(url)
                    try:
                        route.abort("blockedbyclient")
                    except Exception:
                        pass
                    return

        try:
            route.continue_()
        except Exception:
            pass

    route_fn("**/*", _handle_route)
    if target is not context:
        _attach_cdp_redirect_fence(target)
    for existing_page in list(getattr(context, "pages", ()) or ()):
        _attach_cdp_redirect_fence(existing_page)

    page_listener_attached = False
    if callable(getattr(context, "on", None)):
        try:
            context.on("page", _attach_cdp_redirect_fence)
            page_listener_attached = True
        except Exception:
            page_listener_attached = False

    def _teardown() -> None:
        if page_listener_attached:
            remove_listener = getattr(context, "remove_listener", None)
            if callable(remove_listener):
                try:
                    remove_listener("page", _attach_cdp_redirect_fence)
                except Exception:
                    pass
        for cdp in cdp_sessions:
            try:
                cdp.send("Fetch.disable")
            except Exception:
                pass
            try:
                cdp.detach()
            except Exception:
                pass
        if callable(unroute_fn):
            try:
                unroute_fn("**/*", _handle_route)
            except Exception:
                pass
        _clear_blocked_navigations(target_ids)

    tracked_root = on_blocked is None and not extra_allowed_hosts
    if tracked_root:
        with _FENCE_LOCK:
            _ACTIVE_FENCE_REFCOUNT[ctx_id] = 1
            _ACTIVE_FENCE_CLEANUP[ctx_id] = _teardown

    def _uninstall() -> None:
        if not tracked_root:
            _teardown()
            return
        cleanup_to_run: Callable[[], None] | None = None
        with _FENCE_LOCK:
            remaining = _ACTIVE_FENCE_REFCOUNT.get(ctx_id, 0) - 1
            if remaining <= 0:
                _ACTIVE_FENCE_REFCOUNT.pop(ctx_id, None)
                cleanup_to_run = _ACTIVE_FENCE_CLEANUP.pop(ctx_id, None)
            else:
                _ACTIVE_FENCE_REFCOUNT[ctx_id] = remaining
        if cleanup_to_run is not None:
            cleanup_to_run()

    return _uninstall


def _remaining_timeout_ms(default_ms: int, deadline: float | None) -> int:
    if deadline is None:
        return max(1, int(default_ms))
    remaining_s = deadline - time.monotonic()
    if remaining_s <= 0:
        raise SearchPageStateError(
            "operation deadline exceeded",
            reason=SearchFailureReason.RESULTS_TIMEOUT,
            stage=SearchStage.NAVIGATION,
        )
    return max(1, min(int(default_ms), int(math.ceil(remaining_s * 1000))))


def _sleep_with_deadline(seconds: float, deadline: float | None) -> bool:
    if deadline is None:
        _logged_sleep(seconds)
        return True
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    _logged_sleep(min(seconds, remaining))
    return time.monotonic() < deadline


def _rate_limited_page_goto(
    page,
    url: str,
    *,
    wait_until: str,
    timeout: int,
    deadline: float | None = None,
):
    effective_timeout = _remaining_timeout_ms(timeout, deadline)
    return _run_egp_limited_action(
        lambda: page.goto(url, wait_until=wait_until, timeout=effective_timeout),
        deadline=deadline,
    )


def _run_egp_limited_action(action, *, deadline: float | None = None):
    limiter = get_default_rate_limiter()
    try:
        if deadline is not None and _callable_accepts_argument(limiter.acquire, "max_wait_seconds"):
            max_wait = max(0.0, deadline - time.monotonic())
            waited_seconds = limiter.acquire(max_wait_seconds=max_wait)
        else:
            waited_seconds = limiter.acquire()
    except CircuitOpenError:
        _record_egp_request_metric("circuit_open")
        raise
    except TimeoutError as exc:
        _record_egp_request_metric("error")
        raise SearchPageStateError(
            "rate limiter wait exceeded deadline",
            reason=SearchFailureReason.RESULTS_TIMEOUT,
            stage=SearchStage.NAVIGATION,
        ) from exc
    _observe_rate_limiter_wait_metric(waited_seconds)
    try:
        result = action()
    except Exception as exc:
        outcome = _classify_egp_exception(exc)
        limiter.record_outcome(outcome)
        _record_egp_request_metric(outcome)
        raise
    limiter.record_outcome("success")
    _record_egp_request_metric("success")
    return result


def _classify_egp_exception(exc: Exception) -> str:
    if isinstance(exc, CircuitOpenError):
        return "circuit_open"
    message = str(exc).casefold()
    if "429" in message or "too many requests" in message:
        return "429"
    return "error"


def _record_egp_request_metric(outcome: str) -> None:
    try:
        from egp_observability import record_egp_request

        record_egp_request(outcome=outcome)
    except Exception:
        return


def _observe_rate_limiter_wait_metric(duration_seconds: float) -> None:
    try:
        from egp_observability import observe_rate_limiter_wait

        observe_rate_limiter_wait(duration_seconds=duration_seconds)
    except Exception:
        return


def _goto_with_recovery(
    page,
    url: str,
    settings: BrowserDiscoverySettings,
    *,
    retries_remaining: int | None = None,
    deadline: float | None = None,
) -> None:
    retry_budget = (
        settings.search_page_recovery_retries
        if retries_remaining is None
        else max(0, int(retries_remaining))
    )
    try:
        _rate_limited_page_goto(
            page,
            url,
            wait_until="domcontentloaded",
            timeout=settings.nav_timeout_ms,
            deadline=deadline,
        )
        if _get_blocked_navigations(page):
            raise SearchPageStateError(
                "navigation blocked by allowed-host fence",
                reason=SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
                stage=SearchStage.NAVIGATION,
            )
        return
    except SearchPageStateError:
        raise
    except Exception as exc:
        if _get_blocked_navigations(page):
            raise SearchPageStateError(
                "navigation blocked by allowed-host fence",
                reason=SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
                stage=SearchStage.NAVIGATION,
            ) from exc
        if "ERR_ABORTED" not in str(exc) or retry_budget <= 0:
            raise
        if not _sleep_with_deadline(
            exponential_backoff_delay(
                attempt=settings.search_page_recovery_retries - retry_budget,
                base_seconds=1.0,
                max_seconds=5.0,
            ),
            deadline,
        ):
            raise SearchPageStateError(
                "navigation retry deadline exceeded",
                reason=SearchFailureReason.RESULTS_TIMEOUT,
                stage=SearchStage.NAVIGATION,
            ) from exc
        _goto_with_recovery(
            page,
            url,
            settings,
            retries_remaining=retry_budget - 1,
            deadline=deadline,
        )


def _process_group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def close_owned_browser_session(
    *,
    browser=None,
    pw=None,
    chrome_proc: subprocess.Popen | None = None,
    owned_pages: Sequence[Any] = (),
    owns_process_group: bool = False,
    grace_seconds: float = 5.0,
) -> list[str]:
    """Close an owned browser session observably without swallowing failures.

    Attempts every cleanup phase and returns deduplicated bounded error codes.
    An empty list proves browser close, Playwright stop, and owned process exit
    all completed cleanly.
    """
    errors: list[str] = []
    old_sigint = None
    try:
        old_sigint = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    except Exception:
        old_sigint = None

    def _add(code: str) -> None:
        if code not in errors:
            errors.append(code)

    try:
        for owned_page in owned_pages:
            if owned_page is None:
                continue
            try:
                is_closed = getattr(owned_page, "is_closed", None)
                if callable(is_closed) and is_closed():
                    continue
                owned_page.close()
            except Exception:
                _add("owned_page_close_failed")

        if browser is not None:
            try:
                browser.close()
            except Exception:
                _add("browser_close_failed")

        if pw is not None:
            try:
                pw.stop()
            except Exception:
                _add("playwright_stop_failed")

        if chrome_proc is not None:
            pgid: int | None = None
            raw_pid = getattr(chrome_proc, "pid", None)
            if owns_process_group and isinstance(raw_pid, int) and raw_pid > 1:
                try:
                    current_pgid = os.getpgrp()
                except Exception:
                    current_pgid = -1
                if raw_pid != current_pgid:
                    try:
                        candidate_pgid = os.getpgid(raw_pid)
                        if candidate_pgid == raw_pid:
                            pgid = candidate_pgid
                    except ProcessLookupError:
                        if _process_group_exists(raw_pid):
                            pgid = raw_pid
                    except Exception:
                        pgid = None

            def _is_alive() -> bool:
                try:
                    proc_running = chrome_proc.poll() is None
                except Exception:
                    return True
                if proc_running:
                    return True
                if pgid is not None and _process_group_exists(pgid):
                    return True
                return False

            def _wait_for_exit(timeout_s: float) -> None:
                end = time.monotonic() + max(0.05, timeout_s)
                try:
                    if chrome_proc.poll() is None:
                        chrome_proc.wait(timeout=max(0.05, end - time.monotonic()))
                except Exception:
                    pass
                while pgid is not None and _process_group_exists(pgid) and time.monotonic() < end:
                    time.sleep(min(0.02, max(0.005, end - time.monotonic())))

            if _is_alive():
                try:
                    if pgid is not None:
                        try:
                            os.killpg(pgid, signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                    chrome_proc.send_signal(signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except Exception:
                    _add("chrome_terminate_failed")
                _wait_for_exit(grace_seconds)

            if _is_alive():
                try:
                    if pgid is not None:
                        try:
                            os.killpg(pgid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    chrome_proc.kill()
                except ProcessLookupError:
                    pass
                except Exception:
                    _add("chrome_terminate_failed")
                _wait_for_exit(grace_seconds)

            if _is_alive():
                _add("chrome_still_alive")
    finally:
        if old_sigint is not None:
            try:
                signal.signal(signal.SIGINT, old_sigint)
            except Exception:
                pass
    return errors


def safe_shutdown(*, browser=None, pw=None, chrome_proc: subprocess.Popen | None = None) -> None:
    old_sigint = None
    try:
        old_sigint = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    except Exception:
        old_sigint = None
    try:
        if browser is not None:
            try:
                browser.close()
            except BaseException:
                pass
        if pw is not None:
            try:
                pw.stop()
            except BaseException:
                pass
        if chrome_proc is not None:
            try:
                chrome_proc.send_signal(signal.SIGTERM)
                chrome_proc.wait(timeout=5)
            except BaseException:
                try:
                    chrome_proc.kill()
                    chrome_proc.wait(timeout=5)
                except BaseException:
                    pass
    finally:
        if old_sigint is not None:
            try:
                signal.signal(signal.SIGINT, old_sigint)
            except Exception:
                pass


def _element_is_visible_best_effort(element: object) -> bool:
    is_visible = getattr(element, "is_visible", None)
    if callable(is_visible):
        try:
            return bool(is_visible())
        except Exception:
            return False
    return True


def _has_procurement_controls_or_results(page: object) -> bool:
    try:
        if find_results_table(page) is not None:
            return True
    except Exception:
        pass
    try:
        if resolve_procurement_search_controls(page) is not None:
            return True
    except Exception:
        pass
    return False


def _page_requires_search_controls_for_clearance(page: object) -> bool:
    """Return True when page is on the search announcement route or renders a search button."""
    url_path = sanitize_url_host_path(getattr(page, "url", "")).casefold()
    if "/announcement" in url_path:
        return True
    selector = "button:has-text('ค้นหา'):not(:has-text('ค้นหาขั้นสูง'))"
    query_all = getattr(page, "query_selector_all", None)
    candidates: list[Any] = []
    if callable(query_all):
        try:
            candidates = list(query_all(selector) or [])
        except Exception:
            candidates = []
    if not candidates:
        query_one = getattr(page, "query_selector", None)
        if callable(query_one):
            try:
                single = query_one(selector)
                if single is not None:
                    candidates = [single]
            except Exception:
                candidates = []
    for btn in candidates:
        state = _inspect_control_state(btn)
        if not state.get("inHeaderNav"):
            return True
    return False


def wait_for_cloudflare(
    page,
    timeout_ms: int,
    reload_retries: int = 1,
    *,
    deadline: float | None = None,
) -> bool:
    start_wall = time.time()
    timeout_s = max(0.0, timeout_ms / 1000)

    def _time_remaining() -> bool:
        if deadline is not None and time.monotonic() >= deadline:
            return False
        return (time.time() - start_wall) < timeout_s

    while _time_remaining():
        if _get_blocked_navigations(page):
            return False
        if not cloudflare_verification_required(page):
            toast_state = _probe_site_error_toast_state(page)
            if toast_state is False:
                if _search_controls_ready(page):
                    return True
                if (
                    not _page_requires_search_controls_for_clearance(page)
                    and probe_landing_page_ready(page) is True
                ):
                    return True
        if not _sleep_with_deadline(2, deadline):
            break

    if reload_retries > 0:
        if deadline is not None and time.monotonic() >= deadline:
            return False
        current_url = str(getattr(page, "url", "") or "").strip()
        if current_url and not is_allowed_egp_navigation_url(current_url):
            return False
        try:
            effective_timeout = _remaining_timeout_ms(timeout_ms, deadline)
            _run_egp_limited_action(
                lambda: page.reload(wait_until="domcontentloaded", timeout=effective_timeout),
                deadline=deadline,
            )
        except Exception:
            if not is_allowed_egp_navigation_url(current_url):
                return False
            try:
                _rate_limited_page_goto(
                    page,
                    current_url,
                    wait_until="domcontentloaded",
                    timeout=timeout_ms,
                    deadline=deadline,
                )
            except Exception:
                return False
        if not _sleep_with_deadline(
            exponential_backoff_delay(
                attempt=max(0, 1 - reload_retries),
                base_seconds=3.0,
                max_seconds=10.0,
            ),
            deadline,
        ):
            return False
        return wait_for_cloudflare(
            page,
            timeout_ms,
            reload_retries=reload_retries - 1,
            deadline=deadline,
        )
    return False


def cloudflare_verification_required(page) -> bool:
    visible_widget_selectors = (
        "iframe[src*='challenges.cloudflare.com']",
        ".cf-turnstile",
    )
    for selector in visible_widget_selectors:
        try:
            el = page.query_selector(selector)
        except Exception:
            continue
        if el is not None and _element_is_visible_best_effort(el):
            return True

    has_procurement_surface = _has_procurement_controls_or_results(page)
    try:
        resp_el = page.query_selector("[name='cf-turnstile-response']")
    except Exception:
        resp_el = None
    if resp_el is not None and (
        not has_procurement_surface or _element_is_visible_best_effort(resp_el)
    ):
        return True

    if has_procurement_surface:
        return False

    try:
        text = str(page.inner_text("body") or "")
    except Exception:
        return False
    return has_cloudflare_interstitial_text(text)


def _profile_state_path(profile_dir: Path) -> Path:
    return profile_dir / PROFILE_STATE_FILENAME


def invalidate_profile_freshness(profile_dir: Path, *, reason: str) -> None:
    state_path = _profile_state_path(profile_dir)
    try:
        state_path.unlink()
    except FileNotFoundError:
        return
    except Exception:
        _logger.warning(
            "Failed to invalidate browser profile freshness (profile_dir=%s reason=%s)",
            profile_dir,
            reason,
            exc_info=True,
        )
        return
    _logger.info(
        "Invalidated browser profile freshness (profile_dir=%s reason=%s)",
        profile_dir,
        reason,
    )


def _emit_cloudflare_verification_required() -> None:
    _logger.warning(CLOUDFLARE_VERIFICATION_REQUIRED_MESSAGE)
    _log_live_progress(
        "cloudflare_verification_required",
        keyword="",
        extra={"message": CLOUDFLARE_VERIFICATION_REQUIRED_MESSAGE},
    )


def _wait_for_operator_cloudflare_clearance(
    page,
    settings: BrowserDiscoverySettings,
    *,
    require_search_controls: bool,
    deadline: float | None = None,
) -> bool:
    timeout_s = max(0.0, settings.cloudflare_operator_wait_timeout_ms / 1000)
    if timeout_s <= 0:
        return False
    op_deadline = time.monotonic() + timeout_s
    effective_deadline = min(op_deadline, deadline) if deadline is not None else op_deadline
    while time.monotonic() < effective_deadline:
        if _get_blocked_navigations(page):
            return False
        if require_search_controls:
            remaining_ms = max(1, int((effective_deadline - time.monotonic()) * 1000))
            if _wait_for_search_controls_ready(
                page,
                min(settings.nav_timeout_ms, remaining_ms),
                deadline=effective_deadline,
            ):
                return True
        else:
            if (
                not cloudflare_verification_required(page)
                and _probe_site_error_toast_state(page) is False
                and (
                    _search_controls_ready(page)
                    or (
                        not _page_requires_search_controls_for_clearance(page)
                        and probe_landing_page_ready(page) is True
                    )
                )
            ):
                return True
        if not _sleep_with_deadline(2, effective_deadline):
            break
    return False


def wait_for_cloudflare_or_operator(
    page,
    settings: BrowserDiscoverySettings,
    *,
    require_search_controls: bool = False,
    deadline: float | None = None,
) -> bool:
    wait_kwargs: dict[str, object] = {"reload_retries": settings.cloudflare_reload_retries}
    if deadline is not None and _callable_accepts_argument(wait_for_cloudflare, "deadline"):
        wait_kwargs["deadline"] = deadline
    if wait_for_cloudflare(
        page,
        settings.cloudflare_timeout_ms,
        **wait_kwargs,
    ):
        if not require_search_controls:
            return True
        controls_kwargs: dict[str, object] = {}
        if deadline is not None and _callable_accepts_argument(
            _wait_for_search_controls_ready, "deadline"
        ):
            controls_kwargs["deadline"] = deadline
        return _wait_for_search_controls_ready(page, settings.nav_timeout_ms, **controls_kwargs)
    if not cloudflare_verification_required(page):
        return False
    invalidate_profile_freshness(
        settings.browser_profile_dir,
        reason="cloudflare_verification_required",
    )
    _emit_cloudflare_verification_required()
    return _wait_for_operator_cloudflare_clearance(
        page,
        settings,
        require_search_controls=require_search_controls,
        deadline=deadline,
    )


def _classify_unready_page_reason(
    page: object, *, require_search_controls: bool
) -> tuple[SearchFailureReason, str]:
    if _get_blocked_navigations(page):
        return (
            SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
            "navigation target outside allowed gprocurement.go.th boundary",
        )
    current_url = str(getattr(page, "url", "") or "").strip()
    if current_url and not is_allowed_egp_navigation_url(current_url):
        return (
            SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
            f"page landed on disallowed host: {sanitize_url_host_path(current_url)}",
        )
    if cloudflare_verification_required(page):
        return (
            SearchFailureReason.CLOUDFLARE_CHALLENGE,
            "Cloudflare challenge remained active",
        )
    toast_state = probe_site_error_toast(page)
    if toast_state is True:
        return (
            SearchFailureReason.SITE_ERROR_TOAST,
            "e-GP site error toast active: ระบบเกิดข้อผิดพลาด กรุณาตรวจสอบ",
        )
    blank_state = probe_blank_spa_shell(page)
    if toast_state is None or blank_state is None:
        return (
            SearchFailureReason.DOM_PROBE_FAILED,
            "DOM readiness probe failed",
        )
    if blank_state is True:
        return (
            SearchFailureReason.BLANK_SHELL,
            "e-GP page remained a blank or loading SPA shell",
        )
    if require_search_controls:
        try:
            controls = resolve_procurement_search_controls(page, raise_on_ambiguous=True)
        except SearchPageStateError as exc:
            return exc.reason, str(exc)
        if controls is None:
            return (
                SearchFailureReason.SEARCH_CONTROLS_UNAVAILABLE,
                "procurement search controls not visible and enabled",
            )
    return (
        SearchFailureReason.SEARCH_CONTROLS_UNAVAILABLE
        if require_search_controls
        else SearchFailureReason.BLANK_SHELL,
        "e-GP page failed readiness verification",
    )


def ensure_search_page_ready(
    page,
    settings: BrowserDiscoverySettings,
    *,
    require_search_controls: bool = False,
    stage: SearchStage | str = SearchStage.NAVIGATION,
    allow_operator_wait: bool = True,
    deadline: float | None = None,
) -> None:
    """Verify stage-specific page readiness or raise classified SearchPageStateError."""
    if _get_blocked_navigations(page):
        raise SearchPageStateError(
            "navigation target outside allowed gprocurement.go.th boundary",
            reason=SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
            stage=stage,
        )
    current_url = str(getattr(page, "url", "") or "").strip()
    if current_url and not is_allowed_egp_navigation_url(current_url):
        raise SearchPageStateError(
            f"page landed on disallowed host: {sanitize_url_host_path(current_url)}",
            reason=SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
            stage=stage,
        )

    if allow_operator_wait:
        call_kwargs: dict[str, object] = {"require_search_controls": require_search_controls}
        if deadline is not None and _callable_accepts_argument(
            wait_for_cloudflare_or_operator, "deadline"
        ):
            call_kwargs["deadline"] = deadline
        ready = wait_for_cloudflare_or_operator(page, settings, **call_kwargs)
    else:
        wait_kwargs: dict[str, object] = {"reload_retries": settings.cloudflare_reload_retries}
        if deadline is not None and _callable_accepts_argument(wait_for_cloudflare, "deadline"):
            wait_kwargs["deadline"] = deadline
        ready = wait_for_cloudflare(page, settings.cloudflare_timeout_ms, **wait_kwargs)
        if ready and require_search_controls:
            controls_kwargs: dict[str, object] = {}
            if deadline is not None and _callable_accepts_argument(
                _wait_for_search_controls_ready, "deadline"
            ):
                controls_kwargs["deadline"] = deadline
            ready = _wait_for_search_controls_ready(
                page, settings.nav_timeout_ms, **controls_kwargs
            )

    if not ready:
        reason, msg = _classify_unready_page_reason(
            page, require_search_controls=require_search_controls
        )
        raise SearchPageStateError(msg, reason=reason, stage=stage)


_DEFAULT_HAS_SITE_ERROR_TOAST = has_site_error_toast


def _probe_site_error_toast_state(page: object) -> bool | None:
    if has_site_error_toast is not _DEFAULT_HAS_SITE_ERROR_TOAST:
        return bool(has_site_error_toast(page))
    return probe_site_error_toast(page)


def _site_error_toast_detected(page: object) -> bool:
    if _probe_site_error_toast_state(page) is not True:
        return False
    get_default_rate_limiter().record_outcome("site_error")
    return True


def _record_site_search_success() -> None:
    get_default_rate_limiter().record_outcome("site_success")


def _raise_detected_site_error_toast(
    page: object,
    *,
    action: str,
    stage: SearchStage | str = SearchStage.RESULTS,
) -> None:
    clear_site_error_toast(page)
    raise SearchPageStateError(
        f"e-GP site error after {action}: ระบบเกิดข้อผิดพลาด กรุณาตรวจสอบ",
        reason=SearchFailureReason.SITE_ERROR_TOAST,
        stage=stage,
    )


def _raise_on_site_error_toast(page: object, *, action: str) -> None:
    if not _site_error_toast_detected(page):
        return
    _raise_detected_site_error_toast(page, action=action)


def _compact_visible_text(value: str | None) -> str:
    return re.sub(r"\s+", "", value or "")


def status_matches_target(status_text: str) -> bool:
    return _compact_visible_text(TARGET_STATUS) in _compact_visible_text(status_text)


def status_indicates_preliminary_pricing(status_text: str) -> bool:
    return is_preliminary_pricing_status(status_text)


def _table_matches_results_headers(table) -> bool:
    """Return True when a table looks like the procurement results table."""
    header_selectors = ("thead th, thead td", "th", "tr:first-child th, tr:first-child td")
    headers: list[str] = []
    for selector in header_selectors:
        try:
            header_els = table.query_selector_all(selector)
        except Exception:
            header_els = []
        headers = [
            header.inner_text().strip() for header in header_els if header.inner_text().strip()
        ]
        if headers:
            break
    if not headers:
        return False
    compact_headers = [_compact_visible_text(header) for header in headers]
    return all(
        any(_compact_visible_text(required) in header for header in compact_headers)
        for required in RESULTS_TABLE_REQUIRED_HEADERS
    )


class ResultsColumnsError(RuntimeError):
    """Raised when the results table lacks a required column header.

    Surfacing this loudly (instead of silently guessing a positional index) is
    the canary for e-GP results-table layout drift — the exact failure mode that
    silently broke discovery when a `หน่วยจัดซื้อ` column was inserted and shifted
    every column by one.
    """


# Canonical field -> ordered candidate header markers (whitespace-insensitive,
# casefolded). Markers are specific enough not to cross-match each other.
_RESULTS_COLUMN_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("status", ("สถานะโครงการ", "สถานะ")),
    ("project_name", ("ชื่อโครงการ",)),
    ("organization", ("หน่วยงาน",)),
    ("purchasing_unit", ("หน่วยจัดซื้อ",)),
    ("budget", ("วงเงินงบประมาณ", "งบประมาณ")),
    ("view", ("ดูข้อมูล", "ดาวน์โหลด")),
)
_REQUIRED_RESULTS_COLUMNS = ("status", "project_name", "view")


def _extract_table_headers_with_positions(table) -> list[str]:
    """Extract header cell texts preserving physical column positions (including empty <th>)."""
    header_selectors = ("thead th, thead td", "th", "tr:first-child th, tr:first-child td")
    for selector in header_selectors:
        try:
            header_els = table.query_selector_all(selector)
        except Exception:
            header_els = []
        raw_headers = [str(header.inner_text() or "").strip() for header in header_els]
        if any(raw_headers):
            return raw_headers
    return []


def _extract_table_headers(table) -> list[str]:
    return [h for h in _extract_table_headers_with_positions(table) if h]


def resolve_results_columns(table) -> dict[str, int]:
    """Map canonical result fields to physical column indices by HEADER TEXT.

    Preserves physical column positions even when empty ``<th>`` cells precede
    named headers, and raises ResultsColumnsError on missing or ambiguous
    duplicate required columns.
    """
    raw_headers = _extract_table_headers_with_positions(table)
    compact_headers = [_compact_visible_text(header).casefold() for header in raw_headers]
    columns: dict[str, int] = {}
    for field, markers in _RESULTS_COLUMN_MARKERS:
        for marker in markers:
            compact_marker = _compact_visible_text(marker).casefold()
            matches = [
                i for i, header in enumerate(compact_headers) if header and compact_marker in header
            ]
            if len(matches) > 1 and field in _REQUIRED_RESULTS_COLUMNS:
                raise ResultsColumnsError(
                    f"results table has ambiguous duplicate required column {field!r}; "
                    f"headers={raw_headers}"
                )
            if matches:
                columns[field] = matches[0]
                break
    missing = [field for field in _REQUIRED_RESULTS_COLUMNS if field not in columns]
    if missing:
        raise ResultsColumnsError(
            f"results table missing required column(s) {missing}; headers={raw_headers}"
        )
    return columns


def _header_signature_from_texts(headers: list[str]) -> str:
    """Build a deterministic, whitespace-insensitive results-header signature."""
    return " | ".join(
        compact for header in headers if (compact := _compact_visible_text(header).casefold())
    )


def _results_header_signature(table) -> str:
    """Return the compact header signature of a results table (drift fingerprint)."""
    return _header_signature_from_texts(_extract_table_headers(table))


# The known-good 7-column layout (a `หน่วยจัดซื้อ` column was inserted in the
# WS1 column-drift incident). When the live signature differs from this baseline
# the keyword scan records `header_signature_drift` as an early warning for the
# NEXT layout change. Update this constant when e-GP intentionally changes the
# results-table layout.
EXPECTED_RESULTS_HEADER_TEXTS = (
    "ลำดับ",
    "หน่วยงาน",
    "หน่วยจัดซื้อ",
    "ชื่อโครงการ",
    "วงเงินงบประมาณ (บาท)",
    "สถานะโครงการ",
    "ดูข้อมูล",
)
EXPECTED_RESULTS_HEADER_SIGNATURE = _header_signature_from_texts(
    list(EXPECTED_RESULTS_HEADER_TEXTS)
)


def _find_visible_results_tables(page) -> list[Any]:
    matched: list[Any] = []
    try:
        tables = list(page.query_selector_all("table") or [])
    except Exception:
        return []
    for table in tables:
        try:
            if not _element_is_visible_best_effort(table):
                continue
            if _table_matches_results_headers(table):
                matched.append(table)
        except Exception:
            continue
    return matched


def find_results_table(page):
    """Return the visible procurement search results table, if present."""
    matched = _find_visible_results_tables(page)
    return matched[0] if matched else None


def _table_body_rows(table) -> list[Any]:
    try:
        rows = list(table.query_selector_all("tbody tr") or [])
    except Exception:
        return []
    return [row for row in rows if not _results_row_is_no_results_placeholder(row)]


def get_results_rows(page) -> list:
    """Return rows from the procurement search results table only."""
    table = find_results_table(page)
    if not table:
        return []
    return _table_body_rows(table)


_DEFAULT_GET_RESULTS_ROWS = get_results_rows


def _results_row_is_no_results_placeholder(row) -> bool:
    try:
        cells = row.query_selector_all("td")
    except Exception:
        cells = []
    try:
        text = re.sub(r"\s+", " ", row.inner_text() or "").strip()
    except Exception:
        text = ""
    if not text:
        return False
    compact = _compact_visible_text(text)
    return len(cells) <= 1 and any(
        _compact_visible_text(marker) in compact for marker in NO_RESULTS_MARKERS
    )


def _cell_texts_are_no_results_placeholder(cell_texts: tuple[str, ...]) -> bool:
    text = " ".join(cell_texts).strip()
    if not text:
        return False
    compact = _compact_visible_text(text)
    return len(cell_texts) <= 1 and any(
        _compact_visible_text(marker) in compact for marker in NO_RESULTS_MARKERS
    )


def _build_results_row_marker_from_texts(
    cell_texts: tuple[str, ...], columns: dict[str, int]
) -> dict[str, str]:
    def _value(field: str) -> str:
        index = columns.get(field)
        if index is None or index >= len(cell_texts):
            return ""
        return cell_texts[index]

    project_name = _value("project_name")
    organization_name = _value("organization")
    budget_text = _value("budget")
    source_status_text = _value("status")
    signature_indices = sorted(
        {
            columns[field]
            for field in (
                "organization",
                "purchasing_unit",
                "project_name",
                "budget",
                "status",
            )
            if field in columns and columns[field] < len(cell_texts)
        }
    )
    return {
        "organization_name": organization_name,
        "project_name": project_name,
        "project_number": _extract_project_number_from_text(" ".join(cell_texts)) or "",
        "budget_text": budget_text,
        "source_status_text": source_status_text,
        "visible_signature": " || ".join(
            _compact_visible_text(cell_texts[index]) for index in signature_indices
        ),
    }


def _parse_results_table_snapshot(
    table,
    *,
    strict: bool = False,
) -> ParsedResultsPage:
    headers = tuple(_extract_table_headers(table))
    try:
        columns = resolve_results_columns(table)
    except ResultsColumnsError as exc:
        if strict:
            raise SearchPageStateError(
                str(exc),
                reason=SearchFailureReason.RESULTS_SCHEMA_MISMATCH,
                stage=SearchStage.RESULTS,
            ) from exc
        raise
    required_max_col = max(columns[field] for field in _REQUIRED_RESULTS_COLUMNS)
    rows: list[ParsedResultsRow] = []
    source_rows = _table_body_rows(table)
    for row_ordinal, row in enumerate(source_rows, start=1):
        try:
            raw_cells = row.query_selector_all("td")
            cell_texts = tuple(str(cell.inner_text() or "").strip() for cell in raw_cells)
        except Exception as exc:
            if strict:
                raise SearchPageStateError(
                    "results row cells unreadable",
                    reason=SearchFailureReason.RESULTS_SCHEMA_MISMATCH,
                    stage=SearchStage.RESULTS,
                ) from exc
            cell_texts = ()
        if _cell_texts_are_no_results_placeholder(cell_texts):
            continue
        if strict and len(cell_texts) <= required_max_col:
            raise SearchPageStateError(
                "results row truncated below required column count",
                reason=SearchFailureReason.RESULTS_SCHEMA_MISMATCH,
                stage=SearchStage.RESULTS,
            )

        def _value(field: str) -> str:
            index = columns.get(field)
            if index is None or index >= len(cell_texts):
                return ""
            return cell_texts[index]

        source_status_text = _value("status")
        project_name = _value("project_name")
        project_number = _extract_project_number_from_text(" ".join(cell_texts))
        row_marker = _build_results_row_marker_from_texts(cell_texts, columns)
        if project_number and not row_marker.get("project_number"):
            row_marker["project_number"] = project_number
        status_eligible = bool(
            source_status_text and is_discoverable_stage_status(source_status_text)
        )
        skip_keyword_hit = next(
            (blocked for blocked in SKIP_KEYWORDS_IN_PROJECT if blocked in project_name),
            None,
        )
        rows.append(
            ParsedResultsRow(
                row_ordinal=row_ordinal,
                project_name=project_name,
                organization_name=_value("organization"),
                project_number=project_number,
                source_status_text=source_status_text,
                row_marker=row_marker,
                status_eligible=status_eligible,
                skip_keyword_hit=skip_keyword_hit,
                cell_texts=cell_texts,
            )
        )
    return ParsedResultsPage(
        headers=headers,
        rows=tuple(rows),
        header_signature=_header_signature_from_texts(list(headers)),
        columns=tuple(columns.items()),
    )


def parse_results_page(page) -> ParsedResultsPage:
    """Parse the authoritative results table into a DOM-free page snapshot."""
    table = find_results_table(page)
    if table is None:
        return ParsedResultsPage(headers=(), rows=())
    if get_results_rows is not _DEFAULT_GET_RESULTS_ROWS:
        headers = tuple(_extract_table_headers(table))
        columns = resolve_results_columns(table)
        rows: list[ParsedResultsRow] = []
        for row_ordinal, row in enumerate(get_results_rows(page), start=1):
            try:
                raw_cells = row.query_selector_all("td")
                cell_texts = tuple(str(cell.inner_text() or "").strip() for cell in raw_cells)
            except Exception:
                cell_texts = ()
            if _cell_texts_are_no_results_placeholder(cell_texts):
                continue

            def _value(field: str) -> str:
                index = columns.get(field)
                if index is None or index >= len(cell_texts):
                    return ""
                return cell_texts[index]

            source_status_text = _value("status")
            project_name = _value("project_name")
            project_number = _extract_project_number_from_text(" ".join(cell_texts))
            row_marker = _build_results_row_marker_from_texts(cell_texts, columns)
            if project_number and not row_marker.get("project_number"):
                row_marker["project_number"] = project_number
            status_eligible = bool(
                source_status_text and is_discoverable_stage_status(source_status_text)
            )
            skip_keyword_hit = next(
                (blocked for blocked in SKIP_KEYWORDS_IN_PROJECT if blocked in project_name),
                None,
            )
            rows.append(
                ParsedResultsRow(
                    row_ordinal=row_ordinal,
                    project_name=project_name,
                    organization_name=_value("organization"),
                    project_number=project_number,
                    source_status_text=source_status_text,
                    row_marker=row_marker,
                    status_eligible=status_eligible,
                    skip_keyword_hit=skip_keyword_hit,
                    cell_texts=cell_texts,
                )
            )
        return ParsedResultsPage(
            headers=headers,
            rows=tuple(rows),
            header_signature=_header_signature_from_texts(list(headers)),
            columns=tuple(columns.items()),
        )
    return _parse_results_table_snapshot(table, strict=False)


_DEFAULT_PARSE_RESULTS_PAGE = parse_results_page


def _parse_results_page_strict(page) -> tuple[Any, ParsedResultsPage]:
    matched_tables = _find_visible_results_tables(page)
    if len(matched_tables) > 1:
        raise SearchPageStateError(
            "ambiguous multiple visible procurement results tables",
            reason=SearchFailureReason.RESULTS_SCHEMA_MISMATCH,
            stage=SearchStage.RESULTS,
        )
    if not matched_tables:
        raise SearchPageStateError(
            "visible procurement results table missing",
            reason=SearchFailureReason.RESULTS_SCHEMA_MISMATCH,
            stage=SearchStage.RESULTS,
        )
    table = matched_tables[0]
    return table, _parse_results_table_snapshot(table, strict=True)


_CONTROL_STATE_JS = r"""(el) => {
    if (!el) return null;
    const style = window.getComputedStyle(el);
    const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    const visible = Boolean(
        style.display !== 'none'
        && style.visibility !== 'hidden'
        && style.opacity !== '0'
        && !el.closest('[hidden]')
        && (
            el.offsetParent !== null
            || style.position === 'fixed'
            || (rect && rect.width > 0 && rect.height > 0)
        )
    );
    const ariaDisabled = (el.getAttribute('aria-disabled') || '').trim().toLowerCase() === 'true'
        || Boolean(el.closest('[aria-disabled="true"]'));
    const fieldsetDisabled = Boolean(el.closest('fieldset[disabled]'));
    const disabled = Boolean(el.disabled) || el.getAttribute('disabled') !== null || fieldsetDisabled;
    const readonly = Boolean(el.readOnly) || el.getAttribute('readonly') !== null;
    const headerOrNav = el.closest(
        'header, nav, [role="banner"], [role="navigation"], .navbar, .site-header, .global-search'
    );
    const form = el.closest('form');
    const container = form || el.closest('main, section, [role="search"], .card, .panel, div');
    const containerText = String((container && container.innerText) || '').toLowerCase();
    const hasProcCues = [
        'ประกาศจัดซื้อจัดจ้าง',
        'ค้นหาประกาศ',
        'ชื่อโครงการ',
        'คำค้นหา',
        'ปีงบประมาณ',
        'procurement',
        'announcement',
    ].some((cue) => containerText.includes(cue));
    const inHeaderNav = Boolean(headerOrNav) && !hasProcCues;
    const formId = (form && (form.id || form.getAttribute('name'))) || '';
    return {
        visible,
        disabled,
        readonly,
        ariaDisabled,
        inHeaderNav,
        formId,
        value: 'value' in el ? String(el.value || '') : '',
    };
}"""

_SCOPED_INPUT_JS = r"""(btn) => {
    const isUsableInput = (el) => {
        if (!el || el.type === 'hidden') return false;
        const style = window.getComputedStyle(el);
        const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
        const visible = Boolean(
            style.display !== 'none'
            && style.visibility !== 'hidden'
            && style.opacity !== '0'
            && !el.closest('[hidden]')
            && (
                el.offsetParent !== null
                || style.position === 'fixed'
                || (rect && rect.width > 0 && rect.height > 0)
            )
        );
        if (!visible) return false;
        const disabled = Boolean(el.disabled)
            || el.getAttribute('disabled') !== null
            || Boolean(el.closest('fieldset[disabled]'));
        const readonly = Boolean(el.readOnly) || el.getAttribute('readonly') !== null;
        const ariaDisabled = (el.getAttribute('aria-disabled') || '').trim().toLowerCase() === 'true'
            || Boolean(el.closest('[aria-disabled="true"]'));
        return !disabled && !readonly && !ariaDisabled;
    };
    const isHeaderNav = (el) => Boolean(
        el && el.matches && el.matches(
            'header, nav, [role="banner"], [role="navigation"], .navbar, .site-header, .global-search'
        )
    );
    const countSearchButtons = (root) => Array.from(root.querySelectorAll('button')).filter((b) => {
        const txt = String(b.innerText || '').trim();
        return txt.includes('ค้นหา') && !txt.includes('ค้นหาขั้นสูง') && !b.closest(
            'header, nav, [role="banner"], [role="navigation"], .navbar, .site-header, .global-search'
        );
    }).length;
    const selectors = [
        "input[placeholder*='ระบุ']",
        "input[name*='keyword' i]",
        "input[id*='keyword' i]",
        "input[formcontrolname*='keyword' i]",
        "input[placeholder*='ค้นหา']",
        "input[type='search']",
        "input[type='text']",
        "input:not([type])",
    ];
    const findInRoot = (root) => {
        for (const sel of selectors) {
            const matches = Array.from(root.querySelectorAll(sel)).filter(isUsableInput);
            if (matches.length === 1) return matches[0];
            if (matches.length > 1) return null;
        }
        return null;
    };
    const explicitForm = btn.closest('form') || btn.closest('[role="search"]');
    if (explicitForm) {
        return findInRoot(explicitForm);
    }
    let cur = btn.parentElement;
    while (cur && cur !== document.documentElement) {
        if (isHeaderNav(cur)) return null;
        if (countSearchButtons(cur) > 1) return null;
        const found = findInRoot(cur);
        if (found) return found;
        if (cur.matches && cur.matches('main, body')) break;
        cur = cur.parentElement;
    }
    return null;
}"""

_SCOPED_YEAR_JS = r"""(btn) => {
    const isVisibleControl = (el) => {
        if (!el || el.type === 'hidden') return false;
        const style = window.getComputedStyle(el);
        const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
        return Boolean(
            style.display !== 'none'
            && style.visibility !== 'hidden'
            && style.opacity !== '0'
            && !el.closest('[hidden]')
            && (
                el.offsetParent !== null
                || style.position === 'fixed'
                || (rect && rect.width > 0 && rect.height > 0)
            )
        );
    };
    const isHeaderNav = (el) => Boolean(
        el && el.matches && el.matches(
            'header, nav, [role="banner"], [role="navigation"], .navbar, .site-header, .global-search'
        )
    );
    const selectors = [
        "select[name*='year' i]",
        "select[id*='year' i]",
        "select[formcontrolname*='year' i]",
        "select[aria-label*='ปี']",
        "input[name*='year' i]",
        "input[id*='year' i]",
        "input[formcontrolname*='year' i]",
    ];
    const findInRoot = (root) => {
        for (const sel of selectors) {
            const matches = Array.from(root.querySelectorAll(sel)).filter(isVisibleControl);
            if (matches.length > 0) return matches[0];
        }
        for (const selEl of root.querySelectorAll('select')) {
            if (!isVisibleControl(selEl)) continue;
            const options = Array.from(selEl.options || []);
            if (options.some((opt) => /^25[5-8]\d$/.test(String(opt.value || opt.text || '').trim()))) {
                return selEl;
            }
        }
        return null;
    };
    const explicitForm = btn.closest('form') || btn.closest('[role="search"]');
    if (explicitForm) {
        const direct = findInRoot(explicitForm);
        if (direct) return direct;
    }
    let cur = btn.parentElement;
    while (cur && cur !== document.documentElement) {
        if (isHeaderNav(cur)) return null;
        const found = findInRoot(cur);
        if (found) return found;
        if (cur.matches && cur.matches('main, body')) break;
        cur = cur.parentElement;
    }
    return null;
}"""


def _inspect_control_state(element: object) -> dict[str, Any]:
    state: dict[str, Any] = {
        "visible": True,
        "disabled": False,
        "readonly": False,
        "ariaDisabled": False,
        "inHeaderNav": False,
        "formId": "",
    }
    evaluate = getattr(element, "evaluate", None)
    if callable(evaluate):
        try:
            evaluated = evaluate(_CONTROL_STATE_JS)
            if isinstance(evaluated, dict):
                state.update(evaluated)
                return state
        except Exception:
            state["visible"] = False
            state["disabled"] = True
            return state
    is_visible = getattr(element, "is_visible", None)
    if callable(is_visible):
        try:
            state["visible"] = bool(is_visible())
        except Exception:
            state["visible"] = False
    get_attr = getattr(element, "get_attribute", None)
    if callable(get_attr):
        try:
            if get_attr("disabled") is not None:
                state["disabled"] = True
            if get_attr("readonly") is not None:
                state["readonly"] = True
            aria = get_attr("aria-disabled")
            if aria is not None and str(aria).strip().lower() == "true":
                state["ariaDisabled"] = True
        except Exception:
            state["disabled"] = True
    return state


def _control_is_usable(
    element: object, *, require_editable: bool = False
) -> tuple[bool, dict[str, Any]]:
    state = _inspect_control_state(element)
    if not state.get("visible"):
        return False, state
    if state.get("disabled") or state.get("ariaDisabled"):
        return False, state
    if state.get("inHeaderNav"):
        return False, state
    if require_editable and state.get("readonly"):
        return False, state
    return True, state


def _find_search_input_nonblocking(page, search_btn) -> Any | None:
    """Resolve the keyword input associated with ``search_btn`` without blocking waits."""
    # Respect unit tests that monkeypatch find_search_input directly.
    if find_search_input is not _DEFAULT_FIND_SEARCH_INPUT:
        try:
            return find_search_input(page, search_btn)
        except Exception:
            return None

    eval_handle = getattr(search_btn, "evaluate_handle", None)
    if callable(eval_handle):
        try:
            handle = eval_handle(_SCOPED_INPUT_JS)
            element = handle.as_element() if handle is not None else None
            if element is not None:
                return element
        except Exception:
            return None
        return None

    query_all = getattr(page, "query_selector_all", None)
    if callable(query_all):
        try:
            candidates = list(
                query_all(
                    "input[placeholder*='ระบุ'], input[name*='keyword' i], "
                    "input[id*='keyword' i], input[type='text']"
                )
                or []
            )
        except Exception:
            candidates = []
        btn_form_id = getattr(search_btn, "form_id", None)
        for candidate in candidates:
            cand_form_id = getattr(candidate, "form_id", None)
            if btn_form_id and cand_form_id and cand_form_id != btn_form_id:
                continue
            usable, _ = _control_is_usable(candidate, require_editable=True)
            if usable:
                return candidate
    return None


def _find_year_control_nonblocking(search_btn) -> Any | None:
    eval_handle = getattr(search_btn, "evaluate_handle", None)
    if not callable(eval_handle):
        return None
    try:
        handle = eval_handle(_SCOPED_YEAR_JS)
        return handle.as_element() if handle is not None else None
    except Exception:
        return None


def resolve_procurement_search_controls(
    page,
    *,
    expected_year: str | None = None,
    raise_on_ambiguous: bool = False,
) -> ProcurementSearchControls | None:
    """Resolve one unambiguous procurement Search button + associated keyword input.

    Never calls blocking ``wait_for_selector``. Rejects hidden, disabled, readonly,
    aria-disabled, disabled-fieldset, site-header/nav, and ambiguous dual forms.
    """
    _ = expected_year
    selector = "button:has-text('ค้นหา'):not(:has-text('ค้นหาขั้นสูง'))"
    candidates: list[Any] = []
    query_all = getattr(page, "query_selector_all", None)
    if callable(query_all):
        try:
            candidates = list(query_all(selector) or [])
        except Exception:
            candidates = []
    if not candidates:
        query_one = getattr(page, "query_selector", None)
        if callable(query_one):
            try:
                single = query_one(selector)
                if single is not None:
                    candidates = [single]
            except Exception:
                candidates = []

    resolved: list[ProcurementSearchControls] = []
    for btn in candidates:
        try:
            btn_text = str(btn.inner_text() or "").strip() if hasattr(btn, "inner_text") else ""
        except Exception:
            btn_text = ""
        if "ค้นหาขั้นสูง" in btn_text:
            continue
        btn_ok, btn_state = _control_is_usable(btn, require_editable=False)
        if not btn_ok:
            continue
        search_input = _find_search_input_nonblocking(page, btn)
        if search_input is None:
            continue
        input_ok, _ = _control_is_usable(search_input, require_editable=True)
        if not input_ok:
            continue
        year_control = _find_year_control_nonblocking(btn)
        resolved.append(
            ProcurementSearchControls(
                search_btn=btn,
                search_input=search_input,
                form_root=None,
                year_control=year_control,
                form_signature=str(btn_state.get("formId") or ""),
            )
        )

    if len(resolved) > 1:
        if raise_on_ambiguous:
            raise SearchPageStateError(
                f"ambiguous procurement search controls ({len(resolved)} matching forms)",
                reason=SearchFailureReason.AMBIGUOUS_SEARCH_CONTROLS,
                stage=SearchStage.CONTROLS,
            )
        return None
    if len(resolved) == 1:
        return resolved[0]
    return None


def find_search_input(page, search_btn):
    element = _find_search_input_nonblocking(page, search_btn)
    if element is not None:
        return element
    raise SearchPageStateError(
        "associated procurement search input unavailable",
        reason=SearchFailureReason.SEARCH_CONTROLS_UNAVAILABLE,
        stage=SearchStage.CONTROLS,
    )


_DEFAULT_FIND_SEARCH_INPUT = find_search_input


def _safe_search_input_value(search_input) -> str:
    try:
        return str(search_input.input_value() or "")
    except Exception:
        try:
            return str(search_input.evaluate("(el) => el.value || ''") or "")
        except Exception:
            return ""


def _read_year_control_value(year_control: object) -> str | None:
    if year_control is None:
        return None
    raw = ""
    evaluate = getattr(year_control, "evaluate", None)
    if callable(evaluate):
        try:
            raw = str(
                evaluate(
                    """(el) => {
                        if (el.tagName === 'SELECT') {
                            const opt = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
                            return String((opt && (opt.value || opt.text)) || el.value || '').trim();
                        }
                        return String(el.value || '').trim();
                    }"""
                )
                or ""
            )
        except Exception:
            raw = ""
    if not raw:
        raw = _safe_search_input_value(year_control).strip()
    match = re.search(r"(25\d{2}|20\d{2})", raw)
    if match:
        return match.group(1)
    safe_raw = sanitize_provenance_text(raw, maximum=32)
    return safe_raw or None


def inspect_search_scope(
    page,
    *,
    controls: ProcurementSearchControls | None = None,
    expected_year: str | None = None,
) -> ObservedSearchScope:
    """Read back the observed keyword, optional year filter, and sanitized URL."""
    active_controls = controls or resolve_procurement_search_controls(page)
    observed_keyword = (
        _safe_search_input_value(active_controls.search_input)
        if active_controls is not None
        else ""
    )
    observed_year = (
        _read_year_control_value(active_controls.year_control)
        if active_controls is not None
        else None
    )
    req_year = str(expected_year).strip() if expected_year is not None else None
    if req_year == "":
        req_year = None
    if req_year is None:
        year_status: Literal["not_requested", "matched", "mismatched", "unavailable"] = (
            "not_requested"
        )
    elif not observed_year:
        year_status = "unavailable"
    elif _compact_visible_text(observed_year) == _compact_visible_text(req_year):
        year_status = "matched"
    else:
        year_status = "mismatched"
    return ObservedSearchScope(
        observed_keyword=observed_keyword,
        requested_year=req_year,
        observed_year=observed_year,
        year_filter_status=year_status,
        url_host_path=sanitize_url_host_path(getattr(page, "url", "")),
        controls_present=active_controls is not None,
    )


def _click_bound_element(page, element, *, timeout_ms: int, deadline: float | None = None) -> None:
    effective_timeout = _remaining_timeout_ms(timeout_ms, deadline)
    click_fn = getattr(element, "click", None)
    if callable(click_fn):
        if _callable_accepts_argument(click_fn, "timeout"):
            _run_egp_limited_action(
                lambda: click_fn(timeout=effective_timeout),
                deadline=deadline,
            )
        else:
            _run_egp_limited_action(lambda: click_fn(), deadline=deadline)
        return
    _run_egp_limited_action(
        lambda: page.evaluate("(el) => el.click()", element),
        deadline=deadline,
    )


def click_search_button(
    page,
    search_btn=None,
    timeout_ms: int | None = None,
    *,
    deadline: float | None = None,
) -> None:
    """Click the bound procurement Search button; re-resolve unambiguously on SPA rerender.

    Never blindly clicks the first unrelated ``ค้นหา`` button in the document.
    """
    effective_timeout = timeout_ms or 60_000
    if search_btn is not None:
        try:
            _click_bound_element(page, search_btn, timeout_ms=effective_timeout, deadline=deadline)
            return
        except SearchPageStateError:
            raise
        except Exception:
            pass

    controls = resolve_procurement_search_controls(page, raise_on_ambiguous=True)
    if controls is None:
        raise SearchPageStateError(
            "procurement search submit button unavailable",
            reason=SearchFailureReason.SEARCH_CONTROLS_UNAVAILABLE,
            stage=SearchStage.SUBMIT,
        )
    _click_bound_element(
        page,
        controls.search_btn,
        timeout_ms=effective_timeout,
        deadline=deadline,
    )


def _parse_results_found_count_int(page) -> int | None:
    try:
        body = str(page.inner_text("body") or "")
    except Exception:
        return None
    match = re.search(r"จำนวนโครงการที่พบ\s*:?\s*([0-9,]+)", body)
    if not match:
        return None
    try:
        return int(match.group(1).replace(",", ""))
    except ValueError:
        return None


def is_no_results_page(page) -> bool:
    try:
        table = find_results_table(page)
        if not table:
            return False
        if _table_body_rows(table):
            return False
        found_count = _parse_results_found_count_int(page)
        if found_count is not None and found_count > 0:
            return False
        text = re.sub(r"\s+", " ", table.inner_text() or "").strip()
        return any(marker in text for marker in NO_RESULTS_MARKERS)
    except Exception:
        return False


def _parse_active_page_int(value: object) -> int | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    match = re.search(r"\d+", raw)
    if not match:
        return None
    try:
        parsed = int(match.group(0))
        return parsed if parsed >= 1 else None
    except ValueError:
        return None


def _extract_active_page_number(page) -> int | None:
    selectors = (
        ".pagination .active",
        "nav[aria-label*='page' i] .active",
        "li.page-item.active",
        "li.active",
    )
    query_one = getattr(page, "query_selector", None)
    if not callable(query_one):
        return None
    for selector in selectors:
        try:
            active = query_one(selector)
        except Exception:
            continue
        if active is not None:
            try:
                parsed = _parse_active_page_int(active.inner_text())
            except Exception:
                parsed = None
            if parsed is not None:
                return parsed
    return None


def wait_for_usable_results(
    page,
    settings: BrowserDiscoverySettings,
    *,
    expected_scope: str | None = None,
    expected_year: str | None = None,
    previous_observation: dict[str, str | int] | None = None,
    submission_evidence: SubmissionEvidence | None = None,
    expected_page: int | None = None,
    allow_no_results: bool = True,
    deadline: float | None = None,
) -> VerifiedSearchResult:
    """Wait until scoped procurement results (rows or stable empty) are verified.

    Side-effect-free on the rate limiter. Guaranteed to return a valid
    ``VerifiedSearchResult`` or raise ``SearchPageStateError``.
    """
    effective_deadline = (
        deadline
        if deadline is not None
        else time.monotonic() + max(1.0, settings.nav_timeout_ms / 1000)
    )
    no_results_polls = 0
    last_reason = SearchFailureReason.RESULTS_TIMEOUT
    last_message = "timed out waiting for usable procurement search results"
    last_scope_key: tuple[str, str | None] | None = None

    while True:
        if _get_blocked_navigations(page):
            raise SearchPageStateError(
                "navigation blocked while waiting for results",
                reason=SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
                stage=SearchStage.RESULTS,
            )
        toast_state = probe_site_error_toast(page)
        if toast_state is True:
            raise SearchPageStateError(
                "e-GP site error after search results load: ระบบเกิดข้อผิดพลาด กรุณาตรวจสอบ",
                reason=SearchFailureReason.SITE_ERROR_TOAST,
                stage=SearchStage.RESULTS,
            )
        if toast_state is None:
            last_reason = SearchFailureReason.DOM_PROBE_FAILED
            last_message = "DOM toast probe failed while waiting for results"
            no_results_polls = 0
            if time.monotonic() >= effective_deadline or not _sleep_with_deadline(
                0.5, effective_deadline
            ):
                break
            continue

        if cloudflare_verification_required(page):
            raise SearchPageStateError(
                "Cloudflare challenge active during results wait",
                reason=SearchFailureReason.CLOUDFLARE_CHALLENGE,
                stage=SearchStage.RESULTS,
            )

        current_url = str(getattr(page, "url", "") or "").strip()
        if current_url and not is_allowed_egp_navigation_url(current_url):
            raise SearchPageStateError(
                f"results page on disallowed host: {sanitize_url_host_path(current_url)}",
                reason=SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
                stage=SearchStage.RESULTS,
            )
        scope = inspect_search_scope(page, expected_year=expected_year)
        if (
            expected_scope is not None
            and _compact_visible_text(expected_scope)
            and (scope.controls_present or scope.observed_keyword)
            and _compact_visible_text(scope.observed_keyword)
            != _compact_visible_text(expected_scope)
        ):
            raise SearchPageStateError(
                "observed search keyword diverged from submitted scope",
                reason=SearchFailureReason.SCOPE_MISMATCH,
                stage=SearchStage.RESULTS,
            )
        if expected_year is not None and scope.year_filter_status in {
            "mismatched",
            "unavailable",
        }:
            raise SearchPageStateError(
                f"requested year filter status={scope.year_filter_status}",
                reason=SearchFailureReason.SCOPE_YEAR_UNVERIFIED,
                stage=SearchStage.RESULTS,
            )

        blank_state = probe_blank_spa_shell(page)
        if blank_state is None:
            last_reason = SearchFailureReason.DOM_PROBE_FAILED
            last_message = "DOM blank-shell probe failed while waiting for results"
            no_results_polls = 0
        elif blank_state is True:
            last_reason = SearchFailureReason.BLANK_SHELL
            last_message = "results surface remained a blank/loading shell"
            no_results_polls = 0
        else:
            matched_tables = _find_visible_results_tables(page)
            if len(matched_tables) > 1:
                raise SearchPageStateError(
                    "ambiguous multiple visible procurement results tables",
                    reason=SearchFailureReason.RESULTS_SCHEMA_MISMATCH,
                    stage=SearchStage.RESULTS,
                )
            if matched_tables:
                table = matched_tables[0]
                snapshot = _parse_results_table_snapshot(table, strict=True)
                if snapshot.rows:
                    no_results_polls = 0
                    current_marker = _safe_results_page_marker(page)
                    physical_page = _parse_active_page_int(
                        current_marker.get("active_page")
                    ) or _extract_active_page_number(page)
                    if (
                        expected_page is not None
                        and physical_page is not None
                        and physical_page != expected_page
                    ):
                        last_reason = SearchFailureReason.PAGINATION_PROGRESS_INVALID
                        last_message = (
                            f"observed physical page {physical_page} != expected {expected_page}"
                        )
                    else:
                        stale = False
                        if (
                            submission_evidence is not None
                            and submission_evidence.had_previous_results
                            and previous_observation is not None
                            and not results_page_marker_changed(
                                previous_observation, current_marker
                            )
                        ):
                            if not (
                                submission_evidence.same_scope_retry
                                and submission_evidence.control_clicked
                            ):
                                stale = True
                                last_reason = SearchFailureReason.STALE_RESULTS
                                last_message = "results table remained identical to previous scope after submit"
                        if not stale:
                            return VerifiedSearchResult(
                                state="rows",
                                scope=scope,
                                snapshot=snapshot,
                                physical_page=physical_page,
                                submission_evidence=submission_evidence,
                            )
                else:
                    found_count = _parse_results_found_count_int(page)
                    try:
                        table_text = re.sub(r"\s+", " ", table.inner_text() or "").strip()
                    except Exception:
                        table_text = ""
                    has_empty_marker = any(marker in table_text for marker in NO_RESULTS_MARKERS)
                    scope_key = (
                        _compact_visible_text(scope.observed_keyword),
                        scope.observed_year,
                    )
                    if (
                        allow_no_results
                        and has_empty_marker
                        and (found_count is None or found_count == 0)
                        and (submission_evidence is None or submission_evidence.control_clicked)
                        and (
                            expected_scope is None
                            or not _compact_visible_text(expected_scope)
                            or scope.controls_present
                        )
                    ):
                        if last_scope_key == scope_key:
                            no_results_polls += 1
                        else:
                            last_scope_key = scope_key
                            no_results_polls = 1
                        if no_results_polls >= NO_RESULTS_STABLE_POLLS:
                            return VerifiedSearchResult(
                                state="no_results",
                                scope=scope,
                                snapshot=snapshot,
                                physical_page=None,
                                submission_evidence=submission_evidence,
                            )
                    else:
                        no_results_polls = 0
                        last_scope_key = None
            else:
                no_results_polls = 0
                last_scope_key = None

        if time.monotonic() >= effective_deadline:
            break
        if not _sleep_with_deadline(0.5, effective_deadline):
            break

    raise SearchPageStateError(last_message, reason=last_reason, stage=SearchStage.RESULTS)


def wait_for_results_ready(
    page,
    settings: BrowserDiscoverySettings,
    **kwargs: Any,
) -> VerifiedSearchResult:
    """Compatibility wrapper delegating strictly to ``wait_for_usable_results``."""
    return wait_for_usable_results(page, settings, **kwargs)


def _wait_for_search_results_stable(page, *, deadline: float | None = None) -> None:
    last_count: int | None = None
    stable_polls = 0
    for _ in range(10):
        if deadline is not None and time.monotonic() >= deadline:
            return
        try:
            current_count = len(get_results_rows(page))
        except Exception:
            current_count = -1
        if current_count == last_count:
            stable_polls += 1
        else:
            stable_polls = 0
        if current_count > 0 and stable_polls >= 2:
            return
        last_count = current_count
        if not _sleep_with_deadline(0.5, deadline):
            return


def _search_controls_ready(page) -> bool:
    if _get_blocked_navigations(page):
        return False
    if cloudflare_verification_required(page):
        return False
    if _probe_site_error_toast_state(page) is not False:
        return False
    return resolve_procurement_search_controls(page) is not None


def _wait_for_search_controls_ready(
    page,
    timeout_ms: int,
    *,
    deadline: float | None = None,
) -> bool:
    settle_timeout_s = min(max(0.001, timeout_ms / 1000), SEARCH_CONTROLS_SETTLE_TIMEOUT_S)
    local_deadline = time.monotonic() + max(0.05, settle_timeout_s)
    effective_deadline = min(local_deadline, deadline) if deadline is not None else local_deadline
    stable_since: float | None = None
    while time.monotonic() < effective_deadline:
        if _search_controls_ready(page):
            if stable_since is None:
                stable_since = time.monotonic()
            if (time.monotonic() - stable_since) >= SEARCH_CONTROLS_STABLE_SECONDS:
                return True
        else:
            stable_since = None
        if not _sleep_with_deadline(0.5, effective_deadline):
            break
    return False


def get_results_page_marker(page) -> dict[str, str | int]:
    """Capture a compact signature for the current results page."""
    rows = get_results_rows(page)[:3]
    row_sample_parts: list[str] = []
    for row in rows:
        try:
            cells = row.query_selector_all("td")[:5]
            row_sample_parts.append("|".join((cell.inner_text() or "").strip() for cell in cells))
        except Exception:
            continue
    active_num = _extract_active_page_number(page)
    active_page = str(active_num) if active_num is not None else ""
    if not active_page:
        try:
            active = page.query_selector("li.page-item.active, li.active, .pagination .active")
            active_page = active.inner_text().strip() if active else ""
        except Exception:
            active_page = ""
    return {
        "active_page": active_page,
        "row_count": len(rows),
        "row_sample": " || ".join(row_sample_parts),
    }


def results_page_marker_changed(
    previous: dict[str, str | int], current: dict[str, str | int]
) -> bool:
    """Return True once pagination changes the active page or visible row sample."""
    return (
        str(previous.get("active_page", "") or "") != str(current.get("active_page", "") or "")
        or int(previous.get("row_count", -1) or -1) != int(current.get("row_count", -1) or -1)
        or str(previous.get("row_sample", "") or "") != str(current.get("row_sample", "") or "")
    )


def wait_for_results_page_change(
    page,
    previous_marker: dict[str, str | int],
    timeout_ms: int,
    *,
    expected_page: int | None = None,
    expected_scope: str | None = None,
    deadline: float | None = None,
) -> bool:
    """Wait for pagination to reach a verified next page (or explicit empty)."""
    local_deadline = time.monotonic() + max(0.05, timeout_ms / 1000)
    effective_deadline = min(local_deadline, deadline) if deadline is not None else local_deadline
    saw_wrong_physical_page: int | None = None

    while time.monotonic() < effective_deadline:
        if _get_blocked_navigations(page):
            raise SearchPageStateError(
                "navigation blocked during pagination",
                reason=SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
                stage=SearchStage.PAGINATION,
            )
        current_url = str(getattr(page, "url", "") or "").strip()
        if current_url and not is_allowed_egp_navigation_url(current_url):
            raise SearchPageStateError(
                f"pagination page on disallowed host: {sanitize_url_host_path(current_url)}",
                reason=SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
                stage=SearchStage.PAGINATION,
            )
        if cloudflare_verification_required(page):
            raise SearchPageStateError(
                "Cloudflare challenge active during pagination",
                reason=SearchFailureReason.CLOUDFLARE_CHALLENGE,
                stage=SearchStage.PAGINATION,
            )
        if _probe_site_error_toast_state(page) is True:
            return False
        if is_no_results_page(page):
            return True

        matched_tables = _find_visible_results_tables(page)
        if len(matched_tables) > 1:
            raise SearchPageStateError(
                "ambiguous multiple results tables during pagination",
                reason=SearchFailureReason.RESULTS_SCHEMA_MISMATCH,
                stage=SearchStage.PAGINATION,
            )
        if matched_tables:
            table = matched_tables[0]
            snapshot = _parse_results_table_snapshot(table, strict=True)
            if snapshot.rows:
                if expected_scope is not None:
                    scope = inspect_search_scope(page)
                    if (
                        _compact_visible_text(expected_scope)
                        and (scope.controls_present or scope.observed_keyword)
                        and _compact_visible_text(scope.observed_keyword)
                        != _compact_visible_text(expected_scope)
                    ):
                        raise SearchPageStateError(
                            "search scope changed unexpectedly during pagination",
                            reason=SearchFailureReason.SCOPE_MISMATCH,
                            stage=SearchStage.PAGINATION,
                        )
                current_marker = get_results_page_marker(page)
                active_num = _parse_active_page_int(current_marker.get("active_page"))
                if expected_page is not None and active_num is not None:
                    if active_num == expected_page and results_page_marker_changed(
                        previous_marker, current_marker
                    ):
                        return True
                    prev_num = _parse_active_page_int(previous_marker.get("active_page"))
                    if active_num != prev_num and active_num != expected_page:
                        saw_wrong_physical_page = active_num
                elif results_page_marker_changed(previous_marker, current_marker):
                    return True
        if not _sleep_with_deadline(0.5, effective_deadline):
            break

    if saw_wrong_physical_page is not None and expected_page is not None:
        raise SearchPageStateError(
            f"pagination landed on physical page {saw_wrong_physical_page} instead of {expected_page}",
            reason=SearchFailureReason.PAGINATION_PROGRESS_INVALID,
            stage=SearchStage.PAGINATION,
        )
    return False


def _safe_results_page_marker(page) -> dict[str, str | int]:
    try:
        return get_results_page_marker(page)
    except Exception:
        return {"active_page": "", "row_count": 0, "row_sample": ""}


def _safe_has_result_rows(page) -> bool:
    try:
        return bool(get_results_rows(page))
    except Exception:
        return False


def _retry_search_from_clean_page(
    page,
    keyword: str,
    settings: BrowserDiscoverySettings,
    *,
    expected_year: str | None = None,
    deadline: float | None = None,
    page_recovery_retries_remaining: int,
    submission_retries_remaining: int,
    original_same_scope_retry: bool | None = None,
) -> VerifiedSearchResult:
    clear_site_error_toast(page)
    if deadline is not None:
        _goto_with_recovery(page, SEARCH_URL, settings, deadline=deadline)
    else:
        _goto_with_recovery(page, SEARCH_URL, settings)
    _sleep_with_deadline(3, deadline)
    retry_settings = replace(
        settings,
        search_page_recovery_retries=submission_retries_remaining,
    )
    return search_keyword(
        page,
        keyword,
        retry_settings,
        expected_year=expected_year,
        deadline=deadline,
        _page_recovery_retries_remaining=page_recovery_retries_remaining,
        _submission_retries_remaining=submission_retries_remaining,
        _clean_page_reloaded=True,
        _original_same_scope_retry=original_same_scope_retry,
    )


def search_keyword(
    page,
    keyword: str,
    settings: BrowserDiscoverySettings,
    *,
    expected_year: str | None = None,
    deadline: float | None = None,
    _page_recovery_retries_remaining: int | None = None,
    _submission_retries_remaining: int | None = None,
    _clean_page_reloaded: bool = False,
    _original_same_scope_retry: bool | None = None,
) -> VerifiedSearchResult:
    clear_site_error_toast(page)
    previous_marker = _safe_results_page_marker(page)
    had_previous_results = _safe_has_result_rows(page)
    page_recovery_budget = (
        settings.search_page_recovery_retries
        if _page_recovery_retries_remaining is None
        else max(0, int(_page_recovery_retries_remaining))
    )
    submission_budget = (
        settings.search_page_recovery_retries
        if _submission_retries_remaining is None
        else max(0, int(_submission_retries_remaining))
    )

    cf_kwargs: dict[str, object] = {}
    if deadline is not None and _callable_accepts_argument(
        wait_for_cloudflare_or_operator, "deadline"
    ):
        cf_kwargs["deadline"] = deadline
    cloudflare_ok = wait_for_cloudflare_or_operator(page, settings, **cf_kwargs)

    def _has_non_header_search_button(target_page: object) -> bool:
        selector = "button:has-text('ค้นหา'):not(:has-text('ค้นหาขั้นสูง'))"
        candidates: list[Any] = []
        q_all = getattr(target_page, "query_selector_all", None)
        if callable(q_all):
            try:
                candidates = list(q_all(selector) or [])
            except Exception:
                candidates = []
        if not candidates:
            q_one = getattr(target_page, "query_selector", None)
            if callable(q_one):
                try:
                    single = q_one(selector)
                    if single is not None:
                        candidates = [single]
                except Exception:
                    candidates = []
        for btn in candidates:
            ok, _ = _control_is_usable(btn, require_editable=False)
            if ok:
                return True
        return False

    has_search_btn = _has_non_header_search_button(page)
    if (not cloudflare_ok or not has_search_btn) and page_recovery_budget > 0:
        if deadline is not None:
            _goto_with_recovery(page, SEARCH_URL, settings, deadline=deadline)
        else:
            _goto_with_recovery(page, SEARCH_URL, settings)
        _sleep_with_deadline(3, deadline)
        return search_keyword(
            page,
            keyword,
            settings,
            expected_year=expected_year,
            deadline=deadline,
            _page_recovery_retries_remaining=page_recovery_budget - 1,
            _submission_retries_remaining=submission_budget,
            _clean_page_reloaded=True,
            _original_same_scope_retry=_original_same_scope_retry,
        )

    if not cloudflare_ok:
        reason, msg = _classify_unready_page_reason(page, require_search_controls=True)
        raise SearchPageStateError(msg, reason=reason, stage=SearchStage.CONTROLS)

    settle_kwargs: dict[str, object] = {}
    if deadline is not None and _callable_accepts_argument(
        _wait_for_search_controls_ready, "deadline"
    ):
        settle_kwargs["deadline"] = deadline
    controls_settled = _wait_for_search_controls_ready(
        page, settings.nav_timeout_ms, **settle_kwargs
    )
    controls = resolve_procurement_search_controls(page, raise_on_ambiguous=True)
    if (not controls_settled or controls is None) and page_recovery_budget > 0:
        if deadline is not None:
            _goto_with_recovery(page, SEARCH_URL, settings, deadline=deadline)
        else:
            _goto_with_recovery(page, SEARCH_URL, settings)
        _sleep_with_deadline(3, deadline)
        return search_keyword(
            page,
            keyword,
            settings,
            expected_year=expected_year,
            deadline=deadline,
            _page_recovery_retries_remaining=page_recovery_budget - 1,
            _submission_retries_remaining=submission_budget,
            _clean_page_reloaded=True,
            _original_same_scope_retry=_original_same_scope_retry,
        )
    if not controls_settled or controls is None:
        reason, msg = _classify_unready_page_reason(page, require_search_controls=True)
        raise SearchPageStateError(msg, reason=reason, stage=SearchStage.CONTROLS)

    if expected_year is not None:
        pre_scope = inspect_search_scope(page, controls=controls, expected_year=expected_year)
        if pre_scope.year_filter_status != "matched":
            raise SearchPageStateError(
                f"requested year {expected_year!r} not verified ({pre_scope.year_filter_status})",
                reason=SearchFailureReason.SCOPE_YEAR_UNVERIFIED,
                stage=SearchStage.CONTROLS,
            )

    search_btn = controls.search_btn
    search_input = controls.search_input
    previous_search_value = _safe_search_input_value(search_input)
    search_input.click()
    search_input.fill("")
    search_input.fill(keyword)
    filled_value = _safe_search_input_value(search_input)
    if _compact_visible_text(filled_value) != _compact_visible_text(keyword):
        raise SearchPageStateError(
            "search input value did not retain requested keyword",
            reason=SearchFailureReason.SCOPE_MISMATCH,
            stage=SearchStage.SUBMIT,
        )

    _sleep_with_deadline(0.5, deadline)
    click_kwargs: dict[str, object] = {"timeout_ms": settings.nav_timeout_ms}
    if deadline is not None and _callable_accepts_argument(click_search_button, "deadline"):
        click_kwargs["deadline"] = deadline
    click_search_button(page, search_btn, **click_kwargs)

    same_keyword_retry = (
        _original_same_scope_retry
        if _original_same_scope_retry is not None
        else bool(
            previous_search_value
            and _compact_visible_text(previous_search_value) == _compact_visible_text(keyword)
        )
    )
    if _probe_site_error_toast_state(page) is True:
        get_default_rate_limiter().record_outcome("site_error")
        if submission_budget > 0:
            return _retry_search_from_clean_page(
                page,
                keyword,
                settings,
                expected_year=expected_year,
                deadline=deadline,
                page_recovery_retries_remaining=page_recovery_budget,
                submission_retries_remaining=submission_budget - 1,
                original_same_scope_retry=same_keyword_retry,
            )
        _raise_detected_site_error_toast(page, action="search submit", stage=SearchStage.SUBMIT)

    evidence = SubmissionEvidence(
        submitted_keyword=keyword,
        previous_keyword=previous_search_value,
        same_scope_retry=same_keyword_retry,
        had_previous_results=had_previous_results,
        control_clicked=True,
        clean_page_reloaded=_clean_page_reloaded,
        pre_submit_marker=dict(previous_marker),
    )

    try:
        if wait_for_results_ready is not _DEFAULT_WAIT_FOR_RESULTS_READY:
            verified = wait_for_results_ready(page, settings)
            if not isinstance(verified, VerifiedSearchResult):
                raise SearchPageStateError(
                    "wait_for_results_ready did not return a verified result",
                    reason=SearchFailureReason.RESULTS_TIMEOUT,
                    stage=SearchStage.RESULTS,
                )
            if (
                verified.state == "rows"
                and had_previous_results
                and not is_no_results_page(page)
                and not results_page_marker_changed(
                    previous_marker, _safe_results_page_marker(page)
                )
                and not same_keyword_retry
            ):
                raise SearchPageStateError(
                    f"search results did not refresh for keyword '{keyword}'",
                    reason=SearchFailureReason.STALE_RESULTS,
                    stage=SearchStage.RESULTS,
                )
        else:
            verified = wait_for_usable_results(
                page,
                settings,
                expected_scope=keyword,
                expected_year=expected_year,
                previous_observation=previous_marker,
                submission_evidence=evidence,
                expected_page=1,
                allow_no_results=True,
                deadline=deadline,
            )
    except SearchPageStateError as exc:
        if exc.reason == SearchFailureReason.SITE_ERROR_TOAST:
            get_default_rate_limiter().record_outcome("site_error")
            if submission_budget > 0:
                return _retry_search_from_clean_page(
                    page,
                    keyword,
                    settings,
                    expected_year=expected_year,
                    deadline=deadline,
                    page_recovery_retries_remaining=page_recovery_budget,
                    submission_retries_remaining=submission_budget - 1,
                    original_same_scope_retry=same_keyword_retry,
                )
            _raise_detected_site_error_toast(
                page, action="search results load", stage=SearchStage.RESULTS
            )
        if exc.reason == SearchFailureReason.STALE_RESULTS and submission_budget > 0:
            return _retry_search_from_clean_page(
                page,
                keyword,
                settings,
                expected_year=expected_year,
                deadline=deadline,
                page_recovery_retries_remaining=page_recovery_budget,
                submission_retries_remaining=submission_budget - 1,
                original_same_scope_retry=same_keyword_retry,
            )
        raise

    if verified.state == "rows":
        _wait_for_search_results_stable(page, deadline=deadline)
    if _probe_site_error_toast_state(page) is True:
        get_default_rate_limiter().record_outcome("site_error")
        if submission_budget > 0:
            return _retry_search_from_clean_page(
                page,
                keyword,
                settings,
                expected_year=expected_year,
                deadline=deadline,
                page_recovery_retries_remaining=page_recovery_budget,
                submission_retries_remaining=submission_budget - 1,
                original_same_scope_retry=same_keyword_retry,
            )
        _raise_detected_site_error_toast(
            page, action="search results load", stage=SearchStage.RESULTS
        )

    if (
        (verified.state == "no_results" or is_no_results_page(page))
        and submission_budget > 0
        and (not had_previous_results or same_keyword_retry)
    ):
        return _retry_search_from_clean_page(
            page,
            keyword,
            settings,
            expected_year=expected_year,
            deadline=deadline,
            page_recovery_retries_remaining=page_recovery_budget,
            submission_retries_remaining=submission_budget - 1,
            original_same_scope_retry=same_keyword_retry,
        )

    _record_site_search_success()
    return verified


_DEFAULT_WAIT_FOR_RESULTS_READY = wait_for_results_ready


def clear_search(
    page,
    settings: BrowserDiscoverySettings,
    *,
    deadline: float | None = None,
) -> None:
    try:
        clear_timeout = _remaining_timeout_ms(10_000, deadline)
        clear_btn = page.wait_for_selector("button:has-text('ล้างตัวเลือก')", timeout=clear_timeout)
        clear_btn.click()
        _sleep_with_deadline(1, deadline)
    except PlaywrightTimeout:
        _rate_limited_page_goto(
            page,
            SEARCH_URL,
            wait_until="domcontentloaded",
            timeout=settings.nav_timeout_ms,
            deadline=deadline,
        )
        _sleep_with_deadline(3, deadline)
        ensure_search_page_ready(
            page,
            settings,
            require_search_controls=True,
            stage=SearchStage.CONTROLS,
            deadline=deadline,
        )


def _find_landing_procurement_link(page) -> Any | None:
    """Locate the genuine procurement-search entry control on the landing page."""
    selectors = (
        "a[href*='announcement']",
        "a[href*='egp-agpc']",
        "a:has-text('ค้นหาประกาศจัดซื้อจัดจ้าง')",
        "a:has-text('ค้นหาประกาศ')",
        "button:has-text('ค้นหาประกาศจัดซื้อจัดจ้าง')",
        "button:has-text('ค้นหาประกาศ')",
    )
    query_all = getattr(page, "query_selector_all", None)
    if not callable(query_all):
        return None
    for selector in selectors:
        try:
            candidates = list(query_all(selector) or [])
        except Exception:
            continue
        valid = []
        for el in candidates:
            ok, _ = _control_is_usable(el, require_editable=False)
            if ok:
                valid.append(el)
        if len(valid) == 1:
            return valid[0]
        if len(valid) > 1:
            raise SearchPageStateError(
                "ambiguous landing procurement search controls",
                reason=SearchFailureReason.AMBIGUOUS_SEARCH_CONTROLS,
                stage=SearchStage.LANDING,
            )
    return None


def navigate_to_procurement_search(
    page,
    settings: BrowserDiscoverySettings,
    *,
    strategy: EntryStrategy | str = EntryStrategy.DIRECT_ANNOUNCEMENT,
    expected_year: str | None = None,
    requested_keyword: str = "",
    deadline: float | None = None,
    main_url: str = MAIN_PAGE_URL,
    search_url: str = SEARCH_URL,
    allow_operator_wait: bool = False,
) -> EntryNavigationResult:
    """Navigate to procurement search under a controlled, pre-dispatch-fenced entry strategy.

    ``direct_announcement`` remains the unchanged production default;
    ``landing_procurement_search`` is opt-in for controlled diagnostics and offline tests.
    """
    _ = requested_keyword
    try:
        resolved_strategy = EntryStrategy(str(strategy).strip())
    except ValueError as exc:
        raise ValueError(f"unsupported entry strategy: {strategy!r}") from exc

    effective_deadline = (
        deadline
        if deadline is not None
        else time.monotonic()
        + max(2.0, (settings.nav_timeout_ms + settings.cloudflare_timeout_ms) / 1000)
    )
    uninstall_fence = install_allowed_navigation_fence(page)
    opened_popups: list[Any] = []
    context = getattr(page, "context", None)

    def _on_new_page(new_page: Any) -> None:
        if new_page is not page:
            opened_popups.append(new_page)

    def _goto_entry(target_url: str, *, stage: SearchStage) -> None:
        try:
            _goto_with_recovery(page, target_url, settings, deadline=effective_deadline)
        except PlaywrightTimeout as exc:
            raise SearchPageStateError(
                "entry navigation timed out before deadline",
                reason=SearchFailureReason.RESULTS_TIMEOUT,
                stage=stage,
            ) from exc

    listener_attached = False
    try:
        if not is_allowed_egp_navigation_url(main_url):
            raise SearchPageStateError(
                "main entry URL outside allowed host boundary",
                reason=SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
                stage=SearchStage.NAVIGATION,
            )
        _goto_entry(main_url, stage=SearchStage.LANDING)
        ensure_search_page_ready(
            page,
            settings,
            require_search_controls=False,
            stage=SearchStage.LANDING,
            allow_operator_wait=allow_operator_wait,
            deadline=effective_deadline,
        )

        active_page = page
        owned_popup = None

        if resolved_strategy is EntryStrategy.DIRECT_ANNOUNCEMENT:
            if not is_allowed_egp_navigation_url(search_url):
                raise SearchPageStateError(
                    "search entry URL outside allowed host boundary",
                    reason=SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
                    stage=SearchStage.NAVIGATION,
                )
            _goto_entry(search_url, stage=SearchStage.CONTROLS)
            ensure_search_page_ready(
                page,
                settings,
                require_search_controls=True,
                stage=SearchStage.CONTROLS,
                allow_operator_wait=allow_operator_wait,
                deadline=effective_deadline,
            )
        else:
            entry_link = _find_landing_procurement_link(page)
            if entry_link is None:
                raise SearchPageStateError(
                    "landing procurement search control unavailable",
                    reason=SearchFailureReason.SEARCH_CONTROLS_UNAVAILABLE,
                    stage=SearchStage.LANDING,
                )
            if context is not None and callable(getattr(context, "on", None)):
                context.on("page", _on_new_page)
                listener_attached = True

            _click_bound_element(
                page,
                entry_link,
                timeout_ms=settings.nav_timeout_ms,
                deadline=effective_deadline,
            )

            # Wait briefly for popup creation or same-tab transition within deadline
            settle_until = min(effective_deadline, time.monotonic() + 2.0)
            while time.monotonic() < settle_until and not opened_popups:
                if _get_blocked_navigations(page):
                    raise SearchPageStateError(
                        "landing navigation blocked by allowed-host fence",
                        reason=SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
                        stage=SearchStage.NAVIGATION,
                    )
                if _search_controls_ready(page):
                    break
                if not _sleep_with_deadline(0.1, settle_until):
                    break

            if len(opened_popups) > 1:
                raise SearchPageStateError(
                    f"ambiguous multiple popups opened ({len(opened_popups)})",
                    reason=SearchFailureReason.POPUP_UNRESOLVED,
                    stage=SearchStage.NAVIGATION,
                )
            if len(opened_popups) == 1:
                owned_popup = opened_popups[0]
                active_page = owned_popup
                try:
                    wait_load = getattr(active_page, "wait_for_load_state", None)
                    if callable(wait_load):
                        wait_load(
                            "domcontentloaded",
                            timeout=_remaining_timeout_ms(
                                settings.nav_timeout_ms, effective_deadline
                            ),
                        )
                except SearchPageStateError:
                    raise
                except Exception as exc:
                    if _get_blocked_navigations(active_page) or _get_blocked_navigations(page):
                        raise SearchPageStateError(
                            "popup navigation blocked by allowed-host fence",
                            reason=SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
                            stage=SearchStage.NAVIGATION,
                        ) from exc
                    raise SearchPageStateError(
                        "popup failed to load within deadline",
                        reason=SearchFailureReason.POPUP_UNRESOLVED,
                        stage=SearchStage.NAVIGATION,
                    ) from exc

            if _get_blocked_navigations(active_page) or _get_blocked_navigations(page):
                raise SearchPageStateError(
                    "entry navigation blocked by allowed-host fence",
                    reason=SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
                    stage=SearchStage.NAVIGATION,
                )
            if len(opened_popups) > 1:
                raise SearchPageStateError(
                    f"ambiguous multiple popups opened ({len(opened_popups)})",
                    reason=SearchFailureReason.POPUP_UNRESOLVED,
                    stage=SearchStage.NAVIGATION,
                )
            ensure_search_page_ready(
                active_page,
                settings,
                require_search_controls=True,
                stage=SearchStage.CONTROLS,
                allow_operator_wait=allow_operator_wait,
                deadline=effective_deadline,
            )
            if len(opened_popups) > 1:
                raise SearchPageStateError(
                    f"ambiguous multiple popups opened ({len(opened_popups)})",
                    reason=SearchFailureReason.POPUP_UNRESOLVED,
                    stage=SearchStage.NAVIGATION,
                )

        final_url = str(getattr(active_page, "url", "") or "")
        if not is_allowed_egp_navigation_url(final_url):
            raise SearchPageStateError(
                f"final page URL outside allowed boundary: {sanitize_url_host_path(final_url)}",
                reason=SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
                stage=SearchStage.NAVIGATION,
            )
        controls = resolve_procurement_search_controls(active_page, raise_on_ambiguous=True)
        if controls is None:
            raise SearchPageStateError(
                "procurement search controls unavailable after entry navigation",
                reason=SearchFailureReason.SEARCH_CONTROLS_UNAVAILABLE,
                stage=SearchStage.CONTROLS,
            )
        scope = inspect_search_scope(active_page, controls=controls, expected_year=expected_year)
        if expected_year is not None and scope.year_filter_status != "matched":
            raise SearchPageStateError(
                f"requested year {expected_year!r} not verified ({scope.year_filter_status})",
                reason=SearchFailureReason.SCOPE_YEAR_UNVERIFIED,
                stage=SearchStage.CONTROLS,
            )
        return EntryNavigationResult(
            strategy=resolved_strategy.value,
            active_page=active_page,
            opened_popup=owned_popup,
            observed_scope=scope,
            controls=controls,
            url_host_path=sanitize_url_host_path(final_url),
        )
    except BaseException:
        for popup in opened_popups:
            try:
                is_closed = getattr(popup, "is_closed", None)
                if not (callable(is_closed) and is_closed()):
                    popup.close()
            except Exception:
                pass
        raise
    finally:
        if listener_attached and context is not None:
            remove_listener = getattr(context, "remove_listener", None)
            if callable(remove_listener):
                try:
                    remove_listener("page", _on_new_page)
                except Exception:
                    pass
        uninstall_fence()


def navigate_to_project_by_row(page, row_index: int) -> bool:
    table = find_results_table(page)
    if table is None:
        return False
    columns = resolve_results_columns(table)
    max_index = max(columns.values())
    eligible_idx = 0
    for row in get_results_rows(page):
        cells = row.query_selector_all("td")
        if len(cells) <= max_index:
            continue
        if not is_discoverable_stage_status(cells[columns["status"]].inner_text().strip()):
            continue
        if eligible_idx == row_index:
            return _open_project_from_results_cell(page, cells[columns["view"]])
        eligible_idx += 1
    return False


def _cell_click_targets(cell) -> list:
    selectors = [
        "a[href]",
        "a",
        "button:not([disabled])",
        "[role='button']",
        "egp-all-button",
        ".btn-icon",
        "svg",
        "i",
    ]
    targets = []
    for selector in selectors:
        try:
            target = cell.query_selector(selector)
        except Exception:
            target = None
        if target is None or target in targets:
            continue
        targets.append(target)
    return targets


def _open_project_from_results_cell(page, cell) -> bool:
    url_before = str(getattr(page, "url", "") or "")
    for target in _cell_click_targets(cell):
        for click_mode in ("native", "dom"):
            try:
                if click_mode == "native":
                    _run_egp_limited_action(lambda: target.click())
                else:
                    _run_egp_limited_action(lambda: page.evaluate("(el) => el.click()", target))
            except Exception:
                continue
            if _wait_for_project_detail_navigation(page, url_before=url_before):
                return True
    try:
        _run_egp_limited_action(lambda: cell.click())
    except Exception:
        return False
    return _wait_for_project_detail_navigation(page, url_before=url_before)


def _wait_for_project_detail_navigation(page, *, url_before: str, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + max(0.1, timeout_s)
    while time.monotonic() < deadline:
        current_url = str(getattr(page, "url", "") or "")
        if current_url != url_before and "/procurement/" in current_url:
            return True
        _logged_sleep(0.1)
    current_url = str(getattr(page, "url", "") or "")
    return current_url != url_before and "/procurement/" in current_url


def check_has_preliminary_pricing(page) -> bool:
    return "สรุปข้อมูลการเสนอราคาเบื้องต้น" in page.content()


def extract_project_info(page) -> dict[str, str]:
    info = {
        "project_name": "",
        "organization": "",
        "project_number": "",
        "budget": "",
        "proposal_submission_date": "",
        "procurement_method": "",
    }
    body_text = page.inner_text("body")
    name_match = re.search(r"ชื่อโครงการ\s*[:\s]\s*(.+?)(?:\n|เลขที่)", body_text, re.DOTALL)
    if name_match:
        info["project_name"] = name_match.group(1).strip()
    org_match = re.search(
        r"(?:หน่วยจัดซื้อ|หน่วยงาน)\s*[:\s]\s*(.+?)(?:\n|ชื่อโครงการ|วิธี)",
        body_text,
        re.DOTALL,
    )
    if org_match:
        info["organization"] = org_match.group(1).strip()
    num_match = re.search(r"เลขที่โครงการ\s*[:\s]\s*(\S+)", body_text)
    if num_match:
        info["project_number"] = num_match.group(1).strip()
    budget_match = re.search(r"วงเงินงบประมาณ\s*\n?\s*([\d,]+\.?\d*)", body_text)
    if budget_match:
        info["budget"] = budget_match.group(1).strip()
    date_match = re.search(
        r"(?:วันที่ยื่นข้อเสนอ|ยื่นซอง|วันยื่นข้อเสนอ|สิ้นสุดยื่นข้อเสนอ)\s*[:\s]\s*(\d{2}/\d{2}/\d{4})",
        body_text,
    )
    if date_match:
        info["proposal_submission_date"] = date_match.group(1).strip()
    procurement_method_match = re.search(
        r"วิธีการจัด(?:ซื้|ชื้)อจัดจ้าง\s*[:\s]\s*(.+?)(?:\n|วงเงิน|เลขที่|วันที่ยื่นข้อเสนอ|ชื่อโครงการ)",
        body_text,
        re.DOTALL,
    )
    if procurement_method_match:
        info["procurement_method"] = procurement_method_match.group(1).strip()
    return info


def parse_buddhist_date(text: str) -> date | None:
    normalized = text.strip()
    match = re.match(r"^(\d{2})/(\d{2})/(\d{4})$", normalized)
    if not match:
        return None
    day, month, buddhist_year = int(match.group(1)), int(match.group(2)), int(match.group(3))
    try:
        return date(buddhist_year - 543, month, day)
    except ValueError:
        return None


def _normalize_buddhist_date(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    parsed = parse_buddhist_date(value)
    return parsed.isoformat() if parsed is not None else None


def _normalize_budget(value: str | None) -> str | None:
    normalized = str(value or "").strip().replace(",", "")
    return normalized or None


def _split_visible_lines(text: str) -> list[str]:
    return [line.strip() for line in re.split(r"[\r\n]+", text or "") if line.strip()]


def _build_source_page_text(page, *, max_lines: int = 20, max_chars: int = 2_000) -> str:
    try:
        body_text = page.inner_text("body")
    except Exception:
        return ""
    compact = " | ".join(_split_visible_lines(body_text)[:max_lines])
    return compact[:max_chars]


_GOODS_KEYWORDS = (
    "จัดซื้อ",
    "ซื้อ",
    "ครุภัณฑ์",
    "วัสดุ",
    "เวชภัณฑ์",
    "อุปกรณ์",
)


def _infer_procurement_type(
    *,
    project_name: str,
    organization_name: str,
    procurement_method_text: str = "",
) -> str:
    combined = " ".join(
        part.strip().lower()
        for part in (project_name, organization_name, procurement_method_text)
        if part and part.strip()
    )
    if "ที่ปรึกษา" in combined:
        return ProcurementType.CONSULTING.value
    if any(keyword in combined for keyword in _GOODS_KEYWORDS):
        return ProcurementType.GOODS.value
    return ProcurementType.SERVICES.value


def _infer_project_state(
    *,
    project_name: str,
    organization_name: str,
    procurement_method_text: str = "",
) -> str:
    procurement_type = _infer_procurement_type(
        project_name=project_name,
        organization_name=organization_name,
        procurement_method_text=procurement_method_text,
    )
    if procurement_type == ProcurementType.CONSULTING.value:
        return ProjectState.OPEN_CONSULTING.value
    return ProjectState.OPEN_INVITATION.value


def pagination_button_is_disabled(
    aria_disabled: str | None,
    disabled: bool | None,
    class_name: str | None,
) -> bool:
    if disabled is True:
        return True
    if aria_disabled and aria_disabled.strip().lower() == "true":
        return True
    if class_name and re.search(r"(?:^|\s)disabled(?:\s|$)", class_name):
        return True
    return False


def _matching_next_controls(page) -> list[object]:
    try:
        controls = list(page.query_selector_all(NEXT_PAGE_SELECTOR) or [])
    except Exception:
        controls = []
    if controls:
        return controls
    try:
        control = page.query_selector(NEXT_PAGE_SELECTOR)
    except Exception:
        control = None
    return [control] if control is not None else []


def _pagination_control_visible(control: object) -> bool:
    try:
        return bool(control.is_visible())
    except Exception:
        return False


def _pagination_control_disabled(control: object) -> bool:
    try:
        state = control.evaluate(
            """el => {
                const li = el.closest('li');
                const src = li || el;
                return {
                    ariaDisabled: el.getAttribute('aria-disabled') ||
                                 (src && src.getAttribute ? src.getAttribute('aria-disabled') : null),
                    disabled: ('disabled' in el) ? el.disabled : null,
                    className: (src && src.className) ? String(src.className) : '',
                };
            }"""
        )
    except Exception:
        return False
    if not isinstance(state, dict):
        return False
    return pagination_button_is_disabled(
        state.get("ariaDisabled"), state.get("disabled"), state.get("className")
    )


def _inspect_next_control_state(
    page,
) -> tuple[Literal["present_enabled", "absent", "hidden", "disabled", "unreadable"], Any | None]:
    """Distinguish present_enabled, absent, hidden, disabled, and unreadable Next controls."""
    controls: list[Any] | None = None
    query_all = getattr(page, "query_selector_all", None)
    if callable(query_all):
        try:
            controls = list(query_all(NEXT_PAGE_SELECTOR) or [])
        except Exception:
            return "unreadable", None
    if not controls:
        query_one = getattr(page, "query_selector", None)
        if callable(query_one):
            try:
                single = query_one(NEXT_PAGE_SELECTOR)
                controls = [single] if single is not None else []
            except Exception:
                return "unreadable", None
        elif controls is None:
            controls = []

    if not controls:
        return "absent", None

    visible_controls: list[Any] = []
    saw_unreadable = False
    for control in controls:
        is_visible = getattr(control, "is_visible", None)
        if callable(is_visible):
            try:
                if is_visible():
                    visible_controls.append(control)
            except Exception:
                saw_unreadable = True
        else:
            visible_controls.append(control)

    if not visible_controls:
        return ("unreadable", None) if saw_unreadable else ("hidden", None)

    enabled_controls: list[Any] = []
    for control in visible_controls:
        evaluate = getattr(control, "evaluate", None)
        if callable(evaluate):
            try:
                state = evaluate(
                    """el => {
                        const li = el.closest('li');
                        const src = li || el;
                        return {
                            ariaDisabled: el.getAttribute('aria-disabled') ||
                                         (src && src.getAttribute ? src.getAttribute('aria-disabled') : null),
                            disabled: ('disabled' in el) ? el.disabled : null,
                            className: (src && src.className) ? String(src.className) : '',
                        };
                    }"""
                )
            except Exception:
                saw_unreadable = True
                continue
            if not isinstance(state, dict):
                saw_unreadable = True
                continue
            if not pagination_button_is_disabled(
                state.get("ariaDisabled"),
                state.get("disabled"),
                state.get("className"),
            ):
                enabled_controls.append(control)
        else:
            enabled_controls.append(control)

    if enabled_controls:
        return "present_enabled", enabled_controls[0]
    if saw_unreadable:
        return "unreadable", None
    return "disabled", None


def advance_results_page(
    page,
    settings: BrowserDiscoverySettings,
    *,
    page_num: int,
    expected_scope: str | None = None,
    deadline: float | None = None,
) -> PaginationAdvanceResult:
    """Advance one physical results page and preserve the typed terminal outcome."""
    if _get_blocked_navigations(page):
        raise SearchPageStateError(
            "navigation blocked before pagination",
            reason=SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
            stage=SearchStage.PAGINATION,
        )
    current_url = str(getattr(page, "url", "") or "").strip()
    if current_url and not is_allowed_egp_navigation_url(current_url):
        raise SearchPageStateError(
            f"pagination page on disallowed host: {sanitize_url_host_path(current_url)}",
            reason=SearchFailureReason.DISALLOWED_NAVIGATION_HOST,
            stage=SearchStage.PAGINATION,
        )
    if cloudflare_verification_required(page):
        raise SearchPageStateError(
            "Cloudflare challenge active before pagination",
            reason=SearchFailureReason.CLOUDFLARE_CHALLENGE,
            stage=SearchStage.PAGINATION,
        )
    toast_before = _probe_site_error_toast_state(page)
    if toast_before is None:
        raise SearchPageStateError(
            "DOM toast probe failed before pagination",
            reason=SearchFailureReason.DOM_PROBE_FAILED,
            stage=SearchStage.PAGINATION,
        )
    if toast_before is True:
        get_default_rate_limiter().record_outcome("site_error")
        clear_site_error_toast(page)
        return PaginationAdvanceResult(
            outcome=DiscoveryPaginationOutcome.SITE_ERROR,
            next_page_num=page_num,
        )
    if is_no_results_page(page):
        return PaginationAdvanceResult(
            outcome=DiscoveryPaginationOutcome.UNEXPECTED_NO_RESULTS,
            next_page_num=page_num,
        )
    matched_tables_before = _find_visible_results_tables(page)
    if len(matched_tables_before) > 1:
        raise SearchPageStateError(
            "ambiguous multiple results tables before pagination",
            reason=SearchFailureReason.RESULTS_SCHEMA_MISMATCH,
            stage=SearchStage.PAGINATION,
        )
    if not matched_tables_before and get_results_rows is _DEFAULT_GET_RESULTS_ROWS:
        raise SearchPageStateError(
            "visible procurement results table missing before pagination",
            reason=SearchFailureReason.RESULTS_SCHEMA_MISMATCH,
            stage=SearchStage.PAGINATION,
        )
    active_before = _extract_active_page_number(page)
    if active_before is not None and active_before != page_num:
        raise SearchPageStateError(
            f"active physical page {active_before} != logical page {page_num} before pagination",
            reason=SearchFailureReason.PAGINATION_PROGRESS_INVALID,
            stage=SearchStage.PAGINATION,
        )
    if page_num >= settings.max_pages_per_keyword:
        return PaginationAdvanceResult(
            outcome=DiscoveryPaginationOutcome.MAX_PAGES_REACHED,
            next_page_num=page_num,
        )

    control_state, next_control = _inspect_next_control_state(page)
    if control_state == "unreadable":
        raise SearchPageStateError(
            "next pagination control unreadable",
            reason=SearchFailureReason.PAGINATION_CONTROL_UNREADABLE,
            stage=SearchStage.PAGINATION,
        )
    if control_state == "absent":
        return PaginationAdvanceResult(
            outcome=DiscoveryPaginationOutcome.NEXT_CONTROL_ABSENT,
            next_page_num=page_num,
        )
    if control_state == "hidden":
        return PaginationAdvanceResult(
            outcome=DiscoveryPaginationOutcome.NEXT_CONTROL_HIDDEN,
            next_page_num=page_num,
        )
    if control_state == "disabled" or next_control is None:
        return PaginationAdvanceResult(
            outcome=DiscoveryPaginationOutcome.NEXT_CONTROL_DISABLED,
            next_page_num=page_num,
        )

    previous_marker = _safe_results_page_marker(page)
    try:
        try:
            _run_egp_limited_action(
                lambda: page.evaluate("(el) => el.click()", next_control),
                deadline=deadline,
            )
        except Exception:
            click_timeout = _remaining_timeout_ms(10_000, deadline)
            _run_egp_limited_action(
                lambda: next_control.click(timeout=click_timeout),
                deadline=deadline,
            )
    except Exception:
        return PaginationAdvanceResult(
            outcome=DiscoveryPaginationOutcome.NEXT_CLICK_FAILED,
            next_page_num=page_num,
        )
    _sleep_with_deadline(3, deadline)
    if _site_error_toast_detected(page):
        clear_site_error_toast(page)
        return PaginationAdvanceResult(
            outcome=DiscoveryPaginationOutcome.SITE_ERROR,
            next_page_num=page_num,
        )
    if cloudflare_verification_required(page):
        raise SearchPageStateError(
            "Cloudflare challenge active after pagination click",
            reason=SearchFailureReason.CLOUDFLARE_CHALLENGE,
            stage=SearchStage.PAGINATION,
        )

    expected_next_page = page_num + 1
    change_kwargs: dict[str, object] = {"timeout_ms": settings.nav_timeout_ms}
    if _callable_accepts_argument(wait_for_results_page_change, "expected_page"):
        change_kwargs["expected_page"] = expected_next_page
    if expected_scope is not None and _callable_accepts_argument(
        wait_for_results_page_change, "expected_scope"
    ):
        change_kwargs["expected_scope"] = expected_scope
    if deadline is not None and _callable_accepts_argument(
        wait_for_results_page_change, "deadline"
    ):
        change_kwargs["deadline"] = deadline

    changed = wait_for_results_page_change(page, previous_marker, **change_kwargs)
    if _site_error_toast_detected(page):
        clear_site_error_toast(page)
        return PaginationAdvanceResult(
            outcome=DiscoveryPaginationOutcome.SITE_ERROR,
            next_page_num=page_num,
        )
    if not changed:
        return PaginationAdvanceResult(
            outcome=DiscoveryPaginationOutcome.PAGE_CHANGE_TIMEOUT,
            next_page_num=page_num,
        )
    if is_no_results_page(page):
        return PaginationAdvanceResult(
            outcome=DiscoveryPaginationOutcome.UNEXPECTED_NO_RESULTS,
            next_page_num=page_num,
        )
    current_marker = _safe_results_page_marker(page)
    active_num = _parse_active_page_int(current_marker.get("active_page"))
    if active_num is not None and active_num != expected_next_page:
        prev_num = _parse_active_page_int(previous_marker.get("active_page"))
        if active_num == prev_num:
            return PaginationAdvanceResult(
                outcome=DiscoveryPaginationOutcome.PAGE_CHANGE_TIMEOUT,
                next_page_num=page_num,
            )
        raise SearchPageStateError(
            f"pagination moved to unexpected physical page {active_num} (expected {expected_next_page})",
            reason=SearchFailureReason.PAGINATION_PROGRESS_INVALID,
            stage=SearchStage.PAGINATION,
        )
    if not results_page_marker_changed(previous_marker, current_marker):
        return PaginationAdvanceResult(
            outcome=DiscoveryPaginationOutcome.PAGE_CHANGE_TIMEOUT,
            next_page_num=page_num,
        )
    try:
        has_rows = bool(get_results_rows(page))
    except Exception:
        has_rows = False
    if not has_rows:
        return PaginationAdvanceResult(
            outcome=DiscoveryPaginationOutcome.UNEXPECTED_NO_RESULTS,
            next_page_num=page_num,
        )
    return PaginationAdvanceResult(
        outcome=DiscoveryPaginationOutcome.ADVANCED,
        next_page_num=expected_next_page,
    )


def build_results_debug_snapshot(
    page,
    sample_limit: int = 3,
    *,
    expected_marker: dict[str, object] | None = None,
    candidate_limit: int = 3,
) -> dict[str, object]:
    snapshot: dict[str, object] = {
        "url": getattr(page, "url", ""),
        "active_page": "",
        "results_headers": [],
        "results_row_count": 0,
        "results_row_samples": [],
        "expected_marker": {},
        "candidate_rows": [],
        "table_count": 0,
        "body_snippet": "",
    }

    try:
        tables = page.query_selector_all("table")
    except Exception:
        tables = []
    snapshot["table_count"] = len(tables)

    table = find_results_table(page)
    if table:
        header_selectors = ("thead th, thead td", "th", "tr:first-child th, tr:first-child td")
        headers: list[str] = []
        for selector in header_selectors:
            try:
                header_els = table.query_selector_all(selector)
            except Exception:
                header_els = []
            headers = [h.inner_text().strip() for h in header_els if h.inner_text().strip()]
            if headers:
                break
        snapshot["results_headers"] = headers

        rows = get_results_rows(page)
        snapshot["results_row_count"] = len(rows)
        samples: list[list[str]] = []
        for row in rows[:sample_limit]:
            try:
                samples.append([cell.inner_text().strip() for cell in row.query_selector_all("td")])
            except Exception:
                continue
        snapshot["results_row_samples"] = samples

    try:
        active = page.query_selector("li.page-item.active, li.active, .pagination .active")
        snapshot["active_page"] = active.inner_text().strip() if active else ""
    except Exception:
        pass

    try:
        body_text = page.inner_text("body")
        snapshot["body_snippet"] = " | ".join(_split_visible_lines(body_text)[:10])
    except Exception:
        pass

    snapshot["expected_marker"] = _format_expected_marker(expected_marker)
    try:
        snapshot["candidate_rows"] = _build_candidate_row_snapshot(
            page,
            expected_marker,
            candidate_limit=candidate_limit,
        )
    except Exception:
        snapshot["candidate_rows"] = []

    return snapshot


def log_results_debug_snapshot(
    page,
    keyword: str,
    reason: str,
    *,
    expected_marker: dict[str, object] | None = None,
) -> None:
    snapshot = build_results_debug_snapshot(page, expected_marker=expected_marker)
    print(
        f"    DEBUG [{reason}] keyword={keyword} active_page={snapshot['active_page'] or '-'} "
        f"tables={snapshot['table_count']} results_rows={snapshot['results_row_count']} "
        f"url={snapshot['url']}"
    )
    headers = snapshot.get("results_headers") or []
    if headers:
        print(f"    DEBUG headers: {' | '.join(str(h) for h in headers)}")
    for idx, row in enumerate(snapshot.get("results_row_samples") or [], start=1):
        print(f"    DEBUG row{idx}: {' | '.join(str(cell) for cell in row)}")
    expected = snapshot.get("expected_marker") or {}
    if expected:
        expected_parts = [f"{key}={value}" for key, value in expected.items()]
        print(f"    DEBUG expected_marker: {' | '.join(expected_parts)}")
    for idx, candidate in enumerate(snapshot.get("candidate_rows") or [], start=1):
        candidate_parts = [
            f"score={candidate['score']}",
            f"eligible_index={candidate['eligible_index']}",
        ]
        for field in (
            "project_name",
            "organization_name",
            "project_number",
            "budget_text",
            "source_status_text",
        ):
            value = str(candidate.get(field) or "").strip()
            if value:
                candidate_parts.append(f"{field}={value}")
        print(f"    DEBUG candidate{idx}: {' | '.join(candidate_parts)}")
    body_snippet = str(snapshot.get("body_snippet") or "")
    if body_snippet:
        print(f"    DEBUG body: {body_snippet[:500]}")


def _log_live_progress(
    stage: str,
    *,
    keyword: str,
    row_marker: dict[str, object] | None = None,
    extra: dict[str, object] | None = None,
) -> None:
    fields: list[str] = [f"stage={stage}", f"keyword={keyword}"]
    event: dict[str, object] = {"stage": stage, "keyword": keyword}
    marker = row_marker or {}
    for key in (
        "row_index",
        "project_name",
        "organization_name",
        "project_number",
        "source_status_text",
    ):
        value = str(marker.get(key) or "").strip()
        if value:
            fields.append(f"{key}={value}")
            event[key] = value
    for key, value in (extra or {}).items():
        rendered = str(value).replace("\n", " ").strip()
        if rendered:
            fields.append(f"{key}={rendered}")
            event[key] = value
    print(f"LIVE_PROGRESS {' | '.join(fields)}", flush=True)
    callback = _LIVE_PROGRESS_CALLBACK.get()
    if callback is None:
        return
    try:
        callback(event)
    except Exception as exc:
        print(f"LIVE_PROGRESS_CALLBACK_ERROR error={str(exc).strip()}", flush=True)


def _results_page_available(page, *, allow_no_results: bool = True) -> bool:
    try:
        if has_site_error_toast(page):
            return False
        if get_results_rows(page):
            return True
        return allow_no_results and is_no_results_page(page)
    except Exception:
        return False


def _click_main_back_to_results(page) -> bool:
    try:
        clicked = page.evaluate(
            """() => {
                const labels = ['กลับหน้าหลัก', 'กลับ'];
                for (const label of labels) {
                    for (const button of document.querySelectorAll('button')) {
                        if (button.textContent.trim().includes(label) && button.offsetParent !== null) {
                            button.click();
                            return true;
                        }
                    }
                }
                for (const label of labels) {
                    for (const link of document.querySelectorAll('a')) {
                        if (link.textContent.trim().includes(label) && link.offsetParent !== null) {
                            link.click();
                            return true;
                        }
                    }
                }
                return false;
            }"""
        )
    except Exception:
        return False
    if clicked:
        _logged_sleep(2)
    return bool(clicked)


def _results_match_scope_and_page(page, *, keyword: str, target_page_num: int) -> bool:
    if not _results_page_available(page, allow_no_results=False):
        return False
    scope = inspect_search_scope(page)
    if (
        _compact_visible_text(keyword)
        and (scope.controls_present or scope.observed_keyword)
        and _compact_visible_text(scope.observed_keyword) != _compact_visible_text(keyword)
    ):
        return False
    active_num = _extract_active_page_number(page)
    if active_num is not None and active_num != max(1, target_page_num):
        return False
    return True


def _return_to_results(
    page,
    settings: BrowserDiscoverySettings,
    *,
    keyword: str,
    target_page_num: int,
    row_marker: dict[str, object] | None = None,
) -> None:
    recovery_reason = "ok"
    try:
        if _click_main_back_to_results(page):
            wait_for_results_ready(page, settings)
            if _results_match_scope_and_page(
                page, keyword=keyword, target_page_num=target_page_num
            ):
                return
            recovery_reason = "results table or physical page mismatch after main back"
    except SearchPageStateError as exc:
        if exc.reason in _DETERMINISTIC_NON_RESTART_REASONS:
            raise
        recovery_reason = f"main back failed: {exc}"
    except Exception as exc:
        recovery_reason = f"main back failed: {exc}"
    try:
        page.go_back(wait_until="domcontentloaded", timeout=settings.nav_timeout_ms)
        _logged_sleep(2)
        wait_for_results_ready(page, settings)
        if _results_match_scope_and_page(page, keyword=keyword, target_page_num=target_page_num):
            return
        recovery_reason = "results table or physical page mismatch after go_back"
    except SearchPageStateError as exc:
        if exc.reason in _DETERMINISTIC_NON_RESTART_REASONS:
            raise
        recovery_reason = f"go_back failed: {exc}"
    except Exception as exc:
        recovery_reason = f"go_back failed: {exc}"

    log_results_debug_snapshot(
        page,
        keyword,
        f"return_to_results:{recovery_reason}",
        expected_marker=row_marker,
    )
    try:
        if target_page_num > 1:
            restore_results_page(page, keyword, target_page_num, settings)
        else:
            search_keyword(page, keyword, settings)
    except SearchPageStateError as exc:
        if exc.reason in _DETERMINISTIC_NON_RESTART_REASONS:
            raise
        if _is_recovery_browser_error(exc):
            raise BrowserClosedDuringKeyword(
                page_num=target_page_num,
                message=str(exc),
            ) from exc
        raise
    except Exception as exc:
        if _is_recovery_browser_error(exc):
            raise BrowserClosedDuringKeyword(
                page_num=target_page_num,
                message=str(exc),
            ) from exc
        raise
    if not _results_match_scope_and_page(page, keyword=keyword, target_page_num=target_page_num):
        marker_name = str((row_marker or {}).get("project_name") or "")
        log_results_debug_snapshot(
            page,
            keyword,
            f"return_to_results_recovery_failed:{marker_name or 'unknown-row'}",
            expected_marker=row_marker,
        )
        raise ResultsPageRecoveryError(
            keyword=keyword,
            target_page_num=target_page_num,
            row_marker=row_marker,
            reason=recovery_reason,
        )


def _logged_sleep(seconds: float) -> None:
    time.sleep(seconds)
