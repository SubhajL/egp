"""Shared pilot discovery-job admission policy and domain error types.

Lives inside ``egp_db`` so repositories, API services, worker entrypoints, and
operational CLIs share one fail-closed admission boundary without circular
imports from ``egp_api``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import os
from typing import Literal

from sqlalchemy import text
from sqlalchemy.engine import Connection

from egp_db.db_utils import normalize_uuid_string

PilotExposureModeLiteral = Literal["off", "shared_operator_only", "isolated_invited"]

DiscoveryAdmissionProducer = Literal[
    "profile_created",
    "profile_updated",
    "manual_recrawl",
    "scheduled_enqueue",
    "document_backfill",
    "operator_recovery",
    "operator_admission",
    "direct_repo",
]

PILOT_ALLOWED_ADMISSION_PRODUCERS: frozenset[str] = frozenset(
    {"operator_admission", "operator_recovery"}
)


class PilotAdmissionDeniedError(Exception):
    """Raised when discovery admission, claim, run, or producer execution violates pilot policy.

    Inherits directly from ``Exception`` (not ``PermissionError`` or ``ValueError``)
    so domain exception handlers do not silently swallow structured denial codes
    while active SQLAlchemy transactions roll back cleanly.
    """

    def __init__(
        self,
        detail: str,
        *,
        code: str,
        principal_id: str | None = None,
        actor_label: str | None = None,
        tenant_id: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.principal_id = principal_id
        self.actor_label = actor_label
        self.tenant_id = tenant_id


@dataclass(frozen=True, slots=True)
class DiscoveryAdmissionPolicy:
    """Immutable server-side admission policy for discovery jobs and execution."""

    pilot_exposure_mode: PilotExposureModeLiteral = "off"
    allowed_tenant_ids: frozenset[str] = frozenset()
    max_inflight_jobs: int | None = None
    forbid_agent_backend: bool = False

    @property
    def is_pilot_mode(self) -> bool:
        return self.pilot_exposure_mode != "off"

    @property
    def sole_allowed_tenant_id(self) -> str | None:
        if not self.is_pilot_mode:
            return None
        if len(self.allowed_tenant_ids) != 1:
            raise RuntimeError(
                "EGP_PILOT_ALLOWED_TENANT_IDS must contain exactly one tenant UUID "
                "when EGP_PILOT_EXPOSURE_MODE is active"
            )
        return next(iter(self.allowed_tenant_ids))


DEFAULT_OFF_ADMISSION_POLICY = DiscoveryAdmissionPolicy()


@dataclass(frozen=True, slots=True)
class DiscoveryAdmissionActor:
    """Caller-supplied producer identity and server-verifiable operator token.

    There is deliberately NO boolean ``is_operator`` flag; pilot admission
    authenticates ``operator_token`` live against ``operator_principals`` on the
    active database connection inside the serialized transaction.
    """

    producer: DiscoveryAdmissionProducer
    operator_token: str | None = field(default=None, repr=False)


def parse_pilot_exposure_mode_raw(raw_value: str | None) -> PilotExposureModeLiteral:
    """Strictly parse ``EGP_PILOT_EXPOSURE_MODE`` (default ``off``)."""

    if raw_value is None or raw_value == "":
        return "off"
    normalized = raw_value.strip().lower()
    if normalized in {"off", "shared_operator_only", "isolated_invited"}:
        return normalized  # type: ignore[return-value]
    raise RuntimeError(
        "EGP_PILOT_EXPOSURE_MODE must be one of: off, shared_operator_only, isolated_invited"
    )


def parse_pilot_allowed_tenant_ids_raw(raw_value: str | None) -> frozenset[str]:
    """Strictly parse comma-separated UUIDs from ``EGP_PILOT_ALLOWED_TENANT_IDS``."""

    if raw_value is None or not raw_value.strip():
        return frozenset()
    items = [part.strip() for part in raw_value.split(",") if part.strip()]
    normalized: list[str] = []
    for item in items:
        try:
            normalized.append(normalize_uuid_string(item))
        except (TypeError, ValueError) as exc:
            raise RuntimeError(
                "EGP_PILOT_ALLOWED_TENANT_IDS must contain valid UUIDs"
            ) from exc
    return frozenset(normalized)


def resolve_discovery_admission_policy_from_env(
    env: Mapping[str, str] | None = None,
) -> DiscoveryAdmissionPolicy:
    """Resolve the active ``DiscoveryAdmissionPolicy`` fail-closed from environment."""

    source = env if env is not None else os.environ
    mode = parse_pilot_exposure_mode_raw(source.get("EGP_PILOT_EXPOSURE_MODE"))
    allowed_ids = parse_pilot_allowed_tenant_ids_raw(
        source.get("EGP_PILOT_ALLOWED_TENANT_IDS")
    )
    if mode == "off":
        return DEFAULT_OFF_ADMISSION_POLICY
    if len(allowed_ids) != 1:
        raise RuntimeError(
            "EGP_PILOT_ALLOWED_TENANT_IDS must contain exactly one tenant UUID "
            "when EGP_PILOT_EXPOSURE_MODE is active"
        )
    return DiscoveryAdmissionPolicy(
        pilot_exposure_mode=mode,
        allowed_tenant_ids=allowed_ids,
        max_inflight_jobs=1,
        forbid_agent_backend=True,
    )


def assert_policy_not_weakened(
    current: DiscoveryAdmissionPolicy,
    candidate: DiscoveryAdmissionPolicy | None,
) -> None:
    """Reject replacing or overriding an active pilot policy with a weaker policy."""

    if not current.is_pilot_mode:
        return
    if (
        candidate is None
        or not candidate.is_pilot_mode
        or candidate.allowed_tenant_ids != current.allowed_tenant_ids
        or not candidate.forbid_agent_backend
        or (
            current.max_inflight_jobs is not None
            and (
                candidate.max_inflight_jobs is None
                or candidate.max_inflight_jobs > current.max_inflight_jobs
            )
        )
    ):
        raise RuntimeError("cannot weaken an active pilot admission policy")


def assert_read_committed_isolation(
    connection: Connection,
    *,
    operation: str = "pilot discovery admission",
) -> None:
    """Enforce READ COMMITTED on PostgreSQL so post-lock snapshots see committed writes."""

    if connection.dialect.name == "sqlite":
        return
    isolation = (
        str(connection.execute(text("SHOW transaction_isolation")).scalar_one() or "")
        .strip()
        .lower()
    )
    if isolation != "read committed":
        raise RuntimeError(
            f"{operation} requires READ COMMITTED transaction isolation "
            f"(got {isolation!r})"
        )
