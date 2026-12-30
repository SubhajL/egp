"""HTTP middleware, exception handlers, and router registration."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from egp_api.auth import authenticate_request, authenticate_request_async
from egp_api.config import (
    DEFAULT_LOCAL_WEB_ALLOW_ORIGIN_REGEX,
    canonicalize_web_origin,
    get_canonical_api_base_url,
    get_trusted_forwarded_hosts,
    validate_session_cookie_policy,
)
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
from egp_api.routes.project_ingest import router as project_ingest_router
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
        "/metrics",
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


def _is_non_cookie_integration_path(normalized_path: str) -> bool:
    if ".." in normalized_path.split("/"):
        return False
    if normalized_path.startswith("/internal/worker/"):
        return True
    if normalized_path.startswith("/v1/billing/payment-requests/") and normalized_path.endswith(
        "/callbacks"
    ):
        return True
    return normalized_path in _PROVIDER_WEBHOOK_PATHS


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

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request, exc: RequestValidationError):
        content: dict[str, object] = {"detail": exc.errors()}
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

        normalized_path = _normalize_request_path(request.url.path)
        is_unsafe_method = request.method.upper() not in _SAFE_HTTP_METHODS
        session_token = request.cookies.get(app.state.session_cookie_name)
        has_session_cookie = session_token is not None

        if normalized_path in _PUBLIC_READONLY_PATHS or _is_non_cookie_integration_path(
            normalized_path
        ):
            request.state.auth_context = None
            response = await call_next(request)
            return _attach_cors_headers(response, request=request, policy=origin_policy)

        if normalized_path in _SESSION_ORIGIN_REQUIRED_PATHS:
            if is_unsafe_method:
                is_trusted, _ = _extract_trusted_request_origin(request, policy=origin_policy)
                if not is_trusted:
                    return _untrusted_origin_response()
            request.state.auth_context = None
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
            response = await call_next(request)
            return _attach_cors_headers(response, request=request, policy=origin_policy)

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
                request.state.auth_context = authenticate_request(
                    authorization_header=authorization_values[0],
                    session_token=None,
                    jwt_secret=app.state.jwt_secret,
                    jwt_validation_policy=app.state.jwt_validation_policy,
                    session_authenticator=None,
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
            request.state.auth_context = await authenticate_request_async(
                authorization_header=None,
                session_token=session_token,
                jwt_secret=app.state.jwt_secret,
                jwt_validation_policy=app.state.jwt_validation_policy,
                session_authenticator=app.state.session_auth_runtime.authenticate,
            )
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
    app.include_router(project_ingest_router)
    app.include_router(projects_router)
    app.include_router(rules_router)
    app.include_router(runs_router)
    app.include_router(webhooks_router)
