"""PR-2C: PostgreSQL 15 document version serialization, lock ordering, and Migration 042 invariants."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import hashlib
from pathlib import Path
from shutil import copy2
import threading
import time
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg import connect
from psycopg.errors import (
    DeadlockDetected,
    NotNullViolation,
    RaiseException,
    UniqueViolation,
)
import pytest
from sqlalchemy import create_engine, text

from egp_db.artifact_store import LocalArtifactStore
from egp_db.connection import create_shared_engine
from egp_db.db_utils import normalize_database_url
from egp_db.dev_postgres import TempPostgresCluster, require_postgres_target
from egp_db.migration_runner import apply_migrations
from egp_db.repositories.admin_repo import SqlAdminRepository
from egp_db.repositories.audit_repo import SqlAuditRepository
from egp_db.repositories.capture_completion_repo import (
    CaptureCompletionFenceError,
    CaptureObligationInput,
    SqlCaptureCompletionRepository,
    VerifiedBindingSnapshot,
)
from egp_db.repositories.document_repo import (
    DocumentRecord,
    FilesystemDocumentRepository,
    SqlDocumentRepository,
)
from egp_db.repositories.project_repo import (
    SqlProjectRepository,
    build_project_upsert_record,
)
from egp_db.tenant_integrity_audit import check_catalog_drift
from egp_db.tenant_storage_resolver import TenantArtifactStoreResolver
from egp_document_classifier.artifact_validation import validate_artifact
from egp_shared_types.enums import (
    CaptureCompletionStatus,
    DocumentPhase,
    DocumentType,
    ProcurementType,
    ProjectState,
)
from tests.support.app_factory import create_test_app
from tests.support.artifact_fixtures import valid_pdf


REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = REPO_ROOT / "packages/db/src/migrations"
MIGRATION_042_NAME = "042_serialize_current_document_versions.sql"
INDEX_NAME = "uq_documents_current_version_per_slot"


@pytest.fixture(scope="module")
def pg15_cluster() -> Iterator[TempPostgresCluster]:
    if require_postgres_target() is None:
        pytest.skip("PostgreSQL 15 binaries not available for optional local run")
    with TempPostgresCluster() as cluster:
        yield cluster


@pytest.fixture
def migrated_db_url(pg15_cluster: TempPostgresCluster) -> Iterator[str]:
    db_name = f"doc_ser_{uuid4().hex[:12]}"
    pg15_cluster.create_database(db_name)
    url = pg15_cluster.database_url(db_name)
    apply_migrations(database_url=url, migrations_dir=MIGRATIONS_DIR)
    try:
        yield url
    finally:
        pg15_cluster.drop_database(db_name)


def _write_manifest(migrations_dir: Path) -> None:
    lines = [
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}"
        for path in sorted(migrations_dir.glob("*.sql"))
    ]
    (migrations_dir / "manifest.sha256").write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8",
    )


def _stage_migrations_through_041(tmp_path: Path) -> Path:
    staged_dir = tmp_path / "migrations_through_041"
    staged_dir.mkdir(parents=True, exist_ok=True)
    for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if sql_file.name >= "042_":
            continue
        copy2(sql_file, staged_dir / sql_file.name)
    _write_manifest(staged_dir)
    return staged_dir


@pytest.fixture
def staged_041_db_url(
    pg15_cluster: TempPostgresCluster, tmp_path: Path
) -> Iterator[str]:
    db_name = f"doc_ser_041_{uuid4().hex[:12]}"
    pg15_cluster.create_database(db_name)
    url = pg15_cluster.database_url(db_name)
    staged_dir = _stage_migrations_through_041(tmp_path)
    apply_migrations(database_url=url, migrations_dir=staged_dir)
    try:
        yield url
    finally:
        pg15_cluster.drop_database(db_name)


def _seed_tenant_and_project(
    database_url: str,
    *,
    project_number: str = "69109090001",
    project_state: ProjectState = ProjectState.OPEN_INVITATION,
) -> tuple[str, str]:
    tenant_id = str(uuid4())
    with connect(database_url) as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO tenants (id, name, slug, plan_code) VALUES (%s, %s, %s, 'pro')",
            (tenant_id, f"Tenant {tenant_id[:8]}", f"tenant-{tenant_id[:12]}"),
        )
        conn.commit()
    engine = create_engine(normalize_database_url(database_url), future=True)
    try:
        project_repo = SqlProjectRepository(engine=engine)
        project = project_repo.upsert_project(
            build_project_upsert_record(
                tenant_id=tenant_id,
                project_number=project_number,
                search_name=f"Project {project_number}",
                detail_name=f"Project {project_number}",
                project_name=f"Project {project_number}",
                organization_name="Test Agency",
                proposal_submission_date="2026-07-01",
                budget_amount="1500000.00",
                procurement_type=ProcurementType.SERVICES,
                project_state=project_state,
            ),
            source_status_text="ประกาศเชิญชวน",
        )
        return tenant_id, project.id
    finally:
        engine.dispose()


def _seed_additional_project(
    database_url: str,
    *,
    tenant_id: str,
    project_number: str,
) -> str:
    engine = create_engine(normalize_database_url(database_url), future=True)
    try:
        project_repo = SqlProjectRepository(engine=engine)
        project = project_repo.upsert_project(
            build_project_upsert_record(
                tenant_id=tenant_id,
                project_number=project_number,
                search_name=f"Project {project_number}",
                detail_name=f"Project {project_number}",
                project_name=f"Project {project_number}",
                organization_name="Test Agency",
                proposal_submission_date="2026-07-01",
                budget_amount="1500000.00",
                procurement_type=ProcurementType.SERVICES,
                project_state=ProjectState.OPEN_INVITATION,
            ),
            source_status_text="ประกาศเชิญชวน",
        )
        return project.id
    finally:
        engine.dispose()


class _CountingArtifactStore(LocalArtifactStore):
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self._lock = threading.Lock()
        self.put_bytes_calls = 0

    def put_bytes(
        self,
        *,
        key: str,
        data: bytes,
        content_type: str | None = None,
    ) -> str:
        with self._lock:
            self.put_bytes_calls += 1
        return super().put_bytes(key=key, data=data, content_type=content_type)


class _FailingArtifactStore(LocalArtifactStore):
    def __init__(self, root: Path, *, fail_on_write: bool = False) -> None:
        super().__init__(root)
        self.fail_on_write = fail_on_write

    def put_bytes(
        self,
        *,
        key: str,
        data: bytes,
        content_type: str | None = None,
    ) -> str:
        if self.fail_on_write:
            raise OSError("simulated_blob_write_failure")
        return super().put_bytes(key=key, data=data, content_type=content_type)


def test_tc1_concurrent_distinct_bytes_same_slot_serializes_with_single_current(
    migrated_db_url: str, tmp_path: Path
) -> None:
    """T-C1: Two concurrent distinct-byte ingests in the same slot serialize cleanly."""
    tenant_id, project_id = _seed_tenant_and_project(migrated_db_url)
    start_barrier = threading.Barrier(2)
    pause_event = threading.Event()

    class _OverlappingDistinctRepo(SqlDocumentRepository):
        def _find_current_same_class(
            self,
            *,
            connection,
            tenant_id: str,
            project_id: str,
            document_type: DocumentType,
            document_phase: DocumentPhase,
        ) -> DocumentRecord | None:
            result = super()._find_current_same_class(
                connection=connection,
                tenant_id=tenant_id,
                project_id=project_id,
                document_type=document_type,
                document_phase=document_phase,
            )
            # Non-throwing delay inside tx: without FOR UPDATE serialization both
            # threads read None and race to insert two is_current=True rows.
            pause_event.wait(timeout=0.08)
            return result

    engine = create_engine(normalize_database_url(migrated_db_url), future=True)
    try:
        repo = _OverlappingDistinctRepo(
            engine=engine,
            artifact_store=LocalArtifactStore(tmp_path / "artifacts"),
        )
        payloads = [
            ("tor-v1.pdf", valid_pdf("tc1-distinct-v1")),
            ("tor-v2.pdf", valid_pdf("tc1-distinct-v2")),
        ]

        def _ingest(item: tuple[str, bytes]):
            file_name, file_bytes = item
            # Barrier strictly outside engine.begin() so PG row lock cannot deadlock test
            start_barrier.wait(timeout=10)
            return repo.store_document(
                tenant_id=tenant_id,
                project_id=project_id,
                file_name=file_name,
                file_bytes=file_bytes,
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(_ingest, payloads))

        assert all(result.created for result in results)
        docs = repo.list_documents(tenant_id, project_id)
        assert len(docs) == 2

        current_docs = [doc for doc in docs if doc.is_current]
        historical_docs = [doc for doc in docs if not doc.is_current]
        assert len(current_docs) == 1
        assert len(historical_docs) == 1
        assert current_docs[0].supersedes_document_id == historical_docs[0].id
        assert historical_docs[0].supersedes_document_id is None

        diffs = repo.list_document_diffs(tenant_id=tenant_id, project_id=project_id)
        assert len(diffs) == 1
        assert diffs[0].old_document_id == historical_docs[0].id
        assert diffs[0].new_document_id == current_docs[0].id
    finally:
        engine.dispose()


def test_tc2_concurrent_same_byte_replay_serializes_with_single_blob_write(
    migrated_db_url: str, tmp_path: Path
) -> None:
    """T-C2: Concurrent identical-byte ingests serialize so put_bytes runs once."""
    tenant_id, project_id = _seed_tenant_and_project(migrated_db_url)
    start_barrier = threading.Barrier(2)
    pause_event = threading.Event()
    counting_store = _CountingArtifactStore(tmp_path / "artifacts")

    class _OverlappingReplayRepo(SqlDocumentRepository):
        def _find_existing_document(
            self,
            *,
            connection,
            tenant_id: str,
            project_id: str,
            sha256: str,
            document_type: DocumentType,
            document_phase: DocumentPhase,
        ) -> DocumentRecord | None:
            existing = super()._find_existing_document(
                connection=connection,
                tenant_id=tenant_id,
                project_id=project_id,
                sha256=sha256,
                document_type=document_type,
                document_phase=document_phase,
            )
            if existing is None:
                pause_event.wait(timeout=0.08)
            return existing

    engine = create_engine(normalize_database_url(migrated_db_url), future=True)
    try:
        repo = _OverlappingReplayRepo(engine=engine, artifact_store=counting_store)
        same_bytes = valid_pdf("tc2-identical-bytes")

        def _ingest(idx: int):
            start_barrier.wait(timeout=10)
            return repo.store_document(
                tenant_id=tenant_id,
                project_id=project_id,
                file_name=f"tor-replay-{idx}.pdf",
                file_bytes=same_bytes,
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(_ingest, (0, 1)))

        assert sum(1 for r in results if r.created) == 1
        assert sum(1 for r in results if not r.created) == 1
        assert len({r.document.id for r in results}) == 1
        assert counting_store.put_bytes_calls == 1

        docs = repo.list_documents(tenant_id, project_id)
        assert len(docs) == 1
        assert docs[0].is_current is True
    finally:
        engine.dispose()


def test_tc3_historical_replay_and_tc3b_savepoint_conflict_never_orphan_current(
    migrated_db_url: str, tmp_path: Path
) -> None:
    """T-C3 + T-C3b: Historical replay and forced on_conflict_do_nothing keep v2 current."""
    tenant_id, project_id = _seed_tenant_and_project(migrated_db_url)
    v1_bytes = valid_pdf("tc3-version-1")
    v2_bytes = valid_pdf("tc3-version-2")

    class _ForcedConflictRepo(SqlDocumentRepository):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.force_miss_once = False

        def _find_existing_document(
            self,
            *,
            connection,
            tenant_id: str,
            project_id: str,
            sha256: str,
            document_type: DocumentType,
            document_phase: DocumentPhase,
        ) -> DocumentRecord | None:
            if self.force_miss_once:
                self.force_miss_once = False
                return None
            return super()._find_existing_document(
                connection=connection,
                tenant_id=tenant_id,
                project_id=project_id,
                sha256=sha256,
                document_type=document_type,
                document_phase=document_phase,
            )

    engine = create_engine(normalize_database_url(migrated_db_url), future=True)
    try:
        repo = _ForcedConflictRepo(
            engine=engine,
            artifact_store=LocalArtifactStore(tmp_path / "artifacts"),
        )
        r1 = repo.store_document(
            tenant_id=tenant_id,
            project_id=project_id,
            file_name="tor-v1.pdf",
            file_bytes=v1_bytes,
            source_label="เอกสารประกวดราคา",
            source_status_text="ประกาศเชิญชวน",
        )
        r2 = repo.store_document(
            tenant_id=tenant_id,
            project_id=project_id,
            file_name="tor-v2.pdf",
            file_bytes=v2_bytes,
            source_label="เอกสารประกวดราคา",
            source_status_text="ประกาศเชิญชวน",
        )
        assert r1.created is True
        assert r2.created is True

        # T-C3: Normal historical replay of v1 keeps v2 as sole is_current=True
        replay_normal = repo.store_document(
            tenant_id=tenant_id,
            project_id=project_id,
            file_name="tor-v1-replay.pdf",
            file_bytes=v1_bytes,
            source_label="เอกสารประกวดราคา",
            source_status_text="ประกาศเชิญชวน",
        )
        assert replay_normal.created is False
        assert replay_normal.document.id == r1.document.id
        assert replay_normal.document.is_current is False

        docs_after_normal = {
            d.id: d for d in repo.list_documents(tenant_id, project_id)
        }
        assert docs_after_normal[r2.document.id].is_current is True
        assert docs_after_normal[r1.document.id].is_current is False

        # T-C3b: Force _find_existing_document -> None so demotion runs before
        # _insert_document_metadata hits on_conflict_do_nothing (created=False).
        # Nested savepoint rollback MUST restore v2.is_current = True!
        artifact_root = tmp_path / "artifacts"
        blobs_before_conflict = {p for p in artifact_root.rglob("*") if p.is_file()}
        callback_events: list[tuple[str, bool, bool]] = []
        repo.force_miss_once = True
        replay_conflict = repo.store_document(
            tenant_id=tenant_id,
            project_id=project_id,
            file_name="tor-v1-conflict.pdf",
            file_bytes=v1_bytes,
            source_label="เอกสารประกวดราคา",
            source_status_text="ประกาศเชิญชวน",
            on_persisted_in_connection=lambda _conn, doc, created: (
                callback_events.append((doc.id, created, doc.is_current))
            ),
        )
        assert replay_conflict.created is False
        assert replay_conflict.document.id == r1.document.id
        assert replay_conflict.document.is_current is False
        assert callback_events == [(r1.document.id, False, False)]
        assert {
            p for p in artifact_root.rglob("*") if p.is_file()
        } == blobs_before_conflict

        # T-C3b (current-row conflict): Force miss against v2_bytes itself (the
        # current_same_class row demoted inside the savepoint). Post-rollback
        # refetch MUST report is_current=True on both the returned record and
        # the persistence callback, and selective cleanup must remove the losing
        # blob without touching v2's committed artifact.
        current_callback_events: list[tuple[str, bool, bool]] = []
        repo.force_miss_once = True
        replay_current_conflict = repo.store_document(
            tenant_id=tenant_id,
            project_id=project_id,
            file_name="tor-v2-conflict-loser.pdf",
            file_bytes=v2_bytes,
            source_label="เอกสารประกวดราคา",
            source_status_text="ประกาศเชิญชวน",
            on_persisted_in_connection=lambda _conn, doc, created: (
                current_callback_events.append((doc.id, created, doc.is_current))
            ),
        )
        assert replay_current_conflict.created is False
        assert replay_current_conflict.document.id == r2.document.id
        assert replay_current_conflict.document.is_current is True
        assert current_callback_events == [(r2.document.id, False, True)]
        assert {
            p for p in artifact_root.rglob("*") if p.is_file()
        } == blobs_before_conflict

        docs_after_conflict = {
            d.id: d for d in repo.list_documents(tenant_id, project_id)
        }
        assert len(docs_after_conflict) == 2
        assert docs_after_conflict[r2.document.id].is_current is True
        assert docs_after_conflict[r1.document.id].is_current is False
    finally:
        engine.dispose()


def test_tc4_independent_slots_coexist_as_current(
    migrated_db_url: str, tmp_path: Path
) -> None:
    """T-C4: Distinct phase, type, project, and tenant slots all remain is_current=True."""
    tenant_a, project_a1 = _seed_tenant_and_project(
        migrated_db_url, project_number="69109094001"
    )
    project_a2 = _seed_additional_project(
        migrated_db_url, tenant_id=tenant_a, project_number="69109094002"
    )
    tenant_b, project_b1 = _seed_tenant_and_project(
        migrated_db_url, project_number="69109094003"
    )

    engine = create_engine(normalize_database_url(migrated_db_url), future=True)
    try:
        repo = SqlDocumentRepository(
            engine=engine,
            artifact_store=LocalArtifactStore(tmp_path / "artifacts"),
        )
        slots = [
            # (tenant, project, file_name, bytes, source_label, source_status_text, expected_type, expected_phase)
            (
                tenant_a,
                project_a1,
                "tor-hearing.pdf",
                valid_pdf("tc4-slot-1"),
                "ร่างขอบเขตของงาน",
                "เปิดรับฟังคำวิจารณ์",
                DocumentType.TOR,
                DocumentPhase.PUBLIC_HEARING,
            ),
            (
                tenant_a,
                project_a1,
                "tor-final.pdf",
                valid_pdf("tc4-slot-2"),
                "เอกสารประกวดราคา",
                "ประกาศเชิญชวน",
                DocumentType.TOR,
                DocumentPhase.FINAL,
            ),
            (
                tenant_a,
                project_a1,
                "invitation-final.pdf",
                valid_pdf("tc4-slot-3"),
                "ประกาศเชิญชวน",
                "ประกาศเชิญชวน",
                DocumentType.INVITATION,
                DocumentPhase.UNKNOWN,
            ),
            (
                tenant_a,
                project_a2,
                "tor-final-p2.pdf",
                valid_pdf("tc4-slot-4"),
                "เอกสารประกวดราคา",
                "ประกาศเชิญชวน",
                DocumentType.TOR,
                DocumentPhase.FINAL,
            ),
            (
                tenant_b,
                project_b1,
                "tor-final-tb.pdf",
                valid_pdf("tc4-slot-5"),
                "เอกสารประกวดราคา",
                "ประกาศเชิญชวน",
                DocumentType.TOR,
                DocumentPhase.FINAL,
            ),
        ]

        stored_ids: list[tuple[str, str, str]] = []
        for (
            t_id,
            p_id,
            fname,
            payload,
            label,
            status_text,
            exp_type,
            exp_phase,
        ) in slots:
            res = repo.store_document(
                tenant_id=t_id,
                project_id=p_id,
                file_name=fname,
                file_bytes=payload,
                source_label=label,
                source_status_text=status_text,
            )
            assert res.created is True
            assert res.document.is_current is True
            assert res.document.document_type is exp_type
            assert res.document.document_phase is exp_phase
            stored_ids.append((t_id, p_id, res.document.id))

        for t_id, _p_id, doc_id in stored_ids:
            fetched = repo.get_document(tenant_id=t_id, document_id=doc_id)
            assert fetched is not None
            assert fetched.is_current is True
    finally:
        engine.dispose()


def test_tc5_failed_ingest_rolls_back_atomically_preserving_prior_current(
    migrated_db_url: str, tmp_path: Path
) -> None:
    """T-C5: Failures in callback or storage leave prior v1 current with 0 orphan blobs."""
    tenant_id, project_id = _seed_tenant_and_project(migrated_db_url)
    artifact_root = tmp_path / "artifacts"
    store = _FailingArtifactStore(artifact_root)

    engine = create_engine(normalize_database_url(migrated_db_url), future=True)
    try:
        repo = SqlDocumentRepository(engine=engine, artifact_store=store)
        v1 = repo.store_document(
            tenant_id=tenant_id,
            project_id=project_id,
            file_name="tor-v1.pdf",
            file_bytes=valid_pdf("tc5-v1"),
            source_label="เอกสารประกวดราคา",
            source_status_text="ประกาศเชิญชวน",
        )
        assert v1.created is True
        blobs_after_v1 = {p for p in artifact_root.rglob("*") if p.is_file()}
        assert len(blobs_after_v1) == 1

        # Failure inside on_persisted_in_connection after demotion + insert
        def _fail_callback(_conn, _doc, _created) -> None:
            raise RuntimeError("boom_in_callback")

        with pytest.raises(RuntimeError, match="boom_in_callback"):
            repo.store_document(
                tenant_id=tenant_id,
                project_id=project_id,
                file_name="tor-v2-fail.pdf",
                file_bytes=valid_pdf("tc5-v2-callback-fail"),
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
                on_persisted_in_connection=_fail_callback,
            )

        docs = repo.list_documents(tenant_id, project_id)
        assert len(docs) == 1
        assert docs[0].id == v1.document.id
        assert docs[0].is_current is True
        assert {p for p in artifact_root.rglob("*") if p.is_file()} == blobs_after_v1

        # Failure inside artifact storage write
        store.fail_on_write = True
        with pytest.raises(OSError, match="simulated_blob_write_failure"):
            repo.store_document(
                tenant_id=tenant_id,
                project_id=project_id,
                file_name="tor-v3-fail.pdf",
                file_bytes=valid_pdf("tc5-v3-storage-fail"),
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
            )

        docs_after_storage_fail = repo.list_documents(tenant_id, project_id)
        assert len(docs_after_storage_fail) == 1
        assert docs_after_storage_fail[0].id == v1.document.id
        assert docs_after_storage_fail[0].is_current is True
        assert {p for p in artifact_root.rglob("*") if p.is_file()} == blobs_after_v1
    finally:
        engine.dispose()


def test_tc6_direct_sql_invariants_reject_duplicate_current_and_null_key_columns(
    migrated_db_url: str,
) -> None:
    """T-C6: Direct SQL duplicate current insert raises UniqueViolation; NULL key columns raise NotNullViolation."""
    tenant_id, project_id = _seed_tenant_and_project(migrated_db_url)

    with connect(migrated_db_url) as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO public.documents (
                id, tenant_id, project_id, file_name, sha256, storage_key,
                document_type, document_phase, is_current, created_at
            ) VALUES (
                %s, %s, %s, 'first.pdf', %s, 'local/first.pdf',
                'tor', 'final', TRUE, NOW()
            )
            """,
            (str(uuid4()), tenant_id, project_id, hashlib.sha256(b"d1").hexdigest()),
        )
        conn.commit()

        # Duplicate current row in same slot must raise UniqueViolation on our index
        with pytest.raises(UniqueViolation) as exc_info:
            cur.execute(
                """
                INSERT INTO public.documents (
                    id, tenant_id, project_id, file_name, sha256, storage_key,
                    document_type, document_phase, is_current, created_at
                ) VALUES (
                    %s, %s, %s, 'second.pdf', %s, 'local/second.pdf',
                    'tor', 'final', TRUE, NOW()
                )
                """,
                (
                    str(uuid4()),
                    tenant_id,
                    project_id,
                    hashlib.sha256(b"d2").hexdigest(),
                ),
            )
        assert exc_info.value.diag.constraint_name == INDEX_NAME
        conn.rollback()

        # Historical (is_current=FALSE) rows in the same slot remain allowed
        for idx in range(2):
            cur.execute(
                """
                INSERT INTO public.documents (
                    id, tenant_id, project_id, file_name, sha256, storage_key,
                    document_type, document_phase, is_current, created_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s,
                    'tor', 'final', FALSE, NOW()
                )
                """,
                (
                    str(uuid4()),
                    tenant_id,
                    project_id,
                    f"hist-{idx}.pdf",
                    hashlib.sha256(f"hist-{idx}".encode()).hexdigest(),
                    f"local/hist-{idx}.pdf",
                ),
            )
        conn.commit()

        # Direct SQL NULL in each of the 5 key/predicate columns raises NotNullViolation
        base_values: dict[str, object] = {
            "id": str(uuid4()),
            "tenant_id": tenant_id,
            "project_id": project_id,
            "file_name": "null-probe.pdf",
            "sha256": hashlib.sha256(b"null-probe").hexdigest(),
            "storage_key": "local/null-probe.pdf",
            "document_type": "tor",
            "document_phase": "final",
            "is_current": False,
        }
        for nullable_col in (
            "tenant_id",
            "project_id",
            "document_type",
            "document_phase",
            "is_current",
        ):
            probe = dict(base_values)
            probe["id"] = str(uuid4())
            probe["sha256"] = hashlib.sha256(
                f"null-{nullable_col}".encode()
            ).hexdigest()
            probe[nullable_col] = None
            with pytest.raises(NotNullViolation):
                cur.execute(
                    """
                    INSERT INTO public.documents (
                        id, tenant_id, project_id, file_name, sha256, storage_key,
                        document_type, document_phase, is_current, created_at
                    ) VALUES (
                        %(id)s, %(tenant_id)s, %(project_id)s, %(file_name)s,
                        %(sha256)s, %(storage_key)s, %(document_type)s,
                        %(document_phase)s, %(is_current)s, NOW()
                    )
                    """,
                    probe,
                )
            conn.rollback()


