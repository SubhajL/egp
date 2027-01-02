"""API configuration helpers."""

from __future__ import annotations

import ipaddress
import math
import os
from pathlib import Path
import re
from typing import Literal
from urllib.parse import urlsplit

from egp_db.db_utils import is_sqlite_url, normalize_uuid_string
from egp_notifications.service import SmtpConfig

PilotExposureMode = Literal["off", "shared_operator_only", "isolated_invited"]
_PILOT_EMAIL_RE = re.compile(
    r"^[a-z0-9!#$%&'*+/=?^_`{|}~-]+"
    r"(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*@"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z]{2,63}$"
)

BackgroundRuntimeMode = Literal["embedded", "external"]


def get_background_runtime_mode(
    override: str | None = None,
) -> BackgroundRuntimeMode:
    if override is not None:
        raw = override.strip().lower()
    else:
        raw = os.getenv("EGP_BACKGROUND_RUNTIME_MODE", "embedded").strip().lower()
    if not raw:
        return "embedded"
    if raw in {"embedded", "external"}:
        return raw
    raise RuntimeError("EGP_BACKGROUND_RUNTIME_MODE must be one of: embedded, external")


CrawlerAgentProtocol = Literal["off", "shadow"]


def get_crawler_agent_protocol(
    override: str | None = None,
) -> CrawlerAgentProtocol:
    """Resolve the crawler-agent contract mode.

    Defaults to ``off`` so the V1 agent endpoints ship dark: they authenticate
    but refuse work until an operator explicitly opts in. ``primary`` is
    explicitly rejected while V1 crawler-agent primary execution is contained.
    """

    if override is not None:
        raw = override.strip().lower()
    else:
        raw = os.getenv("EGP_CRAWLER_AGENT_PROTOCOL", "off").strip().lower()
    if not raw:
        return "off"
    if raw == "primary":
        raise RuntimeError(
            "EGP_CRAWLER_AGENT_PROTOCOL=primary is disabled: "
            "V1 crawler-agent primary execution is contained until V2"
        )
    if raw in {"off", "shadow"}:
        return raw
    raise RuntimeError("EGP_CRAWLER_AGENT_PROTOCOL must be one of: off, shadow")


def get_verified_artifact_serving_enforced(
    override: bool | str | None = None,
) -> bool:
    """Resolve whether verified artifact serving enforcement is active (C1-E).

    Defaults to ``True`` so unverified/tampered artifacts are never served as
    approved. Setting ``EGP_VERIFIED_ARTIFACT_SERVING_ENFORCED=false`` enables
    the documented legacy serving rollback path; malformed values fail closed
    at startup with ``RuntimeError``.
    """

    if override is not None:
        if isinstance(override, bool):
            return override
        raw = str(override).strip().lower()
    else:
        raw = os.getenv("EGP_VERIFIED_ARTIFACT_SERVING_ENFORCED", "true").strip().lower()
    if not raw:
        return True
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise RuntimeError("EGP_VERIFIED_ARTIFACT_SERVING_ENFORCED must be a boolean (true/false)")


def get_public_signup_enabled(
    override: bool | str | None = None,
) -> bool:
    """Resolve whether public self-registration is enabled (default-deny: False)."""

    if override is not None:
        if isinstance(override, bool):
            return override
        raw_input = str(override)
    else:
        env_value = os.getenv("EGP_PUBLIC_SIGNUP_ENABLED")
        if env_value is None:
            return False
        raw_input = env_value
    if raw_input == "":
        return False
    raw = raw_input.strip().lower()
    if not raw:
        raise RuntimeError("EGP_PUBLIC_SIGNUP_ENABLED must be a boolean (true/false)")
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise RuntimeError("EGP_PUBLIC_SIGNUP_ENABLED must be a boolean (true/false)")


def get_pilot_exposure_mode(
    override: str | None = None,
) -> PilotExposureMode:
    """Resolve the pilot exposure mode (off | shared_operator_only | isolated_invited)."""

    if override is not None:
        raw_input = str(override)
    else:
        env_value = os.getenv("EGP_PILOT_EXPOSURE_MODE")
        if env_value is None:
            return "off"
        raw_input = env_value
    if raw_input == "":
        return "off"
    raw = raw_input.strip().lower()
    if not raw:
        raise RuntimeError(
            "EGP_PILOT_EXPOSURE_MODE must be one of: off, shared_operator_only, isolated_invited"
        )
    if raw in {"off", "shared_operator_only", "isolated_invited"}:
        return raw  # type: ignore[return-value]
    raise RuntimeError(
        "EGP_PILOT_EXPOSURE_MODE must be one of: off, shared_operator_only, isolated_invited"
    )


