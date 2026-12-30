"""PR-1F / U7b endpoints: V1 primary containment and retained shadow observation.

The existing auth matrix in `tests/phase1/test_internal_worker_auth.py` accepts any
allow-listed status and already treats 404 as a valid authenticated result. This
module proves both halves of PR-1F containment against real PostgreSQL 15:

* ``primary`` is rejected as unsafe configuration across config, app startup,
  direct service construction, and inbox runtime startup;
* ``off`` rejects ``/claim``, ``/renew``, and ``/result`` (404) and ``shadow``
  rejects ``/claim`` and ``/renew`` (404) *before* JSON decoding or model
  validation, while preserving worker-token auth precedence (503/401/403);
* ``shadow`` accepts only live ``legacy``-backed job observations on ``/result``
  (201), preserves every ``discovery_jobs`` column untouched, replays identical
  observations (200) even after lease expiry or terminalization, and rejects
  ``agent``-backed, stale, conflicting, or cross-tenant submissions (409).
"""

from __future__ import annotations

import ast
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg import connect
import pytest

from egp_db.dev_postgres import TempPostgresCluster, postgres_binaries_available
from tests.support.app_factory import create_test_app


REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = REPO_ROOT / "packages/db/src/migrations"
WORKER_TOKEN = "u7b-worker-token"
AUTH = {"x-egp-worker-token": WORKER_TOKEN}
RAW_JSON_HEADERS = {"Content-Type": "application/json"}


@pytest.fixture(scope="module")
def migrated_database_url() -> str:
    if not postgres_binaries_available():
        pytest.skip("PostgreSQL binaries are required for the U7b endpoint tests")

    from egp_db.migration_runner import apply_migrations

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_u7b_endpoints")
        database_url = cluster.database_url("egp_u7b_endpoints")
        apply_migrations(database_url=database_url, migrations_dir=MIGRATIONS_DIR)
        yield database_url


@pytest.fixture(autouse=True)
def _isolate(migrated_database_url: str):
    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM tenants")
        connection.commit()
    yield


def _client(
    database_url: str,
    tmp_path: Path,
    *,
    protocol: str,
    internal_worker_token: str | None = WORKER_TOKEN,
) -> TestClient:
    app = create_test_app(
        artifact_root=tmp_path,
        database_url=database_url,
        auth_required=True,
        jwt_secret="u7b-jwt",
        internal_worker_token=internal_worker_token,
        background_runtime_mode="external",
        crawler_agent_protocol=protocol,
        bootstrap_schema=False,
    )
    return TestClient(app)


def _seed_job(
    database_url: str,
    *,
    job_backend: str = "legacy",
    profile_backend: str | None = None,
    claimed: bool = False,
    expired: bool = False,
    job_status: str = "pending",
) -> tuple[str, str, str, str | None]:
    tenant_id, profile_id, job_id = str(uuid4()), str(uuid4()), str(uuid4())
    claim_token = str(uuid4()) if claimed else None
    resolved_profile_backend = profile_backend or job_backend
    lease_sql = (
        "NOW() - INTERVAL '1 minute'"
        if expired
        else ("NOW() + INTERVAL '10 minutes'" if claimed else "NULL")
    )
    started_sql = "NOW()" if claimed else "NULL"
    with connect(database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO tenants (id, name, slug) VALUES (%s, 'U7b', %s)",
                (tenant_id, f"t-{tenant_id[:8]}"),
            )
            cursor.execute(
                "INSERT INTO crawl_profiles (id, tenant_id, name, execution_backend) "
                "VALUES (%s, %s, 'p', %s)",
                (profile_id, tenant_id, resolved_profile_backend),
            )
            cursor.execute(
                f"""
                INSERT INTO discovery_jobs
                    (id, tenant_id, profile_id, profile_type, keyword,
                     next_attempt_at, execution_backend, job_status,
                     claim_token, lease_expires_at, processing_started_at)
                VALUES (%s, %s, %s, 'custom', 'ครุภัณฑ์',
                        NOW() - INTERVAL '1 minute', %s, %s,
                        %s, {lease_sql}, {started_sql})
                """,
                (job_id, tenant_id, profile_id, job_backend, job_status, claim_token),
            )
        connection.commit()
    return tenant_id, profile_id, job_id, claim_token


