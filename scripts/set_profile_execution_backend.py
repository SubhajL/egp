#!/usr/bin/env python3
"""Roll back a crawl profile from the agent backend to the legacy crawler.

V1 crawler-agent primary execution is contained until V2: promoting any profile
to ``execution_backend='agent'`` is refused unconditionally (both CLI and Python
helper) before touching the database. Rollback to ``legacy`` remains available
independently of ``EGP_CRAWLER_AGENT_PROTOCOL``.

**A rollback is not self-reversing without ``--reroute-pending``.**
``discovery_jobs.execution_backend`` is stamped per job at insert and is
immutable afterwards, and in-flight dedupe is backend-agnostic. Setting a
profile back to ``legacy`` does NOT rescue jobs already queued as ``agent``:
they stay agent-owned and block creation of a replacement legacy job for the
same ``(profile, keyword)``.

Note: ``--reroute-pending`` rewrites only unclaimed pending jobs
(``claim_token IS NULL``). Claimed or stranded in-flight jobs retain their
previous backend and may require separate recovery.

Examples::

    # preview rollback
    python scripts/set_profile_execution_backend.py \\
        --tenant-id <uuid> --profile-id <uuid> --backend legacy \\
        --reroute-pending --dry-run

    # roll back to legacy, including unclaimed work already queued
    python scripts/set_profile_execution_backend.py \\
        --tenant-id <uuid> --profile-id <uuid> --backend legacy \\
        --reroute-pending --confirm
"""

from __future__ import annotations

import argparse
import json
import sys

from sqlalchemy import and_, select, update

from egp_db.connection import create_shared_engine
from egp_db.db_utils import normalize_uuid_string
from egp_db.pilot_admission import (
    PilotAdmissionDeniedError,
    resolve_discovery_admission_policy_from_env,
)
from egp_db.repositories.discovery_job_repo import DISCOVERY_JOBS_TABLE
from egp_db.repositories.profile_repo import CRAWL_PROFILES_TABLE
from egp_shared_types.enums import (
    IN_FLIGHT_DISCOVERY_JOB_STATUS_VALUES,
    DiscoveryJobStatus,
    ExecutionBackend,
)


