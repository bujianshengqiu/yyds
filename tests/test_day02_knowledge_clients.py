"""不访问外部平台，用确定的接口回执验证文档下载、Java 授权和向量计量边界。"""

import hashlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.errors import AppError
from app.knowledge.clients import KnowledgeIO, check_manifest
from app.knowledge.settings import KnowledgeSettings, digest, index_config
from app.knowledge.vectors import EmbeddingError, KnowledgeVectors, normalized_vector


def deployment():
    """参数: 无。返回: 只使用合成凭据和本机地址的设置，测试无需本机 .env。"""
    return KnowledgeSettings(
        _env_file=None,
        knowledge_build_token=SecretStr("s" * 32),
        object_bucket="guide",
        object_origin="http://localhost:9000",
        milvus_uri="http://localhost:19530",
        dev_vm_host="",
        bailian_embedding_base_url="https://embedding.example/v1",
        bailian_embedding_api_key=SecretStr("synthetic"),
    )


def source_data():
    """参数: 无。返回: 一个版本的命令、Java 授权和原件，用于核对字节与来源绑定关系。"""
    raw = "# W20 材料指引".encode()
    command = {
        "buildId": str(uuid4()),
        "documentId": "3",
        "versionId": "6",
        "indexProfile": "KB_BAILIAN_V1",
        "sourceHash": hashlib.sha256(raw).hexdigest(),
    }
    data = {
        **command,
        "tenantId": "1",
        "ownerCompanyId": "4",
        "modelId": "9",
        "versionNo": 1,
        "documentCode": "W20-GUIDE",
        "title": "材料",
        "modelCode": "W20",
        "purpose": "MATERIAL_GUIDE",
        "audience": "SERVICE_DESK",
        "sourceSize": len(raw),
        "mediaType": "text/markdown",
        "objectVersionId": "v6",
        "indexConfig": index_config(command["indexProfile"]),
    }
    data.update(
        taskHash=digest(data),
        urlExpiresAt=(datetime.now(UTC) + timedelta(seconds=60)).isoformat(),
        readUrl="http://localhost:9000/guide/W20.md?versionId=v6&X-Amz-Expires=60&X-Amz-Signature="
        + "a" * 64,
    )
    return command, data, raw


@pytest.mark.parametrize(
    "invalid", ["", "origin", "version", "hash", "size", "redirect", "expired"]
)
async def test_java_source_and_minio_are_separate(invalid):
    """参数: 模拟的原件异常。返回: 校验私有桶的短时地址、大小和版本；Java 凭据不会外发。"""
    command, data, raw = source_data()

    def java(req):
        """参数: Java 请求。返回: 本次固定版本的来源决定。"""
        assert req.headers["X-Service-Token"] == "backend" and req.url.path.endswith(
            "/source-decisions"
        )
        return httpx.Response(200, json={"code": "SUCCESS", "data": data})

    def object_get(req):
        """参数: MinIO 请求。返回: 独立对象流，不带服务或员工令牌。"""
        assert (
            req.method == "GET"
            and "authorization" not in req.headers
            and "x-service-token" not in req.headers
        )
        assert invalid not in {"origin", "expired"}
        return httpx.Response(
            307 if invalid == "redirect" else 200,
            headers={"x-amz-version-id": "bad" if invalid == "version" else "v6"},
            stream=httpx.ByteStream(
                raw[:-1] if invalid == "size" else b"x" * len(raw) if invalid == "hash" else raw
            ),
        )

    if invalid == "origin":
        data["readUrl"] = data["readUrl"].replace("localhost", "example.test")
    if invalid == "expired":
        data["urlExpiresAt"] = (datetime.now(UTC) - timedelta(seconds=20)).isoformat()
    async with httpx.AsyncClient(transport=httpx.MockTransport(java)) as java_http:
        io = KnowledgeIO(
            deployment(),
            "http://business",
            "backend",
            java_http,
            None,
            httpx.MockTransport(object_get),
        )
        received = await io.source(command)
        if invalid:
            with pytest.raises(AppError):
                await io.download(received)
        else:
            assert await io.download(received) == raw