def test_tc7_migration_042_preflight_fails_closed_without_pii_and_succeeds_after_repair(
    staged_041_db_url: str,
) -> None:
    """T-C7: Migration 042 preflight fails closed on duplicate-current groups, leaks zero PII, never auto-demotes, and upgrades cleanly post-repair."""
    tenant_1, project_1 = _seed_tenant_and_project(
        staged_041_db_url, project_number="69109097001"
    )
    tenant_2, project_2 = _seed_tenant_and_project(
        staged_041_db_url, project_number="69109097002"
    )

    secret_filenames = (
        "confidential-alpha-1.pdf",
        "confidential-alpha-2.pdf",
        "confidential-alpha-3.pdf",
        "confidential-beta-1.pdf",
        "confidential-beta-2.pdf",
    )
    group1_current_ids = [str(uuid4()) for _ in range(3)]
    group2_current_ids = [str(uuid4()) for _ in range(2)]

    with connect(staged_041_db_url) as conn, conn.cursor() as cur:
        # Group 1: 3 current + 2 historical
        for idx, doc_id in enumerate(group1_current_ids):
            cur.execute(
                """
                INSERT INTO public.documents (
                    id, tenant_id, project_id, file_name, sha256, storage_key,
                    document_type, document_phase, is_current, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, 'tor', 'final', TRUE, NOW())
                """,
                (
                    doc_id,
                    tenant_1,
                    project_1,
                    secret_filenames[idx],
                    hashlib.sha256(f"g1-cur-{idx}".encode()).hexdigest(),
                    f"local/g1-cur-{idx}.pdf",
                ),
            )
        for idx in range(2):
            cur.execute(
                """
                INSERT INTO public.documents (
                    id, tenant_id, project_id, file_name, sha256, storage_key,
                    document_type, document_phase, is_current, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, 'tor', 'final', FALSE, NOW())
                """,
                (
                    str(uuid4()),
                    tenant_1,
                    project_1,
                    f"g1-hist-{idx}.pdf",
                    hashlib.sha256(f"g1-hist-{idx}".encode()).hexdigest(),
                    f"local/g1-hist-{idx}.pdf",
                ),
            )
        # Group 2: 2 current + 1 historical
        for idx, doc_id in enumerate(group2_current_ids):
            cur.execute(
                """
                INSERT INTO public.documents (
                    id, tenant_id, project_id, file_name, sha256, storage_key,
                    document_type, document_phase, is_current, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, 'invitation', 'final', TRUE, NOW())
                """,
                (
                    doc_id,
                    tenant_2,
                    project_2,
                    secret_filenames[3 + idx],
                    hashlib.sha256(f"g2-cur-{idx}".encode()).hexdigest(),
                    f"local/g2-cur-{idx}.pdf",
                ),
            )
        cur.execute(
            """
            INSERT INTO public.documents (
                id, tenant_id, project_id, file_name, sha256, storage_key,
                document_type, document_phase, is_current, created_at
            ) VALUES (%s, %s, %s, 'g2-hist-0.pdf', %s, 'local/g2-hist-0.pdf', 'invitation', 'final', FALSE, NOW())
            """,
            (
                str(uuid4()),
                tenant_2,
                project_2,
                hashlib.sha256(b"g2-hist-0").hexdigest(),
            ),
        )
        conn.commit()

        cur.execute("SELECT id::text, is_current FROM public.documents ORDER BY id")
        snapshot_before = cur.fetchall()

    with pytest.raises(RaiseException) as exc_info:
        apply_migrations(database_url=staged_041_db_url, migrations_dir=MIGRATIONS_DIR)

    error_message = str(exc_info.value)
    primary_message = exc_info.value.diag.message_primary or error_message
    assert "found 2 duplicate current document slot group(s)" in primary_message
    for forbidden_pii in (
        tenant_1,
        tenant_2,
        project_1,
        project_2,
        *secret_filenames,
        *group1_current_ids,
        *group2_current_ids,
    ):
        assert forbidden_pii not in error_message

    with connect(staged_041_db_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT id::text, is_current FROM public.documents ORDER BY id")
        assert cur.fetchall() == snapshot_before

        cur.execute(
            "SELECT 1 FROM schema_migrations WHERE version = %s",
            (MIGRATION_042_NAME,),
        )
        assert cur.fetchone() is None

        cur.execute(
            "SELECT 1 FROM pg_indexes WHERE schemaname = 'public' AND indexname = %s",
            (INDEX_NAME,),
        )
        assert cur.fetchone() is None

        # Manual operator repair: demote extra current rows, leaving 1 current per slot
        cur.execute(
            "UPDATE public.documents SET is_current = FALSE WHERE id = ANY(%s::uuid[])",
            (group1_current_ids[1:] + group2_current_ids[1:],),
        )
        conn.commit()

    result = apply_migrations(
        database_url=staged_041_db_url, migrations_dir=MIGRATIONS_DIR
    )
    assert result.applied_versions[0] == MIGRATION_042_NAME

    with connect(staged_041_db_url) as conn, conn.cursor() as cur:
        drift = check_catalog_drift(cur)
    assert drift.is_clean, drift.to_dict()


def test_tc8_migration_042_not_null_drift_invalid_index_and_idempotency(
    staged_041_db_url: str,
) -> None:
    """T-C8: Migration 042 rejects all 5 nullable columns, rejects drifted/INVALID indexes, and is idempotent."""
    # 1. Sequential NOT NULL drift across all 5 required columns
    for column_name in (
        "tenant_id",
        "project_id",
        "document_type",
        "document_phase",
        "is_current",
    ):
        with connect(staged_041_db_url) as conn, conn.cursor() as cur:
            cur.execute(
                f"ALTER TABLE public.documents ALTER COLUMN {column_name} DROP NOT NULL"
            )
            conn.commit()

        with pytest.raises(RaiseException) as exc_info:
            apply_migrations(
                database_url=staged_041_db_url, migrations_dir=MIGRATIONS_DIR
            )
        assert column_name in str(exc_info.value)

        with connect(staged_041_db_url) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM schema_migrations WHERE version = %s",
                (MIGRATION_042_NAME,),
            )
            assert cur.fetchone() is None
            cur.execute(
                f"ALTER TABLE public.documents ALTER COLUMN {column_name} SET NOT NULL"
            )
            conn.commit()

    # 2. Pre-existing drifted index with same name (wrong columns / non-unique) -> rejected
    with connect(staged_041_db_url) as conn, conn.cursor() as cur:
        cur.execute(
            f"CREATE INDEX {INDEX_NAME} ON public.documents (tenant_id, project_id)"
        )
        conn.commit()

    with pytest.raises(RaiseException):
        apply_migrations(database_url=staged_041_db_url, migrations_dir=MIGRATIONS_DIR)

    with connect(staged_041_db_url) as conn, conn.cursor() as cur:
        cur.execute(f"DROP INDEX public.{INDEX_NAME}")
        conn.commit()

    # 3. Genuine PG15 INVALID partial unique index (indisvalid=false) -> rejected by BOTH
    #    Migration 042 post-DDL check AND check_catalog_drift!
    tenant_id, project_id = _seed_tenant_and_project(
        staged_041_db_url, project_number="69109098001"
    )
    dup_id_1, dup_id_2 = str(uuid4()), str(uuid4())
    with connect(staged_041_db_url) as conn, conn.cursor() as cur:
        for idx, doc_id in enumerate((dup_id_1, dup_id_2)):
            cur.execute(
                """
                INSERT INTO public.documents (
                    id, tenant_id, project_id, file_name, sha256, storage_key,
                    document_type, document_phase, is_current, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, 'tor', 'final', TRUE, NOW())
                """,
                (
                    doc_id,
                    tenant_id,
                    project_id,
                    f"inv-{idx}.pdf",
                    hashlib.sha256(f"inv-{idx}".encode()).hexdigest(),
                    f"local/inv-{idx}.pdf",
                ),
            )
        conn.commit()

    # CREATE UNIQUE INDEX CONCURRENTLY on duplicate rows leaves a genuine INVALID index
    with connect(staged_041_db_url, autocommit=True) as conn, conn.cursor() as cur:
        with pytest.raises(UniqueViolation):
            cur.execute(
                f"""
                CREATE UNIQUE INDEX CONCURRENTLY {INDEX_NAME}
                ON public.documents (tenant_id, project_id, document_type, document_phase)
                WHERE is_current IS TRUE
                """
            )
        cur.execute(
            """
            SELECT ix.indisvalid
            FROM pg_index ix
            JOIN pg_class c ON c.oid = ix.indexrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = %s
            """,
            (INDEX_NAME,),
        )
        row = cur.fetchone()
        assert row is not None and row[0] is False

    # Resolve the duplicate row so Migration 042 preflight passes, leaving only the INVALID index
    with connect(staged_041_db_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE public.documents SET is_current = FALSE WHERE id = %s",
            (dup_id_2,),
        )
        conn.commit()

        # check_catalog_drift MUST flag the INVALID partial unique index as missing
        invalid_drift = check_catalog_drift(cur)
        assert f"documents.{INDEX_NAME}" in invalid_drift.missing_partial_uniques

    # Migration 042's IF NOT EXISTS skips recreating, and post-DDL check MUST fail closed
    with pytest.raises(RaiseException):
        apply_migrations(database_url=staged_041_db_url, migrations_dir=MIGRATIONS_DIR)

    # 4. M1: Catalog audit MUST reject drifted predicates (WHERE is_current IS FALSE)
    #    and extra expression keys (attnum = 0) on the same index name.
    with connect(staged_041_db_url) as conn, conn.cursor() as cur:
        cur.execute(f"DROP INDEX public.{INDEX_NAME}")
        cur.execute(
            f"""
            CREATE UNIQUE INDEX {INDEX_NAME}
            ON public.documents (tenant_id, project_id, document_type, document_phase)
            WHERE is_current IS FALSE
            """
        )
        conn.commit()
        wrong_pred_drift = check_catalog_drift(cur)
        assert f"documents.{INDEX_NAME}" in wrong_pred_drift.missing_partial_uniques

        cur.execute(f"DROP INDEX public.{INDEX_NAME}")
        cur.execute(
            f"""
            CREATE UNIQUE INDEX {INDEX_NAME}
            ON public.documents (
                tenant_id, project_id, document_type, document_phase, lower(file_name)
            )
            WHERE is_current IS TRUE
            """
        )
        conn.commit()
        expr_key_drift = check_catalog_drift(cur)
        assert f"documents.{INDEX_NAME}" in expr_key_drift.missing_partial_uniques

        cur.execute(f"DROP INDEX public.{INDEX_NAME}")
        conn.commit()

    applied = apply_migrations(
        database_url=staged_041_db_url, migrations_dir=MIGRATIONS_DIR
    )
    assert applied.applied_versions[0] == MIGRATION_042_NAME

    migration_sql = (MIGRATIONS_DIR / MIGRATION_042_NAME).read_text(encoding="utf-8")
    with connect(staged_041_db_url) as conn, conn.cursor() as cur:
        cur.execute(migration_sql)
        conn.commit()
        clean_drift = check_catalog_drift(cur)
    assert clean_drift.is_clean, clean_drift.to_dict()


