"""混合索引专项测试：不访问真实模型、数据库或Milvus服务。"""

import copy
import hashlib
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.documents import Document
from pydantic import SecretStr

from app.errors import AppError
from app.knowledge.settings import index_config
from app.knowledge.vectors import (
    FROZEN,
    HYBRID_PROFILE,
    SPARSE_INDEX,
    KnowledgeVectors,
    StoredVectors,
    check_bm25_schema,
    checked_text,
    index_fields,
    load_sdk,
    normalized_vector,
)


def record():
    """参数: 无。返回: 带固定原文摘要与确认向量的一条隔离记录。"""
    text = "回执不明时先核对原退款申请，不得直接再发起一笔退款。"
    vector, digest = normalized_vector([1.0] + [0.0] * 1535)
    return {
        "chunk_id": "a" * 64,
        "build_id": str(uuid4()),
        "tenant_id": 1,
        "document_version_id": 6,
        "model_id": 2,
        "purpose": "SERVICE_EXPLANATION",
        "audience": "SERVICE_DESK",
        "text_hash": hashlib.sha256(text.encode()).hexdigest(),
        "text": text,
        "embedding": vector,
        "vector_hash": digest,
    }


def scope_for(row):
    """参数: 固定记录。返回: 仅允许该构建的Java许可替身。"""
    return {
        "tenantId": "1",
        "modelId": "2",
        "manifest": [
            {
                "buildId": row["build_id"],
                "versionId": "6",
                "purpose": "SERVICE_EXPLANATION",
                "indexProfile": HYBRID_PROFILE,
            }
        ],
    }


@pytest.fixture
def catalog_database():
    """参数: 无。返回: 一份真实格式的许可、构建与片段目录，以及仅替换数据库网络的连接。"""
    document = {
        "buildId": str(uuid4()),
        "documentId": "11",
        "versionId": "12",
        "ownerCompanyId": "4",
        "purpose": "SERVICE_EXPLANATION",
        "audience": "SERVICE_DESK",
        "indexProfile": HYBRID_PROFILE,
        "normalizedHash": "a" * 64,
        "chunkManifestHash": "b" * 64,
        "chunkCount": 1,
    }
    scope = {"tenantId": "1", "modelId": "2", "manifest": [document]}
    build = {
        "source": {**document, "modelId": "2", "indexConfig": index_config(HYBRID_PROFILE)},
        "status": "READY",
        "repair_pending": False,
        "normalized_hash": document["normalizedHash"],
        "manifest_hash": document["chunkManifestHash"],
        "chunk_count": 1,
    }
    database = SimpleNamespace(
        scope=scope,
        build=build,
        chunks=[{"chunk_id": "c" * 64, "chunk_no": 1, "text_hash": "d" * 64}],
        calls=[],
    )

    class Connection:
        """只替换connect/execute返回，业务检查仍完整执行read_catalog的真实代码。"""

        def connect(self):
            """参数: 无。返回: 本次隔离连接，不访问真实数据库。"""
            return self

        def __enter__(self):
            """参数: 无。返回: SQL执行连接，模拟with事务入口。"""
            return self

        def __exit__(self, error_type, error, traceback):
            """参数: with收到的异常。返回: False，业务失败继续向外抛出。"""
            return False

        def execute(self, query, values):
            """参数: 真实SQL与参数。返回: 准备好的数据行，核验租户和构建范围始终被绑定。"""
            database.calls.append(query)
            assert "text_ciphertext" not in query
            if "FROM knowledge_build" in query:
                assert "tenant_id=%s" in query and "build_id=%s" in query
                assert values == (document["buildId"], scope["tenantId"])
                return SimpleNamespace(fetchone=lambda: database.build)
            assert "FROM knowledge_chunk" in query and "WHERE build_id=%s" in query
            assert values == (document["buildId"],)
            return SimpleNamespace(fetchall=lambda: database.chunks)

    database.store = Connection()
    return database


async def test_catalog_reads_only_authorized_ready_build_metadata(catalog_database):
    """参数: 隔离数据库。返回: 无；正常构建返回片段目录，SQL绑定租户/构建且不读正文。"""
    from app.knowledge.search_store import read_catalog

    database = catalog_database
    result = await read_catalog(database.store, database.scope)
    build_id = database.scope["manifest"][0]["buildId"]
    assert result == {build_id: database.chunks}
    assert len(database.calls) == 2


