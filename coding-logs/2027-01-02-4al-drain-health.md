# Coding Log — PR-4A-L: Scrape-Time Legacy Executor Drain Health (#154)

- **Date:** 2027-01-02
- **Branch:** `feat/scrape-time-executor-drain-health`
- **Base SHA:** `67c13d9a84ca5f0dc0963c1ba1b1dfe0b0c2ae6e` (`origin/main`, after PR #257)
- **Worktree:** `/Users/subhajlimanond/dev/worktrees/egp-w3d-4al-drain-health`
- **Primary checkout guard:** `/Users/subhajlimanond/dev/egp` and `.codex/coding-log.current` untouched (verified: `.codex/coding-log.current` still points to `coding-logs/2026-11-20-12-09-08 Coding Log (egp-worktree-delivery-sequence).md`).
- **Locked DREP:** `/Users/subhajlimanond/.gemini/antigravity-cli/brain/e5f2e903-6749-4e47-b18a-81b26e9b61e7/drep_pr4al_drain_health.md`
- **RepoPromptCE discovery provenance:** Bound to `/Users/subhajlimanond/dev/worktrees/egp-w3d-4al-drain-health` (`tab_name="PR-4A-L Executor Drain Health"`, verified via `git(op="log", count=1)` -> `67c13d9a`). Invoked read-only tools: `bind_context(op="list")`, `bind_context(op="bind", create_if_missing=true)`, `git(op="log", count=1)`, `file_search`.
- **Delivery status:** **HOLD** — QCHECK `LAND` achieved; awaiting explicit user approval before commit, push, PR creation, or worktree cleanup.

---

## Phase 1: Baseline RED Proof (Before Any Production Edits)

Command:
```bash
PATH="/opt/homebrew/opt/postgresql@15/bin:$PATH" EGP_REQUIRE_POSTGRES_TESTS=1 \
  ./.venv/bin/python -m pytest tests/operations/test_executor_drain_health.py -v --tb=short
```

Result: **9 failed in 6.14s** (all expected unimplemented-behavior failures; zero import/harness errors):
1. `test_bt1_metrics_requires_scrape_token_and_caddy_denies_metrics`: `AssertionError: Expected fail-closed 401/503 on unauthenticated /metrics, got 200`
2. `test_bt2_scrape_time_drain_state_transitions_without_operator_routes`: `egp_executor_drain_state` sample missing (`None == 1.0`)
3. `test_bt3_webhook_executor_heartbeats_constraints_fleet_maxima_and_cli_once`: `to_regclass('public.webhook_executor_heartbeats')` returned `None`
4. `test_bt4_compatibility_gauges_reflect_pg15_work_and_omit_on_outage`: `egp_discovery_queue_depth` remained `0.0` despite nonzero PG15 work
5. `test_bt5_f7_pending_job_with_reserved_run_reported_as_imbalance`: `egp_executor_terminalization_imbalance` missing (`None == 1.0`)
6. `test_bt6_container_heartbeat_cannot_mask_stale_native_agent`: `egp_executor_drain_state` missing (`None == 1.0`)
7. `test_bt7_db_unavailable_emits_unavailable_gauge_and_omits_fake_zeros`: `egp_executor_drain_health_unavailable` missing (`None == 1.0`)
8. `test_bt11_tenant_integrity_audit_rejects_extra_column_on_global_heartbeat`: `check_catalog_drift` returned `is_clean == True` after adding `error_message TEXT` to `crawler_runtime_heartbeats`
9. `test_bt12_prometheus_and_env_template_require_metrics_scrape_token`: `credentials_file: /run/secrets/egp_metrics_token` absent from `deploy/prometheus.yml`

---

## Phase 2: GREEN Implementation Summary (`F1..F25`)

### Database, Schema, Enums & Tenant Integrity
- `packages/db/src/migrations/044_webhook_executor_heartbeats.sql`: Created global operational heartbeat table `webhook_executor_heartbeats` with nullable `backlog_depth` (`>= 0`), closed-vocabulary `status` / `last_outcome` CHECK constraints, bounded `processor_id` grammar CHECK (`^[A-Za-z0-9._-]{1,128}$`), and non-duplicate partial/descending indexes.
- `packages/db/src/migrations/manifest.sha256`: Regenerated via `scripts/check_migration_manifest.py --write` (46 SQL files verified).
- `packages/shared-types/src/egp_shared_types/enums.py`: Added `WebhookExecutorStatus` and `WebhookExecutorDrainOutcome`.
- `packages/db/src/egp_db/tenant_integrity_registry.py` & `packages/db/src/egp_db/tenant_integrity_audit.py`: Updated table registry (48 tables), added `exact_allowed_columns` enforcement on all 3 global heartbeat tables (`crawler_runtime_heartbeats`, `crawler_agent_inbox_heartbeats`, `webhook_executor_heartbeats`), and added `unexpected_global_columns` drift detection.

### Repositories & Webhook Executor
- `packages/db/src/egp_db/repositories/webhook_heartbeat_repo.py`: Monotonic bounded-timeout upsert (`GREATEST`/`MAX` timestamps, nullable `backlog_depth`), strict `SAFE_WEBHOOK_PROCESSOR_ID_RE` validation, and `count_pending_webhook_deliveries`.
- `packages/db/src/egp_db/repositories/executor_drain_health_repo.py`: Atomic read-only snapshot collector using `REPEATABLE READ READ ONLY` on PG15 and `?mode=ro` + `PRAGMA query_only = ON` + `set_progress_handler` on SQLite; SQL-only aggregation CTEs (zero tenant/job/profile/token/URL identifiers cross the SQL boundary); hard `MAX_SCAN_ROWS = 5000` scan cap with explicit `truncated` propagation; PG15 `LIMIT 1` early-stop via singly-referenced bounded subquery + `WHERE EXISTS (...)` + short-circuited `OFFSET 5000` overflow probe; non-blocking async `PQcancel` (`SnapshotCancellationHandle.cancel()` with `RuntimeError` guard on helper thread start); end-to-end monotonic deadline across connect, queries, and cleanup; identity-bound `agent_id` discovery heartbeat with fresh vs usable native heartbeat separation; fleet-wide webhook timestamp maxima; `trigger_type <> 'fault_injection'` exclusion; F7 + bidirectional primary inbox (excluding `shadow`) + webhook imbalances.
- `packages/notification-core/src/egp_notifications/webhook_delivery.py`: Added `WebhookDeliveryBatchSummary` and `process_pending_with_summary`.
- `apps/api/src/egp_api/executors/webhook_delivery.py`: Fail-fast `get_webhook_executor_processor_id()` validation, fail-open heartbeats, serialized shutdown awaiting `in_flight_task` (including same-tick completions) before flipping `shutdown_flag` so in-flight `error` heartbeats and batch timestamps are preserved, and `--once` terminal `stopping` heartbeat.

### Collector, Metrics Registry & API `/metrics` Hardening
- `apps/api/src/egp_api/services/executor_drain_health.py`: `resolve_executor_topology_contract()` with symmetric validation across `supervised_legacy`, `supervised_legacy_pilot`, `container_local`, and `embedded_local`; `ExecutorDrainHealthCollector` with daemon worker owning `BoundedSemaphore(2)` until DB cleanup completes (`try/except BaseException` around `worker.start()`), side-effect-free `describe()`, atomic snapshot emission, omission of unobserved timestamps, and omission of all DB-derived & compatibility gauges on outage.
- `packages/observability/src/egp_observability/metrics.py`: App-local `_AppCompositeCollector`, `render_prometheus_metrics_for_collectors`, `instrument_fastapi_app(..., extra_collectors, suppressed_process_metric_names, auth_guard)` with `GET`/`HEAD`, `Cache-Control: no-store`, and untouched standalone `render_prometheus_metrics()`.
- `apps/api/src/egp_api/auth.py` & `apps/api/src/egp_api/config.py`: Strict printable non-comma ASCII Bearer token grammar, single ASCII space, constant-time `hmac.compare_digest` on ASCII bytes, `math.isfinite` float guards, and `CHANGE_ME*` placeholder rejection on `EGP_METRICS_SCRAPE_TOKEN`.
- `apps/api/src/egp_api/bootstrap/{repositories,services,middleware}.py` & `apps/api/src/egp_api/main.py`: Dedicated pre-`OPTIONS`/non-CORS/pre-pilot `/metrics` branch returning direct `JSONResponse` with `Cache-Control: no-store` and zero CORS headers.

### Ingress, Monitoring, Launch Gates & Docs
- `deploy/caddy/Caddyfile`: Fail-closed `403` on `/metrics` and `/metrics/*`.
- `deploy/prometheus.yml` & `docker-compose.monitoring.yml`: `scrape_timeout: 10s`, Bearer `credentials_file: /run/secrets/egp_metrics_token`, and Compose `secrets.egp_metrics_token`.
- `docker-compose.yml`, `docker-compose-localdev.yml`, `deploy/.env.production.example`: Empty fail-closed `EGP_METRICS_SCRAPE_TOKEN` default, pilot-safe empty `EGP_EXPECTED_EXECUTOR_TOPOLOGY`/`EGP_CRAWLER_AGENT_ID` defaults in prod Compose (`container_local` in localdev), and `EGP_METRICS_SCRAPE_TOKEN` in Required env template.
- `scripts/launch_gate_oracles.py` & `scripts/check_launch_gates.sh`: `--metrics-token-file` / `EGP_METRICS_SCRAPE_TOKEN` sent strictly to API `metrics_url`, scrubbed from `_scrubbed_child_env`, argv `--metrics-token` forbidden.
- `docs/OBSERVABILITY.md` & `docs/LIGHTSAIL_LOW_COST_LAUNCH.md`: Documented scrape-time drain health metrics, secret file provisioning (`sudo tee ... >/dev/null`), and compose bring-up (`up -d api prometheus grafana`).

### Do-Not-Touch Audit (Verified Untouched via `git status --short`)
- `infrastructure/grafana/alerts.yml` (`PR-4B-L`) — untouched
- `infrastructure/grafana/dashboard.json`, `deploy/grafana/dashboards/egp-overview.json` — untouched
- `apps/api/src/egp_api/services/readiness_service.py` (`PR-2A`) — untouched
- PR-1G pilot/operator policy files (`pilot_exposure.py`, `operator_admission_service.py`, `pilot_operator.py`) — untouched
- `apps/worker/src/egp_worker/*` (`PR-C1`–`PR-C4`) — untouched
- Historical migrations `001`–`043` — untouched
- `apps/web/src/lib/generated/openapi.json` & `api-types.ts` — untouched (and OpenAPI export byte-parity verified via `cmp -s`)

---

## Phase 3: Final Verification Gates (Post-All-Fixes)

### 3× Consecutive PG15 Stability Runs (22 Mandatory & Draft B Regression Suites)
Command:
```bash
for run in 1 2 3; do
  PATH="/opt/homebrew/opt/postgresql@15/bin:$PATH" EGP_REQUIRE_POSTGRES_TESTS=1 ./.venv/bin/python -m pytest -q \
    tests/operations/test_executor_drain_health.py \
    tests/phase2/test_observability_metrics.py \
    tests/operations/test_observability_stack.py \
    tests/operations/test_tenant_integrity_audit.py \
    tests/operations/test_env_template.py \
    tests/phase1/test_api_readiness.py \
    tests/phase1/test_migration_runner.py \
    tests/operations/test_launch_gates.py \
    tests/operations/test_deferred_items_ledger.py \
    tests/operations/test_capture_completion_activation.py \
    tests/phase2/test_webhook_executor.py \
    tests/phase3/test_crawler_agent_inbox_health.py \
    tests/operations/test_f7_terminalization_postgres.py \
    tests/operations/test_release_manifest.py \
    tests/phase1/test_api_discovery_spawn.py \
    tests/phase2/test_notification_dispatch.py \
    tests/phase2/test_webhook_security.py \
    tests/phase3/test_crawler_agent_schema.py \
    tests/phase3/test_crawler_agent_shadow_parity.py \
    tests/phase4/test_auth_api.py \
    tests/phase4/test_pilot_exposure.py \
    tests/concurrency/test_pilot_admission_postgres.py
done
```
- **Run 1/3:** `405 passed, 3 skipped in 76.12s` (exit `0`)
- **Run 2/3:** `405 passed, 3 skipped in 74.87s` (exit `0`)
- **Run 3/3:** `405 passed, 3 skipped in 75.38s` (exit `0`)
- *(Docker `caddy validate` and `promtool check config` both ran and passed inside `tests/operations/test_observability_stack.py`.)*

### Static, Manifest, Lockfile, OpenAPI & Hygiene Gates
- `./.venv/bin/ruff check apps/ packages/ tests/ scripts/` — `All checks passed!` (exit `0`)
- `./.venv/bin/python -m compileall -q apps packages` — exit `0`
- `/Users/subhajlimanond/dev/egp/.tools/uv-0.11.32/bin/uv lock --check` — `Resolved 93 packages in 21ms` (exit `0`)
- `./.venv/bin/python scripts/check_migration_manifest.py --check` — `migration manifest verified: 46 file(s)` (exit `0`)
- `./.venv/bin/python scripts/export_openapi_schema.py --output /tmp/pr4al-openapi-final.json && cmp -s /tmp/pr4al-openapi-final.json apps/web/src/lib/generated/openapi.json` — byte-identical (exit `0`; `apps/web/node_modules` absent in linked worktree)
- `test ! -e test.sqlite3` — exit `0`

---

## Phase 4: Dual-Tier Blocking QCHECK (`g2-agy-qcheck`) Provenance & Findings Disposition

### Round 1 — Discovery (True Cross-Family Dual-Tier)
- **Tier 1 (Empirical):** Fresh read-only Gemini `research` subagent (`conversationId: 254d475b-5e27-487b-941d-45c322e9c0c0`, `Model: inherit`) — `COVERAGE: COMPLETE`, found **2 HIGH, 4 MEDIUM, 1 LOW**.
- **Tier 2 (Semantic — True Cross-Family):** Fresh read-only `codex exec` pinned to **OpenAI `gpt-6.3-astra`, effort `high`, ChatGPT subscription auth** (`--ignore-user-config --ignore-rules --ephemeral --no-subagents --no-read-memories --web-search disabled -s read-only`), start `2027-01-02T00:40:56Z`, end `2027-01-02T00:46:07Z`, exit `0`, 204 lines, prompt SHA256 `5669306ec950594192ae2b6d7d16d54493801d1a316fd01a47d201e31785c77f`, output retained at `/Users/subhajlimanond/.gemini/antigravity-cli/brain/208164a8-a9ff-4b30-a4cc-546c8d738e7b/scratch/qcheck-astra.md` — `COVERAGE: COMPLETE`, found **4 HIGH, 8 MEDIUM, 3 LOW**.
- **R1 Batch Remediation:** All 6 HIGH, 12 MEDIUM, and 4 LOW findings verified against source and fixed in one batch (SQL-only aggregation boundary, worker-owned `BoundedSemaphore(2)` until cleanup, end-to-end monotonic deadline + cancellation handle, pre-join candidate `LIMIT 5001` caps, fresh native error preservation, pilot-safe Compose env defaults, UTC-aware fallback timestamps, non-blocking cancellation, fleet-wide webhook timestamp maxima, `fault_injection` exclusion, strict ASCII Bearer token grammar, etc.). Re-verified with 3× PG15 stability runs (`403 passed, 3 skipped` × 3).

### Round 2 — Scoped Confirmation (Quota-Exhaustion Fallback Disclosed)
- **Tier 1 R2 (Empirical):** Fresh read-only Gemini `research` subagent (`conversationId: 77c619ef-98ce-4383-96c8-2ca5ad3f481a`, `Model: inherit`) — `COVERAGE: COMPLETE`, 11/11 R1 remediations confirmed `FIXED`, **0 findings**, **`VERDICT: LAND`**.
- **Tier 2 R2 Primary Attempt (`codex exec` `gpt-6.3-astra`, `high`):** Start `2027-01-02T00:57:58Z`, end `2027-01-02T01:01:43Z`, prompt SHA256 `deb523141fad4950cd4b6cc3ad8f7acc8b1af59e3cddae116afcc3edcdf5b05d`, exited `1` due to confirmed ChatGPT subscription quota exhaustion (`"You've hit your usage limit ... try again at 11:17 AM"` retained in `scratch/qcheck-r2-astra.jsonl`).
- **Tier 2 R2 Automatic Fallback (`Gemini Carbon (High)` — `same-family fallback; not cross-family independent`):** Per `secondary-routing-gemini.md`, dispatched one fresh read-only `research` subagent pinned to `Model: "Gemini Carbon (High)"` (`conversationId: be6d91ea-1aaf-4082-85c2-f38919dfc7e2`). Assurance limit noted: shares Gemini model family with primary implementer (note R1 full-slice semantic review *did* achieve true cross-family OpenAI `gpt-6.3-astra`/`high` coverage). Returned `COVERAGE: COMPLETE`, **`VERDICT: REVISE`** with **2 HIGH, 2 MEDIUM, 2 LOW**:
  - `R2-H1` (HIGH): Webhook `shutdown_flag` set before awaiting `in_flight_task` could suppress in-flight `error` heartbeats and batch timestamps → **FIXED** (await `in_flight_task` before flipping `shutdown_flag`).
  - `R2-H2` (HIGH): Synchronous blocking `conn.cancel()` on scrape caller thread + unguarded `worker.start()` semaphore leak → **FIXED** (async daemon `PQcancel` dispatch + `try/except BaseException` releasing `BoundedSemaphore(2)` if `worker.start()` fails).
  - `R2-M1` (MEDIUM): `SQL_DISCOVERY_LAST_RUN_FINISHED_BY_STATUS` & `SQL_DISCOVERY_LAST_RUN_ACTIVITY` truncation / early-stop → **PARTIALLY FIXED in R2, FULLY FIXED in R3**.
  - `R2-M2` (MEDIUM): `_before_final_query_hook` placement & 2-scrape HTTP `/metrics` atomicity proof → **PARTIALLY FIXED in R2, FULLY FIXED in R3**.
  - `R2-L1` (LOW): Docs `sudo tee` stdout redirect `>/dev/null` and `api` in `OBSERVABILITY.md` §2.2 → **FIXED**.
  - `R2-L2` (LOW): Fail-fast `get_webhook_executor_processor_id()` grammar check → **FIXED**.

### Round 3 — Explicit Recorded High-Blast-Radius Scoped Confirmation (`g2-agy-qcheck` Rule #7)
- **Explicit Policy Decision:** Because PR-4A-L touches both a database migration (`044_webhook_executor_heartbeats.sql`) and `/metrics` authentication, an explicit bounded Round 3 scoped confirmation strictly covering the 6 R2 remediations was recorded and executed per `g2-agy-qcheck` rule #7. Because `codex` ChatGPT quota remained exhausted until 11:17 AM (~3.5h out), Tier 2 R3 used the automatic `Gemini Carbon (High)` fallback (`same-family fallback; not cross-family independent`).
- **R3 Initial Pass:**
  - **Tier 1 R3** (`conversationId: 558e3866-8d6f-42c9-ba5f-faae3809d204`, `Model: inherit`) & **Tier 2 R3** (`conversationId: c7fe7e91-2836-44fc-94cb-80e228c0adb8`, `Model: Gemini Carbon (High)`) independently confirmed **0 CRITICAL, 0 HIGH** (`R2-H1`, `R2-H2`, `R2-L1`, `R2-L2` all `FIXED`) and converged on 2 surgical MEDIUM + 2 LOW items:
    - `R3-M1` (MEDIUM): Rewrote `SQL_DISCOVERY_LAST_RUN_FINISHED_BY_STATUS` & `SQL_DISCOVERY_LAST_RUN_ACTIVITY` to singly-referenced inline subquery + `WHERE EXISTS (...)` + `LIMIT 1` early-stop + short-circuited `CASE WHEN EXISTS (SELECT 1 FROM matched) THEN FALSE ELSE EXISTS (... LIMIT 1 OFFSET {p}) END`; verified on PG15 normal-planner `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` that inner `crawl_runs` and `discovery_jobs` scan **exactly 1 row** out of 300 with `0` overflow `SubPlan` loops.
    - `R3-M2` (MEDIUM): Added a 2-scrape HTTP `/metrics` concurrent-commit `REPEATABLE READ` isolation test in `test_bt7` proving mid-transaction commits (`discovery_jobs` + `webhook_deliveries`) are absent from Scrape #1 and appear consistently together in Scrape #2.
    - `R3-L1` (LOW): Fixed same-tick `in_flight_task` completion + cancellation cleanup in `run_webhook_delivery_loop()`.
    - `R3-L2` (LOW): Guarded `threading.Thread(...).start()` in `SnapshotCancellationHandle.cancel()` with `try/except RuntimeError: pass`.
- **R3 Post-Fix Final Sign-Off (after final 3× PG15 stability runs `405 passed, 3 skipped` × 3):**
  - **Tier 1 R3** (`558e3866-8d6f-42c9-ba5f-faae3809d204`, `Model: inherit`): All 4 items `FIXED`, **0 findings**, `COVERAGE: COMPLETE`, **`VERDICT: LAND`**.
  - **Tier 2 R3** (`c7fe7e91-2836-44fc-94cb-80e228c0adb8`, `Model: Gemini Carbon (High)`, `same-family fallback; not cross-family independent`): All 4 items `FIXED`, **0 findings**, `COVERAGE: COMPLETE`, **`VERDICT: LAND`**.

---

## Final Summary Disposition
- **CRITICAL:** 0 open
- **HIGH:** 0 open (all 6 R1 + 2 R2 fixed & confirmed)
- **MEDIUM:** 0 open (all 12 R1 + 2 R2/R3 fixed & confirmed)
- **LOW:** 0 open (all 4 R1 + 2 R2 + 2 R3 fixed & confirmed)
- **Overall Gate Verdict:** **`LAND`** — Ready for user review and explicit authorization before Git commit/push/PR.
