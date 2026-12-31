from __future__ import annotations

import json
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from egp_shared_types import enums as shared_enums
from egp_shared_types.enums import (
    ArtifactBucket,
    CandidateTerminalReason,
    CrawlOutcomeReason,
    ProcurementType,
    ProjectDetailReason,
    ProjectState,
)
from egp_worker import browser_discovery as browser_discovery_module
from egp_worker.browser_close_check import (
    _collect_documents_for_observation,
    _find_matching_observation_on_page,
)
from egp_worker.browser_discovery import (
    BrowserClosedDuringKeyword,
    BrowserDiscoverySettings,
    CLOUDFLARE_VERIFICATION_REQUIRED_MESSAGE,
    EXPECTED_RESULTS_HEADER_SIGNATURE,
    KeywordScanAccumulator,
    LiveDiscoveryPartialError,
    NEXT_PAGE_SELECTOR,
    ResultsColumnsError,
    _LIVE_PROGRESS_CALLBACK,
    _results_header_signature,
    ResultsPageRecoveryError,
    SearchPageStateError,
    DetailOutcomeSink,
    _collect_documents_for_payload,
    _collect_keyword_projects,
    classify_detail_page,
    _resolve_results_row_index,
    _run_project_extraction_with_timeout,
    _return_to_results,
    _goto_with_recovery,
    _infer_procurement_type,
    build_results_debug_snapshot,
    click_search_button,
    connect_playwright_to_chrome,
    crawl_live_discovery,
    get_results_rows,
    get_results_page_marker,
    resolve_results_columns,
    is_no_results_page,
    log_results_debug_snapshot,
    navigate_to_project_by_row,
    open_and_extract_project,
    results_page_marker_changed,
    restore_results_page,
    search_keyword,
    wait_for_cloudflare,
    wait_for_cloudflare_or_operator,
    wait_for_results_ready,
    _wait_for_search_results_stable,
    _wait_for_search_controls_ready,
)


class FakeButton:
    def __init__(self) -> None:
        self.click_calls = 0

    def click(self) -> None:
        self.click_calls += 1


class FakePage:
    def __init__(self, *, evaluate_results: list[object] | None = None) -> None:
        self.evaluate_results = list(evaluate_results or [])
        self.evaluate_calls: list[object] = []
        self.wait_calls: list[tuple[str, int | None]] = []
        self.buttons: list[FakeButton] = []

    def evaluate(self, script, arg=None):
        self.evaluate_calls.append((script, arg))
        if self.evaluate_results:
            result = self.evaluate_results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result
        return False

    def wait_for_selector(self, selector: str, timeout: int | None = None):
        self.wait_calls.append((selector, timeout))
        button = FakeButton()
        self.buttons.append(button)
        return button


class FakeCloudflareButton:
    def __init__(self, *, disabled: bool) -> None:
        self.disabled = disabled

    def is_visible(self) -> bool:
        return True

    def get_attribute(self, name: str):
        if name == "disabled":
            return "" if self.disabled else None
        return None


class FakeCloudflarePage:
    def __init__(self, *, enabled_after_reload: bool = True) -> None:
        self.enabled_after_reload = enabled_after_reload
        self.reload_calls = 0
        self.goto_calls: list[tuple[str, str | None, int | None]] = []
        self.url = "https://process5.gprocurement.go.th/egp-agpc01-web/announcement"
        self._input = FakeSearchInput()

    def _cleared(self) -> bool:
        return self.reload_calls > 0 and self.enabled_after_reload

    def query_selector(self, selector: str):
        if "button:has-text('ค้นหา')" in selector:
            return FakeCloudflareButton(disabled=not self._cleared())
        if "iframe[src*='challenges.cloudflare.com']" in selector:
            return None if self._cleared() else object()
        return None

    def query_selector_all(self, selector: str):
        if "button:has-text('ค้นหา')" in selector:
            return [FakeCloudflareButton(disabled=not self._cleared())]
        if "input" in selector and self._cleared():
            return [self._input]
        return []

    def reload(self, wait_until=None, timeout=None):
        self.reload_calls += 1

    def goto(self, url: str, wait_until=None, timeout=None):
        self.goto_calls.append((url, wait_until, timeout))
        self.reload_calls += 1
        self.url = url


class FakeSearchInput:
    def __init__(self, value: str = "") -> None:
        self._value = value
        self.values: list[str] = []

    def is_visible(self) -> bool:
        return True

    def get_attribute(self, name: str):
        return None

    def click(self) -> None:
        return None

    def fill(self, value: str) -> None:
        self._value = value
        self.values.append(value)

    def input_value(self) -> str:
        return self._value


class FakeSearchPage:
    def __init__(self) -> None:
        self.goto_calls: list[tuple[str, str | None, int | None]] = []
        self.url = "https://process5.gprocurement.go.th/egp-agpc01-web/announcement"
        self._button = FakeCloudflareButton(disabled=False)
        self._input = FakeSearchInput()

    def query_selector(self, selector: str):
        if "button:has-text('ค้นหา')" in selector:
            return self._button
        return None

    def query_selector_all(self, selector: str):
        if "button:has-text('ค้นหา')" in selector:
            return [self._button]
        if "input" in selector:
            return [self._input]
        return []

    def wait_for_selector(self, selector: str, timeout: int | None = None):
        if "button:has-text('ค้นหา')" in selector:
            return self._button
        raise AssertionError(f"unexpected selector: {selector}")

    def goto(self, url: str, wait_until=None, timeout=None):
        self.goto_calls.append((url, wait_until, timeout))
        self.url = url


def _fake_verified_result(
    keyword: str = "แพลตฟอร์ม",
    *,
    state: str = "rows",
) -> browser_discovery_module.VerifiedSearchResult:
    return browser_discovery_module.VerifiedSearchResult(
        state=state,
        scope=browser_discovery_module.ObservedSearchScope(
            observed_keyword=keyword,
            url_host_path=browser_discovery_module.SEARCH_URL,
        ),
        snapshot=browser_discovery_module.ParsedResultsPage(
            headers=tuple(_results_headers()),
            rows=(),
        ),
        physical_page=1 if state == "rows" else None,
    )


class FakeSearchRecoveryPage:
    def __init__(self) -> None:
        self.goto_calls: list[tuple[str, str | None, int | None]] = []
        self.url = "https://process5.gprocurement.go.th/egp-agpc01-web/announcement/procurement/detail"
        self._button = object()

    def query_selector(self, selector: str):
        if "button:has-text('ค้นหา')" in selector and self.url.endswith("/announcement"):
            return self._button
        return None

    def wait_for_selector(self, selector: str, timeout: int | None = None):
        if "button:has-text('ค้นหา')" not in selector:
            raise AssertionError(f"unexpected selector: {selector}")
        if not self.url.endswith("/announcement"):
            raise AssertionError(
                "search button wait attempted before returning to search page"
            )
        return self._button

    def goto(self, url: str, wait_until=None, timeout=None):
        self.goto_calls.append((url, wait_until, timeout))
        self.url = url


class FakeGotoPage:
    def __init__(self, results: list[object]) -> None:
        self.results = list(results)
        self.goto_calls: list[tuple[str, str | None, int | None]] = []
        self.url = "https://example.test/start"

    def goto(self, url: str, wait_until=None, timeout=None):
        self.goto_calls.append((url, wait_until, timeout))
        self.url = url
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


class FakeNextPage:
    def __init__(self, *, pages_to_advance: int) -> None:
        self.remaining_clicks = pages_to_advance

    def query_selector_all(self, selector: str):
        # Provide a header-only results table so header-derived column
        # resolution succeeds; rows come from a monkeypatched get_results_rows.
        if selector == "table":
            return [FakeTable(_results_headers(), [])]
        return []

    def query_selector(self, selector: str):
        if selector == NEXT_PAGE_SELECTOR:
            return FakeNextButton(self)
        return None

    def evaluate(self, script, arg=None):
        if hasattr(arg, "click"):
            arg.click()
        return None


class FakeNextButton:
    def __init__(self, page: FakeNextPage) -> None:
        self.page = page

    def is_visible(self) -> bool:
        return self.page.remaining_clicks > 0

    def click(self, timeout=None) -> None:
        self.page.remaining_clicks -= 1

    def evaluate(self, script):
        return {"ariaDisabled": "false", "disabled": False, "className": ""}


class FakeHeaderCell:
    def __init__(self, text: str) -> None:
        self._text = text

    def inner_text(self) -> str:
        return self._text


class FakeClickTarget:
    def __init__(self, *, navigate_url: str | None = None) -> None:
        self.click_calls = 0
        self.navigate_url = navigate_url
        self.page = None

    def click(self, timeout=None) -> None:
        self.click_calls += 1
        if self.page is not None and self.navigate_url is not None:
            self.page.url = self.navigate_url


class FakeCell:
    def __init__(
        self,
        text: str,
        *,
        click_target: FakeClickTarget | None = None,
        selector_targets: dict[str, FakeClickTarget] | None = None,
    ) -> None:
        self._text = text
        self._click_target = click_target
        self._selector_targets = dict(selector_targets or {})

    def inner_text(self) -> str:
        return self._text

    def query_selector(self, selector: str):
        if selector in self._selector_targets:
            return self._selector_targets[selector]
        if self._click_target is None:
            return None
        if selector in {
            "a[href]",
            "a",
            "button:not([disabled])",
            "[role='button']",
            "egp-all-button",
            ".btn-icon",
            "svg",
            "i",
            "a, button, [role='button'], svg, i",
        }:
            return self._click_target
        return None

    def click(self) -> None:
        if self._click_target is not None:
            self._click_target.click()


class FakeRow:
    def __init__(self, cells: list[FakeCell]) -> None:
        self._cells = cells

    def query_selector_all(self, selector: str):
        if selector == "td":
            return self._cells
        return []

    def inner_text(self) -> str:
        return " ".join(cell.inner_text() for cell in self._cells)


class FakeTable:
    def __init__(
        self, headers: list[str], rows: list[FakeRow], *, body_text: str | None = None
    ) -> None:
        self._headers = [FakeHeaderCell(header) for header in headers]
        self._rows = rows
        self._body_text = body_text

    def query_selector_all(self, selector: str):
        if selector in (
            "thead th, thead td",
            "th",
            "tr:first-child th, tr:first-child td",
        ):
            return self._headers
        if selector == "tbody tr":
            return self._rows
        return []

    def inner_text(self) -> str:
        if self._body_text is not None:
            return self._body_text
        parts = [header.inner_text() for header in self._headers]
        parts.extend(row.inner_text() for row in self._rows)
        return "\n".join(parts)


class FakeActivePageMarker:
    def __init__(self, text: str) -> None:
        self._text = text

    def inner_text(self) -> str:
        return self._text


class FakeResultsPage:
    def __init__(
        self,
        tables: list[FakeTable],
        *,
        active_page: str = "1",
        url: str = "https://process5.gprocurement.go.th/egp-agpc01-web/announcement",
    ) -> None:
        self._tables = tables
        self._active_page = active_page
        self.url = url
        for table in self._tables:
            for row in table.query_selector_all("tbody tr"):
                for cell in row.query_selector_all("td"):
                    for selector in (
                        "a[href]",
                        "a",
                        "button:not([disabled])",
                        "[role='button']",
                        "egp-all-button",
                        ".btn-icon",
                        "svg",
                        "i",
                    ):
                        target = cell.query_selector(selector)
                        if isinstance(target, FakeClickTarget):
                            target.page = self

    def query_selector_all(self, selector: str):
        if selector == "table":
            return self._tables
        return []

    def query_selector(self, selector: str):
        if selector == "li.page-item.active, li.active, .pagination .active":
            return FakeActivePageMarker(self._active_page)
        return None

    def inner_text(self, selector: str) -> str:
        if selector != "body":
            raise AssertionError(f"unexpected selector: {selector}")
        return "\n".join(table.inner_text() for table in self._tables)


class FixturePaginationButton:
    def __init__(self, page: "FixturePaginationPage") -> None:
        self.page = page

    def is_visible(self) -> bool:
        return True

    def evaluate(self, script):
        return {"ariaDisabled": "false", "disabled": False, "className": ""}

    def click(self, timeout=None) -> None:
        self.page.page_index += 1


class FixturePaginationPage:
    def __init__(self, fixture: dict[str, object]) -> None:
        headers = list(fixture["headers"])
        self.tables = [
            FakeTable(
                headers,
                [
                    FakeRow([FakeCell(str(value)) for value in row])
                    for row in page["rows"]
                ],
            )
            for page in fixture["pages"]
        ]
        self.page_index = 0

    def query_selector_all(self, selector: str):
        if selector == "table":
            return [self.tables[self.page_index]]
        if selector == NEXT_PAGE_SELECTOR:
            return (
                [FixturePaginationButton(self)]
                if self.page_index < len(self.tables) - 1
                else []
            )
        return []

    def query_selector(self, selector: str):
        if selector == NEXT_PAGE_SELECTOR:
            buttons = self.query_selector_all(selector)
            return buttons[0] if buttons else None
        if selector == "li.page-item.active, li.active, .pagination .active":
            return FakeActivePageMarker(str(self.page_index + 1))
        return None

    def evaluate(self, script, arg=None):
        if arg is not None:
            arg.click()
        return None

    def inner_text(self, selector: str) -> str:
        assert selector == "body"
        return self.tables[self.page_index].inner_text()


class TypedPaginationButton:
    def __init__(
        self,
        *,
        visible: bool = True,
        disabled: bool = False,
        click_error: bool = False,
    ) -> None:
        self.visible = visible
        self.disabled = disabled
        self.click_error = click_error

    def is_visible(self) -> bool:
        return self.visible

    def evaluate(self, script):
        return {
            "ariaDisabled": "true" if self.disabled else "false",
            "disabled": self.disabled,
            "className": "disabled" if self.disabled else "",
        }

    def click(self, timeout=None) -> None:
        if self.click_error:
            raise RuntimeError("click failed")


class TypedPaginationPage(FakeResultsPage):
    def __init__(self, buttons: list[TypedPaginationButton]) -> None:
        super().__init__([FakeTable(_results_headers(), [])])
        self.buttons = buttons

    def query_selector_all(self, selector: str):
        if selector == NEXT_PAGE_SELECTOR:
            return self.buttons
        return super().query_selector_all(selector)

    def query_selector(self, selector: str):
        if selector == NEXT_PAGE_SELECTOR:
            return self.buttons[0] if self.buttons else None
        return super().query_selector(selector)

    def evaluate(self, script, arg=None):
        if arg is not None:
            if arg.click_error:
                raise RuntimeError("evaluate click failed")
            arg.click()
        return None


class FakeReturnToResultsPage:
    def __init__(self, *, go_back_error: Exception | None = None) -> None:
        self.go_back_error = go_back_error
        self.go_back_calls = 0

    def go_back(self, wait_until=None, timeout=None) -> None:
        self.go_back_calls += 1
        if self.go_back_error is not None:
            raise self.go_back_error


class FakeDetailReturnPage:
    def __init__(self) -> None:
        self.url = "https://process5.gprocurement.go.th/egp-agpc01-web/announcement/procurement/detail"
        self.go_back_calls = 0
        self.main_back_clicks = 0

    def go_back(self, wait_until=None, timeout=None) -> None:
        self.go_back_calls += 1
        raise AssertionError(
            "history back should not be used when main-back button is available"
        )

    def evaluate(self, script, arg=None):
        if "กลับหน้าหลัก" in script:
            self.main_back_clicks += 1
            self.url = "https://process5.gprocurement.go.th/egp-agpc01-web/announcement"
            return True
        return None


class FakeConnectedPage:
    def __init__(self, name: str) -> None:
        self.name = name


class FakeConnectedContext:
    def __init__(self) -> None:
        self.pages = [FakeConnectedPage("stale-page")]
        self.default_timeout: int | None = None
        self.new_page_calls = 0

    def set_default_timeout(self, timeout: int) -> None:
        self.default_timeout = timeout

    def new_page(self):
        self.new_page_calls += 1
        page = FakeConnectedPage(f"fresh-page-{self.new_page_calls}")
        self.pages.append(page)
        return page


class FakeConnectedBrowser:
    def __init__(self, context: FakeConnectedContext) -> None:
        self.contexts = [context]


class FakeConnectedPlaywright:
    def __init__(self, browser: FakeConnectedBrowser) -> None:
        self.chromium = SimpleNamespace(connect_over_cdp=lambda url: browser)


def _results_headers() -> list[str]:
    # Real e-GP layout (7 columns) — a หน่วยงาน column precedes หน่วยจัดซื้อ,
    # so status is at index 5 and the view action at index 6.
    return [
        "ลำดับ",
        "หน่วยงาน",
        "หน่วยจัดซื้อ",
        "ชื่อโครงการ",
        "วงเงินงบประมาณ (บาท)",
        "สถานะโครงการ",
        "ดูข้อมูล",
    ]


def _results_row(
    *,
    index: str,
    organization: str,
    project_name: str,
    purchasing_unit: str = "หน่วยจัดซื้อ X",
    budget: str = "100.00",
    status: str = "หนังสือเชิญชวน/ประกาศเชิญชวน",
    click_target: FakeClickTarget | None = None,
) -> FakeRow:
    return FakeRow(
        [
            FakeCell(index),
            FakeCell(organization),
            FakeCell(purchasing_unit),
            FakeCell(project_name),
            FakeCell(budget),
            FakeCell(status),
            FakeCell("ดูข้อมูล", click_target=click_target),
        ]
    )


def test_results_page_marker_changed_detects_active_page_change() -> None:
    previous = {"active_page": "1", "row_count": 12, "row_sample": "a|b|c"}
    current = {"active_page": "2", "row_count": 12, "row_sample": "a|b|c"}

    assert results_page_marker_changed(previous, current) is True


def test_results_page_marker_changed_detects_row_sample_change() -> None:
    previous = {"active_page": "1", "row_count": 12, "row_sample": "a|b|c"}
    current = {"active_page": "1", "row_count": 12, "row_sample": "d|e|f"}

    assert results_page_marker_changed(previous, current) is True


