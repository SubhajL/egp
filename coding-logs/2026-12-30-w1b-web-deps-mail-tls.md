# Coding Log — Wave 1 / Lane B: Web Dependencies & Mail Security (PR-1C + PR-1E)

- **Date:** 2026-12-30
- **Worktree:** `/Users/subhajlimanond/dev/worktrees/egp-w1b-web-deps-mail-tls`
- **Branch:** `security/web-deps-and-mail-tls`
- **Baseline:** `origin/main` @ `bfd140a16bed215642966cb91d275ce7e07e79ef`
- **RepoPromptCE:** Bound to `/Users/subhajlimanond/dev/worktrees/egp-w1b-web-deps-mail-tls` (`bfd140a1`); read-only tools used: `bind_context`, `git`, `read_file`, `file_search`, `get_code_structure`.
- **Cross-family Draft B:** `g2_run_secondary_astra` (`gpt-6.3-astra`, `high`, `COMPLETE`, exit 0, 92 citations, prompt SHA-256 `8123bf62a130687eccedfb8e6f8aeb50dd852a19564bc3f1970ab6e71b3f17b5`, artifact `/tmp/egp-w1b-plan-20261230/second-planner-astra.md`). All blockers (`B01–B03`) and major/minor findings (`S01–S13`, `W01–W08`, `D01–D05`) synthesized into locked DREP and approved by owner.

## Progress Log

- **Phase 0/1:** Clean linked worktree created from `origin/main`; Python 3.12.13 `.venv` synced via pinned `uv 0.11.32`; baseline `apps/web` `npm ci` completed (20 total vulns: 3 critical, 7 high, 10 moderate; 6 prod vulns: 1 critical, 4 high, 1 moderate).
- **Phase 2/3 (PR-1C + PR-1E Implementation):**
  - Updated `apps/web/package.json` and `apps/web/package-lock.json` with minimal patched advisory floors preserving React 19 / Next 15 contracts (`next` `^15.5.29` → `15.5.31`, `eslint-config-next` `^15.5.29` → `15.5.31`, `nodemailer` `^10.1.4` → `10.6.11`, `vitest` `^4.1.12` → `4.1.12`, `overrides.next.sharp` `0.35.5`, plus patched transitive lock entries for `source-map-js`, `es-toolkit`, `semver`, `vite`, `cross-spawn` and intact `@img/sharp-linux-x64` / `@img/sharp-linux-arm64` / Darwin native bindings).
  - Hardened `apps/web/src/lib/mailer.ts`, `apps/web/src/app/api/inquiry/route.ts`, `apps/web/src/app/inquiry/page.tsx`, `packages/notification-core/src/egp_notifications/service.py`, and `apps/api/src/egp_api/config.py` (`get_smtp_config` only).
  - Added `apps/web/tests/unit/image-dependency.test.ts`, `apps/web/tests/unit/mailer.test.ts`, `tests/phase2/test_smtp_tls_security.py`, and updated `tests/operations/test_reproducible_release_gates.py`.

## Dependency Audit Evidence & Disposition (`PR-1C`)

Verified directly against the candidate `apps/web/package-lock.json` on 2026-12-30:

| Audit Command | Result | Counts |
| --- | --- | --- |
| `cd apps/web && npm audit --omit=dev` | **PASS (exit 0)** | 0 critical, 0 high, 0 moderate, 0 low (`found 0 vulnerabilities`) |
| `cd apps/web && npm audit --omit=dev --audit-level=high` | **PASS (exit 0)** | 0 findings (CI production gate satisfied) |
| `cd apps/web && npm audit --audit-level=critical` | **PASS (exit 0)** | 0 critical, 0 high (CI full-graph critical gate satisfied) |
| `cd apps/web && npm audit` | 6 moderate (dev-only) | 0 critical, 0 high, 6 moderate (1 transitive root: `minimatch@10.2.5`) |

### Remaining Advisory Disposition (Dev-Only Moderate)

- **Package & Version:** `node_modules/minimatch@10.2.5` (`"dev": true` in `apps/web/package-lock.json`, absent from production runtime graph).
- **Advisory IDs:** `GHSA-g3hv-75wg-m249` (*minimatch has potential denial of service via globparts amplification*) and `GHSA-c859-jr93-m5j4` (*minimatch.escape() output matches more or less than the literal input*), affecting `minimatch 7.0.0 - 11.0.7`.
- **Dependency Path:** `eslint-config-next@15.5.31` (devDependency) → `@typescript-eslint/eslint-plugin@8.65.0` / `@typescript-eslint/parser@8.65.0` / `@typescript-eslint/type-utils@8.65.0` / `@typescript-eslint/utils@8.65.0` → `@typescript-eslint/typescript-estree@8.65.0` (`"minimatch": "^10.2.2"`).
- **Risk & Rationale:** Strictly build/lint-time (`devDependencies` only); never bundled into Next.js server/client production artifacts (`npm audit --omit=dev` reports 0 vulnerabilities), and glob patterns come only from local repository lint configs rather than untrusted user input. Forcing an override to `minimatch@11.x` across `@typescript-eslint`'s `^10.2.2` major boundary would violate the lowest-compatible-patch rule and risk breaking ESLint 9 / Next 15 linting.
- **Follow-up Ownership:** Resolved automatically when upstream `@typescript-eslint/typescript-estree` adopts `minimatch >=11.0.8` or during the future Next 16 / ESLint toolchain upgrade slice.

