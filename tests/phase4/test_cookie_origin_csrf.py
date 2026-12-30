"""API tests for PR-1D cookie request-origin CSRF enforcement and unified CORS."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from egp_notifications.webhook_security import WebhookEndpointPolicy
from fastapi.testclient import TestClient
from sqlalchemy import text

from tests.support.app_factory import create_test_app as create_app
from tests.support.jwt_factory import mint_machine_jwt
from tests.support.lifespan_client import enter_test_client

TENANT_ID = "11111111-1111-1111-1111-111111111111"
USER_ID = "33333333-3333-3333-3333-333333333333"
JWT_SECRET = "cookie-origin-csrf-test-secret-at-least-32-bytes"
WORKER_TOKEN = "internal-worker-csrf-test-token"
PASSWORD = "correct horse battery staple"
PASSWORD_HASH = (
    "pbkdf2_sha256$390000$testsalt12345678$nGS115avKMF_Pqj0rdAgkGSpzD5XoukfnqsHaEBcVM0"
)
TRUSTED_ORIGIN = "https://app.example.com"
HOSTILE_ORIGIN = "https://evil.example"


def _create_client(
    tmp_path: Path,
    *,
    auth_required: bool = True,
    web_allowed_origins: list[str] | None = None,
    internal_worker_token: str | None = WORKER_TOKEN,
    payment_callback_secret: str | None = "payment-callback-secret",
    opn_webhook_secret: str | None = "opn-webhook-secret",
    stripe_webhook_secret: str | None = "stripe-webhook-secret",
) -> TestClient:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'csrf-test.sqlite3'}"
    app = create_app(
        artifact_root=tmp_path,
        database_url=database_url,
        auth_required=auth_required,
        jwt_secret=JWT_SECRET if auth_required else None,
        web_allowed_origins=web_allowed_origins,
        internal_worker_token=internal_worker_token,
        payment_callback_secret=payment_callback_secret,
        opn_webhook_secret=opn_webhook_secret,
        stripe_webhook_secret=stripe_webhook_secret,
    )
    return enter_test_client(TestClient(app))


class _PublicResolver:
    def resolve(self, hostname: str, port: int, *, timeout_seconds: float) -> list[str]:
        del hostname, port, timeout_seconds
        return ["93.184.216.34"]


def _seed_tenant_and_owner(client: TestClient) -> None:
    today = date.today()
    now = datetime.now(UTC).isoformat()
    record_id = str(uuid4())
    with client.app.state.db_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO tenants (
                    id, name, slug, plan_code, is_active, created_at, updated_at
                ) VALUES (
                    :id, 'Acme Intelligence', 'acme-intelligence',
                    'monthly_membership', 1, :created_at, :updated_at
                )
                """
            ),
            {"id": TENANT_ID, "created_at": now, "updated_at": now},
        )
        connection.execute(
            text(
                """
                INSERT INTO users (
                    id, tenant_id, email, full_name, role, status,
                    password_hash, email_verified_at, mfa_secret, mfa_enabled,
                    created_at, updated_at
                ) VALUES (
                    :id, :tenant_id, 'owner@acme.example', 'Owner User', 'owner', 'active',
                    :password_hash, :now, NULL, 0, :now, :now
                )
                """
            ),
            {
                "id": USER_ID,
                "tenant_id": TENANT_ID,
                "password_hash": PASSWORD_HASH,
                "now": now,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO billing_records (
                    id, tenant_id, record_number, plan_code, status,
                    billing_period_start, billing_period_end, currency, amount_due,
                    created_at, updated_at
                ) VALUES (
                    :id, :tenant_id, :record_number, 'monthly_membership', 'paid',
                    :billing_period_start, :billing_period_end, 'THB', '1500.00',
                    :created_at, :updated_at
                )
                """
            ),
            {
                "id": record_id,
                "tenant_id": TENANT_ID,
                "record_number": f"INV-CSRF-{record_id[:8]}",
                "billing_period_start": (today - timedelta(days=1)).isoformat(),
                "billing_period_end": (today + timedelta(days=5)).isoformat(),
                "created_at": now,
                "updated_at": now,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO billing_subscriptions (
                    id, tenant_id, billing_record_id, plan_code, status,
                    billing_period_start, billing_period_end, keyword_limit,
                    activated_at, created_at, updated_at
                ) VALUES (
                    :id, :tenant_id, :billing_record_id, 'monthly_membership', 'active',
                    :billing_period_start, :billing_period_end, 5,
                    :activated_at, :created_at, :updated_at
                )
                """
            ),
            {
                "id": str(uuid4()),
                "tenant_id": TENANT_ID,
                "billing_record_id": record_id,
                "billing_period_start": (today - timedelta(days=1)).isoformat(),
                "billing_period_end": (today + timedelta(days=5)).isoformat(),
                "activated_at": now,
                "created_at": now,
                "updated_at": now,
            },
        )
    client.app.state.webhook_service._endpoint_policy = WebhookEndpointPolicy(
        resolver=_PublicResolver()
    )


def _login_cookie(
    client: TestClient,
    *,
    origin: str = TRUSTED_ORIGIN,
    email: str = "owner@acme.example",
) -> str:
    response = client.post(
        "/v1/auth/login",
        headers={"Origin": origin},
        json={
            "tenant_slug": "acme-intelligence",
            "email": email,
            "password": PASSWORD,
        },
    )
    assert response.status_code == 200, response.text
    token = client.cookies.get("egp_session")
    assert token
    return token


