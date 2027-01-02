"""PR-2E: Read-only tenant-integrity inventory, catalog/enum drift, and counts-only audit."""

from __future__ import annotations

from collections.abc import Iterator
from enum import StrEnum
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from uuid import uuid4

from psycopg import connect
from psycopg.errors import ForeignKeyViolation
import pytest

from egp_db.dev_postgres import TempPostgresCluster, require_postgres_target
from egp_db.migration_runner import apply_migrations
from egp_db.tenant_integrity_audit import (
    _sanitize_error_message,
    audit_tenant_integrity,
    check_catalog_drift,
    extract_column_check_values,
)
from egp_db.tenant_integrity_registry import (
    ENUM_VOCABULARY_INVENTORY,
    PARTIAL_UNIQUE_INDEXES,
    PHYSICAL_FOREIGN_KEYS,
    PRODUCER_COMPATIBILITY_FINDINGS,
    REQUIRED_CATEGORIES,
    TENANT_TABLE_INVENTORY,
    export_inventory_payload,
)
from egp_shared_types import enums as shared_enums


REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = REPO_ROOT / "packages/db/src/migrations"


@pytest.fixture(scope="module")
def pg15_cluster() -> Iterator[TempPostgresCluster]:
    if require_postgres_target() is None:
        pytest.skip("PostgreSQL 15 binaries not available for optional local run")
    with TempPostgresCluster() as cluster:
        yield cluster


@pytest.fixture
def migrated_db_url(pg15_cluster: TempPostgresCluster) -> Iterator[str]:
    db_name = f"tenant_audit_{uuid4().hex[:12]}"
    pg15_cluster.create_database(db_name)
    url = pg15_cluster.database_url(db_name)
    apply_migrations(database_url=url, migrations_dir=MIGRATIONS_DIR)
    try:
        yield url
    finally:
        pg15_cluster.drop_database(db_name)


