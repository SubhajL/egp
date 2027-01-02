# Observability Runbook

This runbook covers the self-hosted Prometheus + Alertmanager + Grafana
monitoring stack shipped as the `docker-compose.monitoring.yml` overlay.
Pairs with the production env template
([`deploy/.env.production.example`](../deploy/.env.production.example)),
secret rotation ([`docs/SECRET_ROTATION.md`](./SECRET_ROTATION.md)), and
the Lightsail launch guide
([`docs/LIGHTSAIL_LOW_COST_LAUNCH.md`](./LIGHTSAIL_LOW_COST_LAUNCH.md)).

> **Status:** shipped in PR-E and extended in `PR-4A-L` (scrape-time
> executor drain health) and `PR-4B-L` (canonical alert rules +
> Alertmanager private webhook routing). The monitoring overlay is
> **opt-in** — bring it up explicitly with
> `-f docker-compose.monitoring.yml` after the promoted base stack is
> healthy.

---

## 1. What you get

| Component | Image | Purpose |
|---|---|---|
| Prometheus | `prom/prometheus:v3.11.3` | Scrapes `api:8000/metrics` (`job="egp_api"`) and `alertmanager:9093` every 15s; evaluates `/etc/prometheus/alerts.yml`; 14-day local retention |
| Alertmanager | `prom/alertmanager:v0.31.1` | Single operational alert receiver engine (`--cluster.listen-address=`); deduplicates, inhibits, and delivers firing/resolved alerts to private HTTPS webhook via `url_file: /run/secrets/egp_alert_webhook_url` |
| Grafana | `grafana/grafana:11.4.0` | Auto-loads the pre-built "e-GP Observability Baseline" dashboard; Grafana alerting is explicitly disabled (`GF_UNIFIED_ALERTING_ENABLED="false"`) so Alertmanager is the sole receiver |

All three services bind to **`127.0.0.1` only** (`9090`, `9093`, `3000`) —
zero public exposure and zero Caddy proxy routes. Operators access the UIs
via SSH tunnel (§3).

### Frozen Alert Receiver Topology (`PR-4B-L`)

- **Single path:** `Prometheus (v3.11.3)` → `Alertmanager (v0.31.1)` →
  private HTTPS webhook (`webhook_configs[].url_file: /run/secrets/egp_alert_webhook_url`,
  `send_resolved: true`, `http_config.follow_redirects: false`).
- **Zero competing receivers:** `GF_UNIFIED_ALERTING_ENABLED: "false"` and
  zero `deploy/grafana/provisioning/alerting/` files. Alerting continues
  uninterrupted even if Grafana is stopped to save RAM or replaced by
  Grafana Cloud Free (§4).
- **Zero secrets/PII in git or payloads:** `EGP_ALERT_WEBHOOK_URL` lives
  only in `/etc/egp/egp.env` (mode `0600`), mounted via Docker Compose
  `secrets:` into Alertmanager only. Labels and annotations carry only
  closed-vocabulary operational metadata (zero tenant IDs, job IDs, run
  IDs, scrape tokens, or webhook URLs). `--web.external-url` pins
  loopback URLs (`http://127.0.0.1:9090` and `http://127.0.0.1:9093`).
- **`OP-3` boundary:** `PR-4B-L` proves offline rule unit tests
  (`promtool test rules`), config validation (`promtool`, `amtool`,
  `caddy`), and controlled end-to-end delivery against a local fake HTTP
  receiver. Live production notification delivery to the operator's real
  private webhook endpoint is verified separately under authorized `OP-3`
  before closing `#154`.

### Canonical Alert Rules (`infrastructure/grafana/alerts.yml`)

All 22 rules target actually exported `job="egp_api"` metrics (plus
`up{job="alertmanager"}`) and zero unexported worker-local counters:

- **Group `egp-observability` (7 rules):**
  `EGPMetricsScrapeFailures`, `EGPExecutorDrainHealthMetricsMissing`,
  `EGPExecutorDrainHealthUnavailable`, `EGPExecutorDrainHealthScrapeSlow`,
  `EGPApiP99LatencyRegression` (excludes `/metrics`, `/ready`, `/health`,
  `/live`; interpolated over `(1.0s, 2.5s]` histogram bucket),
  `EGPApiHigh5xxRate` (excludes `/metrics`, `/ready`, `/health`, `/live`),
  and `EGPAlertmanagerDown`
  (visible locally in Prometheus UI/API — Alertmanager cannot deliver its
  own outage notification).
