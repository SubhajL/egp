"""Real-browser Playwright fixture suite for PR-C2 event-first download acquisition.

Exercises actual Chromium download events, real disk / save_as bytes, event ordering,
popups, modals, simultaneous response+download channels, retries, cleanup, deadline /
cancellation, allowed-host redirect enforcement, and evidence sanitization against a
local ThreadingHTTPServer with --host-resolver-rules. Zero live e-GP requests are made,
and production URL policy (is_allowed_download_url / ALLOWED_DOWNLOAD_HOST_SUFFIXES)
is never relaxed.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

from egp_worker import browser_downloads as downloads
from tests.support.artifact_fixtures import (
    corrupt_zip_crc,
    html_error_bytes,
    valid_pdf,
    valid_zip,
)

# Precompute deterministic binary fixtures ONCE so ZIP timestamps stay identical (B20).
_PRICING_ZIP = valid_zip(b"pricing-schedule-v1", name="boq.txt")
_ALT_ZIP = valid_zip(b"alternate-pricing-v2", name="boq-alt.txt")
_POPUP_ZIP = valid_zip(b"popup-native-zip-payload", name="popup.txt")
_CHILD_B_ZIP = valid_zip(b"modal-child-b-zip", name="child_b.txt")
_TOR_PDF = valid_pdf("Final TOR Specification Document")
_CHILD_A_PDF = valid_pdf("Modal Child A Specification")
_NESTED_PDF = valid_pdf("Nested Modal Specification")
_SAME_NAME_PDF_1 = valid_pdf("Same Filename Payload One")
_SAME_NAME_PDF_2 = valid_pdf("Same Filename Payload Two")
_BLOB_PDF = valid_pdf("Delayed Popup Blob PDF Document")
_UNRELATED_PDF = valid_pdf("Unrelated Background Tab PDF")
_CORRUPT_ZIP = corrupt_zip_crc()
_HTML_ERROR = html_error_bytes("Upstream Gateway Error")

_ALLOWED_FIXTURE_HOST = "fixture.gprocurement.go.th"
_DISALLOWED_FIXTURE_HOST = "evil.example.test"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _FixtureState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.routes: dict[str, Any] = {}
        self.requests: list[tuple[str, str]] = []
        self.hit_counts: dict[str, int] = {}

    def reset(self) -> None:
        with self._lock:
            self.routes.clear()
            self.requests.clear()
            self.hit_counts.clear()

    def register(self, path: str, handler: Any) -> None:
        with self._lock:
            self.routes[path] = handler

    def record_hit(self, host: str, path: str) -> int:
        with self._lock:
            self.requests.append((host, path))
            count = self.hit_counts.get(path, 0) + 1
            self.hit_counts[path] = count
            return count

    def hits_for(self, path: str) -> int:
        with self._lock:
            return self.hit_counts.get(path, 0)

    def resolve(self, path: str) -> Any | None:
        with self._lock:
            return self.routes.get(path)


def _start_fixture_server() -> tuple[ThreadingHTTPServer, _FixtureState, int]:
    state = _FixtureState()

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            host = str(self.headers.get("Host") or "")
            hit = state.record_hit(host, path)
            handler = state.resolve(path)
            if handler is None:
                body = b"Not Found"
                self.send_response(404)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                return

            result = handler(hit, parsed.query, host) if callable(handler) else handler
            status = int(result.get("status", 200))
            headers = dict(result.get("headers") or {})
            body = result.get("body", b"")
            if isinstance(body, str):
                body = body.encode("utf-8")
            delay_s = float(result.get("delay_s", 0.0))
            if delay_s > 0.0:
                time.sleep(delay_s)

            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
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


def _detail_html(
    rows_html: str, *, extra_html: str = "", extra_script: str = ""
) -> str:
    return f"""<!doctype html>
<html lang="th">
<head><meta charset="utf-8"><title>รายละเอียดโครงการ e-GP</title></head>
<body>
  <table class="table" id="docTable">
    <thead>
      <tr>
        <th>ลำดับ</th>
        <th>ชื่อเอกสาร</th>
        <th>วันที่ประกาศ</th>
        <th>ดาวน์โหลด</th>
      </tr>
    </thead>
    <tbody>
      {rows_html}
    </tbody>
  </table>
  {extra_html}
  <script>{extra_script}</script>
</body>
</html>"""


@pytest.fixture(scope="module")
def fixture_server() -> Iterator[tuple[_FixtureState, int]]:
    server, state, port = _start_fixture_server()
    try:
        yield state, port
    finally:
        server.shutdown()
        server.server_close()


def _discover_cached_chromium_executable() -> str | None:
    """Locate a Playwright-cached or system Chrome/Chromium binary (macOS + Linux CI)."""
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
        Path(system_bin)
        for system_bin in (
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
def chromium_browser() -> Iterator[Any]:
    from playwright.sync_api import sync_playwright

    launch_args = [
        f"--host-resolver-rules=MAP {_ALLOWED_FIXTURE_HOST} 127.0.0.1,"
        f"MAP {_DISALLOWED_FIXTURE_HOST} 127.0.0.1,"
        "MAP * ~NOTFOUND,EXCLUDE 127.0.0.1",
        "--no-proxy-server",
    ]
    with sync_playwright() as playwright:
        browser = None
        last_exc: Exception | None = None
        try:
            browser = playwright.chromium.launch(headless=True, args=launch_args)
        except Exception as primary_exc:
            last_exc = primary_exc
            executable = _discover_cached_chromium_executable()
            if executable is not None:
                try:
                    browser = playwright.chromium.launch(
                        headless=True,
                        executable_path=executable,
                        args=launch_args,
                    )
                except Exception as exec_exc:
                    last_exc = exec_exc
            if browser is None:
                try:
                    browser = playwright.chromium.launch(
                        headless=True,
                        channel="chrome",
                        args=launch_args,
                    )
                except Exception as chan_exc:
                    last_exc = chan_exc
        if browser is None:
            assert last_exc is not None
            raise last_exc
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture
def isolated_context(chromium_browser: Any, fixture_server: tuple[_FixtureState, int]):
    state, port = fixture_server
    state.reset()
    context = chromium_browser.new_context(accept_downloads=True)

    # Independent network fence: block anything outside our local fixture hosts (B20).
    def _route_fence(route: Any) -> None:
        parsed = urlparse(route.request.url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme in {"blob", "data", "about"} or host in {
            _ALLOWED_FIXTURE_HOST,
            _DISALLOWED_FIXTURE_HOST,
            "127.0.0.1",
        }:
            route.continue_()
        else:
            route.abort("blockedbyclient")

    context.route("**/*", _route_fence)
    try:
        yield context, state, port
    finally:
        context.close()


def _base_url(port: int, *, host: str = _ALLOWED_FIXTURE_HOST) -> str:
    return f"http://{host}:{port}"


def test_pw_t10_modal_marked_pricing_anchor_emits_real_native_zip(
    isolated_context: tuple[Any, _FixtureState, int],
) -> None:
    """T10 / R1 / R2 / R14 / B20: data-toggle=modal anchor emits real native ZIP on click 1."""
    context, state, port = isolated_context
    state.register(
        "/egp2procmainWeb/detail",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td>
                    <a id="pricingBtn" data-toggle="modal" data-target="#pricingModal"
                       href="/download/pricing.zip">ดาวน์โหลด</a>
                  </td>
                </tr>
                """
            ),
        },
    )
    state.register(
        "/download/pricing.zip",
        {
            "headers": {
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="pricing.zip"',
            },
            "body": _PRICING_ZIP,
        },
    )

    page = context.new_page()
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail", wait_until="domcontentloaded"
    )

    result = downloads.collect_downloaded_documents(page, timeout_s=15.0)
    assert result.is_complete is True
    assert result.status == "succeeded"
    assert len(result) == 1
    assert result.artifacts[0].sha256 == _sha256(_PRICING_ZIP)
    assert result.artifacts[0].file_bytes == _PRICING_ZIP
    assert result.artifacts[0].verified_format == "zip"
    assert state.hits_for("/download/pricing.zip") == 1
    assert any(
        ch.get("channel") == "native_download" and ch.get("valid") is True
        for ev in result.acquisition_evidence
        for ch in ev.get("channels", [])  # type: ignore[union-attr]
    )


