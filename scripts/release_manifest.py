#!/usr/bin/env python3
"""Build-once OCI candidate inspector and deterministic release manifest generator."""

from __future__ import annotations

import argparse
import ast
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
from typing import Any, Literal
import unicodedata
from urllib.parse import urlsplit
import zipfile
import zlib

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.check_migration_manifest import render_manifest  # noqa: E402

MAX_OCI_JSON_BYTES = 1_048_576
STREAM_CHUNK_BYTES = 65_536
MAX_LAYER_UNCOMPRESSED_BYTES = 4 * 1024 * 1024 * 1024

_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_POLICY_VERSION_RE = re.compile(r"^v[0-9]+$")
_MIGRATION_NAME_RE = re.compile(r"^[0-9]{3}_[a-z0-9_]+\.sql$")
_URL_SPLIT_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://([^/?#]*)(.*)$")
_STRICT_IPV4_RE = re.compile(r"^(?:0|[1-9][0-9]{0,2})(?:\.(?:0|[1-9][0-9]{0,2})){3}$")
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_TLD_RE = re.compile(r"^(?:[a-z]{2,}|xn--[a-z0-9]{2,})$")
_CONTROL_OR_SPACE_RE = re.compile(r"[\s\x00-\x1f\x7f-\x9f\ufeff\\]")
_POSITIVE_PORT_RE = re.compile(r"^[1-9][0-9]*$")
_SIGNED_INT_RE = re.compile(r"^[+-]?[0-9]+$")

IMAGE_KEYS: tuple[Literal["api", "worker", "web"], ...] = ("api", "worker", "web")
ROLE_TO_IMAGE_KEY: dict[str, Literal["api", "worker", "web"]] = {
    "migrate": "api",
    "api": "api",
    "webhook-executor": "api",
    "crawler-agent-inbox-executor": "api",
    "discovery-executor": "worker",
    "web": "web",
}

OCI_INDEX_MEDIA_TYPES: frozenset[str] = frozenset(
    {
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
    }
)
OCI_MANIFEST_MEDIA_TYPES: frozenset[str] = frozenset(
    {
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    }
)
OCI_CONFIG_MEDIA_TYPES: frozenset[str] = frozenset(
    {
        "application/vnd.oci.image.config.v1+json",
        "application/vnd.docker.container.image.v1+json",
    }
)
OCI_GZIP_LAYER_MEDIA_TYPES: frozenset[str] = frozenset(
    {
        "application/vnd.oci.image.layer.v1.tar+gzip",
        "application/vnd.docker.image.rootfs.diff.tar.gzip",
    }
)
OCI_UNCOMPRESSED_LAYER_MEDIA_TYPES: frozenset[str] = frozenset(
    {
        "application/vnd.oci.image.layer.v1.tar",
        "application/vnd.docker.image.rootfs.diff.tar",
    }
)
OCI_SUPPORTED_LAYER_MEDIA_TYPES: frozenset[str] = (
    OCI_GZIP_LAYER_MEDIA_TYPES | OCI_UNCOMPRESSED_LAYER_MEDIA_TYPES
)

PLACEHOLDER_DOMAIN_SUFFIXES: tuple[str, ...] = (
    "example.com",
    "example.net",
    "example.org",
    "invalid",
    "test",
    "example",
)

WEB_API_LABEL = "com.egp.web.api_base_url"
WEB_SITE_LABEL = "com.egp.web.site_url"
OCI_REVISION_LABEL = "org.opencontainers.image.revision"
REQUIRED_C1_MIGRATION = "041_capture_completion_receipts.sql"
SERVING_ENFORCEMENT_ENV = "EGP_VERIFIED_ARTIFACT_SERVING_ENFORCED"

TRUSTED_CI_REPOSITORY = "SubhajL/egp"
TRUSTED_CI_WORKFLOW_NAME = "CI Pipeline"
TRUSTED_CI_WORKFLOW_PATH = ".github/workflows/ci.yml"
TRUSTED_PROMOTION_WORKFLOW_PATH = ".github/workflows/publish-images.yml"
TRUSTED_PRODUCTION_REGISTRY = "ghcr.io"
TRUSTED_PRODUCTION_REPO_PREFIX = "ghcr.io/subhajl/egp"
REHEARSAL_REPO_PREFIX = "ghcr.io/subhajl/egp-rehearsal"
REQUIRED_CI_JOB_NAMES: tuple[str, ...] = (
    "Python Lint & Format",
    "Frontend Lint & Typecheck",
    "Database Migrations",
    "Python Tests",
    "Frontend Build",
    "Critical Playwright Smoke",
    "Build Docker Images",
)
PROMOTION_REQUIRED_JOB_NAMES: tuple[str, ...] = (
    "verify-candidate",
    "promote-images",
)
CANDIDATE_BUNDLE_REQUIRED_FILES: frozenset[str] = frozenset(
    {
        "egp-api.oci.tar",
        "egp-worker.oci.tar",
        "egp-web.oci.tar",
        "release-manifest.json",
    }
)
MAX_CANDIDATE_ZIP_MEMBER_BYTES = 4 * 1024 * 1024 * 1024
PROMOTION_RECEIPT_SCHEMA_TYPE = "egp_promotion_receipt"
PROMOTION_RECEIPT_SCHEMA_VERSION = 1
CAPTURE_COMPLETION_ACTIVATION_PROTOCOL = "c1-v1"
_OCI_REPO_PREFIX_RE = re.compile(
    r"^[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+$"
)
_MANIFEST_TOP_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "git_sha",
        "candidate_bundle_name",
        "images",
        "roles",
        "migrations",
        "openapi",
        "capture_completion",
        "web_artifact",
        "db_security_policy",
    }
)
_MANIFEST_IMAGE_BASE_KEYS: frozenset[str] = frozenset(
    {
        "archive_path",
        "archive_sha256",
        "archive_size_bytes",
        "manifest_digest",
        "config_digest",
        "media_type",
        "platform",
        "revision",
        "user",
        "layer_digests",
    }
)
_MANIFEST_ROLE_KEYS: frozenset[str] = frozenset(
    {
        "image_key",
        "archive_path",
        "archive_sha256",
        "manifest_digest",
        "config_digest",
        "platform",
        "revision",
    }
)
_MANIFEST_MIGRATION_KEYS: frozenset[str] = frozenset(
    {
        "manifest_path",
        "manifest_sha256",
        "migration_count",
        "latest_migration",
        "required_entries",
    }
)
_MANIFEST_OPENAPI_KEYS: frozenset[str] = frozenset(
    {
        "openapi_json_path",
        "openapi_json_sha256",
        "api_types_ts_path",
        "api_types_ts_sha256",
    }
)
_MANIFEST_C1_KEYS: frozenset[str] = frozenset(
    {
        "protocol_version",
        "required_migration",
        "required_migration_sha256",
        "coordinator_module",
        "coordinator_module_path",
        "coordinator_module_sha256",
        "coordinator_symbols",
        "reconciler_module",
        "reconciler_module_path",
        "reconciler_module_sha256",
        "reconciler_symbols",
        "reconciler_cli_flags",
        "serving_enforcement_env",
        "default_serving_enforced",
        "backout_contract",
    }
)
_MANIFEST_BACKOUT_KEYS: frozenset[str] = frozenset(
    {
        "schema_additive_only",
        "schema_backout_mode",
        "pre_041_app_rollback_compatible",
        "preserve_receipts_and_verification_metadata",
        "serving_rollback_env",
        "serving_rollback_value",
        "serving_rollback_requires_explicit_authorization",
        "pending_operations_reconciler_required",
    }
)
_MANIFEST_WEB_ARTIFACT_KEYS: frozenset[str] = frozenset(
    {
        "deployment_target",
        "required_node_major_version",
        "deployment_evidence_status",
        "allow_loopback_urls",
        "uses_placeholder_domains",
        "build_args",
        "files",
        "single_host_container",
    }
)
_MANIFEST_DB_POLICY_KEYS: frozenset[str] = frozenset(
    {
        "path",
        "sha256",
        "schema_version",
        "policy_version",
        "status",
        "enforced",
    }
)
_RECEIPT_TOP_KEYS: frozenset[str] = frozenset(
    {
        "schema_type",
        "schema_version",
        "promotion_target",
        "git_sha",
        "manifest_sha256",
        "candidate_bundle_name",
        "registry",
        "repository_prefix",
        "uses_placeholder_web_domains",
        "production_acceptance_ref",
        "source_ci",
        "promotion_run",
        "images",
        "roles",
        "capture_completion",
    }
)
_RECEIPT_SOURCE_CI_KEYS: frozenset[str] = frozenset(
    {
        "repository",
        "workflow_name",
        "workflow_path",
        "workflow_id",
        "event",
        "head_branch",
        "head_sha",
        "run_id",
        "run_attempt",
        "required_jobs",
        "artifact_id",
        "artifact_name",
        "artifact_size_bytes",
        "artifact_digest",
        "artifact_created_at",
    }
)
_RECEIPT_PROMOTION_RUN_KEYS: frozenset[str] = frozenset(
    {
        "repository",
        "workflow_path",
        "ref",
        "run_id",
        "run_attempt",
        "environment",
    }
)
_RECEIPT_IMAGE_KEYS: frozenset[str] = frozenset(
    {
        "repository",
        "tag",
        "image_ref",
        "manifest_digest",
        "config_digest",
        "media_type",
        "archive_path",
        "archive_sha256",
        "layer_digests",
    }
)
_RECEIPT_ROLE_KEYS: frozenset[str] = frozenset(
    {
        "image_key",
        "image_ref",
        "manifest_digest",
        "config_digest",
    }
)
_RECEIPT_C1_KEYS: frozenset[str] = frozenset(
    {
        "completion_protocol_version",
        "required_migration",
        "required_migration_sha256",
        "migrations_manifest_sha256",
        "latest_migration",
    }
)


class ReleaseManifestError(ValueError):
    """Raised when candidate inspection or release manifest validation fails."""


@dataclass(frozen=True, slots=True)
class OCIArchiveMetadata:
    """Verified metadata extracted from a single immutable OCI tar archive."""

    image_key: Literal["api", "worker", "web"]
    archive_path: str
    archive_sha256: str
    archive_size_bytes: int
    manifest_digest: str
    config_digest: str
    media_type: str
    platform: str
    revision: str
    user: str
    layer_digests: tuple[str, ...]
    labels: dict[str, str]
    env: tuple[str, ...]


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _reject_duplicate_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ReleaseManifestError(f"duplicate JSON key detected: {key!r}")
        result[key] = value
    return result


def _reject_non_finite_constant(token: str) -> Any:
    raise ReleaseManifestError(f"non-finite JSON constant rejected: {token!r}")


def _parse_finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ReleaseManifestError(f"non-finite JSON float rejected: {token!r}")
    return value


def _loads_strict_json(raw: bytes | str, *, source: str) -> Any:
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    except UnicodeDecodeError as exc:
        raise ReleaseManifestError(f"{source}: invalid UTF-8 JSON: {exc}") from exc
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_json_pairs,
            parse_constant=_reject_non_finite_constant,
            parse_float=_parse_finite_float,
        )
    except ReleaseManifestError:
        raise
    except json.JSONDecodeError as exc:
        raise ReleaseManifestError(f"{source}: malformed JSON: {exc}") from exc


