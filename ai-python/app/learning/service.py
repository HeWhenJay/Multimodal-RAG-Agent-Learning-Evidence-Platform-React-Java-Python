"""学习知识点整理、无副作用预览与显式加入复习。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import mimetypes
from pathlib import Path
import re
from typing import Any, Callable

from app.core.result import BusinessError
from app.learning.repository import (
    LearningPointDraft,
    LearningPointRecord,
    LearningRepository,
    LearningRepositoryProtocol,
)
from app.learning.media import issue_learning_media_ticket, verify_learning_media_ticket
from app.review.fsrs_scheduler import FsrsReviewScheduler
from app.review.repository import MaterialSourceRecord, ReviewCardDraft, ReviewRepository
from app.schemas.learning import (
    LearningKnowledgePoint,
    LearningKnowledgePointUpdate,
    LearningReviewConfirmRequest,
    LearningReviewConfirmResult,
    LearningReviewDraft,
    LearningReviewPreview,
    LearningReviewSelection,
    LearningWorkspace,
)
from app.schemas.rag import Evidence
from app.storage.object_storage import build_rag_object_storage
from rag.retrievers.retrieval import create_rag_store


VIDEO_DOCUMENT_TYPES = {"mp4", "mov", "m4v", "webm", "mkv", "avi"}


@dataclass(frozen=True)
class LearningMediaSource:
    path: Path | None
    redirect_url: str | None
    filename: str
    content_type: str


class LearningService:
    """把既有 RAG evidence 转成可整理、可追溯的学习知识点。"""

    def __init__(
        self,
        *,
        repository: LearningRepositoryProtocol | None = None,
        review_repository: Any | None = None,
        store: Any | None = None,
        object_storage: Any | None = None,
        now_provider: Callable[[], datetime] | None = None,
    ) -> None:
        self.repository = repository or LearningRepository()
        self.review_repository = review_repository or ReviewRepository()
        self.store = store or create_rag_store()
        self.object_storage = object_storage
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))

    def workspace(self, material_id: int, user_id: str) -> LearningWorkspace:
        """首次进入时按当前索引版本幂等整理知识点。"""
        with self.repository.transaction() as transaction:
            material = transaction.find_material(material_id, user_id)
            if material is None:
                raise BusinessError("学习资料不存在")
            points = transaction.list_points(material.id, user_id, material.index_request_version)
        source_evidence_count = 0
        evidence_complete = True
        if material.status in {"READY", "PARTIAL"} and not points:
            evidences = self._list_full_evidences(material.id, material.chunk_count)
            source_evidence_count = len(evidences)
            evidence_complete = source_evidence_count >= material.chunk_count
            drafts = build_learning_point_drafts(evidences)
            if drafts and evidence_complete:
                with self.repository.transaction() as transaction:
                    points = transaction.upsert_points(material, drafts)
        elif points:
            # 已生成知识点时不能用知识点引用数反推原始 RAG 总量；版本内结果已完整持久化。
            source_evidence_count = material.chunk_count
        points = sorted(points, key=point_sort_key)
        return LearningWorkspace(
            materialId=material.id,
            title=material.title,
            documentType=material.document_type,
            materialStatus=material.status,
            documentSummary=material.document_summary,
            indexRequestVersion=material.index_request_version,
            indexedChunkCount=material.chunk_count,
            sourceEvidenceCount=source_evidence_count,
            evidenceComplete=evidence_complete,
            completenessMessage=(
                None if evidence_complete
                else f"资料包含 {material.chunk_count} 个原文片段，当前仅读取 {source_evidence_count} 个，请刷新或重新解析"
            ),
            playbackUrl=self._playback_url(material),
            points=[point_response(point) for point in points],
        )

    def open_media(self, material_id: int, ticket: str) -> LearningMediaSource:
        """验证短期票据后解析受控本地文件或 OSS 播放地址。"""
        try:
            user_id = verify_learning_media_ticket(ticket, material_id)
        except ValueError as exc:
            raise BusinessError("视频播放链接已失效，请返回学习页重试") from exc
        with self.repository.transaction() as transaction:
            material = transaction.find_material(material_id, user_id)
        if material is None:
            raise BusinessError("学习资料不存在")
        if material.document_type.lower() not in VIDEO_DOCUMENT_TYPES:
            raise BusinessError("当前资料不是可播放视频")
        filename = material.original_filename or material.title
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        if material.public_url and str(material.public_url).startswith(("https://", "http://")):
            return LearningMediaSource(None, material.public_url, filename, content_type)
        storage = self.object_storage or build_rag_object_storage()
        local_path = storage.local_path(material)
        if local_path is not None:
            return LearningMediaSource(local_path, None, filename, content_type)
        sign_url = getattr(getattr(storage, "bucket", None), "sign_url", None)
        object_key_for_material = getattr(storage, "object_key_for_material", None)
        if callable(sign_url) and callable(object_key_for_material):
            object_key = object_key_for_material(material)
            try:
                signed_url = str(sign_url("GET", object_key, 10 * 60))
            except Exception as exc:
                raise BusinessError("生成视频播放链接失败") from exc
            if signed_url.startswith(("https://", "http://")):
                return LearningMediaSource(None, signed_url, filename, content_type)
        raise BusinessError("当前视频没有可用的播放来源")

    def update_point(
        self,
        point_id: int,
        payload: LearningKnowledgePointUpdate,
        user_id: str,
    ) -> LearningKnowledgePoint:
        """仅更新人工整理字段，原文和 evidence 永远不接受客户端写入。"""
        fields = payload.model_dump(exclude_unset=True)
        if not fields:
            raise BusinessError("没有需要保存的修改")
        if "summaryText" in fields and not str(fields["summaryText"] or "").strip():
            raise BusinessError("知识摘要不能为空")
        mapped = {
            {"summaryText": "summary_text", "correctedText": "corrected_text", "userNote": "user_note"}.get(key, key): value
            for key, value in fields.items()
        }
        with self.repository.transaction() as transaction:
            # pointId 全局唯一，但仍以当前用户和当前索引版本读取，避免越权或修改旧版本。
            point = find_current_point(transaction, point_id, user_id)
            if point is None:
                raise BusinessError("学习知识点不存在或已过期")
            updated = transaction.update_point(point, **mapped)
        if updated is None:
            raise BusinessError("学习知识点保存失败，请刷新后重试")
        return point_response(updated)

    def preview_review(
        self,
        material_id: int,
        payload: LearningReviewSelection,
        user_id: str,
    ) -> LearningReviewPreview:
        """只生成返回值，不创建 review_material、卡片或 FSRS 状态。"""
        material, points = self._selected_points(material_id, payload.pointIds, user_id)
        return LearningReviewPreview(
            materialId=material.id,
            sourceVersion=material.index_request_version,
            cards=[review_draft(point) for point in points],
        )

    def confirm_review(
        self,
        payload: LearningReviewConfirmRequest,
        user_id: str,
    ) -> LearningReviewConfirmResult:
        """确认动作是学习内容进入现有复习表和 FSRS 排程的唯一入口。"""
        point_ids = [card.pointId for card in payload.cards]
        material, points = self._selected_points(payload.materialId, point_ids, user_id)
        if material.index_request_version != payload.sourceVersion:
            raise BusinessError("资料内容已更新，请重新预览后再确认")
        point_by_id = {point.id: point for point in points}
        now = self.now_provider().astimezone(timezone.utc)
        scheduler = FsrsReviewScheduler()
        review_drafts = [
            ReviewCardDraft(
                source_key=learning_point_source_key(card.pointId, payload.sourceVersion),
                question=card.question.strip(),
                answer=card.answer.strip(),
                hint=card.hint.strip() if card.hint else None,
                evidence_refs_json=point_by_id[card.pointId].evidence_refs_json,
                fsrs_card_json=scheduler.new_card_json(now),
                due_at=now,
            )
            for card in payload.cards
        ]
        material_source = MaterialSourceRecord(
            id=material.id,
            title=material.title,
            user_id=material.user_id,
            document_type=material.document_type,
            material_status=material.status,
            document_summary=material.document_summary,
            index_request_version=material.index_request_version,
            updated_at=material.updated_at,
        )
        point_id_by_key = {
            draft.source_key: point_id
            for draft, point_id in zip(review_drafts, point_ids, strict=True)
        }
        selected_keys = set(point_id_by_key)
        with self.review_repository.transaction() as transaction:
            locked_material = transaction.find_material(material.id, user_id)
            if locked_material is None or locked_material.index_request_version != payload.sourceVersion:
                raise BusinessError("资料内容已更新，请重新预览后再确认")
            if transaction.is_material_excluded(material.id, user_id):
                raise BusinessError("该资料已从复习中心移除")
            before = transaction.list_active_cards_for_material(material.id, user_id)
            before_keys = {card.source_key for card in before}
            transaction.publish_learning_cards(material_source, review_drafts)
            active = transaction.list_active_cards_for_material(material.id, user_id)
        selected_cards = [card for card in active if card.source_key in selected_keys]
        added_count = len([card for card in selected_cards if card.source_key not in before_keys])
        existing_count = len([card for card in selected_cards if card.source_key in before_keys])
        confirmed_keys = {card.source_key for card in selected_cards}
        confirmed_point_ids = [
            point_id_by_key[key]
            for key in point_id_by_key
            if key in confirmed_keys
        ]
        return LearningReviewConfirmResult(
            materialId=material.id,
            requestedCount=len(point_ids),
            addedCount=added_count,
            existingCount=existing_count,
            skippedCount=len(point_ids) - len(confirmed_point_ids),
            cardIds=[card.id for card in selected_cards],
            pointIds=confirmed_point_ids,
        )

    def _selected_points(self, material_id: int, point_ids: list[int], user_id: str):
        with self.repository.transaction() as transaction:
            material = transaction.find_material(material_id, user_id)
            if material is None:
                raise BusinessError("学习资料不存在")
            if material.status not in {"READY", "PARTIAL"}:
                raise BusinessError("学习资料尚未完成解析")
            points = transaction.find_points(point_ids, material.id, user_id, material.index_request_version)
        if len(points) != len(point_ids):
            raise BusinessError("部分学习知识点不存在、已过期或不属于当前用户")
        if any(point.organization_status == "IGNORED" for point in points):
            raise BusinessError("已忽略的知识点不能加入复习")
        order = {point_id: index for index, point_id in enumerate(point_ids)}
        return material, sorted(points, key=lambda item: order[item.id])

    def _list_full_evidences(self, material_id: int, expected_count: int) -> list[Evidence]:
        # 以索引终态记录的实际 chunk 数作为读取上限，长视频不会被固定常量静默截断。
        limit = max(1, int(expected_count))
        try:
            return self.store.list_evidences(f"material-{material_id}", limit, full_text=True)
        except TypeError:
            # 测试替身和旧扩展仍可提供标准 evidence 接口。
            return self.store.list_evidences(f"material-{material_id}", limit)

    @staticmethod
    def _playback_url(material: Any) -> str | None:
        if material.document_type.lower() not in VIDEO_DOCUMENT_TYPES:
            return None
        if str(material.storage_type or "").lower() == "remote":
            return None
        ticket = issue_learning_media_ticket(material.id, material.user_id)
        return f"/api/learning/media/{material.id}?ticket={ticket}"


def find_current_point(transaction: Any, point_id: int, user_id: str) -> LearningPointRecord | None:
    """通过 point 自带资料版本查询；数据库实现提供专用快捷方法。"""
    finder = getattr(transaction, "find_current_point", None)
    if callable(finder):
        return finder(point_id, user_id)
    # 单元测试替身可直接实现 point_by_id，避免扩大仓储测试表面。
    value = getattr(transaction, "point_by_id", {}).get(point_id)
    return value if value is not None and value.user_id == user_id else None


def build_learning_point_drafts(evidences: list[Evidence]) -> list[LearningPointDraft]:
    """优先用视频片段摘要做知识点，并把同时间段字幕/OCR 保存在原文层。"""
    meaningful = [item for item in evidences if clean_text(item.snippet)]
    summaries = [item for item in meaningful if is_summary_evidence(item)]
    raw_evidences = [item for item in meaningful if not is_summary_evidence(item) and not is_video_metadata(item)]
    anchors = summaries or raw_evidences
    drafts: list[LearningPointDraft] = []
    seen_keys: set[str] = set()
    for anchor in anchors:
        contributors = overlapping_raw_evidences(anchor, raw_evidences) if summaries else [anchor]
        if summaries and not contributors:
            # 摘要没有可追溯的字幕/OCR 时不能冒充原始文字。
            continue
        refs = unique_evidences([anchor, *contributors])
        evidence_ids = [item.evidenceId for item in refs]
        source_key = sha256("\n".join(evidence_ids).encode("utf-8")).hexdigest()[:40]
        if source_key in seen_keys:
            continue
        seen_keys.add(source_key)
        raw_text = "\n\n".join(dict.fromkeys(original_evidence_text(item) for item in contributors))
        summary_text = clean_text(anchor.snippet)[:5000]
        if not summaries:
            summary_text = local_summary(summary_text)
        title = point_title(anchor, summary_text)
        reference_payloads = [
            item.model_copy(update={"snippet": original_evidence_text(item)}).model_dump(mode="json")
            for item in refs
        ]
        drafts.append(
            LearningPointDraft(
                source_key=source_key,
                title=title,
                summary_text=summary_text,
                raw_text=raw_text or summary_text,
                start_time=anchor.startTime or first_value(contributors, "startTime"),
                end_time=anchor.endTime or last_value(contributors, "endTime"),
                evidence_ids_json=json.dumps(evidence_ids, ensure_ascii=False, separators=(",", ":")),
                evidence_refs_json=json.dumps(reference_payloads, ensure_ascii=False, separators=(",", ":")),
                source_channel=source_channel(anchor, contributors, bool(summaries)),
            )
        )
    return drafts


def overlapping_raw_evidences(anchor: Evidence, raw: list[Evidence]) -> list[Evidence]:
    start = timestamp_seconds(anchor.startTime)
    end = timestamp_seconds(anchor.endTime)
    if start is None and end is None:
        return [item for item in raw if item.sectionName == anchor.sectionName]
    end = end if end is not None else start
    matched: list[Evidence] = []
    for item in raw:
        item_start = timestamp_seconds(item.startTime)
        item_end = timestamp_seconds(item.endTime)
        if item_start is None and item_end is None:
            continue
        item_start = item_start if item_start is not None else item_end
        item_end = item_end if item_end is not None else item_start
        if item_start is not None and item_end is not None and start is not None and end is not None:
            if item_start <= end and item_end >= start:
                matched.append(item)
    return matched


def point_response(record: LearningPointRecord) -> LearningKnowledgePoint:
    try:
        evidence_ids = [str(item) for item in json.loads(record.evidence_ids_json)]
        refs = [Evidence.model_validate(item) for item in json.loads(record.evidence_refs_json)]
    except (TypeError, ValueError):
        evidence_ids, refs = [], []
    return LearningKnowledgePoint(
        id=record.id, materialId=record.material_id, title=record.title,
        summaryText=record.summary_text, rawText=record.raw_text, correctedText=record.corrected_text,
        startTime=record.start_time, endTime=record.end_time, evidenceIds=evidence_ids, evidenceRefs=refs,
        sourceChannel=record.source_channel, importance=record.importance,
        organizationStatus=record.organization_status, reviewStatus=record.review_status,
        userNote=record.user_note, indexRequestVersion=record.index_request_version,
        createdAt=record.created_at, updatedAt=record.updated_at,
    )


def review_draft(point: LearningPointRecord) -> LearningReviewDraft:
    response = point_response(point)
    question = response.title if response.title.rstrip().endswith(("?", "？")) else f"{response.title}的核心内容是什么？"
    answer = response.correctedText or response.summaryText
    range_text = format_time_range(response.startTime, response.endTime)
    return LearningReviewDraft(
        pointId=response.id,
        question=question[:500],
        answer=answer[:5000],
        hint=f"回到原视频 {range_text} 核对" if range_text else "结合原始文字回忆",
        evidenceRefs=response.evidenceRefs,
    )


def learning_point_source_key(point_id: int, source_version: int) -> str:
    return f"learning-point:{point_id}:v{source_version}"


def is_summary_evidence(evidence: Evidence) -> bool:
    metadata = evidence.metadata or {}
    return str(metadata.get("childKind") or "") in {"summary", "video_segment_summary"} or str(metadata.get("evidenceChannel") or "") == "video_segment_summary"


def is_video_metadata(evidence: Evidence) -> bool:
    return str((evidence.metadata or {}).get("evidenceChannel") or "") == "video_metadata"


def source_channel(anchor: Evidence, contributors: list[Evidence], has_summaries: bool) -> str:
    if has_summaries and is_summary_evidence(anchor):
        return "SEGMENT_SUMMARY"
    channels = {str((item.metadata or {}).get("evidenceChannel") or "").lower() for item in contributors}
    has_subtitle = bool(channels & {"subtitle", "asr", "transcript", "audio"})
    has_ocr = bool(channels & {"frame_ocr", "ocr"})
    if has_subtitle and has_ocr:
        return "MIXED"
    if has_ocr:
        return "OCR"
    if has_subtitle:
        return "SUBTITLE"
    return "TEXT"


def point_title(evidence: Evidence, summary: str) -> str:
    section = clean_text(evidence.sectionName or evidence.sectionTitle or "")
    if section and section not in {"全文", "未分节"}:
        return section[:240]
    value = re.split(r"[。！？!?；;\n]", summary, maxsplit=1)[0].strip()
    return (value or "知识片段")[:240]


def local_summary(value: str) -> str:
    value = clean_text(value)
    if len(value) <= 220:
        return value
    sentence = re.split(r"(?<=[。！？!?；;])", value, maxsplit=1)[0].strip()
    return (sentence if len(sentence) >= 20 else value[:220].rstrip() + "...")[:5000]


def unique_evidences(values: list[Evidence]) -> list[Evidence]:
    result: list[Evidence] = []
    seen: set[str] = set()
    for item in values:
        if item.evidenceId in seen:
            continue
        seen.add(item.evidenceId)
        result.append(item)
    return result


def first_value(values: list[Evidence], name: str) -> str | None:
    return next((str(value) for item in values if (value := getattr(item, name, None))), None)


def last_value(values: list[Evidence], name: str) -> str | None:
    return next((str(value) for item in reversed(values) if (value := getattr(item, name, None))), None)


def timestamp_seconds(value: str | None) -> float | None:
    text = str(value or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        parts = [float(item) for item in text.split(":")]
    except ValueError:
        return None
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return parts[-3] * 3600 + parts[-2] * 60 + parts[-1]


def point_sort_key(point: LearningPointRecord) -> tuple[float, int]:
    seconds = timestamp_seconds(point.start_time)
    return (seconds if seconds is not None else float("inf"), point.id)


def format_time_range(start: str | None, end: str | None) -> str:
    if start and end:
        return f"{start} - {end}"
    return start or end or ""


def clean_text(value: object) -> str:
    return re.sub(r"[ \t\r\f\v]+", " ", str(value or "")).strip()


def raw_text_value(value: object) -> str:
    """只移除切块两端空白，保留 ASR/OCR 原始换行和内部间距。"""
    return str(value or "").strip()


def original_evidence_text(evidence: Evidence) -> str:
    """优先读取纠错节点保留的识别原文，兼容没有该元数据的历史索引。"""
    metadata = evidence.metadata or {}
    block_metadata = metadata.get("blockMetadata")
    if isinstance(block_metadata, dict):
        original = raw_text_value(block_metadata.get("originalContentText"))
        if original:
            return original
    original = raw_text_value(metadata.get("originalContentText"))
    return original or raw_text_value(evidence.snippet)
