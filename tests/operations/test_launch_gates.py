from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
import http.server
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import threading
from typing import Any
from urllib.parse import urlparse

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from psycopg import connect
import pytest

from egp_crawler_core.profile_lock import acquire_profile_lock, release_profile_lock
from egp_db.dev_postgres import (
    TempPostgresCluster,
    postgres_binaries_available,
    resolve_postgres_binaries,
)
from egp_db.migration_runner import apply_migrations


def _pg_bin_path() -> str:
    pg_dir = str(resolve_postgres_binaries()["psql"].parent)
    return f"{pg_dir}:{os.environ.get('PATH', '')}"


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "check_launch_gates.sh"
MIGRATIONS_DIR = REPO_ROOT / "packages" / "db" / "src" / "migrations"
EXPECTED_SHA = "a" * 40
COMPAT_SHA = "b" * 40
IMAGE_ID = "sha256:" + ("c" * 64)


def _require_postgres_or_skip() -> None:
    if not postgres_binaries_available():
        if os.environ.get("EGP_REQUIRE_POSTGRES_TESTS") == "1":
            pytest.fail(
                "PostgreSQL binaries are required when EGP_REQUIRE_POSTGRES_TESTS=1"
            )
        pytest.skip("PostgreSQL binaries are unavailable")


def _manifest_sha256(migrations_dir: Path = MIGRATIONS_DIR) -> str:
    return hashlib.sha256((migrations_dir / "manifest.sha256").read_bytes()).hexdigest()


def _valid_runtime_evidence(
    *,
    profile: str,
    release_sha: str = EXPECTED_SHA,
    now: datetime | None = None,
) -> dict[str, Any]:
    ref = now or datetime.now(UTC)
    iso_now = ref.isoformat().replace("+00:00", "Z")
    roles = {
        role: {
            "oci_revision": release_sha,
            "baked_release_sha": release_sha,
            "image_id": IMAGE_ID,
            "container_image_id": IMAGE_ID,
        }
        for role in (
            "migrate",
            "api",
            "webhook-executor",
            "crawler-agent-inbox-executor",
            "discovery-executor",
        )
    }
    if profile == "supervised-legacy":
        return {
            "collected_at": iso_now,
            "source_release_sha": release_sha,
            "mac_release_sha": release_sha,
            "role_revisions": roles,
            "discovery_executor_replicas": 0,
            "crawler_agent_protocol": "off",
            "profile_execution_backend": "legacy",
            "pending_jobs_by_backend": {"legacy": 0, "agent": 0},
            "doctor": {
                "status": "ready",
                "blockers": [],
                "defer_reasons": [],
                "heartbeat": {
                    "heartbeat_status": "online",
                    "heartbeat_age_seconds": 5,
                    "reported_at": iso_now,
                },
                "profile": {"status": "ready", "lock_status": "free"},
                "queue": {"claimable_count": 0, "oldest_claimable_age_seconds": None},
            },
        }
    return {
        "collected_at": iso_now,
        "source_release_sha": release_sha,
        "role_revisions": roles,
        "discovery_executor_replicas": 1,
        "crawler_agent_protocol": "primary",
        "profile_execution_backend": "agent",
    }


