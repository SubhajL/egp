"""Behavioral RED/GREEN acceptance tests for C1-A validated capture and target accounting."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from egp_db.repositories.document_repo import create_document_repository
from egp_document_classifier.artifact_validation import ArtifactValidationError
from egp_shared_types.enums import ArtifactBucket, ProjectState
from egp_worker import browser_discovery as discovery
from egp_worker import browser_downloads as downloads
from tests.support.artifact_fixtures import (
    corrupt_zip_crc,
    html_error_bytes,
    valid_pdf,
    valid_zip,
)

TENANT_ID = "11111111-1111-4111-8111-111111111111"
PROJECT_ID = "22222222-2222-4222-8222-222222222222"


class _FakeDownload:
    def __init__(self, path: Path, suggested_filename: str) -> None:
        self._path = path
        self.suggested_filename = suggested_filename

    def path(self) -> str:
        return str(self._path)


def test_native_download_rejects_empty_and_disguised_html_bytes(tmp_path: Path) -> None:
    empty_file = tmp_path / "empty.pdf"
    empty_file.write_bytes(b"")
    with pytest.raises(ArtifactValidationError) as exc_info:
        downloads._download_to_document(
            _FakeDownload(empty_file, "tor.pdf"),
            source_label="เอกสารประกวดราคา",
        )
    assert exc_info.value.reason == "empty"

    html_file = tmp_path / "error.pdf"
    html_file.write_bytes(html_error_bytes())
    with pytest.raises(ArtifactValidationError) as html_exc:
        downloads._download_to_document(
            _FakeDownload(html_file, "tor.pdf"),
            source_label="เอกสารประกวดราคา",
        )
    assert html_exc.value.reason in {"error_payload", "malformed_pdf"}


def test_mixed_valid_and_empty_children_of_one_target_cannot_report_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(downloads, "DOCS_TO_DOWNLOAD", ["เอกสารประกวดราคา"])
    monkeypatch.setattr(downloads, "dismiss_modal", lambda page: None)
    monkeypatch.setattr(downloads, "_ensure_project_detail_page", lambda *a, **kw: None)
    monkeypatch.setattr(
        downloads, "_collect_detail_page_link_documents", lambda *a, **kw: []
    )
    monkeypatch.setattr(
        downloads,
        "_download_one_document",
        lambda *a, **kw: [
            {
                "file_name": "ok.zip",
                "file_bytes": valid_zip(b"ok"),
                "source_label": "เอกสารประกวดราคา",
            },
            {
                "file_name": "empty.zip",
                "file_bytes": b"",
                "source_label": "เอกสารประกวดราคา",
            },
        ],
    )

    result = downloads.collect_downloaded_documents(
        SimpleNamespace(url="https://fixture.invalid/project")
    )
    assert len(result) == 1
    assert getattr(result, "status", None) == "failed"
    assert discovery._resolve_document_collection_outcome(result)[0] == "failed"


def test_forged_validated_flag_on_raw_list_cannot_bypass_collection_outcome() -> None:
    raw = [
        {
            "file_name": "fake.zip",
            "file_bytes": corrupt_zip_crc(),
            "source_label": "เอกสารประกวดราคา",
            "validated": True,
        }
    ]
    status, reason = discovery._resolve_document_collection_outcome(raw)
    assert status == "failed"
    assert reason == "crc_mismatch"


def test_canonical_store_document_rejects_invalid_bytes_without_writing_blob_or_row(
    tmp_path: Path,
) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'c1-store.sqlite3'}"
    artifact_root = tmp_path / "artifacts"
    repo = create_document_repository(
        database_url=database_url,
        artifact_root=artifact_root,
        bootstrap_schema=True,
    )

    with pytest.raises(ArtifactValidationError):
        repo.store_document(
            tenant_id=TENANT_ID,
            project_id=PROJECT_ID,
            file_name="tor.pdf",
            file_bytes=b"not-a-real-pdf",
            source_label="เอกสารประกวดราคา",
            source_status_text="ประกาศเชิญชวน",
        )

    assert repo.list_documents(TENANT_ID, PROJECT_ID) == []
    assert not artifact_root.exists() or list(artifact_root.rglob("*")) == []


def test_browser_discovery_label_cannot_promote_project_state_to_tor_downloaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(discovery, "navigate_to_project_by_row", lambda *a, **kw: True)
    monkeypatch.setattr(discovery, "_logged_sleep", lambda *a, **kw: None)
    monkeypatch.setattr(
        discovery,
        "extract_project_info",
        lambda *a, **kw: {
            "project_name": "โครงการทดสอบ",
            "organization": "กรมตัวอย่าง",
            "project_number": "69109052856",
            "proposal_submission_date": "10/04/2569",
            "budget": "1,000,000.00",
        },
    )
    monkeypatch.setattr(
        discovery,
        "classify_detail_page",
        lambda *a, **kw: discovery.ProjectDetailReason.VALID,
    )
    monkeypatch.setattr(
        discovery,
        "_build_source_page_text",
        lambda *a, **kw: "เอกสารประกวดราคา",
    )
    monkeypatch.setattr(
        discovery,
        "collect_downloaded_documents",
        lambda *a, **kw: [
            {
                "file_name": "tor.pdf",
                "file_bytes": valid_pdf("final tor"),
                "source_label": "เอกสารประกวดราคา",
            }
        ],
    )

    payload = discovery.open_and_extract_project(
        page=SimpleNamespace(url="https://fixture.invalid/detail"),
        row_index=0,
        keyword="ทดสอบ",
        include_documents=True,
        source_status_text="หนังสือเชิญชวน/ประกาศเชิญชวน",
    )
    assert payload is not None
    assert payload["artifact_bucket"] == ArtifactBucket.FINAL_TOR_DOWNLOADED.value
    assert payload["project_state"] != ProjectState.TOR_DOWNLOADED.value
    assert payload["project_state"] == ProjectState.OPEN_INVITATION.value


def test_document_collection_result_is_immutable_and_counts_distinct_digests() -> None:
    from egp_crawler_core.document_collection import (
        CapturedArtifact,
        DocumentCollectionResult,
        DocumentTargetOutcome,
    )
    from egp_document_classifier.artifact_validation import validate_artifact

    pdf = valid_pdf("distinct-doc")
    validated = validate_artifact(pdf, file_name="tor.pdf")
    artifact = CapturedArtifact(
        file_name="tor.pdf",
        file_bytes=pdf,
        source_label="เอกสารประกวดราคา",
        source_status_text="ประกาศเชิญชวน",
        source_page_text="",
        project_state="open_invitation",
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        verified_format=validated.format,
    )
    result = DocumentCollectionResult(
        artifacts=(artifact, artifact),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="target:0:child:0",
                target_key="เอกสารประกวดราคา",
                status="valid",
                required=True,
                artifact_index=0,
            ),
            DocumentTargetOutcome(
                obligation_key="target:1:child:0",
                target_key="เอกสารประกวดราคา",
                status="valid",
                required=True,
                artifact_index=1,
            ),
        ),
    )

    assert result.status == "succeeded"
    assert result.is_complete is True
    assert len({a.sha256 for a in result.artifacts}) == 1
    assert isinstance(result.artifacts, tuple)
    assert isinstance(result.target_outcomes, tuple)
    with pytest.raises((AttributeError, TypeError)):
        result.status = "failed"  # type: ignore[misc]


def test_corrupt_zip_and_unsupported_extension_rejected_at_download_boundary(
    tmp_path: Path,
) -> None:
    bad_zip = tmp_path / "corrupt.zip"
    bad_zip.write_bytes(corrupt_zip_crc())
    with pytest.raises(ArtifactValidationError) as zip_exc:
        downloads._download_to_document(
            _FakeDownload(bad_zip, "corrupt.zip"),
            source_label="เอกสารประกวดราคา",
        )
    assert zip_exc.value.reason == "crc_mismatch"

    exe_file = tmp_path / "payload.exe"
    exe_file.write_bytes(b"MZ\x90\x00not-allowed")
    with pytest.raises(ArtifactValidationError) as exe_exc:
        downloads._download_to_document(
            _FakeDownload(exe_file, "payload.exe"),
            source_label="เอกสารประกวดราคา",
        )
    assert exe_exc.value.reason == "unsupported_format"


def test_partial_batch_keeps_project_eligible_for_backfill_and_ignores_unverified_bucket(
    tmp_path: Path,
) -> None:
    from sqlalchemy import text

    from egp_db.repositories.document_capture_attempt_repo import (
        SqlDocumentCaptureAttemptRepository,
    )
    from egp_db.repositories.project_repo import (
        SqlProjectRepository,
        build_project_upsert_record,
    )
    from egp_shared_types.enums import (
        DocumentCaptureAttemptStatus,
        ProcurementType,
    )

    database_url = f"sqlite+pysqlite:///{tmp_path / 'c1a-backfill.sqlite3'}"
    project_repo = SqlProjectRepository(
        database_url=database_url, bootstrap_schema=True
    )
    doc_repo = create_document_repository(
        database_url=database_url,
        artifact_root=tmp_path / "artifacts",
        bootstrap_schema=True,
    )
    attempt_repo = SqlDocumentCaptureAttemptRepository(
        database_url=database_url, bootstrap_schema=True
    )
    project = project_repo.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="69109052899",
            search_name="โครงการทดสอบบางส่วน",
            detail_name="โครงการทดสอบบางส่วน",
            project_name="โครงการทดสอบบางส่วน",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-05-01",
            budget_amount="1000000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )

    stored = doc_repo.store_document(
        tenant_id=TENANT_ID,
        project_id=project.id,
        file_name="tor.pdf",
        file_bytes=valid_pdf("valid-but-incomplete-batch"),
        source_label="เอกสารประกวดราคา",
        source_status_text="ประกาศเชิญชวน",
    )
    attempt_repo.record_attempt(
        tenant_id=TENANT_ID,
        project_id=project.id,
        status=DocumentCaptureAttemptStatus.FAILED,
        reason="target_timeout:ประกาศราคากลาง",
        doc_count=1,
    )

    latest = attempt_repo.get_latest_attempt_for_project(
        tenant_id=TENANT_ID, project_id=project.id
    )
    assert latest is not None
    assert latest.status is DocumentCaptureAttemptStatus.FAILED
    assert latest.doc_count == 1

    # Unverified/quarantined document must not count toward artifact bucket
    assert (
        doc_repo.get_artifact_bucket(TENANT_ID, project.id)
        is ArtifactBucket.FINAL_TOR_DOWNLOADED
    )
    with doc_repo._engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE documents SET artifact_verification_status = 'quarantined' WHERE id = :id"
            ),
            {"id": stored.document.id},
        )
    assert (
        doc_repo.get_artifact_bucket(TENANT_ID, project.id)
        is ArtifactBucket.NO_ARTIFACT_EVIDENCE
    )


def test_document_target_outcome_rejects_required_absent() -> None:
    from egp_crawler_core.document_collection import DocumentTargetOutcome

    with pytest.raises(ValueError, match="invalid_document_collection_outcome"):
        DocumentTargetOutcome(
            obligation_key="target:0",
            target_key="เอกสารประกวดราคา",
            status="absent",
            required=True,
        )


def test_workflows_do_not_fail_capture_operations_on_no_documents_and_preserve_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from egp_crawler_core.document_collection import (
        DocumentCollectionResult,
        DocumentTargetOutcome,
    )
    from egp_db.repositories.capture_completion_repo import (
        CAPTURE_COMPLETION_OPERATIONS_TABLE,
        SqlCaptureCompletionRepository,
    )
    from egp_db.repositories.document_capture_attempt_repo import (
        SqlDocumentCaptureAttemptRepository,
    )
    from egp_db.repositories.project_repo import (
        SqlProjectRepository,
        build_project_upsert_record,
    )
    from egp_db.repositories.run_repo import SqlRunRepository
    from egp_shared_types.enums import (
        DocumentCaptureAttemptStatus,
        ProcurementType,
        ProjectState,
    )
    from egp_worker.workflows import discover as discover_workflow
    from egp_worker.workflows.close_check import run_close_check_workflow
    from egp_worker.workflows.discover import run_discover_workflow
    from sqlalchemy import func, select

    monkeypatch.setattr(
        discover_workflow, "_authorize_discovery_request", lambda **_kw: None
    )

    database_url = f"sqlite+pysqlite:///{tmp_path / 'c1-nodocs-timeout.sqlite3'}"
    project_repo = SqlProjectRepository(
        database_url=database_url, bootstrap_schema=True
    )
    run_repo = SqlRunRepository(database_url=database_url, bootstrap_schema=True)
    attempt_repo = SqlDocumentCaptureAttemptRepository(
        database_url=database_url, bootstrap_schema=True
    )
    completion_repo = SqlCaptureCompletionRepository(
        database_url=database_url, bootstrap_schema=True
    )

    absent_collection = DocumentCollectionResult(
        (),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="target:0",
                target_key="ประกาศเชิญชวน",
                status="absent",
                required=False,
            ),
        ),
    )
    assert absent_collection.status == "no_documents"

    discover_result = run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="ระบบเครือข่าย",
        trigger_type="backfill",
        discovered_projects=[
            {
                "project_number": "69109053101",
                "search_name": "โครงการไม่มีเอกสาร",
                "detail_name": "โครงการไม่มีเอกสาร",
                "project_name": "โครงการไม่มีเอกสาร",
                "organization_name": "กรมตัวอย่าง",
                "proposal_submission_date": "2026-06-15",
                "budget_amount": "1000000.00",
                "procurement_type": ProcurementType.SERVICES.value,
                "project_state": ProjectState.OPEN_INVITATION.value,
                "source_status_text": "ประกาศเชิญชวน",
                "downloaded_documents": absent_collection,
                "document_collection_status": absent_collection.status,
            }
        ],
        database_url=database_url,
        run_repository=run_repo,
        project_repository=project_repo,
        artifact_root=tmp_path / "artifacts",
    )
    assert len(discover_result.projects) == 1
    project_id = discover_result.projects[0].id

    with completion_repo._engine.connect() as conn:
        op_count = int(
            conn.execute(
                select(func.count()).select_from(CAPTURE_COMPLETION_OPERATIONS_TABLE)
            ).scalar_one()
        )
    assert op_count == 0

    latest_attempt = attempt_repo.get_latest_attempt_for_project(
        tenant_id=TENANT_ID, project_id=project_id
    )
    assert latest_attempt is not None
    assert latest_attempt.status is DocumentCaptureAttemptStatus.NO_DOCUMENTS

    close_result = run_close_check_workflow(
        tenant_id=TENANT_ID,
        observations=[
            {
                "project_id": project_id,
                "source_status_text": "ประกาศเชิญชวน",
                "downloaded_documents": absent_collection,
            }
        ],
        database_url=database_url,
        run_repository=run_repo,
        project_repository=project_repo,
        artifact_root=tmp_path / "artifacts",
    )
    assert close_result.run.run.error_count == 0
    with completion_repo._engine.connect() as conn:
        op_count_after_close = int(
            conn.execute(
                select(func.count()).select_from(CAPTURE_COMPLETION_OPERATIONS_TABLE)
            ).scalar_one()
        )
    assert op_count_after_close == 0

    timeout_collection = DocumentCollectionResult(
        (),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="target:0",
                target_key="ประกาศเชิญชวน",
                status="timeout",
                required=True,
                reason="download_timeout",
            ),
        ),
    )
    assert timeout_collection.status == "timeout"

    timeout_project = project_repo.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="69109053102",
            search_name="โครงการหมดเวลา",
            detail_name="โครงการหมดเวลา",
            project_name="โครงการหมดเวลา",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-06-15",
            budget_amount="1000000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )
    run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="ระบบเครือข่าย",
        trigger_type="backfill",
        discovered_projects=[
            {
                "project_number": timeout_project.project_number,
                "search_name": timeout_project.project_name,
                "detail_name": timeout_project.project_name,
                "project_name": timeout_project.project_name,
                "organization_name": timeout_project.organization_name,
                "proposal_submission_date": "2026-06-15",
                "budget_amount": "1000000.00",
                "procurement_type": ProcurementType.SERVICES.value,
                "project_state": ProjectState.OPEN_INVITATION.value,
                "source_status_text": "ประกาศเชิญชวน",
                "downloaded_documents": timeout_collection,
            }
        ],
        database_url=database_url,
        run_repository=run_repo,
        project_repository=project_repo,
        artifact_root=tmp_path / "artifacts",
    )
    timeout_attempt = attempt_repo.get_latest_attempt_for_project(
        tenant_id=TENANT_ID, project_id=timeout_project.id
    )
    assert timeout_attempt is not None
    assert timeout_attempt.status is DocumentCaptureAttemptStatus.TIMEOUT
    assert timeout_attempt.reason == "timeout"


def test_non_native_download_paths_preserve_validation_errors_child_failures_and_office_extensions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from egp_document_classifier.artifact_validation import (
        DEFAULT_POLICY,
        ArtifactValidationError,
        validate_artifact,
    )
    from egp_worker import browser_downloads as downloads
    from tests.support.artifact_fixtures import valid_docx, valid_pdf, valid_zip

    # 1. _save_via_request preserves .docx, preserves mismatched .pdf for validation, and caps oversized
    class _FakeResponse:
        def __init__(self, body: bytes, headers: dict[str, str]) -> None:
            self.ok = True
            self._body = body
            self.headers = headers

        def body(self) -> bytes:
            return self._body

    class _FakePage:
        url = "https://process3.gprocurement.go.th/egp2procmainWeb/jsp/viewer.jsp"

    docx_bytes = valid_docx()
    monkeypatch.setattr(
        downloads,
        "_infer_document_url_from_page",
        lambda _p: "https://process3.gprocurement.go.th/file",
    )
    monkeypatch.setattr(
        downloads,
        "_rate_limited_request_get",
        lambda _p, _u, timeout=0: _FakeResponse(
            docx_bytes,
            {
                "content-type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "content-disposition": 'attachment; filename="spec.docx"',
            },
        ),
    )
    saved_docx = downloads._save_via_request(_FakePage(), "เอกสารประกวดราคา")
    assert saved_docx is not None
    assert saved_docx["file_name"] == "spec.docx"
    validated_docx = validate_artifact(
        saved_docx["file_bytes"], file_name=saved_docx["file_name"]
    )
    assert validated_docx.format == "docx"

    zip_bytes = valid_zip()
    monkeypatch.setattr(
        downloads,
        "_rate_limited_request_get",
        lambda _p, _u, timeout=0: _FakeResponse(
            zip_bytes,
            {
                "content-type": "application/pdf",
                "content-disposition": 'attachment; filename="spoof.pdf"',
            },
        ),
    )
    spoof_doc = downloads._save_via_request(_FakePage(), "เอกสารประกวดราคา")
    assert spoof_doc is not None
    assert spoof_doc["file_name"] == "spoof.pdf"
    with pytest.raises(ArtifactValidationError, match="extension_mismatch"):
        validate_artifact(spoof_doc["file_bytes"], file_name=spoof_doc["file_name"])

    monkeypatch.setattr(
        downloads,
        "_rate_limited_request_get",
        lambda _p, _u, timeout=0: _FakeResponse(
            b"x",
            {"content-length": str(DEFAULT_POLICY.max_input_bytes + 1)},
        ),
    )
    assert downloads._save_via_request(_FakePage(), "เอกสารประกวดราคา") is None

    # 2. _handle_direct_or_page_download rejects empty native downloads as invalid (never silent success)
    class _FakeImmediateDownload:
        suggested_filename = "bad.pdf"
        url = "https://process3.gprocurement.go.th/download/bad.pdf"

    class _FakeContext:
        def __init__(self) -> None:
            self.pages: list[object] = []

        def on(self, _event: str, _handler) -> None:
            return None

        def remove_listener(self, _event: str, _handler) -> None:
            return None

    class _DirectPage:
        def __init__(self) -> None:
            self.url = "https://process3.gprocurement.go.th/detail"
            self.context = _FakeContext()
            self._listeners: dict[str, list[object]] = {}

        def on(self, event: str, handler) -> None:
            self._listeners.setdefault(event, []).append(handler)

        def remove_listener(self, event: str, handler) -> None:
            handlers = self._listeners.get(event) or []
            if handler in handlers:
                handlers.remove(handler)

        def emit(self, event: str, payload: object) -> None:
            for handler in list(self._listeners.get(event) or []):
                handler(payload)

        def query_selector_all(self, _selector: str):
            return []

        def evaluate(self, _script: str, *_args):
            self.emit("download", _FakeImmediateDownload())
            return None

    monkeypatch.setattr(downloads, "dismiss_modal", lambda _p: None)
    monkeypatch.setattr(downloads, "clear_site_error_toast", lambda _p: None)
    monkeypatch.setattr(downloads, "_sleep", lambda _s: None)
    monkeypatch.setattr(downloads, "_extract_click_metadata", lambda _b: {})
    monkeypatch.setattr(
        downloads,
        "_download_to_document",
        lambda *_a, **_kw: (_ for _ in ()).throw(ArtifactValidationError("empty")),
    )
    direct_page = _DirectPage()
    direct_result = downloads._handle_direct_or_page_download(
        direct_page, object(), "เอกสารประกวดราคา"
    )
    assert direct_result == []
    assert getattr(direct_result, "outcome_status", None) == "invalid"
    assert getattr(direct_result, "outcome_reason", None) == "attempts_exhausted"

    # 3. Mixed 2-link detail-page fallback (1 valid, 1 failed) produces incomplete DocumentCollectionResult
    monkeypatch.setattr(
        downloads,
        "_download_one_document",
        lambda *_a, **_kw: downloads._TargetDownloadResult([], target_present=False),
    )
    monkeypatch.setattr(
        downloads, "_ensure_project_detail_page", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        downloads,
        "_iter_detail_page_fallback_candidates",
        lambda _p: [("link-ok", "btn-1"), ("link-bad", "btn-2")],
    )
    pdf_bytes = valid_pdf("fallback-valid")

    def _fake_fallback_direct(_p, btn, label, document_context=None):
        if btn == "btn-1":
            return [
                {"file_name": "ok.pdf", "file_bytes": pdf_bytes, "source_label": label}
            ]
        raise ArtifactValidationError("corrupt_pdf")

    monkeypatch.setattr(
        downloads, "_handle_direct_or_page_download", _fake_fallback_direct
    )
    fallback_result = downloads.collect_downloaded_documents(_DirectPage())
    assert len(fallback_result) == 1
    assert fallback_result.is_complete is False
    assert fallback_result.status == "failed"

    # 4. Mixed 2-row subpage download (row 1 valid immediate download, row 2 empty content page)
    #    records child_failures instead of reporting clean success
    class _FakeCell:
        def __init__(self, text_value: str, button: object | None = None) -> None:
            self._text = text_value
            self._button = button

        def inner_text(self) -> str:
            return self._text

        def query_selector(self, _selector: str):
            return self._button

    class _FakeRow:
        def __init__(self, label: str, button: object) -> None:
            self._cells = [_FakeCell(label), _FakeCell("download", button)]

        def query_selector_all(self, _selector: str):
            return self._cells

        def query_selector(self, _selector: str):
            return None

    class _SubpagePage:
        def __init__(self) -> None:
            self.url = "https://process3.gprocurement.go.th/subpage"
            self.context = _FakeContext()
            self._listeners: dict[str, list[object]] = {}
            self._rows = [
                _FakeRow("เอกสารประกวดราคา 1", "btn-row-1"),
                _FakeRow("เอกสารประกวดราคา 2", "btn-row-2"),
            ]

        def on(self, event: str, handler) -> None:
            self._listeners.setdefault(event, []).append(handler)

        def remove_listener(self, event: str, handler) -> None:
            handlers = self._listeners.get(event) or []
            if handler in handlers:
                handlers.remove(handler)

        def emit(self, event: str, payload: object) -> None:
            for handler in list(self._listeners.get(event) or []):
                handler(payload)

        def wait_for_selector(self, *_a, **_kw):
            return None

        def query_selector_all(self, selector: str):
            return self._rows if "tr" in selector else []

        def evaluate(self, _script: str, btn: object = None):
            if btn == "btn-row-1":
                self.emit("download", _FakeImmediateDownload())
            elif btn == "btn-row-2":
                self.url = "https://process3.gprocurement.go.th/error-content-page"
            return None

    subpage = _SubpagePage()
    monkeypatch.setattr(downloads, "_find_modal_with_downloads", lambda _p: None)
    monkeypatch.setattr(downloads, "_click_back_or_exit", lambda _p: None)
    monkeypatch.setattr(downloads, "_looks_like_modal_open_action", lambda _m: False)
    monkeypatch.setattr(
        downloads,
        "_download_to_document",
        lambda _dl, source_label="", file_name="doc.pdf", document_context=None, **_kw: {
            "file_name": file_name,
            "file_bytes": pdf_bytes,
            "source_label": source_label,
        },
    )
    monkeypatch.setattr(downloads, "_save_from_content_page", lambda *_a, **_kw: [])
    subpage_result = downloads._download_documents_from_current_view(
        subpage, include_label=lambda _label: True, source_doc_label="เอกสารประกวดราคา"
    )
    assert len(subpage_result) == 1
    child_failures = getattr(subpage_result, "child_failures", None)
    assert child_failures is not None and len(child_failures) == 1
    assert child_failures[0][0] == "failed"
    assert child_failures[0][1] == "attempts_exhausted"


def test_backfill_candidates_include_projects_with_only_quarantined_or_unverified_tor(
    tmp_path: Path,
) -> None:
    from egp_db.repositories.document_capture_attempt_repo import (
        SqlDocumentCaptureAttemptRepository,
    )
    from egp_db.repositories.document_repo import create_document_repository
    from egp_db.repositories.profile_repo import create_profile_repository
    from egp_db.repositories.project_repo import (
        SqlProjectRepository,
        build_project_upsert_record,
    )
    from egp_shared_types.enums import (
        ProcurementType,
        ProjectState,
    )
    from sqlalchemy import text
    from tests.support.artifact_fixtures import valid_pdf

    database_url = f"sqlite+pysqlite:///{tmp_path / 'c1-backfill-quarantined.sqlite3'}"
    project_repo = SqlProjectRepository(
        database_url=database_url, bootstrap_schema=True
    )
    profile_repo = create_profile_repository(
        database_url=database_url, bootstrap_schema=True
    )
    profile_repo.create_profile(
        tenant_id=TENANT_ID,
        name="Watchlist",
        profile_type="custom",
        is_active=True,
        max_pages_per_keyword=7,
        close_consulting_after_days=30,
        close_stale_after_days=45,
        keywords=["ระบบ"],
    )
    doc_repo = create_document_repository(
        database_url=database_url,
        artifact_root=tmp_path / "artifacts",
        bootstrap_schema=True,
    )
    attempt_repo = SqlDocumentCaptureAttemptRepository(
        database_url=database_url, bootstrap_schema=True
    )
    project = project_repo.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="69109053103",
            search_name="โครงการเอกสารกักกัน",
            detail_name="โครงการเอกสารกักกัน",
            project_name="โครงการเอกสารกักกัน",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2027-06-15",
            budget_amount="1000000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )
    stored = doc_repo.store_document(
        tenant_id=TENANT_ID,
        project_id=project.id,
        file_name="tor.pdf",
        file_bytes=valid_pdf("quarantined-tor"),
        source_label="เอกสารประกวดราคา",
        source_status_text="ประกาศเชิญชวน",
    )
    # Verified current TOR excludes the project from backfill
    before_candidates = attempt_repo.list_due_backfill_candidates(limit=10)
    assert all(item.project_id != project.id for item in before_candidates)

    with doc_repo._engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE documents SET artifact_verification_status = 'quarantined' WHERE id = :id"
            ),
            {"id": stored.document.id},
        )

    candidates = attempt_repo.list_due_backfill_candidates(limit=10)
    assert any(item.project_id == project.id for item in candidates)


def test_discover_exception_preserves_timeout_collection_and_invalid_only_enters_coordinator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from egp_crawler_core.document_collection import (
        DocumentCollectionResult,
        DocumentTargetOutcome,
    )
    from egp_db.repositories.capture_completion_repo import (
        create_capture_completion_repository,
    )
    from egp_db.repositories.document_capture_attempt_repo import (
        SqlDocumentCaptureAttemptRepository,
    )
    from egp_db.repositories.document_repo import create_document_repository
    from egp_db.repositories.project_repo import SqlProjectRepository
    from egp_db.repositories.run_repo import SqlRunRepository
    from egp_shared_types.enums import (
        CaptureCompletionStatus,
        DocumentCaptureAttemptStatus,
        ProcurementType,
        ProjectState,
    )
    from egp_worker.workflows import discover as discover_workflow
    from egp_worker.workflows.discover import run_discover_workflow

    monkeypatch.setattr(
        discover_workflow, "_authorize_discovery_request", lambda **_kw: None
    )

    database_url = f"sqlite+pysqlite:///{tmp_path / 'c1-r3-discover.sqlite3'}"
    project_repo = SqlProjectRepository(
        database_url=database_url, bootstrap_schema=True
    )
    run_repo = SqlRunRepository(database_url=database_url, bootstrap_schema=True)
    create_document_repository(
        database_url=database_url,
        artifact_root=tmp_path / "artifacts",
        bootstrap_schema=True,
    )
    attempt_repo = SqlDocumentCaptureAttemptRepository(
        database_url=database_url, bootstrap_schema=True
    )
    completion_repo = create_capture_completion_repository(
        database_url=database_url, bootstrap_schema=True
    )

    # 1. R2-H1: Exception during ingestion after project persistence still preserves
    #    typed DocumentCollectionResult timeout status & reason without extra dict key.
    timeout_collection = DocumentCollectionResult(
        artifacts=(),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="target:เอกสารประกวดราคา",
                status="timeout",
                required=True,
                reason="timeout",
                target_key="เอกสารประกวดราคา",
            ),
        ),
    )

    def _boom_ingest(*_args, **_kwargs):
        raise RuntimeError("simulated ingest explosion after project persistence")

    with monkeypatch.context() as mp:
        mp.setattr(discover_workflow, "ingest_downloaded_documents", _boom_ingest)
        run_discover_workflow(
            tenant_id=TENANT_ID,
            keyword="ระบบเครือข่าย",
            trigger_type="backfill",
            discovered_projects=[
                {
                    "project_number": "69109053301",
                    "search_name": "โครงการหมดเวลาหลังบันทึก",
                    "detail_name": "โครงการหมดเวลาหลังบันทึก",
                    "project_name": "โครงการหมดเวลาหลังบันทึก",
                    "organization_name": "กรมตัวอย่าง",
                    "proposal_submission_date": "2026-06-15",
                    "budget_amount": "1000000.00",
                    "procurement_type": ProcurementType.SERVICES.value,
                    "project_state": ProjectState.OPEN_INVITATION.value,
                    "source_status_text": "ประกาศเชิญชวน",
                    "downloaded_documents": timeout_collection,
                }
            ],
            database_url=database_url,
            run_repository=run_repo,
            project_repository=project_repo,
            artifact_root=tmp_path / "artifacts",
        )
    timeout_project = next(
        (
            item
            for item in project_repo.list_projects(tenant_id=TENANT_ID).items
            if item.project_number == "69109053301"
        ),
        None,
    )
    assert timeout_project is not None
    timeout_attempt = attempt_repo.get_latest_attempt_for_project(
        tenant_id=TENANT_ID, project_id=timeout_project.id
    )
    assert timeout_attempt is not None
    assert timeout_attempt.status is DocumentCaptureAttemptStatus.TIMEOUT
    assert timeout_attempt.reason == "timeout"

    # 2. R2-M1 (discover): Invalid-only DocumentCollectionResult (invalid_reasons non-empty,
    #    target_outcomes empty) enters CaptureCompletionCoordinator and persists FAILED receipt.
    invalid_only = DocumentCollectionResult(
        artifacts=({"file_name": "corrupt.pdf", "file_bytes": b"not-a-pdf"},),
        target_outcomes=(),
    )
    assert invalid_only.status == "failed"
    assert invalid_only.target_outcomes == ()
    assert invalid_only.invalid_reasons == ("malformed_pdf",)

    run_discover_workflow(
        tenant_id=TENANT_ID,
        keyword="ระบบเครือข่าย",
        trigger_type="backfill",
        discovered_projects=[
            {
                "project_number": "69109053302",
                "search_name": "โครงการไฟล์เสียหายอย่างเดียว",
                "detail_name": "โครงการไฟล์เสียหายอย่างเดียว",
                "project_name": "โครงการไฟล์เสียหายอย่างเดียว",
                "organization_name": "กรมตัวอย่าง",
                "proposal_submission_date": "2026-06-15",
                "budget_amount": "1000000.00",
                "procurement_type": ProcurementType.SERVICES.value,
                "project_state": ProjectState.OPEN_INVITATION.value,
                "source_status_text": "ประกาศเชิญชวน",
                "downloaded_documents": invalid_only,
            }
        ],
        database_url=database_url,
        run_repository=run_repo,
        project_repository=project_repo,
        artifact_root=tmp_path / "artifacts",
    )
    invalid_project = next(
        (
            item
            for item in project_repo.list_projects(tenant_id=TENANT_ID).items
            if item.project_number == "69109053302"
        ),
        None,
    )
    assert invalid_project is not None
    assert invalid_project.project_state is ProjectState.OPEN_INVITATION
    latest_op = completion_repo.get_latest_operation_for_project(
        tenant_id=TENANT_ID, project_id=invalid_project.id
    )
    assert latest_op is not None
    assert latest_op.status is CaptureCompletionStatus.FAILED
    assert latest_op.failure_reason == "malformed_pdf"
    invalid_attempt = attempt_repo.get_latest_attempt_for_project(
        tenant_id=TENANT_ID, project_id=invalid_project.id
    )
    assert invalid_attempt is not None
    assert invalid_attempt.status is DocumentCaptureAttemptStatus.FAILED
    assert invalid_attempt.operation_id == latest_op.id


def test_r3_modal_validation_isolation_and_headerless_filename_suffix_preservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64

    from egp_document_classifier.artifact_validation import (
        ArtifactValidationError,
        validate_artifact,
    )
    from egp_worker import browser_downloads as downloads
    from tests.support.artifact_fixtures import valid_docx, valid_pdf, valid_zip

    # 1. R2-H2: 1 valid modal child followed by 1 invalid modal child preserves the valid
    #    sibling and records ("invalid", reason) in child_failures.
    class _FakeContext:
        pages: list[object] = []

    class _FakeCell:
        def __init__(self, text_value: str, button: object | None = None) -> None:
            self._text = text_value
            self._button = button

        def inner_text(self) -> str:
            return self._text

        def query_selector(self, _selector: str):
            return self._button

    class _FakeRow:
        def __init__(self, label: str, button: object) -> None:
            self._cells = [_FakeCell(label), _FakeCell("open modal", button)]

        def query_selector_all(self, _selector: str):
            return self._cells

        def query_selector(self, _selector: str):
            return None

    class _ModalDownload:
        def __init__(self, filename: str, payload: bytes) -> None:
            self.suggested_filename = filename
            self.url = f"https://process3.gprocurement.go.th/download/{filename}"
            self._payload = payload

        def failure(self) -> None:
            return None

        def path(self) -> None:
            return None

        def save_as(self, dest: str) -> None:
            Path(dest).write_bytes(self._payload)

    class _ModalViewPage:
        url = "https://process3.gprocurement.go.th/subpage"

        def __init__(self) -> None:
            self.context = _FakeContext()
            self._listeners: dict[str, list[object]] = {}
            self._rows = [
                _FakeRow("ชุดเอกสาร 1", "modal-btn-1"),
                _FakeRow("ชุดเอกสาร 2", "modal-btn-2"),
            ]

        def on(self, event: str, handler) -> None:
            self._listeners.setdefault(event, []).append(handler)

        def remove_listener(self, event: str, handler) -> None:
            handlers = self._listeners.get(event) or []
            if handler in handlers:
                handlers.remove(handler)

        def emit(self, event: str, payload: object) -> None:
            for handler in list(self._listeners.get(event) or []):
                handler(payload)

        def wait_for_selector(self, *_a, **_kw):
            return None

        def query_selector_all(self, selector: str):
            return self._rows if "tr" in selector else []

        def evaluate(self, _script: str, button: object = None):
            if button == "modal-btn-1":
                self.emit("download", _ModalDownload("valid-modal.pdf", pdf_bytes))
            elif button == "modal-btn-2":
                self.emit("download", _ModalDownload("broken-modal.pdf", b"not-a-pdf"))
            return None

    pdf_bytes = valid_pdf("modal-sibling-ok")
    monkeypatch.setattr(downloads, "_find_modal_with_downloads", lambda _p: None)
    monkeypatch.setattr(downloads, "_click_back_or_exit", lambda _p: None)
    monkeypatch.setattr(downloads, "_sleep", lambda _s: None)
    monkeypatch.setattr(
        downloads, "_extract_click_metadata", lambda _b: {"dataToggle": "modal"}
    )
    modal_result = downloads._download_documents_from_current_view(
        _ModalViewPage(),
        include_label=lambda _label: True,
        source_doc_label="เอกสารประกวดราคา",
    )
    assert len(modal_result) == 1
    assert modal_result[0]["file_name"] == "valid-modal.pdf"
    modal_failures = getattr(modal_result, "child_failures", None)
    assert modal_failures is not None and len(modal_failures) == 1
    assert modal_failures[0][0] == "invalid"
    assert modal_failures[0][1] == "attempts_exhausted"

    # 2. R2-H3 + Tier 1 R2-L2: Preserve declared suffixes on headerless responses across
    #    _save_via_request, _document_from_browser_fetch, and _save_blob_url_from_page,
    #    and append sniffed extension for extensionless Content-Disposition in browser fetch.
    docx_bytes = valid_docx()
    zip_bytes = valid_zip()
    docx_b64 = base64.b64encode(docx_bytes).decode("ascii")
    zip_b64 = base64.b64encode(zip_bytes).decode("ascii")
    pdf_b64 = base64.b64encode(pdf_bytes).decode("ascii")

    class _FakeResponse:
        def __init__(self, body: bytes, headers: dict[str, str]) -> None:
            self.ok = True
            self._body = body
            self.headers = headers

        def body(self) -> bytes:
            return self._body

    class _ReqPage:
        url = "https://process3.gprocurement.go.th/egp2procmainWeb/jsp/viewer.jsp"

    monkeypatch.setattr(
        downloads,
        "_infer_document_url_from_page",
        lambda _p: "https://process3.gprocurement.go.th/downloadFile",
    )

    # 2a. _save_via_request (headerless .docx and spoofed .pdf)
    monkeypatch.setattr(
        downloads,
        "_rate_limited_request_get",
        lambda _p, _u, timeout=0: _FakeResponse(docx_bytes, {}),
    )
    req_docx = downloads._save_via_request(_ReqPage(), "spec.docx")
    assert req_docx is not None
    assert req_docx["file_name"] == "spec.docx"
    assert (
        validate_artifact(
            req_docx["file_bytes"], file_name=req_docx["file_name"]
        ).format
        == "docx"
    )

    monkeypatch.setattr(
        downloads,
        "_rate_limited_request_get",
        lambda _p, _u, timeout=0: _FakeResponse(zip_bytes, {}),
    )
    req_spoof = downloads._save_via_request(_ReqPage(), "spoof.pdf")
    assert req_spoof is not None
    assert req_spoof["file_name"] == "spoof.pdf"
    with pytest.raises(ArtifactValidationError, match="extension_mismatch"):
        validate_artifact(req_spoof["file_bytes"], file_name=req_spoof["file_name"])

    # 2b. _document_from_browser_fetch (headerless .docx, spoofed .pdf, extensionless CD)
    class _FetchPage:
        def __init__(self, payload: dict[str, object]) -> None:
            self._payload = payload

        def evaluate(self, _script: str, _url: str):
            return self._payload

    fetch_url = "https://process3.gprocurement.go.th/egp-upload-service/v1/downloadFile"
    fetch_docx = downloads._document_from_browser_fetch(
        _FetchPage(
            {
                "ok": True,
                "status": 200,
                "contentType": "application/octet-stream",
                "contentDisposition": "",
                "base64": docx_b64,
            }
        ),
        fetch_url,
        "spec.docx",
    )
    assert fetch_docx is not None
    assert fetch_docx["file_name"] == "spec.docx"
    assert (
        validate_artifact(
            fetch_docx["file_bytes"], file_name=fetch_docx["file_name"]
        ).format
        == "docx"
    )

    fetch_spoof = downloads._document_from_browser_fetch(
        _FetchPage(
            {
                "ok": True,
                "status": 200,
                "contentType": "application/octet-stream",
                "contentDisposition": "",
                "base64": zip_b64,
            }
        ),
        fetch_url,
        "spoof.pdf",
    )
    assert fetch_spoof is not None
    assert fetch_spoof["file_name"] == "spoof.pdf"
    with pytest.raises(ArtifactValidationError, match="extension_mismatch"):
        validate_artifact(fetch_spoof["file_bytes"], file_name=fetch_spoof["file_name"])

    fetch_extensionless_cd = downloads._document_from_browser_fetch(
        _FetchPage(
            {
                "ok": True,
                "status": 200,
                "contentType": "application/pdf",
                "contentDisposition": 'attachment; filename="tor_document"',
                "base64": pdf_b64,
            }
        ),
        fetch_url,
        "เอกสารประกวดราคา",
    )
    assert fetch_extensionless_cd is not None
    assert fetch_extensionless_cd["file_name"] == "tor_document.pdf"
    assert (
        validate_artifact(
            fetch_extensionless_cd["file_bytes"],
            file_name=fetch_extensionless_cd["file_name"],
        ).format
        == "pdf"
    )

    # Numbered Thai label without real file extension still appends sniffed extension
    fetch_numbered_label = downloads._document_from_browser_fetch(
        _FetchPage(
            {
                "ok": True,
                "status": 200,
                "contentType": "application/pdf",
                "contentDisposition": "",
                "base64": pdf_b64,
            }
        ),
        fetch_url,
        "1. เอกสารประกวดราคา",
    )
    assert fetch_numbered_label is not None
    assert fetch_numbered_label["file_name"] == "1. เอกสารประกวดราคา.pdf"

    # 2c. _save_blob_url_from_page (headerless .docx and spoofed .pdf)
    class _BlobPage:
        url = "blob:https://process3.gprocurement.go.th/11111111-2222-3333-4444-555555555555"

        def __init__(self, b64_data: str, mime_type: str | None = None) -> None:
            self._b64 = b64_data
            self._mime = mime_type

        def evaluate(self, _script: str):
            return {"base64": self._b64, "mimeType": self._mime}

    blob_docx = downloads._save_blob_url_from_page(_BlobPage(docx_b64), "spec.docx")
    assert blob_docx is not None
    assert blob_docx["file_name"] == "spec.docx"
    assert (
        validate_artifact(
            blob_docx["file_bytes"], file_name=blob_docx["file_name"]
        ).format
        == "docx"
    )

    blob_spoof = downloads._save_blob_url_from_page(_BlobPage(zip_b64), "spoof.pdf")
    assert blob_spoof is not None
    assert blob_spoof["file_name"] == "spoof.pdf"
    with pytest.raises(ArtifactValidationError, match="extension_mismatch"):
        validate_artifact(blob_spoof["file_bytes"], file_name=blob_spoof["file_name"])

    # 3. R3-H1: Explicit Content-Disposition suffixes (including invisible characters and
    #    unsupported hyphenated suffixes) are preserved across response, browser-fetch, and
    #    request paths so ZIP bytes are rejected with extension_mismatch (never rewritten to .zip).
    for cd_header, expected_name in (
        ("attachment; filename*=UTF-8''spoof.pdf%E2%80%8B", "spoof.pdf\u200b"),
        ('attachment; filename="data.signed-file"', "data.signed-file"),
    ):
        resp_doc = downloads._document_from_response(
            _FakeResponse(
                zip_bytes,
                {
                    "content-type": "application/octet-stream",
                    "content-disposition": cd_header,
                },
            ),
            "เอกสารประกวดราคา",
        )
        assert resp_doc is not None
        assert resp_doc["file_name"] == expected_name
        with pytest.raises(ArtifactValidationError, match="extension_mismatch"):
            validate_artifact(resp_doc["file_bytes"], file_name=resp_doc["file_name"])

        fetch_cd_doc = downloads._document_from_browser_fetch(
            _FetchPage(
                {
                    "ok": True,
                    "status": 200,
                    "contentType": "application/octet-stream",
                    "contentDisposition": cd_header,
                    "base64": zip_b64,
                }
            ),
            fetch_url,
            "เอกสารประกวดราคา",
        )
        assert fetch_cd_doc is not None
        assert fetch_cd_doc["file_name"] == expected_name
        with pytest.raises(ArtifactValidationError, match="extension_mismatch"):
            validate_artifact(
                fetch_cd_doc["file_bytes"], file_name=fetch_cd_doc["file_name"]
            )

        monkeypatch.setattr(
            downloads,
            "_rate_limited_request_get",
            lambda _p, _u, timeout=0, _hdr=cd_header: _FakeResponse(
                zip_bytes,
                {
                    "content-type": "application/octet-stream",
                    "content-disposition": _hdr,
                },
            ),
        )
        req_cd_doc = downloads._save_via_request(_ReqPage(), "เอกสารประกวดราคา")
        assert req_cd_doc is not None
        assert req_cd_doc["file_name"] == expected_name
        with pytest.raises(ArtifactValidationError, match="extension_mismatch"):
            validate_artifact(
                req_cd_doc["file_bytes"], file_name=req_cd_doc["file_name"]
            )

    # 4. R3-M1: Descriptive headerless labels ending in numeric version/year tokens still append
    #    sniffed .pdf across all four resolution paths and pass validate_artifact as PDF.
    for label in (
        "TOR พ.ศ.2569",
        "TOR v1.2",
        "เอกสารประกวดราคา ฉบับ 1.2",
        "1. เอกสารประกวดราคา",
    ):
        expected_pdf_name = f"{label}.pdf"
        resp_pdf = downloads._document_from_response(
            _FakeResponse(pdf_bytes, {"content-type": "application/pdf"}),
            label,
        )
        assert resp_pdf is not None
        assert resp_pdf["file_name"] == expected_pdf_name
        assert (
            validate_artifact(
                resp_pdf["file_bytes"], file_name=resp_pdf["file_name"]
            ).format
            == "pdf"
        )

        fetch_pdf = downloads._document_from_browser_fetch(
            _FetchPage(
                {
                    "ok": True,
                    "status": 200,
                    "contentType": "application/pdf",
                    "contentDisposition": "",
                    "base64": pdf_b64,
                }
            ),
            fetch_url,
            label,
        )
        assert fetch_pdf is not None
        assert fetch_pdf["file_name"] == expected_pdf_name
        assert (
            validate_artifact(
                fetch_pdf["file_bytes"], file_name=fetch_pdf["file_name"]
            ).format
            == "pdf"
        )

        monkeypatch.setattr(
            downloads,
            "_rate_limited_request_get",
            lambda _p, _u, timeout=0: _FakeResponse(
                pdf_bytes, {"content-type": "application/pdf"}
            ),
        )
        req_pdf = downloads._save_via_request(_ReqPage(), label)
        assert req_pdf is not None
        assert req_pdf["file_name"] == expected_pdf_name
        assert (
            validate_artifact(
                req_pdf["file_bytes"], file_name=req_pdf["file_name"]
            ).format
            == "pdf"
        )

        blob_pdf = downloads._save_blob_url_from_page(
            _BlobPage(pdf_b64, "application/pdf"), label
        )
        assert blob_pdf is not None
        assert blob_pdf["file_name"] == expected_pdf_name
        assert (
            validate_artifact(
                blob_pdf["file_bytes"], file_name=blob_pdf["file_name"]
            ).format
            == "pdf"
        )