def get_pilot_allowed_tenant_ids(
    override: list[str] | tuple[str, ...] | frozenset[str] | str | None = None,
) -> frozenset[str]:
    """Parse and validate comma-separated pilot allowlisted tenant UUIDs."""

    if override is None:
        raw_items = [
            part.strip()
            for part in os.getenv("EGP_PILOT_ALLOWED_TENANT_IDS", "").split(",")
            if part.strip()
        ]
    elif isinstance(override, str):
        raw_items = [part.strip() for part in override.split(",") if part.strip()]
    else:
        raw_items = [str(part).strip() for part in override if str(part).strip()]

    normalized: list[str] = []
    for item in raw_items:
        try:
            normalized.append(normalize_uuid_string(item))
        except (TypeError, ValueError) as exc:
            raise RuntimeError("EGP_PILOT_ALLOWED_TENANT_IDS must contain valid UUIDs") from exc
    return frozenset(normalized)


def get_pilot_invited_user_emails(
    override: list[str] | tuple[str, ...] | frozenset[str] | str | None = None,
) -> frozenset[str]:
    """Parse and validate comma-separated pilot invited user email addresses."""

    if override is None:
        raw_items = [
            part.strip()
            for part in os.getenv("EGP_PILOT_INVITED_USER_EMAILS", "").split(",")
            if part.strip()
        ]
    elif isinstance(override, str):
        raw_items = [part.strip() for part in override.split(",") if part.strip()]
    else:
        raw_items = [str(part).strip() for part in override if str(part).strip()]

    normalized: list[str] = []
    for item in raw_items:
        candidate = item.strip().lower()
        if (
            not candidate
            or "*" in candidate
            or any(ord(ch) <= 32 or 127 <= ord(ch) <= 159 for ch in candidate)
            or not _PILOT_EMAIL_RE.fullmatch(candidate)
            or ".." in candidate
        ):
            raise RuntimeError(
                "EGP_PILOT_INVITED_USER_EMAILS must contain valid non-wildcard email addresses"
            )
        normalized.append(candidate)
    return frozenset(normalized)


def validate_background_runtime_topology(
    *,
    database_url: str,
    background_runtime_mode: BackgroundRuntimeMode,
) -> BackgroundRuntimeMode:
    """Reject the in-process background topology for PostgreSQL deployments."""

    if not is_sqlite_url(database_url) and background_runtime_mode != "external":
        raise RuntimeError(
            "PostgreSQL requires EGP_BACKGROUND_RUNTIME_MODE=external; "
            "embedded background execution is supported only for SQLite"
        )
    return background_runtime_mode


def get_discovery_worker_count(override: int | str | None = None) -> int:
    """Return the bounded discovery-dispatch worker count."""

    if override is None:
        raw: int | str = os.getenv("EGP_DISCOVERY_WORKER_COUNT", "1")
    else:
        raw = override
    try:
        worker_count = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise RuntimeError("EGP_DISCOVERY_WORKER_COUNT must be a positive integer") from exc
    if worker_count < 1:
        raise RuntimeError("EGP_DISCOVERY_WORKER_COUNT must be a positive integer")
    return worker_count


def get_discovery_lease_seconds(
    override: float | str | None = None,
) -> float:
    """Return the renewable discovery claim duration."""

    return _get_positive_float_env(
        name="EGP_DISCOVERY_LEASE_SECONDS",
        default=60.0,
        override=override,
    )


def get_discovery_lease_heartbeat_seconds(
    override: float | str | None = None,
    *,
    lease_seconds: float | None = None,
) -> float:
    """Return the renewal interval, which must stay below lease expiry."""

    heartbeat_seconds = _get_positive_float_env(
        name="EGP_DISCOVERY_LEASE_HEARTBEAT_SECONDS",
        default=20.0,
        override=override,
    )
    resolved_lease_seconds = (
        get_discovery_lease_seconds() if lease_seconds is None else float(lease_seconds)
    )
    if heartbeat_seconds >= resolved_lease_seconds:
        raise RuntimeError(
            "EGP_DISCOVERY_LEASE_HEARTBEAT_SECONDS must be less than EGP_DISCOVERY_LEASE_SECONDS"
        )
    return heartbeat_seconds


def get_crawler_heartbeat_stale_after_seconds(
    override: float | str | None = None,
) -> float:
    """Return when an external crawler heartbeat becomes an offline blocker."""

    return _get_positive_float_env(
        name="EGP_CRAWLER_HEARTBEAT_STALE_AFTER_SECONDS",
        default=90.0,
        override=override,
    )


def get_crawler_agent_inbox_stale_after_seconds(
    override: float | str | None = None,
) -> float:
    """Return when the inbox processor's heartbeat means it is no longer draining.

    Read by the **API** process, which derives health, not by the processor that
    writes the heartbeat — so it needs its own entry in the API's environment
    block, separate from the processor's heartbeat cadence.

    Default is deliberately well above the drain loop's 5s idle poll, so a slow
    iteration or a brief database blip does not read as wedged.
    """

    return _get_positive_float_env(
        name="EGP_CRAWLER_AGENT_INBOX_STALE_AFTER_SECONDS",
        default=120.0,
        override=override,
    )


