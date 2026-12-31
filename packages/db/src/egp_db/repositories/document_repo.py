"""Compatibility facade for document repository persistence."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import logging
from pathlib import Path
import threading

from sqlalchemy import and_, create_engine, or_, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool

from egp_crawler_core.document_hasher import hash_file
from egp_db.artifact_store import (
    ArtifactStore,
    LocalArtifactStore,
    S3ArtifactStore,
    SupabaseArtifactStore,
)
from egp_db.connection import create_shared_engine
from egp_db.db_utils import normalize_database_url, normalize_uuid_string
from egp_db.tenant_storage_resolver import (
    ResolvedArtifactStore,
    ResolvedDocumentWritePlan,
    TenantArtifactStoreResolver,
)
from egp_document_classifier.classifier import (
    classify_document as _classify_document_impl,
)
from egp_shared_types.enums import DocumentPhase, DocumentType, ProjectState

from .document_delivery import DocumentDeliveryMixin
from .document_diffs import DocumentDiffMixin
from .document_models import (
    DocumentArtifactReadError,
    DocumentArtifactUnverifiedError,
    DocumentContentResult,
    DocumentContentStream,
    DocumentDiffRecord,
    DocumentRecord,
    DocumentReviewDetail,
    DocumentReviewEventRecord,
    DocumentReviewPage,
    StoreDocumentResult,
)
from .document_persistence import DocumentPersistenceMixin
from .document_reviews import DocumentReviewMixin
from .document_schema import (
    DOCUMENTS_TABLE,
    DOCUMENT_DIFFS_TABLE,
    DOCUMENT_DIFF_REVIEWS_TABLE,
    DOCUMENT_REVIEW_EVENTS_TABLE,
    METADATA,
)
from .document_utils import _sanitize_file_name, build_document_record

logger = logging.getLogger(__name__)

_BLOB_LOCKS_GUARD = threading.Lock()
_IN_PROCESS_BLOB_LOCKS: dict[str, threading.RLock] = {}
_THREAD_BLOB_LOCK_STATE = threading.local()


def _thread_held_pg_lock_keys() -> set[tuple[int, str]]:
    held = getattr(_THREAD_BLOB_LOCK_STATE, "held_pg_locks", None)
    if held is None:
        held = set()
        _THREAD_BLOB_LOCK_STATE.held_pg_locks = held
    return held


def _get_in_process_blob_lock(lock_key: str) -> threading.RLock:
    with _BLOB_LOCKS_GUARD:
        lock = _IN_PROCESS_BLOB_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.RLock()
            _IN_PROCESS_BLOB_LOCKS[lock_key] = lock
        return lock


def _advisory_lock_id(lock_key: str) -> int:
    digest = hashlib.sha256(lock_key.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


@dataclass(slots=True)
class _ScopedStoreClassification:
    label: str
    source_status_text: str
    source_page_text: str
    project_state: str | None
    file_name: str
    parent_section_label: str
    source_target_key: str
    observed_phase_context: str
    original_file_name: str
    consumed: bool = False


_SCOPED_CLASSIFICATION_PROVENANCE: ContextVar[_ScopedStoreClassification | None] = (
    ContextVar("_SCOPED_CLASSIFICATION_PROVENANCE", default=None)
)


def classify_document(
    *,
    label: str,
    source_status_text: str = "",
    source_page_text: str = "",
    project_state: ProjectState | str | None = None,
    file_name: str = "",
    parent_section_label: str = "",
    source_target_key: str = "",
    observed_phase_context: str | None = None,
    original_file_name: str = "",
) -> tuple[DocumentType, DocumentPhase]:
    has_explicit_provenance = bool(
        parent_section_label
        or source_target_key
        or original_file_name
        or (observed_phase_context is not None and observed_phase_context != "")
    )
    scoped = _SCOPED_CLASSIFICATION_PROVENANCE.get()
    if (
        not has_explicit_provenance
        and scoped is not None
        and not scoped.consumed
        and label == scoped.label
        and source_status_text == scoped.source_status_text
        and source_page_text == scoped.source_page_text
        and project_state == scoped.project_state
        and file_name == scoped.file_name
    ):
        scoped.consumed = True
        return _classify_document_impl(
            label=label,
            source_status_text=source_status_text,
            source_page_text=source_page_text,
            project_state=project_state,
            file_name=file_name,
            parent_section_label=scoped.parent_section_label,
            source_target_key=scoped.source_target_key,
            observed_phase_context=scoped.observed_phase_context,
            original_file_name=scoped.original_file_name,
        )
    return _classify_document_impl(
        label=label,
        source_status_text=source_status_text,
        source_page_text=source_page_text,
        project_state=project_state,
        file_name=file_name,
        parent_section_label=parent_section_label,
        source_target_key=source_target_key,
        observed_phase_context=observed_phase_context,
        original_file_name=original_file_name,
    )


class _ReferenceGuardedArtifactStore:
    """Proxy ArtifactStore preventing rollback cleanup from deleting referenced blobs.

    Optional store capabilities (such as ``iter_bytes`` and ``exists``) are NOT
    defined on this proxy so duck-typed capability probes in delivery/persistence
    accurately reflect the wrapped delegate via ``__getattr__``.
    """

    def __init__(
        self,
        delegate: ArtifactStore,
        *,
        engine: Engine,
        tenant_id: str | None = None,
        provider: str = "managed",
        encode_storage_key: Callable[[str], str] | None = None,
        open_read_connection: Callable[[], object] | None = None,
    ) -> None:
        self._delegate = delegate
        self._engine = engine
        self._tenant_id = (
            normalize_uuid_string(tenant_id) if tenant_id is not None else None
        )
        self._provider = provider
        self._encode_storage_key = encode_storage_key
        self._open_read_connection_cb = open_read_connection
        self._pg_read_engine: Engine | None = None
        self._pg_read_engine_lock = threading.Lock()

    def _open_read_connection(self):
        if self._open_read_connection_cb is not None:
            return self._open_read_connection_cb()
        if (
            isinstance(self._engine, Engine)
            and self._engine.dialect.name == "postgresql"
            and "connect" not in getattr(self._engine, "__dict__", {})
            and (self._engine.url.database or self._engine.url.host)
        ):
            if self._pg_read_engine is None:
                with self._pg_read_engine_lock:
                    if self._pg_read_engine is None:
                        self._pg_read_engine = create_engine(
                            self._engine.url,
                            poolclass=NullPool,
                            isolation_level="AUTOCOMMIT",
                            future=True,
                        )
            return self._pg_read_engine.connect()
        return self._engine.connect()

    def put_bytes(
        self, *, key: str, data: bytes, content_type: str | None = None
    ) -> str:
        return self._delegate.put_bytes(key=key, data=data, content_type=content_type)

    def get_bytes(self, key: str) -> bytes:
        return self._delegate.get_bytes(key)

    def download_url(self, key: str, *, expires_in: int = 300) -> str:
        return self._delegate.download_url(key, expires_in=expires_in)

    def _infer_tenant_id_from_key(self, key: str) -> str | None:
        if self._tenant_id is not None:
            return self._tenant_id
        parts = str(key or "").split("/")
        if len(parts) >= 2 and parts[0] == "tenants" and parts[1]:
            try:
                return normalize_uuid_string(parts[1])
            except ValueError:
                return None
        return None

    def delete(self, key: str) -> None:
        encoded = (
            self._encode_storage_key(key)
            if self._encode_storage_key is not None
            else key
        )
        tenant_id = self._infer_tenant_id_from_key(key)
        if self._provider != "managed":
            key_predicate = DOCUMENTS_TABLE.c.storage_key == encoded
        else:
            candidate_keys = [key]
            if encoded and encoded not in candidate_keys:
                candidate_keys.append(encoded)
            key_predicate = or_(
                DOCUMENTS_TABLE.c.storage_key.in_(candidate_keys),
                DOCUMENTS_TABLE.c.managed_backup_storage_key.in_(candidate_keys),
            )
        where_clause = (
            and_(DOCUMENTS_TABLE.c.tenant_id == tenant_id, key_predicate)
            if tenant_id is not None
            else key_predicate
        )
        with self._open_read_connection() as connection:
            referenced = connection.execute(
                select(DOCUMENTS_TABLE.c.id).where(where_clause).limit(1)
            ).first()
        if referenced is not None:
            logger.warning(
                "Skipped artifact cleanup delete for still-referenced key %s",
                key,
                extra={
                    "egp_event": "document_store_cleanup_skipped_referenced_blob",
                    "tenant_id": tenant_id,
                    "provider": self._provider,
                    "storage_key": key,
                    "referenced_document_id": str(referenced[0]),
                },
            )
            return
        self._delegate.delete(key)

    def __getattr__(self, name: str):
        return getattr(self._delegate, name)


__all__ = [
    "DOCUMENTS_TABLE",
    "DOCUMENT_DIFFS_TABLE",
    "DOCUMENT_DIFF_REVIEWS_TABLE",
    "DOCUMENT_REVIEW_EVENTS_TABLE",
    "METADATA",
    "DocumentArtifactReadError",
    "DocumentArtifactUnverifiedError",
    "DocumentContentResult",
    "DocumentContentStream",
    "DocumentDiffRecord",
    "DocumentRecord",
    "DocumentReviewDetail",
    "DocumentReviewEventRecord",
    "DocumentReviewPage",
    "FilesystemDocumentRepository",
    "SqlDocumentRepository",
    "StoreDocumentResult",
    "build_document_record",
    "classify_document",
    "create_artifact_store",
    "create_document_repository",
    "hash_file",
]


class SqlDocumentRepository(
    DocumentPersistenceMixin,
    DocumentDiffMixin,
    DocumentReviewMixin,
    DocumentDeliveryMixin,
):
    """Relational document metadata repository with pluggable blob storage."""

    def __init__(
        self,
        *,
        database_url: str | None = None,
        artifact_store: ArtifactStore,
        artifact_store_resolver: TenantArtifactStoreResolver | None = None,
        engine: Engine | None = None,
        bootstrap_schema: bool = False,
    ) -> None:
        if engine is None and database_url is None:
            raise ValueError("database_url or engine is required")
        normalized_url = (
            normalize_database_url(database_url) if database_url is not None else None
        )
        self._database_url = normalized_url
        self._engine = engine or create_shared_engine(normalized_url or "")
        self._pg_lock_engine: Engine | None = None
        self._pg_lock_engine_lock = threading.Lock()
        self._artifact_store = (
            artifact_store
            if isinstance(artifact_store, _ReferenceGuardedArtifactStore)
            else _ReferenceGuardedArtifactStore(
                artifact_store,
                engine=self._engine,
                provider="managed",
                open_read_connection=self._open_guard_read_connection,
            )
        )
        self._artifact_store_resolver = artifact_store_resolver
        if bootstrap_schema:
            self._ensure_schema()

    def _wrap_resolved_store(
        self, target: ResolvedArtifactStore, *, tenant_id: str
    ) -> ResolvedArtifactStore:
        raw_store = (
            target.store._delegate
            if isinstance(target.store, _ReferenceGuardedArtifactStore)
            else target.store
        )
        return ResolvedArtifactStore(
            provider=target.provider,
            store=_ReferenceGuardedArtifactStore(
                raw_store,
                engine=self._engine,
                tenant_id=tenant_id,
                provider=target.provider,
                encode_storage_key=target.encode_storage_key,
                open_read_connection=self._open_guard_read_connection,
            ),
        )

    def _resolve_document_write_plan(
        self, *, tenant_id: str
    ) -> ResolvedDocumentWritePlan:
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        plan = super()._resolve_document_write_plan(tenant_id=normalized_tenant_id)
        return ResolvedDocumentWritePlan(
            primary=self._wrap_resolved_store(
                plan.primary, tenant_id=normalized_tenant_id
            ),
            managed_backup=(
                self._wrap_resolved_store(
                    plan.managed_backup, tenant_id=normalized_tenant_id
                )
                if plan.managed_backup is not None
                else None
            ),
        )

    def _open_pg_lock_connection(self):
        # Use a dedicated NullPool AUTOCOMMIT engine for real SQLAlchemy PostgreSQL
        # engines so advisory lock checkout never starves bounded pools (including
        # pool_size=1, max_overflow=0) and never leaves an idle-in-transaction session.
        # Fall back to self._engine.connect() for test doubles or monkeypatched connect.
        if (
            isinstance(self._engine, Engine)
            and "connect" not in getattr(self._engine, "__dict__", {})
            and (self._engine.url.database or self._engine.url.host)
        ):
            if self._pg_lock_engine is None:
                with self._pg_lock_engine_lock:
                    if self._pg_lock_engine is None:
                        self._pg_lock_engine = create_engine(
                            self._engine.url,
                            poolclass=NullPool,
                            isolation_level="AUTOCOMMIT",
                            future=True,
                        )
            return self._pg_lock_engine.connect()
        return self._engine.connect()

    def _open_guard_read_connection(self):
        if self._engine.dialect.name == "postgresql":
            return self._open_pg_lock_connection()
        return self._engine.connect()

    @contextmanager
    def _coordinate_blob_key_write(
        self, *, tenant_id: str, project_id: str, file_name: str
    ):
        safe_name = _sanitize_file_name(file_name)
        lock_key = (
            f"egp:blob:{normalize_uuid_string(tenant_id)}:"
            f"{normalize_uuid_string(project_id)}:{safe_name}"
        )
        in_proc_lock = _get_in_process_blob_lock(lock_key)
        engine_lock_key = (id(self._engine), lock_key)
        lock_id = _advisory_lock_id(lock_key)
        # Acquire the per-key thread RLock FIRST so copied ContextVars across threads
        # can never bypass either in-process or PostgreSQL serialization.
        with in_proc_lock:
            held_pg_locks = _thread_held_pg_lock_keys()
            if engine_lock_key in held_pg_locks:
                yield
                return
            pg_lock_conn = None
            acquired_pg_lock = False
            if self._engine.dialect.name == "postgresql":
                pg_lock_conn = self._open_pg_lock_connection()
                try:
                    pg_lock_conn.execute(
                        text("SELECT pg_advisory_lock(:lock_id)"),
                        {"lock_id": lock_id},
                    )
                    if (
                        callable(getattr(pg_lock_conn, "in_transaction", None))
                        and pg_lock_conn.in_transaction()
                    ):
                        pg_lock_conn.commit()
                    acquired_pg_lock = True
                except BaseException:
                    pg_lock_conn.close()
                    raise
            held_pg_locks.add(engine_lock_key)
            try:
                yield
            finally:
                held_pg_locks.discard(engine_lock_key)
                if pg_lock_conn is not None:
                    try:
                        if acquired_pg_lock:
                            pg_lock_conn.execute(
                                text("SELECT pg_advisory_unlock(:lock_id)"),
                                {"lock_id": lock_id},
                            )
                            if (
                                callable(getattr(pg_lock_conn, "in_transaction", None))
                                and pg_lock_conn.in_transaction()
                            ):
                                pg_lock_conn.commit()
                    finally:
                        pg_lock_conn.close()

    def store_document(
        self,
        *,
        tenant_id: str,
        project_id: str,
        file_name: str,
        file_bytes: bytes,
        source_label: str,
        source_status_text: str,
        source_page_text: str = "",
        project_state: str | None = None,
        parent_section_label: str = "",
        source_target_key: str = "",
        observed_phase_context: str = "unknown",
        original_file_name: str = "",
        on_persisted_in_connection: Callable[[object, DocumentRecord, bool], None]
        | None = None,
    ) -> StoreDocumentResult:
        scoped = _ScopedStoreClassification(
            label=source_label,
            source_status_text=source_status_text,
            source_page_text=source_page_text,
            project_state=project_state,
            file_name=file_name,
            parent_section_label=parent_section_label,
            source_target_key=source_target_key,
            observed_phase_context=observed_phase_context or "unknown",
            original_file_name=original_file_name,
        )
        token = _SCOPED_CLASSIFICATION_PROVENANCE.set(scoped)
        try:
            with self._coordinate_blob_key_write(
                tenant_id=tenant_id,
                project_id=project_id,
                file_name=file_name,
            ):
                return super().store_document(
                    tenant_id=tenant_id,
                    project_id=project_id,
                    file_name=file_name,
                    file_bytes=file_bytes,
                    source_label=source_label,
                    source_status_text=source_status_text,
                    source_page_text=source_page_text,
                    project_state=project_state,
                    on_persisted_in_connection=on_persisted_in_connection,
                )
        finally:
            _SCOPED_CLASSIFICATION_PROVENANCE.reset(token)


class FilesystemDocumentRepository(SqlDocumentRepository):
    """Compatibility wrapper for local filesystem blob storage plus SQLite metadata."""

    def __init__(self, base_dir: Path | str) -> None:
        root = Path(base_dir)
        super().__init__(
            database_url=f"sqlite+pysqlite:///{root / 'document_metadata.sqlite3'}",
            artifact_store=LocalArtifactStore(root),
            bootstrap_schema=True,
        )


def create_document_repository(
    *,
    database_url: str,
    engine: Engine | None = None,
    storage_backend: str = "local",
    artifact_root: Path | str | None = None,
    s3_bucket: str | None = None,
    s3_prefix: str = "",
    s3_client=None,
    supabase_url: str | None = None,
    supabase_service_role_key: str | None = None,
    supabase_client=None,
    artifact_store_resolver: TenantArtifactStoreResolver | None = None,
    bootstrap_schema: bool = False,
) -> SqlDocumentRepository:
    artifact_store = create_artifact_store(
        storage_backend=storage_backend,
        artifact_root=artifact_root,
        s3_bucket=s3_bucket,
        s3_prefix=s3_prefix,
        s3_client=s3_client,
        supabase_url=supabase_url,
        supabase_service_role_key=supabase_service_role_key,
        supabase_client=supabase_client,
    )
    return SqlDocumentRepository(
        database_url=database_url,
        artifact_store=artifact_store,
        artifact_store_resolver=artifact_store_resolver,
        engine=engine,
        bootstrap_schema=bootstrap_schema,
    )


def create_artifact_store(
    *,
    storage_backend: str = "local",
    artifact_root: Path | str | None = None,
    s3_bucket: str | None = None,
    s3_prefix: str = "",
    s3_client=None,
    supabase_url: str | None = None,
    supabase_service_role_key: str | None = None,
    supabase_client=None,
) -> ArtifactStore:
    normalized_backend = storage_backend.strip().lower()
    if normalized_backend == "local":
        if artifact_root is None:
            raise ValueError("artifact_root is required for local artifact storage")
        return LocalArtifactStore(artifact_root)
    elif normalized_backend == "s3":
        if not s3_bucket:
            raise ValueError("s3_bucket is required for s3 artifact storage")
        return S3ArtifactStore(
            bucket=s3_bucket,
            prefix=s3_prefix,
            client=s3_client,
        )
    elif normalized_backend == "supabase":
        if not supabase_url:
            raise ValueError("supabase_url is required for supabase artifact storage")
        if not supabase_service_role_key:
            raise ValueError(
                "supabase_service_role_key is required for supabase artifact storage"
            )
        if not s3_bucket:
            raise ValueError(
                "artifact_bucket is required for supabase artifact storage"
            )
        return SupabaseArtifactStore(
            project_url=supabase_url,
            service_role_key=supabase_service_role_key,
            bucket=s3_bucket,
            prefix=s3_prefix,
            client=supabase_client,
        )
    else:
        raise ValueError(f"Unsupported storage backend: {storage_backend}")
