"""Notification service for e-GP alerts (email + in-app)."""

from __future__ import annotations

import logging
import math
import re
import smtplib
import ssl
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from typing import Protocol
from uuid import uuid4

from egp_shared_types.enums import NotificationType

logger = logging.getLogger(__name__)

_DEFAULT_SMTP_TIMEOUT_SECONDS = 15.0
_MAX_SMTP_TIMEOUT_SECONDS = 60.0
_MAX_EMAIL_LENGTH = 254
_FORBIDDEN_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_FORBIDDEN_EMAIL_CHARS_RE = re.compile(r"[\s,;<>()\"'\\:]")
_FORBIDDEN_DISPLAY_NAME_CHARS_RE = re.compile(r'[<>()"\\,;:[\]@]')
_LOCAL_PART_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+$")
_DOMAIN_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_TLD_RE = re.compile(r"^(?:[A-Za-z]{2,63}|xn--[A-Za-z0-9-]{2,59})$")
_DISPLAY_SENDER_RE = re.compile(r"^([^<>]{1,128})\s*<([^<>]+)>$")


class SmtpTlsError(RuntimeError):
    """Raised when verified SMTP TLS cannot be established or is weakened."""


class EmailValidationError(ValueError):
    """Raised when an email address, sender, or header fails security validation."""


def _assert_no_header_controls(raw: str, field_name: str) -> None:
    if _FORBIDDEN_CONTROL_RE.search(raw):
        raise EmailValidationError(
            f"{field_name} contains forbidden control characters"
        )


def _is_valid_single_email(candidate: str) -> bool:
    if not candidate or len(candidate) > _MAX_EMAIL_LENGTH:
        return False
    if _FORBIDDEN_CONTROL_RE.search(candidate) or _FORBIDDEN_EMAIL_CHARS_RE.search(
        candidate
    ):
        return False
    parts = candidate.split("@")
    if len(parts) != 2:
        return False
    local, domain = parts
    if (
        not local
        or len(local) > 64
        or local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or not _LOCAL_PART_RE.match(local)
    ):
        return False
    if len(domain) < 3 or len(domain) > 253:
        return False
    labels = domain.split(".")
    if len(labels) < 2:
        return False
    if not all(_DOMAIN_LABEL_RE.match(label) for label in labels):
        return False
    return bool(_TLD_RE.match(labels[-1]))


def _validate_single_email(raw: str, field_name: str) -> str:
    if not isinstance(raw, str):
        raise EmailValidationError(f"{field_name} must be a string")
    _assert_no_header_controls(raw, field_name)
    trimmed = raw.strip()
    if not _is_valid_single_email(trimmed):
        raise EmailValidationError(f"{field_name} must be a single valid email address")
    return trimmed


def _validate_sender_address(raw: str) -> tuple[str, str]:
    if not isinstance(raw, str):
        raise EmailValidationError("from_address must be a string")
    _assert_no_header_controls(raw, "from_address")
    trimmed = raw.strip()
    if not trimmed or "," in trimmed or ";" in trimmed:
        raise EmailValidationError("from_address must be a single sender address")
    if _is_valid_single_email(trimmed):
        return trimmed, trimmed
    match = _DISPLAY_SENDER_RE.match(trimmed)
    if match:
        display_name = match.group(1).strip()
        mailbox = match.group(2).strip()
        if (
            display_name
            and not _FORBIDDEN_DISPLAY_NAME_CHARS_RE.search(display_name)
            and _is_valid_single_email(mailbox)
        ):
            return formataddr((display_name, mailbox)), mailbox
    raise EmailValidationError("from_address is not a valid sender address")


