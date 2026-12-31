from __future__ import annotations

import os

import pytest

os.environ.setdefault("EGP_PAYMENT_CALLBACK_SECRET", "test-payment-callback-secret")


@pytest.fixture(autouse=True)
def _isolate_ambient_session_cookie_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep http://testserver cookie tests deterministic under ambient secure-cookie env vars."""
    monkeypatch.delenv("EGP_SESSION_COOKIE_SECURE", raising=False)
    monkeypatch.delenv("EGP_SESSION_COOKIE_SAMESITE", raising=False)
