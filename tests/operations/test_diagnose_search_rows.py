from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from egp_shared_types.enums import DiscoveryPaginationOutcome
from egp_shared_types.exact_canary import ExactIngestionCanaryTarget
from egp_worker.browser_discovery import (
    PaginationAdvanceResult,
    ParsedResultsPage,
    ParsedResultsRow,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "diagnose_search_rows.py"
TARGET_PAYLOAD = {
    "contract_version": 1,
    "kind": "exact_ingestion_canary",
    "tenant_id": "11111111-1111-1111-1111-111111111111",
    "job_id": "22222222-2222-2222-2222-222222222222",
    "profile_id": "33333333-3333-3333-3333-333333333333",
    "keyword": "วิเคราะห์ข้อมูล",
    "live": True,
    "execution_backend": "legacy",
    "browser_required": True,
    "max_pages_per_keyword": 15,
}


def _private_target(tmp_path: Path, payload: dict[str, object] | None = None) -> Path:
    path = tmp_path / "exact-target.json"
    path.write_text(json.dumps(payload or TARGET_PAYLOAD), encoding="utf-8")
    path.chmod(0o600)
    return path


@pytest.fixture()
def diagnose_module():
    spec = importlib.util.spec_from_file_location("diagnose_search_rows", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _parsed_page(page_num: int) -> ParsedResultsPage:
    invitation = page_num == 2
    row = ParsedResultsRow(
        row_ordinal=1,
        project_name=f"sanitized project page {page_num}",
        organization_name="sanitized organization",
        project_number=f"6900000000{page_num}",
        source_status_text=(
            "หนังสือเชิญชวน/ประกาศเชิญชวน" if invitation else "จัดทำสัญญา/บริหารสัญญา"
        ),
        row_marker={"project_name": f"sanitized project page {page_num}"},
        status_eligible=invitation,
        skip_keyword_hit=None,
        cell_texts=("sanitized",),
    )
    return ParsedResultsPage(
        headers=("หน่วยงาน", "ชื่อโครงการ", "สถานะโครงการ"),
        rows=(row,),
        header_signature="sanitized-signature",
        columns=(("organization", 0), ("project_name", 1), ("status", 2)),
    )


def _patch_observation_browser(monkeypatch, module, *, terminal) -> list[int]:
    page = SimpleNamespace(page_num=1)
    visited: list[int] = []
    browser = SimpleNamespace(close=lambda: None)
    playwright = SimpleNamespace(stop=lambda: None)
    chrome = SimpleNamespace()
    monkeypatch.setattr(
        module, "acquire_profile_lock", lambda path: object(), raising=False
    )
    monkeypatch.setattr(
        module, "release_profile_lock", lambda handle: None, raising=False
    )

    monkeypatch.setattr(
        module.bd, "launch_real_chrome", lambda settings, **kwargs: chrome
    )
    monkeypatch.setattr(
        module,
        "sync_playwright",
        lambda: SimpleNamespace(start=lambda: playwright),
    )
    monkeypatch.setattr(
        module.bd,
        "connect_playwright_to_chrome",
        lambda pw, settings: (browser, page),
    )
    monkeypatch.setattr(module.bd, "_goto_with_recovery", lambda *args, **kwargs: None)
    monkeypatch.setattr(module.bd, "wait_for_cloudflare", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        module.bd, "wait_for_cloudflare_or_operator", lambda *args, **kwargs: True
    )
    monkeypatch.setattr(module.bd, "search_keyword", lambda *args, **kwargs: None)
    monkeypatch.setattr(module.bd, "is_no_results_page", lambda page: False)
    monkeypatch.setattr(module.bd, "safe_shutdown", lambda **kwargs: None)
    monkeypatch.setattr(module.time, "sleep", lambda *args, **kwargs: None)

    def parse_results_page(current_page):
        visited.append(current_page.page_num)
        return _parsed_page(current_page.page_num)

    def advance_results_page(current_page, settings, *, page_num):
        assert page_num == current_page.page_num
        if page_num == 5:
            return PaginationAdvanceResult(outcome=terminal, next_page_num=page_num)
        current_page.page_num += 1
        return PaginationAdvanceResult(
            outcome=DiscoveryPaginationOutcome.ADVANCED,
            next_page_num=current_page.page_num,
        )

    monkeypatch.setattr(module.bd, "parse_results_page", parse_results_page)
    monkeypatch.setattr(module.bd, "advance_results_page", advance_results_page)
    return visited


def test_observation_canary_accepts_pages_one_through_five_under_cap_fifteen(
    tmp_path: Path,
    monkeypatch,
    diagnose_module,
) -> None:
    release_sha = "a" * 40
    monkeypatch.setenv("EGP_RELEASE_SHA", release_sha)
    monkeypatch.setenv("EGP_BROWSER_PERSISTENT_PROFILE_DIR", str(tmp_path / "profile"))
    visited = _patch_observation_browser(
        monkeypatch,
        diagnose_module,
        terminal=DiscoveryPaginationOutcome.NEXT_CONTROL_ABSENT,
    )
    receipt_path = tmp_path / "observation-receipt.json"
    target_path = _private_target(tmp_path)

    result = diagnose_module.main(
        [
            "--observation-canary",
            "--target-file",
            str(target_path),
            "--max-pages",
            "15",
            "--receipt",
            str(receipt_path),
            "--out-dir",
            str(tmp_path / "diagnostics"),
        ]
    )

    assert result == 0
    assert visited == [1, 2, 3, 4, 5]
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert set(receipt) == {
        "schema_version",
        "stage",
        "status",
        "release_sha",
        "observed_at",
        "checks",
        "errors",
        "target_fingerprint",
    }
    assert receipt["schema_version"] == 1
    assert receipt["stage"] == "observation"
    assert receipt["status"] == "accepted"
    assert receipt["release_sha"] == release_sha
    assert receipt["errors"] == []
    assert (
        receipt["target_fingerprint"]
        == ExactIngestionCanaryTarget.from_mapping(TARGET_PAYLOAD).canonical_digest()
    )
    assert receipt["checks"] == {
        "browser_started": True,
        "eligible_invitation_page": 2,
        "keyword_exact": True,
        "max_pages_per_keyword": 15,
        "page_sequence": [1, 2, 3, 4, 5],
        "persistence_disabled": True,
        "shared_parser": True,
        "terminal_outcome": "next_control_absent",
    }
    serialized = json.dumps(receipt, ensure_ascii=False).casefold()
    for forbidden in (
        "tenant_id",
        "job_id",
        "profile_id",
        "project_number",
        "profile_dir",
        "database_url",
        "artifact_store",
        "supabase",
        '"target_digest"',
    ):
        assert forbidden not in serialized


@pytest.mark.parametrize(
    ("terminal", "expected_error"),
    [
        (DiscoveryPaginationOutcome.NEXT_CONTROL_HIDDEN, "pagination_control_hidden"),
        (
            DiscoveryPaginationOutcome.PAGE_CHANGE_TIMEOUT,
            "pagination_page_change_timeout",
        ),
        (DiscoveryPaginationOutcome.MAX_PAGES_REACHED, "max_pages_before_pinned_cap"),
    ],
)
def test_observation_canary_rejects_failure_or_premature_cap(
    tmp_path: Path,
    monkeypatch,
    diagnose_module,
    terminal: DiscoveryPaginationOutcome,
    expected_error: str,
) -> None:
    monkeypatch.setenv("EGP_RELEASE_SHA", "b" * 40)
    monkeypatch.setenv("EGP_BROWSER_PERSISTENT_PROFILE_DIR", str(tmp_path / "profile"))
    _patch_observation_browser(monkeypatch, diagnose_module, terminal=terminal)
    receipt_path = tmp_path / f"{terminal.value}.json"
    target_path = _private_target(tmp_path)

    result = diagnose_module.main(
        [
            "--observation-canary",
            "--target-file",
            str(target_path),
            "--max-pages",
            "15",
            "--receipt",
            str(receipt_path),
            "--out-dir",
            str(tmp_path / "diagnostics"),
        ]
    )

    assert result == 1
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["status"] == "rejected"
    assert expected_error in receipt["errors"]


def test_observation_canary_rejects_attach_and_requires_pinned_cap_and_receipt(
    diagnose_module,
) -> None:
    with pytest.raises(SystemExit) as attach_error:
        diagnose_module.main(
            [
                "--observation-canary",
                "--attach",
                "--target-file",
                "target.json",
                "--max-pages",
                "15",
                "--receipt",
                "ignored.json",
            ]
        )
    assert attach_error.value.code == 2

    with pytest.raises(SystemExit) as cap_error:
        diagnose_module.main(
            [
                "--observation-canary",
                "--target-file",
                "target.json",
                "--max-pages",
                "5",
                "--receipt",
                "ignored.json",
            ]
        )
    assert cap_error.value.code == 2

    with pytest.raises(SystemExit) as receipt_error:
        diagnose_module.main(
            [
                "--observation-canary",
                "--target-file",
                "target.json",
                "--max-pages",
                "15",
            ]
        )
    assert receipt_error.value.code == 2


def test_observation_canary_rejects_profile_dir_override_before_chrome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    diagnose_module,
) -> None:
    monkeypatch.setenv("EGP_RELEASE_SHA", "1" * 40)
    monkeypatch.setenv(
        "EGP_BROWSER_PERSISTENT_PROFILE_DIR",
        str(tmp_path / "native-profile"),
    )
    monkeypatch.setattr(
        diagnose_module.bd,
        "launch_real_chrome",
        lambda *args, **kwargs: pytest.fail("Chrome launched with overridden profile"),
    )

    with pytest.raises(SystemExit) as error:
        diagnose_module.main(
            [
                "--observation-canary",
                "--target-file",
                str(_private_target(tmp_path)),
                "--profile-dir",
                str(tmp_path / "disposable-profile"),
                "--receipt",
                str(tmp_path / "rejected.json"),
            ]
        )

    assert error.value.code == 2


def test_observation_canary_shutdown_failure_cannot_return_success(
    tmp_path: Path,
    monkeypatch,
    diagnose_module,
) -> None:
    monkeypatch.setenv("EGP_RELEASE_SHA", "c" * 40)
    monkeypatch.setenv("EGP_BROWSER_PERSISTENT_PROFILE_DIR", str(tmp_path / "profile"))
    _patch_observation_browser(
        monkeypatch,
        diagnose_module,
        terminal=DiscoveryPaginationOutcome.NEXT_CONTROL_ABSENT,
    )
    monkeypatch.setattr(
        diagnose_module.bd,
        "safe_shutdown",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("shutdown failed")),
    )
    receipt_path = tmp_path / "shutdown-failure.json"
    target_path = _private_target(tmp_path)

    result = diagnose_module.main(
        [
            "--observation-canary",
            "--target-file",
            str(target_path),
            "--max-pages",
            "15",
            "--receipt",
            str(receipt_path),
        ]
    )

    assert result == 1
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["status"] == "rejected"
    assert receipt["errors"] == ["browser_shutdown_failed"]