def test_pw_t11_pre_return_download_real_modal_list_and_nested_modal(
    isolated_context: tuple[Any, _FixtureState, int],
) -> None:
    """T11 / R1 / R2 / R14: synchronous pre-return download + real modal list + nested modal."""
    context, state, port = isolated_context
    state.register(
        "/egp2procmainWeb/detail",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศเชิญชวน</td>
                  <td>15/06/2569</td>
                  <td>
                    <a id="syncLink" href="/download/invite.pdf"
                       onclick="document.getElementById('hiddenDl').click(); return false;">
                       ดาวน์โหลด
                    </a>
                    <a id="hiddenDl" href="/download/invite.pdf" download="invite.pdf"
                       style="display:none">hidden</a>
                  </td>
                </tr>
                <tr>
                  <td>2</td>
                  <td>เอกสารประกวดราคา</td>
                  <td>15/06/2569</td>
                  <td>
                    <button type="button" data-toggle="modal" onclick="openPrimaryModal()">
                      ดาวน์โหลด
                    </button>
                  </td>
                </tr>
                """,
                extra_html="""
                <div id="primaryModal" class="modal fade" style="display:none">
                  <div class="modal-content">
                    <button type="button" class="close" onclick="closeModals()">ปิด</button>
                    <table>
                      <thead><tr><th>ลำดับ</th><th>รายการเอกสาร</th><th>ดาวน์โหลด</th></tr></thead>
                      <tbody>
                        <tr>
                          <td>1</td>
                          <td>ไฟล์ข้อกำหนดส่วนที่ 1</td>
                          <td><a href="/download/child_a.pdf" download="child_a.pdf">ดาวน์โหลด</a></td>
                        </tr>
                        <tr>
                          <td>2</td>
                          <td>ไฟล์แบบรูปรายการ</td>
                          <td><a href="/download/child_b.zip" download="child_b.zip">ดาวน์โหลด</a></td>
                        </tr>
                        <tr>
                          <td>3</td>
                          <td>ไฟล์แนบเพิ่มเติม</td>
                          <td><button type="button" data-toggle="modal" onclick="openNestedModal()">ดาวน์โหลด</button></td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                </div>
                <div id="nestedModal" class="modal fade" style="display:none">
                  <div class="modal-content">
                    <button type="button" class="close" onclick="closeNested()">ปิด</button>
                    <table>
                      <thead><tr><th>ลำดับ</th><th>รายการเอกสารย่อย</th><th>ดาวน์โหลด</th></tr></thead>
                      <tbody>
                        <tr>
                          <td>1</td>
                          <td>เอกสารแนบท้าย</td>
                          <td><a href="/download/nested.pdf" download="nested.pdf">ดาวน์โหลด</a></td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                </div>
                """,
                extra_script="""
                function openPrimaryModal() {
                  const m = document.getElementById('primaryModal');
                  m.classList.add('show');
                  m.style.display = 'block';
                }
                function openNestedModal() {
                  const p = document.getElementById('primaryModal');
                  p.classList.remove('show');
                  p.style.display = 'none';
                  const n = document.getElementById('nestedModal');
                  n.classList.add('show');
                  n.style.display = 'block';
                }
                function closeNested() {
                  const n = document.getElementById('nestedModal');
                  n.classList.remove('show');
                  n.style.display = 'none';
                  const p = document.getElementById('primaryModal');
                  p.classList.add('show');
                  p.style.display = 'block';
                }
                function closeModals() {
                  ['primaryModal', 'nestedModal'].forEach((id) => {
                    const m = document.getElementById(id);
                    m.classList.remove('show');
                    m.style.display = 'none';
                  });
                }
                """,
            ),
        },
    )
    state.register(
        "/download/invite.pdf",
        {
            "headers": {
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="invite.pdf"',
            },
            "body": _TOR_PDF,
        },
    )
    state.register(
        "/download/child_a.pdf",
        {
            "headers": {
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="child_a.pdf"',
            },
            "body": _CHILD_A_PDF,
        },
    )
    state.register(
        "/download/child_b.zip",
        {
            "headers": {
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="child_b.zip"',
            },
            "body": _CHILD_B_ZIP,
        },
    )
    state.register(
        "/download/nested.pdf",
        {
            "headers": {
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="nested.pdf"',
            },
            "body": _NESTED_PDF,
        },
    )

    page = context.new_page()
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail", wait_until="domcontentloaded"
    )

    started = time.monotonic()
    result = downloads.collect_downloaded_documents(page, timeout_s=20.0)
    elapsed = time.monotonic() - started

    assert result.is_complete is True
    assert elapsed < 12.0, f"Modal flow stalled unexpectedly: {elapsed:.2f}s"
    digests = {art.sha256 for art in result.artifacts}
    assert digests == {
        _sha256(_TOR_PDF),
        _sha256(_CHILD_A_PDF),
        _sha256(_CHILD_B_ZIP),
        _sha256(_NESTED_PDF),
    }


def test_pw_t12_popup_subsequent_download_delayed_blob_and_same_page_viewer(
    isolated_context: tuple[Any, _FixtureState, int],
) -> None:
    """T12 / R1 / R2 / R14: popup-then-download, delayed about:blank -> blob PDF, and ShowHTMLFile."""
    context, state, port = isolated_context
    blob_b64 = __import__("base64").b64encode(_BLOB_PDF).decode("ascii")

    state.register(
        "/egp2procmainWeb/detail",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td>
                    <a href="#" onclick="window.open('/popup-trigger', '_blank'); return false;">
                      ดาวน์โหลด
                    </a>
                  </td>
                </tr>
                <tr>
                  <td>2</td>
                  <td>ประกาศเชิญชวน</td>
                  <td>15/06/2569</td>
                  <td>
                    <a href="#" onclick="openDelayedBlob(); return false;">ดาวน์โหลด</a>
                  </td>
                </tr>
                <tr>
                  <td>3</td>
                  <td>เอกสารประกวดราคา</td>
                  <td>15/06/2569</td>
                  <td>
                    <a href="/egp2procmainWeb/ShowHTMLFile?id=123">ดาวน์โหลด</a>
                  </td>
                </tr>
                """,
                extra_script="""
                function openDelayedBlob() {
                  const win = window.open('about:blank', '_blank');
                  setTimeout(() => {
                    if (win && !win.closed) {
                      win.location.href = '/blob-viewer';
                    }
                  }, 250);
                }
                """,
            ),
        },
    )
    state.register(
        "/popup-trigger",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": """<!doctype html><html><body><p>Preparing download...</p>
            <script>setTimeout(() => { window.location.href = '/download/popup.zip'; }, 150);</script>
            </body></html>""",
        },
    )
    state.register(
        "/download/popup.zip",
        {
            "headers": {
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="popup.zip"',
            },
            "body": _POPUP_ZIP,
        },
    )
    state.register(
        "/blob-viewer",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": f"""<!doctype html><html><body>
            <script>
              const raw = atob('{blob_b64}');
              const arr = new Uint8Array(raw.length);
              for (let i = 0; i < raw.length; i++) arr[i] = raw.charCodeAt(i);
              const blob = new Blob([arr], {{ type: 'application/pdf' }});
              const url = URL.createObjectURL(blob);
              window.location.href = url;
            </script></body></html>""",
        },
    )
    state.register(
        "/egp2procmainWeb/ShowHTMLFile",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": """<!doctype html><html><body>
            <h1>เอกสารประกวดราคา (ShowHTMLFile)</h1>
            <p>รายละเอียดขอบเขตงานสำหรับการทดสอบ</p>
            </body></html>""",
        },
    )

    page = context.new_page()
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail", wait_until="domcontentloaded"
    )

    result = downloads.collect_downloaded_documents(page, timeout_s=25.0)
    assert result.is_complete is True
    assert len(result) == 3
    digests = {art.sha256 for art in result.artifacts}
    assert _sha256(_POPUP_ZIP) in digests
    assert _sha256(_BLOB_PDF) in digests
    assert any(
        art.verified_format == "pdf" and art.sha256 != _sha256(_BLOB_PDF)
        for art in result.artifacts
    )
    # All owned popups closed; only primary page remains.
    assert len(context.pages) == 1
    assert context.pages[0] is page


def test_pw_t13_simultaneous_response_and_download_same_valid_invalid_and_conflict(
    isolated_context: tuple[Any, _FixtureState, int],
) -> None:
    """T13 / R4 / R5 / R7 / B4: real Chromium simultaneous response + download resolution."""
    context, state, port = isolated_context

    # (a) Same-digest collapse: fetch + native download with identical bytes
    state.register(
        "/egp2procmainWeb/detail-same",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td>
                    <a href="/download/pricing.zip"
                       onclick="fetch('/api/same.zip'); return true;">ดาวน์โหลด</a>
                  </td>
                </tr>
                """
            ),
        },
    )
    state.register(
        "/download/pricing.zip",
        {
            "headers": {
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="pricing.zip"',
            },
            "body": _PRICING_ZIP,
        },
    )
    state.register(
        "/api/same.zip",
        {
            "headers": {
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="pricing.zip"',
            },
            "body": _PRICING_ZIP,
        },
    )

    page = context.new_page()
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail-same", wait_until="domcontentloaded"
    )
    res_same = downloads.collect_downloaded_documents(page, timeout_s=15.0)
    assert res_same.is_complete is True
    assert len(res_same) == 1
    assert res_same.artifacts[0].sha256 == _sha256(_PRICING_ZIP)
    channels_same = {
        ch.get("channel")
        for ev in res_same.acquisition_evidence
        for ch in ev.get("channels", [])  # type: ignore[union-attr]
    }
    assert {"native_download", "response"} <= channels_same

    # (b) Valid native download + invalid HTTP 500 HTML response -> valid settles, invalid retained
    state.register(
        "/egp2procmainWeb/detail-mixed",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td>
                    <a href="/download/pricing.zip"
                       onclick="fetch('/api/broken.zip'); return true;">ดาวน์โหลด</a>
                  </td>
                </tr>
                """
            ),
        },
    )
    state.register(
        "/api/broken.zip",
        {
            "status": 500,
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _HTML_ERROR,
        },
    )
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail-mixed", wait_until="domcontentloaded"
    )
    res_mixed = downloads.collect_downloaded_documents(page, timeout_s=15.0)
    assert res_mixed.is_complete is True
    assert len(res_mixed) == 1
    assert res_mixed.artifacts[0].sha256 == _sha256(_PRICING_ZIP)
    assert any(
        ch.get("channel") == "response"
        and ch.get("valid") is False
        and ch.get("failure_reason") == "error_payload"
        for ev in res_mixed.acquisition_evidence
        for ch in ev.get("channels", [])  # type: ignore[union-attr]
    )

    # (c) Ambiguous different digests: native ZIP arrives immediately, valid PDF fetch arrives after 300ms (B4!)
    state.register(
        "/egp2procmainWeb/detail-conflict",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td>
                    <a href="/download/pricing.zip"
                       onclick="fetch('/api/delayed-alt.pdf'); return true;">ดาวน์โหลด</a>
                  </td>
                </tr>
                """
            ),
        },
    )
    state.register(
        "/api/delayed-alt.pdf",
        {
            "delay_s": 0.35,
            "headers": {
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="alt.pdf"',
            },
            "body": _TOR_PDF,
        },
    )
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail-conflict",
        wait_until="domcontentloaded",
    )
    res_conflict = downloads.collect_downloaded_documents(
        page, timeout_s=15.0, max_attempts=1
    )
    assert res_conflict.is_complete is False
    assert res_conflict.status == "failed"
    assert len(res_conflict) == 0
    assert any(
        outcome.reason == "ambiguous_channel_conflict"
        for outcome in res_conflict.target_outcomes
    )
    quarantined = {
        digest
        for ev in res_conflict.acquisition_evidence
        for digest in ev.get("quarantined_digests", [])  # type: ignore[union-attr]
    }
    assert quarantined == {_sha256(_PRICING_ZIP), _sha256(_TOR_PDF)}


