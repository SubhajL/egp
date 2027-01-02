from __future__ import annotations

import asyncio
import threading

import pytest

from egp_api.bootstrap import background
from egp_api.executors import webhook_delivery


class RecordingProcessor:
    def __init__(self, *, stop_event: asyncio.Event | None = None) -> None:
        self.stop_event = stop_event
        self.limits: list[int | None] = []
        self.thread_ids: list[int] = []

    def process_pending(self, *, limit: int | None = None) -> int:
        self.limits.append(limit)
        self.thread_ids.append(threading.get_ident())
        if self.stop_event is not None:
            self.stop_event.set()
        return 7


def test_run_webhook_delivery_once_passes_limit() -> None:
    processor = RecordingProcessor()

    processed = webhook_delivery.run_webhook_delivery_once(processor=processor, limit=3)

    assert processed == 7
    assert processor.limits == [3]


@pytest.mark.asyncio
async def test_run_webhook_delivery_loop_processes_until_stop_event() -> None:
    stop_event = asyncio.Event()
    processor = RecordingProcessor(stop_event=stop_event)

    event_loop_thread_id = threading.get_ident()
    await webhook_delivery.run_webhook_delivery_loop(
        processor=processor,
        stop_event=stop_event,
        poll_interval_seconds=0.01,
    )

    assert processor.limits == [None]
    assert processor.thread_ids[0] != event_loop_thread_id


def test_main_once_builds_processor_from_database_url() -> None:
    built_urls: list[str] = []
    processor = RecordingProcessor()

    def processor_factory(database_url: str):
        built_urls.append(database_url)
        return processor

    exit_code = webhook_delivery.main(
        [
            "--database-url",
            "sqlite+pysqlite:///webhook-executor.sqlite3",
            "--once",
            "--limit",
            "4",
        ],
        processor_factory=processor_factory,
    )

    assert exit_code == 0
    assert built_urls == ["sqlite+pysqlite:///webhook-executor.sqlite3"]
    assert processor.limits == [4]


def test_background_lifespan_uses_standalone_webhook_executor_loop() -> None:
    assert (
        background.run_webhook_delivery_loop
        is webhook_delivery.run_webhook_delivery_loop
    )


class _RecordingHeartbeatRecorder:
    def __init__(self, *, backlog: int = 0, fail_backlog: bool = False) -> None:
        self.backlog = backlog
        self.fail_backlog = fail_backlog
        self.records: list[dict[str, object]] = []

    def count_pending_webhook_deliveries(
        self, *, statement_timeout_ms: int = 2000
    ) -> int:
        if self.fail_backlog:
            raise RuntimeError("backlog probe failed")
        return self.backlog

    def record_webhook_heartbeat(
        self,
        *,
        processor_id: str,
        status: str,
        backlog_depth: int | None,
        last_outcome: str,
        last_success_at=None,
        last_error_at=None,
        now=None,
        statement_timeout_ms: int = 2000,
    ) -> None:
        self.records.append(
            {
                "processor_id": processor_id,
                "status": status,
                "backlog_depth": backlog_depth,
                "last_outcome": last_outcome,
                "last_success_at": last_success_at,
                "last_error_at": last_error_at,
            }
        )