def test_tc9_concurrent_store_and_finalize_same_operation_deadlock_free_and_precedence(
    migrated_db_url: str, tmp_path: Path
) -> None:
    """T-C9: Concurrent store_document + finalize_verified_operation on SAME operation_id never deadlocks, and exception precedence is preserved."""
    tenant_id, project_id = _seed_tenant_and_project(
        migrated_db_url, project_number="69109099001"
    )
    engine = create_engine(normalize_database_url(migrated_db_url), future=True)
    try:
        doc_repo = SqlDocumentRepository(
            engine=engine,
            artifact_store=LocalArtifactStore(tmp_path / "artifacts"),
        )
        completion_repo = SqlCaptureCompletionRepository(engine=engine)
        SqlAuditRepository(engine=engine)  # ensure table registration

        # Part 1: Verify exception precedence in finalize_verified_operation
        t0 = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
        missing_op_id = str(uuid4())
        missing_proj_id = str(uuid4())
        with pytest.raises(KeyError) as missing_op_exc:
            completion_repo.finalize_verified_operation(
                tenant_id=tenant_id,
                project_id=missing_proj_id,
                operation_id=missing_op_id,
                claim_token="tok",
                fence_version=1,
                verified_snapshots={},
                now=t0,
            )
        assert missing_op_exc.value.args == (missing_op_id,)

        probe_pdf = valid_pdf("tc9-precedence-probe")
        probe_val = validate_artifact(probe_pdf, file_name="probe.pdf")
        probe_op, _ = completion_repo.reserve_operation(
            tenant_id=tenant_id,
            project_id=project_id,
            operation_key="tc9-precedence-op",
            obligations=(
                CaptureObligationInput(
                    obligation_key="ob-probe",
                    target_key="เอกสารประกวดราคา",
                    required=True,
                    target_status="valid",
                    expected_sha256=probe_val.sha256,
                    expected_size_bytes=probe_val.size_bytes,
                    expected_format=probe_val.format,
                    expected_file_name="probe.pdf",
                    expected_document_type=DocumentType.TOR,
                    expected_document_phase=DocumentPhase.FINAL,
                ),
            ),
            collection_complete=True,
            promotion_eligible=True,
            requires_audit=False,
            claim_owner="worker-prec",
            lease_seconds=120.0,
            now=t0,
        )
        # Stale fence with nonexistent project_id MUST raise CaptureCompletionFenceError, not KeyError
        with pytest.raises(CaptureCompletionFenceError, match="stale_fence"):
            completion_repo.finalize_verified_operation(
                tenant_id=tenant_id,
                project_id=missing_proj_id,
                operation_id=probe_op.id,
                claim_token="wrong-token",
                fence_version=probe_op.fence_version,
                verified_snapshots={},
                now=t0,
            )
        # Valid fence with wrong/nonexistent project_id MUST raise capture_operation_project_mismatch
        with pytest.raises(ValueError, match="capture_operation_project_mismatch"):
            completion_repo.finalize_verified_operation(
                tenant_id=tenant_id,
                project_id=missing_proj_id,
                operation_id=probe_op.id,
                claim_token=probe_op.claim_token or "",
                fence_version=probe_op.fence_version,
                verified_snapshots={},
                now=t0,
            )

        # Part 2: Concurrent AB-BA deadlock-freedom on the EXACT SAME (tenant_id, project_id, operation_id)
        for iteration in range(4):
            req_pdf = valid_pdf(f"tc9-req-{iteration}")
            opt_pdf = valid_pdf(f"tc9-opt-{iteration}")
            req_val = validate_artifact(req_pdf, file_name=f"req-{iteration}.pdf")
            opt_val = validate_artifact(opt_pdf, file_name=f"opt-{iteration}.pdf")

            op, created = completion_repo.reserve_operation(
                tenant_id=tenant_id,
                project_id=project_id,
                operation_key=f"tc9-deadlock-op-{iteration}",
                obligations=(
                    CaptureObligationInput(
                        obligation_key="ob-required",
                        target_key="เอกสารประกวดราคา",
                        required=True,
                        target_status="valid",
                        expected_sha256=req_val.sha256,
                        expected_size_bytes=req_val.size_bytes,
                        expected_format=req_val.format,
                        expected_file_name=f"req-{iteration}.pdf",
                        expected_document_type=DocumentType.TOR,
                        expected_document_phase=DocumentPhase.FINAL,
                    ),
                    CaptureObligationInput(
                        obligation_key="ob-optional",
                        target_key="ประกาศเชิญชวน",
                        required=False,
                        target_status="valid",
                        expected_sha256=opt_val.sha256,
                        expected_size_bytes=opt_val.size_bytes,
                        expected_format=opt_val.format,
                        expected_file_name=f"opt-{iteration}.pdf",
                        expected_document_type=DocumentType.INVITATION,
                        expected_document_phase=DocumentPhase.UNKNOWN,
                    ),
                ),
                collection_complete=True,
                promotion_eligible=True,
                requires_audit=False,
                claim_owner="worker-tc9",
                lease_seconds=120.0,
                now=t0,
            )
            assert created is True

            # Pre-store & bind the required obligation so finalize_verified_operation can run
            req_store = doc_repo.store_document(
                tenant_id=tenant_id,
                project_id=project_id,
                file_name=f"req-{iteration}.pdf",
                file_bytes=req_pdf,
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
                on_persisted_in_connection=lambda conn, doc, _created: (
                    completion_repo.record_stored_document_in_connection(
                        conn,
                        tenant_id=tenant_id,
                        project_id=project_id,
                        operation_id=op.id,
                        obligation_key="ob-required",
                        document_id=doc.id,
                        bound_sha256=doc.sha256,
                        document_type=doc.document_type,
                        document_phase=doc.document_phase,
                        claim_token=op.claim_token or "",
                        fence_version=op.fence_version,
                        now=t0,
                    )
                ),
            )
            snapshot = VerifiedBindingSnapshot(
                obligation_key="ob-required",
                document_id=req_store.document.id,
                sha256=req_store.document.sha256,
                storage_key=req_store.document.storage_key,
                size_bytes=req_store.document.size_bytes,
                verified_format=req_val.format,
            )

            # Deterministic AB-BA lock-order & real PG15 contention proof (M6):
            # - Thread A acquires projects(P) FOR UPDATE, records its PG backend PID,
            #   signals a_holds_project, and pauses until release_a is set.
            # - Thread B waits on a_holds_project, then calls finalize_verified_operation.
            # - Monitor connection observes pg_blocking_pids to prove Thread B is
            #   actively blocked on Thread A's projects(P) lock BEFORE _assert_active_fence
            #   can execute (reversing to op-first would enter _assert_active_fence first
            #   and deadlock with Thread A!).
            a_holds_project = threading.Event()
            release_a = threading.Event()
            b_entered_fence = threading.Event()
            a_pid_holder: list[int] = []

            class _LockProbeDocRepo(SqlDocumentRepository):
                def _lock_project_row_for_current_version_update(
                    self,
                    connection,
                    *,
                    tenant_id: str,
                    project_id: str,
                ) -> None:
                    super()._lock_project_row_for_current_version_update(
                        connection,
                        tenant_id=tenant_id,
                        project_id=project_id,
                    )
                    a_pid = int(
                        connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
                    )
                    a_pid_holder.append(a_pid)
                    a_holds_project.set()
                    release_a.wait(timeout=5.0)

            class _LockProbeCompletionRepo(SqlCaptureCompletionRepository):
                def _assert_active_fence(self, *args, **kwargs):
                    b_entered_fence.set()
                    return super()._assert_active_fence(*args, **kwargs)

            probe_doc_repo = _LockProbeDocRepo(
                engine=engine,
                artifact_store=LocalArtifactStore(tmp_path / "artifacts"),
            )
            probe_completion_repo = _LockProbeCompletionRepo(engine=engine)
            deadlocks: list[BaseException] = []
            unexpected_errors: list[BaseException] = []

            def _thread_store_and_bind() -> str:
                try:
                    probe_doc_repo.store_document(
                        tenant_id=tenant_id,
                        project_id=project_id,
                        file_name=f"opt-{iteration}.pdf",
                        file_bytes=opt_pdf,
                        source_label="ประกาศเชิญชวน",
                        source_status_text="ประกาศเชิญชวน",
                        on_persisted_in_connection=lambda conn, doc, _created: (
                            completion_repo.record_stored_document_in_connection(
                                conn,
                                tenant_id=tenant_id,
                                project_id=project_id,
                                operation_id=op.id,
                                obligation_key="ob-optional",
                                document_id=doc.id,
                                bound_sha256=doc.sha256,
                                document_type=doc.document_type,
                                document_phase=doc.document_phase,
                                claim_token=op.claim_token or "",
                                fence_version=op.fence_version,
                                now=t0,
                            )
                        ),
                    )
                    return "stored"
                except BaseException as exc:
                    if isinstance(exc, DeadlockDetected) or isinstance(
                        getattr(exc, "orig", None), DeadlockDetected
                    ):
                        deadlocks.append(exc)
                    else:
                        unexpected_errors.append(exc)
                    return "error"

            def _thread_finalize() -> str:
                a_holds_project.wait(timeout=5.0)
                try:
                    finalized = probe_completion_repo.finalize_verified_operation(
                        tenant_id=tenant_id,
                        project_id=project_id,
                        operation_id=op.id,
                        claim_token=op.claim_token or "",
                        fence_version=op.fence_version,
                        verified_snapshots={"ob-required": snapshot},
                        now=t0,
                    )
                    assert finalized.status is CaptureCompletionStatus.COMPLETED
                    return "finalized"
                except BaseException as exc:
                    if isinstance(exc, DeadlockDetected) or isinstance(
                        getattr(exc, "orig", None), DeadlockDetected
                    ):
                        deadlocks.append(exc)
                    else:
                        unexpected_errors.append(exc)
                    return "error"

            with ThreadPoolExecutor(max_workers=2) as executor:
                fut_a = executor.submit(_thread_store_and_bind)
                fut_b = executor.submit(_thread_finalize)
                assert a_holds_project.wait(timeout=5.0)
                a_pid = a_pid_holder[0]

                observed_blocked = False
                deadline = time.monotonic() + 3.0
                with (
                    connect(migrated_db_url, autocommit=True) as mon_conn,
                    mon_conn.cursor() as mon_cur,
                ):
                    while time.monotonic() < deadline:
                        mon_cur.execute(
                            """
                            SELECT pid
                            FROM pg_stat_activity
                            WHERE datname = current_database()
                              AND pid <> pg_backend_pid()
                              AND %s = ANY(pg_blocking_pids(pid))
                            """,
                            (a_pid,),
                        )
                        if mon_cur.fetchone() is not None:
                            observed_blocked = True
                            break
                        time.sleep(0.01)

                fence_entered_while_blocked = b_entered_fence.is_set()
                release_a.set()
                outcome_a = fut_a.result(timeout=20)
                outcome_b = fut_b.result(timeout=20)

            assert observed_blocked, (
                f"Expected finalize_verified_operation to block on projects(P) lock (iter {iteration})"
            )
            assert not fence_entered_while_blocked, (
                "finalize_verified_operation entered _assert_active_fence before acquiring projects(P) lock"
            )
            assert deadlocks == [], (
                f"DeadlockDetected on iteration {iteration}: {deadlocks}"
            )
            assert unexpected_errors == [], f"Unexpected errors: {unexpected_errors}"
            assert outcome_a == "stored"
            assert outcome_b == "finalized"
    finally:
        engine.dispose()


