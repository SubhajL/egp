"""Deployment wiring tests for PR-1D cookie origin and proxy-trust env relay."""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_PATH = REPO_ROOT / "docker-compose.yml"
ENV_TEMPLATE_PATH = REPO_ROOT / "deploy" / ".env.production.example"
VERCEL_DOC_PATH = REPO_ROOT / "docs" / "VERCEL_DEPLOYMENT.md"


def test_compose_api_service_relays_origin_and_forwarded_host_env_vars() -> None:
    compose = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))
    environment = compose["services"]["api"]["environment"]

    assert (
        environment.get("EGP_SESSION_COOKIE_NAME")
        == "${EGP_SESSION_COOKIE_NAME:-egp_session}"
    )
    assert (
        environment.get("EGP_SESSION_MAX_AGE_SECONDS")
        == "${EGP_SESSION_MAX_AGE_SECONDS:-604800}"
    )
    assert environment.get("EGP_API_BASE_URL") == "${EGP_API_BASE_URL:-}"
    assert (
        environment.get("EGP_TRUSTED_FORWARDED_HOSTS")
        == "${EGP_TRUSTED_FORWARDED_HOSTS:-}"
    )
    assert (
        environment.get("EGP_WEB_ALLOW_ORIGIN_REGEX")
        == "${EGP_WEB_ALLOW_ORIGIN_REGEX:-}"
    )


def test_env_template_and_vercel_doc_cover_csrf_samesite_and_forwarded_hosts() -> None:
    template = ENV_TEMPLATE_PATH.read_text(encoding="utf-8")
    doc = VERCEL_DOC_PATH.read_text(encoding="utf-8")

    assert "EGP_TRUSTED_FORWARDED_HOSTS=" in template
    assert "CORS and cookie CSRF trust" in template
    assert "EGP_SESSION_COOKIE_SAMESITE=lax" in doc
    assert "EGP_SESSION_COOKIE_SAMESITE=none" in doc
    assert "EGP_SESSION_COOKIE_SECURE=true" in doc
    assert "EGP_TRUSTED_FORWARDED_HOSTS" in doc
    assert "Origin" in doc
