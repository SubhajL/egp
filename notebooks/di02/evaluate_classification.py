#!/usr/bin/env python3
"""DI-02 (COL-03): Human-Reviewed Document Classification Reference & Evaluation.

Offline, read-only sidecar module & CLI that consumes a sanitized DI-01 bundle
(``di01_bundle.jsonl``, schema ``di01.v1``) and optional human-reviewed labels
CSV, and emits:

1. Deduplicated Human-Review Labeling Pack:
   - ``di02_review_sheet.csv``
   - ``di02_review_queue.jsonl``
2. Offline Classification Benchmark & Error Analysis:
   - ``di02_eval_report.md``
   - ``di02_eval_metrics.json``
3. PR-C3 Sanitized Regression Fixture:
   - ``di02_pr_c3_regression_fixture.json``

Custody & Non-Conflict Guarantees:
- Zero application-code mutations, zero live crawling, zero DB access, zero
  external LLM/API calls.
- Reuses ``packages/shared-types`` and ``packages/document-classifier`` read-only
  via import.
- Enforces DI-01's fail-closed sanitization gate (``verify_no_leaks``) on every
  serialized output before writing to disk.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
import csv
from dataclasses import dataclass
import io
import json
from pathlib import Path
import re
import sys
from typing import Any, Final


def _bootstrap_repo_paths() -> None:
    """Ensure repo root and monorepo shared packages are importable."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        packages_dir = parent / "packages"
        if packages_dir.is_dir():
            repo_str = str(parent)
            if repo_str not in sys.path:
                sys.path.insert(0, repo_str)
            for pkg in ("shared-types", "crawler-core", "document-classifier"):
                src_dir = packages_dir / pkg / "src"
                if src_dir.is_dir():
                    src_str = str(src_dir)
                    if src_str not in sys.path:
                        sys.path.insert(0, src_str)
            break


_bootstrap_repo_paths()

from egp_document_classifier.classifier import (  # noqa: E402
    DocumentClassification,
    classify_document_details,
    derive_artifact_bucket,
)
from egp_shared_types.enums import (  # noqa: E402
    ArtifactBucket,
    DocumentPhase,
    DocumentType,
    ProjectState,
)
from notebooks.di01.build_di01_bundle import (  # noqa: E402
    SanitizationGateError,
    SanitizationStats,
    _atomic_write_text,
    sanitize_text,
    sanitize_value,
    verify_no_leaks,
)

SCHEMA_VERSION: Final[str] = "di02.v1"
TOOL_VERSION: Final[str] = "0.1.0"

VALID_DOCUMENT_TYPES: Final[tuple[str, ...]] = tuple(t.value for t in DocumentType)
VALID_DOCUMENT_PHASES: Final[tuple[str, ...]] = tuple(p.value for p in DocumentPhase)
VALID_REVIEW_STATUSES: Final[tuple[str, ...]] = ("unreviewed", "reviewed", "ambiguous")

CANONICAL_CLASS_ORDER: Final[tuple[str, ...]] = (
    f"{DocumentType.TOR.value}+{DocumentPhase.FINAL.value}",
    f"{DocumentType.TOR.value}+{DocumentPhase.PUBLIC_HEARING.value}",
    f"{DocumentType.MID_PRICE.value}+{DocumentPhase.UNKNOWN.value}",
    f"{DocumentType.INVITATION.value}+{DocumentPhase.UNKNOWN.value}",
    f"{DocumentType.OTHER.value}+{DocumentPhase.UNKNOWN.value}",
)

BASELINE_1: Final[str] = "baseline_1_label_only"
BASELINE_2: Final[str] = "baseline_2_context_aware"
BASELINE_3: Final[str] = "baseline_3_nested_zip_aggregation"
BASELINE_NAMES: Final[tuple[str, ...]] = (BASELINE_1, BASELINE_2, BASELINE_3)

PRIORITY_P1_CONFLICT: Final[str] = "P1_label_context_conflict"
PRIORITY_P2_GENERIC_OR_NO_EVIDENCE: Final[str] = "P2_generic_zip_or_no_evidence_valid"
PRIORITY_P3_OTHER_UNKNOWN: Final[str] = "P3_other_unknown_artifacts"
PRIORITY_P4_STRATIFIED_CLASSIFIED: Final[str] = "P4_stratified_classified_sample"
PRIORITY_P5_REMAINING_CLASSIFIED: Final[str] = "P5_classified_remaining"

PRIORITY_BUCKETS: Final[tuple[str, ...]] = (
    PRIORITY_P1_CONFLICT,
    PRIORITY_P2_GENERIC_OR_NO_EVIDENCE,
    PRIORITY_P3_OTHER_UNKNOWN,
    PRIORITY_P4_STRATIFIED_CLASSIFIED,
    PRIORITY_P5_REMAINING_CLASSIFIED,
)

_PRIORITY_RANK: Final[dict[str, int]] = {
    bucket: idx + 1 for idx, bucket in enumerate(PRIORITY_BUCKETS)
}

_SECTION_TO_MARKER: Final[dict[str, str]] = {
    "mid_price": "ประกาศราคากลาง",
    "pricing": "ประกาศราคากลาง",
    "pricing_mid_price": "ประกาศราคากลาง",
    "invitation": "ประกาศเชิญชวน",
    "public_hearing": "ร่างขอบเขตของงาน ประชาพิจารณ์",
    "tor_public_hearing": "ร่างขอบเขตของงาน ประชาพิจารณ์",
    "draft_tor": "ร่างขอบเขตของงาน",
    "tor": "ขอบเขตของงาน",
    "tor_final": "ขอบเขตของงาน",
    "final_tor": "ขอบเขตของงาน",
}

_PUBLIC_HEARING_HINTS: Final[tuple[str, ...]] = (
    "ประชาพิจารณ์",
    "รับฟังคำวิจารณ์",
    "รับฟังความคิดเห็น",
    "ร่างขอบเขตของงาน",
    "ร่างเอกสารประกวดราคา",
    "ร่างทีโออาร์",
    "public_hearing",
    "draft_tor",
    "draft tor",
    "hearing",
)

_PROJECT_NUMBER_RE = re.compile(r"(?<!\d)\d{11}(?!\d)")
_LONG_DIGIT_ID_RE = re.compile(r"(?<!\d)\d{8,}(?!\d)")
_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    flags=re.IGNORECASE,
)

REVIEW_SHEET_COLUMNS: Final[tuple[str, ...]] = (
    "review_rank",
    "priority_bucket",
    "priority_rank",
    "in_priority_review_sample",
    "sha256",
    "sha256_prefix",
    "occurrence_count",
    "unique_project_count",
    "is_duplicate",
    "project_canonical_id",
    "project_number",
    "section",
    "target_key",
    "filename",
    "original_nested_filename",
    "parent_archive_path",
    "nesting_depth",
    "validated_format",
    "validation_status",
    "validation_reason",
    "size_bytes",
    "pdf_page_count",
    "nested_member_count",
    "nested_member_types_summary",
    "baseline1_document_type",
    "baseline1_document_phase",
    "baseline2_document_type",
    "baseline2_document_phase",
    "baseline3_document_type",
    "baseline3_document_phase",
    "baseline3_saved_unclassified",
    "baseline3_promotion_reason",
    "saved_unclassified_candidate",
    "has_baseline_disagreement",
    "has_cross_occurrence_disagreement",
    "failure_tags",
    "review_status",
    "human_document_type",
    "human_document_phase",
    "reviewer_notes",
)


@dataclass(frozen=True, slots=True)
class BaselinePrediction:
    """Single baseline prediction for one artifact occurrence or deduplicated content."""

    document_type: str
    document_phase: str
    matched_markers: tuple[str, ...] = ()
    saved_unclassified: bool = False
    promotion_reason: str | None = None

    @property
    def class_label(self) -> str:
        return f"{self.document_type}+{self.document_phase}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_type": self.document_type,
            "document_phase": self.document_phase,
            "class_label": self.class_label,
            "matched_markers": list(self.matched_markers),
            "saved_unclassified": self.saved_unclassified,
            "promotion_reason": self.promotion_reason,
        }


@dataclass(frozen=True, slots=True)
class HumanLabelRecord:
    """Validated human-reviewed label for one SHA-256 content."""

    sha256: str
    review_status: str
    document_type: str | None
    document_phase: str | None
    reviewer_notes: str = ""
    saved_unclassified_candidate: bool | None = None

    @property
    def class_label(self) -> str | None:
        if self.document_type and self.document_phase:
            return f"{self.document_type}+{self.document_phase}"
        return None


@dataclass(frozen=True, slots=True)
class LoadedDI01Bundle:
    """Parsed records from a DI-01 JSONL bundle."""

    metadata: dict[str, Any]
    projects: dict[str, dict[str, Any]]
    occurrences: list[dict[str, Any]]
    deduplicated_contents: dict[str, dict[str, Any]]