- **Group `egp-executor-drain-health` (7 rules, gated on `egp_executor_expected == 1`):**
  `EGPExecutorDeadWithBacklog` (unusable heartbeat + `due`/`leased` backlog
  or `stale_leases > 0`), `EGPExecutorWedged`, `EGPExecutorDeadIdle`,
  `EGPExecutorStalled`, `EGPExecutorDrainStateUnknown` (only when collector
  DB is available), `EGPExecutorTerminalizationImbalance`, and
  `EGPExecutorQueueCountTruncated`.
- **Group `egp-discovery-native-tunnel` (8 rules, gated on `discovery_legacy` expected):**
  `EGPDiscoveryNativeDatabaseUnreachable`, `EGPDiscoveryNativeBlockerActive`
  (`correlation_mismatch|profile_warm_retry`),
  `EGPDiscoveryNativeProfileStuckBusy` (`profile_busy` with zero active
  durable runs), `EGPDiscoveryNativeCircuitOpen` (`for: 3m` under 300s
  default cooldown), `EGPDiscoveryNativeProfileOperatorActionRequired`,
  `EGPDiscoveryUnexpectedExternalHeartbeat`,
  `EGPDiscoveryDurableRunProgressStalled` (fleet-wide durable activity
  missing or stale `>30m` while active runs remain), and
  `EGPDiscoveryDurableRunsFailing` (`failed > 0` with `succeeded == 0`, or
  `failed >= 2` with `>= 50%` failure ratio over the last hour).
- **Inhibition rules (`deploy/alertmanager.yml`):** 5 modern
  `source_matchers`/`target_matchers` rules suppress downstream cascades on
  scrape loss, collector DB outage, dead-with-backlog, terminalization
  imbalance, and native DB unreachable.

### What the dashboard covers

The auto-loaded `e-GP Observability Baseline` dashboard (19 panels)
includes:

- Panels 1–13: API HTTP request rate & p99 latency, discovery queue/inflight
  compatibility gauges, WS2 API-side scan counters, and retained
  process-local worker panels (clearly labeled as requiring future worker
  `/metrics` scrape).
- Panels 14–19 (`PR-4A-L` operational drain health on `job="egp_api"`):
  executor drain states & expected topology, collector availability/errors/latency,
  heartbeat age/usability/staleness, durable queue backlog/oldest due age/stale
  leases/terminalization imbalance/truncation, native/tunnel discovery
  diagnostics, and correlated durable discovery runs & activity.

### Crawler-agent inbox drain health (U8b)

`crawler-agent-inbox-executor` has no HTTP server and its container healthcheck is
disabled, so **a running PID is not proof it can drain**. Its liveness is durable
instead: the processor writes a row to `crawler_agent_inbox_heartbeats` on *every*
drain iteration — including the ones that claim nothing, which is the case that
carries the information — and the API derives a verdict from it.

```bash
curl -s -H "Cookie: $OPERATOR_SESSION" \
  https://<api-host>/v1/rules/crawler-agent-inbox | jq
```

`drain_status` is a total function of the inputs, in this precedence:

| Value | Means | Act on it? |
|---|---|---|
| `wedged` | a `processing` row is stranded past its lease, **or** the freshest heartbeat is stale, **or** the processor reports `error`/`stopping` | **yes** — inspect the executor container |
| `unknown` | no heartbeat has ever been recorded | yes, if the service is supposed to be running |
| `draining` | heartbeat fresh, work queued | no |
| `idle` | heartbeat fresh, nothing queued | no |

Staleness threshold: `EGP_CRAWLER_AGENT_INBOX_STALE_AFTER_SECONDS` (default 120s),
read by the **API**. The processor's identity is
`EGP_CRAWLER_AGENT_INBOX_PROCESSOR_ID`, read by the **executor**.

### Scrape-time executor drain health (PR-4A-L / #154)

