"""Test-only real FastAPI launcher for the PR-1D browser CSRF regression spec.

Runs the real ``egp_api`` application (with SQLite schema bootstrap, lifespan,
real session cookies, and real auth middleware) plus non-secret request and DB
observers mounted ONLY in this test harness.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import text

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.support.app_factory import create_test_app  # noqa: E402

TENANT_ID = "11111111-1111-1111-1111-111111111111"
OWNER_USER_ID = "33333333-3333-3333-3333-333333333333"
OWNER_EMAIL = "owner@acme.example"
OWNER_PASSWORD = "correct horse battery staple"
OWNER_PASSWORD_HASH = (
    "pbkdf2_sha256$390000$testsalt12345678$nGS115avKMF_Pqj0rdAgkGSpzD5XoukfnqsHaEBcVM0"
)
TENANT_SLUG = "acme-intelligence"
TEST_JWT_SECRET = "playwright-csrf-test-secret-at-least-32-bytes"


def _seed_owner(app: FastAPI) -> None:
    now = datetime.now(UTC).isoformat()
    with app.state.db_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO tenants (
                    id, name, slug, plan_code, is_active, created_at, updated_at
                ) VALUES (
                    :id, 'Acme Intelligence', :slug,
                    'monthly_membership', 1, :now, :now
                )
                """
            ),
            {"id": TENANT_ID, "slug": TENANT_SLUG, "now": now},
        )
        connection.execute(
            text(
                """
                INSERT INTO users (
                    id, tenant_id, email, full_name, role, status,
                    password_hash, email_verified_at, mfa_secret, mfa_enabled,
                    created_at, updated_at
                ) VALUES (
                    :id, :tenant_id, :email, 'Owner User', 'owner', 'active',
                    :password_hash, :now, NULL, 0, :now, :now
                )
                """
            ),
            {
                "id": OWNER_USER_ID,
                "tenant_id": TENANT_ID,
                "email": OWNER_EMAIL,
                "password_hash": OWNER_PASSWORD_HASH,
                "now": now,
            },
        )


def build_csrf_browser_test_app(*, work_dir: Path, trusted_origin: str) -> FastAPI:
    """Build the real FastAPI app wrapped with non-secret test-only observation."""

    work_dir.mkdir(parents=True, exist_ok=True)
    db_path = work_dir / "csrf-browser.sqlite3"
    app = create_test_app(
        artifact_root=work_dir / "artifacts",
        database_url=f"sqlite+pysqlite:///{db_path}",
        auth_required=True,
        jwt_secret=TEST_JWT_SECRET,
        web_allowed_origins=[trusted_origin],
        payment_callback_secret="playwright-test-payment-callback-secret",
    )
    _seed_owner(app)

    observations: list[dict[str, Any]] = []

    @app.middleware("http")
    async def observe_requests(request, call_next):
        if request.url.path == "/__test/observations":
            return JSONResponse({"observations": list(observations)})
        if request.url.path == "/__test/mfa-state":
            with app.state.db_engine.connect() as connection:
                row = connection.execute(
                    text(
                        "SELECT mfa_secret, mfa_enabled FROM users "
                        "WHERE id = :user_id AND tenant_id = :tenant_id"
                    ),
                    {"user_id": OWNER_USER_ID, "tenant_id": TENANT_ID},
                ).one()
            return JSONResponse(
                {
                    "has_mfa_secret": row[0] is not None and str(row[0]) != "",
                    "mfa_enabled": bool(row[1]),
                }
            )
        response = await call_next(request)
        cookie_name = app.state.session_cookie_name
        error_code: str | None = None
        if response.status_code == 403:
            body_chunks: list[bytes] = []
            async for chunk in response.body_iterator:
                body_chunks.append(chunk)
            raw_body = b"".join(body_chunks)
            try:
                import json

                parsed_body = json.loads(raw_body.decode("utf-8"))
                if isinstance(parsed_body, dict) and isinstance(
                    parsed_body.get("code"), str
                ):
                    error_code = parsed_body["code"]
            except Exception:
                error_code = None
            from starlette.responses import Response as StarletteResponse

            response = StarletteResponse(
                content=raw_body,
                status_code=response.status_code,
                headers=dict(response.headers),
                media_type=response.media_type,
            )
        observations.append(
            {
                "method": request.method,
                "path": request.url.path,
                "origin": request.headers.get("origin"),
                "has_session_cookie": bool(request.cookies.get(cookie_name)),
                "status_code": response.status_code,
                "error_code": error_code,
                "has_acao": "access-control-allow-origin" in response.headers,
            }
        )
        return response

    return app


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run real API for PR-1D Playwright test."
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--trusted-origin", required=True)
    args = parser.parse_args()

    app = build_csrf_browser_test_app(
        work_dir=Path(args.work_dir),
        trusted_origin=args.trusted_origin,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
