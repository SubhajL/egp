"""Repository and storage bootstrap for the API application."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from egp_api.config import (
    get_artifact_bucket,
    get_artifact_prefix,
    get_artifact_root,
    get_artifact_storage_backend,
    get_auth_required,
    get_database_url,
    get_google_drive_client_id,
    get_google_drive_client_secret,
    get_google_drive_redirect_uri,
    get_google_drive_scopes,
    get_internal_worker_token,
    get_jwt_secret,
    get_jwt_audience,
    get_jwt_clock_skew_seconds,
    get_jwt_issuer,
    get_metrics_scrape_token,
    get_onedrive_client_id,
    get_onedrive_client_secret,
    get_onedrive_redirect_uri,
    get_onedrive_scopes,
    get_session_cookie_max_age_seconds,
    get_session_cookie_name,
    get_session_cookie_samesite,
    get_session_cookie_secure,
    get_storage_credentials_secret,
    get_supabase_service_role_key,
    get_supabase_url,
)
from egp_api.auth import JwtValidationPolicy
from egp_api.services.google_drive import (
    GoogleDriveClient,
    GoogleDriveOAuthConfig,
    normalize_google_drive_scopes,
)
from egp_api.services.onedrive import (
    OneDriveClient,
    OneDriveOAuthConfig,
    normalize_onedrive_scopes,
)
from egp_api.services.storage_credentials import StorageCredentialCipher
from egp_db.connection import create_shared_engine
from egp_db.repositories.audit_repo import create_audit_repository
from egp_db.repositories.admin_repo import create_admin_repository
from egp_db.repositories.auth_repo import create_auth_repository
from egp_db.repositories.billing_repo import create_billing_repository
from egp_db.repositories.capture_completion_repo import (
    create_capture_completion_repository,
)
from egp_db.repositories.crawler_agent_repo import create_crawler_agent_repository
from egp_db.repositories.crawler_runtime_repo import create_crawler_runtime_repository
from egp_db.repositories.discovery_job_repo import create_discovery_job_repository
from egp_db.repositories.document_capture_attempt_repo import (
    create_document_capture_attempt_repository,
)
from egp_db.repositories.document_repo import create_artifact_store, create_document_repository
from egp_db.repositories.line_payment_repo import create_line_payment_repository
from egp_db.repositories.notification_repo import create_notification_repository
from egp_db.repositories.operator_authority_repo import (
    create_operator_authority_repository,
)
from egp_db.repositories.profile_repo import create_profile_repository
from egp_db.repositories.project_repo import create_project_repository
from egp_db.repositories.recrawl_request_repo import create_recrawl_request_repository
from egp_db.repositories.run_repo import create_run_repository
from egp_db.repositories.support_repo import create_support_repository
from egp_db.repositories.tenant_entitlement_repo import create_tenant_entitlement_repository
from egp_db.repositories.webhook_heartbeat_repo import (
    create_webhook_heartbeat_repository,
)
from egp_db.tenant_storage_resolver import TenantArtifactStoreResolver


@dataclass(frozen=True, slots=True)
class RepositoryBundle:
    resolved_artifact_root: Path
    resolved_database_url: str
    resolved_artifact_storage_backend: str
    resolved_artifact_bucket: str | None
    resolved_artifact_prefix: str
    resolved_supabase_url: str | None
    resolved_supabase_service_role_key: str | None
    resolved_auth_required: bool
    resolved_internal_worker_token: str | None
    resolved_metrics_scrape_token: str | None
    resolved_jwt_secret: str | None
    resolved_jwt_validation_policy: JwtValidationPolicy | None
    resolved_storage_credentials_secret: str | None
    resolved_google_drive_oauth_config: GoogleDriveOAuthConfig | None
    resolved_google_drive_client: object
    resolved_onedrive_oauth_config: OneDriveOAuthConfig | None
    resolved_onedrive_client: object
    session_cookie_name: str
    session_cookie_max_age_seconds: int
    session_cookie_secure: bool
    session_cookie_samesite: str
    storage_credential_cipher: StorageCredentialCipher | None
    shared_engine: object
    admin_repository: object
    capture_completion_repository: object
    document_capture_attempt_repository: object
    document_repository: object
    project_repository: object
    billing_repository: object
    auth_repository: object
    audit_repository: object
    profile_repository: object
    run_repository: object
    notification_repository: object
    discovery_job_repository: object
    recrawl_request_repository: object
    crawler_agent_repository: object
    tenant_entitlement_repository: object
    support_repository: object
    line_payment_repository: object
    crawler_runtime_repository: object
    operator_authority_repository: object
    webhook_heartbeat_repository: object
    managed_artifact_store: object


def build_repository_bundle(
    *,
    artifact_root: Path | None,
    database_url: str | None,
    artifact_storage_backend: str | None,
    artifact_bucket: str | None,
    artifact_prefix: str | None,
    s3_client: object | None,
    supabase_url: str | None,
    supabase_service_role_key: str | None,
    supabase_client: object | None,
    auth_required: bool | None,
    jwt_secret: str | None,
    jwt_issuer: str | None,
    jwt_audience: str | None,
    jwt_clock_skew_seconds: int | str | None,
    storage_credentials_secret: str | None,
    google_drive_oauth_config: GoogleDriveOAuthConfig | None,
    google_drive_client: object | None,
    onedrive_oauth_config: OneDriveOAuthConfig | None,
    onedrive_client: object | None,
    internal_worker_token: str | None,
    metrics_scrape_token: str | None = None,
    bootstrap_schema: bool = False,
) -> RepositoryBundle:
    resolved_artifact_root = get_artifact_root(artifact_root)
    resolved_database_url = get_database_url(database_url, artifact_root=resolved_artifact_root)
    resolved_auth_required = get_auth_required(auth_required)
    resolved_internal_worker_token = get_internal_worker_token(internal_worker_token)
    resolved_metrics_scrape_token = get_metrics_scrape_token(metrics_scrape_token)
    resolved_jwt_secret = get_jwt_secret(jwt_secret)
    if resolved_auth_required and resolved_jwt_secret is None:
        raise RuntimeError("EGP_JWT_SECRET is required when authentication is enabled")
    resolved_jwt_validation_policy = None
    if resolved_auth_required:
        resolved_jwt_issuer = get_jwt_issuer(jwt_issuer)
        resolved_jwt_audience = get_jwt_audience(jwt_audience)
        if resolved_jwt_issuer is None:
            raise RuntimeError("EGP_JWT_ISSUER is required when authentication is enabled")
        if resolved_jwt_audience is None:
            raise RuntimeError("EGP_JWT_AUDIENCE is required when authentication is enabled")
        resolved_jwt_validation_policy = JwtValidationPolicy(
            issuer=resolved_jwt_issuer,
            audience=resolved_jwt_audience,
            clock_skew_seconds=get_jwt_clock_skew_seconds(jwt_clock_skew_seconds),
        )
    resolved_storage_credentials_secret = (
        get_storage_credentials_secret(storage_credentials_secret) or resolved_jwt_secret
    )
    resolved_google_drive_oauth_config = google_drive_oauth_config
    if resolved_google_drive_oauth_config is None:
        google_client_id = get_google_drive_client_id(None)
        google_client_secret = get_google_drive_client_secret(None)
        google_redirect_uri = get_google_drive_redirect_uri(None)
        if google_client_id and google_client_secret and google_redirect_uri:
            resolved_google_drive_oauth_config = GoogleDriveOAuthConfig(
                client_id=google_client_id,
                client_secret=google_client_secret,
                redirect_uri=google_redirect_uri,
                scopes=normalize_google_drive_scopes(get_google_drive_scopes(None)),
            )
    resolved_onedrive_oauth_config = onedrive_oauth_config
    if resolved_onedrive_oauth_config is None:
        onedrive_client_id = get_onedrive_client_id(None)
        onedrive_client_secret = get_onedrive_client_secret(None)
        onedrive_redirect_uri = get_onedrive_redirect_uri(None)
        if onedrive_client_id and onedrive_client_secret and onedrive_redirect_uri:
            resolved_onedrive_oauth_config = OneDriveOAuthConfig(
                client_id=onedrive_client_id,
                client_secret=onedrive_client_secret,
                redirect_uri=onedrive_redirect_uri,
                scopes=normalize_onedrive_scopes(get_onedrive_scopes(None)),
            )
    session_cookie_name = get_session_cookie_name(None)
    session_cookie_max_age_seconds = get_session_cookie_max_age_seconds(None)
    session_cookie_secure = get_session_cookie_secure(None)
    session_cookie_samesite = get_session_cookie_samesite(None)
    resolved_artifact_storage_backend = get_artifact_storage_backend(artifact_storage_backend)
    resolved_artifact_bucket = get_artifact_bucket(artifact_bucket)
    resolved_artifact_prefix = get_artifact_prefix(artifact_prefix)
    resolved_supabase_url = get_supabase_url(supabase_url)
    resolved_supabase_service_role_key = get_supabase_service_role_key(supabase_service_role_key)
    shared_engine = create_shared_engine(resolved_database_url)
    admin_repository = create_admin_repository(
        database_url=resolved_database_url,
        engine=shared_engine,
        bootstrap_schema=bootstrap_schema,
    )
    managed_artifact_store = create_artifact_store(
        storage_backend=resolved_artifact_storage_backend,
        artifact_root=resolved_artifact_root,
        s3_bucket=resolved_artifact_bucket,
        s3_prefix=resolved_artifact_prefix,
        s3_client=s3_client,
        supabase_url=resolved_supabase_url,
        supabase_service_role_key=resolved_supabase_service_role_key,
        supabase_client=supabase_client,
    )
    storage_credential_cipher = (
        StorageCredentialCipher(resolved_storage_credentials_secret)
        if resolved_storage_credentials_secret is not None
        else None
    )
    resolved_google_drive_client = google_drive_client or GoogleDriveClient()
    resolved_onedrive_client = onedrive_client or OneDriveClient()
    tenant_artifact_store_resolver = TenantArtifactStoreResolver(
        admin_repository=admin_repository,
        managed_artifact_store=managed_artifact_store,
        credential_cipher=storage_credential_cipher,
        google_drive_oauth_config=resolved_google_drive_oauth_config,
        google_drive_client=resolved_google_drive_client,
        onedrive_oauth_config=resolved_onedrive_oauth_config,
        onedrive_client=resolved_onedrive_client,
    )
    document_repository = create_document_repository(
        database_url=resolved_database_url,
        engine=shared_engine,
        artifact_store_resolver=tenant_artifact_store_resolver,
        storage_backend=resolved_artifact_storage_backend,
        artifact_root=resolved_artifact_root,
        s3_bucket=resolved_artifact_bucket,
        s3_prefix=resolved_artifact_prefix,
        s3_client=s3_client,
        supabase_url=resolved_supabase_url,
        supabase_service_role_key=resolved_supabase_service_role_key,
        supabase_client=supabase_client,
        bootstrap_schema=bootstrap_schema,
    )
    return RepositoryBundle(
        resolved_artifact_root=resolved_artifact_root,
        resolved_database_url=resolved_database_url,
        resolved_artifact_storage_backend=resolved_artifact_storage_backend,
        resolved_artifact_bucket=resolved_artifact_bucket,
        resolved_artifact_prefix=resolved_artifact_prefix,
        resolved_supabase_url=resolved_supabase_url,
        resolved_supabase_service_role_key=resolved_supabase_service_role_key,
        resolved_auth_required=resolved_auth_required,
        resolved_internal_worker_token=resolved_internal_worker_token,
        resolved_metrics_scrape_token=resolved_metrics_scrape_token,
        resolved_jwt_secret=resolved_jwt_secret,
        resolved_jwt_validation_policy=resolved_jwt_validation_policy,
        resolved_storage_credentials_secret=resolved_storage_credentials_secret,
        resolved_google_drive_oauth_config=resolved_google_drive_oauth_config,
        resolved_google_drive_client=resolved_google_drive_client,
        resolved_onedrive_oauth_config=resolved_onedrive_oauth_config,
        resolved_onedrive_client=resolved_onedrive_client,
        session_cookie_name=session_cookie_name,
        session_cookie_max_age_seconds=session_cookie_max_age_seconds,
        session_cookie_secure=session_cookie_secure,
        session_cookie_samesite=session_cookie_samesite,
        storage_credential_cipher=storage_credential_cipher,
        shared_engine=shared_engine,
        crawler_agent_repository=create_crawler_agent_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
            bootstrap_schema=bootstrap_schema,
        ),
        admin_repository=admin_repository,
        capture_completion_repository=create_capture_completion_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
            bootstrap_schema=bootstrap_schema,
        ),
        document_capture_attempt_repository=create_document_capture_attempt_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
            bootstrap_schema=bootstrap_schema,
        ),
        document_repository=document_repository,
        project_repository=create_project_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
            bootstrap_schema=bootstrap_schema,
        ),
        billing_repository=create_billing_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
            bootstrap_schema=bootstrap_schema,
        ),
        auth_repository=create_auth_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
            bootstrap_schema=bootstrap_schema,
        ),
        audit_repository=create_audit_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
            bootstrap_schema=bootstrap_schema,
        ),
        profile_repository=create_profile_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
            bootstrap_schema=bootstrap_schema,
        ),
        run_repository=create_run_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
            bootstrap_schema=bootstrap_schema,
        ),
        notification_repository=create_notification_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
            bootstrap_schema=bootstrap_schema,
        ),
        discovery_job_repository=create_discovery_job_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
            bootstrap_schema=bootstrap_schema,
        ),
        recrawl_request_repository=create_recrawl_request_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
            bootstrap_schema=bootstrap_schema,
        ),
        tenant_entitlement_repository=create_tenant_entitlement_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
            bootstrap_schema=bootstrap_schema,
        ),
        support_repository=create_support_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
        ),
        line_payment_repository=create_line_payment_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
            bootstrap_schema=bootstrap_schema,
        ),
        crawler_runtime_repository=create_crawler_runtime_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
            bootstrap_schema=bootstrap_schema,
        ),
        operator_authority_repository=create_operator_authority_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
            bootstrap_schema=bootstrap_schema,
        ),
        webhook_heartbeat_repository=create_webhook_heartbeat_repository(
            database_url=resolved_database_url,
            engine=shared_engine,
            bootstrap_schema=bootstrap_schema,
        ),
        managed_artifact_store=managed_artifact_store,
    )