def manifest():
    """参数: 无。返回: 仿照 Java 的目录摘要及一份允许引用的文档。"""
    build = str(uuid4())
    item = {
        "documentId": "5",
        "versionId": "6",
        "versionNo": 2,
        "ownerCompanyId": "4",
        "documentCode": "W20",
        "title": "手册",
        "purpose": "MATERIAL_GUIDE",
        "audience": "SERVICE_DESK",
        "buildId": build,
        "indexProfile": "KB_BAILIAN_V1",
        "sourceHash": "a" * 64,
        "normalizedHash": "b" * 64,
        "chunkCount": 1,
        "chunkManifestHash": "c" * 64,
        "shareControlVersion": None,
    }
    signed = {
        "tenantId": "1",
        "companyId": "4",
        "modelId": "9",
        "toolProfile": "CASE_KNOWLEDGE_V1",
        "manifest": [item],
        "indexProfile": "KB_BAILIAN_V1",
        "indexConfig": index_config("KB_BAILIAN_V1"),
    }
    scope = {
        **signed,
        "caseId": "8",
        "modelCode": "W20",
        "basisHash": "d" * 64,
        "validatedAt": datetime.now(UTC).isoformat(),
        "knowledgeScopeHash": digest(
            {
                **signed,
                "hashContract": "KNOWLEDGE_SCOPE_V1",
                "audience": "SERVICE_DESK",
                "purposes": ["MATERIAL_GUIDE", "SERVICE_EXPLANATION"],
            }
        ),
    }
    run = {
        "run_id": uuid4(),
        "grant": {"grantId": str(uuid4())},
        "basis_hash": "d" * 64,
        "trace_id": "T",
        "tenant_id": "1",
        "company_id": "4",
        "case_id": "8",
    }
    return scope, run


@pytest.mark.parametrize("changed", ["", "hash", "shared", "duplicate", "profile", "tenant"])
def test_scope_fail_closed(changed):
    """参数: 对合法目录的一处改变。返回: 错租户、重复版本、缺共享控制或摘要变化都不能参与检索。"""
    scope, run = manifest()
    if changed == "hash":
        scope["manifest"][0]["title"] = "另一份指引"
    elif changed == "shared":
        scope["manifest"][0]["ownerCompanyId"] = "7"
    elif changed == "duplicate":
        scope["manifest"] *= 2
    elif changed == "profile":
        scope["indexConfig"]["dimension"] = 768
    elif changed == "tenant":
        run["tenant_id"] = "2"
    if changed:
        with pytest.raises(AppError):
            check_manifest(scope, run)
    else:
        check_manifest(scope, run)


