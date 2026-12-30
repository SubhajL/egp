"""U8c acceptance tests: shadow dual-report and parity comparison.

Shadow mode observes a real crawl without disturbing it. The Mac executes an
ordinary **legacy** discovery job and, while still holding that job's claim,
additionally reports the agent result envelope it *would* have sent. That envelope
is recorded and compared against what the legacy path durably wrote for the same
run. One crawl, two reports, no extra load on e-GP.

The load-bearing property is negative: **the shadow report must not consume the
legacy claim.** The naive implementation reuses the primary path, which transitions
the job to `result_received` and clears its lease — actively breaking the crawl it
was meant to observe. `test_shadow_result_does_not_consume_the_legacy_claim` is the
gate on that.

Real PostgreSQL throughout: the acceptance guard takes a row lock, which SQLite
cannot model.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from psycopg import connect
from psycopg.errors import CheckViolation
import pytest

from egp_shared_types.enums import AgentDeliveryMode


REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = REPO_ROOT / "packages/db/src/migrations"

DISCOVERABLE_STATUS = "ประกาศเชิญชวน"


@pytest.fixture(scope="module")
def migrated_database_url() -> str:
    from egp_db.dev_postgres import TempPostgresCluster, postgres_binaries_available

    if not postgres_binaries_available():
        pytest.skip("PostgreSQL binaries are required for the U8c shadow tests")

    from egp_db.migration_runner import apply_migrations

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_u8c_shadow")
        database_url = cluster.database_url("egp_u8c_shadow")
        apply_migrations(database_url=database_url, migrations_dir=MIGRATIONS_DIR)
        yield database_url


@pytest.fixture(autouse=True)
def _isolate(migrated_database_url: str):
    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM tenants")
        connection.commit()
    yield


@pytest.fixture
def repository(migrated_database_url: str):
    from egp_db.repositories.crawler_agent_repo import create_crawler_agent_repository

    return create_crawler_agent_repository(database_url=migrated_database_url)


def _now() -> datetime:
    return datetime.now(UTC)


def _seed_legacy_claim(database_url: str) -> tuple[str, str, str]:
    """Seed a LEGACY job that is claimed and running. Returns (tenant, job, token)."""

    tenant_id, profile_id, job_id = str(uuid4()), str(uuid4()), str(uuid4())
    claim_token = str(uuid4())
    with connect(database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO tenants (id, name, slug) VALUES (%s, 'U8c', %s)",
                (tenant_id, f"t-{tenant_id[:8]}"),
            )
            cursor.execute(
                "INSERT INTO crawl_profiles (id, tenant_id, name) VALUES (%s, %s, 'p')",
                (profile_id, tenant_id),
            )
            cursor.execute(
                """
                INSERT INTO discovery_jobs
                    (id, tenant_id, profile_id, profile_type, keyword,
                     next_attempt_at, execution_backend, job_status,
                     claim_token, lease_expires_at, processing_started_at)
                VALUES (%s, %s, %s, 'custom', 'ครุภัณฑ์', NOW(), 'legacy', 'pending',
                        %s, NOW() + INTERVAL '10 minutes', NOW())
                """,
                (job_id, tenant_id, profile_id, claim_token),
            )
        connection.commit()
    return tenant_id, job_id, claim_token


def _seed_run_with_projects(
    database_url: str, *, tenant_id: str, project_names: list[str]
) -> tuple[str, list[dict]]:
    """Create a crawl run whose discover tasks durably recorded `project_names`.

    Mirrors what the discovery workflow writes: one succeeded `discover` task per
    project, with the project id in `result_json` (the `project_id` COLUMN is not
    populated by `mark_task_finished`, which is why the oracle reads the json).
    """

    from egp_crawler_core.canonical_id import generate_canonical_id

    run_id = str(uuid4())
    entries: list[dict] = []
    with connect(database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO crawl_runs (id, tenant_id, trigger_type, status, started_at)
                VALUES (%s, %s, 'manual', 'succeeded', NOW())
                """,
                (run_id, tenant_id),
            )
            for name in project_names:
                project_id = str(uuid4())
                canonical = generate_canonical_id(
                    project_number=None,
                    organization_name="กรมตัวอย่าง",
                    project_name=name,
                    proposal_submission_date=None,
                    budget_amount=None,
                )
                cursor.execute(
                    """
                    INSERT INTO projects
                        (id, tenant_id, canonical_project_id, project_name,
                         organization_name, project_state, first_seen_at,
                         last_seen_at, last_changed_at)
                    VALUES (%s, %s, %s, %s, 'กรมตัวอย่าง', 'discovered',
                            NOW(), NOW(), NOW())
                    """,
                    (project_id, tenant_id, canonical, name),
                )
                cursor.execute(
                    """
                    INSERT INTO crawl_tasks
                        (id, run_id, task_type, status, result_json)
                    VALUES (%s, %s, 'discover', 'succeeded', %s)
                    """,
                    (str(uuid4()), run_id, f'{{"project_id": "{project_id}"}}'),
                )
                entries.append(
                    {
                        "run_id": run_id,
                        "keyword": "ครุภัณฑ์",
                        "project_name": name,
                        "organization_name": "กรมตัวอย่าง",
                        "source_status_text": DISCOVERABLE_STATUS,
                    }
                )
        connection.commit()
    return run_id, entries


def _job_row(database_url: str, job_id: str) -> dict:
    with connect(database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT job_status, claim_token, lease_expires_at, "
                "processing_started_at, attempt_count "
                "FROM discovery_jobs WHERE id = %s",
                (job_id,),
            )
            row = cursor.fetchone()
    return {
        "job_status": row[0],
        "claim_token": str(row[1]) if row[1] else None,
        "lease_expires_at": row[2],
        "processing_started_at": row[3],
        "attempt_count": row[4],
    }


