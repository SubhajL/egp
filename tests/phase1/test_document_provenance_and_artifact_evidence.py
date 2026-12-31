"""Behavioral RED/GREEN acceptance suite for PR-C3: Document Provenance & Artifact Evidence."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from io import BytesIO
import importlib
import json
from pathlib import Path
import sys
from unittest.mock import patch

from openpyxl import load_workbook
from psycopg import connect
import pytest
from sqlalchemy import update

from egp_api.services.export_service import ExportService
from egp_crawler_core.document_collection import (
    CapturedArtifact,
    DocumentCollectionResult,
    DocumentTargetOutcome,
)
from egp_crawler_core.download_observation import (
    AttemptIdentity,
    ChannelObservation,
    resolve_attempt_observations,
    sanitize_evidence_text,
)
from egp_db.artifact_store import LocalArtifactStore
from egp_db.dev_postgres import TempPostgresCluster, postgres_binaries_available
from egp_db.migration_runner import apply_migrations
from egp_db.repositories.audit_repo import SqlAuditRepository
from egp_db.repositories.capture_completion_repo import (
    CaptureCompletionConflictError,
    CaptureObligationInput,
    SqlCaptureCompletionRepository,
)
from egp_db.repositories.document_capture_attempt_repo import (
    SqlDocumentCaptureAttemptRepository,
)
from egp_db.repositories.document_repo import (
    DOCUMENTS_TABLE,
    FilesystemDocumentRepository,
    SqlDocumentRepository,
    build_document_record,
    create_document_repository,
)
from egp_db.repositories.profile_repo import create_profile_repository
from egp_db.repositories.project_repo import (
    SqlProjectRepository,
    build_project_upsert_record,
)
from egp_db.repositories.run_repo import SqlRunRepository
from egp_document_classifier.artifact_validation import validate_artifact
from egp_document_classifier.classifier import (
    classify_document,
    derive_artifact_bucket,
)
from egp_domain.capture_completion import (
    CaptureCompletionCoordinator,
    _PreparedArtifact,
)
from egp_domain.document_ingest import DocumentIngestService
from egp_shared_types.enums import (
    ArtifactBucket,
    ArtifactVerificationStatus,
    CaptureCompletionStatus,
    DocumentPhase,
    DocumentType,
    ProcurementType,
    ProjectState,
)
from egp_worker.browser_discovery import _apply_downloaded_documents_to_payload
from egp_worker.browser_downloads import (
    _download_documents_from_current_view,
    _resolve_child_row_control,
    collect_downloaded_documents,
)
from egp_worker.main import run_worker_job
from egp_worker.workflows.close_check import run_close_check_workflow
from egp_worker.workflows.discover import (
    _task_safe_payload,
    run_discover_workflow,
)
from tests.support.artifact_fixtures import valid_pdf, valid_zip

TENANT_A = "11111111-1111-4111-8111-111111111111"
TENANT_B = "22222222-2222-4222-8222-222222222222"
NOW = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)

DOC_PROCESSOR_SRC = (
    Path(__file__).resolve().parents[2] / "apps" / "doc-processor" / "src"
)
if str(DOC_PROCESSOR_SRC) not in sys.path:
    sys.path.insert(0, str(DOC_PROCESSOR_SRC))


# ---------------------------------------------------------------------------
# Lightweight browser DOM fakes for nested modal/subpage acquisition tests
# ---------------------------------------------------------------------------


class _FakeDownload:
    def __init__(
        self,
        *,
        suggested_filename: str,
        payload: bytes,
        url: str = "https://process3.gprocurement.go.th/download.zip",
    ) -> None:
        self.suggested_filename = suggested_filename
        self._payload = payload
        self.url = url

    def save_as(self, path: str) -> None:
        Path(path).write_bytes(self._payload)

    def failure(self) -> None:
        return None


class _FakeButton:
    def __init__(
        self,
        *,
        on_click=None,
        text: str = "ดาวน์โหลด",
        tag: str = "button",
        href: str = "",
        onclick: str = "",
        connected: bool = True,
    ) -> None:
        self._on_click = on_click
        self.text = text
        self.tag = tag
        self.href = href
        self.onclick = onclick
        self.is_connected = connected
        self.detached = not connected

    def click(self, timeout: int = 5000) -> None:  # noqa: ARG002
        if self._on_click is not None:
            self._on_click()


class _FakeCell:
    def __init__(self, text: str = "", button: _FakeButton | None = None) -> None:
        self._text = text
        self._button = button

    def inner_text(self) -> str:
        return self._text

    def query_selector(self, selector: str):  # noqa: ARG002
        return self._button


class _FakeRow:
    def __init__(self, cells: list[_FakeCell]) -> None:
        self._cells = cells

    def query_selector_all(self, selector: str):
        if selector == "td":
            return self._cells
        return []

    def query_selector(self, selector: str):  # noqa: ARG002
        for cell in self._cells:
            if cell._button is not None:
                return cell._button
        return None


class _FakeHeader:
    def __init__(self, text: str) -> None:
        self._text = text

    def inner_text(self) -> str:
        return self._text


class _FakeTable:
    def __init__(self, headers: list[str], rows: list[_FakeRow]) -> None:
        self._headers = [_FakeHeader(text) for text in headers]
        self._rows = rows

    def query_selector_all(self, selector: str):
        if selector == "th":
            return self._headers
        if selector in {"tbody tr", "tr"}:
            return self._rows
        return []


class _FakeModal:
    def __init__(
        self,
        *,
        headers: list[str],
        rows: list[_FakeRow],
        title: str = "",
        visible: bool = True,
    ) -> None:
        self._table = _FakeTable(headers, rows)
        self._title = title
        self._visible = visible

    def is_visible(self) -> bool:
        return self._visible

    def inner_text(self) -> str:
        return self._title

    def query_selector_all(self, selector: str):
        if selector == "th":
            return self._table.query_selector_all("th")
        if selector == "table tbody tr":
            return self._table.query_selector_all("tbody tr")
        return []

    def query_selector(self, selector: str):
        if "modal-title" in selector or "h4" in selector or "h5" in selector:
            return _FakeHeader(self._title) if self._title else None
        return None


class _FakeBrowserContext:
    def __init__(self, page: _FakePage) -> None:
        self.pages = [page]
        self._listeners: dict[str, list] = {}

    def on(self, event: str, callback) -> None:
        self._listeners.setdefault(event, []).append(callback)

    def remove_listener(self, event: str, callback) -> None:
        if event in self._listeners and callback in self._listeners[event]:
            self._listeners[event].remove(callback)


class _FakeKeyboard:
    def press(self, key: str) -> None:  # noqa: ARG002
        return None


class _FakePage:
    def __init__(
        self,
        *,
        url: str = "https://process3.gprocurement.go.th/egp2procmainWeb/jsp/procsearch.sch",
        tables: list[_FakeTable] | None = None,
        modals: list[_FakeModal] | None = None,
    ) -> None:
        self.url = url
        self._tables = list(tables or [])
        self._modals = list(modals or [])
        self._listeners: dict[str, list] = {}
        self.context = _FakeBrowserContext(self)
        self.keyboard = _FakeKeyboard()

    def on(self, event: str, callback) -> None:
        self._listeners.setdefault(event, []).append(callback)

    def remove_listener(self, event: str, callback) -> None:
        if event in self._listeners and callback in self._listeners[event]:
            self._listeners[event].remove(callback)

    def emit(self, event: str, payload) -> None:
        for callback in list(self._listeners.get(event, [])):
            callback(payload)

    def wait_for_selector(self, selector: str, timeout: int = 15000):  # noqa: ARG002
        return True

    def wait_for_timeout(self, ms: int) -> None:  # noqa: ARG002
        return None

    def query_selector_all(self, selector: str):
        if ".modal.show" in selector:
            return [modal for modal in self._modals if modal.is_visible()]
        if selector == "table":
            return self._tables
        if selector == "table tbody tr":
            rows: list[_FakeRow] = []
            for table in self._tables:
                rows.extend(table.query_selector_all("tbody tr"))
            return rows
        return []

    def query_selector(self, selector: str):  # noqa: ARG002
        return None

    def evaluate(self, script: str, arg=None):
        if "el.click()" in script and arg is not None:
            arg.click()
            return None
        if "tagName" in script and arg is not None:
            return {
                "tag": getattr(arg, "tag", "button"),
                "href": getattr(arg, "href", ""),
                "rawHref": getattr(arg, "href", ""),
                "onclick": getattr(arg, "onclick", ""),
                "textContent": getattr(arg, "text", ""),
                "dataToggle": "",
                "className": "",
            }
        return None

    def go_back(self, **_kwargs) -> None:
        return None


def _export_rows_by_number(
    *,
    project_repo: SqlProjectRepository,
    document_repo: SqlDocumentRepository,
    capture_completion_repo: SqlCaptureCompletionRepository,
    tenant_id: str,
) -> dict[str, dict[str, object]]:
    exporter = ExportService(
        project_repo,
        document_repository=document_repo,
        capture_completion_repository=capture_completion_repo,
    )
    xlsx_bytes = exporter.export_to_excel(tenant_id=tenant_id)
    wb = load_workbook(BytesIO(xlsx_bytes))
    ws = wb.active
    headers = [cell.value for cell in ws[1]]
    rows_by_number: dict[str, dict[str, object]] = {}
    for row in ws.iter_rows(min_row=2, values_only=True):
        entry = dict(zip(headers, row, strict=False))
        rows_by_number[str(entry["project_number"])] = entry
    return rows_by_number


def _create_sqlite_stack(tmp_path: Path, name: str = "pr_c3.sqlite3"):
    database_url = f"sqlite+pysqlite:///{tmp_path / name}"
    project_repo = SqlProjectRepository(
        database_url=database_url, bootstrap_schema=True
    )
    doc_repo = create_document_repository(
        database_url=database_url,
        artifact_root=tmp_path / f"{name}-artifacts",
        bootstrap_schema=True,
    )
    audit_repo = SqlAuditRepository(database_url=database_url, bootstrap_schema=True)
    completion_repo = SqlCaptureCompletionRepository(
        database_url=database_url, bootstrap_schema=True
    )
    coordinator = CaptureCompletionCoordinator(
        document_repository=doc_repo,
        capture_completion_repository=completion_repo,
        project_repository=project_repo,
        audit_repository=audit_repo,
    )
    return (
        database_url,
        project_repo,
        doc_repo,
        audit_repo,
        completion_repo,
        coordinator,
    )


def _make_project(
    project_repo: SqlProjectRepository,
    *,
    tenant_id: str = TENANT_A,
    project_number: str,
    project_state: ProjectState = ProjectState.OPEN_INVITATION,
    source_status_text: str = "หนังสือเชิญชวน/ประกาศเชิญชวน",
):
    return project_repo.upsert_project(
        build_project_upsert_record(
            tenant_id=tenant_id,
            project_number=project_number,
            search_name=f"โครงการ {project_number}",
            detail_name=f"โครงการ {project_number}",
            project_name=f"โครงการ {project_number}",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-12-31",
            budget_amount="2500000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=project_state,
        ),
        source_status_text=source_status_text,
    )


# ---------------------------------------------------------------------------
# T1: Valid unknown generic ZIP -> (OTHER, UNKNOWN), saved_unclassified
# ---------------------------------------------------------------------------


def test_t1_unknown_generic_zip_never_becomes_tor_or_no_artifact_evidence(
    tmp_path: Path,
) -> None:
    zip_bytes = valid_zip(b"unlabeled attachment", name="spec.txt")
    doc_type, doc_phase = classify_document(
        label="1.zip",
        source_status_text="หนังสือเชิญชวน/ประกาศเชิญชวน",
        source_page_text="เอกสารประกวดราคา TOR ขอบเขตของงาน",
        file_name="1.zip",
    )
    assert (doc_type, doc_phase) == (DocumentType.OTHER, DocumentPhase.UNKNOWN)

    bucket = derive_artifact_bucket(
        documents=[
            {
                "document_type": DocumentType.OTHER.value,
                "document_phase": DocumentPhase.UNKNOWN.value,
            }
        ]
    )
    assert bucket.value == "saved_unclassified"
    assert bucket is ArtifactBucket.SAVED_UNCLASSIFIED

    from egp_document_classifier import summarize_artifact_evidence

    _, project_repo, doc_repo, _, completion_repo, coordinator = _create_sqlite_stack(
        tmp_path, "t1.sqlite3"
    )
    project = _make_project(project_repo, project_number="69120000001")
    validated = validate_artifact(zip_bytes, file_name="1.zip")
    collection = DocumentCollectionResult(
        artifacts=(
            CapturedArtifact(
                file_name="1.zip",
                file_bytes=zip_bytes,
                source_label="1.zip",
                source_status_text="หนังสือเชิญชวน/ประกาศเชิญชวน",
                source_page_text="เอกสารประกวดราคา TOR",
                project_state=ProjectState.OPEN_INVITATION.value,
                sha256=validated.sha256,
                size_bytes=validated.size_bytes,
                verified_format=validated.format,
            ),
        ),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="target:0",
                target_key="detail_page",
                status="valid",
                required=True,
                artifact_index=0,
            ),
        ),
    )

    projected = _apply_downloaded_documents_to_payload(
        {
            "project_name": project.project_name,
            "project_state": ProjectState.OPEN_INVITATION.value,
            "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            "raw_snapshot": {},
        },
        collection,
    )
    assert projected["artifact_bucket"] == "saved_unclassified"
    assert projected["artifact_evidence"]["valid_file_count"] == 1
    assert projected["artifact_evidence"]["has_unclassified"] is True
    assert projected["artifact_evidence"]["has_final_tor"] is False

    summary = summarize_artifact_evidence(documents=collection.as_dicts())
    assert summary.artifact_bucket is ArtifactBucket.SAVED_UNCLASSIFIED
    assert summary.valid_file_count == 1
    assert summary.has_unclassified is True

    execution = coordinator.execute_capture(
        tenant_id=TENANT_A,
        project_id=project.id,
        operation_key="t1-unknown-zip",
        origin="worker",
        downloaded_documents=collection,
        source_status_text="หนังสือเชิญชวน/ประกาศเชิญชวน",
        source_page_text="เอกสารประกวดราคา TOR",
        project_state=ProjectState.OPEN_INVITATION.value,
        allow_promotion=True,
    )
    assert execution.operation.status is CaptureCompletionStatus.COMPLETED
    assert execution.promoted is False
    assert (
        doc_repo.get_artifact_bucket(TENANT_A, project.id)
        is ArtifactBucket.SAVED_UNCLASSIFIED
    )
    refreshed = project_repo.get_project(tenant_id=TENANT_A, project_id=project.id)
    assert refreshed is not None
    assert refreshed.project_state is ProjectState.OPEN_INVITATION

    exported = _export_rows_by_number(
        project_repo=project_repo,
        document_repo=doc_repo,
        capture_completion_repo=completion_repo,
        tenant_id=TENANT_A,
    )
    assert exported["69120000001"]["artifact_bucket"] == "saved_unclassified"
    assert exported["69120000001"]["tor_downloaded"] == "No"


# ---------------------------------------------------------------------------
# T2: Draft generic ZIP from nested view + Thai draft prefix variants
# ---------------------------------------------------------------------------


def test_t2_draft_generic_zip_and_thai_draft_variants(tmp_path: Path) -> None:
    # Thai/English draft variants + NBSP/ZWSP normalization; รูปร่าง must NOT false-match.
    for variant in (
        "ร่าง TOR",
        "ร่างTOR",
        "ร่างTOR_1.pdf",
        "ร่าง_TOR.pdf",
        "ร่าง-TOR.zip",
        "TOR_ร่าง.pdf",
        "ร่าง-เอกสารประกวดราคา.zip",
        "ร่าง เอกสารประกวดราคา",
        "ร่างเอกสารจ้างที่ปรึกษา",
        "ร่าง\u200bเอกสารประกวดราคา",
        "ร่าง\u00a0TOR",
        "draft\u00a0TOR",
        "draft\u200bterms of reference",
    ):
        assert classify_document(label=variant) == (
            DocumentType.TOR,
            DocumentPhase.PUBLIC_HEARING,
        ), f"variant failed: {variant!r}"

    assert classify_document(label="Terms\u00a0of\u00a0Reference") == (
        DocumentType.TOR,
        DocumentPhase.FINAL,
    )
    assert classify_document(label="เอกสารประกวดราคา รูปร่างอาคาร") == (
        DocumentType.TOR,
        DocumentPhase.FINAL,
    )
    assert classify_document(label="รูปร่าง TOR") == (
        DocumentType.TOR,
        DocumentPhase.FINAL,
    )
    assert classify_document(
        label="TOR.pdf",
        file_name="TOR.pdf",
        parent_section_label="ร่าง",
        observed_phase_context="final",
    ) == (DocumentType.TOR, DocumentPhase.UNKNOWN)

    draft_zip = valid_zip(b"draft tor nested bytes", name="draft.txt")
    page_holder: list[_FakePage] = []

    def _trigger_download() -> None:
        page_holder[0].emit(
            "download",
            _FakeDownload(suggested_filename="1.zip", payload=draft_zip),
        )

    btn = _FakeButton(on_click=_trigger_download)
    modal = _FakeModal(
        headers=["ลำดับ", "ชื่อไฟล์", "ดาวน์โหลด"],
        rows=[_FakeRow([_FakeCell("1"), _FakeCell("1.zip"), _FakeCell("", btn)])],
        title="ร่างเอกสารประกวดราคา",
    )
    page = _FakePage(modals=[modal])
    page_holder.append(page)

    downloaded = _download_documents_from_current_view(
        page,
        include_label=lambda _label: True,
        source_doc_label="ร่างเอกสารประกวดราคา",
        document_context={
            "source_status_text": "ประกาศเชิญชวน",
            "source_page_text": "เอกสารประกวดราคา",
            "project_state": ProjectState.OPEN_INVITATION.value,
        },
        parent_obligation_key="target:0",
    )
    assert len(downloaded) == 1
    doc = downloaded[0]
    assert doc.get("parent_section_label") == "ร่างเอกสารประกวดราคา"
    assert doc.get("observed_phase_context") == "draft"
    assert doc.get("original_file_name") == "1.zip"

    from egp_document_classifier import summarize_artifact_evidence

    summary = summarize_artifact_evidence(documents=downloaded)
    assert summary.has_draft_tor is True
    assert summary.has_final_tor is False
    assert summary.has_pricing is False

    _, project_repo, doc_repo, _, completion_repo, coordinator = _create_sqlite_stack(
        tmp_path, "t2.sqlite3"
    )
    project = _make_project(project_repo, project_number="69120000002")
    execution = coordinator.execute_capture(
        tenant_id=TENANT_A,
        project_id=project.id,
        operation_key="t2-draft-nested-zip",
        origin="worker",
        downloaded_documents=downloaded,
        source_status_text="ประกาศเชิญชวน",
        source_page_text="เอกสารประกวดราคา",
        project_state=ProjectState.OPEN_INVITATION.value,
        allow_promotion=True,
    )
    assert execution.promoted is False
    stored = execution.stored_documents[0].document
    assert stored.document_type is DocumentType.TOR
    assert stored.document_phase is DocumentPhase.PUBLIC_HEARING

    exported = _export_rows_by_number(
        project_repo=project_repo,
        document_repo=doc_repo,
        capture_completion_repo=completion_repo,
        tenant_id=TENANT_A,
    )
    assert exported["69120000002"]["tor_downloaded"] == "No"


# ---------------------------------------------------------------------------
# T3: Pricing generic ZIP with page-wide TOR text
# ---------------------------------------------------------------------------


def test_t3_pricing_generic_zip_ignores_page_wide_tor_text(tmp_path: Path) -> None:
    boq_zip = valid_zip(b"mid price boq bytes", name="boq.txt")
    page_holder: list[_FakePage] = []

    def _trigger_download() -> None:
        page_holder[0].emit(
            "download",
            _FakeDownload(suggested_filename="BOQ.zip", payload=boq_zip),
        )

    btn = _FakeButton(on_click=_trigger_download)
    modal = _FakeModal(
        headers=["ลำดับ", "ชื่อไฟล์", "ดาวน์โหลด"],
        rows=[_FakeRow([_FakeCell("1"), _FakeCell("BOQ.zip"), _FakeCell("", btn)])],
        title="ประกาศราคากลาง",
    )
    page = _FakePage(modals=[modal])
    page_holder.append(page)

    downloaded = _download_documents_from_current_view(
        page,
        include_label=lambda _label: True,
        source_doc_label="ประกาศราคากลาง",
        document_context={
            "source_status_text": "ประกาศราคากลาง",
            "source_page_text": "เอกสารประกวดราคา TOR ขอบเขตของงาน",
            "project_state": ProjectState.OPEN_INVITATION.value,
        },
        parent_obligation_key="target:2",
    )
    assert len(downloaded) == 1
    assert downloaded[0].get("parent_section_label") == "ประกาศราคากลาง"

    projected = _apply_downloaded_documents_to_payload(
        {
            "project_name": "โครงการราคากลาง",
            "project_state": ProjectState.OPEN_INVITATION.value,
            "source_status_text": "ประกาศราคากลาง",
            "raw_snapshot": {},
        },
        downloaded,
    )
    assert projected["artifact_bucket"] == ArtifactBucket.PRICING_ONLY.value
    assert projected["artifact_evidence"]["has_pricing"] is True
    assert projected["artifact_evidence"]["has_final_tor"] is False

    _, project_repo, doc_repo, _, completion_repo, coordinator = _create_sqlite_stack(
        tmp_path, "t3.sqlite3"
    )
    project = _make_project(project_repo, project_number="69120000003")
    execution = coordinator.execute_capture(
        tenant_id=TENANT_A,
        project_id=project.id,
        operation_key="t3-pricing-boq",
        origin="worker",
        downloaded_documents=downloaded,
        source_status_text="ประกาศราคากลาง",
        source_page_text="เอกสารประกวดราคา TOR ขอบเขตของงาน",
        project_state=ProjectState.OPEN_INVITATION.value,
        allow_promotion=True,
    )
    assert execution.promoted is False
    stored = execution.stored_documents[0].document
    assert stored.document_type is DocumentType.MID_PRICE
    assert stored.document_phase is DocumentPhase.UNKNOWN
    assert (
        doc_repo.get_artifact_bucket(TENANT_A, project.id)
        is ArtifactBucket.PRICING_ONLY
    )

    exported = _export_rows_by_number(
        project_repo=project_repo,
        document_repo=doc_repo,
        capture_completion_repo=completion_repo,
        tenant_id=TENANT_A,
    )
    assert exported["69120000003"]["artifact_bucket"] == "pricing_only"
    assert exported["69120000003"]["tor_downloaded"] == "No"


# ---------------------------------------------------------------------------
# T4: Invitation-only valid ZIP -> saved_unclassified (never NO_ARTIFACT_EVIDENCE)
# ---------------------------------------------------------------------------


def test_t4_invitation_only_valid_zip_reports_saved_unclassified() -> None:
    bucket = derive_artifact_bucket(
        documents=[
            {
                "document_type": DocumentType.INVITATION.value,
                "document_phase": DocumentPhase.UNKNOWN.value,
            }
        ]
    )
    assert bucket.value == "saved_unclassified"
    assert bucket is ArtifactBucket.SAVED_UNCLASSIFIED

    from egp_document_classifier import summarize_artifact_evidence

    inv_zip = valid_zip(b"invitation bytes", name="invite.txt")
    validated = validate_artifact(inv_zip, file_name="invite.zip")
    summary = summarize_artifact_evidence(
        documents=[
            {
                "file_name": "invite.zip",
                "file_bytes": inv_zip,
                "source_label": "invite.zip",
                "parent_section_label": "ประกาศเชิญชวน",
                "source_status_text": "ประกาศเชิญชวน",
                "source_page_text": "เอกสารประกวดราคา TOR",
                "sha256": validated.sha256,
            }
        ]
    )
    assert summary.artifact_bucket is ArtifactBucket.SAVED_UNCLASSIFIED
    assert summary.has_invitation is True
    assert summary.has_pricing is False
    assert summary.has_final_tor is False
    assert summary.valid_file_count == 1


# ---------------------------------------------------------------------------
# T5: Explicit verified final TOR with generic child filename -> promotes
# ---------------------------------------------------------------------------


def test_t5_explicit_verified_final_tor_generic_child_promotes(tmp_path: Path) -> None:
    tor_zip = valid_zip(b"verified final tor content", name="tor.txt")
    page_holder: list[_FakePage] = []

    def _trigger_download() -> None:
        page_holder[0].emit(
            "download",
            _FakeDownload(suggested_filename="1.zip", payload=tor_zip),
        )

    btn = _FakeButton(on_click=_trigger_download)
    modal = _FakeModal(
        headers=["ลำดับ", "ชื่อไฟล์", "ดาวน์โหลด"],
        rows=[_FakeRow([_FakeCell("1"), _FakeCell("1.zip"), _FakeCell("", btn)])],
        title="เอกสารประกวดราคา",
    )
    page = _FakePage(modals=[modal])
    page_holder.append(page)

    downloaded = _download_documents_from_current_view(
        page,
        include_label=lambda _label: True,
        source_doc_label="เอกสารประกวดราคา",
        document_context={
            "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
            "source_page_text": "",
            "project_state": ProjectState.OPEN_INVITATION.value,
        },
        parent_obligation_key="target:1",
    )
    assert len(downloaded) == 1
    assert downloaded[0].get("parent_section_label") == "เอกสารประกวดราคา"
    assert downloaded[0].get("observed_phase_context") == "final"

    _, project_repo, doc_repo, _, completion_repo, coordinator = _create_sqlite_stack(
        tmp_path, "t5.sqlite3"
    )
    project = _make_project(project_repo, project_number="69120000005")
    execution = coordinator.execute_capture(
        tenant_id=TENANT_A,
        project_id=project.id,
        operation_key="t5-final-tor-generic-zip",
        origin="worker",
        downloaded_documents=downloaded,
        source_status_text="หนังสือเชิญชวน/ประกาศเชิญชวน",
        project_state=ProjectState.OPEN_INVITATION.value,
        allow_promotion=True,
    )
    assert execution.operation.status is CaptureCompletionStatus.COMPLETED
    assert execution.promoted is True
    stored = execution.stored_documents[0].document
    assert stored.document_type is DocumentType.TOR
    assert stored.document_phase is DocumentPhase.FINAL
    refreshed = project_repo.get_project(tenant_id=TENANT_A, project_id=project.id)
    assert refreshed is not None
    assert refreshed.project_state is ProjectState.TOR_DOWNLOADED
    assert (
        doc_repo.get_artifact_bucket(TENANT_A, project.id)
        is ArtifactBucket.FINAL_TOR_DOWNLOADED
    )

    exported = _export_rows_by_number(
        project_repo=project_repo,
        document_repo=doc_repo,
        capture_completion_repo=completion_repo,
        tenant_id=TENANT_A,
    )
    assert exported["69120000005"]["artifact_bucket"] == "final_tor_downloaded"
    assert exported["69120000005"]["tor_downloaded"] == "Yes"


# ---------------------------------------------------------------------------
# T6: Type conflict, phase conflict, promotion guard, intermediate modal & backfill
# ---------------------------------------------------------------------------


def test_t6_conflicts_promotion_guard_and_backfill_eligibility(tmp_path: Path) -> None:
    # (c) _compute_promotion_eligible must NOT promote via labels= when canonical phase is draft
    _, project_repo, doc_repo, _, completion_repo, coordinator = _create_sqlite_stack(
        tmp_path, "t6.sqlite3"
    )
    draft_pdf = valid_pdf("draft bytes")
    validated = validate_artifact(draft_pdf, file_name="doc.pdf")
    prepared = _PreparedArtifact(
        obligation=CaptureObligationInput(
            obligation_key="target:0",
            target_key="ร่างเอกสารประกวดราคา",
            required=True,
            target_status="valid",
            expected_sha256=validated.sha256,
            expected_size_bytes=validated.size_bytes,
            expected_format=validated.format,
            expected_file_name="doc.pdf",
            expected_document_type=DocumentType.TOR,
            expected_document_phase=DocumentPhase.PUBLIC_HEARING,
        ),
        file_name="doc.pdf",
        file_bytes=draft_pdf,
        source_label="เอกสารประกวดราคา",
        source_status_text="ประกาศเชิญชวน",
        source_page_text="",
        project_state=ProjectState.OPEN_INVITATION.value,
        document_type=DocumentType.TOR,
        document_phase=DocumentPhase.PUBLIC_HEARING,
    )
    seen_bucket_kwargs: list[dict[str, object]] = []
    real_derive = derive_artifact_bucket

    def _spy_derive(**kwargs):
        seen_bucket_kwargs.append(dict(kwargs))
        return real_derive(**kwargs)

    with patch(
        "egp_domain.capture_completion.derive_artifact_bucket", side_effect=_spy_derive
    ):
        assert (
            coordinator._compute_promotion_eligible(
                allow_promotion=True,
                collection_complete=True,
                prepared_by_key={"target:0": prepared},
            )
            is False
        )
    assert seen_bucket_kwargs and "labels" not in seen_bucket_kwargs[0]

    # (a) Type conflict: parent pricing vs child TOR -> (OTHER, UNKNOWN), conflicting
    from egp_document_classifier.classifier import classify_document_details

    type_conflict = classify_document_details(
        label="เอกสารประกวดราคา.pdf",
        parent_section_label="ประกาศราคากลาง",
        file_name="เอกสารประกวดราคา.pdf",
    )
    assert type_conflict.document_type is DocumentType.OTHER
    assert type_conflict.document_phase is DocumentPhase.UNKNOWN
    assert type_conflict.provenance_scope == "conflicting"
    assert type_conflict.conflict_reasons

    # (b) Phase conflict: draft parent + observed_phase_context="final" -> (TOR, UNKNOWN)
    phase_conflict = classify_document_details(
        label="1.zip",
        parent_section_label="ร่างเอกสารประกวดราคา",
        observed_phase_context="final",
        file_name="1.zip",
    )
    assert phase_conflict.document_type is DocumentType.TOR
    assert phase_conflict.document_phase is DocumentPhase.UNKNOWN
    assert phase_conflict.provenance_scope == "conflicting"
    assert "conflicting_phase_context" in phase_conflict.conflict_reasons

    # Conflicting (TOR, UNKNOWN) MUST NOT suppress backfill eligibility (B17)
    db_url = f"sqlite+pysqlite:///{tmp_path / 't6-backfill.sqlite3'}"
    bf_proj_repo = SqlProjectRepository(database_url=db_url, bootstrap_schema=True)
    bf_doc_repo = SqlDocumentRepository(
        database_url=db_url,
        artifact_store=LocalArtifactStore(tmp_path / "t6-bf-artifacts"),
        bootstrap_schema=False,
    )
    bf_prof_repo = create_profile_repository(database_url=db_url, bootstrap_schema=True)
    bf_cap_repo = SqlDocumentCaptureAttemptRepository(
        database_url=db_url, bootstrap_schema=True
    )
    bf_prof_repo.create_profile(
        tenant_id=TENANT_A,
        name="Backfill Watch",
        profile_type="custom",
        is_active=True,
        max_pages_per_keyword=3,
        close_consulting_after_days=30,
        close_stale_after_days=45,
        keywords=["test"],
    )
    bf_project = _make_project(
        bf_proj_repo,
        project_number="69120000006",
        project_state=ProjectState.OPEN_INVITATION,
    )
    stored_conflict = bf_doc_repo.store_document(
        tenant_id=TENANT_A,
        project_id=bf_project.id,
        file_name="1.zip",
        file_bytes=valid_zip(b"conflicting tor", name="1.txt"),
        source_label="1.zip",
        source_status_text="ประกาศเชิญชวน",
        parent_section_label="ร่างเอกสารประกวดราคา",
        observed_phase_context="final",
    )
    assert stored_conflict.document.document_type is DocumentType.TOR
    assert stored_conflict.document.document_phase is DocumentPhase.UNKNOWN
    candidates = bf_cap_repo.list_due_backfill_candidates(now=NOW, limit=10)
    assert any(c.project_id == bf_project.id for c in candidates)

    # (d) Final parent opening intermediate draft modal -> observed_phase_context == "conflicting"
    nested_bytes = valid_zip(b"intermediate draft modal bytes", name="inner.txt")
    page_holder: list[_FakePage] = []

    def _download_inner() -> None:
        page_holder[0].emit(
            "download",
            _FakeDownload(suggested_filename="1.zip", payload=nested_bytes),
        )

    inner_btn = _FakeButton(on_click=_download_inner)
    inner_modal = _FakeModal(
        headers=["ลำดับ", "ชื่อไฟล์", "ดาวน์โหลด"],
        rows=[_FakeRow([_FakeCell("1"), _FakeCell("1.zip"), _FakeCell("", inner_btn)])],
        title="ร่างเอกสารประกวดราคา",
        visible=False,
    )

    def _open_inner() -> None:
        outer_modal._visible = False
        inner_modal._visible = True

    outer_btn = _FakeButton(on_click=_open_inner)
    outer_modal = _FakeModal(
        headers=["ลำดับ", "ชื่อไฟล์", "ดาวน์โหลด"],
        rows=[
            _FakeRow(
                [
                    _FakeCell("1"),
                    _FakeCell("ร่างเอกสารประกวดราคา (เพิ่มเติม)"),
                    _FakeCell("", outer_btn),
                ]
            )
        ],
        title="เอกสารประกวดราคา",
        visible=True,
    )
    page = _FakePage(modals=[outer_modal, inner_modal])
    page_holder.append(page)

    nested_docs = _download_documents_from_current_view(
        page,
        include_label=lambda _label: True,
        source_doc_label="เอกสารประกวดราคา",
        document_context={"source_status_text": "ประกาศเชิญชวน"},
        parent_obligation_key="target:1",
    )
    assert len(nested_docs) == 1
    assert nested_docs[0].get("observed_phase_context") == "conflicting"
    classified_nested = classify_document(
        label=str(nested_docs[0].get("source_label") or ""),
        file_name=str(nested_docs[0].get("file_name") or ""),
        parent_section_label=str(nested_docs[0].get("parent_section_label") or ""),
        source_target_key=str(nested_docs[0].get("source_target_key") or ""),
        observed_phase_context=str(
            nested_docs[0].get("observed_phase_context") or "unknown"
        ),
    )
    assert classified_nested == (DocumentType.TOR, DocumentPhase.UNKNOWN)

    # (e) Intermediate pricing, invitation, and hearing-only modals under final TOR MUST NOT yield FINAL
    for modal_title, expected_type, expected_phase in (
        ("ประกาศราคากลาง", DocumentType.OTHER, DocumentPhase.UNKNOWN),
        ("ประกาศเชิญชวน", DocumentType.OTHER, DocumentPhase.UNKNOWN),
        ("รับฟังความคิดเห็น", DocumentType.TOR, DocumentPhase.UNKNOWN),
    ):
        inter_holder: list[_FakePage] = []

        def _dl_inter(holder=inter_holder) -> None:
            holder[0].emit(
                "download",
                _FakeDownload(
                    suggested_filename="1.zip",
                    payload=valid_zip(f"inter-{modal_title}".encode(), name="i.txt"),
                ),
            )

        inter_btn = _FakeButton(on_click=_dl_inter)
        inter_modal = _FakeModal(
            headers=["ลำดับ", "ชื่อไฟล์", "ดาวน์โหลด"],
            rows=[
                _FakeRow([_FakeCell("1"), _FakeCell("1.zip"), _FakeCell("", inter_btn)])
            ],
            title=modal_title,
            visible=True,
        )
        inter_page = _FakePage(modals=[inter_modal])
        inter_holder.append(inter_page)
        inter_docs = _download_documents_from_current_view(
            inter_page,
            include_label=lambda _label: True,
            source_doc_label="เอกสารประกวดราคา",
            document_context={
                "parent_section_label": "เอกสารประกวดราคา",
                "observed_phase_context": "final",
                "source_status_text": "ประกาศเชิญชวน",
            },
        )
        assert len(inter_docs) == 1
        assert classify_document(
            label=str(inter_docs[0].get("source_label") or ""),
            file_name=str(inter_docs[0].get("file_name") or ""),
            parent_section_label=str(inter_docs[0].get("parent_section_label") or ""),
            source_target_key=str(inter_docs[0].get("source_target_key") or ""),
            observed_phase_context=str(
                inter_docs[0].get("observed_phase_context") or "unknown"
            ),
        ) == (expected_type, expected_phase), (
            f"intermediate modal failed: {modal_title}"
        )


# ---------------------------------------------------------------------------
# T7: Mixed valid+failed, multi-reference identical bytes, same-name/diff-bytes & index remapping
# ---------------------------------------------------------------------------


def test_t7_mixed_outcomes_multi_ref_dedupe_and_index_remapping(
    monkeypatch, tmp_path: Path
) -> None:
    shared_zip = valid_zip(b"identical payload bytes", name="payload.txt")
    diff_zip = valid_zip(b"different payload bytes", name="payload.txt")

    # (c) Index remapping when invalid artifact precedes valid artifact
    bad_item = {
        "file_name": "bad.pdf",
        "file_bytes": b"not-a-pdf",
        "source_label": "bad",
    }
    good_item = {
        "file_name": "good.zip",
        "file_bytes": shared_zip,
        "source_label": "1.zip",
    }
    remapped = DocumentCollectionResult(
        artifacts=(bad_item, good_item),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="target:0",
                target_key="t0",
                status="failed",
                required=True,
                reason="invalid_input",
            ),
            DocumentTargetOutcome(
                obligation_key="target:1",
                target_key="t1",
                status="valid",
                required=True,
                artifact_index=1,
            ),
        ),
    )
    assert len(remapped.artifacts) == 1
    assert remapped.target_outcomes[1].artifact_index == 0
    assert remapped.is_complete is False

    # Non-valid outcome must reject non-None artifact_index
    with pytest.raises(ValueError, match="invalid_document_collection_outcome"):
        DocumentTargetOutcome(
            obligation_key="target:bad",
            status="failed",
            required=True,
            reason="boom",
            artifact_index=0,
        )

    # (a) Valid unknown ZIP + failed required target -> coordinator fails, zero promotion
    _, project_repo, _, _, _, coordinator = _create_sqlite_stack(tmp_path, "t7.sqlite3")
    project = _make_project(project_repo, project_number="69120000007")
    mixed_collection = DocumentCollectionResult(
        artifacts=(good_item,),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="target:0",
                target_key="ประกาศราคากลาง",
                status="valid",
                required=True,
                artifact_index=0,
            ),
            DocumentTargetOutcome(
                obligation_key="target:1",
                target_key="เอกสารประกวดราคา",
                status="failed",
                required=True,
                reason="timeout",
            ),
        ),
    )
    execution = coordinator.execute_capture(
        tenant_id=TENANT_A,
        project_id=project.id,
        operation_key="t7-mixed",
        origin="worker",
        downloaded_documents=mixed_collection,
        allow_promotion=True,
    )
    assert execution.operation.status is CaptureCompletionStatus.FAILED
    assert execution.promoted is False

    # (b) Identical 1.zip bytes under draft TOR and pricing (both orders) + same-name diff-bytes
    for order in (
        ("ร่างเอกสารประกวดราคา", "ประกาศราคากลาง"),
        ("ประกาศราคากลาง", "ร่างเอกสารประกวดราคา"),
    ):

        def _fake_download_one(page, target_doc, **kwargs):  # noqa: ARG001
            if target_doc == order[0]:
                return [
                    {
                        "file_name": "1.zip",
                        "file_bytes": shared_zip,
                        "source_label": "1.zip",
                        "parent_section_label": order[0],
                        "source_target_key": order[0],
                        "observed_phase_context": (
                            "draft" if "ร่าง" in order[0] else "unknown"
                        ),
                    },
                    {
                        "file_name": "1.zip",
                        "file_bytes": diff_zip,
                        "source_label": "1.zip",
                        "parent_section_label": order[0],
                        "source_target_key": order[0],
                        "observed_phase_context": (
                            "draft" if "ร่าง" in order[0] else "unknown"
                        ),
                    },
                ]
            if target_doc == order[1]:
                return [
                    {
                        "file_name": "1.zip",
                        "file_bytes": shared_zip,
                        "source_label": "1.zip",
                        "parent_section_label": order[1],
                        "source_target_key": order[1],
                        "observed_phase_context": (
                            "draft" if "ร่าง" in order[1] else "unknown"
                        ),
                    }
                ]
            return []

        monkeypatch.setattr(
            "egp_worker.browser_downloads._download_one_document", _fake_download_one
        )
        monkeypatch.setattr(
            "egp_worker.browser_downloads.DOCS_TO_DOWNLOAD",
            [order[0], order[1]],
        )
        collected = collect_downloaded_documents(_FakePage())
        assert len(collected.artifacts) == 3
        sections = {art.parent_section_label for art in collected.artifacts}
        assert sections == {order[0], order[1]}

        from egp_document_classifier import summarize_artifact_evidence

        shared_only = [
            art.to_dict() for art in collected.artifacts if art.file_bytes == shared_zip
        ]
        summary = summarize_artifact_evidence(documents=shared_only)
        assert summary.source_reference_count == 2
        assert summary.distinct_digest_count == 1
        assert summary.has_draft_tor is True
        assert summary.has_pricing is True


# ---------------------------------------------------------------------------
# T8: Legacy envelope replay in discover & close_check (with/without bytes)
# ---------------------------------------------------------------------------


def test_t8_replay_reconstruction_fails_closed_in_discover_and_close_check(
    tmp_path: Path,
) -> None:
    # (a) Legacy dict without provenance keys keeps backward-compatible _task_safe_payload
    legacy_safe = _task_safe_payload(
        {
            "keyword": "analytics",
            "downloaded_documents": [
                {
                    "file_name": "a.pdf",
                    "file_bytes": valid_pdf("legacy"),
                    "source_label": "ประกาศราคากลาง",
                    "source_status_text": "ประกาศราคากลาง",
                    "source_page_text": "",
                    "project_state": "open_invitation",
                }
            ],
        }
    )
    assert legacy_safe["downloaded_documents"] == [
        {
            "file_name": "a.pdf",
            "source_label": "ประกาศราคากลาง",
            "source_status_text": "ประกาศราคากลาง",
            "source_page_text": "",
            "project_state": "open_invitation",
        }
    ]

    # (b) Plain-list replay with valid final TOR + document_collection_status="failed"
    # MUST fail closed in BOTH discover and close_check (zero false promotion)
    tor_pdf = valid_pdf("final tor replay")
    db_url = f"sqlite+pysqlite:///{tmp_path / 't8.sqlite3'}"
    SqlRunRepository(database_url=db_url, bootstrap_schema=True)
    project_repo = SqlProjectRepository(database_url=db_url, bootstrap_schema=True)
    create_document_repository(
        database_url=db_url,
        artifact_root=tmp_path / "t8-artifacts",
        bootstrap_schema=True,
    )
    SqlAuditRepository(database_url=db_url, bootstrap_schema=True)
    SqlCaptureCompletionRepository(database_url=db_url, bootstrap_schema=True)

    from datetime import date, timedelta
    from sqlalchemy import text

    from egp_domain.project_ingest import ProjectIngestService
    from egp_worker.project_event_sink import ServiceBackedProjectEventSink

    today = date.today()
    with project_repo._engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO billing_records (
                    id, tenant_id, record_number, plan_code, status,
                    billing_period_start, billing_period_end, currency,
                    amount_due, created_at, updated_at
                ) VALUES (
                    'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', :tenant_id, 'INV-T8',
                    'monthly_membership', 'paid', :start, :end, 'THB',
                    '1500.00', :now, :now
                )
                """
            ),
            {
                "tenant_id": TENANT_A,
                "start": (today - timedelta(days=1)).isoformat(),
                "end": (today + timedelta(days=29)).isoformat(),
                "now": NOW.isoformat(),
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO billing_subscriptions (
                    id, tenant_id, billing_record_id, plan_code, status,
                    billing_period_start, billing_period_end, keyword_limit,
                    activated_at, created_at, updated_at
                ) VALUES (
                    'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', :tenant_id,
                    'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'monthly_membership',
                    'active', :start, :end, 10, :now, :now, :now
                )
                """
            ),
            {
                "tenant_id": TENANT_A,
                "start": (today - timedelta(days=1)).isoformat(),
                "end": (today + timedelta(days=29)).isoformat(),
                "now": NOW.isoformat(),
            },
        )
    create_profile_repository(
        database_url=db_url, bootstrap_schema=True
    ).create_profile(
        tenant_id=TENANT_A,
        name="T8 Profile",
        profile_type="custom",
        is_active=True,
        max_pages_per_keyword=3,
        close_consulting_after_days=30,
        close_stale_after_days=45,
        keywords=["test"],
    )

    sink = ServiceBackedProjectEventSink(ProjectIngestService(project_repo))
    discover_result = run_discover_workflow(
        database_url=db_url,
        tenant_id=TENANT_A,
        keyword="test",
        project_event_sink=sink,
        artifact_root=tmp_path / "t8-artifacts",
        discovered_projects=[
            {
                "keyword": "test",
                "project_number": "69120000008",
                "project_name": "โครงการ replay discover",
                "organization_name": "กรมตัวอย่าง",
                "project_state": ProjectState.OPEN_INVITATION.value,
                "source_status_text": "ประกาศเชิญชวน",
                "document_collection_status": "failed",
                "document_collection_reason": "sibling_target_failed",
                "document_collection_targets": [
                    {
                        "obligation_key": "target:0",
                        "target_key": "เอกสารประกวดราคา",
                        "status": "valid",
                        "required": True,
                        "artifact_index": 0,
                    },
                    {
                        "obligation_key": "target:1",
                        "target_key": "ประกาศราคากลาง",
                        "status": "failed",
                        "required": True,
                        "reason": "timeout",
                    },
                ],
                "downloaded_documents": [
                    {
                        "file_name": "tor.pdf",
                        "file_bytes": tor_pdf,
                        "source_label": "เอกสารประกวดราคา",
                        "source_status_text": "ประกาศเชิญชวน",
                    }
                ],
            }
        ],
    )
    disc_project = project_repo.get_project(
        tenant_id=TENANT_A, project_id=discover_result.projects[0].id
    )
    assert disc_project is not None
    assert disc_project.project_state is ProjectState.OPEN_INVITATION
    completion_repo = SqlCaptureCompletionRepository(
        database_url=db_url, bootstrap_schema=False
    )
    disc_op = completion_repo.get_latest_operation_for_project(
        tenant_id=TENANT_A, project_id=disc_project.id
    )
    assert disc_op is not None
    assert disc_op.status is CaptureCompletionStatus.FAILED

    # Now test close_check with plain-list failed replay
    cc_project = _make_project(project_repo, project_number="69120000088")
    run_close_check_workflow(
        database_url=db_url,
        tenant_id=TENANT_A,
        project_event_sink=sink,
        artifact_root=tmp_path / "t8-artifacts",
        observations=[
            {
                "project_id": cc_project.id,
                "source_status_text": "ประกาศเชิญชวน",
                "document_collection_status": "failed",
                "document_collection_reason": "sibling_target_failed",
                "downloaded_documents": [
                    {
                        "file_name": "tor.pdf",
                        "file_bytes": tor_pdf,
                        "source_label": "เอกสารประกวดราคา",
                        "source_status_text": "ประกาศเชิญชวน",
                    }
                ],
            }
        ],
    )
    refreshed_cc = project_repo.get_project(
        tenant_id=TENANT_A, project_id=cc_project.id
    )
    assert refreshed_cc is not None
    assert refreshed_cc.project_state is ProjectState.OPEN_INVITATION
    cc_op = completion_repo.get_latest_operation_for_project(
        tenant_id=TENANT_A, project_id=cc_project.id
    )
    assert cc_op is not None
    assert cc_op.status is CaptureCompletionStatus.FAILED

    # (c) Metadata-only snapshot + contradictory typed collection + snapshot-only failure +
    # draft target metadata + malformed indices + absent+required + key collisions
    from egp_worker.workflows.document_ingest import reconstruct_collection_for_ingest

    metadata_only = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": [
                {
                    "file_name": "tor.pdf",
                    "source_label": "เอกสารประกวดราคา",
                    "source_status_text": "ประกาศเชิญชวน",
                }
            ]
        }
    )
    assert isinstance(metadata_only, DocumentCollectionResult)
    assert metadata_only.is_complete is False
    assert len(metadata_only.artifacts) == 0

    validated_tor = validate_artifact(tor_pdf, file_name="tor.pdf")
    typed_ok = DocumentCollectionResult(
        artifacts=(
            CapturedArtifact(
                file_name="tor.pdf",
                file_bytes=tor_pdf,
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
                source_page_text="",
                project_state=ProjectState.OPEN_INVITATION.value,
                sha256=validated_tor.sha256,
                size_bytes=validated_tor.size_bytes,
                verified_format=validated_tor.format,
            ),
        ),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="target:0",
                target_key="เอกสารประกวดราคา",
                status="valid",
                required=True,
                artifact_index=0,
            ),
        ),
    )
    reconciled_timeout = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": typed_ok,
            "document_collection_status": "timeout",
            "document_collection_reason": "outer_timeout",
        }
    )
    assert isinstance(reconciled_timeout, DocumentCollectionResult)
    assert reconciled_timeout.status == "timeout"
    assert reconciled_timeout.is_complete is False

    snap_fail = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": [
                {
                    "file_name": "tor.pdf",
                    "file_bytes": tor_pdf,
                    "source_label": "เอกสารประกวดราคา",
                }
            ],
            "raw_snapshot": {"document_collection_status": "failed"},
        }
    )
    assert isinstance(snap_fail, DocumentCollectionResult)
    assert snap_fail.is_complete is False

    draft_target_replay = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": [
                {"file_name": "1.pdf", "file_bytes": tor_pdf, "source_label": "1.pdf"}
            ],
            "document_collection_targets": [
                {
                    "obligation_key": "replay:item:0",
                    "target_key": "ร่างเอกสารประกวดราคา",
                    "status": "valid",
                    "required": True,
                    "artifact_index": 0,
                }
            ],
        }
    )
    assert isinstance(draft_target_replay, DocumentCollectionResult)
    assert draft_target_replay.target_outcomes[0].target_key == "ร่างเอกสารประกวดราคา"

    # Key collision + failed-only target still retains valid sibling artifact and never crashes
    collision_fail = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": [
                {
                    "file_name": "tor.pdf",
                    "file_bytes": tor_pdf,
                    "source_label": "เอกสารประกวดราคา",
                }
            ],
            "document_collection_status": "timeout",
            "document_collection_targets": [
                {
                    "obligation_key": "replay:item:0",
                    "target_key": "ประกาศราคากลาง",
                    "status": "failed",
                    "required": True,
                    "reason": "boom",
                },
                {
                    "obligation_key": "bad:absent",
                    "target_key": "x",
                    "status": "absent",
                    "required": True,
                },
                {
                    "obligation_key": "bad:idx",
                    "target_key": "y",
                    "status": "valid",
                    "required": True,
                    "artifact_index": 99,
                },
            ],
        }
    )
    assert isinstance(collision_fail, DocumentCollectionResult)
    assert collision_fail.is_complete is False
    assert len(collision_fail.artifacts) == 1
    assert any(
        o.status == "valid" and o.artifact_index == 0
        for o in collision_fail.target_outcomes
    )
    assert any(
        o.obligation_key == "bad:absent" and o.status == "failed"
        for o in collision_fail.target_outcomes
    )
    assert any(
        o.obligation_key == "bad:idx"
        and o.status == "invalid"
        and o.artifact_index is None
        for o in collision_fail.target_outcomes
    )


# ---------------------------------------------------------------------------
# T9: Security sanitization of provenance & snapshots
# ---------------------------------------------------------------------------


def test_t9_security_sanitization_blocks_urls_tokens_cookies_and_control_chars() -> (
    None
):
    unsafe_samples = (
        "https://process3.gprocurement.go.th/secret?token=abc",
        "data:text/html,<script>alert(1)</script>",
        "javascript:alert(1)",
        "//evil.example/path",
        "(//evil.example/path)",
        "a=//evil.example/path",
        "เอกสาร?token=secret123",
        "เอกสาร;jsessionid=DEADBEEF",
        "Authorization: Bearer supersecret",
        "Bearer eyJhbGciOiJIUzI1NiJ9",
        "Cookie: PHPSESSID=abc123",
        "token= supersecret",
        "ร่างtoken=supersecret",
        "refresh_token=supersecret",
        "เอกสาร\x00ควบคุม",
        "x" * 300,
    )
    # Sanitizers must strip all prohibited forms including protocol-relative delimiters and whitespace-separated secrets
    assert "supersecret" not in sanitize_evidence_text(
        "Authorization: Bearer supersecret"
    )
    assert "abc123" not in sanitize_evidence_text("Cookie: PHPSESSID=abc123")
    assert "javascript:" not in sanitize_evidence_text("javascript: alert(1)").lower()
    assert "data:" not in sanitize_evidence_text("data:text/html,hi").lower()
    assert "//evil.example" not in sanitize_evidence_text("(//evil.example/path)")
    assert "//evil.example" not in sanitize_evidence_text("a=//evil.example/path")
    assert "supersecret" not in sanitize_evidence_text("token= supersecret")
    assert "supersecret" not in sanitize_evidence_text("ร่างtoken=supersecret")
    assert "supersecret" not in sanitize_evidence_text("refresh_token=supersecret")

    # Preserves Thai/English section names AND guarantees sanitized output passes CapturedArtifact & acquisition_evidence
    from egp_crawler_core.document_collection import sanitize_provenance_text
    from egp_worker.browser_discovery import _document_snapshot_list
    from egp_worker.workflows.close_check import (
        _task_safe_payload as close_check_task_safe,
    )

    assert (
        sanitize_provenance_text("ร่างเอกสารประกวดราคา (TOR) https://e.go.th?token=1")
        == "ร่างเอกสารประกวดราคา (TOR)"
    )

    valid_bytes = valid_zip(b"clean bytes", name="clean.txt")
    validated = validate_artifact(valid_bytes, file_name="1.zip")
    for sample in unsafe_samples:
        with pytest.raises(ValueError):
            CapturedArtifact(
                file_name="1.zip",
                file_bytes=valid_bytes,
                source_label="1.zip",
                source_status_text="",
                source_page_text="",
                project_state=None,
                sha256=validated.sha256,
                size_bytes=validated.size_bytes,
                verified_format=validated.format,
                parent_section_label=sample,
            )
        # Sanitized output MUST construct valid CapturedArtifact and acquisition_evidence without raising
        cleaned_prov = sanitize_provenance_text(sample, maximum=256)
        cleaned_ev = sanitize_evidence_text(sample, maximum=128)
        art = CapturedArtifact(
            file_name="1.zip",
            file_bytes=valid_bytes,
            source_label="1.zip",
            source_status_text="",
            source_page_text="",
            project_state=None,
            sha256=validated.sha256,
            size_bytes=validated.size_bytes,
            verified_format=validated.format,
            parent_section_label=cleaned_prov,
        )
        col = DocumentCollectionResult(
            artifacts=(art,),
            acquisition_evidence=({"target_key": cleaned_ev},),
        )
        assert len(col.artifacts) == 1

    tainted_payload = {
        "document_collection_error": "boom https://egp.go.th?sid=ERR99 Bearer ERRTOK",
        "downloaded_documents": [
            {
                "file_name": "1.zip",
                "file_bytes": valid_bytes,
                "source_label": "Cookie: SENTINEL_LABEL",
                "source_page_text": "Bearer SENTINEL_PAGE",
                "parent_section_label": "ประกาศราคากลาง (//evil.example/p) Bearer tok123 https://egp.go.th?sid=9",
                "source_target_key": "ประกาศราคากลาง;jsessionid=xyz",
                "observed_phase_context": "unknown",
                "original_file_name": "1.zip?token=leak",
            }
        ],
        "raw_snapshot": {
            "downloaded_documents": [
                {
                    "file_name": "1.zip",
                    "source_label": "Cookie: SENTINEL_SNAP",
                    "original_file_name": "https://evil.example/nested.zip",
                }
            ]
        },
    }
    for sanitizer_fn in (_task_safe_payload, close_check_task_safe):
        dumped = json.dumps(sanitizer_fn(tainted_payload), ensure_ascii=False)
        for forbidden in (
            "tok123",
            "egp.go.th",
            "evil.example",
            "jsessionid",
            "token=leak",
            "sid=9",
            "SENTINEL_LABEL",
            "SENTINEL_PAGE",
            "SENTINEL_SNAP",
            "ERRTOK",
            "ERR99",
        ):
            assert forbidden not in dumped

    snap_dumped = json.dumps(
        _document_snapshot_list(tainted_payload["downloaded_documents"]),
        ensure_ascii=False,
    )
    assert "SENTINEL_LABEL" not in snap_dumped
    assert "SENTINEL_PAGE" not in snap_dumped
    assert "evil.example" not in snap_dumped


# ---------------------------------------------------------------------------
# T10: Doc-processor facade + worker CLI + doc-processor JSON CLI
# ---------------------------------------------------------------------------


def test_t10_doc_processor_and_worker_clis_forward_scoped_provenance(
    capsys, tmp_path: Path
) -> None:
    doc_main = importlib.import_module("main")
    zip_bytes = valid_zip(b"cli pricing bytes", name="boq.txt")

    # Doc-processor JSON CLI with pricing parent section and page-wide TOR text
    doc_main.main(
        json.dumps(
            {
                "file_name": "BOQ.zip",
                "file_bytes_hex": zip_bytes.hex(),
                "source_label": "BOQ.zip",
                "source_status_text": "ประกาศราคากลาง",
                "source_page_text": "เอกสารประกวดราคา TOR ขอบเขตของงาน",
                "parent_section_label": "ประกาศราคากลาง",
                "source_target_key": "ประกาศราคากลาง",
                "observed_phase_context": "unknown",
                "original_file_name": "BOQ.zip",
            }
        )
    )
    cli_output = json.loads(capsys.readouterr().out)
    assert cli_output["classification"]["document_type"] == DocumentType.MID_PRICE.value
    assert cli_output["classification"]["document_phase"] == DocumentPhase.UNKNOWN.value
    assert cli_output["classification"]["provenance_scope"] == "parent"

    # Worker CLI document_ingest with draft parent section and page-wide TOR text
    db_url = f"sqlite+pysqlite:///{tmp_path / 't10-worker.sqlite3'}"
    project_repo = SqlProjectRepository(database_url=db_url, bootstrap_schema=True)
    create_document_repository(
        database_url=db_url,
        artifact_root=tmp_path / "t10-artifacts",
        bootstrap_schema=True,
    )
    SqlAuditRepository(database_url=db_url, bootstrap_schema=True)
    SqlCaptureCompletionRepository(database_url=db_url, bootstrap_schema=True)
    project = _make_project(project_repo, project_number="69120000010")

    worker_res = run_worker_job(
        {
            "command": "document_ingest",
            "artifact_root": str(tmp_path / "t10-artifacts"),
            "database_url": db_url,
            "tenant_id": TENANT_A,
            "project_id": project.id,
            "file_name": "1.zip",
            "file_bytes_hex": zip_bytes.hex(),
            "source_label": "1.zip",
            "source_status_text": "ประกาศเชิญชวน",
            "source_page_text": "เอกสารประกวดราคา TOR",
            "parent_section_label": "ร่างเอกสารประกวดราคา",
            "source_target_key": "ร่างเอกสารประกวดราคา",
            "observed_phase_context": "draft",
            "original_file_name": "1.zip",
        }
    )
    assert worker_res["document_type"] == DocumentType.TOR.value
    assert worker_res["document_phase"] == DocumentPhase.PUBLIC_HEARING.value

    # Facade classify_artifact and DocumentProcessor.process_artifact
    classify_artifact = importlib.import_module(
        "egp_doc_processor.classification"
    ).classify_artifact
    processor = importlib.import_module(
        "egp_doc_processor.processor"
    ).build_document_processor()

    facade_res = classify_artifact(
        file_name="1.zip",
        source_label="1.zip",
        source_page_text="เอกสารประกวดราคา TOR",
        parent_section_label="ประกาศราคากลาง",
    )
    assert facade_res.document_type is DocumentType.MID_PRICE

    proc_res = processor.process_artifact(
        file_name="1.zip",
        file_bytes=zip_bytes,
        source_label="1.zip",
        source_page_text="เอกสารประกวดราคา TOR",
        parent_section_label="ร่างเอกสารประกวดราคา",
        observed_phase_context="draft",
    )
    assert proc_res["classification"]["document_type"] == DocumentType.TOR.value
    assert (
        proc_res["classification"]["document_phase"]
        == DocumentPhase.PUBLIC_HEARING.value
    )


# ---------------------------------------------------------------------------
# PostgreSQL 15 helper for T11, T12, T13
# ---------------------------------------------------------------------------


def _setup_pg15_db(repo_root: Path, db_name: str):
    if not postgres_binaries_available():
        pytest.skip("PostgreSQL 15 binaries are required for PG15 verification")
    cluster = TempPostgresCluster()
    cluster.__enter__()
    try:
        cluster.create_database(db_name)
        raw_pg_url = cluster.database_url(db_name)
        apply_migrations(
            database_url=raw_pg_url,
            migrations_dir=repo_root / "packages/db/src/migrations",
        )
        with connect(raw_pg_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO tenants (id, name, slug, plan_code, is_active)
                    VALUES (%s, 'Tenant A', 'tenant-a', 'monthly_membership', true),
                           (%s, 'Tenant B', 'tenant-b', 'monthly_membership', true)
                    """,
                    (TENANT_A, TENANT_B),
                )
            conn.commit()
        sa_url = raw_pg_url.replace("postgresql://", "postgresql+psycopg://", 1)
        return cluster, sa_url
    except Exception:
        cluster.__exit__(None, None, None)
        raise