def _valid_gc_c1_receipt(
    *,
    profile: str,
    release_sha: str = EXPECTED_SHA,
    target_deployment: str = "prod-lightsail-bkk",
    manifest_sha256: str | None = None,
    now: datetime | None = None,
    backout_mode: str = "c1_compatible_release",
) -> dict[str, Any]:
    ref = now or datetime.now(UTC)
    activated_at = (ref - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    signed_at = (ref - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    issued_at = (ref - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    backout: dict[str, Any] = {
        "mode": backout_mode,
        "bypass_guard_permitted": False,
    }
    if backout_mode == "c1_compatible_release":
        backout["compatible_release_sha"] = COMPAT_SHA
        backout["compatibility_evidence_ref"] = "ci/run-2026-12-30-compat-01"
    return {
        "schema_type": "egp_gc_c1_activation_receipt",
        "schema_version": 1,
        "gate": "GC-C1",
        "target_deployment": target_deployment,
        "profile": profile,
        "release_sha": release_sha,
        "migration_manifest_sha256": manifest_sha256 or _manifest_sha256(),
        "completion_protocol_version": "c1-v1",
        "activation_state": "activated",
        "activated_at": activated_at,
        "issued_at": issued_at,
        "activation_evidence_ref": "change/GC-C1-2026-12-30",
        "old_promoter_fence": {
            "verified": True,
            "unknown_writers": 0,
            "bypass_permitted": False,
            "inventoried_roles": [
                "api",
                "webhook-executor",
                "crawler-agent-inbox-executor",
                "discovery-executor",
                "native-crawler",
            ],
        },
        "backout": backout,
        "signoffs": {
            "release_ops": {
                "decision": "approved",
                "approver": "ops-lead",
                "signed_at": signed_at,
            },
            "primary_data": {
                "decision": "approved",
                "approver": "db-owner",
                "signed_at": signed_at,
            },
            "security": {
                "decision": "approved",
                "approver": "sec-reviewer",
                "signed_at": signed_at,
            },
        },
    }


def _render_api_metrics(*, doc_dropped: int = 0, doc_resolved: int = 1) -> str:
    reg = CollectorRegistry()
    doc_conflicts = Counter(
        "egp_document_upsert_conflicts_total",
        "Document upsert conflicts by outcome.",
        ("outcome",),
        registry=reg,
    )
    if doc_resolved:
        doc_conflicts.labels(outcome="resolved").inc(doc_resolved)
    if doc_dropped:
        doc_conflicts.labels(outcome="dropped").inc(doc_dropped)
    return generate_latest(reg).decode("utf-8")


def _render_worker_metrics(
    *,
    proj_dropped: int = 0,
    proj_resolved: int = 1,
    req_success: int = 5,
    req_429: int = 0,
    wait_seconds: float = 0.25,
    wait_observations: int = 2,
    inflight: float = 1.0,
    subprocesses: float = 1.0,
) -> str:
    reg = CollectorRegistry()
    proj_conflicts = Counter(
        "egp_project_upsert_conflicts_total",
        "Project upsert conflicts by outcome.",
        ("outcome",),
        registry=reg,
    )
    if proj_resolved:
        proj_conflicts.labels(outcome="resolved").inc(proj_resolved)
    if proj_dropped:
        proj_conflicts.labels(outcome="dropped").inc(proj_dropped)
    reqs = Counter(
        "egp_egp_request_total",
        "Requests made to e-GP endpoints.",
        ("outcome",),
        registry=reg,
    )
    if req_success:
        reqs.labels(outcome="success").inc(req_success)
    if req_429:
        reqs.labels(outcome="429").inc(req_429)
    limiter = Histogram(
        "egp_rate_limiter_wait_seconds",
        "Seconds spent waiting for rate limiter.",
        registry=reg,
    )
    for _ in range(wait_observations):
        limiter.observe(wait_seconds)
    inflight_g = Gauge(
        "egp_discovery_inflight_runs",
        "Discovery runs in flight.",
        registry=reg,
    )
    inflight_g.set(inflight)
    subproc_g = Gauge(
        "egp_worker_subprocess_count",
        "Worker subprocess count.",
        registry=reg,
    )
    subproc_g.set(subprocesses)
    return generate_latest(reg).decode("utf-8")


class _StubServer:
    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], list[tuple[int, dict[str, str], bytes]]] = {}
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length > 0 else b""
                headers = {k.lower(): v for k, v in self.headers.items()}
                outer.requests.append((method, self.path, headers, body))
                queue = outer.routes.get((method, self.path))
                if not queue:
                    self.send_response(404)
                    self.end_headers()
                    return
                status, resp_headers, resp_body = (
                    queue.pop(0) if len(queue) > 1 else queue[0]
                )
                self.send_response(status)
                for key, value in resp_headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(resp_body)

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

            def log_message(self, *args: object) -> None:
                pass

        self._httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def set_json(
        self,
        method: str,
        path: str,
        payload: object,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        hdrs = {"Content-Type": "application/json"}
        if headers:
            hdrs.update(headers)
        self.routes[(method, path)] = [(status, hdrs, json.dumps(payload).encode())]

    def set_raw(
        self,
        method: str,
        path: str,
        body: bytes,
        *,
        status: int = 200,
        content_type: str = "text/plain; version=0.0.4; charset=utf-8",
        headers: dict[str, str] | None = None,
    ) -> None:
        hdrs = {"Content-Type": content_type}
        if headers:
            hdrs.update(headers)
        self.routes[(method, path)] = [(status, hdrs, body)]

    def set_sequence(
        self,
        method: str,
        path: str,
        responses: list[tuple[int, dict[str, str], bytes]],
    ) -> None:
        self.routes[(method, path)] = list(responses)

    def __enter__(self) -> _StubServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _install_default_api_routes(server: _StubServer) -> None:
    server.set_json("GET", "/live", {"status": "ok"})
    server.set_json(
        "GET",
        "/ready",
        {
            "status": "ready",
            "reason": None,
            "checks": {
                "database": {"status": "ok"},
                "migrations": {
                    "status": "ok",
                    "pending_count": 0,
                    "unexpected_count": 0,
                },
            },
        },
    )
    server.set_raw("GET", "/metrics", _render_api_metrics().encode("utf-8"))
    server.set_raw("GET", "/worker-metrics", _render_worker_metrics().encode("utf-8"))


def _write_fake_bin(
    bin_dir: Path,
    *,
    psql_script: str | None = None,
    ps_script: str | None = None,
) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    if psql_script is not None:
        psql = bin_dir / "psql"
        psql.write_text(psql_script, encoding="utf-8")
        psql.chmod(0o755)
    if ps_script is not None:
        ps = bin_dir / "ps"
        ps.write_text(ps_script, encoding="utf-8")
        ps.chmod(0o755)


def _import_oracle_module() -> Any:
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import launch_gate_oracles

    return launch_gate_oracles


def test_supervised_legacy_profile_full_green_end_to_end(tmp_path: Path) -> None:
    _require_postgres_or_skip()
    profile_dir = tmp_path / "profiles"
    profile_dir.mkdir()
    evidence_path = tmp_path / "runtime-evidence.json"
    evidence_path.write_text(
        json.dumps(_valid_runtime_evidence(profile="supervised-legacy")),
        encoding="utf-8",
    )
    receipt_path = tmp_path / "gc-c1-receipt.json"
    receipt_path.write_text(
        json.dumps(_valid_gc_c1_receipt(profile="supervised-legacy")),
        encoding="utf-8",
    )

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_lg_legacy_green")
        db_url = cluster.database_url("egp_lg_legacy_green")
        apply_migrations(database_url=db_url, migrations_dir=MIGRATIONS_DIR)
        with connect(db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO crawler_runtime_heartbeats (
                        agent_id, runtime_mode, watcher_status, database_status,
                        blocker_code, profile_status, circuit_state, reported_at, updated_at
                    ) VALUES (
                        'mac-watcher-1', 'external', 'running', 'connected',
                        NULL, 'ready', 'closed', NOW(), NOW()
                    )
                    """
                )
            conn.commit()

        with _StubServer() as server:
            _install_default_api_routes(server)
            env = {
                "PATH": _pg_bin_path(),
                "HOME": str(tmp_path),
                "API_URL": server.url,
                "DATABASE_URL": db_url,
                "EGP_BROWSER_PROFILE_ROOT": str(profile_dir),
                "EGP_DISCOVERY_WORKER_COUNT": "1",
                "CHROME_PID_PATTERN": "definitely-no-chrome-process-xyz",
            }
            proc = subprocess.run(
                [
                    "bash",
                    str(SCRIPT_PATH),
                    "--profile",
                    "supervised-legacy",
                    "--expected-release-sha",
                    EXPECTED_SHA,
                    "--runtime-evidence",
                    str(evidence_path),
                    "--gc-c1-receipt",
                    str(receipt_path),
                    "--target-deployment",
                    "prod-lightsail-bkk",
                    "--worker-metrics-url",
                    f"{server.url}/worker-metrics",
                    "--max-concurrent-runs-cap",
                    "1",
                ],
                env=env,
                capture_output=True,
                text=True,
            )

    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "api_live" in proc.stdout
    assert "tenant_integrity_audit" in proc.stdout
    assert "gc_c1_receipt" in proc.stdout


def test_full_agent_beta_profile_full_green_end_to_end(tmp_path: Path) -> None:
    _require_postgres_or_skip()
    profile_dir = tmp_path / "profiles"
    profile_dir.mkdir()
    evidence_path = tmp_path / "beta-evidence.json"
    evidence_path.write_text(
        json.dumps(_valid_runtime_evidence(profile="full-agent-beta")),
        encoding="utf-8",
    )
    receipt_path = tmp_path / "beta-gc-c1.json"
    receipt_path.write_text(
        json.dumps(_valid_gc_c1_receipt(profile="full-agent-beta")),
        encoding="utf-8",
    )

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_lg_beta_green")
        db_url = cluster.database_url("egp_lg_beta_green")
        apply_migrations(database_url=db_url, migrations_dir=MIGRATIONS_DIR)
        with connect(db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO crawler_runtime_heartbeats (
                        agent_id, runtime_mode, watcher_status, database_status,
                        blocker_code, profile_status, circuit_state, reported_at, updated_at
                    ) VALUES (
                        'agent-crawler-1', 'external', 'running', 'connected',
                        NULL, 'ready', 'closed', NOW(), NOW()
                    )
                    """
                )
                cur.execute(
                    """
                    INSERT INTO crawler_agent_inbox_heartbeats (
                        processor_id, status, backlog_depth, last_outcome, reported_at, updated_at
                    ) VALUES
                        ('inbox-older-healthy', 'running', 0, 'idle', NOW() - INTERVAL '100 seconds', NOW()),
                        ('inbox-newer-stopping', 'stopping', 0, 'idle', NOW() - INTERVAL '5 seconds', NOW())
                    """
                )
            conn.commit()

        with _StubServer() as server:
            _install_default_api_routes(server)
            env = {
                "PATH": _pg_bin_path(),
                "HOME": str(tmp_path),
                "API_URL": server.url,
                "DATABASE_URL": db_url,
                "EGP_BROWSER_PROFILE_ROOT": str(profile_dir),
                "EGP_DISCOVERY_WORKER_COUNT": "2",
                "CHROME_PID_PATTERN": "definitely-no-chrome-process-xyz",
            }
            proc = subprocess.run(
                [
                    "bash",
                    str(SCRIPT_PATH),
                    "--profile",
                    "full-agent-beta",
                    "--expected-release-sha",
                    EXPECTED_SHA,
                    "--runtime-evidence",
                    str(evidence_path),
                    "--gc-c1-receipt",
                    str(receipt_path),
                    "--target-deployment",
                    "prod-lightsail-bkk",
                    "--worker-metrics-url",
                    f"{server.url}/worker-metrics",
                    "--max-concurrent-runs-cap",
                    "4",
                ],
                env=env,
                capture_output=True,
                text=True,
            )

    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "inbox_fleet_health" in proc.stdout


def test_prometheus_parser_adversarial_and_state_distinctions() -> None:
    oracles = _import_oracle_module()

    # Real prometheus_client declared-only (unobserved) labeled counter
    reg = CollectorRegistry()
    Counter(
        "egp_document_upsert_conflicts_total",
        "Document conflicts",
        ("outcome",),
        registry=reg,
    )
    unobserved_text = generate_latest(reg).decode("utf-8")
    parsed_unobs = oracles.parse_prometheus_exposition(unobserved_text)
    state, samples = oracles.inspect_metric_samples(
        parsed_unobs,
        family_name="egp_document_upsert_conflicts",
        sample_name="egp_document_upsert_conflicts_total",
    )
    assert state == "unobserved"
    assert samples == []

    # Missing family -> absent
    absent_state, _ = oracles.inspect_metric_samples(
        parsed_unobs,
        family_name="egp_egp_request",
        sample_name="egp_egp_request_total",
    )
    assert absent_state == "absent"

    # Valid complex exposition: scientific notation, escaped quotes, optional timestamp, _created ignored
    complex_text = (
        "# HELP egp_egp_request_total Requests\n"
        "# TYPE egp_egp_request_total counter\n"
        'egp_egp_request_total{outcome="success",note="a\\"b\\\\c{d}"} 1e+05 1700000000000\n'
        'egp_egp_request_total{outcome="429"} 0 1700000000000\n'
        'egp_egp_request_created{outcome="429"} 1700000000\n'
        "# TYPE egp_egp_request_total_extra counter\n"
        'egp_egp_request_total_extra{outcome="429"} 99\n'
    )
    parsed_complex = oracles.parse_prometheus_exposition(complex_text)
    req_state, req_samples = oracles.inspect_metric_samples(
        parsed_complex,
        family_name="egp_egp_request",
        sample_name="egp_egp_request_total",
    )
    assert req_state == "nonzero"
    assert (
        sum(s.value for s in req_samples if s.labels.get("outcome") == "success")
        == 100000.0
    )
    assert sum(s.value for s in req_samples if s.labels.get("outcome") == "429") == 0.0

    # Adversarial exposition inputs must fail closed
    adversarial_inputs = [
        "",
        "<html><body>502</body></html>",
        '{"not":"prometheus"}',
        (
            "# TYPE egp_egp_request_total counter\n"
            "# TYPE egp_egp_request_total gauge\n"
            'egp_egp_request_total{outcome="success"} 1\n'
        ),
        (
            "# TYPE egp_egp_request_total counter\n"
            'egp_egp_request_total{outcome="success"} 1\n'
            'egp_egp_request_total{outcome="success"} 2\n'
        ),
        '# TYPE egp_egp_request_total counter\negp_egp_request_total{outcome="success"} NaN\n',
        '# TYPE egp_egp_request_total counter\negp_egp_request_total{outcome="success"} +Inf\n',
        '# TYPE egp_egp_request_total counter\negp_egp_request_total{outcome="success"} -1\n',
        '# TYPE egp_egp_request_total counter\negp_egp_request_total{outcome="success"} 1.5\n',
        (
            "# TYPE egp_egp_request_total counter\n"
            'egp_egp_request_total{outcome="success",worker="a"} 5\n'
            'egp_egp_request_total{outcome="success",worker="b"} -2\n'
        ),
    ]
    for bad in adversarial_inputs:
        with pytest.raises(oracles.PrometheusParseError):
            oracles.parse_prometheus_exposition(bad)


def test_worker_metrics_authority_outcomes_limiter_and_inflight_cap(
    tmp_path: Path,
) -> None:
    oracles = _import_oracle_module()

    # 1. Missing worker metrics source -> UNKNOWN (never borrows API metrics)
    worker_missing = oracles.evaluate_worker_metric_gates(
        worker_metrics_parsed=None,
        worker_metrics_error=None,
        worker_count_cap=2,
        max_concurrent_runs_cap=2,
        profile="supervised-legacy",
    )
    for gate_id in (
        "project_upsert_conflicts",
        "egp_429_rate",
        "rate_limiter_wait",
        "inflight_runs_cap",
        "worker_subprocess_cap",
    ):
        assert worker_missing[gate_id].status == "UNKNOWN"

    # 2. Zero-valued or circuit_open-only requests cannot pass egp_429_rate
    circuit_only_text = (
        "# TYPE egp_project_upsert_conflicts_total counter\n"
        "# TYPE egp_egp_request_total counter\n"
        'egp_egp_request_total{outcome="circuit_open"} 3\n'
        'egp_egp_request_total{outcome="429"} 0\n'
        "# TYPE egp_rate_limiter_wait_seconds histogram\n"
        "egp_rate_limiter_wait_seconds_count 2\n"
        "egp_rate_limiter_wait_seconds_sum 0\n"
        "# TYPE egp_discovery_inflight_runs gauge\n"
        "egp_discovery_inflight_runs 2\n"
        "# TYPE egp_worker_subprocess_count gauge\n"
        "egp_worker_subprocess_count 4\n"
    )
    parsed = oracles.parse_prometheus_exposition(circuit_only_text)
    res = oracles.evaluate_worker_metric_gates(
        worker_metrics_parsed=parsed,
        worker_metrics_error=None,
        worker_count_cap=4,
        max_concurrent_runs_cap=None,
        profile="full-agent-beta",
    )
    assert res["project_upsert_conflicts"].status == "PASS"
    assert "unobserved" in res["project_upsert_conflicts"].detail
    assert res["egp_429_rate"].status == "FAIL"
    # worker_count=4 / full-agent-beta requires _sum > 0
    assert res["rate_limiter_wait"].status == "FAIL"
    # missing max_concurrent_runs_cap -> UNKNOWN (never defaults to worker_count_cap=4)
    assert res["inflight_runs_cap"].status == "UNKNOWN"
    assert res["worker_subprocess_cap"].status == "PASS"

    # 3. 4-worker deployment with aggregate cap 1 vs 4
    res_cap1 = oracles.evaluate_worker_metric_gates(
        worker_metrics_parsed=parsed,
        worker_metrics_error=None,
        worker_count_cap=4,
        max_concurrent_runs_cap=1,
        profile="supervised-legacy",
    )
    assert res_cap1["inflight_runs_cap"].status == "FAIL"
    res_cap4 = oracles.evaluate_worker_metric_gates(
        worker_metrics_parsed=parsed,
        worker_metrics_error=None,
        worker_count_cap=4,
        max_concurrent_runs_cap=4,
        profile="supervised-legacy",
    )
    assert res_cap4["inflight_runs_cap"].status == "PASS"


def test_http_live_and_ready_strict_transport_and_json_oracles() -> None:
    oracles = _import_oracle_module()
    with _StubServer() as server:
        # Redirect must fail
        server.set_raw("GET", "/live", b"", status=302, headers={"Location": "/other"})
        assert oracles.check_api_live(f"{server.url}/live").status == "FAIL"

        # HTML 200 must fail
        server.set_raw("GET", "/live", b"<html>ok</html>", content_type="text/html")
        assert oracles.check_api_live(f"{server.url}/live").status == "FAIL"

        # Duplicate JSON key must fail
        server.set_raw(
            "GET",
            "/live",
            b'{"status":"bad","status":"ok"}',
            content_type="application/json",
        )
        assert oracles.check_api_live(f"{server.url}/live").status == "FAIL"

        # HTTP 200 not_ready must fail
        server.set_json(
            "GET",
            "/ready",
            {
                "status": "not_ready",
                "reason": "migration_checksum_mismatch",
                "checks": {
                    "database": {"status": "ok"},
                    "migrations": {
                        "status": "error",
                        "pending_count": 0,
                        "unexpected_count": 0,
                    },
                },
            },
        )
        assert oracles.check_api_ready(f"{server.url}/ready")[0].status == "FAIL"

        # Bool-as-int pending_count: false must fail
        server.set_raw(
            "GET",
            "/ready",
            b'{"status":"ready","reason":null,"checks":{"database":{"status":"ok"},"migrations":{"status":"ok","pending_count":false,"unexpected_count":0}}}',
            content_type="application/json",
        )
        assert oracles.check_api_ready(f"{server.url}/ready")[0].status == "FAIL"

        # pending_count: 1 must fail
        server.set_json(
            "GET",
            "/ready",
            {
                "status": "ready",
                "reason": None,
                "checks": {
                    "database": {"status": "ok"},
                    "migrations": {
                        "status": "ok",
                        "pending_count": 1,
                        "unexpected_count": 0,
                    },
                },
            },
        )
        assert oracles.check_api_ready(f"{server.url}/ready")[0].status == "FAIL"

        # HTTP 503 must fail
        server.set_json("GET", "/ready", {"status": "not_ready"}, status=503)
        assert oracles.check_api_ready(f"{server.url}/ready")[0].status == "FAIL"


def test_real_postgres15_tenant_audit_and_heartbeat_negative_paths() -> None:
    _require_postgres_or_skip()
    oracles = _import_oracle_module()

    # Unset / SQLite URLs fail closed
    assert (
        oracles.check_tenant_integrity_audit(
            database_url="", python_bin=sys.executable, repo_root=REPO_ROOT
        ).status
        == "UNKNOWN"
    )
    assert (
        oracles.check_tenant_integrity_audit(
            database_url="sqlite+pysqlite:///tmp/foo.sqlite3",
            python_bin=sys.executable,
            repo_root=REPO_ROOT,
        ).status
        == "FAIL"
    )

    with TempPostgresCluster() as cluster:
        cluster.create_database("egp_lg_pg15_oracles")
        db_url = cluster.database_url("egp_lg_pg15_oracles")
        apply_migrations(database_url=db_url, migrations_dir=MIGRATIONS_DIR)

        # Clean DB -> tenant audit PASS, empty heartbeats -> UNKNOWN
        assert (
            oracles.check_tenant_integrity_audit(
                database_url=db_url,
                python_bin=sys.executable,
                repo_root=REPO_ROOT,
            ).status
            == "PASS"
        )
        assert (
            oracles.check_runtime_heartbeat(
                database_url=db_url, path_override=_pg_bin_path()
            ).status
            == "UNKNOWN"
        )
        assert (
            oracles.check_inbox_fleet_health(
                database_url=db_url, path_override=_pg_bin_path()
            ).status
            == "UNKNOWN"
        )

        # Embedded-only runtime heartbeat -> UNKNOWN (external filter excludes it)
        with connect(db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO crawler_runtime_heartbeats (
                        agent_id, runtime_mode, watcher_status, database_status,
                        blocker_code, profile_status, circuit_state, reported_at, updated_at
                    ) VALUES (
                        'embedded-1', 'embedded', 'running', 'connected',
                        NULL, 'ready', 'closed', NOW(), NOW()
                    )
                    """
                )
            conn.commit()
        assert (
            oracles.check_runtime_heartbeat(
                database_url=db_url, path_override=_pg_bin_path()
            ).status
            == "UNKNOWN"
        )

        # External blocked / open-circuit / stale / future-skew -> FAIL
        for label, sql in [
            (
                "blocked",
                "('ext-1','external','running','connected','profile_busy','ready','closed',NOW(),NOW())",
            ),
            (
                "open_circuit",
                "('ext-1','external','running','connected',NULL,'ready','open',NOW(),NOW())",
            ),
            (
                "profile_busy",
                "('ext-1','external','running','connected',NULL,'busy','closed',NOW(),NOW())",
            ),
            (
                "stale",
                "('ext-1','external','running','connected',NULL,'ready','closed',NOW() - INTERVAL '120 seconds',NOW())",
            ),
            (
                "future_skew",
                "('ext-1','external','running','connected',NULL,'ready','closed',NOW() + INTERVAL '120 seconds',NOW())",
            ),
        ]:
            with connect(db_url) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM crawler_runtime_heartbeats WHERE agent_id = 'ext-1'"
                    )
                    cur.execute(
                        "INSERT INTO crawler_runtime_heartbeats ("
                        "agent_id, runtime_mode, watcher_status, database_status, "
                        "blocker_code, profile_status, circuit_state, reported_at, updated_at"
                        f") VALUES {sql}"
                    )
                conn.commit()
            assert (
                oracles.check_runtime_heartbeat(
                    database_url=db_url, path_override=_pg_bin_path()
                ).status
                == "FAIL"
            ), f"expected FAIL for runtime heartbeat case {label}"

        # Inbox heartbeat: control-char spoofing in processor_id must NOT false-green;
        # stale (>120s) -> FAIL; fresh (100s) -> PASS; expired processing lease -> FAIL
        with connect(db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO crawler_agent_inbox_heartbeats (
                        processor_id, status, backlog_depth, last_outcome, reported_at, updated_at
                    ) VALUES (
                        E'p-spoof\trunning\t1.0\np-real', 'error', 0, 'error',
                        NOW() - INTERVAL '150 seconds', NOW()
                    )
                    """
                )
            conn.commit()
        assert (
            oracles.check_inbox_fleet_health(
                database_url=db_url, path_override=_pg_bin_path()
            ).status
            == "FAIL"
        )

        with connect(db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO crawler_agent_inbox_heartbeats (
                        processor_id, status, backlog_depth, last_outcome, reported_at, updated_at
                    ) VALUES
                        ('p-healthy', 'running', 0, 'idle', NOW() - INTERVAL '100 seconds', NOW()),
                        ('p-stopping', 'stopping', 0, 'idle', NOW() - INTERVAL '2 seconds', NOW())
                    """
                )
            conn.commit()
        assert (
            oracles.check_inbox_fleet_health(
                database_url=db_url, path_override=_pg_bin_path()
            ).status
            == "PASS"
        )

        # Insert an expired processing lease into crawler_agent_results -> FAIL
        with connect(db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO tenants (id, name, slug) VALUES "
                    "('11111111-1111-1111-1111-111111111111', 'T1', 't1'), "
                    "('22222222-2222-2222-2222-222222222222', 'T2', 't2')"
                )
                cur.execute(
                    "INSERT INTO crawl_profiles (id, tenant_id, name, profile_type) VALUES "
                    "('33333333-3333-3333-3333-333333333333', '11111111-1111-1111-1111-111111111111', 'P1', 'custom')"
                )
                cur.execute(
                    """
                    INSERT INTO discovery_jobs (
                        id, tenant_id, profile_id, profile_type, keyword, trigger_type,
                        live, job_status, attempt_count, next_attempt_at, execution_backend
                    ) VALUES (
                        '44444444-4444-4444-4444-444444444444',
                        '11111111-1111-1111-1111-111111111111',
                        '33333333-3333-3333-3333-333333333333',
                        'custom', 'kw', 'manual', TRUE, 'result_received', 1, NOW(), 'agent'
                    )
                    """
                )
                cur.execute(
                    """
                    INSERT INTO crawler_agent_results (
                        id, tenant_id, job_id, claim_token, contract_version,
                        idempotency_key, envelope, envelope_sha256, inbox_status,
                        processor_token, processing_expires_at
                    ) VALUES (
                        '55555555-5555-5555-5555-555555555555',
                        '11111111-1111-1111-1111-111111111111',
                        '44444444-4444-4444-4444-444444444444',
                        '66666666-6666-6666-6666-666666666666',
                        'v1', 'idem-1', '{}'::jsonb, repeat('a', 64), 'processing',
                        '77777777-7777-7777-7777-777777777777',
                        NOW() - INTERVAL '30 seconds'
                    )
                    """
                )
            conn.commit()
        assert (
            oracles.check_inbox_fleet_health(
                database_url=db_url, path_override=_pg_bin_path()
            ).status
            == "FAIL"
        )

        # Inject a cross-tenant mismatch (crawl_tasks.project_id -> projects) -> tenant_integrity_audit FAIL
        with connect(db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO projects (
                        id, tenant_id, canonical_project_id, project_name, project_state
                    ) VALUES (
                        '88888888-8888-8888-8888-888888888888',
                        '22222222-2222-2222-2222-222222222222',
                        'EGP-CROSS-1', 'Cross Tenant Proj', 'discovered'
                    )
                    """
                )
                cur.execute(
                    """
                    INSERT INTO crawl_runs (
                        id, tenant_id, profile_id, trigger_type, status
                    ) VALUES (
                        '99999999-9999-9999-9999-999999999999',
                        '11111111-1111-1111-1111-111111111111',
                        '33333333-3333-3333-3333-333333333333',
                        'manual', 'running'
                    )
                    """
                )
                cur.execute(
                    """
                    INSERT INTO crawl_tasks (
                        id, run_id, project_id, task_type, status
                    ) VALUES (
                        'aaaaaaaa-1111-1111-1111-111111111111',
                        '99999999-9999-9999-9999-999999999999',
                        '88888888-8888-8888-8888-888888888888',
                        'download', 'queued'
                    )
                    """
                )
            conn.commit()
        assert (
            oracles.check_tenant_integrity_audit(
                database_url=db_url,
                python_bin=sys.executable,
                repo_root=REPO_ROOT,
            ).status
            == "FAIL"
        )


def test_psql_failure_modes_and_secret_containment(tmp_path: Path) -> None:
    oracles = _import_oracle_module()
    secret_pw = "SuperSecretDbPass987654321"
    bin_dir = tmp_path / "bin"
    argv_log = tmp_path / "psql-argv.txt"
    _write_fake_bin(
        bin_dir,
        psql_script=(
            f"#!/usr/bin/env bash\n"
            f"printf '%s\\n' \"$@\" > {argv_log}\n"
            f"echo '0'\n"
            f"exit 1\n"
        ),
    )
    res = oracles.check_runtime_heartbeat(
        database_url=f"postgresql+psycopg://egp:{secret_pw}@127.0.0.1:5432/egp",
        path_override=f"{bin_dir}:{os.environ['PATH']}",
    )
    assert res.status == "FAIL"
    assert secret_pw not in res.detail
    captured_argv = argv_log.read_text(encoding="utf-8")
    assert secret_pw not in captured_argv
    assert "postgresql://" not in captured_argv


def test_chrome_pid_cap_and_browser_profile_dir_modes(tmp_path: Path) -> None:
    oracles = _import_oracle_module()
    bin_dir = tmp_path / "bin"

    # Failed ps -> FAIL
    _write_fake_bin(bin_dir, ps_script="#!/usr/bin/env bash\nexit 1\n")
    assert (
        oracles.check_chrome_pid_cap(
            pattern="Chrome.*remote-debugging-port",
            worker_count_cap=1,
            crawler_host_scope="local",
            path_override=f"{bin_dir}:{os.environ['PATH']}",
        ).status
        == "FAIL"
    )

    # Self-match exclusion + cap check
    _write_fake_bin(
        bin_dir,
        ps_script=(
            "#!/usr/bin/env bash\n"
            f'echo "{os.getpid()} python launch_gate_oracles.py Chrome --remote-debugging-port=9222"\n'
            'echo "42001 /usr/bin/Chrome --remote-debugging-port=9222"\n'
        ),
    )
    assert (
        oracles.check_chrome_pid_cap(
            pattern="Chrome.*remote-debugging-port",
            worker_count_cap=1,
            crawler_host_scope="local",
            path_override=f"{bin_dir}:{os.environ['PATH']}",
        ).status
        == "PASS"
    )

    # Invalid regex -> FAIL
    assert (
        oracles.check_chrome_pid_cap(
            pattern="[unclosed",
            worker_count_cap=1,
            crawler_host_scope="local",
            path_override=f"{bin_dir}:{os.environ['PATH']}",
        ).status
        == "FAIL"
    )

    # Remote host scope without remote evidence -> UNKNOWN
    assert (
        oracles.check_chrome_pid_cap(
            pattern="Chrome",
            worker_count_cap=1,
            crawler_host_scope="remote",
        ).status
        == "UNKNOWN"
    )
    assert (
        oracles.check_browser_profile_dir(
            profile_root=tmp_path / "profiles",
            profile_mode="per-run",
            crawler_host_scope="remote",
        ).status
        == "UNKNOWN"
    )

    # Per-run stale dir > 5 min -> FAIL
    profiles = tmp_path / "profiles"
    stale_dir = profiles / "run-old"
    stale_dir.mkdir(parents=True)
    old_ts = (datetime.now(UTC) - timedelta(minutes=10)).timestamp()
    os.utime(stale_dir, (old_ts, old_ts))
    assert (
        oracles.check_browser_profile_dir(
            profile_root=profiles,
            profile_mode="per-run",
            crawler_host_scope="local",
        ).status
        == "FAIL"
    )

    # Persistent profile mode: clean dir -> PASS, SingletonLock present -> FAIL
    persist = tmp_path / "persistent-profile"
    persist.mkdir()
    assert (
        oracles.check_browser_profile_dir(
            profile_root=persist,
            profile_mode="persistent",
            crawler_host_scope="local",
        ).status
        == "PASS"
    )
    (persist / "SingletonLock").write_text("locked", encoding="utf-8")
    assert (
        oracles.check_browser_profile_dir(
            profile_root=persist,
            profile_mode="persistent",
            crawler_host_scope="local",
        ).status
        == "FAIL"
    )


def test_release_identity_and_profile_topology_oracles(tmp_path: Path) -> None:
    oracles = _import_oracle_module()

    # Missing evidence -> UNKNOWN
    assert (
        oracles.verify_release_and_topology(
            profile="supervised-legacy",
            expected_release_sha=EXPECTED_SHA,
            runtime_evidence_path=None,
        ).status
        == "UNKNOWN"
    )

    # Shadow rejected for full-agent-beta
    beta_shadow = _valid_runtime_evidence(profile="full-agent-beta")
    beta_shadow["crawler_agent_protocol"] = "shadow"
    p_shadow = tmp_path / "beta-shadow.json"
    p_shadow.write_text(json.dumps(beta_shadow), encoding="utf-8")
    assert (
        oracles.verify_release_and_topology(
            profile="full-agent-beta",
            expected_release_sha=EXPECTED_SHA,
            runtime_evidence_path=p_shadow,
        ).status
        == "FAIL"
    )

    # Conflicting HTTP corroboration header fails closed
    valid_legacy = tmp_path / "legacy-valid.json"
    valid_legacy.write_text(
        json.dumps(_valid_runtime_evidence(profile="supervised-legacy")),
        encoding="utf-8",
    )
    assert (
        oracles.verify_release_and_topology(
            profile="supervised-legacy",
            expected_release_sha=EXPECTED_SHA,
            runtime_evidence_path=valid_legacy,
            corroborated_header_sha="d" * 40,
        ).status
        == "FAIL"
    )


def test_gc_c1_receipt_adversarial_matrix(tmp_path: Path) -> None:
    oracles = _import_oracle_module()
    m_sha = _manifest_sha256()

    # Valid receipt passes
    valid_path = tmp_path / "valid.json"
    valid_path.write_text(
        json.dumps(
            _valid_gc_c1_receipt(profile="supervised-legacy", manifest_sha256=m_sha)
        ),
        encoding="utf-8",
    )
    ok = oracles.verify_gc_c1_receipt(
        receipt_path=valid_path,
        profile="supervised-legacy",
        expected_release_sha=EXPECTED_SHA,
        target_deployment="prod-lightsail-bkk",
        verified_manifest_sha256=m_sha,
    )
    assert ok.status == "PASS"

    # Missing file -> UNKNOWN
    assert (
        oracles.verify_gc_c1_receipt(
            receipt_path=None,
            profile="supervised-legacy",
            expected_release_sha=EXPECTED_SHA,
            target_deployment="prod-lightsail-bkk",
            verified_manifest_sha256=m_sha,
        ).status
        == "UNKNOWN"
    )

    # Adversarial mutations must all FAIL
    mutations: list[tuple[str, Any]] = [
        ("wrong_schema_type", lambda d: d.__setitem__("schema_type", "other")),
        ("bool_schema_version", lambda d: d.__setitem__("schema_version", True)),
        ("wrong_gate", lambda d: d.__setitem__("gate", "GC-C2")),
        ("wrong_deployment", lambda d: d.__setitem__("target_deployment", "staging")),
        ("wrong_profile", lambda d: d.__setitem__("profile", "full-agent-beta")),
        ("wrong_release_sha", lambda d: d.__setitem__("release_sha", "e" * 40)),
        (
            "wrong_manifest_sha",
            lambda d: d.__setitem__("migration_manifest_sha256", "0" * 64),
        ),
        (
            "wrong_protocol",
            lambda d: d.__setitem__("completion_protocol_version", "v99"),
        ),
        ("inactive_state", lambda d: d.__setitem__("activation_state", "pending")),
        (
            "issued_before_activated",
            lambda d: d.__setitem__(
                "issued_at",
                (datetime.now(UTC) - timedelta(hours=2))
                .isoformat()
                .replace("+00:00", "Z"),
            ),
        ),
        (
            "stale_issued_at",
            lambda d: (
                d.__setitem__(
                    "activated_at",
                    (datetime.now(UTC) - timedelta(days=5))
                    .isoformat()
                    .replace("+00:00", "Z"),
                ),
                d.__setitem__(
                    "issued_at",
                    (datetime.now(UTC) - timedelta(days=4))
                    .isoformat()
                    .replace("+00:00", "Z"),
                ),
            ),
        ),
        (
            "fence_unverified",
            lambda d: d["old_promoter_fence"].__setitem__("verified", False),
        ),
        (
            "unknown_writers",
            lambda d: d["old_promoter_fence"].__setitem__("unknown_writers", 1),
        ),
        (
            "bypass_permitted",
            lambda d: d["old_promoter_fence"].__setitem__("bypass_permitted", True),
        ),
        (
            "missing_role",
            lambda d: d["old_promoter_fence"].__setitem__("inventoried_roles", ["api"]),
        ),
        (
            "bypass_guard",
            lambda d: d["backout"].__setitem__("bypass_guard_permitted", True),
        ),
        (
            "missing_compat_ref",
            lambda d: d["backout"].__setitem__("compatibility_evidence_ref", ""),
        ),
        (
            "admissions_off_with_compat_sha",
            lambda d: d["backout"].__setitem__("mode", "admissions_off"),
        ),
        ("missing_security_signoff", lambda d: d["signoffs"].pop("security")),
        (
            "unapproved_signoff",
            lambda d: d["signoffs"]["security"].__setitem__("decision", "pending"),
        ),
    ]
    for name, mutator in mutations:
        data = _valid_gc_c1_receipt(profile="supervised-legacy", manifest_sha256=m_sha)
        mutator(data)
        p = tmp_path / f"bad-{name}.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        result = oracles.verify_gc_c1_receipt(
            receipt_path=p,
            profile="supervised-legacy",
            expected_release_sha=EXPECTED_SHA,
            target_deployment="prod-lightsail-bkk",
            verified_manifest_sha256=m_sha,
        )
        assert result.status == "FAIL", f"expected FAIL for GC-C1 mutation {name}"


def test_black_box_migration_manifest_gate_with_custom_dir(tmp_path: Path) -> None:
    oracles = _import_oracle_module()
    custom_dir = tmp_path / "migrations"
    custom_dir.mkdir()
    sql_file = custom_dir / "001_custom.sql"
    sql_file.write_text("SELECT 1;\n", encoding="utf-8")
    digest = hashlib.sha256(sql_file.read_bytes()).hexdigest()
    manifest_file = custom_dir / "manifest.sha256"
    manifest_file.write_text(f"{digest}  001_custom.sql\n", encoding="utf-8")

    ok_res, verified_sha = oracles.check_migration_manifest(
        migrations_dir=custom_dir,
        python_bin=sys.executable,
        repo_root=REPO_ROOT,
    )
    assert ok_res.status == "PASS"
    assert verified_sha == hashlib.sha256(manifest_file.read_bytes()).hexdigest()

    # Mutate SQL file -> black-box checker fails
    sql_file.write_text("SELECT 2;\n", encoding="utf-8")
    bad_res, bad_sha = oracles.check_migration_manifest(
        migrations_dir=custom_dir,
        python_bin=sys.executable,
        repo_root=REPO_ROOT,
    )
    assert bad_res.status == "FAIL"
    assert bad_sha is None


def test_mandatory_gate_inventory_and_cli_exit_codes(tmp_path: Path) -> None:
    oracles = _import_oracle_module()

    # Missing mandatory gate -> exit 1
    code, failures = oracles.evaluate_gate_inventory(
        profile="supervised-legacy",
        results={"api_live": oracles.GateResult("api_live", "PASS", "ok")},
        probe_admission_requested=False,
    )
    assert code == 1
    assert "api_ready" in failures

    # Invalid profile on CLI -> exit 2
    proc = subprocess.run(
        ["bash", str(SCRIPT_PATH), "--profile", "nonexistent-profile"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2

    # Legacy --bearer on CLI argv rejected -> exit 2
    proc_bearer = subprocess.run(
        ["bash", str(SCRIPT_PATH), "--probe-admission", "--bearer", "leaked-token"],
        capture_output=True,
        text=True,
    )
    assert proc_bearer.returncode == 2


def test_admission_probe_safety_strict_codes_and_out_of_tree_invocation(
    tmp_path: Path,
) -> None:
    oracles = _import_oracle_module()
    bearer_secret = "SecretBearerTokenXYZ987"
    bearer_file = tmp_path / "bearer.txt"
    bearer_file.write_text(bearer_secret + "\n", encoding="utf-8")
    tenant_id = "11111111-1111-1111-1111-111111111111"

    with _StubServer() as server:
        # First POST fails (500) -> MUST NOT send second POST
        server.set_sequence(
            "POST",
            "/v1/rules/recrawl",
            [(500, {"Content-Type": "application/json"}, b'{"detail":"err"}')],
        )
        r1 = oracles.run_admission_probe(
            api_url=server.url,
            tenant_id=tenant_id,
            bearer_token=bearer_secret,
        )
        assert r1.status == "FAIL"
        assert bearer_secret not in r1.detail
        assert len(server.requests) == 1

        # Second POST returns 429 with wrong code (queued_keyword_limit_exceeded) -> FAIL
        server.requests.clear()
        server.set_sequence(
            "POST",
            "/v1/rules/recrawl",
            [
                (
                    202,
                    {"Content-Type": "application/json"},
                    b'{"request_id":"req-1","queued_job_count":1}',
                ),
                (
                    429,
                    {"Content-Type": "application/json"},
                    b'{"code":"queued_keyword_limit_exceeded","detail":"limit"}',
                ),
            ],
        )
        r2 = oracles.run_admission_probe(
            api_url=server.url,
            tenant_id=tenant_id,
            bearer_token=bearer_secret,
        )
        assert r2.status == "FAIL"

        # Valid 202 + request_id followed by 429 + code=run_admission_queued -> PASS
        server.requests.clear()
        server.set_sequence(
            "POST",
            "/v1/rules/recrawl",
            [
                (
                    202,
                    {"Content-Type": "application/json"},
                    b'{"request_id":"req-2","queued_job_count":1}',
                ),
                (
                    429,
                    {"Content-Type": "application/json"},
                    b'{"code":"run_admission_queued","detail":"queued"}',
                ),
            ],
        )
        r3 = oracles.run_admission_probe(
            api_url=server.url,
            tenant_id=tenant_id,
            bearer_token=bearer_secret,
        )
        assert r3.status == "PASS"
        assert bearer_secret not in r3.detail

        # End-to-end: when a prereq fails, --probe-admission MUST NOT send any POST
        server.requests.clear()
        _install_default_api_routes(server)
        # Missing DB/evidence/receipt -> prereqs fail -> 0 POSTs, secret never leaked
        proc = subprocess.run(
            [
                "bash",
                str(SCRIPT_PATH),
                "--probe-admission",
                "--tenant-id",
                tenant_id,
                "--bearer-file",
                str(bearer_file),
            ],
            cwd=str(tmp_path),  # Out-of-tree invocation portability check!
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(tmp_path),
                "API_URL": server.url,
                "EGP_BROWSER_PROFILE_ROOT": str(tmp_path / "missing"),
                "CHROME_PID_PATTERN": "no-such-chrome-12345",
            },
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 1
        assert bearer_secret not in proc.stdout
        assert bearer_secret not in proc.stderr
        post_requests = [req for req in server.requests if req[0] == "POST"]
        assert post_requests == []
        # Verify urlparse sanity for out-of-tree execution
        assert urlparse(server.url).scheme == "http"


def test_qcheck_hardening_regressions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import http.client

    oracles = _import_oracle_module()
    m_sha = _manifest_sha256()

    # 1. Multiline bearer token & argv --bearer (including direct python & post---) never leak
    multiline_secret = "SecretLineOneXYZ\nSecretLineTwoABC"
    r_bad = oracles.run_admission_probe(
        api_url="http://127.0.0.1:1",
        tenant_id="11111111-1111-1111-1111-111111111111",
        bearer_token=multiline_secret,
    )
    assert r_bad.status == "FAIL"
    assert "SecretLineOneXYZ" not in r_bad.detail
    assert "SecretLineTwoABC" not in r_bad.detail

    p_py = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "launch_gate_oracles.py"),
            "--bearer=ArgvSecret999",
        ],
        capture_output=True,
        text=True,
    )
    assert p_py.returncode == 2
    assert "ArgvSecret999" not in p_py.stdout + p_py.stderr

    p_dash = subprocess.run(
        ["bash", str(SCRIPT_PATH), "--", "--bearer=ArgvSecret888"],
        capture_output=True,
        text=True,
    )
    assert p_dash.returncode == 2
    assert "ArgvSecret888" not in p_dash.stdout + p_dash.stderr

    # 2. Mutually exclusive CLI flags exit 2; unsupported completion protocol exits 2
    p_mutex = subprocess.run(
        [
            "bash",
            str(SCRIPT_PATH),
            "--worker-metrics-url",
            "http://127.0.0.1:9100/metrics",
            "--worker-metrics-file",
            str(tmp_path / "m.prom"),
        ],
        capture_output=True,
        text=True,
    )
    assert p_mutex.returncode == 2
    p_proto = subprocess.run(
        ["bash", str(SCRIPT_PATH), "--expected-completion-protocol", "legacy-v0"],
        capture_output=True,
        text=True,
    )
    assert p_proto.returncode == 2

    # 3. Real .egp-crawl.lock flock detection + unlocked file allowed + per_run alias + symlink fail
    persist = tmp_path / "persist-flock"
    persist.mkdir()
    handle = acquire_profile_lock(persist)
    try:
        assert (
            oracles.check_browser_profile_dir(
                profile_root=persist,
                profile_mode="persistent",
                crawler_host_scope="local",
            ).status
            == "FAIL"
        )
    finally:
        release_profile_lock(handle)
    assert (persist / ".egp-crawl.lock").exists()
    assert (
        oracles.check_browser_profile_dir(
            profile_root=persist,
            profile_mode="persistent",
            crawler_host_scope="local",
        ).status
        == "PASS"
    )
    assert oracles._normalize_profile_mode("per_run") == "per-run"
    per_run_sym = tmp_path / "per-run-sym"
    per_run_sym.mkdir()
    target_dir = tmp_path / "outside-dir"
    target_dir.mkdir()
    (per_run_sym / "link").symlink_to(target_dir)
    assert (
        oracles.check_browser_profile_dir(
            profile_root=per_run_sym,
            profile_mode="per-run",
            crawler_host_scope="local",
        ).status
        == "FAIL"
    )

    # 4. Linux lowercase playwright chrome + xvfb-run wrapper exclusion under default pattern
    bin_dir = tmp_path / "bin-linux"
    _write_fake_bin(
        bin_dir,
        ps_script=(
            "#!/usr/bin/env bash\n"
            "echo '5001 /bin/sh /usr/bin/xvfb-run -a /ms-playwright/chromium-1140/chrome-linux64/chrome --remote-debugging-port=9222'\n"
            "echo '5002 /ms-playwright/chromium-1140/chrome-linux64/chrome --no-sandbox --remote-debugging-port=9222'\n"
            "echo '5003 /ms-playwright/chromium-1140/chrome-linux64/chrome --type=renderer --remote-debugging-port=9222'\n"
        ),
    )
    assert (
        oracles.check_chrome_pid_cap(
            pattern=oracles.DEFAULT_CHROME_PID_PATTERN,
            worker_count_cap=1,
            crawler_host_scope="local",
            path_override=f"{bin_dir}:{os.environ['PATH']}",
        ).status
        == "PASS"
    )
    _write_fake_bin(
        bin_dir,
        ps_script=(
            "#!/usr/bin/env bash\n"
            "echo '5002 /ms-playwright/chromium-1140/chrome-linux64/chrome --remote-debugging-port=9222'\n"
            "echo '5004 /ms-playwright/chromium-1140/chrome-linux64/chrome --remote-debugging-port=9223'\n"
        ),
    )
    assert (
        oracles.check_chrome_pid_cap(
            pattern=oracles.DEFAULT_CHROME_PID_PATTERN,
            worker_count_cap=1,
            crawler_host_scope="local",
            path_override=f"{bin_dir}:{os.environ['PATH']}",
        ).status
        == "FAIL"
    )

    # 5. Prometheus double-space # TYPE, untyped negative, summary negative, wrong metric type, sum() cap, multi-sample release_info
    for bad_prom in (
        "# TYPE egp_egp_request_total counter\n#  TYPE egp_egp_request_total gauge\negp_egp_request_total 1\n",
        "egp_discovery_inflight_runs -5\n",
        "# TYPE egp_rate_limiter_wait_seconds summary\negp_rate_limiter_wait_seconds_count -1\n",
    ):
        with pytest.raises(oracles.PrometheusParseError):
            oracles.parse_prometheus_exposition(bad_prom)

    wrong_type = oracles.parse_prometheus_exposition(
        "# TYPE egp_rate_limiter_wait_seconds summary\n"
        "egp_rate_limiter_wait_seconds_count 2\n"
        "egp_rate_limiter_wait_seconds_sum 1.0\n"
        "# TYPE egp_discovery_inflight_runs gauge\n"
        'egp_discovery_inflight_runs{worker="1"} 1\n'
        'egp_discovery_inflight_runs{worker="2"} 1\n'
    )
    w_res = oracles.evaluate_worker_metric_gates(
        worker_metrics_parsed=wrong_type,
        worker_metrics_error=None,
        worker_count_cap=2,
        max_concurrent_runs_cap=1,
        profile="supervised-legacy",
    )
    assert w_res["rate_limiter_wait"].status == "FAIL"
    assert w_res["inflight_runs_cap"].status == "FAIL"

    multi_info = oracles.parse_prometheus_exposition(
        "# TYPE egp_release_info gauge\n"
        f'egp_release_info{{release_sha="{EXPECTED_SHA}"}} 1\n'
        'egp_release_info{release_sha="' + ("f" * 40) + '"} 1\n'
    )
    shas = oracles._extract_release_metric_shas(multi_info)
    assert len(shas) == 2

    # 6. GC-C1 self-referential backout SHA & protocol allowlist & unexpected nested keys
    self_backout = _valid_gc_c1_receipt(
        profile="supervised-legacy", manifest_sha256=m_sha
    )
    self_backout["backout"]["compatible_release_sha"] = EXPECTED_SHA
    p_self = tmp_path / "self-backout.json"
    p_self.write_text(json.dumps(self_backout), encoding="utf-8")
    assert (
        oracles.verify_gc_c1_receipt(
            receipt_path=p_self,
            profile="supervised-legacy",
            expected_release_sha=EXPECTED_SHA,
            target_deployment="prod-lightsail-bkk",
            verified_manifest_sha256=m_sha,
        ).status
        == "FAIL"
    )
    assert (
        oracles.verify_gc_c1_receipt(
            receipt_path=p_self,
            profile="supervised-legacy",
            expected_release_sha=EXPECTED_SHA,
            target_deployment="prod-lightsail-bkk",
            verified_manifest_sha256=m_sha,
            expected_completion_protocol="legacy-v0",
        ).status
        == "FAIL"
    )

    # 7. libpq TLS param forwarding & unknown param rejection & child env scrubbing
    env_dump = tmp_path / "psql-env.txt"
    bin_tls = tmp_path / "bin-tls"
    _write_fake_bin(
        bin_tls,
        psql_script=f"#!/usr/bin/env bash\nenv > {env_dump}\necho 'null'\n",
    )
    monkeypatch.setenv("LAUNCH_GATE_PROBE_BEARER", "LeakCheckBearer123")
    res_tls = oracles.check_runtime_heartbeat(
        database_url="postgresql://egp:pw@127.0.0.1:5432/egp?sslmode=verify-full&sslrootcert=/etc/ca.pem&channel_binding=require",
        path_override=f"{bin_tls}:{os.environ['PATH']}",
    )
    assert res_tls.status == "UNKNOWN"
    dumped = env_dump.read_text(encoding="utf-8")
    assert "PGSSLMODE=verify-full" in dumped
    assert "PGSSLROOTCERT=/etc/ca.pem" in dumped
    assert "PGCHANNELBINDING=require" in dumped
    assert "LeakCheckBearer123" not in dumped

    # 8. CLI --api-url flag overrides default localhost:8000 for /live, /ready, /metrics
    with _StubServer() as server:
        _install_default_api_routes(server)
        p_api = subprocess.run(
            ["bash", str(SCRIPT_PATH), "--api-url", server.url, "--json"],
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(tmp_path),
                "EGP_BROWSER_PROFILE_ROOT": str(tmp_path / "missing"),
            },
            capture_output=True,
            text=True,
        )
        assert p_api.returncode == 1
        parsed_out = json.loads(p_api.stdout)
        gate_map = {g["gate_id"]: g["status"] for g in parsed_out["gates"]}
        assert gate_map["api_live"] == "PASS"
        assert gate_map["api_ready"] == "PASS"
        assert gate_map["api_metrics"] == "PASS"

    # 9. http.client.HTTPException is caught cleanly without traceback
    def _boom_open(*args: object, **kwargs: object) -> object:
        raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr(oracles.urllib.request.OpenerDirector, "open", _boom_open)
    assert oracles.check_api_live("http://127.0.0.1:8000/live").status == "FAIL"


