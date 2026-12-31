# Coding Log — Wave 2 / Lane A — `PR-C4` (`fix/truthful-diagnostics-and-usable-search-readiness`)

- **Date:** `2026-12-31`
- **Worktree:** `/Users/subhajlimanond/dev/worktrees/egp-w2a-c4-diagnostics`
- **Branch / Base SHA:** `fix/truthful-diagnostics-and-usable-search-readiness` @ `origin/main` `e02e826302e69d82bc5183ab623870054f111147`
- **Locked Plan:** `drep-pr-c4.md` (Draft A Gemini + Draft B cross-family `gpt-6.3-astra` `high`, `Coverage: COMPLETE`, all 5 CRITICAL / 11 HIGH / 5 MEDIUM / 1 LOW findings accepted)
- **`.codex/coding-log.current`:** Preserved untouched per guard rule.

---

## 1. TDD RED -> GREEN Evidence

- **RED Proof (`T1`–`T23` + warmup default-path test):**
  - Appended `T1`–`T11` after line 467 in `tests/operations/test_diagnose_search_rows.py` (leaving all 8 existing `--observation-canary` tests L1–467 untouched).
  - Appended default-path negative test in `tests/operations/test_warm_browser_profile.py`.
  - Created `tests/phase1/test_search_readiness_and_entry.py` (`T12`–`T23`, including real local-Chromium Playwright suite with `--host-resolver-rules` `MAP * ~NOTFOUND`, zero live network).
  - Executed RED run: `35 failed, 20 passed in 4.45s` (all 8 existing `--observation-canary` tests green; every new PR-C4 test failed for concrete unimplemented behavior).
- **Production Implementation (`F1`–`F6`) & Legacy Fake Upgrades (`F7` + `test_rate_limiter.py`):**
  - `apps/worker/src/egp_worker/browser_site_state.py`: side-effect-free `bool | None` predicates (`probe_site_error_toast`, `probe_blank_spa_shell`, `probe_landing_page_ready`, `has_cloudflare_interstitial_text`) + spinner/busy overlay detection.
  - `apps/worker/src/egp_worker/browser_discovery.py`: `SearchFailureReason`, `SearchStage`, `EntryStrategy`, `ProcurementSearchControls`, `SubmissionEvidence`, `ObservedSearchScope`, `VerifiedSearchResult`, `EntryNavigationResult`, upgraded `SearchPageStateError`, `is_allowed_egp_navigation_url` (strict ASCII DNS + backslash/`%` authority rejection), refcounted browser-level CDP `Fetch.enable` + `context.route` `install_allowed_navigation_fence`, `resolve_procurement_search_controls`, non-blocking `_search_controls_ready`, bound `click_search_button`, `wait_for_usable_results`, `inspect_search_scope`, `ensure_search_page_ready`, `navigate_to_procurement_search`, `close_owned_browser_session`, strict physical-index parser, unified physical-successor pagination & restoration, monotonic deadline propagation (`>= 1` ms clamping), and `crawl_live_discovery` fence/readiness wiring.
  - `apps/worker/src/egp_worker/browser_close_check.py`: wired to shared verified search/pagination/fence contracts, `None` reserved strictly for verified no-match, primary document-failure exception precedence preserved in `finally`, return-readiness failure classified via `_classify_unready_page_reason`.
  - `apps/worker/src/egp_worker/warmup.py`: runtime default resolution in `warm_page` (preserving explicit callable injection) + navigation fence in `run_profile_warmup`.
  - `scripts/diagnose_search_rows.py`: truthful `schema_version=2` `ordinary_diagnostic` report, isolated owned profile & unoccupied CDP port probe (`cdp_port_occupied`), `--attach` rejection (exit `2`), `acquire_profile_lock` before Chrome launch, PID liveness verification, `close_owned_browser_session` observable cleanup, strict mode-flag isolation, sanitization of all externally sourced fields & logs, `0o600` atomic `O_CREAT | O_EXCL` + `fchmod` + `fsync` + `os.replace` publication; `_read_exact_canary_target` and `_run_observation_canary` preserved untouched.
  - `scripts/run_remote_crawl.sh`: updated `diagnose` usage string at line 240 to remove `--attach` advertisement while preserving `observe-canary` untouched.
  - Upgraded affected non-canary fakes in `tests/phase1/test_worker_browser_discovery.py` and `tests/concurrency/test_rate_limiter.py` (`_FakeSearchPage`) to match bound procurement control contracts without weakening assertions.

---

## 2. Blocking Dual-Tier `g2-agy-qcheck` Provenance & Dispositions