def test_webhook_executor_records_mixed_error_and_null_backlog_heartbeats() -> None:
    from egp_notifications.webhook_delivery import WebhookDeliveryBatchSummary

    class _MixedProcessor:
        def process_pending(self, *, limit: int | None = None) -> int:
            return 2

        def process_pending_with_summary(
            self, *, limit: int | None = None
        ) -> WebhookDeliveryBatchSummary:
            return WebhookDeliveryBatchSummary(
                claimed=3, delivered=1, retried=1, failed=1
            )

    recorder = _RecordingHeartbeatRecorder(backlog=4)
    processed = webhook_delivery.run_webhook_delivery_once(
        processor=_MixedProcessor(),
        heartbeat_recorder=recorder,
        processor_id="wh-proc-a",
    )
    assert processed == 3
    assert len(recorder.records) == 1
    rec = recorder.records[0]
    assert rec["processor_id"] == "wh-proc-a"
    assert rec["status"] == "running"
    assert rec["backlog_depth"] == 4
    assert rec["last_outcome"] == "failed"
    assert rec["last_success_at"] is not None
    assert rec["last_error_at"] is not None

    # Failing backlog probe records backlog_depth=None (never fabricates 0).
    failing_probe = _RecordingHeartbeatRecorder(fail_backlog=True)

    class _IdleProcessor:
        def process_pending(self, *, limit: int | None = None) -> int:
            return 0

        def process_pending_with_summary(
            self, *, limit: int | None = None
        ) -> WebhookDeliveryBatchSummary:
            return WebhookDeliveryBatchSummary()

    assert (
        webhook_delivery.run_webhook_delivery_once(
            processor=_IdleProcessor(),
            heartbeat_recorder=failing_probe,
        )
        == 0
    )
    assert failing_probe.records[0]["backlog_depth"] is None
    assert failing_probe.records[0]["last_outcome"] == "idle"
    assert failing_probe.records[0]["last_success_at"] is None
    assert failing_probe.records[0]["last_error_at"] is None

    # Unhandled exception writes status='error', last_outcome='error', last_error_at
    class _ExplodingProcessor:
        def process_pending(self, *, limit: int | None = None) -> int:
            raise RuntimeError("boom")

        def process_pending_with_summary(self, *, limit: int | None = None):
            raise RuntimeError("boom")

    err_recorder = _RecordingHeartbeatRecorder(backlog=2)
    with pytest.raises(RuntimeError, match="boom"):
        webhook_delivery.run_webhook_delivery_once(
            processor=_ExplodingProcessor(),
            heartbeat_recorder=err_recorder,
            processor_id="wh-proc-err",
        )
    assert err_recorder.records[0]["status"] == "error"
    assert err_recorder.records[0]["last_outcome"] == "error"
    assert err_recorder.records[0]["last_error_at"] is not None


@pytest.mark.asyncio
async def test_webhook_executor_loop_writes_stopping_heartbeat_on_clean_exit() -> None:
    stop_event = asyncio.Event()
    processor = RecordingProcessor(stop_event=stop_event)
    recorder = _RecordingHeartbeatRecorder(backlog=0)

    await webhook_delivery.run_webhook_delivery_loop(
        processor=processor,
        stop_event=stop_event,
        poll_interval_seconds=0.01,
        heartbeat_recorder=recorder,
        processor_id="wh-loop-1",
    )

    assert len(recorder.records) == 2
    assert recorder.records[0]["status"] == "running"
    assert recorder.records[0]["last_outcome"] == "delivered"
    assert recorder.records[1]["status"] == "stopping"
    assert recorder.records[1]["processor_id"] == "wh-loop-1"


@pytest.mark.asyncio
async def test_webhook_executor_loop_cancellation_never_writes_running_after_stopping() -> (
    None
):
    started = threading.Event()
    release = threading.Event()

    class _BlockingProcessor:
        def process_pending(self, *, limit: int | None = None) -> int:
            started.set()
            release.wait(timeout=3.0)
            return 1

    stop_event = asyncio.Event()
    recorder = _RecordingHeartbeatRecorder(backlog=0)
    task = asyncio.create_task(
        webhook_delivery.run_webhook_delivery_loop(
            processor=_BlockingProcessor(),
            stop_event=stop_event,
            poll_interval_seconds=0.05,
            heartbeat_recorder=recorder,
            processor_id="wh-cancel-1",
        )
    )
    await asyncio.to_thread(started.wait, 2.0)
    task.cancel()
    await asyncio.sleep(0.05)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert recorder.records, "expected terminal heartbeat"
    assert recorder.records[-1]["status"] == "stopping"
    statuses = [r["status"] for r in recorder.records]
    assert "running" not in statuses[statuses.index("stopping") :]