def set_profile_execution_backend(
    *,
    database_url: str,
    tenant_id: str,
    profile_id: str,
    backend: str,
    dry_run: bool = False,
    reroute_pending: bool = False,
) -> dict[str, object]:
    """Flip one profile's backend, optionally rerouting its queued jobs.

    Returns a summary dict. Raises ``ValueError`` for an unknown backend or a
    profile that does not exist for this tenant — never a silent no-op, because a
    typo'd id during a rollback would otherwise look like success.
    """

    target = ExecutionBackend(backend)
    if target is ExecutionBackend.AGENT:
        raise ValueError(
            "promoting profiles to execution_backend='agent' is disabled until "
            "the V2 promotion policy exists; rollback to 'legacy' remains available"
        )
    if resolve_discovery_admission_policy_from_env().is_pilot_mode:
        raise PilotAdmissionDeniedError(
            "profile execution backend rerouting is disabled in pilot mode",
            code="pilot_producer_disabled",
        )
    normalized_tenant_id = normalize_uuid_string(tenant_id)
    normalized_profile_id = normalize_uuid_string(profile_id)

    engine = create_shared_engine(database_url)
    with engine.begin() as connection:
        previous = (
            connection.execute(
                select(CRAWL_PROFILES_TABLE.c.execution_backend).where(
                    and_(
                        CRAWL_PROFILES_TABLE.c.tenant_id == normalized_tenant_id,
                        CRAWL_PROFILES_TABLE.c.id == normalized_profile_id,
                    )
                )
            )
            .scalars()
            .first()
        )
        if previous is None:
            raise ValueError(
                f"profile {profile_id} does not exist for tenant {tenant_id}"
            )

        # Only jobs that have not been executed can be rerouted. A job already
        # claimed, or whose result is awaiting application, is mid-flight and
        # rewriting its backend would strand its claimant.
        reroutable = and_(
            DISCOVERY_JOBS_TABLE.c.tenant_id == normalized_tenant_id,
            DISCOVERY_JOBS_TABLE.c.profile_id == normalized_profile_id,
            DISCOVERY_JOBS_TABLE.c.job_status == DiscoveryJobStatus.PENDING.value,
            DISCOVERY_JOBS_TABLE.c.execution_backend != target.value,
            DISCOVERY_JOBS_TABLE.c.claim_token.is_(None),
        )
        pending_count = len(
            connection.execute(
                select(DISCOVERY_JOBS_TABLE.c.id).where(reroutable)
            ).all()
        )
        # Mid-flight rows that cannot be rerouted, reported so the operator is not
        # surprised by a keyword that stays quiet after a rollback.
        stranded_count = len(
            connection.execute(
                select(DISCOVERY_JOBS_TABLE.c.id).where(
                    and_(
                        DISCOVERY_JOBS_TABLE.c.tenant_id == normalized_tenant_id,
                        DISCOVERY_JOBS_TABLE.c.profile_id == normalized_profile_id,
                        DISCOVERY_JOBS_TABLE.c.execution_backend != target.value,
                        DISCOVERY_JOBS_TABLE.c.job_status.in_(
                            IN_FLIGHT_DISCOVERY_JOB_STATUS_VALUES
                        ),
                        DISCOVERY_JOBS_TABLE.c.claim_token.is_not(None),
                    )
                )
            ).all()
        )

        rerouted = 0
        if not dry_run:
            connection.execute(
                update(CRAWL_PROFILES_TABLE)
                .where(
                    and_(
                        CRAWL_PROFILES_TABLE.c.tenant_id == normalized_tenant_id,
                        CRAWL_PROFILES_TABLE.c.id == normalized_profile_id,
                    )
                )
                .values(execution_backend=target.value)
            )
            if reroute_pending:
                rerouted = connection.execute(
                    update(DISCOVERY_JOBS_TABLE)
                    .where(reroutable)
                    .values(execution_backend=target.value)
                ).rowcount

    return {
        "tenant_id": normalized_tenant_id,
        "profile_id": normalized_profile_id,
        "previous": str(previous),
        "current": str(previous) if dry_run else target.value,
        "changed": (not dry_run) and str(previous) != target.value,
        "dry_run": dry_run,
        "reroutable_pending_jobs": pending_count,
        "rerouted_pending_jobs": rerouted,
        "stranded_inflight_jobs": stranded_count,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--profile-id", required=True)
    parser.add_argument(
        "--backend", required=True, choices=[b.value for b in ExecutionBackend]
    )
    parser.add_argument(
        "--reroute-pending",
        action="store_true",
        help=(
            "Also rewrite this profile's UNCLAIMED pending jobs to the target "
            "backend. Required for a working rollback: per-job backend is "
            "immutable and the backend-agnostic dedupe blocks replacements."
        ),
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Required for any write. Routing a profile changes who crawls it.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.backend == ExecutionBackend.AGENT.value:
        print(
            "promoting profiles to execution_backend='agent' is disabled until "
            "the V2 promotion policy exists; rollback to 'legacy' remains available",
            file=sys.stderr,
        )
        return 2
    if not args.dry_run and not args.confirm:
        print(
            "refusing to change routing without --confirm (use --dry-run to preview)",
            file=sys.stderr,
        )
        return 2
    try:
        summary = set_profile_execution_backend(
            database_url=args.database_url,
            tenant_id=args.tenant_id,
            profile_id=args.profile_id,
            backend=args.backend,
            dry_run=args.dry_run,
            reroute_pending=args.reroute_pending,
        )
    except PilotAdmissionDeniedError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    if summary["stranded_inflight_jobs"]:
        print(
            f"WARNING: {summary['stranded_inflight_jobs']} claimed/in-flight job(s) "
            "keep the previous backend and cannot be rerouted; wait for their "
            "leases to resolve before expecting this profile to be fully switched.",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