def get_crawler_heartbeat_interval_seconds(
    override: float | str | None = None,
) -> float:
    """Return the minimum interval between unchanged agent heartbeats."""

    return _get_positive_float_env(
        name="EGP_CRAWLER_HEARTBEAT_INTERVAL_SECONDS",
        default=30.0,
        override=override,
    )


def _get_positive_int_env(
    *,
    name: str,
    default: int,
    override: int | str | None = None,
) -> int:
    if override is None:
        raw: int | str = os.getenv(name, str(default))
    else:
        raw = override
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{name} must be a positive integer") from exc
    if value < 1:
        raise RuntimeError(f"{name} must be a positive integer")
    return value


def _get_nonnegative_int_env(
    *,
    name: str,
    default: int,
    override: int | str | None = None,
) -> int:
    if override is None:
        raw: int | str = os.getenv(name, str(default))
    else:
        raw = override
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{name} must be a non-negative integer") from exc
    if value < 0:
        raise RuntimeError(f"{name} must be a non-negative integer")
    return value


def _get_positive_float_env(
    *,
    name: str,
    default: float,
    override: float | str | None = None,
) -> float:
    if override is None:
        raw: float | str = os.getenv(name, str(default))
    else:
        raw = override
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{name} must be a positive number") from exc
    if not math.isfinite(value) or value <= 0:
        raise RuntimeError(f"{name} must be a positive finite number")
    return value


def _get_nonnegative_float_env(
    *,
    name: str,
    default: float,
    override: float | str | None = None,
) -> float:
    if override is None:
        raw: float | str = os.getenv(name, str(default))
    else:
        raw = override
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{name} must be a non-negative number") from exc
    if not math.isfinite(value) or value < 0:
        raise RuntimeError(f"{name} must be a non-negative finite number")
    return value


ExpectedExecutorTopologyProfile = Literal[
    "supervised_legacy",
    "supervised_legacy_pilot",
    "container_local",
    "embedded_local",
]


def get_metrics_scrape_token(override: str | None = None) -> str | None:
    """Resolve dedicated monitoring-only Bearer token for ``/metrics`` scrapes.

    Returns ``None`` when unset/empty (endpoint fails closed with HTTP 503).
    Rejects ``CHANGE_ME*`` placeholders or whitespace/control characters at
    startup so template placeholders can never become live credentials.
    """

    raw = (
        override
        if override is not None
        else os.getenv("EGP_METRICS_SCRAPE_TOKEN", "")
    )
    value = str(raw).strip()
    if not value:
        return None
    if value.upper().startswith("CHANGE_ME"):
        raise RuntimeError(
            "EGP_METRICS_SCRAPE_TOKEN must not use a CHANGE_ME placeholder value"
        )
    if any(not (0x21 <= ord(ch) <= 0x7E) or ch == "," for ch in value):
        raise RuntimeError(
            "EGP_METRICS_SCRAPE_TOKEN must use printable ASCII characters "
            "without whitespace, commas, or control characters"
        )
    return value


def get_expected_executor_topology(
    override: str | None = None,
) -> ExpectedExecutorTopologyProfile | None:
    """Resolve the explicit expected executor topology profile if configured."""

    raw = (
        override
        if override is not None
        else os.getenv("EGP_EXPECTED_EXECUTOR_TOPOLOGY", "")
    )
    normalized = str(raw).strip().lower()
    if not normalized:
        return None
    if normalized in {
        "supervised_legacy",
        "supervised_legacy_pilot",
        "container_local",
        "embedded_local",
    }:
        return normalized  # type: ignore[return-value]
    raise RuntimeError(
        "EGP_EXPECTED_EXECUTOR_TOPOLOGY must be one of: "
        "supervised_legacy, supervised_legacy_pilot, container_local, embedded_local"
    )


def get_crawler_agent_id(override: str | None = None) -> str | None:
    """Resolve the expected external discovery agent_id for topology binding."""

    raw = override if override is not None else os.getenv("EGP_CRAWLER_AGENT_ID", "")
    normalized = str(raw).strip()
    return normalized or None


def get_webhook_executor_stale_after_seconds(
    override: float | str | None = None,
) -> float:
    """Return when the webhook executor heartbeat is considered stale."""

    return _get_positive_float_env(
        name="EGP_WEBHOOK_EXECUTOR_STALE_AFTER_SECONDS",
        default=120.0,
        override=override,
    )


