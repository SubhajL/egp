-- Migration 042: Serialize current document versions per (tenant, project, type, phase) slot
-- Date: 2026-12-30

DO $$
DECLARE
    v_invalid_columns TEXT[];
    v_duplicate_group_count BIGINT;
BEGIN
    IF to_regclass('public.documents') IS NULL THEN
        RAISE EXCEPTION 'Migration 042 preflight failed: table public.documents does not exist';
    END IF;

    -- Acquire SHARE lock before preflight and hold until transaction commit so no
    -- concurrent writer can introduce duplicate is_current=TRUE rows between
    -- preflight and index creation (and avoiding Postgres DETAIL UUID leakage).
    LOCK TABLE public.documents IN SHARE MODE;

    -- Verify all 5 key/predicate columns exist and are NOT NULL
    SELECT array_agg(req.col_name ORDER BY req.ord)
    INTO v_invalid_columns
    FROM unnest(
        ARRAY['tenant_id', 'project_id', 'document_type', 'document_phase', 'is_current']
    ) WITH ORDINALITY AS req(col_name, ord)
    LEFT JOIN pg_attribute AS a
        ON a.attrelid = 'public.documents'::regclass
       AND a.attname = req.col_name
       AND a.attnum > 0
       AND NOT a.attisdropped
    WHERE a.attnum IS NULL OR NOT a.attnotnull;

    IF v_invalid_columns IS NOT NULL THEN
        RAISE EXCEPTION
            'Migration 042 preflight failed: public.documents columns must exist and be NOT NULL: %',
            array_to_string(v_invalid_columns, ', ');
    END IF;

    -- Fail closed if any duplicate current-version slot groups exist (counts only; zero PII; never auto-demote)
    SELECT COUNT(*)::BIGINT
    INTO v_duplicate_group_count
    FROM (
        SELECT 1
        FROM public.documents
        WHERE is_current IS TRUE
        GROUP BY tenant_id, project_id, document_type, document_phase
        HAVING COUNT(*) > 1
    ) AS duplicate_current_slots;

    IF v_duplicate_group_count > 0 THEN
        RAISE EXCEPTION
            'Migration 042 preflight failed: found % duplicate current document slot group(s) in public.documents; resolve manually before retrying',
            v_duplicate_group_count;
    END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS uq_documents_current_version_per_slot
    ON public.documents (tenant_id, project_id, document_type, document_phase)
    WHERE is_current IS TRUE;

DO $$
DECLARE
    v_is_valid BOOLEAN := FALSE;
    v_key_columns TEXT[];
    v_predicate TEXT;
BEGIN
    SELECT
        (ix.indisunique AND ix.indisvalid AND ix.indisready AND ix.indislive),
        ARRAY(
            SELECT a.attname::text
            FROM unnest(ix.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
            JOIN pg_attribute AS a
                ON a.attrelid = ix.indrelid
               AND a.attnum = k.attnum
               AND a.attnum > 0
               AND NOT a.attisdropped
            WHERE k.ord <= ix.indnkeyatts
            ORDER BY k.ord
        ),
        pg_get_expr(ix.indpred, ix.indrelid, true)
    INTO v_is_valid, v_key_columns, v_predicate
    FROM pg_index AS ix
    JOIN pg_class AS idx_cls ON idx_cls.oid = ix.indexrelid
    JOIN pg_namespace AS ns ON ns.oid = idx_cls.relnamespace
    WHERE ix.indrelid = 'public.documents'::regclass
      AND ns.nspname = 'public'
      AND idx_cls.relname = 'uq_documents_current_version_per_slot'
      AND ix.indnkeyatts = 4
      AND ix.indnatts = 4;

    IF NOT COALESCE(v_is_valid, FALSE)
       OR v_key_columns IS DISTINCT FROM ARRAY['tenant_id', 'project_id', 'document_type', 'document_phase']::text[]
       OR v_predicate IS DISTINCT FROM 'is_current IS TRUE'
    THEN
        RAISE EXCEPTION
            'Migration 042 post-DDL verification failed: public.uq_documents_current_version_per_slot on public.documents is missing, invalid, or has drifted definition';
    END IF;
END $$;
