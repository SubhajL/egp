"""Deterministic synthetic unit tests for DI-02 (COL-03) classification evaluation.

All fixtures are synthetic and created under pytest ``tmp_path``; zero real
historical exports, credentials, or external network calls are used.
"""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from notebooks.di01.build_di01_bundle import SanitizationGateError  # noqa: E402
from notebooks.di02.evaluate_classification import (  # noqa: E402
    BASELINE_1,
    BASELINE_2,
    BASELINE_3,
    PRIORITY_P1_CONFLICT,
    PRIORITY_P2_GENERIC_OR_NO_EVIDENCE,
    PRIORITY_P3_OTHER_UNKNOWN,
    PRIORITY_P4_STRATIFIED_CLASSIFIED,
    PRIORITY_P5_REMAINING_CLASSIFIED,
    SCHEMA_VERSION,
    _anonymize_filename_for_fixture,
    build_di02_artifacts,
    classify_baseline_2_context_aware,
    classify_baseline_3_all,
    load_human_labels_csv,
    main,
    write_di02_outputs,
)


def _sha(tag: str) -> str:
    return hashlib.sha256(tag.encode("utf-8")).hexdigest()


def _make_occ(
    *,
    canonical_id: str,
    project_number: str | None,
    file_name: str,
    sha_tag: str | None,
    source_section: str = "unknown",
    target_key: str = "unassigned",
    original_nested_filename: str | None = None,
    parent_archive_path: list[str] | None = None,
    parent_archive_sha256: str | None = None,
    nesting_depth: int = 0,
    validation_status: str = "valid",
    validated_format: str | None = "pdf",
    validation_reason: str | None = None,
    size_bytes: int = 2048,
    pdf_page_count: int | None = 2,
    lbl_cls: tuple[str, str] = ("other", "unknown"),
    ctx_cls: tuple[str, str] = ("other", "unknown"),
    failure_tags: list[str] | None = None,
) -> dict[str, object]:
    return {
        "record_type": "artifact_occurrence",
        "schema_version": "di01.v1",
        "canonical_id": canonical_id,
        "project_number": project_number,
        "source_section": source_section,
        "target_key": target_key,
        "file_name": file_name,
        "original_nested_filename": original_nested_filename,
        "parent_archive_path": list(parent_archive_path or []),
        "parent_archive_sha256": parent_archive_sha256,
        "nesting_depth": nesting_depth,
        "sha256": _sha(sha_tag) if sha_tag is not None else None,
        "size_bytes": size_bytes,
        "validation_status": validation_status,
        "validated_format": validated_format,
        "validation_reason": validation_reason,
        "pdf_page_count": pdf_page_count,
        "classification_label_only": {
            "document_type": lbl_cls[0],
            "document_phase": lbl_cls[1],
            "matched_markers": [],
        },
        "classification_context_aware": {
            "document_type": ctx_cls[0],
            "document_phase": ctx_cls[1],
            "matched_markers": [],
        },
        "known_failure_tags": list(failure_tags or []),
    }


def _make_project(
    *,
    canonical_id: str,
    project_number: str | None,
    source_status_text: str | None = None,
    tracking_status: str | None = None,
    artifact_bucket_reported: str | None = None,
    artifact_bucket_recomputed: str = "no_artifact_evidence",
    known_failure_tags: list[str] | None = None,
    artifact_sha256s: list[str] | None = None,
) -> dict[str, object]:
    return {
        "record_type": "project",
        "schema_version": "di01.v1",
        "canonical_id": canonical_id,
        "canonical_fingerprint": _sha(f"fp:{canonical_id}"),
        "project_number": project_number,
        "aliases": [],
        "project_name": f"Synthetic Project {project_number or canonical_id}",
        "keyword": "วิเคราะห์ข้อมูล",
        "keywords": ["วิเคราะห์ข้อมูล"],
        "declared_site_year": 2570,
        "agency": "หน่วยงานทดสอบจำลอง",
        "procurement_method": "วิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding)",
        "budget_thb": 2500000.0,
        "proposal_submission_date": "2026-12-20",
        "source_status_text": source_status_text,
        "tracking_status": tracking_status,
        "stage_eligibility": {
            "eligible": True,
            "outcome": "eligible_invitation",
            "is_invitation_stage": True,
            "is_discoverable_stage": True,
            "is_preliminary_pricing": False,
        },
        "exclusion": {
            "excluded": False,
            "outcome": "included",
            "matched_rules": [],
            "matched_fields": [],
        },
        "artifact_bucket_reported": artifact_bucket_reported,
        "artifact_bucket_recomputed": artifact_bucket_recomputed,
        "known_failure_tags": list(known_failure_tags or []),
        "artifact_sha256s": list(artifact_sha256s or []),
    }