def get_metrics_collector_timeout_seconds(
    override: float | str | None = None,
) -> float:
    """Return the end-to-end deadline (seconds) for scrape-time drain health."""

    value = _get_positive_float_env(
        name="EGP_METRICS_COLLECTOR_TIMEOUT_SECONDS",
        default=1.5,
        override=override,
    )
    if value < 0.1 or value > 10.0:
        raise RuntimeError(
            "EGP_METRICS_COLLECTOR_TIMEOUT_SECONDS must be between 0.1 and 10.0"
        )
    return value


def get_executor_work_stall_after_seconds(
    override: float | str | None = None,
) -> float:
    """Return overdue work age threshold before a live executor reads as stalled."""

    return _get_positive_float_env(
        name="EGP_EXECUTOR_WORK_STALL_AFTER_SECONDS",
        default=300.0,
        override=override,
    )


def get_crawl_run_stale_after_seconds(
    override: float | str | None = None,
) -> float:
    """Return canonical active crawl-run staleness window (default 3 hours)."""

    return _get_positive_float_env(
        name="EGP_CRAWL_RUN_STALE_AFTER_SECONDS",
        default=10_800.0,
        override=override,
    )


def get_browser_cdp_port_base(override: int | str | None = None) -> int:
    """Return the first Chrome CDP port available for discovery workers."""

    port_base = _get_positive_int_env(
        name="EGP_BROWSER_CDP_PORT_BASE",
        default=9222,
        override=override,
    )
    if port_base > 65_535:
        raise RuntimeError("EGP_BROWSER_CDP_PORT_BASE must be between 1 and 65535")
    return port_base


def get_browser_cdp_port_range(override: int | str | None = None) -> int:
    """Return the number of CDP ports reserved for discovery workers."""

    return _get_positive_int_env(
        name="EGP_BROWSER_CDP_PORT_RANGE",
        default=200,
        override=override,
    )


def get_browser_nav_timeout_ms(override: int | str | None = None) -> int:
    """Page navigation timeout (ms). Raise via env for slow residential proxies."""
    return _get_positive_int_env(
        name="EGP_BROWSER_NAV_TIMEOUT_MS", default=60_000, override=override
    )


def get_browser_cloudflare_timeout_ms(override: int | str | None = None) -> int:
    """Cloudflare / search-controls settle timeout (ms). Raise for slow proxies."""
    return _get_positive_int_env(
        name="EGP_BROWSER_CLOUDFLARE_TIMEOUT_MS", default=120_000, override=override
    )


def get_browser_cloudflare_reload_retries(override: int | str | None = None) -> int:
    """Reload attempts while waiting out a Cloudflare challenge (0 = none)."""
    return _get_nonnegative_int_env(
        name="EGP_BROWSER_CLOUDFLARE_RELOAD_RETRIES", default=1, override=override
    )


def get_browser_cloudflare_operator_timeout_ms(override: int | str | None = None) -> int:
    """How long to keep Chrome open for operator-assisted Cloudflare verification."""
    return _get_nonnegative_int_env(
        name="EGP_BROWSER_CLOUDFLARE_OPERATOR_TIMEOUT_MS",
        default=600_000,
        override=override,
    )


def get_browser_project_detail_timeout_s(override: float | str | None = None) -> float:
    """Per-project detail/document extraction budget (seconds)."""
    return _get_positive_float_env(
        name="EGP_BROWSER_PROJECT_DETAIL_TIMEOUT_S", default=240.0, override=override
    )


def get_browser_warmup_stale_after_seconds(override: float | str | None = None) -> float:
    """Return the freshness window for on-demand persistent-profile warmups."""
    return _get_nonnegative_float_env(
        name="EGP_BROWSER_WARMUP_STALE_AFTER_SECONDS",
        default=1_800.0,
        override=override,
    )


def get_browser_warmup_failure_pause_threshold(override: int | str | None = None) -> int:
    """Return consecutive failed warmups before pre-dispatch warming pauses."""
    return _get_nonnegative_int_env(
        name="EGP_BROWSER_WARMUP_FAILURE_PAUSE_THRESHOLD",
        default=2,
        override=override,
    )


def get_browser_predispatch_warm_seconds(override: float | str | None = None) -> float:
    """Return the post-preflight hold time for on-demand dispatch warmups."""
    return _get_nonnegative_float_env(
        name="EGP_BROWSER_PREDISPATCH_WARM_SECONDS",
        default=0.0,
        override=override,
    )


def get_browser_profile_root(override: Path | str | None = None) -> Path:
    """Return the root directory for per-run Chrome user-data directories."""

    if override is not None:
        raw = str(override).strip()
    else:
        raw = os.getenv("EGP_BROWSER_PROFILE_ROOT", "~/.egp/profiles").strip()
    return Path(raw or "~/.egp/profiles").expanduser().resolve()


BrowserProfileMode = Literal["per_run", "persistent"]


