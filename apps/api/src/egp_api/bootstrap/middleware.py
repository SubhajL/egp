"""HTTP middleware, exception handlers, and router registration."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from egp_api.auth import (
    AUTHENTICATED_ROLES,
    AuthContext,
    authenticate_request,
    authenticate_request_async,
    validate_metrics_scrape_authorization,
)
from egp_api.config import (
    DEFAULT_LOCAL_WEB_ALLOW_ORIGIN_REGEX,
    canonicalize_web_origin,
    get_canonical_api_base_url,
    get_trusted_forwarded_hosts,
    validate_session_cookie_policy,
)
from egp_api.pilot_exposure import (
    DEFAULT_OFF_PILOT_EXPOSURE_POLICY,
    PilotExposureDeniedError,
    PilotExposurePolicy,
)
from egp_api.services.auth_service import auth_context_from_user
from egp_api.services.session_auth_runtime import SessionAuthenticationUnavailableError
from egp_api.routes.admin import router as admin_router
from egp_api.routes.auth import router as auth_router
from egp_api.routes.billing import router as billing_router
from egp_api.routes.crawler_agent import (
    internal_router as crawler_agent_internal_router,
)
from egp_api.routes.crawler_agent import router as crawler_agent_router
from egp_api.routes.crawler_runtime import (
    internal_router as crawler_runtime_internal_router,
)
from egp_api.routes.crawler_runtime import router as crawler_runtime_router
from egp_api.routes.dashboard import router as dashboard_router
from egp_api.routes.documents import router as documents_router
from egp_api.routes.exports import router as exports_router
from egp_api.routes.line_integration import router as line_integration_router
from egp_api.routes.pilot_operator import (
    pilot_admission_http_status,
    router as pilot_operator_router,
)
from egp_api.routes.project_ingest import router as project_ingest_router
from egp_db.pilot_admission import PilotAdmissionDeniedError
from egp_api.routes.projects import router as projects_router
from egp_api.routes.rules import router as rules_router
from egp_api.routes.runs import router as runs_router
from egp_api.routes.webhooks import router as webhooks_router

VALIDATION_CODE_OVERRIDES: dict[tuple[str, str, str], str] = {
    ("/v1/auth/register", "password", "string_too_short"): "validation_password_too_short",
    ("/v1/auth/register", "email", "missing"): "validation_email_required",
    ("/v1/auth/register", "password", "missing"): "validation_password_required",
    ("/v1/auth/register", "company_name", "missing"): "validation_company_name_required",
    ("/v1/rules/profiles", "name", "missing"): "validation_profile_name_required",
    ("/v1/rules/profiles", "keywords", "missing"): "validation_keywords_required",
}
_logger = logging.getLogger(__name__)


class LivenessResponse(BaseModel):
    status: Literal["ok"]


class ReadinessDatabaseCheckResponse(BaseModel):
    status: Literal["ok", "error", "unknown"]


class ReadinessMigrationCheckResponse(ReadinessDatabaseCheckResponse):
    pending_count: int | None
    unexpected_count: int | None


class ReadinessChecksResponse(BaseModel):
    database: ReadinessDatabaseCheckResponse
    migrations: ReadinessMigrationCheckResponse


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    reason: str | None = None
    checks: ReadinessChecksResponse


def _validation_error_code(exc: RequestValidationError, *, path: str) -> str | None:
    for error in exc.errors():
        loc = error.get("loc")
        if not isinstance(loc, (list, tuple)) or len(loc) < 2:
            continue
        if loc[0] != "body":
            continue
        field = str(loc[-1])
        code = VALIDATION_CODE_OVERRIDES.get((path, field, str(error.get("type") or "")))
        if code is not None:
            return code
    return None


_SAFE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_PUBLIC_READONLY_PATHS = frozenset(
    {
        "/health",
        "/live",
        "/ready",
        "/openapi.json",
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
    }
)
_SESSION_ORIGIN_REQUIRED_PATHS = frozenset(
    {
        "/v1/auth/login",
        "/v1/auth/logout",
        "/v1/auth/register",
        "/v1/auth/invite/accept",
        "/v1/auth/password/reset",
    }
)
_CONDITIONAL_ORIGIN_AUTH_PATHS = frozenset(
    {
        "/v1/auth/password/forgot",
        "/v1/auth/email/verify",
    }
)
_PROVIDER_WEBHOOK_PATHS = frozenset(
    {
        "/v1/billing/providers/opn/webhooks",
        "/v1/billing/providers/stripe/webhooks",
        # LINE delivers webhooks unauthenticated; the route enforces the
        # mandatory X-Line-Signature HMAC check instead of JWT auth.
        "/v1/integrations/line/webhook",
    }
)
_PILOT_OPERATOR_ROUTE_PAIRS = frozenset(
    {
        ("POST", "/v1/operator/pilot/admissions"),
        ("GET", "/v1/operator/pilot/custody"),
    }
)


@dataclass(frozen=True, slots=True)
class _EffectiveOriginPolicy:
    allowed_origins: frozenset[str]
    allowed_origins_list: tuple[str, ...]
    allow_origin_regex_pattern: str | None
    allow_origin_regex: re.Pattern[str] | None

    def is_trusted_canonical_origin(self, canonical_origin: str) -> bool:
        if canonical_origin in self.allowed_origins:
            return True
        return bool(
            self.allow_origin_regex is not None
            and self.allow_origin_regex.fullmatch(canonical_origin)
        )

    def cors_headers_for_request(
        self,
        request: Request,
        *,
        include_expose_headers: bool = True,
    ) -> dict[str, str]:
        origin_values = request.headers.getlist("origin")
        if len(origin_values) != 1:
            return {}
        return self.cors_headers_for_origin(
            origin_values[0],
            include_expose_headers=include_expose_headers,
        )

    def cors_headers_for_origin(
        self,
        origin: str | None,
        *,
        include_expose_headers: bool = True,
    ) -> dict[str, str]:
        canonical = canonicalize_web_origin(origin, allow_path=False)
        if canonical is None or not self.is_trusted_canonical_origin(canonical):
            return {}
        headers = {
            "Access-Control-Allow-Origin": canonical,
            "Access-Control-Allow-Credentials": "true",
            "Vary": "Origin",
        }
        if include_expose_headers:
            headers["Access-Control-Expose-Headers"] = "Content-Disposition"
        return headers


def _build_effective_origin_policy(
    *,
    resolved_web_allowed_origins: list[str],
    resolved_web_allow_origin_regex: str | None,
) -> _EffectiveOriginPolicy:
    canonical_list: list[str] = []
    seen: set[str] = set()
    for raw_origin in resolved_web_allowed_origins:
        raw_text = str(raw_origin or "").strip()
        candidate = (
            raw_text[:-1] if raw_text.endswith("/") and not raw_text.endswith("//") else raw_text
        )
        canonical = canonicalize_web_origin(candidate, allow_path=False)
        if canonical is None:
            raise ValueError(f"invalid web allowed origin: {raw_origin!r}")
        if canonical not in seen:
            seen.add(canonical)
            canonical_list.append(canonical)

    effective_regex_pattern = (
        resolved_web_allow_origin_regex.strip() if resolved_web_allow_origin_regex else None
    )
    if (
        canonical_list
        and effective_regex_pattern == DEFAULT_LOCAL_WEB_ALLOW_ORIGIN_REGEX
        and not os.getenv("EGP_WEB_ALLOW_ORIGIN_REGEX", "").strip()
    ):
        effective_regex_pattern = None

    compiled_regex = re.compile(effective_regex_pattern) if effective_regex_pattern else None
    return _EffectiveOriginPolicy(
        allowed_origins=frozenset(canonical_list),
        allowed_origins_list=tuple(canonical_list),
        allow_origin_regex_pattern=effective_regex_pattern,
        allow_origin_regex=compiled_regex,
    )


def _normalize_request_path(path: str) -> str:
    stripped = path.rstrip("/")
    return stripped or "/"


def _raw_routing_path(request: Request) -> str:
    scope_path = request.scope.get("path")
    if isinstance(scope_path, str) and scope_path:
        return scope_path
    return request.url.path


def _has_unsafe_path_syntax(raw_path: str) -> bool:
    if not raw_path or not raw_path.startswith("/"):
        return True
    if any(ord(ch) <= 32 or 127 <= ord(ch) <= 159 for ch in raw_path):
        return True
    normalized = _normalize_request_path(raw_path)
    if normalized == "/":
        return False
    segments = normalized.lstrip("/").split("/")
    return any(segment in {"", ".", ".."} for segment in segments)


def _is_provider_callback_path(normalized_path: str) -> bool:
    if normalized_path.startswith("/v1/billing/payment-requests/") and normalized_path.endswith(
        "/callbacks"
    ):
        return True
    return normalized_path in _PROVIDER_WEBHOOK_PATHS


def _is_non_cookie_integration_path(normalized_path: str) -> bool:
    segments = normalized_path.split("/")
    if "." in segments or ".." in segments:
        return False
    if normalized_path.startswith("/internal/worker/"):
        return True
    return _is_provider_callback_path(normalized_path)


def _extract_trusted_request_origin(
    request: Request,
    *,
    policy: _EffectiveOriginPolicy,
) -> tuple[bool, str | None]:
    origin_values = request.headers.getlist("origin")
    if len(origin_values) > 1:
        return False, None
    if len(origin_values) == 1:
        canonical = canonicalize_web_origin(origin_values[0], allow_path=False)
        if canonical is not None and policy.is_trusted_canonical_origin(canonical):
            return True, canonical
        return False, None

    referer_values = request.headers.getlist("referer")
    if len(referer_values) != 1:
        return False, None
    canonical = canonicalize_web_origin(referer_values[0], allow_path=True)
    if canonical is not None and policy.is_trusted_canonical_origin(canonical):
        return True, canonical
    return False, None


def _untrusted_origin_response() -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={
            "detail": "untrusted request origin",
            "code": "untrusted_request_origin",
        },
    )


def _pilot_denied_response(
    exc: PilotExposureDeniedError,
    *,
    request: Request,
    policy: _EffectiveOriginPolicy,
) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.detail,
            "code": exc.code,
        },
        headers=policy.cors_headers_for_request(request),
    )


async def _verify_isolated_invited_bearer_identity(
    *,
    auth_context: AuthContext,
    app: FastAPI,
    pilot_policy: PilotExposurePolicy,
) -> AuthContext:
    pilot_policy.require_allowed_tenant(auth_context.tenant_id)
    if auth_context.role not in AUTHENTICATED_ROLES:
        raise PilotExposureDeniedError(
            "user is not invited for pilot access",
            code="pilot_user_not_invited",
        )
    if auth_context.user_id is not None and auth_context.user_id != auth_context.subject:
        raise PilotExposureDeniedError(
            "user is not invited for pilot access",
            code="pilot_user_not_invited",
        )
    raw_user_id = auth_context.user_id or auth_context.subject
    try:
        db_user = await run_in_threadpool(
            app.state.auth_repository.get_user_by_id,
            tenant_id=auth_context.tenant_id,
            user_id=raw_user_id,
        )
    except (TypeError, ValueError) as exc:
        raise PilotExposureDeniedError(
            "user is not invited for pilot access",
            code="pilot_user_not_invited",
        ) from exc
    except Exception as exc:
        _logger.warning(
            "isolated_invited bearer user lookup failed",
            extra={"tenant_id": auth_context.tenant_id},
            exc_info=True,
        )
        raise SessionAuthenticationUnavailableError("bearer user lookup failed") from exc
    if db_user is None:
        raise PilotExposureDeniedError(
            "user is not invited for pilot access",
            code="pilot_user_not_invited",
        )
    if not db_user.tenant_is_active or db_user.status != "active":
        raise PilotExposureDeniedError(
            "account is not active",
            code="account_not_active",
        )
    if (
        not auth_context.email
        or db_user.email.strip().lower() != auth_context.email.strip().lower()
    ):
        raise PilotExposureDeniedError(
            "user is not invited for pilot access",
            code="pilot_user_not_invited",
        )
    rebound = auth_context_from_user(db_user)
    pilot_policy.require_invited_customer(
        tenant_id=rebound.tenant_id,
        email=rebound.email,
    )
    if rebound.role not in AUTHENTICATED_ROLES:
        raise PilotExposureDeniedError(
            "user is not invited for pilot access",
            code="pilot_user_not_invited",
        )
    return rebound


async def _validate_supplied_authorization_for_auth_route(
    *,
    request: Request,
    app: FastAPI,
    origin_policy: _EffectiveOriginPolicy,
    pilot_policy: PilotExposurePolicy,
) -> Response | None:
    auth_values = request.headers.getlist("authorization")
    if not auth_values:
        return None
    if not app.state.auth_required and not pilot_policy.is_pilot_mode:
        return None
    try:
        if len(auth_values) > 1:
            raise HTTPException(status_code=401, detail="invalid bearer token")
        auth_context = authenticate_request(
            authorization_header=auth_values[0],
            session_token=None,
            jwt_secret=app.state.jwt_secret,
            jwt_validation_policy=app.state.jwt_validation_policy,
            session_authenticator=None,
        )
        if pilot_policy.mode == "isolated_invited":
            await _verify_isolated_invited_bearer_identity(
                auth_context=auth_context,
                app=app,
                pilot_policy=pilot_policy,
            )
    except PilotExposureDeniedError as exc:
        return _pilot_denied_response(exc, request=request, policy=origin_policy)
    except SessionAuthenticationUnavailableError:
        return JSONResponse(
            status_code=503,
            content={"detail": "session authentication temporarily unavailable"},
            headers=origin_policy.cors_headers_for_request(request),
        )
    except Exception as exc:
        status_code = getattr(exc, "status_code", 401)
        detail = getattr(exc, "detail", "invalid bearer token")
        return JSONResponse(
            status_code=status_code,
            content={"detail": detail},
            headers=origin_policy.cors_headers_for_request(request),
        )
    return None


def _merge_vary_origin(response: Response) -> None:
    existing_vary = response.headers.get("vary")
    if not existing_vary:
        response.headers["Vary"] = "Origin"
        return
    tokens = [token.strip().lower() for token in existing_vary.split(",") if token.strip()]
    if "origin" not in tokens and "*" not in tokens:
        response.headers["Vary"] = f"{existing_vary}, Origin"


def _attach_cors_headers(
    response: Response,
    *,
    request: Request,
    policy: _EffectiveOriginPolicy,
) -> Response:
    cors_headers = policy.cors_headers_for_request(request)
    if not cors_headers:
        for header_name in (
            "access-control-allow-origin",
            "access-control-allow-credentials",
            "access-control-expose-headers",
        ):
            if header_name in response.headers:
                del response.headers[header_name]
        return response
    for key, value in cors_headers.items():
        if key.lower() == "vary":
            _merge_vary_origin(response)
        else:
            response.headers[key] = value
    return response


def configure_http_pipeline(
    *,
    app: FastAPI,
    resolved_web_allowed_origins: list[str],
    resolved_web_allow_origin_regex: str | None,
) -> None:
    if hasattr(app.state, "session_cookie_secure") and hasattr(
        app.state, "session_cookie_samesite"
    ):
        validate_session_cookie_policy(
            secure=app.state.session_cookie_secure,
            samesite=app.state.session_cookie_samesite,
        )

    origin_policy = _build_effective_origin_policy(
        resolved_web_allowed_origins=resolved_web_allowed_origins,
        resolved_web_allow_origin_regex=resolved_web_allow_origin_regex,
    )
    app.state.effective_origin_policy = origin_policy
    app.state.trusted_forwarded_hosts = get_trusted_forwarded_hosts()
    app.state.canonical_api_base_url = get_canonical_api_base_url()

    @app.exception_handler(PilotExposureDeniedError)
    async def pilot_exposure_exception_handler(
        request: Request, exc: PilotExposureDeniedError
    ) -> JSONResponse:
        return _pilot_denied_response(exc, request=request, policy=origin_policy)

    @app.exception_handler(PilotAdmissionDeniedError)
    async def pilot_admission_exception_handler(
        request: Request, exc: PilotAdmissionDeniedError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=pilot_admission_http_status(exc.code),
            content={"detail": exc.detail, "code": exc.code},
            headers=origin_policy.cors_headers_for_request(request),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request, exc: RequestValidationError):
        content: dict[str, object] = {
            "detail": jsonable_encoder(exc.errors(), custom_encoder={Exception: str})
        }
        code = _validation_error_code(exc, path=request.url.path)
        if code is not None:
            content["code"] = code
        return JSONResponse(
            status_code=422,
            content=content,
            headers=origin_policy.cors_headers_for_request(request),
        )

    _register_auth_middleware(app=app, origin_policy=origin_policy)
    _register_routes(app)


def _register_auth_middleware(
    *,
    app: FastAPI,
    origin_policy: _EffectiveOriginPolicy,
) -> None:
    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        raw_routing_path = _raw_routing_path(request)
        normalized_path = _normalize_request_path(raw_routing_path)
        collapsed_segments = [
            segment
            for segment in raw_routing_path.split("/")
            if segment and segment != "."
        ]
        if collapsed_segments and collapsed_segments[0] == "metrics":
            request.state.auth_context = None
            if raw_routing_path != "/metrics" or _has_unsafe_path_syntax(
                raw_routing_path
            ):
                return JSONResponse(
                    status_code=404,
                    content={"detail": "Not Found"},
                    headers={"Cache-Control": "no-store"},
                )
            method = request.method.upper()
            if method not in {"GET", "HEAD"}:
                return JSONResponse(
                    status_code=405,
                    content={"detail": "Method Not Allowed"},
                    headers={
                        "Allow": "GET, HEAD",
                        "Cache-Control": "no-store",
                    },
                )
            metrics_auth_error = validate_metrics_scrape_authorization(request)
            if metrics_auth_error is not None:
                status_code, detail = metrics_auth_error
                return JSONResponse(
                    status_code=status_code,
                    content={"detail": detail},
                    headers={"Cache-Control": "no-store"},
                )
            response = await call_next(request)
            response.headers["Cache-Control"] = "no-store"
            for cors_header in (
                "access-control-allow-origin",
                "access-control-allow-credentials",
                "access-control-expose-headers",
            ):
                if cors_header in response.headers:
                    del response.headers[cors_header]
            return response

        if request.method == "OPTIONS":
            request.state.auth_context = None
            headers = origin_policy.cors_headers_for_request(
                request,
                include_expose_headers=False,
            )
            if headers:
                headers.update(
                    {
                        "Access-Control-Allow-Methods": "DELETE, GET, HEAD, OPTIONS, PATCH, POST, PUT",
                        "Access-Control-Max-Age": "600",
                    }
                )
                requested_headers = request.headers.get("access-control-request-headers")
                if requested_headers:
                    headers["Access-Control-Allow-Headers"] = requested_headers
            return Response(status_code=200, headers=headers)

        method = request.method.upper()
        is_unsafe_method = method not in _SAFE_HTTP_METHODS
        session_token = request.cookies.get(app.state.session_cookie_name)
        has_session_cookie = session_token is not None
        pilot_policy: PilotExposurePolicy = getattr(
            app.state, "pilot_exposure_policy", DEFAULT_OFF_PILOT_EXPOSURE_POLICY
        )
        public_signup_enabled = bool(getattr(app.state, "public_signup_enabled", False))
        path_has_unsafe_syntax = _has_unsafe_path_syntax(raw_routing_path)

        if not path_has_unsafe_syntax and (
            normalized_path in _PUBLIC_READONLY_PATHS
            or (normalized_path == "/v1/auth/config" and method in {"GET", "HEAD"})
        ):
            request.state.auth_context = None
            response = await call_next(request)
            return _attach_cors_headers(response, request=request, policy=origin_policy)

        if not path_has_unsafe_syntax and (
            (method, normalized_path) in _PILOT_OPERATOR_ROUTE_PAIRS
        ):
            if is_unsafe_method and has_session_cookie:
                is_trusted, _ = _extract_trusted_request_origin(request, policy=origin_policy)
                if not is_trusted:
                    return _untrusted_origin_response()
            request.state.auth_context = None
            response = await call_next(request)
            return _attach_cors_headers(response, request=request, policy=origin_policy)

        if not path_has_unsafe_syntax and _is_non_cookie_integration_path(normalized_path):
            request.state.auth_context = None
            if _is_provider_callback_path(normalized_path) and pilot_policy.is_pilot_mode:
                return _pilot_denied_response(
                    PilotExposureDeniedError(
                        "pilot billing and provider callbacks are disabled",
                        code="pilot_callback_disabled",
                    ),
                    request=request,
                    policy=origin_policy,
                )
            response = await call_next(request)
            return _attach_cors_headers(response, request=request, policy=origin_policy)

        if normalized_path == "/v1/auth/register":
            if is_unsafe_method:
                is_trusted, _ = _extract_trusted_request_origin(request, policy=origin_policy)
                if not is_trusted:
                    return _untrusted_origin_response()
            request.state.auth_context = None
            if not public_signup_enabled or pilot_policy.is_pilot_mode:
                return _pilot_denied_response(
                    PilotExposureDeniedError(
                        "public registration is disabled",
                        code="public_registration_disabled",
                    ),
                    request=request,
                    policy=origin_policy,
                )
            auth_error = await _validate_supplied_authorization_for_auth_route(
                request=request,
                app=app,
                origin_policy=origin_policy,
                pilot_policy=pilot_policy,
            )
            if auth_error is not None:
                return auth_error
            response = await call_next(request)
            return _attach_cors_headers(response, request=request, policy=origin_policy)

        if normalized_path in _SESSION_ORIGIN_REQUIRED_PATHS:
            if is_unsafe_method:
                is_trusted, _ = _extract_trusted_request_origin(request, policy=origin_policy)
                if not is_trusted:
                    return _untrusted_origin_response()
            request.state.auth_context = None
            if pilot_policy.mode == "shared_operator_only":
                return _pilot_denied_response(
                    PilotExposureDeniedError(
                        "customer access is disabled in shared-data pilot mode",
                        code="pilot_customer_access_denied",
                    ),
                    request=request,
                    policy=origin_policy,
                )
            auth_error = await _validate_supplied_authorization_for_auth_route(
                request=request,
                app=app,
                origin_policy=origin_policy,
                pilot_policy=pilot_policy,
            )
            if auth_error is not None:
                return auth_error
            response = await call_next(request)
            return _attach_cors_headers(response, request=request, policy=origin_policy)

        if normalized_path in _CONDITIONAL_ORIGIN_AUTH_PATHS:
            if is_unsafe_method and (
                has_session_cookie
                or bool(request.headers.getlist("origin"))
                or bool(request.headers.getlist("referer"))
            ):
                is_trusted, _ = _extract_trusted_request_origin(request, policy=origin_policy)
                if not is_trusted:
                    return _untrusted_origin_response()
            request.state.auth_context = None
            if pilot_policy.mode == "shared_operator_only":
                return _pilot_denied_response(
                    PilotExposureDeniedError(
                        "customer access is disabled in shared-data pilot mode",
                        code="pilot_customer_access_denied",
                    ),
                    request=request,
                    policy=origin_policy,
                )
            auth_error = await _validate_supplied_authorization_for_auth_route(
                request=request,
                app=app,
                origin_policy=origin_policy,
                pilot_policy=pilot_policy,
            )
            if auth_error is not None:
                return auth_error
            response = await call_next(request)
            return _attach_cors_headers(response, request=request, policy=origin_policy)

        if pilot_policy.mode == "shared_operator_only":
            if is_unsafe_method and has_session_cookie:
                is_trusted, _ = _extract_trusted_request_origin(request, policy=origin_policy)
                if not is_trusted:
                    return _untrusted_origin_response()
            request.state.auth_context = None
            return _pilot_denied_response(
                PilotExposureDeniedError(
                    "customer access is disabled in shared-data pilot mode",
                    code="pilot_customer_access_denied",
                ),
                request=request,
                policy=origin_policy,
            )

        if not app.state.auth_required:
            if is_unsafe_method and has_session_cookie:
                is_trusted, _ = _extract_trusted_request_origin(request, policy=origin_policy)
                if not is_trusted:
                    return _untrusted_origin_response()
            request.state.auth_context = None
            response = await call_next(request)
            return _attach_cors_headers(response, request=request, policy=origin_policy)

        authorization_values = request.headers.getlist("authorization")
        if authorization_values:
            origin_trusted: bool | None = None
            if is_unsafe_method and has_session_cookie:
                origin_trusted, _ = _extract_trusted_request_origin(
                    request,
                    policy=origin_policy,
                )
            try:
                if len(authorization_values) > 1:
                    raise HTTPException(status_code=401, detail="invalid bearer token")
                auth_context = authenticate_request(
                    authorization_header=authorization_values[0],
                    session_token=None,
                    jwt_secret=app.state.jwt_secret,
                    jwt_validation_policy=app.state.jwt_validation_policy,
                    session_authenticator=None,
                )
                if pilot_policy.mode == "isolated_invited":
                    auth_context = await _verify_isolated_invited_bearer_identity(
                        auth_context=auth_context,
                        app=app,
                        pilot_policy=pilot_policy,
                    )
                    if path_has_unsafe_syntax:
                        raise PilotExposureDeniedError(
                            "route is disabled in pilot mode",
                            code="pilot_route_denied",
                        )
                    pilot_policy.authorize_customer_request(
                        auth_context=auth_context,
                        method=method,
                        normalized_path=normalized_path,
                    )
                request.state.auth_context = auth_context
            except PilotExposureDeniedError as exc:
                if is_unsafe_method and has_session_cookie and not origin_trusted:
                    return _untrusted_origin_response()
                return _pilot_denied_response(exc, request=request, policy=origin_policy)
            except SessionAuthenticationUnavailableError:
                if is_unsafe_method and has_session_cookie and not origin_trusted:
                    return _untrusted_origin_response()
                return JSONResponse(
                    status_code=503,
                    content={"detail": "session authentication temporarily unavailable"},
                    headers=origin_policy.cors_headers_for_request(request),
                )
            except Exception as exc:
                if is_unsafe_method and has_session_cookie and not origin_trusted:
                    return _untrusted_origin_response()
                status_code = getattr(exc, "status_code", 401)
                detail = getattr(exc, "detail", "invalid bearer token")
                return JSONResponse(
                    status_code=status_code,
                    content={"detail": detail},
                    headers=origin_policy.cors_headers_for_request(request),
                )
            response = await call_next(request)
            return _attach_cors_headers(response, request=request, policy=origin_policy)

        if is_unsafe_method and has_session_cookie:
            is_trusted, _ = _extract_trusted_request_origin(request, policy=origin_policy)
            if not is_trusted:
                return _untrusted_origin_response()

        try:
            auth_context = await authenticate_request_async(
                authorization_header=None,
                session_token=session_token,
                jwt_secret=app.state.jwt_secret,
                jwt_validation_policy=app.state.jwt_validation_policy,
                session_authenticator=app.state.session_auth_runtime.authenticate,
            )
            if pilot_policy.mode == "isolated_invited":
                if path_has_unsafe_syntax:
                    raise PilotExposureDeniedError(
                        "route is disabled in pilot mode",
                        code="pilot_route_denied",
                    )
                pilot_policy.authorize_customer_request(
                    auth_context=auth_context,
                    method=method,
                    normalized_path=normalized_path,
                )
            request.state.auth_context = auth_context
        except PilotExposureDeniedError as exc:
            return _pilot_denied_response(exc, request=request, policy=origin_policy)
        except SessionAuthenticationUnavailableError:
            return JSONResponse(
                status_code=503,
                content={"detail": "session authentication temporarily unavailable"},
                headers=origin_policy.cors_headers_for_request(request),
            )
        except Exception as exc:
            status_code = getattr(exc, "status_code", 401)
            detail = getattr(exc, "detail", "invalid bearer token")
            return JSONResponse(
                status_code=status_code,
                content={"detail": detail},
                headers=origin_policy.cors_headers_for_request(request),
            )
        response = await call_next(request)
        return _attach_cors_headers(response, request=request, policy=origin_policy)


def _register_routes(app: FastAPI) -> None:
    @app.get("/health", response_model=LivenessResponse)
    def health() -> LivenessResponse:
        return LivenessResponse(status="ok")

    @app.get("/live", response_model=LivenessResponse)
    def live() -> LivenessResponse:
        return LivenessResponse(status="ok")

    @app.get(
        "/ready",
        response_model=ReadinessResponse,
        responses={503: {"model": ReadinessResponse}},
    )
    def ready(response: Response) -> ReadinessResponse:
        snapshot = app.state.readiness_service.build_readiness_snapshot()
        if not snapshot.is_ready:
            _logger.warning(
                "readiness check failed",
                extra={
                    "readiness_reason": snapshot.reason,
                    "pending_migration_count": snapshot.pending_count,
                },
            )
        response.status_code = 200 if snapshot.is_ready else 503
        return ReadinessResponse.model_validate(snapshot.to_payload())

    app.include_router(auth_router)
    app.include_router(admin_router)
    app.include_router(billing_router)
    app.include_router(crawler_agent_internal_router)
    app.include_router(crawler_agent_router)
    app.include_router(crawler_runtime_internal_router)
    app.include_router(crawler_runtime_router)
    app.include_router(dashboard_router)
    app.include_router(documents_router)
    app.include_router(exports_router)
    app.include_router(line_integration_router)
    app.include_router(pilot_operator_router)
    app.include_router(project_ingest_router)
    app.include_router(projects_router)
    app.include_router(rules_router)
    app.include_router(runs_router)
    app.include_router(webhooks_router)
