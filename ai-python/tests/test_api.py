"""纯 Python 公开 API 注册门禁。"""

from __future__ import annotations

from app.main import app
from app.api.learning import get_learning_service
from app.core.current_user import get_current_user
from app.learning.service import LearningMediaSource
from app.schemas.auth import AuthUserResponse
from fastapi.testclient import TestClient


def test_public_api_surface_contains_all_frontend_rag_routes() -> None:
    """RAG 控制面必须保留 React 已调用的全部公开路径。"""
    paths = registered_paths()

    assert {
        "/api/rag/overview",
        "/api/rag/materials",
        "/api/rag/materials/{material_id}",
        "/api/rag/materials/{material_id}/evidences",
        "/api/rag/materials/{material_id}/preview",
        "/api/rag/materials/text",
        "/api/rag/materials/upload",
        "/api/rag/materials/upload/chunk",
        "/api/rag/materials/{material_id}/reindex",
        "/api/rag/query",
        "/api/rag/query/history",
        "/api/rag/query/tasks",
        "/api/rag/query/tasks/{task_id}",
        "/api/learning/materials/{material_id}",
        "/api/learning/media/{material_id}",
        "/api/learning/points/{point_id}",
        "/api/learning/materials/{material_id}/review-preview",
        "/api/learning/review-confirm",
    }.issubset(paths)


def test_no_legacy_internal_http_routes_are_registered() -> None:
    """FastAPI 不再暴露仅供旧后端调用的内部 HTTP API。"""
    paths = registered_paths()

    assert not any(path.startswith("/internal/") for path in paths)


def test_learning_validation_errors_use_public_result_envelope() -> None:
    """学习接口的请求校验失败不能泄露 FastAPI 默认 422 结构。"""
    app.dependency_overrides[get_current_user] = lambda: AuthUserResponse(
        id=7, account="learner", displayName="学习用户", role="USER"
    )
    try:
        response = TestClient(app).post("/api/learning/materials/12/review-preview", json={"pointIds": []})
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 200
    assert response.json()["code"] == 0
    assert response.json()["msg"] == "请求参数不合法"


def test_learning_media_endpoint_supports_video_range_requests(tmp_path) -> None:
    """本地上传视频必须支持浏览器按字节读取，避免点击时间链接时下载整段视频。"""
    video = tmp_path / "lesson.mp4"
    video.write_bytes(b"video-bytes")

    class Service:
        def open_media(self, material_id: int, ticket: str):
            assert material_id == 12
            assert ticket == "a" * 16
            return LearningMediaSource(video, None, "lesson.mp4", "video/mp4")

    app.dependency_overrides[get_learning_service] = Service
    try:
        response = TestClient(app).get(
            f"/api/learning/media/12?ticket={'a' * 16}",
            headers={"Range": "bytes=1-4"},
        )
    finally:
        app.dependency_overrides.pop(get_learning_service, None)

    assert response.status_code == 206
    assert response.content == b"ideo"
    assert response.headers["content-range"] == "bytes 1-4/11"


def registered_paths() -> set[str]:
    """兼容 FastAPI 在路由列表中保留的无路径包装对象。"""
    paths: set[str] = set()
    for route in app.routes:
        path = getattr(route, "path", None)
        if isinstance(path, str):
            paths.add(path)
        nested_router = getattr(route, "original_router", None)
        nested_routes = getattr(nested_router, "routes", None)
        if nested_routes is not None:
            paths.update(registered_paths_from(nested_routes))
    return paths


def registered_paths_from(routes: object) -> set[str]:
    """递归展开 FastAPI 惰性包含的子路由。"""
    paths: set[str] = set()
    for route in routes:  # type: ignore[union-attr]
        path = getattr(route, "path", None)
        if isinstance(path, str):
            paths.add(path)
        nested_router = getattr(route, "original_router", None)
        nested_routes = getattr(nested_router, "routes", None)
        if nested_routes is not None:
            paths.update(registered_paths_from(nested_routes))
    return paths
