# Coding Log — PR-C2 Event-First Browser Download Acquisition

## 0. Repo Profile, Worktree Custody & Baseline Verification

- **Date:** 2026-12-30
- **Primary checkout (read-only, untouched):** `/Users/subhajlimanond/dev/egp`
- **Implementation worktree:** `/Users/subhajlimanond/dev/worktrees/egp-w1a-c2-event-downloads`
- **Branch / Base:** `fix/event-first-browser-download-acquisition` branched from `origin/main` (`bfd140a16bed215642966cb91d275ce7e07e79ef`, Merge PR #239 C1 validated capture)
- **Runtime & Toolchain:** Python 3.12.13 (isolated worktree `.venv`), `uv 0.11.32`, `playwright 1.61.0` + cached Chromium (`chromium_headless_shell-1254` / `chromium-1254`), `ruff 0.15.9`, `pytest 9.1.1`, PostgreSQL 15 (`/opt/homebrew/opt/postgresql@15/bin`).
- **RepoPromptCE discovery:** Bound to `/Users/subhajlimanond/dev/worktrees/egp-w1a-c2-event-downloads` (`bfd140a1`, Window 21 Tab T1); read-only tools invoked (`bind_context`, `git`, `get_code_structure`, `file_search`, `get_file_tree`, `read_file`); zero mutating RepoPrompt tools used.
- **Coding-log guard:** Primary `/Users/subhajlimanond/dev/egp/.codex/coding-log.current` untouched. Worktree-local ignored `.codex/coding-log.current` points to this file.
- **Disposition:** `production` (uncommitted feature branch; no commit/push/PR/merge/deploy without explicit user authorization).
- **Do-Not-Touch guard:** `apps/api/`, `apps/web/`, `packages/notification-core/`, `packages/db/src/migrations/`, `pyproject.toml`, `uv.lock`, `apps/web/src/lib/generated/openapi.json`, `egp_crawler.py`, `test_egp_crawler.py`, `artifact_validation.py`, `_artifact_validation_worker.py`, `browser_discovery.py`, `browser_close_check.py`, `json_safety.py`, primary checkout, sibling worktrees.

## 1. Independent Draft B (`gpt-6.3-astra`, `high`) Provenance & Dispositions

- **Tool:** `g2_run_secondary_astra(role="second-planner")`
- **Model / Effort / Route:** `gpt-6.3-astra` / `high` / `codex ChatGPT subscription` (cross-family vs Gemini 4 Neon primary)
- **Status:** `COMPLETE` (exit 0, 36 citations, 308.5s; prompt SHA-256 `bac7d9a405fc6a75ab49f95bc88012fe694ffff65129eeee821121b7393f6a0e`; output `/tmp/g2-c2-event-downloads-plan/astra-run/second-planner-astra.md`)
- **Dispositions (`B1`–`B20`):** All 20 findings (`B1`–`B20`) **accepted** and incorporated into the locked DREP (verified popup/opener ownership, session-wide request lineage, proven quiescence & `quiescence_unproven`, in-flight transfer settlement beyond fixed 250 ms quiet window, declared-child independent resolution, bounded sync timeouts & `AbortController`, truthful deadline/cancellation scoping, rate-limiter bounded wait & non-retryable `CircuitOpenError`, hop-by-hop manual redirect validation & `redirect: "manual"`, native/blob/`ShowHTMLFile`/viewer/fallback URL policy + pre-click inline snapshot, single exclusive initiating dispatcher, stable pre-dispatch obligation keys & full modal signatures + cycle/depth cap, C1 trust-boundary revalidation preserved, logical vs digest vs storage count clarity + real C1 coordinator integration test, 6-case native extraction + safe temp dir, LIFO transactional cleanup stack + CDP detach, allowlisted primitive evidence schema + sanitized logs, removed unnecessary `json_safety.py` edit, updated legacy 3-click/sequential tests + production rate-limiter test, strengthened real-Chromium Thai-table fixture suite + behavioral RED separation).

## 2. Implementation Summary (Uncommitted in Worktree)

- **`packages/crawler-core/src/egp_crawler_core/download_observation.py` (CREATED):** Pure Playwright-free identity/budget/conflict-resolution/sanitization engine (`AcquisitionBudget`, `AttemptIdentity`, `ChannelObservation`, `AttemptEvidence`, `ResolvedChildOutcome`, `ChannelResolution`, `resolve_attempt_observations`, `sanitize_url_for_log`, `sanitize_evidence_text`, `typed_failure_reason`, `DownloadAcquisitionError`).
- **`packages/crawler-core/src/egp_crawler_core/document_collection.py` (MODIFIED):** Added deeply-immutable, allowlist-validated `acquisition_evidence` parameter/property on `DocumentCollectionResult` with raw URL/query/session-param rejection (`_freeze_evidence_value`) while keeping 100% C1 `CaptureCompletionCoordinator` compatibility.
- **`apps/worker/src/egp_worker/browser_downloads.py` (MODIFIED):** Replaced sequential markup-gated click branches with session-wide `_AcquisitionSession` + arm-before-click `_ClickObservationScope`, single exclusive initiating click dispatcher `_execute_obligation_with_retries`, `download.failure()` + expired-path `save_as()` recovery in safe temp dirs outside OneDrive/repo, bounded retries with quiescence checks, transactional LIFO cleanup stack + CDP detach, allowed-host redirect chain enforcement across native/response/fetch/request/content/popup/viewer paths, stable pre-dispatch child `obligation_key` propagation, and sanitized logs/traces.
- **Tests Added / Updated:**
  - `tests/phase1/test_event_first_download_observation.py` (CREATED): 22 unit/contract/behavioral-RED/C1-coordinator-integration tests covering all 5 conflict-table rows, budgets/cancellation, quiescence, cleanup, URL/redirect policy, sanitization, and R1 regressions.
  - `tests/phase1/test_playwright_download_acquisition.py` (CREATED): 12 real-Chromium local `ThreadingHTTPServer` + `--host-resolver-rules` fixture tests (zero live e-GP requests, unmodified production `is_allowed_download_url`) covering modal-marked native pricing ZIPs, pre-return events, modal/nested-modal lists, popup-then-download, delayed blob, `ShowHTMLFile`, simultaneous response+download (same/mixed/conflict), empty-then-valid retry, expired-path `save_as`, deterministic `E4514`, same-filename/different-bytes, unrelated tab preservation, deadline/lease-loss, disallowed redirects (fetch + native bounce + evil popup), non-retryable format errors, background fetch filtering, and delayed draft-TOR subpages.
  - `tests/phase1/test_worker_browser_downloads.py` & `tests/phase1/test_document_collection_integrity.py` (MODIFIED): Updated obsolete sequential-click/3-click assumptions without weakening C1/worker assertions.

## 3. Verification Evidence & Exact Commands Run (Post-R1 Fix Pass)

All checks ran in `/Users/subhajlimanond/dev/worktrees/egp-w1a-c2-event-downloads`:

| Gate | Command | Result |
|---|---|---|
| Static lint | `.venv/bin/ruff check apps/ packages/ tests/ scripts/` | **PASS** (`All checks passed!`) |
| Format check (all 7 touched `.py`) | `.venv/bin/ruff format --check packages/crawler-core/src/egp_crawler_core/download_observation.py packages/crawler-core/src/egp_crawler_core/document_collection.py apps/worker/src/egp_worker/browser_downloads.py tests/phase1/test_event_first_download_observation.py tests/phase1/test_playwright_download_acquisition.py tests/phase1/test_worker_browser_downloads.py tests/phase1/test_document_collection_integrity.py` | **PASS** (`7 files already formatted`) |
| Bytecode compilation | `.venv/bin/python -m compileall -q apps packages` | **PASS** (exit 0) |
| Pinned lockfile check | `/Users/subhajlimanond/dev/egp/.tools/uv-0.11.32/bin/uv lock --check` | **PASS** (`Resolved 93 packages in 19ms`) |
| Migration manifest | `.venv/bin/python scripts/check_migration_manifest.py --check` | **PASS** (`43 file(s)` verified; zero migrations added/modified) |
| 3x Stability Repeats (all 9 affected suites + Chromium + PG15) | `for run in 1 2 3; do PATH="/opt/homebrew/opt/postgresql@15/bin:$PATH" .venv/bin/python -m pytest tests/phase1/test_event_first_download_observation.py tests/phase1/test_playwright_download_acquisition.py tests/phase1/test_worker_browser_downloads.py tests/phase1/test_document_collection_integrity.py tests/concurrency/test_rate_limiter.py tests/phase1/test_worker_browser_discovery.py tests/phase1/test_capture_completion_binding.py tests/phase1/test_document_infrastructure.py tests/phase1/test_worker_workflows.py -q; done` | **PASS (3/3)**: Run 1 `269 passed` (173.02s); Run 2 `269 passed` (172.80s); Run 3 `269 passed` (173.07s) |
| Full Python suite (`tests/` + `test_egp_crawler.py` + `apps/` + `packages/`, PG15) | `PATH="/opt/homebrew/opt/postgresql@15/bin:$PATH" .venv/bin/python -m pytest tests test_egp_crawler.py -q && .venv/bin/python -m pytest apps packages -q` | **PASS**: `2,611 passed, 10 skipped` (365.83s) + `30 passed` (0.59s) = **`2,641 passed, 0 failed, 10 skipped`** |
| Forbidden-file & stray SQLite guard | `git status --porcelain=v1` + `test ! -e test.sqlite3` | **PASS** (`0` forbidden files touched; `0` stray `test.sqlite3`) |

## 4. `g2-agy-qcheck` Review Provenance & Dispositions

### Round 1 (Discovery — Full C2 Diff)
- **Tier 1 (Empirical):** Fresh read-only `research` subagent (`Gemini Neon (High)`, conversation `31d62ae6-06a5-45f9-bf5d-8df420dc8cfb`, coverage `COMPLETE`) -> **`REQUEST CHANGES`** (2 CRITICAL `C1`–`C2`, 5 HIGH `H1`–`H5`, 2 MEDIUM `M1`–`M2`, 1 LOW `L1`).
- **Tier 2 (Semantic):**
  - Primary cross-family `codex exec -s read-only -m gpt-6.3-astra --effort high` (`PROMPT_SHA256=7d3aa3c1419bffddb0f5b026a2ea8e3f246ef213cfd2fba9acdc8d026850948f`, `/tmp/g2-c2-event-downloads-qcheck/r1/qcheck-astra.*`, `2026-12-30T04:49:03Z`–`04:49:07Z`) -> **UNAVAILABLE** (exit `1`; confirmed ChatGPT subscription usage limit: `You've hit your usage limit... try again at 2:45 PM`).
  - Automatic fallback per `secondary-routing-gemini.md`: Fresh read-only `research` subagent (`Gemini Carbon (High)`, conversation `22292056-23d0-4cf1-9057-871354ff4537`, coverage `COMPLETE`; **same-family fallback note:** shares Google Gemini model family with primary, non-author fresh context, not cross-family independent) -> **`REQUEST CHANGES`** (1 CRITICAL `C2-R1-01`, 6 HIGH `C2-R1-02`–`C2-R1-07`, 3 MEDIUM `C2-R1-08`–`C2-R1-10`, 1 LOW `C2-R1-11`).
- **R1 Batch Fix Pass:** Deduplicated all verified findings into 12 groups (`G1`–`G12`), saved pre-fix snapshot to `/tmp/g2-c2-event-downloads-qcheck/r1-snapshot/`, applied all fixes in one pass across `download_observation.py`, `document_collection.py`, `browser_downloads.py`, and all 4 test files, saved exact R1->R2 production fix diff at `/tmp/g2-c2-event-downloads-qcheck/r2/r2-prod.diff` (`2,175` lines), and re-ran all static gates, 3x stability repeats (`269 passed` x 3), and full Python suite (`2,641 passed, 0 failed`).

### Round 2 (Scoped Confirm — R1->R2 Fix Diff Only)
- **Tier 1 (Empirical):** Fresh read-only `research` subagent (`Gemini Neon (High)`, conversation `14cf639d-c5b8-4f38-8a31-96498bce0364`, coverage `COMPLETE`) -> **`ESCALATE`** (9/12 groups `RESOLVED`; 1 HIGH `F1`, 4 MEDIUM `F2`–`F5`, 1 LOW `F6`; forbidden-file & hygiene PASS).
- **Tier 2 (Semantic):**
  - Primary cross-family `codex exec -s read-only -m gpt-6.3-astra --effort high` (`PROMPT_SHA256=ea34ce58a8899bb2f40dc0e41db4f0a2ccc5b75d98484524dd576e90d7f976e8`, `/tmp/g2-c2-event-downloads-qcheck/r2/qcheck-astra.*`, `2026-12-30T05:34:37Z`–`05:34:41Z`) -> **UNAVAILABLE** (exit `1`; ChatGPT subscription usage limit still active until `2:45 PM`).
  - Automatic fallback per `secondary-routing-gemini.md`: Fresh read-only `research` subagent (`Gemini Carbon (High)`, conversation `d3473ba2-7c20-4d98-95c2-57ad8d1c3bcb`, coverage `COMPLETE`; **same-family fallback note:** shares Gemini family with primary, non-author fresh context) -> **`ESCALATE`** (7/12 groups `RESOLVED`; 4 HIGH `HIGH-1`–`HIGH-4`, 1 MEDIUM `MEDIUM-1`, 2 LOW `LOW-1`–`LOW-2`; forbidden-file & hygiene PASS).
- **Verified Deduplicated R2 Findings (Requiring Explicit R3 Authorization under 2-Round Cap):**
  1. **`R2-H1` (HIGH — Tier 1 `F1` & Tier 2 `HIGH-1`, `browser_downloads.py:637-657, 821-825, 1251-1298`):** Third-party passive subresources (`stylesheet`, `font`, `image`, `script`, `ping`, Cloudflare child `iframe`) loaded during an active click poison `_disallowed_attempts` and preempt legitimate downloads/modals/subpages/`ShowHTMLFile` with `disallowed_download_url`.
  2. **`R2-H2` (HIGH — Tier 2 `HIGH-2`, `browser_downloads.py:3728-3746`):** In `_handle_direct_or_page_download`'s inferred `onclick` URL branch, real Chromium `helper_page.goto(inferred)` throws `Page.goto: Download is starting` / `net::ERR_ABORTED` on native attachment URLs, exiting `_ClickObservationScope` before `scope.has_transfer_signals()` and cancelling the download.
  3. **`R2-H3` (HIGH — Tier 2 `HIGH-3`, `browser_downloads.py:1962-1985, 3674-3685, 4216-4220`):** Unstripped `#fragment` in `current_url != scope.url_before` + `allow_subpage_table_discovery=True` lets `<a href="#">` (without `return false;`) or SPA `pushState` false-match the unchanged detail-page table as `subpage_table` and steal sibling rows.
  4. **`R2-H4` (HIGH — Tier 2 `HIGH-4`, `browser_downloads.py:863-877, 2344, 3350-3352`):** `_AcquisitionSession._control_fingerprint` keys solely on `(href, onclick, textContent.casefold())`, colliding across Angular/JS `"download"` / `"ดาวน์โหลด"` buttons on different rows and silently skipping unclicked fallback rows after a primary failure.
  5. **`R2-M1` (MEDIUM — Tier 1 `F2`, `browser_downloads.py:3372-3380, 3794-3826`):** `except DownloadAcquisitionError` shadowed by superclass `except ArtifactValidationError`.
  6. **`R2-M2` (MEDIUM — Tier 1 `F3`, `browser_downloads.py:3742`):** Inferred `onclick` URL path checks `scope.has_transfer_signals()` instead of `scope.has_positive_transfer_signals()`, allowing HTML viewers matching `/download` to preempt `_save_from_new_tab`.
  7. **`R2-M3` (MEDIUM — Tier 1 `F4`, `download_observation.py:733-755`):** `resolve_attempt_observations(..., declared_children=...)` `else:` branch returns `"unavailable"` for partial `valid + source_missing` sets instead of `"failed"`.
  8. **`R2-M4` (MEDIUM — Tier 1 `F5` & Tier 2 `MEDIUM-1`, `browser_downloads.py:722-739, 1302-1341, 5870-5879`):** `_extract_click_metadata` reads resolved DOM `a.href` (`detail_url + "#"`), causing `_expected_click_target_path` to resolve `<a href="#">` to the detail path instead of `onclick`/`None`, breaking `<a href="#" onclick="fetch(...)">` and leaving `dl_paths` filtering unreachable for `<a href="#">` (and arrival-order sensitive on `<button>`).
  9. **`R2-L1` / `R2-L2` / `R2-L3` (LOW):** Tighten subpage timing threshold (`test_playwright_download_acquisition.py:1694`), clamp `child_key` to `maximum=110` (`browser_downloads.py:4452-4467`), and retain `_materialize_failed_response_observations` in Branch `#2` (`browser_downloads.py:1931-1944`).

## 5. Round 3 (Authorized Single-Batch Fix Pass + Scoped Confirm)

### R3 Batch Fix Pass (All 11 Verified R2 Findings)
- **Pre-R3 Snapshot:** `/tmp/g2-c2-event-downloads-qcheck/r2-snapshot/{browser_downloads.py,download_observation.py,document_collection.py}`
- **Exact Scoped R3 Production Diff:** `/tmp/g2-c2-event-downloads-qcheck/r3/r3-prod.diff` (`873` lines, `39,866` bytes, SHA-256 `cce2909b7f94c72794c84001561e5de791dd9bcf0328fce96dec4dcced50d14b`)
- **Production Fixes Applied:**
  - `R2-H1` (`browser_downloads.py:683-739, 927-935, 1396-1410`): Added `_url_looks_like_document_endpoint`, `_is_child_frame_request`, `_request_redirected_from_allowed_origin`, `_request_is_transfer_candidate`, and `_response_looks_like_document_endpoint`; gated `_disallowed_attempts`, `_inflight_by_attempt`, and `record_response` so passive subresources (`stylesheet`, `font`, `image`, `script`, `media`, `manifest`, `websocket`, `eventsource`, `ping`) and non-document third-party child frames (e.g. Turnstile iframe) never poison legitimate downloads/modals/subpages/`ShowHTMLFile`, while keeping `allowed -> evil -> allowed` bounces and redirected/document-endpoint child frames rejected.
  - `R2-H2` (`browser_downloads.py:488-551, 3958-4115`): Added `_DownloadNavigationAbortError`, `_is_download_navigation_abort`, and `allow_download_abort=True` on `_rate_limited_page_goto`; inferred `onclick` branch catches `"Download is starting"` / `"net::ERR_ABORTED"` inside `_ClickObservationScope` without recording a limiter error, pumps/settles co-arrival + inflight under shared budget, and only records limiter error + re-raises on zero transfer signals on a placeholder page.
  - `R2-H3` (`browser_downloads.py:501-502, 2138-2201, 4569-4579, 5393, 5740-5745, 5920-5924`): Added `_strip_url_fragment` across Branch `#3b`, Branch `#4`, `_handle_subpage_download`, `_capture_followup_after_click`, `_page_has_inline_document_view`, and `_is_project_detail_page`; Branch `#3b` requires `current_table_sig != scope.pre_click_table_signature` whenever pre-click signature is non-empty and verifies `_is_allowed_blob_or_document_origin` + `attempt_has_disallowed_request` fail-closed before returning `kind="subpage_table"`.
  - `R2-H4` (`browser_downloads.py:867-868, 954-1008, 2561, 3568-3570, 3678-3695, 6256-6315`): Added `elementId`, `rowSignature`, and `rawHref` in `_extract_click_metadata`; updated `_control_fingerprint` to key on `(concrete_url, element_id, row_sig, onclick, text)` (returning `None` for bare generic controls and tracking exact control object identity in `_dispatched_controls`) so generic Angular/JS `"ดาวน์โหลด"` buttons on distinct rows never collide and skip fallback rows.
  - `R2-M1` (`browser_downloads.py:3591-3599, 4147-4158`): Moved `except DownloadAcquisitionError as exc:` before superclass `except ArtifactValidationError` in both `_collect_detail_page_link_documents` and `_handle_direct_or_page_download` (inferred path).
  - `R2-M2` (`browser_downloads.py:4003, 4124-4146, 5277, 5347, 5574-5599`): Switched inferred `onclick` path and legacy modal/followup helpers to `scope.has_positive_transfer_signals()` so HTML viewers matching `/download` reach `_save_from_new_tab` / followup capture, falling back to `failed_response_events` only if empty.
  - `R2-M3` (`download_observation.py:747-751`): Fixed `resolve_attempt_observations(..., declared_children=...)` `else:` branch to return `"timeout"` for `overall_reason in {"timeout", "lease_lost"}` and `"failed"` otherwise (partial `valid + source_missing` -> `"failed"`, not `"unavailable"`).
  - `R2-M4` (`browser_downloads.py:505-515, 832-839, 1916-1934, 2477-2484, 3879-3889, 6271`): Added `_is_noop_fragment_href` + raw `getAttribute('href')` (`rawHref`) so `#fragment` anchors fall through to `onclick`/`None`, and re-applied `_is_unrelated_background_fetch` (`dl_paths` filter) in `_materialize_scope_transfers` after co-arrival settles.
  - `R2-L1` (`test_playwright_download_acquisition.py:1685-1727`): Added direct `_find_modal_with_downloads` duration spy (`max < 1.0s`) and `page.wait_for_selector` spy asserting zero `.modal.show` waits.
  - `R2-L2` (`browser_downloads.py:4824-4827`): Clamped `child_key` via `sanitize_evidence_text(..., maximum=110)`.
  - `R2-L3` (`browser_downloads.py:2104-2122`): Included `*_materialize_failed_response_observations(...)` in `_observe_click_outcome` Branch `#2` (`missing_file_modal`).
- **Regression Tests Added:**
  - `tests/phase1/test_event_first_download_observation.py`: 5 new tests (`test_r2_h4_control_fingerprint_does_not_skip_fallback_generic_row`, `test_r2_m1_download_acquisition_error_precedes_artifact_validation_error`, `test_r2_m2_inferred_and_followup_use_positive_signals_before_viewer_fallback`, `test_r2_m3_declared_children_partial_valid_plus_source_missing_is_failed`, `test_r2_l2_and_l3_child_key_clamped_and_missing_modal_retains_failed_responses`; total 27 tests).
  - `tests/phase1/test_playwright_download_acquisition.py`: 4 new real-Chromium tests (`test_pw_r2_h1_third_party_passive_subresources_and_child_iframe_do_not_poison_downloads`, `test_pw_r2_h2_inferred_onclick_native_attachment_survives_goto_download_abort`, `test_pw_r2_h3_hash_anchor_without_return_false_delayed_download_no_sibling_steal`, `test_pw_r2_m4_hash_anchor_inline_fetch_and_early_background_fetch_before_download`; total 16 tests) + tightened `R2-L1` spy assertions.

### Post-R3 Verification Gates (All Run in `/Users/subhajlimanond/dev/worktrees/egp-w1a-c2-event-downloads`)

| Gate | Command | Result |
|---|---|---|
| Static lint | `.venv/bin/ruff check apps/ packages/ tests/ scripts/` | **PASS** (`All checks passed!`) |
| Format check (all 7 touched `.py`) | `.venv/bin/ruff format --check ...` | **PASS** (`7 files already formatted`) |
| Bytecode compilation | `.venv/bin/python -m compileall -q apps packages` | **PASS** (exit 0) |
| Pinned lockfile check | `/Users/subhajlimanond/dev/egp/.tools/uv-0.11.32/bin/uv lock --check` | **PASS** (`Resolved 93 packages in 21ms`) |
| Migration manifest | `.venv/bin/python scripts/check_migration_manifest.py --check` | **PASS** (`43 file(s)` verified; zero migrations) |
| 3x Stability Repeats (all 9 affected suites + Chromium + PG15) | `for run in 1 2 3; do PATH="/opt/homebrew/opt/postgresql@15/bin:$PATH" .venv/bin/python -m pytest ... -q; done` | **PASS (3/3)**: Run 1 `278 passed` (202.50s); Run 2 `278 passed` (203.00s); Run 3 `278 passed` (203.09s) |
| Full Python suite (`tests/` + `test_egp_crawler.py` + `apps/` + `packages/`, PG15) | `PATH="/opt/homebrew/opt/postgresql@15/bin:$PATH" .venv/bin/python -m pytest tests test_egp_crawler.py -q && .venv/bin/python -m pytest apps packages -q` | **PASS**: `2,620 passed, 10 skipped` (396.37s) + `30 passed` (0.62s) = **`2,650 passed, 0 failed, 10 skipped`** |
| Forbidden-file & stray SQLite guard | `rm -f test.sqlite3 && test ! -e test.sqlite3 && git status --porcelain=v1` | **PASS** (`0` forbidden files touched; stray `test.sqlite3` removed) |

### Round 3 Scoped Confirm (`r3-prod.diff` Only)
- **Tier 1 (Empirical — `g2-agy-check`):**
  - Initial attempt with explicit `Model: "Gemini Neon (High)"` (conversation `79f734ef-7621-49a3-bb1a-0d59b52a277d`, `2026-12-30T06:27:24Z`) failed with transport `NOT_FOUND (HTTP 404): Requested entity was not found.`
  - Completed on fresh read-only `research` subagent via `Model: "inherit"` (Gemini Neon High, conversation `1aa8d32a-83e2-471b-91ce-3bced46fcfcc`, coverage `COMPLETE`, verified `r3-prod.diff` SHA-256 `cce2909b...`) -> **`LAND`** (**11/11 `RESOLVED`**, **0 CRITICAL, 0 HIGH, 0 MEDIUM, 0 LOW**, forbidden-file & stray SQLite `PASS`).
- **Tier 2 (Semantic — `g2-agy-qcheck`):**
  - Primary cross-family `codex exec -s read-only -m gpt-6.3-astra --effort high`: **UNAVAILABLE** prior to `14:45 +07` (2:45 PM) ChatGPT subscription quota reset (confirmed in R1 `04:49Z` and R2 `05:34Z`; local time at dispatch `13:26 +07`).
  - First fallback `Model: "Gemini Carbon (High)"` (conversation `cbd088d6-87d4-403b-a6ac-a59d9d1d20c3`, `2026-12-30T06:34:26Z`): **UNAVAILABLE** — transport error `NOT_FOUND (HTTP 404): Requested entity was not found.`
  - Automatic secondary fallback per `secondary-routing-gemini.md`: fresh read-only `research` subagent via `Model: "pro"` (conversation `253f22d5-2778-43ed-a5a4-9b6ac0b28388`, coverage `COMPLETE`, verified `r3-prod.diff` SHA-256 `cce2909b...`; **same-family fallback note:** shares Google Gemini model family with primary/implementer, fresh non-author read-only context, not cross-family independent; assurance limit noted) -> **`REQUEST CHANGES`** (**0 CRITICAL, 0 HIGH**, **2 MEDIUM**, **4 LOW**, forbidden-file & stray SQLite `PASS`).
- **Verified R3 Tier 2 Findings & Dispositions (per `g2-agy-qcheck` rules #5–#6 — zero CRITICAL/HIGH remaining):**
  1. **`R3-M1` (MEDIUM — `browser_downloads.py:4091-4115`, verified):** Inferred `onclick` `goto_abort_exc` with `failed_response_events` (404/500/429) or `chrome-error://` records `"success"` on limiter and calls `_save_from_new_tab` (2.5s `about:blank` poll + duplicate `_save_via_request`) before reaching `failed_response_events` fallback. Never falsely reports valid acquisition. **Disposition:** **Deferred follow-up** (owner: Wave 1 / Lane A post-C2 hardening PR, unless user requests an optional R4 polish pass before commit).
  2. **`R3-M2` (MEDIUM — `browser_downloads.py:6271`, verified):** `_extract_click_metadata` JS `||` turns explicit empty-string `<a href="">` into `rawHref: null`, falling back to resolved detail URL (distinct from `<a href="#">`, `<a href="javascript:void(0)">`, and `<button>` which are fixed and verified). **Disposition:** **Deferred follow-up** (owner: Wave 1 / Lane A post-C2 hardening PR, unless user requests an optional R4 polish pass before commit).
  3. **`R3-L1`–`R3-L4` (LOW — `browser_downloads.py:709-718, 3980-3996, 5393-5400, 1484-1491`):** Intermediate child-frame redirect hop walk, `ERR_ABORTED` zero-inflight grace cap (`CO_ARRIVAL_SETTLE_S`), legacy `_capture_followup_after_click` URL-change `failed_response_events` fallback, and skipping `blob:`/`data:` in `dl_paths`. **Disposition:** Noted optional hardening (deferred).

## 6. Round 4 (Authorized Polish Pass + Scoped Confirm)

### R4 Polish Pass (`R3-M1`, `R3-M2`, `R3-L1`, `R3-L2`)
- **Pre-R4 Snapshot:** `/tmp/g2-c2-event-downloads-qcheck/r3-snapshot/{browser_downloads.py,download_observation.py,document_collection.py}`
- **Exact Scoped R4 Production Diff:** `/tmp/g2-c2-event-downloads-qcheck/r4/r4-prod.diff` (`116` lines, SHA-256 `263d2953f415fa08ebec35ef0759678baaf9fc0eeca7ed809dd0c0d10572c08d`)
- **Production Fixes Applied (`apps/worker/src/egp_worker/browser_downloads.py`):**
  - `R3-M1` (`browser_downloads.py:4105-4144, 5776-5780`): Added `_is_placeholder_or_error_browser_page` covering `""`/`None`, `about:blank`, `chrome://new-tab-page`, and `chrome-error://`. When `goto_abort_exc` lands there with `failed_response_events`, classifies via `_classify_egp_response` (`"429"` or `"error"`, never `"success"`) and materializes `failed_response_events` directly without calling `_save_from_new_tab`; with zero transfer signals, classifies via `_classify_egp_exception` and re-raises `goto_abort_exc` (never misclassified as `disallowed_download_url`).
  - `R3-M2` (`browser_downloads.py:6321-6323`): Updated `_extract_click_metadata` JS to guard with `hasAttribute('href')` before `getAttribute('href')`, preserving explicit empty-string `<a href="">` as `rawHref: ""` (non-`None`) so it falls through to `onclick` / `None`.
  - `R3-L1` (`browser_downloads.py:709-725`): Updated `_request_redirected_from_allowed_origin` to walk the full bounded `redirected_from` ancestor chain (`<= 32` hops, `seen` cycle guard), catching 3-hop `evil -> allowed -> evil` child-frame redirects.
  - `R3-L2` (`browser_downloads.py:3985-3998`): Capped `wait_cap_s` to `CO_ARRIVAL_SETTLE_S` on genuine non-download `net::ERR_ABORTED` with zero inflight requests.
- **Regression Tests Added:**
  - `tests/phase1/test_event_first_download_observation.py:2624-2744` (`test_r3_m1_and_l1_inferred_abort_failed_response_chrome_error_and_child_hop`; total 28 tests).
  - `tests/phase1/test_playwright_download_acquisition.py:2173-2214` (real-Chromium `<a href="" onclick="fetch('/api/inline-empty.pdf'); return false;">` assertions; total 16 tests).

### Post-R4 Verification Gates (All Run in `/Users/subhajlimanond/dev/worktrees/egp-w1a-c2-event-downloads`)

| Gate | Command | Result |
|---|---|---|
| Static lint | `.venv/bin/ruff check apps/ packages/ tests/ scripts/` | **PASS** (`All checks passed!`) |
| Format check (all 7 touched `.py`) | `.venv/bin/ruff format --check ...` | **PASS** (`7 files already formatted`) |
| Bytecode compilation | `.venv/bin/python -m compileall -q apps packages` | **PASS** (exit 0) |
| Pinned lockfile check | `/Users/subhajlimanond/dev/egp/.tools/uv-0.11.32/bin/uv lock --check` | **PASS** (`Resolved 93 packages in 19ms`) |
| Migration manifest | `.venv/bin/python scripts/check_migration_manifest.py --check` | **PASS** (`43 file(s)` verified; zero migrations) |
| 3x Stability Repeats (all 9 affected suites + Chromium + PG15) | `for run in 1 2 3; do PATH="/opt/homebrew/opt/postgresql@15/bin:$PATH" .venv/bin/python -m pytest ... -q; done` | **PASS (3/3)**: Run 1 `279 passed` (207.52s); Run 2 `279 passed` (208.33s); Run 3 `279 passed` (207.82s) |
| Full Python suite (`tests/` + `test_egp_crawler.py` + `apps/` + `packages/`, PG15) | `PATH="/opt/homebrew/opt/postgresql@15/bin:$PATH" .venv/bin/python -m pytest tests test_egp_crawler.py -q && .venv/bin/python -m pytest apps packages -q` | **PASS**: `2,621 passed, 10 skipped` (400.22s) + `30 passed` (0.63s) = **`2,651 passed, 0 failed, 10 skipped`** |
| Forbidden-file & stray SQLite guard | `rm -f test.sqlite3 && test ! -e test.sqlite3 && git status --porcelain=v1` | **PASS** (`0` forbidden files touched; `0` stray `test.sqlite3`) |

### Round 4 Scoped Confirm (`r4-prod.diff` Only)
- **Tier 1 (Empirical — `g2-agy-check`):** Fresh read-only `research` subagent via `Model: "inherit"` (Gemini Neon High, conversation `2031f434-67c1-4c5d-9f72-f0cebe479d34`, coverage `COMPLETE`, verified `r4-prod.diff` SHA-256 `263d2953...`) -> **`LAND`** (**4/4 `RESOLVED`**, **0 CRITICAL, 0 HIGH, 0 MEDIUM**, 1 non-blocking LOW note on `R3-L2` unit test coverage, forbidden-file & stray SQLite `PASS`).
- **Tier 2 (Semantic — `g2-agy-qcheck`):**
  - Primary cross-family `codex exec -s read-only -m gpt-6.3-astra --effort high`: **UNAVAILABLE** prior to `14:45 +07` ChatGPT subscription quota reset (local time at dispatch `14:22 +07`); explicit `Gemini Carbon (High)` previously confirmed HTTP 404.
  - Completed on automatic secondary fallback fresh read-only `research` subagent via `Model: "pro"` (conversation `029a3356-b3c2-4842-8476-af11fc0f2893`, coverage `COMPLETE`, verified `r4-prod.diff` SHA-256 `263d2953...`; **same-family fallback note:** shares Google Gemini model family with primary/implementer, fresh non-author read-only context, not cross-family independent; assurance limit noted) -> **`LAND`** (**4/4 `RESOLVED`**, **0 CRITICAL, 0 HIGH, 0 MEDIUM**, 1 non-blocking LOW note on `R3-L2` unit test coverage, forbidden-file & stray SQLite `PASS`).
- **Disposition of Non-Blocking LOW Note:** `R3-L2`'s `CO_ARRIVAL_SETTLE_S` latency optimization is verified semantically sound in production code; adding a dedicated `wait_for_timeout` fake-page unit assertion is noted as non-blocking follow-up.

## 7. Gate Status, Delivery & Worktree Custody

- **Gate status:** **`LAND` (unanimous across Tier 1 & Tier 2; 0 CRITICAL, 0 HIGH, 0 MEDIUM).**
- **Authorized delivery:** User explicitly authorized Option 2 (R4 polish + confirm) followed by Option 1 (commit, push, and PR creation for `PR-C2`).
- **Worktree custody:**
  - `/Users/subhajlimanond/dev/egp`: **untouched** (primary checkout strictly read-only).
  - All sibling worktrees under `/Users/subhajlimanond/dev/worktrees/`: **untouched**.
  - `/Users/subhajlimanond/dev/worktrees/egp-w1a-c2-event-downloads`: retained cleanly until PR merge; 0 forbidden files touched, 0 stray `test.sqlite3`.
