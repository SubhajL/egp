#!/usr/bin/env python3
"""Safety guard for Track C — the local Mac crawler pointed at PRODUCTION.

See ``docs/REMOTE_LOCAL_CRAWLER.md`` and ``TRACKS.md``. ``scripts/run_local.sh``
(Track A) refuses to touch anything but ``localhost:5434``; this guard is the
deliberate inverse — it REFUSES to run unless the operator has explicitly
acknowledged production and every safety rail is in place:

  * production acknowledgement token present,
  * worker events posted to the API over **https**,
  * artifacts written to an API-served object store — Cloudflare R2 (s3
    backend) or Supabase — never local files the API can't serve,
  * a real warmed **persistent single-flight** Chrome profile, outside synced
    folders,
  * the database target is a legitimate prod connection — an SSH-tunnel
    loopback port (Topology A) or a TLS Supabase URL (Topology B) — and NEVER
    the localdev ``localhost:5434`` database.

Pure functions take a plain ``Mapping`` so they are unit-testable; ``main``
loads ``--env-file`` via the strict ``parse_env_file`` (NO shell evaluation) or
falls back to ``os.environ``. The bash wrapper never ``source``s the env file.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import math
import os
import shlex
import sys
import time
from urllib.parse import parse_qs, urlsplit

from egp_db.db_utils import normalize_database_url
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

PRODUCTION_ACK_VALUE = "I_UNDERSTAND_THIS_WRITES_PRODUCTION"
LOCALDEV_DB_PORT = 5434
DEFAULT_TUNNEL_LOCAL_PORT = 15432
_PLACEHOLDER_MARKER = "CHANGE_ME"
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_TLS_SSLMODES = frozenset({"require", "verify-ca", "verify-full"})
_SYNC_FOLDER_MARKERS = (
    "onedrive",
    "icloud",
    "dropbox",
    "google drive",
    "library/mobile documents",
)


class RemoteCrawlGuardError(RuntimeError):
    """Raised when the remote-crawl environment is unsafe to run."""


@dataclass(frozen=True, slots=True)
class DatabaseReadinessResult:
    ready: bool
    attempts: int
    elapsed_seconds: float


def _probe_database_once(database_url: str, timeout_seconds: float) -> None:
    url = make_url(normalize_database_url(database_url))
    connect_args: dict[str, object] = {}
    if url.get_backend_name().startswith("postgresql"):
        connect_args["connect_timeout"] = max(
            1,
            int(math.ceil(max(0.001, timeout_seconds))),
        )
    engine = create_engine(url, future=True, connect_args=connect_args)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1")).scalar_one()
    finally:
        engine.dispose()


def probe_database_until_ready(
    database_url: str,
    *,
    timeout_seconds: float,
    poll_interval_seconds: float,
    probe: Callable[[str, float], None] = _probe_database_once,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> DatabaseReadinessResult:
    """Wait within a fixed budget and never echo a URL or driver exception."""

    timeout = float(timeout_seconds)
    interval = float(poll_interval_seconds)
    if (
        not math.isfinite(timeout)
        or not math.isfinite(interval)
        or timeout <= 0
        or interval <= 0
    ):
        raise ValueError(
            "database wait timeout and poll interval must be positive finite values"
        )
    started_at = monotonic()
    attempts = 0
    while True:
        elapsed = max(0.0, monotonic() - started_at)
        if elapsed >= timeout:
            raise RemoteCrawlGuardError(
                "database did not become ready within "
                f"{timeout:.3f}s after {attempts} attempt(s); "
                "verify the SSH tunnel and production database service"
            )
        remaining = max(0.0, timeout - elapsed)
        attempts += 1
        try:
            probe(database_url, max(0.001, min(5.0, remaining)))
        except Exception:
            elapsed = max(0.0, monotonic() - started_at)
            if elapsed >= timeout:
                raise RemoteCrawlGuardError(
                    "database did not become ready within "
                    f"{timeout:.3f}s after {attempts} attempt(s); "
                    "verify the SSH tunnel and production database service"
                ) from None
            sleep(min(interval, timeout - elapsed))
            continue
        elapsed = max(0.0, monotonic() - started_at)
        if elapsed > timeout:
            raise RemoteCrawlGuardError(
                "database did not become ready within "
                f"{timeout:.3f}s after {attempts} attempt(s); "
                "verify the SSH tunnel and production database service"
            )
        return DatabaseReadinessResult(
            ready=True,
            attempts=attempts,
            elapsed_seconds=elapsed,
        )


def _coerce_port(value: str) -> int | None:
    """Return an int port if ``value`` is a valid 1..65535 port, else ``None``."""
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def _expected_tunnel_local_port(config: Mapping[str, str]) -> int:
    return (
        _coerce_port(_get(config, "EGP_REMOTECRAWL_TUNNEL_LOCAL_PORT"))
        or DEFAULT_TUNNEL_LOCAL_PORT
    )


def parse_env_file(path: str | os.PathLike[str]) -> dict[str, str]:
    """Parse a strict ``KEY=value`` dotenv file with NO shell expansion.

    Blank lines and ``#`` comments are ignored. A leading ``export`` is
    stripped. Surrounding single/double quotes are removed; ``${...}`` and
    ``$(...)`` are preserved verbatim (never expanded).
    """
    result: dict[str, str] = {}
    with open(path, encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export ") :].strip()
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                value = value[1:-1]
            if key:
                result[key] = value
    return result


def _get(config: Mapping[str, str], key: str) -> str:
    return str(config.get(key, "") or "").strip()


def _is_truthy(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _validate_artifact_store(config: Mapping[str, str]) -> list[str]:
    """Require an artifact store the Lightsail API can serve to the UI.

    Accepts ``s3`` (Cloudflare R2 — the chosen default) or ``supabase``; rejects
    ``local`` (files on this Mac are unreachable by the API). For ``s3`` the R2
    endpoint + bucket + credentials + ``AWS_DEFAULT_REGION`` must be present so
    boto3 talks to R2 and signs download URLs with SigV4 (``AWS_REGION=auto``
    alone yields SigV2, which R2 rejects).
    """
    problems: list[str] = []
    backend = _get(config, "EGP_ARTIFACT_STORE").lower()
    if backend == "s3":
        if not (_get(config, "S3_BUCKET") or _get(config, "AWS_S3_BUCKET")):
            problems.append("s3 artifact store requires S3_BUCKET (or AWS_S3_BUCKET)")
        endpoint = _get(config, "AWS_ENDPOINT_URL_S3") or _get(
            config, "AWS_ENDPOINT_URL"
        )
        if not endpoint:
            problems.append(
                "s3 artifact store requires AWS_ENDPOINT_URL_S3 (the Cloudflare R2 "
                "endpoint, e.g. https://<account>.r2.cloudflarestorage.com) — "
                "otherwise boto3 talks to AWS, not R2"
            )
        elif ".r2.cloudflarestorage.com" not in endpoint.lower():
            problems.append(
                "AWS_ENDPOINT_URL_S3 must be a Cloudflare R2 endpoint "
                "(*.r2.cloudflarestorage.com) for Track C — refusing a non-R2 endpoint "
                f"({endpoint!r})"
            )
        if _is_truthy(_get(config, "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS")):
            problems.append(
                "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS must not be truthy — it makes "
                "boto3 ignore the R2 endpoint and silently talk to AWS"
            )
        if not _get(config, "AWS_ACCESS_KEY_ID"):
            problems.append("s3 artifact store requires AWS_ACCESS_KEY_ID")
        if not _get(config, "AWS_SECRET_ACCESS_KEY"):
            problems.append("s3 artifact store requires AWS_SECRET_ACCESS_KEY")
        if not _get(config, "AWS_DEFAULT_REGION"):
            problems.append(
                "s3 artifact store requires AWS_DEFAULT_REGION (set 'auto' for R2) — "
                "it forces SigV4 presigned URLs; AWS_REGION alone yields SigV2 that R2 rejects"
            )
    elif backend == "supabase":
        for supabase_key in (
            "SUPABASE_URL",
            "SUPABASE_SERVICE_ROLE_KEY",
            "SUPABASE_STORAGE_BUCKET",
        ):
            if not _get(config, supabase_key):
                problems.append(
                    f"{supabase_key} is required for Supabase artifact storage"
                )
    else:
        problems.append(
            "EGP_ARTIFACT_STORE must be 's3' (Cloudflare R2 / S3-compatible) or "
            "'supabase' so artifacts land in a store the API serves — not local "
            "files on this Mac"
        )
    return problems


def validate_remote_crawl_env(config: Mapping[str, str]) -> list[str]:
    """Return a list of safety problems with the non-DB environment (empty=ok)."""
    problems: list[str] = []

    if _get(config, "EGP_REMOTECRAWL_PRODUCTION_ACK") != PRODUCTION_ACK_VALUE:
        problems.append(
            "missing/invalid EGP_REMOTECRAWL_PRODUCTION_ACK "
            f"(must equal {PRODUCTION_ACK_VALUE!r} to acknowledge writing PRODUCTION)"
        )

    api_base = _get(config, "EGP_INTERNAL_API_BASE_URL")
    if not api_base.startswith("https://"):
        problems.append(
            "EGP_INTERNAL_API_BASE_URL must be an https:// URL "
            "(worker events cross the public internet to the control-plane)"
        )

    problems.extend(_validate_artifact_store(config))

    if not _get(config, "EGP_BROWSER_CHROME_PATH"):
        problems.append(
            "EGP_BROWSER_CHROME_PATH must point at real Google Chrome "
            "(only a real warmed browser clears Cloudflare Turnstile)"
        )

    if _get(config, "EGP_BROWSER_PROFILE_MODE").lower() != "persistent":
        problems.append(
            "EGP_BROWSER_PROFILE_MODE must be 'persistent' (a warmed profile is "
            "required to pass attestation)"
        )
    profile_dir = _get(config, "EGP_BROWSER_PERSISTENT_PROFILE_DIR")
    if not profile_dir:
        problems.append(
            "EGP_BROWSER_PERSISTENT_PROFILE_DIR is required when profile mode is persistent"
        )
    else:
        lowered = profile_dir.lower()
        marker = next((m for m in _SYNC_FOLDER_MARKERS if m in lowered), None)
        if marker is not None:
            problems.append(
                f"EGP_BROWSER_PERSISTENT_PROFILE_DIR is inside a synced folder ({marker!r}); "
                "browser profiles corrupt there — move it outside OneDrive/iCloud/Dropbox"
            )

    if _get(config, "EGP_DISCOVERY_WORKER_COUNT") != "1":
        problems.append(
            "EGP_DISCOVERY_WORKER_COUNT must be 1 — a single warmed persistent "
            "profile is single-flight (one browser at a time)"
        )

    if not _get(config, "EGP_INTERNAL_WORKER_TOKEN"):
        problems.append(
            "EGP_INTERNAL_WORKER_TOKEN is required — the API rejects worker event "
            "ingestion (/internal/worker/*) without it"
        )

    for port_key in (
        "EGP_REMOTECRAWL_TUNNEL_LOCAL_PORT",
        "EGP_REMOTECRAWL_TUNNEL_REMOTE_PORT",
    ):
        raw_port = _get(config, port_key)
        if raw_port and _coerce_port(raw_port) is None:
            problems.append(f"{port_key} must be an integer in 1..65535")

    from egp_db.pilot_admission import resolve_discovery_admission_policy_from_env

    try:
        pilot_policy = resolve_discovery_admission_policy_from_env(config)
    except RuntimeError as exc:
        problems.append(str(exc))
    else:
        if pilot_policy.is_pilot_mode:
            raw_proto = _get(config, "EGP_CRAWLER_AGENT_PROTOCOL").lower()
            if raw_proto and raw_proto != "off":
                problems.append(
                    "EGP_CRAWLER_AGENT_PROTOCOL must be 'off' when EGP_PILOT_EXPOSURE_MODE is active"
                )

    # No required value may still hold a copy-the-template placeholder.
    for key, value in config.items():
        if _PLACEHOLDER_MARKER in str(value):
            problems.append(
                f"{key} still contains a {_PLACEHOLDER_MARKER} placeholder — fill it in"
            )

    return problems


def validate_database_topology(config: Mapping[str, str]) -> list[str]:
    """Return DB-target safety problems (empty=ok).

    Accepts an SSH-tunnel loopback port (Topology A) or a TLS Supabase URL
    (Topology B). Always refuses the localdev ``localhost:5434`` database and
    any plaintext remote connection.
    """
    database_url = _get(config, "DATABASE_URL")
    if not database_url:
        return ["DATABASE_URL is required"]

    try:
        parts = urlsplit(database_url)
        port = parts.port  # may raise ValueError on a malformed port
    except ValueError:
        return ["DATABASE_URL has an invalid port"]
    host = (parts.hostname or "").lower()
    query = parse_qs(parts.query)
    sslmode = (query.get("sslmode", [""])[0] or "").lower()

    if not host:
        return [
            "DATABASE_URL must specify a host — refusing a socket/host-less connection"
        ]

    if host in _LOOPBACK_HOSTS:
        if port == LOCALDEV_DB_PORT:
            return [
                f"DATABASE_URL points at the localdev database (localhost:{LOCALDEV_DB_PORT}); "
                "Track C must target PRODUCTION via the SSH tunnel, never localdev"
            ]
        if port is None:
            return [
                "loopback DATABASE_URL must include an explicit port (the SSH tunnel local port)"
            ]
        expected = _expected_tunnel_local_port(config)
        if port != expected:
            return [
                f"loopback DATABASE_URL port {port} must equal the SSH tunnel local port "
                f"{expected} (EGP_REMOTECRAWL_TUNNEL_LOCAL_PORT) — refusing an unexpected local DB"
            ]
        # Loopback on the configured tunnel port == the SSH tunnel to Lightsail Postgres.
        return []

    # Non-loopback host == direct remote DB (Topology B / Supabase) — require TLS.
    if sslmode not in _TLS_SSLMODES:
        return [
            "direct remote DATABASE_URL must use sslmode=require (or stricter) — "
            "refusing to send production credentials in plaintext"
        ]
    return []


def build_ssh_tunnel_command(config: Mapping[str, str]) -> list[str]:
    """Return the ``ssh -N -L`` argv that forwards prod Postgres to this Mac.

    Reads ``EGP_REMOTECRAWL_SSH_HOST`` plus optional local/remote tunnel ports
    (default 15432). The forward stays bound to loopback on both ends.
    """
    ssh_host = _get(config, "EGP_REMOTECRAWL_SSH_HOST")
    if not ssh_host:
        raise RemoteCrawlGuardError(
            "EGP_REMOTECRAWL_SSH_HOST is required to build the tunnel command"
        )
    local_port = _coerce_port(
        _get(config, "EGP_REMOTECRAWL_TUNNEL_LOCAL_PORT")
        or str(DEFAULT_TUNNEL_LOCAL_PORT)
    )
    remote_port = _coerce_port(
        _get(config, "EGP_REMOTECRAWL_TUNNEL_REMOTE_PORT")
        or str(DEFAULT_TUNNEL_LOCAL_PORT)
    )
    if local_port is None or remote_port is None:
        raise RemoteCrawlGuardError(
            "EGP_REMOTECRAWL_TUNNEL_LOCAL_PORT / _REMOTE_PORT must be integers in 1..65535"
        )
    return [
        "ssh",
        "-N",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=3",
        "-L",
        f"{local_port}:127.0.0.1:{remote_port}",
        ssh_host,
    ]


def require_safe_remote_crawl(config: Mapping[str, str]) -> None:
    """Raise ``RemoteCrawlGuardError`` if the environment is unsafe to run."""
    problems = validate_remote_crawl_env(config) + validate_database_topology(config)
    if problems:
        raise RemoteCrawlGuardError(
            "refusing to start remote crawler — "
            + str(len(problems))
            + " problem(s):\n  - "
            + "\n  - ".join(problems)
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Guard the Track C remote crawler.")
    parser.add_argument(
        "command",
        choices=(
            "check",
            "tunnel-cmd",
            "tunnel-exec",
            "print-env",
            "wait-database",
        ),
        nargs="?",
        default="check",
        help=(
            "check: validate env (default). tunnel-cmd: print the ssh tunnel command. "
            "tunnel-exec: validate then exec the ssh tunnel. print-env: validate then "
            "emit NUL-delimited KEY=VALUE for safe export. wait-database: validate then "
            "probe database readiness within a fixed timeout."
        ),
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="Strict dotenv file to load (no shell expansion). Defaults to the process env.",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=60.0,
        help="Bounded wait budget for wait-database (default: 60).",
    )
    parser.add_argument(
        "--poll-interval-seconds",
        type=float,
        default=1.0,
        help="Retry interval for wait-database (default: 1).",
    )
    return parser


def _resolve_config(
    args: argparse.Namespace, env: Mapping[str, str] | None
) -> dict[str, str]:
    if env is not None:
        return dict(env)
    if args.env_file:
        return parse_env_file(args.env_file)
    return dict(os.environ)


def main(argv: list[str] | None = None, *, env: Mapping[str, str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    config = _resolve_config(args, env)

    if args.command == "tunnel-cmd":
        try:
            command = build_ssh_tunnel_command(config)
        except RemoteCrawlGuardError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(shlex.join(command))
        return 0

    # check / tunnel-exec / print-env all require a safe environment first.
    try:
        require_safe_remote_crawl(config)
    except RemoteCrawlGuardError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.command == "print-env":
        # NUL-delimited KEY=VALUE so the wrapper can export without shell eval.
        sys.stdout.write("".join(f"{key}={value}\0" for key, value in config.items()))
        return 0

    if args.command == "wait-database":
        try:
            result = probe_database_until_ready(
                _get(config, "DATABASE_URL"),
                timeout_seconds=args.timeout_seconds,
                poll_interval_seconds=args.poll_interval_seconds,
            )
        except (RemoteCrawlGuardError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(
            "database-ready "
            f"attempts={result.attempts} "
            f"elapsed_seconds={result.elapsed_seconds:.3f}"
        )
        return 0

    if args.command == "tunnel-exec":
        command = build_ssh_tunnel_command(config)
        merged_env = {**os.environ, **config}
        os.execvpe(command[0], command, merged_env)  # replaces this process
        return 0  # unreachable

    print("remote-crawl guard: OK (environment is safe to crawl PRODUCTION)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
