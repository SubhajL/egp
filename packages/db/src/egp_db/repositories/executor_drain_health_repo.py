"""Bounded, strictly read-only scrape-time executor drain-health snapshot queries.

All SQL executes inside a single atomic read-only snapshot:
- PostgreSQL 15: ``REPEATABLE READ READ ONLY`` transaction with end-to-end
  monotonic deadline, cancellation-aware connection handoff, and per-query
  ``SET LOCAL statement_timeout`` / ``SET LOCAL lock_timeout``.
- SQLite: ``file:<path>?mode=ro`` URI (never creates missing files),
  ``PRAGMA query_only = ON``, bounded ``busy_timeout``, and
  ``set_progress_handler`` deadline/cancellation interruption.

Strict SQL aggregation boundary:
- All cross-table joins include ``tenant_id``.
- All candidate bounding (``<= MAX_SCAN_ROWS``), pilot eligibility filtering,
  lease classification, F7 correlation, and inbox deduplication happen inside
  bounded SQL CTEs.
- Zero tenant IDs, job IDs, run IDs, operator IDs, claim tokens, processor IDs,
  agent IDs, URLs, or exception strings ever leave SQL.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import math
import sqlite3
import threading
import time
from typing import Any, Final, Literal
from urllib.parse import quote

from psycopg import Connection as PsycopgConnection
from psycopg import InterfaceError as PsycopgInterfaceError
from psycopg import IsolationLevel
from psycopg import OperationalError as PsycopgOperationalError
from psycopg import connect as psycopg_connect
from psycopg.errors import (
    InvalidSchemaName,
    QueryCanceled,
    UndefinedColumn,
    UndefinedTable,
)

from egp_db.db_utils import is_sqlite_url
from egp_shared_types.enums import CrawlerBlockerCode


MAX_SCAN_ROWS: Final[int] = 5000
MAX_FUTURE_HEARTBEAT_SKEW_SECONDS: Final[float] = 60.0
DEFAULT_WEBHOOK_CLAIM_STALE_AFTER_SECONDS: Final[float] = 60.0
_RECENT_RUN_WINDOW_SECONDS: Final[float] = 3600.0
_MAX_LOCK_TIMEOUT_MS: Final[int] = 500
_VALID_BLOCKER_CODES: Final[frozenset[str]] = frozenset(
    code.value for code in CrawlerBlockerCode
)
_VALID_DB_STATUSES: Final[frozenset[str]] = frozenset(
    {"connected", "unreachable", "unknown"}
)
_VALID_CIRCUIT_STATES: Final[frozenset[str]] = frozenset(
    {"closed", "open", "half_open", "unknown"}
)
_VALID_PROFILE_STATUSES: Final[frozenset[str]] = frozenset(
    {"ready", "busy", "warm_retry", "operator_action_required", "unknown"}
)

ScrapeErrorReason = Literal[
    "db_unreachable",
    "query_timeout",
    "schema_error",
    "unknown_error",
]


# ---------------------------------------------------------------------------
# Canonical SQL statements (strict counts/timestamps/enum-only output;
# zero identifiers or payloads cross the SQL boundary)
# ---------------------------------------------------------------------------

SQL_DISCOVERY_EXPECTED_HEARTBEAT: Final[str] = """
SELECT
    watcher_status,
    database_status,
    blocker_code,
    profile_status,
    circuit_state,
    reported_at
FROM crawler_runtime_heartbeats
WHERE runtime_mode = 'external'
  AND agent_id = {p}
LIMIT 1
""".strip()

SQL_DISCOVERY_UNEXPECTED_EXTERNAL_HEARTBEAT: Final[str] = """
SELECT 1
FROM crawler_runtime_heartbeats
WHERE runtime_mode = 'external'
  AND agent_id <> {p}
  AND watcher_status = 'running'
  AND reported_at >= {p}
  AND reported_at <= {p}
LIMIT 1
""".strip()

SQL_DISCOVERY_PENDING_AGGREGATE: Final[str] = """
WITH candidate AS (
    SELECT
        j.id,
        j.tenant_id,
        j.admitted_by_operator_id,
        j.next_attempt_at,
        j.claim_token,
        j.lease_expires_at
    FROM discovery_jobs j
    WHERE j.job_status = 'pending'
      AND j.execution_backend = 'legacy'
      AND j.trigger_type <> 'fault_injection'
    ORDER BY j.next_attempt_at ASC, j.created_at ASC
    LIMIT {p}
),
bounded AS (
    SELECT * FROM candidate LIMIT {p}
),
classified AS (
    SELECT
        CASE
            WHEN {p} = 0 THEN 1
            WHEN {p} <> ''
                 AND CAST(b.tenant_id AS TEXT) = {p}
                 AND b.admitted_by_operator_id IS NOT NULL THEN 1
            ELSE 0
        END AS is_eligible,
        CASE
            WHEN b.claim_token IS NOT NULL
                 AND b.lease_expires_at IS NOT NULL
                 AND b.lease_expires_at > {p} THEN 1
            ELSE 0
        END AS is_leased,
        CASE
            WHEN b.claim_token IS NOT NULL
                 AND (b.lease_expires_at IS NULL OR b.lease_expires_at <= {p}) THEN 1
            ELSE 0
        END AS is_stale_lease,
        CASE
            WHEN EXISTS (
                SELECT 1
                FROM crawl_runs r
                WHERE r.tenant_id = b.tenant_id
                  AND r.discovery_job_id = b.id
                  AND r.status IN ('queued', 'running')
            ) THEN 1
            ELSE 0
        END AS has_active_run,
        b.next_attempt_at
    FROM bounded b
)
SELECT
    (SELECT COUNT(*) FROM candidate) > {p} AS truncated,
    COALESCE(SUM(CASE WHEN is_eligible = 1 THEN 1 ELSE 0 END), 0) AS total_count,
    COALESCE(SUM(CASE WHEN is_eligible = 1 AND is_leased = 1 THEN 1 ELSE 0 END), 0) AS leased_count,
    COALESCE(
        SUM(
            CASE
                WHEN is_eligible = 1 AND is_leased = 0 AND is_stale_lease = 1 THEN 1
                ELSE 0
            END
        ),
        0
    ) AS stale_leases_count,
    COALESCE(
        SUM(
            CASE
                WHEN is_eligible = 1
                     AND is_leased = 0
                     AND has_active_run = 0
                     AND next_attempt_at <= {p} THEN 1
                ELSE 0
            END
        ),
        0
    ) AS due_count,
    COALESCE(
        SUM(
            CASE
                WHEN is_eligible = 1
                     AND is_leased = 0
                     AND has_active_run = 0
                     AND next_attempt_at > {p} THEN 1
                ELSE 0
            END
        ),
        0
    ) AS retry_count,
    MIN(
        CASE
            WHEN is_eligible = 1
                 AND is_leased = 0
                 AND has_active_run = 0
                 AND next_attempt_at <= {p} THEN next_attempt_at
        END
    ) AS oldest_due_at,
    COALESCE(
        SUM(
            CASE
                WHEN is_eligible = 0
                     OR (is_eligible = 1 AND is_leased = 0 AND has_active_run = 1) THEN 1
                ELSE 0
            END
        ),
        0
    ) AS bad_pending_jobs
