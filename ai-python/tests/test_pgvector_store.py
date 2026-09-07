import pytest

from app.schemas.rag import DocumentBlock
from rag.indexes.pgvector_store import PgVectorRagStore, bounded_postgres_text, normalize_table_prefix, quote_identifier
from rag.loaders.parse_quality import QualitySignals, evaluate_parse_quality
from rag.core.models import Chunk


class FakeChunker:
    def __init__(self, chunks):
        self.chunks = chunks

    def split_blocks(self, blocks, *, document_id, metadata):
        return self.chunks


class FakeCursor:
    def __init__(self, committed_count=None, rows=None):
        self.executed = []
        self.chunk_inserts = 0
        self.committed_count = committed_count
        self.rows = rows or []

    def execute(self, sql, params=None):
        sql_text = str(sql)
        self.executed.append((sql_text, params))
        if "INSERT INTO " in sql_text and "rag_chunk" in sql_text:
            self.chunk_inserts += 1

    def fetchone(self):
        return {"chunk_count": self.committed_count if self.committed_count is not None else self.chunk_inserts}

    def fetchall(self):
        return self.rows


class FakeContext:
    def __init__(self, value, on_enter=None):
        self.value = value
        self.on_enter = on_enter

    def __enter__(self):
        if self.on_enter:
            self.on_enter()
        return self.value

    def __exit__(self, exc_type, exc, traceback):
        return False


class FakeConnection:
    def __init__(self, cursor):
        self.cursor_obj = cursor
        self.transaction_opened = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def transaction(self):
        return FakeContext(self, lambda: setattr(self, "transaction_opened", True))

    def cursor(self):
        return FakeContext(self.cursor_obj)


def test_pgvector_index_blocks_rejects_empty_chunks(monkeypatch):
    store = PgVectorRagStore("postgresql://unused", ensure_schema=False)
    store.chunker = FakeChunker([])
    cleaned = []
    monkeypatch.setattr(store, "_delete_orphan_document_index", lambda document_id: cleaned.append(document_id))

    with pytest.raises(RuntimeError, match="递归切块结果为空"):
        store.index_blocks(
            document_id="doc-empty",
            title="空切块资料",
            document_type="markdown",
            source="unit-test",
            user_id="unit-user",
            visibility_scope="private",
            language="zh-CN",
            parser="unit-parser",
            blocks=[sample_block("doc-empty")],
            parse_quality=evaluate_parse_quality(QualitySignals(native_text_chars=8)),
            status="READY",
        )

    assert cleaned == ["doc-empty"]


def test_pgvector_list_evidences_full_text_returns_complete_chunk(monkeypatch):
    """学习知识点原文读取不能沿用回答 evidence 的 220 字符摘要。"""
    content = ("完整转写  保留间距\n" * 120).strip()
    cursor = FakeCursor(rows=[{
        "chunk_id": "material-12-chunk-1",
        "document_id": "material-12",
        "chunk_position": 0,
        "section_name": "监督学习",
        "text": content,
        "metadata": {"startTime": "00:08:24", "endTime": "00:10:16", "evidenceChannel": "subtitle"},
        "term_counts": {},
        "token_count": 360,
        "title": "机器学习概述",
        "source": "bilibili",
        "document_type": "mp4",
    }])
    store = PgVectorRagStore("postgresql://unused", ensure_schema=False)
    monkeypatch.setattr(store, "_connect", lambda: FakeConnection(cursor))

    result = store.list_evidences("material-12", 1, full_text=True)

    assert result[0].snippet == content
    assert len(result[0].snippet) > 220


def test_pgvector_index_blocks_writes_document_and_chunks_in_transaction(monkeypatch):
    store = PgVectorRagStore("postgresql://unused", ensure_schema=False)
    chunk = Chunk(
        chunk_id="doc-ok-0",
        document_id="doc-ok",
        text="RAG 事务写入需要保证 document 和 chunk 一致。",
        metadata={"chunkPosition": 0, "sectionName": "事务"},
    )
    cursor = FakeCursor()
    connection = FakeConnection(cursor)
    store.chunker = FakeChunker([chunk])
    monkeypatch.setattr(store, "_connect", lambda: connection)
    monkeypatch.setattr(store, "_json_adapter", lambda: (lambda value: value))
    monkeypatch.setattr("rag.indexes.pgvector_store.embed_text", lambda text, dimensions=None: [0.1] * 1024)

    result = store.index_blocks(
        document_id="doc-ok",
        title="事务资料",
        document_type="markdown",
        source="unit-test",
        user_id="unit-user",
        visibility_scope="private",
        language="zh-CN",
        parser="unit-parser",
        blocks=[sample_block("doc-ok")],
        parse_quality=evaluate_parse_quality(QualitySignals(native_text_chars=24)),
        status="READY",
    )

    sql = "\n".join(item[0] for item in cursor.executed)
    assert result.chunkCount == 1
    assert connection.transaction_opened is True
    assert f"INSERT INTO {store.document_table}" in sql
    assert f"INSERT INTO {store.chunk_table}" in sql