def test_results_page_marker_changed_false_when_same() -> None:
    previous = {"active_page": "1", "row_count": 12, "row_sample": "a|b|c"}
    current = {"active_page": "1", "row_count": 12, "row_sample": "a|b|c"}

    assert results_page_marker_changed(previous, current) is False


def test_click_search_button_clicks_bound_control_directly() -> None:
    page = FakePage(evaluate_results=[True])
    bound_button = FakeButton()

    click_search_button(page, bound_button, timeout_ms=1234)

    assert bound_button.click_calls == 1
    assert page.evaluate_calls == []
    assert page.wait_calls == []


def test_click_search_button_reresolves_associated_control_when_button_omitted() -> (
    None
):
    bound_button = FakeButton()
    bound_input = FakeSearchInput()
    page = SimpleNamespace(
        url=browser_discovery_module.SEARCH_URL,
        query_selector_all=lambda sel: (
            [bound_button]
            if "button:has-text('ค้นหา')" in sel
            else ([bound_input] if "input" in sel else [])
        ),
    )

    click_search_button(page, None, timeout_ms=4321)

    assert bound_button.click_calls == 1


def test_wait_for_cloudflare_reloads_once_and_then_passes(monkeypatch) -> None:
    page = FakeCloudflarePage(enabled_after_reload=True)
    clock = iter([0.0, 0.0, 1.0, 2.0, 2.0, 2.0, 2.0])

    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )
    monkeypatch.setattr("egp_worker.browser_discovery.time.time", lambda: next(clock))

    assert wait_for_cloudflare(page, timeout_ms=500, reload_retries=1) is True
    assert page.reload_calls == 1


def test_operator_cloudflare_wait_emits_status_and_invalidates_profile_state(
    monkeypatch,
    tmp_path,
) -> None:
    page = FakeCloudflarePage(enabled_after_reload=False)
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    state_path = profile_dir / ".egp-profile-state.json"
    state_path.write_text(
        '{"last_success_at":"2026-06-16T00:00:00+00:00"}', encoding="utf-8"
    )
    settings = BrowserDiscoverySettings(
        browser_profile_dir=profile_dir,
        cloudflare_timeout_ms=500,
        cloudflare_reload_retries=0,
        cloudflare_operator_wait_timeout_ms=10_000,
    )
    progress_events: list[dict[str, object]] = []
    ready_states = iter([False, True, True, True, True, True, True, True, True, True])
    current_time = [0.0]

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare",
        lambda page, timeout_ms, reload_retries=1: False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._search_controls_ready",
        lambda page: next(ready_states),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.time.monotonic",
        lambda: current_time[0],
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep",
        lambda seconds: current_time.__setitem__(0, current_time[0] + seconds),
    )
    token = _LIVE_PROGRESS_CALLBACK.set(progress_events.append)
    try:
        assert wait_for_cloudflare_or_operator(
            page,
            settings,
            require_search_controls=True,
        )
    finally:
        _LIVE_PROGRESS_CALLBACK.reset(token)

    assert not state_path.exists()
    assert progress_events == [
        {
            "stage": "cloudflare_verification_required",
            "keyword": "",
            "message": CLOUDFLARE_VERIFICATION_REQUIRED_MESSAGE,
        }
    ]


def test_wait_for_search_controls_ready_requires_stable_window(monkeypatch) -> None:
    ready_states = iter([False, True, True, True, True, True])
    current_time = [0.0]

    monkeypatch.setattr(
        "egp_worker.browser_discovery._search_controls_ready",
        lambda page: next(ready_states),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.time.monotonic",
        lambda: current_time[0],
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep",
        lambda seconds: current_time.__setitem__(0, current_time[0] + seconds),
    )

    _wait_for_search_controls_ready(object(), timeout_ms=10_000)

    assert current_time[0] == pytest.approx(2.5)


def test_search_keyword_retries_from_fresh_search_page_after_cloudflare_failure(
    monkeypatch,
) -> None:
    page = FakeSearchPage()
    search_input = FakeSearchInput()
    cloudflare_results = iter([False, True])
    settings = BrowserDiscoverySettings(
        nav_timeout_ms=60_000,
        cloudflare_timeout_ms=500,
        cloudflare_reload_retries=0,
        search_page_recovery_retries=1,
    )

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare",
        lambda page, timeout_ms, reload_retries=1: next(cloudflare_results),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.find_search_input", lambda page, btn: search_input
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.click_search_button",
        lambda page, btn=None, timeout_ms=None: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_ready",
        lambda page, settings: _fake_verified_result("ธรรมาภิบาลข้อมูล"),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._wait_for_search_controls_ready",
        lambda page, timeout_ms: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    search_keyword(page, "ธรรมาภิบาลข้อมูล", settings)

    assert page.goto_calls == [
        (
            "https://process5.gprocurement.go.th/egp-agpc01-web/announcement",
            "domcontentloaded",
            60_000,
        )
    ]
    assert search_input.values == ["", "ธรรมาภิบาลข้อมูล"]


def test_search_keyword_preserves_clean_page_retry_after_cloudflare_recovery(
    monkeypatch,
) -> None:
    page = FakeSearchPage()
    search_input = FakeSearchInput()
    cloudflare_results = iter([False, True, True])
    no_results_states = iter([True, False, False])
    goto_calls: list[str] = []
    settings = BrowserDiscoverySettings(
        nav_timeout_ms=60_000,
        cloudflare_timeout_ms=500,
        cloudflare_reload_retries=0,
        search_page_recovery_retries=1,
    )

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare",
        lambda page, timeout_ms, reload_retries=1: next(cloudflare_results),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.find_search_input", lambda page, btn: search_input
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.click_search_button",
        lambda page, btn=None, timeout_ms=None: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_ready",
        lambda page, settings: _fake_verified_result("แพลตฟอร์ม"),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._wait_for_search_controls_ready",
        lambda page, timeout_ms: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.is_no_results_page",
        lambda page: next(no_results_states),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.has_site_error_toast",
        lambda page: False,
        raising=False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._goto_with_recovery",
        lambda page, url, settings: goto_calls.append(url),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    search_keyword(page, "แพลตฟอร์ม", settings)

    assert goto_calls == [
        "https://process5.gprocurement.go.th/egp-agpc01-web/announcement",
        "https://process5.gprocurement.go.th/egp-agpc01-web/announcement",
    ]
    assert search_input.values == ["", "แพลตฟอร์ม", "", "แพลตฟอร์ม"]


def test_search_keyword_waits_for_controls_to_settle_after_cloudflare(
    monkeypatch,
) -> None:
    page = FakeSearchPage()
    search_input = FakeSearchInput()
    call_order: list[str] = []

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare",
        lambda page, timeout_ms, reload_retries=1: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._wait_for_search_controls_ready",
        lambda page, timeout_ms: call_order.append("settle") or True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.find_search_input",
        lambda page, btn: call_order.append("find_input") or search_input,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.click_search_button",
        lambda page, btn=None, timeout_ms=None: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_ready",
        lambda page, settings: _fake_verified_result("แพลตฟอร์ม"),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    search_keyword(page, "แพลตฟอร์ม", BrowserDiscoverySettings())

    assert call_order[:2] == ["settle", "find_input"]


def test_search_keyword_recovers_from_procurement_detail_page_before_waiting_for_button(
    monkeypatch,
) -> None:
    page = FakeSearchRecoveryPage()
    search_input = FakeSearchInput()
    settings = BrowserDiscoverySettings(
        nav_timeout_ms=60_000,
        cloudflare_timeout_ms=500,
        cloudflare_reload_retries=0,
        search_page_recovery_retries=1,
    )

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare",
        lambda page, timeout_ms, reload_retries=1: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.find_search_input", lambda page, btn: search_input
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.click_search_button",
        lambda page, btn=None, timeout_ms=None: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._wait_for_search_controls_ready",
        lambda page, timeout_ms: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_ready",
        lambda page, settings: _fake_verified_result("แพลตฟอร์ม"),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    search_keyword(page, "แพลตฟอร์ม", settings)

    assert page.goto_calls == [
        (
            "https://process5.gprocurement.go.th/egp-agpc01-web/announcement",
            "domcontentloaded",
            60_000,
        )
    ]
    assert search_input.values == ["", "แพลตฟอร์ม"]


def test_search_keyword_raises_on_site_error_toast_after_submit(monkeypatch) -> None:
    page = FakeSearchPage()
    search_input = FakeSearchInput()
    outcomes: list[str] = []
    limiter = SimpleNamespace(record_outcome=outcomes.append)

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare",
        lambda page, timeout_ms, reload_retries=1: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.find_search_input", lambda page, btn: search_input
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.click_search_button",
        lambda page, btn=None, timeout_ms=None: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._wait_for_search_controls_ready",
        lambda page, timeout_ms: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_ready",
        lambda page, settings: _fake_verified_result("แพลตฟอร์ม"),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.has_site_error_toast",
        lambda page: True,
        raising=False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.clear_site_error_toast",
        lambda page: True,
        raising=False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_default_rate_limiter",
        lambda: limiter,
    )

    with pytest.raises(RuntimeError, match="ระบบเกิดข้อผิดพลาด"):
        search_keyword(
            page,
            "แพลตฟอร์ม",
            BrowserDiscoverySettings(search_page_recovery_retries=0),
        )
    assert outcomes == ["site_error"]


def test_search_keyword_retries_site_error_toast_from_clean_page(monkeypatch) -> None:
    page = FakeSearchPage()
    search_input = FakeSearchInput()
    toast_states = [True, False, False, False]
    goto_calls: list[str] = []
    outcomes: list[str] = []
    limiter = SimpleNamespace(record_outcome=outcomes.append)

    def has_toast(page) -> bool:
        return toast_states.pop(0) if toast_states else False

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare",
        lambda page, timeout_ms, reload_retries=1: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.find_search_input", lambda page, btn: search_input
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.click_search_button",
        lambda page, btn=None, timeout_ms=None: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._wait_for_search_controls_ready",
        lambda page, timeout_ms: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_ready",
        lambda page, settings: _fake_verified_result("แพลตฟอร์ม"),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.has_site_error_toast",
        has_toast,
        raising=False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.clear_site_error_toast",
        lambda page: True,
        raising=False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._goto_with_recovery",
        lambda page, url, settings: goto_calls.append(url),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_default_rate_limiter",
        lambda: limiter,
    )

    search_keyword(
        page,
        "แพลตฟอร์ม",
        BrowserDiscoverySettings(search_page_recovery_retries=1),
    )

    assert len(goto_calls) == 1
    assert search_input.values == ["", "แพลตฟอร์ม", "", "แพลตฟอร์ม"]
    assert outcomes == ["site_error", "site_success"]


def test_search_keyword_rejects_stale_results_after_submit(monkeypatch) -> None:
    page = FakeSearchPage()
    search_input = FakeSearchInput()
    stale_marker = {"active_page": "2", "row_count": 3, "row_sample": "stale"}

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare",
        lambda page, timeout_ms, reload_retries=1: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.find_search_input", lambda page, btn: search_input
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.click_search_button",
        lambda page, btn=None, timeout_ms=None: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._wait_for_search_controls_ready",
        lambda page, timeout_ms: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_ready",
        lambda page, settings: _fake_verified_result("แพลตฟอร์ม"),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_page_marker",
        lambda page: stale_marker,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_rows",
        lambda page: [object(), object(), object()],
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.is_no_results_page",
        lambda page: False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.has_site_error_toast",
        lambda page: False,
        raising=False,
    )

    monkeypatch.setattr(
        "egp_worker.browser_discovery._goto_with_recovery",
        lambda page, url, settings, **kwargs: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    with pytest.raises(RuntimeError, match="did not refresh"):
        search_keyword(page, "แพลตฟอร์ม", BrowserDiscoverySettings())


def test_search_keyword_accepts_same_keyword_unchanged_results(monkeypatch) -> None:
    page = FakeSearchPage()
    search_input = FakeSearchInput(value="แพลตฟอร์ม")
    same_marker = {"active_page": "1", "row_count": 3, "row_sample": "แพลตฟอร์ม"}

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare",
        lambda page, timeout_ms, reload_retries=1: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._wait_for_search_controls_ready",
        lambda page, timeout_ms: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.find_search_input", lambda page, btn: search_input
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.click_search_button",
        lambda page, btn=None, timeout_ms=None: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_ready",
        lambda page, settings: _fake_verified_result("แพลตฟอร์ม"),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_page_marker",
        lambda page: same_marker,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_rows",
        lambda page: [object(), object(), object()],
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.is_no_results_page",
        lambda page: False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.has_site_error_toast",
        lambda page: False,
        raising=False,
    )

    search_keyword(page, "แพลตฟอร์ม", BrowserDiscoverySettings())

    assert search_input.values == ["", "แพลตฟอร์ม"]


def test_search_keyword_rejects_unchanged_results_even_when_rows_mention_keyword(
    monkeypatch,
) -> None:
    """C2: row-title keyword substring matching MUST NOT prove result freshness."""
    page = FakeSearchPage()
    search_input = FakeSearchInput(value="คำค้นเก่า")
    same_marker = {
        "active_page": "1",
        "row_count": 3,
        "row_sample": "1|หน่วยงาน|ประกวดราคาจ้างทำแพลตฟอร์ม|100|ประกาศเชิญชวน",
    }

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare",
        lambda page, timeout_ms, reload_retries=1: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._wait_for_search_controls_ready",
        lambda page, timeout_ms: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.find_search_input", lambda page, btn: search_input
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.click_search_button",
        lambda page, btn=None, timeout_ms=None: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_ready",
        lambda page, settings: _fake_verified_result("แพลตฟอร์ม"),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_page_marker",
        lambda page: same_marker,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_rows",
        lambda page: [object(), object(), object()],
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.is_no_results_page",
        lambda page: False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.has_site_error_toast",
        lambda page: False,
        raising=False,
    )

    with pytest.raises(SearchPageStateError) as exc_info:
        search_keyword(
            page,
            "แพลตฟอร์ม",
            BrowserDiscoverySettings(search_page_recovery_retries=0),
        )
    assert (
        exc_info.value.reason
        == browser_discovery_module.SearchFailureReason.STALE_RESULTS
    )


def test_search_keyword_accepts_clean_retry_when_reloaded_page_starts_empty(
    monkeypatch,
) -> None:
    page = FakeSearchPage()
    search_input = FakeSearchInput()
    # Attempt 1: stale pre-existing rows -> triggers clean-page reload;
    # Attempt 2: clean page has 0 pre-submit rows -> post-submit rows accepted.
    rows_by_phase = iter([[object()], [object()], [], [object()]])
    marker_by_phase = iter(
        [
            {"active_page": "1", "row_count": 1, "row_sample": "same-first-page"},
            {"active_page": "1", "row_count": 1, "row_sample": "same-first-page"},
            {"active_page": "", "row_count": 0, "row_sample": ""},
            {"active_page": "1", "row_count": 1, "row_sample": "same-first-page"},
        ]
    )
    goto_calls: list[str] = []

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare",
        lambda page, timeout_ms, reload_retries=1: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._wait_for_search_controls_ready",
        lambda page, timeout_ms: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.find_search_input", lambda page, btn: search_input
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.click_search_button",
        lambda page, btn=None, timeout_ms=None: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_ready",
        lambda page, settings: _fake_verified_result("แพลตฟอร์ม"),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_rows",
        lambda page: next(rows_by_phase),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_page_marker",
        lambda page: next(marker_by_phase),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.is_no_results_page",
        lambda page: False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.has_site_error_toast",
        lambda page: False,
        raising=False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._goto_with_recovery",
        lambda page, url, settings: goto_calls.append(url),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    search_keyword(
        page,
        "แพลตฟอร์ม",
        BrowserDiscoverySettings(search_page_recovery_retries=1),
    )

    assert len(goto_calls) == 1
    assert search_input.values == ["", "แพลตฟอร์ม", "", "แพลตฟอร์ม"]


def test_search_keyword_retries_stale_results_from_clean_search_page(
    monkeypatch,
) -> None:
    page = FakeSearchPage()
    search_input = FakeSearchInput()
    rows_by_phase = iter([[object()], [object()], [], [object()]])
    marker_by_phase = iter(
        [
            {"active_page": "1", "row_count": 1, "row_sample": "same"},
            {"active_page": "1", "row_count": 1, "row_sample": "same"},
            {"active_page": "", "row_count": 0, "row_sample": ""},
            {"active_page": "1", "row_count": 1, "row_sample": "same"},
        ]
    )
    goto_calls: list[str] = []

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare",
        lambda page, timeout_ms, reload_retries=1: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._wait_for_search_controls_ready",
        lambda page, timeout_ms: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.find_search_input", lambda page, btn: search_input
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.click_search_button",
        lambda page, btn=None, timeout_ms=None: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_ready",
        lambda page, settings: _fake_verified_result("แพลตฟอร์ม"),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_rows",
        lambda page: next(rows_by_phase),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_page_marker",
        lambda page: next(marker_by_phase),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.is_no_results_page",
        lambda page: False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.has_site_error_toast",
        lambda page: False,
        raising=False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._goto_with_recovery",
        lambda page, url, settings: goto_calls.append(url),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    search_keyword(
        page,
        "แพลตฟอร์ม",
        BrowserDiscoverySettings(search_page_recovery_retries=1),
    )

    assert len(goto_calls) == 1
    assert search_input.values == ["", "แพลตฟอร์ม", "", "แพลตฟอร์ม"]


