"""Behavioral RED/GREEN acceptance tests for C1-E verified artifact serving and rollback."""

from __future__ import annotations

import base64
from pathlib import Path

from fastapi.testclient import TestClient

from tests.support.app_factory import create_test_app as create_app
from egp_db.repositories.project_repo import build_project_upsert_record
from egp_shared_types.enums import ProcurementType, ProjectState
from tests.support.artifact_fixtures import valid_pdf

TENANT_ID = "11111111-1111-1111-1111-111111111111"


def _create_entitled_client(tmp_path: Path, **kwargs) -> TestClient:
    from tests.phase1.test_documents_api import seed_active_subscription

    client = TestClient(
        create_app(
            artifact_root=tmp_path / "artifacts",
            database_url=f"sqlite+pysqlite:///{tmp_path / 'c1-serve.sqlite3'}",
            auth_required=False,
            bootstrap_schema=True,
            **kwargs,
        )
    )
    seed_active_subscription(client)
    return client


def _seed_project(client: TestClient) -> str:
    project = client.app.state.project_repository.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="69109052900",
            search_name="โครงการทดสอบส่งมอบ",
            detail_name="โครงการทดสอบส่งมอบ",
            project_name="โครงการทดสอบส่งมอบ",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-05-01",
            budget_amount="1000000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )
    return project.id


def test_verified_download_sets_hardened_attachment_headers(tmp_path: Path) -> None:
    client = _create_entitled_client(tmp_path)
    project_id = _seed_project(client)
    pdf_bytes = valid_pdf("verified serving")
    ingest = client.post(
        "/v1/documents/ingest",
        json={
            "tenant_id": TENANT_ID,
            "project_id": project_id,
            "file_name": "tor.pdf",
            "content_base64": base64.b64encode(pdf_bytes).decode("ascii"),
            "source_label": "เอกสารประกวดราคา",
            "source_status_text": "ประกาศเชิญชวน",
        },
    )
    assert ingest.status_code == 201
    document_id = ingest.json()["document"]["id"]

    response = client.get(
        f"/v1/documents/{document_id}/download",
        params={"tenant_id": TENANT_ID},
    )
    assert response.status_code == 200
    assert response.content == pdf_bytes
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert "sandbox" in (response.headers.get("content-security-policy") or "")
    assert response.headers.get("x-frame-options") == "DENY"
    assert response.headers.get("referrer-policy") == "no-referrer"
    assert response.headers["content-disposition"].startswith("attachment;")


def test_tampered_storage_bytes_rejected_even_with_matching_etag(
    tmp_path: Path,
) -> None:
    artifact_root = tmp_path / "artifacts"
    client = _create_entitled_client(tmp_path)
    project_id = _seed_project(client)
    pdf_bytes = valid_pdf("original verified bytes")
    ingest = client.post(
        "/v1/documents/ingest",
        json={
            "tenant_id": TENANT_ID,
            "project_id": project_id,
            "file_name": "tor.pdf",
            "content_base64": base64.b64encode(pdf_bytes).decode("ascii"),
            "source_label": "เอกสารประกวดราคา",
            "source_status_text": "ประกาศเชิญชวน",
        },
    )
    doc = ingest.json()["document"]
    document_id = doc["id"]
    storage_key = doc["storage_key"]
    blob_path = artifact_root / storage_key
    blob_path.write_bytes(b"<html>tampered</html>")

    response = client.get(
        f"/v1/documents/{document_id}/download",
        params={"tenant_id": TENANT_ID},
    )
    assert response.status_code in {403, 422}

    conditional = client.get(
        f"/v1/documents/{document_id}/download",
        params={"tenant_id": TENANT_ID},
        headers={"If-None-Match": f'"{doc["sha256"]}"'},
    )
    assert conditional.status_code in {403, 422}

    link_resp = client.get(
        f"/v1/documents/{document_id}/download-link",
        params={"tenant_id": TENANT_ID},
    )
    assert link_resp.status_code in {403, 422}