def _snapshot_jobs(database_url: str) -> list[tuple]:
    with connect(database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, tenant_id, execution_backend, job_status, claim_token,
                       lease_expires_at, lease_heartbeat_at, processing_started_at,
                       attempt_count, updated_at
                FROM discovery_jobs
                ORDER BY id
                """
            )
            return list(cursor.fetchall())


def _inbox_count(database_url: str) -> int:
    with connect(database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM crawler_agent_results")
            return int(cursor.fetchone()[0])


# ---------------------------------------------------------------------------
# T1: primary protocol is rejected everywhere
# ---------------------------------------------------------------------------


def test_primary_protocol_is_rejected_as_unsafe_configuration(
    migrated_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from egp_api.config import get_crawler_agent_protocol
    from egp_api.executors import crawler_agent_results
    from egp_api.services.crawler_agent_service import CrawlerAgentService

    monkeypatch.delenv("EGP_CRAWLER_AGENT_PROTOCOL", raising=False)
    assert get_crawler_agent_protocol(None) == "off"
    assert get_crawler_agent_protocol("") == "off"
    assert get_crawler_agent_protocol("  ") == "off"
    assert get_crawler_agent_protocol("OFF") == "off"
    assert get_crawler_agent_protocol(" shadow ") == "shadow"

    for unsafe in ("primary", " PRIMARY ", "invalid-mode"):
        with pytest.raises(RuntimeError):
            get_crawler_agent_protocol(unsafe)

    with pytest.raises(RuntimeError):
        create_test_app(
            artifact_root=tmp_path,
            database_url=migrated_database_url,
            auth_required=True,
            jwt_secret="u7b-jwt",
            internal_worker_token=WORKER_TOKEN,
            background_runtime_mode="external",
            crawler_agent_protocol="primary",
            bootstrap_schema=False,
        )

    with pytest.raises(RuntimeError):
        CrawlerAgentService(repository=object(), protocol="primary")  # type: ignore[arg-type]

    monkeypatch.setenv("EGP_CRAWLER_AGENT_PROTOCOL", "primary")

    def _must_not_create_engine(*args, **kwargs):
        raise AssertionError(
            "build_crawler_agent_inbox_runtime must validate protocol before creating DB engine"
        )

    monkeypatch.setattr(
        crawler_agent_results, "create_shared_engine", _must_not_create_engine
    )
    with pytest.raises(RuntimeError):
        crawler_agent_results.build_crawler_agent_inbox_runtime(
            database_url=migrated_database_url,
            artifact_root=tmp_path,
        )


# ---------------------------------------------------------------------------
# T2: off mode rejects all endpoints before JSON & model validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "valid_body"),
    [
        ("/internal/worker/agent/v1/claim", {"agent_id": "mac-1"}),
        (
            "/internal/worker/agent/v1/renew",
            {
                "tenant_id": str(uuid4()),
                "job_id": str(uuid4()),
                "claim_token": str(uuid4()),
            },
        ),
        (
            "/internal/worker/agent/v1/result",
            {
                "tenant_id": str(uuid4()),
                "job_id": str(uuid4()),
                "claim_token": str(uuid4()),
                "idempotency_key": "off-delivery",
                "contract_version": "v1",
                "envelope": {"kind": "discovery", "payload": {}},
            },
        ),
    ],
)
def test_off_mode_rejects_all_endpoints_before_json_and_model_validation(
    migrated_database_url: str,
    tmp_path: Path,
    path: str,
    valid_body: dict[str, object],
) -> None:
    _seed_job(migrated_database_url, job_backend="agent", claimed=False)
    _seed_job(migrated_database_url, job_backend="legacy", claimed=True)
    before = _snapshot_jobs(migrated_database_url)

    unconfigured_client = _client(
        migrated_database_url,
        tmp_path,
        protocol="off",
        internal_worker_token=None,
    )
    client = _client(migrated_database_url, tmp_path, protocol="off")

    payload_variants = [
        {"json": valid_body},
        {"json": {"totally": "wrong"}},
        {"content": b"{not json", "headers": RAW_JSON_HEADERS},
    ]

    for variant in payload_variants:
        base_headers = dict(variant.get("headers") or {})
        kwargs = {k: v for k, v in variant.items() if k != "headers"}

        assert (
            unconfigured_client.post(path, headers=base_headers, **kwargs).status_code
            == 503
        )
        assert client.post(path, headers=base_headers, **kwargs).status_code == 401
        assert (
            client.post(
                path,
                headers={**base_headers, "x-egp-worker-token": "wrong-token"},
                **kwargs,
            ).status_code
            == 403
        )
        assert (
            client.post(
                path,
                headers={**base_headers, **AUTH},
                **kwargs,
            ).status_code
            == 404
        )

    assert _snapshot_jobs(migrated_database_url) == before
    assert _inbox_count(migrated_database_url) == 0


# ---------------------------------------------------------------------------
# T3: shadow mode rejects /claim and /renew before JSON validation
# ---------------------------------------------------------------------------


def test_shadow_mode_rejects_claim_and_renew_before_json_validation(
    migrated_database_url: str, tmp_path: Path
) -> None:
    _seed_job(migrated_database_url, job_backend="agent", claimed=False)
    agent_tenant, _p1, agent_job_id, agent_token = _seed_job(
        migrated_database_url, job_backend="agent", claimed=True
    )
    legacy_tenant, _p2, legacy_job_id, legacy_token = _seed_job(
        migrated_database_url, job_backend="legacy", claimed=True
    )
    before = _snapshot_jobs(migrated_database_url)

    client = _client(migrated_database_url, tmp_path, protocol="shadow")

    cases = [
        ("/internal/worker/agent/v1/claim", {"agent_id": "mac-1"}),
        (
            "/internal/worker/agent/v1/renew",
            {
                "tenant_id": agent_tenant,
                "job_id": agent_job_id,
                "claim_token": agent_token,
            },
        ),
        (
            "/internal/worker/agent/v1/renew",
            {
                "tenant_id": legacy_tenant,
                "job_id": legacy_job_id,
                "claim_token": legacy_token,
            },
        ),
    ]

    for path, valid_body in cases:
        for variant in (
            {"json": valid_body},
            {"json": {"totally": "wrong"}},
            {"content": b"{not json", "headers": RAW_JSON_HEADERS},
        ):
            base_headers = dict(variant.get("headers") or {})
            kwargs = {k: v for k, v in variant.items() if k != "headers"}

            assert client.post(path, headers=base_headers, **kwargs).status_code == 401
            assert (
                client.post(
                    path,
                    headers={**base_headers, "x-egp-worker-token": "wrong"},
                    **kwargs,
                ).status_code
                == 403
            )
            assert (
                client.post(
                    path,
                    headers={**base_headers, **AUTH},
                    **kwargs,
                ).status_code
                == 404
            )

    assert _snapshot_jobs(migrated_database_url) == before
    assert _inbox_count(migrated_database_url) == 0


# ---------------------------------------------------------------------------
# T4: shadow mode accepts legacy result, replays post-expiry, preserves lease
# ---------------------------------------------------------------------------


def test_shadow_mode_accepts_legacy_result_replays_after_expiry_and_preserves_lease(
    migrated_database_url: str, tmp_path: Path
) -> None:
    tenant_id, _profile_id, job_id, claim_token = _seed_job(
        migrated_database_url, job_backend="legacy", claimed=True
    )
    before = _snapshot_jobs(migrated_database_url)
    client = _client(migrated_database_url, tmp_path, protocol="shadow")

    body = {
        "tenant_id": tenant_id,
        "job_id": job_id,
        "claim_token": claim_token,
        "idempotency_key": "shadow-delivery-1",
        "contract_version": "v1",
        "delivery_mode": "primary",  # caller-supplied mode must be ignored
        "envelope": {"kind": "discovery", "payload": {"projects": []}},
    }

    created = client.post("/internal/worker/agent/v1/result", json=body, headers=AUTH)
    assert created.status_code == 201, created.text
    created_json = created.json()
    assert created_json["replayed"] is False
    assert created_json["inbox_status"] == "pending"

    assert _snapshot_jobs(migrated_database_url) == before
    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT delivery_mode FROM crawler_agent_results WHERE id = %s",
                (created_json["result_id"],),
            )
            assert cursor.fetchone()[0] == "shadow"
            cursor.execute("SELECT COUNT(*) FROM projects")
            assert cursor.fetchone()[0] == 0

    replay = client.post("/internal/worker/agent/v1/result", json=body, headers=AUTH)
    assert replay.status_code == 200, replay.text
    assert replay.json()["replayed"] is True
    assert replay.json()["result_id"] == created_json["result_id"]
    assert replay.json()["received_at"] == created_json["received_at"]

    # Expire lease and terminalize the legacy job: identical replay MUST still succeed.
    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE discovery_jobs
                SET job_status = 'dispatched',
                    lease_expires_at = NOW() - INTERVAL '5 minutes'
                WHERE id = %s
                """,
                (job_id,),
            )
        connection.commit()

    post_terminal_replay = client.post(
        "/internal/worker/agent/v1/result", json=body, headers=AUTH
    )
    assert post_terminal_replay.status_code == 200, post_terminal_replay.text
    assert post_terminal_replay.json()["replayed"] is True
    assert post_terminal_replay.json()["result_id"] == created_json["result_id"]
    assert post_terminal_replay.json()["received_at"] == created_json["received_at"]

    conflicting = dict(body)
    conflicting["envelope"] = {
        "kind": "discovery",
        "payload": {"projects": [{"project_name": "different"}]},
    }
    assert (
        client.post(
            "/internal/worker/agent/v1/result", json=conflicting, headers=AUTH
        ).status_code
        == 409
    )

    bad_version = dict(body)
    bad_version["contract_version"] = "v99"
    assert (
        client.post(
            "/internal/worker/agent/v1/result", json=bad_version, headers=AUTH
        ).status_code
        == 422
    )

    # Enabled /result rejects malformed JSON/models with 422 after auth succeeds.
    assert (
        client.post(
            "/internal/worker/agent/v1/result",
            json={"totally": "wrong"},
            headers=AUTH,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/internal/worker/agent/v1/result",
            content=b"{not json",
            headers={**RAW_JSON_HEADERS, **AUTH},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/internal/worker/agent/v1/result",
            content=b"{not json",
            headers=RAW_JSON_HEADERS,
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/internal/worker/agent/v1/result",
            content=b"{not json",
            headers={**RAW_JSON_HEADERS, "x-egp-worker-token": "wrong"},
        ).status_code
        == 403
    )