def _validate_smtp_config(cfg: SmtpConfig) -> tuple[str, str, str, bool]:
    if not isinstance(cfg.host, str):
        raise ValueError("SMTP host must be a string")
    _assert_no_header_controls(cfg.host, "host")
    host = cfg.host.strip()
    if not host or any(ch.isspace() for ch in host):
        raise ValueError("SMTP host must be a non-empty hostname without whitespace")

    if (
        isinstance(cfg.port, bool)
        or not isinstance(cfg.port, int)
        or not (1 <= cfg.port <= 65535)
    ):
        raise ValueError("SMTP port must be an integer between 1 and 65535")

    if (
        isinstance(cfg.timeout_seconds, bool)
        or not isinstance(cfg.timeout_seconds, (int, float))
        or (
            isinstance(cfg.timeout_seconds, float)
            and not math.isfinite(cfg.timeout_seconds)
        )
        or cfg.timeout_seconds <= 0
        or cfg.timeout_seconds > _MAX_SMTP_TIMEOUT_SECONDS
    ):
        raise ValueError(
            f"SMTP timeout_seconds must be > 0 and <= {_MAX_SMTP_TIMEOUT_SECONDS}"
        )

    if not isinstance(cfg.username, str) or not isinstance(cfg.password, str):
        raise ValueError("SMTP credentials must be strings")
    _assert_no_header_controls(cfg.username, "username")
    has_user = bool(cfg.username.strip())
    has_pass = bool(cfg.password)
    if has_user != has_pass:
        raise ValueError(
            "SMTP username and password must either both be set or both be empty"
        )

    implicit_tls = (
        (cfg.port == 465)
        if cfg.use_implicit_tls is None
        else bool(cfg.use_implicit_tls)
    )
    if implicit_tls and not cfg.use_tls:
        raise ValueError("Implicit TLS SMTP requires use_tls=True")
    if (has_user or has_pass) and not cfg.use_tls:
        raise ValueError("Authenticated SMTP requires TLS (use_tls=True)")

    header_from, envelope_from = _validate_sender_address(cfg.from_address)
    return host, header_from, envelope_from, implicit_tls


def _assert_verified_ssl_context(ctx: ssl.SSLContext) -> ssl.SSLContext:
    if ctx.verify_mode != ssl.CERT_REQUIRED or not ctx.check_hostname:
        raise SmtpTlsError(
            "SMTP TLS context must require certificate and hostname verification"
        )
    if ctx.minimum_version < ssl.TLSVersion.TLSv1_2:
        raise SmtpTlsError("SMTP TLS context must enforce TLSv1.2 or higher")
    return ctx


class EmailSender(Protocol):
    def __call__(self, *, to: str, subject: str, body: str) -> None: ...