FROM classified
""".strip()

SQL_DISCOVERY_ACTIVE_RUNS_AGGREGATE: Final[str] = """
WITH candidate AS (
    SELECT
        r.tenant_id,
        r.discovery_job_id,
        r.status,
        r.last_activity_at
    FROM crawl_runs r
    WHERE r.status IN ('queued', 'running')
      AND r.discovery_job_id IS NOT NULL
    ORDER BY r.last_activity_at DESC
    LIMIT {p}
),
bounded AS (
    SELECT * FROM candidate LIMIT {p}
),
correlated AS (
    SELECT
        b.status,
        b.last_activity_at,
        j.job_status
    FROM bounded b
    JOIN discovery_jobs j
      ON j.tenant_id = b.tenant_id
     AND j.id = b.discovery_job_id
    WHERE j.execution_backend = 'legacy'
      AND j.trigger_type <> 'fault_injection'
)
SELECT
    (SELECT COUNT(*) FROM candidate) > {p} AS truncated,
    COALESCE(SUM(CASE WHEN status = 'queued' THEN 1 ELSE 0 END), 0) AS queued_count,
    COALESCE(SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END), 0) AS running_count,
    COALESCE(
        SUM(
            CASE
                WHEN job_status IN ('dispatched', 'failed')
                     OR last_activity_at < {p} THEN 1
                ELSE 0
            END
        ),
        0
    ) AS bad_runs_count
FROM correlated
""".strip()

SQL_DISCOVERY_STUCK_RESULT_RECEIVED_AGGREGATE: Final[str] = """
WITH candidate AS (
    SELECT 1 AS one
    FROM discovery_jobs j
    WHERE j.job_status = 'result_received'
      AND j.execution_backend = 'legacy'
      AND j.trigger_type <> 'fault_injection'
    LIMIT {p}
)
SELECT
    COUNT(*) > {p} AS truncated,
    CASE WHEN COUNT(*) > {p} THEN {p} ELSE COUNT(*) END AS stuck_count
FROM candidate
""".strip()

SQL_DISCOVERY_LAST_RUN_FINISHED_BY_STATUS: Final[str] = """
WITH matched AS (
    SELECT b.finished_at
    FROM (
        SELECT r.tenant_id, r.discovery_job_id, r.finished_at
        FROM crawl_runs r
        WHERE r.finished_at IS NOT NULL
          AND r.discovery_job_id IS NOT NULL
          AND r.status = {p}
        ORDER BY r.finished_at DESC
        LIMIT {p}
    ) AS b
    WHERE EXISTS (
        SELECT 1
        FROM discovery_jobs j
        WHERE j.tenant_id = b.tenant_id
          AND j.id = b.discovery_job_id
          AND j.execution_backend = 'legacy'
          AND j.trigger_type <> 'fault_injection'
    )
    ORDER BY b.finished_at DESC
    LIMIT 1
)
SELECT
    (SELECT finished_at FROM matched) AS latest_finished_at,
    CASE
        WHEN EXISTS (SELECT 1 FROM matched) THEN FALSE
        ELSE EXISTS (
            SELECT 1
            FROM crawl_runs r
            WHERE r.finished_at IS NOT NULL
              AND r.discovery_job_id IS NOT NULL
              AND r.status = {p}
            ORDER BY r.finished_at DESC
            LIMIT 1 OFFSET {p}
        )
    END AS truncated
""".strip()

SQL_DISCOVERY_LAST_RUN_ACTIVITY: Final[str] = """
WITH matched AS (
    SELECT b.last_activity_at
    FROM (
        SELECT r.tenant_id, r.discovery_job_id, r.last_activity_at
        FROM crawl_runs r
        WHERE r.discovery_job_id IS NOT NULL
        ORDER BY r.last_activity_at DESC
        LIMIT {p}
    ) AS b
    WHERE EXISTS (
        SELECT 1
        FROM discovery_jobs j
        WHERE j.tenant_id = b.tenant_id
          AND j.id = b.discovery_job_id
          AND j.execution_backend = 'legacy'
          AND j.trigger_type <> 'fault_injection'
    )
    ORDER BY b.last_activity_at DESC
    LIMIT 1
)
SELECT
    (SELECT last_activity_at FROM matched) AS latest_activity_at,
    CASE
        WHEN EXISTS (SELECT 1 FROM matched) THEN FALSE
        ELSE EXISTS (
            SELECT 1
            FROM crawl_runs r
            WHERE r.discovery_job_id IS NOT NULL
            ORDER BY r.last_activity_at DESC
            LIMIT 1 OFFSET {p}
        )
    END AS truncated
""".strip()

SQL_DISCOVERY_RECENT_FINISHED_AGGREGATE: Final[str] = """
WITH candidate AS (
    SELECT r.tenant_id, r.discovery_job_id, r.status
    FROM crawl_runs r
    WHERE r.finished_at IS NOT NULL
      AND r.discovery_job_id IS NOT NULL
      AND r.finished_at >= {p}
      AND r.status IN ('succeeded', 'partial', 'failed')
    ORDER BY r.finished_at DESC
    LIMIT {p}
),
bounded AS (
    SELECT * FROM candidate LIMIT {p}
),
correlated AS (
    SELECT b.status
    FROM bounded b
    JOIN discovery_jobs j
      ON j.tenant_id = b.tenant_id
     AND j.id = b.discovery_job_id
    WHERE j.execution_backend = 'legacy'
      AND j.trigger_type <> 'fault_injection'
)
SELECT
    (SELECT COUNT(*) FROM candidate) > {p} AS truncated,
    COALESCE(SUM(CASE WHEN status = 'succeeded' THEN 1 ELSE 0 END), 0),
    COALESCE(SUM(CASE WHEN status = 'partial' THEN 1 ELSE 0 END), 0),
    COALESCE(SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), 0)
FROM correlated
""".strip()

SQL_DISCOVERY_LAST_DISPATCHED_AT: Final[str] = """
SELECT j.dispatched_at
FROM discovery_jobs j
WHERE j.execution_backend = 'legacy'
  AND j.job_status = 'dispatched'
  AND j.trigger_type <> 'fault_injection'
  AND j.dispatched_at IS NOT NULL
ORDER BY j.dispatched_at DESC
LIMIT 1
""".strip()

SQL_DISCOVERY_LAST_FAILED_AT: Final[str] = """
SELECT j.updated_at
FROM discovery_jobs j
WHERE j.execution_backend = 'legacy'
  AND j.job_status = 'failed'
  AND j.trigger_type <> 'fault_injection'