def test_unverified_and_quarantined_documents_are_blocked_until_rollback_flag_disabled(
    tmp_path: Path, monkeypatch
) -> None:
    import pytest
    from sqlalchemy import text

    from egp_api.config import get_verified_artifact_serving_enforced

    client = _create_entitled_client(tmp_path)
    project_id = _seed_project(client)
    pdf_bytes = valid_pdf("legacy-unverified")
    ingest = client.post(
        "/v1/documents/ingest",
        json={
            "tenant_id": TENANT_ID,
            "project_id": project_id,
            "file_name": "legacy.pdf",
            "content_base64": base64.b64encode(pdf_bytes).decode("ascii"),
            "source_label": "เอกสารประกวดราคา",
            "source_status_text": "ประกาศเชิญชวน",
        },
    )
    assert ingest.status_code == 201
    doc = ingest.json()["document"]
    document_id = doc["id"]

    # Simulate pre-C1 unverified row (NULL status)
    with client.app.state.db_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE documents SET artifact_verification_status = NULL WHERE id = :id"
            ),
            {"id": document_id},
        )

    blocked_dl = client.get(
        f"/v1/documents/{document_id}/download",
        params={"tenant_id": TENANT_ID},
    )
    blocked_link = client.get(
        f"/v1/documents/{document_id}/download-link",
        params={"tenant_id": TENANT_ID},
    )
    blocked_etag = client.get(
        f"/v1/documents/{document_id}/download",
        params={"tenant_id": TENANT_ID},
        headers={"If-None-Match": f'"{doc["sha256"]}"'},
    )
    assert blocked_dl.status_code == 422
    assert blocked_link.status_code == 422
    assert blocked_etag.status_code == 422

    # Simulate quarantined row
    with client.app.state.db_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE documents SET artifact_verification_status = 'quarantined' WHERE id = :id"
            ),
            {"id": document_id},
        )
    quarantined_dl = client.get(
        f"/v1/documents/{document_id}/download",
        params={"tenant_id": TENANT_ID},
    )
    assert quarantined_dl.status_code == 422

    # Malformed rollback flag fails closed with RuntimeError
    monkeypatch.setenv("EGP_VERIFIED_ARTIFACT_SERVING_ENFORCED", "maybe")
    with pytest.raises(RuntimeError, match="EGP_VERIFIED_ARTIFACT_SERVING_ENFORCED"):
        get_verified_artifact_serving_enforced()

    # Explicit rollback flag ("false") restores legacy serving for unverified rows
    monkeypatch.setenv("EGP_VERIFIED_ARTIFACT_SERVING_ENFORCED", "false")
    assert get_verified_artifact_serving_enforced() is False
    client.app.state.document_ingest_service._verified_artifact_serving_enforced = None
    with client.app.state.db_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE documents SET artifact_verification_status = NULL WHERE id = :id"
            ),
            {"id": document_id},
        )
    rollback_dl = client.get(
        f"/v1/documents/{document_id}/download",
        params={"tenant_id": TENANT_ID},
    )
    assert rollback_dl.status_code == 200
    assert rollback_dl.content == pdf_bytes


def test_download_headers_sanitize_content_disposition_and_reject_bad_forwarded_host(
    tmp_path: Path,
) -> None:
    from egp_api.routes.documents import _build_content_disposition

    sanitized = _build_content_disposition('..\\evil"\r\nX-Injected: 1.pdf')
    assert "\r" not in sanitized
    assert "\n" not in sanitized
    assert ".." not in sanitized
    assert sanitized.startswith("attachment;")

    client = _create_entitled_client(tmp_path)
    project_id = _seed_project(client)
    ingest = client.post(
        "/v1/documents/ingest",
        json={
            "tenant_id": TENANT_ID,
            "project_id": project_id,
            "file_name": "tor.pdf",
            "content_base64": base64.b64encode(valid_pdf("host-check")).decode("ascii"),
            "source_label": "เอกสารประกวดราคา",
            "source_status_text": "ประกาศเชิญชวน",
        },
    )
    document_id = ingest.json()["document"]["id"]
    resp = client.get(
        f"/v1/documents/{document_id}/download-link",
        params={"tenant_id": TENANT_ID},
        headers={
            "x-forwarded-proto": "https",
            "x-forwarded-host": "evil.example/path@attacker",
        },
    )
    assert resp.status_code == 200
    assert "evil.example" not in resp.json()["url"]
    assert "attacker" not in resp.json()["url"]


