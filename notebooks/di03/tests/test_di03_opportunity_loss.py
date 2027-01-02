"""Deterministic synthetic unit tests for DI-03 (COL-02) opportunity-loss pipeline.

All fixtures are synthetic and generated under pytest ``tmp_path``; zero real
historical data, credentials, or live network calls are used.
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from notebooks.di01.build_di01_bundle import (  # noqa: E402
    SanitizationGateError,
    verify_no_leaks,
)
from notebooks.di03.analyze_opportunity_loss import (  # noqa: E402
    DATA_ORIGIN_DOWNLOADS_ONLY,
    DATA_ORIGIN_POST_FILTER,
    DATA_ORIGIN_PRE_FILTER,
    PolicyDProfileRule,
    _load_policy_d_config_file,
    analyze_opportunity_loss,
    classify_budget_band,
    evaluate_policies_for_project,
    infer_procurement_method,
    main,
    parse_search_rows_snapshot,
    write_di03_outputs,
)


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
    return path


def _build_synthetic_di03_fixtures(tmp_path: Path) -> dict[str, Path]:
    """Create synthetic DI-01 bundle, shifted 7-col search_rows, crawl_report, and relevance CSV."""
    fake_home = str(Path.home())

    # 1. Synthetic DI-01 bundle:
    #    - 1 downloads_only project (69010000001) that overlaps with search_rows (gets enriched!)
    #    - 1 pure downloads_only project (fingerprint only, no metadata)
    #    - 2 post_filter_index LUE projects:
    #        * 69020000001: 2,500,000 THB สื่อออนไลน์ โดยวิธีเฉพาะเจาะจง (flipped by Policy D LUE >= 500k)
    #        * 69020000002: 12,000 THB จัดอบรม โดยวิธีเฉพาะเจาะจง (blocked even under Policy D LUE < 500k)
    #    - 1 malformed Excel header artifact (ชื่อโครงการ) that must be skipped
    #    - 2 artifact_occurrence rows to establish empirical workload baseline
    di01_records = [
        {
            "record_type": "project",
            "schema_version": "di01.v1",
            "canonical_id": "project-number:69010000001",
            "canonical_fingerprint": "aaa",
            "project_number": "69010000001",
            "project_name": None,
            "keyword": None,
            "keywords": [],
            "declared_site_year": None,
            "agency": None,
            "procurement_method": None,
            "budget_thb": None,
            "source_status_text": None,
            "stage_eligibility": {
                "eligible": None,
                "outcome": "unknown",
                "is_invitation_stage": False,
                "is_discoverable_stage": False,
                "is_preliminary_pricing": False,
            },
            "top_level_artifact_count": 2,
            "total_artifact_occurrence_count": 6,
            "source_inputs": ["downloads_dir"],
        },
        {
            "record_type": "project",
            "schema_version": "di01.v1",
            "canonical_id": "fingerprint:deadbeef00000000000000000000000000000000000000000000000000000001",
            "canonical_fingerprint": "deadbeef00000000000000000000000000000000000000000000000000000001",
            "project_number": None,
            "project_name": "5521545b-cf8c-4f28-8485-3dea684fdec0",
            "keyword": None,
            "keywords": [],
            "declared_site_year": None,
            "agency": None,
            "procurement_method": None,
            "budget_thb": None,
            "source_status_text": None,
            "stage_eligibility": {
                "eligible": None,
                "outcome": "unknown",
                "is_invitation_stage": False,
                "is_discoverable_stage": False,
                "is_preliminary_pricing": False,
            },
            "top_level_artifact_count": 2,
            "total_artifact_occurrence_count": 4,
            "source_inputs": ["downloads_dir"],
        },
        {
            "record_type": "project",
            "schema_version": "di01.v1",
            "canonical_id": "project-number:69020000001",
            "canonical_fingerprint": "bbb",
            "project_number": "69020000001",
            "project_name": "จ้างผลิตสื่อประชาสัมพันธ์ทางสื่อออนไลน์ โดยวิธีเฉพาะเจาะจง",
            "keyword": "สื่อออนไลน์",
            "keywords": ["สื่อออนไลน์"],
            "declared_site_year": 2569,
            "agency": "หน่วยงานสื่อทดสอบ",
            "procurement_method": None,
            "budget_thb": 2500000.0,
            "source_status_text": None,
            "stage_eligibility": {
                "eligible": None,
                "outcome": "unknown",
                "is_invitation_stage": False,
                "is_discoverable_stage": False,
                "is_preliminary_pricing": False,
            },
            "top_level_artifact_count": 0,
            "total_artifact_occurrence_count": 0,
            "source_inputs": ["procurement_index_xlsx"],
        },
        {
            "record_type": "project",
            "schema_version": "di01.v1",
            "canonical_id": "project-number:69020000002",
            "canonical_fingerprint": "ccc",
            "project_number": "69020000002",
            "project_name": "ซื้อวัสดุจัดอบรมเชิงปฏิบัติการ โดยวิธีเฉพาะเจาะจง",
            "keyword": "จัดอบรม",
            "keywords": ["จัดอบรม"],
            "declared_site_year": 2569,
            "agency": "โรงเรียนทดสอบ",
            "procurement_method": None,
            "budget_thb": 12000.0,
            "source_status_text": None,
            "stage_eligibility": {
                "eligible": None,
                "outcome": "unknown",
                "is_invitation_stage": False,
                "is_discoverable_stage": False,
                "is_preliminary_pricing": False,
            },
            "top_level_artifact_count": 0,
            "total_artifact_occurrence_count": 0,
            "source_inputs": ["procurement_index_xlsx"],
        },
        {
            "record_type": "project",
            "schema_version": "di01.v1",
            "canonical_id": "project-number:ชื่อโครงการ",
            "canonical_fingerprint": "hdr",
            "project_number": "ชื่อโครงการ",
            "project_name": "ชื่อหน่วยงาน",
            "keyword": "แผนแม่บท",
            "keywords": ["แผนแม่บท"],
            "declared_site_year": None,
            "agency": "วิธีการจัดชื้อจัดจ้าง\t-",
            "procurement_method": None,
            "budget_thb": None,
            "source_status_text": None,
            "stage_eligibility": {
                "eligible": None,
                "outcome": "unknown",
                "is_invitation_stage": False,
                "is_discoverable_stage": False,
                "is_preliminary_pricing": False,
            },
            "top_level_artifact_count": 0,
            "total_artifact_occurrence_count": 0,
            "source_inputs": ["procurement_index_xlsx"],
        },
        {
            "record_type": "artifact_occurrence",
            "schema_version": "di01.v1",
            "canonical_id": "project-number:69010000001",
            "nesting_depth": 0,
            "size_bytes": 4 * 1024 * 1024,
        },
        {
            "record_type": "artifact_occurrence",
            "schema_version": "di01.v1",
            "canonical_id": "fingerprint:deadbeef00000000000000000000000000000000000000000000000000000001",
            "nesting_depth": 0,
            "size_bytes": 6 * 1024 * 1024,
        },
    ]
    di01_path = _write_jsonl(tmp_path / "di01_bundle.jsonl", di01_records)

    # 2. Synthetic 7-column pre-filter search_rows snapshot with legacy shifted fields
    #    AND deliberate sensitive strings (profile_dir home path, email, auth token)
    def _make_shifted_row(
        idx: int,
        agency: str,
        unit: str,
        name: str,
        budget: str,
        status: str,
        pn: str,
    ) -> dict:
        return {
            "cell_count": 7,
            "cells": [str(idx), agency, unit, name, budget, status, "article"],
            "status_cell_idx4": budget,  # legacy shifted bug!
            "organization": agency,
            "project_name": unit,  # legacy shifted bug!
            "project_number": pn,
            "row_passes_status_filter": False,
            "would_persist_invitation_rule": False,
            "eligible": False,
        }

    search_rows_payload = {
        "keyword": "วิเคราะห์ข้อมูล",
        "declared_site_year": 2570,
        "profile_dir": f"{fake_home}/download/TOR/.browser_profile",
        "Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.fakesig999",
        "pages": [
            {
                "page_num": 1,
                "egp_results_found_count": "250",
                "all_tables": [
                    {
                        "table_index": 2,
                        "matches_results_headers": True,
                        "header_ths": [
                            "ลำดับ",
                            "หน่วยงาน",
                            "หน่วยจัดซื้อ",
                            "ชื่อโครงการ",
                            "วงเงินงบประมาณ (บาท)",
                            "สถานะโครงการ",
                            "ดูข้อมูล",
                        ],
                    }
                ],
                "rows": [
                    # Row 1: Accepted e-bidding (overlaps with DI-01 downloads_only 69010000001)
                    _make_shifted_row(
                        1,
                        "กรมข้อมูลแห่งชาติ",
                        "ศูนย์วิเคราะห์",
                        "ประกวดราคาจ้างพัฒนาระบบวิเคราะห์ข้อมูลขนาดใหญ่ ด้วยวิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding) ติดต่อ test@agency.go.th (เลขที่โครงการ : 69010000001)",
                        "10,000,000.00",
                        "หนังสือเชิญชวน/ประกาศเชิญชวน",
                        "69010000001",
                    ),
                    # Row 2: IT/data บำรุงรักษา -> excluded by A, RECOVERED by B, C, D (TOR)
                    _make_shifted_row(
                        2,
                        "สำนักงานระบบสารสนเทศ",
                        "สำนักเทคโนโลยี",
                        "ประกวดราคาจ้างบำรุงรักษาระบบสารสนเทศและฐานข้อมูลวิเคราะห์ข้อมูล ด้วยวิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding) (เลขที่โครงการ : 69010000002)",
                        "5,213,000.00",
                        "หนังสือเชิญชวน/ประกาศเชิญชวน",
                        "69010000002",
                    ),
                    # Row 3: Non-IT civil/building บำรุงรักษา -> excluded by A & B & D, RECOVERED+FLAGGED by C only
                    _make_shifted_row(
                        3,
                        "กรมบริหารอาคาร",
                        "กองอาคารสถานที่",
                        "ประกวดราคาจ้างบำรุงรักษาเครื่องปรับอากาศและลิฟต์อาคารสำนักงาน ด้วยวิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding) (เลขที่โครงการ : 69010000003)",
                        "1,200,000.00",
                        "หนังสือเชิญชวน/ประกาศเชิญชวน",
                        "69010000003",
                    ),
                    # Row 4: High-value TOR วิธีคัดเลือก (pre-award จัดทำ TOR) -> excluded by A/B/C, RECOVERED by D (TOR)
                    _make_shifted_row(
                        4,
                        "สำนักงานวิจัยเทคโนโลยี",
                        "ฝ่ายข้อมูล",
                        "จ้างพัฒนาแพลตฟอร์มวิเคราะห์ข้อมูลเชิงลึกด้วยเทคโนโลยี Machine Learning โดยวิธีคัดเลือก (เลขที่โครงการ : 69010000004)",
                        "8,000,000.00",
                        "จัดทำ TOR",
                        "69010000004",
                    ),
                    # Row 5: Combined IT บำรุงรักษา + วิธีเฉพาะเจาะจง -> remains excluded by A, B, C, D (TOR)
                    _make_shifted_row(
                        5,
                        "หน่วยงานไอทีเฉพาะทาง",
                        "ศูนย์คอมพิวเตอร์",
                        "จ้างบำรุงรักษาระบบคอมพิวเตอร์และซอฟต์แวร์วิเคราะห์ข้อมูล โดยวิธีเฉพาะเจาะจง (เลขที่โครงการ : 69010000005)",
                        "450,000.00",
                        "หนังสือเชิญชวน/ประกาศเชิญชวน",
                        "69010000005",
                    ),
                    # Row 6: Stage-ineligible post-award row -> must NOT enter pre_filter_stage_eligible
                    _make_shifted_row(
                        6,
                        "มหาวิทยาลัยทดสอบ",
                        "คณะวิทยาการ",
                        "จ้างวิเคราะห์ข้อมูลทางสถิติ โดยวิธีเฉพาะเจาะจง (เลขที่โครงการ : 69010000006)",
                        "35,000.00",
                        "จัดทำสัญญา/บริหารสัญญา",
                        "69010000006",
                    ),
                    # Row 7: Stage-ineligible preliminary pricing row
                    _make_shifted_row(
                        7,
                        "มหาวิทยาลัยทดสอบ",
                        "คณะวิทยาการ",
                        "ประกวดราคาจ้างระบบวิเคราะห์ข้อมูล ด้วยวิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding) (เลขที่โครงการ : 69010000007)",
                        "900,000.00",
                        "สรุปข้อมูลการเสนอราคาเบื้องต้น",
                        "69010000007",
                    ),
                ],
            }
        ],
    }
    sr_path = tmp_path / "search_rows_synthetic.json"
    sr_path.write_text(
        json.dumps(search_rows_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 3. Synthetic pre-filter crawl_report with overlapping keyword "ระบบสารสนเทศ"
    #    matching projects 69010000001 and 69010000002 (verifies dedup + keyword overlap!)
    crawl_report_payload = {
        "keyword": "ระบบสารสนเทศ",
        "declared_site_year": 2570,
        "source_url": "https://process5.gprocurement.go.th/egp?access_token=SUPERSECRET999",
        "projects": [
            {
                "project_number": "69010000001",
                "project_name": "ประกวดราคาจ้างพัฒนาระบบวิเคราะห์ข้อมูลขนาดใหญ่ ด้วยวิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding)",
                "agency": "กรมข้อมูลแห่งชาติ",
                "budget_thb": 10000000.0,
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            },
            {
                "project_number": "69010000002",
                "project_name": "ประกวดราคาจ้างบำรุงรักษาระบบสารสนเทศและฐานข้อมูลวิเคราะห์ข้อมูล ด้วยวิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding)",
                "agency": "สำนักงานระบบสารสนเทศ",
                "budget_thb": 5213000.0,
                "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            },
        ],
    }
    cr_path = tmp_path / "crawl_report_synthetic.json"
    cr_path.write_text(
        json.dumps(crawl_report_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 4. Synthetic human relevance CSV
    rel_csv_path = tmp_path / "human_relevance.csv"
    with rel_csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=[
                "canonical_id",
                "project_number",
                "business_relevant",
                "business_category",
                "reviewer_notes",
            ],
        )
        writer.writeheader()
        writer.writerows(
            [
                {
                    "canonical_id": "project-number:69010000001",
                    "project_number": "69010000001",
                    "business_relevant": "yes",
                    "business_category": "data_platform",
                    "reviewer_notes": "Core analytics platform",
                },
                {
                    "canonical_id": "project-number:69010000002",
                    "project_number": "69010000002",
                    "business_relevant": "yes",
                    "business_category": "it_data_maintenance",
                    "reviewer_notes": "High-value IT DB maintenance",
                },
                {
                    "canonical_id": "project-number:69010000003",
                    "project_number": "69010000003",
                    "business_relevant": "no",
                    "business_category": "facility_hvac",
                    "reviewer_notes": "Irrelevant HVAC/elevator maintenance",
                },
                {
                    "canonical_id": "project-number:69010000004",
                    "project_number": "69010000004",
                    "business_relevant": "yes",
                    "business_category": "ml_platform",
                    "reviewer_notes": "Relevant ML selection tender",
                },
                {
                    "canonical_id": "project-number:69010000005",
                    "project_number": "69010000005",
                    "business_relevant": "unsure",
                    "business_category": "it_specific",
                    "reviewer_notes": "Direct award, needs commercial check",
                },
                {
                    "canonical_id": "project-number:69020000001",
                    "project_number": "69020000001",
                    "business_relevant": "yes",
                    "business_category": "online_media",
                    "reviewer_notes": "LUE target campaign",
                },
                {
                    "canonical_id": "project-number:69020000002",
                    "project_number": "69020000002",
                    "business_relevant": "no",
                    "business_category": "small_supplies",
                    "reviewer_notes": "Too small",
                },
            ]
        )

    return {
        "di01": di01_path,
        "search_rows": sr_path,
        "crawl_report": cr_path,
        "relevance_csv": rel_csv_path,
    }


def test_parse_7_column_search_rows_recovers_real_columns_from_shifted_legacy_snapshot() -> (
    None
):
    snapshot = {
        "keyword": "วิเคราะห์ข้อมูล",
        "profile_dir": f"{Path.home()}/download/TOR/.browser_profile",
        "pages": [
            {
                "page_num": 1,
                "egp_results_found_count": "761",
                "rows": [
                    {
                        "cell_count": 7,
                        "cells": [
                            "1",
                            "กรมศุลกากร",
                            "ส่วนพัสดุ",
                            "ประกวดราคาซื้อระบบวิเคราะห์ข้อมูลขนาดใหญ่ ด้วยวิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding) (เลขที่โครงการ : 69049396882)",
                            "80,000,000.00",
                            "หนังสือเชิญชวน/ประกาศเชิญชวน",
                            "article",
                        ],
                        "status_cell_idx4": "80,000,000.00",
                        "project_name": "ส่วนพัสดุ",
                        "project_number": "69049396882",
                    }
                ],
            }
        ],
    }
    parsed, meta = parse_search_rows_snapshot(snapshot)
    assert len(parsed) == 1
    row = parsed[0]
    assert row.project_number == "69049396882"
    assert row.agency == "กรมศุลกากร"
    assert row.purchasing_unit == "ส่วนพัสดุ"
    assert "ระบบวิเคราะห์ข้อมูลขนาดใหญ่" in row.project_name
    assert row.budget_thb == 80_000_000.0
    assert row.source_status_text == "หนังสือเชิญชวน/ประกาศเชิญชวน"
    assert meta["shifted_legacy_rows_corrected"] == 1
    assert meta["egp_results_found_reported"] == 761


def test_policy_a_b_c_d_evaluation_mechanics() -> None:
    # 1. IT/data บำรุงรักษา -> excluded by A; accepted by B, C (flagged), D (tor)
    it_maint = evaluate_policies_for_project(
        project_name="จ้างบำรุงรักษาระบบฐานข้อมูลและวิเคราะห์ข้อมูล ด้วยวิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding)",
        agency="กรมข้อมูล",
        procurement_method="วิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding)",
        budget_thb=5_213_000.0,
        keywords=["วิเคราะห์ข้อมูล"],
    )
    assert it_maint["policy_a_current"]["excluded"] is True
    assert it_maint["policy_a_current"]["matched_rules"] == ["บำรุงรักษา"]
    assert it_maint["policy_b_it_maintenance"]["excluded"] is False
    assert it_maint["policy_b_it_maintenance"]["waived_rules"] == ["บำรุงรักษา"]
    assert (
        "วิเคราะห์ข้อมูล" in it_maint["policy_b_it_maintenance"]["it_data_markers_matched"]
    )
    assert it_maint["policy_c_all_maintenance_scored"]["excluded"] is False
    assert (
        it_maint["policy_c_all_maintenance_scored"]["flagged_for_relevance_scoring"]
        is True
    )
    assert it_maint["policy_d_profile_specific"]["excluded"] is False
    assert it_maint["policy_d_profile_specific"]["profile_applied"] == "tor"

    # 2. Non-IT physical บำรุงรักษา -> excluded by A, B, D; recovered + flagged by C
    hvac_maint = evaluate_policies_for_project(
        project_name="จ้างบำรุงรักษาเครื่องปรับอากาศอาคารสำนักงาน",
        agency="กรมอาคาร",
        procurement_method="วิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding)",
        budget_thb=1_000_000.0,
        keywords=["วิเคราะห์ข้อมูล"],
    )
    assert hvac_maint["policy_a_current"]["excluded"] is True
    assert hvac_maint["policy_b_it_maintenance"]["excluded"] is True
    assert hvac_maint["policy_c_all_maintenance_scored"]["excluded"] is False
    assert (
        hvac_maint["policy_c_all_maintenance_scored"]["flagged_for_relevance_scoring"]
        is True
    )
    assert hvac_maint["policy_d_profile_specific"]["excluded"] is True

    # 3. IT บำรุงรักษา + วิธีเฉพาะเจาะจง -> B & C waive บำรุงรักษา but still block วิธีเฉพาะเจาะจง
    combined = evaluate_policies_for_project(
        project_name="จ้างบำรุงรักษาระบบสารสนเทศ โดยวิธีเฉพาะเจาะจง",
        agency="กรมไอที",
        procurement_method="วิธีเฉพาะเจาะจง",
        budget_thb=400_000.0,
        keywords=["ระบบสารสนเทศ"],
    )
    assert combined["policy_a_current"]["excluded"] is True
    assert combined["policy_b_it_maintenance"]["excluded"] is True
    assert combined["policy_b_it_maintenance"]["matched_rules"] == ["วิธีเฉพาะเจาะจง"]
    assert combined["policy_b_it_maintenance"]["waived_rules"] == ["บำรุงรักษา"]
    assert combined["policy_c_all_maintenance_scored"]["excluded"] is True
    assert combined["policy_d_profile_specific"]["excluded"] is True

    # 4. LUE high-value วิธีเฉพาะเจาะจง vs small วิธีเฉพาะเจาะจง under Policy D
    lue_high = evaluate_policies_for_project(
        project_name="จ้างประชาสัมพันธ์ผ่านสื่อออนไลน์ โดยวิธีเฉพาะเจาะจง",
        agency="หน่วยงานสื่อ",
        procurement_method="วิธีเฉพาะเจาะจง",
        budget_thb=1_500_000.0,
        keywords=["สื่อออนไลน์"],
    )
    assert lue_high["policy_a_current"]["excluded"] is True
    assert lue_high["policy_d_profile_specific"]["excluded"] is False
    assert lue_high["policy_d_profile_specific"]["profile_applied"] == "lue"

    lue_small = evaluate_policies_for_project(
        project_name="ซื้อวัสดุจัดอบรม โดยวิธีเฉพาะเจาะจง",
        agency="โรงเรียน",
        procurement_method="วิธีเฉพาะเจาะจง",
        budget_thb=20_000.0,
        keywords=["จัดอบรม"],
    )
    assert lue_small["policy_d_profile_specific"]["excluded"] is True


def test_full_pipeline_dedup_origin_separation_overlap_and_relevance_metrics(
    tmp_path: Path,
) -> None:
    fx = _build_synthetic_di03_fixtures(tmp_path)

    pop, comp, summary_md, review_csv = analyze_opportunity_loss(
        di01_bundle_paths=[fx["di01"]],
        search_rows_paths=[fx["search_rows"]],
        crawl_report_paths=[fx["crawl_report"]],
        relevance_csv_path=fx["relevance_csv"],
    )

    # Population deduplication:
    # - 7 pre-filter search_rows (69010000001..7), where 69010000001 merged with DI-01 downloads_only
    #   and 69010000001 & 69010000002 merged with crawl_report ("ระบบสารสนเทศ")
    # - 2 post_filter_index (69020000001, 69020000002)
    # - 1 pure downloads_only (fingerprint:deadbeef...)
    # - 1 malformed header row skipped
    # Total unique canonical projects = 10
    assert len(pop) == 10
    pop_summary = comp["population_summary"]
    assert pop_summary["total_unique_projects"] == 10
    assert pop_summary["malformed_rows_skipped_count"] == 1
    assert pop_summary["by_data_origin"][DATA_ORIGIN_PRE_FILTER]["projects"] == 7
    assert pop_summary["by_data_origin"][DATA_ORIGIN_POST_FILTER]["projects"] == 2
    assert pop_summary["by_data_origin"][DATA_ORIGIN_DOWNLOADS_ONLY]["projects"] == 1

    # Verify merged project 69010000001 has both origins & both keywords without double-counting budget
    by_cid = {r["canonical_id"]: r for r in pop}
    p1 = by_cid["project-number:69010000001"]
    assert p1["data_origin"] == DATA_ORIGIN_PRE_FILTER
    assert p1["source_origins"] == [DATA_ORIGIN_DOWNLOADS_ONLY, DATA_ORIGIN_PRE_FILTER]
    assert p1["keywords"] == ["ระบบสารสนเทศ", "วิเคราะห์ข้อมูล"]
    assert p1["budget_thb"] == 10_000_000.0
    assert p1["top_level_artifact_count"] == 2

    # Verify keyword overlap matrix reflects exact shared projects (69010000001 & 69010000002)
    overlap = comp["keyword_overlap"]
    assert overlap["multi_keyword_project_count"] == 2
    assert overlap["matrix"]["ระบบสารสนเทศ"]["วิเคราะห์ข้อมูล"] == 2
    assert overlap["overlapping_pairs"] == [
        {
            "keyword_a": "ระบบสารสนเทศ",
            "keyword_b": "วิเคราะห์ข้อมูล",
            "shared_projects": 2,
        }
    ]

    # Pre-filter stage-eligible denominator has ONLY rows 1..5 (rows 6 & 7 are stage-ineligible;
    # post_filter_index rows 69020000001/2 are strictly isolated in post_filter_index stratum!)
    pf_elig = comp["policy_comparison_by_stratum"]["pre_filter_stage_eligible"]
    assert pf_elig["total_projects"] == 5
    assert pf_elig["total_budget_thb"] == pytest.approx(24_863_000.0)

    pol_a = pf_elig["policies"]["policy_a_current"]
    pol_b = pf_elig["policies"]["policy_b_it_maintenance"]
    pol_c = pf_elig["policies"]["policy_c_all_maintenance_scored"]
    pol_d = pf_elig["policies"]["policy_d_profile_specific"]

    # Policy A accepts only 69010000001 (10M); excludes 4 rows
    assert pol_a["accepted_projects"] == 1
    assert pol_a["excluded_projects"] == 4
    assert pol_a["recovered_projects"] == 0
    assert pol_a["relevance_metrics"]["accepted_relevant_tp"] == 1
    assert (
        pol_a["relevance_metrics"]["excluded_relevant_fn"] == 2
    )  # 69010000002 & 69010000004
    assert pol_a["relevance_metrics"]["false_negative_rate"] == pytest.approx(0.6667)

    # Policy B recovers 69010000002 (IT maintenance, 5.213M, relevant=yes) with 0 irrelevant burden
    assert pol_b["accepted_projects"] == 2
    assert pol_b["recovered_projects"] == 1
    assert pol_b["recovered_budget_thb"] == pytest.approx(5_213_000.0)
    assert pol_b["relevance_metrics"]["recovered_relevant_projects"] == 1
    assert pol_b["relevance_metrics"]["recovered_relevant_budget_thb"] == pytest.approx(
        5_213_000.0
    )
    assert pol_b["relevance_metrics"]["irrelevant_review_burden_added"] == 0
    assert pol_b["relevance_metrics"]["false_negative_rate"] == pytest.approx(0.3333)

    # Policy C recovers 69010000002 (yes) + 69010000003 (no, HVAC), flags both for scoring
    assert pol_c["accepted_projects"] == 3
    assert pol_c["recovered_projects"] == 2
    assert pol_c["flagged_for_relevance_scoring_count"] == 2
    assert pol_c["recovered_budget_thb"] == pytest.approx(6_413_000.0)
    assert pol_c["relevance_metrics"]["recovered_relevant_projects"] == 1
    assert pol_c["relevance_metrics"]["irrelevant_review_burden_added"] == 1

    # Policy D (TOR) recovers 69010000002 (IT maint, 5.213M) + 69010000004 (ML selection, 8M) -> 0% FNR!
    assert pol_d["accepted_projects"] == 3
    assert pol_d["recovered_projects"] == 2
    assert pol_d["recovered_budget_thb"] == pytest.approx(13_213_000.0)
    assert pol_d["relevance_metrics"]["recovered_relevant_projects"] == 2
    assert pol_d["relevance_metrics"]["recovered_relevant_budget_thb"] == pytest.approx(
        13_213_000.0
    )
    assert pol_d["relevance_metrics"]["irrelevant_review_burden_added"] == 0
    assert pol_d["relevance_metrics"]["false_negative_rate"] == pytest.approx(0.0)

    # Verify empirical workload baseline computed from the 2 downloaded DI-01 projects
    # (avg 2.0 files/proj, avg 5.0 total occ/proj, avg 5.0 MB/proj)
    wl = comp["workload_baseline"]
    assert wl["source"] == "di01_empirical_downloaded_projects"
    assert wl["avg_top_level_files_per_project"] == pytest.approx(2.0)
    assert wl["avg_download_mb_per_project"] == pytest.approx(5.0)
    assert pol_d["estimated_incremental_workload"][
        "estimated_incremental_download_mb"
    ] == pytest.approx(10.0)

    # Verify post_filter_index stratum isolation (Policy D LUE recovers 69020000001 only)
    post_stratum = comp["policy_comparison_by_stratum"]["post_filter_index"]
    assert post_stratum["total_projects"] == 2
    assert post_stratum["policies"]["policy_a_current"]["excluded_projects"] == 2
    assert (
        post_stratum["policies"]["policy_d_profile_specific"]["recovered_projects"] == 1
    )
    assert post_stratum["policies"]["policy_d_profile_specific"][
        "recovered_canonical_ids"
    ] == ["project-number:69020000001"]

    # Verify review CSV contains all excluded / policy-flipping candidates with human labels round-tripped
    parsed_csv = list(csv.DictReader(io.StringIO(review_csv)))
    exported_ids = {row["canonical_id"] for row in parsed_csv}
    assert exported_ids == {
        "project-number:69010000002",
        "project-number:69010000003",
        "project-number:69010000004",
        "project-number:69010000005",
        "project-number:69020000001",
        "project-number:69020000002",
    }
    row_by_id = {row["canonical_id"]: row for row in parsed_csv}
    assert row_by_id["project-number:69010000002"]["policy_flips"] == "B,C,D"
    assert row_by_id["project-number:69010000002"]["business_relevant"] == "yes"
    assert row_by_id["project-number:69010000003"]["policy_flips"] == "C"
    assert row_by_id["project-number:69010000004"]["policy_flips"] == "D"

    # Verify fail-closed sanitization scrubbed home paths, emails, and bearer/query tokens
    all_text = "\n".join(
        [
            json.dumps(pop, ensure_ascii=False),
            json.dumps(comp, ensure_ascii=False),
            summary_md,
            review_csv,
        ]
    )
    verify_no_leaks(all_text)
    assert "test@agency.go.th" not in all_text
    assert "SUPERSECRET999" not in all_text
    assert "fakesig999" not in all_text
    assert str(Path.home()) not in all_text
    assert comp["sanitization_stats"]["emails_redacted"] >= 1
    assert comp["sanitization_stats"]["home_paths_redacted"] >= 1


def test_determinism_and_cli_execution(tmp_path: Path) -> None:
    fx = _build_synthetic_di03_fixtures(tmp_path)
    out1 = tmp_path / "run1"
    out2 = tmp_path / "run2"

    rc1 = main(
        [
            "--di01-bundle",
            str(fx["di01"]),
            "--search-rows",
            str(fx["search_rows"]),
            "--crawl-report",
            str(fx["crawl_report"]),
            "--relevance-csv",
            str(fx["relevance_csv"]),
            "--output-dir",
            str(out1),
        ]
    )
    rc2 = main(
        [
            "--crawl-report",
            str(fx["crawl_report"]),
            "--search-rows",
            str(fx["search_rows"]),
            "--di01-bundle",
            str(fx["di01"]),
            "--relevance-csv",
            str(fx["relevance_csv"]),
            "--output-dir",
            str(out2),
        ]
    )
    assert rc1 == 0
    assert rc2 == 0

    for fname in (
        "di03_population.jsonl",
        "di03_policy_comparison.json",
        "di03_summary.md",
        "di03_relevance_review.csv",
    ):
        content1 = (out1 / fname).read_text(encoding="utf-8")
        content2 = (out2 / fname).read_text(encoding="utf-8")
        assert content1 == content2, f"Non-deterministic output in {fname}"
        verify_no_leaks(content1)


def test_fail_closed_write_blocks_unsanitized_leaks(tmp_path: Path) -> None:
    leaky_home = f"{Path.home()}/secret/file.xlsx"
    with pytest.raises(SanitizationGateError):
        write_di03_outputs(
            output_dir=tmp_path / "blocked",
            population_records=[{"canonical_id": "x", "leak": leaky_home}],
            policy_comparison={},
            summary_md="# clean",
            review_csv_text="canonical_id\n",
        )
    assert not (tmp_path / "blocked").exists()


def test_helpers_and_invalid_relevance_csv_rejected(tmp_path: Path) -> None:
    assert classify_budget_band(None) == "unknown"
    assert classify_budget_band(50_000) == "< 100k"
    assert classify_budget_band(250_000) == "100k - < 500k"
    assert classify_budget_band(500_000) == "500k - < 1M"
    assert classify_budget_band(5_213_000) == "5M - < 10M"
    assert classify_budget_band(80_000_000) == ">= 50M"

    code, _label, src = infer_procurement_method(
        explicit_method=None,
        project_name="ประกวดราคาจ้างระบบ ด้วยวิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding)",
    )
    assert code == "e_bidding"
    assert src == "inferred_from_project_name"

    bad_csv = tmp_path / "bad_rel.csv"
    bad_csv.write_text(
        "canonical_id,business_relevant\nproject-number:69010000001,maybe\n",
        encoding="utf-8",
    )
    fx = _build_synthetic_di03_fixtures(tmp_path)
    with pytest.raises(ValueError, match="Invalid business_relevant"):
        analyze_opportunity_loss(
            search_rows_paths=[fx["search_rows"]],
            relevance_csv_path=bad_csv,
        )


def test_custom_policy_d_override() -> None:
    custom_cfg = {
        "tor": PolicyDProfileRule(
            profile="tor",
            business_category="strict_tor",
            exclusion_rules=("ทางหลวง", "วิธีคัดเลือก", "บำรุงรักษา", "วิธีเฉพาะเจาะจง"),
            allow_it_maintenance=False,
        ),
        "unassigned": PolicyDProfileRule(
            profile="unassigned",
            business_category="strict_default",
            exclusion_rules=("ทางหลวง", "วิธีคัดเลือก", "บำรุงรักษา", "วิธีเฉพาะเจาะจง"),
        ),
    }
    res = evaluate_policies_for_project(
        project_name="จ้างบำรุงรักษาระบบสารสนเทศ",
        agency="กรมข้อมูล",
        procurement_method="วิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding)",
        budget_thb=3_000_000.0,
        keywords=["วิเคราะห์ข้อมูล"],
        policy_d_config=custom_cfg,
    )
    assert res["policy_d_profile_specific"]["excluded"] is True
    assert res["policy_d_profile_specific"]["business_category"] == "strict_tor"


def test_colab_notebook_is_valid_json_with_empty_outputs() -> None:
    nb_path = REPO_ROOT / "notebooks" / "02_Keyword_Opportunity_Loss.ipynb"
    assert nb_path.is_file()
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    assert nb["nbformat"] == 4
    code_cells = [c for c in nb["cells"] if c["cell_type"] == "code"]
    assert len(code_cells) >= 4
    for cell in code_cells:
        assert cell.get("outputs") == []
        assert cell.get("execution_count") is None


def test_policy_a_agency_parity_malformed_search_rows_empty_policy_d_and_evaluable_parity(
    tmp_path: Path,
) -> None:
    # 1. Policy A matches production browser_discovery.py (project_name only, not agency)
    highway_it = evaluate_policies_for_project(
        project_name="ประกวดราคาจ้างพัฒนาระบบวิเคราะห์ข้อมูล ด้วยวิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding)",
        agency="กรมทางหลวง",
        procurement_method="วิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding)",
        budget_thb=10_000_000.0,
        keywords=["วิเคราะห์ข้อมูล"],
    )
    assert highway_it["policy_a_current"]["excluded"] is False

    # 2. parse_search_rows_snapshot skips table header & no-results placeholder rows
    snap = {
        "keyword": "วิเคราะห์ข้อมูล",
        "pages": [
            {
                "page_num": 1,
                "rows": [
                    {
                        "cells": [
                            "ลำดับ",
                            "หน่วยงาน",
                            "หน่วยจัดซื้อ",
                            "ชื่อโครงการ",
                            "วงเงินงบประมาณ (บาท)",
                            "สถานะโครงการ",
                            "ดูข้อมูล",
                        ]
                    },
                    {"cells": ["ไม่พบข้อมูล"]},
                    {
                        "cells": [
                            "1",
                            "กรมข้อมูล",
                            "ส่วนพัสดุ",
                            "ประกวดราคาจ้างระบบวิเคราะห์ข้อมูล (เลขที่โครงการ : 69110000001)",
                            "5,000,000.00",
                            "",
                            "article",
                        ]
                    },
                ],
            }
        ],
    }
    parsed, meta = parse_search_rows_snapshot(snap)
    assert len(parsed) == 1
    assert meta["malformed_rows_skipped"] == 2

    # 3. _load_policy_d_config_file honors explicit empty exclusion_rules: []
    cfg_path = tmp_path / "policy_d_empty.json"
    cfg_path.write_text(
        json.dumps({"tor": {"business_category": "open", "exclusion_rules": []}}),
        encoding="utf-8",
    )
    loaded = _load_policy_d_config_file(cfg_path)
    assert loaded["tor"].exclusion_rules == ()

    # 4. Evaluable denominator matches across combined_evaluable and budget/method/agency breakdowns
    # even when a pre_filter_search_row has blank status (eligible=None)
    sr_path = tmp_path / "blank_status_sr.json"
    sr_path.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    fx = _build_synthetic_di03_fixtures(tmp_path)
    _pop, comp, _md, _csv = analyze_opportunity_loss(
        di01_bundle_paths=[fx["di01"]],
        search_rows_paths=[fx["search_rows"], sr_path],
    )
    expected_eval = comp["policy_comparison_by_stratum"]["combined_evaluable"][
        "total_projects"
    ]
    assert (
        sum(b["evaluable_projects"] for b in comp["budget_band_distribution"])
        == expected_eval
    )
    assert (
        sum(m["evaluable_projects"] for m in comp["procurement_method_breakdown"])
        == expected_eval
    )
    assert (
        sum(a["evaluable_projects"] for a in comp["agency_distribution"])
        == expected_eval
    )