ORDER BY j.updated_at DESC
LIMIT 1
""".strip()

SQL_INBOX_FRESHEST_USABLE_HEARTBEAT: Final[str] = """
SELECT status, last_outcome, reported_at
FROM crawler_agent_inbox_heartbeats
WHERE status = 'running'
  AND reported_at >= {p}
  AND reported_at <= {p}
ORDER BY reported_at DESC
LIMIT 1
""".strip()

SQL_INBOX_LATEST_HEARTBEAT: Final[str] = """
SELECT status, last_outcome, reported_at
FROM crawler_agent_inbox_heartbeats
ORDER BY reported_at DESC
LIMIT 1
""".strip()

SQL_INBOX_QUEUED_AGGREGATE: Final[str] = """
WITH candidate AS (
    SELECT next_attempt_at
    FROM crawler_agent_results
    WHERE inbox_status IN ('pending', 'failed')
    ORDER BY next_attempt_at ASC
    LIMIT {p}
),
bounded AS (
    SELECT * FROM candidate LIMIT {p}
)
SELECT
    (SELECT COUNT(*) FROM candidate) > {p} AS truncated,
    COUNT(*) AS queued_count,
    COALESCE(SUM(CASE WHEN next_attempt_at IS NULL OR next_attempt_at <= {p} THEN 1 ELSE 0 END), 0) AS due_count,
    COALESCE(SUM(CASE WHEN next_attempt_at > {p} THEN 1 ELSE 0 END), 0) AS retry_count,
    MIN(CASE WHEN next_attempt_at IS NOT NULL AND next_attempt_at <= {p} THEN next_attempt_at END) AS oldest_due_at
FROM bounded
""".strip()

SQL_INBOX_PROCESSING_AGGREGATE: Final[str] = """
WITH candidate AS (
    SELECT processing_expires_at
    FROM crawler_agent_results
    WHERE inbox_status = 'processing'
    ORDER BY processing_expires_at ASC
    LIMIT {p}
),
bounded AS (
    SELECT * FROM candidate LIMIT {p}
)
SELECT
    (SELECT COUNT(*) FROM candidate) > {p} AS truncated,
    COUNT(*) AS proc_count,
    COALESCE(SUM(CASE WHEN processing_expires_at IS NOT NULL AND processing_expires_at > {p} THEN 1 ELSE 0 END), 0) AS leased_count,
    COALESCE(SUM(CASE WHEN processing_expires_at IS NULL OR processing_expires_at <= {p} THEN 1 ELSE 0 END), 0) AS stale_leases_count
FROM bounded
""".strip()

SQL_INBOX_IMBALANCE_AGGREGATE: Final[str] = """
WITH cand_a AS (
    SELECT j.tenant_id, j.id AS job_id
    FROM discovery_jobs j
    WHERE j.job_status = 'result_received'
      AND j.execution_backend = 'agent'
    LIMIT {p}
),
bounded_a AS (
    SELECT * FROM cand_a LIMIT {p}
),
bad_a AS (
    SELECT a.tenant_id, a.job_id
    FROM bounded_a a
    WHERE NOT EXISTS (
        SELECT 1
        FROM crawler_agent_results r
        WHERE r.tenant_id = a.tenant_id
          AND r.job_id = a.job_id
          AND r.delivery_mode = 'primary'
          AND r.inbox_status IN ('pending', 'processing', 'failed')
    )
),
cand_b AS (
    SELECT r.tenant_id, r.job_id
    FROM crawler_agent_results r
    WHERE r.delivery_mode = 'primary'
      AND r.inbox_status IN ('pending', 'processing', 'failed')
    LIMIT {p}
),
bounded_b AS (
    SELECT * FROM cand_b LIMIT {p}
),
bad_b AS (
    SELECT b.tenant_id, b.job_id
    FROM bounded_b b
    JOIN discovery_jobs j
      ON j.tenant_id = b.tenant_id
     AND j.id = b.job_id
    WHERE j.job_status <> 'result_received'
),
combined AS (
    SELECT tenant_id, job_id FROM bad_a
    UNION
    SELECT tenant_id, job_id FROM bad_b
)
SELECT
    ((SELECT COUNT(*) FROM cand_a) > {p} OR (SELECT COUNT(*) FROM cand_b) > {p}) AS truncated,
    (SELECT COUNT(*) FROM combined) AS imbalance_count
""".strip()

SQL_INBOX_LAST_APPLIED_AT: Final[str] = """
SELECT applied_at
FROM crawler_agent_results
WHERE applied_at IS NOT NULL
ORDER BY applied_at DESC
LIMIT 1
""".strip()

SQL_INBOX_LAST_ERROR_AT: Final[str] = """
SELECT updated_at
FROM crawler_agent_results
WHERE inbox_status IN ('failed', 'rejected')
ORDER BY updated_at DESC
LIMIT 1
""".strip()

SQL_WEBHOOK_FRESHEST_USABLE_HEARTBEAT: Final[str] = """
SELECT status, last_outcome, reported_at
FROM webhook_executor_heartbeats
WHERE status = 'running'
  AND reported_at >= {p}
  AND reported_at <= {p}
ORDER BY reported_at DESC
LIMIT 1
""".strip()

SQL_WEBHOOK_LATEST_HEARTBEAT: Final[str] = """
SELECT status, last_outcome, reported_at
FROM webhook_executor_heartbeats
ORDER BY reported_at DESC
LIMIT 1
""".strip()

SQL_WEBHOOK_HEARTBEAT_LAST_SUCCESS_AT: Final[str] = """
SELECT last_success_at
FROM webhook_executor_heartbeats
WHERE last_success_at IS NOT NULL
ORDER BY last_success_at DESC
LIMIT 1
""".strip()

SQL_WEBHOOK_HEARTBEAT_LAST_ERROR_AT: Final[str] = """
SELECT last_error_at
FROM webhook_executor_heartbeats
WHERE last_error_at IS NOT NULL
ORDER BY last_error_at DESC
LIMIT 1
""".strip()

SQL_WEBHOOK_PENDING_AGGREGATE: Final[str] = """
WITH candidate AS (
    SELECT next_attempt_at, processing_started_at
    FROM webhook_deliveries
    WHERE delivery_status = 'pending'
      AND delivered_at IS NULL
    ORDER BY next_attempt_at ASC
    LIMIT {p}
),
bounded AS (
    SELECT * FROM candidate LIMIT {p}
)
SELECT
    (SELECT COUNT(*) FROM candidate) > {p} AS truncated,
    COUNT(*) AS total_count,
    COALESCE(
        SUM(
            CASE
                WHEN next_attempt_at IS NOT NULL
                     AND processing_started_at IS NOT NULL
                     AND processing_started_at > {p} THEN 1
                ELSE 0
            END
        ),
        0
    ) AS leased_count,
    COALESCE(
        SUM(
            CASE
                WHEN next_attempt_at IS NOT NULL
                     AND processing_started_at IS NOT NULL
                     AND processing_started_at <= {p} THEN 1
                ELSE 0
            END
        ),
        0
    ) AS stale_leases_count,
    COALESCE(
        SUM(
            CASE
                WHEN next_attempt_at IS NOT NULL
                     AND next_attempt_at <= {p}
                     AND (processing_started_at IS NULL OR processing_started_at <= {p}) THEN 1
                ELSE 0
            END
        ),
        0
    ) AS due_count,
    COALESCE(
        SUM(
            CASE
                WHEN next_attempt_at IS NOT NULL
                     AND next_attempt_at > {p}
                     AND (processing_started_at IS NULL OR processing_started_at <= {p}) THEN 1
                ELSE 0
            END
        ),
        0
    ) AS retry_count,
    MIN(
        CASE
            WHEN next_attempt_at IS NOT NULL
                 AND next_attempt_at <= {p}
                 AND (processing_started_at IS NULL OR processing_started_at <= {p}) THEN next_attempt_at
        END
    ) AS oldest_due_at
