"""U8e acceptance tests: the HTTPS agent client.

The client is the seam that lets the Mac crawler stop being a database client, so
two properties are structural rather than cosmetic:

* it must reach the control plane over **HTTPS only** — the internal worker token
  is a bearer credential with authority over every tenant's queue, so sending it
  in clear text hands that authority to anyone on the path; and
* it must **never import a database driver**, because U9 removes the Mac's DB and
  storage credentials on exactly that basis.

The round-trip test drives the real FastAPI app over httpx's ASGI transport against
a real PostgreSQL cluster — no mocked HTTP, no mocked repository. What it does not
prove is TLS itself, which is why the scheme check is asserted separately.
"""

from __future__ import annotations

import ast
from pathlib import Path
from uuid import uuid4

from psycopg import connect
import pytest

from tests.support.jwt_factory import TEST_JWT_AUDIENCE, TEST_JWT_ISSUER


REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = REPO_ROOT / "packages/db/src/migrations"
AGENT_CLIENT_PATH = REPO_ROOT / "apps/worker/src/egp_worker/agent_client.py"
WORKER_TOKEN = "u8e-internal-worker-token"


@pytest.fixture(scope="module")
def migrated_database_url() -> str:
    from egp_db.dev_postgres import TempPostgresCluster, postgres_binaries_available

    if not postgres_binaries_available():
        pytest.skip("PostgreSQL binaries are required for the U8e client tests")

    from egp_db.migration_runner import apply_migrations

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_u8e_client")
        database_url = cluster.database_url("egp_u8e_client")
        apply_migrations(database_url=database_url, migrations_dir=MIGRATIONS_DIR)
        yield database_url


@pytest.fixture(autouse=True)
def _isolate(migrated_database_url: str):
    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM tenants")
        connection.commit()
    yield


def _app_client(migrated_database_url: str, tmp_path: Path, *, protocol: str):
    from fastapi.testclient import TestClient

    from egp_api.main import create_app

    return TestClient(
        create_app(
            artifact_root=tmp_path,
            database_url=migrated_database_url,
            auth_required=True,
            jwt_secret="u8e-user-jwt-secret-at-least-32-bytes-long",
            jwt_issuer=TEST_JWT_ISSUER,
            jwt_audience=TEST_JWT_AUDIENCE,
            internal_worker_token=WORKER_TOKEN,
            background_runtime_mode="external",
            crawler_agent_protocol=protocol,
        )
    )


def _agent_client(transport, *, token: str = WORKER_TOKEN):
    from egp_worker.agent_client import CrawlerAgentApiClient

    return CrawlerAgentApiClient(
        base_url="http://testserver",
        worker_token=token,
        client=transport,
        # Loopback ASGI transport only; production construction refuses non-HTTPS.
        require_https=False,
    )


def _seed_claimed_job(database_url: str, *, backend: str) -> tuple[str, str, str, str]:
    tenant_id, profile_id, job_id = str(uuid4()), str(uuid4()), str(uuid4())
    claim_token = str(uuid4())
    with connect(database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO tenants (id, name, slug) VALUES (%s, 'U8e', %s)",
                (tenant_id, f"t-{tenant_id[:8]}"),
            )
            cursor.execute(
                "INSERT INTO crawl_profiles (id, tenant_id, name, execution_backend) "
                "VALUES (%s, %s, 'p', %s)",
                (profile_id, tenant_id, backend),
            )
            cursor.execute(
                """
                INSERT INTO discovery_jobs
                    (id, tenant_id, profile_id, profile_type, keyword,
                     next_attempt_at, execution_backend, job_status,
                     claim_token, lease_expires_at, processing_started_at)
                VALUES (%s, %s, %s, 'custom', 'ครุภัณฑ์',
                        NOW() - INTERVAL '1 minute', %s, 'pending',
                        %s, NOW() + INTERVAL '10 minutes', NOW())
                """,
                (job_id, tenant_id, profile_id, backend, claim_token),
            )
        connection.commit()
    return tenant_id, profile_id, job_id, claim_token