# ---------------------------------------------------------------------------
# T11: Real PostgreSQL 15 end-to-end parity (coordinator -> DB -> API -> Excel)
# ---------------------------------------------------------------------------


def test_t11_pg15_end_to_end_parity_isolation_quarantine_and_supersession(
    repo_root: Path, tmp_path: Path
) -> None:
    cluster, sa_url = _setup_pg15_db(repo_root, "egp_pr_c3_t11")
    try:
        project_repo = SqlProjectRepository(database_url=sa_url, bootstrap_schema=False)
        doc_repo = create_document_repository(
            database_url=sa_url,
            artifact_root=tmp_path / "pg-t11-artifacts",
            bootstrap_schema=False,
        )
        audit_repo = SqlAuditRepository(database_url=sa_url, bootstrap_schema=False)
        completion_repo = SqlCaptureCompletionRepository(
            database_url=sa_url, bootstrap_schema=False
        )
        coordinator = CaptureCompletionCoordinator(
            document_repository=doc_repo,
            capture_completion_repository=completion_repo,
            project_repository=project_repo,
            audit_repository=audit_repo,
        )
        ingest_service = DocumentIngestService(
            doc_repo,
            project_repository=project_repo,
            capture_completion_repository=completion_repo,
            audit_repository=audit_repo,
            verified_artifact_serving_enforced=True,
        )

        # 1) Unknown ZIP
        p_unknown = _make_project(project_repo, project_number="69120001101")
        unknown_bytes = valid_zip(b"unknown zip pg15", name="u.txt")
        res_u = coordinator.execute_capture(
            tenant_id=TENANT_A,
            project_id=p_unknown.id,
            operation_key="pg-t11-unknown",
            origin="worker",
            downloaded_documents=[
                {
                    "file_name": "1.zip",
                    "file_bytes": unknown_bytes,
                    "source_label": "1.zip",
                    "source_status_text": "ประกาศเชิญชวน",
                    "source_page_text": "เอกสารประกวดราคา TOR",
                }
            ],
            allow_promotion=True,
        )
        assert res_u.promoted is False
        assert res_u.stored_documents[0].document.document_type is DocumentType.OTHER
        assert (
            doc_repo.get_artifact_bucket(TENANT_A, p_unknown.id)
            is ArtifactBucket.SAVED_UNCLASSIFIED
        )

        # 2) Draft generic ZIP
        p_draft = _make_project(project_repo, project_number="69120001102")
        draft_bytes = valid_zip(b"draft zip pg15", name="d.txt")
        res_d = coordinator.execute_capture(
            tenant_id=TENANT_A,
            project_id=p_draft.id,
            operation_key="pg-t11-draft",
            origin="worker",
            downloaded_documents=[
                {
                    "file_name": "1.zip",
                    "file_bytes": draft_bytes,
                    "source_label": "1.zip",
                    "parent_section_label": "ร่างเอกสารประกวดราคา",
                    "observed_phase_context": "draft",
                    "source_status_text": "ประกาศเชิญชวน",
                    "source_page_text": "เอกสารประกวดราคา TOR",
                }
            ],
            allow_promotion=True,
        )
        assert res_d.promoted is False
        assert res_d.stored_documents[0].document.document_type is DocumentType.TOR
        assert (
            res_d.stored_documents[0].document.document_phase
            is DocumentPhase.PUBLIC_HEARING
        )

        # 3) Pricing generic ZIP with page TOR text + supersession + quarantine check
        p_price = _make_project(project_repo, project_number="69120001103")
        price_v1 = valid_zip(b"pricing v1", name="boq.txt")
        price_v2 = valid_zip(b"pricing v2", name="boq.txt")
        res_p1 = coordinator.execute_capture(
            tenant_id=TENANT_A,
            project_id=p_price.id,
            operation_key="pg-t11-price-v1",
            origin="worker",
            downloaded_documents=[
                {
                    "file_name": "BOQ.zip",
                    "file_bytes": price_v1,
                    "source_label": "BOQ.zip",
                    "parent_section_label": "ประกาศราคากลาง",
                    "source_page_text": "เอกสารประกวดราคา TOR",
                }
            ],
            allow_promotion=True,
        )
        res_p2 = coordinator.execute_capture(
            tenant_id=TENANT_A,
            project_id=p_price.id,
            operation_key="pg-t11-price-v2",
            origin="worker",
            downloaded_documents=[
                {
                    "file_name": "BOQ.zip",
                    "file_bytes": price_v2,
                    "source_label": "BOQ.zip",
                    "parent_section_label": "ประกาศราคากลาง",
                    "source_page_text": "เอกสารประกวดราคา TOR",
                }
            ],
            allow_promotion=True,
        )
        assert res_p1.promoted is False and res_p2.promoted is False
        assert (
            res_p2.stored_documents[0].document.supersedes_document_id
            == res_p1.stored_documents[0].document.id
        )
        assert (
            doc_repo.get_artifact_bucket(TENANT_A, p_price.id)
            is ArtifactBucket.PRICING_ONLY
        )

        # 4) Explicit verified final generic ZIP -> promotes + API download + Tenant B isolation
        p_final = _make_project(project_repo, project_number="69120001104")
        final_bytes = valid_zip(b"final tor pg15", name="tor.txt")
        res_f = coordinator.execute_capture(
            tenant_id=TENANT_A,
            project_id=p_final.id,
            operation_key="pg-t11-final",
            origin="worker",
            downloaded_documents=[
                {
                    "file_name": "1.zip",
                    "file_bytes": final_bytes,
                    "source_label": "1.zip",
                    "parent_section_label": "เอกสารประกวดราคา",
                    "observed_phase_context": "final",
                    "source_status_text": "หนังสือเชิญชวน/ประกาศเชิญชวน",
                }
            ],
            allow_promotion=True,
        )
        assert res_f.promoted is True
        final_doc = res_f.stored_documents[0].document
        assert final_doc.document_type is DocumentType.TOR
        assert final_doc.document_phase is DocumentPhase.FINAL

        # API service list + download + Tenant B isolation
        listed_a = ingest_service.list_documents(
            tenant_id=TENANT_A, project_id=p_final.id
        )
        assert len(listed_a) == 1
        assert (
            ingest_service.list_documents(tenant_id=TENANT_B, project_id=p_final.id)
            == []
        )
        downloaded_a = ingest_service.download_document(
            tenant_id=TENANT_A, document_id=final_doc.id
        )
        assert downloaded_a.file_bytes == final_bytes
        with pytest.raises(KeyError):
            ingest_service.download_document(
                tenant_id=TENANT_B, document_id=final_doc.id
            )

        # Excel export parity across all 4 projects
        exported = _export_rows_by_number(
            project_repo=project_repo,
            document_repo=doc_repo,
            capture_completion_repo=completion_repo,
            tenant_id=TENANT_A,
        )
        assert exported["69120001101"]["artifact_bucket"] == "saved_unclassified"
        assert exported["69120001101"]["tor_downloaded"] == "No"
        assert exported["69120001102"]["tor_downloaded"] == "No"
        assert exported["69120001103"]["artifact_bucket"] == "pricing_only"
        assert exported["69120001103"]["tor_downloaded"] == "No"
        assert exported["69120001104"]["artifact_bucket"] == "final_tor_downloaded"
        assert exported["69120001104"]["tor_downloaded"] == "Yes"

        # Quarantine exclusion: quarantining unknown doc drops bucket back to NO_ARTIFACT_EVIDENCE
        with doc_repo._engine.begin() as conn:
            conn.execute(
                update(DOCUMENTS_TABLE)
                .where(DOCUMENTS_TABLE.c.id == res_u.stored_documents[0].document.id)
                .values(
                    artifact_verification_status=ArtifactVerificationStatus.QUARANTINED.value
                )
            )
        assert (
            doc_repo.get_artifact_bucket(TENANT_A, p_unknown.id)
            is ArtifactBucket.NO_ARTIFACT_EVIDENCE
        )
    finally:
        cluster.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# T12: Crash, replay, explicit-key conflict & recovery on PG15