def get_browser_profile_mode(override: str | None = None) -> BrowserProfileMode:
    """Return the Chrome user-data-dir lifecycle mode.

    ``per_run`` (default) is the existing behaviour: a fresh per-run profile that
    is deleted afterwards. ``persistent`` reuses a single warmed profile dir and
    never deletes it (needed to keep Cloudflare Turnstile clearance run-to-run).
    """
    if override is not None:
        raw = override.strip().lower()
    else:
        raw = os.getenv("EGP_BROWSER_PROFILE_MODE", "per_run").strip().lower()
    if not raw:
        return "per_run"
    if raw in {"per_run", "persistent"}:
        return raw  # type: ignore[return-value]
    raise RuntimeError("EGP_BROWSER_PROFILE_MODE must be one of: per_run, persistent")


def get_browser_persistent_profile_dir(override: Path | str | None = None) -> Path | None:
    """Return the warmed persistent Chrome profile dir (persistent mode only)."""
    if override is not None:
        raw = str(override).strip()
    else:
        raw = os.getenv("EGP_BROWSER_PERSISTENT_PROFILE_DIR", "").strip()
    if not raw:
        return None
    return Path(raw).expanduser().resolve()


def get_browser_chrome_path(override: str | None = None) -> str | None:
    """Return an explicit Chrome/Chromium binary path for the worker, if set."""
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_BROWSER_CHROME_PATH", "").strip()
    return raw or None


def get_browser_proxy_server(override: str | None = None) -> str | None:
    """Return the residential proxy endpoint Chrome should route through, if set.

    Only IP-allowlist proxies are supported: a value carrying ``user:pass@``
    credentials is rejected, because Chrome's ``--proxy-server`` would expose
    them in the process list (where redaction cannot reach).
    """
    if override is not None:
        value = override.strip()
    else:
        value = os.getenv("EGP_BROWSER_PROXY_SERVER", "").strip()
    if not value:
        return None
    if "@" in value:
        raise RuntimeError(
            "EGP_BROWSER_PROXY_SERVER must not contain credentials (user:pass@); "
            "use a proxy that authenticates by IP allowlist"
        )
    return value