FROM bounded
""".strip()

SQL_WEBHOOK_IMBALANCE_AGGREGATE: Final[str] = """
WITH candidate AS (
    SELECT 1 AS one
    FROM webhook_deliveries
    WHERE (delivery_status = 'pending' AND delivered_at IS NOT NULL)
       OR (delivery_status = 'delivered' AND delivered_at IS NULL)
       OR (
           delivery_status = 'pending'
           AND delivered_at IS NULL
           AND next_attempt_at IS NULL
       )
    LIMIT {p}
)
SELECT
    COUNT(*) > {p} AS truncated,
    CASE WHEN COUNT(*) > {p} THEN {p} ELSE COUNT(*) END AS imbalance_count
FROM candidate
""".strip()

SQL_WEBHOOK_LAST_DELIVERED_AT: Final[str] = """
SELECT delivered_at
FROM webhook_deliveries
WHERE delivered_at IS NOT NULL
ORDER BY delivered_at DESC
LIMIT 1
""".strip()

SQL_WEBHOOK_LAST_FAILED_AT: Final[str] = """
SELECT updated_at
FROM webhook_deliveries
WHERE delivery_status = 'failed'
ORDER BY updated_at DESC
LIMIT 1
""".strip()


@dataclass(frozen=True, slots=True)
class ExecutorHeartbeatFacts:
    present: bool
    fresh: bool
    usable: bool
    stale: bool
    age_seconds: float | None
    status: str | None
    last_outcome: str | None
    reported_at: datetime | None
    last_success_at: datetime | None
    last_error_at: datetime | None


@dataclass(frozen=True, slots=True)
class ExecutorQueueFacts:
    total: int
    due: int
    leased: int
    retry_scheduled: int
    truncated: bool
    oldest_due_age_seconds: float
    stale_leases: int
    terminalization_imbalance: int
    last_success_at: datetime | None
    last_error_at: datetime | None


@dataclass(frozen=True, slots=True)
class NativeDiscoveryFacts:
    database_status: str
    blocker_code: str
    circuit_state: str
    profile_status: str
    unexpected_external_heartbeat_active: bool
    durable_active_runs_queued: int
    durable_active_runs_running: int
    durable_last_run_finished_at: dict[str, datetime | None]
    durable_last_run_activity_at: datetime | None
    durable_runs_recent: dict[str, int]


@dataclass(frozen=True, slots=True)
class ExecutorDrainHealthSnapshot:
    available: bool
    error_reason: ScrapeErrorReason | None
    collected_at: datetime
    discovery_heartbeat: ExecutorHeartbeatFacts | None = None
    discovery_queue: ExecutorQueueFacts | None = None
    discovery_native: NativeDiscoveryFacts | None = None
    inbox_heartbeat: ExecutorHeartbeatFacts | None = None
    inbox_queue: ExecutorQueueFacts | None = None
    webhook_heartbeat: ExecutorHeartbeatFacts | None = None
    webhook_queue: ExecutorQueueFacts | None = None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_db_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _as_utc(value)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        return _as_utc(datetime.fromisoformat(raw))
    raise TypeError(f"Unsupported timestamp type from database: {type(value).__name__}")


def _max_dt(*values: datetime | None) -> datetime | None:
    present = [_as_utc(value) for value in values if value is not None]
    if not present:
        return None
    return max(present)


def _evaluate_heartbeat(
    *,
    reported_at: datetime,
    status: str,
    stale_after_seconds: float,
    now: datetime,
    last_outcome: str | None = None,
    last_success_at: datetime | None = None,
    last_error_at: datetime | None = None,
) -> ExecutorHeartbeatFacts:
    delta_seconds = (now - reported_at).total_seconds()
    future_skewed = delta_seconds < -MAX_FUTURE_HEARTBEAT_SKEW_SECONDS
    aged_out = delta_seconds > stale_after_seconds
    fresh = (not future_skewed) and (not aged_out)
    is_running = status == "running"
    usable = fresh and is_running
    stale = not usable
    clamped_age = max(0.0, delta_seconds)
    return ExecutorHeartbeatFacts(
        present=True,
        fresh=fresh,
        usable=usable,
        stale=stale,
        age_seconds=clamped_age,
        status=status,
        last_outcome=last_outcome,
        reported_at=reported_at,
        last_success_at=last_success_at,
        last_error_at=last_error_at,
    )


def _absent_heartbeat(
    *,
    last_success_at: datetime | None = None,
    last_error_at: datetime | None = None,
) -> ExecutorHeartbeatFacts:
    return ExecutorHeartbeatFacts(
        present=False,
        fresh=False,
        usable=False,
        stale=True,
        age_seconds=None,
        status=None,
        last_outcome=None,
        reported_at=None,
        last_success_at=last_success_at,
        last_error_at=last_error_at,
    )


def _remaining_seconds(
    deadline: float,
    cancel_event: threading.Event | None = None,
) -> float:
    if cancel_event is not None and cancel_event.is_set():
        raise TimeoutError("collector cancelled")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("collector deadline exceeded")
    return remaining


def _normalize_psycopg_url(database_url: str) -> str:
    if database_url.startswith("postgresql+psycopg://"):
        return "postgresql://" + database_url.removeprefix("postgresql+psycopg://")
    return database_url


def _extract_sqlite_ro_uri(database_url: str) -> str:
    for prefix in ("sqlite+pysqlite:///", "sqlite:///"):
        if database_url.startswith(prefix):
            raw_path = database_url.removeprefix(prefix)
            if raw_path == ":memory:" or raw_path == "":
                raise ValueError(
                    "in-memory SQLite URL is not supported for read-only URI"
                )
            path_part = raw_path.split("?", 1)[0]
            encoded_path = quote(path_part, safe="/:")
            return f"file:{encoded_path}?mode=ro"
    raise ValueError("Unsupported SQLite URL format")


def _format_sqlite_dt(value: datetime) -> str:
    return _as_utc(value).strftime("%Y-%m-%d %H:%M:%S.%f")


def _classify_exception(exc: BaseException) -> ScrapeErrorReason:
    if isinstance(exc, (TimeoutError, QueryCanceled)):
        return "query_timeout"
    if isinstance(exc, (UndefinedTable, UndefinedColumn, InvalidSchemaName)):
        return "schema_error"
    if isinstance(exc, sqlite3.OperationalError):
        msg = str(exc).lower()
        if "interrupted" in msg or "locked" in msg or "busy" in msg:
            return "query_timeout"
        if "no such table" in msg or "no such column" in msg:
            return "schema_error"
        return "db_unreachable"
    if isinstance(
        exc,
        (
            PsycopgOperationalError,
            PsycopgInterfaceError,
            ConnectionError,
            OSError,
        ),
    ):
        msg = str(exc).lower()
        if "timeout" in msg or "timed out" in msg:
            return "query_timeout"
        return "db_unreachable"
    return "unknown_error"


class _QueryRunner:
    """Thin dialect adapter enforcing monotonic deadlines before every query."""

    def __init__(
        self,
        *,
        cursor: Any,
        dialect: Literal["postgresql", "sqlite"],
        deadline: float,
        cancel_event: threading.Event | None = None,
        on_row_fetched: Callable[[tuple[str, ...], tuple[Any, ...]], None]
        | None = None,
    ) -> None:
        self._cursor = cursor
        self._dialect = dialect
        self._deadline = deadline
        self._cancel_event = cancel_event
        self._on_row_fetched = on_row_fetched

    @property
    def placeholder(self) -> str:
        return "%s" if self._dialect == "postgresql" else "?"

    def adapt_param(self, value: Any) -> Any:
        if self._dialect == "sqlite" and isinstance(value, datetime):
            return _format_sqlite_dt(value)
        return value

    def fetchone(
        self,
        sql_template: str,
        params: Sequence[Any] = (),
    ) -> tuple[Any, ...] | None:
        remaining_ms = max(
            1, int(_remaining_seconds(self._deadline, self._cancel_event) * 1000)
        )
        if self._dialect == "postgresql":
            lock_ms = min(remaining_ms, _MAX_LOCK_TIMEOUT_MS)
            self._cursor.execute(f"SET LOCAL statement_timeout = '{remaining_ms}ms'")
            self._cursor.execute(f"SET LOCAL lock_timeout = '{lock_ms}ms'")
        sql = sql_template.format(p=self.placeholder)
        adapted = tuple(self.adapt_param(param) for param in params)
        self._cursor.execute(sql, adapted)
        row = self._cursor.fetchone()
        _remaining_seconds(self._deadline, self._cancel_event)
        if row is not None and self._on_row_fetched is not None:
            desc = self._cursor.description or ()
            col_names = tuple(str(col[0]) for col in desc)
            self._on_row_fetched(col_names, tuple(row))
        return tuple(row) if row is not None else None


def _collect_with_runner(
    runner: _QueryRunner,
    *,
    now: datetime,
    expected_discovery_agent_id: str,
    discovery_stale_after_seconds: float,
    inbox_stale_after_seconds: float,
    webhook_stale_after_seconds: float,
    crawl_run_stale_after_seconds: float,
    webhook_claim_stale_after_seconds: float,
    pilot_mode: bool,
    sole_allowed_tenant_id: str | None,
    max_scan_rows: int,
    _before_final_query_hook: Callable[[], None] | None = None,
) -> ExecutorDrainHealthSnapshot:
    bounded_max = min(MAX_SCAN_ROWS, max(1, int(max_scan_rows)))
    scan_limit = bounded_max + 1

    # ------------------------------------------------------------------
    # 1. discovery_legacy heartbeat + identity-bound native facts
    # ------------------------------------------------------------------
    hb_row = runner.fetchone(
        SQL_DISCOVERY_EXPECTED_HEARTBEAT,
        (expected_discovery_agent_id,),
    )
    if hb_row is None:
        discovery_hb = _absent_heartbeat()
        native_db_status = "unknown"
        native_blocker = CrawlerBlockerCode.AGENT_OFFLINE.value
        native_circuit = "unknown"
        native_profile = "unknown"
    else:
        (
            watcher_status,
            db_status,
            blocker_code,
            profile_status,
            circuit_state,
            reported_raw,
        ) = hb_row
        reported_at = _parse_db_datetime(reported_raw)
        if reported_at is None:
            discovery_hb = _absent_heartbeat()
        else:
            discovery_hb = _evaluate_heartbeat(
                reported_at=reported_at,
                status=str(watcher_status),
                stale_after_seconds=discovery_stale_after_seconds,
                now=now,
            )
        # Preserve diagnostic fields whenever the expected agent's heartbeat is
        # FRESH (not absent, not aged, not future-skewed > 60s), even when
        # watcher_status='error' (e.g. database_unreachable over a dropped SSH
        # tunnel). Only absent/time-stale reports coerce to unknown/agent_offline.
        if discovery_hb.fresh:
            raw_db = str(db_status or "unknown")
            native_db_status = raw_db if raw_db in _VALID_DB_STATUSES else "unknown"
            raw_blocker = str(blocker_code) if blocker_code is not None else "none"
            native_blocker = (
                raw_blocker if raw_blocker in _VALID_BLOCKER_CODES else "none"
            )
            raw_circuit = str(circuit_state or "unknown")
            native_circuit = (
                raw_circuit if raw_circuit in _VALID_CIRCUIT_STATES else "unknown"
            )
            raw_profile = str(profile_status or "unknown")
            native_profile = (
                raw_profile if raw_profile in _VALID_PROFILE_STATUSES else "unknown"
            )
        else:
            native_db_status = "unknown"
            native_blocker = CrawlerBlockerCode.AGENT_OFFLINE.value
            native_circuit = "unknown"
            native_profile = "unknown"

    disc_stale_cutoff = now - timedelta(seconds=discovery_stale_after_seconds)
    future_cutoff = now + timedelta(seconds=MAX_FUTURE_HEARTBEAT_SKEW_SECONDS)
    unexpected_row = runner.fetchone(
        SQL_DISCOVERY_UNEXPECTED_EXTERNAL_HEARTBEAT,
        (expected_discovery_agent_id, disc_stale_cutoff, future_cutoff),
    )
    unexpected_external_active = unexpected_row is not None

    # ------------------------------------------------------------------
    # 2. discovery_legacy queue + F7 / imbalances + Track C runs (SQL-aggregated)
    # ------------------------------------------------------------------
    pilot_flag = 1 if pilot_mode else 0
    pilot_tenant_param = sole_allowed_tenant_id or ""
    pending_agg = runner.fetchone(
        SQL_DISCOVERY_PENDING_AGGREGATE,
        (
            scan_limit,
            bounded_max,
            pilot_flag,
            pilot_tenant_param,
            pilot_tenant_param,
            now,
            now,
            bounded_max,
            now,
            now,
            now,
        ),
    )
    assert pending_agg is not None
    (
        disc_pending_trunc,
        disc_total,
        disc_leased,
        disc_stale_leases,
        disc_due,
        disc_retry_scheduled,
        oldest_disc_due_raw,
        bad_pending_jobs,
    ) = pending_agg

    run_stale_cutoff = now - timedelta(seconds=crawl_run_stale_after_seconds)
    active_runs_agg = runner.fetchone(
        SQL_DISCOVERY_ACTIVE_RUNS_AGGREGATE,
        (scan_limit, bounded_max, bounded_max, run_stale_cutoff),
    )
    assert active_runs_agg is not None
    active_runs_trunc, active_queued, active_running, bad_active_runs = active_runs_agg

    stuck_rr_agg = runner.fetchone(
        SQL_DISCOVERY_STUCK_RESULT_RECEIVED_AGGREGATE,
        (scan_limit, bounded_max, bounded_max, bounded_max),
    )
    assert stuck_rr_agg is not None
    stuck_rr_trunc, stuck_rr_count = stuck_rr_agg

    durable_last_finished: dict[str, datetime | None] = {}
    last_finished_trunc = False
    for outcome_status in ("succeeded", "partial", "failed"):
        fin_row = runner.fetchone(
            SQL_DISCOVERY_LAST_RUN_FINISHED_BY_STATUS,
            (outcome_status, bounded_max, outcome_status, bounded_max),
        )
        durable_last_finished[outcome_status] = (
            _parse_db_datetime(fin_row[0]) if fin_row is not None else None
        )
        if fin_row is not None and bool(fin_row[1]):
            last_finished_trunc = True

    act_row = runner.fetchone(
        SQL_DISCOVERY_LAST_RUN_ACTIVITY,
        (bounded_max, bounded_max),
    )
    durable_last_activity = (
        _parse_db_datetime(act_row[0]) if act_row is not None else None
    )
    last_activity_trunc = bool(act_row[1]) if act_row is not None else False

    recent_cutoff = now - timedelta(seconds=_RECENT_RUN_WINDOW_SECONDS)
    recent_agg = runner.fetchone(
        SQL_DISCOVERY_RECENT_FINISHED_AGGREGATE,
        (recent_cutoff, scan_limit, bounded_max, bounded_max),
    )
    assert recent_agg is not None
    recent_trunc, recent_succeeded, recent_partial, recent_failed = recent_agg
    durable_runs_recent = {
        "succeeded": int(recent_succeeded or 0),
        "partial": int(recent_partial or 0),
        "failed": int(recent_failed or 0),
    }

    last_dispatched_row = runner.fetchone(SQL_DISCOVERY_LAST_DISPATCHED_AT)
    last_failed_job_row = runner.fetchone(SQL_DISCOVERY_LAST_FAILED_AT)
    disc_last_success_at = _max_dt(
        _parse_db_datetime(last_dispatched_row[0]) if last_dispatched_row else None,
        durable_last_finished.get("succeeded"),
    )
    disc_last_error_at = _max_dt(
        _parse_db_datetime(last_failed_job_row[0]) if last_failed_job_row else None,
        durable_last_finished.get("failed"),
    )

    oldest_disc_due_at = _parse_db_datetime(oldest_disc_due_raw)
    discovery_truncated = bool(
        disc_pending_trunc
        or active_runs_trunc
        or stuck_rr_trunc
        or recent_trunc
        or last_finished_trunc
        or last_activity_trunc
    )
    discovery_queue = ExecutorQueueFacts(
        total=int(disc_total or 0),
        due=int(disc_due or 0),
        leased=int(disc_leased or 0),
        retry_scheduled=int(disc_retry_scheduled or 0),
        truncated=discovery_truncated,
        oldest_due_age_seconds=(
            max(0.0, (now - oldest_disc_due_at).total_seconds())
            if oldest_disc_due_at is not None
            else 0.0
        ),
        stale_leases=int(disc_stale_leases or 0),
        terminalization_imbalance=(
            int(bad_pending_jobs or 0)
            + int(bad_active_runs or 0)
            + int(stuck_rr_count or 0)
        ),
        last_success_at=disc_last_success_at,
        last_error_at=disc_last_error_at,
    )
    discovery_native = NativeDiscoveryFacts(
        database_status=native_db_status,
        blocker_code=native_blocker,
        circuit_state=native_circuit,
        profile_status=native_profile,
        unexpected_external_heartbeat_active=unexpected_external_active,
        durable_active_runs_queued=int(active_queued or 0),
        durable_active_runs_running=int(active_running or 0),
        durable_last_run_finished_at=durable_last_finished,
        durable_last_run_activity_at=durable_last_activity,
        durable_runs_recent=durable_runs_recent,
    )

    # ------------------------------------------------------------------
    # 3. crawler_agent_inbox heartbeat + queue + bidirectional primary imbalance
    # ------------------------------------------------------------------
    inbox_stale_cutoff = now - timedelta(seconds=inbox_stale_after_seconds)
    inbox_hb_row = runner.fetchone(
        SQL_INBOX_FRESHEST_USABLE_HEARTBEAT,
        (inbox_stale_cutoff, future_cutoff),
    )
    if inbox_hb_row is None:
        inbox_hb_row = runner.fetchone(SQL_INBOX_LATEST_HEARTBEAT)
    if inbox_hb_row is None:
        inbox_hb = _absent_heartbeat()
    else:
        ib_status, ib_outcome, ib_reported = inbox_hb_row
        ib_reported_dt = _parse_db_datetime(ib_reported)
        inbox_hb = (
            _evaluate_heartbeat(
                reported_at=ib_reported_dt,
                status=str(ib_status),
                stale_after_seconds=inbox_stale_after_seconds,
                now=now,
                last_outcome=str(ib_outcome),
            )
            if ib_reported_dt is not None
            else _absent_heartbeat()
        )

    inbox_q_agg = runner.fetchone(
        SQL_INBOX_QUEUED_AGGREGATE,
        (scan_limit, bounded_max, bounded_max, now, now, now),
    )
    assert inbox_q_agg is not None
    inbox_q_trunc, inbox_queued_cnt, inbox_due, inbox_retry, oldest_inbox_due_raw = (
        inbox_q_agg
    )

    inbox_p_agg = runner.fetchone(
        SQL_INBOX_PROCESSING_AGGREGATE,
        (scan_limit, bounded_max, bounded_max, now, now),
    )
    assert inbox_p_agg is not None
    inbox_p_trunc, inbox_proc_cnt, inbox_leased, inbox_stale_leases = inbox_p_agg

    inbox_imb_agg = runner.fetchone(
        SQL_INBOX_IMBALANCE_AGGREGATE,
        (scan_limit, bounded_max, scan_limit, bounded_max, bounded_max, bounded_max),
    )
    assert inbox_imb_agg is not None
    inbox_imb_trunc, inbox_imbalance_cnt = inbox_imb_agg

    inbox_applied_row = runner.fetchone(SQL_INBOX_LAST_APPLIED_AT)
    inbox_error_row = runner.fetchone(SQL_INBOX_LAST_ERROR_AT)
    oldest_inbox_due_at = _parse_db_datetime(oldest_inbox_due_raw)

    inbox_queue = ExecutorQueueFacts(
        total=int(inbox_queued_cnt or 0) + int(inbox_proc_cnt or 0),
        due=int(inbox_due or 0),
        leased=int(inbox_leased or 0),
        retry_scheduled=int(inbox_retry or 0),
        truncated=bool(inbox_q_trunc or inbox_p_trunc or inbox_imb_trunc),
        oldest_due_age_seconds=(
            max(0.0, (now - oldest_inbox_due_at).total_seconds())
            if oldest_inbox_due_at is not None
            else 0.0
        ),
        stale_leases=int(inbox_stale_leases or 0),
        terminalization_imbalance=int(inbox_imbalance_cnt or 0),
        last_success_at=(
            _parse_db_datetime(inbox_applied_row[0]) if inbox_applied_row else None
        ),
        last_error_at=(
            _parse_db_datetime(inbox_error_row[0]) if inbox_error_row else None
        ),
    )

    # ------------------------------------------------------------------
    # 4. webhook_delivery heartbeat (fleet-wide maxima) + queue + imbalance
    # ------------------------------------------------------------------
    wh_stale_cutoff = now - timedelta(seconds=webhook_stale_after_seconds)
    wh_hb_row = runner.fetchone(
        SQL_WEBHOOK_FRESHEST_USABLE_HEARTBEAT,
        (wh_stale_cutoff, future_cutoff),
    )
    if wh_hb_row is None:
        wh_hb_row = runner.fetchone(SQL_WEBHOOK_LATEST_HEARTBEAT)

    wh_hb_max_success_row = runner.fetchone(SQL_WEBHOOK_HEARTBEAT_LAST_SUCCESS_AT)
    wh_hb_max_error_row = runner.fetchone(SQL_WEBHOOK_HEARTBEAT_LAST_ERROR_AT)
    wh_hb_max_success = (
        _parse_db_datetime(wh_hb_max_success_row[0]) if wh_hb_max_success_row else None
    )
    wh_hb_max_error = (
        _parse_db_datetime(wh_hb_max_error_row[0]) if wh_hb_max_error_row else None
    )

    if wh_hb_row is None:
        webhook_hb = _absent_heartbeat(
            last_success_at=wh_hb_max_success,
            last_error_at=wh_hb_max_error,
        )
    else:
        wh_status, wh_outcome, wh_reported = wh_hb_row
        wh_reported_dt = _parse_db_datetime(wh_reported)
        webhook_hb = (
            _evaluate_heartbeat(
                reported_at=wh_reported_dt,
                status=str(wh_status),
                stale_after_seconds=webhook_stale_after_seconds,
                now=now,
                last_outcome=str(wh_outcome),
                last_success_at=wh_hb_max_success,
                last_error_at=wh_hb_max_error,
            )
            if wh_reported_dt is not None
            else _absent_heartbeat(
                last_success_at=wh_hb_max_success,
                last_error_at=wh_hb_max_error,
            )
        )

    stale_started_at = now - timedelta(
        seconds=max(1.0, float(webhook_claim_stale_after_seconds))
    )
    wh_pending_agg = runner.fetchone(
        SQL_WEBHOOK_PENDING_AGGREGATE,
        (
            scan_limit,
            bounded_max,
            bounded_max,
            stale_started_at,
            stale_started_at,
            now,
            stale_started_at,
            now,
            stale_started_at,
            now,
            stale_started_at,
        ),
    )
    assert wh_pending_agg is not None
    (
        wh_pending_trunc,
        wh_total,
        wh_leased,
        wh_stale_leases,
        wh_due,
        wh_retry,
        oldest_wh_due_raw,
    ) = wh_pending_agg

    wh_imb_agg = runner.fetchone(
        SQL_WEBHOOK_IMBALANCE_AGGREGATE,
        (scan_limit, bounded_max, bounded_max, bounded_max),
    )
    assert wh_imb_agg is not None
    wh_imb_trunc, wh_imbalance_cnt = wh_imb_agg

    wh_delivered_row = runner.fetchone(SQL_WEBHOOK_LAST_DELIVERED_AT)
    if callable(_before_final_query_hook):
        _before_final_query_hook()
    wh_failed_row = runner.fetchone(SQL_WEBHOOK_LAST_FAILED_AT)
    oldest_wh_due_at = _parse_db_datetime(oldest_wh_due_raw)

    webhook_queue = ExecutorQueueFacts(
        total=int(wh_total or 0),
        due=int(wh_due or 0),
        leased=int(wh_leased or 0),
        retry_scheduled=int(wh_retry or 0),
        truncated=bool(wh_pending_trunc or wh_imb_trunc),
        oldest_due_age_seconds=(
            max(0.0, (now - oldest_wh_due_at).total_seconds())
            if oldest_wh_due_at is not None
            else 0.0
        ),
        stale_leases=int(wh_stale_leases or 0),
        terminalization_imbalance=int(wh_imbalance_cnt or 0),
        last_success_at=_max_dt(
            _parse_db_datetime(wh_delivered_row[0]) if wh_delivered_row else None,
            wh_hb_max_success,
        ),
        last_error_at=_max_dt(
            _parse_db_datetime(wh_failed_row[0]) if wh_failed_row else None,
            wh_hb_max_error,
        ),
    )

    return ExecutorDrainHealthSnapshot(
        available=True,
        error_reason=None,
        collected_at=now,
        discovery_heartbeat=discovery_hb,
        discovery_queue=discovery_queue,
        discovery_native=discovery_native,
        inbox_heartbeat=inbox_hb,
        inbox_queue=inbox_queue,
        webhook_heartbeat=webhook_hb,
        webhook_queue=webhook_queue,
    )


class SnapshotCancellationHandle:
    """Thread-safe cancellation bridge between caller deadline and active DB worker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.event = threading.Event()
        self._pg_conn: PsycopgConnection[Any] | None = None

    def attach_pg_connection(self, conn: PsycopgConnection[Any]) -> bool:
        """Register live PG connection; returns False if already cancelled."""

        with self._lock:
            if self.event.is_set():
                return False
            self._pg_conn = conn
            return True

    def detach_pg_connection(self) -> None:
        with self._lock:
            self._pg_conn = None

    def cancel(self) -> None:
        with self._lock:
            self.event.set()
            conn = self._pg_conn
        if conn is not None:
            # Run libpq PQcancel asynchronously so a post-connect network
            # blackhole cannot block the /metrics HTTP caller thread for TCP
            # SYN timeout. Concurrency is strictly bounded by BoundedSemaphore(2).
            def _async_pg_cancel() -> None:
                try:
                    conn.cancel()
                except Exception:
                    pass

            try:
                threading.Thread(
                    target=_async_pg_cancel,
                    name="egp-drain-health-pg-cancel",
                    daemon=True,
                ).start()
            except RuntimeError:
                pass