def test_observation_canary_closes_connected_browser_and_releases_profile_lock(
    tmp_path: Path,
    monkeypatch,
    diagnose_module,
) -> None:
    monkeypatch.setenv("EGP_RELEASE_SHA", "d" * 40)
    monkeypatch.setenv("EGP_BROWSER_PERSISTENT_PROFILE_DIR", str(tmp_path / "profile"))
    _patch_observation_browser(
        monkeypatch,
        diagnose_module,
        terminal=DiscoveryPaginationOutcome.NEXT_CONTROL_ABSENT,
    )
    shutdown: dict[str, object] = {}
    released: list[object] = []
    monkeypatch.setattr(
        diagnose_module.bd,
        "safe_shutdown",
        lambda **kwargs: shutdown.update(kwargs),
    )
    monkeypatch.setattr(
        diagnose_module,
        "release_profile_lock",
        released.append,
        raising=False,
    )

    result = diagnose_module.main(
        [
            "--observation-canary",
            "--target-file",
            str(_private_target(tmp_path)),
            "--receipt",
            str(tmp_path / "cleanup.json"),
        ]
    )

    assert result == 0
    assert shutdown["browser"] is not None
    assert len(released) == 1


def test_observation_canary_rejects_invalid_private_target_before_chrome(
    tmp_path: Path,
    monkeypatch,
    diagnose_module,
) -> None:
    monkeypatch.setenv("EGP_RELEASE_SHA", "e" * 40)
    invalid = _private_target(
        tmp_path,
        {**TARGET_PAYLOAD, "keyword": " วิเคราะห์ข้อมูล "},
    )
    monkeypatch.setattr(
        diagnose_module.bd,
        "launch_real_chrome",
        lambda *args, **kwargs: pytest.fail("Chrome launched for invalid target"),
    )

    with pytest.raises(SystemExit) as error:
        diagnose_module.main(
            [
                "--observation-canary",
                "--target-file",
                str(invalid),
                "--receipt",
                str(tmp_path / "invalid.json"),
            ]
        )

    assert error.value.code == 2


