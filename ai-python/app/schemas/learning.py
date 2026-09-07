"""学习知识整理工作台的公开请求与响应模型。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.schemas.rag import Evidence


LearningSourceChannel = Literal["SUBTITLE", "OCR", "SEGMENT_SUMMARY", "MIXED", "TEXT"]
LearningImportance = Literal["NORMAL", "IMPORTANT"]
LearningOrganizationStatus = Literal["ACTIVE", "IGNORED"]
LearningReviewStatus = Literal["NOT_SELECTED", "ADDED"]


class LearningKnowledgePoint(BaseModel):
    """一条可追溯到原始 evidence 的学习知识点。"""

    id: int = Field(ge=1)
    materialId: int = Field(ge=1)
    title: str
    summaryText: str
    rawText: str
    correctedText: str | None = None
    startTime: str | None = None
    endTime: str | None = None
    evidenceIds: list[str] = Field(default_factory=list)
    evidenceRefs: list[Evidence] = Field(default_factory=list)
    sourceChannel: LearningSourceChannel
    importance: LearningImportance = "NORMAL"
    organizationStatus: LearningOrganizationStatus = "ACTIVE"
    reviewStatus: LearningReviewStatus = "NOT_SELECTED"
    userNote: str | None = None
    indexRequestVersion: int = Field(ge=0)
    createdAt: datetime | None = None
    updatedAt: datetime | None = None


class LearningWorkspace(BaseModel):
    """资料摘要和当前索引版本的知识点集合。"""

    materialId: int = Field(ge=1)
    title: str
    documentType: str
    materialStatus: str
    documentSummary: str | None = None
    indexRequestVersion: int = Field(ge=0)
    indexedChunkCount: int = Field(default=0, ge=0)
    sourceEvidenceCount: int = Field(default=0, ge=0)
    evidenceComplete: bool = True
    completenessMessage: str | None = None
    playbackUrl: str | None = None
    points: list[LearningKnowledgePoint] = Field(default_factory=list)


class LearningKnowledgePointUpdate(BaseModel):
    """用户可编辑字段；rawText 和 evidence 不在请求模型中。"""

    summaryText: str | None = Field(default=None, min_length=1, max_length=5000)
    correctedText: str | None = Field(default=None, max_length=20000)
    importance: LearningImportance | None = None
    organizationStatus: LearningOrganizationStatus | None = None
    userNote: str | None = Field(default=None, max_length=10000)

    @field_validator("summaryText", "correctedText", "userNote")
    @classmethod
    def trim_text(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None


class LearningReviewSelection(BaseModel):
    """生成无副作用预览时选择的知识点。"""

    pointIds: list[int] = Field(..., min_length=1, max_length=100)

    @field_validator("pointIds")
    @classmethod
    def unique_point_ids(cls, value: list[int]) -> list[int]:
        normalized = list(dict.fromkeys(value))
        if any(item <= 0 for item in normalized):
            raise ValueError("知识点 ID 必须大于 0")
        return normalized


class LearningReviewDraft(BaseModel):
    """用户确认前可以编辑的一张复习卡片草稿。"""

    pointId: int = Field(ge=1)
    question: str = Field(..., min_length=1, max_length=500)
    answer: str = Field(..., min_length=1, max_length=5000)
    hint: str | None = Field(default=None, max_length=1000)
    evidenceRefs: list[Evidence] = Field(default_factory=list)

    @field_validator("question", "answer", "hint", mode="before")
    @classmethod
    def trim_card_text(cls, value: object) -> object:
        """服务端按去除首尾空白后的正文执行非空和长度校验。"""
        return value.strip() if isinstance(value, str) else value


class LearningReviewPreview(BaseModel):
    """无副作用的复习卡片预览。"""

    materialId: int = Field(ge=1)
    sourceVersion: int = Field(ge=0)
    cards: list[LearningReviewDraft] = Field(default_factory=list, min_length=1)


class LearningReviewConfirmRequest(BaseModel):
    """用户看过预览后提交的最终卡片正文。"""

    materialId: int = Field(ge=1)
    sourceVersion: int = Field(ge=0)
    cards: list[LearningReviewDraft] = Field(..., min_length=1, max_length=100)

    @field_validator("cards")
    @classmethod
    def unique_cards(cls, value: list[LearningReviewDraft]) -> list[LearningReviewDraft]:
        if len({card.pointId for card in value}) != len(value):
            raise ValueError("同一知识点不能重复确认")
        return value


class LearningReviewConfirmResult(BaseModel):
    """显式确认后的持久化结果。"""

    materialId: int = Field(ge=1)
    requestedCount: int = Field(default=0, ge=0)
    addedCount: int = Field(ge=0)
    existingCount: int = Field(default=0, ge=0)
    skippedCount: int = Field(default=0, ge=0)
    cardIds: list[int] = Field(default_factory=list)
    pointIds: list[int] = Field(default_factory=list)
