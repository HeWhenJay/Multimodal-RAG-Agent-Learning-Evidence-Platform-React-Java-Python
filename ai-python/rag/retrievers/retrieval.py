from __future__ import annotations

import hashlib
import math
import os
import re
from dataclasses import dataclass
from urllib.parse import quote, urlencode
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import lru_cache
from typing import Any

from rag.generation.bailian_llm import generate_grounded_answer
from rag.chunkers.chunking import RecursiveChunker
from rag.core.models import Chunk, utc_now_iso
from rag.core.source_references import public_http_source
from rag.loaders.parse_quality import QualitySignals, evaluate_parse_quality
from rag.core.metadata_filters import (
    MetadataFilterPlan,
    build_metadata_filter_plan,
    format_metadata_filter_plan,
    matches_metadata_filter,
)
from rag.observability.langfuse_tracing import observe_query, record_retrieval_stage, summarize_value
from rag.observability.model_logging import log_model_call
from rag.observability.process_logger import logged_rag_method, process_event
from rag.observability.progress import RagProgressReporter
from rag.rerankers.reranking import rerank_evidences
from rag.retrievers.answer_guard import evaluate_answer_guard, refusal_short_message
from rag.retrievers.evidence_diversity import build_evidence_metadata_view, dedupe_evidences_for_context
from rag.retrievers.parent_aggregation import ParentAggregationChunk, aggregate_parent_evidences
from rag.retrievers.query_expansion import (
    expand_queries,
    expand_queries_with_diagnostics,
    format_query_expansion_detail,
    format_query_variants,
)
from rag.indexes.summary_index import SummaryIndex
from rag.core.text_sanitizer import (
    clean_postgres_text,
    sanitize_chunks,
    sanitize_document_blocks,
    sanitize_for_postgres,
    sanitize_parse_quality,
)
from app.schemas.rag import (
    DocumentBlock,
    Evidence,
    IndexResponse,
    IndexTextRequest,
    OverviewResponse,
    ParseQuality,
    QueryRequest,
    QueryResponse,
)
from app.core.io_concurrency import configured_cpu_workers, configured_io_workers, process_io_limiter, run_llm_io


TOKEN_PATTERN = re.compile(r"[\u4e00-\u9fff]|[a-zA-Z0-9_+#.-]+")
DEFAULT_EMBEDDING_DIMENSIONS = 1024
DEFAULT_DASHSCOPE_EMBEDDING_MODEL = "text-embedding-v4"
DEFAULT_DASHSCOPE_EMBEDDING_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_DASHSCOPE_EMBEDDING_BATCH_SIZE = 10
DEFAULT_FUSION_STRATEGY = "weighted_rrf"
DEFAULT_FUSION_RRF_K = 60
DEFAULT_FUSION_DIAGNOSTIC_LIMIT = 20


def index_chunk_workers() -> int:
    """读取递归切块和本地 token 统计 Worker 数，CPU/内存阶段默认 n+1=9。"""
    return configured_cpu_workers("RAG_INDEX_CHUNK_WORKERS")


@dataclass(frozen=True)
class RankedRetrievalRun:
    """描述一个查询变体在单个召回通道中的有序结果。"""

    query_index: int
    retrieval_source: str
    hits: list[tuple[str, float]]

    @property
    def query_kind(self) -> str:
        """区分原始问题和 Multi-Query 扩展问题。"""
        return "original" if self.query_index == 0 else "expanded"


@dataclass(frozen=True)
class EmbeddingBatchConfig:
    """保存百炼 embedding 动态批处理配置。"""

    max_size: int
    wait_ms: int
    max_in_flight: int


@dataclass(frozen=True)
class FusionConfig:
    """保存可解释的确定性融合配置和安全回退信息。"""

    requested_strategy: str
    strategy: str
    rrf_k: int
    bm25_weight: float
    vector_weight: float
    original_query_weight: float
    expanded_query_weight: float
    score_blend: float
    diagnostic_limit: int
    fallback_reason: str | None = None
    configuration_warnings: tuple[str, ...] = ()

    @classmethod
    def from_env(cls) -> "FusionConfig":
        """读取融合环境变量，非法排序权重统一回退到等权 RRF。"""
        requested_strategy = (os.getenv("RAG_FUSION_STRATEGY") or DEFAULT_FUSION_STRATEGY).strip().lower()
        warnings: list[str] = []
        fallback_reasons: list[str] = []
        strategy = requested_strategy
        if requested_strategy not in {"weighted_rrf", "rrf"}:
            strategy = "rrf"
            fallback_reasons.append(f"未知 RAG_FUSION_STRATEGY: {requested_strategy}")

        rrf_k = read_bounded_int_env(
            "RAG_FUSION_RRF_K",
            DEFAULT_FUSION_RRF_K,
            minimum=1,
            maximum=10000,
            warnings=warnings,
        )
        diagnostic_limit = read_bounded_int_env(
            "RAG_FUSION_DIAGNOSTIC_LIMIT",
            DEFAULT_FUSION_DIAGNOSTIC_LIMIT,
            minimum=1,
            maximum=100,
            warnings=warnings,
        )
        weight_warnings: list[str] = []
        bm25_weight = read_bounded_float_env(
            "RAG_FUSION_BM25_WEIGHT", 1.0, minimum=0.0, maximum=10.0, warnings=weight_warnings
        )
        vector_weight = read_bounded_float_env(
            "RAG_FUSION_VECTOR_WEIGHT", 1.0, minimum=0.0, maximum=10.0, warnings=weight_warnings
        )
        original_query_weight = read_bounded_float_env(
            "RAG_FUSION_ORIGINAL_QUERY_WEIGHT", 1.2, minimum=0.0, maximum=10.0, warnings=weight_warnings
        )
        expanded_query_weight = read_bounded_float_env(
            "RAG_FUSION_EXPANDED_QUERY_WEIGHT", 1.0, minimum=0.0, maximum=10.0, warnings=weight_warnings
        )
        score_blend = read_bounded_float_env(
            "RAG_FUSION_SCORE_BLEND", 0.15, minimum=0.0, maximum=1.0, warnings=weight_warnings
        )
        warnings.extend(weight_warnings)
        if strategy == "weighted_rrf" and weight_warnings:
            strategy = "rrf"
            fallback_reasons.append("融合权重配置非法，已回退等权 RRF")
        if strategy == "weighted_rrf" and (bm25_weight + vector_weight <= 0 or original_query_weight + expanded_query_weight <= 0):
            strategy = "rrf"
            fallback_reasons.append("融合通道权重或查询权重全部为 0，已回退等权 RRF")

        return cls(
            requested_strategy=requested_strategy,
            strategy=strategy,
            rrf_k=rrf_k,
            bm25_weight=bm25_weight,
            vector_weight=vector_weight,
            original_query_weight=original_query_weight,
            expanded_query_weight=expanded_query_weight,
            score_blend=score_blend,
            diagnostic_limit=diagnostic_limit,
            fallback_reason="；".join(fallback_reasons) or None,
            configuration_warnings=tuple(warnings),
        )

    def run_weight(self, run: RankedRetrievalRun) -> float:
        """计算召回通道权重和查询类型权重的乘积。"""
        if self.strategy == "rrf":
            return 1.0
        channel_weight = self.bm25_weight if run.retrieval_source == "bm25" else self.vector_weight
        query_weight = self.original_query_weight if run.query_index == 0 else self.expanded_query_weight
        return channel_weight * query_weight

    def public_config(self) -> dict[str, float]:
        """返回可写入查询诊断的融合权重。"""
        return {
            "bm25Weight": round(self.bm25_weight, 6),
            "vectorWeight": round(self.vector_weight, 6),
            "originalQueryWeight": round(self.original_query_weight, 6),
            "expandedQueryWeight": round(self.expanded_query_weight, 6),
            "scoreBlend": round(self.score_blend, 6),
        }