class NotificationStore(Protocol):
    def add(self, notification: Notification) -> None: ...

    def list_for_tenant(
        self, tenant_id: str, *, limit: int = 50
    ) -> list[Notification]: ...

    def mark_read(self, notification_id: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class Notification:
    id: str
    tenant_id: str
    project_id: str | None
    notification_type: NotificationType
    channel: str
    subject: str
    body: str
    status: str
    created_at: str
    sent_at: str | None = None


@dataclass
class SmtpConfig:
    host: str = "localhost"
    port: int = 587
    username: str = ""
    password: str = ""
    from_address: str = "noreply@egp-intelligence.th"
    use_tls: bool = True
    timeout_seconds: float = _DEFAULT_SMTP_TIMEOUT_SECONDS
    use_implicit_tls: bool | None = None

    def __post_init__(self) -> None:
        _validate_smtp_config(self)


class InAppNotificationStore:
    """Simple in-memory store for in-app notifications."""

    def __init__(self) -> None:
        self._notifications: list[Notification] = []

    def add(self, notification: Notification) -> None:
        self._notifications.append(notification)

    def list_for_tenant(self, tenant_id: str, *, limit: int = 50) -> list[Notification]:
        return [n for n in reversed(self._notifications) if n.tenant_id == tenant_id][
            :limit
        ]

    def mark_read(self, notification_id: str) -> bool:
        for i, n in enumerate(self._notifications):
            if n.id == notification_id:
                self._notifications[i] = Notification(
                    id=n.id,
                    tenant_id=n.tenant_id,
                    project_id=n.project_id,
                    notification_type=n.notification_type,
                    channel=n.channel,
                    subject=n.subject,
                    body=n.body,
                    status="read",
                    created_at=n.created_at,
                    sent_at=n.sent_at,
                )
                return True
        return False

    @property
    def count(self) -> int:
        return len(self._notifications)


NOTIFICATION_TEMPLATES: dict[NotificationType, tuple[str, str]] = {
    NotificationType.NEW_PROJECT: (
        "โครงการใหม่: {project_name}",
        "ระบบค้นพบโครงการใหม่\n\nชื่อโครงการ: {project_name}\nหน่วยงาน: {organization}\nงบประมาณ: {budget}\n\nเข้าสู่ระบบเพื่อดูรายละเอียด",
    ),
    NotificationType.WINNER_ANNOUNCED: (
        "ประกาศผู้ชนะ: {project_name}",
        "โครงการประกาศผู้ชนะแล้ว\n\nชื่อโครงการ: {project_name}\nหน่วยงาน: {organization}\n\nโครงการถูกปิดอัตโนมัติ",
    ),
    NotificationType.TOR_CHANGED: (
        "TOR เปลี่ยนแปลง: {project_name}",
        "พบการเปลี่ยนแปลงเอกสาร TOR\n\nชื่อโครงการ: {project_name}\nหน่วยงาน: {organization}\n\nกรุณาตรวจสอบเอกสารฉบับใหม่",
    ),
    NotificationType.RUN_FAILED: (
        "Crawl ล้มเหลว: Run {run_id}",
        "การทำงาน Crawl ล้มเหลว\n\nRun ID: {run_id}\nข้อผิดพลาด: {error_count} รายการ\n\nกรุณาตรวจสอบและลองใหม่",
    ),
    NotificationType.CONTRACT_SIGNED: (
        "ลงนามสัญญา: {project_name}",
        "โครงการลงนามสัญญาแล้ว\n\nชื่อโครงการ: {project_name}\nหน่วยงาน: {organization}",
    ),
    NotificationType.EXPORT_READY: (
        "ไฟล์ส่งออกพร้อมแล้ว",
        "ไฟล์ส่งออก Excel ของคุณพร้อมดาวน์โหลดแล้ว\n\nกรุณาเข้าสู่ระบบเพื่อดาวน์โหลด",
    ),
}


class NotificationService:
    """Delivers notifications via email and in-app store."""

    def __init__(
        self,
        *,
        smtp_config: SmtpConfig | None = None,
        in_app_store: NotificationStore | None = None,
        email_sender: EmailSender | None = None,
    ) -> None:
        self._smtp_config = smtp_config
        self._in_app_store = in_app_store or InAppNotificationStore()
        self._email_sender = email_sender

    def send(
        self,
        *,
        tenant_id: str,
        notification_type: NotificationType,
        project_id: str | None = None,
        recipient_email: str | None = None,
        recipient_emails: Sequence[str] | None = None,
        template_vars: dict[str, str] | None = None,
    ) -> Notification:
        template = NOTIFICATION_TEMPLATES.get(notification_type)
        variables = template_vars or {}
        recipients = _normalize_recipient_emails(recipient_email, recipient_emails)

        if template:
            subject = template[0].format_map(
                {
                    **variables,
                    **{
                        k: ""
                        for k in [
                            "project_name",
                            "organization",
                            "budget",
                            "run_id",
                            "error_count",
                        ]
                        if k not in variables
                    },
                }
            )
            body = template[1].format_map(
                {
                    **variables,
                    **{
                        k: ""
                        for k in [
                            "project_name",
                            "organization",
                            "budget",
                            "run_id",
                            "error_count",
                        ]
                        if k not in variables
                    },
                }
            )
        else:
            subject = f"แจ้งเตือน: {notification_type.value}"
            body = f"การแจ้งเตือนประเภท {notification_type.value}"

        now = datetime.now(UTC).isoformat()
        channels_used: list[str] = []

        # In-app notification (always)
        in_app = Notification(
            id=str(uuid4()),
            tenant_id=tenant_id,
            project_id=project_id,
            notification_type=notification_type,
            channel="in_app",
            subject=subject,
            body=body,
            status="pending",
            created_at=now,
        )
        self._in_app_store.add(in_app)
        channels_used.append("in_app")

        # Email notification (if configured or a test sender is provided)
        email_sent = False
        if recipients and (
            self._smtp_config is not None or self._email_sender is not None
        ):
            for recipient in recipients:
                try:
                    self._send_email(
                        to=recipient,
                        subject=subject,
                        body=body,
                    )
                    email_sent = True
                except Exception as exc:
                    logger.warning(
                        "Failed to send email notification for tenant=%s type=%s error_type=%s",
                        tenant_id,
                        notification_type.value,
                        type(exc).__name__,
                    )
            if email_sent:
                channels_used.append("email")

        return Notification(
            id=in_app.id,
            tenant_id=tenant_id,
            project_id=project_id,
            notification_type=notification_type,
            channel=",".join(channels_used),
            subject=subject,
            body=body,
            status="sent",
            created_at=now,
            sent_at=now,
        )

    def list_notifications(
        self, tenant_id: str, *, limit: int = 50
    ) -> list[Notification]:
        return self._in_app_store.list_for_tenant(tenant_id, limit=limit)

    def send_email_message(self, *, to: str, subject: str, body: str) -> bool:
        if self._email_sender is not None:
            self._email_sender(to=to, subject=subject, body=body)
            return True
        if self._smtp_config is None:
            return False
        try:
            self._send_email(to=to, subject=subject, body=body)
        except (
            SmtpTlsError,
            EmailValidationError,
            ValueError,
            ssl.SSLError,
            smtplib.SMTPException,
            OSError,
        ) as exc:
            logger.warning(
                "Direct email delivery failed error_type=%s",
                type(exc).__name__,
            )
            return False
        return True

    def _create_verified_ssl_context(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context()
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx

    def _send_email(self, *, to: str, subject: str, body: str) -> None:
        if self._email_sender is not None:
            self._email_sender(to=to, subject=subject, body=body)
            return
        if not self._smtp_config:
            return
        cfg = self._smtp_config
        host, header_from, envelope_from, implicit_tls = _validate_smtp_config(cfg)
        validated_to = _validate_single_email(to, "to")
        if not isinstance(subject, str):
            raise EmailValidationError("subject must be a string")
        _assert_no_header_controls(subject, "subject")

        msg = MIMEMultipart()
        msg["From"] = header_from
        msg["To"] = validated_to
        msg["Subject"] = subject
        msg.attach(MIMEText(body, "plain", "utf-8"))
        username = cfg.username.strip()

        if implicit_tls:
            tls_context = _assert_verified_ssl_context(
                self._create_verified_ssl_context()
            )
            with smtplib.SMTP_SSL(
                host,
                cfg.port,
                timeout=cfg.timeout_seconds,
                context=tls_context,
            ) as server:
                if not isinstance(server.sock, ssl.SSLSocket):
                    raise SmtpTlsError(
                        "Implicit TLS SMTP connection did not establish TLS"
                    )
                server.ehlo()
                if username:
                    server.login(username, cfg.password)
                server.sendmail(envelope_from, [validated_to], msg.as_string())
            return

        if cfg.use_tls:
            tls_context = _assert_verified_ssl_context(
                self._create_verified_ssl_context()
            )
            with smtplib.SMTP(host, cfg.port, timeout=cfg.timeout_seconds) as server:
                server.ehlo()
                if not server.has_extn("starttls"):
                    raise SmtpTlsError(
                        "SMTP server does not advertise STARTTLS; refusing plaintext downgrade"
                    )
                code, _ = server.starttls(context=tls_context)
                if code != 220 or not isinstance(server.sock, ssl.SSLSocket):
                    raise SmtpTlsError(
                        "SMTP STARTTLS handshake did not establish verified TLS"
                    )
                server.ehlo()
                if username:
                    server.login(username, cfg.password)
                server.sendmail(envelope_from, [validated_to], msg.as_string())
            return

        # Unauthenticated plaintext is only reachable when username and password are empty.
        with smtplib.SMTP(host, cfg.port, timeout=cfg.timeout_seconds) as server:
            server.ehlo()
            server.sendmail(envelope_from, [validated_to], msg.as_string())


def _normalize_recipient_emails(
    recipient_email: str | None,
    recipient_emails: Sequence[str] | None,
) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    values = ([] if recipient_email is None else [recipient_email]) + list(
        recipient_emails or []
    )
    for value in values:
        raw = str(value)
        if _FORBIDDEN_CONTROL_RE.search(raw):
            continue
        normalized = raw.strip()
        if not normalized or normalized in seen:
            continue
        ordered.append(normalized)
        seen.add(normalized)
    return ordered