def _read_regular_file_bytes(
    path: Path,
    *,
    label: str,
    max_bytes: int | None = None,
) -> tuple[bytes, str]:
    """Open a non-symlink regular file once, read bounded bytes, and return (bytes, sha256_hex)."""

    if path.is_symlink():
        raise ReleaseManifestError(f"{label} must not be a symlink: {path}")
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, open_flags)
    except OSError as exc:
        raise ReleaseManifestError(f"unable to open {label} {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ReleaseManifestError(f"{label} must be a regular file: {path}")
        if max_bytes is not None and st.st_size > max_bytes:
            raise ReleaseManifestError(
                f"{label} exceeds {max_bytes}-byte limit: {path}"
            )
        hasher = hashlib.sha256()
        chunks: list[bytes] = []
        total = 0
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            while chunk := handle.read(STREAM_CHUNK_BYTES):
                total += len(chunk)
                if max_bytes is not None and total > max_bytes:
                    raise ReleaseManifestError(
                        f"{label} exceeded {max_bytes}-byte limit while reading: {path}"
                    )
                hasher.update(chunk)
                chunks.append(chunk)
        return b"".join(chunks), hasher.hexdigest()
    except ReleaseManifestError:
        raise
    except OSError as exc:
        raise ReleaseManifestError(f"unable to read {label} {path}: {exc}") from exc
    finally:
        if fd >= 0:
            os.close(fd)


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    try:
        with path.open("rb") as handle:
            while chunk := handle.read(STREAM_CHUNK_BYTES):
                digest.update(chunk)
                total += len(chunk)
    except OSError as exc:
        raise ReleaseManifestError(f"failed reading {path}: {exc}") from exc
    return digest.hexdigest(), total


def validate_release_sha(sha: str) -> str:
    """Validate an exact 40-character lowercase hexadecimal Git commit SHA."""

    if not isinstance(sha, str) or not _HEX40_RE.fullmatch(sha):
        raise ReleaseManifestError(
            f"git_sha must be an exact 40-character lowercase Git SHA (got {sha!r})"
        )
    return sha


def _extract_host_from_validated_url(url: str) -> str:
    parsed = urlsplit(url)
    return (parsed.hostname or "").lower()


def _is_placeholder_host(host: str) -> bool:
    trimmed = host.rstrip(".").lower()
    return any(
        trimmed == suffix or trimmed.endswith(f".{suffix}")
        for suffix in PLACEHOLDER_DOMAIN_SUFFIXES
    )


def _validate_punycode_label(label: str, *, field_name: str) -> None:
    """Validate an ASCII `xn--` IDNA label using the shared Python/Node UTS#46 profile."""

    body = label[4:]
    if not body:
        raise ReleaseManifestError(
            f"{field_name} contains empty punycode label {label!r}"
        )
    try:
        decoded = body.encode("ascii").decode("punycode")
        reencoded = decoded.encode("punycode").decode("ascii").lower()
    except UnicodeError as exc:
        raise ReleaseManifestError(
            f"{field_name} contains invalid punycode label {label!r}"
        ) from exc
    if not decoded or reencoded != body or decoded.isascii():
        raise ReleaseManifestError(
            f"{field_name} contains non-canonical punycode label {label!r}"
        )
    if unicodedata.normalize("NFC", decoded) != decoded:
        raise ReleaseManifestError(
            f"{field_name} contains non-NFC punycode label {label!r}"
        )
    if unicodedata.normalize("NFKC", decoded) != decoded:
        raise ReleaseManifestError(
            f"{field_name} contains non-NFKC punycode label {label!r}"
        )
    if decoded.lower() != decoded:
        raise ReleaseManifestError(
            f"{field_name} contains non-lowercase punycode label {label!r}"
        )
    if decoded.startswith("-") or decoded.endswith("-") or decoded[2:4] == "--":
        raise ReleaseManifestError(
            f"{field_name} punycode label violates hyphen placement rules {label!r}"
        )
    if unicodedata.category(decoded[0]).startswith("M"):
        raise ReleaseManifestError(
            f"{field_name} punycode label starts with combining mark {label!r}"
        )
    for ch in decoded:
        cat = unicodedata.category(ch)
        if ch != "-" and cat[0] not in {"L", "M", "N"}:
            raise ReleaseManifestError(
                f"{field_name} punycode label contains disallowed character {label!r}"
            )


def validate_public_web_url(
    url: str,
    *,
    field_name: str,
    allow_loopback: bool = False,
) -> str:
    """Validate a public web URL using the shared conservative Python/Node grammar."""

    if not isinstance(url, str) or not url:
        raise ReleaseManifestError(f"{field_name} must be a non-empty URL")
    if _CONTROL_OR_SPACE_RE.search(url):
        raise ReleaseManifestError(
            f"{field_name} contains disallowed whitespace, control chars, or backslash"
        )

    match = _URL_SPLIT_RE.match(url)
    if match is None:
        raise ReleaseManifestError(f"{field_name} must be an absolute URL")
    scheme = match.group(1).lower()
    authority = match.group(2)
    remainder = match.group(3)

    if not allow_loopback and scheme != "https":
        raise ReleaseManifestError(f"{field_name} must use https://")
    if allow_loopback and scheme not in {"http", "https"}:
        raise ReleaseManifestError(f"{field_name} must use http:// or https://")
    if not authority or "@" in authority or "%" in authority:
        raise ReleaseManifestError(
            f"{field_name} authority must be non-empty without userinfo or percent encoding"
        )

    is_ipv6 = False
    port_str: str | None = None
    if authority.startswith("["):
        ipv6_match = re.fullmatch(r"\[([^\]]+)\](?::([0-9]+))?", authority)
        if ipv6_match is None:
            raise ReleaseManifestError(f"{field_name} has invalid IPv6 authority")
        host = ipv6_match.group(1).lower()
        port_str = ipv6_match.group(2)
        is_ipv6 = True
    else:
        if "[" in authority or "]" in authority:
            raise ReleaseManifestError(f"{field_name} has invalid bracketed host")
        parts = authority.split(":")
        if len(parts) > 2:
            raise ReleaseManifestError(f"{field_name} has invalid host:port")
        host = parts[0].lower()
        if len(parts) == 2:
            port_str = parts[1]

    if port_str is not None:
        if not _POSITIVE_PORT_RE.fullmatch(port_str):
            raise ReleaseManifestError(f"{field_name} has invalid port {port_str!r}")
        port = int(port_str)
        if port < 1 or port > 65535:
            raise ReleaseManifestError(f"{field_name} port out of range: {port}")

    if is_ipv6:
        try:
            addr6 = ipaddress.IPv6Address(host)
        except ValueError as exc:
            raise ReleaseManifestError(f"{field_name} has invalid IPv6 host") from exc
        if not allow_loopback:
            mapped = addr6.ipv4_mapped
            mapped_bad = mapped is not None and (
                mapped.is_loopback or mapped.is_unspecified or mapped.is_link_local
            )
            if (
                addr6.is_loopback
                or addr6.is_unspecified
                or addr6.is_link_local
                or mapped_bad
            ):
                raise ReleaseManifestError(
                    f"{field_name} must not target loopback, unspecified, or link-local IPv6"
                )
        normalized_authority = f"[{host}]" + (
            f":{port_str}" if port_str is not None else ""
        )
    else:
        if not host or host.startswith(".") or ".." in host:
            raise ReleaseManifestError(f"{field_name} has invalid hostname")
        trimmed = host[:-1] if host.endswith(".") else host
        if not trimmed or len(trimmed) > 253:
            raise ReleaseManifestError(f"{field_name} has invalid hostname length")
        if trimmed == "localhost" or trimmed.endswith(".localhost"):
            if not allow_loopback:
                raise ReleaseManifestError(f"{field_name} must not target localhost")
        elif _STRICT_IPV4_RE.fullmatch(host):
            try:
                addr4 = ipaddress.IPv4Address(host)
            except ValueError as exc:
                raise ReleaseManifestError(
                    f"{field_name} has invalid IPv4 host"
                ) from exc
            if not allow_loopback and (
                addr4.is_loopback or addr4.is_unspecified or addr4.is_link_local
            ):
                raise ReleaseManifestError(
                    f"{field_name} must not target loopback, unspecified, or link-local IPv4"
                )
        else:
            if host.endswith("."):
                raise ReleaseManifestError(
                    f"{field_name} must not use a trailing-dot hostname"
                )
            labels = trimmed.split(".")
            if not allow_loopback and len(labels) < 2:
                raise ReleaseManifestError(
                    f"{field_name} must use a qualified public hostname"
                )
            for label in labels:
                if not _DNS_LABEL_RE.fullmatch(label):
                    raise ReleaseManifestError(
                        f"{field_name} contains invalid DNS label {label!r}"
                    )
                if label.startswith("xn--"):
                    _validate_punycode_label(label, field_name=field_name)
            if not _TLD_RE.fullmatch(labels[-1]):
                raise ReleaseManifestError(
                    f"{field_name} contains invalid TLD or numeric shorthand host {host!r}"
                )
        normalized_authority = host + (f":{port_str}" if port_str is not None else "")

    parsed = urlsplit(url)
    if parsed.scheme.lower() != scheme or not parsed.netloc:
        raise ReleaseManifestError(f"{field_name} failed URL parse verification")

    normalized_remainder = (
        remainder.rstrip("/") if not parsed.query and not parsed.fragment else remainder
    )
    return f"{scheme}://{normalized_authority}{normalized_remainder}"


def _normalize_tar_member_name(raw_name: str, *, is_dir: bool) -> str | None:
    if "\x00" in raw_name or "\\" in raw_name:
        raise ReleaseManifestError(f"unsafe tar member path: {raw_name!r}")
    if raw_name.startswith("/"):
        raise ReleaseManifestError(f"absolute tar member path rejected: {raw_name!r}")
    cleaned = raw_name
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if is_dir:
        cleaned = cleaned.rstrip("/")
        if cleaned in {"", "."}:
            return None
    parts = cleaned.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ReleaseManifestError(f"unsafe tar member path rejected: {raw_name!r}")
    return "/".join(parts)


def _check_archive_within_bundle(
    archive_path: Path, bundle_dir: Path
) -> tuple[Path, str]:
    if bundle_dir.is_symlink():
        raise ReleaseManifestError(
            f"bundle directory must not be a symlink: {bundle_dir}"
        )
    if not bundle_dir.exists() or not bundle_dir.is_dir():
        raise ReleaseManifestError(f"bundle directory does not exist: {bundle_dir}")

    if ".." in archive_path.parts:
        raise ReleaseManifestError(
            f"OCI archive path must not escape bundle directory: {archive_path}"
        )

    bundle_abs = Path(os.path.abspath(bundle_dir))
    bundle_resolved = bundle_dir.resolve()

    if archive_path.is_absolute():
        rel_parts: tuple[str, ...] | None = None
        for base in (bundle_abs, bundle_resolved):
            try:
                rel_parts = archive_path.relative_to(base).parts
                break
            except ValueError:
                continue
        if rel_parts is None:
            raise ReleaseManifestError(
                f"OCI archive escapes bundle directory {bundle_dir}: {archive_path}"
            )
    else:
        rel_parts = tuple(p for p in archive_path.parts if p != ".")

    if not rel_parts or any(part in {"", ".", ".."} for part in rel_parts):
        raise ReleaseManifestError(
            f"OCI archive path must point to a file inside {bundle_dir}: {archive_path}"
        )

    current = bundle_dir
    for part in rel_parts:
        current = current / part
        if current.is_symlink():
            raise ReleaseManifestError(
                f"OCI archive must not be or traverse a symlink: {current}"
            )

    resolved = current.resolve()
    try:
        rel_path = resolved.relative_to(bundle_resolved)
    except ValueError as exc:
        raise ReleaseManifestError(
            f"OCI archive escapes bundle directory {bundle_dir}: {archive_path}"
        ) from exc

    if not resolved.is_file():
        raise ReleaseManifestError(f"OCI archive file not found: {resolved}")
    return resolved, rel_path.as_posix()


def _read_and_verify_blob(
    tf: tarfile.TarFile,
    members: Mapping[str, tarfile.TarInfo],
    *,
    descriptor: Mapping[str, Any],
    allowed_media_types: frozenset[str] | None,
    label: str,
    return_bytes: bool,
    max_bytes: int | None = None,
) -> tuple[str, int, bytes | None]:
    media_type = descriptor.get("mediaType")
    if not isinstance(media_type, str) or not media_type:
        raise ReleaseManifestError(f"{label}: missing descriptor mediaType")
    if allowed_media_types is not None and media_type not in allowed_media_types:
        raise ReleaseManifestError(f"{label}: unsupported mediaType {media_type!r}")

    digest = descriptor.get("digest")
    if not isinstance(digest, str) or not _SHA256_DIGEST_RE.fullmatch(digest):
        raise ReleaseManifestError(f"{label}: invalid sha256 digest {digest!r}")

    expected_size = descriptor.get("size")
    if not _is_strict_int(expected_size) or expected_size < 0:
        raise ReleaseManifestError(
            f"{label}: invalid descriptor size {expected_size!r}"
        )

    hex_digest = digest.split(":", 1)[1]
    blob_name = f"blobs/sha256/{hex_digest}"
    member = members.get(blob_name)
    if member is None or not member.isreg():
        raise ReleaseManifestError(f"{label}: missing blob {blob_name}")
    if member.size != expected_size:
        raise ReleaseManifestError(
            f"{label}: blob size mismatch for {blob_name} "
            f"(header {member.size} != descriptor {expected_size})"
        )
    if max_bytes is not None and member.size > max_bytes:
        raise ReleaseManifestError(
            f"{label}: JSON blob {blob_name} exceeds {max_bytes}-byte limit"
        )

    extracted = tf.extractfile(member)
    if extracted is None:
        raise ReleaseManifestError(f"{label}: unable to read blob {blob_name}")

    hasher = hashlib.sha256()
    actual_size = 0
    chunks: list[bytes] = []
    with extracted:
        while chunk := extracted.read(STREAM_CHUNK_BYTES):
            actual_size += len(chunk)
            if max_bytes is not None and actual_size > max_bytes:
                raise ReleaseManifestError(
                    f"{label}: blob {blob_name} exceeded {max_bytes}-byte limit while reading"
                )
            hasher.update(chunk)
            if return_bytes:
                chunks.append(chunk)

    if actual_size != expected_size:
        raise ReleaseManifestError(
            f"{label}: streamed size mismatch ({actual_size} != {expected_size})"
        )
    actual_digest = f"sha256:{hasher.hexdigest()}"
    if actual_digest != digest:
        raise ReleaseManifestError(
            f"{label}: blob digest mismatch (expected {digest}, actual {actual_digest})"
        )

    return digest, actual_size, (b"".join(chunks) if return_bytes else None)


def _read_and_verify_layer_blob(
    tf: tarfile.TarFile,
    members: Mapping[str, tarfile.TarInfo],
    *,
    descriptor: Mapping[str, Any],
    expected_diff_id: str,
    label: str,
) -> str:
    """Stream-verify a layer blob's raw digest AND its uncompressed DiffID against config.rootfs.diff_ids."""

    media_type = descriptor.get("mediaType")
    if (
        not isinstance(media_type, str)
        or media_type not in OCI_SUPPORTED_LAYER_MEDIA_TYPES
    ):
        raise ReleaseManifestError(
            f"{label}: unsupported layer mediaType {media_type!r}"
        )

    digest = descriptor.get("digest")
    if not isinstance(digest, str) or not _SHA256_DIGEST_RE.fullmatch(digest):
        raise ReleaseManifestError(f"{label}: invalid sha256 digest {digest!r}")

    expected_size = descriptor.get("size")
    if not _is_strict_int(expected_size) or expected_size < 0:
        raise ReleaseManifestError(
            f"{label}: invalid descriptor size {expected_size!r}"
        )

    hex_digest = digest.split(":", 1)[1]
    blob_name = f"blobs/sha256/{hex_digest}"
    member = members.get(blob_name)
    if member is None or not member.isreg():
        raise ReleaseManifestError(f"{label}: missing blob {blob_name}")
    if member.size != expected_size:
        raise ReleaseManifestError(
            f"{label}: blob size mismatch for {blob_name} "
            f"(header {member.size} != descriptor {expected_size})"
        )

    extracted = tf.extractfile(member)
    if extracted is None:
        raise ReleaseManifestError(f"{label}: unable to read blob {blob_name}")

    is_gzip = media_type in OCI_GZIP_LAYER_MEDIA_TYPES
    raw_hasher = hashlib.sha256()
    diff_hasher = hashlib.sha256()
    actual_size = 0
    uncompressed_size = 0

    decompressor: zlib._Decompress | None = (
        zlib.decompressobj(wbits=16 + zlib.MAX_WBITS) if is_gzip else None
    )
    gzip_error: zlib.error | None = None

    with extracted:
        while chunk := extracted.read(STREAM_CHUNK_BYTES):
            actual_size += len(chunk)
            raw_hasher.update(chunk)
            if not is_gzip:
                uncompressed_size += len(chunk)
                if uncompressed_size > MAX_LAYER_UNCOMPRESSED_BYTES:
                    raise ReleaseManifestError(
                        f"{label}: uncompressed layer exceeds safety limit"
                    )
                diff_hasher.update(chunk)
                continue

            if gzip_error is not None:
                continue
            assert decompressor is not None
            try:
                pending = chunk
                while pending:
                    if decompressor.eof:
                        decompressor = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
                    out = decompressor.decompress(pending, STREAM_CHUNK_BYTES)
                    uncompressed_size += len(out)
                    if uncompressed_size > MAX_LAYER_UNCOMPRESSED_BYTES:
                        raise ReleaseManifestError(
                            f"{label}: decompressed gzip layer exceeds safety limit"
                        )
                    diff_hasher.update(out)
                    if decompressor.eof:
                        pending = decompressor.unused_data
                    else:
                        pending = decompressor.unconsumed_tail
            except zlib.error as exc:
                gzip_error = exc

    if actual_size != expected_size:
        raise ReleaseManifestError(
            f"{label}: streamed size mismatch ({actual_size} != {expected_size})"
        )
    actual_digest = f"sha256:{raw_hasher.hexdigest()}"
    if actual_digest != digest:
        raise ReleaseManifestError(
            f"{label}: blob digest mismatch (expected {digest}, actual {actual_digest})"
        )

    if is_gzip:
        if gzip_error is not None:
            raise ReleaseManifestError(
                f"{label}: corrupt gzip layer stream: {gzip_error}"
            ) from gzip_error
        assert decompressor is not None
        try:
            tail = decompressor.flush(STREAM_CHUNK_BYTES)
            while tail:
                uncompressed_size += len(tail)
                if uncompressed_size > MAX_LAYER_UNCOMPRESSED_BYTES:
                    raise ReleaseManifestError(
                        f"{label}: decompressed gzip layer exceeds safety limit"
                    )
                diff_hasher.update(tail)
                tail = decompressor.flush(STREAM_CHUNK_BYTES)
        except zlib.error as exc:
            raise ReleaseManifestError(
                f"{label}: corrupt gzip layer stream: {exc}"
            ) from exc
        if not decompressor.eof:
            raise ReleaseManifestError(f"{label}: truncated gzip layer stream")

    actual_diff_id = f"sha256:{diff_hasher.hexdigest()}"
    if actual_diff_id != expected_diff_id:
        raise ReleaseManifestError(
            f"{label}: uncompressed layer diff_id mismatch "
            f"(expected {expected_diff_id}, actual {actual_diff_id})"
        )
    return digest


def _read_tar_json_member(
    tf: tarfile.TarFile,
    members: Mapping[str, tarfile.TarInfo],
    name: str,
) -> dict[str, Any]:
    member = members.get(name)
    if member is None or not member.isreg():
        raise ReleaseManifestError(f"OCI archive missing regular file {name!r}")
    if member.size > MAX_OCI_JSON_BYTES:
        raise ReleaseManifestError(
            f"OCI archive file {name!r} exceeds {MAX_OCI_JSON_BYTES}-byte limit"
        )
    extracted = tf.extractfile(member)
    if extracted is None:
        raise ReleaseManifestError(f"unable to read OCI archive member {name!r}")
    with extracted:
        raw = extracted.read(MAX_OCI_JSON_BYTES + 1)
    if len(raw) != member.size or len(raw) > MAX_OCI_JSON_BYTES:
        raise ReleaseManifestError(
            f"OCI archive member {name!r} size verification failed"
        )
    parsed = _loads_strict_json(raw, source=name)
    if not isinstance(parsed, dict):
        raise ReleaseManifestError(f"OCI archive member {name!r} must be a JSON object")
    return parsed


def _is_root_user(user: str) -> bool:
    stripped = user.strip()
    uid_part = stripped.split(":", 1)[0].strip()
    if uid_part in {"", "root"}:
        return True
    if _SIGNED_INT_RE.fullmatch(uid_part) is not None:
        return int(uid_part) == 0
    return False


def _normalize_command_list(value: object, *, label: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ReleaseManifestError(f"{label} must be a list of strings")
    return list(value)


def validate_web_image_command(
    entrypoint: object,
    cmd: object,
) -> None:
    """Validate that a web image's effective Entrypoint + Cmd runs `node server.js`."""

    ep = _normalize_command_list(entrypoint, label="web Entrypoint")
    cm = _normalize_command_list(cmd, label="web Cmd")
    if ep not in (
        [],
        ["docker-entrypoint.sh"],
        ["/usr/local/bin/docker-entrypoint.sh"],
    ):
        raise ReleaseManifestError(
            f"web image Entrypoint must be empty or docker-entrypoint.sh, got {ep!r}"
        )
    if cm != ["node", "server.js"]:
        raise ReleaseManifestError(
            f"web image Cmd must be exact ['node', 'server.js'], got {cm!r}"
        )


def _validate_image_command(
    *,
    image_key: Literal["api", "worker", "web"],
    entrypoint: object,
    cmd: object,
) -> None:
    if image_key == "web":
        validate_web_image_command(entrypoint, cmd)
        return

    ep = _normalize_command_list(entrypoint, label=f"{image_key} Entrypoint")
    cm = _normalize_command_list(cmd, label=f"{image_key} Cmd")
    if ep:
        raise ReleaseManifestError(
            f"{image_key} image must not set an unexpected Entrypoint: {ep!r}"
        )

    if image_key == "api":
        expected_api_cmd = [
            "uvicorn",
            "egp_api.main:create_app",
            "--factory",
            "--host",
            "0.0.0.0",
            "--port",
            "8000",
        ]
        if cm != expected_api_cmd:
            raise ReleaseManifestError(
                "api image OCI config fingerprint mismatch: "
                f"expected exact {expected_api_cmd!r}, got {cm!r}"
            )
    elif image_key == "worker":
        if cm not in (
            ["python", "-m", "egp_worker.main"],
            ["python3", "-m", "egp_worker.main"],
        ):
            raise ReleaseManifestError(
                "worker image OCI config fingerprint mismatch: "
                f"expected exact ['python', '-m', 'egp_worker.main'], got {cm!r}"
            )


def _verify_role_fingerprint(
    *,
    image_key: Literal["api", "worker", "web"],
    config_section: Mapping[str, Any],
    labels: Mapping[str, str],
    env_entries: tuple[str, ...],
) -> None:
    _validate_image_command(
        image_key=image_key,
        entrypoint=config_section.get("Entrypoint"),
        cmd=config_section.get("Cmd"),
    )
    env_pairs: list[tuple[str, str]] = []
    for item in env_entries:
        if "=" in item:
            key, val = item.split("=", 1)
            env_pairs.append((key, val))

    if image_key == "api":
        if any(key == "PLAYWRIGHT_BROWSERS_PATH" for key, _ in env_pairs):
            raise ReleaseManifestError(
                "api image must not contain PLAYWRIGHT_BROWSERS_PATH (worker image swap?)"
            )
    elif image_key == "worker":
        pw_values = [val for key, val in env_pairs if key == "PLAYWRIGHT_BROWSERS_PATH"]
        if pw_values != ["/ms-playwright"]:
            raise ReleaseManifestError(
                "worker image OCI config fingerprint mismatch: "
                "expected exact single PLAYWRIGHT_BROWSERS_PATH=/ms-playwright"
            )
    elif image_key == "web":
        for label_key in (WEB_API_LABEL, WEB_SITE_LABEL):
            raw_label = labels.get(label_key)
            if not raw_label:
                raise ReleaseManifestError(
                    f"web image missing required build-input label {label_key!r}"
                )
            validate_public_web_url(
                raw_label, field_name=label_key, allow_loopback=False
            )
        for item in env_entries:
            if "=" not in item and item.startswith("NEXT_PUBLIC_"):
                raise ReleaseManifestError(
                    f"web image baked malformed bare runtime env {item!r}"
                )
        for key, value in env_pairs:
            if key.startswith("NEXT_PUBLIC_"):
                try:
                    validate_public_web_url(value, field_name=key, allow_loopback=False)
                except ReleaseManifestError as exc:
                    raise ReleaseManifestError(
                        f"web image baked unsafe runtime env {key}: {exc}"
                    ) from exc


def _resolve_single_runnable_manifest(
    tf: tarfile.TarFile,
    members: Mapping[str, tarfile.TarInfo],
    index_doc: Mapping[str, Any],
) -> tuple[dict[str, Any], str, dict[str, Any], str | None]:
    manifests = index_doc.get("manifests")
    if not isinstance(manifests, list) or len(manifests) != 1:
        raise ReleaseManifestError(
            "OCI index.json must contain exactly one top-level descriptor"
        )
    top_desc = manifests[0]
    if not isinstance(top_desc, dict):
        raise ReleaseManifestError("OCI index.json descriptor must be an object")

    top_media = top_desc.get("mediaType")
    nested_index_digest: str | None = None
    if top_media in OCI_INDEX_MEDIA_TYPES:
        nested_index_digest, _, nested_raw = _read_and_verify_blob(
            tf,
            members,
            descriptor=top_desc,
            allowed_media_types=OCI_INDEX_MEDIA_TYPES,
            label="nested OCI index",
            return_bytes=True,
            max_bytes=MAX_OCI_JSON_BYTES,
        )
        assert nested_raw is not None
        nested_doc = _loads_strict_json(nested_raw, source="nested OCI index")
        if not isinstance(nested_doc, dict):
            raise ReleaseManifestError("nested OCI index must be a JSON object")
        nested_manifests = nested_doc.get("manifests")
        if not isinstance(nested_manifests, list) or len(nested_manifests) != 1:
            raise ReleaseManifestError(
                "nested OCI index must contain exactly one runnable manifest"
            )
        manifest_desc = nested_manifests[0]
        if not isinstance(manifest_desc, dict):
            raise ReleaseManifestError("nested manifest descriptor must be an object")
    elif top_media in OCI_MANIFEST_MEDIA_TYPES:
        manifest_desc = top_desc
    else:
        raise ReleaseManifestError(
            f"unsupported top-level OCI descriptor mediaType: {top_media!r}"
        )

    platform = manifest_desc.get("platform")
    if platform is not None:
        if not isinstance(platform, dict):
            raise ReleaseManifestError("OCI descriptor platform must be an object")
        if platform.get("os") != "linux" or platform.get("architecture") != "amd64":
            raise ReleaseManifestError(
                "OCI image platform must be linux/amd64, "
                f"got {platform.get('os')}/{platform.get('architecture')}"
            )

    manifest_digest, _, manifest_raw = _read_and_verify_blob(
        tf,
        members,
        descriptor=manifest_desc,
        allowed_media_types=OCI_MANIFEST_MEDIA_TYPES,
        label="OCI image manifest",
        return_bytes=True,
        max_bytes=MAX_OCI_JSON_BYTES,
    )
    assert manifest_raw is not None
    manifest_doc = _loads_strict_json(manifest_raw, source="OCI image manifest")
    if not isinstance(manifest_doc, dict):
        raise ReleaseManifestError("OCI image manifest must be a JSON object")
    return manifest_desc, manifest_digest, manifest_doc, nested_index_digest


def inspect_oci_archive(
    archive_path: Path,
    *,
    bundle_dir: Path,
    expected_git_sha: str,
    image_key: Literal["api", "worker", "web"],
    expected_image_id: str | None = None,
) -> OCIArchiveMetadata:
    """Inspect and cryptographically verify an immutable OCI tar archive."""

    expected_sha = validate_release_sha(expected_git_sha)
    if image_key not in IMAGE_KEYS:
        raise ReleaseManifestError(f"unsupported image_key: {image_key!r}")

    resolved_archive, rel_archive_path = _check_archive_within_bundle(
        archive_path, bundle_dir
    )
    archive_sha256, archive_size_bytes = _sha256_file(resolved_archive)

    try:
        tf_ctx = tarfile.open(resolved_archive, mode="r:")
    except (tarfile.TarError, OSError) as exc:
        raise ReleaseManifestError(
            f"failed opening OCI tar archive {rel_archive_path}: {exc}"
        ) from exc

    with tf_ctx as tf:
        members: dict[str, tarfile.TarInfo] = {}
        for member in tf.getmembers():
            if member.isdir():
                _normalize_tar_member_name(member.name, is_dir=True)
                continue
            if not member.isreg():
                raise ReleaseManifestError(
                    f"OCI archive {rel_archive_path} contains non-regular member "
                    f"{member.name!r} (type={member.type!r})"
                )
            norm_name = _normalize_tar_member_name(member.name, is_dir=False)
            assert norm_name is not None
            if norm_name in members:
                raise ReleaseManifestError(
                    f"OCI archive {rel_archive_path} contains duplicate member {norm_name!r}"
                )
            members[norm_name] = member

        oci_layout = _read_tar_json_member(tf, members, "oci-layout")
        if oci_layout.get("imageLayoutVersion") != "1.0.0":
            raise ReleaseManifestError(
                f"unsupported OCI imageLayoutVersion: {oci_layout.get('imageLayoutVersion')!r}"
            )

        index_doc = _read_tar_json_member(tf, members, "index.json")
        (
            manifest_desc,
            manifest_digest,
            manifest_doc,
            nested_index_digest,
        ) = _resolve_single_runnable_manifest(tf, members, index_doc)

        config_desc = manifest_doc.get("config")
        if not isinstance(config_desc, dict):
            raise ReleaseManifestError("OCI image manifest missing config descriptor")
        config_digest, _, config_raw = _read_and_verify_blob(
            tf,
            members,
            descriptor=config_desc,
            allowed_media_types=OCI_CONFIG_MEDIA_TYPES,
            label="OCI image config",
            return_bytes=True,
            max_bytes=MAX_OCI_JSON_BYTES,
        )
        assert config_raw is not None
        config_doc = _loads_strict_json(config_raw, source="OCI image config")
        if not isinstance(config_doc, dict):
            raise ReleaseManifestError("OCI image config must be a JSON object")

        os_name = config_doc.get("os")
        arch = config_doc.get("architecture")
        if os_name != "linux" or arch != "amd64":
            raise ReleaseManifestError(
                f"{image_key} OCI config platform must be linux/amd64, got {os_name}/{arch}"
            )

        rootfs = config_doc.get("rootfs")
        if not isinstance(rootfs, dict) or rootfs.get("type") != "layers":
            raise ReleaseManifestError(
                f"{image_key} OCI config rootfs.type must be 'layers'"
            )
        diff_ids = rootfs.get("diff_ids")
        if not isinstance(diff_ids, list) or not diff_ids:
            raise ReleaseManifestError(
                f"{image_key} OCI config rootfs.diff_ids must be a non-empty list"
            )
        for idx, diff_id in enumerate(diff_ids):
            if not isinstance(diff_id, str) or not _SHA256_DIGEST_RE.fullmatch(diff_id):
                raise ReleaseManifestError(
                    f"{image_key} OCI config rootfs.diff_ids[{idx}] is invalid: {diff_id!r}"
                )

        layers = manifest_doc.get("layers")
        if not isinstance(layers, list) or not layers:
            raise ReleaseManifestError(
                f"{image_key} OCI image manifest must contain at least one layer"
            )
        if len(layers) != len(diff_ids):
            raise ReleaseManifestError(
                f"{image_key} layer count ({len(layers)}) does not match "
                f"config rootfs.diff_ids count ({len(diff_ids)})"
            )
        layer_digests: list[str] = []
        for idx, (layer_desc, expected_diff_id) in enumerate(
            zip(layers, diff_ids, strict=True)
        ):
            if not isinstance(layer_desc, dict):
                raise ReleaseManifestError(
                    f"{image_key} layer[{idx}] descriptor must be an object"
                )
            layer_digest = _read_and_verify_layer_blob(
                tf,
                members,
                descriptor=layer_desc,
                expected_diff_id=expected_diff_id,
                label=f"{image_key} layer[{idx}]",
            )
            layer_digests.append(layer_digest)

    if expected_image_id is not None:
        if not isinstance(expected_image_id, str) or not _SHA256_DIGEST_RE.fullmatch(
            expected_image_id
        ):
            raise ReleaseManifestError(
                f"{image_key} expected image id must be a sha256 digest: {expected_image_id!r}"
            )
        acceptable_ids = {config_digest, manifest_digest}
        if nested_index_digest is not None:
            acceptable_ids.add(nested_index_digest)
        if expected_image_id not in acceptable_ids:
            raise ReleaseManifestError(
                f"{image_key} daemon image id mismatch: expected {expected_image_id}, "
                f"archive has config={config_digest} manifest={manifest_digest}"
            )

    config_section = config_doc.get("config")
    if not isinstance(config_section, dict):
        raise ReleaseManifestError(f"{image_key} OCI config missing 'config' object")

    user = config_section.get("User")
    if not isinstance(user, str) or _is_root_user(user):
        raise ReleaseManifestError(
            f"{image_key} image must configure a non-root User, got {user!r}"
        )

    raw_labels = config_section.get("Labels")
    if not isinstance(raw_labels, dict):
        raise ReleaseManifestError(f"{image_key} OCI config missing Labels map")
    labels = {str(k): str(v) for k, v in raw_labels.items()}

    revision = labels.get(OCI_REVISION_LABEL, "")
    if revision != expected_sha:
        raise ReleaseManifestError(
            f"{image_key} revision label mismatch: expected {expected_sha}, got {revision!r}"
        )

    raw_env = config_section.get("Env")
    if not isinstance(raw_env, list) or not all(
        isinstance(item, str) for item in raw_env
    ):
        raise ReleaseManifestError(f"{image_key} OCI config missing Env string list")
    env_entries = tuple(raw_env)
    expected_env_prefix = f"{'EGP_RELEASE_SHA'}="
    expected_env_line = f"{expected_env_prefix}{expected_sha}"
    release_sha_entries = [
        item for item in env_entries if item.startswith(expected_env_prefix)
    ]
    if release_sha_entries != [expected_env_line]:
        raise ReleaseManifestError(
            f"{image_key} OCI config must define exact single {expected_env_line} env entry"
        )

    _verify_role_fingerprint(
        image_key=image_key,
        config_section=config_section,
        labels=labels,
        env_entries=env_entries,
    )

    return OCIArchiveMetadata(
        image_key=image_key,
        archive_path=rel_archive_path,
        archive_sha256=archive_sha256,
        archive_size_bytes=archive_size_bytes,
        manifest_digest=manifest_digest,
        config_digest=config_digest,
        media_type=str(manifest_desc["mediaType"]),
        platform="linux/amd64",
        revision=revision,
        user=user,
        layer_digests=tuple(layer_digests),
        labels=labels,
        env=env_entries,
    )


def collect_migration_identity(
    repo_root: Path,
    *,
    required_migration: str = REQUIRED_C1_MIGRATION,
) -> dict[str, Any]:
    """Verify SQL migration manifest dynamically and attest required C1 migration."""

    migrations_dir = repo_root / "packages/db/src/migrations"
    manifest_path = migrations_dir / "manifest.sha256"
    if not migrations_dir.is_dir() or not manifest_path.is_file():
        raise ReleaseManifestError(
            f"missing migrations directory or manifest: {manifest_path}"
        )

    try:
        expected_manifest = render_manifest(migrations_dir)
    except (OSError, ValueError) as exc:
        raise ReleaseManifestError(
            f"failed rendering migration manifest: {exc}"
        ) from exc

    actual_manifest = manifest_path.read_text(encoding="utf-8")
    if actual_manifest != expected_manifest:
        raise ReleaseManifestError(
            "migration manifest mismatch: packages/db/src/migrations/manifest.sha256 "
            "does not match SQL files on disk"
        )

    entries: list[tuple[str, str]] = []
    entries_by_name: dict[str, str] = {}
    for line in actual_manifest.splitlines():
        parts = line.split("  ", maxsplit=1)
        if len(parts) != 2 or not _SHA256_HEX_RE.fullmatch(parts[0]):
            raise ReleaseManifestError(f"malformed migration manifest line: {line!r}")
        digest_hex, filename = parts
        entries.append((filename, digest_hex))
        entries_by_name[filename] = digest_hex

    if not entries:
        raise ReleaseManifestError("migration manifest contains no entries")

    if required_migration not in entries_by_name:
        raise ReleaseManifestError(
            f"required capture-completion migration {required_migration!r} "
            "is missing from manifest.sha256"
        )

    required_file = migrations_dir / required_migration
    if not required_file.is_file():
        raise ReleaseManifestError(
            f"required capture-completion migration file missing: {required_file}"
        )
    disk_sha256, _ = _sha256_file(required_file)
    if disk_sha256 != entries_by_name[required_migration]:
        raise ReleaseManifestError(
            f"required migration {required_migration!r} disk digest mismatch"
        )

    manifest_sha256, _ = _sha256_file(manifest_path)
    return {
        "manifest_path": "packages/db/src/migrations/manifest.sha256",
        "manifest_sha256": manifest_sha256,
        "migration_count": len(entries),
        "latest_migration": entries[-1][0],
        "required_entries": {
            required_migration: entries_by_name[required_migration],
        },
    }


def collect_openapi_identity(repo_root: Path) -> dict[str, Any]:
    """Verify generated OpenAPI JSON and TypeScript client artifacts dynamically."""

    openapi_path = repo_root / "apps/web/src/lib/generated/openapi.json"
    api_types_path = repo_root / "apps/web/src/lib/generated/api-types.ts"

    if not openapi_path.is_file():
        raise ReleaseManifestError(f"missing OpenAPI artifact: {openapi_path}")
    if not api_types_path.is_file():
        raise ReleaseManifestError(f"missing API types artifact: {api_types_path}")

    openapi_doc = _loads_strict_json(
        openapi_path.read_bytes(), source="apps/web/src/lib/generated/openapi.json"
    )
    if (
        not isinstance(openapi_doc, dict)
        or not isinstance(openapi_doc.get("openapi"), str)
        or not isinstance(openapi_doc.get("paths"), dict)
    ):
        raise ReleaseManifestError(
            "apps/web/src/lib/generated/openapi.json must be an OpenAPI object with 'openapi' and 'paths'"
        )

    api_types_sha, api_types_size = _sha256_file(api_types_path)
    if api_types_size == 0:
        raise ReleaseManifestError(
            "apps/web/src/lib/generated/api-types.ts must not be empty"
        )
    openapi_sha, _ = _sha256_file(openapi_path)

    return {
        "openapi_json_path": "apps/web/src/lib/generated/openapi.json",
        "openapi_json_sha256": openapi_sha,
        "api_types_ts_path": "apps/web/src/lib/generated/api-types.ts",
        "api_types_ts_sha256": api_types_sha,
    }


def _verify_coordinator_ast(path: Path) -> None:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError) as exc:
        raise ReleaseManifestError(
            f"failed parsing capture completion coordinator {path}: {exc}"
        ) from exc

    coordinator_cls: ast.ClassDef | None = None
    for node in tree.body:
        if (
            isinstance(node, ast.ClassDef)
            and node.name == "CaptureCompletionCoordinator"
        ):
            coordinator_cls = node
            break
    if coordinator_cls is None:
        raise ReleaseManifestError(
            "CaptureCompletionCoordinator class missing from capture_completion.py"
        )
    methods = {
        node.name
        for node in coordinator_cls.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    for required_method in ("execute_capture", "reconcile_pending_operations"):
        if required_method not in methods:
            raise ReleaseManifestError(
                f"CaptureCompletionCoordinator missing required method {required_method!r}"
            )


def _verify_reconciler_ast(path: Path) -> None:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError) as exc:
        raise ReleaseManifestError(
            f"failed parsing capture completion reconciler {path}: {exc}"
        ) from exc

    top_functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    for required_fn in ("run_capture_completion_reconcile_once", "main"):
        if required_fn not in top_functions:
            raise ReleaseManifestError(
                f"capture_completion_reconcile.py missing required function {required_fn!r}"
            )

    has_once_flag = False
    for node in ast.walk(top_functions["main"]):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_argument"
        ):
            for arg in node.args:
                if isinstance(arg, ast.Constant) and arg.value == "--once":
                    has_once_flag = True
                    break
        if has_once_flag:
            break
    if not has_once_flag:
        raise ReleaseManifestError(
            "capture_completion_reconcile.py main() must register '--once' via add_argument"
        )


