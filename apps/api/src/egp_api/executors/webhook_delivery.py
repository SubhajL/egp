"""Standalone webhook delivery executor."""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime
import logging
import os
import signal
import threading
from typing import Protocol

from egp_api.config import get_database_url
from egp_api.services.webhook_security_audit import WebhookSecurityAuditRecorder
from egp_db.connection import create_shared_engine
from egp_db.repositories.audit_repo import create_audit_repository
from egp_db.repositories.notification_repo import create_notification_repository
from egp_db.repositories.webhook_heartbeat_repo import (
    SAFE_WEBHOOK_PROCESSOR_ID_RE,
    create_webhook_heartbeat_repository,
)
from egp_notifications.webhook_delivery import (
    WebhookDeliveryBatchSummary,
    WebhookDeliveryProcessor,
)
from egp_shared_types.enums import WebhookExecutorDrainOutcome, WebhookExecutorStatus


logger = logging.getLogger(__name__)
DEFAULT_WEBHOOK_EXECUTOR_PROCESSOR_ID = "webhook-executor"


def get_webhook_executor_processor_id(override: str | None = None) -> str:
    """Return the configured processor_id for webhook-executor heartbeats."""

    raw = (
        override
        if override is not None
        else os.getenv(
            "EGP_WEBHOOK_EXECUTOR_PROCESSOR_ID",
            DEFAULT_WEBHOOK_EXECUTOR_PROCESSOR_ID,
        )
    )
    normalized = str(raw).strip()
    if not normalized:
        return DEFAULT_WEBHOOK_EXECUTOR_PROCESSOR_ID
    if not SAFE_WEBHOOK_PROCESSOR_ID_RE.fullmatch(normalized):
        raise RuntimeError(
            "EGP_WEBHOOK_EXECUTOR_PROCESSOR_ID must match ^[A-Za-z0-9._-]{1,128}$"
        )
    return normalized


class PendingWebhookProcessor(Protocol):
    def process_pending(self, *, limit: int | None = None) -> int: ...


class WebhookHeartbeatRecorder(Protocol):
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
    ) -> None: ...

    def count_pending_webhook_deliveries(
        self,
        *,
        statement_timeout_ms: int = 2000,
    ) -> int: ...


def build_webhook_delivery_processor(
    database_url: str | None = None,
) -> WebhookDeliveryProcessor:
    """Build a repository-backed webhook delivery processor for standalone execution."""

    resolved_database_url = get_database_url(database_url)
    shared_engine = create_shared_engine(resolved_database_url)
    repository = create_notification_repository(
        database_url=resolved_database_url,
        engine=shared_engine,
    )
    audit_repository = create_audit_repository(
        database_url=resolved_database_url,
        engine=shared_engine,
    )
    heartbeat_repository = create_webhook_heartbeat_repository(
        database_url=resolved_database_url,
        engine=shared_engine,
    )
    processor = WebhookDeliveryProcessor(
        repository=repository,
        security_audit_recorder=WebhookSecurityAuditRecorder(audit_repository),
    )
    processor.heartbeat_recorder = heartbeat_repository  # type: ignore[attr-defined]
    return processor


def _derive_batch_outcome(
    summary: WebhookDeliveryBatchSummary,
) -> WebhookExecutorDrainOutcome:
    if summary.failed > 0:
        return WebhookExecutorDrainOutcome.FAILED
    if summary.retried > 0:
        return WebhookExecutorDrainOutcome.RETRIED
    if summary.delivered > 0:
        return WebhookExecutorDrainOutcome.DELIVERED
    return WebhookExecutorDrainOutcome.IDLE


def _probe_backlog_fail_open(
    recorder: WebhookHeartbeatRecorder,
    *,
    resolved_logger: logging.Logger,
) -> int | None:
    try:
        return int(recorder.count_pending_webhook_deliveries())
    except Exception:  # noqa: BLE001 - telemetry must not break delivery
        resolved_logger.warning(
            "webhook executor: backlog probe failed",
            exc_info=True,
        )
        return None


