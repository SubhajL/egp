"""TDD acceptance suite (T12..T23) for PR-C4 usable search readiness,
unambiguous procurement control association, submission provenance, unified
physical pagination, worker caller wiring, and real-Chromium offline entry/fence.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

import pytest

from egp_shared_types.enums import DiscoveryPaginationOutcome
from egp_worker import browser_close_check as close_check
from egp_worker import browser_discovery as bd
from egp_worker import browser_site_state as site_state

REPO_ROOT = Path(__file__).resolve().parents[2]

_ALLOWED_MAIN_HOST = "www.gprocurement.go.th"
_ALLOWED_SEARCH_HOST = "process5.gprocurement.go.th"
_DISALLOWED_HOST = "evil.example.test"


# ---------------------------------------------------------------------------
# Lightweight DOM fakes for deterministic unit tests (T12..T21, T23)
# ---------------------------------------------------------------------------


class _StubElement:
    def __init__(
        self,
        *,
        text: str = "",
        visible: bool = True,
        disabled: bool = False,
        readonly: bool = False,
        aria_disabled: str | None = None,
        fieldset_disabled: bool = False,
        in_header_nav: bool = False,
        value: str = "",
        form_id: str = "procurement-form",
        on_click=None,
        eval_error: Exception | None = None,
        visible_error: Exception | None = None,
    ) -> None:
        self._text = text
        self._visible = visible
        self._disabled = disabled
        self._readonly = readonly
        self._aria_disabled = aria_disabled
        self._fieldset_disabled = fieldset_disabled
        self._in_header_nav = in_header_nav
        self._value = value
        self.form_id = form_id
        self._on_click = on_click
        self._eval_error = eval_error
        self._visible_error = visible_error
        self.clicks = 0
        self.fill_values: list[str] = []

    def inner_text(self) -> str:
        return self._text

    def is_visible(self) -> bool:
        if self._visible_error is not None:
            raise self._visible_error
        return self._visible

    def get_attribute(self, name: str) -> str | None:
        if name == "disabled":
            return "" if self._disabled else None
        if name == "readonly":
            return "" if self._readonly else None
        if name == "aria-disabled":
            return self._aria_disabled
        return None

    def input_value(self) -> str:
        return self._value

    def click(self, timeout: int | None = None) -> None:
        self.clicks += 1
        if self._on_click is not None:
            self._on_click()

    def fill(self, value: str) -> None:
        self._value = value
        self.fill_values.append(value)

    def evaluate(self, script: str, *args):
        if self._eval_error is not None:
            raise self._eval_error
        if "fieldset" in script.lower() or "readonly" in script.lower():
            return {
                "visible": self._visible,
                "disabled": self._disabled or self._fieldset_disabled,
                "readonly": self._readonly,
                "ariaDisabled": self._aria_disabled == "true",
                "inHeaderNav": self._in_header_nav,
                "formId": self.form_id,
                "value": self._value,
            }
        if "ariaDisabled" in script:
            return {
                "ariaDisabled": self._aria_disabled,
                "disabled": self._disabled,
                "className": "disabled" if self._disabled else "",
            }
        if "el.value" in script:
            return self._value
        return None


class _StubRow:
    def __init__(self, cells: list[str], *, cell_error: bool = False) -> None:
        self._cells = cells
        self._cell_error = cell_error

    def query_selector_all(self, selector: str):
        if self._cell_error:
            raise RuntimeError("detached row")
        if selector == "td":
            return [_StubElement(text=c) for c in self._cells]
        return []

    def inner_text(self) -> str:
        return " ".join(self._cells)


class _StubTable:
    def __init__(
        self,
        headers: list[str],
        rows: list[_StubRow],
        *,
        visible: bool = True,
        raw_text: str | None = None,
    ) -> None:
        self._headers = headers
        self._rows = rows
        self._visible = visible
        self._raw_text = raw_text

    def is_visible(self) -> bool:
        return self._visible

    def query_selector_all(self, selector: str):
        if "th" in selector:
            return [_StubElement(text=h) for h in self._headers]
        if selector == "tbody tr":
            return list(self._rows)
        return []

    def inner_text(self) -> str:
        if self._raw_text is not None:
            return self._raw_text
        return (
            " ".join(self._headers) + " " + " ".join(r.inner_text() for r in self._rows)
        )


_STANDARD_HEADERS = [
    "ลำดับ",
    "หน่วยงาน",
    "หน่วยจัดซื้อ",
    "ชื่อโครงการ",
    "วงเงินงบประมาณ (บาท)",
    "สถานะโครงการ",
    "ดูข้อมูล",
]


def _make_row(
    idx: str = "1",
    org: str = "กรมบัญชีกลาง",
    unit: str = "กองพัสดุ",
    name: str = "โครงการวิเคราะห์ข้อมูลกลาง 69010000001",
    budget: str = "1,000,000.00",
    status: str = "หนังสือเชิญชวน/ประกาศเชิญชวน",
    view: str = "ดูข้อมูล",
) -> _StubRow:
    return _StubRow([idx, org, unit, name, budget, status, view])


# ---------------------------------------------------------------------------
# T12: Stage-aware readiness, blank shell, challenge, toast & false-positive guard
# ---------------------------------------------------------------------------


def test_t12_site_state_and_cloudflare_distinguish_causes_without_false_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bd, "_logged_sleep", lambda *a, **k: None)

    # 1. Legitimate procurement table mentioning "Cloudflare" and "Turnstile" MUST NOT trigger challenge
    legit_table = _StubTable(
        _STANDARD_HEADERS,
        [_make_row(name="จัดซื้อระบบป้องกัน Cloudflare Turnstile WAF 69010000099")],
    )
    legit_page = SimpleNamespace(
        url=bd.SEARCH_URL,
        query_selector=lambda sel: None,
        query_selector_all=lambda sel: [legit_table] if sel == "table" else [],
        inner_text=lambda sel="body": "จัดซื้อระบบป้องกัน Cloudflare Turnstile WAF",
        evaluate=lambda script, *a: False if "ระบบเกิดข้อผิดพลาด" in script else False,
    )
    assert bd.cloudflare_verification_required(legit_page) is False

    # 2. Visible .cf-turnstile widget MUST trigger challenge and fail wait_for_cloudflare
    turnstile_el = _StubElement(visible=True)
    cf_page = SimpleNamespace(
        url=bd.SEARCH_URL,
        query_selector=lambda sel: turnstile_el if ".cf-turnstile" in sel else None,
        query_selector_all=lambda sel: [],
        inner_text=lambda sel="body": "Verify you are human",
        evaluate=lambda script, *a: False,
    )
    assert bd.cloudflare_verification_required(cf_page) is True
    assert bd.wait_for_cloudflare(cf_page, timeout_ms=10, reload_retries=0) is False
    with pytest.raises(bd.SearchPageStateError) as cf_exc:
        bd.ensure_search_page_ready(
            cf_page,
            bd.BrowserDiscoverySettings(
                cloudflare_timeout_ms=10,
                cloudflare_reload_retries=0,
                cloudflare_operator_wait_timeout_ms=0,
            ),
        )
    assert cf_exc.value.reason == bd.SearchFailureReason.CLOUDFLARE_CHALLENGE

    # 3. [name='cf-turnstile-response'] on challenge page triggers challenge
    resp_input = _StubElement(visible=False)
    cf_resp_page = SimpleNamespace(
        url=bd.SEARCH_URL,
        query_selector=lambda sel: (
            resp_input if "cf-turnstile-response" in sel else None
        ),
        query_selector_all=lambda sel: [],
        inner_text=lambda sel="body": "Just a moment...",
        evaluate=lambda script, *a: False,
    )
    assert bd.cloudflare_verification_required(cf_resp_page) is True

    # 4. Blank / loading SPA shell fails wait_for_cloudflare & reports BLANK_SHELL
    blank_page = SimpleNamespace(
        url=bd.MAIN_PAGE_URL,
        query_selector=lambda sel: None,
        query_selector_all=lambda sel: [],
        inner_text=lambda sel="body": "กำลังโหลด...",
        evaluate=lambda script, *a: (
            False
            if "ระบบเกิดข้อผิดพลาด" in script
            else (
                True
                if "blank" in script.lower() or "loading" in script.lower()
                else False
            )
        ),
    )
    assert site_state.probe_blank_spa_shell(blank_page) is True
    assert bd.wait_for_cloudflare(blank_page, timeout_ms=10, reload_retries=0) is False
    with pytest.raises(bd.SearchPageStateError) as blank_exc:
        bd.ensure_search_page_ready(
            blank_page,
            bd.BrowserDiscoverySettings(
                cloudflare_timeout_ms=10,
                cloudflare_reload_retries=0,
                cloudflare_operator_wait_timeout_ms=0,
            ),
        )
    assert blank_exc.value.reason == bd.SearchFailureReason.BLANK_SHELL

    # 5. DOM probe exception returns None (not False!) and raises DOM_PROBE_FAILED
    def _boom(*args, **kwargs):
        raise RuntimeError("execution context gone")

    probe_err_page = SimpleNamespace(
        url=bd.MAIN_PAGE_URL,
        query_selector=lambda sel: None,
        query_selector_all=lambda sel: [],
        inner_text=_boom,
        evaluate=_boom,
    )
    assert site_state.probe_site_error_toast(probe_err_page) is None
    assert site_state.probe_blank_spa_shell(probe_err_page) is None
    assert site_state.probe_landing_page_ready(probe_err_page) is None
    with pytest.raises(bd.SearchPageStateError) as probe_exc:
        bd.ensure_search_page_ready(
            probe_err_page,
            bd.BrowserDiscoverySettings(
                cloudflare_timeout_ms=10,
                cloudflare_reload_retries=0,
                cloudflare_operator_wait_timeout_ms=0,
            ),
        )
    assert probe_exc.value.reason == bd.SearchFailureReason.DOM_PROBE_FAILED

    # 6. Site-error toast fails readiness with SITE_ERROR_TOAST
    toast_page = SimpleNamespace(
        url=bd.SEARCH_URL,
        query_selector=lambda sel: None,
        query_selector_all=lambda sel: [],
        inner_text=lambda sel="body": "ระบบเกิดข้อผิดพลาด กรุณาตรวจสอบ",
        evaluate=lambda script, *a: True if "ระบบเกิดข้อผิดพลาด" in script else False,
    )
    assert site_state.probe_site_error_toast(toast_page) is True
    with pytest.raises(bd.SearchPageStateError) as toast_exc:
        bd.ensure_search_page_ready(
            toast_page,
            bd.BrowserDiscoverySettings(
                cloudflare_timeout_ms=10,
                cloudflare_reload_retries=0,
                cloudflare_operator_wait_timeout_ms=0,
            ),
        )
    assert toast_exc.value.reason == bd.SearchFailureReason.SITE_ERROR_TOAST

    # 7. URL allowlist rejects backslash / %2f / %23 / %40 delimiter smuggling & unsafe schemes
    for bad_url in (
        "http://evil.example.test\\.gprocurement.go.th/steal",
        "https://evil.example.test\\.gprocurement.go.th/steal",
        "http://evil.example.test%2f.gprocurement.go.th/",
        "http://evil.example.test%23.gprocurement.go.th/",
        "http://evil.example.test%40.gprocurement.go.th/",
        "file:///etc/passwd",
        "data:text/html,<h1>x</h1>",
        "chrome-error://chromewebdata/",
    ):
        assert bd.is_allowed_egp_navigation_url(bad_url) is False
        disallowed_page = SimpleNamespace(
            url=bad_url,
            query_selector=lambda sel: None,
            query_selector_all=lambda sel: [],
            inner_text=lambda sel="body": "",
            evaluate=lambda script, *a: False,
        )
        with pytest.raises(bd.SearchPageStateError) as bad_exc:
            bd.ensure_search_page_ready(
                disallowed_page,
                bd.BrowserDiscoverySettings(
                    cloudflare_timeout_ms=10,
                    cloudflare_reload_retries=0,
                    cloudflare_operator_wait_timeout_ms=0,
                ),
            )
        assert bad_exc.value.reason == bd.SearchFailureReason.DISALLOWED_NAVIGATION_HOST

    # 8. wait_for_cloudflare NEVER calls page.reload() on a disallowed URL
    reload_called = False
    evil_reload_page = SimpleNamespace(
        url="https://evil.example.test/phish",
        query_selector=lambda sel: None,
        query_selector_all=lambda sel: [],
        inner_text=lambda sel="body": "",
        evaluate=lambda script, *a: False,
        reload=lambda **k: (_ for _ in ()).throw(
            AssertionError("must not reload disallowed URL")
        ),
    )
    assert (
        bd.wait_for_cloudflare(evil_reload_page, timeout_ms=0, reload_retries=1)
        is False
    )
    assert reload_called is False

    # 9. wait_for_cloudflare on SEARCH_URL with disabled button must NOT short-circuit via landing check
    reloaded = {"count": 0}
    disabled_btn = _StubElement(text="ค้นหา", disabled=True)
    enabled_btn = _StubElement(text="ค้นหา", disabled=False)
    inp = _StubElement(value="")
    enabled_btn.evaluate_handle = lambda script: SimpleNamespace(as_element=lambda: inp)
    disabled_btn.evaluate_handle = lambda script: SimpleNamespace(
        as_element=lambda: inp
    )

    class _DisabledSearchPage:
        url = bd.SEARCH_URL

        def query_selector(self, sel: str):
            if "button:has-text('ค้นหา')" in sel:
                return enabled_btn if reloaded["count"] > 0 else disabled_btn
            return None

        def query_selector_all(self, sel: str):
            if "button:has-text('ค้นหา')" in sel:
                return [enabled_btn if reloaded["count"] > 0 else disabled_btn]
            return []

        def inner_text(self, sel="body") -> str:
            return "ค้นหาประกาศจัดซื้อจัดจ้าง กรมบัญชีกลาง"

        def evaluate(self, script: str, *args):
            if "ระบบเกิดข้อผิดพลาด" in script:
                return False
            if "loadingOnly" in script:
                return False
            return True  # landing-ready JS would return True if mistakenly consulted!

        def reload(self, **kwargs):
            reloaded["count"] += 1

    assert (
        bd.wait_for_cloudflare(_DisabledSearchPage(), timeout_ms=10, reload_retries=0)
        is False
    )
    reloaded["count"] = 0
    assert (
        bd.wait_for_cloudflare(_DisabledSearchPage(), timeout_ms=10, reload_retries=1)
        is True
    )
    assert reloaded["count"] == 1


# ---------------------------------------------------------------------------
# T13 & T14: Unambiguous procurement controls & associated submission
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "btn_kwargs,input_kwargs",
    [
        ({"visible": False}, {}),
        ({"disabled": True}, {}),
        ({"aria_disabled": "true"}, {}),
        ({"fieldset_disabled": True}, {}),
        ({}, {"visible": False}),
        ({}, {"disabled": True}),
        ({}, {"readonly": True}),
        ({}, {"aria_disabled": "true"}),
        ({}, {"fieldset_disabled": True}),
        ({"in_header_nav": True}, {"in_header_nav": True}),
    ],
)
def test_t13_search_controls_ready_rejects_unusable_controls_without_blocking_wait(
    btn_kwargs: dict[str, object],
    input_kwargs: dict[str, object],
) -> None:
    btn = _StubElement(text="ค้นหา", **btn_kwargs)
    inp = _StubElement(**input_kwargs)
    wait_called = False

    def _forbid_wait(*args, **kwargs):
        nonlocal wait_called
        wait_called = True
        raise AssertionError("blocking wait_for_selector must not be called")

    class _ControlPage:
        url = bd.SEARCH_URL

        def query_selector(self, selector: str):
            if "button:has-text('ค้นหา')" in selector:
                return btn
            return None

        def query_selector_all(self, selector: str):
            if "button:has-text('ค้นหา')" in selector:
                return [btn]
            if "input" in selector:
                return [inp]
            return []

        def wait_for_selector(self, *args, **kwargs):
            return _forbid_wait(*args, **kwargs)

        def inner_text(self, sel="body") -> str:
            return "ค้นหาประกาศจัดซื้อจัดจ้าง"

        def evaluate(self, script: str, *args):
            if "ระบบเกิดข้อผิดพลาด" in script:
                return False
            return False

    page = _ControlPage()
    assert bd._search_controls_ready(page) is False
    assert wait_called is False


def test_t14_two_search_forms_submits_only_procurement_form_never_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    header_submits = 0
    proc_submits = 0

    def _inc_header():
        nonlocal header_submits
        header_submits += 1

    def _inc_proc():
        nonlocal proc_submits
        proc_submits += 1

    header_btn = _StubElement(
        text="ค้นหา",
        in_header_nav=True,
        form_id="site-header-search",
        on_click=_inc_header,
    )
    proc_btn = _StubElement(
        text="ค้นหา",
        in_header_nav=False,
        form_id="procurement-search",
        on_click=_inc_proc,
    )
    header_inp = _StubElement(in_header_nav=True, form_id="site-header-search")
    proc_inp = _StubElement(in_header_nav=False, form_id="procurement-search")

    def _attach_form_lookup(btn, inp):
        def _eval_handle(script: str):
            return SimpleNamespace(as_element=lambda: inp)

        btn.evaluate_handle = _eval_handle

    _attach_form_lookup(header_btn, header_inp)
    _attach_form_lookup(proc_btn, proc_inp)

    table = _StubTable(
        _STANDARD_HEADERS, [_make_row(name="ผลลัพธ์โครงการใหม่ 69010000111")]
    )

    class _DualFormPage:
        url = bd.SEARCH_URL

        def query_selector(self, selector: str):
            if "button:has-text('ค้นหา')" in selector:
                return header_btn
            return None

        def query_selector_all(self, selector: str):
            if "button:has-text('ค้นหา')" in selector:
                return [header_btn, proc_btn]
            if selector == "table":
                return [table] if proc_submits > 0 else []
            return []

        def inner_text(self, sel="body") -> str:
            return "ค้นหาประกาศจัดซื้อจัดจ้าง"

        def evaluate(self, script: str, *args):
            if "ระบบเกิดข้อผิดพลาด" in script:
                return False
            if "document.querySelectorAll('button')" in script:
                # If legacy global JS fallback runs, it would click header_btn!
                _inc_header()
                return True
            return False

    monkeypatch.setattr(bd, "_logged_sleep", lambda *a, **k: None)
    monkeypatch.setattr(bd, "SEARCH_CONTROLS_STABLE_SECONDS", 0.0)
    page = _DualFormPage()
    controls = bd.resolve_procurement_search_controls(page)
    assert controls is not None
    assert controls.search_btn is proc_btn
    assert controls.search_input is proc_inp

    bd.search_keyword(
        page,
        "วิเคราะห์ข้อมูล",
        bd.BrowserDiscoverySettings(
            nav_timeout_ms=500,
            cloudflare_timeout_ms=500,
            cloudflare_reload_retries=0,
            search_page_recovery_retries=0,
        ),
    )

    assert header_submits == 0
    assert proc_submits == 1
    assert header_inp.fill_values == []
    assert proc_inp.fill_values == ["", "วิเคราะห์ข้อมูล"]


# ---------------------------------------------------------------------------
# T15, T16, T17: Stale results rejection, same-scope retry, stable empty
# ---------------------------------------------------------------------------


def test_t15_stale_previous_scope_rows_rejected_even_when_title_contains_new_keyword(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C2: Row-title keyword substring matching MUST NEVER prove result freshness."""
    proc_btn = _StubElement(text="ค้นหา", form_id="procurement-search")
    proc_inp = _StubElement(value="คำค้นเก่า", form_id="procurement-search")
    proc_btn.evaluate_handle = lambda script: SimpleNamespace(
        as_element=lambda: proc_inp
    )

    # Table never changes after submit, even though row title happens to contain "แพลตฟอร์ม"
    stale_table = _StubTable(
        _STANDARD_HEADERS,
        [_make_row(name="ประกวดราคาจ้างทำแพลตฟอร์มเก่า 69010000201")],
    )

    class _StalePage:
        url = bd.SEARCH_URL

        def query_selector(self, selector: str):
            if "button:has-text('ค้นหา')" in selector:
                return proc_btn
            if "active" in selector:
                return _StubElement(text="1")
            return None

        def query_selector_all(self, selector: str):
            if "button:has-text('ค้นหา')" in selector:
                return [proc_btn]
            if selector == "table":
                return [stale_table]
            return []

        def inner_text(self, sel="body") -> str:
            return "ค้นหาประกาศจัดซื้อจัดจ้าง จำนวนโครงการที่พบ : 1"

        def evaluate(self, script: str, *args):
            return False

    monkeypatch.setattr(bd, "_logged_sleep", lambda *a, **k: None)
    monkeypatch.setattr(bd, "SEARCH_CONTROLS_STABLE_SECONDS", 0.0)
    monkeypatch.setattr(bd, "_goto_with_recovery", lambda *a, **k: None)
    now = [0.0]
    monkeypatch.setattr(
        bd.time, "monotonic", lambda: now.__setitem__(0, now[0] + 0.5) or now[0]
    )

    # Default search_page_recovery_retries=1 MUST STILL reject stale rows when reloaded page
    # keeps showing pre-submit rows and the second submit also fails to refresh!
    with pytest.raises(bd.SearchPageStateError) as exc_info:
        bd.search_keyword(
            _StalePage(),
            "แพลตฟอร์ม",
            bd.BrowserDiscoverySettings(
                nav_timeout_ms=1_500,
                cloudflare_timeout_ms=1_500,
                cloudflare_reload_retries=0,
                search_page_recovery_retries=1,
            ),
        )
    assert exc_info.value.reason == bd.SearchFailureReason.STALE_RESULTS

    # Detail page with ONLY a site-header Search button triggers clean-page recovery!
    header_only_btn = _StubElement(text="ค้นหา", in_header_nav=True, form_id="header")
    real_proc_btn = _StubElement(text="ค้นหา", in_header_nav=False, form_id="proc")
    real_proc_inp = _StubElement(value="", form_id="proc")
    real_proc_btn.evaluate_handle = lambda s: SimpleNamespace(
        as_element=lambda: real_proc_inp
    )
    fresh_table = _StubTable(
        _STANDARD_HEADERS, [_make_row(name="ผลลัพธ์ใหม่ 69010000900")]
    )

    class _DetailHeaderOnlyPage:
        def __init__(self) -> None:
            self.url = "https://process5.gprocurement.go.th/egp-agpc01-web/announcement/detail/1"
            self.gotos: list[str] = []

        def goto(self, url: str, **kwargs):
            self.gotos.append(url)
            self.url = url

        def query_selector(self, sel: str):
            if "button:has-text('ค้นหา')" in sel:
                return real_proc_btn if self.url == bd.SEARCH_URL else header_only_btn
            return None

        def query_selector_all(self, sel: str):
            if "button:has-text('ค้นหา')" in sel:
                return (
                    [real_proc_btn] if self.url == bd.SEARCH_URL else [header_only_btn]
                )
            if (
                sel == "table"
                and self.url == bd.SEARCH_URL
                and real_proc_btn.clicks > 0
            ):
                return [fresh_table]
            return []

        def inner_text(self, sel="body") -> str:
            return "ค้นหาประกาศจัดซื้อจัดจ้าง"

        def evaluate(self, script: str, *args):
            return False

    monkeypatch.undo()
    monkeypatch.setattr(bd, "_logged_sleep", lambda *a, **k: None)
    monkeypatch.setattr(bd, "SEARCH_CONTROLS_STABLE_SECONDS", 0.0)
    detail_page = _DetailHeaderOnlyPage()
    recovered = bd.search_keyword(
        detail_page,
        "วิเคราะห์ข้อมูล",
        bd.BrowserDiscoverySettings(
            nav_timeout_ms=1_500,
            cloudflare_timeout_ms=1_500,
            cloudflare_reload_retries=0,
            search_page_recovery_retries=1,
        ),
    )
    assert recovered.state == "rows"
    assert detail_page.gotos == [bd.SEARCH_URL]


