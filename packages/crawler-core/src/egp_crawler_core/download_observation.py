"""Playwright-free event-first download observation, budget, and conflict resolution contracts."""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from egp_crawler_core.document_collection import (
    CapturedArtifact,
    _SANITIZE_BEARER_RE,
    _SANITIZE_DIGEST_RE,
    _SANITIZE_SCHEME_RE,
    _SANITIZE_USERINFO_RE,
    _UNSAFE_EVIDENCE_VALUE_RE,
    _redact_secret_assignments,
    _safe_truncate_at_token_boundary,
    sanitize_failure_reason,
    sanitize_provenance_text,
)
from egp_crawler_core.rate_limiter import CircuitOpenError
from egp_document_classifier import (
    has_draft_tor_markers,
    has_invitation_markers,
    has_mid_price_markers,
    has_public_hearing_markers,
    has_tor_markers,
)
from egp_document_classifier.artifact_validation import (
    FORMAT_REASONS,
    ArtifactValidationError,
)

MAX_ACQUISITION_ATTEMPTS = 3
MAX_MODAL_NESTING_DEPTH = 4
MAX_DOWNLOAD_REDIRECTS = 5

ALLOWED_CHANNEL_KINDS = frozenset(
    {
        "native_download",
        "popup_download",
        "response",
        "popup_response",
        "browser_fetch",
        "content_page",
        "popup_viewer",
        "modal_view",
        "missing_file_modal",
        "unattributed",
    }
)
ALLOWED_ATTRIBUTIONS = frozenset(
    {
        "attributable",
        "unattributable_background",
        "late_cancelled_attempt",
    }
)

_CHANNEL_PRECEDENCE: dict[str, int] = {
    "native_download": 0,
    "popup_download": 1,
    "response": 2,
    "popup_response": 3,
    "browser_fetch": 4,
    "content_page": 5,
    "popup_viewer": 6,
    "modal_view": 7,
    "missing_file_modal": 8,
    "unattributed": 9,
}

_REASON_PRECEDENCE: dict[str, int] = {
    "lease_lost": 0,
    "circuit_open": 1,
    "disallowed_download_url": 2,
    "quiescence_unproven": 3,
    "ambiguous_channel_conflict": 4,
    "source_missing": 5,
    "input_too_large": 6,
    "extension_mismatch": 7,
    "unsupported_format": 8,
    "unsupported_legacy_format": 9,
    "unsupported_compression": 10,
    "encrypted_archive": 11,
    "encrypted_pdf": 12,
    "pdf_page_limit": 13,
    "entry_limit": 14,
    "member_limit": 15,
    "expansion_limit": 16,
    "compression_ratio": 17,
    "download_failed": 20,
    "save_as_failed": 21,
    "timeout": 22,
    "attempts_exhausted": 23,
    "corrupt_archive": 30,
    "corrupt_pdf": 31,
    "malformed_pdf": 32,
    "empty": 40,
    "error_payload": 41,
    "response_body_unavailable": 90,
}

_NON_RETRYABLE_REASONS = frozenset(
    {
        "source_missing",
        "disallowed_download_url",
        "lease_lost",
        "circuit_open",
        "quiescence_unproven",
        "input_too_large",
        "extension_mismatch",
        "unsupported_format",
        "unsupported_legacy_format",
        "unsupported_compression",
        "encrypted_archive",
        "encrypted_pdf",
        "pdf_page_limit",
        "entry_limit",
        "member_limit",
        "expansion_limit",
        "compression_ratio",
    }
)

_VALIDATION_REASONS = frozenset(FORMAT_REASONS) | frozenset({"invalid_input"})

_ALLOWED_EVIDENCE_KEYS = frozenset(
    {
        "obligation_key",
        "attempt_id",
        "attempt_number",
        "target_key",
        "channel",
        "attribution",
        "status",
        "failure_reason",
        "size_bytes",
        "sha256",
        "file_name",
        "child_obligation_key",
        "valid",
        "channels",
        "unbound_channels",
        "quarantined_digests",
    }
)

_URL_SCHEME_RE = _SANITIZE_SCHEME_RE
_PROTO_REL_URL_RE = re.compile(r"(?:^|(?<=[\s(\[\"'=:,]))//[^\s)\]}\"']*")
_AUTH_HEADER_RE = re.compile(
    r"\b(?:authorization|cookie|set-cookie)\s*:.*$", flags=re.IGNORECASE
)
_BEARER_TOKEN_RE = _SANITIZE_BEARER_RE
_DIGEST_AUTH_RE = _SANITIZE_DIGEST_RE
_USERINFO_RE = _SANITIZE_USERINFO_RE
_QUERY_OR_PARAM_RE = re.compile(r"(?:;[^/\s?#]*|[?#]\S*)")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_GENERIC_STEMS = frozenset(
    {"", "file", "download", "document", "artifact", "blob", "tor"}
)


class AcquisitionCancelledError(TimeoutError):
    """Raised when cooperative lease-loss / cancellation stops download acquisition."""


class AcquisitionDeadlineExceededError(TimeoutError):
    """Raised when the shared acquisition monotonic deadline expires."""


class AttemptBudgetExhaustedError(RuntimeError):
    """Raised when an obligation exhausts its bounded acquisition attempt budget."""