def _normalize_str(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _parse_optional_bool(value: object) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().casefold()
    if not text:
        return None
    if text in {"true", "1", "yes", "y"}:
        return True
    if text in {"false", "0", "no", "n"}:
        return False
    return None


def _class_label(document_type: str, document_phase: str) -> str:
    return f"{document_type}+{document_phase}"


def load_di01_bundle(bundle_path: Path | str) -> LoadedDI01Bundle:
    """Load and validate a DI-01 JSONL bundle (schema ``di01.v1``)."""
    path = Path(bundle_path)
    if not path.is_file():
        raise FileNotFoundError(f"DI-01 bundle not found: {path}")

    metadata: dict[str, Any] = {}
    projects: dict[str, dict[str, Any]] = {}
    occurrences: list[dict[str, Any]] = []
    dedup: dict[str, dict[str, Any]] = {}

    with path.open("r", encoding="utf-8") as fh:
        for line_no, raw_line in enumerate(fh, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Malformed JSON on line {line_no} of {path.name}: {exc}"
                ) from exc
            if not isinstance(rec, dict):
                raise ValueError(
                    f"Expected JSON object on line {line_no} of {path.name}"
                )
            rtype = rec.get("record_type")
            if rtype == "bundle_metadata":
                metadata = rec
            elif rtype == "project":
                cid = _normalize_str(rec.get("canonical_id"))
                if cid:
                    projects[cid] = rec
            elif rtype == "artifact_occurrence":
                occurrences.append(rec)
            elif rtype == "deduplicated_content":
                sha = _normalize_str(rec.get("sha256"))
                if sha:
                    dedup[sha] = rec

    if not metadata:
        raise ValueError(f"DI-01 bundle {path.name} is missing bundle_metadata record")
    if metadata.get("schema_version") != "di01.v1":
        raise ValueError(
            f"Unsupported DI-01 schema_version: {metadata.get('schema_version')!r} (expected 'di01.v1')"
        )
    return LoadedDI01Bundle(
        metadata=metadata,
        projects=projects,
        occurrences=occurrences,
        deduplicated_contents=dedup,
    )


def load_human_labels_csv(labels_csv_path: Path | str) -> dict[str, HumanLabelRecord]:
    """Load and strictly validate human-reviewed classification labels CSV."""
    path = Path(labels_csv_path)
    if not path.is_file():
        raise FileNotFoundError(f"Human labels CSV not found: {path}")

    labels: dict[str, HumanLabelRecord] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames:
            raise ValueError(f"Human labels CSV {path.name} has no header row")
        fields = {f.strip() for f in reader.fieldnames if f}
        if "sha256" not in fields:
            raise ValueError(
                f"Human labels CSV {path.name} must contain a 'sha256' column"
            )

        for row_idx, row in enumerate(reader, start=2):
            sha = _normalize_str(row.get("sha256")).casefold()
            if not sha:
                continue
            status = _normalize_str(row.get("review_status") or "unreviewed").casefold()
            if status not in VALID_REVIEW_STATUSES:
                raise ValueError(
                    f"Row {row_idx}: invalid review_status {status!r}; "
                    f"expected one of {VALID_REVIEW_STATUSES}"
                )

            raw_type = _normalize_str(
                row.get("human_document_type") or row.get("document_type")
            ).casefold()
            raw_phase = _normalize_str(
                row.get("human_document_phase") or row.get("document_phase")
            ).casefold()
            notes = _normalize_str(row.get("reviewer_notes"))
            suc_flag = _parse_optional_bool(row.get("saved_unclassified_candidate"))

            doc_type: str | None = raw_type or None
            doc_phase: str | None = raw_phase or None

            if doc_type is not None and doc_type not in VALID_DOCUMENT_TYPES:
                raise ValueError(
                    f"Row {row_idx}: invalid document_type {doc_type!r}; "
                    f"expected one of {VALID_DOCUMENT_TYPES}"
                )
            if doc_phase is not None and doc_phase not in VALID_DOCUMENT_PHASES:
                raise ValueError(
                    f"Row {row_idx}: invalid document_phase {doc_phase!r}; "
                    f"expected one of {VALID_DOCUMENT_PHASES}"
                )

            if status == "reviewed":
                if doc_type is None or doc_phase is None:
                    raise ValueError(
                        f"Row {row_idx} (sha256={sha[:12]}): review_status='reviewed' "
                        "requires both human_document_type and human_document_phase"
                    )

            rec = HumanLabelRecord(
                sha256=sha,
                review_status=status,
                document_type=doc_type,
                document_phase=doc_phase,
                reviewer_notes=notes,
                saved_unclassified_candidate=suc_flag,
            )
            if sha in labels and labels[sha] != rec:
                raise ValueError(
                    f"Row {row_idx}: conflicting duplicate sha256 entry for {sha[:12]}"
                )
            labels[sha] = rec

    return labels


def _project_is_public_hearing(project: Mapping[str, Any] | None) -> bool:
    if not project:
        return False
    status_text = _normalize_str(project.get("source_status_text")).casefold()
    tracking_status = _normalize_str(project.get("tracking_status")).casefold()
    if tracking_status == ProjectState.OPEN_PUBLIC_HEARING.value:
        return True
    combined = f"{status_text} {tracking_status}".strip()
    return any(hint.casefold() in combined for hint in _PUBLIC_HEARING_HINTS)


def _derive_project_state(project: Mapping[str, Any] | None) -> str | None:
    if not project:
        return None
    tracking = _normalize_str(project.get("tracking_status")).casefold()
    if tracking in {s.value for s in ProjectState}:
        return tracking
    if _project_is_public_hearing(project):
        return ProjectState.OPEN_PUBLIC_HEARING.value
    return None


def _provenance_marker_phrase(section: str, target_key: str) -> str:
    tokens: list[str] = []
    for raw in (section, target_key):
        norm = _normalize_str(raw).casefold()
        if not norm or norm in {"unknown", "unassigned"}:
            continue
        mapped = _SECTION_TO_MARKER.get(norm)
        if mapped:
            tokens.append(mapped)
        elif "public_hearing" in norm or "draft" in norm:
            tokens.append("ร่างขอบเขตของงาน ประชาพิจารณ์")
        elif "mid_price" in norm or "price" in norm or "ราคากลาง" in norm:
            tokens.append("ประกาศราคากลาง")
        elif "invitation" in norm or "เชิญชวน" in norm:
            tokens.append("ประกาศเชิญชวน")
        elif "tor" in norm:
            tokens.append("ขอบเขตของงาน")
    return " ".join(tokens)


def classify_baseline_1_label_only(occ: Mapping[str, Any]) -> BaselinePrediction:
    """Baseline 1: Label-only classification (filename only, no section/archive context)."""
    file_name = _normalize_str(occ.get("file_name"))
    cls: DocumentClassification = classify_document_details(
        label=file_name,
        file_name=file_name,
    )
    return BaselinePrediction(
        document_type=cls.document_type.value,
        document_phase=cls.document_phase.value,
        matched_markers=cls.matched_markers,
        saved_unclassified=False,
    )


def classify_baseline_2_context_aware(
    occ: Mapping[str, Any],
    project: Mapping[str, Any] | None = None,
) -> BaselinePrediction:
    """Baseline 2: Document-scoped context-aware classification.

    Uses read-only ``classify_document_details`` with document-scoped signals
    (filename, original_nested_filename, source_section, target_key,
    parent_archive_path) BEFORE any project-level status so that project-level
    ``ประกาศเชิญชวน`` does NOT shadow explicit ``mid_price`` documents, while
    project-level public-hearing / draft status DOES prevent false ``tor+final``
    assignments on TOR artifacts.
    """
    file_name = _normalize_str(occ.get("file_name"))
    nested_name = _normalize_str(occ.get("original_nested_filename"))
    section = _normalize_str(occ.get("source_section"))
    target_key = _normalize_str(occ.get("target_key"))
    parent_paths = [
        _normalize_str(p)
        for p in (occ.get("parent_archive_path") or [])
        if _normalize_str(p)
    ]
    source_status_text = _normalize_str((project or {}).get("source_status_text"))
    project_state = _derive_project_state(project)

    # Step 1: Classify the leaf filename first (so parent folder prefixes inside
    # original_nested_filename like "ประกาศเชิญชวน/ขอบเขตของงาน.pdf" do not wipe
    # out an explicit TOR/mid_price leaf filename via mixed_child_type_markers).
    own_cls = classify_document_details(
        label=file_name,
        file_name=file_name,
    )
    tor_refine_label = file_name
    if own_cls.document_type is DocumentType.OTHER and nested_name:
        doc_name_label = " ".join(part for part in (nested_name, file_name) if part)
        own_cls = classify_document_details(
            label=doc_name_label,
            file_name=file_name,
        )
        tor_refine_label = doc_name_label

    # Step 2: If document name alone is OTHER, enrich with document-scoped provenance
    # (section, target_key, parent archive names) WITHOUT project-level status text.
    if own_cls.document_type is DocumentType.OTHER:
        prov_markers = _provenance_marker_phrase(section, target_key)
        scoped_label = " ".join(
            part
            for part in (
                prov_markers,
                " ".join(parent_paths),
                nested_name,
                file_name,
            )
            if part
        )
        scoped_cls = classify_document_details(
            label=scoped_label,
            file_name=file_name,
        )
        tor_refine_label = scoped_label
    else:
        scoped_cls = own_cls

    # Step 3: For TOR documents, refine phase with section/parent/project public-hearing context
    # WITHOUT injecting competing non-TOR type markers (e.g. invitation/mid_price) into label=.
    if scoped_cls.document_type is DocumentType.TOR:
        phase_hint_blob = " ".join(
            part
            for part in (
                section,
                target_key,
                " ".join(parent_paths),
                nested_name,
            )
            if part
        ).casefold()
        observed_phase_context = (
            "draft"
            if any(hint.casefold() in phase_hint_blob for hint in _PUBLIC_HEARING_HINTS)
            else None
        )
        refined_cls = classify_document_details(
            label=tor_refine_label,
            source_status_text=source_status_text,
            project_state=project_state,
            observed_phase_context=observed_phase_context,
            file_name=file_name,
        )
        final_cls = refined_cls
    else:
        final_cls = scoped_cls

    return BaselinePrediction(
        document_type=final_cls.document_type.value,
        document_phase=final_cls.document_phase.value,
        matched_markers=final_cls.matched_markers,
        saved_unclassified=False,
    )


def _is_zip_occurrence(occ: Mapping[str, Any]) -> bool:
    fmt = _normalize_str(occ.get("validated_format")).casefold()
    if fmt == "zip":
        return True
    file_name = _normalize_str(occ.get("file_name")).casefold()
    return file_name.endswith(".zip")


def classify_baseline_3_all(
    occurrences: Sequence[Mapping[str, Any]],
    projects: Mapping[str, Mapping[str, Any]],
    b2_predictions: Sequence[BaselinePrediction],
) -> tuple[list[BaselinePrediction], dict[int, list[int]]]:
    """Baseline 3: Nested-ZIP member aggregation + PR-C3 ``saved_unclassified`` state.

    Processes nested archives bottom-up (deepest ``nesting_depth`` first) so
    multi-level generic ZIPs aggregate descendant member semantics conservatively
    without introducing false ``tor+final`` assignments.

    Returns ``(predictions_aligned_with_occurrences, direct_children_by_occ_index)``.
    """
    n = len(occurrences)
    preds: list[BaselinePrediction | None] = [None] * n

    # Map parent_archive_sha256 within each canonical project to child occurrence indices.
    children_by_proj_parent: dict[tuple[str, str], list[int]] = defaultdict(list)
    for idx, occ in enumerate(occurrences):
        parent_sha = _normalize_str(occ.get("parent_archive_sha256")).casefold()
        cid = _normalize_str(occ.get("canonical_id"))
        if parent_sha and cid:
            children_by_proj_parent[(cid, parent_sha)].append(idx)

    # Link direct children scoped to matching parent_archive_path when present so duplicate
    # ZIP SHAs under different filenames in the same project do not double-attach children.
    direct_children: dict[int, list[int]] = {}
    for idx, occ in enumerate(occurrences):
        sha = _normalize_str(occ.get("sha256")).casefold()
        cid = _normalize_str(occ.get("canonical_id"))
        depth = int(occ.get("nesting_depth") or 0)
        if sha and cid and _is_zip_occurrence(occ):
            expected_parent_path = [
                _normalize_str(p) for p in (occ.get("parent_archive_path") or [])
            ] + [_normalize_str(occ.get("file_name"))]
            kids: list[int] = []
            for k in children_by_proj_parent.get((cid, sha), []):
                if int(occurrences[k].get("nesting_depth") or 0) != depth + 1:
                    continue
                child_parent_path = [
                    _normalize_str(p)
                    for p in (occurrences[k].get("parent_archive_path") or [])
                ]
                if child_parent_path and child_parent_path != expected_parent_path:
                    continue
                kids.append(k)
            if kids:
                direct_children[idx] = kids

    # Process deepest occurrences first (bottom-up).
    ordered_indices = sorted(
        range(n),
        key=lambda i: (-int(occurrences[i].get("nesting_depth") or 0), i),
    )

    for idx in ordered_indices:
        occ = occurrences[idx]
        b2 = b2_predictions[idx]
        val_status = _normalize_str(occ.get("validation_status")).casefold()
        is_valid = val_status == "valid"
        cid = _normalize_str(occ.get("canonical_id"))
        project = projects.get(cid)

        # If Baseline 2 already assigned a non-OTHER type, preserve it.
        if b2.document_type != DocumentType.OTHER.value:
            preds[idx] = BaselinePrediction(
                document_type=b2.document_type,
                document_phase=b2.document_phase,
                matched_markers=b2.matched_markers,
                saved_unclassified=False,
                promotion_reason=None,
            )
            continue

        # If invalid/corrupt/limit-exceeded, do not promote or mark saved_unclassified.
        if not is_valid:
            preds[idx] = BaselinePrediction(
                document_type=DocumentType.OTHER.value,
                document_phase=DocumentPhase.UNKNOWN.value,
                matched_markers=(),
                saved_unclassified=False,
                promotion_reason="invalid_artifact",
            )
            continue

        # Valid ZIP whose own label + section was OTHER -> aggregate valid child predictions.
        child_indices = direct_children.get(idx, [])
        if _is_zip_occurrence(occ) and child_indices:
            valid_child_preds = [
                preds[k]
                for k in child_indices
                if preds[k] is not None
                and _normalize_str(occurrences[k].get("validation_status")).casefold()
                == "valid"
            ]
            typed_pairs = {
                (p.document_type, p.document_phase)
                for p in valid_child_preds
                if p.document_type != DocumentType.OTHER.value
            }
            has_tor_ph = (
                DocumentType.TOR.value,
                DocumentPhase.PUBLIC_HEARING.value,
            ) in typed_pairs
            has_tor_final = (
                DocumentType.TOR.value,
                DocumentPhase.FINAL.value,
            ) in typed_pairs
            has_mid_price = any(
                dt == DocumentType.MID_PRICE.value for dt, _ in typed_pairs
            )
            has_invitation = any(
                dt == DocumentType.INVITATION.value for dt, _ in typed_pairs
            )

            if has_tor_ph and has_tor_final:
                # Conflicting draft & final TOR inside same generic ZIP -> fail safe to saved_unclassified.
                preds[idx] = BaselinePrediction(
                    document_type=DocumentType.OTHER.value,
                    document_phase=DocumentPhase.UNKNOWN.value,
                    matched_markers=("nested_conflict:tor_final_and_public_hearing",),
                    saved_unclassified=True,
                    promotion_reason="conflicting_nested_tor_phases",
                )
            elif has_tor_ph:
                preds[idx] = BaselinePrediction(
                    document_type=DocumentType.TOR.value,
                    document_phase=DocumentPhase.PUBLIC_HEARING.value,
                    matched_markers=("nested_member:tor+public_hearing",),
                    saved_unclassified=False,
                    promotion_reason="nested_member_tor_public_hearing",
                )
            elif has_tor_final:
                if _project_is_public_hearing(project):
                    preds[idx] = BaselinePrediction(
                        document_type=DocumentType.TOR.value,
                        document_phase=DocumentPhase.PUBLIC_HEARING.value,
                        matched_markers=(
                            "nested_member:tor",
                            "project_state:public_hearing_guard",
                        ),
                        saved_unclassified=False,
                        promotion_reason="nested_member_tor_downgraded_by_public_hearing_project",
                    )
                else:
                    preds[idx] = BaselinePrediction(
                        document_type=DocumentType.TOR.value,
                        document_phase=DocumentPhase.FINAL.value,
                        matched_markers=("nested_member:tor+final",),
                        saved_unclassified=False,
                        promotion_reason="nested_member_tor_final",
                    )
            elif has_mid_price and not has_invitation:
                preds[idx] = BaselinePrediction(
                    document_type=DocumentType.MID_PRICE.value,
                    document_phase=DocumentPhase.UNKNOWN.value,
                    matched_markers=("nested_member:mid_price+unknown",),
                    saved_unclassified=False,
                    promotion_reason="nested_member_mid_price",
                )
            elif has_invitation and not has_mid_price:
                preds[idx] = BaselinePrediction(
                    document_type=DocumentType.INVITATION.value,
                    document_phase=DocumentPhase.UNKNOWN.value,
                    matched_markers=("nested_member:invitation+unknown",),
                    saved_unclassified=False,
                    promotion_reason="nested_member_invitation",
                )
            elif has_mid_price and has_invitation:
                preds[idx] = BaselinePrediction(
                    document_type=DocumentType.OTHER.value,
                    document_phase=DocumentPhase.UNKNOWN.value,
                    matched_markers=("nested_mixed:mid_price_and_invitation",),
                    saved_unclassified=True,
                    promotion_reason="mixed_nested_pricing_and_invitation",
                )
            else:
                preds[idx] = BaselinePrediction(
                    document_type=DocumentType.OTHER.value,
                    document_phase=DocumentPhase.UNKNOWN.value,
                    matched_markers=(),
                    saved_unclassified=True,
                    promotion_reason="valid_generic_zip_without_typed_members",
                )
            continue

        # Any other valid artifact remaining other+unknown -> PR-C3 saved_unclassified candidate.
        preds[idx] = BaselinePrediction(
            document_type=DocumentType.OTHER.value,
            document_phase=DocumentPhase.UNKNOWN.value,
            matched_markers=(),
            saved_unclassified=True,
            promotion_reason=(
                "valid_generic_zip_without_children"
                if _is_zip_occurrence(occ)
                else "valid_unclassified_artifact"
            ),
        )

    final_preds = [p for p in preds if p is not None]
    assert len(final_preds) == n
    return final_preds, direct_children


def _collect_descendant_indices(
    root_idx: int,
    direct_children: Mapping[int, list[int]],
) -> list[int]:
    descendants: list[int] = []
    stack = list(reversed(direct_children.get(root_idx, [])))
    seen: set[int] = set()
    while stack:
        curr = stack.pop()
        if curr in seen:
            continue
        seen.add(curr)
        descendants.append(curr)
        for child in reversed(direct_children.get(curr, [])):
            if child not in seen:
                stack.append(child)
    return descendants


def _representative_sort_key(
    occ_idx: int,
    occ: Mapping[str, Any],
    b1: BaselinePrediction,
    b2: BaselinePrediction,
    b3: BaselinePrediction,
) -> tuple[Any, ...]:
    tags = set(occ.get("known_failure_tags") or [])
    has_conflict_tag = 0 if "label_context_classification_conflict" in tags else 1
    has_b1_b2_diff = 0 if b1.class_label != b2.class_label else 1
    has_b2_b3_diff = 0 if b2.class_label != b3.class_label else 1
    section = _normalize_str(occ.get("source_section"))
    has_section = 0 if section and section != "unknown" else 1
    target_key = _normalize_str(occ.get("target_key"))
    has_target = 0 if target_key and target_key != "unassigned" else 1
    has_proj_num = 0 if _normalize_str(occ.get("project_number")) else 1
    depth = int(occ.get("nesting_depth") or 0)
    return (
        has_conflict_tag,
        has_b1_b2_diff,
        has_b2_b3_diff,
        has_section,
        has_target,
        has_proj_num,
        depth,
        _normalize_str(occ.get("canonical_id")),
        section,
        target_key,
        _normalize_str(occ.get("file_name")),
        _normalize_str(occ.get("original_nested_filename")),
        tuple(occ.get("parent_archive_path") or []),
        occ_idx,
    )


def _compute_project_buckets_by_baseline(
    bundle: LoadedDI01Bundle,
    b1_preds: Sequence[BaselinePrediction],
    b2_preds: Sequence[BaselinePrediction],
    b3_preds: Sequence[BaselinePrediction],
) -> dict[str, dict[str, int]]:
    """Compare project-level artifact bucket distributions across all 3 baselines."""
    occs_by_proj: dict[str, list[int]] = defaultdict(list)
    for idx, occ in enumerate(bundle.occurrences):
        cid = _normalize_str(occ.get("canonical_id"))
        if cid:
            occs_by_proj[cid].append(idx)

    pred_sets = {
        BASELINE_1: b1_preds,
        BASELINE_2: b2_preds,
        BASELINE_3: b3_preds,
    }
    distributions: dict[str, dict[str, int]] = {}
    for bname, preds in pred_sets.items():
        counter: Counter[str] = Counter()
        for cid in sorted(bundle.projects.keys()):
            idxs = occs_by_proj.get(cid, [])
            valid_docs = [
                {
                    "document_type": preds[i].document_type,
                    "document_phase": preds[i].document_phase,
                }
                for i in idxs
                if _normalize_str(
                    bundle.occurrences[i].get("validation_status")
                ).casefold()
                == "valid"
            ]
            bucket = derive_artifact_bucket(documents=valid_docs).value
            # Baselines 1 & 2 model pre-PR-C3 bucket derivation (without saved_unclassified);
            # only Baseline 3 promotes valid unclassified artifacts to saved_unclassified.
            if (
                bname != BASELINE_3
                and bucket == ArtifactBucket.SAVED_UNCLASSIFIED.value
            ):
                bucket = ArtifactBucket.NO_ARTIFACT_EVIDENCE.value
            elif (
                bname == BASELINE_3
                and bucket == ArtifactBucket.NO_ARTIFACT_EVIDENCE.value
                and any(preds[i].saved_unclassified for i in idxs)
            ):
                bucket = ArtifactBucket.SAVED_UNCLASSIFIED.value
            counter[bucket] += 1
        distributions[bname] = dict(sorted(counter.items()))
    return distributions


def _build_deduplicated_review_queue(
    bundle: LoadedDI01Bundle,
    b1_preds: Sequence[BaselinePrediction],
    b2_preds: Sequence[BaselinePrediction],
    b3_preds: Sequence[BaselinePrediction],
    direct_children: Mapping[int, list[int]],
    *,
    human_labels: Mapping[str, HumanLabelRecord] | None = None,
    stratified_sample_per_class: int = 15,
    sanitization_stats: SanitizationStats,
) -> list[dict[str, Any]]:
    """Build SHA-256 deduplicated, prioritized human-review queue records."""
    by_sha: dict[str, list[int]] = defaultdict(list)
    for idx, occ in enumerate(bundle.occurrences):
        sha = _normalize_str(occ.get("sha256")).casefold()
        if sha:
            by_sha[sha].append(idx)

    raw_items: list[dict[str, Any]] = []
    for sha in sorted(by_sha.keys()):
        idxs = by_sha[sha]
        rep_idx = min(
            idxs,
            key=lambda i: _representative_sort_key(
                i, bundle.occurrences[i], b1_preds[i], b2_preds[i], b3_preds[i]
            ),
        )
        rep_occ = bundle.occurrences[rep_idx]
        rep_b1 = b1_preds[rep_idx]
        rep_b2 = b2_preds[rep_idx]
        rep_b3 = b3_preds[rep_idx]

        dedup_meta = bundle.deduplicated_contents.get(sha, {})
        occ_count = int(dedup_meta.get("occurrence_count") or len(idxs))
        unique_projects = sorted(
            {_normalize_str(bundle.occurrences[i].get("canonical_id")) for i in idxs}
        )
        unique_project_count = int(
            dedup_meta.get("unique_project_count") or len(unique_projects)
        )
        is_duplicate = bool(dedup_meta.get("is_duplicate", occ_count > 1))

        # Collect cross-occurrence signals
        all_occ_tags = sorted(
            {
                t
                for i in idxs
                for t in (bundle.occurrences[i].get("known_failure_tags") or [])
            }
        )
        all_proj_tags = sorted(
            {
                t
                for cid in unique_projects
                for t in (bundle.projects.get(cid, {}).get("known_failure_tags") or [])
            }
        )
        b1_classes_all = {b1_preds[i].class_label for i in idxs}
        b2_classes_all = {b2_preds[i].class_label for i in idxs}
        b3_classes_all = {b3_preds[i].class_label for i in idxs}

        has_b1_b2_conflict = any(
            b1_preds[i].class_label != b2_preds[i].class_label for i in idxs
        )
        has_di01_conflict_tag = "label_context_classification_conflict" in all_occ_tags
        has_cross_occ_disagreement = (
            len(b1_classes_all) > 1
            or len(b2_classes_all) > 1
            or len(b3_classes_all) > 1
        )
        has_baseline_disagreement = (
            len({rep_b1.class_label, rep_b2.class_label, rep_b3.class_label}) > 1
        )

        # Nested member summary for ZIPs (from representative occurrence's descendants)
        desc_idxs = _collect_descendant_indices(rep_idx, direct_children)
        member_type_counts = Counter(b3_preds[d].class_label for d in desc_idxs)
        nested_member_summary = (
            "; ".join(f"{cls}={cnt}" for cls, cnt in sorted(member_type_counts.items()))
            if member_type_counts
            else ""
        )

        distinct_filenames = sorted(
            {
                sanitize_text(
                    _normalize_str(bundle.occurrences[i].get("file_name")),
                    sanitization_stats,
                )
                for i in idxs
                if _normalize_str(bundle.occurrences[i].get("file_name"))
            }
        )
        distinct_sections = sorted(
            {
                _normalize_str(bundle.occurrences[i].get("source_section")) or "unknown"
                for i in idxs
            }
        )
        distinct_target_keys = sorted(
            {
                _normalize_str(bundle.occurrences[i].get("target_key")) or "unassigned"
                for i in idxs
            }
        )
        distinct_parents = sorted(
            {
                " / ".join(
                    sanitize_text(_normalize_str(p), sanitization_stats)
                    for p in (bundle.occurrences[i].get("parent_archive_path") or [])
                )
                for i in idxs
                if bundle.occurrences[i].get("parent_archive_path")
            }
        )

        # Determine initial priority bucket (P1, P2, P3, or P4 candidate)
        is_generic_zip = "generic_zip_filename" in all_occ_tags
        has_no_evidence_valid = "no_artifact_evidence_with_valid_files" in all_proj_tags
        is_other_unknown = rep_b2.class_label == _class_label(
            DocumentType.OTHER.value, DocumentPhase.UNKNOWN.value
        )

        if has_di01_conflict_tag or has_b1_b2_conflict or has_cross_occ_disagreement:
            prelim_bucket = PRIORITY_P1_CONFLICT
        elif is_generic_zip or has_no_evidence_valid:
            prelim_bucket = PRIORITY_P2_GENERIC_OR_NO_EVIDENCE
        elif is_other_unknown:
            prelim_bucket = PRIORITY_P3_OTHER_UNKNOWN
        else:
            prelim_bucket = PRIORITY_P4_STRATIFIED_CLASSIFIED

        # PR-C3 saved_unclassified candidate flag:
        # True when a valid artifact remains unclassified under Baseline 3 OR is a generic ZIP
        # without explicit section semantics OR has conflicting nested/cross-occurrence signals.
        val_status = _normalize_str(rep_occ.get("validation_status")).casefold()
        saved_unclassified_candidate = bool(
            val_status == "valid"
            and (
                rep_b3.saved_unclassified
                or (
                    rep_b1.class_label == "other+unknown"
                    and rep_b2.class_label == "other+unknown"
                    and rep_b3.class_label == "other+unknown"
                )
            )
        )

        existing_label = (human_labels or {}).get(sha)
        review_status = existing_label.review_status if existing_label else "unreviewed"
        human_doc_type = (
            existing_label.document_type
            if existing_label and existing_label.document_type
            else ""
        )
        human_doc_phase = (
            existing_label.document_phase
            if existing_label and existing_label.document_phase
            else ""
        )
        reviewer_notes = (
            sanitize_text(existing_label.reviewer_notes, sanitization_stats)
            if existing_label and existing_label.reviewer_notes
            else ""
        )
        if existing_label and existing_label.saved_unclassified_candidate is not None:
            saved_unclassified_candidate = existing_label.saved_unclassified_candidate

        parent_archive_list = [
            sanitize_text(_normalize_str(p), sanitization_stats)
            for p in (rep_occ.get("parent_archive_path") or [])
        ]
        rep_filename = sanitize_text(
            _normalize_str(rep_occ.get("file_name")), sanitization_stats
        )
        rep_nested = (
            sanitize_text(
                _normalize_str(rep_occ.get("original_nested_filename")),
                sanitization_stats,
            )
            if rep_occ.get("original_nested_filename") is not None
            else None
        )

        raw_items.append(
            {
                "record_type": "review_item",
                "schema_version": SCHEMA_VERSION,
                "sha256": sha,
                "sha256_prefix": sha[:12],
                "priority_bucket": prelim_bucket,
                "priority_rank": _PRIORITY_RANK[prelim_bucket],
                "in_priority_review_sample": prelim_bucket
                != PRIORITY_P4_STRATIFIED_CLASSIFIED,
                "occurrence_count": occ_count,
                "unique_project_count": unique_project_count,
                "is_duplicate": is_duplicate,
                "representative_context": {
                    "project_canonical_id": _normalize_str(rep_occ.get("canonical_id")),
                    "project_number": rep_occ.get("project_number"),
                    "section": _normalize_str(rep_occ.get("source_section"))
                    or "unknown",
                    "target_key": _normalize_str(rep_occ.get("target_key"))
                    or "unassigned",
                    "filename": rep_filename,
                    "original_nested_filename": rep_nested,
                    "parent_archive_path": parent_archive_list,
                    "nesting_depth": int(rep_occ.get("nesting_depth") or 0),
                },
                "artifact_metadata": {
                    "validated_format": rep_occ.get("validated_format"),
                    "validation_status": val_status or "unknown",
                    "validation_reason": rep_occ.get("validation_reason"),
                    "size_bytes": int(rep_occ.get("size_bytes") or 0),
                    "pdf_page_count": rep_occ.get("pdf_page_count"),
                    "nested_member_count": len(desc_idxs),
                    "nested_member_types_summary": nested_member_summary,
                },
                "baselines": {
                    BASELINE_1: rep_b1.to_dict(),
                    BASELINE_2: rep_b2.to_dict(),
                    BASELINE_3: rep_b3.to_dict(),
                },
                "cross_occurrence_summary": {
                    "distinct_filenames": distinct_filenames,
                    "distinct_sections": distinct_sections,
                    "distinct_target_keys": distinct_target_keys,
                    "distinct_parent_archives": distinct_parents,
                    "baseline1_classes_seen": sorted(b1_classes_all),
                    "baseline2_classes_seen": sorted(b2_classes_all),
                    "baseline3_classes_seen": sorted(b3_classes_all),
                },
                "has_baseline_disagreement": has_baseline_disagreement,
                "has_cross_occurrence_disagreement": has_cross_occ_disagreement,
                "failure_tags": sorted(
                    set(all_occ_tags)
                    | (
                        {"no_artifact_evidence_with_valid_files"}
                        if has_no_evidence_valid
                        else set()
                    )
                ),
                "saved_unclassified_candidate": saved_unclassified_candidate,
                "review": {
                    "review_status": review_status,
                    "human_document_type": human_doc_type,
                    "human_document_phase": human_doc_phase,
                    "reviewer_notes": reviewer_notes,
                },
            }
        )

    # Apply deterministic stratified sampling on P4 classified items across
    # (tor+final, tor+public_hearing, mid_price+unknown, invitation+unknown).
    p4_by_class: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in raw_items:
        if item["priority_bucket"] == PRIORITY_P4_STRATIFIED_CLASSIFIED:
            cls_label = item["baselines"][BASELINE_2]["class_label"]
            p4_by_class[cls_label].append(item)

    cap = max(1, int(stratified_sample_per_class))
    for cls_label, group in p4_by_class.items():
        group.sort(
            key=lambda it: (
                -it["occurrence_count"],
                -it["unique_project_count"],
                it["sha256"],
            )
        )
        for pos, item in enumerate(group):
            if pos < cap:
                item["priority_bucket"] = PRIORITY_P4_STRATIFIED_CLASSIFIED
                item["priority_rank"] = _PRIORITY_RANK[
                    PRIORITY_P4_STRATIFIED_CLASSIFIED
                ]
                item["in_priority_review_sample"] = True
            else:
                item["priority_bucket"] = PRIORITY_P5_REMAINING_CLASSIFIED
                item["priority_rank"] = _PRIORITY_RANK[PRIORITY_P5_REMAINING_CLASSIFIED]
                item["in_priority_review_sample"] = False

    # Final deterministic queue ordering: priority_rank asc, occurrence_count desc, unique_project_count desc, sha256 asc
    raw_items.sort(
        key=lambda it: (
            it["priority_rank"],
            0 if it["has_baseline_disagreement"] else 1,
            -it["occurrence_count"],
            -it["unique_project_count"],
            it["sha256"],
        )
    )
    for rank, item in enumerate(raw_items, start=1):
        item["review_rank"] = rank

    return raw_items


def _render_review_sheet_csv(queue_items: Sequence[Mapping[str, Any]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf, fieldnames=list(REVIEW_SHEET_COLUMNS), lineterminator="\n"
    )
    writer.writeheader()
    for item in queue_items:
        ctx = item["representative_context"]
        meta = item["artifact_metadata"]
        b1 = item["baselines"][BASELINE_1]
        b2 = item["baselines"][BASELINE_2]
        b3 = item["baselines"][BASELINE_3]
        rev = item["review"]
        writer.writerow(
            {
                "review_rank": item["review_rank"],
                "priority_bucket": item["priority_bucket"],
                "priority_rank": item["priority_rank"],
                "in_priority_review_sample": str(
                    item["in_priority_review_sample"]
                ).lower(),
                "sha256": item["sha256"],
                "sha256_prefix": item["sha256_prefix"],
                "occurrence_count": item["occurrence_count"],
                "unique_project_count": item["unique_project_count"],
                "is_duplicate": str(item["is_duplicate"]).lower(),
                "project_canonical_id": ctx["project_canonical_id"],
                "project_number": ctx["project_number"] or "",
                "section": ctx["section"],
                "target_key": ctx["target_key"],
                "filename": ctx["filename"],
                "original_nested_filename": ctx["original_nested_filename"] or "",
                "parent_archive_path": " / ".join(ctx["parent_archive_path"]),
                "nesting_depth": ctx["nesting_depth"],
                "validated_format": meta["validated_format"] or "",
                "validation_status": meta["validation_status"],
                "validation_reason": meta["validation_reason"] or "",
                "size_bytes": meta["size_bytes"],
                "pdf_page_count": ""
                if meta["pdf_page_count"] is None
                else meta["pdf_page_count"],
                "nested_member_count": meta["nested_member_count"],
                "nested_member_types_summary": meta["nested_member_types_summary"],
                "baseline1_document_type": b1["document_type"],
                "baseline1_document_phase": b1["document_phase"],
                "baseline2_document_type": b2["document_type"],
                "baseline2_document_phase": b2["document_phase"],
                "baseline3_document_type": b3["document_type"],
                "baseline3_document_phase": b3["document_phase"],
                "baseline3_saved_unclassified": str(b3["saved_unclassified"]).lower(),
                "baseline3_promotion_reason": b3["promotion_reason"] or "",
                "saved_unclassified_candidate": str(
                    item["saved_unclassified_candidate"]
                ).lower(),
                "has_baseline_disagreement": str(
                    item["has_baseline_disagreement"]
                ).lower(),
                "has_cross_occurrence_disagreement": str(
                    item["has_cross_occurrence_disagreement"]
                ).lower(),
                "failure_tags": "|".join(item["failure_tags"]),
                "review_status": rev["review_status"],
                "human_document_type": rev["human_document_type"],
                "human_document_phase": rev["human_document_phase"],
                "reviewer_notes": rev["reviewer_notes"],
            }
        )
    return buf.getvalue()


def _safe_div(num: float, den: float) -> float:
    return round(num / den, 4) if den > 0 else 0.0


def _compute_classification_metrics(
    pairs: Sequence[tuple[str, str, int, Mapping[str, Any]]],
    *,
    weighted: bool = False,
) -> dict[str, Any]:
    """Compute per-class P/R/F1, confusion matrix, and false ``tor+final`` tracking.

    Each tuple in ``pairs`` is ``(true_label, pred_label, weight, item_ref)``.
    """
    all_labels_set = set(CANONICAL_CLASS_ORDER)
    for t_lbl, p_lbl, _, _ in pairs:
        all_labels_set.add(t_lbl)
        all_labels_set.add(p_lbl)
    ordered_labels = [c for c in CANONICAL_CLASS_ORDER if c in all_labels_set] + sorted(
        all_labels_set - set(CANONICAL_CLASS_ORDER)
    )

    cm: dict[str, dict[str, int]] = {
        t: {p: 0 for p in ordered_labels} for t in ordered_labels
    }
    total_weight = 0
    correct_weight = 0
    tor_final_label = _class_label(DocumentType.TOR.value, DocumentPhase.FINAL.value)
    false_tor_final_by_true: Counter[str] = Counter()
    false_tor_final_examples: list[dict[str, Any]] = []
    predicted_tor_final_weight = 0
    non_tor_final_truth_weight = 0

    for t_lbl, p_lbl, weight, item in pairs:
        w = int(weight) if weighted else 1
        cm[t_lbl][p_lbl] += w
        total_weight += w
        if t_lbl == p_lbl:
            correct_weight += w
        if p_lbl == tor_final_label:
            predicted_tor_final_weight += w
        if t_lbl != tor_final_label:
            non_tor_final_truth_weight += w
            if p_lbl == tor_final_label:
                false_tor_final_by_true[t_lbl] += w
                if not weighted and len(false_tor_final_examples) < 20:
                    ctx = item["representative_context"]
                    false_tor_final_examples.append(
                        {
                            "sha256_prefix": item["sha256_prefix"],
                            "filename": ctx["filename"],
                            "section": ctx["section"],
                            "parent_archive_path": ctx["parent_archive_path"],
                            "true_label": t_lbl,
                            "predicted_label": p_lbl,
                        }
                    )

    per_class: dict[str, dict[str, Any]] = {}
    active_classes: list[str] = []
    weighted_f1_sum = 0.0
    for lbl in ordered_labels:
        tp = cm[lbl][lbl]
        fp = sum(cm[t][lbl] for t in ordered_labels if t != lbl)
        fn = sum(cm[lbl][p] for p in ordered_labels if p != lbl)
        support = tp + fn
        precision = _safe_div(tp, tp + fp)
        recall = _safe_div(tp, tp + fn)
        f1 = (
            _safe_div(2 * precision * recall, precision + recall)
            if (precision + recall) > 0
            else 0.0
        )
        per_class[lbl] = {
            "precision": precision,
            "recall": recall,
            "f1": f1,
            "support": support,
            "tp": tp,
            "fp": fp,
            "fn": fn,
        }
        if support > 0:
            active_classes.append(lbl)
            weighted_f1_sum += f1 * support

    macro_precision = _safe_div(
        sum(per_class[c]["precision"] for c in active_classes), len(active_classes)
    )
    macro_recall = _safe_div(
        sum(per_class[c]["recall"] for c in active_classes), len(active_classes)
    )
    macro_f1 = _safe_div(
        sum(per_class[c]["f1"] for c in active_classes), len(active_classes)
    )
    weighted_f1 = _safe_div(weighted_f1_sum, total_weight)

    false_tor_final_total = sum(false_tor_final_by_true.values())
    result: dict[str, Any] = {
        "evaluated_count": total_weight,
        "accuracy": _safe_div(correct_weight, total_weight),
        "macro_precision": macro_precision,
        "macro_recall": macro_recall,
        "macro_f1": macro_f1,
        "weighted_f1": weighted_f1,
        "per_class": per_class,
        "confusion_matrix": cm,
        "incorrect_tor_final_assignments": {
            "count": false_tor_final_total,
            "predicted_tor_final_total": predicted_tor_final_weight,
            "non_tor_final_truth_total": non_tor_final_truth_weight,
            "false_discovery_rate": _safe_div(
                false_tor_final_total, predicted_tor_final_weight
            ),
            "false_positive_rate": _safe_div(
                false_tor_final_total, non_tor_final_truth_weight
            ),
            "by_true_class": dict(sorted(false_tor_final_by_true.items())),
        },
    }
    if not weighted:
        result["incorrect_tor_final_assignments"]["examples"] = false_tor_final_examples
    return result


def evaluate_baselines_against_labels(
    queue_items: Sequence[Mapping[str, Any]],
    human_labels: Mapping[str, HumanLabelRecord],
    *,
    occurrence_preds_by_sha: Mapping[str, Mapping[str, Sequence[str]]] | None = None,
) -> dict[str, Any]:
    """Evaluate Baselines 1, 2, and 3 against human-reviewed ground-truth labels."""
    items_by_sha = {item["sha256"]: item for item in queue_items}
    matched_reviewed: list[tuple[Mapping[str, Any], HumanLabelRecord]] = []
    matched_ambiguous: list[tuple[Mapping[str, Any], HumanLabelRecord]] = []
    unmatched_label_shas: list[str] = []

    for sha in sorted(human_labels.keys()):
        lbl = human_labels[sha]
        item = items_by_sha.get(sha)
        if item is None:
            unmatched_label_shas.append(sha[:12])
            continue
        if lbl.review_status == "reviewed" and lbl.class_label is not None:
            matched_reviewed.append((item, lbl))
        elif lbl.review_status == "ambiguous":
            matched_ambiguous.append((item, lbl))

    per_baseline: dict[str, Any] = {}
    for bname in BASELINE_NAMES:
        pairs_unique = [
            (
                lbl.class_label or "",
                item["baselines"][bname]["class_label"],
                1,
                item,
            )
            for item, lbl in matched_reviewed
        ]
        pairs_weighted: list[tuple[str, str, int, Mapping[str, Any]]] = []
        occ_map = (occurrence_preds_by_sha or {}).get(bname)
        for item, lbl in matched_reviewed:
            sha = item["sha256"]
            occ_classes = occ_map.get(sha) if occ_map is not None else None
            if occ_classes:
                for occ_cls in occ_classes:
                    pairs_weighted.append((lbl.class_label or "", occ_cls, 1, item))
            else:
                pairs_weighted.append(
                    (
                        lbl.class_label or "",
                        item["baselines"][bname]["class_label"],
                        int(item["occurrence_count"]),
                        item,
                    )
                )
        entry: dict[str, Any] = {
            "deduplicated_unique_content": _compute_classification_metrics(
                pairs_unique, weighted=False
            ),
            "occurrence_weighted": _compute_classification_metrics(
                pairs_weighted, weighted=True
            ),
        }

        if bname == BASELINE_3:
            true_other_total = 0
            suc_on_true_other = 0
            suc_on_true_typed: Counter[str] = Counter()
            suc_predicted_total = 0
            for item, lbl in matched_reviewed:
                is_suc = bool(item["baselines"][BASELINE_3]["saved_unclassified"])
                if is_suc:
                    suc_predicted_total += 1
                if lbl.class_label == "other+unknown":
                    true_other_total += 1
                    if is_suc:
                        suc_on_true_other += 1
                elif is_suc and lbl.class_label:
                    suc_on_true_typed[lbl.class_label] += 1

            suc_on_ambiguous = sum(
                1
                for item, _ in matched_ambiguous
                if item["baselines"][BASELINE_3]["saved_unclassified"]
            )
            ambiguous_forced_tor_final = sum(
                1
                for item, _ in matched_ambiguous
                if item["baselines"][BASELINE_3]["class_label"] == "tor+final"
            )
            entry["saved_unclassified_evaluation"] = {
                "predicted_saved_unclassified_on_reviewed": suc_predicted_total,
                "captured_true_other_unknown": suc_on_true_other,
                "true_other_unknown_total": true_other_total,
                "recall_on_true_other_unknown": _safe_div(
                    suc_on_true_other, true_other_total
                ),
                "saved_unclassified_on_true_typed_by_class": dict(
                    sorted(suc_on_true_typed.items())
                ),
                "ambiguous_items_total": len(matched_ambiguous),
                "ambiguous_safely_saved_unclassified": suc_on_ambiguous,
                "ambiguous_assigned_tor_final": ambiguous_forced_tor_final,
            }

        per_baseline[bname] = entry

    return {
        "mode": "supervised_evaluation",
        "labels_summary": {
            "total_csv_rows": len(human_labels),
            "matched_reviewed_unique_contents": len(matched_reviewed),
            "matched_ambiguous_unique_contents": len(matched_ambiguous),
            "matched_unreviewed_unique_contents": sum(
                1
                for sha, lbl in human_labels.items()
                if sha in items_by_sha and lbl.review_status == "unreviewed"
            ),
            "unmatched_sha256_count": len(unmatched_label_shas),
            "unmatched_sha256_prefixes": unmatched_label_shas[:20],
            "ground_truth_distribution": dict(
                sorted(Counter(lbl.class_label for _, lbl in matched_reviewed).items())
            ),
        },
        "baselines": per_baseline,
    }


def _compute_pairwise_disagreement(
    items: Sequence[Mapping[str, Any]],
    left_baseline: str,
    right_baseline: str,
) -> dict[str, Any]:
    disagree_count = 0
    transitions: Counter[str] = Counter()
    examples: list[dict[str, Any]] = []
    for item in items:
        l_cls = item["baselines"][left_baseline]["class_label"]
        r_cls = item["baselines"][right_baseline]["class_label"]
        if l_cls != r_cls:
            disagree_count += 1
            transitions[f"{l_cls} -> {r_cls}"] += 1
            if len(examples) < 10:
                ctx = item["representative_context"]
                examples.append(
                    {
                        "sha256_prefix": item["sha256_prefix"],
                        "filename": ctx["filename"],
                        "section": ctx["section"],
                        "parent_archive_path": ctx["parent_archive_path"],
                        "left_class": l_cls,
                        "right_class": r_cls,
                        "occurrence_count": item["occurrence_count"],
                    }
                )
    return {
        "disagreement_count": disagree_count,
        "disagreement_rate": _safe_div(disagree_count, len(items)),
        "transition_counts": dict(
            sorted(transitions.items(), key=lambda kv: (-kv[1], kv[0]))
        ),
        "representative_examples": examples,
    }


def _anonymize_filename_for_fixture(name: str, token_map: dict[str, str]) -> str:
    """Anonymize numeric IDs/UUIDs in filenames while preserving semantic markers & suffix."""
    if not name:
        return ""
    out = _UUID_RE.sub("00000000-0000-0000-0000-000000000000", name)

    def _repl_proj(match: re.Match[str]) -> str:
        raw = match.group(0)
        if raw not in token_map:
            token_map[raw] = f"6900000{len(token_map) + 1:04d}"
        return token_map[raw]

    out = _PROJECT_NUMBER_RE.sub(_repl_proj, out)

    def _repl_long(match: re.Match[str]) -> str:
        raw = match.group(0)
        if raw.startswith("6900000") and len(raw) == 11:
            return raw
        if raw not in token_map:
            token_map[raw] = f"9000{len(token_map) + 1:04d}"
        return token_map[raw]

    out = _LONG_DIGIT_ID_RE.sub(_repl_long, out)
    # Keep filenames compact and avoid carrying full agency/project descriptions in fixture names
    path = Path(out)
    stem = path.stem
    suffix = path.suffix
    if len(stem) > 48:
        # Preserve exact (document_type, document_phase) semantics when shortening stems
        cls = classify_document_details(label=out, file_name=out)
        if (
            cls.document_type is DocumentType.TOR
            and cls.document_phase is DocumentPhase.PUBLIC_HEARING
        ):
            stem = "anon_ร่างขอบเขตของงาน"
        elif cls.document_type is DocumentType.TOR:
            stem = "anon_ขอบเขตของงาน"
        elif cls.document_type is DocumentType.MID_PRICE:
            stem = "anon_ประกาศราคากลาง"
        elif cls.document_type is DocumentType.INVITATION:
            stem = "anon_ประกาศเชิญชวน"
        else:
            stem = f"anon_archive_{len(token_map) + 1:03d}"
        out = f"{stem}{suffix}"
    return out


def build_pr_c3_regression_fixture(
    bundle: LoadedDI01Bundle,
    queue_items: Sequence[Mapping[str, Any]],
    b1_preds: Sequence[BaselinePrediction],
    b2_preds: Sequence[BaselinePrediction],
    b3_preds: Sequence[BaselinePrediction],
    direct_children: Mapping[int, list[int]],
    *,
    human_labels: Mapping[str, HumanLabelRecord] | None = None,
    sanitization_stats: SanitizationStats,
) -> dict[str, Any]:
    """Generate anonymized, metadata-only PR-C3 regression fixture JSON.

    Guarantees coverage across:
    - generic ZIPs with nested TOR members
    - generic ZIPs without typed members -> ``saved_unclassified``
    - ``mid_price`` vs. ``invitation`` shadowing (project status ``ประกาศเชิญชวน``)
    - ``public_hearing`` / draft TOR phase preservation (must NOT become ``tor+final``)
    - label-vs-context classification conflicts
    - standalone ``saved_unclassified`` valid artifacts
    """
    token_map: dict[str, str] = {}
    cases: list[dict[str, Any]] = []
    covered_categories: set[str] = set()

    # Build quick lookup from sha256 -> representative occurrence index
    occ_idx_by_sha: dict[str, int] = {}
    for idx, occ in enumerate(bundle.occurrences):
        sha = _normalize_str(occ.get("sha256")).casefold()
        if sha and sha not in occ_idx_by_sha:
            occ_idx_by_sha[sha] = idx
    # Prefer the exact occurrence index that matches queue_item representative context
    for item in queue_items:
        sha = item["sha256"]
        ctx = item["representative_context"]
        for idx, occ in enumerate(bundle.occurrences):
            if (
                _normalize_str(occ.get("sha256")).casefold() == sha
                and _normalize_str(occ.get("canonical_id"))
                == ctx["project_canonical_id"]
                and _normalize_str(occ.get("file_name")) == ctx["filename"]
            ):
                occ_idx_by_sha[sha] = idx
                break

    def _make_bundle_case(
        *,
        fixture_id: str,
        category: str,
        item: Mapping[str, Any],
        expected_type: str,
        expected_phase: str,
        expected_saved_unclassified: bool,
        must_not_be_tor_final: bool,
        rationale: str,
    ) -> dict[str, Any]:
        sha = item["sha256"]
        occ_idx = occ_idx_by_sha[sha]
        occ = bundle.occurrences[occ_idx]
        proj = bundle.projects.get(_normalize_str(occ.get("canonical_id")), {})
        ctx = item["representative_context"]
        meta = item["artifact_metadata"]
        human = (human_labels or {}).get(sha)

        if (
            human
            and human.review_status == "reviewed"
            and human.document_type
            and human.document_phase
        ):
            gt_type = human.document_type
            gt_phase = human.document_phase
            gt_source = "human_reviewed"
            effective_must_not_be_tor_final = (
                gt_type != DocumentType.TOR.value
                or gt_phase != DocumentPhase.FINAL.value
            )
            if gt_type != DocumentType.OTHER.value:
                effective_saved_unclassified = False
            elif human.saved_unclassified_candidate is not None:
                effective_saved_unclassified = human.saved_unclassified_candidate
            else:
                effective_saved_unclassified = meta["validation_status"] == "valid"
        else:
            gt_type = expected_type
            gt_phase = expected_phase
            gt_source = "proposed_c3_contract"
            effective_must_not_be_tor_final = must_not_be_tor_final
            effective_saved_unclassified = (
                expected_saved_unclassified
                if gt_type == DocumentType.OTHER.value
                else False
            )

        nested_members_payload: list[dict[str, Any]] = []
        seen_member_keys: set[tuple[Any, ...]] = set()
        for d_idx in _collect_descendant_indices(occ_idx, direct_children):
            d_occ = bundle.occurrences[d_idx]
            member_entry = {
                "file_name": _anonymize_filename_for_fixture(
                    sanitize_text(
                        _normalize_str(d_occ.get("file_name")), sanitization_stats
                    ),
                    token_map,
                ),
                "validated_format": d_occ.get("validated_format"),
                "validation_status": d_occ.get("validation_status"),
                "nesting_depth": int(d_occ.get("nesting_depth") or 1),
                "baseline_1_class": b1_preds[d_idx].class_label,
            }
            mkey = (
                member_entry["file_name"],
                member_entry["validated_format"],
                member_entry["validation_status"],
                member_entry["nesting_depth"],
                member_entry["baseline_1_class"],
            )
            if mkey in seen_member_keys:
                continue
            seen_member_keys.add(mkey)
            nested_members_payload.append(member_entry)
            if len(nested_members_payload) >= 10:
                break

        return {
            "fixture_id": fixture_id,
            "category": category,
            "origin": "derived_from_bundle_anonymized",
            "ground_truth_source": gt_source,
            "input": {
                "file_name": _anonymize_filename_for_fixture(
                    ctx["filename"], token_map
                ),
                "original_nested_filename": (
                    _anonymize_filename_for_fixture(
                        ctx["original_nested_filename"], token_map
                    )
                    if ctx["original_nested_filename"]
                    else None
                ),
                "parent_archive_path": [
                    _anonymize_filename_for_fixture(p, token_map)
                    for p in ctx["parent_archive_path"]
                ],
                "source_section": ctx["section"],
                "target_key": ctx["target_key"],
                "source_status_text": sanitize_text(
                    _normalize_str(proj.get("source_status_text")), sanitization_stats
                ),
                "project_state": _derive_project_state(proj),
                "validated_format": meta["validated_format"],
                "validation_status": meta["validation_status"],
                "nested_members": nested_members_payload,
            },
            "observed_baselines": {
                BASELINE_1: item["baselines"][BASELINE_1],
                BASELINE_2: item["baselines"][BASELINE_2],
                BASELINE_3: item["baselines"][BASELINE_3],
            },
            "expected_c3_contract": {
                "document_type": gt_type,
                "document_phase": gt_phase,
                "class_label": _class_label(gt_type, gt_phase),
                "saved_unclassified": effective_saved_unclassified,
                "must_not_be_tor_final": effective_must_not_be_tor_final,
                "rationale": rationale,
            },
        }

    # 1. Derived: generic ZIP with nested TOR member (up to 2 examples)
    gen_tor_candidates = [
        it
        for it in queue_items
        if "generic_zip_filename" in it["failure_tags"]
        and it["baselines"][BASELINE_1]["class_label"] == "other+unknown"
        and it["baselines"][BASELINE_3]["document_type"] == DocumentType.TOR.value
    ]
    for i, it in enumerate(gen_tor_candidates[:2], start=1):
        b3 = it["baselines"][BASELINE_3]
        cases.append(
            _make_bundle_case(
                fixture_id=f"c3_generic_zip_nested_tor_{i:02d}",
                category="generic_zip_nested_tor",
                item=it,
                expected_type=b3["document_type"],
                expected_phase=b3["document_phase"],
                expected_saved_unclassified=False,
                must_not_be_tor_final=(
                    b3["document_phase"] != DocumentPhase.FINAL.value
                ),
                rationale="Generic-named valid ZIP contains explicit nested TOR member; C3 must recover TOR semantics instead of no_artifact_evidence.",
            )
        )
        covered_categories.add("generic_zip_nested_tor")

    # 2. Derived: generic ZIP with only untyped members -> saved_unclassified (up to 2 examples)
    gen_uncls_candidates = [
        it
        for it in queue_items
        if "generic_zip_filename" in it["failure_tags"]
        and it["baselines"][BASELINE_3]["saved_unclassified"] is True
    ]
    for i, it in enumerate(gen_uncls_candidates[:2], start=1):
        cases.append(
            _make_bundle_case(
                fixture_id=f"c3_generic_zip_saved_unclassified_{i:02d}",
                category="generic_zip_saved_unclassified",
                item=it,
                expected_type=DocumentType.OTHER.value,
                expected_phase=DocumentPhase.UNKNOWN.value,
                expected_saved_unclassified=True,
                must_not_be_tor_final=True,
                rationale="Valid generic ZIP has only untyped nested files; C3 must surface saved_unclassified instead of no_artifact_evidence or false tor+final.",
            )
        )
        covered_categories.add("generic_zip_saved_unclassified")

    # 3. Derived: label-vs-context classification conflict (up to 2 examples)
    conflict_candidates = [
        it
        for it in queue_items
        if "label_context_classification_conflict" in it["failure_tags"]
        or (
            it["baselines"][BASELINE_1]["class_label"] == "other+unknown"
            and it["baselines"][BASELINE_2]["class_label"] != "other+unknown"
        )
    ]
    for i, it in enumerate(conflict_candidates[:2], start=1):
        b2 = it["baselines"][BASELINE_2]
        cases.append(
            _make_bundle_case(
                fixture_id=f"c3_label_context_conflict_{i:02d}",
                category="label_context_conflict",
                item=it,
                expected_type=b2["document_type"],
                expected_phase=b2["document_phase"],
                expected_saved_unclassified=False,
                must_not_be_tor_final=(b2["class_label"] != "tor+final"),
                rationale="Nested file has generic/form label inside typed parent section/archive; verify document-scoped context vs boilerplate handling.",
            )
        )
        covered_categories.add("label_context_conflict")

    # 4. Derived: mid_price member inside pricing archive (section-recovered mid_price)
    mid_price_nested_candidates = [
        it
        for it in queue_items
        if it["baselines"][BASELINE_1]["class_label"] == "other+unknown"
        and it["baselines"][BASELINE_2]["class_label"] == "mid_price+unknown"
    ]
    for i, it in enumerate(mid_price_nested_candidates[:1], start=1):
        cases.append(
            _make_bundle_case(
                fixture_id=f"c3_mid_price_nested_member_{i:02d}",
                category="mid_price_section_recovery",
                item=it,
                expected_type=DocumentType.MID_PRICE.value,
                expected_phase=DocumentPhase.UNKNOWN.value,
                expected_saved_unclassified=False,
                must_not_be_tor_final=True,
                rationale="Cryptic pricing member (e.g. pB0.pdf) inside mid_price archive must inherit mid_price+unknown from document-scoped provenance.",
            )
        )
        covered_categories.add("mid_price_section_recovery")

    # 5. Derived: standalone valid unclassified artifact (e.g. annoudoc/doc PDF)
    standalone_uncls = [
        it
        for it in queue_items
        if it["artifact_metadata"]["validated_format"] == "pdf"
        and it["baselines"][BASELINE_3]["saved_unclassified"] is True
    ]
    for i, it in enumerate(standalone_uncls[:1], start=1):
        cases.append(
            _make_bundle_case(
                fixture_id=f"c3_saved_unclassified_pdf_{i:02d}",
                category="saved_unclassified_standalone",
                item=it,
                expected_type=DocumentType.OTHER.value,
                expected_phase=DocumentPhase.UNKNOWN.value,
                expected_saved_unclassified=True,
                must_not_be_tor_final=True,
                rationale="Valid PDF with agency numeric filename and no section markers must be marked saved_unclassified rather than dropped or misassigned.",
            )
        )
        covered_categories.add("saved_unclassified_standalone")

    # 6. Guarantee canonical PR-C3 edge cases even if absent from historical bundle
    def _build_canonical_case(
        *,
        fixture_id: str,
        category: str,
        occ_input: dict[str, Any],
        proj_input: dict[str, Any],
        child_occs: list[dict[str, Any]],
        expected_type: str,
        expected_phase: str,
        expected_saved_unclassified: bool,
        must_not_be_tor_final: bool,
        rationale: str,
    ) -> dict[str, Any]:
        syn_occs = [occ_input] + child_occs
        syn_projs = {occ_input["canonical_id"]: proj_input}
        syn_b1 = [classify_baseline_1_label_only(o) for o in syn_occs]
        syn_b2 = [classify_baseline_2_context_aware(o, proj_input) for o in syn_occs]
        syn_b3, _ = classify_baseline_3_all(syn_occs, syn_projs, syn_b2)
        return {
            "fixture_id": fixture_id,
            "category": category,
            "origin": "canonical_synthetic_edge_case",
            "ground_truth_source": "proposed_c3_contract",
            "input": {
                "file_name": occ_input["file_name"],
                "original_nested_filename": occ_input.get("original_nested_filename"),
                "parent_archive_path": list(occ_input.get("parent_archive_path") or []),
                "source_section": occ_input.get("source_section") or "unknown",
                "target_key": occ_input.get("target_key") or "unassigned",
                "source_status_text": proj_input.get("source_status_text") or "",
                "project_state": proj_input.get("tracking_status"),
                "validated_format": occ_input.get("validated_format"),
                "validation_status": occ_input.get("validation_status"),
                "nested_members": [
                    {
                        "file_name": c["file_name"],
                        "validated_format": c.get("validated_format"),
                        "validation_status": c.get("validation_status"),
                        "nesting_depth": int(c.get("nesting_depth") or 1),
                        "baseline_1_class": syn_b1[i + 1].class_label,
                    }
                    for i, c in enumerate(child_occs)
                ],
            },
            "observed_baselines": {
                BASELINE_1: syn_b1[0].to_dict(),
                BASELINE_2: syn_b2[0].to_dict(),
                BASELINE_3: syn_b3[0].to_dict(),
            },
            "expected_c3_contract": {
                "document_type": expected_type,
                "document_phase": expected_phase,
                "class_label": _class_label(expected_type, expected_phase),
                "saved_unclassified": expected_saved_unclassified,
                "must_not_be_tor_final": must_not_be_tor_final,
                "rationale": rationale,
            },
        }

    # Canonical edge case A: mid_price vs invitation shadowing
    cases.append(
        _build_canonical_case(
            fixture_id="c3_mid_price_vs_invitation_shadowing_01",
            category="mid_price_vs_invitation_shadowing",
            occ_input={
                "canonical_id": "project-number:69000009001",
                "file_name": "pB0.pdf",
                "original_nested_filename": "pB0.pdf",
                "parent_archive_path": ["ประกาศราคากลาง.zip"],
                "source_section": "mid_price",
                "target_key": "pricing_mid_price",
                "nesting_depth": 1,
                "sha256": "0" * 64,
                "validation_status": "valid",
                "validated_format": "pdf",
            },
            proj_input={
                "canonical_id": "project-number:69000009001",
                "source_status_text": "ประกาศเชิญชวน",
                "tracking_status": ProjectState.OPEN_INVITATION.value,
            },
            child_occs=[],
            expected_type=DocumentType.MID_PRICE.value,
            expected_phase=DocumentPhase.UNKNOWN.value,
            expected_saved_unclassified=False,
            must_not_be_tor_final=True,
            rationale="Project-level 'ประกาศเชิญชวน' status must NEVER shadow document-scoped mid_price classification.",
        )
    )
    covered_categories.add("mid_price_vs_invitation_shadowing")

    # Canonical edge case B: generic ZIP on public-hearing project with nested TOR member
    cases.append(
        _build_canonical_case(
            fixture_id="c3_public_hearing_nested_tor_guard_01",
            category="public_hearing_phase_preservation",
            occ_input={
                "canonical_id": "project-number:69000009002",
                "file_name": "ฉบับแรก 01.zip",
                "original_nested_filename": None,
                "parent_archive_path": [],
                "source_section": "unknown",
                "target_key": "unassigned",
                "nesting_depth": 0,
                "sha256": "1" * 64,
                "validation_status": "valid",
                "validated_format": "zip",
            },
            proj_input={
                "canonical_id": "project-number:69000009002",
                "source_status_text": "ร่างขอบเขตของงาน รับฟังความคิดเห็น",
                "tracking_status": ProjectState.OPEN_PUBLIC_HEARING.value,
            },
            child_occs=[
                {
                    "canonical_id": "project-number:69000009002",
                    "file_name": "ขอบเขตของงาน.pdf",
                    "original_nested_filename": "ขอบเขตของงาน.pdf",
                    "parent_archive_path": ["ฉบับแรก 01.zip"],
                    "parent_archive_sha256": "1" * 64,
                    "source_section": "unknown",
                    "target_key": "unassigned",
                    "nesting_depth": 1,
                    "sha256": "2" * 64,
                    "validation_status": "valid",
                    "validated_format": "pdf",
                }
            ],
            expected_type=DocumentType.TOR.value,
            expected_phase=DocumentPhase.PUBLIC_HEARING.value,
            expected_saved_unclassified=False,
            must_not_be_tor_final=True,
            rationale="Generic ZIP containing 'ขอบเขตของงาน.pdf' on a public-hearing project must resolve to tor+public_hearing and NEVER tor+final.",
        )
    )
    covered_categories.add("public_hearing_phase_preservation")

    # Canonical edge case C: generic ZIP with conflicting draft + final TOR members -> saved_unclassified
    cases.append(
        _build_canonical_case(
            fixture_id="c3_generic_zip_conflicting_tor_phases_01",
            category="conflicting_nested_tor_phases",
            occ_input={
                "canonical_id": "project-number:69000009003",
                "file_name": "ฉบับแรก 02.zip",
                "original_nested_filename": None,
                "parent_archive_path": [],
                "source_section": "unknown",
                "target_key": "unassigned",
                "nesting_depth": 0,
                "sha256": "3" * 64,
                "validation_status": "valid",
                "validated_format": "zip",
            },
            proj_input={
                "canonical_id": "project-number:69000009003",
                "source_status_text": "",
                "tracking_status": None,
            },
            child_occs=[
                {
                    "canonical_id": "project-number:69000009003",
                    "file_name": "ร่างขอบเขตของงาน.pdf",
                    "original_nested_filename": "ร่างขอบเขตของงาน.pdf",
                    "parent_archive_path": ["ฉบับแรก 02.zip"],
                    "parent_archive_sha256": "3" * 64,
                    "source_section": "unknown",
                    "target_key": "unassigned",
                    "nesting_depth": 1,
                    "sha256": "4" * 64,
                    "validation_status": "valid",
                    "validated_format": "pdf",
                },
                {
                    "canonical_id": "project-number:69000009003",
                    "file_name": "ขอบเขตของงาน_final.pdf",
                    "original_nested_filename": "ขอบเขตของงาน_final.pdf",
                    "parent_archive_path": ["ฉบับแรก 02.zip"],
                    "parent_archive_sha256": "3" * 64,
                    "source_section": "unknown",
                    "target_key": "unassigned",
                    "nesting_depth": 1,
                    "sha256": "5" * 64,
                    "validation_status": "valid",
                    "validated_format": "pdf",
                },
            ],
            expected_type=DocumentType.OTHER.value,
            expected_phase=DocumentPhase.UNKNOWN.value,
            expected_saved_unclassified=True,
            must_not_be_tor_final=True,
            rationale="Generic ZIP containing both draft and final TOR members must fail closed to saved_unclassified instead of forcing tor+final.",
        )
    )
    covered_categories.add("conflicting_nested_tor_phases")

    # Ensure generic_zip_nested_tor and generic_zip_saved_unclassified always exist even on minimal bundles
    if "generic_zip_nested_tor" not in covered_categories:
        cases.append(
            _build_canonical_case(
                fixture_id="c3_generic_zip_nested_tor_canonical_01",
                category="generic_zip_nested_tor",
                occ_input={
                    "canonical_id": "project-number:69000009004",
                    "file_name": "ฉบับแรก 01.zip",
                    "original_nested_filename": None,
                    "parent_archive_path": [],
                    "source_section": "unknown",
                    "target_key": "unassigned",
                    "nesting_depth": 0,
                    "sha256": "6" * 64,
                    "validation_status": "valid",
                    "validated_format": "zip",
                },
                proj_input={
                    "canonical_id": "project-number:69000009004",
                    "source_status_text": "ประกาศเชิญชวน",
                    "tracking_status": ProjectState.OPEN_INVITATION.value,
                },
                child_occs=[
                    {
                        "canonical_id": "project-number:69000009004",
                        "file_name": "Attach_TOR_1.pdf",
                        "original_nested_filename": "Attach_TOR_1.pdf",
                        "parent_archive_path": ["ฉบับแรก 01.zip"],
                        "parent_archive_sha256": "6" * 64,
                        "source_section": "unknown",
                        "target_key": "unassigned",
                        "nesting_depth": 1,
                        "sha256": "7" * 64,
                        "validation_status": "valid",
                        "validated_format": "pdf",
                    }
                ],
                expected_type=DocumentType.TOR.value,
                expected_phase=DocumentPhase.FINAL.value,
                expected_saved_unclassified=False,
                must_not_be_tor_final=False,
                rationale="Generic ZIP containing nested Attach_TOR_1.pdf on an invitation project resolves to tor+final.",
            )
        )
        covered_categories.add("generic_zip_nested_tor")

    if "generic_zip_saved_unclassified" not in covered_categories:
        cases.append(
            _build_canonical_case(
                fixture_id="c3_generic_zip_saved_unclassified_canonical_01",
                category="generic_zip_saved_unclassified",
                occ_input={
                    "canonical_id": "project-number:69000009005",
                    "file_name": "69000009005_01012570.zip",
                    "original_nested_filename": None,
                    "parent_archive_path": [],
                    "source_section": "unknown",
                    "target_key": "unassigned",
                    "nesting_depth": 0,
                    "sha256": "8" * 64,
                    "validation_status": "valid",
                    "validated_format": "zip",
                },
                proj_input={
                    "canonical_id": "project-number:69000009005",
                    "source_status_text": "",
                    "tracking_status": None,
                },
                child_occs=[
                    {
                        "canonical_id": "project-number:69000009005",
                        "file_name": "annoudoc_90000001_69000009005.pdf",
                        "original_nested_filename": "annoudoc_90000001_69000009005.pdf",
                        "parent_archive_path": ["69000009005_01012570.zip"],
                        "parent_archive_sha256": "8" * 64,
                        "source_section": "unknown",
                        "target_key": "unassigned",
                        "nesting_depth": 1,
                        "sha256": "9" * 64,
                        "validation_status": "valid",
                        "validated_format": "pdf",
                    }
                ],
                expected_type=DocumentType.OTHER.value,
                expected_phase=DocumentPhase.UNKNOWN.value,
                expected_saved_unclassified=True,
                must_not_be_tor_final=True,
                rationale="Generic ZIP with only untyped numeric PDFs must surface saved_unclassified.",
            )
        )
        covered_categories.add("generic_zip_saved_unclassified")

    cases.sort(key=lambda c: c["fixture_id"])
    return sanitize_value(
        {
            "schema_version": SCHEMA_VERSION,
            "fixture_type": "pr_c3_regression_fixture",
            "tool_version": TOOL_VERSION,
            "contains_raw_bytes": False,
            "contains_pii": False,
            "taxonomy": {
                "document_types": list(VALID_DOCUMENT_TYPES),
                "document_phases": list(VALID_DOCUMENT_PHASES),
                "candidate_states": ["saved_unclassified"],
            },
            "case_count": len(cases),
            "covered_categories": sorted(covered_categories),
            "cases": cases,
        },
        sanitization_stats,
    )


def _render_eval_report_md(metrics: Mapping[str, Any]) -> str:
    """Render deterministic human-readable Markdown benchmark & error analysis report."""
    counts = metrics["corpus_counts"]
    queue_summary = metrics["review_queue_summary"]
    b_dist_unique = metrics["baseline_distributions"]["deduplicated_unique_content"]
    b_dist_occ = metrics["baseline_distributions"]["all_occurrences"]
    proj_buckets = metrics["project_artifact_buckets_by_baseline"]
    disagreements = metrics["baseline_disagreements"]
    suc_cov = metrics["saved_unclassified_coverage"]
    sup = metrics.get("supervised_evaluation")

    lines: list[str] = [
        "# DI-02 (COL-03): Document Classification Reference & Evaluation Report",
        "",
        f"- **Schema version:** `{metrics['schema_version']}`",
        f"- **Tool version:** `{metrics['tool_version']}`",
        f"- **Evaluation mode:** `{metrics['evaluation_mode']}`",
        f"- **Source DI-01 schema:** `{metrics['source_di01_schema_version']}`",
        "",
        "## 1. Corpus & Deduplication Overview",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Unique canonical projects | {counts['projects']} |",
        f"| Total artifact occurrences | {counts['artifact_occurrences']} |",
        f"| Hashed artifact occurrences | {counts['hashed_occurrences']} |",
        f"| Unhashed occurrences (e.g. `input_too_large`) | {counts['unhashed_occurrences']} |",
        f"| Deduplicated unique SHA-256 contents | {counts['unique_sha256_contents']} |",
        f"| Deduplication reduction | {counts['deduplication_reduction_ratio']:.4f} ({counts['deduplication_reduction_ratio'] * 100:.2f}%) |",
        f"| Priority human-review sample size | {queue_summary['in_priority_review_sample_count']} |",
        f"| `saved_unclassified` candidates (unique contents) | {suc_cov['unique_content_saved_unclassified_count']} |",
        "",
        "## 2. Prioritized Human-Review Queue Breakdown",
        "",
        "| Priority Bucket | Unique SHA-256 Count | In Priority Sample |",
        "|---|---:|---:|",
    ]
    for bucket in PRIORITY_BUCKETS:
        total_b = queue_summary["counts_by_priority_bucket"].get(bucket, 0)
        in_sample_b = queue_summary["priority_sample_by_bucket"].get(bucket, 0)
        lines.append(f"| `{bucket}` | {total_b} | {in_sample_b} |")

    lines.extend(
        [
            "",
            "## 3. Baseline Class Distributions",
            "",
            "### 3.1 Deduplicated Unique SHA-256 Contents",
            "",
            "| `document_type+document_phase` | Baseline 1 (Label-Only) | Baseline 2 (Context-Aware) | Baseline 3 (Nested-ZIP + Unclassified) |",
            "|---|---:|---:|---:|",
        ]
    )
    all_classes = sorted(
        set(CANONICAL_CLASS_ORDER)
        | set(b_dist_unique[BASELINE_1].keys())
        | set(b_dist_unique[BASELINE_2].keys())
        | set(b_dist_unique[BASELINE_3].keys())
    )
    ordered_classes = [c for c in CANONICAL_CLASS_ORDER if c in all_classes] + [
        c for c in all_classes if c not in CANONICAL_CLASS_ORDER
    ]
    for cls in ordered_classes:
        lines.append(
            f"| `{cls}` | {b_dist_unique[BASELINE_1].get(cls, 0)} | "
            f"{b_dist_unique[BASELINE_2].get(cls, 0)} | {b_dist_unique[BASELINE_3].get(cls, 0)} |"
        )

    lines.extend(
        [
            "",
            "### 3.2 All Artifact Occurrences",
            "",
            "| `document_type+document_phase` | Baseline 1 (Label-Only) | Baseline 2 (Context-Aware) | Baseline 3 (Nested-ZIP + Unclassified) |",
            "|---|---:|---:|---:|",
        ]
    )
    for cls in ordered_classes:
        lines.append(
            f"| `{cls}` | {b_dist_occ[BASELINE_1].get(cls, 0)} | "
            f"{b_dist_occ[BASELINE_2].get(cls, 0)} | {b_dist_occ[BASELINE_3].get(cls, 0)} |"
        )

    lines.extend(
        [
            "",
            "### 3.3 Project-Level Artifact Bucket Comparison",
            "",
            "| Project Artifact Bucket | Baseline 1 | Baseline 2 | Baseline 3 |",
            "|---|---:|---:|---:|",
        ]
    )
    all_buckets = sorted(
        set(proj_buckets[BASELINE_1].keys())
        | set(proj_buckets[BASELINE_2].keys())
        | set(proj_buckets[BASELINE_3].keys())
    )
    for bucket in all_buckets:
        lines.append(
            f"| `{bucket}` | {proj_buckets[BASELINE_1].get(bucket, 0)} | "
            f"{proj_buckets[BASELINE_2].get(bucket, 0)} | {proj_buckets[BASELINE_3].get(bucket, 0)} |"
        )

    lines.extend(
        [
            "",
            "## 4. Pairwise Baseline Disagreements (Unique SHA-256 Contents)",
            "",
            "| Comparison | Disagreements | Rate | Top Transitions |",
            "|---|---:|---:|---|",
        ]
    )
    for pair_key, label in (
        ("b1_vs_b2", "Baseline 1 vs Baseline 2"),
        ("b2_vs_b3", "Baseline 2 vs Baseline 3"),
        ("b1_vs_b3", "Baseline 1 vs Baseline 3"),
    ):
        d = disagreements[pair_key]
        top_t = (
            ", ".join(
                f"`{k}` ({v})" for k, v in list(d["transition_counts"].items())[:4]
            )
            or "none"
        )
        lines.append(
            f"| {label} | {d['disagreement_count']} | {d['disagreement_rate'] * 100:.2f}% | {top_t} |"
        )

    lines.extend(
        [
            "",
            "## 5. PR-C3 `saved_unclassified` Candidate Coverage",
            "",
            "| Metric | Count |",
            "|---|---:|",
            f"| Unique contents flagged `saved_unclassified` (Baseline 3) | {suc_cov['unique_content_saved_unclassified_count']} |",
            f"| Artifact occurrences flagged `saved_unclassified` (Baseline 3) | {suc_cov['occurrence_saved_unclassified_count']} |",
            f"| Generic ZIPs promoted via nested members (Baseline 3) | {suc_cov['generic_zips_promoted_unique_count']} |",
            f"| Generic ZIPs held in `saved_unclassified` (Baseline 3) | {suc_cov['generic_zips_saved_unclassified_unique_count']} |",
            f"| Projects rescued from `no_artifact_evidence` to `saved_unclassified` | {proj_buckets[BASELINE_3].get('saved_unclassified', 0)} |",
            "",
            "### Baseline 3 Promotion / Hold Reasons (Unique Contents)",
            "",
            "| Reason | Unique SHA-256 Count |",
            "|---|---:|",
        ]
    )
    for reason, cnt in sorted(
        suc_cov["baseline3_promotion_reasons_unique"].items(),
        key=lambda kv: (-kv[1], kv[0]),
    ):
        lines.append(f"| `{reason}` | {cnt} |")

    if sup is not None:
        ls = sup["labels_summary"]
        lines.extend(
            [
                "",
                "## 6. Supervised Evaluation Against Human-Reviewed Ground Truth",
                "",
                f"- **Reviewed unique contents evaluated:** {ls['matched_reviewed_unique_contents']}",
                f"- **Ambiguous unique contents (tracked separately):** {ls['matched_ambiguous_unique_contents']}",
                f"- **Unreviewed rows in CSV:** {ls['matched_unreviewed_unique_contents']}",
                "",
                "### 6.1 Summary Metrics & Critical C3 Risk (Incorrect `tor+final` Assignments)",
                "",
                "| Baseline | Accuracy | Macro F1 | Weighted F1 | Incorrect `tor+final` (FP) | `tor+final` FDR | Occurrence-Weighted Acc |",
                "|---|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for bname in BASELINE_NAMES:
            u = sup["baselines"][bname]["deduplicated_unique_content"]
            w = sup["baselines"][bname]["occurrence_weighted"]
            ftf = u["incorrect_tor_final_assignments"]
            lines.append(
                f"| `{bname}` | {u['accuracy']:.4f} | {u['macro_f1']:.4f} | {u['weighted_f1']:.4f} | "
                f"{ftf['count']} | {ftf['false_discovery_rate']:.4f} | {w['accuracy']:.4f} |"
            )

        for bname in BASELINE_NAMES:
            u = sup["baselines"][bname]["deduplicated_unique_content"]
            lines.extend(
                [
                    "",
                    f"### 6.2 Per-Class Metrics — `{bname}` (Unique Contents)",
                    "",
                    "| Class | Precision | Recall | F1 | Support |",
                    "|---|---:|---:|---:|---:|",
                ]
            )
            for cls, stats in u["per_class"].items():
                if stats["support"] > 0 or stats["fp"] > 0:
                    lines.append(
                        f"| `{cls}` | {stats['precision']:.4f} | {stats['recall']:.4f} | "
                        f"{stats['f1']:.4f} | {stats['support']} |"
                    )

            cm = u["confusion_matrix"]
            active_cm_labels = [
                lbl
                for lbl in cm.keys()
                if sum(cm[lbl].values()) > 0 or sum(cm[r][lbl] for r in cm) > 0
            ]
            if active_cm_labels:
                header = (
                    "| True \\ Pred | "
                    + " | ".join(f"`{c}`" for c in active_cm_labels)
                    + " |"
                )
                sep = "|---|" + "|".join("---:" for _ in active_cm_labels) + "|"
                lines.extend(
                    ["", f"#### Confusion Matrix — `{bname}`", "", header, sep]
                )
                for t_lbl in active_cm_labels:
                    row_vals = " | ".join(
                        str(cm[t_lbl][p_lbl]) for p_lbl in active_cm_labels
                    )
                    lines.append(f"| `{t_lbl}` | {row_vals} |")

        b3_suc = sup["baselines"][BASELINE_3]["saved_unclassified_evaluation"]
        lines.extend(
            [
                "",
                "### 6.3 Baseline 3 `saved_unclassified` Recall & Safety",
                "",
                "| Metric | Value |",
                "|---|---:|",
                f"| True `other+unknown` captured as `saved_unclassified` | {b3_suc['captured_true_other_unknown']} / {b3_suc['true_other_unknown_total']} ({b3_suc['recall_on_true_other_unknown'] * 100:.2f}%) |",
                f"| Ambiguous items safely held in `saved_unclassified` | {b3_suc['ambiguous_safely_saved_unclassified']} / {b3_suc['ambiguous_items_total']} |",
                f"| Ambiguous items incorrectly assigned `tor+final` | {b3_suc['ambiguous_assigned_tor_final']} |",
            ]
        )
    else:
        lines.extend(
            [
                "",
                "## 6. Supervised Evaluation Status (Pre-Review Mode)",
                "",
                "No `--labels-csv` ground-truth file was supplied for this run. Complete human review in "
                "`di02_review_sheet.csv` (prioritizing `P1_label_context_conflict` and `P2_generic_zip_or_no_evidence_valid`), "
                "then re-run with `--labels-csv <reviewed.csv>` to compute precision, recall, F1, confusion matrices, "
                "and incorrect `tor+final` assignment rates.",
            ]
        )

    lines.extend(
        [
            "",
            "## 7. PR-C3 Sanitized Regression Fixture Summary",
            "",
            f"- **Fixture cases exported:** {metrics['regression_fixture_summary']['case_count']}",
            f"- **Covered categories:** {', '.join(f'`{c}`' for c in metrics['regression_fixture_summary']['covered_categories'])}",
            f"- **Sanitization redactions applied:** {metrics['sanitization_stats']['total_redactions']}",
            "",
        ]
    )
    return "\n".join(lines)


def build_di02_artifacts(
    bundle_path: Path | str,
    *,
    labels_csv_path: Path | str | None = None,
    stratified_sample_per_class: int = 15,
) -> dict[str, Any]:
    """Run the full offline DI-02 pipeline in memory and return all sanitized artifacts."""
    bundle = load_di01_bundle(bundle_path)
    human_labels = (
        load_human_labels_csv(labels_csv_path) if labels_csv_path is not None else None
    )
    sanitization_stats = SanitizationStats()

    # 1. Run all 3 baselines over every occurrence
    b1_preds = [classify_baseline_1_label_only(occ) for occ in bundle.occurrences]
    b2_preds = [
        classify_baseline_2_context_aware(
            occ, bundle.projects.get(_normalize_str(occ.get("canonical_id")))
        )
        for occ in bundle.occurrences
    ]
    b3_preds, direct_children = classify_baseline_3_all(
        bundle.occurrences, bundle.projects, b2_preds
    )

    # 2. Build deduplicated prioritized human-review queue
    queue_items = _build_deduplicated_review_queue(
        bundle,
        b1_preds,
        b2_preds,
        b3_preds,
        direct_children,
        human_labels=human_labels,
        stratified_sample_per_class=stratified_sample_per_class,
        sanitization_stats=sanitization_stats,
    )
    review_sheet_csv = _render_review_sheet_csv(queue_items)

    # 3. Compute corpus distributions, disagreements, and saved_unclassified coverage
    hashed_count = sum(1 for o in bundle.occurrences if _normalize_str(o.get("sha256")))
    unhashed_count = len(bundle.occurrences) - hashed_count
    unique_count = len(queue_items)

    b_dist_unique = {
        bname: dict(
            sorted(
                Counter(
                    it["baselines"][bname]["class_label"] for it in queue_items
                ).items()
            )
        )
        for bname in BASELINE_NAMES
    }
    b_dist_occ = {
        BASELINE_1: dict(sorted(Counter(p.class_label for p in b1_preds).items())),
        BASELINE_2: dict(sorted(Counter(p.class_label for p in b2_preds).items())),
        BASELINE_3: dict(sorted(Counter(p.class_label for p in b3_preds).items())),
    }

    proj_buckets = _compute_project_buckets_by_baseline(
        bundle, b1_preds, b2_preds, b3_preds
    )

    disagreements = {
        "b1_vs_b2": _compute_pairwise_disagreement(queue_items, BASELINE_1, BASELINE_2),
        "b2_vs_b3": _compute_pairwise_disagreement(queue_items, BASELINE_2, BASELINE_3),
        "b1_vs_b3": _compute_pairwise_disagreement(queue_items, BASELINE_1, BASELINE_3),
    }

    promo_reasons_unique = Counter(
        it["baselines"][BASELINE_3]["promotion_reason"] or "preserved_baseline_2"
        for it in queue_items
    )
    generic_zips_promoted = sum(
        1
        for it in queue_items
        if "generic_zip_filename" in it["failure_tags"]
        and it["baselines"][BASELINE_2]["class_label"] == "other+unknown"
        and it["baselines"][BASELINE_3]["class_label"] != "other+unknown"
    )
    generic_zips_suc = sum(
        1
        for it in queue_items
        if "generic_zip_filename" in it["failure_tags"]
        and it["baselines"][BASELINE_3]["saved_unclassified"] is True
    )

    counts_by_bucket = Counter(it["priority_bucket"] for it in queue_items)
    sample_by_bucket = Counter(
        it["priority_bucket"] for it in queue_items if it["in_priority_review_sample"]
    )

    # 4. Build anonymized PR-C3 regression fixture
    regression_fixture = build_pr_c3_regression_fixture(
        bundle,
        queue_items,
        b1_preds,
        b2_preds,
        b3_preds,
        direct_children,
        human_labels=human_labels,
        sanitization_stats=sanitization_stats,
    )

    # 5. Optional supervised evaluation when --labels-csv supplied
    occurrence_preds_by_sha: dict[str, dict[str, list[str]]] = {
        bname: defaultdict(list) for bname in BASELINE_NAMES
    }
    for idx, occ in enumerate(bundle.occurrences):
        sha = _normalize_str(occ.get("sha256")).casefold()
        if not sha:
            continue
        occurrence_preds_by_sha[BASELINE_1][sha].append(b1_preds[idx].class_label)
        occurrence_preds_by_sha[BASELINE_2][sha].append(b2_preds[idx].class_label)
        occurrence_preds_by_sha[BASELINE_3][sha].append(b3_preds[idx].class_label)

    supervised_eval = (
        evaluate_baselines_against_labels(
            queue_items,
            human_labels,
            occurrence_preds_by_sha=occurrence_preds_by_sha,
        )
        if human_labels is not None
        else None
    )

    extra_home_prefixes: list[str] = [str(Path(bundle_path).resolve().parent)]
    if labels_csv_path is not None:
        extra_home_prefixes.append(str(Path(labels_csv_path).resolve().parent))

    metrics: dict[str, Any] = sanitize_value(
        {
            "schema_version": SCHEMA_VERSION,
            "tool_version": TOOL_VERSION,
            "source_di01_schema_version": bundle.metadata.get("schema_version"),
            "evaluation_mode": (
                "supervised_evaluation"
                if supervised_eval is not None
                else "pre_review_baseline"
            ),
            "taxonomy": {
                "document_types": list(VALID_DOCUMENT_TYPES),
                "document_phases": list(VALID_DOCUMENT_PHASES),
                "review_statuses": list(VALID_REVIEW_STATUSES),
            },
            "corpus_counts": {
                "projects": len(bundle.projects),
                "artifact_occurrences": len(bundle.occurrences),
                "hashed_occurrences": hashed_count,
                "unhashed_occurrences": unhashed_count,
                "unique_sha256_contents": unique_count,
                "deduplication_reduction_ratio": _safe_div(
                    max(0, hashed_count - unique_count), hashed_count
                ),
            },
            "review_queue_summary": {
                "total_unique_contents": unique_count,
                "in_priority_review_sample_count": sum(
                    1 for it in queue_items if it["in_priority_review_sample"]
                ),
                "stratified_sample_per_class": int(stratified_sample_per_class),
                "counts_by_priority_bucket": {
                    b: counts_by_bucket.get(b, 0) for b in PRIORITY_BUCKETS
                },
                "priority_sample_by_bucket": {
                    b: sample_by_bucket.get(b, 0) for b in PRIORITY_BUCKETS
                },
            },
            "baseline_distributions": {
                "deduplicated_unique_content": b_dist_unique,
                "all_occurrences": b_dist_occ,
            },
            "project_artifact_buckets_by_baseline": proj_buckets,
            "baseline_disagreements": disagreements,
            "saved_unclassified_coverage": {
                "unique_content_saved_unclassified_count": sum(
                    1
                    for it in queue_items
                    if it["baselines"][BASELINE_3]["saved_unclassified"]
                ),
                "occurrence_saved_unclassified_count": sum(
                    1 for p in b3_preds if p.saved_unclassified
                ),
                "generic_zips_promoted_unique_count": generic_zips_promoted,
                "generic_zips_saved_unclassified_unique_count": generic_zips_suc,
                "baseline3_promotion_reasons_unique": dict(
                    sorted(promo_reasons_unique.items())
                ),
            },
            "supervised_evaluation": supervised_eval,
            "regression_fixture_summary": {
                "case_count": regression_fixture["case_count"],
                "covered_categories": regression_fixture["covered_categories"],
            },
            "sanitization_stats": {},
        },
        sanitization_stats,
        extra_home_prefixes=extra_home_prefixes,
    )
    stats_dict = sanitization_stats.to_dict()
    stats_dict["total_redactions"] = sanitization_stats.total_redactions
    metrics["sanitization_stats"] = stats_dict

    eval_report_md = _render_eval_report_md(metrics)

    return {
        "review_queue": queue_items,
        "review_sheet_csv": review_sheet_csv,
        "eval_metrics": metrics,
        "eval_report_md": eval_report_md,
        "pr_c3_regression_fixture": regression_fixture,
    }


def write_di02_outputs(
    output_dir: Path | str,
    artifacts: Mapping[str, Any],
    *,
    extra_forbidden_literals: Sequence[str] = (),
) -> dict[str, Path]:
    """Fail-closed sanitize-verify and write all 5 DI-02 output files deterministically."""
    out_dir = Path(output_dir)

    queue_jsonl = "\n".join(
        json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for rec in artifacts["review_queue"]
    ) + ("\n" if artifacts["review_queue"] else "")
    review_csv = str(artifacts["review_sheet_csv"])
    metrics_json = (
        json.dumps(
            artifacts["eval_metrics"], ensure_ascii=False, indent=2, sort_keys=True
        )
        + "\n"
    )
    report_md = str(artifacts["eval_report_md"])
    fixture_json = (
        json.dumps(
            artifacts["pr_c3_regression_fixture"],
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )

    # Fail-closed leak check on EVERY serialized payload BEFORE writing any file.
    payloads: dict[str, str] = {
        "di02_review_queue.jsonl": queue_jsonl,
        "di02_review_sheet.csv": review_csv,
        "di02_eval_metrics.json": metrics_json,
        "di02_eval_report.md": report_md,
        "di02_pr_c3_regression_fixture.json": fixture_json,
    }
    for filename, content in payloads.items():
        try:
            verify_no_leaks(content, extra_forbidden_literals=extra_forbidden_literals)
        except SanitizationGateError as exc:
            raise SanitizationGateError(
                f"DI-02 fail-closed gate blocked {filename}: {exc}"
            ) from exc

    out_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    for filename, content in payloads.items():
        dest = out_dir / filename
        _atomic_write_text(dest, content)
        written[filename] = dest
    return written


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "DI-02 (COL-03) Offline Human-Reviewed Document Classification "
            "Reference Pack, Benchmark & PR-C3 Regression Fixture Generator."
        )
    )
    parser.add_argument(
        "--bundle",
        required=True,
        help="Path to sanitized DI-01 bundle JSONL (di01_bundle.jsonl).",
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        help="Private output directory outside git for DI-02 artifacts.",
    )
    parser.add_argument(
        "--labels-csv",
        default=None,
        help=(
            "Optional human-reviewed labels CSV (same schema as di02_review_sheet.csv). "
            "When provided, computes supervised precision/recall/F1, confusion matrices, "
            "and incorrect tor+final assignments."
        ),
    )
    parser.add_argument(
        "--stratified-sample-per-class",
        type=int,
        default=15,
        help="Max stratified sample size per classified class for P4 priority review (default: 15).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    bundle_path = Path(args.bundle).resolve()
    labels_path = Path(args.labels_csv).resolve() if args.labels_csv else None
    output_dir = Path(args.output_dir).resolve()

    artifacts = build_di02_artifacts(
        bundle_path=bundle_path,
        labels_csv_path=labels_path,
        stratified_sample_per_class=args.stratified_sample_per_class,
    )
    forbidden = [str(bundle_path.parent)]
    if labels_path is not None:
        forbidden.append(str(labels_path.parent))
    written = write_di02_outputs(
        output_dir=output_dir,
        artifacts=artifacts,
        extra_forbidden_literals=forbidden,
    )

    metrics = artifacts["eval_metrics"]
    print(
        f"DI-02 complete ({metrics['evaluation_mode']}): "
        f"{metrics['corpus_counts']['unique_sha256_contents']} unique SHA-256 contents "
        f"from {metrics['corpus_counts']['artifact_occurrences']} occurrences -> "
        f"{len(written)} files written to {output_dir.name}/"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
