"""Distinct operator-authority HTTP routes for pilot admission and custody inspection.

Pre-body gating via ``_OperatorPilotRoute`` enforces:
- Pilot mode must be active (``mode != "off"``).
- Exactly one syntactically valid ``X-EGP-Operator-Token`` header is present
  (no duplicates, no comma-folded tokens).
- No mixed ``Authorization`` (customer JWT) or ``X-EGP-Worker-Token`` credentials.
- Live database verification of status, expiry (``clock_timestamp()``), tenant
  allowlist, and required scope BEFORE JSON decoding or Pydantic validation.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Header, Query, Request, Response, Security, status
from fastapi.routing import APIRoute
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field, field_validator

from egp_api.services.operator_admission_service import OperatorAdmissionService
from egp_db.db_utils import normalize_uuid_string
from egp_db.pilot_admission import PilotAdmissionDeniedError
from egp_db.repositories.operator_authority_repo import OperatorPrincipalRecord

OPERATOR_TOKEN_HEADER = "x-egp-operator-token"
_OPERATOR_API_KEY_SCHEME = APIKeyHeader(
    name="X-EGP-Operator-Token",
    scheme_name="OperatorTokenHeader",
    description="Distinct operator authority token (verified pre-body).",
    auto_error=False,
)

_ROUTE_REQUIRED_SCOPES: dict[tuple[str, str], str] = {
    ("POST", "/v1/operator/pilot/admissions"): "pilot_admission",
    ("GET", "/v1/operator/pilot/custody"): "pilot_custody_read",
}

PILOT_ADMISSION_ERROR_STATUS: dict[str, int] = {
    "operator_token_invalid": 401,
    "pilot_operator_authority_required": 401,
    "operator_credential_conflict": 403,
    "operator_token_revoked": 403,
    "operator_token_expired": 403,
    "operator_tenant_inactive": 403,
    "operator_tenant_mismatch": 403,
    "operator_scope_denied": 403,
    "pilot_operator_route_disabled": 403,
    "pilot_tenant_not_allowlisted": 403,
    "pilot_producer_disabled": 403,
    "pilot_agent_backend_disabled": 403,
    "pilot_claim_context_required": 403,
    "pilot_profile_inactive": 403,
    "pilot_keyword_not_configured": 422,
    "pilot_profile_not_found": 404,
    "pilot_single_job_batch_required": 400,
    "pilot_inflight_cap_reached": 409,
}


def pilot_admission_http_status(code: str) -> int:
    return PILOT_ADMISSION_ERROR_STATUS.get(code, 403)


def extract_single_operator_token(request: Request) -> str:
    """Strictly extract one ``X-EGP-Operator-Token`` and reject mixed credentials."""

    if request.headers.getlist("authorization") or request.headers.getlist("x-egp-worker-token"):
        raise PilotAdmissionDeniedError(
            "operator routes do not accept customer Bearer JWT or worker token credentials",
            code="operator_credential_conflict",
        )
    token_values = request.headers.getlist(OPERATOR_TOKEN_HEADER)
    if not token_values:
        raise PilotAdmissionDeniedError(
            "missing X-EGP-Operator-Token header",
            code="operator_token_invalid",
        )
    if len(token_values) != 1:
        raise PilotAdmissionDeniedError(
            "duplicate X-EGP-Operator-Token headers are forbidden",
            code="operator_token_invalid",
        )
    token = token_values[0]
    if not token or token != token.strip() or "," in token:
        raise PilotAdmissionDeniedError(
            "invalid operator token",
            code="operator_token_invalid",
        )
    return token


class _OperatorPilotRoute(APIRoute):
    """Authenticate distinct operator authority pre-body before JSON parsing."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original_route_handler = super().get_route_handler()

        async def gated_route_handler(request: Request) -> Response:
            method = request.method.upper()
            required_scope = _ROUTE_REQUIRED_SCOPES.get((method, self.path))
            if required_scope is None:
                raise PilotAdmissionDeniedError(
                    "operator route is not permitted",
                    code="pilot_operator_route_disabled",
                )
            service: OperatorAdmissionService = request.app.state.operator_admission_service
            raw_token = extract_single_operator_token(request)
            principal = service.authenticate_pre_body(
                raw_token=raw_token,
                required_scope=required_scope,
            )
            request.state.operator_raw_token = raw_token
            request.state.operator_principal = principal
            return await original_route_handler(request)

        return gated_route_handler


router = APIRouter(
    prefix="/v1/operator/pilot",
    tags=["pilot-operator"],
    route_class=_OperatorPilotRoute,
)