def _bearer_headers(*, role: str = "owner") -> dict[str, str]:
    token = mint_machine_jwt(
        secret=JWT_SECRET,
        tenant_id=TENANT_ID,
        subject=USER_ID,
        role=role,
    )
    return {"Authorization": f"Bearer {token}"}


def _assert_untrusted_origin_403(response: httpx.Response) -> None:
    assert response.status_code == 403, response.text
    assert response.json() == {
        "detail": "untrusted request origin",
        "code": "untrusted_request_origin",
    }
    assert "access-control-allow-origin" not in response.headers


# ---------------------------------------------------------------------------
# T1: Cookie-authenticated POST / PUT / PATCH / DELETE from hostile Origin
# ---------------------------------------------------------------------------


def test_cookie_authenticated_unsafe_methods_reject_hostile_origin_before_domain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _create_client(tmp_path, web_allowed_origins=[TRUSTED_ORIGIN])
    _seed_tenant_and_owner(client)
    _login_cookie(client)

    # Seed a webhook via valid trusted origin so DELETE has a real target.
    created_webhook = client.post(
        "/v1/webhooks",
        headers={"Origin": TRUSTED_ORIGIN},
        json={
            "name": "Ops Hook",
            "url": "https://hooks.example.com/egp",
            "notification_types": ["new_project"],
            "signing_secret": "webhook-signing-secret-123456",
        },
    )
    assert created_webhook.status_code == 201, created_webhook.text
    webhook_id = created_webhook.json()["id"]

    domain_calls: list[str] = []

    def _spy(label: str):
        def _fail(*args: Any, **kwargs: Any) -> Any:
            domain_calls.append(label)
            raise AssertionError(f"domain handler {label} must not be invoked")

        return _fail

    monkeypatch.setattr(
        client.app.state.rules_service, "create_profile", _spy("rules.create")
    )
    monkeypatch.setattr(
        client.app.state.admin_service,
        "update_user_notification_preferences",
        _spy("admin.update_prefs"),
    )
    monkeypatch.setattr(
        client.app.state.admin_service,
        "update_settings",
        _spy("admin.update_settings"),
    )
    monkeypatch.setattr(
        client.app.state.webhook_service,
        "delete_webhook",
        _spy("webhooks.delete"),
    )

    hostile_headers = {"Origin": HOSTILE_ORIGIN}

    post_resp = client.post(
        "/v1/rules/profiles",
        headers=hostile_headers,
        json={
            "name": "Hostile Profile",
            "keywords": ["solar"],
            "enabled_by_user": False,
        },
    )
    put_resp = client.put(
        f"/v1/admin/users/{USER_ID}/notification-preferences",
        headers=hostile_headers,
        json={"email_preferences": {"new_project": False}},
    )
    patch_resp = client.patch(
        "/v1/admin/settings",
        headers=hostile_headers,
        json={"support_email": "evil@evil.example"},
    )
    delete_resp = client.delete(
        f"/v1/webhooks/{webhook_id}",
        headers=hostile_headers,
    )

    for resp in (post_resp, put_resp, patch_resp, delete_resp):
        _assert_untrusted_origin_403(resp)
    assert domain_calls == []


# ---------------------------------------------------------------------------
# T2: Missing Origin/Referer, hostile Referer, Origin: null, duplicate headers
# ---------------------------------------------------------------------------


def test_cookie_mutation_missing_null_hostile_referer_and_duplicate_headers_fail_closed(
    tmp_path: Path,
) -> None:
    client = _create_client(tmp_path, web_allowed_origins=[TRUSTED_ORIGIN])
    _seed_tenant_and_owner(client)
    _login_cookie(client)

    payload = {
        "name": "Blocked Profile",
        "keywords": ["water"],
        "enabled_by_user": False,
    }

    # Missing both Origin and Referer -> fail closed
    _assert_untrusted_origin_403(client.post("/v1/rules/profiles", json=payload))

    # Missing Origin + hostile Referer -> fail closed
    _assert_untrusted_origin_403(
        client.post(
            "/v1/rules/profiles",
            headers={"Referer": "https://evil.example/dashboard"},
            json=payload,
        )
    )

    # Origin: null (even paired with a trusted Referer!) -> fail closed
    _assert_untrusted_origin_403(
        client.post(
            "/v1/rules/profiles",
            headers={"Origin": "null", "Referer": f"{TRUSTED_ORIGIN}/rules"},
            json=payload,
        )
    )

    # Hostile Origin paired with trusted Referer -> Origin takes precedence, fail closed
    _assert_untrusted_origin_403(
        client.post(
            "/v1/rules/profiles",
            headers={"Origin": HOSTILE_ORIGIN, "Referer": f"{TRUSTED_ORIGIN}/rules"},
            json=payload,
        )
    )

    # Duplicate Origin headers -> fail closed
    dup_origin_req = client.build_request(
        "POST",
        "/v1/rules/profiles",
        headers=[("Origin", TRUSTED_ORIGIN), ("Origin", HOSTILE_ORIGIN)],
        json=payload,
    )
    _assert_untrusted_origin_403(client.send(dup_origin_req))

    # Duplicate Referer headers when Origin absent -> fail closed
    dup_referer_req = client.build_request(
        "POST",
        "/v1/rules/profiles",
        headers=[
            ("Referer", f"{TRUSTED_ORIGIN}/rules"),
            ("Referer", f"{HOSTILE_ORIGIN}/attack"),
        ],
        json=payload,
    )
    _assert_untrusted_origin_403(client.send(dup_referer_req))

    # Verify DB has zero profiles created
    rules = client.get("/v1/rules")
    assert rules.status_code == 200
    assert rules.json()["profiles"] == []