def test_observation_canary_fails_closed_when_profile_lock_is_busy(
    tmp_path: Path,
    monkeypatch,
    diagnose_module,
) -> None:
    monkeypatch.setenv("EGP_RELEASE_SHA", "f" * 40)
    monkeypatch.setenv("EGP_BROWSER_PERSISTENT_PROFILE_DIR", str(tmp_path / "profile"))
    monkeypatch.setattr(
        diagnose_module,
        "acquire_profile_lock",
        lambda path: (_ for _ in ()).throw(RuntimeError("busy")),
        raising=False,
    )
    monkeypatch.setattr(
        diagnose_module.bd,
        "launch_real_chrome",
        lambda *args, **kwargs: pytest.fail("Chrome launched without profile lock"),
    )
    receipt = tmp_path / "locked.json"

    result = diagnose_module.main(
        [
            "--observation-canary",
            "--target-file",
            str(_private_target(tmp_path)),
            "--receipt",
            str(receipt),
        ]
    )

    assert result == 1
    assert "profile_locked" in json.loads(receipt.read_text())["errors"]


# ---------------------------------------------------------------------------
# PR-C4 Ordinary Diagnostic Tests (T1..T11)
# Appended strictly after line 467; existing 8 --observation-canary tests above
# remain untouched.
# ---------------------------------------------------------------------------


def _patch_ordinary_runtime(
    monkeypatch: pytest.MonkeyPatch,
    module,
    *,
    profile_dir: Path,
    cdp_port: int = 19420,
    pages_by_num: dict[int, tuple[ParsedResultsPage, str | None]] | None = None,
    advances: list[PaginationAdvanceResult] | None = None,
    is_no_results: bool = False,
    cleanup_errors: list[str] | None = None,
    nav_result=None,
    nav_error: Exception | None = None,
    search_error: Exception | None = None,
    chrome_poll_return: int | None = None,
) -> dict[str, object]:
    """Patch ordinary runtime wiring without stubbing away ordinary control flow."""
    state: dict[str, object] = {
        "gotos": [],
        "searches": [],
        "advances": [],
        "locks_acquired": [],
        "locks_released": [],
        "cleanup_calls": [],
        "fence_installed": False,
        "fence_uninstalled": False,
    }
    fake_page = SimpleNamespace(
        url="https://process5.gprocurement.go.th/egp-agpc01-web/announcement",
        page_num=1,
        context=None,
        inner_text=lambda sel="body": (
            f"จำนวนโครงการที่พบ : {(pages_by_num or {}).get(fake_page.page_num, (None, None))[1]}"
            if (pages_by_num or {}).get(fake_page.page_num, (None, None))[1] is not None
            else ""
        ),
        query_selector_all=lambda sel: [],
    )
    fake_browser = SimpleNamespace(close=lambda: None)
    fake_pw = SimpleNamespace(stop=lambda: None)
    fake_chrome = SimpleNamespace(
        pid=424242,
        poll=lambda: chrome_poll_return,
        send_signal=lambda sig: None,
        kill=lambda: None,
        wait=lambda timeout=None: 0,
    )

    monkeypatch.setattr(
        module,
        "acquire_profile_lock",
        lambda path: state["locks_acquired"].append(path) or object(),
    )
    monkeypatch.setattr(
        module,
        "release_profile_lock",
        lambda handle: state["locks_released"].append(handle),
    )
    monkeypatch.setattr(
        module.bd,
        "wait_for_local_tcp_listen",
        lambda host, port, timeout_seconds: False,
    )
    monkeypatch.setattr(
        module.bd,
        "launch_real_chrome",
        lambda settings, **kwargs: fake_chrome,
    )
    monkeypatch.setattr(
        module,
        "sync_playwright",
        lambda: SimpleNamespace(start=lambda: fake_pw),
    )
    monkeypatch.setattr(
        module.bd,
        "connect_playwright_to_chrome",
        lambda pw, settings: (fake_browser, fake_page),
    )

    def _install_fence(target, **kwargs):
        state["fence_installed"] = True

        def _uninstall() -> None:
            state["fence_uninstalled"] = True

        return _uninstall

    monkeypatch.setattr(
        module.bd,
        "install_allowed_navigation_fence",
        _install_fence,
        raising=False,
    )

    def _navigate(page, settings, **kwargs):
        state["gotos"].append(kwargs)
        if nav_error is not None:
            raise nav_error
        if nav_result is not None:
            return nav_result
        return SimpleNamespace(
            strategy=str(kwargs.get("strategy", "direct_announcement")),
            active_page=page,
            opened_popup=None,
            observed_scope=SimpleNamespace(
                observed_keyword="",
                requested_year=kwargs.get("expected_year"),
                observed_year=kwargs.get("expected_year"),
                year_filter_status=(
                    "matched" if kwargs.get("expected_year") else "not_requested"
                ),
                url_host_path="https://process5.gprocurement.go.th/egp-agpc01-web/announcement",
            ),
            controls=None,
            url_host_path="https://process5.gprocurement.go.th/egp-agpc01-web/announcement",
        )

    monkeypatch.setattr(
        module.bd,
        "navigate_to_procurement_search",
        _navigate,
        raising=False,
    )

    def _search(page, keyword, settings, **kwargs):
        state["searches"].append((keyword, kwargs))
        if search_error is not None:
            raise search_error
        snapshot = (
            ParsedResultsPage(headers=("ชื่อโครงการ", "สถานะโครงการ"), rows=())
            if is_no_results
            else (pages_by_num or {1: (_parsed_page(1), "1")})[1][0]
        )
        return SimpleNamespace(
            state="no_results" if is_no_results else "rows",
            scope=SimpleNamespace(
                observed_keyword=keyword,
                requested_year=kwargs.get("expected_year"),
                observed_year=kwargs.get("expected_year"),
                year_filter_status=(
                    "matched" if kwargs.get("expected_year") else "not_requested"
                ),
                url_host_path="https://process5.gprocurement.go.th/egp-agpc01-web/announcement",
            ),
            snapshot=snapshot,
            physical_page=None if is_no_results else 1,
            submission_evidence=None,
        )

    monkeypatch.setattr(module.bd, "search_keyword", _search)
    monkeypatch.setattr(module.bd, "is_no_results_page", lambda page: is_no_results)

    def _parse(page):
        entry = (pages_by_num or {1: (_parsed_page(1), "1")}).get(page.page_num)
        return entry[0] if entry else _parsed_page(page.page_num)

    monkeypatch.setattr(module.bd, "parse_results_page", _parse)

    advance_iter = iter(
        advances
        if advances is not None
        else [
            PaginationAdvanceResult(
                outcome=DiscoveryPaginationOutcome.NEXT_CONTROL_ABSENT,
                next_page_num=1,
            )
        ]
    )

    def _advance(page, settings, *, page_num, **kwargs):
        state["advances"].append(page_num)
        res = next(advance_iter)
        if res.outcome is DiscoveryPaginationOutcome.ADVANCED:
            page.page_num = res.next_page_num
        return res

    monkeypatch.setattr(module.bd, "advance_results_page", _advance)

    def _close_owned(**kwargs):
        state["cleanup_calls"].append(kwargs)
        return list(cleanup_errors or [])

    monkeypatch.setattr(
        module.bd,
        "close_owned_browser_session",
        _close_owned,
        raising=False,
    )
    monkeypatch.setattr(module.time, "sleep", lambda *a, **k: None)
    return state