@dataclass(frozen=True)
class FusionResult:
    """保存融合排序结果和不含正文的可观测诊断。"""

    ranked_hits: list[tuple[str, float]]
    config: FusionConfig
    input_runs: list[dict[str, Any]]
    candidate_details: list[dict[str, Any]]

    def diagnostics(self) -> dict[str, Any]:
        """返回可直接合并到 QueryResponse.diagnostics 的字段。"""
        result: dict[str, Any] = {
            "fusionRequestedStrategy": self.config.requested_strategy,
            "fusionStrategy": self.config.strategy,
            "fusionRrfK": self.config.rrf_k,
            "fusionConfig": self.config.public_config(),
            "fusionInputRuns": self.input_runs,
            "fusionCandidateDetails": self.candidate_details,
        }
        if self.config.fallback_reason:
            result["fusionFallbackReason"] = self.config.fallback_reason
        if self.config.configuration_warnings:
            result["fusionConfigurationWarnings"] = list(self.config.configuration_warnings)
        return result


class InMemoryRagStore:
    def __init__(self) -> None:
        self.chunker = RecursiveChunker()
        self.summary_index = SummaryIndex()
        self.documents: dict[str, dict] = {}
        self.chunks: dict[str, Chunk] = {}
        self.term_freqs: dict[str, Counter[str]] = {}
        self.doc_freq: Counter[str] = Counter()
        self.embeddings: dict[str, list[float]] = {}

    @logged_rag_method("index.text", "memory_index_text", "内存模式索引文本资料")
    def index_text(self, request: IndexTextRequest) -> IndexResponse:
        block = DocumentBlock(
            documentId=request.documentId,
            blockId=f"{request.documentId}-manual-1",
            fileType=request.documentType,
            blockType="text",
            sectionTitle="全文",
            contentText=request.content,
            parseEngine=request.parser,
            confidence=1.0,
            sourceTitle=request.title,
            sourcePath=request.sourcePath,
            metadata={"source": "manual-text"},
        )
        quality = evaluate_parse_quality(
            QualitySignals(native_text_chars=len(request.content), paragraph_count=1),
            high_precision=False,
        )
        return self.index_blocks(
            document_id=request.documentId,
            title=request.title,
            document_type=request.documentType,
            source=request.source,
            user_id=request.userId,
            visibility_scope=request.visibilityScope,
            language=request.language,
            parser=request.parser,
            blocks=[block],
            parse_quality=quality,
            status="READY",
            source_path=request.sourcePath,
        )

    @logged_rag_method("index.blocks", "memory_index_blocks", "内存模式写入解析块索引")
    def index_blocks(
        self,
        *,
        document_id: str,
        title: str,
        document_type: str,
        source: str,
        user_id: str,
        visibility_scope: str,
        language: str,
        parser: str,
        blocks: list[DocumentBlock],
        parse_quality: ParseQuality,
        status: str,
        source_path: str | None = None,
        progress_reporter: RagProgressReporter | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> IndexResponse:
        document_id = clean_postgres_text(document_id)
        title = clean_postgres_text(title)
        document_type = clean_postgres_text(document_type)
        source = clean_postgres_text(source)
        user_id = clean_postgres_text(user_id)
        visibility_scope = clean_postgres_text(visibility_scope)
        language = clean_postgres_text(language)
        parser = clean_postgres_text(parser)
        status = clean_postgres_text(status)
        source_path = clean_postgres_text(source_path) if source_path else source_path
        if progress_reporter:
            progress_reporter.emit("sanitize.blocks", "正在清洗解析块正文和元数据", current_step=4, total_steps=8, percent=28)
        parse_quality = sanitize_parse_quality(parse_quality)
        blocks = sanitize_document_blocks(blocks)
        metadata_parse_quality = parse_quality.model_copy(update={"messages": []}).model_dump()
        metadata_parse_quality["messageCount"] = len(parse_quality.messages)
        metadata = sanitize_for_postgres({
            "documentId": document_id,
            "title": title,
            "documentType": document_type,
            "source": source,
            "sourcePath": source_path,
            "userId": user_id,
            "visibilityScope": visibility_scope,
            "uploadTime": utc_now_iso(),
            "language": language,
            "parser": parser,
            "parseStatus": status,
            "parseQuality": metadata_parse_quality,
        })
        if extra_metadata:
            metadata.update(sanitize_for_postgres(extra_metadata))
        self._remove_document(document_id)
        if progress_reporter:
            progress_reporter.emit("chunk.recursive", "正在按标题、段落、句子和长度预算执行递归切块", current_step=5, total_steps=8, percent=32)
        chunks = sanitize_chunks(self.chunker.split_blocks(blocks, document_id=document_id, metadata=metadata))
        if progress_reporter:
            progress_reporter.emit(
                "chunk.recursive",
                f"当前文件被切分为 {len(chunks)} 块",
                status="COMPLETED",
                current_step=5,
                total_steps=8,
                current_chunk=0,
                total_chunks=len(chunks),
                percent=38,
            )
            progress_reporter.emit("summary.index", "正在生成文档摘要和章节摘要索引", current_step=6, total_steps=8, percent=42)
        summaries = sanitize_for_postgres(self.summary_index.build(chunks))
        summary_chunks = sanitize_chunks(
            self.summary_index.build_parent_summary_chunks(
                chunks,
                document_id=document_id,
                start_position=len(chunks),
            )
        )
        chunks = [*chunks, *summary_chunks]
        process_event(
            stage="index.blocks",
            action="memory_index_blocks_chunked",
            message=f"内存模式准备写入 {len(chunks)} 个切块",
            context={"chunkCount": len(chunks), "summaryChildCount": len(summary_chunks), "parser": parser, "status": status},
        )
        total_chunks = len(chunks)
        worker_count = index_chunk_workers()
        process_event(
            stage="embedding.chunk",
            action="memory_embedding_batch_start",
            message=f"启动动态批处理生成 {total_chunks} 个内存 chunk embedding",
            context={"chunkCount": total_chunks, "workerCount": worker_count, "documentId": document_id},
        )
        if progress_reporter:
            progress_reporter.emit(
                "embedding.chunk",
                "后端启动动态批处理生成切块向量",
                current_step=7,
                total_steps=8,
                current_chunk=0,
                total_chunks=total_chunks,
                percent=44,
                detail=f"目前在使用 {embedding_model_name()} 模型按动态批处理生成切块向量",
            )

        with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="rag-memory-token") as pool:
            token_counts_ordered = list(pool.map(lambda chunk: Counter(tokenize(chunk.text)), chunks))
        embeddings = embed_texts([chunk.text for chunk in chunks])
        if len(embeddings) != total_chunks:
            raise RuntimeError("内存 RAG chunk 批量向量准备数量不完整")
        prepared_chunks_ordered = [
            (chunk, token_counts, embedding)
            for chunk, token_counts, embedding in zip(chunks, token_counts_ordered, embeddings)
        ]
        for completed, (chunk, _, _) in enumerate(prepared_chunks_ordered, start=1):
            process_event(
                stage="embedding.chunk",
                action="memory_embedding_chunk",
                message=f"第 {completed}/{total_chunks} 块：动态批处理 embedding 已生成",
                context={
                    "chunkIndex": completed,
                    "completedChunks": completed,
                    "totalChunks": total_chunks,
                    "chunkId": chunk.chunk_id,
                    "documentId": document_id,
                    "workerCount": worker_count,
                    "batchMode": "dynamic",
                },
            )
            if progress_reporter:
                progress_reporter.emit(
                    "embedding.chunk",
                    f"第 {completed}/{total_chunks} 块：动态批处理向量已生成",
                    current_step=7,
                    total_steps=8,
                    current_chunk=completed,
                    total_chunks=total_chunks,
                    chunk_id=chunk.chunk_id,
                    percent=chunk_percent(completed, total_chunks, 45, 86),
                    detail=f"目前在使用 {embedding_model_name()} 模型完成批量切块向量生成事件",
                )

        for index, (chunk, token_counts, embedding) in enumerate(prepared_chunks_ordered, start=1):
            if progress_reporter:
                progress_reporter.emit(
                    "memory.upsert.chunk",
                    f"第 {index}/{total_chunks} 块：写入内存检索索引",
                    current_step=8,
                    total_steps=8,
                    current_chunk=index,
                    total_chunks=total_chunks,
                    chunk_id=chunk.chunk_id,
                    percent=chunk_percent(index, total_chunks, 48, 92),
                )
            self.chunks[chunk.chunk_id] = chunk
            self.term_freqs[chunk.chunk_id] = token_counts
            self.doc_freq.update(set(token_counts))
            self.embeddings[chunk.chunk_id] = embedding
            process_event(
                stage="memory.upsert.chunk",
                action="memory_upsert_chunk",
                message=f"第 {index}/{total_chunks} 块：写入内存检索索引",
                context={
                    "chunkIndex": index,
                    "totalChunks": total_chunks,
                    "chunkId": chunk.chunk_id,
                    "tokenCount": sum(token_counts.values()),
                    "documentId": document_id,
                },
            )

        self.documents[document_id] = {
            **metadata,
            "chunkCount": len(chunks),
            "summaries": summaries,
        }
        final_status = status if chunks else "FAILED"
        if progress_reporter:
            progress_reporter.emit(
                "index.completed" if chunks else "index.failed",
                f"索引完成：状态 {final_status}，共 {len(chunks)} 个切块",
                status="COMPLETED" if chunks else "FAILED",
                current_step=8,
                total_steps=8,
                current_chunk=len(chunks),
                total_chunks=len(chunks),
                percent=100 if chunks else 0,
                parser=parser,
                extra_context={"parseStatus": final_status, "chunkCount": len(chunks), "parser": parser},
            )
        return IndexResponse(
            documentId=document_id,
            title=title,
            status=final_status,
            chunkCount=len(chunks),
            parser=parser,
            documentSummary=summaries["documentSummary"],
            parseQuality=parse_quality,
            progressEvents=progress_reporter.events if progress_reporter else [],
        )

    @observe_query
    @logged_rag_method("query.pipeline", "memory_query", "内存模式执行 RAG 检索问答")
    def query(self, request: QueryRequest, progress_reporter: RagProgressReporter | None = None) -> QueryResponse:
        """执行 RAG 查询；任务接口可注入 reporter 实时读取阶段事件。"""
        progress_reporter = progress_reporter or RagProgressReporter(document_id="query", persist=False)
        progress_reporter.emit("query.expand", "正在生成 Multi-Query 查询变体", current_step=1, total_steps=8, percent=8)
        query_expansion = expand_queries_with_diagnostics(request.question)
        expanded_queries = query_expansion.queries
        # 阶段 1：Multi-Query 改写 —— 记录改写前后的 query，用于判断"是不是改乱了"。
        record_retrieval_stage(
            "query-expand",
            input_data={"original_query": request.question},
            output_data={"expanded_queries": expanded_queries},
            metadata={"provider": getattr(query_expansion, "provider", None), "count": len(expanded_queries)},
        )
        progress_reporter.emit(
            "query.expand",
            f"Multi-Query 已生成 {len(expanded_queries)} 个查询变体，生成方式：{query_expansion.provider}",
            status="COMPLETED",
            current_step=1,
            total_steps=8,
            percent=14,
            detail=format_query_expansion_detail(query_expansion),
        )
        filter_plan = build_metadata_filter_plan(request.metadataFilter)
        progress_reporter.emit("query.filter", "正在按元数据过滤候选切块", current_step=2, total_steps=8, percent=18)
        scoped_chunks = self._filter_chunks(filter_plan.system_filter)
        filtered_chunks = [
            chunk
            for chunk in scoped_chunks
            if matches_metadata_filter(chunk.metadata, MetadataFilterPlan(business_filter=filter_plan.business_filter))
        ]
        progress_reporter.emit(
            "query.filter",
            f"元数据过滤完成：保留 {len(filtered_chunks)} 个候选切块",
            status="COMPLETED",
            current_step=2,
            total_steps=8,
            percent=24,
            detail=format_metadata_filter_plan(filter_plan, total_count=len(scoped_chunks), filtered_count=len(filtered_chunks)),
        )
        # 阶段 2：元数据过滤 —— 记录过滤前后数量，用于判断"是不是被过滤条件筛掉了"。
        record_retrieval_stage(
            "query-filter",
            input_data={"metadata_filter": request.metadataFilter},
            output_data={
                "scoped_chunk_count": len(scoped_chunks),
                "filtered_chunk_count": len(filtered_chunks),
            },
        )
        ranked_runs: list[RankedRetrievalRun] = []
        diagnostics: dict[str, Any] = {
            "expandedQueries": expanded_queries,
            **query_expansion.diagnostics(),
            "totalCandidateChunkCount": len(scoped_chunks),
            "filteredChunkCount": len(filtered_chunks),
            **filter_plan.diagnostics(),
        }

        candidate_budget = max(request.topK * request.candidateMultiplier, 20)
        # Multi-Query 向量一次批量送模，避免为每个查询变体串行等待一次 embedding HTTP。
        query_vectors = embed_texts(expanded_queries)
        for query_index, query_text in enumerate(expanded_queries):
            progress_reporter.emit("query.bm25", f"BM25 召回：{query_text}", current_step=3, total_steps=8, percent=30)
            bm25_hits = self._bm25_search(query_text, filtered_chunks, limit=candidate_budget)
            ranked_runs.append(RankedRetrievalRun(query_index, "bm25", bm25_hits))
            progress_reporter.emit(
                "query.bm25",
                f"BM25 召回完成：{query_text}，命中 {len(bm25_hits)} 条",
                status="COMPLETED",
                current_step=3,
                total_steps=8,
                percent=36,
                detail=format_ranked_hits(bm25_hits, lambda chunk_id: self._to_evidence(chunk_id, 0.0, retrieval_source="bm25")),
            )
            progress_reporter.emit("query.vector", f"向量召回：{query_text}", current_step=4, total_steps=8, percent=45)
            vector_hits = self._vector_search(
                query_text,
                filtered_chunks,
                limit=candidate_budget,
                query_vector=query_vectors[query_index],
            )
            ranked_runs.append(RankedRetrievalRun(query_index, "vector", vector_hits))
            progress_reporter.emit(
                "query.vector",
                f"向量召回完成：{query_text}，命中 {len(vector_hits)} 条",
                status="COMPLETED",
                current_step=4,
                total_steps=8,
                percent=52,
                detail=format_ranked_hits(vector_hits, lambda chunk_id: self._to_evidence(chunk_id, 0.0, retrieval_source="vector")),
            )

        progress_reporter.emit("query.fusion", "正在执行可配置的确定性 RRF/RAG-Fusion 融合排序", current_step=5, total_steps=8, percent=62)
        # 阶段 3：召回 —— 分别记录 BM25 与向量两路召回结果。
        # 这是判断"是不是压根没召回"的直接证据：若正确文档不在任一 run 里，
        # 说明问题在上游（切块/embedding/改写），而不是融合或重排。
        record_retrieval_stage(
            "retrieval-runs",
            input_data={"expanded_query_count": len(expanded_queries), "candidate_budget": candidate_budget},
            output_data={
                "runs": [
                    {
                        "run_index": run.query_index,
                        "source": run.retrieval_source,
                        "hit_count": len(run.hits),
                        "top_hits": [
                            {"chunk_id": chunk_id, "score": score}
                            for chunk_id, score in run.hits[:10]
                        ],
                    }
                    for run in ranked_runs
                ]
            },
        )
        fusion_result = fuse_ranked_runs(ranked_runs)
        diagnostics.update(fusion_result.diagnostics())
        diagnostics["candidateBudget"] = candidate_budget
        candidates = fusion_result.ranked_hits[:candidate_budget]
        candidate_evidences = [
            self._to_evidence(chunk_id, score, retrieval_source="fusion")
            for chunk_id, score in candidates
        ]
        parent_aggregated = aggregate_parent_evidences(
            candidate_evidences,
            chunks=[
                ParentAggregationChunk(
                    chunk_id=chunk.chunk_id,
                    document_id=chunk.document_id,
                    text=chunk.text,
                    metadata=chunk.metadata,
                )
                for chunk in filtered_chunks
            ],
            limit=candidate_budget,
        )
        candidate_evidences = parent_aggregated.evidences
        diagnostics.update(parent_aggregated.diagnostics())
        progress_reporter.emit(
            "query.fusion",
            f"RAG-Fusion 完成：策略 {fusion_result.config.strategy}，融合 {len(ranked_runs)} 个召回列表，父段聚合后得到 {len(candidate_evidences)} 个候选",
            status="COMPLETED",
            current_step=5,
            total_steps=8,
            percent=70,
            detail=format_evidence_titles(candidate_evidences),
        )
        # 阶段 4：融合 —— 记录融合后的候选与分数。
        record_retrieval_stage(
            "fusion",
            input_data={"run_count": len(ranked_runs)},
            output_data={
                "strategy": fusion_result.config.strategy,
                "candidates": [
                    {"evidence_id": item.evidenceId, "score": item.score}
                    for item in candidate_evidences[:20]
                ],
                "candidate_count": len(candidate_evidences),
            },
        )
        rerank_model = os.getenv("RAG_RERANK_MODEL") or "qwen3-rerank"
        progress_reporter.emit(
            "query.rerank",
            f"目前在使用 {rerank_model} 模型完成候选 evidence 重排事件",
            current_step=6,
            total_steps=8,
            percent=78,
            detail=f"目前在使用 {rerank_model} 模型完成候选 evidence 重排事件",
        )
        # 归因关键：记录【重排前】的候选与排名，用于和重排后对比。
        # 只有同时留下前后两份排名，才能判断某条证据是"没召回"还是"被重排挤掉"。
        rank_before = [
            {
                "evidence_id": item.evidenceId,
                "score": item.score,
                "rank": index + 1,
            }
            for index, item in enumerate(candidate_evidences)
        ]
        reranked = rerank_evidences(request.question, candidate_evidences, candidate_budget)
        diagnostics.update(reranked.diagnostics())
        diversified = dedupe_evidences_for_context(request.question, reranked.evidences, request.topK)
        diagnostics.update(diversified.diagnostics())
        # 记录【重排后】的排名，并标出被淘汰的候选。
        rank_after = [
            {
                "evidence_id": item.evidenceId,
                "score": item.score,
                "rank": index + 1,
            }
            for index, item in enumerate(diversified.evidences)
        ]
        kept_ids = {item["evidence_id"] for item in rank_after}
        record_retrieval_stage(
            "rerank",
            input_data={"candidates": len(candidate_evidences), "top_k": request.topK},
            output_data={
                "rank_before": rank_before,
                "rank_after": rank_after,
                "kept_ids": sorted(kept_ids),
                "dropped_ids": [
                    item["evidence_id"]
                    for item in rank_before
                    if item["evidence_id"] not in kept_ids
                ],
            },
            metadata={"reranker": rerank_model},
        )
        progress_reporter.emit(
            "query.rerank",
            f"重排完成：输入 {len(candidate_evidences)} 条，保留 {len(diversified.evidences)} 条最终 evidence",
            status="COMPLETED",
            current_step=6,
            total_steps=8,
            percent=84,
            detail=format_evidence_titles(diversified.evidences),
        )
        guard = evaluate_answer_guard(
            question=request.question,
            expanded_queries=expanded_queries,
            evidences=diversified.evidences,
            diagnostics=diagnostics,
        )
        diagnostics["answerGuard"] = guard.diagnostics()
        supporting_evidence_ids = set(guard.supportingEvidenceIds)
        supporting_evidences = [
            item
            for item in diversified.evidences
            if item.evidenceId in supporting_evidence_ids
        ]
        # 阶段 5：回答准入 —— 记录拒答判定与支持证据。
        # 拒答是"检索没召回"的一种表现：证据不足时系统主动不答，避免幻觉。
        record_retrieval_stage(
            "answer-guard",
            input_data={"candidate_count": len(diversified.evidences)},
            output_data={
                "answer_status": guard.answerStatus,
                "refusal_reason": guard.refusalReason,
                "confidence": guard.confidence,
                "supporting_evidence_ids": guard.supportingEvidenceIds,
                "thresholds": summarize_value(guard.thresholds, 200),
            },
        )
        progress_reporter.emit(
            "query.guard",
            guard.message if guard.answerStatus == "ANSWERED" else f"回答准入拒答：{guard.refusalReason}，可回答分 {guard.confidence:.4f}",
            status="COMPLETED",
            current_step=7,
            total_steps=8,
            percent=88,
            detail=(
                f"answerStatus={guard.answerStatus}；refusalReason={guard.refusalReason}；"
                f"confidence={guard.confidence:.4f}；supportingEvidenceCount={len(guard.supportingEvidenceIds)}；"
                f"candidateCount={len(diversified.evidences)}；thresholds={guard.thresholds}"
            ),
        )
        if guard.answerStatus == "REFUSED":
            progress_reporter.emit(
                "query.answer",
                "证据不足，已跳过 LLM 回答生成",
                status="COMPLETED",
                current_step=8,
                total_steps=8,
                percent=100,
                detail=f"refusalReason={guard.refusalReason}；未调用回答模型",
            )
            return QueryResponse(
                answer=guard.message,
                answerStatus=guard.answerStatus,
                refusalReason=guard.refusalReason,
                refusalPolicy=guard.refusalPolicy,
                confidence=guard.confidence,
                supportingEvidenceIds=[],
                refusalMessage=refusal_short_message(guard.refusalReason),
                expandedQueries=expanded_queries,
                evidences=[],
                diagnostics=diagnostics,
                progressEvents=progress_reporter.events,
            )

        answer_model = os.getenv("RAG_LLM_MODEL") or "qwen-plus"
        progress_reporter.emit(
            "query.answer",
            f"目前在使用 {answer_model} 模型完成基于 evidence 生成回答事件",
            current_step=8,
            total_steps=8,
            percent=92,
            detail=f"目前在使用 {answer_model} 模型完成基于 evidence 生成回答事件",
        )
        generated = generate_grounded_answer(request.question, supporting_evidences)
        diagnostics.update(generated.diagnostics())
        # 阶段 6：生成 —— 记录模型、问题、最终喂进去的证据 id 与回答。
        # 【归因关键】把"喂进去的证据"和"回答"放在一起，
        # 若回答里出现证据中没有的内容，即可判定为生成阶段幻觉。
        record_retrieval_stage(
            "generate-answer",
            input_data={
                "question": request.question,
                "evidence_ids": guard.supportingEvidenceIds,
                "evidence_count": len(supporting_evidences),
            },
            output_data={
                "answer": summarize_value(generated.answer, 1200),
                "answer_model": generated.diagnostics().get("answerModel") or answer_model,
            },
            metadata={"model": answer_model},
        )
        progress_reporter.emit(
            "query.answer",
            "RAG 检索问答完成",
            status="COMPLETED",
            current_step=8,
            total_steps=8,
            percent=100,
            detail=f"回答模型：{generated.diagnostics().get('answerModel') or answer_model}；引用 evidence 数：{len(supporting_evidences)}",
        )
        return QueryResponse(
            answer=generated.answer,
            answerStatus=guard.answerStatus,
            refusalReason=guard.refusalReason,
            refusalPolicy=guard.refusalPolicy,
            confidence=guard.confidence,
            supportingEvidenceIds=guard.supportingEvidenceIds,
            refusalMessage=None,
            expandedQueries=expanded_queries,
            evidences=supporting_evidences,
            diagnostics=diagnostics,
            progressEvents=progress_reporter.events,
        )

    @logged_rag_method("overview", "memory_overview", "读取内存模式 RAG 概览")
    def overview(self) -> OverviewResponse:
        last_title = None
        if self.documents:
            last_doc = list(self.documents.values())[-1]
            last_title = last_doc.get("title")
        return OverviewResponse(
            documentCount=len(self.documents),
            chunkCount=len(self.chunks),
            evidenceCount=len(self.chunks),
            lastIndexedTitle=last_title,
        )

    @logged_rag_method("evidence.list", "memory_list_evidences", "读取内存模式文档 evidence")
    def list_evidences(self, document_id: str, limit: int = 20, *, full_text: bool = False) -> list[Evidence]:
        chunk_ids = [
            chunk.chunk_id
            for chunk in sorted(
                self.chunks.values(),
                key=lambda item: int(item.metadata.get("chunkPosition") or 0),
            )
            if chunk.document_id == document_id
        ]
        evidences = [self._to_evidence(chunk_id, 1.0, retrieval_source="summary") for chunk_id in chunk_ids[:limit]]
        if not full_text:
            return evidences
        return [
            evidence.model_copy(update={"snippet": self.chunks[chunk_id].text.strip()})
            for evidence, chunk_id in zip(evidences, chunk_ids[:limit], strict=True)
        ]

    def promote_staged_index(
        self,
        *,
        canonical_document_id: str,
        staging_document_id: str,
        job_id: str,
        request_version: int,
        expected_chunk_count: int | None = None,
    ) -> dict[str, Any]:
        """内存模式下幂等复制 staging chunks 为 canonical chunks。"""
        staging_chunks = [
            chunk
            for chunk in sorted(self.chunks.values(), key=lambda item: int(item.metadata.get("chunkPosition") or 0))
            if chunk.document_id == staging_document_id
        ]
        if not staging_chunks:
            raise RuntimeError(f"staging 索引不存在或切块为空: {staging_document_id}")
        expected_count = expected_chunk_count or len(staging_chunks)
        if expected_count != len(staging_chunks):
            raise RuntimeError("staging 切块数与 Java result 不一致")
        canonical_chunks = [chunk for chunk in self.chunks.values() if chunk.document_id == canonical_document_id]
        if canonical_chunks:
            try:
                canonical_version = int(canonical_chunks[0].metadata.get("requestVersion") or 0)
            except Exception:
                canonical_version = 0
            if canonical_version > int(request_version):
                raise RuntimeError(
                    "拒绝用旧版本 staging 覆盖新 canonical："
                    f"canonicalVersion={canonical_version}, requestVersion={request_version}, documentId={canonical_document_id}"
                )
        if len(canonical_chunks) == expected_count and canonical_chunks:
            metadata = canonical_chunks[0].metadata
            if (
                str(metadata.get("sourceJobId") or metadata.get("jobId") or "") == str(job_id)
                and str(metadata.get("requestVersion") or "") == str(request_version)
                and str(metadata.get("stagingDocumentId") or "") == str(staging_document_id)
            ):
                return {
                    "alreadyPromoted": True,
                    "canonicalChunkCount": len(canonical_chunks),
                    "stagingChunkCount": len(staging_chunks),
                }
        self._remove_document(canonical_document_id)
        staging_doc = dict(self.documents.get(staging_document_id) or {})
        staging_doc["documentId"] = canonical_document_id
        staging_doc["visibilityScope"] = "private"
        self.documents[canonical_document_id] = staging_doc
        for chunk in staging_chunks:
            metadata = dict(chunk.metadata)
            metadata.update(
                {
                    "documentId": canonical_document_id,
                    "canonicalDocumentId": canonical_document_id,
                    "stagingDocumentId": staging_document_id,
                    "sourceJobId": job_id,
                    "jobId": job_id,
                    "requestVersion": request_version,
                    "visibilityScope": "private",
                }
            )
            new_chunk_id = chunk.chunk_id.replace(staging_document_id, canonical_document_id, 1)
            promoted = Chunk(
                chunk_id=new_chunk_id,
                document_id=canonical_document_id,
                text=chunk.text,
                metadata=metadata,
            )
            self.chunks[new_chunk_id] = promoted
            self.term_freqs[new_chunk_id] = Counter(tokenize(promoted.text))
            self.doc_freq.update(set(self.term_freqs[new_chunk_id]))
            self.embeddings[new_chunk_id] = list(self.embeddings.get(chunk.chunk_id, []))
        if staging_document_id in self.documents:
            self.documents[staging_document_id]["visibilityScope"] = "staging_promoted"
        return {
            "alreadyPromoted": False,
            "canonicalChunkCount": len(staging_chunks),
            "stagingChunkCount": len(staging_chunks),
        }

    @logged_rag_method("index.cleanup", "memory_remove_document", "清理旧内存索引")
    def _remove_document(self, document_id: str) -> None:
        old_chunk_ids = [chunk_id for chunk_id, chunk in self.chunks.items() if chunk.document_id == document_id]
        for chunk_id in old_chunk_ids:
            old_terms = self.term_freqs.pop(chunk_id, Counter())
            for term in set(old_terms):
                self.doc_freq[term] -= 1
                if self.doc_freq[term] <= 0:
                    del self.doc_freq[term]
            self.chunks.pop(chunk_id, None)
            self.embeddings.pop(chunk_id, None)
        self.documents.pop(document_id, None)

    @logged_rag_method("query.filter", "memory_filter_chunks", "按元数据过滤内存候选切块")
    def _filter_chunks(self, metadata_filter: dict) -> list[Chunk]:
        if not metadata_filter:
            return list(self.chunks.values())

        filter_plan = build_metadata_filter_plan(metadata_filter)
        result = []
        for chunk in self.chunks.values():
            if matches_metadata_filter(chunk.metadata, filter_plan):
                result.append(chunk)
        return result

    @logged_rag_method("query.bm25", "memory_bm25_search", "执行内存 BM25 召回")
    def _bm25_search(self, query_text: str, chunks: list[Chunk], limit: int) -> list[tuple[str, float]]:
        query_terms = tokenize(query_text)
        if not query_terms:
            return []
        avgdl = sum(sum(self.term_freqs.get(chunk.chunk_id, Counter()).values()) for chunk in chunks) / max(len(chunks), 1)
        k1 = 1.5
        b = 0.75
        scores: list[tuple[str, float]] = []
        total_docs = max(len(self.chunks), 1)
        for chunk in chunks:
            tf = self.term_freqs.get(chunk.chunk_id, Counter())
            doc_len = sum(tf.values()) or 1
            score = 0.0
            for term in query_terms:
                freq = tf.get(term, 0)
                if freq == 0:
                    continue
                df = self.doc_freq.get(term, 0)
                idf = math.log(1 + (total_docs - df + 0.5) / (df + 0.5))
                score += idf * (freq * (k1 + 1)) / (freq + k1 * (1 - b + b * doc_len / max(avgdl, 1)))
            if score > 0:
                scores.append((chunk.chunk_id, score))
        return sorted(scores, key=lambda item: item[1], reverse=True)[:limit]

    @logged_rag_method("query.vector", "memory_vector_search", "执行内存向量召回")
    def _vector_search(
        self,
        query_text: str,
        chunks: list[Chunk],
        limit: int,
        *,
        query_vector: list[float] | None = None,
    ) -> list[tuple[str, float]]:
        """使用预批量生成的查询向量召回；兼容直接调用时再单条向量化。"""
        resolved_vector = query_vector if query_vector is not None else embed_text(query_text)
        scores = []
        for chunk in chunks:
            score = cosine_similarity(resolved_vector, self.embeddings.get(chunk.chunk_id, []))
            if score > 0:
                scores.append((chunk.chunk_id, score))
        return sorted(scores, key=lambda item: item[1], reverse=True)[:limit]

    def _to_evidence(self, chunk_id: str, score: float, retrieval_source: str) -> Evidence:
        chunk = self.chunks[chunk_id]
        metadata = chunk.metadata
        snippet = " ".join(chunk.text.split())
        if len(snippet) > 220:
            snippet = snippet[:220].rstrip() + "..."
        title = str(metadata.get("title") or metadata.get("sourceTitle") or "未命名资料")
        section_title = str(metadata.get("sectionTitle") or metadata.get("sectionName") or "全文")
        return Evidence(
            evidenceId=chunk.chunk_id,
            documentId=chunk.document_id,
            documentTitle=title,
            blockId=as_optional_str(metadata.get("blockId")),
            blockType=as_optional_str(metadata.get("blockType")),
            pageIndex=as_optional_int(metadata.get("pageIndex")),
            slideIndex=as_optional_int(metadata.get("slideIndex")),
            startTime=as_optional_str(metadata.get("startTime")),
            endTime=as_optional_str(metadata.get("endTime")),
            sheetName=as_optional_str(metadata.get("sheetName")),
            cellRange=as_optional_str(metadata.get("cellRange")),
            sectionTitle=section_title,
            title=title,
            snippet=snippet,
            source=str(metadata.get("source") or "unknown"),
            sourcePath=public_http_source(metadata.get("sourcePath")),
            assetPath=public_http_source(metadata.get("assetPath")),
            playbackUrl=build_playback_url(
                document_id=chunk.document_id,
                title=title,
                metadata=metadata,
            ),
            sectionName=section_title,
            documentType=str(metadata.get("documentType") or "document"),
            score=round(score, 6),
            retrievalSource=retrieval_source,  # type: ignore[arg-type]
            parseEngine=as_optional_str(metadata.get("parseEngine") or metadata.get("parser")),
            metadata=build_evidence_metadata_view(metadata),
        )


