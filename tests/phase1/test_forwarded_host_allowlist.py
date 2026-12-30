"""Tests for deferred C1 X-Forwarded-Host / X-Forwarded-Proto trusted allowlist."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.phase1.test_documents_api import create_test_client, seed_project
from tests.support.artifact_fixtures import valid_pdf

TENANT_ID = "11111111-1111-1111-1111-111111111111"


def _seed_document(client: TestClient) -> str:
    project_id = seed_project(client)

    ingest = client.post(
        "/v1/documents/ingest",
        json={
            "tenant_id": TENANT_ID,
            "project_id": project_id,
            "file_name": "tor.pdf",
            "content_base64": base64.b64encode(valid_pdf("forwarded-host-test")).decode(
                "ascii"
            ),
            "source_label": "เอกสารประกวดราคา",
            "source_status_text": "ประกาศเชิญชวน",
        },
    )
    assert ingest.status_code == 201, ingest.text
    return str(ingest.json()["document"]["id"])


def _make_client(tmp_path: Path) -> TestClient:
    return create_test_client(tmp_path)


# ---------------------------------------------------------------------------
# T9: Default empty allowlist fails closed on all X-Forwarded-* headers
# ---------------------------------------------------------------------------


def test_download_link_fails_closed_when_forwarded_host_allowlist_is_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("EGP_TRUSTED_FORWARDED_HOSTS", raising=False)
    monkeypatch.delenv("EGP_API_BASE_URL", raising=False)
    client = _make_client(tmp_path)
    document_id = _seed_document(client)

    for spoofed_host in ("api.egptracker.com", "evil.attacker.com"):
        response = client.get(
            f"/v1/documents/{document_id}/download-link",
            params={"tenant_id": TENANT_ID},
            headers={
                "x-forwarded-proto": "https",
                "x-forwarded-host": spoofed_host,
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["direct"] is False
        assert body["url"] == f"/v1/documents/{document_id}/download"

    # Unlisted request Host with no forwarded headers and empty config also fails closed
    # to the origin-relative path (never reflects arbitrary Host authority).
    unlisted_host = client.get(
        f"/v1/documents/{document_id}/download-link",
        params={"tenant_id": TENANT_ID},
        headers={"host": "unlisted.example"},
    )
    assert unlisted_host.status_code == 200
    assert unlisted_host.json()["url"] == f"/v1/documents/{document_id}/download"


# ---------------------------------------------------------------------------
# T10: Explicit trusted allowlist accepts allowlisted host & rejects hostile variants
# ---------------------------------------------------------------------------


def test_download_link_accepts_explicitly_allowlisted_forwarded_host_and_proto(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EGP_TRUSTED_FORWARDED_HOSTS", "api.egptracker.com")
    monkeypatch.delenv("EGP_API_BASE_URL", raising=False)
    client = _make_client(tmp_path)
    document_id = _seed_document(client)

    response = client.get(
        f"/v1/documents/{document_id}/download-link",
        params={"tenant_id": TENANT_ID},
        headers={
            "x-forwarded-proto": "https",
            "x-forwarded-host": "api.egptracker.com",
        },
    )
    assert response.status_code == 200
    assert response.json()["url"] == (
        f"https://api.egptracker.com/v1/documents/{document_id}/download"
    )

    # Explicit default :443 with https canonicalizes cleanly
    default_port = client.get(
        f"/v1/documents/{document_id}/download-link",
        params={"tenant_id": TENANT_ID},
        headers={
            "x-forwarded-proto": "https",
            "x-forwarded-host": "API.EGPTRACKER.COM:443",
        },
    )
    assert default_port.status_code == 200
    assert default_port.json()["url"] == (
        f"https://api.egptracker.com/v1/documents/{document_id}/download"
    )


def test_download_link_default_port_allowlist_canonicalization_is_symmetric(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EGP_TRUSTED_FORWARDED_HOSTS", "api.egptracker.com:443")
    monkeypatch.delenv("EGP_API_BASE_URL", raising=False)
    client = _make_client(tmp_path / "https-port")
    document_id = _seed_document(client)

    # Configured :443 matches incoming https without explicit port and with :443
    for fwd_host in ("api.egptracker.com", "API.EGPTRACKER.COM:443"):
        resp = client.get(
            f"/v1/documents/{document_id}/download-link",
            params={"tenant_id": TENANT_ID},
            headers={"x-forwarded-proto": "https", "x-forwarded-host": fwd_host},
        )
        assert resp.status_code == 200
        assert resp.json()["url"] == (
            f"https://api.egptracker.com/v1/documents/{document_id}/download"
        )

    # Configured :443 MUST NOT match http (port 80)
    wrong_scheme = client.get(
        f"/v1/documents/{document_id}/download-link",
        params={"tenant_id": TENANT_ID},
        headers={
            "x-forwarded-proto": "http",
            "x-forwarded-host": "api.egptracker.com",
        },
    )
    assert wrong_scheme.status_code == 200
    assert wrong_scheme.json()["url"] == f"/v1/documents/{document_id}/download"

    # Symmetric HTTP :80 allowlist check
    monkeypatch.setenv("EGP_TRUSTED_FORWARDED_HOSTS", "internal-api.local:80")
    http_client = _make_client(tmp_path / "http-port")
    http_doc_id = _seed_document(http_client)
    http_ok = http_client.get(
        f"/v1/documents/{http_doc_id}/download-link",
        params={"tenant_id": TENANT_ID},
        headers={
            "x-forwarded-proto": "http",
            "x-forwarded-host": "internal-api.local",
        },
    )
    assert http_ok.status_code == 200
    assert http_ok.json()["url"] == (
        f"http://internal-api.local/v1/documents/{http_doc_id}/download"
    )
    https_mismatch = http_client.get(
        f"/v1/documents/{http_doc_id}/download-link",
        params={"tenant_id": TENANT_ID},
        headers={
            "x-forwarded-proto": "https",
            "x-forwarded-host": "internal-api.local",
        },
    )
    assert https_mismatch.status_code == 200
    assert https_mismatch.json()["url"] == f"/v1/documents/{http_doc_id}/download"


@pytest.mark.parametrize(
    "headers",
    [
        [("x-forwarded-proto", "https"), ("x-forwarded-host", "evil.attacker.com")],
        [
            ("x-forwarded-proto", "https"),
            ("x-forwarded-host", "api.egptracker.com.evil.com"),
        ],
        [
            ("x-forwarded-proto", "https"),
            ("x-forwarded-host", "evil-api.egptracker.com"),
        ],
        [
            ("x-forwarded-proto", "https"),
            ("x-forwarded-host", "api.egptracker.com:8443"),
        ],
        [
            ("x-forwarded-proto", "https"),
            ("x-forwarded-host", "evil.com, api.egptracker.com"),
        ],
        [
            ("x-forwarded-proto", "https"),
            ("x-forwarded-host", "api.egptracker.com, evil.com"),
        ],
        [
            ("x-forwarded-proto", "https"),
            ("x-forwarded-host", "api.egptracker.com"),
            ("x-forwarded-host", "evil.com"),
        ],
        [("x-forwarded-proto", "https"), ("x-forwarded-host", "bad host")],
        [
            ("x-forwarded-proto", "javascript"),
            ("x-forwarded-host", "api.egptracker.com"),
        ],
        [
            ("x-forwarded-proto", "https"),
            ("x-forwarded-proto", "http"),
            ("x-forwarded-host", "api.egptracker.com"),
        ],
        [
            ("x-forwarded-proto", "https, http"),
            ("x-forwarded-host", "api.egptracker.com"),
        ],
        [("x-forwarded-host", "api.egptracker.com")],
        [("x-forwarded-proto", "https")],
        [("x-forwarded-proto", "http")],
    ],
)
def test_download_link_discards_hostile_or_ambiguous_forwarding_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    headers: list[tuple[str, str]],
) -> None:
    monkeypatch.setenv("EGP_TRUSTED_FORWARDED_HOSTS", "api.egptracker.com")
    monkeypatch.delenv("EGP_API_BASE_URL", raising=False)
    client = _make_client(tmp_path)
    document_id = _seed_document(client)

    request = client.build_request(
        "GET",
        f"/v1/documents/{document_id}/download-link",
        params={"tenant_id": TENANT_ID},
        headers=headers,
    )
    response = client.send(request)
    assert response.status_code == 200
    # Host (`testserver`) is not in trusted_forwarded_hosts and EGP_API_BASE_URL is unset,
    # so failing closed returns the origin-relative path (zero untrusted authority).
    assert response.json()["url"] == f"/v1/documents/{document_id}/download"

    # Even when Host IS explicitly allowlisted, rejected forwarding headers MUST still
    # fail closed to the origin-relative path (never leaking http:// or ProxyHeadersMiddleware scheme).
    allowlisted_host_request = client.build_request(
        "GET",
        f"/v1/documents/{document_id}/download-link",
        params={"tenant_id": TENANT_ID},
        headers=[("host", "api.egptracker.com"), *headers],
    )
    allowlisted_host_response = client.send(allowlisted_host_request)
    assert allowlisted_host_response.status_code == 200
    assert (
        allowlisted_host_response.json()["url"]
        == f"/v1/documents/{document_id}/download"
    )


def test_download_link_rejected_forwarding_headers_fail_closed_behind_proxy_headers_middleware(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import json

    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    monkeypatch.setenv("EGP_TRUSTED_FORWARDED_HOSTS", "api.egptracker.com")
    monkeypatch.delenv("EGP_API_BASE_URL", raising=False)
    client = _make_client(tmp_path)
    document_id = _seed_document(client)
    wrapped_app = ProxyHeadersMiddleware(client.app, trusted_hosts="127.0.0.1")

    async def _get_url(extra_headers: list[tuple[bytes, bytes]]) -> str:
        body_chunks: list[bytes] = []
        status_code = 0
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": f"/v1/documents/{document_id}/download-link",
            "raw_path": f"/v1/documents/{document_id}/download-link".encode("ascii"),
            "query_string": f"tenant_id={TENANT_ID}".encode("ascii"),
            "headers": [(b"host", b"api.egptracker.com"), *extra_headers],
            "client": ("127.0.0.1", 9001),
            "server": ("api.egptracker.com", 80),
        }

        async def _receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            elif message["type"] == "http.response.body":
                body_chunks.append(message.get("body", b""))

        await wrapped_app(scope, _receive, _send)
        assert status_code == 200
        return str(json.loads(b"".join(body_chunks))["url"])

    # Duplicate X-Forwarded-Proto and partial X-Forwarded-Proto MUST fail closed to relative path
    for bad_headers in (
        [
            (b"x-forwarded-host", b"api.egptracker.com"),
            (b"x-forwarded-proto", b"https"),
            (b"x-forwarded-proto", b"http"),
        ],
        [(b"x-forwarded-proto", b"https")],
    ):
        assert (
            asyncio.run(_get_url(bad_headers))
            == f"/v1/documents/{document_id}/download"
        )


# ---------------------------------------------------------------------------
# T11: Canonical EGP_API_BASE_URL overrides spoofed Host + forwarded headers
# ---------------------------------------------------------------------------


def test_canonical_api_base_url_prevents_host_and_forwarded_header_poisoning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EGP_API_BASE_URL", "https://api.egptracker.com")
    monkeypatch.setenv("EGP_TRUSTED_FORWARDED_HOSTS", "api.egptracker.com")
    client = _make_client(tmp_path)
    document_id = _seed_document(client)

    response = client.get(
        f"/v1/documents/{document_id}/download-link",
        params={"tenant_id": TENANT_ID},
        headers={
            "host": "evil.attacker.com",
            "x-forwarded-host": "evil.attacker.com",
            "x-forwarded-proto": "http",
        },
    )
    assert response.status_code == 200
    assert response.json()["url"] == (
        f"https://api.egptracker.com/v1/documents/{document_id}/download"
    )

    # Partial forwarding metadata or protocol downgrade MUST NOT override canonical HTTPS
    for partial_or_downgrade_headers in (
        {"host": "api.egptracker.com", "x-forwarded-proto": "http"},
        {"x-forwarded-host": "api.egptracker.com", "x-forwarded-proto": "http"},
        {"x-forwarded-host": "alt.egptracker.com"},
    ):
        monkeypatch.setenv(
            "EGP_TRUSTED_FORWARDED_HOSTS",
            "api.egptracker.com,alt.egptracker.com",
        )
        canonical_client = _make_client(
            tmp_path
            / f"canonical-{abs(hash(tuple(sorted(partial_or_downgrade_headers.items()))))}"
        )
        canonical_doc_id = _seed_document(canonical_client)
        res = canonical_client.get(
            f"/v1/documents/{canonical_doc_id}/download-link",
            params={"tenant_id": TENANT_ID},
            headers=partial_or_downgrade_headers,
        )
        assert res.status_code == 200
        assert res.json()["url"] == (
            f"https://api.egptracker.com/v1/documents/{canonical_doc_id}/download"
        )


def test_trusted_forwarded_hosts_and_canonical_api_base_config_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from egp_api.config import (
        canonicalize_forwarded_host,
        get_canonical_api_base_url,
        get_trusted_forwarded_hosts,
    )

    assert canonicalize_forwarded_host("API.Example.COM") == "api.example.com"
    assert canonicalize_forwarded_host("api.example.com:8443") == "api.example.com:8443"
    assert canonicalize_forwarded_host("[::1]:8000") == "[::1]:8000"
    assert canonicalize_forwarded_host("*") is None
    assert canonicalize_forwarded_host("https://api.example.com") is None
    assert canonicalize_forwarded_host("api.example.com/path") is None
    assert canonicalize_forwarded_host("user@api.example.com") is None
    assert canonicalize_forwarded_host("api.example.com:99999") is None

    monkeypatch.setenv("EGP_TRUSTED_FORWARDED_HOSTS", "*")
    with pytest.raises(ValueError, match="EGP_TRUSTED_FORWARDED_HOSTS"):
        get_trusted_forwarded_hosts()

    monkeypatch.setenv(
        "EGP_TRUSTED_FORWARDED_HOSTS", "api.example.com, api.example.com"
    )
    assert get_trusted_forwarded_hosts() == ("api.example.com",)

    monkeypatch.setenv("EGP_API_BASE_URL", "https://api.example.com/")
    assert get_canonical_api_base_url() == "https://api.example.com"

    monkeypatch.setenv("EGP_API_BASE_URL", "https://api.example.com/bad-path")
    with pytest.raises(ValueError, match="EGP_API_BASE_URL"):
        get_canonical_api_base_url()

    monkeypatch.setenv("EGP_API_BASE_URL", "https://api.example.com///")
    with pytest.raises(ValueError, match="EGP_API_BASE_URL"):
        get_canonical_api_base_url()
