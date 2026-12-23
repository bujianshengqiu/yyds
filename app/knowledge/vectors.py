"""知识索引的直接操作：确认向量、写入正文与双索引、分别返回向量和BM25候选。

从upsert看写入，从search_vector和search_keywords看两路查询。这里不生成答案、不做RRF；
候选回到调查检索主方法后再融合，便于看到每一路实际找到了哪些片段。
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import os
import re
import struct
from contextvars import ContextVar
from threading import RLock
from time import monotonic
from typing import TYPE_CHECKING
from uuid import UUID

import httpx
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings

from app.errors import AppError
from app.knowledge.settings import KnowledgeSettings, index_config, strict_json

# 这里的 SDK 类型只帮助 IDE 跳转。运行时仍由 load_sdk 按原顺序加载，避免提前读取 .env。
if TYPE_CHECKING:
    from pymilvus import MilvusClient

    from app.knowledge.milvus_store import VerifiedCollection

METADATA = (
    "chunk_id",
    "tenant_id",
    "document_version_id",
    "model_id",
    "build_id",
    "purpose",
    "audience",
    "text_hash",
)
INDEX = "qh_embedding_hnsw_v1"
SPARSE_INDEX = "qh_bm25_sparse_v2"
HYBRID_PROFILE = "KB_BAILIAN_HYBRID_V2"
FROZEN = ContextVar("knowledge_paid_vectors")
SDK_LOCK = RLock()


def normalized_vector(values) -> tuple[list[float], str]:
    """参数: 一条付费向量或 Milvus 读回的向量。返回: float32 值与小端字节的 SHA256。"""
    # 模型返回 JSON 小数，而 Milvus 保存 32 位浮点数。统一成实际存储精度后再比较两边的摘要。
    if not isinstance(values, (list, tuple)) or len(values) != 1536:
        raise AppError("EMBEDDING_SHAPE_INVALID", "向量维度必须为 1536", 502)
    try:
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in values):
            raise ValueError
        raw = struct.pack("<1536f", *values)
        restored = list(struct.unpack("<1536f", raw))
        if not any(restored) or not all(math.isfinite(v) for v in restored):
            raise ValueError
    except (ValueError, TypeError, OverflowError, struct.error):
        raise AppError("EMBEDDING_VALUE_INVALID", "向量包含无效数值或全为零", 502) from None
    return restored, hashlib.sha256(raw).hexdigest()


class EmbeddingError(AppError):
    """保存提供方已知的计量情况。连接断开后仍要保留预留费用，不能根据本机没有向量就认定免费。"""

    def __init__(
        self, code, message, status=503, *, unknown=False, input_tokens=None, provider_id=None
    ):
        """参数: 稳定错误、HTTP 状态、用量是否待确认、确认的 token 数和提供方回执号。返回: 无。"""
        super().__init__(code, message, status)
        self.unknown, self.input_tokens, self.provider_id = unknown, input_tokens, provider_id


class StoredVectors(Embeddings):
    """让LangChain写入时使用已保存向量，不再次调用付费Embedding接口。"""

    def embed_documents(self, texts):
        """参数: LangChain准备写入的一批文字。返回: 与这批文字逐项对应的确认向量。

        FROZEN由下面的upsert赋值，保存本次文字列表和同顺序向量；ContextVar隔离并发任务。
        相同原句可能出现在两个位置，不能用文字作为字典键覆盖其中一条，因此按完整顺序核对。
        """
        expected_texts, vectors = FROZEN.get()
        if list(texts) != expected_texts:
            raise AppError("KNOWLEDGE_VECTOR_ORDER_INVALID", "写入文字与确认向量顺序不同", 503)
        return vectors

    def embed_query(self, text):
        """参数: 查询文字。返回: 无；查询入口必须传已经计量的问题向量。"""
        raise AppError("EMBEDDING_REQUIRED", "请先取得本次问题向量", 422)


def load_sdk():
    """参数: 无。返回: 已安装的 Milvus 客户端和框架适配器，保持运行器选择的环境配置。"""
    # PyMilvus 首次导入会自动扫描 .env。这里禁止二次扫描，防止把其他目录的设置注入当前进程。
    with SDK_LOCK:
        saved = os.environ.get("PYTHON_DOTENV_DISABLED")
        os.environ["PYTHON_DOTENV_DISABLED"] = "1"
        try:
            from langchain_milvus import Milvus
            from pymilvus import DataType, MilvusClient
            from pymilvus.client.types import LoadState
        finally:
            if saved is None:
                os.environ.pop("PYTHON_DOTENV_DISABLED", None)
            else:
                os.environ["PYTHON_DOTENV_DISABLED"] = saved
    return MilvusClient, DataType, LoadState, Milvus


def index_fields(types, profile=None):
    """参数: SDK类型枚举、固定索引配置。返回: 该集合的字段、长度或维度。

    历史配置保持原结构；混合配置另外需要text正文和由Milvus计算的sparse稀疏向量。
    """
    fields = {
        "chunk_id": (types.VARCHAR, 64),
        "tenant_id": (types.INT64, None),
        "document_version_id": (types.INT64, None),
        "model_id": (types.INT64, None),
        "build_id": (types.VARCHAR, 36),
        "purpose": (types.VARCHAR, 32),
        "audience": (types.VARCHAR, 32),
        "text_hash": (types.VARCHAR, 64),
        "embedding": (types.FLOAT_VECTOR, 1536),
    }
    if profile == HYBRID_PROFILE:
        fields["text"] = (types.VARCHAR, 65535)
        fields["sparse"] = (types.SPARSE_FLOAT_VECTOR, None)
    return fields


def checked_metadata(row: dict) -> dict:
    """参数: SQL 或 Milvus 的一条记录。返回: 八个核对过的定位字段，正文另按text_hash核验。"""
    try:
        data = {key: row[key] for key in METADATA}
        for key in ("chunk_id", "text_hash"):
            if not isinstance(data[key], str) or not re.fullmatch(r"[0-9a-f]{64}", data[key]):
                raise ValueError
        for key in ("tenant_id", "document_version_id", "model_id"):
            if type(data[key]) is not int or not 0 < data[key] < 2**63:
                raise ValueError
        if str(UUID(str(data["build_id"]))) != data["build_id"] or any(
            not isinstance(data[k], str) or not re.fullmatch(r"[A-Z_]{1,32}", data[k])
            for k in ("purpose", "audience")
        ):
            raise ValueError
        return data
    except (KeyError, ValueError, TypeError):
        raise AppError("KNOWLEDGE_INDEX_SCOPE_INVALID", "索引资料归属或摘要格式无效", 503) from None


def same_build(records):
    """参数: 一个构建的片段清单。返回: 无；拒绝重复编号、混合租户或混合文件版本的写入。"""
    if not 1 <= len(records) <= 256:
        raise AppError("KNOWLEDGE_INDEX_MANIFEST_INVALID", "每次须提供一份完整文档的片段", 503)
    rows = [checked_metadata(r) for r in records]
    origins = {
        tuple(row[k] for k in METADATA if k not in ("chunk_id", "text_hash")) for row in rows
    }
    if len({row["chunk_id"] for row in rows}) != len(rows) or len(origins) != 1:
        raise AppError("KNOWLEDGE_INDEX_MANIFEST_INVALID", "片段清单重复或混入其他文件", 503)


def checked_text(record):
    """参数: 带正文和摘要的索引记录。返回: 与摘要一致、未超字段容量的原样片段文字。"""
    text = record.get("text")
    if (
        not isinstance(text, str)
        or not text.strip()
        or len(text.encode("utf-8")) > 65535
        or hashlib.sha256(text.encode("utf-8")).hexdigest() != record["text_hash"]
    ):
        raise AppError("KNOWLEDGE_TEXT_CORRUPTED", "索引正文为空、超长或与片段摘要不同", 503)
    return text


def check_bm25_schema(client, name, schema, config, timeout_seconds=5):
    """参数: SDK连接、集合、实际结构、冻结配置，以及本次检查最多等待的秒数。
    返回: 无，不匹配就拒绝使用此集合。

    describe_collection和describe_index来自PyMilvus，读取服务器配置而不修改集合。
    分词器决定哪些词能被检索，BM25函数决定text写入哪个稀疏字段，两者都属于固定输入。
    """
    from pymilvus import FunctionType

    text_field = next(field for field in schema["fields"] if field["name"] == "text")
    params = text_field.get("params", {})
    analyzer = params.get("analyzer_params")
    if isinstance(analyzer, str):
        analyzer = strict_json(analyzer.encode("utf-8"))
    if params.get("enable_analyzer") not in (True, "true") or analyzer != config["analyzer"]:
        raise ValueError("正文分析器不同")
    functions = schema.get("functions", [])
    if len(functions) != 1:
        raise ValueError("BM25函数缺失或重复")
    function = functions[0]
    if (
        function["name"] != config["bm25Function"]
        or function["type"] != FunctionType.BM25
        or list(function["input_field_names"]) != ["text"]
        or list(function["output_field_names"]) != ["sparse"]
        or function.get("params", {})
    ):
        raise ValueError("BM25函数与固定配置不同")
    index = client.describe_index(name, SPARSE_INDEX, timeout=timeout_seconds)
    if (
        index.get("field_name") != "sparse"
        or index.get("index_type") != config["sparseIndexType"]
        or index.get("metric_type") != config["sparseMetric"]
    ):
        raise ValueError("BM25索引不同")
    for key, expected in (
        ("inverted_index_algo", config["sparseAlgorithm"]),
        ("bm25_k1", config["bm25K1"]),
        ("bm25_b", config["bm25B"]),
    ):
        values = [group[key] for group in (index, index.get("params", {})) if key in group]
        if not values:
            raise ValueError("BM25索引参数缺失")
        if isinstance(expected, float):
            if any(float(value) != expected for value in values):
                raise ValueError("BM25数值参数不同")
        elif any(str(value) != str(expected) for value in values):
            raise ValueError("BM25索引参数不同")


def search_scope(profile, scope):
    """把 Java 的资料许可转换成 Milvus 的过滤条件，两路检索共用这一份规则。

    参数: profile 是固定索引配置；scope 是 Java 返回并已经核验的知识许可。
    返回: 获准构建与版本的对应表、带占位符的过滤表达式、占位符对应的真实值。
    例如 expression 中写 tenant_id == {tenant}，params 中保存 tenant=1。
    Milvus 将二者一起执行；这里不会把用户问题拼成过滤表达式，也不会将条件向量化。
    """
    # 1、从许可清单收集本次可查询的构建。一个 buildId 对应一份资料版本的一次构建。
    # 混合检索要求获准资料全部具备双索引，不能偷偷跳过尚未升级的一份资料。
    versions = {}
    purposes = set()
    for document in scope["manifest"]:
        if profile == HYBRID_PROFILE and document["indexProfile"] != profile:
            raise AppError("KNOWLEDGE_HYBRID_NOT_READY", "获准资料尚未全部完成混合索引构建", 409)
        if document["indexProfile"] == profile:
            versions[document["buildId"]] = document
            purposes.add(document["purpose"])

    # 2、先列出每个条件的值。租户、型号、buildId、用途均取自 Java 许可，不取自模型参数。
    # SERVICE_DESK 是本客服工具许可协议固定的受众；Java 清单入口已核验这个受众。
    # 不单独用“版本号=1”过滤，因为不同文档都可能有第1版；buildId 才能限定具体构建。
    params = {
        "tenant": int(scope["tenantId"]),
        "model": int(scope["modelId"]),
        "builds": list(versions),
        "purposes": sorted(purposes),
        "audience": "SERVICE_DESK",
    }

    # 3、逐项拼接过滤条件。and 表示五个条件必须同时满足，再在这个范围内比较相关性。
    # 花括号是 Milvus 的参数占位符，保留到查询时通过 filter_params 传值；不是 Python f-string。
    conditions = [
        "tenant_id == {tenant}",  # 只能查询当前租户的资料。
        "model_id == {model}",  # 只能查询本案药品适用的资料。
        "build_id in {builds}",  # 只能查询 Java 允许的已发布版本对应的构建。
        "purpose in {purposes}",  # 只能查询本次允许的用途，例如客服解释。
        "audience == {audience}",  # 只能查询客服可读资料。
    ]
    expression = " and ".join(conditions)
    # versions 为空表示没有可读资料。调用方必须直接返回空候选，不能去掉过滤后搜索全库。
    return versions, expression, params


def checked_hits(matches, profile, versions, params):
    """参数: LangChain候选、固定配置及许可范围。返回: 核对归属后按本路分数排序的候选。

    LangChain返回(Document, score)。混合集合的page_content是正文，片段号在metadata中；
    历史集合没有正文，page_content仍是chunkId。两者都不会直接作为最终引用交给模型。
    """
    result = []
    seen = set()
    for doc, score in matches:
        metadata = dict(doc.metadata)
        if profile == HYBRID_PROFILE:
            checked_text({**metadata, "text": doc.page_content})
        else:
            metadata["chunk_id"] = doc.page_content
        row = checked_metadata(metadata)
        version = versions.get(row["build_id"])
        if (
            not version
            or row["chunk_id"] in seen
            or len(seen) >= 12
            or type(score) not in (float, int)
            or not math.isfinite(score)
            or row["tenant_id"] != params["tenant"]
            or row["model_id"] != params["model"]
            or row["document_version_id"] != int(version["versionId"])
            or row["purpose"] != version["purpose"]
            or row["audience"] != params["audience"]
        ):
            raise ValueError("候选超出许可或身份不完整")
        seen.add(row["chunk_id"])
        result.append({**row, "score": float(score)})
    return sorted(result, key=lambda row: (-row["score"], row["build_id"], row["chunk_id"]))


async def search_vector(
    io: KnowledgeVectors, vector: list, scope: dict, catalog=None, *, profile=HYBRID_PROFILE
):
    """步骤4：用问题向量查找语义相近的片段。

    为什么需要: 问题与资料可能用不同措辞，向量检索用来找到意思相关的内容。
    参数: io是本项目向量连接；vector是上一步的问题向量；scope是Java核准的资料范围；
        catalog是步骤2取得的PG片段目录。profile由服务端固定，生产环境使用混合索引配置。
    返回: {hits: 候选列表, durationMs: 本次查询耗时}；候选只有身份、摘要和分数，正文稍后回查。
    """
    started = monotonic()
    # 1、用Java许可拼接五项过滤。没有获准资料就结束，不能去掉过滤条件搜索全库。
    versions, filter_expression, filter_values = search_scope(profile, scope)
    if not versions:
        return {"hits": [], "durationMs": 0}
    vector, _ = normalized_vector(vector)  # 核对1536维，并统一为Milvus存储的float32精度。
    # 将PG目录整理为“(构建编号, 片段编号) → 正文摘要”，下面按命中编号直接对照。
    expected_hashes = {}
    if catalog is not None:
        for build_id, chunks in catalog.items():
            for chunk in chunks:
                expected_hashes[(build_id, chunk["chunk_id"])] = chunk["text_hash"]

    try:
        # 2、取得已经配置好的LangChain连接。dense视图只查询embedding字段，不会再调用Embedding。
        await io.check_collection_ready(profile)
        vector_store = await asyncio.to_thread(io._store, profile)
        # 3、LangChain的真实查询：输入问题向量和过滤条件，输出[(Document, score), ...]。
        # to_thread是Python标准库方法，让同步查询在线程中执行；k=12表示本路最多取12个候选。
        matches = await asyncio.to_thread(
            vector_store.similarity_search_with_score_by_vector,
            vector,
            k=12,
            param={"metric_type": "COSINE", "params": {"ef": 64}},
            expr=filter_expression,
            filter_params=filter_values,# 过滤的参数 tenantid buildid modelid purpose audience
            consistency_level="Strong",
            timeout=io.operation_timeout_seconds,
        )
        # 4、检查命中属于许可范围，并按分数降序整理。checked_hits就在本文件，不会再次查询。
        hits = checked_hits(matches, profile, versions, filter_values)
        # 再与PG目录对照编号和正文摘要，防止索引里混入同一构建下的陌生或错误片段。
        for hit in hits:
            chunk_key = (hit["build_id"], hit["chunk_id"])
            if catalog is not None and expected_hashes.get(chunk_key) != hit["text_hash"]:
                raise AppError("KNOWLEDGE_CANDIDATE_INVALID", "向量命中不属于该版本的片段目录", 503)
        return {"hits": hits, "durationMs": round((monotonic() - started) * 1000)}
    except AppError:
        raise
    except (ValueError, TypeError, KeyError) as error:
        raise AppError("KNOWLEDGE_SEARCH_INVALID", "向量候选不属于原授权清单", 503) from error
    except Exception as error:
        # 查询故障不能当作“没有相关资料”。保留原异常供调试，由接口统一返回业务错误码。
        raise AppError("KNOWLEDGE_INDEX_UNAVAILABLE", "无法取得确认的向量检索结果", 503) from error


async def search_keywords(
    io: KnowledgeVectors, query: str, scope: dict, catalog=None, *, profile=HYBRID_PROFILE
):
    """步骤5：用问题文本做BM25关键词检索。

    为什么需要: 型号、专用词等内容可能在向量路线中排名不高，关键词路线补充这些候选。
    参数: io是本项目向量连接；query是检索词；scope与向量路线共用Java许可；
        catalog是步骤2取得的PG片段目录。profile是服务端固定的混合索引配置。
    返回: {hits: 候选列表, durationMs: 本次查询耗时}；score是BM25分数，不能与向量分数直接相加。
    """
    started = monotonic()
    # 1、确认文本非空、集合支持BM25，再使用与向量路线相同的五项过滤条件。
    if profile != HYBRID_PROFILE or not isinstance(query, str) or not query.strip():
        raise AppError("KNOWLEDGE_HYBRID_NOT_READY", "BM25需要有效检索词及混合索引配置", 409)
    versions, filter_expression, filter_values = search_scope(profile, scope)
    if not versions:
        return {"hits": [], "durationMs": 0}
    # 关键词路线同样核对PG目录，不能只凭Milvus给出的编号就交付原文。
    expected_hashes = {}
    if catalog is not None:
        for build_id, chunks in catalog.items():
            for chunk in chunks:
                expected_hashes[(build_id, chunk["chunk_id"])] = chunk["text_hash"]

    try:
        # 2、keyword视图绑定sparse字段和Milvus内置BM25函数；服务端分词，不再次请求Embedding。
        await io.check_collection_ready(profile)
        keyword_store = await asyncio.to_thread(io._store, profile, "keyword")
        # 3、LangChain的真实查询：输入问题文本，输出[(Document, score), ...]。
        # expr与filter_params共同限制可查范围，相关性排名只在该范围内计算。
        matches = await asyncio.to_thread(
            keyword_store.similarity_search_with_score,
            query, # 先进行分词 然后再进行计算
            k=12,
            param={"metric_type": "BM25", "params": {}},
            expr=filter_expression,
            filter_params=filter_values, # 相同条件的过滤
            consistency_level="Strong",
            timeout=io.operation_timeout_seconds,
        )
        # 4、检查候选身份和PG目录；查询成功但没有命中时，hits自然为空列表。
        hits = checked_hits(matches, profile, versions, filter_values)
        for hit in hits:
            chunk_key = (hit["build_id"], hit["chunk_id"])
            if catalog is not None and expected_hashes.get(chunk_key) != hit["text_hash"]:
                raise AppError(
                    "KNOWLEDGE_CANDIDATE_INVALID", "关键词命中不属于该版本的片段目录", 503
                )
        return {"hits": hits, "durationMs": round((monotonic() - started) * 1000)}
    except AppError:
        raise
    except (ValueError, TypeError, KeyError) as error:
        raise AppError("KNOWLEDGE_SEARCH_INVALID", "BM25候选不属于原授权清单", 503) from error
    except Exception as error:
        raise AppError("KNOWLEDGE_INDEX_UNAVAILABLE", "无法取得确认的BM25检索结果", 503) from error


class KnowledgeVectors:
    """持有本进程专用的向量连接，API 启动时不联系百炼或 Milvus。"""

    def __init__(self, config: KnowledgeSettings, http: httpx.AsyncClient | None) -> None:
        """参数: 服务器上的知识配置、无默认凭据的 HTTP 连接。返回: 无，第一次操作时连接向量库。"""
        self.config: KnowledgeSettings = config
        # 默认保持正常时限。同步API开启调试后，由open_knowledge覆盖这两个普通属性。
        # Worker使用另一个实例，不会因为API在断点处暂停而改变构建租约或重试策略。
        self.operation_timeout_seconds = 5
        self.query_embedding_timeout_seconds = 15
        # 独立索引初始化只核对 Milvus，可以传 None；Worker/API 会传入真实模型 HTTP 客户端。
        self.external: httpx.AsyncClient | None = http
        # client 是原生 Milvus SDK；stores 缓存本项目的 LangChain-Milvus 适配对象。
        # 二者不同：前者核验集合与数据，后者调用框架完成片段写入和检索。
        self.client: MilvusClient | None = None
        self.stores: dict[tuple[str, str], VerifiedCollection] = {}
        self.lock = RLock()

    async def embed(self, profile: str, texts: list[str], *, query: bool = False) -> dict:
        """参数: 协议、片段或问题、查询标志。返回: 按输入排序的向量、摘要与已确认用量。"""
        # 1. 由已签发的文档索引协议决定接入点、模型及批量大小，不能由提问或文档内容指定。
        url, key, request = self._embedding_request(profile, texts)
        # 2. 一次尝试只发一个请求。读取超时可能已经计费，交给账本核对，不在客户端里重发。
        raw, provider_id = await self._send_embedding(url, key, request, query)
        # 3. 用原请求核对模型、批次顺序与维度，把已确认的费用和产物一起交回调用方。
        return self._read_embedding_result(request, raw, provider_id)

    def _embedding_request(self, profile, texts):
        """参数: 资料协议及输入文本。返回: 固定地址、凭据和经过批量校验的向量请求。"""
        config = index_config(profile)
        if (
            not isinstance(texts, list)
            or not 1 <= len(texts) <= config["maxBatchSize"]
            or any(not isinstance(text, str) or not text.strip() for text in texts)
        ):
            raise EmbeddingError("EMBEDDING_INPUT_INVALID", "输入为空或超出模型批量上限", 422)
        # 使用资料所属的模型和独立接入点。相同的维度不保证不同模型产生的向量可以互相比较。
        if profile in {"KB_BAILIAN_V1", HYBRID_PROFILE}:
            url, key = self.config.bailian_embedding_base_url, self.config.bailian_embedding_api_key
        else:
            url, key = self.config.embedding_base_url, self.config.embedding_api_key
        if not key.get_secret_value().strip():
            raise EmbeddingError("EMBEDDING_NOT_CONFIGURED", "未配置此知识协议的向量模型凭据", 503)
        request = {
            "model": config["embeddingModel"],
            "dimensions": 1536,
            "input": texts,
            "encoding_format": "float",
        }
        return url, key, request

    async def _send_embedding(self, url, key, request, query):
        """参数: 固定地址及模型请求，query 表示查询用较短时限。返回: 完整响应字节和回执号。"""
        provider_id = None
        try:
            # 每次尝试只发送一批，限制整体等待时间和响应大小；链路超时后，提供方可能已经计费。
            async with (
                asyncio.timeout(self.query_embedding_timeout_seconds if query else 45),
                self.external.stream(
                    "POST",
                    url.rstrip("/") + "/embeddings",
                    json=request,
                    headers={"Authorization": "Bearer " + key.get_secret_value()},
                    follow_redirects=False,
                ) as response,
            ):
                provider_id = response.headers.get("x-request-id")
                if provider_id and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", provider_id):
                    provider_id = None
                if response.status_code != 200:
                    retryable = response.status_code == 429 or response.status_code >= 500
                    raise EmbeddingError(
                        "EMBEDDING_HTTP_ERROR",
                        "提供方未确认向量结果",
                        503 if retryable else 422,
                        unknown=response.status_code >= 500,
                        provider_id=provider_id,
                    )
                raw = bytearray()
                async for part in response.aiter_bytes():
                    if len(raw) + len(part) > 2 * 1024 * 1024:
                        raise EmbeddingError(
                            "EMBEDDING_RESPONSE_TOO_LARGE",
                            "向量响应超过 2MiB",
                            502,
                            unknown=True,
                            provider_id=provider_id,
                        )
                    raw.extend(part)
        except (httpx.HTTPError, TimeoutError):
            raise EmbeddingError(
                "EMBEDDING_TRANSPORT_UNKNOWN",
                "向量请求结果待确认",
                unknown=True,
                provider_id=provider_id,
            ) from None
        return raw, provider_id

    def _read_embedding_result(self, request, raw, provider_id):
        """参数: 已发送的请求、完整响应和回执号。返回: 按原文顺序排列的向量、摘要与计量。"""
        texts = request["input"]
        try:
            reply = strict_json(raw)
            if not isinstance(reply, dict):
                raise ValueError
        except (ValueError, UnicodeError):
            raise EmbeddingError(
                "EMBEDDING_PROTOCOL_INVALID",
                "向量响应格式错误",
                502,
                unknown=True,
                provider_id=provider_id,
            ) from None
        # 先记录提供方确认的用量，再验证产物。即使向量形状错误，已发生的费用不能随之抹去。
        counts = reply.get("usage")
        usage = counts.get("prompt_tokens") if isinstance(counts, dict) else None
        if (
            type(usage) is not int
            or usage < 0
            or type(counts.get("total_tokens")) is not int
            or counts["total_tokens"] != usage
        ):
            usage = None
        try:
            entries = reply.get("data")
            if (
                reply.get("model") != request["model"]
                or not isinstance(entries, list)
                or len(entries) != len(texts)
            ):
                raise ValueError
            order = {}
            for entry in entries:
                n = entry["index"]
                if type(n) is not int or not 0 <= n < len(texts) or n in order:
                    raise ValueError
                order[n] = normalized_vector(entry["embedding"])
        except (AppError, KeyError, TypeError, ValueError):
            raise EmbeddingError(
                "EMBEDDING_BATCH_INVALID",
                "模型、维度或批次索引与已发送内容不一致",
                502,
                input_tokens=usage,
                provider_id=provider_id,
            ) from None
        return {
            "vectors": [order[n][0] for n in range(len(texts))],
            "vectorHashes": [order[n][1] for n in range(len(texts))],
            "inputTokens": usage,
            "providerId": provider_id,
            "model": request["model"],
            "dimension": 1536,
        }

    async def check_collection_ready(self, profile: str) -> None:
        """确认目标 Milvus 集合已经按这份资料的固定规则建好，可以写入和检索。

        参数: profile 是 Java 给出的 indexProfile，例如 KB_BAILIAN_HYBRID_V2；
        settings.index_config 将它转换成集合名、向量维度、分词器及索引配置。
        返回: 无。缺少字段、配置不符或未加载就抛出明确错误；本方法不会创建或修改集合。
        """
        # _checked_client 在紧接着的方法中实际调用 PyMilvus 查询服务器结构。
        # SDK 是同步操作，用 Python 的 to_thread 放到线程执行，让 Worker 心跳还能继续。
        await asyncio.to_thread(self._checked_client, profile)

    def _checked_client(self, profile: str) -> MilvusClient:
        """参数: 冻结索引名。返回: 经过实际集合检查的 SDK 连接，供本次读写使用。"""
        config = index_config(profile)
        name = config["collection"]
        try:
            ctor, types, states, _ = load_sdk()
            with self.lock:
                if self.client is None:
                    self.client = ctor(
                        uri=self.config.milvus_uri,
                        token=self.config.milvus_token.get_secret_value(),
                        timeout=self.operation_timeout_seconds,
                    )
            # 1、describe_collection 是 PyMilvus API：输入集合名，返回服务器实际字段定义。
            schema = self.client.describe_collection(name, timeout=self.operation_timeout_seconds)
            fields = {f["name"]: f for f in schema["fields"]}
            expected = index_fields(types, profile)
            if (
                set(fields) != set(expected)
                or len(schema["fields"]) != len(expected)
                or (
                    schema.get("auto_id") is not False
                    or schema.get("enable_dynamic_field") is not False
                )
            ):
                raise ValueError
            # 2、核对每个字段的类型、主键、长度和维度，不能把 1536 维写入别的维度集合。
            for field, (kind, bound) in expected.items():
                item = fields[field]
                if (
                    item["type"] != kind
                    or bool(item.get("is_primary")) != (field == "chunk_id")
                    or item.get("nullable")
                    or item.get("auto_id")
                ):
                    raise ValueError
                key = "dim" if field == "embedding" else "max_length"
                if bound is not None and str(item["params"][key]) != str(bound):
                    raise ValueError
            # 3、describe_index 返回语义向量索引的实际配置，须与本次冻结的 HNSW/COSINE 一致。
            idx = self.client.describe_index(name, INDEX, timeout=self.operation_timeout_seconds)
            if (
                idx.get("field_name") != "embedding"
                or idx.get("index_type") != "HNSW"
                or idx.get("metric_type") != "COSINE"
            ):
                raise ValueError
            for key, value in (("M", 16), ("efConstruction", 128)):
                actual = [str(group[key]) for group in (idx, idx.get("params", {})) if key in group]
                if not actual or any(v != str(value) for v in actual):
                    raise ValueError
            # 混合配置既要检查稠密索引，也要检查正文分析器、BM25函数及稀疏索引。
            # 字段名字存在并不等于关键词路线已经能够查询。
            if profile == HYBRID_PROFILE:
                check_bm25_schema(self.client, name, schema, config, self.operation_timeout_seconds)
            # 4、字段和索引正确也不代表能检索；get_load_state 确认集合已加载。
            if (
                self.client.get_load_state(name, timeout=self.operation_timeout_seconds)["state"]
                != states.Loaded
            ):
                raise AppError("KNOWLEDGE_INDEX_NOT_LOADED", "文档集合尚未加载", 503)
            return self.client
        except AppError:
            raise
        except (ValueError, TypeError, KeyError):
            raise AppError(
                "KNOWLEDGE_INDEX_SCHEMA_MISMATCH", "集合字段、分析器或检索索引配置不一致", 503
            ) from None
        except Exception:
            raise AppError(
                "KNOWLEDGE_INDEX_UNAVAILABLE", "暂时无法确认 Milvus 集合可用", 503
            ) from None

    def _store(self, profile: str, route: str = "dense") -> VerifiedCollection:
        """参数: 已核验的协议与write/dense/keyword用途。返回: LangChain Milvus连接对象。

        同一混合集合使用三个明确视图：写入视图绑定两个向量字段，查询视图每次只查一路。
        这样能保留两路原始候选与分数，融合留在检索主方法中，而不藏进框架的自动混合调用。
        """
        load_sdk()
        from langchain_milvus import BM25BuiltInFunction

        from app.knowledge.milvus_store import VerifiedCollection

        config = index_config(profile)
        hybrid = profile == HYBRID_PROFILE
        key = (config["collection"], route)
        with self.lock:
            if key not in self.stores:
                bm25 = None
                if hybrid and route in {"write", "keyword"}:
                    # 我们在进行Milvus存储的时候 需要创建这个 bm25 对象
                    # 这个对象的作用是把分词给进行向量化(不需要进行调用向量化模型的)
                    # BM25 和 MySQL 关键词检索有什么区别 ??
                    # MySQL的关键词检索 精准的查询 %张三%
                    # BM25 会根据匹配词项计算相关性
                    # 先判断哪些词被命中了 然后再是判断被命中了几次
                    # 被命中的词在全部资料中是否常见 片段的长度 等等
                    # 这些因素汇合起来 然后会得出一个评分 --> 根据这个评分去返回指定的条数 Topk
                    bm25 = BM25BuiltInFunction(
                        input_field_names="text",
                        output_field_names="sparse",
                        function_name=config["bm25Function"],
                        analyzer_params=config["analyzer"],
                    )
                vector_fields = "sparse" if route == "keyword" else "embedding"
                if hybrid and route == "write":
                    vector_fields = ["embedding", "sparse"]
                self.stores[key] = VerifiedCollection(
                    embedding_function=None if route == "keyword" else StoredVectors(),
                    builtin_function=bm25,
                    collection_name=config["collection"],
                    connection_args={
                        "uri": self.config.milvus_uri,
                        "token": self.config.milvus_token.get_secret_value(),
                        "timeout": self.operation_timeout_seconds,
                    },
                    primary_field="chunk_id",
                    text_field="text" if hybrid else "chunk_id",
                    vector_field=vector_fields,
                    auto_id=False,
                    consistency_level="Strong",
                    timeout=self.operation_timeout_seconds,
                )
            return self.stores[key]

    async def upsert(self, profile: str, records: list[dict]) -> None:
        """参数: 同一构建的正文、范围及确认向量。返回: 无；固定主键重复写入仍对应同一批片段。

        LangChain的upsert会请求embedding_function，本项目给它StoredVectors，仅返回PG已存向量。
        不使用insert假装幂等，也不在重试时再次付费生成向量；写完还必须调用verify完整回读。
        """
        # 1、先确认这是一个完整构建，不把两个租户或两份资料混成一个写入批次。
        same_build(records)
        hybrid = profile == HYBRID_PROFILE
        documents, ids, texts, vectors = [], [], [], []
        for record in records:
            vector, vector_hash = normalized_vector(record["embedding"])
            if vector_hash != record["vector_hash"]:
                raise AppError("KNOWLEDGE_VECTOR_CORRUPTED", "已保存的向量摘要校验失败", 503)
            metadata = checked_metadata(record)
            chunk_id = metadata.pop("chunk_id")
            text = checked_text(record) if hybrid else chunk_id
            # 一次循环同时填充四个列表。同样的正文出现两次，也分别保留各自位置与确认向量。
            ids.append(chunk_id)
            texts.append(text)
            vectors.append(vector)
            documents.append(Document(page_content=text, metadata=metadata))

        token = None
        try:
            # 2、核对实际集合后建立LangChain写入对象；它没有创建或覆盖集合的权限职责。
            await self.check_collection_ready(profile)
            if hybrid:
                # 固定编号已有记录时，允许重复提交相同产物，但拒绝同一个编号偷换归属或正文。
                # get来自PyMilvus，只检查即将写入的固定主键，不读取其他构建。
                client = await asyncio.to_thread(self._checked_client, profile)
                for offset in range(0, len(records), 32):
                    expected = {row["chunk_id"]: row for row in records[offset : offset + 32]}
                    existing = await asyncio.to_thread(
                        client.get,
                        index_config(profile)["collection"],
                        list(expected),
                        output_fields=[*METADATA, "text", "embedding"],
                        consistency_level="Strong",
                        timeout=self.operation_timeout_seconds,
                    )
                    for row in existing:
                        original = expected.get(row.get("chunk_id"))
                        if (
                            original is None
                            or checked_metadata(row) != checked_metadata(original)
                            or checked_text(row) != checked_text(original)
                            or normalized_vector(list(row["embedding"]))[1]
                            != original["vector_hash"]
                        ):
                            raise AppError(
                                "KNOWLEDGE_INDEX_ID_CONFLICT", "固定片段编号已绑定不同内容", 409
                            )
            store = await asyncio.to_thread(self._store, profile, "write")
            # ContextVar来自Python标准库。to_thread会复制当前上下文，同批向量不会被另一任务替换。
            token = FROZEN.set((texts, vectors))
            # 3、LangChain组织正文、元数据和确认向量，调用Milvus的upsert。
            # Milvus在服务端按text生成sparse；这里既不手算BM25，也不重新请求Embedding。
            await asyncio.to_thread(store.upsert, ids=ids, documents=documents, batch_size=32)
        except AppError:
            raise
        except Exception:
            raise AppError(
                "KNOWLEDGE_INDEX_WRITE_UNKNOWN", "未确认索引写入，请用固定清单核对", 503
            ) from None
        finally:
            if token is not None:
                FROZEN.reset(token)

    async def verify(self, profile: str, records: list[dict]) -> None:
        """参数: PostgreSQL保存的完整固定清单。返回: 无；记录与双索引结构核对通过。

        强一致回读确认编号、范围、正文和向量；不能用“搜索自己排第一”代替完整性检查。
        """
        same_build(records)
        client = await asyncio.to_thread(self._checked_client, profile)
        name = index_config(profile)["collection"]
        hybrid = profile == HYBRID_PROFILE
        output = [*METADATA, "embedding"]
        if hybrid:
            output.append("text")
        try:
            # 1、逐批读回所有应有片段。BM25函数生成的sparse无需交给业务代码或模型。
            for offset in range(0, len(records), 32):
                wanted = {row["chunk_id"]: row for row in records[offset : offset + 32]}
                found = await asyncio.to_thread(
                    client.get,
                    name,
                    list(wanted),
                    output_fields=output,
                    consistency_level="Strong",
                    timeout=self.operation_timeout_seconds,
                )
                if len(found) != len(wanted) or {row["chunk_id"] for row in found} != set(wanted):
                    raise ValueError("索引缺片段")
                for row in found:
                    original = wanted[row["chunk_id"]]
                    _, vector_hash = normalized_vector(list(row["embedding"]))
                    if (
                        checked_metadata(row) != checked_metadata(original)
                        or vector_hash != original["vector_hash"]
                    ):
                        raise ValueError("索引内容与固定产物不同")
                    if hybrid:
                        # 检索前的PostgreSQL目录只有text_hash，不提前解密正文。
                        # 上面已确认两边的text_hash相同；这里再算Milvus原文的SHA256，
                        # 确保BM25实际使用的文字正是目录登记的文字，而不是只检查摘要字段。
                        indexed_text = checked_text(row)
                        # 构建阶段传入了完整原文，还可逐字比对；检索阶段按受信摘要核对即可。
                        if "text" in original and indexed_text != checked_text(original):
                            raise ValueError("索引正文与构建产物不同")
            # 2、还要检查这次构建没有多出一批陌生编号，避免只查已知id时漏掉错误写入的记录。
            if hybrid:
                actual = await asyncio.to_thread(
                    client.query,
                    name,
                    filter="tenant_id == {tenant} and build_id == {build}",
                    filter_params={
                        "tenant": records[0]["tenant_id"],
                        "build": records[0]["build_id"],
                    },
                    output_fields=["chunk_id"],
                    limit=257,
                    consistency_level="Strong",
                    timeout=self.operation_timeout_seconds,
                )
                expected_ids = {row["chunk_id"] for row in records}
                if (
                    len(actual) != len(expected_ids)
                    or {row["chunk_id"] for row in actual} != expected_ids
                ):
                    raise ValueError("构建片段总清单不同")
        except (ValueError, KeyError, TypeError, AppError):
            raise AppError("KNOWLEDGE_INDEX_INCOMPLETE", "整份构建的索引回读不一致", 503) from None
        except Exception:
            raise AppError("KNOWLEDGE_INDEX_UNAVAILABLE", "Milvus未能完成本次回读", 503) from None

    async def search(self, profile, vector, scope):
        """为后台任务保留原有向量查询入口，查询实现统一使用步骤4。

        参数: 索引配置、问题向量和Java许可。返回: 候选列表，保持后台调用的原有格式。
        """
        result = await search_vector(self, vector, scope, profile=profile)
        return result["hits"]

    async def search_bm25(self, profile, query, scope):
        """为已有调用保留关键词查询入口，查询实现统一使用步骤5。

        参数: 混合索引配置、问题文本和Java许可。返回: 候选列表，不再次生成问题向量。
        """
        result = await search_keywords(self, query, scope, profile=profile)
        return result["hits"]

    async def close(self):
        """参数: 无。返回: 无；释放本进程向量连接，保留文档集合和全部数据。"""
        for store in self.stores.values():
            await asyncio.to_thread(store.client.close)
            if getattr(store, "_async_milvus_client", None) is not None:
                await store.aclient.close()
        if self.client is not None:
            await asyncio.to_thread(self.client.close)