# ---------------------------------------------------------------------------
# T3: Prefix / suffix / userinfo / scheme / port / path / backslash spoofing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://app.example.com.evil.com"},
        {"Origin": "https://evil-app.example.com"},
        {"Origin": "https://app.example.com@evil.com"},
        {"Origin": "http://app.example.com"},
        {"Origin": "https://app.example.com:8443"},
        {"Origin": "https://app.example.com/"},
        {"Origin": "https://app.example.com/rules"},
        {"Origin": "https://app.example.com?#"},
        {"Origin": "https://app.example.com:99999"},
        {"Origin": "https://app.example.com:"},
        {"Origin": "javascript:alert(1)"},
        {"Origin": "null"},
        {"Origin": ""},
        {"Origin": "   "},
        {"Referer": "https://app.example.com.evil.com/rules"},
        {"Referer": "https://app.example.com@evil.com/rules"},
        {"Referer": r"https://app.example.com\@evil.com/rules"},
        {"Referer": "http://app.example.com/rules"},
        {"Referer": "https://app.example.com:8443/rules"},
        {"Referer": "https://app.example.com/p#fragment"},
        {"Referer": "https://app.example.com/p#"},
        {"Referer": r"https://app.example.com/p\bad"},
        {"Referer": "https://app.example.com/%zz"},
        {"Referer": "https://app.example.com/path?q=%2"},
        {"Referer": "not-a-url"},
    ],
)
def test_cookie_mutation_rejects_spoofed_and_malformed_origins(
    tmp_path: Path,
    headers: dict[str, str],
) -> None:
    client = _create_client(tmp_path, web_allowed_origins=[TRUSTED_ORIGIN])
    _seed_tenant_and_owner(client)
    _login_cookie(client)

    response = client.post(
        "/v1/rules/profiles",
        headers=headers,
        json={"name": "Spoofed", "keywords": ["water"], "enabled_by_user": False},
    )
    _assert_untrusted_origin_403(response)


# ---------------------------------------------------------------------------
# T4: Unified CORS + CSRF policy across same-site, regex cross-site, errors
# ---------------------------------------------------------------------------


