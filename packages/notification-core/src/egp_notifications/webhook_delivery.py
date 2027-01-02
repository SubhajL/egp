"""Webhook delivery for machine-consumable notification events."""

from __future__ import annotations

import hmac
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Protocol

from egp_notifications.service import Notification
from egp_notifications.webhook_security import (
    ApprovedWebhookEndpoint,
    SafeWebhookTransport,
    WebhookEndpointPolicy,
    WebhookEndpointRejected,
    WebhookEndpointResolutionError,
    WebhookRedirectRejected,
)
from egp_shared_types.enums import NotificationType


@dataclass(frozen=True, slots=True)
class WebhookDeliveryBatchSummary:
    claimed: int = 0
    delivered: int = 0
    retried: int = 0
    failed: int = 0

    @property
    def processed_count(self) -> int:
        return self.delivered + self.retried + self.failed


@dataclass(frozen=True, slots=True)
class WebhookTransportResult:
    status_code: int
    body: str | None = None


@dataclass(frozen=True, slots=True)
class WebhookDispatchTarget:
    id: str
    tenant_id: str
    name: str
    url: str
    signing_secret: str
    notification_types: list[str]


@dataclass(frozen=True, slots=True)
class WebhookDeliveryRecord:
    id: str
    tenant_id: str
    webhook_subscription_id: str
    notification_id: str
    event_id: str
    notification_type: str
    project_id: str | None
    payload: dict[str, object]
    attempt_count: int
    delivery_status: str
    last_response_status_code: int | None
    last_response_body: str | None
    created_at: str
    updated_at: str
    last_attempted_at: str | None
    next_attempt_at: str | None
    processing_started_at: str | None
    delivered_at: str | None


class WebhookTransport(Protocol):
    def __call__(
        self,
        *,
        endpoint: ApprovedWebhookEndpoint,
        headers: dict[str, str],
        body: bytes,
        timeout_seconds: float,
    ) -> WebhookTransportResult: ...


class WebhookSecurityAuditRecorder(Protocol):
    def record_delivery_blocked(
        self,
        *,
        tenant_id: str,
        webhook_subscription_id: str,
        reason_code: str,
        stage: str,
        attempt_count: int,
    ) -> None: ...


class WebhookDeliveryStore(Protocol):
    def list_active_webhook_subscriptions(
        self,
        *,
        tenant_id: str,
        notification_type: NotificationType | str,
    ) -> list[WebhookDispatchTarget]: ...

    def create_or_get_webhook_delivery(
        self,
        *,
        tenant_id: str,
        webhook_subscription_id: str,
        notification_id: str,
        event_id: str,
        notification_type: NotificationType | str,
        project_id: str | None,
        payload: dict[str, object],
    ) -> WebhookDeliveryRecord: ...

    def record_webhook_delivery_attempt(
        self,
        *,
        tenant_id: str,
        delivery_id: str,
        delivery_status: str,
        response_status_code: int | None = None,
        response_body: str | None = None,
        delivered: bool = False,
        next_attempt_at: datetime | None = None,
        processing_started_at: datetime | None = None,
    ) -> WebhookDeliveryRecord: ...

    def get_webhook_dispatch_target(
        self,
        *,
        tenant_id: str,
        webhook_subscription_id: str,
    ) -> WebhookDispatchTarget | None: ...

    def claim_pending_webhook_deliveries(
        self,
        *,
        limit: int = 10,
        stale_after_seconds: float = 60.0,
    ) -> list[WebhookDeliveryRecord]: ...


def _build_webhook_payload(
    notification: Notification,
    *,
    template_vars: dict[str, str] | None,
) -> dict[str, object]:
    return {
        "event_id": notification.id,
        "event_type": notification.notification_type.value,
        "tenant_id": notification.tenant_id,
        "project_id": notification.project_id,
        "created_at": notification.created_at,
        "notification": {
            "id": notification.id,
            "channel": notification.channel,
            "subject": notification.subject,
            "body": notification.body,
            "status": notification.status,
            "sent_at": notification.sent_at,
        },
        "template_vars": dict(template_vars or {}),
    }