# ---------------------------------------------------------------------------
# T5: job backend authoritativeness & stale / cross-tenant rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("job_backend", "profile_backend", "expected_status"),
    [
        ("legacy", "legacy", 201),
        ("legacy", "agent", 201),
        ("agent", "legacy", 409),
        ("agent", "agent", 409),
    ],
)
def test_shadow_mode_enforces_job_backend_authoritativeness(
    migrated_database_url: str,
    tmp_path: Path,
    job_backend: str,
    profile_backend: str,
    expected_status: int,
) -> None:
    tenant_id, _profile_id, job_id, claim_token = _seed_job(
        migrated_database_url,
        job_backend=job_backend,
        profile_backend=profile_backend,
        claimed=True,
    )
    client = _client(migrated_database_url, tmp_path, protocol="shadow")

    response = client.post(
        "/internal/worker/agent/v1/result",
        json={
            "tenant_id": tenant_id,
            "job_id": job_id,
            "claim_token": claim_token,
            "idempotency_key": f"matrix-{job_backend}-{profile_backend}",
            "contract_version": "v1",
            "envelope": {"kind": "discovery", "payload": {"projects": []}},
        },
        headers=AUTH,
    )

    assert response.status_code == expected_status, response.text
    assert _inbox_count(migrated_database_url) == (1 if expected_status == 201 else 0)


