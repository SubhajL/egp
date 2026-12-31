"""PR-1G-2 acceptance suite: distinct operator authority and serialized pilot admission."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import threading
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg import connect
import pytest

from egp_api.main import create_app
from egp_db.dev_postgres import TempPostgresCluster, require_postgres_target
from egp_db.migration_runner import apply_migrations
from egp_db.repositories.discovery_job_repo import (
    StaleDiscoveryJobClaimError,
    create_discovery_job_repository,
)
from egp_db.repositories.recrawl_request_repo import (
    RecrawlJobInput,
    create_recrawl_request_repository,
)
from egp_db.repositories.run_repo import create_run_repository
from tests.support.jwt_factory import (
    TEST_JWT_AUDIENCE,
    TEST_JWT_ISSUER,
    mint_machine_jwt,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = REPO_ROOT / "packages/db/src/migrations"

JWT_SECRET = "pr1g2-test-jwt-secret-must-be-32bytes!!"
PAYMENT_CALLBACK_SECRET = "pr1g2-payment-callback-secret"
INTERNAL_WORKER_TOKEN = "pr1g2-internal-worker-token"
TRUSTED_ORIGIN = "https://pilot.egp.example"
HOSTILE_ORIGIN = "https://evil.example"


@pytest.fixture(scope="module")
def pg15_cluster() -> Iterator[TempPostgresCluster]:
    if require_postgres_target() is None:
        pytest.skip("PostgreSQL 15 binaries not available for optional local run")
    with TempPostgresCluster() as cluster:
        yield cluster


@pytest.fixture
def migrated_pg_url(pg15_cluster: TempPostgresCluster) -> Iterator[str]:
    db_name = f"pilot_adm_{uuid4().hex[:12]}"
    pg15_cluster.create_database(db_name)
    url = pg15_cluster.database_url(db_name)
    apply_migrations(database_url=url, migrations_dir=MIGRATIONS_DIR)
    try:
        yield url
    finally:
        pg15_cluster.drop_database(db_name)


def _seed_tenant_and_profile(
    database_url: str,
    *,
    slug: str,
    keywords: tuple[str, ...] = ("solar", "camera"),
    execution_backend: str = "legacy",
    enabled_by_user: bool = True,
    is_active: bool = True,
) -> dict[str, str]:
    tenant_id = str(uuid4())
    user_id = str(uuid4())
    profile_id = str(uuid4())
    with connect(database_url) as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO tenants (id, name, slug, plan_code, is_active) "
            "VALUES (%s, %s, %s, 'monthly_membership', TRUE)",
            (tenant_id, f"Tenant {slug}", f"{slug}-{tenant_id[:8]}"),
        )
        cur.execute(
            "INSERT INTO users (id, tenant_id, email, full_name, role, status) "
            "VALUES (%s, %s, %s, 'Owner User', 'owner', 'active')",
            (user_id, tenant_id, f"owner-{slug}@pilot.example"),
        )
        cur.execute(
            "INSERT INTO crawl_profiles "
            "(id, tenant_id, name, profile_type, enabled_by_user, is_active, execution_backend) "
            "VALUES (%s, %s, %s, 'tor', %s, %s, %s)",
            (
                profile_id,
                tenant_id,
                f"Profile {slug}",
                enabled_by_user,
                is_active,
                execution_backend,
            ),
        )
        for pos, kw in enumerate(keywords):
            cur.execute(
                "INSERT INTO crawl_profile_keywords (profile_id, keyword, position) "
                "VALUES (%s, %s, %s)",
                (profile_id, kw, pos),
            )
        conn.commit()
    return {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "profile_id": profile_id,
        "email": f"owner-{slug}@pilot.example",
    }


def _make_pilot_app(
    tmp_path: Path,
    *,
    database_url: str,
    allowed_tenant_id: str,
    mode: str = "shared_operator_only",
    invited_emails: tuple[str, ...] = (),
):
    return create_app(
        artifact_root=tmp_path / f"artifacts-{uuid4().hex[:8]}",
        database_url=database_url,
        auth_required=True,
        jwt_secret=JWT_SECRET,
        jwt_issuer=TEST_JWT_ISSUER,
        jwt_audience=TEST_JWT_AUDIENCE,
        payment_callback_secret=PAYMENT_CALLBACK_SECRET,
        internal_worker_token=INTERNAL_WORKER_TOKEN,
        web_allowed_origins=[TRUSTED_ORIGIN],
        background_runtime_mode="external",
        public_signup_enabled=False,
        pilot_exposure_mode=mode,
        pilot_allowed_tenant_ids=[allowed_tenant_id],
        pilot_invited_user_emails=list(invited_emails),
    )


def _count_rows(database_url: str, table: str, where_sql: str = "") -> int:
    clause = f" WHERE {where_sql}" if where_sql else ""
    with connect(database_url) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT COUNT(*) FROM {table}{clause}")
        return int(cur.fetchone()[0])


# ---------------------------------------------------------------------------
# T1 — Anchor PR-1G-2 oracle: all pilot producers reject customer or second
#      in-flight admission under true PG15 concurrency
# ---------------------------------------------------------------------------


def test_all_pilot_producers_reject_customer_or_second_inflight_admission(
    migrated_pg_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from egp_api.executors.document_backfill_enqueue import (
        enqueue_document_backfill_jobs,
    )
    from egp_api.executors.scheduled_discovery_enqueue import (
        enqueue_scheduled_discovery_jobs,
    )
    from egp_db.pilot_admission import (
        DiscoveryAdmissionActor,
        DiscoveryAdmissionPolicy,
        PilotAdmissionDeniedError,
    )
    from egp_db.repositories.operator_authority_repo import (
        create_operator_authority_repository,
    )

    seeded_a = _seed_tenant_and_profile(
        migrated_pg_url, slug="pilot-a", keywords=("solar", "cctv")
    )
    tenant_a = seeded_a["tenant_id"]
    profile_a = seeded_a["profile_id"]

    monkeypatch.setenv("EGP_PILOT_EXPOSURE_MODE", "shared_operator_only")
    monkeypatch.setenv("EGP_PILOT_ALLOWED_TENANT_IDS", tenant_a)

    op_repo = create_operator_authority_repository(database_url=migrated_pg_url)
    op1 = op_repo.provision_operator(
        tenant_id=tenant_a,
        operator_name="pilot-op-1",
        scopes=("pilot_admission", "pilot_custody_read"),
        ttl_seconds=3600,
        issued_by="sec-admin",
        issued_reason="PR-1G-2 race test op1",
    )
    op2 = op_repo.provision_operator(
        tenant_id=tenant_a,
        operator_name="pilot-op-2",
        scopes=("pilot_admission", "pilot_custody_read"),
        ttl_seconds=3600,
        issued_by="sec-admin",
        issued_reason="PR-1G-2 race test op2",
    )

    policy = DiscoveryAdmissionPolicy(
        pilot_exposure_mode="shared_operator_only",
        allowed_tenant_ids=frozenset({tenant_a}),
        max_inflight_jobs=1,
        forbid_agent_backend=True,
    )

    # (a) Race two genuinely eligible operator admissions + disabled producers simultaneously
    barrier = threading.Barrier(5)
    job_repo_1 = create_discovery_job_repository(database_url=migrated_pg_url)
    job_repo_2 = create_discovery_job_repository(database_url=migrated_pg_url)
    recrawl_repo = create_recrawl_request_repository(database_url=migrated_pg_url)

    def _run_op1():
        barrier.wait(timeout=10)
        try:
            job = job_repo_1.create_discovery_job(
                tenant_id=tenant_a,
                profile_id=profile_a,
                profile_type="tor",
                keyword="solar",
                trigger_type="manual",
                live=True,
                admission_policy=policy,
                admission_actor=DiscoveryAdmissionActor(
                    producer="operator_admission",
                    operator_token=op1.raw_token,
                ),
            )
            return ("admitted", job.id)
        except PilotAdmissionDeniedError as exc:
            return ("denied", exc.code)

    def _run_op2():
        barrier.wait(timeout=10)
        try:
            result = job_repo_2.create_pending_discovery_job_if_absent(
                tenant_id=tenant_a,
                profile_id=profile_a,
                profile_type="tor",
                keyword="cctv",
                trigger_type="manual",
                live=True,
                admission_policy=policy,
                admission_actor=DiscoveryAdmissionActor(
                    producer="operator_admission",
                    operator_token=op2.raw_token,
                ),
            )
            return ("admitted", result.job.id)
        except PilotAdmissionDeniedError as exc:
            return ("denied", exc.code)

    def _run_customer_recrawl():
        barrier.wait(timeout=10)
        try:
            recrawl_repo.create_request(
                tenant_id=tenant_a,
                jobs=[
                    RecrawlJobInput(
                        profile_id=profile_a, profile_type="tor", keyword="solar"
                    )
                ],
                source="manual",
                admission_policy=policy,
            )
            return ("unexpected_success", None)
        except PilotAdmissionDeniedError as exc:
            return ("denied", exc.code)

    def _run_scheduler():
        barrier.wait(timeout=10)
        try:
            enqueue_scheduled_discovery_jobs(database_url=migrated_pg_url)
            return ("unexpected_success", None)
        except PilotAdmissionDeniedError as exc:
            return ("denied", exc.code)

    def _run_backfill():
        barrier.wait(timeout=10)
        try:
            enqueue_document_backfill_jobs(database_url=migrated_pg_url)
            return ("unexpected_success", None)
        except PilotAdmissionDeniedError as exc:
            return ("denied", exc.code)

    with ThreadPoolExecutor(max_workers=5) as pool:
        f_op1 = pool.submit(_run_op1)
        f_op2 = pool.submit(_run_op2)
        f_rec = pool.submit(_run_customer_recrawl)
        f_sch = pool.submit(_run_scheduler)
        f_bf = pool.submit(_run_backfill)
        r_op1, r_op2, r_rec, r_sch, r_bf = (
            f_op1.result(),
            f_op2.result(),
            f_rec.result(),
            f_sch.result(),
            f_bf.result(),
        )

    op_outcomes = sorted([r_op1[0], r_op2[0]])
    assert op_outcomes == ["admitted", "denied"], (r_op1, r_op2)
    loser_code = r_op1[1] if r_op1[0] == "denied" else r_op2[1]
    assert loser_code == "pilot_inflight_cap_reached"
    assert r_rec == ("denied", "pilot_producer_disabled")
    assert r_sch == ("denied", "pilot_producer_disabled")
    assert r_bf == ("denied", "pilot_producer_disabled")
    assert _count_rows(migrated_pg_url, "discovery_jobs") == 1
    assert _count_rows(migrated_pg_url, "recrawl_requests") == 0
    assert (
        _count_rows(
            migrated_pg_url,
            "operator_authority_audit_events",
            "action = 'admission_allowed' AND outcome = 'allowed'",
        )
        == 1
    )

    # (b) HTTP API: customer JWT (owner), worker token, duplicate header, mixed credentials,
    #     and malformed raw JSON all fail closed pre-body; valid operator hits 409 cap!
    app = _make_pilot_app(
        tmp_path, database_url=migrated_pg_url, allowed_tenant_id=tenant_a
    )
    owner_jwt = mint_machine_jwt(
        secret=JWT_SECRET,
        tenant_id=tenant_a,
        subject=seeded_a["user_id"],
        role="owner",
        extra_claims={"user_id": seeded_a["user_id"], "email": seeded_a["email"]},
    )
    with TestClient(app, raise_server_exceptions=True) as client:
        # Customer owner JWT cannot access operator admission route
        r_owner = client.post(
            "/v1/operator/pilot/admissions",
            headers={"Authorization": f"Bearer {owner_jwt}"},
            json={"tenant_id": tenant_a, "profile_id": profile_a, "keyword": "solar"},
        )
        assert r_owner.status_code in {401, 403}

        # Internal worker token cannot access operator admission route
        r_worker = client.post(
            "/v1/operator/pilot/admissions",
            headers={"X-EGP-Worker-Token": INTERNAL_WORKER_TOKEN},
            json={"tenant_id": tenant_a, "profile_id": profile_a, "keyword": "solar"},
        )
        assert r_worker.status_code in {401, 403}

        # Mixed operator + Bearer JWT rejected
        r_mixed = client.post(
            "/v1/operator/pilot/admissions",
            headers={
                "X-EGP-Operator-Token": op1.raw_token,
                "Authorization": f"Bearer {owner_jwt}",
            },
            json={"tenant_id": tenant_a, "profile_id": profile_a, "keyword": "solar"},
        )
        assert r_mixed.status_code == 403
        assert r_mixed.json()["code"] == "operator_credential_conflict"

        # Invalid token with malformed raw JSON -> 401 pre-body (never 422)
        r_bad_json = client.post(
            "/v1/operator/pilot/admissions",
            headers={
                "X-EGP-Operator-Token": "egpop_bogus_token_value",
                "Content-Type": "application/json",
            },
            content=b"{malformed",
        )
        assert r_bad_json.status_code == 401
        assert r_bad_json.json()["code"] == "operator_token_invalid"

        # Hostile Origin with session cookie on unsafe operator route -> PR-1D Origin precedence
        r_origin = client.post(
            "/v1/operator/pilot/admissions",
            headers={
                "Origin": HOSTILE_ORIGIN,
                "X-EGP-Operator-Token": op1.raw_token,
            },
            cookies={"egp_session": "fake-cookie"},
            json={"tenant_id": tenant_a, "profile_id": profile_a, "keyword": "solar"},
        )
        assert r_origin.status_code == 403
        assert r_origin.json()["code"] == "untrusted_request_origin"

        # Valid operator hits 409 cap while 1 job is in-flight and writes durable admission_denied audit
        r_cap = client.post(
            "/v1/operator/pilot/admissions",
            headers={"X-EGP-Operator-Token": op1.raw_token},
            json={"tenant_id": tenant_a, "profile_id": profile_a, "keyword": "cctv"},
        )
        assert r_cap.status_code == 409
        assert r_cap.json()["code"] == "pilot_inflight_cap_reached"
        assert _count_rows(migrated_pg_url, "discovery_jobs") == 1
        assert (
            _count_rows(
                migrated_pg_url,
                "operator_authority_audit_events",
                "action = 'admission_denied' AND reason_code = 'pilot_inflight_cap_reached'",
            )
            >= 1
        )


# ---------------------------------------------------------------------------
# T2 — Operator principal CLI lifecycle: provision, scope, expiry, revoke,
#      cross-tenant denial, custody inspection redaction
# ---------------------------------------------------------------------------


def test_operator_principal_expiry_revocation_scope_and_tenant_isolation(
    migrated_pg_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import manage_operator_authority as op_cli  # noqa: E402

    seeded_a = _seed_tenant_and_profile(migrated_pg_url, slug="op-a")
    seeded_b = _seed_tenant_and_profile(migrated_pg_url, slug="op-b")
    tenant_a, profile_a = seeded_a["tenant_id"], seeded_a["profile_id"]
    tenant_b = seeded_b["tenant_id"]

    # Provision custody-only token via CLI
    rc = op_cli.main(
        [
            "provision",
            "--database-url",
            migrated_pg_url,
            "--tenant-id",
            tenant_a,
            "--name",
            "custody-reader",
            "--scopes",
            "pilot_custody_read",
            "--ttl-hours",
            "1",
            "--issued-by",
            "ops-lead",
            "--reason",
            "audit read",
        ]
    )
    assert rc == 0
    custody_out = json.loads(capsys.readouterr().out)
    custody_token = custody_out["operator_token"]
    assert custody_token.startswith("egpop_")

    # Provision admission token via CLI
    rc = op_cli.main(
        [
            "provision",
            "--database-url",
            migrated_pg_url,
            "--tenant-id",
            tenant_a,
            "--name",
            "admitter",
            "--scopes",
            "pilot_admission,pilot_custody_read",
            "--ttl-hours",
            "1",
            "--issued-by",
            "ops-lead",
            "--reason",
            "pilot admission",
        ]
    )
    assert rc == 0
    admit_out = json.loads(capsys.readouterr().out)
    admit_token = admit_out["operator_token"]
    admit_id = admit_out["operator_id"]

    # Provision tenant B token via CLI
    rc = op_cli.main(
        [
            "provision",
            "--database-url",
            migrated_pg_url,
            "--tenant-id",
            tenant_b,
            "--name",
            "tenant-b-op",
            "--scopes",
            "pilot_admission",
            "--ttl-hours",
            "1",
            "--issued-by",
            "ops-lead",
            "--reason",
            "other tenant",
        ]
    )
    assert rc == 0
    tenant_b_token = json.loads(capsys.readouterr().out)["operator_token"]

    monkeypatch.setenv("EGP_PILOT_EXPOSURE_MODE", "shared_operator_only")
    monkeypatch.setenv("EGP_PILOT_ALLOWED_TENANT_IDS", tenant_a)
    app = _make_pilot_app(
        tmp_path, database_url=migrated_pg_url, allowed_tenant_id=tenant_a
    )

    with TestClient(app, raise_server_exceptions=True) as client:
        # Scope denied pre-body (even on malformed JSON)
        r_scope = client.post(
            "/v1/operator/pilot/admissions",
            headers={
                "X-EGP-Operator-Token": custody_token,
                "Content-Type": "application/json",
            },
            content=b"{bad",
        )
        assert r_scope.status_code == 403
        assert r_scope.json()["code"] == "operator_scope_denied"

        # Tenant B operator rejected on tenant A pilot app
        r_cross = client.post(
            "/v1/operator/pilot/admissions",
            headers={"X-EGP-Operator-Token": tenant_b_token},
            json={"tenant_id": tenant_a, "profile_id": profile_a, "keyword": "solar"},
        )
        assert r_cross.status_code == 403
        assert r_cross.json()["code"] in {
            "pilot_tenant_not_allowlisted",
            "operator_tenant_mismatch",
        }

        # Custody read works and redacts secrets/hashes/claim tokens
        r_custody = client.get(
            "/v1/operator/pilot/custody",
            headers={"X-EGP-Operator-Token": custody_token},
        )
        assert r_custody.status_code == 200
        body = r_custody.json()
        assert body["tenant_id"] == tenant_a
        assert body["pilot_exposure_mode"] == "shared_operator_only"
        assert body["inflight_job_count"] == 0
        raw_dump = json.dumps(body)
        assert custody_token not in raw_dump
        assert admit_token not in raw_dump
        assert "token_hash" not in raw_dump

        # Revoke admit_id via CLI -> immediate 403 operator_token_revoked
        rc = op_cli.main(
            [
                "revoke",
                "--database-url",
                migrated_pg_url,
                "--tenant-id",
                tenant_a,
                "--operator-id",
                admit_id,
                "--revoked-by",
                "sec-lead",
                "--reason",
                "rotation",
            ]
        )
        assert rc == 0
        capsys.readouterr()

        r_revoked = client.post(
            "/v1/operator/pilot/admissions",
            headers={"X-EGP-Operator-Token": admit_token},
            json={"tenant_id": tenant_a, "profile_id": profile_a, "keyword": "solar"},
        )
        assert r_revoked.status_code == 403
        assert r_revoked.json()["code"] == "operator_token_revoked"

        # Expire custody_token in DB -> immediate 403 operator_token_expired
        with connect(migrated_pg_url) as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE operator_principals "
                "SET created_at = NOW() - INTERVAL '2 hours', "
                "expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE id = %s",
                (custody_out["operator_id"],),
            )
            conn.commit()
        r_expired = client.get(
            "/v1/operator/pilot/custody",
            headers={"X-EGP-Operator-Token": custody_token},
        )
        assert r_expired.status_code == 403
        assert r_expired.json()["code"] == "operator_token_expired"

    # Raw tokens never stored anywhere in operator_principals or audit table
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT token_hash, token_prefix FROM operator_principals")
        for token_hash, token_prefix in cur.fetchall():
            assert admit_token not in str(token_hash)
            assert admit_token != str(token_prefix)
            assert custody_token not in str(token_hash)


# ---------------------------------------------------------------------------
# T3 — Claim renewal, terminalization, next admission, historical backlog &
#      tenant isolation, terminal resurrection refusal
# ---------------------------------------------------------------------------


def test_existing_admitted_job_claim_renewal_terminalization_and_next_admission(
    migrated_pg_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from egp_db.repositories.operator_authority_repo import (
        create_operator_authority_repository,
    )

    seeded_a = _seed_tenant_and_profile(
        migrated_pg_url, slug="life-a", keywords=("solar", "wind")
    )
    seeded_b = _seed_tenant_and_profile(
        migrated_pg_url, slug="life-b", keywords=("water",)
    )
    tenant_a, profile_a = seeded_a["tenant_id"], seeded_a["profile_id"]
    tenant_b, profile_b = seeded_b["tenant_id"], seeded_b["profile_id"]

    # Seed a historical un-admitted job for tenant B AND an already-finished historical job for tenant A
    non_pilot_repo = create_discovery_job_repository(database_url=migrated_pg_url)
    backlog_b = non_pilot_repo.create_discovery_job(
        tenant_id=tenant_b,
        profile_id=profile_b,
        profile_type="tor",
        keyword="water",
        trigger_type="manual",
    )
    assert backlog_b.admitted_by_operator_id is None

    monkeypatch.setenv("EGP_PILOT_EXPOSURE_MODE", "shared_operator_only")
    monkeypatch.setenv("EGP_PILOT_ALLOWED_TENANT_IDS", tenant_a)

    op_repo = create_operator_authority_repository(database_url=migrated_pg_url)
    op = op_repo.provision_operator(
        tenant_id=tenant_a,
        operator_name="pilot-op",
        scopes=("pilot_admission", "pilot_custody_read"),
        ttl_seconds=3600,
        issued_by="ops",
        issued_reason="lifecycle test",
    )
    pilot_job_repo = create_discovery_job_repository(database_url=migrated_pg_url)

    # Tenant B's un-admitted pending job is NOT claimable in pilot mode
    assert pilot_job_repo.has_claimable_discovery_jobs() is False
    assert pilot_job_repo.claim_pending_discovery_jobs(limit=5) == []

    # Tenant B's pending job does NOT block tenant A's pilot admission!
    app = _make_pilot_app(
        tmp_path, database_url=migrated_pg_url, allowed_tenant_id=tenant_a
    )
    with TestClient(app, raise_server_exceptions=True) as client:
        r1 = client.post(
            "/v1/operator/pilot/admissions",
            headers={"X-EGP-Operator-Token": op.raw_token},
            json={"tenant_id": tenant_a, "profile_id": profile_a, "keyword": "solar"},
        )
        assert r1.status_code == 201, r1.text
        job1_id = r1.json()["job"]["id"]
        assert r1.json()["job"]["admitted_by_operator_id"] == op.principal.id

        # Second admission blocked while job 1 is pending
        r_dup = client.post(
            "/v1/operator/pilot/admissions",
            headers={"X-EGP-Operator-Token": op.raw_token},
            json={"tenant_id": tenant_a, "profile_id": profile_a, "keyword": "wind"},
        )
        assert r_dup.status_code == 409
        assert r_dup.json()["code"] == "pilot_inflight_cap_reached"

        # Claim job 1 (only tenant A's admitted job is claimed — never tenant B's backlog)
        claimed = pilot_job_repo.claim_pending_discovery_jobs(
            limit=5, lease_seconds=60.0
        )
        assert [j.id for j in claimed] == [job1_id]
        claim_token = claimed[0].claim_token
        assert claim_token is not None

        # Lease renewal succeeds
        renewed = pilot_job_repo.renew_discovery_job_lease(
            tenant_id=tenant_a,
            job_id=job1_id,
            claim_token=claim_token,
            lease_seconds=90.0,
        )
        assert renewed.claim_token == claim_token

        # Custody snapshot shows 1 in-flight job without leaking claim_token
        custody = client.get(
            "/v1/operator/pilot/custody",
            headers={"X-EGP-Operator-Token": op.raw_token},
        )
        assert custody.status_code == 200
        assert custody.json()["inflight_job_count"] == 1
        assert claim_token not in custody.text

        # Unfenced attempt transition without claim_token fails closed in pilot mode
        with pytest.raises(StaleDiscoveryJobClaimError):
            pilot_job_repo.record_discovery_job_attempt(
                tenant_id=tenant_a,
                job_id=job1_id,
                claim_token=None,
                job_status="dispatched",
            )

        # Valid claim-bound terminalization succeeds
        finished = pilot_job_repo.record_discovery_job_attempt(
            tenant_id=tenant_a,
            job_id=job1_id,
            claim_token=claim_token,
            job_status="dispatched",
            dispatched=True,
        )
        assert finished.job_status == "dispatched"

        # Terminal-to-pending resurrection rejected!
        with pytest.raises(StaleDiscoveryJobClaimError):
            pilot_job_repo.record_discovery_job_attempt(
                tenant_id=tenant_a,
                job_id=job1_id,
                claim_token=None,
                job_status="pending",
            )

        # Next valid operator admission now succeeds!
        r2 = client.post(
            "/v1/operator/pilot/admissions",
            headers={"X-EGP-Operator-Token": op.raw_token},
            json={"tenant_id": tenant_a, "profile_id": profile_a, "keyword": "wind"},
        )
        assert r2.status_code == 201
        assert r2.json()["job"]["keyword"] == "wind"


# ---------------------------------------------------------------------------
# T4 — Transaction isolation guard: REPEATABLE READ rejected on PostgreSQL
# ---------------------------------------------------------------------------


def test_pilot_admission_rejects_repeatable_read_isolation(
    migrated_pg_url: str,
) -> None:
    from sqlalchemy import create_engine

    from egp_db.db_utils import normalize_database_url
    from egp_db.pilot_admission import (
        DiscoveryAdmissionActor,
        DiscoveryAdmissionPolicy,
    )
    from egp_db.repositories.discovery_job_repo import admit_discovery_job_on_connection
    from egp_db.repositories.operator_authority_repo import (
        create_operator_authority_repository,
    )

    seeded = _seed_tenant_and_profile(migrated_pg_url, slug="iso-a")
    tenant_a, profile_a = seeded["tenant_id"], seeded["profile_id"]
    op_repo = create_operator_authority_repository(database_url=migrated_pg_url)
    op = op_repo.provision_operator(
        tenant_id=tenant_a,
        operator_name="iso-op",
        scopes=("pilot_admission",),
        ttl_seconds=3600,
        issued_by="ops",
        issued_reason="isolation check",
    )
    policy = DiscoveryAdmissionPolicy(
        pilot_exposure_mode="shared_operator_only",
        allowed_tenant_ids=frozenset({tenant_a}),
        max_inflight_jobs=1,
        forbid_agent_backend=True,
    )
    rr_engine = create_engine(
        normalize_database_url(migrated_pg_url), isolation_level="REPEATABLE READ"
    )
    try:
        with rr_engine.begin() as connection:
            with pytest.raises(RuntimeError, match="READ COMMITTED"):
                admit_discovery_job_on_connection(
                    connection,
                    tenant_id=tenant_a,
                    profile_id=profile_a,
                    profile_type="tor",
                    keyword="solar",
                    trigger_type="manual",
                    live=True,
                    admission_policy=policy,
                    admission_actor=DiscoveryAdmissionActor(
                        producer="operator_admission",
                        operator_token=op.raw_token,
                    ),
                )
    finally:
        rr_engine.dispose()


# ---------------------------------------------------------------------------
# T5 — All producers fenced: RulesService, scheduler, backfill, native worker
#      scheduler, recovery CLI, backend rollback CLI, capture reconcile scope
# ---------------------------------------------------------------------------


def test_pilot_fences_profile_scheduler_backfill_native_worker_recovery_and_rollback_cli(
    migrated_pg_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from egp_api.executors.capture_completion_reconcile import (
        run_capture_completion_reconcile_once,
    )
    from egp_api.executors.document_backfill_enqueue import main as backfill_main
    from egp_api.executors.scheduled_discovery_enqueue import main as scheduled_main
    from egp_api.pilot_exposure import PilotExposureDeniedError
    from egp_db.pilot_admission import PilotAdmissionDeniedError
    from egp_db.repositories.operator_authority_repo import (
        create_operator_authority_repository,
    )
    from egp_worker.main import run_worker_job

    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import requeue_failed_discovery_runs as recovery_cli  # noqa: E402
    import set_profile_execution_backend as backend_cli  # noqa: E402

    seeded_a = _seed_tenant_and_profile(
        migrated_pg_url, slug="fence-a", keywords=("solar",)
    )
    seeded_b = _seed_tenant_and_profile(
        migrated_pg_url, slug="fence-b", keywords=("water",)
    )
    tenant_a, profile_a = seeded_a["tenant_id"], seeded_a["profile_id"]
    tenant_b = seeded_b["tenant_id"]

    # Seed a historical pre-pilot failed manual run (no admitted_by_operator_id)
    pre_pilot_run_repo = create_run_repository(database_url=migrated_pg_url)
    hist_run = pre_pilot_run_repo.create_run(
        tenant_id=tenant_a, profile_id=profile_a, trigger_type="manual"
    )
    pre_pilot_run_repo.create_task(
        run_id=hist_run.id, task_type="discover", keyword="solar"
    )
    pre_pilot_run_repo.mark_run_started(hist_run.id)
    pre_pilot_run_repo.mark_run_finished(hist_run.id, status="failed", error_count=1)

    monkeypatch.setenv("EGP_PILOT_EXPOSURE_MODE", "shared_operator_only")
    monkeypatch.setenv("EGP_PILOT_ALLOWED_TENANT_IDS", tenant_a)

    # 1. RulesService mutations fail closed BEFORE any profile/keyword DB write
    app = _make_pilot_app(
        tmp_path, database_url=migrated_pg_url, allowed_tenant_id=tenant_a
    )
    profiles_before = _count_rows(migrated_pg_url, "crawl_profiles")
    with pytest.raises(PilotExposureDeniedError) as exc_create:
        app.state.rules_service.create_profile(
            tenant_id=tenant_a,
            name="Should Not Persist",
            profile_type="tor",
            enabled_by_user=True,
            keywords=["solar"],
        )
    assert exc_create.value.code == "pilot_producer_disabled"
    assert _count_rows(migrated_pg_url, "crawl_profiles") == profiles_before

    with pytest.raises(PilotExposureDeniedError) as exc_update:
        app.state.rules_service.update_profile(
            tenant_id=tenant_a,
            profile_id=profile_a,
            enabled_by_user=False,
        )
    assert exc_update.value.code == "pilot_producer_disabled"

    with pytest.raises(PilotExposureDeniedError) as exc_recrawl:
        app.state.rules_service.queue_active_discovery_jobs(tenant_id=tenant_a)
    assert exc_recrawl.value.code == "pilot_producer_disabled"

    # 2. Scheduler & backfill CLI exit 2 with 0 DB mutations
    assert scheduled_main(["--database-url", migrated_pg_url]) == 2
    assert backfill_main(["--database-url", migrated_pg_url]) == 2

    # 3. Native worker run_scheduled_discovery fails closed
    with pytest.raises(PilotAdmissionDeniedError) as exc_worker_sched:
        run_worker_job(
            {"command": "run_scheduled_discovery", "database_url": migrated_pg_url}
        )
    assert exc_worker_sched.value.code == "pilot_producer_disabled"

    # 4. set_profile_execution_backend refuses pilot mutations before touching DB
    assert (
        backend_cli.main(
            [
                "--database-url",
                migrated_pg_url,
                "--tenant-id",
                tenant_a,
                "--profile-id",
                profile_a,
                "--backend",
                "legacy",
                "--confirm",
            ]
        )
        == 2
    )

    # 5. Recovery CLI refuses unauthenticated dry-run AND refuses pre-pilot manual run
    assert (
        recovery_cli.main(
            [
                "--database-url",
                migrated_pg_url,
                "--tenant-id",
                tenant_a,
                "--run-id",
                hist_run.id,
                "--expected-count",
                "1",
            ]
        )
        == 2
    )

    op_repo = create_operator_authority_repository(database_url=migrated_pg_url)
    op = op_repo.provision_operator(
        tenant_id=tenant_a,
        operator_name="recovery-op",
        scopes=("pilot_admission", "pilot_custody_read"),
        ttl_seconds=3600,
        issued_by="ops",
        issued_reason="recovery test",
    )
    monkeypatch.setenv("EGP_OPERATOR_TOKEN", op.raw_token)
    # Even with valid operator token, historical non-admitted run cannot be recovered as pilot obligation
    assert (
        recovery_cli.main(
            [
                "--database-url",
                migrated_pg_url,
                "--tenant-id",
                tenant_a,
                "--run-id",
                hist_run.id,
                "--expected-count",
                "1",
                "--execute",
            ]
        )
        == 2
    )
    assert _count_rows(migrated_pg_url, "discovery_jobs") == 0

    # 6. Capture completion reconcile rejects foreign tenant in pilot mode, allows sole pilot tenant
    with pytest.raises(PilotAdmissionDeniedError):
        run_capture_completion_reconcile_once(
            database_url=migrated_pg_url,
            artifact_root=tmp_path,
            tenant_id=tenant_b,
        )
    reconcile_ok = run_capture_completion_reconcile_once(
        database_url=migrated_pg_url,
        artifact_root=tmp_path,
        tenant_id=tenant_a,
    )
    assert reconcile_ok.scanned == 0


# ---------------------------------------------------------------------------
# T6 — Execution & internal worker boundaries (P0-1, P0-2): unbound run
#      creation and unbound /internal/worker/projects/* fail closed in pilot
# ---------------------------------------------------------------------------


def test_pilot_fences_run_creation_and_internal_worker_project_ingest(
    migrated_pg_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from egp_db.pilot_admission import PilotAdmissionDeniedError
    from egp_db.repositories.operator_authority_repo import (
        create_operator_authority_repository,
    )

    seeded_a = _seed_tenant_and_profile(
        migrated_pg_url, slug="exec-a", keywords=("solar",)
    )
    tenant_a, profile_a = seeded_a["tenant_id"], seeded_a["profile_id"]

    monkeypatch.setenv("EGP_PILOT_EXPOSURE_MODE", "shared_operator_only")
    monkeypatch.setenv("EGP_PILOT_ALLOWED_TENANT_IDS", tenant_a)

    # 1. Standalone run creation without an actively leased admitted job fails closed
    run_repo = create_run_repository(database_url=migrated_pg_url)
    with pytest.raises(PilotAdmissionDeniedError) as exc_run:
        run_repo.create_run(
            tenant_id=tenant_a, profile_id=profile_a, trigger_type="manual"
        )
    assert exc_run.value.code == "pilot_claim_context_required"
    assert _count_rows(migrated_pg_url, "crawl_runs") == 0

    # 2. Internal worker project ingest with valid worker token but no live claimed run fails closed
    app = _make_pilot_app(
        tmp_path, database_url=migrated_pg_url, allowed_tenant_id=tenant_a
    )
    op_repo = create_operator_authority_repository(database_url=migrated_pg_url)
    op = op_repo.provision_operator(
        tenant_id=tenant_a,
        operator_name="exec-op",
        scopes=("pilot_admission",),
        ttl_seconds=3600,
        issued_by="ops",
        issued_reason="exec test",
    )

    with TestClient(app, raise_server_exceptions=True) as client:
        r_unbound = client.post(
            "/internal/worker/projects/discover",
            headers={"X-EGP-Worker-Token": INTERNAL_WORKER_TOKEN},
            json={
                "tenant_id": tenant_a,
                "keyword": "solar",
                "project_number": "69000000001",
                "project_name": "Unbound Project",
                "organization_name": "Ministry of Tests",
            },
        )
        assert r_unbound.status_code == 403
        assert r_unbound.json()["code"] == "pilot_claim_context_required"
        assert _count_rows(migrated_pg_url, "projects") == 0

        # Heartbeat remains allowed with worker token
        r_hb = client.post(
            "/internal/worker/crawler-runtime/heartbeat",
            headers={"X-EGP-Worker-Token": INTERNAL_WORKER_TOKEN},
            json={
                "agent_id": "pilot-mac-1",
                "runtime_mode": "external",
                "watcher_status": "running",
                "database_status": "connected",
                "profile_status": "ready",
                "circuit_state": "closed",
            },
        )
        assert r_hb.status_code == 202

        # Positive control & H4/H5 negative controls:
        r_admit = client.post(
            "/v1/operator/pilot/admissions",
            headers={"X-EGP-Operator-Token": op.raw_token},
            json={"tenant_id": tenant_a, "profile_id": profile_a, "keyword": "solar"},
        )
        assert r_admit.status_code == 201
        job_repo = create_discovery_job_repository(database_url=migrated_pg_url)
        claimed = job_repo.claim_pending_discovery_jobs(limit=1, lease_seconds=60.0)
        assert len(claimed) == 1
        assert claimed[0].claim_token is not None

        # H4: missing claim token, mismatched claim token, and mismatched profile are rejected
        with pytest.raises(PilotAdmissionDeniedError) as exc_missing_tok:
            run_repo.create_run(
                tenant_id=tenant_a,
                profile_id=profile_a,
                discovery_job_id=claimed[0].id,
                trigger_type="manual",
            )
        assert exc_missing_tok.value.code == "pilot_claim_context_required"

        with pytest.raises(PilotAdmissionDeniedError) as exc_wrong_tok:
            run_repo.create_run(
                tenant_id=tenant_a,
                profile_id=profile_a,
                discovery_job_id=claimed[0].id,
                discovery_job_claim_token=str(uuid4()),
                trigger_type="manual",
            )
        assert exc_wrong_tok.value.code == "pilot_claim_context_required"

        with pytest.raises(PilotAdmissionDeniedError) as exc_wrong_prof:
            run_repo.create_run(
                tenant_id=tenant_a,
                profile_id=str(uuid4()),
                discovery_job_id=claimed[0].id,
                discovery_job_claim_token=claimed[0].claim_token,
                trigger_type="manual",
            )
        assert exc_wrong_prof.value.code == "pilot_claim_context_required"

        # H4: concurrent same-claim reservation under READ COMMITTED yields exactly 1 run,
        # and REPEATABLE READ isolation is rejected fail-closed.
        from sqlalchemy import create_engine as sa_create_engine
        from egp_db.db_utils import normalize_database_url

        rr_engine = sa_create_engine(
            normalize_database_url(migrated_pg_url),
            isolation_level="REPEATABLE READ",
        )
        try:
            rr_run_repo = create_run_repository(engine=rr_engine)
            with pytest.raises(RuntimeError, match="READ COMMITTED"):
                rr_run_repo.create_run(
                    tenant_id=tenant_a,
                    profile_id=profile_a,
                    discovery_job_id=claimed[0].id,
                    discovery_job_claim_token=claimed[0].claim_token,
                    trigger_type="manual",
                )
        finally:
            rr_engine.dispose()
        assert _count_rows(migrated_pg_url, "crawl_runs") == 0

        res_barrier = threading.Barrier(2)

        def _reserve_run():
            res_barrier.wait(timeout=10)
            repo = create_run_repository(database_url=migrated_pg_url)
            try:
                created = repo.create_run(
                    tenant_id=tenant_a,
                    profile_id=profile_a,
                    discovery_job_id=claimed[0].id,
                    discovery_job_claim_token=claimed[0].claim_token,
                    trigger_type="manual",
                )
                return ("created", created)
            except StaleDiscoveryJobClaimError:
                return ("duplicate", None)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_reserve_run)
            f2 = pool.submit(_reserve_run)
            r1, r2 = f1.result(), f2.result()
        assert sorted([r1[0], r2[0]]) == ["created", "duplicate"], (r1, r2)
        admitted_run = r1[1] if r1[0] == "created" else r2[1]
        assert admitted_run is not None
        assert _count_rows(migrated_pg_url, "crawl_runs") == 1

        # H5: queued (not yet running) run cannot ingest product rows
        r_queued = client.post(
            "/internal/worker/projects/discover",
            headers={"X-EGP-Worker-Token": INTERNAL_WORKER_TOKEN},
            json={
                "tenant_id": tenant_a,
                "run_id": admitted_run.id,
                "keyword": "solar",
                "project_number": "69000000099",
                "project_name": "Queued Run Must Fail",
                "organization_name": "Ministry of Tests",
                "source_status_text": "ประกาศเชิญชวน",
            },
        )
        assert r_queued.status_code == 403
        assert r_queued.json()["code"] == "pilot_claim_context_required"
        assert _count_rows(migrated_pg_url, "projects") == 0

        run_repo.mark_run_started(admitted_run.id)

        r_bound = client.post(
            "/internal/worker/projects/discover",
            headers={"X-EGP-Worker-Token": INTERNAL_WORKER_TOKEN},
            json={
                "tenant_id": tenant_a,
                "run_id": admitted_run.id,
                "keyword": "solar",
                "project_number": "69000000002",
                "project_name": "Bound Pilot Project",
                "organization_name": "Ministry of Tests",
                "source_status_text": "ประกาศเชิญชวน",
            },
        )
        assert r_bound.status_code == 201, r_bound.text
        created_project_id = r_bound.json()["project"]["id"]
        assert _count_rows(migrated_pg_url, "projects") == 1

        # H5: superseding claim_token blocks discover, status, and close-check mutations
        with connect(migrated_pg_url) as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE discovery_jobs SET claim_token = %s WHERE id = %s",
                (str(uuid4()), claimed[0].id),
            )
            conn.commit()
        status_events_before = _count_rows(migrated_pg_url, "project_status_events")
        r_stale_disc = client.post(
            "/internal/worker/projects/discover",
            headers={"X-EGP-Worker-Token": INTERNAL_WORKER_TOKEN},
            json={
                "tenant_id": tenant_a,
                "run_id": admitted_run.id,
                "keyword": "solar",
                "project_number": "69000000003",
                "project_name": "Superseded Claim Project",
                "organization_name": "Ministry of Tests",
                "source_status_text": "ประกาศเชิญชวน",
            },
        )
        assert r_stale_disc.status_code == 403
        assert r_stale_disc.json()["code"] == "pilot_claim_context_required"

        r_stale_status = client.post(
            "/internal/worker/projects/status-update",
            headers={"X-EGP-Worker-Token": INTERNAL_WORKER_TOKEN},
            json={
                "tenant_id": tenant_a,
                "run_id": admitted_run.id,
                "project_id": created_project_id,
                "project_state": "winner_announced",
                "source_status_text": "ประกาศผู้ชนะ",
            },
        )
        assert r_stale_status.status_code == 403
        assert r_stale_status.json()["code"] == "pilot_claim_context_required"

        r_stale_close = client.post(
            "/internal/worker/projects/close-check",
            headers={"X-EGP-Worker-Token": INTERNAL_WORKER_TOKEN},
            json={
                "tenant_id": tenant_a,
                "run_id": admitted_run.id,
                "project_id": created_project_id,
                "closed_reason": "stale_no_tor",
                "source_status_text": "หมดเขต",
            },
        )
        assert r_stale_close.status_code == 403
        assert r_stale_close.json()["code"] == "pilot_claim_context_required"
        assert _count_rows(migrated_pg_url, "projects") == 1
        assert (
            _count_rows(migrated_pg_url, "project_status_events")
            == status_events_before
        )


# ---------------------------------------------------------------------------
# T7 — Agent-backed profile refused in pilot mode & incompatible startup guards
# ---------------------------------------------------------------------------


def test_pilot_refuses_agent_backed_profile_and_incompatible_startup(
    migrated_pg_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from egp_api.executors.discovery_dispatch import build_discovery_dispatch_runtime
    from egp_db.pilot_admission import resolve_discovery_admission_policy_from_env
    from egp_db.repositories.operator_authority_repo import (
        create_operator_authority_repository,
    )

    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import remote_crawl_guard  # noqa: E402

    seeded_agent = _seed_tenant_and_profile(
        migrated_pg_url, slug="agent-p", keywords=("solar",), execution_backend="agent"
    )
    tenant_a, profile_a = seeded_agent["tenant_id"], seeded_agent["profile_id"]
    tenant_b = str(uuid4())

    monkeypatch.setenv("EGP_PILOT_EXPOSURE_MODE", "shared_operator_only")
    monkeypatch.setenv("EGP_PILOT_ALLOWED_TENANT_IDS", tenant_a)

    op_repo = create_operator_authority_repository(database_url=migrated_pg_url)
    op = op_repo.provision_operator(
        tenant_id=tenant_a,
        operator_name="agent-check-op",
        scopes=("pilot_admission",),
        ttl_seconds=3600,
        issued_by="ops",
        issued_reason="agent refusal test",
    )

    app = _make_pilot_app(
        tmp_path, database_url=migrated_pg_url, allowed_tenant_id=tenant_a
    )
    with TestClient(app, raise_server_exceptions=True) as client:
        r_agent = client.post(
            "/v1/operator/pilot/admissions",
            headers={"X-EGP-Operator-Token": op.raw_token},
            json={"tenant_id": tenant_a, "profile_id": profile_a, "keyword": "solar"},
        )
        assert r_agent.status_code == 403
        assert r_agent.json()["code"] == "pilot_agent_backend_disabled"
        assert _count_rows(migrated_pg_url, "discovery_jobs") == 0

    # Startup rejects shared_operator_only with 2 tenants
    with pytest.raises(RuntimeError, match="exactly one tenant"):
        create_app(
            artifact_root=tmp_path / "bad-2t",
            database_url=migrated_pg_url,
            auth_required=True,
            jwt_secret=JWT_SECRET,
            jwt_issuer=TEST_JWT_ISSUER,
            jwt_audience=TEST_JWT_AUDIENCE,
            payment_callback_secret=PAYMENT_CALLBACK_SECRET,
            background_runtime_mode="external",
            pilot_exposure_mode="shared_operator_only",
            pilot_allowed_tenant_ids=[tenant_a, tenant_b],
        )

    # Startup rejects discovery_worker_count=2 in pilot mode (API and standalone dispatch)
    monkeypatch.setenv("EGP_DISCOVERY_WORKER_COUNT", "2")
    with pytest.raises(RuntimeError, match="EGP_DISCOVERY_WORKER_COUNT"):
        _make_pilot_app(
            tmp_path, database_url=migrated_pg_url, allowed_tenant_id=tenant_a
        )

    with pytest.raises(RuntimeError, match="EGP_DISCOVERY_WORKER_COUNT"):
        build_discovery_dispatch_runtime(database_url=migrated_pg_url, worker_count=2)

    monkeypatch.setenv("EGP_DISCOVERY_WORKER_COUNT", "1")
    monkeypatch.setenv("EGP_PILOT_ALLOWED_TENANT_IDS", f"{tenant_a},{tenant_b}")
    with pytest.raises(RuntimeError, match="exactly one"):
        resolve_discovery_admission_policy_from_env()

    # remote_crawl_guard rejects incompatible pilot settings
    env_bad_pilot = {
        "EGP_REMOTECRAWL_PRODUCTION_ACK": remote_crawl_guard.PRODUCTION_ACK_VALUE,
        "DATABASE_URL": "postgresql://egp:secret@127.0.0.1:15432/egp",
        "EGP_INTERNAL_API_BASE_URL": "https://api.egp.example",
        "EGP_INTERNAL_WORKER_TOKEN": "real-worker-token-value",
        "EGP_ARTIFACT_STORE": "s3",
        "S3_BUCKET": "egp-bucket",
        "AWS_ENDPOINT_URL_S3": "https://r2.example",
        "AWS_ACCESS_KEY_ID": "keyid",
        "AWS_SECRET_ACCESS_KEY": "secretkey",
        "EGP_BROWSER_PROFILE_MODE": "persistent",
        "EGP_BROWSER_PERSISTENT_PROFILE_DIR": str(tmp_path / "chrome-prof"),
        "EGP_DISCOVERY_WORKER_COUNT": "1",
        "EGP_PILOT_EXPOSURE_MODE": "shared_operator_only",
        "EGP_PILOT_ALLOWED_TENANT_IDS": "",
    }
    problems = remote_crawl_guard.validate_remote_crawl_env(env_bad_pilot)
    assert any("EGP_PILOT_ALLOWED_TENANT_IDS" in p for p in problems), problems


# ---------------------------------------------------------------------------
# T8 — Positive operator recovery of an admitted failed pilot run, racing
#      against fresh operator admission (zero deadlocks), idempotency replay,
#      and revoked-token replay refusing disclosure
# ---------------------------------------------------------------------------


def test_pilot_recovery_race_idempotency_and_off_mode_rejection(
    migrated_pg_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from egp_db.pilot_admission import (
        DiscoveryAdmissionActor,
        DiscoveryAdmissionPolicy,
        PilotAdmissionDeniedError,
    )
    from egp_db.repositories.operator_authority_repo import (
        create_operator_authority_repository,
    )

    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import requeue_failed_discovery_runs as recovery_cli  # noqa: E402

    seeded = _seed_tenant_and_profile(
        migrated_pg_url, slug="rec-a", keywords=("solar", "grid")
    )
    tenant_a, profile_a = seeded["tenant_id"], seeded["profile_id"]

    # First verify /v1/operator/pilot/* is rejected in mode="off"
    off_app = create_app(
        artifact_root=tmp_path / "off-app",
        database_url=migrated_pg_url,
        auth_required=True,
        jwt_secret=JWT_SECRET,
        jwt_issuer=TEST_JWT_ISSUER,
        jwt_audience=TEST_JWT_AUDIENCE,
        payment_callback_secret=PAYMENT_CALLBACK_SECRET,
        background_runtime_mode="external",
        pilot_exposure_mode="off",
    )
    op_repo = create_operator_authority_repository(database_url=migrated_pg_url)
    op = op_repo.provision_operator(
        tenant_id=tenant_a,
        operator_name="rec-op",
        scopes=("pilot_admission", "pilot_custody_read"),
        ttl_seconds=3600,
        issued_by="ops",
        issued_reason="recovery race test",
    )
    with TestClient(off_app, raise_server_exceptions=True) as off_client:
        r_off = off_client.post(
            "/v1/operator/pilot/admissions",
            headers={"X-EGP-Operator-Token": op.raw_token},
            json={"tenant_id": tenant_a, "profile_id": profile_a, "keyword": "solar"},
        )
        assert r_off.status_code == 403
        assert r_off.json()["code"] == "pilot_operator_route_disabled"

    # Activate pilot mode; admit -> claim -> run -> fail -> terminalize job so recovery is eligible
    monkeypatch.setenv("EGP_PILOT_EXPOSURE_MODE", "shared_operator_only")
    monkeypatch.setenv("EGP_PILOT_ALLOWED_TENANT_IDS", tenant_a)
    policy = DiscoveryAdmissionPolicy(
        pilot_exposure_mode="shared_operator_only",
        allowed_tenant_ids=frozenset({tenant_a}),
        max_inflight_jobs=1,
        forbid_agent_backend=True,
    )
    job_repo = create_discovery_job_repository(
        database_url=migrated_pg_url, admission_policy=policy
    )
    run_repo = create_run_repository(database_url=migrated_pg_url)

    admitted_job = job_repo.create_discovery_job(
        tenant_id=tenant_a,
        profile_id=profile_a,
        profile_type="tor",
        keyword="solar",
        trigger_type="manual",
        admission_policy=policy,
        admission_actor=DiscoveryAdmissionActor(
            producer="operator_admission",
            operator_token=op.raw_token,
        ),
    )
    claimed = job_repo.claim_pending_discovery_jobs(limit=1, lease_seconds=60.0)
    assert [j.id for j in claimed] == [admitted_job.id]
    failed_run = run_repo.create_run(
        tenant_id=tenant_a,
        profile_id=profile_a,
        discovery_job_id=admitted_job.id,
        discovery_job_claim_token=claimed[0].claim_token,
        trigger_type="manual",
    )
    run_repo.create_task(run_id=failed_run.id, task_type="discover", keyword="solar")
    run_repo.mark_run_started(failed_run.id)
    run_repo.mark_run_finished(failed_run.id, status="failed", error_count=1)
    job_repo.record_discovery_job_attempt(
        tenant_id=tenant_a,
        job_id=admitted_job.id,
        claim_token=claimed[0].claim_token,
        job_status="failed",
        last_error="transient browser error",
    )

    # Race operator recovery vs fresh operator admission on independent PG15 connections (zero deadlocks!)
    plan = recovery_cli.build_recovery_plan(
        database_url=migrated_pg_url,
        tenant_id=tenant_a,
        run_ids=[failed_run.id],
        expected_count=1,
        operator_token=op.raw_token,
        admission_policy=policy,
        required_scope="pilot_admission",
    )
    barrier = threading.Barrier(2)

    def _do_recovery():
        barrier.wait(timeout=10)
        try:
            res = recovery_cli.execute_recovery_plan(
                database_url=migrated_pg_url,
                plan=plan,
                operator_token=op.raw_token,
                admission_policy=policy,
            )
            return ("admitted", res.request_id)
        except PilotAdmissionDeniedError as exc:
            return ("denied", exc.code)

    def _do_fresh():
        barrier.wait(timeout=10)
        fresh_repo = create_discovery_job_repository(
            database_url=migrated_pg_url, admission_policy=policy
        )
        try:
            job = fresh_repo.create_discovery_job(
                tenant_id=tenant_a,
                profile_id=profile_a,
                profile_type="tor",
                keyword="grid",
                trigger_type="manual",
                admission_policy=policy,
                admission_actor=DiscoveryAdmissionActor(
                    producer="operator_admission",
                    operator_token=op.raw_token,
                ),
            )
            return ("admitted", job.id)
        except PilotAdmissionDeniedError as exc:
            return ("denied", exc.code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_rec = pool.submit(_do_recovery)
        f_fresh = pool.submit(_do_fresh)
        r_rec, r_fresh = f_rec.result(), f_fresh.result()

    assert sorted([r_rec[0], r_fresh[0]]) == ["admitted", "denied"], (r_rec, r_fresh)
    assert (
        r_rec[1] if r_rec[0] == "denied" else r_fresh[1]
    ) == "pilot_inflight_cap_reached"
    assert (
        _count_rows(
            migrated_pg_url,
            "discovery_jobs",
            "job_status IN ('pending', 'result_received')",
        )
        == 1
    )

    # Verify result_received ALSO consumes the 1-in-flight cap
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE discovery_jobs SET job_status = 'result_received' "
            "WHERE job_status = 'pending'"
        )
        conn.commit()
    with pytest.raises(PilotAdmissionDeniedError) as exc_rr:
        job_repo.create_discovery_job(
            tenant_id=tenant_a,
            profile_id=profile_a,
            profile_type="tor",
            keyword="grid",
            trigger_type="manual",
            admission_policy=policy,
            admission_actor=DiscoveryAdmissionActor(
                producer="operator_admission",
                operator_token=op.raw_token,
            ),
        )
    assert exc_rr.value.code == "pilot_inflight_cap_reached"

    # H9: UNCONDITIONAL deterministic recovery replay + expired/revoked replay tests
    # Clear existing in-flight row so deterministic recovery executes regardless of race winner.
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE discovery_jobs SET job_status = 'dispatched' "
            "WHERE job_status IN ('pending', 'result_received')"
        )
        conn.commit()
    recrawl_repo = create_recrawl_request_repository(
        database_url=migrated_pg_url, admission_policy=policy
    )
    deterministic_key = f"det-recovery-replay:{uuid4()}"
    created_req = recrawl_repo.create_request(
        tenant_id=tenant_a,
        jobs=[
            RecrawlJobInput(profile_id=profile_a, profile_type="tor", keyword="solar")
        ],
        source="operator_recovery",
        idempotency_key=deterministic_key,
        trigger_type="retry",
        reject_existing_pending=True,
        admission_policy=policy,
        admission_actor=DiscoveryAdmissionActor(
            producer="operator_recovery",
            operator_token=op.raw_token,
        ),
    )
    assert created_req.queued_job_count == 1

    # Same-keyword recovery with a DIFFERENT key while pending raises pilot_inflight_cap_reached
    with pytest.raises(PilotAdmissionDeniedError) as exc_same_kw:
        recrawl_repo.create_request(
            tenant_id=tenant_a,
            jobs=[
                RecrawlJobInput(
                    profile_id=profile_a, profile_type="tor", keyword="solar"
                )
            ],
            source="operator_recovery",
            idempotency_key=f"det-recovery-conflict:{uuid4()}",
            trigger_type="retry",
            reject_existing_pending=True,
            admission_policy=policy,
            admission_actor=DiscoveryAdmissionActor(
                producer="operator_recovery",
                operator_token=op.raw_token,
            ),
        )
    assert exc_same_kw.value.code == "pilot_inflight_cap_reached"

    # Active-token idempotency replay returns the existing request_id with 0 new jobs
    replay = recrawl_repo.create_request(
        tenant_id=tenant_a,
        jobs=[
            RecrawlJobInput(profile_id=profile_a, profile_type="tor", keyword="solar")
        ],
        source="operator_recovery",
        idempotency_key=deterministic_key,
        trigger_type="retry",
        reject_existing_pending=True,
        admission_policy=policy,
        admission_actor=DiscoveryAdmissionActor(
            producer="operator_recovery",
            operator_token=op.raw_token,
        ),
    )
    assert replay.request_id == created_req.request_id
    assert replay.queued_job_count == 0

    # H1: Expired token fails closed during idempotency replay using DB clock
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE operator_principals "
            "SET created_at = clock_timestamp() - interval '10 seconds', "
            "    expires_at = clock_timestamp() - interval '5 seconds' "
            "WHERE id = %s",
            (op.principal.id,),
        )
        conn.commit()
    with pytest.raises(PilotAdmissionDeniedError) as exc_exp_replay:
        recrawl_repo.create_request(
            tenant_id=tenant_a,
            jobs=[
                RecrawlJobInput(
                    profile_id=profile_a, profile_type="tor", keyword="solar"
                )
            ],
            source="operator_recovery",
            idempotency_key=deterministic_key,
            trigger_type="retry",
            reject_existing_pending=True,
            admission_policy=policy,
            admission_actor=DiscoveryAdmissionActor(
                producer="operator_recovery",
                operator_token=op.raw_token,
            ),
        )
    assert exc_exp_replay.value.code == "operator_token_expired"

    # Restore expiry, then revoke — revoked token fails closed during replay
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE operator_principals SET expires_at = clock_timestamp() + interval '1 hour' "
            "WHERE id = %s",
            (op.principal.id,),
        )
        conn.commit()
    op_repo.revoke_operator(
        tenant_id=tenant_a,
        operator_id=op.principal.id,
        revoked_by="sec",
        reason="revoke before replay",
    )
    with pytest.raises(PilotAdmissionDeniedError) as exc_rev:
        recrawl_repo.create_request(
            tenant_id=tenant_a,
            jobs=[
                RecrawlJobInput(
                    profile_id=profile_a, profile_type="tor", keyword="solar"
                )
            ],
            source="operator_recovery",
            idempotency_key=deterministic_key,
            trigger_type="retry",
            reject_existing_pending=True,
            admission_policy=policy,
            admission_actor=DiscoveryAdmissionActor(
                producer="operator_recovery",
                operator_token=op.raw_token,
            ),
        )
    assert exc_rev.value.code == "operator_token_revoked"


# ---------------------------------------------------------------------------
# T9 — R1 hardening: lock ordering (H2), context reuse & policy weakening (H3),
#      lease renewal & completed-run fencing (H6), standalone reconciliation
#      tenant scoping (H7)
# ---------------------------------------------------------------------------


def test_pilot_hardening_lock_ordering_context_reuse_fencing_and_reconciliation(
    migrated_pg_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from egp_api.services.run_service import RunService
    from egp_db.connection import create_shared_engine
    from egp_db.pilot_admission import (
        DEFAULT_OFF_ADMISSION_POLICY,
        DiscoveryAdmissionActor,
        DiscoveryAdmissionPolicy,
        PilotAdmissionDeniedError,
    )
    from egp_db.repositories.candidate_attempt_repo import (
        create_candidate_attempt_repository,
    )
    from egp_db.repositories.discovery_job_repo import (
        acquire_pilot_admission_context_on_connection,
        admit_discovery_job_on_connection,
    )
    from egp_db.repositories.operator_authority_repo import (
        create_operator_authority_repository,
    )
    from egp_db.repositories.project_repo import create_project_repository

    seeded_a = _seed_tenant_and_profile(
        migrated_pg_url, slug="hard-a", keywords=("solar", "wind")
    )
    seeded_b = _seed_tenant_and_profile(
        migrated_pg_url, slug="hard-b", keywords=("solar",)
    )
    tenant_a, profile_a = seeded_a["tenant_id"], seeded_a["profile_id"]
    tenant_b, profile_b = seeded_b["tenant_id"], seeded_b["profile_id"]

    monkeypatch.setenv("EGP_PILOT_EXPOSURE_MODE", "shared_operator_only")
    monkeypatch.setenv("EGP_PILOT_ALLOWED_TENANT_IDS", tenant_a)
    policy = DiscoveryAdmissionPolicy(
        pilot_exposure_mode="shared_operator_only",
        allowed_tenant_ids=frozenset({tenant_a}),
        max_inflight_jobs=1,
        forbid_agent_backend=True,
    )

    op_repo = create_operator_authority_repository(database_url=migrated_pg_url)
    op_race = op_repo.provision_operator(
        tenant_id=tenant_a,
        operator_name="revoke-race-op",
        scopes=("pilot_admission", "pilot_custody_read"),
        ttl_seconds=3600,
        issued_by="ops",
        issued_reason="H2 lock order test",
    )

    # H2: Concurrent revoke_operator and create_discovery_job never deadlock (no 40P01)
    barrier = threading.Barrier(2)

    def _revoke():
        barrier.wait(timeout=10)
        repo = create_operator_authority_repository(database_url=migrated_pg_url)
        return repo.revoke_operator(
            tenant_id=tenant_a,
            operator_id=op_race.principal.id,
            revoked_by="sec",
            reason="concurrent revoke",
        )

    def _admit():
        barrier.wait(timeout=10)
        repo = create_discovery_job_repository(
            database_url=migrated_pg_url, admission_policy=policy
        )
        try:
            job = repo.create_discovery_job(
                tenant_id=tenant_a,
                profile_id=profile_a,
                profile_type="tor",
                keyword="solar",
                trigger_type="manual",
                admission_policy=policy,
                admission_actor=DiscoveryAdmissionActor(
                    producer="operator_admission",
                    operator_token=op_race.raw_token,
                ),
            )
            return ("admitted", job.id)
        except PilotAdmissionDeniedError as exc:
            return ("denied", exc.code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_rev = pool.submit(_revoke)
        f_adm = pool.submit(_admit)
        revoked = f_rev.result()
        admit_res = f_adm.result()
    assert revoked.status == "revoked"
    assert admit_res[0] in {"admitted", "denied"}

    # Subsequent admission with revoked token must always fail
    job_repo = create_discovery_job_repository(
        database_url=migrated_pg_url, admission_policy=policy
    )
    with pytest.raises(PilotAdmissionDeniedError) as exc_post_rev:
        job_repo.create_discovery_job(
            tenant_id=tenant_a,
            profile_id=profile_a,
            profile_type="tor",
            keyword="wind",
            trigger_type="manual",
            admission_policy=policy,
            admission_actor=DiscoveryAdmissionActor(
                producer="operator_admission",
                operator_token=op_race.raw_token,
            ),
        )
    assert exc_post_rev.value.code == "operator_token_revoked"

    # Clean up if race admission won
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM discovery_jobs")
        conn.commit()

    # H3: Context reuse outside originating tx & policy weakening are rejected
    op_ctx = op_repo.provision_operator(
        tenant_id=tenant_a,
        operator_name="ctx-op",
        scopes=("pilot_admission",),
        ttl_seconds=3600,
        issued_by="ops",
        issued_reason="H3 context test",
    )
    engine = create_shared_engine(migrated_pg_url)
    with engine.begin() as conn1:
        ctx = acquire_pilot_admission_context_on_connection(
            conn1,
            tenant_id=tenant_a,
            admission_policy=policy,
            admission_actor=DiscoveryAdmissionActor(
                producer="operator_admission",
                operator_token=op_ctx.raw_token,
            ),
        )
    op_repo.revoke_operator(
        tenant_id=tenant_a,
        operator_id=op_ctx.principal.id,
        revoked_by="sec",
        reason="revoke before reuse",
    )
    with engine.begin() as conn2:
        with pytest.raises(RuntimeError, match="originating transaction"):
            admit_discovery_job_on_connection(
                conn2,
                tenant_id=tenant_a,
                profile_id=profile_a,
                profile_type="tor",
                keyword="solar",
                trigger_type="manual",
                admission_policy=policy,
                admission_context=ctx,
            )
    assert _count_rows(migrated_pg_url, "discovery_jobs") == 0

    # H3-B: Savepoint acquisition of pilot admission context is rejected
    op_sp = op_repo.provision_operator(
        tenant_id=tenant_a,
        operator_name="savepoint-op",
        scopes=("pilot_admission",),
        ttl_seconds=3600,
        issued_by="ops",
        issued_reason="H3 savepoint test",
    )
    with engine.begin() as conn_sp:
        with conn_sp.begin_nested():
            with pytest.raises(RuntimeError, match="savepoint"):
                acquire_pilot_admission_context_on_connection(
                    conn_sp,
                    tenant_id=tenant_a,
                    admission_policy=policy,
                    admission_actor=DiscoveryAdmissionActor(
                        producer="operator_admission",
                        operator_token=op_sp.raw_token,
                    ),
                )

    # H3-C: Unconditional live PostgreSQL clock_timestamp() ignores stale caller `now`
    from datetime import UTC, datetime, timedelta

    stale_past_now = datetime.now(UTC) - timedelta(hours=2)
    with connect(migrated_pg_url) as conn_exp, conn_exp.cursor() as cur_exp:
        cur_exp.execute(
            "UPDATE operator_principals "
            "SET created_at = clock_timestamp() - interval '10 seconds', "
            "    expires_at = clock_timestamp() - interval '2 seconds' "
            "WHERE id = %s",
            (op_sp.principal.id,),
        )
        conn_exp.commit()
    with engine.begin() as conn_stale:
        with pytest.raises(PilotAdmissionDeniedError) as exc_stale_now:
            admit_discovery_job_on_connection(
                conn_stale,
                tenant_id=tenant_a,
                profile_id=profile_a,
                profile_type="tor",
                keyword="solar",
                trigger_type="manual",
                admission_policy=policy,
                admission_actor=DiscoveryAdmissionActor(
                    producer="operator_admission",
                    operator_token=op_sp.raw_token,
                ),
                now=stale_past_now,
            )
        assert exc_stale_now.value.code == "operator_token_expired"
    assert _count_rows(migrated_pg_url, "discovery_jobs") == 0

    # Also verify expiry during a real profile lock wait rejects even with stale caller `now`
    with connect(migrated_pg_url) as conn_restore, conn_restore.cursor() as cur_restore:
        cur_restore.execute(
            "UPDATE operator_principals "
            "SET expires_at = clock_timestamp() + interval '1 hour' "
            "WHERE id = %s",
            (op_sp.principal.id,),
        )
        conn_restore.commit()
    with engine.begin() as conn_post_lock:
        ctx_live = acquire_pilot_admission_context_on_connection(
            conn_post_lock,
            tenant_id=tenant_a,
            admission_policy=policy,
            admission_actor=DiscoveryAdmissionActor(
                producer="operator_admission",
                operator_token=op_sp.raw_token,
            ),
        )
        # Simulate principal expiring after context acquisition before post-profile check
        conn_post_lock.execute(
            __import__("sqlalchemy").text(
                "UPDATE operator_principals "
                "SET created_at = clock_timestamp() - interval '10 seconds', "
                "    expires_at = clock_timestamp() - interval '1 second' "
                "WHERE id = :pid"
            ),
            {"pid": op_sp.principal.id},
        )
        with pytest.raises(PilotAdmissionDeniedError) as exc_post_lock_exp:
            admit_discovery_job_on_connection(
                conn_post_lock,
                tenant_id=tenant_a,
                profile_id=profile_a,
                profile_type="tor",
                keyword="solar",
                trigger_type="manual",
                admission_policy=policy,
                admission_context=ctx_live,
                now=stale_past_now,
            )
        assert exc_post_lock_exp.value.code == "operator_token_expired"
    assert _count_rows(migrated_pg_url, "discovery_jobs") == 0

    # H3-A: Env-derived pilot repositories (without explicit admission_policy) also
    # reject weakening via set_admission_policy(DEFAULT_OFF_ADMISSION_POLICY)
    for env_repo in (
        create_discovery_job_repository(database_url=migrated_pg_url),
        create_recrawl_request_repository(database_url=migrated_pg_url),
        create_run_repository(database_url=migrated_pg_url),
        create_project_repository(database_url=migrated_pg_url),
    ):
        with pytest.raises(RuntimeError, match="cannot weaken"):
            env_repo.set_admission_policy(DEFAULT_OFF_ADMISSION_POLICY)

    with pytest.raises(
        (RuntimeError, PilotAdmissionDeniedError), match="cannot weaken"
    ):
        job_repo.create_discovery_job(
            tenant_id=tenant_a,
            profile_id=profile_a,
            profile_type="tor",
            keyword="solar",
            trigger_type="manual",
            admission_policy=DEFAULT_OFF_ADMISSION_POLICY,
        )
    with pytest.raises(
        (RuntimeError, PilotAdmissionDeniedError), match="cannot weaken"
    ):
        job_repo.set_admission_policy(DEFAULT_OFF_ADMISSION_POLICY)
    run_repo = create_run_repository(
        database_url=migrated_pg_url, admission_policy=policy
    )
    with pytest.raises(
        (RuntimeError, PilotAdmissionDeniedError), match="cannot weaken"
    ):
        run_repo.set_admission_policy(DEFAULT_OFF_ADMISSION_POLICY)
    recrawl_repo = create_recrawl_request_repository(
        database_url=migrated_pg_url, admission_policy=policy
    )
    with pytest.raises(
        (RuntimeError, PilotAdmissionDeniedError), match="cannot weaken"
    ):
        recrawl_repo.set_admission_policy(DEFAULT_OFF_ADMISSION_POLICY)
    proj_repo = create_project_repository(database_url=migrated_pg_url)
    proj_repo.set_admission_policy(policy)
    with pytest.raises(
        (RuntimeError, PilotAdmissionDeniedError), match="cannot weaken"
    ):
        proj_repo.set_admission_policy(DEFAULT_OFF_ADMISSION_POLICY)

    # H6: Expired lease renewal & superseded completed-run recovery fail closed
    op_fence = op_repo.provision_operator(
        tenant_id=tenant_a,
        operator_name="fence-op",
        scopes=("pilot_admission",),
        ttl_seconds=3600,
        issued_by="ops",
        issued_reason="H6 fencing test",
    )
    admitted = job_repo.create_discovery_job(
        tenant_id=tenant_a,
        profile_id=profile_a,
        profile_type="tor",
        keyword="solar",
        trigger_type="manual",
        admission_policy=policy,
        admission_actor=DiscoveryAdmissionActor(
            producer="operator_admission",
            operator_token=op_fence.raw_token,
        ),
    )
    claimed = job_repo.claim_pending_discovery_jobs(limit=1, lease_seconds=60.0)
    assert len(claimed) == 1
    orig_claim_token = claimed[0].claim_token
    assert orig_claim_token is not None

    # Create a completed run bound to the job, then supersede claim_token -> recovery MUST fail
    run_rec = run_repo.create_run(
        tenant_id=tenant_a,
        profile_id=profile_a,
        discovery_job_id=admitted.id,
        discovery_job_claim_token=orig_claim_token,
        trigger_type="manual",
    )
    run_repo.mark_run_started(run_rec.id)
    run_repo.mark_run_finished(run_rec.id, status="succeeded")

    new_claim_token = str(uuid4())
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE discovery_jobs SET claim_token = %s WHERE id = %s",
            (new_claim_token, admitted.id),
        )
        conn.commit()
    with pytest.raises(StaleDiscoveryJobClaimError):
        job_repo.recover_completed_discovery_job(
            tenant_id=tenant_a, job_id=admitted.id, claim_token=orig_claim_token
        )

    # Expire lease -> renew_discovery_job_lease MUST raise StaleDiscoveryJobClaimError
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE discovery_jobs SET lease_expires_at = clock_timestamp() - interval '5 seconds' "
            "WHERE id = %s",
            (admitted.id,),
        )
        conn.commit()
    with pytest.raises(StaleDiscoveryJobClaimError):
        job_repo.renew_discovery_job_lease(
            tenant_id=tenant_a,
            job_id=admitted.id,
            claim_token=new_claim_token,
            lease_seconds=60.0,
        )

    # Foreign-tenant claimed job is ineligible for renewal & completed-run recovery in pilot mode
    foreign_job_id = str(uuid4())
    foreign_claim_token = str(uuid4())
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO discovery_jobs "
            "(id, tenant_id, profile_id, profile_type, keyword, trigger_type, live, "
            " job_status, execution_backend, attempt_count, next_attempt_at, "
            " claim_token, lease_expires_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, 'tor', 'solar', 'manual', true, 'pending', 'legacy', 0, "
            " clock_timestamp(), %s, clock_timestamp() + interval '5 minutes', "
            " clock_timestamp(), clock_timestamp())",
            (foreign_job_id, tenant_b, profile_b, foreign_claim_token),
        )
        conn.commit()
    with pytest.raises(StaleDiscoveryJobClaimError):
        job_repo.renew_discovery_job_lease(
            tenant_id=tenant_b,
            job_id=foreign_job_id,
            claim_token=foreign_claim_token,
            lease_seconds=60.0,
        )
    assert (
        job_repo.recover_completed_discovery_job(
            tenant_id=tenant_b,
            job_id=foreign_job_id,
            claim_token=foreign_claim_token,
        )
        is None
    )

    # H7: Standalone reconciliation only mutates eligible pilot-tenant runs & open candidates
    owner_pid = 999999
    stale_pilot_run_id = str(uuid4())
    stale_foreign_run_id = str(uuid4())
    failed_foreign_run_id = str(uuid4())
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        # Pilot admitted stale queued run (lease already expired above)
        cur.execute(
            "INSERT INTO crawl_runs "
            "(id, tenant_id, profile_id, discovery_job_id, trigger_type, status, "
            " last_activity_at, summary_json, error_count, created_at) "
            "VALUES (%s, %s, %s, %s, 'manual', 'queued', "
            " clock_timestamp() - interval '15 minutes', %s::jsonb, 0, clock_timestamp())",
            (
                stale_pilot_run_id,
                tenant_a,
                profile_a,
                admitted.id,
                json.dumps(
                    {
                        "worker_owner_pid": owner_pid,
                        "worker_dispatch_phase": "reserved",
                    }
                ),
            ),
        )
        # Foreign stale queued run (must NOT be touched by pilot reconciliation)
        cur.execute(
            "INSERT INTO crawl_runs "
            "(id, tenant_id, profile_id, discovery_job_id, trigger_type, status, "
            " last_activity_at, summary_json, error_count, created_at) "
            "VALUES (%s, %s, %s, %s, 'manual', 'queued', "
            " clock_timestamp() - interval '15 minutes', %s::jsonb, 0, clock_timestamp())",
            (
                stale_foreign_run_id,
                tenant_b,
                profile_b,
                foreign_job_id,
                json.dumps(
                    {
                        "worker_owner_pid": owner_pid,
                        "worker_dispatch_phase": "reserved",
                    }
                ),
            ),
        )
        # Foreign failed run with open accepted candidate (must NOT be repaired by pilot reconciliation)
        cur.execute(
            "INSERT INTO crawl_runs "
            "(id, tenant_id, profile_id, discovery_job_id, trigger_type, status, "
            " last_activity_at, summary_json, error_count, created_at) "
            "VALUES (%s, %s, %s, %s, 'manual', 'failed', "
            " clock_timestamp() - interval '15 minutes', '{}'::jsonb, 1, clock_timestamp())",
            (failed_foreign_run_id, tenant_b, profile_b, foreign_job_id),
        )
        conn.commit()
    cand_repo = create_candidate_attempt_repository(database_url=migrated_pg_url)
    cand_repo.record_accepted(
        tenant_id=tenant_a,
        run_id=stale_pilot_run_id,
        candidate_key="pilot-cand-1",
        keyword="solar",
    )
    cand_repo.record_accepted(
        tenant_id=tenant_b,
        run_id=failed_foreign_run_id,
        candidate_key="foreign-cand-1",
        keyword="solar",
    )

    run_service = RunService(run_repo, database_url=migrated_pg_url)
    reconciled = run_service.reconcile_missing_workers(owner_pid=owner_pid)
    assert [r.id for r in reconciled] == [stale_pilot_run_id]
    assert (
        run_repo.find_run_by_id_for_tenant(
            tenant_id=tenant_b, run_id=stale_foreign_run_id
        ).status.value
        == "queued"
    )
    assert (
        cand_repo.get_run_candidate_summary(tenant_a, stale_pilot_run_id).accepted == 0
    )
    assert (
        cand_repo.get_run_candidate_summary(tenant_b, failed_foreign_run_id).accepted
        == 1
    )


# ---------------------------------------------------------------------------
# T10 — R1 hardening: inbox startup fence (H8), HTTP 422 validation (M3),
#       principal-attributed denial audit (H10), custody redaction (M2),
#       programmatic policy wiring (M5), redacted repr (L1), SQLite FK parity (M1)
# ---------------------------------------------------------------------------


def test_pilot_http_validation_denial_audit_custody_redaction_inbox_and_programmatic_policy(
    migrated_pg_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import create_engine, event

    from egp_api.executors import crawler_agent_results
    from egp_db.connection import DB_METADATA
    from egp_db.pilot_admission import (
        DiscoveryAdmissionActor,
        PilotAdmissionDeniedError,
    )
    from egp_db.repositories.operator_authority_repo import (
        create_operator_authority_repository,
    )

    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import requeue_failed_discovery_runs as recovery_cli  # noqa: E402

    seeded_a = _seed_tenant_and_profile(
        migrated_pg_url, slug="http-a", keywords=("solar",)
    )
    seeded_b = _seed_tenant_and_profile(
        migrated_pg_url, slug="http-b", keywords=("solar",)
    )
    tenant_a, profile_a = seeded_a["tenant_id"], seeded_a["profile_id"]
    tenant_b = seeded_b["tenant_id"]

    # H8: Inbox main() exits 2 before calling runtime_factory when pilot mode is active
    monkeypatch.setenv("EGP_PILOT_EXPOSURE_MODE", "shared_operator_only")
    monkeypatch.setenv("EGP_PILOT_ALLOWED_TENANT_IDS", tenant_a)
    factory_called = False

    def _boom_factory(*_args, **_kwargs):
        nonlocal factory_called
        factory_called = True
        raise AssertionError("runtime_factory must not be invoked in pilot mode")

    assert crawler_agent_results.main(["--once"], runtime_factory=_boom_factory) == 2
    assert factory_called is False

    op_repo = create_operator_authority_repository(database_url=migrated_pg_url)
    op = op_repo.provision_operator(
        tenant_id=tenant_a,
        operator_name="audit-op",
        scopes=("pilot_admission", "pilot_custody_read"),
        ttl_seconds=3600,
        issued_by="ops",
        issued_reason="T10 audit test",
    )

    # L1: Raw operator tokens are redacted from dataclass repr
    actor = DiscoveryAdmissionActor(
        producer="operator_admission", operator_token=op.raw_token
    )
    assert op.raw_token not in repr(actor)
    assert op.raw_token not in repr(op)

    app = _make_pilot_app(
        tmp_path, database_url=migrated_pg_url, allowed_tenant_id=tenant_a
    )
    with TestClient(app, raise_server_exceptions=True) as client:
        # M3: Malformed profile_id and blank keyword return structured 422 (never 500)
        r_bad_uuid = client.post(
            "/v1/operator/pilot/admissions",
            headers={"X-EGP-Operator-Token": op.raw_token},
            json={
                "tenant_id": tenant_a,
                "profile_id": "not-a-uuid",
                "keyword": "solar",
            },
        )
        assert r_bad_uuid.status_code == 422

        r_blank_kw = client.post(
            "/v1/operator/pilot/admissions",
            headers={"X-EGP-Operator-Token": op.raw_token},
            json={
                "tenant_id": tenant_a,
                "profile_id": profile_a,
                "keyword": "   ",
            },
        )
        assert r_blank_kw.status_code == 422

        # H10: Foreign target tenant -> 403, attributed to op.principal.id in tenant_a ONLY
        r_foreign = client.post(
            "/v1/operator/pilot/admissions",
            headers={"X-EGP-Operator-Token": op.raw_token},
            json={
                "tenant_id": tenant_b,
                "profile_id": profile_a,
                "keyword": "solar",
            },
        )
        assert r_foreign.status_code == 403
        assert r_foreign.json()["code"] == "pilot_tenant_not_allowlisted"

        # H10: Missing profile -> 404, attributed to op.principal.id in tenant_a
        r_missing_prof = client.post(
            "/v1/operator/pilot/admissions",
            headers={"X-EGP-Operator-Token": op.raw_token},
            json={
                "tenant_id": tenant_a,
                "profile_id": str(uuid4()),
                "keyword": "solar",
            },
        )
        assert r_missing_prof.status_code == 404
        assert r_missing_prof.json()["code"] == "pilot_profile_not_found"

        # H10: Unknown token -> 401 and zero audit pollution in tenant_b
        r_unknown = client.post(
            "/v1/operator/pilot/admissions",
            headers={"X-EGP-Operator-Token": "egpop_totally_unknown_token_value"},
            json={
                "tenant_id": tenant_b,
                "profile_id": profile_a,
                "keyword": "solar",
            },
        )
        assert r_unknown.status_code == 401

        assert (
            _count_rows(
                migrated_pg_url,
                "operator_authority_audit_events",
                f"tenant_id = '{tenant_b}'",
            )
            == 0
        )
        events_a = op_repo.list_audit_events(tenant_id=tenant_a, limit=50)
        denied_reasons = {
            (e.reason_code, e.operator_principal_id)
            for e in events_a
            if e.action == "admission_denied"
        }
        assert ("pilot_tenant_not_allowlisted", op.principal.id) in denied_reasons
        assert ("pilot_profile_not_found", op.principal.id) in denied_reasons

        # H10: Recovery CLI denial on foreign tenant, duplicate run IDs, unadmitted
        # source run, and changed plan each record EXACTLY ONE principal-attributed audit
        def _count_rec_denials(reason_code: str) -> int:
            return sum(
                1
                for e in op_repo.list_audit_events(tenant_id=tenant_a, limit=200)
                if e.action == "admission_denied"
                and e.operator_principal_id == op.principal.id
                and (e.metadata_json or {}).get("producer") == "operator_recovery"
                and e.reason_code == reason_code
            )

        c_foreign_before = _count_rec_denials("pilot_tenant_not_allowlisted")
        with pytest.raises(PilotAdmissionDeniedError):
            recovery_cli.build_recovery_plan(
                database_url=migrated_pg_url,
                tenant_id=tenant_b,
                run_ids=[str(uuid4())],
                expected_count=1,
                operator_token=op.raw_token,
            )
        assert (
            _count_rec_denials("pilot_tenant_not_allowlisted") == c_foreign_before + 1
        )

        c_val_before = _count_rec_denials("pilot_recovery_validation_denied")
        dup_id = str(uuid4())
        with pytest.raises(recovery_cli.RecoveryValidationError, match="unique"):
            recovery_cli.build_recovery_plan(
                database_url=migrated_pg_url,
                tenant_id=tenant_a,
                run_ids=[dup_id, dup_id],
                expected_count=1,
                operator_token=op.raw_token,
            )
        assert (
            _count_rec_denials("pilot_recovery_validation_denied") == c_val_before + 1
        )

        with pytest.raises(recovery_cli.RecoveryValidationError, match="not found"):
            recovery_cli.build_recovery_plan(
                database_url=migrated_pg_url,
                tenant_id=tenant_a,
                run_ids=[str(uuid4())],
                expected_count=1,
                operator_token=op.raw_token,
            )
        assert (
            _count_rec_denials("pilot_recovery_validation_denied") == c_val_before + 2
        )
        # Seed an admitted failed run, build plan, tamper idempotency_key -> changed-plan denial audited
        job_repo_t10 = create_discovery_job_repository(database_url=migrated_pg_url)
        run_repo_t10 = create_run_repository(database_url=migrated_pg_url)
        adm_job_t10 = job_repo_t10.create_discovery_job(
            tenant_id=tenant_a,
            profile_id=profile_a,
            profile_type="tor",
            keyword="solar",
            trigger_type="manual",
            admission_actor=DiscoveryAdmissionActor(
                producer="operator_admission",
                operator_token=op.raw_token,
            ),
        )
        claimed_t10 = job_repo_t10.claim_pending_discovery_jobs(
            limit=1, lease_seconds=60.0
        )
        run_t10 = run_repo_t10.create_run(
            tenant_id=tenant_a,
            profile_id=profile_a,
            discovery_job_id=adm_job_t10.id,
            discovery_job_claim_token=claimed_t10[0].claim_token,
            trigger_type="manual",
        )
        run_repo_t10.create_task(
            run_id=run_t10.id, task_type="discover", keyword="solar"
        )
        run_repo_t10.mark_run_started(run_t10.id)
        run_repo_t10.mark_run_finished(run_t10.id, status="failed", error_count=1)
        job_repo_t10.record_discovery_job_attempt(
            tenant_id=tenant_a,
            job_id=adm_job_t10.id,
            claim_token=claimed_t10[0].claim_token,
            job_status="failed",
            last_error="simulated failure",
        )
        good_plan = recovery_cli.build_recovery_plan(
            database_url=migrated_pg_url,
            tenant_id=tenant_a,
            run_ids=[run_t10.id],
            expected_count=1,
            operator_token=op.raw_token,
            required_scope="pilot_admission",
        )
        tampered_plan = recovery_cli.RecoveryPlan(
            tenant_id=good_plan.tenant_id,
            expected_count=good_plan.expected_count,
            idempotency_key="tampered-key",
            sources=good_plan.sources,
            jobs=good_plan.jobs,
            conflicts=good_plan.conflicts,
        )
        c_changed_before = _count_rec_denials("pilot_recovery_plan_changed")
        with pytest.raises(recovery_cli.RecoveryValidationError, match="changed"):
            recovery_cli.execute_recovery_plan(
                database_url=migrated_pg_url,
                plan=tampered_plan,
                operator_token=op.raw_token,
            )
        assert _count_rec_denials("pilot_recovery_plan_changed") == c_changed_before + 1

        # M2: Custody endpoint redacts non-allowlisted audit metadata keys
        op_repo.record_audit_event(
            tenant_id=tenant_a,
            operator_principal_id=op.principal.id,
            action="admission_denied",
            outcome="denied",
            actor_label=op.principal.operator_name,
            reason_code="pilot_inflight_cap_reached",
            metadata_json={
                "producer": "operator_admission",
                "secret_leak": "DO_NOT_EXPOSE",
            },
        )
        r_custody = client.get(
            "/v1/operator/pilot/custody",
            headers={"X-EGP-Operator-Token": op.raw_token},
        )
        assert r_custody.status_code == 200
        body = r_custody.json()
        assert body["inflight_job_count"] == 0
        assert "DO_NOT_EXPOSE" not in json.dumps(body)
        assert any(
            (e.get("metadata_json") or {}).get("producer") == "operator_admission"
            for e in body["recent_audit_events"]
        )

    # M5: Programmatic pilot startup with env UNSET still enforces run_repository.create_run
    monkeypatch.delenv("EGP_PILOT_EXPOSURE_MODE", raising=False)
    monkeypatch.delenv("EGP_PILOT_ALLOWED_TENANT_IDS", raising=False)
    prog_app = _make_pilot_app(
        tmp_path / "prog", database_url=migrated_pg_url, allowed_tenant_id=tenant_a
    )
    with pytest.raises(PilotAdmissionDeniedError) as exc_prog_run:
        prog_app.state.run_repository.create_run(
            tenant_id=tenant_a,
            trigger_type="manual",
        )
    assert exc_prog_run.value.code == "pilot_claim_context_required"

    # M1: SQLite metadata creates cleanly with PRAGMA foreign_keys=ON (composite parent key present)
    sqlite_engine = create_engine("sqlite:///:memory:")

    @event.listens_for(sqlite_engine, "connect")
    def _enable_sqlite_fks(dbapi_conn, _conn_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    DB_METADATA.create_all(sqlite_engine)
    sqlite_engine.dispose()
