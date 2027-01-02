"""PR-2E declarative tenant-integrity inventory through migration 041.

Covers all 45 live PostgreSQL tables (44 application tables + ``schema_migrations``),
all 86 declared physical foreign keys, composite parent unique keys, partial unique
indexes, logical & cross-parent integrity edges, table producers/compatibility notes,
and all 43 shared ``StrEnum`` vocabularies.

This module is pure declarative metadata with zero database or network side effects.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal


TableCategory = Literal[
    "auth_session_action",
    "profile_job_run_request_candidate",
    "project_document_capture_diff_review",
    "notification_webhook",
    "billing_payment_subscription_event",
    "tenant_storage_settings_entitlements",
    "line_intake",
    "inherited_tenant_children",
    "global_operational",
]

TenantScopeModel = Literal[
    "tenant_root",
    "direct_tenant",
    "nullable_pre_tenant",
    "inherited_single_parent",
    "inherited_multi_parent",
    "global_operational",
]

EdgeClassification = Literal[
    "already_enforced",
    "existing_column_only",
    "requires_expansion",
]

PredicateKind = Literal[
    "cross_tenant_ownership",
    "same_parent_agreement",
    "pre_tenant_state",
    "dangling_logical_reference",
]

TargetPr = Literal["none", "PR-2D", "PR-2F", "PR-2H1"]

FkDeleteAction = Literal["NO ACTION", "RESTRICT", "CASCADE", "SET NULL", "SET DEFAULT"]

EnumBindingKind = Literal[
    "exact_sql_check",
    "subset_sql_check",
    "unconstrained_persisted",
    "json_only",
    "application_only",
]

REQUIRED_CATEGORIES: tuple[TableCategory, ...] = (
    "auth_session_action",
    "profile_job_run_request_candidate",
    "project_document_capture_diff_review",
    "notification_webhook",
    "billing_payment_subscription_event",
    "tenant_storage_settings_entitlements",
    "line_intake",
    "inherited_tenant_children",
    "global_operational",
)


@dataclass(frozen=True, slots=True)
class ActorIdentifierSpec:
    column_name: str
    is_users_fk: bool
    semantics: str


@dataclass(frozen=True, slots=True)
class ColumnNullabilitySpec:
    column_name: str
    nullable: bool


@dataclass(frozen=True, slots=True)
class TableInventoryEntry:
    table_name: str
    category: TableCategory
    tenant_scope_model: TenantScopeModel
    tenant_column: str | None
    tenant_column_nullable: bool | None
    primary_key: tuple[str, ...]
    required_columns: tuple[ColumnNullabilitySpec, ...]
    nullable_pre_tenant_semantics: str
    actor_identifiers: tuple[ActorIdentifierSpec, ...]
    delete_semantics: str
    old_writer_compatibility: str
    producers: tuple[str, ...]
    composite_unique_key_plan: str
    exact_allowed_columns: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class PhysicalForeignKeySpec:
    constraint_name: str
    source_table: str
    source_columns: tuple[str, ...]
    target_table: str
    target_columns: tuple[str, ...]
    delete_action: FkDeleteAction
    delete_set_null_columns: tuple[str, ...] = ()
    validated: bool = True
    deferrable: bool = False
    initially_deferred: bool = False
    is_tenant_root_fk: bool = False


@dataclass(frozen=True, slots=True)
class CompositeUniqueSpec:
    table_name: str
    constraint_name: str
    columns: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PartialUniqueIndexSpec:
    table_name: str
    index_name: str
    columns: tuple[str, ...]
    predicate: str | None = None


@dataclass(frozen=True, slots=True)
class TenantIntegrityEdge:
    edge_id: str
    category: TableCategory
    predicate_kind: PredicateKind
    source_table: str
    source_columns: tuple[str, ...]
    target_table: str
    target_columns: tuple[str, ...]
    nullable: bool
    has_sql_fk: bool
    delete_action: str
    classification: EdgeClassification
    target_pr: TargetPr
    old_writer_compatibility: str
    count_sql: str
    notes: str = ""


@dataclass(frozen=True, slots=True)
class ProducerCompatibilityFinding:
    finding_id: str
    table_name: str
    producer: str
    summary: str
    target_pr: str


@dataclass(frozen=True, slots=True)
class SqlCheckBinding:
    table_name: str
    constraint_name: str
    column_name: str
    binding_kind: Literal["exact_sql_check", "subset_sql_check"]


@dataclass(frozen=True, slots=True)
class EnumVocabularyEntry:
    enum_name: str
    classification: EnumBindingKind
    sql_bindings: tuple[SqlCheckBinding, ...]
    notes: str = ""


def _col(name: str, nullable: bool = False) -> ColumnNullabilitySpec:
    return ColumnNullabilitySpec(column_name=name, nullable=nullable)


# ---------------------------------------------------------------------------
# Inventory 1: All 45 tables across the 9 required categories
# ---------------------------------------------------------------------------

TENANT_TABLE_INVENTORY: tuple[TableInventoryEntry, ...] = (
    # --- 1. auth_session_action (4) ---
    TableInventoryEntry(
        table_name="tenants",
        category="auth_session_action",
        tenant_scope_model="tenant_root",
        tenant_column=None,
        tenant_column_nullable=None,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("slug"),
            _col("plan_code"),
            _col("is_active"),
        ),
        nullable_pre_tenant_semantics="Not applicable (tenant root).",
        actor_identifiers=(),
        delete_semantics="Deleting a tenant cascades to direct children except discovery_candidate_attempts (NO ACTION).",
        old_writer_compatibility="Additive parent keys only; existing writers unaffected.",
        producers=(
            "egp_db.repositories.admin_repo",
            "scripts/seed_first_admin.py",
            "scripts/seed_manual_test_user.py",
            "egp_db.dev_postgres",
        ),
        composite_unique_key_plan="PK(id) is already the tenant root.",
    ),
    TableInventoryEntry(
        table_name="users",
        category="auth_session_action",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("email"),
            _col("role"),
            _col("status"),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id required on every user.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants; cascades to user_sessions, account_action_tokens, notification_preferences; exports.requested_by is NO ACTION.",
        old_writer_compatibility="Adding UNIQUE(tenant_id, id) in PR-2H1 is non-breaking for old writers.",
        producers=(
            "egp_db.repositories.auth_repo",
            "egp_db.repositories.admin_repo",
            "egp_db.repositories.notification_repo",
            "scripts/seed_first_admin.py",
            "scripts/seed_manual_test_user.py",
        ),
        composite_unique_key_plan="Add UNIQUE(tenant_id, id) in PR-2H1.",
    ),
    TableInventoryEntry(
        table_name="user_sessions",
        category="auth_session_action",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("user_id"),
            _col("session_token_hash"),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id and user_id.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants and users.",
        old_writer_compatibility="Existing columns support composite FK (tenant_id, user_id) -> users(tenant_id, id) in PR-2H1.",
        producers=("egp_db.repositories.auth_repo",),
        composite_unique_key_plan="Not referenced as composite parent.",
    ),
    TableInventoryEntry(
        table_name="account_action_tokens",
        category="auth_session_action",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("user_id"),
            _col("purpose"),
            _col("token_hash"),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id and user_id.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants and users.",
        old_writer_compatibility="Existing columns support composite FK (tenant_id, user_id) -> users(tenant_id, id) in PR-2H1.",
        producers=("egp_db.repositories.auth_repo",),
        composite_unique_key_plan="Not referenced as composite parent.",
    ),
    TableInventoryEntry(
        table_name="operator_principals",
        category="auth_session_action",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("operator_name"),
            _col("token_prefix"),
            _col("token_hash"),
            _col("scopes_json"),
            _col("status"),
            _col("issued_by"),
            _col("issued_reason"),
            _col("expires_at"),
            _col("revoked_at", True),
            _col("revoked_by", True),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id; distinct operator authority bound to one tenant.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants; referenced via composite ON DELETE SET NULL from discovery_jobs and operator_authority_audit_events.",
        old_writer_compatibility="Additive PR-1G-2 authority table; composite UNIQUE(tenant_id, id) included from creation.",
        producers=("egp_db.repositories.operator_authority_repo",),
        composite_unique_key_plan="Already present: operator_principals_tenant_id_id_key (043).",
    ),
    TableInventoryEntry(
        table_name="operator_authority_audit_events",
        category="auth_session_action",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("operator_principal_id", True),
            _col("action"),
            _col("outcome"),
            _col("actor_label"),
            _col("reason_code", True),
            _col("discovery_job_id", True),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id; operator_principal_id and discovery_job_id are nullable.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants; column-scoped ON DELETE SET NULL on operator_principal_id and discovery_job_id.",
        old_writer_compatibility="Additive PR-1G-2 audit table; composite tenant FKs enforced from creation.",
        producers=("egp_db.repositories.operator_authority_repo",),
        composite_unique_key_plan="Not referenced as composite parent.",
    ),
    # --- 2. profile_job_run_request_candidate (6) ---
    TableInventoryEntry(
        table_name="crawl_profiles",
        category="profile_job_run_request_candidate",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("name"),
            _col("profile_type"),
            _col("enabled_by_user"),
            _col("execution_backend"),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants; cascades to crawl_profile_keywords and discovery_jobs; crawl_runs.profile_id is NO ACTION.",
        old_writer_compatibility="Adding UNIQUE(tenant_id, id) in PR-2F is non-breaking.",
        producers=("egp_db.repositories.profile_repo",),
        composite_unique_key_plan="Add UNIQUE(tenant_id, id) in PR-2F.",
    ),
    TableInventoryEntry(
        table_name="recrawl_requests",
        category="profile_job_run_request_candidate",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("requested_keyword_count"),
            _col("source"),
            _col("idempotency_key", True),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants; discovery_jobs and crawl_runs reference via ON DELETE SET NULL.",
        old_writer_compatibility="Adding UNIQUE(tenant_id, id) in PR-2F is non-breaking; composite child FKs must use PG15 column-scoped ON DELETE SET NULL (recrawl_request_id).",
        producers=("egp_db.repositories.recrawl_request_repo",),
        composite_unique_key_plan="Add UNIQUE(tenant_id, id) in PR-2F.",
    ),
    TableInventoryEntry(
        table_name="discovery_jobs",
        category="profile_job_run_request_candidate",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("profile_id"),
            _col("job_status"),
            _col("execution_backend"),
            _col("recrawl_request_id", True),
            _col("admitted_by_operator_id", True),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id and profile_id; recrawl_request_id nullable.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants and crawl_profiles; ON DELETE SET NULL from recrawl_requests; cascades to crawler_agent_results.",
        old_writer_compatibility="Existing columns support composite FKs in PR-2F; PR-2D expands in-flight canonical business-key columns.",
        producers=(
            "egp_db.repositories.discovery_job_repo",
            "egp_db.repositories.recrawl_request_repo",
        ),
        composite_unique_key_plan="Already present: discovery_jobs_tenant_id_id_key (034).",
    ),
    TableInventoryEntry(
        table_name="crawl_runs",
        category="profile_job_run_request_candidate",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("profile_id", True),
            _col("discovery_job_id", True),
            _col("recrawl_request_id", True),
            _col("trigger_type"),
            _col("status"),
            _col("last_activity_at"),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id; profile_id, discovery_job_id, and recrawl_request_id are optional.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants; NO ACTION from crawl_profiles; SET NULL from discovery_jobs and recrawl_requests (must use PG15 column-scoped SET NULL in PR-2F).",
        old_writer_compatibility="Existing columns support composite FKs in PR-2F; keep optional parents nullable.",
        producers=("egp_db.repositories.run_repo",),
        composite_unique_key_plan="Already present: crawl_runs_tenant_id_id_key (039).",
    ),
    TableInventoryEntry(
        table_name="crawler_agent_results",
        category="profile_job_run_request_candidate",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("job_id"),
            _col("claim_token"),
            _col("inbox_status"),
            _col("delivery_mode"),
            _col("parity_verdict", True),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id and job_id.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants and composite (tenant_id, job_id) -> discovery_jobs.",
        old_writer_compatibility="Composite tenant FK already enforced since migration 034.",
        producers=("egp_db.repositories.crawler_agent_repo",),
        composite_unique_key_plan="Already enforced via crawler_agent_results_job_fk (034).",
    ),
    TableInventoryEntry(
        table_name="discovery_candidate_attempts",
        category="profile_job_run_request_candidate",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("run_id"),
            _col("project_id", True),
            _col("candidate_status"),
            _col("terminal_reason", True),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id and run_id; project_id nullable unless candidate_status='persisted'.",
        actor_identifiers=(),
        delete_semantics="NO ACTION from tenants (038) and projects (039, preserves dca_status_shape_check); ON DELETE CASCADE from crawl_runs (039).",
        old_writer_compatibility="Composite tenant FKs already enforced since migration 039.",
        producers=("egp_db.repositories.candidate_attempt_repo",),
        composite_unique_key_plan="Already enforced via dca_tenant_run_fkey and dca_tenant_project_fkey (039).",
    ),
    # --- 3. project_document_capture_diff_review (8) ---
    TableInventoryEntry(
        table_name="projects",
        category="project_document_capture_diff_review",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("canonical_project_id"),
            _col("project_state"),
            _col("closed_reason", True),
            _col("last_run_id", True),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id; last_run_id optional unconstrained reference to crawl_runs.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants; cascades to aliases, status_events, documents, diffs, reviews, capture_attempts, capture_completion_operations; NO ACTION from crawl_tasks, notifications, candidate_attempts; SET NULL from audit_log_events.",
        old_writer_compatibility="Existing columns support composite FK (tenant_id, last_run_id) -> crawl_runs(tenant_id, id) with column-scoped ON DELETE SET NULL (last_run_id) in PR-2F after verifying zero dangling/cross-tenant last_run_id rows.",
        producers=(
            "egp_db.repositories.project_persistence",
            "egp_db.repositories.project_lifecycle",
            "egp_db.dev_postgres",
        ),
        composite_unique_key_plan="Already present: projects_tenant_id_id_key (039).",
    ),
    TableInventoryEntry(
        table_name="documents",
        category="project_document_capture_diff_review",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("project_id"),
            _col("document_type"),
            _col("document_phase"),
            _col("is_current"),
            _col("supersedes_document_id", True),
            _col("artifact_verification_status", True),
            _col("artifact_verified_format", True),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id and project_id; supersedes_document_id optional same-project self-reference.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants and projects; NO ACTION from self-FK, document_diffs, capture_completion_bindings (DEFERRABLE); SET NULL from audit_log_events.",
        old_writer_compatibility="Existing columns support composite FKs (tenant_id, project_id) -> projects(tenant_id, id) and self-FK (tenant_id, project_id, supersedes_document_id) -> documents(tenant_id, project_id, id) in PR-2F.",
        producers=(
            "egp_db.repositories.document_persistence",
            "egp_db.dev_postgres",
        ),
        composite_unique_key_plan="Already present: documents_tenant_project_id_uq (041); add UNIQUE(tenant_id, id) if needed for audit_log_events in PR-2H1.",
    ),
    TableInventoryEntry(
        table_name="document_diffs",
        category="project_document_capture_diff_review",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("project_id"),
            _col("old_document_id"),
            _col("new_document_id"),
            _col("diff_type"),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id, project_id, old_document_id, new_document_id.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants and projects; NO ACTION from documents; cascades to document_diff_reviews and document_review_events.",
        old_writer_compatibility="Existing columns support composite FKs to projects and documents(tenant_id, project_id, id) in PR-2F.",
        producers=("egp_db.repositories.document_diffs",),
        composite_unique_key_plan="Add UNIQUE(tenant_id, project_id, id) in PR-2F.",
    ),
    TableInventoryEntry(
        table_name="document_diff_reviews",
        category="project_document_capture_diff_review",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("project_id"),
            _col("document_diff_id"),
            _col("status"),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id, project_id, document_diff_id.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants, projects, and document_diffs; cascades to document_review_events.",
        old_writer_compatibility="Existing columns support composite FKs in PR-2F.",
        producers=("egp_db.repositories.document_reviews",),
        composite_unique_key_plan="Add UNIQUE(tenant_id, project_id, document_diff_id, id) in PR-2F.",
    ),
    TableInventoryEntry(
        table_name="document_review_events",
        category="project_document_capture_diff_review",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("project_id"),
            _col("review_id"),
            _col("document_diff_id"),
            _col("event_type"),
            _col("actor_subject", True),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id, project_id, review_id, document_diff_id.",
        actor_identifiers=(
            ActorIdentifierSpec(
                column_name="actor_subject",
                is_users_fk=False,
                semantics="Opaque external/JWT/operator actor string; MUST NOT become a users(id) FK.",
            ),
        ),
        delete_semantics="ON DELETE CASCADE from tenants, projects, document_diff_reviews, and document_diffs.",
        old_writer_compatibility="Existing columns support composite FKs to review/diff/project in PR-2F.",
        producers=("egp_db.repositories.document_reviews",),
        composite_unique_key_plan="Not referenced as composite parent.",
    ),
    TableInventoryEntry(
        table_name="document_capture_attempts",
        category="project_document_capture_diff_review",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("project_id"),
            _col("run_id", True),
            _col("operation_id", True),
            _col("status"),
            _col("reason", True),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id and project_id; run_id and operation_id optional.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants and projects; ON DELETE SET NULL from crawl_runs (use column-scoped SET NULL in PR-2F); operation_id currently unconstrained.",
        old_writer_compatibility="Existing columns support composite FKs to projects, crawl_runs, and capture_completion_operations(tenant_id, project_id, id) in PR-2F.",
        producers=("egp_db.repositories.document_capture_attempt_repo",),
        composite_unique_key_plan="Not referenced as composite parent.",
    ),
    TableInventoryEntry(
        table_name="capture_completion_operations",
        category="project_document_capture_diff_review",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("project_id"),
            _col("operation_key"),
            _col("origin"),
            _col("status"),
            _col("run_id", True),
            _col("task_id", True),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id and project_id; run_id and task_id optional.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants and projects; NO ACTION from crawl_runs; cascades to capture_completion_bindings; task_id unconstrained.",
        old_writer_compatibility="Project & run composite FKs already enforced in 041; task_id composite FK requires crawl_tasks tenant expansion in PR-2F.",
        producers=("egp_db.repositories.capture_completion_repo",),
        composite_unique_key_plan="Already present: capture_completion_ops_tenant_project_id_uq (041).",
    ),
    TableInventoryEntry(
        table_name="capture_completion_bindings",
        category="project_document_capture_diff_review",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("project_id"),
            _col("operation_id"),
            _col("target_status"),
            _col("binding_status"),
            _col("document_id", True),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id, project_id, operation_id; document_id nullable while pending/absent/failed.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants and capture_completion_operations; NO ACTION DEFERRABLE INITIALLY DEFERRED from documents.",
        old_writer_compatibility="Composite tenant/project FKs already enforced since migration 041.",
        producers=("egp_db.repositories.capture_completion_repo",),
        composite_unique_key_plan="Already enforced via 041 composite FKs.",
    ),
    # --- 4. notification_webhook (6) ---
    TableInventoryEntry(
        table_name="notifications",
        category="notification_webhook",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("project_id", True),
            _col("notification_type"),
            _col("channel"),
            _col("status"),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id; project_id optional.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants; NO ACTION from projects; cascades to webhook_deliveries.",
        old_writer_compatibility="Existing columns support composite FK (tenant_id, project_id) -> projects(tenant_id, id) and UNIQUE(tenant_id, id) in PR-2H1.",
        producers=("egp_db.repositories.notification_repo",),
        composite_unique_key_plan="Add UNIQUE(tenant_id, id) in PR-2H1.",
    ),
    TableInventoryEntry(
        table_name="notification_preferences",
        category="notification_webhook",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("user_id"),
            _col("notification_type"),
            _col("channel"),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id and user_id.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants and users.",
        old_writer_compatibility="Existing columns support composite FK (tenant_id, user_id) -> users(tenant_id, id) in PR-2H1.",
        producers=("egp_db.repositories.notification_repo",),
        composite_unique_key_plan="Not referenced as composite parent.",
    ),
    TableInventoryEntry(
        table_name="webhook_subscriptions",
        category="notification_webhook",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("url"),
            _col("is_active"),
            _col("deleted_at", True),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id; soft-delete via deleted_at.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants; cascades to webhook_deliveries.",
        old_writer_compatibility="Adding UNIQUE(tenant_id, id) in PR-2H1 is non-breaking.",
        producers=("egp_db.repositories.notification_repo",),
        composite_unique_key_plan="Add UNIQUE(tenant_id, id) in PR-2H1.",
    ),
    TableInventoryEntry(
        table_name="webhook_deliveries",
        category="notification_webhook",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("webhook_subscription_id"),
            _col("notification_id"),
            _col("project_id", True),
            _col("delivery_status"),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id, webhook_subscription_id, notification_id; project_id optional unconstrained reference.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants, webhook_subscriptions, and notifications; project_id unconstrained.",
        old_writer_compatibility="Existing columns support composite FKs to webhook_subscriptions, notifications, and projects in PR-2H1.",
        producers=("egp_db.repositories.notification_repo",),
        composite_unique_key_plan="Not referenced as composite parent.",
    ),
    TableInventoryEntry(
        table_name="audit_log_events",
        category="notification_webhook",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("source"),
            _col("entity_type"),
            _col("entity_id"),
            _col("project_id", True),
            _col("document_id", True),
            _col("actor_subject", True),
        ),
        nullable_pre_tenant_semantics=(
            "Non-null tenant_id; project_id and document_id optional. Polymorphic "
            "(entity_type, entity_id) may hold live row UUIDs, tenant_id (entity_type='tenant_settings'), "
            "or synthetic event UUIDs (rejected webhook creation in webhook_security_audit.py)."
        ),
        actor_identifiers=(
            ActorIdentifierSpec(
                column_name="actor_subject",
                is_users_fk=False,
                semantics="Opaque external/JWT/operator actor string; MUST NOT become a users(id) FK.",
            ),
        ),
        delete_semantics="ON DELETE CASCADE from tenants; ON DELETE SET NULL from projects and documents (must use PG15 column-scoped SET NULL in PR-2H1).",
        old_writer_compatibility="Existing columns support composite FKs for project_id/document_id in PR-2H1; polymorphic entity_id must NOT be constrained to one table.",
        producers=(
            "egp_db.repositories.audit_repo",
            "apps/api/src/egp_api/services/admin_service.py",
            "apps/api/src/egp_api/services/webhook_security_audit.py",
            "apps/api/src/egp_api/services/storage_settings_service.py",
        ),
        composite_unique_key_plan="Not referenced as composite parent.",
    ),
    TableInventoryEntry(
        table_name="exports",
        category="notification_webhook",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("requested_by", True),
            _col("export_type"),
            _col("status"),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id; requested_by optional FK to users(id).",
        actor_identifiers=(
            ActorIdentifierSpec(
                column_name="requested_by",
                is_users_fk=True,
                semantics="Nullable UUID FK referencing users(id) (unlike opaque actor_subject columns).",
            ),
        ),
        delete_semantics="ON DELETE CASCADE from tenants; NO ACTION from users(requested_by).",
        old_writer_compatibility="Existing columns support composite FK (tenant_id, requested_by) -> users(tenant_id, id) in PR-2H1.",
        producers=("none_in_current_repos (planned export persistence)",),
        composite_unique_key_plan="Not referenced as composite parent.",
    ),
    # --- 5. billing_payment_subscription_event (6) ---
    TableInventoryEntry(
        table_name="billing_records",
        category="billing_payment_subscription_event",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("record_number"),
            _col("status"),
            _col("upgrade_from_subscription_id", True),
            _col("upgrade_mode"),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id; upgrade_from_subscription_id optional FK to billing_subscriptions.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants; ON DELETE SET NULL from billing_subscriptions(upgrade_from_subscription_id); cascades to payments, events, subscriptions, payment_requests; SET NULL on payment_slips and line_payment_contexts.",
        old_writer_compatibility="Adding UNIQUE(tenant_id, id) and column-scoped ON DELETE SET NULL (upgrade_from_subscription_id) in PR-2H1 is old-writer compatible.",
        producers=("egp_db.repositories.billing_invoices", "egp_db.dev_postgres"),
        composite_unique_key_plan="Add UNIQUE(tenant_id, id) in PR-2H1.",
    ),
    TableInventoryEntry(
        table_name="billing_payments",
        category="billing_payment_subscription_event",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("billing_record_id"),
            _col("payment_method"),
            _col("payment_status"),
            _col("recorded_by", True),
            _col("reconciled_by", True),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id and billing_record_id.",
        actor_identifiers=(
            ActorIdentifierSpec(
                column_name="recorded_by",
                is_users_fk=False,
                semantics="Opaque operator/subject text; NOT a users(id) FK.",
            ),
            ActorIdentifierSpec(
                column_name="reconciled_by",
                is_users_fk=False,
                semantics="Opaque operator/subject text; NOT a users(id) FK.",
            ),
        ),
        delete_semantics="ON DELETE CASCADE from tenants and billing_records; SET NULL on billing_events.payment_id and billing_subscriptions.activated_by_payment_id.",
        old_writer_compatibility="Existing columns support composite FK to billing_records and UNIQUE(tenant_id, billing_record_id, id) in PR-2H1.",
        producers=("egp_db.repositories.billing_payments",),
        composite_unique_key_plan="Add UNIQUE(tenant_id, billing_record_id, id) in PR-2H1.",
    ),
    TableInventoryEntry(
        table_name="billing_events",
        category="billing_payment_subscription_event",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("billing_record_id"),
            _col("payment_id", True),
            _col("event_type"),
            _col("actor_subject", True),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id and billing_record_id; payment_id optional.",
        actor_identifiers=(
            ActorIdentifierSpec(
                column_name="actor_subject",
                is_users_fk=False,
                semantics="Opaque external/JWT/operator actor string; MUST NOT become a users(id) FK.",
            ),
        ),
        delete_semantics="ON DELETE CASCADE from tenants and billing_records; ON DELETE SET NULL from billing_payments (column-scoped SET NULL (payment_id) in PR-2H1).",
        old_writer_compatibility="Existing columns support composite FKs to billing_records and billing_payments in PR-2H1.",
        producers=("egp_db.repositories.billing_events",),
        composite_unique_key_plan="Not referenced as composite parent.",
    ),
    TableInventoryEntry(
        table_name="billing_subscriptions",
        category="billing_payment_subscription_event",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("billing_record_id"),
            _col("status"),
            _col("activated_by_payment_id", True),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id and billing_record_id; activated_by_payment_id optional.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants and billing_records; ON DELETE SET NULL from billing_payments (column-scoped in PR-2H1).",
        old_writer_compatibility="Existing columns support composite FKs and UNIQUE(tenant_id, id) in PR-2H1.",
        producers=("egp_db.repositories.billing_subscriptions", "egp_db.dev_postgres"),
        composite_unique_key_plan="Add UNIQUE(tenant_id, id) in PR-2H1.",
    ),
    TableInventoryEntry(
        table_name="billing_payment_requests",
        category="billing_payment_subscription_event",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("billing_record_id"),
            _col("provider"),
            _col("payment_method"),
            _col("status"),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id and billing_record_id.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants and billing_records; cascades to billing_provider_events; SET NULL on payment_slips.payment_request_id.",
        old_writer_compatibility="Existing columns support composite FK to billing_records and UNIQUE(tenant_id, id) / UNIQUE(tenant_id, billing_record_id, id) in PR-2H1.",
        producers=("egp_db.repositories.billing_payment_requests",),
        composite_unique_key_plan="Add UNIQUE(tenant_id, id) and UNIQUE(tenant_id, billing_record_id, id) in PR-2H1.",
    ),
    TableInventoryEntry(
        table_name="billing_provider_events",
        category="billing_payment_subscription_event",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("payment_request_id"),
            _col("provider"),
            _col("provider_event_id"),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id and payment_request_id.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants and billing_payment_requests.",
        old_writer_compatibility="Existing columns support composite FK (tenant_id, payment_request_id) -> billing_payment_requests(tenant_id, id) in PR-2H1.",
        producers=(
            "egp_db.repositories.billing_events",
            "egp_db.repositories.billing_payment_requests",
        ),
        composite_unique_key_plan="Not referenced as composite parent.",
    ),
    # --- 6. tenant_storage_settings_entitlements (5) ---
    TableInventoryEntry(
        table_name="tenant_settings",
        category="tenant_storage_settings_entitlements",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("crawl_interval_hours", True),
        ),
        nullable_pre_tenant_semantics="Non-null UNIQUE tenant_id (1:1 with tenants).",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants.",
        old_writer_compatibility="Root-only tenant FK; no cross-entity parent edges.",
        producers=("egp_db.repositories.admin_repo",),
        composite_unique_key_plan="Already UNIQUE(tenant_id).",
    ),
    TableInventoryEntry(
        table_name="tenant_entitlements",
        category="tenant_storage_settings_entitlements",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("tenant_id",),
        required_columns=(
            _col("tenant_id"),
            _col("max_concurrent_runs"),
            _col("max_queued_keywords"),
        ),
        nullable_pre_tenant_semantics="Non-null PRIMARY KEY tenant_id (1:1 with tenants).",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants.",
        old_writer_compatibility="Root-only tenant FK; no cross-entity parent edges.",
        producers=("egp_db.repositories.tenant_entitlement_repo",),
        composite_unique_key_plan="Already PK(tenant_id).",
    ),
    TableInventoryEntry(
        table_name="tenant_storage_settings",
        category="tenant_storage_settings_entitlements",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("provider"),
            _col("connection_status"),
        ),
        nullable_pre_tenant_semantics="Non-null UNIQUE tenant_id (legacy 1:1 mirror of tenant_storage_configs).",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants.",
        old_writer_compatibility="Root-only tenant FK; no cross-entity parent edges.",
        producers=("egp_db.repositories.admin_repo",),
        composite_unique_key_plan="Already UNIQUE(tenant_id).",
    ),
    TableInventoryEntry(
        table_name="tenant_storage_configs",
        category="tenant_storage_settings_entitlements",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("provider"),
            _col("connection_status"),
        ),
        nullable_pre_tenant_semantics="Non-null UNIQUE tenant_id (canonical 1:1 storage config).",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants.",
        old_writer_compatibility="Root-only tenant FK; no cross-entity parent edges.",
        producers=("egp_db.repositories.admin_repo",),
        composite_unique_key_plan="Already UNIQUE(tenant_id).",
    ),
    TableInventoryEntry(
        table_name="tenant_storage_credentials",
        category="tenant_storage_settings_entitlements",
        tenant_scope_model="direct_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=False,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("provider"),
            _col("encrypted_payload"),
        ),
        nullable_pre_tenant_semantics="Non-null tenant_id; UNIQUE(tenant_id, provider).",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants.",
        old_writer_compatibility="Root-only tenant FK; no cross-entity parent edges.",
        producers=("egp_db.repositories.admin_repo",),
        composite_unique_key_plan="Already UNIQUE(tenant_id, provider).",
    ),
    # --- 7. line_intake (3) ---
    TableInventoryEntry(
        table_name="payment_slips",
        category="line_intake",
        tenant_scope_model="nullable_pre_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=True,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id", True),
            _col("billing_record_id", True),
            _col("payment_request_id", True),
            _col("verification_status"),
            _col("verified_by_user_id", True),
        ),
        nullable_pre_tenant_semantics=(
            "Intentionally nullable tenant_id before operator/reference match: "
            "verification_status IN ('pending', 'rejected') with billing_record_id IS NULL "
            "and payment_request_id IS NULL is valid. Once matched/verifying/verified or "
            "linked to a billing_record/payment_request, tenant_id MUST be non-null and match."
        ),
        actor_identifiers=(
            ActorIdentifierSpec(
                column_name="verified_by_user_id",
                is_users_fk=False,
                semantics="External auth subject UUID (e.g. Supabase sub); migration 025 explicitly forbids a users(id) FK.",
            ),
        ),
        delete_semantics="ON DELETE CASCADE from tenants; ON DELETE SET NULL from billing_records and billing_payment_requests (column-scoped SET NULL in PR-2H1).",
        old_writer_compatibility="Preserve nullable unmatched pre-tenant intake; enforce composite FKs and linked-tenant CHECK in PR-2H1.",
        producers=(
            "egp_db.repositories.line_payment_repo",
            "apps/api/src/egp_api/services/line_slip_service.py",
        ),
        composite_unique_key_plan="Not referenced as composite parent.",
    ),
    TableInventoryEntry(
        table_name="line_payment_contexts",
        category="line_intake",
        tenant_scope_model="nullable_pre_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=True,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("tenant_id", True),
            _col("billing_record_id", True),
            _col("line_user_id"),
            _col("reference_code"),
        ),
        nullable_pre_tenant_semantics=(
            "Intentionally nullable tenant_id before billing record resolution. "
            "When billing_record_id IS NOT NULL, tenant_id MUST be non-null and match billing_records.tenant_id."
        ),
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants; ON DELETE SET NULL from billing_records (column-scoped SET NULL in PR-2H1).",
        old_writer_compatibility="Preserve nullable unmatched pre-tenant context rows; enforce composite FK in PR-2H1.",
        producers=("egp_db.repositories.line_payment_repo",),
        composite_unique_key_plan="Not referenced as composite parent.",
    ),
    TableInventoryEntry(
        table_name="line_admin_subscribers",
        category="line_intake",
        tenant_scope_model="nullable_pre_tenant",
        tenant_column="tenant_id",
        tenant_column_nullable=True,
        primary_key=("id",),
        required_columns=(_col("id"), _col("line_user_id"), _col("tenant_id", True)),
        nullable_pre_tenant_semantics="tenant_id IS NULL denotes a global/all-tenant operator LINE subscriber (intentional).",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from tenants.",
        old_writer_compatibility="Must NOT force tenant_id NOT NULL; global admin subscribers rely on NULL.",
        producers=("egp_db.repositories.line_payment_repo",),
        composite_unique_key_plan="Not referenced as composite parent.",
    ),
    # --- 8. inherited_tenant_children (4) ---
    TableInventoryEntry(
        table_name="crawl_profile_keywords",
        category="inherited_tenant_children",
        tenant_scope_model="inherited_single_parent",
        tenant_column=None,
        tenant_column_nullable=None,
        primary_key=("id",),
        required_columns=(_col("id"), _col("profile_id"), _col("keyword")),
        nullable_pre_tenant_semantics="Single-parent child of crawl_profiles; inherits tenant_id via profile_id.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from crawl_profiles.",
        old_writer_compatibility="Retain single-parent inherited-tenant design (no duplicate tenant_id column needed per PR-2F).",
        producers=("egp_db.repositories.profile_repo",),
        composite_unique_key_plan="Single-parent inherited; no expansion required.",
    ),
    TableInventoryEntry(
        table_name="project_aliases",
        category="inherited_tenant_children",
        tenant_scope_model="inherited_single_parent",
        tenant_column=None,
        tenant_column_nullable=None,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("project_id"),
            _col("alias_type"),
            _col("alias_value"),
        ),
        nullable_pre_tenant_semantics="Single-parent child of projects; inherits tenant_id via project_id.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from projects.",
        old_writer_compatibility="Retain single-parent inherited-tenant design (no duplicate tenant_id column needed per PR-2F).",
        producers=("egp_db.repositories.project_aliases",),
        composite_unique_key_plan="Single-parent inherited; no expansion required.",
    ),
    TableInventoryEntry(
        table_name="project_status_events",
        category="inherited_tenant_children",
        tenant_scope_model="inherited_multi_parent",
        tenant_column=None,
        tenant_column_nullable=None,
        primary_key=("id",),
        required_columns=(_col("id"), _col("project_id"), _col("run_id", True)),
        nullable_pre_tenant_semantics="Inherits tenant from project_id; optional unconstrained run_id references crawl_runs.",
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from projects; run_id currently has no SQL FK.",
        old_writer_compatibility="Multi-parent child: PR-2F must add nullable/backfilled tenant_id before composite FK (tenant_id, run_id) -> crawl_runs(tenant_id, id).",
        producers=(
            "egp_db.repositories.project_lifecycle",
            "egp_db.repositories.project_persistence",
        ),
        composite_unique_key_plan="Requires additive tenant_id expansion in PR-2F.",
    ),
    TableInventoryEntry(
        table_name="crawl_tasks",
        category="inherited_tenant_children",
        tenant_scope_model="inherited_multi_parent",
        tenant_column=None,
        tenant_column_nullable=None,
        primary_key=("id",),
        required_columns=(
            _col("id"),
            _col("run_id"),
            _col("project_id", True),
            _col("task_type"),
            _col("status"),
        ),
        nullable_pre_tenant_semantics=(
            "Inherits tenant from run_id -> crawl_runs.tenant_id; project_id is legitimately NULL "
            "for discovery tasks created before a project exists (discover.py)."
        ),
        actor_identifiers=(),
        delete_semantics="ON DELETE CASCADE from crawl_runs; NO ACTION from projects.",
        old_writer_compatibility="Multi-parent child: PR-2F must add nullable/backfilled tenant_id before composite FKs to crawl_runs, projects, and capture_completion_operations.task_id.",
        producers=("egp_db.repositories.run_repo",),
        composite_unique_key_plan="Requires additive tenant_id + UNIQUE(tenant_id, id) expansion in PR-2F.",
    ),
    # --- 9. global_operational (4) ---
    TableInventoryEntry(
        table_name="crawler_runtime_heartbeats",
        category="global_operational",
        tenant_scope_model="global_operational",
        tenant_column=None,
        tenant_column_nullable=None,
        primary_key=("agent_id",),
        required_columns=(
            _col("agent_id"),
            _col("runtime_mode"),
            _col("watcher_status"),
            _col("database_status"),
            _col("blocker_code", True),
            _col("profile_status"),
            _col("circuit_state"),
            _col("circuit_reset_at", True),
            _col("reported_at"),
            _col("updated_at"),
        ),
        nullable_pre_tenant_semantics="Intentionally global operational state (migration 033); MUST NOT carry tenant data.",
        actor_identifiers=(),
        delete_semantics="Global operational rows; no tenant cascade.",
        old_writer_compatibility="Must stay global non-tenant table.",
        producers=("egp_db.repositories.crawler_runtime_repo",),
        composite_unique_key_plan="Not applicable (global operational).",
        exact_allowed_columns=(
            "agent_id",
            "runtime_mode",
            "watcher_status",
            "database_status",
            "blocker_code",
            "profile_status",
            "circuit_state",
            "circuit_reset_at",
            "reported_at",
            "updated_at",
        ),
    ),
    TableInventoryEntry(
        table_name="crawler_agent_inbox_heartbeats",
        category="global_operational",
        tenant_scope_model="global_operational",
        tenant_column=None,
        tenant_column_nullable=None,
        primary_key=("processor_id",),
        required_columns=(
            _col("processor_id"),
            _col("status"),
            _col("backlog_depth"),
            _col("last_outcome"),
            _col("reported_at"),
            _col("updated_at"),
        ),
        nullable_pre_tenant_semantics="Intentionally global operational state (migration 035); MUST NOT carry tenant data.",
        actor_identifiers=(),
        delete_semantics="Global operational rows; no tenant cascade.",
        old_writer_compatibility="Must stay global non-tenant table.",
        producers=("egp_db.repositories.crawler_agent_repo",),
        composite_unique_key_plan="Not applicable (global operational).",
        exact_allowed_columns=(
            "processor_id",
            "status",
            "backlog_depth",
            "last_outcome",
            "reported_at",
            "updated_at",
        ),
    ),
    TableInventoryEntry(
        table_name="webhook_executor_heartbeats",
        category="global_operational",
        tenant_scope_model="global_operational",
        tenant_column=None,
        tenant_column_nullable=None,
        primary_key=("processor_id",),
        required_columns=(
            _col("processor_id"),
            _col("status"),
            _col("backlog_depth", True),
            _col("last_outcome"),
            _col("last_success_at", True),
            _col("last_error_at", True),
            _col("reported_at"),
            _col("updated_at"),
        ),
        nullable_pre_tenant_semantics="Intentionally global operational state (migration 044); MUST NOT carry tenant data.",
        actor_identifiers=(),
        delete_semantics="Global operational rows; no tenant cascade.",
        old_writer_compatibility="Must stay global non-tenant table.",
        producers=("egp_db.repositories.webhook_heartbeat_repo",),
        composite_unique_key_plan="Not applicable (global operational).",
        exact_allowed_columns=(
            "processor_id",
            "status",
            "backlog_depth",
            "last_outcome",
            "last_success_at",
            "last_error_at",
            "reported_at",
            "updated_at",
        ),
    ),
    TableInventoryEntry(
        table_name="schema_migrations",
        category="global_operational",
        tenant_scope_model="global_operational",
        tenant_column=None,
        tenant_column_nullable=None,
        primary_key=("version",),
        required_columns=(_col("version"), _col("applied_at"), _col("sha256", True)),
        nullable_pre_tenant_semantics="Global migration ledger managed by egp_db.migration_runner.",
        actor_identifiers=(),
        delete_semantics="Immutable migration ledger.",
        old_writer_compatibility="Global non-tenant table.",
        producers=("egp_db.migration_runner",),
        composite_unique_key_plan="Not applicable (global operational).",
    ),
)


# ---------------------------------------------------------------------------
# Inventory 2: All 86 declared physical foreign keys, composite unique keys,
# and partial unique indexes (through migration 041)
# ---------------------------------------------------------------------------


def _fk(
    name: str,
    src_table: str,
    src_cols: tuple[str, ...],
    tgt_table: str,
    tgt_cols: tuple[str, ...],
    delete_action: FkDeleteAction,
    *,
    delete_set_null_columns: tuple[str, ...] = (),
    deferrable: bool = False,
    initially_deferred: bool = False,
    is_tenant_root_fk: bool = False,
) -> PhysicalForeignKeySpec:
    return PhysicalForeignKeySpec(
        constraint_name=name,
        source_table=src_table,
        source_columns=src_cols,
        target_table=tgt_table,
        target_columns=tgt_cols,
        delete_action=delete_action,
        delete_set_null_columns=delete_set_null_columns,
        validated=True,
        deferrable=deferrable,
        initially_deferred=initially_deferred,
        is_tenant_root_fk=is_tenant_root_fk,
    )


PHYSICAL_FOREIGN_KEYS: tuple[PhysicalForeignKeySpec, ...] = (
    # account_action_tokens (2)
    _fk(
        "discovery_jobs_admitted_operator_fk",
        "discovery_jobs",
        ("tenant_id", "admitted_by_operator_id"),
        "operator_principals",
        ("tenant_id", "id"),
        "SET NULL",
        delete_set_null_columns=("admitted_by_operator_id",),
    ),
    # operator_principals (1)
    _fk(
        "operator_principals_tenant_id_fkey",
        "operator_principals",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # operator_authority_audit_events (3)
    _fk(
        "operator_authority_audit_events_tenant_id_fkey",
        "operator_authority_audit_events",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    _fk(
        "operator_authority_audit_principal_fk",
        "operator_authority_audit_events",
        ("tenant_id", "operator_principal_id"),
        "operator_principals",
        ("tenant_id", "id"),
        "SET NULL",
        delete_set_null_columns=("operator_principal_id",),
    ),
    _fk(
        "operator_authority_audit_job_fk",
        "operator_authority_audit_events",
        ("tenant_id", "discovery_job_id"),
        "discovery_jobs",
        ("tenant_id", "id"),
        "SET NULL",
        delete_set_null_columns=("discovery_job_id",),
    ),
    _fk(
        "account_action_tokens_tenant_id_fkey",
        "account_action_tokens",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    _fk(
        "account_action_tokens_user_id_fkey",
        "account_action_tokens",
        ("user_id",),
        "users",
        ("id",),
        "CASCADE",
    ),
    # audit_log_events (3)
    _fk(
        "audit_log_events_document_id_fkey",
        "audit_log_events",
        ("document_id",),
        "documents",
        ("id",),
        "SET NULL",
    ),
    _fk(
        "audit_log_events_project_id_fkey",
        "audit_log_events",
        ("project_id",),
        "projects",
        ("id",),
        "SET NULL",
    ),
    _fk(
        "audit_log_events_tenant_id_fkey",
        "audit_log_events",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # billing_events (3)
    _fk(
        "billing_events_billing_record_id_fkey",
        "billing_events",
        ("billing_record_id",),
        "billing_records",
        ("id",),
        "CASCADE",
    ),
    _fk(
        "billing_events_payment_id_fkey",
        "billing_events",
        ("payment_id",),
        "billing_payments",
        ("id",),
        "SET NULL",
    ),
    _fk(
        "billing_events_tenant_id_fkey",
        "billing_events",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # billing_payment_requests (2)
    _fk(
        "billing_payment_requests_billing_record_id_fkey",
        "billing_payment_requests",
        ("billing_record_id",),
        "billing_records",
        ("id",),
        "CASCADE",
    ),
    _fk(
        "billing_payment_requests_tenant_id_fkey",
        "billing_payment_requests",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # billing_payments (2)
    _fk(
        "billing_payments_billing_record_id_fkey",
        "billing_payments",
        ("billing_record_id",),
        "billing_records",
        ("id",),
        "CASCADE",
    ),
    _fk(
        "billing_payments_tenant_id_fkey",
        "billing_payments",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # billing_provider_events (2)
    _fk(
        "billing_provider_events_payment_request_id_fkey",
        "billing_provider_events",
        ("payment_request_id",),
        "billing_payment_requests",
        ("id",),
        "CASCADE",
    ),
    _fk(
        "billing_provider_events_tenant_id_fkey",
        "billing_provider_events",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # billing_records (2)
    _fk(
        "billing_records_tenant_id_fkey",
        "billing_records",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    _fk(
        "billing_records_upgrade_from_subscription_id_fkey",
        "billing_records",
        ("upgrade_from_subscription_id",),
        "billing_subscriptions",
        ("id",),
        "SET NULL",
    ),
    # billing_subscriptions (3)
    _fk(
        "billing_subscriptions_activated_by_payment_id_fkey",
        "billing_subscriptions",
        ("activated_by_payment_id",),
        "billing_payments",
        ("id",),
        "SET NULL",
    ),
    _fk(
        "billing_subscriptions_billing_record_id_fkey",
        "billing_subscriptions",
        ("billing_record_id",),
        "billing_records",
        ("id",),
        "CASCADE",
    ),
    _fk(
        "billing_subscriptions_tenant_id_fkey",
        "billing_subscriptions",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # capture_completion_bindings (3)
    _fk(
        "capture_completion_bindings_document_fkey",
        "capture_completion_bindings",
        ("tenant_id", "project_id", "document_id"),
        "documents",
        ("tenant_id", "project_id", "id"),
        "NO ACTION",
        deferrable=True,
        initially_deferred=True,
    ),
    _fk(
        "capture_completion_bindings_operation_fkey",
        "capture_completion_bindings",
        ("tenant_id", "project_id", "operation_id"),
        "capture_completion_operations",
        ("tenant_id", "project_id", "id"),
        "CASCADE",
    ),
    _fk(
        "capture_completion_bindings_tenant_id_fkey",
        "capture_completion_bindings",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # capture_completion_operations (3)
    _fk(
        "capture_completion_operations_tenant_id_fkey",
        "capture_completion_operations",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    _fk(
        "capture_completion_ops_tenant_project_fkey",
        "capture_completion_operations",
        ("tenant_id", "project_id"),
        "projects",
        ("tenant_id", "id"),
        "CASCADE",
    ),
    _fk(
        "capture_completion_ops_tenant_run_fkey",
        "capture_completion_operations",
        ("tenant_id", "run_id"),
        "crawl_runs",
        ("tenant_id", "id"),
        "NO ACTION",
    ),
    # crawl_profile_keywords (1)
    _fk(
        "crawl_profile_keywords_profile_id_fkey",
        "crawl_profile_keywords",
        ("profile_id",),
        "crawl_profiles",
        ("id",),
        "CASCADE",
    ),
    # crawl_profiles (1)
    _fk(
        "crawl_profiles_tenant_id_fkey",
        "crawl_profiles",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # crawl_runs (4)
    _fk(
        "crawl_runs_discovery_job_id_fkey",
        "crawl_runs",
        ("discovery_job_id",),
        "discovery_jobs",
        ("id",),
        "SET NULL",
    ),
    _fk(
        "crawl_runs_profile_id_fkey",
        "crawl_runs",
        ("profile_id",),
        "crawl_profiles",
        ("id",),
        "NO ACTION",
    ),
    _fk(
        "crawl_runs_recrawl_request_id_fkey",
        "crawl_runs",
        ("recrawl_request_id",),
        "recrawl_requests",
        ("id",),
        "SET NULL",
    ),
    _fk(
        "crawl_runs_tenant_id_fkey",
        "crawl_runs",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # crawl_tasks (2)
    _fk(
        "crawl_tasks_project_id_fkey",
        "crawl_tasks",
        ("project_id",),
        "projects",
        ("id",),
        "NO ACTION",
    ),
    _fk(
        "crawl_tasks_run_id_fkey",
        "crawl_tasks",
        ("run_id",),
        "crawl_runs",
        ("id",),
        "CASCADE",
    ),
    # crawler_agent_results (2)
    _fk(
        "crawler_agent_results_job_fk",
        "crawler_agent_results",
        ("tenant_id", "job_id"),
        "discovery_jobs",
        ("tenant_id", "id"),
        "CASCADE",
    ),
    _fk(
        "crawler_agent_results_tenant_id_fkey",
        "crawler_agent_results",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # discovery_candidate_attempts (3)
    _fk(
        "dca_tenant_project_fkey",
        "discovery_candidate_attempts",
        ("tenant_id", "project_id"),
        "projects",
        ("tenant_id", "id"),
        "NO ACTION",
    ),
    _fk(
        "dca_tenant_run_fkey",
        "discovery_candidate_attempts",
        ("tenant_id", "run_id"),
        "crawl_runs",
        ("tenant_id", "id"),
        "CASCADE",
    ),
    _fk(
        "discovery_candidate_attempts_tenant_id_fkey",
        "discovery_candidate_attempts",
        ("tenant_id",),
        "tenants",
        ("id",),
        "NO ACTION",
        is_tenant_root_fk=True,
    ),
    # discovery_jobs (3)
    _fk(
        "discovery_jobs_profile_id_fkey",
        "discovery_jobs",
        ("profile_id",),
        "crawl_profiles",
        ("id",),
        "CASCADE",
    ),
    _fk(
        "discovery_jobs_recrawl_request_id_fkey",
        "discovery_jobs",
        ("recrawl_request_id",),
        "recrawl_requests",
        ("id",),
        "SET NULL",
    ),
    _fk(
        "discovery_jobs_tenant_id_fkey",
        "discovery_jobs",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # document_capture_attempts (3)
    _fk(
        "document_capture_attempts_project_id_fkey",
        "document_capture_attempts",
        ("project_id",),
        "projects",
        ("id",),
        "CASCADE",
    ),
    _fk(
        "document_capture_attempts_run_id_fkey",
        "document_capture_attempts",
        ("run_id",),
        "crawl_runs",
        ("id",),
        "SET NULL",
    ),
    _fk(
        "document_capture_attempts_tenant_id_fkey",
        "document_capture_attempts",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # document_diff_reviews (3)
    _fk(
        "document_diff_reviews_document_diff_id_fkey",
        "document_diff_reviews",
        ("document_diff_id",),
        "document_diffs",
        ("id",),
        "CASCADE",
    ),
    _fk(
        "document_diff_reviews_project_id_fkey",
        "document_diff_reviews",
        ("project_id",),
        "projects",
        ("id",),
        "CASCADE",
    ),
    _fk(
        "document_diff_reviews_tenant_id_fkey",
        "document_diff_reviews",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # document_diffs (4)
    _fk(
        "document_diffs_new_document_id_fkey",
        "document_diffs",
        ("new_document_id",),
        "documents",
        ("id",),
        "NO ACTION",
    ),
    _fk(
        "document_diffs_old_document_id_fkey",
        "document_diffs",
        ("old_document_id",),
        "documents",
        ("id",),
        "NO ACTION",
    ),
    _fk(
        "document_diffs_project_id_fkey",
        "document_diffs",
        ("project_id",),
        "projects",
        ("id",),
        "CASCADE",
    ),
    _fk(
        "document_diffs_tenant_id_fkey",
        "document_diffs",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # document_review_events (4)
    _fk(
        "document_review_events_document_diff_id_fkey",
        "document_review_events",
        ("document_diff_id",),
        "document_diffs",
        ("id",),
        "CASCADE",
    ),
    _fk(
        "document_review_events_project_id_fkey",
        "document_review_events",
        ("project_id",),
        "projects",
        ("id",),
        "CASCADE",
    ),
    _fk(
        "document_review_events_review_id_fkey",
        "document_review_events",
        ("review_id",),
        "document_diff_reviews",
        ("id",),
        "CASCADE",
    ),
    _fk(
        "document_review_events_tenant_id_fkey",
        "document_review_events",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # documents (3)
    _fk(
        "documents_project_id_fkey",
        "documents",
        ("project_id",),
        "projects",
        ("id",),
        "CASCADE",
    ),
    _fk(
        "documents_supersedes_document_id_fkey",
        "documents",
        ("supersedes_document_id",),
        "documents",
        ("id",),
        "NO ACTION",
    ),
    _fk(
        "documents_tenant_id_fkey",
        "documents",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # exports (2)
    _fk(
        "exports_requested_by_fkey",
        "exports",
        ("requested_by",),
        "users",
        ("id",),
        "NO ACTION",
    ),
    _fk(
        "exports_tenant_id_fkey",
        "exports",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # line_admin_subscribers (1)
    _fk(
        "line_admin_subscribers_tenant_id_fkey",
        "line_admin_subscribers",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # line_payment_contexts (2)
    _fk(
        "line_payment_contexts_billing_record_id_fkey",
        "line_payment_contexts",
        ("billing_record_id",),
        "billing_records",
        ("id",),
        "SET NULL",
    ),
    _fk(
        "line_payment_contexts_tenant_id_fkey",
        "line_payment_contexts",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # notification_preferences (2)
    _fk(
        "notification_preferences_tenant_id_fkey",
        "notification_preferences",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    _fk(
        "notification_preferences_user_id_fkey",
        "notification_preferences",
        ("user_id",),
        "users",
        ("id",),
        "CASCADE",
    ),
    # notifications (2)
    _fk(
        "notifications_project_id_fkey",
        "notifications",
        ("project_id",),
        "projects",
        ("id",),
        "NO ACTION",
    ),
    _fk(
        "notifications_tenant_id_fkey",
        "notifications",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # payment_slips (3)
    _fk(
        "payment_slips_billing_record_id_fkey",
        "payment_slips",
        ("billing_record_id",),
        "billing_records",
        ("id",),
        "SET NULL",
    ),
    _fk(
        "payment_slips_payment_request_id_fkey",
        "payment_slips",
        ("payment_request_id",),
        "billing_payment_requests",
        ("id",),
        "SET NULL",
    ),
    _fk(
        "payment_slips_tenant_id_fkey",
        "payment_slips",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # project_aliases (1)
    _fk(
        "project_aliases_project_id_fkey",
        "project_aliases",
        ("project_id",),
        "projects",
        ("id",),
        "CASCADE",
    ),
    # project_status_events (1)
    _fk(
        "project_status_events_project_id_fkey",
        "project_status_events",
        ("project_id",),
        "projects",
        ("id",),
        "CASCADE",
    ),
    # projects (1)
    _fk(
        "projects_tenant_id_fkey",
        "projects",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # recrawl_requests (1)
    _fk(
        "recrawl_requests_tenant_id_fkey",
        "recrawl_requests",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # tenant_entitlements (1)
    _fk(
        "tenant_entitlements_tenant_id_fkey",
        "tenant_entitlements",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # tenant_settings (1)
    _fk(
        "tenant_settings_tenant_id_fkey",
        "tenant_settings",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # tenant_storage_configs (1)
    _fk(
        "tenant_storage_configs_tenant_id_fkey",
        "tenant_storage_configs",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # tenant_storage_credentials (1)
    _fk(
        "tenant_storage_credentials_tenant_id_fkey",
        "tenant_storage_credentials",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # tenant_storage_settings (1)
    _fk(
        "tenant_storage_settings_tenant_id_fkey",
        "tenant_storage_settings",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # user_sessions (2)
    _fk(
        "user_sessions_tenant_id_fkey",
        "user_sessions",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    _fk(
        "user_sessions_user_id_fkey",
        "user_sessions",
        ("user_id",),
        "users",
        ("id",),
        "CASCADE",
    ),
    # users (1)
    _fk(
        "users_tenant_id_fkey",
        "users",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    # webhook_deliveries (3)
    _fk(
        "webhook_deliveries_notification_id_fkey",
        "webhook_deliveries",
        ("notification_id",),
        "notifications",
        ("id",),
        "CASCADE",
    ),
    _fk(
        "webhook_deliveries_tenant_id_fkey",
        "webhook_deliveries",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
    _fk(
        "webhook_deliveries_webhook_subscription_id_fkey",
        "webhook_deliveries",
        ("webhook_subscription_id",),
        "webhook_subscriptions",
        ("id",),
        "CASCADE",
    ),
    # webhook_subscriptions (1)
    _fk(
        "webhook_subscriptions_tenant_id_fkey",
        "webhook_subscriptions",
        ("tenant_id",),
        "tenants",
        ("id",),
        "CASCADE",
        is_tenant_root_fk=True,
    ),
)

COMPOSITE_PARENT_UNIQUE_KEYS: tuple[CompositeUniqueSpec, ...] = (
    CompositeUniqueSpec(
        "capture_completion_operations",
        "capture_completion_ops_tenant_project_id_uq",
        ("tenant_id", "project_id", "id"),
    ),
    CompositeUniqueSpec(
        "crawl_runs", "crawl_runs_tenant_id_id_key", ("tenant_id", "id")
    ),
    CompositeUniqueSpec(
        "discovery_jobs", "discovery_jobs_tenant_id_id_key", ("tenant_id", "id")
    ),
    CompositeUniqueSpec(
        "documents", "documents_tenant_project_id_uq", ("tenant_id", "project_id", "id")
    ),
    CompositeUniqueSpec(
        "operator_principals",
        "operator_principals_tenant_id_id_key",
        ("tenant_id", "id"),
    ),
    CompositeUniqueSpec("projects", "projects_tenant_id_id_key", ("tenant_id", "id")),
)

PARTIAL_UNIQUE_INDEXES: tuple[PartialUniqueIndexSpec, ...] = (
    PartialUniqueIndexSpec(
        "billing_records",
        "uq_billing_records_open_upgrade_per_subscription",
        ("tenant_id", "upgrade_from_subscription_id"),
    ),
    PartialUniqueIndexSpec(
        "document_capture_attempts",
        "idx_document_capture_attempts_operation_uq",
        ("tenant_id", "operation_id"),
    ),
    PartialUniqueIndexSpec(
        "documents",
        "uq_documents_current_version_per_slot",
        ("tenant_id", "project_id", "document_type", "document_phase"),
        predicate="is_current IS TRUE",
    ),
    PartialUniqueIndexSpec(
        "recrawl_requests",
        "idx_recrawl_requests_tenant_idempotency",
        ("tenant_id", "idempotency_key"),
    ),
)

# ---------------------------------------------------------------------------
# Inventory 3: All 62 tenant-integrity edges (cross-tenant, same-parent,
# pre-tenant state, and dangling logical references)
# ---------------------------------------------------------------------------

TENANT_INTEGRITY_EDGES: tuple[TenantIntegrityEdge, ...] = (
    # --- 1. auth_session_action (5) ---
    TenantIntegrityEdge(
        edge_id="discovery_jobs.admitted_by_operator_id->operator_principals",
        category="profile_job_run_request_candidate",
        predicate_kind="cross_tenant_ownership",
        source_table="discovery_jobs",
        source_columns=("tenant_id", "admitted_by_operator_id"),
        target_table="operator_principals",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL (admitted_by_operator_id)",
        classification="already_enforced",
        target_pr="none",
        old_writer_compatibility="Nullable additive column enforced via composite FK in migration 043.",
        count_sql=(
            "SELECT COUNT(*) FROM discovery_jobs dj "
            "LEFT JOIN operator_principals op "
            "ON op.id = dj.admitted_by_operator_id AND op.tenant_id = dj.tenant_id "
            "WHERE dj.admitted_by_operator_id IS NOT NULL AND op.id IS NULL"
        ),
        notes="Composite tenant FK enforced in migration 043.",
    ),
    TenantIntegrityEdge(
        edge_id="operator_authority_audit_events.operator_principal_id->operator_principals",
        category="auth_session_action",
        predicate_kind="cross_tenant_ownership",
        source_table="operator_authority_audit_events",
        source_columns=("tenant_id", "operator_principal_id"),
        target_table="operator_principals",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL (operator_principal_id)",
        classification="already_enforced",
        target_pr="none",
        old_writer_compatibility="Composite tenant FK enforced from migration 043.",
        count_sql=(
            "SELECT COUNT(*) FROM operator_authority_audit_events ev "
            "LEFT JOIN operator_principals op "
            "ON op.id = ev.operator_principal_id AND op.tenant_id = ev.tenant_id "
            "WHERE ev.operator_principal_id IS NOT NULL AND op.id IS NULL"
        ),
        notes="Composite tenant FK enforced in migration 043.",
    ),
    TenantIntegrityEdge(
        edge_id="operator_authority_audit_events.discovery_job_id->discovery_jobs",
        category="auth_session_action",
        predicate_kind="cross_tenant_ownership",
        source_table="operator_authority_audit_events",
        source_columns=("tenant_id", "discovery_job_id"),
        target_table="discovery_jobs",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL (discovery_job_id)",
        classification="already_enforced",
        target_pr="none",
        old_writer_compatibility="Composite tenant FK enforced from migration 043.",
        count_sql=(
            "SELECT COUNT(*) FROM operator_authority_audit_events ev "
            "LEFT JOIN discovery_jobs dj "
            "ON dj.id = ev.discovery_job_id AND dj.tenant_id = ev.tenant_id "
            "WHERE ev.discovery_job_id IS NOT NULL AND dj.id IS NULL"
        ),
        notes="Composite tenant FK enforced in migration 043.",
    ),
    TenantIntegrityEdge(
        edge_id="user_sessions.user_id->users",
        category="auth_session_action",
        predicate_kind="cross_tenant_ownership",
        source_table="user_sessions",
        source_columns=("tenant_id", "user_id"),
        target_table="users",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Existing columns support composite FK after UNIQUE(tenant_id, id) on users.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.user_sessions s "
            "JOIN public.users u ON u.id = s.user_id "
            "WHERE s.tenant_id <> u.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="account_action_tokens.user_id->users",
        category="auth_session_action",
        predicate_kind="cross_tenant_ownership",
        source_table="account_action_tokens",
        source_columns=("tenant_id", "user_id"),
        target_table="users",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Existing columns support composite FK after UNIQUE(tenant_id, id) on users.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.account_action_tokens t "
            "JOIN public.users u ON u.id = t.user_id "
            "WHERE t.tenant_id <> u.tenant_id"
        ),
    ),
    # --- 2. profile_job_run_request_candidate (8) ---
    TenantIntegrityEdge(
        edge_id="discovery_jobs.profile_id->crawl_profiles",
        category="profile_job_run_request_candidate",
        predicate_kind="cross_tenant_ownership",
        source_table="discovery_jobs",
        source_columns=("tenant_id", "profile_id"),
        target_table="crawl_profiles",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Existing columns support composite FK after UNIQUE(tenant_id, id) on crawl_profiles.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.discovery_jobs j "
            "JOIN public.crawl_profiles p ON p.id = j.profile_id "
            "WHERE j.tenant_id <> p.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="discovery_jobs.recrawl_request_id->recrawl_requests",
        category="profile_job_run_request_candidate",
        predicate_kind="cross_tenant_ownership",
        source_table="discovery_jobs",
        source_columns=("tenant_id", "recrawl_request_id"),
        target_table="recrawl_requests",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Requires PG15 column-scoped ON DELETE SET NULL (recrawl_request_id) so tenant_id stays NOT NULL.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.discovery_jobs j "
            "JOIN public.recrawl_requests r ON r.id = j.recrawl_request_id "
            "WHERE j.recrawl_request_id IS NOT NULL AND j.tenant_id <> r.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="crawl_runs.profile_id->crawl_profiles",
        category="profile_job_run_request_candidate",
        predicate_kind="cross_tenant_ownership",
        source_table="crawl_runs",
        source_columns=("tenant_id", "profile_id"),
        target_table="crawl_profiles",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="NO ACTION",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Existing columns support nullable composite FK (MATCH SIMPLE).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.crawl_runs r "
            "JOIN public.crawl_profiles p ON p.id = r.profile_id "
            "WHERE r.profile_id IS NOT NULL AND r.tenant_id <> p.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="crawl_runs.discovery_job_id->discovery_jobs",
        category="profile_job_run_request_candidate",
        predicate_kind="cross_tenant_ownership",
        source_table="crawl_runs",
        source_columns=("tenant_id", "discovery_job_id"),
        target_table="discovery_jobs",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Requires PG15 column-scoped ON DELETE SET NULL (discovery_job_id); parent UNIQUE already exists (034).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.crawl_runs r "
            "JOIN public.discovery_jobs j ON j.id = r.discovery_job_id "
            "WHERE r.discovery_job_id IS NOT NULL AND r.tenant_id <> j.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="crawl_runs.recrawl_request_id->recrawl_requests",
        category="profile_job_run_request_candidate",
        predicate_kind="cross_tenant_ownership",
        source_table="crawl_runs",
        source_columns=("tenant_id", "recrawl_request_id"),
        target_table="recrawl_requests",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Requires PG15 column-scoped ON DELETE SET NULL (recrawl_request_id).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.crawl_runs r "
            "JOIN public.recrawl_requests req ON req.id = r.recrawl_request_id "
            "WHERE r.recrawl_request_id IS NOT NULL AND r.tenant_id <> req.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="crawler_agent_results.job_id->discovery_jobs",
        category="profile_job_run_request_candidate",
        predicate_kind="cross_tenant_ownership",
        source_table="crawler_agent_results",
        source_columns=("tenant_id", "job_id"),
        target_table="discovery_jobs",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="already_enforced",
        target_pr="none",
        old_writer_compatibility="Enforced via crawler_agent_results_job_fk since migration 034.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.crawler_agent_results r "
            "JOIN public.discovery_jobs j ON j.id = r.job_id "
            "WHERE r.tenant_id <> j.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="discovery_candidate_attempts.run_id->crawl_runs",
        category="profile_job_run_request_candidate",
        predicate_kind="cross_tenant_ownership",
        source_table="discovery_candidate_attempts",
        source_columns=("tenant_id", "run_id"),
        target_table="crawl_runs",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="already_enforced",
        target_pr="none",
        old_writer_compatibility="Enforced via dca_tenant_run_fkey since migration 039.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.discovery_candidate_attempts a "
            "JOIN public.crawl_runs r ON r.id = a.run_id "
            "WHERE a.tenant_id <> r.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="discovery_candidate_attempts.project_id->projects",
        category="profile_job_run_request_candidate",
        predicate_kind="cross_tenant_ownership",
        source_table="discovery_candidate_attempts",
        source_columns=("tenant_id", "project_id"),
        target_table="projects",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="NO ACTION",
        classification="already_enforced",
        target_pr="none",
        old_writer_compatibility="Enforced via dca_tenant_project_fkey since migration 039.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.discovery_candidate_attempts a "
            "JOIN public.projects p ON p.id = a.project_id "
            "WHERE a.project_id IS NOT NULL AND a.tenant_id <> p.tenant_id"
        ),
    ),
    # --- 3. project_document_capture_diff_review (25) ---
    TenantIntegrityEdge(
        edge_id="projects.last_run_id->crawl_runs",
        category="project_document_capture_diff_review",
        predicate_kind="dangling_logical_reference",
        source_table="projects",
        source_columns=("tenant_id", "last_run_id"),
        target_table="crawl_runs",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=False,
        delete_action="NONE",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="No SQL FK today; requires PG15 column-scoped ON DELETE SET NULL (last_run_id) in PR-2F after audit cleanup.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.projects p "
            "LEFT JOIN public.crawl_runs r ON r.id = p.last_run_id "
            "WHERE p.last_run_id IS NOT NULL AND (r.id IS NULL OR p.tenant_id <> r.tenant_id)"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="documents.project_id->projects",
        category="project_document_capture_diff_review",
        predicate_kind="cross_tenant_ownership",
        source_table="documents",
        source_columns=("tenant_id", "project_id"),
        target_table="projects",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Parent UNIQUE(tenant_id, id) already exists on projects (039).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.documents d "
            "JOIN public.projects p ON p.id = d.project_id "
            "WHERE d.tenant_id <> p.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="documents.supersedes_document_id->documents",
        category="project_document_capture_diff_review",
        predicate_kind="cross_tenant_ownership",
        source_table="documents",
        source_columns=("tenant_id", "supersedes_document_id"),
        target_table="documents",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="NO ACTION",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Parent UNIQUE(tenant_id, project_id, id) already exists on documents (041).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.documents d "
            "JOIN public.documents prev ON prev.id = d.supersedes_document_id "
            "WHERE d.supersedes_document_id IS NOT NULL AND d.tenant_id <> prev.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="documents.supersedes_document_id->documents.same_project",
        category="project_document_capture_diff_review",
        predicate_kind="same_parent_agreement",
        source_table="documents",
        source_columns=("tenant_id", "project_id", "supersedes_document_id"),
        target_table="documents",
        target_columns=("tenant_id", "project_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="NO ACTION",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Same-project supersession enforced via (tenant_id, project_id, supersedes_document_id) -> documents(tenant_id, project_id, id).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.documents d "
            "JOIN public.documents prev ON prev.id = d.supersedes_document_id "
            "WHERE d.supersedes_document_id IS NOT NULL "
            "AND d.tenant_id = prev.tenant_id AND d.project_id <> prev.project_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="document_diffs.project_id->projects",
        category="project_document_capture_diff_review",
        predicate_kind="cross_tenant_ownership",
        source_table="document_diffs",
        source_columns=("tenant_id", "project_id"),
        target_table="projects",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Parent UNIQUE(tenant_id, id) already exists on projects (039).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.document_diffs dd "
            "JOIN public.projects p ON p.id = dd.project_id "
            "WHERE dd.tenant_id <> p.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="document_diffs.old_document_id->documents",
        category="project_document_capture_diff_review",
        predicate_kind="cross_tenant_ownership",
        source_table="document_diffs",
        source_columns=("tenant_id", "old_document_id"),
        target_table="documents",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="NO ACTION",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Parent UNIQUE(tenant_id, project_id, id) already exists on documents (041).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.document_diffs dd "
            "JOIN public.documents d ON d.id = dd.old_document_id "
            "WHERE dd.tenant_id <> d.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="document_diffs.old_document_id->documents.same_project",
        category="project_document_capture_diff_review",
        predicate_kind="same_parent_agreement",
        source_table="document_diffs",
        source_columns=("tenant_id", "project_id", "old_document_id"),
        target_table="documents",
        target_columns=("tenant_id", "project_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="NO ACTION",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Enforceable via (tenant_id, project_id, old_document_id) -> documents(tenant_id, project_id, id).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.document_diffs dd "
            "JOIN public.documents d ON d.id = dd.old_document_id "
            "WHERE dd.tenant_id = d.tenant_id AND dd.project_id <> d.project_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="document_diffs.new_document_id->documents",
        category="project_document_capture_diff_review",
        predicate_kind="cross_tenant_ownership",
        source_table="document_diffs",
        source_columns=("tenant_id", "new_document_id"),
        target_table="documents",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="NO ACTION",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Parent UNIQUE(tenant_id, project_id, id) already exists on documents (041).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.document_diffs dd "
            "JOIN public.documents d ON d.id = dd.new_document_id "
            "WHERE dd.tenant_id <> d.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="document_diffs.new_document_id->documents.same_project",
        category="project_document_capture_diff_review",
        predicate_kind="same_parent_agreement",
        source_table="document_diffs",
        source_columns=("tenant_id", "project_id", "new_document_id"),
        target_table="documents",
        target_columns=("tenant_id", "project_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="NO ACTION",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Enforceable via (tenant_id, project_id, new_document_id) -> documents(tenant_id, project_id, id).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.document_diffs dd "
            "JOIN public.documents d ON d.id = dd.new_document_id "
            "WHERE dd.tenant_id = d.tenant_id AND dd.project_id <> d.project_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="document_diff_reviews.project_id->projects",
        category="project_document_capture_diff_review",
        predicate_kind="cross_tenant_ownership",
        source_table="document_diff_reviews",
        source_columns=("tenant_id", "project_id"),
        target_table="projects",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Parent UNIQUE(tenant_id, id) already exists on projects (039).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.document_diff_reviews r "
            "JOIN public.projects p ON p.id = r.project_id "
            "WHERE r.tenant_id <> p.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="document_diff_reviews.document_diff_id->document_diffs",
        category="project_document_capture_diff_review",
        predicate_kind="cross_tenant_ownership",
        source_table="document_diff_reviews",
        source_columns=("tenant_id", "document_diff_id"),
        target_table="document_diffs",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Add UNIQUE(tenant_id, project_id, id) on document_diffs in PR-2F.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.document_diff_reviews r "
            "JOIN public.document_diffs dd ON dd.id = r.document_diff_id "
            "WHERE r.tenant_id <> dd.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="document_diff_reviews.document_diff_id->document_diffs.same_project",
        category="project_document_capture_diff_review",
        predicate_kind="same_parent_agreement",
        source_table="document_diff_reviews",
        source_columns=("tenant_id", "project_id", "document_diff_id"),
        target_table="document_diffs",
        target_columns=("tenant_id", "project_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Enforceable via (tenant_id, project_id, document_diff_id) -> document_diffs(tenant_id, project_id, id).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.document_diff_reviews r "
            "JOIN public.document_diffs dd ON dd.id = r.document_diff_id "
            "WHERE r.tenant_id = dd.tenant_id AND r.project_id <> dd.project_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="document_review_events.project_id->projects",
        category="project_document_capture_diff_review",
        predicate_kind="cross_tenant_ownership",
        source_table="document_review_events",
        source_columns=("tenant_id", "project_id"),
        target_table="projects",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Parent UNIQUE(tenant_id, id) already exists on projects (039).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.document_review_events e "
            "JOIN public.projects p ON p.id = e.project_id "
            "WHERE e.tenant_id <> p.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="document_review_events.review_id->document_diff_reviews",
        category="project_document_capture_diff_review",
        predicate_kind="cross_tenant_ownership",
        source_table="document_review_events",
        source_columns=("tenant_id", "review_id"),
        target_table="document_diff_reviews",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Add UNIQUE(tenant_id, project_id, document_diff_id, id) on document_diff_reviews in PR-2F.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.document_review_events e "
            "JOIN public.document_diff_reviews r ON r.id = e.review_id "
            "WHERE e.tenant_id <> r.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="document_review_events.review_id->document_diff_reviews.same_project_diff",
        category="project_document_capture_diff_review",
        predicate_kind="same_parent_agreement",
        source_table="document_review_events",
        source_columns=("tenant_id", "project_id", "document_diff_id", "review_id"),
        target_table="document_diff_reviews",
        target_columns=("tenant_id", "project_id", "document_diff_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Enforceable via composite FK on (tenant_id, project_id, document_diff_id, review_id).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.document_review_events e "
            "JOIN public.document_diff_reviews r ON r.id = e.review_id "
            "WHERE e.tenant_id = r.tenant_id "
            "AND (e.project_id <> r.project_id OR e.document_diff_id <> r.document_diff_id)"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="document_review_events.document_diff_id->document_diffs",
        category="project_document_capture_diff_review",
        predicate_kind="cross_tenant_ownership",
        source_table="document_review_events",
        source_columns=("tenant_id", "document_diff_id"),
        target_table="document_diffs",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Existing columns support composite FK in PR-2F.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.document_review_events e "
            "JOIN public.document_diffs dd ON dd.id = e.document_diff_id "
            "WHERE e.tenant_id <> dd.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="document_review_events.document_diff_id->document_diffs.same_project",
        category="project_document_capture_diff_review",
        predicate_kind="same_parent_agreement",
        source_table="document_review_events",
        source_columns=("tenant_id", "project_id", "document_diff_id"),
        target_table="document_diffs",
        target_columns=("tenant_id", "project_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Enforceable via (tenant_id, project_id, document_diff_id) -> document_diffs(tenant_id, project_id, id).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.document_review_events e "
            "JOIN public.document_diffs dd ON dd.id = e.document_diff_id "
            "WHERE e.tenant_id = dd.tenant_id AND e.project_id <> dd.project_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="document_capture_attempts.project_id->projects",
        category="project_document_capture_diff_review",
        predicate_kind="cross_tenant_ownership",
        source_table="document_capture_attempts",
        source_columns=("tenant_id", "project_id"),
        target_table="projects",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Parent UNIQUE(tenant_id, id) already exists on projects (039).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.document_capture_attempts a "
            "JOIN public.projects p ON p.id = a.project_id "
            "WHERE a.tenant_id <> p.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="document_capture_attempts.run_id->crawl_runs",
        category="project_document_capture_diff_review",
        predicate_kind="cross_tenant_ownership",
        source_table="document_capture_attempts",
        source_columns=("tenant_id", "run_id"),
        target_table="crawl_runs",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Requires PG15 column-scoped ON DELETE SET NULL (run_id); parent UNIQUE exists (039).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.document_capture_attempts a "
            "JOIN public.crawl_runs r ON r.id = a.run_id "
            "WHERE a.run_id IS NOT NULL AND a.tenant_id <> r.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="document_capture_attempts.operation_id->capture_completion_operations",
        category="project_document_capture_diff_review",
        predicate_kind="dangling_logical_reference",
        source_table="document_capture_attempts",
        source_columns=("tenant_id", "project_id", "operation_id"),
        target_table="capture_completion_operations",
        target_columns=("tenant_id", "project_id", "id"),
        nullable=True,
        has_sql_fk=False,
        delete_action="NONE",
        classification="existing_column_only",
        target_pr="PR-2F",
        old_writer_compatibility="Migration 041 added operation_id + partial unique index without FK; enforce via PG15 column-scoped ON DELETE SET NULL (operation_id) against capture_completion_ops_tenant_project_id_uq.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.document_capture_attempts a "
            "LEFT JOIN public.capture_completion_operations o ON o.id = a.operation_id "
            "WHERE a.operation_id IS NOT NULL "
            "AND (o.id IS NULL OR a.tenant_id <> o.tenant_id OR a.project_id <> o.project_id)"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="capture_completion_operations.project_id->projects",
        category="project_document_capture_diff_review",
        predicate_kind="cross_tenant_ownership",
        source_table="capture_completion_operations",
        source_columns=("tenant_id", "project_id"),
        target_table="projects",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="already_enforced",
        target_pr="none",
        old_writer_compatibility="Enforced via capture_completion_ops_tenant_project_fkey since migration 041.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.capture_completion_operations o "
            "JOIN public.projects p ON p.id = o.project_id "
            "WHERE o.tenant_id <> p.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="capture_completion_operations.run_id->crawl_runs",
        category="project_document_capture_diff_review",
        predicate_kind="cross_tenant_ownership",
        source_table="capture_completion_operations",
        source_columns=("tenant_id", "run_id"),
        target_table="crawl_runs",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="NO ACTION",
        classification="already_enforced",
        target_pr="none",
        old_writer_compatibility="Enforced via capture_completion_ops_tenant_run_fkey since migration 041.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.capture_completion_operations o "
            "JOIN public.crawl_runs r ON r.id = o.run_id "
            "WHERE o.run_id IS NOT NULL AND o.tenant_id <> r.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="capture_completion_operations.task_id->crawl_tasks",
        category="project_document_capture_diff_review",
        predicate_kind="dangling_logical_reference",
        source_table="capture_completion_operations",
        source_columns=("tenant_id", "task_id"),
        target_table="crawl_tasks",
        target_columns=("id",),
        nullable=True,
        has_sql_fk=False,
        delete_action="NONE",
        classification="requires_expansion",
        target_pr="PR-2F",
        old_writer_compatibility="crawl_tasks lacks tenant_id today; resolves tenancy via crawl_tasks.run_id -> crawl_runs.tenant_id and allows discovery crawl_tasks with project_id IS NULL.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.capture_completion_operations o "
            "LEFT JOIN public.crawl_tasks t ON t.id = o.task_id "
            "LEFT JOIN public.crawl_runs r ON r.id = t.run_id "
            "WHERE o.task_id IS NOT NULL AND ("
            "  t.id IS NULL OR r.id IS NULL "
            "  OR o.tenant_id <> r.tenant_id "
            "  OR (o.run_id IS NOT NULL AND o.run_id <> t.run_id) "
            "  OR (t.project_id IS NOT NULL AND o.project_id <> t.project_id)"
            ")"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="capture_completion_bindings.operation_id->capture_completion_operations",
        category="project_document_capture_diff_review",
        predicate_kind="cross_tenant_ownership",
        source_table="capture_completion_bindings",
        source_columns=("tenant_id", "project_id", "operation_id"),
        target_table="capture_completion_operations",
        target_columns=("tenant_id", "project_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="already_enforced",
        target_pr="none",
        old_writer_compatibility="Enforced via capture_completion_bindings_operation_fkey since migration 041.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.capture_completion_bindings b "
            "JOIN public.capture_completion_operations o ON o.id = b.operation_id "
            "WHERE b.tenant_id <> o.tenant_id OR b.project_id <> o.project_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="capture_completion_bindings.document_id->documents",
        category="project_document_capture_diff_review",
        predicate_kind="cross_tenant_ownership",
        source_table="capture_completion_bindings",
        source_columns=("tenant_id", "project_id", "document_id"),
        target_table="documents",
        target_columns=("tenant_id", "project_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="NO ACTION",
        classification="already_enforced",
        target_pr="none",
        old_writer_compatibility="Enforced via DEFERRABLE INITIALLY DEFERRED capture_completion_bindings_document_fkey since migration 041.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.capture_completion_bindings b "
            "JOIN public.documents d ON d.id = b.document_id "
            "WHERE b.document_id IS NOT NULL "
            "AND (b.tenant_id <> d.tenant_id OR b.project_id <> d.project_id)"
        ),
    ),
    # --- 4. notification_webhook (10) ---
    TenantIntegrityEdge(
        edge_id="notifications.project_id->projects",
        category="notification_webhook",
        predicate_kind="cross_tenant_ownership",
        source_table="notifications",
        source_columns=("tenant_id", "project_id"),
        target_table="projects",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="NO ACTION",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Parent UNIQUE(tenant_id, id) already exists on projects (039).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.notifications n "
            "JOIN public.projects p ON p.id = n.project_id "
            "WHERE n.project_id IS NOT NULL AND n.tenant_id <> p.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="notification_preferences.user_id->users",
        category="notification_webhook",
        predicate_kind="cross_tenant_ownership",
        source_table="notification_preferences",
        source_columns=("tenant_id", "user_id"),
        target_table="users",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Existing columns support composite FK after UNIQUE(tenant_id, id) on users.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.notification_preferences np "
            "JOIN public.users u ON u.id = np.user_id "
            "WHERE np.tenant_id <> u.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="webhook_deliveries.webhook_subscription_id->webhook_subscriptions",
        category="notification_webhook",
        predicate_kind="cross_tenant_ownership",
        source_table="webhook_deliveries",
        source_columns=("tenant_id", "webhook_subscription_id"),
        target_table="webhook_subscriptions",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Add UNIQUE(tenant_id, id) on webhook_subscriptions in PR-2H1.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.webhook_deliveries wd "
            "JOIN public.webhook_subscriptions ws ON ws.id = wd.webhook_subscription_id "
            "WHERE wd.tenant_id <> ws.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="webhook_deliveries.notification_id->notifications",
        category="notification_webhook",
        predicate_kind="cross_tenant_ownership",
        source_table="webhook_deliveries",
        source_columns=("tenant_id", "notification_id"),
        target_table="notifications",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Add UNIQUE(tenant_id, id) on notifications in PR-2H1.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.webhook_deliveries wd "
            "JOIN public.notifications n ON n.id = wd.notification_id "
            "WHERE wd.tenant_id <> n.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="webhook_deliveries.project_id->projects",
        category="notification_webhook",
        predicate_kind="dangling_logical_reference",
        source_table="webhook_deliveries",
        source_columns=("tenant_id", "project_id"),
        target_table="projects",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=False,
        delete_action="NONE",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="No SQL FK today; enforceable with PG15 column-scoped ON DELETE SET NULL (project_id).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.webhook_deliveries wd "
            "LEFT JOIN public.projects p ON p.id = wd.project_id "
            "WHERE wd.project_id IS NOT NULL AND (p.id IS NULL OR wd.tenant_id <> p.tenant_id)"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="audit_log_events.project_id->projects",
        category="notification_webhook",
        predicate_kind="cross_tenant_ownership",
        source_table="audit_log_events",
        source_columns=("tenant_id", "project_id"),
        target_table="projects",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Requires PG15 column-scoped ON DELETE SET NULL (project_id).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.audit_log_events e "
            "JOIN public.projects p ON p.id = e.project_id "
            "WHERE e.project_id IS NOT NULL AND e.tenant_id <> p.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="audit_log_events.document_id->documents",
        category="notification_webhook",
        predicate_kind="cross_tenant_ownership",
        source_table="audit_log_events",
        source_columns=("tenant_id", "document_id"),
        target_table="documents",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Requires PG15 column-scoped ON DELETE SET NULL (document_id) and UNIQUE(tenant_id, id) on documents.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.audit_log_events e "
            "JOIN public.documents d ON d.id = e.document_id "
            "WHERE e.document_id IS NOT NULL AND e.tenant_id <> d.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="audit_log_events.document_id->documents.same_project",
        category="notification_webhook",
        predicate_kind="same_parent_agreement",
        source_table="audit_log_events",
        source_columns=("tenant_id", "project_id", "document_id"),
        target_table="documents",
        target_columns=("tenant_id", "project_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="When both project_id and document_id are populated, they must belong to the same project.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.audit_log_events e "
            "JOIN public.documents d ON d.id = e.document_id "
            "WHERE e.project_id IS NOT NULL AND e.document_id IS NOT NULL "
            "AND e.tenant_id = d.tenant_id AND e.project_id <> d.project_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="audit_log_events.entity_id->polymorphic_owner",
        category="notification_webhook",
        predicate_kind="cross_tenant_ownership",
        source_table="audit_log_events",
        source_columns=("tenant_id", "entity_type", "entity_id"),
        target_table="polymorphic",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=False,
        delete_action="NONE",
        classification="requires_expansion",
        target_pr="PR-2H1",
        old_writer_compatibility="Polymorphic discriminator cannot use a single SQL FK; checks live target ownership across project/document/document_review/billing_record/user/webhook/tenant_settings/tenant_storage_settings while tolerating historical deleted targets.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.audit_log_events e "
            "LEFT JOIN public.projects p ON e.entity_type = 'project' AND p.id = e.entity_id "
            "LEFT JOIN public.documents d ON e.entity_type = 'document' AND d.id = e.entity_id "
            "LEFT JOIN public.document_diff_reviews r ON e.entity_type = 'document_review' AND r.id = e.entity_id "
            "LEFT JOIN public.billing_records br ON e.entity_type = 'billing_record' AND br.id = e.entity_id "
            "LEFT JOIN public.users u ON e.entity_type = 'user' AND u.id = e.entity_id "
            "LEFT JOIN public.webhook_subscriptions ws ON e.entity_type = 'webhook' AND ws.id = e.entity_id "
            "WHERE (e.entity_type = 'project' AND p.id IS NOT NULL AND p.tenant_id <> e.tenant_id) "
            "   OR (e.entity_type = 'document' AND d.id IS NOT NULL AND d.tenant_id <> e.tenant_id) "
            "   OR (e.entity_type = 'document_review' AND r.id IS NOT NULL AND r.tenant_id <> e.tenant_id) "
            "   OR (e.entity_type = 'billing_record' AND br.id IS NOT NULL AND br.tenant_id <> e.tenant_id) "
            "   OR (e.entity_type = 'user' AND u.id IS NOT NULL AND u.tenant_id <> e.tenant_id) "
            "   OR (e.entity_type = 'webhook' AND ws.id IS NOT NULL AND ws.tenant_id <> e.tenant_id) "
            "   OR (e.entity_type IN ('tenant_settings', 'tenant_storage_settings') AND e.entity_id <> e.tenant_id) "
            "   OR e.entity_type NOT IN ("
            "'project', 'document', 'document_review', 'billing_record', "
            "'user', 'webhook', 'tenant_settings', 'tenant_storage_settings')"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="exports.requested_by->users",
        category="notification_webhook",
        predicate_kind="cross_tenant_ownership",
        source_table="exports",
        source_columns=("tenant_id", "requested_by"),
        target_table="users",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="NO ACTION",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Existing columns support nullable composite FK after UNIQUE(tenant_id, id) on users.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.exports ex "
            "JOIN public.users u ON u.id = ex.requested_by "
            "WHERE ex.requested_by IS NOT NULL AND ex.tenant_id <> u.tenant_id"
        ),
    ),
    # --- 5. billing_payment_subscription_event (10) ---
    TenantIntegrityEdge(
        edge_id="billing_records.upgrade_from_subscription_id->billing_subscriptions",
        category="billing_payment_subscription_event",
        predicate_kind="cross_tenant_ownership",
        source_table="billing_records",
        source_columns=("tenant_id", "upgrade_from_subscription_id"),
        target_table="billing_subscriptions",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Requires PG15 column-scoped ON DELETE SET NULL (upgrade_from_subscription_id) and UNIQUE(tenant_id, id) on billing_subscriptions.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.billing_records br "
            "JOIN public.billing_subscriptions bs ON bs.id = br.upgrade_from_subscription_id "
            "WHERE br.upgrade_from_subscription_id IS NOT NULL AND br.tenant_id <> bs.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="billing_payments.billing_record_id->billing_records",
        category="billing_payment_subscription_event",
        predicate_kind="cross_tenant_ownership",
        source_table="billing_payments",
        source_columns=("tenant_id", "billing_record_id"),
        target_table="billing_records",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Add UNIQUE(tenant_id, id) on billing_records in PR-2H1.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.billing_payments bp "
            "JOIN public.billing_records br ON br.id = bp.billing_record_id "
            "WHERE bp.tenant_id <> br.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="billing_events.billing_record_id->billing_records",
        category="billing_payment_subscription_event",
        predicate_kind="cross_tenant_ownership",
        source_table="billing_events",
        source_columns=("tenant_id", "billing_record_id"),
        target_table="billing_records",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Existing columns support composite FK in PR-2H1.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.billing_events be "
            "JOIN public.billing_records br ON br.id = be.billing_record_id "
            "WHERE be.tenant_id <> br.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="billing_events.payment_id->billing_payments",
        category="billing_payment_subscription_event",
        predicate_kind="cross_tenant_ownership",
        source_table="billing_events",
        source_columns=("tenant_id", "payment_id"),
        target_table="billing_payments",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Requires PG15 column-scoped ON DELETE SET NULL (payment_id).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.billing_events be "
            "JOIN public.billing_payments bp ON bp.id = be.payment_id "
            "WHERE be.payment_id IS NOT NULL AND be.tenant_id <> bp.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="billing_events.payment_id->billing_payments.same_record",
        category="billing_payment_subscription_event",
        predicate_kind="same_parent_agreement",
        source_table="billing_events",
        source_columns=("tenant_id", "billing_record_id", "payment_id"),
        target_table="billing_payments",
        target_columns=("tenant_id", "billing_record_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Enforceable via (tenant_id, billing_record_id, payment_id) -> billing_payments(tenant_id, billing_record_id, id) with PG15 column-scoped SET NULL (payment_id).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.billing_events be "
            "JOIN public.billing_payments bp ON bp.id = be.payment_id "
            "WHERE be.payment_id IS NOT NULL "
            "AND be.tenant_id = bp.tenant_id AND be.billing_record_id <> bp.billing_record_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="billing_subscriptions.billing_record_id->billing_records",
        category="billing_payment_subscription_event",
        predicate_kind="cross_tenant_ownership",
        source_table="billing_subscriptions",
        source_columns=("tenant_id", "billing_record_id"),
        target_table="billing_records",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Existing columns support composite FK in PR-2H1.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.billing_subscriptions bs "
            "JOIN public.billing_records br ON br.id = bs.billing_record_id "
            "WHERE bs.tenant_id <> br.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="billing_subscriptions.activated_by_payment_id->billing_payments",
        category="billing_payment_subscription_event",
        predicate_kind="cross_tenant_ownership",
        source_table="billing_subscriptions",
        source_columns=("tenant_id", "activated_by_payment_id"),
        target_table="billing_payments",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Requires PG15 column-scoped ON DELETE SET NULL (activated_by_payment_id).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.billing_subscriptions bs "
            "JOIN public.billing_payments bp ON bp.id = bs.activated_by_payment_id "
            "WHERE bs.activated_by_payment_id IS NOT NULL AND bs.tenant_id <> bp.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="billing_subscriptions.activated_by_payment_id->billing_payments.same_record",
        category="billing_payment_subscription_event",
        predicate_kind="same_parent_agreement",
        source_table="billing_subscriptions",
        source_columns=("tenant_id", "billing_record_id", "activated_by_payment_id"),
        target_table="billing_payments",
        target_columns=("tenant_id", "billing_record_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Enforceable via (tenant_id, billing_record_id, activated_by_payment_id) -> billing_payments(tenant_id, billing_record_id, id).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.billing_subscriptions bs "
            "JOIN public.billing_payments bp ON bp.id = bs.activated_by_payment_id "
            "WHERE bs.activated_by_payment_id IS NOT NULL "
            "AND bs.tenant_id = bp.tenant_id AND bs.billing_record_id <> bp.billing_record_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="billing_payment_requests.billing_record_id->billing_records",
        category="billing_payment_subscription_event",
        predicate_kind="cross_tenant_ownership",
        source_table="billing_payment_requests",
        source_columns=("tenant_id", "billing_record_id"),
        target_table="billing_records",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Existing columns support composite FK in PR-2H1.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.billing_payment_requests pr "
            "JOIN public.billing_records br ON br.id = pr.billing_record_id "
            "WHERE pr.tenant_id <> br.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="billing_provider_events.payment_request_id->billing_payment_requests",
        category="billing_payment_subscription_event",
        predicate_kind="cross_tenant_ownership",
        source_table="billing_provider_events",
        source_columns=("tenant_id", "payment_request_id"),
        target_table="billing_payment_requests",
        target_columns=("tenant_id", "id"),
        nullable=False,
        has_sql_fk=True,
        delete_action="CASCADE",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Add UNIQUE(tenant_id, id) on billing_payment_requests in PR-2H1.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.billing_provider_events pe "
            "JOIN public.billing_payment_requests pr ON pr.id = pe.payment_request_id "
            "WHERE pe.tenant_id <> pr.tenant_id"
        ),
    ),
    # --- 7. line_intake (5) ---
    TenantIntegrityEdge(
        edge_id="payment_slips.matched_status_requires_tenant",
        category="line_intake",
        predicate_kind="pre_tenant_state",
        source_table="payment_slips",
        source_columns=("tenant_id", "verification_status"),
        target_table="tenants",
        target_columns=("id",),
        nullable=True,
        has_sql_fk=False,
        delete_action="NONE",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Preserves valid unmatched pre-tenant pending/rejected slips with tenant_id IS NULL while forbidding matched/verifying/verified slips without tenant_id.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.payment_slips "
            "WHERE verification_status IN ('matched', 'verifying', 'verified') "
            "AND tenant_id IS NULL"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="payment_slips.billing_record_id->billing_records",
        category="line_intake",
        predicate_kind="cross_tenant_ownership",
        source_table="payment_slips",
        source_columns=("tenant_id", "billing_record_id"),
        target_table="billing_records",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Requires CHECK (billing_record_id IS NULL OR tenant_id IS NOT NULL) plus PG15 column-scoped ON DELETE SET NULL (billing_record_id) so unmatched pre-tenant rows stay valid.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.payment_slips s "
            "JOIN public.billing_records br ON br.id = s.billing_record_id "
            "WHERE s.billing_record_id IS NOT NULL "
            "AND (s.tenant_id IS NULL OR s.tenant_id <> br.tenant_id)"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="payment_slips.payment_request_id->billing_payment_requests",
        category="line_intake",
        predicate_kind="cross_tenant_ownership",
        source_table="payment_slips",
        source_columns=("tenant_id", "payment_request_id"),
        target_table="billing_payment_requests",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Requires CHECK (payment_request_id IS NULL OR tenant_id IS NOT NULL) plus PG15 column-scoped ON DELETE SET NULL (payment_request_id).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.payment_slips s "
            "JOIN public.billing_payment_requests pr ON pr.id = s.payment_request_id "
            "WHERE s.payment_request_id IS NOT NULL "
            "AND (s.tenant_id IS NULL OR s.tenant_id <> pr.tenant_id)"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="payment_slips.payment_request_id->billing_payment_requests.same_record",
        category="line_intake",
        predicate_kind="same_parent_agreement",
        source_table="payment_slips",
        source_columns=("tenant_id", "billing_record_id", "payment_request_id"),
        target_table="billing_payment_requests",
        target_columns=("tenant_id", "billing_record_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="When both billing_record_id and payment_request_id are set, they must refer to the same billing_record.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.payment_slips s "
            "JOIN public.billing_payment_requests pr ON pr.id = s.payment_request_id "
            "WHERE s.payment_request_id IS NOT NULL AND s.billing_record_id IS NOT NULL "
            "AND s.tenant_id = pr.tenant_id AND s.billing_record_id <> pr.billing_record_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="line_payment_contexts.billing_record_id->billing_records",
        category="line_intake",
        predicate_kind="cross_tenant_ownership",
        source_table="line_payment_contexts",
        source_columns=("tenant_id", "billing_record_id"),
        target_table="billing_records",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="SET NULL",
        classification="existing_column_only",
        target_pr="PR-2H1",
        old_writer_compatibility="Preserves unmatched pre-tenant context rows (tenant_id IS NULL AND billing_record_id IS NULL) while forbidding billing_record_id without matching tenant_id.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.line_payment_contexts c "
            "JOIN public.billing_records br ON br.id = c.billing_record_id "
            "WHERE c.billing_record_id IS NOT NULL "
            "AND (c.tenant_id IS NULL OR c.tenant_id <> br.tenant_id)"
        ),
    ),
    # --- 8. inherited_tenant_children (2) ---
    TenantIntegrityEdge(
        edge_id="crawl_tasks.project_id->projects",
        category="inherited_tenant_children",
        predicate_kind="cross_tenant_ownership",
        source_table="crawl_tasks",
        source_columns=("run_id", "project_id"),
        target_table="projects",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=True,
        delete_action="NO ACTION",
        classification="requires_expansion",
        target_pr="PR-2F",
        old_writer_compatibility="Requires expand/backfill/dual-write of crawl_tasks.tenant_id before enforcing composite FKs to crawl_runs and projects; discovery tasks keep project_id IS NULL.",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.crawl_tasks t "
            "JOIN public.crawl_runs r ON r.id = t.run_id "
            "JOIN public.projects p ON p.id = t.project_id "
            "WHERE t.project_id IS NOT NULL AND r.tenant_id <> p.tenant_id"
        ),
    ),
    TenantIntegrityEdge(
        edge_id="project_status_events.run_id->crawl_runs",
        category="inherited_tenant_children",
        predicate_kind="dangling_logical_reference",
        source_table="project_status_events",
        source_columns=("project_id", "run_id"),
        target_table="crawl_runs",
        target_columns=("tenant_id", "id"),
        nullable=True,
        has_sql_fk=False,
        delete_action="NONE",
        classification="requires_expansion",
        target_pr="PR-2F",
        old_writer_compatibility="Requires expand/backfill/dual-write of project_status_events.tenant_id before adding composite FK to crawl_runs(tenant_id, id).",
        count_sql=(
            "SELECT COUNT(*)::bigint FROM public.project_status_events e "
            "JOIN public.projects p ON p.id = e.project_id "
            "LEFT JOIN public.crawl_runs r ON r.id = e.run_id "
            "WHERE e.run_id IS NOT NULL AND (r.id IS NULL OR p.tenant_id <> r.tenant_id)"
        ),
    ),
)

# ---------------------------------------------------------------------------
# Inventory 4: Producer compatibility & schema-drift findings
# ---------------------------------------------------------------------------

PRODUCER_COMPATIBILITY_FINDINGS: tuple[ProducerCompatibilityFinding, ...] = (
    ProducerCompatibilityFinding(
        finding_id="audit_log_events_storage_settings_entity_type_drift",
        table_name="audit_log_events",
        producer="apps/api/src/egp_api/services/{storage_settings_service,admin_service}.py",
        summary=(
            "Producer emits entity_type='tenant_storage_settings' (also listed in "
            "audit_service.py VALID_AUDIT_ENTITY_TYPES), which is rejected by migration "
            "009 audit_log_events_entity_type_check (allows only project, billing_record, "
            "document_review, document, user, tenant_settings, webhook). Documented here "
            "read-only without mutating app code or migrations in PR-2E."
        ),
        target_pr="PR-2H1",
    ),
    ProducerCompatibilityFinding(
        finding_id="crawl_profiles_enabled_by_user_is_active_mirror",
        table_name="crawl_profiles",
        producer="packages/db/src/egp_db/repositories/profile_repo.py",
        summary=(
            "Migration 028 preserves is_active as a compatibility mirror alongside "
            "enabled_by_user; application code dual-writes both columns."
        ),
        target_pr="PR-2F",
    ),
    ProducerCompatibilityFinding(
        finding_id="discovery_candidate_attempts_tenant_fk_no_action",
        table_name="discovery_candidate_attempts",
        producer="packages/db/src/migrations/038_discovery_candidate_attempts.sql",
        summary=(
            "discovery_candidate_attempts_tenant_id_fkey uses ON DELETE NO ACTION "
            "(unlike all other 36 tenant-root FKs which use ON DELETE CASCADE) to "
            "protect dca_status_shape_check during parent teardown."
        ),
        target_pr="none",
    ),
    ProducerCompatibilityFinding(
        finding_id="opaque_actor_identifiers_not_users_fk",
        table_name="audit_log_events",
        producer="egp_db.repositories.{audit_repo,billing_events,billing_payments,document_reviews,line_payment_repo}",
        summary=(
            "actor_subject (audit_log_events, billing_events, document_review_events), "
            "recorded_by/reconciled_by (billing_payments), and verified_by_user_id "
            "(payment_slips) intentionally hold opaque JWT subjects, operator strings, "
            "or external operator UUIDs and must NOT be converted into users(id) FKs."
        ),
        target_pr="PR-2H1",
    ),
    ProducerCompatibilityFinding(
        finding_id="line_intake_pre_tenant_nullable_rows",
        table_name="payment_slips",
        producer="packages/db/src/egp_db/repositories/line_payment_repo.py",
        summary=(
            "Unmatched LINE payment_slips (pending/rejected), unmatched line_payment_contexts, "
            "and global line_admin_subscribers intentionally permit tenant_id IS NULL until "
            "matched; future PR-2H1 constraints must preserve these pre-tenant rows."
        ),
        target_pr="PR-2H1",
    ),
    ProducerCompatibilityFinding(
        finding_id="pg15_column_scoped_set_null_required_for_composite_fks",
        table_name="crawl_runs",
        producer="packages/db/src/egp_db/repositories/{run_repo,discovery_job_repo,billing_repo,audit_repo}.py",
        summary=(
            "Nullable child references on NOT NULL tenant_id tables with ON DELETE SET NULL "
            "(discovery_jobs.recrawl_request_id, crawl_runs.{discovery_job_id,recrawl_request_id}, "
            "document_capture_attempts.run_id, audit_log_events.{project_id,document_id}, "
            "billing_records.upgrade_from_subscription_id, billing_events.payment_id, "
            "billing_subscriptions.activated_by_payment_id, payment_slips.{billing_record_id,"
            "payment_request_id}, line_payment_contexts.billing_record_id) require PG15 "
            "column-scoped ON DELETE SET NULL (<fk_col>) syntax when upgraded to composite FKs."
        ),
        target_pr="PR-2F",
    ),
)

# ---------------------------------------------------------------------------
# Inventory 5: All 43 shared StrEnums in egp_shared_types.enums
# ---------------------------------------------------------------------------


def _chk(
    table: str,
    constraint: str,
    column: str,
    kind: Literal["exact_sql_check", "subset_sql_check"] = "exact_sql_check",
) -> SqlCheckBinding:
    return SqlCheckBinding(
        table_name=table,
        constraint_name=constraint,
        column_name=column,
        binding_kind=kind,
    )


ENUM_VOCABULARY_INVENTORY: tuple[EnumVocabularyEntry, ...] = (
    EnumVocabularyEntry(
        enum_name="AgentContractVersion",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "crawler_agent_results",
                "crawler_agent_results_contract_version_check",
                "contract_version",
            ),
        ),
        notes="Single-literal equality CHECK (contract_version = 'v1'::text) in migration 034.",
    ),
    EnumVocabularyEntry(
        enum_name="AgentDeliveryMode",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "crawler_agent_results",
                "crawler_agent_results_delivery_mode_check",
                "delivery_mode",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="AgentInboxDrainOutcome",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "crawler_agent_inbox_heartbeats",
                "crawler_agent_inbox_heartbeats_last_outcome_check",
                "last_outcome",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="AgentInboxDrainStatus",
        classification="application_only",
        sql_bindings=(),
        notes="Derived monitoring health classification computed from heartbeat age and backlog.",
    ),
    EnumVocabularyEntry(
        enum_name="AgentInboxErrorCode",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "crawler_agent_results",
                "crawler_agent_results_error_code_check",
                "last_error_code",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="AgentInboxProcessorStatus",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "crawler_agent_inbox_heartbeats",
                "crawler_agent_inbox_heartbeats_status_check",
                "status",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="AgentInboxStatus",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "crawler_agent_results",
                "crawler_agent_results_status_check",
                "inbox_status",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="AgentParityVerdict",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "crawler_agent_results",
                "crawler_agent_results_parity_verdict_check",
                "parity_verdict",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="ArtifactBucket",
        classification="application_only",
        sql_bindings=(),
        notes="Computed artifact evidence bucket derived from project documents in egp_document_classifier.",
    ),
    EnumVocabularyEntry(
        enum_name="ArtifactVerificationStatus",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "documents",
                "documents_verification_status_check",
                "artifact_verification_status",
            ),
        ),
        notes="Added in migration 041 for C1 validated capture receipts.",
    ),
    EnumVocabularyEntry(
        enum_name="BillingEventType",
        classification="exact_sql_check",
        sql_bindings=(
            _chk("billing_events", "billing_events_type_check", "event_type"),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="BillingPaymentMethod",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "billing_payment_requests",
                "billing_payment_requests_method_check",
                "payment_method",
            ),
            _chk("billing_payments", "billing_payments_method_check", "payment_method"),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="BillingPaymentProvider",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "billing_payment_requests",
                "billing_payment_requests_provider_check",
                "provider",
            ),
            _chk(
                "billing_provider_events",
                "billing_provider_events_provider_check",
                "provider",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="BillingPaymentRequestStatus",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "billing_payment_requests",
                "billing_payment_requests_status_check",
                "status",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="BillingPaymentStatus",
        classification="exact_sql_check",
        sql_bindings=(
            _chk("billing_payments", "billing_payments_status_check", "payment_status"),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="BillingRecordStatus",
        classification="exact_sql_check",
        sql_bindings=(
            _chk("billing_records", "billing_records_status_check", "status"),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="BillingSubscriptionStatus",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "billing_subscriptions", "billing_subscriptions_status_check", "status"
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="CandidateTerminalReason",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "discovery_candidate_attempts",
                "dca_terminal_reason_vocab_check",
                "terminal_reason",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="CaptureBindingStatus",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "capture_completion_bindings",
                "capture_completion_bindings_status_check",
                "binding_status",
            ),
        ),
        notes="Added in migration 041.",
    ),
    EnumVocabularyEntry(
        enum_name="CaptureCompletionStatus",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "capture_completion_operations",
                "capture_completion_ops_status_check",
                "status",
            ),
        ),
        notes="Added in migration 041.",
    ),
    EnumVocabularyEntry(
        enum_name="ClosedReason",
        classification="exact_sql_check",
        sql_bindings=(
            _chk("projects", "projects_closed_reason_check", "closed_reason"),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="CrawlOutcomeReason",
        classification="json_only",
        sql_bindings=(),
        notes="Persisted inside crawl/worker JSON metadata and observability labels; no dedicated SQL CHECK column.",
    ),
    EnumVocabularyEntry(
        enum_name="CrawlRunStatus",
        classification="exact_sql_check",
        sql_bindings=(_chk("crawl_runs", "runs_status_check", "status"),),
    ),
    EnumVocabularyEntry(
        enum_name="CrawlTaskType",
        classification="exact_sql_check",
        sql_bindings=(_chk("crawl_tasks", "tasks_type_check", "task_type"),),
    ),
    EnumVocabularyEntry(
        enum_name="CrawlerBlockerCode",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "crawler_runtime_heartbeats",
                "crawler_runtime_heartbeats_blocker_code_check",
                "blocker_code",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="DiscoveryFailureCode",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "discovery_jobs",
                "discovery_jobs_last_error_code_check",
                "last_error_code",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="DiscoveryJobStatus",
        classification="exact_sql_check",
        sql_bindings=(
            _chk("discovery_jobs", "discovery_jobs_status_check", "job_status"),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="DiscoveryPaginationOutcome",
        classification="json_only",
        sql_bindings=(),
        notes="Serialized inside worker pagination telemetry/JSON envelopes; no SQL CHECK column.",
    ),
    EnumVocabularyEntry(
        enum_name="DocumentCaptureAttemptStatus",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "document_capture_attempts",
                "document_capture_attempts_status_check",
                "status",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="DocumentCaptureReason",
        classification="unconstrained_persisted",
        sql_bindings=(),
        notes="Persisted in document_capture_attempts.reason TEXT without a SQL CHECK constraint.",
    ),
    EnumVocabularyEntry(
        enum_name="DocumentPhase",
        classification="exact_sql_check",
        sql_bindings=(
            _chk("documents", "documents_phase_check", "document_phase"),
            _chk(
                "capture_completion_bindings",
                "capture_completion_bindings_expected_shape_check",
                "expected_document_phase",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="DocumentReviewAction",
        classification="application_only",
        sql_bindings=(),
        notes="API request action verb translated to DocumentReviewEventType and DocumentReviewStatus.",
    ),
    EnumVocabularyEntry(
        enum_name="DocumentReviewEventType",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "document_review_events",
                "document_review_events_type_check",
                "event_type",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="DocumentReviewStatus",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "document_diff_reviews", "document_diff_reviews_status_check", "status"
            ),
            _chk(
                "document_review_events",
                "document_review_events_from_status_check",
                "from_status",
            ),
            _chk(
                "document_review_events",
                "document_review_events_to_status_check",
                "to_status",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="DocumentType",
        classification="exact_sql_check",
        sql_bindings=(
            _chk("documents", "documents_type_check", "document_type"),
            _chk(
                "capture_completion_bindings",
                "capture_completion_bindings_expected_shape_check",
                "expected_document_type",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="ExecutionBackend",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "crawl_profiles",
                "crawl_profiles_execution_backend_check",
                "execution_backend",
            ),
            _chk(
                "discovery_jobs",
                "discovery_jobs_execution_backend_check",
                "execution_backend",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="KeywordGroupEffectiveStatus",
        classification="application_only",
        sql_bindings=(),
        notes="Computed API status combining user enabled_by_user flag, subscription state, and quota.",
    ),
    EnumVocabularyEntry(
        enum_name="KeywordGroupStatusReason",
        classification="application_only",
        sql_bindings=(),
        notes="Computed API explanation for paused/blocked keyword groups.",
    ),
    EnumVocabularyEntry(
        enum_name="NotificationType",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "notification_preferences",
                "notification_prefs_type_check",
                "notification_type",
            ),
        ),
        notes="Also stored unconstrained in notifications.notification_type, webhook_deliveries.notification_type, and webhook_subscriptions.notification_types JSONB.",
    ),
    EnumVocabularyEntry(
        enum_name="ProcurementType",
        classification="unconstrained_persisted",
        sql_bindings=(),
        notes="Persisted in projects.procurement_type TEXT without a SQL CHECK constraint.",
    ),
    EnumVocabularyEntry(
        enum_name="ProjectDetailReason",
        classification="json_only",
        sql_bindings=(),
        notes="Serialized in worker detail-page classification telemetry; mapped into CandidateTerminalReason for SQL persistence.",
    ),
    EnumVocabularyEntry(
        enum_name="ProjectState",
        classification="exact_sql_check",
        sql_bindings=(_chk("projects", "projects_state_check", "project_state"),),
        notes="Also stored unconstrained in capture_completion_operations.promoted_project_state TEXT.",
    ),
    EnumVocabularyEntry(
        enum_name="UserRole",
        classification="exact_sql_check",
        sql_bindings=(_chk("users", "users_role_check", "role"),),
    ),
    EnumVocabularyEntry(
        enum_name="WebhookExecutorDrainOutcome",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "webhook_executor_heartbeats",
                "webhook_executor_heartbeats_last_outcome_check",
                "last_outcome",
            ),
        ),
    ),
    EnumVocabularyEntry(
        enum_name="WebhookExecutorStatus",
        classification="exact_sql_check",
        sql_bindings=(
            _chk(
                "webhook_executor_heartbeats",
                "webhook_executor_heartbeats_status_check",
                "status",
            ),
        ),
    ),
)


def _validate_registry_invariants() -> None:
    table_names = [entry.table_name for entry in TENANT_TABLE_INVENTORY]
    if len(table_names) != len(set(table_names)):
        raise ValueError("Duplicate table_name in TENANT_TABLE_INVENTORY")

    fk_keys = [(fk.source_table, fk.constraint_name) for fk in PHYSICAL_FOREIGN_KEYS]
    if len(fk_keys) != len(set(fk_keys)):
        raise ValueError(
            "Duplicate (source_table, constraint_name) in PHYSICAL_FOREIGN_KEYS"
        )

    edge_ids = [edge.edge_id for edge in TENANT_INTEGRITY_EDGES]
    if len(edge_ids) != len(set(edge_ids)):
        raise ValueError("Duplicate edge_id in TENANT_INTEGRITY_EDGES")

    enum_names = [entry.enum_name for entry in ENUM_VOCABULARY_INVENTORY]
    if len(enum_names) != len(set(enum_names)):
        raise ValueError("Duplicate enum_name in ENUM_VOCABULARY_INVENTORY")

    table_set = set(table_names)
    for fk in PHYSICAL_FOREIGN_KEYS:
        if fk.source_table not in table_set or fk.target_table not in table_set:
            raise ValueError(
                f"FK {fk.constraint_name} references unregistered table: "
                f"{fk.source_table} -> {fk.target_table}"
            )
    for edge in TENANT_INTEGRITY_EDGES:
        if edge.source_table not in table_set:
            raise ValueError(
                f"Edge {edge.edge_id} references unknown source_table {edge.source_table}"
            )
        if edge.target_table != "polymorphic" and edge.target_table not in table_set:
            raise ValueError(
                f"Edge {edge.edge_id} references unknown target_table {edge.target_table}"
            )


_validate_registry_invariants()


def export_inventory_payload() -> dict[str, object]:
    """Return a JSON-serializable, counts/metadata-only snapshot of the PR-2E registry."""
    return {
        "schema_version": 1,
        "required_categories": list(REQUIRED_CATEGORIES),
        "tables": [asdict(entry) for entry in TENANT_TABLE_INVENTORY],
        "physical_foreign_keys": [asdict(fk) for fk in PHYSICAL_FOREIGN_KEYS],
        "composite_parent_unique_keys": [
            asdict(item) for item in COMPOSITE_PARENT_UNIQUE_KEYS
        ],
        "partial_unique_indexes": [asdict(item) for item in PARTIAL_UNIQUE_INDEXES],
        "integrity_edges": [
            {key: value for key, value in asdict(edge).items() if key != "count_sql"}
            for edge in TENANT_INTEGRITY_EDGES
        ],
        "producer_compatibility_findings": [
            asdict(item) for item in PRODUCER_COMPATIBILITY_FINDINGS
        ],
        "enum_vocabularies": [asdict(item) for item in ENUM_VOCABULARY_INVENTORY],
    }