# ---------------------------------------------------------------------------


def test_t12_pg15_crash_replay_conflict_and_recovery_preserves_classification(
    repo_root: Path, tmp_path: Path
) -> None:
    cluster, sa_url = _setup_pg15_db(repo_root, "egp_pr_c3_t12")
    try:
        project_repo = SqlProjectRepository(database_url=sa_url, bootstrap_schema=False)
        doc_repo = create_document_repository(
            database_url=sa_url,
            artifact_root=tmp_path / "pg-t12-artifacts",
            bootstrap_schema=False,
        )
        audit_repo = SqlAuditRepository(database_url=sa_url, bootstrap_schema=False)
        completion_repo = SqlCaptureCompletionRepository(
            database_url=sa_url, bootstrap_schema=False
        )
        coordinator = CaptureCompletionCoordinator(
            document_repository=doc_repo,
            capture_completion_repository=completion_repo,
            project_repository=project_repo,
            audit_repository=audit_repo,
        )
        project = _make_project(project_repo, project_number="69120001201")
        price_bytes = valid_zip(b"recovery pricing", name="boq.txt")
        unknown_bytes = valid_zip(b"recovery unknown", name="u.txt")
        batch = [
            {
                "file_name": "BOQ.zip",
                "file_bytes": price_bytes,
                "source_label": "BOQ.zip",
                "parent_section_label": "ประกาศราคากลาง",
                "source_page_text": "เอกสารประกวดราคา TOR",
            },
            {
                "file_name": "1.zip",
                "file_bytes": unknown_bytes,
                "source_label": "1.zip",
                "source_page_text": "เอกสารประกวดราคา TOR",
            },
        ]

        # Crash after_first_store, then deterministic replay completes cleanly
        def _crash_after_first(stage: str, _op) -> None:
            if stage == "after_first_store":
                raise RuntimeError("injected_crash_after_first_store")

        with pytest.raises(RuntimeError, match="injected_crash_after_first_store"):
            coordinator.execute_capture(
                tenant_id=TENANT_A,
                project_id=project.id,
                operation_key="pg-t12-op1",
                origin="worker",
                downloaded_documents=batch,
                lease_seconds=1.0,
                fault_hook=_crash_after_first,
            )

        replayed = coordinator.execute_capture(
            tenant_id=TENANT_A,
            project_id=project.id,
            operation_key="pg-t12-op1",
            origin="worker",
            downloaded_documents=batch,
            allow_backoff_bypass=True,
            now=datetime(2099, 1, 1, tzinfo=UTC),
        )
        assert replayed.operation.status is CaptureCompletionStatus.COMPLETED
        assert replayed.promoted is False

        # Explicit-key conflict rejection changing ONLY classification (identical batch cardinality & bytes)
        with pytest.raises(CaptureCompletionConflictError):
            coordinator.execute_capture(
                tenant_id=TENANT_A,
                project_id=project.id,
                operation_key="pg-t12-op1",
                origin="worker",
                downloaded_documents=[
                    {
                        "file_name": "BOQ.zip",
                        "file_bytes": price_bytes,
                        "source_label": "BOQ.zip",
                        "parent_section_label": "เอกสารประกวดราคา",
                        "source_page_text": "เอกสารประกวดราคา TOR",
                    },
                    {
                        "file_name": "1.zip",
                        "file_bytes": unknown_bytes,
                        "source_label": "1.zip",
                        "source_page_text": "เอกสารประกวดราคา TOR",
                    },
                ],
            )

        # Crash after_all_stored and recover via reconcile_pending_operations without reclassifying
        project2 = _make_project(project_repo, project_number="69120001202")

        def _crash_after_all(stage: str, _op) -> None:
            if stage == "after_all_stored":
                raise RuntimeError("injected_crash_after_all_stored")

        with pytest.raises(RuntimeError, match="injected_crash_after_all_stored"):
            coordinator.execute_capture(
                tenant_id=TENANT_A,
                project_id=project2.id,
                operation_key="pg-t12-op2",
                origin="worker",
                downloaded_documents=batch,
                lease_seconds=1.0,
                fault_hook=_crash_after_all,
            )

        reconciled = coordinator.reconcile_pending_operations(
            tenant_id=TENANT_A,
            now=datetime(2099, 1, 1, tzinfo=UTC),
        )
        assert reconciled.completed >= 1
        assert reconciled.promoted == 0
        stored_docs = doc_repo.list_documents(TENANT_A, project2.id)
        assert {d.document_type for d in stored_docs} == {
            DocumentType.MID_PRICE,
            DocumentType.OTHER,
        }
    finally:
        cluster.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# T13: Shared-key rollback blob protection on PG15 (B3)
