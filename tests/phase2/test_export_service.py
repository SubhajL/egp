"""Tests for Excel export service."""

from __future__ import annotations

import base64
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from uuid import uuid4

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import text

from tests.support.app_factory import create_test_app as create_app
from egp_api.services.export_service import ExportService
from egp_db.repositories.document_repo import FilesystemDocumentRepository
from egp_db.repositories.project_repo import (
    SqlProjectRepository,
    build_project_upsert_record,
)
from egp_shared_types.enums import (
    ArtifactBucket,
    ClosedReason,
    NotificationType,
    ProcurementType,
    ProjectState,
)

TENANT_ID = "11111111-1111-1111-1111-111111111111"


def _seed_active_subscription(client: TestClient) -> None:
    today = date.today()
    now = datetime.now(UTC).isoformat()
    record_id = str(uuid4())
    with client.app.state.db_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO billing_records (
                    id,
                    tenant_id,
                    record_number,
                    plan_code,
                    status,
                    billing_period_start,
                    billing_period_end,
                    currency,
                    amount_due,
                    created_at,
                    updated_at
                ) VALUES (
                    :id,
                    :tenant_id,
                    :record_number,
                    'monthly_membership',
                    'paid',
                    :billing_period_start,
                    :billing_period_end,
                    'THB',
                    '1500.00',
                    :created_at,
                    :updated_at
                )
                """
            ),
            {
                "id": record_id,
                "tenant_id": TENANT_ID,
                "record_number": f"INV-{record_id[:8]}",
                "billing_period_start": (today - timedelta(days=1)).isoformat(),
                "billing_period_end": (today + timedelta(days=29)).isoformat(),
                "created_at": now,
                "updated_at": now,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO billing_subscriptions (
                    id,
                    tenant_id,
                    billing_record_id,
                    plan_code,
                    status,
                    billing_period_start,
                    billing_period_end,
                    keyword_limit,
                    activated_at,
                    created_at,
                    updated_at
                ) VALUES (
                    :id,
                    :tenant_id,
                    :billing_record_id,
                    'monthly_membership',
                    'active',
                    :billing_period_start,
                    :billing_period_end,
                    5,
                    :activated_at,
                    :created_at,
                    :updated_at
                )
                """
            ),
            {
                "id": str(uuid4()),
                "tenant_id": TENANT_ID,
                "billing_record_id": record_id,
                "billing_period_start": (today - timedelta(days=1)).isoformat(),
                "billing_period_end": (today + timedelta(days=29)).isoformat(),
                "activated_at": now,
                "created_at": now,
                "updated_at": now,
            },
        )


def test_export_to_excel_produces_valid_xlsx_with_headers(tmp_path) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'export.sqlite3'}"
    repo = SqlProjectRepository(database_url=database_url, bootstrap_schema=True)

    repo.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="EGP-2026-0001",
            search_name="ระบบสารสนเทศ",
            detail_name="จัดซื้อระบบสารสนเทศ",
            project_name="จัดซื้อระบบสารสนเทศ",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-05-01",
            budget_amount="1500000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )

    service = ExportService(repo)
    excel_bytes = service.export_to_excel(tenant_id=TENANT_ID)

    assert len(excel_bytes) > 0
    wb = load_workbook(BytesIO(excel_bytes))
    ws = wb.active
    assert ws is not None

    headers = [ws.cell(row=1, column=i).value for i in range(1, 14)]
    assert headers == [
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
    ]

    assert ws.cell(row=2, column=2).value == "จัดซื้อระบบสารสนเทศ"
    assert ws.cell(row=2, column=3).value == "กรมตัวอย่าง"
    assert ws.cell(row=2, column=4).value == "EGP-2026-0001"
    budget_value = ws.cell(row=2, column=5).value
    assert budget_value is not None and float(budget_value) > 0
    assert ws.cell(row=2, column=8).value == "No"
    assert ws.cell(row=2, column=9).value == "No"
    assert ws.cell(row=2, column=10).value == "ระบบสารสนเทศ"
    assert ws.cell(row=2, column=11).value == ProjectState.OPEN_INVITATION.value
    assert ws.cell(row=2, column=12).value is None
    assert ws.cell(row=2, column=13).value == ArtifactBucket.NO_ARTIFACT_EVIDENCE.value


