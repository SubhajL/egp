"""Crawler-agent V1 service: containment gate and tenant-assertion boundary.

Two responsibilities that must not live in the repository or the route:

1. **The containment gate.** While ``EGP_CRAWLER_AGENT_PROTOCOL`` is ``off`` the
   contract accepts no work at all. In ``shadow`` mode, V1 ``/claim`` and
   ``/renew`` remain unconditionally disabled while legacy-owned shadow
   observations on ``/result`` remain available. ``primary`` is refused at
   construction time while V1 primary execution is contained until V2.

2. **Tenant assertion.** ``/internal/worker/*`` authenticates with a single global
   token that carries no tenant identity, so a caller-supplied ``tenant_id`` is an
   *assertion*, never an authorisation. Every repository predicate includes it,
   so a mismatch simply fails to match a row and surfaces as a stale claim.
"""

from __future__ import annotations

from typing import Any

from egp_api.config import CrawlerAgentProtocol, get_crawler_agent_protocol
from egp_shared_types.crawler_agent import AgentClaim, InboxSubmission
from egp_shared_types.enums import AgentDeliveryMode


class ProtocolDisabledError(RuntimeError):
    """The requested crawler-agent capability is disabled."""


class CrawlerAgentService:
    def __init__(
        self,
        *,
        repository: Any,
        protocol: CrawlerAgentProtocol = "off",
    ) -> None:
        self._repository = repository
        self._protocol: CrawlerAgentProtocol = get_crawler_agent_protocol(protocol)

    @property
    def protocol(self) -> CrawlerAgentProtocol:
        return self._protocol

    @property
    def claim_enabled(self) -> bool:
        """V1 agent job claiming is contained in all protocol modes until V2."""

        return False

    @property
    def renew_enabled(self) -> bool:
        """V1 agent lease renewal is contained in all protocol modes until V2."""

        return False

    @property
    def result_enabled(self) -> bool:
        """Only legacy-owned shadow observation submission is permitted in V1."""

        return self._protocol == "shadow"

    @property
    def enabled(self) -> bool:
        """Whether any V1 agent ingress endpoint currently accepts work."""

        return self.result_enabled

    def claim(self, *, agent_id: str, lease_seconds: float = 300.0) -> AgentClaim | None:
        del agent_id, lease_seconds
        raise ProtocolDisabledError(
            "crawler agent claim endpoint is disabled while V1 primary execution is contained"
        )

    def renew(
        self,
        *,
        tenant_id: str,
        job_id: str,
        claim_token: str,
        lease_seconds: float = 300.0,
    ) -> AgentClaim:
        del tenant_id, job_id, claim_token, lease_seconds
        raise ProtocolDisabledError(
            "crawler agent renew endpoint is disabled while V1 primary execution is contained"
        )

    @property
    def delivery_mode(self) -> str:
        """The delivery mode this deployment accepts, derived from the protocol.

        SERVER-side on purpose: V1 only ever permits ``shadow`` observations,
        and only when ``protocol == 'shadow'``.
        """

        if not self.result_enabled:
            raise ProtocolDisabledError("crawler agent protocol is disabled")
        return AgentDeliveryMode.SHADOW.value

    def submit_result(
        self,
        *,
        tenant_id: str,
        job_id: str,
        claim_token: str,
        idempotency_key: str,
        contract_version: str,
        envelope: dict[str, Any],
    ) -> InboxSubmission:
        if not self.result_enabled:
            raise ProtocolDisabledError("crawler agent protocol is disabled")
        return self._repository.record_result_envelope(
            tenant_id=tenant_id,
            job_id=job_id,
            claim_token=claim_token,
            idempotency_key=idempotency_key,
            contract_version=contract_version,
            envelope=envelope,
            delivery_mode=self.delivery_mode,
        )
