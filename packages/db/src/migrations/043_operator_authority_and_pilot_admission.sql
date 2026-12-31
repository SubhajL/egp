-- Migration 043: Distinct operator authority and serialized pilot admission binding
-- Date: 2026-12-31

CREATE TABLE IF NOT EXISTS operator_principals (
    id                UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id         UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    operator_name     TEXT NOT NULL,
    token_prefix      TEXT NOT NULL,
    token_hash        TEXT NOT NULL UNIQUE,
    scopes_json       JSONB NOT NULL,
    status            TEXT NOT NULL DEFAULT 'active',
    issued_by         TEXT NOT NULL,
    issued_reason     TEXT NOT NULL,
    expires_at        TIMESTAMPTZ NOT NULL,
    revoked_at        TIMESTAMPTZ,
    revoked_by        TEXT,
    revocation_reason TEXT,
    last_used_at      TIMESTAMPTZ,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT operator_principals_tenant_id_id_key UNIQUE (tenant_id, id),
    CONSTRAINT operator_principals_name_nonempty_check CHECK (length(btrim(operator_name)) > 0),
    CONSTRAINT operator_principals_prefix_nonempty_check CHECK (length(btrim(token_prefix)) > 0),
    CONSTRAINT operator_principals_token_hash_len_check CHECK (length(token_hash) = 64),
    CONSTRAINT operator_principals_scopes_array_check CHECK (
        jsonb_typeof(scopes_json) = 'array' AND jsonb_array_length(scopes_json) > 0
    ),
    CONSTRAINT operator_principals_status_check CHECK (status IN ('active', 'revoked')),
    CONSTRAINT operator_principals_issued_by_nonempty_check CHECK (length(btrim(issued_by)) > 0),
    CONSTRAINT operator_principals_issued_reason_nonempty_check CHECK (
        length(btrim(issued_reason)) > 0
    ),
    CONSTRAINT operator_principals_expires_after_created_check CHECK (expires_at > created_at),
    CONSTRAINT operator_principals_revoked_state_check CHECK (
        (status = 'active' AND revoked_at IS NULL AND revoked_by IS NULL)
        OR (status = 'revoked' AND revoked_at IS NOT NULL AND revoked_by IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_operator_principals_tenant_status
    ON operator_principals(tenant_id, status, expires_at);

ALTER TABLE discovery_jobs
    ADD COLUMN IF NOT EXISTS admitted_by_operator_id UUID;

ALTER TABLE discovery_jobs
    ADD CONSTRAINT discovery_jobs_admitted_operator_fk
    FOREIGN KEY (tenant_id, admitted_by_operator_id)
    REFERENCES operator_principals(tenant_id, id)
    ON DELETE SET NULL (admitted_by_operator_id);

CREATE INDEX IF NOT EXISTS idx_discovery_jobs_tenant_admitted_operator
    ON discovery_jobs(tenant_id, admitted_by_operator_id, job_status)
    WHERE admitted_by_operator_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS operator_authority_audit_events (
    id                    UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id             UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    operator_principal_id UUID,
    action                TEXT NOT NULL,
    outcome               TEXT NOT NULL,
    actor_label           TEXT NOT NULL,
    reason_code           TEXT,
    discovery_job_id      UUID,
    metadata_json         JSONB,
    occurred_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT operator_authority_audit_principal_fk
        FOREIGN KEY (tenant_id, operator_principal_id)
        REFERENCES operator_principals(tenant_id, id)
        ON DELETE SET NULL (operator_principal_id),
    CONSTRAINT operator_authority_audit_job_fk
        FOREIGN KEY (tenant_id, discovery_job_id)
        REFERENCES discovery_jobs(tenant_id, id)
        ON DELETE SET NULL (discovery_job_id),
    CONSTRAINT operator_authority_audit_action_check CHECK (
        action IN (
            'provisioned',
            'revoked',
            'admission_allowed',
            'admission_denied',
            'custody_read'
        )
    ),
    CONSTRAINT operator_authority_audit_outcome_check CHECK (
        outcome IN ('allowed', 'denied')
    ),
    CONSTRAINT operator_authority_audit_actor_nonempty_check CHECK (
        length(btrim(actor_label)) > 0
    )
);

CREATE INDEX IF NOT EXISTS idx_operator_authority_audit_tenant_occurred
    ON operator_authority_audit_events(tenant_id, occurred_at DESC);

CREATE INDEX IF NOT EXISTS idx_operator_authority_audit_principal
    ON operator_authority_audit_events(tenant_id, operator_principal_id, occurred_at DESC);
