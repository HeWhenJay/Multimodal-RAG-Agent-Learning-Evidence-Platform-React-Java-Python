-- 单卡片 AI 改写使用 PostgreSQL 租约任务，API 重启后仍可恢复。
CREATE TABLE IF NOT EXISTS learning_evidence.learning_review_card_rewrite_task (
    id VARCHAR(80) PRIMARY KEY,
    card_id BIGINT NOT NULL REFERENCES learning_evidence.learning_review_card(id) ON DELETE CASCADE,
    user_id VARCHAR(120) NOT NULL,
    instruction TEXT NOT NULL,
    mode VARCHAR(32) NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'QUEUED',
    progress JSONB NOT NULL DEFAULT '{}'::jsonb,
    result JSONB,
    error VARCHAR(1000),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    locked_by VARCHAR(120),
    lease_until TIMESTAMPTZ,
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    invalidated_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT ck_review_card_rewrite_task_mode
        CHECK (mode IN ('STRICT_SOURCE', 'SOURCE_FIRST', 'SOURCE_REFERENCE')),
    CONSTRAINT ck_review_card_rewrite_task_status
        CHECK (status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED')),
    CONSTRAINT ck_review_card_rewrite_task_attempt_count CHECK (attempt_count >= 0)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_review_card_rewrite_task_active
    ON learning_evidence.learning_review_card_rewrite_task(user_id, card_id)
    WHERE status IN ('QUEUED', 'RUNNING');

CREATE INDEX IF NOT EXISTS idx_review_card_rewrite_task_claim
    ON learning_evidence.learning_review_card_rewrite_task(status, lease_until, created_at)
    WHERE invalidated_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_review_card_rewrite_task_user_card_latest
    ON learning_evidence.learning_review_card_rewrite_task(user_id, card_id, created_at DESC);