def as_optional_str(value: object) -> str | None:
    if value is None or value == "":
        return None
    return str(value)


def as_optional_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def build_playback_url(*, document_id: str, title: str, metadata: dict[str, Any]) -> str | None:
    """根据视频 evidence 元数据生成播放定位链接。"""
    start_time = as_optional_str(metadata.get("startTime"))
    if not start_time:
        return None
    if str(metadata.get("sourcePlatform") or "").strip().lower() == "douyin":
        # 抖音当前只保存作品页和转写文本，不能把网页地址交给站内 HTML5 播放器。
        return public_http_source(first_present(metadata, "sourceVideoUrl", "sourcePath"))
    start_seconds = timestamp_to_seconds(start_time)
    media_url = public_http_source(first_present(metadata, "playbackUrl", "videoUrl", "mediaUrl", "sourceVideoUrl"))
    if not media_url:
        source_path = public_http_source(metadata.get("sourcePath"))
        if source_path and is_video_url(source_path):
            media_url = source_path
    if media_url:
        base_url = media_url.split("#", 1)[0]
        return f"{base_url}#t={start_seconds}"
    params = {
        "documentId": document_id,
        "title": title,
        "startTime": start_time,
    }
    end_time = as_optional_str(metadata.get("endTime"))
    source_path = public_http_source(metadata.get("sourcePath"))
    if end_time:
        params["endTime"] = end_time
    if source_path:
        params["sourcePath"] = source_path
    return f"/videos?{urlencode(params, quote_via=quote)}"