def _single_report(out_dir: Path) -> tuple[Path, dict[str, object]]:
    files = sorted(out_dir.glob("search_rows_*.json"))
    assert len(files) == 1, f"expected 1 report in {out_dir}, got {files}"
    path = files[0]
    return path, json.loads(path.read_text(encoding="utf-8"))


def test_t1_ordinary_navigation_timeout_writes_private_failed_report_and_exits_1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    diagnose_module,
) -> None:
    profile_dir = tmp_path / "profile"
    out_dir = tmp_path / "out"
    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        nav_error=TimeoutError("navigation timed out"),
    )

    rc = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--max-pages",
            "3",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19421",
            "--out-dir",
            str(out_dir),
        ]
    )

    assert rc == 1
    report_path, report = _single_report(out_dir)
    assert (report_path.stat().st_mode & 0o777) == 0o600
    assert report["schema_version"] == 2
    assert report["report_kind"] == "ordinary_diagnostic"
    assert report["outcome"] == "failed"
    assert report["coverage"] == "unavailable"
    assert report["pages"] == []
    assert report["page_sequence"] == []
    assert report["error"] is not None


def test_t2_ordinary_false_landing_verification_prevents_search_navigation_and_exits_1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    diagnose_module,
) -> None:
    profile_dir = tmp_path / "profile"
    out_dir = tmp_path / "out"
    from egp_worker.browser_discovery import (
        SearchFailureReason,
        SearchPageStateError,
        SearchStage,
    )

    state = _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        nav_error=SearchPageStateError(
            "landing verification failed",
            reason=SearchFailureReason.BLANK_SHELL,
            stage=SearchStage.LANDING,
        ),
    )

    rc = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19422",
            "--out-dir",
            str(out_dir),
        ]
    )

    assert rc == 1
    assert state["searches"] == []
    _, report = _single_report(out_dir)
    assert report["outcome"] == "failed"
    assert report["reason"] == SearchFailureReason.BLANK_SHELL.value
    assert report["coverage"] == "unavailable"


def test_t3_ordinary_false_search_controls_verification_prevents_submit_and_exits_1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    diagnose_module,
) -> None:
    profile_dir = tmp_path / "profile"
    out_dir = tmp_path / "out"
    from egp_worker.browser_discovery import (
        SearchFailureReason,
        SearchPageStateError,
        SearchStage,
    )

    state = _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        nav_error=SearchPageStateError(
            "search controls unavailable",
            reason=SearchFailureReason.SEARCH_CONTROLS_UNAVAILABLE,
            stage=SearchStage.CONTROLS,
        ),
    )

    rc = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19423",
            "--out-dir",
            str(out_dir),
        ]
    )

    assert rc == 1
    assert state["searches"] == []
    assert state["advances"] == []
    _, report = _single_report(out_dir)
    assert report["outcome"] == "failed"
    assert report["reason"] == SearchFailureReason.SEARCH_CONTROLS_UNAVAILABLE.value
    assert report["pages"] == []


def test_t4_ordinary_verified_initial_empty_returns_0_with_null_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    diagnose_module,
) -> None:
    profile_dir = tmp_path / "profile"
    out_dir = tmp_path / "out"
    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        is_no_results=True,
    )

    rc = diagnose_module.main(
        [
            "--keyword",
            "คำค้นไม่มีผลลัพธ์",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19424",
            "--out-dir",
            str(out_dir),
        ]
    )

    assert rc == 0
    _, report = _single_report(out_dir)
    assert report["schema_version"] == 2
    assert report["report_kind"] == "ordinary_diagnostic"
    assert report["outcome"] == "success"
    assert report["reason"] == "keyword_no_results"
    assert report["coverage"] == "complete"
    assert report["terminal_pagination_reason"] == "keyword_no_results"
    assert report["error"] is None
    assert report["pages"] == []
    assert report["page_sequence"] == []
    assert report["totals"]["rows_scanned"] == 0


