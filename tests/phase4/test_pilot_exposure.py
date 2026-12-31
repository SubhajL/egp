"""Behavioral RED/GREEN acceptance tests for PR-1G-1 pilot exposure default-deny."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from egp_api.lambda_handlers import opn_webhook, runtime_config
from egp_api.services.payment_provider import (
    CreatedPaymentRequest,
    ParsedPaymentCallback,
)
from egp_db.dev_postgres import TempPostgresCluster, postgres_binaries_available
from egp_db.migration_runner import apply_migrations
from egp_db.repositories.auth_repo import hash_password
from egp_db.repositories.project_repo import build_project_upsert_record
from egp_shared_types.enums import (
    BillingPaymentMethod,
    BillingPaymentRequestStatus,
    BillingPaymentStatus,
    BillingRecordStatus,
    ProcurementType,
    ProjectState,
    UserRole,
)
from tests.support.app_factory import create_test_app as create_app
from tests.support.artifact_fixtures import valid_pdf
from tests.support.jwt_factory import mint_machine_jwt

TENANT_A = "11111111-1111-1111-1111-111111111111"
TENANT_B = "22222222-2222-2222-2222-222222222222"
USER_INVITED_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
USER_UNINVITED_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
USER_OTHER_ID = "cccccccc-cccc-cccc-cccc-cccccccccccc"
USER_SUPPORT_ID = "dddddddd-dddd-dddd-dddd-dddddddddddd"
JWT_SECRET = "pilot-exposure-test-jwt-secret-32b"
PAYMENT_CALLBACK_SECRET = "pilot-exposure-callback-secret"
WORKER_TOKEN = "pilot-exposure-worker-token"
TRUSTED_ORIGIN = "http://localhost:3000"
HOSTILE_ORIGIN = "https://evil.example"
PASSWORD = "correct horse battery staple"


def _require_postgres_or_skip() -> None:
    if not postgres_binaries_available():
        if os.environ.get("EGP_REQUIRE_POSTGRES_TESTS") == "1":
            pytest.fail(
                "PostgreSQL binaries are required when EGP_REQUIRE_POSTGRES_TESTS=1"
            )
        pytest.skip("PostgreSQL binaries are unavailable")


def _utc_today() -> date:
    return datetime.now(UTC).date()


def _opn_signature(secret: str, raw_body: str) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        raw_body.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _line_signature(secret: str, raw_body: str) -> str:
    digest = hmac.new(
        secret.encode("utf-8"),
        raw_body.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def _stripe_signature(
    secret: str, raw_body: str, timestamp: int = 1_750_000_000
) -> str:
    signed_payload = f"{timestamp}.{raw_body}"
    sig = hmac.new(
        secret.encode("utf-8"),
        signed_payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"t={timestamp},v1={sig}"


class _StubWebhookProvider:
    def __init__(
        self, *, secret: str = "skey_test_pilot", amount: str = "25.00"
    ) -> None:
        self._secret = secret
        self.last_amount = amount

    def create_payment_request(self, *, request):
        self.last_amount = str(request.amount)
        return CreatedPaymentRequest(
            provider=request.provider,
            payment_method=BillingPaymentMethod.PROMPTPAY_QR,
            status=BillingPaymentRequestStatus.PENDING,
            provider_reference="chrg_pilot_test_001",
            payment_url="https://pay.test/chrg_pilot_test_001",
            qr_payload="000201010212",
            qr_svg="<svg></svg>",
            amount=request.amount,
            currency=request.currency,
            expires_at="2026-12-31T23:59:59+00:00",
        )

    def parse_callback(self, *, payload, headers=None, raw_body=None):
        norm = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        sig = norm.get("x-opn-signature", "").strip()
        stripe_sig = norm.get("stripe-signature", "").strip()
        if sig:
            if raw_body is None or sig != _opn_signature(self._secret, raw_body):
                raise ValueError("invalid opn webhook signature")
        elif stripe_sig:
            if raw_body is None or stripe_sig != _stripe_signature(
                self._secret, raw_body
            ):
                raise ValueError("invalid stripe signature")
        else:
            raise ValueError("missing signature")
        return ParsedPaymentCallback(
            provider_event_id=str(payload.get("id") or "evt_pilot_001"),
            provider_reference="chrg_pilot_test_001",
            status=BillingPaymentRequestStatus.SETTLED,
            amount=f"{Decimal(self.last_amount):.2f}",
            currency="THB",
            occurred_at="2026-12-31T10:00:00+00:00",
            reference_code="chrg_pilot_test_001",
            payload_json=json.dumps(payload, ensure_ascii=True, sort_keys=True),
        )


def _snapshot_db(app) -> dict[str, object]:
    with app.state.db_engine.connect() as conn:
        counts = {
            table: conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
            for table in (
                "tenants",
                "users",
                "user_sessions",
                "account_action_tokens",
                "crawl_profiles",
                "billing_records",
                "notifications",
                "webhook_deliveries",
            )
        }
        sessions = [
            (
                str(r[0]),
                None if r[1] is None else str(r[1]),
                None if r[2] is None else str(r[2]),
            )
            for r in conn.execute(
                text(
                    "SELECT id, last_seen_at, revoked_at FROM user_sessions ORDER BY id"
                )
            ).all()
        ]
        tokens = [
            (str(r[0]), None if r[1] is None else str(r[1]))
            for r in conn.execute(
                text("SELECT id, consumed_at FROM account_action_tokens ORDER BY id")
            ).all()
        ]
    return {"counts": counts, "sessions": sessions, "tokens": tokens}


def _insert_tenant(app, *, tenant_id: str, slug: str) -> None:
    now = datetime.now(UTC)
    with app.state.db_engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO tenants (
                    id, name, slug, plan_code, is_active, created_at, updated_at
                ) VALUES (
                    :id, :name, :slug, 'monthly_membership', :is_active, :created_at, :updated_at
                )
                """
            ),
            {
                "id": tenant_id,
                "name": f"Tenant {slug}",
                "slug": slug,
                "is_active": True,
                "created_at": now,
                "updated_at": now,
            },
        )