# ---------------------------------------------------------------------------


def test_t13_pg15_shared_blob_rollback_does_not_delete_committed_blob(
    repo_root: Path, tmp_path: Path
) -> None:
    cluster, sa_url = _setup_pg15_db(repo_root, "egp_pr_c3_t13")
    try:
        project_repo = SqlProjectRepository(database_url=sa_url, bootstrap_schema=False)
        doc_repo = create_document_repository(
            database_url=sa_url,
            artifact_root=tmp_path / "pg-t13-artifacts",
            bootstrap_schema=False,
        )
        project = _make_project(project_repo, project_number="69120001301")
        shared_bytes = valid_zip(b"shared physical blob payload", name="shared.txt")

        first = doc_repo.store_document(
            tenant_id=TENANT_A,
            project_id=project.id,
            file_name="shared.zip",
            file_bytes=shared_bytes,
            source_label="ประกาศราคากลาง",
            source_status_text="ประกาศราคากลาง",
        )
        assert first.created is True
        assert first.document.document_type is DocumentType.MID_PRICE

        def _abort_callback(_conn, _doc, _created) -> None:
            raise RuntimeError("abort_second_write")

        with pytest.raises(RuntimeError, match="abort_second_write"):
            doc_repo.store_document(
                tenant_id=TENANT_A,
                project_id=project.id,
                file_name="shared.zip",
                file_bytes=shared_bytes,
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
                on_persisted_in_connection=_abort_callback,
            )

        # Previously committed MID_PRICE blob MUST still exist and pass verified readback!
        verified = doc_repo.get_verified_document_content(
            tenant_id=TENANT_A,
            document_id=first.document.id,
            enforce_verified=True,
        )
        assert verified.file_bytes == shared_bytes
    finally:
        cluster.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# T14: Concurrent, nested, callback, and build_document_record ContextVar isolation (B7)
# ---------------------------------------------------------------------------


def test_t14_contextvar_isolation_nested_callback_threads_and_single_call_patch(
    tmp_path: Path,
) -> None:
    repo = FilesystemDocumentRepository(tmp_path / "t14-repo")
    nested_repo = FilesystemDocumentRepository(tmp_path / "t14-nested-repo")
    draft_bytes = valid_zip(b"outer draft", name="d.txt")
    nested_bytes = valid_zip(b"nested unknown", name="n.txt")
    observed_in_callback: dict[str, object] = {}

    def _nested_callback(_conn, _stored_doc, _created) -> None:
        direct_rec = build_document_record(
            project_id="11111111-1111-4111-8111-111111111199",
            file_name="1.zip",
            file_bytes=nested_bytes,
            source_label="1.zip",
            source_status_text="ประกาศเชิญชวน",
            storage_key="k",
        )
        observed_in_callback["direct"] = (
            direct_rec.document_type,
            direct_rec.document_phase,
        )
        nested_res = nested_repo.store_document(
            tenant_id=TENANT_A,
            project_id="11111111-1111-4111-8111-111111111198",
            file_name="1.zip",
            file_bytes=nested_bytes,
            source_label="1.zip",
            source_status_text="ประกาศเชิญชวน",
        )
        observed_in_callback["nested"] = (
            nested_res.document.document_type,
            nested_res.document.document_phase,
        )

    outer = repo.store_document(
        tenant_id=TENANT_A,
        project_id="11111111-1111-4111-8111-111111111197",
        file_name="1.zip",
        file_bytes=draft_bytes,
        source_label="1.zip",
        source_status_text="ประกาศเชิญชวน",
        parent_section_label="ร่างเอกสารประกวดราคา",
        observed_phase_context="draft",
        on_persisted_in_connection=_nested_callback,
    )
    assert (outer.document.document_type, outer.document.document_phase) == (
        DocumentType.TOR,
        DocumentPhase.PUBLIC_HEARING,
    )
    assert observed_in_callback["direct"] == (DocumentType.OTHER, DocumentPhase.UNKNOWN)
    assert observed_in_callback["nested"] == (DocumentType.OTHER, DocumentPhase.UNKNOWN)

    # Callback exception must still reset ContextVar cleanly
    def _boom(_conn, _doc, _created) -> None:
        raise RuntimeError("boom_in_callback")

    with pytest.raises(RuntimeError, match="boom_in_callback"):
        repo.store_document(
            tenant_id=TENANT_A,
            project_id="11111111-1111-4111-8111-111111111196",
            file_name="1.zip",
            file_bytes=valid_zip(b"outer boom", name="b.txt"),
            source_label="1.zip",
            source_status_text="ประกาศเชิญชวน",
            parent_section_label="ประกาศราคากลาง",
            on_persisted_in_connection=_boom,
        )
    after_boom = build_document_record(
        project_id="11111111-1111-4111-8111-111111111195",
        file_name="1.zip",
        file_bytes=nested_bytes,
        source_label="1.zip",
        source_status_text="ประกาศเชิญชวน",
        storage_key="k2",
    )
    assert (after_boom.document_type, after_boom.document_phase) == (
        DocumentType.OTHER,
        DocumentPhase.UNKNOWN,
    )

    # Concurrent threads with distinct provenances must not cross-contaminate
    def _worker_store(idx: int) -> tuple[DocumentType, DocumentPhase]:
        thread_repo = FilesystemDocumentRepository(tmp_path / f"t14-thread-{idx}")
        is_price = idx % 2 == 0
        res = thread_repo.store_document(
            tenant_id=TENANT_A,
            project_id=f"11111111-1111-4111-8111-11111111{idx:04d}",
            file_name="1.zip",
            file_bytes=valid_zip(f"thread-{idx}".encode(), name="t.txt"),
            source_label="1.zip",
            source_status_text="ประกาศเชิญชวน",
            parent_section_label=(
                "ประกาศราคากลาง" if is_price else "ร่างเอกสารประกวดราคา"
            ),
            observed_phase_context="unknown" if is_price else "draft",
        )
        return (res.document.document_type, res.document.document_phase)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_worker_store, range(8)))
    for idx, pair in enumerate(results):
        expected = (
            (DocumentType.MID_PRICE, DocumentPhase.UNKNOWN)
            if idx % 2 == 0
            else (DocumentType.TOR, DocumentPhase.PUBLIC_HEARING)
        )
        assert pair == expected

    # Single-call patch compatibility on document_repo.classify_document
    with patch(
        "egp_db.repositories.document_repo.classify_document",
        return_value=(DocumentType.TOR, DocumentPhase.FINAL),
    ) as patched:
        repo.store_document(
            tenant_id=TENANT_A,
            project_id="11111111-1111-4111-8111-111111111190",
            file_name="patched.pdf",
            file_bytes=valid_pdf("patched"),
            source_label="1.zip",
            source_status_text="ประกาศเชิญชวน",
            parent_section_label="เอกสารประกวดราคา",
        )
    assert patched.call_count == 1


# ---------------------------------------------------------------------------
# T15: Blank cells (no synthetic "TOR"), ambiguous retry refusal & channel merge
# ---------------------------------------------------------------------------


