"""Document classification and artifact-evidence helpers for e-GP artifacts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re

from egp_document_classifier.artifact_validation import (
    ArtifactValidationError,
    validate_artifact,
)
from egp_shared_types.enums import (
    ArtifactBucket,
    DocumentPhase,
    DocumentType,
    ProjectState,
)

ARTIFACT_EVIDENCE_SCHEMA_VERSION = 1

_PUBLIC_HEARING_MARKERS = (
    "ประชาพิจารณ์",
    "รับฟังคำวิจารณ์",
    "รับฟังความคิดเห็น",
    "hearing",
)
_DRAFT_TOR_MARKERS = (
    "ร่างเอกสารประกวดราคา",
    "ร่างขอบเขตของงาน",
    "ร่างทีโออาร์",
    "ร่างเอกสารจ้างที่ปรึกษา",
)
_TOR_MARKERS = (
    "เอกสารประกวดราคา",
    "ขอบเขตของงาน",
    "เอกสารจ้างที่ปรึกษา",
    "ทีโออาร์",
    "terms of reference",
)
_INVITATION_MARKERS = ("ประกาศเชิญชวน", "หนังสือเชิญชวน")
_MID_PRICE_MARKERS = (
    "ประกาศราคากลาง",
    "ราคากลาง",
    "สรุปข้อมูลการเสนอราคาเบื้องต้น",
    "สรุปข้อมูลการเสนอราคา",
)
_TOR_TOKEN_PATTERN = re.compile(r"(?<![a-z0-9])tor(?![a-z0-9])", re.IGNORECASE)
_ASCII_ZERO_WIDTH_RE = re.compile(
    r"(?<=[a-z0-9])[\u200b\u200c\u200d\ufeff]+(?=[a-z0-9])", re.IGNORECASE
)
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]+")
_FALSE_THAI_DRAFT_WORD_RE = re.compile(r"รูปร่าง")
_THAI_DRAFT_TOR_PATTERN = re.compile(
    r"ร่าง[\s_-]*(?:\(\s*)?(?:เอกสารประกวดราคา|ขอบเขตของงาน|เอกสารจ้างที่ปรึกษา|ทีโออาร์|tor(?![a-z0-9]))",
    re.IGNORECASE,
)
_ENGLISH_DRAFT_TOR_PATTERN = re.compile(
    r"(?<![a-z0-9])draft[\s_-]+(?:\(\s*)?(?:tor(?![a-z0-9])|terms[\s_-]+of[\s_-]+reference(?![a-z0-9]))",
    re.IGNORECASE,
)
_STANDALONE_THAI_DRAFT_PATTERN = re.compile(
    r"(?:^|[\s(\[/_.-])ร่าง(?:[\s)\]/_.-]|$)",
    re.IGNORECASE,
)
_STANDALONE_ENGLISH_DRAFT_PATTERN = re.compile(
    r"(?<![a-z0-9])draft(?![a-z0-9])",
    re.IGNORECASE,
)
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
_FAILURE_OUTCOME_STATUSES = frozenset({"invalid", "unavailable", "timeout", "failed"})
_VALID_OBSERVED_PHASES = frozenset({"draft", "final", "unknown", "conflicting"})
_REASON_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_REASON_HEADER_RE = re.compile(
    r"\b(?:authorization|cookie|set-cookie)\s*:.*$", flags=re.IGNORECASE
)
_REASON_BEARER_RE = re.compile(r"\b(?:bearer|basic|digest)\s+\S+", flags=re.IGNORECASE)
_REASON_SCHEME_RE = re.compile(
    r"(?:https?|blob|data|javascript):\s*[^\s\"'{}]*", flags=re.IGNORECASE
)
_REASON_PROTO_REL_RE = re.compile(r"(?:^|(?<=[\s(\[\"'=:,]))//[^\s)\]}\"']*")
_REASON_USERINFO_RE = re.compile(
    r"(?:^|(?<=[\s\"'@{}]))[^\s\"'@:{}]++:[^\s\"'@{}]++@[^\s\"'{}]++"
)
_REASON_SECRET_KEY_ALT = (
    r"(?:authorization|cookie|set-cookie|(?<![a-z0-9_-])[a-z0-9_-]*token|session(?:[-_]?id)?|"
    r"sid|phpsessid|jsessionid|api[-_]?key|client[-_]?secret|password|secret)"
)
_REASON_SECRET_PARAM_RE = re.compile(
    rf"(?:(?<![a-z0-9])|(?<=[\u0e00-\u0e7f]))[\"']?{_REASON_SECRET_KEY_ALT}[\"']?\s*(?:=|:)\s*"
    r"(?:\[(?:\\.|[^\[\]\\])*\]|\{(?:\\.|[^{}\\])*\}|\"(?:\\.|[^\"\\])*\"?|'(?:\\.|[^'\\])*'?|(?:basic|bearer|digest)\s+\S+|[^\s,}\]]*)",
    flags=re.IGNORECASE,
)
_REASON_QUERY_MATRIX_RE = re.compile(r"(?:[?#]\S*|;[A-Za-z0-9_-]+=\S*)")
_UNSAFE_REASON_RE = re.compile(
    r"(?:https?|blob|data|javascript):|"
    r"(?:^|[\s(\[\"'=:,])//[^\s/]|"
    r"[?]|"
    r";[A-Za-z0-9_-]+=|"
    r"\b(?:authorization|cookie|set-cookie)\s*:|"
    r"\b(?:bearer|basic|digest)\s+\S+|"
    r"(?:^|(?<=[\s\"'@{}]))[^\s\"'@:{}]++:[^\s\"'@{}]++@[^\s\"'{}]++|"
    rf"(?:(?<![a-z0-9])|(?<=[\u0e00-\u0e7f]))[\"']?{_REASON_SECRET_KEY_ALT}[\"']?\s*(?:=|:)",
    flags=re.IGNORECASE,
)
_STRUCTURED_REASON_CHAR_RE = re.compile(r"[\{\}\[\]\"]")
_PRE_REDACTED_REASON_RE = re.compile(r"<(?:url_)?redacted>", flags=re.IGNORECASE)


def _sanitize_evidence_reason(value: object, *, maximum: int = 256) -> str:
    if value is None:
        return ""
    raw = _REASON_CONTROL_CHAR_RE.sub(" ", str(value)).strip()
    if not raw:
        return ""
    if (
        _UNSAFE_REASON_RE.search(raw)
        or _STRUCTURED_REASON_CHAR_RE.search(raw)
        or _PRE_REDACTED_REASON_RE.search(raw)
    ):
        return "redacted_unsafe_reason"
    cleaned = _REASON_HEADER_RE.sub(" ", raw)
    cleaned = _REASON_BEARER_RE.sub(" ", cleaned)
    cleaned = _REASON_SECRET_PARAM_RE.sub(" ", cleaned)
    cleaned = _REASON_SCHEME_RE.sub(" ", cleaned)
    cleaned = _REASON_PROTO_REL_RE.sub(" ", cleaned)
    cleaned = _REASON_USERINFO_RE.sub(" ", cleaned)
    cleaned = _REASON_QUERY_MATRIX_RE.sub("", cleaned)
    if (
        _UNSAFE_REASON_RE.search(cleaned)
        or _STRUCTURED_REASON_CHAR_RE.search(cleaned)
        or _PRE_REDACTED_REASON_RE.search(cleaned)
    ):
        return "redacted_unsafe_reason"
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > maximum:
        return cleaned[:maximum].rstrip()
    return cleaned


def normalize_observed_phase_context(value: object, *, allow_none: bool = True) -> str:
    """Validate and normalize observed_phase_context across raw and typed boundaries."""
    if value is None:
        if allow_none:
            return "unknown"
        raise ValueError("invalid_observed_phase_context")
    if not isinstance(value, str):
        raise ValueError("invalid_observed_phase_context")
    normalized = value.strip().casefold()
    if not normalized or normalized not in _VALID_OBSERVED_PHASES:
        raise ValueError("invalid_observed_phase_context")
    return normalized


def normalize_acquisition_outcome(value: object, *, allow_none: bool = True) -> str:
    """Validate and normalize acquisition_outcome across raw and typed boundaries."""
    if value is None:
        if allow_none:
            return "valid"
        raise ValueError("invalid_acquisition_outcome")
    if not isinstance(value, str):
        raise ValueError("invalid_acquisition_outcome")
    normalized = value.strip().casefold()
    if normalized != "valid":
        raise ValueError("invalid_acquisition_outcome")
    return normalized


@dataclass(frozen=True, slots=True)
class DocumentClassification:
    document_type: DocumentType
    document_phase: DocumentPhase
    matched_markers: tuple[str, ...] = ()
    provenance_scope: str = "none"
    unknown_reason: str | None = None
    conflict_reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ArtifactEvidenceSummary:
    schema_version: int
    artifact_bucket: ArtifactBucket
    valid_file_count: int
    distinct_digest_count: int
    source_reference_count: int
    has_final_tor: bool
    has_draft_tor: bool
    has_pricing: bool
    has_invitation: bool
    has_unclassified: bool
    collection_status: str | None = None
    collection_complete: bool | None = None
    completeness_reasons: tuple[str, ...] = ()
    unknown_reasons: tuple[str, ...] = ()
    conflict_reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "artifact_bucket": self.artifact_bucket.value,
            "valid_file_count": self.valid_file_count,
            "distinct_digest_count": self.distinct_digest_count,
            "source_reference_count": self.source_reference_count,
            "has_final_tor": self.has_final_tor,
            "has_draft_tor": self.has_draft_tor,
            "has_pricing": self.has_pricing,
            "has_invitation": self.has_invitation,
            "has_unclassified": self.has_unclassified,
            "collection_status": self.collection_status,
            "collection_complete": self.collection_complete,
            "completeness_reasons": list(self.completeness_reasons),
            "unknown_reasons": list(self.unknown_reasons),
            "conflict_reasons": list(self.conflict_reasons),
        }


def _normalize_text(value: str | None) -> str:
    raw = str(value or "").replace("\u00a0", " ")
    cleaned = _ASCII_ZERO_WIDTH_RE.sub(" ", raw)
    cleaned = _ZERO_WIDTH_RE.sub("", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip().casefold()


def _mask_false_draft_words(text: str) -> str:
    return _FALSE_THAI_DRAFT_WORD_RE.sub(" ", text)


def _is_synthetic_target_key(value: str) -> bool:
    normalized = _normalize_text(value)
    if not normalized:
        return True
    if normalized in _SYNTHETIC_TARGET_KEYS:
        return True
    return any(normalized.startswith(prefix) for prefix in _SYNTHETIC_TARGET_PREFIXES)


def _extract_non_synthetic_target_key(value: str) -> str:
    segments = [
        segment
        for raw_part in str(value or "").split("/")
        if (segment := _normalize_text(raw_part))
        and not _is_synthetic_target_key(segment)
    ]
    return " ".join(segments)


def _find_text_markers(text: str, markers: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(marker for marker in markers if marker.casefold() in text)


def _contains_tor_marker(text: str) -> tuple[str, ...]:
    masked = _mask_false_draft_words(text)
    matched_text_markers = _find_text_markers(text, _TOR_MARKERS) + _find_text_markers(
        masked, _DRAFT_TOR_MARKERS
    )
    matched_token_markers = ("tor",) if _TOR_TOKEN_PATTERN.search(text) else ()
    return tuple(dict.fromkeys((*matched_text_markers, *matched_token_markers)))


def _contains_draft_tor_marker(text: str) -> tuple[str, ...]:
    masked = _mask_false_draft_words(text)
    matched: list[str] = list(_find_text_markers(masked, _DRAFT_TOR_MARKERS))
    if _THAI_DRAFT_TOR_PATTERN.search(masked):
        matched.append("ร่าง_tor")
    if _ENGLISH_DRAFT_TOR_PATTERN.search(masked):
        matched.append("draft_tor")
    if _contains_tor_marker(text):
        if _STANDALONE_THAI_DRAFT_PATTERN.search(masked):
            matched.append("ร่าง")
        if _STANDALONE_ENGLISH_DRAFT_PATTERN.search(masked):
            matched.append("draft")
    return tuple(dict.fromkeys(matched))


def _contains_standalone_draft_signal(text: str) -> tuple[str, ...]:
    masked = _mask_false_draft_words(text)
    matched: list[str] = []
    if _STANDALONE_THAI_DRAFT_PATTERN.search(masked):
        matched.append("ร่าง")
    if _STANDALONE_ENGLISH_DRAFT_PATTERN.search(masked):
        matched.append("draft")
    return tuple(dict.fromkeys(matched))


def has_tor_markers(text: str | None) -> bool:
    normalized = _normalize_text(text)
    if not normalized:
        return False
    return bool(
        _contains_tor_marker(normalized) or _contains_draft_tor_marker(normalized)
    )


def has_draft_tor_markers(text: str | None) -> bool:
    normalized = _normalize_text(text)
    if not normalized:
        return False
    if _contains_draft_tor_marker(normalized):
        return True
    return bool(
        _contains_tor_marker(normalized)
        and _find_text_markers(normalized, _PUBLIC_HEARING_MARKERS)
    )


def has_public_hearing_markers(text: str | None) -> bool:
    normalized = _normalize_text(text)
    if not normalized:
        return False
    return bool(
        _find_text_markers(normalized, _PUBLIC_HEARING_MARKERS)
        or _contains_standalone_draft_signal(normalized)
    )


def has_mid_price_markers(text: str | None) -> bool:
    normalized = _normalize_text(text)
    return bool(normalized and _find_text_markers(normalized, _MID_PRICE_MARKERS))


def has_invitation_markers(text: str | None) -> bool:
    normalized = _normalize_text(text)
    return bool(normalized and _find_text_markers(normalized, _INVITATION_MARKERS))


def _extract_semantic_types(text: str) -> tuple[set[DocumentType], tuple[str, ...]]:
    if not text:
        return set(), ()
    found_types: set[DocumentType] = set()
    markers: list[str] = []

    tor_markers = _contains_tor_marker(text)
    draft_markers = _contains_draft_tor_marker(text)
    if tor_markers or draft_markers:
        found_types.add(DocumentType.TOR)
        markers.extend(tor_markers)
        markers.extend(draft_markers)

    invitation_markers = _find_text_markers(text, _INVITATION_MARKERS)
    if invitation_markers:
        found_types.add(DocumentType.INVITATION)
        markers.extend(invitation_markers)

    mid_price_markers = _find_text_markers(text, _MID_PRICE_MARKERS)
    if mid_price_markers:
        found_types.add(DocumentType.MID_PRICE)
        markers.extend(mid_price_markers)

    return found_types, tuple(dict.fromkeys(markers))


def _normalize_project_state(project_state: ProjectState | str | None) -> str:
    if project_state is None:
        return ""
    if isinstance(project_state, ProjectState):
        return project_state.value
    return _normalize_text(str(project_state))


def _normalize_observed_phase(observed_phase_context: str | None) -> str:
    normalized = _normalize_text(observed_phase_context)
    if normalized in _VALID_OBSERVED_PHASES:
        return normalized
    return "unknown"


def classify_document_details(
    *,
    label: str,
    source_status_text: str = "",
    source_page_text: str = "",
    project_state: ProjectState | str | None = None,
    file_name: str = "",
    parent_section_label: str = "",
    source_target_key: str = "",
    observed_phase_context: str | None = None,
    original_file_name: str = "",
) -> DocumentClassification:
    normalized_parent_section = _normalize_text(parent_section_label)
    normalized_target_key = _extract_non_synthetic_target_key(source_target_key)
    parent_context = " ".join(
        part for part in (normalized_parent_section, normalized_target_key) if part
    )

    normalized_label = _normalize_text(label)
    normalized_file_name = _normalize_text(file_name)
    normalized_original_file_name = _normalize_text(original_file_name)
    child_context = " ".join(
        part
        for part in (
            normalized_label,
            normalized_file_name,
            normalized_original_file_name,
        )
        if part
    )

    normalized_status = _normalize_text(source_status_text)
    normalized_page = _normalize_text(source_page_text)
    normalized_project_state = _normalize_project_state(project_state)
    normalized_observed_phase = _normalize_observed_phase(observed_phase_context)

    parent_types, parent_markers = _extract_semantic_types(parent_context)
    child_types, child_markers = _extract_semantic_types(child_context)

    conflict_reasons: list[str] = []
    if len(parent_types) > 1:
        conflict_reasons.append("mixed_parent_type_markers")
    if len(child_types) > 1:
        conflict_reasons.append("mixed_child_type_markers")
    if parent_types and child_types and parent_types != child_types:
        conflict_reasons.append("parent_child_type_conflict")

    if conflict_reasons:
        return DocumentClassification(
            document_type=DocumentType.OTHER,
            document_phase=DocumentPhase.UNKNOWN,
            matched_markers=tuple(dict.fromkeys((*parent_markers, *child_markers))),
            provenance_scope="conflicting",
            unknown_reason="conflicting_semantic_context",
            conflict_reasons=tuple(conflict_reasons),
        )

    if not parent_types and not child_types:
        return DocumentClassification(
            document_type=DocumentType.OTHER,
            document_phase=DocumentPhase.UNKNOWN,
            matched_markers=(),
            provenance_scope="none",
            unknown_reason="missing_semantic_context",
            conflict_reasons=(),
        )

    resolved_type = next(iter(parent_types or child_types))
    matched_markers = list(dict.fromkeys((*parent_markers, *child_markers)))
    if parent_types and child_types:
        provenance_scope = "parent_and_child"
    elif parent_types:
        provenance_scope = "parent"
    else:
        provenance_scope = "child"

    if resolved_type in {DocumentType.MID_PRICE, DocumentType.INVITATION}:
        return DocumentClassification(
            document_type=resolved_type,
            document_phase=DocumentPhase.UNKNOWN,
            matched_markers=tuple(matched_markers),
            provenance_scope=provenance_scope,
        )

    # Resolved type is TOR: determine phase conservatively.
    # Standalone scoped draft signals ("ร่าง", "draft") in either parent or child
    # context apply once TOR type has been established.
    phase_signals: list[str] = []
    if normalized_observed_phase == "draft":
        phase_signals.append("observed_phase:draft")
    phase_signals.extend(_contains_draft_tor_marker(parent_context))
    phase_signals.extend(_contains_standalone_draft_signal(parent_context))
    phase_signals.extend(_find_text_markers(parent_context, _PUBLIC_HEARING_MARKERS))
    phase_signals.extend(_contains_draft_tor_marker(child_context))
    phase_signals.extend(_contains_standalone_draft_signal(child_context))
    phase_signals.extend(_find_text_markers(child_context, _PUBLIC_HEARING_MARKERS))

    if normalized_project_state == ProjectState.OPEN_PUBLIC_HEARING.value:
        phase_signals.append("project_state:open_public_hearing")
    phase_signals.extend(_find_text_markers(normalized_status, _PUBLIC_HEARING_MARKERS))
    phase_signals.extend(_contains_draft_tor_marker(normalized_status))
    phase_signals.extend(_find_text_markers(normalized_page, _PUBLIC_HEARING_MARKERS))
    phase_signals.extend(_contains_draft_tor_marker(normalized_page))

    deduped_phase_signals = tuple(dict.fromkeys(phase_signals))
    all_markers = tuple(dict.fromkeys((*matched_markers, *deduped_phase_signals)))

    if normalized_observed_phase == "conflicting" or (
        normalized_observed_phase == "final" and deduped_phase_signals
    ):
        return DocumentClassification(
            document_type=DocumentType.TOR,
            document_phase=DocumentPhase.UNKNOWN,
            matched_markers=all_markers,
            provenance_scope="conflicting",
            unknown_reason="conflicting_semantic_context",
            conflict_reasons=("conflicting_phase_context",),
        )

    if deduped_phase_signals:
        return DocumentClassification(
            document_type=DocumentType.TOR,
            document_phase=DocumentPhase.PUBLIC_HEARING,
            matched_markers=all_markers,
            provenance_scope=provenance_scope,
        )

    return DocumentClassification(
        document_type=DocumentType.TOR,
        document_phase=DocumentPhase.FINAL,
        matched_markers=all_markers,
        provenance_scope=provenance_scope,
    )


def classify_document(
    *,
    label: str,
    source_status_text: str = "",
    source_page_text: str = "",
    project_state: ProjectState | str | None = None,
    file_name: str = "",
    parent_section_label: str = "",
    source_target_key: str = "",
    observed_phase_context: str | None = None,
    original_file_name: str = "",
) -> tuple[DocumentType, DocumentPhase]:
    result = classify_document_details(
        label=label,
        source_status_text=source_status_text,
        source_page_text=source_page_text,
        project_state=project_state,
        file_name=file_name,
        parent_section_label=parent_section_label,
        source_target_key=source_target_key,
        observed_phase_context=observed_phase_context,
        original_file_name=original_file_name,
    )
    return (result.document_type, result.document_phase)


def summarize_artifact_evidence(
    *,
    documents: Sequence[Mapping[str, object]] = (),
    labels: Sequence[str] = (),
    trust_classified_fields: bool = False,
    default_source_status_text: str = "",
    default_source_page_text: str = "",
    default_project_state: ProjectState | str | None = None,
    collection_status: str | None = None,
    target_outcomes: Sequence[Mapping[str, object]] = (),
) -> ArtifactEvidenceSummary:
    has_mid_price = False
    has_invitation = False
    has_draft_tor = False
    has_final_tor = False
    has_unclassified = False

    digests: set[str] = set()
    unknown_reasons: list[str] = []
    conflict_reasons: list[str] = []
    completeness_reasons: list[str] = []
    valid_file_count = 0
    has_invalid_or_unverified_document = False

    if documents:
        for document in documents:
            if not isinstance(document, Mapping):
                has_invalid_or_unverified_document = True
                completeness_reasons.append("invalid_input")
                continue

            raw_sha = str(document.get("sha256") or "").strip().casefold()
            is_verified_artifact = False

            if trust_classified_fields:
                is_verified_artifact = True
                if raw_sha:
                    digests.add(raw_sha)
                try:
                    document_type = DocumentType(
                        str(document.get("document_type") or "").strip()
                    )
                except ValueError:
                    document_type = DocumentType.OTHER
                try:
                    document_phase = DocumentPhase(
                        str(document.get("document_phase") or "").strip()
                    )
                except ValueError:
                    document_phase = DocumentPhase.UNKNOWN
            else:
                if "acquisition_outcome" in document:
                    try:
                        normalize_acquisition_outcome(
                            document["acquisition_outcome"], allow_none=False
                        )
                    except ValueError:
                        has_invalid_or_unverified_document = True
                        completeness_reasons.append("invalid_acquisition_outcome")
                        continue
                if "observed_phase_context" in document:
                    try:
                        normalized_phase_context = normalize_observed_phase_context(
                            document["observed_phase_context"], allow_none=False
                        )
                    except ValueError:
                        has_invalid_or_unverified_document = True
                        completeness_reasons.append("invalid_observed_phase_context")
                        continue
                else:
                    normalized_phase_context = "unknown"

                if "file_bytes" in document:
                    file_bytes = document.get("file_bytes")
                    file_name = document.get("file_name")
                    if not isinstance(file_bytes, bytes) or not isinstance(
                        file_name, str
                    ):
                        has_invalid_or_unverified_document = True
                        completeness_reasons.append("invalid_input")
                        continue
                    try:
                        validated = validate_artifact(file_bytes, file_name=file_name)
                    except ArtifactValidationError as exc:
                        has_invalid_or_unverified_document = True
                        completeness_reasons.append(exc.reason)
                        continue
                    except (TypeError, ValueError):
                        has_invalid_or_unverified_document = True
                        completeness_reasons.append("invalid_input")
                        continue
                    is_verified_artifact = True
                    digests.add(validated.sha256.casefold())
                else:
                    # Descriptor-only mapping (no bytes): never counted as a saved valid file
                    # and never grants collection completion authority.
                    has_invalid_or_unverified_document = True
                    completeness_reasons.append("missing_file_bytes")

                classification = classify_document_details(
                    label=str(document.get("source_label") or ""),
                    source_status_text=str(
                        document.get("source_status_text") or default_source_status_text
                    ),
                    source_page_text=str(
                        document.get("source_page_text") or default_source_page_text
                    ),
                    project_state=(
                        document["project_state"]
                        if document.get("project_state") is not None
                        else default_project_state
                    ),
                    file_name=str(document.get("file_name") or ""),
                    parent_section_label=str(
                        document.get("parent_section_label") or ""
                    ),
                    source_target_key=str(document.get("source_target_key") or ""),
                    observed_phase_context=normalized_phase_context,
                    original_file_name=str(document.get("original_file_name") or ""),
                )
                document_type = classification.document_type
                document_phase = classification.document_phase
                if classification.unknown_reason:
                    unknown_reasons.append(classification.unknown_reason)
                conflict_reasons.extend(classification.conflict_reasons)

            if is_verified_artifact:
                valid_file_count += 1

            if document_type is DocumentType.MID_PRICE:
                has_mid_price = True
            elif document_type is DocumentType.INVITATION:
                has_invitation = True
            elif (
                document_type is DocumentType.TOR
                and document_phase is DocumentPhase.PUBLIC_HEARING
            ):
                has_draft_tor = True
            elif (
                document_type is DocumentType.TOR
                and document_phase is DocumentPhase.FINAL
            ):
                has_final_tor = True
            elif is_verified_artifact:
                has_unclassified = True
                if trust_classified_fields:
                    unknown_reasons.append("unclassified_saved_artifact")
    else:
        # Compatibility hint-only mode for callers that pass labels without saved documents.
        for label in labels:
            document_type, document_phase = classify_document(label=label)
            if document_type is DocumentType.MID_PRICE:
                has_mid_price = True
            elif document_type is DocumentType.INVITATION:
                has_invitation = True
            elif (
                document_type is DocumentType.TOR
                and document_phase is DocumentPhase.PUBLIC_HEARING
            ):
                has_draft_tor = True
            elif (
                document_type is DocumentType.TOR
                and document_phase is DocumentPhase.FINAL
            ):
                has_final_tor = True

    if has_final_tor:
        bucket = ArtifactBucket.FINAL_TOR_DOWNLOADED
    elif has_draft_tor:
        bucket = ArtifactBucket.DRAFT_PLUS_PRICING
    elif has_invitation and has_mid_price:
        bucket = ArtifactBucket.INVITATION_PLUS_PRICING
    elif has_mid_price:
        bucket = ArtifactBucket.PRICING_ONLY
    elif valid_file_count > 0:
        bucket = ArtifactBucket.SAVED_UNCLASSIFIED
    else:
        bucket = ArtifactBucket.NO_ARTIFACT_EVIDENCE

    valid_target_outcome_count = 0
    normalized_collection_status = (
        str(collection_status).strip().casefold()
        if collection_status is not None and str(collection_status).strip()
        else None
    )
    has_required_outcome_failure = False
    for outcome in target_outcomes:
        if not isinstance(outcome, Mapping):
            has_required_outcome_failure = True
            completeness_reasons.append("invalid_target_outcome")
            continue
        status = str(outcome.get("status") or "").strip().casefold()
        required = bool(outcome.get("required", True))
        if status == "valid":
            valid_target_outcome_count += 1
        elif status == "absent" and not required:
            continue
        elif required:
            has_required_outcome_failure = True
            raw_reason = outcome.get("reason")
            safe_reason = (
                _sanitize_evidence_reason(raw_reason) if raw_reason is not None else ""
            )
            if status == "absent":
                completeness_reasons.append(
                    safe_reason or "invalid_absent_required_outcome"
                )
            elif status in _FAILURE_OUTCOME_STATUSES:
                completeness_reasons.append(safe_reason or status)
            else:
                completeness_reasons.append(safe_reason or "invalid_target_outcome")

    collection_complete: bool | None = None
    if (
        normalized_collection_status is not None
        or target_outcomes
        or has_invalid_or_unverified_document
    ):
        if normalized_collection_status in {"failed", "timeout"}:
            collection_complete = False
            completeness_reasons.append(
                f"collection_status:{normalized_collection_status}"
            )
        elif has_required_outcome_failure or has_invalid_or_unverified_document:
            collection_complete = False
        elif valid_file_count == 0:
            collection_complete = False
            if normalized_collection_status:
                completeness_reasons.append(
                    f"collection_status:{normalized_collection_status}"
                )
            else:
                completeness_reasons.append("no_verified_artifacts")
        elif normalized_collection_status == "succeeded" or (
            normalized_collection_status is None and valid_target_outcome_count > 0
        ):
            collection_complete = True
        else:
            collection_complete = False
            if normalized_collection_status:
                completeness_reasons.append(
                    f"collection_status:{normalized_collection_status}"
                )

    source_reference_count = (
        max(valid_file_count, valid_target_outcome_count) if valid_file_count > 0 else 0
    )

    return ArtifactEvidenceSummary(
        schema_version=ARTIFACT_EVIDENCE_SCHEMA_VERSION,
        artifact_bucket=bucket,
        valid_file_count=valid_file_count,
        distinct_digest_count=len(digests),
        source_reference_count=source_reference_count,
        has_final_tor=has_final_tor,
        has_draft_tor=has_draft_tor,
        has_pricing=has_mid_price,
        has_invitation=has_invitation,
        has_unclassified=has_unclassified,
        collection_status=normalized_collection_status,
        collection_complete=collection_complete,
        completeness_reasons=tuple(dict.fromkeys(completeness_reasons)),
        unknown_reasons=tuple(dict.fromkeys(unknown_reasons)),
        conflict_reasons=tuple(dict.fromkeys(conflict_reasons)),
    )


def derive_artifact_bucket(
    *,
    labels: Sequence[str] = (),
    documents: Sequence[Mapping[str, object]] = (),
) -> ArtifactBucket:
    """Collapse observed document evidence into one export/reporting bucket."""

    if documents:
        return summarize_artifact_evidence(
            documents=documents,
            trust_classified_fields=True,
        ).artifact_bucket
    return summarize_artifact_evidence(labels=labels).artifact_bucket