def is_video_url(value: str) -> bool:
    return bool(re.match(r"^https?://.+\.(mp4|mov|m4v|webm|mkv|avi)(\?.*)?$", value, re.IGNORECASE))


def first_present(metadata: dict[str, Any], *keys: str) -> str | None:
    """从元数据中读取第一个非空字符串。"""
    for key in keys:
        value = as_optional_str(metadata.get(key))
        if value:
            return value
    return None


def timestamp_to_seconds(value: str) -> int:
    """将 HH:MM:SS 或 MM:SS 时间戳转为秒数。"""
    parts = [int(part) for part in value.replace(",", ".").split(".", 1)[0].split(":")]
    if len(parts) == 2:
        minutes, seconds = parts
        return minutes * 60 + seconds
    if len(parts) >= 3:
        hours, minutes, seconds = parts[-3:]
        return hours * 3600 + minutes * 60 + seconds
    return 0


def tokenize(text: str) -> list[str]:
    return [token.lower() for token in TOKEN_PATTERN.findall(text)]


def embed_text(text: str, dimensions: int | None = None) -> list[float]:
    """生成文本向量，生产环境优先使用百炼 embedding，离线测试可显式使用 hash。"""
    target_dimensions = dimensions or embedding_dimensions()
    provider = embedding_provider_name()
    cache_key = (provider, embedding_model_name(), target_dimensions, text)
    return list(cached_embedding(cache_key))