def test_tc10_missing_and_cross_tenant_project_rejected_with_keyerror_and_http_404(
    migrated_db_url: str, tmp_path: Path
) -> None:
    """T-C10: Missing/cross-tenant project_id raises KeyError with 0 rows/blobs and HTTP 404 via API."""
    tenant_a, _project_a = _seed_tenant_and_project(
        migrated_db_url, project_number="69109100001"
    )
    _tenant_b, project_b = _seed_tenant_and_project(
        migrated_db_url, project_number="69109100002"
    )
    nonexistent_project_id = str(uuid4())
    artifact_root = tmp_path / "artifacts"
    counting_store = _CountingArtifactStore(artifact_root)

    engine = create_engine(normalize_database_url(migrated_db_url), future=True)
    try:
        repo = SqlDocumentRepository(engine=engine, artifact_store=counting_store)
        sample_pdf = valid_pdf("tc10-rejected-pdf")

        # 1. Nonexistent project_id raises KeyError(project_id), 0 rows, 0 blobs
        with pytest.raises(KeyError) as exc_missing:
            repo.store_document(
                tenant_id=tenant_a,
                project_id=nonexistent_project_id,
                file_name="missing-proj.pdf",
                file_bytes=sample_pdf,
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
            )
        assert exc_missing.value.args == (nonexistent_project_id,)

        # 2. Cross-tenant project_id raises KeyError(project_b), 0 rows, 0 blobs
        with pytest.raises(KeyError) as exc_cross:
            repo.store_document(
                tenant_id=tenant_a,
                project_id=project_b,
                file_name="cross-tenant-proj.pdf",
                file_bytes=sample_pdf,
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
            )
        assert exc_cross.value.args == (project_b,)

        assert counting_store.put_bytes_calls == 0
        with engine.connect() as conn:
            doc_count = conn.execute(
                text("SELECT COUNT(*) FROM public.documents")
            ).scalar_one()
        assert doc_count == 0
    finally:
        engine.dispose()

    # 3. API route maps KeyError from store_document to HTTP 404 (not 500)
    app = create_test_app(
        database_url=migrated_db_url,
        artifact_root=tmp_path / "api_artifacts",
        auth_required=False,
        background_runtime_mode="external",
    )
    try:
        client = TestClient(app)
        encoded = base64.b64encode(valid_pdf("tc10-api-pdf")).decode("ascii")
        for target_project_id in (nonexistent_project_id, project_b):
            resp = client.post(
                "/v1/documents/ingest",
                json={
                    "tenant_id": tenant_a,
                    "project_id": target_project_id,
                    "file_name": "api-reject.pdf",
                    "content_base64": encoded,
                    "source_label": "เอกสารประกวดราคา",
                    "source_status_text": "ประกาศเชิญชวน",
                },
            )
            assert resp.status_code == 404, resp.text
            assert resp.json()["detail"] == "project not found"

        # M3: Unrelated KeyError (e.g., missing operation_id or obligation_key)
        # MUST NOT be misclassified as HTTP 404 "project not found".
        original_ingest = app.state.document_ingest_service.ingest_document
        try:

            def _raise_unrelated_keyerror(**_kwargs):
                raise KeyError("unrelated-capture-operation-id")

            app.state.document_ingest_service.ingest_document = (
                _raise_unrelated_keyerror
            )
            non_raising_client = TestClient(app, raise_server_exceptions=False)
            unrelated_resp = non_raising_client.post(
                "/v1/documents/ingest",
                json={
                    "tenant_id": tenant_a,
                    "project_id": nonexistent_project_id,
                    "file_name": "api-unrelated.pdf",
                    "content_base64": encoded,
                    "source_label": "เอกสารประกวดราคา",
                    "source_status_text": "ประกาศเชิญชวน",
                },
            )
            assert unrelated_resp.status_code == 500
        finally:
            app.state.document_ingest_service.ingest_document = original_ingest
    finally:
        create_shared_engine(migrated_db_url).dispose()