## QCHECK Round 1 Review & Remediation

- **Tier 2 Reviewer (R1):** `g2_run_secondary_astra` (`gpt-6.3-astra`, `high`, cross-family OpenAI vs Gemini, exit 0, artifact `/tmp/egp-w1b-qcheck-r1-20261230/qcheck-astra.md`).
- **R1 Verdict:** `REVISE` — 0 CRITICAL, 1 HIGH (`H1`), 3 MEDIUM (`M1–M3`), 2 LOW (`L1–L2`).

| ID | Severity | Summary | Disposition & Fix |
| --- | --- | --- | --- |
| **H1** | HIGH | Duplicate unknown form-field key echoed raw request-controlled key into rejection warning log (`route.ts:89-94,196-200`). | **Accepted & Fixed.** Allowlisted loggable field names (`KNOWN_INQUIRY_FIELDS`, `LOGGABLE_VALIDATION_FIELDS`); unknown duplicate keys map to `"unknown"`. Added URL-encoded + multipart regression test in `apps/web/tests/unit/mailer.test.ts`. |
| **M1** | MEDIUM | Configured sender display-name validation accepted malformed syntax like `Support (Test <real@example.com>`, yielding empty `envelope.from` in Nodemailer. | **Accepted & Fixed.** Rejected RFC 5322 special characters (`[<>()"\\,;:[\]@]`) in display names in both `mailer.ts` (`validateConfiguredFrom` returning structured `{ name, address }`) and `service.py` (`_validate_sender_address` using `email.utils.formataddr`). Added negative + positive MIME/envelope tests in `mailer.test.ts` and `test_smtp_tls_security.py`. |
| **M2** | MEDIUM | Pre-trim control-character validation only covered ASCII C0 + DEL, missing Unicode C1 (`U+0080–U+009F`) and line separators (`U+2028`, `U+2029`) which `.trim()`/`.strip()` silently remove. | **Accepted & Fixed.** Extended control-character checks to `[\x00-\x1f\x7f-\x9f\u2028\u2029]` (preserving `\n`/`\r\n` in multiline inquiry fields) across `mailer.ts`, `service.py`, and `apps/api/src/egp_api/config.py::get_smtp_config`. Added pre-trim C1/line-separator tests in both runtimes. |
| **M3** | MEDIUM | Post-update npm audit results and dev-only `minimatch` advisory disposition were missing from the Coding Log. | **Accepted & Fixed.** Recorded full post-update `npm audit --omit=dev` (0 vulns) and full `npm audit` (0 critical, 0 high, 6 dev-only moderate via `minimatch@10.2.5`) evidence and formal disposition above. |
| **L1** | LOW | `reader.cancel()` throwing during oversized-body rejection turned 413 into 500 (`route.ts:51-64`). | **Accepted & Fixed.** Wrapped stream cancellation in `bestEffortCancelReader()` so `RequestPayloadTooLargeError` always maps to 413. Added rejecting-`cancel()` stream test in `mailer.test.ts`. |
| **L2** | LOW | Mutating `cfg.timeout_seconds = 10**500` raised `OverflowError` inside `math.isfinite()` and escaped `send_email_message()`. | **Accepted & Fixed.** Guarded `math.isfinite()` with `isinstance(cfg.timeout_seconds, float)` before numeric bounds checks in `service.py`. Added post-construction mutation regression test in `test_smtp_tls_security.py`. |

## QCHECK Round 2 Review & Disposition

- **Tier 1 Reviewer (R2 — Empirical):** Fresh read-only Gemini `research` subagent (`g2-agy-check`, conversation `4325da5f-4d3b-424f-807d-b0606631496e`). Verdict: **`LAND`** (`0 CRITICAL, 0 HIGH, 0 MEDIUM, 0 LOW`). Verified `H1`, `M1`, `M2`, `M3`, `L1`, `L2`, Wave 1 file boundaries, lockfile provenance, and non-vacuous tests.
- **Tier 2 Reviewer (R2 — Cross-Family Semantic):** Fresh read-only `codex exec` pinned to `gpt-6.3-astra` at `high` (OpenAI vs Gemini cross-family, ChatGPT auth, exit 0, 2026-12-30T04:36:07Z–04:39:07Z, prompt SHA-256 `a4c6f3eb00682d75300b931f15edede06122ea1dfa04cfb3f502e54ef6120164`, artifact `/tmp/egp-w1b-qcheck-r2-20261230/qcheck-astra.md`). Findings: **`0 CRITICAL, 0 HIGH, 1 MEDIUM (M4), 2 LOW (L3, L4)`**. Confirmed all six Round 1 production fixes (`H1`, `M1`, `M2`, `M3`, `L1`, `L2`), Wave 1 file boundaries, and governance compliance.

