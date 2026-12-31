"""TDD: warmup_settings_from_env — build warm-up BrowserDiscoverySettings from env."""

from __future__ import annotations

import pytest

from egp_worker.warmup import warm_page, warmup_settings_from_env


class _FakePage:
    def __init__(self) -> None:
        self.gotos: list[str] = []

    def goto(self, url, **kwargs):
        self.gotos.append(url)


def test_requires_persistent_profile_dir() -> None:
    with pytest.raises(RuntimeError):
        warmup_settings_from_env({})


def test_reads_profile_dir_xvfb_and_proxy(tmp_path) -> None:
    s = warmup_settings_from_env(
        {
            "EGP_BROWSER_PERSISTENT_PROFILE_DIR": str(tmp_path / "warm"),
            "EGP_BROWSER_USE_XVFB": "true",
            "EGP_BROWSER_PROXY_SERVER": "http://proxy-relay:8118",
        }
    )
    assert str(s.browser_profile_dir).endswith("warm")
    assert s.use_xvfb is True
    assert s.proxy_server == "http://proxy-relay:8118"


def test_rejects_credentialed_proxy(tmp_path) -> None:
    with pytest.raises(RuntimeError):
        warmup_settings_from_env(
            {
                "EGP_BROWSER_PERSISTENT_PROFILE_DIR": str(tmp_path / "warm"),
                "EGP_BROWSER_PROXY_SERVER": "http://user:pass@host:8118",
            }
        )


def test_defaults(tmp_path) -> None:
    s = warmup_settings_from_env(
        {"EGP_BROWSER_PERSISTENT_PROFILE_DIR": str(tmp_path / "warm")}
    )
    assert s.cdp_port == 9320
    assert s.nav_timeout_ms == 60_000
    assert s.cloudflare_timeout_ms == 120_000
    assert s.use_xvfb is False
    assert s.proxy_server is None


def test_reads_timeouts(tmp_path) -> None:
    s = warmup_settings_from_env(
        {
            "EGP_BROWSER_PERSISTENT_PROFILE_DIR": str(tmp_path / "warm"),
            "EGP_BROWSER_NAV_TIMEOUT_MS": "120000",
            "EGP_BROWSER_CLOUDFLARE_TIMEOUT_MS": "180000",
        }
    )
    assert s.nav_timeout_ms == 120_000
    assert s.cloudflare_timeout_ms == 180_000


def test_warm_page_succeeds_when_cloudflare_clears(tmp_path) -> None:
    page = _FakePage()
    settings = warmup_settings_from_env(
        {"EGP_BROWSER_PERSISTENT_PROFILE_DIR": str(tmp_path)}
    )
    warm_page(
        page, settings, wait=lambda *a, **k: True, controls_ready=lambda *a, **k: True
    )
    assert len(page.gotos) == 2  # main + search


def test_warm_page_raises_when_cloudflare_never_clears(tmp_path) -> None:
    page = _FakePage()
    settings = warmup_settings_from_env(
        {"EGP_BROWSER_PERSISTENT_PROFILE_DIR": str(tmp_path)}
    )
    with pytest.raises(RuntimeError):
        warm_page(page, settings, wait=lambda *a, **k: False)
    assert len(page.gotos) == 1  # stops after the first failed clearance


def test_warm_page_raises_when_search_controls_never_enable(tmp_path) -> None:
    page = _FakePage()
    settings = warmup_settings_from_env(
        {"EGP_BROWSER_PERSISTENT_PROFILE_DIR": str(tmp_path)}
    )
    with pytest.raises(RuntimeError, match="search controls not enabled"):
        warm_page(
            page,
            settings,
            wait=lambda *a, **k: True,
            controls_ready=lambda *a, **k: False,
        )
    assert len(page.gotos) == 2


def test_warm_page_default_path_rejects_blank_shell_and_honors_dynamic_monkeypatch(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H9: warm_page resolves default readiness callables at call time (not import time)
    and rejects blank SPA shells / unwarmed pages on the real default path."""
    from egp_worker import browser_discovery as bd

    class _BlankShellPage(_FakePage):
        url = "https://www.gprocurement.go.th/new_index.html"

        def query_selector(self, selector: str):
            return None

        def query_selector_all(self, selector: str):
            return []

        def inner_text(self, selector: str = "body") -> str:
            return ""

        def evaluate(self, script: str, *args):
            # Blank SPA shell: no toast, blank shell True, landing ready False
            if "ระบบเกิดข้อผิดพลาด" in script:
                return False
            if "loadingOnly" in script:
                return True
            return False

    settings = warmup_settings_from_env(
        {"EGP_BROWSER_PERSISTENT_PROFILE_DIR": str(tmp_path)}
    )
    fast_settings = bd.BrowserDiscoverySettings(
        browser_profile_dir=settings.browser_profile_dir,
        nav_timeout_ms=100,
        cloudflare_timeout_ms=100,
        cloudflare_reload_retries=0,
        cloudflare_operator_wait_timeout_ms=0,
    )
    monkeypatch.setattr(bd, "_logged_sleep", lambda *a, **k: None)
    blank_page = _BlankShellPage()
    from egp_worker import browser_site_state as site_state

    assert site_state.probe_blank_spa_shell(blank_page) is True

    with pytest.raises(RuntimeError, match="warm-up failed"):
        warm_page(blank_page, fast_settings)
    assert len(blank_page.gotos) == 1

    # Also verify dynamic lookup honors monkeypatching browser_discovery after import
    called: list[bool] = []
    monkeypatch.setattr(
        bd,
        "wait_for_cloudflare_or_operator",
        lambda page, s, require_search_controls=False: (
            called.append(require_search_controls) or False
        ),
    )
    page2 = _FakePage()
    with pytest.raises(RuntimeError, match="warm-up failed"):
        warm_page(page2, fast_settings)
    assert called == [False]