def _seed_two_tenants_baseline(database_url: str) -> dict[str, str]:
    """Seed two isolated tenants A & B with valid rows across all 9 schema categories."""
    ids: dict[str, str] = {}
    with connect(database_url) as conn, conn.cursor() as cur:
        for label in ("a", "b"):
            t_id = str(uuid4())
            u_id = str(uuid4())
            prof_id = str(uuid4())
            req_id = str(uuid4())
            job_id = str(uuid4())
            run_id = str(uuid4())
            task_id = str(uuid4())
            proj_id = str(uuid4())
            doc1_id = str(uuid4())
            doc2_id = str(uuid4())
            diff_id = str(uuid4())
            rev_id = str(uuid4())
            op_id = str(uuid4())
            notif_id = str(uuid4())
            wh_sub_id = str(uuid4())
            bill_rec_id = str(uuid4())
            bill_pay_id = str(uuid4())
            bill_sub_id = str(uuid4())
            bill_req_id = str(uuid4())
            ids.update(
                {
                    f"tenant_{label}": t_id,
                    f"user_{label}": u_id,
                    f"profile_{label}": prof_id,
                    f"recrawl_req_{label}": req_id,
                    f"job_{label}": job_id,
                    f"run_{label}": run_id,
                    f"task_{label}": task_id,
                    f"project_{label}": proj_id,
                    f"doc1_{label}": doc1_id,
                    f"doc2_{label}": doc2_id,
                    f"diff_{label}": diff_id,
                    f"review_{label}": rev_id,
                    f"op_{label}": op_id,
                    f"notif_{label}": notif_id,
                    f"wh_sub_{label}": wh_sub_id,
                    f"bill_rec_{label}": bill_rec_id,
                    f"bill_pay_{label}": bill_pay_id,
                    f"bill_sub_{label}": bill_sub_id,
                    f"bill_req_{label}": bill_req_id,
                }
            )
            cur.execute(
                "INSERT INTO tenants (id, name, slug, plan_code) VALUES (%s, %s, %s, 'pro')",
                (t_id, f"Tenant {label.upper()}", f"tenant-{label}-{t_id[:8]}"),
            )
            cur.execute(
                "INSERT INTO users (id, tenant_id, email, full_name, role, status) "
                "VALUES (%s, %s, %s, %s, 'owner', 'active')",
                (u_id, t_id, f"owner-{label}-{u_id[:8]}@example.com", f"Owner {label}"),
            )
            cur.execute(
                "INSERT INTO user_sessions (tenant_id, user_id, session_token_hash, expires_at) "
                "VALUES (%s, %s, %s, NOW() + INTERVAL '1 hour')",
                (t_id, u_id, f"sess-{uuid4().hex}"),
            )
            cur.execute(
                "INSERT INTO account_action_tokens "
                "(tenant_id, user_id, purpose, token_hash, expires_at) "
                "VALUES (%s, %s, 'invite', %s, NOW() + INTERVAL '1 hour')",
                (t_id, u_id, f"tok-{uuid4().hex}"),
            )
            cur.execute(
                "INSERT INTO crawl_profiles (id, tenant_id, name, profile_type) "
                "VALUES (%s, %s, %s, 'tor')",
                (prof_id, t_id, f"Profile {label}"),
            )
            cur.execute(
                "INSERT INTO crawl_profile_keywords (profile_id, keyword, position) "
                "VALUES (%s, 'solar', 0)",
                (prof_id,),
            )
            cur.execute(
                "INSERT INTO recrawl_requests (id, tenant_id, requested_keyword_count, source) "
                "VALUES (%s, %s, 1, 'manual')",
                (req_id, t_id),
            )
            cur.execute(
                "INSERT INTO discovery_jobs "
                "(id, tenant_id, profile_id, profile_type, keyword, next_attempt_at, recrawl_request_id) "
                "VALUES (%s, %s, %s, 'tor', 'solar', NOW(), %s)",
                (job_id, t_id, prof_id, req_id),
            )
            cur.execute(
                "INSERT INTO crawl_runs "
                "(id, tenant_id, profile_id, trigger_type, status, discovery_job_id, recrawl_request_id) "
                "VALUES (%s, %s, %s, 'manual', 'succeeded', %s, %s)",
                (run_id, t_id, prof_id, job_id, req_id),
            )
            cur.execute(
                "INSERT INTO projects "
                "(id, tenant_id, canonical_project_id, project_name, project_state, last_run_id) "
                "VALUES (%s, %s, %s, %s, 'discovered', %s)",
                (
                    proj_id,
                    t_id,
                    f"canon-{label}-{proj_id[:8]}",
                    f"Project {label}",
                    run_id,
                ),
            )
            # Valid discovery crawl_task with NULL project_id (discover.py creates task pre-project)
            cur.execute(
                "INSERT INTO crawl_tasks (id, run_id, task_type, project_id, status) "
                "VALUES (%s, %s, 'discover', NULL, 'succeeded')",
                (task_id, run_id),
            )
            cur.execute(
                "INSERT INTO project_aliases (project_id, alias_type, alias_value) "
                "VALUES (%s, 'search_name', %s)",
                (proj_id, f"alias-{label}"),
            )
            cur.execute(
                "INSERT INTO project_status_events (project_id, observed_status_text, run_id) "
                "VALUES (%s, 'open', %s)",
                (proj_id, run_id),
            )
            cur.execute(
                "INSERT INTO documents "
                "(id, tenant_id, project_id, document_type, document_phase, file_name, sha256, storage_key) "
                "VALUES (%s, %s, %s, 'tor', 'public_hearing', 'v1.pdf', %s, %s)",
                (doc1_id, t_id, proj_id, f"sha1-{label}", f"key1-{label}"),
            )
            cur.execute(
                "INSERT INTO documents "
                "(id, tenant_id, project_id, document_type, document_phase, file_name, sha256, "
                "storage_key, supersedes_document_id) "
                "VALUES (%s, %s, %s, 'tor', 'final', 'v2.pdf', %s, %s, %s)",
                (doc2_id, t_id, proj_id, f"sha2-{label}", f"key2-{label}", doc1_id),
            )
            cur.execute(
                "INSERT INTO document_diffs "
                "(id, tenant_id, project_id, old_document_id, new_document_id, diff_type) "
                "VALUES (%s, %s, %s, %s, %s, 'changed')",
                (diff_id, t_id, proj_id, doc1_id, doc2_id),
            )
            cur.execute(
                "INSERT INTO document_diff_reviews "
                "(id, tenant_id, project_id, document_diff_id, status) "
                "VALUES (%s, %s, %s, %s, 'pending')",
                (rev_id, t_id, proj_id, diff_id),
            )
            cur.execute(
                "INSERT INTO document_review_events "
                "(tenant_id, project_id, review_id, document_diff_id, event_type, actor_subject) "
                "VALUES (%s, %s, %s, %s, 'created', 'opaque-external-actor:review')",
                (t_id, proj_id, rev_id, diff_id),
            )
            cur.execute(
                "INSERT INTO capture_completion_operations "
                "(id, tenant_id, project_id, operation_key, manifest_json, manifest_sha256, run_id, task_id) "
                "VALUES (%s, %s, %s, %s, '{}'::jsonb, %s, %s, %s)",
                (op_id, t_id, proj_id, f"op-{label}", f"msha-{label}", run_id, task_id),
            )
            cur.execute(
                "INSERT INTO capture_completion_bindings "
                "(tenant_id, project_id, operation_id, obligation_key, target_key, target_status, "
                "document_id, bound_sha256, binding_status, storage_recorded_at) "
                "VALUES (%s, %s, %s, 'ob-1', 'tgt-1', 'absent', %s, %s, 'stored', NOW())",
                (t_id, proj_id, op_id, doc2_id, f"sha2-{label}"),
            )
            cur.execute(
                "INSERT INTO document_capture_attempts "
                "(tenant_id, project_id, run_id, status, operation_id) "
                "VALUES (%s, %s, %s, 'succeeded', %s)",
                (t_id, proj_id, run_id, op_id),
            )
            cur.execute(
                "INSERT INTO notifications (id, tenant_id, project_id, notification_type, channel) "
                "VALUES (%s, %s, %s, 'new_project', 'in_app')",
                (notif_id, t_id, proj_id),
            )
            cur.execute(
                "INSERT INTO notification_preferences "
                "(tenant_id, user_id, notification_type, channel) "
                "VALUES (%s, %s, 'new_project', 'email')",
                (t_id, u_id),
            )
            cur.execute(
                "INSERT INTO webhook_subscriptions (id, tenant_id, name, url, signing_secret) "
                "VALUES (%s, %s, 'hook', 'https://example.com/hook', 'secret')",
                (wh_sub_id, t_id),
            )
            cur.execute(
                "INSERT INTO webhook_deliveries "
                "(tenant_id, webhook_subscription_id, notification_id, event_id, notification_type, "
                "project_id, payload) "
                "VALUES (%s, %s, %s, %s, 'new_project', %s, '{}'::jsonb)",
                (t_id, wh_sub_id, notif_id, f"ev-{label}", proj_id),
            )
            cur.execute(
                "INSERT INTO audit_log_events "
                "(tenant_id, source, entity_type, entity_id, project_id, document_id, "
                "actor_subject, event_type, summary) "
                "VALUES (%s, 'document', 'document', %s, %s, %s, 'opaque-jwt-sub-not-in-users', "
                "'created', 'doc stored')",
                (t_id, doc1_id, proj_id, doc1_id),
            )
            cur.execute(
                "INSERT INTO exports (tenant_id, requested_by, export_type) "
                "VALUES (%s, %s, 'xlsx')",
                (t_id, u_id),
            )
            cur.execute(
                "INSERT INTO billing_records "
                "(id, tenant_id, record_number, plan_code, status, billing_period_start, "
                "billing_period_end, amount_due) "
                "VALUES (%s, %s, %s, 'pro', 'paid', '2026-01-01', '2026-01-31', 1500.00)",
                (bill_rec_id, t_id, f"INV-{label.upper()}-1"),
            )
            cur.execute(
                "INSERT INTO billing_payments "
                "(id, tenant_id, billing_record_id, payment_method, payment_status, amount, "
                "received_at, recorded_by, reconciled_by) "
                "VALUES (%s, %s, %s, 'bank_transfer', 'reconciled', 1500.00, NOW(), "
                "'opaque-operator:rec', 'opaque-operator:fin')",
                (bill_pay_id, t_id, bill_rec_id),
            )
            cur.execute(
                "INSERT INTO billing_events "
                "(tenant_id, billing_record_id, payment_id, event_type, actor_subject) "
                "VALUES (%s, %s, %s, 'payment_reconciled', 'opaque-billing-actor')",
                (t_id, bill_rec_id, bill_pay_id),
            )
            cur.execute(
                "INSERT INTO billing_subscriptions "
                "(id, tenant_id, billing_record_id, plan_code, status, billing_period_start, "
                "billing_period_end, activated_by_payment_id) "
                "VALUES (%s, %s, %s, 'pro', 'active', '2026-01-01', '2026-01-31', %s)",
                (bill_sub_id, t_id, bill_rec_id, bill_pay_id),
            )
            cur.execute(
                "INSERT INTO billing_payment_requests "
                "(id, tenant_id, billing_record_id, provider, payment_method, status, "
                "provider_reference, payment_url, qr_payload, qr_svg, amount) "
                "VALUES (%s, %s, %s, 'promptpay_manual', 'promptpay_qr', 'settled', "
                "%s, 'https://pay.example/1', 'qr', '<svg/>', 1500.00)",
                (bill_req_id, t_id, bill_rec_id, f"ref-{label}-{bill_req_id[:8]}"),
            )
            cur.execute(
                "INSERT INTO billing_provider_events "
                "(tenant_id, payment_request_id, provider, provider_event_id, event_type, payload_json) "
                "VALUES (%s, %s, 'promptpay_manual', %s, 'settled', '{}')",
                (t_id, bill_req_id, f"pevt-{label}-{uuid4().hex[:8]}"),
            )
            cur.execute("INSERT INTO tenant_settings (tenant_id) VALUES (%s)", (t_id,))
            cur.execute(
                "INSERT INTO tenant_entitlements (tenant_id) VALUES (%s)", (t_id,)
            )
            cur.execute(
                "INSERT INTO tenant_storage_settings (tenant_id) VALUES (%s)", (t_id,)
            )
            cur.execute(
                "INSERT INTO tenant_storage_configs (tenant_id) VALUES (%s)", (t_id,)
            )
            cur.execute(
                "INSERT INTO tenant_storage_credentials (tenant_id, provider, encrypted_payload) "
                "VALUES (%s, 'google_drive', 'enc')",
                (t_id,),
            )
            # Matched LINE slip with external verified_by_user_id UUID NOT in users (valid per 025)
            cur.execute(
                "INSERT INTO payment_slips "
                "(tenant_id, billing_record_id, payment_request_id, line_user_id, line_message_id, "
                "verification_status, verified_by_user_id) "
                "VALUES (%s, %s, %s, %s, %s, 'verified', %s)",
                (
                    t_id,
                    bill_rec_id,
                    bill_req_id,
                    f"U-{label}",
                    f"msg-matched-{label}",
                    str(uuid4()),
                ),
            )
            cur.execute(
                "INSERT INTO line_payment_contexts "
                "(line_user_id, reference_code, tenant_id, billing_record_id, source_message_id) "
                "VALUES (%s, %s, %s, %s, %s)",
                (
                    f"U-{label}",
                    f"REF-{label}",
                    t_id,
                    bill_rec_id,
                    f"ctx-matched-{label}",
                ),
            )

        # Valid unmatched pre-tenant LINE intake rows & global operational rows
        cur.execute(
            "INSERT INTO payment_slips (tenant_id, line_user_id, line_message_id, verification_status) "
            "VALUES (NULL, 'U-unmatched', 'msg-unmatched-pending', 'pending'), "
            "(NULL, 'U-unmatched-2', 'msg-unmatched-rejected', 'rejected')"
        )
        cur.execute(
            "INSERT INTO line_payment_contexts "
            "(line_user_id, reference_code, tenant_id, billing_record_id, source_message_id) "
            "VALUES ('U-unmatched', 'REF-NEW', NULL, NULL, 'ctx-unmatched')"
        )
        cur.execute(
            "INSERT INTO line_admin_subscribers (line_user_id, tenant_id, display_name) "
            "VALUES ('U-global-admin', NULL, 'Global Operator')"
        )
        cur.execute(
            "INSERT INTO crawler_runtime_heartbeats "
            "(agent_id, runtime_mode, watcher_status, database_status, profile_status, "
            "circuit_state, reported_at, updated_at) "
            "VALUES ('agent-1', 'external', 'running', 'connected', 'ready', 'closed', NOW(), NOW())"
        )
        cur.execute(
            "INSERT INTO crawler_agent_inbox_heartbeats "
            "(processor_id, status, backlog_depth, last_outcome, reported_at, updated_at) "
            "VALUES ('proc-1', 'running', 0, 'idle', NOW(), NOW())"
        )
        cur.execute(
            "INSERT INTO webhook_executor_heartbeats "
            "(processor_id, status, backlog_depth, last_outcome, reported_at, updated_at) "
            "VALUES ('webhook-1', 'running', 0, 'idle', NOW(), NOW())"
        )
        conn.commit()
    return ids