def _emit_heartbeat_fail_open(
    *,
    recorder: WebhookHeartbeatRecorder | None,
    processor_id: str,
    status: WebhookExecutorStatus,
    last_outcome: WebhookExecutorDrainOutcome,
    last_success_at: datetime | None = None,
    last_error_at: datetime | None = None,
    resolved_logger: logging.Logger,
    publish_lock: threading.Lock | None = None,
    shutdown_flag: threading.Event | None = None,
    allow_after_shutdown: bool = False,
) -> None:
    if recorder is None:
        return
    backlog_depth = _probe_backlog_fail_open(recorder, resolved_logger=resolved_logger)

    def _write() -> None:
        if (
            not allow_after_shutdown
            and shutdown_flag is not None
            and shutdown_flag.is_set()
        ):
            return
        try:
            recorder.record_webhook_heartbeat(
                processor_id=processor_id,
                status=status.value,
                backlog_depth=backlog_depth,
                last_outcome=last_outcome.value,
                last_success_at=last_success_at,
                last_error_at=last_error_at,
                now=datetime.now(UTC),
            )
        except Exception:  # noqa: BLE001 - telemetry must not break delivery
            resolved_logger.warning(
                "webhook executor: heartbeat write failed",
                exc_info=True,
            )

    if publish_lock is not None:
        with publish_lock:
            _write()
    else:
        _write()


def _resolve_heartbeat_recorder(
    processor: PendingWebhookProcessor,
    heartbeat_recorder: WebhookHeartbeatRecorder | None,
) -> WebhookHeartbeatRecorder | None:
    if heartbeat_recorder is not None:
        return heartbeat_recorder
    attached = getattr(processor, "heartbeat_recorder", None)
    return attached if attached is not None else None


def run_webhook_delivery_once(
    *,
    processor: PendingWebhookProcessor,
    limit: int | None = None,
    heartbeat_recorder: WebhookHeartbeatRecorder | None = None,
    processor_id: str | None = None,
    logger: logging.Logger | None = None,
    terminal_status: WebhookExecutorStatus = WebhookExecutorStatus.RUNNING,
    _publish_lock: threading.Lock | None = None,
    _shutdown_flag: threading.Event | None = None,
) -> int:
    """Process one batch of queued webhook deliveries and record durable liveness."""

    resolved_logger = logger or globals()["logger"]
    recorder = _resolve_heartbeat_recorder(processor, heartbeat_recorder)
    resolved_processor_id = get_webhook_executor_processor_id(processor_id)

    try:
        process_with_summary = getattr(processor, "process_pending_with_summary", None)
        if callable(process_with_summary):
            summary = process_with_summary(limit=limit)
            processed_count = summary.processed_count
        else:
            processed_count = int(processor.process_pending(limit=limit))
            summary = WebhookDeliveryBatchSummary(
                claimed=processed_count,
                delivered=processed_count,
            )
    except BaseException:
        now = datetime.now(UTC)
        _emit_heartbeat_fail_open(
            recorder=recorder,
            processor_id=resolved_processor_id,
            status=WebhookExecutorStatus.ERROR,
            last_outcome=WebhookExecutorDrainOutcome.ERROR,
            last_error_at=now,
            resolved_logger=resolved_logger,
            publish_lock=_publish_lock,
            shutdown_flag=_shutdown_flag,
            allow_after_shutdown=True,
        )
        raise

    now = datetime.now(UTC)
    _emit_heartbeat_fail_open(
        recorder=recorder,
        processor_id=resolved_processor_id,
        status=terminal_status,
        last_outcome=_derive_batch_outcome(summary),
        last_success_at=now if summary.delivered > 0 else None,
        last_error_at=now if (summary.retried > 0 or summary.failed > 0) else None,
        resolved_logger=resolved_logger,
        publish_lock=_publish_lock,
        shutdown_flag=_shutdown_flag,
    )
    return processed_count