def test_t16_same_scope_retry_accepts_identical_rows_and_fill_mismatch_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc_btn = _StubElement(text="ค้นหา", form_id="procurement-search")
    # Pre-filled with the SAME keyword -> verified same-scope retry!
    proc_inp = _StubElement(value="คำค้นเดียวกัน", form_id="procurement-search")
    proc_btn.evaluate_handle = lambda script: SimpleNamespace(
        as_element=lambda: proc_inp
    )

    # Row title deliberately OMITS the keyword!
    table = _StubTable(
        _STANDARD_HEADERS,
        [_make_row(name="โครงการจัดซื้ออุปกรณ์ทั่วไป 69010000301")],
    )

    class _SameScopePage:
        url = bd.SEARCH_URL

        def query_selector(self, selector: str):
            if "button:has-text('ค้นหา')" in selector:
                return proc_btn
            if "active" in selector:
                return _StubElement(text="1")
            return None

        def query_selector_all(self, selector: str):
            if "button:has-text('ค้นหา')" in selector:
                return [proc_btn]
            if selector == "table":
                return [table]
            return []

        def inner_text(self, sel="body") -> str:
            return "ค้นหาประกาศจัดซื้อจัดจ้าง จำนวนโครงการที่พบ : 1"

        def evaluate(self, script: str, *args):
            return False

    monkeypatch.setattr(bd, "_logged_sleep", lambda *a, **k: None)
    monkeypatch.setattr(bd, "SEARCH_CONTROLS_STABLE_SECONDS", 0.0)

    verified = bd.search_keyword(
        _SameScopePage(),
        "คำค้นเดียวกัน",
        bd.BrowserDiscoverySettings(
            nav_timeout_ms=1_000,
            cloudflare_timeout_ms=1_000,
            cloudflare_reload_retries=0,
            search_page_recovery_retries=0,
        ),
    )
    assert verified.state == "rows"
    assert len(verified.snapshot.rows) == 1
    assert verified.submission_evidence is not None
    assert verified.submission_evidence.same_scope_retry is True

    # Failed input fill (input drops value) -> SCOPE_MISMATCH
    broken_inp = _StubElement(value="", form_id="procurement-search")
    broken_inp.fill = lambda value: None  # ignores fill!
    proc_btn.evaluate_handle = lambda script: SimpleNamespace(
        as_element=lambda: broken_inp
    )
    with pytest.raises(bd.SearchPageStateError) as mismatch_exc:
        bd.search_keyword(
            _SameScopePage(),
            "คำค้นใหม่",
            bd.BrowserDiscoverySettings(
                nav_timeout_ms=1_000,
                cloudflare_timeout_ms=1_000,
                cloudflare_reload_retries=0,
                search_page_recovery_retries=0,
            ),
        )
    assert mismatch_exc.value.reason == bd.SearchFailureReason.SCOPE_MISMATCH