def test_search_keyword_retries_same_keyword_no_results_shell_from_clean_search_page(
    monkeypatch,
) -> None:
    page = FakeSearchPage()
    search_input = FakeSearchInput(value="แพลตฟอร์ม")
    same_marker = {"active_page": "1", "row_count": 1, "row_sample": "same-first-page"}
    goto_calls: list[str] = []
    no_results_states = iter([True, False, False])

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare",
        lambda page, timeout_ms, reload_retries=1: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._wait_for_search_controls_ready",
        lambda page, timeout_ms: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.find_search_input", lambda page, btn: search_input
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.click_search_button",
        lambda page, btn=None, timeout_ms=None: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_ready",
        lambda page, settings: _fake_verified_result(
            "แพลตฟอร์ม", state="no_results" if next(no_results_states, False) else "rows"
        ),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_rows",
        lambda page: [object()],
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_page_marker",
        lambda page: same_marker,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.is_no_results_page",
        lambda page: False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.has_site_error_toast",
        lambda page: False,
        raising=False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._goto_with_recovery",
        lambda page, url, settings: goto_calls.append(url),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    search_keyword(
        page,
        "แพลตฟอร์ม",
        BrowserDiscoverySettings(search_page_recovery_retries=1),
    )

    assert len(goto_calls) == 1
    assert search_input.values == ["", "แพลตฟอร์ม", "", "แพลตฟอร์ม"]


def test_goto_with_recovery_retries_err_aborted_once(monkeypatch) -> None:
    page = FakeGotoPage(
        [
            RuntimeError("Page.goto: net::ERR_ABORTED at https://example.test/main"),
            None,
        ]
    )
    settings = BrowserDiscoverySettings(
        nav_timeout_ms=60_000, search_page_recovery_retries=1
    )

    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    _goto_with_recovery(page, "https://example.test/main", settings)

    assert page.goto_calls == [
        ("https://example.test/main", "domcontentloaded", 60_000),
        ("https://example.test/main", "domcontentloaded", 60_000),
    ]


def test_goto_with_recovery_reraises_non_retryable_errors(monkeypatch) -> None:
    page = FakeGotoPage([RuntimeError("boom")])
    settings = BrowserDiscoverySettings(
        nav_timeout_ms=60_000, search_page_recovery_retries=1
    )

    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    with pytest.raises(RuntimeError, match="boom"):
        _goto_with_recovery(page, "https://example.test/main", settings)


def test_next_page_selector_includes_known_fallback_variants() -> None:
    assert "a:has-text('ถัดไป')" in NEXT_PAGE_SELECTOR
    assert "button[aria-label='next']" in NEXT_PAGE_SELECTOR
    assert "li.next:not(.disabled) a" in NEXT_PAGE_SELECTOR


def test_connect_playwright_to_chrome_uses_fresh_page_even_when_context_has_stale_tabs(
    monkeypatch,
) -> None:
    context = FakeConnectedContext()
    browser = FakeConnectedBrowser(context)
    pw = FakeConnectedPlaywright(browser)
    settings = BrowserDiscoverySettings(cdp_port=9333, nav_timeout_ms=45_000)

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_local_tcp_listen",
        lambda host, port, timeout_seconds: True,
    )

    connected_browser, page = connect_playwright_to_chrome(pw, settings)

    assert connected_browser is browser
    assert page.name == "fresh-page-1"
    assert context.default_timeout == 45_000
    assert context.new_page_calls == 1


def test_restore_results_page_replays_search_and_advances_pages(monkeypatch) -> None:
    page = FakeNextPage(pages_to_advance=2)
    settings = BrowserDiscoverySettings()
    markers_by_clicks = {
        2: {"active_page": "1", "row_count": 10, "row_sample": "a"},
        1: {"active_page": "2", "row_count": 10, "row_sample": "b"},
        0: {"active_page": "3", "row_count": 10, "row_sample": "c"},
    }
    search_calls: list[str] = []

    monkeypatch.setattr(
        "egp_worker.browser_discovery.search_keyword",
        lambda page, keyword, settings: search_calls.append(keyword),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_page_marker",
        lambda p: markers_by_clicks[p.remaining_clicks],
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_rows",
        lambda p: [object()],
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_page_change",
        lambda page, previous_marker, timeout_ms=None, **kwargs: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    restore_results_page(page, "ระบบวิเคราะห์", 3, settings)

    assert search_calls == ["ระบบวิเคราะห์"]
    assert page.remaining_clicks == 0


def test_restore_results_page_fails_if_physical_page_cannot_reach_resume_target(
    monkeypatch,
) -> None:
    page = FakeNextPage(pages_to_advance=1)
    settings = BrowserDiscoverySettings()

    monkeypatch.setattr(
        "egp_worker.browser_discovery.search_keyword",
        lambda page, keyword, settings: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_page_marker",
        lambda page: {"active_page": "1", "row_count": 10, "row_sample": "a"},
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_page_change",
        lambda page, previous_marker, timeout_ms=None: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    with pytest.raises(SearchPageStateError, match="restore page 4"):
        restore_results_page(page, "ระบบวิเคราะห์", 4, settings)


def test_restore_results_page_rejects_unchanged_active_page_marker(monkeypatch) -> None:
    page = FakeNextPage(pages_to_advance=3)
    settings = BrowserDiscoverySettings()

    monkeypatch.setattr(
        "egp_worker.browser_discovery.search_keyword",
        lambda page, keyword, settings: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_page_marker",
        lambda page: {"active_page": "1", "row_count": 10, "row_sample": "a"},
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_page_change",
        lambda page, previous_marker, timeout_ms=None: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    with pytest.raises(SearchPageStateError, match="restore page 4"):
        restore_results_page(page, "ระบบวิเคราะห์", 4, settings)


def test_get_results_page_marker_uses_procurement_results_table_only() -> None:
    unrelated_table = FakeTable(
        ["หัวข้อ", "ค่า"],
        [FakeRow([FakeCell("noise"), FakeCell("ignore me")])],
    )
    results_table = FakeTable(
        _results_headers(),
        [_results_row(index="1", organization="หน่วยงาน A", project_name="โครงการจริง")],
    )
    page = FakeResultsPage([unrelated_table, results_table], active_page="4")

    marker = get_results_page_marker(page)

    assert marker["active_page"] == "4"
    assert marker["row_count"] == 1
    assert "โครงการจริง" in marker["row_sample"]
    assert "ignore me" not in marker["row_sample"]


def test_is_no_results_page_ignores_unrelated_empty_table() -> None:
    unrelated_empty = FakeTable(["หัวข้อ"], [], body_text="ไม่พบข้อมูล ใน widget อื่น")
    results_table = FakeTable(
        _results_headers(),
        [_results_row(index="1", organization="หน่วยงาน A", project_name="โครงการจริง")],
    )
    page = FakeResultsPage([unrelated_empty, results_table])

    assert is_no_results_page(page) is False


def test_get_results_rows_filters_placeholder_no_results_row() -> None:
    page = FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [FakeRow([FakeCell("ไม่พบข้อมูล")])],
                body_text="ลำดับ\nหน่วยจัดซื้อ\nชื่อโครงการ\nวงเงินงบประมาณ (บาท)\nสถานะโครงการ\nดูข้อมูล\nไม่พบข้อมูล",
            )
        ]
    )

    assert get_results_rows(page) == []
    assert is_no_results_page(page) is True


def test_wait_for_results_ready_waits_past_transient_no_results_shell_until_rows_arrive(
    monkeypatch,
) -> None:
    empty_table = FakeTable(
        _results_headers(),
        [FakeRow([FakeCell("ไม่พบข้อมูล")])],
        body_text="ลำดับ\nหน่วยจัดซื้อ\nชื่อโครงการ\nวงเงินงบประมาณ (บาท)\nสถานะโครงการ\nดูข้อมูล\nไม่พบข้อมูล",
    )
    populated_table = FakeTable(
        _results_headers(),
        [
            _results_row(
                index="1",
                organization="กรมตัวอย่าง",
                project_name="โครงการมาถึงภายหลัง",
                budget="1,000,000.00",
                status="หนังสือเชิญชวน/ประกาศเชิญชวน",
            )
        ],
    )
    polls = {"count": 0}

    class _TransientEmptyPage:
        url = browser_discovery_module.SEARCH_URL

        def query_selector(self, selector: str):
            return None

        def query_selector_all(self, selector: str):
            if selector == "table":
                polls["count"] += 1
                return [empty_table] if polls["count"] <= 2 else [populated_table]
            return []

        def inner_text(self, selector: str = "body") -> str:
            return "" if polls["count"] <= 2 else "จำนวนโครงการที่พบ : 1"

        def evaluate(self, script: str, *args):
            return False

    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    verified = wait_for_results_ready(_TransientEmptyPage(), BrowserDiscoverySettings())

    assert verified.state == "rows"
    assert len(verified.snapshot.rows) == 1
    assert verified.snapshot.rows[0].project_name == "โครงการมาถึงภายหลัง"
    assert polls["count"] >= 3


def test_wait_for_search_results_stable_waits_for_late_rows(monkeypatch) -> None:
    page = FakePage()
    row_states = iter([[], [], [object()], [object()], [object()]])
    row_checks: list[list[object]] = []

    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_rows",
        lambda page: row_checks.append(next(row_states)) or row_checks[-1],
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    _wait_for_search_results_stable(page)

    assert [len(rows) for rows in row_checks] == [0, 0, 1, 1, 1]


def test_navigate_to_project_by_row_uses_results_table_only() -> None:
    wrong_click = FakeClickTarget()
    expected_click = FakeClickTarget(
        navigate_url="https://process5.gprocurement.go.th/egp-agpc01-web/announcement/procurement/good"
    )
    unrelated_table = FakeTable(
        ["หัวข้อ", "ค่า", "อื่น", "อื่น", "อื่น", "ดูข้อมูล"],
        [
            FakeRow(
                [
                    FakeCell("x"),
                    FakeCell("noise"),
                    FakeCell("not a procurement row"),
                    FakeCell("0"),
                    FakeCell("หนังสือเชิญชวน/ประกาศเชิญชวน"),
                    FakeCell("ดูข้อมูล", click_target=wrong_click),
                ]
            )
        ],
    )
    results_table = FakeTable(
        _results_headers(),
        [
            _results_row(index="1", organization="หน่วยงาน A", project_name="โครงการ A"),
            _results_row(
                index="2",
                organization="หน่วยงาน B",
                project_name="โครงการ B",
                click_target=expected_click,
            ),
        ],
    )
    page = FakeResultsPage([unrelated_table, results_table])

    assert navigate_to_project_by_row(page, 1) is True
    assert wrong_click.click_calls == 0
    assert expected_click.click_calls == 1


def test_navigate_to_project_by_row_prefers_anchor_target_over_cell_fallback(
    monkeypatch,
) -> None:
    anchor_click = FakeClickTarget(
        navigate_url="https://process5.gprocurement.go.th/egp-agpc01-web/announcement/procurement/abc"
    )
    cell_click = FakeClickTarget(
        navigate_url="https://process5.gprocurement.go.th/egp-agpc01-web/announcement/procurement/bad"
    )
    results_table = FakeTable(
        _results_headers(),
        [
            FakeRow(
                [
                    FakeCell("1"),
                    FakeCell("หน่วยงาน A"),
                    FakeCell("หน่วยจัดซื้อ A"),
                    FakeCell("โครงการ A"),
                    FakeCell("100.00"),
                    FakeCell("หนังสือเชิญชวน/ประกาศเชิญชวน"),
                    FakeCell(
                        "ดูข้อมูล",
                        click_target=cell_click,
                        selector_targets={"a[href]": anchor_click, "a": anchor_click},
                    ),
                ]
            )
        ],
    )
    page = FakeResultsPage([results_table])
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    assert navigate_to_project_by_row(page, 0) is True
    assert anchor_click.click_calls == 1
    assert cell_click.click_calls == 0
    assert page.url.endswith("/procurement/abc")


def test_collect_keyword_projects_skips_specific_method_projects(monkeypatch) -> None:
    page = FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [
                    _results_row(
                        index="1",
                        organization="หน่วยงาน A",
                        project_name="โครงการจัดซื้อด้วยวิธีเฉพาะเจาะจง",
                    ),
                    _results_row(
                        index="2",
                        organization="หน่วยงาน B",
                        project_name="โครงการระบบข้อมูลกลาง",
                    ),
                ],
            )
        ]
    )
    opened_rows: list[int] = []

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project",
        lambda *, page, row_index, keyword, search_name=None, include_documents, source_status_text: (
            opened_rows.append(row_index)
            or {
                "project_name": f"row-{row_index}",
                "project_number": f"EGP-{row_index}",
                "source_status_text": source_status_text,
            }
        ),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        lambda page, settings, keyword, target_page_num, row_marker=None: None,
    )

    results = _collect_keyword_projects(
        page=page,
        keyword="ระบบข้อมูล",
        settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
        seen_keys=set(),
        include_documents=False,
    )

    assert opened_rows == [1]
    assert [result["project_name"] for result in results] == ["row-1"]


def test_collect_keyword_projects_processes_all_eligible_rows_on_mixed_status_page(
    monkeypatch,
) -> None:
    page = FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [
                    _results_row(
                        index="1",
                        organization="หน่วยงาน A",
                        project_name="สถานะไม่ตรง",
                        status="จัดทำสัญญา/บริหารสัญญา",
                    ),
                    _results_row(
                        index="2",
                        organization="หน่วยงาน B",
                        project_name="โครงการ A",
                    ),
                    _results_row(
                        index="3",
                        organization="หน่วยงาน C",
                        project_name="โครงการ B",
                    ),
                ],
            )
        ]
    )
    opened_rows: list[int] = []

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project",
        lambda *, page, row_index, keyword, search_name=None, include_documents, source_status_text: (
            opened_rows.append(row_index)
            or {
                "project_name": f"row-{row_index}",
                "project_number": f"EGP-{row_index}",
                "source_status_text": source_status_text,
            }
        ),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        lambda page, settings, keyword, target_page_num, row_marker=None: None,
    )

    results = _collect_keyword_projects(
        page=page,
        keyword="ระบบข้อมูล",
        settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
        seen_keys=set(),
        include_documents=False,
    )

    assert opened_rows == [0, 1]
    assert [result["project_name"] for result in results] == ["row-0", "row-1"]


def test_collect_keyword_projects_reopens_reordered_row_by_marker(
    monkeypatch,
) -> None:
    results_table = FakeTable(
        _results_headers(),
        [
            _results_row(
                index="1",
                organization="หน่วยงาน A",
                project_name="โครงการ A",
            ),
            _results_row(
                index="2",
                organization="หน่วยงาน B",
                project_name="โครงการ B",
            ),
        ],
    )
    page = FakeResultsPage([results_table])
    opened_targets: list[str] = []
    restore_calls = 0

    def fake_open_and_extract_project(
        *,
        page,
        row_index,
        keyword,
        search_name=None,
        include_documents,
        source_status_text,
    ) -> dict[str, object]:
        eligible_names: list[str] = []
        for row in page._tables[0].query_selector_all("tbody tr"):
            cells = row.query_selector_all("td")
            if "หนังสือเชิญชวน/ประกาศเชิญชวน" not in cells[5].inner_text():
                continue
            eligible_names.append(cells[3].inner_text())
        project_name = eligible_names[row_index]
        opened_targets.append(project_name)
        return {
            "project_name": project_name,
            "project_number": f"EGP-{project_name}",
            "source_status_text": source_status_text,
        }

    def fake_return_to_results(
        page, settings, keyword, target_page_num, row_marker=None
    ) -> None:
        nonlocal restore_calls
        restore_calls += 1
        if restore_calls == 1:
            page._tables[0]._rows = [
                _results_row(
                    index="1",
                    organization="หน่วยงาน B",
                    project_name="โครงการ B",
                ),
                _results_row(
                    index="2",
                    organization="หน่วยงาน A",
                    project_name="โครงการ A",
                ),
            ]

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project",
        fake_open_and_extract_project,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        fake_return_to_results,
    )

    results = _collect_keyword_projects(
        page=page,
        keyword="ระบบข้อมูล",
        settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
        seen_keys=set(),
        include_documents=False,
    )

    assert opened_targets == ["โครงการ A", "โครงการ B"]
    assert [result["project_name"] for result in results] == ["โครงการ A", "โครงการ B"]


def test_collect_keyword_projects_raises_when_marker_missing_after_restore(
    monkeypatch,
) -> None:
    results_table = FakeTable(
        _results_headers(),
        [
            _results_row(
                index="1",
                organization="หน่วยงาน A",
                project_name="โครงการ A",
            ),
            _results_row(
                index="2",
                organization="หน่วยงาน B",
                project_name="โครงการ B",
            ),
        ],
    )
    page = FakeResultsPage([results_table])
    restore_calls = 0

    def fake_open_and_extract_project(
        *,
        page,
        row_index,
        keyword,
        search_name=None,
        include_documents,
        source_status_text,
    ) -> dict[str, object]:
        eligible_names: list[str] = []
        for row in page._tables[0].query_selector_all("tbody tr"):
            cells = row.query_selector_all("td")
            if "หนังสือเชิญชวน/ประกาศเชิญชวน" not in cells[5].inner_text():
                continue
            eligible_names.append(cells[3].inner_text())
        project_name = eligible_names[row_index]
        return {
            "project_name": project_name,
            "project_number": f"EGP-{project_name}",
            "source_status_text": source_status_text,
        }

    def fake_return_to_results(
        page, settings, keyword, target_page_num, row_marker=None
    ) -> None:
        nonlocal restore_calls
        restore_calls += 1
        if restore_calls == 1:
            page._tables[0]._rows = [
                _results_row(
                    index="1",
                    organization="หน่วยงาน A",
                    project_name="โครงการ A",
                )
            ]

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project",
        fake_open_and_extract_project,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        fake_return_to_results,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._results_page_available",
        lambda page, allow_no_results=False: False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.log_results_debug_snapshot",
        lambda page, keyword, reason, **kwargs: None,
    )

    with pytest.raises(ResultsPageRecoveryError, match="โครงการ B"):
        _collect_keyword_projects(
            page=page,
            keyword="ระบบข้อมูล",
            settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
            seen_keys=set(),
            include_documents=False,
        )