async def test_document_view_rechecks_current_employee():
    """参数: 无。返回: 已有案件授权也不能显示当前员工已失去查看权的引用。"""
    scope, run = manifest()
    ref = {k: scope["manifest"][0][k] for k in ("documentId", "versionId", "buildId")}

    def deny(req):
        """参数: 员工请求。返回: Java 明确给出空引用许可。"""
        assert req.headers["Authorization"] == "Bearer staff" and req.headers["X-Company-Id"] == "4"
        return httpx.Response(
            200,
            json={
                "code": "SUCCESS",
                "data": {
                    "freshness": "CURRENT",
                    "knowledgeScopeHash": scope["knowledgeScopeHash"],
                    "basisHash": run["basis_hash"],
                    "allowedReferences": [],
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(deny)) as client:
        io = KnowledgeIO(deployment(), "http://business", "backend", client, None, None)
        with pytest.raises(AppError) as denied:
            await io.view(run, "Bearer staff", scope["knowledgeScopeHash"], [ref])
        assert denied.value.code == "KNOWLEDGE_REFERENCE_DENIED"


@pytest.mark.parametrize("bad", ["", "order", "shape", "usage", "timeout", "model"])
async def test_embedding_usage_and_order(bad):
    """参数: 模拟的计量或向量错误。返回: 逐份对应输入顺序，并区分已知用量和未确认结果。"""
    vector = [1.125] + [0.0] * 1535

    def provider(req):
        """参数: 模型请求。返回: 次序打乱的批量向量，或注入指定错误。"""
        assert req.headers["Authorization"] == "Bearer synthetic"
        if bad == "timeout":
            raise httpx.ReadTimeout("unconfirmed")
        return httpx.Response(
            200,
            json={
                "model": "other" if bad == "model" else "text-embedding-v4",
                "usage": None if bad == "usage" else {"prompt_tokens": 7, "total_tokens": 7},
                "data": [
                    {"index": 1, "embedding": vector},
                    {
                        "index": 1 if bad == "order" else 0,
                        "embedding": [1] if bad == "shape" else list(reversed(vector)),
                    },
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        io = KnowledgeVectors(deployment(), client)
        if bad in {"order", "shape", "model", "timeout"}:
            with pytest.raises(EmbeddingError) as error:
                await io.embed("KB_BAILIAN_V1", ["one", "two"])
            assert error.value.input_tokens == (None if bad == "timeout" else 7)
            assert error.value.unknown == (bad == "timeout")
        else:
            data = await io.embed("KB_BAILIAN_V1", ["one", "two"])
            assert data["vectors"][1] == vector and data["inputTokens"] == (
                None if bad == "usage" else 7
            )
            assert data["vectorHashes"][0] == normalized_vector(list(reversed(vector)))[1]


async def test_milvus_index_reads_every_chunk_and_checks_real_vector(monkeypatch):
    """参数: 独立 Milvus 响应。返回: 索引只要漏了一块或返回另一块的向量，就不能宣布构建成功。"""
    vec = [1.0] + [0.0] * 1535
    record = {
        "chunk_id": "c" * 64,
        "tenant_id": 1,
        "document_version_id": 6,
        "model_id": 9,
        "build_id": str(uuid4()),
        "purpose": "MATERIAL_GUIDE",
        "audience": "SERVICE_DESK",
        "text_hash": "d" * 64,
        "vector_hash": normalized_vector(vec)[1],
        "embedding": vec,
    }

    class Index:
        """只返回这次测试设置的候选。"""

        rows = []

        def get(self, name, ids, **kwargs):
            """参数: 集合、主键及读取设置。返回: 指定的索引行。"""
            assert kwargs["consistency_level"] == "Strong" and ids == [record["chunk_id"]]
            return self.rows

    client = Index()
    io = KnowledgeVectors(deployment(), None)
    monkeypatch.setattr(io, "_checked_client", lambda profile: client)
    for rows in ([], [{**record, "embedding": list(reversed(vec))}], [{**record, "tenant_id": 2}]):
        client.rows = rows
        with pytest.raises(AppError) as error:
            await io.verify("KB_BAILIAN_V1", [record])
        assert error.value.code == "KNOWLEDGE_INDEX_INCOMPLETE"
    client.rows = [record]
    await io.verify("KB_BAILIAN_V1", [record])


async def test_scoped_search_rejects_foreign_hit(monkeypatch):
    """参数: 无。返回: 即使 Milvus 错误返回外部版本，也不能用它的 chunkId 查 PostgreSQL。"""
    scope, _ = manifest()
    io = KnowledgeVectors(deployment(), None)
    monkeypatch.setattr(io, "_checked_client", lambda profile: None)

    def find(vector, **options):
        """参数: 已生成的问题向量和过滤条件。返回: 故意越过白名单的合成候选。"""
        assert options["filter_params"]["builds"] == [scope["manifest"][0]["buildId"]]
        return [
            (
                SimpleNamespace(
                    page_content="a" * 64,
                    metadata={
                        "tenant_id": 1,
                        "document_version_id": 6,
                        "model_id": 9,
                        "build_id": str(uuid4()),
                        "purpose": "MATERIAL_GUIDE",
                        "audience": "SERVICE_DESK",
                        "text_hash": "c" * 64,
                    },
                ),
                0.9,
            )
        ]

    monkeypatch.setattr(
        io, "_store", lambda profile: SimpleNamespace(similarity_search_with_score_by_vector=find)
    )
    with pytest.raises(AppError) as error:
        await io.search("KB_BAILIAN_V1", [1.0] + [0.0] * 1535, scope)
    assert error.value.code == "KNOWLEDGE_SEARCH_INVALID"


@pytest.mark.parametrize(
    "outcome", ["confirmed", "wrong-version", "refused", "empty", "withdrawn", "timeout"]
)
async def test_java_acknowledges_only_the_exact_report(outcome):
    """参数: Java 接收构建结果后的情形。返回: 只认原版本确认，区分明确撤回和未取得回执。"""
    command, _, _ = source_data()
    sent = {
        **command,
        "status": "READY",
        "errorCode": None,
        "normalizedHash": "b" * 64,
        "chunkCount": 1,
        "chunkManifestHash": "c" * 64,
    }

    def callback(req):
        """参数: AI 向 Java 发送的构建结果。返回: 与真实 KnowledgeTxService 相同的报告回执形状。"""
        import json

        assert req.url.path.endswith("/" + command["buildId"] + "/reports")
        assert json.loads(req.content) == {k: v for k, v in sent.items() if k != "buildId"}
        if outcome == "timeout":
            raise httpx.ReadTimeout("pending")
        if outcome == "withdrawn":
            return httpx.Response(409, json={"code": "BUILD_CANCELLED", "data": None})
        received = {k: sent[k] for k in ("buildId", "documentId", "versionId", "status")}
        received["accepted"] = outcome != "refused"
        if outcome == "wrong-version":
            received["versionId"] = "123"
        return httpx.Response(
            200, json={"code": "SUCCESS", "data": None if outcome == "empty" else received}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(callback)) as java_http:
        io = KnowledgeIO(deployment(), "http://business", "backend", java_http, None, None)
        if outcome == "confirmed":
            await io.report(sent)
            await io.report(sent)
        else:
            with pytest.raises(AppError) as error:
                await io.report(sent)
            if outcome == "withdrawn":
                assert error.value.code == "BUILD_CANCELLED" and error.value.status == 409
            elif outcome == "timeout":
                assert error.value.code == "BUSINESS_UNAVAILABLE" and error.value.status == 503
            else:
                assert error.value.status == 502


def test_build_token_matches_java_minimum():
    """参数: 无。返回: 启用前检查与 Java 一样的最短长度和两个方向的独立凭据。"""
    config = deployment()
    config.check("java-service")
    for token in ("short", "j" * 32):
        config.knowledge_build_token = SecretStr(token)
        with pytest.raises(AppError):
            config.check("j" * 32)