def test_h1_sqlite_savepoint_does_not_commit_prematurely_on_callback_failure(
    tmp_path: Path,
) -> None:
    """H1: SQLite savepoint must not prematurely commit metadata when a callback fails."""
    fs_root = tmp_path / "fs_repo"
    repo = FilesystemDocumentRepository(fs_root)
    tenant_id = str(uuid4())
    project_id = str(uuid4())

    def _blob_files(root: Path) -> set[Path]:
        return {p for p in root.rglob("*") if p.is_file() and p.suffix != ".sqlite3"}

    def _boom(_conn, _doc, _created) -> None:
        raise RuntimeError("sqlite_callback_boom")

    # 1. Initial insert failure must roll back completely (0 rows, 0 blobs)
    with pytest.raises(RuntimeError, match="sqlite_callback_boom"):
        repo.store_document(
            tenant_id=tenant_id,
            project_id=project_id,
            file_name="init-fail.pdf",
            file_bytes=valid_pdf("h1-initial-fail"),
            source_label="เอกสารประกวดราคา",
            source_status_text="ประกาศเชิญชวน",
            on_persisted_in_connection=_boom,
        )
    assert repo.list_documents(tenant_id, project_id) == []
    assert _blob_files(fs_root) == set()

    # 2. Store v1 cleanly, then fail supersession v2 in callback -> v1 remains sole current
    v1 = repo.store_document(
        tenant_id=tenant_id,
        project_id=project_id,
        file_name="v1.pdf",
        file_bytes=valid_pdf("h1-v1"),
        source_label="เอกสารประกวดราคา",
        source_status_text="ประกาศเชิญชวน",
    )
    blobs_after_v1 = _blob_files(fs_root)
    assert len(blobs_after_v1) == 1

    with pytest.raises(RuntimeError, match="sqlite_callback_boom"):
        repo.store_document(
            tenant_id=tenant_id,
            project_id=project_id,
            file_name="v2-fail.pdf",
            file_bytes=valid_pdf("h1-v2-fail"),
            source_label="เอกสารประกวดราคา",
            source_status_text="ประกาศเชิญชวน",
            on_persisted_in_connection=_boom,
        )

    docs = repo.list_documents(tenant_id, project_id)
    assert len(docs) == 1
    assert docs[0].id == v1.document.id
    assert docs[0].is_current is True
    assert _blob_files(fs_root) == blobs_after_v1

    # 3. Also verify injected SQLite engine directly (not just shared engine)
    injected_engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'injected.sqlite3'}", future=True
    )
    injected_artifacts = tmp_path / "injected_artifacts"
    try:
        injected_repo = SqlDocumentRepository(
            engine=injected_engine,
            artifact_store=LocalArtifactStore(injected_artifacts),
            bootstrap_schema=True,
        )
        with pytest.raises(RuntimeError, match="sqlite_callback_boom"):
            injected_repo.store_document(
                tenant_id=tenant_id,
                project_id=project_id,
                file_name="injected-fail.pdf",
                file_bytes=valid_pdf("h1-injected-fail"),
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
                on_persisted_in_connection=_boom,
            )
        assert injected_repo.list_documents(tenant_id, project_id) == []
        assert _blob_files(injected_artifacts) == set()
    finally:
        injected_engine.dispose()


