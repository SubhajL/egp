# Observability Runbook

This runbook covers the self-hosted Prometheus + Grafana monitoring
stack shipped as the `docker-compose.monitoring.yml` overlay. Pairs with
the production env template ([`deploy/.env.production.example`](../deploy/.env.production.example))
and the Lightsail launch guide
([`docs/LIGHTSAIL_LOW_COST_LAUNCH.md`](./LIGHTSAIL_LOW_COST_LAUNCH.md)).

> **Status:** shipped in PR-E of the deployment-readiness initiative.
> The monitoring overlay is **opt-in** — bring it up explicitly with
> `-f docker-compose.monitoring.yml` after the base stack is healthy.

---

## 1. What you get

| Component | Image | Purpose |
|---|---|---|
| Prometheus | `prom/prometheus:v3.11.3` | Scrapes the API's `/metrics` every 15s; 14-day local retention |
| Grafana | `grafana/grafana:11.4.0` | Auto-loads the pre-built "e-GP Observability Baseline" dashboard |

Both services bind to **`127.0.0.1` only** — no public exposure.
Operators access the UIs via SSH tunnel (§4).

### What the dashboard covers

The auto-loaded `e-GP Observability Baseline` dashboard (13 panels)
includes:

- Request rate (per route, 2xx vs 5xx split)
- p50/p95/p99 request latency
- Worker queue depth + run-status distribution
- Rate-limiter token availability + 429 count
- Tenant admission rejections (PR-08)
- **Discovery eligibility rate** + keyword-scan outcomes (WS2)
- **Discovery anomalies + results-table header-signature drift** (WS2)

#### Discovery anomaly metrics (WS2)

The crawler can silently return zero projects if e-GP changes the
results-table layout (the column-drift incident). These metrics make such
misses impossible to hide. They are emitted by the **API control plane**
after each worker run finishes — read back from the worker-written
`crawl_runs.summary_json["keyword_scans"]` — because the worker is a
one-shot subprocess with no scrapeable `/metrics` listener:

- `egp_discovery_keyword_scans_total{outcome,reason}` — one per keyword scan
- `egp_discovery_rows_scanned_total{outcome}` / `egp_discovery_eligible_rows_total{outcome}`
  — the eligibility-rate numerator/denominator
- `egp_discovery_anomalies_total{reason}` — `no_eligible_rows` (the canary)
  and `header_signature_drift`
- `egp_discovery_header_signature_drift_total` — results-table layout changed

Alert rules (`infrastructure/grafana/alerts.yml`):
`EGPDiscoveryEligibilityRateCollapsed` (critical — fleet eligibility ≈ 0
while rows are scanned), `EGPDiscoveryZeroEligibleScans` (canary), and
`EGPDiscoveryHeaderSignatureDrift` (early warning for the next layout drift).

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

Two rules that are easy to get wrong when reading this:

- **`idle` requires a FRESH heartbeat, not merely an empty queue.** With nothing
  queued, a dead processor and a healthy idle one look identical from the queue
  side — that asymmetry is the entire reason the heartbeat table exists.
- **Health aggregates on the freshest heartbeat across processors.** A replica that
  was scaled down leaves a stale row behind; taking the oldest would report the
  fleet wedged forever.

Staleness threshold: `EGP_CRAWLER_AGENT_INBOX_STALE_AFTER_SECONDS` (default 120s),
read by the **API**. The processor's identity is
`EGP_CRAWLER_AGENT_INBOX_PROCESSOR_ID`, read by the **executor**. They are separate
variables in separate compose services on purpose.

The response also carries the agent-backed discovery queue depth
(`agent_queue_*`), which the legacy queue snapshot deliberately excludes.
Everything on this surface is counts only — no tenant ids, project names or
envelope payloads.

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
- **Track C durable progress vs process-local counters:** one-shot browser
  workers do not expose a permanent HTTP `/metrics` listener. Track C durable
  progress (`egp_discovery_durable_active_runs`,
  `egp_discovery_durable_last_run_finished_timestamp_seconds`,
  `egp_discovery_durable_last_run_activity_timestamp_seconds`,
  `egp_discovery_durable_runs_recent`) and the compatibility gauges
  `egp_discovery_queue_depth` / `egp_discovery_inflight_runs` are projected from
  durable PostgreSQL state (strictly correlated to legacy non-fault-injection
  jobs), while WS2 scan counters (`egp_discovery_keyword_scans_total`, etc.)
  remain process-local API counters incremented once per completed run.
