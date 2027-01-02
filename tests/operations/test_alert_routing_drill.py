"""Controlled end-to-end alert evaluation, inhibition, and delivery drill (PR-4B-L).

Wires the real FastAPI ``/metrics`` endpoint (protected by
``require_metrics_scrape_token`` and backed by the real
``ExecutorDrainHealthCollector`` over a seeded read-only SQLite database) into
real ``prom/prometheus:v3.11.3`` and ``prom/alertmanager:v0.31.1`` containers
delivering to a local fake HTTP webhook receiver over an ephemeral bridge
network.

Proves without sending any live external notifications (OP-3):
1. Unauthenticated ``/metrics`` requests are rejected with HTTP 401.
2. Under ``healthy_idle``, Prometheus loads all 22 canonical rules cleanly,
   evaluates them ``inactive``, and Alertmanager sends zero webhooks.
3. Simulating a stopped ``discovery_legacy`` executor with eligible due backlog
   fires ``EGPExecutorDeadWithBacklog`` (``firing``), suppresses redundant
   ``EGPExecutorWedged`` in Alertmanager (``status.state == "suppressed"`` with
   matching source fingerprint in ``inhibitedBy``), and delivers ``resolved``
   once ``healthy_idle`` is restored.
4. Removing the read-only SQLite database triggers the real ``db_unreachable``
   fail-closed path on ``/metrics`` (HTTP 200, ``unavailable == 1``), fires
   ``EGPExecutorDrainHealthUnavailable`` while keeping per-executor alerts
   ``inactive``, and delivers ``resolved`` once the database recovers.
5. Every delivered webhook payload and Alertmanager ``/api/v2/status`` response
   contains zero secret tokens, zero webhook path secrets, zero sentinel
   tenant/job/run UUIDs, and approved loopback external/generator URLs.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal, Sequence

import pytest
import uvicorn
import yaml

from egp_observability.metrics import reset_metrics_for_tests
from tests.support.app_factory import create_test_app

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMETHEUS_CONFIG = REPO_ROOT / "deploy" / "prometheus.yml"
CANONICAL_ALERTS = REPO_ROOT / "infrastructure" / "grafana" / "alerts.yml"
ALERTMANAGER_CONFIG = REPO_ROOT / "deploy" / "alertmanager.yml"

PROMETHEUS_IMAGE = "prom/prometheus:v3.11.3"
ALERTMANAGER_IMAGE = "prom/alertmanager:v0.31.1"
_ALLOWED_STARTUP_BOOT_ALERTS: frozenset[str] = frozenset(
    {"EGPExecutorDrainHealthMetricsMissing"}
)

_MONOTONIC_DURATION_MAP: dict[str, str] = {
    "1m": "2s",
    "2m": "4s",
    "3m": "5s",
    "5m": "6s",
    "10m": "7s",
    "15m": "8s",
}


@dataclass(frozen=True)
class _SentinelIds:
    tenant_id: str
    pending_job_id: str
    terminal_job_id: str
    run_id: str


@dataclass(frozen=True)
class _DrillConfigs:
    prometheus_yml: Path
    alerts_yml: Path
    alertmanager_yml: Path
    metrics_token_file: Path
    webhook_url_file: Path
    prom_data_dir: Path
    am_data_dir: Path


@dataclass
class _ReceivedWebhook:
    path: str
    payload: dict[str, Any]


def _docker_tests_required() -> bool:
    return (
        os.environ.get("CI", "").strip().lower() == "true"
        or os.environ.get("EGP_REQUIRE_OBSERVABILITY_DOCKER_TESTS", "").strip() == "1"
    )


def _require_docker_or_skip() -> None:
    if shutil.which("docker") is None:
        if _docker_tests_required():
            pytest.fail(
                "docker CLI is required when CI=true or "
                "EGP_REQUIRE_OBSERVABILITY_DOCKER_TESTS=1"
            )
        pytest.skip("docker CLI not available")
    info = subprocess.run(["docker", "info"], capture_output=True, text=True)
    if info.returncode != 0:
        if _docker_tests_required():
            pytest.fail(
                "docker daemon is required when CI=true or "
                f"EGP_REQUIRE_OBSERVABILITY_DOCKER_TESTS=1:\n{info.stderr}"
            )
        pytest.skip("docker daemon not running")


def _scale_duration_monotonic(raw: str) -> str:
    scaled = _MONOTONIC_DURATION_MAP.get(raw.strip())
    if scaled is None:
        raise ValueError(
            f"unexpected production rule duration {raw!r}; add monotonic mapping"
        )
    return scaled


def _fmt_sqlite_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")


def _seed_drill_sqlite_db(
    db_path: Path,
    *,
    state: Literal["healthy_idle", "dead_with_backlog"],
    sentinel_ids: _SentinelIds,
) -> None:
    """Atomically materialize a real SQLite database matching all 7 tables
    queried by ``ExecutorDrainHealthCollector``.
    """
    tmp_db = db_path.with_suffix(".sqlite3.tmp")
    if tmp_db.exists():
        tmp_db.unlink()

    now = datetime.now(UTC)
    fresh_ts = _fmt_sqlite_utc(now)
    stale_ts = _fmt_sqlite_utc(now - timedelta(minutes=10))
    finished_ts = _fmt_sqlite_utc(now - timedelta(minutes=5))
    due_ts = _fmt_sqlite_utc(now - timedelta(minutes=2))

    conn = sqlite3.connect(tmp_db)
    try:
        conn.executescript(
            """
            CREATE TABLE crawler_runtime_heartbeats (
                agent_id TEXT PRIMARY KEY,
                runtime_mode TEXT NOT NULL,
                watcher_status TEXT NOT NULL,
                database_status TEXT NOT NULL,
                blocker_code TEXT,
                profile_status TEXT NOT NULL,
                circuit_state TEXT NOT NULL,
                reported_at TEXT NOT NULL
            );
            CREATE TABLE discovery_jobs (
                id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                admitted_by_operator_id TEXT,
                next_attempt_at TEXT NOT NULL,
                claim_token TEXT,
                lease_expires_at TEXT,
                job_status TEXT NOT NULL,
                execution_backend TEXT NOT NULL,
                trigger_type TEXT NOT NULL,
                created_at TEXT NOT NULL,
                dispatched_at TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE crawl_runs (
                id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                discovery_job_id TEXT,
                status TEXT NOT NULL,
                last_activity_at TEXT NOT NULL,
                finished_at TEXT
            );
            CREATE TABLE crawler_agent_inbox_heartbeats (
                processor_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                last_outcome TEXT NOT NULL,
                reported_at TEXT NOT NULL
            );
            CREATE TABLE crawler_agent_results (
                id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                job_id TEXT NOT NULL,
                delivery_mode TEXT NOT NULL,
                inbox_status TEXT NOT NULL,
                next_attempt_at TEXT,
                processing_expires_at TEXT,
                applied_at TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE webhook_executor_heartbeats (
                processor_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                last_outcome TEXT NOT NULL,
                reported_at TEXT NOT NULL,
                last_success_at TEXT,
                last_error_at TEXT
            );
            CREATE TABLE webhook_deliveries (
                id TEXT PRIMARY KEY,
                delivery_status TEXT NOT NULL,
                next_attempt_at TEXT,
                processing_started_at TEXT,
                delivered_at TEXT,
                updated_at TEXT NOT NULL
            );
            """
        )

        # Inbox and webhook executors remain healthy_idle throughout.
        conn.execute(
            "INSERT INTO crawler_agent_inbox_heartbeats "
            "(processor_id, status, last_outcome, reported_at) VALUES (?, ?, ?, ?)",
            ("crawler-agent-inbox", "running", "idle", fresh_ts),
        )
        conn.execute(
            "INSERT INTO webhook_executor_heartbeats "
            "(processor_id, status, last_outcome, reported_at, last_success_at, last_error_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("webhook-executor", "running", "idle", fresh_ts, finished_ts, None),
        )

        # Terminal legacy job + sentinel crawl_run (proves sentinel UUIDs are in DB
        # without distorting due counts or triggering terminalization imbalance).
        conn.execute(
            "INSERT INTO discovery_jobs "
            "(id, tenant_id, admitted_by_operator_id, next_attempt_at, claim_token, "
            "lease_expires_at, job_status, execution_backend, trigger_type, created_at, "
            "dispatched_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                sentinel_ids.terminal_job_id,
                sentinel_ids.tenant_id,
                None,
                finished_ts,
                None,
                None,
                "dispatched",
                "legacy",
                "scheduled",
                finished_ts,
                finished_ts,
                finished_ts,
            ),
        )
        conn.execute(
            "INSERT INTO crawl_runs "
            "(id, tenant_id, discovery_job_id, status, last_activity_at, finished_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                sentinel_ids.run_id,
                sentinel_ids.tenant_id,
                sentinel_ids.terminal_job_id,
                "succeeded",
                finished_ts,
                finished_ts,
            ),
        )

        if state == "healthy_idle":
            conn.execute(
                "INSERT INTO crawler_runtime_heartbeats "
                "(agent_id, runtime_mode, watcher_status, database_status, blocker_code, "
                "profile_status, circuit_state, reported_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "primary-mac-crawler",
                    "external",
                    "running",
                    "connected",
                    None,
                    "ready",
                    "closed",
                    fresh_ts,
                ),
            )
        elif state == "dead_with_backlog":
            # Present stale running heartbeat (migration-033 valid) + eligible due
            # pending legacy job (no active run, no lease) -> usable=0, due=1,
            # wedged=1, imbalance=0.
            conn.execute(
                "INSERT INTO crawler_runtime_heartbeats "
                "(agent_id, runtime_mode, watcher_status, database_status, blocker_code, "
                "profile_status, circuit_state, reported_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "primary-mac-crawler",
                    "external",
                    "running",
                    "connected",
                    None,
                    "ready",
                    "closed",
                    stale_ts,
                ),
            )
            conn.execute(
                "INSERT INTO discovery_jobs "
                "(id, tenant_id, admitted_by_operator_id, next_attempt_at, claim_token, "
                "lease_expires_at, job_status, execution_backend, trigger_type, created_at, "
                "dispatched_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sentinel_ids.pending_job_id,
                    sentinel_ids.tenant_id,
                    None,
                    due_ts,
                    None,
                    None,
                    "pending",
                    "legacy",
                    "scheduled",
                    due_ts,
                    None,
                    due_ts,
                ),
            )
        conn.commit()
    finally:
        conn.close()

    os.replace(tmp_db, db_path)


def _build_drill_configs(
    tmp_path: Path,
    *,
    metrics_target: str,
    metrics_token: str,
    webhook_url: str,
) -> _DrillConfigs:
    """Derive accelerated drill configs verbatim from production YAML,
    changing only timing knobs and the local target address.
    """
    alerts_doc = yaml.safe_load(CANONICAL_ALERTS.read_text(encoding="utf-8"))
    for group in alerts_doc["groups"]:
        for rule in group["rules"]:
            if "for" in rule:
                rule["for"] = _scale_duration_monotonic(str(rule["for"]))

    am_doc = yaml.safe_load(ALERTMANAGER_CONFIG.read_text(encoding="utf-8"))
    am_doc["global"]["resolve_timeout"] = "5s"
    am_doc["route"]["group_wait"] = "1s"
    # Keep group_interval > group_wait (matching production 5m > 30s) so
    # Alertmanager's suppressed-group recheck does not phase-lock 1:1 with
    # Prometheus's 1s evaluation_interval during simultaneous recovery.
    am_doc["route"]["group_interval"] = "4s"
    am_doc["route"]["repeat_interval"] = "5m"

    prom_doc = yaml.safe_load(PROMETHEUS_CONFIG.read_text(encoding="utf-8"))
    prom_doc["global"]["scrape_interval"] = "1s"
    prom_doc["global"]["scrape_timeout"] = "1s"
    prom_doc["global"]["evaluation_interval"] = "1s"

    # Keep production metrics_path, authorization, alerting, rule_files, and
    # alertmanager scrape wiring intact; rewrite ONLY the egp_api target address
    # and pin instance="api:8000" so host.docker.internal:<port> never leaks.
    api_jobs = [j for j in prom_doc["scrape_configs"] if j.get("job_name") == "egp_api"]
    assert len(api_jobs) == 1
    api_jobs[0]["static_configs"][0]["targets"] = [metrics_target]
    api_jobs[0]["relabel_configs"] = [
        {
            "target_label": "instance",
            "replacement": "api:8000",
        }
    ]

    alerts_yml = tmp_path / "alerts.yml"
    alertmanager_yml = tmp_path / "alertmanager.yml"
    prometheus_yml = tmp_path / "prometheus.yml"
    metrics_token_file = tmp_path / "egp_metrics_token"
    webhook_url_file = tmp_path / "egp_alert_webhook_url"
    prom_data_dir = tmp_path / "prom_data"
    am_data_dir = tmp_path / "am_data"
    prom_data_dir.mkdir()
    am_data_dir.mkdir()

    alerts_yml.write_text(yaml.safe_dump(alerts_doc, sort_keys=False), encoding="utf-8")
    alertmanager_yml.write_text(
        yaml.safe_dump(am_doc, sort_keys=False), encoding="utf-8"
    )
    prometheus_yml.write_text(
        yaml.safe_dump(prom_doc, sort_keys=False), encoding="utf-8"
    )

    metrics_token_file.write_text(f"{metrics_token}\n", encoding="utf-8")
    metrics_token_file.chmod(0o600)
    webhook_url_file.write_text(f"{webhook_url}\n", encoding="utf-8")
    webhook_url_file.chmod(0o600)

    return _DrillConfigs(
        prometheus_yml=prometheus_yml,
        alerts_yml=alerts_yml,
        alertmanager_yml=alertmanager_yml,
        metrics_token_file=metrics_token_file,
        webhook_url_file=webhook_url_file,
        prom_data_dir=prom_data_dir,
        am_data_dir=am_data_dir,
    )


def _assert_sanitized_payload(
    payload: dict[str, Any],
    *,
    forbidden_strings: Sequence[str],
) -> None:
    serialized = json.dumps(payload)
    for forbidden in forbidden_strings:
        assert forbidden not in serialized, (
            f"alert payload leaked forbidden string {forbidden!r}"
        )

    assert payload.get("externalURL") == "http://127.0.0.1:9093", (
        f"unexpected externalURL: {payload.get('externalURL')!r}"
    )
    for alert in payload.get("alerts") or []:
        gen_url = str(alert.get("generatorURL", ""))
        assert gen_url.startswith("http://127.0.0.1:9090/"), (
            f"unexpected generatorURL: {gen_url!r}"
        )
        labels = alert.get("labels") or {}
        if "instance" in labels:
            assert labels["instance"] in {"api:8000", "alertmanager:9093"}, (
                f"unexpected instance label: {labels['instance']!r}"
            )


def _http_get_json(url: str, *, timeout: float = 3.0) -> Any:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _wait_for_startup_boot_drain(
    *,
    fetch_am_alerts: Any,
    received: list[_ReceivedWebhook],
    received_lock: threading.Lock,
    expected_webhook_path: str,
    forbidden_strings: Sequence[str],
    timeout_seconds: float = 15.0,
    quiet_window_seconds: float = 2.0,
    interval_seconds: float = 0.25,
) -> int:
    """Drain and validate any pre-first-scrape startup boot webhooks.

    Only ``EGPExecutorDrainHealthMetricsMissing`` (from Prometheus evaluating
    ``absent(...)`` before the first scrape of ``egp_api`` completes) is
    permitted during startup, and every firing delivery must have its matching
    resolved delivery before steady-state observation starts. Any unexpected
    alertname, missing alerts payload, unknown alert status, or forbidden
    secret/sentinel leak fails immediately.
    """
    deadline = time.monotonic() + timeout_seconds
    last_count = -1
    last_change_at = time.monotonic()
    firing_count = 0
    resolved_count = 0
    last_am_error: Exception | None = None

    while time.monotonic() < deadline:
        with received_lock:
            items = list(received)

        if len(items) != last_count:
            last_count = len(items)
            last_change_at = time.monotonic()

        firing_count = 0
        resolved_count = 0
        for item in items:
            assert item.path == expected_webhook_path, "unexpected startup webhook path"
            _assert_sanitized_payload(item.payload, forbidden_strings=forbidden_strings)
            alerts = item.payload.get("alerts") or []
            assert alerts, "received startup webhook with empty alerts list"
            for alert in alerts:
                alertname = alert.get("labels", {}).get("alertname")
                alert_status = alert.get("status")
                assert alertname in _ALLOWED_STARTUP_BOOT_ALERTS, (
                    f"unexpected alert fired during container startup: "
                    f"alertname={alertname!r}, status={alert_status!r}"
                )
                assert alert_status in {"firing", "resolved"}, (
                    f"unexpected startup alert status for {alertname!r}: "
                    f"{alert_status!r}"
                )
                if alert_status == "firing":
                    firing_count += 1
                else:
                    resolved_count += 1

        try:
            am_alerts = fetch_am_alerts()
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            last_am_error = exc
            last_change_at = time.monotonic()
            time.sleep(interval_seconds)
            continue

        for am_alert in am_alerts:
            am_alertname = am_alert.get("labels", {}).get("alertname")
            assert am_alertname in _ALLOWED_STARTUP_BOOT_ALERTS, (
                f"unexpected active alert in Alertmanager during container startup: "
                f"alertname={am_alertname!r}"
            )

        if am_alerts or resolved_count < firing_count:
            last_change_at = time.monotonic()
            time.sleep(interval_seconds)
            continue

        if (time.monotonic() - last_change_at) >= quiet_window_seconds:
            with received_lock:
                if len(received) == len(items):
                    return len(items)
            continue

        time.sleep(interval_seconds)

    detail = (
        f" (last Alertmanager error: {type(last_am_error).__name__}: {last_am_error})"
        if last_am_error
        else ""
    )
    raise AssertionError(
        f"timed out after {timeout_seconds}s waiting for startup boot webhooks to "
        f"drain (received={last_count}, firing={firing_count}, "
        f"resolved={resolved_count}){detail}"
    )


def _poll_until(
    predicate: Any,
    *,
    timeout_seconds: float,
    interval_seconds: float = 0.5,
    description: str,
) -> Any:
    deadline = time.monotonic() + timeout_seconds
    last_exc: Exception | None = None
    while time.monotonic() < deadline:
        try:
            result = predicate()
            if result:
                return result
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
        time.sleep(interval_seconds)
    detail = f" (last error: {type(last_exc).__name__}: {last_exc})" if last_exc else ""
    raise AssertionError(
        f"timed out after {timeout_seconds}s waiting for: {description}{detail}"
    )


def _free_loopback_port(bind_host: str) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((bind_host, 0))
        return int(sock.getsockname()[1])


def _start_fake_webhook_receiver(
    *,
    bind_host: str,
    expected_path: str,
) -> tuple[
    int, list[_ReceivedWebhook], threading.Lock, ThreadingHTTPServer, threading.Thread
]:
    received: list[_ReceivedWebhook] = []
    lock = threading.Lock()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Suppress access logs so secret webhook paths never hit stdout/stderr.
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            if self.path != expected_path:
                self.send_response(404)
                self.end_headers()
                return
            payload = json.loads(raw.decode("utf-8"))
            with lock:
                received.append(_ReceivedWebhook(path=self.path, payload=payload))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

    server = ThreadingHTTPServer((bind_host, 0), _Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return port, received, lock, server, thread


def _start_uvicorn_server(
    app: Any,
    *,
    bind_host: str,
) -> tuple[int, uvicorn.Server, threading.Thread]:
    port = _free_loopback_port(bind_host)
    config = uvicorn.Config(
        app,
        host=bind_host,
        port=port,
        log_level="error",
        access_log=False,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    _poll_until(
        lambda: server.started,
        timeout_seconds=10.0,
        interval_seconds=0.1,
        description="uvicorn metrics server startup",
    )
    return port, server, thread


def _create_ephemeral_bridge_network(name: str) -> None:
    created = subprocess.run(
        ["docker", "network", "create", "--driver", "bridge", name],
        capture_output=True,
        text=True,
    )
    assert created.returncode == 0, (
        f"docker network create failed:\nstdout={created.stdout}\nstderr={created.stderr}"
    )


def _inspect_bridge_gateway(name: str) -> str:
    inspected = subprocess.run(
        [
            "docker",
            "network",
            "inspect",
            name,
            "--format",
            "{{(index .IPAM.Config 0).Gateway}}",
        ],
        capture_output=True,
        text=True,
    )
    assert inspected.returncode == 0, (
        f"docker network inspect failed: {inspected.stderr}"
    )
    return inspected.stdout.strip()


def _container_published_port(container_name: str, container_port: str) -> int:
    res = subprocess.run(
        ["docker", "port", container_name, container_port],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"docker port {container_name} failed: {res.stderr}"
    first_line = res.stdout.strip().splitlines()[0]
    return int(first_line.rsplit(":", 1)[1])


def test_end_to_end_alert_routing_inhibition_and_db_unavailable_drill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_docker_or_skip()
    reset_metrics_for_tests()

    metrics_token = f"drill-metrics-{secrets.token_hex(16)}"
    secret_path_token = f"drill-wh-{secrets.token_hex(16)}"
    expected_webhook_path = f"/hooks/{secret_path_token}"
    sentinel_ids = _SentinelIds(
        tenant_id="11111111-2222-4333-8444-555555555555",
        pending_job_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        terminal_job_id="99999999-8888-4777-8666-555555555555",
        run_id="12345678-90ab-4cde-8f01-23456789abcd",
    )

    monkeypatch.setenv("EGP_METRICS_SCRAPE_TOKEN", metrics_token)
    monkeypatch.setenv("EGP_EXPECTED_EXECUTOR_TOPOLOGY", "supervised_legacy")
    monkeypatch.setenv("EGP_CRAWLER_AGENT_ID", "primary-mac-crawler")

    db_path = tmp_path / "drill_drain_health.sqlite3"
    _seed_drill_sqlite_db(db_path, state="healthy_idle", sentinel_ids=sentinel_ids)

    app = create_test_app(
        artifact_root=tmp_path / "artifacts",
        database_url=f"sqlite+pysqlite:///{db_path}",
        jwt_secret="test-jwt-secret-0123456789abcdef0123",
        payment_callback_secret="test-callback-secret",
        auth_required=True,
        background_runtime_mode="external",
        pilot_exposure_mode="off",
        expected_executor_topology="supervised_legacy",
        crawler_agent_id="primary-mac-crawler",
        bootstrap_schema=False,
    )

    run_suffix = secrets.token_hex(4)
    net_name = f"egp-drill-net-{run_suffix}"
    am_name = f"egp-drill-am-{run_suffix}"
    prom_name = f"egp-drill-prom-{run_suffix}"

    uvicorn_server: uvicorn.Server | None = None
    uvicorn_thread: threading.Thread | None = None
    webhook_server: ThreadingHTTPServer | None = None
    webhook_thread: threading.Thread | None = None
    network_created = False

    try:
        _create_ephemeral_bridge_network(net_name)
        network_created = True
        gateway_ip = _inspect_bridge_gateway(net_name)

        if sys.platform == "darwin":
            bind_host = "127.0.0.1"
            host_gateway_args: list[str] = []
        else:
            assert gateway_ip, "expected bridge gateway IP on Linux"
            bind_host = gateway_ip
            host_gateway_args = ["--add-host", f"host.docker.internal:{gateway_ip}"]

        api_port, uvicorn_server, uvicorn_thread = _start_uvicorn_server(
            app, bind_host=bind_host
        )
        wh_port, received, received_lock, webhook_server, webhook_thread = (
            _start_fake_webhook_receiver(
                bind_host=bind_host,
                expected_path=expected_webhook_path,
            )
        )

        # 1. Verify /metrics auth boundary directly before starting containers.
        unauth_req = urllib.request.Request(f"http://{bind_host}:{api_port}/metrics")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(unauth_req, timeout=3.0)
        assert exc_info.value.code == 401

        auth_req = urllib.request.Request(
            f"http://{bind_host}:{api_port}/metrics",
            headers={"Authorization": f"Bearer {metrics_token}"},
        )
        with urllib.request.urlopen(auth_req, timeout=3.0) as resp:
            assert resp.status == 200
            initial_metrics = resp.read().decode("utf-8")
        assert (
            'egp_executor_drain_state{executor="discovery_legacy",state="healthy_idle",topology_role="native_tunnel"} 1.0'
            in initial_metrics
        )
        assert "egp_executor_drain_health_unavailable 0.0" in initial_metrics

        configs = _build_drill_configs(
            tmp_path,
            metrics_target=f"host.docker.internal:{api_port}",
            metrics_token=metrics_token,
            webhook_url=f"http://host.docker.internal:{wh_port}{expected_webhook_path}",
        )
        user_flag = f"{os.getuid()}:{os.getgid()}"

        # 2. Start Alertmanager first so Prometheus discovers it immediately.
        am_start = subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                am_name,
                "--network",
                net_name,
                "--network-alias",
                "alertmanager",
                "--user",
                user_flag,
                "-p",
                "127.0.0.1:0:9093",
                *host_gateway_args,
                "-v",
                f"{configs.alertmanager_yml}:/etc/alertmanager/alertmanager.yml:ro",
                "-v",
                f"{configs.webhook_url_file}:/run/secrets/egp_alert_webhook_url:ro",
                "-v",
                f"{configs.am_data_dir}:/alertmanager",
                ALERTMANAGER_IMAGE,
                "--config.file=/etc/alertmanager/alertmanager.yml",
                "--storage.path=/alertmanager",
                "--cluster.listen-address=",
                "--web.external-url=http://127.0.0.1:9093",
            ],
            capture_output=True,
            text=True,
        )
        assert am_start.returncode == 0, f"alertmanager start failed: {am_start.stderr}"
        am_host_port = _container_published_port(am_name, "9093/tcp")

        _poll_until(
            lambda: (
                urllib.request.urlopen(
                    f"http://127.0.0.1:{am_host_port}/-/ready", timeout=2.0
                ).status
                == 200
            ),
            timeout_seconds=15.0,
            interval_seconds=0.3,
            description="alertmanager /-/ready",
        )

        # 3. Start Prometheus.
        prom_start = subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                prom_name,
                "--network",
                net_name,
                "--user",
                user_flag,
                "-p",
                "127.0.0.1:0:9090",
                *host_gateway_args,
                "-v",
                f"{configs.prometheus_yml}:/etc/prometheus/prometheus.yml:ro",
                "-v",
                f"{configs.alerts_yml}:/etc/prometheus/alerts.yml:ro",
                "-v",
                f"{configs.metrics_token_file}:/run/secrets/egp_metrics_token:ro",
                "-v",
                f"{configs.prom_data_dir}:/prometheus",
                PROMETHEUS_IMAGE,
                "--config.file=/etc/prometheus/prometheus.yml",
                "--storage.tsdb.path=/prometheus",
                "--web.external-url=http://127.0.0.1:9090",
            ],
            capture_output=True,
            text=True,
        )
        assert prom_start.returncode == 0, (
            f"prometheus start failed: {prom_start.stderr}"
        )
        prom_host_port = _container_published_port(prom_name, "9090/tcp")

        _poll_until(
            lambda: (
                urllib.request.urlopen(
                    f"http://127.0.0.1:{prom_host_port}/-/ready", timeout=2.0
                ).status
                == 200
            ),
            timeout_seconds=15.0,
            interval_seconds=0.3,
            description="prometheus /-/ready",
        )

        # Refresh healthy timestamps before awaiting readiness so slow container
        # image pulls cannot age out heartbeats during boot.
        _seed_drill_sqlite_db(db_path, state="healthy_idle", sentinel_ids=sentinel_ids)

        # Wait until both targets are UP, Alertmanager is active with zero active
        # alerts, and all 22 rules are healthy and inactive.
        def _stack_ready() -> bool:
            targets_resp = _http_get_json(
                f"http://127.0.0.1:{prom_host_port}/api/v1/targets"
            )
            active_targets = targets_resp["data"]["activeTargets"]
            up_jobs = {
                t["labels"]["job"] for t in active_targets if t.get("health") == "up"
            }
            if not {"egp_api", "alertmanager"}.issubset(up_jobs):
                return False

            am_resp = _http_get_json(
                f"http://127.0.0.1:{prom_host_port}/api/v1/alertmanagers"
            )
            if not am_resp["data"]["activeAlertmanagers"]:
                return False

            rules_resp = _http_get_json(
                f"http://127.0.0.1:{prom_host_port}/api/v1/rules"
            )
            all_rules = [
                rule
                for group in rules_resp["data"]["groups"]
                for rule in group["rules"]
            ]
            if len(all_rules) != 22:
                return False
            if not all(
                r.get("health") == "ok"
                and r.get("lastEvaluation")
                and r.get("state") == "inactive"
                for r in all_rules
            ):
                return False

            am_alerts = _http_get_json(f"http://127.0.0.1:{am_host_port}/api/v2/alerts")
            return am_alerts == []

        _poll_until(
            _stack_ready,
            timeout_seconds=30.0,
            interval_seconds=0.5,
            description=(
                "prometheus targets UP, alertmanager discovered with zero active "
                "alerts, and all 22 rules evaluated inactive"
            ),
        )

        forbidden_strings = (
            metrics_token,
            secret_path_token,
            sentinel_ids.tenant_id,
            sentinel_ids.pending_job_id,
            sentinel_ids.terminal_job_id,
            sentinel_ids.run_id,
            "host.docker.internal",
        )

        # Drain any startup-only EGPExecutorDrainHealthMetricsMissing firing/resolved
        # webhooks from pre-first-scrape Prometheus boot before step 4 begins; fail
        # immediately if any unexpected alert fired during startup.
        steady_state_start_idx = _wait_for_startup_boot_drain(
            fetch_am_alerts=lambda: _http_get_json(
                f"http://127.0.0.1:{am_host_port}/api/v2/alerts"
            ),
            received=received,
            received_lock=received_lock,
            expected_webhook_path=expected_webhook_path,
            forbidden_strings=forbidden_strings,
        )

        # 4. Refresh healthy timestamps after container startup settles, then wait
        # past the longest scaled `for` window (8s) and confirm all 22 rules stay
        # inactive with zero webhooks arriving during the healthy_idle window.
        _seed_drill_sqlite_db(db_path, state="healthy_idle", sentinel_ids=sentinel_ids)
        time.sleep(8.5)
        rules_resp = _http_get_json(f"http://127.0.0.1:{prom_host_port}/api/v1/rules")
        non_inactive = [
            (r["name"], r["state"])
            for g in rules_resp["data"]["groups"]
            for r in g["rules"]
            if r.get("state") != "inactive"
        ]
        assert non_inactive == [], (
            f"expected all rules inactive in healthy_idle, got {non_inactive}"
        )
        with received_lock:
            steady_state_webhooks = list(received[steady_state_start_idx:])
        assert steady_state_webhooks == [], (
            f"expected zero webhooks in healthy_idle, got {len(steady_state_webhooks)}: "
            f"{[(w.payload.get('status'), [a.get('labels', {}).get('alertname') for a in (w.payload.get('alerts') or [])]) for w in steady_state_webhooks]}"
        )

        # Verify Alertmanager /api/v2/status discloses zero forbidden tokens/sentinels.
        am_status_blob = json.dumps(
            _http_get_json(f"http://127.0.0.1:{am_host_port}/api/v2/status")
        )
        for forbidden in forbidden_strings:
            assert forbidden not in am_status_blob, (
                f"Alertmanager /api/v2/status leaked forbidden string {forbidden!r}"
            )

        # 5. Incident A (T6): stop discovery_legacy with eligible due backlog.
        _seed_drill_sqlite_db(
            db_path, state="dead_with_backlog", sentinel_ids=sentinel_ids
        )

        # Confirm exact collector metrics directly before awaiting Alertmanager delivery.
        with urllib.request.urlopen(auth_req, timeout=3.0) as resp:
            incident_metrics = resp.read().decode("utf-8")
        assert (
            'egp_executor_heartbeat_usable{executor="discovery_legacy",topology_role="native_tunnel"} 0.0'
            in incident_metrics
        )
        assert (
            'egp_executor_queue_backlog{executor="discovery_legacy",kind="due",topology_role="native_tunnel"} 1.0'
            in incident_metrics
        )
        assert (
            'egp_executor_drain_state{executor="discovery_legacy",state="wedged",topology_role="native_tunnel"} 1.0'
            in incident_metrics
        )
        assert (
            'egp_executor_terminalization_imbalance{executor="discovery_legacy",topology_role="native_tunnel"} 0.0'
            in incident_metrics
        )

        def _find_webhook(alertname: str, status: str) -> dict[str, Any] | None:
            with received_lock:
                for item in received[steady_state_start_idx:]:
                    if item.payload.get("status") != status:
                        continue
                    alerts = item.payload.get("alerts") or []
                    if any(
                        a.get("labels", {}).get("alertname") == alertname
                        and a.get("status") == status
                        for a in alerts
                    ):
                        return item.payload
            return None

        dead_firing_payload = _poll_until(
            lambda: _find_webhook("EGPExecutorDeadWithBacklog", "firing"),
            timeout_seconds=25.0,
            interval_seconds=0.5,
            description="EGPExecutorDeadWithBacklog firing webhook",
        )
        _assert_sanitized_payload(
            dead_firing_payload, forbidden_strings=forbidden_strings
        )

        # Wait for EGPExecutorWedged (for: 4s) to reach Alertmanager and confirm
        # inhibition #3 suppresses it with DeadWithBacklog's fingerprint.
        def _wedged_suppressed() -> bool:
            am_alerts = _http_get_json(f"http://127.0.0.1:{am_host_port}/api/v2/alerts")
            dead_fps = [
                a["fingerprint"]
                for a in am_alerts
                if a.get("labels", {}).get("alertname") == "EGPExecutorDeadWithBacklog"
                and a.get("status", {}).get("state") == "active"
            ]
            if not dead_fps:
                return False
            for a in am_alerts:
                if a.get("labels", {}).get("alertname") == "EGPExecutorWedged":
                    st = a.get("status") or {}
                    if st.get("state") == "suppressed" and dead_fps[0] in (
                        st.get("inhibitedBy") or []
                    ):
                        return True
            return False

        _poll_until(
            _wedged_suppressed,
            timeout_seconds=20.0,
            interval_seconds=0.5,
            description="EGPExecutorWedged suppressed by EGPExecutorDeadWithBacklog in Alertmanager",
        )

        # Wait past group_wait (1s) while DeadWithBacklog is still active so
        # Alertmanager genuinely evaluates and suppresses Wedged's first flush
        # before simultaneous recovery begins (well before the 4s group_interval).
        time.sleep(1.5)

        # Verify suppressed EGPExecutorWedged was never delivered to webhook receiver.
        assert _find_webhook("EGPExecutorWedged", "firing") is None

        # Restore healthy_idle and prove resolved notification arrives cleanly.
        _seed_drill_sqlite_db(db_path, state="healthy_idle", sentinel_ids=sentinel_ids)
        dead_resolved_payload = _poll_until(
            lambda: _find_webhook("EGPExecutorDeadWithBacklog", "resolved"),
            timeout_seconds=25.0,
            interval_seconds=0.5,
            description="EGPExecutorDeadWithBacklog resolved webhook",
        )
        _assert_sanitized_payload(
            dead_resolved_payload, forbidden_strings=forbidden_strings
        )

        # 6. Incident B (T7): genuinely remove SQLite DB -> real db_unreachable path.
        db_path.unlink()
        with urllib.request.urlopen(auth_req, timeout=3.0) as resp:
            assert resp.status == 200
            outage_metrics = resp.read().decode("utf-8")
        assert "egp_executor_drain_health_unavailable 1.0" in outage_metrics
        assert (
            'egp_executor_drain_health_scrape_error{reason="db_unreachable"} 1.0'
            in outage_metrics
        )
        assert "egp_executor_heartbeat_usable{" not in outage_metrics

        unavail_firing_payload = _poll_until(
            lambda: _find_webhook("EGPExecutorDrainHealthUnavailable", "firing"),
            timeout_seconds=25.0,
            interval_seconds=0.5,
            description="EGPExecutorDrainHealthUnavailable firing webhook",
        )
        _assert_sanitized_payload(
            unavail_firing_payload, forbidden_strings=forbidden_strings
        )

        # Per-executor and discovery rules must stay inactive during DB outage (fail-closed).
        rules_during_outage = _http_get_json(
            f"http://127.0.0.1:{prom_host_port}/api/v1/rules"
        )
        per_exec_active = [
            r["name"]
            for g in rules_during_outage["data"]["groups"]
            if g["name"] in {"egp-executor-drain-health", "egp-discovery-native-tunnel"}
            for r in g["rules"]
            if r.get("state") != "inactive"
        ]
        assert per_exec_active == [], (
            f"per-executor/discovery rules must stay inactive during DB outage, got {per_exec_active}"
        )

        # Restore DB and prove EGPExecutorDrainHealthUnavailable resolves cleanly.
        _seed_drill_sqlite_db(db_path, state="healthy_idle", sentinel_ids=sentinel_ids)
        unavail_resolved_payload = _poll_until(
            lambda: _find_webhook("EGPExecutorDrainHealthUnavailable", "resolved"),
            timeout_seconds=25.0,
            interval_seconds=0.5,
            description="EGPExecutorDrainHealthUnavailable resolved webhook",
        )
        _assert_sanitized_payload(
            unavail_resolved_payload, forbidden_strings=forbidden_strings
        )

        # Sanitize EVERY captured webhook payload (including any startup boot drain)
        # and verify at least 4 post-boot incident webhooks arrived without Wedged leaking.
        with received_lock:
            all_received = list(received)
        assert len(all_received) - steady_state_start_idx >= 4
        for item in all_received:
            assert item.path == expected_webhook_path
            _assert_sanitized_payload(item.payload, forbidden_strings=forbidden_strings)
            for alert in item.payload.get("alerts") or []:
                assert (
                    alert.get("labels", {}).get("alertname") != "EGPExecutorWedged"
                ), (
                    "suppressed EGPExecutorWedged must never be delivered to webhook receiver"
                )
    finally:
        for container in (prom_name, am_name):
            subprocess.run(
                ["docker", "rm", "-f", container],
                capture_output=True,
                text=True,
            )
        if network_created:
            subprocess.run(
                ["docker", "network", "rm", net_name],
                capture_output=True,
                text=True,
            )
        if uvicorn_server is not None:
            uvicorn_server.should_exit = True
        if uvicorn_thread is not None:
            uvicorn_thread.join(timeout=5.0)
        if webhook_server is not None:
            webhook_server.shutdown()
            webhook_server.server_close()
        if webhook_thread is not None:
            webhook_thread.join(timeout=5.0)
        reset_metrics_for_tests()


def _make_sample_webhook(
    *,
    path: str,
    alertname: str,
    status: str,
    extra_annotation: str = "",
) -> _ReceivedWebhook:
    return _ReceivedWebhook(
        path=path,
        payload={
            "status": status,
            "externalURL": "http://127.0.0.1:9093",
            "alerts": [
                {
                    "status": status,
                    "labels": {
                        "alertname": alertname,
                        "job": "egp_api",
                        "severity": "critical",
                    },
                    "annotations": {"summary": extra_annotation or alertname},
                    "generatorURL": "http://127.0.0.1:9090/graph?g0.expr=absent",
                }
            ],
        },
    )


def test_startup_boot_drain_accepts_clean_boot_and_resolved_metrics_missing() -> None:
    lock = threading.Lock()
    path = "/hooks/unit-secret-token"
    forbidden = ("unit-secret-token", "host.docker.internal")

    # Clean boot: zero webhooks -> settles at index 0.
    assert (
        _wait_for_startup_boot_drain(
            fetch_am_alerts=lambda: [],
            received=[],
            received_lock=lock,
            expected_webhook_path=path,
            forbidden_strings=forbidden,
            timeout_seconds=2.0,
            quiet_window_seconds=0.1,
            interval_seconds=0.02,
        )
        == 0
    )

    # Pre-first-scrape boot race: EGPExecutorDrainHealthMetricsMissing fired and
    # its matching resolved webhook arrives asynchronously during drain.
    received = [
        _make_sample_webhook(
            path=path,
            alertname="EGPExecutorDrainHealthMetricsMissing",
            status="firing",
        )
    ]

    def _deliver_resolved() -> None:
        time.sleep(0.08)
        with lock:
            received.append(
                _make_sample_webhook(
                    path=path,
                    alertname="EGPExecutorDrainHealthMetricsMissing",
                    status="resolved",
                )
            )

    deliverer = threading.Thread(target=_deliver_resolved, daemon=True)
    deliverer.start()
    try:
        settled_idx = _wait_for_startup_boot_drain(
            fetch_am_alerts=lambda: [],
            received=received,
            received_lock=lock,
            expected_webhook_path=path,
            forbidden_strings=forbidden,
            timeout_seconds=2.0,
            quiet_window_seconds=0.1,
            interval_seconds=0.02,
        )
        assert settled_idx == 2
    finally:
        deliverer.join(timeout=2.0)


def test_startup_boot_drain_fails_loudly_on_unexpected_or_unresolved_boot_alerts() -> (
    None
):
    lock = threading.Lock()
    path = "/hooks/unit-secret-token"
    forbidden = ("unit-secret-token", "host.docker.internal")

    # Unexpected alert webhook during boot fails immediately.
    with pytest.raises(
        AssertionError, match="unexpected alert fired during container startup"
    ):
        _wait_for_startup_boot_drain(
            fetch_am_alerts=lambda: [],
            received=[
                _make_sample_webhook(
                    path=path,
                    alertname="EGPExecutorDeadWithBacklog",
                    status="firing",
                )
            ],
            received_lock=lock,
            expected_webhook_path=path,
            forbidden_strings=forbidden,
            timeout_seconds=2.0,
            quiet_window_seconds=0.05,
            interval_seconds=0.02,
        )

    # Unexpected active alert in Alertmanager during boot fails immediately.
    with pytest.raises(
        AssertionError,
        match="unexpected active alert in Alertmanager during container startup",
    ):
        _wait_for_startup_boot_drain(
            fetch_am_alerts=lambda: [
                {"labels": {"alertname": "EGPExecutorDrainHealthUnavailable"}}
            ],
            received=[],
            received_lock=lock,
            expected_webhook_path=path,
            forbidden_strings=forbidden,
            timeout_seconds=2.0,
            quiet_window_seconds=0.05,
            interval_seconds=0.02,
        )

    # Forbidden secret/host leak in startup webhook fails immediately.
    with pytest.raises(AssertionError, match="leaked forbidden string"):
        _wait_for_startup_boot_drain(
            fetch_am_alerts=lambda: [],
            received=[
                _make_sample_webhook(
                    path=path,
                    alertname="EGPExecutorDrainHealthMetricsMissing",
                    status="firing",
                    extra_annotation="leaked host.docker.internal",
                )
            ],
            received_lock=lock,
            expected_webhook_path=path,
            forbidden_strings=forbidden,
            timeout_seconds=2.0,
            quiet_window_seconds=0.05,
            interval_seconds=0.02,
        )

    # Unresolved EGPExecutorDrainHealthMetricsMissing fails on timeout.
    with pytest.raises(
        AssertionError, match="waiting for startup boot webhooks to drain"
    ):
        _wait_for_startup_boot_drain(
            fetch_am_alerts=lambda: [],
            received=[
                _make_sample_webhook(
                    path=path,
                    alertname="EGPExecutorDrainHealthMetricsMissing",
                    status="firing",
                )
            ],
            received_lock=lock,
            expected_webhook_path=path,
            forbidden_strings=forbidden,
            timeout_seconds=0.15,
            quiet_window_seconds=0.05,
            interval_seconds=0.02,
        )
