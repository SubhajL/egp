"""Executable TDD RED -> GREEN suite for PR-4A-L scrape-time executor drain health (#154)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import math
from pathlib import Path
import threading
import time
from uuid import uuid4

from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families
from psycopg import connect
from psycopg.errors import CheckViolation
import pytest

from egp_api.config import (
    get_crawl_run_stale_after_seconds,
    get_metrics_collector_timeout_seconds,
    get_metrics_scrape_token,
)
from egp_api.executors import webhook_delivery as webhook_executor_mod
from egp_api.services.executor_drain_health import (
    ExecutorDrainHealthCollector,
    resolve_executor_topology_contract,
)
from egp_db.dev_postgres import TempPostgresCluster, require_postgres_target
from egp_db.migration_runner import apply_migrations
from egp_db.repositories import executor_drain_health_repo as drain_repo_mod
from egp_db.repositories.executor_drain_health_repo import (
    MAX_SCAN_ROWS,
    SQL_DISCOVERY_ACTIVE_RUNS_AGGREGATE,
    SQL_DISCOVERY_LAST_DISPATCHED_AT,
    SQL_DISCOVERY_LAST_FAILED_AT,
    SQL_DISCOVERY_LAST_RUN_ACTIVITY,
    SQL_DISCOVERY_LAST_RUN_FINISHED_BY_STATUS,
    SQL_DISCOVERY_PENDING_AGGREGATE,
    SQL_INBOX_IMBALANCE_AGGREGATE,
    SQL_INBOX_QUEUED_AGGREGATE,
    SQL_WEBHOOK_IMBALANCE_AGGREGATE,
    SQL_WEBHOOK_PENDING_AGGREGATE,
    collect_executor_drain_health_snapshot,
)
from egp_db.repositories.webhook_heartbeat_repo import (
    create_webhook_heartbeat_repository,
)
from egp_db.tenant_integrity_audit import audit_tenant_integrity, check_catalog_drift
from egp_observability.metrics import (
    render_prometheus_metrics,
    reset_metrics_for_tests,
)
from tests.support.app_factory import create_test_app
from tests.support.jwt_factory import mint_machine_jwt

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = REPO_ROOT / "packages/db/src/migrations"
METRICS_TOKEN = "test-metrics-scrape-token-0123456789abcdef"

FORBIDDEN_LABEL_KEYS = frozenset(
    {
        "tenant_id",
        "user_id",
        "job_id",
        "run_id",
        "project_id",
        "profile_id",
        "processor_id",
        "agent_id",
        "subscription_id",
        "storage_key",
        "object_key",
        "url",
        "error",
        "exception",
    }
)


def _parse_samples(exposition: str) -> list[tuple[str, dict[str, str], float]]:
    samples: list[tuple[str, dict[str, str], float]] = []
    for family in text_string_to_metric_families(exposition):
        for sample in family.samples:
            assert math.isfinite(float(sample.value)), (
                f"Non-finite metric sample: {sample.name}{sample.labels}={sample.value}"
            )
            samples.append((sample.name, dict(sample.labels), float(sample.value)))
    return samples


def _sample_value(
    samples: list[tuple[str, dict[str, str], float]],
    name: str,
    labels: dict[str, str] | None = None,
) -> float | None:
    expected_labels = labels or {}
    for sample_name, sample_labels, value in samples:
        if sample_name == name and sample_labels == expected_labels:
            return value
    return None


def _assert_one_hot(
    samples: list[tuple[str, dict[str, str], float]],
    metric_name: str,
    *,
    fixed_labels: dict[str, str],
    one_hot_key: str,
    expected_value: str,
) -> None:
    matched = [
        (lbls[one_hot_key], val)
        for name, lbls, val in samples
        if name == metric_name
        and all(lbls.get(k) == v for k, v in fixed_labels.items())
    ]
    assert matched, f"No samples found for {metric_name} matching {fixed_labels}"
    actives = [k for k, v in matched if v == 1.0]
    assert actives == [expected_value], (
        f"Expected {metric_name} {fixed_labels} {one_hot_key}={expected_value}, got {matched}"
    )


def _send_raw_asgi_request(
    app,
    *,
    method: str = "GET",
    path: str = "/metrics",
    raw_headers: list[tuple[bytes, bytes]] | None = None,
) -> tuple[int, dict[str, str]]:
    """Invoke an ASGI app directly with raw header bytes (e.g. non-ASCII / NBSP)."""

    captured_status = 0
    captured_headers: dict[str, str] = {}

    async def _receive() -> dict[str, object]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(message: dict[str, object]) -> None:
        nonlocal captured_status
        if message["type"] == "http.response.start":
            captured_status = int(message["status"])  # type: ignore[arg-type]
            for k, v in message.get("headers", []):  # type: ignore[union-attr]
                captured_headers[k.decode("latin-1").lower()] = v.decode("latin-1")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "headers": raw_headers or [],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    asyncio.run(app(scope, _receive, _send))
    return captured_status, captured_headers


@pytest.fixture(scope="module")
def pg15_cluster() -> Iterator[TempPostgresCluster]:
    if require_postgres_target() is None:
        pytest.skip("PostgreSQL 15 binaries not available")
    with TempPostgresCluster() as cluster:
        yield cluster


@pytest.fixture
def migrated_pg_url(pg15_cluster: TempPostgresCluster) -> Iterator[str]:
    db_name = f"drain_health_{uuid4().hex[:12]}"
    pg15_cluster.create_database(db_name)
    url = pg15_cluster.database_url(db_name)
    apply_migrations(database_url=url, migrations_dir=MIGRATIONS_DIR)
    try:
        yield url
    finally:
        pg15_cluster.drop_database(db_name)


def _seed_tenant_and_profile(
    database_url: str,
    *,
    execution_backend: str = "legacy",
) -> tuple[str, str]:
    tenant_id = str(uuid4())
    profile_id = str(uuid4())
    with connect(database_url) as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO tenants (id, name, slug, plan_code) VALUES (%s, %s, %s, 'pro')",
            (tenant_id, "Drain Health Tenant", f"drain-{tenant_id[:8]}"),
        )
        cur.execute(
            "INSERT INTO crawl_profiles (id, tenant_id, name, profile_type, execution_backend) "
            "VALUES (%s, %s, %s, 'tor', %s)",
            (profile_id, tenant_id, "Drain Profile", execution_backend),
        )
        conn.commit()
    return tenant_id, profile_id


# ---------------------------------------------------------------------------
# B-T1: /metrics access control, strict ASCII Bearer, CORS isolation, pilot mode
# ---------------------------------------------------------------------------


def test_bt1_metrics_requires_scrape_token_and_caddy_denies_metrics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_metrics_for_tests()
    monkeypatch.delenv("EGP_METRICS_SCRAPE_TOKEN", raising=False)

    # Config guards: reject CHANGE_ME, non-ASCII, commas, and non-finite floats
    with pytest.raises(RuntimeError, match="CHANGE_ME"):
        get_metrics_scrape_token("CHANGE_ME_METRICS_SCRAPE_TOKEN")
    with pytest.raises(RuntimeError, match="printable ASCII"):
        get_metrics_scrape_token("bad-\xe9-token")
    with pytest.raises(RuntimeError, match="printable ASCII"):
        get_metrics_scrape_token("bad,comma,token")
    with pytest.raises(RuntimeError, match="finite"):
        get_metrics_collector_timeout_seconds("nan")
    with pytest.raises(RuntimeError, match="finite"):
        get_crawl_run_stale_after_seconds("inf")
    with pytest.raises(RuntimeError, match="between 0.1 and 10.0"):
        get_metrics_collector_timeout_seconds("0.01")

    # 1. Unconfigured -> 503 with Cache-Control: no-store and zero CORS headers
    unconfigured_app = create_test_app(
        artifact_root=tmp_path / "unconfigured",
        database_url=f"sqlite+pysqlite:///{tmp_path / 'bt1_unconf.sqlite3'}",
        jwt_secret="test-jwt-secret-0123456789abcdef0123",
        payment_callback_secret="test-callback-secret",
        auth_required=True,
        web_allowed_origins=["https://app.example.com"],
    )
    collector_calls = 0

    def _boom_loader(**kwargs: object) -> object:
        nonlocal collector_calls
        collector_calls += 1
        raise AssertionError("Collector must never run on denied /metrics requests")

    unconfigured_app.state.executor_drain_health_collector._snapshot_loader = (
        _boom_loader
    )
    unconf_client = TestClient(unconfigured_app)
    r503 = unconf_client.get("/metrics", headers={"Origin": "https://app.example.com"})
    assert r503.status_code == 503
    assert r503.headers.get("cache-control") == "no-store"
    assert "access-control-allow-origin" not in r503.headers
    assert collector_calls == 0

    # 2. Configured app: 401/403/404/405, raw ASGI non-ASCII/NBSP/unsafe paths,
    #    zero CORS, zero DB/collector calls, and 200 GET/HEAD in pilot mode
    pilot_tenant = str(uuid4())
    app = create_test_app(
        artifact_root=tmp_path / "configured",
        database_url=f"sqlite+pysqlite:///{tmp_path / 'bt1_conf.sqlite3'}",
        jwt_secret="test-jwt-secret-0123456789abcdef0123",
        payment_callback_secret="test-callback-secret",
        auth_required=True,
        metrics_scrape_token=METRICS_TOKEN,
        web_allowed_origins=["https://app.example.com"],
        pilot_exposure_mode="shared_operator_only",
        pilot_allowed_tenant_ids=[pilot_tenant],
    )
    orig_loader = app.state.executor_drain_health_collector._snapshot_loader

    def _counting_loader(**kwargs: object):
        nonlocal collector_calls
        collector_calls += 1
        return orig_loader(**kwargs)

    app.state.executor_drain_health_collector._snapshot_loader = _counting_loader
    client = TestClient(app)

    # Missing header -> 401
    r401_missing = client.get("/metrics", headers={"Origin": "https://app.example.com"})
    assert r401_missing.status_code == 401
    assert r401_missing.headers.get("cache-control") == "no-store"
    assert "access-control-allow-origin" not in r401_missing.headers

    # Non-Bearer / comma-folded / duplicated -> 401
    assert (
        client.get("/metrics", headers={"Authorization": "Basic abc"}).status_code
        == 401
    )
    assert (
        client.get(
            "/metrics",
            headers={"Authorization": f"Bearer {METRICS_TOKEN}, Bearer other"},
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/metrics",
            headers=[
                ("Authorization", f"Bearer {METRICS_TOKEN}"),
                ("Authorization", "Bearer second"),
            ],
        ).status_code
        == 401
    )

    # Raw ASGI non-ASCII Bearer & NBSP/tab separators -> 401 (NEVER HTTP 500!)
    for raw_auth in (
        b"Bearer caf\xe9",
        b"Bearer\xa0" + METRICS_TOKEN.encode("ascii"),
        b"Bearer\t" + METRICS_TOKEN.encode("ascii"),
        b"Bearer  " + METRICS_TOKEN.encode("ascii"),
    ):
        st, hdrs = _send_raw_asgi_request(
            app,
            path="/metrics",
            raw_headers=[
                (b"authorization", raw_auth),
                (b"origin", b"https://app.example.com"),
            ],
        )
        assert st == 401, f"Expected 401 for {raw_auth!r}, got {st}"
        assert hdrs.get("cache-control") == "no-store"
        assert "access-control-allow-origin" not in hdrs

    # Raw ASGI /./metrics -> 404
    st_dot, hdrs_dot = _send_raw_asgi_request(
        app,
        path="/./metrics",
        raw_headers=[(b"authorization", f"Bearer {METRICS_TOKEN}".encode("ascii"))],
    )
    assert st_dot == 404
    assert "access-control-allow-origin" not in hdrs_dot

    # Wrong token & valid customer JWT -> 403
    assert (
        client.get(
            "/metrics", headers={"Authorization": "Bearer wrong-token"}
        ).status_code
        == 403
    )
    customer_jwt = mint_machine_jwt(
        secret="test-jwt-secret-0123456789abcdef0123",
        tenant_id=pilot_tenant,
        subject=str(uuid4()),
        role="owner",
    )
    assert (
        client.get(
            "/metrics", headers={"Authorization": f"Bearer {customer_jwt}"}
        ).status_code
        == 403
    )

    # OPTIONS and POST -> 405 with Allow: GET, HEAD and zero CORS
    r_opt = client.options("/metrics", headers={"Origin": "https://app.example.com"})
    assert r_opt.status_code == 405
    assert r_opt.headers.get("allow") == "GET, HEAD"
    assert r_opt.headers.get("cache-control") == "no-store"
    assert "access-control-allow-origin" not in r_opt.headers
    assert (
        client.post(
            "/metrics", headers={"Authorization": f"Bearer {METRICS_TOKEN}"}
        ).status_code
        == 405
    )

    # Trailing slash / subpaths / double-slash -> 404 with zero CORS
    for bad_path in (
        "/metrics/",
        "/metrics/sub",
        "http://testserver//metrics",
    ):
        r404 = client.get(
            bad_path,
            headers={
                "Authorization": f"Bearer {METRICS_TOKEN}",
                "Origin": "https://app.example.com",
            },
        )
        assert r404.status_code == 404, (
            f"{bad_path} expected 404 got {r404.status_code}"
        )
        assert "access-control-allow-origin" not in r404.headers

    # Zero collector invocations on all denials above
    assert collector_calls == 0

    # Valid Bearer works on GET and HEAD even in shared_operator_only pilot mode
    r200 = client.get(
        "/metrics",
        headers={
            "Authorization": f"Bearer {METRICS_TOKEN}",
            "Origin": "https://app.example.com",
        },
    )
    assert r200.status_code == 200
    assert r200.headers.get("cache-control") == "no-store"
    assert "access-control-allow-origin" not in r200.headers
    assert collector_calls == 1

    r_head = client.head(
        "/metrics",
        headers={"Authorization": f"Bearer {METRICS_TOKEN}"},
    )
    assert r_head.status_code == 200
    assert r_head.headers.get("cache-control") == "no-store"
    assert r_head.content == b""

    caddyfile = (REPO_ROOT / "deploy/caddy/Caddyfile").read_text(encoding="utf-8")
    assert "@blocked_metrics path /metrics /metrics/*" in caddyfile
    assert "respond @blocked_metrics 403" in caddyfile


# ---------------------------------------------------------------------------
# B-T2: Scrape-time drain state transitions + fresh native error diagnostics
# ---------------------------------------------------------------------------


def test_bt2_scrape_time_drain_state_transitions_and_fresh_native_error(
    tmp_path: Path,
    migrated_pg_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_metrics_for_tests()
    monkeypatch.setenv("EGP_METRICS_SCRAPE_TOKEN", METRICS_TOKEN)
    monkeypatch.setenv("EGP_EXPECTED_EXECUTOR_TOPOLOGY", "supervised_legacy")
    monkeypatch.setenv("EGP_CRAWLER_AGENT_ID", "primary-mac-crawler")
    monkeypatch.setenv("EGP_EXECUTOR_WORK_STALL_AFTER_SECONDS", "60")
    now = datetime.now(UTC)

    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO crawler_runtime_heartbeats "
            "(agent_id, runtime_mode, watcher_status, database_status, profile_status, "
            "circuit_state, reported_at, updated_at) "
            "VALUES ('primary-mac-crawler', 'external', 'running', 'connected', 'ready', "
            "'closed', %s, %s)",
            (now, now),
        )
        cur.execute(
            "INSERT INTO crawler_agent_inbox_heartbeats "
            "(processor_id, status, backlog_depth, last_outcome, reported_at, updated_at) "
            "VALUES ('crawler-agent-inbox', 'running', 0, 'idle', %s, %s)",
            (now, now),
        )
        cur.execute(
            "INSERT INTO webhook_executor_heartbeats "
            "(processor_id, status, backlog_depth, last_outcome, reported_at, updated_at) "
            "VALUES ('webhook-executor', 'running', 0, 'idle', %s, %s)",
            (now, now),
        )
        conn.commit()

    client = TestClient(
        create_test_app(
            artifact_root=tmp_path,
            database_url=migrated_pg_url,
            jwt_secret="test-jwt-secret-0123456789abcdef0123",
            payment_callback_secret="test-callback-secret",
            auth_required=True,
            background_runtime_mode="external",
        )
    )
    headers = {"Authorization": f"Bearer {METRICS_TOKEN}"}

    # 1. All 3 healthy_idle; unobserved timestamps omitted (never 0.0!)
    s1 = _parse_samples(client.get("/metrics", headers=headers).text)
    for exec_name, role in (
        ("discovery_legacy", "native_tunnel"),
        ("crawler_agent_inbox", "compose_worker"),
        ("webhook_delivery", "compose_worker"),
    ):
        _assert_one_hot(
            s1,
            "egp_executor_drain_state",
            fixed_labels={"executor": exec_name, "topology_role": role},
            one_hot_key="state",
            expected_value="healthy_idle",
        )
        assert (
            _sample_value(
                s1,
                "egp_executor_last_success_timestamp_seconds",
                {"executor": exec_name, "topology_role": role},
            )
            is None
        )
        assert (
            _sample_value(
                s1,
                "egp_executor_last_error_timestamp_seconds",
                {"executor": exec_name, "topology_role": role},
            )
            is None
        )

    # 2. Fresh native error report (dropped SSH tunnel: watcher_status='error',
    #    database_status='unreachable', blocker_code='database_unreachable')
    #    MUST preserve unreachable/database_unreachable while marking usable=0, dead_idle=1!
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE crawler_runtime_heartbeats "
            "SET watcher_status = 'error', database_status = 'unreachable', "
            "blocker_code = 'database_unreachable', reported_at = %s, updated_at = %s "
            "WHERE agent_id = 'primary-mac-crawler'",
            (now, now),
        )
        conn.commit()
    s_err = _parse_samples(client.get("/metrics", headers=headers).text)
    assert (
        _sample_value(
            s_err,
            "egp_executor_heartbeat_usable",
            {"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        )
        == 0.0
    )
    _assert_one_hot(
        s_err,
        "egp_executor_drain_state",
        fixed_labels={"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        one_hot_key="state",
        expected_value="dead_idle",
    )
    _assert_one_hot(
        s_err,
        "egp_discovery_native_database_status",
        fixed_labels={"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        one_hot_key="status",
        expected_value="unreachable",
    )
    _assert_one_hot(
        s_err,
        "egp_discovery_native_blocker_active",
        fixed_labels={"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        one_hot_key="blocker",
        expected_value="database_unreachable",
    )

    # When that same report ages past stale threshold -> reverts to unknown + agent_offline
    aged = now - timedelta(seconds=600)
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE crawler_runtime_heartbeats SET reported_at = %s, updated_at = %s "
            "WHERE agent_id = 'primary-mac-crawler'",
            (aged, aged),
        )
        conn.commit()
    s_aged_err = _parse_samples(client.get("/metrics", headers=headers).text)
    _assert_one_hot(
        s_aged_err,
        "egp_discovery_native_database_status",
        fixed_labels={"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        one_hot_key="status",
        expected_value="unknown",
    )
    _assert_one_hot(
        s_aged_err,
        "egp_discovery_native_blocker_active",
        fixed_labels={"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        one_hot_key="blocker",
        expected_value="agent_offline",
    )

    # 3. Recent status='stopping' (L5) -> usable=0, stale=1, dead_idle=1
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE crawler_runtime_heartbeats SET watcher_status = 'stopping', "
            "database_status = 'connected', blocker_code = NULL, "
            "reported_at = %s, updated_at = %s WHERE agent_id = 'primary-mac-crawler'",
            (now, now),
        )
        conn.commit()
    s_stopping = _parse_samples(client.get("/metrics", headers=headers).text)
    assert (
        _sample_value(
            s_stopping,
            "egp_executor_heartbeat_usable",
            {"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        )
        == 0.0
    )
    assert (
        _sample_value(
            s_stopping,
            "egp_executor_heartbeat_stale",
            {"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        )
        == 1.0
    )
    _assert_one_hot(
        s_stopping,
        "egp_executor_drain_state",
        fixed_labels={"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        one_hot_key="state",
        expected_value="dead_idle",
    )

    # 4. Future skew > 60s (M5) -> usable=0, stale=1, dead_idle=1
    future_ts = now + timedelta(seconds=300)
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE crawler_runtime_heartbeats SET watcher_status = 'running', "
            "reported_at = %s, updated_at = %s WHERE agent_id = 'primary-mac-crawler'",
            (future_ts, future_ts),
        )
        conn.commit()
    s_future = _parse_samples(client.get("/metrics", headers=headers).text)
    assert (
        _sample_value(
            s_future,
            "egp_executor_heartbeat_usable",
            {"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        )
        == 0.0
    )
    _assert_one_hot(
        s_future,
        "egp_executor_drain_state",
        fixed_labels={"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        one_hot_key="state",
        expected_value="dead_idle",
    )

    # 5. Live heartbeat + overdue due job -> stalled; aged heartbeat + due job -> wedged
    tenant_id, profile_id = _seed_tenant_and_profile(migrated_pg_url)
    overdue_at = now - timedelta(seconds=120)
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE crawler_runtime_heartbeats SET watcher_status = 'running', "
            "reported_at = %s, updated_at = %s WHERE agent_id = 'primary-mac-crawler'",
            (now, now),
        )
        cur.execute(
            "INSERT INTO discovery_jobs "
            "(id, tenant_id, profile_id, profile_type, keyword, job_status, execution_backend, "
            "next_attempt_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, 'tor', 'solar', 'pending', 'legacy', %s, %s, %s)",
            (str(uuid4()), tenant_id, profile_id, overdue_at, overdue_at, overdue_at),
        )
        conn.commit()
    s_stalled = _parse_samples(client.get("/metrics", headers=headers).text)
    _assert_one_hot(
        s_stalled,
        "egp_executor_drain_state",
        fixed_labels={"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        one_hot_key="state",
        expected_value="stalled",
    )

    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE crawler_runtime_heartbeats SET reported_at = %s, updated_at = %s "
            "WHERE agent_id = 'primary-mac-crawler'",
            (aged, aged),
        )
        conn.commit()
    s_wedged = _parse_samples(client.get("/metrics", headers=headers).text)
    _assert_one_hot(
        s_wedged,
        "egp_executor_drain_state",
        fixed_labels={"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        one_hot_key="state",
        expected_value="wedged",
    )


# ---------------------------------------------------------------------------
# B-T3: Migration 044 CHECK constraints, processor_id grammar, monotonic upsert,
#       fleet outcome maxima across >50 replicas, CLI --once terminal status
# ---------------------------------------------------------------------------


def test_bt3_webhook_executor_heartbeats_constraints_fleet_maxima_and_cli_once(
    migrated_pg_url: str,
) -> None:
    repo = create_webhook_heartbeat_repository(database_url=migrated_pg_url)
    t1 = datetime.now(UTC)
    t0 = t1 - timedelta(seconds=30)
    t2 = t1 + timedelta(seconds=10)

    # Repository rejects URL-shaped, whitespace, multiline, oversized processor_id (L2)
    for bad_id in (
        "https://evil.example/hook",
        "bad id with spaces",
        "line1\nline2",
        "a" * 129,
        "",
    ):
        with pytest.raises(ValueError, match="processor_id"):
            repo.record_webhook_heartbeat(
                processor_id=bad_id,
                status="running",
                backlog_depth=0,
                last_outcome="idle",
                now=t1,
            )

    # Record initial delivered heartbeat
    repo.record_webhook_heartbeat(
        processor_id="webhook-executor-1",
        status="running",
        backlog_depth=3,
        last_outcome="delivered",
        last_success_at=t1,
        now=t1,
    )
    # Out-of-order older reported_at must NOT overwrite newer row (M13)
    repo.record_webhook_heartbeat(
        processor_id="webhook-executor-1",
        status="error",
        backlog_depth=99,
        last_outcome="error",
        last_error_at=t0,
        now=t0,
    )
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT status, backlog_depth, last_outcome, last_success_at, last_error_at "
            "FROM webhook_executor_heartbeats WHERE processor_id = 'webhook-executor-1'"
        )
        row = cur.fetchone()
    assert row is not None
    assert row[0] == "running"
    assert row[1] == 3
    assert row[2] == "delivered"
    assert row[3] is not None
    assert row[4] is None

    # Subsequent idle write with backlog_depth=None preserves last_success_at via GREATEST
    repo.record_webhook_heartbeat(
        processor_id="webhook-executor-1",
        status="running",
        backlog_depth=None,
        last_outcome="idle",
        now=t2,
    )
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT backlog_depth, last_outcome, last_success_at "
            "FROM webhook_executor_heartbeats WHERE processor_id = 'webhook-executor-1'"
        )
        row2 = cur.fetchone()
    assert row2 is not None
    assert row2[0] is None
    assert row2[1] == "idle"
    assert row2[2] is not None

    # SQL CHECK constraints reject invalid status, outcome, backlog, URL-shaped id
    with connect(migrated_pg_url) as conn:
        for bad_sql in (
            "INSERT INTO webhook_executor_heartbeats "
            "(processor_id, status, backlog_depth, last_outcome, reported_at, updated_at) "
            "VALUES ('bad-1', 'bogus', 0, 'idle', NOW(), NOW())",
            "INSERT INTO webhook_executor_heartbeats "
            "(processor_id, status, backlog_depth, last_outcome, reported_at, updated_at) "
            "VALUES ('bad-2', 'running', 0, 'bogus', NOW(), NOW())",
            "INSERT INTO webhook_executor_heartbeats "
            "(processor_id, status, backlog_depth, last_outcome, reported_at, updated_at) "
            "VALUES ('bad-3', 'running', -1, 'idle', NOW(), NOW())",
            "INSERT INTO webhook_executor_heartbeats "
            "(processor_id, status, backlog_depth, last_outcome, reported_at, updated_at) "
            "VALUES ('https://tenant.example/hook', 'running', 0, 'idle', NOW(), NOW())",
        ):
            with pytest.raises(CheckViolation):
                with conn.cursor() as cur:
                    cur.execute(bad_sql)
            conn.rollback()

    # Fleet selection & independent outcome maxima across >50 unusable replicas (M5)
    err_ts = t2 + timedelta(seconds=2)
    repo.record_webhook_heartbeat(
        processor_id="webhook-error-replica",
        status="error",
        backlog_depth=0,
        last_outcome="error",
        last_error_at=err_ts,
        now=err_ts,
    )
    for idx in range(55):
        repo.record_webhook_heartbeat(
            processor_id=f"webhook-stopping-{idx:03d}",
            status="stopping",
            backlog_depth=0,
            last_outcome="idle",
            now=t2 + timedelta(seconds=3 + idx * 0.01),
        )
    snap = collect_executor_drain_health_snapshot(
        database_url=migrated_pg_url,
        expected_discovery_agent_id="primary-mac-crawler",
        discovery_stale_after_seconds=90.0,
        inbox_stale_after_seconds=120.0,
        webhook_stale_after_seconds=120.0,
        crawl_run_stale_after_seconds=10800.0,
        timeout_seconds=1.5,
        now=t2 + timedelta(seconds=5),
    )
    assert snap.available is True
    assert snap.webhook_heartbeat is not None and snap.webhook_heartbeat.usable is True
    assert snap.webhook_queue is not None
    assert snap.webhook_queue.last_success_at is not None
    assert snap.webhook_queue.last_error_at is not None

    # End-to-end CLI --once publishes terminal status='stopping' while preserving outcome
    exit_code = webhook_executor_mod.main(
        [
            "--database-url",
            migrated_pg_url,
            "--once",
            "--processor-id",
            "webhook-cli-once",
        ]
    )
    assert exit_code == 0
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT status, backlog_depth, last_outcome "
            "FROM webhook_executor_heartbeats WHERE processor_id = 'webhook-cli-once'"
        )
        cli_row = cur.fetchone()
    assert cli_row == ("stopping", 0, "idle")


# ---------------------------------------------------------------------------
# B-T4: Truthful compatibility gauges on PG15 + omission on DB outage + recovery
# ---------------------------------------------------------------------------


def test_bt4_compatibility_gauges_reflect_pg15_work_and_omit_on_outage(
    tmp_path: Path,
    migrated_pg_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_metrics_for_tests()
    monkeypatch.setenv("EGP_METRICS_SCRAPE_TOKEN", METRICS_TOKEN)
    monkeypatch.setenv("EGP_EXPECTED_EXECUTOR_TOPOLOGY", "supervised_legacy")
    tenant_id, profile_id = _seed_tenant_and_profile(migrated_pg_url)
    now = datetime.now(UTC)
    job_id = str(uuid4())
    run_id = str(uuid4())
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO discovery_jobs "
            "(id, tenant_id, profile_id, profile_type, keyword, job_status, execution_backend, "
            "next_attempt_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, 'tor', 'solar', 'pending', 'legacy', %s, %s, %s)",
            (job_id, tenant_id, profile_id, now - timedelta(seconds=10), now, now),
        )
        cur.execute(
            "INSERT INTO crawl_runs "
            "(id, tenant_id, profile_id, discovery_job_id, trigger_type, status, "
            "last_activity_at, created_at) "
            "VALUES (%s, %s, %s, %s, 'manual', 'running', %s, %s)",
            (run_id, tenant_id, profile_id, job_id, now, now),
        )
        conn.commit()

    app = create_test_app(
        artifact_root=tmp_path,
        database_url=migrated_pg_url,
        jwt_secret="test-jwt-secret-0123456789abcdef0123",
        payment_callback_secret="test-callback-secret",
        auth_required=True,
        background_runtime_mode="external",
    )
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {METRICS_TOKEN}"}

    s1 = _parse_samples(client.get("/metrics", headers=headers).text)
    assert _sample_value(s1, "egp_executor_drain_health_unavailable") == 0.0
    assert _sample_value(s1, "egp_discovery_queue_depth") == 1.0
    assert _sample_value(s1, "egp_discovery_inflight_runs") == 1.0

    collector = app.state.executor_drain_health_collector
    original_url = collector._database_url
    collector._database_url = "postgresql://egp:bad@127.0.0.1:1/nonexistent"
    s2 = _parse_samples(client.get("/metrics", headers=headers).text)
    assert _sample_value(s2, "egp_executor_drain_health_unavailable") == 1.0
    assert _sample_value(s2, "egp_discovery_queue_depth") is None
    assert _sample_value(s2, "egp_discovery_inflight_runs") is None

    collector._database_url = original_url
    s3 = _parse_samples(client.get("/metrics", headers=headers).text)
    assert _sample_value(s3, "egp_executor_drain_health_unavailable") == 0.0
    assert _sample_value(s3, "egp_discovery_queue_depth") == 1.0
    assert _sample_value(s3, "egp_discovery_inflight_runs") == 1.0


# ---------------------------------------------------------------------------
# B-T5: F7 + inbox bidirectional primary vs shadow + webhook imbalance
#       + fault_injection exclusion + zero identifiers crossing SQL boundary (H1)
# ---------------------------------------------------------------------------


def test_bt5_imbalances_fault_injection_exclusion_and_sql_aggregation_boundary(
    tmp_path: Path,
    migrated_pg_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_metrics_for_tests()
    monkeypatch.setenv("EGP_METRICS_SCRAPE_TOKEN", METRICS_TOKEN)
    monkeypatch.setenv("EGP_EXPECTED_EXECUTOR_TOPOLOGY", "supervised_legacy")
    tenant_id, profile_id = _seed_tenant_and_profile(migrated_pg_url)
    _, agent_profile_id = _seed_tenant_and_profile(
        migrated_pg_url, execution_backend="agent"
    )
    now = datetime.now(UTC)

    f7_job_id = str(uuid4())
    f7_run_id = str(uuid4())
    unrelated_run_id = str(uuid4())
    finished_job_id = str(uuid4())
    finished_run_id = str(uuid4())
    fault_failed_job_id = str(uuid4())
    agent_orphan_job_id = str(uuid4())
    agent_primary_bad_job_id = str(uuid4())
    shadow_job_id = str(uuid4())
    claim_tok = str(uuid4())
    notif_id = str(uuid4())
    sub_id = str(uuid4())

    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        # 1. F7 pending legacy job (no lease) + queued correlated run
        cur.execute(
            "INSERT INTO discovery_jobs "
            "(id, tenant_id, profile_id, profile_type, keyword, job_status, execution_backend, "
            "next_attempt_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, 'tor', 'f7-kw', 'pending', 'legacy', %s, %s, %s)",
            (f7_job_id, tenant_id, profile_id, now - timedelta(seconds=10), now, now),
        )
        cur.execute(
            "INSERT INTO crawl_runs "
            "(id, tenant_id, profile_id, discovery_job_id, trigger_type, status, "
            "last_activity_at, created_at) "
            "VALUES (%s, %s, %s, %s, 'manual', 'queued', %s, %s)",
            (f7_run_id, tenant_id, profile_id, f7_job_id, now, now),
        )

        # Unrelated run (discovery_job_id IS NULL) excluded from Track C
        cur.execute(
            "INSERT INTO crawl_runs "
            "(id, tenant_id, profile_id, discovery_job_id, trigger_type, status, "
            "last_activity_at, created_at) "
            "VALUES (%s, %s, %s, NULL, 'manual', 'running', %s, %s)",
            (unrelated_run_id, tenant_id, profile_id, now, now),
        )

        # Correlated finished legacy run
        cur.execute(
            "INSERT INTO discovery_jobs "
            "(id, tenant_id, profile_id, profile_type, keyword, job_status, execution_backend, "
            "dispatched_at, next_attempt_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, 'tor', 'done-kw', 'dispatched', 'legacy', %s, %s, %s, %s)",
            (finished_job_id, tenant_id, profile_id, now, now, now, now),
        )
        cur.execute(
            "INSERT INTO crawl_runs "
            "(id, tenant_id, profile_id, discovery_job_id, trigger_type, status, "
            "finished_at, last_activity_at, created_at) "
            "VALUES (%s, %s, %s, %s, 'manual', 'succeeded', %s, %s, %s)",
            (finished_run_id, tenant_id, profile_id, finished_job_id, now, now, now),
        )

        # Fault-injection failed legacy job MUST NOT contaminate last_error_timestamp (M6)
        cur.execute(
            "INSERT INTO discovery_jobs "
            "(id, tenant_id, profile_id, profile_type, keyword, trigger_type, job_status, "
            "execution_backend, claim_token, next_attempt_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, 'tor', 'fi-kw', 'fault_injection', 'failed', 'legacy', "
            "%s, %s, %s, %s)",
            (fault_failed_job_id, tenant_id, profile_id, claim_tok, now, now, now),
        )

        # 2. Inbox bidirectional primary imbalance + shadow exclusion
        cur.execute(
            "INSERT INTO discovery_jobs "
            "(id, tenant_id, profile_id, profile_type, keyword, job_status, execution_backend, "
            "next_attempt_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, 'tor', 'agent-a', 'result_received', 'agent', %s, %s, %s)",
            (agent_orphan_job_id, tenant_id, agent_profile_id, now, now, now),
        )
        cur.execute(
            "INSERT INTO discovery_jobs "
            "(id, tenant_id, profile_id, profile_type, keyword, job_status, execution_backend, "
            "next_attempt_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, 'tor', 'agent-b', 'dispatched', 'agent', %s, %s, %s)",
            (agent_primary_bad_job_id, tenant_id, agent_profile_id, now, now, now),
        )
        cur.execute(
            "INSERT INTO crawler_agent_results "
            "(id, tenant_id, job_id, claim_token, contract_version, idempotency_key, "
            "envelope, envelope_sha256, inbox_status, delivery_mode, next_attempt_at) "
            "VALUES (%s, %s, %s, %s, 'v1', 'idem-b', '{}'::jsonb, 'sha-b', 'pending', 'primary', %s)",
            (str(uuid4()), tenant_id, agent_primary_bad_job_id, str(uuid4()), now),
        )
        cur.execute(
            "INSERT INTO discovery_jobs "
            "(id, tenant_id, profile_id, profile_type, keyword, job_status, execution_backend, "
            "next_attempt_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, 'tor', 'shadow-kw', 'dispatched', 'legacy', %s, %s, %s)",
            (shadow_job_id, tenant_id, profile_id, now, now, now),
        )
        cur.execute(
            "INSERT INTO crawler_agent_results "
            "(id, tenant_id, job_id, claim_token, contract_version, idempotency_key, "
            "envelope, envelope_sha256, inbox_status, delivery_mode, next_attempt_at) "
            "VALUES (%s, %s, %s, %s, 'v1', 'idem-s', '{}'::jsonb, 'sha-s', 'pending', 'shadow', %s)",
            (str(uuid4()), tenant_id, shadow_job_id, str(uuid4()), now),
        )

        # 3. Webhook imbalance
        cur.execute(
            "INSERT INTO notifications (id, tenant_id, notification_type, channel) "
            "VALUES (%s, %s, 'new_project', 'in_app')",
            (notif_id, tenant_id),
        )
        cur.execute(
            "INSERT INTO webhook_subscriptions (id, tenant_id, name, url, signing_secret) "
            "VALUES (%s, %s, 'sub', 'https://example.com/wh', 'sec')",
            (sub_id, tenant_id),
        )
        cur.execute(
            "INSERT INTO webhook_deliveries "
            "(id, tenant_id, webhook_subscription_id, notification_id, event_id, "
            "notification_type, payload, delivery_status, next_attempt_at, delivered_at) "
            "VALUES "
            "(%s, %s, %s, %s, 'ev-null-next', 'new_project', '{}'::jsonb, 'pending', NULL, NULL), "
            "(%s, %s, %s, %s, 'ev-bad-deliv', 'new_project', '{}'::jsonb, 'delivered', NULL, NULL)",
            (
                str(uuid4()),
                tenant_id,
                sub_id,
                notif_id,
                str(uuid4()),
                tenant_id,
                sub_id,
                notif_id,
            ),
        )
        conn.commit()

    # H1 boundary check: inspect EVERY column and value crossing out of SQL!
    forbidden_ids = {
        tenant_id,
        profile_id,
        f7_job_id,
        f7_run_id,
        finished_job_id,
        agent_orphan_job_id,
        agent_primary_bad_job_id,
        claim_tok,
    }
    forbidden_col_names = {
        "id",
        "tenant_id",
        "job_id",
        "run_id",
        "claim_token",
        "admitted_by_operator_id",
        "processor_id",
        "agent_id",
    }
    observed_rows = 0

    def _assert_clean_sql_row(cols: tuple[str, ...], row: tuple[object, ...]) -> None:
        nonlocal observed_rows
        observed_rows += 1
        assert not forbidden_col_names.intersection(cols), (
            f"Forbidden identifier column(s) left SQL: {cols}"
        )
        for val in row:
            if val is not None:
                assert str(val) not in forbidden_ids, (
                    f"Sensitive identifier crossed SQL boundary: {val!r}"
                )

    snap = collect_executor_drain_health_snapshot(
        database_url=migrated_pg_url,
        expected_discovery_agent_id="primary-mac-crawler",
        discovery_stale_after_seconds=90.0,
        inbox_stale_after_seconds=120.0,
        webhook_stale_after_seconds=120.0,
        crawl_run_stale_after_seconds=10800.0,
        timeout_seconds=1.5,
        _on_row_fetched=_assert_clean_sql_row,
    )
    assert snap.available is True
    assert observed_rows > 0

    client = TestClient(
        create_test_app(
            artifact_root=tmp_path,
            database_url=migrated_pg_url,
            jwt_secret="test-jwt-secret-0123456789abcdef0123",
            payment_callback_secret="test-callback-secret",
            auth_required=True,
            background_runtime_mode="external",
        )
    )
    samples = _parse_samples(
        client.get(
            "/metrics", headers={"Authorization": f"Bearer {METRICS_TOKEN}"}
        ).text
    )
    assert (
        _sample_value(
            samples,
            "egp_executor_terminalization_imbalance",
            {"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        )
        == 1.0
    )
    # Fault-injection failed job did NOT emit last_error_timestamp_seconds!
    assert (
        _sample_value(
            samples,
            "egp_executor_last_error_timestamp_seconds",
            {"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        )
        is None
    )
    assert (
        _sample_value(
            samples,
            "egp_executor_terminalization_imbalance",
            {"executor": "crawler_agent_inbox", "topology_role": "compose_worker"},
        )
        == 2.0
    )
    assert (
        _sample_value(
            samples,
            "egp_executor_terminalization_imbalance",
            {"executor": "webhook_delivery", "topology_role": "compose_worker"},
        )
        == 2.0
    )
    assert (
        _sample_value(
            samples, "egp_discovery_durable_active_runs", {"status": "queued"}
        )
        == 1.0
    )
    assert (
        _sample_value(
            samples, "egp_discovery_durable_active_runs", {"status": "running"}
        )
        == 0.0
    )
    assert (
        _sample_value(
            samples, "egp_discovery_durable_runs_recent", {"outcome": "succeeded"}
        )
        == 1.0
    )


# ---------------------------------------------------------------------------
# B-T6: Identity-bound native/container heartbeat aliasing & topology matrix
# ---------------------------------------------------------------------------


def test_bt6_container_heartbeat_cannot_mask_stale_native_agent(
    tmp_path: Path,
    migrated_pg_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_metrics_for_tests()
    monkeypatch.setenv("EGP_METRICS_SCRAPE_TOKEN", METRICS_TOKEN)
    monkeypatch.setenv("EGP_EXPECTED_EXECUTOR_TOPOLOGY", "supervised_legacy")
    monkeypatch.setenv("EGP_CRAWLER_AGENT_ID", "primary-mac-crawler")
    now = datetime.now(UTC)
    aged = now - timedelta(seconds=600)
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO crawler_runtime_heartbeats "
            "(agent_id, runtime_mode, watcher_status, database_status, profile_status, "
            "circuit_state, reported_at, updated_at) "
            "VALUES ('primary-mac-crawler', 'external', 'running', 'connected', 'ready', "
            "'closed', %s, %s), "
            "('inbox-discovery-executor', 'external', 'running', 'connected', 'ready', "
            "'closed', %s, %s)",
            (aged, aged, now, now),
        )
        conn.commit()

    client = TestClient(
        create_test_app(
            artifact_root=tmp_path,
            database_url=migrated_pg_url,
            jwt_secret="test-jwt-secret-0123456789abcdef0123",
            payment_callback_secret="test-callback-secret",
            auth_required=True,
            background_runtime_mode="external",
        )
    )
    samples = _parse_samples(
        client.get(
            "/metrics", headers={"Authorization": f"Bearer {METRICS_TOKEN}"}
        ).text
    )
    _assert_one_hot(
        samples,
        "egp_executor_drain_state",
        fixed_labels={"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        one_hot_key="state",
        expected_value="dead_idle",
    )
    _assert_one_hot(
        samples,
        "egp_discovery_native_database_status",
        fixed_labels={"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        one_hot_key="status",
        expected_value="unknown",
    )
    _assert_one_hot(
        samples,
        "egp_discovery_native_blocker_active",
        fixed_labels={"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        one_hot_key="blocker",
        expected_value="agent_offline",
    )
    assert (
        _sample_value(samples, "egp_discovery_unexpected_external_heartbeat_active")
        == 1.0
    )

    # Symmetric topology + reserved agent-id validation (T1-H2 / T2-M2)
    for kwargs in (
        dict(
            configured_profile="embedded_local",
            background_runtime_mode="external",
            pilot_exposure_mode="off",
        ),
        dict(
            configured_profile="supervised_legacy",
            background_runtime_mode="embedded",
            pilot_exposure_mode="off",
        ),
        dict(
            configured_profile="supervised_legacy_pilot",
            background_runtime_mode="external",
            pilot_exposure_mode="off",
        ),
        dict(
            configured_profile="supervised_legacy",
            background_runtime_mode="external",
            pilot_exposure_mode="shared_operator_only",
        ),
        dict(
            configured_profile="container_local",
            background_runtime_mode="external",
            pilot_exposure_mode="isolated_invited",
        ),
        dict(
            configured_profile="supervised_legacy",
            background_runtime_mode="external",
            pilot_exposure_mode="off",
            expected_discovery_agent_id="inbox-discovery-executor",
        ),
        dict(
            configured_profile="container_local",
            background_runtime_mode="external",
            pilot_exposure_mode="off",
            expected_discovery_agent_id="primary-mac-crawler",
        ),
    ):
        with pytest.raises(RuntimeError):
            resolve_executor_topology_contract(**kwargs)

    # Default inference works cleanly for both non-pilot and pilot Compose deployments
    non_pilot = resolve_executor_topology_contract(
        configured_profile=None,
        background_runtime_mode="external",
        pilot_exposure_mode="off",
    )
    assert non_pilot.topology_profile == "supervised_legacy"
    assert non_pilot.expected_discovery_agent_id == "primary-mac-crawler"

    pilot_contract = resolve_executor_topology_contract(
        configured_profile=None,
        background_runtime_mode="external",
        pilot_exposure_mode="shared_operator_only",
    )
    assert pilot_contract.topology_profile == "supervised_legacy_pilot"
    assert pilot_contract.expected_discovery_agent_id == "primary-mac-crawler"
    assert pilot_contract.executors["crawler_agent_inbox"].expected is False
    assert pilot_contract.role_for("crawler_agent_inbox") == "disabled_in_pilot"

    container_contract = resolve_executor_topology_contract(
        configured_profile="container_local",
        background_runtime_mode="external",
        pilot_exposure_mode="off",
    )
    assert container_contract.expected_discovery_agent_id == "inbox-discovery-executor"


# ---------------------------------------------------------------------------
# B-T7: DB unreachable, real worker-slot concurrency bound (H2), end-to-end
#       deadline bounding connect/query/rollback (H3), and late-connect close
# ---------------------------------------------------------------------------


def test_bt7_db_unavailable_bounded_workers_and_end_to_end_deadline(
    tmp_path: Path,
    migrated_pg_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_metrics_for_tests()
    monkeypatch.setenv("EGP_METRICS_SCRAPE_TOKEN", METRICS_TOKEN)
    missing_db = tmp_path / "does-not-exist.sqlite3"
    client = TestClient(
        create_test_app(
            artifact_root=tmp_path,
            database_url=f"sqlite+pysqlite:///{missing_db}",
            jwt_secret="test-jwt-secret-0123456789abcdef0123",
            payment_callback_secret="test-callback-secret",
            auth_required=True,
            bootstrap_schema=False,
        )
    )
    samples = _parse_samples(
        client.get(
            "/metrics", headers={"Authorization": f"Bearer {METRICS_TOKEN}"}
        ).text
    )
    assert _sample_value(samples, "egp_executor_drain_health_unavailable") == 1.0
    _assert_one_hot(
        samples,
        "egp_executor_drain_health_scrape_error",
        fixed_labels={},
        one_hot_key="reason",
        expected_value="db_unreachable",
    )
    assert _sample_value(samples, "egp_discovery_queue_depth") is None
    assert _sample_value(samples, "egp_discovery_inflight_runs") is None
    assert not missing_db.exists()

    # H2 + H3 + T1-M6 + T1-L7:
    # Block psycopg_connect across 4 consecutive 100ms scrapes -> peak active
    # attempts MUST NEVER exceed 2, every scrape returns bounded query_timeout
    # with UTC-aware collected_at, and late connections close cleanly when released!
    release_connect = threading.Event()
    active_lock = threading.Lock()
    active_connects = 0
    peak_connects = 0
    closed_conns: list[bool] = []

    class _FakeSlowConn:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True
            with active_lock:
                closed_conns.append(True)

        def rollback(self) -> None:
            pass

        def cancel(self) -> None:
            pass

    def _slow_connect(*args: object, **kwargs: object) -> _FakeSlowConn:
        nonlocal active_connects, peak_connects
        with active_lock:
            active_connects += 1
            peak_connects = max(peak_connects, active_connects)
        try:
            release_connect.wait(timeout=3.0)
            return _FakeSlowConn()
        finally:
            with active_lock:
                active_connects -= 1

    monkeypatch.setattr(drain_repo_mod, "psycopg_connect", _slow_connect)
    contract = resolve_executor_topology_contract(
        configured_profile="supervised_legacy",
        background_runtime_mode="external",
        pilot_exposure_mode="off",
    )
    collector = ExecutorDrainHealthCollector(
        database_url=migrated_pg_url,
        topology_contract=contract,
        discovery_stale_after_seconds=90.0,
        inbox_stale_after_seconds=120.0,
        webhook_stale_after_seconds=120.0,
        work_stall_after_seconds=300.0,
        crawl_run_stale_after_seconds=10800.0,
        timeout_seconds=0.1,
        max_concurrent_scrapes=2,
    )

    try:
        for _ in range(4):
            t0 = time.monotonic()
            snap, _ = collector._capture_snapshot()
            elapsed = time.monotonic() - t0
            assert snap.available is False
            assert snap.error_reason == "query_timeout"
            assert snap.collected_at.tzinfo is not None
            assert elapsed < 0.5, f"Deadline not bounded: {elapsed:.3f}s"

        assert peak_connects <= 2, f"Concurrency limit escaped: peak={peak_connects}"
    finally:
        release_connect.set()

    # Wait briefly for late connections to be disposed by cancelled workers
    deadline_cleanup = time.monotonic() + 2.0
    while len(closed_conns) < peak_connects and time.monotonic() < deadline_cleanup:
        time.sleep(0.02)
    assert len(closed_conns) == peak_connects

    # Restore real psycopg_connect and verify recovery + post-deadline rollback rejection (H3)
    monkeypatch.undo()
    # Wait until slots released
    time.sleep(0.05)
    recovered = list(collector.collect())
    unavail = [
        s.value
        for fam in recovered
        if fam.name == "egp_executor_drain_health_unavailable"
        for s in fam.samples
    ]
    assert unavail == [0.0]

    # R2-H2: blocking cursor.execute() AND blocking conn.cancel() (>1.0s) under
    # timeout_seconds=0.1 must NOT block GET /metrics caller thread!
    release_exec = threading.Event()
    release_cancel = threading.Event()
    cancel_called = threading.Event()

    class _BlockingCursor:
        def __enter__(self) -> _BlockingCursor:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def execute(self, *args: object, **kwargs: object) -> None:
            release_exec.wait(timeout=3.0)
            raise TimeoutError("exec cancelled")

        def fetchone(self) -> None:
            return None

    class _BlockingCancelConn:
        isolation_level = None
        read_only = False

        def cursor(self) -> _BlockingCursor:
            return _BlockingCursor()

        def cancel(self) -> None:
            cancel_called.set()
            release_cancel.wait(timeout=3.0)

        def rollback(self) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(
        drain_repo_mod,
        "psycopg_connect",
        lambda *args, **kwargs: _BlockingCancelConn(),
    )
    app_cancel = create_test_app(
        artifact_root=tmp_path / "cancel_http",
        database_url=migrated_pg_url,
        jwt_secret="test-jwt-secret-0123456789abcdef0123",
        payment_callback_secret="test-callback-secret",
        auth_required=True,
        metrics_scrape_token=METRICS_TOKEN,
        background_runtime_mode="external",
        expected_executor_topology="supervised_legacy",
    )
    app_cancel.state.executor_drain_health_collector._timeout_seconds = 0.1
    try:
        t0 = time.monotonic()
        r_cancel = TestClient(app_cancel).get(
            "/metrics", headers={"Authorization": f"Bearer {METRICS_TOKEN}"}
        )
        elapsed_http = time.monotonic() - t0
        assert r_cancel.status_code == 200
        assert elapsed_http < 0.35, (
            f"Blocking conn.cancel() stalled /metrics HTTP caller: {elapsed_http:.3f}s"
        )
        assert cancel_called.wait(timeout=1.0)
        s_cancel = _parse_samples(r_cancel.text)
        assert _sample_value(s_cancel, "egp_executor_drain_health_unavailable") == 1.0
        _assert_one_hot(
            s_cancel,
            "egp_executor_drain_health_scrape_error",
            fixed_labels={},
            one_hot_key="reason",
            expected_value="query_timeout",
        )
        assert _sample_value(s_cancel, "egp_discovery_queue_depth") is None
        assert _sample_value(s_cancel, "egp_discovery_inflight_runs") is None
    finally:
        release_exec.set()
        release_cancel.set()
        monkeypatch.undo()

    # R2-M2: 2-scrape HTTP atomicity & zero carry-forward on final SQL statement fault
    tenant_id, profile_id = _seed_tenant_and_profile(migrated_pg_url)
    now = datetime.now(UTC)
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO discovery_jobs "
            "(id, tenant_id, profile_id, profile_type, keyword, job_status, execution_backend, "
            "next_attempt_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, 'tor', 'atomic-kw', 'pending', 'legacy', %s, %s, %s)",
            (str(uuid4()), tenant_id, profile_id, now, now, now),
        )
        conn.commit()

    app_atomic = create_test_app(
        artifact_root=tmp_path / "atomic_http",
        database_url=migrated_pg_url,
        jwt_secret="test-jwt-secret-0123456789abcdef0123",
        payment_callback_secret="test-callback-secret",
        auth_required=True,
        metrics_scrape_token=METRICS_TOKEN,
        background_runtime_mode="external",
        expected_executor_topology="supervised_legacy",
    )
    atomic_client = TestClient(app_atomic)
    hdr = {"Authorization": f"Bearer {METRICS_TOKEN}"}

    # Scrape #1: healthy with populated work
    s_ok = _parse_samples(atomic_client.get("/metrics", headers=hdr).text)
    assert _sample_value(s_ok, "egp_executor_drain_health_unavailable") == 0.0
    assert _sample_value(s_ok, "egp_discovery_queue_depth") == 1.0

    # R3-M2: 2-scrape HTTP /metrics REPEATABLE READ concurrent-commit isolation proof
    # Commit BOTH an early-queried pending discovery job AND a late-queried failed
    # webhook delivery on a second PG15 connection right before SQL_WEBHOOK_LAST_FAILED_AT.
    # Scrape #1 MUST see neither post-commit change (consistent pre-commit snapshot);
    # Scrape #2 MUST see both changes together.
    notif_id_iso = str(uuid4())
    sub_id_iso = str(uuid4())
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO notifications (id, tenant_id, notification_type, channel) "
            "VALUES (%s, %s, 'new_project', 'in_app')",
            (notif_id_iso, tenant_id),
        )
        cur.execute(
            "INSERT INTO webhook_subscriptions (id, tenant_id, name, url, signing_secret) "
            "VALUES (%s, %s, 'iso-sub', 'https://example.com/iso-wh', 'sec')",
            (sub_id_iso, tenant_id),
        )
        conn.commit()

    committed_mid_scrape = {"done": False}

    def _commit_mid_scrape_rows() -> None:
        if committed_mid_scrape["done"]:
            return
        committed_mid_scrape["done"] = True
        ts = datetime.now(UTC)
        with connect(migrated_pg_url) as conn2, conn2.cursor() as cur2:
            cur2.execute(
                "INSERT INTO discovery_jobs "
                "(id, tenant_id, profile_id, profile_type, keyword, job_status, "
                "execution_backend, next_attempt_at, created_at, updated_at) "
                "VALUES (%s, %s, %s, 'tor', 'mid-scrape-kw', 'pending', 'legacy', %s, %s, %s)",
                (str(uuid4()), tenant_id, profile_id, ts, ts, ts),
            )
            cur2.execute(
                "INSERT INTO webhook_deliveries "
                "(id, tenant_id, webhook_subscription_id, notification_id, event_id, "
                "notification_type, payload, delivery_status, updated_at) "
                "VALUES (%s, %s, %s, %s, 'ev-mid-scrape-fail', 'new_project', "
                "'{}'::jsonb, 'failed', %s)",
                (str(uuid4()), tenant_id, sub_id_iso, notif_id_iso, ts),
            )
            conn2.commit()

    def _mid_commit_loader(**kwargs: object):
        return collect_executor_drain_health_snapshot(
            **kwargs,  # type: ignore[arg-type]
            _before_final_query_hook=_commit_mid_scrape_rows,
        )

    app_atomic.state.executor_drain_health_collector._snapshot_loader = (
        _mid_commit_loader
    )
    s_iso_1 = _parse_samples(atomic_client.get("/metrics", headers=hdr).text)
    assert committed_mid_scrape["done"] is True
    assert _sample_value(s_iso_1, "egp_executor_drain_health_unavailable") == 0.0
    assert _sample_value(s_iso_1, "egp_discovery_queue_depth") == 1.0
    assert (
        _sample_value(
            s_iso_1,
            "egp_executor_last_error_timestamp_seconds",
            {"executor": "webhook_delivery", "topology_role": "compose_worker"},
        )
        is None
    )

    app_atomic.state.executor_drain_health_collector._snapshot_loader = (
        collect_executor_drain_health_snapshot
    )
    s_iso_2 = _parse_samples(atomic_client.get("/metrics", headers=hdr).text)
    assert _sample_value(s_iso_2, "egp_executor_drain_health_unavailable") == 0.0
    assert _sample_value(s_iso_2, "egp_discovery_queue_depth") == 2.0
    assert (
        _sample_value(
            s_iso_2,
            "egp_executor_last_error_timestamp_seconds",
            {"executor": "webhook_delivery", "topology_role": "compose_worker"},
        )
        is not None
    )

    # Scrape #3: fault immediately BEFORE the final SQL statement (SQL_WEBHOOK_LAST_FAILED_AT)
    def _fault_final_query_loader(**kwargs: object):
        return collect_executor_drain_health_snapshot(
            **kwargs,  # type: ignore[arg-type]
            _before_final_query_hook=lambda: (_ for _ in ()).throw(
                TimeoutError("final query failed")
            ),
        )

    app_atomic.state.executor_drain_health_collector._snapshot_loader = (
        _fault_final_query_loader
    )
    s_fail = _parse_samples(atomic_client.get("/metrics", headers=hdr).text)
    assert _sample_value(s_fail, "egp_executor_drain_health_unavailable") == 1.0
    _assert_one_hot(
        s_fail,
        "egp_executor_drain_health_scrape_error",
        fixed_labels={},
        one_hot_key="reason",
        expected_value="query_timeout",
    )
    _assert_one_hot(
        s_fail,
        "egp_executor_drain_state",
        fixed_labels={"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        one_hot_key="state",
        expected_value="unknown",
    )
    assert (
        _sample_value(
            s_fail,
            "egp_executor_expected",
            {
                "executor": "discovery_legacy",
                "topology_role": "native_tunnel",
                "topology_profile": "supervised_legacy",
            },
        )
        == 1.0
    )
    # Zero carry-forward of ANY DB-derived numeric/compatibility metric!
    assert _sample_value(s_fail, "egp_discovery_queue_depth") is None
    assert _sample_value(s_fail, "egp_discovery_inflight_runs") is None
    assert (
        _sample_value(
            s_fail,
            "egp_executor_heartbeat_present",
            {"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        )
        is None
    )


# ---------------------------------------------------------------------------
# B-T8: Normal-planner PG15 EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON), real 5,001
#       overflow & truncation (including no-violation inbox case), zero leaks
# ---------------------------------------------------------------------------


def test_bt8_explain_plans_real_5000_truncation_and_zero_high_cardinality_leaks(
    tmp_path: Path,
    migrated_pg_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_metrics_for_tests()
    monkeypatch.setenv("EGP_METRICS_SCRAPE_TOKEN", METRICS_TOKEN)
    monkeypatch.setenv("EGP_EXPECTED_EXECUTOR_TOPOLOGY", "supervised_legacy")
    tenant_id, profile_id = _seed_tenant_and_profile(migrated_pg_url)
    _, agent_profile_id = _seed_tenant_and_profile(
        migrated_pg_url, execution_backend="agent"
    )
    now = datetime.now(UTC)
    secret_url = "https://customer-secret-endpoint.example.internal/hook/999"

    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        # Bulk-seed 5,005 healthy matched agent result_received jobs + primary inbox rows
        # (proves T2-H4: large healthy inbox with ZERO violations still bounds at 5,001
        # and reports truncated=1!) plus 300 succeeded crawl_runs (proves T1-M5 O(log N)
        # seek for absent 'partial' outcome under NORMAL planner settings!).
        cur.execute(
            """
            INSERT INTO discovery_jobs
                (id, tenant_id, profile_id, profile_type, keyword, job_status,
                 execution_backend, next_attempt_at, created_at, updated_at)
            SELECT
                uuid_generate_v4(), %s, %s, 'tor', 'agent-bulk-' || g, 'result_received',
                'agent', %s, %s, %s
            FROM generate_series(1, 5005) AS g
            """,
            (tenant_id, agent_profile_id, now, now, now),
        )
        cur.execute(
            """
            INSERT INTO crawler_agent_results
                (id, tenant_id, job_id, claim_token, contract_version, idempotency_key,
                 envelope, envelope_sha256, inbox_status, delivery_mode, next_attempt_at)
            SELECT
                uuid_generate_v4(), j.tenant_id, j.id, uuid_generate_v4(), 'v1',
                'idem-' || j.id::text, '{}'::jsonb, 'sha-' || j.id::text,
                'pending', 'primary', %s
            FROM discovery_jobs j
            WHERE j.execution_backend = 'agent'
            """,
            (now,),
        )
        cur.execute(
            """
            INSERT INTO discovery_jobs
                (id, tenant_id, profile_id, profile_type, keyword, job_status,
                 execution_backend, dispatched_at, next_attempt_at, created_at, updated_at)
            SELECT
                uuid_generate_v4(), %s, %s, 'tor', 'hist-kw-' || g, 'dispatched',
                'legacy', %s, %s, %s, %s
            FROM generate_series(1, 300) AS g
            """,
            (tenant_id, profile_id, now - timedelta(hours=2), now, now, now),
        )
        cur.execute(
            """
            INSERT INTO crawl_runs
                (id, tenant_id, profile_id, discovery_job_id, trigger_type, status,
                 finished_at, last_activity_at, created_at)
            SELECT
                uuid_generate_v4(), j.tenant_id, j.profile_id, j.id, 'manual', 'succeeded',
                %s, %s, %s
            FROM discovery_jobs j
            WHERE j.execution_backend = 'legacy' AND j.job_status = 'dispatched'
            """,
            (
                now - timedelta(hours=2),
                now - timedelta(hours=2),
                now - timedelta(hours=2),
            ),
        )
        cur.execute(
            "INSERT INTO webhook_subscriptions (id, tenant_id, name, url, signing_secret) "
            "VALUES (%s, %s, 'secret-sub', %s, 'top-secret')",
            (str(uuid4()), tenant_id, secret_url),
        )
        conn.commit()
        cur.execute(
            "ANALYZE discovery_jobs, crawl_runs, crawler_agent_results, webhook_deliveries"
        )

        # Normal PG15 planner settings (NO enable_seqscan = off!):
        # 1. Absent 'partial' status uses idx_crawl_runs_status_finished_at with 0 rows read
        cur.execute(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "
            + SQL_DISCOVERY_LAST_RUN_FINISHED_BY_STATUS.format(p="%s"),
            ("partial", MAX_SCAN_ROWS, "partial", MAX_SCAN_ROWS),
        )
        partial_plan = cur.fetchone()[0][0]["Plan"]
        assert "idx_crawl_runs_status_finished_at" in str(partial_plan), partial_plan

        def _walk_plan_nodes(node: dict[str, object]) -> list[dict[str, object]]:
            nodes = [node]
            for child in node.get("Plans", []):  # type: ignore[union-attr]
                nodes.extend(_walk_plan_nodes(child))
            return nodes

        # R3-M1: When latest 'succeeded' run out of 300 is legacy, inner scan MUST
        # stop at 1 row (no full CTE materialization) and overflow SubPlan must not run!
        cur.execute(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "
            + SQL_DISCOVERY_LAST_RUN_FINISHED_BY_STATUS.format(p="%s"),
            ("succeeded", MAX_SCAN_ROWS, "succeeded", MAX_SCAN_ROWS),
        )
        succ_plan = cur.fetchone()[0][0]["Plan"]
        succ_nodes = _walk_plan_nodes(succ_plan)
        crawl_runs_rows = sum(
            int(n.get("Actual Rows", 0)) * int(n.get("Actual Loops", 0))  # type: ignore[arg-type]
            for n in succ_nodes
            if n.get("Relation Name") == "crawl_runs"
        )
        disc_jobs_rows = sum(
            int(n.get("Actual Rows", 0)) * int(n.get("Actual Loops", 0))  # type: ignore[arg-type]
            for n in succ_nodes
            if n.get("Relation Name") == "discovery_jobs"
        )
        assert crawl_runs_rows == 1, succ_plan
        assert disc_jobs_rows == 1, succ_plan
        succ_overflow_loops = sum(
            int(n.get("Actual Loops", 0))  # type: ignore[arg-type]
            for n in succ_nodes
            if n.get("Parent Relationship") == "SubPlan"
            and any(
                c.get("Node Type") == "Limit"
                and int(c.get("Actual Loops", 0)) > 0  # type: ignore[arg-type]
                and c.get("Relation Name") is None
                and "crawl_runs" in str(c)
                for c in _walk_plan_nodes(n)
            )
            and n.get("Subplan Name", "").startswith("SubPlan")  # type: ignore[union-attr]
        )
        assert succ_overflow_loops == 0, succ_plan

        # Also verify SQL_DISCOVERY_LAST_RUN_ACTIVITY stops after probing 1 legacy job
        # and does not execute the OFFSET overflow branch when a legacy row matched.
        cur.execute(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "
            + SQL_DISCOVERY_LAST_RUN_ACTIVITY.format(p="%s"),
            (MAX_SCAN_ROWS, MAX_SCAN_ROWS),
        )
        act_plan = cur.fetchone()[0][0]["Plan"]
        act_nodes = _walk_plan_nodes(act_plan)
        act_disc_jobs_rows = sum(
            int(n.get("Actual Rows", 0)) * int(n.get("Actual Loops", 0))  # type: ignore[arg-type]
            for n in act_nodes
            if n.get("Relation Name") == "discovery_jobs"
        )
        assert act_disc_jobs_rows == 1, act_plan
        act_overflow_loops = sum(
            int(n.get("Actual Loops", 0))  # type: ignore[arg-type]
            for n in act_nodes
            if n.get("Parent Relationship") == "SubPlan"
            and any(
                c.get("Node Type") == "Limit"
                and int(c.get("Actual Loops", 0)) > 0  # type: ignore[arg-type]
                and c.get("Relation Name") is None
                and "crawl_runs" in str(c)
                for c in _walk_plan_nodes(n)
            )
            and n.get("Subplan Name", "").startswith("SubPlan")  # type: ignore[union-attr]
        )
        assert act_overflow_loops == 0, act_plan

        # 2. Inbox imbalance on 5,005 healthy rows caps candidate scan at 5,001 rows
        cur.execute(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "
            + SQL_INBOX_IMBALANCE_AGGREGATE.format(p="%s"),
            (
                MAX_SCAN_ROWS + 1,
                MAX_SCAN_ROWS,
                MAX_SCAN_ROWS + 1,
                MAX_SCAN_ROWS,
                MAX_SCAN_ROWS,
                MAX_SCAN_ROWS,
            ),
        )
        imb_plan = cur.fetchone()[0][0]["Plan"]

        def _collect_limit_rows(node: dict[str, object]) -> list[int]:
            vals = []
            if node.get("Node Type") == "Limit" and "Actual Rows" in node:
                vals.append(int(node["Actual Rows"]))  # type: ignore[arg-type]
            for child in node.get("Plans", []):  # type: ignore[union-attr]
                vals.extend(_collect_limit_rows(child))
            return vals

        limit_rows = _collect_limit_rows(imb_plan)
        assert limit_rows and max(limit_rows) <= MAX_SCAN_ROWS + 1, imb_plan

        # 3. Verify remaining core aggregate plans execute cleanly
        for sql_tpl, params in (
            (
                SQL_DISCOVERY_PENDING_AGGREGATE,
                (5001, 5000, 0, "", "", now, now, 5000, now, now, now),
            ),
            (
                SQL_DISCOVERY_ACTIVE_RUNS_AGGREGATE,
                (5001, 5000, 5000, now - timedelta(hours=3)),
            ),
            (SQL_DISCOVERY_LAST_DISPATCHED_AT, ()),
            (SQL_DISCOVERY_LAST_FAILED_AT, ()),
            (SQL_INBOX_QUEUED_AGGREGATE, (5001, 5000, 5000, now, now, now)),
            (
                SQL_WEBHOOK_PENDING_AGGREGATE,
                (5001, 5000, 5000, now, now, now, now, now, now, now, now),
            ),
            (SQL_WEBHOOK_IMBALANCE_AGGREGATE, (5001, 5000, 5000, 5000)),
        ):
            cur.execute(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql_tpl.format(p="%s"),
                params,
            )
            assert cur.fetchone() is not None

    # Repository clamps excessive max_scan_rows to MAX_SCAN_ROWS (5,000) (H4)
    snap_clamped = collect_executor_drain_health_snapshot(
        database_url=migrated_pg_url,
        expected_discovery_agent_id="primary-mac-crawler",
        discovery_stale_after_seconds=90.0,
        inbox_stale_after_seconds=120.0,
        webhook_stale_after_seconds=120.0,
        crawl_run_stale_after_seconds=10800.0,
        timeout_seconds=3.0,
        max_scan_rows=99_999,
    )
    assert snap_clamped.available is True
    assert snap_clamped.inbox_queue is not None
    assert snap_clamped.inbox_queue.truncated is True
    assert snap_clamped.inbox_queue.total == MAX_SCAN_ROWS
    assert snap_clamped.inbox_queue.terminalization_imbalance == 0

    app = create_test_app(
        artifact_root=tmp_path,
        database_url=migrated_pg_url,
        jwt_secret="test-jwt-secret-0123456789abcdef0123",
        payment_callback_secret="test-callback-secret",
        auth_required=True,
        background_runtime_mode="external",
    )
    client = TestClient(app)
    raw = client.get(
        "/metrics", headers={"Authorization": f"Bearer {METRICS_TOKEN}"}
    ).text
    samples = _parse_samples(raw)
    assert (
        _sample_value(
            samples,
            "egp_executor_queue_count_truncated",
            {"executor": "crawler_agent_inbox", "topology_role": "compose_worker"},
        )
        == 1.0
    )

    # Zero high-cardinality labels & zero tenant/URL leaks anywhere in exposition
    for name, labels, _ in samples:
        forbidden_present = FORBIDDEN_LABEL_KEYS.intersection(labels.keys())
        assert not forbidden_present, (
            f"Forbidden label(s) {forbidden_present} on {name}"
        )
    assert tenant_id not in raw
    assert profile_id not in raw
    assert secret_url not in raw

    # R2-M1: >5,000 newer finished agent runs (outside 1h window so recent_trunc=False)
    # hiding an older legacy run MUST report discovery_legacy truncated=1!
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO crawl_runs
                (id, tenant_id, profile_id, discovery_job_id, trigger_type, status,
                 finished_at, last_activity_at, created_at)
            SELECT
                uuid_generate_v4(), j.tenant_id, j.profile_id, j.id, 'manual', 'succeeded',
                %s, %s, %s
            FROM discovery_jobs j
            WHERE j.execution_backend = 'agent'
            """,
            (
                now - timedelta(hours=1, minutes=30),
                now - timedelta(hours=1, minutes=30),
                now - timedelta(hours=1, minutes=30),
            ),
        )
        conn.commit()
    samples_agent_flood = _parse_samples(
        client.get(
            "/metrics", headers={"Authorization": f"Bearer {METRICS_TOKEN}"}
        ).text
    )
    assert (
        _sample_value(
            samples_agent_flood,
            "egp_executor_queue_count_truncated",
            {"executor": "discovery_legacy", "topology_role": "native_tunnel"},
        )
        == 1.0
    )