def _insert_user(
    app,
    *,
    user_id: str,
    tenant_id: str,
    email: str,
    role: UserRole | str = UserRole.OWNER,
    email_verified_at: datetime | None = None,
) -> None:
    now = datetime.now(UTC)
    role_value = role.value if isinstance(role, UserRole) else str(role)
    with app.state.db_engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO users (
                    id, tenant_id, email, full_name, role, status,
                    password_hash, email_verified_at, mfa_secret, mfa_enabled,
                    created_at, updated_at
                ) VALUES (
                    :id, :tenant_id, :email, :full_name, :role, 'active',
                    :password_hash, :email_verified_at, NULL, :mfa_enabled,
                    :created_at, :updated_at
                )
                """
            ),
            {
                "id": user_id,
                "tenant_id": tenant_id,
                "email": email,
                "full_name": f"User {email}",
                "role": role_value,
                "password_hash": hash_password(PASSWORD),
                "email_verified_at": email_verified_at,
                "mfa_enabled": False,
                "created_at": now,
                "updated_at": now,
            },
        )


def _seed_tenant_user_project_doc(
    app,
    *,
    tenant_id: str,
    slug: str,
    user_id: str,
    email: str,
    role: UserRole = UserRole.OWNER,
    email_verified_at: datetime | None = None,
    seed_project_and_doc: bool = True,
) -> dict[str, str]:
    _insert_tenant(app, tenant_id=tenant_id, slug=slug)
    _insert_user(
        app,
        user_id=user_id,
        tenant_id=tenant_id,
        email=email,
        role=role,
        email_verified_at=email_verified_at,
    )
    # Seed active subscription directly via repository so entitlement checks pass
    # regardless of BillingService pilot fences.
    today = _utc_today()
    record = app.state.billing_repository.create_billing_record(
        tenant_id=tenant_id,
        record_number=f"INV-{slug.upper()}-001",
        plan_code="monthly_membership",
        status=BillingRecordStatus.AWAITING_PAYMENT,
        billing_period_start=today.isoformat(),
        billing_period_end=(today + timedelta(days=30)).isoformat(),
        amount_due="25.00",
        currency="THB",
        actor_subject="test-seed",
    )
    payment = app.state.billing_repository.record_payment(
        tenant_id=tenant_id,
        billing_record_id=record.record.id,
        payment_method=BillingPaymentMethod.BANK_TRANSFER,
        amount="25.00",
        currency="THB",
        reference_code=f"REF-{slug}",
        received_at=datetime.now(UTC).isoformat(),
        actor_subject="test-seed",
    )
    app.state.billing_repository.reconcile_payment(
        tenant_id=tenant_id,
        payment_id=payment.id,
        status=BillingPaymentStatus.RECONCILED,
        actor_subject="test-seed",
    )

    ids = {"tenant_id": tenant_id, "user_id": user_id}
    if seed_project_and_doc:
        project = app.state.project_repository.upsert_project(
            build_project_upsert_record(
                tenant_id=tenant_id,
                project_number=f"6910{slug[:4]}01",
                search_name="โครงการทดสอบ Pilot",
                detail_name="โครงการทดสอบ Pilot",
                project_name="โครงการทดสอบ Pilot",
                organization_name="กรมทดสอบ",
                proposal_submission_date="2026-12-31",
                budget_amount="1000000.00",
                procurement_type=ProcurementType.SERVICES,
                project_state=ProjectState.OPEN_INVITATION,
            ),
            source_status_text="ประกาศเชิญชวน",
        )
        stored = app.state.document_ingest_service.ingest_document_bytes(
            tenant_id=tenant_id,
            project_id=project.id,
            file_name="tor.pdf",
            file_bytes=valid_pdf("pilot verified artifact"),
            source_label="เอกสารประกวดราคา",
            source_status_text="ประกาศเชิญชวน",
            actor_subject="system:worker",
        )
        ids["project_id"] = project.id
        ids["document_id"] = stored.document.id
    return ids


# ---------------------------------------------------------------------------
# T1 — Anchor test: disabled public registration & unallowlisted customer
#      mutate NOTHING
# ---------------------------------------------------------------------------


def test_disabled_public_registration_and_unallowlisted_customer_mutate_nothing(
    tmp_path: Path,
) -> None:
    # (a) Default app (mode="off", EGP_PUBLIC_SIGNUP_ENABLED defaults False)
    default_db = f"sqlite+pysqlite:///{tmp_path / 'default.sqlite3'}"
    default_app = create_app(
        artifact_root=tmp_path / "artifacts-default",
        database_url=default_db,
        auth_required=True,
        jwt_secret=JWT_SECRET,
        payment_callback_secret=PAYMENT_CALLBACK_SECRET,
        web_allowed_origins=[TRUSTED_ORIGIN],
    )
    snap_default_before = _snapshot_db(default_app)
    with TestClient(default_app, raise_server_exceptions=True) as client:
        for path in ("/v1/auth/register", "/v1/auth/register/", "/v1/auth/register///"):
            # Valid JSON from trusted origin -> 403 public_registration_disabled
            r_valid = client.post(
                path,
                headers={"Origin": TRUSTED_ORIGIN},
                json={
                    "company_name": "Evil Corp",
                    "email": "attacker@evil.example",
                    "password": PASSWORD,
                },
            )
            assert r_valid.status_code == 403
            assert r_valid.json()["code"] == "public_registration_disabled"

            # Invalid-model JSON -> still 403 pre-body (never 422)
            r_invalid_model = client.post(
                path,
                headers={"Origin": TRUSTED_ORIGIN},
                json={"company_name": "X"},
            )
            assert r_invalid_model.status_code == 403
            assert r_invalid_model.json()["code"] == "public_registration_disabled"

            # Raw malformed bytes -> still 403 pre-body (never 422)
            r_malformed = client.post(
                path,
                headers={
                    "Origin": TRUSTED_ORIGIN,
                    "Content-Type": "application/json",
                },
                content=b"{bad",
            )
            assert r_malformed.status_code == 403
            assert r_malformed.json()["code"] == "public_registration_disabled"

            # Untrusted origin -> PR-1D Origin precedence 403 untrusted_request_origin
            r_hostile = client.post(
                path,
                headers={"Origin": HOSTILE_ORIGIN},
                json={
                    "company_name": "Evil Corp",
                    "email": "attacker@evil.example",
                    "password": PASSWORD,
                },
            )
            assert r_hostile.status_code == 403
            assert r_hostile.json()["code"] == "untrusted_request_origin"

        # Safe method GET /v1/auth/register -> 403 public_registration_disabled (never 405)
        r_get = client.get("/v1/auth/register")
        assert r_get.status_code == 403
        assert r_get.json()["code"] == "public_registration_disabled"

        # Unknown-email login when signup disabled -> 401 invalid_credentials (never registration_required)
        r_unknown = client.post(
            "/v1/auth/login",
            headers={"Origin": TRUSTED_ORIGIN},
            json={"email": "nobody@example.com", "password": PASSWORD},
        )
        assert r_unknown.status_code == 401
        assert r_unknown.json()["code"] == "invalid_credentials"

    assert _snapshot_db(default_app) == snap_default_before

    # (b) shared_operator_only denies every customer HTTP route with zero DB mutations
    shared_db = f"sqlite+pysqlite:///{tmp_path / 'shared.sqlite3'}"
    shared_app = create_app(
        artifact_root=tmp_path / "artifacts-shared",
        database_url=shared_db,
        auth_required=True,
        jwt_secret=JWT_SECRET,
        payment_callback_secret=PAYMENT_CALLBACK_SECRET,
        web_allowed_origins=[TRUSTED_ORIGIN],
        pilot_exposure_mode="shared_operator_only",
        pilot_allowed_tenant_ids=[TENANT_A],
    )
    seeded_shared = _seed_tenant_user_project_doc(
        shared_app,
        tenant_id=TENANT_A,
        slug="pilot-shared",
        user_id=USER_INVITED_ID,
        email="invited@pilot.example",
        email_verified_at=datetime.now(UTC),
    )
    shared_session = shared_app.state.auth_repository.create_session(
        tenant_id=TENANT_A,
        user_id=USER_INVITED_ID,
        expires_in_seconds=3600,
    )
    shared_invite_token = shared_app.state.auth_repository.create_account_action_token(
        tenant_id=TENANT_A,
        user_id=USER_INVITED_ID,
        purpose="invite",
        delivery_email="invited@pilot.example",
        expires_in_seconds=3600,
    )
    shared_reset_token = shared_app.state.auth_repository.create_account_action_token(
        tenant_id=TENANT_A,
        user_id=USER_INVITED_ID,
        purpose="password_reset",
        delivery_email="invited@pilot.example",
        expires_in_seconds=3600,
    )
    shared_verify_token = shared_app.state.auth_repository.create_account_action_token(
        tenant_id=TENANT_A,
        user_id=USER_INVITED_ID,
        purpose="email_verification",
        delivery_email="invited@pilot.example",
        expires_in_seconds=3600,
    )
    support_jwt = mint_machine_jwt(
        secret=JWT_SECRET,
        tenant_id=TENANT_A,
        subject=USER_SUPPORT_ID,
        role="support",
        extra_claims={"user_id": USER_SUPPORT_ID, "email": "support@pilot.example"},
    )
    owner_jwt = mint_machine_jwt(
        secret=JWT_SECRET,
        tenant_id=TENANT_A,
        subject=USER_INVITED_ID,
        role="owner",
        extra_claims={"user_id": USER_INVITED_ID, "email": "invited@pilot.example"},
    )

    download_spy_calls = 0
    orig_download = shared_app.state.document_ingest_service.download_document

    def _spy_download(*args, **kwargs):
        nonlocal download_spy_calls
        download_spy_calls += 1
        return orig_download(*args, **kwargs)

    shared_app.state.document_ingest_service.download_document = _spy_download
    snap_shared_before = _snapshot_db(shared_app)

    with TestClient(shared_app, raise_server_exceptions=True) as client:
        for hdrs, cookies in (
            ({"Origin": TRUSTED_ORIGIN}, {"egp_session": shared_session}),
            ({"Authorization": f"Bearer {owner_jwt}"}, {}),
            ({"Authorization": f"Bearer {support_jwt}"}, {}),
            ({"Authorization": "Bearer not-a-valid-jwt"}, {}),
            ({}, {}),
        ):
            for method, path in (
                ("GET", "/v1/me"),
                ("GET", "/v1/projects"),
                ("GET", f"/v1/documents/{seeded_shared['document_id']}/download"),
                ("GET", f"/v1/documents/{seeded_shared['document_id']}/download-link"),
                ("GET", "/v1/billing/plans"),
                ("GET", "/v1/billing/payment-config"),
                ("POST", "/v1/rules/profiles"),
            ):
                r = client.request(
                    method,
                    path,
                    headers=hdrs,
                    cookies=cookies,
                    json={"name": "x", "keywords": ["k"]} if method == "POST" else None,
                )
                assert r.status_code == 403, (
                    f"{method} {path} -> {r.status_code} {r.text}"
                )
                assert r.json()["code"] == "pilot_customer_access_denied"

        # Cookie + hostile origin + invalid bearer on unsafe method -> PR-1D Origin precedence
        r_csrf = client.post(
            "/v1/rules/profiles",
            headers={
                "Origin": HOSTILE_ORIGIN,
                "Authorization": "Bearer invalid-token",
            },
            cookies={"egp_session": shared_session},
            json={"name": "x", "keywords": ["k"]},
        )
        assert r_csrf.status_code == 403
        assert r_csrf.json()["code"] == "untrusted_request_origin"

        # Auth lifecycle endpoints denied pre-body with zero mutations
        for path, body in (
            (
                "/v1/auth/login",
                {"email": "invited@pilot.example", "password": PASSWORD},
            ),
            (
                "/v1/auth/invite/accept",
                {"token": shared_invite_token, "password": PASSWORD},
            ),
            (
                "/v1/auth/password/forgot",
                {"tenant_slug": "pilot-shared", "email": "invited@pilot.example"},
            ),
            (
                "/v1/auth/password/reset",
                {"token": shared_reset_token, "password": PASSWORD},
            ),
            ("/v1/auth/email/verify", {"token": shared_verify_token}),
            ("/v1/auth/logout", None),
        ):
            r = client.post(
                path,
                headers={"Origin": TRUSTED_ORIGIN},
                cookies={"egp_session": shared_session},
                json=body,
            )
            assert r.status_code == 403, f"{path} -> {r.status_code} {r.text}"
            assert r.json()["code"] == "pilot_customer_access_denied"

    assert download_spy_calls == 0
    assert _snapshot_db(shared_app) == snap_shared_before

    # (c) isolated_invited denies unallowlisted tenant, uninvited verified user, and invalid bearer
    iso_db = f"sqlite+pysqlite:///{tmp_path / 'isolated.sqlite3'}"
    iso_app = create_app(
        artifact_root=tmp_path / "artifacts-iso",
        database_url=iso_db,
        auth_required=True,
        jwt_secret=JWT_SECRET,
        payment_callback_secret=PAYMENT_CALLBACK_SECRET,
        web_allowed_origins=[TRUSTED_ORIGIN],
        pilot_exposure_mode="isolated_invited",
        pilot_allowed_tenant_ids=[TENANT_A],
        pilot_invited_user_emails=["invited@pilot.example"],
    )
    seeded_a = _seed_tenant_user_project_doc(
        iso_app,
        tenant_id=TENANT_A,
        slug="pilot-a",
        user_id=USER_INVITED_ID,
        email="invited@pilot.example",
        email_verified_at=None,
    )
    # Uninvited user inside TENANT_A with email_verified_at != None
    _insert_user(
        iso_app,
        user_id=USER_UNINVITED_ID,
        tenant_id=TENANT_A,
        email="uninvited@pilot.example",
        role=UserRole.OWNER,
        email_verified_at=datetime.now(UTC),
    )
    # User in unallowlisted TENANT_B
    _seed_tenant_user_project_doc(
        iso_app,
        tenant_id=TENANT_B,
        slug="other-b",
        user_id=USER_OTHER_ID,
        email="invited@pilot.example",
        email_verified_at=datetime.now(UTC),
        seed_project_and_doc=False,
    )
    uninvited_session = iso_app.state.auth_repository.create_session(
        tenant_id=TENANT_A,
        user_id=USER_UNINVITED_ID,
        expires_in_seconds=3600,
    )
    other_tenant_session = iso_app.state.auth_repository.create_session(
        tenant_id=TENANT_B,
        user_id=USER_OTHER_ID,
        expires_in_seconds=3600,
    )
    uninvited_jwt = mint_machine_jwt(
        secret=JWT_SECRET,
        tenant_id=TENANT_A,
        subject=USER_UNINVITED_ID,
        role="owner",
        extra_claims={"user_id": USER_UNINVITED_ID, "email": "uninvited@pilot.example"},
    )
    other_tenant_jwt = mint_machine_jwt(
        secret=JWT_SECRET,
        tenant_id=TENANT_B,
        subject=USER_OTHER_ID,
        role="owner",
        extra_claims={"user_id": USER_OTHER_ID, "email": "invited@pilot.example"},
    )
    snap_iso_before = _snapshot_db(iso_app)

    with TestClient(iso_app, raise_server_exceptions=True) as client:
        # Uninvited user with verified email -> 403 pilot_user_not_invited
        for hdrs, cookies in (
            ({}, {"egp_session": uninvited_session}),
            ({"Authorization": f"Bearer {uninvited_jwt}"}, {}),
        ):
            r = client.get("/v1/me", headers=hdrs, cookies=cookies)
            assert r.status_code == 403
            assert r.json()["code"] == "pilot_user_not_invited"
            r_dl = client.get(
                f"/v1/documents/{seeded_a['document_id']}/download",
                headers=hdrs,
                cookies=cookies,
            )
            assert r_dl.status_code == 403
            assert r_dl.json()["code"] == "pilot_user_not_invited"

        # Unallowlisted tenant -> 403 pilot_tenant_not_allowlisted (tenant beats email)
        for hdrs, cookies in (
            ({}, {"egp_session": other_tenant_session}),
            ({"Authorization": f"Bearer {other_tenant_jwt}"}, {}),
        ):
            r = client.get("/v1/me", headers=hdrs, cookies=cookies)
            assert r.status_code == 403
            assert r.json()["code"] == "pilot_tenant_not_allowlisted"

        # Logout for uninvited / unallowlisted session does NOT revoke session
        r_logout_uninv = client.post(
            "/v1/auth/logout",
            headers={"Origin": TRUSTED_ORIGIN},
            cookies={"egp_session": uninvited_session},
        )
        assert r_logout_uninv.status_code == 403
        assert r_logout_uninv.json()["code"] == "pilot_user_not_invited"

        r_logout_other = client.post(
            "/v1/auth/logout",
            headers={"Origin": TRUSTED_ORIGIN},
            cookies={"egp_session": other_tenant_session},
        )
        assert r_logout_other.status_code == 403
        assert r_logout_other.json()["code"] == "pilot_tenant_not_allowlisted"

        # Invalid bearer on /v1/auth/logout -> 401
        r_logout_bad_bearer = client.post(
            "/v1/auth/logout",
            headers={"Origin": TRUSTED_ORIGIN, "Authorization": "Bearer invalid"},
            cookies={"egp_session": uninvited_session},
        )
        assert r_logout_bad_bearer.status_code == 401

        # Uninvited JWT on /v1/auth/logout with bogus cookie -> 403 pilot_user_not_invited
        r_logout_uninv_jwt = client.post(
            "/v1/auth/logout",
            headers={
                "Origin": TRUSTED_ORIGIN,
                "Authorization": f"Bearer {uninvited_jwt}",
            },
            cookies={"egp_session": "bogus-nonexistent-session"},
        )
        assert r_logout_uninv_jwt.status_code == 403
        assert r_logout_uninv_jwt.json()["code"] == "pilot_user_not_invited"

        # Invalid bearer on other mutating auth lifecycle endpoints -> 401 pre-route
        for auth_path, auth_payload in (
            (
                "/v1/auth/login",
                {"email": "invited@pilot.example", "password": PASSWORD},
            ),
            (
                "/v1/auth/password/forgot",
                {"tenant_slug": "pilot-a", "email": "invited@pilot.example"},
            ),
            ("/v1/auth/password/reset", {"token": "tok", "password": PASSWORD}),
            ("/v1/auth/invite/accept", {"token": "tok", "password": PASSWORD}),
            ("/v1/auth/email/verify", {"token": "tok"}),
        ):
            r_auth_bad_bearer = client.post(
                auth_path,
                headers={"Origin": TRUSTED_ORIGIN, "Authorization": "Bearer invalid"},
                json=auth_payload,
            )
            assert r_auth_bad_bearer.status_code == 401, (
                f"{auth_path} -> {r_auth_bad_bearer.status_code}"
            )

        # Password forgot for unallowlisted tenant or uninvited email -> 403 & 0 tokens
        r_forgot_tenant = client.post(
            "/v1/auth/password/forgot",
            headers={"Origin": TRUSTED_ORIGIN},
            json={"tenant_slug": "other-b", "email": "invited@pilot.example"},
        )
        assert r_forgot_tenant.status_code == 403
        assert r_forgot_tenant.json()["code"] == "pilot_tenant_not_allowlisted"

        r_forgot_email = client.post(
            "/v1/auth/password/forgot",
            headers={"Origin": TRUSTED_ORIGIN},
            json={"tenant_slug": "pilot-a", "email": "uninvited@pilot.example"},
        )
        assert r_forgot_email.status_code == 403
        assert r_forgot_email.json()["code"] == "pilot_user_not_invited"

        # Invalid bearer on protected route -> 401 (no cookie fallback)
        r_bad_bearer = client.get(
            "/v1/me",
            headers={"Authorization": "Bearer bogus-token"},
            cookies={"egp_session": uninvited_session},
        )
        assert r_bad_bearer.status_code == 401

    assert _snapshot_db(iso_app) == snap_iso_before


# ---------------------------------------------------------------------------
# T2 — Explicit dev registration opt-in preserves characterized flow
# ---------------------------------------------------------------------------


def test_explicit_dev_registration_preserves_characterized_flow(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite+pysqlite:///{tmp_path / 'dev-optin.sqlite3'}"
    app = create_app(
        artifact_root=tmp_path / "artifacts",
        database_url=db_url,
        auth_required=True,
        jwt_secret=JWT_SECRET,
        payment_callback_secret=PAYMENT_CALLBACK_SECRET,
        web_allowed_origins=[TRUSTED_ORIGIN],
        public_signup_enabled=True,
        pilot_exposure_mode="off",
    )
    with TestClient(app, headers={"Origin": TRUSTED_ORIGIN}) as client:
        ok = client.post(
            "/v1/auth/register",
            json={
                "company_name": "Dev Optin Co",
                "email": "dev@optin.example",
                "password": PASSWORD,
            },
        )
        assert ok.status_code == 200
        assert ok.json()["user"]["email"] == "dev@optin.example"

        dup = client.post(
            "/v1/auth/register",
            json={
                "company_name": "Dev Optin Co 2",
                "email": "dev@optin.example",
                "password": PASSWORD,
            },
        )
        assert dup.status_code == 409
        assert dup.json()["code"] == "account_already_exists"

        short_pw = client.post(
            "/v1/auth/register",
            json={
                "company_name": "Short PW Co",
                "email": "short@optin.example",
                "password": "short",
            },
        )
        assert short_pw.status_code == 422
        assert short_pw.json()["code"] == "validation_password_too_short"

        unknown_login = client.post(
            "/v1/auth/login",
            json={"email": "missing@optin.example", "password": PASSWORD},
        )
        assert unknown_login.status_code == 401
        assert unknown_login.json()["code"] == "registration_required"


# ---------------------------------------------------------------------------
# T3 — Startup rejects all 12 incompatible pilot configurations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "env_overrides,app_kwargs",
    [
        # 1. Malformed EGP_PUBLIC_SIGNUP_ENABLED (incl. whitespace-only)
        ({"EGP_PUBLIC_SIGNUP_ENABLED": "maybe"}, {}),
        ({"EGP_PUBLIC_SIGNUP_ENABLED": "   "}, {}),
        # 2. Malformed EGP_PILOT_EXPOSURE_MODE (incl. whitespace-only)
        ({"EGP_PILOT_EXPOSURE_MODE": "public_beta"}, {}),
        ({"EGP_PILOT_EXPOSURE_MODE": "   "}, {}),
        # 3. Malformed UUID in EGP_PILOT_ALLOWED_TENANT_IDS
        (
            {},
            {
                "pilot_exposure_mode": "shared_operator_only",
                "pilot_allowed_tenant_ids": ["not-a-uuid"],
            },
        ),
        # 4. Wildcard/invalid email in EGP_PILOT_INVITED_USER_EMAILS
        (
            {},
            {
                "pilot_exposure_mode": "isolated_invited",
                "pilot_allowed_tenant_ids": [TENANT_A],
                "pilot_invited_user_emails": ["*@pilot.example"],
            },
        ),
        (
            {},
            {
                "pilot_exposure_mode": "isolated_invited",
                "pilot_allowed_tenant_ids": [TENANT_A],
                "pilot_invited_user_emails": [".bad@pilot.example"],
            },
        ),
        # 5. Pilot mode + public_signup_enabled=True
        (
            {},
            {
                "public_signup_enabled": True,
                "pilot_exposure_mode": "shared_operator_only",
                "pilot_allowed_tenant_ids": [TENANT_A],
            },
        ),
        # 6. Pilot mode + auth_required=False
        (
            {},
            {
                "auth_required": False,
                "pilot_exposure_mode": "shared_operator_only",
                "pilot_allowed_tenant_ids": [TENANT_A],
            },
        ),
        # 7. Pilot mode + crawler_agent_protocol="shadow"
        (
            {},
            {
                "crawler_agent_protocol": "shadow",
                "pilot_exposure_mode": "shared_operator_only",
                "pilot_allowed_tenant_ids": [TENANT_A],
            },
        ),
        # 8. Pilot mode + empty allowed_tenant_ids
        (
            {},
            {
                "pilot_exposure_mode": "shared_operator_only",
                "pilot_allowed_tenant_ids": [],
            },
        ),
        # 9. shared_operator_only + non-empty invited_user_emails
        (
            {},
            {
                "pilot_exposure_mode": "shared_operator_only",
                "pilot_allowed_tenant_ids": [TENANT_A],
                "pilot_invited_user_emails": ["invited@pilot.example"],
            },
        ),
        # 10. isolated_invited + 2 allowed_tenant_ids
        (
            {},
            {
                "pilot_exposure_mode": "isolated_invited",
                "pilot_allowed_tenant_ids": [TENANT_A, TENANT_B],
                "pilot_invited_user_emails": ["invited@pilot.example"],
            },
        ),
        # 11. isolated_invited + empty invited_user_emails
        (
            {},
            {
                "pilot_exposure_mode": "isolated_invited",
                "pilot_allowed_tenant_ids": [TENANT_A],
                "pilot_invited_user_emails": [],
            },
        ),
        # 12. isolated_invited + verified_artifact_serving_enforced=False
        (
            {"EGP_VERIFIED_ARTIFACT_SERVING_ENFORCED": "false"},
            {
                "pilot_exposure_mode": "isolated_invited",
                "pilot_allowed_tenant_ids": [TENANT_A],
                "pilot_invited_user_emails": ["invited@pilot.example"],
            },
        ),
    ],
)
def test_startup_rejects_incompatible_pilot_configurations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_overrides: dict[str, str],
    app_kwargs: dict[str, object],
) -> None:
    for key, val in env_overrides.items():
        monkeypatch.setenv(key, val)
    base_kwargs: dict[str, object] = {
        "artifact_root": tmp_path / "artifacts",
        "database_url": f"sqlite+pysqlite:///{tmp_path / 'invalid.sqlite3'}",
        "auth_required": True,
        "jwt_secret": JWT_SECRET,
        "payment_callback_secret": PAYMENT_CALLBACK_SECRET,
    }
    base_kwargs.update(app_kwargs)
    with pytest.raises(RuntimeError):
        create_app(**base_kwargs)


# ---------------------------------------------------------------------------
# T4 — shared_operator_only denies direct service & signed-URL calls
# ---------------------------------------------------------------------------


def test_shared_operator_only_denies_service_and_signed_url_direct_calls(
    tmp_path: Path,
) -> None:
    from egp_api.auth import AuthContext
    from egp_api.pilot_exposure import PilotExposureDeniedError

    app = create_app(
        artifact_root=tmp_path / "artifacts",
        database_url=f"sqlite+pysqlite:///{tmp_path / 'direct.sqlite3'}",
        auth_required=True,
        jwt_secret=JWT_SECRET,
        payment_callback_secret=PAYMENT_CALLBACK_SECRET,
        pilot_exposure_mode="shared_operator_only",
        pilot_allowed_tenant_ids=[TENANT_A],
    )
    seeded = _seed_tenant_user_project_doc(
        app,
        tenant_id=TENANT_A,
        slug="shared-direct",
        user_id=USER_INVITED_ID,
        email="invited@pilot.example",
    )
    session_token = app.state.auth_repository.create_session(
        tenant_id=TENANT_A,
        user_id=USER_INVITED_ID,
        expires_in_seconds=3600,
    )
    fake_ctx = AuthContext(
        tenant_id=TENANT_A,
        subject=USER_INVITED_ID,
        claims={},
        user_id=USER_INVITED_ID,
        email="invited@pilot.example",
        role="owner",
    )

    signed_url_calls = 0
    store = app.state.document_repository._artifact_store
    orig_download_url = store.download_url

    def _spy_download_url(*args, **kwargs):
        nonlocal signed_url_calls
        signed_url_calls += 1
        return orig_download_url(*args, **kwargs)

    store.download_url = _spy_download_url

    auth_svc = app.state.auth_service
    for call in (
        lambda: auth_svc.register(
            company_name="X", email="x@example.com", password=PASSWORD
        ),
        lambda: auth_svc.login(
            tenant_slug="shared-direct",
            email="invited@pilot.example",
            password=PASSWORD,
        ),
        lambda: auth_svc.authenticate_session(session_token),
        lambda: auth_svc.describe_current(fake_ctx),
        lambda: auth_svc.accept_invite(token="tok", password=PASSWORD),
        lambda: auth_svc.issue_user_invite(tenant_id=TENANT_A, user_id=USER_INVITED_ID),
        lambda: auth_svc.request_password_reset(
            tenant_slug="shared-direct", email="invited@pilot.example"
        ),
        lambda: auth_svc.reset_password(token="tok", password=PASSWORD),
        lambda: auth_svc.send_email_verification(fake_ctx),
        lambda: auth_svc.verify_email(token="tok"),
        lambda: auth_svc.setup_mfa(fake_ctx),
        lambda: auth_svc.enable_mfa(fake_ctx, code="123456"),
        lambda: auth_svc.disable_mfa(fake_ctx, code="123456"),
        lambda: auth_svc.revoke_session(session_token=session_token),
    ):
        with pytest.raises(PilotExposureDeniedError):
            call()

    doc_svc = app.state.document_ingest_service
    for call in (
        lambda: doc_svc.get_download_url(
            tenant_id=TENANT_A, document_id=seeded["document_id"]
        ),
        lambda: doc_svc.get_document_download_link(
            tenant_id=TENANT_A, document_id=seeded["document_id"]
        ),
        lambda: doc_svc.download_document(
            tenant_id=TENANT_A, document_id=seeded["document_id"]
        ),
        lambda: doc_svc.iter_document_bytes(
            tenant_id=TENANT_A, document_id=seeded["document_id"]
        ),
        lambda: doc_svc.get_document_metadata(
            tenant_id=TENANT_A, document_id=seeded["document_id"]
        ),
        lambda: doc_svc.list_documents(
            tenant_id=TENANT_A, project_id=seeded["project_id"]
        ),
        lambda: doc_svc.list_documents_with_capture_status(
            tenant_id=TENANT_A, project_id=seeded["project_id"]
        ),
        lambda: doc_svc.list_document_diffs(
            tenant_id=TENANT_A, project_id=seeded["project_id"]
        ),
        lambda: doc_svc.get_document_diff(
            tenant_id=TENANT_A,
            document_id=seeded["document_id"],
            other_document_id=seeded["document_id"],
        ),
        lambda: doc_svc.list_document_reviews(
            tenant_id=TENANT_A, project_id=seeded["project_id"]
        ),
        lambda: doc_svc.apply_document_review_action(
            tenant_id=TENANT_A, review_id="rev-1", action="approve"
        ),
        lambda: doc_svc.ingest_document(
            tenant_id=TENANT_A,
            project_id=seeded["project_id"],
            file_name="x.pdf",
            content_base64=base64.b64encode(valid_pdf("x")).decode("ascii"),
            source_label="tor",
            source_status_text="open",
        ),
    ):
        with pytest.raises(PilotExposureDeniedError):
            call()

    with pytest.raises(PilotExposureDeniedError):
        app.state.export_service.export_to_excel(tenant_id=TENANT_A)

    assert signed_url_calls == 0


# ---------------------------------------------------------------------------
# T5 — isolated_invited allows verified read/download, blocks mutations,
#      unverified ownership, synthetic JWT, and immediately revokes deactivated users
# ---------------------------------------------------------------------------


def test_isolated_invited_allows_verified_read_download_and_blocks_mutations_and_unverified_ownership(
    tmp_path: Path,
) -> None:
    from egp_api.pilot_exposure import PilotExposureDeniedError

    db_url = f"sqlite+pysqlite:///{tmp_path / 'isolated-full.sqlite3'}"
    artifact_root = tmp_path / "artifacts"
    app = create_app(
        artifact_root=artifact_root,
        database_url=db_url,
        auth_required=True,
        jwt_secret=JWT_SECRET,
        payment_callback_secret=PAYMENT_CALLBACK_SECRET,
        web_allowed_origins=[TRUSTED_ORIGIN],
        pilot_exposure_mode="isolated_invited",
        pilot_allowed_tenant_ids=[TENANT_A],
        pilot_invited_user_emails=["invited@pilot.example"],
    )
    seeded = _seed_tenant_user_project_doc(
        app,
        tenant_id=TENANT_A,
        slug="pilot-iso",
        user_id=USER_INVITED_ID,
        email="invited@pilot.example",
        role=UserRole.OWNER,
        email_verified_at=None,
    )
    # Seed overdue billing record to verify requires_billing_update stays False in pilot mode
    app.state.billing_repository.create_billing_record(
        tenant_id=TENANT_A,
        record_number="INV-OVERDUE-PILOT",
        plan_code="monthly_membership",
        status=BillingRecordStatus.OVERDUE,
        billing_period_start="2026-01-01",
        billing_period_end="2026-01-31",
        amount_due="25.00",
        currency="THB",
        actor_subject="test-seed",
    )
    # Also seed an uninvited verified user in TENANT_A
    _insert_user(
        app,
        user_id=USER_UNINVITED_ID,
        tenant_id=TENANT_A,
        email="uninvited@pilot.example",
        role=UserRole.OWNER,
        email_verified_at=datetime.now(UTC),
    )
    # Seed a tampered/unverified PDF to prove C1-E still enforces 422
    tampered_stored = app.state.document_ingest_service.ingest_document_bytes(
        tenant_id=TENANT_A,
        project_id=seeded["project_id"],
        file_name="tampered.pdf",
        file_bytes=valid_pdf("will be tampered"),
        source_label="เอกสารประกวดราคา",
        source_status_text="ประกาศเชิญชวน",
        actor_subject="system:worker",
    )
    (artifact_root / tampered_stored.document.storage_key).write_bytes(
        b"<html>tampered</html>"
    )

    # Scoped invite token for invited@pilot.example
    good_invite_token = app.state.auth_repository.create_account_action_token(
        tenant_id=TENANT_A,
        user_id=USER_INVITED_ID,
        purpose="invite",
        delivery_email="invited@pilot.example",
        expires_in_seconds=3600,
    )
    # Null delivery_email & mismatched delivery_email tokens for invited@pilot.example
    null_invite_token = app.state.auth_repository.create_account_action_token(
        tenant_id=TENANT_A,
        user_id=USER_INVITED_ID,
        purpose="invite",
        delivery_email=None,
        expires_in_seconds=3600,
        revoke_existing=False,
    )
    mismatch_reset_token = app.state.auth_repository.create_account_action_token(
        tenant_id=TENANT_A,
        user_id=USER_INVITED_ID,
        purpose="password_reset",
        delivery_email="other@pilot.example",
        expires_in_seconds=3600,
    )
    null_verify_token = app.state.auth_repository.create_account_action_token(
        tenant_id=TENANT_A,
        user_id=USER_INVITED_ID,
        purpose="email_verification",
        delivery_email=None,
        expires_in_seconds=3600,
    )
    uninvited_invite_token = app.state.auth_repository.create_account_action_token(
        tenant_id=TENANT_A,
        user_id=USER_UNINVITED_ID,
        purpose="invite",
        delivery_email="uninvited@pilot.example",
        expires_in_seconds=3600,
    )

    with TestClient(app, headers={"Origin": TRUSTED_ORIGIN}) as client:
        # (d) Null/mismatched delivery_email tokens fail closed without consuming token
        for path, payload in (
            (
                "/v1/auth/invite/accept",
                {"token": null_invite_token, "password": PASSWORD},
            ),
            (
                "/v1/auth/password/reset",
                {"token": mismatch_reset_token, "password": PASSWORD},
            ),
            ("/v1/auth/email/verify", {"token": null_verify_token}),
            (
                "/v1/auth/invite/accept",
                {"token": uninvited_invite_token, "password": PASSWORD},
            ),
        ):
            res = client.post(path, json=payload)
            assert res.status_code == 403, f"{path} -> {res.status_code} {res.text}"
            assert res.json()["code"] == "pilot_user_not_invited"

        with app.state.db_engine.connect() as conn:
            unconsumed_count = conn.execute(
                text(
                    "SELECT COUNT(*) FROM account_action_tokens WHERE consumed_at IS NULL"
                )
            ).scalar_one()
            assert unconsumed_count == 5

        # (a) Invited user accepts scoped invite -> 200, replay rejected
        accepted = client.post(
            "/v1/auth/invite/accept",
            json={"token": good_invite_token, "password": PASSWORD},
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["requires_billing_update"] is False

        replay = client.post(
            "/v1/auth/invite/accept",
            json={"token": good_invite_token, "password": PASSWORD},
        )
        assert replay.status_code == 400

        # Login succeeds with requires_billing_update=False
        logged_in = client.post(
            "/v1/auth/login",
            json={"email": "invited@pilot.example", "password": PASSWORD},
        )
        assert logged_in.status_code == 200
        assert logged_in.json()["requires_billing_update"] is False

        # Approved read/download subset succeeds
        assert client.get("/v1/me").status_code == 200
        assert client.get("/v1/dashboard/summary").status_code == 200
        assert client.get("/v1/projects").status_code == 200
        assert client.get(f"/v1/projects/{seeded['project_id']}").status_code == 200
        assert (
            client.get(f"/v1/documents/projects/{seeded['project_id']}").status_code
            == 200
        )
        assert client.get("/v1/runs").status_code == 200
        assert client.get("/v1/rules").status_code == 200

        dl = client.get(f"/v1/documents/{seeded['document_id']}/download")
        assert dl.status_code == 200
        assert dl.headers.get("x-content-type-options") == "nosniff"
        assert "sandbox" in (dl.headers.get("content-security-policy") or "")

        dl_link = client.get(f"/v1/documents/{seeded['document_id']}/download-link")
        assert dl_link.status_code == 200
        assert dl_link.json()["direct"] is False

        # C1-E unverified/tampered artifact still rejected (422)
        dl_tampered = client.get(
            f"/v1/documents/{tampered_stored.document.id}/download"
        )
        assert dl_tampered.status_code == 422

        # Excel export returns 200 AND suppresses EXPORT_READY notifications/webhooks
        export_res = client.get("/v1/exports/excel")
        assert export_res.status_code == 200
        with app.state.db_engine.connect() as conn:
            assert (
                conn.execute(text("SELECT COUNT(*) FROM notifications")).scalar_one()
                == 0
            )
            assert (
                conn.execute(
                    text("SELECT COUNT(*) FROM webhook_deliveries")
                ).scalar_one()
                == 0
            )

        # Foreign ?tenant_id= -> 403 pilot_tenant_not_allowlisted
        foreign_res = client.get("/v1/projects", params={"tenant_id": TENANT_B})
        assert foreign_res.status_code == 403
        assert foreign_res.json()["code"] == "pilot_tenant_not_allowlisted"

        # (b) Mutations, compare/review, billing, admin, webhooks denied 403 pilot_route_denied
        for method, path, body in (
            ("POST", "/v1/rules/profiles", b"{malformed"),
            ("POST", "/v1/rules/recrawl", None),
            ("POST", "/v1/runs", b"{}"),
            ("POST", "/v1/documents/ingest", b"{}"),
            ("GET", f"/v1/documents/projects/{seeded['project_id']}/diffs", None),
            ("GET", f"/v1/documents/projects/{seeded['project_id']}/reviews", None),
            ("GET", "/v1/billing/plans", None),
            ("GET", "/v1/billing/payment-config", None),
            ("POST", "/v1/billing/records", b"{}"),
            ("POST", "/v1/admin/users", b"{}"),
            ("GET", "/v1/admin/storage/google-drive/oauth/callback", None),
            ("GET", "/v1/admin/support/tenants", None),
            ("POST", "/v1/webhooks", b"{}"),
            ("POST", "/v1/auth/email/verification/send", None),
        ):
            r = client.request(
                method,
                path,
                content=body,
                headers={"Content-Type": "application/json"}
                if body is not None
                else None,
            )
            assert r.status_code == 403, f"{method} {path} -> {r.status_code} {r.text}"
            assert r.json()["code"] == "pilot_route_denied"

        # (c) Uninvited verified user denied on login & direct DocumentIngestService
        uninv_login = client.post(
            "/v1/auth/login",
            json={"email": "uninvited@pilot.example", "password": PASSWORD},
        )
        assert uninv_login.status_code == 403
        assert uninv_login.json()["code"] == "pilot_user_not_invited"
        with pytest.raises(PilotExposureDeniedError):
            app.state.document_ingest_service.download_document(
                tenant_id=TENANT_A,
                document_id=seeded["document_id"],
                actor_email="uninvited@pilot.example",
            )

        # (e) Synthetic, roleless, unsupported-role, and mismatched user_id/sub JWTs -> 403
        synthetic_jwt = mint_machine_jwt(
            secret=JWT_SECRET,
            tenant_id=TENANT_A,
            subject="machine-1",
            role="owner",
            extra_claims={"email": "invited@pilot.example"},
        )
        r_synth = client.get(
            "/v1/me",
            headers={"Authorization": f"Bearer {synthetic_jwt}"},
        )
        assert r_synth.status_code == 403
        assert r_synth.json()["code"] == "pilot_user_not_invited"

        roleless_jwt = mint_machine_jwt(
            secret=JWT_SECRET,
            tenant_id=TENANT_A,
            subject=USER_INVITED_ID,
            role=None,
            extra_claims={"user_id": USER_INVITED_ID, "email": "invited@pilot.example"},
        )
        assert (
            client.get(
                "/v1/me", headers={"Authorization": f"Bearer {roleless_jwt}"}
            ).status_code
            == 403
        )

        mismatched_sub_jwt = mint_machine_jwt(
            secret=JWT_SECRET,
            tenant_id=TENANT_A,
            subject="different-subject",
            role="owner",
            extra_claims={"user_id": USER_INVITED_ID, "email": "invited@pilot.example"},
        )
        assert (
            client.get(
                "/v1/me", headers={"Authorization": f"Bearer {mismatched_sub_jwt}"}
            ).status_code
            == 403
        )

        # Support role pivot via ?tenant_id=TENANT_B -> 403 pilot_tenant_not_allowlisted
        from types import SimpleNamespace
        from egp_api.auth import AuthContext, resolve_request_tenant_id

        support_jwt = mint_machine_jwt(
            secret=JWT_SECRET,
            tenant_id=TENANT_A,
            subject=USER_INVITED_ID,
            role="support",
            extra_claims={"user_id": USER_INVITED_ID, "email": "invited@pilot.example"},
        )
        r_pivot = client.get(
            "/v1/projects",
            params={"tenant_id": TENANT_B},
            headers={"Authorization": f"Bearer {support_jwt}"},
        )
        assert r_pivot.status_code == 403
        assert r_pivot.json()["code"] == "pilot_tenant_not_allowlisted"
        r_sup_admin = client.get(
            "/v1/admin/support/tenants",
            headers={"Authorization": f"Bearer {support_jwt}"},
        )
        assert r_sup_admin.status_code == 403
        assert r_sup_admin.json()["code"] == "pilot_route_denied"

        fake_support_req = SimpleNamespace(
            app=app,
            state=SimpleNamespace(
                auth_context=AuthContext(
                    tenant_id=TENANT_A,
                    subject=USER_INVITED_ID,
                    claims={"role": "support"},
                    user_id=USER_INVITED_ID,
                    email="invited@pilot.example",
                    role="support",
                )
            ),
        )
        with pytest.raises(PilotExposureDeniedError) as exc_pivot:
            resolve_request_tenant_id(
                fake_support_req,  # type: ignore[arg-type]
                TENANT_B,
                allow_support_override=True,
            )
        assert exc_pivot.value.code == "pilot_tenant_not_allowlisted"

        # Valid Bearer JWT for real invited user works initially
        real_jwt = mint_machine_jwt(
            secret=JWT_SECRET,
            tenant_id=TENANT_A,
            subject=USER_INVITED_ID,
            role="owner",
            extra_claims={"user_id": USER_INVITED_ID, "email": "invited@pilot.example"},
        )
        assert (
            client.get(
                "/v1/me", headers={"Authorization": f"Bearer {real_jwt}"}
            ).status_code
            == 200
        )

        # Direct MFA call with mismatched email context does NOT mutate uninvited user's MFA
        from egp_api.auth import AuthContext

        mismatched_mfa_ctx = AuthContext(
            tenant_id=TENANT_A,
            subject=USER_UNINVITED_ID,
            claims={},
            user_id=USER_UNINVITED_ID,
            email="invited@pilot.example",
            role="owner",
        )
        with pytest.raises(PilotExposureDeniedError):
            app.state.auth_service.setup_mfa(mismatched_mfa_ctx)

        # Slugless login for unknown email returns 401 invalid_credentials (no cross-tenant oracle)
        r_unknown_iso = client.post(
            "/v1/auth/login",
            json={"email": "nobody@unknown.example", "password": PASSWORD},
        )
        assert r_unknown_iso.status_code == 401
        assert r_unknown_iso.json()["code"] == "invalid_credentials"

        # Transient DB error during isolated_invited Bearer lookup returns 503 (never 401)
        orig_get_user = app.state.auth_repository.get_user_by_id
        app.state.auth_repository.get_user_by_id = lambda **kw: (_ for _ in ()).throw(
            RuntimeError("db unreachable")
        )
        try:
            r_db_down = client.get(
                "/v1/me", headers={"Authorization": f"Bearer {real_jwt}"}
            )
            assert r_db_down.status_code == 503
        finally:
            app.state.auth_repository.get_user_by_id = orig_get_user

        # (f) Immediate DB deactivation revokes unexpired Bearer JWT & cookie without mutating last_seen_at
        active_cookie = client.cookies.get("egp_session")
        assert active_cookie
        with app.state.db_engine.begin() as conn:
            conn.execute(
                text("UPDATE users SET status = 'suspended' WHERE id = :uid"),
                {"uid": USER_INVITED_ID},
            )
        snap_suspended_before = _snapshot_db(app)
        r_jwt_revoked = client.get(
            "/v1/me", headers={"Authorization": f"Bearer {real_jwt}"}
        )
        assert r_jwt_revoked.status_code == 403
        assert r_jwt_revoked.json()["code"] == "account_not_active"

        r_cookie_revoked = client.get("/v1/me")
        assert r_cookie_revoked.status_code == 401
        assert _snapshot_db(app) == snap_suspended_before

        # Re-activate user and confirm removing from invited allowlist denies BOTH cookie and JWT immediately
        with app.state.db_engine.begin() as conn:
            conn.execute(
                text("UPDATE users SET status = 'active' WHERE id = :uid"),
                {"uid": USER_INVITED_ID},
            )

    app_removed = create_app(
        artifact_root=artifact_root,
        database_url=db_url,
        auth_required=True,
        jwt_secret=JWT_SECRET,
        payment_callback_secret=PAYMENT_CALLBACK_SECRET,
        web_allowed_origins=[TRUSTED_ORIGIN],
        pilot_exposure_mode="isolated_invited",
        pilot_allowed_tenant_ids=[TENANT_A],
        pilot_invited_user_emails=["someone-else@pilot.example"],
    )
    with TestClient(app_removed) as client_removed:
        r_removed_jwt = client_removed.get(
            "/v1/me", headers={"Authorization": f"Bearer {real_jwt}"}
        )
        assert r_removed_jwt.status_code == 403
        assert r_removed_jwt.json()["code"] == "pilot_user_not_invited"

        r_removed_cookie = client_removed.get(
            "/v1/me", cookies={"egp_session": active_cookie}
        )
        assert r_removed_cookie.status_code == 403
        assert r_removed_cookie.json()["code"] == "pilot_user_not_invited"


# ---------------------------------------------------------------------------
# T6 — Pilot disables billing & provider callbacks; non-pilot preserves them
# ---------------------------------------------------------------------------


def test_pilot_disables_billing_and_provider_callbacks_while_non_pilot_preserves_them(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from egp_api.pilot_exposure import PilotExposureDeniedError

    provider = _StubWebhookProvider(secret="skey_test_pilot")
    # (a) Pilot mode denies validly signed webhooks + Lambda + direct Billing/LINE calls
    pilot_db = f"sqlite+pysqlite:///{tmp_path / 'pilot-cb.sqlite3'}"
    monkeypatch.setenv("EGP_LINE_CHANNEL_SECRET", "line-secret-pilot")
    pilot_app = create_app(
        artifact_root=tmp_path / "artifacts-pilot",
        database_url=pilot_db,
        auth_required=True,
        jwt_secret=JWT_SECRET,
        payment_provider=provider,
        payment_callback_secret=PAYMENT_CALLBACK_SECRET,
        opn_secret_key="skey_test_pilot",
        stripe_webhook_secret="skey_test_pilot",
        pilot_exposure_mode="shared_operator_only",
        pilot_allowed_tenant_ids=[TENANT_A],
    )
    _seed_tenant_user_project_doc(
        pilot_app,
        tenant_id=TENANT_A,
        slug="pilot-cb",
        user_id=USER_INVITED_ID,
        email="invited@pilot.example",
        seed_project_and_doc=False,
    )
    snap_before = _snapshot_db(pilot_app)

    raw_opn = json.dumps({"id": "evt_1", "key": "charge.complete"})
    raw_line = json.dumps({"events": []})
    with TestClient(pilot_app) as client:
        for path, headers, body in (
            (
                "/v1/billing/providers/opn/webhooks",
                {"X-Opn-Signature": _opn_signature("skey_test_pilot", raw_opn)},
                raw_opn,
            ),
            (
                "/v1/billing/providers/stripe/webhooks",
                {"Stripe-Signature": _stripe_signature("skey_test_pilot", raw_opn)},
                raw_opn,
            ),
            (
                "/v1/integrations/line/webhook",
                {"X-Line-Signature": _line_signature("line-secret-pilot", raw_line)},
                raw_line,
            ),
            (
                "/v1/billing/payment-requests/req-1/callbacks",
                {"X-EGP-Payment-Signature": "sig"},
                raw_opn,
            ),
        ):
            r = client.post(
                path,
                headers={**headers, "Content-Type": "application/json"},
                content=body.encode("utf-8"),
            )
            assert r.status_code == 403, f"{path} -> {r.status_code} {r.text}"
            assert r.json()["code"] == "pilot_callback_disabled"

    # Direct service fences (including list_plans & has_overdue_records)
    with pytest.raises(PilotExposureDeniedError):
        pilot_app.state.billing_service.list_plans()
    with pytest.raises(PilotExposureDeniedError):
        pilot_app.state.billing_service.has_overdue_records(tenant_id=TENANT_A)
    with pytest.raises(PilotExposureDeniedError):
        pilot_app.state.billing_service.transition_record(
            tenant_id=TENANT_A,
            billing_record_id="rec-1",
            status=BillingRecordStatus.PAID,
        )
    with pytest.raises(PilotExposureDeniedError):
        pilot_app.state.line_slip_service.notify_subscription_activated(TENANT_A)
    assert _snapshot_db(pilot_app) == snap_before

    # OPN Lambda: env mode denies pre-body with 403 pilot_callback_disabled
    monkeypatch.setenv("EGP_PILOT_EXPOSURE_MODE", "shared_operator_only")
    lambda_res = opn_webhook.lambda_handler({"body": "{bad", "headers": {}}, None)
    assert lambda_res["statusCode"] == 403
    assert json.loads(lambda_res["body"])["code"] == "pilot_callback_disabled"

    # OPN Lambda: malformed env mode -> 503
    monkeypatch.setenv("EGP_PILOT_EXPOSURE_MODE", "bogus_mode")
    bad_lambda_res = opn_webhook.lambda_handler({"body": raw_opn, "headers": {}}, None)
    assert bad_lambda_res["statusCode"] == 503

    # OPN Lambda: warm cache transition off -> pilot (Secrets Manager) denies pre-body
    # even on malformed JSON without clearing _CACHED_BILLING_SERVICE
    monkeypatch.delenv("EGP_PILOT_EXPOSURE_MODE", raising=False)
    monkeypatch.setattr(opn_webhook, "_CACHED_BILLING_SERVICE", None)
    monkeypatch.setattr(opn_webhook, "_CACHED_RUNTIME_CONFIG", None)

    active_secret_mode = {"mode": "off"}

    class _DynamicSecrets:
        def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
            return {
                "SecretString": json.dumps(
                    {
                        "database_url": pilot_db,
                        "payment_provider": "opn",
                        "opn_secret_key": "skey_test_pilot",
                        "pilot_exposure_mode": active_secret_mode["mode"],
                    }
                )
            }

    monkeypatch.setattr(
        opn_webhook,
        "load_runtime_config",
        lambda: runtime_config.load_runtime_config(
            env={"EGP_LAMBDA_CONFIG_SECRET_ARN": "arn:aws:secretsmanager:test"},
            secrets_client=_DynamicSecrets(),
        ),
    )
    # Warm Lambda in mode="off" (malformed JSON returns 400 after initializing cached service)
    warm_off_res = opn_webhook.lambda_handler({"body": "{bad", "headers": {}}, None)
    assert warm_off_res["statusCode"] == 400
    assert opn_webhook._CACHED_BILLING_SERVICE is not None

    # Flip Secrets Manager bundle to shared_operator_only WITHOUT clearing cache -> 403 pre-body!
    active_secret_mode["mode"] = "shared_operator_only"
    sm_malformed_res = opn_webhook.lambda_handler({"body": "{bad", "headers": {}}, None)
    assert sm_malformed_res["statusCode"] == 403
    assert json.loads(sm_malformed_res["body"])["code"] == "pilot_callback_disabled"

    # Flip Secrets Manager bundle to malformed mode WITHOUT clearing cache -> 503!
    active_secret_mode["mode"] = "invalid_bundle_mode"
    sm_invalid_res = opn_webhook.lambda_handler({"body": raw_opn, "headers": {}}, None)
    assert sm_invalid_res["statusCode"] == 503
    monkeypatch.setattr(opn_webhook, "_CACHED_BILLING_SERVICE", None)
    monkeypatch.setattr(opn_webhook, "_CACHED_RUNTIME_CONFIG", None)

    # (b) mode="off" preserves validly signed OPN webhook settlement
    off_db = f"sqlite+pysqlite:///{tmp_path / 'off-cb.sqlite3'}"
    off_app = create_app(
        artifact_root=tmp_path / "artifacts-off",
        database_url=off_db,
        auth_required=False,
        payment_provider=provider,
        payment_callback_secret=PAYMENT_CALLBACK_SECRET,
        opn_secret_key="skey_test_pilot",
        pilot_exposure_mode="off",
    )
    with TestClient(off_app) as client:
        rec = client.post(
            "/v1/billing/records",
            json={
                "tenant_id": TENANT_A,
                "record_number": "INV-OFF-1",
                "plan_code": "monthly_membership",
                "status": "awaiting_payment",
                "billing_period_start": _utc_today().isoformat(),
            },
        )
        assert rec.status_code == 201
        rec_id = rec.json()["record"]["id"]
        pr = client.post(
            f"/v1/billing/records/{rec_id}/payment-requests",
            json={
                "tenant_id": TENANT_A,
                "provider": "opn",
                "payment_method": "promptpay_qr",
            },
        )
        assert pr.status_code == 201
        wh = client.post(
            "/v1/billing/providers/opn/webhooks",
            headers={
                "X-Opn-Signature": _opn_signature("skey_test_pilot", raw_opn),
                "Content-Type": "application/json",
            },
            content=raw_opn.encode("utf-8"),
        )
        assert wh.status_code == 200
        assert wh.json()["record"]["status"] == "paid"


# ---------------------------------------------------------------------------
# T7 — GET /v1/auth/config & internal worker auth preserved
# ---------------------------------------------------------------------------


def test_auth_public_config_and_internal_worker_auth_preserved(tmp_path: Path) -> None:
    matrix = [
        (
            {"public_signup_enabled": False, "pilot_exposure_mode": "off"},
            {"public_signup_enabled": False, "customer_login_enabled": True},
        ),
        (
            {"public_signup_enabled": True, "pilot_exposure_mode": "off"},
            {"public_signup_enabled": True, "customer_login_enabled": True},
        ),
        (
            {
                "public_signup_enabled": False,
                "pilot_exposure_mode": "shared_operator_only",
                "pilot_allowed_tenant_ids": [TENANT_A],
            },
            {"public_signup_enabled": False, "customer_login_enabled": False},
        ),
        (
            {
                "public_signup_enabled": False,
                "pilot_exposure_mode": "isolated_invited",
                "pilot_allowed_tenant_ids": [TENANT_A],
                "pilot_invited_user_emails": ["invited@pilot.example"],
            },
            {"public_signup_enabled": False, "customer_login_enabled": True},
        ),
    ]
    for idx, (kwargs, expected) in enumerate(matrix):
        app = create_app(
            artifact_root=tmp_path / f"artifacts-{idx}",
            database_url=f"sqlite+pysqlite:///{tmp_path / f'cfg-{idx}.sqlite3'}",
            auth_required=True,
            jwt_secret=JWT_SECRET,
            payment_callback_secret=PAYMENT_CALLBACK_SECRET,
            internal_worker_token=WORKER_TOKEN,
            **kwargs,
        )
        with TestClient(app) as client:
            res = client.get("/v1/auth/config")
            assert res.status_code == 200
            assert res.json() == expected
            assert set(res.json().keys()) == {
                "public_signup_enabled",
                "customer_login_enabled",
            }
            assert client.head("/v1/auth/config").status_code == 200
            assert client.post("/v1/auth/config").status_code in {401, 403, 405}
            assert client.get("/health").status_code == 200
            assert client.get("/live").status_code == 200

            # Internal worker token auth preserved
            heartbeat_payload = {
                "agent_id": "a1",
                "runtime_mode": "external",
                "watcher_status": "running",
                "database_status": "connected",
                "profile_status": "ready",
                "circuit_state": "closed",
            }
            unauth_hb = client.post(
                "/internal/worker/crawler-runtime/heartbeat",
                json=heartbeat_payload,
            )
            assert unauth_hb.status_code == 401
            auth_hb = client.post(
                "/internal/worker/crawler-runtime/heartbeat",
                headers={"X-EGP-Worker-Token": WORKER_TOKEN},
                json=heartbeat_payload,
            )
            assert auth_hb.status_code == 202

            # /internal/worker/projects/discover auth check preserved
            unauth_disc = client.post(
                "/internal/worker/projects/discover",
                json={},
            )
            assert unauth_disc.status_code == 401

            # V1 crawler-agent claim stays 404 (protocol=off)
            claim = client.post(
                "/internal/worker/agent/v1/claim",
                headers={"X-EGP-Worker-Token": WORKER_TOKEN},
                json={"agent_id": "a1"},
            )
            assert claim.status_code == 404


# ---------------------------------------------------------------------------
# T8 — Real PG15 transaction rollback & session immutability
# ---------------------------------------------------------------------------


def test_pilot_exposure_postgres_transaction_rollback_and_session_immutability(
    tmp_path: Path,
) -> None:
    _require_postgres_or_skip()

    repo_root = Path(__file__).resolve().parents[2]
    migrations_dir = repo_root / "packages/db/src/migrations"
    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_pilot_exposure_test")
        database_url = cluster.database_url("egp_pilot_exposure_test")
        apply_migrations(database_url=database_url, migrations_dir=migrations_dir)

        app = create_app(
            artifact_root=tmp_path / "artifacts-pg",
            database_url=database_url,
            auth_required=True,
            jwt_secret=JWT_SECRET,
            payment_callback_secret=PAYMENT_CALLBACK_SECRET,
            web_allowed_origins=[TRUSTED_ORIGIN],
            background_runtime_mode="external",
            pilot_exposure_mode="isolated_invited",
            pilot_allowed_tenant_ids=[TENANT_A],
            pilot_invited_user_emails=["invited@pilot.example"],
        )
        _seed_tenant_user_project_doc(
            app,
            tenant_id=TENANT_A,
            slug="pg-pilot",
            user_id=USER_INVITED_ID,
            email="invited@pilot.example",
            seed_project_and_doc=False,
        )
        _insert_user(
            app,
            user_id=USER_UNINVITED_ID,
            tenant_id=TENANT_A,
            email="uninvited@pilot.example",
            role=UserRole.OWNER,
            email_verified_at=datetime.now(UTC),
        )
        uninv_session = app.state.auth_repository.create_session(
            tenant_id=TENANT_A,
            user_id=USER_UNINVITED_ID,
            expires_in_seconds=3600,
        )
        uninv_invite = app.state.auth_repository.create_account_action_token(
            tenant_id=TENANT_A,
            user_id=USER_UNINVITED_ID,
            purpose="invite",
            delivery_email="uninvited@pilot.example",
            expires_in_seconds=3600,
        )
        null_delivery_reset = app.state.auth_repository.create_account_action_token(
            tenant_id=TENANT_A,
            user_id=USER_INVITED_ID,
            purpose="password_reset",
            delivery_email=None,
            expires_in_seconds=3600,
        )
        mismatch_verify = app.state.auth_repository.create_account_action_token(
            tenant_id=TENANT_A,
            user_id=USER_INVITED_ID,
            purpose="email_verification",
            delivery_email="other@pilot.example",
            expires_in_seconds=3600,
        )

        snap_before = _snapshot_db(app)
        with TestClient(app, headers={"Origin": TRUSTED_ORIGIN}) as client:
            assert (
                client.post(
                    "/v1/auth/register",
                    json={
                        "company_name": "PG Evil",
                        "email": "evil@pg.example",
                        "password": PASSWORD,
                    },
                ).status_code
                == 403
            )
            assert (
                client.get("/v1/me", cookies={"egp_session": uninv_session}).status_code
                == 403
            )
            assert (
                client.post(
                    "/v1/auth/logout", cookies={"egp_session": uninv_session}
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/v1/auth/invite/accept",
                    json={"token": uninv_invite, "password": PASSWORD},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/v1/auth/password/reset",
                    json={"token": null_delivery_reset, "password": PASSWORD},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/v1/auth/email/verify",
                    json={"token": mismatch_verify},
                ).status_code
                == 403
            )

        assert _snapshot_db(app) == snap_before
