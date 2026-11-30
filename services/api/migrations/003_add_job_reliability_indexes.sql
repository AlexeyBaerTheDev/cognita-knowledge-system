CREATE INDEX IF NOT EXISTS idx_jobs_retry_due
    ON processing_jobs (next_attempt_at)
    WHERE status = 'PENDING' AND next_attempt_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_jobs_stuck
    ON processing_jobs (started_at)
    WHERE status = 'RUNNING';