def test_shadow_mode_rejects_stale_dispatched_wrong_token_and_cross_tenant(
    migrated_database_url: str, tmp_path: Path
) -> None:
    client = _client(migrated_database_url, tmp_path, protocol="shadow")

    expired_tenant, _, expired_job, expired_token = _seed_job(
        migrated_database_url, job_backend="legacy", claimed=True, expired=True
    )
    dispatched_tenant, _, dispatched_job, dispatched_token = _seed_job(
        migrated_database_url,
        job_backend="legacy",
        claimed=True,
        job_status="dispatched",
    )
    live_tenant, _, live_job, live_token = _seed_job(
        migrated_database_url, job_backend="legacy", claimed=True
    )
    other_tenant, _, _, _ = _seed_job(
        migrated_database_url, job_backend="legacy", claimed=True
    )

    negative_bodies = [
        {
            "tenant_id": expired_tenant,
            "job_id": expired_job,
            "claim_token": expired_token,
            "idempotency_key": "neg-expired",
            "contract_version": "v1",
            "envelope": {"kind": "discovery", "payload": {}},
        },
        {
            "tenant_id": dispatched_tenant,
            "job_id": dispatched_job,
            "claim_token": dispatched_token,
            "idempotency_key": "neg-dispatched",
            "contract_version": "v1",
            "envelope": {"kind": "discovery", "payload": {}},
        },
        {
            "tenant_id": live_tenant,
            "job_id": live_job,
            "claim_token": str(uuid4()),
            "idempotency_key": "neg-wrong-token",
            "contract_version": "v1",
            "envelope": {"kind": "discovery", "payload": {}},
        },
        {
            "tenant_id": other_tenant,
            "job_id": live_job,
            "claim_token": live_token,
            "idempotency_key": "neg-cross-tenant-fresh",
            "contract_version": "v1",
            "envelope": {"kind": "discovery", "payload": {}},
        },
    ]

    for payload in negative_bodies:
        resp = client.post(
            "/internal/worker/agent/v1/result", json=payload, headers=AUTH
        )
        assert resp.status_code == 409, f"expected 409 for {payload['idempotency_key']}"

    assert _inbox_count(migrated_database_url) == 0

    # Accept tenant A's observation, then ensure tenant B cannot replay it.
    accepted_body = {
        "tenant_id": live_tenant,
        "job_id": live_job,
        "claim_token": live_token,
        "idempotency_key": "tenant-a-shadow",
        "contract_version": "v1",
        "envelope": {"kind": "discovery", "payload": {"projects": []}},
    }
    assert (
        client.post(
            "/internal/worker/agent/v1/result", json=accepted_body, headers=AUTH
        ).status_code
        == 201
    )

    cross_tenant_replay = dict(accepted_body)
    cross_tenant_replay["tenant_id"] = other_tenant
    assert (
        client.post(
            "/internal/worker/agent/v1/result", json=cross_tenant_replay, headers=AUTH
        ).status_code
        == 409
    )
    assert _inbox_count(migrated_database_url) == 1


