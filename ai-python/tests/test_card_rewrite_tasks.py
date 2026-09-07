"""单卡片改写 PostgreSQL 任务仓储的事务与租约测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.review.card_rewrite_tasks import PostgresCardRewriteTaskRepository


NOW = datetime(2026, 9, 6, 1, 0, tzinfo=timezone.utc)


def task_row(**overrides):
    row = {
        "id": "card-rewrite-1",
        "card_id": 81,
        "user_id": "42",
        "instruction": "改成列表",
        "mode": "SOURCE_FIRST",
        "status": "RUNNING",
        "progress": {"events": []},
        "result": None,
        "error": None,
        "attempt_count": 1,
        "locked_by": "worker-old",
        "lease_until": NOW - timedelta(seconds=1),
        "created_at": NOW - timedelta(minutes=5),
        "updated_at": NOW - timedelta(minutes=2),
    }
    return {**row, **overrides}


class ScriptedCursor:
    """按测试给定的 fetch 结果记录 PostgreSQL 语句。"""

    def __init__(self, *, fetchone=(), fetchall=(), rowcount: int = 1) -> None:
        self.fetchone_values = list(fetchone)
        self.fetchall_values = list(fetchall)
        self.rowcount = rowcount
        self.statements: list[str] = []
        self.params: list[tuple[object, ...]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def execute(self, statement, params=()):
        self.statements.append(" ".join(str(statement).split()))
        self.params.append(tuple(params))

    def fetchone(self):
        return self.fetchone_values.pop(0) if self.fetchone_values else None

    def fetchall(self):
        return self.fetchall_values.pop(0) if self.fetchall_values else []


class FakeConnection:
    def __init__(self, cursor: ScriptedCursor) -> None:
        self.cursor_value = cursor

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def cursor(self):
        return self.cursor_value


def repository_with(cursor: ScriptedCursor) -> PostgresCardRewriteTaskRepository:
    repository = PostgresCardRewriteTaskRepository("postgresql://unused")
    repository._connect = lambda: FakeConnection(cursor)  # type: ignore[method-assign]
    repository._sql = lambda statement: statement  # type: ignore[method-assign]
    return repository


def test_enqueue_reuses_matching_active_task_after_locking_owned_card() -> None:
    """同 owner、同卡片、同请求只返回原任务，不重复插入。"""
    active = task_row(status="QUEUED", attempt_count=0, locked_by=None, lease_until=None)
    cursor = ScriptedCursor(fetchone=({"id": 81}, active))
    repository = repository_with(cursor)

    result = repository.enqueue(
        task_id="card-rewrite-new",
        card_id=81,
        user_id="42",
        instruction="改成列表",
        mode="SOURCE_FIRST",
        progress={"events": []},
    )

    assert result is not None and result.task_id == "card-rewrite-1"
    assert len(cursor.statements) == 2
    assert "FOR UPDATE OF c" in cursor.statements[0]
    assert cursor.params[0] == (81, "42")
    assert "status IN ('QUEUED', 'RUNNING')" in cursor.statements[1]


def test_enqueue_rejects_card_owned_by_another_user_before_task_lookup() -> None:
    """卡片 owner 不匹配时不查询或创建任何任务。"""
    cursor = ScriptedCursor(fetchone=(None,))
    repository = repository_with(cursor)

    result = repository.enqueue(
        task_id="card-rewrite-new",
        card_id=81,
        user_id="other-user",
        instruction="改成列表",
        mode="SOURCE_FIRST",
        progress={"events": []},
    )

    assert result is None
    assert len(cursor.statements) == 1
    assert cursor.params[0] == (81, "other-user")


def test_enqueue_supersedes_different_active_request_before_insert() -> None:
    """同一卡片的新指令先终止旧活动任务，再创建唯一的新任务。"""
    active = task_row(status="RUNNING")
    created = task_row(
        id="card-rewrite-new",
        instruction="改成三步回答",
        status="QUEUED",
        attempt_count=0,
        locked_by=None,
        lease_until=None,
        created_at=NOW,
        updated_at=NOW,
    )
    cursor = ScriptedCursor(fetchone=({"id": 81}, active, created))
    repository = repository_with(cursor)

    result = repository.enqueue(
        task_id="card-rewrite-new",
        card_id=81,
        user_id="42",
        instruction="改成三步回答",
        mode="SOURCE_FIRST",
        progress={"events": []},
    )

    assert result is not None and result.task_id == "card-rewrite-new"
    assert len(cursor.statements) == 4
    assert "SET status = 'FAILED'" in cursor.statements[2]
    assert "INSERT INTO" in cursor.statements[3]


def test_claim_reclaims_expired_running_task_with_skip_locked_and_new_owner() -> None:
    """租约过期的 RUNNING 可由新 worker 原子重领。"""
    stale = task_row()
    claimed = task_row(
        attempt_count=2,
        locked_by="worker-new",
        lease_until=NOW + timedelta(minutes=20),
        updated_at=NOW,
    )
    cursor = ScriptedCursor(fetchall=([stale],), fetchone=(claimed,))
    repository = repository_with(cursor)

    result = repository.claim(worker_id="worker-new", batch_size=4, lease_seconds=1200)

    assert len(result) == 1
    assert result[0].locked_by == "worker-new"
    assert result[0].attempt_count == 2
    assert "status = 'RUNNING'" in cursor.statements[0]
    assert "lease_until IS NULL OR lease_until <= %s" in cursor.statements[0]
    assert "FOR UPDATE SKIP LOCKED" in cursor.statements[0]
    assert "attempt_count = attempt_count + 1" in cursor.statements[1]
    assert cursor.params[1][1] == "worker-new"


def test_complete_requires_current_worker_and_running_status() -> None:
    """终态更新带 owner 围栏；第一次发布后相同写入应返回 false。"""
    cursor = ScriptedCursor(rowcount=1)
    repository = repository_with(cursor)

    assert repository.complete(
        "card-rewrite-1",
        "worker-new",
        {"cardId": 81},
        {"stageCode": "rewrite.card.completed"},
    ) is True
    assert "status = 'RUNNING' AND locked_by = %s" in cursor.statements[0]
    assert cursor.params[0][-2:] == ("card-rewrite-1", "worker-new")

    cursor.rowcount = 0
    assert repository.complete(
        "card-rewrite-1",
        "worker-old",
        {"cardId": 81, "late": True},
        {"stageCode": "rewrite.card.completed"},
    ) is False
