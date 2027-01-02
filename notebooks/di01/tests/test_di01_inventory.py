"""Deterministic synthetic unit tests for DI-01 (COL-01) offline inventory pipeline.

All fixtures are generated in-memory / under pytest ``tmp_path``; zero real
historical data, credentials, or live network calls are used.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import zipfile

import openpyxl
from pypdf import PdfWriter
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from notebooks.di01.build_di01_bundle import (  # noqa: E402
    InventoryPolicy,
    SanitizationGateError,
    build_di01_bundle,
    inspect_archive_tree,
    main,
    verify_no_leaks,
    write_di01_outputs,
)


def _make_valid_pdf(
    num_pages: int = 1, *, width: int = 200, height: int = 200
) -> bytes:
    """Create a deterministic minimal valid PDF."""
    buf = io.BytesIO()
    writer = PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=width, height=height)
    writer.add_metadata(
        {"/Producer": "di01-synthetic-test", "/CreationDate": "D:20260101000000Z"}
    )
    writer.write(buf)
    return buf.getvalue()


def _make_zip(
    entries: list[tuple[str, bytes]], *, compress_type: int = zipfile.ZIP_DEFLATED
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compress_type) as zf:
        for name, content in entries:
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = compress_type
            zf.writestr(info, content)
    return buf.getvalue()


def _build_synthetic_corpus(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Build synthetic crawl_report.json, procurement_index.xlsx, and downloads_dir."""
    valid_pdf_shared = _make_valid_pdf(num_pages=2)
    valid_pdf_pricing = _make_valid_pdf(num_pages=1, width=300, height=300)
    empty_zip = _make_zip([])
    corrupt_pdf = b"%PDF-1.4\n%%corrupted-body-without-xref"
    corrupt_zip = b"PK\x03\x04not-a-valid-zip-archive"

    # Nested ZIP inside a generic-named outer ZIP (mirrors C3 generic ZIP issue)
    inner_zip = _make_zip([("specs/ขอบเขตของงาน_TOR.pdf", valid_pdf_shared)])
    generic_outer_zip = _make_zip([("nested_bundle/package_inner.zip", inner_zip)])

    downloads_dir = tmp_path / "downloads"

    # Project 1: 69109254767 — generic ZIP containing nested ZIP with valid TOR PDF,
    # reported as no_artifact_evidence, missing pricing download.
    p1_dir = downloads_dir / "69109254767_data_platform"
    p1_dir.mkdir(parents=True)
    (p1_dir / "ฉบับแรก 01.zip").write_bytes(generic_outer_zip)

    # Project 2: 69109052856 — empty ZIP + 0-byte file + corrupt PDF, falsely reported succeeded!
    p2_dir = downloads_dir / "69109052856_analytics"
    p2_dir.mkdir(parents=True)
    (p2_dir / "empty_bundle.zip").write_bytes(empty_zip)
    (p2_dir / "zero_bytes.pdf").write_bytes(b"")
    (p2_dir / "corrupt_tor.pdf").write_bytes(corrupt_pdf)
    (p2_dir / "broken_archive.zip").write_bytes(corrupt_zip)

    # Project 3: 69089190619 — clean project with duplicate SHA-256 PDF (matches nested PDF in Project 1)
    # plus valid pricing PDF under mid_price section.
    p3_dir = downloads_dir / "69089190619_warehouse"
    (p3_dir / "tor").mkdir(parents=True)
    (p3_dir / "mid_price").mkdir(parents=True)
    (p3_dir / "tor" / "ขอบเขตของงาน_final.pdf").write_bytes(valid_pdf_shared)
    (p3_dir / "mid_price" / "ประกาศราคากลาง.pdf").write_bytes(valid_pdf_pricing)

    # Synthetic crawl_report.json with deliberate secrets, URL query tokens, home paths, and contact PII
    fake_home = str(Path.home())
    report_payload = {
        "keyword": "วิเคราะห์ข้อมูล",
        "declared_site_year": 2570,
        "download_dir": f"{fake_home}/OneDrive/Download/TOR",
        "request_headers": {
            "Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.fakesig12345",
            "Cookie": "JSESSIONID=SECRET_SESSION_999",
        },
        "source_url": "https://process5.gprocurement.go.th/egp-agpc01-web/announcement?token=SUPERSECRETTOKEN&api_key=KEY999#frag",
        "projects": [
            {
                "project_number": "69109254767",
                "project_name": (
                    "จ้างพัฒนาระบบวิเคราะห์ข้อมูล "
                    "https://process5.gprocurement.go.th/doc?access_token=TOK12345 "
                    "ติดต่อ somchai.dev@agency.go.th โทร 081-234-5678"
                ),
                "agency": "กรมทดสอบระบบสารสนเทศ",
                "procurement_method": "วิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding)",
                "budget_thb": 3500000,
                "proposal_submission_date": "2026-12-15",
                "source_status_text": "ประกาศเชิญชวน",
                "artifact_bucket": "no_artifact_evidence",
                "contact_name": "นายสมชาย ทดสอบ",
                "contact_email": "officer@example.go.th",
                "contact_phone": "02-123-4567",
                "Authorization": "Bearer SECRET_HEADER_VALUE_XYZ",
                "local_path": f"{fake_home}/private/raw/69109254767",
                "target_outcomes": [
                    {"target_key": "pricing_mid_price", "status": "unavailable"},
                    {"target_key": "tor_final", "status": "valid"},
                ],
                "downloads": [
                    {
                        "file_name": "ฉบับแรก 01.zip",
                        "source_label": "ขอบเขตของงาน",
                        "target_key": "tor_final",
                        "source_section": "tor",
                        "download_url": "https://process5.gprocurement.go.th/file.zip?sig=SECRETSIG",
                    }
                ],
            },
            {
                "project_number": "69109052856",
                "project_name": "จ้างออกแบบระบบฐานข้อมูลใหญ่ /Users/alice/secret/local.txt",
                "agency": "สำนักงานสถิติจำลอง",
                "procurement_method": "วิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding)",
                "budget_thb": 2100000,
                "source_status_text": "ร่างขอบเขตของงาน",
                "collection_status": "succeeded",
                "tor_downloaded": True,
            },
            {
                "project_number": "69089190619",
                "project_name": "โครงการพัฒนาระบบคลังข้อมูล",
                "agency": "สำนักงานพัฒนาข้อมูลจำลอง",
                "procurement_method": "วิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding)",
                "budget_thb": 4800000,
                "source_status_text": "ประกาศเชิญชวน",
                "artifact_bucket": "final_tor_downloaded",
            },
            {
                "project_number": "69099324161",
                "project_name": "จ้างบำรุงรักษาระบบสารสนเทศและวิเคราะห์ข้อมูล",
                "agency": "กรมเทคโนโลยีจำลอง",
                "procurement_method": "วิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding)",
                "budget_thb": 5213000,
                "source_status_text": "ประกาศเชิญชวน",
            },
            {
                "project_number": "69109378042",
                "project_name": "จ้างพัฒนาระบบวิเคราะห์ข้อมูลเฉพาะทาง",
                "agency": "กรมเทคโนโลยีจำลอง",
                "procurement_method": "วิธีเฉพาะเจาะจง",
                "budget_thb": 450000,
                "source_status_text": "ประกาศเชิญชวน",
            },
            {
                "project_number": "69109999901",
                "project_name": "โครงการวิเคราะห์ข้อมูลระยะหลังประกาศผู้ชนะ",
                "agency": "กรมทดสอบระบบสารสนเทศ",
                "procurement_method": "วิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding)",
                "budget_thb": 1200000,
                "source_status_text": "จัดทำสัญญา/บริหารสัญญา",
            },
        ],
    }
    report_path = tmp_path / "crawl_report.json"
    report_path.write_text(
        json.dumps(report_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # Synthetic procurement_index.xlsx (merges with existing project + adds 1 prelim-pricing project)
    xlsx_path = tmp_path / "procurement_index.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "projects"
    ws.append(
        [
            "download_date",
            "project_name",
            "organization",
            "project_number",
            "budget",
            "proposal_submission_date",
            "keyword",
            "tor_downloaded",
            "prelim_pricing",
            "search_name",
            "tracking_status",
            "closed_reason",
            "artifact_bucket",
            "declared_site_year",
            "contact_email",
        ]
    )
    ws.append(
        [
            "2026-12-20",
            "โครงการพัฒนาระบบคลังข้อมูล",
            "สำนักงานพัฒนาข้อมูลจำลอง",
            "69089190619",
            "4,800,000",
            "2026-12-25",
            "ระบบคลังข้อมูล",
            True,
            False,
            "โครงการพัฒนาระบบคลังข้อมูล",
            "tor_downloaded",
            "",
            "final_tor_downloaded",
            2570,
            "private.leak@agency.go.th",
        ]
    )
    ws.append(
        [
            "2026-12-21",
            "โครงการสรุปราคาเบื้องต้นวิเคราะห์ข้อมูล",
            "สำนักงานทดสอบ",
            "69108888802",
            "980,000",
            "2026-12-22",
            "วิเคราะห์ข้อมูล",
            False,
            True,
            "โครงการสรุปราคาเบื้องต้นวิเคราะห์ข้อมูล",
            "prelim_pricing_seen",
            "prelim_pricing",
            "pricing_only",
            2570,
            "another.leak@agency.go.th",
        ]
    )
    wb.save(xlsx_path)

    return report_path, xlsx_path, downloads_dir


def test_full_synthetic_pipeline_identities_failures_dedup_and_sanitization(
    tmp_path: Path,
) -> None:
    report_path, xlsx_path, downloads_dir = _build_synthetic_corpus(tmp_path)

    records, summary_md = build_di01_bundle(
        crawl_report_paths=[report_path],
        xlsx_paths=[xlsx_path],
        downloads_dirs=[downloads_dir],
    )

    meta = records[0]
    assert meta["record_type"] == "bundle_metadata"
    assert meta["schema_version"] == "di01.v1"

    projects = {r["canonical_id"]: r for r in records if r["record_type"] == "project"}
    occurrences = [r for r in records if r["record_type"] == "artifact_occurrence"]
    dedup = {
        r["sha256"]: r for r in records if r["record_type"] == "deduplicated_content"
    }

    # 1. Stable identities & merged keywords/year/stage/exclusions
    assert len(projects) == 7
    p1 = projects["project-number:69109254767"]
    assert p1["project_number"] == "69109254767"
    assert p1["declared_site_year"] == 2570
    assert p1["budget_thb"] == 3500000.0
    assert p1["stage_eligibility"]["outcome"] == "eligible_invitation"
    assert p1["exclusion"]["excluded"] is False
    assert "generic_zip_filename" in p1["known_failure_tags"]
    assert "no_artifact_evidence_with_valid_files" in p1["known_failure_tags"]
    assert "missing_pricing_download" in p1["known_failure_tags"]
    assert "label_context_classification_conflict" in p1["known_failure_tags"]
    assert p1["artifact_bucket_reported"] == "no_artifact_evidence"
    assert p1["artifact_bucket_recomputed"] == "final_tor_downloaded"

    # Project 2: empty ZIP, 0-byte file, corrupt PDF, corrupt ZIP, false success
    p2 = projects["project-number:69109052856"]
    assert p2["stage_eligibility"]["outcome"] == "eligible_pre_award"
    for expected_tag in (
        "empty_file",
        "empty_archive",
        "corrupted_pdf",
        "corrupted_archive",
        "false_success_empty_artifact",
    ):
        assert expected_tag in p2["known_failure_tags"]

    # Project 3: merged across crawl_report + procurement_index.xlsx
    p3 = projects["project-number:69089190619"]
    assert sorted(p3["keywords"]) == ["ระบบคลังข้อมูล", "วิเคราะห์ข้อมูล"]
    assert "missing_pricing_download" not in p3["known_failure_tags"]
    assert "label_context_classification_conflict" not in p3["known_failure_tags"]
    assert p3["artifact_bucket_recomputed"] == "final_tor_downloaded"

    pricing_occ = [
        o
        for o in occurrences
        if o["canonical_id"] == "project-number:69089190619"
        and o["file_name"] == "ประกาศราคากลาง.pdf"
    ]
    assert len(pricing_occ) == 1
    assert (
        pricing_occ[0]["classification_context_aware"]["document_type"] == "mid_price"
    )
    assert pricing_occ[0]["classification_context_aware"]["document_phase"] == "unknown"

    # Exclusions (D-10 / C6 examples)
    p_maint = projects["project-number:69099324161"]
    assert p_maint["exclusion"]["excluded"] is True
    assert p_maint["exclusion"]["matched_rules"] == ["บำรุงรักษา"]
    assert p_maint["exclusion"]["matched_fields"] == ["project_name"]
    assert p_maint["budget_thb"] == 5213000.0
    assert "excluded_by_configured_rule" in p_maint["known_failure_tags"]

    p_direct = projects["project-number:69109378042"]
    assert p_direct["exclusion"]["excluded"] is True
    assert p_direct["exclusion"]["matched_rules"] == ["วิธีเฉพาะเจาะจง"]
    assert p_direct["exclusion"]["matched_fields"] == ["procurement_method"]

    # Post-award & prelim pricing stage outcomes
    assert (
        projects["project-number:69109999901"]["stage_eligibility"]["outcome"]
        == "ineligible_post_award_or_other"
    )
    assert (
        projects["project-number:69108888802"]["stage_eligibility"]["outcome"]
        == "ineligible_prelim_pricing"
    )

    # 2. Nested ZIP inventory provenance
    nested_tor = [
        o
        for o in occurrences
        if o["canonical_id"] == "project-number:69109254767"
        and o["file_name"] == "ขอบเขตของงาน_TOR.pdf"
    ]
    assert len(nested_tor) == 1
    assert nested_tor[0]["nesting_depth"] == 2
    assert nested_tor[0]["parent_archive_path"] == [
        "ฉบับแรก 01.zip",
        "package_inner.zip",
    ]
    assert nested_tor[0]["original_nested_filename"] == "specs/ขอบเขตของงาน_TOR.pdf"
    assert nested_tor[0]["validation_status"] == "valid"
    assert nested_tor[0]["validated_format"] == "pdf"
    assert nested_tor[0]["pdf_page_count"] == 2

    # 3. SHA-256 deduplication with full provenance across two projects (nested + top-level)
    shared_sha = nested_tor[0]["sha256"]
    assert shared_sha in dedup
    dup_rec = dedup[shared_sha]
    assert dup_rec["is_duplicate"] is True
    assert dup_rec["occurrence_count"] == 2
    assert dup_rec["unique_project_count"] == 2
    source_tuples = {
        (
            s["project_canonical_id"],
            s["section"],
            s["target_key"],
            s["filename"],
            s["nesting_depth"],
        )
        for s in dup_rec["sources"]
    }
    assert (
        "project-number:69109254767",
        "tor",
        "tor_final",
        "ขอบเขตของงาน_TOR.pdf",
        2,
    ) in source_tuples
    assert (
        "project-number:69089190619",
        "tor",
        "tor",
        "ขอบเขตของงาน_final.pdf",
        0,
    ) in source_tuples
    assert meta["counts"]["duplicate_occurrences"] == 1
    assert meta["counts"]["duplicate_ratio"] > 0.0

    # 4. Sanitization gate: zero secrets, URL tokens, home paths, or personal contact fields survive
    serialized = (
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records)
        + "\n"
        + summary_md
    )
    for forbidden in (
        "SUPERSECRETTOKEN",
        "KEY999",
        "TOK12345",
        "SECRETSIG",
        "fakesig12345",
        "SECRET_SESSION_999",
        "SECRET_HEADER_VALUE_XYZ",
        "somchai.dev@agency.go.th",
        "officer@example.go.th",
        "private.leak@agency.go.th",
        "another.leak@agency.go.th",
        "081-234-5678",
        "02-123-4567",
        "นายสมชาย ทดสอบ",
        "/Users/alice",
        str(Path.home()),
        str(tmp_path.resolve()),
    ):
        assert forbidden not in serialized, f"Leaked sensitive string: {forbidden}"

    # Verify non-PII procurement numbers & clean URLs remain intact
    assert "69099324161" in serialized
    assert "69109254767" in serialized
    assert "https://process5.gprocurement.go.th/doc" in p1["project_name"]
    assert meta["sanitization_stats"]["url_tokens_stripped"] >= 1
    assert meta["sanitization_stats"]["emails_redacted"] >= 1
    assert meta["sanitization_stats"]["phones_redacted"] >= 1
    assert meta["sanitization_stats"]["contact_fields_redacted"] >= 3
    assert meta["sanitization_stats"]["home_paths_redacted"] >= 2

    # Summary includes required tables
    assert "## 2. Counts by Failure Category" in summary_md
    assert "## 3. Counts by File Type & Validation Outcome" in summary_md
    assert "Duplicate ratio" in summary_md


def test_bounded_recursion_depth_and_zip_bomb_protection() -> None:
    pdf_bytes = _make_valid_pdf(1)

    # 1. Recursion depth bound: 4 levels deep with max_recursion_depth=2
    lvl4 = _make_zip([("deep.pdf", pdf_bytes)])
    lvl3 = _make_zip([("lvl4.zip", lvl4)])
    lvl2 = _make_zip([("lvl3.zip", lvl3)])
    lvl1 = _make_zip([("lvl2.zip", lvl2)])

    depth_records = inspect_archive_tree(
        lvl1,
        file_name="lvl1.zip",
        canonical_id="project-number:69000000001",
        project_number="69000000001",
        policy=InventoryPolicy(max_recursion_depth=2),
    )
    assert max(r["nesting_depth"] for r in depth_records) == 2
    assert not any(r["file_name"] == "deep.pdf" for r in depth_records)
    stopped = [
        r for r in depth_records if r.get("recursion_stopped_reason") == "depth_limit"
    ]
    assert len(stopped) == 1
    assert "archive_limit_exceeded" in stopped[0]["known_failure_tags"]

    # 2. Zip-bomb compression ratio protection (1 MiB of zeros compresses ~1000x)
    bomb_zip = _make_zip([("zeros.txt", b"0" * (1024 * 1024))])
    bomb_records = inspect_archive_tree(
        bomb_zip,
        file_name="bomb.zip",
        canonical_id="project-number:69000000002",
        project_number="69000000002",
        policy=InventoryPolicy(max_compression_ratio=50.0),
    )
    assert len(bomb_records) == 1
    assert bomb_records[0]["validation_status"] == "invalid"
    assert bomb_records[0]["validation_reason"] == "compression_ratio"
    assert "archive_limit_exceeded" in bomb_records[0]["known_failure_tags"]

    # 3. Nested member expanded byte limit protection
    # Two 20 KiB random-ish payloads inside nested zip with max_expanded_bytes_per_root=25 KiB
    payload_a = bytes((i * 37 + 13) % 256 for i in range(20 * 1024))
    payload_b = bytes((i * 53 + 7) % 256 for i in range(20 * 1024))
    nested_big = _make_zip(
        [("a.txt", payload_a), ("b.txt", payload_b)], compress_type=zipfile.ZIP_STORED
    )
    exp_records = inspect_archive_tree(
        nested_big,
        file_name="expanded.zip",
        canonical_id="project-number:69000000003",
        project_number="69000000003",
        policy=InventoryPolicy(max_expanded_bytes_per_root=25 * 1024),
    )
    assert any(
        r["validation_reason"] == "expansion_limit"
        and "archive_limit_exceeded" in r["known_failure_tags"]
        for r in exp_records
    )

    # 4. Member count cap
    many_entries = [(f"doc_{i:02d}.pdf", pdf_bytes) for i in range(6)]
    many_zip = _make_zip(many_entries)
    capped_records = inspect_archive_tree(
        many_zip,
        file_name="many.zip",
        canonical_id="project-number:69000000004",
        project_number="69000000004",
        policy=InventoryPolicy(max_members_per_archive=3, max_total_members_per_root=3),
    )
    # Outer zip fails validate_artifact entry_limit when > max_entries
    assert capped_records[0]["validation_reason"] == "entry_limit"
    assert "archive_limit_exceeded" in capped_records[0]["known_failure_tags"]


def test_fail_closed_sanitization_gate_raises_on_leaks() -> None:
    with pytest.raises(SanitizationGateError, match="auth_header"):
        verify_no_leaks("Authorization: Bearer topsecret123456")

    with pytest.raises(SanitizationGateError, match="email_address"):
        verify_no_leaks("contact person is leaks@agency.go.th")

    with pytest.raises(SanitizationGateError, match="user_home_path_pattern"):
        verify_no_leaks("saved at /Users/someone/Downloads/file.zip")

    with pytest.raises(SanitizationGateError, match="url_query_secret"):
        verify_no_leaks("https://example.go.th/dl?token=abc123")


def test_deterministic_cli_and_valid_empty_notebook(tmp_path: Path) -> None:
    report_path, xlsx_path, downloads_dir = _build_synthetic_corpus(tmp_path)
    out_a = tmp_path / "out_a"
    out_b = tmp_path / "out_b"

    for out_dir in (out_a, out_b):
        rc = main(
            [
                "--crawl-report",
                str(report_path),
                "--xlsx",
                str(xlsx_path),
                "--downloads-dir",
                str(downloads_dir),
                "--output-dir",
                str(out_dir),
            ]
        )
        assert rc == 0

    assert (out_a / "di01_bundle.jsonl").read_bytes() == (
        out_b / "di01_bundle.jsonl"
    ).read_bytes()
    assert (out_a / "di01_summary.md").read_bytes() == (
        out_b / "di01_summary.md"
    ).read_bytes()

    # Validate Colab notebook structure & zero saved outputs
    nb_path = REPO_ROOT / "notebooks" / "01_Crawl_Inventory_and_Quality.ipynb"
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    assert nb["nbformat"] == 4
    assert len(nb["cells"]) >= 5
    for cell in nb["cells"]:
        if cell["cell_type"] == "code":
            assert cell["outputs"] == []
            assert cell["execution_count"] is None


def test_nested_member_expansion_cap_manifest_symlinks_and_schema_parity(
    tmp_path: Path,
) -> None:
    pdf_bytes = _make_valid_pdf(1)

    # 1. Nested member hits _read_zip_member_bounded expansion_limit across nested ZIPs
    # Inner zip contains two 15 KiB incompressible payloads; outer zip wraps inner zip.
    # Outer zip passes validate_artifact (inner.zip is ~30 KiB), then recursion hits 25 KiB root cap.
    blob_a = bytes((i * 41 + 17) % 256 for i in range(15 * 1024))
    blob_b = bytes((i * 67 + 23) % 256 for i in range(15 * 1024))
    inner_zip = _make_zip(
        [("part1.txt", blob_a), ("part2.txt", blob_b)],
        compress_type=zipfile.ZIP_STORED,
    )
    outer_zip = _make_zip(
        [("inner_pkg.zip", inner_zip)], compress_type=zipfile.ZIP_STORED
    )
    nested_cap_records = inspect_archive_tree(
        outer_zip,
        file_name="outer_pkg.zip",
        canonical_id="project-number:69000000005",
        project_number="69000000005",
        policy=InventoryPolicy(
            max_expanded_bytes_per_root=36 * 1024,
            max_member_bytes=36 * 1024,
        ),
    )
    assert any(
        r["nesting_depth"] == 2
        and r["validation_status"] == "limit_exceeded"
        and r["validation_reason"] == "expansion_limit"
        for r in nested_cap_records
    )

    # 2. Fingerprint canonical ID (missing project_number), crawler_manifest.json resolution,
    # and symlink custody protection
    secret_outside = tmp_path / "outside_secret.txt"
    secret_outside.write_text("TOP_SECRET_OUTSIDE_DATA", encoding="utf-8")

    dl_root = tmp_path / "dl_manifest_test"
    proj_dir = dl_root / "unnamed_folder_without_digits"
    proj_dir.mkdir(parents=True)
    (proj_dir / "crawler_manifest.json").write_text(
        json.dumps(
            {
                "project_number": "",
                "project_name": "โครงการทดสอบไม่มีเลขที่โครงการ",
                "agency": "หน่วยงานจำลอง",
                "budget_thb": 1500000,
                "keyword": "ระบบสารสนเทศ",
                "source_status_text": "ประกาศเชิญชวน",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (proj_dir / "ขอบเขตของงาน.pdf").write_bytes(pdf_bytes)
    (proj_dir / "escape_link.txt").symlink_to(secret_outside)

    records, _summary_md = build_di01_bundle(downloads_dirs=[dl_root])
    projects = [r for r in records if r["record_type"] == "project"]
    occurrences = [r for r in records if r["record_type"] == "artifact_occurrence"]

    assert len(projects) == 1
    assert projects[0]["canonical_id"].startswith("fingerprint:")
    assert len(occurrences) == 1
    assert occurrences[0]["file_name"] == "ขอบเขตของงาน.pdf"
    assert not any("escape_link" in o["file_name"] for o in occurrences)

    # 3. Verify emitted record fields satisfy schema template required keys
    schema_path = (
        REPO_ROOT / "notebooks" / "di01" / "templates" / "di01_bundle.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    required_by_type = {
        branch["title"]: set(branch["required"]) for branch in schema["oneOf"]
    }
    for rec in records:
        rtype = rec["record_type"]
        assert rtype in required_by_type
        missing = required_by_type[rtype] - set(rec.keys())
        assert not missing, f"{rtype} missing required schema keys: {missing}"


def test_hex64_artifact_dirs_sibling_grouping_and_egp_doc_id_not_phone(
    tmp_path: Path,
) -> None:
    pdf_bytes = _make_valid_pdf(1)
    # Nested ZIP with e-GP standard agency doc ID starting with "08" (must NOT be redacted as phone)
    inner_zip = _make_zip([("annoudoc_0801234567_68119547453.pdf", pdf_bytes)])

    # Simulate tenant storage path where the 64-hex SHA dir accidentally contains 11 decimal digits
    sha_dir_with_11_digits = "a" * 20 + "02618188770" + "b" * 33
    assert len(sha_dir_with_11_digits) == 64
    proj_uuid_dir = tmp_path / "projects" / "0737a862-d2ea-4c1f-93be-90cb695577b8"
    (proj_uuid_dir / "artifacts" / sha_dir_with_11_digits).mkdir(parents=True)
    (
        proj_uuid_dir
        / "artifacts"
        / sha_dir_with_11_digits
        / "68119547453_05062569_1.zip"
    ).write_bytes(inner_zip)
    sibling_sha_dir = "c" * 64
    (proj_uuid_dir / "artifacts" / sibling_sha_dir).mkdir(parents=True)
    (proj_uuid_dir / "artifacts" / sibling_sha_dir / "ประกาศเชิญชวน.pdf").write_bytes(
        pdf_bytes
    )

    records, _summary_md = build_di01_bundle(downloads_dirs=[tmp_path / "projects"])
    projects = [r for r in records if r["record_type"] == "project"]
    occurrences = [r for r in records if r["record_type"] == "artifact_occurrence"]

    # Both the ZIP and sibling ประกาศเชิญชวน.pdf resolve to project-number:68119547453 (NOT 02618188770)
    assert len(projects) == 1
    assert projects[0]["canonical_id"] == "project-number:68119547453"
    assert any(
        o["file_name"] == "annoudoc_0801234567_68119547453.pdf" for o in occurrences
    )
    assert records[0]["sanitization_stats"]["phones_redacted"] == 0


def test_di01_nested_pb0_inherits_mid_price_and_cross_section_not_wiped() -> None:
    pdf_bytes = _make_valid_pdf(1)
    pricing_zip = _make_zip([("pB0.pdf", pdf_bytes)])

    # 1. pB0.pdf nested inside ประกาศราคากลาง.zip under section=mid_price must inherit mid_price+unknown
    pricing_recs = inspect_archive_tree(
        pricing_zip,
        file_name="ประกาศราคากลาง.zip",
        canonical_id="project-number:69100000001",
        project_number="69100000001",
        source_section="mid_price",
        target_key="pricing_mid_price",
        source_status_text="ประกาศเชิญชวน",
    )
    pb0 = next(r for r in pricing_recs if r["file_name"] == "pB0.pdf")
    assert pb0["classification_label_only"]["document_type"] == "other"
    assert pb0["classification_context_aware"]["document_type"] == "mid_price"
    assert pb0["classification_context_aware"]["document_phase"] == "unknown"

    # 2. Explicit ประกาศราคากลาง.pdf inside section=tor must retain mid_price+unknown (not wiped by mixed markers)
    cross_recs = inspect_archive_tree(
        pdf_bytes,
        file_name="ประกาศราคากลาง.pdf",
        canonical_id="project-number:69100000002",
        project_number="69100000002",
        source_section="tor",
        target_key="tor_final",
        source_status_text="ประกาศเชิญชวน",
    )
    assert len(cross_recs) == 1
    assert cross_recs[0]["classification_context_aware"]["document_type"] == "mid_price"
    assert cross_recs[0]["classification_context_aware"]["document_phase"] == "unknown"


def test_di01_fail_closed_gate_blocks_extended_leak_patterns_and_no_dir_created(
    tmp_path: Path,
) -> None:
    # Verify all extended leak patterns are blocked fail-closed by verify_no_leaks
    for payload in (
        json.dumps({"p": r"C:\Users\alice\Downloads\secret.zip"}),
        "Thai NID: 1-2345-67890-12-3",
        "Contact phone: 081-234-5678",
        "password=SuperSecret123",
        "/private/var/folders/xx/abc/T/leak.pdf",
        '{"Authorization": "RawSecretHeaderValue"}',
    ):
        with pytest.raises(SanitizationGateError):
            verify_no_leaks(payload)

    # Redacted placeholders must NOT false-positive
    verify_no_leaks(
        '{"Authorization": "[REDACTED_AUTH]", "note": "password=[REDACTED] annoudoc_0801234567_68119547453.pdf"}'
    )

    # Blocked write must not create output_dir
    blocked_dir = tmp_path / "should_not_exist_di01"
    with pytest.raises(SanitizationGateError):
        write_di01_outputs(
            output_dir=blocked_dir,
            records=[{"record_type": "project", "note": "leak@agency.go.th"}],
            summary_md="# clean",
        )
    assert not blocked_dir.exists()


def test_di01_float_excel_project_number_merges_without_double_counting_sanitization(
    tmp_path: Path,
) -> None:
    # Excel numeric float project_number (69089190619.0) must normalize and merge with crawl_report
    xlsx_path = tmp_path / "float_pn.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["project_number", "project_name", "organization", "budget", "keyword"])
    ws.append([69089190619.0, "โครงการระบบข้อมูล", "กรมทางหลวง", 1500000, "ระบบข้อมูล"])
    wb.save(xlsx_path)

    report_path = tmp_path / "dup_report.json"
    report_path.write_text(
        json.dumps(
            {
                "keyword": "ระบบข้อมูล",
                "projects": [
                    {
                        "project_number": "69089190619",
                        "project_name": "โครงการระบบข้อมูล ติดต่อ officer@agency.go.th",
                        "agency": "กรมทางหลวง",
                        "source_status_text": "ประกาศเชิญชวน",
                    },
                    {
                        "project_number": "69089190619",
                        "project_name": "โครงการระบบข้อมูล ติดต่อ officer2@agency.go.th",
                        "agency": "กรมทางหลวง",
                        "source_status_text": "ประกาศเชิญชวน",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    records, _ = build_di01_bundle(
        crawl_report_paths=[report_path], xlsx_paths=[xlsx_path]
    )
    projects = [r for r in records if r["record_type"] == "project"]
    assert len(projects) == 1
    assert projects[0]["canonical_id"] == "project-number:69089190619"
    assert projects[0]["project_number"] == "69089190619"
    # Agency name กรมทางหลวง alone must NOT falsely exclude an IT project
    assert projects[0]["exclusion"]["excluded"] is False
    # Each duplicate row's email is sanitized once (total 2, not double-counted as 3 or 4)
    assert records[0]["sanitization_stats"]["emails_redacted"] == 2