def get_browser_use_xvfb(override: bool | None = None) -> bool:
    """Return whether to launch headful Chrome inside a virtual display (Xvfb)."""
    if override is not None:
        return bool(override)
    raw = os.getenv("EGP_BROWSER_USE_XVFB", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def get_artifact_root(override: Path | None = None) -> Path:
    if override is not None:
        return override.expanduser().resolve()
    raw = os.getenv("EGP_ARTIFACT_ROOT", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path(".data") / "artifacts").resolve()


def get_database_url(override: str | None = None, *, artifact_root: Path | None = None) -> str:
    if override is not None:
        value = override.strip()
        if value:
            return value
    raw = os.getenv("DATABASE_URL", "").strip()
    if raw:
        return raw
    raise RuntimeError("DATABASE_URL is required")


def get_artifact_storage_backend(override: str | None = None) -> str:
    if override:
        return override.strip()
    return os.getenv("EGP_ARTIFACT_STORE", "local").strip() or "local"


def get_artifact_bucket(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = (
        os.getenv("SUPABASE_STORAGE_BUCKET", "").strip()
        or os.getenv("AWS_S3_BUCKET", "").strip()
        or os.getenv("S3_BUCKET", "").strip()
    )
    return raw or None


def get_artifact_prefix(override: str | None = None) -> str:
    if override is not None:
        return override.strip().strip("/")
    return os.getenv("EGP_ARTIFACT_PREFIX", "").strip().strip("/") or os.getenv(
        "SUPABASE_STORAGE_PREFIX", ""
    ).strip().strip("/")


def get_supabase_url(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("SUPABASE_URL", "").strip()
    return raw or None


def get_supabase_service_role_key(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    return raw or None


def get_auth_required(override: bool | None = None) -> bool:
    if override is not None:
        return bool(override)
    raw = os.getenv("EGP_AUTH_REQUIRED", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def get_jwt_secret(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_JWT_SECRET", "").strip()
    return raw or None


def get_jwt_issuer(override: str | None = None) -> str | None:
    raw = override if override is not None else os.getenv("EGP_JWT_ISSUER", "")
    value = raw.strip()
    return value or None


def get_jwt_audience(override: str | None = None) -> str | None:
    raw = override if override is not None else os.getenv("EGP_JWT_AUDIENCE", "")
    value = raw.strip()
    return value or None


def get_jwt_clock_skew_seconds(override: int | str | None = None) -> int:
    raw = override if override is not None else os.getenv("EGP_JWT_CLOCK_SKEW_SECONDS", "30")
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise RuntimeError("EGP_JWT_CLOCK_SKEW_SECONDS must be an integer")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("EGP_JWT_CLOCK_SKEW_SECONDS must be an integer") from exc
    if not 0 <= value <= 120:
        raise RuntimeError("EGP_JWT_CLOCK_SKEW_SECONDS must be between 0 and 120")
    return value


def get_storage_credentials_secret(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_STORAGE_CREDENTIALS_SECRET", "").strip()
    return raw or None


def get_google_drive_client_id(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_GOOGLE_DRIVE_CLIENT_ID", "").strip()
    return raw or None


def get_google_drive_client_secret(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_GOOGLE_DRIVE_CLIENT_SECRET", "").strip()
    return raw or None


def get_google_drive_redirect_uri(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_GOOGLE_DRIVE_REDIRECT_URI", "").strip()
    return raw or None


def get_google_drive_scopes(override: list[str] | tuple[str, ...] | None = None) -> tuple[str, ...]:
    if override is not None:
        return tuple(scope.strip() for scope in override if scope.strip())
    raw = os.getenv("EGP_GOOGLE_DRIVE_SCOPES", "").strip()
    if not raw:
        return ()
    return tuple(scope.strip() for scope in raw.split(",") if scope.strip())


def get_onedrive_client_id(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_ONEDRIVE_CLIENT_ID", "").strip()
    return raw or None


def get_onedrive_client_secret(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_ONEDRIVE_CLIENT_SECRET", "").strip()
    return raw or None


def get_onedrive_redirect_uri(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_ONEDRIVE_REDIRECT_URI", "").strip()
    return raw or None


def get_onedrive_scopes(override: list[str] | tuple[str, ...] | None = None) -> tuple[str, ...]:
    if override is not None:
        return tuple(scope.strip() for scope in override if scope.strip())
    raw = os.getenv("EGP_ONEDRIVE_SCOPES", "").strip()
    if not raw:
        return ()
    return tuple(scope.strip() for scope in raw.split(",") if scope.strip())


def get_internal_worker_token(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_INTERNAL_WORKER_TOKEN", "").strip()
    return raw or None


def get_smtp_config(override: SmtpConfig | None = None) -> SmtpConfig | None:
    if override is not None:
        return override

    def _has_control_chars(value: str) -> bool:
        return any(
            ord(ch) < 32 or 127 <= ord(ch) <= 159 or ch in ("\u2028", "\u2029") for ch in value
        )

    raw_host = os.getenv("EGP_SMTP_HOST", "")
    if _has_control_chars(raw_host):
        raise ValueError("EGP_SMTP_HOST contains forbidden control characters")
    if not raw_host.strip():
        return None

    raw_port = os.getenv("EGP_SMTP_PORT", "")
    if _has_control_chars(raw_port):
        raise ValueError("EGP_SMTP_PORT contains forbidden control characters")
    port_text = raw_port.strip() or "587"
    if not port_text.isdigit():
        raise ValueError("EGP_SMTP_PORT must be an integer between 1 and 65535")

    raw_use_tls = os.getenv("EGP_SMTP_USE_TLS", "true")
    if _has_control_chars(raw_use_tls):
        raise ValueError("EGP_SMTP_USE_TLS contains forbidden control characters")
    tls_text = raw_use_tls.strip().lower()
    if tls_text in {"", "1", "true", "yes", "on"}:
        use_tls = True
    elif tls_text in {"0", "false", "no", "off"}:
        use_tls = False
    else:
        raise ValueError("EGP_SMTP_USE_TLS must be a valid boolean value")

    raw_from = os.getenv("EGP_SMTP_FROM", "")
    if _has_control_chars(raw_from):
        raise ValueError("EGP_SMTP_FROM contains forbidden control characters")
    from_address = raw_from if raw_from.strip() else "noreply@egp-intelligence.th"
    return SmtpConfig(
        host=raw_host,
        port=int(port_text),
        username=os.getenv("EGP_SMTP_USERNAME", ""),
        password=os.getenv("EGP_SMTP_PASSWORD", ""),
        from_address=from_address,
        use_tls=use_tls,
    )


def get_payment_provider(override: str | None = None) -> str:
    if override is not None:
        return override.strip()
    return os.getenv("EGP_PAYMENT_PROVIDER", "mock_promptpay").strip() or "mock_promptpay"


def get_promptpay_proxy_id(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_PROMPTPAY_PROXY_ID", "").strip()
    return raw or None


def get_payment_base_url(override: str | None = None) -> str:
    if override is not None:
        return override.strip().rstrip("/")
    return os.getenv("EGP_PAYMENT_BASE_URL", "http://localhost:8000").strip().rstrip("/")


def get_payment_callback_secret(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_PAYMENT_CALLBACK_SECRET", "").strip()
    return raw or None


def get_opn_public_key(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_OPN_PUBLIC_KEY", "").strip()
    return raw or None


def get_opn_secret_key(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_OPN_SECRET_KEY", "").strip()
    return raw or None


def get_opn_webhook_secret(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_OPN_WEBHOOK_SECRET", "").strip()
    return raw or None


def get_stripe_secret_key(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_STRIPE_SECRET_KEY", "").strip()
    return raw or None


def get_stripe_webhook_secret(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_STRIPE_WEBHOOK_SECRET", "").strip()
    return raw or None


def get_stripe_publishable_key(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_STRIPE_PUBLISHABLE_KEY", "").strip()
    return raw or None


def get_line_channel_secret(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_LINE_CHANNEL_SECRET", "").strip()
    return raw or None


def get_line_channel_access_token(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    return raw or None


def get_line_admin_user_ids(override: str | None = None) -> tuple[str, ...]:
    raw = override if override is not None else os.getenv("EGP_LINE_ADMIN_USER_IDS", "")
    return tuple(part.strip() for part in str(raw).split(",") if part.strip())


def get_line_add_url(override: str | None = None) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_LINE_ADD_URL", "").strip()
    return raw or None


def get_admin_console_base_url(override: str | None = None) -> str:
    if override is not None:
        return override.strip().rstrip("/")
    return os.getenv("EGP_ADMIN_CONSOLE_BASE_URL", "").strip().rstrip("/")


def get_session_cookie_name(override: str | None = None) -> str:
    if override is not None:
        normalized = override.strip()
        return normalized or "egp_session"
    return os.getenv("EGP_SESSION_COOKIE_NAME", "egp_session").strip() or "egp_session"


def get_session_cookie_max_age_seconds(override: int | None = None) -> int:
    if override is not None:
        return max(60, int(override))
    raw = os.getenv("EGP_SESSION_MAX_AGE_SECONDS", "").strip()
    return max(60, int(raw or "604800"))


DEFAULT_LOCAL_WEB_ALLOW_ORIGIN_REGEX = r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_MALFORMED_PERCENT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_TRUE_BOOL_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_BOOL_VALUES = frozenset({"0", "false", "no", "off"})


def _strip_single_trailing_slash(value: str) -> str:
    if value.endswith("/") and not value.endswith("//"):
        return value[:-1]
    return value


def _contains_control_or_whitespace(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in value)


def _is_valid_ascii_hostname(hostname: str) -> bool:
    if not hostname or len(hostname) > 253 or not hostname.isascii():
        return False
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        pass
    if hostname.startswith(".") or hostname.endswith("."):
        return False
    labels = hostname.split(".")
    return all(bool(_DNS_LABEL_RE.fullmatch(label)) for label in labels)


def _format_canonical_host_port(
    *,
    hostname: str,
    port: int | None,
    scheme: str | None = None,
) -> str:
    formatted_host = f"[{hostname}]" if ":" in hostname else hostname
    if port is None:
        return formatted_host
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return formatted_host
    return f"{formatted_host}:{port}"


def canonicalize_web_origin(raw: str | None, *, allow_path: bool = False) -> str | None:
    """Strictly parse and canonicalize an HTTP(S) Origin or Referer origin.

    Returns ``scheme://host[:port]`` (lowercase, default port stripped) or
    ``None`` for ``null``, wildcards, userinfo, backslashes, control chars,
    malformed ports/hosts, or (when ``allow_path=False``) any path/query/fragment.
    """

    if not isinstance(raw, str) or not raw:
        return None
    if _contains_control_or_whitespace(raw):
        return None
    if raw.lower() == "null" or raw == "*":
        return None
    if "://" not in raw:
        return None
    if "\\" in raw or "#" in raw:
        return None
    if _MALFORMED_PERCENT_RE.search(raw):
        return None
    if not allow_path and ("?" in raw or "@" in raw):
        return None

    _, after_scheme = raw.split("://", maxsplit=1)
    authority_end = len(after_scheme)
    for sep in ("/", "?", "#"):
        idx = after_scheme.find(sep)
        if idx != -1 and idx < authority_end:
            authority_end = idx
    authority = after_scheme[:authority_end]
    if not authority or "\\" in authority or "@" in authority:
        return None

    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return None

    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.fragment:
        return None
    if not allow_path and (parsed.path or parsed.query):
        return None
    if parsed.netloc.endswith(":"):
        return None

    hostname = (parsed.hostname or "").lower()
    if not _is_valid_ascii_hostname(hostname):
        return None
    if ":" in hostname and not parsed.netloc.startswith("["):
        return None
    if port is not None and not (1 <= port <= 65535):
        return None

    host_port = _format_canonical_host_port(hostname=hostname, port=port, scheme=scheme)
    return f"{scheme}://{host_port}"


def canonicalize_forwarded_host(
    raw: str | None,
    *,
    scheme: str | None = None,
) -> str | None:
    """Strictly validate and canonicalize a single ``host[:port]`` value."""

    if not isinstance(raw, str) or not raw or len(raw) > 255:
        return None
    if _contains_control_or_whitespace(raw):
        return None
    if any(token in raw for token in (",", "/", "?", "#", "@", "\\", "*", "://")):
        return None

    try:
        parsed = urlsplit(f"http://{raw}")
        port = parsed.port
    except ValueError:
        return None

    if parsed.path or parsed.query or parsed.fragment:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.netloc.endswith(":"):
        return None

    hostname = (parsed.hostname or "").lower()
    if not _is_valid_ascii_hostname(hostname):
        return None
    if ":" in hostname and not parsed.netloc.startswith("["):
        return None
    if port is not None and not (1 <= port <= 65535):
        return None

    return _format_canonical_host_port(hostname=hostname, port=port, scheme=scheme)


def validate_session_cookie_policy(
    *,
    secure: bool,
    samesite: Literal["lax", "strict", "none"],
) -> None:
    """Ensure session cookie attributes satisfy browser and security invariants."""

    if samesite == "none" and not secure:
        raise ValueError("EGP_SESSION_COOKIE_SAMESITE=none requires EGP_SESSION_COOKIE_SECURE=true")


def get_session_cookie_secure(override: bool | None = None) -> bool:
    if override is not None:
        return bool(override)
    raw = os.getenv("EGP_SESSION_COOKIE_SECURE", "false").strip().lower()
    if raw in _TRUE_BOOL_VALUES:
        return True
    if raw in _FALSE_BOOL_VALUES:
        return False
    raise ValueError(
        "EGP_SESSION_COOKIE_SECURE must be a boolean value (true/false/1/0/yes/no/on/off)"
    )


def get_session_cookie_samesite(
    override: str | None = None,
) -> Literal["lax", "strict", "none"]:
    raw = (
        (override if override is not None else os.getenv("EGP_SESSION_COOKIE_SAMESITE", "lax"))
        .strip()
        .lower()
    )
    if raw not in {"lax", "strict", "none"}:
        raise ValueError("EGP_SESSION_COOKIE_SAMESITE must be one of: lax, strict, none")
    return raw


def get_web_allowed_origins(override: list[str] | None = None) -> list[str]:
    if override is not None:
        raw_items = [origin.strip() for origin in override if origin.strip()]
    else:
        raw = os.getenv("EGP_WEB_ALLOWED_ORIGINS", "").strip()
        raw_items = [part.strip() for part in raw.split(",") if part.strip()] if raw else []

    canonical_origins: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        candidate = _strip_single_trailing_slash(item)
        canonical = canonicalize_web_origin(candidate, allow_path=False)
        if canonical is None:
            raise ValueError(f"invalid web allowed origin: {item!r}")
        if canonical not in seen:
            seen.add(canonical)
            canonical_origins.append(canonical)
    return canonical_origins


def get_web_allow_origin_regex(
    override: str | None = None,
    *,
    allowed_origins: list[str] | None = None,
) -> str | None:
    if override is not None:
        value = override.strip()
        return value or None
    raw = os.getenv("EGP_WEB_ALLOW_ORIGIN_REGEX", "").strip()
    if raw:
        return raw
    if allowed_origins is not None or os.getenv("EGP_WEB_ALLOWED_ORIGINS", "").strip():
        return None
    return DEFAULT_LOCAL_WEB_ALLOW_ORIGIN_REGEX


def get_trusted_forwarded_hosts(
    override: list[str] | tuple[str, ...] | None = None,
) -> tuple[str, ...]:
    if override is not None:
        raw_items = [str(item).strip() for item in override if str(item).strip()]
    else:
        raw = os.getenv("EGP_TRUSTED_FORWARDED_HOSTS", "").strip()
        raw_items = [part.strip() for part in raw.split(",") if part.strip()] if raw else []

    canonical_hosts: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        canonical = canonicalize_forwarded_host(item)
        if canonical is None:
            raise ValueError(f"invalid EGP_TRUSTED_FORWARDED_HOSTS entry: {item!r}")
        if canonical not in seen:
            seen.add(canonical)
            canonical_hosts.append(canonical)
    return tuple(canonical_hosts)


def get_canonical_api_base_url(override: str | None = None) -> str | None:
    raw = (override if override is not None else os.getenv("EGP_API_BASE_URL", "")).strip()
    if not raw:
        return None
    candidate = _strip_single_trailing_slash(raw)
    canonical = canonicalize_web_origin(candidate, allow_path=False)
    if canonical is None:
        raise ValueError(f"invalid EGP_API_BASE_URL: {raw!r}")
    return canonical


def get_web_base_url(
    override: str | None = None, *, allowed_origins: list[str] | None = None
) -> str:
    if override is not None:
        normalized = override.strip().rstrip("/")
        if normalized:
            return normalized
    raw = os.getenv("EGP_WEB_BASE_URL", "").strip().rstrip("/")
    if raw:
        return raw
    if allowed_origins:
        for origin in allowed_origins:
            normalized = origin.strip().rstrip("/")
            if normalized:
                return normalized
    return "http://localhost:3000"
