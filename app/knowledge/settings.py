"""知识构建和知识问答用到的部署配置。索引规则要与 Java 给出的固定技术协议一致。"""

import hashlib
import ipaddress
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.errors import AppError


def env_file() -> Path:
    """参数: 无。返回: QH_ENV_FILE指定的文件，未指定时读取项目根目录.env，不导入案件运行器。"""
    root = Path(__file__).resolve().parents[2]
    configured = Path(os.environ.get("QH_ENV_FILE") or ".env")
    return configured if configured.is_absolute() else root / configured


class KnowledgeSettings(BaseSettings):
    """读取以 QH_ 开头的本地配置。API 与 Worker 使用相同的对象桶、向量集合与来源校验规则。"""

    model_config = SettingsConfigDict(
        env_prefix="QH_", extra="ignore", hide_input_in_errors=True, env_file_encoding="utf-8"
    )
    knowledge_enabled: bool = False
    knowledge_build_token: SecretStr = SecretStr("")
    object_origin: str = "http://192.168.186.128:19000"
    object_bucket: str = ""
    dev_vm_host: str = "192.168.186.128"
    milvus_uri: str = "http://192.168.186.128:19530"
    milvus_token: SecretStr = SecretStr("")
    bailian_embedding_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    bailian_embedding_api_key: SecretStr = SecretStr("")
    embedding_base_url: str = "https://api.openai.com/v1"
    embedding_api_key: SecretStr = SecretStr("")

    def check(self, service_token: str) -> None:
        """参数: AI 访问 Java 的服务凭据。返回: 无；启用知识功能前检查请求的方向及可访问范围。"""
        # Java 调 AI 用构建令牌，AI 调 Java 用服务令牌；其中一个泄露时不应取得另一个方向的权限。
        token = self.knowledge_build_token.get_secret_value()
        if len(token.strip()) < 32 or token == service_token:
            raise AppError(
                "KNOWLEDGE_CONFIG_INVALID",
                "请配置至少 32 位、独立于 AI 服务凭据的知识构建令牌",
                503,
            )
        if (
            not self.object_bucket
            or any(char in self.object_bucket for char in "/\\?#%")
            or (self.object_bucket in {".", ".."})
        ):
            raise AppError("KNOWLEDGE_CONFIG_INVALID", "请指定 Java 存放知识文件的私有桶", 503)
        # 本地联调允许明确指定的私网 VM 使用 HTTP。模型调用仍要求 HTTPS。
        allowed = {"localhost", "127.0.0.1", "::1"}
        if self.dev_vm_host:
            try:
                vm = ipaddress.IPv4Address(self.dev_vm_host)
            except ValueError:
                raise AppError(
                    "KNOWLEDGE_CONFIG_INVALID", "VM 地址应是明确的私网 IPv4", 503
                ) from None
            private = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
            if not any(vm in ipaddress.ip_network(n) for n in private):
                raise AppError("KNOWLEDGE_CONFIG_INVALID", "VM 地址必须属于私网", 503)
            allowed.add(str(vm))
        for url, local_hosts, api in (
            (self.object_origin, allowed | {"minio"}, False),
            (self.milvus_uri, allowed | {"milvus"}, False),
            (self.bailian_embedding_base_url, set(), True),
            (self.embedding_base_url, set(), True),
        ):
            try:
                destination = urlsplit(url)
                valid = (
                    destination.hostname
                    and (
                        destination.scheme == "https"
                        or (destination.scheme == "http" and destination.hostname in local_hosts)
                    )
                    and destination.username is None
                    and destination.password is None
                    and not destination.query
                    and not destination.fragment
                    and (api or destination.path in ("", "/"))
                )
                _ = destination.port
            except ValueError:
                valid = False
            if not valid:
                raise AppError(
                    "KNOWLEDGE_CONFIG_INVALID", "知识外部连接地址或协议不符合配置要求", 503
                )