def test_t5_ordinary_natural_terminal_bounded_cap_and_incomplete_found_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    diagnose_module,
) -> None:
    profile_dir = tmp_path / "profile"

    # (a) Natural terminal (NEXT_CONTROL_DISABLED) -> complete, exit 0
    out_nat = tmp_path / "out_nat"
    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        pages_by_num={1: (_parsed_page(1), "1")},
        advances=[
            PaginationAdvanceResult(
                outcome=DiscoveryPaginationOutcome.NEXT_CONTROL_DISABLED,
                next_page_num=1,
            )
        ],
    )
    rc_nat = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--max-pages",
            "5",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19425",
            "--out-dir",
            str(out_nat),
        ]
    )
    assert rc_nat == 0
    _, rep_nat = _single_report(out_nat)
    assert rep_nat["outcome"] == "success"
    assert rep_nat["coverage"] == "complete"
    assert rep_nat["terminal_pagination_reason"] == "next_control_disabled"

    # (b) Deliberate cap (--max-pages 2) -> bounded, exit 0, no advance past cap
    out_cap = tmp_path / "out_cap"
    state_cap = _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        pages_by_num={1: (_parsed_page(1), "10"), 2: (_parsed_page(2), "10")},
        advances=[
            PaginationAdvanceResult(
                outcome=DiscoveryPaginationOutcome.ADVANCED, next_page_num=2
            ),
            PaginationAdvanceResult(
                outcome=DiscoveryPaginationOutcome.MAX_PAGES_REACHED, next_page_num=2
            ),
        ],
    )
    rc_cap = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--max-pages",
            "2",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19425",
            "--out-dir",
            str(out_cap),
        ]
    )
    assert rc_cap == 0
    assert state_cap["advances"] == [1, 2]
    _, rep_cap = _single_report(out_cap)
    assert rep_cap["outcome"] == "success"
    assert rep_cap["coverage"] == "bounded"
    assert rep_cap["reason"] == "max_pages_reached"
    assert rep_cap["page_sequence"] == [1, 2]

    # (c) Unexpected Next disappearance when egp_results_found_count > rows_scanned -> partial, exit 1
    out_inc = tmp_path / "out_inc"
    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        pages_by_num={1: (_parsed_page(1), "25")},
        advances=[
            PaginationAdvanceResult(
                outcome=DiscoveryPaginationOutcome.NEXT_CONTROL_ABSENT,
                next_page_num=1,
            )
        ],
    )
    rc_inc = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--max-pages",
            "5",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19425",
            "--out-dir",
            str(out_inc),
        ]
    )
    assert rc_inc == 1
    _, rep_inc = _single_report(out_inc)
    assert rep_inc["outcome"] == "partial"
    assert rep_inc["coverage"] == "incomplete"
    assert rep_inc["reason"] == "pagination_incomplete_vs_found_count"
    assert len(rep_inc["pages"]) == 1

    # (d) Vanished table / 0-row page at cap (--max-pages 1) MUST NOT exit 0
    out_zero = tmp_path / "out_zero"
    empty_parsed = ParsedResultsPage(headers=(), rows=())
    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        pages_by_num={1: (empty_parsed, "10")},
        advances=[
            PaginationAdvanceResult(
                outcome=DiscoveryPaginationOutcome.MAX_PAGES_REACHED,
                next_page_num=1,
            )
        ],
    )
    rc_zero = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--max-pages",
            "1",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19425",
            "--out-dir",
            str(out_zero),
        ]
    )
    assert rc_zero == 1
    _, rep_zero = _single_report(out_zero)
    assert rep_zero["outcome"] == "failed"
    assert rep_zero["reason"] == "results_schema_mismatch"


@pytest.mark.parametrize(
    "failure_outcome",
    [
        DiscoveryPaginationOutcome.NEXT_CONTROL_HIDDEN,
        DiscoveryPaginationOutcome.NEXT_CLICK_FAILED,
        DiscoveryPaginationOutcome.PAGE_CHANGE_TIMEOUT,
        DiscoveryPaginationOutcome.UNEXPECTED_NO_RESULTS,
        DiscoveryPaginationOutcome.SITE_ERROR,
    ],
)
def test_t6_ordinary_pagination_failure_after_page_1_preserves_partial_and_exits_1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    diagnose_module,
    failure_outcome: DiscoveryPaginationOutcome,
) -> None:
    profile_dir = tmp_path / "profile"
    out_dir = tmp_path / f"out_{failure_outcome.value}"
    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        pages_by_num={1: (_parsed_page(1), "20")},
        advances=[PaginationAdvanceResult(outcome=failure_outcome, next_page_num=1)],
    )

    rc = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--max-pages",
            "5",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19426",
            "--out-dir",
            str(out_dir),
        ]
    )

    assert rc == 1
    _, report = _single_report(out_dir)
    assert report["outcome"] == "partial"
    assert report["coverage"] == "incomplete"
    assert report["page_sequence"] == [1]
    assert len(report["pages"]) == 1
    assert report["terminal_pagination_reason"] == failure_outcome.value