def test_export_respects_state_filter(tmp_path) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'export.sqlite3'}"
    repo = SqlProjectRepository(database_url=database_url, bootstrap_schema=True)

    for i, state in enumerate([ProjectState.OPEN_INVITATION, ProjectState.DISCOVERED]):
        repo.upsert_project(
            build_project_upsert_record(
                tenant_id=TENANT_ID,
                project_number=f"EGP-2026-{i:04d}",
                search_name=f"โครงการ {i}",
                detail_name=f"โครงการ {i}",
                project_name=f"โครงการ {i}",
                organization_name="กรม",
                proposal_submission_date="2026-05-01",
                budget_amount="1000000",
                procurement_type=ProcurementType.SERVICES,
                project_state=state,
            ),
        )

    service = ExportService(repo)
    excel_bytes = service.export_to_excel(
        tenant_id=TENANT_ID,
        project_states=["discovered"],
    )
    wb = load_workbook(BytesIO(excel_bytes))
    ws = wb.active
    assert ws is not None
    assert ws.max_row == 2  # header + 1 filtered row
    assert ws.cell(row=2, column=11).value == ProjectState.DISCOVERED.value


def _seed_project(
    client: TestClient,
    *,
    project_number: str,
    project_name: str,
    organization_name: str,
    procurement_type: ProcurementType,
    project_state: ProjectState,
    budget_amount: str,
    closed_reason: ClosedReason | None = None,
):
    repository = client.app.state.project_repository
    return repository.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number=project_number,
            search_name=project_name,
            detail_name=project_name,
            project_name=project_name,
            organization_name=organization_name,
            proposal_submission_date="2026-05-01",
            budget_amount=budget_amount,
            procurement_type=procurement_type,
            project_state=project_state,
            closed_reason=closed_reason,
        ),
        source_status_text=project_name,
    )


def _ingest_document(
    client: TestClient,
    *,
    project_id: str,
    file_name: str,
    content: bytes,
    source_label: str,
    source_status_text: str,
) -> None:
    from tests.support.artifact_fixtures import valid_pdf

    payload_bytes = (
        valid_pdf(content.decode("utf-8", errors="replace"))
        if file_name.lower().endswith(".pdf") and not content.startswith(b"%PDF-")
        else content
    )
    response = client.post(
        "/v1/documents/ingest",
        json={
            "tenant_id": TENANT_ID,
            "project_id": project_id,
            "file_name": file_name,
            "content_base64": base64.b64encode(payload_bytes).decode("ascii"),
            "source_label": source_label,
            "source_status_text": source_status_text,
        },
    )
    assert response.status_code == 201


def _exported_project_numbers(excel_bytes: bytes) -> list[str]:
    workbook = load_workbook(BytesIO(excel_bytes))
    worksheet = workbook.active
    assert worksheet is not None
    values: list[str] = []
    for row in worksheet.iter_rows(min_row=2, values_only=True):
        project_number = row[3]
        if isinstance(project_number, str) and project_number:
            values.append(project_number)
    return values


def test_export_to_excel_derives_legacy_state_columns_from_db_and_documents(
    tmp_path,
) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'export-legacy.sqlite3'}"
    repo = SqlProjectRepository(database_url=database_url, bootstrap_schema=True)
    document_repo = FilesystemDocumentRepository(tmp_path / "artifacts")

    project = repo.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="EGP-2026-0099",
            search_name="ระบบสุขภาพดิจิทัล",
            detail_name="จัดซื้อระบบสุขภาพดิจิทัล",
            project_name="จัดซื้อระบบสุขภาพดิจิทัล",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-05-01",
            budget_amount="1500000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.WINNER_ANNOUNCED,
            closed_reason=ClosedReason.WINNER_ANNOUNCED,
        ),
        source_status_text="ประกาศผู้ชนะการเสนอราคา",
        raw_snapshot={"keyword": "สุขภาพดิจิทัล"},
    )
    from tests.support.artifact_fixtures import valid_pdf

    document_repo.store_document(
        tenant_id=TENANT_ID,
        project_id=project.id,
        file_name="tor-final.pdf",
        file_bytes=valid_pdf("final-tor"),
        source_label="เอกสารประกวดราคา",
        source_status_text="ประกาศเชิญชวน",
    )

    service = ExportService(repo, document_repository=document_repo)
    excel_bytes = service.export_to_excel(tenant_id=TENANT_ID)

    workbook = load_workbook(BytesIO(excel_bytes))
    worksheet = workbook.active
    assert worksheet is not None

    assert worksheet.cell(row=2, column=7).value == "สุขภาพดิจิทัล"
    assert worksheet.cell(row=2, column=8).value == "Yes"
    assert worksheet.cell(row=2, column=9).value == "No"
    assert worksheet.cell(row=2, column=10).value == "ระบบสุขภาพดิจิทัล"
    assert worksheet.cell(row=2, column=11).value == ProjectState.WINNER_ANNOUNCED.value
    assert worksheet.cell(row=2, column=12).value == ClosedReason.WINNER_ANNOUNCED.value
    assert (
        worksheet.cell(row=2, column=13).value
        == ArtifactBucket.FINAL_TOR_DOWNLOADED.value
    )