# ----------------------------------------------------------------------
# migration 036
# ----------------------------------------------------------------------


def test_migration_036_defaults_existing_rows_to_primary(
    migrated_database_url: str, repository
) -> None:
    """Rows accepted by the U7b contract only ever applied, so the default must
    preserve that meaning rather than silently reclassify history as shadow."""

    tenant_id, job_id, claim_token = _seed_legacy_claim(migrated_database_url)
    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO crawler_agent_results
                    (id, tenant_id, job_id, claim_token, contract_version,
                     idempotency_key, envelope, envelope_sha256, inbox_status,
                     next_attempt_at, received_at, updated_at)
                VALUES (%s, %s, %s, %s, 'v1', 'k', '{}'::jsonb, 's', 'pending',
                        NOW(), NOW(), NOW())
                """,
                (str(uuid4()), tenant_id, job_id, claim_token),
            )
            cursor.execute("SELECT delivery_mode FROM crawler_agent_results")
            assert cursor.fetchone()[0] == "primary"
        connection.commit()


def test_migration_036_rejects_an_unknown_delivery_mode(
    migrated_database_url: str,
) -> None:
    tenant_id, job_id, claim_token = _seed_legacy_claim(migrated_database_url)
    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            with pytest.raises(CheckViolation):
                cursor.execute(
                    """
                    INSERT INTO crawler_agent_results
                        (id, tenant_id, job_id, claim_token, contract_version,
                         idempotency_key, envelope, envelope_sha256, inbox_status,
                         next_attempt_at, received_at, updated_at, delivery_mode)
                    VALUES (%s, %s, %s, %s, 'v1', 'k', '{}'::jsonb, 's', 'pending',
                            NOW(), NOW(), NOW(), 'telepathy')
                    """,
                    (str(uuid4()), tenant_id, job_id, claim_token),
                )


def test_migration_036_forbids_a_parity_verdict_on_a_primary_row(
    migrated_database_url: str,
) -> None:
    """Primary applies, it does not compare. A row with both would mean the
    processor's delivery-mode branch had gone wrong, so the database refuses it."""

    tenant_id, job_id, claim_token = _seed_legacy_claim(migrated_database_url)
    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            with pytest.raises(CheckViolation):
                cursor.execute(
                    """
                    INSERT INTO crawler_agent_results
                        (id, tenant_id, job_id, claim_token, contract_version,
                         idempotency_key, envelope, envelope_sha256, inbox_status,
                         next_attempt_at, received_at, updated_at,
                         delivery_mode, parity_verdict)
                    VALUES (%s, %s, %s, %s, 'v1', 'k', '{}'::jsonb, 's', 'pending',
                            NOW(), NOW(), NOW(), 'primary', 'match')
                    """,
                    (str(uuid4()), tenant_id, job_id, claim_token),
                )


# ----------------------------------------------------------------------
# the load-bearing property
# ----------------------------------------------------------------------


def test_shadow_result_does_not_consume_the_legacy_claim(
    migrated_database_url: str, repository
) -> None:
    """The gate on the whole slice.

    The naive implementation reuses the primary path, which transitions the job to
    `result_received` and clears its claim and lease — actively breaking the live
    crawl it was supposed to observe. Every job column is snapshotted, not just
    the status.
    """

    tenant_id, job_id, claim_token = _seed_legacy_claim(migrated_database_url)
    before = _job_row(migrated_database_url, job_id)

    submission = repository.record_result_envelope(
        tenant_id=tenant_id,
        job_id=job_id,
        claim_token=claim_token,
        idempotency_key="shadow-1",
        contract_version="v1",
        envelope={"kind": "discovery", "payload": {"projects": []}},
        delivery_mode=AgentDeliveryMode.SHADOW.value,
    )

    assert submission.inbox_status == "pending"
    assert _job_row(migrated_database_url, job_id) == before


def test_shadow_result_is_rejected_when_the_legacy_claim_is_not_live(
    migrated_database_url: str, repository
) -> None:
    """Negative pair for the test above.

    NOTE on non-vacuity: the primary path also rejects an expired lease, so this
    would pass for the wrong reason against the old code. It is made meaningful by
    mutation — removing the shadow guard read makes exactly this test fail — and by
    asserting that NO inbox row is written.
    """

    from egp_db.repositories.crawler_agent_repo import StaleAgentClaimError

    tenant_id, job_id, claim_token = _seed_legacy_claim(migrated_database_url)
    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE discovery_jobs SET lease_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE id = %s",
                (job_id,),
            )
        connection.commit()

    with pytest.raises(StaleAgentClaimError):
        repository.record_result_envelope(
            tenant_id=tenant_id,
            job_id=job_id,
            claim_token=claim_token,
            idempotency_key="shadow-stale",
            contract_version="v1",
            envelope={"kind": "discovery", "payload": {"projects": []}},
            delivery_mode=AgentDeliveryMode.SHADOW.value,
        )

    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM crawler_agent_results")
            assert cursor.fetchone()[0] == 0