def collect_executor_drain_health_snapshot(
    *,
    database_url: str,
    expected_discovery_agent_id: str,
    discovery_stale_after_seconds: float,
    inbox_stale_after_seconds: float,
    webhook_stale_after_seconds: float,
    crawl_run_stale_after_seconds: float,
    timeout_seconds: float,
    pilot_mode: bool = False,
    sole_allowed_tenant_id: str | None = None,
    webhook_claim_stale_after_seconds: float = DEFAULT_WEBHOOK_CLAIM_STALE_AFTER_SECONDS,
    max_scan_rows: int = MAX_SCAN_ROWS,
    now: datetime | None = None,
    cancel_handle: SnapshotCancellationHandle | None = None,
    _on_row_fetched: Callable[[tuple[str, ...], tuple[Any, ...]], None] | None = None,
    _before_final_query_hook: Callable[[], None] | None = None,
) -> ExecutorDrainHealthSnapshot:
    """Capture one atomic read-only executor drain-health snapshot under deadline.

    Never raises and never returns partial DB-derived data: any failure across
    connect, transaction setup, queries, or cleanup returns ``available=False``
    with a closed-vocabulary ``error_reason``.
    """

    resolved_now = _as_utc(now or datetime.now(UTC))
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        return ExecutorDrainHealthSnapshot(
            available=False,
            error_reason="unknown_error",
            collected_at=resolved_now,
        )
    deadline = time.monotonic() + float(timeout_seconds)
    cancel_event = cancel_handle.event if cancel_handle is not None else None

    try:
        if is_sqlite_url(database_url):
            uri = _extract_sqlite_ro_uri(database_url)
            remaining_ms = max(
                1, int(_remaining_seconds(deadline, cancel_event) * 1000)
            )
            conn = sqlite3.connect(
                uri,
                uri=True,
                timeout=max(0.05, min(float(timeout_seconds), 0.5)),
                isolation_level=None,
            )
            try:
                conn.set_progress_handler(
                    lambda: (
                        1
                        if (
                            time.monotonic() >= deadline
                            or (cancel_event is not None and cancel_event.is_set())
                        )
                        else 0
                    ),
                    1000,
                )
                conn.execute("PRAGMA query_only = ON")
                conn.execute(
                    f"PRAGMA busy_timeout = {min(remaining_ms, _MAX_LOCK_TIMEOUT_MS)}"
                )
                conn.execute("BEGIN")
                cursor = conn.cursor()
                runner = _QueryRunner(
                    cursor=cursor,
                    dialect="sqlite",
                    deadline=deadline,
                    cancel_event=cancel_event,
                    on_row_fetched=_on_row_fetched,
                )
                snapshot = _collect_with_runner(
                    runner,
                    now=resolved_now,
                    expected_discovery_agent_id=expected_discovery_agent_id,
                    discovery_stale_after_seconds=discovery_stale_after_seconds,
                    inbox_stale_after_seconds=inbox_stale_after_seconds,
                    webhook_stale_after_seconds=webhook_stale_after_seconds,
                    crawl_run_stale_after_seconds=crawl_run_stale_after_seconds,
                    webhook_claim_stale_after_seconds=webhook_claim_stale_after_seconds,
                    pilot_mode=pilot_mode,
                    sole_allowed_tenant_id=sole_allowed_tenant_id,
                    max_scan_rows=max_scan_rows,
                    _before_final_query_hook=_before_final_query_hook,
                )
                _remaining_seconds(deadline, cancel_event)
                return snapshot
            finally:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                try:
                    conn.set_progress_handler(None, 0)
                except Exception:
                    pass
                conn.close()
        else:
            remaining = _remaining_seconds(deadline, cancel_event)
            normalized_url = _normalize_psycopg_url(database_url)
            libpq_connect_timeout = max(2, int(math.ceil(remaining)))
            pg_conn = psycopg_connect(
                normalized_url,
                autocommit=False,
                connect_timeout=libpq_connect_timeout,
            )
            if cancel_handle is not None and not cancel_handle.attach_pg_connection(
                pg_conn
            ):
                try:
                    pg_conn.close()
                except Exception:
                    pass
                raise TimeoutError("collector cancelled during connect")
            try:
                _remaining_seconds(deadline, cancel_event)
                pg_conn.isolation_level = IsolationLevel.REPEATABLE_READ
                pg_conn.read_only = True
                with pg_conn.cursor() as cur:
                    runner = _QueryRunner(
                        cursor=cur,
                        dialect="postgresql",
                        deadline=deadline,
                        cancel_event=cancel_event,
                        on_row_fetched=_on_row_fetched,
                    )
                    snapshot = _collect_with_runner(
                        runner,
                        now=resolved_now,
                        expected_discovery_agent_id=expected_discovery_agent_id,
                        discovery_stale_after_seconds=discovery_stale_after_seconds,
                        inbox_stale_after_seconds=inbox_stale_after_seconds,
                        webhook_stale_after_seconds=webhook_stale_after_seconds,
                        crawl_run_stale_after_seconds=crawl_run_stale_after_seconds,
                        webhook_claim_stale_after_seconds=webhook_claim_stale_after_seconds,
                        pilot_mode=pilot_mode,
                        sole_allowed_tenant_id=sole_allowed_tenant_id,
                        max_scan_rows=max_scan_rows,
                        _before_final_query_hook=_before_final_query_hook,
                    )
                _remaining_seconds(deadline, cancel_event)
                return snapshot
            finally:
                if cancel_handle is not None:
                    cancel_handle.detach_pg_connection()
                try:
                    pg_conn.rollback()
                except Exception:
                    pass
                try:
                    pg_conn.close()
                except Exception:
                    pass
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return ExecutorDrainHealthSnapshot(
            available=False,
            error_reason=_classify_exception(exc),
            collected_at=resolved_now,
        )
