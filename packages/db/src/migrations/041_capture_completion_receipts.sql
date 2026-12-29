-- Migration 041: C1 capture completion receipts, document verification metadata, and tenant-scoped bindings
-- Date: 2026-12-29

-- 1. Additive document verification metadata (nullable for pre-C1 historical rows)
ALTER TABLE documents
    ADD COLUMN IF NOT EXISTS artifact_verification_status TEXT,
    ADD COLUMN IF NOT EXISTS artifact_verified_format TEXT,
    ADD COLUMN IF NOT EXISTS artifact_verified_at TIMESTAMPTZ;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'documents_verification_status_check'
    ) THEN
        ALTER TABLE documents
            ADD CONSTRAINT documents_verification_status_check CHECK (
                artifact_verification_status IS NULL
                OR artifact_verification_status IN ('verified', 'quarantined')
            );
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'documents_verified_format_check'
    ) THEN
        ALTER TABLE documents
            ADD CONSTRAINT documents_verified_format_check CHECK (
                artifact_verified_format IS NULL
                OR artifact_verified_format IN ('pdf', 'zip', 'docx', 'xlsx', 'pptx', 'txt')
            );
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'documents_verified_metadata_check'
    ) THEN
        ALTER TABLE documents
            ADD CONSTRAINT documents_verified_metadata_check CHECK (
                artifact_verification_status IS NULL
                OR artifact_verification_status <> 'verified'
                OR (
                    artifact_verified_format IS NOT NULL
                    AND artifact_verified_at IS NOT NULL
                    AND size_bytes IS NOT NULL
                    AND size_bytes > 0
                )
            );
    END IF;
END $$;

-- 2. Composite parent key on documents for tenant/project-scoped binding FKs
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'documents_tenant_project_id_uq'
    ) THEN
        ALTER TABLE documents
            ADD CONSTRAINT documents_tenant_project_id_uq
            UNIQUE (tenant_id, project_id, id);
    END IF;
END $$;

-- 3. Durable capture completion operations (immutable manifest + fenced leases)
CREATE TABLE IF NOT EXISTS capture_completion_operations (
    id                      UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id               UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    project_id              UUID NOT NULL,
    operation_key           TEXT NOT NULL,
    origin                  TEXT NOT NULL DEFAULT 'worker',
    manifest_json           JSONB NOT NULL,
    manifest_sha256         TEXT NOT NULL,
    run_id                  UUID,
    task_id                 UUID,
    collection_complete     BOOLEAN NOT NULL DEFAULT TRUE,
    promotion_eligible      BOOLEAN NOT NULL DEFAULT FALSE,
    requires_audit          BOOLEAN NOT NULL DEFAULT TRUE,
    expected_required_count INTEGER NOT NULL DEFAULT 0,
    status                  TEXT NOT NULL DEFAULT 'reserved',
    failure_reason          TEXT,
    promoted_project_state  TEXT,
    claim_token             TEXT,
    claim_owner             TEXT,
    claim_expires_at        TIMESTAMPTZ,
    fence_version           INTEGER NOT NULL DEFAULT 0,
    attempt_count           INTEGER NOT NULL DEFAULT 0,
    next_attempt_at         TIMESTAMPTZ,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at            TIMESTAMPTZ,
    CONSTRAINT capture_completion_ops_tenant_project_key_uq
        UNIQUE (tenant_id, project_id, operation_key),
    CONSTRAINT capture_completion_ops_tenant_project_id_uq
        UNIQUE (tenant_id, project_id, id),
    CONSTRAINT capture_completion_ops_tenant_project_fkey
        FOREIGN KEY (tenant_id, project_id)
        REFERENCES projects (tenant_id, id) ON DELETE CASCADE,
    CONSTRAINT capture_completion_ops_tenant_run_fkey
        FOREIGN KEY (tenant_id, run_id)
        REFERENCES crawl_runs (tenant_id, id),
    CONSTRAINT capture_completion_ops_origin_check CHECK (
        origin IN ('worker', 'close_check', 'manual_api', 'worker_cli')
    ),
    CONSTRAINT capture_completion_ops_status_check CHECK (
        status IN ('reserved', 'completed', 'failed')
    ),
    CONSTRAINT capture_completion_ops_counts_check CHECK (
        expected_required_count >= 0
        AND fence_version >= 0
        AND attempt_count >= 0
    ),
    CONSTRAINT capture_completion_ops_promotion_shape_check CHECK (
        NOT (promotion_eligible AND NOT collection_complete)
    )
);