@pytest.mark.parametrize(
    "change, expected_code",
    [
        ("not_ready", "KNOWLEDGE_INDEX_UNAVAILABLE"),
        ("repair_pending", "KNOWLEDGE_INDEX_UNAVAILABLE"),
        ("wrong_version", "KNOWLEDGE_MANIFEST_MISMATCH"),
        ("wrong_model", "KNOWLEDGE_MANIFEST_MISMATCH"),
        ("wrong_normalized_hash", "KNOWLEDGE_MANIFEST_MISMATCH"),
        ("wrong_index_config", "INDEX_PROFILE_MISMATCH"),
        ("wrong_published_count", "KNOWLEDGE_MANIFEST_MISMATCH"),
        ("missing_catalog_chunk", "KNOWLEDGE_MANIFEST_MISMATCH"),
    ],
)
async def test_catalog_rejects_unready_or_mismatched_build(catalog_database, change, expected_code):
    """参数: 构建状态、版本或目录异常。返回: 无；精简复算后仍不能读取错误版本或不完整目录。"""
    from app.knowledge.search_store import read_catalog

    database = catalog_database
    if change == "not_ready":
        database.build["status"] = "BUILDING"
    elif change == "repair_pending":
        database.build["repair_pending"] = True
    elif change == "wrong_version":
        database.build["source"]["versionId"] = "13"
    elif change == "wrong_model":
        database.build["source"]["modelId"] = "3"
    elif change == "wrong_normalized_hash":
        database.build["normalized_hash"] = "f" * 64
    elif change == "wrong_index_config":
        database.build["source"]["indexConfig"]["dimension"] = 768
    elif change == "wrong_published_count":
        database.build["chunk_count"] = 2
    else:
        database.chunks = []
    with pytest.raises(AppError) as error:
        await read_catalog(database.store, database.scope)
    assert error.value.code == expected_code
    # 只有目录自身缺片需要执行第二条SQL，其余情况在构建检查阶段就停止。
    assert len(database.calls) == (2 if change == "missing_catalog_chunk" else 1)


def vector_io():
    """参数: 无。返回: 尚未连接服务的索引对象。"""
    return KnowledgeVectors(
        SimpleNamespace(milvus_uri="http://127.0.0.1:19530", milvus_token=SecretStr("")), None
    )


def test_new_profile_is_separate_and_old_profiles_do_not_change():
    """参数: 无。返回: 双路配置单独冻结，历史配置不因升级增加字段或更换集合。"""
    old = index_config("KB_BAILIAN_V1")
    hybrid = index_config(HYBRID_PROFILE)
    assert "retrieval" not in old and "analyzer" not in old
    assert old["collection"] == "qh_knowledge_bailian_v4_1536_v1"
    assert hybrid["collection"] == "qh_knowledge_bailian_v4_1536_hybrid_v2"
    assert hybrid["analyzer"] == {"tokenizer": "jieba"}
    assert hybrid["rrfK"] == 60 and hybrid["bm25K1"] == 1.2
    for key, value in old.items():
        if key != "collection":
            assert hybrid[key] == value
    hybrid["analyzer"]["tokenizer"] = "changed"
    assert index_config(HYBRID_PROFILE)["analyzer"] == {"tokenizer": "jieba"}


def test_frozen_vectors_follow_positions_even_when_text_repeats():
    """参数: 无。返回: 重复原句也分别对应已确认向量，不按文字字典键覆盖。"""
    first, second = [1.0], [2.0]
    token = FROZEN.set((["重复原句", "重复原句"], [first, second]))
    try:
        adapter = StoredVectors()
        assert adapter.embed_documents(["重复原句", "重复原句"]) == [first, second]
        with pytest.raises(AppError, match="顺序不同"):
            adapter.embed_documents(["重复原句"])
    finally:
        FROZEN.reset(token)


def test_body_must_match_the_recorded_hash():
    """参数: 无。返回: 拼上标题或替换正文不能继续使用原摘要写索引。"""
    row = record()
    assert checked_text(row) == row["text"]
    with pytest.raises(AppError):
        checked_text({**row, "text": "标题\n" + row["text"]})


