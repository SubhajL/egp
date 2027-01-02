"""Drift & container-validator tests for the observability stack (PR-E / PR-4A-L / PR-4B-L).

Validates:
1. ``docker-compose.monitoring.yml`` defines Prometheus + Alertmanager + Grafana
   with pinned image tags, loopback-only ``127.0.0.1`` ports, named volumes,
   Docker Compose secrets (``egp_metrics_token`` and ``egp_alert_webhook_url``),
   zero cross-overlay ``depends_on``, and Grafana alerting disabled.
2. ``deploy/prometheus.yml`` loads canonical ``/etc/prometheus/alerts.yml``,
   routes firing/resolved alerts to ``alertmanager:9093``, scrapes ``egp_api``
   with Bearer secret auth, and scrapes ``alertmanager:9093``.
3. ``deploy/alertmanager.yml`` configures one private webhook receiver reading
   ``url_file: /run/secrets/egp_alert_webhook_url`` with ``send_resolved: true``,
   ``follow_redirects: false``, zero plaintext URLs, and 5 modern
   ``source_matchers`` / ``target_matchers`` inhibition rules.
4. Grafana provisioning & byte-identical dashboards cover both legacy baseline
   metrics and ``PR-4A-L`` operational drain-health metrics with zero competing
   Grafana alerting configuration.
5. Real container validators (``caddy validate``, ``promtool check config``,
   ``promtool check rules``, ``promtool test rules``, ``amtool check-config``,
   and ``docker compose ... config -q``) pass against unmodified repo files
   (hard-required when ``CI=true`` or ``EGP_REQUIRE_OBSERVABILITY_DOCKER_TESTS=1``).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from egp_observability.metrics import EXPECTED_METRIC_NAMES

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_BASE = REPO_ROOT / "docker-compose.yml"
COMPOSE_MONITORING = REPO_ROOT / "docker-compose.monitoring.yml"
PROMETHEUS_CONFIG = REPO_ROOT / "deploy" / "prometheus.yml"
ALERTMANAGER_CONFIG = REPO_ROOT / "deploy" / "alertmanager.yml"
CANONICAL_ALERTS = REPO_ROOT / "infrastructure" / "grafana" / "alerts.yml"
ALERTS_UNIT_TESTS = REPO_ROOT / "infrastructure" / "grafana" / "alerts_test.yml"
GRAFANA_DS_CONFIG = (
    REPO_ROOT / "deploy" / "grafana" / "provisioning" / "datasources" / "prometheus.yml"
)
GRAFANA_DASH_PROVIDER = (
    REPO_ROOT / "deploy" / "grafana" / "provisioning" / "dashboards" / "dashboards.yml"
)
GRAFANA_ALERTING_DIR = REPO_ROOT / "deploy" / "grafana" / "provisioning" / "alerting"
DEPLOYED_DASHBOARD = (
    REPO_ROOT / "deploy" / "grafana" / "dashboards" / "egp-overview.json"
)
CANONICAL_DASHBOARD = REPO_ROOT / "infrastructure" / "grafana" / "dashboard.json"
ENV_TEMPLATE = REPO_ROOT / "deploy" / ".env.production.example"
OBSERVABILITY_DOC = REPO_ROOT / "docs" / "OBSERVABILITY.md"
LAUNCH_DOC = REPO_ROOT / "docs" / "LIGHTSAIL_LOW_COST_LAUNCH.md"
SECRET_ROTATION_DOC = REPO_ROOT / "docs" / "SECRET_ROTATION.md"

EXPECTED_MONITORING_SERVICES = ("prometheus", "alertmanager", "grafana")

EXPECTED_PR4AL_DASHBOARD_METRICS = (
    "egp_executor_drain_state",
    "egp_executor_expected",
    "egp_executor_drain_health_unavailable",
    "egp_executor_drain_health_scrape_error",
    "egp_executor_drain_health_scrape_duration_seconds",
    "egp_executor_heartbeat_age_seconds",
    "egp_executor_heartbeat_usable",
    "egp_executor_heartbeat_stale",
    "egp_executor_queue_backlog",
    "egp_executor_oldest_due_work_age_seconds",
    "egp_executor_stale_leases",
    "egp_executor_terminalization_imbalance",
    "egp_executor_queue_count_truncated",
    "egp_discovery_native_database_status",
    "egp_discovery_native_blocker_active",
    "egp_discovery_native_circuit_state",
    "egp_discovery_native_profile_status",
    "egp_discovery_unexpected_external_heartbeat_active",
    "egp_discovery_durable_active_runs",
    "egp_discovery_durable_runs_recent",
    "egp_discovery_durable_last_run_activity_timestamp_seconds",
)


def _load_compose(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _docker_tests_required() -> bool:
    return (
        os.environ.get("CI", "").strip().lower() == "true"
        or os.environ.get("EGP_REQUIRE_OBSERVABILITY_DOCKER_TESTS", "").strip() == "1"
    )


def _require_docker_or_skip() -> None:
    if shutil.which("docker") is None:
        if _docker_tests_required():
            pytest.fail(
                "docker CLI is required when CI=true or EGP_REQUIRE_OBSERVABILITY_DOCKER_TESTS=1"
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


def _container_user_flag() -> str:
    return f"{os.getuid()}:{os.getgid()}"


# ---------------------------------------------------------------------------
# Compose overlay structure
# ---------------------------------------------------------------------------


def test_monitoring_compose_defines_required_services() -> None:
    assert COMPOSE_MONITORING.exists(), f"missing {COMPOSE_MONITORING}"
    overlay = _load_compose(COMPOSE_MONITORING)
    services = overlay.get("services", {})
    assert set(services.keys()) == set(EXPECTED_MONITORING_SERVICES)
    for name in EXPECTED_MONITORING_SERVICES:
        assert services[name].get("restart") == "unless-stopped", (
            f"{name} must set restart: unless-stopped"
        )


def test_monitoring_compose_uses_pinned_image_tags() -> None:
    overlay = _load_compose(COMPOSE_MONITORING)
    services = overlay["services"]
    expected_images = {
        "prometheus": "prom/prometheus:v3.11.3",
        "alertmanager": "prom/alertmanager:v0.31.1",
        "grafana": "grafana/grafana:11.4.0",
    }
    for name, expected_image in expected_images.items():
        image = str(services[name]["image"])
        assert ":" in image and not image.endswith(":latest"), (
            f"{name} image must be pinned, got {image!r}"
        )
        assert image == expected_image, (
            f"{name} expected {expected_image!r}, got {image!r}"
        )


def test_monitoring_compose_binds_to_loopback_only() -> None:
    overlay = _load_compose(COMPOSE_MONITORING)
    services = overlay["services"]
    expected_ports = {
        "prometheus": ["127.0.0.1:9090:9090"],
        "alertmanager": ["127.0.0.1:9093:9093"],
        "grafana": ["127.0.0.1:3000:3000"],
    }
    for name, svc in services.items():
        ports = svc.get("ports")
        assert isinstance(ports, list) and ports, (
            f"{name} must declare explicit loopback ports"
        )
        for port in ports:
            assert str(port).startswith("127.0.0.1:"), (
                f"{name} port {port!r} must bind to 127.0.0.1 only "
                "(no public exposure; SSH tunnel pattern)"
            )
        assert ports == expected_ports[name]


def test_monitoring_compose_uses_named_volumes() -> None:
    overlay = _load_compose(COMPOSE_MONITORING)
    volumes = overlay.get("volumes", {})
    expected_vols = {
        "prometheus": "egp_prometheus_data",
        "alertmanager": "egp_alertmanager_data",
        "grafana": "egp_grafana_data",
    }
    services = overlay["services"]
    for svc_name, vol_name in expected_vols.items():
        assert vol_name in volumes
        svc_volumes = " ".join(services[svc_name].get("volumes", []))
        assert f"{vol_name}:" in svc_volumes


def test_monitoring_compose_mounts_rules_and_configures_flags() -> None:
    overlay = _load_compose(COMPOSE_MONITORING)
    services = overlay["services"]

    prom_vols = services["prometheus"].get("volumes", [])
    assert "./deploy/prometheus.yml:/etc/prometheus/prometheus.yml:ro" in prom_vols
    assert (
        "./infrastructure/grafana/alerts.yml:/etc/prometheus/alerts.yml:ro" in prom_vols
    )
    prom_cmd = services["prometheus"].get("command", [])
    for flag in (
        "--config.file=/etc/prometheus/prometheus.yml",
        "--storage.tsdb.path=/prometheus",
        "--storage.tsdb.retention.time=14d",
        "--web.external-url=http://127.0.0.1:9090",
    ):
        assert flag in prom_cmd, f"prometheus missing required flag {flag!r}"

    am_vols = services["alertmanager"].get("volumes", [])
    assert "./deploy/alertmanager.yml:/etc/alertmanager/alertmanager.yml:ro" in am_vols
    assert "egp_alertmanager_data:/alertmanager" in am_vols
    am_cmd = services["alertmanager"].get("command", [])
    for flag in (
        "--config.file=/etc/alertmanager/alertmanager.yml",
        "--storage.path=/alertmanager",
        "--cluster.listen-address=",
        "--web.external-url=http://127.0.0.1:9093",
    ):
        assert flag in am_cmd, f"alertmanager missing required flag {flag!r}"

    am_secrets = services["alertmanager"].get("secrets", [])
    assert am_secrets == ["egp_alert_webhook_url"]
    top_secrets = overlay.get("secrets", {})
    assert top_secrets.get("egp_alert_webhook_url") == {
        "environment": "EGP_ALERT_WEBHOOK_URL"
    }


def test_monitoring_compose_grafana_requires_admin_password_env() -> None:
    raw = COMPOSE_MONITORING.read_text(encoding="utf-8")
    assert "EGP_GRAFANA_ADMIN_PASSWORD" in raw, (
        "monitoring overlay must reference EGP_GRAFANA_ADMIN_PASSWORD"
    )
    assert "${EGP_GRAFANA_ADMIN_PASSWORD:?" in raw, (
        "Grafana admin password must be REQUIRED (`:?` interpolation), "
        "not silently defaulted"
    )


def test_monitoring_compose_grafana_disables_anon_signup_and_alerting() -> None:
    overlay = _load_compose(COMPOSE_MONITORING)
    env = overlay["services"]["grafana"].get("environment", {})
    if isinstance(env, list):
        env = dict(item.split("=", 1) for item in env)
    assert str(env.get("GF_USERS_ALLOW_SIGN_UP", "")).lower() in {"false", "0"}, (
        "GF_USERS_ALLOW_SIGN_UP must be disabled in production"
    )
    assert str(env.get("GF_AUTH_ANONYMOUS_ENABLED", "")).lower() in {"false", "0"}, (
        "GF_AUTH_ANONYMOUS_ENABLED must be disabled in production"
    )
    assert str(env.get("GF_UNIFIED_ALERTING_ENABLED", "")).lower() == "false", (
        "GF_UNIFIED_ALERTING_ENABLED must be explicitly disabled (single Alertmanager topology)"
    )
    assert "GF_ALERTING_ENABLED" not in env, (
        "obsolete GF_ALERTING_ENABLED (removed in Grafana 11) must not be set"
    )
    assert not GRAFANA_ALERTING_DIR.exists(), (
        "deploy/grafana/provisioning/alerting must not exist under single Alertmanager topology"
    )


def test_monitoring_compose_has_no_cross_overlay_depends_on() -> None:
    overlay = _load_compose(COMPOSE_MONITORING)
    for name, svc in overlay["services"].items():
        assert "depends_on" not in svc, (
            f"{name} must not declare depends_on in the overlay"
        )


# ---------------------------------------------------------------------------
# Prometheus & Alertmanager config
# ---------------------------------------------------------------------------


def test_prometheus_config_parses_and_loads_rules_and_alertmanager() -> None:
    assert PROMETHEUS_CONFIG.exists()
    parsed = yaml.safe_load(PROMETHEUS_CONFIG.read_text(encoding="utf-8"))
    assert "scrape_configs" in parsed
    assert parsed.get("rule_files") == ["/etc/prometheus/alerts.yml"]

    alertmanagers = parsed.get("alerting", {}).get("alertmanagers", [])
    am_targets = [
        target
        for am in alertmanagers
        for sc in am.get("static_configs", [])
        for target in sc.get("targets", [])
    ]
    assert "alertmanager:9093" in am_targets, (
        f"prometheus alerting must route to alertmanager:9093, got {am_targets}"
    )

    am_jobs = [
        job for job in parsed["scrape_configs"] if job.get("job_name") == "alertmanager"
    ]
    assert len(am_jobs) == 1
    scrape_targets = [
        target
        for sc in am_jobs[0].get("static_configs", [])
        for target in sc.get("targets", [])
    ]
    assert "alertmanager:9093" in scrape_targets


def test_prometheus_config_scrapes_api() -> None:
    parsed = yaml.safe_load(PROMETHEUS_CONFIG.read_text(encoding="utf-8"))
    api_jobs = [
        job for job in parsed["scrape_configs"] if job.get("job_name") == "egp_api"
    ]
    assert len(api_jobs) == 1
    assert api_jobs[0].get("metrics_path") == "/metrics"
    targets = [
        target
        for sc in api_jobs[0].get("static_configs", [])
        for target in sc.get("targets", [])
    ]
    assert "api:8000" in targets, (
        f"egp_api job must target api:8000 (Compose service-name DNS), got {targets}"
    )


def test_prometheus_config_scrape_interval_is_15s() -> None:
    parsed = yaml.safe_load(PROMETHEUS_CONFIG.read_text(encoding="utf-8"))
    assert parsed.get("global", {}).get("scrape_interval") == "15s"
    assert parsed.get("global", {}).get("scrape_timeout") == "10s"
    assert parsed.get("global", {}).get("evaluation_interval") == "15s"


def test_prometheus_config_authenticates_with_mounted_metrics_secret() -> None:
    parsed = yaml.safe_load(PROMETHEUS_CONFIG.read_text(encoding="utf-8"))
    api_jobs = [
        job for job in parsed["scrape_configs"] if job.get("job_name") == "egp_api"
    ]
    assert len(api_jobs) == 1
    assert api_jobs[0].get("metrics_path") == "/metrics"
    auth = api_jobs[0].get("authorization") or {}
    assert auth.get("type") == "Bearer"
    assert auth.get("credentials_file") == "/run/secrets/egp_metrics_token"

    overlay = _load_compose(COMPOSE_MONITORING)
    prom_secrets = overlay["services"]["prometheus"].get("secrets", [])
    assert prom_secrets == ["egp_metrics_token"]
    top_secrets = overlay.get("secrets", {})
    assert top_secrets.get("egp_metrics_token") == {
        "environment": "EGP_METRICS_SCRAPE_TOKEN"
    }


def test_alertmanager_config_uses_url_file_secret_and_modern_inhibit_rules() -> None:
    assert ALERTMANAGER_CONFIG.exists(), f"missing {ALERTMANAGER_CONFIG}"
    raw = ALERTMANAGER_CONFIG.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    assert isinstance(parsed, dict)

    assert parsed.get("global", {}).get("resolve_timeout") == "5m"
    route = parsed.get("route") or {}
    assert route.get("receiver") == "egp-ops-webhook"
    assert route.get("group_by") == ["alertname", "executor", "severity"]

    receivers = parsed.get("receivers") or []
    assert [r.get("name") for r in receivers] == ["egp-ops-webhook"]
    webhook_configs = receivers[0].get("webhook_configs") or []
    assert len(webhook_configs) == 1
    wh = webhook_configs[0]
    assert "url" not in wh, "alertmanager.yml must never embed plaintext webhook url:"
    assert wh.get("url_file") == "/run/secrets/egp_alert_webhook_url"
    assert wh.get("send_resolved") is True
    assert (wh.get("http_config") or {}).get("follow_redirects") is False
    assert "http://" not in raw and "https://" not in raw, (
        "deploy/alertmanager.yml must contain zero literal HTTP(S) URLs"
    )

    inhibit_rules = parsed.get("inhibit_rules") or []
    assert len(inhibit_rules) == 5
    legacy_keys = {"source_match", "target_match", "source_match_re", "target_match_re"}
    for rule in inhibit_rules:
        assert not (set(rule.keys()) & legacy_keys), (
            f"inhibit_rule must use modern source_matchers/target_matchers: {rule}"
        )
        assert isinstance(rule.get("source_matchers"), list) and rule["source_matchers"]
        assert isinstance(rule.get("target_matchers"), list) and rule["target_matchers"]
        assert isinstance(rule.get("equal"), list) and rule["equal"]

    expected_inhibit_specs = [
        (
            ['alertname="EGPMetricsScrapeFailures"'],
            ['alertname!="EGPMetricsScrapeFailures"'],
            ["job"],
        ),
        (
            ['alertname="EGPExecutorDrainHealthUnavailable"'],
            [
                'alertname=~"EGPExecutor(DeadWithBacklog|Wedged|DeadIdle|Stalled|DrainStateUnknown|TerminalizationImbalance|QueueCountTruncated|DrainHealthScrapeSlow)|EGPDiscovery.*"'
            ],
            ["job", "instance"],
        ),
        (
            ['alertname="EGPExecutorDeadWithBacklog"'],
            ['alertname=~"EGPExecutor(Wedged|DeadIdle|DrainStateUnknown)"'],
            ["job", "instance", "executor"],
        ),
        (
            ['alertname="EGPExecutorTerminalizationImbalance"'],
            ['alertname=~"EGPExecutor(Stalled|Wedged)"'],
            ["job", "instance", "executor"],
        ),
        (
            ['alertname="EGPDiscoveryNativeDatabaseUnreachable"'],
            ['alertname=~"EGPExecutor(DeadIdle|Wedged)"'],
            ["job", "instance", "executor"],
        ),
    ]
    actual_inhibit_specs = [
        (rule["source_matchers"], rule["target_matchers"], rule["equal"])
        for rule in inhibit_rules
    ]
    assert actual_inhibit_specs == expected_inhibit_specs


def test_caddyfile_blocks_public_metrics_before_reverse_proxy() -> None:
    caddyfile = REPO_ROOT / "deploy" / "caddy" / "Caddyfile"
    text = caddyfile.read_text(encoding="utf-8")
    deny_matcher = "@blocked_metrics path /metrics /metrics/*"
    deny_rule = "respond @blocked_metrics 403"
    proxy_rule = "reverse_proxy api:8000"
    assert deny_matcher in text
    assert deny_rule in text
    assert text.index(deny_matcher) < text.index(deny_rule) < text.index(proxy_rule)


def test_alerts_unit_test_suite_covers_all_22_rules_with_recovery() -> None:
    assert CANONICAL_ALERTS.exists()
    assert ALERTS_UNIT_TESTS.exists(), f"missing {ALERTS_UNIT_TESTS}"

    alerts_doc = yaml.safe_load(CANONICAL_ALERTS.read_text(encoding="utf-8"))
    defined_alerts = {
        rule["alert"]
        for group in alerts_doc.get("groups", [])
        for rule in group.get("rules", [])
    }
    assert len(defined_alerts) == 22

    test_doc = yaml.safe_load(ALERTS_UNIT_TESTS.read_text(encoding="utf-8"))
    assert test_doc.get("rule_files") == ["alerts.yml"]
    assert test_doc.get("evaluation_interval") == "15s"

    tests_list = test_doc.get("tests") or []
    assert tests_list, "alerts_test.yml must define test groups"

    fired_alerts: set[str] = set()
    recovered_alerts: set[str] = set()
    for test_group in tests_list:
        seen_firing_in_group: set[str] = set()
        for item in test_group.get("alert_rule_test") or []:
            alertname = item.get("alertname")
            assert alertname in defined_alerts, (
                f"alerts_test.yml alert_rule_test references unknown/missing alertname: {alertname!r}"
            )
            exp_alerts = item.get("exp_alerts") or []
            if exp_alerts:
                fired_alerts.add(alertname)
                seen_firing_in_group.add(alertname)
            elif alertname in seen_firing_in_group:
                recovered_alerts.add(alertname)

    missing_firing = defined_alerts - fired_alerts
    assert missing_firing == set(), (
        f"alerts_test.yml missing positive firing coverage for: {sorted(missing_firing)}"
    )
    missing_recovery = defined_alerts - recovered_alerts
    assert missing_recovery == set(), (
        f"alerts_test.yml missing ordered firing->recovery trajectory for: {sorted(missing_recovery)}"
    )


def test_caddy_promtool_and_amtool_validate_configs_and_rules(tmp_path: Path) -> None:
    _require_docker_or_skip()
    for required_file in (
        PROMETHEUS_CONFIG,
        CANONICAL_ALERTS,
        ALERTS_UNIT_TESTS,
        ALERTMANAGER_CONFIG,
    ):
        assert required_file.is_file(), (
            f"required config/test file missing: {required_file}"
        )
    user_flag = _container_user_flag()

    caddy_check = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-e",
            "EGP_API_DOMAIN=api.example.com",
            "-e",
            "EGP_APP_DOMAIN=app.example.com",
            "-v",
            f"{REPO_ROOT / 'deploy/caddy/Caddyfile'}:/etc/caddy/Caddyfile:ro",
            "caddy:2-alpine",
            "caddy",
            "validate",
            "--config",
            "/etc/caddy/Caddyfile",
            "--adapter",
            "caddyfile",
        ],
        capture_output=True,
        text=True,
    )
    assert caddy_check.returncode == 0, (
        f"caddy validate failed:\nstdout={caddy_check.stdout}\nstderr={caddy_check.stderr}"
    )

    dummy_token = tmp_path / "egp_metrics_token"
    dummy_token.write_text("dummy-validation-token\n", encoding="utf-8")
    dummy_token.chmod(0o600)

    prom_config_check = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--user",
            user_flag,
            "--entrypoint",
            "promtool",
            "-v",
            f"{PROMETHEUS_CONFIG}:/etc/prometheus/prometheus.yml:ro",
            "-v",
            f"{CANONICAL_ALERTS}:/etc/prometheus/alerts.yml:ro",
            "-v",
            f"{dummy_token}:/run/secrets/egp_metrics_token:ro",
            "prom/prometheus:v3.11.3",
            "check",
            "config",
            "/etc/prometheus/prometheus.yml",
        ],
        capture_output=True,
        text=True,
    )
    assert prom_config_check.returncode == 0, (
        f"promtool check config failed:\nstdout={prom_config_check.stdout}\n"
        f"stderr={prom_config_check.stderr}"
    )

    prom_rules_check = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--user",
            user_flag,
            "--entrypoint",
            "promtool",
            "-v",
            f"{CANONICAL_ALERTS}:/etc/prometheus/alerts.yml:ro",
            "prom/prometheus:v3.11.3",
            "check",
            "rules",
            "/etc/prometheus/alerts.yml",
        ],
        capture_output=True,
        text=True,
    )
    assert prom_rules_check.returncode == 0, (
        f"promtool check rules failed:\nstdout={prom_rules_check.stdout}\n"
        f"stderr={prom_rules_check.stderr}"
    )

    prom_rules_test = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--user",
            user_flag,
            "--entrypoint",
            "promtool",
            "-v",
            f"{CANONICAL_ALERTS}:/etc/prometheus/alerts.yml:ro",
            "-v",
            f"{ALERTS_UNIT_TESTS}:/etc/prometheus/alerts_test.yml:ro",
            "prom/prometheus:v3.11.3",
            "test",
            "rules",
            "/etc/prometheus/alerts_test.yml",
        ],
        capture_output=True,
        text=True,
    )
    assert prom_rules_test.returncode == 0, (
        f"promtool test rules failed:\nstdout={prom_rules_test.stdout}\n"
        f"stderr={prom_rules_test.stderr}"
    )

    dummy_webhook = tmp_path / "egp_alert_webhook_url"
    dummy_webhook.write_text(
        "https://alerts.example.invalid/amtool-check\n", encoding="utf-8"
    )
    dummy_webhook.chmod(0o600)

    am_check = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--user",
            user_flag,
            "--entrypoint",
            "amtool",
            "-v",
            f"{ALERTMANAGER_CONFIG}:/etc/alertmanager/alertmanager.yml:ro",
            "-v",
            f"{dummy_webhook}:/run/secrets/egp_alert_webhook_url:ro",
            "prom/alertmanager:v0.31.1",
            "check-config",
            "/etc/alertmanager/alertmanager.yml",
        ],
        capture_output=True,
        text=True,
    )
    assert am_check.returncode == 0, (
        f"amtool check-config failed:\nstdout={am_check.stdout}\nstderr={am_check.stderr}"
    )


# ---------------------------------------------------------------------------
# Grafana provisioning
# ---------------------------------------------------------------------------


def test_grafana_datasource_provisioning_parses() -> None:
    assert GRAFANA_DS_CONFIG.exists()
    parsed = yaml.safe_load(GRAFANA_DS_CONFIG.read_text(encoding="utf-8"))
    assert parsed.get("apiVersion") == 1
    assert isinstance(parsed.get("datasources"), list) and parsed["datasources"]


def test_grafana_datasource_points_at_prometheus() -> None:
    parsed = yaml.safe_load(GRAFANA_DS_CONFIG.read_text(encoding="utf-8"))
    prom_sources = [
        ds for ds in parsed["datasources"] if ds.get("type") == "prometheus"
    ]
    assert prom_sources, "expected a prometheus-type datasource"
    assert prom_sources[0]["url"] == "http://prometheus:9090", (
        f"datasource URL must use Compose service-name DNS, "
        f"got {prom_sources[0]['url']!r}"
    )


def test_grafana_dashboard_provider_parses() -> None:
    assert GRAFANA_DASH_PROVIDER.exists()
    parsed = yaml.safe_load(GRAFANA_DASH_PROVIDER.read_text(encoding="utf-8"))
    assert parsed.get("apiVersion") == 1
    providers = parsed.get("providers") or []
    assert providers, "expected at least one dashboard provider"
    paths = {p.get("options", {}).get("path") for p in providers}
    assert "/var/lib/grafana/dashboards" in paths, (
        f"provider must point at /var/lib/grafana/dashboards, got {paths}"
    )

    # Cross-file parity: docker-compose.monitoring.yml must mount deploy/grafana/dashboards
    # at the exact container path configured in dashboards.yml.
    overlay = _load_compose(COMPOSE_MONITORING)
    grafana_vols = overlay["services"]["grafana"].get("volumes", [])
    assert (
        "./deploy/grafana/dashboards:/var/lib/grafana/dashboards:ro" in grafana_vols
    ), (
        "docker-compose.monitoring.yml grafana dashboard mount must match "
        f"dashboards.yml options.path (/var/lib/grafana/dashboards), got {grafana_vols}"
    )


# ---------------------------------------------------------------------------
# Dashboard JSON
# ---------------------------------------------------------------------------


def test_dashboard_json_is_valid_and_covers_baseline_and_pr4al_metrics() -> None:
    assert DEPLOYED_DASHBOARD.exists()
    payload = json.loads(DEPLOYED_DASHBOARD.read_text(encoding="utf-8"))
    assert payload.get("title") == "e-GP Observability Baseline"
    panels = payload.get("panels", [])
    assert isinstance(panels, list) and len(panels) >= 19, (
        f"dashboard must have >= 19 panels, got {len(panels)}"
    )

    panel_ids = [p.get("id") for p in panels]
    assert panel_ids == list(range(1, len(panels) + 1)), (
        f"dashboard panel IDs must be unique sequential 1..N, got {panel_ids}"
    )

    all_target_exprs = [
        str(target.get("expr", ""))
        for panel in panels
        for target in panel.get("targets", [])
    ]
    joined_all = "\n".join(all_target_exprs)
    for metric_name in EXPECTED_METRIC_NAMES:
        assert metric_name in joined_all, (
            f"dashboard missing baseline EXPECTED_METRIC_NAMES entry {metric_name}"
        )

    new_panels = [p for p in panels if p["id"] >= 14]
    assert len(new_panels) >= 6
    new_exprs: list[str] = []
    for panel in new_panels:
        targets = panel.get("targets") or []
        assert targets, f"panel {panel['id']} must define targets"
        for target in targets:
            expr = str(target.get("expr", ""))
            assert 'job="egp_api"' in expr, (
                f"panel {panel['id']} target expr must pin job='egp_api': {expr!r}"
            )
            assert str(target.get("legendFormat", "")).strip(), (
                f"panel {panel['id']} target must declare legendFormat"
            )
            new_exprs.append(expr)

    joined_new = "\n".join(new_exprs)
    for pr4al_metric in EXPECTED_PR4AL_DASHBOARD_METRICS:
        assert pr4al_metric in joined_new, (
            f"dashboard panels 14+ missing PR-4A-L operational metric {pr4al_metric}"
        )


def test_deployed_dashboard_matches_canonical_source() -> None:
    assert CANONICAL_DASHBOARD.exists(), (
        f"canonical dashboard missing: {CANONICAL_DASHBOARD}"
    )
    assert DEPLOYED_DASHBOARD.exists(), (
        f"deployed dashboard missing: {DEPLOYED_DASHBOARD}"
    )
    canonical_bytes = CANONICAL_DASHBOARD.read_bytes()
    deployed_bytes = DEPLOYED_DASHBOARD.read_bytes()
    assert canonical_bytes == deployed_bytes, (
        "dashboard drift: "
        f"{DEPLOYED_DASHBOARD.relative_to(REPO_ROOT)} is not byte-identical to "
        f"{CANONICAL_DASHBOARD.relative_to(REPO_ROOT)}. "
        "Run: cp infrastructure/grafana/dashboard.json deploy/grafana/dashboards/egp-overview.json"
    )


# ---------------------------------------------------------------------------
# End-to-end Compose validation
# ---------------------------------------------------------------------------


def test_compose_with_monitoring_overlay_validates() -> None:
    _require_docker_or_skip()
    completed = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(ENV_TEMPLATE),
            "-f",
            str(COMPOSE_BASE),
            "-f",
            str(COMPOSE_MONITORING),
            "config",
            "-q",
        ],
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, (
        f"docker compose config -q failed:\nstdout={completed.stdout}\n"
        f"stderr={completed.stderr}"
    )


# ---------------------------------------------------------------------------
# Docs coverage
# ---------------------------------------------------------------------------


def test_observability_and_launch_docs_cover_alertmanager_safe_rollout_and_rotation() -> (
    None
):
    assert OBSERVABILITY_DOC.exists()
    assert LAUNCH_DOC.exists()
    assert SECRET_ROTATION_DOC.exists()

    obs_text = OBSERVABILITY_DOC.read_text(encoding="utf-8")
    launch_text = LAUNCH_DOC.read_text(encoding="utf-8")
    rot_text = SECRET_ROTATION_DOC.read_text(encoding="utf-8")

    # Core observability runbook checks
    assert "ssh -L" in obs_text
    assert "Grafana Cloud" in obs_text
    assert "127.0.0.1:3000" in obs_text or "127.0.0.1:3001" in obs_text
    assert "127.0.0.1:9093" in obs_text
    assert "EGP_ALERT_WEBHOOK_URL" in obs_text
    assert "/-/ready" in obs_text
    assert "OP-3" in obs_text
    assert "promtool test rules" in obs_text
    assert "amtool check-config" in obs_text
    assert "up -d --no-deps prometheus alertmanager grafana" in obs_text
    assert "up -d api prometheus grafana" not in obs_text
    assert "up -d api prometheus alertmanager grafana" not in obs_text

    # Launch guide checks (promoted-release-safe monitoring bring-up)
    assert "EGP_ALERT_WEBHOOK_URL" in launch_text
    assert "up -d --no-deps prometheus alertmanager grafana" in launch_text
    assert "up -d api prometheus grafana" not in launch_text
    assert "up -d api prometheus alertmanager grafana" not in launch_text
    assert "/-/ready" in launch_text

    # Secret rotation checks (force-recreate + --no-deps for Compose environment-backed secrets)
    assert "EGP_METRICS_SCRAPE_TOKEN" in rot_text
    assert "EGP_ALERT_WEBHOOK_URL" in rot_text
    assert "--force-recreate" in rot_text
    assert "--no-deps --force-recreate api" in obs_text
    assert "--no-deps --force-recreate api" in rot_text
    assert "--no-deps --force-recreate api" in launch_text
    assert "release_compose.sh" in rot_text
    assert "EGP_ALERT_WEBHOOK_URL='%s'" in obs_text
    assert "EGP_ALERT_WEBHOOK_URL='%s'" in launch_text
    assert "EGP_ALERT_WEBHOOK_URL='%s'" in rot_text

    # Every secret-writing sudo tee line in docs must suppress stdout
    for doc_path in (OBSERVABILITY_DOC, LAUNCH_DOC, SECRET_ROTATION_DOC):
        for line in doc_path.read_text(encoding="utf-8").splitlines():
            if (
                "sudo tee -a /etc/egp/egp.env" in line
                or "sudo tee /etc/egp/metrics-scrape.token" in line
                or "sudo tee /etc/egp/alert-webhook.url" in line
            ):
                assert ">/dev/null" in line, (
                    f"{doc_path.name} secret-writing tee must suppress stdout: {line}"
                )
