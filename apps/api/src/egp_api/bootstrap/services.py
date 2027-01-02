"""Service bootstrap and app-state binding for the API application."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import FastAPI

from egp_api.bootstrap.notifications import build_notification_stack
from egp_api.bootstrap.repositories import RepositoryBundle
from egp_api.services.crawler_agent_service import CrawlerAgentService
from egp_api.config import (
    CrawlerAgentProtocol,
    BackgroundRuntimeMode,
    get_admin_console_base_url,
    get_line_add_url,
    get_line_admin_user_ids,
    get_line_channel_access_token,
    get_line_channel_secret,
    get_payment_base_url,
    get_payment_callback_secret,
    get_payment_provider,
    get_pilot_allowed_tenant_ids,
    get_pilot_exposure_mode,
    get_pilot_invited_user_emails,
    get_public_signup_enabled,
    get_discovery_lease_heartbeat_seconds,
    get_discovery_lease_seconds,
    get_discovery_worker_count,
    get_crawler_agent_inbox_stale_after_seconds,
    get_crawler_agent_id,
    get_crawler_heartbeat_stale_after_seconds,
    get_crawl_run_stale_after_seconds,
    get_executor_work_stall_after_seconds,
    get_expected_executor_topology,
    get_metrics_collector_timeout_seconds,
    get_webhook_executor_stale_after_seconds,
    get_promptpay_proxy_id,
    get_opn_public_key,
    get_opn_secret_key,
    get_opn_webhook_secret,
    get_smtp_config,
    get_stripe_publishable_key,
    get_stripe_secret_key,
    get_stripe_webhook_secret,
    get_verified_artifact_serving_enforced,
    get_web_base_url,
)
from egp_api.pilot_exposure import build_pilot_exposure_policy
from egp_api.services.admin_service import AdminService
from egp_api.services.audit_service import AuditService
from egp_api.services.auth_service import AuthService
from egp_api.services.session_auth_runtime import SessionAuthenticationRuntime
from egp_api.services.billing_service import BillingService
from egp_api.services.dashboard_service import DashboardService
from egp_api.services.discovery_dispatch import DiscoveryDispatchProcessor
from egp_api.services.discovery_dispatch import DiscoveryDispatcher
from egp_api.services.export_service import ExportService
from egp_api.services.executor_drain_health import (
    ExecutorDrainHealthCollector,
    resolve_executor_topology_contract,
)
from egp_api.services.line_integration import HttpLineMessagingClient
from egp_api.services.line_slip_service import LineSlipService
from egp_api.services.operator_admission_service import OperatorAdmissionService
from egp_api.services.payment_provider import PaymentProvider, build_payment_provider
from egp_shared_types.billing_plans import get_billing_plan_definition
from egp_domain.capture_completion import CaptureCompletionCoordinator
from egp_domain.document_ingest import DocumentIngestService
from egp_domain.project_ingest import ProjectIngestService
from egp_api.services.project_service import ProjectService
from egp_api.services.readiness_service import ReadinessService
from egp_api.services.rules_service import RulesService
from egp_api.services.run_service import RunService
from egp_api.services.storage_settings_service import StorageSettingsService
from egp_api.services.support_service import SupportService
from egp_api.services.webhook_service import WebhookService
from egp_api.services.webhook_security_audit import WebhookSecurityAuditRecorder
from egp_db.db_utils import is_sqlite_url
from egp_notifications.service import EmailSender, SmtpConfig


def configure_services(
    *,
    app: FastAPI,
    bundle: RepositoryBundle,
    smtp_config: SmtpConfig | None,
    notification_email_sender: EmailSender | None,
    payment_provider: PaymentProvider | None,
    payment_base_url: str | None,
    promptpay_proxy_id: str | None,
    opn_public_key: str | None,
    opn_secret_key: str | None,
    opn_webhook_secret: str | None,
    stripe_secret_key: str | None,
    stripe_webhook_secret: str | None,
    stripe_publishable_key: str | None,
    payment_callback_secret: str | None,
    resolved_web_allowed_origins: list[str],
    discover_spawner_factory: Callable[..., Callable[..., None]],
    discovery_dispatcher_factory: Callable[[FastAPI], DiscoveryDispatcher],
    discovery_loop_enabled: Callable[..., bool],
    discovery_route_kick_enabled: Callable[..., bool],
    background_runtime_mode: BackgroundRuntimeMode,
    crawler_agent_protocol: CrawlerAgentProtocol = "off",
    public_signup_enabled: bool | str | None = None,
    pilot_exposure_mode: str | None = None,
    pilot_allowed_tenant_ids: list[str] | tuple[str, ...] | frozenset[str] | str | None = None,
    pilot_invited_user_emails: list[str] | tuple[str, ...] | frozenset[str] | str | None = None,
    expected_executor_topology: str | None = None,
    crawler_agent_id: str | None = None,
) -> None:
    resolved_public_signup_enabled = get_public_signup_enabled(public_signup_enabled)
    resolved_verified_artifact_serving_enforced = get_verified_artifact_serving_enforced()
    resolved_discovery_worker_count = get_discovery_worker_count()
    pilot_exposure_policy = build_pilot_exposure_policy(
        mode=get_pilot_exposure_mode(pilot_exposure_mode),
        allowed_tenant_ids=get_pilot_allowed_tenant_ids(pilot_allowed_tenant_ids),
        invited_user_emails=get_pilot_invited_user_emails(pilot_invited_user_emails),
        public_signup_enabled=resolved_public_signup_enabled,
        auth_required=bundle.resolved_auth_required,
        crawler_agent_protocol=crawler_agent_protocol,
        verified_artifact_serving_enforced=resolved_verified_artifact_serving_enforced,
        discovery_worker_count=resolved_discovery_worker_count,
    )
    app.state.public_signup_enabled = resolved_public_signup_enabled
    app.state.pilot_exposure_policy = pilot_exposure_policy
    discovery_admission_policy = pilot_exposure_policy.to_discovery_admission_policy()
    if hasattr(bundle.discovery_job_repository, "set_admission_policy"):
        bundle.discovery_job_repository.set_admission_policy(discovery_admission_policy)
    if hasattr(bundle.recrawl_request_repository, "set_admission_policy"):
        bundle.recrawl_request_repository.set_admission_policy(discovery_admission_policy)
    if hasattr(bundle.run_repository, "set_admission_policy"):
        bundle.run_repository.set_admission_policy(discovery_admission_policy)
    if hasattr(bundle.project_repository, "set_admission_policy"):
        bundle.project_repository.set_admission_policy(discovery_admission_policy)
    app.state.operator_authority_repository = bundle.operator_authority_repository
    app.state.operator_admission_service = OperatorAdmissionService(
        operator_repository=bundle.operator_authority_repository,
        discovery_job_repository=bundle.discovery_job_repository,
        pilot_exposure_policy=pilot_exposure_policy,
    )

    # One construction path, shared with the standalone crawler-agent inbox
    # processor — see egp_api.bootstrap.notifications for why the collaborators
    # are no longer named individually here.
    webhook_security_audit = WebhookSecurityAuditRecorder(bundle.audit_repository)
    notification_stack = build_notification_stack(
        notification_repository=bundle.notification_repository,
        billing_repository=bundle.billing_repository,
        profile_repository=bundle.profile_repository,
        run_repository=bundle.run_repository,
        discovery_job_repository=bundle.discovery_job_repository,
        tenant_entitlement_repository=bundle.tenant_entitlement_repository,
        smtp_config=get_smtp_config(smtp_config),
        email_sender=notification_email_sender,
        security_audit_recorder=webhook_security_audit,
    )
    # Only the collaborators this module still binds to app.state are unpacked;
    # the raw (ungated) dispatcher is deliberately NOT one of them — every
    # consumer below takes the entitlement-gated wrapper.
    notification_service = notification_stack.notification_service
    webhook_delivery_processor = notification_stack.webhook_delivery_processor
    entitlement_service = notification_stack.entitlement_service
    resolved_web_base_url = get_web_base_url(None, allowed_origins=resolved_web_allowed_origins)
    resolved_payment_provider = payment_provider or build_payment_provider(
        provider_name=get_payment_provider(None),
        base_url=get_payment_base_url(payment_base_url),
        promptpay_proxy_id=get_promptpay_proxy_id(promptpay_proxy_id),
        opn_public_key=get_opn_public_key(opn_public_key),
        opn_secret_key=get_opn_secret_key(opn_secret_key),
        opn_webhook_secret=get_opn_webhook_secret(opn_webhook_secret),
        stripe_secret_key=get_stripe_secret_key(stripe_secret_key),
        stripe_webhook_secret=get_stripe_webhook_secret(stripe_webhook_secret),
        stripe_publishable_key=get_stripe_publishable_key(stripe_publishable_key),
        web_base_url=resolved_web_base_url,
    )
    resolved_payment_callback_secret = get_payment_callback_secret(payment_callback_secret)
    if resolved_payment_callback_secret is None:
        raise RuntimeError("payment callback secret is required")
    gated_notification_dispatcher = notification_stack.gated_dispatcher
    billing_service = BillingService(
        bundle.billing_repository,
        payment_provider=resolved_payment_provider,
        pilot_exposure_policy=pilot_exposure_policy,
    )
    auth_service = AuthService(
        bundle.auth_repository,
        bundle.admin_repository,
        session_max_age_seconds=bundle.session_cookie_max_age_seconds,
        notification_service=notification_service,
        notification_repository=bundle.notification_repository,
        billing_service=billing_service,
        entitlement_service=entitlement_service,
        web_base_url=resolved_web_base_url,
        public_signup_enabled=resolved_public_signup_enabled,
        pilot_exposure_policy=pilot_exposure_policy,
    )
    storage_settings_service = StorageSettingsService(
        bundle.admin_repository,
        credential_cipher=bundle.storage_credential_cipher,
        audit_repository=bundle.audit_repository,
        google_drive_oauth_config=bundle.resolved_google_drive_oauth_config,
        google_drive_client=bundle.resolved_google_drive_client,
        onedrive_oauth_config=bundle.resolved_onedrive_oauth_config,
        onedrive_client=bundle.resolved_onedrive_client,
    )
    app.state.crawler_agent_protocol = crawler_agent_protocol
    app.state.crawler_agent_repository = bundle.crawler_agent_repository
    app.state.crawler_agent_inbox_stale_after_seconds = (
        get_crawler_agent_inbox_stale_after_seconds()
    )
    app.state.crawler_agent_service = CrawlerAgentService(
        repository=bundle.crawler_agent_repository,
        protocol=crawler_agent_protocol,
    )
    app.state.db_engine = bundle.shared_engine
    app.state.readiness_service = ReadinessService(
        database_url=bundle.resolved_database_url,
    )
    app.state.admin_repository = bundle.admin_repository
    app.state.auth_repository = bundle.auth_repository
    app.state.audit_repository = bundle.audit_repository
    app.state.auth_service = auth_service
    app.state.session_auth_runtime = SessionAuthenticationRuntime(
        auth_service=auth_service,
        repository=bundle.auth_repository,
    )
    app.state.billing_repository = bundle.billing_repository
    app.state.audit_service = AuditService(bundle.audit_repository)
    app.state.admin_service = AdminService(
        bundle.admin_repository,
        bundle.notification_repository,
        bundle.billing_repository,
        bundle.audit_repository,
    )
    app.state.storage_settings_service = storage_settings_service
    app.state.billing_service = billing_service
    resolved_line_channel_secret = get_line_channel_secret(None)
    resolved_line_access_token = get_line_channel_access_token(None)
    line_messaging_client = (
        HttpLineMessagingClient(channel_access_token=resolved_line_access_token)
        if resolved_line_access_token
        else None
    )
    app.state.line_channel_secret = resolved_line_channel_secret
    app.state.line_add_url = get_line_add_url(None)
    app.state.payment_provider_name = get_payment_provider(None)
    app.state.line_slip_service = LineSlipService(
        line_repository=bundle.line_payment_repository,
        billing_repository=bundle.billing_repository,
        billing_service=app.state.billing_service,
        artifact_store=bundle.managed_artifact_store,
        messaging_client=line_messaging_client,
        admin_user_ids=get_line_admin_user_ids(None),
        admin_console_base_url=get_admin_console_base_url(None) or resolved_web_base_url,
        pilot_exposure_policy=pilot_exposure_policy,
    )

    # Late-bind so an admin/manual reconciliation (not a LINE slip) still pushes a
    # subscription-activated notice to the customer's known LINE contact. Resolve
    # line_slip_service from app.state at CALL time (not captured here) so it stays
    # correct if the service is swapped later, and because LineSlipService itself
    # depends on BillingService (construction-order cycle).
    def _notify_subscription_activated(*, tenant_id: str, plan_code: str) -> None:
        slip_service = getattr(app.state, "line_slip_service", None)
        if slip_service is None:
            return
        plan = get_billing_plan_definition(plan_code)
        slip_service.notify_subscription_activated(
            tenant_id, plan_label=plan.label if plan is not None else plan_code
        )

    app.state.billing_service.set_subscription_activated_notifier(_notify_subscription_activated)
    app.state.entitlement_service = entitlement_service
    app.state.capture_completion_repository = bundle.capture_completion_repository
    app.state.document_capture_attempt_repository = bundle.document_capture_attempt_repository
    app.state.document_repository = bundle.document_repository
    app.state.notification_repository = bundle.notification_repository
    app.state.discovery_job_repository = bundle.discovery_job_repository
    app.state.recrawl_request_repository = bundle.recrawl_request_repository
    app.state.crawler_runtime_repository = bundle.crawler_runtime_repository
    app.state.support_repository = bundle.support_repository
    app.state.notification_service = notification_service
    app.state.notification_dispatcher = gated_notification_dispatcher
    app.state.webhook_delivery_processor = webhook_delivery_processor
    app.state.background_runtime_mode = background_runtime_mode
    app.state.webhook_delivery_processor_enabled = (
        background_runtime_mode == "embedded" and not is_sqlite_url(bundle.resolved_database_url)
    )
    app.state.discovery_dispatch_processor_enabled = discovery_loop_enabled(
        bundle.resolved_database_url,
        background_runtime_mode=background_runtime_mode,
    )
    app.state.discovery_dispatch_route_kick_enabled = discovery_route_kick_enabled(
        bundle.resolved_database_url,
        background_runtime_mode=background_runtime_mode,
    )
    app.state.support_service = SupportService(bundle.support_repository)
    app.state.webhook_service = WebhookService(
        bundle.admin_repository,
        bundle.notification_repository,
        bundle.audit_repository,
        entitlement_service,
        endpoint_policy=notification_stack.endpoint_policy,
        security_audit_recorder=webhook_security_audit,
    )
    app.state.payment_callback_secret = resolved_payment_callback_secret
    app.state.web_base_url = resolved_web_base_url
    app.state.document_ingest_service = DocumentIngestService(
        bundle.document_repository,
        entitlement_service=entitlement_service,
        project_repository=bundle.project_repository,
        capture_attempt_repository=bundle.document_capture_attempt_repository,
        capture_completion_repository=bundle.capture_completion_repository,
        notification_dispatcher=gated_notification_dispatcher,
        audit_repository=bundle.audit_repository,
        verified_artifact_serving_enforced=resolved_verified_artifact_serving_enforced,
        download_access_policy=pilot_exposure_policy,
    )
    app.state.capture_completion_coordinator = CaptureCompletionCoordinator(
        document_repository=bundle.document_repository,
        capture_completion_repository=bundle.capture_completion_repository,
        project_repository=bundle.project_repository,
        audit_repository=bundle.audit_repository,
    )
    app.state.project_ingest_service = ProjectIngestService(
        bundle.project_repository,
        notification_dispatcher=gated_notification_dispatcher,
    )
    app.state.project_repository = bundle.project_repository
    app.state.project_service = ProjectService(bundle.project_repository)
    app.state.profile_repository = bundle.profile_repository
    app.state.run_repository = bundle.run_repository
    app.state.run_service = RunService(
        bundle.run_repository,
        project_repository=bundle.project_repository,
        profile_repository=bundle.profile_repository,
        artifact_root=bundle.resolved_artifact_root,
        database_url=bundle.resolved_database_url,
        entitlement_service=entitlement_service,
        notification_dispatcher=gated_notification_dispatcher,
    )
    app.state.dashboard_service = DashboardService(
        bundle.project_repository,
        bundle.run_repository,
        bundle.support_repository,
    )
    app.state.rules_service = RulesService(
        bundle.profile_repository,
        entitlement_service=entitlement_service,
        notification_event_wiring_complete=True,
        admin_repository=bundle.admin_repository,
        discovery_job_repository=bundle.discovery_job_repository,
        recrawl_request_repository=bundle.recrawl_request_repository,
        crawler_runtime_repository=bundle.crawler_runtime_repository,
        background_runtime_mode=background_runtime_mode,
        crawler_heartbeat_stale_after_seconds=get_crawler_heartbeat_stale_after_seconds(),
        pilot_exposure_policy=pilot_exposure_policy,
    )
    app.state.export_service = ExportService(
        bundle.project_repository,
        document_repository=bundle.document_repository,
        capture_completion_repository=bundle.capture_completion_repository,
        entitlement_service=entitlement_service,
        notification_dispatcher=gated_notification_dispatcher,
        pilot_exposure_policy=pilot_exposure_policy,
    )
    app.state.auth_required = bundle.resolved_auth_required
    app.state.internal_worker_token = bundle.resolved_internal_worker_token
    app.state.metrics_scrape_token = bundle.resolved_metrics_scrape_token
    app.state.webhook_heartbeat_repository = bundle.webhook_heartbeat_repository
    topology_contract = resolve_executor_topology_contract(
        configured_profile=get_expected_executor_topology(expected_executor_topology),
        background_runtime_mode=background_runtime_mode,
        pilot_exposure_mode=pilot_exposure_policy.mode,
        expected_discovery_agent_id=get_crawler_agent_id(crawler_agent_id),
    )
    app.state.executor_topology_contract = topology_contract
    app.state.executor_drain_health_collector = ExecutorDrainHealthCollector(
        database_url=bundle.resolved_database_url,
        topology_contract=topology_contract,
        discovery_stale_after_seconds=get_crawler_heartbeat_stale_after_seconds(),
        inbox_stale_after_seconds=app.state.crawler_agent_inbox_stale_after_seconds,
        webhook_stale_after_seconds=get_webhook_executor_stale_after_seconds(),
        work_stall_after_seconds=get_executor_work_stall_after_seconds(),
        crawl_run_stale_after_seconds=get_crawl_run_stale_after_seconds(),
        timeout_seconds=get_metrics_collector_timeout_seconds(),
        pilot_mode=pilot_exposure_policy.is_pilot_mode,
        sole_allowed_tenant_id=discovery_admission_policy.sole_allowed_tenant_id,
    )
    app.state.jwt_secret = bundle.resolved_jwt_secret
    app.state.jwt_validation_policy = bundle.resolved_jwt_validation_policy
    app.state.session_cookie_name = bundle.session_cookie_name
    app.state.session_cookie_max_age_seconds = bundle.session_cookie_max_age_seconds
    app.state.session_cookie_secure = bundle.session_cookie_secure
    app.state.session_cookie_samesite = bundle.session_cookie_samesite
    app.state.discover_spawner = discover_spawner_factory(
        bundle.resolved_database_url,
        artifact_root=bundle.resolved_artifact_root,
        artifact_storage_backend=bundle.resolved_artifact_storage_backend,
        artifact_bucket=bundle.resolved_artifact_bucket,
        artifact_prefix=bundle.resolved_artifact_prefix,
        supabase_url=bundle.resolved_supabase_url,
        supabase_service_role_key=bundle.resolved_supabase_service_role_key,
        run_repository=bundle.run_repository,
        profile_repository=bundle.profile_repository,
    )
    discovery_dispatcher = discovery_dispatcher_factory(app)
    app.state.discovery_dispatcher = discovery_dispatcher
    app.state.discovery_dispatch_worker_count = resolved_discovery_worker_count
    app.state.discovery_dispatch_processor = DiscoveryDispatchProcessor(
        repository=bundle.discovery_job_repository,
        dispatcher=discovery_dispatcher,
        pre_dispatch_preparer=discovery_dispatcher,
        lease_seconds=get_discovery_lease_seconds(),
        lease_heartbeat_seconds=get_discovery_lease_heartbeat_seconds(),
        worker_count=app.state.discovery_dispatch_worker_count,
        target_tenant_id=discovery_admission_policy.sole_allowed_tenant_id,
    )
