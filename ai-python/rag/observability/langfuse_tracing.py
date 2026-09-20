"""LLM 原生可观测性：把 RAG 查询链路接入 Langfuse。

与 `process_logger.py` 的分工（**两者互补，不是替代**）：

| 能力 | process_logger（已有） | 本模块（新增） |
| --- | --- | --- |
| 面向 | 人看的过程日志 / Java 控制面板 | LLM 原生 trace 体系 |
| 结构 | 扁平日志行 | **树状 Trace / Observation** |
| 记录 | 阶段、消息、耗时 | 输入输出、**召回片段、重排分数**、token、成本 |
| 归因 | 能看"做了什么" | 能看"**为什么答错**" |

设计原则：
1. **不侵入业务逻辑** —— 通过装饰器包装，业务代码零改动。
2. **默认关闭** —— 未配置 `LANGFUSE_PUBLIC_KEY` 时完全不启用，不影响现有功能。
3. **失败不影响主流程** —— 观测是旁路，任何异常都只记日志，不向上抛。
"""

from __future__ import annotations

import logging
import os
from functools import wraps
from typing import Any, Callable

logger = logging.getLogger(__name__)

# 读取 Langfuse 配置所需的三个变量。
_REQUIRED_ENV = ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")

# 凭证可能写在 dotenv 风格文件里（本项目既有做法，见 app/core/environment.py）。
_KEY_FILE = os.getenv("LANGFUSE_KEY_FILE", "")

_client: Any = None
_initialized = False


def _load_key_file(path: str) -> None:
    """把 dotenv 风格的 key 文件读进环境变量；已存在的变量不覆盖。"""
    if not path or not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, value = line.split("=", 1)
                name = name.strip()
                value = value.strip().strip('"').strip("'")
                # 只在进程环境缺失时补齐，避免覆盖显式配置。
                if name and not os.getenv(name):
                    os.environ[name] = value
    except OSError as exc:  # 读不到文件不是致命错误
        logger.warning("读取 Langfuse 凭证文件失败：%s", exc)


def observability_enabled() -> bool:
    """未配置凭证时返回 False，此时所有埋点都是空操作。"""
    _load_key_file(_KEY_FILE)
    if not all(os.getenv(name) for name in _REQUIRED_ENV):
        return False
    # SDK 读 LANGFUSE_HOST；兼容只写了 BASE_URL 的情况。
    if not os.getenv("LANGFUSE_HOST") and os.getenv("LANGFUSE_BASE_URL"):
        os.environ["LANGFUSE_HOST"] = os.environ["LANGFUSE_BASE_URL"]
    return bool(os.getenv("LANGFUSE_HOST"))


def get_langfuse() -> Any | None:
    """惰性初始化 Langfuse 客户端；不可用时返回 None。"""
    global _client, _initialized
    if _initialized:
        return _client
    _initialized = True

    if not observability_enabled():
        logger.info("Langfuse 未配置，RAG 可观测性埋点已跳过")
        return None

    try:
        from langfuse import get_client

        _client = get_client()
        logger.info("Langfuse 可观测性已启用：%s", os.getenv("LANGFUSE_HOST"))
    except Exception as exc:  # 初始化失败不影响主流程
        logger.warning("Langfuse 初始化失败，已降级为不埋点：%s", exc)
        _client = None
    return _client


def flush() -> None:
    """把缓冲区里的 trace 发出去；进程退出前调用。"""
    client = get_langfuse()
    if client is None:
        return
    try:
        client.flush()
    except Exception as exc:
        logger.warning("Langfuse flush 失败：%s", exc)


def trace_url(trace_id: str | None = None) -> str | None:
    """取 trace 的 UI 链接。

    ⚠️ 不带 trace_id 时必须在 span 上下文【内部】调用，
    否则拿不到 current trace id，会返回 None 并打 Context error 警告。
    在上下文外取链接时，请先记录 trace_id 再传入。
    """
    client = get_langfuse()
    if client is None:
        return None
    try:
        return client.get_trace_url(trace_id=trace_id) if trace_id else client.get_trace_url()
    except Exception:
        return None