def test_h2_finalize_rejects_lease_expired_while_waiting_on_project_lock(
    migrated_db_url: str, tmp_path: Path
) -> None:
    """H2/MEDIUM-1: finalize_verified_operation (now=None) rejects a lease that expires while waiting on projects FOR UPDATE."""
    tenant_id, project_id = _seed_tenant_and_project(
        migrated_db_url, project_number="69109102001"
    )
    engine = create_engine(normalize_database_url(migrated_db_url), future=True)
    try:
        doc_repo = SqlDocumentRepository(
            engine=engine,
            artifact_store=LocalArtifactStore(tmp_path / "artifacts"),
        )
        completion_repo = SqlCaptureCompletionRepository(engine=engine)
        project_repo = SqlProjectRepository(engine=engine)

        pdf_bytes = valid_pdf("h2-lease-expiry")
        val = validate_artifact(pdf_bytes, file_name="h2.pdf")
        # Short real-time lease (0.35s) using live DB clock (now=None)
        op, _ = completion_repo.reserve_operation(
            tenant_id=tenant_id,
            project_id=project_id,
            operation_key="h2-lease-expiry-op",
            obligations=(
                CaptureObligationInput(
                    obligation_key="ob-req",
                    target_key="เอกสารประกวดราคา",
                    required=True,
                    target_status="valid",
                    expected_sha256=val.sha256,
                    expected_size_bytes=val.size_bytes,
                    expected_format=val.format,
                    expected_file_name="h2.pdf",
                    expected_document_type=DocumentType.TOR,
                    expected_document_phase=DocumentPhase.FINAL,
                ),
            ),
            collection_complete=True,
            promotion_eligible=True,
            requires_audit=False,
            claim_owner="worker-h2",
            lease_seconds=0.35,
            now=None,
        )
        stored = doc_repo.store_document(
            tenant_id=tenant_id,
            project_id=project_id,
            file_name="h2.pdf",
            file_bytes=pdf_bytes,
            source_label="เอกสารประกวดราคา",
            source_status_text="ประกาศเชิญชวน",
            on_persisted_in_connection=lambda conn, doc, _created: (
                completion_repo.record_stored_document_in_connection(
                    conn,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    operation_id=op.id,
                    obligation_key="ob-req",
                    document_id=doc.id,
                    bound_sha256=doc.sha256,
                    document_type=doc.document_type,
                    document_phase=doc.document_phase,
                    claim_token=op.claim_token or "",
                    fence_version=op.fence_version,
                    now=None,
                )
            ),
        )
        snapshot = VerifiedBindingSnapshot(
            obligation_key="ob-req",
            document_id=stored.document.id,
            sha256=stored.document.sha256,
            storage_key=stored.document.storage_key,
            size_bytes=stored.document.size_bytes,
            verified_format=val.format,
        )

        # Hold projects(P) FOR UPDATE across the lease expiration window while
        # finalize_verified_operation (now=None) blocks on the lock.
        with connect(migrated_db_url) as lock_conn, lock_conn.cursor() as lock_cur:
            lock_cur.execute(
                "SELECT pg_backend_pid(), id FROM public.projects WHERE tenant_id = %s AND id = %s FOR UPDATE",
                (tenant_id, project_id),
            )
            lock_pid = int(lock_cur.fetchone()[0])

            def _run_finalize():
                return completion_repo.finalize_verified_operation(
                    tenant_id=tenant_id,
                    project_id=project_id,
                    operation_id=op.id,
                    claim_token=op.claim_token or "",
                    fence_version=op.fence_version,
                    verified_snapshots={"ob-req": snapshot},
                    now=None,
                )

            with ThreadPoolExecutor(max_workers=1) as executor:
                fut = executor.submit(_run_finalize)
                try:
                    # Wait until finalize is actively blocked on our project lock
                    deadline = time.monotonic() + 3.0
                    blocked = False
                    with (
                        connect(migrated_db_url, autocommit=True) as mon_conn,
                        mon_conn.cursor() as mon_cur,
                    ):
                        while time.monotonic() < deadline:
                            mon_cur.execute(
                                """
                                SELECT 1 FROM pg_stat_activity
                                WHERE datname = current_database()
                                  AND pid <> pg_backend_pid()
                                  AND %s = ANY(pg_blocking_pids(pid))
                                """,
                                (lock_pid,),
                            )
                            if mon_cur.fetchone() is not None:
                                blocked = True
                                break
                            time.sleep(0.01)
                    assert blocked, "finalize did not block on projects FOR UPDATE"
                    # Hold past the 0.35s lease expiration before releasing the lock
                    time.sleep(0.45)
                finally:
                    # Always release the project lock before executor.shutdown(wait=True)
                    # so a monitoring failure can never hang teardown.
                    lock_conn.rollback()

                with pytest.raises(CaptureCompletionFenceError, match="lease_expired"):
                    fut.result(timeout=10)

        # Verify operation, bindings, and project state are completely unchanged
        refreshed_op = completion_repo.get_operation(
            tenant_id=tenant_id, operation_id=op.id
        )
        assert refreshed_op is not None
        assert refreshed_op.status is CaptureCompletionStatus.RESERVED
        assert all(b.verified_at is None for b in refreshed_op.bindings)
        refreshed_project = project_repo.get_project(
            tenant_id=tenant_id, project_id=project_id
        )
        assert refreshed_project is not None
        assert refreshed_project.project_state is ProjectState.OPEN_INVITATION
    finally:
        engine.dispose()