def test_t17_wait_for_usable_results_stable_empty_vs_contradictory_found_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bd, "_logged_sleep", lambda *a, **k: None)
    proc_btn = _StubElement(text="ค้นหา", form_id="procurement-search")
    proc_inp = _StubElement(value="ไม่มีโครงการ", form_id="procurement-search")
    proc_btn.evaluate_handle = lambda script: SimpleNamespace(
        as_element=lambda: proc_inp
    )

    empty_table = _StubTable(
        _STANDARD_HEADERS,
        [_StubRow(["ไม่พบข้อมูล"])],
        raw_text="ลำดับ หน่วยงาน หน่วยจัดซื้อ ชื่อโครงการ วงเงินงบประมาณ สถานะโครงการ ดูข้อมูล ไม่พบข้อมูล",
    )

    # (a) Contradictory positive found count prevents accepting empty!
    contradictory_page = SimpleNamespace(
        url=bd.SEARCH_URL,
        query_selector=lambda sel: (
            proc_btn if "button:has-text('ค้นหา')" in sel else None
        ),
        query_selector_all=lambda sel: (
            [proc_btn]
            if "button:has-text('ค้นหา')" in sel
            else ([empty_table] if sel == "table" else [])
        ),
        inner_text=lambda sel="body": "จำนวนโครงการที่พบ : 12",
        evaluate=lambda script, *a: False,
    )
    now = [0.0]
    monkeypatch.setattr(
        bd.time, "monotonic", lambda: now.__setitem__(0, now[0] + 0.5) or now[0]
    )
    with pytest.raises(bd.SearchPageStateError) as contra_exc:
        bd.wait_for_usable_results(
            contradictory_page,
            bd.BrowserDiscoverySettings(nav_timeout_ms=2_000),
            expected_scope="ไม่มีโครงการ",
            deadline=now[0] + 2.0,
        )
    assert contra_exc.value.reason == bd.SearchFailureReason.RESULTS_TIMEOUT

    # (b) Stable 3-poll scoped empty with count 0 succeeds cleanly!
    stable_empty_page = SimpleNamespace(
        url=bd.SEARCH_URL,
        query_selector=lambda sel: (
            proc_btn if "button:has-text('ค้นหา')" in sel else None
        ),
        query_selector_all=lambda sel: (
            [proc_btn]
            if "button:has-text('ค้นหา')" in sel
            else ([empty_table] if sel == "table" else [])
        ),
        inner_text=lambda sel="body": "จำนวนโครงการที่พบ : 0",
        evaluate=lambda script, *a: False,
    )
    now[0] = 0.0
    verified = bd.wait_for_usable_results(
        stable_empty_page,
        bd.BrowserDiscoverySettings(nav_timeout_ms=5_000),
        expected_scope="ไม่มีโครงการ",
        submission_evidence=bd.SubmissionEvidence(
            submitted_keyword="ไม่มีโครงการ",
            previous_keyword="",
            same_scope_retry=False,
            had_previous_results=False,
            control_clicked=True,
        ),
        deadline=10.0,
    )
    assert verified.state == "no_results"
    assert verified.snapshot.rows == ()

    # (c) Wiped input (observed_keyword == "" while bound controls present) -> SCOPE_MISMATCH!
    wiped_inp = _StubElement(value="", form_id="procurement-search")
    wiped_btn = _StubElement(text="ค้นหา", form_id="procurement-search")
    wiped_btn.evaluate_handle = lambda script: SimpleNamespace(
        as_element=lambda: wiped_inp
    )
    wiped_page = SimpleNamespace(
        url=bd.SEARCH_URL,
        query_selector=lambda sel: (
            wiped_btn if "button:has-text('ค้นหา')" in sel else None
        ),
        query_selector_all=lambda sel: (
            [wiped_btn]
            if "button:has-text('ค้นหา')" in sel
            else ([empty_table] if sel == "table" else [])
        ),
        inner_text=lambda sel="body": "จำนวนโครงการที่พบ : 0",
        evaluate=lambda script, *a: False,
    )
    now[0] = 0.0
    with pytest.raises(bd.SearchPageStateError) as wiped_exc:
        bd.wait_for_usable_results(
            wiped_page,
            bd.BrowserDiscoverySettings(nav_timeout_ms=2_000),
            expected_scope="ไม่มีโครงการ",
            deadline=2.0,
        )
    assert wiped_exc.value.reason == bd.SearchFailureReason.SCOPE_MISMATCH

    # (d) Active loading spinner overlay over empty table -> BLANK_SHELL, never no_results!
    spinner_page = SimpleNamespace(
        url=bd.SEARCH_URL,
        query_selector=lambda sel: (
            proc_btn if "button:has-text('ค้นหา')" in sel else None
        ),
        query_selector_all=lambda sel: (
            [proc_btn]
            if "button:has-text('ค้นหา')" in sel
            else ([empty_table] if sel == "table" else [])
        ),
        inner_text=lambda sel="body": "จำนวนโครงการที่พบ : 0",
        evaluate=lambda script, *a: True if "loadingOnly" in script else False,
    )
    now[0] = 0.0
    with pytest.raises(bd.SearchPageStateError) as spinner_exc:
        bd.wait_for_usable_results(
            spinner_page,
            bd.BrowserDiscoverySettings(nav_timeout_ms=2_000),
            expected_scope="ไม่มีโครงการ",
            deadline=2.0,
        )
    assert spinner_exc.value.reason == bd.SearchFailureReason.BLANK_SHELL


# ---------------------------------------------------------------------------
# T18: Strict parser readiness (empty <th> preservation, duplicates, reordering)
# ---------------------------------------------------------------------------