def current_trace_id() -> str | None:
    """取当前 trace id；必须在 span 上下文内调用。"""
    client = get_langfuse()
    if client is None:
        return None
    try:
        return client.get_current_trace_id()
    except Exception:
        return None


def summarize_value(value: Any, limit: int = 800) -> Any:
    """把任意值裁剪成适合写入 trace 的小结构，避免 payload 过大。"""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + f"...(截断，共 {len(value)} 字)"
    if isinstance(value, dict):
        return {str(k): summarize_value(v, limit) for k, v in list(value.items())[:40]}
    if isinstance(value, (list, tuple)):
        return [summarize_value(v, limit) for v in list(value)[:20]]
    return summarize_value(str(value), limit)


def _extract_query_diagnostics(result: Any) -> dict[str, Any]:
    """从 QueryResponse 里抽取归因需要的字段。

    这里对应 KP-01 讲的"第 3 层：RAG 专属字段"：
    召回候选、重排分数、最终引用、拒答判定。
    """
    diagnostics = getattr(result, "diagnostics", None) or {}
    evidences = getattr(result, "evidences", None) or []

    return {
        # 改写：Multi-Query 展开出的查询变体
        "expanded_queries": getattr(result, "expandedQueries", None),
        # 最终喂给模型的证据（含 id、标题、分数）
        "supporting_evidence_ids": getattr(result, "supportingEvidenceIds", None),
        "evidence_count": len(evidences),
        "evidences": [
            {
                "evidence_id": getattr(item, "evidenceId", None),
                "document_id": getattr(item, "documentId", None),
                "score": getattr(item, "score", None),
                "retrieval_source": getattr(item, "retrievalSource", None),
                "title": getattr(item, "title", None),
            }
            for item in evidences[:20]
        ],
        # 准入判定：拒答 or 回答
        "answer_status": getattr(result, "answerStatus", None),
        "refusal_reason": getattr(result, "refusalReason", None),
        "confidence": getattr(result, "confidence", None),
        # 原始诊断：融合配置、候选数、父段聚合等
        "diagnostics": summarize_value(diagnostics, limit=400),
    }


def _auto_score_result(result: Any) -> None:
    """对查询结果自动打分并打标，让"可疑请求"可被批量检索。

    这是"如何在若干条请求中找出错误那条"的关键：
    **不能靠人事后翻找，必须让系统主动把可疑请求标出来。**

    打分项（都可在 Langfuse UI 里按 score 过滤）：
      - `answer_status`  分类：ANSWERED / REFUSED
      - `confidence`     数值：准入置信度，低分即可疑
      - `refusal`        布尔：是否拒答（拒答≈检索没召回）
      - `weak_evidence`  布尔：最高分证据低于阈值，检索质量可疑
    """
    try:
        answer_status = getattr(result, "answerStatus", None)
        confidence = getattr(result, "confidence", None)
        evidences = getattr(result, "evidences", None) or []

        # 1. 回答状态（分类）
        if answer_status:
            score_current_trace("answer_status", str(answer_status), data_type="CATEGORICAL")

        # 2. 置信度（数值）
        if isinstance(confidence, (int, float)):
            score_current_trace("confidence", float(confidence), data_type="NUMERIC")

        # 3. 是否拒答（布尔）—— 拒答意味着证据不足，通常指向检索问题
        refused = answer_status == "REFUSED"
        score_current_trace(
            "refusal",
            1 if refused else 0,
            data_type="BOOLEAN",
            comment=getattr(result, "refusalReason", None) or "正常回答",
        )

        # 4. 证据是否偏弱（布尔）—— 用于发现"答了但依据不牢"的请求
        top_score = max(
            (getattr(item, "score", 0) or 0 for item in evidences), default=0
        )
        weak = top_score < 0.55  # 与 answer_guard 的 minTopScore 阈值一致
        score_current_trace(
            "weak_evidence",
            1 if weak else 0,
            data_type="BOOLEAN",
            comment=f"最高分证据 {top_score:.4f}",
        )

        # 5. 检索是否召回为空（布尔）—— 最严重的检索失败
        if not evidences:
            mark_current_span_warning("检索未召回任何证据")

    except Exception as exc:
        logger.debug("自动打分失败：%s", exc)


