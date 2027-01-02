"""Sanitized global heartbeat persistence for the standalone webhook executor."""

from __future__ import annotations

from datetime import UTC, datetime
import re

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    Index,
    Integer,
    String,
    Table,
    case,
    func,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine

from egp_db.connection import DB_METADATA, create_shared_engine
from egp_db.db_utils import normalize_database_url
from egp_db.repositories.notification_repo import WEBHOOK_DELIVERIES_TABLE
from egp_shared_types.enums import WebhookExecutorDrainOutcome, WebhookExecutorStatus


METADATA = DB_METADATA

SAFE_WEBHOOK_PROCESSOR_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

_STATUS_SQL = ", ".join(f"'{status.value}'" for status in WebhookExecutorStatus)
_OUTCOME_SQL = ", ".join(
    f"'{outcome.value}'" for outcome in WebhookExecutorDrainOutcome
)

WEBHOOK_EXECUTOR_HEARTBEATS_TABLE = Table(
    "webhook_executor_heartbeats",
    METADATA,
    Column("processor_id", String, primary_key=True),
    Column("status", String, nullable=False),
    Column("backlog_depth", Integer, nullable=True),
    Column("last_outcome", String, nullable=False),
    Column("last_success_at", DateTime(timezone=True), nullable=True),
    Column("last_error_at", DateTime(timezone=True), nullable=True),
    Column("reported_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint(
        "length(trim(processor_id)) > 0",
        name="webhook_executor_heartbeats_processor_id_check",
    ),
    CheckConstraint(
        f"status IN ({_STATUS_SQL})",
        name="webhook_executor_heartbeats_status_check",
    ),
    CheckConstraint(
        "backlog_depth IS NULL OR backlog_depth >= 0",
        name="webhook_executor_heartbeats_backlog_check",
    ),
    CheckConstraint(
        f"last_outcome IN ({_OUTCOME_SQL})",
        name="webhook_executor_heartbeats_last_outcome_check",
    ),
)

Index(
    "idx_webhook_executor_heartbeats_reported_at",
    WEBHOOK_EXECUTOR_HEARTBEATS_TABLE.c.reported_at,
)