class OperatorPilotAdmissionRequest(BaseModel):
    tenant_id: str | None = None
    profile_id: str = Field(min_length=1)
    keyword: str = Field(min_length=1, max_length=256)
    live: bool = True

    @field_validator("profile_id")
    @classmethod
    def _validate_profile_id(cls, value: str) -> str:
        try:
            return normalize_uuid_string(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("profile_id must be a valid UUID") from exc

    @field_validator("keyword")
    @classmethod
    def _validate_keyword(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("keyword must not be blank")
        return normalized


class AdmittedDiscoveryJobResponse(BaseModel):
    id: str
    tenant_id: str
    profile_id: str
    profile_type: str
    keyword: str
    trigger_type: str
    live: bool
    job_status: str
    execution_backend: str
    admitted_by_operator_id: str | None
    created_at: str
    updated_at: str


class OperatorPilotAdmissionResponse(BaseModel):
    operator_id: str
    operator_name: str
    job: AdmittedDiscoveryJobResponse


class RedactedInflightJobResponse(BaseModel):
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


class OperatorAuditEventResponse(BaseModel):
    id: str
    tenant_id: str
    operator_principal_id: str | None
    action: str
    outcome: str
    actor_label: str
    reason_code: str | None
    discovery_job_id: str | None
    metadata_json: dict[str, object] | None
    occurred_at: str
    created_at: str


class OperatorCustodySnapshotResponse(BaseModel):
    pilot_exposure_mode: str
    tenant_id: str
    inflight_job_count: int
    inflight_jobs: list[RedactedInflightJobResponse]
    recent_audit_events: list[OperatorAuditEventResponse]


@router.post(
    "/admissions",
    response_model=OperatorPilotAdmissionResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        401: {"description": "Missing or invalid operator authority token."},
        403: {"description": "Operator token revoked, expired, out-of-scope, or pilot disabled."},
        404: {"description": "Pilot profile not found for allowlisted tenant."},
        409: {"description": "Pilot 1-in-flight admission cap reached."},
    },
)
def admit_pilot_discovery_job(
    payload: OperatorPilotAdmissionRequest,
    request: Request,
    _operator_scheme: str | None = Security(_OPERATOR_API_KEY_SCHEME),
    _x_egp_operator_token: str = Header(
        ...,
        alias="X-EGP-Operator-Token",
        description="Distinct operator authority token (verified pre-body).",
    ),
) -> OperatorPilotAdmissionResponse:
    del _operator_scheme, _x_egp_operator_token
    service: OperatorAdmissionService = request.app.state.operator_admission_service
    raw_token: str = request.state.operator_raw_token
    principal: OperatorPrincipalRecord | None = getattr(request.state, "operator_principal", None)
    result = service.admit_single_discovery_job(
        raw_token=raw_token,
        tenant_id=payload.tenant_id,
        profile_id=payload.profile_id,
        keyword=payload.keyword,
        live=payload.live,
        pre_body_principal=principal,
    )
    job = result.job
    return OperatorPilotAdmissionResponse(
        operator_id=result.operator_id,
        operator_name=result.operator_name,
        job=AdmittedDiscoveryJobResponse(
            id=job.id,
            tenant_id=job.tenant_id,
            profile_id=job.profile_id,
            profile_type=job.profile_type,
            keyword=job.keyword,
            trigger_type=job.trigger_type,
            live=job.live,
            job_status=job.job_status,
            execution_backend=job.execution_backend,
            admitted_by_operator_id=job.admitted_by_operator_id,
            created_at=job.created_at,
            updated_at=job.updated_at,
        ),
    )


@router.get(
    "/custody",
    response_model=OperatorCustodySnapshotResponse,
    responses={
        401: {"description": "Missing or invalid operator authority token."},
        403: {"description": "Operator token revoked, expired, out-of-scope, or pilot disabled."},
    },
)
def get_pilot_custody_snapshot(
    request: Request,
    tenant_id: str | None = None,
    audit_limit: int = Query(default=20, ge=1, le=100),
    _operator_scheme: str | None = Security(_OPERATOR_API_KEY_SCHEME),
    _x_egp_operator_token: str = Header(
        ...,
        alias="X-EGP-Operator-Token",
        description="Distinct operator authority token (verified pre-body).",
    ),
) -> OperatorCustodySnapshotResponse:
    del _operator_scheme, _x_egp_operator_token
    service: OperatorAdmissionService = request.app.state.operator_admission_service
    raw_token: str = request.state.operator_raw_token
    principal: OperatorPrincipalRecord | None = getattr(request.state, "operator_principal", None)
    snapshot = service.inspect_custody(
        raw_token=raw_token,
        tenant_id=tenant_id,
        audit_limit=audit_limit,
        pre_body_principal=principal,
    )
    return OperatorCustodySnapshotResponse(
        pilot_exposure_mode=snapshot.pilot_exposure_mode,
        tenant_id=snapshot.tenant_id,
        inflight_job_count=snapshot.inflight_job_count,
        inflight_jobs=[
            RedactedInflightJobResponse(**asdict(item)) for item in snapshot.inflight_jobs
        ],
        recent_audit_events=[
            OperatorAuditEventResponse(**asdict(item)) for item in snapshot.recent_audit_events
        ],
    )