def test_collect_keyword_projects_continues_after_marker_missing_when_results_page_usable(
    monkeypatch,
) -> None:
    results_table = FakeTable(
        _results_headers(),
        [
            _results_row(index="1", organization="หน่วยงาน A", project_name="โครงการ A"),
            _results_row(index="2", organization="หน่วยงาน B", project_name="โครงการ B"),
            _results_row(index="3", organization="หน่วยงาน C", project_name="โครงการ C"),
        ],
    )
    page = FakeResultsPage([results_table])
    opened_targets: list[str] = []
    restore_calls = 0

    def fake_open_and_extract_project(
        *,
        page,
        row_index,
        keyword,
        search_name=None,
        include_documents,
        source_status_text,
    ) -> dict[str, object]:
        eligible_names: list[str] = []
        for row in page._tables[0].query_selector_all("tbody tr"):
            cells = row.query_selector_all("td")
            if "หนังสือเชิญชวน/ประกาศเชิญชวน" not in cells[5].inner_text():
                continue
            eligible_names.append(cells[3].inner_text())
        project_name = eligible_names[row_index]
        opened_targets.append(project_name)
        return {
            "project_name": project_name,
            "project_number": f"EGP-{project_name}",
            "source_status_text": source_status_text,
        }

    def fake_return_to_results(
        page, settings, keyword, target_page_num, row_marker=None
    ) -> None:
        nonlocal restore_calls
        restore_calls += 1
        if restore_calls == 1:
            page._tables[0]._rows = [
                _results_row(
                    index="1", organization="หน่วยงาน A", project_name="โครงการ A"
                ),
                _results_row(
                    index="3", organization="หน่วยงาน C", project_name="โครงการ C"
                ),
            ]

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project",
        fake_open_and_extract_project,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        fake_return_to_results,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.log_results_debug_snapshot",
        lambda page, keyword, reason, **kwargs: None,
    )

    results = _collect_keyword_projects(
        page=page,
        keyword="ระบบข้อมูล",
        settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
        seen_keys=set(),
        include_documents=False,
    )

    assert opened_targets == ["โครงการ A", "โครงการ C"]
    assert [result["project_name"] for result in results] == ["โครงการ A", "โครงการ C"]


def test_collect_keyword_projects_continues_after_project_level_restore_error_when_page_usable(
    monkeypatch,
) -> None:
    results_table = FakeTable(
        _results_headers(),
        [
            _results_row(index="1", organization="หน่วยงาน A", project_name="โครงการ A"),
            _results_row(index="2", organization="หน่วยงาน B", project_name="โครงการ B"),
        ],
    )
    page = FakeResultsPage([results_table])
    opened_targets: list[str] = []
    restore_calls = 0

    def fake_open_and_extract_project(
        *,
        page,
        row_index,
        keyword,
        search_name=None,
        include_documents,
        source_status_text,
    ) -> dict[str, object]:
        eligible_names: list[str] = []
        for row in page._tables[0].query_selector_all("tbody tr"):
            cells = row.query_selector_all("td")
            if "หนังสือเชิญชวน/ประกาศเชิญชวน" not in cells[5].inner_text():
                continue
            eligible_names.append(cells[3].inner_text())
        project_name = eligible_names[row_index]
        opened_targets.append(project_name)
        return {
            "project_name": project_name,
            "project_number": f"EGP-{project_name}",
            "source_status_text": source_status_text,
        }

    def fake_return_to_results(
        page, settings, keyword, target_page_num, row_marker=None
    ) -> None:
        nonlocal restore_calls
        restore_calls += 1
        if restore_calls == 1:
            raise ResultsPageRecoveryError(
                keyword=keyword,
                target_page_num=target_page_num,
                row_marker=row_marker,
                reason="results row marker missing on current page",
            )

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project",
        fake_open_and_extract_project,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        fake_return_to_results,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.log_results_debug_snapshot",
        lambda page, keyword, reason, **kwargs: None,
    )

    results = _collect_keyword_projects(
        page=page,
        keyword="ระบบข้อมูล",
        settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
        seen_keys=set(),
        include_documents=False,
    )

    assert opened_targets == ["โครงการ A", "โครงการ B"]
    assert [result["project_name"] for result in results] == ["โครงการ A", "โครงการ B"]


def test_collect_keyword_projects_continues_after_row_level_site_state_error_when_results_page_usable(
    monkeypatch,
) -> None:
    results_table = FakeTable(
        _results_headers(),
        [
            _results_row(index="1", organization="หน่วยงาน A", project_name="โครงการ A"),
            _results_row(index="2", organization="หน่วยงาน B", project_name="โครงการ B"),
        ],
    )
    page = FakeResultsPage([results_table])
    opened_targets: list[str] = []
    restore_markers: list[str] = []

    def fake_open_and_extract_project(
        *,
        page,
        row_index,
        keyword,
        search_name=None,
        include_documents,
        source_status_text,
    ) -> dict[str, object]:
        eligible_names: list[str] = []
        for row in page._tables[0].query_selector_all("tbody tr"):
            cells = row.query_selector_all("td")
            if "หนังสือเชิญชวน/ประกาศเชิญชวน" not in cells[5].inner_text():
                continue
            eligible_names.append(cells[3].inner_text())
        project_name = eligible_names[row_index]
        opened_targets.append(project_name)
        if project_name == "โครงการ A":
            raise SearchPageStateError("e-GP site error after search results load")
        return {
            "project_name": project_name,
            "project_number": f"EGP-{project_name}",
            "source_status_text": source_status_text,
        }

    def fake_return_to_results(
        page, settings, keyword, target_page_num, row_marker=None
    ) -> None:
        restore_markers.append(str((row_marker or {}).get("project_name") or ""))

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project",
        fake_open_and_extract_project,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        fake_return_to_results,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._results_page_available",
        lambda page, allow_no_results=False: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.log_results_debug_snapshot",
        lambda page, keyword, reason, **kwargs: None,
    )

    results = _collect_keyword_projects(
        page=page,
        keyword="ระบบข้อมูล",
        settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
        seen_keys=set(),
        include_documents=False,
    )

    assert opened_targets == ["โครงการ A", "โครงการ B"]
    assert restore_markers == ["โครงการ A", "โครงการ B"]
    assert [result["project_name"] for result in results] == ["โครงการ B"]


def test_collect_keyword_projects_skips_timed_out_project_and_restores_results(
    monkeypatch,
) -> None:
    results_table = FakeTable(
        _results_headers(),
        [
            _results_row(index="1", organization="หน่วยงาน A", project_name="โครงการ A"),
            _results_row(index="2", organization="หน่วยงาน B", project_name="โครงการ B"),
        ],
    )
    page = FakeResultsPage([results_table])
    opened_targets: list[str] = []
    restore_markers: list[str] = []

    def fake_open_and_extract_project(
        *,
        page,
        row_index,
        keyword,
        search_name=None,
        include_documents,
        source_status_text,
    ) -> dict[str, object]:
        eligible_names: list[str] = []
        for row in page._tables[0].query_selector_all("tbody tr"):
            cells = row.query_selector_all("td")
            if "หนังสือเชิญชวน/ประกาศเชิญชวน" not in cells[5].inner_text():
                continue
            eligible_names.append(cells[3].inner_text())
        project_name = eligible_names[row_index]
        opened_targets.append(project_name)
        if project_name == "โครงการ A":
            raise TimeoutError("project detail extraction timed out after 1.0s")
        return {
            "project_name": project_name,
            "project_number": f"EGP-{project_name}",
            "source_status_text": source_status_text,
        }

    def fake_return_to_results(
        page, settings, keyword, target_page_num, row_marker=None
    ) -> None:
        restore_markers.append(str((row_marker or {}).get("project_name") or ""))

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project",
        fake_open_and_extract_project,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        fake_return_to_results,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.log_results_debug_snapshot",
        lambda page, keyword, reason, **kwargs: None,
    )

    results = _collect_keyword_projects(
        page=page,
        keyword="ระบบข้อมูล",
        settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
        seen_keys=set(),
        include_documents=True,
    )

    assert opened_targets == ["โครงการ A", "โครงการ B"]
    assert restore_markers == ["โครงการ A", "โครงการ B"]
    assert [result["project_name"] for result in results] == ["โครงการ B"]


def test_collect_keyword_projects_keeps_metadata_when_document_collection_times_out(
    monkeypatch,
) -> None:
    results_table = FakeTable(
        _results_headers(),
        [
            _results_row(index="1", organization="หน่วยงาน A", project_name="โครงการ A"),
        ],
    )
    page = FakeResultsPage([results_table])
    include_document_flags: list[bool] = []
    restore_markers: list[str] = []

    def fake_open_and_extract_project(
        *,
        page,
        row_index,
        keyword,
        search_name=None,
        include_documents,
        source_status_text,
    ) -> dict[str, object]:
        include_document_flags.append(include_documents)
        return {
            "keyword": keyword,
            "project_name": "โครงการ A",
            "organization_name": "หน่วยงาน A",
            "project_number": "EGP-A",
            "proposal_submission_date": "2026-04-10",
            "budget_amount": "1000.00",
            "procurement_type": "consulting",
            "project_state": ProjectState.OPEN_CONSULTING.value,
            "artifact_bucket": ArtifactBucket.NO_ARTIFACT_EVIDENCE.value,
            "downloaded_documents": [],
            "source_status_text": source_status_text,
            "raw_snapshot": {
                "project_name": "โครงการ A",
                "organization_name": "หน่วยงาน A",
                "project_number": "EGP-A",
                "downloaded_documents": [],
                "source_status_text": source_status_text,
                "project_state": ProjectState.OPEN_CONSULTING.value,
                "artifact_bucket": ArtifactBucket.NO_ARTIFACT_EVIDENCE.value,
            },
        }

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project",
        fake_open_and_extract_project,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.collect_downloaded_documents",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            TimeoutError("document collection timed out after 5.0s")
        ),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        lambda page, settings, keyword, target_page_num, row_marker=None: (
            restore_markers.append(str((row_marker or {}).get("project_name") or ""))
        ),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.log_results_debug_snapshot",
        lambda page, keyword, reason, **kwargs: None,
    )

    results = _collect_keyword_projects(
        page=page,
        keyword="ที่ปรึกษา",
        settings=BrowserDiscoverySettings(
            max_pages_per_keyword=1, project_detail_timeout_s=5
        ),
        seen_keys=set(),
        include_documents=True,
    )

    assert include_document_flags == [False]
    assert restore_markers == ["โครงการ A"]
    assert len(results) == 1
    assert results[0]["project_name"] == "โครงการ A"
    assert results[0]["document_collection_status"] == "timeout"
    assert results[0]["document_collection_reason"] == "document_collection_timeout"
    assert results[0]["downloaded_documents"] == []
    assert results[0]["raw_snapshot"]["document_collection_status"] == "timeout"


def test_collect_documents_for_payload_does_not_use_signal_timeout_wrapper(
    monkeypatch,
) -> None:
    page = SimpleNamespace(inner_text=lambda selector: "รายละเอียดโครงการ")
    payload = {
        "keyword": "แพลตฟอร์ม",
        "project_name": "โครงการ A",
        "organization_name": "หน่วยงาน A",
        "project_number": "EGP-A",
        "project_state": ProjectState.OPEN_INVITATION.value,
        "artifact_bucket": ArtifactBucket.NO_ARTIFACT_EVIDENCE.value,
        "downloaded_documents": [],
        "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
        "raw_snapshot": {
            "project_name": "โครงการ A",
            "organization_name": "หน่วยงาน A",
            "project_number": "EGP-A",
            "project_state": ProjectState.OPEN_INVITATION.value,
            "artifact_bucket": ArtifactBucket.NO_ARTIFACT_EVIDENCE.value,
            "downloaded_documents": [],
        },
    }

    from tests.support.artifact_fixtures import valid_pdf

    invite_pdf = valid_pdf("invite")
    monkeypatch.setattr(
        "egp_worker.browser_discovery._run_project_extraction_with_timeout",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("document collection must not use SIGALRM wrapper")
        ),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.collect_downloaded_documents",
        lambda page, source_status_text, source_page_text, project_state: [
            {
                "file_name": "invite.pdf",
                "file_bytes": invite_pdf,
                "source_label": "ประกาศเชิญชวน",
            }
        ],
    )

    updated = _collect_documents_for_payload(
        page,
        payload=payload,
        keyword="แพลตฟอร์ม",
        timeout_s=5,
    )

    assert updated["document_collection_status"] == "succeeded"
    assert updated["downloaded_documents"] == [
        {
            "file_name": "invite.pdf",
            "file_bytes": invite_pdf,
            "source_label": "ประกาศเชิญชวน",
        }
    ]


def test_collect_documents_for_payload_marks_zero_documents_as_no_documents(
    monkeypatch,
) -> None:
    page = SimpleNamespace(inner_text=lambda selector: "รายละเอียดโครงการ")
    payload = {
        "keyword": "แพลตฟอร์ม",
        "project_name": "โครงการ A",
        "organization_name": "หน่วยงาน A",
        "project_number": "EGP-A",
        "project_state": ProjectState.OPEN_INVITATION.value,
        "artifact_bucket": ArtifactBucket.NO_ARTIFACT_EVIDENCE.value,
        "downloaded_documents": [],
        "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
        "raw_snapshot": {
            "project_name": "โครงการ A",
            "organization_name": "หน่วยงาน A",
            "project_number": "EGP-A",
            "project_state": ProjectState.OPEN_INVITATION.value,
            "artifact_bucket": ArtifactBucket.NO_ARTIFACT_EVIDENCE.value,
            "downloaded_documents": [],
        },
    }

    monkeypatch.setattr(
        "egp_worker.browser_discovery.collect_downloaded_documents",
        lambda page, source_status_text, source_page_text, project_state: [],
    )

    updated = _collect_documents_for_payload(
        page,
        payload=payload,
        keyword="แพลตฟอร์ม",
        timeout_s=5,
    )

    assert updated["document_collection_status"] == "no_documents"
    assert updated["document_collection_reason"] == "document_collection_empty"
    assert updated["downloaded_documents"] == []
    assert updated["raw_snapshot"]["document_collection_status"] == "no_documents"
    assert (
        updated["raw_snapshot"]["document_collection_reason"]
        == "document_collection_empty"
    )


def test_collect_keyword_projects_reaches_next_page_after_row_level_site_state_error(
    monkeypatch,
) -> None:
    page = FakeNextPage(pages_to_advance=1)
    opened_targets: list[str] = []
    rows_by_page = {
        "1": [
            _results_row(index="1", organization="หน่วยงาน A", project_name="โครงการ A"),
        ],
        "2": [
            _results_row(index="1", organization="หน่วยงาน B", project_name="โครงการ B"),
        ],
    }
    page._active_page = "1"

    def fake_get_results_rows(page):
        active_page = getattr(page, "_active_page", "1")
        return list(rows_by_page[active_page])

    def fake_get_results_page_marker(page):
        active_page = getattr(page, "_active_page", "1")
        rows = rows_by_page[active_page]
        return {
            "active_page": active_page,
            "row_count": len(rows),
            "row_sample": rows[0].inner_text() if rows else "",
        }

    def fake_open_and_extract_project(
        *,
        page,
        row_index,
        keyword,
        search_name=None,
        include_documents,
        source_status_text,
    ) -> dict[str, object]:
        active_page = getattr(page, "_active_page", "1")
        row = rows_by_page[active_page][row_index]
        project_name = row.query_selector_all("td")[3].inner_text()
        opened_targets.append(f"{active_page}:{project_name}")
        if active_page == "1":
            raise SearchPageStateError("e-GP site error after search results load")
        return {
            "project_name": project_name,
            "project_number": f"EGP-{project_name}",
            "source_status_text": source_status_text,
        }

    def fake_return_to_results(
        page, settings, keyword, target_page_num, row_marker=None
    ) -> None:
        page._active_page = str(target_page_num)

    def fake_wait_for_results_page_change(page, previous_marker, timeout_ms):
        page._active_page = "2"
        return True

    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_rows",
        fake_get_results_rows,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_page_marker",
        fake_get_results_page_marker,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project",
        fake_open_and_extract_project,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        fake_return_to_results,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._results_page_available",
        lambda page, allow_no_results=False: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.log_results_debug_snapshot",
        lambda page, keyword, reason, **kwargs: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_page_change",
        fake_wait_for_results_page_change,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.has_site_error_toast",
        lambda page: False,
        raising=False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    results = _collect_keyword_projects(
        page=page,
        keyword="ระบบข้อมูล",
        settings=BrowserDiscoverySettings(max_pages_per_keyword=2),
        seen_keys=set(),
        include_documents=False,
    )

    assert opened_targets == ["1:โครงการ A", "2:โครงการ B"]
    assert [result["project_name"] for result in results] == ["โครงการ B"]


def test_collect_keyword_projects_emits_project_callback_before_restore_failure(
    monkeypatch,
) -> None:
    page = FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [
                    _results_row(
                        index="1",
                        organization="หน่วยงาน A",
                        project_name="โครงการ A",
                    )
                ],
            )
        ]
    )
    emitted: list[dict[str, object]] = []

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project",
        lambda **kwargs: {
            "keyword": "แพลตฟอร์ม",
            "project_name": "โครงการ A",
            "organization_name": "หน่วยงาน A",
            "project_number": "EGP-A",
            "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
        },
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            ResultsPageRecoveryError(
                keyword="แพลตฟอร์ม",
                target_page_num=1,
                row_marker={"project_name": "โครงการ A"},
                reason="restore failed",
            )
        ),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._results_page_available",
        lambda page, allow_no_results=True: False,
    )

    with pytest.raises(ResultsPageRecoveryError):
        _collect_keyword_projects(
            page=page,
            keyword="แพลตฟอร์ม",
            settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
            seen_keys=set(),
            include_documents=False,
            project_callback=emitted.append,
        )

    assert [project["project_number"] for project in emitted] == ["EGP-A"]


def test_collect_keyword_projects_restarts_browser_when_restore_hits_site_error(
    monkeypatch,
) -> None:
    page = FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [
                    _results_row(
                        index="1",
                        organization="หน่วยงาน A",
                        project_name="โครงการ A",
                    )
                ],
            )
        ]
    )

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project", lambda **kwargs: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            SearchPageStateError("e-GP site error after search results load")
        ),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.log_results_debug_snapshot",
        lambda page, keyword, reason, **kwargs: None,
    )

    seen_keys: set[str] = set()

    with pytest.raises(BrowserClosedDuringKeyword) as exc_info:
        _collect_keyword_projects(
            page=page,
            keyword="แพลตฟอร์ม",
            settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
            seen_keys=seen_keys,
            include_documents=False,
        )

    assert exc_info.value.page_num == 1
    assert "e-GP site error" in str(exc_info.value)
    assert "โครงการ a" in seen_keys


