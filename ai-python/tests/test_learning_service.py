"""学习知识点整理与显式加入复习的回归测试。"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.result import BusinessError
from app.learning.media import issue_learning_media_ticket, verify_learning_media_ticket
from app.learning.repository import DatabaseLearningTransaction, LearningPointRecord
from app.learning.service import LearningService, build_learning_point_drafts
from app.repositories.rag_control import MaterialRecord
from app.review.repository import DatabaseReviewTransaction, MaterialSourceRecord, ReviewCardRecord
from app.schemas.learning import LearningReviewConfirmRequest, LearningReviewDraft, LearningReviewSelection
from app.schemas.rag import Evidence


NOW = datetime(2026, 9, 7, 8, 0, tzinfo=timezone.utc)


def material(user_id: str = "7", version: int = 3) -> MaterialRecord:
    return MaterialRecord(
        id=12, title="机器学习概述", user_id=user_id, document_type="mp4", source="bilibili",
        status="READY", parser="video+bailian-asr+keyframe-ocr", document_summary="介绍机器学习模型与环境。",
        chunk_count=3, original_filename=None, original_file_path=None, storage_type="remote",
        object_key=None, public_url="https://www.bilibili.com/video/BV1Fzszz4Ek7?p=12",
        active_index_job_id=None, index_request_version=version, created_at=NOW, updated_at=NOW,
    )


def point(user_id: str = "7", status: str = "ACTIVE") -> LearningPointRecord:
    reference = evidence("raw-1", "监督学习使用带标签样本训练模型。", "subtitle")
    return LearningPointRecord(
        id=41, material_id=12, user_id=user_id, index_request_version=3, source_key="point-source",
        title="监督学习", summary_text="监督学习使用带标签样本。", raw_text="监督学习使用带标签样本训练模型。",
        corrected_text=None, start_time="00:08:24", end_time="00:10:16", evidence_ids_json='["raw-1"]',
        evidence_refs_json=json.dumps([reference.model_dump(mode="json")], default=str), source_channel="SUBTITLE",
        importance="NORMAL", organization_status=status, review_status="NOT_SELECTED", user_note=None,
        created_at=NOW, updated_at=NOW,
    )


def evidence(evidence_id: str, snippet: str, channel: str, *, child_kind: str = "raw") -> Evidence:
    return Evidence(
        evidenceId=evidence_id, documentId="material-12", documentTitle="机器学习概述", blockId=evidence_id,
        blockType="text", startTime="00:08:24", endTime="00:10:16", title="机器学习概述",
        snippet=snippet, source="bilibili", sourcePath="https://www.bilibili.com/video/BV1Fzszz4Ek7?p=12",
        playbackUrl="https://www.bilibili.com/video/BV1Fzszz4Ek7?p=12", sectionName="监督学习",
        documentType="mp4", score=1.0, metadata={"evidenceChannel": channel, "childKind": child_kind},
    )


class LearningTransaction:
    def __init__(self, *, owner: str = "7", point_status: str = "ACTIVE") -> None:
        self.material = material(owner)
        self.points = {41: point(owner, point_status)}

    def find_material(self, material_id: int, user_id: str):
        return self.material if material_id == self.material.id and user_id == self.material.user_id else None

    def find_points(self, point_ids, material_id, user_id, index_request_version):
        return [value for point_id in point_ids if (value := self.points.get(point_id)) and value.material_id == material_id and value.user_id == user_id and value.index_request_version == index_request_version]

class Repository:
    def __init__(self, transaction) -> None:
        self.value = transaction

    @contextmanager
    def transaction(self):
        yield self.value


class RejectingReviewRepository:
    @contextmanager
    def transaction(self):
        raise AssertionError("预览阶段不得访问复习仓储")
        yield


def test_video_summary_point_preserves_raw_subtitle_and_ocr() -> None:
    summary = evidence("summary-1", "本段总结监督学习的核心定义。", "video_segment_summary", child_kind="video_segment_summary")
    subtitle = evidence("subtitle-1", "监督学习使用带标签样本训练模型。", "subtitle")
    ocr = evidence("ocr-1", "训练集：X, y", "frame_ocr", child_kind="ocr_occurrence")

    drafts = build_learning_point_drafts([summary, subtitle, ocr])

    assert len(drafts) == 1
    assert drafts[0].summary_text == "本段总结监督学习的核心定义。"
    assert drafts[0].raw_text == "监督学习使用带标签样本训练模型。\n\n训练集：X, y"
    assert drafts[0].start_time == "00:08:24"
    assert drafts[0].end_time == "00:10:16"
    assert drafts[0].source_channel == "SEGMENT_SUMMARY"
    assert '"sourcePath":"https://www.bilibili.com/video/BV1Fzszz4Ek7?p=12"' in drafts[0].evidence_refs_json


def test_learning_point_raw_text_does_not_truncate_long_segments() -> None:
    """一个摘要覆盖较多字幕块时，原始文字层必须保存全部命中内容。"""
    summary = evidence("summary-1", "长章节摘要。", "video_segment_summary", child_kind="video_segment_summary")
    raw = [
        evidence(f"subtitle-{index}", f"第 {index} 条原始字幕", "subtitle")
        for index in range(1, 16)
    ]

    drafts = build_learning_point_drafts([summary, *raw])

    assert len(drafts) == 1
    assert "第 1 条原始字幕" in drafts[0].raw_text
    assert "第 15 条原始字幕" in drafts[0].raw_text
    assert len(json.loads(drafts[0].evidence_refs_json)) == 16


def test_learning_point_prefers_recognition_text_before_automatic_correction() -> None:
    """学习页的原始文字必须使用纠错节点留存的真实识别结果。"""
    summary = evidence("summary-1", "本段介绍梯度下降。", "video_segment_summary", child_kind="video_segment_summary")
    corrected = evidence("subtitle-1", "梯度下降用于优化模型参数。", "subtitle")
    corrected.metadata["blockMetadata"] = {
        "originalContentText": "梯度下将用于优化模型参数。",
        "correctionApplied": True,
    }

    drafts = build_learning_point_drafts([summary, corrected])

    assert drafts[0].raw_text == "梯度下将用于优化模型参数。"
    assert "梯度下将用于优化模型参数。" in drafts[0].evidence_refs_json


def test_summary_without_overlapping_raw_evidence_is_not_presented_as_original_text() -> None:
    """缺少字幕或 OCR 支撑的生成摘要不能被保存为原始文字。"""
    summary = evidence("summary-1", "生成摘要。", "video_segment_summary", child_kind="video_segment_summary")
    unrelated = evidence("subtitle-1", "另一时段的字幕。", "subtitle").model_copy(
        update={"startTime": "00:30:00", "endTime": "00:31:00"}
    )

    assert build_learning_point_drafts([summary, unrelated]) == []


def test_review_preview_has_no_review_or_fsrs_side_effects() -> None:
    learning = LearningTransaction()
    service = LearningService(repository=Repository(learning), review_repository=RejectingReviewRepository(), store=SimpleNamespace())

    preview = service.preview_review(12, LearningReviewSelection(pointIds=[41]), "7")

    assert preview.sourceVersion == 3
    assert preview.cards[0].pointId == 41
    assert preview.cards[0].answer == "监督学习使用带标签样本。"


def test_review_preview_rejects_other_users_and_ignored_points() -> None:
    service = LearningService(repository=Repository(LearningTransaction()), review_repository=RejectingReviewRepository(), store=SimpleNamespace())
    with pytest.raises(BusinessError, match="学习资料不存在"):
        service.preview_review(12, LearningReviewSelection(pointIds=[41]), "8")

    ignored = LearningService(repository=Repository(LearningTransaction(point_status="IGNORED")), review_repository=RejectingReviewRepository(), store=SimpleNamespace())
    with pytest.raises(BusinessError, match="已忽略"):
        ignored.preview_review(12, LearningReviewSelection(pointIds=[41]), "7")


class ReviewTransaction:
    def __init__(self, skipped_source_keys: set[str] | None = None, review_status: str | None = None) -> None:
        self.saved = None
        self.cards: list[ReviewCardRecord] = []
        self.review_material = (
            SimpleNamespace(status=review_status, synced_index_request_version=3)
            if review_status
            else None
        )
        self.skipped_source_keys = skipped_source_keys or set()

    def find_material(self, material_id, user_id):
        source = material(user_id)
        return SimpleNamespace(index_request_version=source.index_request_version) if material_id == source.id and user_id == source.user_id else None

    def is_material_excluded(self, material_id, user_id):
        return False

    def find_review_material(self, material_id, user_id):
        return self.review_material

    def list_active_cards_for_material(self, material_id, user_id):
        return [card for card in self.cards if card.active]

    def save_generation(self, source, **kwargs):
        self.saved = kwargs
        self._append(source, kwargs["cards"])
        self.review_material = SimpleNamespace(status="GENERATED", synced_index_request_version=source.index_request_version)
        return self.review_material

    def append_review_cards(self, source, drafts):
        self._append(source, drafts)
        return self.list_active_cards_for_material(source.id, source.user_id)

    def publish_learning_cards(self, source, drafts):
        self.review_material = SimpleNamespace(status="GENERATED", synced_index_request_version=source.index_request_version)
        return self.append_review_cards(source, drafts)

    def _append(self, source, drafts):
        existing = {card.source_key: card for card in self.cards}
        for draft in drafts:
            if draft.source_key in self.skipped_source_keys:
                continue
            if draft.source_key in existing:
                current = existing[draft.source_key]
                if not current.active:
                    self.cards[self.cards.index(current)] = replace(
                        current,
                        question=draft.question,
                        answer=draft.answer,
                        hint=draft.hint,
                        evidence_refs_json=draft.evidence_refs_json,
                        active=True,
                    )
                continue
            self.cards.append(
                ReviewCardRecord(
                    id=81 + len(self.cards), material_id=source.id, user_id=source.user_id, material_title=source.title,
                    document_type=source.document_type, question=draft.question, answer=draft.answer, hint=draft.hint,
                    evidence_refs_json=draft.evidence_refs_json, fsrs_card_json=draft.fsrs_card_json,
                    due_at=draft.due_at, retrievability=0, review_count=0, lapse_count=0, active=True,
                    created_at=NOW, updated_at=NOW, source_key=draft.source_key,
                )
            )


def test_only_confirm_creates_existing_review_card_and_marks_point() -> None:
    learning = LearningTransaction()
    review = ReviewTransaction()
    service = LearningService(
        repository=Repository(learning), review_repository=Repository(review), store=SimpleNamespace(), now_provider=lambda: NOW,
    )
    preview = service.preview_review(12, LearningReviewSelection(pointIds=[41]), "7")
    assert review.saved is None

    result = service.confirm_review(
        LearningReviewConfirmRequest(materialId=12, sourceVersion=3, cards=preview.cards), "7",
    )

    assert result.addedCount == 1
    assert result.requestedCount == 1
    assert result.existingCount == 0
    assert result.skippedCount == 0
    assert result.cardIds == [81]
    assert review.cards[0].source_key == "learning-point:41:v3"
    assert review.cards[0].fsrs_card_json

    repeated = service.confirm_review(
        LearningReviewConfirmRequest(materialId=12, sourceVersion=3, cards=preview.cards), "7",
    )
    assert repeated.addedCount == 0
    assert repeated.existingCount == 1
    assert repeated.skippedCount == 0
    assert repeated.cardIds == [81]
    assert len(review.cards) == 1


@pytest.mark.parametrize("review_status", ["FAILED", "NEEDS_REVIEW"])
def test_confirm_appends_without_replacing_cards_for_non_generated_review_state(review_status: str) -> None:
    """学习确认在失败或待人工状态下也只能追加，不能停用现有 FSRS 卡片。"""
    learning = LearningTransaction()
    review = ReviewTransaction(review_status=review_status)
    existing = ReviewCardRecord(
        id=70, material_id=12, user_id="7", material_title="机器学习概述", document_type="mp4",
        question="已有问题", answer="已有答案", hint=None, evidence_refs_json="[]", fsrs_card_json="existing-state",
        due_at=NOW, retrievability=0.5, review_count=3, lapse_count=1, active=True,
        created_at=NOW, updated_at=NOW, source_key="learning-point:99:v3",
    )
    review.cards.append(existing)
    service = LearningService(
        repository=Repository(learning), review_repository=Repository(review), store=SimpleNamespace(), now_provider=lambda: NOW,
    )

    result = service.confirm_review(
        LearningReviewConfirmRequest(
            materialId=12,
            sourceVersion=3,
            cards=[LearningReviewDraft(pointId=41, question="新问题", answer="新答案", evidenceRefs=[])],
        ),
        "7",
    )

    assert result.addedCount == 1
    assert {card.source_key for card in review.cards if card.active} == {
        "learning-point:99:v3",
        "learning-point:41:v3",
    }
    preserved = next(card for card in review.cards if card.id == 70)
    assert preserved.fsrs_card_json == "existing-state"
    assert preserved.review_count == 3


def test_confirm_reactivates_inactive_learning_card_without_resetting_fsrs() -> None:
    """无删除 tombstone 的旧学习卡可再次选择，并保留原 FSRS 历史。"""
    learning = LearningTransaction()
    review = ReviewTransaction(review_status="FAILED")
    review.cards.append(
        ReviewCardRecord(
            id=81, material_id=12, user_id="7", material_title="机器学习概述", document_type="mp4",
            question="旧问题", answer="旧答案", hint=None, evidence_refs_json="[]", fsrs_card_json="preserved-state",
            due_at=NOW, retrievability=0.4, review_count=2, lapse_count=1, active=False,
            created_at=NOW, updated_at=NOW, source_key="learning-point:41:v3",
        )
    )
    service = LearningService(
        repository=Repository(learning), review_repository=Repository(review), store=SimpleNamespace(), now_provider=lambda: NOW,
    )

    result = service.confirm_review(
        LearningReviewConfirmRequest(
            materialId=12,
            sourceVersion=3,
            cards=[LearningReviewDraft(pointId=41, question="更新问题", answer="更新答案", evidenceRefs=[])],
        ),
        "7",
    )

    assert result.addedCount == 1
    assert review.cards[0].active is True
    assert review.cards[0].question == "更新问题"
    assert review.cards[0].fsrs_card_json == "preserved-state"
    assert review.cards[0].review_count == 2


def test_confirm_rejects_stale_preview_before_review_write() -> None:
    learning = LearningTransaction()
    review = ReviewTransaction()
    service = LearningService(repository=Repository(learning), review_repository=Repository(review), store=SimpleNamespace())
    card = LearningReviewDraft(pointId=41, question="监督学习是什么？", answer="带标签训练。", evidenceRefs=[])

    with pytest.raises(BusinessError, match="重新预览"):
        service.confirm_review(LearningReviewConfirmRequest(materialId=12, sourceVersion=2, cards=[card]), "7")

    assert review.saved is None


def test_confirm_only_marks_points_that_have_an_active_review_card() -> None:
    """仓储因排除或去重未发布的卡片不能把知识点误标为已加入。"""
    learning = LearningTransaction()
    review = ReviewTransaction({"learning-point:41:v3"})
    service = LearningService(
        repository=Repository(learning), review_repository=Repository(review), store=SimpleNamespace(), now_provider=lambda: NOW,
    )
    draft = LearningReviewDraft(pointId=41, question="监督学习是什么？", answer="带标签训练。", evidenceRefs=[])

    result = service.confirm_review(
        LearningReviewConfirmRequest(materialId=12, sourceVersion=3, cards=[draft]), "7",
    )

    assert result.requestedCount == 1
    assert result.addedCount == 0
    assert result.existingCount == 0
    assert result.skippedCount == 1
    assert result.pointIds == []


def test_review_draft_rejects_whitespace_only_question_or_answer() -> None:
    """确认接口不能在修剪正文后把空问题或空答案写入复习表。"""
    with pytest.raises(ValidationError):
        LearningReviewDraft(pointId=41, question="   ", answer="答案", evidenceRefs=[])
    with pytest.raises(ValidationError):
        LearningReviewDraft(pointId=41, question="问题", answer="\n\t", evidenceRefs=[])


class EmptyWorkspaceTransaction(LearningTransaction):
    def __init__(self) -> None:
        super().__init__()
        self.material = replace(self.material, chunk_count=751)
        self.requested_limit = 0
        self.upsert_count = 0

    def list_points(self, material_id, user_id, index_request_version):
        return []

    def upsert_points(self, material_value, drafts):
        self.upsert_count += 1
        return []


class CountingEvidenceStore:
    def __init__(self) -> None:
        self.limit = 0
        self.full_text = False

    def list_evidences(self, document_id, limit, *, full_text=False):
        assert document_id == "material-12"
        self.limit = limit
        self.full_text = full_text
        return [evidence("raw-1", "完整原文", "subtitle")]


def test_workspace_reads_indexed_chunk_count_without_fixed_long_video_truncation() -> None:
    transaction = EmptyWorkspaceTransaction()
    store = CountingEvidenceStore()
    service = LearningService(repository=Repository(transaction), review_repository=RejectingReviewRepository(), store=store)

    workspace = service.workspace(12, "7")

    assert store.limit == 751
    assert store.full_text is True
    assert workspace.indexedChunkCount == 751
    assert workspace.sourceEvidenceCount == 1
    assert workspace.evidenceComplete is False
    assert workspace.completenessMessage
    assert transaction.upsert_count == 0


def test_repository_derives_review_status_from_an_active_learning_point_card() -> None:
    """删除或停用复习卡片后，学习页不能继续显示知识点已加入复习。"""
    class Cursor:
        statement = ""

        def execute(self, statement, _params):
            self.statement = str(statement)

        def fetchall(self):
            return []

    cursor = Cursor()
    transaction = DatabaseLearningTransaction(cursor, "learning_evidence")

    transaction.list_points(12, "7", 3)

    assert "card.active = TRUE" in cursor.statement
    assert "learning-point:" in cursor.statement
    assert "ELSE 'NOT_SELECTED' END AS review_status" in cursor.statement


def test_learning_card_publish_rejects_concurrent_generation() -> None:
    """后台仍在生成整份资料时不能并发发布学习选择卡。"""
    class Cursor:
        statement = ""

        def execute(self, statement, _params):
            self.statement = str(statement)

        def fetchone(self):
            return {"index_request_version": 3, "review_status": "GENERATING", "review_excluded": False}

    transaction = DatabaseReviewTransaction(Cursor(), "learning_evidence")
    source = MaterialSourceRecord(12, "机器学习概述", "7", "mp4", "READY", "摘要", 3, NOW)

    with pytest.raises(BusinessError, match="正在生成"):
        transaction.publish_learning_cards(source, [SimpleNamespace()])  # type: ignore[list-item]

    assert "SELECT review_material.status" in transaction._cursor.statement  # type: ignore[attr-defined]


def test_learning_card_publish_preserves_existing_extractor_version() -> None:
    """已有模型提炼器不能被 learning-selection 标识降级而触发数据库保护。"""
    class Cursor:
        statements: list[str] = []
        fetch_count = 0

        def execute(self, statement, _params):
            self.statements.append(str(statement))

        def fetchone(self):
            self.fetch_count += 1
            if self.fetch_count == 1:
                return {"index_request_version": 3, "review_status": "FAILED", "review_excluded": False}
            return None

    cursor = Cursor()
    transaction = DatabaseReviewTransaction(cursor, "learning_evidence")
    source = MaterialSourceRecord(12, "机器学习概述", "7", "mp4", "READY", "摘要", 3, NOW)

    with pytest.raises(RuntimeError, match="版本冲突"):
        transaction.publish_learning_cards(source, [SimpleNamespace()])  # type: ignore[list-item]

    upsert = next(statement for statement in cursor.statements if "INSERT INTO" in statement)
    assert "extractor = COALESCE(current_review.extractor, EXCLUDED.extractor)" in upsert


def test_learning_media_ticket_is_scoped_and_expires() -> None:
    """播放地址不得携带登录令牌，并且只能读取签名绑定的资料。"""
    ticket = issue_learning_media_ticket(12, "7", now=100, ttl_seconds=60)

    assert verify_learning_media_ticket(ticket, 12, now=159) == "7"
    with pytest.raises(ValueError):
        verify_learning_media_ticket(ticket, 13, now=159)
    with pytest.raises(ValueError):
        verify_learning_media_ticket(ticket, 12, now=161)
    with pytest.raises(ValueError):
        verify_learning_media_ticket(ticket + "x", 12, now=159)


def test_open_media_returns_only_the_ticket_owner_local_video(tmp_path) -> None:
    """本地上传视频经归属校验后才能交给支持 Range 的 API 响应。"""
    video_path = tmp_path / "lesson.mp4"
    video_path.write_bytes(b"video")
    learning = LearningTransaction()
    learning.material = replace(
        learning.material,
        source="upload",
        storage_type="local",
        original_filename="lesson.mp4",
        original_file_path=str(video_path),
        public_url=None,
    )

    class Storage:
        def local_path(self, value):
            return video_path if value.user_id == "7" else None

    service = LearningService(
        repository=Repository(learning),
        review_repository=RejectingReviewRepository(),
        store=SimpleNamespace(),
        object_storage=Storage(),
    )
    ticket = issue_learning_media_ticket(12, "7")

    source = service.open_media(12, ticket)

    assert source.path == video_path
    assert source.redirect_url is None
    assert source.content_type == "video/mp4"
