-- Migration 044: Webhook executor heartbeats and bounded scrape-time drain indexes
-- Date: 2027-01-02
--
-- Like `crawler_runtime_heartbeats` (033) and `crawler_agent_inbox_heartbeats` (035),
-- `webhook_executor_heartbeats` is GLOBAL operational state and deliberately
-- carries no tenant, customer, credential, URL, path, or free-form error payload.
-- `backlog_depth` is nullable so a failing backlog probe never fabricates `0`.

CREATE TABLE webhook_executor_heartbeats (
    processor_id    TEXT PRIMARY KEY,
    status          TEXT NOT NULL,
    backlog_depth   INTEGER,
    last_outcome    TEXT NOT NULL,
    last_success_at TIMESTAMPTZ,
    last_error_at   TIMESTAMPTZ,
    reported_at     TIMESTAMPTZ NOT NULL,
    updated_at      TIMESTAMPTZ NOT NULL,
    CONSTRAINT webhook_executor_heartbeats_processor_id_check CHECK (
        processor_id ~ '^[A-Za-z0-9._-]{1,128}$'
    ),
    CONSTRAINT webhook_executor_heartbeats_status_check CHECK (
        status IN ('running', 'stopping', 'error')
    ),
    CONSTRAINT webhook_executor_heartbeats_backlog_check CHECK (
        backlog_depth IS NULL OR backlog_depth >= 0
    ),
    CONSTRAINT webhook_executor_heartbeats_last_outcome_check CHECK (
        last_outcome IN ('idle', 'delivered', 'retried', 'failed', 'error')
    )
);

CREATE INDEX idx_webhook_executor_heartbeats_reported_at
    ON webhook_executor_heartbeats(reported_at DESC);

CREATE INDEX idx_webhook_executor_heartbeats_running_reported_at
    ON webhook_executor_heartbeats(reported_at DESC)
    WHERE status = 'running';

CREATE INDEX idx_webhook_executor_heartbeats_last_success_at
    ON webhook_executor_heartbeats(last_success_at DESC)
    WHERE last_success_at IS NOT NULL;

CREATE INDEX idx_webhook_executor_heartbeats_last_error_at
    ON webhook_executor_heartbeats(last_error_at DESC)
    WHERE last_error_at IS NOT NULL;

-- Strictly non-duplicate partial/descending indexes for bounded scrape-time
-- drain-health queries (reusing existing indexes from 012, 029, 031, 032, 034, 035).

CREATE INDEX idx_crawler_agent_inbox_heartbeats_running_reported_at
    ON crawler_agent_inbox_heartbeats(reported_at DESC)
    WHERE status = 'running';

CREATE INDEX idx_crawl_runs_active_activity
    ON crawl_runs(last_activity_at DESC)
    WHERE status IN ('queued', 'running') AND discovery_job_id IS NOT NULL;

CREATE INDEX idx_crawl_runs_finished_recent
    ON crawl_runs(finished_at DESC)
    WHERE finished_at IS NOT NULL AND discovery_job_id IS NOT NULL;

CREATE INDEX idx_crawl_runs_status_finished_at
    ON crawl_runs(status, finished_at DESC)
    WHERE finished_at IS NOT NULL AND discovery_job_id IS NOT NULL;

CREATE INDEX idx_crawl_runs_discovery_activity
    ON crawl_runs(last_activity_at DESC)
    WHERE discovery_job_id IS NOT NULL;

CREATE INDEX idx_discovery_jobs_legacy_dispatched_at
    ON discovery_jobs(dispatched_at DESC)
    WHERE execution_backend = 'legacy'
      AND job_status = 'dispatched'
      AND trigger_type <> 'fault_injection'
      AND dispatched_at IS NOT NULL;

CREATE INDEX idx_discovery_jobs_legacy_failed_updated_at
    ON discovery_jobs(updated_at DESC)
    WHERE execution_backend = 'legacy'
      AND job_status = 'failed'
      AND trigger_type <> 'fault_injection';

CREATE INDEX idx_discovery_jobs_result_received_backend
    ON discovery_jobs(execution_backend, tenant_id, id)
    WHERE job_status = 'result_received';

CREATE INDEX idx_crawler_agent_results_applied_at
    ON crawler_agent_results(applied_at DESC)
    WHERE applied_at IS NOT NULL;

CREATE INDEX idx_crawler_agent_results_error_updated_at
    ON crawler_agent_results(updated_at DESC)
    WHERE inbox_status IN ('failed', 'rejected');

CREATE INDEX idx_crawler_agent_results_active_primary_job
    ON crawler_agent_results(tenant_id, job_id)
    WHERE delivery_mode = 'primary'
      AND inbox_status IN ('pending', 'processing', 'failed');

CREATE INDEX idx_webhook_deliveries_delivered_at
    ON webhook_deliveries(delivered_at DESC)
    WHERE delivered_at IS NOT NULL;

CREATE INDEX idx_webhook_deliveries_failed_updated_at
    ON webhook_deliveries(updated_at DESC)
    WHERE delivery_status = 'failed';

CREATE INDEX idx_webhook_deliveries_imbalance
    ON webhook_deliveries(id)
    WHERE (delivery_status = 'pending' AND delivered_at IS NOT NULL)
       OR (delivery_status = 'delivered' AND delivered_at IS NULL)
       OR (
           delivery_status = 'pending'
           AND delivered_at IS NULL
           AND next_attempt_at IS NULL
       );
