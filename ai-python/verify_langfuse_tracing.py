"""端到端验证：把真实 RAG 查询接入 Langfuse，并制造一次可归因的"检索失败"。

运行：
    cd /Users/whenjay/Documents/ChatGPT/study/ai-python
    LANGFUSE_KEY_FILE=/Users/whenjay/Desktop/LangFusekey.txt \
    ../.venv/bin/python verify_langfuse_tracing.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.schemas.rag import IndexTextRequest, QueryRequest  # noqa: E402
from rag.observability.langfuse_tracing import (  # noqa: E402
    flush,
    get_langfuse,
    observability_enabled,
    trace_url,
)
from rag.retrievers.retrieval import InMemoryRagStore  # noqa: E402


def main() -> None:
    print("=" * 66)
    print("Langfuse 接入验证（真实 RAG 链路，非模拟数据）")
    print("=" * 66)
    print(f"可观测性启用: {observability_enabled()}")
    client = get_langfuse()
    if client is None:
        print("❌ Langfuse 未启用，请检查 LANGFUSE_KEY_FILE 与凭证内容")
        return

    store = InMemoryRagStore()

    # 1. 灌入两份资料：一份相关，一份无关（用于制造"召回正确但被挤掉"的场景）
    store.index_text(
        IndexTextRequest(
            documentId="doc-chunking",
            title="RAG 分块策略",
            userId="verify-user",
            content=(
                "常见的分块策略有固定长度切分、递归切分、语义切分和按标题切分。"
                "固定长度切分简单但容易切断语义，通常设置 10%~20% 的 overlap 来缓解。"
                "语义切分依据句子间相似度决定边界，效果最好但计算成本较高。"
                "递归切分按段落、句子、词的层级依次尝试，是实践中较常用的折中方案。"
            ),
        )
    )
    store.index_text(
        IndexTextRequest(
            documentId="doc-unrelated",
            title="向量数据库选型",
            userId="verify-user",
            content="向量数据库选型需要综合考虑召回率、查询延迟、成本和运维复杂度。",
        )
    )

    # 2. 执行一次真实查询 —— 这一步会走完整条链路并产生 trace
    question = "RAG 的分块策略有哪些？"
    print(f"\n用户提问: {question}")
    result = store.query(QueryRequest(question=question, topK=3))

    print(f"回答状态: {result.answerStatus}")
    print(f"置信度  : {result.confidence}")
    print(f"证据数  : {len(result.evidences)}")
    for item in result.evidences:
        print(f"   - {item.evidenceId}  score={item.score}  {item.documentTitle}")

    url = getattr(result, "_langfuse_trace_url", None)
    trace_id = getattr(result, "_langfuse_trace_id", None)
    print(f"\nTrace ID  : {trace_id}")
    print(f"Trace 链接: {url or '（未取到，请去 UI 查看）'}")

    flush()
    print("=" * 66)


if __name__ == "__main__":
    main()