def test_the_same_envelope_cannot_be_replayed_under_a_different_mode(
    migrated_database_url: str, repository
) -> None:
    """Identical bytes offered as an observation and as a real write are different
    requests. Replaying one as the other is how a shadow rollout starts applying."""

    from egp_db.repositories.crawler_agent_repo import IdempotencyConflictError

    tenant_id, job_id, claim_token = _seed_legacy_claim(migrated_database_url)
    envelope = {"kind": "discovery", "payload": {"projects": []}}
    repository.record_result_envelope(
        tenant_id=tenant_id,
        job_id=job_id,
        claim_token=claim_token,
        idempotency_key="mode-clash",
        contract_version="v1",
        envelope=envelope,
        delivery_mode=AgentDeliveryMode.SHADOW.value,
    )
    with pytest.raises(IdempotencyConflictError):
        repository.record_result_envelope(
            tenant_id=tenant_id,
            job_id=job_id,
            claim_token=claim_token,
            idempotency_key="mode-clash",
            contract_version="v1",
            envelope=envelope,
            delivery_mode=AgentDeliveryMode.PRIMARY.value,
        )


def test_the_service_derives_the_delivery_mode_from_the_protocol() -> None:
    """PR-1F protocol matrix: primary is refused, claim/renew are disabled in all
    modes, and shadow is the only mode that permits result submission."""

    from egp_api.services.crawler_agent_service import (
        CrawlerAgentService,
        ProtocolDisabledError,
    )

    with pytest.raises(RuntimeError):
        CrawlerAgentService(repository=object(), protocol="primary")  # type: ignore[arg-type]

    off_service = CrawlerAgentService(repository=object(), protocol="off")
    assert off_service.claim_enabled is False
    assert off_service.renew_enabled is False
    assert off_service.result_enabled is False
    assert off_service.enabled is False
    with pytest.raises(ProtocolDisabledError):
        _ = off_service.delivery_mode
    with pytest.raises(ProtocolDisabledError):
        off_service.claim(agent_id="mac-1")
    with pytest.raises(ProtocolDisabledError):
        off_service.renew(tenant_id="t", job_id="j", claim_token="c")
    with pytest.raises(ProtocolDisabledError):
        off_service.submit_result(
            tenant_id="t",
            job_id="j",
            claim_token="c",
            idempotency_key="k",
            contract_version="v1",
            envelope={"kind": "discovery", "payload": {}},
        )

    shadow_service = CrawlerAgentService(repository=object(), protocol="shadow")
    assert shadow_service.claim_enabled is False
    assert shadow_service.renew_enabled is False
    assert shadow_service.result_enabled is True
    assert shadow_service.enabled is True
    assert shadow_service.delivery_mode == "shadow"
    with pytest.raises(ProtocolDisabledError):
        shadow_service.claim(agent_id="mac-1")
    with pytest.raises(ProtocolDisabledError):
        shadow_service.renew(tenant_id="t", job_id="j", claim_token="c")


# ----------------------------------------------------------------------
# the parity oracle and comparison
# ----------------------------------------------------------------------


def test_the_parity_oracle_reads_durable_task_evidence(
    migrated_database_url: str, repository
) -> None:
    """`crawl_tasks.result_json` is the only complete per-run ledger: status events
    are suppressed when the signature is unchanged, and `projects.last_run_id` is
    overwritten by any later run."""

    tenant_id, _job_id, _token = _seed_legacy_claim(migrated_database_url)
    run_id, _entries = _seed_run_with_projects(
        migrated_database_url, tenant_id=tenant_id, project_names=["ก", "ข"]
    )

    identities = repository.list_run_discovered_project_identities(
        tenant_id=tenant_id, run_id=run_id
    )
    assert len(identities) == 2


def test_the_parity_oracle_is_tenant_scoped(
    migrated_database_url: str, repository
) -> None:
    """`crawl_tasks` has no tenant column; scoping comes from the owning run."""

    tenant_id, _job, _token = _seed_legacy_claim(migrated_database_url)
    other_tenant_id, _job2, _token2 = _seed_legacy_claim(migrated_database_url)
    run_id, _entries = _seed_run_with_projects(
        migrated_database_url, tenant_id=tenant_id, project_names=["ก"]
    )

    assert (
        repository.list_run_discovered_project_identities(
            tenant_id=other_tenant_id, run_id=run_id
        )
        == set()
    )


def _drain_shadow(repository, project_ingest_service=None):
    from egp_api.executors.crawler_agent_results import CrawlerAgentInboxProcessor

    class _MustNotApply:
        def ingest_discovered_project(self, *, event):  # pragma: no cover
            raise AssertionError("a shadow row must never be applied")

        def ingest_status_update_event(self, *, event):  # pragma: no cover
            raise AssertionError("a shadow row must never be applied")

    processor = CrawlerAgentInboxProcessor(
        repository=repository,
        project_ingest_service=project_ingest_service or _MustNotApply(),
        processor_id="shadow-processor",
    )
    return processor.process_once()


def _verdict(database_url: str) -> tuple[str, dict]:
    import json as _json

    with connect(database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT parity_verdict, parity_detail, inbox_status "
                "FROM crawler_agent_results"
            )
            verdict, detail, status = cursor.fetchone()
    if isinstance(detail, str):
        detail = _json.loads(detail)
    return verdict, {"detail": detail, "inbox_status": status}


def test_a_matching_shadow_envelope_is_compared_and_never_applied(
    migrated_database_url: str, repository
) -> None:
    tenant_id, job_id, claim_token = _seed_legacy_claim(migrated_database_url)
    _run_id, entries = _seed_run_with_projects(
        migrated_database_url, tenant_id=tenant_id, project_names=["ก", "ข"]
    )
    repository.record_result_envelope(
        tenant_id=tenant_id,
        job_id=job_id,
        claim_token=claim_token,
        idempotency_key="shadow-match",
        contract_version="v1",
        envelope={"kind": "discovery", "payload": {"projects": entries}},
        delivery_mode=AgentDeliveryMode.SHADOW.value,
    )

    before = _job_row(migrated_database_url, job_id)
    outcome = _drain_shadow(repository)

    assert outcome.applied
    verdict, extra = _verdict(migrated_database_url)
    assert verdict == "match"
    assert extra["detail"]["missing_count"] == 0
    assert extra["detail"]["extra_count"] == 0
    # The legacy job is untouched by the comparison too.
    assert _job_row(migrated_database_url, job_id) == before