def _snapshot_table_rows(
    database_url: str, table_names: tuple[str, ...]
) -> dict[str, list[tuple]]:
    snapshot: dict[str, list[tuple]] = {}
    with connect(database_url) as conn, conn.cursor() as cur:
        for table in table_names:
            cur.execute(f"SELECT * FROM public.{table} ORDER BY 1")
            snapshot[table] = [tuple(row) for row in cur.fetchall()]
    return snapshot


def test_registry_covers_all_required_categories_and_exports_clean_inventory() -> None:
    payload = export_inventory_payload()
    assert payload["schema_version"] == 1
    assert len(TENANT_TABLE_INVENTORY) == 48
    assert len(PHYSICAL_FOREIGN_KEYS) == 91
    assert len(PARTIAL_UNIQUE_INDEXES) == 4

    present_categories = {entry.category for entry in TENANT_TABLE_INVENTORY}
    assert present_categories == set(REQUIRED_CATEGORIES)

    # Producer compatibility finding for migration 009 vs storage_settings_service must be documented
    assert any(
        "tenant_storage_settings" in finding.summary
        and "audit_log_events" in finding.table_name
        for finding in PRODUCER_COMPATIBILITY_FINDINGS
    )


def test_catalog_drift_detects_unscoped_set_null_fk_on_composite_tenant_edge(
    migrated_db_url: str,
) -> None:
    """PR-1G-2 / P1-12: replacing ON DELETE SET NULL (col) with unrestricted SET NULL is caught."""
    with connect(migrated_db_url) as conn, conn.cursor() as cur:
        cur.execute(
            "ALTER TABLE operator_authority_audit_events "
            "DROP CONSTRAINT operator_authority_audit_principal_fk"
        )
        cur.execute(
            "ALTER TABLE operator_authority_audit_events "
            "ADD CONSTRAINT operator_authority_audit_principal_fk "
            "FOREIGN KEY (tenant_id, operator_principal_id) "
            "REFERENCES operator_principals(tenant_id, id) ON DELETE SET NULL"
        )
        conn.commit()
        drift = check_catalog_drift(cur)
    assert not drift.is_clean
    assert any(
        "operator_authority_audit_events.operator_authority_audit_principal_fk" in item
        for item in drift.mismatched_fks
    ), drift.mismatched_fks


