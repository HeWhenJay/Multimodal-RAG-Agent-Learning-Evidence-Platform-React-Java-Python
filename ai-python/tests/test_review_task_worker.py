from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from threading import Event
import time

from app.review.card_rewrite_tasks import CardRewriteTaskRecord
from app.review.repository import DatabaseReviewTransaction, MaterialSourceRecord
from app.schemas.review import ReviewCardContent, ReviewCardRewritePreview
from app.workers.review_task_worker import ReviewGenerationTaskWorker


def material(material_id: int) -> MaterialSourceRecord:
    """构造恢复 worker 使用的最小资料记录。"""
    return MaterialSourceRecord(
        id=material_id,
        title=f"资料 {material_id}",
        user_id="user-1",
        document_type="mp4",
        material_status="READY",
        document_summary=None,
        index_request_version=1,
        updated_at=None,
    )


class QueueTransaction:
    """记录 worker 的原子领取参数，并模拟数据库事务提交。"""

    def __init__(self, candidates: list[MaterialSourceRecord]) -> None:
        self.candidates = candidates
        self.claim_calls: list[tuple[int, int]] = []

    def claim_review_generation_candidates(self, *, batch_size: int, stale_seconds: int):
        self.claim_calls.append((batch_size, stale_seconds))
        candidates = self.candidates[:batch_size]
        self.candidates = self.candidates[batch_size:]
        return candidates


class QueueRepository:
    """为 worker 测试提供可替换的事务仓储。"""

    def __init__(self, transaction: QueueTransaction) -> None:
        self.transaction_value = transaction

    @contextmanager
    def transaction(self):
        yield self.transaction_value


class BlockingService:
    """让测试可以观察多个资料是否同时进入模型调用。"""

    def __init__(self) -> None:
        self.started = Event()
        self.release = Event()
        self.calls: list[int] = []

    def generate_material(self, material_id: int, user_id: str) -> None:
        self.calls.append(material_id)
        self.started.set()
        self.release.wait(timeout=3)


class CardRewriteQueueRepository:
    """模拟共享 PostgreSQL 租约，终态只能由当前 owner 写入一次。"""

    def __init__(self, task: CardRewriteTaskRecord) -> None:
        self.task = task
        self.claim_workers: list[str] = []
        self.publish_count = 0

    def claim(self, *, worker_id: str, batch_size: int, lease_seconds: int):
        del batch_size
        now = datetime.now(timezone.utc)
        claimable = self.task.status == "QUEUED" or (
            self.task.status == "RUNNING"
            and (self.task.lease_until is None or self.task.lease_until <= now)
        )
        if not claimable:
            return []
        self.claim_workers.append(worker_id)
        self.task = replace(
            self.task,
            status="RUNNING",
            attempt_count=self.task.attempt_count + 1,
            locked_by=worker_id,
            lease_until=now + timedelta(seconds=lease_seconds),
            updated_at=now,
        )
        return [self.task]

    def complete(self, task_id, worker_id, result, progress):
        if self.task.task_id != task_id or self.task.status != "RUNNING" or self.task.locked_by != worker_id:
            return False
        self.publish_count += 1
        self.task = replace(
            self.task,
            status="SUCCEEDED",
            result=result,
            progress=progress,
            locked_by=None,
            lease_until=None,
            updated_at=datetime.now(timezone.utc),
        )
        return True

    def fail(self, task_id, worker_id, error, progress):
        if self.task.task_id != task_id or self.task.status != "RUNNING" or self.task.locked_by != worker_id:
            return False
        self.task = replace(
            self.task,
            status="FAILED",
            error=error,
            progress=progress,
            locked_by=None,
            lease_until=None,
            updated_at=datetime.now(timezone.utc),
        )
        return True


class CardRewriteService(BlockingService):
    """记录耐久 worker 对单卡模型服务的实际调用次数。"""

    def __init__(self) -> None:
        super().__init__()
        self.card_calls: list[tuple[int, str, str]] = []

    def preview_card_rewrite(self, card_id, payload, user_id):
        self.card_calls.append((card_id, payload.instruction, user_id))
        return ReviewCardRewritePreview(
            cardId=card_id,
            mode=payload.mode,
            original=ReviewCardContent(question="原问题", answer="原答案"),
            proposed=ReviewCardContent(question="新问题", answer="新答案"),
            evidenceRefs=[],
            modelName="test-model",
        )


def wait_for_call_count(service: BlockingService, count: int) -> None:
    """等待后台线程达到预期调用数，避免测试依赖固定 sleep。"""
    deadline = time.monotonic() + 3
    while len(service.calls) < count and time.monotonic() < deadline:
        time.sleep(0.01)


def test_worker_claims_queued_and_stale_tasks_with_configured_limits(monkeypatch) -> None:
    """worker 应把排队和超时任务交给数据库原子领取，并传递租约参数。"""
    monkeypatch.setenv("REVIEW_TASK_WORKER_BATCH_SIZE", "3")
    monkeypatch.setenv("REVIEW_TASK_WORKER_STALE_SECONDS", "900")
    transaction = QueueTransaction([material(1), material(2), material(3)])
    service = BlockingService()
    worker = ReviewGenerationTaskWorker(
        repository=QueueRepository(transaction),
        service=service,
        max_workers=2,
        card_task_repository=None,
    )
    try:
        summary = worker.run_once()
        assert summary["claimed"] == 2
        assert summary["submitted"] == 2
        assert transaction.claim_calls == [(2, 900)]
        wait_for_call_count(service, 2)
        assert sorted(service.calls) == [1, 2]
    finally:
        service.release.set()
        worker.close(wait=True)