def test_a_shadow_envelope_missing_a_project_reports_mismatch(
    migrated_database_url: str, repository
) -> None:
    """Control for the test above: without it, an "always match" implementation
    passes. Same counts on both sides would also pass a counts-only comparison, so
    the identities themselves are what differ here."""

    tenant_id, job_id, claim_token = _seed_legacy_claim(migrated_database_url)
    _run_id, entries = _seed_run_with_projects(
        migrated_database_url, tenant_id=tenant_id, project_names=["ก", "ข"]
    )
    repository.record_result_envelope(
        tenant_id=tenant_id,
        job_id=job_id,
        claim_token=claim_token,
        idempotency_key="shadow-mismatch",
        contract_version="v1",
        envelope={"kind": "discovery", "payload": {"projects": entries[:1]}},
        delivery_mode=AgentDeliveryMode.SHADOW.value,
    )

    assert _drain_shadow(repository).applied
    verdict, extra = _verdict(migrated_database_url)
    assert verdict == "mismatch"
    assert extra["detail"]["missing_count"] == 1


def test_equal_counts_with_different_identities_still_mismatch(
    migrated_database_url: str, repository
) -> None:
    """Kills a counts-only comparison, which would call this a match."""

    tenant_id, job_id, claim_token = _seed_legacy_claim(migrated_database_url)
    run_id, entries = _seed_run_with_projects(
        migrated_database_url, tenant_id=tenant_id, project_names=["ก", "ข"]
    )
    swapped = [dict(entries[0]), dict(entries[1])]
    swapped[1]["project_name"] = "โครงการที่ไม่มีอยู่จริง"
    repository.record_result_envelope(
        tenant_id=tenant_id,
        job_id=job_id,
        claim_token=claim_token,
        idempotency_key="shadow-swapped",
        contract_version="v1",
        envelope={"kind": "discovery", "payload": {"projects": swapped}},
        delivery_mode=AgentDeliveryMode.SHADOW.value,
    )
    del run_id

    assert _drain_shadow(repository).applied
    verdict, extra = _verdict(migrated_database_url)
    assert verdict == "mismatch"
    assert extra["detail"]["envelope_count"] == 2
    assert extra["detail"]["durable_count"] == 2
    assert extra["detail"]["missing_count"] == 1
    assert extra["detail"]["extra_count"] == 1


def test_an_envelope_without_a_single_run_reference_is_unavailable_not_mismatch(
    migrated_database_url: str, repository
) -> None:
    """`unavailable` is not a failure — conflating "could not resolve the evidence"
    with "the outputs differ" would manufacture false alarms during rollout."""

    tenant_id, job_id, claim_token = _seed_legacy_claim(migrated_database_url)
    repository.record_result_envelope(
        tenant_id=tenant_id,
        job_id=job_id,
        claim_token=claim_token,
        idempotency_key="shadow-norun",
        contract_version="v1",
        envelope={
            "kind": "discovery",
            "payload": {"projects": [{"project_name": "ไม่มี run_id"}]},
        },
        delivery_mode=AgentDeliveryMode.SHADOW.value,
    )

    assert _drain_shadow(repository).applied
    verdict, _extra = _verdict(migrated_database_url)
    assert verdict == "unavailable"


def test_delivery_mode_is_decided_at_acceptance_not_at_processing(
    migrated_database_url: str, repository
) -> None:
    """Pins the design, not the code shape.

    A row accepted while the protocol was `shadow` must stay an observation even if
    the operator flips to `primary` before it drains. An implementation that read
    the live protocol at processing time would apply it — and the whole point of
    stamping the mode on the row is that this cannot happen.
    """

    tenant_id, job_id, claim_token = _seed_legacy_claim(migrated_database_url)
    _run_id, entries = _seed_run_with_projects(
        migrated_database_url, tenant_id=tenant_id, project_names=["ก"]
    )
    repository.record_result_envelope(
        tenant_id=tenant_id,
        job_id=job_id,
        claim_token=claim_token,
        idempotency_key="shadow-stamped",
        contract_version="v1",
        envelope={"kind": "discovery", "payload": {"projects": entries}},
        delivery_mode=AgentDeliveryMode.SHADOW.value,
    )

    # The processor here is configured exactly as a `primary` deployment would be.
    # `_MustNotApply` raises if anything tries to apply.
    outcome = _drain_shadow(repository)
    assert outcome.applied
    assert _verdict(migrated_database_url)[0] == "match"


# ----------------------------------------------------------------------
# PR-1F shadow containment: backend guard, lock-wait expiry, rejection, E2E
# ----------------------------------------------------------------------


