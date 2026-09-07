ALTER TABLE learning_evidence.learning_review_card
    ADD COLUMN IF NOT EXISTS quality_status VARCHAR(24) NOT NULL DEFAULT 'PASSED';

ALTER TABLE learning_evidence.learning_review_card
    ADD COLUMN IF NOT EXISTS quality_feedback JSONB NOT NULL DEFAULT '[]'::jsonb;

ALTER TABLE learning_evidence.learning_review_card
    DROP CONSTRAINT IF EXISTS ck_learning_review_card_quality_status;

ALTER TABLE learning_evidence.learning_review_card
    ADD CONSTRAINT ck_learning_review_card_quality_status
    CHECK (quality_status IN ('PASSED', 'NEEDS_REVIEW', 'ACCEPTED'));

CREATE INDEX IF NOT EXISTS idx_learning_review_card_pending_quality
    ON learning_evidence.learning_review_card(user_id, material_id, id)
    WHERE active = TRUE AND quality_status = 'NEEDS_REVIEW';
