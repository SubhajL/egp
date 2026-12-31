"""Tenant-scoped durable capture-completion operations and fenced bindings."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import json
from uuid import uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Table,
    UniqueConstraint,
    and_,
    asc,
    desc,
    func,
    insert,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection, Engine, RowMapping
from sqlalchemy.exc import IntegrityError

from egp_db.connection import DB_METADATA, create_shared_engine
from egp_db.db_utils import UUID_SQL_TYPE, normalize_database_url, normalize_uuid_string
from egp_shared_types.enums import (
    ArtifactVerificationStatus,
    CaptureBindingStatus,
    CaptureCompletionStatus,
    DocumentPhase,
    DocumentType,
    ProjectState,
)

from .audit_repo import AUDIT_LOG_EVENTS_TABLE
from .document_schema import DOCUMENTS_TABLE
from .project_schema import PROJECT_STATUS_EVENTS_TABLE, PROJECTS_TABLE
from .run_repo import CRAWL_RUNS_TABLE


def _dialect_insert(table: Table, connection: Connection):
    dialect_name = connection.dialect.name
    if dialect_name == "postgresql":
        return pg_insert(table)
    if dialect_name == "sqlite":
        return sqlite_insert(table)
    return insert(table)


METADATA = DB_METADATA

_VALID_ORIGINS = frozenset({"worker", "close_check", "manual_api", "worker_cli"})
_VALID_TARGET_STATUSES = frozenset(
    {"valid", "absent", "invalid", "unavailable", "timeout", "failed"}
)
_SUPPORTED_FORMATS = frozenset({"pdf", "zip", "docx", "xlsx", "pptx", "txt"})
_PROMOTABLE_TO_TOR_STATES = frozenset(
    {
        ProjectState.DISCOVERED,
        ProjectState.OPEN_INVITATION,
        ProjectState.OPEN_CONSULTING,
        ProjectState.OPEN_PUBLIC_HEARING,
    }
)


class CaptureCompletionConflictError(ValueError):
    """Raised when an operation_key is replayed with a conflicting manifest."""


class CaptureCompletionFenceError(RuntimeError):
    """Raised when a capture-completion mutation lacks an active valid fence/lease."""


CAPTURE_COMPLETION_OPERATIONS_TABLE = Table(
    "capture_completion_operations",
    METADATA,
    Column("id", UUID_SQL_TYPE, primary_key=True),
    Column("tenant_id", UUID_SQL_TYPE, nullable=False),
    Column("project_id", UUID_SQL_TYPE, nullable=False),
    Column("operation_key", String, nullable=False),
    Column("origin", String, nullable=False, default="worker"),
    Column("manifest_json", JSON, nullable=False),
    Column("manifest_sha256", String, nullable=False),
    Column("run_id", UUID_SQL_TYPE, nullable=True),
    Column("task_id", UUID_SQL_TYPE, nullable=True),
    Column("collection_complete", Boolean, nullable=False, default=True),
    Column("promotion_eligible", Boolean, nullable=False, default=False),
    Column("requires_audit", Boolean, nullable=False, default=True),
    Column("expected_required_count", Integer, nullable=False, default=0),
    Column("status", String, nullable=False, default="reserved"),
    Column("failure_reason", String, nullable=True),
    Column("promoted_project_state", String, nullable=True),
    Column("claim_token", String, nullable=True),
    Column("claim_owner", String, nullable=True),
    Column("claim_expires_at", DateTime(timezone=True), nullable=True),
    Column("fence_version", Integer, nullable=False, default=0),
    Column("attempt_count", Integer, nullable=False, default=0),
    Column("next_attempt_at", DateTime(timezone=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("completed_at", DateTime(timezone=True), nullable=True),
    UniqueConstraint(
        "tenant_id",
        "project_id",
        "operation_key",
        name="capture_completion_ops_tenant_project_key_uq",
    ),
    UniqueConstraint(
        "tenant_id",
        "project_id",
        "id",
        name="capture_completion_ops_tenant_project_id_uq",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"],
        [PROJECTS_TABLE.c.tenant_id, PROJECTS_TABLE.c.id],
        name="capture_completion_ops_tenant_project_fkey",
        ondelete="CASCADE",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "run_id"],
        [CRAWL_RUNS_TABLE.c.tenant_id, CRAWL_RUNS_TABLE.c.id],
        name="capture_completion_ops_tenant_run_fkey",
    ),
    CheckConstraint(
        "origin IN ('worker', 'close_check', 'manual_api', 'worker_cli')",
        name="capture_completion_ops_origin_check",
    ),
    CheckConstraint(
        "status IN ('reserved', 'completed', 'failed')",
        name="capture_completion_ops_status_check",
    ),
    CheckConstraint(
        "expected_required_count >= 0 AND fence_version >= 0 AND attempt_count >= 0",
        name="capture_completion_ops_counts_check",
    ),
    CheckConstraint(
        "NOT (promotion_eligible AND NOT collection_complete)",
        name="capture_completion_ops_promotion_shape_check",
    ),
)

CAPTURE_COMPLETION_BINDINGS_TABLE = Table(
    "capture_completion_bindings",
    METADATA,
    Column("id", UUID_SQL_TYPE, primary_key=True),
    Column("tenant_id", UUID_SQL_TYPE, nullable=False),
    Column("project_id", UUID_SQL_TYPE, nullable=False),
    Column("operation_id", UUID_SQL_TYPE, nullable=False),
    Column("obligation_key", String, nullable=False),
    Column("target_key", String, nullable=False),
    Column("required", Boolean, nullable=False, default=True),
    Column("target_status", String, nullable=False),
    Column("expected_sha256", String, nullable=True),
    Column("expected_size_bytes", BigInteger, nullable=True),
    Column("expected_format", String, nullable=True),
    Column("expected_file_name", String, nullable=True),
    Column("expected_document_type", String, nullable=True),
    Column("expected_document_phase", String, nullable=True),
    Column("document_id", UUID_SQL_TYPE, nullable=True),
    Column("bound_sha256", String, nullable=True),
    Column("binding_status", String, nullable=False, default="pending"),
    Column("failure_reason", String, nullable=True),
    Column("storage_recorded_at", DateTime(timezone=True), nullable=True),
    Column("verified_at", DateTime(timezone=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint(
        "operation_id",
        "obligation_key",
        name="capture_completion_bindings_op_obligation_uq",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "project_id", "operation_id"],
        [
            CAPTURE_COMPLETION_OPERATIONS_TABLE.c.tenant_id,
            CAPTURE_COMPLETION_OPERATIONS_TABLE.c.project_id,
            CAPTURE_COMPLETION_OPERATIONS_TABLE.c.id,
        ],
        name="capture_completion_bindings_operation_fkey",
        ondelete="CASCADE",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "project_id", "document_id"],
        [
            DOCUMENTS_TABLE.c.tenant_id,
            DOCUMENTS_TABLE.c.project_id,
            DOCUMENTS_TABLE.c.id,
        ],
        name="capture_completion_bindings_document_fkey",
        ondelete="NO ACTION",
        deferrable=True,
        initially="DEFERRED",
    ),
    CheckConstraint(
        "target_status IN ('valid', 'absent', 'invalid', 'unavailable', 'timeout', 'failed')",
        name="capture_completion_bindings_target_status_check",
    ),
    CheckConstraint(
        "binding_status IN ('pending', 'stored', 'verified', 'failed')",
        name="capture_completion_bindings_status_check",
    ),
    CheckConstraint(
        "target_status <> 'valid' OR ("
        "expected_sha256 IS NOT NULL AND expected_size_bytes IS NOT NULL "
        "AND expected_size_bytes > 0 "
        "AND expected_format IN ('pdf', 'zip', 'docx', 'xlsx', 'pptx', 'txt') "
        "AND expected_file_name IS NOT NULL "
        "AND expected_document_type IN ('invitation', 'mid_price', 'tor', 'other') "
        "AND expected_document_phase IN ('public_hearing', 'final', 'unknown')"
        ")",
        name="capture_completion_bindings_expected_shape_check",
    ),
    CheckConstraint(
        "binding_status NOT IN ('stored', 'verified') OR ("
        "document_id IS NOT NULL AND bound_sha256 IS NOT NULL "
        "AND storage_recorded_at IS NOT NULL"
        ")",
        name="capture_completion_bindings_storage_shape_check",
    ),
    CheckConstraint(
        "binding_status <> 'verified' OR verified_at IS NOT NULL",
        name="capture_completion_bindings_verified_shape_check",
    ),
)

Index(
    "idx_capture_completion_ops_reconcile",
    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.status,
    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.next_attempt_at,
    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.claim_expires_at,
    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.created_at,
    postgresql_where=CAPTURE_COMPLETION_OPERATIONS_TABLE.c.status
    == CaptureCompletionStatus.RESERVED.value,
    sqlite_where=CAPTURE_COMPLETION_OPERATIONS_TABLE.c.status
    == CaptureCompletionStatus.RESERVED.value,
)
Index(
    "idx_capture_completion_ops_tenant_project",
    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.tenant_id,
    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.project_id,
    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.created_at.desc(),
)
Index(
    "idx_capture_completion_ops_tenant_run",
    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.tenant_id,
    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.run_id,
    postgresql_where=CAPTURE_COMPLETION_OPERATIONS_TABLE.c.run_id.is_not(None),
    sqlite_where=CAPTURE_COMPLETION_OPERATIONS_TABLE.c.run_id.is_not(None),
)
Index(
    "idx_capture_completion_bindings_operation",
    CAPTURE_COMPLETION_BINDINGS_TABLE.c.tenant_id,
    CAPTURE_COMPLETION_BINDINGS_TABLE.c.project_id,
    CAPTURE_COMPLETION_BINDINGS_TABLE.c.operation_id,
)
Index(
    "idx_capture_completion_bindings_document",
    CAPTURE_COMPLETION_BINDINGS_TABLE.c.tenant_id,
    CAPTURE_COMPLETION_BINDINGS_TABLE.c.project_id,
    CAPTURE_COMPLETION_BINDINGS_TABLE.c.document_id,
    postgresql_where=CAPTURE_COMPLETION_BINDINGS_TABLE.c.document_id.is_not(None),
    sqlite_where=CAPTURE_COMPLETION_BINDINGS_TABLE.c.document_id.is_not(None),
)


@dataclass(frozen=True, slots=True)
class CaptureObligationInput:
    obligation_key: str
    target_key: str
    required: bool
    target_status: str
    expected_sha256: str | None = None
    expected_size_bytes: int | None = None
    expected_format: str | None = None
    expected_file_name: str | None = None
    expected_document_type: DocumentType | str | None = None
    expected_document_phase: DocumentPhase | str | None = None
    failure_reason: str | None = None


@dataclass(frozen=True, slots=True)
class VerifiedBindingSnapshot:
    obligation_key: str
    document_id: str
    sha256: str
    size_bytes: int
    verified_format: str
    storage_key: str


@dataclass(frozen=True, slots=True)
class CaptureCompletionBindingRecord:
    id: str
    tenant_id: str
    project_id: str
    operation_id: str
    obligation_key: str
    target_key: str
    required: bool
    target_status: str
    expected_sha256: str | None
    expected_size_bytes: int | None
    expected_format: str | None
    expected_file_name: str | None
    expected_document_type: DocumentType | None
    expected_document_phase: DocumentPhase | None
    document_id: str | None
    bound_sha256: str | None
    binding_status: CaptureBindingStatus
    failure_reason: str | None
    storage_recorded_at: str | None
    verified_at: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class CaptureCompletionOperationRecord:
    id: str
    tenant_id: str
    project_id: str
    operation_key: str
    origin: str
    manifest_json: dict[str, object]
    manifest_sha256: str
    run_id: str | None
    task_id: str | None
    collection_complete: bool
    promotion_eligible: bool
    requires_audit: bool
    expected_required_count: int
    status: CaptureCompletionStatus
    failure_reason: str | None
    promoted_project_state: str | None
    claim_token: str | None
    claim_owner: str | None
    claim_expires_at: str | None
    fence_version: int
    attempt_count: int
    next_attempt_at: str | None
    created_at: str
    updated_at: str
    completed_at: str | None
    bindings: tuple[CaptureCompletionBindingRecord, ...] = ()

    @property
    def distinct_stored_document_count(self) -> int:
        return len(
            {
                binding.document_id
                for binding in self.bindings
                if binding.document_id is not None
                and binding.binding_status
                in {CaptureBindingStatus.STORED, CaptureBindingStatus.VERIFIED}
            }
        )


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _db_now(connection: Connection, override: datetime | None = None) -> datetime:
    if override is not None:
        return override if override.tzinfo is not None else override.replace(tzinfo=UTC)
    if connection.dialect.name == "postgresql":
        value = connection.execute(text("SELECT clock_timestamp()")).scalar_one()
        if isinstance(value, datetime):
            return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return _now_utc()


def _to_iso(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _as_utc(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _normalize_optional_uuid(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = str(value).strip()
    if not stripped:
        return None
    return normalize_uuid_string(stripped)


def _binding_from_mapping(row: RowMapping) -> CaptureCompletionBindingRecord:
    return CaptureCompletionBindingRecord(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        project_id=str(row["project_id"]),
        operation_id=str(row["operation_id"]),
        obligation_key=str(row["obligation_key"]),
        target_key=str(row["target_key"]),
        required=bool(row["required"]),
        target_status=str(row["target_status"]),
        expected_sha256=(
            str(row["expected_sha256"]) if row["expected_sha256"] is not None else None
        ),
        expected_size_bytes=(
            int(row["expected_size_bytes"])
            if row["expected_size_bytes"] is not None
            else None
        ),
        expected_format=(
            str(row["expected_format"]) if row["expected_format"] is not None else None
        ),
        expected_file_name=(
            str(row["expected_file_name"])
            if row["expected_file_name"] is not None
            else None
        ),
        expected_document_type=(
            DocumentType(str(row["expected_document_type"]))
            if row["expected_document_type"] is not None
            else None
        ),
        expected_document_phase=(
            DocumentPhase(str(row["expected_document_phase"]))
            if row["expected_document_phase"] is not None
            else None
        ),
        document_id=str(row["document_id"]) if row["document_id"] is not None else None,
        bound_sha256=(
            str(row["bound_sha256"]) if row["bound_sha256"] is not None else None
        ),
        binding_status=CaptureBindingStatus(str(row["binding_status"])),
        failure_reason=(
            str(row["failure_reason"]) if row["failure_reason"] is not None else None
        ),
        storage_recorded_at=_to_iso(row["storage_recorded_at"]),
        verified_at=_to_iso(row["verified_at"]),
        created_at=_to_iso(row["created_at"]) or "",
        updated_at=_to_iso(row["updated_at"]) or "",
    )


def _operation_from_mapping(
    row: RowMapping,
    bindings: Sequence[CaptureCompletionBindingRecord] = (),
) -> CaptureCompletionOperationRecord:
    raw_manifest = row["manifest_json"]
    manifest = dict(raw_manifest) if isinstance(raw_manifest, dict) else {}
    return CaptureCompletionOperationRecord(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        project_id=str(row["project_id"]),
        operation_key=str(row["operation_key"]),
        origin=str(row["origin"]),
        manifest_json=manifest,
        manifest_sha256=str(row["manifest_sha256"]),
        run_id=str(row["run_id"]) if row["run_id"] is not None else None,
        task_id=str(row["task_id"]) if row["task_id"] is not None else None,
        collection_complete=bool(row["collection_complete"]),
        promotion_eligible=bool(row["promotion_eligible"]),
        requires_audit=bool(row["requires_audit"]),
        expected_required_count=int(row["expected_required_count"]),
        status=CaptureCompletionStatus(str(row["status"])),
        failure_reason=(
            str(row["failure_reason"]) if row["failure_reason"] is not None else None
        ),
        promoted_project_state=(
            str(row["promoted_project_state"])
            if row["promoted_project_state"] is not None
            else None
        ),
        claim_token=str(row["claim_token"]) if row["claim_token"] is not None else None,
        claim_owner=str(row["claim_owner"]) if row["claim_owner"] is not None else None,
        claim_expires_at=_to_iso(row["claim_expires_at"]),
        fence_version=int(row["fence_version"]),
        attempt_count=int(row["attempt_count"]),
        next_attempt_at=_to_iso(row["next_attempt_at"]),
        created_at=_to_iso(row["created_at"]) or "",
        updated_at=_to_iso(row["updated_at"]) or "",
        completed_at=_to_iso(row["completed_at"]),
        bindings=tuple(bindings),
    )


def _canonical_manifest(
    *,
    origin: str,
    tenant_id: str,
    project_id: str,
    operation_key: str,
    obligations: Sequence[CaptureObligationInput],
    collection_complete: bool,
    promotion_eligible: bool,
    requires_audit: bool,
) -> tuple[dict[str, object], str, list[CaptureObligationInput]]:
    if origin not in _VALID_ORIGINS:
        raise ValueError(f"unsupported capture operation origin: {origin}")
    if not str(operation_key or "").strip():
        raise ValueError("operation_key is required")

    seen_keys: set[str] = set()
    normalized_obligations: list[CaptureObligationInput] = []
    for item in obligations:
        key = str(item.obligation_key or "").strip()
        if not key or key in seen_keys:
            raise ValueError(f"invalid or duplicate obligation_key: {key!r}")
        if item.target_status not in _VALID_TARGET_STATUSES:
            raise ValueError(f"invalid target_status: {item.target_status!r}")
        if item.target_status == "valid":
            if (
                not item.expected_sha256
                or not item.expected_size_bytes
                or item.expected_size_bytes <= 0
                or item.expected_format not in _SUPPORTED_FORMATS
                or not item.expected_file_name
                or item.expected_document_type is None
                or item.expected_document_phase is None
            ):
                raise ValueError(
                    f"valid obligation {key!r} requires complete expected metadata"
                )
        seen_keys.add(key)
        normalized_obligations.append(item)

    normalized_obligations.sort(key=lambda entry: entry.obligation_key)
    manifest_obligations = [
        {
            "obligation_key": entry.obligation_key,
            "target_key": entry.target_key,
            "required": bool(entry.required),
            "target_status": entry.target_status,
            "expected_sha256": entry.expected_sha256,
            "expected_size_bytes": entry.expected_size_bytes,
            "expected_format": entry.expected_format,
            "expected_file_name": entry.expected_file_name,
            "expected_document_type": (
                DocumentType(str(entry.expected_document_type)).value
                if entry.expected_document_type is not None
                else None
            ),
            "expected_document_phase": (
                DocumentPhase(str(entry.expected_document_phase)).value
                if entry.expected_document_phase is not None
                else None
            ),
            "failure_reason": entry.failure_reason,
        }
        for entry in normalized_obligations
    ]
    manifest: dict[str, object] = {
        "version": 1,
        "origin": origin,
        "tenant_id": tenant_id,
        "project_id": project_id,
        "operation_key": operation_key,
        "collection_complete": bool(collection_complete),
        "promotion_eligible": bool(promotion_eligible and collection_complete),
        "requires_audit": bool(requires_audit),
        "obligations": manifest_obligations,
    }
    encoded = json.dumps(
        manifest, separators=(",", ":"), sort_keys=True, ensure_ascii=True
    ).encode("utf-8")
    return manifest, hashlib.sha256(encoded).hexdigest(), normalized_obligations


def _lock_clause(stmt, connection: Connection):
    if connection.dialect.name == "postgresql":
        return stmt.with_for_update()
    return stmt


class SqlCaptureCompletionRepository:
    """Durable tenant-scoped capture-completion receipts and fenced completion."""

    def __init__(
        self,
        *,
        database_url: str | None = None,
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
        if bootstrap_schema:
            self._ensure_schema()

    def _ensure_schema(self) -> None:
        METADATA.create_all(self._engine)

    def _load_bindings(
        self,
        connection: Connection,
        *,
        tenant_id: str,
        operation_id: str,
    ) -> tuple[CaptureCompletionBindingRecord, ...]:
        rows = (
            connection.execute(
                select(CAPTURE_COMPLETION_BINDINGS_TABLE)
                .where(
                    and_(
                        CAPTURE_COMPLETION_BINDINGS_TABLE.c.tenant_id == tenant_id,
                        CAPTURE_COMPLETION_BINDINGS_TABLE.c.operation_id
                        == operation_id,
                    )
                )
                .order_by(asc(CAPTURE_COMPLETION_BINDINGS_TABLE.c.obligation_key))
            )
            .mappings()
            .all()
        )
        return tuple(_binding_from_mapping(row) for row in rows)

    def _load_operation_with_bindings(
        self,
        connection: Connection,
        *,
        tenant_id: str,
        operation_id: str,
    ) -> CaptureCompletionOperationRecord | None:
        row = (
            connection.execute(
                select(CAPTURE_COMPLETION_OPERATIONS_TABLE)
                .where(
                    and_(
                        CAPTURE_COMPLETION_OPERATIONS_TABLE.c.tenant_id == tenant_id,
                        CAPTURE_COMPLETION_OPERATIONS_TABLE.c.id == operation_id,
                    )
                )
                .limit(1)
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        bindings = self._load_bindings(
            connection, tenant_id=tenant_id, operation_id=operation_id
        )
        return _operation_from_mapping(row, bindings)

    def _assert_active_fence(
        self,
        connection: Connection,
        *,
        tenant_id: str,
        operation_id: str,
        claim_token: str,
        fence_version: int,
        now: datetime | None,
    ) -> RowMapping:
        stmt = (
            select(CAPTURE_COMPLETION_OPERATIONS_TABLE)
            .where(
                and_(
                    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.tenant_id == tenant_id,
                    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.id == operation_id,
                )
            )
            .limit(1)
        )
        row = connection.execute(_lock_clause(stmt, connection)).mappings().first()
        if row is None:
            raise KeyError(operation_id)
        if str(row["status"]) != CaptureCompletionStatus.RESERVED.value:
            raise CaptureCompletionFenceError("operation_not_reserved")
        if (
            not claim_token
            or str(row["claim_token"] or "") != claim_token
            or int(row["fence_version"]) != int(fence_version)
        ):
            raise CaptureCompletionFenceError("stale_fence")
        check_now = _db_now(connection, now)
        expires_at = _as_utc(row["claim_expires_at"])
        if expires_at is None or expires_at <= check_now:
            raise CaptureCompletionFenceError("lease_expired")
        return row

    def reserve_operation(
        self,
        *,
        tenant_id: str,
        project_id: str,
        operation_key: str,
        obligations: Sequence[CaptureObligationInput],
        origin: str = "worker",
        run_id: str | None = None,
        task_id: str | None = None,
        collection_complete: bool = True,
        promotion_eligible: bool = False,
        requires_audit: bool = True,
        claim_owner: str | None = None,
        lease_seconds: float = 60.0,
        now: datetime | None = None,
    ) -> tuple[CaptureCompletionOperationRecord, bool]:
        """Reserve an immutable capture operation before ingest.

        Returns ``(record, created)``. Replaying an identical manifest returns
        ``(existing, False)``; conflicting manifests raise
        :class:`CaptureCompletionConflictError`.
        """
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        normalized_project_id = normalize_uuid_string(project_id)
        normalized_run_id = _normalize_optional_uuid(run_id)
        normalized_task_id = _normalize_optional_uuid(task_id)
        normalized_key = str(operation_key).strip()

        has_required_failure = any(
            item.required
            and item.target_status in {"invalid", "unavailable", "timeout", "failed"}
            for item in obligations
        )
        effective_complete = bool(collection_complete and not has_required_failure)
        effective_promotion_eligible = bool(promotion_eligible and effective_complete)

        manifest_json, manifest_sha256, normalized_obligations = _canonical_manifest(
            origin=origin,
            tenant_id=normalized_tenant_id,
            project_id=normalized_project_id,
            operation_key=normalized_key,
            obligations=obligations,
            collection_complete=effective_complete,
            promotion_eligible=effective_promotion_eligible,
            requires_audit=requires_audit,
        )
        required_count = sum(1 for item in normalized_obligations if item.required)

        try:
            with self._engine.begin() as connection:
                effective_now = _db_now(connection, now)
                existing_row = (
                    connection.execute(
                        select(CAPTURE_COMPLETION_OPERATIONS_TABLE)
                        .where(
                            and_(
                                CAPTURE_COMPLETION_OPERATIONS_TABLE.c.tenant_id
                                == normalized_tenant_id,
                                CAPTURE_COMPLETION_OPERATIONS_TABLE.c.project_id
                                == normalized_project_id,
                                CAPTURE_COMPLETION_OPERATIONS_TABLE.c.operation_key
                                == normalized_key,
                            )
                        )
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                if existing_row is not None:
                    if str(existing_row["manifest_sha256"]) != manifest_sha256:
                        raise CaptureCompletionConflictError(
                            "capture_operation_manifest_conflict"
                        )
                    bindings = self._load_bindings(
                        connection,
                        tenant_id=normalized_tenant_id,
                        operation_id=str(existing_row["id"]),
                    )
                    return _operation_from_mapping(existing_row, bindings), False

                operation_id = str(uuid4())
                initial_token = str(uuid4()) if claim_owner else None
                initial_fence = 1 if claim_owner else 0
                initial_expiry = (
                    effective_now + timedelta(seconds=lease_seconds)
                    if claim_owner
                    else None
                )
                connection.execute(
                    insert(CAPTURE_COMPLETION_OPERATIONS_TABLE).values(
                        id=operation_id,
                        tenant_id=normalized_tenant_id,
                        project_id=normalized_project_id,
                        operation_key=normalized_key,
                        origin=origin,
                        manifest_json=manifest_json,
                        manifest_sha256=manifest_sha256,
                        run_id=normalized_run_id,
                        task_id=normalized_task_id,
                        collection_complete=effective_complete,
                        promotion_eligible=effective_promotion_eligible,
                        requires_audit=bool(requires_audit),
                        expected_required_count=required_count,
                        status=CaptureCompletionStatus.RESERVED.value,
                        failure_reason=None,
                        promoted_project_state=None,
                        claim_token=initial_token,
                        claim_owner=claim_owner,
                        claim_expires_at=initial_expiry,
                        fence_version=initial_fence,
                        attempt_count=0,
                        next_attempt_at=None,
                        created_at=effective_now,
                        updated_at=effective_now,
                        completed_at=None,
                    )
                )
                for item in normalized_obligations:
                    initial_binding_status = (
                        CaptureBindingStatus.FAILED.value
                        if item.target_status
                        in {"invalid", "unavailable", "timeout", "failed"}
                        else CaptureBindingStatus.PENDING.value
                    )
                    connection.execute(
                        insert(CAPTURE_COMPLETION_BINDINGS_TABLE).values(
                            id=str(uuid4()),
                            tenant_id=normalized_tenant_id,
                            project_id=normalized_project_id,
                            operation_id=operation_id,
                            obligation_key=item.obligation_key,
                            target_key=item.target_key,
                            required=bool(item.required),
                            target_status=item.target_status,
                            expected_sha256=item.expected_sha256,
                            expected_size_bytes=item.expected_size_bytes,
                            expected_format=item.expected_format,
                            expected_file_name=item.expected_file_name,
                            expected_document_type=(
                                DocumentType(str(item.expected_document_type)).value
                                if item.expected_document_type is not None
                                else None
                            ),
                            expected_document_phase=(
                                DocumentPhase(str(item.expected_document_phase)).value
                                if item.expected_document_phase is not None
                                else None
                            ),
                            document_id=None,
                            bound_sha256=None,
                            binding_status=initial_binding_status,
                            failure_reason=item.failure_reason,
                            storage_recorded_at=None,
                            verified_at=None,
                            created_at=effective_now,
                            updated_at=effective_now,
                        )
                    )
                created_record = self._load_operation_with_bindings(
                    connection,
                    tenant_id=normalized_tenant_id,
                    operation_id=operation_id,
                )
                assert created_record is not None
                return created_record, True
        except IntegrityError as exc:
            # Handle concurrent reservation race on (tenant_id, project_id, operation_key)
            with self._engine.begin() as connection:
                existing_row = (
                    connection.execute(
                        select(CAPTURE_COMPLETION_OPERATIONS_TABLE)
                        .where(
                            and_(
                                CAPTURE_COMPLETION_OPERATIONS_TABLE.c.tenant_id
                                == normalized_tenant_id,
                                CAPTURE_COMPLETION_OPERATIONS_TABLE.c.project_id
                                == normalized_project_id,
                                CAPTURE_COMPLETION_OPERATIONS_TABLE.c.operation_key
                                == normalized_key,
                            )
                        )
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                if existing_row is not None:
                    if str(existing_row["manifest_sha256"]) != manifest_sha256:
                        raise CaptureCompletionConflictError(
                            "capture_operation_manifest_conflict"
                        ) from exc
                    bindings = self._load_bindings(
                        connection,
                        tenant_id=normalized_tenant_id,
                        operation_id=str(existing_row["id"]),
                    )
                    return _operation_from_mapping(existing_row, bindings), False
            raise

    def get_operation(
        self,
        *,
        tenant_id: str,
        operation_id: str,
    ) -> CaptureCompletionOperationRecord | None:
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        normalized_operation_id = normalize_uuid_string(operation_id)
        with self._engine.begin() as connection:
            return self._load_operation_with_bindings(
                connection,
                tenant_id=normalized_tenant_id,
                operation_id=normalized_operation_id,
            )

    def get_latest_operation_for_project(
        self,
        *,
        tenant_id: str,
        project_id: str,
        origins: Sequence[str] | None = None,
    ) -> CaptureCompletionOperationRecord | None:
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        normalized_project_id = normalize_uuid_string(project_id)
        conditions = [
            CAPTURE_COMPLETION_OPERATIONS_TABLE.c.tenant_id == normalized_tenant_id,
            CAPTURE_COMPLETION_OPERATIONS_TABLE.c.project_id == normalized_project_id,
        ]
        if origins is not None:
            conditions.append(
                CAPTURE_COMPLETION_OPERATIONS_TABLE.c.origin.in_(list(origins))
            )
        with self._engine.begin() as connection:
            row = (
                connection.execute(
                    select(CAPTURE_COMPLETION_OPERATIONS_TABLE)
                    .where(and_(*conditions))
                    .order_by(desc(CAPTURE_COMPLETION_OPERATIONS_TABLE.c.created_at))
                    .limit(1)
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            bindings = self._load_bindings(
                connection,
                tenant_id=normalized_tenant_id,
                operation_id=str(row["id"]),
            )
            return _operation_from_mapping(row, bindings)

    def list_due_operations(
        self,
        *,
        limit: int = 50,
        tenant_id: str | None = None,
        now: datetime | None = None,
    ) -> list[CaptureCompletionOperationRecord]:
        if limit < 1 or limit > 200:
            raise ValueError("limit must be between 1 and 200")
        with self._engine.begin() as connection:
            effective_now = _db_now(connection, now)
            conditions = [
                CAPTURE_COMPLETION_OPERATIONS_TABLE.c.status
                == CaptureCompletionStatus.RESERVED.value,
                or_(
                    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.claim_expires_at.is_(None),
                    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.claim_expires_at
                    <= effective_now,
                ),
                or_(
                    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.next_attempt_at.is_(None),
                    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.next_attempt_at
                    <= effective_now,
                ),
            ]
            if tenant_id is not None:
                conditions.append(
                    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.tenant_id
                    == normalize_uuid_string(tenant_id)
                )
            rows = (
                connection.execute(
                    select(CAPTURE_COMPLETION_OPERATIONS_TABLE)
                    .where(and_(*conditions))
                    .order_by(
                        asc(
                            func.coalesce(
                                CAPTURE_COMPLETION_OPERATIONS_TABLE.c.next_attempt_at,
                                CAPTURE_COMPLETION_OPERATIONS_TABLE.c.created_at,
                            )
                        ),
                        asc(CAPTURE_COMPLETION_OPERATIONS_TABLE.c.created_at),
                        asc(CAPTURE_COMPLETION_OPERATIONS_TABLE.c.id),
                    )
                    .limit(limit)
                )
                .mappings()
                .all()
            )
            return [
                _operation_from_mapping(
                    row,
                    self._load_bindings(
                        connection,
                        tenant_id=str(row["tenant_id"]),
                        operation_id=str(row["id"]),
                    ),
                )
                for row in rows
            ]

    def claim_operation(
        self,
        *,
        tenant_id: str,
        operation_id: str,
        claim_owner: str,
        lease_seconds: float = 60.0,
        respect_backoff: bool = True,
        now: datetime | None = None,
    ) -> CaptureCompletionOperationRecord | None:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        normalized_owner = str(claim_owner or "").strip()
        if not normalized_owner:
            raise ValueError("claim_owner is required")
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        normalized_operation_id = normalize_uuid_string(operation_id)
        new_token = str(uuid4())
        with self._engine.begin() as connection:
            effective_now = _db_now(connection, now)
            expires_at = effective_now + timedelta(seconds=lease_seconds)
            where_clauses = [
                CAPTURE_COMPLETION_OPERATIONS_TABLE.c.tenant_id == normalized_tenant_id,
                CAPTURE_COMPLETION_OPERATIONS_TABLE.c.id == normalized_operation_id,
                CAPTURE_COMPLETION_OPERATIONS_TABLE.c.status
                == CaptureCompletionStatus.RESERVED.value,
                or_(
                    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.claim_expires_at.is_(None),
                    CAPTURE_COMPLETION_OPERATIONS_TABLE.c.claim_expires_at
                    <= effective_now,
                ),
            ]
            if respect_backoff:
                where_clauses.append(
                    or_(
                        CAPTURE_COMPLETION_OPERATIONS_TABLE.c.next_attempt_at.is_(None),
                        CAPTURE_COMPLETION_OPERATIONS_TABLE.c.next_attempt_at
                        <= effective_now,
                    )
                )
            else:
                where_clauses.append(
                    or_(
                        CAPTURE_COMPLETION_OPERATIONS_TABLE.c.next_attempt_at.is_(None),
                        CAPTURE_COMPLETION_OPERATIONS_TABLE.c.next_attempt_at
                        <= effective_now,
                        CAPTURE_COMPLETION_OPERATIONS_TABLE.c.claim_owner
                        == normalized_owner,
                    )
                )
            result = connection.execute(
                update(CAPTURE_COMPLETION_OPERATIONS_TABLE)
                .where(and_(*where_clauses))
                .values(
                    claim_token=new_token,
                    claim_owner=normalized_owner,
                    claim_expires_at=expires_at,
                    fence_version=CAPTURE_COMPLETION_OPERATIONS_TABLE.c.fence_version
                    + 1,
                    updated_at=effective_now,
                )
            )
            if result.rowcount != 1:
                return None
            return self._load_operation_with_bindings(
                connection,
                tenant_id=normalized_tenant_id,
                operation_id=normalized_operation_id,
            )

    def record_stored_document_in_connection(
        self,
        connection: Connection,
        *,
        tenant_id: str,
        project_id: str,
        operation_id: str,
        obligation_key: str,
        document_id: str,
        bound_sha256: str,
        document_type: DocumentType | str,
        document_phase: DocumentPhase | str,
        claim_token: str,
        fence_version: int,
        now: datetime | None = None,
    ) -> CaptureCompletionBindingRecord:
        """Bind a stored document to an obligation inside an existing transaction.

        Global PostgreSQL lock hierarchy: ``projects`` -> ``documents`` ->
        ``capture_completion_operations``. When called from
        ``DocumentPersistenceMixin.store_document`` via
        ``on_persisted_in_connection``, the caller already holds the parent
        ``projects`` row ``FOR UPDATE`` before this method locks
        ``capture_completion_operations`` via ``_assert_active_fence``.
        """
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        normalized_project_id = normalize_uuid_string(project_id)
        normalized_operation_id = normalize_uuid_string(operation_id)
        normalized_document_id = normalize_uuid_string(document_id)
        resolved_type = DocumentType(str(document_type)).value
        resolved_phase = DocumentPhase(str(document_phase)).value
        effective_now = _db_now(connection, now)

        op_row = self._assert_active_fence(
            connection,
            tenant_id=normalized_tenant_id,
            operation_id=normalized_operation_id,
            claim_token=claim_token,
            fence_version=fence_version,
            now=effective_now,
        )
        if str(op_row["project_id"]) != normalized_project_id:
            raise ValueError("capture_operation_project_mismatch")

        binding_row = (
            connection.execute(
                select(CAPTURE_COMPLETION_BINDINGS_TABLE)
                .where(
                    and_(
                        CAPTURE_COMPLETION_BINDINGS_TABLE.c.tenant_id
                        == normalized_tenant_id,
                        CAPTURE_COMPLETION_BINDINGS_TABLE.c.project_id
                        == normalized_project_id,
                        CAPTURE_COMPLETION_BINDINGS_TABLE.c.operation_id
                        == normalized_operation_id,
                        CAPTURE_COMPLETION_BINDINGS_TABLE.c.obligation_key
                        == obligation_key,
                    )
                )
                .limit(1)
            )
            .mappings()
            .first()
        )
        if binding_row is None:
            raise KeyError(obligation_key)
        if str(binding_row["target_status"]) != "valid":
            raise ValueError("cannot bind document to non-valid obligation")
        if (
            str(binding_row["expected_sha256"]) != bound_sha256
            or str(binding_row["expected_document_type"]) != resolved_type
            or str(binding_row["expected_document_phase"]) != resolved_phase
        ):
            raise ValueError("capture_binding_natural_key_mismatch")

        doc_row = (
            connection.execute(
                select(DOCUMENTS_TABLE)
                .where(
                    and_(
                        DOCUMENTS_TABLE.c.tenant_id == normalized_tenant_id,
                        DOCUMENTS_TABLE.c.project_id == normalized_project_id,
                        DOCUMENTS_TABLE.c.id == normalized_document_id,
                    )
                )
                .limit(1)
            )
            .mappings()
            .first()
        )
        if doc_row is None:
            raise ValueError("capture_binding_document_not_found")
        if (
            str(doc_row["sha256"]) != bound_sha256
            or str(doc_row["document_type"]) != resolved_type
            or str(doc_row["document_phase"]) != resolved_phase
            or str(doc_row["artifact_verification_status"] or "")
            != ArtifactVerificationStatus.VERIFIED.value
        ):
            raise ValueError("capture_binding_document_verification_mismatch")

        connection.execute(
            update(CAPTURE_COMPLETION_BINDINGS_TABLE)
            .where(
                and_(
                    CAPTURE_COMPLETION_BINDINGS_TABLE.c.tenant_id
                    == normalized_tenant_id,
                    CAPTURE_COMPLETION_BINDINGS_TABLE.c.id == binding_row["id"],
                )
            )
            .values(
                document_id=normalized_document_id,
                bound_sha256=bound_sha256,
                binding_status=CaptureBindingStatus.STORED.value,
                failure_reason=None,
                storage_recorded_at=effective_now,
                updated_at=effective_now,
            )
        )
        updated = (
            connection.execute(
                select(CAPTURE_COMPLETION_BINDINGS_TABLE)
                .where(CAPTURE_COMPLETION_BINDINGS_TABLE.c.id == binding_row["id"])
                .limit(1)
            )
            .mappings()
            .one()
        )
        return _binding_from_mapping(updated)

    def record_stored_document(
        self,
        *,
        tenant_id: str,
        project_id: str,
        operation_id: str,
        obligation_key: str,
        document_id: str,
        bound_sha256: str,
        document_type: DocumentType | str,
        document_phase: DocumentPhase | str,
        claim_token: str,
        fence_version: int,
        now: datetime | None = None,
    ) -> CaptureCompletionBindingRecord:
        """Standalone wrapper around ``record_stored_document_in_connection``.

        Only locks ``capture_completion_operations`` (never acquires
        ``projects``), preserving the global lock order ``projects`` ->
        ``capture_completion_operations``.
        """
        with self._engine.begin() as connection:
            return self.record_stored_document_in_connection(
                connection,
                tenant_id=tenant_id,
                project_id=project_id,
                operation_id=operation_id,
                obligation_key=obligation_key,
                document_id=document_id,
                bound_sha256=bound_sha256,
                document_type=document_type,
                document_phase=document_phase,
                claim_token=claim_token,
                fence_version=fence_version,
                now=now,
            )

    def finalize_verified_operation(
        self,
        *,
        tenant_id: str,
        project_id: str,
        operation_id: str,
        claim_token: str,
        fence_version: int,
        verified_snapshots: dict[str, VerifiedBindingSnapshot],
        source_status_text: str | None = None,
        raw_snapshot: dict[str, object] | None = None,
        audit_actor_subject: str | None = None,
        now: datetime | None = None,
    ) -> CaptureCompletionOperationRecord:
        """Atomically recheck fence, bindings, audit, and promote project if eligible."""
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        normalized_project_id = normalize_uuid_string(project_id)
        normalized_operation_id = normalize_uuid_string(operation_id)

        with self._engine.begin() as connection:
            # Enforce global lock order: projects -> capture_completion_operations
            # before _assert_active_fence locks capture_completion_operations,
            # eliminating AB-BA deadlocks with store_document() while preserving
            # fence and project-mismatch exception precedence below.
            project_stmt = (
                select(PROJECTS_TABLE)
                .where(
                    and_(
                        PROJECTS_TABLE.c.tenant_id == normalized_tenant_id,
                        PROJECTS_TABLE.c.id == normalized_project_id,
                    )
                )
                .limit(1)
            )
            project_row = (
                connection.execute(_lock_clause(project_stmt, connection))
                .mappings()
                .first()
            )
            # Evaluate lease expiration using fresh post-lock database time when
            # no explicit clock override was supplied, so waiting on projects
            # FOR UPDATE cannot bypass lease expiry.
            op_row = self._assert_active_fence(
                connection,
                tenant_id=normalized_tenant_id,
                operation_id=normalized_operation_id,
                claim_token=claim_token,
                fence_version=fence_version,
                now=now,
            )
            effective_now = _db_now(connection, now)
            if str(op_row["project_id"]) != normalized_project_id:
                raise ValueError("capture_operation_project_mismatch")
            if project_row is None:
                raise KeyError(normalized_project_id)
            if not bool(op_row["collection_complete"]):
                raise ValueError("capture_operation_incomplete_collection")

            bindings = self._load_bindings(
                connection,
                tenant_id=normalized_tenant_id,
                operation_id=normalized_operation_id,
            )
            required_bindings = [b for b in bindings if b.required]
            if not required_bindings:
                raise ValueError("capture_operation_empty_required_manifest")

            requires_audit = bool(op_row["requires_audit"])
            verified_doc_rows: list[RowMapping] = []

            for binding in required_bindings:
                if binding.target_status != "valid":
                    raise ValueError(
                        f"required obligation {binding.obligation_key!r} is {binding.target_status}"
                    )
                if binding.binding_status not in {
                    CaptureBindingStatus.STORED,
                    CaptureBindingStatus.VERIFIED,
                }:
                    raise ValueError(
                        f"required obligation {binding.obligation_key!r} has no durable storage association"
                    )
                if binding.document_id is None:
                    raise ValueError(
                        f"required obligation {binding.obligation_key!r} is unbound"
                    )
                snapshot = verified_snapshots.get(binding.obligation_key)
                if snapshot is None:
                    raise ValueError(
                        f"missing outside-lock verification snapshot for {binding.obligation_key!r}"
                    )
                if snapshot.document_id != binding.document_id:
                    raise ValueError("verification_snapshot_document_mismatch")

                doc_row = (
                    connection.execute(
                        select(DOCUMENTS_TABLE)
                        .where(
                            and_(
                                DOCUMENTS_TABLE.c.tenant_id == normalized_tenant_id,
                                DOCUMENTS_TABLE.c.project_id == normalized_project_id,
                                DOCUMENTS_TABLE.c.id == binding.document_id,
                            )
                        )
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                if doc_row is None:
                    raise ValueError("bound_document_missing")
                if (
                    str(doc_row["sha256"]) != binding.expected_sha256
                    or str(doc_row["sha256"]) != snapshot.sha256
                    or str(doc_row["document_type"])
                    != (
                        binding.expected_document_type.value
                        if binding.expected_document_type is not None
                        else ""
                    )
                    or str(doc_row["document_phase"])
                    != (
                        binding.expected_document_phase.value
                        if binding.expected_document_phase is not None
                        else ""
                    )
                    or str(doc_row["storage_key"]) != snapshot.storage_key
                    or str(doc_row["artifact_verification_status"] or "")
                    != ArtifactVerificationStatus.VERIFIED.value
                    or str(doc_row["artifact_verified_format"] or "")
                    != snapshot.verified_format
                    or doc_row["artifact_verified_at"] is None
                    or doc_row["size_bytes"] is None
                    or int(doc_row["size_bytes"]) != snapshot.size_bytes
                ):
                    raise ValueError("bound_document_integrity_mismatch")

                if requires_audit:
                    audit_row = connection.execute(
                        select(AUDIT_LOG_EVENTS_TABLE.c.id)
                        .where(
                            AUDIT_LOG_EVENTS_TABLE.c.tenant_id == normalized_tenant_id,
                            AUDIT_LOG_EVENTS_TABLE.c.project_id
                            == normalized_project_id,
                            AUDIT_LOG_EVENTS_TABLE.c.document_id == binding.document_id,
                            AUDIT_LOG_EVENTS_TABLE.c.source == "document",
                            AUDIT_LOG_EVENTS_TABLE.c.entity_type == "document",
                            AUDIT_LOG_EVENTS_TABLE.c.entity_id == binding.document_id,
                            AUDIT_LOG_EVENTS_TABLE.c.event_type == "document.created",
                        )
                        .limit(1)
                    ).first()
                    if audit_row is None:
                        if audit_actor_subject:
                            connection.execute(
                                insert(AUDIT_LOG_EVENTS_TABLE).values(
                                    id=str(uuid4()),
                                    tenant_id=normalized_tenant_id,
                                    source="document",
                                    entity_type="document",
                                    entity_id=binding.document_id,
                                    project_id=normalized_project_id,
                                    document_id=binding.document_id,
                                    actor_subject=audit_actor_subject,
                                    event_type="document.created",
                                    summary=f"Stored document {doc_row['file_name']}",
                                    metadata_json={
                                        "document_type": str(doc_row["document_type"]),
                                        "document_phase": str(
                                            doc_row["document_phase"]
                                        ),
                                        "file_name": str(doc_row["file_name"]),
                                    },
                                    occurred_at=effective_now,
                                    created_at=effective_now,
                                )
                            )
                        else:
                            raise ValueError("missing_document_created_audit")

                verified_doc_rows.append(doc_row)

            # Mark all required bindings as verified inside the same atomic transaction
            for binding in required_bindings:
                connection.execute(
                    update(CAPTURE_COMPLETION_BINDINGS_TABLE)
                    .where(
                        and_(
                            CAPTURE_COMPLETION_BINDINGS_TABLE.c.tenant_id
                            == normalized_tenant_id,
                            CAPTURE_COMPLETION_BINDINGS_TABLE.c.id == binding.id,
                        )
                    )
                    .values(
                        binding_status=CaptureBindingStatus.VERIFIED.value,
                        verified_at=effective_now,
                        updated_at=effective_now,
                    )
                )

            current_state = ProjectState(str(project_row["project_state"]))
            has_current_final_tor = any(
                str(doc_row["document_type"]) == DocumentType.TOR.value
                and str(doc_row["document_phase"]) == DocumentPhase.FINAL.value
                and bool(doc_row["is_current"])
                for doc_row in verified_doc_rows
            )

            promoted_state: str | None = None
            if (
                bool(op_row["promotion_eligible"])
                and has_current_final_tor
                and current_state in _PROMOTABLE_TO_TOR_STATES
            ):
                promoted_state = ProjectState.TOR_DOWNLOADED.value
                resolved_status_text = (
                    str(source_status_text or "").strip()
                    or str(project_row["source_status_text"] or "").strip()
                    or "capture_completion_verified"
                )
                connection.execute(
                    update(PROJECTS_TABLE)
                    .where(
                        and_(
                            PROJECTS_TABLE.c.tenant_id == normalized_tenant_id,
                            PROJECTS_TABLE.c.id == normalized_project_id,
                        )
                    )
                    .values(
                        project_state=promoted_state,
                        last_changed_at=effective_now,
                        updated_at=effective_now,
                    )
                )
                status_event_stmt = _dialect_insert(
                    PROJECT_STATUS_EVENTS_TABLE, connection
                ).values(
                    id=str(uuid4()),
                    project_id=normalized_project_id,
                    observed_status_text=resolved_status_text,
                    normalized_status=promoted_state,
                    observed_at=effective_now,
                    run_id=op_row["run_id"],
                    raw_snapshot=raw_snapshot
                    or {"capture_operation_id": normalized_operation_id},
                    created_at=effective_now,
                )
                if hasattr(status_event_stmt, "on_conflict_do_nothing"):
                    status_event_stmt = status_event_stmt.on_conflict_do_nothing(
                        index_elements=[
                            PROJECT_STATUS_EVENTS_TABLE.c.project_id,
                            PROJECT_STATUS_EVENTS_TABLE.c.normalized_status,
                            PROJECT_STATUS_EVENTS_TABLE.c.observed_at,
                        ]
                    )
                connection.execute(status_event_stmt)

            connection.execute(
                update(CAPTURE_COMPLETION_OPERATIONS_TABLE)
                .where(
                    and_(
                        CAPTURE_COMPLETION_OPERATIONS_TABLE.c.tenant_id
                        == normalized_tenant_id,
                        CAPTURE_COMPLETION_OPERATIONS_TABLE.c.id
                        == normalized_operation_id,
                    )
                )
                .values(
                    status=CaptureCompletionStatus.COMPLETED.value,
                    failure_reason=None,
                    promoted_project_state=promoted_state,
                    completed_at=effective_now,
                    updated_at=effective_now,
                    claim_token=None,
                    claim_expires_at=None,
                )
            )
            completed = self._load_operation_with_bindings(
                connection,
                tenant_id=normalized_tenant_id,
                operation_id=normalized_operation_id,
            )
            assert completed is not None
            return completed

    def fail_operation(
        self,
        *,
        tenant_id: str,
        operation_id: str,
        claim_token: str,
        fence_version: int,
        failure_reason: str,
        now: datetime | None = None,
    ) -> CaptureCompletionOperationRecord:
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        normalized_operation_id = normalize_uuid_string(operation_id)
        bounded_reason = str(failure_reason or "capture_completion_failed").strip()[
            :256
        ]
        with self._engine.begin() as connection:
            effective_now = _db_now(connection, now)
            self._assert_active_fence(
                connection,
                tenant_id=normalized_tenant_id,
                operation_id=normalized_operation_id,
                claim_token=claim_token,
                fence_version=fence_version,
                now=effective_now,
            )
            connection.execute(
                update(CAPTURE_COMPLETION_OPERATIONS_TABLE)
                .where(
                    and_(
                        CAPTURE_COMPLETION_OPERATIONS_TABLE.c.tenant_id
                        == normalized_tenant_id,
                        CAPTURE_COMPLETION_OPERATIONS_TABLE.c.id
                        == normalized_operation_id,
                    )
                )
                .values(
                    status=CaptureCompletionStatus.FAILED.value,
                    failure_reason=bounded_reason,
                    claim_token=None,
                    claim_expires_at=None,
                    updated_at=effective_now,
                )
            )
            failed = self._load_operation_with_bindings(
                connection,
                tenant_id=normalized_tenant_id,
                operation_id=normalized_operation_id,
            )
            assert failed is not None
            return failed

    def defer_operation(
        self,
        *,
        tenant_id: str,
        operation_id: str,
        claim_token: str,
        fence_version: int,
        failure_reason: str,
        backoff_seconds: float = 30.0,
        now: datetime | None = None,
    ) -> CaptureCompletionOperationRecord:
        if backoff_seconds < 0:
            raise ValueError("backoff_seconds must be non-negative")
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        normalized_operation_id = normalize_uuid_string(operation_id)
        bounded_reason = str(failure_reason or "incomplete_evidence").strip()[:256]
        with self._engine.begin() as connection:
            effective_now = _db_now(connection, now)
            self._assert_active_fence(
                connection,
                tenant_id=normalized_tenant_id,
                operation_id=normalized_operation_id,
                claim_token=claim_token,
                fence_version=fence_version,
                now=effective_now,
            )
            connection.execute(
                update(CAPTURE_COMPLETION_OPERATIONS_TABLE)
                .where(
                    and_(
                        CAPTURE_COMPLETION_OPERATIONS_TABLE.c.tenant_id
                        == normalized_tenant_id,
                        CAPTURE_COMPLETION_OPERATIONS_TABLE.c.id
                        == normalized_operation_id,
                    )
                )
                .values(
                    failure_reason=bounded_reason,
                    attempt_count=CAPTURE_COMPLETION_OPERATIONS_TABLE.c.attempt_count
                    + 1,
                    next_attempt_at=effective_now + timedelta(seconds=backoff_seconds),
                    claim_token=None,
                    claim_expires_at=None,
                    updated_at=effective_now,
                )
            )
            deferred = self._load_operation_with_bindings(
                connection,
                tenant_id=normalized_tenant_id,
                operation_id=normalized_operation_id,
            )
            assert deferred is not None
            return deferred


def create_capture_completion_repository(
    *,
    database_url: str | None = None,
    engine: Engine | None = None,
    bootstrap_schema: bool = False,
) -> SqlCaptureCompletionRepository:
    return SqlCaptureCompletionRepository(
        database_url=database_url,
        engine=engine,
        bootstrap_schema=bootstrap_schema,
    )


__all__ = [
    "CAPTURE_COMPLETION_BINDINGS_TABLE",
    "CAPTURE_COMPLETION_OPERATIONS_TABLE",
    "CaptureCompletionBindingRecord",
    "CaptureCompletionConflictError",
    "CaptureCompletionFenceError",
    "CaptureCompletionOperationRecord",
    "CaptureObligationInput",
    "SqlCaptureCompletionRepository",
    "VerifiedBindingSnapshot",
    "create_capture_completion_repository",
]