def test_unified_origin_policy_allows_trusted_and_suppresses_implicit_localhost(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "EGP_WEB_ALLOW_ORIGIN_REGEX",
        r"^https://[a-z0-9-]+-egp-team\.vercel\.app$",
    )
    client = _create_client(tmp_path, web_allowed_origins=[TRUSTED_ORIGIN])
    _seed_tenant_and_owner(client)
    _login_cookie(client)

    # Approved same-site Origin succeeds and returns ACAO
    created = client.post(
        "/v1/rules/profiles",
        headers={"Origin": TRUSTED_ORIGIN},
        json={
            "name": "Trusted Origin",
            "keywords": ["solar"],
            "enabled_by_user": False,
        },
    )
    assert created.status_code == 201, created.text
    assert created.headers.get("access-control-allow-origin") == TRUSTED_ORIGIN
    assert created.headers.get("access-control-allow-credentials") == "true"

    # Approved Referer fallback when Origin is absent succeeds (including valid percent-encoding)
    created_ref = client.post(
        "/v1/rules/profiles",
        headers={"Referer": f"{TRUSTED_ORIGIN}/rules/%E0%B8%81?tab=profiles&q=a%20b"},
        json={
            "name": "Trusted Referer",
            "keywords": ["grid"],
            "enabled_by_user": False,
        },
    )
    assert created_ref.status_code == 201, created_ref.text

    # Approved cross-site preview regex origin succeeds
    preview_origin = "https://pr-42-egp-team.vercel.app"
    created_preview = client.post(
        "/v1/rules/profiles",
        headers={"Origin": preview_origin},
        json={"name": "Preview Origin", "keywords": ["wind"], "enabled_by_user": False},
    )
    assert created_preview.status_code == 201, created_preview.text
    assert created_preview.headers.get("access-control-allow-origin") == preview_origin

    # Validation error (422) from trusted origin gets ACAO; from hostile origin gets 403/no ACAO
    bad_trusted = client.post(
        "/v1/rules/profiles",
        headers={"Origin": TRUSTED_ORIGIN},
        json={"keywords": ["solar"]},
    )
    assert bad_trusted.status_code == 422
    assert bad_trusted.headers.get("access-control-allow-origin") == TRUSTED_ORIGIN

    # Preflight for trusted vs untrusted
    preflight_ok = client.options(
        "/v1/rules/profiles",
        headers={"Origin": TRUSTED_ORIGIN, "Access-Control-Request-Method": "POST"},
    )
    assert preflight_ok.status_code == 200
    assert preflight_ok.headers.get("access-control-allow-origin") == TRUSTED_ORIGIN

    preflight_bad = client.options(
        "/v1/rules/profiles",
        headers={"Origin": HOSTILE_ORIGIN, "Access-Control-Request-Method": "POST"},
    )
    assert preflight_bad.status_code == 200
    assert "access-control-allow-origin" not in preflight_bad.headers

    # Unrelated vercel.app preview does not match scoped regex
    _assert_untrusted_origin_403(
        client.post(
            "/v1/rules/profiles",
            headers={"Origin": "https://attacker.vercel.app"},
            json={
                "name": "Wrong Vercel",
                "keywords": ["water"],
                "enabled_by_user": False,
            },
        )
    )

    # Duplicate Origin (trusted first) MUST NOT receive ACAO on GET, /health, 422, OPTIONS, or POST
    dup_headers = [("Origin", TRUSTED_ORIGIN), ("Origin", HOSTILE_ORIGIN)]
    dup_get = client.send(client.build_request("GET", "/v1/rules", headers=dup_headers))
    assert dup_get.status_code == 200
    assert "access-control-allow-origin" not in dup_get.headers

    dup_health = client.send(
        client.build_request("GET", "/health", headers=dup_headers)
    )
    assert dup_health.status_code == 200
    assert "access-control-allow-origin" not in dup_health.headers

    dup_422 = client.send(
        client.build_request(
            "POST",
            "/v1/rules/profiles",
            headers=[
                *dup_headers,
                ("Authorization", _bearer_headers()["Authorization"]),
            ],
            json={"keywords": ["solar"]},
        )
    )
    assert dup_422.status_code == 422
    assert "access-control-allow-origin" not in dup_422.headers

    dup_opt = client.send(
        client.build_request(
            "OPTIONS",
            "/v1/rules/profiles",
            headers=[*dup_headers, ("Access-Control-Request-Method", "POST")],
        )
    )
    assert dup_opt.status_code == 200
    assert "access-control-allow-origin" not in dup_opt.headers

    # Malformed DNS label matching regex (`-bad-egp-team.vercel.app`) MUST NOT get ACAO anywhere
    malformed_regex_origin = "https://-bad-egp-team.vercel.app"
    bad_dns_get = client.get("/v1/rules", headers={"Origin": malformed_regex_origin})
    assert bad_dns_get.status_code == 200
    assert "access-control-allow-origin" not in bad_dns_get.headers

    bad_dns_422 = client.post(
        "/v1/rules/profiles",
        headers={
            "Origin": malformed_regex_origin,
            "Authorization": _bearer_headers()["Authorization"],
        },
        json={"keywords": ["solar"]},
    )
    assert bad_dns_422.status_code == 422
    assert "access-control-allow-origin" not in bad_dns_422.headers

    bad_dns_opt = client.options(
        "/v1/rules/profiles",
        headers={
            "Origin": malformed_regex_origin,
            "Access-Control-Request-Method": "POST",
        },
    )
    assert bad_dns_opt.status_code == 200
    assert "access-control-allow-origin" not in bad_dns_opt.headers

    _assert_untrusted_origin_403(
        client.post(
            "/v1/rules/profiles",
            headers={"Origin": malformed_regex_origin},
            json={
                "name": "Malformed Label",
                "keywords": ["solar"],
                "enabled_by_user": False,
            },
        )
    )