def test_export_route_matches_explorer_filter_contract(tmp_path) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'export-route.sqlite3'}"
    client = TestClient(
        create_app(
            artifact_root=tmp_path, database_url=database_url, auth_required=False
        )
    )
    _seed_active_subscription(client)

    matched = _seed_project(
        client,
        project_number="EGP-2026-3101",
        project_name="ที่ปรึกษาระบบสุขภาพดิจิทัล",
        organization_name="กระทรวงสาธารณสุข",
        procurement_type=ProcurementType.CONSULTING,
        project_state=ProjectState.WINNER_ANNOUNCED,
        budget_amount="3200000",
        closed_reason=ClosedReason.WINNER_ANNOUNCED,
    )
    _seed_project(
        client,
        project_number="EGP-2026-3102",
        project_name="จัดซื้อเครื่องแม่ข่ายส่วนกลาง",
        organization_name="เทศบาลตัวอย่าง",
        procurement_type=ProcurementType.GOODS,
        project_state=ProjectState.OPEN_INVITATION,
        budget_amount="800000",
    )
    _seed_project(
        client,
        project_number="EGP-2026-3103",
        project_name="ที่ปรึกษาระบบสุขภาพดิจิทัล ระยะที่ 2",
        organization_name="กระทรวงสาธารณสุข",
        procurement_type=ProcurementType.CONSULTING,
        project_state=ProjectState.DISCOVERED,
        budget_amount="1500000",
    )

    _ingest_document(
        client,
        project_id=matched.id,
        file_name="tor-final-v1.pdf",
        content=b"tor-v1",
        source_label="เอกสารประกวดราคา",
        source_status_text="ประกาศเชิญชวน",
    )
    _ingest_document(
        client,
        project_id=matched.id,
        file_name="tor-final-v2.pdf",
        content=b"tor-v2",
        source_label="เอกสารประกวดราคา",
        source_status_text="ประกาศเชิญชวน",
    )

    params = [
        ("tenant_id", TENANT_ID),
        ("project_state", ProjectState.WINNER_ANNOUNCED.value),
        ("project_state", ProjectState.DISCOVERED.value),
        ("procurement_type", ProcurementType.CONSULTING.value),
        ("keyword", "สุขภาพ"),
        ("budget_min", "2000000"),
        ("budget_max", "4000000"),
        ("has_changed_tor", "true"),
        ("has_winner", "true"),
    ]

    list_response = client.get("/v1/projects", params=params)
    export_response = client.get("/v1/exports/excel", params=params)

    assert list_response.status_code == 200
    assert export_response.status_code == 200
    assert export_response.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

    expected_numbers = [
        project["project_number"] for project in list_response.json()["projects"]
    ]
    assert expected_numbers == [matched.project_number]
    assert _exported_project_numbers(export_response.content) == expected_numbers


def test_export_route_rejects_invalid_filters(tmp_path) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'export-route-invalid.sqlite3'}"
    client = TestClient(
        create_app(
            artifact_root=tmp_path, database_url=database_url, auth_required=False
        )
    )

    response = client.get(
        "/v1/exports/excel",
        params={"tenant_id": TENANT_ID, "budget_min": "not-a-number"},
    )

    assert response.status_code == 422


def test_export_route_emits_export_ready_notification(tmp_path) -> None:
    sent: list[str] = []
    database_url = f"sqlite+pysqlite:///{tmp_path / 'export-route-notify.sqlite3'}"
    client = TestClient(
        create_app(
            artifact_root=tmp_path,
            database_url=database_url,
            auth_required=False,
            notification_email_sender=lambda *, to, subject, body: sent.append(to),
        )
    )
    client.app.state.notification_repository.create_user(
        tenant_id=TENANT_ID,
        email="owner@example.com",
        role="owner",
    )
    _seed_active_subscription(client)
    _seed_project(
        client,
        project_number="EGP-2026-4101",
        project_name="โครงการส่งออก",
        organization_name="กรมส่งออก",
        procurement_type=ProcurementType.SERVICES,
        project_state=ProjectState.OPEN_INVITATION,
        budget_amount="1200000",
    )

    response = client.get("/v1/exports/excel", params={"tenant_id": TENANT_ID})
    notifications = client.app.state.notification_repository.list_for_tenant(TENANT_ID)

    assert response.status_code == 200
    assert sent == ["owner@example.com"]
    assert notifications[0].notification_type is NotificationType.EXPORT_READY