def test_t15_blank_cells_no_synthetic_tor_ambiguous_retry_and_channel_merge() -> None:
    # (1) Blank nested row MUST NOT inject synthetic "TOR"
    blank_zip = valid_zip(b"unlabeled row bytes", name="u.txt")
    page_holder: list[_FakePage] = []

    def _trigger_blank() -> None:
        page_holder[0].emit(
            "download",
            _FakeDownload(suggested_filename="1.zip", payload=blank_zip),
        )

    btn = _FakeButton(on_click=_trigger_blank)
    modal = _FakeModal(
        headers=["ลำดับ", "ชื่อไฟล์", "ดาวน์โหลด"],
        rows=[_FakeRow([_FakeCell(""), _FakeCell(""), _FakeCell("", btn)])],
        title="",
    )
    page = _FakePage(modals=[modal])
    page_holder.append(page)

    downloaded = _download_documents_from_current_view(
        page,
        include_label=lambda _label: True,
        source_doc_label="",
        document_context={"source_status_text": "ประกาศเชิญชวน"},
    )
    assert len(downloaded) == 1
    assert downloaded[0]["source_label"] != "TOR"
    assert downloaded[0]["source_label"] == ""
    assert classify_document(
        label=str(downloaded[0]["source_label"]),
        file_name=str(downloaded[0]["file_name"]),
        parent_section_label=str(downloaded[0].get("parent_section_label") or ""),
        source_target_key=str(downloaded[0].get("source_target_key") or ""),
        observed_phase_context=str(
            downloaded[0].get("observed_phase_context") or "unknown"
        ),
    ) == (DocumentType.OTHER, DocumentPhase.UNKNOWN)

    # (2) Duplicate generic-label rows whose original control detaches MUST fail closed (None)
    detached_btn = _FakeButton(connected=False)
    sibling_btn_1 = _FakeButton(connected=True)
    sibling_btn_2 = _FakeButton(connected=True)
    retry_modal = _FakeModal(
        headers=["ลำดับ", "ชื่อไฟล์", "ดาวน์โหลด"],
        rows=[
            _FakeRow(
                [_FakeCell("10"), _FakeCell("1.zip"), _FakeCell("", sibling_btn_1)]
            ),
            _FakeRow(
                [_FakeCell("11"), _FakeCell("1.zip"), _FakeCell("", sibling_btn_2)]
            ),
        ],
    )
    retry_page = _FakePage(modals=[retry_modal])
    resolved = _resolve_child_row_control(
        retry_page,
        row_index=0,
        file_label="1.zip",
        row_signature="1 | 1.zip",
        initial_button=detached_btn,
        attempt_state=[1],
    )
    assert resolved is None

    # (3) Native + response same-digest arrival with COMPLEMENTARY provenance in both orders
    # (disabling _merge_same_digest_artifact MUST fail these assertions)
    merged_bytes = valid_zip(b"same digest channel bytes", name="spec.txt")
    validated = validate_artifact(merged_bytes, file_name="1.zip")
    native_art = CapturedArtifact(
        file_name="1.zip",
        file_bytes=merged_bytes,
        source_label="1.zip",
        source_status_text="ประกาศเชิญชวน",
        source_page_text="",
        project_state=None,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        verified_format=validated.format,
        parent_section_label="",
        source_target_key="",
        original_file_name="native_suggested.zip",
        observed_phase_context="unknown",
    )
    response_art = CapturedArtifact(
        file_name="1.zip",
        file_bytes=merged_bytes,
        source_label="1.zip",
        source_status_text="ประกาศเชิญชวน",
        source_page_text="",
        project_state=None,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        verified_format=validated.format,
        parent_section_label="ร่างเอกสารประกวดราคา",
        source_target_key="ร่างเอกสารประกวดราคา",
        original_file_name="response_disp.zip",
        observed_phase_context="draft",
    )
    attempt = AttemptIdentity(
        obligation_key="target:0:row:0",
        target_key="ร่างเอกสารประกวดราคา",
        attempt_id="target:0:row:0:a1",
        attempt_number=1,
    )
    obs_native = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="native_download",
        attribution="attributable",
        valid=True,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        file_name="1.zip",
        artifact=native_art,
    )
    obs_response = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="response",
        attribution="attributable",
        valid=True,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        file_name="1.zip",
        artifact=response_art,
    )
    res_ab = resolve_attempt_observations(attempt, [obs_native, obs_response])
    res_ba = resolve_attempt_observations(attempt, [obs_response, obs_native])
    assert res_ab.status == "valid" and res_ba.status == "valid"
    assert res_ab.artifacts[0] == res_ba.artifacts[0]
    assert res_ab.artifacts[0].original_file_name == "native_suggested.zip"
    assert res_ab.artifacts[0].parent_section_label == "ร่างเอกสารประกวดราคา"
    assert res_ab.artifacts[0].observed_phase_context == "draft"

    # Lower-priority response with draft filename vs native final context MUST surface conflict
    native_final = CapturedArtifact(
        file_name="1.zip",
        file_bytes=merged_bytes,
        source_label="1.zip",
        source_status_text="ประกาศเชิญชวน",
        source_page_text="",
        project_state=None,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        verified_format=validated.format,
        parent_section_label="เอกสารประกวดราคา",
        source_target_key="เอกสารประกวดราคา",
        original_file_name="1.zip",
        observed_phase_context="final",
    )
    response_draft_name = CapturedArtifact(
        file_name="1.zip",
        file_bytes=merged_bytes,
        source_label="1.zip",
        source_status_text="ประกาศเชิญชวน",
        source_page_text="",
        project_state=None,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        verified_format=validated.format,
        parent_section_label="เอกสารประกวดราคา",
        source_target_key="เอกสารประกวดราคา",
        original_file_name="ร่าง TOR.zip",
        observed_phase_context="unknown",
    )
    obs_nf = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="native_download",
        attribution="attributable",
        valid=True,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        file_name="1.zip",
        artifact=native_final,
    )
    obs_rd = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="response",
        attribution="attributable",
        valid=True,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        file_name="1.zip",
        artifact=response_draft_name,
    )
    conflict_ab = resolve_attempt_observations(attempt, [obs_nf, obs_rd])
    conflict_ba = resolve_attempt_observations(attempt, [obs_rd, obs_nf])
    assert conflict_ab.artifacts[0] == conflict_ba.artifacts[0]
    assert conflict_ab.artifacts[0].observed_phase_context == "conflicting"

    # Reversed same-channel observations with differing source_target_key MUST be arrival-order independent
    resp_tor = CapturedArtifact(
        file_name="1.zip",
        file_bytes=merged_bytes,
        source_label="1.zip",
        source_status_text="",
        source_page_text="",
        project_state=None,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        verified_format=validated.format,
        source_target_key="เอกสารประกวดราคา",
    )
    resp_price = CapturedArtifact(
        file_name="1.zip",
        file_bytes=merged_bytes,
        source_label="1.zip",
        source_status_text="",
        source_page_text="",
        project_state=None,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        verified_format=validated.format,
        source_target_key="ประกาศราคากลาง",
    )
    o_tor = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="response",
        attribution="attributable",
        valid=True,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        file_name="1.zip",
        artifact=resp_tor,
    )
    o_price = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="response",
        attribution="attributable",
        valid=True,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        file_name="1.zip",
        artifact=resp_price,
    )
    same_ch_ab = resolve_attempt_observations(attempt, [o_tor, o_price])
    same_ch_ba = resolve_attempt_observations(attempt, [o_price, o_tor])
    assert same_ch_ab.artifacts[0] == same_ch_ba.artifacts[0]
    assert classify_document(
        label=same_ch_ab.artifacts[0].source_label,
        source_target_key=same_ch_ab.artifacts[0].source_target_key,
    ) == (DocumentType.OTHER, DocumentPhase.UNKNOWN)


# ---------------------------------------------------------------------------
# QCHECK R1 Regressions (Non-streaming stores, concurrent PG15 rollback,
# tenant-scoped blob guard, evidence completeness, close-check projection)
# ---------------------------------------------------------------------------


def test_q1_non_streaming_supabase_and_minimal_store_readback_and_verification(
    tmp_path: Path,
) -> None:
    from egp_db.artifact_store import SupabaseArtifactStore

    class _FakeSupabaseBucket:
        def __init__(self) -> None:
            self.blobs: dict[str, bytes] = {}

        def upload(self, path: str, data: bytes, file_options=None):  # noqa: ARG002
            self.blobs[path] = data
            return {"path": path}

        def download(self, path: str) -> bytes:
            if path not in self.blobs:
                raise FileNotFoundError(path)
            return self.blobs[path]

        def remove(self, paths: list[str]) -> None:
            for p in paths:
                self.blobs.pop(p, None)

        def create_signed_url(self, path: str, expires_in: int) -> dict[str, str]:  # noqa: ARG002
            return {"signedURL": f"https://supabase.local/storage/{path}"}

    class _FakeSupabaseClient:
        def __init__(self) -> None:
            self.bucket = _FakeSupabaseBucket()

        @property
        def storage(self):
            return self

        def from_(self, _bucket_name: str):
            return self.bucket

    fake_client = _FakeSupabaseClient()
    supa_store = SupabaseArtifactStore(
        project_url="https://supabase.local",
        service_role_key="test-key",
        bucket="egp-artifacts",
        client=fake_client,
    )
    assert not hasattr(supa_store, "iter_bytes")

    db_url = f"sqlite+pysqlite:///{tmp_path / 'q1-supa.sqlite3'}"
    project_repo = SqlProjectRepository(database_url=db_url, bootstrap_schema=True)
    doc_repo = SqlDocumentRepository(
        database_url=db_url,
        artifact_store=supa_store,
        bootstrap_schema=True,
    )
    # Guard proxy MUST NOT expose iter_bytes when underlying SupabaseArtifactStore lacks it
    assert not hasattr(doc_repo._artifact_store, "iter_bytes")

    audit_repo = SqlAuditRepository(database_url=db_url, bootstrap_schema=True)
    completion_repo = SqlCaptureCompletionRepository(
        database_url=db_url, bootstrap_schema=True
    )
    coordinator = CaptureCompletionCoordinator(
        document_repository=doc_repo,
        capture_completion_repository=completion_repo,
        project_repository=project_repo,
        audit_repository=audit_repo,
    )
    ingest_service = DocumentIngestService(
        doc_repo,
        project_repository=project_repo,
        capture_completion_repository=completion_repo,
        audit_repository=audit_repo,
        verified_artifact_serving_enforced=True,
    )

    project = _make_project(project_repo, project_number="69120009001")
    tor_bytes = valid_pdf("supabase verified tor")
    execution = coordinator.execute_capture(
        tenant_id=TENANT_A,
        project_id=project.id,
        operation_key="q1-supa-op",
        origin="worker",
        downloaded_documents=[
            {
                "file_name": "tor.pdf",
                "file_bytes": tor_bytes,
                "source_label": "เอกสารประกวดราคา",
                "source_status_text": "ประกาศเชิญชวน",
            }
        ],
        allow_promotion=True,
    )
    assert execution.operation.status is CaptureCompletionStatus.COMPLETED
    assert execution.promoted is True
    doc_id = execution.stored_documents[0].document.id

    verified = doc_repo.get_verified_document_content(
        tenant_id=TENANT_A, document_id=doc_id, enforce_verified=True
    )
    assert verified.file_bytes == tor_bytes

    downloaded = ingest_service.download_document(
        tenant_id=TENANT_A, document_id=doc_id
    )
    assert downloaded.file_bytes == tor_bytes

    stream = ingest_service.iter_document_bytes(tenant_id=TENANT_A, document_id=doc_id)
    assert b"".join(stream.chunks) == tor_bytes


def test_q2_pg15_concurrent_shared_blob_rollback_and_tenant_isolation(
    repo_root: Path, tmp_path: Path
) -> None:
    import threading

    cluster, sa_url = _setup_pg15_db(repo_root, "egp_pr_c3_q2")
    try:
        project_repo = SqlProjectRepository(database_url=sa_url, bootstrap_schema=False)
        artifact_root = tmp_path / "pg-q2-artifacts"
        doc_repo_a = create_document_repository(
            database_url=sa_url, artifact_root=artifact_root, bootstrap_schema=False
        )
        doc_repo_b = create_document_repository(
            database_url=sa_url, artifact_root=artifact_root, bootstrap_schema=False
        )
        project = _make_project(project_repo, project_number="69120009002")
        shared_bytes = valid_zip(b"concurrent shared payload", name="shared.txt")

        start_barrier = threading.Barrier(2)
        results: dict[str, object] = {}

        def _writer_commit() -> None:
            start_barrier.wait(timeout=5)
            res = doc_repo_a.store_document(
                tenant_id=TENANT_A,
                project_id=project.id,
                file_name="shared.zip",
                file_bytes=shared_bytes,
                source_label="ประกาศราคากลาง",
                source_status_text="ประกาศราคากลาง",
            )
            results["committed"] = res.document.id

        def _writer_rollback() -> None:
            start_barrier.wait(timeout=5)
            try:
                doc_repo_b.store_document(
                    tenant_id=TENANT_A,
                    project_id=project.id,
                    file_name="shared.zip",
                    file_bytes=shared_bytes,
                    source_label="เอกสารประกวดราคา",
                    source_status_text="ประกาศเชิญชวน",
                    on_persisted_in_connection=lambda _c, _d, _cr: (
                        _ for _ in ()
                    ).throw(RuntimeError("concurrent_abort")),
                )
            except RuntimeError as exc:
                results["aborted"] = str(exc)

        t1 = threading.Thread(target=_writer_commit)
        t2 = threading.Thread(target=_writer_rollback)
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        assert results.get("aborted") == "concurrent_abort"
        committed_id = str(results["committed"])
        verified = doc_repo_a.get_verified_document_content(
            tenant_id=TENANT_A, document_id=committed_id, enforce_verified=True
        )
        assert verified.file_bytes == shared_bytes

        # Cross-tenant external provider key isolation: Tenant B referencing google_drive:shared-id
        # MUST NOT suppress Tenant A's rollback cleanup of Tenant A's unreferenced google_drive:shared-id.
        from egp_db.repositories.document_repo import _ReferenceGuardedArtifactStore

        deleted_keys: list[str] = []

        class _TrackingExternalStore:
            def put_bytes(self, *, key: str, data: bytes, content_type=None) -> str:  # noqa: ARG002
                return "shared-ext-id"

            def get_bytes(self, key: str) -> bytes:  # noqa: ARG002
                return shared_bytes

            def download_url(self, key: str, *, expires_in: int = 300) -> str:  # noqa: ARG002
                return "https://drive.google.com/file"

            def delete(self, key: str) -> None:
                deleted_keys.append(key)

        project_b = _make_project(
            project_repo, tenant_id=TENANT_B, project_number="69120009099"
        )
        with doc_repo_a._engine.begin() as conn:
            conn.execute(
                DOCUMENTS_TABLE.insert().values(
                    id="99999999-9999-4999-8999-999999999999",
                    tenant_id=TENANT_B,
                    project_id=project_b.id,
                    file_name="b.zip",
                    sha256="a" * 64,
                    storage_key="google_drive:shared-ext-id",
                    document_type="mid_price",
                    document_phase="unknown",
                    source_label="ประกาศราคากลาง",
                    source_status_text="ประกาศราคากลาง",
                    size_bytes=len(shared_bytes),
                    is_current=True,
                    created_at=NOW,
                )
            )
        guarded_a = _ReferenceGuardedArtifactStore(
            _TrackingExternalStore(),
            engine=doc_repo_a._engine,
            tenant_id=TENANT_A,
            provider="google_drive",
            encode_storage_key=lambda raw: f"google_drive:{raw}",
        )
        guarded_a.delete("shared-ext-id")
        assert deleted_keys == ["shared-ext-id"]
    finally:
        cluster.__exit__(None, None, None)


def test_q8_summarize_artifact_evidence_and_raw_mapping_validation(
    tmp_path: Path,
) -> None:
    from egp_document_classifier import summarize_artifact_evidence

    # Invalid PDF bytes MUST NOT increment valid_file_count or set has_final_tor
    invalid_summary = summarize_artifact_evidence(
        documents=[
            {
                "file_name": "tor.pdf",
                "file_bytes": b"not-a-real-pdf",
                "source_label": "เอกสารประกวดราคา",
            }
        ],
        collection_status="succeeded",
    )
    assert invalid_summary.valid_file_count == 0
    assert invalid_summary.has_final_tor is False
    assert invalid_summary.collection_complete is False

    # Metadata-only mapping MUST NOT increment valid_file_count or grant completion
    meta_summary = summarize_artifact_evidence(
        documents=[{"file_name": "tor.pdf", "source_label": "เอกสารประกวดราคา"}],
        collection_status="succeeded",
    )
    assert meta_summary.valid_file_count == 0
    assert meta_summary.collection_complete is False
    assert "missing_file_bytes" in meta_summary.completeness_reasons

    # Labels-only MUST NOT grant collection_complete=True
    labels_summary = summarize_artifact_evidence(
        labels=["เอกสารประกวดราคา"],
        collection_status="succeeded",
    )
    assert labels_summary.valid_file_count == 0
    assert labels_summary.collection_complete is False

    # Untrusted raw mapping with acquisition_outcome="failed" or invalid phase MUST NOT promote
    _, project_repo, _, _, _, coordinator = _create_sqlite_stack(
        tmp_path, "q8-raw.sqlite3"
    )
    project = _make_project(project_repo, project_number="69120009008")
    good_zip = valid_zip(b"valid zip bytes", name="tor.txt")
    for bad_fields in (
        {"acquisition_outcome": "failed"},
        {"observed_phase_context": "invalid_phase"},
    ):
        execution = coordinator.execute_capture(
            tenant_id=TENANT_A,
            project_id=project.id,
            operation_key=f"q8-bad-{next(iter(bad_fields.keys()))}",
            origin="worker",
            downloaded_documents=[
                {
                    "file_name": "tor.zip",
                    "file_bytes": good_zip,
                    "source_label": "TOR",
                    **bad_fields,
                }
            ],
            allow_promotion=True,
        )
        assert execution.operation.status is CaptureCompletionStatus.FAILED
        assert execution.promoted is False


def test_q9_close_check_failure_projection_and_no_empty_project_state(
    monkeypatch,
) -> None:
    from egp_worker.browser_close_check import _collect_documents_for_observation
    from egp_worker.browser_discovery import BrowserDiscoverySettings
    from egp_worker.browser_downloads import _downloaded_document_matches_target

    # Missing table / detail-open failure emits versioned artifact_evidence + failed status
    # and does NOT pollute observation with "project_state": ""
    monkeypatch.setattr(
        "egp_worker.browser_close_check.find_results_table", lambda _p: None
    )
    obs = {
        "project_id": "11111111-1111-4111-8111-111111111112",
        "source_status_text": "ประกาศเชิญชวน",
        "raw_snapshot": {"project_number": "69120009009"},
    }
    projected = _collect_documents_for_observation(
        _FakePage(),
        project={"project_state": ProjectState.OPEN_INVITATION.value},
        observation=obs,
        cells=[],
        settings=BrowserDiscoverySettings(),
    )
    assert projected["document_collection_status"] == "failed"
    assert projected["document_collection_reason"] == "project_detail_open_failed"
    assert projected["artifact_evidence"]["collection_complete"] is False
    assert "project_state" not in projected

    # Conflicting child under final TOR parent is retained for canonical conflict classification
    assert (
        _downloaded_document_matches_target(
            "เอกสารประกวดราคา",
            {
                "source_label": "1.pdf",
                "file_name": "1.pdf",
                "original_file_name": "ร่าง TOR.pdf",
                "parent_section_label": "เอกสารประกวดราคา",
            },
            fallback_label="เอกสารประกวดราคา",
        )
        is True
    )


# ---------------------------------------------------------------------------
# QCHECK R2 Regressions (R2-H1..R2-H7, R2-M1..R2-M6, R2-L1)
# ---------------------------------------------------------------------------


