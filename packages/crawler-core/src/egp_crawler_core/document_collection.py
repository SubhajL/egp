"""Immutable, typed document collection results for validated capture boundaries."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
import re
from typing import overload

from egp_document_classifier import (
    normalize_acquisition_outcome,
    normalize_observed_phase_context,
)
from egp_document_classifier.artifact_validation import (
    ArtifactValidationError,
    validate_artifact,
)

_TARGET_STATUSES = frozenset(
    {"valid", "absent", "invalid", "unavailable", "timeout", "failed"}
)
_FAILURE_STATUSES = frozenset({"invalid", "unavailable", "timeout", "failed"})
_OBSERVED_PHASE_CONTEXTS = frozenset({"draft", "final", "unknown", "conflicting"})
_MAX_KEY_LENGTH = 128
_MAX_REASON_LENGTH = 256
_MAX_PROVENANCE_LABEL_LENGTH = 256
_ALLOWED_ACQUISITION_EVIDENCE_KEYS = frozenset(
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


_SECRET_KEY_ALT = (
    r"(?:authorization|cookie|set-cookie|(?<![a-z0-9_-])[a-z0-9_-]*token|session(?:[-_]?id)?|"
    r"sid|phpsessid|jsessionid|api[-_]?key|client[-_]?secret|password|secret)"
)
_UNSAFE_EVIDENCE_VALUE_RE = re.compile(
    r"(?:https?|blob|data|javascript):|"
    r"(?:^|[\s(\[\"'=:,])//[^\s/]|"
    r"[?]|"
    r";[A-Za-z0-9_-]+=|"
    r"\b(?:authorization|cookie|set-cookie)\s*:|"
    r"\b(?:bearer|basic|digest)\s+\S+|"
    r"(?:^|(?<=[\s\"'@{}]))[^\s\"'@:{}]++:[^\s\"'@{}]++@[^\s\"'{}]++|"
    rf"(?:(?<![a-z0-9])|(?<=[\u0e00-\u0e7f]))[\"']?{_SECRET_KEY_ALT}[\"']?\s*(?:=|:)",
    flags=re.IGNORECASE,
)

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_SANITIZE_SCHEME_RE = re.compile(
    r"(?:https?|blob|data|javascript):\s*[^\s\"'{}]*", flags=re.IGNORECASE
)
_SANITIZE_PROTO_REL_RE = re.compile(r"(?:^|(?<=[\s(\[\"'=:,]))//[^\s)\]}\"']*")
_SANITIZE_HEADER_RE = re.compile(
    r"\b(?:authorization|cookie|set-cookie)\s*:.*$", flags=re.IGNORECASE
)
_SANITIZE_BEARER_RE = re.compile(
    r"\b(?:bearer|basic|digest)\s+\S+", flags=re.IGNORECASE
)
_AUTH_UNQUOTED_CHUNK = r"[^\s,;\"'{}]++"
_AUTH_UNQUOTED_VAL_RE = (
    rf"{_AUTH_UNQUOTED_CHUNK}"
    rf"(?:;(?!\s*+[a-z0-9_.-]++\s*+=){_AUTH_UNQUOTED_CHUNK})*+"
)
_AUTH_ASCII_UNQUOTED_CHUNK = r"(?-i:[^\s,;\"'{}\x80-\U0010ffff])++"
_AUTH_ASCII_UNQUOTED_VAL_RE = (
    rf"{_AUTH_ASCII_UNQUOTED_CHUNK}"
    rf"(?:;(?!\s*+[a-z0-9_.-]++\s*+=){_AUTH_ASCII_UNQUOTED_CHUNK})*+"
)
_AUTH_PARAM_RE = (
    r"[a-z0-9_.-]++"
    r"(?:\s*+=\s*+(?:\"(?:\\.|[^\"\\])*+\"?|'(?:\\.|[^'\\])*+'?)"
    rf"|\s*+={_AUTH_UNQUOTED_VAL_RE}"
    rf"|\s*+=\s++{_AUTH_ASCII_UNQUOTED_VAL_RE}"
    r"|\s*+=\s*+(?=[,;]))"
    r"(?:(?:\s*+[,;]\s*+)++|\s++(?=[a-z0-9_.-]++\s*+=))?"
)
_SANITIZE_DIGEST_RE = re.compile(
    rf"\bdigest\s++(?:{_AUTH_PARAM_RE})+",
    flags=re.IGNORECASE,
)
_SANITIZE_USERINFO_RE = re.compile(
    r"(?:^|(?<=[\s\"'@{}]))[^\s\"'@:{}]++:[^\s\"'@{}]++@[^\s\"'{}]++"
)
_SECRET_KEY_SEP_RE = re.compile(
    rf"(?:(?<![a-z0-9])|(?<=[\u0e00-\u0e7f]))[\"']?({_SECRET_KEY_ALT})[\"']?\s*(?:=|:)\s*",
    flags=re.IGNORECASE,
)
_AUTH_SCHEME_VALUE_RE = re.compile(
    rf"[a-z0-9_.-]++\s++(?:(?:{_AUTH_PARAM_RE})+|[^\s,;}}\]]++)",
    flags=re.IGNORECASE,
)
_KNOWN_AUTH_VALUE_RE = re.compile(
    rf"(?:digest\s++(?:{_AUTH_PARAM_RE})+|(?:basic|bearer|digest)\s++\S++)",
    flags=re.IGNORECASE,
)
_SANITIZE_QUERY_MATRIX_RE = re.compile(r"(?:[?#]\S*|;[A-Za-z0-9_-]+=\S*)")
_STRUCTURED_REASON_CHAR_RE = re.compile(r"[\{\}\[\]\"]")
_PRE_REDACTED_MARKER_RE = re.compile(r"<(?:url_)?redacted>", flags=re.IGNORECASE)


def _scan_quoted_end(text: str, start: int) -> int:
    quote = text[start]
    idx = start + 1
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch == "\\" and idx + 1 < length:
            idx += 2
            continue
        if ch == quote:
            return idx + 1
        idx += 1
    return length


def _scan_balanced_container_end(text: str, start: int) -> int:
    length = len(text)
    depth = 0
    idx = start
    while idx < length:
        ch = text[idx]
        if ch in {'"', "'"}:
            idx = _scan_quoted_end(text, idx)
            continue
        if ch in {"[", "{"}:
            depth += 1
        elif ch in {"]", "}"}:
            depth -= 1
            if depth <= 0:
                return idx + 1
        idx += 1
    return length


def _scan_unquoted_or_cookie_chain_end(
    text: str, start: int, *, allow_spaced_assignment: bool = False
) -> int:
    """Linear-time scanner for unquoted values and RFC 6265 semicolon-chained cookies (incl. quoted values)."""
    length = len(text)
    stop_chars = frozenset({" ", "\t", "\r", "\n", ";", ",", "}", "]"})
    chain_stop_chars = frozenset({";", ",", "}", "]", "\r", "\n"})

    def _scan_token(pos: int) -> int:
        cur = pos
        while cur < length and text[cur] not in stop_chars:
            ch = text[cur]
            if ch in {'"', "'"}:
                cur = _scan_quoted_end(text, cur)
            else:
                cur += 1
        return cur

    def _scan_segment(pos: int, *, allow_spaced_eq: bool) -> int:
        cur = _scan_token(pos)
        if not allow_spaced_eq or cur == pos:
            return cur
        eq_idx = text.find("=", pos, cur)
        if eq_idx == -1:
            probe = cur
            while probe < length and text[probe] in {" ", "\t"}:
                probe += 1
            if probe >= length or text[probe] != "=":
                return cur
            probe += 1
            while probe < length and text[probe] in {" ", "\t"}:
                probe += 1
            if probe >= length or text[probe] in chain_stop_chars:
                return probe
            return _scan_token(probe)
        if eq_idx == cur - 1:
            probe = cur
            while probe < length and text[probe] in {" ", "\t"}:
                probe += 1
            if probe >= length or text[probe] in chain_stop_chars:
                return cur
            return _scan_token(probe)
        return cur

    idx = _scan_segment(start, allow_spaced_eq=allow_spaced_assignment)
    while idx < length:
        probe = idx
        while probe < length and text[probe] in {" ", "\t"}:
            probe += 1
        if probe >= length or text[probe] != ";":
            break
        probe += 1
        while probe < length and text[probe] in {" ", "\t"}:
            probe += 1
        if probe >= length or text[probe] in {",", "}", "]", ";", "\r", "\n"}:
            break
        seg_end = _scan_segment(probe, allow_spaced_eq=True)
        if seg_end == probe:
            break
        idx = seg_end
    return idx


def _redact_secret_assignments(text: str, *, replacement: str) -> str:
    """Linear-time, quote- and nesting-aware redaction of secret key=value / key:value pairs."""
    out: list[str] = []
    pos = 0
    length = len(text)
    while pos < length:
        match = _SECRET_KEY_SEP_RE.search(text, pos)
        if match is None:
            out.append(text[pos:])
            break
        out.append(text[pos : match.start()])
        key_name = (match.group(1) or "").casefold()
        val_start = match.end()
        if val_start >= length:
            val_end = length
        elif text[val_start] in {"[", "{"}:
            val_end = _scan_balanced_container_end(text, val_start)
        elif key_name in {"cookie", "set-cookie"}:
            val_end = _scan_unquoted_or_cookie_chain_end(
                text, val_start, allow_spaced_assignment=True
            )
        elif text[val_start] in {'"', "'"}:
            val_end = _scan_quoted_end(text, val_start)
        elif key_name == "authorization":
            auth_match = _AUTH_SCHEME_VALUE_RE.match(text, val_start)
            val_end = (
                auth_match.end()
                if auth_match is not None
                else _scan_unquoted_or_cookie_chain_end(text, val_start)
            )
        else:
            known_auth = _KNOWN_AUTH_VALUE_RE.match(text, val_start)
            val_end = (
                known_auth.end()
                if known_auth is not None
                else _scan_unquoted_or_cookie_chain_end(text, val_start)
            )
        out.append(replacement)
        pos = val_end
    return "".join(out)


def _safe_truncate_at_token_boundary(text: str, maximum: int) -> str:
    if len(text) <= maximum:
        return text
    if maximum <= 0:
        return ""
    cut = text[:maximum]
    if (
        cut[-1].isascii()
        and cut[-1].isalnum()
        and text[maximum].isascii()
        and text[maximum].isalnum()
    ):
        cut = re.sub(r"[A-Za-z0-9]+$", "", cut)
    return cut.rstrip()


def sanitize_provenance_text(
    value: object, *, maximum: int | None = _MAX_PROVENANCE_LABEL_LENGTH
) -> str:
    """Strip URLs, auth/cookie/session tokens, query/matrix params, and control chars."""
    if value is None:
        return ""
    cleaned = _CONTROL_CHAR_RE.sub(" ", str(value))
    cleaned = _SANITIZE_HEADER_RE.sub(" ", cleaned)
    # Redact URLs/userinfo with non-whitespace placeholders first so secret-named query
    # params (e.g. ?token=1,SENTINEL) cannot split URLs before scheme stripping runs.
    cleaned = _SANITIZE_SCHEME_RE.sub("<url_redacted>", cleaned)
    cleaned = _SANITIZE_PROTO_REL_RE.sub("<url_redacted>", cleaned)
    cleaned = _SANITIZE_USERINFO_RE.sub("<redacted>", cleaned)
    cleaned = _redact_secret_assignments(cleaned, replacement=" ")
    cleaned = _SANITIZE_DIGEST_RE.sub(" ", cleaned)
    cleaned = _SANITIZE_BEARER_RE.sub(" ", cleaned)
    cleaned = _SANITIZE_QUERY_MATRIX_RE.sub("", cleaned)
    cleaned = _PRE_REDACTED_MARKER_RE.sub(" ", cleaned)
    if _UNSAFE_EVIDENCE_VALUE_RE.search(cleaned):
        cleaned = _UNSAFE_EVIDENCE_VALUE_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if maximum is not None and len(cleaned) > maximum:
        return _safe_truncate_at_token_boundary(cleaned, maximum)
    return cleaned


def sanitize_failure_reason(value: object, *, maximum: int = _MAX_REASON_LENGTH) -> str:
    """Fail-closed sanitizer for persisted diagnostic failure and completeness reasons."""
    if value is None:
        return ""
    raw = _CONTROL_CHAR_RE.sub(" ", str(value)).strip()
    if not raw:
        return ""
    if (
        _UNSAFE_EVIDENCE_VALUE_RE.search(raw)
        or _STRUCTURED_REASON_CHAR_RE.search(raw)
        or _PRE_REDACTED_MARKER_RE.search(raw)
    ):
        return "redacted_unsafe_reason"
    cleaned = sanitize_provenance_text(raw, maximum=maximum)
    if (
        _UNSAFE_EVIDENCE_VALUE_RE.search(cleaned)
        or _STRUCTURED_REASON_CHAR_RE.search(cleaned)
        or _PRE_REDACTED_MARKER_RE.search(cleaned)
    ):
        return "redacted_unsafe_reason"
    return cleaned


def _freeze_evidence_value(value: object, *, field_key: str | None = None) -> object:
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, str):
        _bounded_text(value, maximum=_MAX_REASON_LENGTH, required=False)
        if _UNSAFE_EVIDENCE_VALUE_RE.search(value):
            raise ValueError("disallowed_acquisition_evidence_value")
        if field_key == "failure_reason" and (
            _STRUCTURED_REASON_CHAR_RE.search(value)
            or _PRE_REDACTED_MARKER_RE.search(value)
        ):
            raise ValueError("disallowed_acquisition_evidence_value")
        return value
    if isinstance(value, Mapping):
        items: list[tuple[str, object]] = []
        for raw_key in sorted(value.keys(), key=str):
            key = str(raw_key)
            if key not in _ALLOWED_ACQUISITION_EVIDENCE_KEYS:
                raise ValueError("disallowed_acquisition_evidence_field")
            items.append((key, _freeze_evidence_value(value[raw_key], field_key=key)))
        return ("__map__", tuple(items))
    if isinstance(value, list | tuple):
        return (
            "__seq__",
            tuple(_freeze_evidence_value(item, field_key=field_key) for item in value),
        )
    raise ValueError("invalid_acquisition_evidence_value")


def _thaw_evidence_value(value: object) -> object:
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, tuple) and len(value) == 2:
        tag, payload = value
        if tag == "__map__":
            return {k: _thaw_evidence_value(v) for k, v in payload}
        if tag == "__seq__":
            return [_thaw_evidence_value(item) for item in payload]
    return value


def _bounded_text(value: object, *, maximum: int, required: bool) -> str | None:
    if not isinstance(value, str):
        raise ValueError("invalid_document_collection_field")
    if required and not value.strip():
        raise ValueError("invalid_document_collection_field")
    if len(value) > maximum or any(
        ord(ch) < 0x20 or ord(ch) == 0x7F or 0x80 <= ord(ch) <= 0x9F for ch in value
    ):
        raise ValueError("invalid_document_collection_field")
    return value


def _validate_safe_provenance_field(value: object, *, maximum: int) -> str:
    validated = _bounded_text(value, maximum=maximum, required=False)
    assert validated is not None
    if validated and _UNSAFE_EVIDENCE_VALUE_RE.search(validated):
        raise ValueError("disallowed_provenance_value")
    return validated


@dataclass(frozen=True, slots=True)
class CapturedArtifact:
    """Immutable validated document artifact with server-derived digest and provenance."""

    file_name: str
    file_bytes: bytes
    source_label: str
    source_status_text: str
    source_page_text: str
    project_state: str | None
    sha256: str
    size_bytes: int
    verified_format: str
    parent_section_label: str = ""
    source_target_key: str = ""
    original_file_name: str = ""
    observed_phase_context: str = "unknown"
    acquisition_outcome: str = "valid"

    def __post_init__(self) -> None:
        _validate_safe_provenance_field(
            self.parent_section_label, maximum=_MAX_PROVENANCE_LABEL_LENGTH
        )
        _validate_safe_provenance_field(self.source_target_key, maximum=_MAX_KEY_LENGTH)
        _validate_safe_provenance_field(
            self.original_file_name, maximum=_MAX_PROVENANCE_LABEL_LENGTH
        )
        if self.observed_phase_context not in _OBSERVED_PHASE_CONTEXTS:
            raise ValueError("invalid_observed_phase_context")
        if self.acquisition_outcome != "valid":
            raise ValueError("invalid_acquisition_outcome")

    def to_dict(self) -> dict[str, object]:
        return {
            "file_name": self.file_name,
            "file_bytes": self.file_bytes,
            "source_label": self.source_label,
            "source_status_text": self.source_status_text,
            "source_page_text": self.source_page_text,
            "project_state": self.project_state,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "format": self.verified_format,
            "parent_section_label": self.parent_section_label,
            "source_target_key": self.source_target_key,
            "original_file_name": self.original_file_name,
            "observed_phase_context": self.observed_phase_context,
            "acquisition_outcome": self.acquisition_outcome,
        }


@dataclass(frozen=True, slots=True)
class DocumentTargetOutcome:
    """Outcome of one configured, observed, or fallback document obligation."""

    obligation_key: str
    status: str
    required: bool = True
    reason: str | None = None
    target_key: str | None = None
    artifact_index: int | None = None

    def __post_init__(self) -> None:
        _bounded_text(self.obligation_key, maximum=_MAX_KEY_LENGTH, required=True)
        if self.target_key is not None:
            _bounded_text(self.target_key, maximum=_MAX_KEY_LENGTH, required=True)
        if self.status not in _TARGET_STATUSES:
            raise ValueError("invalid_document_collection_status")
        if not isinstance(self.required, bool):
            raise ValueError("invalid_document_collection_field")
        if self.status == "absent" and self.required:
            raise ValueError("invalid_document_collection_outcome")
        if self.reason is not None:
            _bounded_text(self.reason, maximum=_MAX_REASON_LENGTH, required=True)
        if self.artifact_index is not None:
            if type(self.artifact_index) is not int or self.artifact_index < 0:
                raise ValueError("invalid_document_collection_field")
            if self.status != "valid":
                raise ValueError("invalid_document_collection_outcome")

    @property
    def resolved_target_key(self) -> str:
        return self.target_key or self.obligation_key

    def to_summary_dict(self) -> dict[str, object]:
        return {
            "obligation_key": self.obligation_key,
            "target_key": self.resolved_target_key,
            "status": self.status,
            "required": self.required,
            "reason": self.reason,
            "artifact_index": self.artifact_index,
        }


def _validate_to_captured_artifact(
    document: object,
) -> tuple[CapturedArtifact | None, str | None]:
    if isinstance(document, CapturedArtifact):
        try:
            validated = validate_artifact(
                document.file_bytes, file_name=document.file_name
            )
            captured = CapturedArtifact(
                file_name=document.file_name,
                file_bytes=document.file_bytes,
                source_label=document.source_label,
                source_status_text=document.source_status_text,
                source_page_text=document.source_page_text,
                project_state=document.project_state,
                sha256=validated.sha256,
                size_bytes=validated.size_bytes,
                verified_format=validated.format,
                parent_section_label=document.parent_section_label,
                source_target_key=document.source_target_key,
                original_file_name=document.original_file_name,
                observed_phase_context=document.observed_phase_context,
                acquisition_outcome=document.acquisition_outcome,
            )
        except ArtifactValidationError as exc:
            return None, exc.reason
        except (TypeError, ValueError):
            return None, "invalid_input"
        return captured, None
    if not isinstance(document, Mapping):
        return None, "invalid_input"
    file_name = document.get("file_name")
    file_bytes = document.get("file_bytes")
    if not isinstance(file_name, str) or not isinstance(file_bytes, bytes):
        return None, "invalid_input"
    try:
        validated = validate_artifact(file_bytes, file_name=file_name)
    except ArtifactValidationError as exc:
        return None, exc.reason
    except (TypeError, ValueError):
        return None, "invalid_input"
    raw_project_state = document.get("project_state")
    try:
        observed_phase = (
            normalize_observed_phase_context(
                document["observed_phase_context"], allow_none=False
            )
            if "observed_phase_context" in document
            else "unknown"
        )
        acquisition_outcome = (
            normalize_acquisition_outcome(
                document["acquisition_outcome"], allow_none=False
            )
            if "acquisition_outcome" in document
            else "valid"
        )
    except ValueError:
        return None, "invalid_input"
    try:
        captured = CapturedArtifact(
            file_name=file_name,
            file_bytes=file_bytes,
            source_label=str(document.get("source_label") or ""),
            source_status_text=str(document.get("source_status_text") or ""),
            source_page_text=str(document.get("source_page_text") or ""),
            project_state=(
                str(raw_project_state) if raw_project_state is not None else None
            ),
            sha256=validated.sha256,
            size_bytes=validated.size_bytes,
            verified_format=validated.format,
            parent_section_label=str(document.get("parent_section_label") or ""),
            source_target_key=str(document.get("source_target_key") or ""),
            original_file_name=str(document.get("original_file_name") or ""),
            observed_phase_context=observed_phase,
            acquisition_outcome=acquisition_outcome,
        )
    except (TypeError, ValueError):
        return None, "invalid_input"
    return captured, None


class DocumentCollectionResult(Sequence[dict[str, object]]):
    """Immutable tuple-backed sequence of validated artifacts and target outcomes.

    Intentionally does NOT subclass ``list`` so callers cannot mutate items via
    list methods or ``list.append(result, ...)`` after construction. Indexing
    and iteration return fresh dictionary copies so mutating a returned dict
    cannot alter internal frozen ``CapturedArtifact`` records.
    """

    __slots__ = (
        "_acquisition_evidence",
        "_artifacts",
        "_invalid_reasons",
        "_target_outcomes",
    )

    def __init__(
        self,
        artifacts: Iterable[CapturedArtifact | Mapping[str, object] | object] = (),
        *,
        target_outcomes: Iterable[DocumentTargetOutcome] = (),
        acquisition_evidence: Iterable[Mapping[str, object]] = (),
    ) -> None:
        validated_artifacts: list[CapturedArtifact] = []
        invalid_reasons: list[str] = []
        orig_to_valid_idx: dict[int, int] = {}
        dropped_reason_by_orig_idx: dict[int, str] = {}
        raw_artifact_count = 0
        for orig_idx, artifact in enumerate(artifacts):
            raw_artifact_count += 1
            captured, reason = _validate_to_captured_artifact(artifact)
            if captured is not None:
                orig_to_valid_idx[orig_idx] = len(validated_artifacts)
                validated_artifacts.append(captured)
            else:
                resolved_reason = reason or "invalid_input"
                dropped_reason_by_orig_idx[orig_idx] = resolved_reason
                invalid_reasons.append(resolved_reason)

        raw_outcomes = tuple(target_outcomes)
        if any(
            not isinstance(outcome, DocumentTargetOutcome) for outcome in raw_outcomes
        ):
            raise ValueError("invalid_document_collection_outcome")
        obligation_keys = [outcome.obligation_key for outcome in raw_outcomes]
        if len(obligation_keys) != len(set(obligation_keys)):
            raise ValueError("duplicate_document_collection_outcome")

        remapped_outcomes: list[DocumentTargetOutcome] = []
        for outcome in raw_outcomes:
            if outcome.artifact_index is not None:
                if outcome.artifact_index >= raw_artifact_count:
                    raise ValueError("invalid_document_collection_outcome")
                if outcome.artifact_index in orig_to_valid_idx:
                    remapped_idx = orig_to_valid_idx[outcome.artifact_index]
                    if remapped_idx != outcome.artifact_index:
                        remapped_outcomes.append(
                            DocumentTargetOutcome(
                                obligation_key=outcome.obligation_key,
                                status=outcome.status,
                                required=outcome.required,
                                reason=outcome.reason,
                                target_key=outcome.target_key,
                                artifact_index=remapped_idx,
                            )
                        )
                    else:
                        remapped_outcomes.append(outcome)
                else:
                    dropped_reason = dropped_reason_by_orig_idx.get(
                        outcome.artifact_index, "invalid_input"
                    )
                    remapped_outcomes.append(
                        DocumentTargetOutcome(
                            obligation_key=outcome.obligation_key,
                            status="invalid",
                            required=outcome.required,
                            reason=dropped_reason,
                            target_key=outcome.target_key,
                            artifact_index=None,
                        )
                    )
            else:
                remapped_outcomes.append(outcome)

        frozen_evidence: list[object] = []
        for record in acquisition_evidence:
            if not isinstance(record, Mapping):
                raise ValueError("invalid_acquisition_evidence_record")
            frozen_evidence.append(_freeze_evidence_value(record))

        object.__setattr__(self, "_artifacts", tuple(validated_artifacts))
        object.__setattr__(self, "_target_outcomes", tuple(remapped_outcomes))
        object.__setattr__(self, "_invalid_reasons", tuple(invalid_reasons))
        object.__setattr__(self, "_acquisition_evidence", tuple(frozen_evidence))

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("DocumentCollectionResult is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("DocumentCollectionResult is immutable")

    def __len__(self) -> int:
        return len(self._artifacts)

    @overload
    def __getitem__(self, index: int) -> dict[str, object]: ...

    @overload
    def __getitem__(self, index: slice) -> list[dict[str, object]]: ...

    def __getitem__(
        self, index: int | slice
    ) -> dict[str, object] | list[dict[str, object]]:
        if isinstance(index, slice):
            return [item.to_dict() for item in self._artifacts[index]]
        return self._artifacts[index].to_dict()

    def __iter__(self) -> Iterator[dict[str, object]]:
        for item in self._artifacts:
            yield item.to_dict()

    def __bool__(self) -> bool:
        return bool(self._artifacts)

    @property
    def artifacts(self) -> tuple[CapturedArtifact, ...]:
        return self._artifacts

    @property
    def target_outcomes(self) -> tuple[DocumentTargetOutcome, ...]:
        return self._target_outcomes

    @property
    def invalid_reasons(self) -> tuple[str, ...]:
        return self._invalid_reasons

    @property
    def acquisition_evidence(self) -> tuple[dict[str, object], ...]:
        return tuple(
            _thaw_evidence_value(record) for record in self._acquisition_evidence
        )  # type: ignore[misc]

    def as_dicts(self) -> list[dict[str, object]]:
        return [item.to_dict() for item in self._artifacts]

    @property
    def is_complete(self) -> bool:
        return self.status == "succeeded"

    @property
    def status(self) -> str:
        if self._invalid_reasons:
            return "failed"
        required_failures = [
            outcome
            for outcome in self._target_outcomes
            if outcome.required and outcome.status in _FAILURE_STATUSES
        ]
        if required_failures:
            if all(outcome.status == "timeout" for outcome in required_failures):
                return "timeout"
            return "failed"
        if not self._artifacts:
            if any(outcome.status == "valid" for outcome in self._target_outcomes):
                return "failed"
            return "no_documents"
        return "succeeded"

    @property
    def reason(self) -> str | None:
        if self._invalid_reasons:
            return self._invalid_reasons[0]
        required_failures = [
            outcome
            for outcome in self._target_outcomes
            if outcome.required and outcome.status in _FAILURE_STATUSES
        ]
        if required_failures:
            if all(outcome.status == "timeout" for outcome in required_failures):
                return required_failures[0].reason or "document_collection_timeout"
            return required_failures[0].reason or "document_collection_failed"
        if not self._artifacts:
            if any(outcome.status == "valid" for outcome in self._target_outcomes):
                return "missing_valid_artifact"
            return "document_collection_empty"
        return None


__all__ = [
    "CapturedArtifact",
    "DocumentCollectionResult",
    "DocumentTargetOutcome",
    "sanitize_provenance_text",
]