def embed_texts(texts: list[str], dimensions: int | None = None) -> list[list[float]]:
    """按官方批量上限生成多段文本向量，返回顺序与输入文本保持一致。"""
    if not texts:
        return []
    target_dimensions = dimensions or embedding_dimensions()
    provider = embedding_provider_name()
    if provider == "hash":
        return [embed_text(text, dimensions=target_dimensions) for text in texts]
    if provider != "dashscope":
        raise RuntimeError(f"不支持的 RAG_EMBEDDING_PROVIDER: {provider}")
    if len(texts) == 1:
        return [embed_text(texts[0], dimensions=target_dimensions)]
    return dashscope_embed_texts_dynamic(texts, model=embedding_model_name(), dimensions=target_dimensions)


@lru_cache(maxsize=4096)
def cached_embedding(cache_key: tuple[str, str, int, str]) -> tuple[float, ...]:
    provider, model, dimensions, text = cache_key
    if provider == "hash":
        return tuple(hash_embed_text(text, dimensions))
    if provider != "dashscope":
        raise RuntimeError(f"不支持的 RAG_EMBEDDING_PROVIDER: {provider}")
    return tuple(dashscope_embed_text(text, model=model, dimensions=dimensions))


def embedding_dimensions() -> int:
    """读取当前 RAG 向量维度，默认与 text-embedding-v4 对齐为 1024。"""
    return int(os.getenv("RAG_VECTOR_DIMENSIONS", str(DEFAULT_EMBEDDING_DIMENSIONS)))


