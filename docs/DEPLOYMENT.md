# Deployment - Safe Operating Point

This is the **landing page** for production deployment guidance. For end-to-end setup (Lightsail provisioning, Caddy, DNS, OPN webhook wiring) see [`LIGHTSAIL_LOW_COST_LAUNCH.md`](LIGHTSAIL_LOW_COST_LAUNCH.md). This document defines the **only currently-supported runtime configuration** until the Phase 1 concurrency hardening work lands.

## Required configuration

| Env var | Required value | Why |
|---|---|---|
| `EGP_BACKGROUND_RUNTIME_MODE` | `external` | Run the discovery dispatch loop as a standalone process so a 3-hour `proc.communicate()` cannot freeze the API event loop. |
| `EGP_DISCOVERY_WORKER_COUNT` | `1` | Keep single-worker mode until PR-03 is observed cleanly and host-level rate limiting ships. See "When worker_count can increase" below. |
| `EGP_DISCOVERY_LEASE_SECONDS` | `60` | Renewable ownership window for a claimed discovery job. An executor crash makes the job reclaimable after this window instead of leaving stale work stuck forever. |
| `EGP_DISCOVERY_LEASE_HEARTBEAT_SECONDS` | `20` | Renewal interval while a worker subprocess is active. It must be positive and shorter than the lease. |
| `EGP_BROWSER_CDP_PORT_BASE` | `9222` | First Chrome remote-debugging port available for discovery workers. |
| `EGP_BROWSER_CDP_PORT_RANGE` | `200` | Number of deterministic per-run CDP ports reserved on each host. |
| `EGP_BROWSER_PROFILE_ROOT` | `/var/lib/egp/browser-profiles` in Compose | Root for per-run Chrome user-data directories. Compose supplies a bounded tmpfs at this path; direct host processes may use another non-synced path. |
| `EGP_EGP_SITE_ERROR_THRESHOLD` | `2` | Open the host-shared e-GP circuit after repeated site-error toasts. |
| `EGP_EGP_SITE_ERROR_BASE_SECONDS` | `300` | Initial cooldown after the site-error threshold is reached. |
| `EGP_EGP_SITE_ERROR_MAX_SECONDS` | `1800` | Cap exponential site-error cooldowns at 30 minutes. |