def test_h3_failed_ingest_cleanup_preserves_shared_cross_phase_and_retry_artifacts(
    migrated_db_url: str, tmp_path: Path
) -> None:
    """H3: Failed ingest cleanup never deletes a blob referenced by another phase or a concurrent retry."""
    tenant_id, project_id = _seed_tenant_and_project(
        migrated_db_url, project_number="69109103001"
    )
    artifact_root = tmp_path / "artifacts"
    store = LocalArtifactStore(artifact_root)
    shared_bytes = valid_pdf("h3-shared-phase-bytes")

    engine = create_engine(normalize_database_url(migrated_db_url), future=True)
    try:
        repo = SqlDocumentRepository(engine=engine, artifact_store=store)
        # 1. Commit identical bytes + filename in public_hearing phase
        hearing = repo.store_document(
            tenant_id=tenant_id,
            project_id=project_id,
            file_name="same-tor.pdf",
            file_bytes=shared_bytes,
            source_label="ร่างขอบเขตของงาน",
            source_status_text="เปิดรับฟังคำวิจารณ์",
        )
        assert hearing.created is True

        # Fail the second ingest (final phase, same bytes & filename -> same blob_key)
        with pytest.raises(RuntimeError, match="final_phase_fail"):
            repo.store_document(
                tenant_id=tenant_id,
                project_id=project_id,
                file_name="same-tor.pdf",
                file_bytes=shared_bytes,
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
                on_persisted_in_connection=lambda _c, _d, _cr: (_ for _ in ()).throw(
                    RuntimeError("final_phase_fail")
                ),
            )
        # First committed artifact MUST remain readable
        assert store.get_bytes(hearing.document.storage_key) == shared_bytes

        # 2. Simulate an identical retry committing right between rollback and failed-write cleanup
        retry_bytes = valid_pdf("h3-concurrent-retry-bytes")

        class _RetryBeforeCleanupRepo(SqlDocumentRepository):
            def _cleanup_failed_write_blobs(self, **kwargs) -> int:
                # Commit the identical document on a separate call before cleanup runs
                repo.store_document(
                    tenant_id=tenant_id,
                    project_id=project_id,
                    file_name="retry-tor.pdf",
                    file_bytes=retry_bytes,
                    source_label="ประกาศเชิญชวน",
                    source_status_text="ประกาศเชิญชวน",
                )
                return super()._cleanup_failed_write_blobs(**kwargs)

        racy_repo = _RetryBeforeCleanupRepo(engine=engine, artifact_store=store)
        with pytest.raises(RuntimeError, match="first_attempt_failed"):
            racy_repo.store_document(
                tenant_id=tenant_id,
                project_id=project_id,
                file_name="retry-tor.pdf",
                file_bytes=retry_bytes,
                source_label="ประกาศเชิญชวน",
                source_status_text="ประกาศเชิญชวน",
                on_persisted_in_connection=lambda _c, _d, _cr: (_ for _ in ()).throw(
                    RuntimeError("first_attempt_failed")
                ),
            )

        committed = [
            d
            for d in repo.list_documents(tenant_id, project_id)
            if d.file_name == "retry-tor.pdf"
        ]
        assert len(committed) == 1
        assert store.get_bytes(committed[0].storage_key) == retry_bytes
    finally:
        engine.dispose()


