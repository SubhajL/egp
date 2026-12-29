"""Worker-side document ingestion helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path

from egp_crawler_core.document_collection import DocumentCollectionResult
from egp_db.google_drive import (
    GoogleDriveClient,
    GoogleDriveOAuthConfig,
    normalize_google_drive_scopes,
)
from egp_domain.capture_completion import (
    CaptureCompletionCoordinator,
    CaptureExecutionResult,
)
from egp_domain.document_ingest import DocumentIngestService
from egp_db.onedrive import (
    OneDriveClient,
    OneDriveOAuthConfig,
    normalize_onedrive_scopes,
)
from egp_db.repositories.admin_repo import create_admin_repository
from egp_db.repositories.audit_repo import create_audit_repository
from egp_db.repositories.capture_completion_repo import (
    create_capture_completion_repository,
)
from egp_db.repositories.document_repo import (
    SqlDocumentRepository,
    StoreDocumentResult,
    create_artifact_store,
    create_document_repository,
)
from egp_db.repositories.project_repo import create_project_repository
from egp_db.storage_credentials import StorageCredentialCipher
from egp_db.tenant_storage_resolver import TenantArtifactStoreResolver


def _google_drive_config_from_env() -> GoogleDriveOAuthConfig | None:
    client_id = os.getenv("EGP_GOOGLE_DRIVE_CLIENT_ID", "").strip()
    client_secret = os.getenv("EGP_GOOGLE_DRIVE_CLIENT_SECRET", "").strip()
    redirect_uri = os.getenv("EGP_GOOGLE_DRIVE_REDIRECT_URI", "").strip()
    if not client_id or not client_secret or not redirect_uri:
        return None
    raw_scopes = os.getenv("EGP_GOOGLE_DRIVE_SCOPES", "").strip()
    scopes = tuple(scope.strip() for scope in raw_scopes.split(",") if scope.strip())
    return GoogleDriveOAuthConfig(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        scopes=normalize_google_drive_scopes(scopes),
    )


def _onedrive_config_from_env() -> OneDriveOAuthConfig | None:
    client_id = os.getenv("EGP_ONEDRIVE_CLIENT_ID", "").strip()
    client_secret = os.getenv("EGP_ONEDRIVE_CLIENT_SECRET", "").strip()
    redirect_uri = os.getenv("EGP_ONEDRIVE_REDIRECT_URI", "").strip()
    if not client_id or not client_secret or not redirect_uri:
        return None
    raw_scopes = os.getenv("EGP_ONEDRIVE_SCOPES", "").strip()
    scopes = tuple(scope.strip() for scope in raw_scopes.split(",") if scope.strip())
    return OneDriveOAuthConfig(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        scopes=normalize_onedrive_scopes(scopes),
    )


def _resolve_worker_document_repository(
    *,
    resolved_artifact_root: Path,
    resolved_database_url: str,
    artifact_storage_backend: str = "local",
    artifact_bucket: str | None = None,
    artifact_prefix: str = "",
    s3_client=None,
    supabase_url: str | None = None,
    supabase_service_role_key: str | None = None,
    supabase_client=None,
    storage_credentials_secret: str | None = None,
    google_drive_oauth_config: GoogleDriveOAuthConfig | None = None,
    google_drive_client=None,
    onedrive_oauth_config: OneDriveOAuthConfig | None = None,
    onedrive_client=None,
) -> SqlDocumentRepository:
    managed_artifact_store = create_artifact_store(
        storage_backend=artifact_storage_backend,
        artifact_root=resolved_artifact_root,
        s3_bucket=artifact_bucket,
        s3_prefix=artifact_prefix,
        s3_client=s3_client,
        supabase_url=supabase_url,
        supabase_service_role_key=supabase_service_role_key,
        supabase_client=supabase_client,
    )
    resolved_storage_credentials_secret = (
        storage_credentials_secret
        if storage_credentials_secret is not None
        else os.getenv("EGP_STORAGE_CREDENTIALS_SECRET", "").strip() or None
    )
    credential_cipher = (
        StorageCredentialCipher(resolved_storage_credentials_secret)
        if resolved_storage_credentials_secret is not None
        else None
    )
    admin_repository = create_admin_repository(database_url=resolved_database_url)
    tenant_artifact_store_resolver = TenantArtifactStoreResolver(
        admin_repository=admin_repository,
        managed_artifact_store=managed_artifact_store,
        credential_cipher=credential_cipher,
        google_drive_oauth_config=google_drive_oauth_config or _google_drive_config_from_env(),
        google_drive_client=google_drive_client or GoogleDriveClient(),
        onedrive_oauth_config=onedrive_oauth_config or _onedrive_config_from_env(),
        onedrive_client=onedrive_client or OneDriveClient(),
    )
    return create_document_repository(
        database_url=resolved_database_url,
        storage_backend=artifact_storage_backend,
        artifact_root=resolved_artifact_root,
        s3_bucket=artifact_bucket,
        s3_prefix=artifact_prefix,
        s3_client=s3_client,
        supabase_url=supabase_url,
        supabase_service_role_key=supabase_service_role_key,
        supabase_client=supabase_client,
        artifact_store_resolver=tenant_artifact_store_resolver,
    )


def execute_captured_documents(
    *,
    artifact_root: Path | str,
    database_url: str | None = None,
    artifact_storage_backend: str = "local",
    artifact_bucket: str | None = None,
    artifact_prefix: str = "",
    s3_client=None,
    supabase_url: str | None = None,
    supabase_service_role_key: str | None = None,
    supabase_client=None,
    storage_credentials_secret: str | None = None,
    google_drive_oauth_config: GoogleDriveOAuthConfig | None = None,
    google_drive_client=None,
    onedrive_oauth_config: OneDriveOAuthConfig | None = None,
    onedrive_client=None,
    repository: SqlDocumentRepository | None = None,
    tenant_id: str,
    project_id: str,
    downloaded_documents: DocumentCollectionResult | Sequence[Mapping[str, object]],
    origin: str = "worker",
    run_id: str | None = None,
    task_id: str | None = None,
    operation_key: str | None = None,
    source_status_text: str = "",
    source_page_text: str = "",
    project_state: str | None = None,
    raw_snapshot: dict[str, object] | None = None,
    allow_promotion: bool = True,
    actor_subject: str = "system:worker",
) -> CaptureExecutionResult:
    resolved_artifact_root = Path(artifact_root)
    resolved_database_url = (
        database_url or f"sqlite+pysqlite:///{resolved_artifact_root / 'document_metadata.sqlite3'}"
    )
    if repository is None:
        repository = _resolve_worker_document_repository(
            resolved_artifact_root=resolved_artifact_root,
            resolved_database_url=resolved_database_url,
            artifact_storage_backend=artifact_storage_backend,
            artifact_bucket=artifact_bucket,
            artifact_prefix=artifact_prefix,
            s3_client=s3_client,
            supabase_url=supabase_url,
            supabase_service_role_key=supabase_service_role_key,
            supabase_client=supabase_client,
            storage_credentials_secret=storage_credentials_secret,
            google_drive_oauth_config=google_drive_oauth_config,
            google_drive_client=google_drive_client,
            onedrive_oauth_config=onedrive_oauth_config,
            onedrive_client=onedrive_client,
        )
    project_repository = create_project_repository(
        database_url=resolved_database_url,
        bootstrap_schema=False,
    )
    audit_repository = create_audit_repository(
        database_url=resolved_database_url,
        bootstrap_schema=False,
    )
    capture_completion_repository = create_capture_completion_repository(
        database_url=resolved_database_url,
        bootstrap_schema=False,
    )
    coordinator = CaptureCompletionCoordinator(
        document_repository=repository,
        capture_completion_repository=capture_completion_repository,
        project_repository=project_repository,
        audit_repository=audit_repository,
    )
    return coordinator.execute_capture(
        tenant_id=tenant_id,
        project_id=project_id,
        operation_key=(operation_key or None),
        origin=origin,
        downloaded_documents=downloaded_documents,
        source_status_text=source_status_text,
        source_page_text=source_page_text,
        project_state=project_state,
        run_id=run_id,
        task_id=task_id,
        raw_snapshot=raw_snapshot,
        actor_subject=actor_subject,
        allow_promotion=allow_promotion,
        require_audit=True,
    )


def ingest_document_artifact(
    *,
    artifact_root: Path | str,
    database_url: str | None = None,
    artifact_storage_backend: str = "local",
    artifact_bucket: str | None = None,
    artifact_prefix: str = "",
    s3_client=None,
    supabase_url: str | None = None,
    supabase_service_role_key: str | None = None,
    supabase_client=None,
    storage_credentials_secret: str | None = None,
    google_drive_oauth_config: GoogleDriveOAuthConfig | None = None,
    google_drive_client=None,
    onedrive_oauth_config: OneDriveOAuthConfig | None = None,
    onedrive_client=None,
    repository: SqlDocumentRepository | None = None,
    tenant_id: str,
    project_id: str,
    file_name: str,
    file_bytes: bytes,
    source_label: str,
    source_status_text: str,
    source_page_text: str = "",
    project_state: str | None = None,
) -> StoreDocumentResult:
    resolved_artifact_root = Path(artifact_root)
    resolved_database_url = (
        database_url or f"sqlite+pysqlite:///{resolved_artifact_root / 'document_metadata.sqlite3'}"
    )
    if repository is None:
        repository = _resolve_worker_document_repository(
            resolved_artifact_root=resolved_artifact_root,
            resolved_database_url=resolved_database_url,
            artifact_storage_backend=artifact_storage_backend,
            artifact_bucket=artifact_bucket,
            artifact_prefix=artifact_prefix,
            s3_client=s3_client,
            supabase_url=supabase_url,
            supabase_service_role_key=supabase_service_role_key,
            supabase_client=supabase_client,
            storage_credentials_secret=storage_credentials_secret,
            google_drive_oauth_config=google_drive_oauth_config,
            google_drive_client=google_drive_client,
            onedrive_oauth_config=onedrive_oauth_config,
            onedrive_client=onedrive_client,
        )
    document_ingest_service = DocumentIngestService(
        repository,
        project_repository=create_project_repository(
            database_url=resolved_database_url,
            bootstrap_schema=False,
        ),
        capture_completion_repository=create_capture_completion_repository(
            database_url=resolved_database_url,
            bootstrap_schema=False,
        ),
        audit_repository=create_audit_repository(database_url=resolved_database_url),
    )
    return document_ingest_service.ingest_document_bytes(
        tenant_id=tenant_id,
        project_id=project_id,
        file_name=file_name,
        file_bytes=file_bytes,
        source_label=source_label,
        source_status_text=source_status_text,
        source_page_text=source_page_text,
        project_state=project_state,
        actor_subject="system:worker",
    )