def test_pw_t14_empty_then_valid_retry_expired_path_save_as_and_missing_modal(
    isolated_context: tuple[Any, _FixtureState, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T14 / R9 / R10 / B15: empty-then-valid retry, real save_as fallback, and Swal missing modal."""
    context, state, port = isolated_context
    state.register(
        "/egp2procmainWeb/detail",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td><a href="/download/flaky.zip">ดาวน์โหลด</a></td>
                </tr>
                <tr>
                  <td>2</td>
                  <td>ประกาศเชิญชวน</td>
                  <td>15/06/2569</td>
                  <td><a href="#" onclick="showMissingModal(); return false;">ดาวน์โหลด</a></td>
                </tr>
                <tr>
                  <td>3</td>
                  <td>เอกสารประกวดราคา</td>
                  <td>15/06/2569</td>
                  <td><a href="/download/tor-save-as.pdf">ดาวน์โหลด</a></td>
                </tr>
                """,
                extra_html="""
                <div id="missingModal" class="swal2-popup" style="display:none">
                  <div class="swal2-html-container">E4514 : ค้นหาไฟล์เอกสารไม่พบ</div>
                  <button type="button" class="swal2-confirm" onclick="hideMissingModal()">ตกลง</button>
                </div>
                """,
                extra_script="""
                window._missingClicks = 0;
                function showMissingModal() {
                  window._missingClicks += 1;
                  document.getElementById('missingModal').style.display = 'block';
                }
                function hideMissingModal() {
                  document.getElementById('missingModal').style.display = 'none';
                }
                """,
            ),
        },
    )

    def _flaky_zip(hit: int, _q: str, _h: str) -> dict[str, object]:
        return {
            "headers": {
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="flaky.zip"',
            },
            "body": b"" if hit == 1 else _PRICING_ZIP,
        }

    state.register("/download/flaky.zip", _flaky_zip)
    state.register(
        "/download/tor-save-as.pdf",
        {
            "headers": {
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="tor-save-as.pdf"',
            },
            "body": _TOR_PDF,
        },
    )

    # Simulate expired download.path() ONLY for tor-save-as.pdf while real Chromium save_as() succeeds!
    from playwright.sync_api import Download

    orig_path = Download.path
    created_temp_dirs: list[Path] = []
    orig_temp_dir = downloads._safe_download_temp_dir

    def _tracking_temp_dir():
        td = orig_temp_dir()
        created_temp_dirs.append(Path(td.name))
        return td

    def _expired_path_for_tor(self: Download):
        if self.suggested_filename == "tor-save-as.pdf":
            raise RuntimeError("temporary download path expired")
        return orig_path(self)

    monkeypatch.setattr(Download, "path", _expired_path_for_tor)
    monkeypatch.setattr(downloads, "_safe_download_temp_dir", _tracking_temp_dir)

    page = context.new_page()
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail", wait_until="domcontentloaded"
    )

    result = downloads.collect_downloaded_documents(page, timeout_s=20.0)
    assert result.is_complete is False  # Missing-file modal stays explicit!
    assert state.hits_for("/download/flaky.zip") == 2
    assert (
        page.evaluate("() => window._missingClicks") == 1
    )  # Zero retries on deterministic missing modal!

    digests = {art.sha256 for art in result.artifacts}
    assert digests == {_sha256(_PRICING_ZIP), _sha256(_TOR_PDF)}
    assert any(
        o.target_key == "ประกาศเชิญชวน"
        and o.status == "unavailable"
        and o.reason == "source_missing"
        for o in result.target_outcomes
    )
    # Attempt 1 invalid ("empty") evidence for flaky.zip retained alongside attempt 2 valid!
    assert any(
        ev.get("target_key") == "ประกาศราคากลาง" and ev.get("status") == "invalid"
        for ev in result.acquisition_evidence
    )
    assert any(
        ev.get("target_key") == "ประกาศราคากลาง" and ev.get("status") == "valid"
        for ev in result.acquisition_evidence
    )
    # Every save_as temp directory created was cleaned up on exit!
    assert len(created_temp_dirs) >= 1
    assert all(not path.exists() for path in created_temp_dirs)


