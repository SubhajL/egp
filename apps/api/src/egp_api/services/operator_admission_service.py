"""Distinct operator authority service for bounded pilot admission & custody reads."""

from __future__ import annotations

from dataclasses import dataclass, replace
import logging

from egp_api.pilot_exposure import DEFAULT_OFF_PILOT_EXPOSURE_POLICY, PilotExposurePolicy
from egp_db.db_utils import normalize_uuid_string
from egp_db.pilot_admission import (
    DiscoveryAdmissionActor,
    PilotAdmissionDeniedError,
)
from egp_db.repositories.discovery_job_repo import (
    DiscoveryJobRecord,
    ProfileNotFoundForTenantError,
    SqlDiscoveryJobRepository,
)
from egp_db.repositories.operator_authority_repo import (
    OperatorAuditEventRecord,
    OperatorAuthorityError,
    OperatorPrincipalRecord,
    SqlOperatorAuthorityRepository,
)

logger = logging.getLogger(__name__)

_SAFE_AUDIT_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "producer",
        "profile_id",
        "keyword",
        "trigger_type",
        "phase",
        "required_scope",
        "inflight_job_count",
        "audit_limit",
        "operator_name",
        "token_prefix",
        "scopes",
        "expires_at",
        "reason",
    }
)


def _redact_audit_metadata(
    metadata: dict[str, object] | None,
) -> dict[str, object] | None:
    if metadata is None:
        return None
    return {key: value for key, value in metadata.items() if key in _SAFE_AUDIT_METADATA_KEYS}


@dataclass(frozen=True, slots=True)
class OperatorAdmissionResult:
    operator_id: str
    operator_name: str
    job: DiscoveryJobRecord


@dataclass(frozen=True, slots=True)
class RedactedInflightJobView:
    id: str
    tenant_id: str
    profile_id: str
    profile_type: str
    keyword: str
    trigger_type: str
    job_status: str
    execution_backend: str
    admitted_by_operator_id: str | None
    is_claimed: bool
    lease_expires_at: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class OperatorCustodySnapshot:
    pilot_exposure_mode: str
    tenant_id: str
    inflight_job_count: int
    inflight_jobs: list[RedactedInflightJobView]
    recent_audit_events: list[OperatorAuditEventRecord]


