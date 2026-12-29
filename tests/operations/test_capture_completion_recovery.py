"""Crash-recovery, lease-fencing, CLI, and PostgreSQL 15 integration tests for C1-D."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from egp_api.executors.capture_completion_reconcile import (
    main as reconcile_cli_main,
    run_capture_completion_reconcile_once,
)
from egp_crawler_core.document_collection import (
    CapturedArtifact,
    DocumentCollectionResult,
    DocumentTargetOutcome,
)
from egp_db.dev_postgres import TempPostgresCluster, postgres_binaries_available
from egp_db.migration_runner import apply_migrations
from egp_db.repositories.audit_repo import SqlAuditRepository
from egp_db.repositories.capture_completion_repo import (
    CaptureCompletionFenceError,
    SqlCaptureCompletionRepository,
)
from egp_db.repositories.document_models import DocumentArtifactReadError
from egp_db.repositories.document_repo import create_document_repository
from egp_db.repositories.project_repo import (
    SqlProjectRepository,
    build_project_upsert_record,
)
from egp_document_classifier.artifact_validation import validate_artifact
from egp_domain.capture_completion import CaptureCompletionCoordinator
from egp_shared_types.enums import (
    CaptureCompletionStatus,
    ProcurementType,
    ProjectState,
)
from tests.support.artifact_fixtures import valid_pdf

TENANT_ID = "11111111-1111-4111-8111-111111111111"


class _SimulatedCrashError(RuntimeError):
    """Deterministic fault injected at a capture-completion boundary."""


def _build_collection(
    pdf_bytes: bytes, file_name: str = "tor-final.pdf"
) -> DocumentCollectionResult:
    validated = validate_artifact(pdf_bytes, file_name=file_name)
    return DocumentCollectionResult(
        artifacts=(
            CapturedArtifact(
                file_name=file_name,
                file_bytes=pdf_bytes,
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
                source_page_text="",
                project_state=ProjectState.OPEN_INVITATION.value,
                sha256=validated.sha256,
                size_bytes=validated.size_bytes,
                verified_format=validated.format,
            ),
        ),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="target:0:child:0",
                target_key="เอกสารประกวดราคา",
                status="valid",
                required=True,
                artifact_index=0,
            ),
        ),
    )


def _setup_sqlite_stack(tmp_path: Path):
    database_url = f"sqlite+pysqlite:///{tmp_path / 'c1d-recovery.sqlite3'}"
    artifact_root = tmp_path / "artifacts"
    project_repo = SqlProjectRepository(
        database_url=database_url, bootstrap_schema=True
    )
    doc_repo = create_document_repository(
        database_url=database_url,
        artifact_root=artifact_root,
        bootstrap_schema=True,
    )
    audit_repo = SqlAuditRepository(database_url=database_url, bootstrap_schema=True)
    completion_repo = SqlCaptureCompletionRepository(
        database_url=database_url, bootstrap_schema=True
    )
    project = project_repo.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="69109053001",
            search_name="โครงการกู้คืนหลังแครช",
            detail_name="โครงการกู้คืนหลังแครช",
            project_name="โครงการกู้คืนหลังแครช",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-06-01",
            budget_amount="2500000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )
    coordinator = CaptureCompletionCoordinator(
        document_repository=doc_repo,
        capture_completion_repository=completion_repo,
        project_repository=project_repo,
        audit_repository=audit_repo,
    )
    return {
        "database_url": database_url,
        "artifact_root": artifact_root,
        "project_repo": project_repo,
        "doc_repo": doc_repo,
        "audit_repo": audit_repo,
        "completion_repo": completion_repo,
        "project": project,
        "coordinator": coordinator,
    }


def test_crash_after_reserve_fails_cleanly_without_natural_key_guessing(
    tmp_path: Path,
) -> None:
    env = _setup_sqlite_stack(tmp_path)
    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    pdf_bytes = valid_pdf("crash-after-reserve")

    def _crash_after_reserve(stage: str, _op) -> None:
        if stage == "after_reserve":
            raise _SimulatedCrashError("worker died before storing document")

    with pytest.raises(_SimulatedCrashError):
        env["coordinator"].execute_capture(
            tenant_id=TENANT_ID,
            project_id=env["project"].id,
            operation_key="crash-reserve-1",
            origin="worker",
            downloaded_documents=_build_collection(pdf_bytes),
            source_status_text="ประกาศเชิญชวน",
            lease_seconds=10.0,
            now=t0,
            fault_hook=_crash_after_reserve,
        )

    # Before lease expiry, reconciler must not touch actively leased op
    early = env["coordinator"].reconcile_pending_operations(
        tenant_id=TENANT_ID,
        claim_owner="reconciler-1",
        now=t0 + timedelta(seconds=5),
    )
    assert early.scanned == 0

    # After lease expiry, reconciler fails operation cleanly due to missing stored binding
    recovered = env["coordinator"].reconcile_pending_operations(
        tenant_id=TENANT_ID,
        claim_owner="reconciler-1",
        now=t0 + timedelta(seconds=30),
    )
    assert recovered.scanned == 1
    assert recovered.failed == 1
    assert recovered.completed == 0
    assert recovered.promoted == 0

    project = env["project_repo"].get_project(
        tenant_id=TENANT_ID, project_id=env["project"].id
    )
    assert project is not None
    assert project.project_state is ProjectState.OPEN_INVITATION


@pytest.mark.parametrize("crash_stage", ["after_all_stored", "before_finalize"])
def test_crash_after_store_recovers_once_promotes_once_with_zero_duplicates(
    tmp_path: Path, crash_stage: str
) -> None:
    env = _setup_sqlite_stack(tmp_path)
    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    pdf_bytes = valid_pdf(f"crash-{crash_stage}")

    def _crash(stage: str, _op) -> None:
        if stage == crash_stage:
            raise _SimulatedCrashError(f"crashed at {stage}")

    with pytest.raises(_SimulatedCrashError):
        env["coordinator"].execute_capture(
            tenant_id=TENANT_ID,
            project_id=env["project"].id,
            operation_key=f"op-{crash_stage}",
            origin="worker",
            downloaded_documents=_build_collection(pdf_bytes),
            source_status_text="ประกาศเชิญชวน",
            lease_seconds=10.0,
            now=t0,
            fault_hook=_crash,
        )

    # Project must still be OPEN_INVITATION before reconciliation
    before = env["project_repo"].get_project(
        tenant_id=TENANT_ID, project_id=env["project"].id
    )
    assert before is not None
    assert before.project_state is ProjectState.OPEN_INVITATION

    # Reconcile after lease expiry
    result = env["coordinator"].reconcile_pending_operations(
        tenant_id=TENANT_ID,
        claim_owner="reconciler-1",
        now=t0 + timedelta(seconds=30),
    )
    assert result.scanned == 1
    assert result.completed == 1
    assert result.promoted == 1
    assert result.failed == 0

    after = env["project_repo"].get_project(
        tenant_id=TENANT_ID, project_id=env["project"].id
    )
    assert after is not None
    assert after.project_state is ProjectState.TOR_DOWNLOADED
    assert len(env["doc_repo"].list_documents(TENANT_ID, env["project"].id)) == 1

    # Second reconcile pass is a no-op (zero duplicates)
    second = env["coordinator"].reconcile_pending_operations(
        tenant_id=TENANT_ID,
        claim_owner="reconciler-2",
        now=t0 + timedelta(seconds=90),
    )
    assert second.scanned == 0
    assert second.completed == 0
    assert len(env["doc_repo"].list_documents(TENANT_ID, env["project"].id)) == 1


def test_stale_lease_fence_prevents_superseded_worker_from_finalizing(
    tmp_path: Path,
) -> None:
    env = _setup_sqlite_stack(tmp_path)
    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    pdf_bytes = valid_pdf("stale-lease-fencing")
    captured_stale: dict[str, object] = {}

    def _stall_before_finalize(stage: str, op) -> None:
        if stage == "before_finalize":
            captured_stale["op"] = op
            # Simulate worker B reclaiming the expired lease and finishing while worker A stalled
            reclaim = env["coordinator"].reconcile_pending_operations(
                tenant_id=TENANT_ID,
                claim_owner="worker-b",
                now=t0 + timedelta(seconds=45),
            )
            assert reclaim.completed == 1
            assert reclaim.promoted == 1

    # Worker A resumes with its stale claim_token/fence_version and MUST be rejected
    with pytest.raises(CaptureCompletionFenceError):
        env["coordinator"].execute_capture(
            tenant_id=TENANT_ID,
            project_id=env["project"].id,
            operation_key="op-fenced-1",
            origin="worker",
            downloaded_documents=_build_collection(pdf_bytes),
            source_status_text="ประกาศเชิญชวน",
            claim_owner="worker-a",
            lease_seconds=10.0,
            now=t0,
            fault_hook=_stall_before_finalize,
        )

    final_project = env["project_repo"].get_project(
        tenant_id=TENANT_ID, project_id=env["project"].id
    )
    assert final_project is not None
    assert final_project.project_state is ProjectState.TOR_DOWNLOADED
    assert len(env["doc_repo"].list_documents(TENANT_ID, env["project"].id)) == 1


def test_reconciler_rejects_tampered_blob_and_defers_transient_storage_outage(
    tmp_path: Path,
) -> None:
    env = _setup_sqlite_stack(tmp_path)
    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    pdf_bytes = valid_pdf("tampered-during-crash")

    def _crash_after_store(stage: str, _op) -> None:
        if stage == "after_all_stored":
            raise _SimulatedCrashError("crash before verify")

    with pytest.raises(_SimulatedCrashError):
        env["coordinator"].execute_capture(
            tenant_id=TENANT_ID,
            project_id=env["project"].id,
            operation_key="op-transient-then-tamper",
            origin="worker",
            downloaded_documents=_build_collection(pdf_bytes),
            source_status_text="ประกาศเชิญชวน",
            lease_seconds=10.0,
            now=t0,
            fault_hook=_crash_after_store,
        )

    # First reconcile hits transient storage read failure -> deferred with backoff
    docs = env["doc_repo"].list_documents(TENANT_ID, env["project"].id)
    assert len(docs) == 1
    transient_err = DocumentArtifactReadError(
        document_id=docs[0].id,
        storage_key=docs[0].storage_key,
        managed_backup_storage_key=None,
        provider="local",
        cause=RuntimeError("transient IO timeout"),
    )
    with patch.object(
        env["doc_repo"],
        "get_verified_document_content",
        side_effect=transient_err,
    ):
        deferred = env["coordinator"].reconcile_pending_operations(
            tenant_id=TENANT_ID,
            claim_owner="reconciler-1",
            base_backoff_seconds=30.0,
            now=t0 + timedelta(seconds=20),
        )
    assert deferred.deferred == 1
    assert deferred.failed == 0

    # Tamper with stored blob on disk, then reconcile after backoff elapses -> terminal FAILED
    blob_path = env["artifact_root"] / docs[0].storage_key
    blob_path.write_bytes(b"<html>corrupted-after-crash</html>")
    failed = env["coordinator"].reconcile_pending_operations(
        tenant_id=TENANT_ID,
        claim_owner="reconciler-2",
        now=t0 + timedelta(seconds=120),
    )
    assert failed.failed == 1
    assert failed.completed == 0
    project = env["project_repo"].get_project(
        tenant_id=TENANT_ID, project_id=env["project"].id
    )
    assert project is not None
    assert project.project_state is ProjectState.OPEN_INVITATION


def test_standalone_reconciler_cli_runs_once_and_prints_json_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _setup_sqlite_stack(tmp_path)
    t0 = datetime.now(UTC) - timedelta(minutes=5)
    pdf_bytes = valid_pdf("cli-reconcile")

    with pytest.raises(_SimulatedCrashError):
        env["coordinator"].execute_capture(
            tenant_id=TENANT_ID,
            project_id=env["project"].id,
            operation_key="op-cli-1",
            origin="worker",
            downloaded_documents=_build_collection(pdf_bytes),
            source_status_text="ประกาศเชิญชวน",
            lease_seconds=10.0,
            now=t0,
            fault_hook=lambda stage, _op: (
                (_ for _ in ()).throw(_SimulatedCrashError("cli crash"))
                if stage == "after_all_stored"
                else None
            ),
        )

    monkeypatch.setenv("DATABASE_URL", env["database_url"])
    monkeypatch.setenv("EGP_ARTIFACT_ROOT", str(env["artifact_root"]))
    exit_code = reconcile_cli_main(
        ["--once", "--limit", "10", "--tenant-id", TENANT_ID]
    )
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["scanned"] == 1
    assert payload["completed"] == 1
    assert payload["promoted"] == 1

    # Also verify helper directly is idempotent on second call
    second = run_capture_completion_reconcile_once(
        database_url=env["database_url"],
        artifact_root=env["artifact_root"],
        tenant_id=TENANT_ID,
    )
    assert second.scanned == 0


def test_postgres15_end_to_end_crash_recovery_fencing_and_for_update_guard(
    repo_root: Path, tmp_path: Path
) -> None:
    if not postgres_binaries_available():
        pytest.skip("PostgreSQL 15 binaries are required for PG15 C1-D verification")

    migrations_dir = repo_root / "packages/db/src/migrations"
    artifact_root = tmp_path / "pg-artifacts"

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_c1d_recovery_test")
        raw_pg_url = cluster.database_url("egp_c1d_recovery_test")
        apply_migrations(database_url=raw_pg_url, migrations_dir=migrations_dir)
        sa_url = raw_pg_url.replace("postgresql://", "postgresql+psycopg://", 1)

        from psycopg import connect

        with connect(raw_pg_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO tenants (id, name, slug, plan_code, is_active)
                    VALUES (%s, 'PG15 Test Tenant', 'pg15-c1d', 'monthly_membership', true)
                    """,
                    (TENANT_ID,),
                )
            conn.commit()

        project_repo = SqlProjectRepository(database_url=sa_url, bootstrap_schema=False)
        doc_repo = create_document_repository(
            database_url=sa_url,
            artifact_root=artifact_root,
            bootstrap_schema=False,
        )
        audit_repo = SqlAuditRepository(database_url=sa_url, bootstrap_schema=False)
        completion_repo = SqlCaptureCompletionRepository(
            database_url=sa_url, bootstrap_schema=False
        )
        project = project_repo.upsert_project(
            build_project_upsert_record(
                tenant_id=TENANT_ID,
                project_number="69109053099",
                search_name="โครงการทดสอบ PG15",
                detail_name="โครงการทดสอบ PG15",
                project_name="โครงการทดสอบ PG15",
                organization_name="กรมตัวอย่าง",
                proposal_submission_date="2026-06-15",
                budget_amount="5000000.00",
                procurement_type=ProcurementType.SERVICES,
                project_state=ProjectState.OPEN_INVITATION,
            ),
            source_status_text="ประกาศเชิญชวน",
        )

        # Unbound TOR_DOWNLOADED promotion must fail under PG15 FOR UPDATE guard
        with pytest.raises(ValueError, match="tor_downloaded"):
            project_repo.transition_project(
                tenant_id=TENANT_ID,
                project_id=project.id,
                next_state=ProjectState.TOR_DOWNLOADED,
                source_status_text="เอกสารประกวดราคา",
            )

        coordinator = CaptureCompletionCoordinator(
            document_repository=doc_repo,
            capture_completion_repository=completion_repo,
            project_repository=project_repo,
            audit_repository=audit_repo,
        )
        t0 = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
        pdf_bytes = valid_pdf("pg15-fenced-recovery")

        # Simulate crash after atomic store + audit + STORED binding, then recover with stale fence check
        captured_op_id: list[str] = []

        def _stall_and_reclaim(stage: str, op) -> None:
            if stage == "before_finalize":
                captured_op_id.append(op.id)
                reclaim = coordinator.reconcile_pending_operations(
                    tenant_id=TENANT_ID,
                    claim_owner="pg15-reconciler",
                    now=t0 + timedelta(seconds=45),
                )
                assert reclaim.completed == 1
                assert reclaim.promoted == 1

        with pytest.raises(CaptureCompletionFenceError):
            coordinator.execute_capture(
                tenant_id=TENANT_ID,
                project_id=project.id,
                operation_key="pg15-op-1",
                origin="worker",
                downloaded_documents=_build_collection(pdf_bytes),
                source_status_text="ประกาศเชิญชวน",
                claim_owner="pg15-worker-a",
                lease_seconds=10.0,
                now=t0,
                fault_hook=_stall_and_reclaim,
            )

        updated = project_repo.get_project(tenant_id=TENANT_ID, project_id=project.id)
        assert updated is not None
        assert updated.project_state is ProjectState.TOR_DOWNLOADED

        stored_docs = doc_repo.list_documents(TENANT_ID, project.id)
        assert len(stored_docs) == 1
        assert stored_docs[0].artifact_verification_status == "verified"

        assert len(captured_op_id) == 1
        op = completion_repo.get_operation(
            tenant_id=TENANT_ID, operation_id=captured_op_id[0]
        )
        assert op is not None
        assert op.status is CaptureCompletionStatus.COMPLETED
        assert op.promoted_project_state == ProjectState.TOR_DOWNLOADED.value

        # HIGH-2 (PG15): record_attempt is idempotent on duplicate (tenant_id, operation_id)
        from egp_db.repositories.document_capture_attempt_repo import (
            SqlDocumentCaptureAttemptRepository,
        )
        from egp_shared_types.enums import DocumentCaptureAttemptStatus

        attempt_repo = SqlDocumentCaptureAttemptRepository(
            database_url=sa_url, bootstrap_schema=False
        )
        a1 = attempt_repo.record_attempt(
            tenant_id=TENANT_ID,
            project_id=project.id,
            status=DocumentCaptureAttemptStatus.SUCCEEDED,
            doc_count=1,
            operation_id=op.id,
        )
        a2 = attempt_repo.record_attempt(
            tenant_id=TENANT_ID,
            project_id=project.id,
            status=DocumentCaptureAttemptStatus.SUCCEEDED,
            doc_count=1,
            operation_id=op.id,
        )
        assert a2.id == a1.id

        # HIGH-1 (PG15): direct DELETE FROM documents still raises ForeignKeyViolation,
        # while DELETE FROM projects cascades operations and bindings cleanly.
        from psycopg.errors import ForeignKeyViolation

        with connect(raw_pg_url) as conn:
            with pytest.raises(ForeignKeyViolation):
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM documents WHERE id = %s", (stored_docs[0].id,)
                    )
                conn.commit()
            conn.rollback()

            with conn.cursor() as cur:
                cur.execute("DELETE FROM projects WHERE id = %s", (project.id,))
                cur.execute(
                    "SELECT count(*) FROM capture_completion_operations WHERE project_id = %s",
                    (project.id,),
                )
                assert cur.fetchone()[0] == 0
                cur.execute(
                    "SELECT count(*) FROM capture_completion_bindings WHERE operation_id = %s",
                    (op.id,),
                )
                assert cur.fetchone()[0] == 0
            conn.commit()


