"""单卡片 AI 改写的 PostgreSQL 耐久任务仓储。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
import re
from typing import Any, Protocol


SCHEMA_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ACTIVE_STATUSES = ("QUEUED", "RUNNING")


@dataclass(frozen=True)
class CardRewriteTaskRecord:
    """API 和 worker 共用的单卡改写任务快照。"""

    task_id: str
    card_id: int
    user_id: str
    instruction: str
    mode: str
    status: str
    progress: dict[str, Any]
    result: dict[str, Any] | None
    error: str | None
    attempt_count: int
    locked_by: str | None
    lease_until: datetime | None
    created_at: datetime
    updated_at: datetime


class CardRewriteTaskRepositoryProtocol(Protocol):
    """单卡改写控制面和 worker 所需的最小仓储接口。"""

    def enqueue(
        self,
        *,
        task_id: str,
        card_id: int,
        user_id: str,
        instruction: str,
        mode: str,
        progress: dict[str, Any],
    ) -> CardRewriteTaskRecord | None: ...

    def get_latest(self, card_id: int, user_id: str) -> CardRewriteTaskRecord | None: ...

    def get(self, task_id: str, card_id: int, user_id: str) -> CardRewriteTaskRecord | None: ...

    def invalidate(self, card_id: int, user_id: str, progress: dict[str, Any], error: str) -> bool: ...

    def claim(
        self,
        *,
        worker_id: str,
        batch_size: int,
        lease_seconds: int,
    ) -> list[CardRewriteTaskRecord]: ...

    def complete(
        self,
        task_id: str,
        worker_id: str,
        result: dict[str, Any],
        progress: dict[str, Any],
    ) -> bool: ...

    def fail(self, task_id: str, worker_id: str, error: str, progress: dict[str, Any]) -> bool: ...


class PostgresCardRewriteTaskRepository:
    """用行锁、SKIP LOCKED 和 worker 所有权围栏持久化单卡改写。"""

    def __init__(self, database_url: str | None = None, schema: str | None = None) -> None:
        self.database_url = database_url or resolve_database_url()
        self.schema = schema or os.getenv("RAG_DATABASE_SCHEMA", "learning_evidence")
        if not SCHEMA_PATTERN.fullmatch(self.schema):
            raise RuntimeError("RAG_DATABASE_SCHEMA 必须是合法的 PostgreSQL schema 标识符")

    def enqueue(
        self,
        *,
        task_id: str,
        card_id: int,
        user_id: str,
        instruction: str,
        mode: str,
        progress: dict[str, Any],
    ) -> CardRewriteTaskRecord | None:
        """锁定卡片后复用相同活动请求，或原子替代旧请求并入队。"""
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    self._sql(
                        """
                        SELECT c.id
                        FROM {schema}.learning_review_card c
                        JOIN {schema}.learning_material lm
                          ON lm.id = c.material_id AND lm.user_id = c.user_id
                        WHERE c.id = %s AND c.user_id = %s AND c.active = TRUE
                        FOR UPDATE OF c
                        """
                    ),
                    (card_id, user_id),
                )
                if cursor.fetchone() is None:
                    return None
                cursor.execute(
                    self._sql(
                        """
                        SELECT *
                        FROM {schema}.learning_review_card_rewrite_task
                        WHERE card_id = %s AND user_id = %s
                          AND status IN ('QUEUED', 'RUNNING')
                        ORDER BY created_at DESC, id DESC
                        LIMIT 1
                        FOR UPDATE
                        """
                    ),
                    (card_id, user_id),
                )
                active = cursor.fetchone()
                if (
                    active is not None
                    and str(active.get("instruction") or "") == instruction
                    and str(active.get("mode") or "") == mode
                ):
                    return self._from_row(active)
                if active is not None:
                    message = "已提交新的改写要求，本任务结果不再使用"
                    superseded = append_progress(
                        active.get("progress"),
                        progress_event(
                            "rewrite.card.superseded",
                            "已由新任务替代",
                            message,
                            "FAILED",
                            100,
                        ),
                    )
                    cursor.execute(
                        self._sql(
                            """
                            UPDATE {schema}.learning_review_card_rewrite_task
                            SET status = 'FAILED', progress = %s::jsonb, error = %s,
                                locked_by = NULL, lease_until = NULL,
                                finished_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                            WHERE id = %s AND status IN ('QUEUED', 'RUNNING')
                            """
                        ),
                        (to_json(superseded), message, active["id"]),
                    )
                cursor.execute(
                    self._sql(
                        """
                        INSERT INTO {schema}.learning_review_card_rewrite_task (
                            id, card_id, user_id, instruction, mode, status, progress
                        )
                        VALUES (%s, %s, %s, %s, %s, 'QUEUED', %s::jsonb)
                        RETURNING *
                        """
                    ),
                    (task_id, card_id, user_id, instruction, mode, to_json(progress)),
                )
                created = cursor.fetchone()
                if created is None:
                    raise RuntimeError("创建单卡改写任务失败")
                return self._from_row(created)

    def get_latest(self, card_id: int, user_id: str) -> CardRewriteTaskRecord | None:
        """读取当前用户和卡片最近一个仍可恢复的任务。"""
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    self._sql(
                        """
                        SELECT *
                        FROM {schema}.learning_review_card_rewrite_task
                        WHERE card_id = %s AND user_id = %s AND invalidated_at IS NULL
                        ORDER BY created_at DESC, id DESC
                        LIMIT 1
                        """
                    ),
                    (card_id, user_id),
                )
                return self._from_row(cursor.fetchone())

    def get(self, task_id: str, card_id: int, user_id: str) -> CardRewriteTaskRecord | None:
        """按任务、卡片和 owner 联合读取，路径参数不能扩大访问范围。"""
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    self._sql(
                        """
                        SELECT *
                        FROM {schema}.learning_review_card_rewrite_task
                        WHERE id = %s AND card_id = %s AND user_id = %s
                        """
                    ),
                    (task_id, card_id, user_id),
                )
                return self._from_row(cursor.fetchone())

    def invalidate(self, card_id: int, user_id: str, progress: dict[str, Any], error: str) -> bool:
        """卡片内容变更后终止活动任务，并让 latest 恢复入口不可见。"""
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    self._sql(
                        """
                        UPDATE {schema}.learning_review_card_rewrite_task
                        SET status = CASE WHEN status IN ('QUEUED', 'RUNNING') THEN 'FAILED' ELSE status END,
                            progress = CASE WHEN status IN ('QUEUED', 'RUNNING') THEN %s::jsonb ELSE progress END,
                            error = CASE WHEN status IN ('QUEUED', 'RUNNING') THEN %s ELSE error END,
                            invalidated_at = CURRENT_TIMESTAMP,
                            finished_at = CASE
                                WHEN status IN ('QUEUED', 'RUNNING') THEN CURRENT_TIMESTAMP ELSE finished_at
                            END,
                            locked_by = NULL, lease_until = NULL, updated_at = CURRENT_TIMESTAMP
                        WHERE card_id = %s AND user_id = %s AND invalidated_at IS NULL
                        """
                    ),
                    (to_json(progress), error[:1000], card_id, user_id),
                )
                return cursor.rowcount > 0

    def claim(
        self,
        *,
        worker_id: str,
        batch_size: int,
        lease_seconds: int,
    ) -> list[CardRewriteTaskRecord]:
        """领取排队任务或租约过期的 RUNNING 任务。"""
        now = datetime.now(timezone.utc)
        lease_until = now + timedelta(seconds=max(10, int(lease_seconds)))
        safe_batch = max(1, min(100, int(batch_size)))
        claimed: list[CardRewriteTaskRecord] = []
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    self._sql(
                        """
                        SELECT *
                        FROM {schema}.learning_review_card_rewrite_task
                        WHERE invalidated_at IS NULL
                          AND (
                            status = 'QUEUED'
                            OR (status = 'RUNNING' AND (lease_until IS NULL OR lease_until <= %s))
                          )
                        ORDER BY created_at ASC, id ASC
                        LIMIT %s
                        FOR UPDATE SKIP LOCKED
                        """
                    ),
                    (now, safe_batch),
                )
                for row in cursor.fetchall():
                    progress = append_progress(
                        row.get("progress"),
                        progress_event(
                            "rewrite.card.generate",
                            "调用 AI 生成候选",
                            "AI 正在后台生成修改后的候选内容",
                            "RUNNING",
                            40,
                        ),
                    )
                    cursor.execute(
                        self._sql(
                            """
                            UPDATE {schema}.learning_review_card_rewrite_task
                            SET status = 'RUNNING', attempt_count = attempt_count + 1,
                                progress = %s::jsonb, locked_by = %s, lease_until = %s,
                                started_at = COALESCE(started_at, CURRENT_TIMESTAMP),
                                updated_at = CURRENT_TIMESTAMP
                            WHERE id = %s AND status IN ('QUEUED', 'RUNNING')
                            RETURNING *
                            """
                        ),
                        (to_json(progress), worker_id[:120], lease_until, row["id"]),
                    )
                    updated = cursor.fetchone()
                    if updated is not None:
                        claimed.append(self._from_row(updated))
        return claimed

    def complete(
        self,
        task_id: str,
        worker_id: str,
        result: dict[str, Any],
        progress: dict[str, Any],
    ) -> bool:
        """仅当前租约 owner 能发布结果，终态任务不会被重复覆盖。"""
        return self._finish(
            task_id,
            worker_id,
            status="SUCCEEDED",
            progress=progress,
            result=result,
            error=None,
        )

    def fail(self, task_id: str, worker_id: str, error: str, progress: dict[str, Any]) -> bool:
        """仅当前租约 owner 能写入失败终态。"""
        return self._finish(
            task_id,
            worker_id,
            status="FAILED",
            progress=progress,
            result=None,
            error=error[:1000],
        )

    def _finish(
        self,
        task_id: str,
        worker_id: str,
        *,
        status: str,
        progress: dict[str, Any],
        result: dict[str, Any] | None,
        error: str | None,
    ) -> bool:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    self._sql(
                        """
                        UPDATE {schema}.learning_review_card_rewrite_task
                        SET status = %s, progress = %s::jsonb, result = %s::jsonb,
                            error = %s, locked_by = NULL, lease_until = NULL,
                            finished_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                        WHERE id = %s AND status = 'RUNNING' AND locked_by = %s
                        """
                    ),
                    (status, to_json(progress), to_json(result), error, task_id, worker_id[:120]),
                )
                return cursor.rowcount == 1

    def _connect(self):
        if not self.database_url:
            raise RuntimeError("未配置 REVIEW_DATABASE_URL、RAG_DATABASE_URL 或 DATABASE_URL")
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError("单卡改写任务仓储需要安装 psycopg[binary]") from exc
        return psycopg.connect(self.database_url, row_factory=dict_row)

    def _sql(self, statement: str):
        from psycopg import sql

        return sql.SQL(statement).format(schema=sql.Identifier(self.schema))

    @staticmethod
    def _from_row(row: dict[str, Any] | None) -> CardRewriteTaskRecord | None:
        if row is None:
            return None
        return CardRewriteTaskRecord(
            task_id=str(row["id"]),
            card_id=int(row["card_id"]),
            user_id=str(row["user_id"]),
            instruction=str(row["instruction"]),
            mode=str(row["mode"]),
            status=str(row["status"]),
            progress=parse_json_object(row.get("progress")),
            result=parse_json_object(row.get("result")) if row.get("result") is not None else None,
            error=str(row["error"]) if row.get("error") else None,
            attempt_count=int(row.get("attempt_count") or 0),
            locked_by=str(row["locked_by"]) if row.get("locked_by") else None,
            lease_until=row.get("lease_until"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


def progress_event(
    stage_code: str,
    stage_label: str,
    message: str,
    status: str,
    percent: int,
    *,
    created_at: datetime | None = None,
) -> dict[str, Any]:
    """构造公开任务使用的稳定进度事件。"""
    return {
        "stageCode": stage_code,
        "stageLabel": stage_label,
        "message": message,
        "status": status,
        "percent": max(0, min(100, int(percent))),
        "createdAt": created_at or datetime.now(timezone.utc),
    }


def append_progress(current: object, event: dict[str, Any]) -> dict[str, Any]:
    """合并当前阶段，并只保留最近十二条事件。"""
    snapshot = parse_json_object(current)
    events = snapshot.get("events") if isinstance(snapshot.get("events"), list) else []
    return {**event, "events": [*events, event][-12:]}


def initial_card_rewrite_progress() -> dict[str, Any]:
    """生成任务入队时立即返回的进度。"""
    return append_progress(
        {},
        progress_event(
            "rewrite.card.queue",
            "后台排队",
            "已收到改写请求，任务将在后台继续执行",
            "RUNNING",
            0,
        ),
    )


def parse_json_object(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return {}


def to_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def resolve_database_url() -> str:
    return (
        os.getenv("REVIEW_DATABASE_URL", "").strip()
        or os.getenv("RAG_DATABASE_URL", "").strip()
        or os.getenv("DATABASE_URL", "").strip()
    )