def test_t7_ordinary_rejects_invalid_sequences_premature_cap_and_flag_bleed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    diagnose_module,
) -> None:
    profile_dir = tmp_path / "profile"
    monkeypatch.setattr(
        diagnose_module.bd,
        "launch_real_chrome",
        lambda *a, **k: pytest.fail("Chrome must not launch for invalid CLI flags"),
    )

    # --max-pages 0 rejected (exit 2)
    with pytest.raises(SystemExit) as e_zero:
        diagnose_module.main(["--max-pages", "0", "--profile-dir", str(profile_dir)])
    assert e_zero.value.code == 2

    # Formal flags in ordinary mode rejected (exit 2)
    with pytest.raises(SystemExit) as e_receipt:
        diagnose_module.main(
            [
                "--profile-dir",
                str(profile_dir),
                "--receipt",
                str(tmp_path / "r.json"),
            ]
        )
    assert e_receipt.value.code == 2

    with pytest.raises(SystemExit) as e_target:
        diagnose_module.main(
            [
                "--profile-dir",
                str(profile_dir),
                "--target-file",
                str(tmp_path / "t.json"),
            ]
        )
    assert e_target.value.code == 2

    # Ordinary-only flags in --observation-canary mode rejected (exit 2)
    monkeypatch.setenv("EGP_RELEASE_SHA", "a" * 40)
    with pytest.raises(SystemExit) as e_strat:
        diagnose_module.main(
            [
                "--observation-canary",
                "--target-file",
                str(_private_target(tmp_path)),
                "--receipt",
                str(tmp_path / "r.json"),
                "--entry-strategy",
                "landing_procurement_search",
            ]
        )
    assert e_strat.value.code == 2

    with pytest.raises(SystemExit) as e_year:
        diagnose_module.main(
            [
                "--observation-canary",
                "--target-file",
                str(_private_target(tmp_path)),
                "--receipt",
                str(tmp_path / "r.json"),
                "--year",
                "2570",
            ]
        )
    assert e_year.value.code == 2

    # Premature MAX_PAGES_REACHED before max_pages -> rejected (exit 1)
    out_premature = tmp_path / "out_premature"
    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        pages_by_num={1: (_parsed_page(1), "10")},
        advances=[
            PaginationAdvanceResult(
                outcome=DiscoveryPaginationOutcome.MAX_PAGES_REACHED,
                next_page_num=1,
            )
        ],
    )
    rc_premature = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--max-pages",
            "3",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19427",
            "--out-dir",
            str(out_premature),
        ]
    )
    assert rc_premature == 1
    _, rep_premature = _single_report(out_premature)
    assert rep_premature["outcome"] == "partial"

    # Skipped page sequence (1 -> 3) -> rejected (exit 1)
    out_skip = tmp_path / "out_skip"
    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        pages_by_num={1: (_parsed_page(1), "3"), 3: (_parsed_page(3), "3")},
        advances=[
            PaginationAdvanceResult(
                outcome=DiscoveryPaginationOutcome.ADVANCED, next_page_num=3
            ),
        ],
    )
    rc_skip = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--max-pages",
            "5",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19427",
            "--out-dir",
            str(out_skip),
        ]
    )
    assert rc_skip == 1
    _, rep_skip = _single_report(out_skip)
    assert rep_skip["outcome"] == "partial"
    assert rep_skip["reason"] == "page_sequence_not_contiguous"

    # Missing terminal outcome (ADVANCED past max_pages=2) -> partial, pagination_terminal_missing
    out_missing_term = tmp_path / "out_missing_term"
    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        pages_by_num={1: (_parsed_page(1), "10"), 2: (_parsed_page(2), "10")},
        advances=[
            PaginationAdvanceResult(
                outcome=DiscoveryPaginationOutcome.ADVANCED, next_page_num=2
            ),
            PaginationAdvanceResult(
                outcome=DiscoveryPaginationOutcome.ADVANCED, next_page_num=3
            ),
        ],
    )
    rc_missing = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--max-pages",
            "2",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19427",
            "--out-dir",
            str(out_missing_term),
        ]
    )
    assert rc_missing == 1
    _, rep_missing = _single_report(out_missing_term)
    assert rep_missing["outcome"] == "partial"
    assert rep_missing["coverage"] == "incomplete"
    assert rep_missing["reason"] == "pagination_terminal_missing"
    assert rep_missing["page_sequence"] == [1, 2]
    assert rep_missing["error"] is not None

    # Repeated / backward page sequence (1 -> 1) -> partial, page_sequence_not_contiguous
    out_repeat = tmp_path / "out_repeat"
    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        pages_by_num={1: (_parsed_page(1), "10")},
        advances=[
            PaginationAdvanceResult(
                outcome=DiscoveryPaginationOutcome.ADVANCED, next_page_num=1
            ),
        ],
    )
    rc_repeat = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--max-pages",
            "3",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19427",
            "--out-dir",
            str(out_repeat),
        ]
    )
    assert rc_repeat == 1
    _, rep_repeat = _single_report(out_repeat)
    assert rep_repeat["outcome"] == "partial"
    assert rep_repeat["reason"] == "page_sequence_not_contiguous"

    # --year mismatch -> fails closed (exit 1)
    out_year = tmp_path / "out_year"
    from egp_worker.browser_discovery import (
        SearchFailureReason,
        SearchPageStateError,
        SearchStage,
    )

    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        nav_error=SearchPageStateError(
            "year filter mismatch",
            reason=SearchFailureReason.SCOPE_YEAR_UNVERIFIED,
            stage=SearchStage.CONTROLS,
        ),
    )
    rc_year = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--year",
            "2570",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19427",
            "--out-dir",
            str(out_year),
        ]
    )
    assert rc_year == 1
    _, rep_year = _single_report(out_year)
    assert rep_year["outcome"] == "failed"
    assert rep_year["reason"] == "scope_year_unverified"