def _make_claim(
    *,
    tenant_id: str,
    profile_id: str,
    job_id: str,
    claim_token: str,
):
    from egp_shared_types.crawler_agent import AgentClaim

    return AgentClaim(
        contract_version="v1",
        job_id=job_id,
        tenant_id=tenant_id,
        profile_id=profile_id,
        profile_type="custom",
        keyword="ครุภัณฑ์",
        trigger_type="manual",
        live=True,
        recrawl_request_id=None,
        claim_token=claim_token,
        lease_expires_at="2099-01-01T00:00:00+00:00",
        attempt_count=0,
    )


# ----------------------------------------------------------------------
# structural guarantees
# ----------------------------------------------------------------------


def test_the_agent_client_never_reaches_a_database() -> None:
    """U9 removes the Mac's DB and storage credentials on the strength of this.

    An AST scan rather than a comment, because the guarantee is the point of the
    module and a stray convenience import would silently undo it.
    """

    tree = ast.parse(AGENT_CLIENT_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)

    forbidden = {"egp_db", "sqlalchemy", "psycopg", "psycopg2", "asyncpg"}
    offenders = {
        name
        for name in imported
        if any(name == bad or name.startswith(f"{bad}.") for bad in forbidden)
    }
    assert not offenders, f"agent client must not import a database driver: {offenders}"


def test_the_agent_client_refuses_a_plaintext_base_url() -> None:
    """The worker token has authority over every tenant's queue; sending it in
    clear text hands that authority to anyone on the path."""

    from egp_worker.agent_client import CrawlerAgentApiClient

    with pytest.raises(ValueError, match="https"):
        CrawlerAgentApiClient(base_url="http://api.example.invalid", worker_token="t")
    # And the https form is accepted, so the check is not simply always-raise.
    CrawlerAgentApiClient(base_url="https://api.example.invalid", worker_token="t")


# ----------------------------------------------------------------------
# failure-mode discrimination
# ----------------------------------------------------------------------


def test_a_disabled_protocol_is_distinguished_from_an_auth_failure(
    migrated_database_url: str, tmp_path: Path
) -> None:
    """An agent that cannot tell these apart will either hammer a switched-off
    endpoint forever or abandon work over a fixable credential problem. Under
    PR-1F, primary is refused at startup, off disables all three routes, and
    shadow disables claim and renew while preserving auth precedence."""

    from egp_worker.agent_client import AgentAuthError, AgentProtocolDisabledError

    with pytest.raises(RuntimeError):
        _app_client(migrated_database_url, tmp_path, protocol="primary")

    tenant_id, profile_id, job_id, claim_token = _seed_claimed_job(
        migrated_database_url, backend="legacy"
    )
    claim = _make_claim(
        tenant_id=tenant_id,
        profile_id=profile_id,
        job_id=job_id,
        claim_token=claim_token,
    )
    envelope = {"kind": "discovery", "payload": {"projects": []}}

    with _app_client(migrated_database_url, tmp_path, protocol="off") as transport:
        with pytest.raises(AgentProtocolDisabledError):
            _agent_client(transport).claim(agent_id="canary")
        with pytest.raises(AgentProtocolDisabledError):
            _agent_client(transport).renew(claim=claim)
        with pytest.raises(AgentProtocolDisabledError):
            _agent_client(transport).submit_result(
                claim=claim, idempotency_key="off-submit", envelope=envelope
            )
        with pytest.raises(AgentAuthError):
            _agent_client(transport, token="wrong-token").claim(agent_id="canary")

    with _app_client(migrated_database_url, tmp_path, protocol="shadow") as transport:
        with pytest.raises(AgentProtocolDisabledError):
            _agent_client(transport).claim(agent_id="canary")
        with pytest.raises(AgentProtocolDisabledError):
            _agent_client(transport).renew(claim=claim)
        with pytest.raises(AgentAuthError):
            _agent_client(transport, token="wrong-token").claim(agent_id="canary")
        with pytest.raises(AgentAuthError):
            _agent_client(transport, token="wrong-token").submit_result(
                claim=claim, idempotency_key="bad-auth", envelope=envelope
            )