- **Fail-closed DB outage reporting:** on any DB, timeout, schema, or
  concurrency failure, `/metrics` returns HTTP 200 with
  `egp_executor_drain_health_unavailable 1`, closed-vocabulary
  `egp_executor_drain_health_scrape_error{reason}`, `egp_executor_expected`, and
  `egp_executor_drain_state{...,state="unknown"} 1`, while omitting all
  DB-derived numeric gauges (including `egp_discovery_queue_depth` and
  `egp_discovery_inflight_runs`) so an outage never leaks fake healthy zeros.
- **Monitoring-only `/metrics` access control:** `deploy/caddy/Caddyfile` blocks
  public `/metrics` and `/metrics/*` with HTTP `403`, and the API requires a
  dedicated Bearer token (`EGP_METRICS_SCRAPE_TOKEN`) with
  `Cache-Control: no-store` and zero CORS headers. Prometheus reads the token
  via Docker Compose secret `/run/secrets/egp_metrics_token`
  (`scrape_timeout: 10s` < `scrape_interval: 15s`).

**Rollout & compatible backout (migration 044):** Set `EGP_METRICS_SCRAPE_TOKEN`
(`openssl rand -hex 32`) in `/etc/egp/egp.env` (without echoing it to terminal
logs). Leave `EGP_EXPECTED_EXECUTOR_TOPOLOGY` unset in `docker-compose.yml` (or
explicitly set `supervised_legacy_pilot` when `EGP_PILOT_EXPOSURE_MODE != off`),
run `migrate` (applying `044_webhook_executor_heartbeats.sql`), and roll `api`,
`webhook-executor`, `caddy`, and `prometheus` together so both `api` and
`prometheus` share the same token. Because `/ready` enforces exact migration
manifest parity, any post-044 application backout must deploy a compatible
backout release retaining `044_webhook_executor_heartbeats.sql` and
`manifest.sha256` rather than downgrading to a pre-044 image.

### What's NOT in PR-E

- **Worker `/metrics` endpoint**: workers update Prometheus counters
  in-process but do not yet expose an HTTP listener. Tracked as a
  follow-up; until then, worker metrics are visible only as
  side-effects on API-side metrics. (WS2 discovery metrics sidestep this
  by being emitted in the API process from the persisted run summary.)
- **Node-exporter** (host CPU/memory/disk): can be added later as a
  second overlay; the launch baseline gets by on Lightsail's built-in
  host metrics.
- **Alertmanager**: dashboards alone for launch; pager wiring deferred.

---

## 2. Bring-up

### 2.1 One-time setup

Set `EGP_GRAFANA_ADMIN_PASSWORD` and `EGP_METRICS_SCRAPE_TOKEN` in
`/etc/egp/egp.env` (mode `0600`, updating existing keys in place to avoid
duplicate lines and never printing secrets to stdout; see
[Lightsail §5](./LIGHTSAIL_LOW_COST_LAUNCH.md)):

```bash
# Write or sync the dedicated /metrics token (never echoed to stdout)
sudo install -m 0600 /dev/null /etc/egp/metrics-scrape.token
openssl rand -hex 32 | sudo tee /etc/egp/metrics-scrape.token >/dev/null
sudo sed -i '/^EGP_GRAFANA_ADMIN_PASSWORD=/d; /^EGP_METRICS_SCRAPE_TOKEN=/d' /etc/egp/egp.env
{
  printf 'EGP_GRAFANA_ADMIN_PASSWORD=%s\n' "$(openssl rand -hex 24)"
  printf 'EGP_METRICS_SCRAPE_TOKEN=%s\n' "$(sudo cat /etc/egp/metrics-scrape.token)"
} | sudo tee -a /etc/egp/egp.env >/dev/null
```

Whenever `EGP_METRICS_SCRAPE_TOKEN` is created or rotated, recreate **both**
consumers (`api` and `prometheus`) together so they never desynchronize.

Prometheus mounts `EGP_METRICS_SCRAPE_TOKEN` inside its container at
`/run/secrets/egp_metrics_token` via `docker-compose.monitoring.yml` and
authenticates to `http://api:8000/metrics` over the private Compose network.
Public `/metrics` requests through Caddy are denied with HTTP `403`; on the
host, run `scripts/check_launch_gates.sh` against a private Compose/tunnel
`--metrics-url` using the host-side mode-`0600` `--metrics-token-file`
(`/etc/egp/metrics-scrape.token`) or `EGP_METRICS_SCRAPE_TOKEN` (never
`--metrics-token` on argv).

(You can also use a passphrase; just make sure it's stored in a
secret manager you control. Rotation procedure:
[`docs/SECRET_ROTATION.md`](./SECRET_ROTATION.md) §10.)

### 2.2 Start the overlay

```bash
docker compose --env-file /etc/egp/egp.env \
    -f docker-compose.yml \
    -f docker-compose.monitoring.yml \
    up -d api prometheus grafana
```

