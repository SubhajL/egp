# Low-Cost Initial Launch on Lightsail

This guide is the recommended **cheap initial production-style deployment path** for the current `egp` codebase.

The repo now ships two Compose variants:

- [`docker-compose-localdev.yml`](../docker-compose-localdev.yml) for local development
- [`docker-compose.yml`](../docker-compose.yml) for the production-oriented single-host deployment described here

It complements, not replaces:

- [`docs/AWS_LAMBDA_OPN_WEBHOOK.md`](AWS_LAMBDA_OPN_WEBHOOK.md) for the optional Lambda-only OPN webhook ingress path
- [`docs/MANUAL_WEB_APP_TESTING.md`](MANUAL_WEB_APP_TESTING.md) for local/manual product validation
- [`docs/PRICING_AND_ENTITLEMENTS.md`](PRICING_AND_ENTITLEMENTS.md) for billing/plan behavior

---

## Why this guide exists

The current repo is not shaped like a pure scale-to-zero/serverless app.

From the checked-in code:

- background execution is controlled by `EGP_BACKGROUND_RUNTIME_MODE`
- PostgreSQL requires `external` mode, where standalone executor processes run webhook delivery
  and discovery dispatch outside the HTTP server
- `embedded` mode remains available only for SQLite local development
- discovery dispatch still spawns worker subprocesses locally via `_make_discover_spawner(...)`
- worker jobs run through `python -m egp_worker.main`
- browser-driven discovery lives in the worker package and expects a normal host/container runtime

That makes a small always-on VM a better fit than a cold-start-heavy serverless platform for the **initial launch**.

---

## Recommendation summary

### Recommended low-cost stack

- **Frontend**: Vercel Hobby (free) — keeps marketing/traffic spikes off the VM
- **Backend API**: one AWS Lightsail Linux instance in Singapore
- **Database**: PostgreSQL on the same instance initially
- **Reverse proxy / TLS**: Caddy
- **DNS**: Cloudflare DNS (or Route 53 if you already use AWS DNS) — keep `api.*` as DNS-only (proxy OFF) so OPN webhooks reach you directly
- **OPN webhook endpoint**: served by the main FastAPI app on the same instance
- **Background executors**: Compose services on the same instance
- **Scheduled discovery**: cron or systemd timer on the same instance if needed

### Why Vercel for the frontend (not the in-Compose `web` service)

> **Deployment guide**: full Vercel setup procedure is in
> [`docs/VERCEL_DEPLOYMENT.md`](./VERCEL_DEPLOYMENT.md) (PR-D).
> Default `docker compose up -d` excludes the `web` service — pass
> `--profile single-host` to include it for single-host launches.


The production Compose file ships a `web` Next.js service for single-host *convenience*, but the production target is **Vercel**. A marketing push hits page views, not crawls — Vercel's free tier absorbs viral spikes without touching your VM. The in-Compose `web` is only suitable when you have not yet wired up Vercel.

### Recommended starting size