def test_shadow_result_rejects_agent_backend_and_recovers_raced_replay(
    migrated_database_url: str,
    repository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import time

    from egp_db.repositories import crawler_agent_repo
    from egp_db.repositories.crawler_agent_repo import (
        IdempotencyConflictError,
        StaleAgentClaimError,
    )
    from egp_shared_types.crawler_agent import canonical_envelope_sha256

    # (a) Live agent-backed job MUST be rejected for shadow observations.
    agent_tenant, agent_profile, agent_job = str(uuid4()), str(uuid4()), str(uuid4())
    agent_token = str(uuid4())
    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO tenants (id, name, slug) VALUES (%s, 'Agent', %s)",
                (agent_tenant, f"a-{agent_tenant[:8]}"),
            )
            cursor.execute(
                "INSERT INTO crawl_profiles (id, tenant_id, name, execution_backend) "
                "VALUES (%s, %s, 'p', 'agent')",
                (agent_profile, agent_tenant),
            )
            cursor.execute(
                """
                INSERT INTO discovery_jobs
                    (id, tenant_id, profile_id, profile_type, keyword,
                     next_attempt_at, execution_backend, job_status,
                     claim_token, lease_expires_at, processing_started_at)
                VALUES (%s, %s, %s, 'custom', 'ครุภัณฑ์', NOW(), 'agent', 'pending',
                        %s, NOW() + INTERVAL '10 minutes', NOW())
                """,
                (agent_job, agent_tenant, agent_profile, agent_token),
            )
        connection.commit()

    with pytest.raises(StaleAgentClaimError):
        repository.record_result_envelope(
            tenant_id=agent_tenant,
            job_id=agent_job,
            claim_token=agent_token,
            idempotency_key="agent-shadow-reject",
            contract_version="v1",
            envelope={"kind": "discovery", "payload": {"projects": []}},
            delivery_mode=AgentDeliveryMode.SHADOW.value,
        )

    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM crawler_agent_results")
            assert cursor.fetchone()[0] == 0

    # (b) Real 2-connection PG15 race into the post-FOR UPDATE shadow recovery
    #     branch: worker misses Step 1 and blocks on FOR UPDATE while holder
    #     commits the winning shadow inbox row and terminalizes discovery_jobs.
    for variant in ("identical", "conflict", "cross_mode"):
        race_tenant, race_job, race_token = _seed_legacy_claim(migrated_database_url)
        winning_envelope = {"kind": "discovery", "payload": {"projects": []}}
        winning_sha = canonical_envelope_sha256(winning_envelope)
        winning_result_id = str(uuid4())
        worker_envelope = (
            {"kind": "discovery", "payload": {"projects": [{"project_name": "other"}]}}
            if variant == "conflict"
            else winning_envelope
        )
        worker_mode = (
            AgentDeliveryMode.PRIMARY.value
            if variant == "cross_mode"
            else AgentDeliveryMode.SHADOW.value
        )

        lock_acquired = threading.Event()
        outcome_box: dict[str, object] = {}

        def _raced_worker() -> None:
            assert lock_acquired.wait(timeout=5.0)
            try:
                outcome_box["submission"] = repository.record_result_envelope(
                    tenant_id=race_tenant,
                    job_id=race_job,
                    claim_token=race_token,
                    idempotency_key=f"raced-{variant}",
                    contract_version="v1",
                    envelope=worker_envelope,
                    delivery_mode=worker_mode,
                )
            except Exception as exc:  # noqa: BLE001
                outcome_box["error"] = exc

        worker = threading.Thread(target=_raced_worker)
        worker.start()

        with (
            connect(migrated_database_url, autocommit=False) as holder,
            connect(migrated_database_url, autocommit=True) as observer,
        ):
            holder_pid = holder.info.backend_pid
            with holder.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM discovery_jobs WHERE id = %s FOR UPDATE",
                    (race_job,),
                )
                assert cursor.fetchone() is not None
                lock_acquired.set()

                waited = False
                deadline = time.monotonic() + 5.0
                with observer.cursor() as obs_cur:
                    while time.monotonic() < deadline:
                        obs_cur.execute(
                            """
                            SELECT EXISTS (
                                SELECT 1
                                FROM pg_stat_activity
                                WHERE datname = current_database()
                                  AND pid <> %s
                                  AND pid <> pg_backend_pid()
                                  AND wait_event_type = 'Lock'
                            )
                            """,
                            (holder_pid,),
                        )
                        if obs_cur.fetchone()[0]:
                            waited = True
                            break
                        time.sleep(0.01)
                assert waited, f"worker never blocked on FOR UPDATE for {variant}"

                # Commit winning shadow row AND terminalize job before releasing lock.
                cursor.execute(
                    """
                    INSERT INTO crawler_agent_results
                        (id, tenant_id, job_id, claim_token, contract_version,
                         idempotency_key, envelope, envelope_sha256, inbox_status,
                         next_attempt_at, received_at, updated_at, delivery_mode)
                    VALUES (%s, %s, %s, %s, 'v1', 'winner', %s::jsonb, %s,
                            'pending', NOW(), NOW(), NOW(), 'shadow')
                    """,
                    (
                        winning_result_id,
                        race_tenant,
                        race_job,
                        race_token,
                        '{"kind": "discovery", "payload": {"projects": []}}',
                        winning_sha,
                    ),
                )
                cursor.execute(
                    "UPDATE discovery_jobs SET job_status = 'dispatched', "
                    "lease_expires_at = NOW() - INTERVAL '1 minute' WHERE id = %s",
                    (race_job,),
                )
                holder.commit()

        worker.join(timeout=5.0)
        assert not worker.is_alive()
        if variant == "identical":
            sub = outcome_box.get("submission")
            assert sub is not None, f"expected replay, got {outcome_box!r}"
            assert sub.replayed is True
            assert sub.result_id == winning_result_id
        else:
            assert isinstance(outcome_box.get("error"), IdempotencyConflictError), (
                f"expected IdempotencyConflictError for {variant}, got {outcome_box!r}"
            )

    # (c) SAVEPOINT IntegrityError recovery path (live legacy job, Step 1 misses
    #     due to concurrent snapshot, INSERT hits UNIQUE violation and recovers).
    sp_tenant, sp_job, sp_token = _seed_legacy_claim(migrated_database_url)
    sp_envelope = {"kind": "discovery", "payload": {"projects": []}}
    sp_accepted = repository.record_result_envelope(
        tenant_id=sp_tenant,
        job_id=sp_job,
        claim_token=sp_token,
        idempotency_key="sp-winner",
        contract_version="v1",
        envelope=sp_envelope,
        delivery_mode=AgentDeliveryMode.SHADOW.value,
    )

    real_select = crawler_agent_repo._select_inbox_row

    def _run_with_step1_miss(*, envelope: dict, mode: str):
        calls = {"n": 0}

        def _miss_first(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return None
            return real_select(*args, **kwargs)

        with monkeypatch.context() as ctx:
            ctx.setattr(crawler_agent_repo, "_select_inbox_row", _miss_first)
            result = repository.record_result_envelope(
                tenant_id=sp_tenant,
                job_id=sp_job,
                claim_token=sp_token,
                idempotency_key="sp-raced",
                contract_version="v1",
                envelope=envelope,
                delivery_mode=mode,
            )
            return result, calls["n"]

    sp_replayed, call_count = _run_with_step1_miss(
        envelope=sp_envelope, mode=AgentDeliveryMode.SHADOW.value
    )
    assert call_count >= 2
    assert sp_replayed.replayed is True
    assert sp_replayed.result_id == sp_accepted.result_id

    with pytest.raises(IdempotencyConflictError):
        _run_with_step1_miss(
            envelope={
                "kind": "discovery",
                "payload": {"projects": [{"project_name": "x"}]},
            },
            mode=AgentDeliveryMode.SHADOW.value,
        )
    with pytest.raises(IdempotencyConflictError):
        _run_with_step1_miss(envelope=sp_envelope, mode=AgentDeliveryMode.PRIMARY.value)


def test_shadow_lease_expiring_while_waiting_on_job_lock_is_rejected(
    migrated_database_url: str, repository
) -> None:
    """B1 lock-contention race: fresh shadow submission that arrives while the
    lease is live, blocks on FOR UPDATE, and acquires the lock after expiry MUST
    be rejected with StaleAgentClaimError and zero inbox writes."""

    import threading
    import time

    from egp_db.repositories.crawler_agent_repo import StaleAgentClaimError

    tenant_id, job_id, claim_token = _seed_legacy_claim(migrated_database_url)
    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE discovery_jobs "
                "SET lease_expires_at = clock_timestamp() + INTERVAL '1.0 seconds' "
                "WHERE id = %s",
                (job_id,),
            )
        connection.commit()

    before = _job_row(migrated_database_url, job_id)
    lock_acquired = threading.Event()
    result_box: dict[str, object] = {}

    def _submit_worker() -> None:
        assert lock_acquired.wait(timeout=5.0)
        try:
            result_box["submission"] = repository.record_result_envelope(
                tenant_id=tenant_id,
                job_id=job_id,
                claim_token=claim_token,
                idempotency_key="lock-wait-expiry",
                contract_version="v1",
                envelope={"kind": "discovery", "payload": {"projects": []}},
                delivery_mode=AgentDeliveryMode.SHADOW.value,
            )
        except Exception as exc:  # noqa: BLE001
            result_box["error"] = exc

    worker = threading.Thread(target=_submit_worker)
    worker.start()

    # Use a separate autocommit=True observer connection so PostgreSQL refreshes
    # pg_stat_activity on every poll (per-tx snapshot caching in holder would
    # otherwise freeze pg_stat_activity), and use clock_timestamp() (not NOW())
    # so wall-clock progression is measured truthfully.
    with (
        connect(migrated_database_url, autocommit=False) as holder,
        connect(migrated_database_url, autocommit=True) as observer,
    ):
        holder_pid = holder.info.backend_pid
        with holder.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM discovery_jobs WHERE id = %s FOR UPDATE",
                (job_id,),
            )
            assert cursor.fetchone() is not None
            lock_acquired.set()

            waited_on_lock = False
            deadline = time.monotonic() + 5.0
            with observer.cursor() as obs_cur:
                while time.monotonic() < deadline:
                    obs_cur.execute(
                        """
                        SELECT EXISTS (
                            SELECT 1
                            FROM pg_stat_activity
                            WHERE datname = current_database()
                              AND pid <> %s
                              AND pid <> pg_backend_pid()
                              AND wait_event_type = 'Lock'
                        ),
                        (SELECT clock_timestamp() < lease_expires_at
                         FROM discovery_jobs WHERE id = %s)
                        """,
                        (holder_pid, job_id),
                    )
                    is_waiting, still_live = obs_cur.fetchone()
                    if is_waiting:
                        assert still_live is True, (
                            "worker did not reach FOR UPDATE lock before lease expiry"
                        )
                        waited_on_lock = True
                        break
                    time.sleep(0.01)
                assert waited_on_lock, "worker never blocked on FOR UPDATE"

                # Hold the lock until real DB clock_timestamp() passes lease_expires_at.
                expired_under_lock = False
                expiry_deadline = time.monotonic() + 5.0
                while time.monotonic() < expiry_deadline:
                    obs_cur.execute(
                        "SELECT clock_timestamp() > lease_expires_at "
                        "FROM discovery_jobs WHERE id = %s",
                        (job_id,),
                    )
                    if obs_cur.fetchone()[0]:
                        expired_under_lock = True
                        break
                    time.sleep(0.02)
                assert expired_under_lock, (
                    "lease did not expire while holding FOR UPDATE lock"
                )
            # Commit without modifying claim_token or job_status.
            holder.commit()

    worker.join(timeout=5.0)
    assert not worker.is_alive()
    assert isinstance(result_box.get("error"), StaleAgentClaimError), (
        f"expected StaleAgentClaimError after lock-wait expiry, got {result_box!r}"
    )

    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM crawler_agent_results")
            assert cursor.fetchone()[0] == 0
    assert _job_row(migrated_database_url, job_id) == before