def embedding_model_name() -> str:
    """读取百炼 embedding 模型名。"""
    return os.getenv("RAG_EMBEDDING_MODEL") or os.getenv("DASHSCOPE_EMBEDDING_MODEL") or DEFAULT_DASHSCOPE_EMBEDDING_MODEL


def embedding_provider_name() -> str:
    """选择 embedding 提供方；生产默认走百炼，离线测试需显式设置 hash。"""
    configured = os.getenv("RAG_EMBEDDING_PROVIDER")
    if configured:
        return configured.strip().lower()
    return "dashscope"


def embedding_batch_config() -> EmbeddingBatchConfig:
    """读取向量化动态批处理参数，默认对齐 text-embedding-v4 官方批量上限。"""
    warnings: list[str] = []
    max_size = read_bounded_int_env(
        "RAG_EMBEDDING_BATCH_MAX_SIZE",
        DEFAULT_DASHSCOPE_EMBEDDING_BATCH_SIZE,
        minimum=1,
        maximum=DEFAULT_DASHSCOPE_EMBEDDING_BATCH_SIZE,
        warnings=warnings,
    )
    wait_ms = read_bounded_int_env("RAG_EMBEDDING_BATCH_WAIT_MS", 1000, minimum=0, maximum=10000, warnings=warnings)
    max_in_flight = read_bounded_int_env(
        "RAG_EMBEDDING_MAX_IN_FLIGHT", 16, minimum=1, maximum=64, warnings=warnings
    )
    for warning in warnings:
        process_event(
            stage="embedding.batch",
            action="embedding_batch_config_warning",
            message=warning,
            level="WARN",
            success=True,
        )
    return EmbeddingBatchConfig(max_size=max_size, wait_ms=wait_ms, max_in_flight=max_in_flight)