def test_pw_t15_multiple_children_same_filename_different_bytes_and_same_digest_targets(
    isolated_context: tuple[Any, _FixtureState, int],
) -> None:
    """T15 / R6 / B14: same filename with different bytes + distinct targets with same digest."""
    context, state, port = isolated_context
    state.register(
        "/egp2procmainWeb/detail",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td><a href="/download/shared.zip">ดาวน์โหลด</a></td>
                </tr>
                <tr>
                  <td>2</td>
                  <td>ประกาศเชิญชวน</td>
                  <td>15/06/2569</td>
                  <td><a href="/download/shared.zip">ดาวน์โหลด</a></td>
                </tr>
                <tr>
                  <td>3</td>
                  <td>เอกสารประกวดราคา</td>
                  <td>15/06/2569</td>
                  <td><button type="button" data-toggle="modal" onclick="openSameNameModal()">ดาวน์โหลด</button></td>
                </tr>
                """,
                extra_html="""
                <div id="sameNameModal" class="modal fade" style="display:none">
                  <div class="modal-content">
                    <button type="button" class="close" onclick="closeModal()">ปิด</button>
                    <table>
                      <thead><tr><th>ลำดับ</th><th>รายการเอกสาร</th><th>ดาวน์โหลด</th></tr></thead>
                      <tbody>
                        <tr>
                          <td>1</td>
                          <td>spec.pdf</td>
                          <td><a href="/download/same-name-1">ดาวน์โหลด</a></td>
                        </tr>
                        <tr>
                          <td>2</td>
                          <td>spec.pdf</td>
                          <td><a href="/download/same-name-2">ดาวน์โหลด</a></td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                </div>
                """,
                extra_script="""
                function openSameNameModal() {
                  const m = document.getElementById('sameNameModal');
                  m.classList.add('show');
                  m.style.display = 'block';
                }
                function closeModal() {
                  const m = document.getElementById('sameNameModal');
                  m.classList.remove('show');
                  m.style.display = 'none';
                }
                """,
            ),
        },
    )
    state.register(
        "/download/shared.zip",
        {
            "headers": {
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="shared.zip"',
            },
            "body": _PRICING_ZIP,
        },
    )
    state.register(
        "/download/same-name-1",
        {
            "headers": {
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="spec.pdf"',
            },
            "body": _SAME_NAME_PDF_1,
        },
    )
    state.register(
        "/download/same-name-2",
        {
            "headers": {
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="spec.pdf"',
            },
            "body": _SAME_NAME_PDF_2,
        },
    )

    page = context.new_page()
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail", wait_until="domcontentloaded"
    )

    result = downloads.collect_downloaded_documents(page, timeout_s=20.0)
    assert result.is_complete is True
    # 2 distinct source labels sharing _PRICING_ZIP + 2 distinct spec.pdf payloads = 4 artifacts
    assert len(result) == 4
    digests = {art.sha256 for art in result.artifacts}
    assert digests == {
        _sha256(_PRICING_ZIP),
        _sha256(_SAME_NAME_PDF_1),
        _sha256(_SAME_NAME_PDF_2),
    }
    valid_outcomes = [o for o in result.target_outcomes if o.status == "valid"]
    assert len(valid_outcomes) == 4
    assert {o.target_key for o in valid_outcomes} == {
        "ประกาศราคากลาง",
        "ประกาศเชิญชวน",
        "เอกสารประกวดราคา",
    }


def test_pw_t16_unrelated_tab_and_background_popup_preserved_without_contamination(
    isolated_context: tuple[Any, _FixtureState, int],
) -> None:
    """T16 / R8 / R11 / B1 / B16: unrelated pre-existing tab opening another tab survives & never contaminates."""
    context, state, port = isolated_context
    state.register(
        "/unrelated-home",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": """<!doctype html><html><body>
            <button id="openChild" onclick="window.open('/unrelated-pdf', '_blank')">open</button>
            </body></html>""",
        },
    )
    state.register(
        "/unrelated-pdf",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": """<!doctype html><html><body>
            <a id="bgDl" href="/download/unrelated.pdf">unrelated</a>
            <script>setTimeout(() => { document.getElementById('bgDl').click(); }, 50);</script>
            </body></html>""",
        },
    )
    state.register(
        "/download/unrelated.pdf",
        {
            "headers": {
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="unrelated.pdf"',
            },
            "body": _UNRELATED_PDF,
        },
    )
    state.register(
        "/egp2procmainWeb/detail",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>เอกสารประกวดราคา</td>
                  <td>15/06/2569</td>
                  <td><a href="/download/tor.pdf">ดาวน์โหลด</a></td>
                </tr>
                """
            ),
        },
    )
    state.register(
        "/download/tor.pdf",
        {
            "delay_s": 0.25,
            "headers": {
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="tor.pdf"',
            },
            "body": _TOR_PDF,
        },
    )

    unrelated_tab = context.new_page()
    unrelated_tab.goto(
        f"{_base_url(port)}/unrelated-home", wait_until="domcontentloaded"
    )
    # Schedule the unrelated tab to open a sibling tab while primary collection is running!
    unrelated_tab.evaluate(
        "() => setTimeout(() => window.open('/unrelated-pdf', '_blank'), 100)"
    )

    primary_page = context.new_page()
    primary_page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail", wait_until="domcontentloaded"
    )

    result = downloads.collect_downloaded_documents(primary_page, timeout_s=15.0)
    assert result.is_complete is True
    assert len(result) == 1
    assert result.artifacts[0].sha256 == _sha256(_TOR_PDF)
    # Neither unrelated tab nor its child was closed, and primary page stays open!
    assert not unrelated_tab.is_closed()
    assert not primary_page.is_closed()
    assert len(context.pages) >= 2