The base stack (api, worker, postgres, caddy) stays running; the
overlay just adds Prometheus + Grafana alongside it.

### 2.3 Verify

```bash
# Prometheus is scraping the API
docker compose -f docker-compose.yml -f docker-compose.monitoring.yml \
    exec prometheus wget -qO- http://localhost:9090/-/healthy
# Expect: Prometheus Server is Healthy.

# API target is "UP" in Prometheus
docker compose -f docker-compose.yml -f docker-compose.monitoring.yml \
    exec prometheus wget -qO- 'http://localhost:9090/api/v1/targets' \
    | python3 -m json.tool | grep -E '"health"|"job"'
# Expect: "health": "up" for the egp_api job.

# Grafana is up
docker compose -f docker-compose.yml -f docker-compose.monitoring.yml \
    exec grafana wget -qO- http://localhost:3000/api/health
# Expect: {"database":"ok","version":"11.4.0"}
```

---

## 3. Reach the UIs via SSH tunnel

Because the services bind to `127.0.0.1` only, you need an SSH tunnel
to access them from your laptop:

### Grafana (most common)

```bash
# From your laptop
ssh -L 3001:127.0.0.1:3000 user@your-lightsail-host
# Then open http://localhost:3001 in your browser
# Login: admin / $EGP_GRAFANA_ADMIN_PASSWORD (from the env file)
```

The pre-built dashboard is at **Dashboards → Browse → e-GP Observability Baseline**.

### Prometheus (for ad-hoc PromQL queries)

```bash
ssh -L 9090:127.0.0.1:9090 user@your-lightsail-host
# Then open http://localhost:9090 in your browser
```

Useful PromQL queries to know:

```promql
# Per-route 5xx rate, last 5 min
sum by (route) (rate(egp_request_total{status_class="5xx"}[5m]))

# p95 request latency, last 5 min
histogram_quantile(0.95, sum by (le, route) (
  rate(egp_request_duration_seconds_bucket[5m])
))

# Tenant admission rejections (PR-08), last 1h
sum by (tenant_id) (increase(egp_admission_rejected_total[1h]))
```

---

## 4. Grafana Cloud Free alternative

If you prefer to keep Grafana Cloud-hosted (e.g., dashboard access
without SSH tunneling), drop the overlay's `grafana` service and use
Grafana Cloud Free instead. Prometheus stays self-hosted on the
Lightsail VM.

### 4.1 Free tier limits (as of 2026-05)

- 10K active series
- 14 days retention
- 3 users
- 50 alert rules

Fits the launch baseline comfortably.

### 4.2 Setup

1. Sign up at <https://grafana.com/products/cloud/> — pick the Free tier.
2. **Connections → Add new connection → Prometheus** → choose **Self-managed**.
3. Grafana Cloud gives you a `remote_write` endpoint + an access token.
4. Add a `remote_write` block to `deploy/prometheus.yml` (keep the
   existing self-hosted scrape config):

   ```yaml
   remote_write:
     - url: https://prometheus-us-central1.grafana.net/api/prom/push
       basic_auth:
         username: <your-stack-id>
         password: <your-grafana-cloud-token>
   ```

5. Rebuild the prometheus container to pick up the new config:

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.monitoring.yml \
       restart prometheus
   ```

6. Drop the `grafana` service from the overlay (`docker compose ... rm -f grafana`)
   or leave it as a local fallback.

7. Import the dashboard JSON into Grafana Cloud:
   `infrastructure/grafana/dashboard.json` → **Dashboards → New → Import**.

**Trade-off:** Grafana Cloud sees only the metrics you `remote_write` to
it. You keep data sovereignty (Prometheus is self-hosted), at the cost
of double-writing every metric.

---

## 5. Resource budget

The overlay adds **~400–600 MB** of memory to the host:

| Service | RAM (steady) | Disk (after 14d) |
|---|---|---|
| Prometheus | ~250–400 MB | ~500 MB – 2 GB (depends on series cardinality) |
| Grafana | ~150–200 MB | ~50 MB (mostly SQLite + provisioned dashboards) |

On a **$12/mo Lightsail (4 GB / 2 vCPU)** with the base stack
(api + worker + postgres + caddy ~1.5 GB), there's enough headroom.
On a $5/mo (1 GB) instance, the monitoring overlay would push the box
into swap — upgrade first.

To reduce footprint:

- Drop Prometheus retention from 14d to 7d:
  edit `docker-compose.monitoring.yml` and change
  `--storage.tsdb.retention.time=14d` → `--storage.tsdb.retention.time=7d`,
  then `docker compose -f docker-compose.yml -f docker-compose.monitoring.yml up -d prometheus`.
- Switch to the Grafana Cloud Free pattern (§4) — saves the Grafana
  container entirely (~150 MB).

---

## 6. Operational drills

### 6.1 Disk usage check

```bash
# How big is Prometheus's TSDB?
docker volume inspect egp_prometheus_data \
    --format '{{ .Mountpoint }}' | xargs -I {} sudo du -sh {}
