"""学习知识点的 PostgreSQL 仓储。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import json
import os
import re
from typing import Any, Protocol

from app.repositories.rag_control import MaterialRecord, resolve_database_url


DEFAULT_SCHEMA = "learning_evidence"
SCHEMA_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class LearningPointDraft:
    source_key: str
    title: str
    summary_text: str
    raw_text: str
    start_time: str | None
    end_time: str | None
    evidence_ids_json: str
    evidence_refs_json: str
    source_channel: str


@dataclass(frozen=True)
class LearningPointRecord:
    id: int
    material_id: int
    user_id: str
    index_request_version: int
    source_key: str
    title: str
    summary_text: str
    raw_text: str
    corrected_text: str | None
    start_time: str | None
    end_time: str | None
    evidence_ids_json: str
    evidence_refs_json: str
    source_channel: str
    importance: str
    organization_status: str
    review_status: str
    user_note: str | None
    created_at: datetime | None
    updated_at: datetime | None


class LearningTransaction(Protocol):
    def find_material(self, material_id: int, user_id: str) -> MaterialRecord | None: ...
    def list_points(self, material_id: int, user_id: str, index_request_version: int) -> list[LearningPointRecord]: ...
    def upsert_points(self, material: MaterialRecord, drafts: list[LearningPointDraft]) -> list[LearningPointRecord]: ...
    def find_points(self, point_ids: list[int], material_id: int, user_id: str, index_request_version: int) -> list[LearningPointRecord]: ...
    def find_current_point(self, point_id: int, user_id: str) -> LearningPointRecord | None: ...
    def update_point(self, point: LearningPointRecord, **fields: object) -> LearningPointRecord | None: ...


class LearningRepositoryProtocol(Protocol):
    def transaction(self) -> Iterator[LearningTransaction]: ...


class DatabaseLearningTransaction:
    def __init__(self, cursor: Any, schema: str) -> None:
        self._cursor = cursor
        self._schema = schema

    def find_material(self, material_id: int, user_id: str) -> MaterialRecord | None:
        self._cursor.execute(
            self._statement("SELECT * FROM {schema}.learning_material WHERE id = %s AND user_id = %s"),
            (material_id, user_id),
        )
        row = self._cursor.fetchone()
        return self._to_material(row) if row else None

    def list_points(self, material_id: int, user_id: str, index_request_version: int) -> list[LearningPointRecord]:
        self._cursor.execute(
            self._statement(
                """
                SELECT point.*,
                       CASE WHEN EXISTS (
                           SELECT 1 FROM {schema}.learning_review_card card
                           WHERE card.material_id = point.material_id
                             AND card.user_id = point.user_id
                             AND card.source_key = CONCAT('learning-point:', point.id, ':v', point.index_request_version)
                             AND card.active = TRUE
                       ) THEN 'ADDED' ELSE 'NOT_SELECTED' END AS review_status
                FROM {schema}.learning_knowledge_point point
                WHERE point.material_id = %s AND point.user_id = %s AND point.index_request_version = %s
                ORDER BY point.id ASC
                """
            ),
            (material_id, user_id, index_request_version),
        )
        return [self._to_point(row) for row in self._cursor.fetchall()]

    def upsert_points(self, material: MaterialRecord, drafts: list[LearningPointDraft]) -> list[LearningPointRecord]:
        self._lock_current_material(material)
        for draft in drafts:
            self._cursor.execute(
                self._statement(
                    """
                    INSERT INTO {schema}.learning_knowledge_point (
                        material_id, user_id, index_request_version, source_key, title,
                        summary_text, raw_text, start_time, end_time, evidence_ids,
                        evidence_refs, source_channel
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s)
                    ON CONFLICT (material_id, index_request_version, source_key) DO UPDATE SET
                        title = EXCLUDED.title,
                        summary_text = CASE
                            WHEN {schema}.learning_knowledge_point.summary_text = {schema}.learning_knowledge_point.raw_text
                            THEN EXCLUDED.summary_text
                            ELSE {schema}.learning_knowledge_point.summary_text
                        END,
                        raw_text = EXCLUDED.raw_text,
                        start_time = EXCLUDED.start_time,
                        end_time = EXCLUDED.end_time,
                        evidence_ids = EXCLUDED.evidence_ids,
                        evidence_refs = EXCLUDED.evidence_refs,
                        source_channel = EXCLUDED.source_channel,
                        updated_at = CURRENT_TIMESTAMP
                    """
                ),
                (
                    material.id, material.user_id, material.index_request_version, draft.source_key,
                    draft.title, draft.summary_text, draft.raw_text, draft.start_time, draft.end_time,
                    draft.evidence_ids_json, draft.evidence_refs_json, draft.source_channel,
                ),
            )
        return self.list_points(material.id, material.user_id, material.index_request_version)

    def find_points(self, point_ids: list[int], material_id: int, user_id: str, index_request_version: int) -> list[LearningPointRecord]:
        if not point_ids:
            return []
        self._cursor.execute(
            self._statement(
                """
                SELECT point.*,
                       CASE WHEN EXISTS (
                           SELECT 1 FROM {schema}.learning_review_card card
                           WHERE card.material_id = point.material_id
                             AND card.user_id = point.user_id
                             AND card.source_key = CONCAT('learning-point:', point.id, ':v', point.index_request_version)
                             AND card.active = TRUE
                       ) THEN 'ADDED' ELSE 'NOT_SELECTED' END AS review_status
                FROM {schema}.learning_knowledge_point point
                WHERE point.id = ANY(%s::BIGINT[]) AND point.material_id = %s
                  AND point.user_id = %s AND point.index_request_version = %s
                ORDER BY point.id ASC
                """
            ),
            (point_ids, material_id, user_id, index_request_version),
        )
        return [self._to_point(row) for row in self._cursor.fetchall()]

    def find_current_point(self, point_id: int, user_id: str) -> LearningPointRecord | None:
        self._cursor.execute(
            self._statement(
                """
                SELECT point.*,
                       CASE WHEN EXISTS (
                           SELECT 1 FROM {schema}.learning_review_card card
                           WHERE card.material_id = point.material_id
                             AND card.user_id = point.user_id
                             AND card.source_key = CONCAT('learning-point:', point.id, ':v', point.index_request_version)
                             AND card.active = TRUE
                       ) THEN 'ADDED' ELSE 'NOT_SELECTED' END AS review_status
                FROM {schema}.learning_knowledge_point point
                JOIN {schema}.learning_material material
                  ON material.id = point.material_id AND material.user_id = point.user_id
                WHERE point.id = %s AND point.user_id = %s
                  AND point.index_request_version = material.index_request_version
                """
            ),
            (point_id, user_id),
        )
        row = self._cursor.fetchone()
        return self._to_point(row) if row else None

    def update_point(self, point: LearningPointRecord, **fields: object) -> LearningPointRecord | None:
        allowed = {"summary_text", "corrected_text", "importance", "organization_status", "user_note"}
        if not fields or set(fields) - allowed:
            raise ValueError("包含不可修改的学习知识点字段")
        assignments = ", ".join(f"{name} = %s" for name in fields)
        params = [*fields.values(), point.id, point.user_id, point.index_request_version]
        self._cursor.execute(
            self._statement(
                f"""
                UPDATE {{schema}}.learning_knowledge_point
                SET {assignments}, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s AND user_id = %s AND index_request_version = %s
                RETURNING id
                """
            ),
            params,
        )
        row = self._cursor.fetchone()
        return self.find_current_point(point.id, point.user_id) if row else None

    def _lock_current_material(self, material: MaterialRecord) -> None:
        self._cursor.execute(
            self._statement(
                "SELECT id, index_request_version, status FROM {schema}.learning_material WHERE id = %s AND user_id = %s FOR UPDATE"
            ),
            (material.id, material.user_id),
        )
        row = self._cursor.fetchone()
        if row is None:
            raise RuntimeError("学习资料不存在")
        if int(row.get("index_request_version") or 0) != material.index_request_version:
            raise RuntimeError("学习资料索引版本已变化，请刷新后重试")
        if str(row.get("status") or "") not in {"READY", "PARTIAL"}:
            raise RuntimeError("学习资料尚未完成索引")

    def _statement(self, sql: str) -> str:
        return sql.format(schema=self._schema)

    @staticmethod
    def _to_material(row: dict[str, Any]) -> MaterialRecord:
        return MaterialRecord(
            id=int(row["id"]), title=str(row["title"]), user_id=str(row["user_id"]),
            document_type=str(row["document_type"]), source=row.get("source"), status=str(row["status"]),
            parser=row.get("parser"), document_summary=row.get("document_summary"),
            chunk_count=int(row.get("chunk_count") or 0), original_filename=row.get("original_filename"),
            original_file_path=row.get("original_file_path"), storage_type=row.get("storage_type"),
            object_key=row.get("object_key"), public_url=row.get("public_url"),
            active_index_job_id=row.get("active_index_job_id"),
            index_request_version=int(row.get("index_request_version") or 0),
            created_at=row.get("created_at"), updated_at=row.get("updated_at"),
        )

    @staticmethod
    def _to_point(row: dict[str, Any]) -> LearningPointRecord:
        def serialized(value: object, fallback: str) -> str:
            if isinstance(value, str):
                return value
            return json.dumps(value if value is not None else json.loads(fallback), ensure_ascii=False, separators=(",", ":"))
        return LearningPointRecord(
            id=int(row["id"]), material_id=int(row["material_id"]), user_id=str(row["user_id"]),
            index_request_version=int(row["index_request_version"]), source_key=str(row["source_key"]),
            title=str(row["title"]), summary_text=str(row["summary_text"]), raw_text=str(row["raw_text"]),
            corrected_text=row.get("corrected_text"), start_time=row.get("start_time"), end_time=row.get("end_time"),
            evidence_ids_json=serialized(row.get("evidence_ids"), "[]"),
            evidence_refs_json=serialized(row.get("evidence_refs"), "[]"), source_channel=str(row["source_channel"]),
            importance=str(row["importance"]), organization_status=str(row["organization_status"]),
            review_status=str(row["review_status"]), user_note=row.get("user_note"),
            created_at=row.get("created_at"), updated_at=row.get("updated_at"),
        )


class LearningRepository:
    def __init__(self, database_url: str | None = None, schema: str | None = None) -> None:
        self._database_url = database_url or resolve_database_url()
        value = schema or os.getenv("RAG_DATABASE_SCHEMA", DEFAULT_SCHEMA)
        if not SCHEMA_PATTERN.fullmatch(value):
            raise RuntimeError("RAG_DATABASE_SCHEMA 必须是合法的 PostgreSQL schema 标识符")
        self._schema = value

    @contextmanager
    def transaction(self) -> Iterator[LearningTransaction]:
        if not self._database_url:
            raise RuntimeError("未配置 RAG_CONTROL_DATABASE_URL、RAG_DATABASE_URL 或 DATABASE_URL")
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError("学习模块仓储需要安装 psycopg[binary]") from exc
        connection = psycopg.connect(self._database_url, row_factory=dict_row)
        try:
            with connection:
                with connection.cursor() as cursor:
                    yield DatabaseLearningTransaction(cursor, self._schema)
        finally:
            connection.close()