def test_pgvector_store_uses_configured_test_table_prefix(monkeypatch):
    """确认评估可通过 Ragas_Test 表名前缀隔离 pgvector 表。"""
    monkeypatch.setenv("RAG_TABLE_PREFIX", "Ragas_Test_")

    store = PgVectorRagStore("postgresql://unused", ensure_schema=False)

    assert store.document_table_name == "Ragas_Test_rag_document"
    assert store.chunk_table_name == "Ragas_Test_rag_chunk"
    assert store.document_table == '"Ragas_Test_rag_document"'
    assert store.chunk_table == '"Ragas_Test_rag_chunk"'
    assert store.index_prefix == "idx_Ragas_Test_"
    assert normalize_table_prefix("Ragas_Test_") == "Ragas_Test_"
    assert quote_identifier("Ragas_Test_rag_document") == '"Ragas_Test_rag_document"'


def test_pgvector_store_rejects_invalid_table_prefix(monkeypatch):
    """确认动态表名前缀只允许安全的 PostgreSQL 标识符。"""
    monkeypatch.setenv("RAG_TABLE_PREFIX", "test-rag;")

    with pytest.raises(RuntimeError, match="RAG_TABLE_PREFIX"):
        PgVectorRagStore("postgresql://unused", ensure_schema=False)


def test_pgvector_search_uses_prebatched_query_vector_without_second_embedding(monkeypatch):
    """Multi-Query 已批量向量化后，单个数据库查询不得再次访问 embedding 服务。"""
    store = PgVectorRagStore("postgresql://unused", ensure_schema=False)
    cursor = FakeCursor(rows=[{"chunk_id": "chunk-1", "score": 0.82}])
    monkeypatch.setattr(store, "_connect", lambda: FakeConnection(cursor))
    monkeypatch.setattr(
        "rag.indexes.pgvector_store.embed_text",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("不应重复生成查询向量")),
    )

    hits = store._vector_search(
        "Kafka 如何保证高性能",
        {},
        limit=5,
        query_vector=[0.1, 0.2, 0.3],
    )

    assert hits == [("chunk-1", 0.82)]
    assert cursor.executed[0][1][0] == "[0.10000000,0.20000000,0.30000000]"


def test_pgvector_parser_varchar_guard_keeps_storage_compatible() -> None:
    """超长 parser 仅截断展示字段，避免数据库事务因 VARCHAR(80) 回滚。"""

    value = "video-parallel-worker-pool+" + "very-long-parser+" * 8

    assert len(bounded_postgres_text(value, 80, "parser")) == 80


def test_pgvector_index_blocks_cleans_index_when_committed_count_mismatches(monkeypatch):
    store = PgVectorRagStore("postgresql://unused", ensure_schema=False)
    chunk = Chunk(
        chunk_id="doc-mismatch-0",
        document_id="doc-mismatch",
        text="提交后还需要再次校验实际切块数。",
        metadata={"chunkPosition": 0, "sectionName": "事务"},
    )
    store.chunker = FakeChunker([chunk])
    cursor = FakeCursor()
    connection = FakeConnection(cursor)
    cleaned = []
    monkeypatch.setattr(store, "_connect", lambda: connection)
    monkeypatch.setattr(store, "_json_adapter", lambda: (lambda value: value))
    monkeypatch.setattr(store, "_count_document_chunks", lambda document_id: 0)
    monkeypatch.setattr(store, "_delete_document_index", lambda document_id: cleaned.append(document_id))
    monkeypatch.setattr("rag.indexes.pgvector_store.embed_text", lambda text, dimensions=None: [0.1] * 1024)

    with pytest.raises(RuntimeError, match="提交后计数不一致"):
        store.index_blocks(
            document_id="doc-mismatch",
            title="提交校验资料",
            document_type="markdown",
            source="unit-test",
            user_id="unit-user",
            visibility_scope="private",
            language="zh-CN",
            parser="unit-parser",
            blocks=[sample_block("doc-mismatch")],
            parse_quality=evaluate_parse_quality(QualitySignals(native_text_chars=20)),
            status="READY",
        )

    assert cleaned == ["doc-mismatch"]


def test_pgvector_promote_staged_index_is_idempotent(monkeypatch):
    """canonical 已由同一 staging/job 提升过时，重复 promote 直接成功。"""
    store = PgVectorRagStore("postgresql://unused", ensure_schema=False)

    def fake_count(document_id):
        return 3 if document_id in {"material-1", "material-1__job-job-1"} else 0

    monkeypatch.setattr(store, "_count_document_chunks", fake_count)
    monkeypatch.setattr(
        store,
        "_first_chunk_metadata",
        lambda document_id: {
            "sourceJobId": "job-1",
            "requestVersion": 2,
            "stagingDocumentId": "material-1__job-job-1",
        },
    )

    result = store.promote_staged_index(
        canonical_document_id="material-1",
        staging_document_id="material-1__job-job-1",
        job_id="job-1",
        request_version=2,
        expected_chunk_count=3,
    )

    assert result["alreadyPromoted"] is True
    assert result["canonicalChunkCount"] == 3