def test_a_transport_failure_is_retryable_and_typed(
    migrated_database_url: str, tmp_path: Path
) -> None:
    """The raising transport is a double injected to make an otherwise unreachable
    network fault reachable."""

    from egp_worker.agent_client import AgentTransportError

    class _Unreachable:
        def post(self, *args, **kwargs):
            raise OSError("connection refused")

    with pytest.raises(AgentTransportError):
        _agent_client(_Unreachable()).claim(agent_id="canary")


# ----------------------------------------------------------------------
# the retained shadow round trip & transport unit check
# ----------------------------------------------------------------------


def test_shadow_submit_result_round_trip_over_http(
    migrated_database_url: str, tmp_path: Path
) -> None:
    from egp_worker.agent_client import AgentClaimRejectedError

    tenant_id, profile_id, job_id, claim_token = _seed_claimed_job(
        migrated_database_url, backend="legacy"
    )
    claim = _make_claim(
        tenant_id=tenant_id,
        profile_id=profile_id,
        job_id=job_id,
        claim_token=claim_token,
    )

    with _app_client(migrated_database_url, tmp_path, protocol="shadow") as transport:
        client = _agent_client(transport)

        envelope = {"kind": "discovery", "payload": {"projects": []}}
        accepted = client.submit_result(
            claim=claim, idempotency_key="shadow-round-trip", envelope=envelope
        )
        assert not accepted.replayed

        replay = client.submit_result(
            claim=claim, idempotency_key="shadow-round-trip", envelope=envelope
        )
        assert replay.replayed
        assert replay.result_id == accepted.result_id

        with pytest.raises(AgentClaimRejectedError):
            client.submit_result(
                claim=claim,
                idempotency_key="shadow-round-trip",
                envelope={
                    "kind": "discovery",
                    "payload": {"projects": [{"project_name": "conflict"}]},
                },
            )


def test_claim_returns_none_on_204_response() -> None:
    """Transport unit control: a 204 response decodes to None rather than raising."""

    class _Empty204:
        status_code = 204

    class _EmptyTransport:
        def post(self, *args, **kwargs):
            return _Empty204()

    assert _agent_client(_EmptyTransport()).claim(agent_id="canary") is None


def test_a_stale_or_agent_backed_claim_is_reported_as_rejected_not_transport_fault(
    migrated_database_url: str, tmp_path: Path
) -> None:
    """Stale or wrong-backend shadow submission returns 409 -> AgentClaimRejectedError,
    never a retryable transport fault."""

    from egp_worker.agent_client import AgentClaimRejectedError

    agent_tenant, agent_profile, agent_job, agent_token = _seed_claimed_job(
        migrated_database_url, backend="agent"
    )
    bogus = _make_claim(
        tenant_id=agent_tenant,
        profile_id=agent_profile,
        job_id=str(uuid4()),
        claim_token=str(uuid4()),
    )
    agent_claim = _make_claim(
        tenant_id=agent_tenant,
        profile_id=agent_profile,
        job_id=agent_job,
        claim_token=agent_token,
    )
    envelope = {"kind": "discovery", "payload": {"projects": []}}

    with _app_client(migrated_database_url, tmp_path, protocol="shadow") as transport:
        client = _agent_client(transport)
        with pytest.raises(AgentClaimRejectedError):
            client.submit_result(
                claim=bogus, idempotency_key="bogus-shadow", envelope=envelope
            )
        with pytest.raises(AgentClaimRejectedError):
            client.submit_result(
                claim=agent_claim,
                idempotency_key="agent-backend-shadow",
                envelope=envelope,
            )
