"""Scrape-time Prometheus collector and topology contract for executor drain health."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
import inspect
import threading
import time
from typing import Any, Final, Literal

from prometheus_client.core import GaugeMetricFamily

from egp_db.repositories.executor_drain_health_repo import (
    DEFAULT_WEBHOOK_CLAIM_STALE_AFTER_SECONDS,
    MAX_SCAN_ROWS,
    ExecutorDrainHealthSnapshot,
    ExecutorHeartbeatFacts,
    ExecutorQueueFacts,
    SnapshotCancellationHandle,
    collect_executor_drain_health_snapshot,
)
from egp_observability.metrics import (
    DISCOVERY_INFLIGHT_RUNS,
    DISCOVERY_QUEUE_DEPTH,
)
from egp_shared_types.enums import CrawlerBlockerCode


ExpectedExecutorTopology = Literal[
    "supervised_legacy",
    "supervised_legacy_pilot",
    "container_local",
    "embedded_local",
]
ExecutorName = Literal["discovery_legacy", "crawler_agent_inbox", "webhook_delivery"]
DrainState = Literal[
    "healthy_idle",
    "draining",
    "stalled",
    "dead_idle",
    "wedged",
    "unknown",
]

EXECUTOR_NAMES: Final[tuple[ExecutorName, ...]] = (
    "discovery_legacy",
    "crawler_agent_inbox",
    "webhook_delivery",
)
DRAIN_STATES: Final[tuple[DrainState, ...]] = (
    "healthy_idle",
    "draining",
    "stalled",
    "dead_idle",
    "wedged",
    "unknown",
)
SCRAPE_ERROR_REASONS: Final[tuple[str, ...]] = (
    "db_unreachable",
    "query_timeout",
    "schema_error",
    "unknown_error",
)
NATIVE_DATABASE_STATUSES: Final[tuple[str, ...]] = (
    "connected",
    "unreachable",
    "unknown",
)
NATIVE_BLOCKER_CODES: Final[tuple[str, ...]] = (
    "none",
    *(code.value for code in CrawlerBlockerCode),
)
NATIVE_CIRCUIT_STATES: Final[tuple[str, ...]] = (
    "closed",
    "open",
    "half_open",
    "unknown",
)
NATIVE_PROFILE_STATUSES: Final[tuple[str, ...]] = (
    "ready",
    "busy",
    "warm_retry",
    "operator_action_required",
    "unknown",
)
DURABLE_RUN_ACTIVE_STATUSES: Final[tuple[str, ...]] = ("queued", "running")
DURABLE_RUN_OUTCOMES: Final[tuple[str, ...]] = ("succeeded", "partial", "failed")
COMPATIBILITY_GAUGE_NAMES: Final[tuple[str, ...]] = (
    DISCOVERY_QUEUE_DEPTH,
    DISCOVERY_INFLIGHT_RUNS,
)
DEFAULT_MAX_CONCURRENT_SCRAPES: Final[int] = 2
RESERVED_CONTAINER_AGENT_ID: Final[str] = "inbox-discovery-executor"
RESERVED_NATIVE_AGENT_ID: Final[str] = "primary-mac-crawler"


@dataclass(frozen=True, slots=True)
class ExecutorExpectation:
    executor: ExecutorName
    expected: bool
    topology_role: str


@dataclass(frozen=True, slots=True)
class ExecutorTopologyContract:
    topology_profile: ExpectedExecutorTopology
    expected_discovery_agent_id: str
    executors: dict[ExecutorName, ExecutorExpectation]

    def role_for(self, executor: ExecutorName) -> str:
        return self.executors[executor].topology_role


def resolve_executor_topology_contract(
    *,
    configured_profile: ExpectedExecutorTopology | None,
    background_runtime_mode: str,
    pilot_exposure_mode: str,
    expected_discovery_agent_id: str | None = None,
) -> ExecutorTopologyContract:
    """Resolve and symmetrically validate the expected executor topology contract."""

    profile: ExpectedExecutorTopology
    if configured_profile is None:
        if background_runtime_mode == "embedded":
            profile = "embedded_local"
        elif pilot_exposure_mode != "off":
            profile = "supervised_legacy_pilot"
        else:
            profile = "supervised_legacy"
    else:
        profile = configured_profile

    if background_runtime_mode == "embedded" and profile != "embedded_local":
        raise RuntimeError(
            f"EGP_EXPECTED_EXECUTOR_TOPOLOGY={profile!r} is incompatible with "
            "EGP_BACKGROUND_RUNTIME_MODE=embedded (expected 'embedded_local')"
        )
    if background_runtime_mode == "external" and profile == "embedded_local":
        raise RuntimeError(
            "EGP_EXPECTED_EXECUTOR_TOPOLOGY='embedded_local' is forbidden when "
            "EGP_BACKGROUND_RUNTIME_MODE=external"
        )
    if pilot_exposure_mode == "off" and profile == "supervised_legacy_pilot":
        raise RuntimeError(
            "EGP_EXPECTED_EXECUTOR_TOPOLOGY='supervised_legacy_pilot' requires "
            "EGP_PILOT_EXPOSURE_MODE != 'off'"
        )
    if pilot_exposure_mode != "off" and profile in {
        "supervised_legacy",
        "container_local",
    }:
        raise RuntimeError(
            f"EGP_EXPECTED_EXECUTOR_TOPOLOGY={profile!r} is incompatible with "
            f"EGP_PILOT_EXPOSURE_MODE={pilot_exposure_mode!r} "
            "(expected 'supervised_legacy_pilot')"
        )

    normalized_agent_id = (
        str(expected_discovery_agent_id).strip()
        if expected_discovery_agent_id is not None
        else ""
    )
    if not normalized_agent_id:
        normalized_agent_id = (
            RESERVED_CONTAINER_AGENT_ID
            if profile == "container_local"
            else RESERVED_NATIVE_AGENT_ID
        )
    else:
        if (
            profile in {"supervised_legacy", "supervised_legacy_pilot"}
            and normalized_agent_id == RESERVED_CONTAINER_AGENT_ID
        ):
            raise RuntimeError(
                f"EGP_CRAWLER_AGENT_ID={RESERVED_CONTAINER_AGENT_ID!r} is reserved for "
                "container_local and cannot be bound to a native_tunnel topology"
            )
        if (
            profile == "container_local"
            and normalized_agent_id == RESERVED_NATIVE_AGENT_ID
        ):
            raise RuntimeError(
                f"EGP_CRAWLER_AGENT_ID={RESERVED_NATIVE_AGENT_ID!r} is reserved for "
                "native_tunnel topologies and cannot be bound to container_local"
            )

    if profile == "supervised_legacy":
        executors: dict[ExecutorName, ExecutorExpectation] = {
            "discovery_legacy": ExecutorExpectation(
                executor="discovery_legacy",
                expected=True,
                topology_role="native_tunnel",
            ),
            "crawler_agent_inbox": ExecutorExpectation(
                executor="crawler_agent_inbox",
                expected=True,
                topology_role="compose_worker",
            ),
            "webhook_delivery": ExecutorExpectation(
                executor="webhook_delivery",
                expected=True,
                topology_role="compose_worker",
            ),
        }
    elif profile == "supervised_legacy_pilot":
        executors = {
            "discovery_legacy": ExecutorExpectation(
                executor="discovery_legacy",
                expected=True,
                topology_role="native_tunnel",
            ),
            "crawler_agent_inbox": ExecutorExpectation(
                executor="crawler_agent_inbox",
                expected=False,
                topology_role="disabled_in_pilot",
            ),
            "webhook_delivery": ExecutorExpectation(
                executor="webhook_delivery",
                expected=True,
                topology_role="compose_worker",
            ),
        }
    elif profile == "container_local":
        executors = {
            "discovery_legacy": ExecutorExpectation(
                executor="discovery_legacy",
                expected=True,
                topology_role="compose_worker",
            ),
            "crawler_agent_inbox": ExecutorExpectation(
                executor="crawler_agent_inbox",
                expected=True,
                topology_role="compose_worker",
            ),
            "webhook_delivery": ExecutorExpectation(
                executor="webhook_delivery",
                expected=True,
                topology_role="compose_worker",
            ),
        }
    else:
        executors = {
            "discovery_legacy": ExecutorExpectation(
                executor="discovery_legacy",
                expected=False,
                topology_role="embedded_local",
            ),
            "crawler_agent_inbox": ExecutorExpectation(
                executor="crawler_agent_inbox",
                expected=False,
                topology_role="embedded_local",
            ),
            "webhook_delivery": ExecutorExpectation(
                executor="webhook_delivery",
                expected=False,
                topology_role="embedded_local",
            ),
        }

    return ExecutorTopologyContract(
        topology_profile=profile,
        expected_discovery_agent_id=normalized_agent_id,
        executors=executors,
    )


def derive_executor_drain_state(
    *,
    available: bool,
    heartbeat: ExecutorHeartbeatFacts | None,
    queue: ExecutorQueueFacts | None,
    work_stall_after_seconds: float,
) -> DrainState:
    """Total-function precedence deriving one drain state for an executor."""

    if not available or heartbeat is None or queue is None:
        return "unknown"
    if queue.stale_leases > 0 or queue.terminalization_imbalance > 0:
        return "stalled" if heartbeat.usable else "wedged"
    if not heartbeat.present:
        return "unknown"
    if not heartbeat.usable:
        return "wedged" if queue.due > 0 else "dead_idle"
    if queue.due > 0 and queue.oldest_due_age_seconds > work_stall_after_seconds:
        return "stalled"
    if queue.due > 0 or queue.leased > 0:
        return "draining"
    return "healthy_idle"


def _loader_accepts_cancel_handle(loader: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(loader)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == "cancel_handle":
            return True
    return False


class ExecutorDrainHealthCollector:
    """App-scoped, concurrency-bounded Prometheus custom collector.

    Each accepted scrape acquires one slot from ``BoundedSemaphore`` and hands
    slot ownership to a daemon worker thread that runs the entire DB snapshot
    (connect + read-only transaction + queries + rollback + close). If the
    caller's end-to-end monotonic deadline expires before the worker finishes,
    the caller cancels the handle and returns ``query_timeout`` immediately,
    while the worker retains the semaphore slot until cleanup finishes —
    guaranteeing peak live DB work never exceeds ``max_concurrent_scrapes``.
    """

    def __init__(
        self,
        *,
        database_url: str,
        topology_contract: ExecutorTopologyContract,
        discovery_stale_after_seconds: float,
        inbox_stale_after_seconds: float,
        webhook_stale_after_seconds: float,
        work_stall_after_seconds: float,
        crawl_run_stale_after_seconds: float,
        timeout_seconds: float,
        pilot_mode: bool = False,
        sole_allowed_tenant_id: str | None = None,
        webhook_claim_stale_after_seconds: float = DEFAULT_WEBHOOK_CLAIM_STALE_AFTER_SECONDS,
        max_scan_rows: int = MAX_SCAN_ROWS,
        max_concurrent_scrapes: int = DEFAULT_MAX_CONCURRENT_SCRAPES,
        snapshot_loader: Callable[..., ExecutorDrainHealthSnapshot] = (
            collect_executor_drain_health_snapshot
        ),
        now_provider: Callable[[], datetime] | None = None,
    ) -> None:
        self._database_url = database_url
        self._topology = topology_contract
        self._discovery_stale_after_seconds = float(discovery_stale_after_seconds)
        self._inbox_stale_after_seconds = float(inbox_stale_after_seconds)
        self._webhook_stale_after_seconds = float(webhook_stale_after_seconds)
        self._work_stall_after_seconds = float(work_stall_after_seconds)
        self._crawl_run_stale_after_seconds = float(crawl_run_stale_after_seconds)
        self._timeout_seconds = float(timeout_seconds)
        self._pilot_mode = bool(pilot_mode)
        self._sole_allowed_tenant_id = sole_allowed_tenant_id
        self._webhook_claim_stale_after_seconds = float(webhook_claim_stale_after_seconds)
        self._max_scan_rows = min(MAX_SCAN_ROWS, max(1, int(max_scan_rows)))
        self._semaphore = threading.BoundedSemaphore(max(1, int(max_concurrent_scrapes)))
        self._snapshot_loader = snapshot_loader
        self._now_provider = now_provider

    @property
    def topology_contract(self) -> ExecutorTopologyContract:
        return self._topology

    def describe(self) -> list[Any]:
        """Side-effect-free descriptor hook (never opens DB connections)."""

        return []

    def _current_utc_now(self) -> datetime:
        if self._now_provider is not None:
            value = self._now_provider()
            return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        return datetime.now(UTC)

    def _capture_snapshot(self) -> tuple[ExecutorDrainHealthSnapshot, float]:
        started = time.monotonic()
        deadline = started + self._timeout_seconds
        acquired = self._semaphore.acquire(timeout=max(0.001, self._timeout_seconds))
        if not acquired:
            duration = max(0.0, time.monotonic() - started)
            return (
                ExecutorDrainHealthSnapshot(
                    available=False,
                    error_reason="query_timeout",
                    collected_at=self._current_utc_now(),
                ),
                duration,
            )

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self._semaphore.release()
            duration = max(0.0, time.monotonic() - started)
            return (
                ExecutorDrainHealthSnapshot(
                    available=False,
                    error_reason="query_timeout",
                    collected_at=self._current_utc_now(),
                ),
                duration,
            )

        cancel_handle = SnapshotCancellationHandle()
        done_event = threading.Event()
        result_holder: list[ExecutorDrainHealthSnapshot] = []
        loader = self._snapshot_loader
        loader_kwargs: dict[str, Any] = {
            "database_url": self._database_url,
            "expected_discovery_agent_id": self._topology.expected_discovery_agent_id,
            "discovery_stale_after_seconds": self._discovery_stale_after_seconds,
            "inbox_stale_after_seconds": self._inbox_stale_after_seconds,
            "webhook_stale_after_seconds": self._webhook_stale_after_seconds,
            "crawl_run_stale_after_seconds": self._crawl_run_stale_after_seconds,
            "timeout_seconds": remaining,
            "pilot_mode": self._pilot_mode,
            "sole_allowed_tenant_id": self._sole_allowed_tenant_id,
            "webhook_claim_stale_after_seconds": self._webhook_claim_stale_after_seconds,
            "max_scan_rows": min(MAX_SCAN_ROWS, max(1, int(self._max_scan_rows))),
            "now": self._now_provider() if self._now_provider is not None else None,
        }
        if _loader_accepts_cancel_handle(loader):
            loader_kwargs["cancel_handle"] = cancel_handle

        def _worker() -> None:
            try:
                snap = loader(**loader_kwargs)
                result_holder.append(snap)
            except BaseException as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    return
                result_holder.append(
                    ExecutorDrainHealthSnapshot(
                        available=False,
                        error_reason="unknown_error",
                        collected_at=self._current_utc_now(),
                    )
                )
            finally:
                done_event.set()
                self._semaphore.release()

        worker = threading.Thread(
            target=_worker,
            name="egp-drain-health-worker",
            daemon=True,
        )
        try:
            worker.start()
        except BaseException as exc:
            self._semaphore.release()
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            return (
                ExecutorDrainHealthSnapshot(
                    available=False,
                    error_reason="unknown_error",
                    collected_at=self._current_utc_now(),
                ),
                max(0.0, time.monotonic() - started),
            )

        wait_budget = max(0.0, deadline - time.monotonic())
        finished = done_event.wait(timeout=wait_budget)
        elapsed_after_wait = time.monotonic()

        if not finished or elapsed_after_wait > deadline or not result_holder:
            cancel_handle.cancel()
            duration = max(0.0, time.monotonic() - started)
            return (
                ExecutorDrainHealthSnapshot(
                    available=False,
                    error_reason="query_timeout",
                    collected_at=self._current_utc_now(),
                ),
                duration,
            )

        duration = max(0.0, elapsed_after_wait - started)
        return result_holder[0], duration

    def collect(self) -> Iterator[GaugeMetricFamily]:
        snapshot, duration_seconds = self._capture_snapshot()

        # 1. Collector meta-health & expected topology (always emitted)
        yield GaugeMetricFamily(
            "egp_executor_drain_health_unavailable",
            "1 when the scrape-time executor drain-health snapshot could not be read.",
            value=0.0 if snapshot.available else 1.0,
        )

        scrape_error = GaugeMetricFamily(
            "egp_executor_drain_health_scrape_error",
            "Closed-vocabulary scrape error reason for executor drain-health collection.",
            labels=["reason"],
        )
        for reason in SCRAPE_ERROR_REASONS:
            val = (
                1.0
                if (not snapshot.available and snapshot.error_reason == reason)
                else 0.0
            )
            scrape_error.add_metric([reason], val)
        yield scrape_error

        yield GaugeMetricFamily(
            "egp_executor_drain_health_scrape_duration_seconds",
            "Wall-clock duration of the scrape-time executor drain-health snapshot.",
            value=duration_seconds,
        )

        expected_gauge = GaugeMetricFamily(
            "egp_executor_expected",
            "1 when the executor is expected to run under the active topology contract.",
            labels=["executor", "topology_role", "topology_profile"],
        )
        for exec_name in EXECUTOR_NAMES:
            spec = self._topology.executors[exec_name]
            expected_gauge.add_metric(
                [exec_name, spec.topology_role, self._topology.topology_profile],
                1.0 if spec.expected else 0.0,
            )
        yield expected_gauge

        per_executor_data: dict[
            ExecutorName, tuple[ExecutorHeartbeatFacts | None, ExecutorQueueFacts | None]
        ] = {
            "discovery_legacy": (snapshot.discovery_heartbeat, snapshot.discovery_queue),
            "crawler_agent_inbox": (snapshot.inbox_heartbeat, snapshot.inbox_queue),
            "webhook_delivery": (snapshot.webhook_heartbeat, snapshot.webhook_queue),
        }

        drain_state_gauge = GaugeMetricFamily(
            "egp_executor_drain_state",
            "One-hot derived drain state per executor.",
            labels=["executor", "topology_role", "state"],
        )
        for exec_name in EXECUTOR_NAMES:
            role = self._topology.role_for(exec_name)
            hb, q = per_executor_data[exec_name]
            derived = derive_executor_drain_state(
                available=snapshot.available,
                heartbeat=hb,
                queue=q,
                work_stall_after_seconds=self._work_stall_after_seconds,
            )
            for state_name in DRAIN_STATES:
                drain_state_gauge.add_metric(
                    [exec_name, role, state_name],
                    1.0 if state_name == derived else 0.0,
                )
        yield drain_state_gauge

        # Fail-closed: on outage emit ZERO DB-derived numeric/compatibility samples.
        if (
            not snapshot.available
            or snapshot.discovery_heartbeat is None
            or snapshot.discovery_queue is None
            or snapshot.discovery_native is None
            or snapshot.inbox_heartbeat is None
            or snapshot.inbox_queue is None
            or snapshot.webhook_heartbeat is None
            or snapshot.webhook_queue is None
        ):
            return

        # 2. Per-executor durable heartbeat & queue gauges
        hb_present = GaugeMetricFamily(
            "egp_executor_heartbeat_present",
            "1 when a durable heartbeat row exists for this executor.",
            labels=["executor", "topology_role"],
        )
        hb_usable = GaugeMetricFamily(
            "egp_executor_heartbeat_usable",
            "1 when the executor heartbeat is fresh, not future-skewed, and running.",
            labels=["executor", "topology_role"],
        )
        hb_age = GaugeMetricFamily(
            "egp_executor_heartbeat_age_seconds",
            "Age in seconds of the selected durable heartbeat (omitted when absent).",
            labels=["executor", "topology_role"],
        )
        hb_stale = GaugeMetricFamily(
            "egp_executor_heartbeat_stale",
            "1 when the executor heartbeat is absent, aged, future-skewed, or not running.",
            labels=["executor", "topology_role"],
        )
        q_backlog = GaugeMetricFamily(
            "egp_executor_queue_backlog",
            "Bounded durable queue backlog per executor and state kind.",
            labels=["executor", "topology_role", "kind"],
        )
        q_truncated = GaugeMetricFamily(
            "egp_executor_queue_count_truncated",
            "1 when a bounded queue/imbalance query hit the hard candidate scan cap.",
            labels=["executor", "topology_role"],
        )
        q_oldest_due = GaugeMetricFamily(
            "egp_executor_oldest_due_work_age_seconds",
            "Age in seconds of the oldest due item (0 when no work is due).",
            labels=["executor", "topology_role"],
        )
        q_stale_leases = GaugeMetricFamily(
            "egp_executor_stale_leases",
            "Count of active queue rows with expired or missing leases.",
            labels=["executor", "topology_role"],
        )
        q_imbalance = GaugeMetricFamily(
            "egp_executor_terminalization_imbalance",
            "Count of durable queue/run/inbox terminalization invariant violations.",
            labels=["executor", "topology_role"],
        )
        q_last_success = GaugeMetricFamily(
            "egp_executor_last_success_timestamp_seconds",
            "Unix timestamp of the latest durable executor success (omitted if never observed).",
            labels=["executor", "topology_role"],
        )
        q_last_error = GaugeMetricFamily(
            "egp_executor_last_error_timestamp_seconds",
            "Unix timestamp of the latest durable executor error (omitted if never observed).",
            labels=["executor", "topology_role"],
        )

        for exec_name in EXECUTOR_NAMES:
            role = self._topology.role_for(exec_name)
            hb, q = per_executor_data[exec_name]
            assert hb is not None and q is not None
            hb_present.add_metric([exec_name, role], 1.0 if hb.present else 0.0)
            hb_usable.add_metric([exec_name, role], 1.0 if hb.usable else 0.0)
            if hb.present and hb.age_seconds is not None:
                hb_age.add_metric([exec_name, role], float(hb.age_seconds))
            hb_stale.add_metric([exec_name, role], 1.0 if hb.stale else 0.0)

            q_backlog.add_metric([exec_name, role, "total"], float(q.total))
            q_backlog.add_metric([exec_name, role, "due"], float(q.due))
            q_backlog.add_metric([exec_name, role, "leased"], float(q.leased))
            q_backlog.add_metric(
                [exec_name, role, "retry_scheduled"], float(q.retry_scheduled)
            )
            q_truncated.add_metric([exec_name, role], 1.0 if q.truncated else 0.0)
            q_oldest_due.add_metric([exec_name, role], float(q.oldest_due_age_seconds))
            q_stale_leases.add_metric([exec_name, role], float(q.stale_leases))
            q_imbalance.add_metric(
                [exec_name, role], float(q.terminalization_imbalance)
            )
            if q.last_success_at is not None:
                q_last_success.add_metric(
                    [exec_name, role], float(q.last_success_at.timestamp())
                )
            if q.last_error_at is not None:
                q_last_error.add_metric(
                    [exec_name, role], float(q.last_error_at.timestamp())
                )

        yield hb_present
        yield hb_usable
        if hb_age.samples:
            yield hb_age
        yield hb_stale
        yield q_backlog
        yield q_truncated
        yield q_oldest_due
        yield q_stale_leases
        yield q_imbalance
        if q_last_success.samples:
            yield q_last_success
        if q_last_error.samples:
            yield q_last_error

        # 3. Identity-bound native/tunnel discovery & correlated Track C durable runs
        disc_role = self._topology.role_for("discovery_legacy")
        native = snapshot.discovery_native

        native_db = GaugeMetricFamily(
            "egp_discovery_native_database_status",
            "One-hot database connectivity reported by the expected discovery agent.",
            labels=["executor", "topology_role", "status"],
        )
        for status_val in NATIVE_DATABASE_STATUSES:
            native_db.add_metric(
                ["discovery_legacy", disc_role, status_val],
                1.0 if native.database_status == status_val else 0.0,
            )
        yield native_db

        native_blocker = GaugeMetricFamily(
            "egp_discovery_native_blocker_active",
            "One-hot active blocker reported for the expected discovery agent.",
            labels=["executor", "topology_role", "blocker"],
        )
        for blocker_val in NATIVE_BLOCKER_CODES:
            native_blocker.add_metric(
                ["discovery_legacy", disc_role, blocker_val],
                1.0 if native.blocker_code == blocker_val else 0.0,
            )
        yield native_blocker

        native_circuit = GaugeMetricFamily(
            "egp_discovery_native_circuit_state",
            "One-hot e-GP circuit breaker state reported by the expected discovery agent.",
            labels=["executor", "topology_role", "state"],
        )
        for state_val in NATIVE_CIRCUIT_STATES:
            native_circuit.add_metric(
                ["discovery_legacy", disc_role, state_val],
                1.0 if native.circuit_state == state_val else 0.0,
            )
        yield native_circuit

        native_profile = GaugeMetricFamily(
            "egp_discovery_native_profile_status",
            "One-hot browser profile status reported by the expected discovery agent.",
            labels=["executor", "topology_role", "status"],
        )
        for status_val in NATIVE_PROFILE_STATUSES:
            native_profile.add_metric(
                ["discovery_legacy", disc_role, status_val],
                1.0 if native.profile_status == status_val else 0.0,
            )
        yield native_profile

        yield GaugeMetricFamily(
            "egp_discovery_unexpected_external_heartbeat_active",
            "1 when a fresh external discovery heartbeat exists for a non-expected agent_id.",
            value=1.0 if native.unexpected_external_heartbeat_active else 0.0,
        )

        active_runs = GaugeMetricFamily(
            "egp_discovery_durable_active_runs",
            "Active crawl_runs correlated to legacy discovery_jobs by status.",
            labels=["status"],
        )
        active_runs.add_metric(["queued"], float(native.durable_active_runs_queued))
        active_runs.add_metric(["running"], float(native.durable_active_runs_running))
        yield active_runs

        last_finished = GaugeMetricFamily(
            "egp_discovery_durable_last_run_finished_timestamp_seconds",
            "Unix timestamp of the latest finished legacy discovery run per outcome.",
            labels=["outcome"],
        )
        for outcome_val in DURABLE_RUN_OUTCOMES:
            ts = native.durable_last_run_finished_at.get(outcome_val)
            if ts is not None:
                last_finished.add_metric([outcome_val], float(ts.timestamp()))
        if last_finished.samples:
            yield last_finished

        if native.durable_last_run_activity_at is not None:
            yield GaugeMetricFamily(
                "egp_discovery_durable_last_run_activity_timestamp_seconds",
                "Unix timestamp of latest durable activity on a correlated legacy discovery run.",
                value=float(native.durable_last_run_activity_at.timestamp()),
            )

        recent_runs = GaugeMetricFamily(
            "egp_discovery_durable_runs_recent",
            "Correlated legacy discovery runs finished in the last hour by outcome.",
            labels=["outcome"],
        )
        for outcome_val in DURABLE_RUN_OUTCOMES:
            recent_runs.add_metric(
                [outcome_val],
                float(native.durable_runs_recent.get(outcome_val, 0)),
            )
        yield recent_runs

        # 4. Single authoritative producer for legacy compatibility gauges (H5)
        yield GaugeMetricFamily(
            DISCOVERY_QUEUE_DEPTH,
            "Pending discovery queue depth.",
            value=float(snapshot.discovery_queue.total),
        )
        yield GaugeMetricFamily(
            DISCOVERY_INFLIGHT_RUNS,
            "Discovery runs currently in flight.",
            value=float(
                native.durable_active_runs_queued + native.durable_active_runs_running
            ),
        )