def test_pw_t17_deadline_and_cooperative_cancellation(
    isolated_context: tuple[Any, _FixtureState, int],
) -> None:
    """T17 / R3 / R11 / B6 / B7: bounded shared deadline and cooperative cancellation."""
    context, state, port = isolated_context
    state.register(
        "/egp2procmainWeb/detail-slow",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td><a href="#" onclick="fetch('/download/slow.zip'); return false;">ดาวน์โหลด</a></td>
                </tr>
                """
            ),
        },
    )
    state.register(
        "/download/slow.zip",
        {
            "delay_s": 3.0,
            "headers": {
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="slow.zip"',
            },
            "body": _PRICING_ZIP,
        },
    )

    page = context.new_page()
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail-slow", wait_until="domcontentloaded"
    )

    started = time.monotonic()
    res_timeout = downloads.collect_downloaded_documents(
        page, timeout_s=0.6, max_attempts=1
    )
    elapsed = time.monotonic() - started
    assert res_timeout.is_complete is False
    assert res_timeout.status == "timeout"
    assert elapsed < 2.5

    # Cooperative cancellation via cancellation_event -> lease_lost
    cancel_evt = threading.Event()
    timer = threading.Timer(0.2, cancel_evt.set)
    timer.start()
    try:
        res_cancel = downloads.collect_downloaded_documents(
            page, timeout_s=10.0, cancellation_event=cancel_evt, max_attempts=1
        )
    finally:
        timer.cancel()
    assert res_cancel.is_complete is False
    assert res_cancel.status == "timeout"
    assert any(o.reason == "lease_lost" for o in res_cancel.target_outcomes)
    assert len(context.pages) == 1


def test_pw_t18_disallowed_redirect_rejection_and_sanitized_evidence(
    isolated_context: tuple[Any, _FixtureState, int],
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """T18 / R12 / R13 / B9 / B17: allowed->evil->allowed redirect rejected & zero secrets leaked."""
    context, state, port = isolated_context
    state.register(
        "/egp2procmainWeb/detail",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td>
                    <a href="#" onclick="fetch('/redirect-to-evil.pdf'); return false;">ดาวน์โหลด</a>
                  </td>
                </tr>
                """
            ),
        },
    )
    state.register(
        "/redirect-to-evil.pdf",
        {
            "status": 302,
            "headers": {
                "Location": f"{_base_url(port, host=_DISALLOWED_FIXTURE_HOST)}/bounce.pdf?token=EVIL_SECRET",
                "Access-Control-Allow-Origin": "*",
            },
            "body": b"",
        },
    )
    state.register(
        "/bounce.pdf",
        {
            "status": 302,
            "headers": {
                "Location": f"{_base_url(port)}/final-after-evil.pdf?token=FINAL_SECRET",
                "Access-Control-Allow-Origin": "*",
            },
            "body": b"",
        },
    )
    state.register(
        "/final-after-evil.pdf",
        {
            "headers": {
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="final.pdf"',
                "Access-Control-Allow-Origin": "*",
            },
            "body": _TOR_PDF,
        },
    )

    page = context.new_page()
    secret_detail_url = (
        f"{_base_url(port)}/egp2procmainWeb/detail"
        ";jsessionid=TOPSECRET_SESSION?token=LEAK_QUERY_TOKEN"
    )
    page.goto(secret_detail_url, wait_until="domcontentloaded")

    caplog.set_level(logging.DEBUG, logger="egp_worker.browser_downloads")
    result = downloads.collect_downloaded_documents(
        page, timeout_s=10.0, max_attempts=1
    )

    assert result.is_complete is False
    assert len(result) == 0
    assert state.hits_for("/redirect-to-evil.pdf") >= 1
    assert state.hits_for("/bounce.pdf") >= 1
    assert state.hits_for("/final-after-evil.pdf") >= 1
    assert any(
        o.reason == "disallowed_download_url" for o in result.target_outcomes
    ) or any(
        ch.get("failure_reason") == "disallowed_download_url"
        for ev in result.acquisition_evidence
        for ch in ev.get("channels", [])  # type: ignore[union-attr]
    )

    # Verify zero secret leakage across evidence, outcomes, logs, and stdout (R13 / B17).
    captured = capsys.readouterr()
    rendered_all = "\n".join(
        [
            repr(result.acquisition_evidence),
            repr([o.to_summary_dict() for o in result.target_outcomes]),
            captured.out,
            captured.err,
            "\n".join(f"{rec.getMessage()} {rec.__dict__}" for rec in caplog.records),
        ]
    )
    for forbidden in (
        "TOPSECRET_SESSION",
        "LEAK_QUERY_TOKEN",
        "EVIL_SECRET",
        "FINAL_SECRET",
    ):
        assert forbidden not in rendered_all


