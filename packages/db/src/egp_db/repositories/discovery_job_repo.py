"""Durable outbox for immediate discovery dispatch."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Table,
    UniqueConstraint,
    and_,
    case,
    func,
    insert,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.engine import Connection, Engine, RowMapping

from egp_db.connection import DB_METADATA, create_shared_engine
from egp_db.db_utils import UUID_SQL_TYPE, normalize_database_url, normalize_uuid_string
from egp_db.pilot_admission import (
    PILOT_ALLOWED_ADMISSION_PRODUCERS,
    DiscoveryAdmissionActor,
    DiscoveryAdmissionPolicy,
    PilotAdmissionDeniedError,
    assert_policy_not_weakened,
    assert_read_committed_isolation,
    resolve_discovery_admission_policy_from_env,
)
from egp_db.repositories.operator_authority_repo import (
    OperatorAuthorityError,
    OperatorPrincipalRecord,
    _db_clock_now,
    authenticate_operator_token_on_connection,
    record_operator_audit_event_on_connection,
)
from egp_db.repositories.recrawl_request_repo import RECRAWL_REQUESTS_TABLE
from egp_shared_types.enums import (
    IN_FLIGHT_DISCOVERY_JOB_STATUS_VALUES,
    DiscoveryFailureCode,
    ExecutionBackend,
)
from egp_shared_types.exact_canary import ExactIngestionCanaryTarget


METADATA = DB_METADATA
DISCOVERY_FAILURE_CODE_VALUES = tuple(code.value for code in DiscoveryFailureCode)
DISCOVERY_FAILURE_CODE_SQL = ", ".join(
    f"'{value}'" for value in DISCOVERY_FAILURE_CODE_VALUES
)
EXECUTION_BACKEND_VALUES = tuple(backend.value for backend in ExecutionBackend)
EXECUTION_BACKEND_SQL = ", ".join(f"'{value}'" for value in EXECUTION_BACKEND_VALUES)

DISCOVERY_JOBS_TABLE = Table(
    "discovery_jobs",
    METADATA,
    Column("id", UUID_SQL_TYPE, primary_key=True),
    Column("tenant_id", UUID_SQL_TYPE, nullable=False),
    Column(
        "profile_id",
        UUID_SQL_TYPE,
        ForeignKey("crawl_profiles.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("profile_type", String, nullable=False),
    Column("keyword", String, nullable=False),
    Column("trigger_type", String, nullable=False, default="profile_created"),
    Column("live", Boolean, nullable=False, default=True),
    Column(
        "recrawl_request_id",
        UUID_SQL_TYPE,
        ForeignKey(RECRAWL_REQUESTS_TABLE.c.id, ondelete="SET NULL"),
        nullable=True,
    ),
    Column("admitted_by_operator_id", UUID_SQL_TYPE, nullable=True),
    Column("job_status", String, nullable=False, default="pending"),
    Column(
        "execution_backend",
        String,
        nullable=False,
        default=ExecutionBackend.LEGACY.value,
        server_default=text(f"'{ExecutionBackend.LEGACY.value}'"),
    ),
    Column("attempt_count", Integer, nullable=False, default=0),
    Column("last_error", String, nullable=True),
    Column("last_error_code", String, nullable=True),
    Column("next_attempt_at", DateTime(timezone=True), nullable=False),
    Column("processing_started_at", DateTime(timezone=True), nullable=True),
    Column("claim_token", UUID_SQL_TYPE, nullable=True),
    Column("lease_expires_at", DateTime(timezone=True), nullable=True),
    Column("lease_heartbeat_at", DateTime(timezone=True), nullable=True),
    Column("dispatched_at", DateTime(timezone=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint(
        f"last_error_code IS NULL OR last_error_code IN ({DISCOVERY_FAILURE_CODE_SQL})",
        name="discovery_jobs_last_error_code_check",
    ),
    # Mirrors migration 034. Without it the SQLite bootstrap used by tests would
    # accept a backend value PostgreSQL rejects, and such a row would be
    # invisible to every claimer.
    CheckConstraint(
        f"execution_backend IN ({EXECUTION_BACKEND_SQL})",
        name="discovery_jobs_execution_backend_check",
    ),
    UniqueConstraint("tenant_id", "id", name="discovery_jobs_tenant_id_id_key"),
    ForeignKeyConstraint(
        ["tenant_id", "admitted_by_operator_id"],
        ["operator_principals.tenant_id", "operator_principals.id"],
        name="discovery_jobs_admitted_operator_fk",
        ondelete="NO ACTION",
    ),
)


def _no_active_correlated_run_predicate():
    """Exclude jobs while a tenant-matched correlated run is still active."""
    from egp_db.repositories.run_repo import CRAWL_RUNS_TABLE

    return (
        ~select(CRAWL_RUNS_TABLE.c.id)
        .where(
            and_(
                CRAWL_RUNS_TABLE.c.tenant_id == DISCOVERY_JOBS_TABLE.c.tenant_id,
                CRAWL_RUNS_TABLE.c.discovery_job_id == DISCOVERY_JOBS_TABLE.c.id,
                CRAWL_RUNS_TABLE.c.status.in_(("queued", "running")),
            )
        )
        .exists()
    )


def _exact_canary_claim_conditions(
    target: ExactIngestionCanaryTarget,
) -> tuple[list[object], object]:
    """Build the complete exact-target predicate used by select and CAS paths."""

    from egp_db.repositories.profile_repo import (
        CRAWL_PROFILE_KEYWORDS_TABLE,
        CRAWL_PROFILES_TABLE,
    )

    profile_matches = (
        select(CRAWL_PROFILES_TABLE.c.id)
        .where(
            and_(
                CRAWL_PROFILES_TABLE.c.tenant_id == target.tenant_id,
                CRAWL_PROFILES_TABLE.c.id == target.profile_id,
                CRAWL_PROFILES_TABLE.c.profile_type
                == DISCOVERY_JOBS_TABLE.c.profile_type,
                CRAWL_PROFILES_TABLE.c.execution_backend
                == ExecutionBackend.LEGACY.value,
                CRAWL_PROFILES_TABLE.c.max_pages_per_keyword
                == target.max_pages_per_keyword,
            )
        )
        .correlate(DISCOVERY_JOBS_TABLE)
        .exists()
    )
    keyword_matches = (
        select(CRAWL_PROFILE_KEYWORDS_TABLE.c.id)
        .where(
            and_(
                CRAWL_PROFILE_KEYWORDS_TABLE.c.profile_id == target.profile_id,
                CRAWL_PROFILE_KEYWORDS_TABLE.c.keyword == target.keyword,
            )
        )
        .correlate(DISCOVERY_JOBS_TABLE)
        .exists()
    )
    return (
        [
            DISCOVERY_JOBS_TABLE.c.tenant_id == target.tenant_id,
            DISCOVERY_JOBS_TABLE.c.id == target.job_id,
            DISCOVERY_JOBS_TABLE.c.profile_id == target.profile_id,
            DISCOVERY_JOBS_TABLE.c.keyword == target.keyword,
            DISCOVERY_JOBS_TABLE.c.live.is_(True),
            DISCOVERY_JOBS_TABLE.c.execution_backend == ExecutionBackend.LEGACY.value,
            profile_matches,
            keyword_matches,
        ],
        CRAWL_PROFILES_TABLE,
    )


Index(
    "idx_discovery_jobs_pending_due",
    DISCOVERY_JOBS_TABLE.c.job_status,
    DISCOVERY_JOBS_TABLE.c.next_attempt_at,
    DISCOVERY_JOBS_TABLE.c.lease_expires_at,
)


@dataclass(frozen=True, slots=True)
class DiscoveryJobRecord:
    id: str
    tenant_id: str
    profile_id: str
    profile_type: str
    keyword: str
    trigger_type: str
    live: bool
    job_status: str
    attempt_count: int
    last_error: str | None
    last_error_code: str | None
    next_attempt_at: str
    processing_started_at: str | None
    claim_token: str | None
    lease_expires_at: str | None
    lease_heartbeat_at: str | None
    dispatched_at: str | None
    created_at: str
    updated_at: str
    recrawl_request_id: str | None = None
    execution_backend: str = ExecutionBackend.LEGACY.value
    admitted_by_operator_id: str | None = None


@dataclass(frozen=True, slots=True)
class DiscoveryJobEnqueueResult:
    job: DiscoveryJobRecord
    created: bool


@dataclass(frozen=True, slots=True)
class DiscoveryQueueSnapshot:
    pending_count: int
    claimable_count: int
    leased_count: int
    retry_scheduled_count: int
    oldest_claimable_age_seconds: int | None = None

    @classmethod
    def empty(cls) -> DiscoveryQueueSnapshot:
        return cls(
            pending_count=0,
            claimable_count=0,
            leased_count=0,
            retry_scheduled_count=0,
            oldest_claimable_age_seconds=None,
        )


class StaleDiscoveryJobClaimError(RuntimeError):
    """Raised when an expired or superseded owner tries to mutate a job."""


def _repo_clock_now(
    connection: Connection,
    *,
    explicit_now: datetime | None = None,
) -> datetime:
    if explicit_now is not None:
        return _as_utc(explicit_now)
    if connection.dialect.name != "sqlite":
        return _db_clock_now(connection)
    return _now()


def _now() -> datetime:
    return datetime.now(UTC)


def _to_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat()


def _is_pilot_eligible_pending_job(
    row: RowMapping,
    *,
    policy: DiscoveryAdmissionPolicy,
    tenant_id: str,
) -> bool:
    if not policy.is_pilot_mode:
        return True
    return (
        tenant_id == policy.sole_allowed_tenant_id
        and str(row["job_status"]) == "pending"
        and row["admitted_by_operator_id"] is not None
        and str(row["execution_backend"]) == ExecutionBackend.LEGACY.value
    )


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _job_from_mapping(row: RowMapping) -> DiscoveryJobRecord:
    return DiscoveryJobRecord(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        profile_id=str(row["profile_id"]),
        profile_type=str(row["profile_type"]),
        keyword=str(row["keyword"]),
        trigger_type=str(row["trigger_type"]),
        live=bool(row["live"]),
        recrawl_request_id=(
            str(row["recrawl_request_id"])
            if row["recrawl_request_id"] is not None
            else None
        ),
        job_status=str(row["job_status"]),
        attempt_count=int(row["attempt_count"]),
        last_error=str(row["last_error"]) if row["last_error"] is not None else None,
        last_error_code=(
            str(row["last_error_code"]) if row["last_error_code"] is not None else None
        ),
        next_attempt_at=_to_iso(row["next_attempt_at"]) or "",
        processing_started_at=_to_iso(row["processing_started_at"]),
        claim_token=(
            str(row["claim_token"]) if row["claim_token"] is not None else None
        ),
        lease_expires_at=_to_iso(row["lease_expires_at"]),
        lease_heartbeat_at=_to_iso(row["lease_heartbeat_at"]),
        dispatched_at=_to_iso(row["dispatched_at"]),
        created_at=_to_iso(row["created_at"]) or "",
        updated_at=_to_iso(row["updated_at"]) or "",
        execution_backend=str(row["execution_backend"]),
        admitted_by_operator_id=(
            str(row["admitted_by_operator_id"])
            if row.get("admitted_by_operator_id") is not None
            else None
        ),
    )


class ProfileNotFoundForTenantError(ValueError):
    """The owning profile is absent, or belongs to a different tenant."""


def resolve_profile_execution_backend(
    connection,
    *,
    tenant_id: str,
    profile_id: str,
    forbid_agent_backend: bool = False,
    lock_for_update: bool = False,
) -> str:
    """Derive a job's execution backend from its owning profile. FAILS CLOSED.

    Must run on the CALLER'S connection, inside the same transaction as the
    insert, so routing cannot be decided against a profile that changes before the
    row lands.
    """

    from egp_db.repositories.profile_repo import CRAWL_PROFILES_TABLE

    stmt = select(CRAWL_PROFILES_TABLE.c.execution_backend).where(
        and_(
            CRAWL_PROFILES_TABLE.c.tenant_id == normalize_uuid_string(tenant_id),
            CRAWL_PROFILES_TABLE.c.id == normalize_uuid_string(profile_id),
        )
    )
    if lock_for_update and connection.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = connection.execute(stmt).scalars().first()
    if row is None:
        raise ProfileNotFoundForTenantError(
            f"profile {profile_id} does not exist for tenant {tenant_id}; "
            "refusing to create a discovery job"
        )
    resolved = str(row)
    if forbid_agent_backend and resolved != ExecutionBackend.LEGACY.value:
        raise PilotAdmissionDeniedError(
            "agent execution backend is disabled in pilot mode",
            code="pilot_agent_backend_disabled",
            tenant_id=normalize_uuid_string(tenant_id),
        )
    return resolved


@dataclass(frozen=True, slots=True)
class PilotAdmissionTransactionContext:
    """Verified, locked admission context bound to an active DB transaction."""

    policy: DiscoveryAdmissionPolicy
    tenant_id: str
    principal: OperatorPrincipalRecord | None
    producer: str
    _connection_id: int
    _transaction: object


def _assert_read_committed_for_pilot_admission(connection: Connection) -> None:
    assert_read_committed_isolation(connection, operation="pilot discovery admission")


def acquire_pilot_admission_context_on_connection(
    connection: Connection,
    *,
    tenant_id: str,
    admission_policy: DiscoveryAdmissionPolicy | None = None,
    admission_actor: DiscoveryAdmissionActor | None = None,
    now: datetime | None = None,
) -> PilotAdmissionTransactionContext:
    """Acquire tenant serialization lock and authenticate operator authority in fixed order.

    Fixed lock hierarchy across all three discovery_jobs insert sites:
      1. ``tenants FOR UPDATE``
      2. ``operator_principals FOR UPDATE`` (live ``clock_timestamp()`` check)
      3. ``crawl_profiles FOR UPDATE`` (inside ``admit_discovery_job_on_connection``)
      4. ``discovery_jobs`` fresh READ COMMITTED cap check & insert
    """

    policy = (
        admission_policy
        if admission_policy is not None
        else resolve_discovery_admission_policy_from_env()
    )
    producer = (
        admission_actor.producer if admission_actor is not None else "direct_repo"
    )

    try:
        normalized_tenant_id = normalize_uuid_string(tenant_id)
    except (TypeError, ValueError) as exc:
        if policy.is_pilot_mode:
            raise PilotAdmissionDeniedError(
                "tenant is not allowlisted for pilot admission",
                code="pilot_tenant_not_allowlisted",
            ) from exc
        raise

    if policy.is_pilot_mode:
        if connection.in_nested_transaction():
            raise RuntimeError(
                "pilot admission context must be acquired at root transaction scope, "
                "not inside a savepoint"
            )
        _assert_read_committed_for_pilot_admission(connection)
        if normalized_tenant_id != policy.sole_allowed_tenant_id:
            raise PilotAdmissionDeniedError(
                "tenant is not allowlisted for pilot admission",
                code="pilot_tenant_not_allowlisted",
                tenant_id=normalized_tenant_id,
            )
        if admission_actor is None or producer not in PILOT_ALLOWED_ADMISSION_PRODUCERS:
            raise PilotAdmissionDeniedError(
                f"producer '{producer}' is disabled in pilot mode",
                code="pilot_producer_disabled",
                tenant_id=normalized_tenant_id,
            )
        if not admission_actor.operator_token:
            raise PilotAdmissionDeniedError(
                "distinct operator authority is required for pilot admission",
                code="pilot_operator_authority_required",
                tenant_id=normalized_tenant_id,
            )

    if connection.dialect.name != "sqlite":
        tenants_table = METADATA.tables["tenants"]
        tenant_row = connection.execute(
            select(tenants_table.c.id)
            .where(tenants_table.c.id == normalized_tenant_id)
            .with_for_update()
        ).scalar_one_or_none()
        if tenant_row is None:
            raise KeyError(tenant_id)

    principal: OperatorPrincipalRecord | None = None
    if policy.is_pilot_mode:
        assert admission_actor is not None
        try:
            principal = authenticate_operator_token_on_connection(
                connection,
                raw_token=admission_actor.operator_token,
                required_scope="pilot_admission",
                tenant_id=normalized_tenant_id,
                now=None,
                lock_for_update=True,
                touch_last_used=True,
            )
        except OperatorAuthorityError as exc:
            raise PilotAdmissionDeniedError(
                exc.detail,
                code=exc.code,
                principal_id=exc.principal_id,
                actor_label=exc.actor_label,
                tenant_id=exc.tenant_id or normalized_tenant_id,
            ) from exc

    return PilotAdmissionTransactionContext(
        policy=policy,
        tenant_id=normalized_tenant_id,
        principal=principal,
        producer=producer,
        _connection_id=id(connection),
        _transaction=connection.get_transaction(),
    )


def admit_discovery_job_on_connection(
    connection: Connection,
    *,
    tenant_id: str,
    profile_id: str,
    profile_type: str,
    keyword: str,
    trigger_type: str = "profile_created",
    live: bool = True,
    recrawl_request_id: str | None = None,
    admission_policy: DiscoveryAdmissionPolicy | None = None,
    admission_actor: DiscoveryAdmissionActor | None = None,
    admission_context: PilotAdmissionTransactionContext | None = None,
    allow_existing_key_dedupe: bool = False,
    now: datetime | None = None,
) -> tuple[RowMapping, bool]:
    """Single connection-bound tenant-serialized admission primitive for all insert sites."""

    from egp_db.repositories.profile_repo import (
        CRAWL_PROFILE_KEYWORDS_TABLE,
        CRAWL_PROFILES_TABLE,
    )

    if admission_context is not None:
        if (
            not connection.in_transaction()
            or admission_context._connection_id != id(connection)
            or admission_context._transaction is None
            or not admission_context._transaction.is_active
            or admission_context._transaction is not connection.get_transaction()
        ):
            raise RuntimeError(
                "admission context cannot be reused outside its originating transaction"
            )
        ctx = admission_context
    else:
        ctx = acquire_pilot_admission_context_on_connection(
            connection,
            tenant_id=tenant_id,
            admission_policy=admission_policy,
            admission_actor=admission_actor,
            now=now,
        )
    normalized_tenant_id = ctx.tenant_id
    normalized_profile_id = normalize_uuid_string(profile_id)
    normalized_keyword = str(keyword).strip()
    if not normalized_keyword:
        raise ValueError("keyword is required")

    profile_stmt = select(
        CRAWL_PROFILES_TABLE.c.id,
        CRAWL_PROFILES_TABLE.c.profile_type,
        CRAWL_PROFILES_TABLE.c.enabled_by_user,
        CRAWL_PROFILES_TABLE.c.is_active,
        CRAWL_PROFILES_TABLE.c.execution_backend,
    ).where(
        and_(
            CRAWL_PROFILES_TABLE.c.tenant_id == normalized_tenant_id,
            CRAWL_PROFILES_TABLE.c.id == normalized_profile_id,
        )
    )
    if ctx.policy.is_pilot_mode and connection.dialect.name != "sqlite":
        profile_stmt = profile_stmt.with_for_update()
    profile_row = connection.execute(profile_stmt).mappings().first()
    if profile_row is None:
        raise ProfileNotFoundForTenantError(
            f"profile {profile_id} does not exist for tenant {tenant_id}; "
            "refusing to create a discovery job"
        )
    execution_backend = str(profile_row["execution_backend"])
    if (
        ctx.policy.forbid_agent_backend
        and execution_backend != ExecutionBackend.LEGACY.value
    ):
        raise PilotAdmissionDeniedError(
            "agent execution backend is disabled in pilot mode",
            code="pilot_agent_backend_disabled",
            principal_id=ctx.principal.id if ctx.principal else None,
            actor_label=ctx.principal.operator_name if ctx.principal else None,
            tenant_id=normalized_tenant_id,
        )

    effective_profile_type = str(profile_type).strip() or "custom"
    if ctx.policy.is_pilot_mode:
        if not bool(profile_row["enabled_by_user"]) or not bool(
            profile_row["is_active"]
        ):
            raise PilotAdmissionDeniedError(
                "profile is not active for pilot admission",
                code="pilot_profile_inactive",
                principal_id=ctx.principal.id if ctx.principal else None,
                actor_label=ctx.principal.operator_name if ctx.principal else None,
                tenant_id=normalized_tenant_id,
            )
        effective_profile_type = str(profile_row["profile_type"]).strip() or "custom"
        configured_keywords = (
            connection.execute(
                select(CRAWL_PROFILE_KEYWORDS_TABLE.c.keyword).where(
                    CRAWL_PROFILE_KEYWORDS_TABLE.c.profile_id == normalized_profile_id
                )
            )
            .scalars()
            .all()
        )
        matched_keyword = next(
            (
                str(candidate).strip()
                for candidate in configured_keywords
                if str(candidate).strip().casefold() == normalized_keyword.casefold()
            ),
            None,
        )
        if matched_keyword is None:
            raise PilotAdmissionDeniedError(
                "keyword is not configured on the target profile",
                code="pilot_keyword_not_configured",
                principal_id=ctx.principal.id if ctx.principal else None,
                actor_label=ctx.principal.operator_name if ctx.principal else None,
                tenant_id=normalized_tenant_id,
            )
        normalized_keyword = matched_keyword

        # Re-check principal status & expiry after profile lock wait using fresh DB clock.
        if ctx.principal is not None:
            from egp_db.repositories.operator_authority_repo import (
                OPERATOR_PRINCIPALS_TABLE,
            )

            fresh_principal = (
                connection.execute(
                    select(
                        OPERATOR_PRINCIPALS_TABLE.c.status,
                        OPERATOR_PRINCIPALS_TABLE.c.expires_at,
                    )
                    .where(
                        and_(
                            OPERATOR_PRINCIPALS_TABLE.c.tenant_id
                            == normalized_tenant_id,
                            OPERATOR_PRINCIPALS_TABLE.c.id == ctx.principal.id,
                        )
                    )
                    .limit(1)
                )
                .mappings()
                .first()
            )
            post_profile_clock = _repo_clock_now(connection)
            if fresh_principal is None or str(fresh_principal["status"]) != "active":
                raise PilotAdmissionDeniedError(
                    "operator token has been revoked",
                    code="operator_token_revoked",
                    principal_id=ctx.principal.id,
                    actor_label=ctx.principal.operator_name,
                    tenant_id=normalized_tenant_id,
                )
            fresh_exp = fresh_principal["expires_at"]
            if (
                not isinstance(fresh_exp, datetime)
                or _as_utc(fresh_exp) <= post_profile_clock
            ):
                raise PilotAdmissionDeniedError(
                    "operator token has expired",
                    code="operator_token_expired",
                    principal_id=ctx.principal.id,
                    actor_label=ctx.principal.operator_name,
                    tenant_id=normalized_tenant_id,
                )

        # Separate READ COMMITTED statement after acquiring tenant/principal/profile locks.
        inflight_row = (
            connection.execute(
                select(DISCOVERY_JOBS_TABLE.c.id, DISCOVERY_JOBS_TABLE.c.job_status)
                .where(
                    and_(
                        DISCOVERY_JOBS_TABLE.c.tenant_id == normalized_tenant_id,
                        DISCOVERY_JOBS_TABLE.c.job_status.in_(
                            IN_FLIGHT_DISCOVERY_JOB_STATUS_VALUES
                        ),
                    )
                )
                .limit(1)
            )
            .mappings()
            .first()
        )
        if inflight_row is not None:
            raise PilotAdmissionDeniedError(
                "pilot admission cap reached: an in-flight discovery job already exists",
                code="pilot_inflight_cap_reached",
                principal_id=ctx.principal.id if ctx.principal else None,
                actor_label=ctx.principal.operator_name if ctx.principal else None,
                tenant_id=normalized_tenant_id,
            )

    admit_time = _repo_clock_now(connection, explicit_now=now)
    values = build_discovery_job_values(
        tenant_id=normalized_tenant_id,
        profile_id=normalized_profile_id,
        profile_type=effective_profile_type,
        keyword=normalized_keyword,
        trigger_type=trigger_type,
        live=live,
        recrawl_request_id=recrawl_request_id,
        execution_backend=execution_backend,
        admitted_by_operator_id=(
            ctx.principal.id if ctx.principal is not None else None
        ),
        now=admit_time,
    )

    if allow_existing_key_dedupe and not ctx.policy.is_pilot_mode:
        existing = (
            connection.execute(
                select(DISCOVERY_JOBS_TABLE)
                .where(
                    and_(
                        DISCOVERY_JOBS_TABLE.c.tenant_id == values["tenant_id"],
                        DISCOVERY_JOBS_TABLE.c.profile_id == values["profile_id"],
                        DISCOVERY_JOBS_TABLE.c.keyword == values["keyword"],
                        DISCOVERY_JOBS_TABLE.c.trigger_type == values["trigger_type"],
                        DISCOVERY_JOBS_TABLE.c.live == values["live"],
                        DISCOVERY_JOBS_TABLE.c.job_status.in_(
                            IN_FLIGHT_DISCOVERY_JOB_STATUS_VALUES
                        ),
                    )
                )
                .order_by(
                    DISCOVERY_JOBS_TABLE.c.created_at.desc(),
                    DISCOVERY_JOBS_TABLE.c.id.desc(),
                )
                .limit(1)
            )
            .mappings()
            .first()
        )
        if existing is not None:
            return existing, False

    connection.execute(insert(DISCOVERY_JOBS_TABLE).values(**values))
    if ctx.principal is not None:
        record_operator_audit_event_on_connection(
            connection,
            tenant_id=normalized_tenant_id,
            operator_principal_id=ctx.principal.id,
            action="admission_allowed",
            outcome="allowed",
            actor_label=ctx.principal.operator_name,
            discovery_job_id=str(values["id"]),
            metadata_json={
                "producer": ctx.producer,
                "profile_id": normalized_profile_id,
                "keyword": normalized_keyword,
                "trigger_type": str(values["trigger_type"]),
            },
            now=admit_time,
        )
    inserted_row = (
        connection.execute(
            select(DISCOVERY_JOBS_TABLE).where(
                and_(
                    DISCOVERY_JOBS_TABLE.c.tenant_id == normalized_tenant_id,
                    DISCOVERY_JOBS_TABLE.c.id == str(values["id"]),
                )
            )
        )
        .mappings()
        .one()
    )
    return inserted_row, True


def build_discovery_job_values(
    *,
    tenant_id: str,
    profile_id: str,
    profile_type: str,
    keyword: str,
    trigger_type: str = "profile_created",
    live: bool = True,
    recrawl_request_id: str | None = None,
    execution_backend: str = ExecutionBackend.LEGACY.value,
    admitted_by_operator_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, object]:
    created_at = now or _now()
    return {
        "id": str(uuid4()),
        "tenant_id": normalize_uuid_string(tenant_id),
        "profile_id": normalize_uuid_string(profile_id),
        "profile_type": str(profile_type).strip() or "custom",
        "keyword": str(keyword).strip(),
        "trigger_type": str(trigger_type).strip() or "profile_created",
        "live": bool(live),
        "recrawl_request_id": (
            normalize_uuid_string(recrawl_request_id) if recrawl_request_id else None
        ),
        "admitted_by_operator_id": (
            normalize_uuid_string(admitted_by_operator_id)
            if admitted_by_operator_id
            else None
        ),
        "job_status": "pending",
        "execution_backend": str(execution_backend),
        "attempt_count": 0,
        "last_error": None,
        "last_error_code": None,
        "next_attempt_at": created_at,
        "processing_started_at": None,
        "claim_token": None,
        "lease_expires_at": None,
        "lease_heartbeat_at": None,
        "dispatched_at": None,
        "created_at": created_at,
        "updated_at": created_at,
    }


class SqlDiscoveryJobRepository:
    def __init__(
        self,
        *,
        database_url: str | None = None,
        engine: Engine | None = None,
        bootstrap_schema: bool = False,
        admission_policy: DiscoveryAdmissionPolicy | None = None,
    ) -> None:
        if engine is None and database_url is None:
            raise ValueError("database_url or engine is required")
        self._database_url = (
            normalize_database_url(database_url) if database_url is not None else None
        )
        self._engine = engine or create_shared_engine(self._database_url or "")
        self._admission_policy = admission_policy
        if bootstrap_schema:
            self._ensure_schema()

    def set_admission_policy(self, policy: DiscoveryAdmissionPolicy | None) -> None:
        assert_policy_not_weakened(self._effective_admission_policy(), policy)
        self._admission_policy = policy

    def _effective_admission_policy(
        self, override: DiscoveryAdmissionPolicy | None = None
    ) -> DiscoveryAdmissionPolicy:
        base_policy = (
            self._admission_policy
            if self._admission_policy is not None
            else resolve_discovery_admission_policy_from_env()
        )
        if override is None:
            return base_policy
        assert_policy_not_weakened(base_policy, override)
        return override

    def _ensure_schema(self) -> None:
        METADATA.create_all(self._engine)

    def create_discovery_job(
        self,
        *,
        tenant_id: str,
        profile_id: str,
        profile_type: str,
        keyword: str,
        trigger_type: str = "profile_created",
        live: bool = True,
        recrawl_request_id: str | None = None,
        admission_policy: DiscoveryAdmissionPolicy | None = None,
        admission_actor: DiscoveryAdmissionActor | None = None,
    ) -> DiscoveryJobRecord:
        effective_policy = self._effective_admission_policy(admission_policy)
        with self._engine.begin() as connection:
            row, _created = admit_discovery_job_on_connection(
                connection,
                tenant_id=tenant_id,
                profile_id=profile_id,
                profile_type=profile_type,
                keyword=keyword,
                trigger_type=trigger_type,
                live=live,
                recrawl_request_id=recrawl_request_id,
                admission_policy=effective_policy,
                admission_actor=admission_actor,
                allow_existing_key_dedupe=False,
            )
        return _job_from_mapping(row)

    def create_pending_discovery_job_if_absent(
        self,
        *,
        tenant_id: str,
        profile_id: str,
        profile_type: str,
        keyword: str,
        trigger_type: str = "profile_created",
        live: bool = True,
        recrawl_request_id: str | None = None,
        admission_policy: DiscoveryAdmissionPolicy | None = None,
        admission_actor: DiscoveryAdmissionActor | None = None,
    ) -> DiscoveryJobEnqueueResult:
        effective_policy = self._effective_admission_policy(admission_policy)
        with self._engine.begin() as connection:
            row, created = admit_discovery_job_on_connection(
                connection,
                tenant_id=tenant_id,
                profile_id=profile_id,
                profile_type=profile_type,
                keyword=keyword,
                trigger_type=trigger_type,
                live=live,
                recrawl_request_id=recrawl_request_id,
                admission_policy=effective_policy,
                admission_actor=admission_actor,
                allow_existing_key_dedupe=True,
            )
        return DiscoveryJobEnqueueResult(job=_job_from_mapping(row), created=created)

    def get_discovery_job(self, *, tenant_id: str, job_id: str) -> DiscoveryJobRecord:
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        with self._engine.connect() as connection:
            row = (
                connection.execute(
                    select(DISCOVERY_JOBS_TABLE).where(
                        and_(
                            DISCOVERY_JOBS_TABLE.c.tenant_id == normalized_tenant_id,
                            DISCOVERY_JOBS_TABLE.c.id == normalize_uuid_string(job_id),
                        )
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            raise KeyError(job_id)
        return _job_from_mapping(row)

    def list_discovery_jobs(self, *, tenant_id: str) -> list[DiscoveryJobRecord]:
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        with self._engine.connect() as connection:
            rows = (
                connection.execute(
                    select(DISCOVERY_JOBS_TABLE)
                    .where(DISCOVERY_JOBS_TABLE.c.tenant_id == normalized_tenant_id)
                    .order_by(
                        DISCOVERY_JOBS_TABLE.c.created_at, DISCOVERY_JOBS_TABLE.c.id
                    )
                )
                .mappings()
                .all()
            )
        return [_job_from_mapping(row) for row in rows]

    def list_inflight_discovery_jobs(
        self,
        *,
        tenant_id: str,
        limit: int = 50,
    ) -> list[DiscoveryJobRecord]:
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        bounded_limit = max(1, min(200, int(limit)))
        with self._engine.connect() as connection:
            rows = (
                connection.execute(
                    select(DISCOVERY_JOBS_TABLE)
                    .where(
                        and_(
                            DISCOVERY_JOBS_TABLE.c.tenant_id == normalized_tenant_id,
                            DISCOVERY_JOBS_TABLE.c.job_status.in_(
                                IN_FLIGHT_DISCOVERY_JOB_STATUS_VALUES
                            ),
                        )
                    )
                    .order_by(
                        DISCOVERY_JOBS_TABLE.c.created_at, DISCOVERY_JOBS_TABLE.c.id
                    )
                    .limit(bounded_limit)
                )
                .mappings()
                .all()
            )
        return [_job_from_mapping(row) for row in rows]

    def count_inflight_discovery_jobs(self, *, tenant_id: str) -> int:
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        with self._engine.connect() as connection:
            return int(
                connection.execute(
                    select(func.count())
                    .select_from(DISCOVERY_JOBS_TABLE)
                    .where(
                        and_(
                            DISCOVERY_JOBS_TABLE.c.tenant_id == normalized_tenant_id,
                            DISCOVERY_JOBS_TABLE.c.job_status.in_(
                                IN_FLIGHT_DISCOVERY_JOB_STATUS_VALUES
                            ),
                        )
                    )
                ).scalar_one()
            )

    def count_pending_discovery_jobs(self, *, tenant_id: str) -> int:
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        with self._engine.connect() as connection:
            return int(
                connection.execute(
                    select(func.count())
                    .select_from(DISCOVERY_JOBS_TABLE)
                    .where(
                        and_(
                            DISCOVERY_JOBS_TABLE.c.tenant_id == normalized_tenant_id,
                            # Deliberately PENDING-only, not the in-flight set.
                            # This feeds entitlement_service's `queued_keyword_count`,
                            # which is compared against `max_queued_keywords` — a
                            # QUEUE-DEPTH cap, not a concurrency cap (concurrency is
                            # `inflight_run_count >= max_concurrent_runs`, counted
                            # separately from runs). A `result_received` job has
                            # already executed, so it is no longer queued; counting it
                            # here would silently tighten a customer-facing quota.
                            DISCOVERY_JOBS_TABLE.c.job_status == "pending",
                        )
                    )
                ).scalar_one()
            )

    def get_discovery_queue_snapshot(
        self,
        *,
        now: datetime | None = None,
        exclude_trigger_types: Collection[str] | None = None,
    ) -> DiscoveryQueueSnapshot:
        """Return legacy-queue operational counts without tenant or keyword payloads.

        Scoped to ``execution_backend='legacy'`` because every consumer of this
        snapshot is the legacy dispatcher: ``build_discovery_one_shot_summary``
        derives ``exit_reason`` from these counts (``pending_count == 0`` means
        ``queue_drained``), and ``discovery_doctor`` reports them as operator
        diagnostics. Counting agent-owned rows here would make a bounded one-shot
        crawl report ``work_remains`` forever, and a caller looping until
        ``queue_drained`` would never terminate, because the legacy consumer
        correctly refuses to claim those rows. An agent-queue snapshot is separate
        work (U7b+).
        """

        resolved_now = _as_utc(now or _now())
        policy = self._effective_admission_policy()
        pending_conditions = [
            DISCOVERY_JOBS_TABLE.c.job_status == "pending",
            DISCOVERY_JOBS_TABLE.c.execution_backend == ExecutionBackend.LEGACY.value,
        ]
        if policy.is_pilot_mode:
            pending_conditions.extend(
                [
                    DISCOVERY_JOBS_TABLE.c.tenant_id == policy.sole_allowed_tenant_id,
                    DISCOVERY_JOBS_TABLE.c.admitted_by_operator_id.is_not(None),
                ]
            )
        if exclude_trigger_types:
            pending_conditions.append(
                DISCOVERY_JOBS_TABLE.c.trigger_type.not_in(tuple(exclude_trigger_types))
            )
        pending = and_(*pending_conditions)
        claimable = and_(
            pending,
            DISCOVERY_JOBS_TABLE.c.next_attempt_at <= resolved_now,
            _no_active_correlated_run_predicate(),
            or_(
                DISCOVERY_JOBS_TABLE.c.claim_token.is_(None),
                DISCOVERY_JOBS_TABLE.c.lease_expires_at.is_(None),
                DISCOVERY_JOBS_TABLE.c.lease_expires_at <= resolved_now,
            ),
        )
        leased = and_(
            pending,
            DISCOVERY_JOBS_TABLE.c.claim_token.is_not(None),
            DISCOVERY_JOBS_TABLE.c.lease_expires_at > resolved_now,
        )
        retry_scheduled = and_(
            pending,
            DISCOVERY_JOBS_TABLE.c.next_attempt_at > resolved_now,
        )
        with self._engine.connect() as connection:
            row = (
                connection.execute(
                    select(
                        func.sum(case((pending, 1), else_=0)).label("pending_count"),
                        func.sum(case((claimable, 1), else_=0)).label(
                            "claimable_count"
                        ),
                        func.sum(case((leased, 1), else_=0)).label("leased_count"),
                        func.sum(case((retry_scheduled, 1), else_=0)).label(
                            "retry_scheduled_count"
                        ),
                        func.current_timestamp().label("database_now"),
                        func.min(
                            case(
                                (claimable, DISCOVERY_JOBS_TABLE.c.created_at),
                                else_=None,
                            )
                        ).label("oldest_claimable_created_at"),
                    ).select_from(DISCOVERY_JOBS_TABLE)
                )
                .mappings()
                .one()
            )
        database_now = _as_utc(row["database_now"])
        oldest_claimable_created_at = row["oldest_claimable_created_at"]
        oldest_claimable_age_seconds = None
        if oldest_claimable_created_at is not None:
            oldest_claimable_age_seconds = max(
                0,
                int(
                    (
                        database_now - _as_utc(oldest_claimable_created_at)
                    ).total_seconds()
                ),
            )
        return DiscoveryQueueSnapshot(
            pending_count=int(row["pending_count"] or 0),
            claimable_count=int(row["claimable_count"] or 0),
            leased_count=int(row["leased_count"] or 0),
            retry_scheduled_count=int(row["retry_scheduled_count"] or 0),
            oldest_claimable_age_seconds=oldest_claimable_age_seconds,
        )

    def has_claimable_discovery_jobs(
        self,
        *,
        exclude_job_ids: Collection[str] | None = None,
        only_job_id: str | None = None,
        only_tenant_id: str | None = None,
        only_live: bool | None = None,
        only_trigger_type: str | None = None,
        exclude_trigger_types: Collection[str] | None = None,
        exact_canary_target: ExactIngestionCanaryTarget | None = None,
    ) -> bool:
        now = _now()
        policy = self._effective_admission_policy()
        excluded_job_ids = {
            normalize_uuid_string(job_id) for job_id in (exclude_job_ids or ())
        }
        claimable_conditions = [
            DISCOVERY_JOBS_TABLE.c.job_status == "pending",
            # U7: the legacy consumer owns only legacy-backed rows. Without this
            # predicate the legacy executor and a crawler agent race for the
            # same jobs.
            DISCOVERY_JOBS_TABLE.c.execution_backend == ExecutionBackend.LEGACY.value,
            DISCOVERY_JOBS_TABLE.c.next_attempt_at <= now,
            _no_active_correlated_run_predicate(),
            or_(
                DISCOVERY_JOBS_TABLE.c.claim_token.is_(None),
                DISCOVERY_JOBS_TABLE.c.lease_expires_at.is_(None),
                DISCOVERY_JOBS_TABLE.c.lease_expires_at <= now,
            ),
        ]
        if policy.is_pilot_mode:
            claimable_conditions.extend(
                [
                    DISCOVERY_JOBS_TABLE.c.tenant_id == policy.sole_allowed_tenant_id,
                    DISCOVERY_JOBS_TABLE.c.admitted_by_operator_id.is_not(None),
                ]
            )
        if exact_canary_target is not None:
            exact_conditions, _profile_table = _exact_canary_claim_conditions(
                exact_canary_target
            )
            claimable_conditions.extend(exact_conditions)
        if excluded_job_ids:
            claimable_conditions.append(
                DISCOVERY_JOBS_TABLE.c.id.not_in(excluded_job_ids)
            )
        if only_job_id is not None:
            claimable_conditions.append(
                DISCOVERY_JOBS_TABLE.c.id == normalize_uuid_string(only_job_id)
            )
        if only_tenant_id is not None:
            claimable_conditions.append(
                DISCOVERY_JOBS_TABLE.c.tenant_id
                == normalize_uuid_string(only_tenant_id)
            )
        if only_live is not None:
            claimable_conditions.append(DISCOVERY_JOBS_TABLE.c.live.is_(only_live))
        if only_trigger_type is not None:
            claimable_conditions.append(
                DISCOVERY_JOBS_TABLE.c.trigger_type == only_trigger_type
            )
        if exclude_trigger_types:
            claimable_conditions.append(
                DISCOVERY_JOBS_TABLE.c.trigger_type.not_in(tuple(exclude_trigger_types))
            )
        with self._engine.connect() as connection:
            row = (
                connection.execute(
                    select(DISCOVERY_JOBS_TABLE.c.id)
                    .where(and_(*claimable_conditions))
                    .limit(1)
                )
                .mappings()
                .first()
            )
        return row is not None

    def claim_pending_discovery_jobs(
        self,
        *,
        limit: int = 10,
        lease_seconds: float = 60.0,
        exclude_job_ids: Collection[str] | None = None,
        only_job_id: str | None = None,
        only_tenant_id: str | None = None,
        only_live: bool | None = None,
        only_trigger_type: str | None = None,
        exclude_trigger_types: Collection[str] | None = None,
        exact_canary_target: ExactIngestionCanaryTarget | None = None,
    ) -> list[DiscoveryJobRecord]:
        now = _now()
        policy = self._effective_admission_policy()
        normalized_lease_seconds = max(0.01, float(lease_seconds))
        normalized_limit = max(1, int(limit))
        excluded_job_ids = {
            normalize_uuid_string(job_id) for job_id in (exclude_job_ids or ())
        }
        pending_conditions = [
            DISCOVERY_JOBS_TABLE.c.job_status == "pending",
            # U7: see has_claimable_discovery_jobs — the legacy consumer must not
            # claim agent-owned rows.
            DISCOVERY_JOBS_TABLE.c.execution_backend == ExecutionBackend.LEGACY.value,
            DISCOVERY_JOBS_TABLE.c.next_attempt_at <= now,
            _no_active_correlated_run_predicate(),
        ]
        if policy.is_pilot_mode:
            pending_conditions.extend(
                [
                    DISCOVERY_JOBS_TABLE.c.tenant_id == policy.sole_allowed_tenant_id,
                    DISCOVERY_JOBS_TABLE.c.admitted_by_operator_id.is_not(None),
                ]
            )
        profile_table = None
        if exact_canary_target is not None:
            exact_conditions, profile_table = _exact_canary_claim_conditions(
                exact_canary_target
            )
            pending_conditions.extend(exact_conditions)
        if excluded_job_ids:
            pending_conditions.append(
                DISCOVERY_JOBS_TABLE.c.id.not_in(excluded_job_ids)
            )
        if only_job_id is not None:
            pending_conditions.append(
                DISCOVERY_JOBS_TABLE.c.id == normalize_uuid_string(only_job_id)
            )
        if only_tenant_id is not None:
            pending_conditions.append(
                DISCOVERY_JOBS_TABLE.c.tenant_id
                == normalize_uuid_string(only_tenant_id)
            )
        if only_live is not None:
            pending_conditions.append(DISCOVERY_JOBS_TABLE.c.live.is_(only_live))
        if only_trigger_type is not None:
            pending_conditions.append(
                DISCOVERY_JOBS_TABLE.c.trigger_type == only_trigger_type
            )
        if exclude_trigger_types:
            pending_conditions.append(
                DISCOVERY_JOBS_TABLE.c.trigger_type.not_in(tuple(exclude_trigger_types))
            )
        claimable_conditions = [
            *pending_conditions,
            or_(
                DISCOVERY_JOBS_TABLE.c.claim_token.is_(None),
                DISCOVERY_JOBS_TABLE.c.lease_expires_at.is_(None),
                DISCOVERY_JOBS_TABLE.c.lease_expires_at <= now,
            ),
        ]
        tenant_rank = (
            func.row_number()
            .over(
                partition_by=DISCOVERY_JOBS_TABLE.c.tenant_id,
                order_by=(
                    DISCOVERY_JOBS_TABLE.c.next_attempt_at,
                    DISCOVERY_JOBS_TABLE.c.created_at,
                    DISCOVERY_JOBS_TABLE.c.id,
                ),
            )
            .label("tenant_claim_rank")
        )
        ranked_jobs = (
            select(DISCOVERY_JOBS_TABLE, tenant_rank)
            .where(and_(*claimable_conditions))
            .subquery()
        )
        claimed_ids: list[str] = []
        with self._engine.begin() as connection:
            rows = (
                connection.execute(
                    select(ranked_jobs)
                    .order_by(
                        ranked_jobs.c.tenant_claim_rank,
                        ranked_jobs.c.next_attempt_at,
                        ranked_jobs.c.created_at,
                        ranked_jobs.c.id,
                    )
                    .limit(normalized_limit)
                )
                .mappings()
                .all()
            )
            for row in rows:
                job_id = str(row["id"])
                if exact_canary_target is not None and profile_table is not None:
                    locked_profile_id = connection.execute(
                        select(profile_table.c.id)
                        .where(
                            and_(
                                profile_table.c.tenant_id
                                == exact_canary_target.tenant_id,
                                profile_table.c.id == exact_canary_target.profile_id,
                                profile_table.c.execution_backend
                                == ExecutionBackend.LEGACY.value,
                                profile_table.c.max_pages_per_keyword
                                == exact_canary_target.max_pages_per_keyword,
                                profile_table.c.profile_type == row["profile_type"],
                            )
                        )
                        .with_for_update()
                    ).scalar_one_or_none()
                    if locked_profile_id is None:
                        continue
                # Serialize with run reservation, which locks this same job
                # row.  The UPDATE below is then a separate statement with a
                # fresh READ COMMITTED snapshot of the active-run barrier.
                job_lock_conditions = [DISCOVERY_JOBS_TABLE.c.id == job_id]
                if exact_canary_target is not None:
                    job_lock_conditions.append(
                        DISCOVERY_JOBS_TABLE.c.tenant_id
                        == exact_canary_target.tenant_id
                    )
                elif policy.is_pilot_mode:
                    job_lock_conditions.append(
                        DISCOVERY_JOBS_TABLE.c.tenant_id
                        == policy.sole_allowed_tenant_id
                    )
                locked_job_id = connection.execute(
                    select(DISCOVERY_JOBS_TABLE.c.id)
                    .where(and_(*job_lock_conditions))
                    .with_for_update()
                ).scalar_one_or_none()
                if locked_job_id is None:
                    continue
                claim_now = _repo_clock_now(connection)
                claim_lease_expires_at = claim_now + timedelta(
                    seconds=normalized_lease_seconds
                )
                claim_token = str(uuid4())
                cas_conditions = [
                    DISCOVERY_JOBS_TABLE.c.id == job_id,
                    DISCOVERY_JOBS_TABLE.c.job_status == "pending",
                    # Repeated from the candidate query on purpose: this is
                    # the compare-and-swap. Without it, a row rerouted to
                    # the agent backend between selection and update would
                    # still be leased by the legacy executor.
                    DISCOVERY_JOBS_TABLE.c.execution_backend
                    == ExecutionBackend.LEGACY.value,
                    DISCOVERY_JOBS_TABLE.c.next_attempt_at <= claim_now,
                    _no_active_correlated_run_predicate(),
                    or_(
                        DISCOVERY_JOBS_TABLE.c.claim_token.is_(None),
                        DISCOVERY_JOBS_TABLE.c.lease_expires_at.is_(None),
                        DISCOVERY_JOBS_TABLE.c.lease_expires_at <= claim_now,
                    ),
                ]
                if policy.is_pilot_mode:
                    cas_conditions.extend(
                        [
                            DISCOVERY_JOBS_TABLE.c.tenant_id
                            == policy.sole_allowed_tenant_id,
                            DISCOVERY_JOBS_TABLE.c.admitted_by_operator_id.is_not(None),
                        ]
                    )
                if exact_canary_target is not None:
                    exact_conditions, _profile_table = _exact_canary_claim_conditions(
                        exact_canary_target
                    )
                    cas_conditions.extend(exact_conditions)
                updated = connection.execute(
                    update(DISCOVERY_JOBS_TABLE)
                    .where(and_(*cas_conditions))
                    .values(
                        processing_started_at=claim_now,
                        claim_token=claim_token,
                        lease_expires_at=claim_lease_expires_at,
                        lease_heartbeat_at=claim_now,
                        updated_at=claim_now,
                    )
                )
                if updated.rowcount:
                    claimed_ids.append(job_id)
            if not claimed_ids:
                return []
            claimed_rows_conditions = [DISCOVERY_JOBS_TABLE.c.id.in_(claimed_ids)]
            if exact_canary_target is not None:
                claimed_rows_conditions.append(
                    DISCOVERY_JOBS_TABLE.c.tenant_id == exact_canary_target.tenant_id
                )
            elif policy.is_pilot_mode:
                claimed_rows_conditions.append(
                    DISCOVERY_JOBS_TABLE.c.tenant_id == policy.sole_allowed_tenant_id
                )
            claimed_rows = (
                connection.execute(
                    select(DISCOVERY_JOBS_TABLE).where(and_(*claimed_rows_conditions))
                )
                .mappings()
                .all()
            )
        claimed_by_id = {str(row["id"]): _job_from_mapping(row) for row in claimed_rows}
        return [
            claimed_by_id[job_id] for job_id in claimed_ids if job_id in claimed_by_id
        ]

    def recover_completed_discovery_job(
        self,
        *,
        tenant_id: str,
        job_id: str,
        claim_token: str | None = None,
    ) -> DiscoveryJobRecord | None:
        """Atomically dispatch a job whose correlated run already completed."""

        from egp_db.repositories.run_repo import CRAWL_RUNS_TABLE

        normalized_tenant_id = normalize_uuid_string(tenant_id)
        normalized_job_id = normalize_uuid_string(job_id)
        normalized_claim_token = (
            normalize_uuid_string(claim_token) if claim_token else None
        )
        policy = self._effective_admission_policy()
        with self._engine.begin() as connection:
            stmt = select(DISCOVERY_JOBS_TABLE).where(
                and_(
                    DISCOVERY_JOBS_TABLE.c.tenant_id == normalized_tenant_id,
                    DISCOVERY_JOBS_TABLE.c.id == normalized_job_id,
                )
            )
            if connection.dialect.name != "sqlite":
                stmt = stmt.with_for_update()
            locked = connection.execute(stmt).mappings().first()
            if locked is None:
                return None
            if str(locked["job_status"]) != "pending":
                return None
            now = _repo_clock_now(connection)
            if policy.is_pilot_mode:
                if not _is_pilot_eligible_pending_job(
                    locked, policy=policy, tenant_id=normalized_tenant_id
                ):
                    return None
                current_token = (
                    str(locked["claim_token"])
                    if locked["claim_token"] is not None
                    else None
                )
                lease_exp = locked["lease_expires_at"]
                if (
                    current_token is None
                    or normalized_claim_token is None
                    or normalized_claim_token != current_token
                    or lease_exp is None
                    or _as_utc(lease_exp) <= _as_utc(now)
                ):
                    raise StaleDiscoveryJobClaimError(
                        f"discovery job lease is stale for completed-run recovery on job {job_id}"
                    )
            elif normalized_claim_token is not None:
                current_token = (
                    str(locked["claim_token"])
                    if locked["claim_token"] is not None
                    else None
                )
                if (
                    current_token is not None
                    and normalized_claim_token != current_token
                ):
                    raise StaleDiscoveryJobClaimError(
                        f"discovery job claim token was superseded for job {job_id}"
                    )
            completed_run = connection.execute(
                select(CRAWL_RUNS_TABLE.c.id)
                .where(
                    and_(
                        CRAWL_RUNS_TABLE.c.tenant_id == normalized_tenant_id,
                        CRAWL_RUNS_TABLE.c.discovery_job_id == normalized_job_id,
                        CRAWL_RUNS_TABLE.c.status.in_(("succeeded", "partial")),
                    )
                )
                .limit(1)
            ).scalar_one_or_none()
            if completed_run is None:
                return None
            update_conditions = [
                DISCOVERY_JOBS_TABLE.c.tenant_id == normalized_tenant_id,
                DISCOVERY_JOBS_TABLE.c.id == normalized_job_id,
                DISCOVERY_JOBS_TABLE.c.job_status == "pending",
            ]
            if policy.is_pilot_mode:
                update_conditions.extend(
                    [
                        DISCOVERY_JOBS_TABLE.c.claim_token == normalized_claim_token,
                        DISCOVERY_JOBS_TABLE.c.lease_expires_at > now,
                    ]
                )
            updated = connection.execute(
                update(DISCOVERY_JOBS_TABLE)
                .where(and_(*update_conditions))
                .values(
                    job_status="dispatched",
                    attempt_count=DISCOVERY_JOBS_TABLE.c.attempt_count + 1,
                    last_error=None,
                    last_error_code=None,
                    next_attempt_at=now,
                    processing_started_at=None,
                    claim_token=None,
                    lease_expires_at=None,
                    lease_heartbeat_at=None,
                    dispatched_at=now,
                    updated_at=now,
                )
            )
            if not updated.rowcount:
                raise StaleDiscoveryJobClaimError(
                    f"discovery job changed during completed-run recovery on job {job_id}"
                )
            row = (
                connection.execute(
                    select(DISCOVERY_JOBS_TABLE).where(
                        and_(
                            DISCOVERY_JOBS_TABLE.c.tenant_id == normalized_tenant_id,
                            DISCOVERY_JOBS_TABLE.c.id == normalized_job_id,
                        )
                    )
                )
                .mappings()
                .one()
            )
        return _job_from_mapping(row)

    def renew_discovery_job_lease(
        self,
        *,
        tenant_id: str,
        job_id: str,
        claim_token: str,
        lease_seconds: float = 60.0,
    ) -> DiscoveryJobRecord:
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        normalized_job_id = normalize_uuid_string(job_id)
        normalized_claim_token = normalize_uuid_string(claim_token)
        normalized_lease_seconds = max(0.01, float(lease_seconds))
        policy = self._effective_admission_policy()
        with self._engine.begin() as connection:
            stmt = select(DISCOVERY_JOBS_TABLE).where(
                and_(
                    DISCOVERY_JOBS_TABLE.c.tenant_id == normalized_tenant_id,
                    DISCOVERY_JOBS_TABLE.c.id == normalized_job_id,
                )
            )
            if connection.dialect.name != "sqlite":
                stmt = stmt.with_for_update()
            locked = connection.execute(stmt).mappings().first()
            now = _repo_clock_now(connection)
            lease_expires_at = now + timedelta(seconds=normalized_lease_seconds)
            if locked is None:
                raise StaleDiscoveryJobClaimError(
                    f"discovery job lease is stale for job {job_id}"
                )
            if policy.is_pilot_mode and not _is_pilot_eligible_pending_job(
                locked, policy=policy, tenant_id=normalized_tenant_id
            ):
                raise StaleDiscoveryJobClaimError(
                    f"discovery job {job_id} is not eligible for pilot lease renewal"
                )
            renew_conditions = [
                DISCOVERY_JOBS_TABLE.c.tenant_id == normalized_tenant_id,
                DISCOVERY_JOBS_TABLE.c.id == normalized_job_id,
                DISCOVERY_JOBS_TABLE.c.job_status == "pending",
                DISCOVERY_JOBS_TABLE.c.claim_token == normalized_claim_token,
                DISCOVERY_JOBS_TABLE.c.lease_expires_at.is_not(None),
                DISCOVERY_JOBS_TABLE.c.lease_expires_at > now,
            ]
            if policy.is_pilot_mode:
                renew_conditions.extend(
                    [
                        DISCOVERY_JOBS_TABLE.c.admitted_by_operator_id.is_not(None),
                        DISCOVERY_JOBS_TABLE.c.execution_backend
                        == ExecutionBackend.LEGACY.value,
                    ]
                )
            renewed = connection.execute(
                update(DISCOVERY_JOBS_TABLE)
                .where(and_(*renew_conditions))
                .values(
                    lease_expires_at=lease_expires_at,
                    lease_heartbeat_at=now,
                    updated_at=now,
                )
            )
            if not renewed.rowcount:
                raise StaleDiscoveryJobClaimError(
                    f"discovery job lease is stale for job {job_id}"
                )
            row = (
                connection.execute(
                    select(DISCOVERY_JOBS_TABLE).where(
                        and_(
                            DISCOVERY_JOBS_TABLE.c.tenant_id == normalized_tenant_id,
                            DISCOVERY_JOBS_TABLE.c.id == normalized_job_id,
                        )
                    )
                )
                .mappings()
                .one()
            )
        return _job_from_mapping(row)

    def record_discovery_job_attempt(
        self,
        *,
        tenant_id: str,
        job_id: str,
        claim_token: str | None = None,
        job_status: str,
        last_error: str | None = None,
        last_error_code: DiscoveryFailureCode | str | None = None,
        next_attempt_at: datetime | None = None,
        processing_started_at: datetime | None = None,
        dispatched: bool = False,
    ) -> DiscoveryJobRecord:
        normalized_tenant_id = normalize_uuid_string(tenant_id)
        normalized_job_id = normalize_uuid_string(job_id)
        policy = self._effective_admission_policy()
        with self._engine.begin() as connection:
            stmt = select(DISCOVERY_JOBS_TABLE).where(
                and_(
                    DISCOVERY_JOBS_TABLE.c.tenant_id == normalized_tenant_id,
                    DISCOVERY_JOBS_TABLE.c.id == normalized_job_id,
                )
            )
            if connection.dialect.name != "sqlite":
                stmt = stmt.with_for_update()
            row = connection.execute(stmt).mappings().first()
            if row is None:
                raise KeyError(job_id)
            if str(row["job_status"]) not in IN_FLIGHT_DISCOVERY_JOB_STATUS_VALUES:
                raise StaleDiscoveryJobClaimError(
                    f"discovery job {job_id} is already terminal ({row['job_status']})"
                )
            now = _repo_clock_now(connection)
            current_claim_token = (
                str(row["claim_token"]) if row["claim_token"] is not None else None
            )
            normalized_claim_token = (
                normalize_uuid_string(claim_token) if claim_token else None
            )
            lease_expires_at = row["lease_expires_at"]
            if policy.is_pilot_mode and not _is_pilot_eligible_pending_job(
                row, policy=policy, tenant_id=normalized_tenant_id
            ):
                raise StaleDiscoveryJobClaimError(
                    f"discovery job {job_id} is not eligible for pilot attempt completion"
                )
            if policy.is_pilot_mode and (
                current_claim_token is None or normalized_claim_token is None
            ):
                raise StaleDiscoveryJobClaimError(
                    f"pilot discovery job attempt requires an active claim for job {job_id}"
                )
            if current_claim_token is not None and (
                normalized_claim_token != current_claim_token
                or lease_expires_at is None
                or _as_utc(lease_expires_at) <= _as_utc(now)
            ):
                raise StaleDiscoveryJobClaimError(
                    f"discovery job lease is stale for job {job_id}"
                )
            if current_claim_token is None and normalized_claim_token is not None:
                raise StaleDiscoveryJobClaimError(
                    f"discovery job claim token was superseded for job {job_id}"
                )
            normalized_error_code: str | None = None
            if last_error_code:
                try:
                    normalized_error_code = DiscoveryFailureCode(
                        str(last_error_code).strip()
                    ).value
                except ValueError as exc:
                    raise ValueError(
                        f"unknown discovery failure code: {last_error_code!r}"
                    ) from exc
            attempt_filters = [
                DISCOVERY_JOBS_TABLE.c.tenant_id == normalized_tenant_id,
                DISCOVERY_JOBS_TABLE.c.id == normalized_job_id,
            ]
            if current_claim_token is not None:
                attempt_filters.extend(
                    [
                        DISCOVERY_JOBS_TABLE.c.claim_token == normalized_claim_token,
                        DISCOVERY_JOBS_TABLE.c.lease_expires_at > now,
                    ]
                )
            updated = connection.execute(
                update(DISCOVERY_JOBS_TABLE)
                .where(and_(*attempt_filters))
                .values(
                    job_status=str(job_status).strip(),
                    attempt_count=int(row["attempt_count"]) + 1,
                    last_error=(str(last_error).strip()[:1000] if last_error else None),
                    last_error_code=normalized_error_code,
                    next_attempt_at=next_attempt_at or now,
                    processing_started_at=processing_started_at,
                    claim_token=None,
                    lease_expires_at=None,
                    lease_heartbeat_at=None,
                    dispatched_at=now if dispatched else row["dispatched_at"],
                    updated_at=now,
                )
            )
            if not updated.rowcount:
                raise StaleDiscoveryJobClaimError(
                    f"discovery job lease changed while finishing job {job_id}"
                )
            updated_row = (
                connection.execute(
                    select(DISCOVERY_JOBS_TABLE).where(
                        DISCOVERY_JOBS_TABLE.c.id == normalized_job_id
                    )
                )
                .mappings()
                .first()
            )
        if updated_row is None:
            raise KeyError(job_id)
        return _job_from_mapping(updated_row)


def create_discovery_job_repository(
    *,
    database_url: str | None = None,
    engine: Engine | None = None,
    bootstrap_schema: bool = False,
    admission_policy: DiscoveryAdmissionPolicy | None = None,
) -> SqlDiscoveryJobRepository:
    return SqlDiscoveryJobRepository(
        database_url=database_url,
        engine=engine,
        bootstrap_schema=bootstrap_schema,
        admission_policy=admission_policy,
    )
