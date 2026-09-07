"""Python 增量迁移的多实例安全性测试。"""

from __future__ import annotations

import sys
from types import SimpleNamespace

from app.core.database_migrations import (
    MIGRATION_DIRECTORY,
    PYTHON_MIGRATION_LOCK_KEY,
    PYTHON_MIGRATIONS,
    apply_python_schema_migrations,
)


class FakeCursor:
    """记录迁移启动阶段执行的 SQL。"""

    def __init__(self) -> None:
        self.executed: list[tuple[str, object | None]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def execute(self, statement: str, params: object | None = None) -> None:
        self.executed.append((" ".join(statement.split()), params))

    def fetchone(self):
        # 所有迁移均视为已执行，本测试只核对启动锁顺序。
        return (1,)


class FakeConnection:
    """提供 psycopg 连接上下文所需的最小行为。"""

    def __init__(self, cursor: FakeCursor) -> None:
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def cursor(self) -> FakeCursor:
        return self._cursor


def test_migrations_take_transaction_lock_before_schema_checks(monkeypatch) -> None:
    """多实例启动时必须先获取数据库事务锁，再检查迁移版本。"""
    cursor = FakeCursor()
    fake_psycopg = SimpleNamespace(connect=lambda _url: FakeConnection(cursor))
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
    monkeypatch.setenv("AI_DATABASE_MIGRATIONS_ENABLED", "true")

    assert apply_python_schema_migrations("postgresql://unused") == []
    assert "pg_advisory_xact_lock" in cursor.executed[0][0]
    assert cursor.executed[0][1] == (PYTHON_MIGRATION_LOCK_KEY,)
    assert "CREATE SCHEMA" in cursor.executed[1][0]


def test_review_material_summary_migration_is_registered_and_idempotent() -> None:
    """复习摘要列必须进入启动迁移，并允许多实例或重复启动安全执行。"""
    filename = "20260802_0300_add_review_material_summary.sql"

    assert filename in PYTHON_MIGRATIONS
    sql = (MIGRATION_DIRECTORY / filename).read_text(encoding="utf-8")
    assert "ADD COLUMN IF NOT EXISTS summary TEXT" in " ".join(sql.split())


def test_review_material_order_migration_is_registered_and_idempotent() -> None:
    """资料拖拽顺序列和查询索引必须进入启动迁移。"""
    filename = "20260802_0400_add_review_material_display_order.sql"

    assert filename in PYTHON_MIGRATIONS
    sql = " ".join((MIGRATION_DIRECTORY / filename).read_text(encoding="utf-8").split())
    assert "ADD COLUMN IF NOT EXISTS display_order INTEGER" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_learning_review_material_user_order" in sql


def test_review_folder_migration_is_registered_and_idempotent() -> None:
    """复习文件夹和文档归属表必须随 Python 服务启动安全创建。"""
    filename = "20260803_0100_add_review_folders.sql"

    assert filename in PYTHON_MIGRATIONS
    sql = " ".join((MIGRATION_DIRECTORY / filename).read_text(encoding="utf-8").split())
    assert "CREATE TABLE IF NOT EXISTS learning_evidence.learning_review_folder" in sql
    assert "CREATE TABLE IF NOT EXISTS learning_evidence.learning_review_folder_material" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_learning_review_folder_material_folder" in sql


def test_review_folder_material_order_migration_is_registered_and_idempotent() -> None:
    """文件夹内文档顺序列、历史回填和查询索引必须进入启动迁移。"""
    filename = "20260805_0100_add_review_folder_material_display_order.sql"

    assert filename in PYTHON_MIGRATIONS
    sql = " ".join((MIGRATION_DIRECTORY / filename).read_text(encoding="utf-8").split())
    assert "ADD COLUMN IF NOT EXISTS display_order INTEGER" in sql
    assert "ROW_NUMBER() OVER" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_learning_review_folder_material_order" in sql


def test_review_query_index_migration_is_registered_and_idempotent() -> None:
    """复习中心高频过滤和排序条件必须有对应联合索引。"""
    filename = "20260805_0200_optimize_review_query_indexes.sql"

    assert filename in PYTHON_MIGRATIONS
    sql = " ".join((MIGRATION_DIRECTORY / filename).read_text(encoding="utf-8").split())
    assert "idx_learning_material_user_status_updated_id" in sql
    assert "idx_learning_review_material_user_status_version_material" in sql
    assert "idx_learning_review_card_user_active_due_material_id" in sql
    assert "idx_learning_review_card_material_user_active_id" in sql
    assert "idx_learning_review_log_user_reviewed_material" in sql


def test_registered_empty_remote_video_migration_stays_unchanged() -> None:
    """已经被部署登记的空迁移必须保持为空，新 DDL 使用新的版本号。"""
    filename = "20260807_0100_add_remote_video_platform_import_guard.sql"

    assert filename in PYTHON_MIGRATIONS
    assert not (MIGRATION_DIRECTORY / filename).read_text(encoding="utf-8")


def test_review_generation_repair_state_migration_is_registered() -> None:
    """多轮生成尝试、质量反馈和人工终态必须可安全迁移。"""
    filename = "20260803_0200_add_review_generation_repair_state.sql"

    assert filename in PYTHON_MIGRATIONS
    sql = " ".join((MIGRATION_DIRECTORY / filename).read_text(encoding="utf-8").split())
    assert "ADD COLUMN IF NOT EXISTS generation_attempts INTEGER" in sql
    assert "ADD COLUMN IF NOT EXISTS quality_feedback JSONB" in sql
    assert "NEEDS_REVIEW" in sql


def test_review_generation_progress_migration_is_registered() -> None:
    """复习生成阶段快照必须进入启动迁移并提供 JSONB 默认值。"""
    filename = "20260803_0300_add_review_generation_progress.sql"

    assert filename in PYTHON_MIGRATIONS
    sql = " ".join((MIGRATION_DIRECTORY / filename).read_text(encoding="utf-8").split())
    assert "ADD COLUMN IF NOT EXISTS generation_progress JSONB" in sql
    assert "DEFAULT '{}'::jsonb" in sql


def test_review_card_quality_state_migration_is_registered() -> None:
    """逐卡门禁状态必须由非破坏性迁移补齐，并支持快速读取待确认候选。"""
    filename = "20260905_0100_add_review_card_quality_state.sql"

    assert filename in PYTHON_MIGRATIONS
    sql = " ".join((MIGRATION_DIRECTORY / filename).read_text(encoding="utf-8").split())
    assert "ADD COLUMN IF NOT EXISTS quality_status VARCHAR(24)" in sql
    assert "ADD COLUMN IF NOT EXISTS quality_feedback JSONB" in sql
    assert "idx_learning_review_card_pending_quality" in sql


def test_review_card_rewrite_task_migration_is_registered() -> None:
    """单卡改写任务必须有 PostgreSQL 租约、活动任务唯一约束和领取索引。"""
    filename = "20260906_0100_create_review_card_rewrite_task.sql"

    assert filename in PYTHON_MIGRATIONS
    sql = " ".join((MIGRATION_DIRECTORY / filename).read_text(encoding="utf-8").split())
    assert "CREATE TABLE IF NOT EXISTS learning_evidence.learning_review_card_rewrite_task" in sql
    assert "locked_by VARCHAR(120)" in sql
    assert "lease_until TIMESTAMPTZ" in sql
    assert "uq_review_card_rewrite_task_active" in sql
    assert "WHERE status IN ('QUEUED', 'RUNNING')" in sql
    assert "idx_review_card_rewrite_task_claim" in sql


def test_learning_knowledge_point_migration_is_registered_and_user_scoped() -> None:
    """学习知识点必须保留只读原文，并由用户、资料和索引版本共同隔离。"""
    filename = "20260907_0100_create_learning_knowledge_points.sql"

    assert filename in PYTHON_MIGRATIONS
    sql = " ".join((MIGRATION_DIRECTORY / filename).read_text(encoding="utf-8").split())
    assert "CREATE TABLE IF NOT EXISTS learning_evidence.learning_knowledge_point" in sql
    assert "FOREIGN KEY (material_id, user_id)" in sql
    assert "UNIQUE (material_id, index_request_version, source_key)" in sql
    assert "raw_text TEXT NOT NULL" in sql
    assert "corrected_text TEXT" in sql


def test_remote_video_platform_guard_fix_uses_a_new_migration_version() -> None:
    """已登记过的空迁移不能承载新 DDL，既有数据库必须能执行新的修复版本。"""
    filename = "20260907_0200_fix_remote_video_platform_import_guard.sql"

    assert filename in PYTHON_MIGRATIONS
    sql = " ".join((MIGRATION_DIRECTORY / filename).read_text(encoding="utf-8").split())
    assert "DROP INDEX IF EXISTS learning_evidence.uq_learning_material_user_bilibili_url" in sql
    assert "DROP INDEX IF EXISTS learning_evidence.uq_learning_material_user_douyin_url" in sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_learning_material_user_remote_url" in sql
    assert not (MIGRATION_DIRECTORY / "20260807_0100_add_remote_video_platform_import_guard.sql").read_text(encoding="utf-8")