def test_pw_r1_native_download_disallowed_bounce_and_disallowed_popup_rejected(
    isolated_context: tuple[Any, _FixtureState, int],
) -> None:
    """G1 (C1 / C2-R1-01) & G2 (C2): native <a href> allowed->evil->allowed bounce and evil popup rejected."""
    context, state, port = isolated_context
    state.register(
        "/egp2procmainWeb/detail-evil",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td><a href="/native-bounce">ดาวน์โหลด</a></td>
                </tr>
                <tr>
                  <td>2</td>
                  <td>ประกาศเชิญชวน</td>
                  <td>15/06/2569</td>
                  <td><a href="#" onclick="openEvilPopup(); return false;">ดาวน์โหลด</a></td>
                </tr>
                """,
                extra_script=f"""
                function openEvilPopup() {{
                  window.open('{_base_url(port, host=_DISALLOWED_FIXTURE_HOST)}/evil-inline.pdf', '_blank');
                }}
                """,
            ),
        },
    )
    state.register(
        "/native-bounce",
        {
            "status": 302,
            "headers": {
                "Location": f"{_base_url(port, host=_DISALLOWED_FIXTURE_HOST)}/mid-hop",
            },
            "body": b"",
        },
    )
    state.register(
        "/mid-hop",
        {
            "status": 302,
            "headers": {
                "Location": f"{_base_url(port)}/final-native-attachment",
            },
            "body": b"",
        },
    )
    state.register(
        "/final-native-attachment",
        {
            "headers": {
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="bounced.zip"',
            },
            "body": _PRICING_ZIP,
        },
    )
    state.register(
        "/evil-inline.pdf",
        {
            "headers": {"Content-Type": "application/pdf"},
            "body": _TOR_PDF,
        },
    )

    page = context.new_page()
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail-evil", wait_until="domcontentloaded"
    )
    result = downloads.collect_downloaded_documents(
        page, timeout_s=15.0, max_attempts=1
    )

    assert result.is_complete is False
    assert len(result) == 0
    assert state.hits_for("/mid-hop") >= 1
    disallowed_targets = [
        o.target_key
        for o in result.target_outcomes
        if o.reason == "disallowed_download_url"
    ]
    assert "ประกาศราคากลาง" in disallowed_targets
    assert "ประกาศเชิญชวน" in disallowed_targets
    assert len(context.pages) == 1


def test_pw_r1_download_url_ui_flows_non_retryable_format_and_background_fetch(
    isolated_context: tuple[Any, _FixtureState, int],
) -> None:
    """G3 (C2-R1-02), G4 (C2-R1-03), G12d (B-T19): HTML/302/404-E4514 /download paths, non-retryable format, and bg fetch."""
    context, state, port = isolated_context
    state.register(
        "/egp2procmainWeb/detail-ui",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td><a href="#" onclick="window.open('/download/popup-shell', '_blank'); return false;">ดาวน์โหลด</a></td>
                </tr>
                <tr>
                  <td>2</td>
                  <td>ประกาศเชิญชวน</td>
                  <td>15/06/2569</td>
                  <td><a href="#" onclick="trigger404Missing(); return false;">ดาวน์โหลด</a></td>
                </tr>
                <tr>
                  <td>3</td>
                  <td>เอกสารประกวดราคา</td>
                  <td>15/06/2569</td>
                  <td><a href="/download/redirect-to-viewer">ดาวน์โหลด</a></td>
                </tr>
                """,
                extra_html="""
                <div id="missing404" class="swal2-popup" style="display:none">
                  <div class="swal2-html-container">E4514 : ค้นหาไฟล์เอกสารไม่พบ</div>
                  <button type="button" class="swal2-confirm" onclick="this.parentElement.style.display='none'">ตกลง</button>
                </div>
                """,
                extra_script="""
                window._missing404Clicks = 0;
                function trigger404Missing() {
                  window._missing404Clicks += 1;
                  fetch('/downloadFile?id=404').finally(() => {
                    document.getElementById('missing404').style.display = 'block';
                  });
                }
                """,
            ),
        },
    )
    state.register(
        "/download/popup-shell",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": """<!doctype html><html><body><p>Shell</p>
            <script>setTimeout(() => { window.location.href = '/download/popup-shell.zip'; }, 150);</script>
            </body></html>""",
        },
    )
    state.register(
        "/download/popup-shell.zip",
        {
            "headers": {
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="popup-shell.zip"',
            },
            "body": _POPUP_ZIP,
        },
    )
    state.register(
        "/downloadFile",
        {
            "status": 404,
            "headers": {"Content-Type": "application/json"},
            "body": '{"code":"E4514","message":"not found"}',
        },
    )
    state.register(
        "/download/redirect-to-viewer",
        {
            "status": 302,
            "headers": {
                "Location": f"{_base_url(port)}/egp2procmainWeb/ShowHTMLFile?id=99"
            },
            "body": b"",
        },
    )
    state.register(
        "/egp2procmainWeb/ShowHTMLFile",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": "<!doctype html><html><body><h1>Redirected ShowHTMLFile</h1></body></html>",
        },
    )

    page = context.new_page()
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail-ui", wait_until="domcontentloaded"
    )
    res_ui = downloads.collect_downloaded_documents(page, timeout_s=20.0)
    assert res_ui.is_complete is False  # E4514 stays explicit
    # Server hit counter proves zero retries on 404 -> E4514 (unaffected by later ShowHTMLFile go_back).
    assert state.hits_for("/downloadFile") == 1
    assert any(
        o.target_key == "ประกาศเชิญชวน"
        and o.status == "unavailable"
        and o.reason == "source_missing"
        for o in res_ui.target_outcomes
    )
    assert _sha256(_POPUP_ZIP) in {a.sha256 for a in res_ui.artifacts}
    assert any(a.verified_format == "pdf" for a in res_ui.artifacts)

    # Non-retryable extension_mismatch attachment (ZIP bytes named fake.pdf) -> hits == 1 (zero retries)!
    state.register(
        "/egp2procmainWeb/detail-fmt",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td><a href="/download/spoof-ext">ดาวน์โหลด</a></td>
                </tr>
                """
            ),
        },
    )
    state.register(
        "/download/spoof-ext",
        {
            "headers": {
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="fake.pdf"',
            },
            "body": _PRICING_ZIP,
        },
    )
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail-fmt", wait_until="domcontentloaded"
    )
    res_fmt = downloads.collect_downloaded_documents(
        page, timeout_s=15.0, max_attempts=3
    )
    assert res_fmt.is_complete is False
    assert len(res_fmt) == 0
    assert state.hits_for("/download/spoof-ext") == 1
    assert any(
        o.target_key == "ประกาศราคากลาง" and o.reason == "extension_mismatch"
        for o in res_fmt.target_outcomes
    )

    # B-T19: same-page pre-scheduled background fetch('/bg/report.pdf') during <a href="#"> native ZIP download.
    state.register(
        "/egp2procmainWeb/detail-bg",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td>
                    <a href="#" onclick="startZipAndBg(); return false;">ดาวน์โหลด</a>
                    <a id="realZipLink" href="/download/real-bg.zip" style="display:none">zip</a>
                  </td>
                </tr>
                """,
                extra_script="""
                function startZipAndBg() {
                  document.getElementById('realZipLink').click();
                  setTimeout(() => { fetch('/bg/report.pdf'); }, 30);
                }
                """,
            ),
        },
    )
    state.register(
        "/download/real-bg.zip",
        {
            "headers": {
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="real-bg.zip"',
            },
            "body": _PRICING_ZIP,
        },
    )
    state.register(
        "/bg/report.pdf",
        {
            "headers": {"Content-Type": "application/pdf"},
            "body": _UNRELATED_PDF,
        },
    )
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail-bg", wait_until="domcontentloaded"
    )
    res_bg = downloads.collect_downloaded_documents(page, timeout_s=15.0)
    assert res_bg.is_complete is True
    assert len(res_bg) == 1
    assert res_bg.artifacts[0].sha256 == _sha256(_PRICING_ZIP)


def test_pw_r1_draft_tor_delayed_subpage_navigation_avoids_detail_table_and_8s_stall(
    isolated_context: tuple[Any, _FixtureState, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """G5 (H1), G8 (H4 / C2-R1-08), G11 (C2-R1-07): delayed subpage table + zero 8s modal stall + Linux discovery."""
    # G11: Verify _discover_cached_chromium_executable finds Linux linux64 layout.
    linux_bin = tmp_path / "chromium-1254" / "chrome-linux64" / "chrome"
    linux_bin.parent.mkdir(parents=True)
    linux_bin.write_text("#!/bin/sh\nexit 0\n")
    linux_bin.chmod(0o755)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    monkeypatch.delenv("EGP_BROWSER_CHROME_PATH", raising=False)
    assert _discover_cached_chromium_executable() == str(linux_bin)

    context, state, port = isolated_context
    state.register(
        "/egp2procmainWeb/detail-draft",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ร่างเอกสารประกวดราคา</td>
                  <td>15/06/2569</td>
                  <td><a href="/subpage-tor-list">ดาวน์โหลด</a></td>
                </tr>
                <tr>
                  <td>2</td>
                  <td>ประกาศเชิญชวน</td>
                  <td>15/06/2569</td>
                  <td><a href="/download/sibling-invite.pdf">ดาวน์โหลด</a></td>
                </tr>
                """
            ),
        },
    )
    state.register(
        "/subpage-tor-list",
        {
            "delay_s": 0.35,
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>tor_part1.pdf</td>
                  <td>15/06/2569</td>
                  <td><a href="/download/sub-tor1.pdf">ดาวน์โหลด</a></td>
                </tr>
                <tr>
                  <td>2</td>
                  <td>tor_part2.zip</td>
                  <td>15/06/2569</td>
                  <td><a href="/download/sub-tor2.zip">ดาวน์โหลด</a></td>
                </tr>
                """,
                extra_html='<button type="button" onclick="window.history.back()">ย้อนกลับ</button>',
            ),
        },
    )
    state.register(
        "/download/sub-tor1.pdf",
        {
            "headers": {
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="tor_part1.pdf"',
            },
            "body": _CHILD_A_PDF,
        },
    )
    state.register(
        "/download/sub-tor2.zip",
        {
            "headers": {
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="tor_part2.zip"',
            },
            "body": _CHILD_B_ZIP,
        },
    )
    state.register(
        "/download/sibling-invite.pdf",
        {
            "headers": {
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="sibling-invite.pdf"',
            },
            "body": _TOR_PDF,
        },
    )

    page = context.new_page()
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail-draft", wait_until="domcontentloaded"
    )

    wait_selectors: list[str] = []
    orig_wait_for_selector = page.wait_for_selector

    def _spy_wait_for_selector(selector: str, *args: Any, **kwargs: Any) -> Any:
        wait_selectors.append(selector)
        return orig_wait_for_selector(selector, *args, **kwargs)

    monkeypatch.setattr(page, "wait_for_selector", _spy_wait_for_selector)

    modal_lookup_durations: list[float] = []
    orig_find_modal = downloads._find_modal_with_downloads

    def _spy_find_modal(p: Any) -> Any:
        t0 = time.monotonic()
        try:
            return orig_find_modal(p)
        finally:
            modal_lookup_durations.append(time.monotonic() - t0)

    monkeypatch.setattr(downloads, "_find_modal_with_downloads", _spy_find_modal)

    started = time.monotonic()
    result = downloads.collect_downloaded_documents(page, timeout_s=15.0)
    elapsed = time.monotonic() - started

    assert result.is_complete is True
    assert modal_lookup_durations, "Expected _find_modal_with_downloads to be exercised"
    assert max(modal_lookup_durations) < 1.0, (
        f"_find_modal_with_downloads stalled on subpage table: {modal_lookup_durations}"
    )
    assert not any(".modal.show" in sel for sel in wait_selectors), (
        f"Unexpected modal wait_for_selector during subpage flow: {wait_selectors}"
    )
    assert elapsed < 14.5, (
        f"Subpage flow exceeded budget (possible stall): {elapsed:.2f}s"
    )
    assert state.hits_for("/download/sibling-invite.pdf") == 1
    assert {art.sha256 for art in result.artifacts} == {
        _sha256(_CHILD_A_PDF),
        _sha256(_CHILD_B_ZIP),
        _sha256(_TOR_PDF),
    }


def test_pw_r2_h1_third_party_passive_subresources_and_child_iframe_do_not_poison_downloads(
    isolated_context: tuple[Any, _FixtureState, int],
) -> None:
    """R2-H1: third-party stylesheet/img/script/child-iframe never poison legitimate downloads; disallowed bounce still rejected."""
    context, state, port = isolated_context
    evil_origin = f"http://{_DISALLOWED_FIXTURE_HOST}:{port}"

    state.register(
        "/assets/third-party.css",
        {"headers": {"Content-Type": "text/css"}, "body": "body { color: #111; }"},
    )
    state.register(
        "/assets/pixel.png",
        {
            "headers": {"Content-Type": "image/png"},
            "body": b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR",
        },
    )
    state.register(
        "/assets/analytics.js",
        {
            "headers": {"Content-Type": "application/javascript"},
            "body": "window.__thirdPartyLoaded = true;",
        },
    )
    state.register(
        "/turnstile/widget",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": "<!doctype html><html><body><div>Turnstile</div></body></html>",
        },
    )
    state.register(
        "/egp2procmainWeb/detail-subres",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td>
                    <a href="/download/legit-pricing.zip"
                       onclick="injectThirdPartyAssets(); return true;">ดาวน์โหลด</a>
                  </td>
                </tr>
                <tr>
                  <td>2</td>
                  <td>ประกาศเชิญชวน</td>
                  <td>15/06/2569</td>
                  <td><a href="/egp2procmainWeb/ShowHTMLFile?id=subres">ดาวน์โหลด</a></td>
                </tr>
                <tr>
                  <td>3</td>
                  <td>เอกสารประกวดราคา</td>
                  <td>15/06/2569</td>
                  <td><button type="button" data-toggle="modal" onclick="openSubresModal()">ดาวน์โหลด</button></td>
                </tr>
                """,
                extra_html=f"""
                <link rel="stylesheet" href="{evil_origin}/assets/third-party.css">
                <img src="{evil_origin}/assets/pixel.png" alt="">
                <script src="{evil_origin}/assets/analytics.js"></script>
                <div id="subresModal" class="modal fade" style="display:none">
                  <div class="modal-content">
                    <button type="button" class="close" onclick="closeSubresModal()">ปิด</button>
                    <table>
                      <thead><tr><th>ลำดับ</th><th>รายการเอกสาร</th><th>ดาวน์โหลด</th></tr></thead>
                      <tbody>
                        <tr>
                          <td>1</td>
                          <td>modal_spec.pdf</td>
                          <td>
                            <a href="/download/legit-modal.pdf"
                               onclick="injectThirdPartyAssets(); return true;">ดาวน์โหลด</a>
                          </td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                </div>
                """,
                extra_script=f"""
                function injectThirdPartyAssets() {{
                  const ts = Date.now();
                  const css = document.createElement('link');
                  css.rel = 'stylesheet';
                  css.href = '{evil_origin}/assets/third-party.css?t=' + ts;
                  document.head.appendChild(css);
                  const img = new Image();
                  img.src = '{evil_origin}/assets/pixel.png?t=' + ts;
                  const scr = document.createElement('script');
                  scr.src = '{evil_origin}/assets/analytics.js?t=' + ts;
                  document.body.appendChild(scr);
                  const ifr = document.createElement('iframe');
                  ifr.src = '{evil_origin}/turnstile/widget?t=' + ts;
                  document.body.appendChild(ifr);
                }}
                function openSubresModal() {{
                  injectThirdPartyAssets();
                  const m = document.getElementById('subresModal');
                  m.classList.add('show');
                  m.style.display = 'block';
                }}
                function closeSubresModal() {{
                  const m = document.getElementById('subresModal');
                  m.classList.remove('show');
                  m.style.display = 'none';
                }}
                """,
            ),
        },
    )
    state.register(
        "/download/legit-pricing.zip",
        {
            "headers": {
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="legit-pricing.zip"',
            },
            "body": _PRICING_ZIP,
        },
    )
    state.register(
        "/download/legit-modal.pdf",
        {
            "headers": {
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="legit-modal.pdf"',
            },
            "body": _TOR_PDF,
        },
    )
    state.register(
        "/egp2procmainWeb/ShowHTMLFile",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": (
                "<!doctype html><html><head>"
                f'<link rel="stylesheet" href="{evil_origin}/assets/third-party.css">'
                "</head><body>"
                "<h1>ShowHTMLFile with Third-Party Subresources</h1>"
                f'<img src="{evil_origin}/assets/pixel.png">'
                f'<script src="{evil_origin}/assets/analytics.js"></script>'
                f'<iframe src="{evil_origin}/turnstile/widget"></iframe>'
                "</body></html>"
            ),
        },
    )

    page = context.new_page()
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail-subres",
        wait_until="domcontentloaded",
    )
    res_ok = downloads.collect_downloaded_documents(page, timeout_s=20.0)
    assert res_ok.is_complete is True
    assert {_sha256(_PRICING_ZIP), _sha256(_TOR_PDF)} <= {
        art.sha256 for art in res_ok.artifacts
    }
    assert len(res_ok) == 3  # ZIP + ShowHTMLFile PDF + modal PDF

    # Disallowed document/download redirect bounce (allowed -> evil -> allowed) MUST STILL be rejected!
    state.register(
        "/egp2procmainWeb/detail-subres-bounce",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td><a href="/download/bounce-start">ดาวน์โหลด</a></td>
                </tr>
                """,
                extra_html=f'<link rel="stylesheet" href="{evil_origin}/assets/third-party.css">',
            ),
        },
    )
    state.register(
        "/download/bounce-start",
        {
            "status": 302,
            "headers": {"Location": f"{evil_origin}/evil-hop-back"},
            "body": b"",
        },
    )
    state.register(
        "/evil-hop-back",
        {
            "status": 302,
            "headers": {"Location": f"{_base_url(port)}/download/legit-pricing.zip"},
            "body": b"",
        },
    )
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail-subres-bounce",
        wait_until="domcontentloaded",
    )
    res_bounce = downloads.collect_downloaded_documents(
        page, timeout_s=15.0, max_attempts=1
    )
    assert res_bounce.is_complete is False
    assert len(res_bounce) == 0
    assert any(
        o.reason == "disallowed_download_url" for o in res_bounce.target_outcomes
    )


def test_pw_r2_h2_inferred_onclick_native_attachment_survives_goto_download_abort(
    isolated_context: tuple[Any, _FixtureState, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2-H2: inferred onclick attachment URL survives Chromium Page.goto 'Download is starting' without limiter error."""
    context, state, port = isolated_context
    state.register(
        "/egp2procmainWeb/detail-inferred-att",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td>
                    <a href="javascript:void(0)"
                       onclick="noopHandler('/download/inferred-attachment.pdf'); return false;">ดาวน์โหลด</a>
                  </td>
                </tr>
                """,
                extra_script="function noopHandler(_url) { /* intentionally emits no signal on click */ }",
            ),
        },
    )
    state.register(
        "/download/inferred-attachment.pdf",
        {
            "headers": {
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="inferred-attachment.pdf"',
            },
            "body": _TOR_PDF,
        },
    )

    recorded_outcomes: list[str] = []
    limiter = downloads.get_default_rate_limiter()
    orig_record_outcome = limiter.record_outcome

    def _spy_record_outcome(outcome: str) -> None:
        recorded_outcomes.append(outcome)
        orig_record_outcome(outcome)

    monkeypatch.setattr(limiter, "record_outcome", _spy_record_outcome)

    page = context.new_page()
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail-inferred-att",
        wait_until="domcontentloaded",
    )
    btn = page.query_selector("tbody tr td:last-child a")
    assert btn is not None

    # Use short DOWNLOAD_EVENT_TIMEOUT so primary click no-signal finishes promptly and exercises inferred path.
    monkeypatch.setattr(downloads, "DOWNLOAD_EVENT_TIMEOUT", 600)
    res = downloads._handle_direct_or_page_download(page, btn, "ประกาศราคากลาง")
    assert res is not None and len(res) == 1
    assert _sha256(res[0]["file_bytes"]) == _sha256(_TOR_PDF)
    assert "error" not in recorded_outcomes
    assert state.hits_for("/download/inferred-attachment.pdf") == 1


def test_pw_r2_h3_hash_anchor_without_return_false_delayed_download_no_sibling_steal(
    isolated_context: tuple[Any, _FixtureState, int],
) -> None:
    """R2-H3: <a href='#'> without return false does not false-match subpage_table or steal sibling rows."""
    context, state, port = isolated_context
    state.register(
        "/egp2procmainWeb/detail-hash-delayed",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td>
                    <a href="#"
                       onclick="setTimeout(() => { window.location.href = '/download/delayed.zip'; }, 250)">ดาวน์โหลด</a>
                  </td>
                </tr>
                <tr>
                  <td>2</td>
                  <td>ประกาศเชิญชวน</td>
                  <td>15/06/2569</td>
                  <td><a href="/download/sibling-after-hash.pdf">ดาวน์โหลด</a></td>
                </tr>
                """
            ),
        },
    )
    state.register(
        "/download/delayed.zip",
        {
            "headers": {
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="delayed.zip"',
            },
            "body": _PRICING_ZIP,
        },
    )
    state.register(
        "/download/sibling-after-hash.pdf",
        {
            "headers": {
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="sibling-after-hash.pdf"',
            },
            "body": _TOR_PDF,
        },
    )

    page = context.new_page()
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail-hash-delayed",
        wait_until="domcontentloaded",
    )
    result = downloads.collect_downloaded_documents(page, timeout_s=15.0)
    assert result.is_complete is True
    assert state.hits_for("/download/delayed.zip") == 1
    assert state.hits_for("/download/sibling-after-hash.pdf") == 1
    assert {art.sha256 for art in result.artifacts} == {
        _sha256(_PRICING_ZIP),
        _sha256(_TOR_PDF),
    }