def _build_signature(*, signing_secret: str, body: bytes) -> str:
    digest = hmac.new(
        str(signing_secret).encode("utf-8"),
        body,
        sha256,
    ).hexdigest()
    return f"sha256={digest}"


def _is_success_status(status_code: int) -> bool:
    return 200 <= int(status_code) < 300


def _is_retryable_status(status_code: int) -> bool:
    return int(status_code) == 429 or int(status_code) >= 500


class WebhookDeliveryService:
    def __init__(
        self,
        *,
        repository: WebhookDeliveryStore,
        transport: WebhookTransport | None = None,
        timeout_seconds: float = 5.0,
        max_attempts: int = 3,
    ) -> None:
        self._repository = repository
        self._transport = transport
        self._timeout_seconds = float(timeout_seconds)
        self._max_attempts = max(1, int(max_attempts))

    def enqueue(
        self,
        *,
        notification: Notification,
        template_vars: dict[str, str] | None = None,
    ) -> bool:
        targets = self._repository.list_active_webhook_subscriptions(
            tenant_id=notification.tenant_id,
            notification_type=notification.notification_type,
        )
        if not targets:
            return False

        payload = _build_webhook_payload(notification, template_vars=template_vars)

        for target in targets:
            delivery = self._repository.create_or_get_webhook_delivery(
                tenant_id=notification.tenant_id,
                webhook_subscription_id=target.id,
                notification_id=notification.id,
                event_id=notification.id,
                notification_type=notification.notification_type,
                project_id=notification.project_id,
                payload=payload,
            )
            if delivery.delivery_status == "delivered":
                continue
        return True

    def deliver(
        self,
        *,
        notification: Notification,
        template_vars: dict[str, str] | None = None,
    ) -> bool:
        return self.enqueue(notification=notification, template_vars=template_vars)