class DownloadAcquisitionError(ArtifactValidationError):
    """Typed native-download transfer error preserving download_failed/save_as_failed reasons."""

    def __init__(self, reason: str) -> None:
        super().__init__("validation_failed")
        normalized = str(reason or "").strip() or "download_failed"
        self.reason = normalized
        ValueError.__init__(self, normalized)


def sanitize_evidence_text(value: object, *, maximum: int = 128) -> str:
    """Return bounded, control-character-free text with URLs, auth, cookies, and query strings stripped."""
    if value is None:
        return ""
    raw = str(value)
    cleaned = _CONTROL_CHAR_RE.sub(" ", raw)
    cleaned = _AUTH_HEADER_RE.sub("<redacted>", cleaned)
    cleaned = _URL_SCHEME_RE.sub("<url_redacted>", cleaned)
    cleaned = _PROTO_REL_URL_RE.sub("<url_redacted>", cleaned)
    cleaned = _USERINFO_RE.sub("<redacted>", cleaned)
    cleaned = _redact_secret_assignments(cleaned, replacement="<redacted>")
    cleaned = _DIGEST_AUTH_RE.sub("<redacted>", cleaned)
    cleaned = _BEARER_TOKEN_RE.sub("<redacted>", cleaned)
    cleaned = _QUERY_OR_PARAM_RE.sub("", cleaned)
    if _UNSAFE_EVIDENCE_VALUE_RE.search(cleaned):
        cleaned = _UNSAFE_EVIDENCE_VALUE_RE.sub("<redacted>", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > maximum:
        return cleaned[:maximum].rstrip()
    return cleaned


def sanitize_url_for_log(url: str | None, *, maximum: int = 160) -> str:
    """Return scheme://host/path without credentials, path params, query, or fragment."""
    if not url:
        return ""
    raw = _CONTROL_CHAR_RE.sub("", str(url)).strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
    except Exception:
        return ""
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        return scheme if scheme in {"blob", "about", "data"} else ""
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return ""
    port_suffix = ""
    try:
        if parsed.port is not None:
            port_suffix = f":{parsed.port}"
    except ValueError:
        return ""
    clean_path_segments: list[str] = []
    for segment in (parsed.path or "").split("/"):
        stripped = segment.split(";", 1)[0]
        if stripped:
            clean_path_segments.append(stripped)
    path_str = "/" + "/".join(clean_path_segments) if clean_path_segments else ""
    rendered = f"{scheme}://{host}{port_suffix}{path_str}"
    return rendered[:maximum]


def typed_failure_reason(exc: BaseException) -> str:
    """Map an exception to a bounded, non-sensitive typed failure reason code."""
    if isinstance(exc, ArtifactValidationError):
        return sanitize_failure_reason(exc.reason, maximum=64) or "invalid_input"
    if isinstance(exc, AcquisitionCancelledError):
        return "lease_lost"
    if isinstance(exc, AcquisitionDeadlineExceededError):
        return "timeout"
    if isinstance(exc, AttemptBudgetExhaustedError):
        return "attempts_exhausted"
    if isinstance(exc, CircuitOpenError):
        return "circuit_open"
    cls_name = type(exc).__name__
    if cls_name == "KnownMissingFileModal":
        return "source_missing"
    if isinstance(exc, TimeoutError) or cls_name == "PlaywrightTimeout":
        return "timeout"
    return "document_target_failed"


def _is_explicit_filename(name: str | None) -> bool:
    if not name:
        return False
    base = Path(name).name.strip()
    if not base:
        return False
    stem = Path(base).stem.strip().casefold()
    return stem not in _GENERIC_STEMS and bool(Path(base).suffix)


def _sanitized_basename(name: str | None) -> str | None:
    if not name:
        return None
    base = sanitize_evidence_text(Path(str(name)).name, maximum=100)
    return base or None


def freeze_evidence_value(value: object, *, field_key: str | None = None) -> object:
    """Recursively validate and convert allowlisted evidence into deeply immutable tuples."""
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, str):
        if field_key == "failure_reason":
            return sanitize_failure_reason(value, maximum=64)
        return sanitize_evidence_text(value, maximum=128)
    if isinstance(value, Mapping):
        items: list[tuple[str, object]] = []
        for raw_key in sorted(value.keys(), key=str):
            key = str(raw_key)
            if key not in _ALLOWED_EVIDENCE_KEYS:
                raise ValueError(f"disallowed_evidence_field:{key}")
            items.append((key, freeze_evidence_value(value[raw_key], field_key=key)))
        return ("__map__", tuple(items))
    if isinstance(value, list | tuple):
        return (
            "__seq__",
            tuple(freeze_evidence_value(item, field_key=field_key) for item in value),
        )
    raise ValueError("invalid_evidence_value_type")


def thaw_evidence_value(value: object) -> object:
    """Materialize fresh mutable dict/list copies from frozen evidence tuples."""
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, tuple) and len(value) == 2:
        tag, payload = value
        if tag == "__map__":
            return {k: thaw_evidence_value(v) for k, v in payload}
        if tag == "__seq__":
            return [thaw_evidence_value(item) for item in payload]
    return value