def test_catalog_matches_declarative_registry_bidirectionally(
    migrated_db_url: str,
) -> None:
    with connect(migrated_db_url) as conn, conn.cursor() as cur:
        drift = check_catalog_drift(cur)

    assert drift.is_clean, (
        f"Catalog drift detected on clean migrated PG15 DB: {drift.to_dict()}"
    )
    assert drift.unregistered_tables == ()
    assert drift.missing_tables == ()
    assert drift.unexpected_global_columns == ()
    assert drift.unregistered_fks == ()
    assert drift.missing_fks == ()
    assert drift.mismatched_fks == ()
    assert drift.missing_columns == ()
    assert drift.mismatched_nullability == ()
    assert drift.missing_composite_uniques == ()
    assert drift.missing_partial_uniques == ()

    # Negative drift controls: unregistered table + dropped FK must fail drift check & audit
    with connect(migrated_db_url) as conn, conn.cursor() as cur:
        cur.execute(
            "CREATE TABLE public.unregistered_drift_probe (id UUID PRIMARY KEY)"
        )
        cur.execute(
            "ALTER TABLE public.user_sessions DROP CONSTRAINT user_sessions_user_id_fkey"
        )
        conn.commit()

    with connect(migrated_db_url) as conn, conn.cursor() as cur:
        drifted = check_catalog_drift(cur)
    assert not drifted.is_clean
    assert "unregistered_drift_probe" in drifted.unregistered_tables
    assert any("user_sessions_user_id_fkey" in fk for fk in drifted.missing_fks)

    report = audit_tenant_integrity(database_url=migrated_db_url)
    assert report.status == "fail"
    assert report.unregistered_table_count == 1
    assert report.missing_fk_count == 1