async def run_webhook_delivery_loop(
    *,
    processor: PendingWebhookProcessor,
    stop_event: asyncio.Event,
    poll_interval_seconds: float,
    logger: logging.Logger | None = None,
    heartbeat_recorder: WebhookHeartbeatRecorder | None = None,
    processor_id: str | None = None,
) -> None:
    """Process queued webhook deliveries until `stop_event` is set.

    Serializes final heartbeat publication against any in-flight worker thread
    so a cancelled or exiting loop can never emit ``stopping -> running``.
    """

    resolved_logger = logger or globals()["logger"]
    recorder = _resolve_heartbeat_recorder(processor, heartbeat_recorder)
    resolved_processor_id = get_webhook_executor_processor_id(processor_id)
    publish_lock = threading.Lock()
    shutdown_flag = threading.Event()
    in_flight_task: asyncio.Task[int] | None = None
    interrupted_by_error = False

    try:
        while not stop_event.is_set():
            in_flight_task = asyncio.create_task(
                asyncio.to_thread(
                    run_webhook_delivery_once,
                    processor=processor,
                    heartbeat_recorder=recorder,
                    processor_id=resolved_processor_id,
                    logger=resolved_logger,
                    terminal_status=WebhookExecutorStatus.RUNNING,
                    _publish_lock=publish_lock,
                    _shutdown_flag=shutdown_flag,
                )
            )
            try:
                await asyncio.shield(in_flight_task)
                in_flight_task = None
            except asyncio.CancelledError:
                raise
            except Exception:
                in_flight_task = None
                resolved_logger.warning(
                    "Failed to process pending webhook deliveries",
                    exc_info=True,
                )
            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=max(0.05, float(poll_interval_seconds)),
                )
            except TimeoutError:
                continue
    except BaseException as exc:
        if not isinstance(exc, asyncio.CancelledError):
            interrupted_by_error = True
        raise
    finally:
        # Let any in-flight batch settle BEFORE flipping shutdown_flag so it can
        # publish its real batch outcome timestamps or 'error' heartbeat. Only
        # lock out late 'running' writes if a second cancellation interrupts the
        # drain wait or once the in-flight batch has finished.
        if in_flight_task is not None:
            try:
                await in_flight_task
            except asyncio.CancelledError:
                with publish_lock:
                    shutdown_flag.set()
                await asyncio.to_thread(
                    _emit_heartbeat_fail_open,
                    recorder=recorder,
                    processor_id=resolved_processor_id,
                    status=WebhookExecutorStatus.STOPPING,
                    last_outcome=WebhookExecutorDrainOutcome.IDLE,
                    resolved_logger=resolved_logger,
                    publish_lock=publish_lock,
                    shutdown_flag=shutdown_flag,
                    allow_after_shutdown=True,
                )
                raise
            except Exception:
                interrupted_by_error = True
        with publish_lock:
            shutdown_flag.set()
        if not interrupted_by_error:
            await asyncio.to_thread(
                _emit_heartbeat_fail_open,
                recorder=recorder,
                processor_id=resolved_processor_id,
                status=WebhookExecutorStatus.STOPPING,
                last_outcome=WebhookExecutorDrainOutcome.IDLE,
                resolved_logger=resolved_logger,
                publish_lock=publish_lock,
                shutdown_flag=shutdown_flag,
                allow_after_shutdown=True,
            )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Drain queued e-GP webhook deliveries.")
    parser.add_argument(
        "--database-url",
        default=None,
        help="Database URL. Defaults to DATABASE_URL.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process one batch and exit instead of polling forever.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum deliveries to claim in --once mode.",
    )
    parser.add_argument(
        "--poll-interval-seconds",
        type=float,
        default=1.0,
        help="Polling interval for long-running mode.",
    )
    parser.add_argument(
        "--processor-id",
        default=None,
        help="Heartbeat processor_id override (defaults to EGP_WEBHOOK_EXECUTOR_PROCESSOR_ID).",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    processor_factory=build_webhook_delivery_processor,
    heartbeat_recorder: WebhookHeartbeatRecorder | None = None,
) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    processor = processor_factory(args.database_url)
    resolved_processor_id = get_webhook_executor_processor_id(args.processor_id)
    if args.once:
        processed = run_webhook_delivery_once(
            processor=processor,
            limit=args.limit,
            heartbeat_recorder=heartbeat_recorder,
            processor_id=resolved_processor_id,
            terminal_status=WebhookExecutorStatus.STOPPING,
        )
        logger.info("Processed %d pending webhook deliveries", processed)
        return 0

    try:
        asyncio.run(
            _run_forever(
                processor=processor,
                poll_interval_seconds=args.poll_interval_seconds,
                heartbeat_recorder=heartbeat_recorder,
                processor_id=resolved_processor_id,
            ),
        )
    except KeyboardInterrupt:
        logger.info("Webhook delivery executor stopped")
        return 130
    return 0


async def _run_forever(
    *,
    processor: PendingWebhookProcessor,
    poll_interval_seconds: float,
    heartbeat_recorder: WebhookHeartbeatRecorder | None = None,
    processor_id: str | None = None,
) -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass
    await run_webhook_delivery_loop(
        processor=processor,
        stop_event=stop_event,
        poll_interval_seconds=poll_interval_seconds,
        heartbeat_recorder=heartbeat_recorder,
        processor_id=processor_id,
    )


if __name__ == "__main__":
    raise SystemExit(main())