def _write_synthetic_di01_bundle(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """Create a rich synthetic di01_bundle.jsonl exercising all DI-02 & C3 paths."""
    shas = {
        "gen_zip_tor": _sha("gen_zip_tor"),
        "nested_tor_pdf": _sha("nested_tor_pdf"),
        "gen_zip_untyped": _sha("gen_zip_untyped"),
        "untyped_pdf": _sha("untyped_pdf"),
        "mid_price_pb0": _sha("mid_price_pb0"),
        "mid_price_zip": _sha("mid_price_zip"),
        "bid_bond_conflict": _sha("bid_bond_conflict"),
        "tor_parent_zip": _sha("tor_parent_zip"),
        "inv_pdf": _sha("inv_pdf"),
        "ph_zip": _sha("ph_zip"),
        "ph_inner_tor": _sha("ph_inner_tor"),
        "conflict_zip": _sha("conflict_zip"),
        "conflict_draft_tor": _sha("conflict_draft_tor"),
        "conflict_final_tor": _sha("conflict_final_tor"),
        "tor_extra_1": _sha("tor_extra_1"),
        "tor_extra_2": _sha("tor_extra_2"),
        "corrupt_pdf": _sha("corrupt_pdf"),
    }

    projects = [
        # P1: Generic ZIP with nested TOR + no_artifact_evidence_with_valid_files
        _make_project(
            canonical_id="project-number:69109254767",
            project_number="69109254767",
            source_status_text="ประกาศเชิญชวน",
            tracking_status="open_invitation",
            artifact_bucket_reported="no_artifact_evidence",
            artifact_bucket_recomputed="final_tor_downloaded",
            known_failure_tags=[
                "generic_zip_filename",
                "no_artifact_evidence_with_valid_files",
            ],
        ),
        # P2: Generic ZIP with only untyped PDFs -> rescued as saved_unclassified
        _make_project(
            canonical_id="project-number:69109052856",
            project_number="69109052856",
            source_status_text=None,
            artifact_bucket_recomputed="no_artifact_evidence",
            known_failure_tags=["generic_zip_filename"],
        ),
        # P3: Invitation-stage project with mid_price archive + pB0.pdf (tests mid_price vs invitation shadowing!)
        # plus TOR archive containing boilerplate Bid Bond.pdf (tests label_context_classification_conflict + false tor+final!)
        _make_project(
            canonical_id="project-number:69089190619",
            project_number="69089190619",
            source_status_text="ประกาศเชิญชวน",
            tracking_status="open_invitation",
            artifact_bucket_recomputed="final_tor_downloaded",
            known_failure_tags=["label_context_classification_conflict"],
        ),
        # P4: Public hearing project with generic ZIP containing ขอบเขตของงาน.pdf (must NOT become tor+final!)
        _make_project(
            canonical_id="project-number:69099728298",
            project_number="69099728298",
            source_status_text="ร่างขอบเขตของงาน รับฟังความคิดเห็น",
            tracking_status="open_public_hearing",
            artifact_bucket_recomputed="draft_plus_pricing",
            known_failure_tags=["generic_zip_filename"],
        ),
        # P5: Generic ZIP with conflicting draft + final TOR members + extra tor+final docs for stratification overflow
        _make_project(
            canonical_id="project-number:69079000001",
            project_number="69079000001",
            source_status_text="ประกาศเชิญชวน",
            tracking_status="open_invitation",
            artifact_bucket_recomputed="final_tor_downloaded",
            known_failure_tags=["generic_zip_filename"],
        ),
    ]

    occurrences = [
        # --- Project 1: generic ZIP containing nested TOR PDF (duplicated across P1 & P3) ---
        _make_occ(
            canonical_id="project-number:69109254767",
            project_number="69109254767",
            file_name="ฉบับแรก 01.zip",
            sha_tag="gen_zip_tor",
            source_section="unknown",
            target_key="unassigned",
            nesting_depth=0,
            validated_format="zip",
            pdf_page_count=None,
            lbl_cls=("other", "unknown"),
            ctx_cls=("other", "unknown"),
            failure_tags=["generic_zip_filename"],
        ),
        _make_occ(
            canonical_id="project-number:69109254767",
            project_number="69109254767",
            file_name="Attach_TOR_1.pdf",
            sha_tag="nested_tor_pdf",
            source_section="unknown",
            target_key="unassigned",
            original_nested_filename="specs/Attach_TOR_1.pdf",
            parent_archive_path=["ฉบับแรก 01.zip"],
            parent_archive_sha256=shas["gen_zip_tor"],
            nesting_depth=1,
            validated_format="pdf",
            lbl_cls=("tor", "final"),
            ctx_cls=("tor", "final"),
        ),
        # Duplicate occurrence of nested_tor_pdf in Project 3 to verify SHA-256 deduplication!
        _make_occ(
            canonical_id="project-number:69089190619",
            project_number="69089190619",
            file_name="Attach_TOR_1.pdf",
            sha_tag="nested_tor_pdf",
            source_section="tor",
            target_key="tor",
            original_nested_filename="Attach_TOR_1.pdf",
            parent_archive_path=["เอกสารประกวดราคา.zip"],
            parent_archive_sha256=shas["tor_parent_zip"],
            nesting_depth=1,
            validated_format="pdf",
            lbl_cls=("tor", "final"),
            ctx_cls=("tor", "final"),
        ),
        # --- Project 2: generic ZIP containing only untyped PDF ---
        _make_occ(
            canonical_id="project-number:69109052856",
            project_number="69109052856",
            file_name="69109052856_01052569.zip",
            sha_tag="gen_zip_untyped",
            source_section="unknown",
            target_key="unassigned",
            nesting_depth=0,
            validated_format="zip",
            pdf_page_count=None,
            failure_tags=["generic_zip_filename"],
        ),
        _make_occ(
            canonical_id="project-number:69109052856",
            project_number="69109052856",
            file_name="annoudoc_2500800000_69109052856.pdf",
            sha_tag="untyped_pdf",
            source_section="unknown",
            target_key="unassigned",
            original_nested_filename="annoudoc_2500800000_69109052856.pdf",
            parent_archive_path=["69109052856_01052569.zip"],
            parent_archive_sha256=shas["gen_zip_untyped"],
            nesting_depth=1,
            validated_format="pdf",
        ),
        # --- Project 3: mid_price archive + pB0.pdf on invitation project, plus TOR archive + Bid Bond conflict + Invitation PDF ---
        _make_occ(
            canonical_id="project-number:69089190619",
            project_number="69089190619",
            file_name="ประกาศราคากลาง.zip",
            sha_tag="mid_price_zip",
            source_section="mid_price",
            target_key="mid_price",
            nesting_depth=0,
            validated_format="zip",
            pdf_page_count=None,
            lbl_cls=("mid_price", "unknown"),
            ctx_cls=("mid_price", "unknown"),
        ),
        _make_occ(
            canonical_id="project-number:69089190619",
            project_number="69089190619",
            file_name="pB0.pdf",
            sha_tag="mid_price_pb0",
            source_section="mid_price",
            target_key="mid_price",
            original_nested_filename="pB0.pdf",
            parent_archive_path=["ประกาศราคากลาง.zip"],
            parent_archive_sha256=shas["mid_price_zip"],
            nesting_depth=1,
            validated_format="pdf",
            lbl_cls=("other", "unknown"),
            ctx_cls=("other", "unknown"),
        ),
        _make_occ(
            canonical_id="project-number:69089190619",
            project_number="69089190619",
            file_name="เอกสารประกวดราคา.zip",
            sha_tag="tor_parent_zip",
            source_section="tor",
            target_key="tor",
            nesting_depth=0,
            validated_format="zip",
            pdf_page_count=None,
            lbl_cls=("tor", "final"),
            ctx_cls=("tor", "final"),
        ),
        _make_occ(
            canonical_id="project-number:69089190619",
            project_number="69089190619",
            file_name="Bid Bond.pdf",
            sha_tag="bid_bond_conflict",
            source_section="tor",
            target_key="tor",
            original_nested_filename="Bid Bond.pdf",
            parent_archive_path=["เอกสารประกวดราคา.zip"],
            parent_archive_sha256=shas["tor_parent_zip"],
            nesting_depth=1,
            validated_format="pdf",
            lbl_cls=("other", "unknown"),
            ctx_cls=("tor", "final"),
            failure_tags=["label_context_classification_conflict"],
        ),
        # Second occurrence of Bid Bond.pdf in Project 2 with unknown section (cross-occurrence disagreement)
        _make_occ(
            canonical_id="project-number:69109052856",
            project_number="69109052856",
            file_name="Bid Bond.pdf",
            sha_tag="bid_bond_conflict",
            source_section="unknown",
            target_key="unassigned",
            original_nested_filename="Bid Bond.pdf",
            parent_archive_path=["69109052856_01052569.zip"],
            parent_archive_sha256=shas["gen_zip_untyped"],
            nesting_depth=1,
            validated_format="pdf",
            lbl_cls=("other", "unknown"),
            ctx_cls=("other", "unknown"),
        ),
        _make_occ(
            canonical_id="project-number:69089190619",
            project_number="69089190619",
            file_name="ประกาศเชิญชวน.pdf",
            sha_tag="inv_pdf",
            source_section="invitation",
            target_key="invitation",
            nesting_depth=0,
            validated_format="pdf",
            lbl_cls=("invitation", "unknown"),
            ctx_cls=("invitation", "unknown"),
        ),
        # --- Project 4: public hearing generic ZIP containing ขอบเขตของงาน.pdf ---
        _make_occ(
            canonical_id="project-number:69099728298",
            project_number="69099728298",
            file_name="ฉบับแรก 02.zip",
            sha_tag="ph_zip",
            source_section="unknown",
            target_key="unassigned",
            nesting_depth=0,
            validated_format="zip",
            pdf_page_count=None,
            failure_tags=["generic_zip_filename"],
        ),
        _make_occ(
            canonical_id="project-number:69099728298",
            project_number="69099728298",
            file_name="ขอบเขตของงาน.pdf",
            sha_tag="ph_inner_tor",
            source_section="unknown",
            target_key="unassigned",
            original_nested_filename="ขอบเขตของงาน.pdf",
            parent_archive_path=["ฉบับแรก 02.zip"],
            parent_archive_sha256=shas["ph_zip"],
            nesting_depth=1,
            validated_format="pdf",
            lbl_cls=("tor", "final"),
            ctx_cls=("tor", "public_hearing"),
            failure_tags=["label_context_classification_conflict"],
        ),
        # --- Project 5: conflicting draft+final ZIP, extra tor+final docs, invalid PDF, unhashed oversized ZIP ---
        _make_occ(
            canonical_id="project-number:69079000001",
            project_number="69079000001",
            file_name="69079000001_02052569.zip",
            sha_tag="conflict_zip",
            source_section="unknown",
            target_key="unassigned",
            nesting_depth=0,
            validated_format="zip",
            pdf_page_count=None,
            failure_tags=["generic_zip_filename"],
        ),
        _make_occ(
            canonical_id="project-number:69079000001",
            project_number="69079000001",
            file_name="ร่างขอบเขตของงาน.pdf",
            sha_tag="conflict_draft_tor",
            source_section="unknown",
            target_key="unassigned",
            original_nested_filename="ร่างขอบเขตของงาน.pdf",
            parent_archive_path=["69079000001_02052569.zip"],
            parent_archive_sha256=shas["conflict_zip"],
            nesting_depth=1,
            validated_format="pdf",
            lbl_cls=("tor", "public_hearing"),
            ctx_cls=("tor", "public_hearing"),
        ),
        _make_occ(
            canonical_id="project-number:69079000001",
            project_number="69079000001",
            file_name="ขอบเขตของงาน_final.pdf",
            sha_tag="conflict_final_tor",
            source_section="unknown",
            target_key="unassigned",
            original_nested_filename="ขอบเขตของงาน_final.pdf",
            parent_archive_path=["69079000001_02052569.zip"],
            parent_archive_sha256=shas["conflict_zip"],
            nesting_depth=1,
            validated_format="pdf",
            lbl_cls=("tor", "final"),
            ctx_cls=("tor", "final"),
        ),
        _make_occ(
            canonical_id="project-number:69079000001",
            project_number="69079000001",
            file_name="TOR_specification_A.pdf",
            sha_tag="tor_extra_1",
            source_section="tor",
            target_key="tor",
            nesting_depth=0,
            validated_format="pdf",
            lbl_cls=("tor", "final"),
            ctx_cls=("tor", "final"),
        ),
        _make_occ(
            canonical_id="project-number:69079000001",
            project_number="69079000001",
            file_name="TOR_specification_B.pdf",
            sha_tag="tor_extra_2",
            source_section="tor",
            target_key="tor",
            nesting_depth=0,
            validated_format="pdf",
            lbl_cls=("tor", "final"),
            ctx_cls=("tor", "final"),
        ),
        _make_occ(
            canonical_id="project-number:69079000001",
            project_number="69079000001",
            file_name="corrupt_doc.pdf",
            sha_tag="corrupt_pdf",
            source_section="unknown",
            target_key="unassigned",
            nesting_depth=0,
            validation_status="invalid",
            validated_format=None,
            validation_reason="malformed_pdf",
            pdf_page_count=None,
            failure_tags=["corrupted_pdf"],
        ),
        # Unhashed occurrence (limit_exceeded / input_too_large)
        _make_occ(
            canonical_id="project-number:69079000001",
            project_number="69079000001",
            file_name="69079000001_huge.zip",
            sha_tag=None,
            source_section="unknown",
            target_key="unassigned",
            nesting_depth=0,
            validation_status="limit_exceeded",
            validated_format=None,
            validation_reason="input_too_large",
            size_bytes=40 * 1024 * 1024,
            pdf_page_count=None,
            failure_tags=["archive_limit_exceeded", "generic_zip_filename"],
        ),
    ]

    # Build deduplicated_content records matching DI-01 schema
    by_sha: dict[str, list[dict[str, object]]] = {}
    for occ in occurrences:
        s = occ["sha256"]
        if isinstance(s, str):
            by_sha.setdefault(s, []).append(occ)

    dedup_records = []
    for s, group in sorted(by_sha.items()):
        first = group[0]
        dedup_records.append(
            {
                "record_type": "deduplicated_content",
                "schema_version": "di01.v1",
                "sha256": s,
                "size_bytes": first["size_bytes"],
                "validation_status": first["validation_status"],
                "validated_format": first["validated_format"],
                "validation_reason": first["validation_reason"],
                "occurrence_count": len(group),
                "unique_project_count": len({g["canonical_id"] for g in group}),
                "is_duplicate": len(group) > 1,
                "sources": [
                    {
                        "project_canonical_id": g["canonical_id"],
                        "project_number": g["project_number"],
                        "section": g["source_section"],
                        "target_key": g["target_key"],
                        "filename": g["file_name"],
                        "original_nested_filename": g["original_nested_filename"],
                        "parent_archive_path": g["parent_archive_path"],
                        "nesting_depth": g["nesting_depth"],
                    }
                    for g in group
                ],
            }
        )

    metadata = {
        "record_type": "bundle_metadata",
        "schema_version": "di01.v1",
        "tool_version": "0.1.0",
        "policy": {},
        "exclusion_rules": [],
        "input_counts": {"crawl_reports": 1, "downloads_dirs": 1, "xlsx_files": 0},
        "counts": {
            "projects": len(projects),
            "artifact_occurrences": len(occurrences),
            "hashed_occurrences": sum(1 for o in occurrences if o["sha256"]),
            "unique_sha256_contents": len(dedup_records),
        },
        "counts_by_failure_category": {},
        "counts_by_file_type": {},
        "counts_by_validation_reason": {},
        "counts_by_stage_eligibility": {},
        "counts_by_exclusion_rule": {},
        "sanitization_stats": {},
    }

    bundle_path = tmp_path / "di01_bundle.jsonl"
    all_records = [metadata, *projects, *occurrences, *dedup_records]
    bundle_path.write_text(
        "\n".join(
            json.dumps(r, ensure_ascii=False, sort_keys=True) for r in all_records
        )
        + "\n",
        encoding="utf-8",
    )
    return bundle_path, shas


def test_deduplication_priority_ordering_baselines_and_saved_unclassified(
    tmp_path: Path,
) -> None:
    bundle_path, shas = _write_synthetic_di01_bundle(tmp_path)

    artifacts = build_di02_artifacts(
        bundle_path=bundle_path,
        stratified_sample_per_class=2,
    )
    queue = artifacts["review_queue"]
    metrics = artifacts["eval_metrics"]
    fixture = artifacts["pr_c3_regression_fixture"]

    assert metrics["schema_version"] == SCHEMA_VERSION
    assert metrics["evaluation_mode"] == "pre_review_baseline"
    assert metrics["supervised_evaluation"] is None

    # 20 total occurrences: 19 hashed (17 unique SHAs, 2 duplicates) + 1 unhashed oversized ZIP
    assert metrics["corpus_counts"]["artifact_occurrences"] == 20
    assert metrics["corpus_counts"]["hashed_occurrences"] == 19
    assert metrics["corpus_counts"]["unhashed_occurrences"] == 1
    assert metrics["corpus_counts"]["unique_sha256_contents"] == 17
    assert len(queue) == 17

    by_sha = {it["sha256"]: it for it in queue}

    # Verify deduplication preserved occurrence_count & unique_project_count
    assert by_sha[shas["nested_tor_pdf"]]["occurrence_count"] == 2
    assert by_sha[shas["nested_tor_pdf"]]["unique_project_count"] == 2
    assert by_sha[shas["nested_tor_pdf"]]["is_duplicate"] is True

    # Verify mid_price vs invitation shadowing: pB0.pdf on invitation-stage project must be mid_price+unknown!
    pb0 = by_sha[shas["mid_price_pb0"]]
    assert pb0["baselines"][BASELINE_1]["class_label"] == "other+unknown"
    assert pb0["baselines"][BASELINE_2]["class_label"] == "mid_price+unknown"
    assert pb0["baselines"][BASELINE_3]["class_label"] == "mid_price+unknown"
    assert pb0["priority_bucket"] == PRIORITY_P1_CONFLICT

    # Verify generic ZIP with nested TOR promoted by Baseline 3 (while B1 & B2 miss it)
    gen_tor = by_sha[shas["gen_zip_tor"]]
    assert gen_tor["baselines"][BASELINE_1]["class_label"] == "other+unknown"
    assert gen_tor["baselines"][BASELINE_2]["class_label"] == "other+unknown"
    assert gen_tor["baselines"][BASELINE_3]["class_label"] == "tor+final"
    assert gen_tor["baselines"][BASELINE_3]["saved_unclassified"] is False
    assert gen_tor["priority_bucket"] == PRIORITY_P2_GENERIC_OR_NO_EVIDENCE

    # Verify public-hearing generic ZIP promotes to tor+public_hearing and NEVER false tor+final!
    ph_zip = by_sha[shas["ph_zip"]]
    assert ph_zip["baselines"][BASELINE_3]["class_label"] == "tor+public_hearing"
    assert ph_zip["baselines"][BASELINE_3]["saved_unclassified"] is False

    # Verify conflicting draft+final generic ZIP fails safe to saved_unclassified (NEVER tor+final!)
    conflict_zip = by_sha[shas["conflict_zip"]]
    assert conflict_zip["baselines"][BASELINE_3]["class_label"] == "other+unknown"
    assert conflict_zip["baselines"][BASELINE_3]["saved_unclassified"] is True
    assert (
        conflict_zip["baselines"][BASELINE_3]["promotion_reason"]
        == "conflicting_nested_tor_phases"
    )

    # Verify generic ZIP with only untyped PDFs gets saved_unclassified=True
    gen_untyped = by_sha[shas["gen_zip_untyped"]]
    assert gen_untyped["baselines"][BASELINE_3]["class_label"] == "other+unknown"
    assert gen_untyped["baselines"][BASELINE_3]["saved_unclassified"] is True
    assert gen_untyped["saved_unclassified_candidate"] is True

    # Verify invalid/corrupt PDF is NOT marked saved_unclassified
    corrupt = by_sha[shas["corrupt_pdf"]]
    assert corrupt["baselines"][BASELINE_3]["saved_unclassified"] is False
    assert corrupt["saved_unclassified_candidate"] is False
    assert corrupt["priority_bucket"] == PRIORITY_P3_OTHER_UNKNOWN

    # Verify project-level bucket rescues P2 from no_artifact_evidence -> saved_unclassified
    proj_b1 = metrics["project_artifact_buckets_by_baseline"][BASELINE_1]
    proj_b3 = metrics["project_artifact_buckets_by_baseline"][BASELINE_3]
    assert proj_b1.get("no_artifact_evidence", 0) == 1
    assert proj_b3.get("no_artifact_evidence", 0) == 0
    assert proj_b3.get("saved_unclassified", 0) == 1

    # Verify priority ordering is strictly non-decreasing by priority_rank
    ranks = [it["priority_rank"] for it in queue]
    assert ranks == sorted(ranks)
    # Stratified cap=2 on P4 tor+final puts overflow into P5
    buckets_seen = {it["priority_bucket"] for it in queue}
    assert PRIORITY_P1_CONFLICT in buckets_seen
    assert PRIORITY_P2_GENERIC_OR_NO_EVIDENCE in buckets_seen
    assert PRIORITY_P3_OTHER_UNKNOWN in buckets_seen
    assert PRIORITY_P4_STRATIFIED_CLASSIFIED in buckets_seen
    assert PRIORITY_P5_REMAINING_CLASSIFIED in buckets_seen

    # Verify PR-C3 regression fixture covers required categories with zero PII/bytes
    assert fixture["contains_raw_bytes"] is False
    assert fixture["contains_pii"] is False
    for required_cat in (
        "generic_zip_nested_tor",
        "generic_zip_saved_unclassified",
        "mid_price_vs_invitation_shadowing",
        "public_hearing_phase_preservation",
        "label_context_conflict",
    ):
        assert required_cat in fixture["covered_categories"]


def test_supervised_evaluation_confusion_matrix_and_false_tor_final_tracking(
    tmp_path: Path,
) -> None:
    bundle_path, shas = _write_synthetic_di01_bundle(tmp_path)

    # Create synthetic human-reviewed labels CSV covering all major classes + an ambiguous row.
    # Crucially: Bid Bond.pdf inside เอกสารประกวดราคา.zip is labeled other+unknown by human,
    # exposing false tor+final assignments by Baselines 2 & 3!
    labels_path = tmp_path / "reviewed_labels.csv"
    rows = [
        (
            shas["gen_zip_tor"],
            "reviewed",
            "tor",
            "final",
            "Generic ZIP holds real TOR",
            "false",
        ),
        (shas["nested_tor_pdf"], "reviewed", "tor", "final", "Final TOR spec", "false"),
        (
            shas["gen_zip_untyped"],
            "reviewed",
            "other",
            "unknown",
            "Only boilerplate/untyped PDFs",
            "true",
        ),
        (
            shas["untyped_pdf"],
            "reviewed",
            "other",
            "unknown",
            "Agency numeric form",
            "true",
        ),
        (
            shas["mid_price_pb0"],
            "reviewed",
            "mid_price",
            "unknown",
            "Reference price sheet pB0",
            "false",
        ),
        (
            shas["mid_price_zip"],
            "reviewed",
            "mid_price",
            "unknown",
            "Pricing ZIP",
            "false",
        ),
        (
            shas["bid_bond_conflict"],
            "reviewed",
            "other",
            "unknown",
            "Standard Bid Bond form, NOT TOR",
            "true",
        ),
        (
            shas["inv_pdf"],
            "reviewed",
            "invitation",
            "unknown",
            "Invitation notice",
            "false",
        ),
        (
            shas["ph_zip"],
            "reviewed",
            "tor",
            "public_hearing",
            "Public hearing draft ZIP",
            "false",
        ),
        (
            shas["ph_inner_tor"],
            "reviewed",
            "tor",
            "public_hearing",
            "Public hearing draft TOR",
            "false",
        ),
        (
            shas["conflict_zip"],
            "ambiguous",
            "",
            "",
            "Contains both draft and final TOR",
            "true",
        ),
        (shas["tor_extra_1"], "unreviewed", "", "", "", "false"),
    ]
    with labels_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "sha256",
                "review_status",
                "human_document_type",
                "human_document_phase",
                "reviewer_notes",
                "saved_unclassified_candidate",
            ]
        )
        writer.writerows(rows)

    artifacts = build_di02_artifacts(
        bundle_path=bundle_path,
        labels_csv_path=labels_path,
    )
    metrics = artifacts["eval_metrics"]
    report_md = artifacts["eval_report_md"]
    sup = metrics["supervised_evaluation"]

    assert metrics["evaluation_mode"] == "supervised_evaluation"
    assert sup is not None
    assert sup["labels_summary"]["matched_reviewed_unique_contents"] == 10
    assert sup["labels_summary"]["matched_ambiguous_unique_contents"] == 1
    assert sup["labels_summary"]["matched_unreviewed_unique_contents"] == 1

    b1_u = sup["baselines"][BASELINE_1]["deduplicated_unique_content"]
    b2_u = sup["baselines"][BASELINE_2]["deduplicated_unique_content"]
    b3_u = sup["baselines"][BASELINE_3]["deduplicated_unique_content"]

    # Baseline 1 misses gen_zip_tor (other), mid_price_pb0 (other), ph_zip (other), AND misclassifies
    # ph_inner_tor ("ขอบเขตของงาน.pdf" without public_hearing context) as tor+final!
    assert b1_u["incorrect_tor_final_assignments"]["count"] == 1
    assert b1_u["incorrect_tor_final_assignments"]["by_true_class"] == {
        "tor+public_hearing": 1
    }

    # Baseline 2 fixes ph_inner_tor (now tor+public_hearing) & mid_price_pb0,
    # but assigns tor+final to Bid Bond.pdf (true=other+unknown) via parent section inheritance -> 1 false tor+final!
    assert b2_u["incorrect_tor_final_assignments"]["count"] == 1
    assert b2_u["incorrect_tor_final_assignments"]["by_true_class"] == {
        "other+unknown": 1
    }
    assert b2_u["per_class"]["mid_price+unknown"]["recall"] == 1.0
    assert b2_u["per_class"]["tor+public_hearing"]["precision"] == 1.0

    # Baseline 3 recovers BOTH gen_zip_tor (tor+final) AND ph_zip (tor+public_hearing),
    # achieving highest accuracy & macro F1 while safely holding the ambiguous conflict_zip in saved_unclassified!
    assert b3_u["accuracy"] > b2_u["accuracy"] > b1_u["accuracy"]
    assert b3_u["macro_f1"] > b2_u["macro_f1"] > b1_u["macro_f1"]
    assert b3_u["per_class"]["tor+final"]["recall"] == 1.0
    assert b3_u["per_class"]["tor+public_hearing"]["recall"] == 1.0

    # Verify confusion matrix totals match evaluated_count (10)
    cm_total = sum(sum(row.values()) for row in b3_u["confusion_matrix"].values())
    assert cm_total == 10

    # Verify saved_unclassified safety on ambiguous row
    b3_suc = sup["baselines"][BASELINE_3]["saved_unclassified_evaluation"]
    assert b3_suc["ambiguous_items_total"] == 1
    assert b3_suc["ambiguous_safely_saved_unclassified"] == 1
    assert b3_suc["ambiguous_assigned_tor_final"] == 0
    assert b3_suc["captured_true_other_unknown"] == 2  # gen_zip_untyped + untyped_pdf

    # Report contains supervised evaluation tables
    assert (
        "## 6. Supervised Evaluation Against Human-Reviewed Ground Truth" in report_md
    )
    assert "Incorrect `tor+final` (FP)" in report_md


