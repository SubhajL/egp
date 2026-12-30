# Coding Log — Wave 1 / Lane C (`PR-1D`: Cookie Request-Origin CSRF Enforcement + Deferred C1 `X-Forwarded-Host` Allowlist)

## 0. Repo Profile, Worktree Custody & Baseline Verification

- **Date:** 2026-12-30
- **Reference checkout (read-only, untouched):** `/Users/subhajlimanond/dev/egp` (never edited, cleaned, reset, pulled, or stashed).
- **Implementation worktree:** `/Users/subhajlimanond/dev/worktrees/egp-w1c-cookie-origin-csrf`
- **Branch:** `security/enforce-cookie-request-origin` (branched from `origin/main` `bfd140a16bed215642966cb91d275ce7e07e79ef`)
- **Runtime & Toolchain:** Python 3.12 (worktree `.venv`), pinned `uv 0.11.32` (`/Users/subhajlimanond/dev/egp/.tools/uv-0.11.32/bin/uv`), `ruff`, `pytest`, Homebrew PostgreSQL 15 (`/opt/homebrew/opt/postgresql@15/bin`), Next.js 15 / React 19 / TypeScript strict / Vitest / Playwright (`apps/web`).
- **RepoPromptCE discovery:** Bound read-only workspace to `/Users/subhajlimanond/dev/worktrees/egp-w1c-cookie-origin-csrf` (`bfd140a1`); zero mutating RepoPrompt tools used.
- **Coding-log guard:** `.codex/coding-log.current` untouched in both primary checkout and worktree.
- **Disposition:** `production` (uncommitted feature branch; awaiting explicit user authorization for commit, push, PR creation, or worktree cleanup).
- **Wave 1 strict file boundaries verified:** Zero migrations (`packages/db/src/migrations/` untouched); `apps/api/src/egp_api/config.py` lines 588–605 untouched; none of `apps/worker/`, `apps/web/package.json`, `apps/web/package-lock.json`, `apps/web/src/lib/mailer.ts`, `apps/web/src/app/api/inquiry/`, `packages/notification-core/`, `pyproject.toml`, `uv.lock`, `apps/web/next-env.d.ts`, or `.github/workflows/ci.yml` modified.

## 1. Implementation Summary

