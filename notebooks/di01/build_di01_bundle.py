#!/usr/bin/env python3
"""DI-01 (COL-01): Sanitized Historical Procurement Evaluation Dataset Builder.

Offline, read-only sidecar pipeline that ingests approved local historical exports:
- ``crawl_report.json`` (or JSONL)
- sanitized ``procurement_index.xlsx`` / ``project_list.xlsx``
- downloaded ZIP/PDF archive folders

and emits a deterministic, sanitized evaluation bundle:
- ``di01_bundle.jsonl``
- ``di01_summary.md``

Custody & Non-Conflict Guarantees:
- Zero live crawling, zero network calls, zero database access.
- Never modifies or moves input files.
- Reuses ``packages/crawler-core``, ``packages/document-classifier``, and
  ``packages/shared-types`` read-only via import.
- Enforces bounded archive recursion (depth, member count, expanded bytes,
  compression ratio) and a fail-closed sanitization gate before writing output.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any, Final
from urllib.parse import urlparse
import zipfile
import zlib


def _bootstrap_repo_packages() -> None:
    """Ensure monorepo shared packages are importable even outside `.venv`."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        packages_dir = parent / "packages"
        if packages_dir.is_dir():
            for pkg in ("shared-types", "crawler-core", "document-classifier"):
                src_dir = packages_dir / pkg / "src"
                if src_dir.is_dir():
                    src_str = str(src_dir)
                    if src_str not in sys.path:
                        sys.path.insert(0, src_str)
            break


_bootstrap_repo_packages()

from egp_crawler_core.canonical_id import (  # noqa: E402
    build_project_aliases,
    generate_canonical_fingerprint,
    generate_canonical_id,
)
from egp_crawler_core.document_hasher import hash_file  # noqa: E402
from egp_crawler_core.download_observation import sanitize_url_for_log  # noqa: E402
from egp_crawler_core.invitation_rules import (  # noqa: E402
    is_discoverable_stage_status,
    is_invitation_stage_status,
    is_preliminary_pricing_status,
)
from egp_document_classifier.artifact_validation import (  # noqa: E402
    ArtifactValidationError,
    ArtifactValidationPolicy,
    validate_artifact,
)
from egp_document_classifier.classifier import (  # noqa: E402
    classify_document_details,
    derive_artifact_bucket,
)
from egp_shared_types.enums import (  # noqa: E402
    ArtifactBucket,
    DocumentPhase,
    DocumentType,
)

SCHEMA_VERSION: Final[str] = "di01.v1"
TOOL_VERSION: Final[str] = "0.1.0"

# Mirrors configured exclusions in apps/worker/src/egp_worker/browser_discovery.py
# and egp_crawler.py (kept read-only here without importing Playwright/worker runtime).
DEFAULT_EXCLUSION_RULES: Final[tuple[str, ...]] = (
    "ทางหลวง",
    "วิธีคัดเลือก",
    "บำรุงรักษา",
    "วิธีเฉพาะเจาะจง",
)

_SKIP_FILENAMES: Final[frozenset[str]] = frozenset(
    {
        ".ds_store",
        "thumbs.db",
        "desktop.ini",
        "crawler_manifest.json",
    }
)
_SKIP_DIR_PREFIXES: Final[tuple[str, ...]] = (
    ".git",
    ".browser_profile",
    "__pycache__",
)

_PROJECT_NUMBER_RE = re.compile(r"(?<!\d)(\d{11})(?!\d)")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$", flags=re.IGNORECASE)
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    flags=re.IGNORECASE,
)
_READ_CHUNK_BYTES: Final[int] = 64 * 1024

# Generic filename patterns that lose document semantics (C3)
_GENERIC_STEM_RE = re.compile(
    r"^(?:"
    r"file|download|document|artifact|blob|attachment|doc|zip|pdf|archive|"
    r"ฉบับแรก|เอกสาร|ไฟล์|แนบ|ดาวน์โหลด"
    r")[\s_\-0-9()]*$"
    r"|^[0-9_\-\s()]+$",
    flags=re.IGNORECASE,
)

# Section hint patterns from folder names / labels / target keys
_SECTION_HINTS: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    ("mid_price", ("ราคากลาง", "pricebuild", "mid_price", "pricing", "price")),
    (
        "public_hearing",
        (
            "ร่างขอบเขตของงาน",
            "ร่างเอกสารประกวดราคา",
            "ประชาพิจารณ์",
            "public_hearing",
            "draft",
        ),
    ),
    (
        "tor",
        ("ขอบเขตของงาน", "เอกสารประกวดราคา", "เอกสารจ้างที่ปรึกษา", "final_tor", "tor"),
    ),
    ("invitation", ("ประกาศเชิญชวน", "หนังสือเชิญชวน", "invitation")),
)

# Sanitization patterns
_SENSITIVE_KEY_NAMES: Final[frozenset[str]] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "x-auth-token",
        "x-worker-token",
        "x-csrf-token",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "id_token",
        "auth_token",
        "bearer_token",
        "token",
        "secret",
        "client_secret",
        "password",
        "passwd",
        "private_key",
        "credentials",
        "session_id",
        "session_cookie",
        "headers",
        "auth_headers",
        "request_headers",
    }
)

_CONTACT_KEY_NAMES: Final[frozenset[str]] = frozenset(
    {
        "contact",
        "contact_name",
        "contact_person",
        "contact_email",
        "contact_phone",
        "contact_tel",
        "contact_info",
        "email",
        "e_mail",
        "phone",
        "telephone",
        "tel",
        "mobile",
        "fax",
        "line_id",
        "personal_email",
        "personal_phone",
        "assignee_email",
        "officer_name",
        "officer_phone",
        "ผู้ติดต่อ",
        "ชื่อผู้ติดต่อ",
        "อีเมล",
        "เบอร์โทร",
        "เบอร์โทรศัพท์",
        "โทรศัพท์",
        "โทรสาร",
    }
)

_LOCAL_PATH_KEY_NAMES: Final[frozenset[str]] = frozenset(
    {
        "local_path",
        "file_path",
        "abs_path",
        "absolute_path",
        "download_dir",
        "project_dir",
        "source_path",
        "browser_profile_dir",
        "profile_dir",
    }
)