### Round 1 (Discovery — Parallel)
- **Tier 1 (Empirical):** Fresh read-only Antigravity `research` subagent (`Gemini Neon (High)`, conversation `b7a45179-350c-4be4-b308-96c638789094`). `Coverage: COMPLETE`. Returned 2 `CRITICAL`, 6 `HIGH`, 4 `MEDIUM`, 1 `LOW`.
- **Tier 2 (Semantic):**
  - Primary route attempted: `codex exec --ignore-user-config --ignore-rules --ephemeral --no-subagents --no-read-memories --web-search disabled --skip-git-repo-check -s read-only -m gpt-6.3-astra --effort high` (`2026-12-31T14:48:48Z`–`14:48:51Z`, exit `1`, prompt SHA-256 `a0c1953b06f1427364b8d7dc0920cb19380e5077c9103405024458cfa97a535e`, thread `01a2cc93-333b-7090-8705-b27b7104d320`).
  - Confirmed outage/quota exhaustion diagnostic (`scratch/qcheck-astra.jsonl`): `"You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit https://chatgpt.com/settings/usage to purchase more credits or try again at Jan 1st, 2027 2:11 AM."`
  - Automatic fallback dispatched per `g2-agy-qcheck` / `secondary-routing-gemini.md`: fresh read-only Antigravity `research` subagent pinned to **`Gemini Carbon (High)`** (conversation `d3a95895-c6ec-4d0f-99be-4dc546dedd44`; **same-family fallback; not cross-family independent**). `Coverage: COMPLETE`. Returned 2 `CRITICAL`, 5 `HIGH`, 3 `MEDIUM`, 1 `LOW`.
