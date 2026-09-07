-- 20260807_0100 曾以空文件登记，必须使用新版本让已有数据库执行远程平台唯一索引修复。
DROP INDEX IF EXISTS learning_evidence.uq_learning_material_user_bilibili_url;
DROP INDEX IF EXISTS learning_evidence.uq_learning_material_user_douyin_url;

CREATE UNIQUE INDEX IF NOT EXISTS uq_learning_material_user_remote_url
    ON learning_evidence.learning_material(user_id, public_url)
    WHERE storage_type = 'remote'
      AND source IN ('bilibili', 'douyin')
      AND public_url IS NOT NULL;