_URL_RE = re.compile(r"https?://[^\s\"'<>()\[\]{}]+", flags=re.IGNORECASE)
_AUTH_HEADER_RE = re.compile(
    r"(?im)\b(authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-auth-token|x-worker-token)\s*[:=]\s*[^\r\n,;\"']+"
)
_BEARER_TOKEN_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._\-+/=]{8,}", flags=re.IGNORECASE)
_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_\-]{6,}\.eyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\b"
)
_SECRET_TOKEN_RE = re.compile(
    r"\b(?:AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9_]{20,}|sk_(?:live|test)_[A-Za-z0-9]{12,}|AIza[0-9A-Za-z_\-]{30,})\b"
)
_QUERY_SECRET_KV_RE = re.compile(
    r"(?i)([?&;])(token|access_token|refresh_token|api_key|apikey|key|secret|sig|signature|auth|password|passwd|session|session_id|jsessionid|x-amz-signature|x-amz-credential|x-amz-security-token)=([^&\s\"'#;]+)"
)
_STANDALONE_SECRET_KV_RE = re.compile(
    r"(?i)\b(access_token|refresh_token|api_key|apikey|client_secret|auth_token|password|passwd|jsessionid)\s*=\s*([^\s&;,\"']+)"
)
_HOME_UNIX_RE = re.compile(r"/(?:Users|home)/[^/\s\"'<>:]+(?:/[^\s\"'<>:]*)?")
_HOME_WIN_RE = re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"'<>]+(?:\\[^\s\"'<>]*)?")
_HOME_WIN_ESCAPED_RE = re.compile(
    r"[A-Za-z]:\\\\Users\\\\[^\\\\\s\"'<>]+(?:\\\\[^\\\\\s\"'<>]*)*"
)
_MAC_TMP_RE = re.compile(r"/(?:private)/var/folders/[^\s\"'<>:]+")
_AUTH_HEADER_LEAK_RE = re.compile(
    r"(?im)\b(authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-auth-token|x-worker-token)\s*[:=]\s*(?!\[REDACTED)[^\r\n,;\"']+"
)
_JSON_AUTH_HEADER_RE = re.compile(
    r'(?i)"(authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-auth-token|x-worker-token)"\s*:\s*"(?!\[REDACTED)[^"\r\n]+"'
)
_QUERY_SECRET_KV_LEAK_RE = re.compile(
    r"(?i)([?&;])(token|access_token|refresh_token|api_key|apikey|key|secret|sig|signature|auth|password|passwd|session|session_id|jsessionid|x-amz-signature|x-amz-credential|x-amz-security-token)=(?!\[REDACTED)([^&\s\"'#;]+)"
)
_STANDALONE_SECRET_KV_LEAK_RE = re.compile(
    r"(?i)\b(access_token|refresh_token|api_key|apikey|client_secret|auth_token|password|passwd|jsessionid)\s*=\s*(?!\[REDACTED)([^\s&;,\"']+)"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_THAI_NATIONAL_ID_RE = re.compile(r"\b\d-\d{4}-\d{5}-\d{2}-\d\b")
# Matches Thai mobile/landline (+66... or 0x-xxx-xxxx / 0xx-xxx-xxxx) without touching
# 11-digit e-GP project numbers (e.g., 69099324161), monetary amounts (e.g., 5,213,000),
# or underscore-delimited e-GP agency document IDs (e.g., annoudoc_0801234567_68129025178.pdf).
_PHONE_RE = re.compile(
    r"(?:(?<!\d)\+66[\s\-]?\d{1,2}[\s\-]?\d{3}[\s\-]?\d{3,4}(?!\d))"
    r"|(?:(?<!\d)0[2689]\d?[\-\s]\d{3,4}[\-\s]?\d{3,4}(?!\d))"
    r"|(?:(?<![\d_])0[689]\d{8}(?![\d_]))"
    r"|(?:(?:โทร\.?|tel\.?|phone|mobile)\s*[:.]?\s*[+\d][\d\-\s/()]{6,18}\d)",
    flags=re.IGNORECASE,
)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


class SanitizationGateError(RuntimeError):
    """Raised when the fail-closed output leak check detects unredacted data."""


@dataclass(frozen=True, slots=True)
class InventoryPolicy:
    """Bounded archive recursion and validation limits (zip-bomb safe)."""

    max_recursion_depth: int = 3
    max_members_per_archive: int = 256
    max_total_members_per_root: int = 1024
    max_input_bytes: int = 32 * 1024 * 1024
    max_member_bytes: int = 32 * 1024 * 1024
    max_expanded_bytes_per_root: int = 128 * 1024 * 1024
    max_compression_ratio: float = 200.0
    max_pdf_pages: int = 2000
    wall_seconds: float = 5.0
    cpu_seconds: int = 3

    def to_validation_policy(self) -> ArtifactValidationPolicy:
        return ArtifactValidationPolicy(
            max_input_bytes=self.max_input_bytes,
            max_entries=self.max_members_per_archive,
            max_member_bytes=self.max_member_bytes,
            max_expanded_bytes=self.max_expanded_bytes_per_root,
            max_compression_ratio=self.max_compression_ratio,
            wall_seconds=self.wall_seconds,
            cpu_seconds=self.cpu_seconds,
            max_pdf_pages=self.max_pdf_pages,
        )


@dataclass
class SanitizationStats:
    """Counts of redactions performed by category (never stores raw secret values)."""

    url_tokens_stripped: int = 0
    auth_headers_redacted: int = 0
    secret_tokens_redacted: int = 0
    home_paths_redacted: int = 0
    contact_fields_redacted: int = 0
    emails_redacted: int = 0
    phones_redacted: int = 0
    national_ids_redacted: int = 0
    sensitive_keys_redacted: int = 0

    def to_dict(self) -> dict[str, int]:
        return asdict(self)

    @property
    def total_redactions(self) -> int:
        return sum(self.to_dict().values())


def _normalize_str(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _parse_budget(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    cleaned = re.sub(r"[^\d.\-]", "", text.replace(",", ""))
    if not cleaned or cleaned in {".", "-", "-."}:
        return None
    try:
        return float(Decimal(cleaned))
    except InvalidOperation:
        return None


def _parse_year(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 1900 <= value <= 2999 else None
    text = str(value).strip()
    match = re.search(r"(?:25\d{2}|20\d{2})", text)
    if match:
        return int(match.group(0))
    return None


def _parse_bool(value: object) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().casefold()
    if text in {"true", "1", "yes", "y", "ใช่"}:
        return True
    if text in {"false", "0", "no", "n", "ไม่ใช่"}:
        return False
    return None


def _sanitize_url_match(match: re.Match[str], stats: SanitizationStats) -> str:
    raw_url = match.group(0)
    # Trim trailing punctuation that isn't part of the URL
    trailing = ""
    while raw_url and raw_url[-1] in ".,;:)":
        trailing = raw_url[-1] + trailing
        raw_url = raw_url[:-1]
    parsed = urlparse(raw_url)
    had_sensitive = bool(
        parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
        or ";" in (parsed.path or "")
    )
    cleaned = sanitize_url_for_log(raw_url, maximum=256)
    if not cleaned:
        stats.url_tokens_stripped += 1
        return f"[REDACTED_URL]{trailing}"
    if had_sensitive:
        stats.url_tokens_stripped += 1
    return f"{cleaned}{trailing}"


def sanitize_text(
    text: str,
    stats: SanitizationStats,
    *,
    extra_home_prefixes: Sequence[str] = (),
) -> str:
    """Strip URL query tokens, auth headers, local home paths, and personal contact PII."""
    if not text:
        return ""
    out = _CONTROL_CHAR_RE.sub(" ", text)

    # 1. Auth headers
    def _repl_auth_header(m: re.Match[str]) -> str:
        stats.auth_headers_redacted += 1
        return f"{m.group(1)}: [REDACTED_AUTH]"

    out = _AUTH_HEADER_RE.sub(_repl_auth_header, out)

    # 2. Bearer / JWT / known secret tokens
    def _repl_secret(m: re.Match[str]) -> str:
        stats.secret_tokens_redacted += 1
        return "[REDACTED_TOKEN]"

    out = _BEARER_TOKEN_RE.sub(_repl_secret, out)
    out = _JWT_RE.sub(_repl_secret, out)
    out = _SECRET_TOKEN_RE.sub(_repl_secret, out)

    # 3. URLs (strip query tokens, credentials, fragments, path params)
    out = _URL_RE.sub(lambda m: _sanitize_url_match(m, stats), out)

    # 4. Standalone query/secret key-value pairs not attached to a full scheme
    def _repl_kv_query(m: re.Match[str]) -> str:
        stats.url_tokens_stripped += 1
        return f"{m.group(1)}{m.group(2)}=[REDACTED]"

    out = _QUERY_SECRET_KV_RE.sub(_repl_kv_query, out)

    def _repl_standalone_kv(m: re.Match[str]) -> str:
        stats.secret_tokens_redacted += 1
        return f"{m.group(1)}=[REDACTED]"

    out = _STANDALONE_SECRET_KV_RE.sub(_repl_standalone_kv, out)

    # 5. Local user home paths (explicit runtime prefixes first, then regexes)
    home_prefixes = [str(Path.home())] + [p for p in extra_home_prefixes if p]
    for prefix in sorted(set(home_prefixes), key=len, reverse=True):
        if prefix and prefix != "/" and prefix in out:
            occurrences = out.count(prefix)
            stats.home_paths_redacted += occurrences
            out = out.replace(prefix, "<HOME_REDACTED>")

    def _repl_home(m: re.Match[str]) -> str:
        stats.home_paths_redacted += 1
        return "<LOCAL_PATH_REDACTED>"

    out = _HOME_UNIX_RE.sub(_repl_home, out)
    out = _HOME_WIN_RE.sub(_repl_home, out)
    out = _MAC_TMP_RE.sub(_repl_home, out)

    # 6. Personal contact PII (email, Thai national ID, phone)
    def _repl_email(m: re.Match[str]) -> str:
        stats.emails_redacted += 1
        return "[REDACTED_EMAIL]"

    out = _EMAIL_RE.sub(_repl_email, out)

    def _repl_nid(m: re.Match[str]) -> str:
        stats.national_ids_redacted += 1
        return "[REDACTED_NATIONAL_ID]"

    out = _THAI_NATIONAL_ID_RE.sub(_repl_nid, out)

    def _repl_phone(m: re.Match[str]) -> str:
        stats.phones_redacted += 1
        return "[REDACTED_PHONE]"

    out = _PHONE_RE.sub(_repl_phone, out)
    return out


def sanitize_value(
    value: Any,
    stats: SanitizationStats,
    *,
    extra_home_prefixes: Sequence[str] = (),
) -> Any:
    """Recursively sanitize nested dicts, lists, and strings."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return sanitize_text(value, stats, extra_home_prefixes=extra_home_prefixes)
    if isinstance(value, Path):
        return sanitize_text(str(value), stats, extra_home_prefixes=extra_home_prefixes)
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for raw_key in sorted(value.keys(), key=str):
            key = str(raw_key)
            key_norm = key.strip().casefold()
            if key_norm in _SENSITIVE_KEY_NAMES:
                stats.sensitive_keys_redacted += 1
                continue
            if key_norm in _CONTACT_KEY_NAMES:
                stats.contact_fields_redacted += 1
                continue
            if key_norm in _LOCAL_PATH_KEY_NAMES:
                stats.home_paths_redacted += 1
                continue
            sanitized[key] = sanitize_value(
                value[raw_key], stats, extra_home_prefixes=extra_home_prefixes
            )
        return sanitized
    if isinstance(value, (list, tuple)):
        return [
            sanitize_value(item, stats, extra_home_prefixes=extra_home_prefixes)
            for item in value
        ]
    return sanitize_text(str(value), stats, extra_home_prefixes=extra_home_prefixes)


def verify_no_leaks(
    serialized_text: str, *, extra_forbidden_literals: Sequence[str] = ()
) -> None:
    """Fail-closed check ensuring zero secrets, home paths, or emails remain in emitted output."""
    findings: list[str] = []
    home_str = str(Path.home())
    if home_str and home_str != "/" and home_str in serialized_text:
        findings.append("current_user_home_path")
    for literal in extra_forbidden_literals:
        if literal and len(literal) > 3 and literal in serialized_text:
            findings.append("forbidden_input_path")
            break
    if (
        _HOME_UNIX_RE.search(serialized_text)
        or _HOME_WIN_RE.search(serialized_text)
        or _HOME_WIN_ESCAPED_RE.search(serialized_text)
        or _MAC_TMP_RE.search(serialized_text)
    ):
        findings.append("user_home_path_pattern")
    if _AUTH_HEADER_LEAK_RE.search(serialized_text) or _JSON_AUTH_HEADER_RE.search(
        serialized_text
    ):
        findings.append("auth_header")
    if _BEARER_TOKEN_RE.search(serialized_text) or _JWT_RE.search(serialized_text):
        findings.append("bearer_or_jwt_token")
    if _SECRET_TOKEN_RE.search(serialized_text):
        findings.append("provider_secret_token")
    if _QUERY_SECRET_KV_LEAK_RE.search(
        serialized_text
    ) or _STANDALONE_SECRET_KV_LEAK_RE.search(serialized_text):
        findings.append("url_query_secret")
    if _EMAIL_RE.search(serialized_text):
        findings.append("email_address")
    if _THAI_NATIONAL_ID_RE.search(serialized_text):
        findings.append("thai_national_id")
    if _PHONE_RE.search(serialized_text):
        findings.append("phone_number")
    if findings:
        raise SanitizationGateError(
            f"Sanitization gate blocked output due to residual sensitive patterns: {', '.join(sorted(set(findings)))}"
        )


def _infer_section(*hints: str) -> str:
    combined = " ".join(h for h in hints if h).casefold()
    if not combined:
        return "unknown"
    for section, markers in _SECTION_HINTS:
        if any(marker.casefold() in combined for marker in markers):
            return section
    return "unknown"


def _is_generic_zip_filename(file_name: str) -> bool:
    path = Path(file_name)
    if path.suffix.casefold() != ".zip":
        return False
    stem = path.stem.strip()
    if not stem:
        return True
    if _GENERIC_STEM_RE.match(stem):
        return True
    label_cls = classify_document_details(label=file_name, file_name=file_name)
    return (
        label_cls.document_type is DocumentType.OTHER
        and label_cls.document_phase is DocumentPhase.UNKNOWN
    )


def _count_pdf_pages_safe(data: bytes, max_pages: int) -> int | None:
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            return None
        count = len(reader.pages)
        return min(count, max_pages)
    except Exception:
        return None


def _decode_zip_member_name(info: zipfile.ZipInfo) -> str:
    """Recover UTF-8 or Thai Windows-874 filenames when ZIP UTF-8 flag bit is unset."""
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        raw = name.encode("cp437")
    except UnicodeEncodeError:
        return name
    for enc in ("utf-8", "cp874"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return name


def _is_ignored_zip_member(raw_name: str) -> bool:
    normalized = raw_name.replace("\\", "/").strip()
    parts = [p for p in normalized.split("/") if p]
    if not parts:
        return True
    if any(p == "__MACOSX" for p in parts):
        return True
    base = parts[-1]
    if base.startswith("._") or base.casefold() in _SKIP_FILENAMES:
        return True
    return False


def _normalize_nested_member_name(raw_name: str) -> tuple[str, str]:
    """Return (safe_nested_path, safe_basename) preserving original nested name cleanly."""
    normalized = raw_name.replace("\\", "/").strip()
    parts = [p for p in normalized.split("/") if p and p not in {".", ".."}]
    safe_path = "/".join(parts) if parts else "unnamed_member"
    basename = parts[-1] if parts else "unnamed_member"
    return safe_path, basename


def _read_zip_member_bounded(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    policy: InventoryPolicy,
    remaining_root_bytes: int,
) -> tuple[bytes | None, str | None]:
    """Stream-read a ZIP member enforcing member, root expansion, and ratio limits."""
    if info.flag_bits & 0x1:
        return None, "encrypted_archive"
    if info.file_size > policy.max_member_bytes:
        return None, "member_limit"
    if info.file_size > remaining_root_bytes:
        return None, "expansion_limit"
    if (
        info.compress_size > 0
        and (info.file_size / info.compress_size) > policy.max_compression_ratio
    ):
        return None, "compression_ratio"

    max_allowed = min(policy.max_member_bytes, remaining_root_bytes)
    chunks: list[bytes] = []
    total = 0
    try:
        with zf.open(info, "r") as stream:
            while True:
                to_read = min(_READ_CHUNK_BYTES, max_allowed - total + 1)
                chunk = stream.read(to_read)
                if not chunk:
                    break
                total += len(chunk)
                if total > policy.max_member_bytes:
                    return None, "member_limit"
                if total > remaining_root_bytes:
                    return None, "expansion_limit"
                if (
                    info.compress_size > 0
                    and total > 1024
                    and (total / info.compress_size) > policy.max_compression_ratio
                ):
                    return None, "compression_ratio"
                chunks.append(chunk)
    except RuntimeError as exc:
        msg = str(exc).casefold()
        if "encrypted" in msg or "password" in msg:
            return None, "encrypted_archive"
        return None, "malformed_zip"
    except zipfile.BadZipFile:
        return None, "crc_mismatch"
    except NotImplementedError:
        return None, "unsupported_compression"
    except (zlib.error, EOFError, OSError):
        return None, "malformed_zip"
    return b"".join(chunks), None


def _validation_safe_name(file_name: str) -> str:
    """Ensure basename stays within validator's 255-byte UTF-8 limit while preserving suffix."""
    base = Path(file_name).name or "artifact"
    if len(base.encode("utf-8", errors="ignore")) <= 240:
        return base
    suffix = Path(base).suffix
    if len(suffix.encode("utf-8", errors="ignore")) > 32:
        suffix = ""
    return f"long_artifact_name{suffix}"


def _validate_bytes(
    data: bytes,
    *,
    file_name: str,
    policy: InventoryPolicy,
    digest: str | None = None,
    validation_cache: dict[
        tuple[str, str], tuple[str, str | None, str | None, int | None]
    ]
    | None = None,
) -> tuple[str, str | None, str | None, int | None]:
    """Run read-only `validate_artifact` and return (status, format, reason, pdf_pages)."""
    safe_val_name = _validation_safe_name(file_name)
    ext = Path(safe_val_name).suffix.casefold()
    cache_key = (digest or hash_file(data), ext)
    if validation_cache is not None and cache_key in validation_cache:
        return validation_cache[cache_key]

    try:
        validated = validate_artifact(
            data,
            file_name=safe_val_name,
            policy=policy.to_validation_policy(),
        )
        pdf_pages = (
            _count_pdf_pages_safe(data, policy.max_pdf_pages)
            if validated.format == "pdf"
            else None
        )
        result: tuple[str, str | None, str | None, int | None] = (
            "valid",
            validated.format,
            None,
            pdf_pages,
        )
    except ArtifactValidationError as exc:
        result = ("invalid", None, exc.reason, None)
    except ValueError:
        result = ("invalid", None, "invalid_input", None)

    if validation_cache is not None:
        validation_cache[cache_key] = result
    return result


def _build_artifact_failure_tags(
    *,
    file_name: str,
    validation_status: str,
    validated_format: str | None,
    validation_reason: str | None,
    label_cls: tuple[DocumentType, DocumentPhase],
    context_cls: tuple[DocumentType, DocumentPhase],
) -> list[str]:
    tags: set[str] = set()
    ext = Path(file_name).suffix.casefold()
    if validation_reason == "empty":
        tags.add("empty_file")
    elif validation_reason == "empty_archive":
        tags.add("empty_archive")
    elif validation_reason in {
        "malformed_zip",
        "crc_mismatch",
        "unsupported_compression",
        "encrypted_archive",
    }:
        tags.add("corrupted_archive")
    elif validation_reason in {"malformed_pdf", "empty_pdf", "encrypted_pdf"}:
        tags.add("corrupted_pdf")
    elif validation_reason in {
        "depth_limit",
        "member_limit",
        "entry_limit",
        "expansion_limit",
        "compression_ratio",
        "input_too_large",
    }:
        tags.add("archive_limit_exceeded")
    elif validation_status != "valid":
        tags.add("invalid_artifact")

    if (validated_format == "zip" or ext == ".zip") and _is_generic_zip_filename(
        file_name
    ):
        tags.add("generic_zip_filename")

    if label_cls != context_cls and context_cls[0] is not DocumentType.OTHER:
        tags.add("label_context_classification_conflict")
    return sorted(tags)


def inspect_archive_tree(
    file_bytes: bytes,
    *,
    file_name: str,
    canonical_id: str,
    project_number: str | None,
    source_section: str = "unknown",
    target_key: str = "unassigned",
    source_label: str = "",
    source_status_text: str = "",
    source_page_text: str = "",
    project_state: str | None = None,
    policy: InventoryPolicy | None = None,
    sanitization_stats: SanitizationStats | None = None,
    validation_cache: dict[
        tuple[str, str], tuple[str, str | None, str | None, int | None]
    ]
    | None = None,
) -> list[dict[str, Any]]:
    """Inspect a top-level file and any nested ZIP members with strict zip-bomb bounds."""
    active_policy = policy or InventoryPolicy()
    stats = (
        sanitization_stats if sanitization_stats is not None else SanitizationStats()
    )

    records: list[dict[str, Any]] = []
    root_state = {"members_seen": 0, "expanded_bytes": 0}

    def _visit(
        raw_bytes: bytes,
        *,
        current_file_name: str,
        nested_path: str | None,
        parent_archive_path: list[str],
        parent_archive_sha256: str | None,
        depth: int,
    ) -> None:
        safe_file_name = sanitize_text(Path(current_file_name).name or "unnamed", stats)
        safe_nested_path = (
            sanitize_text(nested_path, stats) if nested_path is not None else None
        )
        digest = hash_file(raw_bytes)
        size_bytes = len(raw_bytes)

        val_status, val_format, val_reason, pdf_pages = _validate_bytes(
            raw_bytes,
            file_name=safe_file_name,
            policy=active_policy,
            digest=digest,
            validation_cache=validation_cache,
        )

        # Label-only vs context-aware classification using read-only shared classifier
        label_details = classify_document_details(
            label=safe_file_name,
            file_name=safe_file_name,
        )
        effective_section = source_section
        if effective_section == "unknown":
            effective_section = _infer_section(
                source_label,
                target_key,
                *parent_archive_path,
                safe_file_name,
                safe_nested_path or "",
            )

        _section_to_thai = {
            "mid_price": "ประกาศราคากลาง",
            "invitation": "ประกาศเชิญชวน",
            "public_hearing": "ร่างขอบเขตของงาน ประชาพิจารณ์",
            "tor": "ขอบเขตของงาน",
        }
        _draft_hints = (
            "ประชาพิจารณ์",
            "รับฟังคำวิจารณ์",
            "รับฟังความคิดเห็น",
            "ร่างขอบเขตของงาน",
            "ร่างเอกสารประกวดราคา",
            "ร่างทีโออาร์",
            "public_hearing",
            "draft_tor",
            "draft tor",
        )

        # Step 1: Classify the leaf filename first so folder prefixes inside nested ZIP paths
        # (e.g. "ประกาศเชิญชวน/ขอบเขตของงาน.pdf") or competing folder tags never wipe an explicit filename.
        own_details = classify_document_details(
            label=safe_file_name,
            project_state=project_state,
            file_name=safe_file_name,
        )
        tor_refine_label = safe_file_name
        if own_details.document_type is DocumentType.OTHER and safe_nested_path:
            nested_label = " ".join(
                part for part in (safe_nested_path, safe_file_name) if part
            )
            own_details = classify_document_details(
                label=nested_label,
                project_state=project_state,
                file_name=safe_file_name,
            )
            tor_refine_label = nested_label

        # Step 2: If document name alone is OTHER, enrich with document-scoped provenance
        # (source_label, mapped Thai section marker, parent archive names) WITHOUT project status.
        if own_details.document_type is DocumentType.OTHER:
            section_marker = _section_to_thai.get(effective_section, "")
            scoped_label = " ".join(
                part
                for part in (
                    source_label,
                    section_marker,
                    " ".join(parent_archive_path),
                    safe_nested_path or "",
                    safe_file_name,
                )
                if part
            )
            doc_scoped_details = classify_document_details(
                label=scoped_label,
                project_state=project_state,
                file_name=safe_file_name,
            )
            tor_refine_label = scoped_label
        else:
            doc_scoped_details = own_details

        # Step 3: For TOR documents, refine phase using project status and draft/public-hearing
        # provenance hints without injecting competing non-TOR type markers into label=.
        if doc_scoped_details.document_type is DocumentType.TOR:
            phase_hint_blob = " ".join(
                part
                for part in (
                    effective_section,
                    source_label,
                    " ".join(parent_archive_path),
                    safe_nested_path or "",
                )
                if part
            ).casefold()
            observed_phase = (
                "draft"
                if (
                    effective_section == "public_hearing"
                    or any(h.casefold() in phase_hint_blob for h in _draft_hints)
                )
                else None
            )
            context_details = classify_document_details(
                label=tor_refine_label,
                source_status_text=source_status_text,
                source_page_text=source_page_text,
                project_state=project_state,
                observed_phase_context=observed_phase,
                file_name=safe_file_name,
            )
        else:
            context_details = doc_scoped_details

        failure_tags = _build_artifact_failure_tags(
            file_name=safe_file_name,
            validation_status=val_status,
            validated_format=val_format,
            validation_reason=val_reason,
            label_cls=(label_details.document_type, label_details.document_phase),
            context_cls=(context_details.document_type, context_details.document_phase),
        )

        record: dict[str, Any] = {
            "record_type": "artifact_occurrence",
            "schema_version": SCHEMA_VERSION,
            "canonical_id": canonical_id,
            "project_number": project_number,
            "source_section": effective_section,
            "target_key": target_key,
            "file_name": safe_file_name,
            "original_nested_filename": safe_nested_path,
            "parent_archive_path": list(parent_archive_path),
            "parent_archive_sha256": parent_archive_sha256,
            "nesting_depth": depth,
            "sha256": digest,
            "size_bytes": size_bytes,
            "validation_status": val_status,
            "validated_format": val_format,
            "validation_reason": val_reason,
            "pdf_page_count": pdf_pages,
            "classification_label_only": {
                "document_type": label_details.document_type.value,
                "document_phase": label_details.document_phase.value,
                "matched_markers": list(label_details.matched_markers),
            },
            "classification_context_aware": {
                "document_type": context_details.document_type.value,
                "document_phase": context_details.document_phase.value,
                "matched_markers": list(context_details.matched_markers),
            },
            "known_failure_tags": failure_tags,
        }
        records.append(record)

        # Recurse into valid ZIPs (not Office XML packages like docx/xlsx/pptx)
        if val_status != "valid" or val_format != "zip":
            return

        if depth >= active_policy.max_recursion_depth:
            if "archive_limit_exceeded" not in record["known_failure_tags"]:
                record["known_failure_tags"] = sorted(
                    set(record["known_failure_tags"]) | {"archive_limit_exceeded"}
                )
            record["recursion_stopped_reason"] = "depth_limit"
            return

        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
                infos = [
                    info
                    for info in zf.infolist()
                    if not info.is_dir()
                    and not _is_ignored_zip_member(_decode_zip_member_name(info))
                ]
                # Deterministic traversal order by decoded normalized member name
                infos.sort(
                    key=lambda i: _normalize_nested_member_name(
                        _decode_zip_member_name(i)
                    )[0]
                )

                if len(infos) > active_policy.max_members_per_archive:
                    record["known_failure_tags"] = sorted(
                        set(record["known_failure_tags"]) | {"archive_limit_exceeded"}
                    )
                    record["recursion_stopped_reason"] = "entry_limit"
                    infos = infos[: active_policy.max_members_per_archive]

                for info in infos:
                    if (
                        root_state["members_seen"]
                        >= active_policy.max_total_members_per_root
                    ):
                        record["known_failure_tags"] = sorted(
                            set(record["known_failure_tags"])
                            | {"archive_limit_exceeded"}
                        )
                        record["recursion_stopped_reason"] = "member_limit"
                        break

                    root_state["members_seen"] += 1
                    member_nested_path, member_basename = _normalize_nested_member_name(
                        _decode_zip_member_name(info)
                    )
                    remaining = (
                        active_policy.max_expanded_bytes_per_root
                        - root_state["expanded_bytes"]
                    )
                    member_bytes, read_err = _read_zip_member_bounded(
                        zf,
                        info,
                        policy=active_policy,
                        remaining_root_bytes=max(0, remaining),
                    )
                    if read_err is not None or member_bytes is None:
                        fail_tags = _build_artifact_failure_tags(
                            file_name=member_basename,
                            validation_status="limit_exceeded"
                            if read_err
                            in {
                                "member_limit",
                                "expansion_limit",
                                "compression_ratio",
                            }
                            else "invalid",
                            validated_format=None,
                            validation_reason=read_err,
                            label_cls=(DocumentType.OTHER, DocumentPhase.UNKNOWN),
                            context_cls=(DocumentType.OTHER, DocumentPhase.UNKNOWN),
                        )
                        records.append(
                            {
                                "record_type": "artifact_occurrence",
                                "schema_version": SCHEMA_VERSION,
                                "canonical_id": canonical_id,
                                "project_number": project_number,
                                "source_section": effective_section,
                                "target_key": target_key,
                                "file_name": sanitize_text(member_basename, stats),
                                "original_nested_filename": sanitize_text(
                                    member_nested_path, stats
                                ),
                                "parent_archive_path": parent_archive_path
                                + [safe_file_name],
                                "parent_archive_sha256": digest,
                                "nesting_depth": depth + 1,
                                "sha256": None,
                                "size_bytes": int(info.file_size),
                                "validation_status": "limit_exceeded"
                                if read_err
                                in {
                                    "member_limit",
                                    "expansion_limit",
                                    "compression_ratio",
                                }
                                else "invalid",
                                "validated_format": None,
                                "validation_reason": read_err,
                                "pdf_page_count": None,
                                "classification_label_only": {
                                    "document_type": DocumentType.OTHER.value,
                                    "document_phase": DocumentPhase.UNKNOWN.value,
                                    "matched_markers": [],
                                },
                                "classification_context_aware": {
                                    "document_type": DocumentType.OTHER.value,
                                    "document_phase": DocumentPhase.UNKNOWN.value,
                                    "matched_markers": [],
                                },
                                "known_failure_tags": fail_tags,
                            }
                        )
                        continue

                    root_state["expanded_bytes"] += len(member_bytes)
                    _visit(
                        member_bytes,
                        current_file_name=member_basename,
                        nested_path=member_nested_path,
                        parent_archive_path=parent_archive_path + [safe_file_name],
                        parent_archive_sha256=digest,
                        depth=depth + 1,
                    )
        except (zipfile.BadZipFile, OSError, zlib.error):
            record["known_failure_tags"] = sorted(
                set(record["known_failure_tags"]) | {"corrupted_archive"}
            )

    _visit(
        file_bytes,
        current_file_name=file_name,
        nested_path=None,
        parent_archive_path=[],
        parent_archive_sha256=None,
        depth=0,
    )
    return records


def _extract_first(mapping: Mapping[str, Any], keys: Sequence[str]) -> Any:
    lower_map = {str(k).strip().casefold(): v for k, v in mapping.items()}
    for key in keys:
        k_norm = key.strip().casefold()
        if k_norm in lower_map and lower_map[k_norm] not in (None, ""):
            return lower_map[k_norm]
    return None


def _normalize_project_number(raw: Any) -> str:
    """Normalize Excel float/int or decorated 11-digit project numbers cleanly."""
    if raw is None or isinstance(raw, bool):
        return ""
    if isinstance(raw, int):
        return str(raw)
    if isinstance(raw, float):
        if raw.is_integer():
            return str(int(raw))
        return str(raw).strip()
    text = str(raw).strip()
    if not text:
        return ""
    if re.fullmatch(r"\d+\.0+", text):
        return text.split(".", 1)[0]
    m = _PROJECT_NUMBER_RE.search(text)
    if m:
        return m.group(0)
    return text


@dataclass
class _ProjectAccumulator:
    project_number: str = ""
    project_name: str = ""
    search_name: str = ""
    agency: str = ""
    procurement_method: str = ""
    budget_thb: float | None = None
    proposal_submission_date: str = ""
    declared_site_year: int | None = None
    source_status_text: str = ""
    tracking_status: str = ""
    reported_artifact_bucket: str = ""
    reported_closed_reason: str | None = None
    reported_tor_downloaded: bool | None = None
    reported_prelim_pricing: bool | None = None
    reported_collection_status: str = ""
    keywords: set[str] = field(default_factory=set)
    source_inputs: set[str] = field(default_factory=set)
    reported_missing_targets: set[str] = field(default_factory=set)
    reported_failure_tags: set[str] = field(default_factory=set)
    reported_file_hints: list[dict[str, str]] = field(default_factory=list)
    folder_hints: set[str] = field(default_factory=set)
    sanitized_notes: list[str] = field(default_factory=list)

    def merge_row(
        self,
        row: Mapping[str, Any],
        *,
        default_keyword: str = "",
        default_year: int | None = None,
        source_tag: str = "",
        stats: SanitizationStats,
        extra_home_prefixes: Sequence[str] = (),
    ) -> None:
        if source_tag:
            self.source_inputs.add(source_tag)

        # Capture folder basenames strictly for matching local download dirs (never emitted)
        for fkey in ("folder", "folder_name", "relative_dir", "project_dir"):
            fval = _normalize_str(row.get(fkey))
            if fval:
                self.folder_hints.add(Path(fval).name)

        # Sanitize the entire raw row once so counts are exact and zero sensitive keys survive
        clean_row = sanitize_value(row, stats, extra_home_prefixes=extra_home_prefixes)

        raw_pn = _extract_first(
            clean_row,
            (
                "project_number",
                "project_id",
                "project_no",
                "เลขที่โครงการ",
                "รหัสโครงการ",
            ),
        )
        pn = _normalize_project_number(raw_pn)
        if pn and not self.project_number:
            self.project_number = pn

        name = _normalize_str(
            _extract_first(clean_row, ("project_name", "title", "name", "ชื่อโครงการ"))
        )
        if name and not self.project_name:
            self.project_name = name

        sname = _normalize_str(_extract_first(clean_row, ("search_name",)))
        if sname and not self.search_name:
            self.search_name = sname

        agency = _normalize_str(
            _extract_first(
                clean_row,
                (
                    "agency",
                    "organization",
                    "organization_name",
                    "department",
                    "หน่วยจัดซื้อ",
                    "หน่วยงาน",
                ),
            )
        )
        if agency and not self.agency:
            self.agency = agency

        method = _normalize_str(
            _extract_first(
                clean_row,
                (
                    "procurement_method",
                    "method",
                    "bidding_method",
                    "วิธีจัดหา",
                    "วิธีการจัดซื้อจัดจ้าง",
                ),
            )
        )
        if method and not self.procurement_method:
            self.procurement_method = method

        budget = _parse_budget(
            _extract_first(
                clean_row, ("budget_thb", "budget", "budget_amount", "วงเงินงบประมาณ")
            )
        )
        if budget is not None and self.budget_thb is None:
            self.budget_thb = budget

        sub_date = _normalize_str(
            _extract_first(
                clean_row, ("proposal_submission_date", "submission_date", "วันเสนอราคา")
            )
        )
        if sub_date and not self.proposal_submission_date:
            self.proposal_submission_date = sub_date

        year = _parse_year(
            _extract_first(
                clean_row,
                (
                    "declared_site_year",
                    "site_year",
                    "year",
                    "budget_year",
                    "fiscal_year",
                    "ปีงบประมาณ",
                ),
            )
        )
        if year is not None and self.declared_site_year is None:
            self.declared_site_year = year
        elif default_year is not None and self.declared_site_year is None:
            self.declared_site_year = default_year

        kw = _normalize_str(
            _extract_first(clean_row, ("keyword", "search_keyword", "คำค้นหา"))
        )
        if kw:
            self.keywords.add(kw)
        elif default_keyword:
            self.keywords.add(
                sanitize_text(
                    default_keyword, stats, extra_home_prefixes=extra_home_prefixes
                )
            )
        raw_kws = clean_row.get("keywords")
        if isinstance(raw_kws, list):
            for item in raw_kws:
                cleaned_kw = _normalize_str(item)
                if cleaned_kw:
                    self.keywords.add(cleaned_kw)

        status = _normalize_str(
            _extract_first(
                clean_row,
                (
                    "source_status_text",
                    "project_status",
                    "status",
                    "stage",
                    "สถานะโครงการ",
                ),
            )
        )
        if status and not self.source_status_text:
            self.source_status_text = status

        t_status = _normalize_str(
            _extract_first(clean_row, ("tracking_status", "project_state"))
        )
        if t_status and not self.tracking_status:
            self.tracking_status = t_status

        bucket = _normalize_str(_extract_first(clean_row, ("artifact_bucket",)))
        if bucket and not self.reported_artifact_bucket:
            self.reported_artifact_bucket = bucket

        c_reason = _normalize_str(_extract_first(clean_row, ("closed_reason",)))
        if c_reason and self.reported_closed_reason is None:
            self.reported_closed_reason = c_reason

        tor_dl = _parse_bool(_extract_first(clean_row, ("tor_downloaded",)))
        if tor_dl is not None and self.reported_tor_downloaded is None:
            self.reported_tor_downloaded = tor_dl

        prelim = _parse_bool(_extract_first(clean_row, ("prelim_pricing",)))
        if prelim is not None and self.reported_prelim_pricing is None:
            self.reported_prelim_pricing = prelim

        col_status = _normalize_str(
            _extract_first(
                clean_row, ("collection_status", "download_status", "capture_status")
            )
        )
        if col_status and not self.reported_collection_status:
            self.reported_collection_status = col_status

        # Inspect target_outcomes / downloads / files metadata
        target_outcomes = clean_row.get("target_outcomes")
        if isinstance(target_outcomes, list):
            for outcome in target_outcomes:
                if not isinstance(outcome, Mapping):
                    continue
                tkey = _normalize_str(
                    outcome.get("target_key") or outcome.get("obligation_key")
                )
                tstat = _normalize_str(outcome.get("status")).casefold()
                if tkey and tstat in {
                    "failed",
                    "timeout",
                    "unavailable",
                    "absent",
                    "invalid",
                    "missing",
                }:
                    self.reported_missing_targets.add(tkey)

        for files_key in ("downloads", "files", "documents", "artifacts"):
            items = clean_row.get(files_key)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, str):
                        self.reported_file_hints.append(
                            {
                                "file_name": Path(item).name,
                                "source_label": "",
                                "target_key": "",
                                "source_section": _infer_section(item),
                            }
                        )
                    elif isinstance(item, Mapping):
                        fname = _normalize_str(
                            item.get("file_name")
                            or item.get("filename")
                            or item.get("name")
                        )
                        slabel = _normalize_str(
                            item.get("source_label") or item.get("label")
                        )
                        tkey = _normalize_str(
                            item.get("target_key") or item.get("obligation_key")
                        )
                        ssec = _normalize_str(
                            item.get("source_section") or item.get("section")
                        ) or _infer_section(slabel, tkey, fname)
                        if fname:
                            self.reported_file_hints.append(
                                {
                                    "file_name": Path(fname).name,
                                    "source_label": slabel,
                                    "target_key": tkey,
                                    "source_section": ssec,
                                }
                            )

        raw_tags = clean_row.get("known_failure_tags")
        if isinstance(raw_tags, list):
            for tag in raw_tags:
                t = _normalize_str(tag)
                if t:
                    self.reported_failure_tags.add(t)

        if _parse_bool(clean_row.get("missing_pricing_download")) is True:
            self.reported_failure_tags.add("missing_pricing_download")

    def merge_from(self, other: _ProjectAccumulator) -> None:
        """Merge an already-sanitized accumulator without re-sanitizing raw rows."""
        if other.project_number and not self.project_number:
            self.project_number = other.project_number
        if other.project_name and not self.project_name:
            self.project_name = other.project_name
        if other.search_name and not self.search_name:
            self.search_name = other.search_name
        if other.agency and not self.agency:
            self.agency = other.agency
        if other.procurement_method and not self.procurement_method:
            self.procurement_method = other.procurement_method
        if other.budget_thb is not None and self.budget_thb is None:
            self.budget_thb = other.budget_thb
        if other.proposal_submission_date and not self.proposal_submission_date:
            self.proposal_submission_date = other.proposal_submission_date
        if other.declared_site_year is not None and self.declared_site_year is None:
            self.declared_site_year = other.declared_site_year
        if other.source_status_text and not self.source_status_text:
            self.source_status_text = other.source_status_text
        if other.tracking_status and not self.tracking_status:
            self.tracking_status = other.tracking_status
        if other.reported_artifact_bucket and not self.reported_artifact_bucket:
            self.reported_artifact_bucket = other.reported_artifact_bucket
        if (
            other.reported_closed_reason is not None
            and self.reported_closed_reason is None
        ):
            self.reported_closed_reason = other.reported_closed_reason
        if (
            other.reported_tor_downloaded is not None
            and self.reported_tor_downloaded is None
        ):
            self.reported_tor_downloaded = other.reported_tor_downloaded
        if (
            other.reported_prelim_pricing is not None
            and self.reported_prelim_pricing is None
        ):
            self.reported_prelim_pricing = other.reported_prelim_pricing
        if other.reported_collection_status and not self.reported_collection_status:
            self.reported_collection_status = other.reported_collection_status
        self.keywords.update(other.keywords)
        self.source_inputs.update(other.source_inputs)
        self.reported_missing_targets.update(other.reported_missing_targets)
        self.reported_failure_tags.update(other.reported_failure_tags)
        self.reported_file_hints.extend(other.reported_file_hints)
        self.folder_hints.update(other.folder_hints)
        self.sanitized_notes.extend(other.sanitized_notes)

    def canonical_id(self) -> str:
        return generate_canonical_id(
            project_number=self.project_number,
            organization_name=self.agency,
            project_name=self.project_name or self.search_name,
            proposal_submission_date=self.proposal_submission_date,
            budget_amount=self.budget_thb,
        )

    def canonical_fingerprint(self) -> str:
        return generate_canonical_fingerprint(
            organization_name=self.agency,
            project_name=self.project_name or self.search_name,
            proposal_submission_date=self.proposal_submission_date,
            budget_amount=self.budget_thb,
        )


def _load_crawl_report(
    report_path: Path,
    *,
    projects_by_key: dict[str, _ProjectAccumulator],
    stats: SanitizationStats,
    extra_home_prefixes: Sequence[str],
) -> None:
    raw_text = report_path.read_text(encoding="utf-8")
    rows: list[Mapping[str, Any]] = []
    default_keyword = ""
    default_year: int | None = None

    stripped = raw_text.lstrip()
    if report_path.suffix.casefold() == ".jsonl":
        for line in raw_text.splitlines():
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if isinstance(obj, Mapping):
                rows.append(obj)
    elif stripped.startswith("["):
        parsed = json.loads(raw_text)
        if isinstance(parsed, list):
            rows.extend(item for item in parsed if isinstance(item, Mapping))
    else:
        parsed = json.loads(raw_text)
        if isinstance(parsed, Mapping):
            # Sanitize top-level metadata to count/scrub any URL tokens/headers/paths
            top_meta = {
                k: v
                for k, v in parsed.items()
                if k
                not in {
                    "projects",
                    "rows",
                    "items",
                    "records",
                    "results",
                    "candidates",
                    "accepted_projects",
                    "excluded_projects",
                }
            }
            sanitize_value(top_meta, stats, extra_home_prefixes=extra_home_prefixes)

            default_keyword = _normalize_str(
                _extract_first(parsed, ("keyword", "search_keyword", "คำค้นหา"))
            )
            default_year = _parse_year(
                _extract_first(
                    parsed,
                    (
                        "declared_site_year",
                        "site_year",
                        "year",
                        "budget_year",
                        "ปีงบประมาณ",
                    ),
                )
            )
            found_collection = False
            for list_key in (
                "projects",
                "rows",
                "items",
                "records",
                "results",
                "candidates",
                "accepted_projects",
                "excluded_projects",
            ):
                val = parsed.get(list_key)
                if isinstance(val, list):
                    found_collection = True
                    rows.extend(item for item in val if isinstance(item, Mapping))
            if not found_collection and (
                parsed.get("project_number") or parsed.get("project_name")
            ):
                rows.append(parsed)

    for row in rows:
        tmp = _ProjectAccumulator()
        tmp.merge_row(
            row,
            default_keyword=default_keyword,
            default_year=default_year,
            source_tag="crawl_report",
            stats=stats,
            extra_home_prefixes=extra_home_prefixes,
        )
        key = tmp.canonical_id()
        if key not in projects_by_key:
            projects_by_key[key] = tmp
        else:
            projects_by_key[key].merge_from(tmp)


def _load_procurement_xlsx(
    xlsx_path: Path,
    *,
    projects_by_key: dict[str, _ProjectAccumulator],
    stats: SanitizationStats,
    extra_home_prefixes: Sequence[str],
) -> None:
    import openpyxl

    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            rows_iter = ws.iter_rows(values_only=True)
            header_row = next(rows_iter, None)
            if not header_row:
                continue
            headers = [
                _normalize_str(cell) if cell is not None else f"col_{idx}"
                for idx, cell in enumerate(header_row)
            ]
            for raw_row in rows_iter:
                if not any(
                    cell is not None and str(cell).strip() != "" for cell in raw_row
                ):
                    continue
                row_dict = {
                    headers[idx]: raw_row[idx]
                    for idx in range(min(len(headers), len(raw_row)))
                }
                tmp = _ProjectAccumulator()
                tmp.merge_row(
                    row_dict,
                    source_tag="procurement_index_xlsx",
                    stats=stats,
                    extra_home_prefixes=extra_home_prefixes,
                )
                key = tmp.canonical_id()
                if key not in projects_by_key:
                    projects_by_key[key] = tmp
                else:
                    projects_by_key[key].merge_from(tmp)
    finally:
        wb.close()


def _evaluate_stage_eligibility(
    source_status_text: str, *, prelim_pricing_flag: bool | None = None
) -> dict[str, Any]:
    if prelim_pricing_flag is True or is_preliminary_pricing_status(source_status_text):
        return {
            "eligible": False,
            "outcome": "ineligible_prelim_pricing",
            "is_invitation_stage": False,
            "is_discoverable_stage": False,
            "is_preliminary_pricing": True,
        }
    if not source_status_text.strip():
        return {
            "eligible": None,
            "outcome": "unknown",
            "is_invitation_stage": False,
            "is_discoverable_stage": False,
            "is_preliminary_pricing": False,
        }
    inv = is_invitation_stage_status(source_status_text)
    disc = is_discoverable_stage_status(source_status_text)
    if inv:
        return {
            "eligible": True,
            "outcome": "eligible_invitation",
            "is_invitation_stage": True,
            "is_discoverable_stage": True,
            "is_preliminary_pricing": False,
        }
    if disc:
        return {
            "eligible": True,
            "outcome": "eligible_pre_award",
            "is_invitation_stage": False,
            "is_discoverable_stage": True,
            "is_preliminary_pricing": False,
        }
    return {
        "eligible": False,
        "outcome": "ineligible_post_award_or_other",
        "is_invitation_stage": False,
        "is_discoverable_stage": False,
        "is_preliminary_pricing": False,
    }


def _evaluate_exclusions(
    *,
    project_name: str,
    agency: str,
    procurement_method: str,
    exclusion_rules: Sequence[str],
) -> dict[str, Any]:
    # Intentionally exclude agency from rule matching so agencies whose names contain
    # a blocked substring (e.g. กรมทางหลวง posting an IT tender) are not falsely excluded.
    _ = agency
    fields = {
        "project_name": project_name.casefold(),
        "procurement_method": procurement_method.casefold(),
    }
    matched_rules: set[str] = set()
    matched_fields: set[str] = set()
    for rule in exclusion_rules:
        norm_rule = rule.strip()
        if not norm_rule:
            continue
        rule_cf = norm_rule.casefold()
        for field_name, field_val in fields.items():
            if field_val and rule_cf in field_val:
                matched_rules.add(norm_rule)
                matched_fields.add(field_name)
    excluded = bool(matched_rules)
    return {
        "excluded": excluded,
        "outcome": "excluded" if excluded else "included",
        "matched_rules": sorted(matched_rules),
        "matched_fields": sorted(matched_fields),
    }


def _compact_match_key(text: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]', "", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip().casefold()
    return cleaned


def _resolve_project_for_path(
    file_path: Path,
    *,
    root_dir: Path,
    projects_by_key: dict[str, _ProjectAccumulator],
    stats: SanitizationStats,
    extra_home_prefixes: Sequence[str],
    sibling_pn_cache: dict[Path, str | None] | None = None,
) -> tuple[str, str | None, str]:
    """Match a downloaded file to a canonical project ID, project number, and section."""
    rel = file_path.relative_to(root_dir)
    rel_parts = list(rel.parts)

    # 1. Check for crawler_manifest.json in any ancestor inside root_dir
    current_dir = file_path.parent
    while True:
        manifest_file = current_dir / "crawler_manifest.json"
        if manifest_file.is_file():
            try:
                manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
                if isinstance(manifest, Mapping):
                    tmp = _ProjectAccumulator()
                    tmp.merge_row(
                        manifest,
                        source_tag="crawler_manifest",
                        stats=stats,
                        extra_home_prefixes=extra_home_prefixes,
                    )
                    cid = tmp.canonical_id()
                    if cid not in projects_by_key:
                        projects_by_key[cid] = tmp
                    else:
                        projects_by_key[cid].merge_from(tmp)
                    section = _infer_section(*rel_parts)
                    return cid, projects_by_key[cid].project_number or None, section
            except (OSError, json.JSONDecodeError):
                pass
        if current_dir == root_dir or current_dir.parent == current_dir:
            break
        current_dir = current_dir.parent

    # 2. Match 11-digit project number in relative path components (filename first,
    #    skipping 64-char hex SHA-256 or UUID directory names that can accidentally
    #    contain 11 consecutive digits)
    for part in reversed(rel_parts):
        if _HEX64_RE.match(part) or _UUID_RE.match(part):
            continue
        m = _PROJECT_NUMBER_RE.search(part)
        if m:
            pn = m.group(1)
            cid = f"project-number:{pn}"
            if cid not in projects_by_key:
                acc = _ProjectAccumulator(project_number=pn)
                acc.source_inputs.add("downloads_dir")
                projects_by_key[cid] = acc
            section = _infer_section(*rel_parts)
            return cid, pn, section

    # 2b. Check sibling files under the same top-level project container (e.g.
    #     <project-uuid>/artifacts/<sha256>/<file>) for a shared 11-digit project number
    if len(rel_parts) >= 2:
        project_container = root_dir / rel_parts[0]
        if sibling_pn_cache is not None and project_container in sibling_pn_cache:
            cached_pn = sibling_pn_cache[project_container]
        else:
            found_pns: set[str] = set()
            for sibling in _iter_approved_files(project_container):
                sm = _PROJECT_NUMBER_RE.search(sibling.name)
                if sm:
                    found_pns.add(sm.group(1))
            cached_pn = sorted(found_pns)[0] if len(found_pns) == 1 else None
            if sibling_pn_cache is not None:
                sibling_pn_cache[project_container] = cached_pn
        if cached_pn:
            cid = f"project-number:{cached_pn}"
            if cid not in projects_by_key:
                acc = _ProjectAccumulator(project_number=cached_pn)
                acc.source_inputs.add("downloads_dir")
                projects_by_key[cid] = acc
            section = _infer_section(*rel_parts)
            return cid, cached_pn, section

    # 3. Match folder hints or sanitized project_name / search_name prefixes from crawl_report / xlsx
    for part in rel_parts[:-1]:
        part_key = _compact_match_key(part)
        for cid, acc in sorted(projects_by_key.items()):
            if part in acc.folder_hints:
                section = _infer_section(*rel_parts)
                return cid, acc.project_number or None, section
            if len(part_key) >= 12:
                for candidate_name in (acc.project_name, acc.search_name):
                    cand_key = _compact_match_key(candidate_name)
                    if cand_key and (
                        cand_key.startswith(part_key)
                        or part_key.startswith(cand_key[:80])
                    ):
                        section = _infer_section(*rel_parts)
                        return cid, acc.project_number or None, section

    # 4. Fallback: folder-level deterministic fingerprint
    folder_label = rel_parts[0] if len(rel_parts) > 1 else "unassigned_downloads"
    acc = _ProjectAccumulator(
        project_name=sanitize_text(
            folder_label, stats, extra_home_prefixes=extra_home_prefixes
        )
    )
    acc.source_inputs.add("downloads_dir")
    cid = acc.canonical_id()
    if cid not in projects_by_key:
        projects_by_key[cid] = acc
    section = _infer_section(*rel_parts)
    return cid, projects_by_key[cid].project_number or None, section


def _iter_approved_files(root_dir: Path) -> Iterable[Path]:
    """Deterministically yield regular files under root_dir without following escaping symlinks."""
    resolved_root = root_dir.resolve()
    stack: list[Path] = [resolved_root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        subdirs: list[Path] = []
        for entry in entries:
            name_cf = entry.name.casefold()
            if entry.is_symlink():
                # Never follow symlinks to protect custody boundaries
                continue
            if entry.is_dir():
                if entry.name == "__MACOSX" or any(
                    name_cf.startswith(prefix) for prefix in _SKIP_DIR_PREFIXES
                ):
                    continue
                subdirs.append(entry)
            elif entry.is_file():
                if (
                    name_cf in _SKIP_FILENAMES
                    or name_cf.startswith(".env")
                    or entry.name.startswith("._")
                    or name_cf.endswith(".log")
                ):
                    continue
                yield entry
        for sub in reversed(subdirs):
            stack.append(sub)


def build_di01_bundle(
    *,
    crawl_report_paths: Sequence[Path] = (),
    xlsx_paths: Sequence[Path] = (),
    downloads_dirs: Sequence[Path] = (),
    policy: InventoryPolicy | None = None,
    exclusion_rules: Sequence[str] = DEFAULT_EXCLUSION_RULES,
    progress: bool = False,
) -> tuple[list[dict[str, Any]], str]:
    """Build deterministic sanitized DI-01 JSONL records and summary Markdown."""
    active_policy = policy or InventoryPolicy()
    stats = SanitizationStats()

    all_input_paths = [
        *(Path(p).resolve() for p in crawl_report_paths),
        *(Path(p).resolve() for p in xlsx_paths),
        *(Path(p).resolve() for p in downloads_dirs),
    ]
    extra_home_prefixes = [str(p) for p in all_input_paths]

    projects_by_key: dict[str, _ProjectAccumulator] = {}

    for report_path in sorted((Path(p) for p in crawl_report_paths), key=str):
        _load_crawl_report(
            report_path,
            projects_by_key=projects_by_key,
            stats=stats,
            extra_home_prefixes=extra_home_prefixes,
        )

    for xlsx_path in sorted((Path(p) for p in xlsx_paths), key=str):
        _load_procurement_xlsx(
            xlsx_path,
            projects_by_key=projects_by_key,
            stats=stats,
            extra_home_prefixes=extra_home_prefixes,
        )

    occurrences: list[dict[str, Any]] = []
    sibling_pn_cache: dict[Path, str | None] = {}
    validation_cache: dict[
        tuple[str, str], tuple[str, str | None, str | None, int | None]
    ] = {}
    approved_entries: list[tuple[Path, Path]] = []
    for dl_dir in sorted((Path(p) for p in downloads_dirs), key=str):
        resolved_dir = dl_dir.resolve()
        for file_path in _iter_approved_files(resolved_dir):
            approved_entries.append((resolved_dir, file_path))

    total_top_files = len(approved_entries)
    for idx, (resolved_dir, file_path) in enumerate(approved_entries, start=1):
        if progress and (idx == 1 or idx % 25 == 0 or idx == total_top_files):
            print(
                f"[DI-01] Processed {idx}/{total_top_files} top-level files "
                f"(occurrences={len(occurrences)}, unique_validated={len(validation_cache)})",
                file=sys.stderr,
                flush=True,
            )
        cid, pn, inferred_section = _resolve_project_for_path(
            file_path,
            root_dir=resolved_dir,
            projects_by_key=projects_by_key,
            stats=stats,
            extra_home_prefixes=extra_home_prefixes,
            sibling_pn_cache=sibling_pn_cache,
        )
        acc = projects_by_key[cid]

        # Look up any matching file metadata hint from crawl_report
        source_label = ""
        target_key = inferred_section if inferred_section != "unknown" else "unassigned"
        for hint in acc.reported_file_hints:
            if hint.get("file_name") == file_path.name:
                source_label = hint.get("source_label") or source_label
                if hint.get("target_key"):
                    target_key = hint["target_key"]
                if inferred_section == "unknown" and hint.get("source_section"):
                    inferred_section = hint["source_section"]
                break

        try:
            file_size = file_path.stat().st_size
            if file_size > active_policy.max_input_bytes:
                # Do not read giant files into RAM; record bounded limit failure
                occurrences.append(
                    {
                        "record_type": "artifact_occurrence",
                        "schema_version": SCHEMA_VERSION,
                        "canonical_id": cid,
                        "project_number": pn,
                        "source_section": inferred_section,
                        "target_key": target_key,
                        "file_name": sanitize_text(file_path.name, stats),
                        "original_nested_filename": None,
                        "parent_archive_path": [],
                        "parent_archive_sha256": None,
                        "nesting_depth": 0,
                        "sha256": None,
                        "size_bytes": file_size,
                        "validation_status": "limit_exceeded",
                        "validated_format": None,
                        "validation_reason": "input_too_large",
                        "pdf_page_count": None,
                        "classification_label_only": {
                            "document_type": DocumentType.OTHER.value,
                            "document_phase": DocumentPhase.UNKNOWN.value,
                            "matched_markers": [],
                        },
                        "classification_context_aware": {
                            "document_type": DocumentType.OTHER.value,
                            "document_phase": DocumentPhase.UNKNOWN.value,
                            "matched_markers": [],
                        },
                        "known_failure_tags": ["archive_limit_exceeded"],
                    }
                )
                continue
            raw_bytes = file_path.read_bytes()
        except OSError:
            continue

        tree_records = inspect_archive_tree(
            raw_bytes,
            file_name=file_path.name,
            canonical_id=cid,
            project_number=pn,
            source_section=inferred_section,
            target_key=target_key,
            source_label=source_label,
            source_status_text=acc.source_status_text,
            project_state=acc.tracking_status or None,
            policy=active_policy,
            sanitization_stats=stats,
            validation_cache=validation_cache,
        )
        occurrences.extend(tree_records)

    # Sort occurrences deterministically
    occurrences.sort(
        key=lambda r: (
            str(r.get("canonical_id") or ""),
            str(r.get("source_section") or ""),
            str(r.get("target_key") or ""),
            str(r.get("file_name") or ""),
            str(r.get("original_nested_filename") or ""),
            int(r.get("nesting_depth") or 0),
            str(r.get("sha256") or ""),
        )
    )

    # Group occurrences by project and by SHA-256
    occ_by_project: dict[str, list[dict[str, Any]]] = defaultdict(list)
    occ_by_sha: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for occ in occurrences:
        occ_by_project[str(occ["canonical_id"])].append(occ)
        if occ.get("sha256"):
            occ_by_sha[str(occ["sha256"])].append(occ)

    # Build project records
    project_records: list[dict[str, Any]] = []
    for cid in sorted(projects_by_key.keys()):
        acc = projects_by_key[cid]
        proj_occs = occ_by_project.get(cid, [])
        top_level_occs = [o for o in proj_occs if o["nesting_depth"] == 0]
        valid_occs = [o for o in proj_occs if o["validation_status"] == "valid"]
        invalid_occs = [o for o in proj_occs if o["validation_status"] != "valid"]

        stage_info = _evaluate_stage_eligibility(
            acc.source_status_text, prelim_pricing_flag=acc.reported_prelim_pricing
        )
        excl_info = _evaluate_exclusions(
            project_name=acc.project_name or acc.search_name,
            agency=acc.agency,
            procurement_method=acc.procurement_method,
            exclusion_rules=exclusion_rules,
        )

        # Recompute artifact bucket using context-aware classifications of valid occurrences
        valid_doc_dicts = [
            {
                "document_type": o["classification_context_aware"]["document_type"],
                "document_phase": o["classification_context_aware"]["document_phase"],
            }
            for o in valid_occs
        ]
        recomputed_bucket = derive_artifact_bucket(documents=valid_doc_dicts).value

        # Aggregate project-level known_failure_tags
        proj_tags: set[str] = set(acc.reported_failure_tags)
        for o in proj_occs:
            proj_tags.update(o.get("known_failure_tags", ()))

        if excl_info["excluded"]:
            proj_tags.add("excluded_by_configured_rule")

        # Missing pricing detection
        has_valid_pricing = any(
            o["classification_context_aware"]["document_type"]
            == DocumentType.MID_PRICE.value
            or o["source_section"] == "mid_price"
            for o in valid_occs
        )
        pricing_target_failed = any(
            _infer_section(t) == "mid_price" for t in acc.reported_missing_targets
        )
        if pricing_target_failed or (
            bool(top_level_occs) and not has_valid_pricing and not excl_info["excluded"]
        ):
            proj_tags.add("missing_pricing_download")

        # False success with empty artifact (C1-A)
        has_empty = any(
            o.get("validation_reason") in {"empty", "empty_archive"} for o in proj_occs
        )
        if has_empty and (
            acc.reported_collection_status.casefold() == "succeeded"
            or acc.reported_tor_downloaded is True
        ):
            proj_tags.add("false_success_empty_artifact")

        # Valid files reported as no_artifact_evidence (C3)
        if (
            acc.reported_artifact_bucket == ArtifactBucket.NO_ARTIFACT_EVIDENCE.value
            and any(o["validation_status"] == "valid" for o in top_level_occs)
        ):
            proj_tags.add("no_artifact_evidence_with_valid_files")

        aliases = [
            {"alias_type": a_type, "alias_value": a_val}
            for a_type, a_val in build_project_aliases(
                project_number=acc.project_number,
                search_name=acc.search_name,
                detail_name=acc.project_name,
                organization_name=acc.agency,
                project_name=acc.project_name or acc.search_name,
                proposal_submission_date=acc.proposal_submission_date,
                budget_amount=acc.budget_thb,
            )
        ]

        keywords_sorted = sorted(acc.keywords)
        project_records.append(
            {
                "record_type": "project",
                "schema_version": SCHEMA_VERSION,
                "canonical_id": cid,
                "canonical_fingerprint": acc.canonical_fingerprint(),
                "project_number": acc.project_number or None,
                "aliases": aliases,
                "project_name": acc.project_name or acc.search_name or None,
                "keyword": keywords_sorted[0] if keywords_sorted else None,
                "keywords": keywords_sorted,
                "declared_site_year": acc.declared_site_year,
                "agency": acc.agency or None,
                "procurement_method": acc.procurement_method or None,
                "budget_thb": acc.budget_thb,
                "proposal_submission_date": acc.proposal_submission_date or None,
                "source_status_text": acc.source_status_text or None,
                "tracking_status": acc.tracking_status or None,
                "stage_eligibility": stage_info,
                "exclusion": excl_info,
                "artifact_bucket_reported": acc.reported_artifact_bucket or None,
                "artifact_bucket_recomputed": recomputed_bucket,
                "top_level_artifact_count": len(top_level_occs),
                "total_artifact_occurrence_count": len(proj_occs),
                "valid_artifact_count": len(valid_occs),
                "invalid_artifact_count": len(invalid_occs),
                "artifact_sha256s": sorted(
                    {str(o["sha256"]) for o in proj_occs if o.get("sha256")}
                ),
                "known_failure_tags": sorted(proj_tags),
                "source_inputs": sorted(acc.source_inputs),
            }
        )

    # Build deduplicated content records with full provenance
    dedup_records: list[dict[str, Any]] = []
    for sha in sorted(occ_by_sha.keys()):
        group = occ_by_sha[sha]
        first = group[0]
        sources = sorted(
            (
                {
                    "project_canonical_id": o["canonical_id"],
                    "project_number": o["project_number"],
                    "section": o["source_section"],
                    "target_key": o["target_key"],
                    "filename": o["file_name"],
                    "original_nested_filename": o["original_nested_filename"],
                    "parent_archive_path": list(o["parent_archive_path"]),
                    "nesting_depth": o["nesting_depth"],
                }
                for o in group
            ),
            key=lambda s: (
                str(s["project_canonical_id"] or ""),
                str(s["section"] or ""),
                str(s["target_key"] or ""),
                str(s["filename"] or ""),
                str(s["original_nested_filename"] or ""),
                int(s["nesting_depth"] or 0),
            ),
        )
        unique_projects = sorted({str(s["project_canonical_id"]) for s in sources})
        dedup_records.append(
            {
                "record_type": "deduplicated_content",
                "schema_version": SCHEMA_VERSION,
                "sha256": sha,
                "size_bytes": first["size_bytes"],
                "validation_status": first["validation_status"],
                "validated_format": first["validated_format"],
                "validation_reason": first["validation_reason"],
                "occurrence_count": len(sources),
                "unique_project_count": len(unique_projects),
                "is_duplicate": len(sources) > 1,
                "sources": sources,
            }
        )

    # Compute summary metrics
    total_hashed_occ = sum(r["occurrence_count"] for r in dedup_records)
    unique_sha_count = len(dedup_records)
    duplicate_occ_count = total_hashed_occ - unique_sha_count
    duplicate_ratio = (
        round(duplicate_occ_count / total_hashed_occ, 4)
        if total_hashed_occ > 0
        else 0.0
    )

    failure_counter: Counter[str] = Counter()
    failure_samples: dict[str, list[str]] = defaultdict(list)
    for proj in project_records:
        for tag in proj["known_failure_tags"]:
            failure_counter[tag] += 1
            if len(failure_samples[tag]) < 5:
                failure_samples[tag].append(proj["canonical_id"])

    file_type_counter: Counter[str] = Counter()
    valid_by_type: Counter[str] = Counter()
    invalid_by_reason: Counter[str] = Counter()
    for occ in occurrences:
        ext = Path(occ["file_name"]).suffix.casefold().lstrip(".") or "no_ext"
        fmt_key = occ["validated_format"] or f"invalid:{ext}"
        file_type_counter[fmt_key] += 1
        if occ["validation_status"] == "valid":
            valid_by_type[occ["validated_format"] or ext] += 1
        else:
            invalid_by_reason[occ["validation_reason"] or "unknown"] += 1

    stage_counter = Counter(p["stage_eligibility"]["outcome"] for p in project_records)
    excl_rule_counter: Counter[str] = Counter()
    excl_budget_by_rule: dict[str, float] = defaultdict(float)
    for p in project_records:
        for rule in p["exclusion"]["matched_rules"]:
            excl_rule_counter[rule] += 1
            if p["budget_thb"] is not None:
                excl_budget_by_rule[rule] += float(p["budget_thb"])

    cls_context_counter = Counter(
        f"{o['classification_context_aware']['document_type']}+{o['classification_context_aware']['document_phase']}"
        for o in occurrences
    )
    cls_conflict_count = sum(
        1
        for o in occurrences
        if "label_context_classification_conflict" in o["known_failure_tags"]
    )

    metadata_record: dict[str, Any] = {
        "record_type": "bundle_metadata",
        "schema_version": SCHEMA_VERSION,
        "tool_version": TOOL_VERSION,
        "policy": asdict(active_policy),
        "exclusion_rules": list(exclusion_rules),
        "input_counts": {
            "crawl_reports": len(crawl_report_paths),
            "xlsx_files": len(xlsx_paths),
            "downloads_dirs": len(downloads_dirs),
        },
        "counts": {
            "projects": len(project_records),
            "stage_eligible_projects": sum(
                1 for p in project_records if p["stage_eligibility"]["eligible"] is True
            ),
            "excluded_projects": sum(
                1 for p in project_records if p["exclusion"]["excluded"] is True
            ),
            "artifact_occurrences": len(occurrences),
            "hashed_occurrences": total_hashed_occ,
            "unique_sha256_contents": unique_sha_count,
            "duplicate_occurrences": duplicate_occ_count,
            "duplicate_ratio": duplicate_ratio,
            "valid_occurrences": sum(
                1 for o in occurrences if o["validation_status"] == "valid"
            ),
            "invalid_occurrences": sum(
                1 for o in occurrences if o["validation_status"] != "valid"
            ),
            "classification_conflicts": cls_conflict_count,
        },
        "counts_by_failure_category": dict(sorted(failure_counter.items())),
        "counts_by_file_type": dict(sorted(file_type_counter.items())),
        "counts_by_validation_reason": dict(sorted(invalid_by_reason.items())),
        "counts_by_stage_eligibility": dict(sorted(stage_counter.items())),
        "counts_by_exclusion_rule": dict(sorted(excl_rule_counter.items())),
        "sanitization_stats": stats.to_dict(),
    }

    all_records = [metadata_record, *project_records, *occurrences, *dedup_records]
    # Final deep sanitization pass over every record
    sanitized_records = [
        sanitize_value(rec, stats, extra_home_prefixes=extra_home_prefixes)
        for rec in all_records
    ]
    # Update stats in metadata record after final pass
    sanitized_records[0]["sanitization_stats"] = stats.to_dict()

    summary_md = _render_summary_markdown(
        metadata=sanitized_records[0],
        failure_samples=failure_samples,
        valid_by_type=valid_by_type,
        excl_budget_by_rule=excl_budget_by_rule,
        cls_context_counter=cls_context_counter,
        dedup_records=dedup_records,
    )

    # Fail-closed leak verification before returning
    jsonl_preview = "\n".join(
        json.dumps(r, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for r in sanitized_records
    )
    verify_no_leaks(jsonl_preview, extra_forbidden_literals=extra_home_prefixes)
    verify_no_leaks(summary_md, extra_forbidden_literals=extra_home_prefixes)

    return sanitized_records, summary_md


def _render_summary_markdown(
    *,
    metadata: Mapping[str, Any],
    failure_samples: Mapping[str, list[str]],
    valid_by_type: Counter[str],
    excl_budget_by_rule: Mapping[str, float],
    cls_context_counter: Counter[str],
    dedup_records: Sequence[Mapping[str, Any]],
) -> str:
    counts = metadata["counts"]
    san = metadata["sanitization_stats"]
    lines: list[str] = [
        "# DI-01 Sanitized Historical Procurement Inventory Summary",
        "",
        f"- **Schema version:** `{metadata['schema_version']}`",
        f"- **Tool version:** `{metadata['tool_version']}`",
        f"- **Inputs processed:** {metadata['input_counts']['crawl_reports']} crawl report(s), "
        f"{metadata['input_counts']['xlsx_files']} Excel index file(s), "
        f"{metadata['input_counts']['downloads_dirs']} download folder(s)",
        "",
        "## 1. Overview Metrics",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Unique canonical projects | {counts['projects']} |",
        f"| Stage-eligible projects | {counts['stage_eligible_projects']} |",
        f"| Excluded by configured rules | {counts['excluded_projects']} |",
        f"| Total artifact occurrences (incl. nested members) | {counts['artifact_occurrences']} |",
        f"| Valid artifact occurrences | {counts['valid_occurrences']} |",
        f"| Invalid / limit-exceeded occurrences | {counts['invalid_occurrences']} |",
        f"| Unique SHA-256 content hashes | {counts['unique_sha256_contents']} |",
        f"| Duplicate occurrences | {counts['duplicate_occurrences']} |",
        f"| Duplicate ratio (`duplicates / hashed`) | {counts['duplicate_ratio']:.4f} ({counts['duplicate_ratio'] * 100:.2f}%) |",
        f"| Label-only vs. context classification conflicts | {counts['classification_conflicts']} |",
        "",
        "## 2. Counts by Failure Category",
        "",
        "| Failure Category | Project Count | Representative Canonical IDs |",
        "|---|---:|---|",
    ]
    fail_counts = metadata["counts_by_failure_category"]
    if fail_counts:
        for category, count in sorted(
            fail_counts.items(), key=lambda kv: (-kv[1], kv[0])
        ):
            samples = ", ".join(f"`{s}`" for s in failure_samples.get(category, ()))
            lines.append(f"| `{category}` | {count} | {samples or '—'} |")
    else:
        lines.append("| *(none)* | 0 | — |")

    lines.extend(
        [
            "",
            "## 3. Counts by File Type & Validation Outcome",
            "",
            "| File Type / Bucket | Occurrence Count |",
            "|---|---:|",
        ]
    )
    ft_counts = metadata["counts_by_file_type"]
    if ft_counts:
        for ftype, count in sorted(ft_counts.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"| `{ftype}` | {count} |")
    else:
        lines.append("| *(none)* | 0 |")

    lines.extend(
        [
            "",
            "### Invalid / Limit-Exceeded Validation Reasons",
            "",
            "| Validation Reason | Occurrence Count |",
            "|---|---:|",
        ]
    )
    reason_counts = metadata["counts_by_validation_reason"]
    if reason_counts:
        for reason, count in sorted(
            reason_counts.items(), key=lambda kv: (-kv[1], kv[0])
        ):
            lines.append(f"| `{reason}` | {count} |")
    else:
        lines.append("| *(none)* | 0 |")

    lines.extend(
        [
            "",
            "## 4. Stage Eligibility & Configured Exclusion Outcomes",
            "",
            "| Stage Eligibility Outcome | Project Count |",
            "|---|---:|",
        ]
    )
    for outcome, count in sorted(
        metadata["counts_by_stage_eligibility"].items(), key=lambda kv: (-kv[1], kv[0])
    ):
        lines.append(f"| `{outcome}` | {count} |")

    lines.extend(
        [
            "",
            "| Matched Exclusion Rule | Project Count | Combined Budget (THB) |",
            "|---|---:|---:|",
        ]
    )
    excl_counts = metadata["counts_by_exclusion_rule"]
    if excl_counts:
        for rule, count in sorted(excl_counts.items(), key=lambda kv: (-kv[1], kv[0])):
            budget_sum = excl_budget_by_rule.get(rule, 0.0)
            lines.append(f"| `{rule}` | {count} | {budget_sum:,.2f} |")
    else:
        lines.append("| *(none)* | 0 | 0.00 |")

    lines.extend(
        [
            "",
            "## 5. Context-Aware Classification Distribution",
            "",
            "| `document_type+document_phase` | Occurrence Count |",
            "|---|---:|",
        ]
    )
    if cls_context_counter:
        for label, count in sorted(
            cls_context_counter.items(), key=lambda kv: (-kv[1], kv[0])
        ):
            lines.append(f"| `{label}` | {count} |")
    else:
        lines.append("| *(none)* | 0 |")

    lines.extend(
        [
            "",
            "## 6. Deduplication Highlights",
            "",
            "| SHA-256 (prefix) | Format | Size (bytes) | Occurrences | Unique Projects |",
            "|---|---|---:|---:|---:|",
        ]
    )
    dups = [d for d in dedup_records if d["is_duplicate"]]
    dups.sort(key=lambda d: (-int(d["occurrence_count"]), str(d["sha256"])))
    if dups:
        for d in dups[:15]:
            fmt = d["validated_format"] or d["validation_reason"] or "unknown"
            lines.append(
                f"| `{str(d['sha256'])[:12]}` | `{fmt}` | {d['size_bytes']} | "
                f"{d['occurrence_count']} | {d['unique_project_count']} |"
            )
    else:
        lines.append("| *(no duplicate SHA-256 contents detected)* | — | 0 | 0 | 0 |")

    lines.extend(
        [
            "",
            "## 7. Sanitization Gate Report",
            "",
            "| Redaction Category | Count |",
            "|---|---:|",
        ]
    )
    for k, v in sorted(san.items()):
        lines.append(f"| `{k}` | {v} |")
    lines.append("")
    return "\n".join(lines)


def _atomic_write_text(dest: Path, content: str) -> None:
    """Atomically write UTF-8 text via sibling temp file and os.replace."""
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=dest.parent,
            prefix=f".{dest.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            fh.write(content)
            tmp_path = Path(fh.name)
        os.replace(tmp_path, dest)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def write_di01_outputs(
    *,
    output_dir: Path,
    records: Sequence[Mapping[str, Any]],
    summary_md: str,
) -> tuple[Path, Path]:
    """Write ``di01_bundle.jsonl`` and ``di01_summary.md`` atomically to output_dir."""
    out_dir = Path(output_dir)
    jsonl_body = (
        "\n".join(
            json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            for rec in records
        )
        + "\n"
    )
    verify_no_leaks(jsonl_body)
    verify_no_leaks(summary_md)

    out_dir.mkdir(parents=True, exist_ok=True)
    bundle_path = out_dir / "di01_bundle.jsonl"
    summary_path = out_dir / "di01_summary.md"
    _atomic_write_text(bundle_path, jsonl_body)
    _atomic_write_text(summary_path, summary_md)
    return bundle_path, summary_path


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "DI-01 (COL-01): Build a sanitized, deterministic historical procurement "
            "evaluation dataset from approved local exports."
        )
    )
    parser.add_argument(
        "--crawl-report",
        action="append",
        default=[],
        type=Path,
        help="Path to an approved crawl_report.json (or .jsonl). Repeatable.",
    )
    parser.add_argument(
        "--xlsx",
        action="append",
        default=[],
        type=Path,
        help="Path to a sanitized procurement_index.xlsx / project_list.xlsx. Repeatable.",
    )
    parser.add_argument(
        "--downloads-dir",
        action="append",
        default=[],
        type=Path,
        help="Path to an approved downloaded ZIP/PDF archive folder. Repeatable.",
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        type=Path,
        help=(
            "Destination directory for di01_bundle.jsonl and di01_summary.md. "
            "For real historical runs, MUST point to an untracked private directory outside git."
        ),
    )
    parser.add_argument(
        "--max-depth",
        type=int,
        default=3,
        help="Maximum ZIP recursion depth (default: 3).",
    )
    parser.add_argument(
        "--max-members",
        type=int,
        default=256,
        help="Maximum members inspected per archive (default: 256).",
    )
    parser.add_argument(
        "--max-total-members",
        type=int,
        default=1024,
        help="Maximum total nested members per root archive (default: 1024).",
    )
    parser.add_argument(
        "--max-expanded-bytes",
        type=int,
        default=128 * 1024 * 1024,
        help="Maximum total expanded bytes per root archive (default: 128 MiB).",
    )
    parser.add_argument(
        "--max-compression-ratio",
        type=float,
        default=200.0,
        help="Maximum allowed ZIP compression ratio (default: 200.0).",
    )
    parser.add_argument(
        "--exclude-rule",
        action="append",
        default=None,
        help="Override configured exclusion rules (repeatable).",
    )
    parser.add_argument(
        "--progress",
        action="store_true",
        help="Emit sanitized file-count progress updates to stderr.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if not (args.crawl_report or args.xlsx or args.downloads_dir):
        print(
            "Error: provide at least one of --crawl-report, --xlsx, or --downloads-dir.",
            file=sys.stderr,
        )
        return 2

    policy = InventoryPolicy(
        max_recursion_depth=args.max_depth,
        max_members_per_archive=args.max_members,
        max_total_members_per_root=args.max_total_members,
        max_expanded_bytes_per_root=args.max_expanded_bytes,
        max_compression_ratio=args.max_compression_ratio,
    )
    rules = tuple(args.exclude_rule) if args.exclude_rule else DEFAULT_EXCLUSION_RULES

    records, summary_md = build_di01_bundle(
        crawl_report_paths=args.crawl_report,
        xlsx_paths=args.xlsx,
        downloads_dirs=args.downloads_dir,
        policy=policy,
        exclusion_rules=rules,
        progress=args.progress,
    )
    bundle_path, summary_path = write_di01_outputs(
        output_dir=args.output_dir,
        records=records,
        summary_md=summary_md,
    )
    meta = records[0]["counts"]
    print(
        f"DI-01 bundle written: {bundle_path.name} ({len(records)} records, "
        f"{meta['projects']} projects, {meta['artifact_occurrences']} occurrences, "
        f"{meta['unique_sha256_contents']} unique SHA-256) and {summary_path.name}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
