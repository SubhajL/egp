"""Behavioral RED/GREEN acceptance tests for C1-C guarded promotion and capture completion."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from egp_api.main import create_app
from egp_db.repositories.project_repo import (
    SqlProjectRepository,
    build_project_upsert_record,
)
from egp_shared_types.enums import ProcurementType, ProjectState

TENANT_ID = "11111111-1111-4111-8111-111111111111"
INTERNAL_WORKER_TOKEN = "c1-test-internal-worker-token"


def test_internal_worker_discover_rejects_unbound_tor_downloaded_state(
    tmp_path: Path,
) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'c1-discover-guard.sqlite3'}"
    app = create_app(
        artifact_root=tmp_path / "artifacts",
        database_url=database_url,
        auth_required=False,
        internal_worker_token=INTERNAL_WORKER_TOKEN,
        bootstrap_schema=True,
    )
    client = TestClient(app)

    response = client.post(
        "/internal/worker/projects/discover",
        headers={"X-EGP-Worker-Token": INTERNAL_WORKER_TOKEN},
        json={
            "tenant_id": TENANT_ID,
            "keyword": "ระบบเครือข่าย",
            "project_number": "69109052856",
            "project_name": "จัดซื้อระบบเครือข่าย",
            "organization_name": "กรมตัวอย่าง",
            "project_state": ProjectState.TOR_DOWNLOADED.value,
            "source_status_text": "ประกาศเชิญชวน",
        },
    )
    assert response.status_code == 422


def test_project_repository_rejects_unbound_tor_downloaded_upsert_and_transition(
    tmp_path: Path,
) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'c1-project-guard.sqlite3'}"
    repo = SqlProjectRepository(database_url=database_url, bootstrap_schema=True)

    with pytest.raises(ValueError, match="tor_downloaded"):
        repo.upsert_project(
            build_project_upsert_record(
                tenant_id=TENANT_ID,
                project_number="69109052857",
                search_name="โครงการทดสอบ",
                detail_name="โครงการทดสอบ",
                project_name="โครงการทดสอบ",
                organization_name="กรมตัวอย่าง",
                proposal_submission_date="2026-05-01",
                budget_amount="1000000.00",
                procurement_type=ProcurementType.SERVICES,
                project_state=ProjectState.TOR_DOWNLOADED,
            ),
            source_status_text="ประกาศเชิญชวน",
        )

    project = repo.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="69109052858",
            search_name="โครงการทดสอบ 2",
            detail_name="โครงการทดสอบ 2",
            project_name="โครงการทดสอบ 2",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-05-01",
            budget_amount="1000000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )

    with pytest.raises(ValueError, match="tor_downloaded"):
        repo.transition_project(
            tenant_id=TENANT_ID,
            project_id=project.id,
            next_state=ProjectState.TOR_DOWNLOADED,
            source_status_text="เอกสารประกวดราคา",
        )


def test_capture_completion_promotes_verified_final_tor_atomically_with_audit_and_no_duplicate_on_replay(
    tmp_path: Path,
) -> None:
    from egp_crawler_core.document_collection import (
        CapturedArtifact,
        DocumentCollectionResult,
        DocumentTargetOutcome,
    )
    from egp_db.repositories.audit_repo import SqlAuditRepository
    from egp_db.repositories.capture_completion_repo import (
        SqlCaptureCompletionRepository,
    )
    from egp_db.repositories.document_repo import create_document_repository
    from egp_document_classifier.artifact_validation import validate_artifact
    from egp_domain.capture_completion import CaptureCompletionCoordinator
    from egp_shared_types.enums import CaptureCompletionStatus

    database_url = f"sqlite+pysqlite:///{tmp_path / 'c1c-promote.sqlite3'}"
    project_repo = SqlProjectRepository(
        database_url=database_url, bootstrap_schema=True
    )
    doc_repo = create_document_repository(
        database_url=database_url,
        artifact_root=tmp_path / "artifacts",
        bootstrap_schema=True,
    )
    audit_repo = SqlAuditRepository(database_url=database_url, bootstrap_schema=True)
    completion_repo = SqlCaptureCompletionRepository(
        database_url=database_url, bootstrap_schema=True
    )
    project = project_repo.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="69109052860",
            search_name="โครงการทดสอบเลื่อนสถานะ",
            detail_name="โครงการทดสอบเลื่อนสถานะ",
            project_name="โครงการทดสอบเลื่อนสถานะ",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-05-01",
            budget_amount="1000000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )

    from tests.support.artifact_fixtures import valid_pdf

    pdf_bytes = valid_pdf("verified final tor")
    validated = validate_artifact(pdf_bytes, file_name="tor-final.pdf")
    collection = DocumentCollectionResult(
        artifacts=(
            CapturedArtifact(
                file_name="tor-final.pdf",
                file_bytes=pdf_bytes,
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
                source_page_text="",
                project_state=ProjectState.OPEN_INVITATION.value,
                sha256=validated.sha256,
                size_bytes=validated.size_bytes,
                verified_format=validated.format,
            ),
        ),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="target:0:child:0",
                target_key="เอกสารประกวดราคา",
                status="valid",
                required=True,
                artifact_index=0,
            ),
        ),
    )
    coordinator = CaptureCompletionCoordinator(
        document_repository=doc_repo,
        capture_completion_repository=completion_repo,
        project_repository=project_repo,
        audit_repository=audit_repo,
    )

    first = coordinator.execute_capture(
        tenant_id=TENANT_ID,
        project_id=project.id,
        operation_key="op-verified-1",
        origin="worker",
        downloaded_documents=collection,
        source_status_text="ประกาศเชิญชวน",
        allow_promotion=True,
        require_audit=True,
    )
    assert first.operation.status is CaptureCompletionStatus.COMPLETED
    assert first.promoted is True
    assert first.verified_count == 1
    assert first.replayed is False

    updated_project = project_repo.get_project(
        tenant_id=TENANT_ID, project_id=project.id
    )
    assert updated_project is not None
    assert updated_project.project_state is ProjectState.TOR_DOWNLOADED

    with audit_repo._engine.begin() as conn:
        assert audit_repo.has_document_created_audit(
            conn,
            tenant_id=TENANT_ID,
            project_id=project.id,
            document_id=first.stored_documents[0].document.id,
        )

    # Replaying the exact same operation_key is idempotent
    replay = coordinator.execute_capture(
        tenant_id=TENANT_ID,
        project_id=project.id,
        operation_key="op-verified-1",
        origin="worker",
        downloaded_documents=collection,
        source_status_text="ประกาศเชิญชวน",
        allow_promotion=True,
        require_audit=True,
    )
    assert replay.replayed is True
    assert replay.promoted is False
    assert len(doc_repo.list_documents(TENANT_ID, project.id)) == 1

    # Rediscovery preserves already-promoted TOR_DOWNLOADED state
    rediscovered = project_repo.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="69109052860",
            search_name="โครงการทดสอบเลื่อนสถานะ",
            detail_name="โครงการทดสอบเลื่อนสถานะ",
            project_name="โครงการทดสอบเลื่อนสถานะ",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-05-01",
            budget_amount="1000000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.TOR_DOWNLOADED,
        ),
        source_status_text="ประกาศเชิญชวน",
    )
    assert rediscovered.project_state is ProjectState.TOR_DOWNLOADED


def test_partial_capture_persists_valid_doc_but_never_promotes_project_state(
    tmp_path: Path,
) -> None:
    from egp_crawler_core.document_collection import (
        CapturedArtifact,
        DocumentCollectionResult,
        DocumentTargetOutcome,
    )
    from egp_db.repositories.audit_repo import SqlAuditRepository
    from egp_db.repositories.capture_completion_repo import (
        SqlCaptureCompletionRepository,
    )
    from egp_db.repositories.document_repo import create_document_repository
    from egp_document_classifier.artifact_validation import validate_artifact
    from egp_domain.capture_completion import CaptureCompletionCoordinator
    from egp_shared_types.enums import CaptureCompletionStatus
    from tests.support.artifact_fixtures import valid_pdf

    database_url = f"sqlite+pysqlite:///{tmp_path / 'c1c-partial.sqlite3'}"
    project_repo = SqlProjectRepository(
        database_url=database_url, bootstrap_schema=True
    )
    doc_repo = create_document_repository(
        database_url=database_url,
        artifact_root=tmp_path / "artifacts",
        bootstrap_schema=True,
    )
    audit_repo = SqlAuditRepository(database_url=database_url, bootstrap_schema=True)
    completion_repo = SqlCaptureCompletionRepository(
        database_url=database_url, bootstrap_schema=True
    )
    project = project_repo.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="69109052861",
            search_name="โครงการไม่ครบ",
            detail_name="โครงการไม่ครบ",
            project_name="โครงการไม่ครบ",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-05-01",
            budget_amount="1000000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )
    pdf_bytes = valid_pdf("partial valid final tor")
    validated = validate_artifact(pdf_bytes, file_name="tor-final.pdf")
    partial_collection = DocumentCollectionResult(
        artifacts=(
            CapturedArtifact(
                file_name="tor-final.pdf",
                file_bytes=pdf_bytes,
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
                source_page_text="",
                project_state=ProjectState.OPEN_INVITATION.value,
                sha256=validated.sha256,
                size_bytes=validated.size_bytes,
                verified_format=validated.format,
            ),
        ),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="target:0:child:0",
                target_key="เอกสารประกวดราคา",
                status="valid",
                required=True,
                artifact_index=0,
            ),
            DocumentTargetOutcome(
                obligation_key="target:1",
                target_key="ประกาศราคากลาง",
                status="timeout",
                required=True,
                reason="download_timeout",
            ),
        ),
    )
    assert partial_collection.status == "timeout"
    assert partial_collection.is_complete is False
    assert partial_collection.reason == "download_timeout"
    coordinator = CaptureCompletionCoordinator(
        document_repository=doc_repo,
        capture_completion_repository=completion_repo,
        project_repository=project_repo,
        audit_repository=audit_repo,
    )
    result = coordinator.execute_capture(
        tenant_id=TENANT_ID,
        project_id=project.id,
        operation_key="op-partial-1",
        origin="worker",
        downloaded_documents=partial_collection,
        source_status_text="ประกาศเชิญชวน",
        allow_promotion=True,
        require_audit=True,
    )
    assert result.operation.status is CaptureCompletionStatus.FAILED
    assert result.promoted is False
    assert len(doc_repo.list_documents(TENANT_ID, project.id)) == 1

    still_open = project_repo.get_project(tenant_id=TENANT_ID, project_id=project.id)
    assert still_open is not None
    assert still_open.project_state is ProjectState.OPEN_INVITATION


def test_manual_api_ingest_rejects_oversized_base64_before_decode_and_never_promotes(
    tmp_path: Path,
) -> None:
    import base64

    from egp_document_classifier.artifact_validation import DEFAULT_POLICY
    from tests.support.artifact_fixtures import valid_pdf

    database_url = f"sqlite+pysqlite:///{tmp_path / 'c1c-manual-api.sqlite3'}"
    app = create_app(
        artifact_root=tmp_path / "artifacts",
        database_url=database_url,
        auth_required=False,
        bootstrap_schema=True,
    )
    client = TestClient(app)
    project = app.state.project_repository.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="69109052862",
            search_name="โครงการอัปโหลดแมนนวล",
            detail_name="โครงการอัปโหลดแมนนวล",
            project_name="โครงการอัปโหลดแมนนวล",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-05-01",
            budget_amount="1000000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )

    # Pre-decode base64 cap rejects oversized input cleanly with 422
    oversized_b64 = "A" * ((((DEFAULT_POLICY.max_input_bytes + 2) // 3) * 4) + 16)
    oversized_resp = client.post(
        "/v1/documents/ingest",
        json={
            "tenant_id": TENANT_ID,
            "project_id": project.id,
            "file_name": "huge.pdf",
            "content_base64": oversized_b64,
            "source_label": "เอกสารประกวดราคา",
            "source_status_text": "ประกาศเชิญชวน",
        },
    )
    assert oversized_resp.status_code == 422

    # Valid manual API upload stores verified doc + audit without promoting project_state
    valid_resp = client.post(
        "/v1/documents/ingest",
        json={
            "tenant_id": TENANT_ID,
            "project_id": project.id,
            "file_name": "manual-tor.pdf",
            "content_base64": base64.b64encode(valid_pdf("manual api")).decode("ascii"),
            "source_label": "เอกสารประกวดราคา",
            "source_status_text": "ประกาศเชิญชวน",
        },
    )
    assert valid_resp.status_code == 201
    updated = app.state.project_repository.get_project(
        tenant_id=TENANT_ID, project_id=project.id
    )
    assert updated is not None
    assert updated.project_state is ProjectState.OPEN_INVITATION

    # Whitespace-inflated valid PDF exceeding raw cap by 1 char is rejected with 422 before decode
    from unittest.mock import patch

    from egp_api.routes.documents import _MAX_BASE64_REQUEST_CHARS
    from egp_document_classifier.artifact_validation import ArtifactValidationError

    raw_b64 = base64.b64encode(valid_pdf("multiline-base64")).decode("ascii")
    over_cap_valid_pdf = raw_b64 + (
        " " * (_MAX_BASE64_REQUEST_CHARS - len(raw_b64) + 1)
    )
    assert len(over_cap_valid_pdf) == _MAX_BASE64_REQUEST_CHARS + 1
    with patch(
        "egp_domain.document_ingest.base64.b64decode",
        side_effect=AssertionError("b64decode must not run when raw cap is exceeded"),
    ):
        ws_resp = client.post(
            "/v1/documents/ingest",
            json={
                "tenant_id": TENANT_ID,
                "project_id": project.id,
                "file_name": "ws.pdf",
                "content_base64": over_cap_valid_pdf,
                "source_label": "เอกสารประกวดราคา",
                "source_status_text": "ประกาศเชิญชวน",
            },
        )
        assert ws_resp.status_code == 422

        with pytest.raises(ArtifactValidationError, match="input_too_large"):
            app.state.document_ingest_service.ingest_document(
                tenant_id=TENANT_ID,
                project_id=project.id,
                file_name="ws.pdf",
                content_base64=over_cap_valid_pdf,
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
            )

    # Exact-boundary whitespace-padded valid PDF within cap succeeds
    boundary_raw_b64 = base64.b64encode(valid_pdf("boundary-base64")).decode("ascii")
    exact_boundary_b64 = boundary_raw_b64 + (
        " " * (_MAX_BASE64_REQUEST_CHARS - len(boundary_raw_b64))
    )
    assert len(exact_boundary_b64) == _MAX_BASE64_REQUEST_CHARS
    boundary_resp = client.post(
        "/v1/documents/ingest",
        json={
            "tenant_id": TENANT_ID,
            "project_id": project.id,
            "file_name": "boundary-tor.pdf",
            "content_base64": exact_boundary_b64,
            "source_label": "เอกสารประกวดราคา",
            "source_status_text": "ประกาศเชิญชวน",
        },
    )
    assert boundary_resp.status_code == 201

    # Valid line-wrapped base64 within cap succeeds
    wrapped_b64 = "\n".join(raw_b64[i : i + 64] for i in range(0, len(raw_b64), 64))
    wrapped_resp = client.post(
        "/v1/documents/ingest",
        json={
            "tenant_id": TENANT_ID,
            "project_id": project.id,
            "file_name": "wrapped-tor.pdf",
            "content_base64": wrapped_b64,
            "source_label": "เอกสารประกวดราคา",
            "source_status_text": "ประกาศเชิญชวน",
        },
    )
    assert wrapped_resp.status_code == 201


def test_r1_regressions_promoted_state_idempotent_attempts_distinct_batches_export_and_close_check(
    tmp_path: Path,
) -> None:
    import base64
    from io import BytesIO

    from egp_api.services.export_service import ExportService
    from egp_crawler_core.document_collection import (
        CapturedArtifact,
        DocumentCollectionResult,
        DocumentTargetOutcome,
    )
    from egp_db.repositories.document_capture_attempt_repo import (
        SqlDocumentCaptureAttemptRepository,
    )
    from egp_db.repositories.run_repo import SqlRunRepository
    from egp_document_classifier.artifact_validation import validate_artifact
    from egp_shared_types.enums import (
        CaptureCompletionStatus,
        DocumentCaptureAttemptStatus,
    )
    from egp_worker.browser_downloads import ingest_downloaded_documents
    from egp_worker.workflows.close_check import run_close_check_workflow
    from openpyxl import load_workbook
    from sqlalchemy import func, select
    from tests.support.artifact_fixtures import valid_pdf

    database_url = f"sqlite+pysqlite:///{tmp_path / 'c1-r1-regressions.sqlite3'}"
    artifact_root = tmp_path / "artifacts"
    app = create_app(
        artifact_root=artifact_root,
        database_url=database_url,
        auth_required=False,
        bootstrap_schema=True,
    )
    client = TestClient(app)
    project_repo = app.state.project_repository
    completion_repo = app.state.capture_completion_repository
    coordinator = app.state.capture_completion_coordinator
    attempt_repo = SqlDocumentCaptureAttemptRepository(
        database_url=database_url, bootstrap_schema=True
    )
    run_repo = SqlRunRepository(database_url=database_url, bootstrap_schema=True)

    # 1. H3 / MEDIUM-1 + HIGH-4: already-promoted project reports promoted=False and promoted_project_state=None,
    #    and two distinct single-doc batches with run_id=None/operation_key=None do not collide on operation_key.
    p1 = project_repo.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="69109053201",
            search_name="โครงการทดสอบโปรโมตซ้ำ",
            detail_name="โครงการทดสอบโปรโมตซ้ำ",
            project_name="โครงการทดสอบโปรโมตซ้ำ",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-06-15",
            budget_amount="1500000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )

    def _single_collection(
        pdf_bytes: bytes, file_name: str, label: str
    ) -> DocumentCollectionResult:
        validated = validate_artifact(pdf_bytes, file_name=file_name)
        return DocumentCollectionResult(
            (
                CapturedArtifact(
                    file_name=file_name,
                    file_bytes=pdf_bytes,
                    source_label=label,
                    source_status_text="ประกาศเชิญชวน",
                    source_page_text="",
                    project_state=ProjectState.OPEN_INVITATION.value,
                    verified_format=validated.format,
                    sha256=validated.sha256,
                    size_bytes=validated.size_bytes,
                ),
            ),
            target_outcomes=(
                DocumentTargetOutcome(
                    obligation_key="target:0:child:0",
                    target_key=label,
                    status="valid",
                    required=True,
                    artifact_index=0,
                ),
            ),
        )

    sink1: list[object] = []
    ingest_downloaded_documents(
        artifact_root=artifact_root,
        database_url=database_url,
        tenant_id=TENANT_ID,
        project_id=p1.id,
        downloaded_documents=_single_collection(
            valid_pdf("tor-v1"), "tor-v1.pdf", "เอกสารประกวดราคา"
        ),
        allow_promotion=True,
        execution_result_sink=sink1,
    )
    assert sink1[-1].promoted is True
    assert (
        sink1[-1].operation.promoted_project_state == ProjectState.TOR_DOWNLOADED.value
    )

    sink2: list[object] = []
    ingest_downloaded_documents(
        artifact_root=artifact_root,
        database_url=database_url,
        tenant_id=TENANT_ID,
        project_id=p1.id,
        downloaded_documents=_single_collection(
            valid_pdf("tor-v2"), "tor-v2.pdf", "เอกสารประกวดราคา"
        ),
        allow_promotion=True,
        execution_result_sink=sink2,
    )
    assert sink2[-1].operation.id != sink1[-1].operation.id
    assert sink2[-1].promoted is False
    assert sink2[-1].operation.promoted_project_state is None

    manual_resp = client.post(
        "/v1/documents/ingest",
        json={
            "tenant_id": TENANT_ID,
            "project_id": p1.id,
            "file_name": "manual-extra.pdf",
            "content_base64": base64.b64encode(valid_pdf("manual-extra")).decode(
                "ascii"
            ),
            "source_label": "เอกสารอื่นๆ",
            "source_status_text": "ประกาศเชิญชวน",
        },
    )
    assert manual_resp.status_code == 201
    latest_manual_op = completion_repo.get_latest_operation_for_project(
        tenant_id=TENANT_ID, project_id=p1.id, origins=("manual_api",)
    )
    assert latest_manual_op is not None
    assert latest_manual_op.promoted_project_state is None

    # 2. H4 / HIGH-2: record_attempt is idempotent on duplicate (tenant_id, operation_id)
    first_attempt = attempt_repo.record_attempt(
        tenant_id=TENANT_ID,
        project_id=p1.id,
        status=DocumentCaptureAttemptStatus.SUCCEEDED,
        doc_count=1,
        operation_id=sink1[-1].operation.id,
    )
    second_attempt = attempt_repo.record_attempt(
        tenant_id=TENANT_ID,
        project_id=p1.id,
        status=DocumentCaptureAttemptStatus.SUCCEEDED,
        doc_count=1,
        operation_id=sink1[-1].operation.id,
    )
    assert second_attempt.id == first_attempt.id
    from egp_db.repositories.document_capture_attempt_repo import (
        DOCUMENT_CAPTURE_ATTEMPTS_TABLE,
    )

    with attempt_repo._engine.connect() as conn:
        attempt_count = int(
            conn.execute(
                select(func.count())
                .select_from(DOCUMENT_CAPTURE_ATTEMPTS_TABLE)
                .where(
                    DOCUMENT_CAPTURE_ATTEMPTS_TABLE.c.operation_id
                    == sink1[-1].operation.id
                )
            ).scalar_one()
        )
    assert attempt_count == 1

    # 3. M4: ExportService keeps tor_downloaded="No" after failed partial worker capture + manual_api upload
    p2 = project_repo.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="69109053202",
            search_name="โครงการส่งออกไม่ครบ",
            detail_name="โครงการส่งออกไม่ครบ",
            project_name="โครงการส่งออกไม่ครบ",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-06-15",
            budget_amount="1500000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )
    tor_pdf = valid_pdf("partial-export-tor")
    tor_val = validate_artifact(tor_pdf, file_name="tor.pdf")
    partial_collection = DocumentCollectionResult(
        (
            CapturedArtifact(
                file_name="tor.pdf",
                file_bytes=tor_pdf,
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
                source_page_text="",
                project_state=ProjectState.OPEN_INVITATION.value,
                verified_format=tor_val.format,
                sha256=tor_val.sha256,
                size_bytes=tor_val.size_bytes,
            ),
        ),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="target:0:child:0",
                target_key="เอกสารประกวดราคา",
                status="valid",
                required=True,
                artifact_index=0,
            ),
            DocumentTargetOutcome(
                obligation_key="target:1",
                target_key="ประกาศเชิญชวน",
                status="failed",
                required=True,
                reason="download_failed",
            ),
        ),
    )
    partial_exec = coordinator.execute_capture(
        tenant_id=TENANT_ID,
        project_id=p2.id,
        operation_key="op-export-partial-worker",
        origin="worker",
        downloaded_documents=partial_collection,
        allow_promotion=True,
    )
    assert partial_exec.operation.status is CaptureCompletionStatus.FAILED

    manual_other = client.post(
        "/v1/documents/ingest",
        json={
            "tenant_id": TENANT_ID,
            "project_id": p2.id,
            "file_name": "other.pdf",
            "content_base64": base64.b64encode(valid_pdf("other-manual")).decode(
                "ascii"
            ),
            "source_label": "เอกสารอื่นๆ",
            "source_status_text": "ประกาศเชิญชวน",
        },
    )
    assert manual_other.status_code == 201
    export_service = ExportService(
        project_repository=project_repo,
        document_repository=app.state.document_repository,
        capture_completion_repository=completion_repo,
    )
    xlsx_bytes = export_service.export_to_excel(tenant_id=TENANT_ID)
    wb = load_workbook(BytesIO(xlsx_bytes))
    ws = wb.active
    headers = [cell.value for cell in ws[1]]
    pn_idx = headers.index("project_number")
    tor_idx = headers.index("tor_downloaded")
    p2_rows = [
        row
        for row in ws.iter_rows(min_row=2, values_only=True)
        if row[pn_idx] == p2.project_number
    ]
    assert len(p2_rows) == 1
    assert p2_rows[0][tor_idx] == "No"

    # 4. MEDIUM-5: run_close_check_workflow surfaces failed capture + reflects promoted project
    p3 = project_repo.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="69109053203",
            search_name="โครงการปิดงานเอกสารครบ",
            detail_name="โครงการปิดงานเอกสารครบ",
            project_name="โครงการปิดงานเอกสารครบ",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-06-15",
            budget_amount="1500000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )
    close_fail = run_close_check_workflow(
        tenant_id=TENANT_ID,
        observations=[
            {
                "project_id": p3.id,
                "source_status_text": "ประกาศเชิญชวน",
                "downloaded_documents": partial_collection,
            }
        ],
        database_url=database_url,
        run_repository=run_repo,
        project_repository=project_repo,
        artifact_root=artifact_root,
    )
    assert close_fail.run.run.error_count == 1
    assert close_fail.run.tasks[0].status == "failed"

    close_promote = run_close_check_workflow(
        tenant_id=TENANT_ID,
        observations=[
            {
                "project_id": p3.id,
                "source_status_text": "ประกาศเชิญชวน",
                "downloaded_documents": _single_collection(
                    valid_pdf("close-check-final-tor"),
                    "close-tor.pdf",
                    "เอกสารประกวดราคา",
                ),
            }
        ],
        database_url=database_url,
        run_repository=run_repo,
        project_repository=project_repo,
        artifact_root=artifact_root,
    )
    assert close_promote.run.run.error_count == 0
    assert len(close_promote.updated_projects) == 1
    assert (
        close_promote.updated_projects[0].project_state is ProjectState.TOR_DOWNLOADED
    )


def test_r3_canonical_fingerprint_distinctions_invalid_only_close_check_and_index_ordering(
    tmp_path: Path,
) -> None:
    import hashlib

    from egp_crawler_core.document_collection import (
        CapturedArtifact,
        DocumentCollectionResult,
        DocumentTargetOutcome,
    )
    from egp_db.repositories.capture_completion_repo import (
        CAPTURE_COMPLETION_OPERATIONS_TABLE,
        CaptureCompletionConflictError,
        create_capture_completion_repository,
    )
    from egp_db.repositories.document_repo import create_document_repository
    from egp_db.repositories.project_repo import (
        SqlProjectRepository,
        build_project_upsert_record,
    )
    from egp_db.repositories.run_repo import SqlRunRepository
    from egp_shared_types.enums import CaptureCompletionStatus
    from egp_worker.workflows.close_check import run_close_check_workflow
    from egp_worker.workflows.document_ingest import execute_captured_documents
    from sqlalchemy.dialects import postgresql, sqlite
    from sqlalchemy.schema import CreateIndex
    from tests.support.artifact_fixtures import valid_pdf

    database_url = f"sqlite+pysqlite:///{tmp_path / 'c1-r3-binding.sqlite3'}"
    artifact_root = tmp_path / "artifacts"
    project_repo = SqlProjectRepository(
        database_url=database_url, bootstrap_schema=True
    )
    run_repo = SqlRunRepository(database_url=database_url, bootstrap_schema=True)
    create_document_repository(
        database_url=database_url,
        artifact_root=artifact_root,
        bootstrap_schema=True,
    )
    completion_repo = create_capture_completion_repository(
        database_url=database_url, bootstrap_schema=True
    )

    project = project_repo.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="69109053501",
            search_name="โครงการทดสอบ Fingerprint",
            detail_name="โครงการทดสอบ Fingerprint",
            project_name="โครงการทดสอบ Fingerprint",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-06-15",
            budget_amount="1500000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )

    def _artifact(
        name: str, label: str, text_val: str, *, status_text: str = "ประกาศเชิญชวน"
    ) -> CapturedArtifact:
        data = valid_pdf(text_val)
        return CapturedArtifact(
            file_name=name,
            file_bytes=data,
            source_label=label,
            source_status_text=status_text,
            source_page_text="",
            project_state=None,
            sha256=hashlib.sha256(data).hexdigest(),
            size_bytes=len(data),
            verified_format="pdf",
        )

    art_a = _artifact("a.pdf", "เอกสารประกวดราคา", "fp-a")
    art_b = _artifact("b.pdf", "ประกาศเชิญชวน", "fp-b")

    # 1a. Target-only change produces distinct operation_key and no manifest conflict
    col_tor = DocumentCollectionResult(
        artifacts=(art_a,),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="ob:1",
                target_key="TOR",
                status="valid",
                required=True,
                artifact_index=0,
            ),
        ),
    )
    col_inv = DocumentCollectionResult(
        artifacts=(art_a,),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="ob:1",
                target_key="invitation",
                status="valid",
                required=True,
                artifact_index=0,
            ),
        ),
    )

    # 1b. required-flag change produces distinct operation_key and no manifest conflict
    col_req_both = DocumentCollectionResult(
        artifacts=(art_a, art_b),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="ob:1",
                target_key="TOR",
                status="valid",
                required=True,
                artifact_index=0,
            ),
            DocumentTargetOutcome(
                obligation_key="ob:2",
                target_key="invitation",
                status="valid",
                required=True,
                artifact_index=1,
            ),
        ),
    )
    col_req_opt = DocumentCollectionResult(
        artifacts=(art_a, art_b),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="ob:1",
                target_key="TOR",
                status="valid",
                required=True,
                artifact_index=0,
            ),
            DocumentTargetOutcome(
                obligation_key="ob:2",
                target_key="invitation",
                status="valid",
                required=False,
                artifact_index=1,
            ),
        ),
    )

    # 1c. Remapped artifact_index produces distinct operation_key and no manifest conflict
    col_map_2 = DocumentCollectionResult(
        artifacts=(art_a, art_b),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="ob:1",
                target_key="TOR",
                status="valid",
                required=True,
                artifact_index=1,
            ),
            DocumentTargetOutcome(
                obligation_key="ob:2",
                target_key="invitation",
                status="valid",
                required=True,
                artifact_index=0,
            ),
        ),
    )

    # 1d. Reordered raw artifacts preserve positional identity (item:0 vs item:1)
    raw_a = {
        "file_name": "a.pdf",
        "file_bytes": art_a.file_bytes,
        "source_label": "เอกสารประกวดราคา",
    }
    raw_b = {
        "file_name": "b.pdf",
        "file_bytes": art_b.file_bytes,
        "source_label": "ประกาศเชิญชวน",
    }

    # Execute all distinct variants against the same project without manifest conflict
    seen_op_ids: set[str] = set()
    seen_op_keys: set[str] = set()
    for batch in (
        col_tor,
        col_inv,
        col_req_both,
        col_req_opt,
        col_map_2,
        [raw_a, raw_b],
        [raw_b, raw_a],
    ):
        res = execute_captured_documents(
            artifact_root=artifact_root,
            database_url=database_url,
            tenant_id=TENANT_ID,
            project_id=project.id,
            downloaded_documents=batch,
            source_status_text="ประกาศเชิญชวน",
            allow_promotion=False,
        )
        assert res.operation.status is CaptureCompletionStatus.COMPLETED
        seen_op_ids.add(res.operation.id)
        seen_op_keys.add(res.operation.operation_key)
    assert len(seen_op_ids) == 7
    assert len(seen_op_keys) == 7

    # 1e. R2-H5 residual (R4): Identical raw, outcome-less typed, and target-outcome batches
    #     with different fallback classification context (source_status_text, source_page_text,
    #     or project_state) produce distinct operation keys and never raise manifest conflicts,
    #     while identical effective obligations replay idempotently.
    ctx_art = _artifact("tor.pdf", "เอกสารประกวดราคา", "fp-ctx", status_text="")
    ctx_typed_outcomes = DocumentCollectionResult(
        artifacts=(ctx_art,),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="ob:ctx",
                target_key="TOR",
                status="valid",
                required=True,
                artifact_index=0,
            ),
        ),
    )
    ctx_typed_plain = DocumentCollectionResult(artifacts=(ctx_art,), target_outcomes=())
    ctx_raw = [
        {
            "file_name": "tor.pdf",
            "file_bytes": ctx_art.file_bytes,
            "source_label": "เอกสารประกวดราคา",
        }
    ]
    for variant_batch in (ctx_typed_outcomes, ctx_typed_plain, ctx_raw):
        inv_res = execute_captured_documents(
            artifact_root=artifact_root,
            database_url=database_url,
            tenant_id=TENANT_ID,
            project_id=project.id,
            downloaded_documents=variant_batch,
            source_status_text="ประกาศเชิญชวน",
            allow_promotion=False,
        )
        draft_status_res = execute_captured_documents(
            artifact_root=artifact_root,
            database_url=database_url,
            tenant_id=TENANT_ID,
            project_id=project.id,
            downloaded_documents=variant_batch,
            source_status_text="draft tor",
            allow_promotion=False,
        )
        draft_page_res = execute_captured_documents(
            artifact_root=artifact_root,
            database_url=database_url,
            tenant_id=TENANT_ID,
            project_id=project.id,
            downloaded_documents=variant_batch,
            source_status_text="",
            source_page_text="ร่างขอบเขตของงาน (ร่าง TOR) ประชาพิจารณ์",
            allow_promotion=False,
        )
        draft_state_res = execute_captured_documents(
            artifact_root=artifact_root,
            database_url=database_url,
            tenant_id=TENANT_ID,
            project_id=project.id,
            downloaded_documents=variant_batch,
            source_status_text="",
            project_state=ProjectState.OPEN_PUBLIC_HEARING.value,
            allow_promotion=False,
        )
        assert inv_res.operation.status is CaptureCompletionStatus.COMPLETED
        assert draft_status_res.operation.status is CaptureCompletionStatus.COMPLETED
        assert draft_page_res.operation.status is CaptureCompletionStatus.COMPLETED
        assert draft_state_res.operation.status is CaptureCompletionStatus.COMPLETED
        assert (
            inv_res.operation.operation_key != draft_status_res.operation.operation_key
        )
        assert inv_res.operation.operation_key != draft_page_res.operation.operation_key
        assert (
            inv_res.operation.operation_key != draft_state_res.operation.operation_key
        )

        # Unchanged effective classification context replays idempotently (even via project fallback)
        replay_res = execute_captured_documents(
            artifact_root=artifact_root,
            database_url=database_url,
            tenant_id=TENANT_ID,
            project_id=project.id,
            downloaded_documents=variant_batch,
            source_status_text="",
            allow_promotion=False,
        )
        assert replay_res.replayed is True
        assert replay_res.operation.id == inv_res.operation.id
        assert replay_res.operation.operation_key == inv_res.operation.operation_key

    # Explicit operation_key conflict semantics remain intact
    execute_captured_documents(
        artifact_root=artifact_root,
        database_url=database_url,
        tenant_id=TENANT_ID,
        project_id=project.id,
        operation_key="explicit-conflict-check",
        downloaded_documents=ctx_typed_outcomes,
        source_status_text="ประกาศเชิญชวน",
        allow_promotion=False,
    )
    with pytest.raises(
        CaptureCompletionConflictError, match="capture_operation_manifest_conflict"
    ):
        execute_captured_documents(
            artifact_root=artifact_root,
            database_url=database_url,
            tenant_id=TENANT_ID,
            project_id=project.id,
            operation_key="explicit-conflict-check",
            downloaded_documents=ctx_typed_outcomes,
            source_status_text="draft tor",
            allow_promotion=False,
        )

    # 2. R2-M1 (close_check): Invalid-only collection with empty target_outcomes enters
    #    CaptureCompletionCoordinator, persists FAILED operation, and marks task failed.
    p_invalid = project_repo.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="69109053502",
            search_name="โครงการปิดงานไฟล์เสีย",
            detail_name="โครงการปิดงานไฟล์เสีย",
            project_name="โครงการปิดงานไฟล์เสีย",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-06-15",
            budget_amount="1500000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )
    invalid_only = DocumentCollectionResult(
        artifacts=({"file_name": "broken.pdf", "file_bytes": b"corrupt-bytes"},),
        target_outcomes=(),
    )
    assert invalid_only.status == "failed"
    assert invalid_only.target_outcomes == ()
    close_invalid = run_close_check_workflow(
        tenant_id=TENANT_ID,
        observations=[
            {
                "project_id": p_invalid.id,
                "source_status_text": "ประกาศเชิญชวน",
                "downloaded_documents": invalid_only,
            }
        ],
        database_url=database_url,
        run_repository=run_repo,
        project_repository=project_repo,
        artifact_root=artifact_root,
    )
    assert close_invalid.run.run.error_count == 1
    assert close_invalid.run.tasks[0].status == "failed"
    latest_close_op = completion_repo.get_latest_operation_for_project(
        tenant_id=TENANT_ID, project_id=p_invalid.id
    )
    assert latest_close_op is not None
    assert latest_close_op.status is CaptureCompletionStatus.FAILED
    assert latest_close_op.failure_reason == "malformed_pdf"
    refreshed_invalid = project_repo.get_project(
        tenant_id=TENANT_ID, project_id=p_invalid.id
    )
    assert refreshed_invalid is not None
    assert refreshed_invalid.project_state is ProjectState.OPEN_INVITATION

    # 3. R2-L1: SQLAlchemy idx_capture_completion_ops_tenant_project compiles created_at DESC
    target_idx = next(
        idx
        for idx in CAPTURE_COMPLETION_OPERATIONS_TABLE.indexes
        if idx.name == "idx_capture_completion_ops_tenant_project"
    )
    pg_ddl = str(CreateIndex(target_idx).compile(dialect=postgresql.dialect()))
    sqlite_ddl = str(CreateIndex(target_idx).compile(dialect=sqlite.dialect()))
    assert "created_at DESC" in pg_ddl
    assert "created_at DESC" in sqlite_ddl
