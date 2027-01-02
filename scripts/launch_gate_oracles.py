#!/usr/bin/env python3
"""Strict, fail-closed launch-readiness gate oracle engine."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
import errno
import fcntl
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from typing import Any, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
import urllib.request
from uuid import UUID

from prometheus_client.parser import text_string_to_metric_families
from psycopg.conninfo import conninfo_to_dict

GateProfile = Literal["supervised-legacy", "full-agent-beta"]
GateStatus = Literal["PASS", "FAIL", "UNKNOWN", "SKIP"]
MetricState = Literal["absent", "unobserved", "zero", "nonzero"]

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MIGRATIONS_DIR = REPO_ROOT / "packages" / "db" / "src" / "migrations"

RELEASE_SHA_RE = re.compile(r"[0-9a-f]{40}")
SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}")
SAFE_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,128}$")
PROM_TYPE_PREFIX_RE = re.compile(r"^\s*#\s*TYPE(?:\s|$)")
PROM_TYPE_LINE_RE = re.compile(r"^\s*#\s+TYPE\s+([^\s]+)\s+([^\s]+)\s*$")
DEFAULT_CHROME_PID_PATTERN = r"(?i)chrom(?:e|ium).*remote-debugging-port"

PYTHON_ROLES: tuple[str, ...] = (
    "migrate",
    "api",
    "webhook-executor",
    "crawler-agent-inbox-executor",
    "discovery-executor",
)
GC_C1_ALLOWED_COMPLETION_PROTOCOLS: frozenset[str] = frozenset({"c1-v1"})
ALLOWED_BETA_PROTOCOLS: frozenset[str] = frozenset({"primary"})
GC_C1_REQUIRED_WRITER_ROLES: frozenset[str] = frozenset(
    {
        "api",
        "webhook-executor",
        "crawler-agent-inbox-executor",
        "discovery-executor",
        "native-crawler",
    }
)
GC_C1_REQUIRED_SIGNOFF_ROLES: tuple[str, ...] = (
    "release_ops",
    "primary_data",
    "security",
)
GC_C1_ALLOWED_TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {
        "schema_type",
        "schema_version",
        "gate",
        "target_deployment",
        "profile",
        "release_sha",
        "migration_manifest_sha256",
        "completion_protocol_version",
        "activation_state",
        "activated_at",
        "issued_at",
        "activation_evidence_ref",
        "old_promoter_fence",
        "backout",
        "signoffs",
    }
)
GC_C1_ALLOWED_FENCE_KEYS: frozenset[str] = frozenset(
    {"verified", "unknown_writers", "bypass_permitted", "inventoried_roles"}
)
GC_C1_ALLOWED_BACKOUT_KEYS: frozenset[str] = frozenset(
    {
        "mode",
        "bypass_guard_permitted",
        "compatible_release_sha",
        "compatibility_evidence_ref",
    }
)
GC_C1_ALLOWED_SIGNOFF_ENTRY_KEYS: frozenset[str] = frozenset(
    {"decision", "approver", "signed_at"}
)
CHROME_SINGLETON_LOCK_FILES: tuple[str, ...] = (
    "SingletonLock",
    "SingletonSocket",
    "SingletonCookie",
)
EGP_CRAWL_LOCK_FILENAME = ".egp-crawl.lock"

LIBPQ_ENV_PARAM_MAP: Mapping[str, str] = {
    "host": "PGHOST",
    "hostaddr": "PGHOSTADDR",
    "port": "PGPORT",
    "dbname": "PGDATABASE",
    "user": "PGUSER",
    "password": "PGPASSWORD",
    "passfile": "PGPASSFILE",
    "sslmode": "PGSSLMODE",
    "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY",
    "sslcrl": "PGSSLCRL",
    "sslcrldir": "PGSSLCRLDIR",
    "channel_binding": "PGCHANNELBINDING",
    "options": "PGOPTIONS",
    "application_name": "PGAPPNAME",
    "target_session_attrs": "PGTARGETSESSIONATTRS",
    "connect_timeout": "PGCONNECT_TIMEOUT",
}

MANDATORY_GATES_SUPERVISED_LEGACY: tuple[str, ...] = (
    "api_live",
    "api_ready",
    "migration_manifest",
    "api_metrics",
    "tenant_integrity_audit",
    "runtime_heartbeat",
    "chrome_pid_cap",
    "browser_profile_dir",
    "document_upsert_conflicts",
    "project_upsert_conflicts",
    "egp_429_rate",
    "rate_limiter_wait",
    "inflight_runs_cap",
    "worker_subprocess_cap",
    "release_identity_topology",
    "gc_c1_receipt",
)
MANDATORY_GATES_FULL_AGENT_BETA: tuple[str, ...] = (
    *MANDATORY_GATES_SUPERVISED_LEGACY,
    "inbox_fleet_health",
)

DEFAULT_HTTP_TIMEOUT_SECONDS = 10.0
MAX_HTTP_BODY_BYTES = 4 * 1024 * 1024
DEFAULT_RUNTIME_HEARTBEAT_MAX_AGE_SECONDS = 90.0
DEFAULT_INBOX_HEARTBEAT_MAX_AGE_SECONDS = 120.0
HEARTBEAT_MAX_FUTURE_SKEW_SECONDS = 60.0
RUNTIME_EVIDENCE_MAX_AGE_SECONDS = 300.0
GC_C1_MAX_RECEIPT_AGE_SECONDS = 86_400.0
GC_C1_MAX_FUTURE_SKEW_SECONDS = 300.0
PER_RUN_STALE_DIR_SECONDS = 300.0


class StrictJsonError(ValueError):
    """Raised when strict JSON decoding rejects duplicate keys, NaN, or syntax."""


class PrometheusParseError(ValueError):
    """Raised when Prometheus exposition fails strict validation."""


@dataclass(frozen=True, slots=True)
class GateResult:
    gate_id: str
    status: GateStatus
    detail: str


@dataclass(frozen=True, slots=True)
class ParsedSample:
    name: str
    labels: dict[str, str]
    value: float


@dataclass(frozen=True, slots=True)
class ParsedMetricFamily:
    name: str
    metric_type: str
    samples: tuple[ParsedSample, ...]


@dataclass(frozen=True, slots=True)
class ParsedExposition:
    families: dict[str, ParsedMetricFamily]


@dataclass(frozen=True, slots=True)
class LaunchGateConfig:
    profile: GateProfile
    api_url: str
    live_url: str
    ready_url: str
    metrics_url: str
    database_url: str
    migrations_dir: Path
    profile_root: Path
    profile_mode: Literal["per-run", "persistent"]
    crawler_host_scope: Literal["local", "remote"]
    worker_count_cap: int
    max_concurrent_runs_cap: int | None
    chrome_pid_pattern: str
    expected_release_sha: str | None
    runtime_evidence_path: Path | None
    release_manifest_path: Path | None
    gc_c1_receipt_path: Path | None
    target_deployment: str | None
    expected_completion_protocol: str
    expected_beta_protocol: str
    expected_agent_id: str | None
    worker_metrics_url: str | None
    worker_metrics_file: Path | None
    runtime_heartbeat_max_age_seconds: float
    inbox_heartbeat_max_age_seconds: float
    probe_admission: bool
    probe_tenant_id: str | None
    probe_bearer_token: str | None
    python_bin: str
    repo_root: Path
    metrics_scrape_token: str | None = None


@dataclass(frozen=True, slots=True)
class LaunchGateSummary:
    profile: GateProfile
    exit_code: int
    results: dict[str, GateResult]
    failed_gates: list[str]


def _is_strict_int(value: object) -> bool:
    return type(value) is int


def _is_nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _scrubbed_child_env(*, path_override: str | None = None) -> dict[str, str]:
    """Build a child process environment stripped of database and bearer secrets."""
    cleaned: dict[str, str] = {}
    for key, val in os.environ.items():
        if key.startswith("PG") or key == "DATABASE_URL":
            continue
        if key == "LAUNCH_GATE_PROBE_BEARER" or key.endswith("_PROBE_BEARER"):
            continue
        if (
            key == "EGP_METRICS_SCRAPE_TOKEN"
            or key.endswith("_METRICS_TOKEN")
            or key.endswith("_SCRAPE_TOKEN")
        ):
            continue
        cleaned[key] = val
    if path_override is not None:
        cleaned["PATH"] = path_override
    return cleaned


def _read_bounded_text_file(
    path: Path,
    *,
    max_bytes: int = MAX_HTTP_BODY_BYTES,
) -> tuple[str | None, str | None]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None, "could not open file"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "path is not a regular file"
        if st.st_size > max_bytes:
            return None, "file exceeds maximum allowed size"
        if hasattr(os, "set_blocking"):
            os.set_blocking(fd, True)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(max_bytes + 1)
    except OSError:
        return None, "could not read file"
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > max_bytes:
        return None, "file exceeds maximum allowed size"
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, "file is not valid UTF-8"


def _parse_strict_json(raw_text: str) -> Any:
    if not raw_text or not raw_text.strip():
        raise StrictJsonError("empty JSON payload")

    def _no_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, val in pairs:
            if key in result:
                raise StrictJsonError(f"duplicate JSON key: {key}")
            result[key] = val
        return result

    def _reject_constant(constant: str) -> Any:
        raise StrictJsonError(f"disallowed JSON constant: {constant}")

    decoder = json.JSONDecoder(
        object_pairs_hook=_no_duplicate_pairs,
        parse_constant=_reject_constant,
    )
    stripped = raw_text.lstrip()
    try:
        parsed, end_idx = decoder.raw_decode(stripped)
    except StrictJsonError:
        raise
    except json.JSONDecodeError as exc:
        raise StrictJsonError("malformed JSON payload") from exc
    if stripped[end_idx:].strip():
        raise StrictJsonError("trailing data after JSON value")
    return parsed


def _parse_utc_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


def _collect_headers_multimap(raw_headers: Any) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    if raw_headers is None:
        return grouped
    for key, val in raw_headers.items():
        grouped.setdefault(key.lower(), []).append(val)
    return grouped


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    body: bytes | None = None,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
) -> tuple[int, dict[str, list[str]], bytes]:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("URL must be an absolute http or https URL")
    req = urllib.request.Request(
        url,
        data=body,
        headers=dict(headers or {}),
        method=method,
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout_seconds) as resp:
            status = int(resp.status)
            resp_headers = _collect_headers_multimap(resp.headers)
            data = resp.read(MAX_HTTP_BODY_BYTES + 1)
    except HTTPError as exc:
        try:
            status = int(exc.code)
            resp_headers = _collect_headers_multimap(exc.headers)
            data = exc.read(MAX_HTTP_BODY_BYTES + 1)
        except (URLError, TimeoutError, OSError, http.client.HTTPException) as read_exc:
            raise ConnectionError("HTTP error response read failed") from read_exc
        finally:
            try:
                exc.close()
            except Exception:
                pass
    except (URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise ConnectionError("HTTP request failed") from exc
    except ValueError as exc:
        raise ValueError("HTTP request construction failed") from exc

    if len(data) > MAX_HTTP_BODY_BYTES:
        raise ValueError("HTTP response body exceeds size limit")
    return status, resp_headers, data


def _single_header_value(
    headers: Mapping[str, Sequence[str]],
    name: str,
) -> tuple[str | None, bool]:
    """Return (value, has_conflict) for a response header."""
    values = [v.strip() for v in headers.get(name.lower(), ())]
    if not values:
        return None, False
    unique = set(values)
    if len(unique) > 1:
        return None, True
    return values[0], False


def _is_json_content_type(headers: Mapping[str, Sequence[str]]) -> bool:
    raw, conflict = _single_header_value(headers, "content-type")
    if conflict or raw is None:
        return False
    media_type = raw.split(";", 1)[0].strip().lower()
    return media_type == "application/json" or media_type.endswith("+json")


def _is_prometheus_content_type(headers: Mapping[str, Sequence[str]]) -> bool:
    raw, conflict = _single_header_value(headers, "content-type")
    if conflict or raw is None:
        return False
    media_type = raw.split(";", 1)[0].strip().lower()
    return media_type in ("text/plain", "application/openmetrics-text")


def _extract_header_release_shas(headers: Mapping[str, Sequence[str]]) -> list[str]:
    return [v.strip() for v in headers.get("x-egp-release-sha", ()) if v.strip()]


def check_api_live(live_url: str) -> GateResult:
    result, _ = check_api_live_with_headers(live_url)
    return result


def check_api_live_with_headers(live_url: str) -> tuple[GateResult, list[str]]:
    try:
        status, headers, body = _http_request(live_url)
    except (ConnectionError, ValueError) as exc:
        return GateResult("api_live", "FAIL", f"/live request failed: {exc}"), []
    header_shas = _extract_header_release_shas(headers)
    if status != 200:
        return (
            GateResult(
                "api_live", "FAIL", f"/live returned HTTP {status} (expected 200)"
            ),
            header_shas,
        )
    if not _is_json_content_type(headers):
        return (
            GateResult(
                "api_live",
                "FAIL",
                "/live returned non-JSON or conflicting content-type",
            ),
            header_shas,
        )
    try:
        payload = _parse_strict_json(body.decode("utf-8"))
    except (UnicodeDecodeError, StrictJsonError) as exc:
        return GateResult("api_live", "FAIL", f"/live JSON invalid: {exc}"), header_shas
    if payload != {"status": "ok"}:
        return (
            GateResult(
                "api_live", "FAIL", "/live payload did not equal {'status': 'ok'}"
            ),
            header_shas,
        )
    return (
        GateResult("api_live", "PASS", "/live returned HTTP 200 {'status': 'ok'}"),
        header_shas,
    )


def check_api_ready(ready_url: str) -> tuple[GateResult, list[str]]:
    try:
        status, headers, body = _http_request(ready_url)
    except (ConnectionError, ValueError) as exc:
        return GateResult("api_ready", "FAIL", f"/ready request failed: {exc}"), []
    header_shas = _extract_header_release_shas(headers)
    if status != 200:
        return (
            GateResult(
                "api_ready", "FAIL", f"/ready returned HTTP {status} (expected 200)"
            ),
            header_shas,
        )
    if not _is_json_content_type(headers):
        return (
            GateResult(
                "api_ready",
                "FAIL",
                "/ready returned non-JSON or conflicting content-type",
            ),
            header_shas,
        )
    try:
        payload = _parse_strict_json(body.decode("utf-8"))
    except (UnicodeDecodeError, StrictJsonError) as exc:
        return GateResult(
            "api_ready", "FAIL", f"/ready JSON invalid: {exc}"
        ), header_shas

    if not isinstance(payload, dict):
        return (
            GateResult("api_ready", "FAIL", "/ready payload must be a JSON object"),
            header_shas,
        )

    checks = payload.get("checks")
    if not isinstance(checks, dict):
        return GateResult(
            "api_ready", "FAIL", "/ready missing checks object"
        ), header_shas
    db_check = checks.get("database")
    mig_check = checks.get("migrations")
    if not isinstance(db_check, dict) or not isinstance(mig_check, dict):
        return (
            GateResult(
                "api_ready", "FAIL", "/ready missing database/migrations checks"
            ),
            header_shas,
        )

    pending_count = mig_check.get("pending_count")
    unexpected_count = mig_check.get("unexpected_count")
    valid = (
        payload.get("status") == "ready"
        and payload.get("reason") is None
        and db_check.get("status") == "ok"
        and mig_check.get("status") == "ok"
        and _is_strict_int(pending_count)
        and pending_count == 0
        and _is_strict_int(unexpected_count)
        and unexpected_count == 0
    )
    if not valid:
        return (
            GateResult(
                "api_ready",
                "FAIL",
                f"/ready contract failed (status={payload.get('status')!r}, reason={payload.get('reason')!r})",
            ),
            header_shas,
        )
    return (
        GateResult(
            "api_ready",
            "PASS",
            "/ready returned HTTP 200 ready with database=ok, migrations=ok, pending=0, unexpected=0",
        ),
        header_shas,
    )


def parse_prometheus_exposition(text: str) -> ParsedExposition:
    if not text or not text.strip():
        raise PrometheusParseError("empty Prometheus exposition")
    stripped = text.lstrip()
    if stripped.startswith(("<", "{", "[")):
        raise PrometheusParseError("non-Prometheus content (HTML/JSON detected)")

    declared_raw_types: dict[str, str] = {}
    declared_base_types: dict[str, str] = {}
    for line in text.splitlines():
        if PROM_TYPE_PREFIX_RE.match(line):
            match = PROM_TYPE_LINE_RE.match(line)
            if match is None:
                raise PrometheusParseError("malformed # TYPE line")
            raw_name, metric_type = match.group(1), match.group(2)
            base_name = (
                raw_name[: -len("_total")]
                if metric_type == "counter" and raw_name.endswith("_total")
                else raw_name
            )
            previous_raw = declared_raw_types.get(raw_name)
            if previous_raw is not None and previous_raw != metric_type:
                raise PrometheusParseError(
                    f"contradictory # TYPE declaration for {raw_name}"
                )
            previous_base = declared_base_types.get(base_name)
            if previous_base is not None and previous_base != metric_type:
                raise PrometheusParseError(
                    f"contradictory # TYPE declaration for {raw_name}"
                )
            declared_raw_types[raw_name] = metric_type
            declared_base_types[base_name] = metric_type

    try:
        raw_families = list(text_string_to_metric_families(text))
    except Exception as exc:
        raise PrometheusParseError("Prometheus exposition parse error") from exc

    if not raw_families:
        raise PrometheusParseError("Prometheus exposition contained no metric families")

    families: dict[str, ParsedMetricFamily] = {}
    seen_series: set[tuple[str, frozenset[tuple[str, str]]]] = set()

    for family in raw_families:
        if family.name in families:
            existing = families[family.name]
            if existing.metric_type != family.type:
                raise PrometheusParseError(
                    f"contradictory metric family type for {family.name}"
                )
            parsed_samples: list[ParsedSample] = list(existing.samples)
        else:
            parsed_samples = []

        for sample in family.samples:
            key = (sample.name, frozenset(sample.labels.items()))
            if key in seen_series:
                raise PrometheusParseError(f"duplicate metric series: {sample.name}")
            seen_series.add(key)

            value = float(sample.value)
            if not math.isfinite(value):
                raise PrometheusParseError(f"non-finite sample value for {sample.name}")
            if value < 0:
                raise PrometheusParseError(f"negative sample value for {sample.name}")

            if sample.name.endswith("_created"):
                pass
            elif family.type == "counter":
                if not value.is_integer():
                    raise PrometheusParseError(
                        f"fractional counter value for {sample.name}"
                    )
            elif family.type in ("histogram", "summary"):
                if (
                    sample.name.endswith(("_count", "_bucket"))
                    and not value.is_integer()
                ):
                    raise PrometheusParseError(
                        f"fractional {family.type} count/bucket for {sample.name}"
                    )

            parsed_samples.append(
                ParsedSample(
                    name=sample.name,
                    labels=dict(sample.labels),
                    value=value,
                )
            )

        families[family.name] = ParsedMetricFamily(
            name=family.name,
            metric_type=family.type,
            samples=tuple(parsed_samples),
        )

    return ParsedExposition(families=families)


def inspect_metric_samples(
    exposition: ParsedExposition,
    *,
    family_name: str,
    sample_name: str,
    expected_type: Literal["counter", "gauge", "histogram"] | None = None,
) -> tuple[MetricState, list[ParsedSample]]:
    family = exposition.families.get(family_name)
    if family is None:
        return "absent", []
    if expected_type is not None and family.metric_type != expected_type:
        raise PrometheusParseError(
            f"{family_name} has metric type {family.metric_type!r} (expected {expected_type!r})"
        )
    matched = [
        sample
        for sample in family.samples
        if sample.name == sample_name and not sample.name.endswith("_created")
    ]
    if not matched:
        return "unobserved", []
    if all(sample.value == 0.0 for sample in matched):
        return "zero", matched
    return "nonzero", matched


def fetch_prometheus_metrics(
    *,
    url: str | None = None,
    file_path: Path | None = None,
    bearer_token: str | None = None,
) -> tuple[ParsedExposition | None, str | None, list[str]]:
    header_shas: list[str] = []
    if file_path is not None:
        raw_text, read_err = _read_bounded_text_file(file_path)
        if raw_text is None:
            return None, f"unable to read metrics file: {read_err}", []
    elif url is not None:
        request_headers: dict[str, str] | None = None
        if bearer_token is not None and bearer_token.strip():
            request_headers = {"Authorization": f"Bearer {bearer_token.strip()}"}
        try:
            status, headers, body = _http_request(url, headers=request_headers)
        except (ConnectionError, ValueError) as exc:
            return None, f"metrics request failed: {exc}", []
        header_shas = _extract_header_release_shas(headers)
        if status != 200:
            return None, f"metrics endpoint returned HTTP {status}", header_shas
        if not _is_prometheus_content_type(headers):
            return None, "metrics endpoint returned invalid content-type", header_shas
        try:
            raw_text = body.decode("utf-8")
        except UnicodeDecodeError:
            return None, "metrics response was not valid UTF-8", header_shas
    else:
        return None, None, []

    try:
        return parse_prometheus_exposition(raw_text), None, header_shas
    except PrometheusParseError as exc:
        return None, str(exc), header_shas


def _evaluate_conflict_counter(
    exposition: ParsedExposition,
    *,
    gate_id: str,
    family_name: str,
    sample_name: str,
) -> GateResult:
    try:
        state, samples = inspect_metric_samples(
            exposition,
            family_name=family_name,
            sample_name=sample_name,
            expected_type="counter",
        )
    except PrometheusParseError as exc:
        return GateResult(gate_id, "FAIL", str(exc))
    if state == "absent":
        return GateResult(gate_id, "UNKNOWN", f"{sample_name} metric family absent")
    if state == "unobserved":
        return GateResult(
            gate_id,
            "PASS",
            f"{sample_name} state=unobserved (declared; no conflicts observed)",
        )
    dropped = sum(s.value for s in samples if s.labels.get("outcome") == "dropped")
    resolved = sum(s.value for s in samples if s.labels.get("outcome") == "resolved")
    if dropped > 0:
        return GateResult(
            gate_id,
            "FAIL",
            f"{sample_name} state={state} dropped={int(dropped)} (must be 0)",
        )
    return GateResult(
        gate_id,
        "PASS",
        f"{sample_name} state={state} resolved={int(resolved)} dropped=0",
    )


def evaluate_api_metric_gates(
    *,
    api_metrics_parsed: ParsedExposition | None,
    api_metrics_error: str | None,
) -> dict[str, GateResult]:
    if api_metrics_parsed is None:
        detail = api_metrics_error or "API /metrics unavailable"
        return {
            "api_metrics": GateResult("api_metrics", "FAIL", detail),
            "document_upsert_conflicts": GateResult(
                "document_upsert_conflicts", "UNKNOWN", "API /metrics unavailable"
            ),
        }
    return {
        "api_metrics": GateResult(
            "api_metrics",
            "PASS",
            f"API /metrics parsed cleanly ({len(api_metrics_parsed.families)} families)",
        ),
        "document_upsert_conflicts": _evaluate_conflict_counter(
            api_metrics_parsed,
            gate_id="document_upsert_conflicts",
            family_name="egp_document_upsert_conflicts",
            sample_name="egp_document_upsert_conflicts_total",
        ),
    }


def evaluate_worker_metric_gates(
    *,
    worker_metrics_parsed: ParsedExposition | None,
    worker_metrics_error: str | None,
    worker_count_cap: int,
    max_concurrent_runs_cap: int | None,
    profile: GateProfile,
) -> dict[str, GateResult]:
    gate_ids = (
        "project_upsert_conflicts",
        "egp_429_rate",
        "rate_limiter_wait",
        "inflight_runs_cap",
        "worker_subprocess_cap",
    )
    if worker_metrics_parsed is None:
        if worker_metrics_error:
            return {
                gate_id: GateResult(
                    gate_id, "FAIL", f"worker metrics invalid: {worker_metrics_error}"
                )
                for gate_id in gate_ids
            }
        return {
            gate_id: GateResult(
                gate_id,
                "UNKNOWN",
                "worker-originated metrics source (--worker-metrics-url / --worker-metrics-file) not provided",
            )
            for gate_id in gate_ids
        }

    results: dict[str, GateResult] = {}
    results["project_upsert_conflicts"] = _evaluate_conflict_counter(
        worker_metrics_parsed,
        gate_id="project_upsert_conflicts",
        family_name="egp_project_upsert_conflicts",
        sample_name="egp_project_upsert_conflicts_total",
    )

    # e-GP 429 rate: requires 429 == 0 AND positive "success" evidence
    try:
        req_state, req_samples = inspect_metric_samples(
            worker_metrics_parsed,
            family_name="egp_egp_request",
            sample_name="egp_egp_request_total",
            expected_type="counter",
        )
    except PrometheusParseError as exc:
        results["egp_429_rate"] = GateResult("egp_429_rate", "FAIL", str(exc))
    else:
        if req_state in ("absent", "unobserved"):
            results["egp_429_rate"] = GateResult(
                "egp_429_rate",
                "UNKNOWN",
                f"egp_egp_request_total state={req_state} (no qualifying request traffic)",
            )
        else:
            count_429 = sum(
                s.value for s in req_samples if s.labels.get("outcome") == "429"
            )
            count_success = sum(
                s.value for s in req_samples if s.labels.get("outcome") == "success"
            )
            if count_429 > 0:
                results["egp_429_rate"] = GateResult(
                    "egp_429_rate",
                    "FAIL",
                    f"egp_egp_request_total outcome=429 count={int(count_429)} (must be 0)",
                )
            elif count_success <= 0:
                results["egp_429_rate"] = GateResult(
                    "egp_429_rate",
                    "FAIL",
                    "egp_egp_request_total lacks positive outcome=success traffic evidence",
                )
            else:
                results["egp_429_rate"] = GateResult(
                    "egp_429_rate",
                    "PASS",
                    f"egp_egp_request_total outcome=429 count=0, outcome=success count={int(count_success)}",
                )

    # Rate limiter histogram: _count > 0; require _sum > 0 when worker_count >= 2 or full-agent-beta
    try:
        count_state, count_samples = inspect_metric_samples(
            worker_metrics_parsed,
            family_name="egp_rate_limiter_wait_seconds",
            sample_name="egp_rate_limiter_wait_seconds_count",
            expected_type="histogram",
        )
        sum_state, sum_samples = inspect_metric_samples(
            worker_metrics_parsed,
            family_name="egp_rate_limiter_wait_seconds",
            sample_name="egp_rate_limiter_wait_seconds_sum",
            expected_type="histogram",
        )
    except PrometheusParseError as exc:
        results["rate_limiter_wait"] = GateResult("rate_limiter_wait", "FAIL", str(exc))
    else:
        if count_state in ("absent", "unobserved") or sum_state in (
            "absent",
            "unobserved",
        ):
            results["rate_limiter_wait"] = GateResult(
                "rate_limiter_wait",
                "UNKNOWN",
                f"egp_rate_limiter_wait_seconds state=({count_state},{sum_state})",
            )
        else:
            total_count = sum(s.value for s in count_samples)
            total_sum = sum(s.value for s in sum_samples)
            require_positive_wait = (
                worker_count_cap >= 2 or profile == "full-agent-beta"
            )
            if total_count <= 0:
                results["rate_limiter_wait"] = GateResult(
                    "rate_limiter_wait",
                    "FAIL",
                    "egp_rate_limiter_wait_seconds_count is 0 (rate limiter not exercised)",
                )
            elif require_positive_wait and total_sum <= 0:
                results["rate_limiter_wait"] = GateResult(
                    "rate_limiter_wait",
                    "FAIL",
                    "egp_rate_limiter_wait_seconds_sum is 0 (active wait required for worker_count>=2 / beta)",
                )
            else:
                results["rate_limiter_wait"] = GateResult(
                    "rate_limiter_wait",
                    "PASS",
                    f"egp_rate_limiter_wait_seconds count={int(total_count)} sum={total_sum:.4f}s",
                )

    # Inflight runs gauge vs explicit aggregate cap (sum across labeled series)
    try:
        inflight_state, inflight_samples = inspect_metric_samples(
            worker_metrics_parsed,
            family_name="egp_discovery_inflight_runs",
            sample_name="egp_discovery_inflight_runs",
            expected_type="gauge",
        )
    except PrometheusParseError as exc:
        results["inflight_runs_cap"] = GateResult("inflight_runs_cap", "FAIL", str(exc))
    else:
        if max_concurrent_runs_cap is None:
            results["inflight_runs_cap"] = GateResult(
                "inflight_runs_cap",
                "UNKNOWN",
                "--max-concurrent-runs-cap not provided (aggregate ceiling cannot default to worker_count_cap)",
            )
        elif inflight_state in ("absent", "unobserved"):
            results["inflight_runs_cap"] = GateResult(
                "inflight_runs_cap",
                "UNKNOWN",
                f"egp_discovery_inflight_runs state={inflight_state}",
            )
        else:
            total_inflight = sum(s.value for s in inflight_samples)
            if total_inflight <= max_concurrent_runs_cap:
                results["inflight_runs_cap"] = GateResult(
                    "inflight_runs_cap",
                    "PASS",
                    f"aggregate egp_discovery_inflight_runs={total_inflight:g} <= aggregate cap {max_concurrent_runs_cap}",
                )
            else:
                results["inflight_runs_cap"] = GateResult(
                    "inflight_runs_cap",
                    "FAIL",
                    f"aggregate egp_discovery_inflight_runs={total_inflight:g} > aggregate cap {max_concurrent_runs_cap}",
                )

    # Subprocess count gauge vs worker_count_cap (sum across labeled series)
    try:
        sub_state, sub_samples = inspect_metric_samples(
            worker_metrics_parsed,
            family_name="egp_worker_subprocess_count",
            sample_name="egp_worker_subprocess_count",
            expected_type="gauge",
        )
    except PrometheusParseError as exc:
        results["worker_subprocess_cap"] = GateResult(
            "worker_subprocess_cap", "FAIL", str(exc)
        )
    else:
        if sub_state in ("absent", "unobserved"):
            results["worker_subprocess_cap"] = GateResult(
                "worker_subprocess_cap",
                "UNKNOWN",
                f"egp_worker_subprocess_count state={sub_state}",
            )
        else:
            total_sub = sum(s.value for s in sub_samples)
            if total_sub <= worker_count_cap:
                results["worker_subprocess_cap"] = GateResult(
                    "worker_subprocess_cap",
                    "PASS",
                    f"aggregate egp_worker_subprocess_count={total_sub:g} <= worker_count_cap {worker_count_cap}",
                )
            else:
                results["worker_subprocess_cap"] = GateResult(
                    "worker_subprocess_cap",
                    "FAIL",
                    f"aggregate egp_worker_subprocess_count={total_sub:g} > worker_count_cap {worker_count_cap}",
                )

    return results


def check_migration_manifest(
    *,
    migrations_dir: Path,
    python_bin: str,
    repo_root: Path,
) -> tuple[GateResult, str | None]:
    manifest_path = migrations_dir / "manifest.sha256"
    checker = repo_root / "scripts" / "check_migration_manifest.py"
    if not checker.is_file():
        return (
            GateResult(
                "migration_manifest", "FAIL", "check_migration_manifest.py not found"
            ),
            None,
        )
    try:
        proc = subprocess.run(
            [
                python_bin,
                str(checker),
                "--check",
                "--migrations-dir",
                str(migrations_dir),
                "--manifest",
                str(manifest_path),
            ],
            env=_scrubbed_child_env(),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return (
            GateResult(
                "migration_manifest",
                "FAIL",
                "check_migration_manifest.py invocation failed or timed out",
            ),
            None,
        )
    if proc.returncode != 0:
        return (
            GateResult(
                "migration_manifest",
                "FAIL",
                f"check_migration_manifest.py exited {proc.returncode}",
            ),
            None,
        )
    raw_manifest, read_err = _read_bounded_text_file(manifest_path)
    if raw_manifest is None:
        return (
            GateResult(
                "migration_manifest",
                "FAIL",
                f"could not hash verified manifest: {read_err}",
            ),
            None,
        )
    manifest_sha = hashlib.sha256(raw_manifest.encode("utf-8")).hexdigest()
    return (
        GateResult(
            "migration_manifest",
            "PASS",
            f"black-box manifest check passed (sha256={manifest_sha[:12]}...)",
        ),
        manifest_sha,
    )


def _normalize_postgres_url(database_url: str) -> str | None:
    trimmed = database_url.strip()
    if not trimmed:
        return None
    if trimmed.startswith("postgresql+psycopg://"):
        return trimmed.replace("postgresql+psycopg://", "postgresql://", 1)
    if trimmed.startswith(("postgresql://", "postgres://")):
        return trimmed
    return None


def _workspace_pythonpath(repo_root: Path, existing: str | None) -> str:
    entries: list[str] = []
    for base in (repo_root / "packages", repo_root / "apps"):
        if base.is_dir():
            for child in sorted(base.iterdir()):
                src_dir = child / "src"
                if src_dir.is_dir():
                    entries.append(str(src_dir))
    if existing:
        entries.append(existing)
    return os.pathsep.join(entries)


def check_tenant_integrity_audit(
    *,
    database_url: str,
    python_bin: str,
    repo_root: Path,
) -> GateResult:
    if not database_url.strip():
        return GateResult(
            "tenant_integrity_audit",
            "UNKNOWN",
            "DATABASE_URL is not set; cannot run authoritative tenant integrity audit",
        )
    pg_url = _normalize_postgres_url(database_url)
    if pg_url is None:
        return GateResult(
            "tenant_integrity_audit",
            "FAIL",
            "DATABASE_URL must be a PostgreSQL URL for tenant integrity audit",
        )

    child_env = _scrubbed_child_env()
    child_env["DATABASE_URL"] = pg_url
    child_env["PYTHONPATH"] = _workspace_pythonpath(
        repo_root, child_env.get("PYTHONPATH")
    )

    try:
        proc = subprocess.run(
            [python_bin, "-m", "egp_db.tenant_integrity_audit"],
            env=child_env,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return GateResult(
            "tenant_integrity_audit",
            "FAIL",
            "tenant_integrity_audit invocation failed or timed out",
        )

    if proc.returncode != 0:
        return GateResult(
            "tenant_integrity_audit",
            "FAIL",
            f"tenant_integrity_audit exited {proc.returncode}",
        )

    try:
        payload = _parse_strict_json(proc.stdout)
    except StrictJsonError:
        return GateResult(
            "tenant_integrity_audit",
            "FAIL",
            "tenant_integrity_audit did not emit a single valid JSON object",
        )
    if not isinstance(payload, dict):
        return GateResult(
            "tenant_integrity_audit",
            "FAIL",
            "tenant_integrity_audit JSON root must be an object",
        )

    catalog_drift = payload.get("catalog_drift")
    edge_results = payload.get("edge_results")
    drift_count_keys = (
        "unregistered_table_count",
        "missing_table_count",
        "unregistered_fk_count",
        "missing_fk_count",
        "mismatched_fk_count",
    )
    drift_counts_ok = all(
        _is_strict_int(payload.get(k)) and payload.get(k) == 0 for k in drift_count_keys
    )
    catalog_lists_ok = (
        isinstance(catalog_drift, dict) and catalog_drift.get("is_clean") is True
    )
    if catalog_lists_ok and isinstance(catalog_drift, dict):
        for k, v in catalog_drift.items():
            if k == "is_clean":
                continue
            if isinstance(v, list) and len(v) > 0:
                catalog_lists_ok = False
                break
    edges_ok = (
        isinstance(edge_results, list)
        and len(edge_results) > 0
        and all(
            isinstance(edge, dict)
            and _is_strict_int(edge.get("mismatch_count"))
            and edge.get("mismatch_count") == 0
            for edge in edge_results
        )
    )
    valid = (
        _is_strict_int(payload.get("schema_version"))
        and payload.get("schema_version") == 1
        and payload.get("status") == "pass"
        and _is_strict_int(payload.get("postgres_server_major"))
        and payload.get("postgres_server_major") == 15
        and payload.get("snapshot_isolation") == "repeatable_read_read_only"
        and catalog_lists_ok
        and drift_counts_ok
        and _is_strict_int(payload.get("total_mismatches"))
        and payload.get("total_mismatches") == 0
        and edges_ok
    )
    if not valid:
        return GateResult(
            "tenant_integrity_audit",
            "FAIL",
            f"tenant_integrity_audit contract failed (status={payload.get('status')!r}, mismatches={payload.get('total_mismatches')!r})",
        )
    return GateResult(
        "tenant_integrity_audit",
        "PASS",
        f"PG15 tenant integrity audit passed ({len(edge_results)} edges, 0 drift, 0 mismatches)",
    )


def _run_psql_json_query(
    *,
    database_url: str,
    sql: str,
    path_override: str | None = None,
    timeout_seconds: float = 15.0,
) -> tuple[bool, Any, str]:
    pg_url = _normalize_postgres_url(database_url)
    if pg_url is None:
        return False, None, "DATABASE_URL must be a PostgreSQL URL"

    try:
        params = conninfo_to_dict(pg_url)
    except Exception:
        return False, None, "could not parse PostgreSQL connection parameters"

    child_env = _scrubbed_child_env(path_override=path_override)

    unmapped: list[str] = []
    for key, val in params.items():
        if val is None or str(val) == "":
            continue
        env_name = LIBPQ_ENV_PARAM_MAP.get(key)
        if env_name is None:
            unmapped.append(key)
            continue
        child_env[env_name] = str(val)
    if unmapped:
        return (
            False,
            None,
            f"unsupported PostgreSQL connection parameter(s): {', '.join(sorted(unmapped))}",
        )
    child_env.setdefault("PGCONNECT_TIMEOUT", "5")

    stdin_sql = (
        "BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
        "SET LOCAL statement_timeout = '5000ms';\n" + sql.strip() + "\nROLLBACK;\n"
    )
    try:
        proc = subprocess.run(
            ["psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1"],
            input=stdin_sql,
            env=child_env,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except FileNotFoundError:
        return False, None, "psql binary not found on PATH"
    except subprocess.TimeoutExpired:
        return False, None, "psql query timed out"
    except OSError:
        return False, None, "psql execution failed"

    if proc.returncode != 0:
        return False, None, f"psql exited {proc.returncode}"

    non_empty_lines = [line for line in proc.stdout.splitlines() if line.strip() != ""]
    if len(non_empty_lines) != 1:
        return False, None, "unexpected psql JSON output line count"

    try:
        parsed = _parse_strict_json(non_empty_lines[0])
    except StrictJsonError:
        return False, None, "psql did not emit valid JSON"
    return True, parsed, ""


def check_runtime_heartbeat(
    *,
    database_url: str,
    expected_agent_id: str | None = None,
    max_age_seconds: float = DEFAULT_RUNTIME_HEARTBEAT_MAX_AGE_SECONDS,
    path_override: str | None = None,
) -> GateResult:
    if not database_url.strip():
        return GateResult(
            "runtime_heartbeat",
            "UNKNOWN",
            "DATABASE_URL is not set; cannot verify crawler_runtime_heartbeats",
        )
    where_extra = ""
    if expected_agent_id is not None:
        if SAFE_AGENT_ID_RE.fullmatch(expected_agent_id) is None:
            return GateResult(
                "runtime_heartbeat",
                "FAIL",
                "expected_agent_id contains unsafe characters",
            )
        where_extra = f" AND agent_id = '{expected_agent_id}'"

    sql = (
        "SELECT COALESCE(("
        "SELECT json_build_object("
        "'agent_id', agent_id, "
        "'watcher_status', watcher_status, "
        "'database_status', database_status, "
        "'blocker_code', blocker_code, "
        "'profile_status', profile_status, "
        "'circuit_state', circuit_state, "
        "'age_seconds', EXTRACT(EPOCH FROM (NOW() - reported_at))::double precision"
        ") FROM crawler_runtime_heartbeats "
        f"WHERE runtime_mode = 'external'{where_extra} "
        "ORDER BY reported_at DESC, agent_id ASC LIMIT 1"
        "), 'null'::json);"
    )
    ok, payload, err = _run_psql_json_query(
        database_url=database_url,
        sql=sql,
        path_override=path_override,
    )
    if not ok:
        return GateResult(
            "runtime_heartbeat", "FAIL", f"runtime heartbeat query failed: {err}"
        )
    if payload is None:
        return GateResult(
            "runtime_heartbeat",
            "UNKNOWN",
            "no external crawler_runtime_heartbeats row found",
        )
    if not isinstance(payload, dict):
        return GateResult(
            "runtime_heartbeat", "FAIL", "unexpected runtime heartbeat result shape"
        )

    agent_id = payload.get("agent_id")
    watcher_status = payload.get("watcher_status")
    db_status = payload.get("database_status")
    blocker_code = payload.get("blocker_code")
    profile_status = payload.get("profile_status")
    circuit_state = payload.get("circuit_state")
    age_raw = payload.get("age_seconds")
    if (
        not isinstance(agent_id, str)
        or isinstance(age_raw, bool)
        or not isinstance(age_raw, (int, float))
        or not math.isfinite(float(age_raw))
    ):
        return GateResult(
            "runtime_heartbeat", "FAIL", "malformed runtime heartbeat fields"
        )
    age_seconds = float(age_raw)

    reasons: list[str] = []
    if watcher_status != "running":
        reasons.append(f"watcher_status={watcher_status}")
    if db_status != "connected":
        reasons.append(f"database_status={db_status}")
    if blocker_code is not None:
        reasons.append(f"blocker_code={blocker_code}")
    if profile_status != "ready":
        reasons.append(f"profile_status={profile_status}")
    if circuit_state != "closed":
        reasons.append(f"circuit_state={circuit_state}")
    if age_seconds < -HEARTBEAT_MAX_FUTURE_SKEW_SECONDS:
        reasons.append(f"future_skew={age_seconds:.1f}s")
    if age_seconds > max_age_seconds:
        reasons.append(f"stale_age={age_seconds:.1f}s>{max_age_seconds:.0f}s")

    if reasons:
        return GateResult(
            "runtime_heartbeat",
            "FAIL",
            f"external heartbeat unhealthy for {agent_id}: {', '.join(reasons)}",
        )
    return GateResult(
        "runtime_heartbeat",
        "PASS",
        f"external heartbeat healthy for {agent_id} (age={age_seconds:.1f}s)",
    )


def check_inbox_fleet_health(
    *,
    database_url: str,
    max_age_seconds: float = DEFAULT_INBOX_HEARTBEAT_MAX_AGE_SECONDS,
    path_override: str | None = None,
) -> GateResult:
    if not database_url.strip():
        return GateResult(
            "inbox_fleet_health",
            "UNKNOWN",
            "DATABASE_URL is not set; cannot verify inbox fleet health",
        )
    sql = (
        "SELECT json_build_object("
        "'stuck_processing_count', ("
        "SELECT COUNT(*)::bigint FROM crawler_agent_results "
        "WHERE inbox_status = 'processing' "
        "AND (processing_expires_at IS NULL OR processing_expires_at <= NOW())"
        "), "
        "'heartbeats', COALESCE(("
        "SELECT json_agg(row_obj) FROM ("
        "SELECT json_build_object("
        "'processor_id', processor_id, "
        "'status', status, "
        "'age_seconds', EXTRACT(EPOCH FROM (NOW() - reported_at))::double precision"
        ") AS row_obj "
        "FROM crawler_agent_inbox_heartbeats "
        "ORDER BY reported_at DESC, processor_id ASC"
        ") ordered_hb"
        "), '[]'::json)"
        ");"
    )
    ok, payload, err = _run_psql_json_query(
        database_url=database_url,
        sql=sql,
        path_override=path_override,
    )
    if not ok:
        return GateResult(
            "inbox_fleet_health", "FAIL", f"inbox fleet query failed: {err}"
        )
    if not isinstance(payload, dict):
        return GateResult(
            "inbox_fleet_health", "FAIL", "unexpected inbox fleet query result shape"
        )
    stuck_count = payload.get("stuck_processing_count")
    hb_rows = payload.get("heartbeats")
    if (
        not _is_strict_int(stuck_count)
        or stuck_count < 0
        or not isinstance(hb_rows, list)
    ):
        return GateResult(
            "inbox_fleet_health", "FAIL", "malformed inbox fleet query payload"
        )
    if stuck_count > 0:
        return GateResult(
            "inbox_fleet_health",
            "FAIL",
            f"crawler_agent_results has {stuck_count} expired processing lease(s)",
        )
    if not hb_rows:
        return GateResult(
            "inbox_fleet_health",
            "UNKNOWN",
            "no crawler_agent_inbox_heartbeats rows found",
        )

    usable: list[tuple[str, float]] = []
    for row in hb_rows:
        if not isinstance(row, dict):
            return GateResult(
                "inbox_fleet_health", "FAIL", "unexpected inbox heartbeat row shape"
            )
        proc_id = row.get("processor_id")
        status = row.get("status")
        age_raw = row.get("age_seconds")
        if (
            not isinstance(proc_id, str)
            or not isinstance(status, str)
            or isinstance(age_raw, bool)
            or not isinstance(age_raw, (int, float))
            or not math.isfinite(float(age_raw))
        ):
            return GateResult(
                "inbox_fleet_health", "FAIL", "malformed inbox heartbeat row"
            )
        age_seconds = float(age_raw)
        if (
            status == "running"
            and -HEARTBEAT_MAX_FUTURE_SKEW_SECONDS <= age_seconds <= max_age_seconds
        ):
            usable.append((proc_id, age_seconds))

    if not usable:
        return GateResult(
            "inbox_fleet_health",
            "FAIL",
            f"0/{len(hb_rows)} inbox processors usable (running within [-60s, {max_age_seconds:.0f}s])",
        )
    rep_id, rep_age = usable[0]
    return GateResult(
        "inbox_fleet_health",
        "PASS",
        f"{len(usable)}/{len(hb_rows)} inbox processor(s) usable (rep={rep_id}, age={rep_age:.1f}s, stuck=0)",
    )


def _is_chrome_wrapper_or_helper(command: str) -> bool:
    tokens = command.split()
    if not tokens:
        return True
    first_bin = Path(tokens[0]).name.lower()
    if first_bin == "xvfb-run":
        return True
    if first_bin in ("sh", "bash", "dash", "zsh", "env") and any(
        Path(tok).name.lower() == "xvfb-run" for tok in tokens[1:4]
    ):
        return True
    if any(tok.startswith("--type=") for tok in tokens[1:]):
        return True
    return False


def check_chrome_pid_cap(
    *,
    pattern: str,
    worker_count_cap: int,
    crawler_host_scope: Literal["local", "remote"] = "local",
    path_override: str | None = None,
) -> GateResult:
    if crawler_host_scope == "remote":
        return GateResult(
            "chrome_pid_cap",
            "UNKNOWN",
            "crawler_host_scope=remote; local ps cannot attest remote crawler browser PIDs",
        )
    if not _is_strict_int(worker_count_cap) or worker_count_cap <= 0:
        return GateResult(
            "chrome_pid_cap", "FAIL", "worker_count_cap must be a positive int"
        )
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        return GateResult(
            "chrome_pid_cap", "FAIL", f"invalid chrome_pid_pattern regex: {exc}"
        )

    env = _scrubbed_child_env(path_override=path_override)
    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid,command"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return GateResult("chrome_pid_cap", "FAIL", "ps command failed or timed out")
    if proc.returncode != 0 or not proc.stdout.strip():
        return GateResult(
            "chrome_pid_cap",
            "FAIL",
            f"ps returned exit {proc.returncode} or empty output",
        )

    excluded_pids = {os.getpid(), os.getppid()}
    matched_pids: list[int] = []
    for line in proc.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        command = parts[1]
        if pid in excluded_pids:
            continue
        if "launch_gate_oracles.py" in command or "check_launch_gates.sh" in command:
            continue
        if _is_chrome_wrapper_or_helper(command):
            continue
        if compiled.search(command):
            matched_pids.append(pid)

    count = len(matched_pids)
    if count <= worker_count_cap:
        return GateResult(
            "chrome_pid_cap",
            "PASS",
            f"matched {count} Chrome PID(s) <= worker_count_cap ({worker_count_cap})",
        )
    return GateResult(
        "chrome_pid_cap",
        "FAIL",
        f"matched {count} Chrome PID(s) > worker_count_cap ({worker_count_cap})",
    )


def _probe_egp_crawl_flock(lock_path: Path) -> tuple[bool, str | None]:
    """Return (is_locked, error_reason) for .egp-crawl.lock without creating files."""
    try:
        st = lock_path.lstat()
    except FileNotFoundError:
        return False, None
    except OSError:
        return True, "could not inspect persistent profile lock"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return True, "persistent profile lock is not a regular file"

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(lock_path, flags)
    except OSError:
        return True, "could not open persistent profile lock"
    try:
        f_st = os.fstat(fd)
        if not stat.S_ISREG(f_st.st_mode):
            return True, "persistent profile lock is not a regular file"
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return True, f"active flock held on {EGP_CRAWL_LOCK_FILENAME}"
            return True, "failed to probe persistent profile flock"
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            return False, None
    finally:
        os.close(fd)


def check_browser_profile_dir(
    *,
    profile_root: Path,
    profile_mode: Literal["per-run", "persistent"] = "per-run",
    crawler_host_scope: Literal["local", "remote"] = "local",
    now_epoch: float | None = None,
) -> GateResult:
    if crawler_host_scope == "remote":
        return GateResult(
            "browser_profile_dir",
            "UNKNOWN",
            "crawler_host_scope=remote; local filesystem cannot attest remote browser profile dir",
        )
    if not profile_root.exists():
        return GateResult(
            "browser_profile_dir",
            "UNKNOWN",
            "browser profile root does not exist",
        )
    if not profile_root.is_dir():
        return GateResult(
            "browser_profile_dir",
            "FAIL",
            "browser profile root is not a directory",
        )
    try:
        entries = list(profile_root.iterdir())
    except OSError:
        return GateResult(
            "browser_profile_dir",
            "FAIL",
            "browser profile root is not readable",
        )

    if profile_mode == "persistent":
        found_locks = [
            entry.name for entry in entries if entry.name in CHROME_SINGLETON_LOCK_FILES
        ]
        if found_locks:
            return GateResult(
                "browser_profile_dir",
                "FAIL",
                f"persistent profile contains Chrome lock marker(s): {', '.join(sorted(found_locks))}",
            )
        locked, lock_reason = _probe_egp_crawl_flock(
            profile_root / EGP_CRAWL_LOCK_FILENAME
        )
        if locked:
            return GateResult(
                "browser_profile_dir",
                "FAIL",
                f"persistent profile is locked ({lock_reason})",
            )
        return GateResult(
            "browser_profile_dir",
            "PASS",
            "persistent browser profile directory is accessible and unlocked",
        )

    ref_time = time.time() if now_epoch is None else now_epoch
    total_dirs = 0
    stale_dirs = 0
    for entry in entries:
        try:
            entry_stat = entry.lstat()
        except OSError:
            return GateResult(
                "browser_profile_dir",
                "FAIL",
                "could not inspect entry in browser profile root",
            )
        if stat.S_ISLNK(entry_stat.st_mode):
            return GateResult(
                "browser_profile_dir",
                "FAIL",
                "unexpected symlink entry in per-run browser profile root",
            )
        if not stat.S_ISDIR(entry_stat.st_mode):
            continue
        total_dirs += 1
        if (ref_time - entry_stat.st_mtime) > PER_RUN_STALE_DIR_SECONDS:
            stale_dirs += 1

    if stale_dirs > 0:
        return GateResult(
            "browser_profile_dir",
            "FAIL",
            f"{stale_dirs}/{total_dirs} stale per-run profile dir(s) (>5 min old)",
        )
    return GateResult(
        "browser_profile_dir",
        "PASS",
        f"{total_dirs} per-run profile dir(s), 0 stale (>5 min old)",
    )


def _load_strict_json_file(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    raw, read_err = _read_bounded_text_file(path)
    if raw is None:
        return None, read_err or "could not read JSON file"
    try:
        parsed = _parse_strict_json(raw)
    except StrictJsonError as exc:
        return None, str(exc)
    if not isinstance(parsed, dict):
        return None, "JSON root must be an object"
    return parsed, None


def _verify_beta_runtime_evidence(
    evidence: Mapping[str, Any],
    *,
    expected_release_sha: str,
    expected_beta_protocol: str,
    now: datetime,
) -> list[str]:
    errors: list[str] = []
    if expected_beta_protocol not in ALLOWED_BETA_PROTOCOLS:
        errors.append("expected_beta_protocol_unsupported")

    collected_at = _parse_utc_timestamp(evidence.get("collected_at"))
    if collected_at is None:
        errors.append("collected_at_invalid")
    else:
        age = (now - collected_at).total_seconds()
        if age > RUNTIME_EVIDENCE_MAX_AGE_SECONDS:
            errors.append("runtime_evidence_stale")
        if age < -HEARTBEAT_MAX_FUTURE_SKEW_SECONDS:
            errors.append("runtime_evidence_future")

    if evidence.get("source_release_sha") != expected_release_sha:
        errors.append("source_release_sha_mismatch")

    role_revisions = evidence.get("role_revisions")
    if not isinstance(role_revisions, dict):
        errors.append("role_revisions_missing")
    else:
        for role in PYTHON_ROLES:
            re_obj = role_revisions.get(role)
            if not isinstance(re_obj, dict):
                errors.append(f"role_{role}_missing")
                continue
            if (
                re_obj.get("oci_revision") != expected_release_sha
                or re_obj.get("baked_release_sha") != expected_release_sha
            ):
                errors.append(f"role_{role}_revision_mismatch")
            img_id = re_obj.get("image_id")
            container_img_id = re_obj.get("container_image_id")
            if (
                not isinstance(img_id, str)
                or IMAGE_ID_RE.fullmatch(img_id) is None
                or img_id != container_img_id
            ):
                errors.append(f"role_{role}_image_identity_mismatch")

    if evidence.get("crawler_agent_protocol") != expected_beta_protocol:
        errors.append(
            f"crawler_agent_protocol_mismatch(expected={expected_beta_protocol})"
        )
    if evidence.get("profile_execution_backend") != "agent":
        errors.append("profile_execution_backend_not_agent")
    replicas = evidence.get("discovery_executor_replicas")
    if not _is_strict_int(replicas) or replicas < 1:
        errors.append("discovery_executor_replicas_must_be_at_least_1")
    return errors


def verify_release_and_topology(
    *,
    profile: GateProfile,
    expected_release_sha: str | None,
    runtime_evidence_path: Path | None,
    expected_beta_protocol: str = "primary",
    corroborated_header_sha: str | Sequence[str] | None = None,
    corroborated_metric_sha: str | Sequence[str] | None = None,
    release_manifest_path: Path | None = None,
    now: datetime | None = None,
) -> GateResult:
    if (
        not expected_release_sha
        or RELEASE_SHA_RE.fullmatch(expected_release_sha) is None
    ):
        return GateResult(
            "release_identity_topology",
            "UNKNOWN",
            "exact 40-char lowercase hex --expected-release-sha is required",
        )
    if runtime_evidence_path is None:
        return GateResult(
            "release_identity_topology",
            "UNKNOWN",
            "--runtime-evidence is required to attest release identity and profile topology",
        )
    evidence, load_err = _load_strict_json_file(runtime_evidence_path)
    if evidence is None:
        return GateResult(
            "release_identity_topology",
            "FAIL",
            f"runtime evidence invalid: {load_err}",
        )

    ref_now = now or datetime.now(UTC)
    errors: list[str] = []
    if profile == "supervised-legacy":
        scripts_dir = str(REPO_ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        try:
            import track_bc_verify
        except Exception:
            return GateResult(
                "release_identity_topology",
                "FAIL",
                "failed to import scripts/track_bc_verify.py",
            )

        report = track_bc_verify.verify_runtime_evidence(
            evidence,
            expected_release_sha=expected_release_sha,
            observed_at=ref_now,
        )
        if report.status != "accepted":
            errors.extend(report.errors)
    else:
        errors.extend(
            _verify_beta_runtime_evidence(
                evidence,
                expected_release_sha=expected_release_sha,
                expected_beta_protocol=expected_beta_protocol,
                now=ref_now,
            )
        )

    header_shas = (
        [corroborated_header_sha]
        if isinstance(corroborated_header_sha, str)
        else list(corroborated_header_sha or ())
    )
    if any(sha != expected_release_sha for sha in header_shas):
        errors.append("http_header_release_sha_conflict")

    metric_shas = (
        [corroborated_metric_sha]
        if isinstance(corroborated_metric_sha, str)
        else list(corroborated_metric_sha or ())
    )
    if any(sha != expected_release_sha for sha in metric_shas):
        errors.append("metrics_release_sha_conflict")

    if release_manifest_path is not None:
        manifest_obj, manifest_err = _load_strict_json_file(release_manifest_path)
        if manifest_obj is None:
            errors.append(f"release_manifest_invalid:{manifest_err}")
        else:
            scripts_dir = str(REPO_ROOT / "scripts")
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            try:
                import release_manifest as _release_manifest_mod

                _release_manifest_mod.validate_release_manifest_structure(manifest_obj)
            except Exception:
                errors.append("release_manifest_schema_invalid")
            else:
                if manifest_obj.get("git_sha") != expected_release_sha:
                    errors.append("release_manifest_sha_conflict")
                manifest_roles = manifest_obj.get("roles")
                ev_roles = evidence.get("role_revisions")
                if isinstance(manifest_roles, Mapping) and isinstance(
                    ev_roles, Mapping
                ):
                    for role in PYTHON_ROLES:
                        ev_role = ev_roles.get(role)
                        man_role = manifest_roles.get(role)
                        if not isinstance(ev_role, Mapping) or not isinstance(
                            man_role, Mapping
                        ):
                            errors.append(f"role_{role}_manifest_binding_missing")
                            continue
                        allowed_digests = {
                            man_role.get("config_digest"),
                            man_role.get("manifest_digest"),
                        }
                        img_id = ev_role.get("image_id")
                        container_img_id = ev_role.get("container_image_id")
                        if (
                            not isinstance(img_id, str)
                            or not isinstance(container_img_id, str)
                            or img_id not in allowed_digests
                            or container_img_id not in allowed_digests
                        ):
                            errors.append(f"role_{role}_manifest_digest_mismatch")

    if errors:
        return GateResult(
            "release_identity_topology",
            "FAIL",
            f"release/topology verification failed: {', '.join(errors)}",
        )
    return GateResult(
        "release_identity_topology",
        "PASS",
        f"verified {profile} topology and release SHA {expected_release_sha[:12]}",
    )


def verify_gc_c1_receipt(
    *,
    receipt_path: Path | None,
    profile: GateProfile,
    expected_release_sha: str | None,
    target_deployment: str | None,
    verified_manifest_sha256: str | None,
    expected_completion_protocol: str = "c1-v1",
    release_manifest_path: Path | None = None,
    now: datetime | None = None,
) -> GateResult:
    if expected_completion_protocol not in GC_C1_ALLOWED_COMPLETION_PROTOCOLS:
        return GateResult(
            "gc_c1_receipt",
            "FAIL",
            f"expected completion protocol {expected_completion_protocol!r} is not in allowlist",
        )
    if receipt_path is None:
        return GateResult(
            "gc_c1_receipt",
            "UNKNOWN",
            "--gc-c1-receipt is required",
        )
    if not _is_nonempty_str(target_deployment):
        return GateResult(
            "gc_c1_receipt",
            "UNKNOWN",
            "--target-deployment is required for GC-C1 deployment binding",
        )
    if (
        not expected_release_sha
        or RELEASE_SHA_RE.fullmatch(expected_release_sha) is None
    ):
        return GateResult(
            "gc_c1_receipt",
            "UNKNOWN",
            "valid --expected-release-sha is required for GC-C1 binding",
        )
    if (
        not verified_manifest_sha256
        or SHA256_HEX_RE.fullmatch(verified_manifest_sha256) is None
    ):
        return GateResult(
            "gc_c1_receipt",
            "UNKNOWN",
            "verified migration manifest SHA-256 unavailable for GC-C1 binding",
        )

    receipt, load_err = _load_strict_json_file(receipt_path)
    if receipt is None:
        return GateResult("gc_c1_receipt", "FAIL", f"GC-C1 receipt invalid: {load_err}")

    errors: list[str] = []
    extra_keys = sorted(set(receipt) - GC_C1_ALLOWED_TOP_LEVEL_KEYS)
    if extra_keys:
        errors.append(f"unexpected_keys:{','.join(extra_keys)}")

    if receipt.get("schema_type") != "egp_gc_c1_activation_receipt":
        errors.append("schema_type_invalid")
    if (
        not _is_strict_int(receipt.get("schema_version"))
        or receipt.get("schema_version") != 1
    ):
        errors.append("schema_version_invalid")
    if receipt.get("gate") != "GC-C1":
        errors.append("gate_invalid")
    if receipt.get("target_deployment") != target_deployment:
        errors.append("target_deployment_mismatch")
    if receipt.get("profile") != profile:
        errors.append("profile_mismatch")
    if receipt.get("release_sha") != expected_release_sha:
        errors.append("release_sha_mismatch")
    if receipt.get("migration_manifest_sha256") != verified_manifest_sha256:
        errors.append("migration_manifest_sha256_mismatch")
    receipt_protocol = receipt.get("completion_protocol_version")
    if (
        receipt_protocol not in GC_C1_ALLOWED_COMPLETION_PROTOCOLS
        or receipt_protocol != expected_completion_protocol
    ):
        errors.append("completion_protocol_version_unsupported")
    if receipt.get("activation_state") != "activated":
        errors.append("activation_state_not_activated")
    if not _is_nonempty_str(receipt.get("activation_evidence_ref")):
        errors.append("activation_evidence_ref_missing")

    ref_now = now or datetime.now(UTC)
    activated_at = _parse_utc_timestamp(receipt.get("activated_at"))
    issued_at = _parse_utc_timestamp(receipt.get("issued_at"))
    if activated_at is None:
        errors.append("activated_at_invalid")
    if issued_at is None:
        errors.append("issued_at_invalid")
    if activated_at is not None and issued_at is not None:
        if activated_at > issued_at:
            errors.append("activated_at_after_issued_at")
        issue_age = (ref_now - issued_at).total_seconds()
        if issue_age > GC_C1_MAX_RECEIPT_AGE_SECONDS:
            errors.append("issued_at_stale")
        if issue_age < -GC_C1_MAX_FUTURE_SKEW_SECONDS:
            errors.append("issued_at_future")

    fence = receipt.get("old_promoter_fence")
    if not isinstance(fence, dict):
        errors.append("old_promoter_fence_missing")
    else:
        extra_fence = sorted(set(fence) - GC_C1_ALLOWED_FENCE_KEYS)
        if extra_fence:
            errors.append(f"old_promoter_fence_unexpected_keys:{','.join(extra_fence)}")
        if fence.get("verified") is not True:
            errors.append("old_promoter_fence_not_verified")
        if (
            not _is_strict_int(fence.get("unknown_writers"))
            or fence.get("unknown_writers") != 0
        ):
            errors.append("unknown_writers_nonzero")
        if fence.get("bypass_permitted") is not False:
            errors.append("fence_bypass_permitted")
        roles = fence.get("inventoried_roles")
        if not isinstance(roles, list) or not all(isinstance(r, str) for r in roles):
            errors.append("inventoried_roles_invalid")
        elif not GC_C1_REQUIRED_WRITER_ROLES.issubset(set(roles)):
            errors.append("inventoried_roles_incomplete")

    backout = receipt.get("backout")
    if not isinstance(backout, dict):
        errors.append("backout_missing")
    else:
        extra_backout = sorted(set(backout) - GC_C1_ALLOWED_BACKOUT_KEYS)
        if extra_backout:
            errors.append(f"backout_unexpected_keys:{','.join(extra_backout)}")
        mode = backout.get("mode")
        if backout.get("bypass_guard_permitted") is not False:
            errors.append("backout_bypass_guard_permitted")
        if mode == "c1_compatible_release":
            compat_sha = backout.get("compatible_release_sha")
            if (
                not isinstance(compat_sha, str)
                or RELEASE_SHA_RE.fullmatch(compat_sha) is None
            ):
                errors.append("compatible_release_sha_invalid")
            elif compat_sha == expected_release_sha:
                errors.append("compatible_release_sha_matches_release_sha")
            if not _is_nonempty_str(backout.get("compatibility_evidence_ref")):
                errors.append("compatibility_evidence_ref_missing")
        elif mode == "admissions_off":
            if backout.get("compatible_release_sha") is not None:
                errors.append("compatible_release_sha_forbidden_for_admissions_off")
            if backout.get("compatibility_evidence_ref") is not None:
                errors.append("compatibility_evidence_ref_forbidden_for_admissions_off")
        else:
            errors.append("backout_mode_invalid")

    signoffs = receipt.get("signoffs")
    if not isinstance(signoffs, dict):
        errors.append("signoffs_missing")
    else:
        extra_signoffs = sorted(set(signoffs) - set(GC_C1_REQUIRED_SIGNOFF_ROLES))
        if extra_signoffs:
            errors.append(f"signoffs_unexpected_roles:{','.join(extra_signoffs)}")
        for role in GC_C1_REQUIRED_SIGNOFF_ROLES:
            entry = signoffs.get(role)
            if not isinstance(entry, dict):
                errors.append(f"signoff_{role}_missing")
                continue
            extra_entry = sorted(set(entry) - GC_C1_ALLOWED_SIGNOFF_ENTRY_KEYS)
            if extra_entry:
                errors.append(f"signoff_{role}_unexpected_keys:{','.join(extra_entry)}")
            if entry.get("decision") != "approved":
                errors.append(f"signoff_{role}_not_approved")
            if not _is_nonempty_str(entry.get("approver")):
                errors.append(f"signoff_{role}_approver_missing")
            signed_at = _parse_utc_timestamp(entry.get("signed_at"))
            if signed_at is None:
                errors.append(f"signoff_{role}_signed_at_invalid")
            elif issued_at is not None and signed_at > issued_at:
                errors.append(f"signoff_{role}_signed_after_issued")

    if release_manifest_path is not None:
        manifest_obj, manifest_err = _load_strict_json_file(release_manifest_path)
        if manifest_obj is None:
            errors.append(f"release_manifest_invalid:{manifest_err}")
        else:
            scripts_dir = str(REPO_ROOT / "scripts")
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            try:
                import release_manifest as _release_manifest_mod

                cap = _release_manifest_mod.verify_capture_completion_capability(
                    manifest_obj
                )
            except Exception:
                errors.append("release_manifest_c1_capability_invalid")
            else:
                if manifest_obj.get("git_sha") != expected_release_sha:
                    errors.append("release_manifest_sha_conflict")
                if cap["migrations_manifest_sha256"] != verified_manifest_sha256:
                    errors.append("release_manifest_migration_ledger_conflict")
                if cap["completion_protocol_version"] != receipt_protocol:
                    errors.append("release_manifest_completion_protocol_conflict")

    if errors:
        return GateResult(
            "gc_c1_receipt",
            "FAIL",
            f"GC-C1 receipt rejected: {', '.join(errors)}",
        )
    return GateResult(
        "gc_c1_receipt",
        "PASS",
        "GC-C1 receipt verified for deployment & manifest binding "
        "(note: authoritative external activation-state lookup is required to prevent replay of superseded receipts)",
    )


def run_admission_probe(
    *,
    api_url: str,
    tenant_id: str | None,
    bearer_token: str | None,
) -> GateResult:
    if not tenant_id:
        return GateResult(
            "admission_probe", "FAIL", "--tenant-id is required for admission probe"
        )
    try:
        normalized_tenant = str(UUID(tenant_id))
    except ValueError:
        return GateResult("admission_probe", "FAIL", "--tenant-id must be a valid UUID")
    if not bearer_token or not bearer_token.strip():
        return GateResult(
            "admission_probe",
            "FAIL",
            "bearer token is required (use --bearer-file, protected env, or --bearer-stdin)",
        )
    token = bearer_token.strip()
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in token):
        return GateResult(
            "admission_probe",
            "FAIL",
            "bearer token contains invalid whitespace or control characters",
        )

    probe_url = f"{api_url.rstrip('/')}/v1/rules/recrawl"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    body = json.dumps({"tenant_id": normalized_tenant}).encode("utf-8")

    try:
        first_status, first_headers, first_body = _http_request(
            probe_url, method="POST", headers=headers, body=body
        )
    except (ConnectionError, ValueError):
        return GateResult(
            "admission_probe",
            "FAIL",
            "first recrawl POST transport or request validation failed; aborted second POST",
        )

    if first_status != 202 or not _is_json_content_type(first_headers):
        return GateResult(
            "admission_probe",
            "FAIL",
            f"first recrawl POST returned HTTP {first_status} (expected 202 JSON); aborted second POST",
        )
    try:
        first_json = _parse_strict_json(first_body.decode("utf-8"))
    except (UnicodeDecodeError, StrictJsonError):
        return GateResult(
            "admission_probe",
            "FAIL",
            "first recrawl POST 202 JSON invalid; aborted second POST",
        )
    if not isinstance(first_json, dict) or not _is_nonempty_str(
        first_json.get("request_id")
    ):
        return GateResult(
            "admission_probe",
            "FAIL",
            "first recrawl POST 202 missing non-empty request_id; aborted second POST",
        )

    try:
        second_status, second_headers, second_body = _http_request(
            probe_url, method="POST", headers=headers, body=body
        )
    except (ConnectionError, ValueError):
        return GateResult(
            "admission_probe",
            "FAIL",
            "second recrawl POST transport or request validation failed",
        )

    if second_status != 429 or not _is_json_content_type(second_headers):
        return GateResult(
            "admission_probe",
            "FAIL",
            f"second recrawl POST returned HTTP {second_status} (expected 429 JSON)",
        )
    try:
        second_json = _parse_strict_json(second_body.decode("utf-8"))
    except (UnicodeDecodeError, StrictJsonError):
        return GateResult(
            "admission_probe", "FAIL", "second recrawl POST 429 JSON invalid"
        )
    if (
        not isinstance(second_json, dict)
        or second_json.get("code") != "run_admission_queued"
    ):
        return GateResult(
            "admission_probe",
            "FAIL",
            f"second recrawl 429 code={second_json.get('code') if isinstance(second_json, dict) else None!r} (expected 'run_admission_queued')",
        )
    return GateResult(
        "admission_probe",
        "PASS",
        "admission probe verified 202(request_id) followed by 429(code=run_admission_queued)",
    )


def mandatory_gates_for_profile(profile: GateProfile) -> tuple[str, ...]:
    if profile == "supervised-legacy":
        return MANDATORY_GATES_SUPERVISED_LEGACY
    if profile == "full-agent-beta":
        return MANDATORY_GATES_FULL_AGENT_BETA
    raise ValueError(f"unsupported profile: {profile}")


def evaluate_gate_inventory(
    *,
    profile: GateProfile,
    results: Mapping[str, GateResult],
    probe_admission_requested: bool,
) -> tuple[int, list[str]]:
    required_ids = list(mandatory_gates_for_profile(profile))
    if probe_admission_requested:
        required_ids.append("admission_probe")
    failed: list[str] = []
    for gate_id in required_ids:
        result = results.get(gate_id)
        if result is None or result.status != "PASS":
            failed.append(gate_id)
    return (0 if not failed else 1), failed


def _extract_release_metric_shas(
    *expositions: ParsedExposition | None,
) -> list[str]:
    found: list[str] = []
    for exposition in expositions:
        if exposition is None:
            continue
        family = exposition.families.get("egp_release_info")
        if family is None:
            continue
        for sample in family.samples:
            sha = sample.labels.get("release_sha")
            if sha is not None:
                found.append(sha)
    return found


def run_launch_gates(config: LaunchGateConfig) -> LaunchGateSummary:
    results: dict[str, GateResult] = {}
    observed_header_shas: list[str] = []

    live_res, live_header_shas = check_api_live_with_headers(config.live_url)
    results["api_live"] = live_res
    observed_header_shas.extend(live_header_shas)

    ready_res, ready_header_shas = check_api_ready(config.ready_url)
    results["api_ready"] = ready_res
    observed_header_shas.extend(ready_header_shas)

    manifest_res, verified_manifest_sha = check_migration_manifest(
        migrations_dir=config.migrations_dir,
        python_bin=config.python_bin,
        repo_root=config.repo_root,
    )
    results["migration_manifest"] = manifest_res

    api_metrics_parsed, api_metrics_err, api_metrics_header_shas = (
        fetch_prometheus_metrics(
            url=config.metrics_url,
            bearer_token=config.metrics_scrape_token,
        )
    )
    observed_header_shas.extend(api_metrics_header_shas)
    results.update(
        evaluate_api_metric_gates(
            api_metrics_parsed=api_metrics_parsed,
            api_metrics_error=api_metrics_err,
        )
    )

    worker_metrics_parsed, worker_metrics_err, worker_metrics_header_shas = (
        fetch_prometheus_metrics(
            url=config.worker_metrics_url,
            file_path=config.worker_metrics_file,
        )
    )
    observed_header_shas.extend(worker_metrics_header_shas)
    results.update(
        evaluate_worker_metric_gates(
            worker_metrics_parsed=worker_metrics_parsed,
            worker_metrics_error=worker_metrics_err,
            worker_count_cap=config.worker_count_cap,
            max_concurrent_runs_cap=config.max_concurrent_runs_cap,
            profile=config.profile,
        )
    )

    results["tenant_integrity_audit"] = check_tenant_integrity_audit(
        database_url=config.database_url,
        python_bin=config.python_bin,
        repo_root=config.repo_root,
    )
    results["runtime_heartbeat"] = check_runtime_heartbeat(
        database_url=config.database_url,
        expected_agent_id=config.expected_agent_id,
        max_age_seconds=config.runtime_heartbeat_max_age_seconds,
    )
    if config.profile == "full-agent-beta":
        results["inbox_fleet_health"] = check_inbox_fleet_health(
            database_url=config.database_url,
            max_age_seconds=config.inbox_heartbeat_max_age_seconds,
        )

    results["chrome_pid_cap"] = check_chrome_pid_cap(
        pattern=config.chrome_pid_pattern,
        worker_count_cap=config.worker_count_cap,
        crawler_host_scope=config.crawler_host_scope,
    )
    results["browser_profile_dir"] = check_browser_profile_dir(
        profile_root=config.profile_root,
        profile_mode=config.profile_mode,
        crawler_host_scope=config.crawler_host_scope,
    )

    results["release_identity_topology"] = verify_release_and_topology(
        profile=config.profile,
        expected_release_sha=config.expected_release_sha,
        runtime_evidence_path=config.runtime_evidence_path,
        expected_beta_protocol=config.expected_beta_protocol,
        corroborated_header_sha=observed_header_shas,
        corroborated_metric_sha=_extract_release_metric_shas(
            api_metrics_parsed, worker_metrics_parsed
        ),
        release_manifest_path=config.release_manifest_path,
    )
    results["gc_c1_receipt"] = verify_gc_c1_receipt(
        receipt_path=config.gc_c1_receipt_path,
        profile=config.profile,
        expected_release_sha=config.expected_release_sha,
        target_deployment=config.target_deployment,
        verified_manifest_sha256=verified_manifest_sha,
        expected_completion_protocol=config.expected_completion_protocol,
        release_manifest_path=config.release_manifest_path,
    )

    prereq_code, _ = evaluate_gate_inventory(
        profile=config.profile,
        results=results,
        probe_admission_requested=False,
    )
    if config.probe_admission:
        if prereq_code == 0:
            results["admission_probe"] = run_admission_probe(
                api_url=config.api_url,
                tenant_id=config.probe_tenant_id,
                bearer_token=config.probe_bearer_token,
            )
        else:
            results["admission_probe"] = GateResult(
                "admission_probe",
                "SKIP",
                "aborted write probe because one or more mandatory read-only prerequisites did not PASS",
            )

    exit_code, failed_gates = evaluate_gate_inventory(
        profile=config.profile,
        results=results,
        probe_admission_requested=config.probe_admission,
    )
    return LaunchGateSummary(
        profile=config.profile,
        exit_code=exit_code,
        results=results,
        failed_gates=failed_gates,
    )


def _positive_int(raw: str) -> int:
    try:
        val = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if val <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return val


def _positive_float(raw: str) -> float:
    try:
        val = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite positive number") from exc
    if not math.isfinite(val) or val <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return val


def _normalize_profile_mode(raw: str) -> Literal["per-run", "persistent"]:
    normalized = raw.strip().lower().replace("_", "-")
    if normalized == "per-run":
        return "per-run"
    if normalized == "persistent":
        return "persistent"
    raise argparse.ArgumentTypeError("must be 'per-run' (or 'per_run') or 'persistent'")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--profile",
        choices=("supervised-legacy", "full-agent-beta"),
        default="supervised-legacy",
    )
    parser.add_argument("--api-url", default="http://localhost:8000")
    parser.add_argument("--live-url", default=None)
    parser.add_argument("--ready-url", default=None)
    parser.add_argument("--metrics-url", default=None)
    parser.add_argument("--metrics-token-file", type=Path, default=None)
    parser.add_argument("--migrations-dir", type=Path, default=DEFAULT_MIGRATIONS_DIR)
    parser.add_argument(
        "--profile-root",
        type=Path,
        default=Path.home() / ".egp" / "profiles",
    )
    parser.add_argument(
        "--profile-mode",
        type=_normalize_profile_mode,
        default="per-run",
    )
    parser.add_argument(
        "--crawler-host-scope",
        choices=("local", "remote"),
        default="local",
    )
    parser.add_argument("--worker-count-cap", type=_positive_int, default=1)
    parser.add_argument("--max-concurrent-runs-cap", type=_positive_int, default=None)
    parser.add_argument(
        "--chrome-pid-pattern",
        default=DEFAULT_CHROME_PID_PATTERN,
    )
    parser.add_argument("--expected-release-sha", default=None)
    parser.add_argument("--runtime-evidence", type=Path, default=None)
    parser.add_argument("--release-manifest", type=Path, default=None)
    parser.add_argument("--gc-c1-receipt", type=Path, default=None)
    parser.add_argument("--target-deployment", default=None)
    parser.add_argument(
        "--expected-completion-protocol",
        choices=tuple(sorted(GC_C1_ALLOWED_COMPLETION_PROTOCOLS)),
        default="c1-v1",
    )
    parser.add_argument(
        "--expected-beta-protocol",
        choices=tuple(sorted(ALLOWED_BETA_PROTOCOLS)),
        default="primary",
    )
    parser.add_argument("--expected-agent-id", default=None)

    worker_metrics_group = parser.add_mutually_exclusive_group()
    worker_metrics_group.add_argument("--worker-metrics-url", default=None)
    worker_metrics_group.add_argument("--worker-metrics-file", type=Path, default=None)

    parser.add_argument(
        "--runtime-heartbeat-max-age-seconds",
        type=_positive_float,
        default=DEFAULT_RUNTIME_HEARTBEAT_MAX_AGE_SECONDS,
    )
    parser.add_argument(
        "--inbox-heartbeat-max-age-seconds",
        type=_positive_float,
        default=DEFAULT_INBOX_HEARTBEAT_MAX_AGE_SECONDS,
    )
    parser.add_argument("--probe-admission", action="store_true")
    parser.add_argument("--tenant-id", default=None)

    bearer_group = parser.add_mutually_exclusive_group()
    bearer_group.add_argument("--bearer-file", type=Path, default=None)
    bearer_group.add_argument("--bearer-stdin", action="store_true")

    parser.add_argument("--json", action="store_true", dest="json_output")
    return parser


def _resolve_bearer_token(args: argparse.Namespace) -> str | None:
    if args.bearer_file is not None:
        raw, err = _read_bounded_text_file(args.bearer_file, max_bytes=64 * 1024)
        return raw.strip() if err is None and raw is not None else None
    if args.bearer_stdin:
        return sys.stdin.read(64 * 1024).strip()
    env_token = os.environ.get("LAUNCH_GATE_PROBE_BEARER", "").strip()
    return env_token or None


def _resolve_metrics_scrape_token(args: argparse.Namespace) -> str | None:
    if args.metrics_token_file is not None:
        raw, err = _read_bounded_text_file(args.metrics_token_file, max_bytes=64 * 1024)
        return raw.strip() if err is None and raw is not None else None
    env_token = os.environ.get("EGP_METRICS_SCRAPE_TOKEN", "").strip()
    return env_token or None


def _contains_forbidden_bearer_flag(raw_argv: Sequence[str]) -> bool:
    for arg in raw_argv:
        if arg == "--bearer" or arg.startswith("--bearer="):
            return True
    return False


def _contains_forbidden_metrics_token_flag(raw_argv: Sequence[str]) -> bool:
    for arg in raw_argv:
        if arg == "--metrics-token" or arg.startswith("--metrics-token="):
            return True
    return False


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if _contains_forbidden_bearer_flag(raw_argv):
        print(
            "error: --bearer on argv is forbidden (leaks via ps/history); "
            "use --bearer-file, protected env, or --bearer-stdin",
            file=sys.stderr,
        )
        return 2
    if _contains_forbidden_metrics_token_flag(raw_argv):
        print(
            "error: --metrics-token on argv is forbidden (leaks via ps/history); "
            "use --metrics-token-file or EGP_METRICS_SCRAPE_TOKEN",
            file=sys.stderr,
        )
        return 2

    parser = _build_parser()
    args = parser.parse_args(raw_argv)

    bearer_token = _resolve_bearer_token(args) if args.probe_admission else None
    metrics_scrape_token = _resolve_metrics_scrape_token(args)
    for secret_key in [
        k
        for k in list(os.environ)
        if k == "LAUNCH_GATE_PROBE_BEARER"
        or k.endswith("_PROBE_BEARER")
        or k == "EGP_METRICS_SCRAPE_TOKEN"
        or k.endswith("_METRICS_TOKEN")
        or k.endswith("_SCRAPE_TOKEN")
    ]:
        os.environ.pop(secret_key, None)

    api_url = args.api_url.rstrip("/")
    config = LaunchGateConfig(
        profile=args.profile,
        api_url=api_url,
        live_url=args.live_url or f"{api_url}/live",
        ready_url=args.ready_url or f"{api_url}/ready",
        metrics_url=args.metrics_url or f"{api_url}/metrics",
        database_url=os.environ.get("DATABASE_URL", ""),
        migrations_dir=args.migrations_dir,
        profile_root=args.profile_root,
        profile_mode=args.profile_mode,
        crawler_host_scope=args.crawler_host_scope,
        worker_count_cap=args.worker_count_cap,
        max_concurrent_runs_cap=args.max_concurrent_runs_cap,
        chrome_pid_pattern=args.chrome_pid_pattern,
        expected_release_sha=args.expected_release_sha,
        runtime_evidence_path=args.runtime_evidence,
        release_manifest_path=args.release_manifest,
        gc_c1_receipt_path=args.gc_c1_receipt,
        target_deployment=args.target_deployment,
        expected_completion_protocol=args.expected_completion_protocol,
        expected_beta_protocol=args.expected_beta_protocol,
        expected_agent_id=args.expected_agent_id,
        worker_metrics_url=args.worker_metrics_url,
        worker_metrics_file=args.worker_metrics_file,
        runtime_heartbeat_max_age_seconds=args.runtime_heartbeat_max_age_seconds,
        inbox_heartbeat_max_age_seconds=args.inbox_heartbeat_max_age_seconds,
        probe_admission=bool(args.probe_admission),
        probe_tenant_id=args.tenant_id,
        probe_bearer_token=bearer_token,
        metrics_scrape_token=metrics_scrape_token,
        python_bin=sys.executable,
        repo_root=REPO_ROOT,
    )

    summary = run_launch_gates(config)
    ordered_ids = list(mandatory_gates_for_profile(summary.profile))
    if config.probe_admission:
        ordered_ids.append("admission_probe")

    if args.json_output:
        payload = {
            "profile": summary.profile,
            "status": "pass" if summary.exit_code == 0 else "fail",
            "exit_code": summary.exit_code,
            "failed_gates": summary.failed_gates,
            "gates": [
                {
                    "gate_id": gid,
                    "status": summary.results[gid].status
                    if gid in summary.results
                    else "UNKNOWN",
                    "detail": summary.results[gid].detail
                    if gid in summary.results
                    else "mandatory gate did not execute",
                }
                for gid in ordered_ids
            ],
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"Launch Gate Verification (profile={summary.profile})")
        print("-" * 60)
        for gid in ordered_ids:
            res = summary.results.get(
                gid, GateResult(gid, "UNKNOWN", "mandatory gate did not execute")
            )
            print(f"  [{res.status:<7}] {gid}: {res.detail}")
        print("-" * 60)
        if summary.exit_code == 0:
            print(f"PASS: all {len(ordered_ids)} mandatory gate(s) verified.")
        else:
            print(
                f"FAIL: {len(summary.failed_gates)} gate(s) did not PASS: "
                + ", ".join(summary.failed_gates)
            )
    return summary.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