def dashscope_embed_text(text: str, *, model: str, dimensions: int) -> list[float]:
    """通过百炼 OpenAI 兼容接口生成真实 embedding。"""
    return dashscope_embed_texts([text], model=model, dimensions=dimensions)[0]


def dashscope_embed_texts_dynamic(texts: list[str], *, model: str, dimensions: int) -> list[list[float]]:
    """将已就绪文本按满批派发；实时队列场景保留等待窗口配置用于诊断。"""
    config = embedding_batch_config()
    batches = [
        (start, texts[start : start + config.max_size])
        for start in range(0, len(texts), config.max_size)
    ]
    process_event(
        stage="embedding.batch",
        action="dashscope_embedding_batch_start",
        message="开始按动态批处理生成文本向量",
        context={
            "textCount": len(texts),
            "batchCount": len(batches),
            "batchMaxSize": config.max_size,
            "batchWaitMs": config.wait_ms,
            "maxInFlight": config.max_in_flight,
            "modelName": model,
        },
    )
    ordered: list[list[float] | None] = [None] * len(texts)

    def run_batch(start: int, batch_texts: list[str]) -> tuple[int, list[list[float]]]:
        return start, dashscope_embed_texts(batch_texts, model=model, dimensions=dimensions)

    with ThreadPoolExecutor(max_workers=config.max_in_flight, thread_name_prefix="rag-embedding-batch") as executor:
        submitted = {executor.submit(run_batch, start, batch_texts): (start, len(batch_texts)) for start, batch_texts in batches}
        for future in as_completed(submitted):
            start, batch_size = submitted[future]
            batch_start = start + 1
            batch_end = start + batch_size
            _, embeddings = future.result()
            for offset, embedding in enumerate(embeddings):
                ordered[start + offset] = embedding
            process_event(
                stage="embedding.batch",
                action="dashscope_embedding_batch_completed",
                message=f"向量化批次完成：第 {batch_start}-{batch_end}/{len(texts)} 条",
                context={
                    "batchStart": batch_start,
                    "batchEnd": batch_end,
                    "batchSize": batch_size,
                    "textCount": len(texts),
                    "modelName": model,
                },
            )
    if any(embedding is None for embedding in ordered):
        raise RuntimeError("百炼 embedding 批量响应数量不完整")
    process_event(
        stage="embedding.batch",
        action="dashscope_embedding_batch_finished",
        message="动态批处理文本向量生成完成",
        context={"textCount": len(texts), "batchCount": len(batches), "modelName": model},
    )
    return [embedding for embedding in ordered if embedding is not None]