def test_r2_h1_h2_m4_replay_reconciliation_dedup_snapshot_failures_and_siblings(
    tmp_path: Path,
) -> None:
    from egp_worker.browser_discovery import _project_downloaded_documents_to_payload
    from egp_worker.workflows.document_ingest import reconstruct_collection_for_ingest

    tor_bytes = valid_zip(b"r2 tor bytes", name="tor.txt")
    price_bytes = valid_zip(b"r2 price bytes", name="price.txt")
    val_tor = validate_artifact(tor_bytes, file_name="tor.zip")
    val_price = validate_artifact(price_bytes, file_name="price.zip")
    tor_art = CapturedArtifact(
        file_name="tor.zip",
        file_bytes=tor_bytes,
        source_label="เอกสารประกวดราคา",
        source_status_text="ประกาศเชิญชวน",
        source_page_text="",
        project_state=None,
        sha256=val_tor.sha256,
        size_bytes=val_tor.size_bytes,
        verified_format=val_tor.format,
        parent_section_label="เอกสารประกวดราคา",
        source_target_key="เอกสารประกวดราคา",
        observed_phase_context="final",
    )
    price_art = CapturedArtifact(
        file_name="price.zip",
        file_bytes=price_bytes,
        source_label="ประกาศราคากลาง",
        source_status_text="ประกาศเชิญชวน",
        source_page_text="",
        project_state=None,
        sha256=val_price.sha256,
        size_bytes=val_price.size_bytes,
        verified_format=val_price.format,
        parent_section_label="ประกาศราคากลาง",
        source_target_key="ประกาศราคากลาง",
    )

    # R2-H1: Projected live failed DocumentCollectionResult MUST NOT duplicate target:1 -> target:1:1
    live_failed = DocumentCollectionResult(
        [price_art],
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="target:0",
                target_key="ประกาศราคากลาง",
                status="valid",
                required=True,
                artifact_index=0,
            ),
            DocumentTargetOutcome(
                obligation_key="target:1",
                target_key="เอกสารประกวดราคา",
                status="failed",
                required=True,
                reason="download_failed",
            ),
        ),
    )
    projected_live = _project_downloaded_documents_to_payload(
        {"project_state": ProjectState.OPEN_INVITATION.value, "raw_snapshot": {}},
        live_failed,
    )
    reconstructed_live = reconstruct_collection_for_ingest(projected_live)
    assert isinstance(reconstructed_live, DocumentCollectionResult)
    assert [o.obligation_key for o in reconstructed_live.target_outcomes] == [
        "target:0",
        "target:1",
    ]

    # R2-H2: Passing top-level targets MUST NOT shadow a required failed snapshot target
    _, project_repo, _, _, _, coordinator = _create_sqlite_stack(
        tmp_path, "r2-h2.sqlite3"
    )
    project = _make_project(project_repo, project_number="69120009101")
    for label, downloaded_input in (
        (
            "typed",
            DocumentCollectionResult(
                [tor_art],
                target_outcomes=(
                    DocumentTargetOutcome(
                        obligation_key="target:0",
                        target_key="เอกสารประกวดราคา",
                        status="valid",
                        required=True,
                        artifact_index=0,
                    ),
                ),
            ),
        ),
        (
            "plain",
            [
                {
                    "file_name": "tor.zip",
                    "file_bytes": tor_bytes,
                    "source_label": "เอกสารประกวดราคา",
                    "source_status_text": "ประกาศเชิญชวน",
                }
            ],
        ),
    ):
        contradictory_payload = {
            "downloaded_documents": downloaded_input,
            "document_collection_status": "succeeded",
            "document_collection_targets": [
                {
                    "obligation_key": "target:0",
                    "target_key": "เอกสารประกวดราคา",
                    "status": "valid",
                    "required": True,
                    "artifact_index": 0,
                }
            ],
            "raw_snapshot": {
                "document_collection_status": "failed",
                "document_collection_targets": [
                    {
                        "obligation_key": "target:1",
                        "target_key": "ประกาศราคากลาง",
                        "status": "failed",
                        "required": True,
                        "reason": "snapshot_download_failed",
                    }
                ],
            },
        }
        reconstructed = reconstruct_collection_for_ingest(contradictory_payload)
        assert isinstance(reconstructed, DocumentCollectionResult)
        assert reconstructed.is_complete is False
        execution = coordinator.execute_capture(
            tenant_id=TENANT_A,
            project_id=project.id,
            operation_key=f"r2-h2-{label}",
            origin="worker",
            downloaded_documents=reconstructed,
            allow_promotion=True,
        )
        assert execution.operation.status is CaptureCompletionStatus.FAILED
        assert execution.promoted is False

    # R2-H2: Typed DocumentCollectionResult with empty target_outcomes reconciles semantic bindings
    typed_unbound = DocumentCollectionResult([tor_art])
    reconciled_semantic = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": typed_unbound,
            "document_collection_targets": [
                {
                    "obligation_key": "tor:semantic",
                    "target_key": "เอกสารประกวดราคา",
                    "status": "valid",
                    "required": True,
                    "artifact_index": 0,
                }
            ],
        }
    )
    assert isinstance(reconciled_semantic, DocumentCollectionResult)
    assert [o.obligation_key for o in reconciled_semantic.target_outcomes] == [
        "tor:semantic"
    ]

    # R2-M4 (a): Partially bound typed failure preserves unrepresented sibling artifact
    partial_typed = DocumentCollectionResult(
        [tor_art, price_art],
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="target:0",
                target_key="เอกสารประกวดราคา",
                status="valid",
                required=True,
                artifact_index=0,
            ),
            DocumentTargetOutcome(
                obligation_key="target:2",
                target_key="ประกาศเชิญชวน",
                status="failed",
                required=True,
                reason="timeout",
            ),
        ),
    )
    reconciled_partial = reconstruct_collection_for_ingest(
        {"downloaded_documents": partial_typed}
    )
    assert isinstance(reconciled_partial, DocumentCollectionResult)
    assert reconciled_partial.is_complete is False
    bound_indices = {
        o.artifact_index
        for o in reconciled_partial.target_outcomes
        if o.status == "valid" and o.artifact_index is not None
    }
    assert bound_indices == {0, 1}

    # R2-M4 (b): Mixed metadata-only + valid sibling replay fails closed AND preserves valid sibling
    mixed_replay = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": [
                {
                    "file_name": "tor.zip",
                    "file_bytes": tor_bytes,
                    "source_label": "เอกสารประกวดราคา",
                },
                {
                    "file_name": "missing.pdf",
                    "source_label": "ประกาศราคากลาง",
                },
            ]
        }
    )
    assert isinstance(mixed_replay, DocumentCollectionResult)
    assert mixed_replay.is_complete is False
    assert len(mixed_replay.artifacts) == 1
    mixed_exec = coordinator.execute_capture(
        tenant_id=TENANT_A,
        project_id=project.id,
        operation_key="r2-m4-mixed-meta",
        origin="worker",
        downloaded_documents=mixed_replay,
        allow_promotion=True,
    )
    assert mixed_exec.operation.status is CaptureCompletionStatus.FAILED
    assert mixed_exec.promoted is False
    assert len(mixed_exec.stored_documents) == 1

    # R2-M4 (c): Standalone [CapturedArtifact] works via both reconstruct and direct coordinator
    standalone_recon = reconstruct_collection_for_ingest(
        {"downloaded_documents": [price_art]}
    )
    assert isinstance(standalone_recon, DocumentCollectionResult)
    direct_exec = coordinator.execute_capture(
        tenant_id=TENANT_A,
        project_id=project.id,
        operation_key="r2-m4-direct-captured-list",
        origin="worker",
        downloaded_documents=[price_art],
        allow_promotion=False,
    )
    assert direct_exec.operation.status is CaptureCompletionStatus.COMPLETED
    assert len(direct_exec.stored_documents) == 1


def test_r2_h3_m5_m6_secret_free_evidence_metadata_allowlist_and_snapshot_state() -> (
    None
):
    import json

    from egp_worker.browser_discovery import (
        _document_snapshot_list,
        _project_downloaded_documents_to_payload,
    )
    from egp_worker.workflows.document_ingest import sanitize_task_payload

    sentinel = "SUPER_SECRET_TOKEN_98765"
    failed_col = DocumentCollectionResult(
        (),
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="target:0",
                target_key="เอกสารประกวดราคา",
                status="failed",
                required=True,
                reason=f"upstream failed token={sentinel}",
            ),
        ),
    )
    projected = _project_downloaded_documents_to_payload(
        {"source_status_text": "ประกาศเชิญชวน", "raw_snapshot": {}},
        failed_col,
    )
    sanitized = sanitize_task_payload(projected)
    serialized_projected = json.dumps(
        sanitize_task_payload(projected), ensure_ascii=False
    )
    serialized_raw_ev = json.dumps(
        {
            "artifact_evidence": projected["artifact_evidence"],
            "raw_snapshot_evidence": projected["raw_snapshot"]["artifact_evidence"],
        },
        ensure_ascii=False,
    )
    assert sentinel not in serialized_raw_ev
    assert sentinel not in serialized_projected
    assert sentinel not in json.dumps(sanitized, ensure_ascii=False)

    # Also verify sanitize_task_payload redacts direct unsanitized artifact_evidence reasons
    dirty_ev_payload = {
        "artifact_evidence": {
            "completeness_reasons": [
                f"token={sentinel}",
                "https://secret.example/x?sid=abc",
            ],
            "unknown_reasons": [f"Authorization: Bearer {sentinel}"],
            "conflict_reasons": ["conflicting_phase_context"],
        },
        "raw_snapshot": {
            "artifact_evidence": {
                "completeness_reasons": [f"api_key={sentinel}"],
            }
        },
    }
    cleaned_ev = sanitize_task_payload(dirty_ev_payload)
    assert sentinel not in json.dumps(cleaned_ev, ensure_ascii=False)
    assert cleaned_ev["artifact_evidence"]["conflict_reasons"] == [
        "conflicting_phase_context"
    ]

    # R2-M5: _document_snapshot_list enforces strict sha256/size_bytes/format allowlist
    snapshots = _document_snapshot_list(
        [
            {
                "file_name": "a.pdf",
                "source_label": "เอกสารประกวดราคา",
                "sha256": f"token={sentinel}",
                "size_bytes": "not-an-int",
                "format": f"Bearer {sentinel}",
            },
            {
                "file_name": "b.pdf",
                "source_label": "เอกสารประกวดราคา",
                "sha256": "AB" * 32,
                "size_bytes": 512,
                "format": "PDF",
            },
        ]
    )
    assert sentinel not in json.dumps(snapshots, ensure_ascii=False)
    assert "sha256" not in snapshots[0]
    assert "size_bytes" not in snapshots[0]
    assert "format" not in snapshots[0]
    assert snapshots[1]["sha256"] == "ab" * 32
    assert snapshots[1]["size_bytes"] == 512
    assert snapshots[1]["format"] == "pdf"

    # R2-M6: project_state preservation for absent, null, snapshot-only, and terminal states
    draft_zip = valid_zip(b"draft tor bytes", name="draft.txt")
    draft_doc = [
        {
            "file_name": "1.zip",
            "file_bytes": draft_zip,
            "source_label": "ร่างเอกสารประกวดราคา",
        }
    ]
    # Absent
    proj_absent = _project_downloaded_documents_to_payload(
        {"raw_snapshot": {}}, draft_doc
    )
    assert "project_state" not in proj_absent
    assert "project_state" not in proj_absent["raw_snapshot"]
    # Null
    proj_null = _project_downloaded_documents_to_payload(
        {"project_state": None, "raw_snapshot": {}}, []
    )
    assert proj_null["project_state"] is None
    assert "project_state" not in proj_null["raw_snapshot"]
    # Snapshot-only non-pre-TOR state MUST NOT be overwritten with "" or open_public_hearing
    proj_snap_only = _project_downloaded_documents_to_payload(
        {"raw_snapshot": {"project_state": ProjectState.TOR_DOWNLOADED.value}},
        draft_doc,
    )
    assert "project_state" not in proj_snap_only
    assert (
        proj_snap_only["raw_snapshot"]["project_state"]
        == ProjectState.TOR_DOWNLOADED.value
    )
    # Terminal state MUST NOT be overridden by draft TOR
    proj_terminal = _project_downloaded_documents_to_payload(
        {"project_state": ProjectState.CLOSED_MANUAL.value, "raw_snapshot": {}},
        draft_doc,
    )
    assert proj_terminal["project_state"] == ProjectState.CLOSED_MANUAL.value
    assert (
        proj_terminal["raw_snapshot"]["project_state"]
        == ProjectState.CLOSED_MANUAL.value
    )


def test_r2_h4_same_digest_order_invariance_page_text_status_state_and_label() -> None:
    payload_bytes = valid_zip(b"order invariant bytes", name="spec.txt")
    validated = validate_artifact(payload_bytes, file_name="1.zip")
    attempt = AttemptIdentity(
        obligation_key="target:0:row:0",
        target_key="เอกสารประกวดราคา",
        attempt_id="target:0:row:0:a1",
        attempt_number=1,
    )

    def _obs(
        channel: str,
        *,
        source_label: str = "เอกสารประกวดราคา",
        source_status_text: str = "",
        source_page_text: str = "",
        project_state: str | None = None,
    ) -> ChannelObservation:
        art = CapturedArtifact(
            file_name="1.zip",
            file_bytes=payload_bytes,
            source_label=source_label,
            source_status_text=source_status_text,
            source_page_text=source_page_text,
            project_state=project_state,
            sha256=validated.sha256,
            size_bytes=validated.size_bytes,
            verified_format=validated.format,
        )
        return ChannelObservation(
            obligation_key=attempt.obligation_key,
            attempt_id=attempt.attempt_id,
            channel=channel,
            attribution="attributable",
            valid=True,
            sha256=validated.sha256,
            size_bytes=validated.size_bytes,
            file_name="1.zip",
            artifact=art,
        )

    # Same-channel observations differing only in source_page_text (hearing marker)
    o_empty = _obs("response", source_page_text="")
    o_hear = _obs("response", source_page_text="เปิดรับฟังความคิดเห็นร่างขอบเขตของงาน")
    r1 = resolve_attempt_observations(attempt, [o_empty, o_hear])
    r2 = resolve_attempt_observations(attempt, [o_hear, o_empty])
    assert r1.artifacts[0] == r2.artifacts[0]
    assert classify_document(
        label=r1.artifacts[0].source_label,
        source_page_text=r1.artifacts[0].source_page_text,
        observed_phase_context=r1.artifacts[0].observed_phase_context,
    ) == (DocumentType.TOR, DocumentPhase.PUBLIC_HEARING)

    # Same-channel observations differing only in source_status_text
    s_plain = _obs("response", source_status_text="ประกาศเชิญชวน")
    s_hear = _obs("response", source_status_text="ประชาพิจารณ์")
    rs1 = resolve_attempt_observations(attempt, [s_plain, s_hear])
    rs2 = resolve_attempt_observations(attempt, [s_hear, s_plain])
    assert rs1.artifacts[0] == rs2.artifacts[0]
    assert rs1.artifacts[0].observed_phase_context == "draft"

    # Same-channel observations differing only in project_state
    p_inv = _obs("response", project_state=ProjectState.OPEN_INVITATION.value)
    p_hear = _obs("response", project_state=ProjectState.OPEN_PUBLIC_HEARING.value)
    rp1 = resolve_attempt_observations(attempt, [p_inv, p_hear])
    rp2 = resolve_attempt_observations(attempt, [p_hear, p_inv])
    assert rp1.artifacts[0] == rp2.artifacts[0]
    assert rp1.artifacts[0].project_state == ProjectState.OPEN_PUBLIC_HEARING.value
    assert rp1.artifacts[0].observed_phase_context == "draft"

    # Native TOR + response pricing source_label MUST preserve conflict (never drop pricing)
    n_tor = _obs("native_download", source_label="เอกสารประกวดราคา")
    r_price = _obs("response", source_label="ประกาศราคากลาง")
    rc1 = resolve_attempt_observations(attempt, [n_tor, r_price])
    rc2 = resolve_attempt_observations(attempt, [r_price, n_tor])
    assert rc1.artifacts[0] == rc2.artifacts[0]
    assert classify_document(label=rc1.artifacts[0].source_label) == (
        DocumentType.OTHER,
        DocumentPhase.UNKNOWN,
    )


def test_r2_h5_m1_copied_context_lock_isolation_conn_cleanup_and_one_conn_pool(
    repo_root: Path, tmp_path: Path
) -> None:
    import contextvars
    import threading
    from sqlalchemy import create_engine

    # (a) Isolated connection double: copied context across threads MUST serialize
    # and pg_advisory_lock failure MUST unconditionally close connection (zero leak).
    lock_events: list[str] = []
    closed_count = 0
    fail_next_lock = False

    class _FakeDialect:
        name = "postgresql"

    class _FakeConn:
        def __init__(self) -> None:
            self.closed = False
            self._in_tx = True

        def execute(self, stmt, params=None):  # noqa: ARG002
            sql = str(stmt)
            if "pg_advisory_lock" in sql:
                if fail_next_lock:
                    raise RuntimeError("advisory_lock_boom")
                lock_events.append("acquire")
            elif "pg_advisory_unlock" in sql:
                lock_events.append("release")
            return None

        def in_transaction(self) -> bool:
            return self._in_tx

        def commit(self) -> None:
            self._in_tx = False

        def close(self) -> None:
            nonlocal closed_count
            self.closed = True
            closed_count += 1

    class _FakeEngine:
        dialect = _FakeDialect()

        def connect(self) -> _FakeConn:
            return _FakeConn()

    class _DummyStore:
        def put_bytes(self, *, key: str, data: bytes, content_type=None) -> str:  # noqa: ARG002
            return key

        def get_bytes(self, key: str) -> bytes:  # noqa: ARG002
            return b""

        def download_url(self, key: str, *, expires_in: int = 300) -> str:  # noqa: ARG002
            return ""

        def delete(self, key: str) -> None:  # noqa: ARG002
            return None

    fake_repo = SqlDocumentRepository(
        engine=_FakeEngine(),  # type: ignore[arg-type]
        artifact_store=_DummyStore(),
        bootstrap_schema=False,
    )
    entered_second = threading.Event()
    release_first = threading.Event()
    second_errors: list[BaseException] = []

    with fake_repo._coordinate_blob_key_write(
        tenant_id=TENANT_A,
        project_id="11111111-1111-4111-8111-111111111119",
        file_name="shared.zip",
    ):
        copied_ctx = contextvars.copy_context()

        def _second_thread() -> None:
            try:
                with fake_repo._coordinate_blob_key_write(
                    tenant_id=TENANT_A,
                    project_id="11111111-1111-4111-8111-111111111119",
                    file_name="shared.zip",
                ):
                    entered_second.set()
            except BaseException as exc:  # pragma: no cover
                second_errors.append(exc)

        t = threading.Thread(target=lambda: copied_ctx.run(_second_thread))
        t.start()
        # Thread 2 MUST NOT bypass lock while Thread 1 holds it
        assert not entered_second.wait(timeout=0.15)
        release_first.set()
    t.join(timeout=5)
    assert not second_errors
    assert entered_second.is_set()
    assert lock_events == ["acquire", "release", "acquire", "release"]
    assert closed_count == 2

    # Acquisition exception MUST close connection immediately
    fail_next_lock = True
    with pytest.raises(RuntimeError, match="advisory_lock_boom"):
        with fake_repo._coordinate_blob_key_write(
            tenant_id=TENANT_A,
            project_id="11111111-1111-4111-8111-111111111119",
            file_name="shared.zip",
        ):
            pass  # pragma: no cover
    assert closed_count == 3

    # (b) Real PG15 bounded 1-connection pool (pool_size=1, max_overflow=0) MUST NOT deadlock
    cluster, sa_url = _setup_pg15_db(repo_root, "egp_pr_c3_r2_pool1")
    try:
        bounded_engine = create_engine(
            sa_url, pool_size=1, max_overflow=0, pool_timeout=5, future=True
        )
        try:
            project_repo = SqlProjectRepository(
                database_url=sa_url, bootstrap_schema=False
            )
            project = _make_project(project_repo, project_number="69120009105")
            store = LocalArtifactStore(tmp_path / "pg-pool1-artifacts")
            bounded_repo = SqlDocumentRepository(
                engine=bounded_engine,
                artifact_store=store,
                bootstrap_schema=False,
            )
            blob = valid_zip(b"pool size 1 bytes", name="pool1.txt")
            stored = bounded_repo.store_document(
                tenant_id=TENANT_A,
                project_id=project.id,
                file_name="pool1.zip",
                file_bytes=blob,
                source_label="เอกสารประกวดราคา",
                source_status_text="ประกาศเชิญชวน",
            )
            assert stored.created is True
            # Rollback cleanup on the same 1-connection pool also succeeds without starvation
            with pytest.raises(RuntimeError, match="pool1_abort"):
                bounded_repo.store_document(
                    tenant_id=TENANT_A,
                    project_id=project.id,
                    file_name="pool1.zip",
                    file_bytes=blob,
                    source_label="ประกาศราคากลาง",
                    source_status_text="ประกาศราคากลาง",
                    on_persisted_in_connection=lambda _c, _d, _cr: (
                        _ for _ in ()
                    ).throw(RuntimeError("pool1_abort")),
                )
            verified = bounded_repo.get_verified_document_content(
                tenant_id=TENANT_A,
                document_id=stored.document.id,
                enforce_verified=True,
            )
            assert verified.file_bytes == blob
            # Rollback cleanup of a brand-new UNREFERENCED blob on the same 1-connection pool
            # exercises PR-2C's transactional _cleanup_failed_write_blobs -> delete() path and
            # MUST NOT starve/deadlock the QueuePool(pool_size=1, max_overflow=0).
            unreferenced_blob = valid_zip(
                b"unreferenced rollback bytes", name="pool1_unref.txt"
            )
            with pytest.raises(RuntimeError, match="pool1_unref_abort"):
                bounded_repo.store_document(
                    tenant_id=TENANT_A,
                    project_id=project.id,
                    file_name="pool1-unreferenced.zip",
                    file_bytes=unreferenced_blob,
                    source_label="ประกาศราคากลาง",
                    source_status_text="ประกาศราคากลาง",
                    on_persisted_in_connection=lambda _c, _d, _cr: (
                        _ for _ in ()
                    ).throw(RuntimeError("pool1_unref_abort")),
                )
            remaining_files = [
                p.name
                for p in (tmp_path / "pg-pool1-artifacts").rglob("*")
                if p.is_file()
            ]
            assert "pool1-unreferenced.zip" not in remaining_files
        finally:
            bounded_engine.dispose()
    finally:
        cluster.__exit__(None, None, None)