def test_bm25_requires_real_function_analyzer_and_index():
    """参数: 无。返回: 只有sparse字段不够，分词器、BM25函数和参数均必须匹配。"""
    _, types, _, _ = load_sdk()
    from pymilvus import FunctionType

    assert set(index_fields(types, HYBRID_PROFILE)) - set(index_fields(types)) == {"text", "sparse"}
    schema = {
        "fields": [
            {
                "name": "text",
                "params": {"enable_analyzer": True, "analyzer_params": {"tokenizer": "jieba"}},
            }
        ],
        "functions": [
            {
                "name": "bm25_text",
                "type": FunctionType.BM25,
                "input_field_names": ["text"],
                "output_field_names": ["sparse"],
                "params": {},
            }
        ],
    }
    index = {
        "field_name": "sparse",
        "index_type": "SPARSE_INVERTED_INDEX",
        "metric_type": "BM25",
        "params": {"inverted_index_algo": "DAAT_MAXSCORE", "bm25_k1": "1.20000", "bm25_b": "0.75"},
    }

    class Client:
        """实际配置的隔离替身。"""

        def describe_index(self, collection, name, **kwargs):
            """参数: 集合和索引名。返回: 可被测试修改的实际索引配置。"""
            assert name == SPARSE_INDEX
            return index

    check_bm25_schema(Client(), "test", schema, index_config(HYBRID_PROFILE))
    invalid = copy.deepcopy(schema)
    invalid["fields"][0]["params"]["analyzer_params"] = {"tokenizer": "standard"}
    with pytest.raises(ValueError):
        check_bm25_schema(Client(), "test", invalid, index_config(HYBRID_PROFILE))
    invalid = copy.deepcopy(schema)
    invalid["functions"] = []
    with pytest.raises(ValueError):
        check_bm25_schema(Client(), "test", invalid, index_config(HYBRID_PROFILE))
    index["params"]["bm25_b"] = "0.1"
    with pytest.raises(ValueError):
        check_bm25_schema(Client(), "test", schema, index_config(HYBRID_PROFILE))


async def test_hybrid_write_uses_raw_text_and_paid_vectors(monkeypatch):
    """参数: 隔离替身。返回: 框架获得原文和已确认向量，重试使用相同主键。"""
    row = record()
    io = vector_io()
    calls = []

    class Client:
        """首次不存在，后续已经保存相同内容。"""

        rows = []

        def get(self, *args, **kwargs):
            """参数: 固定主键。返回: 已有数据。"""
            return self.rows

    class Store:
        """执行与LangChain相同的适配调用，不请求外部模型。"""

        def upsert(self, ids, documents, **kwargs):
            """参数: 固定编号和原文。返回: 无，记录实际写入输入。"""
            texts = [item.page_content for item in documents]
            vectors = StoredVectors().embed_documents(texts)
            assert texts == [row["text"]] and vectors == [row["embedding"]]
            calls.append(ids)

    client = Client()
    monkeypatch.setattr(io, "_checked_client", lambda profile: client)
    monkeypatch.setattr(io, "_store", lambda profile, route: Store())
    await io.upsert(HYBRID_PROFILE, [row])
    client.rows = [row]
    await io.upsert(HYBRID_PROFILE, [row])
    assert calls == [[row["chunk_id"]], [row["chunk_id"]]]
    client.rows = [{**row, "tenant_id": 2}]
    with pytest.raises(AppError) as error:
        await io.upsert(HYBRID_PROFILE, [row])
    assert error.value.code == "KNOWLEDGE_INDEX_ID_CONFLICT"
    assert len(calls) == 2