class WebhookDeliveryProcessor:
    def __init__(
        self,
        *,
        repository: WebhookDeliveryStore,
        transport: WebhookTransport | None = None,
        endpoint_policy: WebhookEndpointPolicy | None = None,
        security_audit_recorder: WebhookSecurityAuditRecorder | None = None,
        timeout_seconds: float = 5.0,
        max_attempts: int = 3,
        retry_delay_seconds: float = 30.0,
        claim_limit: int = 10,
        claim_stale_after_seconds: float = 60.0,
        monotonic=time.monotonic,
    ) -> None:
        self._repository = repository
        self._endpoint_policy = endpoint_policy or WebhookEndpointPolicy()
        self._transport = transport or SafeWebhookTransport(
            endpoint_policy=self._endpoint_policy
        )
        self._security_audit_recorder = security_audit_recorder
        self._timeout_seconds = float(timeout_seconds)
        self._max_attempts = max(1, int(max_attempts))
        self._retry_delay_seconds = max(0.0, float(retry_delay_seconds))
        self._claim_limit = max(1, int(claim_limit))
        self._claim_stale_after_seconds = max(1.0, float(claim_stale_after_seconds))
        self._monotonic = monotonic

    def process_pending(self, *, limit: int | None = None) -> int:
        return self.process_pending_with_summary(limit=limit).processed_count

    def process_pending_with_summary(
        self, *, limit: int | None = None
    ) -> WebhookDeliveryBatchSummary:
        deliveries = self._repository.claim_pending_webhook_deliveries(
            limit=self._claim_limit if limit is None else max(1, int(limit)),
            stale_after_seconds=self._claim_stale_after_seconds,
        )
        delivered = 0
        retried = 0
        failed = 0
        for delivery in deliveries:
            result = self.process_delivery(delivery=delivery)
            if result.delivery_status == "delivered":
                delivered += 1
            elif result.delivery_status == "pending":
                retried += 1
            else:
                failed += 1
        return WebhookDeliveryBatchSummary(
            claimed=len(deliveries),
            delivered=delivered,
            retried=retried,
            failed=failed,
        )

    def process_delivery(
        self, *, delivery: WebhookDeliveryRecord
    ) -> WebhookDeliveryRecord:
        if delivery.delivery_status == "delivered":
            return delivery
        target = self._repository.get_webhook_dispatch_target(
            tenant_id=delivery.tenant_id,
            webhook_subscription_id=delivery.webhook_subscription_id,
        )
        if target is None:
            return self._repository.record_webhook_delivery_attempt(
                tenant_id=delivery.tenant_id,
                delivery_id=delivery.id,
                delivery_status="failed",
                response_status_code=None,
                response_body="webhook subscription not found or inactive",
                delivered=False,
                next_attempt_at=None,
                processing_started_at=None,
            )

        body = json.dumps(
            delivery.payload,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "X-EGP-Event-ID": delivery.event_id,
            "X-EGP-Event-Type": delivery.notification_type,
            "X-EGP-Tenant-ID": delivery.tenant_id,
            "X-EGP-Signature-256": _build_signature(
                signing_secret=target.signing_secret,
                body=body,
            ),
        }
        next_attempt_count = int(delivery.attempt_count) + 1

        try:
            deadline = self._monotonic() + self._timeout_seconds
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise TimeoutError("webhook delivery timed out")
            endpoint = self._endpoint_policy.resolve(
                target.url,
                timeout_seconds=remaining,
            )
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise TimeoutError("webhook delivery timed out")
            result = self._transport(
                endpoint=endpoint,
                headers=headers,
                body=body,
                timeout_seconds=remaining,
            )
            if _is_success_status(result.status_code):
                return self._repository.record_webhook_delivery_attempt(
                    tenant_id=delivery.tenant_id,
                    delivery_id=delivery.id,
                    delivery_status="delivered",
                    response_status_code=result.status_code,
                    response_body=result.body,
                    delivered=True,
                    next_attempt_at=None,
                    processing_started_at=None,
                )
            retryable = _is_retryable_status(result.status_code)
            return self._repository.record_webhook_delivery_attempt(
                tenant_id=delivery.tenant_id,
                delivery_id=delivery.id,
                delivery_status=(
                    "pending"
                    if retryable and next_attempt_count < self._max_attempts
                    else "failed"
                ),
                response_status_code=result.status_code,
                response_body=result.body,
                delivered=False,
                next_attempt_at=(
                    _next_attempt_at(self._retry_delay_seconds)
                    if retryable and next_attempt_count < self._max_attempts
                    else None
                ),
                processing_started_at=None,
            )
        except (WebhookEndpointRejected, WebhookRedirectRejected) as exc:
            if self._security_audit_recorder is not None:
                self._security_audit_recorder.record_delivery_blocked(
                    tenant_id=delivery.tenant_id,
                    webhook_subscription_id=delivery.webhook_subscription_id,
                    reason_code=exc.reason_code,
                    stage=(
                        "redirect"
                        if isinstance(exc, WebhookRedirectRejected)
                        else "delivery"
                    ),
                    attempt_count=next_attempt_count,
                )
            return self._repository.record_webhook_delivery_attempt(
                tenant_id=delivery.tenant_id,
                delivery_id=delivery.id,
                delivery_status="failed",
                response_status_code=None,
                response_body="blocked by webhook endpoint security policy",
                delivered=False,
                next_attempt_at=None,
                processing_started_at=None,
            )
        except WebhookEndpointResolutionError:
            return self._record_retryable_exception(
                delivery=delivery,
                next_attempt_count=next_attempt_count,
                response_body="webhook endpoint resolution failed",
            )
        except Exception:
            return self._record_retryable_exception(
                delivery=delivery,
                next_attempt_count=next_attempt_count,
                response_body="webhook transport failed",
            )

    def _record_retryable_exception(
        self,
        *,
        delivery: WebhookDeliveryRecord,
        next_attempt_count: int,
        response_body: str,
    ) -> WebhookDeliveryRecord:
        return self._repository.record_webhook_delivery_attempt(
            tenant_id=delivery.tenant_id,
            delivery_id=delivery.id,
            delivery_status=(
                "pending" if next_attempt_count < self._max_attempts else "failed"
            ),
            response_status_code=None,
            response_body=response_body,
            delivered=False,
            next_attempt_at=(
                _next_attempt_at(self._retry_delay_seconds)
                if next_attempt_count < self._max_attempts
                else None
            ),
            processing_started_at=None,
        )


def _next_attempt_at(retry_delay_seconds: float) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=max(0.0, float(retry_delay_seconds)))