@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("acquisition_outcome", ""),
        ("acquisition_outcome", "   "),
        ("acquisition_outcome", "failed"),
        ("acquisition_outcome", 123),
        ("observed_phase_context", ""),
        ("observed_phase_context", "   "),
        ("observed_phase_context", "bogus_phase"),
        ("observed_phase_context", 456),
    ],
)
def test_r2_h6_invalid_raw_provenance_rejected_across_all_three_boundaries(
    tmp_path: Path, field: str, bad_value: object
) -> None:
    from egp_document_classifier import summarize_artifact_evidence

    good_zip = valid_zip(b"h6 boundary bytes", name="tor.txt")
    doc = {
        "file_name": "tor.zip",
        "file_bytes": good_zip,
        "source_label": "เอกสารประกวดราคา",
        field: bad_value,
    }

    # 1. summarize_artifact_evidence
    summary = summarize_artifact_evidence(
        documents=[doc], collection_status="succeeded"
    )
    assert summary.valid_file_count == 0
    assert summary.collection_complete is False

    # 2. DocumentCollectionResult
    col = DocumentCollectionResult([doc])
    assert col.is_complete is False
    assert len(col.artifacts) == 0

    # 3. CaptureCompletionCoordinator
    _, project_repo, _, _, _, coordinator = _create_sqlite_stack(
        tmp_path, f"r2-h6-{field}.sqlite3"
    )
    project = _make_project(project_repo, project_number="69120009106")
    execution = coordinator.execute_capture(
        tenant_id=TENANT_A,
        project_id=project.id,
        operation_key=f"r2-h6-{field}-{bad_value!r}",
        origin="worker",
        downloaded_documents=[doc],
        allow_promotion=True,
    )
    assert execution.operation.status is CaptureCompletionStatus.FAILED
    assert execution.promoted is False


def test_r2_m2_l1_token_boundaries_and_absent_required_summary() -> None:
    from egp_document_classifier import summarize_artifact_evidence

    # R2-M2: "draft tornado.pdf" and "draft TOR2.pdf" MUST NOT match TOR or draft TOR
    for non_tor_name in ("draft tornado.pdf", "draft TOR2.pdf"):
        assert classify_document(label=non_tor_name, file_name=non_tor_name) == (
            DocumentType.OTHER,
            DocumentPhase.UNKNOWN,
        )

    # R2-L1: absent+required and unknown+required target outcomes MUST fail collection_complete
    good_zip = valid_zip(b"l1 bytes", name="a.txt")
    for outcome in (
        {"status": "absent", "required": True},
        {"status": "unexpected_status", "required": True},
    ):
        summary = summarize_artifact_evidence(
            documents=[
                {
                    "file_name": "a.zip",
                    "file_bytes": good_zip,
                    "source_label": "เอกสารประกวดราคา",
                }
            ],
            target_outcomes=[outcome],
            collection_status="succeeded",
        )
        assert summary.collection_complete is False


def test_r2_h7_m3_long_modal_merge_and_invitation_subpage_table_filter(
    monkeypatch,
) -> None:
    from egp_crawler_core.download_observation import _combine_scoped_labels
    from egp_worker import browser_downloads as downloads
    from egp_worker.browser_downloads import (
        _ObservedClickResult,
        _handle_direct_or_page_download,
        _merge_parent_section_label,
    )

    # R2-H7: Competing markers placed near the end of two <=256-char labels (>256 combined)
    long_tor = ("รายละเอียดโครงการ " * 11) + "เอกสารประกวดราคา"
    long_price = ("รายละเอียดเพิ่มเติม " * 10) + "ประกาศราคากลาง"
    assert len(long_tor) <= 256 and len(long_price) <= 256
    assert len(long_tor) + len(long_price) > 256

    merged_modal = _merge_parent_section_label(long_tor, long_price, maximum=256)
    assert len(merged_modal) <= 256
    assert classify_document(label="1.zip", parent_section_label=merged_modal) == (
        DocumentType.OTHER,
        DocumentPhase.UNKNOWN,
    )

    merged_obs = _combine_scoped_labels([long_tor, long_price], maximum=256)
    assert len(merged_obs) <= 256
    assert classify_document(label="1.zip", parent_section_label=merged_obs) == (
        DocumentType.OTHER,
        DocumentPhase.UNKNOWN,
    )

    # R2-M3: subpage_table under invitation target filters out non-invitation rows (ประกาศราคากลาง),
    # while modal under invitation target retains attachment rows.
    captured_predicates: dict[str, object] = {}

    def _fake_call_view(page, *, include_label, **kwargs):  # noqa: ARG001
        captured_predicates["fn"] = include_label
        return []

    monkeypatch.setattr(
        downloads, "_call_download_documents_from_current_view", _fake_call_view
    )
    monkeypatch.setattr(
        downloads,
        "_execute_obligation_with_retries",
        lambda *a, **kw: (_ObservedClickResult(kind="subpage_table"), "valid", None),
    )
    _handle_direct_or_page_download(_FakePage(), _FakeButton(), "ประกาศเชิญชวน")
    subpage_pred = captured_predicates["fn"]
    assert callable(subpage_pred)
    assert subpage_pred("ประกาศเชิญชวน") is True
    assert subpage_pred("ประกาศราคากลาง") is False

    monkeypatch.setattr(
        downloads,
        "_execute_obligation_with_retries",
        lambda *a, **kw: (_ObservedClickResult(kind="modal"), "valid", None),
    )
    _handle_direct_or_page_download(_FakePage(), _FakeButton(), "ประกาศเชิญชวน")
    modal_pred = captured_predicates["fn"]
    assert callable(modal_pred)
    assert modal_pred("attachment.pdf") is True


def test_r3_h1_h2_m1_invalid_reasons_tail_truncation_and_synthetic_target_merge(
    tmp_path: Path,
) -> None:
    from egp_crawler_core.download_observation import _combine_scoped_labels
    from egp_worker.browser_downloads import _merge_parent_section_label
    from egp_worker.workflows.document_ingest import reconstruct_collection_for_ingest

    tor_bytes = valid_zip(b"r3 tor bytes", name="tor.txt")
    price_bytes = valid_zip(b"r3 price bytes", name="price.txt")
    val_tor = validate_artifact(tor_bytes, file_name="tor.zip")
    val_price = validate_artifact(price_bytes, file_name="price.zip")
    bad_pdf = {
        "file_name": "corrupt.pdf",
        "file_bytes": b"not-a-valid-pdf",
        "source_label": "เอกสารประกวดราคา",
    }
    tor_art = CapturedArtifact(
        file_name="tor.zip",
        file_bytes=tor_bytes,
        source_label="เอกสารประกวดราคา",
        source_status_text="ประกาศเชิญชวน",
        source_page_text="",
        project_state=None,
        sha256=val_tor.sha256,
        size_bytes=val_tor.size_bytes,
        verified_format=val_tor.format,
        parent_section_label="เอกสารประกวดราคา",
        source_target_key="เอกสารประกวดราคา",
        observed_phase_context="final",
    )
    price_art = CapturedArtifact(
        file_name="price.zip",
        file_bytes=price_bytes,
        source_label="ประกาศราคากลาง",
        source_status_text="ประกาศเชิญชวน",
        source_page_text="",
        project_state=None,
        sha256=val_price.sha256,
        size_bytes=val_price.size_bytes,
        verified_format=val_price.format,
        parent_section_label="ประกาศราคากลาง",
        source_target_key="ประกาศราคากลาง",
    )

    _, project_repo, _, _, _, coordinator = _create_sqlite_stack(
        tmp_path, "r3-h1.sqlite3"
    )
    project = _make_project(project_repo, project_number="69120009201")

    # R3-H1 (a): Partially bound typed collection with invalid_reasons MUST remain failed
    partial_with_invalid = DocumentCollectionResult(
        [bad_pdf, tor_art, price_art],
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="target:1",
                target_key="เอกสารประกวดราคา",
                status="valid",
                required=True,
                artifact_index=1,
            ),
        ),
    )
    assert partial_with_invalid.is_complete is False
    assert partial_with_invalid.invalid_reasons
    reconstructed_a = reconstruct_collection_for_ingest(
        {"downloaded_documents": partial_with_invalid}
    )
    assert isinstance(reconstructed_a, DocumentCollectionResult)
    assert reconstructed_a.status == "failed"
    assert reconstructed_a.is_complete is False
    exec_a = coordinator.execute_capture(
        tenant_id=TENANT_A,
        project_id=project.id,
        operation_key="r3-h1-partial-invalid",
        origin="worker",
        downloaded_documents=reconstructed_a,
        allow_promotion=True,
    )
    assert exec_a.operation.status is CaptureCompletionStatus.FAILED
    assert exec_a.promoted is False

    # R3-H1 (b): Unbound typed collection with invalid_reasons + semantic envelope target MUST remain failed
    unbound_with_invalid = DocumentCollectionResult([bad_pdf, tor_art])
    assert unbound_with_invalid.is_complete is False
    reconstructed_b = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": unbound_with_invalid,
            "document_collection_status": "failed",
            "document_collection_targets": [
                {
                    "obligation_key": "tor:0",
                    "target_key": "เอกสารประกวดราคา",
                    "status": "valid",
                    "required": True,
                    "artifact_index": 0,
                }
            ],
        }
    )
    assert isinstance(reconstructed_b, DocumentCollectionResult)
    assert reconstructed_b.status == "failed"
    assert reconstructed_b.is_complete is False
    exec_b = coordinator.execute_capture(
        tenant_id=TENANT_A,
        project_id=project.id,
        operation_key="r3-h1-unbound-invalid",
        origin="worker",
        downloaded_documents=reconstructed_b,
        allow_promotion=True,
    )
    assert exec_b.operation.status is CaptureCompletionStatus.FAILED
    assert exec_b.promoted is False

    # R3-H2: Tail-positioned competing type or hearing marker MUST survive prefix_budget slicing
    long_tor = ("ก" * 200) + "เอกสารประกวดราคา"
    tail_price = ("ข" * 112) + "ประกาศราคากลาง"
    tail_hearing = ("ข" * 109) + "รับฟังความคิดเห็น"
    for merger in (
        lambda a, b: _merge_parent_section_label(a, b, maximum=256),
        lambda a, b: _combine_scoped_labels([a, b], maximum=256),
    ):
        merged_conflict = merger(long_tor, tail_price)
        assert len(merged_conflict) <= 256
        assert classify_document(
            label="1.zip", parent_section_label=merged_conflict
        ) == (
            DocumentType.OTHER,
            DocumentPhase.UNKNOWN,
        )
        merged_hearing = merger(long_tor, tail_hearing)
        assert len(merged_hearing) <= 256
        assert classify_document(
            label="1.zip", parent_section_label=merged_hearing
        ) == (
            DocumentType.TOR,
            DocumentPhase.PUBLIC_HEARING,
        )

    # R3-M1: Synthetic source_target_key prefix MUST NOT mask semantic source_target_key
    attempt = AttemptIdentity(
        obligation_key="target:0:row:0",
        target_key="ประกาศราคากลาง",
        attempt_id="target:0:row:0:a1",
        attempt_number=1,
    )
    art_synth = CapturedArtifact(
        file_name="1.zip",
        file_bytes=price_bytes,
        source_label="1.zip",
        source_status_text="",
        source_page_text="",
        project_state=None,
        sha256=val_price.sha256,
        size_bytes=val_price.size_bytes,
        verified_format=val_price.format,
        source_target_key="target:0",
    )
    art_sem = CapturedArtifact(
        file_name="1.zip",
        file_bytes=price_bytes,
        source_label="1.zip",
        source_status_text="",
        source_page_text="",
        project_state=None,
        sha256=val_price.sha256,
        size_bytes=val_price.size_bytes,
        verified_format=val_price.format,
        source_target_key="ประกาศราคากลาง",
    )
    obs_native_synth = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="native_download",
        attribution="attributable",
        valid=True,
        sha256=val_price.sha256,
        size_bytes=val_price.size_bytes,
        file_name="1.zip",
        artifact=art_synth,
    )
    obs_resp_sem = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="response",
        attribution="attributable",
        valid=True,
        sha256=val_price.sha256,
        size_bytes=val_price.size_bytes,
        file_name="1.zip",
        artifact=art_sem,
    )
    res_1 = resolve_attempt_observations(attempt, [obs_native_synth, obs_resp_sem])
    res_2 = resolve_attempt_observations(attempt, [obs_resp_sem, obs_native_synth])
    assert res_1.artifacts[0] == res_2.artifacts[0]
    assert classify_document(
        label=res_1.artifacts[0].source_label,
        source_target_key=res_1.artifacts[0].source_target_key,
    ) == (DocumentType.MID_PRICE, DocumentPhase.UNKNOWN)
    assert classify_document(
        label="1.zip",
        source_target_key="target:0 / ประกาศราคากลาง",
    ) == (DocumentType.MID_PRICE, DocumentPhase.UNKNOWN)


def test_r3_astra_counterexamples_dedup_multi_binding_secrets_long_names_and_null_provenance(
    tmp_path: Path,
) -> None:
    import json

    from egp_crawler_core.download_observation import _combine_scoped_labels
    from egp_document_classifier import summarize_artifact_evidence
    from egp_worker.browser_discovery import _project_downloaded_documents_to_payload
    from egp_worker.browser_downloads import _merge_parent_section_label
    from egp_worker.workflows.document_ingest import (
        reconstruct_collection_for_ingest,
        sanitize_task_payload,
    )

    good_bytes = valid_zip(b"astra r3 bytes", name="spec.txt")
    validated = validate_artifact(good_bytes, file_name="1.zip")
    generic_art = CapturedArtifact(
        file_name="1.zip",
        file_bytes=good_bytes,
        source_label="",
        source_status_text="ประกาศเชิญชวน",
        source_page_text="",
        project_state=None,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        verified_format=validated.format,
    )

    # HIGH-1 (a): 120-, 121-, and 128-char obligation keys round-trip without duplication
    for key_len in (120, 121, 128):
        long_key = "k" * key_len
        failed_col = DocumentCollectionResult(
            (),
            target_outcomes=(
                DocumentTargetOutcome(
                    obligation_key=long_key,
                    target_key="เอกสารประกวดราคา",
                    status="failed",
                    required=True,
                    reason="download_failed",
                ),
            ),
        )
        projected = _project_downloaded_documents_to_payload(
            {"raw_snapshot": {}}, failed_col
        )
        reconstructed = reconstruct_collection_for_ingest(projected)
        assert isinstance(reconstructed, DocumentCollectionResult)
        assert [o.obligation_key for o in reconstructed.target_outcomes] == [long_key]

    # HIGH-1 (b): Identical conflicting failure repeated across top-level & snapshot produces 1 extra, not 2
    base_col = DocumentCollectionResult(
        [generic_art],
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="k",
                target_key="เอกสารประกวดราคา",
                status="valid",
                required=True,
                artifact_index=0,
            ),
        ),
    )
    conflicting_entry = {
        "obligation_key": "k",
        "target_key": "เอกสารประกวดราคา",
        "status": "failed",
        "required": True,
        "reason": "upstream_error",
    }
    recon_conflict = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": base_col,
            "document_collection_targets": [conflicting_entry],
            "raw_snapshot": {"document_collection_targets": [conflicting_entry]},
        }
    )
    assert isinstance(recon_conflict, DocumentCollectionResult)
    assert [o.obligation_key for o in recon_conflict.target_outcomes] == ["k", "k:1"]

    # HIGH-2: Two distinct valid semantic bindings referencing artifact_index=0 are BOTH retained
    # in both orders with typed/plain parity
    tor_binding = {
        "obligation_key": "tor:0",
        "target_key": "เอกสารประกวดราคา",
        "status": "valid",
        "required": True,
        "artifact_index": 0,
    }
    price_binding = {
        "obligation_key": "price:0",
        "target_key": "ประกาศราคากลาง",
        "status": "valid",
        "required": True,
        "artifact_index": 0,
    }
    typed_ab = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": DocumentCollectionResult([generic_art]),
            "document_collection_targets": [tor_binding],
            "raw_snapshot": {"document_collection_targets": [price_binding]},
        }
    )
    typed_ba = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": DocumentCollectionResult([generic_art]),
            "document_collection_targets": [price_binding],
            "raw_snapshot": {"document_collection_targets": [tor_binding]},
        }
    )
    assert isinstance(typed_ab, DocumentCollectionResult)
    assert isinstance(typed_ba, DocumentCollectionResult)
    assert {o.obligation_key for o in typed_ab.target_outcomes} == {"tor:0", "price:0"}
    assert {o.obligation_key for o in typed_ba.target_outcomes} == {"tor:0", "price:0"}

    # HIGH-3: JSON secret fields & quoted whitespace token values MUST NOT survive anywhere
    sentinel = "SENTINEL_JSON_SECRET_42"
    for dirty_reason in (
        f'failed {{"access_token":"{sentinel}"}}',
        f'token="prefix {sentinel} suffix"',
        f"cookie: sid={sentinel}; theme=dark",
    ):
        col_secret = DocumentCollectionResult(
            (),
            target_outcomes=(
                DocumentTargetOutcome(
                    obligation_key="target:0",
                    target_key="เอกสารประกวดราคา",
                    status="failed",
                    required=True,
                    reason=dirty_reason,
                ),
            ),
        )
        proj_secret = _project_downloaded_documents_to_payload(
            {"raw_snapshot": {}}, col_secret
        )
        sanitized_secret = sanitize_task_payload(proj_secret)
        assert sentinel not in json.dumps(proj_secret["artifact_evidence"])
        assert sentinel not in json.dumps(
            proj_secret["raw_snapshot"]["artifact_evidence"]
        )
        assert sentinel not in json.dumps(sanitized_secret)

    # HIGH-4: >100-char filename prefix collision MUST be order-independent and surface conflict
    attempt = AttemptIdentity(
        obligation_key="target:0:row:0",
        target_key="target:0",
        attempt_id="target:0:row:0:a1",
        attempt_number=1,
    )
    fname_tor = ("a" * 105) + "_TOR.zip"
    fname_price = ("a" * 105) + "_ราคากลาง.zip"
    art_long_tor = CapturedArtifact(
        file_name=fname_tor,
        file_bytes=good_bytes,
        source_label="",
        source_status_text="",
        source_page_text="",
        project_state=None,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        verified_format=validated.format,
    )
    art_long_price = CapturedArtifact(
        file_name=fname_price,
        file_bytes=good_bytes,
        source_label="",
        source_status_text="",
        source_page_text="",
        project_state=None,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        verified_format=validated.format,
    )
    o_lt = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="response",
        attribution="attributable",
        valid=True,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        file_name=fname_tor,
        artifact=art_long_tor,
    )
    o_lp = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="response",
        attribution="attributable",
        valid=True,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        file_name=fname_price,
        artifact=art_long_price,
    )
    res_lt_lp = resolve_attempt_observations(attempt, [o_lt, o_lp])
    res_lp_lt = resolve_attempt_observations(attempt, [o_lp, o_lt])
    assert res_lt_lp.artifacts[0] == res_lp_lt.artifacts[0]
    assert classify_document(
        label=res_lt_lp.artifacts[0].source_label,
        file_name=res_lt_lp.artifacts[0].file_name,
        original_file_name=res_lt_lp.artifacts[0].original_file_name,
    ) == (DocumentType.OTHER, DocumentPhase.UNKNOWN)

    # HIGH-5: Individually >256-char input with trailing pricing or hearing marker preserves conflict/draft
    overlong_price = ("ก" * 260) + "ประกาศราคากลาง"
    overlong_hearing = ("ก" * 260) + "รับฟังความคิดเห็น"
    for merger in (
        lambda a, b: _merge_parent_section_label(a, b, maximum=256),
        lambda a, b: _combine_scoped_labels([a, b], maximum=256),
    ):
        m_price = merger("เอกสารประกวดราคา", overlong_price)
        assert len(m_price) <= 256
        assert classify_document(label="1.zip", parent_section_label=m_price) == (
            DocumentType.OTHER,
            DocumentPhase.UNKNOWN,
        )
        m_hear = merger("เอกสารประกวดราคา", overlong_hearing)
        assert len(m_hear) <= 256
        assert classify_document(label="1.zip", parent_section_label=m_hear) == (
            DocumentType.TOR,
            DocumentPhase.PUBLIC_HEARING,
        )

    # HIGH-6: Mixed synthetic/pricing target key merged with TOR key surfaces conflict in both orders
    art_mixed_key = CapturedArtifact(
        file_name="1.zip",
        file_bytes=good_bytes,
        source_label="1.zip",
        source_status_text="",
        source_page_text="",
        project_state=None,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        verified_format=validated.format,
        source_target_key="target:0 / ประกาศราคากลาง",
    )
    art_tor_key = CapturedArtifact(
        file_name="1.zip",
        file_bytes=good_bytes,
        source_label="1.zip",
        source_status_text="",
        source_page_text="",
        project_state=None,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        verified_format=validated.format,
        source_target_key="เอกสารประกวดราคา",
    )
    o_mix = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="native_download",
        attribution="attributable",
        valid=True,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        file_name="1.zip",
        artifact=art_mixed_key,
    )
    o_tk = ChannelObservation(
        obligation_key=attempt.obligation_key,
        attempt_id=attempt.attempt_id,
        channel="response",
        attribution="attributable",
        valid=True,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        file_name="1.zip",
        artifact=art_tor_key,
    )
    rm1 = resolve_attempt_observations(attempt, [o_mix, o_tk])
    rm2 = resolve_attempt_observations(attempt, [o_tk, o_mix])
    assert rm1.artifacts[0] == rm2.artifacts[0]
    assert classify_document(
        label=rm1.artifacts[0].source_label,
        source_target_key=rm1.artifacts[0].source_target_key,
    ) == (DocumentType.OTHER, DocumentPhase.UNKNOWN)

    # MEDIUM-1: Explicit None provenance rejected across all three raw boundaries (matching CapturedArtifact)
    _, project_repo, _, _, _, coordinator = _create_sqlite_stack(
        tmp_path, "r3-medium1.sqlite3"
    )
    project = _make_project(project_repo, project_number="69120009211")
    for field in ("acquisition_outcome", "observed_phase_context"):
        null_doc = {
            "file_name": "tor.zip",
            "file_bytes": good_bytes,
            "source_label": "เอกสารประกวดราคา",
            field: None,
        }
        assert (
            summarize_artifact_evidence(
                documents=[null_doc], collection_status="succeeded"
            ).collection_complete
            is False
        )
        assert DocumentCollectionResult([null_doc]).is_complete is False
        exec_null = coordinator.execute_capture(
            tenant_id=TENANT_A,
            project_id=project.id,
            operation_key=f"r3-null-{field}",
            origin="worker",
            downloaded_documents=[null_doc],
            allow_promotion=True,
        )
        assert exec_null.operation.status is CaptureCompletionStatus.FAILED
        assert exec_null.promoted is False

    # MEDIUM-2: Fully bound collection with 2 dropped corrupt PDFs materializes both invalid obligations
    # and is idempotent on replay
    bad_pdf_1 = {
        "file_name": "bad1.pdf",
        "file_bytes": b"bad1",
        "source_label": "เอกสารประกวดราคา",
    }
    bad_pdf_2 = {
        "file_name": "bad2.pdf",
        "file_bytes": b"bad2",
        "source_label": "ประกาศราคากลาง",
    }
    full_bound_failed = DocumentCollectionResult(
        [bad_pdf_1, generic_art, bad_pdf_2],
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="valid:0",
                target_key="เอกสารประกวดราคา",
                status="valid",
                required=True,
                artifact_index=1,
            ),
        ),
    )
    assert len(full_bound_failed.invalid_reasons) == 2
    assert full_bound_failed.target_outcomes[0].status == "valid"
    assert full_bound_failed.target_outcomes[0].artifact_index == 0
    mat_1 = reconstruct_collection_for_ingest(
        {"downloaded_documents": full_bound_failed}
    )
    assert isinstance(mat_1, DocumentCollectionResult)
    assert mat_1.is_complete is False
    assert (
        sum(
            1
            for o in mat_1.target_outcomes
            if o.status == "valid" and o.artifact_index == 0
        )
        == 1
    )
    assert (
        sum(1 for o in mat_1.target_outcomes if o.status == "invalid" and o.required)
        == 2
    )
    mat_2 = reconstruct_collection_for_ingest({"downloaded_documents": mat_1})
    assert mat_2 == mat_1


