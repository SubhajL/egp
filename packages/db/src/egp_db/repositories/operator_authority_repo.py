"""Server-side audited, scoped, expiring, revocable operator authority persistence."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import hmac
import secrets
from uuid import uuid4

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Table,
    UniqueConstraint,
    and_,
    desc,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.engine import Connection, Engine, RowMapping

from egp_db.connection import DB_METADATA, create_shared_engine
from egp_db.db_utils import UUID_SQL_TYPE, normalize_database_url, normalize_uuid_string

METADATA = DB_METADATA

OPERATOR_TOKEN_PREFIX = "egpop_"
ALLOWED_OPERATOR_SCOPES: frozenset[str] = frozenset(
    {"pilot_admission", "pilot_custody_read"}
)
ALLOWED_OPERATOR_AUDIT_ACTIONS: frozenset[str] = frozenset(
    {"provisioned", "revoked", "admission_allowed", "admission_denied", "custody_read"}
)
ALLOWED_OPERATOR_AUDIT_OUTCOMES: frozenset[str] = frozenset({"allowed", "denied"})
MAX_OPERATOR_TTL_SECONDS = 30 * 24 * 3600

OPERATOR_PRINCIPALS_TABLE = Table(
    "operator_principals",
    METADATA,
    Column("id", UUID_SQL_TYPE, primary_key=True),
    Column(
        "tenant_id",
        UUID_SQL_TYPE,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("operator_name", String, nullable=False),
    Column("token_prefix", String, nullable=False),
    Column("token_hash", String, nullable=False, unique=True),
    Column("scopes_json", JSON, nullable=False),
    Column("status", String, nullable=False, default="active"),
    Column("issued_by", String, nullable=False),
    Column("issued_reason", String, nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("revoked_at", DateTime(timezone=True), nullable=True),
    Column("revoked_by", String, nullable=True),
    Column("revocation_reason", String, nullable=True),
    Column("last_used_at", DateTime(timezone=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("tenant_id", "id", name="operator_principals_tenant_id_id_key"),
    CheckConstraint(
        "status IN ('active', 'revoked')", name="operator_principals_status_check"
    ),
    CheckConstraint(
        "expires_at > created_at",
        name="operator_principals_expires_after_created_check",
    ),
    CheckConstraint(
        "(status = 'active' AND revoked_at IS NULL AND revoked_by IS NULL) "
        "OR (status = 'revoked' AND revoked_at IS NOT NULL AND revoked_by IS NOT NULL)",
        name="operator_principals_revoked_state_check",
    ),
)

Index(
    "idx_operator_principals_tenant_status",
    OPERATOR_PRINCIPALS_TABLE.c.tenant_id,
    OPERATOR_PRINCIPALS_TABLE.c.status,
    OPERATOR_PRINCIPALS_TABLE.c.expires_at,
)

OPERATOR_AUTHORITY_AUDIT_EVENTS_TABLE = Table(
    "operator_authority_audit_events",
    METADATA,
    Column("id", UUID_SQL_TYPE, primary_key=True),
    Column(
        "tenant_id",
        UUID_SQL_TYPE,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("operator_principal_id", UUID_SQL_TYPE, nullable=True),
    Column("action", String, nullable=False),
    Column("outcome", String, nullable=False),
    Column("actor_label", String, nullable=False),
    Column("reason_code", String, nullable=True),
    Column("discovery_job_id", UUID_SQL_TYPE, nullable=True),
    Column("metadata_json", JSON, nullable=True),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    ForeignKeyConstraint(
        ["tenant_id", "operator_principal_id"],
        ["operator_principals.tenant_id", "operator_principals.id"],
        name="operator_authority_audit_principal_fk",
        ondelete="NO ACTION",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "discovery_job_id"],
        ["discovery_jobs.tenant_id", "discovery_jobs.id"],
        name="operator_authority_audit_job_fk",
        ondelete="NO ACTION",
    ),
    CheckConstraint(
        "action IN ('provisioned', 'revoked', 'admission_allowed', "
        "'admission_denied', 'custody_read')",
        name="operator_authority_audit_action_check",
    ),
    CheckConstraint(
        "outcome IN ('allowed', 'denied')",
        name="operator_authority_audit_outcome_check",
    ),
)

Index(
    "idx_operator_authority_audit_tenant_occurred",
    OPERATOR_AUTHORITY_AUDIT_EVENTS_TABLE.c.tenant_id,
    OPERATOR_AUTHORITY_AUDIT_EVENTS_TABLE.c.occurred_at,
)
Index(
    "idx_operator_authority_audit_principal",
    OPERATOR_AUTHORITY_AUDIT_EVENTS_TABLE.c.tenant_id,
    OPERATOR_AUTHORITY_AUDIT_EVENTS_TABLE.c.operator_principal_id,
    OPERATOR_AUTHORITY_AUDIT_EVENTS_TABLE.c.occurred_at,
)


class OperatorAuthorityError(Exception):
    """Raised when operator credential authentication or authorization fails."""

    def __init__(
        self,
        detail: str,
        *,
        code: str,
        principal_id: str | None = None,
        actor_label: str | None = None,
        tenant_id: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.principal_id = principal_id
        self.actor_label = actor_label
        self.tenant_id = tenant_id


@dataclass(frozen=True, slots=True)
class OperatorPrincipalRecord:
    id: str
    tenant_id: str
    operator_name: str
    token_prefix: str
    scopes: tuple[str, ...]
    status: str
    issued_by: str
    issued_reason: str
    expires_at: str
    revoked_at: str | None
    revoked_by: str | None
    revocation_reason: str | None
    last_used_at: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class ProvisionedOperatorResult:
    principal: OperatorPrincipalRecord
    raw_token: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class OperatorAuditEventRecord:
    id: str
    tenant_id: str
    operator_principal_id: str | None
    action: str
    outcome: str
    actor_label: str
    reason_code: str | None
    discovery_job_id: str | None
    metadata_json: dict[str, object] | None
    occurred_at: str
    created_at: str


def _now() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _to_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _as_utc(value).isoformat()


def _db_clock_now(
    connection: Connection, *, explicit_now: datetime | None = None
) -> datetime:
    """Return fresh wall-clock time on PostgreSQL (clock_timestamp) or UTC on SQLite."""

    if explicit_now is not None:
        return _as_utc(explicit_now)
    if connection.dialect.name != "sqlite":
        db_now = connection.execute(text("SELECT clock_timestamp()")).scalar_one()
        if isinstance(db_now, datetime):
            return _as_utc(db_now)
    return _now()


def hash_operator_token(raw_token: str) -> str:
    return sha256(raw_token.encode("utf-8")).hexdigest()


def _is_valid_raw_token_syntax(raw_token: str | None) -> bool:
    if not isinstance(raw_token, str):
        return False
    if not raw_token or raw_token != raw_token.strip():
        return False
    if not raw_token.startswith(OPERATOR_TOKEN_PREFIX):
        return False
    if len(raw_token) < len(OPERATOR_TOKEN_PREFIX) + 16:
        return False
    if "," in raw_token or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in raw_token):
        return False
    return True


def _normalize_scopes(scopes: Sequence[str]) -> tuple[str, ...]:
    normalized = sorted({str(scope).strip() for scope in scopes if str(scope).strip()})
    if not normalized:
        raise ValueError("at least one operator scope is required")
    invalid = [scope for scope in normalized if scope not in ALLOWED_OPERATOR_SCOPES]
    if invalid:
        raise ValueError(f"unsupported operator scopes: {', '.join(invalid)}")
    return tuple(normalized)


def _principal_from_mapping(row: RowMapping) -> OperatorPrincipalRecord:
    raw_scopes = row["scopes_json"]
    scopes = tuple(str(s) for s in raw_scopes) if isinstance(raw_scopes, list) else ()
    return OperatorPrincipalRecord(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        operator_name=str(row["operator_name"]),
        token_prefix=str(row["token_prefix"]),
        scopes=scopes,
        status=str(row["status"]),
        issued_by=str(row["issued_by"]),
        issued_reason=str(row["issued_reason"]),
        expires_at=_to_iso(row["expires_at"]) or "",
        revoked_at=_to_iso(row["revoked_at"]),
        revoked_by=str(row["revoked_by"]) if row["revoked_by"] is not None else None,
        revocation_reason=(
            str(row["revocation_reason"])
            if row["revocation_reason"] is not None
            else None
        ),
        last_used_at=_to_iso(row["last_used_at"]),
        created_at=_to_iso(row["created_at"]) or "",
        updated_at=_to_iso(row["updated_at"]) or "",
    )


def _audit_from_mapping(row: RowMapping) -> OperatorAuditEventRecord:
    meta = row["metadata_json"] if isinstance(row["metadata_json"], dict) else None
    return OperatorAuditEventRecord(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        operator_principal_id=(
            str(row["operator_principal_id"])
            if row["operator_principal_id"] is not None
            else None
        ),
        action=str(row["action"]),
        outcome=str(row["outcome"]),
        actor_label=str(row["actor_label"]),
        reason_code=str(row["reason_code"]) if row["reason_code"] is not None else None,
        discovery_job_id=(
            str(row["discovery_job_id"])
            if row["discovery_job_id"] is not None
            else None
        ),
        metadata_json=meta,
        occurred_at=_to_iso(row["occurred_at"]) or "",
        created_at=_to_iso(row["created_at"]) or "",
    )


def record_operator_audit_event_on_connection(
    connection: Connection,
    *,
    tenant_id: str,
    operator_principal_id: str | None,
    action: str,
    outcome: str,
    actor_label: str,
    reason_code: str | None = None,
    discovery_job_id: str | None = None,
    metadata_json: dict[str, object] | None = None,
    now: datetime | None = None,
) -> str:
    """Append one immutable operator authority audit row on an active connection."""

    if action not in ALLOWED_OPERATOR_AUDIT_ACTIONS:
        raise ValueError(f"unsupported operator audit action: {action!r}")
    if outcome not in ALLOWED_OPERATOR_AUDIT_OUTCOMES:
        raise ValueError(f"unsupported operator audit outcome: {outcome!r}")
    normalized_actor = str(actor_label or "").strip() or "unknown"
    event_id = str(uuid4())
    timestamp = _db_clock_now(connection, explicit_now=now)
    connection.execute(
        insert(OPERATOR_AUTHORITY_AUDIT_EVENTS_TABLE).values(
            id=event_id,
            tenant_id=normalize_uuid_string(tenant_id),
            operator_principal_id=(
                normalize_uuid_string(operator_principal_id)
                if operator_principal_id is not None
                else None
            ),
            action=action,
            outcome=outcome,
            actor_label=normalized_actor,
            reason_code=str(reason_code).strip() if reason_code else None,
            discovery_job_id=(
                normalize_uuid_string(discovery_job_id)
                if discovery_job_id is not None
                else None
            ),
            metadata_json=dict(metadata_json) if metadata_json is not None else None,
            occurred_at=timestamp,
            created_at=timestamp,
        )
    )
    return event_id


def authenticate_operator_token_on_connection(
    connection: Connection,
    *,
    raw_token: str | None,
    required_scope: str,
    tenant_id: str | None = None,
    now: datetime | None = None,
    lock_for_update: bool = False,
    touch_last_used: bool = True,
) -> OperatorPrincipalRecord:
    """Authenticate an operator token live on the caller's connection.

    When ``lock_for_update=True`` on PostgreSQL, locks the ``operator_principals``
    row ``FOR UPDATE`` before evaluating ``status`` and ``expires_at`` against
    fresh ``clock_timestamp()``, closing revocation/expiry races during lock waits.
    """

    if required_scope not in ALLOWED_OPERATOR_SCOPES:
        raise ValueError(f"unsupported operator scope: {required_scope!r}")
    if not _is_valid_raw_token_syntax(raw_token):
        raise OperatorAuthorityError(
            "invalid operator token",
            code="operator_token_invalid",
        )
    assert raw_token is not None
    digest = hash_operator_token(raw_token)
    tenants_table = METADATA.tables["tenants"]

    stmt = select(OPERATOR_PRINCIPALS_TABLE).where(
        OPERATOR_PRINCIPALS_TABLE.c.token_hash == digest
    )
    if lock_for_update and connection.dialect.name != "sqlite":
        stmt = stmt.with_for_update()

    row = connection.execute(stmt).mappings().first()
    if row is None or not hmac.compare_digest(str(row["token_hash"]), digest):
        raise OperatorAuthorityError(
            "invalid operator token",
            code="operator_token_invalid",
        )

    principal = _principal_from_mapping(row)
    tenant_is_active = connection.execute(
        select(tenants_table.c.is_active).where(
            tenants_table.c.id == principal.tenant_id
        )
    ).scalar_one_or_none()

    if principal.status == "revoked" or principal.revoked_at is not None:
        raise OperatorAuthorityError(
            "operator token has been revoked",
            code="operator_token_revoked",
            principal_id=principal.id,
            actor_label=principal.operator_name,
            tenant_id=principal.tenant_id,
        )

    current_time = _db_clock_now(connection, explicit_now=now)
    expires_at = _as_utc(row["expires_at"])
    if expires_at <= current_time:
        raise OperatorAuthorityError(
            "operator token has expired",
            code="operator_token_expired",
            principal_id=principal.id,
            actor_label=principal.operator_name,
            tenant_id=principal.tenant_id,
        )

    if not bool(tenant_is_active):
        raise OperatorAuthorityError(
            "operator tenant is not active",
            code="operator_tenant_inactive",
            principal_id=principal.id,
            actor_label=principal.operator_name,
            tenant_id=principal.tenant_id,
        )

    if tenant_id is not None:
        try:
            normalized_target_tenant = normalize_uuid_string(tenant_id)
        except (TypeError, ValueError) as exc:
            raise OperatorAuthorityError(
                "operator token is not authorized for target tenant",
                code="operator_tenant_mismatch",
                principal_id=principal.id,
                actor_label=principal.operator_name,
                tenant_id=principal.tenant_id,
            ) from exc
        if normalized_target_tenant != principal.tenant_id:
            raise OperatorAuthorityError(
                "operator token is not authorized for target tenant",
                code="operator_tenant_mismatch",
                principal_id=principal.id,
                actor_label=principal.operator_name,
                tenant_id=principal.tenant_id,
            )

    if required_scope not in principal.scopes:
        raise OperatorAuthorityError(
            f"operator token lacks required scope '{required_scope}'",
            code="operator_scope_denied",
            principal_id=principal.id,
            actor_label=principal.operator_name,
            tenant_id=principal.tenant_id,
        )

    if touch_last_used:
        connection.execute(
            update(OPERATOR_PRINCIPALS_TABLE)
            .where(OPERATOR_PRINCIPALS_TABLE.c.id == principal.id)
            .values(last_used_at=current_time, updated_at=current_time)
        )
        updated_row = (
            connection.execute(
                select(OPERATOR_PRINCIPALS_TABLE).where(
                    OPERATOR_PRINCIPALS_TABLE.c.id == principal.id
                )
            )
            .mappings()
            .one()
        )
        principal = _principal_from_mapping(updated_row)

    return principal


class SqlOperatorAuthorityRepository:
    def __init__(
        self,
        *,
        database_url: str | None = None,
        engine: Engine | None = None,
        bootstrap_schema: bool = False,
    ) -> None:
        if engine is None and database_url is None:
            raise ValueError("database_url or engine is required")
        self._database_url = (
            normalize_database_url(database_url) if database_url is not None else None
        )
        self._engine = engine or create_shared_engine(self._database_url or "")
        if bootstrap_schema:
            METADATA.create_all(self._engine)

    def provision_operator(
        self,
        *,
        tenant_id: str,
        operator_name: str,
        scopes: Sequence[str],
        ttl_seconds: int,
        issued_by: str,
        issued_reason: str,
        now: datetime | None = None,
    ) -> ProvisionedOperatorResult:
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        normalized_name = str(operator_name or "").strip()
        if not normalized_name:
            raise ValueError("operator_name is required")
        normalized_issuer = str(issued_by or "").strip()
        if not normalized_issuer:
            raise ValueError("issued_by is required")
        normalized_reason = str(issued_reason or "").strip()
        if not normalized_reason:
            raise ValueError("issued_reason is required")
        normalized_scopes = _normalize_scopes(scopes)
        ttl = int(ttl_seconds)
        if ttl < 1 or ttl > MAX_OPERATOR_TTL_SECONDS:
            raise ValueError(
                f"ttl_seconds must be between 1 and {MAX_OPERATOR_TTL_SECONDS}"
            )

        raw_token = f"{OPERATOR_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
        token_prefix = raw_token[:14]
        token_hash = hash_operator_token(raw_token)
        principal_id = str(uuid4())
        tenants_table = METADATA.tables["tenants"]

        with self._engine.begin() as connection:
            tenant_stmt = select(tenants_table.c.id, tenants_table.c.is_active).where(
                tenants_table.c.id == normalized_tenant_id
            )
            if connection.dialect.name != "sqlite":
                tenant_stmt = tenant_stmt.with_for_update()
            tenant_row = connection.execute(tenant_stmt).mappings().first()
            if tenant_row is None:
                raise KeyError(tenant_id)
            if not bool(tenant_row["is_active"]):
                raise ValueError("cannot provision operator for inactive tenant")

            created_at = _db_clock_now(connection, explicit_now=now)
            expires_at = created_at + timedelta(seconds=ttl)
            connection.execute(
                insert(OPERATOR_PRINCIPALS_TABLE).values(
                    id=principal_id,
                    tenant_id=normalized_tenant_id,
                    operator_name=normalized_name,
                    token_prefix=token_prefix,
                    token_hash=token_hash,
                    scopes_json=list(normalized_scopes),
                    status="active",
                    issued_by=normalized_issuer,
                    issued_reason=normalized_reason,
                    expires_at=expires_at,
                    revoked_at=None,
                    revoked_by=None,
                    revocation_reason=None,
                    last_used_at=None,
                    created_at=created_at,
                    updated_at=created_at,
                )
            )
            record_operator_audit_event_on_connection(
                connection,
                tenant_id=normalized_tenant_id,
                operator_principal_id=principal_id,
                action="provisioned",
                outcome="allowed",
                actor_label=normalized_issuer,
                metadata_json={
                    "operator_name": normalized_name,
                    "token_prefix": token_prefix,
                    "scopes": list(normalized_scopes),
                    "expires_at": expires_at.isoformat(),
                    "reason": normalized_reason,
                },
                now=created_at,
            )
            stored_row = (
                connection.execute(
                    select(OPERATOR_PRINCIPALS_TABLE).where(
                        OPERATOR_PRINCIPALS_TABLE.c.id == principal_id
                    )
                )
                .mappings()
                .one()
            )
        return ProvisionedOperatorResult(
            principal=_principal_from_mapping(stored_row),
            raw_token=raw_token,
        )

    def revoke_operator(
        self,
        *,
        tenant_id: str,
        operator_id: str,
        revoked_by: str,
        reason: str,
        now: datetime | None = None,
    ) -> OperatorPrincipalRecord:
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        normalized_operator_id = normalize_uuid_string(operator_id)
        normalized_actor = str(revoked_by or "").strip()
        if not normalized_actor:
            raise ValueError("revoked_by is required")
        normalized_reason = str(reason or "").strip()
        if not normalized_reason:
            raise ValueError("reason is required")

        tenants_table = METADATA.tables["tenants"]
        with self._engine.begin() as connection:
            # Lock hierarchy: tenants FOR UPDATE -> operator_principals FOR UPDATE
            # (matches admission lock order to prevent 40P01 deadlock on concurrent revocation).
            if connection.dialect.name != "sqlite":
                tenant_exists = connection.execute(
                    select(tenants_table.c.id)
                    .where(tenants_table.c.id == normalized_tenant_id)
                    .with_for_update()
                ).scalar_one_or_none()
                if tenant_exists is None:
                    raise KeyError(operator_id)
            stmt = select(OPERATOR_PRINCIPALS_TABLE).where(
                and_(
                    OPERATOR_PRINCIPALS_TABLE.c.tenant_id == normalized_tenant_id,
                    OPERATOR_PRINCIPALS_TABLE.c.id == normalized_operator_id,
                )
            )
            if connection.dialect.name != "sqlite":
                stmt = stmt.with_for_update()
            row = connection.execute(stmt).mappings().first()
            if row is None:
                raise KeyError(operator_id)

            revoked_at = _db_clock_now(connection, explicit_now=now)
            if str(row["status"]) != "revoked":
                connection.execute(
                    update(OPERATOR_PRINCIPALS_TABLE)
                    .where(
                        and_(
                            OPERATOR_PRINCIPALS_TABLE.c.tenant_id
                            == normalized_tenant_id,
                            OPERATOR_PRINCIPALS_TABLE.c.id == normalized_operator_id,
                        )
                    )
                    .values(
                        status="revoked",
                        revoked_at=revoked_at,
                        revoked_by=normalized_actor,
                        revocation_reason=normalized_reason,
                        updated_at=revoked_at,
                    )
                )
                record_operator_audit_event_on_connection(
                    connection,
                    tenant_id=normalized_tenant_id,
                    operator_principal_id=normalized_operator_id,
                    action="revoked",
                    outcome="allowed",
                    actor_label=normalized_actor,
                    metadata_json={
                        "operator_name": str(row["operator_name"]),
                        "token_prefix": str(row["token_prefix"]),
                        "reason": normalized_reason,
                    },
                    now=revoked_at,
                )
            updated_row = (
                connection.execute(
                    select(OPERATOR_PRINCIPALS_TABLE).where(
                        OPERATOR_PRINCIPALS_TABLE.c.id == normalized_operator_id
                    )
                )
                .mappings()
                .one()
            )
        return _principal_from_mapping(updated_row)

    def authenticate_token(
        self,
        *,
        raw_token: str | None,
        required_scope: str,
        tenant_id: str | None = None,
        now: datetime | None = None,
        touch_last_used: bool = True,
    ) -> OperatorPrincipalRecord:
        with self._engine.begin() as connection:
            return authenticate_operator_token_on_connection(
                connection,
                raw_token=raw_token,
                required_scope=required_scope,
                tenant_id=tenant_id,
                now=now,
                lock_for_update=touch_last_used,
                touch_last_used=touch_last_used,
            )

    def record_audit_event(
        self,
        *,
        tenant_id: str,
        operator_principal_id: str | None,
        action: str,
        outcome: str,
        actor_label: str,
        reason_code: str | None = None,
        discovery_job_id: str | None = None,
        metadata_json: dict[str, object] | None = None,
        now: datetime | None = None,
    ) -> str:
        """Persist an audit row in an independent committed transaction."""

        with self._engine.begin() as connection:
            return record_operator_audit_event_on_connection(
                connection,
                tenant_id=tenant_id,
                operator_principal_id=operator_principal_id,
                action=action,
                outcome=outcome,
                actor_label=actor_label,
                reason_code=reason_code,
                discovery_job_id=discovery_job_id,
                metadata_json=metadata_json,
                now=now,
            )

    def list_operators(self, *, tenant_id: str) -> list[OperatorPrincipalRecord]:
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        with self._engine.connect() as connection:
            rows = (
                connection.execute(
                    select(OPERATOR_PRINCIPALS_TABLE)
                    .where(
                        OPERATOR_PRINCIPALS_TABLE.c.tenant_id == normalized_tenant_id
                    )
                    .order_by(
                        desc(OPERATOR_PRINCIPALS_TABLE.c.created_at),
                        OPERATOR_PRINCIPALS_TABLE.c.id,
                    )
                )
                .mappings()
                .all()
            )
        return [_principal_from_mapping(row) for row in rows]

    def list_audit_events(
        self,
        *,
        tenant_id: str,
        limit: int = 50,
    ) -> list[OperatorAuditEventRecord]:
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        bounded_limit = max(1, min(100, int(limit)))
        with self._engine.connect() as connection:
            rows = (
                connection.execute(
                    select(OPERATOR_AUTHORITY_AUDIT_EVENTS_TABLE)
                    .where(
                        OPERATOR_AUTHORITY_AUDIT_EVENTS_TABLE.c.tenant_id
                        == normalized_tenant_id
                    )
                    .order_by(
                        desc(OPERATOR_AUTHORITY_AUDIT_EVENTS_TABLE.c.occurred_at),
                        OPERATOR_AUTHORITY_AUDIT_EVENTS_TABLE.c.id,
                    )
                    .limit(bounded_limit)
                )
                .mappings()
                .all()
            )
        return [_audit_from_mapping(row) for row in rows]


def create_operator_authority_repository(
    *,
    database_url: str | None = None,
    engine: Engine | None = None,
    bootstrap_schema: bool = False,
) -> SqlOperatorAuthorityRepository:
    return SqlOperatorAuthorityRepository(
        database_url=database_url,
        engine=engine,
        bootstrap_schema=bootstrap_schema,
    )