# ---------------------------------------------------------------------------
# B-T10: Concurrent multi-app isolation across registry resets & standalone render
# ---------------------------------------------------------------------------


def test_bt10_multi_app_isolation_concurrent_scrapes_and_registry_reset(
    tmp_path: Path,
    pg15_cluster: TempPostgresCluster,
) -> None:
    reset_metrics_for_tests()
    db_a = f"iso_a_{uuid4().hex[:10]}"
    db_b = f"iso_b_{uuid4().hex[:10]}"
    pg15_cluster.create_database(db_a)
    pg15_cluster.create_database(db_b)
    url_a = pg15_cluster.database_url(db_a)
    url_b = pg15_cluster.database_url(db_b)
    try:
        apply_migrations(database_url=url_a, migrations_dir=MIGRATIONS_DIR)
        apply_migrations(database_url=url_b, migrations_dir=MIGRATIONS_DIR)
        tenant_a, profile_a = _seed_tenant_and_profile(url_a)
        now = datetime.now(UTC)
        with connect(url_a) as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO discovery_jobs "
                "(id, tenant_id, profile_id, profile_type, keyword, job_status, "
                "execution_backend, next_attempt_at, created_at, updated_at) "
                "VALUES (%s, %s, %s, 'tor', 'iso-a', 'pending', 'legacy', %s, %s, %s)",
                (str(uuid4()), tenant_a, profile_a, now, now, now),
            )
            conn.commit()

        app_a = create_test_app(
            artifact_root=tmp_path / "a",
            database_url=url_a,
            jwt_secret="test-jwt-secret-0123456789abcdef0123",
            payment_callback_secret="c",
            auth_required=True,
            metrics_scrape_token=METRICS_TOKEN,
            background_runtime_mode="external",
            expected_executor_topology="supervised_legacy",
        )
        app_b = create_test_app(
            artifact_root=tmp_path / "b",
            database_url=url_b,
            jwt_secret="test-jwt-secret-0123456789abcdef0123",
            payment_callback_secret="c",
            auth_required=True,
            metrics_scrape_token=METRICS_TOKEN,
            background_runtime_mode="external",
            expected_executor_topology="supervised_legacy",
        )
        assert app_a.state.executor_drain_health_collector.describe() == []

        hdr = {"Authorization": f"Bearer {METRICS_TOKEN}"}

        def _scrape(app) -> float | None:
            text = TestClient(app).get("/metrics", headers=hdr).text
            return _sample_value(_parse_samples(text), "egp_discovery_queue_depth")

        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(_scrape, app_a)
            fb = pool.submit(_scrape, app_b)
            assert fa.result(timeout=5.0) == 1.0
            assert fb.result(timeout=5.0) == 0.0

        # Intervening reset_metrics_for_tests() must not detach app-local collectors
        reset_metrics_for_tests()
        assert _scrape(app_a) == 1.0
        assert _scrape(app_b) == 0.0

        payload, content_type = render_prometheus_metrics()
        assert content_type.startswith("text/plain")
        assert b"egp_api_http_requests_total" in payload
    finally:
        pg15_cluster.drop_database(db_a)
        pg15_cluster.drop_database(db_b)