def test_r4_final_polish_evidence_sanitizer_same_key_order_truncation_and_idempotence(
    tmp_path: Path,
) -> None:
    import json

    from egp_crawler_core.document_collection import sanitize_provenance_text
    from egp_crawler_core.download_observation import (
        DownloadAcquisitionError,
        _combine_scoped_labels,
        sanitize_evidence_text,
        typed_failure_reason,
    )
    from egp_document_classifier import summarize_artifact_evidence
    from egp_worker.browser_downloads import _merge_parent_section_label
    from egp_worker.workflows.document_ingest import (
        reconstruct_collection_for_ingest,
        sanitize_task_payload,
    )

    sentinel = "FINAL_POLISH_SENTINEL_777"
    dirty_samples = (
        f'failed {{"access_token":"{sentinel}"}}',
        f'token="prefix {sentinel} suffix"',
        f"password: {sentinel}",
        f'failed {{"password":"foo\\" {sentinel}"}}',
        f'{{"cookie": "{sentinel}"}}',
        f'{{"authorization": "Basic {sentinel}"}}',
        f'{{"url":"https://example.invalid","authorization":"Basic {sentinel}"}}',
        f'{{"url":"https://example.invalid","authorization":["Basic {sentinel}"]}}',
        f'{{"url":"https://example.invalid","authorization":["Basic a[0] {sentinel}"]}}',
        f'{{"url":"https://example.invalid","authorization":[["Basic {sentinel}"]]}}',
        f'{{"url":"https://example.invalid","secret":{{"msg":"hello }} {sentinel}"}}}}',
        f'{{"url":"https://example.invalid","authorization":["Basic {sentinel}',
        f"https://example.invalid Authorization=Basic {sentinel}",
        f'https://example.invalid Authorization=Digest username="alice", response="{sentinel}"',
        f"https://example.invalid Cookie=a=1; b={sentinel}",
        f'Cookie=a="1; 2"; b={sentinel}',
        f'Cookie=a="prefix {sentinel}"',
        f'Cookie="a=1"; b={sentinel}',
        f'Cookie="a=1"; b= {sentinel}',
        f'Cookie="a=1"; b = "{sentinel}"',
        f"Cookie=a = 1; b = {sentinel}",
        f'Set-Cookie=sid="123 {sentinel}"; HttpOnly',
        f'Set-Cookie="sid=1"; ext={sentinel}',
        f'Set-Cookie="sid=1"; ext = {sentinel}',
        f'Set-Cookie="sid=1"; ext = "{sentinel}"',
        f"Set-Cookie=sid=123; {sentinel}=456",
        f"Authorization=Token {sentinel}",
        f"Proxy-Authorization=Token {sentinel}",
        f"Authorization=AWS4-HMAC-SHA256 Credential=AKIA/s3, SignedHeaders=host;x-amz-date, Signature={sentinel}",
        f"Authorization=AWS4-HMAC-SHA256 Credential=AKIA/s3, SignedHeaders=host;x-amz-date, Signature= {sentinel}",
        f'Authorization=Custom realm.id="1", sig={sentinel}',
        f'Authorization=Custom realm.id="1", sig= {sentinel}',
        f'Authorization=Custom realm.id="1", sig ={sentinel}',
        f"Authorization=Custom foo=1; bar={sentinel}",
        f'Authorization=Custom foo=1;bar="{sentinel}"',
        f"Authorization=Custom foo=1;bar='{sentinel}'",
        f'Authorization=Custom foo=;bar="{sentinel}"',
        f'Authorization=Custom foo=1;;bar="{sentinel}"',
        f'Digest username="alice", response= {sentinel}',
        f'Digest foo=1;bar="{sentinel}"',
        f"x-api-key: {sentinel}",
        f"db_password={sentinel}",
        f"_token={sentinel}",
        f"--token={sentinel}",
        f'{{"url":"https://example.invalid/dl?token=1,{sentinel}","authorization":"Basic OTHER"}}',
        f'{{"url":"https://alice,ops:{sentinel}@example.invalid/","authorization":"Basic OTHER"}}',
        f'{{"url":"data:text/plain;base64,{sentinel}","authorization":"Basic OTHER"}}',
        f'{{"url":"https://example.invalid/dl?ids=1,{sentinel}","authorization":"Basic OTHER"}}',
        f"https://example.invalid/download?x=(1){sentinel}",
        f"http://[::1]:8080/{sentinel}/path",
        f"client_secret: {sentinel}",
        f"api-key: {sentinel}",
    )
    reason_only_unsafe_sample = (
        f"fetch failed https://example.invalid/dl?token=abc {sentinel}"
    )
    assert (
        sanitize_provenance_text(
            f"https://example.invalid/dl?token=1,{sentinel} ร่างเอกสารประกวดราคา (TOR)"
        )
        == "ร่างเอกสารประกวดราคา (TOR)"
    )
    assert (
        sanitize_provenance_text(f"token={sentinel} ร่างเอกสารประกวดราคา (TOR)")
        == "ร่างเอกสารประกวดราคา (TOR)"
    )
    assert (
        sanitize_provenance_text("Authorization=Token YWJj= ร่างเอกสารประกวดราคา (TOR)")
        == "ร่างเอกสารประกวดราคา (TOR)"
    )
    assert (
        sanitize_provenance_text("Authorization=Token YWI== ร่างเอกสารประกวดราคา (TOR)")
        == "ร่างเอกสารประกวดราคา (TOR)"
    )
    assert (
        sanitize_provenance_text("token=YWJj= ร่างเอกสารประกวดราคา (TOR)")
        == "ร่างเอกสารประกวดราคา (TOR)"
    )
    assert (
        sanitize_provenance_text('Cookie="a=1" ร่างเอกสารประกวดราคา (TOR)')
        == "ร่างเอกสารประกวดราคา (TOR)"
    )
    assert "ร่างเอกสารประกวดราคา" in sanitize_provenance_text(
        '{"cookie": "a=1", "label": "ร่างเอกสารประกวดราคา"}'
    )
    for exact_secret in ("SENTINEL", "IKS_SECRET_999", "sk_live_iKs"):
        for exact_sample in (
            f'Authorization=Custom realm.id="1", sig= {exact_secret}',
            f"Authorization=AWS4-HMAC-SHA256 Credential=AKIA/s3, SignedHeaders=host;x-amz-date, Signature= {exact_secret}",
            f'Digest username="alice", response= {exact_secret}',
        ):
            assert sanitize_provenance_text(exact_sample, maximum=256) == ""
            ev_exact = sanitize_evidence_text(exact_sample, maximum=256)
            for frag in (exact_secret, exact_secret[-4:]):
                assert frag not in ev_exact

    # Linear-time ReDoS stress guard: colon-, bracket-, dash-, underscore-, and token-dense inputs < 250ms
    import time

    from egp_crawler_core.document_collection import sanitize_failure_reason
    from egp_document_classifier.classifier import _sanitize_evidence_reason

    colon_stress = "a:b:" * 2500
    bracket_stress = "[" * 20000
    dash_stress = "-" * 20000
    underscore_stress = "_" * 20000
    token_stress = "-token" * 3333
    auth_semi_stress = "Authorization=Custom a=1" + ";a" * 5000
    cookie_space_stress = "Cookie=a" + " " * 10000 + "; b" + " " * 10000
    t0 = time.perf_counter()
    for stress_input in (
        colon_stress,
        bracket_stress,
        dash_stress,
        underscore_stress,
        token_stress,
        auth_semi_stress,
        cookie_space_stress,
    ):
        sanitize_provenance_text(stress_input, maximum=4096)
        sanitize_evidence_text(stress_input, maximum=128)
        sanitize_failure_reason(stress_input, maximum=256)
        _sanitize_evidence_reason(stress_input, maximum=256)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 250.0, (
        f"Sanitizer exceeded linear-time budget: {elapsed_ms:.1f}ms"
    )
    assert sentinel not in sanitize_provenance_text(
        f"alice,ops:{sentinel}@example.invalid", maximum=256
    )

    # 1. End-to-end two-stage and single-stage sanitization across provenance, evidence,
    #    AttemptEvidence, DocumentCollectionResult.acquisition_evidence, typed_failure_reason,
    #    summarize_artifact_evidence, sanitize_task_payload, and persisted CaptureCompletionCoordinator
    _, project_repo, _, _, _, coordinator = _create_sqlite_stack(
        tmp_path, "r4-secrets.sqlite3"
    )
    project = _make_project(project_repo, project_number="69120009301")
    sentinel_fragments = (sentinel, "POLISH", "SENTINEL", "777")
    for idx, sample in enumerate(dirty_samples):
        prov_cleaned = sanitize_provenance_text(sample, maximum=256)
        ev_cleaned = sanitize_evidence_text(sample, maximum=256)
        for frag in sentinel_fragments:
            assert frag not in prov_cleaned, (
                f"Fragment {frag!r} leaked in provenance for {sample!r}: {prov_cleaned!r}"
            )
            assert frag not in ev_cleaned, (
                f"Fragment {frag!r} leaked in evidence for {sample!r}: {ev_cleaned!r}"
            )
        assert (
            typed_failure_reason(DownloadAcquisitionError(sample))
            == "redacted_unsafe_reason"
        )

        attempt = AttemptIdentity(
            obligation_key=f"target:{idx}",
            target_key="เอกสารประกวดราคา",
            attempt_id=f"target:{idx}:a1",
            attempt_number=1,
        )
        obs_fail = ChannelObservation(
            obligation_key=attempt.obligation_key,
            attempt_id=attempt.attempt_id,
            channel="response",
            attribution="attributable",
            valid=False,
            failure_reason=sample,
        )
        resolved = resolve_attempt_observations(attempt, [obs_fail])
        ev_dict = resolved.evidence.to_sanitized_dict()
        assert resolved.reason == "redacted_unsafe_reason"
        assert ev_dict["failure_reason"] == "redacted_unsafe_reason"
        assert sentinel not in json.dumps(ev_dict)

        ev_summary = summarize_artifact_evidence(
            target_outcomes=[
                {"status": "failed", "required": True, "reason": resolved.reason}
            ],
            collection_status="failed",
        )
        assert sentinel not in json.dumps(ev_summary.to_dict())
        sanitized_payload = sanitize_task_payload(
            {
                "document_collection_reason": sample,
                "document_collection_error": sample,
                "artifact_evidence": {"completeness_reasons": [sample]},
                "raw_snapshot": {
                    "artifact_evidence": {"completeness_reasons": [sample]}
                },
            }
        )
        assert sentinel not in json.dumps(sanitized_payload)

        failed_col = DocumentCollectionResult(
            (),
            target_outcomes=(
                DocumentTargetOutcome(
                    obligation_key=f"target:{idx}",
                    target_key="เอกสารประกวดราคา",
                    status="failed",
                    required=True,
                    reason=resolved.reason,
                ),
            ),
            acquisition_evidence=[ev_dict],
        )
        exec_res = coordinator.execute_capture(
            tenant_id=TENANT_A,
            project_id=project.id,
            operation_key=f"r4-secret-op-{idx}",
            origin="worker",
            downloaded_documents=failed_col,
            allow_promotion=True,
        )
        assert exec_res.operation.status is CaptureCompletionStatus.FAILED
        assert sentinel not in (exec_res.operation.failure_reason or "")
        for binding in exec_res.operation.bindings:
            assert sentinel not in (binding.failure_reason or "")

    # Free-text failure reason alongside an unsafe URL MUST fail closed to redacted_unsafe_reason
    # across two-stage AttemptEvidence -> acquisition_evidence -> coordinator sinks
    assert (
        typed_failure_reason(DownloadAcquisitionError(reason_only_unsafe_sample))
        == "redacted_unsafe_reason"
    )
    reason_attempt = AttemptIdentity(
        obligation_key="target:reason-only",
        target_key="เอกสารประกวดราคา",
        attempt_id="target:reason-only:a1",
        attempt_number=1,
    )
    reason_resolved = resolve_attempt_observations(
        reason_attempt,
        [
            ChannelObservation(
                obligation_key=reason_attempt.obligation_key,
                attempt_id=reason_attempt.attempt_id,
                channel="response",
                attribution="attributable",
                valid=False,
                failure_reason=reason_only_unsafe_sample,
            )
        ],
    )
    assert reason_resolved.reason == "redacted_unsafe_reason"
    assert (
        reason_resolved.evidence.to_sanitized_dict()["failure_reason"]
        == "redacted_unsafe_reason"
    )
    assert sentinel not in json.dumps(reason_resolved.evidence.to_sanitized_dict())

    # 2. Same proposed obligation_key "k" with competing TOR & pricing targets MUST be order-independent
    good_bytes = valid_zip(b"r4 same key bytes", name="spec.txt")
    validated = validate_artifact(good_bytes, file_name="1.zip")
    generic_art = CapturedArtifact(
        file_name="1.zip",
        file_bytes=good_bytes,
        source_label="",
        source_status_text="ประกาศเชิญชวน",
        source_page_text="",
        project_state=None,
        sha256=validated.sha256,
        size_bytes=validated.size_bytes,
        verified_format=validated.format,
    )
    same_k_tor = {
        "obligation_key": "k",
        "target_key": "เอกสารประกวดราคา",
        "status": "valid",
        "required": True,
        "artifact_index": 0,
    }
    same_k_price = {
        "obligation_key": "k",
        "target_key": "ประกาศราคากลาง",
        "status": "valid",
        "required": True,
        "artifact_index": 0,
    }
    order_1 = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": DocumentCollectionResult([generic_art]),
            "document_collection_targets": [same_k_tor],
            "raw_snapshot": {"document_collection_targets": [same_k_price]},
        }
    )
    order_2 = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": DocumentCollectionResult([generic_art]),
            "document_collection_targets": [same_k_price],
            "raw_snapshot": {"document_collection_targets": [same_k_tor]},
        }
    )
    assert isinstance(order_1, DocumentCollectionResult)
    assert isinstance(order_2, DocumentCollectionResult)
    assert [(o.obligation_key, o.target_key) for o in order_1.target_outcomes] == [
        (o.obligation_key, o.target_key) for o in order_2.target_outcomes
    ]

    # 3. Repeated conflicting-envelope reconstruction MUST be idempotent ([k, k:1] forever)
    base_k = DocumentCollectionResult(
        [generic_art],
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="k",
                target_key="เอกสารประกวดราคา",
                status="valid",
                required=True,
                artifact_index=0,
            ),
        ),
    )
    conflict_fail = {
        "obligation_key": "k",
        "target_key": "เอกสารประกวดราคา",
        "status": "failed",
        "required": True,
        "reason": "upstream_error",
    }
    r_first = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": base_k,
            "document_collection_targets": [conflict_fail],
            "raw_snapshot": {"document_collection_targets": [conflict_fail]},
        }
    )
    r_second = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": r_first,
            "document_collection_targets": [conflict_fail],
            "raw_snapshot": {"document_collection_targets": [conflict_fail]},
        }
    )
    r_third = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": r_second,
            "document_collection_targets": [conflict_fail],
            "raw_snapshot": {"document_collection_targets": [conflict_fail]},
        }
    )
    assert isinstance(r_third, DocumentCollectionResult)
    assert [o.obligation_key for o in r_first.target_outcomes] == ["k", "k:1"]
    assert [o.obligation_key for o in r_second.target_outcomes] == ["k", "k:1"]
    assert [o.obligation_key for o in r_third.target_outcomes] == ["k", "k:1"]

    # Explicit sibling k:1 without k MUST NOT collapse envelope k (symmetric with k + k:1)
    base_k1 = DocumentCollectionResult(
        [generic_art],
        target_outcomes=(
            DocumentTargetOutcome(
                obligation_key="k:1",
                target_key="เอกสารประกวดราคา",
                status="valid",
                required=True,
                artifact_index=0,
            ),
        ),
    )
    explicit_k_env = {
        "obligation_key": "k",
        "target_key": "เอกสารประกวดราคา",
        "status": "valid",
        "required": True,
        "artifact_index": 0,
    }
    explicit_k1_env = {
        "obligation_key": "k:1",
        "target_key": "เอกสารประกวดราคา",
        "status": "valid",
        "required": True,
        "artifact_index": 0,
    }
    sym_a = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": base_k1,
            "document_collection_targets": [explicit_k_env],
        }
    )
    sym_b = reconstruct_collection_for_ingest(
        {
            "downloaded_documents": base_k,
            "document_collection_targets": [explicit_k1_env],
        }
    )
    assert isinstance(sym_a, DocumentCollectionResult)
    assert isinstance(sym_b, DocumentCollectionResult)
    assert {o.obligation_key for o in sym_a.target_outcomes} == {"k", "k:1"}
    assert {o.obligation_key for o in sym_b.target_outcomes} == {"k", "k:1"}

    # 4. Truncation MUST NOT manufacture standalone TOR from "a"*252 + " TOR2.zip"
    #    AND >4096-char labels MUST preserve trailing pricing markers
    tricky_tor2 = ("a" * 252) + " TOR2.zip"
    assert classify_document(label="1.zip", parent_section_label=tricky_tor2) == (
        DocumentType.OTHER,
        DocumentPhase.UNKNOWN,
    )
    huge_price = ("ก" * 4200) + "ประกาศราคากลาง"
    for merger in (
        lambda a, b: _merge_parent_section_label(a, b, maximum=256),
        lambda a, b: _combine_scoped_labels([a, b], maximum=256),
    ):
        bounded_tor2 = merger(tricky_tor2, "")
        assert len(bounded_tor2) <= 256
        assert classify_document(label="1.zip", parent_section_label=bounded_tor2) == (
            DocumentType.OTHER,
            DocumentPhase.UNKNOWN,
        )
        merged_huge = merger("เอกสารประกวดราคา", huge_price)
        assert len(merged_huge) <= 256
        assert classify_document(label="1.zip", parent_section_label=merged_huge) == (
            DocumentType.OTHER,
            DocumentPhase.UNKNOWN,
        )