def index_config(name: str) -> dict:
    """参数: Java 冻结的索引协议名。返回: 该向量空间唯一的模型、集合、切分参数和预算。"""
    # 维度相同也不能混搜不同模型的向量。按协议分别存储，查询时仍按同一协议编码问题。
    providers = {
        "KB_BAILIAN_V1": ("text-embedding-v4", "qh_knowledge_bailian_v4_1536_v1", 10),
        "KB_BAILIAN_HYBRID_V2": ("text-embedding-v4", "qh_knowledge_bailian_v4_1536_hybrid_v2", 10),
        "KB_TEXT_V1": ("text-embedding-3-small", "qh_knowledge_e3s1536_v1", 16),
    }
    if name not in providers:
        raise AppError("INDEX_PROFILE_MISMATCH", "知识版本使用了未配置的索引协议", 503)
    model, collection, batch = providers[name]
    config = dict(
        parser="MD_SECTION_V1",
        embeddingModel=model,
        dimension=1536,
        inputTemplate="TITLE_MODEL_SECTION_V1",
        collection=collection,
        metric="COSINE",
        maxChunks=256,
        maxBatchSize=batch,
        tokenizer="cl100k_base",
        targetChunkChars=500,
        maxChunkTokens=800,
        overlapMaxChars=80,
        maxSourceBytes=2097152,
        indexType="HNSW",
        hnswM=16,
        efConstruction=128,
        searchEf=64,
        searchCandidates=12,
        maxContextChunks=4,
        maxContextTokens=2400,
        maxBuildSeconds=1800,
        maxClaims=5,
        maxEmbeddingAttempts=64,
        maxEmbeddingTokens=100000,
        embeddingTimeoutSeconds=45,
    )
    # 新配置使用独立集合。历史版本仍返回原字典，不能改变已经签发的taskHash和引用范围。
    # 这几个值也由Java提供；两端比较完整字典，防止临时换分词器而继续使用原构建。
    if name == "KB_BAILIAN_HYBRID_V2":
        config.update(
            retrieval="DENSE_BM25_RRF_V1",
            textField="text",
            denseField="embedding",
            sparseField="sparse",
            bm25Function="bm25_text",
            analyzer={"tokenizer": "jieba"},
            sparseIndexType="SPARSE_INVERTED_INDEX",
            sparseMetric="BM25",
            sparseAlgorithm="DAAT_MAXSCORE",
            bm25K1=1.2,
            bm25B=0.75,
            rrfK=60,
            denseCandidates=12,
            keywordCandidates=12,
        )
    return config


def strict_json(raw: bytes):
    """参数: 完整响应字节。返回: 去重校验的 JSON 数据，拒绝同名授权字段与非有限数值。"""

    def unique_fields(pairs):
        """参数: 一个对象的字段对。返回: 唯一字段字典；重复键会让接收方对同一授权产生不同理解。"""
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("重复 JSON 字段")
        return result

    def invalid_number(value):
        """参数: 非有限数字记号。返回: 无；这类数字不能表示合法的用量或摘要输入。"""
        raise ValueError("无效 JSON 数字")

    return json.loads(raw, object_pairs_hook=unique_fields, parse_constant=invalid_number)


def digest(payload: dict | list) -> str:
    """参数: Java 协议中的固定字段。返回: 按键排序、UTF-8 编码后得到的 SHA256 摘要。"""
    data = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


@asynccontextmanager
async def open_knowledge(settings, http, *, for_worker=False):
    """参数: 主服务配置、访问 Java 的连接及进程类型。返回: 可供 API 和 Worker 使用的知识客户端。"""
    config = KnowledgeSettings(_env_file=env_file())
    if not config.knowledge_enabled:
        yield None
        return

    from app.knowledge.clients import KnowledgeIO

    service_token = settings.ai_service_token.get_secret_value()
    config.check(service_token)
    # 只有同步API的配置声明调试开关。Worker配置没有此开关，仍沿用原本构建时限和租约。
    # getattr来自Python：读取指定属性；不存在时返回第三个参数False。
    debug_timeout_seconds = None
    if not for_worker and getattr(settings, "debug_timeouts_enabled", False):
        debug_timeout_seconds = settings.debug_timeout_seconds
    network_timeout = httpx.Timeout(45, connect=5)
    if debug_timeout_seconds is not None:
        network_timeout = httpx.Timeout(debug_timeout_seconds)
    # 外部连接不继承 Java 凭据或员工登录令牌，且不读取代理环境；预签名地址不进入访问日志。
    async with (
        httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=network_timeout
        ) as external,
        httpx.AsyncHTTPTransport(trust_env=False, retries=0) as objects,
    ):
        io = KnowledgeIO(config, settings.business_base_url, service_token, http, external, objects)
        if debug_timeout_seconds is not None:
            # 属性在KnowledgeVectors.__init__创建，这里只覆盖本API进程的查询等待时间。
            # 不修改index_config：索引协议参与Java摘要，改协议会把已有构建误判为不一致。
            io.operation_timeout_seconds = debug_timeout_seconds
            io.query_embedding_timeout_seconds = debug_timeout_seconds
        try:
            yield io
        finally:
            await io.close()
