# Coding Log — Wave 3 / Lane D (Part 2): `PR-4B-L` (`feat/load-test-and-route-operational-alerts`, `Refs #154`)

- **Date:** 2027-01-02
- **Worktree:** `/Users/subhajlimanond/dev/worktrees/egp-w3d-4bl-drain-alerts`
- **Branch:** `feat/load-test-and-route-operational-alerts`
- **Base SHA:** `390806b83f7dfb731680963238a5af70e187ed0e` (`origin/main`, immediately after PR #258 `PR-4A-L` and PR #259 `PR-C5`)
- **Primary repo custody:** `/Users/subhajlimanond/dev/egp` and its `.codex/coding-log.current` were NOT modified.
- **Issue linkage:** `Refs #154` (per Locked Decision `4A` — keeps `#154` open until separately authorized `OP-3` live receiver delivery proof is completed).

---

## 1. Locked User Decisions & Planning Provenance (`g2-agy-planning`)

### Locked User Decisions
- **1A (Frozen Alert Receiver Topology):** Prometheus (`prom/prometheus:v3.11.3`, `--web.external-url=http://127.0.0.1:9090`) → Alertmanager (`prom/alertmanager:v0.31.1`, loopback-only `127.0.0.1:9093:9093`, `--config.file=/etc/alertmanager/alertmanager.yml`, `--storage.path=/alertmanager`, `--cluster.listen-address=`, `--web.external-url=http://127.0.0.1:9093`) → private HTTPS webhook via Docker Compose secret `url_file: /run/secrets/egp_alert_webhook_url` (`EGP_ALERT_WEBHOOK_URL`, `send_resolved: true`, `http_config.follow_redirects: false`). Grafana alerting explicitly disabled (`GF_UNIFIED_ALERTING_ENABLED: "false"`, zero `deploy/grafana/provisioning/alerting/`).
- **2A (Drain-State Rule Mapping):** `apps/api/src/egp_api/services/executor_drain_health.py` untouched (6 one-hot states). `EGPExecutorDeadWithBacklog` expressed directly over `egp_executor_heartbeat_usable == 0` combined with `due`/`leased` backlog or `stale_leases > 0` on expected executors (`egp_executor_expected == 1`), with Alertmanager `inhibit_rules` suppressing redundant `EGPExecutorWedged` / `DeadIdle` / `DrainStateUnknown`.
- **3B (Cross-Family Draft B):** Run fresh read-only `codex exec` (`gpt-6.3-astra`, `high`) after quota reset before worktree creation.
- **4A (GitHub Keyword):** `Refs #154`.

### Historical Fallback Draft B (Prior Session — Preserved for Audit)
- **Attempt 1 (outage):** `codex exec` (`gpt-6.3-astra`, `high`), `2027-01-02T03:54:02Z`–`03:54:05Z`, PID `20008`, exited `1` (ChatGPT quota limit prior to 11:17 AM GMT+7 reset).
- **Fallback (historical only; same-family, not cross-family independent):** Fresh read-only Gemini `research` subagent (`Model: "Gemini Carbon (High)"`, `conversationId: f349d301-1c3c-4bc8-abb3-ad59b10eca8e`) → `COVERAGE: COMPLETE`, 11 findings (`B-C1..B-L2`) folded into Locked DREP (`drep_pr_4bl_drain_alerts.md`).

### Qualified Cross-Family Draft B (This Session — OpenAI `gpt-6.3-astra`, `high`)
- **Route:** Fresh read-only `codex exec` (`-s read-only --ignore-user-config --ignore-rules --ephemeral --no-subagents --no-read-memories --web-search disabled --skip-git-repo-check -m gpt-6.3-astra --effort high`, ChatGPT subscription auth).
- **Provenance:** `2027-01-02T06:47:22Z`–`06:54:02Z` (6m40s), PID `58822`, exit `0`, prompt SHA-256 `206eb65ddd1649a0b11c34653880b6ccb07b4aeddfa233adb1f72940c9823f4f`.
- **Result:** `COVERAGE: COMPLETE`, `LOCKED_DECISION_BLOCKER: NONE` (all 3 locked decisions `1A`/`2A`/`4A` confirmed **KEEP**), `RECOMMENDATION: REVISE` (0 CRITICAL, 8 HIGH, 20 MEDIUM, 8 LOW tactical refinements).
- **Key Dispositions Folded Before Coding:**
  - `H1` (Accepted): Switched monitoring bring-up/rotation docs & tests to promoted-release-safe `up -d --no-deps prometheus alertmanager grafana` and `./scripts/release_compose.sh ... up -d --no-deps --force-recreate api`.
  - `H2` (Accepted): Added `http_config.follow_redirects: false`, non-echoing validated HTTPS preflight (`docs/OBSERVABILITY.md`, `LIGHTSAIL_LOW_COST_LAUNCH.md`, `SECRET_ROTATION.md`), and documented `OP-3` boundary (`/-/ready` does not prove live delivery).
  - `H3` (Accepted): Added `egp_executor_expected{job="egp_api", executor="discovery_legacy"} == 1` guard to Rule 20 (`EGPDiscoveryUnexpectedExternalHeartbeat`).
  - `H4` (Accepted): Handled missing activity timestamp while active runs exist (`unless on(job, instance)`) with normalized `{job, instance}` labels in Rule 21 (`EGPDiscoveryDurableRunProgressStalled`), accurately documenting fleet-wide scope.
  - `H5` (Accepted): Seeded sentinel `crawl_runs` row against a separate terminal legacy job (zero `due`/`imbalance` distortion), used UTC `%Y-%m-%d %H:%M:%S.%f` timestamps, and asserted exact collector metrics before Alertmanager polling.
  - `H6` (Accepted): Added explicit Prometheus target/Alertmanager/22-rule readiness barriers and scaled `scrape_timeout: 1s <= scrape_interval: 1s`, `group_wait: 1s`, `group_interval: 1s`, `resolve_timeout: 5s`.
  - `H7` (Accepted): Relabeled drill `instance` to `"api:8000"` so `host.docker.internal:<port>` never leaks into alert labels; asserted `generatorURL`, `externalURL`, and sanitized labels separately.
  - `H8` (Accepted): Documented `EGPAlertmanagerDown` local visibility and Prometheus/Alertmanager notification-failure query checks.
  - `M2/M3/M5/M11/M12/M15/M16/M19` (Accepted): Excluded `/metrics|/ready|/health|/live` from API p99/5xx rules; tightened Rule 18 `for: 3m` (< 300s default circuit reset); tested real missing read-only SQLite `db_unreachable` path in T7; configured explicit external `supervised_legacy` topology; added ordered firing → recovery trajectories in `alerts_test.yml`; used structured YAML/JSON assertions in T3/T8; fixed rollback Compose commands.

### Discovery Coverage
- Bound `RepoPromptCE` cleanly to `/Users/subhajlimanond/dev/worktrees/egp-w3d-4bl-drain-alerts` (`create_if_missing=true`, `tab_name="PR-4B-L Drain Alerts"`), verified `git(op="log", count=1)` at `390806b8`, and used read-only `RepoPromptCE` `read_file` across `scripts/release_compose.sh`, `packages/observability/src/egp_observability/metrics.py`, `packages/db/src/egp_db/repositories/executor_drain_health_repo.py`, `apps/api/src/egp_api/main.py`, `tests/support/app_factory.py`, and existing test/doc targets.

---

## 2. TDD RED → GREEN Execution (`g2-agy-coding`)

### RED Proof (Before Any Production/Config/Docs Edits)
- Authored `T1–T10` across `tests/operations/test_observability_stack.py`, `tests/operations/test_alert_routing_drill.py`, `tests/operations/test_env_template.py`, and `tests/phase2/test_observability_metrics.py`.
- Command: `EGP_REQUIRE_OBSERVABILITY_DOCKER_TESTS=1 uv run --frozen --no-sync python -m pytest tests/operations/test_observability_stack.py tests/operations/test_alert_routing_drill.py tests/operations/test_env_template.py tests/phase2/test_observability_metrics.py -v --tb=short`
- Result: **14 failed, 48 passed** — every targeted test failed for the exact expected pre-implementation gap (missing `alertmanager` service, missing `deploy/alertmanager.yml`, missing `alerts_test.yml`, legacy `job="egp-api"` / worker-counter rules, missing `EGP_ALERT_WEBHOOK_URL`, missing PR-4A-L dashboard panels, missing Alertmanager docs).

### Implementation Summary (15 Files — Zero Do-Not-Touch Files Modified)
- `infrastructure/grafana/alerts.yml`: 22 canonical Prometheus alert rules across 3 groups (`egp-observability`, `egp-executor-drain-health`, `egp-discovery-native-tunnel`) on `job="egp_api"` + `job="alertmanager"`; inhibited targets ordered before inhibitors in `egp-executor-drain-health` to prevent simultaneous-recovery un-inhibition flaps.
- `infrastructure/grafana/alerts_test.yml`: Declarative `promtool test rules` suite covering healthy/draining/expected==0 non-firing, independent `due`/`leased`/`stale_leases` branches, 6m DB-outage suppression, `/live` & `/metrics` probe exclusions, and ordered firing → recovery trajectories for all 22 rules.
- `deploy/alertmanager.yml`: Single `egp-ops-webhook` receiver reading `url_file: /run/secrets/egp_alert_webhook_url`, `send_resolved: true`, `http_config.follow_redirects: false`, zero plaintext URLs, and 5 modern `source_matchers`/`target_matchers` `inhibit_rules`.
- `deploy/prometheus.yml`: Added `alerting.alertmanagers` (`alertmanager:9093`), `rule_files: ["/etc/prometheus/alerts.yml"]`, and `job_name: alertmanager`.
- `docker-compose.monitoring.yml`: Mounted canonical `alerts.yml` + `--web.external-url=http://127.0.0.1:9090` on `prometheus`; added `alertmanager` (`prom/alertmanager:v0.31.1`, `127.0.0.1:9093:9093`, `egp_alertmanager_data`, `egp_alert_webhook_url` secret, 4 CLI flags); set `GF_UNIFIED_ALERTING_ENABLED: "false"` on `grafana` (preserving `/var/lib/grafana/dashboards:ro` mount); zero `depends_on`.
- `deploy/.env.production.example`: Added `EGP_ALERT_WEBHOOK_URL=https://alerts.example.invalid/CHANGE_ME_ALERT_WEBHOOK` in `# Section: optional`.
- `infrastructure/grafana/dashboard.json` & byte-identical `deploy/grafana/dashboards/egp-overview.json`: Retained panels 1–13 (all 19 `EXPECTED_METRIC_NAMES`) and added panels 14–19 (sequential IDs, `job="egp_api"`, 21 operational `PR-4A-L` metric families).
- `docs/OBSERVABILITY.md`, `docs/LIGHTSAIL_LOW_COST_LAUNCH.md`, `docs/SECRET_ROTATION.md`: Documented frozen Alertmanager topology, non-echoing validated single-quoted `EGP_ALERT_WEBHOOK_URL` setup/rotation, promoted-release-safe `--no-deps` rollout/rotation via `release_compose.sh`, subshell offline `promtool`/`amtool` validators (`--user uid:gid`, `set -e`), rollback ordering, and `OP-3` live-delivery boundary.
- `tests/operations/test_observability_stack.py`, `tests/operations/test_alert_routing_drill.py`, `tests/operations/test_env_template.py`, `tests/phase2/test_observability_metrics.py`: Full drift, offline container validator, and real-container E2E drill coverage.

---

## 3. Verification Gates

- `uv lock --check`: **PASS**
- `uv run --frozen --no-sync ruff check apps/ packages/ tests/ scripts/`: **PASS** (`All checks passed!`)
- `uv run --frozen --no-sync ruff format --check` on all 4 touched test files: **PASS** (11 untouched pre-existing repo files in Do-Not-Touch paths were left untouched).
- `uv run --frozen --no-sync python -m compileall -q apps packages scripts`: **PASS**
- **Pre-QCHECK 3× consecutive repeats** (`EGP_REQUIRE_OBSERVABILITY_DOCKER_TESTS=1`, PG15):
  - Repeat 1: `88 passed in 41.29s`
  - Repeat 2: `88 passed in 42.28s`
  - Repeat 3: `88 passed in 40.85s`
- **Full affected suites** (`tests/operations/`, `tests/phase2/`, `test_egp_crawler.py`, with `/opt/homebrew/opt/postgresql@15/bin` on `PATH`):
  - `1187 passed` + `tests/operations/test_backup_scripts_cli.py` `7 passed` → **1188/1188 passed** (2 expected skips in unrelated suites).
- **Post-R1 3× consecutive repeats** (after fixing Grafana mount parity, `/live` exclusion, rule ordering for simultaneous-recovery inhibition stability, and full drill sanitization):
  - Repeat 1: `88 passed in 47.95s`
  - Repeat 2: `88 passed in 48.61s`
  - Repeat 3: `88 passed in 46.31s`
- **Post-R2 / Final Verification Pass:** `88 passed in 47.48s` (+ post-R3 doc-only check).

---

## 4. Blocking Pre-Commit Review (`g2-agy-qcheck`)

### Round 1 (Parallel Tier 1 + Tier 2)
- **Tier 1 (Empirical — Fresh Read-Only Gemini `research` subagent `5a41bfab-0476-4739-aca0-9061606935bc`):** `COVERAGE: COMPLETE`, `VERDICT: FIX_REQUIRED` (1 HIGH: Grafana dashboard mount `/etc/grafana/dashboards` vs `/var/lib/grafana/dashboards`; 2 MEDIUM: Linux UID 65534 offline validator permissions & unquoted `$` webhook URL; 2 LOW: masked `stale_leases` branch & drill comment/discovery-group outage check).
- **Tier 2 (Semantic, Cross-Family — Fresh Read-Only `codex exec`, OpenAI `gpt-6.3-astra`, `high`):** `2027-01-02T07:10:46Z`–`07:14:05Z`, PID `4674`, exit `0`, prompt SHA-256 `dcf8c38f90b4ec2a3d81760dceeb1742f78dfabf7d01d04d3f1fa4a49f379835` → `VERDICT: FIX_REQUIRED` (0 CRITICAL, 3 HIGH: Grafana mount parity `H1`, webhook interpolation/echo `H2`, missing `--no-deps` on `release_compose.sh` API rotation `H3`; 6 MEDIUM: drill `prometheus.yml` reuse `M1`, drill timing/history `M2`, vacuous negative tests & inhibit target assertions `M3`, `/live` probe exclusion `M4`, rollback Alertmanager ordering `M5`, full payload/`/api/v2/status` sanitization `M6`; 4 LOW).
- **Disposition:** All R1 findings verified and fixed in one batch pass, plus fixed the simultaneous-recovery `EGPExecutorWedged` un-inhibition flap caught during Post-R1 Repeat 2/3 by ordering inhibited targets before inhibitors inside `egp-executor-drain-health` in `alerts.yml` and widening scaled onset gap (`1m→2s`, `2m→4s`), then confirmed **3× consecutive repeats (`88 passed × 3`)**.

### Round 2 Confirm (Parallel Tier 1 + Tier 2 — Scoped to R1 Fix Pass)
- **Tier 1 R2 Confirm (Fresh Read-Only Gemini `research` subagent `088d6d1e-d9ac-4169-a2ab-0f74f8f768dc`):** `COVERAGE: COMPLETE`, **`VERDICT: LAND`** (0 CRITICAL, 0 HIGH, 0 MEDIUM, 2 LOW nits).
- **Tier 2 R2 Confirm (Cross-Family `codex exec`, `gpt-6.3-astra`, `high`):** `2027-01-02T07:24:21Z`–`07:26:13Z`, PID `19409`, exit `0`, prompt SHA-256 `e9bf982beb0b0185af261a8675973cc52b107d0403d59d2f022cff5759867353` → confirmed all core production/compose/alert/drill fixes, flagged 1 HIGH strictly in the new docs Python webhook preflight snippet (`assert` under `-O`, uncaught `ValueError` echoing malformed URL, trailing-dot `.invalid.`, empty `@` userinfo) + 3 MEDIUM + 2 LOW.

### Round 3 Scoped Confirm (Recorded Security-Snippet Decision — Tier 2 `gpt-6.3-astra`, `high`)
- **Justification (per `g2-agy-qcheck` rule 7):** Narrow recorded confirm strictly for the security-sensitive secret-handling preflight snippet in operator docs + 5 tiny docs/drill nits (zero production config/rule/auth logic changed).
- **Tier 2 R3 Confirm (`codex exec`, `gpt-6.3-astra`, `high`):** `2027-01-02T07:28:12Z`–`07:28:43Z`, PID `23836`, exit `0`, prompt SHA-256 `4354e13e490cfcd69a127f1884ea4b415076338b074f535dd92c50fc840488e5` → `COVERAGE: COMPLETE`, **0 CRITICAL, 0 HIGH** (1 MEDIUM: add `set -e` inside §2.4 validator subshell; 1 LOW: drop `.strip()` before ASCII validation so leading/trailing tabs are rejected). Both applied cleanly immediately after.
- **Final Gate Status:** **`LAND`** (0 verified CRITICAL/HIGH across both Tier 1 Gemini and Tier 2 cross-family OpenAI `gpt-6.3-astra` `high`; every MEDIUM/LOW fixed).

---

## 5. Delivery Status & Worktree Custody

- **Status:** **PAUSED BEFORE COMMIT / PUSH / PR CREATION** awaiting explicit user authorization.
- **Active Session Worktree:** `/Users/subhajlimanond/dev/worktrees/egp-w3d-4bl-drain-alerts` (branch `feat/load-test-and-route-operational-alerts`, uncommitted clean scoped diff).
- **Untouched Primary Checkout:** `/Users/subhajlimanond/dev/egp` remains completely untouched.