def test_pw_r2_m4_hash_anchor_inline_fetch_and_early_background_fetch_before_download(
    isolated_context: tuple[Any, _FixtureState, int],
) -> None:
    """R2-M4: raw '#' href allows inline fetch; early background fetch before <button> native download does not conflict."""
    context, state, port = isolated_context

    # 1. <a href="#" onclick="fetch('/api/inline-m4.pdf'); return false;"> succeeds.
    state.register(
        "/egp2procmainWeb/detail-m4-inline",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td>
                    <a href="#" onclick="fetch('/api/inline-m4.pdf'); return false;">ดาวน์โหลด</a>
                  </td>
                </tr>
                """
            ),
        },
    )
    state.register(
        "/api/inline-m4.pdf",
        {
            "headers": {"Content-Type": "application/pdf"},
            "body": _TOR_PDF,
        },
    )

    page = context.new_page()
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail-m4-inline",
        wait_until="domcontentloaded",
    )
    res_inline = downloads.collect_downloaded_documents(page, timeout_s=15.0)
    assert res_inline.is_complete is True
    assert len(res_inline) == 1
    assert res_inline.artifacts[0].sha256 == _sha256(_TOR_PDF)

    # 2. <button> where background fetch resolves BEFORE native download starts -> dl_paths filter re-applied cleanly.
    state.register(
        "/egp2procmainWeb/detail-m4-bg-before-dl",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td>
                    <button type="button" onclick="bgBeforeZip()">ดาวน์โหลด</button>
                    <a id="lateZipLink" href="/download/late-m4.zip" style="display:none">zip</a>
                  </td>
                </tr>
                """,
                extra_script="""
                function bgBeforeZip() {
                  fetch('/bg/early-m4.pdf');
                  setTimeout(() => {
                    document.getElementById('lateZipLink').click();
                  }, 80);
                }
                """,
            ),
        },
    )
    state.register(
        "/bg/early-m4.pdf",
        {
            "headers": {"Content-Type": "application/pdf"},
            "body": _UNRELATED_PDF,
        },
    )
    state.register(
        "/download/late-m4.zip",
        {
            "headers": {
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="late-m4.zip"',
            },
            "body": _PRICING_ZIP,
        },
    )

    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail-m4-bg-before-dl",
        wait_until="domcontentloaded",
    )
    res_bg_first = downloads.collect_downloaded_documents(page, timeout_s=15.0)
    assert res_bg_first.is_complete is True
    assert len(res_bg_first) == 1
    assert res_bg_first.artifacts[0].sha256 == _sha256(_PRICING_ZIP)

    # 3. R3-M2: <a href="" onclick="fetch('/api/inline-empty.pdf'); return false;"> preserves rawHref == "".
    state.register(
        "/egp2procmainWeb/detail-m4-empty-href",
        {
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": _detail_html(
                """
                <tr>
                  <td>1</td>
                  <td>ประกาศราคากลาง</td>
                  <td>15/06/2569</td>
                  <td>
                    <a href="" onclick="fetch('/api/inline-empty.pdf'); return false;">ดาวน์โหลด</a>
                  </td>
                </tr>
                """
            ),
        },
    )
    state.register(
        "/api/inline-empty.pdf",
        {
            "headers": {"Content-Type": "application/pdf"},
            "body": _TOR_PDF,
        },
    )
    page.goto(
        f"{_base_url(port)}/egp2procmainWeb/detail-m4-empty-href",
        wait_until="domcontentloaded",
    )
    empty_anchor = page.query_selector("tbody tr td:last-child a")
    assert empty_anchor is not None
    empty_meta = downloads._extract_click_metadata(empty_anchor)
    assert empty_meta.get("rawHref") == ""
    assert (
        downloads._expected_click_target_path(empty_meta, base_url=page.url)
        == "/api/inline-empty.pdf"
    )
    res_empty_href = downloads.collect_downloaded_documents(page, timeout_s=15.0)
    assert res_empty_href.is_complete is True
    assert len(res_empty_href) == 1
    assert res_empty_href.artifacts[0].sha256 == _sha256(_TOR_PDF)