Both compose files in this repo (`docker-compose.yml`, `docker-compose-localdev.yml`) default to
the safe worker-count value. They run the Python services with read-only root filesystems and
bounded writable tmpfs mounts, set per-service memory/CPU/PID limits, and rotate `json-file` logs.
The browser isolation port vars retain code defaults; Compose fixes the ephemeral per-run profile
root to its bounded container tmpfs. Do not raise `EGP_DISCOVERY_WORKER_COUNT` in production until
the prerequisites in [When worker_count can increase](#when-worker_count-can-increase) are met.

### Non-root volume upgrade

Fresh named volumes inherit UID/GID `10001:10001` from the image mount points. Before replacing
older root-running containers, stop the API and executors, back up the volumes, and correct any
existing named volumes once:

```bash
docker compose run --rm --no-deps --user 0:0 --entrypoint sh api \
  -c 'chown -R 10001:10001 /var/lib/egp/artifacts'
docker compose run --rm --no-deps --user 0:0 --entrypoint sh discovery-executor \
  -c 'chown -R 10001:10001 /var/lib/egp/artifacts /var/lib/egp/browser-profile'
```

These are rollout commands, not routine startup steps. Do not run them concurrently with API or
browser processes.

## Process topology

The production compose stack runs the discovery dispatcher as a separate service:

- `api` - serves HTTP, `EGP_BACKGROUND_RUNTIME_MODE=external` disables the embedded dispatch loop.
- `discovery-executor` - uses the browser-capable worker image and runs `python -m
  egp_api.executors.discovery_dispatch`, claims discovery jobs from the outbox, and spawns one
  worker subprocess per job.
- `webhook-executor` - runs `python -m egp_api.executors.webhook_delivery` for outbound webhook delivery.
- `crawler-agent-inbox-executor` - runs `python -m egp_api.executors.crawler_agent_results`,
  draining `crawler_agent_results` into the project services (U7c). Inert until
  `EGP_CRAWLER_AGENT_PROTOCOL` is switched off `off`, because nothing produces results
  until then; it is deployed ahead of that so the queue is never accepted-but-undrained.

> **Preflight before the FIRST deploy that includes U8a.** From U8a this service
> dispatches `NEW_PROJECT` notifications — in-app, email and webhook — for
> agent-sourced projects. It also drains **regardless of
> `EGP_CRAWLER_AGENT_PROTOCOL`**, by design, so that turning ingress off cannot
> strand already-accepted results. Those two facts combine: a routine
> `./scripts/release_compose.sh up -d --build` can immediately email and webhook customers about
> a backlog accepted *before* U8a, and entitlement and recipients are evaluated at
> drain time, not at acceptance time. `EGP_CRAWLER_AGENT_PROTOCOL=off` is **not**
> the emergency stop for this service — stopping the container is.
>
> ```bash
> docker compose --env-file /etc/egp/egp.env stop crawler-agent-inbox-executor
> psql "$DATABASE_URL" -c "SELECT inbox_status, count(*) FROM crawler_agent_results GROUP BY 1;"
> ```
>
> If that returns nothing outside `applied`/`rejected`, deploy normally. Otherwise
> decide explicitly whether to drain the backlog on the old image (no
> notifications), drain it on the new image (notifications sent), or hold it — then
> start the service. Messages already sent cannot be retracted by a rollback.

This is implemented as the `api`, `discovery-executor`, `webhook-executor`, and
`crawler-agent-inbox-executor` services in [`docker-compose.yml`](../docker-compose.yml).

### Post-deploy check: can the inbox processor drain? (U8b)

`crawler-agent-inbox-executor` has no HTTP server and a disabled healthcheck, so a
running container proves nothing. After every deploy that touches it:

```bash
curl -s -H "Cookie: $OPERATOR_SESSION" \
  https://<api-host>/v1/rules/crawler-agent-inbox | jq '.drain_status, .backlog_depth'
```

Expect `idle` or `draining`. `wedged` means a `processing` row is stranded past its
lease, or no processor has heartbeated inside
`EGP_CRAWLER_AGENT_INBOX_STALE_AFTER_SECONDS` — check the executor container.
`unknown` means no processor has *ever* reported, which after a deploy means it did
not start. Note `idle` requires a **fresh heartbeat**, not merely an empty queue:
that distinction is the whole point, since a dead processor and an idle one look
identical from the queue side. Full reference: [`OBSERVABILITY.md`](OBSERVABILITY.md).

## Health endpoints

- `GET /live` proves only that the API process and HTTP pipeline are responsive.
- `GET /ready` proves the database is reachable and its `schema_migrations` ledger exactly matches
  every checked-in migration file.
- `GET /health` remains a temporary compatibility alias for `/live`; do not use it for traffic
  admission.

## Renewable claims and typed failures

Every claimed `discovery_jobs` row receives a unique claim token and expiring lease. The
dispatcher renews that lease while its worker subprocess is alive. Only the current,
unexpired token may mark the job dispatched, retrying, or failed; a late process from an
older claim is rejected. If an executor dies, another executor can reclaim the row after
`lease_expires_at` instead of treating the old `processing_started_at` value as permanent
ownership.

Keep the heartbeat comfortably below the lease duration. A 20-second heartbeat and 60-second
lease tolerate a missed renewal while bounding crash recovery to about one minute. Transient
renewal errors are retried until the last confirmed lease expires. A confirmed stale token or
expired lease cancels the worker process group, including Chrome/Xvfb, before releasing its
browser-profile lock. Raising the worker timeout does not require raising the lease because
ownership is renewed throughout the crawl.

Dispatch outcomes now persist stable `last_error_code` values separately from human-readable
`last_error`. Pre-dispatch pauses likewise return an exact blocker (`circuit_open`,
`profile_busy`, `profile_warm_retry`, or `profile_operator_action_required`) without claiming
work. Use these codes for automation and dashboards; retain the free-form error only for
operator detail. The database and repository both reject values outside the shared failure-code
vocabulary.

Migration `032` protects an old-version in-flight row with a sentinel lease lasting through the
remainder of the legacy three-hour subprocess timeout. For a clean rollout, stop and drain all
old API-embedded and standalone discovery executors before applying the migration, then start only
the new lease-aware executor. Do not run mixed versions deliberately; the sentinel is a crash-safe
rollout guard, not a substitute for draining.

## Browser isolation

Each discovery worker subprocess receives a deterministic browser configuration derived from its run ID:

- `browser_cdp_port = EGP_BROWSER_CDP_PORT_BASE + sha256(run_id) % EGP_BROWSER_CDP_PORT_RANGE`
- `browser_profile_dir = EGP_BROWSER_PROFILE_ROOT / run_id`

The dispatcher removes the per-run profile directory after the worker exits. Cleanup refuses to delete paths outside `EGP_BROWSER_PROFILE_ROOT`, and cleanup failures are logged without changing the worker result.

## When `worker_count` can increase

Before per-run browser isolation shipped, `apps/worker/src/egp_worker/browser_discovery.py` used the default CDP port `9222` and Chrome user-data-dir `~/download/TOR/.browser_profile`. With `EGP_DISCOVERY_WORKER_COUNT > 1` on a single host and shared browser settings:

1. Worker A launches Chrome on port 9222 with the shared profile dir.
2. Worker B launches Chrome with the same `--user-data-dir`; Chrome's profile singleton lock forwards Worker B's launch to Worker A's running process, and Worker B's `--remote-debugging-port=9222` is ignored.
3. Worker B's Playwright `connect_over_cdp("http://127.0.0.1:9222")` connects to **Worker A's browser**.
4. Two crawl jobs silently drive one browser, causing wrong-tenant attribution and mixed downloads.

PR-03 removes that specific collision by assigning per-run ports and profile dirs. Keep `EGP_DISCOVERY_WORKER_COUNT=1` for the first PR-03 observation window, then pilot `2` on one host only after confirming no orphan Chrome PIDs or profile-root growth.

Raise `EGP_DISCOVERY_WORKER_COUNT` above 1 broadly **only after all three** of these have shipped and been observed in production for 48h+:

1. Per-worker browser isolation (unique CDP port + unique Chrome user-data-dir per spawn).
2. Host-level rate limiter against `gprocurement.go.th` with exponential backoff + circuit breaker.
3. Observability metrics for `egp_worker_subprocess_count`, `egp_egp_request_total`, and `egp_dispatch_duration_seconds`.

See the launch-readiness rollout plan tracked in `coding-logs/` for the gating criteria per PR.

## PR-00 deploy observation gate

After deploying this safe operating point, observe for 24h before shipping the next PR.

Watch:

- API p99 latency during at least one live crawl.
- Exactly one Chrome process per host:

```bash
ps aux | grep -c "Chrome.*remote-debugging-port"
```

Rollback trigger:

- API p99 latency exceeds the pre-deploy baseline by more than 50%.

Next-PR gate:

- Exactly one Chrome process is confirmed during at least one live crawl.

## Promoted Digest-Pinned Releases (PR-4C-2)

Production deployments use immutable `@sha256:...` images promoted from qualified `main` CI
candidate bundles via `.github/workflows/publish-images.yml`. `scripts/release_compose.sh`
fails closed by default and requires `--release-manifest`, `--promotion-receipt`, and
`--promotion-authority`:

```bash
./scripts/release_compose.sh \
  --release-manifest /path/to/release-manifest.json \
  --promotion-receipt /path/to/promotion-receipt.json \
  --promotion-authority /path/to/promotion-authority.json \
  --env-file /etc/egp/egp.env \
  up -d
```

The promoted overlay [`docker-compose.promoted.yml`](../docker-compose.promoted.yml) strips all
inherited `build:` sections (`build: !reset null`), enforces `pull_policy: always` on the
verified `@sha256:...` image references, and injects `--no-build` on `up`. Because
`pull_policy: always` pulls by immutable digest, production hosts require registry connectivity
during deploys and rollbacks. For segregated emergency source-build fallback, operators must
explicitly pass `--allow-legacy-source-build`.

## Rollback

> When rolling back **past** the U7c release, stop `crawler-agent-inbox-executor`
> first, then restart only the services the rollback SHA defines and pass
> `--remove-orphans` so the retired container is removed rather than left running
> against the older schema.

The generic trusted wrapper deliberately fails with `incompatible release topology` when the
rollback tree does not define all current Python services; it never merges the current overlay into
a pre-U7c topology. For such an older rollback, stop the retired executor and use a separately
approved historical image/digest rollback procedure. Do not force the generic command below past
that guard.

PostgreSQL API startup requires `EGP_BACKGROUND_RUNTIME_MODE=external`. Do not fall back to
embedded mode: that would make API and executor ownership ambiguous. The generic command below is
only for a topology-compatible rollback target that still defines all five current Python services
(`migrate`, `api`, `webhook-executor`, `crawler-agent-inbox-executor`, and
`discovery-executor`). Roll back that application release while keeping the external topology:

```bash
# Stop BEFORE checking out the rollback SHA so a retired executor cannot remain
# active as an orphan. The target SHA used below must still define all five current
# Python services AND match the database's applied migration ledger (including 041/042+);
# otherwise hold admissions_off (pause-and-fix-forward).
docker compose --env-file .deploy/egp.env stop webhook-executor discovery-executor crawler-agent-inbox-executor
git worktree add --detach ../egp-rollback <previous-c1-compatible-release-sha>
./scripts/release_compose.sh \
  --source-root ../egp-rollback \
  --release-manifest /path/to/rollback-release-manifest.json \
  --promotion-receipt /path/to/rollback-promotion-receipt.json \
  --promotion-authority /path/to/rollback-promotion-authority.json \
  --project-name egp \
  --env-file "$PWD/.deploy/egp.env" \
  up -d --remove-orphans api webhook-executor discovery-executor crawler-agent-inbox-executor
curl -fsS https://api.example.com/ready
git worktree remove ../egp-rollback
```

> Segregated legacy source-build fallback requires explicitly passing
> `--allow-legacy-source-build` (mutually exclusive with `--release-manifest` /
> `--promotion-receipt`).

The current release keeps the trusted driver available while it builds the clean detached rollback
worktree. A revision may predate the wrapper itself only when it remains topology-compatible and
defines all five services; a pre-U7c or otherwise incompatible revision fails closed and requires
the separately approved historical image/digest procedure. Do not persist or hand-set
`EGP_RELEASE_SHA` in the deployment env file.

Keep the failed release SHA and logs for diagnosis, and return to the normal tracked deployment
branch after the incident.

Full rollback procedure: [`LIGHTSAIL_LOW_COST_LAUNCH.md` Roll back the application release](LIGHTSAIL_LOW_COST_LAUNCH.md#roll-back-the-application-release).