@dataclass(frozen=True, slots=True)
class AttemptIdentity:
    """Distinct identity for one click/acquisition attempt on a declared obligation."""

    obligation_key: str
    target_key: str
    attempt_id: str
    attempt_number: int

    def __post_init__(self) -> None:
        if not self.obligation_key.strip() or len(self.obligation_key) > 128:
            raise ValueError("invalid_obligation_key")
        if not self.target_key.strip() or len(self.target_key) > 128:
            raise ValueError("invalid_target_key")
        if not self.attempt_id.strip() or len(self.attempt_id) > 128:
            raise ValueError("invalid_attempt_id")
        if self.attempt_number < 1:
            raise ValueError("invalid_attempt_number")


class AcquisitionBudget:
    """Shared monotonic deadline, cooperative cancellation, and independent per-obligation counters."""

    def __init__(
        self,
        *,
        deadline_monotonic: float,
        max_attempts: int = MAX_ACQUISITION_ATTEMPTS,
        cancellation_event: threading.Event | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        self._deadline_monotonic = float(deadline_monotonic)
        self._max_attempts = int(max_attempts)
        self._cancellation_event = cancellation_event
        self._clock = clock
        self._attempts_by_obligation: dict[str, int] = {}

    @property
    def deadline_monotonic(self) -> float:
        return self._deadline_monotonic

    @property
    def max_attempts(self) -> int:
        return self._max_attempts

    def is_cancelled(self) -> bool:
        return bool(
            self._cancellation_event is not None and self._cancellation_event.is_set()
        )

    def remaining_seconds(self) -> float:
        return max(0.0, self._deadline_monotonic - float(self._clock()))

    def is_expired(self) -> bool:
        return self.is_cancelled() or self.remaining_seconds() <= 0.0

    def check_active(self) -> None:
        if self.is_cancelled():
            raise AcquisitionCancelledError("lease_lost")
        if self.remaining_seconds() <= 0.0:
            raise AcquisitionDeadlineExceededError("timeout")

    def bounded_timeout_seconds(self, requested_s: float) -> float:
        self.check_active()
        return max(0.0, min(float(requested_s), self.remaining_seconds()))

    def attempts_used(self, obligation_key: str) -> int:
        return self._attempts_by_obligation.get(obligation_key, 0)

    def can_start_attempt(self, obligation_key: str) -> bool:
        return (
            not self.is_expired()
            and self.attempts_used(obligation_key) < self._max_attempts
        )

    def start_attempt(self, obligation_key: str, *, target_key: str) -> AttemptIdentity:
        self.check_active()
        used = self.attempts_used(obligation_key)
        if used >= self._max_attempts:
            raise AttemptBudgetExhaustedError("attempts_exhausted")
        attempt_number = used + 1
        self._attempts_by_obligation[obligation_key] = attempt_number
        safe_obligation = (
            sanitize_evidence_text(obligation_key, maximum=110) or "obligation"
        )
        safe_target = sanitize_evidence_text(target_key, maximum=128) or safe_obligation
        return AttemptIdentity(
            obligation_key=safe_obligation,
            target_key=safe_target,
            attempt_id=f"{safe_obligation}:a{attempt_number}",
            attempt_number=attempt_number,
        )


@dataclass(frozen=True, slots=True)
class ChannelObservation:
    """One observed transfer/DOM channel signal bound to an attempt."""

    obligation_key: str
    attempt_id: str
    channel: str
    attribution: str
    valid: bool
    sha256: str | None = None
    size_bytes: int | None = None
    file_name: str | None = None
    child_obligation_key: str | None = None
    failure_reason: str | None = None
    artifact: CapturedArtifact | None = None

    def __post_init__(self) -> None:
        if self.channel not in ALLOWED_CHANNEL_KINDS:
            raise ValueError(f"invalid_channel:{self.channel}")
        if self.attribution not in ALLOWED_ATTRIBUTIONS:
            raise ValueError(f"invalid_attribution:{self.attribution}")
        if self.valid:
            if self.artifact is None or not self.sha256:
                raise ValueError(
                    "valid_observation_requires_validated_artifact_and_sha256"
                )
            if self.artifact.sha256.casefold() != self.sha256.casefold():
                raise ValueError("observation_digest_mismatch")

    def sort_key(self) -> tuple[object, ...]:
        art = self.artifact
        return (
            _CHANNEL_PRECEDENCE.get(self.channel, 99),
            self.attribution,
            0 if self.valid else 1,
            self.child_obligation_key or "",
            (self.sha256 or "").casefold(),
            self.size_bytes if self.size_bytes is not None else -1,
            _sanitized_basename(self.file_name) or "",
            (art.file_name if art is not None else ""),
            (art.original_file_name if art is not None else ""),
            (art.parent_section_label if art is not None else ""),
            (art.source_target_key if art is not None else ""),
            (art.source_label if art is not None else ""),
            (art.observed_phase_context if art is not None else ""),
            (art.source_status_text if art is not None else ""),
            (art.source_page_text if art is not None else ""),
            (
                str(art.project_state)
                if art is not None and art.project_state is not None
                else ""
            ),
            self.failure_reason or "",
            self.obligation_key,
            self.attempt_id,
        )

    def to_sanitized_dict(self) -> dict[str, object]:
        return {
            "obligation_key": sanitize_evidence_text(self.obligation_key, maximum=128),
            "attempt_id": sanitize_evidence_text(self.attempt_id, maximum=128),
            "channel": self.channel,
            "attribution": self.attribution,
            "valid": self.valid,
            "sha256": self.sha256.casefold() if self.sha256 else None,
            "size_bytes": self.size_bytes,
            "file_name": _sanitized_basename(self.file_name),
            "child_obligation_key": (
                sanitize_evidence_text(self.child_obligation_key, maximum=128)
                if self.child_obligation_key is not None
                else None
            ),
            "failure_reason": (
                sanitize_failure_reason(self.failure_reason, maximum=64)
                if self.failure_reason is not None
                else None
            ),
        }


@dataclass(frozen=True, slots=True)
class AttemptEvidence:
    """Allowlisted, sanitized, immutable evidence summary for one acquisition attempt."""

    obligation_key: str
    target_key: str
    attempt_id: str
    attempt_number: int
    status: str
    failure_reason: str | None
    channels: tuple[ChannelObservation, ...]
    unbound_channels: tuple[ChannelObservation, ...] = ()
    quarantined_digests: tuple[str, ...] = ()

    def to_sanitized_dict(self) -> dict[str, object]:
        return {
            "obligation_key": sanitize_evidence_text(self.obligation_key, maximum=128),
            "target_key": sanitize_evidence_text(self.target_key, maximum=128),
            "attempt_id": sanitize_evidence_text(self.attempt_id, maximum=128),
            "attempt_number": self.attempt_number,
            "status": self.status,
            "failure_reason": (
                sanitize_failure_reason(self.failure_reason, maximum=64)
                if self.failure_reason is not None
                else None
            ),
            "channels": [obs.to_sanitized_dict() for obs in self.channels],
            "unbound_channels": [
                obs.to_sanitized_dict() for obs in self.unbound_channels
            ],
            "quarantined_digests": list(self.quarantined_digests),
        }


@dataclass(frozen=True, slots=True)
class ResolvedChildOutcome:
    """Terminal or per-attempt resolution for one logical obligation (parent or declared child)."""

    obligation_key: str
    status: str
    reason: str | None
    retryable: bool
    artifact: CapturedArtifact | None
    channels: tuple[ChannelObservation, ...]
    quarantined_digests: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ChannelResolution:
    """Deterministic, order-independent resolution of all observations for one attempt."""

    status: str
    reason: str | None
    retryable: bool
    resolved_children: tuple[ResolvedChildOutcome, ...]
    quarantined_digests: tuple[str, ...]
    evidence: AttemptEvidence

    @property
    def artifacts(self) -> tuple[CapturedArtifact, ...]:
        return tuple(
            child.artifact
            for child in self.resolved_children
            if child.artifact is not None
        )


def _select_deterministic_winner(
    valid_obs: Sequence[ChannelObservation],
) -> ChannelObservation:
    return min(
        valid_obs,
        key=lambda obs: (
            _CHANNEL_PRECEDENCE.get(obs.channel, 99),
            0 if _is_explicit_filename(obs.file_name) else 1,
            _sanitized_basename(obs.file_name) or "",
            (obs.artifact.file_name if obs.artifact is not None else ""),
            (obs.artifact.original_file_name if obs.artifact is not None else ""),
            (obs.artifact.parent_section_label if obs.artifact is not None else ""),
            (obs.artifact.source_target_key if obs.artifact is not None else ""),
            (obs.artifact.source_label if obs.artifact is not None else ""),
            (obs.artifact.observed_phase_context if obs.artifact is not None else ""),
            (obs.artifact.source_status_text if obs.artifact is not None else ""),
            (obs.artifact.source_page_text if obs.artifact is not None else ""),
            (
                str(obs.artifact.project_state)
                if obs.artifact is not None and obs.artifact.project_state is not None
                else ""
            ),
            (obs.sha256 or "").casefold(),
            obs.size_bytes if obs.size_bytes is not None else -1,
            obs.obligation_key,
            obs.attempt_id,
        ),
    )


_CANONICAL_TYPE_MARKERS: tuple[tuple[str, str], ...] = (
    ("tor", "เอกสารประกวดราคา"),
    ("mid_price", "ประกาศราคากลาง"),
    ("invitation", "ประกาศเชิญชวน"),
)
_PAGE_HEARING_MARKERS: tuple[str, ...] = (
    "ประชาพิจารณ์",
    "รับฟังคำวิจารณ์",
    "รับฟังความคิดเห็น",
    "hearing",
)


def _has_page_hearing_or_draft_signal(text: str) -> bool:
    lowered = str(text or "").casefold()
    if not lowered:
        return False
    if has_draft_tor_markers(text):
        return True
    return any(marker in lowered for marker in _PAGE_HEARING_MARKERS)


def _semantic_type_signature(text: str) -> frozenset[str]:
    found: set[str] = set()
    if has_tor_markers(text):
        found.add("tor")
    if has_mid_price_markers(text):
        found.add("mid_price")
    if has_invitation_markers(text):
        found.add("invitation")
    return frozenset(found)


def _missing_semantic_markers(
    text: str,
    *,
    required_types: frozenset[str],
    require_draft_signal: bool,
) -> list[str]:
    present_types = _semantic_type_signature(text)
    present_draft = has_draft_tor_markers(text) or has_public_hearing_markers(text)
    missing_tokens: list[str] = []
    for type_key, marker in _CANONICAL_TYPE_MARKERS:
        if type_key in required_types and type_key not in present_types:
            if type_key == "tor" and require_draft_signal and not present_draft:
                missing_tokens.append("ร่างเอกสารประกวดราคา")
                present_draft = True
            else:
                missing_tokens.append(marker)
    if require_draft_signal and not present_draft:
        missing_tokens.append("รับฟังความคิดเห็น")
    return missing_tokens


def _preserve_semantic_markers_within_limit(
    base: str,
    *,
    required_types: frozenset[str],
    require_draft_signal: bool,
    maximum: int,
) -> str:
    candidate = _safe_truncate_at_token_boundary(base, maximum)
    missing_tokens = _missing_semantic_markers(
        candidate,
        required_types=required_types,
        require_draft_signal=require_draft_signal,
    )
    if not missing_tokens and _semantic_type_signature(candidate) <= required_types:
        return candidate
    for _ in range(3):
        suffix = " / ".join(missing_tokens)
        if len(suffix) >= maximum:
            return _safe_truncate_at_token_boundary(suffix, maximum)
        prefix_budget = maximum - len(suffix) - (3 if suffix else 0)
        if prefix_budget <= 0:
            return suffix
        prefix = _safe_truncate_at_token_boundary(candidate, prefix_budget).rstrip(" /")
        assembled = (
            f"{prefix} / {suffix}" if (prefix and suffix) else (suffix or prefix)
        )
        still_missing = _missing_semantic_markers(
            assembled,
            required_types=required_types,
            require_draft_signal=require_draft_signal,
        )
        if not still_missing and _semantic_type_signature(assembled) <= required_types:
            return assembled[:maximum]
        if not still_missing:
            # Drop manufactured prefix token if slicing accidentally created an unintended marker
            return suffix[:maximum] if suffix else ""
        missing_tokens = list(dict.fromkeys((*missing_tokens, *still_missing)))
    all_markers = _missing_semantic_markers(
        "",
        required_types=required_types,
        require_draft_signal=require_draft_signal,
    )
    suffix = " / ".join(all_markers)
    prefix_budget = maximum - len(suffix) - (3 if suffix else 0)
    if prefix_budget <= 0:
        return _safe_truncate_at_token_boundary(suffix, maximum)
    prefix = _safe_truncate_at_token_boundary(candidate, prefix_budget).rstrip(" /")
    if prefix and not (_semantic_type_signature(prefix) <= required_types):
        prefix = ""
    return (f"{prefix} / {suffix}" if (prefix and suffix) else (suffix or prefix))[
        :maximum
    ]


_SYNTHETIC_TARGET_KEYS = frozenset({"detail_page", "invalid", "collection", "document"})
_SYNTHETIC_TARGET_PREFIXES = (
    "fallback:",
    "artifact:",
    "item:",
    "target:",
    "view:",
    "direct:",
    "modal:",
    "subpage:",
    "invitation:",
    "followup:",
    "replay:",
)


def _is_synthetic_target_key_value(value: str) -> bool:
    normalized = str(value or "").strip().casefold()
    if not normalized:
        return True
    if normalized in _SYNTHETIC_TARGET_KEYS:
        return True
    return any(normalized.startswith(prefix) for prefix in _SYNTHETIC_TARGET_PREFIXES)


def _combine_scoped_labels(values: Sequence[str], *, maximum: int) -> str:
    unique: list[str] = []
    seen_casefold: set[str] = set()
    for raw in values:
        cleaned = sanitize_provenance_text(raw, maximum=None)
        if not cleaned:
            continue
        folded = cleaned.casefold()
        if folded not in seen_casefold:
            seen_casefold.add(folded)
            unique.append(cleaned)
    if not unique:
        return ""
    primary = unique[0]
    required_types = set(_semantic_type_signature(primary))
    require_draft = has_draft_tor_markers(primary) or has_public_hearing_markers(
        primary
    )
    combined = (
        primary
        if len(primary) <= maximum
        else _preserve_semantic_markers_within_limit(
            primary,
            required_types=frozenset(required_types),
            require_draft_signal=require_draft,
            maximum=maximum,
        )
    )
    for extra in unique[1:]:
        extra_types = _semantic_type_signature(extra)
        extra_draft = has_draft_tor_markers(extra) or has_public_hearing_markers(extra)
        if (extra_types and extra_types != required_types) or (
            extra_draft and not require_draft
        ):
            required_types |= extra_types
            require_draft = require_draft or extra_draft
            candidate = f"{combined} / {extra}"
            if len(candidate) <= maximum:
                combined = candidate
            else:
                half = max(16, (maximum - 3) // 2)
                truncated = (
                    f"{_safe_truncate_at_token_boundary(combined, half).rstrip(' /')} / "
                    f"{_safe_truncate_at_token_boundary(extra, half).rstrip(' /')}"
                )
                combined = _preserve_semantic_markers_within_limit(
                    truncated,
                    required_types=frozenset(required_types),
                    require_draft_signal=require_draft,
                    maximum=maximum,
                )
    return combined


def _combine_context_texts(values: Sequence[str], *, maximum: int) -> str:
    unique: list[str] = []
    seen_casefold: set[str] = set()
    for raw in values:
        cleaned = str(raw or "").strip()
        if not cleaned:
            continue
        folded = cleaned.casefold()
        if folded not in seen_casefold:
            seen_casefold.add(folded)
            unique.append(cleaned)
    if not unique:
        return ""
    # Place any hearing/draft-TOR bearing context first deterministically so bounded
    # concatenation never drops a hearing signal regardless of observation arrival order.
    ordered = sorted(
        unique,
        key=lambda text: (0 if _has_page_hearing_or_draft_signal(text) else 1, text),
    )
    combined = ordered[0]
    for extra in ordered[1:]:
        candidate = f"{combined} | {extra}"
        if len(candidate) <= maximum:
            combined = candidate
        elif _has_page_hearing_or_draft_signal(
            extra
        ) and not _has_page_hearing_or_draft_signal(combined):
            combined = extra[:maximum].rstrip()
    return combined[:maximum].rstrip()


def _merge_same_digest_artifact(
    winner: ChannelObservation,
    valid_obs: Sequence[ChannelObservation],
) -> CapturedArtifact:
    assert winner.artifact is not None
    ordered_arts = [
        obs.artifact
        for obs in sorted(
            valid_obs,
            key=lambda obs: (
                _CHANNEL_PRECEDENCE.get(obs.channel, 99),
                obs.sort_key(),
            ),
        )
        if obs.artifact is not None
    ]
    parent_section = _combine_scoped_labels(
        [
            winner.artifact.parent_section_label,
            *(art.parent_section_label for art in ordered_arts),
        ],
        maximum=256,
    )
    raw_target_keys = [
        winner.artifact.source_target_key,
        *(art.source_target_key for art in ordered_arts),
    ]
    semantic_target_segments: list[str] = []
    for raw_key in raw_target_keys:
        for raw_part in str(raw_key or "").split("/"):
            part = sanitize_provenance_text(raw_part, maximum=128)
            if part and not _is_synthetic_target_key_value(part):
                semantic_target_segments.append(part)
    source_target_key = _combine_scoped_labels(
        semantic_target_segments if semantic_target_segments else raw_target_keys,
        maximum=128,
    )
    original_file_name = _combine_scoped_labels(
        [
            winner.artifact.original_file_name,
            *(art.original_file_name for art in ordered_arts),
        ],
        maximum=256,
    )
    winner_name_types = _semantic_type_signature(
        f"{winner.artifact.file_name} {original_file_name}"
    )
    winner_name_draft = (
        has_draft_tor_markers(winner.artifact.file_name)
        or has_public_hearing_markers(winner.artifact.file_name)
        or has_draft_tor_markers(original_file_name)
        or has_public_hearing_markers(original_file_name)
    )
    has_competing_filename_signal = any(
        (
            (art_types := _semantic_type_signature(art.file_name))
            and not art_types.issubset(winner_name_types)
        )
        or (
            (
                has_draft_tor_markers(art.file_name)
                or has_public_hearing_markers(art.file_name)
            )
            and not winner_name_draft
        )
        for art in ordered_arts
    )
    if has_competing_filename_signal:
        original_file_name = _combine_scoped_labels(
            [
                original_file_name or winner.artifact.file_name,
                *(art.file_name for art in ordered_arts),
            ],
            maximum=256,
        )
    source_label = _combine_scoped_labels(
        [
            winner.artifact.source_label,
            *(art.source_label for art in ordered_arts),
        ],
        maximum=256,
    )
    source_status_text = _combine_context_texts(
        [
            winner.artifact.source_status_text,
            *(art.source_status_text for art in ordered_arts),
        ],
        maximum=256,
    )
    source_page_text = _combine_context_texts(
        [
            winner.artifact.source_page_text,
            *(art.source_page_text for art in ordered_arts),
        ],
        maximum=4096,
    )
    distinct_states = sorted(
        {
            str(art.project_state).strip()
            for art in ordered_arts
            if art.project_state is not None and str(art.project_state).strip()
        }
    )
    if any(state.casefold() == "open_public_hearing" for state in distinct_states):
        project_state: str | None = "open_public_hearing"
    elif distinct_states:
        project_state = (
            winner.artifact.project_state
            if winner.artifact.project_state
            else distinct_states[0]
        )
    else:
        project_state = winner.artifact.project_state

    phases: set[str] = set()
    for art in ordered_arts:
        if art.observed_phase_context and art.observed_phase_context != "unknown":
            phases.add(art.observed_phase_context)
        if (
            art.project_state is not None
            and str(art.project_state).strip().casefold() == "open_public_hearing"
        ):
            phases.add("draft")
        for text_candidate in (
            art.original_file_name,
            art.file_name,
            art.source_label,
            art.parent_section_label,
            art.source_target_key,
        ):
            if has_draft_tor_markers(text_candidate) or has_public_hearing_markers(
                text_candidate
            ):
                phases.add("draft")
        for page_candidate in (art.source_status_text, art.source_page_text):
            if _has_page_hearing_or_draft_signal(page_candidate):
                phases.add("draft")
    if "conflicting" in phases or ({"draft", "final"} <= phases):
        observed_phase = "conflicting"
    elif "draft" in phases:
        observed_phase = "draft"
    elif "final" in phases:
        observed_phase = "final"
    else:
        observed_phase = winner.artifact.observed_phase_context or "unknown"

    if (
        parent_section == winner.artifact.parent_section_label
        and source_target_key == winner.artifact.source_target_key
        and original_file_name == winner.artifact.original_file_name
        and source_label == winner.artifact.source_label
        and source_status_text == winner.artifact.source_status_text
        and source_page_text == winner.artifact.source_page_text
        and project_state == winner.artifact.project_state
        and observed_phase == winner.artifact.observed_phase_context
    ):
        return winner.artifact
    return CapturedArtifact(
        file_name=winner.artifact.file_name,
        file_bytes=winner.artifact.file_bytes,
        source_label=source_label,
        source_status_text=source_status_text,
        source_page_text=source_page_text,
        project_state=project_state,
        sha256=winner.artifact.sha256,
        size_bytes=winner.artifact.size_bytes,
        verified_format=winner.artifact.verified_format,
        parent_section_label=parent_section,
        source_target_key=source_target_key,
        original_file_name=original_file_name,
        observed_phase_context=observed_phase,
        acquisition_outcome=winner.artifact.acquisition_outcome,
    )


def _reason_sort_key(reason: str) -> tuple[int, str]:
    return (_REASON_PRECEDENCE.get(reason, 50), reason)


def _classify_failure_status(reason: str) -> str:
    if reason in {"timeout", "lease_lost"}:
        return "timeout"
    if reason == "source_missing":
        return "unavailable"
    if reason in _VALIDATION_REASONS:
        return "invalid"
    return "failed"


def _resolve_bucket(
    obligation_key: str,
    bucket_obs: Sequence[ChannelObservation],
    *,
    missing_is_failure: bool = False,
) -> ResolvedChildOutcome:
    ordered_obs = tuple(sorted(bucket_obs, key=lambda obs: obs.sort_key()))
    valid_obs = [
        obs
        for obs in ordered_obs
        if obs.valid and obs.artifact is not None and obs.sha256
    ]
    invalid_obs = [obs for obs in ordered_obs if not obs.valid]

    if valid_obs:
        distinct_digests = tuple(
            sorted({obs.sha256.casefold() for obs in valid_obs if obs.sha256})
        )
        if any(obs.failure_reason == "disallowed_download_url" for obs in invalid_obs):
            return ResolvedChildOutcome(
                obligation_key=obligation_key,
                status="failed",
                reason="disallowed_download_url",
                retryable=False,
                artifact=None,
                channels=ordered_obs,
                quarantined_digests=distinct_digests,
            )
        if len(distinct_digests) == 1:
            winner = _select_deterministic_winner(valid_obs)
            merged_artifact = _merge_same_digest_artifact(winner, valid_obs)
            return ResolvedChildOutcome(
                obligation_key=obligation_key,
                status="valid",
                reason=None,
                retryable=False,
                artifact=merged_artifact,
                channels=ordered_obs,
                quarantined_digests=(),
            )
        return ResolvedChildOutcome(
            obligation_key=obligation_key,
            status="failed",
            reason="ambiguous_channel_conflict",
            retryable=True,
            artifact=None,
            channels=ordered_obs,
            quarantined_digests=distinct_digests,
        )

    if invalid_obs:
        reasons = sorted(
            {
                sanitize_failure_reason(
                    obs.failure_reason or "document_target_failed", maximum=64
                )
                or "document_target_failed"
                for obs in invalid_obs
            },
            key=_reason_sort_key,
        )
        primary_reason = reasons[0]
        if "source_missing" in reasons and len(reasons) == 1:
            return ResolvedChildOutcome(
                obligation_key=obligation_key,
                status="unavailable",
                reason="source_missing",
                retryable=False,
                artifact=None,
                channels=ordered_obs,
            )
        status = _classify_failure_status(primary_reason)
        retryable = not any(r in _NON_RETRYABLE_REASONS for r in reasons)
        return ResolvedChildOutcome(
            obligation_key=obligation_key,
            status=status,
            reason=primary_reason,
            retryable=retryable,
            artifact=None,
            channels=ordered_obs,
        )

    if missing_is_failure:
        return ResolvedChildOutcome(
            obligation_key=obligation_key,
            status="failed",
            reason="missing_child_observation",
            retryable=True,
            artifact=None,
            channels=(),
        )
    return ResolvedChildOutcome(
        obligation_key=obligation_key,
        status="no_signal",
        reason=None,
        retryable=False,
        artifact=None,
        channels=(),
    )


def resolve_attempt_observations(
    attempt: AttemptIdentity,
    observations: Iterable[ChannelObservation],
    *,
    declared_children: Sequence[str] = (),
) -> ChannelResolution:
    """Resolve all observations for one attempt deterministically per Section 24.4 table."""
    attributable: list[ChannelObservation] = []
    unbound: list[ChannelObservation] = []
    for obs in observations:
        if (
            obs.attribution == "attributable"
            and obs.obligation_key == attempt.obligation_key
            and obs.attempt_id == attempt.attempt_id
        ):
            attributable.append(obs)
        else:
            unbound.append(obs)

    ordered_attributable = tuple(sorted(attributable, key=lambda obs: obs.sort_key()))
    ordered_unbound = tuple(sorted(unbound, key=lambda obs: obs.sort_key()))

    if declared_children:
        declared_order = tuple(dict.fromkeys(declared_children))
        declared_set = set(declared_order)
        buckets: dict[str, list[ChannelObservation]] = {
            key: [] for key in declared_order
        }
        unmapped: list[ChannelObservation] = []
        for obs in ordered_attributable:
            if (
                obs.child_obligation_key is not None
                and obs.child_obligation_key in declared_set
            ):
                buckets[obs.child_obligation_key].append(obs)
            else:
                unmapped.append(obs)

        resolved_children: list[ResolvedChildOutcome] = []
        quarantined: set[str] = set()
        for child_key in declared_order:
            child_res = _resolve_bucket(
                child_key,
                buckets[child_key],
                missing_is_failure=True,
            )
            resolved_children.append(child_res)
            quarantined.update(child_res.quarantined_digests)

        unmapped_valid_digests = sorted(
            {obs.sha256.casefold() for obs in unmapped if obs.valid and obs.sha256}
        )
        unmapped_invalid_reasons = [
            sanitize_failure_reason(
                obs.failure_reason or "document_target_failed", maximum=64
            )
            or "document_target_failed"
            for obs in unmapped
            if not obs.valid
        ]
        unmapped_policy_reasons = [
            r
            for r in unmapped_invalid_reasons
            if r in {"lease_lost", "circuit_open", "disallowed_download_url"}
        ]
        has_unmapped_conflict = bool(unmapped_valid_digests) or any(
            obs.child_obligation_key is not None
            and obs.child_obligation_key not in declared_set
            for obs in unmapped
        )
        quarantined.update(unmapped_valid_digests)
        sorted_quarantined = tuple(sorted(quarantined))

        non_valid = [child for child in resolved_children if child.status != "valid"]
        if not non_valid and not has_unmapped_conflict and not unmapped_policy_reasons:
            overall_status = "valid"
            overall_reason: str | None = None
            overall_retryable = False
        else:
            candidate_reasons: set[str] = {
                child.reason or "document_target_failed" for child in non_valid
            }
            if has_unmapped_conflict:
                candidate_reasons.add("ambiguous_channel_conflict")
            candidate_reasons.update(unmapped_policy_reasons)
            if not candidate_reasons:
                candidate_reasons.update(unmapped_invalid_reasons)
            ordered_reasons = sorted(candidate_reasons, key=_reason_sort_key)
            overall_reason = ordered_reasons[0]
            if overall_reason in {"timeout", "lease_lost"} and (
                not has_unmapped_conflict
                and all(child.status == "timeout" for child in non_valid)
            ):
                overall_status = "timeout"
            elif (
                not has_unmapped_conflict
                and not unmapped_policy_reasons
                and all(child.status == "unavailable" for child in non_valid)
                and not any(child.status == "valid" for child in resolved_children)
            ):
                overall_status = "unavailable"
            elif (
                not has_unmapped_conflict
                and not unmapped_policy_reasons
                and all(child.status == "invalid" for child in non_valid)
            ):
                overall_status = "invalid"
            else:
                overall_status = (
                    "timeout"
                    if overall_reason in {"timeout", "lease_lost"}
                    else "failed"
                )
            if overall_reason in _NON_RETRYABLE_REASONS or any(
                r in {"lease_lost", "circuit_open", "disallowed_download_url"}
                for r in ordered_reasons
            ):
                overall_retryable = False
            else:
                overall_retryable = has_unmapped_conflict or any(
                    child.retryable for child in non_valid
                )

        evidence = AttemptEvidence(
            obligation_key=attempt.obligation_key,
            target_key=attempt.target_key,
            attempt_id=attempt.attempt_id,
            attempt_number=attempt.attempt_number,
            status=overall_status,
            failure_reason=overall_reason,
            channels=ordered_attributable,
            unbound_channels=ordered_unbound,
            quarantined_digests=sorted_quarantined,
        )
        return ChannelResolution(
            status=overall_status,
            reason=overall_reason,
            retryable=overall_retryable,
            resolved_children=tuple(resolved_children),
            quarantined_digests=sorted_quarantined,
            evidence=evidence,
        )

    single = _resolve_bucket(
        attempt.obligation_key, ordered_attributable, missing_is_failure=False
    )
    evidence = AttemptEvidence(
        obligation_key=attempt.obligation_key,
        target_key=attempt.target_key,
        attempt_id=attempt.attempt_id,
        attempt_number=attempt.attempt_number,
        status=single.status,
        failure_reason=single.reason,
        channels=ordered_attributable,
        unbound_channels=ordered_unbound,
        quarantined_digests=single.quarantined_digests,
    )
    return ChannelResolution(
        status=single.status,
        reason=single.reason,
        retryable=single.retryable,
        resolved_children=(single,) if single.status != "no_signal" else (),
        quarantined_digests=single.quarantined_digests,
        evidence=evidence,
    )


__all__ = [
    "ALLOWED_ATTRIBUTIONS",
    "ALLOWED_CHANNEL_KINDS",
    "AcquisitionBudget",
    "AcquisitionCancelledError",
    "AcquisitionDeadlineExceededError",
    "AttemptBudgetExhaustedError",
    "AttemptEvidence",
    "AttemptIdentity",
    "ChannelObservation",
    "ChannelResolution",
    "DownloadAcquisitionError",
    "MAX_ACQUISITION_ATTEMPTS",
    "MAX_DOWNLOAD_REDIRECTS",
    "MAX_MODAL_NESTING_DEPTH",
    "ResolvedChildOutcome",
    "freeze_evidence_value",
    "resolve_attempt_observations",
    "sanitize_evidence_text",
    "sanitize_url_for_log",
    "thaw_evidence_value",
    "typed_failure_reason",
]
