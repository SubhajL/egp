#!/usr/bin/env python3
"""Provision, revoke, list, and audit distinct pilot operator principals."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import sys

from egp_api.config import get_database_url
from egp_db.repositories.operator_authority_repo import (
    ALLOWED_OPERATOR_SCOPES,
    create_operator_authority_repository,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage distinct audited, expiring, revocable pilot operator principals.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_prov = subparsers.add_parser(
        "provision", help="Provision one scoped operator token."
    )
    p_prov.add_argument("--database-url", default=None)
    p_prov.add_argument("--tenant-id", required=True)
    p_prov.add_argument("--name", required=True, help="Human-readable operator label.")
    p_prov.add_argument(
        "--scopes",
        required=True,
        help="Comma-separated scopes from: "
        + ", ".join(sorted(ALLOWED_OPERATOR_SCOPES)),
    )
    p_prov.add_argument("--ttl-hours", type=float, required=True)
    p_prov.add_argument("--issued-by", required=True)
    p_prov.add_argument("--reason", required=True)

    p_rev = subparsers.add_parser(
        "revoke", help="Immediately revoke one operator principal."
    )
    p_rev.add_argument("--database-url", default=None)
    p_rev.add_argument("--tenant-id", required=True)
    p_rev.add_argument("--operator-id", required=True)
    p_rev.add_argument("--revoked-by", required=True)
    p_rev.add_argument("--reason", required=True)

    p_list = subparsers.add_parser(
        "list", help="List operator principals for a tenant."
    )
    p_list.add_argument("--database-url", default=None)
    p_list.add_argument("--tenant-id", required=True)

    p_audit = subparsers.add_parser(
        "audit", help="List operator authority audit events."
    )
    p_audit.add_argument("--database-url", default=None)
    p_audit.add_argument("--tenant-id", required=True)
    p_audit.add_argument("--limit", type=int, default=50)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        database_url = get_database_url(args.database_url)
        repo = create_operator_authority_repository(
            database_url=database_url,
            bootstrap_schema=False,
        )
        if args.command == "provision":
            ttl_seconds = int(round(float(args.ttl_hours) * 3600))
            scopes = [
                part.strip() for part in str(args.scopes).split(",") if part.strip()
            ]
            result = repo.provision_operator(
                tenant_id=args.tenant_id,
                operator_name=args.name,
                scopes=scopes,
                ttl_seconds=ttl_seconds,
                issued_by=args.issued_by,
                issued_reason=args.reason,
            )
            payload = {
                "operator_id": result.principal.id,
                "tenant_id": result.principal.tenant_id,
                "operator_name": result.principal.operator_name,
                "token_prefix": result.principal.token_prefix,
                "scopes": list(result.principal.scopes),
                "expires_at": result.principal.expires_at,
                "operator_token": result.raw_token,
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
            return 0

        if args.command == "revoke":
            revoked = repo.revoke_operator(
                tenant_id=args.tenant_id,
                operator_id=args.operator_id,
                revoked_by=args.revoked_by,
                reason=args.reason,
            )
            print(
                json.dumps(
                    asdict(revoked), ensure_ascii=False, indent=2, sort_keys=True
                )
            )
            return 0

        if args.command == "list":
            operators = repo.list_operators(tenant_id=args.tenant_id)
            print(
                json.dumps(
                    {"operators": [asdict(op) for op in operators]},
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0

        if args.command == "audit":
            events = repo.list_audit_events(tenant_id=args.tenant_id, limit=args.limit)
            print(
                json.dumps(
                    {"events": [asdict(ev) for ev in events]},
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0
    except (KeyError, ValueError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