def test_t18_strict_parser_preserves_physical_indices_rejects_duplicates_accepts_reorder() -> (
    None
):
    # 1. Leading empty <th> must NOT shift physical column indices!
    shifted_headers = ["", *_STANDARD_HEADERS]
    shifted_row = _StubRow(
        [
            "x",
            "1",
            "กรม",
            "กอง",
            "โครงการทดสอบ",
            "500",
            "หนังสือเชิญชวน/ประกาศเชิญชวน",
            "ดูข้อมูล",
        ]
    )
    shifted_table = _StubTable(shifted_headers, [shifted_row])
    cols = bd.resolve_results_columns(shifted_table)
    assert cols["project_name"] == 4
    assert cols["status"] == 6
    assert cols["view"] == 7

    page = SimpleNamespace(
        url=bd.SEARCH_URL,
        query_selector_all=lambda sel: [shifted_table] if sel == "table" else [],
    )
    parsed = bd.parse_results_page(page)
    assert len(parsed.rows) == 1
    assert parsed.rows[0].project_name == "โครงการทดสอบ"
    assert parsed.rows[0].source_status_text == "หนังสือเชิญชวน/ประกาศเชิญชวน"

    # 2. Duplicate required header rejected
    dup_table = _StubTable(
        [
            "ลำดับ",
            "หน่วยจัดซื้อ",
            "ชื่อโครงการ",
            "ชื่อโครงการ",
            "วงเงินงบประมาณ",
            "สถานะโครงการ",
            "ดูข้อมูล",
        ],
        [],
    )
    with pytest.raises(bd.ResultsColumnsError):
        bd.resolve_results_columns(dup_table)

    # 3. Valid named-column reordering accepted (informational signature drift only)
    reordered_headers = [
        "ลำดับ",
        "สถานะโครงการ",
        "หน่วยจัดซื้อ",
        "ชื่อโครงการ",
        "วงเงินงบประมาณ",
        "ดูข้อมูล",
    ]
    reordered_table = _StubTable(
        reordered_headers,
        [
            _StubRow(
                [
                    "1",
                    "หนังสือเชิญชวน/ประกาศเชิญชวน",
                    "กอง",
                    "โครงการเรียงใหม่",
                    "100",
                    "ดูข้อมูล",
                ]
            )
        ],
    )
    reordered_page = SimpleNamespace(
        url=bd.SEARCH_URL,
        query_selector_all=lambda sel: [reordered_table] if sel == "table" else [],
    )
    reordered_parsed = bd.parse_results_page(reordered_page)
    assert len(reordered_parsed.rows) == 1
    assert reordered_parsed.rows[0].project_name == "โครงการเรียงใหม่"
    assert reordered_parsed.header_signature != bd.EXPECTED_RESULTS_HEADER_SIGNATURE

    # 4. Hidden table ignored by find_results_table
    hidden_table = _StubTable(_STANDARD_HEADERS, [_make_row()], visible=False)
    hidden_page = SimpleNamespace(
        url=bd.SEARCH_URL,
        query_selector_all=lambda sel: [hidden_table] if sel == "table" else [],
    )
    assert bd.find_results_table(hidden_page) is None


# ---------------------------------------------------------------------------
# T19: Pagination physical successor, unreadable control, toast, challenge
# ---------------------------------------------------------------------------


def test_t19_pagination_enforces_exact_successor_and_unreadable_controls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bd, "_logged_sleep", lambda *a, **k: None)
    settings = bd.BrowserDiscoverySettings(
        nav_timeout_ms=1_000, max_pages_per_keyword=5
    )

    # (a) Unreadable Next control raises PAGINATION_CONTROL_UNREADABLE (never absent/disabled=False)
    unreadable_btn = _StubElement(eval_error=RuntimeError("eval exploded"))
    unreadable_page = SimpleNamespace(
        url=bd.SEARCH_URL,
        query_selector=lambda sel: None,
        query_selector_all=lambda sel: (
            [unreadable_btn]
            if sel == bd.NEXT_PAGE_SELECTOR
            else (
                [_StubTable(_STANDARD_HEADERS, [_make_row()])] if sel == "table" else []
            )
        ),
        inner_text=lambda sel="body": "",
        evaluate=lambda script, *a: False,
    )
    with pytest.raises(bd.SearchPageStateError) as unread_exc:
        bd.advance_results_page(unreadable_page, settings, page_num=1)
    assert (
        unread_exc.value.reason == bd.SearchFailureReason.PAGINATION_CONTROL_UNREADABLE
    )

    # (b) Physical jump 1 -> 3 rejected!
    current_state = {"active": "1", "row_name": "โครงการหน้า 1"}

    def _jump_to_3():
        current_state["active"] = "3"
        current_state["row_name"] = "โครงการหน้า 3"

    jump_btn = _StubElement(on_click=_jump_to_3)

    class _JumpPage:
        url = bd.SEARCH_URL

        def query_selector(self, selector: str):
            if "active" in selector:
                return _StubElement(text=current_state["active"])
            return None

        def query_selector_all(self, selector: str):
            if selector == bd.NEXT_PAGE_SELECTOR:
                return [jump_btn]
            if selector == "table":
                return [
                    _StubTable(
                        _STANDARD_HEADERS, [_make_row(name=current_state["row_name"])]
                    )
                ]
            return []

        def inner_text(self, sel="body") -> str:
            return current_state["row_name"]

        def evaluate(self, script: str, *args):
            if "(el) => el.click()" in script and args:
                args[0].click()
                return None
            return False

    now = [0.0]
    monkeypatch.setattr(
        bd.time, "monotonic", lambda: now.__setitem__(0, now[0] + 0.5) or now[0]
    )
    with pytest.raises(bd.SearchPageStateError) as jump_exc:
        bd.advance_results_page(_JumpPage(), settings, page_num=1)
    assert jump_exc.value.reason == bd.SearchFailureReason.PAGINATION_PROGRESS_INVALID

    # (c) 1 -> 1 reordered rows rejected (must NOT claim advanced to page 2)
    reorder_state = {"active": "1", "row_name": "โครงการ A"}

    def _reorder_same_page():
        reorder_state["row_name"] = "โครงการ B (reordered on page 1)"

    reorder_btn = _StubElement(on_click=_reorder_same_page)

    class _ReorderPage(_JumpPage):
        def query_selector(self, selector: str):
            if "active" in selector:
                return _StubElement(text=reorder_state["active"])
            return None

        def query_selector_all(self, selector: str):
            if selector == bd.NEXT_PAGE_SELECTOR:
                return [reorder_btn]
            if selector == "table":
                return [
                    _StubTable(
                        _STANDARD_HEADERS, [_make_row(name=reorder_state["row_name"])]
                    )
                ]
            return []

    now[0] = 0.0
    res_reorder = bd.advance_results_page(_ReorderPage(), settings, page_num=1)
    assert res_reorder.outcome is DiscoveryPaginationOutcome.PAGE_CHANGE_TIMEOUT

    # (d) Vanished results table at cap (page_num == max_pages_per_keyword) MUST raise RESULTS_SCHEMA_MISMATCH!
    vanished_page = SimpleNamespace(
        url=bd.SEARCH_URL,
        query_selector=lambda sel: None,
        query_selector_all=lambda sel: [],
        inner_text=lambda sel="body": "",
        evaluate=lambda script, *a: False,
    )
    with pytest.raises(bd.SearchPageStateError) as vanished_exc:
        bd.advance_results_page(
            vanished_page,
            bd.BrowserDiscoverySettings(max_pages_per_keyword=1),
            page_num=1,
        )
    assert vanished_exc.value.reason == bd.SearchFailureReason.RESULTS_SCHEMA_MISMATCH


# ---------------------------------------------------------------------------
# T20 & T21: Worker callers (discovery, restore, close-check exception precedence)
# ---------------------------------------------------------------------------


def test_t20_crawl_live_discovery_and_clear_search_honor_readiness_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bd, "_logged_sleep", lambda *a, **k: None)

    # clear_search raises SearchPageStateError when fallback navigation fails readiness
    class _ClearPage:
        url = bd.SEARCH_URL

        def wait_for_selector(self, sel: str, timeout: int | None = None):
            raise bd.PlaywrightTimeout("missing clear button")

        def goto(self, url: str, **kwargs):
            return None

        def query_selector(self, sel: str):
            return None

        def query_selector_all(self, sel: str):
            return []

        def inner_text(self, sel="body") -> str:
            return ""

        def evaluate(self, script: str, *args):
            return False

    monkeypatch.setattr(bd, "wait_for_cloudflare_or_operator", lambda *a, **k: False)
    with pytest.raises(bd.SearchPageStateError):
        bd.clear_search(
            _ClearPage(),
            bd.BrowserDiscoverySettings(
                nav_timeout_ms=100,
                cloudflare_timeout_ms=100,
                cloudflare_reload_retries=0,
            ),
        )

    # crawl_live_discovery fails closed if initial readiness fails (does NOT proceed to search!)
    search_called = False
    monkeypatch.setattr(bd, "launch_real_chrome", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(
        bd,
        "sync_playwright",
        lambda: SimpleNamespace(start=lambda: SimpleNamespace(stop=lambda: None)),
    )
    monkeypatch.setattr(
        bd,
        "connect_playwright_to_chrome",
        lambda pw, settings: (SimpleNamespace(close=lambda: None), _ClearPage()),
    )
    monkeypatch.setattr(bd, "safe_shutdown", lambda **k: None)
    monkeypatch.setattr(
        bd,
        "search_keyword",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("must not search after failed readiness")
        ),
    )
    with pytest.raises(bd.SearchPageStateError):
        bd.crawl_live_discovery(
            keyword="วิเคราะห์ข้อมูล",
            settings=bd.BrowserDiscoverySettings(
                nav_timeout_ms=100,
                cloudflare_timeout_ms=100,
                cloudflare_reload_retries=0,
            ),
        )
    assert search_called is False

    # restore_results_page(target_page_num=1) fails closed when search returns no_results
    monkeypatch.setattr(
        bd,
        "search_keyword",
        lambda *a, **k: bd.VerifiedSearchResult(
            state="no_results",
            scope=bd.ObservedSearchScope(observed_keyword="วิเคราะห์ข้อมูล"),
            snapshot=bd.ParsedResultsPage(headers=(), rows=()),
            physical_page=None,
        ),
    )
    with pytest.raises(bd.SearchPageStateError) as restore_empty_exc:
        bd.restore_results_page(
            _ClearPage(), "วิเคราะห์ข้อมูล", 1, bd.BrowserDiscoverySettings()
        )
    assert restore_empty_exc.value.stage == bd.SearchStage.RESTORE.value

    # _return_to_results rejects wiped "" input after main-back and replays search_keyword
    wiped_btn = _StubElement(text="ค้นหา", form_id="proc")
    wiped_inp = _StubElement(value="", form_id="proc")
    wiped_btn.evaluate_handle = lambda s: SimpleNamespace(as_element=lambda: wiped_inp)
    rows_table = _StubTable(_STANDARD_HEADERS, [_make_row()])
    replayed: list[str] = []

    class _WipedBackPage:
        url = bd.SEARCH_URL

        def query_selector(self, sel: str):
            if "button:has-text('ค้นหา')" in sel:
                return wiped_btn
            return None

        def query_selector_all(self, sel: str):
            if "button:has-text('ค้นหา')" in sel:
                return [wiped_btn]
            if sel == "table":
                return [rows_table]
            return []

        def evaluate(self, script: str, *args):
            if "กลับหน้าหลัก" in script:
                return True
            return False

        def go_back(self, **kwargs):
            return None

    def _replay_search(page, keyword, settings, **kwargs):
        replayed.append(keyword)
        wiped_inp._value = keyword
        return bd.VerifiedSearchResult(
            state="rows",
            scope=bd.ObservedSearchScope(
                observed_keyword=keyword, controls_present=True
            ),
            snapshot=bd.parse_results_page(page),
            physical_page=1,
        )

    monkeypatch.setattr(bd, "search_keyword", _replay_search)
    monkeypatch.setattr(
        bd,
        "wait_for_results_ready",
        lambda p, s: bd.VerifiedSearchResult(
            state="rows",
            scope=bd.ObservedSearchScope(observed_keyword="", controls_present=True),
            snapshot=bd.parse_results_page(p),
            physical_page=1,
        ),
    )
    monkeypatch.setattr(bd, "log_results_debug_snapshot", lambda *a, **k: None)
    bd._return_to_results(
        _WipedBackPage(),
        bd.BrowserDiscoverySettings(),
        keyword="วิเคราะห์ข้อมูล",
        target_page_num=1,
    )
    assert replayed == ["วิเคราะห์ข้อมูล"]

    # Deterministic RESULTS_SCHEMA_MISMATCH must NOT be wrapped into BrowserClosedDuringKeyword!
    monkeypatch.setattr(
        bd,
        "open_and_extract_project",
        lambda **k: (_ for _ in ()).throw(
            bd.SearchPageStateError(
                "schema broken",
                reason=bd.SearchFailureReason.RESULTS_SCHEMA_MISMATCH,
                stage=bd.SearchStage.RESULTS,
            )
        ),
    )
    schema_page = SimpleNamespace(
        url=bd.SEARCH_URL,
        query_selector=lambda sel: None,
        query_selector_all=lambda sel: [rows_table] if sel == "table" else [],
        inner_text=lambda sel="body": "",
        evaluate=lambda script, *a: False,
    )
    with pytest.raises(bd.SearchPageStateError) as det_exc:
        bd._collect_keyword_projects(
            page=schema_page,
            keyword="วิเคราะห์ข้อมูล",
            settings=bd.BrowserDiscoverySettings(max_pages_per_keyword=1),
            seen_keys=set(),
            include_documents=False,
        )
    assert det_exc.value.reason == bd.SearchFailureReason.RESULTS_SCHEMA_MISMATCH