def test_explicit_empty_web_allowed_origins_fails_closed_for_localhost(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("EGP_WEB_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("EGP_WEB_ALLOW_ORIGIN_REGEX", raising=False)
    client = _create_client(tmp_path, web_allowed_origins=[])
    _seed_tenant_and_owner(client)

    # Explicit empty allowlist MUST NOT restore implicit localhost trust
    _assert_untrusted_origin_403(
        client.post(
            "/v1/auth/login",
            headers={"Origin": "http://localhost:3000"},
            json={
                "tenant_slug": "acme-intelligence",
                "email": "owner@acme.example",
                "password": PASSWORD,
            },
        )
    )
    opt = client.options(
        "/v1/me",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert opt.status_code == 200
    assert "access-control-allow-origin" not in opt.headers


def test_explicit_web_allowed_origins_suppresses_implicit_localhost_regex(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("EGP_WEB_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("EGP_WEB_ALLOW_ORIGIN_REGEX", raising=False)
    client = _create_client(tmp_path, web_allowed_origins=[TRUSTED_ORIGIN])
    _seed_tenant_and_owner(client)
    _login_cookie(client)

    # Localhost MUST NOT be implicitly trusted when explicit web_allowed_origins was supplied
    _assert_untrusted_origin_403(
        client.post(
            "/v1/rules/profiles",
            headers={"Origin": "http://localhost:3000"},
            json={
                "name": "Implicit Localhost",
                "keywords": ["water"],
                "enabled_by_user": False,
            },
        )
    )
    localhost_preflight = client.options(
        "/v1/me",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert "access-control-allow-origin" not in localhost_preflight.headers


# ---------------------------------------------------------------------------
# T5: Session-establishing & session-revoking auth routes + conditional routes
# ---------------------------------------------------------------------------


def test_session_auth_routes_fail_closed_before_domain_even_with_authorization_header(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _create_client(tmp_path, web_allowed_origins=[TRUSTED_ORIGIN])
    _seed_tenant_and_owner(client)
    _login_cookie(client)

    auth_calls: list[str] = []

    def _spy(name: str):
        def _fail(*args: Any, **kwargs: Any) -> Any:
            auth_calls.append(name)
            raise AssertionError(
                f"auth_service.{name} must not run on untrusted origin"
            )

        return _fail

    monkeypatch.setattr(client.app.state.auth_service, "login", _spy("login"))
    monkeypatch.setattr(client.app.state.auth_service, "register", _spy("register"))
    monkeypatch.setattr(
        client.app.state.auth_service, "accept_invite", _spy("accept_invite")
    )
    monkeypatch.setattr(
        client.app.state.auth_service, "revoke_session", _spy("revoke_session")
    )
    monkeypatch.setattr(
        client.app.state.auth_service, "reset_password", _spy("reset_password")
    )

    bad_headers_cases = [
        {},
        {"Origin": HOSTILE_ORIGIN},
        {"Origin": "null"},
        {"Authorization": "Bearer bogus", "Origin": HOSTILE_ORIGIN},
        {"Authorization": _bearer_headers()["Authorization"]},
    ]
    endpoints: list[tuple[str, dict[str, Any] | None]] = [
        (
            "/v1/auth/login",
            {
                "tenant_slug": "acme-intelligence",
                "email": "owner@acme.example",
                "password": PASSWORD,
            },
        ),
        (
            "/v1/auth/register",
            {
                "company_name": "Evil Co",
                "email": "new@evil.example",
                "password": PASSWORD,
            },
        ),
        ("/v1/auth/invite/accept", {"token": "tok", "password": PASSWORD}),
        ("/v1/auth/logout", None),
        ("/v1/auth/password/reset", {"token": "tok", "password": PASSWORD}),
    ]

    for path, body in endpoints:
        for headers in bad_headers_cases:
            resp = client.post(path, headers=headers, json=body)
            _assert_untrusted_origin_403(resp)

    assert auth_calls == []
    # Session must still be active after blocked logout attempts
    assert client.get("/v1/me").status_code == 200

    # Also verify all 5 session routes enforce origin WITHOUT any preexisting session cookie
    client.cookies.clear()
    for path, body in endpoints:
        for headers in ({}, {"Origin": HOSTILE_ORIGIN}, {"Origin": "null"}):
            resp = client.post(path, headers=headers, json=body)
            _assert_untrusted_origin_403(resp)
    assert auth_calls == []


def test_public_token_auth_routes_enforce_supplied_origin_and_cookie_presence(
    tmp_path: Path,
) -> None:
    client = _create_client(tmp_path, web_allowed_origins=[TRUSTED_ORIGIN])
    _seed_tenant_and_owner(client)

    # No cookie, no Origin/Referer -> token-only compatibility preserved
    forgot_ok = client.post(
        "/v1/auth/password/forgot",
        json={"tenant_slug": "acme-intelligence", "email": "missing@acme.example"},
    )
    assert forgot_ok.status_code == 202

    verify_token_err = client.post("/v1/auth/email/verify", json={"token": "bad-token"})
    assert verify_token_err.status_code == 400

    # Supplied hostile or null Origin -> rejected 403 even without cookie
    _assert_untrusted_origin_403(
        client.post(
            "/v1/auth/password/forgot",
            headers={"Origin": HOSTILE_ORIGIN},
            json={"tenant_slug": "acme-intelligence", "email": "missing@acme.example"},
        )
    )
    _assert_untrusted_origin_403(
        client.post(
            "/v1/auth/email/verify",
            headers={"Origin": "null"},
            json={"token": "bad-token"},
        )
    )

    # With session cookie present -> missing Origin fails closed with 403
    _login_cookie(client)
    _assert_untrusted_origin_403(
        client.post(
            "/v1/auth/password/forgot",
            json={"tenant_slug": "acme-intelligence", "email": "missing@acme.example"},
        )
    )
    _assert_untrusted_origin_403(
        client.post("/v1/auth/email/verify", json={"token": "bad-token"})
    )


# ---------------------------------------------------------------------------
# T6: Invalid Authorization header never exempts cookie CSRF; valid bearer kept
# ---------------------------------------------------------------------------


def test_invalid_authorization_with_cookie_never_exempts_csrf_or_calls_session_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from egp_api.bootstrap import middleware as middleware_module

    client = _create_client(tmp_path, web_allowed_origins=[TRUSTED_ORIGIN])
    _seed_tenant_and_owner(client)
    _login_cookie(client)

    session_calls: list[str] = []
    call_order: list[str] = []
    original_authenticate = client.app.state.session_auth_runtime.authenticate
    original_extract_origin = middleware_module._extract_trusted_request_origin
    original_auth_request = middleware_module.authenticate_request

    async def _spy_authenticate(token: str):
        session_calls.append(token)
        return await original_authenticate(token)

    def _spy_extract_origin(*args: Any, **kwargs: Any):
        call_order.append("origin")
        return original_extract_origin(*args, **kwargs)

    def _spy_auth_request(*args: Any, **kwargs: Any):
        call_order.append("bearer")
        return original_auth_request(*args, **kwargs)

    client.app.state.session_auth_runtime.authenticate = _spy_authenticate
    monkeypatch.setattr(
        middleware_module, "_extract_trusted_request_origin", _spy_extract_origin
    )
    monkeypatch.setattr(middleware_module, "authenticate_request", _spy_auth_request)
    payload = {
        "name": "Auth Precedence",
        "keywords": ["water"],
        "enabled_by_user": False,
    }

    # 1. Cookie + invalid Authorization + hostile Origin -> origin checked BEFORE bearer,
    #    returns 403 CSRF, zero session calls
    call_order.clear()
    _assert_untrusted_origin_403(
        client.post(
            "/v1/rules/profiles",
            headers={"Authorization": "Bearer bogus", "Origin": HOSTILE_ORIGIN},
            json=payload,
        )
    )
    assert call_order == ["origin", "bearer"]
    # 2. Cookie + invalid Authorization + missing Origin -> 403 CSRF, zero session calls
    _assert_untrusted_origin_403(
        client.post(
            "/v1/rules/profiles",
            headers={"Authorization": "Basic dXNlcjpwYXNz"},
            json=payload,
        )
    )
    # 3. Cookie + duplicate Authorization + hostile Origin -> 403 CSRF, zero session calls
    dup_auth_req = client.build_request(
        "POST",
        "/v1/rules/profiles",
        headers=[
            ("Authorization", _bearer_headers()["Authorization"]),
            ("Authorization", "Bearer bogus"),
            ("Origin", HOSTILE_ORIGIN),
        ],
        json=payload,
    )
    _assert_untrusted_origin_403(client.send(dup_auth_req))
    assert session_calls == []

    # 3b. Cookie + duplicate Authorization + TRUSTED Origin -> 401 invalid bearer, zero session calls
    dup_auth_trusted_req = client.build_request(
        "POST",
        "/v1/rules/profiles",
        headers=[
            ("Authorization", _bearer_headers()["Authorization"]),
            ("Authorization", "Bearer bogus"),
            ("Origin", TRUSTED_ORIGIN),
        ],
        json=payload,
    )
    dup_auth_trusted = client.send(dup_auth_trusted_req)
    assert dup_auth_trusted.status_code == 401
    assert dup_auth_trusted.json() == {"detail": "invalid bearer token"}
    assert dup_auth_trusted.headers.get("access-control-allow-origin") == TRUSTED_ORIGIN
    assert session_calls == []

    # 4. Cookie + invalid Authorization + TRUSTED Origin -> 401 invalid bearer, zero session calls
    trusted_bad_bearer = client.post(
        "/v1/rules/profiles",
        headers={"Authorization": "Bearer bogus", "Origin": TRUSTED_ORIGIN},
        json=payload,
    )
    assert trusted_bad_bearer.status_code == 401
    assert trusted_bad_bearer.json() == {"detail": "invalid bearer token"}
    assert (
        trusted_bad_bearer.headers.get("access-control-allow-origin") == TRUSTED_ORIGIN
    )
    assert session_calls == []

    # 5. Valid bearer WITH cookie present and NO Origin -> succeeds as bearer-authenticated
    valid_bearer_with_cookie = client.post(
        "/v1/rules/profiles",
        headers=_bearer_headers(),
        json={
            "name": "Bearer With Cookie",
            "keywords": ["solar"],
            "enabled_by_user": False,
        },
    )
    assert valid_bearer_with_cookie.status_code == 201, valid_bearer_with_cookie.text
    assert session_calls == []

    # 6. Pure bearer (no cookie) + invalid Authorization + no Origin -> 401
    client.cookies.clear()
    no_cookie_bad_bearer = client.post(
        "/v1/rules/profiles",
        headers={"Authorization": "Bearer bogus"},
        json=payload,
    )
    assert no_cookie_bad_bearer.status_code == 401
    assert no_cookie_bad_bearer.json() == {"detail": "invalid bearer token"}

    # 7. Pure valid bearer (no cookie, no Origin) -> succeeds
    pure_bearer = client.post(
        "/v1/rules/profiles",
        headers=_bearer_headers(),
        json={"name": "Pure Bearer", "keywords": ["grid"], "enabled_by_user": False},
    )
    assert pure_bearer.status_code == 201, pure_bearer.text


# ---------------------------------------------------------------------------
# T7: Internal worker, provider-signature callbacks/webhooks, safe GET
# ---------------------------------------------------------------------------


def test_non_cookie_worker_and_provider_callback_contracts_preserved_without_origin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EGP_LINE_CHANNEL_SECRET", "line-channel-secret")
    client = _create_client(tmp_path, web_allowed_origins=[TRUSTED_ORIGIN])
    _seed_tenant_and_owner(client)
    _login_cookie(client)

    # Safe GET with cookie and no Origin remains allowed
    assert client.get("/v1/me").status_code == 200

    # Internal worker: missing token -> 401, valid token -> 202 (not 403 CSRF)
    worker_payload = {
        "agent_id": "csrf-worker",
        "runtime_mode": "external",
        "watcher_status": "running",
        "database_status": "connected",
        "profile_status": "ready",
        "circuit_state": "closed",
    }
    worker_missing = client.post(
        "/internal/worker/crawler-runtime/heartbeat",
        json=worker_payload,
    )
    assert worker_missing.status_code == 401

    worker_ok = client.post(
        "/internal/worker/crawler-runtime/heartbeat",
        headers={"X-EGP-Worker-Token": WORKER_TOKEN},
        json=worker_payload,
    )
    assert worker_ok.status_code == 202, worker_ok.text

    # Payment callback: schema-valid payload reaches callback-secret verification (401, not CSRF 403)
    cb_bad = client.post(
        "/v1/billing/payment-requests/00000000-0000-0000-0000-000000000099/callbacks",
        json={
            "provider_event_id": "evt-csrf-check-1",
            "status": "settled",
            "amount": "1500.00",
            "currency": "THB",
            "occurred_at": "2026-12-30T00:00:00Z",
        },
    )
    assert cb_bad.status_code == 401, cb_bad.text
    assert cb_bad.json() == {"detail": "invalid payment callback secret"}

    # OPN webhook: bad signature reaches handler (400/502, never CSRF 403)
    opn_bad = client.post(
        "/v1/billing/providers/opn/webhooks",
        content=b"{}",
        headers={"Content-Type": "application/json"},
    )
    assert opn_bad.status_code in {400, 401, 502}
    assert opn_bad.json().get("code") != "untrusted_request_origin"

    # Stripe webhook: bad signature reaches handler (400/502, never CSRF 403)
    stripe_bad = client.post(
        "/v1/billing/providers/stripe/webhooks",
        content=b"{}",
        headers={"Content-Type": "application/json"},
    )
    assert stripe_bad.status_code in {400, 401, 502}
    assert stripe_bad.json().get("code") != "untrusted_request_origin"

    # LINE webhook: invalid signature -> 400; valid HMAC signature -> 200 without Origin
    line_body = json.dumps({"events": []}).encode("utf-8")
    line_bad = client.post(
        "/v1/integrations/line/webhook",
        content=line_body,
        headers={"Content-Type": "application/json", "X-Line-Signature": "invalid"},
    )
    assert line_bad.status_code == 400

    valid_sig = base64.b64encode(
        hmac.new(b"line-channel-secret", line_body, hashlib.sha256).digest()
    ).decode("ascii")
    line_ok = client.post(
        "/v1/integrations/line/webhook",
        content=line_body,
        headers={"Content-Type": "application/json", "X-Line-Signature": valid_sig},
    )
    assert line_ok.status_code == 200, line_ok.text


# ---------------------------------------------------------------------------
# T8: Cookie SameSite/Secure validation & wildcard origin rejection
# ---------------------------------------------------------------------------


def test_cookie_samesite_and_origin_config_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Default SameSite=Lax on Set-Cookie
    client = _create_client(tmp_path, web_allowed_origins=[TRUSTED_ORIGIN])
    _seed_tenant_and_owner(client)
    login = client.post(
        "/v1/auth/login",
        headers={"Origin": TRUSTED_ORIGIN},
        json={
            "tenant_slug": "acme-intelligence",
            "email": "owner@acme.example",
            "password": PASSWORD,
        },
    )
    assert login.status_code == 200
    set_cookie = login.headers.get("set-cookie", "").lower()
    assert "httponly" in set_cookie
    assert "samesite=lax" in set_cookie

    # SameSite=None + Secure=True succeeds
    monkeypatch.setenv("EGP_SESSION_COOKIE_SAMESITE", "none")
    monkeypatch.setenv("EGP_SESSION_COOKIE_SECURE", "true")
    secure_client = _create_client(
        tmp_path / "secure", web_allowed_origins=[TRUSTED_ORIGIN]
    )
    _seed_tenant_and_owner(secure_client)
    secure_login = secure_client.post(
        "/v1/auth/login",
        headers={"Origin": TRUSTED_ORIGIN},
        json={
            "tenant_slug": "acme-intelligence",
            "email": "owner@acme.example",
            "password": PASSWORD,
        },
    )
    assert secure_login.status_code == 200
    secure_cookie = secure_login.headers.get("set-cookie", "").lower()
    assert "samesite=none" in secure_cookie
    assert "secure" in secure_cookie

    # SameSite=None + Secure=False fails fast at startup
    monkeypatch.setenv("EGP_SESSION_COOKIE_SAMESITE", "none")
    monkeypatch.setenv("EGP_SESSION_COOKIE_SECURE", "false")
    with pytest.raises(ValueError, match="EGP_SESSION_COOKIE_SECURE=true"):
        create_app(
            artifact_root=tmp_path / "invalid-samesite",
            database_url=f"sqlite+pysqlite:///{tmp_path / 'invalid-samesite.sqlite3'}",
            auth_required=False,
            bootstrap_schema=True,
        )

    # Unrecognized cookie boolean or SameSite value raises ValueError
    monkeypatch.setenv("EGP_SESSION_COOKIE_SAMESITE", "lax")
    monkeypatch.setenv("EGP_SESSION_COOKIE_SECURE", "maybe")
    with pytest.raises(ValueError, match="EGP_SESSION_COOKIE_SECURE"):
        create_app(
            artifact_root=tmp_path / "invalid-bool",
            database_url=f"sqlite+pysqlite:///{tmp_path / 'invalid-bool.sqlite3'}",
            auth_required=False,
            bootstrap_schema=True,
        )

    monkeypatch.setenv("EGP_SESSION_COOKIE_SECURE", "false")
    monkeypatch.setenv("EGP_SESSION_COOKIE_SAMESITE", "bogus")
    with pytest.raises(ValueError, match="EGP_SESSION_COOKIE_SAMESITE"):
        create_app(
            artifact_root=tmp_path / "invalid-ss",
            database_url=f"sqlite+pysqlite:///{tmp_path / 'invalid-ss.sqlite3'}",
            auth_required=False,
            bootstrap_schema=True,
        )

    # Wildcard '*' and malformed multi-slash origins raise ValueError
    monkeypatch.setenv("EGP_SESSION_COOKIE_SAMESITE", "lax")
    for bad_origin in (
        "*",
        "https://app.example.com///",
        "https://app.example.com//",
        "https://app.example.com/path",
    ):
        with pytest.raises(ValueError, match="origin"):
            create_app(
                artifact_root=tmp_path / f"bad-{abs(hash(bad_origin))}",
                database_url=(
                    f"sqlite+pysqlite:///{tmp_path / f'bad-{abs(hash(bad_origin))}.sqlite3'}"
                ),
                auth_required=False,
                web_allowed_origins=[bad_origin],
                bootstrap_schema=True,
            )

    monkeypatch.setenv("EGP_WEB_ALLOWED_ORIGINS", "https://app.example.com///")
    with pytest.raises(ValueError, match="origin"):
        create_app(
            artifact_root=tmp_path / "env-bad-slashes",
            database_url=f"sqlite+pysqlite:///{tmp_path / 'env-bad-slashes.sqlite3'}",
            auth_required=False,
            bootstrap_schema=True,
        )
    monkeypatch.delenv("EGP_WEB_ALLOWED_ORIGINS", raising=False)


# ---------------------------------------------------------------------------
# T14: auth_required=False, trailing-slash normalization, GET OAuth safety
# ---------------------------------------------------------------------------


def test_disabled_auth_and_trailing_slash_still_enforce_cookie_and_session_origin(
    tmp_path: Path,
) -> None:
    client = _create_client(
        tmp_path,
        auth_required=False,
        web_allowed_origins=[TRUSTED_ORIGIN],
    )
    _seed_tenant_and_owner(client)

    # Session route with trailing slash + hostile Origin fails closed even when auth_required=False
    _assert_untrusted_origin_403(
        client.post(
            "/v1/auth/login/",
            headers={"Origin": HOSTILE_ORIGIN},
            json={
                "tenant_slug": "acme-intelligence",
                "email": "owner@acme.example",
                "password": PASSWORD,
            },
        )
    )

    # Session cookie attached under auth_required=False on unsafe mutation fails closed
    client.cookies.set("egp_session", "dev-cookie")
    _assert_untrusted_origin_403(
        client.post(
            "/v1/rules/profiles",
            headers={"Origin": HOSTILE_ORIGIN},
            json={
                "tenant_id": TENANT_ID,
                "name": "Dev Cookie CSRF",
                "keywords": ["water"],
                "enabled_by_user": False,
            },
        )
    )

    # Without a cookie under auth_required=False, direct dev calls without Origin still work
    client.cookies.clear()
    dev_ok = client.post(
        "/v1/rules/profiles",
        json={
            "tenant_id": TENANT_ID,
            "name": "Dev No Cookie",
            "keywords": ["water"],
            "enabled_by_user": False,
        },
    )
    assert dev_ok.status_code == 201, dev_ok.text


def test_get_oauth_callbacks_nonstandard_unsafe_method_and_worker_traversal(
    tmp_path: Path,
) -> None:
    import asyncio

    client = _create_client(tmp_path, web_allowed_origins=[TRUSTED_ORIGIN])
    _seed_tenant_and_owner(client)
    session_token = _login_cookie(client)

    # 1. GET storage OAuth callbacks remain allowed with cookie + cross-site Referer / no Origin
    for callback_path, referer in (
        (
            "/v1/admin/storage/google-drive/oauth/callback",
            "https://accounts.google.com/",
        ),
        (
            "/v1/admin/storage/onedrive/oauth/callback",
            "https://login.microsoftonline.com/",
        ),
    ):
        oauth_resp = client.get(
            callback_path,
            params={"code": "fake-code", "state": "invalid-state"},
            headers={"Referer": referer},
        )
        assert oauth_resp.status_code != 403, oauth_resp.text
        assert oauth_resp.json().get("code") != "untrusted_request_origin"

    # 2. Nonstandard unsafe HTTP method with cookie + hostile Origin is rejected before routing (403, not 405)
    nonstandard_resp = client.request(
        "LOCK",
        "/v1/rules/profiles",
        headers={"Origin": HOSTILE_ORIGIN},
    )
    _assert_untrusted_origin_403(nonstandard_resp)

    # 3. Raw ASGI path with decoded `..` segments under /internal/worker/ MUST NOT bypass CSRF
    async def _invoke_raw_traversal() -> tuple[int, dict[str, Any], dict[str, str]]:
        status_code = 0
        resp_headers: dict[str, str] = {}
        body_chunks: list[bytes] = []

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/internal/worker/../v1/rules/profiles",
            "raw_path": b"/internal/worker/../v1/rules/profiles",
            "query_string": b"",
            "headers": [
                (b"host", b"testserver"),
                (b"origin", HOSTILE_ORIGIN.encode("ascii")),
                (b"cookie", f"egp_session={session_token}".encode("ascii")),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }

        async def _receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def _send(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                resp_headers.update(
                    {
                        k.decode("latin-1").lower(): v.decode("latin-1")
                        for k, v in message.get("headers", [])
                    }
                )
            elif message["type"] == "http.response.body":
                body_chunks.append(message.get("body", b""))

        await client.app(scope, _receive, _send)
        return status_code, json.loads(b"".join(body_chunks)), resp_headers

    traversal_status, traversal_body, traversal_headers = asyncio.run(
        _invoke_raw_traversal()
    )
    assert traversal_status == 403
    assert traversal_body == {
        "detail": "untrusted request origin",
        "code": "untrusted_request_origin",
    }
    assert "access-control-allow-origin" not in traversal_headers