```

If it grows past 5 GB, lower retention.

### 6.2 Rebuild dashboard from canonical

If someone hand-edits `infrastructure/grafana/dashboard.json` (the
canonical source), sync the deployment copy:

```bash
cp infrastructure/grafana/dashboard.json \
   deploy/grafana/dashboards/egp-overview.json

# Grafana auto-reloads provisioned dashboards every 30s
# (see deploy/grafana/provisioning/dashboards/dashboards.yml).
```

The drift test `tests/operations/test_observability_stack.py::test_deployed_dashboard_matches_canonical_source`
catches divergence at CI time.

### 6.3 Reset Grafana admin password

If you lose the admin password:

```bash
docker compose -f docker-compose.yml -f docker-compose.monitoring.yml \
    exec grafana grafana cli admin reset-admin-password '<new-password>'

# Then update /etc/egp/egp.env so future restarts use the new value:
sudo nano /etc/egp/egp.env
# (edit EGP_GRAFANA_ADMIN_PASSWORD=...)
```

---

## 7. Upgrade procedure

When bumping image versions:

1. **Stage**: test the new tag locally first
   (`docker compose -f docker-compose.yml -f docker-compose.monitoring.yml pull && up -d`).
2. Update `docker-compose.monitoring.yml` to pin the new tag.
3. Run the drift test: `./.venv/bin/python -m pytest tests/operations/test_observability_stack.py -v`.
4. Bring up the updated stack on prod:
   ```bash
   docker compose --env-file /etc/egp/egp.env \
       -f docker-compose.yml -f docker-compose.monitoring.yml pull
   docker compose --env-file /etc/egp/egp.env \
       -f docker-compose.yml -f docker-compose.monitoring.yml up -d prometheus grafana
   ```
5. Verify Prometheus targets are still healthy + Grafana dashboards
   render (sometimes major Grafana upgrades touch dashboard schema).
6. Commit the version bump as a small follow-up PR.

---

## 8. Rollback

To stop the monitoring overlay without losing accumulated metrics:

```bash
docker compose --env-file /etc/egp/egp.env \
    -f docker-compose.yml -f docker-compose.monitoring.yml \
    stop prometheus grafana

docker compose --env-file /etc/egp/egp.env \
    -f docker-compose.yml -f docker-compose.monitoring.yml \
    rm -f prometheus grafana
```

**Volumes are intentionally kept** so you can resume later. To wipe
metrics history too:

```bash
docker volume rm egp_prometheus_data egp_grafana_data
```

---

## 9. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Grafana login fails | Wrong `EGP_GRAFANA_ADMIN_PASSWORD` | Reset via `grafana cli admin reset-admin-password` (§6.3) |
| Prometheus shows `egp_api` target as **down** | API not running OR not on the same Compose network | `docker compose ps api`; verify api container is healthy |
| Dashboard panels say "No data" | Prometheus has no scrape history yet | Wait 30–60s after first bring-up; check Prometheus → Status → Targets |
| Grafana port 3000 conflicts with apps/web | The base stack's `web` is gated behind `--profile single-host` (PR-D) so it doesn't conflict by default. If you DO run single-host AND monitoring together, remap Grafana to 127.0.0.1:3002 in the overlay. |
| Disk filling up | TSDB at 14d retention with high cardinality | Lower to 7d (§5) or run `docker system prune --volumes` carefully |
| `docker compose config` errors | `EGP_GRAFANA_ADMIN_PASSWORD` not set | Add to `/etc/egp/egp.env` or pass via `--env-file` |

---

## 10. Follow-up work

These are explicitly **NOT** in PR-E and tracked for follow-up:

- **Worker `/metrics` HTTP endpoint**: workers update counters
  in-process but lack an HTTP listener. Add a small `prometheus_client.start_http_server(port)`
  call in `apps/worker/src/egp_worker/main.py` and add the worker job
  to `deploy/prometheus.yml`.
- **Node exporter** for host CPU/memory/disk
  (`prom/node-exporter:latest`).
- **Alertmanager** wiring with pager destinations (PagerDuty, OpsGenie,
  or just email-via-Resend).
- **Public read-only Grafana**: expose a redacted "status page" without
  SSH tunneling. Needs Grafana's Viewer-role + a public dashboard +
  Caddy proxy block.

---

## 8. Structured logging (PR-CANARY-01)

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