def test_collect_keyword_projects_marks_timed_out_row_seen_when_restore_needs_browser_restart(
    monkeypatch,
) -> None:
    page = FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [
                    _results_row(
                        index="1",
                        organization="หน่วยงาน A",
                        project_name="โครงการ A",
                    )
                ],
            )
        ]
    )

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project",
        lambda **kwargs: (_ for _ in ()).throw(
            TimeoutError("project detail extraction timed out after 1.0s")
        ),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            BrowserClosedDuringKeyword(
                page_num=1,
                message="Page.goto: net::ERR_CONNECTION_TIMED_OUT at https://process5.gprocurement.go.th/egp-agpc01-web/announcement",
            )
        ),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.log_results_debug_snapshot",
        lambda page, keyword, reason, **kwargs: None,
    )

    seen_keys: set[str] = set()

    with pytest.raises(BrowserClosedDuringKeyword) as exc_info:
        _collect_keyword_projects(
            page=page,
            keyword="แพลตฟอร์ม",
            settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
            seen_keys=seen_keys,
            include_documents=True,
        )

    assert exc_info.value.page_num == 1
    assert "ERR_CONNECTION_TIMED_OUT" in str(exc_info.value)
    assert "โครงการ a" in seen_keys


def test_project_extraction_timeout_interrupts_blocking_action(monkeypatch) -> None:
    monkeypatch.setattr(
        "egp_worker.browser_discovery._can_use_signal_timeout", lambda: True
    )

    with pytest.raises(TimeoutError, match="project detail extraction timed out"):
        _run_project_extraction_with_timeout(
            lambda: time.sleep(1),
            timeout_s=0.01,
            keyword="แพลตฟอร์ม",
            row_marker={"project_name": "โครงการค้าง"},
        )


def test_resolve_results_row_index_uses_project_number_when_available() -> None:
    page = FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [
                    _results_row(
                        index="1",
                        organization="หน่วยงาน A",
                        project_name=(
                            "ซื้อเครดิตสำหรับแพลตฟอร์ม UP AI Connect ฉบับปรับปรุง "
                            "(เลขที่โครงการ : 69039449432)"
                        ),
                    ),
                    _results_row(
                        index="2",
                        organization="หน่วยงาน B",
                        project_name="โครงการอื่น (เลขที่โครงการ : 69039999999)",
                    ),
                ],
            )
        ]
    )

    resolved = _resolve_results_row_index(
        page,
        {
            "row_marker": {
                "organization_name": "หน่วยงาน A",
                "project_name": "ซื้อเครดิตสำหรับแพลตฟอร์ม UP AI Connect",
                "project_number": "69039449432",
                "budget_text": "450,000.00",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "visible_signature": "stale-signature",
            }
        },
    )

    assert resolved == 0


def test_resolve_results_row_index_uses_single_best_candidate_after_restore() -> None:
    page = FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [
                    _results_row(
                        index="1",
                        organization="สำนักงานกรมตัวอย่าง",
                        project_name="โครงการ A",
                        budget="100.00",
                    ),
                    _results_row(
                        index="2",
                        organization="หน่วยงานอื่น",
                        project_name="โครงการอื่น",
                        budget="100.00",
                    ),
                ],
            )
        ]
    )

    resolved = _resolve_results_row_index(
        page,
        {
            "row_marker": {
                "organization_name": "กรมตัวอย่าง",
                "project_name": "โครงการ A",
                "budget_text": "100.00",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "visible_signature": "stale-signature",
            }
        },
    )

    assert resolved == 0


def test_resolve_results_row_index_rejects_ambiguous_candidates() -> None:
    page = FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [
                    _results_row(
                        index="1",
                        organization="สำนักงานกรมตัวอย่าง",
                        project_name="โครงการ A",
                        budget="100.00",
                    ),
                    _results_row(
                        index="2",
                        organization="หน่วยงานร่วม",
                        project_name="โครงการ A",
                        budget="100.00",
                    ),
                ],
            )
        ]
    )

    resolved = _resolve_results_row_index(
        page,
        {
            "row_marker": {
                "organization_name": "กรมตัวอย่าง",
                "project_name": "โครงการ A",
                "budget_text": "100.00",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "visible_signature": "stale-signature",
            }
        },
    )

    assert resolved is None


def test_resolve_results_row_index_rejects_project_name_only_match() -> None:
    page = FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [
                    _results_row(
                        index="1",
                        organization="หน่วยงานใหม่",
                        project_name="โครงการ A",
                        budget="999.00",
                    ),
                    _results_row(
                        index="2",
                        organization="หน่วยงานอื่น",
                        project_name="โครงการอื่น",
                        budget="100.00",
                    ),
                ],
            )
        ]
    )

    resolved = _resolve_results_row_index(
        page,
        {
            "row_marker": {
                "organization_name": "กรมตัวอย่าง",
                "project_name": "โครงการ A",
                "budget_text": "100.00",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "visible_signature": "stale-signature",
            }
        },
    )

    assert resolved is None


def test_build_results_debug_snapshot_includes_expected_marker_and_candidate_rows() -> (
    None
):
    page = FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [
                    _results_row(
                        index="1", organization="หน่วยงาน A", project_name="โครงการ A"
                    ),
                    _results_row(
                        index="2", organization="หน่วยงาน B", project_name="โครงการ B"
                    ),
                    _results_row(
                        index="3", organization="หน่วยงาน C", project_name="โครงการ C"
                    ),
                ],
            )
        ],
        active_page="3",
    )

    snapshot = build_results_debug_snapshot(
        page,
        expected_marker={
            "project_name": "โครงการ B",
            "organization_name": "หน่วยงาน B",
            "row_marker": {
                "project_name": "โครงการ B",
                "organization_name": "หน่วยงาน B",
                "budget_text": "100.00",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "visible_signature": "stale-signature",
            },
        },
    )

    assert snapshot["expected_marker"]["project_name"] == "โครงการ B"
    assert snapshot["expected_marker"]["organization_name"] == "หน่วยงาน B"
    assert snapshot["candidate_rows"][0]["project_name"] == "โครงการ B"
    assert (
        snapshot["candidate_rows"][0]["score"] >= snapshot["candidate_rows"][1]["score"]
    )


def test_log_results_debug_snapshot_prints_expected_marker_and_candidate_rows(
    capsys,
) -> None:
    page = FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [
                    _results_row(
                        index="1", organization="หน่วยงาน A", project_name="โครงการ A"
                    ),
                    _results_row(
                        index="2", organization="หน่วยงาน B", project_name="โครงการ B"
                    ),
                ],
            )
        ]
    )

    log_results_debug_snapshot(
        page,
        "ระบบข้อมูล",
        "project_restore_skipped:โครงการ B",
        expected_marker={
            "project_name": "โครงการ B",
            "organization_name": "หน่วยงาน B",
            "row_marker": {
                "project_name": "โครงการ B",
                "organization_name": "หน่วยงาน B",
                "budget_text": "100.00",
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                "visible_signature": "stale-signature",
            },
        },
    )

    captured = capsys.readouterr().out

    assert "DEBUG expected_marker:" in captured
    assert "project_name=โครงการ B" in captured
    assert "DEBUG candidate1:" in captured
    assert "score=" in captured


def test_close_check_matching_uses_results_table_only() -> None:
    unrelated_table = FakeTable(
        ["หัวข้อ", "ค่า", "อื่น", "อื่น", "อื่น"],
        [
            FakeRow(
                [
                    FakeCell("x"),
                    FakeCell("noise"),
                    FakeCell("project name collision"),
                    FakeCell("0"),
                    FakeCell("สถานะอื่น"),
                ]
            )
        ],
    )
    results_table = FakeTable(
        _results_headers(),
        [
            _results_row(
                index="1",
                organization="หน่วยงาน A",
                project_name="โครงการที่ตรงกัน",
                status="หนังสือเชิญชวน/ประกาศเชิญชวน",
            )
        ],
    )
    page = FakeResultsPage([unrelated_table, results_table])

    match = _find_matching_observation_on_page(
        page,
        project={
            "project_id": "project-1",
            "project_name": "โครงการที่ตรงกัน",
            "project_number": "",
        },
    )

    assert match is not None
    assert match["project_id"] == "project-1"
    assert match["search_name"] == "โครงการที่ตรงกัน"


def test_close_check_document_revisit_collects_documents_after_prelim_status(
    monkeypatch,
) -> None:
    class FakeDocumentRevisitPage:
        def __init__(self) -> None:
            self.goto_calls: list[tuple[str, str | None, int | None]] = []

        def goto(
            self, url: str, wait_until: str | None = None, timeout: int | None = None
        ):
            self.goto_calls.append((url, wait_until, timeout))

        def query_selector_all(self, selector: str):
            if selector == "table":
                return [FakeTable(_results_headers(), [])]
            return []

    page = FakeDocumentRevisitPage()
    captured: dict[str, object] = {}
    opened_cells: list[object] = []

    monkeypatch.setattr(
        "egp_worker.browser_close_check._open_project_from_results_cell",
        lambda page, cell: opened_cells.append(cell) or True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_close_check._build_source_page_text",
        lambda page: "รายละเอียดโครงการ",
    )
    monkeypatch.setattr(
        "egp_worker.browser_close_check.collect_downloaded_documents",
        lambda page, source_status_text, source_page_text, project_state: (
            captured.update(
                {
                    "source_status_text": source_status_text,
                    "source_page_text": source_page_text,
                    "project_state": project_state,
                }
            )
            or [
                {
                    "file_name": "mid-price.pdf",
                    "file_bytes": b"mid-price",
                    "source_label": "ประกาศราคากลาง",
                }
            ]
        ),
    )
    monkeypatch.setattr(
        "egp_worker.browser_close_check.wait_for_cloudflare_or_operator",
        lambda *args, **kwargs: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_close_check._logged_sleep", lambda *args, **kwargs: None
    )

    updated = _collect_documents_for_observation(
        page,
        project={
            "project_id": "project-1",
            "project_state": ProjectState.PRELIM_PRICING_SEEN.value,
        },
        observation={
            "project_id": "project-1",
            "source_status_text": "สรุปข้อมูลการเสนอราคาเบื้องต้น",
        },
        cells=["c0", "c1", "c2", "c3", "c4", "status5", "view6"],
        settings=BrowserDiscoverySettings(),
    )

    # Regression (QCHECK HIGH): must open the ดูข้อมูล (view) column [index 6],
    # NOT สถานะโครงการ [index 5], in the real 7-column layout.
    assert opened_cells == ["view6"]
    assert updated["downloaded_documents"][0]["source_label"] == "ประกาศราคากลาง"
    assert captured == {
        "source_status_text": "สรุปข้อมูลการเสนอราคาเบื้องต้น",
        "source_page_text": "รายละเอียดโครงการ",
        "project_state": ProjectState.PRELIM_PRICING_SEEN.value,
    }
    assert page.goto_calls


def test_open_and_extract_project_promotes_state_from_downloaded_artifacts(
    monkeypatch,
) -> None:
    page = object()

    monkeypatch.setattr(
        "egp_worker.browser_discovery.navigate_to_project_by_row",
        lambda page, row_index: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.check_has_preliminary_pricing", lambda page: False
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.extract_project_info",
        lambda page: {
            "project_name": "โครงการระบบข้อมูลกลาง",
            "organization": "กรมตัวอย่าง",
            "project_number": "69010000001",
            "proposal_submission_date": "10/04/2569",
            "budget": "1,000,000.00",
        },
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.collect_downloaded_documents",
        lambda page, source_status_text, source_page_text, project_state: [
            {"file_name": "price.zip", "source_label": "ประกาศราคากลาง"},
            {"file_name": "tor.zip", "source_label": "เอกสารประกวดราคา"},
        ],
    )

    payload = open_and_extract_project(
        page=page,
        row_index=0,
        keyword="ระบบสารสนเทศ",
        include_documents=True,
        source_status_text="หนังสือเชิญชวน/ประกาศเชิญชวน",
    )

    assert payload is not None
    assert payload["artifact_bucket"] == ArtifactBucket.FINAL_TOR_DOWNLOADED.value
    # C1-C: browser discovery never promotes TOR_DOWNLOADED from labels alone.
    assert payload["project_state"] == ProjectState.OPEN_INVITATION.value


def test_open_and_extract_project_preserves_exact_row_status_text(monkeypatch) -> None:
    page = object()

    monkeypatch.setattr(
        "egp_worker.browser_discovery.navigate_to_project_by_row",
        lambda page, row_index: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.check_has_preliminary_pricing", lambda page: False
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.extract_project_info",
        lambda page: {
            "project_name": "โครงการระบบข้อมูลกลาง",
            "organization": "กรมตัวอย่าง",
            "project_number": "69010000001",
            "proposal_submission_date": "10/04/2569",
            "budget": "1,000,000.00",
        },
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.collect_downloaded_documents",
        lambda page, source_status_text, source_page_text, project_state: [],
    )

    payload = open_and_extract_project(
        page=page,
        row_index=0,
        keyword="ระบบสารสนเทศ",
        include_documents=True,
        source_status_text="หนังสือเชิญชวน /\n ประกาศเชิญชวน",
    )

    assert payload is not None
    assert payload["source_status_text"] == "หนังสือเชิญชวน /\n ประกาศเชิญชวน"


def test_open_and_extract_project_marks_zero_documents_as_no_documents(
    monkeypatch,
) -> None:
    page = object()

    monkeypatch.setattr(
        "egp_worker.browser_discovery.navigate_to_project_by_row",
        lambda page, row_index: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.check_has_preliminary_pricing", lambda page: False
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.extract_project_info",
        lambda page: {
            "project_name": "โครงการระบบข้อมูลกลาง",
            "organization": "กรมตัวอย่าง",
            "project_number": "69010000001",
            "proposal_submission_date": "10/04/2569",
            "budget": "1,000,000.00",
        },
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.collect_downloaded_documents",
        lambda page, source_status_text, source_page_text, project_state: [],
    )

    payload = open_and_extract_project(
        page=page,
        row_index=0,
        keyword="ระบบสารสนเทศ",
        include_documents=True,
        source_status_text="หนังสือเชิญชวน/ประกาศเชิญชวน",
    )

    assert payload is not None
    assert payload["document_collection_status"] == "no_documents"
    assert payload["document_collection_reason"] == "document_collection_empty"
    assert payload["raw_snapshot"]["document_collection_status"] == "no_documents"
    assert (
        payload["raw_snapshot"]["document_collection_reason"]
        == "document_collection_empty"
    )


def test_open_and_extract_project_preserves_row_search_name_when_detail_title_differs(
    monkeypatch,
) -> None:
    page = object()

    monkeypatch.setattr(
        "egp_worker.browser_discovery.navigate_to_project_by_row",
        lambda page, row_index: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.check_has_preliminary_pricing", lambda page: False
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.extract_project_info",
        lambda page: {
            "project_name": "รายละเอียดแพลตฟอร์มข้อมูลสุขภาพ",
            "organization": "กรมตัวอย่าง",
            "project_number": "69010000009",
            "proposal_submission_date": "10/04/2569",
            "budget": "1,000,000.00",
        },
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.collect_downloaded_documents",
        lambda page, source_status_text, source_page_text, project_state: [],
    )

    payload = open_and_extract_project(
        page=page,
        row_index=0,
        keyword="แพลตฟอร์ม",
        search_name="แพลตฟอร์มข้อมูลสุขภาพ",
        include_documents=True,
        source_status_text="หนังสือเชิญชวน/ประกาศเชิญชวน",
    )

    assert payload is not None
    assert payload["project_name"] == "รายละเอียดแพลตฟอร์มข้อมูลสุขภาพ"
    assert payload["detail_name"] == "รายละเอียดแพลตฟอร์มข้อมูลสุขภาพ"
    assert payload["search_name"] == "แพลตฟอร์มข้อมูลสุขภาพ"


def test_open_and_extract_project_skips_preliminary_pricing_from_source_status(
    monkeypatch,
) -> None:
    page = object()
    extract_calls: list[object] = []

    monkeypatch.setattr(
        "egp_worker.browser_discovery.navigate_to_project_by_row",
        lambda page, row_index: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.extract_project_info",
        lambda page: (
            extract_calls.append(page)
            or {
                "project_name": "ควรไม่ถูกอ่าน",
                "organization": "กรมตัวอย่าง",
                "project_number": "69010000010",
                "proposal_submission_date": "10/04/2569",
                "budget": "1,000,000.00",
            }
        ),
    )

    payload = open_and_extract_project(
        page=page,
        row_index=0,
        keyword="แพลตฟอร์ม",
        include_documents=True,
        source_status_text="สรุปข้อมูลการเสนอราคาเบื้องต้น",
    )

    assert payload is None
    assert extract_calls == []


def test_open_and_extract_project_ignores_detail_page_preliminary_pricing_text_when_row_status_matches_target(
    monkeypatch,
) -> None:
    page = SimpleNamespace(content=lambda: "สรุปข้อมูลการเสนอราคาเบื้องต้น")

    monkeypatch.setattr(
        "egp_worker.browser_discovery.navigate_to_project_by_row",
        lambda page, row_index: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.extract_project_info",
        lambda page: {
            "project_name": "โครงการระบบข้อมูลกลาง",
            "organization": "กรมตัวอย่าง",
            "project_number": "69010000011",
            "proposal_submission_date": "10/04/2569",
            "budget": "1,000,000.00",
        },
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.collect_downloaded_documents",
        lambda page, source_status_text, source_page_text, project_state: [],
    )

    payload = open_and_extract_project(
        page=page,
        row_index=0,
        keyword="แพลตฟอร์ม",
        include_documents=True,
        source_status_text="หนังสือเชิญชวน/ประกาศเชิญชวน",
    )

    assert payload is not None
    assert payload["project_number"] == "69010000011"


