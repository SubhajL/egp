# Coding Log — Wave 3 / Lane A — PR-C5 (`fix/standalone-results-layout-or-explicit-retirement`)

- **Date:** 2027-01-02
- **Worktree:** `/Users/subhajlimanond/dev/worktrees/egp-w3a-c5-standalone`
- **Branch:** `fix/standalone-results-layout-or-explicit-retirement`
- **Base SHA:** `67c13d9a84ca5f0dc0963c1ba1b1dfe0b0c2ae6e` (`origin/main`, post-PR #257)
- **Primary checkout & pointer:** `/Users/subhajlimanond/dev/egp` and `.codex/coding-log.current` left completely untouched; no `.codex/coding-log.current` created in the worktree.
- **Locked DREP:** `/Users/subhajlimanond/.gemini/antigravity-cli/brain/f9a83ded-40f4-4114-a7fe-ba83ce20d11a/drep-pr-c5.md`
- **Lifecycle:** `g2-agy-coding` → `g2-agy-qcheck` (implementer: Antigravity Gemini; Tier 1: fresh read-only Gemini `research` subagent; Tier 2: fresh read-only cross-family OpenAI `gpt-6.3-astra` at `high` via `codex exec` ChatGPT subscription auth).

---

## 1. Locked Owner Decisions & Scope Boundaries

1. **`D-09` Mode = `RETIRE`:** Explicitly retire standalone `egp_crawler.py` CLI (`run_cli` / `__main__`), the 4 layout-broken crawl/navigation callables (`main`, `_process_one_project`, `collect_eligible_project_links`, `navigate_to_project_by_row`), and the 4 zero-caller standalone bootstrap/sync callables (`launch_real_chrome`, `connect_playwright_to_chrome`, `configure_runtime_paths`, `sync_excel_back_to_onedrive`) via `StandaloneCrawlerRetiredError(RuntimeError)` before any dotenv, profile, browser, tempdir, output, runtime-log, or workbook writes.
2. **`DEF-W1A-01` Explicitly Out of Scope:** Kept `docs/DEFERRED_ITEMS_LEDGER.md` (`DEF-W1A-01` remains `open` / `Pending`) and `apps/worker/src/egp_worker/browser_downloads.py` completely untouched to preserve Do-Not-Touch boundaries on C1–C4 worker modules.
3. **Allowed Edits Only (`F1`–`F5`):**
   - `F1`: `egp_crawler.py`
   - `F2`: `test_egp_crawler.py`
   - `F3`: `AGENTS.md`
   - `F4`: `CLAUDE.md`
   - `F5`: `coding-logs/2027-01-02-c5-standalone.md`
4. **Hard Boundaries Preserved:** Zero edits under `apps/`, `packages/`, `scripts/`, `docs/DEFERRED_ITEMS_LEDGER.md`, `.github/workflows/`, or existing `tests/` files; zero new `EGP_*` env vars (exact 22-var baseline enforced by AST test); zero live e-GP, OneDrive, real browser, or existing workbook writes.

---

## 2. Implementation Summary

- **`egp_crawler.py` (`F1`):**
  - Added `STANDALONE_CRAWLER_RETIRED_EXIT_CODE = 2`, `SUPPORTED_WORKER_ROUTE = "python -m egp_worker.main"`, `StandaloneCrawlerRetiredError(RuntimeError)`, pure ASCII `build_standalone_retired_message(entrypoint)` (no caller profile echo), and `_raise_standalone_retired(entrypoint) -> NoReturn`.
  - Made `TEMP_DOWNLOAD_DIR: Path | None = _env_get_optional_path("EGP_TEMP_DOWNLOAD_DIR")` lazy at import time via `get_temp_download_dir()` (eliminating import-time `tempfile.gettempdir()` calls), updated `apply_env_config_overrides()`, `_save_download_to_project()`, and `_save_bytes_to_project()`, and added `_safe_expanduser()` so malformed legacy `~nonexistent_user` env values cannot crash import before retirement guidance.
  - Removed unused `sync_playwright` import while preserving `PlaywrightTimeout`.
  - Retired all 8 standalone crawl/navigation/bootstrap/sync callables with parameter compatibility and removed all hardcoded positional `cells[1/2/4/5]` crawl loops while preserving document-table `cells[-1]` helpers and all pure/reference helpers tested by the 157 baseline tests.
  - Updated `parse_cli_args()` help/epilog (`[RETIRED]`, ASCII punctuation, packaged worker JSON stdin job guidance) while preserving all 5 `TestParseCliArgs` cases; added `run_cli(argv)` permitting only exact `["-h"]` / `["--help"]` (exit `0`, zero writes) and rejecting all other invocations directly to `sys.stderr` (bypassing shadowed `print()`) with exit `2`; wired `if __name__ == "__main__": raise SystemExit(run_cli())`.
- **`test_egp_crawler.py` (`F2`):**
  - Added module-level `import egp_crawler as crawler` (no top-level imports of new symbols) and `autouse=True` `_isolate_crawler_filesystem_globals` fixture isolating all crawler path globals, `tempfile.tempdir`, both `_runtime_log_paths()` destinations, and 7 `EGP_*` env keys into private `tmp_path` directories.
  - Preserved all 157 existing test definitions/assertions unweakened and appended `T1`–`T7` + R1 regression tests (`test_retired_standalone_rejects_before_browser_or_output_writes`, `TestRetiredStandaloneCrawlHelpers`, `TestRetiredStandaloneBootstrapCallables`, `TestStandaloneCliSubprocessGuard`, `TestStandaloneImportAndBoundaryGuards`) including `sys.addaudithook` transient-write/provenance probes with positive control, malformed `~user` env subprocess checks, `PYTHONIOENCODING=ascii` + `isascii()` checks, lazy `get_temp_download_dir()` fallback/override tests, exact 22-var `EGP_*` AST check, and runtime import/doc guards.
- **`AGENTS.md` (`F3`) & `CLAUDE.md` (`F4`):**
  - Removed stale operational-fallback claim and runnable `python egp_crawler.py --profile tor` instruction.
  - Documented D-09 retirement and accurate packaged worker JSON job workflow (`python -m egp_worker.main` / `apps/worker/src/egp_worker/main.py`, dispatching on `"command"`, e.g. `"command": "discover"` via stdin `< discovery-job.json`).
  - Preserved `uv sync --frozen --all-packages --all-extras`, `uv run --frozen`, and `pytest test_egp_crawler.py` verbatim.

---

## 3. TDD RED → GREEN Evidence

### TDD RED (`./.venv/bin/python -B -m pytest test_egp_crawler.py --tb=short -q` before `F1`/`F3`/`F4`)
- **Result:** `7 failed, 157 passed in 1.78s` — all 157 baseline tests stayed GREEN under `autouse` isolation; every new test failed for its concrete unimplemented behavior:
  - `T1` (`test_retired_standalone_rejects_before_browser_or_output_writes`): `AssertionError: Prohibited side effect invoked: crawler.apply_profile_defaults` (`egp_crawler.py:3486`).
  - `T2` (`test_legacy_positional_crawl_helpers_fail_closed`): `AssertionError: Prohibited side effect invoked: crawler.print` (`egp_crawler.py:2139`).
  - `T3` (`test_standalone_bootstrap_and_sync_callables_fail_closed`): `AssertionError: Prohibited side effect invoked: crawler._can_write_dir` (`egp_crawler.py:682`).
  - `T4` (`test_cli_subprocess_matrix_exits_2_with_zero_writes`): `assert 1 == 2` (`main()` attempted `launch_real_chrome()` -> `subprocess.Popen` on nonexistent sentinel binary).
  - `T5` (`test_cli_help_and_run_cli_in_process_contract`): `assert '[RETIRED]' in 'usage: egp_crawler.py ...'`.
  - `T6` (`test_fresh_import_is_side_effect_free_and_isolated`): `assert ['tempfile.gettempdir'] == []` (import-time `tempfile.gettempdir()` call at `egp_crawler.py:420`).
  - `T7` (`test_runtime_import_env_and_doc_boundaries`): `assert 'retired' in agents_lower`.

---

## 4. Verification Gates & Qualification Disclosure

### Scoped 3× Consecutive Browser-Free Stability Repeats
Command (PG15 on `PATH`, `EGP_REQUIRE_POSTGRES_TESTS=1`):
```bash
PATH="/opt/homebrew/opt/postgresql@15/bin:$PATH" \
EGP_REQUIRE_POSTGRES_TESTS=1 \
./.venv/bin/python -B -m pytest -q \
  test_egp_crawler.py \
  tests/phase1/test_worker_browser_discovery.py \
  tests/phase1/test_search_readiness_and_entry.py::test_t18_strict_parser_preserves_physical_indices_rejects_duplicates_accepts_reorder \
  tests/operations/test_env_template.py \
  tests/operations/test_deferred_items_ledger.py \
  tests/operations/test_required_qualification_lanes.py \
  tests/operations/test_reproducible_release_gates.py
```

- **Pre-R1 candidate:** `325 passed` × 3 consecutive runs (`10.33s`, `9.67s`, `9.62s`).
- **Post-R1 batch fix candidate (final production bytes):** `327 passed` × 3 consecutive runs (`11.09s`, `10.47s`, `10.34s`).
- **Post-R2 2-line test-only `isascii()` addition (production bytes unchanged):** `327 passed in 11.51s`.

### Static & Hygiene Gates (All Passed on Final Candidate)
- `./.venv/bin/ruff check egp_crawler.py test_egp_crawler.py apps/ packages/ tests/ scripts/` → `All checks passed!`
- `./.venv/bin/ruff format --check egp_crawler.py test_egp_crawler.py apps/ packages/ tests/ scripts/` → `433 files already formatted`
- `./.venv/bin/python -m compileall -q egp_crawler.py test_egp_crawler.py apps packages scripts` → exit `0`
- `/Users/subhajlimanond/dev/egp/.tools/uv-0.11.32/bin/uv lock --check` → `Resolved 93 packages in 19ms`
- `./.venv/bin/python scripts/check_migration_manifest.py --check` → `migration manifest verified: 45 file(s)`
- `test ! -e test.sqlite3` → OK (pre- and post-test)

### Explicit Qualification & Exclusion Disclosure
- **Excluded by owner zero-real-browser boundary:** The 2 `real_chromium` tests in `tests/phase1/test_search_readiness_and_entry.py` were intentionally excluded; only the deterministic fake-only `test_t18_strict_parser_preserves_physical_indices_rejects_duplicates_accepts_reorder` and fake-only `tests/phase1/test_worker_browser_discovery.py` were executed.
- **Hosted CI lanes (`D/W/I`):** Full hosted CI qualification remains tracked under `DEF-OPS-01` and was not run locally.

---

## 5. Blocking Dual-Tier `g2-agy-qcheck` Audit Provenance

### Round 1 (R1 Discovery — Parallel Dual-Tier)
- **Tier 1 (Empirical):** Fresh read-only Antigravity `research` subagent (`conversationId: aa098b4c-ec40-40d7-a561-2f7c82e28af2`, Gemini `inherit`, fallback to `read_file`/`rg`/read-only `pytest`/`ruff` since `RepoPromptCE` is not attached to subagents). `Coverage: COMPLETE`. Returned `0 CRITICAL`, `0 HIGH`, `2 MEDIUM`, `1 LOW`.
- **Tier 2 (Semantic, Cross-Family):** Fresh read-only `codex exec` pinned to OpenAI `gpt-6.3-astra` at `high` effort (`--ignore-user-config --ignore-rules --ephemeral --no-subagents --no-read-memories --web-search disabled -s read-only`), ChatGPT subscription auth verified via `codex login status`.
  - Window: `2027-01-02T00:27:23Z` → `2027-01-02T00:29:59Z` (`2m36s`), `exit_code=0`, `60` JSONL events, `0` errors, terminal `turn.completed`, `PROMPT_SHA256=d24211101798c47e56bc4c0a05365c036235fb299cfebc367dc8a42e210981bb`. `Coverage: COMPLETE`. Returned `0 CRITICAL`, `0 HIGH`, `3 MEDIUM`, `3 LOW`.

#### De-Duplicated R1 Findings & Single-Batch Dispositions (7/7 Accepted & Fixed)
| ID | Source | Severity | Summary | Disposition & Fix |
| --- | --- | --- | --- | --- |
| R1-M1 | Tier 2 M-01 | MEDIUM | Unresolvable `~user` in legacy `EGP_*` path env vars raised `RuntimeError` at import before `run_cli()`. | **Fixed** via `_safe_expanduser()` in `egp_crawler.py:165-191` + malformed `~user` subprocess/unit tests in `test_egp_crawler.py`. |
| R1-M2 | Tier 2 M-02 | MEDIUM | `autouse` isolation fixture left `tempfile.tempdir` and fallback `_runtime_log_paths()` cwd outside `tmp_path`. | **Fixed** in `_isolate_crawler_filesystem_globals` (`test_egp_crawler.py:90-131`) + `test_autouse_isolation_keeps_tempfiles_and_fallback_logs_in_tmp_path`. |
| R1-M3 | Tier 1 M-1 + Tier 2 M-03 | MEDIUM | `CLAUDE.md:94` replacement example used `"job_type":"discover"` instead of worker's `"command"` key. | **Fixed** in `CLAUDE.md:92-95` (`"command": "discover"` + `./.venv/bin/python -m egp_worker.main < discovery-job.json`) + `T7` guard. |
| R1-M4 | Tier 1 M-2 | MEDIUM | Lazy `get_temp_download_dir()` fallback and `apply_env_config_overrides()` temp-dir handling lacked direct unit tests. | **Fixed** with `test_get_temp_download_dir_lazy_fallback_and_override` in `test_egp_crawler.py`. |
| R1-L1 | Tier 2 L-01 | LOW | Unicode em dash (`—`) in CLI help/retirement message raised `UnicodeEncodeError` under `PYTHONIOENCODING=ascii`. | **Fixed** by replacing `—` with ASCII `-` in `egp_crawler.py` + `PYTHONIOENCODING=ascii` subprocess checks in `T5`. |
| R1-L2 | Tier 1 L-1 + Tier 2 L-02 | LOW | Probes patched `builtins.open` (missing `pathlib`/`io.open`), and T4 probe fell back to `script_path`. | **Fixed** via `sys.addaudithook` in T4 & T6 with transient `Path.write_text` + `unlink` positive control and observed `egp_crawler.py` read provenance. |
| R1-L3 | Tier 2 L-03 | LOW | `apply_profile_defaults()` docstring still claimed active invocation by `main()`. | **Fixed** in `egp_crawler.py:440-448` + `T7` docstring guard. |

### Round 2 (R2 Scoped Confirm — Parallel Dual-Tier)
- **Tier 1 (Empirical R2):** Fresh read-only Antigravity `research` subagent (`conversationId: 13251463-52a1-4e38-8939-eb207eac7365`, Gemini `inherit`). `Coverage: COMPLETE`. **No findings** (all 7 R1 fixes verified with exact `path:line` anchors). Verdict: **`LAND`**.
- **Tier 2 (Semantic R2, Cross-Family):** Fresh read-only `codex exec` pinned to OpenAI `gpt-6.3-astra` at `high` effort (ChatGPT subscription auth).
  - Window: `2027-01-02T00:33:04Z` → `2027-01-02T00:34:24Z` (`1m20s`), `exit_code=0`, `40` JSONL events, `0` errors, terminal `turn.completed`, `PROMPT_SHA256=0464553c6b9afb2e387799b5fabfd2e8f451d66ab658d4bb2a51327a7c29b5c7`. `Coverage: COMPLETE`. `0 CRITICAL`, `0 HIGH`, `0 MEDIUM`, `1 non-blocking LOW` (`assert captured.err.isascii()` in `T5` to guard against Python stderr `backslashreplace` under `PYTHONIOENCODING=ascii`). Verdict: **`LAND`**.
- **Post-R2 Polish:** Applied the 2-line test-only `assert captured.err.isascii()` / `assert captured_help.out.isascii()` hardening in `test_egp_crawler.py:2737,2744` (production bytes unchanged) and re-verified all static gates + `327 passed in 11.51s`.

---

## 6. Delivery Stop Line & Worktree Custody

- **Status:** `READY FOR OWNER APPROVAL` (`g2-agy-qcheck` dual-tier **`LAND`** achieved).
- **Custody:** Changes remain uncommitted in `/Users/subhajlimanond/dev/worktrees/egp-w3a-c5-standalone` (`fix/standalone-results-layout-or-explicit-retirement`). No commit, push, PR creation, or worktree removal performed pending explicit owner approval.