def test_t21_close_check_propagates_failures_and_preserves_document_exception_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(close_check, "_logged_sleep", lambda *a, **k: None)

    # (a) Initial readiness failure in crawl_live_close_check raises (never silently returns [])
    monkeypatch.setattr(
        close_check, "launch_real_chrome", lambda *a, **k: SimpleNamespace()
    )
    monkeypatch.setattr(
        close_check,
        "sync_playwright",
        lambda: SimpleNamespace(start=lambda: SimpleNamespace(stop=lambda: None)),
    )
    fake_page = SimpleNamespace(
        url=bd.MAIN_PAGE_URL,
        goto=lambda *a, **k: None,
        query_selector=lambda sel: None,
        query_selector_all=lambda sel: [],
        inner_text=lambda sel="body": "",
        evaluate=lambda script, *a: False,
    )
    monkeypatch.setattr(
        close_check,
        "connect_playwright_to_chrome",
        lambda pw, settings: (SimpleNamespace(close=lambda: None), fake_page),
    )
    monkeypatch.setattr(close_check, "safe_shutdown", lambda **k: None)
    monkeypatch.setattr(bd, "wait_for_cloudflare_or_operator", lambda *a, **k: False)

    with pytest.raises(bd.SearchPageStateError):
        close_check.crawl_live_close_check(
            projects=[{"project_id": "p1", "project_number": "69010000001"}],
            settings=bd.BrowserDiscoverySettings(
                nav_timeout_ms=100,
                cloudflare_timeout_ms=100,
                cloudflare_reload_retries=0,
            ),
        )

    # (b) Document-collection exception precedence preserved even when finally return-nav fails!
    table = _StubTable(_STANDARD_HEADERS, [_make_row()])
    doc_page = SimpleNamespace(
        url=bd.SEARCH_URL,
        query_selector_all=lambda sel: [table] if sel == "table" else [],
        goto=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("return nav failed")),
    )
    monkeypatch.setattr(
        close_check,
        "_open_project_from_results_cell",
        lambda page, cell: True,
    )
    monkeypatch.setattr(
        close_check, "_build_source_page_text", lambda page: "detail page"
    )
    monkeypatch.setattr(
        close_check,
        "collect_downloaded_documents",
        lambda *a, **k: (_ for _ in ()).throw(KeyError("primary_doc_bug")),
    )
    # collect_downloaded_documents catches Exception -> returns failed payload, so test
    # an uncaught BaseException / primary failure inside _project_downloaded_documents_to_payload
    monkeypatch.setattr(
        close_check,
        "_project_downloaded_documents_to_payload",
        lambda *a, **k: (_ for _ in ()).throw(ValueError("primary_payload_failure")),
    )
    with pytest.raises(ValueError, match="primary_payload_failure"):
        close_check._collect_documents_for_observation(
            doc_page,
            project={"project_id": "p1"},
            observation={"project_id": "p1", "source_status_text": "ประกาศเชิญชวน"},
            cells=["0", "1", "2", "3", "4", "5", "view6"],
            settings=bd.BrowserDiscoverySettings(nav_timeout_ms=100),
        )


# ---------------------------------------------------------------------------
# T22: Offline real-Chromium Playwright tests (entry strategies + pre-dispatch fence)
# ---------------------------------------------------------------------------


class _EntryFixtureState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.routes: dict[tuple[str, str], Any] = {}
        self.requests: list[tuple[str, str]] = []

    def reset(self) -> None:
        with self._lock:
            self.routes.clear()
            self.requests.clear()

    def register(self, host: str, path: str, response: Any) -> None:
        with self._lock:
            self.routes[(host.lower(), path)] = response

    def record(self, host: str, path: str) -> None:
        with self._lock:
            self.requests.append((host.lower(), path))

    def requests_for_host(self, host: str) -> list[tuple[str, str]]:
        target = host.lower()
        with self._lock:
            return [(h, p) for h, p in self.requests if h.split(":", 1)[0] == target]

    def resolve(self, host: str, path: str) -> Any | None:
        bare = host.lower().split(":", 1)[0]
        with self._lock:
            return self.routes.get((bare, path)) or self.routes.get(("*", path))


def _start_entry_fixture_server() -> tuple[
    ThreadingHTTPServer, _EntryFixtureState, int
]:
    state = _EntryFixtureState()

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            host = str(self.headers.get("Host") or "")
            state.record(host, parsed.path)
            route = state.resolve(host, parsed.path)
            if route is None:
                body = b"Not Found"
                self.send_response(404)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                return
            result = route(parsed.query, host) if callable(route) else route
            delay_s = float(result.get("delay_s", 0.0))
            if delay_s > 0:
                time.sleep(delay_s)
            status = int(result.get("status", 200))
            headers = dict(result.get("headers") or {})
            body = result.get("body", b"")
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            if "Content-Length" not in headers:
                self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if body:
                try:
                    self.wfile.write(body)
                except BrokenPipeError:
                    return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state, port


def _discover_chromium_executable() -> str | None:
    explicit = os.environ.get("EGP_BROWSER_CHROME_PATH", "").strip()
    if explicit and Path(explicit).is_file() and os.access(explicit, os.X_OK):
        return explicit
    cache_roots = [
        Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "")),
        Path.home() / "Library" / "Caches" / "ms-playwright",
        Path.home() / ".cache" / "ms-playwright",
    ]
    candidates: list[Path] = []
    for root in cache_roots:
        if not root or not root.is_dir():
            continue
        for pattern in (
            "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell",
            "chromium_headless_shell-*/chrome-linux*/headless_shell",
            "chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
            "chromium-*/chrome-linux*/chrome",
        ):
            candidates.extend(sorted(root.glob(pattern), reverse=True))
    candidates.extend(
        Path(p)
        for p in (
            "/usr/bin/google-chrome-stable",
            "/usr/bin/google-chrome",
            "/opt/google/chrome/chrome",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        )
    )
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


@pytest.fixture(scope="module")
def entry_fixture_server() -> Iterator[tuple[_EntryFixtureState, int]]:
    server, state, port = _start_entry_fixture_server()
    try:
        yield state, port
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="module")
def real_chromium() -> Iterator[Any]:
    from playwright.sync_api import sync_playwright

    launch_args = [
        f"--host-resolver-rules=MAP {_ALLOWED_MAIN_HOST} 127.0.0.1,"
        f"MAP {_ALLOWED_SEARCH_HOST} 127.0.0.1,"
        f"MAP {_DISALLOWED_HOST} 127.0.0.1,"
        "MAP * ~NOTFOUND,EXCLUDE 127.0.0.1",
        "--no-proxy-server",
    ]
    with sync_playwright() as pw:
        browser = None
        last_exc: Exception | None = None
        try:
            browser = pw.chromium.launch(headless=True, args=launch_args)
        except Exception as exc:
            last_exc = exc
            exe = _discover_chromium_executable()
            if exe is not None:
                browser = pw.chromium.launch(
                    headless=True, executable_path=exe, args=launch_args
                )
        if browser is None:
            assert last_exc is not None
            raise last_exc
        try:
            yield browser
        finally:
            browser.close()


def _announcement_html(*, default_year: str | None = "2570") -> str:
    year_block = ""
    if default_year is not None:
        year_block = f"""
        <label for="budgetYear">ปีงบประมาณ</label>
        <select id="budgetYear" name="budgetYear">
          <option value="2569" {"selected" if default_year == "2569" else ""}>2569</option>
          <option value="2570" {"selected" if default_year == "2570" else ""}>2570</option>
        </select>
        """
    return f"""<!doctype html>
<html lang="th">
<head><meta charset="utf-8"><title>ค้นหาประกาศจัดซื้อจัดจ้าง</title></head>
<body>
  <header class="site-header">
    <form id="headerSearchForm" onsubmit="window.__headerSubmits=(window.__headerSubmits||0)+1; return false;">
      <input type="text" id="siteQuery" placeholder="ค้นหาทั้งเว็บ" />
      <button type="submit">ค้นหา</button>
    </form>
  </header>
  <main>
    <h1>ค้นหาประกาศจัดซื้อจัดจ้างภาครัฐ</h1>
    <form id="procForm" onsubmit="return false;">
      {year_block}
      <input type="text" id="keywordInput" name="keyword" placeholder="ระบุคำค้นหาโครงการ" />
      <button type="button" id="procSearchBtn" onclick="window.__runProcSearch()">ค้นหา</button>
      <button type="button">ค้นหาขั้นสูง</button>
    </form>
    <div id="resultsHost"></div>
  </main>
  <script>
    window.__headerSubmits = 0;
    window.__procSubmits = 0;
    window.__runProcSearch = function() {{
      window.__procSubmits += 1;
      const kw = document.getElementById('keywordInput').value;
      document.getElementById('resultsHost').innerHTML = `
        <p>จำนวนโครงการที่พบ : 1</p>
        <table id="resultsTable">
          <thead><tr>
            <th>ลำดับ</th><th>หน่วยงาน</th><th>หน่วยจัดซื้อ</th>
            <th>ชื่อโครงการ</th><th>วงเงินงบประมาณ (บาท)</th>
            <th>สถานะโครงการ</th><th>ดูข้อมูล</th>
          </tr></thead>
          <tbody><tr>
            <td>1</td><td>กรมตัวอย่าง</td><td>กองพัสดุ</td>
            <td>โครงการ${{kw}} 69010000555</td><td>2,500,000.00</td>
            <td>หนังสือเชิญชวน/ประกาศเชิญชวน</td><td><a href="#">ดูข้อมูล</a></td>
          </tr></tbody>
        </table>
        <ul class="pagination"><li class="page-item active"><a>1</a></li></ul>
      `;
    }};
  </script>
</body>
</html>"""