def test_open_and_extract_project_rejects_error_detail_pages(monkeypatch) -> None:
    page = SimpleNamespace(
        url="https://process5.gprocurement.go.th/egp-agpc01-web/announcement/procurement/bad",
        inner_text=lambda selector: (
            "ข้อมูลโครงการ\nข้อความปฎิเสธ : E1530 : ค้นหาข้อมูลในฐานข้อมูลไม่พบ"
        ),
    )

    monkeypatch.setattr(
        "egp_worker.browser_discovery.navigate_to_project_by_row",
        lambda page, row_index: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.check_has_preliminary_pricing", lambda page: False
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.extract_project_info",
        lambda page: {
            "project_name": "ชื่อหน่วยงาน",
            "organization": "วิธีการจัดชื้อจัดจ้าง\t-",
            "project_number": "ชื่อโครงการ",
            "proposal_submission_date": "",
            "budget": "",
        },
    )
    collect_calls: list[object] = []
    monkeypatch.setattr(
        "egp_worker.browser_discovery.collect_downloaded_documents",
        lambda *args, **kwargs: collect_calls.append((args, kwargs)),
    )

    payload = open_and_extract_project(
        page=page,
        row_index=0,
        keyword="แพลตฟอร์ม",
        include_documents=True,
        source_status_text="หนังสือเชิญชวน/ประกาศเชิญชวน",
    )

    assert payload is None
    assert collect_calls == []


def test_infer_procurement_type_returns_goods_for_purchase_terms() -> None:
    procurement_type = _infer_procurement_type(
        project_name="จัดซื้อ Smart TV เพื่อห้องประชุม",
        organization_name="กรมตัวอย่าง",
        procurement_method_text="ประกวดราคาอิเล็กทรอนิกส์ (e-bidding)",
    )

    assert procurement_type == ProcurementType.GOODS.value


def test_infer_procurement_type_prefers_consulting_over_goods_terms() -> None:
    procurement_type = _infer_procurement_type(
        project_name="จัดจ้างที่ปรึกษาสำหรับระบบข้อมูลกลาง",
        organization_name="กรมตัวอย่าง",
        procurement_method_text="ประกวดราคาซื้ออุปกรณ์ประกอบโครงการ",
    )

    assert procurement_type == ProcurementType.CONSULTING.value


def test_return_to_results_restores_keyword_and_page_after_navigation_fallback(
    monkeypatch,
) -> None:
    page = FakeReturnToResultsPage(go_back_error=RuntimeError("history lost"))
    settings = BrowserDiscoverySettings()
    search_calls: list[str] = []
    restore_calls: list[tuple[str, int]] = []

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_ready",
        lambda page, settings: False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.search_keyword",
        lambda page, keyword, settings: search_calls.append(keyword),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.restore_results_page",
        lambda page, keyword, target_page_num, settings: restore_calls.append(
            (keyword, target_page_num)
        ),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.find_results_table",
        lambda page: object(),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_rows",
        lambda page: [object()],
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.log_results_debug_snapshot",
        lambda page, keyword, reason, **kwargs: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    _return_to_results(
        page,
        settings,
        keyword="แพลตฟอร์ม",
        target_page_num=3,
        row_marker={"project_name": "โครงการ A"},
    )

    assert page.go_back_calls == 1
    assert search_calls == []
    assert restore_calls == [("แพลตฟอร์ม", 3)]


def test_collect_keyword_projects_raises_partial_on_pagination_site_error_toast(
    monkeypatch,
) -> None:
    page = FakeNextPage(pages_to_advance=2)
    wait_calls: list[object] = []

    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_rows", lambda page: []
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_page_marker",
        lambda page: {"active_page": "1", "row_count": 0, "row_sample": ""},
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_page_change",
        lambda *args, **kwargs: wait_calls.append(args) or True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.has_site_error_toast",
        lambda p: p.remaining_clicks < 2,
        raising=False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.clear_site_error_toast",
        lambda page: True,
        raising=False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    with pytest.raises(LiveDiscoveryPartialError, match="pagination site error"):
        _collect_keyword_projects(
            page=page,
            keyword="แพลตฟอร์ม",
            settings=BrowserDiscoverySettings(max_pages_per_keyword=5),
            seen_keys=set(),
            include_documents=False,
        )

    assert page.remaining_clicks == 1
    assert wait_calls == []


def test_return_to_results_prefers_main_back_button_from_detail_page(
    monkeypatch,
) -> None:
    page = FakeDetailReturnPage()
    settings = BrowserDiscoverySettings()
    search_calls: list[str] = []

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_ready",
        lambda page, settings: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.find_results_table",
        lambda page: object() if page.url.endswith("/announcement") else None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_rows",
        lambda page: [object()] if page.url.endswith("/announcement") else [],
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.search_keyword",
        lambda page, keyword, settings: search_calls.append(keyword),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.log_results_debug_snapshot",
        lambda page, keyword, reason, **kwargs: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    _return_to_results(
        page,
        settings,
        keyword="แพลตฟอร์ม",
        target_page_num=2,
        row_marker={"project_name": "โครงการ A"},
    )

    assert page.main_back_clicks == 1
    assert page.go_back_calls == 0
    assert search_calls == []


def test_return_to_results_raises_when_recovery_lands_on_no_results(
    monkeypatch,
) -> None:
    page = FakeReturnToResultsPage(go_back_error=RuntimeError("history lost"))
    settings = BrowserDiscoverySettings()

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_ready",
        lambda page, settings: False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.search_keyword",
        lambda page, keyword, settings: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.restore_results_page",
        lambda page, keyword, target_page_num, settings: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.find_results_table",
        lambda page: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.is_no_results_page",
        lambda page: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.log_results_debug_snapshot",
        lambda page, keyword, reason, **kwargs: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    with pytest.raises(ResultsPageRecoveryError, match="แพลตฟอร์ม"):
        _return_to_results(
            page,
            settings,
            keyword="แพลตฟอร์ม",
            target_page_num=3,
            row_marker={"project_name": "โครงการ A"},
        )


def test_return_to_results_escalates_recovery_navigation_transport_failure(
    monkeypatch,
) -> None:
    page = FakeReturnToResultsPage(go_back_error=RuntimeError("history lost"))
    settings = BrowserDiscoverySettings()

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_ready",
        lambda page, settings: False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.search_keyword",
        lambda page, keyword, settings: (_ for _ in ()).throw(
            RuntimeError(
                "Page.goto: net::ERR_CONNECTION_TIMED_OUT at "
                "https://process5.gprocurement.go.th/egp-agpc01-web/announcement"
            )
        ),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.log_results_debug_snapshot",
        lambda page, keyword, reason, **kwargs: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    with pytest.raises(BrowserClosedDuringKeyword) as exc_info:
        _return_to_results(
            page,
            settings,
            keyword="แพลตฟอร์ม",
            target_page_num=1,
            row_marker={"project_name": "โครงการ A"},
        )

    assert exc_info.value.page_num == 1
    assert "ERR_CONNECTION_TIMED_OUT" in str(exc_info.value)


def test_return_to_results_raises_when_results_table_still_missing_after_replay(
    monkeypatch,
) -> None:
    page = FakeReturnToResultsPage(go_back_error=RuntimeError("history lost"))
    settings = BrowserDiscoverySettings()

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_ready",
        lambda page, settings: False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.search_keyword",
        lambda page, keyword, settings: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.restore_results_page",
        lambda page, keyword, target_page_num, settings: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.find_results_table",
        lambda page: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.is_no_results_page",
        lambda page: False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.log_results_debug_snapshot",
        lambda page, keyword, reason, **kwargs: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    with pytest.raises(ResultsPageRecoveryError, match="โครงการ A"):
        _return_to_results(
            page,
            settings,
            keyword="แพลตฟอร์ม",
            target_page_num=3,
            row_marker={"project_name": "โครงการ A"},
        )


def test_crawl_live_discovery_resumes_same_keyword_after_browser_close(
    monkeypatch,
) -> None:
    settings = BrowserDiscoverySettings()
    page = FakeSearchPage()
    browser = SimpleNamespace(close=lambda: None)
    playwright = SimpleNamespace(stop=lambda: None)
    chrome = SimpleNamespace()
    connect_results = iter([(browser, page), (browser, page)])
    collect_calls: list[str] = []

    monkeypatch.setattr(
        "egp_worker.browser_discovery.launch_real_chrome",
        lambda settings, **kwargs: chrome,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.sync_playwright",
        lambda: SimpleNamespace(start=lambda: playwright),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.connect_playwright_to_chrome",
        lambda pw, settings: next(connect_results),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare",
        lambda *args, **kwargs: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare_or_operator",
        lambda *args, **kwargs: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.search_keyword",
        lambda page, keyword, settings: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.clear_search", lambda page, settings: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.is_no_results_page", lambda page: False
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.restore_results_page",
        lambda page, keyword, target_page_num, settings: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.safe_shutdown", lambda **kwargs: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    def fake_collect_keyword_projects(
        *,
        page,
        keyword,
        settings,
        seen_keys,
        include_documents,
        project_callback=None,
        start_page_num=1,
    ) -> list[dict[str, object]]:
        collect_calls.append(f"{keyword}:{start_page_num}")
        if len(collect_calls) == 1:
            raise BrowserClosedDuringKeyword(page_num=4)
        return [{"project_name": "Recovered", "project_number": "6901"}]

    monkeypatch.setattr(
        "egp_worker.browser_discovery._collect_keyword_projects",
        fake_collect_keyword_projects,
    )

    events: list[dict[str, object]] = []
    discovered = crawl_live_discovery(
        keyword="ที่ปรึกษา",
        settings=settings,
        include_documents=False,
        progress_callback=events.append,
    )

    assert collect_calls == ["ที่ปรึกษา:1", "ที่ปรึกษา:4"]
    assert discovered == [{"project_name": "Recovered", "project_number": "6901"}]
    stages = [event["stage"] for event in events]
    assert stages[0] == "browser_session_started"
    assert stages.index("browser_session_started") < stages.index("keyword_start")


def test_resolve_results_columns_maps_real_seven_column_layout() -> None:
    # Real e-GP layout (a หน่วยงาน column was inserted, shifting status to index 5).
    table = FakeTable(_results_headers(), [])
    columns = resolve_results_columns(table)
    assert columns["organization"] == 1
    assert columns["purchasing_unit"] == 2
    assert columns["project_name"] == 3
    assert columns["budget"] == 4
    assert columns["status"] == 5
    assert columns["view"] == 6


def test_resolve_results_columns_raises_when_required_header_missing() -> None:
    # Drift canary: a missing สถานะโครงการ header must fail loud, not silently
    # read the wrong column.
    headers = [h for h in _results_headers() if h != "สถานะโครงการ"]
    table = FakeTable(headers, [])
    with pytest.raises(ResultsColumnsError):
        resolve_results_columns(table)


def test_collect_keyword_projects_finds_invitation_row_in_shifted_layout(
    monkeypatch,
) -> None:
    # Regression for the column-drift bug: the invitation row sits at status
    # index 5 (budget at 4). The old cells[4] code read budget and found nothing.
    page = FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [
                    _results_row(
                        index="1",
                        organization="หน่วยงาน A",
                        project_name="โครงการวิเคราะห์ข้อมูล",
                        budget="10,000,000.00",
                        status="หนังสือเชิญชวน/ประกาศเชิญชวน",
                    ),
                ],
            )
        ]
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project",
        lambda *, page, row_index, keyword, search_name=None, include_documents, source_status_text: {
            "project_name": search_name,
            "project_number": "EGP-1",
            "source_status_text": source_status_text,
        },
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        lambda page, settings, keyword, target_page_num, row_marker=None: None,
    )

    results = _collect_keyword_projects(
        page=page,
        keyword="วิเคราะห์ข้อมูล",
        settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
        seen_keys=set(),
        include_documents=False,
    )

    assert [result["project_name"] for result in results] == ["โครงการวิเคราะห์ข้อมูล"]
    assert results[0]["source_status_text"] == "หนังสือเชิญชวน/ประกาศเชิญชวน"


def test_parse_results_page_uses_header_mapping_for_shared_diagnostics() -> None:
    page = FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [
                    _results_row(
                        index="2",
                        organization="หน่วยงาน B",
                        project_name="โครงการเชิญชวนตัวอย่าง",
                        budget="200.00",
                        status="หนังสือเชิญชวน/ประกาศเชิญชวน",
                    )
                ],
            )
        ]
    )

    parsed = browser_discovery_module.parse_results_page(page)

    assert parsed.headers == tuple(_results_headers())
    assert len(parsed.rows) == 1
    row = parsed.rows[0]
    assert row.project_name == "โครงการเชิญชวนตัวอย่าง"
    assert row.organization_name == "หน่วยงาน B"
    assert row.source_status_text == "หนังสือเชิญชวน/ประกาศเชิญชวน"
    assert row.status_eligible is True
    assert row.skip_keyword_hit is None
    assert row.cell_texts[4] == "200.00"


def test_discovery_pagination_outcome_covers_every_terminal_and_failure() -> None:
    assert {value.value for value in shared_enums.DiscoveryPaginationOutcome} == {
        "advanced",
        "keyword_no_results",
        "next_control_absent",
        "next_control_disabled",
        "max_pages_reached",
        "next_control_hidden",
        "next_click_failed",
        "page_change_timeout",
        "unexpected_no_results",
        "site_error",
    }


def test_advance_results_page_distinguishes_absent_hidden_and_disabled(
    monkeypatch,
) -> None:
    settings = BrowserDiscoverySettings()
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    absent = browser_discovery_module.advance_results_page(
        TypedPaginationPage([]), settings, page_num=1
    )
    hidden = browser_discovery_module.advance_results_page(
        TypedPaginationPage([TypedPaginationButton(visible=False)]),
        settings,
        page_num=1,
    )
    disabled = browser_discovery_module.advance_results_page(
        TypedPaginationPage([TypedPaginationButton(disabled=True)]),
        settings,
        page_num=1,
    )

    pagination_outcome = shared_enums.DiscoveryPaginationOutcome
    assert absent.outcome is pagination_outcome.NEXT_CONTROL_ABSENT
    assert hidden.outcome is pagination_outcome.NEXT_CONTROL_HIDDEN
    assert disabled.outcome is pagination_outcome.NEXT_CONTROL_DISABLED


def test_advance_results_page_types_click_timeout_no_results_and_site_error(
    monkeypatch,
) -> None:
    settings = BrowserDiscoverySettings()
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    click_failed = browser_discovery_module.advance_results_page(
        TypedPaginationPage([TypedPaginationButton(click_error=True)]),
        settings,
        page_num=1,
    )
    pagination_outcome = shared_enums.DiscoveryPaginationOutcome
    assert click_failed.outcome is pagination_outcome.NEXT_CLICK_FAILED

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_page_change",
        lambda *args, **kwargs: False,
    )
    timed_out = browser_discovery_module.advance_results_page(
        TypedPaginationPage([TypedPaginationButton()]), settings, page_num=1
    )
    assert timed_out.outcome is pagination_outcome.PAGE_CHANGE_TIMEOUT

    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_page_change",
        lambda *args, **kwargs: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.is_no_results_page", lambda page: True
    )
    unexpected_empty = browser_discovery_module.advance_results_page(
        TypedPaginationPage([TypedPaginationButton()]), settings, page_num=1
    )
    assert unexpected_empty.outcome is pagination_outcome.UNEXPECTED_NO_RESULTS

    monkeypatch.setattr(
        "egp_worker.browser_discovery.is_no_results_page", lambda page: False
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._site_error_toast_detected", lambda page: True
    )
    site_error = browser_discovery_module.advance_results_page(
        TypedPaginationPage([TypedPaginationButton()]), settings, page_num=1
    )
    assert site_error.outcome is pagination_outcome.SITE_ERROR


def test_collect_keyword_projects_scans_fixture_pages_one_through_five_under_cap_fifteen(
    monkeypatch,
) -> None:
    fixture_path = (
        Path(__file__).resolve().parents[1]
        / "fixtures/discovery/sanitized_five_page_results.json"
    )
    page = FixturePaginationPage(json.loads(fixture_path.read_text(encoding="utf-8")))
    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project",
        lambda *, page, row_index, keyword, search_name=None, include_documents, source_status_text: {
            "project_name": search_name,
            "project_number": "SAN-0002",
            "source_status_text": source_status_text,
        },
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        lambda page, settings, keyword, target_page_num, row_marker=None: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_results_page_change",
        lambda *args, **kwargs: True,
    )
    events: list[dict[str, object]] = []
    token = _capture_live_progress(events)
    try:
        results = _collect_keyword_projects(
            page=page,
            keyword="วิเคราะห์ข้อมูล",
            settings=BrowserDiscoverySettings(max_pages_per_keyword=15),
            seen_keys=set(),
            include_documents=False,
        )
    finally:
        _LIVE_PROGRESS_CALLBACK.reset(token)

    assert [
        event["page_num"] for event in events if event["stage"] == "page_scan_finished"
    ] == [1, 2, 3, 4, 5]
    assert [result["project_number"] for result in results] == ["SAN-0002"]
    summary = next(
        event for event in events if event["stage"] == "keyword_scan_summary"
    )
    assert summary["page_sequence"] == [1, 2, 3, 4, 5]
    assert summary["terminal_page"] == 5
    assert summary["max_pages_per_keyword"] == 15
    assert summary["pagination_outcome"] == "next_control_absent"


def test_collect_keyword_projects_raises_typed_failure_for_hidden_next_control() -> (
    None
):
    page = TypedPaginationPage([TypedPaginationButton(visible=False)])

    with pytest.raises(browser_discovery_module.PaginationScanError) as exc_info:
        _collect_keyword_projects(
            page=page,
            keyword="วิเคราะห์ข้อมูล",
            settings=BrowserDiscoverySettings(max_pages_per_keyword=15),
            seen_keys=set(),
            include_documents=False,
        )

    assert (
        exc_info.value.outcome
        is shared_enums.DiscoveryPaginationOutcome.NEXT_CONTROL_HIDDEN
    )
    assert exc_info.value.failure_code.value == "pagination_control_hidden"