def test_t8_ordinary_real_cleanup_failures_surface_and_force_exit_1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    diagnose_module,
) -> None:
    profile_dir = tmp_path / "profile"
    out_dir = tmp_path / "out"
    # Capture the REAL close_owned_browser_session BEFORE _patch_ordinary_runtime patches it!
    from egp_worker.browser_discovery import close_owned_browser_session as real_close

    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        pages_by_num={1: (_parsed_page(1), "1")},
    )
    monkeypatch.setattr(
        diagnose_module.bd,
        "close_owned_browser_session",
        real_close,
    )
    attempts: list[str] = []

    class _FailingBrowser:
        def close(self) -> None:
            attempts.append("browser_close")
            raise RuntimeError("browser close boom")

    class _FailingPw:
        def stop(self) -> None:
            attempts.append("pw_stop")
            raise RuntimeError("pw stop boom")

    class _ImmortalProc:
        pid = 999991

        def poll(self):
            return None

        def send_signal(self, sig) -> None:
            attempts.append(f"signal:{sig}")

        def kill(self) -> None:
            attempts.append("kill")

        def wait(self, timeout=None):
            raise TimeoutError("still alive")

    monkeypatch.setattr(
        diagnose_module.bd,
        "launch_real_chrome",
        lambda settings, **kwargs: _ImmortalProc(),
    )
    monkeypatch.setattr(
        diagnose_module,
        "sync_playwright",
        lambda: SimpleNamespace(start=lambda: _FailingPw()),
    )
    fake_page = SimpleNamespace(
        url="https://process5.gprocurement.go.th/egp-agpc01-web/announcement",
        page_num=1,
        context=None,
        inner_text=lambda sel="body": "จำนวนโครงการที่พบ : 1",
        query_selector_all=lambda sel: [],
    )
    monkeypatch.setattr(
        diagnose_module.bd,
        "connect_playwright_to_chrome",
        lambda pw, settings: (_FailingBrowser(), fake_page),
    )
    monkeypatch.setattr(
        diagnose_module,
        "release_profile_lock",
        lambda handle: (
            attempts.append("unlock") or (_ for _ in ()).throw(OSError("unlock failed"))
        ),
    )

    rc = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19428",
            "--out-dir",
            str(out_dir),
        ]
    )

    assert rc == 1
    assert "browser_close" in attempts
    assert "pw_stop" in attempts
    assert "kill" in attempts
    assert "unlock" in attempts
    _, report = _single_report(out_dir)
    assert report["outcome"] == "failed"
    assert report["coverage"] == "complete"
    assert "browser_close_failed" in report["cleanup_errors"]
    assert "playwright_stop_failed" in report["cleanup_errors"]
    assert "chrome_still_alive" in report["cleanup_errors"]
    assert "profile_unlock_failed" in report["cleanup_errors"]

    # Real subprocess tree with owns_process_group=True: leader exits on SIGTERM while
    # child ignores SIGTERM and must be reaped cleanly via SIGKILL without false chrome_still_alive!
    import subprocess
    import sys

    leader = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import signal, subprocess, sys, time; "
                "subprocess.Popen([sys.executable, '-c', "
                '"import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"]); '
                "time.sleep(30)"
            ),
        ],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    import time as _real_time

    _real_time.sleep(0.25)
    pgrp_errors = real_close(
        chrome_proc=leader,
        owns_process_group=True,
        grace_seconds=0.3,
    )
    assert pgrp_errors == []
    assert leader.poll() is not None


def test_t9_ordinary_private_atomic_publication_and_failure_handling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    diagnose_module,
) -> None:
    profile_dir = tmp_path / "profile"

    # (a) Hostile symlink out_dir -> must fail with exit 1
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    symlink_dir = tmp_path / "sym_out"
    symlink_dir.symlink_to(real_dir)
    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        pages_by_num={1: (_parsed_page(1), "1")},
    )
    rc_sym = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19429",
            "--out-dir",
            str(symlink_dir),
        ]
    )
    assert rc_sym == 1
    assert list(real_dir.iterdir()) == []

    # (b) Permissive umask (0o000) still yields 0o600 and same-second runs do not clobber
    out_dir = tmp_path / "private_out"
    import os

    old_umask = os.umask(0o000)
    try:
        for _ in range(2):
            _patch_ordinary_runtime(
                monkeypatch,
                diagnose_module,
                profile_dir=profile_dir,
                pages_by_num={1: (_parsed_page(1), "1")},
            )
            rc = diagnose_module.main(
                [
                    "--keyword",
                    "วิเคราะห์ข้อมูล",
                    "--profile-dir",
                    str(profile_dir),
                    "--cdp-port",
                    "19429",
                    "--out-dir",
                    str(out_dir),
                ]
            )
            assert rc == 0
    finally:
        os.umask(old_umask)
    written = sorted(out_dir.glob("search_rows_*.json"))
    assert len(written) == 2
    for path in written:
        assert (path.stat().st_mode & 0o777) == 0o600

    # (c) Publication OSError returns exit 1 (never 0)
    out_fail = tmp_path / "out_fail"
    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        pages_by_num={1: (_parsed_page(1), "1")},
    )
    monkeypatch.setattr(
        diagnose_module,
        "_write_private_json_atomic",
        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
    )
    rc_fail = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19429",
            "--out-dir",
            str(out_fail),
        ]
    )
    assert rc_fail == 1