def test_bt9_metrics_token_isolated_to_api_metrics_and_scrubbed_from_child_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.launch_gate_oracles as oracles

    secret_token = "metrics-scrape-secret-isolation-token-9876543210"
    token_file = tmp_path / "metrics.token"
    token_file.write_text(f"{secret_token}\n", encoding="utf-8")

    # 1. Both shell wrapper and python CLI reject --metrics-token on argv (exit 2)
    for bad_flag in (
        ["--metrics-token", secret_token],
        [f"--metrics-token={secret_token}"],
    ):
        p_sh = subprocess.run(
            ["bash", str(SCRIPT_PATH), *bad_flag],
            capture_output=True,
            text=True,
        )
        assert p_sh.returncode == 2
        assert "--metrics-token" in p_sh.stderr
        assert secret_token not in p_sh.stdout
        assert secret_token not in p_sh.stderr

        p_py = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts/launch_gate_oracles.py"),
                *bad_flag,
            ],
            capture_output=True,
            text=True,
        )
        assert p_py.returncode == 2

    # 2. _scrubbed_child_env strips EGP_METRICS_SCRAPE_TOKEN and *_METRICS_TOKEN / *_SCRAPE_TOKEN
    monkeypatch.setenv("EGP_METRICS_SCRAPE_TOKEN", secret_token)
    monkeypatch.setenv("CUSTOM_METRICS_TOKEN", "custom-secret-1")
    monkeypatch.setenv("ALT_SCRAPE_TOKEN", "custom-secret-2")
    scrubbed = oracles._scrubbed_child_env()
    assert "EGP_METRICS_SCRAPE_TOKEN" not in scrubbed
    assert "CUSTOM_METRICS_TOKEN" not in scrubbed
    assert "ALT_SCRAPE_TOKEN" not in scrubbed

    # 3. Separate API & worker stub servers: Bearer token sent ONLY to API metrics_url,
    # NEVER to worker_metrics_url, and NEVER echoed in stdout/stderr.
    api_auth_seen: list[str | None] = []
    worker_auth_seen: list[str | None] = []

    class _AuthRecordingHandler(http.server.BaseHTTPRequestHandler):
        auth_log: list[str | None] = []
        expected_token: str | None = None
        body_bytes: bytes = b""

        def do_GET(self) -> None:  # noqa: N802
            auth = self.headers.get("Authorization")
            self.auth_log.append(auth)
            if self.path == "/live":
                payload = json.dumps({"status": "ok"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)
                return
            if self.path == "/ready":
                payload = json.dumps({"status": "ready"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)
                return
            if self.path == "/metrics":
                if self.expected_token is not None:
                    if auth != f"Bearer {self.expected_token}":
                        self.send_response(403)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(b'{"detail":"forbidden"}')
                        return
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.end_headers()
                self.wfile.write(self.body_bytes)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    class _ApiHandler(_AuthRecordingHandler):
        auth_log = api_auth_seen
        expected_token = secret_token
        body_bytes = _render_api_metrics().encode("utf-8")

    class _WorkerHandler(_AuthRecordingHandler):
        auth_log = worker_auth_seen
        expected_token = None
        body_bytes = _render_worker_metrics().encode("utf-8")

    api_srv = socketserver.TCPServer(("127.0.0.1", 0), _ApiHandler)
    worker_srv = socketserver.TCPServer(("127.0.0.1", 0), _WorkerHandler)
    api_thread = threading.Thread(target=api_srv.serve_forever, daemon=True)
    worker_thread = threading.Thread(target=worker_srv.serve_forever, daemon=True)
    api_thread.start()
    worker_thread.start()
    try:
        api_port = api_srv.server_address[1]
        worker_port = worker_srv.server_address[1]
        p = subprocess.run(
            [
                "bash",
                str(SCRIPT_PATH),
                "--api-url",
                f"http://127.0.0.1:{api_port}",
                "--metrics-token-file",
                str(token_file),
                "--worker-metrics-url",
                f"http://127.0.0.1:{worker_port}/metrics",
                "--json",
            ],
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(tmp_path),
                "EGP_BROWSER_PROFILE_ROOT": str(tmp_path / "missing"),
            },
            capture_output=True,
            text=True,
        )
        assert p.returncode == 1  # missing DB/evidence, but metrics gates ran
        assert secret_token not in p.stdout
        assert secret_token not in p.stderr
        parsed_out = json.loads(p.stdout)
        gate_map = {g["gate_id"]: g["status"] for g in parsed_out["gates"]}
        assert gate_map["api_metrics"] == "PASS"
        assert f"Bearer {secret_token}" in api_auth_seen
        assert worker_auth_seen == [None], (
            f"worker_metrics_url must never receive API metrics token, saw {worker_auth_seen}"
        )
    finally:
        api_srv.shutdown()
        worker_srv.shutdown()
        api_srv.server_close()
        worker_srv.server_close()