def dashscope_embed_texts(texts: list[str], *, model: str, dimensions: int) -> list[list[float]]:
    """通过百炼 OpenAI 兼容接口批量生成真实 embedding。"""
    api_key = os.getenv("DASHSCOPE_API_KEY")
    if not api_key:
        raise RuntimeError("使用百炼 embedding 需要配置 DASHSCOPE_API_KEY")
    base_url = (
        os.getenv("RAG_EMBEDDING_BASE_URL")
        or os.getenv("DASHSCOPE_EMBEDDING_BASE_URL")
        or DEFAULT_DASHSCOPE_EMBEDDING_BASE_URL
    ).rstrip("/")
    timeout = float(os.getenv("RAG_EMBEDDING_TIMEOUT_SECONDS", "30"))
    try:
        import httpx
    except ImportError as exc:
        raise RuntimeError("使用百炼 embedding 需要安装 httpx 依赖") from exc

    payload: dict[str, Any] = {
        "model": model,
        "input": texts[0] if len(texts) == 1 else texts,
        "dimensions": dimensions,
        "encoding_format": "float",
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    with log_model_call(
        stage="embedding.chunk",
        action="dashscope_embedding",
        model_name=model,
        event="文本向量生成",
        extra_context={
            "dimensions": dimensions,
            "textCount": len(texts),
            "textLengths": [len(text) for text in texts],
        },
    ):
        with process_io_limiter.slot(
            "rag.embedding",
            configured_io_workers("RAG_EMBEDDING_MAX_IN_FLIGHT"),
        ):
            def request_embeddings():
                with httpx.Client(timeout=timeout) as client:
                    return client.post(f"{base_url}/embeddings", headers=headers, json=payload)

            response = run_llm_io(request_embeddings)
    if response.status_code >= 400:
        raise RuntimeError(f"百炼 embedding 调用失败: HTTP {response.status_code} {response.text[:500]}")
    data = response.json()
    try:
        raw_items = data["data"]
    except (KeyError, TypeError) as exc:
        raise RuntimeError("百炼 embedding 响应结构不符合预期") from exc
    if not isinstance(raw_items, list) or len(raw_items) != len(texts):
        actual = len(raw_items) if isinstance(raw_items, list) else "非数组"
        raise RuntimeError(f"百炼 embedding 响应数量不符合预期: expected={len(texts)}, actual={actual}")
    ordered: list[list[float] | None] = [None] * len(texts)
    for fallback_index, item in enumerate(raw_items):
        if not isinstance(item, dict):
            raise RuntimeError("百炼 embedding 响应条目不符合预期")
        item_index = item.get("index", item.get("text_index", fallback_index))
        if not isinstance(item_index, int) or not 0 <= item_index < len(texts):
            item_index = fallback_index
        embedding = item.get("embedding")
        if not isinstance(embedding, list) or len(embedding) != dimensions:
            actual = len(embedding) if isinstance(embedding, list) else "非数组"
            raise RuntimeError(f"百炼 embedding 维度不符合预期: expected={dimensions}, actual={actual}")
        ordered[item_index] = [float(value) for value in embedding]
    if any(embedding is None for embedding in ordered):
        raise RuntimeError("百炼 embedding 响应索引不完整")
    return [embedding for embedding in ordered if embedding is not None]


def hash_embed_text(text: str, dimensions: int = DEFAULT_EMBEDDING_DIMENSIONS) -> list[float]:
    """离线测试使用的确定性 hash embedding，不作为生产默认模型。"""
    vector = [0.0] * dimensions
    tokens = tokenize(text)
    for token in tokens:
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        index = int.from_bytes(digest[:4], "big") % dimensions
        sign = 1.0 if digest[4] % 2 == 0 else -1.0
        vector[index] += sign
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0:
        return vector
    return [value / norm for value in vector]


def cosine_similarity(left: list[float], right: list[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if left_norm == 0 or right_norm == 0:
        return 0.0
    return sum(a * b for a, b in zip(left, right)) / (left_norm * right_norm)


def format_metadata_filter(metadata_filter: dict[str, Any]) -> str:
    """格式化查询元数据过滤条件，避免前端只看到过滤阶段名称。"""
    visible_items = [
        f"{key}={value}"
        for key, value in metadata_filter.items()
        if value is not None and value != "" and value != []
    ]
    return "过滤条件：" + ("；".join(visible_items) if visible_items else "无")


def format_ranked_hits(
    hits: list[tuple[str, float]],
    evidence_loader,
    *,
    limit: int = 3,
) -> str:
    """格式化召回命中的 Top evidence 标题和分数。"""
    if not hits:
        return "未命中候选 evidence"
    lines: list[str] = []
    for index, (chunk_id, score) in enumerate(hits[:limit], start=1):
        try:
            evidence = evidence_loader(chunk_id)
            lines.append(f"{index}. {evidence.title} / {evidence.sectionName} / 分数 {score:.4f}")
        except Exception:
            lines.append(f"{index}. {chunk_id} / 分数 {score:.4f}")
    if len(hits) > limit:
        lines.append(f"另有 {len(hits) - limit} 条候选")
    return "；".join(lines)


def format_evidence_titles(evidences: list[Evidence], *, limit: int = 5) -> str:
    """格式化候选 evidence，用于融合、重排和回答阶段详情。"""
    if not evidences:
        return "无候选 evidence"
    lines = [
        f"{index}. {item.title} / {item.sectionName} / 分数 {item.score:.4f}"
        for index, item in enumerate(evidences[:limit], start=1)
    ]
    if len(evidences) > limit:
        lines.append(f"另有 {len(evidences) - limit} 条候选")
    return "；".join(lines)


def fuse_ranked_runs(
    runs: list[RankedRetrievalRun],
    config: FusionConfig | None = None,
) -> FusionResult:
    """融合带通道信息的召回列表，并保留原始 score/rank 贡献。"""
    resolved_config = config or FusionConfig.from_env()
    fused_scores: dict[str, float] = defaultdict(float)
    best_ranks: dict[str, int] = {}
    contributions: dict[str, list[dict[str, Any]]] = defaultdict(list)
    input_runs: list[dict[str, Any]] = []

    for run in runs:
        raw_scores = [finite_score(score) for _chunk_id, score in run.hits]
        normalized_scores = normalize_run_scores(raw_scores)
        run_weight = resolved_config.run_weight(run)
        input_runs.append(
            {
                "queryIndex": run.query_index,
                "queryKind": run.query_kind,
                "retrievalSource": run.retrieval_source,
                "hitCount": len(run.hits),
                "runWeight": round(run_weight, 6),
                "rawScoreMin": round(min(raw_scores), 6) if raw_scores else 0.0,
                "rawScoreMax": round(max(raw_scores), 6) if raw_scores else 0.0,
            }
        )
        for rank, ((chunk_id, raw_score), normalized_score) in enumerate(
            zip(run.hits, normalized_scores),
            start=1,
        ):
            rank_contribution = 1.0 / (resolved_config.rrf_k + rank)
            if resolved_config.strategy == "weighted_rrf":
                contribution = run_weight * rank_contribution * (1.0 + resolved_config.score_blend * normalized_score)
            else:
                contribution = rank_contribution
            contributions[chunk_id].append(
                {
                    "queryIndex": run.query_index,
                    "queryKind": run.query_kind,
                    "retrievalSource": run.retrieval_source,
                    "rank": rank,
                    "rawScore": round(finite_score(raw_score), 6),
                    "normalizedScore": round(normalized_score, 6),
                    "runWeight": round(run_weight, 6),
                    "contribution": round(contribution, 6),
                }
            )
            if contribution <= 0:
                continue
            fused_scores[chunk_id] += contribution
            best_ranks[chunk_id] = min(best_ranks.get(chunk_id, rank), rank)

    ranked_hits = sorted(
        ((chunk_id, score) for chunk_id, score in fused_scores.items()),
        key=lambda item: (-item[1], best_ranks.get(item[0], 10**9), item[0]),
    )
    candidate_details = [
        {
            "chunkId": chunk_id,
            "fusedScore": round(score, 6),
            "bestRank": best_ranks.get(chunk_id),
            "contributions": contributions[chunk_id],
        }
        for chunk_id, score in ranked_hits[: resolved_config.diagnostic_limit]
    ]
    return FusionResult(
        ranked_hits=[(chunk_id, round(score, 12)) for chunk_id, score in ranked_hits],
        config=resolved_config,
        input_runs=input_runs,
        candidate_details=candidate_details,
    )


def reciprocal_rank_fusion(ranked_lists: list[list[tuple[str, float]]], k: int = 60) -> list[tuple[str, float]]:
    """保留旧等权 RRF 契约，供 Agent Memory 和融合降级路径使用。"""
    safe_k = max(1, int(k or DEFAULT_FUSION_RRF_K))
    scores: dict[str, float] = defaultdict(float)
    best_ranks: dict[str, int] = {}
    for ranked in ranked_lists:
        for rank, (chunk_id, _score) in enumerate(ranked, start=1):
            scores[chunk_id] += 1.0 / (safe_k + rank)
            best_ranks[chunk_id] = min(best_ranks.get(chunk_id, rank), rank)
    return sorted(
        scores.items(),
        key=lambda item: (-item[1], best_ranks.get(item[0], 10**9), item[0]),
    )


def normalize_run_scores(scores: list[float]) -> list[float]:
    """在单个召回列表内归一化原始分，避免 BM25 和向量量纲互相污染。"""
    if not scores:
        return []
    minimum = min(scores)
    maximum = max(scores)
    if maximum > minimum:
        return [(score - minimum) / (maximum - minimum) for score in scores]
    if maximum > 0:
        return [1.0 for _score in scores]
    return [0.0 for _score in scores]


def finite_score(value: Any) -> float:
    """把召回分安全转换为有限浮点数。"""
    try:
        score = float(value)
    except (TypeError, ValueError):
        return 0.0
    return score if math.isfinite(score) else 0.0


def read_bounded_float_env(
    name: str,
    default: float,
    *,
    minimum: float,
    maximum: float,
    warnings: list[str],
) -> float:
    """读取有界浮点环境变量，非法值使用默认值并保留诊断。"""
    raw_value = os.getenv(name)
    if raw_value is None or not raw_value.strip():
        return default
    try:
        value = float(raw_value)
    except ValueError:
        warnings.append(f"{name} 不是有效数字，已使用默认值 {default}")
        return default
    if not math.isfinite(value) or value < minimum or value > maximum:
        warnings.append(f"{name} 超出范围 {minimum}-{maximum}，已使用默认值 {default}")
        return default
    return value


def read_bounded_int_env(
    name: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
    warnings: list[str],
) -> int:
    """读取有界整数环境变量，非法值使用默认值并保留诊断。"""
    raw_value = os.getenv(name)
    if raw_value is None or not raw_value.strip():
        return default
    try:
        value = int(raw_value)
    except ValueError:
        warnings.append(f"{name} 不是有效整数，已使用默认值 {default}")
        return default
    if value < minimum or value > maximum:
        warnings.append(f"{name} 超出范围 {minimum}-{maximum}，已使用默认值 {default}")
        return default
    return value


def chunk_percent(index: int, total: int, start: int, end: int) -> int:
    if total <= 0:
        return start
    return min(end, start + round(index * (end - start) / total))


def build_answer(question: str, evidences: list[Evidence]) -> str:
    if not evidences:
        return "当前知识库没有检索到足够相关的证据，请先上传或索引学习资料。"
    top = evidences[:3]
    evidence_text = "；".join(f"{item.title} / {item.sectionName}" for item in top)
    video_evidences = [
        item
        for item in top
        if item.startTime
    ]
    video_text = ""
    if video_evidences:
        locations = "；".join(
            f"{item.title} {item.startTime}-{item.endTime}" if item.endTime else f"{item.title} {item.startTime}"
            for item in video_evidences
        )
        video_text = f"视频证据：{locations}，可在证据卡片点击“从这里播放”定位。"
    return (
        f"针对“{question}”，已从个人学习证据库检索到 {len(evidences)} 条相关证据。"
        f"{video_text}"
        f"优先参考：{evidence_text}。建议基于这些资料整理回答，并在正式输出中保留证据引用。"
    )


def create_rag_store():
    database_url = os.getenv("RAG_DATABASE_URL") or os.getenv("DATABASE_URL")
    backend = os.getenv("RAG_STORE_BACKEND")
    if backend is None:
        backend = "pgvector" if database_url else "memory"

    backend = backend.lower()
    if backend == "memory":
        return InMemoryRagStore()
    if backend in {"pgvector", "postgres", "postgresql"}:
        if not database_url:
            raise RuntimeError("RAG_STORE_BACKEND=pgvector 时必须配置 RAG_DATABASE_URL 或 DATABASE_URL")
        from rag.indexes.pgvector_store import PgVectorRagStore

        return PgVectorRagStore(database_url=database_url)
    raise RuntimeError(f"不支持的 RAG_STORE_BACKEND: {backend}")