async def test_two_routes_use_identical_scope_and_return_candidates(monkeypatch):
    """参数: 两路替身。返回: 向量与BM25使用同一过滤白名单，BM25收到文本不是向量。"""
    row = record()
    io = vector_io()
    options = []
    metadata = {
        key: value for key, value in row.items() if key not in {"text", "embedding", "vector_hash"}
    }

    class Store:
        """两路候选保持相同身份，分数允许不同。"""

        def similarity_search_with_score_by_vector(self, vector, **kwargs):
            """参数: 确认向量和过滤。返回: 向量候选。"""
            assert vector == row["embedding"]
            options.append(kwargs)
            return [(Document(page_content=row["text"], metadata=metadata), 0.8)]

        def similarity_search_with_score(self, query, **kwargs):
            """参数: 检索词和过滤。返回: BM25候选。"""
            assert query == "回执不明"
            options.append(kwargs)
            return [(Document(page_content=row["text"], metadata=metadata), 2.5)]

    monkeypatch.setattr(io, "_checked_client", lambda profile: None)
    monkeypatch.setattr(io, "_store", lambda profile, route="dense": Store())
    scope = scope_for(row)
    dense = await io.search(HYBRID_PROFILE, row["embedding"], scope)
    keyword = await io.search_bm25(HYBRID_PROFILE, "回执不明", scope)
    assert dense[0]["chunk_id"] == keyword[0]["chunk_id"]
    assert dense[0]["score"] == 0.8 and keyword[0]["score"] == 2.5
    assert options[0]["filter_params"] == options[1]["filter_params"]
    assert options[0]["expr"] == options[1]["expr"]
    assert options[1]["param"]["metric_type"] == "BM25"
    assert options[0]["k"] == options[1]["k"] == 12
    assert options[0]["filter_params"] == {
        "tenant": 1,
        "model": 2,
        "builds": [row["build_id"]],
        "purposes": ["SERVICE_EXPLANATION"],
        "audience": "SERVICE_DESK",
    }
    # 过滤值作为独立参数传递，租户/构建不从检索词中提取或直接插入表达式。
    # 两路即使同时漏掉某项过滤也必须测试失败，不能只比较两个表达式相等。
    for required_condition in (
        "tenant_id == {tenant}",
        "model_id == {model}",
        "build_id in {builds}",
        "purpose in {purposes}",
        "audience == {audience}",
    ):
        assert required_condition in options[0]["expr"]
    assert row["build_id"] not in options[0]["expr"]
    assert "回执不明" not in options[1]["expr"]
    scope["manifest"].append({**scope["manifest"][0], "indexProfile": "KB_BAILIAN_V1"})
    with pytest.raises(AppError, match="尚未全部"):
        await io.search_bm25(HYBRID_PROFILE, "回执不明", scope)


async def test_bm25_empty_and_failure_are_different(monkeypatch):
    """参数: 空候选和故障替身。返回: 空候选正常返回，网络故障不伪装成无资料。"""
    io = vector_io()
    fail = False

    def search(query, **kwargs):
        """参数: 查询文本。返回: 空列表，或模拟连接中断。"""
        if fail:
            raise OSError("unavailable")
        return []

    monkeypatch.setattr(io, "_checked_client", lambda profile: None)
    monkeypatch.setattr(
        io, "_store", lambda *args: SimpleNamespace(similarity_search_with_score=search)
    )
    scope = scope_for(record())
    assert await io.search_bm25(HYBRID_PROFILE, "回执不明", scope) == []
    fail = True
    with pytest.raises(AppError) as error:
        await io.search_bm25(HYBRID_PROFILE, "回执不明", scope)
    assert error.value.code == "KNOWLEDGE_INDEX_UNAVAILABLE"


async def test_hybrid_verify_checks_text_and_whole_manifest(monkeypatch):
    """参数: 不完整索引替身。返回: 正文错误、多出片段均不能保存READY。"""
    row = record()
    io = vector_io()

    class Client:
        """强一致回读的隔离替身。"""

        stored = row
        extras = []

        def get(self, *args, **kwargs):
            """参数: 固定编号。返回: 可被测试替换的正文。"""
            assert "text" in kwargs["output_fields"]
            return [self.stored]

        def query(self, *args, **kwargs):
            """参数: 构建范围。返回: 该构建的完整编号列表。"""
            assert kwargs["filter_params"]["build"] == row["build_id"]
            return [{"chunk_id": row["chunk_id"]}, *self.extras]

    client = Client()
    monkeypatch.setattr(io, "_checked_client", lambda profile: client)
    await io.verify(HYBRID_PROFILE, [row])
    client.stored = {**row, "text": "错误正文"}
    with pytest.raises(AppError):
        await io.verify(HYBRID_PROFILE, [row])
    client.stored = row
    client.extras = [{"chunk_id": "b" * 64}]
    with pytest.raises(AppError):
        await io.verify(HYBRID_PROFILE, [row])