@pytest.mark.parametrize(
    ("table_name", "extra_col"),
    [
        ("webhook_executor_heartbeats", "tenant_id"),
        ("webhook_executor_heartbeats", "error_message"),
        ("crawler_runtime_heartbeats", "error_message"),
        ("crawler_agent_inbox_heartbeats", "url"),
    ],
)
def test_catalog_drift_and_audit_reject_unexpected_columns_on_global_heartbeat_tables(
    migrated_db_url: str,
    table_name: str,
    extra_col: str,
) -> None:
    with connect(migrated_db_url) as conn, conn.cursor() as cur:
        cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {extra_col} TEXT")
        conn.commit()
        drift = check_catalog_drift(cur)
    assert not drift.is_clean
    assert f"{table_name}.{extra_col}" in drift.unexpected_global_columns

    report = audit_tenant_integrity(database_url=migrated_db_url)
    assert report.status == "fail"
    assert (
        f"{table_name}.{extra_col}"
        in report.catalog_drift.unexpected_global_columns
    )


def test_catalog_drift_and_audit_reject_missing_timestamp_on_global_heartbeat_table(
    migrated_db_url: str,
) -> None:
    with connect(migrated_db_url) as conn, conn.cursor() as cur:
        cur.execute("ALTER TABLE crawler_runtime_heartbeats DROP COLUMN reported_at")
        conn.commit()
        drift = check_catalog_drift(cur)
    assert not drift.is_clean
    assert "crawler_runtime_heartbeats.reported_at" in drift.missing_columns

    report = audit_tenant_integrity(database_url=migrated_db_url)
    assert report.status == "fail"
    assert "crawler_runtime_heartbeats.reported_at" in report.catalog_drift.missing_columns