Lightsail Linux bundles (always verify current pricing at <https://aws.amazon.com/lightsail/pricing/> — AWS adjusts these):

| USD/mo | RAM | vCPU | SSD | Transfer | Fits this app? |
|---|---|---|---|---|---|
| $3.50 | 512 MB | 2 | 20 GB | 1 TB | ❌ OOMs on first crawl |
| $5 | 1 GB | 2 | 40 GB | 2 TB | ❌ Swap-thrashes |
| $7 | 2 GB | 2 | 60 GB | 3 TB | ⚠️ Tight at `worker_count=1` |
| **$12** | **4 GB** | **2** | **80 GB** | **4 TB** | ✅ **Cheapest viable** |
| **$24** | **8 GB** | **2** | **160 GB** | **5 TB** | ✅ **Headroom through `worker_count=4`** |
| $44 | 16 GB | 4 | 320 GB | 6 TB | Overkill for launch |

**Pick one of two**:

- **Cheapest viable launch**: **$12/month (4 GB / 2 vCPU)** — runs the stack at `EGP_DISCOVERY_WORKER_COUNT=1`. You will need to resize before ramping past 1 worker.
- **Recommended for ramp**: **$24/month (8 GB / 2 vCPU)** — buys you headroom through `worker_count=2 → 4` without a forced live migration. The extra ~฿420/month is cheap insurance against a viral marketing moment hitting an under-sized box.

**Region**: `ap-southeast-1` (Singapore) — closest to Thai customers and to gprocurement.go.th (~30–45 ms RTT).

**Why not the $3.50 / $5 / $7 bundles**: the API image excludes Chromium, Playwright,
and worker source, while the worker image contains Playwright and Chromium for the discovery
executor. This removes duplicate browser payload from the control plane, but it does not reduce
the live browser's peak memory requirement. A single Chromium process with a populated profile is
~500 MB RSS, and the rest of the stack (Postgres + API + executors + Caddy + optional in-Compose
Next.js) still lands around 1.5 GB. The $5 bundle (512 MB) OOM-kills on the first crawl and the $7
bundle (1 GB / 2 GB depending on AWS's current tiering) swap-thrashes.

If crawling bursts at `EGP_DISCOVERY_WORKER_COUNT=1` already pressure the box, move to the next size up before raising the worker count further.

### Cost in Thai Baht (for operators billing from Thailand)

Lightsail is billed **in USD globally** — Singapore region uses the same USD prices as US regions. Your Thai card issuer does the FX conversion.

Three layers of cost to budget for:

1. **Base USD**: bundle price (e.g., $12 or $24).
2. **Thai bank FX markup**: typically 1.0–2.5% on top of spot rate. Effective rate ~฿35.5 to ฿36.5 per USD (varies; check your card's terms).
3. **Thai VAT 7%**: only applies once your AWS account has a Thai tax ID attached (typically after registering a บริษัท จำกัด with the Revenue Department). Pre-registration, no VAT line on the AWS invoice. Once you cross ฿1.8M revenue and must file VAT returns, the 7% becomes input VAT you can claim back.

Approximate monthly cost at the time of writing:

| Bundle | USD | THB (no VAT, 1.5% FX markup) | THB (with 7% VAT) |
|---|---|---|---|
| $12 (4 GB) | $12 | **~฿426** | ~฿456 |
| $24 (8 GB) | $24 | **~฿853** | ~฿912 |

Add ~฿36/month amortised for a `.com` domain (~$12/year) and ~฿3/month for Cloudflare R2 backup storage. **Total fixed monthly floor**: approximately **฿470 (cheapest) or ฿890 (recommended)** before any per-transaction OPN/Stripe fees.

Annual fixed cost: **~฿5,600** (4 GB tier) or **~฿10,700** (8 GB tier).

---

## What this setup is good for

Use this setup when:

- you need a stable public HTTPS API cheaply
- you do not yet know real demand
- crawling is needed, but not as a 24/7 high-volume cluster
- you want the fewest moving parts for launch

Do **not** treat this as the final long-term architecture. It is the cheapest reasonable launch shape for the current repo.

---

## Deployment shape

```text
Users
  -> Vercel frontend
  -> api.yourdomain.com

api.yourdomain.com
  -> Caddy on Lightsail
  -> FastAPI app

background executors on the same VM
  -> webhook delivery executor
  -> discovery dispatch executor
  -> local spawned worker subprocesses
  -> local PostgreSQL

OPN webhook
  -> https://api.yourdomain.com/v1/billing/providers/opn/webhooks
```

---

## Hostname for OPN webhook

For this Lightsail path, the recommended production-style webhook endpoint is:

```text
https://api.yourdomain.com/v1/billing/providers/opn/webhooks
```

### How to get the hostname

1. buy a domain from any registrar you trust
2. point DNS for `api.yourdomain.com` to the Lightsail static IP
3. terminate HTTPS on the VM using Caddy + Let’s Encrypt
4. enter that HTTPS URL in the OPN dashboard

If you prefer a Lambda-only public webhook URL later, follow [`docs/AWS_LAMBDA_OPN_WEBHOOK.md`](AWS_LAMBDA_OPN_WEBHOOK.md).

---

## Step-by-step launch plan

## 1. Create the Lightsail instance

Create one Linux instance in the **ap-southeast-1 (Singapore)** region.

Suggested image:

- Ubuntu 22.04 or 24.04 LTS

Suggested bundle (see the table under "Recommended starting size" for the full comparison):

- **$12/month** (4 GB RAM, 2 vCPU, 80 GB SSD, 4 TB transfer) — cheapest viable, requires resize before `worker_count > 1`.
- **$24/month** (8 GB RAM, 2 vCPU, 160 GB SSD, 5 TB transfer) — recommended; covers ramp through `worker_count=4` without re-sizing.

Anything below the 4 GB tier will OOM under crawl load because of the bundled Chromium. Verify current bundle pricing at <https://aws.amazon.com/lightsail/pricing/> before purchasing — AWS adjusts these.

Also attach:

- **static IP** (free while attached)
- **automatic snapshots** (~$0.05 / GB / month)

---

## 2. Open required ports

Allow inbound traffic for:

- `22` SSH
- `80` HTTP
- `443` HTTPS

Do **not** expose PostgreSQL publicly.

---

## 3. Install runtime dependencies

On the instance install:

- Docker
- Docker Compose plugin
- git
- curl
- optional: `htop`, `jq`

Example high-level commands:

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl git
# then install Docker + compose plugin using Docker's official install steps
```

---

## 4. Clone the repo

```bash
git clone <your-repo-url> egp
cd egp
```

Create a deployment working directory for persistent data, e.g.:

```bash
mkdir -p .deploy/caddy .deploy/postgres .deploy/artifacts
```

The checked-in production Compose stack already expects Caddy config at:

- [`deploy/caddy/Caddyfile`](../deploy/caddy/Caddyfile)

---

## 5. Prepare environment variables

> **Source of truth**: the authoritative production env template is
> [`deploy/.env.production.example`](../deploy/.env.production.example). Copy
> it to your live env file and fill in the `CHANGE_ME_*` placeholders. The
> drift test `tests/operations/test_env_template.py` keeps the template in
> sync with code — any new `EGP_*` env var added in a future PR will fail
> CI unless it's also added to the template.
>
> **Secret rotation**: see [`docs/SECRET_ROTATION.md`](./SECRET_ROTATION.md)
> for per-secret Generate / Roll / Restart / Verify procedures.

```bash
# Copy the template, fill in the CHANGE_ME_* placeholders
sudo install -m 0600 deploy/.env.production.example /etc/egp/egp.env
sudo chown egp:egp /etc/egp/egp.env
sudo nano /etc/egp/egp.env
```

The legacy minimum-set below is preserved for reference but the full
template above is the canonical setup:

```env
DATABASE_URL=postgresql+psycopg://egp:strong_password@127.0.0.1:5432/egp
EGP_AUTH_REQUIRED=true
EGP_JWT_SECRET=replace_with_long_random_secret
EGP_JWT_ISSUER=https://issuer.example/egp-machine
EGP_JWT_AUDIENCE=egp-api-production
EGP_JWT_CLOCK_SKEW_SECONDS=30
EGP_PAYMENT_CALLBACK_SECRET=replace_with_long_random_secret
# --- Payment provider: pick ONE of (opn, stripe) ---
# OPN (Omise) — default for Thai company deployments. Stripe is an
# alternative; see docs/STRIPE_DEPLOYMENT.md for setup.
EGP_OPN_SECRET_KEY=skey_live_or_test_xxxxx
EGP_OPN_PUBLIC_KEY=pkey_live_or_test_xxxxx
EGP_OPN_WEBHOOK_SECRET=base64_webhook_secret_from_opn_dashboard
EGP_PAYMENT_PROVIDER=opn
# For Stripe instead, set EGP_PAYMENT_PROVIDER=stripe and add:
#   EGP_STRIPE_SECRET_KEY=sk_live_or_test_xxxxx
#   EGP_STRIPE_WEBHOOK_SECRET=whsec_xxxxx
#   EGP_STRIPE_PUBLISHABLE_KEY=pk_live_or_test_xxxxx
EGP_WEB_ALLOWED_ORIGINS=https://app.yourdomain.com,https://www.yourdomain.com
EGP_WEB_BASE_URL=https://app.yourdomain.com
NEXT_PUBLIC_EGP_API_BASE_URL=https://api.yourdomain.com
EGP_ARTIFACT_ROOT=/srv/egp/artifacts
EGP_BACKGROUND_RUNTIME_MODE=external
EGP_DISCOVERY_WORKER_COUNT=1
EGP_BROWSER_CDP_PORT_BASE=9222
EGP_BROWSER_CDP_PORT_RANGE=200
EGP_BROWSER_PROFILE_ROOT=/srv/egp/browser-profiles
```

### Notes

- Use **test** OPN keys first until live KYC clears on the OPN dashboard.
- If using SMTP / Resend / storage provider credentials, add them here too.
- Keep this file out of Git.

### Generating strong secrets

```bash
openssl rand -hex 32   # EGP_JWT_SECRET
openssl rand -hex 32   # EGP_PAYMENT_CALLBACK_SECRET
openssl rand -hex 32   # EGP_INTERNAL_WORKER_TOKEN
openssl rand -hex 24   # EGP_POSTGRES_PASSWORD
```

Each secret should be unique per environment. Never reuse dev secrets in production.

---

## 6. Run PostgreSQL locally on the same VM first

For the low-cost launch, run Postgres on the same machine.

That avoids paying separately for managed DB before product demand is known.

Recommended principles:

- bind PostgreSQL to localhost only
- persist data to disk
- take regular backups

You can run Postgres with Docker Compose or directly as a system package. Docker Compose is usually simpler to keep aligned with the rest of the stack.

---

## 7. Run the stack with the production Compose file

Use the checked-in single-host production-oriented Compose stack:

- [`docker-compose.yml`](../docker-compose.yml)

It includes:

- `postgres`
- `migrate`
- `api`
- `webhook-executor`
- `crawler-agent-inbox-executor`
- `discovery-executor`
- `web`
- `caddy`

> **Off-box crawling (temporary "www" setup):** the in-Compose `discovery-executor` crawls
> headless and is blocked by Cloudflare. To run the crawler on a real Mac instead, bring the
> stack up with `--scale discovery-executor=0` (plus the `docker-compose.pg-tunnel.yml` overlay)
> and follow [`docs/REMOTE_LOCAL_CRAWLER.md`](REMOTE_LOCAL_CRAWLER.md) (Track C).

The local development file is now separate and should not be used for production:

- [`docker-compose-localdev.yml`](../docker-compose-localdev.yml)

The stack uses separate runtime Dockerfiles:

- [`apps/api/Dockerfile`](../apps/api/Dockerfile)
- [`apps/worker/Dockerfile`](../apps/worker/Dockerfile)

The API image contains only the control-plane runtime. `discovery-executor` uses the worker image,
which also contains the API executor package plus the Playwright browser payload it dispatches.
Both images run as UID/GID `10001:10001`.

A typical launch command on the VM uses the release wrapper in promoted digest-pinned mode
(default fail-closed behavior) with the verified `release-manifest.json`, `promotion-receipt.json`,
and authenticated `promotion-authority.json` bundle:

```bash
./scripts/release_compose.sh \
  --release-manifest /path/to/release-manifest.json \
  --promotion-receipt /path/to/promotion-receipt.json \
  --promotion-authority /path/to/promotion-authority.json \
  --env-file /etc/egp/egp.env \
  up -d
```

For an explicitly segregated legacy source-build fallback (mutually exclusive with promoted
artifacts), pass `--allow-legacy-source-build`:

```bash
./scripts/release_compose.sh --allow-legacy-source-build --env-file /etc/egp/egp.env up -d --build
```

### Important runtime behavior from the codebase

The production-oriented Compose file runs background work outside the API process:

- `api` serves HTTP with `EGP_BACKGROUND_RUNTIME_MODE=external`
- `webhook-executor` runs `python -m egp_api.executors.webhook_delivery`
- `crawler-agent-inbox-executor` runs `python -m egp_api.executors.crawler_agent_results`
  (U7c result-inbox drain). It has no work while `EGP_CRAWLER_AGENT_PROTOCOL=off`, but it
  still **drains any already-accepted backlog** — turning ingress off must not strand
  results accepted while it was on. Rolling back past U7c: stop this service first, then
  restart with `--remove-orphans`, since a pre-U7c SHA does not define it.
  **From U8a this drain also sends customer-visible notifications** (in-app, email,
  webhook) for agent-sourced projects. Combined with the always-drain behaviour above,
  the first deploy carrying U8a can notify on a pre-U8a backlog. Run the backlog
  preflight in [`DEPLOYMENT.md`](DEPLOYMENT.md) — stop the service, count non-terminal
  `crawler_agent_results` rows, decide deliberately — before that deploy. Sent messages
  survive a rollback.
- `discovery-executor` runs `python -m egp_api.executors.discovery_dispatch`
- the discovery executor claims discovery jobs and spawns worker subprocesses locally

This avoids duplicate queue processing while keeping all services on one cheap host.

### Roll back the application release

PostgreSQL API startup requires the external background topology. During an incident, keep
`EGP_BACKGROUND_RUNTIME_MODE=external` and preserve the **GC-C1 completion-protocol safety fence**
(never roll back to a pre-GC-C1 release that can bypass or race the completion fence; if no
GC-C1-compatible previous release exists, hold `admissions_off` instead):

1. Verify the target rollback SHA has GC-C1 compatibility evidence (matching `backout.mode ==
   "c1_compatible_release"` in the active GC-C1 activation receipt). Otherwise, stop admissions
   (`admissions_off`) and do **not** downgrade across the GC-C1 boundary.
2. Stop the API and all executor services (including `crawler-agent-inbox-executor`):

```bash
docker compose --env-file /etc/egp/egp.env stop \
    api webhook-executor crawler-agent-inbox-executor discovery-executor
```

3. Check out the verified GC-C1-compatible previous release SHA and restart the topology:

```bash
git worktree add --detach ../egp-rollback <previous-c1-compatible-release-sha>
./scripts/release_compose.sh \
  --source-root ../egp-rollback \
  --release-manifest /path/to/rollback-release-manifest.json \
  --promotion-receipt /path/to/rollback-promotion-receipt.json \
  --promotion-authority /path/to/rollback-promotion-authority.json \
  --project-name egp \
  --env-file /etc/egp/egp.env \
  up -d api webhook-executor crawler-agent-inbox-executor discovery-executor
curl -fsS https://api.yourdomain.com/ready
git worktree remove ../egp-rollback
```

4. Re-verify post-backout readiness, migration checksum alignment (`/ready` HTTP 200), and
   `scripts/check_launch_gates.sh` against the active profile before reopening traffic.

The current release's wrapper stays available while it targets the detached rollback worktree. A
pre-wrapper revision is supported only when it still defines all five current Python services and
is GC-C1 compatible; the wrapper fails closed for a pre-U7c or otherwise incompatible topology.
Follow the historical image/digest procedure in [`DEPLOYMENT.md`](DEPLOYMENT.md#rollback) for
older targets only under an explicit `admissions_off` maintenance window. For a compatible target,
the wrapper overwrites any caller value with the exact clean rollback `HEAD` and fails before
Compose on source drift.

Do not enable embedded mode against PostgreSQL; startup rejects it to prevent duplicate queue
ownership.

---

## 8. Serve HTTPS with Caddy

Use Caddy in front of FastAPI.

Benefits:

- easiest TLS setup
- automatic Let’s Encrypt renewals
- simple reverse proxy config

Example Caddy concept:

```text
api.yourdomain.com {
    reverse_proxy 127.0.0.1:8000
}
```

Point DNS first, then start Caddy.

---

## 9. Point DNS

Create an `A` record:

- `api.yourdomain.com` -> Lightsail static IP

If your frontend is on Vercel, also point your frontend hostname there separately.

---

## 10. Apply database migrations

Before serving real traffic, apply migrations using the repo’s migration runner.

Use the same database URL the API will use.

---

## 11. Seed or create the first admin/owner user

After migrations have applied (step 10) and **before** the first end-user
login, run `scripts/seed_first_admin.py` exactly once to bootstrap the
tenant + owner account. The script is non-interactive and idempotent — a
re-run against a tenant that already has an admin exits 0 with
`status: already-seeded` and does not mutate state.

**Recommended (most secure):** read the password from stdin so it never
appears in process environment or shell history.

```bash
# Put the password in a root-only file first (mode 0600)
sudo install -m 0600 /dev/null /etc/egp/first-admin-password
sudo nano /etc/egp/first-admin-password   # type the password, save, exit

# Then pipe via stdin
sudo cat /etc/egp/first-admin-password | ./.venv/bin/python scripts/seed_first_admin.py \
    --tenant-name "Your Company" \
    --tenant-slug your-company \
    --admin-email admin@yourdomain.com \
    --admin-full-name "Admin User" \
    --database-url "$DATABASE_URL" \
    --password-stdin

# Securely delete the password file after the script succeeds
sudo shred -u /etc/egp/first-admin-password
```

> **Why not the env var path?** On Linux any process running as the same
> user (or root) can read another process's environment via
> `/proc/<pid>/environ`. The stdin path keeps the password off the process
> environment AND off shell history (the file path is in history, but its
> contents are not). The `EGP_FIRST_ADMIN_PASSWORD` env var path remains
> available as an automation fallback (CI runners, ansible) where the
> environment is already a trusted secret store.

**Important — refused inputs:** The script rejects `--password ...` on the
command line because argv leaks via `ps` and shell history. The script
refuses to start if you pass that flag.

**Output:** on success, the script prints a JSON record to stdout. Capture
`tenant_id` and `user_id` if you need them later (e.g. for billing record
setup):

```json
{"admin_count": 1, "admin_email": "admin@yourdomain.com",
 "status": "created", "tenant_id": "...", "tenant_slug": "your-company",
 "user_id": "..."}
```

**Rotation:** the admin's password is rotated via the regular auth UI
(self-service "change password") or by direct DB `UPDATE`. The bootstrap
script is one-shot only; running it again against the same tenant just
prints `status: already-seeded` with `admin_email: null` (info-leak
safety) and exits 0.

---

## 12. Bring up the observability overlay (optional but recommended)

After the promoted base stack is healthy, add Prometheus + Alertmanager +
Grafana via the opt-in monitoring overlay. All three services bind to
`127.0.0.1` only (`9090`, `9093`, `3000`); operators access them via SSH
tunnel.

```bash
# 1. Write EGP_METRICS_SCRAPE_TOKEN and validate/write private EGP_ALERT_WEBHOOK_URL without echo/disclosure
sudo install -m 0600 /dev/null /etc/egp/metrics-scrape.token
openssl rand -hex 32 | sudo tee /etc/egp/metrics-scrape.token >/dev/null

sudo python3 -c '
import getpass, os, sys
from pathlib import Path
from urllib.parse import urlparse

def fail() -> None:
    sys.exit("alert webhook URL preflight failed (input redacted)")

url = getpass.getpass("Enter private HTTPS alert webhook URL (hidden): ")
if not url or any(not (33 <= ord(c) <= 126) for c in url):
    fail()
if any(tok in url for tok in ("{{", "\x27", "$", "CHANGE_ME_")):
    fail()
try:
    u = urlparse(url)
    _ = u.port
except ValueError:
    fail()
if u.scheme != "https" or not u.hostname or "@" in u.netloc:
    fail()
if u.hostname.rstrip(".").lower().endswith(".invalid"):
    fail()
tmp = Path("/etc/egp/.alert-webhook.url.tmp")
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write(url + "\n")
os.replace(tmp, Path("/etc/egp/alert-webhook.url"))
print("alert webhook URL preflight + write OK")
' && {
  sudo sed -i '/^EGP_GRAFANA_ADMIN_PASSWORD=/d; /^EGP_METRICS_SCRAPE_TOKEN=/d; /^EGP_ALERT_WEBHOOK_URL=/d' /etc/egp/egp.env
  {
    printf 'EGP_GRAFANA_ADMIN_PASSWORD=%s\n' "$(openssl rand -hex 24)"
    printf 'EGP_METRICS_SCRAPE_TOKEN=%s\n' "$(sudo cat /etc/egp/metrics-scrape.token)"
    printf "EGP_ALERT_WEBHOOK_URL='%s'\n" "$(sudo cat /etc/egp/alert-webhook.url)"
  } | sudo tee -a /etc/egp/egp.env >/dev/null
}

# 2. If EGP_METRICS_SCRAPE_TOKEN was newly added or rotated, recreate ONLY api (--no-deps)
#    through the promoted release wrapper (include --with-pg-tunnel if running Track C):
./scripts/release_compose.sh \
  --release-manifest /path/to/release-manifest.json \
  --promotion-receipt /path/to/promotion-receipt.json \
  --promotion-authority /path/to/promotion-authority.json \
  --env-file /etc/egp/egp.env \
  up -d --no-deps --force-recreate api

# 3. Start ONLY the monitoring services (--no-deps) so promoted base services are never rebuilt/mutated:
docker compose --env-file /etc/egp/egp.env \
    -f docker-compose.yml \
    -f docker-compose.monitoring.yml \
    up -d --no-deps prometheus alertmanager grafana

# 4. Verify Prometheus and Alertmanager readiness (live external delivery is verified separately under OP-3)
docker compose --env-file /etc/egp/egp.env -f docker-compose.yml -f docker-compose.monitoring.yml \
    exec prometheus wget -qO- http://localhost:9090/-/ready
docker compose --env-file /etc/egp/egp.env -f docker-compose.yml -f docker-compose.monitoring.yml \
    exec alertmanager wget -qO- http://localhost:9093/-/ready
```

Reach Grafana, Prometheus, and Alertmanager from your laptop:
`ssh -L 3001:127.0.0.1:3000 -L 9090:127.0.0.1:9090 -L 9093:127.0.0.1:9093 user@host`,
then open `http://localhost:3001` (Grafana), `http://localhost:9090`
(Prometheus), or `http://localhost:9093` (Alertmanager).

Full runbook: [`docs/OBSERVABILITY.md`](./OBSERVABILITY.md). Secret
rotation: [`docs/SECRET_ROTATION.md`](./SECRET_ROTATION.md) §10. Resource
budget on a 4 GB Lightsail is ~450–625 MB extra. Drop retention to 7d if
needed; or use Grafana Cloud Free as an alternative (see runbook §4).

---

## 13. Configure OPN webhook

After HTTPS is live, set the OPN webhook URL to:

```text
https://api.yourdomain.com/v1/billing/providers/opn/webhooks
```

For detailed OPN/Lambda-specific notes, see [`docs/AWS_LAMBDA_OPN_WEBHOOK.md`](AWS_LAMBDA_OPN_WEBHOOK.md).

---

## Pre-ramp operational validation

After Compose is up and HTTPS is live, validate the release profile with the fail-closed launch
gate checker before exposing the URL publicly:

```bash
# Point at your running API; requires DATABASE_URL, authoritative runtime evidence,
# worker-originated metrics (--worker-metrics-url or --worker-metrics-file),
# explicit aggregate inflight cap, and a GC-C1 receipt.
# Because Caddy blocks public /metrics with HTTP 403, keep --live-url / --ready-url
# on the public API origin and pass a private Compose or SSH-tunneled --metrics-url
# together with --metrics-token-file (or EGP_METRICS_SCRAPE_TOKEN; never --metrics-token
# on argv).
# For warmed persistent crawler profiles (supervised-legacy), pass --profile-mode persistent
# and point EGP_BROWSER_PROFILE_ROOT / --profile-root at the persistent profile directory.
API_URL=https://api.yourdomain.com \
DATABASE_URL=postgresql://egp:...@127.0.0.1:5432/egp \
EGP_BROWSER_PROFILE_ROOT=/srv/egp/browser-profiles \
EGP_DISCOVERY_WORKER_COUNT=1 \
  ./scripts/check_launch_gates.sh \
    --profile supervised-legacy \
    --profile-mode persistent \
    --metrics-url http://127.0.0.1:8000/metrics \
    --metrics-token-file /etc/egp/metrics-scrape.token \
    --expected-release-sha <40-hex-release-sha> \
    --release-manifest /var/lib/egp/release-manifest.json \
    --runtime-evidence /var/lib/egp/runtime-evidence.json \
    --gc-c1-receipt /var/lib/egp/gc-c1-receipt.json \
    --target-deployment prod-lightsail-bkk \
    --worker-metrics-file /var/lib/egp/worker-metrics.prom \
    --max-concurrent-runs-cap 1
```

Every mandatory gate in the selected profile (`supervised-legacy` or `full-agent-beta`) MUST
return **PASS** (exit `0`). Any missing evidence, `UNKNOWN`, `SKIP`, or `FAIL` exits `1`; invalid
CLI arguments or profiles exit `2`. Cross-tenant verification runs the authoritative PostgreSQL 15
`python -m egp_db.tenant_integrity_audit` contract, and `--probe-admission` is strictly opt-in
(using `--bearer-file`, `EGP_PROBE_BEARER`, or `--bearer-stdin`, never `--bearer` on argv) and
executes only after all mandatory read-only gates pass. Note that the read-only checker validates
GC-C1 receipt integrity and deployment/manifest binding; preventing replay of a superseded receipt
still requires an authoritative external activation-state reference.

Before any ramp of `EGP_DISCOVERY_WORKER_COUNT` past 1, also run the Mode C dry run against a local stub:

```bash
python scripts/mode_c/egp_stub_server.py &           # terminal A
python scripts/mode_c/mode_c_full_run.py             # terminal B
python scripts/mode_c/circuit_open_smoke.py          # one-shot sanity
```

These exercise the production rate-limiter under sustained synthetic load without touching the real e-GP and prove the gates would be green at higher worker counts.

## Payment provider (OPN) cost and timeline

The Lightsail instance is the only fixed monthly cost. OPN/Omise charges per-transaction only and has no monthly fee, but two things deserve planning:

| Item | Detail |
|---|---|
| Account / monthly fee | ฿0 |
| PromptPay QR fee | 1.5% + ฿1.50 per transaction |
| Domestic credit/debit card | 3.65% + ฿10 per transaction |
| International cards | 4.65% + ฿10 per transaction |
| Settlement to Thai bank | T+1 to T+2 |
| **Live KYC timeline** | **5–10 business days** — start this concurrently with infrastructure provisioning |
| KYC documents | DBD certificate, director ID + selfie, bank statement, sample invoice |

Run with OPN **test** keys until live KYC clears, then swap `EGP_OPN_SECRET_KEY` / `EGP_OPN_PUBLIC_KEY` / `EGP_OPN_WEBHOOK_SECRET` to the live values. No code change is required.

**Effective revenue erosion** is ~1.6% (PromptPay-heavy mix) to ~4% (card-heavy mix). Plan pricing accordingly.

## How crawling runs on this setup

## Immediate / product-triggered crawl

This repo currently supports API-triggered discovery that spawns worker subprocesses locally.

That means:

- user creates or updates a profile / recrawl action
- the API queues discovery jobs
- the external discovery executor claims jobs
- the active discovery dispatch path spawns a worker subprocess per keyword

This behavior is already in the code. The checked-in Compose runtime now runs the dispatch loop as a separate always-on executor service while staying on the same VM.

## Scheduled crawl

For scheduled discovery, run a periodic command from the same VM using:

- cron, or
- systemd timer

This is the cheapest production-style scheduler for the current codebase.

### Recommendation

Start with **cron/systemd timer** instead of adding a second permanent worker host.

---

## What to avoid in this launch shape

Avoid these until demand is proven:

- separate ECS/Fargate API + worker services
- separate managed RDS if same-box Postgres is sufficient for now
- tunnel-based production webhooks
- Lambda + local DB proxy chain for the payment-critical path
- multi-node crawling infrastructure

---

## Operational cautions

This setup is intentionally cheap, so be explicit about tradeoffs.

### Risks you are accepting

- single VM = single point of failure
- Postgres and API share one box
- browser-heavy crawl bursts can contend with API resources
- manual backups / restore discipline are required

### Mitigations

- daily DB dumps to off-box storage
- monitor disk space
- monitor memory pressure during crawl bursts
- upgrade VM size early if browser tasks start starving API responsiveness

---

## Suggested upgrade path later

When traction is proven, migrate in this order:

1. **Off-box Postgres backups first** (Cloudflare R2 / Supabase Storage / S3) — single-VM Postgres with no off-box backup is one disk failure away from total data loss
2. **Raise `EGP_DISCOVERY_WORKER_COUNT`** from 1 → 2 → 4 once `scripts/check_launch_gates.sh` is consistently green and Mode C dry runs validate the new count
3. Move Postgres off-box (Supabase or RDS) when single-tenant query load begins to compete with API responsiveness
4. Split browser worker onto separate compute (Hetzner Singapore or a second Lightsail box) when crawl bursts at worker_count=4 start starving the API
5. Optionally move OPN webhook ingress to Lambda using [`docs/AWS_LAMBDA_OPN_WEBHOOK.md`](AWS_LAMBDA_OPN_WEBHOOK.md) if you want the payment-critical path isolated from the rest of the API surface
6. Later move API to ECS/Fargate if needed

That path keeps the initial launch cheap without locking you into the single-VM architecture forever.

### When to consider leaving Lightsail entirely

If your monthly bill on Lightsail exceeds **~$60** (two $24 instances + automatic snapshots + extra storage), it is usually cheaper at that point to:

- **Hetzner Cloud Singapore CPX31**: ~$14–16/month for 4 GB / 4 vCPU / 160 GB NVMe / 20 TB transfer — same Singapore region, ~40% cheaper at higher specs, EUR billing
- **Bangkok-local IDC** (True IDC, INET, NTT): ~$42–84/month at similar specs, but ~5 ms RTT to gprocurement.go.th (vs. ~30–45 ms from Singapore) — worth it only when crawler latency becomes a real bottleneck

Both migrations are a one-day job: `pg_dump`, `git pull`, `docker compose up`, repoint DNS. The Compose file is the only deployment unit, so there is no vendor lock-in cost being captured.

---

## Decision rule

Choose this guide when:

- you want the **lowest reasonable cash burn**
- you need **stable HTTPS** for OPN now
- you want to launch with the **fewest code changes**
- you accept a simple single-node architecture temporarily

Choose the Lambda-only webhook guide when:

- you want the webhook endpoint isolated from the main API surface
- you already have a reachable hosted database
- you are comfortable with AWS SAM and Lambda deployment flow