`/metrics` runs a bounded, strictly read-only (`REPEATABLE READ READ ONLY` on
PostgreSQL 15; `?mode=ro` + `PRAGMA query_only = ON` on SQLite) scrape-time
collector under an end-to-end monotonic deadline
(`EGP_METRICS_COLLECTOR_TIMEOUT_SECONDS`, default `1.5s`) and concurrency cap
(`BoundedSemaphore(2)`). It observes durable heartbeat and queue state directly
at every scrape with zero route-visit staleness across all three legacy
executors (`discovery_legacy`, `crawler_agent_inbox`, `webhook_delivery`):

- **Drain states (`egp_executor_drain_state{executor,topology_role,state}`):**
  one-hot across `{healthy_idle, draining, stalled, dead_idle, wedged, unknown}`
  with explicit `egp_executor_expected{executor,topology_role,topology_profile}`
  configured via `EGP_EXPECTED_EXECUTOR_TOPOLOGY` (`supervised_legacy`,
  `supervised_legacy_pilot`, `container_local`, `embedded_local`).
- **Identity-bound native/tunnel discovery:** `discovery_legacy` binds its
  heartbeat lookup to `EGP_CRAWLER_AGENT_ID` (`primary-mac-crawler` for Track
  B+C `native_tunnel`; `inbox-discovery-executor` for `container_local`), so a
  stray container heartbeat cannot mask a dead Mac or broken SSH tunnel
  (`egp_discovery_unexpected_external_heartbeat_active=1`).
- **Fail-closed DB outage reporting:** on any DB, timeout, schema, or
  concurrency failure, `/metrics` returns HTTP 200 with
  `egp_executor_drain_health_unavailable 1`, closed-vocabulary
  `egp_executor_drain_health_scrape_error{reason}`, `egp_executor_expected`, and
  `egp_executor_drain_state{...,state="unknown"} 1`, while omitting all
  DB-derived numeric gauges so an outage never leaks fake healthy zeros.
- **Monitoring-only `/metrics` access control:** `deploy/caddy/Caddyfile` blocks
  public `/metrics` and `/metrics/*` with HTTP `403`, and the API requires a
  dedicated Bearer token (`EGP_METRICS_SCRAPE_TOKEN`) with
  `Cache-Control: no-store` and zero CORS headers.

### What's NOT in this overlay

- **Worker `/metrics` endpoint**: one-shot workers do not expose an HTTP
  `/metrics` listener; durable executor health is observed via the API
  scrape-time collector (`PR-4A-L`).
- **Node-exporter** (host CPU/memory/disk): can be added later as a
  second overlay; launch uses Lightsail's built-in host metrics.

---

## 2. Bring-up

### 2.1 One-time setup & secret preflight

Set `EGP_GRAFANA_ADMIN_PASSWORD`, `EGP_METRICS_SCRAPE_TOKEN`, and
`EGP_ALERT_WEBHOOK_URL` in `/etc/egp/egp.env` (mode `0600`, updating
existing keys cleanly and never echoing secrets to stdout; avoid passing
webhook URLs with query characters on shell argv):

```bash
# 1. Generate/store /metrics token without stdout disclosure
sudo install -m 0600 /dev/null /etc/egp/metrics-scrape.token
openssl rand -hex 32 | sudo tee /etc/egp/metrics-scrape.token >/dev/null

# 2. Prompt without terminal echo, validate HTTPS + safe ASCII URL (no secret echoed on error),
#    and write mode-0600 secret file ONLY on pass
sudo python3 -c '
import getpass, os, sys
from pathlib import Path
from urllib.parse import urlparse

def fail() -> None:
    sys.exit("alert webhook URL preflight failed (input redacted)")

url = getpass.getpass("Enter private HTTPS alert webhook URL (hidden): ")
if not url or any(not (33 <= ord(c) <= 126) for c in url):
    fail()
if any(tok in url for tok in ("{{", "\x27", "$", "CHANGE_ME_")):
    fail()
try:
    u = urlparse(url)
    _ = u.port
except ValueError:
    fail()
if u.scheme != "https" or not u.hostname or "@" in u.netloc:
    fail()
if u.hostname.rstrip(".").lower().endswith(".invalid"):
    fail()
tmp = Path("/etc/egp/.alert-webhook.url.tmp")
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write(url + "\n")
os.replace(tmp, Path("/etc/egp/alert-webhook.url"))
print("alert webhook URL preflight + write OK")
' && {
  # 3. Sync monitoring keys into /etc/egp/egp.env ONLY after preflight succeeds.
  # Single-quoting EGP_ALERT_WEBHOOK_URL prevents Compose/shell interpolation of query characters.
  sudo sed -i '/^EGP_GRAFANA_ADMIN_PASSWORD=/d; /^EGP_METRICS_SCRAPE_TOKEN=/d; /^EGP_ALERT_WEBHOOK_URL=/d' /etc/egp/egp.env
  {
    printf 'EGP_GRAFANA_ADMIN_PASSWORD=%s\n' "$(openssl rand -hex 24)"
    printf 'EGP_METRICS_SCRAPE_TOKEN=%s\n' "$(sudo cat /etc/egp/metrics-scrape.token)"
    printf "EGP_ALERT_WEBHOOK_URL='%s'\n" "$(sudo cat /etc/egp/alert-webhook.url)"
  } | sudo tee -a /etc/egp/egp.env >/dev/null
}
```