def observe_query(func: Callable[..., Any]) -> Callable[..., Any]:
    """装饰 `InMemoryRagStore.query`，把一次 RAG 查询包成一个 trace。

    不启用 Langfuse 时，本装饰器等价于原函数（零开销、零行为变化）。
    """

    @wraps(func)
    def wrapper(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        client = get_langfuse()
        if client is None:
            return func(self, request, *args, **kwargs)

        question = getattr(request, "question", None)
        top_k = getattr(request, "topK", None)

        try:
            with client.start_as_current_observation(
                name="rag-query",
                as_type="span",
                input={"question": question, "top_k": top_k},
                metadata={
                    "component": "InMemoryRagStore.query",
                    "metadata_filter": summarize_value(getattr(request, "metadataFilter", None), 300),
                },
            ) as span:
                # 在上下文内记下 trace id，便于调用方事后拼 UI 链接。
                trace_id = current_trace_id()
                result = func(self, request, *args, **kwargs)
                try:
                    span.update(
                        output={
                            "answer": summarize_value(getattr(result, "answer", None), 1200),
                            **_extract_query_diagnostics(result),
                        }
                    )
                except Exception as exc:
                    logger.warning("写入 Langfuse trace 输出失败：%s", exc)
                # 把 trace 链接挂到返回值上，方便调试和面试演示取证。
                if trace_id:
                    try:
                        result.__dict__["_langfuse_trace_id"] = trace_id
                        result.__dict__["_langfuse_trace_url"] = trace_url(trace_id)
                    except Exception:
                        pass
                # 自动打分：让可疑请求可被批量检索（必须在 span 上下文内执行）。
                _auto_score_result(result)
                return result
        except Exception as exc:
            # 观测是旁路：出错也要保证业务照常返回。
            logger.warning("Langfuse 追踪失败，已降级为直接执行：%s", exc)
            return func(self, request, *args, **kwargs)

    return wrapper


def record_retrieval_stage(
    name: str,
    *,
    input_data: Any = None,
    output_data: Any = None,
    metadata: Any = None,
) -> None:
    """在 query 执行过程中记录一个子阶段（检索/重排/生成）。

    由 `retrieval.py` 在关键步骤调用；未启用时可安全忽略。
    """
    client = get_langfuse()
    if client is None:
        return
    try:
        with client.start_as_current_observation(
            name=name,
            as_type="span",
            input=summarize_value(input_data, 600),
            output=summarize_value(output_data, 900),
            metadata=summarize_value(metadata, 300),
        ):
            pass
    except Exception as exc:
        logger.debug("记录阶段 %s 失败：%s", name, exc)


# ---------------------------------------------------------------------------
# 批量运维：如何在若干条请求中找出"错误的那条"
# ---------------------------------------------------------------------------
# 核心思路：**主动打标，而不是事后翻找**。
#
# 单条 trace 只能回答"这一次为什么错"；要在海量请求里定位问题请求，
# 必须让系统自己把可疑请求**标出来**，然后按标签检索。
#
# 三个层次的标记手段：
#   1. level=ERROR/WARNING  —— 程序异常、降级、拒答
#   2. score（评分）        —— 业务质量判定（如"引用缺失""置信度过低"）
#   3. tags / metadata      —— 维度切分（env、模型版本、用户分群）
# ---------------------------------------------------------------------------


def mark_current_span_error(message: str) -> None:
    """把当前 span 标为 ERROR —— 在 UI 里可按 level=ERROR 直接筛出。"""
    client = get_langfuse()
    if client is None:
        return
    try:
        client.update_current_span(level="ERROR", status_message=message)
    except Exception as exc:
        logger.debug("标记 ERROR 失败：%s", exc)


def mark_current_span_warning(message: str) -> None:
    """把当前 span 标为 WARNING —— 用于"没崩但结果可疑"的情况。"""
    client = get_langfuse()
    if client is None:
        return
    try:
        client.update_current_span(level="WARNING", status_message=message)
    except Exception as exc:
        logger.debug("标记 WARNING 失败：%s", exc)


def score_current_trace(
    name: str,
    value: Any,
    *,
    comment: str | None = None,
    data_type: str | None = None,
) -> None:
    """给当前 trace 打分 —— 这是"找出错误请求"最有效的手段。

    用法示例（在 query 结束前调用）：
        score_current_trace("evidence_sufficiency", 0.84)
        score_current_trace("citation_missing", 1, data_type="BOOLEAN",
                            comment="回答引用了未提供的证据")
        score_current_trace("quality_verdict", "BAD", data_type="CATEGORICAL")

    之后在 UI 里就能按 score 过滤，例如：
        - "citation_missing = true"  → 所有引用异常的请求
        - "quality_verdict = BAD"    → 所有质量不合格的请求
    """
    client = get_langfuse()
    if client is None:
        return
    try:
        client.score_current_trace(
            name=name, value=value, comment=comment, data_type=data_type
        )
    except Exception as exc:
        logger.debug("写入 score %s 失败：%s", name, exc)


def score_trace_by_id(
    trace_id: str,
    name: str,
    value: Any,
    *,
    comment: str | None = None,
    data_type: str | None = None,
) -> None:
    """给【指定】trace 打分 —— 用于离线批处理（如评测飞轮回填 Ragas 指标）。"""
    client = get_langfuse()
    if client is None:
        return
    try:
        client.create_score(
            trace_id=trace_id, name=name, value=value,
            comment=comment, data_type=data_type,
        )
    except Exception as exc:
        logger.debug("写入 score %s 失败：%s", name, exc)


def search_observations(
    *,
    hours: int = 24,
    name: str | None = None,
    level: str | None = None,
    trace_id: str | None = None,
    session_id: str | None = None,
    user_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """按条件检索 observation —— 用于"批量找可疑请求"。

    这是回答"如何在若干条请求中找出错误那条"的代码级答案：
    先按 level/name/时间窗筛出候选，再逐条进入 trace 详情。

    示例：
        # 找出最近 24 小时所有报错的 span
        search_observations(hours=24, level="ERROR")

        # 找出所有拒答的请求（拒答通常意味着检索没召回）
        search_observations(hours=24, name="answer-guard")
    """
    client = get_langfuse()
    if client is None:
        return []

    import datetime as _dt

    now = _dt.datetime.now(_dt.timezone.utc)
    frm = now - _dt.timedelta(hours=hours)
    try:
        response = client.api.observations.get_many(
            from_start_time=frm,
            to_start_time=now,
            limit=limit,
            name=name,
            level=level,
            trace_id=trace_id,
            session_id=session_id,
            user_id=user_id,
            fields="core,basic,io,metadata",
        )
    except Exception as exc:
        logger.warning("检索 observation 失败：%s", exc)
        return []

    results = []
    for item in response.data or []:
        results.append(
            {
                "trace_id": getattr(item, "trace_id", None),
                "observation_id": getattr(item, "id", None),
                "name": getattr(item, "name", None),
                "type": getattr(item, "type", None),
                "level": getattr(item, "level", None),
                "status_message": getattr(item, "status_message", None),
                "start_time": getattr(item, "start_time", None),
            }
        )
    return results
