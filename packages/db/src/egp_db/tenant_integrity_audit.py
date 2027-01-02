"""PR-2E read-only repeatable-snapshot tenant-integrity audit and CLI.

Runs inside a single ``REPEATABLE READ READ ONLY`` transaction against PostgreSQL 15:
1. Verifies server major version (15) and transaction isolation/read-only state.
2. Checks live catalog drift bidirectionally against ``tenant_integrity_registry``.
3. Executes counts-only mismatch queries for every registered integrity edge.
4. Returns strictly counts-only output with zero row data, zero mutations, and
   env-only credential handling (never accepting ``--database-url`` in argv).
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass
import json
import os
import re
from typing import Any, Literal
from urllib.parse import unquote, urlparse

from psycopg import Cursor, IsolationLevel, connect

from egp_db.dev_postgres import (
    REQUIRED_POSTGRES_MAJOR_VERSION,
    PostgresVersionMismatchError,
)
from egp_db.tenant_integrity_registry import (
    COMPOSITE_PARENT_UNIQUE_KEYS,
    PARTIAL_UNIQUE_INDEXES,
    PHYSICAL_FOREIGN_KEYS,
    TENANT_INTEGRITY_EDGES,
    TENANT_TABLE_INVENTORY,
    EdgeClassification,
    PredicateKind,
    TableCategory,
    TargetPr,
    export_inventory_payload,
)

_PG_DELETE_ACTION_MAP: dict[str, str] = {
    "a": "NO ACTION",
    "r": "RESTRICT",
    "c": "CASCADE",
    "n": "SET NULL",
    "d": "SET DEFAULT",
}

_SQL_LITERAL_RE = re.compile(r"'((?:''|[^'])*)'")


@dataclass(frozen=True, slots=True)
class CatalogDriftReport:
    unregistered_tables: tuple[str, ...]
    missing_tables: tuple[str, ...]
    unregistered_fks: tuple[str, ...]
    missing_fks: tuple[str, ...]
    mismatched_fks: tuple[str, ...]
    missing_columns: tuple[str, ...]
    mismatched_nullability: tuple[str, ...]
    missing_composite_uniques: tuple[str, ...]
    missing_partial_uniques: tuple[str, ...]
    unexpected_global_columns: tuple[str, ...] = ()

    @property
    def is_clean(self) -> bool:
        return not any(
            (
                self.unregistered_tables,
                self.missing_tables,
                self.unregistered_fks,
                self.missing_fks,
                self.mismatched_fks,
                self.missing_columns,
                self.mismatched_nullability,
                self.missing_composite_uniques,
                self.missing_partial_uniques,
                self.unexpected_global_columns,
            )
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "is_clean": self.is_clean,
            "unregistered_tables": list(self.unregistered_tables),
            "missing_tables": list(self.missing_tables),
            "unregistered_fks": list(self.unregistered_fks),
            "missing_fks": list(self.missing_fks),
            "mismatched_fks": list(self.mismatched_fks),
            "missing_columns": list(self.missing_columns),
            "mismatched_nullability": list(self.mismatched_nullability),
            "missing_composite_uniques": list(self.missing_composite_uniques),
            "missing_partial_uniques": list(self.missing_partial_uniques),
            "unexpected_global_columns": list(self.unexpected_global_columns),
        }


@dataclass(frozen=True, slots=True)
class EdgeAuditResult:
    edge_id: str
    category: TableCategory
    predicate_kind: PredicateKind
    classification: EdgeClassification
    target_pr: TargetPr
    mismatch_count: int

    def to_public_dict(self) -> dict[str, object]:
        return {
            "edge_id": self.edge_id,
            "category": self.category,
            "predicate_kind": self.predicate_kind,
            "classification": self.classification,
            "target_pr": self.target_pr,
            "mismatch_count": self.mismatch_count,
        }


@dataclass(frozen=True, slots=True)
class TenantIntegrityAuditReport:
    status: Literal["pass", "fail"]
    postgres_server_major: int
    snapshot_isolation: str
    total_mismatches: int
    unregistered_table_count: int
    missing_table_count: int
    unregistered_fk_count: int
    missing_fk_count: int
    mismatched_fk_count: int
    catalog_drift: CatalogDriftReport
    edge_results: tuple[EdgeAuditResult, ...]

    def to_public_dict(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "status": self.status,
            "postgres_server_major": self.postgres_server_major,
            "snapshot_isolation": self.snapshot_isolation,
            "total_mismatches": self.total_mismatches,
            "unregistered_table_count": self.unregistered_table_count,
            "missing_table_count": self.missing_table_count,
            "unregistered_fk_count": self.unregistered_fk_count,
            "missing_fk_count": self.missing_fk_count,
            "mismatched_fk_count": self.mismatched_fk_count,
            "catalog_drift": self.catalog_drift.to_dict(),
            "edge_results": [result.to_public_dict() for result in self.edge_results],
        }


def extract_column_check_values(constraint_def: str, *, column_name: str) -> set[str]:
    """Extract allowed string literals for ``column_name`` from a PG CHECK expression.

    Handles both ``col = ANY (ARRAY['a'::text, 'b'::text])`` and single-literal
    ``col = 'a'::text`` forms without cross-matching other columns in compound CHECKs.
    """
    col = re.escape(column_name)
    col_token = rf'(?<![A-Za-z0-9_])(?:"{col}"|{col})(?![A-Za-z0-9_])'

    any_pattern = re.compile(
        rf"{col_token}\s*=\s*ANY\s*\(\s*ARRAY\s*\[(.*?)\]\s*\)",
        re.IGNORECASE | re.DOTALL,
    )
    values: set[str] = set()
    for match in any_pattern.finditer(constraint_def):
        for lit in _SQL_LITERAL_RE.finditer(match.group(1)):
            values.add(lit.group(1).replace("''", "'"))

    eq_pattern = re.compile(
        rf"{col_token}\s*=\s*'((?:''|[^'])*)'(?:::[A-Za-z0-9_\s\[\]]+)?",
        re.IGNORECASE,
    )
    for match in eq_pattern.finditer(constraint_def):
        values.add(match.group(1).replace("''", "'"))

    if not values:
        raise ValueError(
            f"No literal CHECK values found for column {column_name!r} in {constraint_def!r}"
        )
    return values


def check_catalog_drift(cur: Cursor[Any]) -> CatalogDriftReport:
    """Compare live ``public`` PostgreSQL catalog bidirectionally against the registry."""
    # 1. Base tables in public schema
    cur.execute(
        """
        SELECT c.relname
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind = 'r'
        ORDER BY c.relname
        """
    )
    live_tables = {str(row[0]) for row in cur.fetchall()}
    expected_tables = {entry.table_name for entry in TENANT_TABLE_INVENTORY}
    unregistered_tables = tuple(sorted(live_tables - expected_tables))
    missing_tables = tuple(sorted(expected_tables - live_tables))

    # 2. Physical foreign keys in public schema (exact column order, delete action, flags)
    cur.execute(
        """
        SELECT
            src.relname AS source_table,
            con.conname AS constraint_name,
            ARRAY(
                SELECT a.attname
                FROM unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
                JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
                ORDER BY k.ord
            ) AS source_columns,
            tgt.relname AS target_table,
            ARRAY(
                SELECT a.attname
                FROM unnest(con.confkey) WITH ORDINALITY AS k(attnum, ord)
                JOIN pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = k.attnum
                ORDER BY k.ord
            ) AS target_columns,
            con.confdeltype::text AS delete_code,
            ARRAY(
                SELECT a.attname
                FROM unnest(COALESCE(con.confdelsetcols, ARRAY[]::smallint[]))
                     WITH ORDINALITY AS d(attnum, ord)
                JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = d.attnum
                ORDER BY d.ord
            ) AS delete_set_null_columns,
            con.convalidated,
            con.condeferrable,
            con.condeferred
        FROM pg_constraint con
        JOIN pg_class src ON src.oid = con.conrelid
        JOIN pg_namespace n ON n.oid = src.relnamespace
        JOIN pg_class tgt ON tgt.oid = con.confrelid
        WHERE n.nspname = 'public' AND con.contype = 'f'
        ORDER BY src.relname, con.conname
        """
    )
    live_fks: dict[tuple[str, str], tuple[object, ...]] = {}
    for row in cur.fetchall():
        (
            src_table,
            con_name,
            src_cols,
            tgt_table,
            tgt_cols,
            del_code,
            del_set_null_cols,
            validated,
            deferrable,
            deferred,
        ) = row
        live_fks[(str(src_table), str(con_name))] = (
            tuple(str(c) for c in src_cols),
            str(tgt_table),
            tuple(str(c) for c in tgt_cols),
            _PG_DELETE_ACTION_MAP.get(str(del_code), str(del_code)),
            tuple(str(c) for c in (del_set_null_cols or ())),
            bool(validated),
            bool(deferrable),
            bool(deferred),
        )

    expected_fks = {
        (fk.source_table, fk.constraint_name): (
            fk.source_columns,
            fk.target_table,
            fk.target_columns,
            fk.delete_action,
            fk.delete_set_null_columns,
            fk.validated,
            fk.deferrable,
            fk.initially_deferred,
        )
        for fk in PHYSICAL_FOREIGN_KEYS
    }

    unregistered_fks = tuple(
        sorted(f"{tbl}.{name}" for tbl, name in (set(live_fks) - set(expected_fks)))
    )
    missing_fks = tuple(
        sorted(f"{tbl}.{name}" for tbl, name in (set(expected_fks) - set(live_fks)))
    )
    mismatched_fks_list: list[str] = []
    for key in sorted(set(live_fks) & set(expected_fks)):
        if live_fks[key] != expected_fks[key]:
            mismatched_fks_list.append(
                f"{key[0]}.{key[1]}: expected={expected_fks[key]} actual={live_fks[key]}"
            )

    # 3. Required columns & nullability
    cur.execute(
        """
        SELECT c.relname, a.attname, NOT a.attnotnull AS is_nullable
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND c.relkind = 'r'
          AND a.attnum > 0
          AND NOT a.attisdropped
        """
    )
    live_columns: dict[tuple[str, str], bool] = {
        (str(r[0]), str(r[1])): bool(r[2]) for r in cur.fetchall()
    }
    missing_columns_list: list[str] = []
    mismatched_nullability_list: list[str] = []
    unexpected_global_columns_list: list[str] = []
    live_columns_by_table: dict[str, set[str]] = {}
    for tbl_name, col_name in live_columns:
        live_columns_by_table.setdefault(tbl_name, set()).add(col_name)
    for entry in TENANT_TABLE_INVENTORY:
        if entry.table_name not in live_tables:
            continue
        checked_cols: dict[str, bool] = {
            spec.column_name: spec.nullable for spec in entry.required_columns
        }
        if entry.tenant_column is not None and entry.tenant_column_nullable is not None:
            checked_cols[entry.tenant_column] = entry.tenant_column_nullable
        for pk_col in entry.primary_key:
            checked_cols.setdefault(pk_col, False)

        for col_name, expected_nullable in sorted(checked_cols.items()):
            col_key = (entry.table_name, col_name)
            if col_key not in live_columns:
                missing_columns_list.append(f"{entry.table_name}.{col_name}")
            elif live_columns[col_key] != expected_nullable:
                mismatched_nullability_list.append(
                    f"{entry.table_name}.{col_name}: "
                    f"expected_nullable={expected_nullable} actual_nullable={live_columns[col_key]}"
                )
        if entry.exact_allowed_columns is not None:
            allowed_set = set(entry.exact_allowed_columns)
            actual_cols = live_columns_by_table.get(entry.table_name, set())
            for extra_col in sorted(actual_cols - allowed_set):
                unexpected_global_columns_list.append(f"{entry.table_name}.{extra_col}")

    # 4. Composite parent UNIQUE constraints
    cur.execute(
        """
        SELECT
            t.relname AS table_name,
            con.conname AS constraint_name,
            ARRAY(
                SELECT a.attname
                FROM unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
                JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
                ORDER BY k.ord
            ) AS cols
        FROM pg_constraint con
        JOIN pg_class t ON t.oid = con.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public' AND con.contype = 'u'
        """
    )
    live_uniques: dict[tuple[str, str], tuple[str, ...]] = {
        (str(r[0]), str(r[1])): tuple(str(c) for c in r[2]) for r in cur.fetchall()
    }
    missing_composite_uniques_list: list[str] = []
    for spec in COMPOSITE_PARENT_UNIQUE_KEYS:
        key = (spec.table_name, spec.constraint_name)
        if live_uniques.get(key) != spec.columns:
            missing_composite_uniques_list.append(
                f"{spec.table_name}.{spec.constraint_name}"
            )

    # 5. Partial unique indexes
    cur.execute(
        """
        SELECT
            t.relname AS table_name,
            idx_cls.relname AS index_name,
            ARRAY(
                SELECT a.attname
                FROM unnest(ix.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
                JOIN pg_attribute a
                    ON a.attrelid = t.oid
                   AND a.attnum = k.attnum
                   AND a.attnum > 0
                   AND NOT a.attisdropped
                WHERE k.ord <= ix.indnkeyatts
                ORDER BY k.ord
            ) AS cols,
            pg_get_expr(ix.indpred, ix.indrelid, true) AS predicate
        FROM pg_index ix
        JOIN pg_class t ON t.oid = ix.indrelid
        JOIN pg_class idx_cls ON idx_cls.oid = ix.indexrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND ix.indisunique
          AND ix.indisvalid
          AND ix.indisready
          AND ix.indislive
          AND ix.indpred IS NOT NULL
          AND ix.indnkeyatts = ix.indnatts
          AND NOT (0 = ANY(ix.indkey::int2[]))
        """
    )
    live_partial_uniques: dict[tuple[str, str], tuple[tuple[str, ...], str]] = {
        (str(r[0]), str(r[1])): (tuple(str(c) for c in r[2]), str(r[3]))
        for r in cur.fetchall()
    }
    missing_partial_uniques_list: list[str] = []
    for spec in PARTIAL_UNIQUE_INDEXES:
        key = (spec.table_name, spec.index_name)
        live_entry = live_partial_uniques.get(key)
        if live_entry is None:
            missing_partial_uniques_list.append(f"{spec.table_name}.{spec.index_name}")
            continue
        live_cols, live_predicate = live_entry
        if live_cols != spec.columns or (
            spec.predicate is not None and live_predicate != spec.predicate
        ):
            missing_partial_uniques_list.append(f"{spec.table_name}.{spec.index_name}")

    return CatalogDriftReport(
        unregistered_tables=unregistered_tables,
        missing_tables=missing_tables,
        unregistered_fks=unregistered_fks,
        missing_fks=missing_fks,
        mismatched_fks=tuple(mismatched_fks_list),
        missing_columns=tuple(sorted(missing_columns_list)),
        mismatched_nullability=tuple(sorted(mismatched_nullability_list)),
        missing_composite_uniques=tuple(sorted(missing_composite_uniques_list)),
        missing_partial_uniques=tuple(sorted(missing_partial_uniques_list)),
        unexpected_global_columns=tuple(sorted(unexpected_global_columns_list)),
    )


def _normalize_psycopg_url(database_url: str) -> str:
    if database_url.startswith("postgresql+psycopg://"):
        return "postgresql://" + database_url.removeprefix("postgresql+psycopg://")
    return database_url


def audit_tenant_integrity(
    *,
    database_url: str,
    _before_edge_queries_hook: Callable[[], None] | None = None,
) -> TenantIntegrityAuditReport:
    """Execute the read-only repeatable-snapshot tenant-integrity audit on PostgreSQL 15."""
    with connect(_normalize_psycopg_url(database_url), autocommit=False) as conn:
        conn.isolation_level = IsolationLevel.REPEATABLE_READ
        conn.read_only = True
        try:
            with conn.cursor() as cur:
                # Start the repeatable-read transaction snapshot immediately and verify guarantees
                cur.execute("SELECT 1")
                cur.fetchone()

                cur.execute("SHOW transaction_isolation")
                iso_row = cur.fetchone()
                isolation = str(iso_row[0]).strip().lower() if iso_row else ""
                if isolation != "repeatable read":
                    raise RuntimeError(
                        f"Expected repeatable read transaction isolation, got {isolation!r}"
                    )

                cur.execute("SHOW transaction_read_only")
                ro_row = cur.fetchone()
                read_only = str(ro_row[0]).strip().lower() if ro_row else ""
                if read_only != "on":
                    raise RuntimeError(
                        f"Expected read-only transaction, got transaction_read_only={read_only!r}"
                    )

                cur.execute("SHOW server_version_num")
                ver_row = cur.fetchone()
                raw_ver = str(ver_row[0]).strip() if ver_row else ""
                if not raw_ver.isdigit():
                    raise PostgresVersionMismatchError(
                        f"Unexpected server_version_num from PostgreSQL server: {raw_ver!r}"
                    )
                server_major = int(raw_ver) // 10_000
                if server_major != REQUIRED_POSTGRES_MAJOR_VERSION:
                    raise PostgresVersionMismatchError(
                        f"Running PostgreSQL server reports major version {server_major} "
                        f"(server_version_num={raw_ver}); required PostgreSQL "
                        f"{REQUIRED_POSTGRES_MAJOR_VERSION}."
                    )

                drift = check_catalog_drift(cur)

                if _before_edge_queries_hook is not None:
                    _before_edge_queries_hook()

                edge_results: list[EdgeAuditResult] = []
                total_mismatches = 0
                if not drift.missing_tables and not drift.missing_columns:
                    for edge in TENANT_INTEGRITY_EDGES:
                        cur.execute(edge.count_sql)
                        count_row = cur.fetchone()
                        mismatch_count = int(count_row[0]) if count_row else 0
                        total_mismatches += mismatch_count
                        edge_results.append(
                            EdgeAuditResult(
                                edge_id=edge.edge_id,
                                category=edge.category,
                                predicate_kind=edge.predicate_kind,
                                classification=edge.classification,
                                target_pr=edge.target_pr,
                                mismatch_count=mismatch_count,
                            )
                        )
        finally:
            conn.rollback()

    status: Literal["pass", "fail"] = (
        "pass" if (drift.is_clean and total_mismatches == 0) else "fail"
    )
    return TenantIntegrityAuditReport(
        status=status,
        postgres_server_major=server_major,
        snapshot_isolation="repeatable_read_read_only",
        total_mismatches=total_mismatches,
        unregistered_table_count=len(drift.unregistered_tables),
        missing_table_count=len(drift.missing_tables),
        unregistered_fk_count=len(drift.unregistered_fks),
        missing_fk_count=len(drift.missing_fks),
        mismatched_fk_count=len(drift.mismatched_fks),
        catalog_drift=drift,
        edge_results=tuple(edge_results),
    )


def _sanitize_error_message(message: str, database_url: str) -> str:
    sanitized = message
    if database_url:
        sanitized = sanitized.replace(database_url, "<redacted-database-url>")
        try:
            parsed = urlparse(database_url)
            if parsed.password:
                sanitized = sanitized.replace(parsed.password, "<redacted>")
                decoded_password = unquote(parsed.password)
                if decoded_password and decoded_password != parsed.password:
                    sanitized = sanitized.replace(decoded_password, "<redacted>")
        except ValueError:
            pass
    sanitized = re.sub(r"://[^/\s@]+@", "://<redacted>@", sanitized)
    sanitized = re.sub(
        r"(?i)(\bpassword\s*=\s*)(?:'(?:\\'|[^'])*'|[^\s]+)",
        r"\1<redacted>",
        sanitized,
    )
    return sanitized


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="egp_db.tenant_integrity_audit",
        description=(
            "Read-only repeatable-snapshot PostgreSQL 15 tenant-integrity audit. "
            "Reads DATABASE_URL from the environment only (never via CLI flags)."
        ),
    )
    parser.add_argument(
        "--inventory",
        action="store_true",
        help="Emit the declarative PR-2E tenant-integrity inventory as JSON without connecting to a DB.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.inventory:
        print(json.dumps(export_inventory_payload(), indent=2, sort_keys=True))
        return 0

    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        print(
            json.dumps(
                {
                    "status": "error",
                    "error_type": "ConfigurationError",
                    "message": "DATABASE_URL environment variable is required",
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 1

    try:
        report = audit_tenant_integrity(database_url=database_url)
    except Exception as exc:
        print(
            json.dumps(
                {
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "message": _sanitize_error_message(str(exc), database_url),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 1

    print(json.dumps(report.to_public_dict(), indent=2, sort_keys=True))
    return 0 if report.status == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