def test_collect_keyword_projects_resume_keeps_logical_page_number() -> None:
    page = FakeResultsPage([FakeTable(_results_headers(), [])], active_page="4")
    events: list[dict[str, object]] = []
    token = _capture_live_progress(events)
    try:
        _collect_keyword_projects(
            page=page,
            keyword="วิเคราะห์ข้อมูล",
            settings=BrowserDiscoverySettings(max_pages_per_keyword=15),
            seen_keys=set(),
            include_documents=False,
            start_page_num=4,
        )
    finally:
        _LIVE_PROGRESS_CALLBACK.reset(token)

    page_event = next(
        event for event in events if event["stage"] == "page_scan_finished"
    )
    terminal = next(
        event for event in events if event["stage"] == "keyword_scan_summary"
    )
    assert page_event["page_num"] == 4
    assert terminal["page_sequence"] == [4]
    assert terminal["terminal_page"] == 4


def test_collect_keyword_projects_does_not_paginate_past_max_pages(monkeypatch) -> None:
    # Pagination off-by-one: with max_pages=1 the crawler must NOT click "next".
    page = FakeNextPage(pages_to_advance=5)
    page._active_page = "1"
    monkeypatch.setattr(
        "egp_worker.browser_discovery.get_results_rows",
        lambda page: [
            _results_row(index="1", organization="หน่วยงาน A", project_name="โครงการ A")
        ],
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project",
        lambda *, page, row_index, keyword, search_name=None, include_documents, source_status_text: {
            "project_name": search_name,
            "project_number": "EGP-1",
            "source_status_text": source_status_text,
        },
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        lambda page, settings, keyword, target_page_num, row_marker=None: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    _collect_keyword_projects(
        page=page,
        keyword="วิเคราะห์ข้อมูล",
        settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
        seen_keys=set(),
        include_documents=False,
    )

    # No "next" click consumed → the off-by-one extra page was not requested.
    assert page.remaining_clicks == 5


# ---------------------------------------------------------------------------
# WS2 — keyword-scan telemetry + canary ("make misses impossible to hide")
# ---------------------------------------------------------------------------


def test_crawl_outcome_reason_enum_has_canary_values() -> None:
    assert CrawlOutcomeReason.OK == "ok"
    assert CrawlOutcomeReason.NO_ELIGIBLE_ROWS == "no_eligible_rows"
    assert CrawlOutcomeReason.HEADER_SIGNATURE_DRIFT == "header_signature_drift"
    assert CrawlOutcomeReason.KEYWORD_NO_RESULTS == "keyword_no_results"


def test_results_header_signature_matches_expected_for_canonical_layout() -> None:
    # The known-good 7-column layout must equal the pinned baseline signature.
    table = FakeTable(_results_headers(), [])
    assert _results_header_signature(table) == EXPECTED_RESULTS_HEADER_SIGNATURE


def test_keyword_scan_accumulator_flags_no_eligible_rows_canary() -> None:
    # Rows scanned but none status-eligible → the canary that would have caught
    # the column-drift bug on day one.
    accumulator = KeywordScanAccumulator(keyword="วิเคราะห์ข้อมูล")
    accumulator.record_row_status("จัดทำสัญญา/บริหารสัญญา")
    accumulator.record_row_status("ยกเลิกโครงการ")
    accumulator.record_page(rows=2, header_signature=EXPECTED_RESULTS_HEADER_SIGNATURE)

    assert accumulator.rows_scanned == 2
    assert accumulator.status_eligible == 0
    assert accumulator.rejected_by_status == 2
    assert accumulator.reason_code == CrawlOutcomeReason.NO_ELIGIBLE_ROWS
    assert accumulator.outcome == "anomaly"
    summary = accumulator.to_summary_event()
    assert summary["reason_code"] == "no_eligible_rows"
    assert summary["eligible"] == 0
    assert summary["status_buckets"]["จัดทำสัญญา/บริหารสัญญา"] == 1
    assert summary["header_signature_drift"] is False


def test_keyword_scan_accumulator_is_ok_when_rows_are_eligible() -> None:
    accumulator = KeywordScanAccumulator(keyword="วิเคราะห์ข้อมูล")
    accumulator.record_row_status("หนังสือเชิญชวน/ประกาศเชิญชวน")
    accumulator.record_status_eligible()
    accumulator.record_accepted()
    accumulator.record_page(rows=1, header_signature=EXPECTED_RESULTS_HEADER_SIGNATURE)

    assert accumulator.reason_code == CrawlOutcomeReason.OK
    assert accumulator.outcome == "ok"
    assert accumulator.header_signature_drift is False
    assert accumulator.rejected_by_status == 0
    assert accumulator.to_summary_event()["eligible"] == 1


def test_keyword_scan_accumulator_all_skipped_rows_are_not_a_canary() -> None:
    # All status-eligible rows were filtered by SKIP_KEYWORDS — a legitimate
    # zero-accepted result, NOT a discovery miss. Must NOT trip the canary.
    accumulator = KeywordScanAccumulator(keyword="วิเคราะห์ข้อมูล")
    accumulator.record_row_status("หนังสือเชิญชวน/ประกาศเชิญชวน")
    accumulator.record_status_eligible()
    accumulator.record_skip_hit()
    accumulator.record_page(rows=1, header_signature=EXPECTED_RESULTS_HEADER_SIGNATURE)

    assert accumulator.reason_code == CrawlOutcomeReason.OK
    summary = accumulator.to_summary_event()
    assert summary["eligible"] == 1
    assert summary["accepted"] == 0
    assert summary["skip_hits"] == 1


def test_keyword_scan_accumulator_all_duplicate_rows_are_not_a_canary() -> None:
    accumulator = KeywordScanAccumulator(keyword="วิเคราะห์ข้อมูล")
    accumulator.record_row_status("หนังสือเชิญชวน/ประกาศเชิญชวน")
    accumulator.record_status_eligible()
    accumulator.record_dedup_hit()
    accumulator.record_page(rows=1, header_signature=EXPECTED_RESULTS_HEADER_SIGNATURE)

    assert accumulator.reason_code == CrawlOutcomeReason.OK
    assert accumulator.to_summary_event()["dedup_hits"] == 1


def test_keyword_scan_accumulator_flags_egp_found_but_zero_rows_scanned() -> None:
    # e-GP reports projects but we scanned zero rows → the results table was not
    # recognized (e.g. a renamed required header). Must not be a silent miss.
    accumulator = KeywordScanAccumulator(keyword="วิเคราะห์ข้อมูล", egp_found=761)
    accumulator.record_page(rows=0, header_signature="")

    assert accumulator.rows_scanned == 0
    assert accumulator.reason_code == CrawlOutcomeReason.NO_ELIGIBLE_ROWS


def test_keyword_scan_accumulator_flags_header_signature_drift() -> None:
    # A changed header layout sets the drift flag (early warning for next drift),
    # but drift alone is informational and does not change the reason code.
    accumulator = KeywordScanAccumulator(keyword="วิเคราะห์ข้อมูล")
    accumulator.record_row_status("หนังสือเชิญชวน/ประกาศเชิญชวน")
    accumulator.record_status_eligible()
    accumulator.record_page(rows=1, header_signature="ลำดับ|something|new")

    assert accumulator.header_signature_drift is True
    assert accumulator.reason_code == CrawlOutcomeReason.OK
    assert accumulator.to_summary_event()["header_signature_drift"] is True


def test_keyword_scan_accumulator_counts_skip_and_dedup_hits() -> None:
    accumulator = KeywordScanAccumulator(keyword="x")
    accumulator.record_skip_hit()
    accumulator.record_dedup_hit()
    accumulator.record_dedup_hit()

    summary = accumulator.to_summary_event()
    assert summary["skip_hits"] == 1
    assert summary["dedup_hits"] == 2


def test_keyword_scan_accumulator_summary_omits_unknown_egp_found() -> None:
    accumulator = KeywordScanAccumulator(keyword="x")
    accumulator.record_page(rows=0, header_signature=EXPECTED_RESULTS_HEADER_SIGNATURE)
    assert "egp_found" not in accumulator.to_summary_event()


def _capture_live_progress(callback_target: list[dict[str, object]]):
    return _LIVE_PROGRESS_CALLBACK.set(callback_target.append)


def test_collect_keyword_projects_emits_no_eligible_canary_summary() -> None:
    # Two post-award rows: scanned > 0 but eligible == 0 → canary anomaly.
    page = FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [
                    _results_row(
                        index="1",
                        organization="หน่วยงาน A",
                        project_name="โครงการ X",
                        status="จัดทำสัญญา/บริหารสัญญา",
                    ),
                    _results_row(
                        index="2",
                        organization="หน่วยงาน B",
                        project_name="โครงการ Y",
                        status="ยกเลิกโครงการ",
                    ),
                ],
            )
        ]
    )
    events: list[dict[str, object]] = []
    token = _capture_live_progress(events)
    try:
        results = _collect_keyword_projects(
            page=page,
            keyword="วิเคราะห์ข้อมูล",
            settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
            seen_keys=set(),
            include_documents=False,
        )
    finally:
        _LIVE_PROGRESS_CALLBACK.reset(token)

    assert results == []
    summary = next(
        event for event in events if event["stage"] == "keyword_scan_summary"
    )
    assert summary["rows_scanned"] == 2
    assert summary["eligible"] == 0
    assert summary["rejected_by_status"] == 2
    assert summary["reason_code"] == "no_eligible_rows"
    assert summary["header_signature_drift"] is False


def test_collect_keyword_projects_emits_ok_summary_when_eligible(monkeypatch) -> None:
    page = FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [
                    _results_row(
                        index="1",
                        organization="หน่วยงาน A",
                        project_name="โครงการวิเคราะห์ข้อมูล",
                        status="หนังสือเชิญชวน/ประกาศเชิญชวน",
                    ),
                ],
            )
        ]
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project",
        lambda *, page, row_index, keyword, search_name=None, include_documents, source_status_text: {
            "project_name": search_name,
            "project_number": "EGP-1",
            "source_status_text": source_status_text,
        },
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        lambda page, settings, keyword, target_page_num, row_marker=None: None,
    )
    events: list[dict[str, object]] = []
    token = _capture_live_progress(events)
    try:
        results = _collect_keyword_projects(
            page=page,
            keyword="วิเคราะห์ข้อมูล",
            settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
            seen_keys=set(),
            include_documents=False,
        )
    finally:
        _LIVE_PROGRESS_CALLBACK.reset(token)

    assert [result["project_name"] for result in results] == ["โครงการวิเคราะห์ข้อมูล"]
    summary = next(
        event for event in events if event["stage"] == "keyword_scan_summary"
    )
    assert summary["eligible"] == 1
    assert summary["accepted"] == 1
    assert summary["rows_scanned"] == 1
    assert summary["reason_code"] == "ok"


def test_collect_keyword_projects_all_skip_rows_is_not_a_canary() -> None:
    # A discoverable row whose project name matches SKIP_KEYWORDS_IN_PROJECT
    # ("ทางหลวง") is status-eligible but not accepted — this is NOT a discovery
    # miss, so the no-eligible canary must not fire.
    page = FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [
                    _results_row(
                        index="1",
                        organization="หน่วยงาน A",
                        project_name="โครงการก่อสร้างทางหลวง",
                        status="หนังสือเชิญชวน/ประกาศเชิญชวน",
                    ),
                ],
            )
        ]
    )
    events: list[dict[str, object]] = []
    token = _capture_live_progress(events)
    try:
        results = _collect_keyword_projects(
            page=page,
            keyword="วิเคราะห์ข้อมูล",
            settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
            seen_keys=set(),
            include_documents=False,
        )
    finally:
        _LIVE_PROGRESS_CALLBACK.reset(token)

    assert results == []
    summary = next(
        event for event in events if event["stage"] == "keyword_scan_summary"
    )
    assert summary["rows_scanned"] == 1
    assert summary["eligible"] == 1
    assert summary["accepted"] == 0
    assert summary["skip_hits"] == 1
    assert summary["reason_code"] == "ok"


# --- PR-CANARY-03 F2: pre-detail candidate ledger write --------------------


def _single_eligible_results_page() -> FakeResultsPage:
    return FakeResultsPage(
        [
            FakeTable(
                _results_headers(),
                [
                    _results_row(
                        index="1",
                        organization="หน่วยงาน A",
                        project_name="โครงการ F2",
                    ),
                ],
            )
        ]
    )


def test_collect_keyword_projects_records_candidate_strictly_before_detail(
    monkeypatch,
) -> None:
    # F2/R1: the durable acceptance callback fires STRICTLY before detail
    # navigation, so a payload=None / timeout after acceptance still leaves the
    # candidate recorded. A shared ordered log (not call counts) proves ordering.
    seq: list[str] = []
    seen_candidate: dict[str, object] = {}
    terminal_calls: list[tuple[str, str, str]] = []

    def candidate_callback(info: dict[str, object]) -> str:
        seq.append("candidate")
        seen_candidate.update(info)
        return "KEY-1"

    def fake_open(
        *,
        page,
        row_index,
        keyword,
        search_name=None,
        include_documents,
        source_status_text,
    ):
        seq.append("open")
        return None  # invalid detail / payload is None AFTER acceptance

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project", fake_open
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        lambda page, settings, keyword, target_page_num, row_marker=None: None,
    )
    project_calls: list[dict[str, object]] = []

    _collect_keyword_projects(
        page=_single_eligible_results_page(),
        keyword="ระบบข้อมูล",
        settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
        seen_keys=set(),
        include_documents=False,
        project_callback=lambda payload: project_calls.append(payload),
        candidate_callback=candidate_callback,
        candidate_terminal_callback=lambda key, status, reason: terminal_calls.append(
            (key, status, reason)
        ),
    )

    assert seq == ["candidate", "open"]  # accepted BEFORE the detail attempt
    assert seen_candidate["page_number"] == 1
    assert seen_candidate["eligible_ordinal"] == 0
    assert seen_candidate["project_name"] == "โครงการ F2"
    assert isinstance(seen_candidate.get("row_marker"), dict)
    # F6/identity: the marker must carry the visible-signature identity fields
    # the content key consumes (org/budget/status) — QCHECK Tier-2 finding 7.
    for marker_field in ("organization_name", "budget_text", "source_status_text"):
        assert marker_field in seen_candidate["row_marker"]
    assert (
        project_calls == []
    )  # detail returned None -> persistence callback not reached
    assert terminal_calls == [
        ("KEY-1", "failed", CandidateTerminalReason.DETAIL_UNKNOWN.value)
    ]


def test_collect_keyword_projects_fail_closed_unwrapped_on_write_failure(
    monkeypatch,
) -> None:
    # F2/R3: a durable-write failure propagates UN-WRAPPED (not converted to
    # BrowserClosedDuringKeyword, even with a "has been closed" message) and no
    # detail navigation happens. The message deliberately contains the
    # browser-closed marker to prove the callback runs OUTSIDE the per-row try.
    open_calls: list[int] = []

    def fake_open(
        *,
        page,
        row_index,
        keyword,
        search_name=None,
        include_documents,
        source_status_text,
    ):
        open_calls.append(row_index)
        return {
            "project_name": "should-not-open",
            "project_number": "EGP-X",
            "source_status_text": source_status_text,
        }

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project", fake_open
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        lambda page, settings, keyword, target_page_num, row_marker=None: None,
    )

    def raising_candidate(info: dict[str, object]) -> str:
        raise RuntimeError("candidate ledger write failed: connection has been closed")

    with pytest.raises(RuntimeError) as excinfo:
        _collect_keyword_projects(
            page=_single_eligible_results_page(),
            keyword="k",
            settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
            seen_keys=set(),
            include_documents=False,
            candidate_callback=raising_candidate,
        )

    assert not isinstance(excinfo.value, BrowserClosedDuringKeyword)
    assert open_calls == []  # no e-GP detail traffic after the failed durable write


def test_collect_keyword_projects_threads_authoritative_candidate_key(
    monkeypatch,
) -> None:
    # F2/R4: the pre-detail candidate_key is threaded onto the payload delivered
    # to project_callback, AUTHORITATIVELY (overwriting any stale detail key), so
    # finalize targets the same accepted row.
    def fake_open(
        *,
        page,
        row_index,
        keyword,
        search_name=None,
        include_documents,
        source_status_text,
    ):
        return {
            "project_name": "detail-name",
            "project_number": "EGP-9",
            "source_status_text": source_status_text,
            "candidate_key": "STALE",  # must be overwritten by the pre-detail key
        }

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project", fake_open
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        lambda page, settings, keyword, target_page_num, row_marker=None: None,
    )
    captured: list[dict[str, object]] = []

    _collect_keyword_projects(
        page=_single_eligible_results_page(),
        keyword="k",
        settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
        seen_keys=set(),
        include_documents=False,
        project_callback=lambda payload: captured.append(payload),
        candidate_callback=lambda info: "KEY-1",
    )

    assert len(captured) == 1
    assert captured[0]["candidate_key"] == "KEY-1"


def test_collect_keyword_projects_terminalizes_post_detail_duplicate(
    monkeypatch,
) -> None:
    def fake_open(
        *,
        page,
        row_index,
        keyword,
        search_name=None,
        include_documents,
        source_status_text,
    ):
        return {
            "project_name": "detail-name",
            "project_number": "EGP-DUP-1",
            "source_status_text": source_status_text,
        }

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project", fake_open
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        lambda page, settings, keyword, target_page_num, row_marker=None: None,
    )
    terminal_calls: list[tuple[str, str, str]] = []

    results = _collect_keyword_projects(
        page=_single_eligible_results_page(),
        keyword="k",
        settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
        seen_keys={"egp-dup-1"},
        include_documents=False,
        candidate_callback=lambda info: "KEY-DUP",
        candidate_terminal_callback=lambda key, status, reason: terminal_calls.append(
            (key, status, reason)
        ),
    )

    assert results == []
    assert terminal_calls == [
        ("KEY-DUP", "dropped", CandidateTerminalReason.DUPLICATE_IN_RUN.value)
    ]