# ---------------------------------------------------------------------------
# B-T11: Tenant integrity audit rejects unexpected columns on global heartbeat tables
# ---------------------------------------------------------------------------


def test_bt11_tenant_integrity_audit_rejects_extra_column_on_global_heartbeat(
    migrated_pg_url: str,
) -> None:
    with connect(migrated_pg_url) as conn, conn.cursor() as cur:
        cur.execute(
            "ALTER TABLE crawler_runtime_heartbeats ADD COLUMN error_message TEXT"
        )
        conn.commit()
        drift = check_catalog_drift(cur)
    assert not drift.is_clean
    assert "crawler_runtime_heartbeats.error_message" in drift.unexpected_global_columns


# ---------------------------------------------------------------------------
# B-T12: Populated 043 -> 044 upgrade path & config contracts
# ---------------------------------------------------------------------------


def test_bt12_populated_043_to_044_pg15_upgrade_and_config_contracts(
    tmp_path: Path,
    pg15_cluster: TempPostgresCluster,
) -> None:
    prom_text = (REPO_ROOT / "deploy/prometheus.yml").read_text(encoding="utf-8")
    assert "credentials_file: /run/secrets/egp_metrics_token" in prom_text
    assert "scrape_timeout: 10s" in prom_text

    env_text = (REPO_ROOT / "deploy/.env.production.example").read_text(
        encoding="utf-8"
    )
    assert "EGP_METRICS_SCRAPE_TOKEN=" in env_text

    stage_043 = tmp_path / "migs-043"
    stage_043.mkdir()
    for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if sql_file.name.startswith("044_"):
            continue
        (stage_043 / sql_file.name).write_bytes(sql_file.read_bytes())

    db_name = f"upgrade_043_044_{uuid4().hex[:10]}"
    pg15_cluster.create_database(db_name)
    url = pg15_cluster.database_url(db_name)
    try:
        apply_migrations(database_url=url, migrations_dir=stage_043)
        tenant_id, profile_id = _seed_tenant_and_profile(url)
        now = datetime.now(UTC)
        with connect(url) as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO discovery_jobs "
                "(id, tenant_id, profile_id, profile_type, keyword, job_status, "
                "execution_backend, next_attempt_at, created_at, updated_at) "
                "VALUES (%s, %s, %s, 'tor', 'pre-044', 'pending', 'legacy', %s, %s, %s)",
                (str(uuid4()), tenant_id, profile_id, now, now, now),
            )
            conn.commit()

        apply_migrations(database_url=url, migrations_dir=MIGRATIONS_DIR)
        report = audit_tenant_integrity(database_url=url)
        assert report.status == "pass", report.to_public_dict()
        assert report.catalog_drift.is_clean
    finally:
        pg15_cluster.drop_database(db_name)