CREATE INDEX IF NOT EXISTS idx_capture_completion_ops_reconcile
    ON capture_completion_operations (status, next_attempt_at, claim_expires_at, created_at)
    WHERE status = 'reserved';

CREATE INDEX IF NOT EXISTS idx_capture_completion_ops_tenant_project
    ON capture_completion_operations (tenant_id, project_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_capture_completion_ops_tenant_run
    ON capture_completion_operations (tenant_id, run_id)
    WHERE run_id IS NOT NULL;

-- 4. Exact per-obligation bindings tied to operation-specific storage evidence
CREATE TABLE IF NOT EXISTS capture_completion_bindings (
    id                      UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id               UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    project_id              UUID NOT NULL,
    operation_id            UUID NOT NULL,
    obligation_key          TEXT NOT NULL,
    target_key              TEXT NOT NULL,
    required                BOOLEAN NOT NULL DEFAULT TRUE,
    target_status           TEXT NOT NULL,
    expected_sha256         TEXT,
    expected_size_bytes     BIGINT,
    expected_format         TEXT,
    expected_file_name      TEXT,
    expected_document_type  TEXT,
    expected_document_phase TEXT,
    document_id             UUID,
    bound_sha256            TEXT,
    binding_status          TEXT NOT NULL DEFAULT 'pending',
    failure_reason          TEXT,
    storage_recorded_at     TIMESTAMPTZ,
    verified_at             TIMESTAMPTZ,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT capture_completion_bindings_op_obligation_uq
        UNIQUE (operation_id, obligation_key),
    CONSTRAINT capture_completion_bindings_operation_fkey
        FOREIGN KEY (tenant_id, project_id, operation_id)
        REFERENCES capture_completion_operations (tenant_id, project_id, id) ON DELETE CASCADE,
    CONSTRAINT capture_completion_bindings_document_fkey
        FOREIGN KEY (tenant_id, project_id, document_id)
        REFERENCES documents (tenant_id, project_id, id) ON DELETE NO ACTION DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT capture_completion_bindings_target_status_check CHECK (
        target_status IN ('valid', 'absent', 'invalid', 'unavailable', 'timeout', 'failed')
    ),
    CONSTRAINT capture_completion_bindings_status_check CHECK (
        binding_status IN ('pending', 'stored', 'verified', 'failed')
    ),
    CONSTRAINT capture_completion_bindings_expected_shape_check CHECK (
        target_status <> 'valid'
        OR (
            expected_sha256 IS NOT NULL
            AND expected_size_bytes IS NOT NULL
            AND expected_size_bytes > 0
            AND expected_format IN ('pdf', 'zip', 'docx', 'xlsx', 'pptx', 'txt')
            AND expected_file_name IS NOT NULL
            AND expected_document_type IN ('invitation', 'mid_price', 'tor', 'other')
            AND expected_document_phase IN ('public_hearing', 'final', 'unknown')
        )
    ),
    CONSTRAINT capture_completion_bindings_storage_shape_check CHECK (
        binding_status NOT IN ('stored', 'verified')
        OR (
            document_id IS NOT NULL
            AND bound_sha256 IS NOT NULL
            AND storage_recorded_at IS NOT NULL
        )
    ),
    CONSTRAINT capture_completion_bindings_verified_shape_check CHECK (
        binding_status <> 'verified'
        OR verified_at IS NOT NULL
    )
);

CREATE INDEX IF NOT EXISTS idx_capture_completion_bindings_operation
    ON capture_completion_bindings (tenant_id, project_id, operation_id);

CREATE INDEX IF NOT EXISTS idx_capture_completion_bindings_document
    ON capture_completion_bindings (tenant_id, project_id, document_id)
    WHERE document_id IS NOT NULL;

-- 5. Optional durable operation association on document_capture_attempts (idempotent attempt recording)
ALTER TABLE document_capture_attempts
    ADD COLUMN IF NOT EXISTS operation_id UUID;

CREATE UNIQUE INDEX IF NOT EXISTS idx_document_capture_attempts_operation_uq
    ON document_capture_attempts (tenant_id, operation_id)
    WHERE operation_id IS NOT NULL;
