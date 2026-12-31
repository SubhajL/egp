"""Fail-closed pilot exposure policy and isolated-invited route allowlist."""

from __future__ import annotations

from dataclasses import dataclass
import re

from egp_api.auth import AUTHENTICATED_ROLES, AuthContext
from egp_api.config import PilotExposureMode
from egp_db.db_utils import normalize_uuid_string
from egp_db.pilot_admission import (
    DEFAULT_OFF_ADMISSION_POLICY,
    DiscoveryAdmissionPolicy,
)

_ID = r"[A-Za-z0-9_-]+"

_ISOLATED_INVITED_GET_EXACT = frozenset(
    {
        "/v1/me",
        "/v1/dashboard/summary",
        "/v1/projects",
        "/v1/runs",
        "/v1/rules",
        "/v1/exports/excel",
    }
)
_ISOLATED_INVITED_GET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(rf"^/v1/projects/{_ID}$"),
    re.compile(rf"^/v1/projects/{_ID}/crawl-evidence$"),
    re.compile(rf"^/v1/documents/projects/{_ID}$"),
    re.compile(rf"^/v1/documents/{_ID}/download$"),
    re.compile(rf"^/v1/documents/{_ID}/download-link$"),
    re.compile(rf"^/v1/runs/{_ID}/log$"),
)
_ISOLATED_INVITED_POST_EXACT = frozenset(
    {
        "/v1/auth/mfa/setup",
        "/v1/auth/mfa/enable",
        "/v1/auth/mfa/disable",
    }
)


class PilotExposureDeniedError(Exception):
    """Raised when a request or service call violates pilot/signup exposure boundaries.

    Inherits directly from ``Exception`` (not ``PermissionError``, ``ValueError``,
    ``RuntimeError``, or ``KeyError``) so route-level domain exception blocks cannot
    swallow it into untyped 400/401/403 responses while database transactions roll
    back cleanly.
    """

    def __init__(self, detail: str, *, code: str, status_code: int = 403) -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.status_code = status_code


def is_isolated_invited_route_allowed(method: str, normalized_path: str) -> bool:
    """Return True iff ``(method, normalized_path)`` is in the isolated-invited allowlist."""

    normalized_method = str(method or "").strip().upper()
    if not normalized_path or not normalized_path.startswith("/"):
        return False
    if any(ord(ch) <= 32 or 127 <= ord(ch) <= 159 for ch in normalized_path):
        return False
    segments = normalized_path.lstrip("/").split("/")
    if any(segment in {"", ".", ".."} for segment in segments):
        return False

    if normalized_method == "GET":
        if normalized_path in _ISOLATED_INVITED_GET_EXACT:
            return True
        return any(pattern.fullmatch(normalized_path) for pattern in _ISOLATED_INVITED_GET_PATTERNS)
    if normalized_method == "POST":
        return normalized_path in _ISOLATED_INVITED_POST_EXACT
    return False


