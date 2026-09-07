-- 学习模块：把当前索引版本的 RAG evidence 保存为可整理、可追溯的知识点。
CREATE UNIQUE INDEX IF NOT EXISTS uq_learning_material_id_user
    ON learning_evidence.learning_material(id, user_id);

CREATE TABLE IF NOT EXISTS learning_evidence.learning_knowledge_point (
    id BIGSERIAL PRIMARY KEY,
    material_id BIGINT NOT NULL,
    user_id VARCHAR(120) NOT NULL,
    index_request_version INTEGER NOT NULL,
    source_key VARCHAR(100) NOT NULL,
    title VARCHAR(240) NOT NULL,
    summary_text TEXT NOT NULL,
    raw_text TEXT NOT NULL,
    corrected_text TEXT,
    start_time VARCHAR(30),
    end_time VARCHAR(30),
    evidence_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    evidence_refs JSONB NOT NULL DEFAULT '[]'::jsonb,
    source_channel VARCHAR(30) NOT NULL,
    importance VARCHAR(20) NOT NULL DEFAULT 'NORMAL',
    organization_status VARCHAR(20) NOT NULL DEFAULT 'ACTIVE',
    review_status VARCHAR(20) NOT NULL DEFAULT 'NOT_SELECTED',
    user_note TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT fk_learning_point_material_user
        FOREIGN KEY (material_id, user_id)
        REFERENCES learning_evidence.learning_material(id, user_id)
        ON DELETE CASCADE,
    CONSTRAINT uk_learning_point_version_source
        UNIQUE (material_id, index_request_version, source_key),
    CONSTRAINT ck_learning_point_version CHECK (index_request_version >= 0),
    CONSTRAINT ck_learning_point_content CHECK (
        LENGTH(BTRIM(title)) > 0 AND LENGTH(BTRIM(summary_text)) > 0 AND LENGTH(BTRIM(raw_text)) > 0
    ),
    CONSTRAINT ck_learning_point_evidence_arrays CHECK (
        jsonb_typeof(evidence_ids) = 'array' AND jsonb_typeof(evidence_refs) = 'array'
    ),
    CONSTRAINT ck_learning_point_source_channel CHECK (
        source_channel IN ('SUBTITLE', 'OCR', 'SEGMENT_SUMMARY', 'MIXED', 'TEXT')
    ),
    CONSTRAINT ck_learning_point_importance CHECK (importance IN ('NORMAL', 'IMPORTANT')),
    CONSTRAINT ck_learning_point_organization CHECK (organization_status IN ('ACTIVE', 'IGNORED')),
    CONSTRAINT ck_learning_point_review CHECK (review_status IN ('NOT_SELECTED', 'ADDED'))
);

CREATE INDEX IF NOT EXISTS idx_learning_point_user_material_version
    ON learning_evidence.learning_knowledge_point(user_id, material_id, index_request_version, id);

CREATE INDEX IF NOT EXISTS idx_learning_point_user_filters
    ON learning_evidence.learning_knowledge_point(user_id, importance, organization_status, review_status, updated_at DESC);