def test_classified_shared_enums_match_live_postgres_check_constraints(
    migrated_db_url: str,
) -> None:
    all_shared_enum_names = {
        name
        for name, obj in inspect.getmembers(shared_enums, inspect.isclass)
        if issubclass(obj, StrEnum) and obj is not StrEnum
    }
    classified_names = {entry.enum_name for entry in ENUM_VOCABULARY_INVENTORY}
    assert classified_names == all_shared_enum_names, (
        f"Unclassified enums: {sorted(all_shared_enum_names - classified_names)}; "
        f"stale entries: {sorted(classified_names - all_shared_enum_names)}"
    )

    with connect(migrated_db_url) as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT t.relname, c.conname, pg_get_constraintdef(c.oid)
            FROM pg_constraint c
            JOIN pg_class t ON t.oid = c.conrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            WHERE n.nspname = 'public' AND c.contype = 'c'
            """
        )
        live_checks = {(str(r[0]), str(r[1])): str(r[2]) for r in cur.fetchall()}

    for entry in ENUM_VOCABULARY_INVENTORY:
        enum_cls = getattr(shared_enums, entry.enum_name)
        expected_values = {member.value for member in enum_cls}
        for binding in entry.sql_bindings:
            key = (binding.table_name, binding.constraint_name)
            assert key in live_checks, (
                f"Missing live CHECK constraint {key} for {entry.enum_name}"
            )
            actual_values = extract_column_check_values(
                live_checks[key], column_name=binding.column_name
            )
            if binding.binding_kind == "exact_sql_check":
                assert actual_values == expected_values, (
                    f"Enum/CHECK drift for {entry.enum_name} vs {key}.{binding.column_name}: "
                    f"enum={sorted(expected_values)} db={sorted(actual_values)}"
                )
            elif binding.binding_kind == "subset_sql_check":
                assert actual_values <= expected_values


def test_clean_db_with_unmatched_line_and_opaque_actors_passes_audit(
    migrated_db_url: str,
) -> None:
    _seed_two_tenants_baseline(migrated_db_url)
    report = audit_tenant_integrity(database_url=migrated_db_url)

    assert report.status == "pass"
    assert report.postgres_server_major == 15
    assert report.snapshot_isolation == "repeatable_read_read_only"
    assert report.total_mismatches == 0
    assert report.unregistered_table_count == 0
    assert report.missing_table_count == 0
    assert report.unregistered_fk_count == 0
    assert report.missing_fk_count == 0
    assert report.mismatched_fk_count == 0
    assert all(result.mismatch_count == 0 for result in report.edge_results)


def test_malformed_links_across_all_categories_fail_without_mutation(
    migrated_db_url: str,
) -> None:
    ids = _seed_two_tenants_baseline(migrated_db_url)
    t_a, t_b = ids["tenant_a"], ids["tenant_b"]

    # Inject one or more SQL-accepted malformed links across every applicable category
    # & predicate family (cross_tenant_ownership, same_parent_agreement, pre_tenant_state,
    # dangling_logical_reference).
    with connect(migrated_db_url) as conn, conn.cursor() as cur:
        # 1. auth_session_action: tenant A session -> tenant B user
        cur.execute(
            "INSERT INTO user_sessions (tenant_id, user_id, session_token_hash, expires_at) "
            "VALUES (%s, %s, %s, NOW() + INTERVAL '1 hour')",
            (t_a, ids["user_b"], f"bad-sess-{uuid4().hex}"),
        )
        # 2. profile_job_run_request_candidate: tenant A discovery_job -> tenant B profile
        cur.execute(
            "INSERT INTO discovery_jobs "
            "(id, tenant_id, profile_id, profile_type, keyword, next_attempt_at) "
            "VALUES (%s, %s, %s, 'tor', 'bad-kw', NOW())",
            (str(uuid4()), t_a, ids["profile_b"]),
        )
        # 3. project_document_capture_diff_review:
        #    (a) tenant A document -> tenant B project (cross_tenant_ownership)
        cur.execute(
            "INSERT INTO documents "
            "(tenant_id, project_id, document_type, document_phase, file_name, sha256, storage_key) "
            "VALUES (%s, %s, 'tor', 'final', 'cross.pdf', %s, %s)",
            (t_a, ids["project_b"], f"bad-sha-{uuid4().hex}", f"bad-key-{uuid4().hex}"),
        )
        #    (b) same-tenant wrong-project document supersession (same_parent_agreement)
        proj_a2 = str(uuid4())
        cur.execute(
            "INSERT INTO projects (id, tenant_id, canonical_project_id, project_name, project_state) "
            "VALUES (%s, %s, %s, 'Project A2', 'discovered')",
            (proj_a2, t_a, f"canon-a2-{proj_a2[:8]}"),
        )
        cur.execute(
            "INSERT INTO documents "
            "(tenant_id, project_id, document_type, document_phase, file_name, sha256, "
            "storage_key, supersedes_document_id) "
            "VALUES (%s, %s, 'tor', 'final', 'wrong-proj.pdf', %s, %s, %s)",
            (
                t_a,
                proj_a2,
                f"wp-sha-{uuid4().hex}",
                f"wp-key-{uuid4().hex}",
                ids["doc1_a"],
            ),
        )
        #    (c) capture_completion_operations.task_id pointing to tenant B task (041 logical edge)
        cur.execute(
            "INSERT INTO capture_completion_operations "
            "(tenant_id, project_id, operation_key, manifest_json, manifest_sha256, task_id) "
            "VALUES (%s, %s, %s, '{}'::jsonb, 'bad-msha', %s)",
            (t_a, proj_a2, f"bad-op-{uuid4().hex[:8]}", ids["task_b"]),
        )
        #    (d) document_capture_attempts.operation_id pointing to missing/dangling UUID
        cur.execute(
            "INSERT INTO document_capture_attempts "
            "(tenant_id, project_id, status, operation_id) "
            "VALUES (%s, %s, 'failed', %s)",
            (t_a, proj_a2, str(uuid4())),
        )
        # 4. notification_webhook:
        #    (a) tenant A webhook_delivery -> tenant B subscription
        cur.execute(
            "INSERT INTO webhook_deliveries "
            "(tenant_id, webhook_subscription_id, notification_id, event_id, notification_type, payload) "
            "VALUES (%s, %s, %s, %s, 'new_project', '{}'::jsonb)",
            (t_a, ids["wh_sub_b"], ids["notif_a"], f"bad-ev-{uuid4().hex[:8]}"),
        )
        #    (b) polymorphic audit_log_events row pointing at tenant B project
        cur.execute(
            "INSERT INTO audit_log_events "
            "(tenant_id, source, entity_type, entity_id, event_type, summary) "
            "VALUES (%s, 'project', 'project', %s, 'updated', 'cross-tenant polymorphic')",
            (t_a, ids["project_b"]),
        )
        # 5. billing_payment_subscription_event:
        #    (a) tenant A payment -> tenant B billing_record (cross_tenant_ownership)
        cur.execute(
            "INSERT INTO billing_payments "
            "(tenant_id, billing_record_id, payment_method, payment_status, amount, received_at) "
            "VALUES (%s, %s, 'bank_transfer', 'reconciled', 100.00, NOW())",
            (t_a, ids["bill_rec_b"]),
        )
        #    (b) same-tenant billing_event pointing to payment on a different billing_record (same_parent_agreement)
        bill_rec_a2 = str(uuid4())
        cur.execute(
            "INSERT INTO billing_records "
            "(id, tenant_id, record_number, plan_code, status, billing_period_start, "
            "billing_period_end, amount_due) "
            "VALUES (%s, %s, %s, 'pro', 'issued', '2026-02-01', '2026-02-28', 1500.00)",
            (bill_rec_a2, t_a, f"INV-A2-{bill_rec_a2[:6]}"),
        )
        cur.execute(
            "INSERT INTO billing_events (tenant_id, billing_record_id, payment_id, event_type) "
            "VALUES (%s, %s, %s, 'payment_recorded')",
            (t_a, bill_rec_a2, ids["bill_pay_a"]),
        )
        # 6. line_intake:
        #    (a) matched status with NULL tenant_id (pre_tenant_state)
        cur.execute(
            "INSERT INTO payment_slips (tenant_id, line_user_id, line_message_id, verification_status) "
            "VALUES (NULL, 'U-bad-state', 'msg-bad-matched-null-tenant', 'matched')"
        )
        #    (b) tenant A slip pointing to tenant B billing_record (cross_tenant_ownership)
        cur.execute(
            "INSERT INTO payment_slips "
            "(tenant_id, billing_record_id, line_user_id, line_message_id, verification_status) "
            "VALUES (%s, %s, 'U-bad-cross', 'msg-bad-cross-tenant', 'matched')",
            (t_a, ids["bill_rec_b"]),
        )
        # 7. inherited_tenant_children:
        #    (a) crawl_tasks: tenant A run -> tenant B project
        cur.execute(
            "INSERT INTO crawl_tasks (run_id, task_type, project_id, status) "
            "VALUES (%s, 'download', %s, 'queued')",
            (ids["run_a"], ids["project_b"]),
        )
        #    (b) project_status_events: tenant A project -> tenant B run_id
        cur.execute(
            "INSERT INTO project_status_events (project_id, observed_status_text, run_id) "
            "VALUES (%s, 'bad-cross-run', %s)",
            (ids["project_a"], ids["run_b"]),
        )

        # Already-enforced composite FK proof (039/041) via isolated savepoints
        cur.execute("SAVEPOINT sp_039")
        with pytest.raises(ForeignKeyViolation):
            cur.execute(
                "INSERT INTO discovery_candidate_attempts "
                "(tenant_id, run_id, candidate_key, keyword, candidate_status) "
                "VALUES (%s, %s, 'k-cross', 'solar', 'accepted')",
                (t_a, ids["run_b"]),
            )
        cur.execute("ROLLBACK TO SAVEPOINT sp_039")

        cur.execute("SAVEPOINT sp_041")
        with pytest.raises(ForeignKeyViolation):
            cur.execute(
                "INSERT INTO capture_completion_operations "
                "(tenant_id, project_id, operation_key, manifest_json, manifest_sha256) "
                "VALUES (%s, %s, 'cross-op', '{}'::jsonb, 'sha')",
                (t_a, ids["project_b"]),
            )
        cur.execute("ROLLBACK TO SAVEPOINT sp_041")
        conn.commit()

    mutated_tables = (
        "user_sessions",
        "discovery_jobs",
        "documents",
        "capture_completion_operations",
        "document_capture_attempts",
        "webhook_deliveries",
        "audit_log_events",
        "billing_payments",
        "billing_events",
        "payment_slips",
        "crawl_tasks",
        "project_status_events",
    )
    before = _snapshot_table_rows(migrated_db_url, mutated_tables)

    report = audit_tenant_integrity(database_url=migrated_db_url)
    after = _snapshot_table_rows(migrated_db_url, mutated_tables)

    # Zero repair / zero mutation side effects
    assert after == before

    assert report.status == "fail"
    counts = {r.edge_id: r.mismatch_count for r in report.edge_results}
    expected_nonzero = {
        "user_sessions.user_id->users": 1,
        "discovery_jobs.profile_id->crawl_profiles": 1,
        "documents.project_id->projects": 1,
        "documents.supersedes_document_id->documents.same_project": 1,
        "capture_completion_operations.task_id->crawl_tasks": 1,
        "document_capture_attempts.operation_id->capture_completion_operations": 1,
        "webhook_deliveries.webhook_subscription_id->webhook_subscriptions": 1,
        "audit_log_events.entity_id->polymorphic_owner": 1,
        "billing_payments.billing_record_id->billing_records": 1,
        "billing_events.payment_id->billing_payments.same_record": 1,
        "payment_slips.matched_status_requires_tenant": 1,
        "payment_slips.billing_record_id->billing_records": 1,
        "crawl_tasks.project_id->projects": 1,
        "project_status_events.run_id->crawl_runs": 1,
    }
    for edge_id, expected_count in expected_nonzero.items():
        assert counts[edge_id] == expected_count, (
            f"mismatch for {edge_id}: {counts[edge_id]}"
        )
    assert report.total_mismatches == sum(expected_nonzero.values())

    # Counts-only public payload must never leak tenant UUIDs or row values
    serialized = json.dumps(report.to_public_dict(), sort_keys=True)
    assert t_a not in serialized
    assert t_b not in serialized
    assert "example.com" not in serialized


def test_audit_repeatable_read_snapshot_stability_under_concurrent_writer(
    migrated_db_url: str,
) -> None:
    ids = _seed_two_tenants_baseline(migrated_db_url)
    snapshot_entered = threading.Event()
    writer_committed = threading.Event()
    writer_error: list[BaseException] = []

    def _concurrent_writer() -> None:
        try:
            assert snapshot_entered.wait(timeout=10.0)
            with connect(migrated_db_url) as conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO user_sessions (tenant_id, user_id, session_token_hash, expires_at) "
                    "VALUES (%s, %s, %s, NOW() + INTERVAL '1 hour')",
                    (ids["tenant_a"], ids["user_b"], f"race-sess-{uuid4().hex}"),
                )
                conn.commit()
        except BaseException as exc:
            writer_error.append(exc)
        finally:
            writer_committed.set()

    def _before_edges() -> None:
        snapshot_entered.set()
        assert writer_committed.wait(timeout=10.0)

    thread = threading.Thread(target=_concurrent_writer, daemon=True)
    thread.start()
    try:
        first_report = audit_tenant_integrity(
            database_url=migrated_db_url,
            _before_edge_queries_hook=_before_edges,
        )
    finally:
        thread.join(timeout=10.0)

    assert writer_error == []
    # First audit holds its REPEATABLE READ snapshot taken before the concurrent commit
    assert first_report.status == "pass"
    assert first_report.total_mismatches == 0

    # Next audit observes the newly committed cross-tenant mismatch
    second_report = audit_tenant_integrity(database_url=migrated_db_url)
    assert second_report.status == "fail"
    assert second_report.total_mismatches == 1


def test_audit_cli_env_only_credential_safety_and_exit_codes(
    migrated_db_url: str,
) -> None:
    _seed_two_tenants_baseline(migrated_db_url)

    # Offline --inventory works without DATABASE_URL on both entrypoints
    for cmd in (
        [sys.executable, "-m", "egp_db.tenant_integrity_audit", "--inventory"],
        [
            sys.executable,
            str(REPO_ROOT / "scripts/audit_tenant_integrity.py"),
            "--inventory",
        ],
    ):
        env_no_db = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
        completed = subprocess.run(
            cmd,
            cwd=REPO_ROOT,
            env=env_no_db,
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        payload = json.loads(completed.stdout)
        assert len(payload["tables"]) == 48
        assert len(payload["physical_foreign_keys"]) == 91

    # Reject --database-url flag so credentials cannot leak via process argv
    bad_flag = subprocess.run(
        [
            sys.executable,
            "-m",
            "egp_db.tenant_integrity_audit",
            "--database-url",
            migrated_db_url,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_flag.returncode != 0

    # Clean DB exits 0 and never echoes DATABASE_URL
    env_clean = {**os.environ, "DATABASE_URL": migrated_db_url}
    ok = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts/audit_tenant_integrity.py")],
        cwd=REPO_ROOT,
        env=env_clean,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert migrated_db_url not in (ok.stdout + ok.stderr)
    ok_payload = json.loads(ok.stdout)
    assert ok_payload["status"] == "pass"
    assert ok_payload["total_mismatches"] == 0

    # Unreachable URL with synthetic secret exits 1 and NEVER leaks secret or URL
    secret_token = "super-secret-pg-password-999111"
    bad_url = f"postgresql://egp:{secret_token}@127.0.0.1:1/egp_unreachable"
    failed = subprocess.run(
        [sys.executable, "-m", "egp_db.tenant_integrity_audit"],
        cwd=REPO_ROOT,
        env={**os.environ, "DATABASE_URL": bad_url},
        capture_output=True,
        text=True,
        check=False,
    )
    assert failed.returncode == 1
    combined = failed.stdout + failed.stderr
    assert secret_token not in combined
    assert bad_url not in combined
    assert json.loads(failed.stdout)["status"] == "error"


def test_sanitize_error_message_redacts_decoded_uri_and_libpq_passwords() -> None:
    encoded_url = "postgresql://egp:p%40ss%21secret@127.0.0.1:5432/egp"
    msg_decoded = "connection failed for user egp with password p@ss!secret on postgresql://egp:p%40ss%21secret@127.0.0.1:5432/egp"
    sanitized_uri = _sanitize_error_message(msg_decoded, encoded_url)
    assert "p@ss!secret" not in sanitized_uri
    assert "p%40ss%21secret" not in sanitized_uri

    conninfo = "host=127.0.0.1 port=5432 user=egp password='kv secret 123' dbname=egp"
    sanitized_kv = _sanitize_error_message(
        f"fatal error in {conninfo} (password=plainsecret456)", conninfo
    )
    assert "kv secret 123" not in sanitized_kv
    assert "plainsecret456" not in sanitized_kv


def test_polymorphic_audit_log_edge_fails_closed_on_unknown_entity_type(
    migrated_db_url: str,
) -> None:
    ids = _seed_two_tenants_baseline(migrated_db_url)
    with connect(migrated_db_url) as conn, conn.cursor() as cur:
        cur.execute(
            "ALTER TABLE public.audit_log_events DROP CONSTRAINT audit_log_events_entity_type_check"
        )
        cur.execute(
            "INSERT INTO public.audit_log_events "
            "(tenant_id, source, entity_type, entity_id, actor_subject, event_type, summary) "
            "VALUES (%s, 'project', 'unregistered_future_entity', %s, 'ops|test', 'created', 'unknown discriminator')",
            (ids["tenant_a"], str(uuid4())),
        )
        conn.commit()

    report = audit_tenant_integrity(database_url=migrated_db_url)
    assert report.status == "fail"
    edge_map = {r.edge_id: r.mismatch_count for r in report.edge_results}
    assert edge_map["audit_log_events.entity_id->polymorphic_owner"] == 1


def test_producer_compatibility_findings_reference_existing_repo_modules() -> None:
    repo_root = REPO_ROOT
    for finding in PRODUCER_COMPATIBILITY_FINDINGS:
        ref = finding.producer
        if "{" in ref and "}" in ref:
            prefix, rest = ref.split("{", 1)
            names, suffix = rest.split("}", 1)
            expanded = [f"{prefix}{name.strip()}{suffix}" for name in names.split(",")]
        else:
            expanded = [ref]
        for item in expanded:
            if item.startswith("egp_db."):
                rel = repo_root / "packages/db/src" / Path(*item.split("."))
                assert rel.with_suffix(".py").is_file() or rel.is_dir(), (
                    f"finding {finding.finding_id} references missing module {item}"
                )
            elif item.startswith(("packages/", "apps/", "scripts/")):
                assert (repo_root / item).exists(), (
                    f"finding {finding.finding_id} references missing path {item}"
                )
            else:
                pytest.fail(
                    f"finding {finding.finding_id} uses unrecognized producer prefix: {item}"
                )