@dataclass(frozen=True, slots=True)
class PilotExposurePolicy:
    mode: PilotExposureMode
    allowed_tenant_ids: frozenset[str]
    invited_user_emails: frozenset[str]

    @property
    def is_pilot_mode(self) -> bool:
        return self.mode != "off"

    @property
    def customer_login_enabled(self) -> bool:
        return self.mode != "shared_operator_only"

    def to_discovery_admission_policy(self) -> DiscoveryAdmissionPolicy:
        if not self.is_pilot_mode:
            return DEFAULT_OFF_ADMISSION_POLICY
        return DiscoveryAdmissionPolicy(
            pilot_exposure_mode=self.mode,
            allowed_tenant_ids=self.allowed_tenant_ids,
            max_inflight_jobs=1,
            forbid_agent_backend=True,
        )

    def require_non_pilot_callbacks(self) -> None:
        if self.is_pilot_mode:
            raise PilotExposureDeniedError(
                "pilot billing and provider callbacks are disabled",
                code="pilot_callback_disabled",
            )

    def require_customer_access_enabled(self) -> None:
        if self.mode == "shared_operator_only":
            raise PilotExposureDeniedError(
                "customer access is disabled in shared-data pilot mode",
                code="pilot_customer_access_denied",
            )

    def require_allowed_tenant(self, tenant_id: str) -> str:
        if not self.is_pilot_mode:
            return normalize_uuid_string(tenant_id)
        try:
            normalized = normalize_uuid_string(tenant_id)
        except (TypeError, ValueError) as exc:
            raise PilotExposureDeniedError(
                "tenant is not allowlisted for pilot access",
                code="pilot_tenant_not_allowlisted",
            ) from exc
        if normalized not in self.allowed_tenant_ids:
            raise PilotExposureDeniedError(
                "tenant is not allowlisted for pilot access",
                code="pilot_tenant_not_allowlisted",
            )
        return normalized

    def require_invited_email(self, email: str | None) -> str:
        normalized = str(email or "").strip().lower()
        if self.mode == "isolated_invited":
            if not normalized or normalized not in self.invited_user_emails:
                raise PilotExposureDeniedError(
                    "user is not invited for pilot access",
                    code="pilot_user_not_invited",
                )
        return normalized

    def require_invited_customer(self, *, tenant_id: str, email: str | None) -> None:
        self.require_customer_access_enabled()
        if self.mode == "isolated_invited":
            self.require_allowed_tenant(tenant_id)
            self.require_invited_email(email)

    def authorize_customer_request(
        self,
        *,
        auth_context: AuthContext,
        method: str,
        normalized_path: str,
    ) -> None:
        self.require_customer_access_enabled()
        if self.mode == "isolated_invited":
            self.require_invited_customer(
                tenant_id=auth_context.tenant_id,
                email=auth_context.email,
            )
            if auth_context.role not in AUTHENTICATED_ROLES:
                raise PilotExposureDeniedError(
                    "user is not invited for pilot access",
                    code="pilot_user_not_invited",
                )
            if not is_isolated_invited_route_allowed(method, normalized_path):
                raise PilotExposureDeniedError(
                    "route is disabled in pilot mode",
                    code="pilot_route_denied",
                )

    def require_customer_read_access(
        self,
        *,
        tenant_id: str,
        actor_email: str | None = None,
    ) -> None:
        if not self.is_pilot_mode:
            return
        self.require_invited_customer(tenant_id=tenant_id, email=actor_email)

    def require_customer_write_access(
        self,
        *,
        tenant_id: str,
        actor_email: str | None = None,
    ) -> None:
        del tenant_id, actor_email
        if not self.is_pilot_mode:
            return
        self.require_customer_access_enabled()
        raise PilotExposureDeniedError(
            "route is disabled in pilot mode",
            code="pilot_route_denied",
        )


DEFAULT_OFF_PILOT_EXPOSURE_POLICY = PilotExposurePolicy(
    mode="off",
    allowed_tenant_ids=frozenset(),
    invited_user_emails=frozenset(),
)


def build_pilot_exposure_policy(
    *,
    mode: PilotExposureMode,
    allowed_tenant_ids: frozenset[str],
    invited_user_emails: frozenset[str],
    public_signup_enabled: bool,
    auth_required: bool,
    crawler_agent_protocol: str,
    verified_artifact_serving_enforced: bool,
    discovery_worker_count: int = 1,
) -> PilotExposurePolicy:
    """Validate startup invariants and construct a ``PilotExposurePolicy``."""

    if mode != "off":
        if public_signup_enabled:
            raise RuntimeError(
                "EGP_PUBLIC_SIGNUP_ENABLED must be false when EGP_PILOT_EXPOSURE_MODE is active"
            )
        if not auth_required:
            raise RuntimeError(
                "EGP_AUTH_REQUIRED must be true when EGP_PILOT_EXPOSURE_MODE is active"
            )
        if crawler_agent_protocol != "off":
            raise RuntimeError(
                "EGP_CRAWLER_AGENT_PROTOCOL must be off when EGP_PILOT_EXPOSURE_MODE is active"
            )
        if not allowed_tenant_ids:
            raise RuntimeError(
                "EGP_PILOT_ALLOWED_TENANT_IDS must not be empty when "
                "EGP_PILOT_EXPOSURE_MODE is active"
            )
        if len(allowed_tenant_ids) != 1:
            raise RuntimeError(
                "EGP_PILOT_ALLOWED_TENANT_IDS must contain exactly one tenant UUID when "
                "EGP_PILOT_EXPOSURE_MODE is active"
            )
        if int(discovery_worker_count) != 1:
            raise RuntimeError(
                "EGP_DISCOVERY_WORKER_COUNT must be 1 when EGP_PILOT_EXPOSURE_MODE is active"
            )

    if mode == "shared_operator_only":
        if invited_user_emails:
            raise RuntimeError(
                "EGP_PILOT_INVITED_USER_EMAILS must be empty in shared_operator_only mode"
            )

    if mode == "isolated_invited":
        if not invited_user_emails:
            raise RuntimeError(
                "EGP_PILOT_INVITED_USER_EMAILS must not be empty in isolated_invited mode"
            )
        if not verified_artifact_serving_enforced:
            raise RuntimeError(
                "EGP_VERIFIED_ARTIFACT_SERVING_ENFORCED must be true in isolated_invited mode"
            )

    return PilotExposurePolicy(
        mode=mode,
        allowed_tenant_ids=allowed_tenant_ids,
        invited_user_emails=invited_user_emails,
    )
