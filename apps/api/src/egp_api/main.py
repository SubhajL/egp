"""Packaged FastAPI application."""

from __future__ import annotations

import logging
from pathlib import Path
import threading

from fastapi import FastAPI

from egp_observability.metrics import instrument_fastapi_app

from egp_api.auth import require_metrics_scrape_token
from egp_api.bootstrap.background import (
    build_lifespan,
    discovery_dispatch_loop_enabled_for_database_url as _discovery_dispatch_loop_enabled_for_database_url,
    discovery_dispatch_route_kick_enabled as _discovery_dispatch_route_kick_enabled,
)
from egp_api.bootstrap.middleware import configure_http_pipeline
from egp_api.bootstrap.repositories import build_repository_bundle
from egp_api.bootstrap.services import configure_services
from egp_api.config import (
    get_crawler_agent_protocol,
    BackgroundRuntimeMode,
    get_background_runtime_mode,
    get_web_allow_origin_regex,
    get_web_allowed_origins,
    validate_background_runtime_topology,
)
from egp_api.services.discovery_dispatch import (
    DiscoveryDispatcher,
    DiscoveryDispatchRequest,
    DiscoveryPreDispatchResult,
)
from egp_api.services.discovery_worker_dispatcher import (
    DISCOVER_WORKER_TIMEOUT_SECONDS as _DISCOVER_WORKER_TIMEOUT_SECONDS,
    SubprocessDiscoveryDispatcher,
)
from egp_api.services.executor_drain_health import COMPATIBILITY_GAUGE_NAMES
from egp_api.services.google_drive import (
    GoogleDriveOAuthConfig,
)
from egp_api.services.onedrive import (
    OneDriveOAuthConfig,
)
from egp_api.services.payment_provider import PaymentProvider
from egp_notifications.service import EmailSender, SmtpConfig


_logger = logging.getLogger(__name__)
DISCOVER_WORKER_TIMEOUT_SECONDS = _DISCOVER_WORKER_TIMEOUT_SECONDS


def _make_discover_spawner(
    database_url: str,
    *,
    artifact_root: Path | None = None,
    artifact_storage_backend: str | None = None,
    artifact_bucket: str | None = None,
    artifact_prefix: str | None = None,
    supabase_url: str | None = None,
    supabase_service_role_key: str | None = None,
    run_repository=None,
    profile_repository=None,
) -> SubprocessDiscoveryDispatcher:
    """Return the subprocess-backed discovery dispatcher as a legacy callable spawner."""

    return SubprocessDiscoveryDispatcher(
        database_url,
        artifact_root=artifact_root,
        artifact_storage_backend=artifact_storage_backend,
        artifact_bucket=artifact_bucket,
        artifact_prefix=artifact_prefix,
        supabase_url=supabase_url,
        supabase_service_role_key=supabase_service_role_key,
        run_repository=run_repository,
        profile_repository=profile_repository,
    )


def _make_discovery_dispatcher(
    app: FastAPI,
) -> DiscoveryDispatcher:
    class _AppStateDiscoveryDispatcher:
        def prepare_for_dispatch(self) -> DiscoveryPreDispatchResult:
            spawner = getattr(app.state, "discover_spawner", None)
            prepare = getattr(spawner, "prepare_for_dispatch", None)
            if callable(prepare):
                return prepare()
            return DiscoveryPreDispatchResult.ready()

        def dispatch(self, request: DiscoveryDispatchRequest) -> None:
            self.dispatch_cancellable(request, cancellation_event=None)

        def dispatch_cancellable(
            self,
            request: DiscoveryDispatchRequest,
            *,
            cancellation_event: threading.Event | None,
        ) -> None:
            spawner = getattr(app.state, "discover_spawner", None)
            if spawner is None:
                return
            # Prefer the request-aware dispatch so trigger_type/live survive in
            # embedded mode (a `schedule` job must create a `schedule` run, or
            # the scheduler's due-tenant accounting refires every tick). Fall
            # back to the legacy 4-arg callable only for plain-callable doubles.
            cancellable_dispatch = getattr(spawner, "dispatch_cancellable", None)
            if callable(cancellable_dispatch):
                cancellable_dispatch(
                    request,
                    cancellation_event=cancellation_event,
                )
                return
            request_dispatch = getattr(spawner, "dispatch", None)
            if callable(request_dispatch):
                request_dispatch(request)
                return
            spawner(
                tenant_id=request.tenant_id,
                profile_id=request.profile_id,
                profile_type=request.profile_type,
                keyword=request.keyword,
            )

    return _AppStateDiscoveryDispatcher()