# ---------------------------------------------------------------------------
# T16: AST production caller-inventory containment check
# ---------------------------------------------------------------------------


def test_no_production_caller_bypasses_crawler_agent_service() -> None:
    """No production code outside CrawlerAgentService may call repo claim/renew/result,
    and CrawlerAgentService itself must never invoke claim_agent_job, renew_agent_claim,
    or emit primary delivery mode."""

    forbidden_methods = {
        "claim_agent_job",
        "renew_agent_claim",
        "record_result_envelope",
    }
    service_forbidden_methods = {
        "claim_agent_job",
        "renew_agent_claim",
    }
    service_path = (
        REPO_ROOT / "apps/api/src/egp_api/services/crawler_agent_service.py"
    ).resolve()

    def _forbidden_call_name(node: ast.Call, banned: set[str]) -> str | None:
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in banned:
            return func.attr
        if isinstance(func, ast.Name) and func.id in banned:
            return func.id
        if (
            isinstance(func, ast.Name)
            and func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
            and node.args[1].value in banned
        ):
            return f"getattr(..., {node.args[1].value!r})"
        return None

    violations: list[str] = []
    for root_name in ("apps", "packages", "scripts"):
        for py_path in sorted((REPO_ROOT / root_name).rglob("*.py")):
            resolved = py_path.resolve()
            banned = (
                service_forbidden_methods
                if resolved == service_path
                else forbidden_methods
            )
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    hit = _forbidden_call_name(node, banned)
                    if hit is not None:
                        violations.append(
                            f"{py_path.relative_to(REPO_ROOT)}:{node.lineno} calls {hit}"
                        )

    assert not violations, (
        "Production caller bypasses CrawlerAgentService containment boundary:\n"
        + "\n".join(violations)
    )

    service_source = service_path.read_text(encoding="utf-8")
    service_tree = ast.parse(service_source, filename=str(service_path))
    for node in ast.walk(service_tree):
        if isinstance(node, ast.Attribute) and node.attr == "PRIMARY":
            raise AssertionError(
                f"crawler_agent_service.py:{node.lineno} must not reference PRIMARY"
            )
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value.strip().lower() == "primary"
        ):
            raise AssertionError(
                f"crawler_agent_service.py:{node.lineno} must not embed literal 'primary'"
            )