def test_crawl_live_discovery_forwards_candidate_callback_to_collector(
    monkeypatch,
) -> None:
    # F2/R5 (anti-vacuity): the REAL crawl_live_discovery forwards
    # candidate_callback to _collect_keyword_projects. Without this seam, every
    # other F2 test could pass while production still writes the ledger late.
    settings = BrowserDiscoverySettings()
    page = FakeSearchPage()
    browser = SimpleNamespace(close=lambda: None)
    playwright = SimpleNamespace(stop=lambda: None)
    chrome = SimpleNamespace()

    monkeypatch.setattr(
        "egp_worker.browser_discovery.launch_real_chrome",
        lambda settings, **kwargs: chrome,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.sync_playwright",
        lambda: SimpleNamespace(start=lambda: playwright),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.connect_playwright_to_chrome",
        lambda pw, settings: (browser, page),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._goto_with_recovery", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare_or_operator",
        lambda *args, **kwargs: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare", lambda *args, **kwargs: True
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.search_keyword",
        lambda page, keyword, settings: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.clear_search", lambda page, settings: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.is_no_results_page", lambda page: False
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.safe_shutdown", lambda **kwargs: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )

    sentinel = object()
    captured: dict[str, object] = {}

    def spy(**kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr("egp_worker.browser_discovery._collect_keyword_projects", spy)

    crawl_live_discovery(
        keyword="k",
        settings=settings,
        include_documents=False,
        candidate_callback=sentinel,
    )

    assert captured.get("candidate_callback") is sentinel


# ---------------------------------------------------------------------------
# PR-CANARY-03 F3 — typed browser outcomes (classifier + outcome sink)
# ---------------------------------------------------------------------------


def _f3_detail_page(*, body: str, url: str) -> SimpleNamespace:
    return SimpleNamespace(url=url, inner_text=lambda selector: body)


def test_classify_detail_page_rejection_for_e1530() -> None:
    page = _f3_detail_page(
        body="ข้อมูลโครงการ\nข้อความปฎิเสธ : E1530 : ค้นหาข้อมูลในฐานข้อมูลไม่พบ",
        url="https://process5.gprocurement.go.th/egp-agpc01-web/announcement/procurement/x",
    )
    assert classify_detail_page(page, {}) is ProjectDetailReason.REJECTION_PAGE


def test_classify_detail_page_results_page_beats_placeholder_on_blanks() -> None:
    results_body = "จำนวนโครงการที่พบ : 25\nรายการ"
    page = _f3_detail_page(
        body=results_body,
        url="https://process5.gprocurement.go.th/egp-agpc01-web/announcement",
    )
    blank_detail = {"project_name": "", "organization": "", "project_number": ""}
    assert (
        classify_detail_page(page, blank_detail)
        is ProjectDetailReason.RESULTS_PAGE_RETURNED
    )
    procurement_page = _f3_detail_page(
        body=results_body,
        url="https://process5.gprocurement.go.th/egp-agpc01-web/announcement/procurement/detail",
    )
    assert (
        classify_detail_page(procurement_page, blank_detail)
        is ProjectDetailReason.VALID
    )


def test_classify_detail_page_placeholder_for_header_values() -> None:
    page = _f3_detail_page(
        body="ข้อมูลโครงการ",
        url="https://process5.gprocurement.go.th/egp-agpc01-web/announcement/procurement/x",
    )
    detail = {
        "project_name": "ชื่อโครงการ",
        "organization": "ชื่อหน่วยงาน",
        "project_number": "เลขที่โครงการ",
    }
    assert classify_detail_page(page, detail) is ProjectDetailReason.PLACEHOLDER_DETAIL


def test_classify_detail_page_valid_for_good_detail() -> None:
    page = _f3_detail_page(
        body="ข้อมูลโครงการ",
        url="https://process5.gprocurement.go.th/egp-agpc01-web/announcement/procurement/detail",
    )
    detail = {
        "project_name": "จัดซื้อระบบคอมพิวเตอร์",
        "organization": "กรมการปกครอง",
        "project_number": "66019999999",
    }
    assert classify_detail_page(page, detail) is ProjectDetailReason.VALID


def _f3_patch_open_common(monkeypatch, *, extract) -> None:
    monkeypatch.setattr(
        "egp_worker.browser_discovery.navigate_to_project_by_row",
        lambda page, row_index: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.check_has_preliminary_pricing", lambda page: False
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.extract_project_info", lambda page: extract
    )


def test_open_and_extract_missing_required_when_blank(monkeypatch) -> None:
    _f3_patch_open_common(
        monkeypatch,
        extract={
            "project_name": "",
            "organization": "กรมการปกครอง",
            "project_number": "1",
            "proposal_submission_date": "",
            "budget": "",
        },
    )
    page = SimpleNamespace(
        url="https://process5.gprocurement.go.th/egp-agpc01-web/announcement/procurement/detail",
        inner_text=lambda selector: "ข้อมูลโครงการ",
    )
    sink = DetailOutcomeSink()
    payload = open_and_extract_project(
        page=page,
        row_index=0,
        keyword="k",
        outcome_sink=sink,
        source_status_text="หนังสือเชิญชวน/ประกาศเชิญชวน",
    )
    assert payload is None
    assert sink.reason is ProjectDetailReason.MISSING_REQUIRED_FIELDS


def test_open_and_extract_writes_navigation_failure_to_sink(monkeypatch) -> None:
    monkeypatch.setattr(
        "egp_worker.browser_discovery.navigate_to_project_by_row",
        lambda page, row_index: False,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *a, **k: None
    )
    page = SimpleNamespace(url="x", inner_text=lambda selector: "")
    sink = DetailOutcomeSink()
    payload = open_and_extract_project(
        page=page, row_index=0, keyword="k", outcome_sink=sink
    )
    assert payload is None
    assert sink.reason is ProjectDetailReason.NAVIGATION_FAILURE


def test_open_and_extract_does_not_emit_anomaly_stage(monkeypatch) -> None:
    _f3_patch_open_common(
        monkeypatch,
        extract={
            "project_name": "ชื่อหน่วยงาน",
            "organization": "x",
            "project_number": "1",
            "proposal_submission_date": "",
            "budget": "",
        },
    )
    page = SimpleNamespace(
        url="https://process5.gprocurement.go.th/egp-agpc01-web/announcement/procurement/bad",
        inner_text=lambda selector: "ข้อความปฎิเสธ : E1530",
    )
    events: list[dict[str, object]] = []
    token = _LIVE_PROGRESS_CALLBACK.set(events.append)
    try:
        payload = open_and_extract_project(page=page, row_index=0, keyword="k")
    finally:
        _LIVE_PROGRESS_CALLBACK.reset(token)
    assert payload is None
    stages = {str(event.get("stage")) for event in events}
    assert "project_detail_invalid" not in stages
    assert "project_detail_missing_required_fields" not in stages


def test_open_and_extract_return_unchanged_without_sink(monkeypatch) -> None:
    _f3_patch_open_common(
        monkeypatch,
        extract={
            "project_name": "ชื่อโครงการ",
            "organization": "ชื่อหน่วยงาน",
            "project_number": "เลขที่โครงการ",
            "proposal_submission_date": "",
            "budget": "",
        },
    )
    page = SimpleNamespace(
        url="https://process5.gprocurement.go.th/egp-agpc01-web/announcement/procurement/detail",
        inner_text=lambda selector: "ข้อมูลโครงการ",
    )
    payload = open_and_extract_project(page=page, row_index=0, keyword="k")
    assert payload is None


# ---------------------------------------------------------------------------
# PR-CANARY-03 F3 — bounded retry + terminal anomaly + diagnostic dispatch
# ---------------------------------------------------------------------------


def _f3_single_row_page() -> FakeResultsPage:
    table = FakeTable(
        _results_headers(),
        [_results_row(index="1", organization="หน่วยงาน A", project_name="โครงการ A")],
    )
    return FakeResultsPage([table])


def _f3_seq_resolver(monkeypatch, indices) -> None:
    seq = list(indices)

    def _resolve(page, row_marker):
        return seq.pop(0) if seq else 0

    monkeypatch.setattr(
        "egp_worker.browser_discovery._resolve_results_row_index", _resolve
    )


def test_collect_retries_once_on_transient_then_succeeds(monkeypatch) -> None:
    page = _f3_single_row_page()
    opened: list[int] = []

    def fake_open(*, row_index, source_status_text, outcome_sink=None, **kwargs):
        opened.append(row_index)
        if len(opened) == 1:
            if outcome_sink is not None:
                outcome_sink.reason = ProjectDetailReason.NAVIGATION_FAILURE
            return None
        if outcome_sink is not None:
            outcome_sink.reason = ProjectDetailReason.VALID
        return {
            "project_name": "โครงการ A",
            "project_number": "EGP-A",
            "source_status_text": source_status_text,
        }

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project", fake_open
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results", lambda *a, **k: None
    )
    _f3_seq_resolver(monkeypatch, [0, 5])
    collected: list[dict] = []
    results = _collect_keyword_projects(
        page=page,
        keyword="k",
        settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
        seen_keys=set(),
        include_documents=False,
        project_callback=collected.append,
    )
    assert opened == [0, 5]  # retried once, re-resolved the row for the 2nd attempt
    assert [result["project_name"] for result in results] == ["โครงการ A"]
    assert len(collected) == 1


def test_collect_does_not_retry_definitive_rejection(monkeypatch) -> None:
    page = _f3_single_row_page()
    opened: list[int] = []
    restore_calls: list[int] = []

    def fake_open(*, row_index, outcome_sink=None, **kwargs):
        opened.append(row_index)
        if outcome_sink is not None:
            outcome_sink.reason = ProjectDetailReason.REJECTION_PAGE
        return None

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project", fake_open
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results",
        lambda *a, **k: restore_calls.append(1),
    )
    _f3_seq_resolver(monkeypatch, [0])
    results = _collect_keyword_projects(
        page=page,
        keyword="k",
        settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
        seen_keys=set(),
        include_documents=False,
    )
    assert opened == [0]  # definitive: no retry
    assert results == []
    assert len(restore_calls) == 1  # single terminal restore


def _f3_run_collect_terminal(monkeypatch, reason, *, diagnostics_dir=None):
    page = _f3_single_row_page()
    page.screenshot = lambda full_page=False, timeout=None: b"PNG"

    def fake_open(*, outcome_sink=None, **kwargs):
        if outcome_sink is not None:
            outcome_sink.reason = reason
        return None

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project", fake_open
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results", lambda *a, **k: None
    )
    _f3_seq_resolver(monkeypatch, [0])
    events: list[dict] = []
    token = _LIVE_PROGRESS_CALLBACK.set(events.append)
    try:
        results = _collect_keyword_projects(
            page=page,
            keyword="k",
            settings=BrowserDiscoverySettings(
                max_pages_per_keyword=1, diagnostics_dir=diagnostics_dir
            ),
            seen_keys=set(),
            include_documents=False,
        )
    finally:
        _LIVE_PROGRESS_CALLBACK.reset(token)
    return results, events


def test_collect_emits_terminal_anomaly_stage_once_for_rejection(monkeypatch) -> None:
    _results, events = _f3_run_collect_terminal(
        monkeypatch, ProjectDetailReason.REJECTION_PAGE
    )
    stages = [event["stage"] for event in events]
    assert stages.count("project_detail_invalid") == 1


def test_collect_emits_terminal_anomaly_stage_once_for_missing(monkeypatch) -> None:
    _results, events = _f3_run_collect_terminal(
        monkeypatch, ProjectDetailReason.MISSING_REQUIRED_FIELDS
    )
    stages = [event["stage"] for event in events]
    assert stages.count("project_detail_missing_required_fields") == 1


def test_collect_no_anomaly_stage_when_transient_recovers(monkeypatch) -> None:
    page = _f3_single_row_page()
    attempts: list[int] = []

    def fake_open(*, source_status_text, outcome_sink=None, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            if outcome_sink is not None:
                outcome_sink.reason = ProjectDetailReason.NAVIGATION_FAILURE
            return None
        if outcome_sink is not None:
            outcome_sink.reason = ProjectDetailReason.VALID
        return {
            "project_name": "โครงการ A",
            "project_number": "EGP-A",
            "source_status_text": source_status_text,
        }

    monkeypatch.setattr(
        "egp_worker.browser_discovery.open_and_extract_project", fake_open
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._return_to_results", lambda *a, **k: None
    )
    _f3_seq_resolver(monkeypatch, [0, 0])
    events: list[dict] = []
    token = _LIVE_PROGRESS_CALLBACK.set(events.append)
    try:
        results = _collect_keyword_projects(
            page=page,
            keyword="k",
            settings=BrowserDiscoverySettings(max_pages_per_keyword=1),
            seen_keys=set(),
            include_documents=False,
        )
    finally:
        _LIVE_PROGRESS_CALLBACK.reset(token)
    stages = {event["stage"] for event in events}
    assert "project_detail_invalid" not in stages
    assert "project_detail_missing_required_fields" not in stages
    assert len(results) == 1


def test_collect_captures_one_diagnostic_on_terminal_anomaly(
    monkeypatch, tmp_path
) -> None:
    results, events = _f3_run_collect_terminal(
        monkeypatch, ProjectDetailReason.REJECTION_PAGE, diagnostics_dir=tmp_path
    )
    assert results == []
    assert len(list(tmp_path.glob("*.png"))) == 1
    assert len(list(tmp_path.glob("*.json"))) == 1
    diag_events = [event for event in events if event["stage"] == "browser_diagnostic"]
    assert len(diag_events) == 1
    assert diag_events[0].get("diagnostic") == "captured"


def test_crawl_live_discovery_keyword_no_results_recovers_within_budget(
    monkeypatch,
) -> None:
    # F3: a NEW keyword whose first search returns no results must consume the
    # recovery budget before `keyword_no_results` is terminal (Codex-A2 fix).
    settings = BrowserDiscoverySettings(search_page_recovery_retries=1)
    page = FakeSearchPage()
    browser = SimpleNamespace(close=lambda: None)
    playwright = SimpleNamespace(stop=lambda: None)
    chrome = SimpleNamespace()
    monkeypatch.setattr(
        "egp_worker.browser_discovery.launch_real_chrome",
        lambda settings, **kwargs: chrome,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.sync_playwright",
        lambda: SimpleNamespace(start=lambda: playwright),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.connect_playwright_to_chrome",
        lambda pw, settings: (browser, page),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare", lambda *args, **kwargs: True
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._wait_for_search_controls_ready",
        lambda *args, **kwargs: True,
    )
    search_calls: list[str] = []
    monkeypatch.setattr(
        "egp_worker.browser_discovery.search_keyword",
        lambda page, keyword, settings: search_calls.append(keyword),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.clear_search", lambda page, settings: None
    )
    no_results_states = iter([True, False])
    monkeypatch.setattr(
        "egp_worker.browser_discovery.is_no_results_page",
        lambda page: next(no_results_states, False),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.restore_results_page",
        lambda page, keyword, target_page_num, settings: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.safe_shutdown", lambda **kwargs: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._collect_keyword_projects",
        lambda **kwargs: [{"project_name": "Recovered", "project_number": "6901"}],
    )
    events: list[dict[str, object]] = []
    discovered = crawl_live_discovery(
        keyword="ที่ปรึกษา",
        settings=settings,
        include_documents=False,
        progress_callback=events.append,
    )
    assert discovered == [{"project_name": "Recovered", "project_number": "6901"}]
    stages = [event["stage"] for event in events]
    assert "keyword_no_results_recovery" in stages
    assert "keyword_no_results" not in stages
    assert search_calls.count("ที่ปรึกษา") == 2  # initial + one budgeted recovery


def test_crawl_live_discovery_emits_typed_success_for_legitimate_initial_no_results(
    monkeypatch,
) -> None:
    settings = BrowserDiscoverySettings(search_page_recovery_retries=0)
    page = FakeSearchPage()
    browser = SimpleNamespace(close=lambda: None)
    playwright = SimpleNamespace(stop=lambda: None)
    chrome = SimpleNamespace()
    monkeypatch.setattr(
        "egp_worker.browser_discovery.launch_real_chrome",
        lambda settings, **kwargs: chrome,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.sync_playwright",
        lambda: SimpleNamespace(start=lambda: playwright),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.connect_playwright_to_chrome",
        lambda pw, settings: (browser, page),
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.wait_for_cloudflare_or_operator",
        lambda *args, **kwargs: True,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.search_keyword", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.is_no_results_page", lambda page: True
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.capture_keyword_diagnostic",
        lambda *args, **kwargs: {"status": "captured"},
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.log_results_debug_snapshot",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery.safe_shutdown", lambda **kwargs: None
    )
    monkeypatch.setattr(
        "egp_worker.browser_discovery._logged_sleep", lambda *args, **kwargs: None
    )
    events: list[dict[str, object]] = []

    discovered = crawl_live_discovery(
        keyword="คำค้นที่ไม่มีผลลัพธ์",
        settings=settings,
        include_documents=False,
        progress_callback=events.append,
    )

    assert discovered == []
    assert events[0]["stage"] == "browser_session_started"
    summary = next(
        event for event in events if event["stage"] == "keyword_scan_summary"
    )
    assert summary["outcome"] == "ok"
    assert summary["reason_code"] == "keyword_no_results"
    assert summary["pages_scanned"] == 0
    assert summary["page_sequence"] == []
    assert summary["pagination_outcome"] == "keyword_no_results"
    assert summary["max_pages_per_keyword"] == settings.max_pages_per_keyword


def test_collect_no_diagnostic_for_out_of_scope_terminal(monkeypatch, tmp_path) -> None:
    # QCHECK T1-LOW1 fix: a deliberate out-of-scope skip is NOT an anomaly, so even
    # with diagnostics configured it neither emits an anomaly stage nor captures.
    results, events = _f3_run_collect_terminal(
        monkeypatch, ProjectDetailReason.OUT_OF_SCOPE_STAGE, diagnostics_dir=tmp_path
    )
    assert results == []
    assert list(tmp_path.glob("*")) == []
    assert [event for event in events if event["stage"] == "browser_diagnostic"] == []