def _now() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class SqlWebhookHeartbeatRepository:
    """Persist sanitized, monotonic liveness heartbeats for webhook-executor."""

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

    def record_webhook_heartbeat(
        self,
        *,
        processor_id: str,
        status: str,
        backlog_depth: int | None,
        last_outcome: str,
        last_success_at: datetime | None = None,
        last_error_at: datetime | None = None,
        now: datetime | None = None,
        statement_timeout_ms: int = 2000,
    ) -> None:
        """Monotonic, bounded-timeout upsert into ``webhook_executor_heartbeats``."""

        normalized_processor_id = str(processor_id).strip()
        if not SAFE_WEBHOOK_PROCESSOR_ID_RE.fullmatch(normalized_processor_id):
            raise ValueError(
                "invalid webhook executor processor_id: must match ^[A-Za-z0-9._-]{1,128}$"
            )
        normalized_status = WebhookExecutorStatus(str(status).strip().lower()).value
        normalized_outcome = WebhookExecutorDrainOutcome(
            str(last_outcome).strip().lower()
        ).value
        resolved_backlog: int | None
        if backlog_depth is None:
            resolved_backlog = None
        else:
            if isinstance(backlog_depth, bool) or int(backlog_depth) < 0:
                raise ValueError("backlog_depth must be None or a non-negative integer")
            resolved_backlog = int(backlog_depth)
        resolved_now = _as_utc(now or _now())
        resolved_success_at = (
            _as_utc(last_success_at) if last_success_at is not None else None
        )
        resolved_error_at = (
            _as_utc(last_error_at) if last_error_at is not None else None
        )
        bounded_timeout_ms = max(100, int(statement_timeout_ms))

        values = {
            "processor_id": normalized_processor_id,
            "status": normalized_status,
            "backlog_depth": resolved_backlog,
            "last_outcome": normalized_outcome,
            "last_success_at": resolved_success_at,
            "last_error_at": resolved_error_at,
            "reported_at": resolved_now,
            "updated_at": resolved_now,
        }

        tbl = WEBHOOK_EXECUTOR_HEARTBEATS_TABLE
        with self._engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(
                    text(f"SET LOCAL statement_timeout = '{bounded_timeout_ms}ms'")
                )
                stmt = postgresql_insert(tbl).values(**values)
                excluded = stmt.excluded
                monotonic_success = case(
                    (tbl.c.last_success_at.is_(None), excluded.last_success_at),
                    (excluded.last_success_at.is_(None), tbl.c.last_success_at),
                    else_=func.greatest(
                        tbl.c.last_success_at, excluded.last_success_at
                    ),
                )
                monotonic_error = case(
                    (tbl.c.last_error_at.is_(None), excluded.last_error_at),
                    (excluded.last_error_at.is_(None), tbl.c.last_error_at),
                    else_=func.greatest(tbl.c.last_error_at, excluded.last_error_at),
                )
                connection.execute(
                    stmt.on_conflict_do_update(
                        index_elements=[tbl.c.processor_id],
                        set_={
                            "status": excluded.status,
                            "backlog_depth": excluded.backlog_depth,
                            "last_outcome": excluded.last_outcome,
                            "last_success_at": monotonic_success,
                            "last_error_at": monotonic_error,
                            "reported_at": excluded.reported_at,
                            "updated_at": excluded.updated_at,
                        },
                        where=(tbl.c.reported_at <= excluded.reported_at),
                    )
                )
            elif connection.dialect.name == "sqlite":
                stmt = sqlite_insert(tbl).values(**values)
                excluded = stmt.excluded
                monotonic_success = case(
                    (tbl.c.last_success_at.is_(None), excluded.last_success_at),
                    (excluded.last_success_at.is_(None), tbl.c.last_success_at),
                    else_=func.max(tbl.c.last_success_at, excluded.last_success_at),
                )
                monotonic_error = case(
                    (tbl.c.last_error_at.is_(None), excluded.last_error_at),
                    (excluded.last_error_at.is_(None), tbl.c.last_error_at),
                    else_=func.max(tbl.c.last_error_at, excluded.last_error_at),
                )
                connection.execute(
                    stmt.on_conflict_do_update(
                        index_elements=[tbl.c.processor_id],
                        set_={
                            "status": excluded.status,
                            "backlog_depth": excluded.backlog_depth,
                            "last_outcome": excluded.last_outcome,
                            "last_success_at": monotonic_success,
                            "last_error_at": monotonic_error,
                            "reported_at": excluded.reported_at,
                            "updated_at": excluded.updated_at,
                        },
                        where=(tbl.c.reported_at <= excluded.reported_at),
                    )
                )
            else:
                raise RuntimeError(
                    f"Unsupported SQL dialect for webhook heartbeats: {connection.dialect.name}"
                )

    def count_pending_webhook_deliveries(
        self,
        *,
        statement_timeout_ms: int = 2000,
    ) -> int:
        """Return count of pending undelivered webhook rows using the partial drain index."""

        bounded_timeout_ms = max(100, int(statement_timeout_ms))
        with self._engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(
                    text(f"SET LOCAL statement_timeout = '{bounded_timeout_ms}ms'")
                )
            count = connection.execute(
                select(func.count())
                .select_from(WEBHOOK_DELIVERIES_TABLE)
                .where(
                    WEBHOOK_DELIVERIES_TABLE.c.delivery_status == "pending",
                    WEBHOOK_DELIVERIES_TABLE.c.delivered_at.is_(None),
                )
            ).scalar()
            return int(count or 0)


def create_webhook_heartbeat_repository(
    *,
    database_url: str | None = None,
    engine: Engine | None = None,
    bootstrap_schema: bool = False,
) -> SqlWebhookHeartbeatRepository:
    return SqlWebhookHeartbeatRepository(
        database_url=database_url,
        engine=engine,
        bootstrap_schema=bootstrap_schema,
    )