def test_labels_csv_strict_taxonomy_validation(tmp_path: Path) -> None:
    bad_type = tmp_path / "bad_type.csv"
    bad_type.write_text(
        f"sha256,review_status,human_document_type,human_document_phase\n{_sha('a')},reviewed,boq,final\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="invalid document_type"):
        load_human_labels_csv(bad_type)

    bad_phase = tmp_path / "bad_phase.csv"
    bad_phase.write_text(
        f"sha256,review_status,human_document_type,human_document_phase\n{_sha('a')},reviewed,tor,draft\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="invalid document_phase"):
        load_human_labels_csv(bad_phase)

    missing_label = tmp_path / "missing_label.csv"
    missing_label.write_text(
        f"sha256,review_status,human_document_type,human_document_phase\n{_sha('a')},reviewed,tor,\n",
        encoding="utf-8",
    )
    with pytest.raises(
        ValueError, match="requires both human_document_type and human_document_phase"
    ):
        load_human_labels_csv(missing_label)


def test_determinism_fail_closed_sanitization_schema_parity_and_empty_notebook(
    tmp_path: Path,
) -> None:
    bundle_path, _ = _write_synthetic_di01_bundle(tmp_path)
    out_a = tmp_path / "out_a"
    out_b = tmp_path / "out_b"

    for out_dir in (out_a, out_b):
        rc = main(
            [
                "--bundle",
                str(bundle_path),
                "--output-dir",
                str(out_dir),
            ]
        )
        assert rc == 0

    expected_files = (
        "di02_review_sheet.csv",
        "di02_review_queue.jsonl",
        "di02_eval_metrics.json",
        "di02_eval_report.md",
        "di02_pr_c3_regression_fixture.json",
    )
    for fname in expected_files:
        assert (out_a / fname).read_bytes() == (out_b / fname).read_bytes(), (
            f"Non-deterministic: {fname}"
        )

    # Verify fail-closed leak gate blocks output containing email / home path / token BEFORE writing
    leaked_artifacts = build_di02_artifacts(bundle_path)
    leaked_artifacts["eval_report_md"] += "\nLeaked officer email: leak@agency.go.th\n"
    blocked_dir = tmp_path / "blocked_out"
    with pytest.raises(SanitizationGateError, match="di02_eval_report.md"):
        write_di02_outputs(blocked_dir, leaked_artifacts)
    assert not blocked_dir.exists()

    # Verify schema parity against templates
    templates_dir = REPO_ROOT / "notebooks" / "di02" / "templates"
    queue_schema = json.loads(
        (templates_dir / "di02_review_queue.schema.json").read_text(encoding="utf-8")
    )
    metrics_schema = json.loads(
        (templates_dir / "di02_eval_metrics.schema.json").read_text(encoding="utf-8")
    )
    fixture_schema = json.loads(
        (templates_dir / "di02_pr_c3_regression_fixture.schema.json").read_text(
            encoding="utf-8"
        )
    )

    queue_lines = [
        json.loads(line)
        for line in (out_a / "di02_review_queue.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    for rec in queue_lines:
        missing = set(queue_schema["required"]) - set(rec.keys())
        assert not missing, f"review_queue missing keys: {missing}"

    emitted_metrics = json.loads(
        (out_a / "di02_eval_metrics.json").read_text(encoding="utf-8")
    )
    assert not (set(metrics_schema["required"]) - set(emitted_metrics.keys()))

    emitted_fixture = json.loads(
        (out_a / "di02_pr_c3_regression_fixture.json").read_text(encoding="utf-8")
    )
    assert not (set(fixture_schema["required"]) - set(emitted_fixture.keys()))
    for case in emitted_fixture["cases"]:
        assert not (
            set(fixture_schema["properties"]["cases"]["items"]["required"])
            - set(case.keys())
        )

    # Verify empty Colab notebook structure (zero saved outputs)
    nb_path = REPO_ROOT / "notebooks" / "03_Document_Classification_Evaluation.ipynb"
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    assert nb["nbformat"] == 4
    assert len(nb["cells"]) >= 5
    for cell in nb["cells"]:
        if cell["cell_type"] == "code":
            assert cell["outputs"] == []
            assert cell["execution_count"] is None


def test_baseline_2_and_3_preserve_tor_inside_invitation_archive() -> None:
    proj_inv = {
        "canonical_id": "project-number:69900000001",
        "source_status_text": "ประกาศเชิญชวน",
        "tracking_status": "invitation_announced",
    }
    occ = _make_occ(
        canonical_id="project-number:69900000001",
        project_number="69900000001",
        source_section="invitation",
        target_key="invitation_doc",
        file_name="ขอบเขตของงาน.pdf",
        original_nested_filename="ประกาศเชิญชวน/ขอบเขตของงาน.pdf",
        parent_archive_path=["ประกาศเชิญชวน.zip"],
        parent_archive_sha256=_sha("inv_zip"),
        nesting_depth=1,
        sha_tag="tor_in_inv",
        validated_format="pdf",
        validation_status="valid",
        pdf_page_count=5,
    )
    b2 = classify_baseline_2_context_aware(occ, proj_inv)
    assert b2.class_label == "tor+final"
    b3_list, _ = classify_baseline_3_all(
        [occ], {proj_inv["canonical_id"]: proj_inv}, [b2]
    )
    assert b3_list[0].class_label == "tor+final"
    assert b3_list[0].saved_unclassified is False

    # Same file on a public-hearing project must remain tor+public_hearing (never tor+final)
    proj_ph = {
        "canonical_id": "project-number:69900000002",
        "source_status_text": "ประชาพิจารณ์ / รับฟังคำวิจารณ์",
        "tracking_status": "open_public_hearing",
    }
    b2_ph = classify_baseline_2_context_aware(occ, proj_ph)
    assert b2_ph.class_label == "tor+public_hearing"


def test_pr_c3_fixture_human_override_invariants_and_occurrence_weighted_scoring(
    tmp_path: Path,
) -> None:
    bundle_path, shas = _write_synthetic_di01_bundle(tmp_path)
    labels_path = tmp_path / "human_override_labels.csv"
    with labels_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "sha256",
                "review_status",
                "human_document_type",
                "human_document_phase",
                "reviewer_notes",
                "saved_unclassified_candidate",
            ]
        )
        writer.writerows(
            [
                # Override generic untyped ZIP to tor+final
                (
                    shas["gen_zip_untyped"],
                    "reviewed",
                    "tor",
                    "final",
                    "Actually final TOR",
                    "false",
                ),
                # Bid Bond.pdf appears twice: P3 (inside TOR zip -> B2=tor+final) and P2 (inside generic zip -> B2=other+unknown)
                (
                    shas["bid_bond_conflict"],
                    "reviewed",
                    "other",
                    "unknown",
                    "Boilerplate form",
                    "true",
                ),
            ]
        )

    artifacts = build_di02_artifacts(
        bundle_path=bundle_path, labels_csv_path=labels_path
    )
    fixture = artifacts["pr_c3_regression_fixture"]
    for case in fixture["cases"]:
        contract = case["expected_c3_contract"]
        assert contract["must_not_be_tor_final"] == (
            contract["class_label"] != "tor+final"
        ), f"Contradictory must_not_be_tor_final in {case['fixture_id']}"
        if contract["document_type"] != "other":
            assert contract["saved_unclassified"] is False, (
                f"Contradictory saved_unclassified=True on typed class in {case['fixture_id']}"
            )

    # Occurrence-weighted evaluation must score each occurrence individually:
    # Bid Bond.pdf has only 1 false tor+final occurrence (P3), NOT 2!
    sup = artifacts["eval_metrics"]["supervised_evaluation"]
    assert sup is not None
    b2_weighted = sup["baselines"][BASELINE_2]["occurrence_weighted"]
    assert b2_weighted["incorrect_tor_final_assignments"]["count"] == 1


def test_anonymize_long_draft_tor_preserves_public_hearing_phase_and_dup_zip_scoping() -> (
    None
):
    from egp_document_classifier.classifier import classify_document_details

    long_draft = (
        "ร่างขอบเขตของงาน_โครงการพัฒนาระบบวิเคราะห์ข้อมูลขนาดใหญ่ประจำปีงบประมาณ2570.pdf"
    )
    anon = _anonymize_filename_for_fixture(long_draft, {})
    cls = classify_document_details(label=anon, file_name=anon)
    assert cls.document_type.value == "tor"
    assert cls.document_phase.value == "public_hearing"

    # Duplicate ZIP SHA-256 under two filenames in one project must not cross-attach children
    dup_sha = _sha("dup_zip_bytes")
    cid = "project-number:69900000003"
    occs = [
        _make_occ(
            canonical_id=cid,
            project_number="69900000003",
            file_name="archive_a.zip",
            sha_tag="dup_zip_bytes",
            validated_format="zip",
            pdf_page_count=None,
        ),
        _make_occ(
            canonical_id=cid,
            project_number="69900000003",
            file_name="archive_b.zip",
            sha_tag="dup_zip_bytes",
            validated_format="zip",
            pdf_page_count=None,
        ),
        _make_occ(
            canonical_id=cid,
            project_number="69900000003",
            file_name="ขอบเขตของงาน.pdf",
            original_nested_filename="ขอบเขตของงาน.pdf",
            parent_archive_path=["archive_a.zip"],
            parent_archive_sha256=dup_sha,
            nesting_depth=1,
            sha_tag="child_a",
            validated_format="pdf",
            pdf_page_count=1,
        ),
        _make_occ(
            canonical_id=cid,
            project_number="69900000003",
            file_name="ขอบเขตของงาน.pdf",
            original_nested_filename="ขอบเขตของงาน.pdf",
            parent_archive_path=["archive_b.zip"],
            parent_archive_sha256=dup_sha,
            nesting_depth=1,
            sha_tag="child_a",
            validated_format="pdf",
            pdf_page_count=1,
        ),
    ]
    b2_preds = [classify_baseline_2_context_aware(o, None) for o in occs]
    _, direct_children = classify_baseline_3_all(
        occs, {cid: {"canonical_id": cid}}, b2_preds
    )
    assert direct_children[0] == [2]
    assert direct_children[1] == [3]