### PR-1D — Cookie Request-Origin CSRF Enforcement & Unified CORS Policy
- **`apps/api/src/egp_api/config.py`:** Added strict `canonicalize_web_origin(..., allow_path=...)` (rejecting `null`, `*`, whitespace/control chars, `#` fragments, `\` backslashes anywhere, malformed `%` escapes, userinfo, invalid DNS labels/ports, and unbracketed IPv6; normalizing scheme/host lowercase and default `:80`/`:443`), `_strip_single_trailing_slash` (rejecting multi-slash malformed configured origins), `validate_session_cookie_policy` (failing fast on `SameSite=none` with `Secure=false` and invalid boolean/SameSite spellings), `get_web_allow_origin_regex` (`allowed_origins is not None` suppresses `DEFAULT_LOCAL_WEB_ALLOW_ORIGIN_REGEX` even for explicit `[]`), `canonicalize_forwarded_host`, `get_trusted_forwarded_hosts`, and `get_canonical_api_base_url`.
- **`apps/api/src/egp_api/main.py`:** Forwarded `allowed_origins=web_allowed_origins` into `get_web_allow_origin_regex` so explicit empty `web_allowed_origins=[]` fails closed instead of restoring localhost trust.
- **`apps/api/src/egp_api/bootstrap/middleware.py`:**
  - Removed Starlette's inner `CORSMiddleware` so `_EffectiveOriginPolicy` is the sole authoritative CORS + CSRF policy across `OPTIONS`, `GET`, `HEAD`, `/health`, `401`/`403`/`404`/`405`/`422`/`503`, streaming downloads (`Access-Control-Expose-Headers: Content-Disposition`), and unsafe requests, merging `Vary: Origin` without duplication and stripping CORS headers when untrusted.
  - Enforced fail-closed `Origin` (or canonical `Referer` fallback ONLY when `Origin` is absent; never on present/null/duplicate/malformed `Origin`) returning `403 {"detail": "untrusted request origin", "code": "untrusted_request_origin"}` with no ACAO header before domain/session invocation on:
    - All cookie-authenticated unsafe methods (any method outside `GET`/`HEAD`/`OPTIONS`, including nonstandard methods like `LOCK`), including under `auth_required=False`.
    - All 5 session-establishing/revoking auth routes (`/v1/auth/login`, `/v1/auth/logout`, `/v1/auth/register`, `/v1/auth/invite/accept`, `/v1/auth/password/reset`, with trailing-slash normalization) regardless of cookie or `Authorization` presence.
    - Conditional enforcement on `/v1/auth/password/forgot` and `/v1/auth/email/verify` whenever a session cookie, `Origin`, or `Referer` is present.
  - Evaluated `_extract_trusted_request_origin` BEFORE `authenticate_request` on unsafe cookie-bearing requests with `Authorization`, preserving valid machine-bearer requests while rejecting invalid/duplicate `Authorization` + untrusted origin with `403` and zero `session_auth_runtime` calls.
  - Preserved internal-worker (`/internal/worker/*` with `".."` segment traversal rejection), payment callback, OPN/Stripe/LINE webhook, and safe `GET` OAuth callback contracts.
- **`apps/api/src/egp_api/routes/auth.py`:** Enforced `validate_session_cookie_policy` defense-in-depth on cookie issue/clear paths with consistent `HttpOnly`, `Secure`, `SameSite`, `Path=/` attributes.
- **Deployment / Docs:** Updated `docker-compose.yml` (relayed `EGP_SESSION_COOKIE_NAME`, `EGP_SESSION_MAX_AGE_SECONDS`, `EGP_API_BASE_URL`, `EGP_TRUSTED_FORWARDED_HOSTS`, `EGP_WEB_ALLOW_ORIGIN_REGEX`), `deploy/.env.production.example`, and `docs/VERCEL_DEPLOYMENT.md` (`SameSite=Lax` for sibling domains vs `SameSite=None; Secure` only for approved cross-site deployments, plus forwarded-host allowlist docs).

### Deferred C1 Proxy-Trust Follow-Up (`X-Forwarded-Host` / `X-Forwarded-Proto` Allowlist)
- **`apps/api/src/egp_api/routes/documents.py`:** Gated `_build_proxy_download_url` behind `EGP_TRUSTED_FORWARDED_HOSTS` (default empty) and `EGP_API_BASE_URL`. `_resolve_trusted_forwarded_authority` requires an indivisible, single-valued, non-comma `(X-Forwarded-Host, X-Forwarded-Proto)` pair matching `_host_matches_trusted_allowlist` with symmetric scheme-aware default-port normalization (`:443`/`https`, `:80`/`http`) and blocks HTTP downgrades against an `https://` `EGP_API_BASE_URL`. Any rejected forwarding metadata or empty allowlist fails closed to `EGP_API_BASE_URL` or origin-relative `/v1/documents/{id}/download` (never reflecting arbitrary `Host` or Uvicorn `ProxyHeadersMiddleware`-mutated `scope["scheme"]`).

### New & Updated Tests
- New: `tests/phase4/test_cookie_origin_csrf.py`, `tests/phase1/test_forwarded_host_allowlist.py`, `tests/operations/test_cookie_origin_deployment.py`, `tests/support/cookie_origin_api.py`, `apps/web/tests/e2e/cookie-origin-csrf.spec.ts` (scoped real-API Chromium hostile-origin & sandboxed `Origin: null` CSRF regression).
- Updated existing tests with trusted `Origin` / explicit allowlist headers (zero assertions weakened or removed): `tests/phase1/test_documents_api.py`, `tests/phase4/test_admin_api.py`, `tests/phase4/test_auth_api.py`, `tests/phase4/test_registration.py`, `tests/phase4/test_session_activity.py`.

## 2. QCHECK Provenance & Dispositions

### Planning Draft B
- Artifact: `/tmp/g2-pr1d-plan/second-planner-prompt.md` + `/tmp/g2-pr1d-plan/astra-draft-b/` (`gpt-6.3-astra`, `high`, `codex` ChatGPT subscription, cross-family vs Gemini primary).

### QCHECK Round 1
- **Tier 2 (Semantic, Cross-Family):** `codex exec` pinned to `gpt-6.3-astra` at `high` (`codex` ChatGPT subscription; output `/tmp/g2-pr1d-qcheck-r1/astra-r1/qcheck-astra.md`, 375 lines).
- **Verdict:** **BLOCKED** — `0 CRITICAL`, `1 HIGH` (`R1-01`), `5 MEDIUM` (`R1-02`–`R1-06`), `3 LOW` (`R1-07`–`R1-09`).
- **Dispositions (all 9 verified true against source and fixed in one batch):**
  - `R1-01` (HIGH): **Fixed** — removed unrestricted request-`Host` fallback in `documents.py`; updated `test_forwarded_host_allowlist.py` to require origin-relative path and added unlisted-`Host` regression.
  - `R1-02` (MEDIUM): **Fixed** — required complete single-valued `(X-Forwarded-Host, X-Forwarded-Proto)` pair and blocked HTTP downgrade against HTTPS `EGP_API_BASE_URL`; updated `docs/VERCEL_DEPLOYMENT.md` and tests.
  - `R1-03` (MEDIUM): **Fixed** — removed Starlette `CORSMiddleware` so `_EffectiveOriginPolicy` is authoritative across all paths; added duplicate-`Origin` and malformed-regex-match regressions across `GET`, `/health`, `422`, `OPTIONS`, and `POST`.
  - `R1-04` (MEDIUM): **Fixed** — rejected `#`, `\` anywhere, and malformed `%` escapes in `canonicalize_web_origin`; extended malformed `Referer` tests while preserving valid percent-encoded paths/queries.
  - `R1-05` (MEDIUM): **Fixed** — passed `allowed_origins=web_allowed_origins` from `main.py` to `get_web_allow_origin_regex` (`allowed_origins is not None` suppresses localhost fallback for explicit `[]`); replaced `.rstrip("/")` with `_strip_single_trailing_slash`; added regressions.
  - `R1-06` (MEDIUM): **Fixed** — evaluated `_extract_trusted_request_origin` before `authenticate_request` on unsafe cookie-bearing requests with `Authorization`; added `["origin", "bearer"]` call-order spy.
  - `R1-07` (LOW): **Fixed** — added scheme-aware `_host_matches_trusted_allowlist` with symmetric `:443`/`https` and `:80`/`http` tests.
  - `R1-08` (LOW): **Fixed** — added cookie-less 5-route session tests, duplicate-`Authorization` + trusted-`Origin` 401 test, schema-valid `PaymentRequestCallbackRequest` (`status="settled"`) asserting exact 401 `invalid payment callback secret`, real `GET` Google Drive/OneDrive OAuth callback checks, `LOCK` 403 test, and raw ASGI `/internal/worker/../v1/rules/profiles` 403 test.
  - `R1-09` (LOW): **Fixed** — relayed `EGP_SESSION_COOKIE_NAME` and `EGP_SESSION_MAX_AGE_SECONDS` in `docker-compose.yml`, updated `deploy/.env.production.example` comments, and extended `test_cookie_origin_deployment.py`.

### QCHECK Round 2
- **Prompt Packet:** `/tmp/g2-pr1d-qcheck-r2/qcheck-prompt.md` (SHA-256 `e0dbff0e1d46b8f030e0b84de2b7c52dc788aa8179e09e3abd8878434f8918b0`).
- **Tier 1 (Empirical):** Fresh read-only Antigravity `research` subagent (`Gemini Neon (High)`, conversation `8c088b35-0e8a-4dc0-bb08-bfdacd9c1a15`).
  - **Verdict:** **PASS / No findings** (`0 CRITICAL`, `0 HIGH`, `0 MEDIUM`, `0 LOW`), verifying all 9 R1 fixes (`R1-01`–`R1-09`) with exact `file:line` citations and direct Python parser probes.
- **Tier 2 (Semantic):**
  - **Primary cross-family attempt:** Fresh read-only `codex exec` pinned to `gpt-6.3-astra` at `high` (`codex` ChatGPT subscription, `START=2026-12-30T04:42:57Z`, `END=2026-12-30T04:45:17Z`, PID 4447 reaped, exit code 1, `/tmp/g2-pr1d-qcheck-r2/astra-r2/qcheck-astra.jsonl`).
  - **Outage diagnostics:** Confirmed ChatGPT subscription quota exhaustion (`{"type":"error","message":"You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit https://chatgpt.com/settings/usage to purchase more credits or try again at 2:45 PM."}`).
  - **Automatic fallback per `secondary-routing-gemini.md`:** Fresh read-only Antigravity `research` subagent pinned to **`Gemini Carbon (High)`** (conversation `2c933aff-7207-421c-85fc-139ba92618f9`; **same-family fallback — shares Gemini family with primary, not cross-family independent**; note that Round 1 full audit was cross-family `gpt-6.3-astra` `high`).
  - **Verdict:** **LAND** (`0 CRITICAL`, `0 HIGH`, `1 MEDIUM`, `0 LOW`).
  - **Disposition of `R2-01` (MEDIUM — `documents.py:396-407`):** **Accepted & Fixed immediately** — when `has_forwarding_headers` is `True` and `_resolve_trusted_forwarded_authority` returns `None` with `EGP_API_BASE_URL` unset, `_build_proxy_download_url` now returns origin-relative `/v1/documents/{id}/download` immediately instead of falling through to `(parsed.scheme, Host)`. Added `Host: api.egptracker.com` assertions and an explicit `uvicorn.middleware.proxy_headers.ProxyHeadersMiddleware` test in `tests/phase1/test_forwarded_host_allowlist.py`.

## 3. Local CI Parity Verification Evidence

All commands executed in `/Users/subhajlimanond/dev/worktrees/egp-w1c-cookie-origin-csrf`:
- `./.venv/bin/ruff check .`: **PASS** (0 issues)
- `./.venv/bin/ruff format --check .`: **PASS** (405 files already formatted)
- `./.venv/bin/python -m compileall -q apps packages`: **PASS**
- `/Users/subhajlimanond/dev/egp/.tools/uv-0.11.32/bin/uv lock --check`: **PASS** (93 packages)
- `./.venv/bin/python scripts/check_migration_manifest.py --check`: **PASS** (43 files; zero new migrations)
- Affected Python stability repeats (11 suites × 3 repeats, post-`R2-01` fix): **241 passed × 3 = 723/723 PASS**
- Full Python suite (`PATH="/opt/homebrew/opt/postgresql@15/bin:$PATH" ./.venv/bin/python -m pytest tests/ apps/ packages/ -q` + `test_reproducible_release_gates.py` post-`next-env.d.ts` restore): **2508 passed, 10 skipped, 0 failed**; stray `test.sqlite3` removed
- `apps/web` (`npm run check:api-types`, `npm run typecheck`, `npm run lint`, `npm run test:unit`): **PASS** (0 warnings, 83/83 unit tests)
- Real-API hostile-origin browser regression (`cd apps/web && ./scripts/run-playwright.sh tests/e2e/cookie-origin-csrf.spec.ts --repeat-each=3 --retries=0 --workers=1`): **3/3 PASS (13.3s)**, `apps/web/next-env.d.ts` clean
- `git diff --check HEAD`: **PASS**

## 4. Gate Status & Authorization Needed

- **QCHECK Gate:** **LAND** (`0 CRITICAL`, `0 HIGH`, `0 open MEDIUM`, `0 open LOW`; R1 cross-family `gpt-6.3-astra` `high` + R2 Tier 1 `Gemini Neon (High)` + R2 Tier 2 `Gemini Carbon (High)` fallback with confirmed Codex quota diagnostics).
- **Pending Explicit User Authorization:** Commit on `security/enforce-cookie-request-origin`, push to `origin`, and open PR (and whether to re-run cross-family `gpt-6.3-astra` after 2:45 PM quota reset or proceed with the recorded Tier 2 fallback).