def test_t10_ordinary_rejects_attach_occupied_port_busy_lock_and_dead_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    diagnose_module,
) -> None:
    import socket

    profile_dir = tmp_path / "profile"

    # (a) Ordinary --attach rejected before browser launch (exit 2)
    monkeypatch.setattr(
        diagnose_module.bd,
        "launch_real_chrome",
        lambda *a, **k: pytest.fail("Chrome must not launch when --attach is rejected"),
    )
    monkeypatch.setattr(
        diagnose_module,
        "sync_playwright",
        lambda *a, **k: pytest.fail(
            "Playwright must not start when --attach is rejected"
        ),
    )
    with pytest.raises(SystemExit) as attach_exc:
        diagnose_module.main(
            [
                "--attach",
                "--profile-dir",
                str(profile_dir),
                "--out-dir",
                str(tmp_path / "out_attach"),
            ]
        )
    assert attach_exc.value.code == 2

    # (b) Occupied CDP port fails closed without touching sentinel listener!
    sentinel = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sentinel.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sentinel.bind(("127.0.0.1", 0))
    sentinel.listen(1)
    occupied_port = sentinel.getsockname()[1]
    out_port = tmp_path / "out_port"
    try:
        monkeypatch.setattr(
            diagnose_module, "acquire_profile_lock", lambda path: object()
        )
        monkeypatch.setattr(
            diagnose_module, "release_profile_lock", lambda handle: None
        )
        monkeypatch.setattr(
            diagnose_module.bd,
            "launch_real_chrome",
            lambda *a, **k: pytest.fail("Chrome must not launch on occupied CDP port"),
        )
        monkeypatch.setattr(
            diagnose_module.bd,
            "connect_playwright_to_chrome",
            lambda *a, **k: pytest.fail("Must not connect to occupied CDP port"),
        )
        rc_port = diagnose_module.main(
            [
                "--profile-dir",
                str(profile_dir),
                "--cdp-port",
                str(occupied_port),
                "--out-dir",
                str(out_port),
            ]
        )
        assert rc_port == 1
        # Sentinel listener is still bound and alive
        assert sentinel.getsockname()[1] == occupied_port
    finally:
        sentinel.close()
    _, rep_port = _single_report(out_port)
    assert rep_port["outcome"] == "failed"
    assert rep_port["reason"] == "cdp_port_occupied"

    # (c) Busy profile lock fails closed before launch
    out_lock = tmp_path / "out_lock"
    monkeypatch.setattr(
        diagnose_module.bd,
        "wait_for_local_tcp_listen",
        lambda host, port, timeout_seconds: False,
    )
    monkeypatch.setattr(
        diagnose_module,
        "acquire_profile_lock",
        lambda path: (_ for _ in ()).throw(RuntimeError("locked")),
    )
    monkeypatch.setattr(
        diagnose_module.bd,
        "launch_real_chrome",
        lambda *a, **k: pytest.fail("Chrome must not launch when profile lock is busy"),
    )
    rc_lock = diagnose_module.main(
        [
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19431",
            "--out-dir",
            str(out_lock),
        ]
    )
    assert rc_lock == 1
    _, rep_lock = _single_report(out_lock)
    assert rep_lock["outcome"] == "failed"
    assert rep_lock["reason"] == "profile_locked"

    # (d) Dead Chrome PID post-launch fails closed before connect_playwright_to_chrome
    out_dead = tmp_path / "out_dead"
    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        chrome_poll_return=1,
    )
    monkeypatch.setattr(
        diagnose_module.bd,
        "connect_playwright_to_chrome",
        lambda *a, **k: pytest.fail("must not connect to dead Chrome PID"),
    )
    rc_dead = diagnose_module.main(
        [
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19432",
            "--out-dir",
            str(out_dead),
        ]
    )
    assert rc_dead == 1
    _, rep_dead = _single_report(out_dead)
    assert rep_dead["outcome"] == "failed"
    assert rep_dead["reason"] == "chrome_launch_failed"


def test_t11_ordinary_report_rejected_by_formal_validator_and_sanitizes_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    diagnose_module,
) -> None:
    profile_dir = tmp_path / "profile"
    out_ok = tmp_path / "out_ok"
    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        pages_by_num={1: (_parsed_page(1), "1")},
    )
    rc_ok = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19433",
            "--out-dir",
            str(out_ok),
        ]
    )
    assert rc_ok == 0
    _, ok_report = _single_report(out_ok)

    # Load real scripts/track_bc_verify.py and assert formal validator rejects ordinary report
    import sys

    verify_spec = importlib.util.spec_from_file_location(
        "track_bc_verify_check", REPO_ROOT / "scripts" / "track_bc_verify.py"
    )
    assert verify_spec is not None and verify_spec.loader is not None
    verify_mod = importlib.util.module_from_spec(verify_spec)
    sys.modules[verify_spec.name] = verify_mod
    try:
        verify_spec.loader.exec_module(verify_mod)
    finally:
        sys.modules.pop(verify_spec.name, None)
    assert verify_mod._observation_receipt_is_valid(ok_report) is False

    # Secret-bearing exception + session-bearing URL must be redacted in JSON, stdout, stderr
    out_sec = tmp_path / "out_sec"
    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        nav_error=RuntimeError(
            "failed at https://user:SUPER_SECRET_PW@process5.gprocurement.go.th/search?token=TOK_SECRET_999&sid=SID_888"
        ),
    )
    capsys.readouterr()
    rc_sec = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19434",
            "--out-dir",
            str(out_sec),
        ]
    )
    captured = capsys.readouterr()
    assert rc_sec == 1
    report_path, _ = _single_report(out_sec)
    combined = report_path.read_text(encoding="utf-8") + captured.out + captured.err
    for secret in ("SUPER_SECRET_PW", "TOK_SECRET_999", "SID_888"):
        assert secret not in combined

    # Secret-bearing observed_year fallback must also be sanitized in report JSON
    out_year_sec = tmp_path / "out_year_sec"
    _patch_ordinary_runtime(
        monkeypatch,
        diagnose_module,
        profile_dir=profile_dir,
        pages_by_num={1: (_parsed_page(1), "1")},
        nav_result=SimpleNamespace(
            strategy="direct_announcement",
            active_page=SimpleNamespace(
                url="https://process5.gprocurement.go.th/egp-agpc01-web/announcement",
                page_num=1,
                context=None,
                inner_text=lambda sel="body": "จำนวนโครงการที่พบ : 1",
                query_selector_all=lambda sel: [],
            ),
            opened_popup=None,
            observed_scope=SimpleNamespace(
                observed_keyword="วิเคราะห์ข้อมูล",
                requested_year=None,
                observed_year="https://user:PW_YEAR_LEAK@evil.test/?token=YEAR_TOK_LEAK",
                year_filter_status="not_requested",
                url_host_path="https://process5.gprocurement.go.th/egp-agpc01-web/announcement?sid=URL_SID_LEAK",
            ),
            controls=None,
            url_host_path="https://process5.gprocurement.go.th/egp-agpc01-web/announcement",
        ),
    )
    rc_ys = diagnose_module.main(
        [
            "--keyword",
            "วิเคราะห์ข้อมูล",
            "--profile-dir",
            str(profile_dir),
            "--cdp-port",
            "19435",
            "--out-dir",
            str(out_year_sec),
        ]
    )
    assert rc_ys == 0
    ys_path, _ = _single_report(out_year_sec)
    ys_text = ys_path.read_text(encoding="utf-8")
    for secret in ("PW_YEAR_LEAK", "YEAR_TOK_LEAK", "URL_SID_LEAK"):
        assert secret not in ys_text