def test_m2_shared_pool_two_connections_no_exhaustion_with_tenant_storage_resolver(
    migrated_db_url: str, tmp_path: Path
) -> None:
    """M2: Concurrent same-project ingests with real TenantArtifactStoreResolver do not exhaust a 2-connection shared pool."""
    tenant_id, project_id = _seed_tenant_and_project(
        migrated_db_url, project_number="69109104001"
    )
    shared_engine = create_engine(
        normalize_database_url(migrated_db_url),
        future=True,
        pool_size=2,
        max_overflow=0,
        pool_timeout=3,
    )
    try:
        admin_repo = SqlAdminRepository(engine=shared_engine)
        managed_store = LocalArtifactStore(tmp_path / "artifacts")
        resolver = TenantArtifactStoreResolver(
            admin_repository=admin_repo,
            managed_artifact_store=managed_store,
        )
        start_barrier = threading.Barrier(2)
        pause_event = threading.Event()

        class _OverlappingResolvedRepo(SqlDocumentRepository):
            def _find_current_same_class(self, **kwargs):
                res = super()._find_current_same_class(**kwargs)
                pause_event.wait(timeout=0.08)
                return res

        doc_repo = _OverlappingResolvedRepo(
            engine=shared_engine,
            artifact_store=managed_store,
            artifact_store_resolver=resolver,
        )
        payloads = [
            ("m2-v1.pdf", valid_pdf("m2-pool-v1")),
            ("m2-v2.pdf", valid_pdf("m2-pool-v2")),
        ]

        def _ingest(item: tuple[str, bytes]):
            fname, fbytes = item
            start_barrier.wait(timeout=10)
            return doc_repo.store_document(
                tenant_id=tenant_id,
                project_id=project_id,
                file_name=fname,
                file_bytes=fbytes,
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(_ingest, payloads))

        assert all(r.created for r in results)
        docs = doc_repo.list_documents(tenant_id, project_id)
        assert len(docs) == 2
        assert sum(1 for d in docs if d.is_current) == 1
    finally:
        shared_engine.dispose()


def test_l1_find_current_same_class_deterministic_id_tiebreaker(
    staged_041_db_url: str, tmp_path: Path
) -> None:
    """L1: _find_current_same_class selects the greatest UUID deterministically when created_at ties."""
    tenant_id, project_id = _seed_tenant_and_project(
        staged_041_db_url, project_number="69109105001"
    )
    low_id = "00000000-0000-4000-8000-000000000001"
    high_id = "ffffffff-ffff-4fff-8fff-ffffffffffff"
    tied_ts = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)

    engine = create_engine(normalize_database_url(staged_041_db_url), future=True)
    try:
        repo = SqlDocumentRepository(
            engine=engine,
            artifact_store=LocalArtifactStore(tmp_path / "artifacts"),
        )
        for insertion_order in ((low_id, high_id), (high_id, low_id)):
            with connect(staged_041_db_url) as conn, conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM public.documents WHERE tenant_id = %s AND project_id = %s",
                    (tenant_id, project_id),
                )
                for idx, doc_id in enumerate(insertion_order):
                    cur.execute(
                        """
                        INSERT INTO public.documents (
                            id, tenant_id, project_id, file_name, sha256, storage_key,
                            document_type, document_phase, is_current, created_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, 'tor', 'final', TRUE, %s)
                        """,
                        (
                            doc_id,
                            tenant_id,
                            project_id,
                            f"tie-{idx}.pdf",
                            hashlib.sha256(f"tie-{doc_id}".encode()).hexdigest(),
                            f"local/tie-{doc_id}.pdf",
                            tied_ts,
                        ),
                    )
                conn.commit()

            with engine.connect() as conn:
                chosen = repo._find_current_same_class(
                    connection=conn,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    document_type=DocumentType.TOR,
                    document_phase=DocumentPhase.FINAL,
                )
            assert chosen is not None
            assert chosen.id == high_id
    finally:
        engine.dispose()
