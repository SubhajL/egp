from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from tests.support.app_factory import create_test_app as create_app
from egp_worker import main as worker_main


EXPECTED_METRIC_NAMES = {
    "egp_api_http_requests_total",
    "egp_api_http_request_duration_seconds",
    "egp_worker_jobs_total",
    "egp_worker_job_duration_seconds",
    "egp_dispatch_duration_seconds",
    "egp_worker_subprocess_count",
    "egp_egp_request_total",
    "egp_rate_limiter_wait_seconds",
    "egp_project_upsert_conflicts_total",
    "egp_document_upsert_conflicts_total",
    "egp_document_capture_attempts_total",
    "egp_discovery_queue_depth",
    "egp_discovery_dispatch_total",
    "egp_discovery_inflight_runs",
    "egp_discovery_keyword_scans_total",
    "egp_discovery_rows_scanned_total",
    "egp_discovery_eligible_rows_total",
    "egp_discovery_anomalies_total",
    "egp_discovery_header_signature_drift_total",
}


@pytest.fixture
def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


METRICS_TEST_TOKEN = "observability-test-metrics-token-0123456789"


def _create_client(
    tmp_path: Path,
    *,
    auth_required: bool = False,
    metrics_scrape_token: str | None = METRICS_TEST_TOKEN,
) -> TestClient:
    return TestClient(
        create_app(
            artifact_root=tmp_path,
            database_url=f"sqlite+pysqlite:///{tmp_path / 'observability.sqlite3'}",
            jwt_secret="observability-test-secret",
            payment_callback_secret="observability-callback-secret",
            auth_required=auth_required,
            metrics_scrape_token=metrics_scrape_token,
        )
    )


def _metric_output() -> str:
    from egp_observability.metrics import render_prometheus_metrics

    return render_prometheus_metrics()[0].decode("utf-8")


