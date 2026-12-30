#!/usr/bin/env python3
"""CLI wrapper for PR-2E read-only tenant-integrity inventory and audit."""

from __future__ import annotations

from egp_db.tenant_integrity_audit import main

if __name__ == "__main__":
    raise SystemExit(main())
