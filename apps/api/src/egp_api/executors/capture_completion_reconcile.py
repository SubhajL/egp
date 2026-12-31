"""Standalone fenced crash-recovery executor for pending capture-completion operations."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import logging
import socket
import time

from egp_api.bootstrap.repositories import build_repository_bundle
from egp_db.db_utils import normalize_uuid_string
from egp_db.pilot_admission import (
    PilotAdmissionDeniedError,
    resolve_discovery_admission_policy_from_env,
)
from egp_domain.capture_completion import (
    CaptureCompletionCoordinator,
    ReconcileResult,
)

logger = logging.getLogger(__name__)


def run_capture_completion_reconcile_once(
    *,
    database_url: str | None = None,
    artifact_root=None,
    limit: int = 50,
    tenant_id: str | None = None,
    claim_owner: str | None = None,
    lease_seconds: float = 60.0,
) -> ReconcileResult:
    admission_policy = resolve_discovery_admission_policy_from_env()
    effective_tenant_id = tenant_id
    if admission_policy.is_pilot_mode:
        sole_tenant = admission_policy.sole_allowed_tenant_id
        if effective_tenant_id is None:
            effective_tenant_id = sole_tenant
        else:
            try:
                normalized_tenant = normalize_uuid_string(effective_tenant_id)
            except (TypeError, ValueError) as exc:
                raise PilotAdmissionDeniedError(
                    "tenant is not allowlisted for pilot custody recovery",
                    code="pilot_tenant_not_allowlisted",
                ) from exc
            if normalized_tenant != sole_tenant:
                raise PilotAdmissionDeniedError(
                    "tenant is not allowlisted for pilot custody recovery",
                    code="pilot_tenant_not_allowlisted",
                    tenant_id=normalized_tenant,
                )
            effective_tenant_id = normalized_tenant

    bundle = build_repository_bundle(
        artifact_root=artifact_root,
        database_url=database_url,
        artifact_storage_backend=None,
        artifact_bucket=None,
        artifact_prefix=None,
        s3_client=None,
        supabase_url=None,
        supabase_service_role_key=None,
        supabase_client=None,
        auth_required=False,
        jwt_secret=None,
        jwt_issuer=None,
        jwt_audience=None,
        jwt_clock_skew_seconds=None,
        storage_credentials_secret=None,
        google_drive_oauth_config=None,
        google_drive_client=None,
        onedrive_oauth_config=None,
        onedrive_client=None,
        internal_worker_token=None,
        bootstrap_schema=False,
    )
    coordinator = CaptureCompletionCoordinator(
        document_repository=bundle.document_repository,
        capture_completion_repository=bundle.capture_completion_repository,
        project_repository=bundle.project_repository,
        audit_repository=bundle.audit_repository,
    )
    resolved_owner = claim_owner or f"reconciler:{socket.gethostname()}"
    return coordinator.reconcile_pending_operations(
        limit=limit,
        tenant_id=effective_tenant_id,
        claim_owner=resolved_owner,
        lease_seconds=lease_seconds,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reconcile pending capture-completion operations after crashes."
    )
    parser.add_argument("--once", action="store_true", help="Run one reconcile pass and exit.")
    parser.add_argument("--limit", type=int, default=50, help="Max operations per pass.")
    parser.add_argument("--tenant-id", default=None, help="Optional tenant UUID filter.")
    parser.add_argument("--lease-seconds", type=float, default=60.0, help="Claim lease seconds.")
    parser.add_argument(
        "--interval-seconds", type=float, default=15.0, help="Sleep seconds between passes."
    )
    parser.add_argument("--claim-owner", default=None, help="Explicit claim owner label.")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO)
    while True:
        result = run_capture_completion_reconcile_once(
            limit=args.limit,
            tenant_id=args.tenant_id,
            claim_owner=args.claim_owner,
            lease_seconds=args.lease_seconds,
        )
        print(json.dumps(asdict(result), sort_keys=True))
        if args.once:
            return 0
        time.sleep(max(1.0, args.interval_seconds))


if __name__ == "__main__":
    raise SystemExit(main())