def collect_capture_completion_contract(
    repo_root: Path,
    *,
    migration_identity: Mapping[str, Any],
) -> dict[str, Any]:
    """Attest C1 capture-completion coordinator, reconciler, migration, and backout contract."""

    coordinator_rel = "packages/domain/src/egp_domain/capture_completion.py"
    reconciler_rel = "apps/api/src/egp_api/executors/capture_completion_reconcile.py"
    coordinator_path = repo_root / coordinator_rel
    reconciler_path = repo_root / reconciler_rel

    if not coordinator_path.is_file():
        raise ReleaseManifestError(f"missing C1 coordinator module: {coordinator_path}")
    if not reconciler_path.is_file():
        raise ReleaseManifestError(f"missing C1 reconciler module: {reconciler_path}")

    _verify_coordinator_ast(coordinator_path)
    _verify_reconciler_ast(reconciler_path)

    required_entries = migration_identity.get("required_entries")
    if (
        not isinstance(required_entries, Mapping)
        or REQUIRED_C1_MIGRATION not in required_entries
    ):
        raise ReleaseManifestError(
            f"migration_identity missing required C1 entry {REQUIRED_C1_MIGRATION!r}"
        )
    required_migration_sha = str(required_entries[REQUIRED_C1_MIGRATION])
    if not _SHA256_HEX_RE.fullmatch(required_migration_sha):
        raise ReleaseManifestError(
            "invalid required_migration_sha256 in migration_identity"
        )

    coordinator_sha, _ = _sha256_file(coordinator_path)
    reconciler_sha, _ = _sha256_file(reconciler_path)

    return {
        "protocol_version": 1,
        "required_migration": REQUIRED_C1_MIGRATION,
        "required_migration_sha256": required_migration_sha,
        "coordinator_module": "egp_domain.capture_completion",
        "coordinator_module_path": coordinator_rel,
        "coordinator_module_sha256": coordinator_sha,
        "coordinator_symbols": [
            "CaptureCompletionCoordinator",
            "CaptureCompletionCoordinator.execute_capture",
            "CaptureCompletionCoordinator.reconcile_pending_operations",
        ],
        "reconciler_module": "egp_api.executors.capture_completion_reconcile",
        "reconciler_module_path": reconciler_rel,
        "reconciler_module_sha256": reconciler_sha,
        "reconciler_symbols": [
            "run_capture_completion_reconcile_once",
            "main",
        ],
        "reconciler_cli_flags": ["--once"],
        "serving_enforcement_env": SERVING_ENFORCEMENT_ENV,
        "default_serving_enforced": True,
        "backout_contract": {
            "schema_additive_only": True,
            "schema_backout_mode": "pause_and_fix_forward",
            "pre_041_app_rollback_compatible": False,
            "preserve_receipts_and_verification_metadata": True,
            "serving_rollback_env": SERVING_ENFORCEMENT_ENV,
            "serving_rollback_value": "false",
            "serving_rollback_requires_explicit_authorization": True,
            "pending_operations_reconciler_required": True,
        },
    }


def collect_db_security_policy_identity(repo_root: Path) -> dict[str, Any]:
    """Validate and hash deploy/db-security-policy.json."""

    policy_rel = "deploy/db-security-policy.json"
    policy_path = repo_root / policy_rel
    if not policy_path.is_file():
        raise ReleaseManifestError(f"missing DB security policy file: {policy_path}")

    doc = _loads_strict_json(policy_path.read_bytes(), source=policy_rel)
    if not isinstance(doc, dict):
        raise ReleaseManifestError(f"{policy_rel} must be a JSON object")

    schema_version = doc.get("schema_version")
    if not _is_strict_int(schema_version) or schema_version != 1:
        raise ReleaseManifestError(
            f"{policy_rel}: schema_version must be integer 1, got {schema_version!r}"
        )

    policy_version = doc.get("policy_version")
    if not isinstance(policy_version, str) or not _POLICY_VERSION_RE.fullmatch(
        policy_version
    ):
        raise ReleaseManifestError(
            f"{policy_rel}: policy_version must match ^v[0-9]+$, got {policy_version!r}"
        )

    status = doc.get("status")
    if status not in {"baseline", "enforced"}:
        raise ReleaseManifestError(
            f"{policy_rel}: status must be 'baseline' or 'enforced', got {status!r}"
        )

    enforced = doc.get("enforced")
    if not isinstance(enforced, bool):
        raise ReleaseManifestError(f"{policy_rel}: enforced must be a boolean")

    expected_enforced = status == "enforced"
    if enforced is not expected_enforced:
        raise ReleaseManifestError(
            f"{policy_rel}: status={status!r} contradicts enforced={enforced!r}"
        )

    for section_name in ("grants", "row_level_security"):
        section = doc.get(section_name)
        if not isinstance(section, dict):
            raise ReleaseManifestError(f"{policy_rel}: missing {section_name!r} object")
        sec_enforced = section.get("enforced")
        sec_mode = section.get("mode")
        if (
            not isinstance(sec_enforced, bool)
            or not isinstance(sec_mode, str)
            or not sec_mode
        ):
            raise ReleaseManifestError(
                f"{policy_rel}: {section_name!r} must have boolean 'enforced' and non-empty 'mode'"
            )
        if sec_enforced is not expected_enforced:
            raise ReleaseManifestError(
                f"{policy_rel}: {section_name}.enforced={sec_enforced!r} contradicts status={status!r}"
            )

    roles = doc.get("roles")
    if not isinstance(roles, dict) or set(roles.keys()) != {
        "migrator",
        "runtime",
        "auditor",
    }:
        raise ReleaseManifestError(
            f"{policy_rel}: roles must define exact keys migrator, runtime, auditor"
        )
    for role_name, role_spec in roles.items():
        if not isinstance(role_spec, dict):
            raise ReleaseManifestError(
                f"{policy_rel}: role {role_name!r} must be an object"
            )
        for str_field in ("role_name", "purpose"):
            val = role_spec.get(str_field)
            if not isinstance(val, str) or not val.strip():
                raise ReleaseManifestError(
                    f"{policy_rel}: role {role_name!r} missing non-empty {str_field!r}"
                )
        for bool_field in ("ddl_allowed", "dml_allowed", "bypass_rls"):
            if not isinstance(role_spec.get(bool_field), bool):
                raise ReleaseManifestError(
                    f"{policy_rel}: role {role_name!r} field {bool_field!r} must be boolean"
                )

    policy_sha, _ = _sha256_file(policy_path)
    return {
        "path": policy_rel,
        "sha256": policy_sha,
        "schema_version": schema_version,
        "policy_version": policy_version,
        "status": status,
        "enforced": enforced,
    }


def _serialize_image_entry(meta: OCIArchiveMetadata) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "archive_path": meta.archive_path,
        "archive_sha256": meta.archive_sha256,
        "archive_size_bytes": meta.archive_size_bytes,
        "manifest_digest": meta.manifest_digest,
        "config_digest": meta.config_digest,
        "media_type": meta.media_type,
        "platform": meta.platform,
        "revision": meta.revision,
        "user": meta.user,
        "layer_digests": list(meta.layer_digests),
    }
    if meta.image_key == "web":
        entry["build_input_labels"] = {
            "api_base_url": validate_public_web_url(
                meta.labels[WEB_API_LABEL],
                field_name=WEB_API_LABEL,
                allow_loopback=False,
            ),
            "site_url": validate_public_web_url(
                meta.labels[WEB_SITE_LABEL],
                field_name=WEB_SITE_LABEL,
                allow_loopback=False,
            ),
        }
    return entry


def _collect_web_input_files(repo_root: Path) -> dict[str, dict[str, str]]:
    files: dict[str, dict[str, str]] = {}
    for key, rel_path in (
        ("vercel_config", "apps/web/vercel.json"),
        ("package_lock", "apps/web/package-lock.json"),
        ("next_config", "apps/web/next.config.mjs"),
    ):
        file_path = repo_root / rel_path
        if not file_path.is_file():
            raise ReleaseManifestError(f"missing web build-input file: {rel_path}")
        digest, size = _sha256_file(file_path)
        if size == 0:
            raise ReleaseManifestError(f"web build-input file is empty: {rel_path}")
        files[key] = {"path": rel_path, "sha256": digest}
    return files