- **De-duplicated R1 Dispositions (All 16 items `Q1`–`Q16` verified & fixed in one batch):**
  - `Q1` (`CRITICAL`, T1-C1): Rejected `\`/`%` in `parsed.netloc` and enforced strict ASCII DNS regex in `is_allowed_egp_navigation_url`.
  - `Q2` (`CRITICAL`, T1-C2 + T2-#2): Wired `install_allowed_navigation_fence` into `crawl_live_discovery` (initial + restart + `finally`) and `warmup.run_profile_warmup`; upgraded to refcounted browser-level CDP `new_browser_cdp_session()` `Fetch.enable` with `Sec-Fetch-Dest` main-frame detection, `responseErrorReason` fail-fast, multi-`Location` check, and safe `on_blocked` wrapper (closing popup 302 race).
  - `Q3` (`CRITICAL`, T2-#1): Removed `_clean_page_reloaded` stale-results bypass and carried `_original_same_scope_retry` across recursive retries so Attempt 1's `fill()` cannot fabricate `same_scope_retry=True` on Attempt 2; restored default `search_page_recovery_retries=1` in `T15` and `test_search_keyword_rejects_stale_results_after_submit`.
  - `Q4` (`HIGH`, T1-H1 + T2-#6): Flagged visible spinner/loading overlays unconditionally in `_BLANK_SPA_SHELL_JS`; added `ObservedSearchScope.controls_present` so wiped `""` bound inputs fail closed with `SCOPE_MISMATCH`.
  - `Q5` (`HIGH`, T1-H2): Fixed unreachable `pagination_terminal_missing` check in `scripts/diagnose_search_rows.py` via `loop_terminated_explicitly`.
  - `Q6` (`HIGH`, T1-H3 + T2-#7): Verified current page validity before `MAX_PAGES_REACHED` / natural terminal in `advance_results_page`, strict parsing + non-empty check in `diagnose_search_rows.py`, and `no_results` rejection on page-1 `restore_results_page`.
  - `Q7` (`HIGH`, T1-H4 + T2-#6): Forwarded `expected_scope` in `_collect_keyword_projects` and `diagnose_search_rows.py::_advance_page`.
  - `Q8` (`HIGH`, T1-H5): Checked `is_allowed_egp_navigation_url` before `page.reload()` in `wait_for_cloudflare`; rejected all non-empty disallowed schemes (`file://`, `data:`, `chrome-error://`) in `ensure_search_page_ready` and `_classify_unready_page_reason`.
  - `Q9` (`HIGH`, T1-H6): Replaced raw `page.query_selector` in `search_keyword` with `_has_non_header_search_button` + post-settle recovery fallback.
  - `Q10` (`HIGH`, T2-#3): Upgraded `_SCOPED_INPUT_JS` and `_SCOPED_YEAR_JS` to walk ancestors for `<form>`-less Bootstrap `<div>` grids and skip hidden/readonly/disabled sibling inputs.
  - `Q11` (`HIGH`, T1-M3 + T2-#4): Added early-exited leader pgid recovery and bounded `_wait_for_exit` polling after `SIGTERM` and `SIGKILL` in `close_owned_browser_session`.
  - `Q12` (`HIGH`, T2-#5 + T1-M2): Aligned `_LANDING_PAGE_READY_JS` Cloudflare markers, removed bare `'ค้นหา'`, and required `_search_controls_ready` on `/announcement` or when a non-header Search button exists.
  - `Q13` (`MEDIUM`, T1-M1 + T2-#8): Sanitized `observed_year` fallback in `_read_year_control_value` and `_apply_scope`.
  - `Q14` (`MEDIUM`, T2-#9): Re-checked `len(opened_popups) > 1` after `wait_for_load_state` and `ensure_search_page_ready` in `navigate_to_procurement_search`.
  - `Q15` (`LOW`, T1-L1 + T2-#11): Classified close-check return readiness failure via `_classify_unready_page_reason`.
  - `Q16` (`MEDIUM`, T1-M4 + T2-#10): Added regression tests for all items above across all 4 test files (including real-Chromium backslash 302, popup 302, multi-popup close, Bootstrap grid, and real subprocess `owns_process_group=True` SIGKILL teardown).

### Round 2 (Confirm — Scoped to Fix Batch)
- **Tier 1 R2 Confirm:** Fresh read-only `Gemini Neon (High)` (conversation `19305d2b-6c55-4663-b284-6427ee117cd9`). `Coverage: COMPLETE`. **Verdict: `LAND`** (0 `CRITICAL`, 0 `HIGH`, 1 non-blocking `MEDIUM`, 1 `LOW`).
- **Tier 2 R2 Confirm:** Fresh read-only `Gemini Carbon (High)` fallback (conversation `d8f5d310-fb80-4ed2-adc8-5cd52876a547`; same-family fallback due to ongoing `gpt-6.3-astra` quota reset at `2027-01-01 02:11 AM`). `Coverage: COMPLETE`. **Verdict: `LAND`** (0 `CRITICAL`, 0 `HIGH`, 0 `MEDIUM`).
- **Deferred Follow-Ups Recorded (non-blocking post-LAND items):**
  - `MEDIUM` (Tier 1 R2): Relative-backslash `Location` header normalization (`Location: /\evil.example.test/steal` under WHATWG vs RFC 3986 `urljoin`) in `browser_discovery.py::_install_cdp_response_handler` — owner: Wave 2 follow-up (`PR-C7` or next security hardening pass).
  - `LOW` (Tier 1 + Tier 2 R2): Pass `_original_same_scope_retry=_original_same_scope_retry` in the two pre-fill `page_recovery_budget` recursive calls in `search_keyword` — owner: Wave 2 follow-up.

---

## 3. Verification Gates

- **3× Consecutive PG15 Stability Repeats (post-fix):** `433 passed, 1 warning` × 3 consecutive runs (`26.08s`, `25.66s`, `24.70s`), 0 failed, 0 skipped.
- **Full Python + PG15 Suite:** `2998 passed, 10 skipped` initially (1 failure in `tests/concurrency/test_rate_limiter.py::test_browser_discovery_goto_and_search_use_rate_limiter` due to legacy `_FakeSearchPage` lacking bound search control); updated `_FakeSearchPage` (test-only edit, R2-certified production bytes untouched) and re-verified `test_rate_limiter.py` green.
- **Static & Manifest Gates:**
  - `ruff check apps/ packages/ tests/ scripts/`: PASS (0 errors)
  - `ruff format --check apps/ packages/ tests/ scripts/`: PASS (all files formatted)
  - `python -m compileall -q apps packages scripts`: PASS
  - `uv lock --check`: PASS (`93` packages)
  - `python scripts/check_migration_manifest.py --check`: PASS (`45` files)
  - `bash -n scripts/run_remote_crawl.sh`: PASS
  - `test ! -e test.sqlite3`: PASS
  - Zero new `EGP_*` env reads & §10 Do-Not-Touch preserved: PASS

## 4. Worktree & Delivery Custody

- Active worktree: `/Users/subhajlimanond/dev/worktrees/egp-w2a-c4-diagnostics` (`fix/truthful-diagnostics-and-usable-search-readiness`, uncommitted pending explicit user delivery approval).
- Primary checkout `/Users/subhajlimanond/dev/egp`: untouched.
- No commit, push, PR creation, or worktree deletion performed without explicit user authorization.