def test_worker_releases_slots_and_submits_next_batch_after_completion(monkeypatch) -> None:
    """前一批模型调用完成后必须释放并发槽，继续处理剩余资料。"""
    monkeypatch.setenv("REVIEW_TASK_WORKER_BATCH_SIZE", "16")
    transaction = QueueTransaction([material(1), material(2), material(3)])
    service = BlockingService()
    worker = ReviewGenerationTaskWorker(
        repository=QueueRepository(transaction),
        service=service,
        max_workers=2,
        card_task_repository=None,
    )
    try:
        first = worker.run_once()
        assert first["submitted"] == 2
        wait_for_call_count(service, 2)
        service.release.set()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and worker._active:
            worker._remove_finished()
            time.sleep(0.01)

        second = worker.run_once()
        assert second["claimed"] == 1
        assert second["submitted"] == 1
        wait_for_call_count(service, 3)
        assert sorted(service.calls) == [1, 2, 3]
    finally:
        service.release.set()
        worker.close(wait=True)


def test_worker_reclaims_stale_card_rewrite_and_publishes_exactly_once(monkeypatch) -> None:
    """新 worker 可重领过期 RUNNING；旧 owner 和重复轮询都不能再次发布。"""
    monkeypatch.setenv("REVIEW_TASK_WORKER_STALE_SECONDS", "60")
    now = datetime.now(timezone.utc)
    task = CardRewriteTaskRecord(
        task_id="card-rewrite-stale",
        card_id=81,
        user_id="42",
        instruction="改成列表",
        mode="SOURCE_FIRST",
        status="RUNNING",
        progress={"events": []},
        result=None,
        error=None,
        attempt_count=1,
        locked_by="worker-old",
        lease_until=now - timedelta(seconds=1),
        created_at=now - timedelta(minutes=5),
        updated_at=now - timedelta(minutes=2),
    )
    card_repository = CardRewriteQueueRepository(task)
    material_transaction = QueueTransaction([])
    service = CardRewriteService()
    worker = ReviewGenerationTaskWorker(
        repository=QueueRepository(material_transaction),
        service=service,
        worker_id="worker-new",
        max_workers=1,
        card_task_repository=card_repository,
    )
    try:
        summary = worker.run_once()
        assert summary["card_rewrite_claimed"] == 1
        deadline = time.monotonic() + 3
        while worker._active and time.monotonic() < deadline:
            worker._remove_finished()
            time.sleep(0.01)

        assert card_repository.claim_workers == ["worker-new"]
        assert service.card_calls == [(81, "改成列表", "42")]
        assert card_repository.task.status == "SUCCEEDED"
        assert card_repository.task.attempt_count == 2
        assert card_repository.publish_count == 1
        assert card_repository.complete(
            "card-rewrite-stale",
            "worker-old",
            {"late": True},
            {"stageCode": "late"},
        ) is False

        second = worker.run_once()
        assert second["claimed"] == 0
        assert card_repository.publish_count == 1
        assert service.card_calls == [(81, "改成列表", "42")]
    finally:
        worker.close(wait=True)


def test_claim_sql_marks_recovery_progress_after_row_lock() -> None:
    """数据库领取必须在同一事务内写入恢复进度，供前端显示而非永久卡住。"""
    class RecordingCursor:
        """返回一条可领取资料并记录 SELECT/UPDATE。"""

        def __init__(self) -> None:
            self.statements: list[str] = []
            self.params: list[tuple[object, ...]] = []
            self.rowcount = 1
            self._fetchall_calls = 0

        def execute(self, statement, params=()):
            self.statements.append(str(statement))
            self.params.append(tuple(params))

        def fetchall(self):
            self._fetchall_calls += 1
            if self._fetchall_calls == 1:
                return [
                    {
                        "id": 42,
                        "title": "Redis 缓存穿透",
                        "user_id": "user-1",
                        "document_type": "mp4",
                        "status": "READY",
                        "document_summary": None,
                        "index_request_version": 1,
                        "updated_at": None,
                        "review_generation_progress": {"stageCode": "review.queued"},
                    }
                ]
            return []

    cursor = RecordingCursor()
    transaction = DatabaseReviewTransaction(cursor, "learning_evidence")
    transaction._statement = lambda query: query  # type: ignore[method-assign]

    claimed = transaction.claim_review_generation_candidates(batch_size=4, stale_seconds=1200)

    assert [item.id for item in claimed] == [42]
    assert "FOR UPDATE OF rm SKIP LOCKED" in cursor.statements[0]
    update_params = cursor.params[1]
    progress = json.loads(str(update_params[1]))
    assert progress["stageCode"] == "review.recovery.claimed"
    assert progress["status"] == "RUNNING"
