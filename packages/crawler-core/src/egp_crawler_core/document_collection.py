"""Immutable, typed document collection results for validated capture boundaries."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
import re
from typing import overload

from egp_document_classifier.artifact_validation import (
    ArtifactValidationError,
    validate_artifact,
)

_TARGET_STATUSES = frozenset(
    {"valid", "absent", "invalid", "unavailable", "timeout", "failed"}
)
_FAILURE_STATUSES = frozenset({"invalid", "unavailable", "timeout", "failed"})
_MAX_KEY_LENGTH = 128
_MAX_REASON_LENGTH = 256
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


_UNSAFE_EVIDENCE_VALUE_RE = re.compile(
    r"(?:https?|blob|data)://|[?]|;[A-Za-z0-9_-]+=",
    flags=re.IGNORECASE,
)


def _freeze_evidence_value(value: object) -> object:
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, str):
        _bounded_text(value, maximum=_MAX_REASON_LENGTH, required=False)
        if _UNSAFE_EVIDENCE_VALUE_RE.search(value):
            raise ValueError("disallowed_acquisition_evidence_value")
        return value
    if isinstance(value, Mapping):
        items: list[tuple[str, object]] = []
        for raw_key in sorted(value.keys(), key=str):
            key = str(raw_key)
            if key not in _ALLOWED_ACQUISITION_EVIDENCE_KEYS:
                raise ValueError("disallowed_acquisition_evidence_field")
            items.append((key, _freeze_evidence_value(value[raw_key])))
        return ("__map__", tuple(items))
    if isinstance(value, list | tuple):
        return ("__seq__", tuple(_freeze_evidence_value(item) for item in value))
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


@dataclass(frozen=True, slots=True)
class CapturedArtifact:
    """Immutable validated document artifact with server-derived digest and format."""

    file_name: str
    file_bytes: bytes
    source_label: str
    source_status_text: str
    source_page_text: str
    project_state: str | None
    sha256: str
    size_bytes: int
    verified_format: str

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
        if self.artifact_index is not None and (
            type(self.artifact_index) is not int or self.artifact_index < 0
        ):
            raise ValueError("invalid_document_collection_field")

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
        except ArtifactValidationError as exc:
            return None, exc.reason
        except (TypeError, ValueError):
            return None, "invalid_input"
        return (
            CapturedArtifact(
                file_name=document.file_name,
                file_bytes=document.file_bytes,
                source_label=document.source_label,
                source_status_text=document.source_status_text,
                source_page_text=document.source_page_text,
                project_state=document.project_state,
                sha256=validated.sha256,
                size_bytes=validated.size_bytes,
                verified_format=validated.format,
            ),
            None,
        )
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
    return (
        CapturedArtifact(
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
        ),
        None,
    )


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
        for artifact in artifacts:
            captured, reason = _validate_to_captured_artifact(artifact)
            if captured is not None:
                validated_artifacts.append(captured)
            else:
                invalid_reasons.append(reason or "invalid_input")

        outcomes = tuple(target_outcomes)
        if any(not isinstance(outcome, DocumentTargetOutcome) for outcome in outcomes):
            raise ValueError("invalid_document_collection_outcome")
        obligation_keys = [outcome.obligation_key for outcome in outcomes]
        if len(obligation_keys) != len(set(obligation_keys)):
            raise ValueError("duplicate_document_collection_outcome")
        for outcome in outcomes:
            if outcome.artifact_index is not None and outcome.artifact_index >= len(
                validated_artifacts
            ):
                raise ValueError("invalid_document_collection_outcome")

        frozen_evidence: list[object] = []
        for record in acquisition_evidence:
            if not isinstance(record, Mapping):
                raise ValueError("invalid_acquisition_evidence_record")
            frozen_evidence.append(_freeze_evidence_value(record))

        object.__setattr__(self, "_artifacts", tuple(validated_artifacts))
        object.__setattr__(self, "_target_outcomes", outcomes)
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
]