def test_shadow_inbox_rejection_does_not_touch_job_or_crash_processor(
    migrated_database_url: str, repository
) -> None:
    """B4: permanent or retry-exhausted shadow failures MUST mark only the shadow
    inbox row rejected, never touch discovery_jobs or raise JobReleaseFailedError."""

    from egp_api.executors.crawler_agent_results import CrawlerAgentInboxProcessor
    from egp_shared_types.enums import AgentInboxErrorCode

    # (a) Malformed shadow payload on a pending job and on a dispatched job.
    for job_status in ("pending", "dispatched"):
        tenant_id, job_id, claim_token = _seed_legacy_claim(migrated_database_url)
        submission = repository.record_result_envelope(
            tenant_id=tenant_id,
            job_id=job_id,
            claim_token=claim_token,
            idempotency_key=f"shadow-bad-{job_status}",
            contract_version="v1",
            envelope={"kind": "discovery", "payload": "malformed-not-a-dict"},
            delivery_mode=AgentDeliveryMode.SHADOW.value,
        )
        if job_status == "dispatched":
            with connect(migrated_database_url) as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "UPDATE discovery_jobs SET job_status = 'dispatched' "
                        "WHERE id = %s",
                        (job_id,),
                    )
                connection.commit()

        before = _job_row(migrated_database_url, job_id)
        outcome = _drain_shadow(repository)
        assert outcome.claimed is True
        assert outcome.rejected is True
        assert outcome.error_code == AgentInboxErrorCode.APPLY_FAILED_PERMANENT.value
        assert _job_row(migrated_database_url, job_id) == before

        with connect(migrated_database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT inbox_status, last_error_code "
                    "FROM crawler_agent_results WHERE id = %s",
                    (submission.result_id,),
                )
                assert cursor.fetchone() == (
                    "rejected",
                    AgentInboxErrorCode.APPLY_FAILED_PERMANENT.value,
                )

    # Subsequent valid shadow observation drains cleanly after rejections.
    valid_tenant, valid_job, valid_token = _seed_legacy_claim(migrated_database_url)
    _run_id, entries = _seed_run_with_projects(
        migrated_database_url, tenant_id=valid_tenant, project_names=["ก"]
    )
    valid_sub = repository.record_result_envelope(
        tenant_id=valid_tenant,
        job_id=valid_job,
        claim_token=valid_token,
        idempotency_key="shadow-after-reject",
        contract_version="v1",
        envelope={"kind": "discovery", "payload": {"projects": entries}},
        delivery_mode=AgentDeliveryMode.SHADOW.value,
    )
    valid_outcome = _drain_shadow(repository)
    assert valid_outcome.applied is True
    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT parity_verdict, inbox_status "
                "FROM crawler_agent_results WHERE id = %s",
                (valid_sub.result_id,),
            )
            assert cursor.fetchone() == ("match", "applied")

    # (b) Transient comparison error exhausting max_attempts -> inbox-only rejected.
    retry_tenant, retry_job, retry_token = _seed_legacy_claim(migrated_database_url)
    _r2, retry_entries = _seed_run_with_projects(
        migrated_database_url, tenant_id=retry_tenant, project_names=["ข"]
    )
    retry_sub = repository.record_result_envelope(
        tenant_id=retry_tenant,
        job_id=retry_job,
        claim_token=retry_token,
        idempotency_key="shadow-exhaust",
        contract_version="v1",
        envelope={"kind": "discovery", "payload": {"projects": retry_entries}},
        delivery_mode=AgentDeliveryMode.SHADOW.value,
    )
    before_retry = _job_row(migrated_database_url, retry_job)

    class _FailingOracleRepo:
        def __getattr__(self, name: str):
            return getattr(repository, name)

        def list_run_discovered_project_identities(self, **kwargs):
            raise RuntimeError("transient db blip")

    class _MustNotApply:
        def ingest_discovered_project(self, *, event):  # pragma: no cover
            raise AssertionError("shadow must never apply")

        def ingest_status_update_event(self, *, event):  # pragma: no cover
            raise AssertionError("shadow must never apply")

    processor = CrawlerAgentInboxProcessor(
        repository=_FailingOracleRepo(),
        project_ingest_service=_MustNotApply(),
        processor_id="shadow-exhaust-processor",
        max_attempts=2,
        backoff_seconds=0.0,
    )
    first_try = processor.process_once()
    assert first_try.retried is True

    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE crawler_agent_results "
                "SET next_attempt_at = NOW() - INTERVAL '1 second' WHERE id = %s",
                (retry_sub.result_id,),
            )
        connection.commit()

    second_try = processor.process_once()
    assert second_try.rejected is True
    assert second_try.error_code == AgentInboxErrorCode.APPLY_FAILED_PERMANENT.value
    assert _job_row(migrated_database_url, retry_job) == before_retry

    # (c) Expired processor lease before rejection returns False (no mutation).
    lease_tenant, lease_job, lease_token = _seed_legacy_claim(migrated_database_url)
    lease_sub = repository.record_result_envelope(
        tenant_id=lease_tenant,
        job_id=lease_job,
        claim_token=lease_token,
        idempotency_key="shadow-expired-proc-lease",
        contract_version="v1",
        envelope={"kind": "discovery", "payload": "bad"},
        delivery_mode=AgentDeliveryMode.SHADOW.value,
    )
    proc_token = str(uuid4())
    claimed = repository.claim_next_result(
        processor_token=proc_token, lease_seconds=60.0
    )
    assert claimed is not None and claimed.result_id == lease_sub.result_id
    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE crawler_agent_results "
                "SET processing_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE id = %s",
                (lease_sub.result_id,),
            )
        connection.commit()
    assert (
        repository.mark_result_rejected(
            result_id=lease_sub.result_id,
            processor_token=proc_token,
            error_code=AgentInboxErrorCode.APPLY_FAILED_PERMANENT.value,
        )
        is False
    )