Whenever `EGP_METRICS_SCRAPE_TOKEN` is created or rotated, recreate `api`
through `./scripts/release_compose.sh ... up -d --no-deps --force-recreate api`
(preserving promoted digest-pinned images and avoiding PostgreSQL tunnel
disruption) and recreate `prometheus` with `--no-deps --force-recreate` so
both consumers share the exact same token. See
[`docs/SECRET_ROTATION.md`](./SECRET_ROTATION.md) §10.

### 2.2 Start the monitoring overlay (promoted-release safe)

Bring up **only** the monitoring services (`--no-deps`) so Compose never
rebuilds or mutates promoted base-stack services managed by
`scripts/release_compose.sh`:

```bash
docker compose --env-file /etc/egp/egp.env \
    -f docker-compose.yml \
    -f docker-compose.monitoring.yml \
    up -d --no-deps prometheus alertmanager grafana
```

### 2.3 Verify

```bash
# Prometheus healthy + targets UP + Alertmanager discovered + 22 rules loaded
docker compose --env-file /etc/egp/egp.env -f docker-compose.yml -f docker-compose.monitoring.yml \
    exec prometheus wget -qO- http://localhost:9090/-/ready
docker compose --env-file /etc/egp/egp.env -f docker-compose.yml -f docker-compose.monitoring.yml \
    exec prometheus wget -qO- 'http://localhost:9090/api/v1/targets' \
    | python3 -m json.tool | grep -E '"health"|"job"'
docker compose --env-file /etc/egp/egp.env -f docker-compose.yml -f docker-compose.monitoring.yml \
    exec prometheus wget -qO- 'http://localhost:9090/api/v1/alertmanagers'
docker compose --env-file /etc/egp/egp.env -f docker-compose.yml -f docker-compose.monitoring.yml \
    exec prometheus wget -qO- 'http://localhost:9090/api/v1/rules' \
    | python3 -c 'import json,sys; d=json.load(sys.stdin)["data"]["groups"]; print(sum(len(g["rules"]) for g in d), "rules loaded")'

# Alertmanager ready (note: /-/ready validates startup, NOT live external receiver delivery — OP-3 owns live delivery)
docker compose --env-file /etc/egp/egp.env -f docker-compose.yml -f docker-compose.monitoring.yml \
    exec alertmanager wget -qO- http://localhost:9093/-/ready

# Check Prometheus notification drops and Alertmanager webhook notification failures
docker compose --env-file /etc/egp/egp.env -f docker-compose.yml -f docker-compose.monitoring.yml \
    exec prometheus wget -qO- 'http://localhost:9090/api/v1/query?query=prometheus_notifications_dropped_total'
docker compose --env-file /etc/egp/egp.env -f docker-compose.yml -f docker-compose.monitoring.yml \
    exec prometheus wget -qO- 'http://localhost:9090/api/v1/query?query=alertmanager_notifications_failed_total'

# Grafana ready
docker compose --env-file /etc/egp/egp.env -f docker-compose.yml -f docker-compose.monitoring.yml \
    exec grafana wget -qO- http://localhost:3000/api/health
```

### 2.4 Offline validator commands (CI / operator preflight)

