"""Controlled local loopback SMTP TLS and security tests (PR-1E)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import ipaddress
import logging
from pathlib import Path
import socket
import ssl
import threading
import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from egp_api.config import get_smtp_config
from egp_api.main import create_app
from egp_notifications.service import (
    EmailValidationError,
    NotificationService,
    SmtpConfig,
    SmtpTlsError,
)
from egp_shared_types.enums import NotificationType


@dataclass(frozen=True)
class EphemeralPki:
    ca_cert_path: Path
    trusted_localhost_cert: Path
    trusted_localhost_key: Path
    trusted_wrong_host_cert: Path
    trusted_wrong_host_key: Path
    untrusted_self_cert: Path
    untrusted_self_key: Path


def _build_pki(tmp_path: Path) -> EphemeralPki:
    now = datetime.now(UTC)

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "EGP Test CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    ca_cert_path = tmp_path / "ca.crt"
    ca_cert_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))

    def _issue_server(
        prefix: str,
        cn: str,
        sans: list[x509.GeneralName],
        *,
        self_signed: bool = False,
    ) -> tuple[Path, Path]:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
        issuer = subject if self_signed else ca_name
        signer = key if self_signed else ca_key
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(hours=1))
            .not_valid_after(now + timedelta(days=2))
            .add_extension(
                x509.BasicConstraints(ca=False, path_length=None), critical=True
            )
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
            )
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .sign(signer, hashes.SHA256())
        )
        cert_path = tmp_path / f"{prefix}.crt"
        key_path = tmp_path / f"{prefix}.key"
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        return cert_path, key_path

    ok_cert, ok_key = _issue_server(
        "localhost",
        "localhost",
        [x509.DNSName("localhost"), x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))],
    )
    wrong_cert, wrong_key = _issue_server(
        "wrong",
        "wrong-host.invalid",
        [x509.DNSName("wrong-host.invalid")],
    )
    self_cert, self_key = _issue_server(
        "untrusted",
        "localhost",
        [x509.DNSName("localhost"), x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))],
        self_signed=True,
    )
    return EphemeralPki(
        ca_cert_path=ca_cert_path,
        trusted_localhost_cert=ok_cert,
        trusted_localhost_key=ok_key,
        trusted_wrong_host_cert=wrong_cert,
        trusted_wrong_host_key=wrong_key,
        untrusted_self_cert=self_cert,
        untrusted_self_key=self_key,
    )


@dataclass
class LocalSmtpServer:
    mode: str
    cert_path: Path | None = None
    key_path: Path | None = None
    port: int = 0
    events: list[str] = field(default_factory=list)
    plaintext_auth_seen: bool = False
    plaintext_mail_seen: bool = False
    received_messages: list[tuple[str, list[str], str]] = field(default_factory=list)
    connection_count: int = 0
    _stop: threading.Event = field(default_factory=threading.Event)
    _sock: socket.socket | None = None
    _thread: threading.Thread | None = None

    def __enter__(self) -> LocalSmtpServer:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        srv.settimeout(0.1)
        self.port = srv.getsockname()[1]
        self._sock = srv
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _server_ssl_context(self) -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        assert self.cert_path is not None and self.key_path is not None
        ctx.load_cert_chain(certfile=str(self.cert_path), keyfile=str(self.key_path))
        return ctx

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            self.connection_count += 1
            worker = threading.Thread(
                target=self._handle_conn, args=(conn,), daemon=True
            )
            worker.start()

    def _handle_conn(self, raw_conn: socket.socket) -> None:
        conn: socket.socket = raw_conn
        conn.settimeout(2.0)
        is_tls = False
        try:
            if self.mode == "stall_greeting":
                self.events.append("STALL_GREETING")
                self._stop.wait(timeout=2.0)
                return

            if self.mode == "implicit_tls_ok":
                conn = self._server_ssl_context().wrap_socket(conn, server_side=True)
                is_tls = True
                self.events.append("TLS_OK")

            conn.sendall(b"220 localhost ESMTP test\r\n")
            buf = b""
            in_data = False
            data_lines: list[str] = []
            mail_from = ""
            rcpt_to: list[str] = []

            while not self._stop.is_set():
                while b"\r\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
                raw_line, buf = buf.split(b"\r\n", 1)
                line = raw_line.decode("utf-8", errors="replace")

                if in_data:
                    if line == ".":
                        in_data = False
                        self.received_messages.append(
                            (mail_from, list(rcpt_to), "\r\n".join(data_lines))
                        )
                        self.events.append("DATA_TLS" if is_tls else "DATA_PLAIN")
                        if self.mode == "stall_after_auth":
                            self.events.append("STALL_DATA")
                            self._stop.wait(timeout=2.0)
                            return
                        conn.sendall(b"250 2.0.0 Ok\r\n")
                        data_lines = []
                    else:
                        data_lines.append(line[1:] if line.startswith("..") else line)
                    continue

                upper = line.upper()
                if upper.startswith("EHLO ") or upper.startswith("HELO "):
                    self.events.append("EHLO_TLS" if is_tls else "EHLO_PLAIN")
                    lines = ["250-localhost"]
                    if not is_tls and self.mode in {
                        "starttls_ok",
                        "starttls_fail_454",
                        "stall_after_auth",
                    }:
                        lines.append("250-STARTTLS")
                    lines.append("250 AUTH PLAIN LOGIN")
                    conn.sendall(("\r\n".join(lines) + "\r\n").encode("ascii"))
                elif upper == "STARTTLS":
                    self.events.append("STARTTLS_CMD")
                    if self.mode == "starttls_fail_454":
                        conn.sendall(b"454 4.7.0 TLS unavailable\r\n")
                        continue
                    conn.sendall(b"220 2.0.0 Ready\r\n")
                    conn = self._server_ssl_context().wrap_socket(
                        conn, server_side=True
                    )
                    is_tls = True
                    self.events.append("TLS_OK")
                elif upper.startswith("AUTH "):
                    if not is_tls:
                        self.plaintext_auth_seen = True
                    self.events.append("AUTH_TLS" if is_tls else "AUTH_PLAIN")
                    conn.sendall(b"235 2.7.0 Auth OK\r\n")
                elif upper.startswith("MAIL FROM:"):
                    if not is_tls:
                        self.plaintext_mail_seen = True
                    mail_from = line[len("MAIL FROM:") :].strip()
                    rcpt_to = []
                    self.events.append("MAIL_TLS" if is_tls else "MAIL_PLAIN")
                    conn.sendall(b"250 2.1.0 Ok\r\n")
                elif upper.startswith("RCPT TO:"):
                    if not is_tls:
                        self.plaintext_mail_seen = True
                    rcpt_to.append(line[len("RCPT TO:") :].strip())
                    conn.sendall(b"250 2.1.5 Ok\r\n")
                elif upper == "DATA":
                    if not is_tls:
                        self.plaintext_mail_seen = True
                    in_data = True
                    data_lines = []
                    conn.sendall(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                elif upper in {"RSET", "NOOP"}:
                    conn.sendall(b"250 Ok\r\n")
                elif upper == "QUIT":
                    self.events.append("QUIT")
                    conn.sendall(b"221 Bye\r\n")
                    return
                else:
                    conn.sendall(b"502 Unsupported\r\n")
        except (ssl.SSLError, OSError, TimeoutError):
            self.events.append("CONN_ERROR")
        finally:
            try:
                conn.close()
            except OSError:
                pass


@pytest.fixture(scope="module")
def pki(tmp_path_factory: pytest.TempPathFactory) -> EphemeralPki:
    return _build_pki(tmp_path_factory.mktemp("smtp_pki"))


def test_untrusted_self_signed_cert_rejected_before_auth_or_data(
    pki: EphemeralPki,
) -> None:
    with LocalSmtpServer(
        "starttls_ok", pki.untrusted_self_cert, pki.untrusted_self_key
    ) as server:
        svc = NotificationService(
            smtp_config=SmtpConfig(
                host="localhost",
                port=server.port,
                username="sender@example.com",
                password="fixture-only-password",
                from_address="noreply@example.com",
                use_tls=True,
            )
        )
        with pytest.raises(ssl.SSLCertVerificationError):
            svc._send_email(to="recipient@example.com", subject="Test", body="Hello")
        assert server.plaintext_auth_seen is False
        assert server.plaintext_mail_seen is False
        assert server.received_messages == []


def test_authenticated_plaintext_use_tls_false_rejected_before_connect(
    pki: EphemeralPki,
) -> None:
    with LocalSmtpServer("no_starttls") as server:
        with pytest.raises(ValueError):
            cfg = SmtpConfig(
                host="127.0.0.1",
                port=server.port,
                username="sender@example.com",
                password="fixture-only-password",
                from_address="noreply@example.com",
                use_tls=False,
            )
            svc = NotificationService(smtp_config=cfg)
            svc._send_email(to="recipient@example.com", subject="Test", body="Hello")
        assert server.connection_count == 0
        assert server.plaintext_auth_seen is False


def test_starttls_stripped_and_454_cannot_downgrade_to_plaintext() -> None:
    for mode in ("no_starttls", "starttls_fail_454"):
        with LocalSmtpServer(mode) as server:
            svc = NotificationService(
                smtp_config=SmtpConfig(
                    host="127.0.0.1",
                    port=server.port,
                    username="sender@example.com",
                    password="fixture-only-password",
                    from_address="noreply@example.com",
                    use_tls=True,
                )
            )
            with pytest.raises(Exception):
                svc._send_email(
                    to="recipient@example.com", subject="Test", body="Hello"
                )
            assert server.plaintext_auth_seen is False
            assert server.plaintext_mail_seen is False
            assert server.received_messages == []


def test_crlf_and_multi_recipient_rejected_before_connect() -> None:
    with LocalSmtpServer("no_starttls") as server:
        svc = NotificationService(
            smtp_config=SmtpConfig(
                host="127.0.0.1",
                port=server.port,
                username="sender@example.com",
                password="fixture-only-password",
                from_address="noreply@example.com",
                use_tls=True,
            )
        )
        for bad_to in (
            "a@example.com, b@example.com",
            "a@example.com; b@example.com",
            "a@example.com\r\nBcc: evil@example.com",
            "not-an-email",
        ):
            with pytest.raises(ValueError):
                svc._send_email(to=bad_to, subject="Subject", body="Body")
        with pytest.raises(ValueError):
            svc._send_email(
                to="valid@example.com",
                subject="Hello\r\nBcc: evil@example.com",
                body="Body",
            )
        assert server.connection_count == 0


def test_notification_send_omits_raw_recipient_pii_in_failure_logs(
    pki: EphemeralPki, caplog: pytest.LogCaptureFixture
) -> None:
    with LocalSmtpServer(
        "starttls_ok", pki.untrusted_self_cert, pki.untrusted_self_key
    ) as server:
        svc = NotificationService(
            smtp_config=SmtpConfig(
                host="localhost",
                port=server.port,
                username="sender@example.com",
                password="fixture-only-password",
                from_address="noreply@example.com",
                use_tls=True,
            )
        )
        secret_email = "sensitive-user@private.example.com"
        with caplog.at_level(logging.WARNING):
            result = svc.send(
                tenant_id="11111111-1111-1111-1111-111111111111",
                notification_type=NotificationType.NEW_PROJECT,
                recipient_email=secret_email,
                template_vars={
                    "project_name": "P1",
                    "organization": "Org",
                    "budget": "100",
                },
            )
        assert result.channel == "in_app"
        assert secret_email not in caplog.text


def test_auth_forgot_password_remains_generic_202_when_smtp_tls_fails(
    tmp_path: Path, pki: EphemeralPki
) -> None:
    with LocalSmtpServer(
        "starttls_ok", pki.untrusted_self_cert, pki.untrusted_self_key
    ) as server:
        app = create_app(
            database_url=f"sqlite+pysqlite:///{tmp_path / 'auth_tls.sqlite3'}",
            bootstrap_schema=True,
            auth_required=True,
            jwt_secret="test-jwt-secret-minimum-32-bytes-ok",
            jwt_issuer="https://issuer.test",
            jwt_audience="egp-api-test",
            web_allowed_origins=["http://localhost:3000"],
            smtp_config=SmtpConfig(
                host="localhost",
                port=server.port,
                username="sender@example.com",
                password="fixture-only-password",
                from_address="noreply@example.com",
                use_tls=True,
            ),
        )
        tenant_id = "11111111-1111-1111-1111-111111111111"
        now = datetime.now(UTC).isoformat()
        from egp_db.repositories.auth_repo import hash_password

        with app.state.db_engine.begin() as connection:
            connection.execute(
                text(
                    """
                    INSERT INTO tenants (
                        id, name, slug, plan_code, is_active, created_at, updated_at
                    ) VALUES (
                        :id, 'Acme', 'acme-tls', 'monthly_membership', 1, :now, :now
                    )
                    """
                ),
                {"id": tenant_id, "now": now},
            )
            connection.execute(
                text(
                    """
                    INSERT INTO users (
                        id, tenant_id, email, full_name, role, status,
                        mfa_enabled, password_hash, created_at, updated_at
                    ) VALUES (
                        :id, :tenant_id, :email, :full_name, :role, 'active',
                        0, :password_hash, :now, :now
                    )
                    """
                ),
                {
                    "id": "22222222-2222-2222-2222-222222222222",
                    "tenant_id": tenant_id,
                    "email": "existing@example.com",
                    "full_name": "Existing Owner",
                    "role": "owner",
                    "password_hash": hash_password("StrongPassword123!"),
                    "now": now,
                },
            )
            connection.execute(
                text(
                    """
                    INSERT INTO users (
                        id, tenant_id, email, full_name, role, status,
                        mfa_enabled, created_at, updated_at
                    ) VALUES (
                        :id, :tenant_id, :email, :full_name, :role, 'active',
                        0, :now, :now
                    )
                    """
                ),
                {
                    "id": "33333333-3333-3333-3333-333333333333",
                    "tenant_id": tenant_id,
                    "email": "invitee@example.com",
                    "full_name": "Invited Viewer",
                    "role": "viewer",
                    "now": now,
                },
            )

        with TestClient(app, headers={"Origin": "http://localhost:3000"}) as client:
            resp = client.post(
                "/v1/auth/password/forgot",
                json={"tenant_slug": "acme-tls", "email": "existing@example.com"},
            )
            assert resp.status_code == 202
            assert resp.json() == {"status": "accepted"}
            assert server.connection_count == 1
            assert server.events.count("STARTTLS_CMD") == 1

            login = client.post(
                "/v1/auth/login",
                json={
                    "tenant_slug": "acme-tls",
                    "email": "existing@example.com",
                    "password": "StrongPassword123!",
                },
            )
            assert login.status_code == 200
            assert server.connection_count == 1
            assert server.events.count("STARTTLS_CMD") == 1

            verify_resp = client.post("/v1/auth/email/verification/send")
            assert verify_resp.status_code == 503
            assert verify_resp.json() == {
                "detail": "email delivery is not configured",
                "code": "email_delivery_not_configured",
            }
            assert server.connection_count == 2
            assert server.events.count("STARTTLS_CMD") == 2
            for forbidden in (
                "existing@example.com",
                "localhost",
                "SSL",
                "CERTIFICATE",
            ):
                assert forbidden not in verify_resp.text

            invite_resp = client.post(
                "/v1/admin/users/33333333-3333-3333-3333-333333333333/invite"
            )
            assert invite_resp.status_code == 503
            assert invite_resp.json() == {"detail": "email delivery is not configured"}
            assert server.connection_count == 3
            assert server.events.count("STARTTLS_CMD") == 3
            for forbidden in ("invitee@example.com", "localhost", "SSL", "CERTIFICATE"):
                assert forbidden not in invite_resp.text

        assert server.plaintext_auth_seen is False
        assert server.plaintext_mail_seen is False
        assert server.received_messages == []


def test_trusted_ca_wrong_hostname_cert_rejected_before_auth_or_data(
    pki: EphemeralPki, monkeypatch: pytest.MonkeyPatch
) -> None:
    with LocalSmtpServer(
        "starttls_ok", pki.trusted_wrong_host_cert, pki.trusted_wrong_host_key
    ) as server:
        svc = NotificationService(
            smtp_config=SmtpConfig(
                host="localhost",
                port=server.port,
                username="sender@example.com",
                password="fixture-only-password",
                from_address="noreply@example.com",
                use_tls=True,
            )
        )
        monkeypatch.setattr(
            svc,
            "_create_verified_ssl_context",
            lambda: ssl.create_default_context(cafile=str(pki.ca_cert_path)),
        )
        with pytest.raises(ssl.SSLCertVerificationError):
            svc._send_email(to="recipient@example.com", subject="Test", body="Hello")
        assert server.plaintext_auth_seen is False
        assert server.plaintext_mail_seen is False
        assert server.received_messages == []


def test_weakened_ssl_context_is_hard_rejected(
    pki: EphemeralPki, monkeypatch: pytest.MonkeyPatch
) -> None:
    with LocalSmtpServer(
        "starttls_ok", pki.trusted_localhost_cert, pki.trusted_localhost_key
    ) as server:
        svc = NotificationService(
            smtp_config=SmtpConfig(
                host="localhost",
                port=server.port,
                username="sender@example.com",
                password="fixture-only-password",
                from_address="noreply@example.com",
                use_tls=True,
            )
        )
        weak_ctx = ssl.create_default_context(cafile=str(pki.ca_cert_path))
        weak_ctx.check_hostname = False
        weak_ctx.verify_mode = ssl.CERT_NONE
        monkeypatch.setattr(svc, "_create_verified_ssl_context", lambda: weak_ctx)
        with pytest.raises(SmtpTlsError):
            svc._send_email(to="recipient@example.com", subject="Test", body="Hello")
        assert server.connection_count == 0


def test_verified_ca_starttls_and_implicit_tls_deliver_messages(
    pki: EphemeralPki, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _trusted_ctx() -> ssl.SSLContext:
        ctx = ssl.create_default_context(cafile=str(pki.ca_cert_path))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx

    with LocalSmtpServer(
        "starttls_ok", pki.trusted_localhost_cert, pki.trusted_localhost_key
    ) as starttls_srv:
        svc = NotificationService(
            smtp_config=SmtpConfig(
                host="localhost",
                port=starttls_srv.port,
                username="sender@example.com",
                password="fixture-only-password",
                from_address="e-GP Platform <noreply@example.com>",
                use_tls=True,
            )
        )
        monkeypatch.setattr(svc, "_create_verified_ssl_context", _trusted_ctx)
        assert svc.send_email_message(
            to="recipient@example.com",
            subject="Verified STARTTLS",
            body="Hello over verified STARTTLS",
        )
        assert starttls_srv.plaintext_auth_seen is False
        assert starttls_srv.plaintext_mail_seen is False
        assert len(starttls_srv.received_messages) == 1
        assert starttls_srv.events.index("TLS_OK") < starttls_srv.events.index(
            "AUTH_TLS"
        )
        assert starttls_srv.received_messages[0][0] == "<noreply@example.com>"
        assert starttls_srv.received_messages[0][1] == ["<recipient@example.com>"]

    with LocalSmtpServer(
        "implicit_tls_ok", pki.trusted_localhost_cert, pki.trusted_localhost_key
    ) as implicit_srv:
        svc_ssl = NotificationService(
            smtp_config=SmtpConfig(
                host="localhost",
                port=implicit_srv.port,
                username="sender@example.com",
                password="fixture-only-password",
                from_address="noreply@example.com",
                use_tls=True,
                use_implicit_tls=True,
            )
        )
        monkeypatch.setattr(svc_ssl, "_create_verified_ssl_context", _trusted_ctx)
        assert svc_ssl.send_email_message(
            to="recipient@example.com",
            subject="Verified Implicit TLS",
            body="Hello over implicit TLS",
        )
        assert implicit_srv.plaintext_auth_seen is False
        assert len(implicit_srv.received_messages) == 1
        assert implicit_srv.events.index("TLS_OK") < implicit_srv.events.index(
            "AUTH_TLS"
        )


def test_bounded_timeout_fires_on_stalled_greeting_and_stalled_data(
    pki: EphemeralPki, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _trusted_ctx() -> ssl.SSLContext:
        ctx = ssl.create_default_context(cafile=str(pki.ca_cert_path))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx

    with LocalSmtpServer("stall_greeting") as greeting_srv:
        svc = NotificationService(
            smtp_config=SmtpConfig(
                host="127.0.0.1",
                port=greeting_srv.port,
                username="sender@example.com",
                password="fixture-only-password",
                from_address="noreply@example.com",
                use_tls=True,
                timeout_seconds=0.3,
            )
        )
        started = time.monotonic()
        with pytest.raises((TimeoutError, OSError)):
            svc._send_email(to="recipient@example.com", subject="Test", body="Hello")
        assert time.monotonic() - started < 2.0

    with LocalSmtpServer(
        "stall_after_auth", pki.trusted_localhost_cert, pki.trusted_localhost_key
    ) as data_srv:
        svc = NotificationService(
            smtp_config=SmtpConfig(
                host="localhost",
                port=data_srv.port,
                username="sender@example.com",
                password="fixture-only-password",
                from_address="noreply@example.com",
                use_tls=True,
                timeout_seconds=0.3,
            )
        )
        monkeypatch.setattr(svc, "_create_verified_ssl_context", _trusted_ctx)
        started = time.monotonic()
        with pytest.raises((TimeoutError, OSError)):
            svc._send_email(to="recipient@example.com", subject="Test", body="Hello")
        assert time.monotonic() - started < 2.0
        assert "STALL_DATA" in data_srv.events


def test_incomplete_credentials_mutation_and_fake_sender_preserved() -> None:
    with pytest.raises(ValueError):
        SmtpConfig(
            host="smtp.example.invalid", port=587, username="only-user", password=""
        )

    with pytest.raises(EmailValidationError):
        SmtpConfig(
            host="smtp.example.invalid",
            port=587,
            from_address="a@example.com, b@example.com",
        )

    with LocalSmtpServer("no_starttls") as server:
        cfg = SmtpConfig(
            host="127.0.0.1",
            port=server.port,
            username="sender@example.com",
            password="fixture-only-password",
            from_address="noreply@example.com",
            use_tls=True,
        )
        cfg.use_tls = False  # post-construction mutation must still fail closed
        svc = NotificationService(smtp_config=cfg)
        with pytest.raises(ValueError):
            svc._send_email(to="recipient@example.com", subject="Test", body="Hello")
        assert server.connection_count == 0

    sent: list[tuple[str, str, str]] = []
    fake_svc = NotificationService(
        email_sender=lambda *, to, subject, body: sent.append((to, subject, body))
    )
    assert (
        fake_svc.send_email_message(to="ops@example.com", subject="Sub", body="Body")
        is True
    )
    assert sent == [("ops@example.com", "Sub", "Body")]

    noop_svc = NotificationService(smtp_config=None)
    assert (
        noop_svc.send_email_message(to="ops@example.com", subject="Sub", body="Body")
        is False
    )


def test_get_smtp_config_validates_canonical_tls_flag_and_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EGP_SMTP_HOST", "smtp.example.invalid")
    monkeypatch.setenv("EGP_SMTP_PORT", "99999")
    monkeypatch.setenv("EGP_SMTP_USERNAME", "sender@example.com")
    monkeypatch.setenv("EGP_SMTP_PASSWORD", "fixture-only-password")
    monkeypatch.setenv("EGP_SMTP_USE_TLS", "true")
    with pytest.raises(ValueError):
        get_smtp_config()

    monkeypatch.setenv("EGP_SMTP_PORT", "587")
    monkeypatch.setenv("EGP_SMTP_USE_TLS", "flase")
    with pytest.raises(ValueError):
        get_smtp_config()

    monkeypatch.setenv("EGP_SMTP_USE_TLS", "false")
    with pytest.raises(ValueError):
        get_smtp_config()

    monkeypatch.setenv("EGP_SMTP_USE_TLS", "YES")
    monkeypatch.setenv("EGP_SMTP_FROM", "e-GP Platform <noreply@example.com>")
    cfg = get_smtp_config()
    assert cfg is not None
    assert cfg.use_tls is True
    assert cfg.timeout_seconds == 15.0

    for ctrl in ("\u0085", "\u009f", "\u2028", "\u2029"):
        monkeypatch.setenv("EGP_SMTP_HOST", f"{ctrl}smtp.example.invalid")
        with pytest.raises(ValueError):
            get_smtp_config()
        monkeypatch.setenv("EGP_SMTP_HOST", "smtp.example.invalid")

        monkeypatch.setenv("EGP_SMTP_PORT", f"{ctrl}587")
        with pytest.raises(ValueError):
            get_smtp_config()
        monkeypatch.setenv("EGP_SMTP_PORT", "587")

        monkeypatch.setenv("EGP_SMTP_USE_TLS", f"{ctrl}true")
        with pytest.raises(ValueError):
            get_smtp_config()
        monkeypatch.setenv("EGP_SMTP_USE_TLS", "true")

        monkeypatch.setenv("EGP_SMTP_FROM", f"{ctrl}noreply@example.com")
        with pytest.raises(ValueError):
            get_smtp_config()
        monkeypatch.setenv("EGP_SMTP_FROM", "noreply@example.com")


def test_malformed_sender_display_names_and_c1_controls_rejected_before_connect(
    pki: EphemeralPki, monkeypatch: pytest.MonkeyPatch
) -> None:
    for bad_from in (
        "Support (Test <real@example.com>",
        "Support )Test <real@example.com>",
        'Support "Quoted" <real@example.com>',
        "spoof@attacker.invalid <real@example.com>",
        "Test [1] <real@example.com>",
        "Test: Admin <real@example.com>",
        "\u0085noreply@example.com",
        "\u2028noreply@example.com",
    ):
        with pytest.raises(EmailValidationError):
            SmtpConfig(
                host="smtp.example.invalid",
                port=587,
                username="sender@example.com",
                password="fixture-only-password",
                from_address=bad_from,
                use_tls=True,
            )

    with LocalSmtpServer("no_starttls") as server:
        svc = NotificationService(
            smtp_config=SmtpConfig(
                host="127.0.0.1",
                port=server.port,
                username="sender@example.com",
                password="fixture-only-password",
                from_address="e-GP.th Platform <noreply@example.com>",
                use_tls=True,
            )
        )
        for ctrl in ("\u0085", "\u009f", "\u2028", "\u2029"):
            with pytest.raises(EmailValidationError):
                svc._send_email(
                    to=f"{ctrl}user@example.com", subject="Subject", body="Body"
                )
            with pytest.raises(EmailValidationError):
                svc._send_email(
                    to="user@example.com", subject=f"Hello{ctrl}World", body="Body"
                )
        assert server.connection_count == 0

    def _trusted_ctx() -> ssl.SSLContext:
        ctx = ssl.create_default_context(cafile=str(pki.ca_cert_path))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx

    with LocalSmtpServer(
        "starttls_ok", pki.trusted_localhost_cert, pki.trusted_localhost_key
    ) as starttls_srv:
        svc = NotificationService(
            smtp_config=SmtpConfig(
                host="localhost",
                port=starttls_srv.port,
                username="sender@example.com",
                password="fixture-only-password",
                from_address="e-GP.th Platform <noreply@example.com>",
                use_tls=True,
            )
        )
        monkeypatch.setattr(svc, "_create_verified_ssl_context", _trusted_ctx)
        assert svc.send_email_message(
            to="recipient@example.com",
            subject="Formatted Sender",
            body="Hello",
        )
        assert len(starttls_srv.received_messages) == 1
        envelope_from, envelope_to, raw_data = starttls_srv.received_messages[0]
        assert envelope_from == "<noreply@example.com>"
        assert envelope_to == ["<recipient@example.com>"]
        assert 'From: "e-GP.th Platform" <noreply@example.com>' in raw_data


def test_extreme_timeout_mutation_stays_inside_delivery_failure_boundary() -> None:
    with LocalSmtpServer("no_starttls") as server:
        for invalid_timeout in (10**500, -(10**500), float("nan"), float("inf")):
            cfg = SmtpConfig(
                host="127.0.0.1",
                port=server.port,
                username="sender@example.com",
                password="fixture-only-password",
                from_address="noreply@example.com",
                use_tls=True,
            )
            cfg.timeout_seconds = invalid_timeout  # type: ignore[assignment]
            svc = NotificationService(smtp_config=cfg)
            with pytest.raises(ValueError):
                svc._send_email(to="recipient@example.com", subject="Test", body="Body")
            assert (
                svc.send_email_message(
                    to="recipient@example.com", subject="Test", body="Body"
                )
                is False
            )
        assert server.connection_count == 0