def test_end_to_end_retained_legacy_shadow_observation_chain(
    migrated_database_url: str, tmp_path: Path, repository
) -> None:
    """T17: Full retained legacy observation path against real PG15 + FastAPI:
    claim_pending_discovery_jobs -> report_shadow_result -> CrawlerAgentApiClient
    -> FastAPI shadow API -> mark_discovery_job_dispatched -> post-terminal replay
    -> CrawlerAgentInboxProcessor parity match with zero product ingestion."""

    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from egp_db.repositories.discovery_job_repo import create_discovery_job_repository
    from egp_worker.agent_client import CrawlerAgentApiClient
    from egp_worker.agent_shadow import report_shadow_result
    from tests.support.app_factory import create_test_app

    tenant_id, profile_id = str(uuid4()), str(uuid4())
    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO tenants (id, name, slug) VALUES (%s, 'E2E', %s)",
                (tenant_id, f"e2e-{tenant_id[:8]}"),
            )
            cursor.execute(
                "INSERT INTO crawl_profiles (id, tenant_id, name, execution_backend) "
                "VALUES (%s, %s, 'p', 'legacy')",
                (profile_id, tenant_id),
            )
        connection.commit()

    job_repo = create_discovery_job_repository(database_url=migrated_database_url)
    enqueued = job_repo.create_pending_discovery_job_if_absent(
        tenant_id=tenant_id,
        profile_id=profile_id,
        profile_type="custom",
        keyword="ครุภัณฑ์",
    )
    assert enqueued.created is True

    claimed_jobs = job_repo.claim_pending_discovery_jobs(limit=10)
    assert len(claimed_jobs) == 1
    claimed_job = claimed_jobs[0]
    assert claimed_job.claim_token is not None

    run_id, _entries = _seed_run_with_projects(
        migrated_database_url,
        tenant_id=tenant_id,
        project_names=["โครงการทดสอบ-1", "โครงการทดสอบ-2"],
    )
    discovered_projects = [
        SimpleNamespace(
            project_number=None,
            project_name="โครงการทดสอบ-1",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date=None,
            budget_amount=None,
            source_status_text=DISCOVERABLE_STATUS,
        ),
        SimpleNamespace(
            project_number=None,
            project_name="โครงการทดสอบ-2",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date=None,
            budget_amount=None,
            source_status_text=DISCOVERABLE_STATUS,
        ),
    ]

    worker_token = "e2e-shadow-worker-token"
    app = create_test_app(
        artifact_root=tmp_path,
        database_url=migrated_database_url,
        auth_required=True,
        jwt_secret="e2e-shadow-jwt",
        internal_worker_token=worker_token,
        background_runtime_mode="external",
        crawler_agent_protocol="shadow",
        bootstrap_schema=False,
    )

    before_job = _job_row(migrated_database_url, claimed_job.id)

    with TestClient(app) as transport:
        api_client = CrawlerAgentApiClient(
            base_url="http://testserver",
            worker_token=worker_token,
            client=transport,
            require_https=False,
        )
        ok = report_shadow_result(
            job_id=claimed_job.id,
            tenant_id=tenant_id,
            claim_token=claimed_job.claim_token,
            run_id=run_id,
            keyword="ครุภัณฑ์",
            projects=discovered_projects,
            client=api_client,
        )
        assert ok is True

        # Legacy job row is completely untouched by the shadow report.
        assert _job_row(migrated_database_url, claimed_job.id) == before_job
        with connect(migrated_database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*), MIN(delivery_mode), MIN(inbox_status) "
                    "FROM crawler_agent_results"
                )
                assert cursor.fetchone() == (1, "shadow", "pending")

        # Normal legacy dispatch terminalization.
        dispatched_job = job_repo.record_discovery_job_attempt(
            tenant_id=tenant_id,
            job_id=claimed_job.id,
            claim_token=claimed_job.claim_token,
            job_status="dispatched",
            dispatched=True,
        )
        assert dispatched_job.job_status == "dispatched"

        # Identical replay after legacy terminalization still returns True (HTTP 200).
        replayed_ok = report_shadow_result(
            job_id=claimed_job.id,
            tenant_id=tenant_id,
            claim_token=claimed_job.claim_token,
            run_id=run_id,
            keyword="ครุภัณฑ์",
            projects=discovered_projects,
            client=api_client,
        )
        assert replayed_ok is True

    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM crawler_agent_results")
            assert cursor.fetchone()[0] == 1

    # Drain inbox with _MustNotApply sentinel: must match with zero product ingestion.
    outcome = _drain_shadow(repository)
    assert outcome.applied is True
    verdict, extra = _verdict(migrated_database_url)
    assert verdict == "match"
    assert extra["inbox_status"] == "applied"
    assert extra["detail"]["missing_count"] == 0
    assert extra["detail"]["extra_count"] == 0
    with connect(migrated_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM projects")
            assert cursor.fetchone()[0] == 2