def test_t22_offline_real_chromium_entry_strategies_year_and_predispatch_fence(
    real_chromium: Any,
    entry_fixture_server: tuple[_EntryFixtureState, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, port = entry_fixture_server
    monkeypatch.setattr(bd, "SEARCH_CONTROLS_STABLE_SECONDS", 0.05)

    main_url = f"http://{_ALLOWED_MAIN_HOST}:{port}/new_index.html"
    search_url = f"http://{_ALLOWED_SEARCH_HOST}:{port}/egp-agpc01-web/announcement"
    settings = bd.BrowserDiscoverySettings(
        nav_timeout_ms=4_000,
        cloudflare_timeout_ms=3_000,
        cloudflare_reload_retries=0,
        cloudflare_operator_wait_timeout_ms=0,
        search_page_recovery_retries=0,
    )

    # 1. Both direct_announcement and landing_procurement_search + year matched/mismatched/unavailable
    state.reset()
    state.register(
        _ALLOWED_MAIN_HOST,
        "/new_index.html",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": f"""<!doctype html><html lang="th"><body>
              <header><form><input type="text"><button type="button">ค้นหา</button></form></header>
              <main>
                <h1>ระบบจัดซื้อจัดจ้างภาครัฐ e-GP กรมบัญชีกลาง</h1>
                <a id="goSearch" href="{search_url}" target="_blank">ค้นหาประกาศจัดซื้อจัดจ้าง</a>
              </main>
            </body></html>""",
        },
    )
    state.register(
        _ALLOWED_SEARCH_HOST,
        "/egp-agpc01-web/announcement",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _announcement_html(default_year="2570"),
        },
    )

    ctx = real_chromium.new_context()
    try:
        page = ctx.new_page()
        # (a) direct_announcement with matching year 2570
        res_direct = bd.navigate_to_procurement_search(
            page,
            settings,
            strategy=bd.EntryStrategy.DIRECT_ANNOUNCEMENT,
            expected_year="2570",
            main_url=main_url,
            search_url=search_url,
            deadline=time.monotonic() + 8.0,
        )
        assert res_direct.observed_scope is not None
        assert res_direct.observed_scope.observed_year == "2570"
        assert res_direct.observed_scope.year_filter_status == "matched"
        # Submit search in real Chromium and assert header form was NEVER submitted!
        verified = bd.search_keyword(
            res_direct.active_page,
            "วิเคราะห์ข้อมูล",
            settings,
            expected_year="2570",
            deadline=time.monotonic() + 6.0,
        )
        assert verified.state == "rows"
        assert res_direct.active_page.evaluate("() => window.__headerSubmits") == 0
        assert res_direct.active_page.evaluate("() => window.__procSubmits") == 1

        # (b) landing_procurement_search via popup on allowed host
        page2 = ctx.new_page()
        res_landing = bd.navigate_to_procurement_search(
            page2,
            settings,
            strategy=bd.EntryStrategy.LANDING_PROCUREMENT_SEARCH,
            expected_year="2570",
            main_url=main_url,
            search_url=search_url,
            deadline=time.monotonic() + 8.0,
        )
        assert res_landing.opened_popup is not None
        assert res_landing.active_page is res_landing.opened_popup
        assert res_landing.observed_scope is not None
        assert res_landing.observed_scope.year_filter_status == "matched"
        res_landing.opened_popup.close()

        # (c) Mismatched requested year fails closed
        with pytest.raises(bd.SearchPageStateError) as mismatch_exc:
            bd.navigate_to_procurement_search(
                page2,
                settings,
                strategy=bd.EntryStrategy.DIRECT_ANNOUNCEMENT,
                expected_year="2568",
                main_url=main_url,
                search_url=search_url,
                deadline=time.monotonic() + 6.0,
            )
        assert mismatch_exc.value.reason == bd.SearchFailureReason.SCOPE_YEAR_UNVERIFIED
    finally:
        ctx.close()

    # 2. Pre-dispatch fence: 302 redirect to evil.example.test AND popup to evil.example.test
    #    MUST send ZERO HTTP requests to evil.example.test!
    state.reset()
    evil_url = f"http://{_DISALLOWED_HOST}:{port}/steal?token=leak"
    state.register(
        _ALLOWED_MAIN_HOST,
        "/redirect-evil",
        {
            "status": 302,
            "headers": {"Location": evil_url},
            "body": b"",
        },
    )
    state.register(
        _ALLOWED_MAIN_HOST,
        "/popup-evil",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": f"""<!doctype html><html lang="th"><body>
              <main>
                <h1>ระบบจัดซื้อจัดจ้างภาครัฐ e-GP กรมบัญชีกลาง</h1>
                <a href="{evil_url}" target="_blank">ค้นหาประกาศจัดซื้อจัดจ้าง</a>
              </main>
            </body></html>""",
        },
    )
    state.register(
        _DISALLOWED_HOST,
        "/steal",
        {"headers": {"Content-Type": "text/html"}, "body": "<h1>EVIL REACHED</h1>"},
    )

    ctx2 = real_chromium.new_context()
    try:
        page_redir = ctx2.new_page()
        with pytest.raises(bd.SearchPageStateError) as redir_exc:
            bd.navigate_to_procurement_search(
                page_redir,
                settings,
                strategy=bd.EntryStrategy.DIRECT_ANNOUNCEMENT,
                main_url=f"http://{_ALLOWED_MAIN_HOST}:{port}/redirect-evil",
                search_url=search_url,
                deadline=time.monotonic() + 6.0,
            )
        assert (
            redir_exc.value.reason == bd.SearchFailureReason.DISALLOWED_NAVIGATION_HOST
        )
        assert state.requests_for_host(_DISALLOWED_HOST) == []

        page_pop = ctx2.new_page()
        with pytest.raises(bd.SearchPageStateError) as pop_exc:
            bd.navigate_to_procurement_search(
                page_pop,
                settings,
                strategy=bd.EntryStrategy.LANDING_PROCUREMENT_SEARCH,
                main_url=f"http://{_ALLOWED_MAIN_HOST}:{port}/popup-evil",
                search_url=search_url,
                deadline=time.monotonic() + 6.0,
            )
        assert pop_exc.value.reason == bd.SearchFailureReason.DISALLOWED_NAVIGATION_HOST
        assert state.requests_for_host(_DISALLOWED_HOST) == []

        # Backslash authority smuggling in 302 Location MUST ALSO be blocked pre-dispatch (0 requests!)
        state.register(
            _ALLOWED_MAIN_HOST,
            "/redirect-backslash",
            {
                "status": 302,
                "headers": {
                    "Location": f"http://{_DISALLOWED_HOST}\\.gprocurement.go.th/steal"
                },
                "body": b"",
            },
        )
        page_bs = ctx2.new_page()
        with pytest.raises(bd.SearchPageStateError) as bs_exc:
            bd.navigate_to_procurement_search(
                page_bs,
                settings,
                strategy=bd.EntryStrategy.DIRECT_ANNOUNCEMENT,
                main_url=f"http://{_ALLOWED_MAIN_HOST}:{port}/redirect-backslash",
                search_url=search_url,
                deadline=time.monotonic() + 6.0,
            )
        assert bs_exc.value.reason == bd.SearchFailureReason.DISALLOWED_NAVIGATION_HOST
        assert state.requests_for_host(_DISALLOWED_HOST) == []

        # Popup targeting ALLOWED host that 302-redirects to DISALLOWED host -> 0 requests!
        state.register(
            _ALLOWED_MAIN_HOST,
            "/popup-allowed-then-redir",
            {
                "headers": {"Content-Type": "text/html; charset=utf-8"},
                "body": f"""<!doctype html><html lang="th"><body>
                  <main>
                    <h1>ระบบจัดซื้อจัดจ้างภาครัฐ e-GP กรมบัญชีกลาง</h1>
                    <a href="http://{_ALLOWED_MAIN_HOST}:{port}/redirect-evil" target="_blank">ค้นหาประกาศจัดซื้อจัดจ้าง</a>
                  </main>
                </body></html>""",
            },
        )
        page_pop_redir = ctx2.new_page()
        with pytest.raises(bd.SearchPageStateError) as pop_redir_exc:
            bd.navigate_to_procurement_search(
                page_pop_redir,
                settings,
                strategy=bd.EntryStrategy.LANDING_PROCUREMENT_SEARCH,
                main_url=f"http://{_ALLOWED_MAIN_HOST}:{port}/popup-allowed-then-redir",
                search_url=search_url,
                deadline=time.monotonic() + 6.0,
            )
        assert (
            pop_redir_exc.value.reason
            == bd.SearchFailureReason.DISALLOWED_NAVIGATION_HOST
        )
        assert state.requests_for_host(_DISALLOWED_HOST) == []

        # Ambiguous multiple popups -> raises POPUP_UNRESOLVED and closes ALL owned popups!
        state.register(
            _ALLOWED_MAIN_HOST,
            "/multi-popup",
            {
                "headers": {"Content-Type": "text/html; charset=utf-8"},
                "body": f"""<!doctype html><html lang="th"><body>
                  <main>
                    <h1>ระบบจัดซื้อจัดจ้างภาครัฐ e-GP กรมบัญชีกลาง</h1>
                    <a href="{search_url}" onclick="window.open('{search_url}', '_blank'); window.open('{search_url}', '_blank'); return false;">ค้นหาประกาศจัดซื้อจัดจ้าง</a>
                  </main>
                </body></html>""",
            },
        )
        pages_before = len(ctx2.pages)
        page_multi = ctx2.new_page()
        with pytest.raises(bd.SearchPageStateError) as multi_exc:
            bd.navigate_to_procurement_search(
                page_multi,
                settings,
                strategy=bd.EntryStrategy.LANDING_PROCUREMENT_SEARCH,
                main_url=f"http://{_ALLOWED_MAIN_HOST}:{port}/multi-popup",
                search_url=search_url,
                deadline=time.monotonic() + 6.0,
            )
        assert multi_exc.value.reason == bd.SearchFailureReason.POPUP_UNRESOLVED
        assert len(ctx2.pages) == pages_before + 1

        # Form-less Bootstrap <div> grid with preceding hidden + readonly inputs & no year filter
        state.register(
            _ALLOWED_SEARCH_HOST,
            "/formless-grid",
            {
                "headers": {"Content-Type": "text/html; charset=utf-8"},
                "body": """<!doctype html><html lang="th"><body>
                  <main>
                    <h1>ค้นหาประกาศจัดซื้อจัดจ้างภาครัฐ</h1>
                    <section class="search-card">
                      <div class="row">
                        <div class="col-8">
                          <input type="text" style="display:none" placeholder="ระบุซ่อน" />
                          <input type="text" readonly placeholder="ระบุอ่านอย่างเดียว" />
                          <input type="text" id="realGridInput" placeholder="ระบุคำค้นหา" />
                        </div>
                        <div class="col-4">
                          <button type="button" id="gridBtn">ค้นหา</button>
                        </div>
                      </div>
                    </section>
                  </main>
                </body></html>""",
            },
        )
        state.register(
            _ALLOWED_MAIN_HOST,
            "/new_index.html",
            {
                "headers": {"Content-Type": "text/html; charset=utf-8"},
                "body": """<!doctype html><html lang="th"><body>
                  <main><h1>ระบบจัดซื้อจัดจ้างภาครัฐ e-GP กรมบัญชีกลาง</h1></main>
                </body></html>""",
            },
        )
        page_grid = ctx2.new_page()
        res_grid = bd.navigate_to_procurement_search(
            page_grid,
            settings,
            strategy=bd.EntryStrategy.DIRECT_ANNOUNCEMENT,
            expected_year=None,
            main_url=main_url,
            search_url=f"http://{_ALLOWED_SEARCH_HOST}:{port}/formless-grid",
            deadline=time.monotonic() + 6.0,
        )
        assert res_grid.controls is not None
        assert res_grid.controls.search_input.get_attribute("id") == "realGridInput"
        assert res_grid.observed_scope is not None
        assert res_grid.observed_scope.year_filter_status == "not_requested"
        with pytest.raises(bd.SearchPageStateError) as unavail_exc:
            bd.navigate_to_procurement_search(
                page_grid,
                settings,
                strategy=bd.EntryStrategy.DIRECT_ANNOUNCEMENT,
                expected_year="2570",
                main_url=main_url,
                search_url=f"http://{_ALLOWED_SEARCH_HOST}:{port}/formless-grid",
                deadline=time.monotonic() + 6.0,
            )
        assert unavail_exc.value.reason == bd.SearchFailureReason.SCOPE_YEAR_UNVERIFIED
    finally:
        ctx2.close()

    # 3. CSS/script stall fails cleanly at monotonic deadline
    state.reset()
    state.register(
        _ALLOWED_MAIN_HOST,
        "/new_index.html",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": """<!doctype html><html lang="th"><body>
              <main><h1>ระบบจัดซื้อจัดจ้างภาครัฐ e-GP กรมบัญชีกลาง</h1></main>
            </body></html>""",
        },
    )
    state.register(
        _ALLOWED_SEARCH_HOST,
        "/stalled-search",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": """<!doctype html><html lang="th"><head>
              <script src="/slow.js"></script>
            </head><body></body></html>""",
        },
    )
    state.register(
        _ALLOWED_SEARCH_HOST,
        "/slow.js",
        {
            "delay_s": 4.0,
            "headers": {"Content-Type": "application/javascript"},
            "body": "",
        },
    )
    ctx3 = real_chromium.new_context()
    try:
        page_stall = ctx3.new_page()
        t0 = time.monotonic()
        with pytest.raises(bd.SearchPageStateError):
            bd.navigate_to_procurement_search(
                page_stall,
                bd.BrowserDiscoverySettings(
                    nav_timeout_ms=10_000,
                    cloudflare_timeout_ms=10_000,
                    cloudflare_reload_retries=0,
                    cloudflare_operator_wait_timeout_ms=0,
                ),
                strategy=bd.EntryStrategy.DIRECT_ANNOUNCEMENT,
                main_url=main_url,
                search_url=f"http://{_ALLOWED_SEARCH_HOST}:{port}/stalled-search",
                deadline=t0 + 1.2,
            )
        assert time.monotonic() - t0 < 3.5
    finally:
        ctx3.close()


# ---------------------------------------------------------------------------
# T23: Monotonic deadline clamping, rate-limiter polling purity, zero new EGP_* envs
# ---------------------------------------------------------------------------


def test_t23_deadline_clamping_polling_purity_and_zero_new_egp_env_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # (a) Polling predicates MUST NOT call rate_limiter.record_outcome
    outcomes: list[str] = []
    limiter = SimpleNamespace(
        acquire=lambda max_wait_seconds=None: 0.0,
        record_outcome=outcomes.append,
    )
    monkeypatch.setattr(bd, "get_default_rate_limiter", lambda: limiter)

    toast_page = SimpleNamespace(
        url=bd.SEARCH_URL,
        query_selector=lambda sel: None,
        query_selector_all=lambda sel: [],
        inner_text=lambda sel="body": "",
        evaluate=lambda script, *a: True if "ระบบเกิดข้อผิดพลาด" in script else False,
    )
    assert site_state.probe_site_error_toast(toast_page) is True
    assert bd._search_controls_ready(toast_page) is False
    assert outcomes == []

    # (b) Rate limiter receives bounded max_wait_seconds from deadline & Playwright timeout >= 1 ms
    acquired_max_waits: list[float | None] = []
    goto_timeouts: list[int] = []
    limiter_dl = SimpleNamespace(
        acquire=lambda max_wait_seconds=None: (
            acquired_max_waits.append(max_wait_seconds) or 0.0
        ),
        record_outcome=lambda outcome: None,
    )
    monkeypatch.setattr(bd, "get_default_rate_limiter", lambda: limiter_dl)
    now = [100.0]
    monkeypatch.setattr(bd.time, "monotonic", lambda: now[0])
    fake_page = SimpleNamespace(
        url=bd.SEARCH_URL,
        goto=lambda url, wait_until=None, timeout=None: goto_timeouts.append(timeout),
    )
    bd._goto_with_recovery(
        fake_page,
        bd.SEARCH_URL,
        bd.BrowserDiscoverySettings(nav_timeout_ms=60_000),
        deadline=100.0001,  # 0.1 ms remaining -> must clamp >= 1 ms, never 0!
    )
    assert goto_timeouts == [1]
    assert acquired_max_waits and acquired_max_waits[0] is not None
    assert 0.0 <= acquired_max_waits[0] <= 0.01

    # (c) Zero new EGP_* env reads in scripts/diagnose_search_rows.py and worker readiness modules
    allowed_diagnose_envs = {
        "EGP_BROWSER_PERSISTENT_PROFILE_DIR",
        "EGP_BROWSER_PROFILE_DIR",
        "EGP_CHROME_PATH",
        "EGP_BROWSER_WARMUP_CDP_PORT",
        "EGP_CDP_PORT",
        "EGP_BROWSER_PROXY_SERVER",
        "EGP_BROWSER_USE_XVFB",
        "EGP_RELEASE_SHA",
    }
    diagnose_src = (REPO_ROOT / "scripts" / "diagnose_search_rows.py").read_text(
        encoding="utf-8"
    )
    found_envs = set(re.findall(r"EGP_[A-Z0-9_]+", diagnose_src))
    assert found_envs <= allowed_diagnose_envs, (
        f"unexpected env vars: {found_envs - allowed_diagnose_envs}"
    )
    for rel_path in (
        "apps/worker/src/egp_worker/browser_site_state.py",
        "apps/worker/src/egp_worker/browser_close_check.py",
    ):
        src = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        assert not re.findall(r"os\.(?:getenv|environ)[^\\n]*EGP_", src), rel_path


# ---------------------------------------------------------------------------
# Wave 2 closeout regressions (PR-C4 R2 follow-ups: DEF-W2A-01 & DEF-W2A-02)
# ---------------------------------------------------------------------------


def test_whatwg_relative_backslash_and_multislash_redirect_locations_blocked_predispatch(
    real_chromium: Any,
    entry_fixture_server: tuple[_EntryFixtureState, int],
) -> None:
    """DEF-W2A-01: WHATWG relative-backslash and multi-slash Location headers must
    be blocked pre-dispatch by the CDP redirect fence with zero requests to evil hosts."""
    state, port = entry_fixture_server
    state.reset()

    # (a) Direct CDP handler contract check for tricky WHATWG Location forms
    class _FakeCdp:
        def __init__(self) -> None:
            self.handlers: dict[str, list[Any]] = {}
            self.sent: list[tuple[str, dict[str, Any]]] = []

        def on(self, event_name: str, fn: Any) -> None:
            self.handlers.setdefault(event_name, []).append(fn)

        def send(
            self, method: str, params: dict[str, Any] | None = None
        ) -> dict[str, Any]:
            self.sent.append((method, dict(params or {})))
            return {}

        def detach(self) -> None:
            return None

    class _FakeCtx:
        def __init__(self, cdp: _FakeCdp) -> None:
            self.browser = SimpleNamespace(new_browser_cdp_session=lambda: cdp)
            self.pages: list[Any] = []

        def route(self, pattern: str, handler: Any) -> None:
            return None

        def unroute(self, pattern: str, handler: Any) -> None:
            return None

    fake_cdp = _FakeCdp()
    fake_ctx = _FakeCtx(fake_cdp)
    blocked: list[str] = []
    uninstall = bd.install_allowed_navigation_fence(fake_ctx, on_blocked=blocked.append)
    try:
        paused_cb = fake_cdp.handlers["Fetch.requestPaused"][0]
        hostile_locations = [
            f"/\\{_DISALLOWED_HOST}/steal",
            f"\\/{_DISALLOWED_HOST}/steal",
            f"\\\\{_DISALLOWED_HOST}/steal",
            f"///{_DISALLOWED_HOST}/steal",
            f"/\t\\{_DISALLOWED_HOST}/steal",
            f"https:/{_DISALLOWED_HOST}/steal",
            f"http:///{_DISALLOWED_HOST}/steal",
            # RFC-only authority violation (WHATWG normalizes `\` to `/` on allowed host,
            # while RFC `urljoin` keeps `\` in `netloc` and must still be rejected)
            f"http://{_ALLOWED_MAIN_HOST}\\{_DISALLOWED_HOST}/steal",
            # Malformed IPv6 / NFKC `urljoin` ValueError paths must fail closed cleanly
            "http://[::1/bad",
            "http://\u2100.example.test/x",
        ]
        for idx, loc in enumerate(hostile_locations):
            fake_cdp.sent.clear()
            paused_cb(
                {
                    "requestId": f"req-hostile-{idx}",
                    "request": {
                        "url": f"http://{_ALLOWED_MAIN_HOST}:{port}/start",
                        "headers": {"Sec-Fetch-Dest": "document"},
                    },
                    "responseStatusCode": 302,
                    "responseHeaders": [{"name": "Location", "value": loc}],
                }
            )
            fail_calls = [
                params
                for method, params in fake_cdp.sent
                if method == "Fetch.failRequest"
                and params.get("errorReason") == "BlockedByClient"
            ]
            continue_calls = [
                params
                for method, params in fake_cdp.sent
                if method == "Fetch.continueResponse"
            ]
            assert len(fail_calls) == 1 and not continue_calls, (
                f"Hostile WHATWG/malformed Location was not blocked cleanly: "
                f"{loc!r} -> {fake_cdp.sent!r}"
            )
        assert len(blocked) == len(hostile_locations)

        # Same-scheme relative paths with colons and query backslashes remain allowed
        assert (
            bd._resolve_whatwg_redirect_url(
                f"http://{_ALLOWED_MAIN_HOST}:8080/a/b", "http:report:2027"
            )
            == f"http://{_ALLOWED_MAIN_HOST}:8080/a/report:2027"
        )
        assert (
            bd._resolve_whatwg_redirect_url(
                f"http://{_ALLOWED_MAIN_HOST}:8080/start", "http:foo:bar/baz"
            )
            == f"http://{_ALLOWED_MAIN_HOST}:8080/foo:bar/baz"
        )
        for idx, safe_loc in enumerate(
            [
                "/announcement",
                "/announcement?q=a\\b",
                "http:report:2027",
                "http:foo:bar/baz",
                "http:/announcement",
                "http:?q=1",
                f"http://{_ALLOWED_SEARCH_HOST}:{port}/announcement",
            ]
        ):
            fake_cdp.sent.clear()
            paused_cb(
                {
                    "requestId": f"req-safe-{idx}",
                    "request": {
                        "url": f"http://{_ALLOWED_MAIN_HOST}:{port}/a/b",
                        "headers": {"Sec-Fetch-Dest": "document"},
                    },
                    "responseStatusCode": 302,
                    "responseHeaders": [{"name": "Location", "value": safe_loc}],
                }
            )
            assert any(
                method == "Fetch.continueResponse" for method, _ in fake_cdp.sent
            ), (
                f"Safe Location was unexpectedly blocked: {safe_loc!r} -> {fake_cdp.sent!r}"
            )
        assert len(blocked) == len(hostile_locations)
    finally:
        uninstall()

    # (b) Real offline Chromium verification: 302 Location `/\evil:port/steal` and `///evil:port/steal`
    # MUST be blocked pre-dispatch with ZERO HTTP requests reaching _DISALLOWED_HOST!
    search_url = f"http://{_ALLOWED_SEARCH_HOST}:{port}/announcement"
    settings = bd.BrowserDiscoverySettings(
        nav_timeout_ms=3000,
        cloudflare_operator_wait_timeout_ms=0,
    )
    state.register(
        _ALLOWED_MAIN_HOST,
        "/redirect-rel-backslash",
        {
            "status": 302,
            "headers": {"Location": f"/\\{_DISALLOWED_HOST}:{port}/steal"},
            "body": b"",
        },
    )
    state.register(
        _ALLOWED_MAIN_HOST,
        "/redirect-triple-slash",
        {
            "status": 302,
            "headers": {"Location": f"///{_DISALLOWED_HOST}:{port}/steal"},
            "body": b"",
        },
    )

    ctx = real_chromium.new_context()
    try:
        for route_path in ("/redirect-rel-backslash", "/redirect-triple-slash"):
            page = ctx.new_page()
            with pytest.raises(bd.SearchPageStateError) as exc_info:
                bd.navigate_to_procurement_search(
                    page,
                    settings,
                    strategy=bd.EntryStrategy.DIRECT_ANNOUNCEMENT,
                    main_url=f"http://{_ALLOWED_MAIN_HOST}:{port}{route_path}",
                    search_url=search_url,
                    deadline=time.monotonic() + 6.0,
                )
            assert (
                exc_info.value.reason
                == bd.SearchFailureReason.DISALLOWED_NAVIGATION_HOST
            )
            assert any(
                p == route_path for _, p in state.requests_for_host(_ALLOWED_MAIN_HOST)
            )
            assert state.requests_for_host(_DISALLOWED_HOST) == []
    finally:
        ctx.close()


@pytest.mark.parametrize(
    "recovery_branch", ["missing_search_button", "unsettled_controls"]
)
def test_search_keyword_preserves_original_same_scope_retry_across_prefill_page_recovery(
    monkeypatch: pytest.MonkeyPatch,
    recovery_branch: str,
) -> None:
    """DEF-W2A-02: Both pre-fill page_recovery_budget recursive calls in search_keyword
    must forward _original_same_scope_retry so a prior non-same-scope search cannot
    become same_scope_retry=True after a pre-fill recovery reload."""
    proc_btn = _StubElement(text="ค้นหา", form_id="procurement-search")
    proc_inp = _StubElement(value="โครงการใหม่", form_id="procurement-search")
    proc_btn.evaluate_handle = lambda script: SimpleNamespace(
        as_element=lambda: proc_inp
    )
    stale_table = _StubTable(
        _STANDARD_HEADERS,
        [_make_row(name="โครงการเก่าที่ยังมีคำว่า โครงการใหม่ 69010000201")],
    )

    calls = {"button_check": 0, "settle": 0, "goto": 0}

    class _RecoveryStalePage:
        url = bd.SEARCH_URL

        def query_selector(self, selector: str):
            if "button:has-text('ค้นหา')" in selector:
                if (
                    recovery_branch == "missing_search_button"
                    and calls["button_check"] == 1
                ):
                    return None
                return proc_btn
            if "active" in selector:
                return _StubElement(text="1")
            return None

        def query_selector_all(self, selector: str):
            if "button:has-text('ค้นหา')" in selector:
                calls["button_check"] += 1
                if (
                    recovery_branch == "missing_search_button"
                    and calls["button_check"] == 1
                ):
                    return []
                return [proc_btn]
            if selector == "table":
                return [stale_table]
            return []

        def inner_text(self, sel: str = "body") -> str:
            return "ค้นหาประกาศจัดซื้อจัดจ้าง จำนวนโครงการที่พบ : 1"

        def evaluate(self, script: str, *args: Any):
            return False

    monkeypatch.setattr(bd, "clear_site_error_toast", lambda p: None)
    monkeypatch.setattr(bd, "wait_for_cloudflare_or_operator", lambda p, s, **kw: True)
    monkeypatch.setattr(bd, "_sleep_with_deadline", lambda secs, dl=None: None)
    monkeypatch.setattr(bd, "_logged_sleep", lambda *a, **k: None)
    monkeypatch.setattr(bd, "_probe_site_error_toast_state", lambda p: False)
    monkeypatch.setattr(bd, "click_search_button", lambda p, btn, **kw: None)
    monkeypatch.setattr(bd, "SEARCH_CONTROLS_STABLE_SECONDS", 0.0)
    now = [0.0]
    monkeypatch.setattr(
        bd.time, "monotonic", lambda: now.__setitem__(0, now[0] + 0.5) or now[0]
    )

    def _fake_goto(p, url, s, **kw):
        calls["goto"] += 1

    monkeypatch.setattr(bd, "_goto_with_recovery", _fake_goto)

    def _fake_settle(p, timeout_ms, **kw):
        calls["settle"] += 1
        if recovery_branch == "unsettled_controls" and calls["settle"] == 1:
            return False
        return True

    monkeypatch.setattr(bd, "_wait_for_search_controls_ready", _fake_settle)

    settings = bd.BrowserDiscoverySettings(
        nav_timeout_ms=1500,
        cloudflare_timeout_ms=1500,
        cloudflare_reload_retries=0,
        search_page_recovery_retries=1,
    )
    with pytest.raises(bd.SearchPageStateError) as exc_info:
        bd.search_keyword(
            _RecoveryStalePage(),
            "โครงการใหม่",
            settings,
            _page_recovery_retries_remaining=1,
            _submission_retries_remaining=0,
            _original_same_scope_retry=False,
        )

    assert calls["goto"] == 1
    assert exc_info.value.reason == bd.SearchFailureReason.STALE_RESULTS


@pytest.mark.parametrize(
    "scenario",
    [
        "both_cdp_constructors_fail",
        "browser_cdp_fails_and_page_fetch_enable_fails",
        "browser_fetch_enable_fails_and_no_page_cdp",
        "browser_cdp_fails_page_cdp_recovers",
    ],
)
def test_navigation_fence_fails_closed_when_cdp_installation_fails(
    scenario: str,
) -> None:
    """HIGH-01: Main-frame HTTP navigations MUST fail closed (abort) if neither
    browser-level nor page-level CDP Fetch.enable interception succeeded."""
    detached: list[str] = []

    class _MockCdp:
        def __init__(self, *, label: str, fail_enable: bool = False) -> None:
            self.label = label
            self.fail_enable = fail_enable
            self.enabled = False

        def on(self, event_name: str, fn: Any) -> None:
            return None

        def send(
            self, method: str, params: dict[str, Any] | None = None
        ) -> dict[str, Any]:
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "main-frame"}}}
            if method == "Fetch.enable":
                if self.fail_enable:
                    raise RuntimeError("Fetch.enable failed")
                self.enabled = True
            return {}

        def detach(self) -> None:
            detached.append(self.label)

    page_obj = SimpleNamespace()
    main_frame = SimpleNamespace(page=page_obj)
    page_obj.main_frame = main_frame

    route_handlers: list[Any] = []
    page_cdp_attempts = {"count": 0}

    class _MockCtx:
        def __init__(self) -> None:
            self.pages: list[Any] = []
            if scenario == "browser_fetch_enable_fails_and_no_page_cdp":
                self.browser = SimpleNamespace(
                    new_browser_cdp_session=lambda: _MockCdp(
                        label="browser", fail_enable=True
                    )
                )
            else:
                self.browser = SimpleNamespace(
                    new_browser_cdp_session=self._fail_browser_cdp
                )

        def _fail_browser_cdp(self) -> Any:
            raise RuntimeError("browser CDP unavailable")

        def new_cdp_session(self, page: Any) -> Any:
            page_cdp_attempts["count"] += 1
            if scenario == "both_cdp_constructors_fail":
                raise RuntimeError("page CDP unavailable")
            if scenario == "browser_cdp_fails_and_page_fetch_enable_fails":
                return _MockCdp(label="page", fail_enable=True)
            if scenario == "browser_cdp_fails_page_cdp_recovers":
                return _MockCdp(label="page", fail_enable=False)
            raise AssertionError(f"unexpected scenario {scenario}")

        def route(self, pattern: str, handler: Any) -> None:
            route_handlers.append(handler)

        def unroute(self, pattern: str, handler: Any) -> None:
            return None

    ctx = _MockCtx()
    if scenario == "browser_fetch_enable_fails_and_no_page_cdp":
        ctx.new_cdp_session = None  # type: ignore[assignment]

    blocked: list[str] = []
    uninstall = bd.install_allowed_navigation_fence(ctx, on_blocked=blocked.append)
    try:
        assert len(route_handlers) == 1
        handler = route_handlers[0]
        actions: list[tuple[str, str | None]] = []

        def _dispatch(url: str) -> None:
            actions.clear()
            req = SimpleNamespace(
                url=url,
                resource_type="document",
                frame=main_frame,
                is_navigation_request=lambda: True,
            )
            route = SimpleNamespace(
                request=req,
                abort=lambda reason=None: actions.append(("abort", reason)),
                continue_=lambda: actions.append(("continue", None)),
            )
            handler(route)

        # about:blank always allowed even when CDP is down
        _dispatch("about:blank")
        assert actions == [("continue", None)]

        # Allowed HTTP navigation MUST abort unless CDP Fetch.enable succeeded
        _dispatch("https://process3.gprocurement.go.th/egp-agpc01-web/announcement")
        if scenario == "browser_cdp_fails_page_cdp_recovers":
            assert actions == [("continue", None)]
            assert blocked == []
            assert page_cdp_attempts["count"] == 1
        else:
            assert actions == [("abort", "blockedbyclient")]
            assert len(blocked) == 1
            if scenario == "browser_cdp_fails_and_page_fetch_enable_fails":
                # Failed Fetch.enable MUST NOT mark the page attached; retry attempts again & detaches
                assert "page" in detached
                _dispatch(
                    "https://process3.gprocurement.go.th/egp-agpc01-web/announcement"
                )
                assert actions == [("abort", "blockedbyclient")]
                assert page_cdp_attempts["count"] == 2
            if scenario == "browser_fetch_enable_fails_and_no_page_cdp":
                assert "browser" in detached
    finally:
        uninstall()