def test_pgvector_promote_rejects_lower_request_version(monkeypatch):
    """canonical 已是更高 requestVersion 时，旧 promote 不得覆盖。"""
    store = PgVectorRagStore("postgresql://unused", ensure_schema=False)

    def fake_count(document_id):
        return 2 if document_id in {"material-1", "material-1__job-job-old"} else 0

    monkeypatch.setattr(store, "_count_document_chunks", fake_count)
    monkeypatch.setattr(
        store,
        "_first_chunk_metadata",
        lambda document_id: {
            "sourceJobId": "job-new",
            "requestVersion": 3,
            "stagingDocumentId": "material-1__job-job-new",
        },
    )

    with pytest.raises(RuntimeError, match="旧版本 staging"):
        store.promote_staged_index(
            canonical_document_id="material-1",
            staging_document_id="material-1__job-job-old",
            job_id="job-old",
            request_version=2,
            expected_chunk_count=2,
        )


def test_pgvector_promote_adapts_section_summaries_to_jsonb(monkeypatch):
    """staging 读出的 JSONB 字典必须适配后才能重新写入 canonical。"""
    store = PgVectorRagStore("postgresql://unused", ensure_schema=False)

    class PromoteCursor(FakeCursor):
        def fetchone(self):
            return {
                "title": "提升资料",
                "document_type": "markdown",
                "source": "unit-test",
                "user_id": "unit-user",
                "language": "zh-CN",
                "parser": "unit-parser",
                "document_summary": "摘要",
                "section_summaries": {"全文": "章节摘要"},
            }

    cursor = PromoteCursor(
        rows=[
            {
                "chunk_id": "material-1__job-job-1-0",
                "chunk_position": 0,
                "section_name": "全文",
                "text": "用于验证 JSONB 适配的切块。",
                "metadata": {"chunkPosition": 0},
                "term_counts": {"验证": 1},
                "token_count": 5,
                "embedding": "[0.1,0.2]",
            }
        ]
    )
    connection = FakeConnection(cursor)
    counts = iter([1, 0, 1])
    monkeypatch.setattr(store, "_connect", lambda: connection)
    monkeypatch.setattr(store, "_count_document_chunks", lambda _document_id: next(counts))
    monkeypatch.setattr(store, "_first_chunk_metadata", lambda _document_id: {})
    monkeypatch.setattr(store, "_json_adapter", lambda: (lambda value: {"adapted": value}))

    result = store.promote_staged_index(
        canonical_document_id="material-1",
        staging_document_id="material-1__job-job-1",
        job_id="job-1",
        request_version=1,
        expected_chunk_count=1,
    )

    document_insert = next(params for sql, params in cursor.executed if "INSERT INTO" in sql and "rag_document" in sql)
    assert document_insert[8] == {"adapted": {"全文": "章节摘要"}}
    assert result == {"alreadyPromoted": False, "canonicalChunkCount": 1, "stagingChunkCount": 1}


def test_pgvector_cleanup_staging_indexes_uses_retention_windows(monkeypatch):
    """过期 staging 清理只处理 job staging 文档，并区分成功和失败保留期。"""
    store = PgVectorRagStore("postgresql://unused", ensure_schema=False)
    cursor = FakeCursor(
        rows=[
            {"document_id": "material-1__job-job-1", "visibility_scope": "staging_promoted"},
            {"document_id": "material-2__job-job-2", "visibility_scope": "staging"},
        ]
    )
    connection = FakeConnection(cursor)
    deleted = []
    monkeypatch.setattr(store, "_connect", lambda: connection)
    monkeypatch.setattr(store, "_delete_document_index_with_cursor", lambda cursor, document_id: deleted.append(document_id))

    result = store.cleanup_staging_indexes(promoted_retention_hours=24, failed_retention_hours=168)

    select_sql, params = cursor.executed[0]
    assert "visibility_scope = 'staging_promoted'" in select_sql
    assert "visibility_scope = 'staging'" in select_sql
    assert params == ("%__job-%", 24, 168)
    assert deleted == ["material-1__job-job-1", "material-2__job-job-2"]
    assert result == {"promotedDeleted": 1, "failedDeleted": 1, "totalDeleted": 2}


def sample_block(document_id):
    return DocumentBlock(
        documentId=document_id,
        blockId=f"{document_id}-block",
        fileType="markdown",
        blockType="text",
        sectionTitle="事务",
        contentText="RAG 入库事务测试",
        parseEngine="unit-parser",
        sourceTitle="事务资料",
    )
