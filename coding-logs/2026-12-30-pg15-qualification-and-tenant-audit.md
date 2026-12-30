# Coding Log — Wave 1 / Lane D: PG15 Qualification Lanes (`PR-0B`) & Read-Only Tenant Integrity Audit (`PR-2E`)

## 0. Repo Profile, Worktree Custody & Baseline Verification

- **Date:** 2026-12-30
- **Reference checkout (read-only, untouched):** `/Users/subhajlimanond/dev/egp` (`origin/main` = `bfd140a16bed215642966cb91d275ce7e07e79ef`, Merge PR #239).
- **Implementation worktree:** `/Users/subhajlimanond/dev/worktrees/egp-w1d-pg15-lanes-tenant-audit`
- **Branch:** `feat/pg15-qualification-and-tenant-audit` (branched from `origin/main` `bfd140a1`).
- **Runtime & Toolchain:** Python 3.12 (worktree `.venv`), pinned `uv 0.11.32` (`/Users/subhajlimanond/dev/egp/.tools/uv-0.11.32/bin/uv`), `ruff 0.15.9`, `pytest 9.1.1`, `psycopg 3.3.4`, `sqlalchemy 2.0.51`, Homebrew PostgreSQL 15.13 (`/opt/homebrew/opt/postgresql@15/bin`), Node.js + TypeScript 5.9.3 + Vitest 4.1.6 (`apps/web`).
- **RepoPromptCE discovery:** Bound to `/Users/subhajlimanond/dev/worktrees/egp-w1d-pg15-lanes-tenant-audit` (`feat/pg15-qualification-and-tenant-audit@bfd140a1`) during planning (`bind_context`, `git`, `get_code_structure`, `file_search`, `read_file`). Zero mutating RepoPrompt tools used.
- **Coding-log guard:** Primary `/Users/subhajlimanond/dev/egp/.codex/coding-log.current` untouched. Worktree-local `.codex/coding-log.current` created in this clean feature worktree pointing to this log.
- **Disposition:** `production` (uncommitted feature branch; zero commit/push/PR/merge/deploy actions taken without explicit user authorization).
- **File Boundary Compliance:**
  - **Do-Not-Touch verified clean (0 edits):** `apps/worker/`, `apps/api/`, `apps/web/package.json`, `apps/web/package-lock.json`, `apps/web/src/`, `packages/notification-core/`, `packages/db/src/migrations/`, `pyproject.toml`, `uv.lock`. Zero SQL migrations and zero OpenAPI changes.
  - **User-authorized boundary expansion:** Fixed 11 pre-existing strict-mode mock-shape TypeScript errors across 4 files under `apps/web/tests/` (`billing-page.spec.ts`, `api.test.ts`, `generated-api-types.test.ts`, `hooks.test.ts`) surfaced by `apps/web/tsconfig.tests.json` without weakening strictness, plus a 1-line query-string separator fix in `tests/phase2/test_exact_canary_claim.py` for socket URLs carrying `?host=...`.

## 1. Independent Draft B (Planning) Provenance

- **Route:** Cross-family OpenAI `gpt-6.3-astra` at `high` via read-only `codex exec` (`ROLE=second-planner`).
- **Retained artifacts:** `/private/tmp/egp-w1d-planning/second-planner-prompt.md`, `/private/tmp/egp-w1d-planning/second-planner-astra.md` (`Verdict: CONCERNS`, `B1`–`B19`), `/private/tmp/egp-w1d-planning/second-planner-astra.jsonl`.
- **Key Draft B requirements incorporated:** centralized mandatory enforcement on `postgres_binaries_available()` (`B1`), no destructive ambient `DATABASE_URL` fallback (`B2`), resolved coherent PG15 binary paths (`B3`/`B4`), persistent local-dev compatibility (`B5`), directly supervised foreground `postgres` child with deterministic cleanup (`B6`), separate live-PG/socket contender & identity-mismatch proofs (`B7`), hostile `PG*` env + `%70ostgres` compatibility (`B8`), controlled-PATH missing-binary check (`B9`), explicit `SOURCE_ONLY_VARS` entries in `test_env_template.py` (`B10`), Ubuntu PGDG PG15 provisioning with `policy-rc.d` (`B11`), non-vacuous workflow checks + legitimate platform skips (`B12`/`B13`), user-approved strict `apps/web/tests/` fixes without weakening `tsconfig.tests.json` (`B14`), sequential full Playwright suite (`B15`), full 45-table / 86-FK bidirectional catalog drift (`B16`/`B17`), classified 43-enum vocabulary check (`B18`), and polymorphic `audit_log_events` ownership + documented `tenant_storage_settings` producer drift (`B19`).

## 2. Implementation Summary

### PR-0B-1 — PG15 Fixture Target Isolation
- `packages/db/src/egp_db/dev_postgres.py`:
  - Added distinct typed target exceptions (`PostgresBinaryUnavailableError`, `PostgresVersionMismatchError`, `PostgresStartupIsolationError`) and strict PG15 binary resolution (`resolve_postgres_binaries`, `probe_postgres_binary_major`, `verify_postgres_server_major`, `require_postgres_target`, `resolve_ci_postgres_contract_url`, `is_postgres_tests_required`).
  - Hardened `TempPostgresCluster`: defaults to isolated short-path Unix-socket clusters (`-k /tmp/egp-pgs-*`, `listen_addresses=`) with direct foreground `postgres` child supervision, unique `cluster_name` + `data_directory` + `server_version_num` verification, hostile `PG*` env isolation (including `PGSSLMODE=disable` on TCP mode), bounded TCP bind-conflict recovery (including when a live foreign PostgreSQL server holds the contended port), PostgreSQL Fast Shutdown (`SIGINT` → `SIGQUIT` → `SIGKILL` escalation, preventing open-pool `SIGTERM` hangs and macOS `kern.sysv.shmmni=32` SysV shm leaks), and `psycopg.sql.Identifier` quoting in `create_database`/`drop_database`.
- Tests updated/added: `tests/operations/test_temp_postgres_isolation.py`, `tests/phase1/test_dev_postgres.py`, `tests/operations/test_backup_scripts_cli.py`, `tests/operations/test_pg_backup_restore.py`, `tests/operations/test_session_activity_postgres.py`, `tests/operations/test_f7_terminalization_postgres.py`, `tests/operations/test_env_template.py`, `tests/phase2/test_exact_canary_claim.py`.

### PR-0B-2 — Complete Required Qualification Lanes
- `.github/workflows/ci.yml`:
  - Preserved all 7 existing required job IDs and display names and all 4 `EGP_CI_POSTGRES_CONTRACT=1` tests in `db-migrations`.
  - Added explicit Python 3.12, Node 22, and PG15 server/client major-version assertions, `compileall`, PGDG `postgresql-15` binary provisioning (with `policy-rc.d` preventing port-5432 conflict), `EGP_REQUIRE_POSTGRES_TESTS=1`, root `test_egp_crawler.py` in `test-python`, read-only `python -m egp_db.tenant_integrity_audit` in `db-migrations`, `npx tsc -p tsconfig.tests.json --noEmit` in `lint-frontend`, and full mocked Playwright (`npm run test:e2e`) in `critical-playwright`.
- `apps/web/tsconfig.tests.json` + 4 strict-TS mock fixes in `apps/web/tests/e2e/billing-page.spec.ts`, `apps/web/tests/unit/api.test.ts`, `apps/web/tests/unit/generated-api-types.test.ts`, and `apps/web/tests/unit/hooks.test.ts` (zero `any` / `@ts-ignore`, zero edits to `apps/web/package.json` or `apps/web/src/`).
- `tests/operations/test_required_qualification_lanes.py`: structural + negative mutation + subprocess hard-fail tests against owned and unchanged protected DB tests when PG15 is absent or wrong-major.

### PR-2E — Read-Only Tenant Integrity Inventory & Counts-Only Audit
- `packages/db/src/egp_db/tenant_integrity_registry.py`: declarative registry covering all 45 tables (44 application tables through `041_capture_completion_receipts.sql` + `schema_migrations`), all 86 physical FKs (exact column order, delete action, validation/deferrability flags), 5 composite parent unique keys, 3 partial unique indexes, 62 integrity edges (`7 already_enforced`, `51 existing_column_only`, `4 requires_expansion`, across all 9 required categories including `041` capture completion tables, unmatched `tenant_id IS NULL` LINE pre-tenant states, opaque actor identifiers, inherited-tenant children, and fail-closed polymorphic `audit_log_events`), 43 classified shared `StrEnum` vocabularies, and 6 producer compatibility findings (including read-only documentation of migration-009 `tenant_storage_settings` producer drift).
- `packages/db/src/egp_db/tenant_integrity_audit.py` & `scripts/audit_tenant_integrity.py`: single `REPEATABLE READ READ ONLY` transaction verifying PG15 major + isolation/read-only state, bidirectional catalog drift check, counts-only edge evaluation, mandatory rollback, env-only `DATABASE_URL` (rejecting `--database-url` on argv), and full credential redaction (verbatim URL, raw & percent-decoded URI passwords, and libpq `password=...` tokens).
- `tests/operations/test_tenant_integrity_audit.py`: bidirectional catalog drift tests, classified enum/CHECK drift tests, clean-DB + unmatched-LINE/opaque-actor tests, malformed-link injection across every relationship category proving counts-only failure with zero DB mutations, concurrent-writer `REPEATABLE READ` snapshot stability test, CLI env-only/redaction/exit-code tests, unknown polymorphic discriminator fail-closed test, and producer-path existence check.

## 3. G2 QCHECK Provenance & Dispositions

### Round 1 (Parallel Tier 1 + Tier 2)
- **Tier 1 (Empirical):** Fresh read-only Antigravity `research` subagent on **`Gemini Neon (High)`** (`71e78dca-399f-48df-afbf-1170a7c160e2`). `Coverage: COMPLETE`, `Verdict: CONCERNS` — **0 CRITICAL, 0 HIGH, 3 MEDIUM (`M1`–`M3`), 3 LOW (`L1`–`L3`)**.
- **Tier 2 (Primary Route Outage Diagnostic):** Cross-family OpenAI `gpt-6.3-astra` at `high` via read-only `codex exec` (`ROLE=qcheck`, prompt SHA-256 `4d6faf721bc65c97e456f9548f302b1060335d6b6bc6e36e9e7c5aea20cdac3f`, started `2026-12-30T04:44:12Z`, ended `2026-12-30T04:45:14Z`, exit `1`, 0-byte `/tmp/egp-w1d-qcheck-r1/qcheck-astra.md`, child cleanly exited). Confirmed ChatGPT quota exhaustion in `/tmp/egp-w1d-qcheck-r1/qcheck-astra.jsonl`: `"You've hit your usage limit. Upgrade to Pro ..., visit https://chatgpt.com/settings/usage to purchase more credits or try again at 2:45 PM."`
- **Tier 2 (Automatic Fallback):** Dispatched fresh read-only Antigravity `research` subagent on **`Gemini Carbon (High)`** (`befe88b4-4d06-4018-9980-de584dd95ce7`; **same-family fallback — not cross-family independent**; note assurance limit: cross-family Astra semantic review was completed for planning Draft B, while QCHECK Tier 2 used same-family Gemini Carbon High due to ChatGPT quota cap). `Coverage: COMPLETE`, `Verdict: CONCERNS` — **0 CRITICAL, 0 HIGH, 1 MEDIUM (`QCHECK-W1D-001`), 3 LOW (`QCHECK-W1D-002`–`004`)**.

### Deduplicated Round 1 Findings & Dispositions (All 8 Fixed in One Batch)
| ID | Sources | Severity | Disposition | Fix & Verification |
|---|---|---|---|---|
| F1 | Tier1 `M1`, Tier2 `001` | MEDIUM | **ACCEPTED & FIXED** | `dev_postgres.py`: TCP `_launch_and_verify_once` terminates doomed child and returns `(False, ...)` on foreign-cluster `PostgresStartupIsolationError` to allow bounded retry up to `max_bind_attempts` (preserving immediate raise on `socket` mode and `PostgresVersionMismatchError`); added live-foreign-PG15 recovery test in `test_temp_postgres_isolation.py`. |
| F2 | Tier1 `M2` | MEDIUM | **ACCEPTED & FIXED** | `dev_postgres.py`: added `sslmode=disable` to TCP `database_url()` and `_connect_isolated()`; added `test_tcp_mode_ignores_hostile_pgsslmode_and_pg_env`. |
| F3 | Tier1 `M3` | MEDIUM | **ACCEPTED & FIXED** | `test_pg_backup_restore.py`: added `_pg_subprocess_env()` prepending resolved PG15 bin dir to `PATH` and stripping `PG*` vars for `pg_dump` and all 4 `pg_restore.sh` invocations; verified with `PATH="/usr/bin:/bin" EGP_POSTGRES_BIN_DIR="/opt/homebrew/opt/postgresql@15/bin"` (`7 passed`). |
| F4 | Tier2 `002` | LOW | **ACCEPTED & FIXED** | `tenant_integrity_registry.py`: added fail-closed `OR e.entity_type NOT IN (...)` branch to `audit_log_events.entity_id->polymorphic_owner`; added `test_polymorphic_audit_log_edge_fails_closed_on_unknown_entity_type`. |
| F5 | Tier2 `003` | LOW | **ACCEPTED & FIXED** | `tenant_integrity_registry.py`: fixed stale repository module/file paths in `PRODUCER_COMPATIBILITY_FINDINGS`; added `test_producer_compatibility_findings_reference_existing_repo_modules`. |
| F6 | Tier1 `L1`, Tier2 `004` | LOW | **ACCEPTED & FIXED** | `tenant_integrity_audit.py`: `_sanitize_error_message` now redacts percent-decoded URI passwords and libpq `password=...` tokens; added `test_sanitize_error_message_redacts_decoded_uri_and_libpq_passwords`. |
| F7 | Tier1 `L2` | LOW | **ACCEPTED & FIXED** | `test_temp_postgres_isolation.py`: `_detached_pg_shm_ids()` now parses both macOS `ipcs -m -a` and Linux `ipcs -m` output. |
| F8 | Tier1 `L3` | LOW | **ACCEPTED & FIXED** | `dev_postgres.py`: added return type annotations on `_without_pgservice_env` and `_connect_isolated` and switched `create_database`/`drop_database` to `psycopg.sql.Identifier`. |

### Round 2 Confirmation (Scoped to R1→R2 Fix Batch)
- **Reviewer:** Fresh read-only Antigravity `research` subagent on **`Gemini Carbon (High)`** (`a14e56c5-64c0-4db4-a811-a167ce533ac8`; same-family fallback while ChatGPT quota remains capped).
- **Verdict:** **`PASS`** — all 8 fixes (`F1`–`F8`) verified cleanly with **0 CRITICAL, 0 HIGH, 0 MEDIUM**. One optional `LOW-1` test-hardening suggestion (`repo_root`-anchored path + fail-closed `else:` in `test_producer_compatibility_findings_reference_existing_repo_modules`) was immediately applied and re-verified.

## 4. Local CI Parity Verification Evidence

- `ruff check apps/ packages/ tests/ scripts/` -> **PASS**
- `ruff format --check apps/ packages/ tests/ scripts/` -> **PASS** (404 files)
- `python -m compileall -q apps packages scripts` -> **PASS**
- `/Users/subhajlimanond/dev/egp/.tools/uv-0.11.32/bin/uv lock --check` -> **PASS**
- `python scripts/check_migration_manifest.py --check` -> **PASS** (43 files)
- `cd apps/web && npx tsc -p tsconfig.tests.json --noEmit && npm run typecheck && npm run lint && npm run test:unit` -> **PASS** (`0` TS errors, `0` ESLint warnings, `12 files / 83 tests` passed)
- 3× stability repeats on all 10 affected suites (`PATH="/opt/homebrew/opt/postgresql@15/bin:$PATH" EGP_REQUIRE_POSTGRES_TESTS=1`): **PASS** (`83 passed, 2 skipped` × 3, 0 leaked SysV shm segments via `ipcs -m -a`)
- `EGP_POSTGRES_BIN_DIR` override test (`PATH="/usr/bin:/bin" EGP_POSTGRES_BIN_DIR="/opt/homebrew/opt/postgresql@15/bin" EGP_REQUIRE_POSTGRES_TESTS=1 pytest -q tests/operations/test_pg_backup_restore.py`): **PASS** (`7 passed`)
- Full Python suite (`test_egp_crawler.py tests/ apps/ packages/` under PG15 + `EGP_REQUIRE_POSTGRES_TESTS=1`): `2626 passed` + `test_exact_canary_claim.py` fixed & re-verified (`10/10 passed`), `10 skipped` (4 CI service-DB contracts + 6 platform-specific validator tests)
- Local `db-migrations` CI parity on disposable PG15: `python -m egp_db.tenant_integrity_audit` (`status: "pass"`, `0` drift, `0` mismatches) + all 4 `EGP_CI_POSTGRES_CONTRACT=1` tests (`4 passed`).
- Stray `test.sqlite3` removed; primary checkout `/Users/subhajlimanond/dev/egp` untouched.