class OperatorAdmissionService:
    """Orchestrates operator token verification, bounded pilot admission, and custody reads."""

    def __init__(
        self,
        *,
        operator_repository: SqlOperatorAuthorityRepository,
        discovery_job_repository: SqlDiscoveryJobRepository,
        pilot_exposure_policy: PilotExposurePolicy = DEFAULT_OFF_PILOT_EXPOSURE_POLICY,
    ) -> None:
        self._operator_repository = operator_repository
        self._discovery_job_repository = discovery_job_repository
        self._pilot_exposure_policy = pilot_exposure_policy

    def authenticate_pre_body(
        self,
        *,
        raw_token: str | None,
        required_scope: str,
    ) -> OperatorPrincipalRecord:
        """Verify pilot mode is active and the operator token holds ``required_scope``."""

        if not self._pilot_exposure_policy.is_pilot_mode:
            raise PilotAdmissionDeniedError(
                "pilot operator routes are disabled when pilot exposure mode is off",
                code="pilot_operator_route_disabled",
            )
        try:
            principal = self._operator_repository.authenticate_token(
                raw_token=raw_token,
                required_scope=required_scope,
                tenant_id=None,
                touch_last_used=False,
            )
        except OperatorAuthorityError as exc:
            self._record_denied_audit_safely(
                principal_id=exc.principal_id,
                actor_label=exc.actor_label,
                tenant_id=exc.tenant_id,
                reason_code=exc.code,
                metadata={"phase": "pre_body", "required_scope": required_scope},
            )
            raise PilotAdmissionDeniedError(
                exc.detail,
                code=exc.code,
                principal_id=exc.principal_id,
                actor_label=exc.actor_label,
                tenant_id=exc.tenant_id,
            ) from exc

        sole_tenant = (
            self._pilot_exposure_policy.to_discovery_admission_policy().sole_allowed_tenant_id
        )
        if sole_tenant is not None and principal.tenant_id != sole_tenant:
            self._record_denied_audit_safely(
                principal_id=principal.id,
                actor_label=principal.operator_name,
                tenant_id=principal.tenant_id,
                reason_code="pilot_tenant_not_allowlisted",
                metadata={"phase": "pre_body", "required_scope": required_scope},
            )
            raise PilotAdmissionDeniedError(
                "operator principal tenant is not allowlisted for this pilot",
                code="pilot_tenant_not_allowlisted",
                principal_id=principal.id,
                actor_label=principal.operator_name,
                tenant_id=principal.tenant_id,
            )
        return principal

    def admit_single_discovery_job(
        self,
        *,
        raw_token: str,
        tenant_id: str | None,
        profile_id: str,
        keyword: str,
        live: bool = True,
        pre_body_principal: OperatorPrincipalRecord | None = None,
    ) -> OperatorAdmissionResult:
        """Admit one bounded pilot discovery job through the serialized DB primitive."""

        if not self._pilot_exposure_policy.is_pilot_mode:
            raise PilotAdmissionDeniedError(
                "pilot operator routes are disabled when pilot exposure mode is off",
                code="pilot_operator_route_disabled",
            )
        admission_policy = self._pilot_exposure_policy.to_discovery_admission_policy()
        sole_tenant = admission_policy.sole_allowed_tenant_id
        assert sole_tenant is not None

        audit_principal_id = pre_body_principal.id if pre_body_principal is not None else None
        audit_actor_label = (
            pre_body_principal.operator_name if pre_body_principal is not None else None
        )
        audit_tenant_id = pre_body_principal.tenant_id if pre_body_principal is not None else None

        if tenant_id is not None:
            try:
                resolved_tenant_id = normalize_uuid_string(tenant_id)
            except (TypeError, ValueError) as exc:
                self._record_denied_audit_safely(
                    principal_id=audit_principal_id,
                    actor_label=audit_actor_label,
                    tenant_id=audit_tenant_id,
                    reason_code="pilot_tenant_not_allowlisted",
                    metadata={"phase": "admission", "profile_id": str(profile_id)},
                )
                raise PilotAdmissionDeniedError(
                    "tenant is not allowlisted for pilot admission",
                    code="pilot_tenant_not_allowlisted",
                    principal_id=audit_principal_id,
                    actor_label=audit_actor_label,
                    tenant_id=audit_tenant_id,
                ) from exc
        else:
            resolved_tenant_id = sole_tenant

        try:
            job = self._discovery_job_repository.create_discovery_job(
                tenant_id=resolved_tenant_id,
                profile_id=profile_id,
                profile_type="custom",
                keyword=keyword,
                trigger_type="manual",
                live=live,
                admission_policy=admission_policy,
                admission_actor=DiscoveryAdmissionActor(
                    producer="operator_admission",
                    operator_token=raw_token,
                ),
            )
        except PilotAdmissionDeniedError as exc:
            # Independent post-rollback transaction: attribute to the verified
            # principal's tenant exclusively (never a caller-supplied foreign tenant).
            effective_principal_id = exc.principal_id or audit_principal_id
            effective_actor_label = exc.actor_label or audit_actor_label
            effective_audit_tenant = (
                audit_tenant_id
                if audit_tenant_id is not None
                else (exc.tenant_id if exc.principal_id is not None else None)
            )
            self._record_denied_audit_safely(
                principal_id=effective_principal_id,
                actor_label=effective_actor_label,
                tenant_id=effective_audit_tenant,
                reason_code=exc.code,
                metadata={
                    "phase": "admission",
                    "profile_id": str(profile_id),
                    "keyword": str(keyword).strip(),
                },
            )
            raise
        except ProfileNotFoundForTenantError as exc:
            self._record_denied_audit_safely(
                principal_id=audit_principal_id,
                actor_label=audit_actor_label or "operator",
                tenant_id=audit_tenant_id or sole_tenant,
                reason_code="pilot_profile_not_found",
                metadata={"phase": "admission", "profile_id": str(profile_id)},
            )
            raise PilotAdmissionDeniedError(
                "profile not found for pilot tenant",
                code="pilot_profile_not_found",
                principal_id=audit_principal_id,
                actor_label=audit_actor_label,
                tenant_id=audit_tenant_id or sole_tenant,
            ) from exc

        principal_id = job.admitted_by_operator_id or ""
        operator_name = (
            pre_body_principal.operator_name
            if pre_body_principal is not None and pre_body_principal.id == principal_id
            else "operator"
        )
        if principal_id and operator_name == "operator":
            operators = self._operator_repository.list_operators(tenant_id=job.tenant_id)
            matched = next((op for op in operators if op.id == principal_id), None)
            if matched is not None:
                operator_name = matched.operator_name
        return OperatorAdmissionResult(
            operator_id=principal_id,
            operator_name=operator_name,
            job=job,
        )

    def inspect_custody(
        self,
        *,
        raw_token: str,
        tenant_id: str | None = None,
        audit_limit: int = 20,
        pre_body_principal: OperatorPrincipalRecord | None = None,
    ) -> OperatorCustodySnapshot:
        """Return a bounded, redacted pilot custody snapshot for the operator's tenant."""

        if not self._pilot_exposure_policy.is_pilot_mode:
            raise PilotAdmissionDeniedError(
                "pilot operator routes are disabled when pilot exposure mode is off",
                code="pilot_operator_route_disabled",
            )
        admission_policy = self._pilot_exposure_policy.to_discovery_admission_policy()
        sole_tenant = admission_policy.sole_allowed_tenant_id
        assert sole_tenant is not None

        audit_principal_id = pre_body_principal.id if pre_body_principal is not None else None
        audit_actor_label = (
            pre_body_principal.operator_name if pre_body_principal is not None else None
        )
        audit_tenant_id = pre_body_principal.tenant_id if pre_body_principal is not None else None

        target_tenant_id = sole_tenant
        if tenant_id is not None:
            try:
                target_tenant_id = normalize_uuid_string(tenant_id)
            except (TypeError, ValueError) as exc:
                self._record_denied_audit_safely(
                    principal_id=audit_principal_id,
                    actor_label=audit_actor_label,
                    tenant_id=audit_tenant_id,
                    reason_code="pilot_tenant_not_allowlisted",
                    metadata={"phase": "custody_read"},
                )
                raise PilotAdmissionDeniedError(
                    "tenant is not allowlisted for pilot custody inspection",
                    code="pilot_tenant_not_allowlisted",
                    principal_id=audit_principal_id,
                    actor_label=audit_actor_label,
                    tenant_id=audit_tenant_id,
                ) from exc
            if target_tenant_id != sole_tenant:
                self._record_denied_audit_safely(
                    principal_id=audit_principal_id,
                    actor_label=audit_actor_label,
                    tenant_id=audit_tenant_id,
                    reason_code="pilot_tenant_not_allowlisted",
                    metadata={"phase": "custody_read"},
                )
                raise PilotAdmissionDeniedError(
                    "tenant is not allowlisted for pilot custody inspection",
                    code="pilot_tenant_not_allowlisted",
                    principal_id=audit_principal_id,
                    actor_label=audit_actor_label,
                    tenant_id=audit_tenant_id,
                )

        try:
            principal = self._operator_repository.authenticate_token(
                raw_token=raw_token,
                required_scope="pilot_custody_read",
                tenant_id=target_tenant_id,
                touch_last_used=True,
            )
        except OperatorAuthorityError as exc:
            self._record_denied_audit_safely(
                principal_id=exc.principal_id or audit_principal_id,
                actor_label=exc.actor_label or audit_actor_label,
                tenant_id=exc.tenant_id or audit_tenant_id,
                reason_code=exc.code,
                metadata={"phase": "custody_read"},
            )
            raise PilotAdmissionDeniedError(
                exc.detail,
                code=exc.code,
                principal_id=exc.principal_id or audit_principal_id,
                actor_label=exc.actor_label or audit_actor_label,
                tenant_id=exc.tenant_id or audit_tenant_id,
            ) from exc

        bounded_limit = max(1, min(100, int(audit_limit)))
        inflight_total = self._discovery_job_repository.count_inflight_discovery_jobs(
            tenant_id=target_tenant_id
        )
        inflight_rows = self._discovery_job_repository.list_inflight_discovery_jobs(
            tenant_id=target_tenant_id,
            limit=50,
        )
        inflight = [
            RedactedInflightJobView(
                id=job.id,
                tenant_id=job.tenant_id,
                profile_id=job.profile_id,
                profile_type=job.profile_type,
                keyword=job.keyword,
                trigger_type=job.trigger_type,
                job_status=job.job_status,
                execution_backend=job.execution_backend,
                admitted_by_operator_id=job.admitted_by_operator_id,
                is_claimed=job.claim_token is not None,
                lease_expires_at=job.lease_expires_at,
                created_at=job.created_at,
                updated_at=job.updated_at,
            )
            for job in inflight_rows
        ]
        self._operator_repository.record_audit_event(
            tenant_id=target_tenant_id,
            operator_principal_id=principal.id,
            action="custody_read",
            outcome="allowed",
            actor_label=principal.operator_name,
            metadata_json={"inflight_job_count": inflight_total, "audit_limit": bounded_limit},
        )
        recent_audit = [
            replace(event, metadata_json=_redact_audit_metadata(event.metadata_json))
            for event in self._operator_repository.list_audit_events(
                tenant_id=target_tenant_id,
                limit=bounded_limit,
            )
        ]
        return OperatorCustodySnapshot(
            pilot_exposure_mode=self._pilot_exposure_policy.mode,
            tenant_id=target_tenant_id,
            inflight_job_count=inflight_total,
            inflight_jobs=inflight,
            recent_audit_events=recent_audit,
        )

    def _record_denied_audit_safely(
        self,
        *,
        principal_id: str | None,
        actor_label: str | None,
        tenant_id: str | None,
        reason_code: str,
        metadata: dict[str, object] | None = None,
    ) -> None:
        """Persist denial audit ONLY for a verified tenant (never caller-forged tenant)."""

        target_tenant = tenant_id
        if target_tenant is None:
            return
        allowed_tenants = self._pilot_exposure_policy.allowed_tenant_ids
        if principal_id is None and target_tenant not in allowed_tenants:
            return
        try:
            self._operator_repository.record_audit_event(
                tenant_id=target_tenant,
                operator_principal_id=principal_id,
                action="admission_denied",
                outcome="denied",
                actor_label=actor_label or "unknown_operator",
                reason_code=reason_code,
                metadata_json=_redact_audit_metadata(metadata),
            )
        except Exception as exc:  # noqa: BLE001 - denial audit failure must never mask denial
            logger.warning(
                "operator_denial_audit_write_failed tenant_id=%s principal_id=%s reason_code=%s error=%s",
                target_tenant,
                principal_id,
                reason_code,
                type(exc).__name__,
            )
            return