| ID | Severity | Summary | Disposition |
| --- | --- | --- | --- |
| **M4** | MEDIUM | L1 rejecting-`cancel()` stream regression fixture in `apps/web/tests/unit/mailer.test.ts:947-969` called `controller.close()` immediately, so `reader.cancel()` resolved without invoking `cancel()`. | **Accepted & Fixed (test-only; 0 production bytes changed).** Removed `controller.close()` so the stream stays open after enqueueing the oversized chunk, added `cancelSpy`, and asserted `expect(cancelSpy).toHaveBeenCalledTimes(1)` alongside `413` and zero SMTP transport creation. Re-verified with `vitest run` (`14/14` files, `133/133` tests), `eslint`, and `tsc`. |
| **L3** | LOW | `FORBIDDEN_MULTILINE_CONTROL_RE` allows `\t` (U+0009) and `normalizeMultilineField()` normalizes standalone `\r` to `\n` in HTML-body-only fields (`notes`, `projectRef`). | **Dispositioned (accepted design).** Both fields are HTML-escaped body-only text (never emitted in SMTP headers; confirmed zero header-injection consequence). Allowing tabs and normalizing `\r`/`\r\n` prevents rejecting legitimate pasted Thai procurement text while blocking all other C0, DEL, C1 (`U+0080–U+009F`), and Unicode line separators (`U+2028`, `U+2029`). |
| **L4** | LOW | `bestEffortCancelReader()` awaits `reader.cancel()` before returning 413. | **Dispositioned (WHATWG Streams requirement).** Calling `reader.releaseLock()` in `finally` while a `cancel()` promise is still pending throws `TypeError` under WHATWG Streams / Node Undici; awaiting best-effort cancellation cleanly settles the stream lock without unhandled rejections. |

- **Gate Decision:** **LAND-ready** (Tier 1 `LAND` + Tier 2 `0 CRITICAL, 0 HIGH` with `M4` fixed and `L3`/`L4` explicitly dispositioned).

## Final Local CI Parity Verification

- **Web (`apps/web`):**
  - `npm run check:api-types`: **PASS** (zero OpenAPI/type drift)
  - `npm run typecheck`: **PASS**
  - `npm run lint`: **PASS** (0 warnings)
  - `npm run test:unit`: **PASS** (3x consecutive runs at production bytes + 1x post-`M4` test fix; `14/14` files, `133/133` tests including `image-dependency.test.ts` and `mailer.test.ts`)
  - `npm audit --omit=dev`: **PASS** (`found 0 vulnerabilities`, exit 0)
  - `npm audit --audit-level=critical`: **PASS** (exit 0; 6 dev-only moderate via `minimatch@10.2.5` dispositioned above)
  - `npm run build`: **PASS** (`Next.js 15.5.31`, 22/22 static pages, standalone build)
- **Python (`egp-w1b-web-deps-mail-tls`):**
  - `/Users/subhajlimanond/dev/egp/.tools/uv-0.11.32/bin/uv lock --check`: **PASS** (`Resolved 93 packages`)
  - `ruff check apps/ packages/ tests/ scripts/`: **PASS** (`All checks passed!`)
  - `ruff format --check apps/ packages/ tests/ scripts/`: **PASS** (`399 files already formatted`)
  - `python -m compileall -q apps packages`: **PASS**
  - `scripts/check_migration_manifest.py --check`: **PASS** (`43 file(s)`)
  - Targeted 3x stability repeats (`test_smtp_tls_security.py`, `test_notification_service.py`, `test_notification_dispatch.py`, `test_reproducible_release_gates.py`): **PASS** (`42 passed` x3)
  - Full Python suite (`tests/ apps/ packages/ test_egp_crawler.py` with `PATH="/opt/homebrew/opt/postgresql@15/bin:$PATH"`): 2,534 passed in full pass (initial PG15 `initdb` failures were caused by concurrent sibling Wave 1 PG15 runs); isolated re-run of all 13 PG15 test suites passed cleanly (`238 passed, 3 skipped, 0 failed, 0 errors`). Stray `test.sqlite3` removed.

## Worktree Custody & Authority State

- **Active feature worktree:** `/Users/subhajlimanond/dev/worktrees/egp-w1b-web-deps-mail-tls` (`security/web-deps-and-mail-tls` based on `origin/main` @ `bfd140a1`).
- **Primary checkout `/Users/subhajlimanond/dev/egp`:** Untouched.
- **Git delivery status:** Uncommitted working tree awaiting explicit user authorization to commit, push, and open/merge PR.