Run `promtool check config`, `promtool check rules`, `promtool test rules`,
and `amtool check-config` via pinned images using temporary dummy secrets and
`--user "$(id -u):$(id -g)"` (both images run as `nobody` UID 65534 by
default, which cannot read `root:root 0600` `/etc/egp/*` files on Linux):

```bash
(
  set -e
  VAL_TMPDIR="$(mktemp -d)"
  trap 'rm -rf "$VAL_TMPDIR"' EXIT
  printf 'dummy-validation-token\n' > "$VAL_TMPDIR/egp_metrics_token"
  printf 'https://alerts.example.invalid/amtool-check\n' > "$VAL_TMPDIR/egp_alert_webhook_url"

  docker run --rm --user "$(id -u):$(id -g)" --entrypoint promtool \
      -v "$PWD/deploy/prometheus.yml:/etc/prometheus/prometheus.yml:ro" \
      -v "$PWD/infrastructure/grafana/alerts.yml:/etc/prometheus/alerts.yml:ro" \
      -v "$VAL_TMPDIR/egp_metrics_token:/run/secrets/egp_metrics_token:ro" \
      prom/prometheus:v3.11.3 check config /etc/prometheus/prometheus.yml

  docker run --rm --user "$(id -u):$(id -g)" --entrypoint promtool \
      -v "$PWD/infrastructure/grafana/alerts.yml:/etc/prometheus/alerts.yml:ro" \
      prom/prometheus:v3.11.3 check rules /etc/prometheus/alerts.yml

  docker run --rm --user "$(id -u):$(id -g)" --entrypoint promtool \
      -v "$PWD/infrastructure/grafana/alerts.yml:/etc/prometheus/alerts.yml:ro" \
      -v "$PWD/infrastructure/grafana/alerts_test.yml:/etc/prometheus/alerts_test.yml:ro" \
      prom/prometheus:v3.11.3 test rules /etc/prometheus/alerts_test.yml

  docker run --rm --user "$(id -u):$(id -g)" --entrypoint amtool \
      -v "$PWD/deploy/alertmanager.yml:/etc/alertmanager/alertmanager.yml:ro" \
      -v "$VAL_TMPDIR/egp_alert_webhook_url:/run/secrets/egp_alert_webhook_url:ro" \
      prom/alertmanager:v0.31.1 check-config /etc/alertmanager/alertmanager.yml
)
```

---

## 3. Reach the UIs via SSH tunnel

Because Prometheus, Alertmanager, and Grafana bind strictly to `127.0.0.1`,
open an SSH tunnel from your laptop:

```bash
# Forward Grafana (3001 -> 3000), Prometheus (9090), and Alertmanager (9093)
ssh -L 3001:127.0.0.1:3000 \
    -L 9090:127.0.0.1:9090 \
    -L 9093:127.0.0.1:9093 \
    user@your-lightsail-host
```

- **Grafana:** `http://localhost:3001` (login `admin` / `$EGP_GRAFANA_ADMIN_PASSWORD`) → **Dashboards → Browse → e-GP Observability Baseline**.
- **Prometheus:** `http://localhost:9090` (`/targets`, `/rules`, `/alerts`).
- **Alertmanager:** `http://localhost:9093` (active/inhibited alerts & silences).

Useful PromQL queries (matching exported `job="egp_api"` metrics):

```promql
# Non-probe 5xx request rate, last 5 min
sum by (path) (rate(egp_api_http_requests_total{job="egp_api", status_class="5xx", path!~"/metrics|/ready|/health|/live"}[5m]))

# Non-probe p95 request latency, last 5 min
histogram_quantile(0.95, sum by (le, path) (
  rate(egp_api_http_request_duration_seconds_bucket{job="egp_api", path!~"/metrics|/ready|/health|/live"}[5m])
))

# Current expected executor drain states
egp_executor_drain_state{job="egp_api"} == 1
and on(job, instance, executor, topology_role) (egp_executor_expected{job="egp_api"} == 1)
```

---

## 4. Grafana Cloud Free alternative

If you prefer Grafana Cloud-hosted dashboards without SSH tunneling, drop
the overlay's `grafana` service while keeping Prometheus + Alertmanager
self-hosted on the Lightsail VM (so alerting stays independent of Grafana):

