#!/usr/bin/env python3
"""Build-once OCI candidate inspector and deterministic release manifest generator."""

from __future__ import annotations

import argparse
import ast
from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import sys
import tarfile
import tempfile
from typing import Any, Literal
import unicodedata
from urllib.parse import urlsplit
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
        )
    except ReleaseManifestError:
        raise
    except json.JSONDecodeError as exc:
        raise ReleaseManifestError(f"{source}: malformed JSON: {exc}") from exc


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
    if decoded.lower() != decoded:
        raise ReleaseManifestError(
            f"{field_name} contains non-lowercase punycode label {label!r}"
        )
    if unicodedata.category(decoded[0]).startswith("M"):
        raise ReleaseManifestError(
            f"{field_name} punycode label starts with combining mark {label!r}"
        )
    for ch in decoded:
        if unicodedata.category(ch)[0] in {"C", "Z"} or ch in {
            ".",
            "/",
            "\\",
            "@",
            ":",
            "%",
            "?",
            "#",
        }:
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


def validate_release_manifest_structure(manifest: Mapping[str, Any]) -> None:
    """Strictly validate all structural and cross-section invariants of a release manifest."""

    if not isinstance(manifest, Mapping):
        raise ReleaseManifestError("release manifest must be a JSON object")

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
    if not isinstance(web_labels, Mapping) or (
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


def load_release_manifest_json(path: Path) -> dict[str, Any]:
    """Load and structurally validate a release-manifest.json file with strict JSON parsing."""

    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ReleaseManifestError(f"unable to read manifest {path}: {exc}") from exc
    parsed = _loads_strict_json(raw, source=str(path))
    if not isinstance(parsed, dict):
        raise ReleaseManifestError(
            f"{path}: release manifest root must be a JSON object"
        )
    validate_release_manifest_structure(parsed)
    return parsed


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
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for release manifest generation."""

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
        raise ReleaseManifestError(f"unsupported command: {args.command!r}")
    except ReleaseManifestError as exc:
        print(f"release manifest error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