def test_r1_delivery_regressions_null_size_rollback_metadata_guard_backup_url_and_legacy_replay(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import pytest
    from egp_db.repositories.document_models import DocumentArtifactUnverifiedError
    from egp_db.repositories.project_repo import build_project_upsert_record
    from egp_shared_types.enums import ProcurementType, ProjectState
    from sqlalchemy import text
    from tests.support.artifact_fixtures import valid_pdf

    # 1. M2: Rollback download with size_bytes = NULL omits Content-Length: 0 and returns full bytes
    monkeypatch.setenv("EGP_VERIFIED_ARTIFACT_SERVING_ENFORCED", "false")
    client_rb = _create_entitled_client(tmp_path)
    app_rb = client_rb.app
    project = app_rb.state.project_repository.upsert_project(
        build_project_upsert_record(
            tenant_id=TENANT_ID,
            project_number="69109053301",
            search_name="โครงการทดสอบดาวน์โหลด",
            detail_name="โครงการทดสอบดาวน์โหลด",
            project_name="โครงการทดสอบดาวน์โหลด",
            organization_name="กรมตัวอย่าง",
            proposal_submission_date="2026-06-15",
            budget_amount="1000000.00",
            procurement_type=ProcurementType.SERVICES,
            project_state=ProjectState.OPEN_INVITATION,
        ),
        source_status_text="ประกาศเชิญชวน",
    )
    pdf_bytes = valid_pdf("legacy-null-size")
    stored = app_rb.state.document_repository.store_document(
        tenant_id=TENANT_ID,
        project_id=project.id,
        file_name="legacy-null.pdf",
        file_bytes=pdf_bytes,
        source_label="เอกสารประกวดราคา",
        source_status_text="ประกาศเชิญชวน",
    )
    with app_rb.state.document_repository._engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE documents SET size_bytes = NULL, artifact_verification_status = NULL WHERE id = :id"
            ),
            {"id": stored.document.id},
        )
    rb_resp = client_rb.get(
        f"/v1/documents/{stored.document.id}/download",
        params={"tenant_id": TENANT_ID},
    )
    assert rb_resp.status_code == 200
    assert rb_resp.content == pdf_bytes
    assert rb_resp.headers.get("content-length") != "0"

    # 2. M2 / LOW-2: DB CHECK constraint AND enforced _read_and_verify_document_content reject
    #    verified rows missing artifact_verified_format or artifact_verified_at
    from dataclasses import replace
    from egp_document_classifier.artifact_validation import DEFAULT_POLICY
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        with app_rb.state.document_repository._engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE documents SET size_bytes = :size_bytes, artifact_verification_status = 'verified', "
                    "artifact_verified_format = NULL WHERE id = :id"
                ),
                {"size_bytes": len(pdf_bytes), "id": stored.document.id},
            )
    incomplete_meta_doc = replace(
        stored.document,
        artifact_verification_status="verified",
        artifact_verified_format=None,
    )
    with pytest.raises(
        DocumentArtifactUnverifiedError,
        match="document_verification_metadata_incomplete",
    ):
        app_rb.state.document_repository._read_and_verify_document_content(
            tenant_id=TENANT_ID,
            document=incomplete_meta_doc,
            enforce_verified=True,
            policy=DEFAULT_POLICY,
        )

    # 3. M1 / MEDIUM-2: Legacy NULL-status duplicate replay reads primary first and fails on tampered primary
    doc_repo = app_rb.state.document_repository
    primary_pdf = valid_pdf("primary-vs-backup")
    primary_stored = doc_repo.store_document(
        tenant_id=TENANT_ID,
        project_id=project.id,
        file_name="dual-store.pdf",
        file_bytes=primary_pdf,
        source_label="ประกาศเชิญชวน",
        source_status_text="ประกาศเชิญชวน",
    )
    backup_key = f"backup/{primary_stored.document.id}/dual-store.pdf"
    doc_repo._artifact_store.put_bytes(key=backup_key, data=primary_pdf)
    # Tamper primary file while leaving managed backup intact and clearing verification status to NULL
    doc_repo._artifact_store.put_bytes(
        key=primary_stored.document.storage_key, data=b"<html>tampered</html>"
    )
    with doc_repo._engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE documents SET artifact_verification_status = NULL, "
                "managed_backup_storage_key = :backup_key WHERE id = :id"
            ),
            {"backup_key": backup_key, "id": primary_stored.document.id},
        )
    from egp_document_classifier.artifact_validation import ArtifactValidationError

    with pytest.raises(ArtifactValidationError, match="error_payload"):
        doc_repo.store_document(
            tenant_id=TENANT_ID,
            project_id=project.id,
            file_name="dual-store.pdf",
            file_bytes=primary_pdf,
            source_label="ประกาศเชิญชวน",
            source_status_text="ประกาศเชิญชวน",
        )
    reloaded = doc_repo.get_document(
        tenant_id=TENANT_ID, document_id=primary_stored.document.id
    )
    assert reloaded is not None
    assert reloaded.artifact_verification_status is None

    # 4. MEDIUM-6: get_download_url(enforce_verified=True) never returns broken primary URL when backup verified
    class _BrokenPrimaryStore:
        def iter_bytes(self, storage_key: str):
            raise OSError("primary unavailable")

        def get_bytes(self, storage_key: str) -> bytes:
            raise OSError("primary unavailable")

        def download_url(self, storage_key: str, expires_in: int = 300) -> str:
            return f"https://broken-primary.example/{storage_key}"

    class _ResolvedPrimary:
        provider = "s3"
        store = _BrokenPrimaryStore()

        @staticmethod
        def decode_storage_key(key: str) -> str:
            return key

    good_pdf = valid_pdf("backup-url-verified")
    good_doc = doc_repo.store_document(
        tenant_id=TENANT_ID,
        project_id=project.id,
        file_name="backup-url.pdf",
        file_bytes=good_pdf,
        source_label="ประกาศเชิญชวน",
        source_status_text="ประกาศเชิญชวน",
    )
    good_backup_key = f"backup/{good_doc.document.id}/backup-url.pdf"
    doc_repo._artifact_store.put_bytes(key=good_backup_key, data=good_pdf)
    with doc_repo._engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE documents SET managed_backup_storage_key = :backup_key WHERE id = :id"
            ),
            {"backup_key": good_backup_key, "id": good_doc.document.id},
        )
    doc_repo._resolve_artifact_store_for_storage_key = lambda **_kw: _ResolvedPrimary()
    verified_url = doc_repo.get_download_url(
        tenant_id=TENANT_ID,
        document_id=good_doc.document.id,
        enforce_verified=True,
    )
    assert "broken-primary.example" not in verified_url
    assert good_backup_key in verified_url