1. Create a Grafana Cloud Free stack (`remote_write` endpoint + token).
2. Store the Grafana Cloud token in a Docker Compose secret (`password_file:`)
   — never commit a plaintext password into `deploy/prometheus.yml`.
3. Recreate Prometheus with `up -d --no-deps --force-recreate prometheus`,
   stop/remove the local `grafana` container, and import
   `infrastructure/grafana/dashboard.json`.

---

## 5. Resource budget

Indicative footprint (measure on the target Lightsail VM):

| Service | Indicative RAM (steady) | Disk (after 14d) |
|---|---|---|
| Prometheus | ~250–400 MB | ~500 MB – 2 GB |
| Alertmanager | ~15–25 MB | < 20 MB |
| Grafana | ~150–200 MB | ~50 MB |

On a **$12/mo Lightsail (4 GB / 2 vCPU)** with the base stack (~1.5 GB),
there is sufficient headroom. To reduce memory footprint, lower Prometheus
retention from `14d` to `7d` or drop `grafana` in favor of Grafana Cloud
Free (§4) while keeping Prometheus + Alertmanager running.

---

## 6. Operational drills

### 6.1 Disk usage check

```bash
docker volume inspect egp_prometheus_data \
    --format '{{ .Mountpoint }}' | xargs -I {} sudo du -sh {}
```

### 6.2 Rebuild dashboard from canonical

```bash
cp infrastructure/grafana/dashboard.json \
   deploy/grafana/dashboards/egp-overview.json
```

`tests/operations/test_observability_stack.py::test_deployed_dashboard_matches_canonical_source`
enforces byte-for-byte parity in CI.

### 6.3 Reset Grafana admin password

```bash
docker compose --env-file /etc/egp/egp.env -f docker-compose.yml -f docker-compose.monitoring.yml \
    exec grafana grafana cli admin reset-admin-password '<new-password>'
```

Then update `EGP_GRAFANA_ADMIN_PASSWORD` in `/etc/egp/egp.env` (see
[`docs/SECRET_ROTATION.md`](./SECRET_ROTATION.md) §10).

---

## 7. Upgrade procedure

1. Update pinned tags in `docker-compose.monitoring.yml`.
2. Run offline validators and drift tests:
   `EGP_REQUIRE_OBSERVABILITY_DOCKER_TESTS=1 uv run --frozen python -m pytest tests/operations/test_observability_stack.py tests/operations/test_alert_routing_drill.py -v`.
3. Pull and roll monitoring services without touching promoted base-stack containers:
   ```bash
   docker compose --env-file /etc/egp/egp.env \
       -f docker-compose.yml -f docker-compose.monitoring.yml pull prometheus alertmanager grafana
   docker compose --env-file /etc/egp/egp.env \
       -f docker-compose.yml -f docker-compose.monitoring.yml \
       up -d --no-deps prometheus alertmanager grafana
   ```
4. Re-verify `/targets`, `/rules`, Alertmanager `/-/ready`, and Grafana `/api/health`.

---

## 8. Rollback

To stop and remove the monitoring overlay without touching base-stack
services or losing accumulated TSDB/silence volumes:

```bash
docker compose --env-file /etc/egp/egp.env \
    -f docker-compose.yml -f docker-compose.monitoring.yml \
    stop prometheus alertmanager grafana

docker compose --env-file /etc/egp/egp.env \
    -f docker-compose.yml -f docker-compose.monitoring.yml \
    rm -f prometheus alertmanager grafana
```

To disable Alertmanager cleanly while keeping Prometheus running (and without
leaving a dirty tracked checkout that `scripts/release_compose.sh` rejects or
a permanently firing `EGPAlertmanagerDown` alert):

1. Remove `alertmanager` **before** switching revisions (while the current
   `docker-compose.monitoring.yml` still defines the `alertmanager` service):
   ```bash
   docker compose --env-file /etc/egp/egp.env \
       -f docker-compose.yml -f docker-compose.monitoring.yml \
       rm -sf alertmanager
   ```