def generate_release_manifest(
    *,
    repo_root: Path,
    git_sha: str,
    bundle_dir: Path,
    api_archive: str,
    worker_archive: str,
    web_archive: str,
    web_api_base_url: str,
    web_site_url: str,
    allow_loopback_urls: bool = False,
    expected_image_ids: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Generate and validate a deterministic canonical release-manifest.json dict."""

    validated_sha = validate_release_sha(git_sha)
    if allow_loopback_urls:
        raise ReleaseManifestError(
            "release candidates must not enable allow_loopback_urls"
        )

    norm_api_url = validate_public_web_url(
        web_api_base_url,
        field_name="NEXT_PUBLIC_EGP_API_BASE_URL",
        allow_loopback=False,
    )
    norm_site_url = validate_public_web_url(
        web_site_url,
        field_name="NEXT_PUBLIC_SITE_URL",
        allow_loopback=False,
    )

    if expected_image_ids is not None:
        unknown_keys = set(expected_image_ids.keys()) - set(IMAGE_KEYS)
        if unknown_keys:
            raise ReleaseManifestError(
                f"unexpected expected_image_ids keys: {sorted(unknown_keys)}"
            )

    archive_inputs: dict[Literal["api", "worker", "web"], str] = {
        "api": api_archive,
        "worker": worker_archive,
        "web": web_archive,
    }
    inspected: dict[Literal["api", "worker", "web"], OCIArchiveMetadata] = {}
    for key in IMAGE_KEYS:
        inspected[key] = inspect_oci_archive(
            Path(archive_inputs[key]),
            bundle_dir=bundle_dir,
            expected_git_sha=validated_sha,
            image_key=key,
            expected_image_id=(
                expected_image_ids.get(key) if expected_image_ids is not None else None
            ),
        )

    # Enforce distinct archive, config, and manifest digests across api/worker/web.
    for field_name in ("archive_sha256", "config_digest", "manifest_digest"):
        seen: dict[str, str] = {}
        for key in IMAGE_KEYS:
            value = getattr(inspected[key], field_name)
            if value in seen:
                raise ReleaseManifestError(
                    f"duplicate {field_name} across {seen[value]!r} and {key!r}: {value}"
                )
            seen[value] = key

    web_meta = inspected["web"]
    web_label_api = validate_public_web_url(
        web_meta.labels[WEB_API_LABEL],
        field_name=WEB_API_LABEL,
        allow_loopback=False,
    )
    web_label_site = validate_public_web_url(
        web_meta.labels[WEB_SITE_LABEL],
        field_name=WEB_SITE_LABEL,
        allow_loopback=False,
    )
    if web_label_api != norm_api_url:
        raise ReleaseManifestError(
            f"web archive {WEB_API_LABEL} ({web_label_api}) does not match "
            f"provided web_api_base_url ({norm_api_url})"
        )
    if web_label_site != norm_site_url:
        raise ReleaseManifestError(
            f"web archive {WEB_SITE_LABEL} ({web_label_site}) does not match "
            f"provided web_site_url ({norm_site_url})"
        )

    images = {key: _serialize_image_entry(inspected[key]) for key in IMAGE_KEYS}
    roles: dict[str, dict[str, Any]] = {}
    for role_name, image_key in ROLE_TO_IMAGE_KEY.items():
        img = images[image_key]
        roles[role_name] = {
            "image_key": image_key,
            "archive_path": img["archive_path"],
            "archive_sha256": img["archive_sha256"],
            "manifest_digest": img["manifest_digest"],
            "config_digest": img["config_digest"],
            "platform": img["platform"],
            "revision": img["revision"],
        }

    migrations = collect_migration_identity(repo_root)
    openapi = collect_openapi_identity(repo_root)
    capture_completion = collect_capture_completion_contract(
        repo_root, migration_identity=migrations
    )
    db_security_policy = collect_db_security_policy_identity(repo_root)
    web_files = _collect_web_input_files(repo_root)

    uses_placeholder_domains = _is_placeholder_host(
        _extract_host_from_validated_url(norm_api_url)
    ) or _is_placeholder_host(_extract_host_from_validated_url(norm_site_url))

    manifest: dict[str, Any] = {
        "schema_version": 1,
        "git_sha": validated_sha,
        "candidate_bundle_name": f"release-candidates-{validated_sha}",
        "images": images,
        "roles": roles,
        "migrations": migrations,
        "openapi": openapi,
        "capture_completion": capture_completion,
        "web_artifact": {
            "deployment_target": "vercel",
            "required_node_major_version": 22,
            "deployment_evidence_status": "unverified_in_ci",
            "allow_loopback_urls": False,
            "uses_placeholder_domains": uses_placeholder_domains,
            "build_args": {
                "NEXT_PUBLIC_EGP_API_BASE_URL": norm_api_url,
                "NEXT_PUBLIC_SITE_URL": norm_site_url,
            },
            "files": web_files,
            "single_host_container": dict(images["web"]),
        },
        "db_security_policy": db_security_policy,
    }
    validate_release_manifest_structure(manifest)
    return manifest


def _require_sha256_hex(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not _SHA256_HEX_RE.fullmatch(value):
        raise ReleaseManifestError(f"{label} must be a 64-char sha256 hex digest")
    return value


def _require_sha256_digest(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not _SHA256_DIGEST_RE.fullmatch(value):
        raise ReleaseManifestError(f"{label} must be a sha256:<64-hex> digest")
    return value


def _require_exact_keys(
    obj: Mapping[str, Any],
    expected: frozenset[str],
    *,
    label: str,
) -> None:
    actual = set(obj.keys())
    extra = sorted(actual - expected)
    if extra:
        raise ReleaseManifestError(
            f"{label} contains unexpected keys: {', '.join(extra)}"
        )
    missing = sorted(expected - actual)
    if missing:
        raise ReleaseManifestError(
            f"{label} is missing required keys: {', '.join(missing)}"
        )


def validate_release_manifest_structure(manifest: Mapping[str, Any]) -> None:
    """Strictly validate all structural and cross-section invariants of a release manifest."""

    if not isinstance(manifest, Mapping):
        raise ReleaseManifestError("release manifest must be a JSON object")
    _require_exact_keys(manifest, _MANIFEST_TOP_KEYS, label="release manifest")

    schema_version = manifest.get("schema_version")
    if not _is_strict_int(schema_version) or schema_version != 1:
        raise ReleaseManifestError(
            f"schema_version must be integer 1, got {schema_version!r}"
        )

    raw_git_sha = manifest.get("git_sha")
    if not isinstance(raw_git_sha, str):
        raise ReleaseManifestError(
            f"git_sha must be a 40-character lowercase string, got {type(raw_git_sha).__name__}"
        )
    git_sha = validate_release_sha(raw_git_sha)
    expected_bundle = f"release-candidates-{git_sha}"
    if manifest.get("candidate_bundle_name") != expected_bundle:
        raise ReleaseManifestError(f"candidate_bundle_name must be {expected_bundle!r}")

    images = manifest.get("images")
    if not isinstance(images, Mapping) or set(images.keys()) != set(IMAGE_KEYS):
        raise ReleaseManifestError("images must contain exact keys api, worker, web")

    seen_archive_paths: set[str] = set()
    seen_archive_digests: set[str] = set()
    seen_manifest_digests: set[str] = set()
    seen_config_digests: set[str] = set()
    for key in IMAGE_KEYS:
        img = images[key]
        if not isinstance(img, Mapping):
            raise ReleaseManifestError(f"images.{key} must be an object")
        expected_img_keys = (
            _MANIFEST_IMAGE_BASE_KEYS | {"build_input_labels"}
            if key == "web"
            else _MANIFEST_IMAGE_BASE_KEYS
        )
        _require_exact_keys(img, expected_img_keys, label=f"images.{key}")
        archive_path = img.get("archive_path")
        if not isinstance(archive_path, str) or not archive_path:
            raise ReleaseManifestError(f"images.{key}.archive_path is invalid")
        normalized_archive = _normalize_tar_member_name(archive_path, is_dir=False)
        if normalized_archive != archive_path:
            raise ReleaseManifestError(
                f"images.{key}.archive_path must be a clean bundle-relative path: {archive_path!r}"
            )
        if archive_path in seen_archive_paths:
            raise ReleaseManifestError(
                f"duplicate archive_path across images: {archive_path}"
            )
        archive_sha = _require_sha256_hex(
            img.get("archive_sha256"), label=f"images.{key}.archive_sha256"
        )
        size_bytes = img.get("archive_size_bytes")
        if not _is_strict_int(size_bytes) or size_bytes <= 0:
            raise ReleaseManifestError(
                f"images.{key}.archive_size_bytes must be positive int"
            )
        manifest_digest = _require_sha256_digest(
            img.get("manifest_digest"), label=f"images.{key}.manifest_digest"
        )
        config_digest = _require_sha256_digest(
            img.get("config_digest"), label=f"images.{key}.config_digest"
        )
        media_type = img.get("media_type")
        if media_type not in OCI_MANIFEST_MEDIA_TYPES:
            raise ReleaseManifestError(
                f"images.{key}.media_type must be a supported OCI manifest media type, got {media_type!r}"
            )
        if img.get("platform") != "linux/amd64":
            raise ReleaseManifestError(f"images.{key}.platform must be linux/amd64")
        if img.get("revision") != git_sha:
            raise ReleaseManifestError(f"images.{key}.revision must match git_sha")
        user = img.get("user")
        if not isinstance(user, str) or _is_root_user(user):
            raise ReleaseManifestError(f"images.{key}.user must be non-root")
        layer_digests = img.get("layer_digests")
        if not isinstance(layer_digests, list) or not layer_digests:
            raise ReleaseManifestError(
                f"images.{key}.layer_digests must be non-empty list"
            )
        for idx, layer_digest in enumerate(layer_digests):
            _require_sha256_digest(
                layer_digest, label=f"images.{key}.layer_digests[{idx}]"
            )
        if archive_sha in seen_archive_digests:
            raise ReleaseManifestError(
                f"duplicate archive_sha256 across images: {archive_sha}"
            )
        if manifest_digest in seen_manifest_digests:
            raise ReleaseManifestError(
                f"duplicate manifest_digest across images: {manifest_digest}"
            )
        if config_digest in seen_config_digests:
            raise ReleaseManifestError(
                f"duplicate config_digest across images: {config_digest}"
            )
        seen_archive_paths.add(archive_path)
        seen_archive_digests.add(archive_sha)
        seen_manifest_digests.add(manifest_digest)
        seen_config_digests.add(config_digest)

    roles = manifest.get("roles")
    if not isinstance(roles, Mapping) or set(roles.keys()) != set(
        ROLE_TO_IMAGE_KEY.keys()
    ):
        raise ReleaseManifestError(
            f"roles must contain exact keys {sorted(ROLE_TO_IMAGE_KEY)}"
        )
    for role_name, expected_key in ROLE_TO_IMAGE_KEY.items():
        role_entry = roles[role_name]
        if not isinstance(role_entry, Mapping):
            raise ReleaseManifestError(f"roles.{role_name} must be an object")
        _require_exact_keys(role_entry, _MANIFEST_ROLE_KEYS, label=f"roles.{role_name}")
        if role_entry.get("image_key") != expected_key:
            raise ReleaseManifestError(
                f"roles.{role_name}.image_key must be {expected_key!r}"
            )
        target_img = images[expected_key]
        for field in (
            "archive_path",
            "archive_sha256",
            "manifest_digest",
            "config_digest",
            "platform",
            "revision",
        ):
            if role_entry.get(field) != target_img.get(field):
                raise ReleaseManifestError(
                    f"roles.{role_name}.{field} diverges from images.{expected_key}.{field}"
                )

    migrations = manifest.get("migrations")
    if not isinstance(migrations, Mapping):
        raise ReleaseManifestError("migrations section must be an object")
    _require_exact_keys(migrations, _MANIFEST_MIGRATION_KEYS, label="migrations")
    if migrations.get("manifest_path") != "packages/db/src/migrations/manifest.sha256":
        raise ReleaseManifestError("migrations.manifest_path is invalid")
    _require_sha256_hex(
        migrations.get("manifest_sha256"), label="migrations.manifest_sha256"
    )
    mig_count = migrations.get("migration_count")
    if not _is_strict_int(mig_count) or mig_count <= 0:
        raise ReleaseManifestError("migrations.migration_count must be positive int")
    latest_migration = migrations.get("latest_migration")
    if not isinstance(latest_migration, str) or not _MIGRATION_NAME_RE.fullmatch(
        latest_migration
    ):
        raise ReleaseManifestError(
            f"migrations.latest_migration must be a canonical NNN_name.sql filename, got {latest_migration!r}"
        )
    latest_prefix = int(latest_migration[:3])
    req_entries = migrations.get("required_entries")
    if not isinstance(req_entries, Mapping) or REQUIRED_C1_MIGRATION not in req_entries:
        raise ReleaseManifestError(
            f"migrations.required_entries missing {REQUIRED_C1_MIGRATION!r}"
        )
    for req_name, req_digest in req_entries.items():
        if not isinstance(req_name, str) or not _MIGRATION_NAME_RE.fullmatch(req_name):
            raise ReleaseManifestError(
                f"migrations.required_entries contains invalid migration filename {req_name!r}"
            )
        _require_sha256_hex(
            req_digest, label=f"migrations.required_entries[{req_name!r}]"
        )
        req_prefix = int(req_name[:3])
        if latest_prefix < req_prefix or (
            latest_prefix == req_prefix and latest_migration < req_name
        ):
            raise ReleaseManifestError(
                f"migrations.latest_migration ({latest_migration!r}) cannot precede "
                f"required migration {req_name!r}"
            )
    req_041_sha = str(req_entries[REQUIRED_C1_MIGRATION])

    c1 = manifest.get("capture_completion")
    if not isinstance(c1, Mapping):
        raise ReleaseManifestError("capture_completion section must be an object")
    _require_exact_keys(c1, _MANIFEST_C1_KEYS, label="capture_completion")
    if (
        not _is_strict_int(c1.get("protocol_version"))
        or c1.get("protocol_version") != 1
    ):
        raise ReleaseManifestError("capture_completion.protocol_version must be 1")
    if c1.get("required_migration") != REQUIRED_C1_MIGRATION:
        raise ReleaseManifestError(
            f"capture_completion.required_migration must be {REQUIRED_C1_MIGRATION!r}"
        )
    if c1.get("required_migration_sha256") != req_041_sha:
        raise ReleaseManifestError(
            "capture_completion.required_migration_sha256 must match migrations.required_entries"
        )
    if (
        c1.get("coordinator_module") != "egp_domain.capture_completion"
        or c1.get("coordinator_module_path")
        != "packages/domain/src/egp_domain/capture_completion.py"
        or c1.get("coordinator_symbols")
        != [
            "CaptureCompletionCoordinator",
            "CaptureCompletionCoordinator.execute_capture",
            "CaptureCompletionCoordinator.reconcile_pending_operations",
        ]
    ):
        raise ReleaseManifestError(
            "capture_completion coordinator identity fields are invalid"
        )
    if (
        c1.get("reconciler_module") != "egp_api.executors.capture_completion_reconcile"
        or c1.get("reconciler_module_path")
        != "apps/api/src/egp_api/executors/capture_completion_reconcile.py"
        or c1.get("reconciler_symbols")
        != ["run_capture_completion_reconcile_once", "main"]
        or c1.get("reconciler_cli_flags") != ["--once"]
    ):
        raise ReleaseManifestError(
            "capture_completion reconciler identity fields are invalid"
        )
    _require_sha256_hex(
        c1.get("coordinator_module_sha256"),
        label="capture_completion.coordinator_module_sha256",
    )
    _require_sha256_hex(
        c1.get("reconciler_module_sha256"),
        label="capture_completion.reconciler_module_sha256",
    )
    if c1.get("serving_enforcement_env") != SERVING_ENFORCEMENT_ENV:
        raise ReleaseManifestError(
            f"capture_completion.serving_enforcement_env must be {SERVING_ENFORCEMENT_ENV!r}"
        )
    if c1.get("default_serving_enforced") is not True:
        raise ReleaseManifestError(
            "capture_completion.default_serving_enforced must be True"
        )

    backout = c1.get("backout_contract")
    if not isinstance(backout, Mapping):
        raise ReleaseManifestError(
            "capture_completion.backout_contract must be an object"
        )
    _require_exact_keys(
        backout, _MANIFEST_BACKOUT_KEYS, label="capture_completion.backout_contract"
    )
    if (
        backout.get("schema_additive_only") is not True
        or backout.get("schema_backout_mode") != "pause_and_fix_forward"
        or backout.get("pre_041_app_rollback_compatible") is not False
        or backout.get("preserve_receipts_and_verification_metadata") is not True
        or backout.get("serving_rollback_env") != SERVING_ENFORCEMENT_ENV
        or backout.get("serving_rollback_value") != "false"
        or backout.get("serving_rollback_requires_explicit_authorization") is not True
        or backout.get("pending_operations_reconciler_required") is not True
    ):
        raise ReleaseManifestError(
            "capture_completion.backout_contract violates required rollback invariants"
        )

    openapi = manifest.get("openapi")
    if not isinstance(openapi, Mapping):
        raise ReleaseManifestError("openapi section must be an object")
    _require_exact_keys(openapi, _MANIFEST_OPENAPI_KEYS, label="openapi")
    if (
        openapi.get("openapi_json_path") != "apps/web/src/lib/generated/openapi.json"
        or openapi.get("api_types_ts_path") != "apps/web/src/lib/generated/api-types.ts"
    ):
        raise ReleaseManifestError("openapi artifact paths are invalid")
    _require_sha256_hex(
        openapi.get("openapi_json_sha256"), label="openapi.openapi_json_sha256"
    )
    _require_sha256_hex(
        openapi.get("api_types_ts_sha256"), label="openapi.api_types_ts_sha256"
    )

    web = manifest.get("web_artifact")
    if not isinstance(web, Mapping):
        raise ReleaseManifestError("web_artifact section must be an object")
    _require_exact_keys(web, _MANIFEST_WEB_ARTIFACT_KEYS, label="web_artifact")
    if web.get("deployment_target") != "vercel":
        raise ReleaseManifestError("web_artifact.deployment_target must be 'vercel'")
    node_major = web.get("required_node_major_version")
    if not _is_strict_int(node_major) or node_major != 22:
        raise ReleaseManifestError(
            "web_artifact.required_node_major_version must be 22"
        )
    if web.get("deployment_evidence_status") != "unverified_in_ci":
        raise ReleaseManifestError(
            "web_artifact.deployment_evidence_status must be 'unverified_in_ci'"
        )
    if web.get("allow_loopback_urls") is not False:
        raise ReleaseManifestError("web_artifact.allow_loopback_urls must be False")
    if not isinstance(web.get("uses_placeholder_domains"), bool):
        raise ReleaseManifestError(
            "web_artifact.uses_placeholder_domains must be boolean"
        )

    build_args = web.get("build_args")
    if not isinstance(build_args, Mapping):
        raise ReleaseManifestError("web_artifact.build_args must be an object")
    _require_exact_keys(
        build_args,
        frozenset({"NEXT_PUBLIC_EGP_API_BASE_URL", "NEXT_PUBLIC_SITE_URL"}),
        label="web_artifact.build_args",
    )
    raw_api_arg = build_args.get("NEXT_PUBLIC_EGP_API_BASE_URL")
    raw_site_arg = build_args.get("NEXT_PUBLIC_SITE_URL")
    if not isinstance(raw_api_arg, str) or not isinstance(raw_site_arg, str):
        raise ReleaseManifestError("web_artifact.build_args URLs must be strings")
    norm_api = validate_public_web_url(
        raw_api_arg,
        field_name="web_artifact.build_args.NEXT_PUBLIC_EGP_API_BASE_URL",
        allow_loopback=False,
    )
    norm_site = validate_public_web_url(
        raw_site_arg,
        field_name="web_artifact.build_args.NEXT_PUBLIC_SITE_URL",
        allow_loopback=False,
    )
    if raw_api_arg != norm_api or raw_site_arg != norm_site:
        raise ReleaseManifestError(
            "web_artifact.build_args URLs must be stored in canonical normalized form"
        )
    expected_placeholder = _is_placeholder_host(
        _extract_host_from_validated_url(norm_api)
    ) or _is_placeholder_host(_extract_host_from_validated_url(norm_site))
    if web.get("uses_placeholder_domains") is not expected_placeholder:
        raise ReleaseManifestError(
            "web_artifact.uses_placeholder_domains contradicts web_artifact.build_args"
        )
    web_labels = images["web"].get("build_input_labels")
    if not isinstance(web_labels, Mapping):
        raise ReleaseManifestError(
            "images.web.build_input_labels must be a JSON object"
        )
    _require_exact_keys(
        web_labels,
        frozenset({"api_base_url", "site_url"}),
        label="images.web.build_input_labels",
    )
    if (
        web_labels.get("api_base_url") != norm_api
        or web_labels.get("site_url") != norm_site
    ):
        raise ReleaseManifestError(
            "web_artifact.build_args must match images.web.build_input_labels"
        )

    files = web.get("files")
    expected_web_file_paths = {
        "vercel_config": "apps/web/vercel.json",
        "package_lock": "apps/web/package-lock.json",
        "next_config": "apps/web/next.config.mjs",
    }
    if not isinstance(files, Mapping) or set(files.keys()) != set(
        expected_web_file_paths
    ):
        raise ReleaseManifestError(
            "web_artifact.files must contain vercel_config, package_lock, next_config"
        )
    for file_key, expected_rel in expected_web_file_paths.items():
        file_obj = files[file_key]
        if not isinstance(file_obj, Mapping):
            raise ReleaseManifestError(
                f"web_artifact.files.{file_key} must be an object"
            )
        _require_exact_keys(
            file_obj,
            frozenset({"path", "sha256"}),
            label=f"web_artifact.files.{file_key}",
        )
        if file_obj.get("path") != expected_rel:
            raise ReleaseManifestError(
                f"web_artifact.files.{file_key}.path must be {expected_rel!r}"
            )
        _require_sha256_hex(
            file_obj.get("sha256"), label=f"web_artifact.files.{file_key}.sha256"
        )

    if web.get("single_host_container") != images["web"]:
        raise ReleaseManifestError(
            "web_artifact.single_host_container must match images.web exactly"
        )

    db_policy = manifest.get("db_security_policy")
    if not isinstance(db_policy, Mapping):
        raise ReleaseManifestError("db_security_policy section must be an object")
    _require_exact_keys(db_policy, _MANIFEST_DB_POLICY_KEYS, label="db_security_policy")
    if db_policy.get("path") != "deploy/db-security-policy.json":
        raise ReleaseManifestError("db_security_policy.path is invalid")
    pol_schema = db_policy.get("schema_version")
    if not _is_strict_int(pol_schema) or pol_schema != 1:
        raise ReleaseManifestError("db_security_policy.schema_version must be 1")
    pol_ver = db_policy.get("policy_version")
    if not isinstance(pol_ver, str) or not _POLICY_VERSION_RE.fullmatch(pol_ver):
        raise ReleaseManifestError("db_security_policy.policy_version is invalid")
    pol_status = db_policy.get("status")
    pol_enforced = db_policy.get("enforced")
    if pol_status not in {"baseline", "enforced"} or not isinstance(pol_enforced, bool):
        raise ReleaseManifestError(
            "db_security_policy.status and enforced must be valid"
        )
    if pol_enforced is not (pol_status == "enforced"):
        raise ReleaseManifestError(
            f"db_security_policy.status={pol_status!r} contradicts enforced={pol_enforced!r}"
        )
    _require_sha256_hex(db_policy.get("sha256"), label="db_security_policy.sha256")


def _load_release_manifest_with_bytes(
    path: Path,
) -> tuple[dict[str, Any], bytes, str]:
    raw, sha256_hex = _read_regular_file_bytes(
        path, label="release manifest", max_bytes=MAX_OCI_JSON_BYTES
    )
    parsed = _loads_strict_json(raw, source=str(path))
    if not isinstance(parsed, dict):
        raise ReleaseManifestError(
            f"{path}: release manifest root must be a JSON object"
        )
    validate_release_manifest_structure(parsed)
    return parsed, raw, sha256_hex


def load_release_manifest_json(path: Path) -> dict[str, Any]:
    """Load and structurally validate a release-manifest.json file with strict JSON parsing."""

    parsed, _, _ = _load_release_manifest_with_bytes(path)
    return parsed


def _parse_iso_utc(value: object, *, label: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ReleaseManifestError(f"{label} must be an ISO-8601 UTC timestamp string")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ReleaseManifestError(
            f"{label} is not a valid ISO-8601 timestamp: {value!r}"
        ) from exc
    if dt.tzinfo is None:
        raise ReleaseManifestError(f"{label} must include timezone offset: {value!r}")
    return dt.astimezone(UTC)


def _normalize_optional_sha256_hex(value: str, *, label: str) -> str:
    trimmed = value.strip()
    if trimmed.startswith("sha256:"):
        trimmed = trimmed.split(":", 1)[1]
    return _require_sha256_hex(trimmed, label=label)


def parse_paginated_github_api_json(
    raw: bytes | str,
    *,
    list_key: str,
) -> list[dict[str, Any]]:
    """Parse single or concatenated multi-page GitHub API JSON and verify total_count."""

    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    except UnicodeDecodeError as exc:
        raise ReleaseManifestError(
            f"GitHub API {list_key} payload is not valid UTF-8: {exc}"
        ) from exc

    decoder = json.JSONDecoder(
        object_pairs_hook=_reject_duplicate_json_pairs,
        parse_constant=_reject_non_finite_constant,
        parse_float=_parse_finite_float,
    )
    items: list[dict[str, Any]] = []
    expected_total: int | None = None
    pos = 0
    length = len(text)
    page_count = 0

    while pos < length:
        while pos < length and text[pos].isspace():
            pos += 1
        if pos >= length:
            break
        try:
            page, next_pos = decoder.raw_decode(text, pos)
        except ReleaseManifestError:
            raise
        except json.JSONDecodeError as exc:
            raise ReleaseManifestError(
                f"malformed GitHub API {list_key} JSON page {page_count + 1}: {exc}"
            ) from exc
        pos = next_pos
        page_count += 1
        if not isinstance(page, dict):
            raise ReleaseManifestError(
                f"GitHub API {list_key} page {page_count} must be a JSON object"
            )
        total_count = page.get("total_count")
        if not _is_strict_int(total_count) or total_count < 0:
            raise ReleaseManifestError(
                f"GitHub API {list_key} page {page_count} missing valid total_count"
            )
        if expected_total is None:
            expected_total = total_count
        elif total_count != expected_total:
            raise ReleaseManifestError(
                f"GitHub API {list_key} total_count drifted across pages "
                f"({expected_total} != {total_count})"
            )
        page_items = page.get(list_key)
        if not isinstance(page_items, list) or not all(
            isinstance(entry, dict) for entry in page_items
        ):
            raise ReleaseManifestError(
                f"GitHub API {list_key} page {page_count} missing object list {list_key!r}"
            )
        items.extend(page_items)

    if page_count == 0 or expected_total is None:
        raise ReleaseManifestError(f"GitHub API {list_key} payload is empty")
    if len(items) != expected_total:
        raise ReleaseManifestError(
            f"GitHub API {list_key} total_count mismatch: expected {expected_total}, got {len(items)}"
        )
    return items


def _extract_paginated_list(
    container: Mapping[str, Any],
    *,
    list_key: str,
    total_key: str,
) -> list[dict[str, Any]]:
    raw_value = container.get(list_key)
    if isinstance(raw_value, (bytes, str)):
        return parse_paginated_github_api_json(raw_value, list_key=list_key)
    if isinstance(raw_value, Mapping):
        return parse_paginated_github_api_json(json.dumps(raw_value), list_key=list_key)
    if not isinstance(raw_value, list) or not all(
        isinstance(item, Mapping) for item in raw_value
    ):
        raise ReleaseManifestError(
            f"qualification.{list_key} must be a list of JSON objects"
        )
    if total_key not in container:
        raise ReleaseManifestError(
            f"qualification missing required {total_key!r} for {list_key!r}"
        )
    declared_total = container[total_key]
    if not _is_strict_int(declared_total) or declared_total != len(raw_value):
        raise ReleaseManifestError(
            f"qualification.{total_key} ({declared_total!r}) does not match "
            f"{list_key} count ({len(raw_value)})"
        )
    return [dict(item) for item in raw_value]


def verify_ci_qualification(
    qualification: Mapping[str, Any],
    *,
    expected_git_sha: str,
    expected_repository: str = TRUSTED_CI_REPOSITORY,
) -> dict[str, Any]:
    """Verify attempt-bound 7-job CI qualification and candidate artifact provenance."""

    expected_sha = validate_release_sha(expected_git_sha)
    if expected_repository != TRUSTED_CI_REPOSITORY:
        raise ReleaseManifestError(
            f"untrusted CI repository override: expected {TRUSTED_CI_REPOSITORY!r}, "
            f"got {expected_repository!r}"
        )
    if not isinstance(qualification, Mapping):
        raise ReleaseManifestError("CI qualification payload must be an object")
    run = qualification.get("run")
    if not isinstance(run, Mapping):
        raise ReleaseManifestError("CI qualification missing 'run' object")

    repo_from_run: str | None = None
    run_repo = run.get("repository")
    if isinstance(run_repo, Mapping):
        full_name = run_repo.get("full_name")
        if isinstance(full_name, str) and full_name:
            repo_from_run = full_name
    elif isinstance(run_repo, str) and run_repo:
        repo_from_run = run_repo
    if repo_from_run is None:
        raise ReleaseManifestError(
            "CI qualification run object missing authoritative repository identity"
        )

    repo_top = qualification.get("repository")
    if repo_top is not None:
        if not isinstance(repo_top, str):
            raise ReleaseManifestError("qualification.repository must be a string")
        if repo_top != repo_from_run:
            raise ReleaseManifestError(
                f"repository mismatch between qualification ({repo_top!r}) "
                f"and run ({repo_from_run!r})"
            )
    repository = repo_from_run
    if repository != expected_repository:
        raise ReleaseManifestError(
            f"untrusted CI repository: expected {expected_repository!r}, got {repository!r}"
        )

    if run.get("name") != TRUSTED_CI_WORKFLOW_NAME:
        raise ReleaseManifestError(
            f"untrusted CI workflow name: expected {TRUSTED_CI_WORKFLOW_NAME!r}, got {run.get('name')!r}"
        )
    if run.get("path") != TRUSTED_CI_WORKFLOW_PATH:
        raise ReleaseManifestError(
            f"untrusted CI workflow path: expected {TRUSTED_CI_WORKFLOW_PATH!r}, got {run.get('path')!r}"
        )
    workflow_id = run.get("workflow_id")
    if not _is_strict_int(workflow_id) or workflow_id <= 0:
        raise ReleaseManifestError(
            f"CI workflow_id must be a positive integer, got {workflow_id!r}"
        )
    if run.get("event") != "push":
        raise ReleaseManifestError(
            f"CI qualification requires push event on main, got {run.get('event')!r}"
        )
    if run.get("head_branch") != "main":
        raise ReleaseManifestError(
            f"CI qualification requires head_branch 'main', got {run.get('head_branch')!r}"
        )
    if run.get("head_sha") != expected_sha:
        raise ReleaseManifestError(
            f"CI run head_sha mismatch: expected {expected_sha}, got {run.get('head_sha')!r}"
        )
    if run.get("status") != "completed":
        raise ReleaseManifestError(
            f"CI run must be completed, got {run.get('status')!r}"
        )
    if run.get("conclusion") != "success":
        raise ReleaseManifestError(
            f"CI run conclusion must be success, got {run.get('conclusion')!r}"
        )
    run_id = run.get("id")
    if not _is_strict_int(run_id) or run_id <= 0:
        raise ReleaseManifestError(
            f"CI run_id must be a positive integer, got {run_id!r}"
        )
    run_attempt = run.get("run_attempt")
    if not _is_strict_int(run_attempt) or run_attempt <= 0:
        raise ReleaseManifestError(
            f"CI run_attempt must be a positive integer, got {run_attempt!r}"
        )

    jobs = _extract_paginated_list(
        qualification, list_key="jobs", total_key="jobs_total_count"
    )
    if not jobs:
        raise ReleaseManifestError("CI qualification jobs list must not be empty")

    required_counts: dict[str, int] = {name: 0 for name in REQUIRED_CI_JOB_NAMES}
    build_job_window: tuple[datetime, datetime] | None = None
    for idx, job in enumerate(jobs):
        job_name = job.get("name")
        if not isinstance(job_name, str) or not job_name:
            raise ReleaseManifestError(f"CI job[{idx}] missing valid name")
        if job.get("run_id") != run_id or not _is_strict_int(job.get("run_id")):
            raise ReleaseManifestError(
                f"CI job {job_name!r} run_id mismatch: expected {run_id}, got {job.get('run_id')!r}"
            )
        if job.get("run_attempt") != run_attempt or not _is_strict_int(
            job.get("run_attempt")
        ):
            raise ReleaseManifestError(
                f"CI job {job_name!r} run_attempt mismatch: expected {run_attempt}, got {job.get('run_attempt')!r}"
            )
        if job.get("head_sha") != expected_sha:
            raise ReleaseManifestError(
                f"CI job {job_name!r} head_sha mismatch: expected {expected_sha}, got {job.get('head_sha')!r}"
            )
        if job.get("status") != "completed":
            raise ReleaseManifestError(
                f"CI job {job_name!r} is not completed: {job.get('status')!r}"
            )
        if job.get("conclusion") != "success":
            raise ReleaseManifestError(
                f"CI job {job_name!r} conclusion must be success, got {job.get('conclusion')!r}"
            )
        if job_name in required_counts:
            required_counts[job_name] += 1
            if required_counts[job_name] > 1:
                raise ReleaseManifestError(
                    f"duplicate required CI job {job_name!r} in run_attempt {run_attempt}"
                )
            if job_name == "Build Docker Images":
                started = _parse_iso_utc(
                    job.get("started_at"), label="Build Docker Images started_at"
                )
                completed = _parse_iso_utc(
                    job.get("completed_at"), label="Build Docker Images completed_at"
                )
                if started > completed:
                    raise ReleaseManifestError(
                        "Build Docker Images started_at exceeds completed_at"
                    )
                build_job_window = (started, completed)

    missing_jobs = [name for name, count in required_counts.items() if count != 1]
    if missing_jobs:
        raise ReleaseManifestError(
            f"CI qualification missing required jobs: {', '.join(missing_jobs)}"
        )
    if build_job_window is None:
        raise ReleaseManifestError(
            "Build Docker Images job missing attempt execution timestamps"
        )

    artifacts = _extract_paginated_list(
        qualification, list_key="artifacts", total_key="artifacts_total_count"
    )
    expected_artifact_name = f"release-candidates-{expected_sha}"
    matching = [a for a in artifacts if a.get("name") == expected_artifact_name]
    if len(matching) != 1:
        raise ReleaseManifestError(
            f"expected exactly 1 artifact named {expected_artifact_name!r}, found {len(matching)}"
        )
    art = matching[0]
    artifact_id = art.get("id")
    if not _is_strict_int(artifact_id) or artifact_id <= 0:
        raise ReleaseManifestError(
            f"candidate artifact id must be a positive integer, got {artifact_id!r}"
        )
    if art.get("expired") is not False:
        raise ReleaseManifestError(
            f"candidate artifact {expected_artifact_name!r} is expired"
        )
    size_in_bytes = art.get("size_in_bytes")
    if not _is_strict_int(size_in_bytes) or size_in_bytes <= 0:
        raise ReleaseManifestError(
            f"candidate artifact size_in_bytes must be positive int, got {size_in_bytes!r}"
        )
    wf_run = art.get("workflow_run")
    if not isinstance(wf_run, Mapping):
        raise ReleaseManifestError("candidate artifact missing workflow_run binding")
    if wf_run.get("id") != run_id or not _is_strict_int(wf_run.get("id")):
        raise ReleaseManifestError(
            f"candidate artifact workflow_run.id mismatch: expected {run_id}, got {wf_run.get('id')!r}"
        )
    if wf_run.get("head_sha") != expected_sha:
        raise ReleaseManifestError(
            f"candidate artifact workflow_run.head_sha mismatch: expected {expected_sha}"
        )
    if "head_branch" in wf_run and wf_run.get("head_branch") != "main":
        raise ReleaseManifestError(
            f"candidate artifact workflow_run.head_branch must be 'main', got {wf_run.get('head_branch')!r}"
        )

    art_created_raw = art.get("created_at")
    art_created = _parse_iso_utc(art_created_raw, label="candidate artifact created_at")
    build_started, build_completed = build_job_window
    if not (build_started <= art_created <= build_completed):
        raise ReleaseManifestError(
            f"candidate artifact created_at ({art_created.isoformat()}) falls outside "
            f"run_attempt {run_attempt} Build Docker Images window "
            f"[{build_started.isoformat()}, {build_completed.isoformat()}]"
        )

    artifact_digest = art.get("digest")
    if artifact_digest is not None:
        artifact_digest = _require_sha256_digest(
            artifact_digest, label="candidate artifact digest"
        )

    return {
        "repository": repository,
        "workflow_name": TRUSTED_CI_WORKFLOW_NAME,
        "workflow_path": TRUSTED_CI_WORKFLOW_PATH,
        "workflow_id": workflow_id,
        "event": "push",
        "head_branch": "main",
        "head_sha": expected_sha,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "required_jobs": list(REQUIRED_CI_JOB_NAMES),
        "artifact_id": artifact_id,
        "artifact_name": expected_artifact_name,
        "artifact_size_bytes": size_in_bytes,
        "artifact_digest": artifact_digest,
        "artifact_created_at": str(art_created_raw),
    }


def extract_candidate_bundle_zip(
    zip_path: Path,
    dest_dir: Path,
    *,
    expected_zip_sha256: str | None = None,
) -> Path:
    """Safely verify and stream-extract the exact 4-file candidate bundle ZIP into a 0o700 dir."""

    if zip_path.is_symlink():
        raise ReleaseManifestError(f"candidate ZIP must not be a symlink: {zip_path}")
    if dest_dir.is_symlink():
        raise ReleaseManifestError(
            f"candidate extraction dir must not be a symlink: {dest_dir}"
        )
    if dest_dir.exists():
        if not dest_dir.is_dir() or any(dest_dir.iterdir()):
            raise ReleaseManifestError(
                f"candidate extraction dir must be new or empty: {dest_dir}"
            )

    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        zip_fd = os.open(zip_path, open_flags)
    except OSError as exc:
        raise ReleaseManifestError(
            f"candidate ZIP not found or unreadable: {zip_path}: {exc}"
        ) from exc

    try:
        st = os.fstat(zip_fd)
        if not stat.S_ISREG(st.st_mode):
            raise ReleaseManifestError(
                f"candidate ZIP must be a regular file: {zip_path}"
            )
        zip_file_obj = os.fdopen(zip_fd, "rb")
        zip_fd = -1
    except Exception:
        if zip_fd >= 0:
            os.close(zip_fd)
        raise

    with zip_file_obj:
        if expected_zip_sha256 is not None:
            expected_hex = _normalize_optional_sha256_hex(
                expected_zip_sha256, label="expected_zip_sha256"
            )
            hasher = hashlib.sha256()
            while chunk := zip_file_obj.read(STREAM_CHUNK_BYTES):
                hasher.update(chunk)
            actual_hex = hasher.hexdigest()
            if actual_hex != expected_hex:
                raise ReleaseManifestError(
                    f"candidate ZIP sha256 mismatch: expected {expected_hex}, got {actual_hex}"
                )
            zip_file_obj.seek(0)

        try:
            zf_ctx = zipfile.ZipFile(zip_file_obj, "r")
        except (zipfile.BadZipFile, OSError) as exc:
            raise ReleaseManifestError(
                f"invalid candidate ZIP archive {zip_path}: {exc}"
            ) from exc

        with zf_ctx as zf:
            infos = zf.infolist()
            seen_names: set[str] = set()
            for info in infos:
                name = info.filename
                orig_name = getattr(info, "orig_filename", name)
                if info.is_dir() or name.endswith("/"):
                    raise ReleaseManifestError(
                        f"candidate ZIP must not contain directory entries: {orig_name!r}"
                    )
                if (
                    orig_name != name
                    or "\x00" in orig_name
                    or "\x00" in name
                    or "/" in orig_name
                    or "\\" in orig_name
                    or "/" in name
                    or "\\" in name
                    or name in {"", ".", ".."}
                ):
                    raise ReleaseManifestError(
                        f"candidate ZIP contains unsafe path entry: {orig_name!r}"
                    )
                if info.flag_bits & 0x1:
                    raise ReleaseManifestError(
                        f"candidate ZIP contains encrypted entry: {name!r}"
                    )
                if info.compress_type not in {
                    zipfile.ZIP_STORED,
                    zipfile.ZIP_DEFLATED,
                }:
                    raise ReleaseManifestError(
                        f"candidate ZIP contains unsupported compression method "
                        f"{info.compress_type} for {name!r}"
                    )
                unix_mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(unix_mode):
                    raise ReleaseManifestError(
                        f"candidate ZIP contains symlink entry: {name!r}"
                    )
                if unix_mode != 0 and stat.S_IFMT(unix_mode) not in {0, stat.S_IFREG}:
                    raise ReleaseManifestError(
                        f"candidate ZIP contains non-regular entry {name!r} (mode={oct(unix_mode)})"
                    )
                if name in seen_names:
                    raise ReleaseManifestError(
                        f"candidate ZIP contains duplicate entry: {name!r}"
                    )
                seen_names.add(name)
                max_limit = (
                    MAX_OCI_JSON_BYTES
                    if name == "release-manifest.json"
                    else MAX_CANDIDATE_ZIP_MEMBER_BYTES
                )
                if info.file_size < 0 or info.file_size > max_limit:
                    raise ReleaseManifestError(
                        f"candidate ZIP member {name!r} size {info.file_size} exceeds limit {max_limit}"
                    )

            if seen_names != CANDIDATE_BUNDLE_REQUIRED_FILES:
                raise ReleaseManifestError(
                    f"candidate ZIP entries {sorted(seen_names)} do not match required "
                    f"root files {sorted(CANDIDATE_BUNDLE_REQUIRED_FILES)}"
                )

            dest_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(dest_dir, 0o700)

            created_files: list[Path] = []
            try:
                for info in infos:
                    name = info.filename
                    target = dest_dir / name
                    created_files.append(target)
                    max_limit = (
                        MAX_OCI_JSON_BYTES
                        if name == "release-manifest.json"
                        else MAX_CANDIDATE_ZIP_MEMBER_BYTES
                    )
                    written = 0
                    with zf.open(info, "r") as src, target.open("wb") as dst:
                        while chunk := src.read(STREAM_CHUNK_BYTES):
                            written += len(chunk)
                            if written > max_limit:
                                raise ReleaseManifestError(
                                    f"candidate ZIP member {name!r} exceeded limit while streaming"
                                )
                            dst.write(chunk)
                    if written != info.file_size:
                        raise ReleaseManifestError(
                            f"candidate ZIP member {name!r} size mismatch "
                            f"(streamed {written} != header {info.file_size})"
                        )
                    os.chmod(target, 0o600)
            except (
                zlib.error,
                zipfile.BadZipFile,
                NotImplementedError,
                OSError,
            ) as exc:
                for fpath in created_files:
                    fpath.unlink(missing_ok=True)
                raise ReleaseManifestError(
                    f"corrupt or unsupported candidate ZIP stream during extraction: {exc}"
                ) from exc
            except BaseException:
                for fpath in created_files:
                    fpath.unlink(missing_ok=True)
                raise

    return dest_dir


def verify_capture_completion_capability(
    manifest: Mapping[str, Any],
    *,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Verify C1 capture-completion capability invariants (capability != activation receipt)."""

    validate_release_manifest_structure(manifest)
    migrations = manifest["migrations"]
    c1 = manifest["capture_completion"]
    req_041_sha = str(migrations["required_entries"][REQUIRED_C1_MIGRATION])
    if c1["required_migration_sha256"] != req_041_sha:
        raise ReleaseManifestError(
            "capture_completion.required_migration_sha256 does not match migrations ledger"
        )
    if int(str(migrations["latest_migration"])[:3]) < 41:
        raise ReleaseManifestError(
            "migrations.latest_migration cannot precede 041_capture_completion_receipts.sql"
        )
    if repo_root is not None:
        recomputed_migrations = collect_migration_identity(repo_root)
        if recomputed_migrations != dict(migrations):
            raise ReleaseManifestError(
                "manifest migrations section diverges from checked-out repository"
            )
        recomputed_c1 = collect_capture_completion_contract(
            repo_root, migration_identity=recomputed_migrations
        )
        if recomputed_c1 != dict(c1):
            raise ReleaseManifestError(
                "manifest capture_completion section diverges from checked-out repository"
            )
    return {
        "completion_protocol_version": CAPTURE_COMPLETION_ACTIVATION_PROTOCOL,
        "required_migration": REQUIRED_C1_MIGRATION,
        "required_migration_sha256": req_041_sha,
        "migrations_manifest_sha256": str(migrations["manifest_sha256"]),
        "latest_migration": str(migrations["latest_migration"]),
    }


def verify_compatible_backout(
    current_manifest: Mapping[str, Any],
    *,
    backout_mode: Literal["admissions_off", "c1_compatible_release"],
    backout_manifest: Mapping[str, Any] | None = None,
    backout_promotion_receipt: Mapping[str, Any] | None = None,
    backout_manifest_sha256: str | None = None,
    applied_migration_manifest_sha256: str | None = None,
) -> dict[str, Any]:
    """Verify safe backout mode across the 041/042+ capture-completion & migration boundary."""

    current_cap = verify_capture_completion_capability(current_manifest)
    current_sha = str(current_manifest["git_sha"])
    backout_contract = current_manifest["capture_completion"]["backout_contract"]

    if backout_mode == "admissions_off":
        if backout_manifest is not None or backout_promotion_receipt is not None:
            raise ReleaseManifestError(
                "admissions_off backout must not supply a backout_manifest or backout_promotion_receipt"
            )
        if (
            backout_contract["schema_backout_mode"] != "pause_and_fix_forward"
            or backout_contract["preserve_receipts_and_verification_metadata"]
            is not True
            or backout_contract["pending_operations_reconciler_required"] is not True
        ):
            raise ReleaseManifestError(
                "current manifest backout_contract violates admissions_off invariants"
            )
        return {
            "mode": "admissions_off",
            "compatible": True,
            "current_git_sha": current_sha,
            "compatible_release_sha": None,
            "migrations_manifest_sha256": current_cap["migrations_manifest_sha256"],
        }

    if backout_mode != "c1_compatible_release":
        raise ReleaseManifestError(f"unsupported backout_mode: {backout_mode!r}")

    if backout_manifest is None:
        raise ReleaseManifestError(
            "c1_compatible_release backout requires backout_manifest"
        )
    backout_cap = verify_capture_completion_capability(backout_manifest)
    backout_sha = str(backout_manifest["git_sha"])
    if backout_sha == current_sha:
        raise ReleaseManifestError(
            "c1_compatible_release backout must reference a distinct release SHA"
        )
    if (
        backout_cap["required_migration_sha256"]
        != current_cap["required_migration_sha256"]
    ):
        raise ReleaseManifestError(
            "backout release 041 migration digest diverges from current release"
        )

    expected_ledger = (
        _require_sha256_hex(
            applied_migration_manifest_sha256,
            label="applied_migration_manifest_sha256",
        )
        if applied_migration_manifest_sha256 is not None
        else current_cap["migrations_manifest_sha256"]
    )
    if backout_cap["migrations_manifest_sha256"] != expected_ledger:
        raise ReleaseManifestError(
            "backout release migration ledger is incompatible with applied DB migrations "
            f"(backout {backout_cap['latest_migration']} / {backout_cap['migrations_manifest_sha256']} "
            f"!= applied {expected_ledger}); use admissions_off instead"
        )

    if backout_promotion_receipt is not None:
        resolved_backout_sha = (
            _require_sha256_hex(
                backout_manifest_sha256, label="backout_manifest_sha256"
            )
            if backout_manifest_sha256 is not None
            else hashlib.sha256(
                serialize_manifest(backout_manifest).encode("utf-8")
            ).hexdigest()
        )
        validate_promotion_receipt_structure(
            backout_promotion_receipt,
            manifest=backout_manifest,
            manifest_sha256=resolved_backout_sha,
        )

    return {
        "mode": "c1_compatible_release",
        "compatible": True,
        "current_git_sha": current_sha,
        "compatible_release_sha": backout_sha,
        "migrations_manifest_sha256": expected_ledger,
    }


def verify_capture_completion_activation_binding(
    manifest: Mapping[str, Any],
    *,
    gc_c1_receipt: Mapping[str, Any],
    repo_root: Path | None = None,
    backout_manifest: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Bind an external authoritative GC-C1 activation receipt to a verified release manifest."""

    cap = verify_capture_completion_capability(manifest, repo_root=repo_root)
    if not isinstance(gc_c1_receipt, Mapping):
        raise ReleaseManifestError("gc_c1_receipt must be a JSON object")
    if gc_c1_receipt.get("schema_type") != "egp_gc_c1_activation_receipt":
        raise ReleaseManifestError(
            "gc_c1_receipt schema_type must be egp_gc_c1_activation_receipt"
        )
    if (
        not _is_strict_int(gc_c1_receipt.get("schema_version"))
        or gc_c1_receipt.get("schema_version") != 1
    ):
        raise ReleaseManifestError("gc_c1_receipt schema_version must be 1")
    if gc_c1_receipt.get("gate") != "GC-C1":
        raise ReleaseManifestError("gc_c1_receipt gate must be GC-C1")
    if gc_c1_receipt.get("release_sha") != manifest["git_sha"]:
        raise ReleaseManifestError(
            "gc_c1_receipt release_sha does not match manifest git_sha"
        )
    if (
        gc_c1_receipt.get("migration_manifest_sha256")
        != cap["migrations_manifest_sha256"]
    ):
        raise ReleaseManifestError(
            "gc_c1_receipt migration_manifest_sha256 does not match manifest migrations ledger"
        )
    if (
        gc_c1_receipt.get("completion_protocol_version")
        != cap["completion_protocol_version"]
    ):
        raise ReleaseManifestError(
            f"gc_c1_receipt completion_protocol_version must be {cap['completion_protocol_version']!r}"
        )
    if gc_c1_receipt.get("activation_state") != "activated":
        raise ReleaseManifestError("gc_c1_receipt activation_state must be 'activated'")

    fence = gc_c1_receipt.get("old_promoter_fence")
    if not isinstance(fence, Mapping):
        raise ReleaseManifestError("gc_c1_receipt missing old_promoter_fence object")
    if (
        fence.get("verified") is not True
        or fence.get("bypass_permitted") is not False
        or not _is_strict_int(fence.get("unknown_writers"))
        or fence.get("unknown_writers") != 0
    ):
        raise ReleaseManifestError(
            "gc_c1_receipt old_promoter_fence invariants violated"
        )

    backout = gc_c1_receipt.get("backout")
    if not isinstance(backout, Mapping):
        raise ReleaseManifestError("gc_c1_receipt missing backout object")
    if backout.get("bypass_guard_permitted") is not False:
        raise ReleaseManifestError(
            "gc_c1_receipt backout.bypass_guard_permitted must be False"
        )

    mode = backout.get("mode")
    if mode == "admissions_off":
        if backout.get("compatible_release_sha") is not None:
            raise ReleaseManifestError(
                "gc_c1_receipt compatible_release_sha must be null for admissions_off"
            )
        if backout.get("compatibility_evidence_ref") is not None:
            raise ReleaseManifestError(
                "gc_c1_receipt compatibility_evidence_ref must be null for admissions_off"
            )
        verify_compatible_backout(
            manifest,
            backout_mode="admissions_off",
            backout_manifest=backout_manifest,
        )
        compat_sha: str | None = None
    elif mode == "c1_compatible_release":
        raw_compat_sha = backout.get("compatible_release_sha")
        if not isinstance(raw_compat_sha, str):
            raise ReleaseManifestError(
                "gc_c1_receipt compatible_release_sha must be a SHA string"
            )
        compat_sha = validate_release_sha(raw_compat_sha)
        if compat_sha == manifest["git_sha"]:
            raise ReleaseManifestError(
                "gc_c1_receipt compatible_release_sha must differ from release_sha"
            )
        ev_ref = backout.get("compatibility_evidence_ref")
        if not isinstance(ev_ref, str) or not ev_ref.strip():
            raise ReleaseManifestError(
                "gc_c1_receipt compatibility_evidence_ref is required"
            )
        if backout_manifest is None:
            raise ReleaseManifestError(
                "c1_compatible_release activation binding requires backout_manifest "
                "to verify exact migration-ledger compatibility"
            )
        if backout_manifest.get("git_sha") != compat_sha:
            raise ReleaseManifestError(
                "backout_manifest git_sha does not match gc_c1_receipt compatible_release_sha"
            )
        verify_compatible_backout(
            manifest,
            backout_mode="c1_compatible_release",
            backout_manifest=backout_manifest,
        )
    else:
        raise ReleaseManifestError(f"gc_c1_receipt invalid backout mode: {mode!r}")

    return {
        "release_sha": str(manifest["git_sha"]),
        "migration_manifest_sha256": cap["migrations_manifest_sha256"],
        "completion_protocol_version": cap["completion_protocol_version"],
        "backout_mode": mode,
        "compatible_release_sha": compat_sha,
    }


def _validate_repository_prefix(
    *,
    promotion_target: Literal["production", "rehearsal"],
    registry: str,
    repository_prefix: str,
) -> None:
    if not isinstance(registry, str) or not registry.strip():
        raise ReleaseManifestError("registry must be a non-empty string")
    if not isinstance(repository_prefix, str) or not _OCI_REPO_PREFIX_RE.fullmatch(
        repository_prefix
    ):
        raise ReleaseManifestError(
            f"invalid OCI repository_prefix: {repository_prefix!r}"
        )
    if not repository_prefix.startswith(f"{registry}/"):
        raise ReleaseManifestError(
            f"repository_prefix {repository_prefix!r} must start with {registry + '/'!r}"
        )

    authority, repo_path = repository_prefix.split("/", 1)
    if ":" in authority:
        host_raw, port_str = authority.rsplit(":", 1)
        if not _POSITIVE_PORT_RE.fullmatch(port_str):
            raise ReleaseManifestError(f"invalid registry port in {authority!r}")
        port_num = int(port_str)
        if port_num < 1 or port_num > 65535:
            raise ReleaseManifestError(f"registry port out of range: {port_num}")
    else:
        host_raw, port_num = authority, 443

    if host_raw.endswith(".") or ".." in host_raw:
        raise ReleaseManifestError(
            f"registry host must not use trailing dot or empty labels: {authority!r}"
        )
    if (
        host_raw == TRUSTED_PRODUCTION_REGISTRY
        and ":" in authority
        and port_num
        in {
            80,
            443,
        }
    ):
        raise ReleaseManifestError(
            f"registry authority must not alias {TRUSTED_PRODUCTION_REGISTRY} with explicit port {port_num}"
        )

    if promotion_target == "production":
        if registry != TRUSTED_PRODUCTION_REGISTRY:
            raise ReleaseManifestError(
                f"production promotion requires registry {TRUSTED_PRODUCTION_REGISTRY!r}, got {registry!r}"
            )
        if repository_prefix != TRUSTED_PRODUCTION_REPO_PREFIX:
            raise ReleaseManifestError(
                f"production promotion requires repository_prefix "
                f"{TRUSTED_PRODUCTION_REPO_PREFIX!r}, got {repository_prefix!r}"
            )
    elif promotion_target == "rehearsal":
        prod_host, prod_path = TRUSTED_PRODUCTION_REPO_PREFIX.split("/", 1)
        norm_path = repo_path.rstrip("/")
        if (
            host_raw == prod_host
            and port_num in {80, 443}
            and (
                norm_path == prod_path
                or any(norm_path == f"{prod_path}-{key}" for key in IMAGE_KEYS)
            )
        ):
            raise ReleaseManifestError(
                "rehearsal promotion must use an isolated non-production repository_prefix"
            )
    else:
        raise ReleaseManifestError(
            f"unsupported promotion_target: {promotion_target!r}"
        )


def validate_promotion_receipt_structure(
    receipt: Mapping[str, Any],
    *,
    manifest: Mapping[str, Any] | None = None,
    manifest_sha256: str | None = None,
    expected_promotion_target: Literal["production", "rehearsal"] | None = None,
) -> None:
    """Strictly validate a promotion-receipt.json structure and cross-bind against manifest."""

    if not isinstance(receipt, Mapping):
        raise ReleaseManifestError("promotion receipt must be a JSON object")
    _require_exact_keys(receipt, _RECEIPT_TOP_KEYS, label="promotion receipt")

    if receipt["schema_type"] != PROMOTION_RECEIPT_SCHEMA_TYPE:
        raise ReleaseManifestError(
            f"promotion receipt schema_type must be {PROMOTION_RECEIPT_SCHEMA_TYPE!r}"
        )
    if (
        not _is_strict_int(receipt["schema_version"])
        or receipt["schema_version"] != PROMOTION_RECEIPT_SCHEMA_VERSION
    ):
        raise ReleaseManifestError("promotion receipt schema_version must be 1")

    promotion_target = receipt["promotion_target"]
    if promotion_target not in {"production", "rehearsal"}:
        raise ReleaseManifestError(
            f"promotion receipt promotion_target invalid: {promotion_target!r}"
        )
    if (
        expected_promotion_target is not None
        and promotion_target != expected_promotion_target
    ):
        raise ReleaseManifestError(
            f"promotion_target mismatch: expected {expected_promotion_target!r}, got {promotion_target!r}"
        )

    git_sha = validate_release_sha(str(receipt["git_sha"]))
    receipt_manifest_sha = _require_sha256_hex(
        receipt["manifest_sha256"], label="promotion receipt manifest_sha256"
    )
    if receipt["candidate_bundle_name"] != f"release-candidates-{git_sha}":
        raise ReleaseManifestError("promotion receipt candidate_bundle_name mismatch")

    registry = receipt["registry"]
    repo_prefix = receipt["repository_prefix"]
    _validate_repository_prefix(
        promotion_target=promotion_target,
        registry=str(registry),
        repository_prefix=str(repo_prefix),
    )

    uses_placeholder = receipt["uses_placeholder_web_domains"]
    if not isinstance(uses_placeholder, bool):
        raise ReleaseManifestError(
            "promotion receipt uses_placeholder_web_domains must be boolean"
        )
    acceptance_ref = receipt["production_acceptance_ref"]
    if promotion_target == "production":
        if uses_placeholder is not False:
            raise ReleaseManifestError(
                "production promotion receipt must not allow placeholder web domains"
            )
        if not isinstance(acceptance_ref, str) or not acceptance_ref.strip():
            raise ReleaseManifestError(
                "production promotion receipt requires non-empty production_acceptance_ref"
            )
    elif acceptance_ref is not None and (
        not isinstance(acceptance_ref, str) or not acceptance_ref.strip()
    ):
        raise ReleaseManifestError(
            "rehearsal production_acceptance_ref must be null or non-empty string"
        )

    source_ci = receipt["source_ci"]
    if not isinstance(source_ci, Mapping):
        raise ReleaseManifestError("promotion receipt source_ci must be an object")
    _require_exact_keys(source_ci, _RECEIPT_SOURCE_CI_KEYS, label="source_ci")
    if (
        source_ci["repository"] != TRUSTED_CI_REPOSITORY
        or source_ci["workflow_name"] != TRUSTED_CI_WORKFLOW_NAME
        or source_ci["workflow_path"] != TRUSTED_CI_WORKFLOW_PATH
        or not _is_strict_int(source_ci["workflow_id"])
        or source_ci["workflow_id"] <= 0
        or source_ci["event"] != "push"
        or source_ci["head_branch"] != "main"
        or source_ci["head_sha"] != git_sha
        or not _is_strict_int(source_ci["run_id"])
        or source_ci["run_id"] <= 0
        or not _is_strict_int(source_ci["run_attempt"])
        or source_ci["run_attempt"] <= 0
        or source_ci["required_jobs"] != list(REQUIRED_CI_JOB_NAMES)
        or not _is_strict_int(source_ci["artifact_id"])
        or source_ci["artifact_id"] <= 0
        or source_ci["artifact_name"] != f"release-candidates-{git_sha}"
        or not _is_strict_int(source_ci["artifact_size_bytes"])
        or source_ci["artifact_size_bytes"] <= 0
    ):
        raise ReleaseManifestError("promotion receipt source_ci metadata is invalid")
    if source_ci["artifact_digest"] is not None:
        _require_sha256_digest(
            source_ci["artifact_digest"], label="source_ci.artifact_digest"
        )
    _parse_iso_utc(
        source_ci["artifact_created_at"], label="source_ci.artifact_created_at"
    )

    promo_run = receipt["promotion_run"]
    if not isinstance(promo_run, Mapping):
        raise ReleaseManifestError("promotion receipt promotion_run must be an object")
    _require_exact_keys(promo_run, _RECEIPT_PROMOTION_RUN_KEYS, label="promotion_run")
    expected_env = (
        "production-image-promotion"
        if promotion_target == "production"
        else "rehearsal-image-promotion"
    )
    if (
        promo_run["repository"] != TRUSTED_CI_REPOSITORY
        or promo_run["workflow_path"] != TRUSTED_PROMOTION_WORKFLOW_PATH
        or promo_run["ref"] != "refs/heads/main"
        or not _is_strict_int(promo_run["run_id"])
        or promo_run["run_id"] <= 0
        or not _is_strict_int(promo_run["run_attempt"])
        or promo_run["run_attempt"] <= 0
        or promo_run["environment"] != expected_env
    ):
        raise ReleaseManifestError(
            "promotion receipt promotion_run metadata is invalid"
        )

    images = receipt["images"]
    if not isinstance(images, Mapping) or set(images.keys()) != set(IMAGE_KEYS):
        raise ReleaseManifestError(
            "promotion receipt images must have api, worker, web"
        )

    expected_tag = f"sha-{git_sha}"
    seen_manifest_digests: set[str] = set()
    seen_config_digests: set[str] = set()
    seen_archive_digests: set[str] = set()
    for key in IMAGE_KEYS:
        img = images[key]
        if not isinstance(img, Mapping):
            raise ReleaseManifestError(f"promotion receipt images.{key} must be object")
        _require_exact_keys(img, _RECEIPT_IMAGE_KEYS, label=f"images.{key}")
        expected_repo = f"{repo_prefix}-{key}"
        if img["repository"] != expected_repo:
            raise ReleaseManifestError(
                f"promotion receipt images.{key}.repository must be {expected_repo!r}"
            )
        if img["tag"] != expected_tag or ":latest" in str(img["image_ref"]):
            raise ReleaseManifestError(
                f"promotion receipt images.{key} must use immutable tag {expected_tag!r} without :latest"
            )
        m_digest = _require_sha256_digest(
            img["manifest_digest"], label=f"images.{key}.manifest_digest"
        )
        c_digest = _require_sha256_digest(
            img["config_digest"], label=f"images.{key}.config_digest"
        )
        a_sha = _require_sha256_hex(
            img["archive_sha256"], label=f"images.{key}.archive_sha256"
        )
        if img["media_type"] not in OCI_MANIFEST_MEDIA_TYPES:
            raise ReleaseManifestError(f"images.{key}.media_type unsupported")
        if img["image_ref"] != f"{expected_repo}@{m_digest}":
            raise ReleaseManifestError(
                f"images.{key}.image_ref must be {expected_repo}@{m_digest}"
            )
        if not isinstance(img["archive_path"], str) or not img["archive_path"]:
            raise ReleaseManifestError(f"images.{key}.archive_path invalid")
        layers = img["layer_digests"]
        if not isinstance(layers, list) or not layers:
            raise ReleaseManifestError(f"images.{key}.layer_digests invalid")
        for lidx, ldig in enumerate(layers):
            _require_sha256_digest(ldig, label=f"images.{key}.layer_digests[{lidx}]")
        if (
            m_digest in seen_manifest_digests
            or c_digest in seen_config_digests
            or a_sha in seen_archive_digests
        ):
            raise ReleaseManifestError(
                f"duplicate digest across promoted images at {key!r}"
            )
        seen_manifest_digests.add(m_digest)
        seen_config_digests.add(c_digest)
        seen_archive_digests.add(a_sha)

    roles = receipt["roles"]
    if not isinstance(roles, Mapping) or set(roles.keys()) != set(ROLE_TO_IMAGE_KEY):
        raise ReleaseManifestError("promotion receipt roles keys mismatch")
    for role_name, expected_key in ROLE_TO_IMAGE_KEY.items():
        role_obj = roles[role_name]
        if not isinstance(role_obj, Mapping):
            raise ReleaseManifestError(
                f"promotion receipt roles.{role_name} must be object"
            )
        _require_exact_keys(role_obj, _RECEIPT_ROLE_KEYS, label=f"roles.{role_name}")
        target_img = images[expected_key]
        if (
            role_obj["image_key"] != expected_key
            or role_obj["image_ref"] != target_img["image_ref"]
            or role_obj["manifest_digest"] != target_img["manifest_digest"]
            or role_obj["config_digest"] != target_img["config_digest"]
        ):
            raise ReleaseManifestError(
                f"promotion receipt roles.{role_name} diverges from images.{expected_key}"
            )

    c1_summary = receipt["capture_completion"]
    if not isinstance(c1_summary, Mapping):
        raise ReleaseManifestError(
            "promotion receipt capture_completion must be object"
        )
    _require_exact_keys(c1_summary, _RECEIPT_C1_KEYS, label="capture_completion")
    if (
        c1_summary["completion_protocol_version"]
        != CAPTURE_COMPLETION_ACTIVATION_PROTOCOL
        or c1_summary["required_migration"] != REQUIRED_C1_MIGRATION
    ):
        raise ReleaseManifestError(
            "promotion receipt capture_completion metadata invalid"
        )
    _require_sha256_hex(
        c1_summary["required_migration_sha256"],
        label="capture_completion.required_migration_sha256",
    )
    _require_sha256_hex(
        c1_summary["migrations_manifest_sha256"],
        label="capture_completion.migrations_manifest_sha256",
    )
    if (
        not isinstance(c1_summary["latest_migration"], str)
        or not _MIGRATION_NAME_RE.fullmatch(c1_summary["latest_migration"])
        or int(c1_summary["latest_migration"][:3]) < 41
    ):
        raise ReleaseManifestError(
            "promotion receipt capture_completion.latest_migration invalid"
        )

    if manifest_sha256 is not None:
        expected_msha = _require_sha256_hex(manifest_sha256, label="manifest_sha256")
        if receipt_manifest_sha != expected_msha:
            raise ReleaseManifestError(
                f"promotion receipt manifest_sha256 mismatch: expected {expected_msha}, got {receipt_manifest_sha}"
            )

    if manifest is not None:
        validate_release_manifest_structure(manifest)
        if manifest["git_sha"] != git_sha:
            raise ReleaseManifestError(
                "promotion receipt git_sha diverges from manifest"
            )
        if manifest["web_artifact"]["uses_placeholder_domains"] is not uses_placeholder:
            raise ReleaseManifestError(
                "promotion receipt uses_placeholder_web_domains diverges from manifest"
            )
        for key in IMAGE_KEYS:
            m_img = manifest["images"][key]
            r_img = images[key]
            for field in (
                "manifest_digest",
                "config_digest",
                "media_type",
                "archive_path",
                "archive_sha256",
                "layer_digests",
            ):
                if r_img[field] != m_img[field]:
                    raise ReleaseManifestError(
                        f"promotion receipt images.{key}.{field} diverges from manifest"
                    )
        if (
            c1_summary["required_migration_sha256"]
            != manifest["capture_completion"]["required_migration_sha256"]
            or c1_summary["migrations_manifest_sha256"]
            != manifest["migrations"]["manifest_sha256"]
            or c1_summary["latest_migration"]
            != manifest["migrations"]["latest_migration"]
        ):
            raise ReleaseManifestError(
                "promotion receipt capture_completion diverges from manifest"
            )


def _load_promotion_receipt_with_bytes(
    path: Path,
    *,
    manifest: Mapping[str, Any] | None = None,
    manifest_sha256: str | None = None,
    expected_promotion_target: Literal["production", "rehearsal"] | None = None,
) -> tuple[dict[str, Any], bytes, str]:
    raw, sha256_hex = _read_regular_file_bytes(
        path, label="promotion receipt", max_bytes=MAX_OCI_JSON_BYTES
    )
    parsed = _loads_strict_json(raw, source=str(path))
    if not isinstance(parsed, dict):
        raise ReleaseManifestError(
            f"{path}: promotion receipt root must be a JSON object"
        )
    validate_promotion_receipt_structure(
        parsed,
        manifest=manifest,
        manifest_sha256=manifest_sha256,
        expected_promotion_target=expected_promotion_target,
    )
    return parsed, raw, sha256_hex


def load_promotion_receipt_json(
    path: Path,
    *,
    manifest: Mapping[str, Any] | None = None,
    manifest_sha256: str | None = None,
    expected_promotion_target: Literal["production", "rehearsal"] | None = None,
) -> dict[str, Any]:
    """Load and strictly validate a promotion-receipt.json file."""

    parsed, _, _ = _load_promotion_receipt_with_bytes(
        path,
        manifest=manifest,
        manifest_sha256=manifest_sha256,
        expected_promotion_target=expected_promotion_target,
    )
    return parsed


def _verify_promotion_artifact_zip(
    zip_path: Path,
    *,
    expected_zip_digest: str,
    expected_receipt_bytes: bytes | None = None,
    expected_manifest_bytes: bytes | None = None,
) -> str:
    """Verify downloaded GitHub promotion-receipt ZIP digest and member bytes without TOCTOU."""

    expected_hex = _normalize_optional_sha256_hex(
        expected_zip_digest, label="promotion artifact digest"
    )
    if zip_path.is_symlink():
        raise ReleaseManifestError(
            f"promotion artifact ZIP must not be a symlink: {zip_path}"
        )
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(zip_path, open_flags)
    except OSError as exc:
        raise ReleaseManifestError(
            f"unable to open promotion artifact ZIP {zip_path}: {exc}"
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ReleaseManifestError(
                f"promotion artifact ZIP must be a regular file: {zip_path}"
            )
        fobj = os.fdopen(fd, "rb")
        fd = -1
    except Exception:
        if fd >= 0:
            os.close(fd)
        raise

    required_members = frozenset({"promotion-receipt.json", "release-manifest.json"})
    with fobj:
        hasher = hashlib.sha256()
        while chunk := fobj.read(STREAM_CHUNK_BYTES):
            hasher.update(chunk)
        actual_hex = hasher.hexdigest()
        if actual_hex != expected_hex:
            raise ReleaseManifestError(
                f"promotion artifact ZIP sha256 mismatch: expected {expected_hex}, got {actual_hex}"
            )
        fobj.seek(0)
        try:
            with zipfile.ZipFile(fobj, "r") as zf:
                infos = zf.infolist()
                seen: set[str] = set()
                for info in infos:
                    name = info.filename
                    orig_name = getattr(info, "orig_filename", name)
                    unix_mode = (info.external_attr >> 16) & 0xFFFF
                    if (
                        orig_name != name
                        or orig_name not in required_members
                        or info.is_dir()
                        or "/" in orig_name
                        or "\\" in orig_name
                        or "\x00" in orig_name
                        or (info.flag_bits & 0x1)
                        or info.compress_type
                        not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                        or stat.S_ISLNK(unix_mode)
                        or (
                            unix_mode != 0
                            and stat.S_IFMT(unix_mode) not in {0, stat.S_IFREG}
                        )
                        or name in seen
                        or info.file_size < 0
                        or info.file_size > MAX_OCI_JSON_BYTES
                    ):
                        raise ReleaseManifestError(
                            f"unsafe entry in promotion artifact ZIP: {orig_name!r}"
                        )
                    seen.add(name)
                if seen != required_members:
                    raise ReleaseManifestError(
                        f"promotion artifact ZIP entries {sorted(seen)} do not match "
                        f"{sorted(required_members)}"
                    )
                member_bytes: dict[str, bytes] = {}
                for info in infos:
                    chunks: list[bytes] = []
                    total = 0
                    with zf.open(info, "r") as member_handle:
                        while chunk := member_handle.read(STREAM_CHUNK_BYTES):
                            total += len(chunk)
                            if total > MAX_OCI_JSON_BYTES:
                                raise ReleaseManifestError(
                                    f"promotion artifact ZIP member {info.orig_filename!r} "
                                    f"exceeded {MAX_OCI_JSON_BYTES}-byte limit while streaming"
                                )
                            chunks.append(chunk)
                    if total != info.file_size:
                        raise ReleaseManifestError(
                            f"promotion artifact ZIP member {info.orig_filename!r} size mismatch "
                            f"(streamed {total} != header {info.file_size})"
                        )
                    member_bytes[info.filename] = b"".join(chunks)
                zip_receipt_bytes = member_bytes["promotion-receipt.json"]
                zip_manifest_bytes = member_bytes["release-manifest.json"]
        except ReleaseManifestError:
            raise
        except (zipfile.BadZipFile, zlib.error, NotImplementedError, OSError) as exc:
            raise ReleaseManifestError(
                f"invalid promotion artifact ZIP {zip_path}: {exc}"
            ) from exc

    if (
        expected_receipt_bytes is not None
        and zip_receipt_bytes != expected_receipt_bytes
    ):
        raise ReleaseManifestError(
            "promotion-receipt.json bytes do not match authenticated GitHub artifact ZIP member"
        )
    if (
        expected_manifest_bytes is not None
        and zip_manifest_bytes != expected_manifest_bytes
    ):
        raise ReleaseManifestError(
            "release-manifest.json bytes do not match authenticated GitHub artifact ZIP member"
        )
    return hashlib.sha256(zip_receipt_bytes).hexdigest()


_AUTHORITY_ALLOWED_TOP_KEYS: frozenset[str] = frozenset(
    {
        "repository",
        "run",
        "jobs",
        "jobs_total_count",
        "artifacts",
        "artifacts_total_count",
        "receipt_sha256",
        "production_acceptance_ref",
    }
)


def verify_promotion_authority(
    receipt: Mapping[str, Any],
    *,
    receipt_bytes_sha256: str,
    authority_bundle: Mapping[str, Any],
    expected_repository: str = TRUSTED_CI_REPOSITORY,
    promotion_artifact_zip_path: Path | None = None,
    receipt_bytes: bytes | None = None,
    manifest_bytes: bytes | None = None,
) -> dict[str, Any]:
    """Verify promotion-receipt.json against authenticated GitHub Actions promotion-run authority."""

    validate_promotion_receipt_structure(receipt)
    if expected_repository != TRUSTED_CI_REPOSITORY:
        raise ReleaseManifestError(
            f"untrusted promotion authority repository override: {expected_repository!r}"
        )
    expected_receipt_sha = _normalize_optional_sha256_hex(
        receipt_bytes_sha256, label="receipt_bytes_sha256"
    )
    if not isinstance(authority_bundle, Mapping):
        raise ReleaseManifestError("promotion authority bundle must be a JSON object")
    extra_top = sorted(set(authority_bundle.keys()) - _AUTHORITY_ALLOWED_TOP_KEYS)
    if extra_top:
        raise ReleaseManifestError(
            f"promotion authority contains unexpected keys: {', '.join(extra_top)}"
        )

    run = authority_bundle.get("run")
    if not isinstance(run, Mapping):
        raise ReleaseManifestError("promotion authority missing 'run' object")

    run_repo = run.get("repository")
    repo_from_run = (
        run_repo.get("full_name")
        if isinstance(run_repo, Mapping)
        else (run_repo if isinstance(run_repo, str) and run_repo else None)
    )
    if repo_from_run is None:
        raise ReleaseManifestError(
            "promotion authority run object missing authoritative repository identity"
        )
    repo_top = authority_bundle.get("repository")
    if repo_top is not None and repo_top != repo_from_run:
        raise ReleaseManifestError("promotion authority repository mismatch")
    repository = repo_from_run
    if repository != expected_repository:
        raise ReleaseManifestError(
            f"untrusted promotion authority repository: {repository!r}"
        )

    promo_run = receipt["promotion_run"]
    if run.get("path") != TRUSTED_PROMOTION_WORKFLOW_PATH:
        raise ReleaseManifestError(
            f"promotion authority workflow path must be {TRUSTED_PROMOTION_WORKFLOW_PATH!r}"
        )
    if run.get("event") != "workflow_dispatch":
        raise ReleaseManifestError(
            f"promotion authority event must be workflow_dispatch, got {run.get('event')!r}"
        )
    if run.get("head_branch") != "main":
        raise ReleaseManifestError(
            f"promotion authority dispatcher branch must be 'main', got {run.get('head_branch')!r}"
        )
    dispatcher_sha = validate_release_sha(str(run.get("head_sha", "")))
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        raise ReleaseManifestError(
            "promotion authority run must be completed with conclusion success"
        )
    if (
        not _is_strict_int(run.get("id"))
        or run.get("id") != promo_run["run_id"]
        or not _is_strict_int(run.get("run_attempt"))
        or run.get("run_attempt") != promo_run["run_attempt"]
    ):
        raise ReleaseManifestError(
            "promotion authority run_id/run_attempt does not match promotion receipt"
        )

    jobs = _extract_paginated_list(
        authority_bundle, list_key="jobs", total_key="jobs_total_count"
    )
    req_job_counts = {name: 0 for name in PROMOTION_REQUIRED_JOB_NAMES}
    promote_window: tuple[datetime, datetime] | None = None
    for idx, job in enumerate(jobs):
        name = job.get("name")
        if not isinstance(name, str) or not name:
            raise ReleaseManifestError(f"promotion authority job[{idx}] missing name")
        if (
            not _is_strict_int(job.get("run_id"))
            or job.get("run_id") != promo_run["run_id"]
            or not _is_strict_int(job.get("run_attempt"))
            or job.get("run_attempt") != promo_run["run_attempt"]
        ):
            raise ReleaseManifestError(
                f"promotion authority job {name!r} run_id/run_attempt mismatch"
            )
        if job.get("head_sha") != dispatcher_sha:
            raise ReleaseManifestError(
                f"promotion authority job {name!r} head_sha does not match dispatcher SHA"
            )
        if job.get("status") != "completed" or job.get("conclusion") != "success":
            raise ReleaseManifestError(
                f"promotion authority job {name!r} must be completed/success"
            )
        if name in req_job_counts:
            req_job_counts[name] += 1
            if req_job_counts[name] > 1:
                raise ReleaseManifestError(
                    f"duplicate promotion authority job {name!r}"
                )
            if name == "promote-images":
                started = _parse_iso_utc(
                    job.get("started_at"), label="promote-images started_at"
                )
                completed = _parse_iso_utc(
                    job.get("completed_at"), label="promote-images completed_at"
                )
                if started > completed:
                    raise ReleaseManifestError(
                        "promote-images started_at exceeds completed_at"
                    )
                promote_window = (started, completed)

    missing_jobs = [name for name, count in req_job_counts.items() if count != 1]
    if missing_jobs:
        raise ReleaseManifestError(
            f"promotion authority missing required jobs: {', '.join(missing_jobs)}"
        )
    if promote_window is None:
        raise ReleaseManifestError("promotion authority missing promote-images window")

    expected_art_name = (
        f"promotion-receipt-{receipt['promotion_target']}-{receipt['git_sha']}"
    )
    artifacts = _extract_paginated_list(
        authority_bundle, list_key="artifacts", total_key="artifacts_total_count"
    )
    matching = [a for a in artifacts if a.get("name") == expected_art_name]
    if len(matching) != 1:
        raise ReleaseManifestError(
            f"promotion authority expected 1 artifact {expected_art_name!r}, found {len(matching)}"
        )
    art = matching[0]
    art_id = art.get("id")
    if (
        not _is_strict_int(art_id)
        or art_id <= 0
        or art.get("expired") is not False
        or not _is_strict_int(art.get("size_in_bytes"))
        or art.get("size_in_bytes") <= 0
    ):
        raise ReleaseManifestError(
            "promotion authority receipt artifact metadata invalid"
        )
    art_digest = _require_sha256_digest(
        art.get("digest"), label="promotion authority artifact digest"
    )
    wf_run = art.get("workflow_run")
    if (
        not isinstance(wf_run, Mapping)
        or not _is_strict_int(wf_run.get("id"))
        or wf_run.get("id") != promo_run["run_id"]
        or wf_run.get("head_branch") != "main"
        or wf_run.get("head_sha") != dispatcher_sha
    ):
        raise ReleaseManifestError(
            "promotion authority artifact workflow_run binding mismatch"
        )
    art_created = _parse_iso_utc(
        art.get("created_at"), label="promotion authority artifact created_at"
    )
    p_start, p_end = promote_window
    if not (p_start <= art_created <= p_end):
        raise ReleaseManifestError(
            "promotion authority artifact created_at falls outside promote-images window"
        )

    auth_receipt_sha_raw = authority_bundle.get("receipt_sha256")
    if not isinstance(auth_receipt_sha_raw, str):
        raise ReleaseManifestError("promotion authority missing receipt_sha256")
    auth_receipt_sha = _normalize_optional_sha256_hex(
        auth_receipt_sha_raw, label="authority.receipt_sha256"
    )
    if auth_receipt_sha != expected_receipt_sha:
        raise ReleaseManifestError(
            f"promotion receipt sha256 mismatch against authority "
            f"(receipt {expected_receipt_sha} != authority {auth_receipt_sha})"
        )

    if promotion_artifact_zip_path is not None:
        zip_receipt_sha = _verify_promotion_artifact_zip(
            promotion_artifact_zip_path,
            expected_zip_digest=art_digest,
            expected_receipt_bytes=receipt_bytes,
            expected_manifest_bytes=manifest_bytes,
        )
        if zip_receipt_sha != expected_receipt_sha:
            raise ReleaseManifestError(
                "promotion artifact ZIP receipt sha256 diverges from authority receipt_sha256"
            )

    if receipt["promotion_target"] == "production":
        auth_acc = authority_bundle.get("production_acceptance_ref")
        if (
            not isinstance(auth_acc, str)
            or not auth_acc.strip()
            or auth_acc != receipt["production_acceptance_ref"]
        ):
            raise ReleaseManifestError(
                "promotion authority production_acceptance_ref missing or mismatched"
            )

    return {
        "repository": repository,
        "dispatcher_head_sha": dispatcher_sha,
        "promotion_run_id": int(promo_run["run_id"]),
        "promotion_run_attempt": int(promo_run["run_attempt"]),
        "artifact_id": art_id,
        "artifact_name": expected_art_name,
        "artifact_digest": art_digest,
        "receipt_sha256": expected_receipt_sha,
    }


def verify_release_bundle(
    *,
    purpose: Literal["candidate", "promotion", "deployment"],
    manifest_path: Path,
    bundle_dir: Path | None = None,
    repo_root: Path | None = None,
    expected_git_sha: str | None = None,
    ci_qualification: Mapping[str, Any] | None = None,
    expected_repository: str = TRUSTED_CI_REPOSITORY,
    promotion_receipt_path: Path | None = None,
    promotion_authority_path: Path | None = None,
    promotion_artifact_zip_path: Path | None = None,
    promotion_target: Literal["production", "rehearsal"] = "production",
    allow_placeholder_web_domains: bool = False,
    allow_unauthenticated_local_receipt: bool = False,
    runtime_web_urls: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Verify a release candidate or promoted release bundle according to its exact purpose."""

    if purpose not in {"candidate", "promotion", "deployment"}:
        raise ReleaseManifestError(f"unsupported verify purpose: {purpose!r}")
    if promotion_target not in {"production", "rehearsal"}:
        raise ReleaseManifestError(
            f"unsupported promotion_target: {promotion_target!r}"
        )

    manifest, manifest_bytes, manifest_sha256 = _load_release_manifest_with_bytes(
        manifest_path
    )
    git_sha = str(manifest["git_sha"])
    if expected_git_sha is not None:
        validated_expected = validate_release_sha(expected_git_sha)
        if git_sha != validated_expected:
            raise ReleaseManifestError(
                f"manifest git_sha ({git_sha}) does not match expected_git_sha ({validated_expected})"
            )

    if repo_root is None:
        raise ReleaseManifestError(
            f"--repo-root is required for verify --purpose {purpose}"
        )

    c1_summary = verify_capture_completion_capability(manifest, repo_root=repo_root)

    def _recompute_canonical_bundle(target_bundle_dir: Path) -> None:
        recomputed = generate_release_manifest(
            repo_root=repo_root,
            git_sha=git_sha,
            bundle_dir=target_bundle_dir,
            api_archive=str(manifest["images"]["api"]["archive_path"]),
            worker_archive=str(manifest["images"]["worker"]["archive_path"]),
            web_archive=str(manifest["images"]["web"]["archive_path"]),
            web_api_base_url=str(
                manifest["web_artifact"]["build_args"]["NEXT_PUBLIC_EGP_API_BASE_URL"]
            ),
            web_site_url=str(
                manifest["web_artifact"]["build_args"]["NEXT_PUBLIC_SITE_URL"]
            ),
        )
        if manifest_bytes != serialize_manifest(recomputed).encode("utf-8"):
            raise ReleaseManifestError(
                "loaded release-manifest.json bytes do not match canonical recomputation "
                "from checked-out repo and OCI archives"
            )

    source_ci_summary: dict[str, Any] | None = None
    receipt_obj: dict[str, Any] | None = None
    authority_summary: dict[str, Any] | None = None
    compose_env: dict[str, str] | None = None

    if purpose == "candidate":
        if bundle_dir is None:
            raise ReleaseManifestError(
                "verify --purpose candidate requires --bundle-dir"
            )
        _recompute_canonical_bundle(bundle_dir)
    elif purpose == "promotion":
        if bundle_dir is None:
            raise ReleaseManifestError(
                "verify --purpose promotion requires --bundle-dir"
            )
        if ci_qualification is None:
            raise ReleaseManifestError(
                "verify --purpose promotion requires CI qualification metadata"
            )
        source_ci_summary = verify_ci_qualification(
            ci_qualification,
            expected_git_sha=git_sha,
            expected_repository=expected_repository,
        )
        _recompute_canonical_bundle(bundle_dir)
        uses_placeholder = bool(manifest["web_artifact"]["uses_placeholder_domains"])
        if promotion_target == "production":
            if allow_placeholder_web_domains or uses_placeholder:
                raise ReleaseManifestError(
                    "placeholder web domains are forbidden for production promotion"
                )
        elif uses_placeholder and not allow_placeholder_web_domains:
            raise ReleaseManifestError(
                "rehearsal bundle uses placeholder web domains; pass --allow-placeholder-web-domains explicitly"
            )
    elif purpose == "deployment":
        if promotion_receipt_path is None:
            raise ReleaseManifestError(
                "verify --purpose deployment requires --promotion-receipt"
            )
        if promotion_target == "production":
            if allow_placeholder_web_domains:
                raise ReleaseManifestError(
                    "placeholder web domains are forbidden for production deployment"
                )
            if allow_unauthenticated_local_receipt:
                raise ReleaseManifestError(
                    "--allow-unauthenticated-local-receipt is forbidden for production deployment"
                )
            if promotion_authority_path is None:
                raise ReleaseManifestError(
                    "production deployment requires --promotion-authority"
                )
            if manifest["web_artifact"]["uses_placeholder_domains"]:
                raise ReleaseManifestError(
                    "production deployment forbids placeholder web domains"
                )
        else:
            if (
                promotion_authority_path is None
                and not allow_unauthenticated_local_receipt
            ):
                raise ReleaseManifestError(
                    "rehearsal deployment requires --promotion-authority or --allow-unauthenticated-local-receipt"
                )
            if (
                manifest["web_artifact"]["uses_placeholder_domains"]
                and not allow_placeholder_web_domains
            ):
                raise ReleaseManifestError(
                    "rehearsal deployment with placeholder web domains requires --allow-placeholder-web-domains"
                )

        receipt_obj, receipt_bytes, receipt_sha256 = _load_promotion_receipt_with_bytes(
            promotion_receipt_path,
            manifest=manifest,
            manifest_sha256=manifest_sha256,
            expected_promotion_target=promotion_target,
        )
        if promotion_authority_path is not None:
            auth_raw, _ = _read_regular_file_bytes(
                promotion_authority_path,
                label="promotion authority",
                max_bytes=MAX_OCI_JSON_BYTES,
            )
            auth_doc = _loads_strict_json(
                auth_raw, source=str(promotion_authority_path)
            )
            if not isinstance(auth_doc, dict):
                raise ReleaseManifestError(
                    "promotion authority root must be JSON object"
                )
            authority_summary = verify_promotion_authority(
                receipt_obj,
                receipt_bytes_sha256=receipt_sha256,
                authority_bundle=auth_doc,
                expected_repository=expected_repository,
                promotion_artifact_zip_path=promotion_artifact_zip_path,
                receipt_bytes=receipt_bytes,
                manifest_bytes=manifest_bytes,
            )

        # Full repo-identity recomputation (B14)
        if collect_openapi_identity(repo_root) != dict(manifest["openapi"]):
            raise ReleaseManifestError(
                "manifest openapi section diverges from checked-out repository"
            )
        if collect_db_security_policy_identity(repo_root) != dict(
            manifest["db_security_policy"]
        ):
            raise ReleaseManifestError(
                "manifest db_security_policy section diverges from checked-out repository"
            )
        if _collect_web_input_files(repo_root) != dict(
            manifest["web_artifact"]["files"]
        ):
            raise ReleaseManifestError(
                "manifest web_artifact.files diverges from checked-out repository"
            )
        if bundle_dir is not None:
            _recompute_canonical_bundle(bundle_dir)

        if runtime_web_urls is not None:
            expected_build_args = manifest["web_artifact"]["build_args"]
            for env_key in ("NEXT_PUBLIC_EGP_API_BASE_URL", "NEXT_PUBLIC_SITE_URL"):
                raw_runtime = runtime_web_urls.get(env_key, "")
                norm_runtime = validate_public_web_url(
                    raw_runtime, field_name=env_key, allow_loopback=False
                )
                if norm_runtime != expected_build_args[env_key]:
                    raise ReleaseManifestError(
                        f"runtime {env_key} ({norm_runtime}) does not match promoted web "
                        f"artifact build_args ({expected_build_args[env_key]})"
                    )

        compose_env = {
            "PROMOTED_GIT_SHA": git_sha,
            "PROMOTED_API_IMAGE": str(receipt_obj["images"]["api"]["image_ref"]),
            "PROMOTED_WORKER_IMAGE": str(receipt_obj["images"]["worker"]["image_ref"]),
            "PROMOTED_WEB_IMAGE": str(receipt_obj["images"]["web"]["image_ref"]),
        }

    return {
        "purpose": purpose,
        "git_sha": git_sha,
        "manifest_sha256": manifest_sha256,
        "manifest": manifest,
        "source_ci": source_ci_summary,
        "promotion_receipt": receipt_obj,
        "promotion_authority": authority_summary,
        "capture_completion": c1_summary,
        "compose_env": compose_env,
    }


def _run_skopeo(
    args: list[str],
    *,
    skopeo_bin: str,
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            [skopeo_bin, *args],
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise ReleaseManifestError(
            f"failed invoking skopeo ({skopeo_bin}): {exc}"
        ) from exc


_SKOPEO_NOT_FOUND_MARKERS: tuple[str, ...] = (
    "manifest unknown",
    "manifest_unknown",
    "name unknown",
    "name_unknown",
)
_SKOPEO_INDETERMINATE_ERROR_MARKERS: tuple[str, ...] = (
    "bearer token",
    "unauthorized",
    "denied",
    "forbidden",
    "timeout",
    "timed out",
    "too many requests",
    "connection refused",
    "no such host",
    "certificate",
)
_SKOPEO_INDETERMINATE_ERROR_RE = re.compile(
    r"(?<![:\w-])(?:401|403|429|500|502|503|504)\b|\b(?:eof|tls)\b"
)


def _strip_ref_from_skopeo_stderr(stderr_lower: str, ref: str) -> str:
    """Remove image reference tokens so SHA hex digits or :5000 ports never trigger error markers."""

    ref_lower = ref.lower()
    ref_no_scheme = ref_lower.removeprefix("docker://")
    cleaned = stderr_lower.replace(ref_lower, "").replace(ref_no_scheme, "")
    if "@" in ref_no_scheme:
        repo_part, digest_part = ref_no_scheme.split("@", 1)
        if repo_part:
            cleaned = cleaned.replace(repo_part, "")
        if digest_part:
            cleaned = cleaned.replace(digest_part, "")
    elif ":" in ref_no_scheme:
        repo_part, tag_part = ref_no_scheme.rsplit(":", 1)
        if "/" in repo_part:
            cleaned = cleaned.replace(repo_part, "")
            if tag_part.startswith(("sha-", "stage-")):
                cleaned = cleaned.replace(tag_part, "")
    return cleaned


def _inspect_remote_raw_manifest(
    *,
    skopeo_bin: str,
    ref: str,
    tls_verify: bool,
    creds: str | None,
    allow_not_found: bool = False,
) -> tuple[str, dict[str, Any]] | None:
    cmd = ["inspect", "--raw"]
    if not tls_verify:
        cmd.append("--tls-verify=false")
    if creds is not None:
        cmd.extend(["--creds", creds])
    cmd.append(ref)
    proc = _run_skopeo(cmd, skopeo_bin=skopeo_bin)
    if proc.returncode != 0:
        stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
        stderr_sanitized = _strip_ref_from_skopeo_stderr(stderr_text.lower(), ref)
        has_not_found = any(
            marker in stderr_sanitized for marker in _SKOPEO_NOT_FOUND_MARKERS
        )
        has_indeterminate = any(
            marker in stderr_sanitized for marker in _SKOPEO_INDETERMINATE_ERROR_MARKERS
        ) or bool(_SKOPEO_INDETERMINATE_ERROR_RE.search(stderr_sanitized))
        is_definitive_not_found = (
            allow_not_found and has_not_found and not has_indeterminate
        )
        if is_definitive_not_found:
            return None
        raise ReleaseManifestError(
            f"skopeo inspect --raw failed for {ref}: {stderr_text or f'exit {proc.returncode}'}"
        )
    raw = proc.stdout
    digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    doc = _loads_strict_json(raw, source=f"skopeo inspect --raw {ref}")
    if not isinstance(doc, dict):
        raise ReleaseManifestError(
            f"remote raw manifest for {ref} is not a JSON object"
        )
    return digest, doc


def _assert_remote_manifest_matches(
    *,
    ref: str,
    actual_digest: str,
    raw_doc: Mapping[str, Any],
    expected_img: Mapping[str, Any],
) -> None:
    if actual_digest != expected_img["manifest_digest"]:
        raise ReleaseManifestError(
            f"remote raw manifest digest mismatch for {ref}: "
            f"expected {expected_img['manifest_digest']}, got {actual_digest}"
        )
    media_type = raw_doc.get("mediaType")
    if media_type != expected_img["media_type"]:
        raise ReleaseManifestError(
            f"remote manifest mediaType mismatch for {ref}: "
            f"expected {expected_img['media_type']!r}, got {media_type!r}"
        )
    config = raw_doc.get("config")
    if (
        not isinstance(config, Mapping)
        or config.get("digest") != expected_img["config_digest"]
    ):
        raise ReleaseManifestError(f"remote manifest config.digest mismatch for {ref}")
    layers = raw_doc.get("layers")
    if not isinstance(layers, list):
        raise ReleaseManifestError(f"remote manifest missing layers list for {ref}")
    actual_layers = [
        layer.get("digest") if isinstance(layer, Mapping) else None for layer in layers
    ]
    if actual_layers != list(expected_img["layer_digests"]):
        raise ReleaseManifestError(f"remote manifest layer_digests mismatch for {ref}")


def _write_json_atomic(payload: Mapping[str, Any], output_path: Path) -> None:
    rendered = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(rendered)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, output_path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def promote_release_bundle(
    *,
    manifest_path: Path,
    bundle_dir: Path,
    repo_root: Path,
    ci_qualification: Mapping[str, Any],
    output_receipt_path: Path,
    promotion_target: Literal["production", "rehearsal"] = "rehearsal",
    registry: str = TRUSTED_PRODUCTION_REGISTRY,
    repository_prefix: str | None = None,
    expected_git_sha: str | None = None,
    expected_repository: str = TRUSTED_CI_REPOSITORY,
    allow_placeholder_web_domains: bool = False,
    production_promotion_enabled: bool = False,
    acceptance_ref: str | None = None,
    promotion_run: Mapping[str, Any],
    skopeo_bin: str = "skopeo",
    dest_tls_verify: bool = True,
    dest_creds: str | None = None,
) -> dict[str, Any]:
    """Verify full qualification and promote all 3 OCI archives with exact digest preservation."""

    if promotion_target not in {"production", "rehearsal"}:
        raise ReleaseManifestError(
            f"unsupported promotion_target: {promotion_target!r}"
        )
    if expected_repository != TRUSTED_CI_REPOSITORY:
        raise ReleaseManifestError(
            f"untrusted promotion repository override: {expected_repository!r}"
        )

    resolved_prefix = (
        repository_prefix
        if repository_prefix is not None
        else (
            TRUSTED_PRODUCTION_REPO_PREFIX
            if promotion_target == "production"
            else REHEARSAL_REPO_PREFIX
        )
    )
    _validate_repository_prefix(
        promotion_target=promotion_target,
        registry=registry,
        repository_prefix=resolved_prefix,
    )

    if promotion_target == "production":
        if not production_promotion_enabled:
            raise ReleaseManifestError(
                "production image promotion is disabled; set EGP_PRODUCTION_IMAGE_PROMOTION_ENABLED=true"
            )
        if not isinstance(acceptance_ref, str) or not acceptance_ref.strip():
            raise ReleaseManifestError(
                "production promotion requires non-empty acceptance_ref"
            )
        if not dest_tls_verify:
            raise ReleaseManifestError(
                "production promotion requires dest_tls_verify=True"
            )
        if allow_placeholder_web_domains:
            raise ReleaseManifestError(
                "production promotion forbids placeholder web domains"
            )

    if not isinstance(promotion_run, Mapping):
        raise ReleaseManifestError("promotion_run metadata must be an object")
    _require_exact_keys(
        promotion_run, _RECEIPT_PROMOTION_RUN_KEYS, label="promotion_run"
    )
    expected_env = (
        "production-image-promotion"
        if promotion_target == "production"
        else "rehearsal-image-promotion"
    )
    if (
        promotion_run["repository"] != expected_repository
        or promotion_run["workflow_path"] != TRUSTED_PROMOTION_WORKFLOW_PATH
        or promotion_run["ref"] != "refs/heads/main"
        or not _is_strict_int(promotion_run["run_id"])
        or promotion_run["run_id"] <= 0
        or not _is_strict_int(promotion_run["run_attempt"])
        or promotion_run["run_attempt"] <= 0
        or promotion_run["environment"] != expected_env
    ):
        raise ReleaseManifestError("promotion_run metadata failed authority validation")

    # Full verification BEFORE any skopeo invocation (0 skopeo calls on failure)
    verified = verify_release_bundle(
        purpose="promotion",
        manifest_path=manifest_path,
        bundle_dir=bundle_dir,
        repo_root=repo_root,
        expected_git_sha=expected_git_sha,
        ci_qualification=ci_qualification,
        expected_repository=expected_repository,
        promotion_target=promotion_target,
        allow_placeholder_web_domains=allow_placeholder_web_domains,
    )
    manifest = verified["manifest"]
    manifest_sha256 = str(verified["manifest_sha256"])
    source_ci = verified["source_ci"]
    assert isinstance(source_ci, dict)
    git_sha = str(manifest["git_sha"])

    stage_tag = (
        f"stage-{git_sha[:12]}-r{source_ci['run_id']}"
        f"-a{source_ci['run_attempt']}-art{source_ci['artifact_id']}"
    )
    immutable_tag = f"sha-{git_sha}"

    with tempfile.TemporaryDirectory(prefix="egp-promote-") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)

        # Stage 1: Copy all 3 OCI archives to attempt-scoped staging tags and raw-verify
        for key in IMAGE_KEYS:
            img = manifest["images"][key]
            target_repo = f"{resolved_prefix}-{key}"
            resolved_archive, _ = _check_archive_within_bundle(
                Path(str(img["archive_path"])), bundle_dir
            )
            digest_file = tmp_dir / f"{key}.stage.digest"
            stage_ref = f"docker://{target_repo}:{stage_tag}"
            copy_cmd = [
                "--override-os",
                "linux",
                "--override-arch",
                "amd64",
                "copy",
                "--preserve-digests",
                "--digestfile",
                str(digest_file),
            ]
            if not dest_tls_verify:
                copy_cmd.append("--dest-tls-verify=false")
            if dest_creds is not None:
                copy_cmd.extend(["--dest-creds", dest_creds])
            copy_cmd.extend([f"oci-archive:{resolved_archive}", stage_ref])

            proc = _run_skopeo(copy_cmd, skopeo_bin=skopeo_bin)
            if proc.returncode != 0:
                stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
                raise ReleaseManifestError(
                    f"skopeo staging copy failed for {key}: {stderr_text}"
                )
            if not digest_file.is_file():
                raise ReleaseManifestError(
                    f"skopeo did not write digestfile for staged {key}"
                )
            pushed_digest = digest_file.read_text(encoding="utf-8").strip()
            if pushed_digest != img["manifest_digest"]:
                raise ReleaseManifestError(
                    f"staged {key} digest mismatch: expected {img['manifest_digest']}, got {pushed_digest!r}"
                )

            # Raw inspect by immutable digest AND by stage tag
            for verify_ref in (
                f"docker://{target_repo}@{img['manifest_digest']}",
                stage_ref,
            ):
                inspected = _inspect_remote_raw_manifest(
                    skopeo_bin=skopeo_bin,
                    ref=verify_ref,
                    tls_verify=dest_tls_verify,
                    creds=dest_creds,
                )
                if inspected is None:
                    raise ReleaseManifestError(
                        f"skopeo inspect --raw failed for staged {verify_ref}"
                    )
                _assert_remote_manifest_matches(
                    ref=verify_ref,
                    actual_digest=inspected[0],
                    raw_doc=inspected[1],
                    expected_img=img,
                )

        # Stage 2: Check existing immutable sha-<sha> tags for conflicts BEFORE publishing any
        existing_identical: dict[str, bool] = {}
        for key in IMAGE_KEYS:
            img = manifest["images"][key]
            target_repo = f"{resolved_prefix}-{key}"
            immutable_ref = f"docker://{target_repo}:{immutable_tag}"
            existing = _inspect_remote_raw_manifest(
                skopeo_bin=skopeo_bin,
                ref=immutable_ref,
                tls_verify=dest_tls_verify,
                creds=dest_creds,
                allow_not_found=True,
            )
            if existing is not None:
                try:
                    _assert_remote_manifest_matches(
                        ref=immutable_ref,
                        actual_digest=existing[0],
                        raw_doc=existing[1],
                        expected_img=img,
                    )
                except ReleaseManifestError as exc:
                    raise ReleaseManifestError(
                        f"conflicting existing immutable tag {immutable_ref}: {exc}"
                    ) from exc
                existing_identical[key] = True
            else:
                existing_identical[key] = False

        # Stage 3: Promote immutable sha-<sha> tags from verified staged digests
        for key in IMAGE_KEYS:
            if existing_identical[key]:
                continue
            img = manifest["images"][key]
            target_repo = f"{resolved_prefix}-{key}"
            src_digest_ref = f"docker://{target_repo}@{img['manifest_digest']}"
            immutable_ref = f"docker://{target_repo}:{immutable_tag}"
            digest_file = tmp_dir / f"{key}.immutable.digest"
            copy_cmd = [
                "copy",
                "--preserve-digests",
                "--digestfile",
                str(digest_file),
            ]
            if not dest_tls_verify:
                copy_cmd.extend(["--src-tls-verify=false", "--dest-tls-verify=false"])
            if dest_creds is not None:
                copy_cmd.extend(["--src-creds", dest_creds, "--dest-creds", dest_creds])
            copy_cmd.extend([src_digest_ref, immutable_ref])

            proc = _run_skopeo(copy_cmd, skopeo_bin=skopeo_bin)
            if proc.returncode != 0:
                stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
                raise ReleaseManifestError(
                    f"skopeo immutable tag promotion failed for {key}: {stderr_text}"
                )
            if not digest_file.is_file():
                raise ReleaseManifestError(
                    f"skopeo did not write digestfile for immutable {immutable_ref}"
                )
            pushed_digest = digest_file.read_text(encoding="utf-8").strip()
            if pushed_digest != img["manifest_digest"]:
                raise ReleaseManifestError(
                    f"immutable tag {immutable_ref} digest mismatch: "
                    f"expected {img['manifest_digest']}, got {pushed_digest!r}"
                )
            inspected = _inspect_remote_raw_manifest(
                skopeo_bin=skopeo_bin,
                ref=immutable_ref,
                tls_verify=dest_tls_verify,
                creds=dest_creds,
            )
            if inspected is None:
                raise ReleaseManifestError(
                    f"skopeo inspect --raw failed for promoted {immutable_ref}"
                )
            _assert_remote_manifest_matches(
                ref=immutable_ref,
                actual_digest=inspected[0],
                raw_doc=inspected[1],
                expected_img=img,
            )

    images_out: dict[str, dict[str, Any]] = {}
    for key in IMAGE_KEYS:
        img = manifest["images"][key]
        target_repo = f"{resolved_prefix}-{key}"
        images_out[key] = {
            "repository": target_repo,
            "tag": immutable_tag,
            "image_ref": f"{target_repo}@{img['manifest_digest']}",
            "manifest_digest": str(img["manifest_digest"]),
            "config_digest": str(img["config_digest"]),
            "media_type": str(img["media_type"]),
            "archive_path": str(img["archive_path"]),
            "archive_sha256": str(img["archive_sha256"]),
            "layer_digests": list(img["layer_digests"]),
        }

    roles_out: dict[str, dict[str, Any]] = {}
    for role_name, key in ROLE_TO_IMAGE_KEY.items():
        r_img = images_out[key]
        roles_out[role_name] = {
            "image_key": key,
            "image_ref": r_img["image_ref"],
            "manifest_digest": r_img["manifest_digest"],
            "config_digest": r_img["config_digest"],
        }

    receipt: dict[str, Any] = {
        "schema_type": PROMOTION_RECEIPT_SCHEMA_TYPE,
        "schema_version": PROMOTION_RECEIPT_SCHEMA_VERSION,
        "promotion_target": promotion_target,
        "git_sha": git_sha,
        "manifest_sha256": manifest_sha256,
        "candidate_bundle_name": str(manifest["candidate_bundle_name"]),
        "registry": registry,
        "repository_prefix": resolved_prefix,
        "uses_placeholder_web_domains": bool(
            manifest["web_artifact"]["uses_placeholder_domains"]
        ),
        "production_acceptance_ref": (
            acceptance_ref.strip()
            if isinstance(acceptance_ref, str) and acceptance_ref.strip()
            else None
        ),
        "source_ci": source_ci,
        "promotion_run": dict(promotion_run),
        "images": images_out,
        "roles": roles_out,
        "capture_completion": verified["capture_completion"],
    }
    validate_promotion_receipt_structure(
        receipt,
        manifest=manifest,
        manifest_sha256=manifest_sha256,
        expected_promotion_target=promotion_target,
    )
    _write_json_atomic(receipt, output_receipt_path)
    return receipt


def serialize_manifest(manifest: Mapping[str, Any]) -> str:
    """Serialize a release manifest into deterministic canonical JSON."""

    validate_release_manifest_structure(manifest)
    return json.dumps(manifest, indent=2, sort_keys=True) + "\n"


def write_manifest_atomic(manifest: Mapping[str, Any], output_path: Path) -> None:
    """Write canonical release-manifest.json atomically via same-directory temp file."""

    rendered = serialize_manifest(manifest)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(rendered)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, output_path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _load_ci_qualification_from_args(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "ci_qualification_json", None) is not None:
        path = Path(args.ci_qualification_json)
        raw, _ = _read_regular_file_bytes(path, label="--ci-qualification-json")
        parsed = _loads_strict_json(raw, source=str(path))
        if not isinstance(parsed, dict):
            raise ReleaseManifestError("CI qualification JSON root must be an object")
        return parsed

    run_path = getattr(args, "run_json", None)
    jobs_path = getattr(args, "jobs_json", None)
    artifacts_path = getattr(args, "artifacts_json", None)
    if run_path is None or jobs_path is None or artifacts_path is None:
        raise ReleaseManifestError(
            "provide either --ci-qualification-json or all of --run-json, --jobs-json, --artifacts-json"
        )
    run_raw, _ = _read_regular_file_bytes(
        Path(run_path), label="--run-json", max_bytes=MAX_OCI_JSON_BYTES
    )
    run_doc = _loads_strict_json(run_raw, source=str(run_path))
    if not isinstance(run_doc, dict):
        raise ReleaseManifestError("--run-json must contain a JSON object")
    jobs_raw, _ = _read_regular_file_bytes(Path(jobs_path), label="--jobs-json")
    artifacts_raw, _ = _read_regular_file_bytes(
        Path(artifacts_path), label="--artifacts-json"
    )
    jobs = parse_paginated_github_api_json(jobs_raw, list_key="jobs")
    artifacts = parse_paginated_github_api_json(artifacts_raw, list_key="artifacts")
    return {
        "run": run_doc,
        "jobs": jobs,
        "jobs_total_count": len(jobs),
        "artifacts": artifacts,
        "artifacts_total_count": len(artifacts),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    gen = subparsers.add_parser(
        "generate",
        help="Inspect OCI archives and generate deterministic release-manifest.json.",
    )
    gen.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    gen.add_argument("--git-sha", required=True)
    gen.add_argument("--bundle-dir", type=Path, required=True)
    gen.add_argument("--api-archive", required=True)
    gen.add_argument("--worker-archive", required=True)
    gen.add_argument("--web-archive", required=True)
    gen.add_argument("--expected-api-image-id", default=None)
    gen.add_argument("--expected-worker-image-id", default=None)
    gen.add_argument("--expected-web-image-id", default=None)
    gen.add_argument("--web-api-base-url", required=True)
    gen.add_argument("--web-site-url", required=True)
    gen.add_argument("--output", type=Path, required=True)

    vq = subparsers.add_parser(
        "verify-qualification",
        help="Verify attempt-bound 7-job CI qualification and candidate artifact provenance.",
    )
    vq.add_argument("--expected-git-sha", required=True)
    vq.add_argument("--expected-repository", default=TRUSTED_CI_REPOSITORY)
    vq.add_argument("--ci-qualification-json", type=Path, default=None)
    vq.add_argument("--run-json", type=Path, default=None)
    vq.add_argument("--jobs-json", type=Path, default=None)
    vq.add_argument("--artifacts-json", type=Path, default=None)
    vq.add_argument("--output", type=Path, default=None)
    vq.add_argument("--print-artifact-id", action="store_true")
    vq.add_argument("--print-artifact-digest", action="store_true")

    eb = subparsers.add_parser(
        "extract-bundle",
        help="Safely verify and extract the 4-file candidate bundle ZIP into a 0o700 dir.",
    )
    eb.add_argument("--zip", dest="zip_path", type=Path, required=True)
    eb.add_argument("--dest-dir", type=Path, required=True)
    eb.add_argument("--expected-zip-sha256", default=None)

    ver = subparsers.add_parser(
        "verify",
        help="Verify candidate, promotion, or deployment release bundle.",
    )
    ver.add_argument(
        "--purpose",
        choices=("candidate", "promotion", "deployment"),
        required=True,
    )
    ver.add_argument("--manifest", type=Path, required=True)
    ver.add_argument("--bundle-dir", type=Path, default=None)
    ver.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    ver.add_argument("--expected-git-sha", default=None)
    ver.add_argument("--expected-repository", default=TRUSTED_CI_REPOSITORY)
    ver.add_argument("--ci-qualification-json", type=Path, default=None)
    ver.add_argument("--run-json", type=Path, default=None)
    ver.add_argument("--jobs-json", type=Path, default=None)
    ver.add_argument("--artifacts-json", type=Path, default=None)
    ver.add_argument("--promotion-receipt", type=Path, default=None)
    ver.add_argument("--promotion-authority", type=Path, default=None)
    ver.add_argument("--promotion-artifact-zip", type=Path, default=None)
    ver.add_argument(
        "--promotion-target",
        choices=("production", "rehearsal"),
        default="production",
    )
    ver.add_argument("--allow-placeholder-web-domains", action="store_true")
    ver.add_argument("--allow-unauthenticated-local-receipt", action="store_true")
    ver.add_argument("--runtime-web-api-base-url", default=None)
    ver.add_argument("--runtime-web-site-url", default=None)
    ver.add_argument("--emit-compose-env", action="store_true")

    prom = subparsers.add_parser(
        "promote",
        help="Verify and digest-preserving promote all 3 candidate images via skopeo.",
    )
    prom.add_argument("--manifest", type=Path, required=True)
    prom.add_argument("--bundle-dir", type=Path, required=True)
    prom.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    prom.add_argument("--expected-git-sha", required=True)
    prom.add_argument("--expected-repository", default=TRUSTED_CI_REPOSITORY)
    prom.add_argument("--ci-qualification-json", type=Path, default=None)
    prom.add_argument("--run-json", type=Path, default=None)
    prom.add_argument("--jobs-json", type=Path, default=None)
    prom.add_argument("--artifacts-json", type=Path, default=None)
    prom.add_argument(
        "--promotion-target",
        choices=("production", "rehearsal"),
        default="rehearsal",
    )
    prom.add_argument("--registry", default=TRUSTED_PRODUCTION_REGISTRY)
    prom.add_argument("--repository-prefix", default=None)
    prom.add_argument("--allow-placeholder-web-domains", action="store_true")
    prom.add_argument("--production-promotion-enabled", action="store_true")
    prom.add_argument("--acceptance-ref", default=None)
    prom.add_argument("--promotion-run-id", type=int, required=True)
    prom.add_argument("--promotion-run-attempt", type=int, required=True)
    prom.add_argument("--promotion-ref", required=True)
    prom.add_argument("--promotion-environment", required=True)
    prom.add_argument("--skopeo-bin", default="skopeo")
    prom.add_argument("--no-dest-tls-verify", action="store_true")
    prom.add_argument("--output-receipt", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for release manifest generation, verification, and promotion."""

    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "generate":
            expected_ids: dict[str, str] = {}
            if args.expected_api_image_id is not None:
                expected_ids["api"] = args.expected_api_image_id
            if args.expected_worker_image_id is not None:
                expected_ids["worker"] = args.expected_worker_image_id
            if args.expected_web_image_id is not None:
                expected_ids["web"] = args.expected_web_image_id

            manifest = generate_release_manifest(
                repo_root=args.repo_root,
                git_sha=args.git_sha,
                bundle_dir=args.bundle_dir,
                api_archive=args.api_archive,
                worker_archive=args.worker_archive,
                web_archive=args.web_archive,
                web_api_base_url=args.web_api_base_url,
                web_site_url=args.web_site_url,
                expected_image_ids=expected_ids or None,
            )
            write_manifest_atomic(manifest, args.output)
            print(f"wrote release manifest for {manifest['git_sha']} -> {args.output}")
            return 0

        if args.command == "verify-qualification":
            qual_payload = _load_ci_qualification_from_args(args)
            summary = verify_ci_qualification(
                qual_payload,
                expected_git_sha=args.expected_git_sha,
                expected_repository=args.expected_repository,
            )
            if args.output is not None:
                _write_json_atomic(summary, args.output)
            if args.print_artifact_id:
                print(summary["artifact_id"])
            elif args.print_artifact_digest:
                print(summary["artifact_digest"] or "")
            else:
                print(
                    f"verified CI qualification for {summary['head_sha']} "
                    f"(run={summary['run_id']} attempt={summary['run_attempt']})"
                )
            return 0

        if args.command == "extract-bundle":
            extracted = extract_candidate_bundle_zip(
                args.zip_path,
                args.dest_dir,
                expected_zip_sha256=args.expected_zip_sha256,
            )
            print(f"extracted candidate bundle -> {extracted}")
            return 0

        if args.command == "verify":
            if args.emit_compose_env and args.purpose != "deployment":
                raise ReleaseManifestError(
                    "--emit-compose-env is only permitted with --purpose deployment"
                )
            ci_qual = (
                _load_ci_qualification_from_args(args)
                if args.purpose == "promotion"
                else None
            )
            runtime_web_urls: dict[str, str] | None = None
            if (
                args.runtime_web_api_base_url is not None
                or args.runtime_web_site_url is not None
            ):
                runtime_web_urls = {
                    "NEXT_PUBLIC_EGP_API_BASE_URL": args.runtime_web_api_base_url or "",
                    "NEXT_PUBLIC_SITE_URL": args.runtime_web_site_url or "",
                }
            result = verify_release_bundle(
                purpose=args.purpose,
                manifest_path=args.manifest,
                bundle_dir=args.bundle_dir,
                repo_root=args.repo_root,
                expected_git_sha=args.expected_git_sha,
                ci_qualification=ci_qual,
                expected_repository=args.expected_repository,
                promotion_receipt_path=args.promotion_receipt,
                promotion_authority_path=args.promotion_authority,
                promotion_artifact_zip_path=args.promotion_artifact_zip,
                promotion_target=args.promotion_target,
                allow_placeholder_web_domains=args.allow_placeholder_web_domains,
                allow_unauthenticated_local_receipt=args.allow_unauthenticated_local_receipt,
                runtime_web_urls=runtime_web_urls,
            )
            if args.emit_compose_env:
                compose_env = result["compose_env"]
                assert isinstance(compose_env, dict)
                for env_key in (
                    "PROMOTED_GIT_SHA",
                    "PROMOTED_API_IMAGE",
                    "PROMOTED_WORKER_IMAGE",
                    "PROMOTED_WEB_IMAGE",
                ):
                    print(f"{env_key}={compose_env[env_key]}")
            else:
                print(f"verified {args.purpose} release bundle for {result['git_sha']}")
            return 0

        if args.command == "promote":
            ci_qual = _load_ci_qualification_from_args(args)
            promotion_run = {
                "repository": args.expected_repository,
                "workflow_path": TRUSTED_PROMOTION_WORKFLOW_PATH,
                "ref": args.promotion_ref,
                "run_id": args.promotion_run_id,
                "run_attempt": args.promotion_run_attempt,
                "environment": args.promotion_environment,
            }
            receipt = promote_release_bundle(
                manifest_path=args.manifest,
                bundle_dir=args.bundle_dir,
                repo_root=args.repo_root,
                ci_qualification=ci_qual,
                output_receipt_path=args.output_receipt,
                promotion_target=args.promotion_target,
                registry=args.registry,
                repository_prefix=args.repository_prefix,
                expected_git_sha=args.expected_git_sha,
                expected_repository=args.expected_repository,
                allow_placeholder_web_domains=args.allow_placeholder_web_domains,
                production_promotion_enabled=args.production_promotion_enabled,
                acceptance_ref=args.acceptance_ref,
                promotion_run=promotion_run,
                skopeo_bin=args.skopeo_bin,
                dest_tls_verify=not args.no_dest_tls_verify,
            )
            print(
                f"promoted {receipt['promotion_target']} images for {receipt['git_sha']} "
                f"-> {args.output_receipt}"
            )
            return 0

        raise ReleaseManifestError(f"unsupported command: {args.command!r}")
    except ReleaseManifestError as exc:
        print(f"release manifest error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
