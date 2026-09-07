"""学习知识整理公开 API。"""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, RedirectResponse

from app.core.current_user import CurrentUser
from app.core.result import BusinessError, Result
from app.learning.service import LearningService
from app.schemas.learning import (
    LearningKnowledgePoint,
    LearningKnowledgePointUpdate,
    LearningReviewConfirmRequest,
    LearningReviewConfirmResult,
    LearningReviewPreview,
    LearningReviewSelection,
    LearningWorkspace,
)


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/learning", tags=["Learning"])
T = TypeVar("T")


def get_learning_service() -> LearningService:
    return LearningService()


@router.get("/media/{material_id}", response_model=None)
def learning_media(
    material_id: int,
    ticket: str = Query(min_length=16, max_length=2048),
    service: LearningService = Depends(get_learning_service),
) -> FileResponse | RedirectResponse:
    """使用短期签名票据流式返回视频；FileResponse 原生处理浏览器 Range 请求。"""
    try:
        source = service.open_media(material_id, ticket)
    except BusinessError as exc:
        raise HTTPException(status_code=403, detail=exc.message) from None
    if source.redirect_url:
        return RedirectResponse(source.redirect_url, status_code=307)
    if source.path is None:
        raise HTTPException(status_code=404, detail="视频来源不存在")
    return FileResponse(
        source.path,
        media_type=source.content_type,
        filename=source.filename,
        content_disposition_type="inline",
    )


@router.get("/materials/{material_id}", response_model=Result[LearningWorkspace])
def learning_workspace(
    material_id: int,
    user: CurrentUser,
    service: LearningService = Depends(get_learning_service),
) -> Result[LearningWorkspace]:
    return Result.success(execute("获取学习知识点", lambda: service.workspace(material_id, str(user.id))))


@router.patch("/points/{point_id}", response_model=Result[LearningKnowledgePoint])
def update_learning_point(
    point_id: int,
    payload: LearningKnowledgePointUpdate,
    user: CurrentUser,
    service: LearningService = Depends(get_learning_service),
) -> Result[LearningKnowledgePoint]:
    return Result.success(execute("保存学习知识点", lambda: service.update_point(point_id, payload, str(user.id))))


@router.post("/materials/{material_id}/review-preview", response_model=Result[LearningReviewPreview])
def preview_learning_review(
    material_id: int,
    payload: LearningReviewSelection,
    user: CurrentUser,
    service: LearningService = Depends(get_learning_service),
) -> Result[LearningReviewPreview]:
    return Result.success(execute("预览复习卡片", lambda: service.preview_review(material_id, payload, str(user.id))))


@router.post("/review-confirm", response_model=Result[LearningReviewConfirmResult])
def confirm_learning_review(
    payload: LearningReviewConfirmRequest,
    user: CurrentUser,
    service: LearningService = Depends(get_learning_service),
) -> Result[LearningReviewConfirmResult]:
    return Result.success(execute("确认加入复习", lambda: service.confirm_review(payload, str(user.id))))


def execute(operation: str, action: Callable[[], T]) -> T:
    try:
        return action()
    except BusinessError:
        raise
    except Exception:
        logger.exception("%s失败", operation)
        raise BusinessError(f"{operation}失败") from None
