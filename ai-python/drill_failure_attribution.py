"""KP-01 最终演练：故意制造一次失败，再用可观测性定位根因。

这是清单第 48 行要求的产出物：
    "故意制造一次幻觉，用 trace 定位是检索没召回还是生成跑偏"

本脚本会制造 **3 种不同类型的失败**，然后演示如何把它们区分开：

  场景 A：检索没召回      —— 问一个资料库里根本没有的问题
  场景 B：召回了但被过滤  —— 元数据过滤条件过严，把正确资料筛掉
  场景 C：正常回答        —— 作为对照组

运行：
    cd /Users/whenjay/Documents/ChatGPT/study/ai-python
    set -a && . /Users/whenjay/Desktop/环境变量.txt && set +a
    LANGFUSE_KEY_FILE=/Users/whenjay/Desktop/LangFusekey.txt \
      ../.venv/bin/python drill_failure_attribution.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.schemas.rag import IndexTextRequest, QueryRequest  # noqa: E402
from rag.observability.langfuse_tracing import flush, get_langfuse  # noqa: E402
from rag.retrievers.retrieval import InMemoryRagStore  # noqa: E402


def run_case(store: InMemoryRagStore, label: str, question: str, **kwargs) -> None:
    print()
    print("-" * 70)
    print(f"【{label}】")
    print(f"  提问: {question}")
    result = store.query(QueryRequest(question=question, **kwargs))
    print(f"  状态: {result.answerStatus}   置信度: {result.confidence}")
    print(f"  证据数: {len(result.evidences)}")
    for item in result.evidences:
        print(f"     - {item.evidenceId}  score={item.score}  {item.documentTitle}")
    if result.refusalReason:
        print(f"  拒答原因: {result.refusalReason}")
    url = getattr(result, "_langfuse_trace_url", None)
    print(f"  Trace: {url}")


def main() -> None:
    client = get_langfuse()
    if client is None:
        print("Langfuse 未启用")
        return

    print("=" * 70)
    print("KP-01 最终演练：制造失败 + 用 trace 定位根因")
    print("=" * 70)

    store = InMemoryRagStore()
    store.index_text(
        IndexTextRequest(
            documentId="doc-chunking",
            title="RAG 分块策略",
            userId="drill-user",
            content=(
                "常见的分块策略有固定长度切分、递归切分、语义切分和按标题切分。"
                "固定长度切分简单但容易切断语义，通常设置 10%~20% 的 overlap 来缓解。"
                "语义切分依据句子间相似度决定边界，效果最好但计算成本较高。"
            ),
        )
    )
    store.index_text(
        IndexTextRequest(
            documentId="doc-video",
            title="视频处理流程",
            userId="drill-user",
            content="视频处理包括抽帧、关键帧检测、OCR 识别和 ASR 语音转写四个步骤。",
        )
    )

    # 场景 C：正常对照
    run_case(store, "场景 C（对照）：正常提问", "RAG 的分块策略有哪些？", topK=3)

    # 场景 A：检索没召回 —— 问资料库里完全没有的主题
    #   预期：answer-guard 拒答；retrieval-runs 里命中分数极低或为空
    run_case(store, "场景 A：检索没召回（问库里没有的内容）",
             "量子计算的退相干时间如何测量？", topK=3)

    # 场景 B：召回了但被元数据过滤筛掉
    #   预期：query-filter 阶段 filtered_chunk_count 骤降，导致后续无候选
    run_case(store, "场景 B：元数据过滤过严（把正确资料筛掉）",
             "RAG 的分块策略有哪些？", topK=3,
             metadataFilter={"documentId": "doc-not-exist"})

    flush()
    print()
    print("=" * 70)
    print("三个场景的 trace 已生成。请在 UI 里对比这三个 trace 的：")
    print("  1. query-filter   → scoped_chunk_count vs filtered_chunk_count")
    print("  2. retrieval-runs → 各路召回的 top_hits 与分数")
    print("  3. answer-guard   → answer_status 与 confidence")
    print("以此判断：是【没召回】、【被过滤】、还是【生成跑偏】。")
    print("=" * 70)


if __name__ == "__main__":
    main()