def test_metrics_endpoint_exposes_pr01_metric_names(tmp_path: Path) -> None:
    from egp_observability.metrics import reset_metrics_for_tests

    reset_metrics_for_tests()
    client = _create_client(tmp_path)

    response = client.get(
        "/metrics",
        headers={"Authorization": f"Bearer {METRICS_TEST_TOKEN}"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers.get("cache-control") == "no-store"
    for metric_name in EXPECTED_METRIC_NAMES:
        assert metric_name in response.text


def test_metrics_endpoint_counts_api_requests(tmp_path: Path) -> None:
    from egp_observability.metrics import reset_metrics_for_tests

    reset_metrics_for_tests()
    client = _create_client(tmp_path)

    health_response = client.get("/health")
    metrics_response = client.get(
        "/metrics",
        headers={"Authorization": f"Bearer {METRICS_TEST_TOKEN}"},
    )

    assert health_response.status_code == 200
    assert metrics_response.status_code == 200
    assert (
        'egp_api_http_requests_total{method="GET",path="/health",status_class="2xx"} 1.0'
        in (metrics_response.text)
    )


def test_metrics_endpoint_requires_scrape_token_and_rejects_unauthenticated(
    tmp_path: Path,
) -> None:
    from egp_observability.metrics import reset_metrics_for_tests

    reset_metrics_for_tests()
    unconfigured = _create_client(
        tmp_path / "unconfigured",
        auth_required=True,
        metrics_scrape_token="",
    )
    assert unconfigured.get("/metrics").status_code == 503

    client = _create_client(tmp_path / "configured", auth_required=True)
    assert client.get("/metrics").status_code == 401
    assert (
        client.get(
            "/metrics", headers={"Authorization": "Bearer wrong-token"}
        ).status_code
        == 403
    )
    assert client.options("/metrics").status_code == 405
    assert client.get("/metrics/").status_code == 404

    ok = client.get(
        "/metrics",
        headers={"Authorization": f"Bearer {METRICS_TEST_TOKEN}"},
    )
    assert ok.status_code == 200
    assert "egp_api_http_requests_total" in ok.text
    head_ok = client.head(
        "/metrics",
        headers={"Authorization": f"Bearer {METRICS_TEST_TOKEN}"},
    )
    assert head_ok.status_code == 200
    assert head_ok.content == b""


def test_worker_main_records_successful_command_metrics(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from egp_observability.metrics import reset_metrics_for_tests

    reset_metrics_for_tests()

    worker_main.main('{"command":"noop"}')

    assert json.loads(capsys.readouterr().out) == {
        "service": "worker",
        "status": "idle",
    }
    metrics_text = _metric_output()
    assert 'egp_worker_jobs_total{command="noop",outcome="success"} 1.0' in metrics_text


def test_worker_main_records_failed_command_metrics() -> None:
    from egp_observability.metrics import reset_metrics_for_tests

    reset_metrics_for_tests()

    with pytest.raises(ValueError, match="Unsupported worker command"):
        worker_main.main('{"command":"unsupported"}')

    metrics_text = _metric_output()
    assert (
        'egp_worker_jobs_total{command="unsupported",outcome="error"} 1.0'
        in metrics_text
    )


def test_document_upsert_conflict_metric_records_resolved_outcome() -> None:
    from egp_observability.metrics import (
        record_document_upsert_conflict,
        reset_metrics_for_tests,
    )

    reset_metrics_for_tests()

    record_document_upsert_conflict(outcome="resolved")

    assert (
        'egp_document_upsert_conflicts_total{outcome="resolved"} 1.0'
        in _metric_output()
    )


def test_document_capture_attempt_metric_records_non_success_status() -> None:
    from egp_observability.metrics import (
        record_document_capture_attempt,
        reset_metrics_for_tests,
    )

    reset_metrics_for_tests()

    record_document_capture_attempt(status="failed")

    assert (
        'egp_document_capture_attempts_total{outcome="non_success",status="failed"} 1.0'
        in _metric_output()
    )


def test_egp_request_and_rate_limiter_metric_helpers_record_outcomes() -> None:
    from egp_observability.metrics import (
        observe_rate_limiter_wait,
        record_egp_request,
        reset_metrics_for_tests,
    )

    reset_metrics_for_tests()

    record_egp_request(outcome="429")
    observe_rate_limiter_wait(duration_seconds=0.25)

    metrics_text = _metric_output()
    assert 'egp_egp_request_total{outcome="429"} 1.0' in metrics_text
    assert "egp_rate_limiter_wait_seconds_count 1.0" in metrics_text
    assert "egp_rate_limiter_wait_seconds_sum 0.25" in metrics_text


def test_discovery_scan_summary_metric_helper_records_counts() -> None:
    from egp_observability.metrics import (
        record_discovery_scan_summary,
        reset_metrics_for_tests,
    )

    reset_metrics_for_tests()

    record_discovery_scan_summary(
        outcome="anomaly", reason="no_eligible_rows", rows_scanned=5, eligible=0
    )

    text = _metric_output()
    assert (
        'egp_discovery_keyword_scans_total{outcome="anomaly",reason="no_eligible_rows"} 1.0'
        in text
    )
    assert 'egp_discovery_rows_scanned_total{outcome="anomaly"} 5.0' in text
    assert 'egp_discovery_eligible_rows_total{outcome="anomaly"} 0.0' in text


def test_discovery_anomaly_metric_helper_records_reason() -> None:
    from egp_observability.metrics import (
        record_discovery_anomaly,
        reset_metrics_for_tests,
    )

    reset_metrics_for_tests()

    record_discovery_anomaly(reason="no_eligible_rows")

    assert (
        'egp_discovery_anomalies_total{reason="no_eligible_rows"} 1.0'
        in _metric_output()
    )


def test_discovery_header_signature_drift_metric_increments() -> None:
    from egp_observability.metrics import (
        record_discovery_header_signature_drift,
        reset_metrics_for_tests,
    )

    reset_metrics_for_tests()

    record_discovery_header_signature_drift()

    assert "egp_discovery_header_signature_drift_total 1.0" in _metric_output()


def test_record_discovery_keyword_scan_translates_anomaly_summary() -> None:
    from egp_observability.metrics import (
        record_discovery_keyword_scan,
        reset_metrics_for_tests,
    )

    reset_metrics_for_tests()

    record_discovery_keyword_scan(
        {
            "outcome": "anomaly",
            "reason_code": "no_eligible_rows",
            "rows_scanned": 3,
            "eligible": 0,
            "header_signature_drift": True,
        }
    )

    text = _metric_output()
    assert (
        'egp_discovery_keyword_scans_total{outcome="anomaly",reason="no_eligible_rows"} 1.0'
        in text
    )
    assert 'egp_discovery_anomalies_total{reason="no_eligible_rows"} 1.0' in text
    assert 'egp_discovery_anomalies_total{reason="header_signature_drift"} 1.0' in text
    assert "egp_discovery_header_signature_drift_total 1.0" in text


def test_record_discovery_keyword_scan_ok_records_no_anomaly() -> None:
    from egp_observability.metrics import (
        record_discovery_keyword_scan,
        reset_metrics_for_tests,
    )

    reset_metrics_for_tests()

    record_discovery_keyword_scan(
        {"outcome": "ok", "reason_code": "ok", "rows_scanned": 4, "eligible": 4}
    )

    text = _metric_output()
    assert 'egp_discovery_keyword_scans_total{outcome="ok",reason="ok"} 1.0' in text
    assert 'egp_discovery_rows_scanned_total{outcome="ok"} 4.0' in text
    assert 'egp_discovery_eligible_rows_total{outcome="ok"} 4.0' in text
    # An OK scan must not emit any anomaly sample (HELP/TYPE lines are fine).
    assert "egp_discovery_anomalies_total{" not in text
    assert "egp_discovery_header_signature_drift_total 1.0" not in text


def test_record_discovery_keyword_scan_whitelists_unknown_labels() -> None:
    # Scan dicts come from persisted (untrusted) JSON — unknown outcome/reason
    # values must collapse to "unknown" to bound Prometheus cardinality.
    from egp_observability.metrics import (
        record_discovery_keyword_scan,
        reset_metrics_for_tests,
    )

    reset_metrics_for_tests()

    record_discovery_keyword_scan(
        {
            "outcome": "weird-outcome",
            "reason_code": "totally-bogus-reason",
            "rows_scanned": 1,
            "eligible": 0,
        }
    )

    text = _metric_output()
    assert (
        'egp_discovery_keyword_scans_total{outcome="unknown",reason="unknown"} 1.0'
        in text
    )
    assert 'egp_discovery_anomalies_total{reason="unknown"} 1.0' in text


def test_grafana_dashboard_json_validates(repo_root: Path) -> None:
    dashboard_path = repo_root / "infrastructure" / "grafana" / "dashboard.json"

    dashboard = json.loads(dashboard_path.read_text())
    serialized = json.dumps(dashboard)

    assert dashboard["title"] == "e-GP Observability Baseline"
    for metric_name in EXPECTED_METRIC_NAMES:
        assert metric_name in serialized


def test_grafana_alert_rules_yaml_validates(repo_root: Path) -> None:
    alerts_path = repo_root / "infrastructure" / "grafana" / "alerts.yml"
    raw_alerts = alerts_path.read_text(encoding="utf-8")
    alerts = yaml.safe_load(raw_alerts)
    assert isinstance(alerts, dict) and isinstance(alerts.get("groups"), list)

    group_names = [group["name"] for group in alerts["groups"]]
    assert group_names == [
        "egp-observability",
        "egp-executor-drain-health",
        "egp-discovery-native-tunnel",
    ]

    rules_by_name: dict[str, dict[str, object]] = {}
    for group in alerts["groups"]:
        for rule in group.get("rules", []):
            name = rule["alert"]
            assert name not in rules_by_name, f"duplicate alert rule name: {name}"
            rules_by_name[name] = rule

    expected_alerts = {
        # Group 1: egp-observability
        "EGPMetricsScrapeFailures",
        "EGPExecutorDrainHealthMetricsMissing",
        "EGPExecutorDrainHealthUnavailable",
        "EGPExecutorDrainHealthScrapeSlow",
        "EGPApiP99LatencyRegression",
        "EGPApiHigh5xxRate",
        "EGPAlertmanagerDown",
        # Group 2: egp-executor-drain-health
        "EGPExecutorDeadWithBacklog",
        "EGPExecutorWedged",
        "EGPExecutorDeadIdle",
        "EGPExecutorStalled",
        "EGPExecutorDrainStateUnknown",
        "EGPExecutorTerminalizationImbalance",
        "EGPExecutorQueueCountTruncated",
        # Group 3: egp-discovery-native-tunnel
        "EGPDiscoveryNativeDatabaseUnreachable",
        "EGPDiscoveryNativeBlockerActive",
        "EGPDiscoveryNativeProfileStuckBusy",
        "EGPDiscoveryNativeCircuitOpen",
        "EGPDiscoveryNativeProfileOperatorActionRequired",
        "EGPDiscoveryUnexpectedExternalHeartbeat",
        "EGPDiscoveryDurableRunProgressStalled",
        "EGPDiscoveryDurableRunsFailing",
    }
    assert set(rules_by_name.keys()) == expected_alerts

    forbidden_unexported_counters = (
        "egp_worker_jobs_total",
        "egp_worker_subprocess_count",
        "egp_egp_request_total",
        "egp_document_capture_attempts_total",
        "egp_discovery_keyword_scans_total",
        "egp_discovery_rows_scanned_total",
        "egp_discovery_eligible_rows_total",
        "egp_discovery_anomalies_total",
        "egp_discovery_header_signature_drift_total",
    )
    forbidden_annotation_tokens = (
        "tenant_id",
        "job_id",
        "run_id",
        "webhook_url",
        "metrics_token",
        "password",
        "authorization",
    )

    all_exprs: list[str] = []
    for alert_name, rule in rules_by_name.items():
        expr = str(rule.get("expr", ""))
        assert expr.strip(), f"{alert_name} missing expr"
        assert rule.get("for"), f"{alert_name} missing for duration"
        labels = rule.get("labels") or {}
        assert isinstance(labels, dict)
        assert labels.get("severity") in {"critical", "warning"}, (
            f"{alert_name} invalid severity: {labels.get('severity')!r}"
        )
        annotations = rule.get("annotations") or {}
        assert isinstance(annotations, dict)
        assert str(annotations.get("summary", "")).strip(), (
            f"{alert_name} missing summary"
        )
        assert str(annotations.get("description", "")).strip(), (
            f"{alert_name} missing description"
        )
        assert 'job="egp-api"' not in expr, (
            f"{alert_name} uses broken job='egp-api' selector"
        )
        if alert_name == "EGPAlertmanagerDown":
            assert 'job="alertmanager"' in expr
        else:
            assert 'job="egp_api"' in expr, f"{alert_name} must pin job='egp_api'"
        for forbidden in forbidden_unexported_counters:
            assert forbidden not in expr, (
                f"{alert_name} must not alert on unexported worker/process counter {forbidden}"
            )
        metadata_blob = json.dumps(
            {"labels": labels, "annotations": annotations}
        ).lower()
        for sensitive in forbidden_annotation_tokens:
            assert sensitive not in metadata_blob, (
                f"{alert_name} labels/annotations must not reference {sensitive!r}"
            )
        all_exprs.append(expr)

    combined_exprs = "\n".join(all_exprs)
    for required_metric in (
        "egp_api_http_requests_total",
        "egp_api_http_request_duration_seconds_bucket",
        "egp_executor_drain_health_unavailable",
        "egp_executor_drain_health_scrape_duration_seconds",
        "egp_executor_expected",
        "egp_executor_drain_state",
        "egp_executor_heartbeat_usable",
        "egp_executor_queue_backlog",
        "egp_executor_stale_leases",
        "egp_executor_terminalization_imbalance",
        "egp_executor_queue_count_truncated",
        "egp_discovery_native_database_status",
        "egp_discovery_native_blocker_active",
        "egp_discovery_native_circuit_state",
        "egp_discovery_native_profile_status",
        "egp_discovery_unexpected_external_heartbeat_active",
        "egp_discovery_durable_active_runs",
        "egp_discovery_durable_last_run_activity_timestamp_seconds",
        "egp_discovery_durable_runs_recent",
    ):
        assert required_metric in combined_exprs, (
            f"rebased alerts.yml must evaluate exported metric {required_metric}"
        )

    # All discovery-scoped rules must respect egp_executor_expected == 1.
    for discovery_rule in (
        "EGPDiscoveryUnexpectedExternalHeartbeat",
        "EGPDiscoveryDurableRunProgressStalled",
        "EGPDiscoveryDurableRunsFailing",
    ):
        expr = str(rules_by_name[discovery_rule]["expr"])
        assert (
            'egp_executor_expected{job="egp_api", executor="discovery_legacy"} == 1'
            in expr
        ), f"{discovery_rule} must gate on expected discovery_legacy executor"