async def test_search_catalog_verifies_actual_text_without_decrypting_pg_body(monkeypatch):
    """参数: 只含摘要的检索目录。返回: 正常索引通过，原文或摘要被替换均拒绝。"""
    row = record()
    # 与search.verify_indexes相同：检索前只有目录信息，没有PG正文和完整向量。
    catalog = {key: value for key, value in row.items() if key not in {"text", "embedding"}}
    io = vector_io()

    class Client:
        """提供可以被测试篡改的实际Milvus回读记录。"""

        stored = row

        def get(self, *args, **kwargs):
            """参数: 目录编号。返回: 真实正文和实际向量。"""
            return [self.stored]

        def query(self, *args, **kwargs):
            """参数: 固定构建范围。返回: 完整编号清单。"""
            return [{"chunk_id": row["chunk_id"]}]

    client = Client()
    monkeypatch.setattr(io, "_checked_client", lambda profile: client)
    await io.verify(HYBRID_PROFILE, [catalog])
    # 即使目录没有原文，也不能跳过Milvus实际原文的摘要核验。
    client.stored = {**row, "text": "替换后的内容"}
    with pytest.raises(AppError) as error:
        await io.verify(HYBRID_PROFILE, [catalog])
    assert error.value.code == "KNOWLEDGE_INDEX_INCOMPLETE"
    # 连Milvus摘要一起替换，也必须被PostgreSQL原目录的摘要挡住。
    client.stored["text_hash"] = hashlib.sha256(client.stored["text"].encode()).hexdigest()
    with pytest.raises(AppError):
        await io.verify(HYBRID_PROFILE, [catalog])


@pytest.mark.parametrize("route", ["dense", "keyword"])
async def test_empty_permission_never_queries_milvus(monkeypatch, route):
    """参数: 两路检索及外部调用哨兵。返回: 没有获准资料时不连接、不搜索全库。"""
    row = record()
    io = vector_io()
    scope = scope_for(row)
    scope["manifest"] = []

    async def forbidden_connection(profile):
        """参数: 索引配置。返回: 不应到达；无许可时任何外部索引查询都算失败。"""
        pytest.fail("空许可不应检查集合或执行检索")

    monkeypatch.setattr(io, "check_collection_ready", forbidden_connection)
    if route == "dense":
        hits = await io.search(HYBRID_PROFILE, row["embedding"], scope)
    else:
        hits = await io.search_bm25(HYBRID_PROFILE, "寄修材料", scope)
    assert hits == []


@pytest.mark.parametrize("route", ["dense", "keyword"])
@pytest.mark.parametrize(
    ("field", "wrong_value"),
    [
        ("tenant_id", 99),
        ("model_id", 99),
        ("build_id", "11111111-1111-4111-8111-111111111111"),
        ("document_version_id", 99),
        ("purpose", "MATERIAL_GUIDE"),
        ("audience", "REPAIR_ENGINEER"),
    ],
)
async def test_both_routes_reject_out_of_scope_hits(monkeypatch, route, field, wrong_value):
    """参数: 被替换归属的命中项。返回: 即使 Milvus 返回高分，任一归属不匹配也不能交给 Agent。"""
    row = record()
    io = vector_io()
    metadata = {
        key: value for key, value in row.items() if key not in {"text", "embedding", "vector_hash"}
    }
    metadata[field] = wrong_value

    def return_wrong_hit(query, **kwargs):
        """参数: 向量或检索词。返回: 伪造越界命中，验证应用在过滤之外仍复核返回身份。"""
        return [(Document(page_content=row["text"], metadata=metadata), 0.99)]

    fake_store = SimpleNamespace(
        similarity_search_with_score_by_vector=return_wrong_hit,
        similarity_search_with_score=return_wrong_hit,
    )
    monkeypatch.setattr(io, "_checked_client", lambda profile: None)
    monkeypatch.setattr(io, "_store", lambda *args: fake_store)
    with pytest.raises(AppError) as error:
        if route == "dense":
            await io.search(HYBRID_PROFILE, row["embedding"], scope_for(row))
        else:
            await io.search_bm25(HYBRID_PROFILE, "寄修材料", scope_for(row))
    assert error.value.code == "KNOWLEDGE_SEARCH_INVALID"