def test_webhook_executor_processor_id_rejects_invalid_grammar_at_startup() -> None:
    with pytest.raises(RuntimeError, match="EGP_WEBHOOK_EXECUTOR_PROCESSOR_ID"):
        webhook_delivery.get_webhook_executor_processor_id("https://bad.example/hook")
    assert webhook_delivery.get_webhook_executor_processor_id("webhook-1.prod_a") == (
        "webhook-1.prod_a"
    )


@pytest.mark.asyncio
async def test_webhook_executor_cancellation_preserves_inflight_error_and_batch_timestamps() -> (
    None
):
    from egp_notifications.webhook_delivery import WebhookDeliveryBatchSummary

    # Case A: cancelled while in-flight batch raises -> final heartbeat MUST be 'error'
    # (never stale 'running' from an earlier iteration).
    started_err = threading.Event()
    release_err = threading.Event()
    err_calls = 0

    class _RaiseOnSecondProcessor:
        def process_pending(self, *, limit: int | None = None) -> int:
            return 0

        def process_pending_with_summary(
            self, *, limit: int | None = None
        ) -> WebhookDeliveryBatchSummary:
            nonlocal err_calls
            err_calls += 1
            if err_calls == 1:
                return WebhookDeliveryBatchSummary()
            started_err.set()
            release_err.wait(timeout=3.0)
            raise RuntimeError("boom during shutdown")

    err_recorder = _RecordingHeartbeatRecorder(backlog=1)
    task_a = asyncio.create_task(
        webhook_delivery.run_webhook_delivery_loop(
            processor=_RaiseOnSecondProcessor(),
            stop_event=asyncio.Event(),
            poll_interval_seconds=0.01,
            heartbeat_recorder=err_recorder,
            processor_id="wh-cancel-err",
        )
    )
    await asyncio.to_thread(started_err.wait, 2.0)
    task_a.cancel()
    await asyncio.sleep(0.03)
    release_err.set()
    with pytest.raises(asyncio.CancelledError):
        await task_a
    assert err_recorder.records[-1]["status"] == "error"
    assert err_recorder.records[-1]["last_outcome"] == "error"
    assert err_recorder.records[-1]["last_error_at"] is not None

    # Case B: cancelled while in-flight mixed batch finishes -> publishes batch
    # timestamps (last_success_at + last_error_at) BEFORE final 'stopping'.
    started_mix = threading.Event()
    release_mix = threading.Event()

    class _MixedBlockingProcessor:
        def process_pending(self, *, limit: int | None = None) -> int:
            return 2

        def process_pending_with_summary(
            self, *, limit: int | None = None
        ) -> WebhookDeliveryBatchSummary:
            started_mix.set()
            release_mix.wait(timeout=3.0)
            return WebhookDeliveryBatchSummary(
                claimed=2, delivered=1, retried=1, failed=0
            )

    mix_recorder = _RecordingHeartbeatRecorder(backlog=0)
    task_b = asyncio.create_task(
        webhook_delivery.run_webhook_delivery_loop(
            processor=_MixedBlockingProcessor(),
            stop_event=asyncio.Event(),
            poll_interval_seconds=0.05,
            heartbeat_recorder=mix_recorder,
            processor_id="wh-cancel-mix",
        )
    )
    await asyncio.to_thread(started_mix.wait, 2.0)
    task_b.cancel()
    await asyncio.sleep(0.03)
    release_mix.set()
    with pytest.raises(asyncio.CancelledError):
        await task_b
    assert len(mix_recorder.records) == 2
    assert mix_recorder.records[0]["last_success_at"] is not None
    assert mix_recorder.records[0]["last_error_at"] is not None
    assert mix_recorder.records[-1]["status"] == "stopping"