def create_app(
    *,
    crawler_agent_protocol: str | None = None,
    artifact_root: Path | None = None,
    database_url: str | None = None,
    artifact_storage_backend: str | None = None,
    artifact_bucket: str | None = None,
    artifact_prefix: str | None = None,
    s3_client=None,
    supabase_url: str | None = None,
    supabase_service_role_key: str | None = None,
    supabase_client=None,
    auth_required: bool | None = None,
    jwt_secret: str | None = None,
    jwt_issuer: str | None = None,
    jwt_audience: str | None = None,
    jwt_clock_skew_seconds: int | str | None = None,
    storage_credentials_secret: str | None = None,
    google_drive_oauth_config: GoogleDriveOAuthConfig | None = None,
    google_drive_client=None,
    onedrive_oauth_config: OneDriveOAuthConfig | None = None,
    onedrive_client=None,
    smtp_config: SmtpConfig | None = None,
    notification_email_sender: EmailSender | None = None,
    payment_provider: PaymentProvider | None = None,
    payment_base_url: str | None = None,
    promptpay_proxy_id: str | None = None,
    opn_public_key: str | None = None,
    opn_secret_key: str | None = None,
    opn_webhook_secret: str | None = None,
    stripe_secret_key: str | None = None,
    stripe_webhook_secret: str | None = None,
    stripe_publishable_key: str | None = None,
    payment_callback_secret: str | None = None,
    web_allowed_origins: list[str] | None = None,
    internal_worker_token: str | None = None,
    metrics_scrape_token: str | None = None,
    background_runtime_mode: BackgroundRuntimeMode | str | None = None,
    expected_executor_topology: str | None = None,
    crawler_agent_id: str | None = None,
    bootstrap_schema: bool = False,
    public_signup_enabled: bool | str | None = None,
    pilot_exposure_mode: str | None = None,
    pilot_allowed_tenant_ids: list[str] | tuple[str, ...] | frozenset[str] | str | None = None,
    pilot_invited_user_emails: list[str] | tuple[str, ...] | frozenset[str] | str | None = None,
) -> FastAPI:
    resolved_web_allowed_origins = get_web_allowed_origins(web_allowed_origins)
    resolved_web_allow_origin_regex = get_web_allow_origin_regex(
        None,
        allowed_origins=web_allowed_origins,
    )
    repository_bundle = build_repository_bundle(
        artifact_root=artifact_root,
        database_url=database_url,
        artifact_storage_backend=artifact_storage_backend,
        artifact_bucket=artifact_bucket,
        artifact_prefix=artifact_prefix,
        s3_client=s3_client,
        supabase_url=supabase_url,
        supabase_service_role_key=supabase_service_role_key,
        supabase_client=supabase_client,
        auth_required=auth_required,
        jwt_secret=jwt_secret,
        jwt_issuer=jwt_issuer,
        jwt_audience=jwt_audience,
        jwt_clock_skew_seconds=jwt_clock_skew_seconds,
        storage_credentials_secret=storage_credentials_secret,
        google_drive_oauth_config=google_drive_oauth_config,
        google_drive_client=google_drive_client,
        onedrive_oauth_config=onedrive_oauth_config,
        onedrive_client=onedrive_client,
        internal_worker_token=internal_worker_token,
        metrics_scrape_token=metrics_scrape_token,
        bootstrap_schema=bootstrap_schema,
    )
    resolved_background_runtime_mode = validate_background_runtime_topology(
        database_url=repository_bundle.resolved_database_url,
        background_runtime_mode=get_background_runtime_mode(background_runtime_mode),
    )
    app = FastAPI(
        title="e-GP Intelligence Platform",
        version="0.1.0",
        description="Thailand public procurement monitoring API",
        lifespan=build_lifespan(logger=_logger),
    )
    configure_services(
        app=app,
        bundle=repository_bundle,
        crawler_agent_protocol=get_crawler_agent_protocol(crawler_agent_protocol),
        smtp_config=smtp_config,
        notification_email_sender=notification_email_sender,
        payment_provider=payment_provider,
        payment_base_url=payment_base_url,
        promptpay_proxy_id=promptpay_proxy_id,
        opn_public_key=opn_public_key,
        opn_secret_key=opn_secret_key,
        opn_webhook_secret=opn_webhook_secret,
        stripe_secret_key=stripe_secret_key,
        stripe_webhook_secret=stripe_webhook_secret,
        stripe_publishable_key=stripe_publishable_key,
        payment_callback_secret=payment_callback_secret,
        resolved_web_allowed_origins=resolved_web_allowed_origins,
        discover_spawner_factory=_make_discover_spawner,
        discovery_dispatcher_factory=_make_discovery_dispatcher,
        discovery_loop_enabled=_discovery_dispatch_loop_enabled_for_database_url,
        discovery_route_kick_enabled=_discovery_dispatch_route_kick_enabled,
        background_runtime_mode=resolved_background_runtime_mode,
        public_signup_enabled=public_signup_enabled,
        pilot_exposure_mode=pilot_exposure_mode,
        pilot_allowed_tenant_ids=pilot_allowed_tenant_ids,
        pilot_invited_user_emails=pilot_invited_user_emails,
        expected_executor_topology=expected_executor_topology,
        crawler_agent_id=crawler_agent_id,
    )
    configure_http_pipeline(
        app=app,
        resolved_web_allowed_origins=resolved_web_allowed_origins,
        resolved_web_allow_origin_regex=resolved_web_allow_origin_regex,
    )
    instrument_fastapi_app(
        app,
        extra_collectors=(app.state.executor_drain_health_collector,),
        suppressed_process_metric_names=COMPATIBILITY_GAUGE_NAMES,
        auth_guard=require_metrics_scrape_token,
    )
    return app