2. Switch to a clean tracked revision prior to `PR-4B-L` (or a clean commit
   removing the Alertmanager scrape job, `alerting:` block, and
   `EGPAlertmanagerDown` rule), then recreate `prometheus`:
   ```bash
   docker compose --env-file /etc/egp/egp.env \
       -f docker-compose.yml -f docker-compose.monitoring.yml \
       up -d --no-deps --force-recreate prometheus
   ```

Volumes (`egp_prometheus_data`, `egp_alertmanager_data`, `egp_grafana_data`)
are intentionally retained so you can resume later.

---

## 9. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Grafana login fails | Wrong `EGP_GRAFANA_ADMIN_PASSWORD` | Reset via `grafana cli admin reset-admin-password` (§6.3) |
| Prometheus shows `egp_api` target as **down** | API not running, network mismatch, or `EGP_METRICS_SCRAPE_TOKEN` desync | Verify `api` container health; recreate `api` via `release_compose.sh` and `prometheus` via `up -d --no-deps --force-recreate prometheus` |
| Alertmanager `/-/ready` OK but webhooks not received | Placeholder `.invalid` URL, empty `url_file`, or upstream webhook error | Re-run §2.1 preflight, inspect `alertmanager_notifications_failed_total` and `docker compose logs alertmanager`, then recreate via `up -d --no-deps --force-recreate alertmanager` |
| `EGPAlertmanagerDown` firing in Prometheus | Alertmanager container stopped/unhealthy | Check `docker compose ps alertmanager` & logs via SSH tunnel (Alertmanager cannot deliver notifications while down) |
| Dashboard panels say "No data" | Scrape history not yet collected, or panel is marked process-local | Wait 30–60s; check Prometheus → Status → Targets; Panels 14–19 show live `PR-4A-L` durable state |
| `docker compose config` errors | Missing `EGP_GRAFANA_ADMIN_PASSWORD` or env template mismatch | Ensure `/etc/egp/egp.env` defines all monitoring vars |

---

## 10. Structured logging (PR-CANARY-01)

The `egp_observability.logging` module provides structured logging primitives
for the discovery dispatcher subprocess pipeline.

### Event format

Single-line JSON on stderr (executor) or the per-run log file (dispatcher).
Never stdout (that carries machine-readable results).

```json
{"event": "executor_started", "execution_backend": "discovery_dispatch", "owner_pid": 12345, "release_sha": "abc123", "ts": "2026-08-05T14:00:00+00:00"}
```

Fields: `ts` (UTC ISO-8601), `event`, plus optional context (`run_id`, `job_id`,
`owner_pid`, `child_pid`, `execution_backend`, `release_sha`). None-valued fields
are omitted. Keys are sorted.

### Result framing

The discover command wraps its final JSON result on stdout in frame delimiters:

```
---EGP_RESULT_BEGIN---
{"command": "discover", "run_id": "...", "run_status": "succeeded", ...}
---EGP_RESULT_END---
```

The dispatcher extracts the framed result first, falling back to the existing
reverse-line-scan when no frame markers are present (backward-compatible with
unframed workers). Non-discover commands (noop, close_check, etc.) continue to
emit bare JSON.

### Secret redaction

The `redact_preview` function replaces database URL passwords, JWTs, Bearer
tokens, and Basic auth credentials with `[REDACTED]` before any preview is
written to logs or profile state.

### Log rotation

The aggregate watcher log (`~/Library/Logs/egp/crawl.log`) is rotated at
executor startup using copytruncate semantics (preserves the inode so launchd's
open FD remains valid). Per-run logs (`worker.log`) are never rotated — the
run-log API reads them by exact path.

### EGP_RELEASE_SHA

Release identity stamped into structured events and baked into production runtime images. It is
derived at trusted entrypoints rather than persisted in an env file:

- CI and image publishing use the workflow commit SHA.
- Production and rollback builds must run through `scripts/release_compose.sh`, which derives a
  40-character SHA from the clean tracked checkout immediately before Compose and overwrites any
  caller value.
- `scripts/run_remote_crawl.sh` independently derives the clean native checkout SHA before module
  execution and ignores any stale `.env.remotecrawl` value.

The image OCI revision label and baked `EGP_RELEASE_SHA` must agree. The runtime-image smoke gate
checks both against the trusted entrypoint's expected SHA. Local development images intentionally
use the non-source-identifying marker `localdev`.
