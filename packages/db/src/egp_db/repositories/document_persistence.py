"""Document metadata persistence operations."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
import logging
import mimetypes

from sqlalchemy import and_, desc, insert, or_, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from egp_db.artifact_store import ArtifactStore
from egp_db.db_utils import normalize_uuid_string
from egp_db.tenant_storage_resolver import (
    ResolvedDocumentWritePlan,
    decode_provider_storage_key,
    encode_provider_storage_key,
)
from egp_document_classifier.artifact_validation import (
    DEFAULT_POLICY,
    validate_artifact,
)
from egp_document_classifier.classifier import derive_artifact_bucket
from egp_document_classifier.diff_engine import ComparisonScope
from egp_shared_types.enums import (
    ArtifactBucket,
    ArtifactVerificationStatus,
    DocumentPhase,
    DocumentType,
)

from .document_models import (
    DocumentArtifactUnverifiedError,
    DocumentDiffRecord,
    DocumentRecord,
    StoreDocumentResult,
)
from .document_schema import DOCUMENTS_TABLE, DOCUMENT_DIFFS_TABLE, METADATA
from .document_utils import (
    _document_from_mapping,
    _sanitize_file_name,
    _to_db_timestamp,
    build_document_record,
)
from .project_schema import PROJECTS_TABLE


logger = logging.getLogger("egp_db.repositories.document_repo")


class ProjectNotFoundError(KeyError):
    """Raised when the target (tenant_id, project_id) parent project does not exist."""

    def __init__(self, project_id: str) -> None:
        super().__init__(project_id)
        self.project_id = project_id


class DocumentPersistenceMixin:
    def _ensure_schema(self) -> None:
        METADATA.create_all(self._engine)

    def _lock_project_row_for_current_version_update(
        self,
        connection: Connection,
        *,
        tenant_id: str,
        project_id: str,
    ) -> None:
        """Acquire a PostgreSQL FOR UPDATE lock on the parent project row.

        Establishes the global lock order ``projects`` -> ``documents`` ->
        ``capture_completion_operations`` so concurrent document ingests for
        the same project serialize current-version transitions and cannot
        AB-BA deadlock with capture completion finalization.
        """
        if connection.dialect.name != "postgresql":
            return
        locked_project_id = connection.execute(
            select(PROJECTS_TABLE.c.id)
            .where(
                and_(
                    PROJECTS_TABLE.c.tenant_id == tenant_id,
                    PROJECTS_TABLE.c.id == project_id,
                )
            )
            .limit(1)
            .with_for_update()
        ).scalar_one_or_none()
        if locked_project_id is None:
            raise ProjectNotFoundError(project_id)

    def _ensure_physical_sqlite_transaction(self, connection: Connection) -> None:
        """Ensure SQLite has an active physical BEGIN before entering a SAVEPOINT.

        Python's sqlite3 driver defers ``BEGIN`` until the first DML statement.
        Without an outer transaction, ``SAVEPOINT`` becomes the outermost
        SQLite transaction and ``RELEASE SAVEPOINT`` commits prematurely before
        diffs and ``on_persisted_in_connection`` execute.
        """
        if connection.dialect.name != "sqlite":
            return
        dbapi_conn = getattr(connection, "connection", None)
        driver_conn = getattr(dbapi_conn, "driver_connection", None)
        if driver_conn is not None and not getattr(driver_conn, "in_transaction", True):
            connection.exec_driver_sql("BEGIN")

    def _find_referenced_storage_keys(
        self,
        connection: Connection,
        *,
        tenant_id: str,
        project_id: str,
        candidate_keys: set[str],
    ) -> set[str]:
        if not candidate_keys:
            return set()
        rows = connection.execute(
            select(
                DOCUMENTS_TABLE.c.storage_key,
                DOCUMENTS_TABLE.c.managed_backup_storage_key,
            ).where(
                and_(
                    DOCUMENTS_TABLE.c.tenant_id == tenant_id,
                    DOCUMENTS_TABLE.c.project_id == project_id,
                    or_(
                        DOCUMENTS_TABLE.c.storage_key.in_(candidate_keys),
                        DOCUMENTS_TABLE.c.managed_backup_storage_key.in_(
                            candidate_keys
                        ),
                    ),
                )
            )
        ).all()
        referenced: set[str] = set()
        for storage_key, backup_key in rows:
            if storage_key is not None:
                referenced.add(str(storage_key))
            if backup_key is not None:
                referenced.add(str(backup_key))
        return referenced

    def _cleanup_failed_write_blobs(
        self,
        *,
        tenant_id: str,
        project_id: str,
        cleanup_targets: list[tuple[str, ArtifactStore, str]],
    ) -> int:
        if not cleanup_targets:
            return 0
        candidate_keys: set[str] = set()
        for provider, _, cleanup_storage_key in cleanup_targets:
            candidate_keys.add(cleanup_storage_key)
            candidate_keys.add(
                encode_provider_storage_key(provider, cleanup_storage_key)
            )
        with self._engine.begin() as cleanup_connection:
            try:
                self._lock_project_row_for_current_version_update(
                    cleanup_connection,
                    tenant_id=tenant_id,
                    project_id=project_id,
                )
            except ProjectNotFoundError:
                pass
            referenced_keys = self._find_referenced_storage_keys(
                cleanup_connection,
                tenant_id=tenant_id,
                project_id=project_id,
                candidate_keys=candidate_keys,
            )
            cleanup_count = 0
            for provider, cleanup_artifact_store, cleanup_storage_key in reversed(
                cleanup_targets
            ):
                encoded_cleanup_storage_key = encode_provider_storage_key(
                    provider, cleanup_storage_key
                )
                if (
                    cleanup_storage_key in referenced_keys
                    or encoded_cleanup_storage_key in referenced_keys
                ):
                    continue
                cleanup_artifact_store.delete(cleanup_storage_key)
                cleanup_count += 1
            return cleanup_count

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
        row = (
            connection.execute(
                select(DOCUMENTS_TABLE)
                .where(
                    and_(
                        DOCUMENTS_TABLE.c.tenant_id == tenant_id,
                        DOCUMENTS_TABLE.c.project_id == project_id,
                        DOCUMENTS_TABLE.c.sha256 == sha256,
                        DOCUMENTS_TABLE.c.document_type == document_type.value,
                        DOCUMENTS_TABLE.c.document_phase == document_phase.value,
                    )
                )
                .limit(1)
            )
            .mappings()
            .first()
        )
        return _document_from_mapping(row) if row is not None else None

    def _insert_document_metadata(
        self,
        connection,
        *,
        tenant_id: str,
        stored_document: DocumentRecord,
    ) -> tuple[DocumentRecord, bool]:
        statement = _dialect_insert(DOCUMENTS_TABLE, connection).values(
            id=stored_document.id,
            tenant_id=tenant_id,
            project_id=stored_document.project_id,
            file_name=stored_document.file_name,
            sha256=stored_document.sha256,
            storage_key=stored_document.storage_key,
            managed_backup_storage_key=stored_document.managed_backup_storage_key,
            document_type=stored_document.document_type.value,
            document_phase=stored_document.document_phase.value,
            source_label=stored_document.source_label,
            source_status_text=stored_document.source_status_text,
            size_bytes=stored_document.size_bytes,
            is_current=stored_document.is_current,
            supersedes_document_id=stored_document.supersedes_document_id,
            artifact_verification_status=stored_document.artifact_verification_status,
            artifact_verified_format=stored_document.artifact_verified_format,
            artifact_verified_at=(
                _to_db_timestamp(stored_document.artifact_verified_at)
                if stored_document.artifact_verified_at is not None
                else None
            ),
            created_at=_to_db_timestamp(stored_document.created_at),
        )
        if hasattr(statement, "on_conflict_do_nothing"):
            statement = statement.on_conflict_do_nothing(
                index_elements=[
                    DOCUMENTS_TABLE.c.tenant_id,
                    DOCUMENTS_TABLE.c.project_id,
                    DOCUMENTS_TABLE.c.sha256,
                    DOCUMENTS_TABLE.c.document_type,
                    DOCUMENTS_TABLE.c.document_phase,
                ]
            )
            connection.execute(statement)
        else:
            try:
                with connection.begin_nested():
                    connection.execute(statement)
            except IntegrityError:
                pass

        row = (
            connection.execute(
                select(DOCUMENTS_TABLE)
                .where(
                    and_(
                        DOCUMENTS_TABLE.c.tenant_id == tenant_id,
                        DOCUMENTS_TABLE.c.project_id == stored_document.project_id,
                        DOCUMENTS_TABLE.c.sha256 == stored_document.sha256,
                        DOCUMENTS_TABLE.c.document_type
                        == stored_document.document_type.value,
                        DOCUMENTS_TABLE.c.document_phase
                        == stored_document.document_phase.value,
                    )
                )
                .limit(1)
            )
            .mappings()
            .one()
        )
        persisted_document = _document_from_mapping(row)
        return (persisted_document, persisted_document.id == stored_document.id)

    def _cleanup_unreferenced_blob_writes(
        self,
        *,
        cleanup_targets: list[tuple[str, ArtifactStore, str]],
        persisted_document: DocumentRecord,
        connection: Connection | None = None,
        tenant_id: str | None = None,
        project_id: str | None = None,
    ) -> int:
        referenced_storage_keys = {persisted_document.storage_key}
        if persisted_document.managed_backup_storage_key is not None:
            referenced_storage_keys.add(persisted_document.managed_backup_storage_key)
        if (
            connection is not None
            and tenant_id is not None
            and project_id is not None
            and cleanup_targets
        ):
            candidate_keys: set[str] = set()
            for provider, _, cleanup_storage_key in cleanup_targets:
                candidate_keys.add(cleanup_storage_key)
                candidate_keys.add(
                    encode_provider_storage_key(provider, cleanup_storage_key)
                )
            referenced_storage_keys.update(
                self._find_referenced_storage_keys(
                    connection,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    candidate_keys=candidate_keys,
                )
            )

        cleanup_count = 0
        for provider, cleanup_artifact_store, cleanup_storage_key in reversed(
            cleanup_targets
        ):
            encoded_cleanup_storage_key = encode_provider_storage_key(
                provider, cleanup_storage_key
            )
            if (
                cleanup_storage_key in referenced_storage_keys
                or encoded_cleanup_storage_key in referenced_storage_keys
            ):
                continue
            cleanup_artifact_store.delete(cleanup_storage_key)
            cleanup_count += 1
        return cleanup_count

    def _artifact_exists(self, artifact_store: ArtifactStore, storage_key: str) -> bool:
        exists = getattr(artifact_store, "exists", None)
        if callable(exists):
            return bool(exists(storage_key))
        try:
            artifact_store.get_bytes(storage_key)
        except Exception:
            return False
        return True

    def _document_artifact_exists(
        self,
        *,
        tenant_id: str,
        document: DocumentRecord,
    ) -> bool:
        try:
            resolved_artifact_store = self._resolve_artifact_store_for_storage_key(
                tenant_id=tenant_id,
                storage_key=document.storage_key,
            )
            if self._artifact_exists(
                resolved_artifact_store.store,
                resolved_artifact_store.decode_storage_key(document.storage_key),
            ):
                return True
        except Exception:
            pass
        if document.managed_backup_storage_key is None:
            return False
        return self._artifact_exists(
            self._artifact_store,
            document.managed_backup_storage_key,
        )

    def _managed_repair_storage_key(
        self,
        *,
        tenant_id: str,
        document: DocumentRecord,
    ) -> str:
        provider, decoded_storage_key = decode_provider_storage_key(
            document.storage_key
        )
        if provider == "managed":
            return decoded_storage_key
        if document.managed_backup_storage_key is not None:
            return document.managed_backup_storage_key
        safe_name = _sanitize_file_name(document.file_name)
        return (
            f"tenants/{tenant_id}/projects/{document.project_id}/artifacts/"
            f"{document.sha256}/{safe_name}"
        )

    def _repair_duplicate_document_artifact(
        self,
        connection,
        *,
        tenant_id: str,
        document: DocumentRecord,
        file_bytes: bytes,
        content_type: str | None,
    ) -> DocumentRecord:
        provider, _ = decode_provider_storage_key(document.storage_key)
        repair_storage_key = self._managed_repair_storage_key(
            tenant_id=tenant_id,
            document=document,
        )
        stored_repair_key = self._artifact_store.put_bytes(
            key=repair_storage_key,
            data=file_bytes,
            content_type=content_type,
        )
        update_values: dict[str, str] = {}
        if provider == "managed":
            update_values["storage_key"] = stored_repair_key
        else:
            update_values["managed_backup_storage_key"] = stored_repair_key
        if update_values:
            connection.execute(
                update(DOCUMENTS_TABLE)
                .where(
                    and_(
                        DOCUMENTS_TABLE.c.tenant_id == tenant_id,
                        DOCUMENTS_TABLE.c.id == document.id,
                    )
                )
                .values(**update_values)
            )
        row = (
            connection.execute(
                select(DOCUMENTS_TABLE)
                .where(
                    and_(
                        DOCUMENTS_TABLE.c.tenant_id == tenant_id,
                        DOCUMENTS_TABLE.c.id == document.id,
                    )
                )
                .limit(1)
            )
            .mappings()
            .one()
        )
        repaired_document = _document_from_mapping(row)
        logger.warning(
            "Repaired missing artifact for duplicate document replay %s",
            document.file_name,
            extra={
                "egp_event": "document_store_duplicate_artifact_repaired",
                "tenant_id": tenant_id,
                "project_id": document.project_id,
                "existing_document_id": document.id,
                "document_sha256": document.sha256,
                "document_type": document.document_type.value,
                "document_phase": document.document_phase.value,
                "storage_key": document.storage_key,
                "managed_backup_storage_key": document.managed_backup_storage_key,
                "repair_provider": "managed",
                "repair_storage_key": stored_repair_key,
            },
        )
        return repaired_document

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
        on_persisted_in_connection: Callable[[object, DocumentRecord, bool], None]
        | None = None,
    ) -> StoreDocumentResult:
        validated_artifact = validate_artifact(file_bytes, file_name=file_name)
        verified_at_iso = datetime.now(UTC).isoformat()
        tenant_id = normalize_uuid_string(tenant_id)
        project_id = normalize_uuid_string(project_id)
        from egp_db.repositories import document_repo

        document_sha256 = validated_artifact.sha256
        document_type, document_phase = document_repo.classify_document(
            label=source_label,
            source_status_text=source_status_text,
            source_page_text=source_page_text,
            project_state=project_state,
            file_name=file_name,
        )
        draft_document = build_document_record(
            project_id=project_id,
            file_name=file_name,
            file_bytes=file_bytes,
            source_label=source_label,
            source_status_text=source_status_text,
            storage_key="",
            source_page_text=source_page_text,
            project_state=project_state,
            sha256=document_sha256,
            document_type=document_type,
            document_phase=document_phase,
            artifact_verification_status=ArtifactVerificationStatus.VERIFIED.value,
            artifact_verified_format=validated_artifact.format,
            artifact_verified_at=verified_at_iso,
        )
        safe_name = _sanitize_file_name(file_name)
        blob_key = f"tenants/{tenant_id}/projects/{project_id}/artifacts/{draft_document.sha256}/{safe_name}"
        content_type = mimetypes.guess_type(file_name)[0]

        cleanup_targets: list[tuple[str, ArtifactStore, str]] = []
        write_plan: ResolvedDocumentWritePlan | None = None
        # Resolve tenant storage config outside self._engine.begin() when a resolver
        # is attached so we never check out a second connection from a shared pool
        # while holding the parent project row FOR UPDATE lock.
        prefetched_write_plan: ResolvedDocumentWritePlan | None = None
        prefetched_write_plan_error: Exception | None = None
        if self._artifact_store_resolver is not None:
            try:
                prefetched_write_plan = self._resolve_document_write_plan(
                    tenant_id=tenant_id
                )
            except Exception as exc:
                prefetched_write_plan_error = exc
        try:
            with self._engine.begin() as connection:
                self._lock_project_row_for_current_version_update(
                    connection,
                    tenant_id=tenant_id,
                    project_id=project_id,
                )
                existing = self._find_existing_document(
                    connection=connection,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    sha256=draft_document.sha256,
                    document_type=draft_document.document_type,
                    document_phase=draft_document.document_phase,
                )
                if existing is not None:
                    if (
                        existing.artifact_verification_status
                        == ArtifactVerificationStatus.QUARANTINED.value
                    ):
                        raise DocumentArtifactUnverifiedError(
                            "document_quarantined", document_id=existing.id
                        )
                    repaired_existing = existing
                    repaired_storage = False
                    if not self._document_artifact_exists(
                        tenant_id=tenant_id,
                        document=existing,
                    ):
                        repaired_existing = self._repair_duplicate_document_artifact(
                            connection,
                            tenant_id=tenant_id,
                            document=existing,
                            file_bytes=file_bytes,
                            content_type=content_type,
                        )
                        repaired_storage = True
                    if (
                        repaired_existing.artifact_verification_status
                        != ArtifactVerificationStatus.VERIFIED.value
                    ):
                        # Legacy unattested row: bounded primary-first readback before upgrading status
                        verified_content, _ = self._read_and_verify_document_content(
                            tenant_id=tenant_id,
                            document=repaired_existing,
                            enforce_verified=False,
                            policy=DEFAULT_POLICY,
                        )
                        rechecked = validate_artifact(
                            verified_content.file_bytes,
                            file_name=repaired_existing.file_name,
                        )
                        if rechecked.sha256 != repaired_existing.sha256:
                            raise DocumentArtifactUnverifiedError(
                                "stored_digest_mismatch",
                                document_id=repaired_existing.id,
                            )
                        connection.execute(
                            update(DOCUMENTS_TABLE)
                            .where(
                                and_(
                                    DOCUMENTS_TABLE.c.tenant_id == tenant_id,
                                    DOCUMENTS_TABLE.c.id == repaired_existing.id,
                                )
                            )
                            .values(
                                size_bytes=rechecked.size_bytes,
                                artifact_verification_status=ArtifactVerificationStatus.VERIFIED.value,
                                artifact_verified_format=rechecked.format,
                                artifact_verified_at=_to_db_timestamp(verified_at_iso),
                            )
                        )
                        refreshed_row = (
                            connection.execute(
                                select(DOCUMENTS_TABLE)
                                .where(
                                    and_(
                                        DOCUMENTS_TABLE.c.tenant_id == tenant_id,
                                        DOCUMENTS_TABLE.c.id == repaired_existing.id,
                                    )
                                )
                                .limit(1)
                            )
                            .mappings()
                            .one()
                        )
                        repaired_existing = _document_from_mapping(refreshed_row)
                    logger.info(
                        "Duplicate document replay detected for %s",
                        file_name,
                        extra={
                            "egp_event": "document_store_duplicate_replay_detected",
                            "tenant_id": tenant_id,
                            "project_id": project_id,
                            "file_name": file_name,
                            "existing_document_id": existing.id,
                            "document_sha256": draft_document.sha256,
                            "document_type": draft_document.document_type.value,
                            "document_phase": draft_document.document_phase.value,
                            "repaired_storage": repaired_storage,
                        },
                    )
                    if on_persisted_in_connection is not None:
                        on_persisted_in_connection(connection, repaired_existing, False)
                    return StoreDocumentResult(
                        created=False,
                        document=repaired_existing,
                        diff_records=[],
                    )

                current_same_class = self._find_current_same_class(
                    connection=connection,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    document_type=draft_document.document_type,
                    document_phase=draft_document.document_phase,
                )
                comparison_target = current_same_class
                comparison_scope: ComparisonScope | None = (
                    "same_phase_version" if current_same_class is not None else None
                )
                if comparison_target is None:
                    comparison_target = self._find_phase_transition_target(
                        connection=connection,
                        tenant_id=tenant_id,
                        project_id=project_id,
                        document_type=draft_document.document_type,
                        document_phase=draft_document.document_phase,
                    )
                    if comparison_target is not None:
                        comparison_scope = "phase_transition"

                if prefetched_write_plan_error is not None:
                    raise prefetched_write_plan_error
                write_plan = (
                    prefetched_write_plan
                    if prefetched_write_plan is not None
                    else self._resolve_document_write_plan(tenant_id=tenant_id)
                )
                logger.info(
                    "Resolved document write plan for %s",
                    file_name,
                    extra={
                        "egp_event": "document_store_write_plan_resolved",
                        "tenant_id": tenant_id,
                        "project_id": project_id,
                        "file_name": file_name,
                        "document_sha256": draft_document.sha256,
                        "document_type": draft_document.document_type.value,
                        "document_phase": draft_document.document_phase.value,
                        "blob_key": blob_key,
                        "primary_provider": write_plan.primary.provider,
                        "managed_backup_enabled": write_plan.managed_backup is not None,
                        "managed_backup_provider": (
                            write_plan.managed_backup.provider
                            if write_plan.managed_backup is not None
                            else None
                        ),
                    },
                )
                raw_stored_key = write_plan.primary.store.put_bytes(
                    key=blob_key,
                    data=file_bytes,
                    content_type=content_type,
                )
                cleanup_targets.append(
                    (
                        write_plan.primary.provider,
                        write_plan.primary.store,
                        raw_stored_key,
                    )
                )
                stored_key = write_plan.primary.encode_storage_key(raw_stored_key)
                logger.info(
                    "Primary document write succeeded for %s",
                    file_name,
                    extra={
                        "egp_event": "document_store_primary_write_succeeded",
                        "tenant_id": tenant_id,
                        "project_id": project_id,
                        "file_name": file_name,
                        "blob_key": blob_key,
                        "primary_provider": write_plan.primary.provider,
                        "raw_storage_key": raw_stored_key,
                        "storage_key": stored_key,
                    },
                )
                managed_backup_storage_key: str | None = None
                if write_plan.managed_backup is not None:
                    managed_backup_storage_key = (
                        write_plan.managed_backup.store.put_bytes(
                            key=blob_key,
                            data=file_bytes,
                            content_type=content_type,
                        )
                    )
                    cleanup_targets.append(
                        (
                            write_plan.managed_backup.provider,
                            write_plan.managed_backup.store,
                            managed_backup_storage_key,
                        )
                    )
                    logger.info(
                        "Managed backup write succeeded for %s",
                        file_name,
                        extra={
                            "egp_event": "document_store_backup_write_succeeded",
                            "tenant_id": tenant_id,
                            "project_id": project_id,
                            "file_name": file_name,
                            "blob_key": blob_key,
                            "primary_provider": write_plan.primary.provider,
                            "managed_backup_provider": write_plan.managed_backup.provider,
                            "managed_backup_storage_key": managed_backup_storage_key,
                        },
                    )
                stored_document = build_document_record(
                    project_id=project_id,
                    file_name=file_name,
                    file_bytes=file_bytes,
                    source_label=source_label,
                    source_status_text=source_status_text,
                    storage_key=stored_key,
                    managed_backup_storage_key=managed_backup_storage_key,
                    source_page_text=source_page_text,
                    project_state=project_state,
                    supersedes_document_id=(
                        current_same_class.id
                        if current_same_class is not None
                        else None
                    ),
                    sha256=document_sha256,
                    document_type=document_type,
                    document_phase=document_phase,
                    artifact_verification_status=ArtifactVerificationStatus.VERIFIED.value,
                    artifact_verified_format=validated_artifact.format,
                    artifact_verified_at=verified_at_iso,
                )

                self._ensure_physical_sqlite_transaction(connection)
                with connection.begin_nested() as savepoint:
                    if current_same_class is not None:
                        connection.execute(
                            update(DOCUMENTS_TABLE)
                            .where(
                                and_(
                                    DOCUMENTS_TABLE.c.tenant_id == tenant_id,
                                    DOCUMENTS_TABLE.c.id == current_same_class.id,
                                )
                            )
                            .values(is_current=False)
                        )

                    persisted_document, created = self._insert_document_metadata(
                        connection,
                        tenant_id=tenant_id,
                        stored_document=stored_document,
                    )
                    if not created:
                        savepoint.rollback()

                if not created:
                    refetched_row = (
                        connection.execute(
                            select(DOCUMENTS_TABLE)
                            .where(
                                and_(
                                    DOCUMENTS_TABLE.c.tenant_id == tenant_id,
                                    DOCUMENTS_TABLE.c.id == persisted_document.id,
                                )
                            )
                            .limit(1)
                        )
                        .mappings()
                        .one()
                    )
                    persisted_document = _document_from_mapping(refetched_row)
                    cleanup_count = self._cleanup_unreferenced_blob_writes(
                        cleanup_targets=cleanup_targets,
                        persisted_document=persisted_document,
                        connection=connection,
                        tenant_id=tenant_id,
                        project_id=project_id,
                    )
                    cleanup_targets.clear()
                    _record_document_upsert_conflict("resolved")
                    logger.info(
                        "Document upsert conflict resolved for %s",
                        file_name,
                        extra={
                            "egp_event": "document_store_upsert_conflict_resolved",
                            "tenant_id": tenant_id,
                            "project_id": project_id,
                            "file_name": file_name,
                            "existing_document_id": persisted_document.id,
                            "document_sha256": persisted_document.sha256,
                            "document_type": persisted_document.document_type.value,
                            "document_phase": persisted_document.document_phase.value,
                            "cleanup_count": cleanup_count,
                        },
                    )
                    if (
                        persisted_document.artifact_verification_status
                        == ArtifactVerificationStatus.QUARANTINED.value
                    ):
                        raise DocumentArtifactUnverifiedError(
                            "document_quarantined", document_id=persisted_document.id
                        )
                    if on_persisted_in_connection is not None:
                        on_persisted_in_connection(
                            connection, persisted_document, False
                        )
                    return StoreDocumentResult(
                        created=False,
                        document=persisted_document,
                        diff_records=[],
                    )

                new_diff_records: list[DocumentDiffRecord] = []
                if comparison_target is not None and comparison_scope is not None:
                    diff_record = self._build_diff_record(
                        tenant_id=tenant_id,
                        project_id=project_id,
                        comparison_target=comparison_target,
                        stored_document=stored_document,
                        new_file_bytes=file_bytes,
                        comparison_scope=comparison_scope,
                    )
                    connection.execute(
                        insert(DOCUMENT_DIFFS_TABLE).values(
                            id=diff_record.id,
                            tenant_id=tenant_id,
                            project_id=diff_record.project_id,
                            old_document_id=diff_record.old_document_id,
                            new_document_id=diff_record.new_document_id,
                            diff_type=diff_record.diff_type,
                            summary_json=diff_record.summary_json,
                            created_at=_to_db_timestamp(diff_record.created_at),
                        )
                    )
                    new_diff_records.append(diff_record)
                    if diff_record.diff_type == "changed":
                        self._create_review_for_changed_diff(
                            connection,
                            tenant_id=tenant_id,
                            project_id=project_id,
                            diff_record=diff_record,
                        )

                if on_persisted_in_connection is not None:
                    on_persisted_in_connection(connection, stored_document, True)

                return StoreDocumentResult(
                    created=True,
                    document=stored_document,
                    diff_records=new_diff_records,
                )
        except Exception:
            logger.exception(
                "Document store failed before cleanup for %s",
                file_name,
                extra={
                    "egp_event": "document_store_failed_before_cleanup",
                    "tenant_id": tenant_id,
                    "project_id": project_id,
                    "file_name": file_name,
                    "document_sha256": draft_document.sha256,
                    "document_type": draft_document.document_type.value,
                    "document_phase": draft_document.document_phase.value,
                    "blob_key": blob_key,
                    "primary_provider": (
                        write_plan.primary.provider
                        if write_plan is not None
                        else "unresolved"
                    ),
                    "managed_backup_enabled": (
                        write_plan.managed_backup is not None
                        if write_plan is not None
                        else False
                    ),
                    "cleanup_target_count": len(cleanup_targets),
                    "cleanup_storage_keys": [
                        cleanup_storage_key
                        for _, _, cleanup_storage_key in cleanup_targets
                    ],
                    "cleanup_providers": [
                        cleanup_provider for cleanup_provider, _, _ in cleanup_targets
                    ],
                },
            )
            self._cleanup_failed_write_blobs(
                tenant_id=tenant_id,
                project_id=project_id,
                cleanup_targets=cleanup_targets,
            )
            raise

    def list_documents(self, tenant_id: str, project_id: str) -> list[DocumentRecord]:
        tenant_id = normalize_uuid_string(tenant_id)
        project_id = normalize_uuid_string(project_id)
        with self._engine.connect() as connection:
            rows = (
                connection.execute(
                    select(DOCUMENTS_TABLE)
                    .where(
                        and_(
                            DOCUMENTS_TABLE.c.tenant_id == tenant_id,
                            DOCUMENTS_TABLE.c.project_id == project_id,
                        )
                    )
                    .order_by(desc(DOCUMENTS_TABLE.c.created_at))
                )
                .mappings()
                .all()
            )
        return [_document_from_mapping(row) for row in rows]

    def get_artifact_bucket(self, tenant_id: str, project_id: str) -> ArtifactBucket:
        documents = self.list_documents(tenant_id, project_id)
        return derive_artifact_bucket(
            documents=[
                {
                    "document_type": document.document_type.value,
                    "document_phase": document.document_phase.value,
                }
                for document in documents
                if document.is_current
                and document.artifact_verification_status
                == ArtifactVerificationStatus.VERIFIED.value
            ]
        )

    def get_document(
        self, *, tenant_id: str, document_id: str
    ) -> DocumentRecord | None:
        tenant_id = normalize_uuid_string(tenant_id)
        document_id = normalize_uuid_string(document_id)
        with self._engine.connect() as connection:
            row = (
                connection.execute(
                    select(DOCUMENTS_TABLE)
                    .where(
                        and_(
                            DOCUMENTS_TABLE.c.tenant_id == tenant_id,
                            DOCUMENTS_TABLE.c.id == document_id,
                        )
                    )
                    .limit(1)
                )
                .mappings()
                .first()
            )
        return _document_from_mapping(row) if row is not None else None


def _dialect_insert(table, connection):
    if connection.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as postgresql_insert

        return postgresql_insert(table)
    if connection.dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        return sqlite_insert(table)
    return insert(table)


def _record_document_upsert_conflict(outcome: str) -> None:
    try:
        from egp_observability.metrics import record_document_upsert_conflict
    except ImportError:
        return
    record_document_upsert_conflict(outcome=outcome)