def test_stalled_worker_verify_is_read_only_and_claim_respects_defer_backoff(
    tmp_path: Path,
) -> None:
    from sqlalchemy import text

    env = _setup_sqlite_stack(tmp_path)
    t0 = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    pdf_bytes = valid_pdf("fenced-audit-and-backoff")

    # 1. R2-M3 / H2 / HIGH-3: Reclaim the operation WITHOUT finalizing first while
    #    document.created audit is absent. Let the stalled worker run _verify_stored_bindings
    #    and assert 0 audit rows exist afterwards, then finalize under the active fence and
    #    assert 1 audit row with the active actor and effective timestamp.
    t_reclaim = t0 + timedelta(seconds=60)
    t_active_finalize = t0 + timedelta(seconds=65)
    reclaimed_holder: dict[str, object] = {}

    def _stall_before_verify(stage: str, op) -> None:
        if stage == "after_all_stored" and "op" not in reclaimed_holder:
            with env["audit_repo"]._engine.begin() as conn:
                conn.execute(
                    text(
                        "DELETE FROM audit_log_events WHERE event_type = 'document.created'"
                    )
                )
            reclaimed_op = env["completion_repo"].claim_operation(
                tenant_id=TENANT_ID,
                operation_id=op.id,
                claim_owner="reconciler-active",
                lease_seconds=60.0,
                now=t_reclaim,
            )
            assert reclaimed_op is not None
            reclaimed_holder["op"] = reclaimed_op

    with pytest.raises(CaptureCompletionFenceError):
        env["coordinator"].execute_capture(
            tenant_id=TENANT_ID,
            project_id=env["project"].id,
            operation_key="op-fenced-audit-1",
            origin="worker",
            downloaded_documents=_build_collection(pdf_bytes),
            source_status_text="ประกาศเชิญชวน",
            claim_owner="worker-stalled",
            lease_seconds=10.0,
            now=t0,
            fault_hook=_stall_before_verify,
        )

    # Stalled worker ran _verify_stored_bindings while audit was absent -> MUST have written 0 rows
    with env["audit_repo"]._engine.connect() as conn:
        audit_count_after_stale = int(
            conn.execute(
                text(
                    "SELECT COUNT(*) FROM audit_log_events WHERE event_type = 'document.created'"
                )
            ).scalar_one()
        )
    assert audit_count_after_stale == 0

    # Active fenced finalization backfills the missing audit row once with active actor & timestamp
    active_op = reclaimed_holder["op"]
    snapshots = env["coordinator"]._verify_stored_bindings(
        operation=active_op,
        actor_subject="system:capture-reconciler",
    )
    finalized = env["completion_repo"].finalize_verified_operation(
        tenant_id=active_op.tenant_id,
        project_id=active_op.project_id,
        operation_id=active_op.id,
        claim_token=active_op.claim_token or "",
        fence_version=active_op.fence_version,
        verified_snapshots=snapshots,
        source_status_text="ประกาศเชิญชวน",
        raw_snapshot=None,
        audit_actor_subject="system:capture-reconciler",
        now=t_active_finalize,
    )
    assert finalized.status is CaptureCompletionStatus.COMPLETED

    with env["audit_repo"]._engine.connect() as conn:
        audit_rows = conn.execute(
            text(
                "SELECT actor_subject, occurred_at FROM audit_log_events "
                "WHERE event_type = 'document.created'"
            )
        ).fetchall()
    assert len(audit_rows) == 1
    assert audit_rows[0][0] == "system:capture-reconciler"
    occurred_raw = audit_rows[0][1]
    occurred_dt = (
        occurred_raw
        if isinstance(occurred_raw, datetime)
        else datetime.fromisoformat(str(occurred_raw))
    )
    if occurred_dt.tzinfo is None:
        occurred_dt = occurred_dt.replace(tzinfo=UTC)
    assert occurred_dt == t_active_finalize

    # 2. R2-H4 / H2: Backoff enforcement at both repository and coordinator levels
    second_project = env["project_repo"].upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="69109053402",
            search_name="โครงการทดสอบ Backoff",
            detail_name="โครงการทดสอบ Backoff",
            project_name="โครงการทดสอบ Backoff",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-06-15",
            budget_amount="1500000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )
    backoff_collection = _build_collection(valid_pdf("backoff-pdf"))
    with pytest.raises(_SimulatedCrashError):
        env["coordinator"].execute_capture(
            tenant_id=TENANT_ID,
            project_id=second_project.id,
            operation_key="op-backoff-1",
            origin="worker",
            downloaded_documents=backoff_collection,
            lease_seconds=10.0,
            now=t0,
            fault_hook=lambda stage, _op: (
                (_ for _ in ()).throw(_SimulatedCrashError("crash for defer"))
                if stage == "after_all_stored"
                else None
            ),
        )
    due = env["completion_repo"].list_due_operations(
        tenant_id=TENANT_ID, now=t0 + timedelta(seconds=20), limit=10
    )
    assert len(due) == 1
    claimed = env["completion_repo"].claim_operation(
        tenant_id=TENANT_ID,
        operation_id=due[0].id,
        claim_owner="reconciler-1",
        lease_seconds=30.0,
        now=t0 + timedelta(seconds=20),
    )
    assert claimed is not None
    env["completion_repo"].defer_operation(
        tenant_id=TENANT_ID,
        operation_id=claimed.id,
        claim_token=claimed.claim_token or "",
        fence_version=claimed.fence_version,
        failure_reason="transient_storage_outage",
        backoff_seconds=30.0,
        now=t0 + timedelta(seconds=20),
    )
    # 5s later is still inside the 30s backoff window -> direct repo claim returns None
    early_claim = env["completion_repo"].claim_operation(
        tenant_id=TENANT_ID,
        operation_id=claimed.id,
        claim_owner="reconciler-2",
        lease_seconds=30.0,
        now=t0 + timedelta(seconds=25),
    )
    assert early_claim is None
    # Different caller cannot bypass backoff even if respect_backoff=False at repo level
    early_spoof_repo = env["completion_repo"].claim_operation(
        tenant_id=TENANT_ID,
        operation_id=claimed.id,
        claim_owner="reconciler-2",
        lease_seconds=30.0,
        respect_backoff=False,
        now=t0 + timedelta(seconds=25),
    )
    assert early_spoof_repo is None

    # Coordinator execute_capture rejects different/unauthorized callers before backoff deadline
    for caller_owner, bypass_flag in (
        ("other-worker", False),
        ("other-worker", True),
        (None, False),
        (None, True),
        ("reconciler-1", False),
    ):
        with pytest.raises(CaptureCompletionFenceError, match="operation_in_backoff"):
            env["coordinator"].execute_capture(
                tenant_id=TENANT_ID,
                project_id=second_project.id,
                operation_key="op-backoff-1",
                origin="worker",
                downloaded_documents=backoff_collection,
                claim_owner=caller_owner,
                allow_backoff_bypass=bypass_flag,
                lease_seconds=30.0,
                now=t0 + timedelta(seconds=25),
            )

    # 31s later backoff has elapsed -> different caller can claim cleanly
    ready_claim = env["completion_repo"].claim_operation(
        tenant_id=TENANT_ID,
        operation_id=claimed.id,
        claim_owner="reconciler-2",
        lease_seconds=30.0,
        now=t0 + timedelta(seconds=51),
    )
    assert ready_claim is not None
    # Defer again under reconciler-2 (deadline t0 + 81s), then exercise R3-L1:
    # authorized matching owner acquires a short bypass lease (expires t0 + 66s) and crashes
    # before finalizing; while lease is active (t0 + 60s) another caller sees
    # operation_actively_leased, and once the short lease expires before the original backoff
    # deadline (t0 + 70s < t0 + 81s) another caller MUST see operation_in_backoff.
    env["completion_repo"].defer_operation(
        tenant_id=TENANT_ID,
        operation_id=ready_claim.id,
        claim_token=ready_claim.claim_token or "",
        fence_version=ready_claim.fence_version,
        failure_reason="transient_storage_outage",
        backoff_seconds=30.0,
        now=t0 + timedelta(seconds=51),
    )
    with pytest.raises(_SimulatedCrashError):
        env["coordinator"].execute_capture(
            tenant_id=TENANT_ID,
            project_id=second_project.id,
            operation_key="op-backoff-1",
            origin="worker",
            downloaded_documents=backoff_collection,
            claim_owner="reconciler-2",
            allow_backoff_bypass=True,
            lease_seconds=10.0,
            now=t0 + timedelta(seconds=56),
            fault_hook=lambda stage, _op: (
                (_ for _ in ()).throw(_SimulatedCrashError("bypass lease crash"))
                if stage == "after_reserve"
                else None
            ),
        )
    # While bypass lease is still active (t0 + 60s < t0 + 66s) -> operation_actively_leased
    with pytest.raises(CaptureCompletionFenceError, match="operation_actively_leased"):
        env["coordinator"].execute_capture(
            tenant_id=TENANT_ID,
            project_id=second_project.id,
            operation_key="op-backoff-1",
            origin="worker",
            downloaded_documents=backoff_collection,
            claim_owner="other-worker",
            allow_backoff_bypass=False,
            lease_seconds=30.0,
            now=t0 + timedelta(seconds=60),
        )
    # After short bypass lease expires (t0 + 70s > t0 + 66s) but before original backoff
    # deadline (t0 + 81s) -> MUST report operation_in_backoff (not operation_actively_leased)
    with pytest.raises(CaptureCompletionFenceError, match="operation_in_backoff"):
        env["coordinator"].execute_capture(
            tenant_id=TENANT_ID,
            project_id=second_project.id,
            operation_key="op-backoff-1",
            origin="worker",
            downloaded_documents=backoff_collection,
            claim_owner="other-worker",
            allow_backoff_bypass=False,
            lease_seconds=30.0,
            now=t0 + timedelta(seconds=70),
        )
    # Authorized matching owner may still bypass backoff and complete the operation cleanly
    authorized_replay = env["coordinator"].execute_capture(
        tenant_id=TENANT_ID,
        project_id=second_project.id,
        operation_key="op-backoff-1",
        origin="worker",
        downloaded_documents=backoff_collection,
        claim_owner="reconciler-2",
        allow_backoff_bypass=True,
        lease_seconds=30.0,
        now=t0 + timedelta(seconds=70),
    )
    assert authorized_replay.operation.status is CaptureCompletionStatus.COMPLETED
