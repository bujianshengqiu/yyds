"""同步案件知识调查的语义测试：真实执行图和Java协议，只替换数据库、向量和模型外部连接。"""

import copy
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import psycopg
import pytest
from langchain_core.documents import Document
from langchain_core.messages import AIMessage, ToolMessage
from pydantic import SecretStr

from app.errors import AppError
from app.investigation_settings import InvestigationSettings
from app.knowledge import investigation_search
from app.knowledge.clients import KnowledgeIO
from app.knowledge.settings import digest, index_config
from app.schemas.case_investigation import InvestigationRequest
from app.services.case_investigation import investigate
from tests.case_investigation.test_sync_investigation import (
    NOW,
    PROFILE,
    JavaScenario,
    ScriptedModel,
)

KNOWLEDGE_PROFILE = "SIMPLE_CASE_KNOWLEDGE_V1"
TEXT = "退款仍在处理中时，应先核对原退款请求的渠道结果，不得重复发起退款。"
SCOPE_TEXT = "本指引适用于W20型号的退货退款售后咨询。"
EXCEPTION_TEXT = "渠道返回结果不明确时，不得根据客户口述直接认定退款成功。"


class KnowledgeScenario(JavaScenario):
    """在相同退款事实上补充知识许可；用于证明资料引用不会改变资金事实。"""

    def __init__(self):
        """参数: 无。返回: 无；准备适用范围、处理规则和例外三个完整小节，不接触回归测试数据。"""
        super().__init__()
        self.audit = []
        self.build_id = str(uuid4())
        self.evidence_id = str(uuid4())
        self.catalog = {
            self.build_id: [
                {
                    "chunk_id": "1" * 64,
                    "text_hash": hashlib.sha256(SCOPE_TEXT.encode()).hexdigest(),
                    "vector_hash": "3" * 64,
                },
                {
                    "chunk_id": "4" * 64,
                    "text_hash": hashlib.sha256(TEXT.encode()).hexdigest(),
                    "vector_hash": "6" * 64,
                },
                {
                    "chunk_id": "a" * 64,
                    "text_hash": hashlib.sha256(EXCEPTION_TEXT.encode()).hexdigest(),
                    "vector_hash": "c" * 64,
                },
            ]
        }
        self.scope = {
            "tenantId": "1",
            "companyId": "4",
            "caseId": "501",
            "modelId": "2",
            "modelCode": "W20",
            "toolProfile": KNOWLEDGE_PROFILE,
            "basisHash": "a" * 64,
            "validatedAt": NOW,
            "indexProfile": "KB_BAILIAN_HYBRID_V2",
            "indexConfig": index_config("KB_BAILIAN_HYBRID_V2"),
            "manifest": [
                {
                    "documentId": "11",
                    "versionId": "12",
                    "versionNo": 1,
                    "buildId": self.build_id,
                    "ownerCompanyId": "4",
                    "documentCode": "W20-REFUND",
                    "title": "W20退款处理指引",
                    "purpose": "SERVICE_EXPLANATION",
                    "audience": "SERVICE_DESK",
                    "sourceHash": "7" * 64,
                    "normalizedHash": "8" * 64,
                    "chunkCount": 3,
                    "chunkManifestHash": "9" * 64,
                    "indexProfile": "KB_BAILIAN_HYBRID_V2",
                    "shareControlVersion": None,
                }
            ],
        }
        hashed = {
            key: self.scope[key]
            for key in (
                "tenantId",
                "companyId",
                "modelId",
                "toolProfile",
                "manifest",
                "indexConfig",
                "indexProfile",
            )
        }
        hashed.update(
            hashContract="KNOWLEDGE_SCOPE_V1",
            audience="SERVICE_DESK",
            purposes=["MATERIAL_GUIDE", "SERVICE_EXPLANATION"],
        )
        self.scope["knowledgeScopeHash"] = digest(hashed)
        self.knowledge_fact = {
            "evidenceId": self.evidence_id,
            "sourceKind": "KNOWLEDGE_CHUNK",
            "value": TEXT,
            "allowedUsages": ["CASE_GUIDANCE"],
            "startsMidSentence": False,
            "endsMidSentence": False,
            "reference": {
                "documentId": "11",
                "versionId": "12",
                "buildId": self.build_id,
                "versionNo": 1,
                "title": "W20退款处理指引",
                "headingPath": "退款处理中",
                "chunkId": "4" * 64,
                "sectionNo": 2,
                "startLine": 5,
                "endLine": 5,
                "sourceHash": "7" * 64,
                "textHash": hashlib.sha256(TEXT.encode()).hexdigest(),
            },
        }
        # 最高分候选仅说明适用范围；真正回答问题的是第二节，第三节保留限制条件。
        scope_fact = copy.deepcopy(self.knowledge_fact)
        scope_fact.update(evidenceId=str(uuid4()), value=SCOPE_TEXT)
        scope_fact["reference"].update(
            chunkId="1" * 64,
            sectionNo=1,
            headingPath="适用范围",
            startLine=3,
            endLine=3,
            textHash=hashlib.sha256(SCOPE_TEXT.encode()).hexdigest(),
        )
        exception_fact = copy.deepcopy(self.knowledge_fact)
        exception_fact.update(evidenceId=str(uuid4()), value=EXCEPTION_TEXT)
        exception_fact["reference"].update(
            chunkId="a" * 64,
            sectionNo=3,
            headingPath="结果不明的例外",
            startLine=7,
            endLine=7,
            textHash=hashlib.sha256(EXCEPTION_TEXT.encode()).hexdigest(),
        )
        self.knowledge_facts = [scope_fact, self.knowledge_fact, exception_fact]
        self.changed_field = None
        self.change_on_validation = 1
        self.validation_count = 0
        self.deny_candidates = False
        self.wrong_candidate = None
        self.section_status = "FOUND"
        self.section_statuses = []

    def handle(self, request):
        """参数: 经过真实客户端构造的请求。返回: 固定单案许可或指定失败，不伪造检索成功。"""
        path = request.url.path
        body = json.loads(request.content)
        if path.endswith("/agent-authorizations"):
            self.grant_override["toolProfile"] = body["toolProfile"]
        if path.endswith("/scopes"):
            self.calls.append((path, body))
            self.audit.append("java-scope")
            assert body["runId"] == self.run_id and body["expectedBasisHash"] == "a" * 64
            return httpx.Response(200, json={"code": "SUCCESS", "data": self.scope})
        knowledge_check = path.endswith("/validate-basis") and "expectedKnowledgeScopeHash" in body
        if path.endswith("/validations") or knowledge_check:
            self.calls.append((path, body))
            assert body["runId"] == self.run_id
            assert body["expectedBasisHash"] == "a" * 64
            assert body["expectedKnowledgeScopeHash"] == self.scope["knowledgeScopeHash"]
            data = {
                "basisHash": "a" * 64,
                "knowledgeScopeHash": self.scope["knowledgeScopeHash"],
                "projectionVersion": PROFILE,
                "validatedAt": NOW,
            }
            if knowledge_check:
                self.audit.append("java-both-hashes")
                self.validation_count += 1
                if self.changed_field and self.validation_count >= self.change_on_validation:
                    data[self.changed_field] = "f" * 64
            else:
                self.audit.append("java-candidates")
                data["allowedCandidates"] = [] if self.deny_candidates else body["candidates"]
            return httpx.Response(200, json={"code": "SUCCESS", "data": data})
        return super().handle(request)


class LocalKnowledgeIO(KnowledgeIO):
    """保留真实Java和候选校验，只替换外部Embedding与LangChain的网络连接。"""

    def __init__(self, java, http):
        """参数: Java场景与内存HTTP连接。返回: 无；候选直接由测试资料准备，不依赖全量索引扫描。"""
        super().__init__(SimpleNamespace(), "http://java-test", "service-secret", http, None, None)
        self.java = java
        self.records = []
        self.text_by_chunk = {}
        for fact in java.knowledge_facts:
            self.text_by_chunk[fact["reference"]["chunkId"]] = fact["value"]
        for version in java.scope["manifest"]:
            for chunk in java.catalog.get(version["buildId"], []):
                self.records.append(
                    {
                        "tenant_id": int(java.scope["tenantId"]),
                        "model_id": int(java.scope["modelId"]),
                        "document_version_id": int(version["versionId"]),
                        "build_id": version["buildId"],
                        "purpose": version["purpose"],
                        "audience": version["audience"],
                        "text_hash": chunk["text_hash"],
                        "chunk_id": chunk["chunk_id"],
                    }
                )

    async def verify(self, profile, records):
        """参数: 索引配置与全量记录。返回: 无；离线同步查询不应再次扫描全部Milvus记录。"""
        pytest.fail("同步知识检索不应重新扫描全部Milvus片段与向量")

    async def check_collection_ready(self, profile):
        """参数: 固定索引配置。返回: 无；隔离真实SDK，保留实际的检索函数。"""
        assert profile == "KB_BAILIAN_HYBRID_V2"

    def _store(self, profile, route="dense"):
        """参数: 固定索引和路线。返回: 提供LangChain查询方法的替身，不连接真实Milvus。"""
        assert profile == "KB_BAILIAN_HYBRID_V2"
        assert route in {"dense", "keyword"}
        return LocalLangChainStore(self)

    async def embed(self, profile, texts, *, query=False):
        """参数: 模型协议和去个人标识后的问题。返回: 合法1536维向量与用量，不请求百炼。"""
        self.java.audit.append("embedding")
        assert query and profile == "KB_BAILIAN_HYBRID_V2" and texts[0].startswith("型号：W20。")
        assert "501" not in texts[0] and "login-secret" not in texts[0]
        return {"vectors": [[1.0] + [0.0] * 1535], "inputTokens": 11}


class LocalLangChainStore:
    """只替换LangChain实际网络查询，候选归属和原文摘要仍交给真实代码检查。"""

    def __init__(self, io):
        """参数: 本测试的知识连接。返回: 无；持有测试资料和调用审计。"""
        self.io = io

    def similarity_search_with_score_by_vector(self, vector, **options):
        """参数: 问题向量和实际过滤参数。返回: LangChain标准的Document与分数组合。"""
        self.io.java.audit.append("milvus")
        assert vector == [1.0] + [0.0] * 1535
        assert options["filter_params"]["builds"] == [self.io.java.build_id]
        assert options["filter_params"]["tenant"] == 1
        matches = []
        for number, record in enumerate(self.io.records):
            metadata = dict(record)
            text = self.io.text_by_chunk[record["chunk_id"]]
            if number == 0 and getattr(self.io.java, "changed_text_route", None) == "dense":
                text = "索引中被替换的正文。"
                metadata["text_hash"] = hashlib.sha256(text.encode()).hexdigest()
            if number == 0 and self.io.java.wrong_candidate:
                field = self.io.java.wrong_candidate
                metadata[field] = "f" * 64 if field == "chunk_id" else str(uuid4())
            matches.append((Document(page_content=text, metadata=metadata), 0.95 - number * 0.1))
        return matches

    def similarity_search_with_score(self, query, **options):
        """参数: 问题文字和同一权限过滤。返回: 独立BM25候选，保留故障与空命中的区别。"""
        self.io.java.audit.append("bm25")
        assert query and "login-secret" not in query
        assert options["filter_params"]["builds"] == [self.io.java.build_id]
        assert options["filter_params"]["tenant"] == 1
        if getattr(self.io.java, "bm25_error", False):
            raise AppError("KNOWLEDGE_INDEX_UNAVAILABLE", "关键词索引不可用", 503)
        if getattr(self.io.java, "bm25_empty", False):
            return []
        matches = []
        for number, record in enumerate(self.io.records):
            metadata = dict(record)
            text = self.io.text_by_chunk[record["chunk_id"]]
            if number == 0 and getattr(self.io.java, "changed_text_route", None) == "keyword":
                text = "索引中被替换的正文。"
                metadata["text_hash"] = hashlib.sha256(text.encode()).hexdigest()
            if number == 0 and getattr(self.io.java, "wrong_bm25_candidate", False):
                metadata["build_id"] = str(uuid4())
            matches.append((Document(page_content=text, metadata=metadata), 7.0 - number))
        return matches


class KnowledgeModel(ScriptedModel):
    """先沿用事实调查，再根据测试问题选择是否补查资料，最后提交可核对的分区报告。"""

    def __init__(self, java, queries, mutation=None):
        """参数: 业务场景、模型计划的检索词和可选错误草稿。返回: 无；准备受控模型轮次。"""
        super().__init__(java)
        self.queries = queries
        self.report_mutation = mutation
        self.bound_names = set()
        self.received_messages = []

    def bind_tools(self, tools, **kwargs):
        """参数: 图实际开放的工具。返回: 当前模型，保留工具名便于验证默认不会开放知识入口。"""
        self.bound_names = {item["function"]["name"] for item in tools}
        return self

    async def ainvoke(self, messages):
        """参数: 已查询事实和工具回执。返回: 下一次只读查询或知识与事实分开的候选报告。"""
        self.messages = copy.deepcopy(messages)
        self.received_messages.append(copy.deepcopy(messages))
        self.scenario.audit.append("model")
        knowledge_messages = [
            item
            for item in messages
            if isinstance(item, ToolMessage) and item.name == "search_knowledge"
        ]
        # 原事实测试模型只理解Java字段，所以不给它喂知识块；真实调查图仍保存完整对话。
        fact_messages = [item for item in messages if item not in knowledge_messages]
        fact_count = sum(isinstance(item, ToolMessage) for item in fact_messages)
        if fact_count < 2:
            return await super().ainvoke(fact_messages)
        if len(knowledge_messages) < len(self.queries):
            arguments = self.queries[len(knowledge_messages)]
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_knowledge",
                        "args": arguments,
                        "id": str(uuid4()),
                        "type": "tool_call",
                    }
                ],
            )
        answer = await super().ainvoke(fact_messages)
        candidate = json.loads(answer.content)
        if knowledge_messages:
            receipt = json.loads(knowledge_messages[-1].content)
            rule = next(item for item in receipt["facts"] if item["value"] == TEXT)
            candidate["knowledge"] = {
                "knowledgeStatus": "SUPPORTED_DRAFT",
                "guidance": [
                    {
                        "adviceDraft": "先核对原渠道结果，再向客户说明当前进度。",
                        "evidenceId": rule["evidenceId"],
                        "quote": TEXT,
                    }
                ],
                "knowledgeMissingReason": "",
            }
        if self.report_mutation:
            self.report_mutation(candidate)
        self.messages = copy.deepcopy(messages)
        return AIMessage(content=json.dumps(candidate, ensure_ascii=False))


def patch_storage(monkeypatch, java):
    """参数: pytest替换工具与场景。返回: 无；只代替实际存储，保留检索主线和授权检查顺序。"""

    async def read_catalog(store, scope):
        """参数: 只读存储和Java目录。返回: 按已批准buildId定位的元数据，不返回片段正文。"""
        java.audit.append("pg-catalog")
        assert store == "read-only-test-store" and scope == java.scope
        return copy.deepcopy(java.catalog)

    async def read_original(store, run, scope, catalog, candidates):
        """参数: 完成候选授权的片段。返回: 该命中所在完整小节，用审计确认先授权再读取原文。"""
        java.audit.append("pg-original")
        assert java.audit[-2] == "java-candidates"
        assert [item["chunk_id"] for item in candidates] == ["1" * 64, "4" * 64, "a" * 64]
        assert run["case_id"] == "501" and scope == java.scope and catalog == java.catalog
        status = java.section_statuses.pop(0) if java.section_statuses else java.section_status
        return status, copy.deepcopy(java.knowledge_facts)

    monkeypatch.setattr(investigation_search, "read_catalog", read_catalog)
    monkeypatch.setattr(investigation_search, "load_matching_sections", read_original)


async def run_knowledge(monkeypatch, *, include=True, queries=None, java=None, mutation=None):
    """参数: 本案选择、查询计划和错误模拟。返回: 真实七步主线结果、外部调用记录和模型消息。"""
    java = java or KnowledgeScenario()
    model = KnowledgeModel(
        java, queries if queries is not None else [{"query": "W20退款处理中如何解释"}], mutation
    )
    patch_storage(monkeypatch, java)
    settings = InvestigationSettings(_env_file=None, ai_service_token=SecretStr("service-secret"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(java.handle)) as http:
        result = await investigate(
            InvestigationRequest(
                caseId="501",
                question="退款进度怎样，按指引该如何向客户解释？",
                includeKnowledge=include,
            ),
            "Bearer login-secret.signature",
            "4",
            "trace-knowledge-test",
            {
                "http": http,
                "settings": settings,
                "model": model,
                "modelName": "unit-test-only",
                "modelTimeout": 1,
                "store": "read-only-test-store",
                "knowledge": LocalKnowledgeIO(java, http),
            },
        )
    return result, java, model


async def test_unchecked_does_not_authorize_or_offer_knowledge(monkeypatch):
    """参数: 外部替换工具。返回: 无；未勾选时只查业务事实，不能因环境已启用就偷偷检索。"""
    result, java, model = await run_knowledge(monkeypatch, include=False, queries=[])
    assert result["knowledge"] is None and "search_knowledge" not in model.bound_names
    assert not any("agent-knowledge" in path for path, _ in java.calls)
    assert "embedding" not in java.audit
    grant = next(body for path, body in java.calls if path.endswith("/agent-authorizations"))
    assert grant["toolProfile"] == PROFILE


async def test_checked_model_can_finish_without_search(monkeypatch):
    """参数: 外部替换工具。返回: 无；允许资料查询不等于每题强制RAG，仍核验完整知识摘要。"""
    result, java, model = await run_knowledge(monkeypatch, queries=[])
    assert "search_knowledge" in model.bound_names
    assert result["knowledge"]["knowledgeStatus"] == "NOT_USED"
    assert java.audit[0] == "java-scope" and "embedding" not in java.audit
    assert java.validation_count == 1


async def test_model_searches_then_cites_original_in_separate_report(monkeypatch):
    """参数: 外部替换工具。返回: 无；验证完整取证顺序及原文、业务事实各自的来源边界。"""
    result, java, model = await run_knowledge(monkeypatch)
    assert result["report"]["progressCode"] == "REFUND_PENDING"
    assert result["knowledge"]["knowledgeStatus"] == "SUPPORTED_DRAFT"
    citation = result["knowledge"]["citations"][0]
    assert citation["quote"] == TEXT and citation["versionId"] == "12"
    assert citation["buildId"] == java.build_id and citation["chunkId"] == "4" * 64
    sequence = [
        item for item in java.audit if item not in ("model", "java-both-hashes", "java-scope")
    ]
    assert sequence == [
        "pg-catalog",
        "embedding",
        "milvus",
        "bm25",
        "java-candidates",
        "pg-original",
    ]
    retrieval = result["knowledge"]["retrievals"][0]
    assert retrieval["hitChunkIds"] == ["1" * 64, "4" * 64, "a" * 64]
    assert retrieval["returnedChunkIds"] == ["1" * 64, "4" * 64, "a" * 64]
    # 已读取原文：交给模型之前及发布之前都复核；未读知识时不增加前者。
    assert java.validation_count == 2
    assert java.evidence_id not in result["report"]["evidenceIds"]
    assert "grantId" not in str(model.messages) and "service-secret" not in str(model.messages)


async def test_scope_ranked_first_does_not_hide_rules_and_exceptions(monkeypatch):
    """参数: 外部替换工具。返回: 无；前3名完整小节共同送入模型，防止只读适用范围就停止调查。"""
    result, java, model = await run_knowledge(monkeypatch)
    messages = [
        item
        for item in model.messages
        if isinstance(item, ToolMessage) and item.name == "search_knowledge"
    ]
    facts = json.loads(messages[-1].content)["facts"]
    assert [item["value"] for item in facts] == [SCOPE_TEXT, TEXT, EXCEPTION_TEXT]
    assert [item["reference"]["sectionNo"] for item in facts] == [1, 2, 3]
    assert all(not item["startsMidSentence"] and not item["endsMidSentence"] for item in facts)
    citation = result["knowledge"]["citations"][0]
    assert citation["quote"] == TEXT and citation["evidenceId"] == java.evidence_id
    assert result["knowledge"]["knowledgeStatus"] == "SUPPORTED_DRAFT"


@pytest.mark.parametrize("change", ["quote", "evidenceId"])
async def test_forged_quote_or_unretrieved_evidence_is_rejected(monkeypatch, change):
    """参数: 引文或证据号错误。返回: 无；模型不能创造一句不存在的原文或引用另一轮资料。"""

    def mutate(candidate):
        """参数: 合格草稿。返回: 无；只修改一处来源以验证精确失败原因。"""
        candidate["knowledge"]["guidance"][0][change] = (
            "退款已经成功，可以再次发起退款。" if change == "quote" else str(uuid4())
        )

    with pytest.raises(AppError) as failed:
        await run_knowledge(monkeypatch, mutation=mutate)
    assert failed.value.code == (
        "KNOWLEDGE_QUOTE_INVALID" if change == "quote" else "UNKNOWN_KNOWLEDGE_EVIDENCE"
    )


async def test_knowledge_evidence_cannot_support_refund_success(monkeypatch):
    """参数: 外部替换工具。返回: 无；政策说明属于知识引文，绝不等同于本案渠道付款事实。"""
    java = KnowledgeScenario()

    def mutate(candidate):
        """参数: 模型草稿。返回: 无；故意用知识证据代替资金依据，检查事实层是否阻止发布。"""
        candidate["confirmedFacts"][-1] = {
            "claimType": "REFUND_SUCCEEDED",
            "evidenceIds": [java.evidence_id],
        }
        candidate["evidenceIds"].append(java.evidence_id)

    with pytest.raises(AppError) as failed:
        await run_knowledge(monkeypatch, java=java, mutation=mutate)
    assert failed.value.code == "REPORT_REFERENCE_INVALID"


@pytest.mark.parametrize("field", ["build_id", "chunk_id"])
async def test_milvus_cannot_return_other_build_or_chunk(monkeypatch, field):
    """参数: 被替换的Milvus来源字段。返回: 无；错构建和错片段均在取原文之前停止。"""
    java = KnowledgeScenario()
    java.wrong_candidate = field
    with pytest.raises(AppError) as failed:
        await run_knowledge(monkeypatch, java=java)
    # 不同构建在Milvus许可检查时拒绝；同构建的陌生片段在PG目录核对时拒绝。
    expected_code = (
        "KNOWLEDGE_SEARCH_INVALID" if field == "build_id" else "KNOWLEDGE_CANDIDATE_INVALID"
    )
    assert failed.value.code == expected_code
    assert "pg-original" not in java.audit


async def test_java_candidate_denial_prevents_postgres_original_read(monkeypatch):
    """参数: 外部替换工具。返回: 无；向量命中不等于获准读取，Java拒绝后不读取原文。"""
    java = KnowledgeScenario()
    java.deny_candidates = True
    with pytest.raises(AppError) as failed:
        await run_knowledge(monkeypatch, java=java)
    assert failed.value.code == "KNOWLEDGE_CANDIDATE_DENIED"
    assert "pg-original" not in java.audit


@pytest.mark.parametrize("route", ["dense", "keyword"])
async def test_candidate_text_hash_still_matches_postgres_catalog(monkeypatch, route):
    """参数: 正文被替换的路线。返回: 无；省去全量扫描后，实际命中的正文摘要仍须与PG目录一致。"""
    java = KnowledgeScenario()
    java.changed_text_route = route
    with pytest.raises(AppError) as failed:
        await run_knowledge(monkeypatch, java=java)
    assert failed.value.code == "KNOWLEDGE_CANDIDATE_INVALID"
    assert java.audit.count("embedding") == 1
    assert "java-candidates" not in java.audit
    assert "pg-original" not in java.audit


@pytest.mark.parametrize("field", ["basisHash", "knowledgeScopeHash"])
async def test_either_hash_changed_before_publication_rejects_report(monkeypatch, field):
    """参数: 变化的是业务依据还是已发布资料。返回: 无；模型已经完成也不得发布过期结果。"""
    java = KnowledgeScenario()
    java.changed_field = field
    with pytest.raises(AppError) as failed:
        await run_knowledge(monkeypatch, java=java)
    assert failed.value.code == "KNOWLEDGE_SCOPE_CHANGED"
    assert java.validation_count == 1 and "pg-original" in java.audit


@pytest.mark.parametrize(
    "arguments",
    [
        {"query": "退款指引", "tenantId": "2"},
        {"query": "退款指引", "buildId": str(uuid4())},
        {"query": "客户电话13800138000退款如何处理"},
        {"query": "订单号：CHANNEL-7788"},
        {"query": "姓名：张三，退款进度"},
        {"query": "user@example.com退款查询"},
    ],
)
async def test_scope_override_or_customer_identifier_never_reaches_embedding(
    monkeypatch, arguments
):
    """参数: 越权字段或药店标识检索词。返回: 无；校验发生在PG、Embedding和Milvus之前。"""
    java = KnowledgeScenario()
    with pytest.raises(AppError) as failed:
        await run_knowledge(monkeypatch, java=java, queries=[arguments])
    assert failed.value.code == "KNOWLEDGE_QUERY_INVALID"
    assert "pg-catalog" not in java.audit and "embedding" not in java.audit


async def test_two_searches_allowed_and_third_stops_before_cost(monkeypatch):
    """参数: 外部替换工具。返回: 无；Agent可以补查一次，第三个新问题不继续调用向量平台。"""
    queries = [{"query": "退款处理中指引"}, {"query": "退款失败时需要什么资料"}]
    result, java, _ = await run_knowledge(monkeypatch, queries=queries)
    assert len(result["knowledge"]["retrievals"]) == 2 and java.audit.count("embedding") == 2
    java = KnowledgeScenario()
    with pytest.raises(AppError) as failed:
        await run_knowledge(
            monkeypatch, java=java, queries=[*queries, {"query": "是否还有其他例外"}]
        )
    assert failed.value.code == "KNOWLEDGE_BUDGET_EXCEEDED"
    assert java.audit.count("embedding") == 2


async def test_repeated_search_reuses_receipt_without_reembedding(monkeypatch):
    """参数: 外部替换工具。返回: 无；同轮重复词复用已核回执，但发布前仍重新检查双摘要。"""
    result, java, _ = await run_knowledge(monkeypatch, queries=[{"query": "退款指引"}] * 2)
    assert java.audit.count("embedding") == 1
    assert len(result["knowledge"]["retrievals"]) == 1
    assert any(item.get("reused") for item in result["toolCalls"])


async def test_empty_permission_skips_paid_search_and_candidate_authorization(monkeypatch):
    """参数: 本地目录替身。返回: 无；没有获准资料时不付费、不查全库，也不申请候选正文。"""
    java = KnowledgeScenario()
    java.scope["manifest"] = []
    state = {
        "knowledgeScope": java.scope,
        "knowledgeRun": {"run_id": str(uuid4())},
        "knowledgeCache": {},
        "knowledgeReceipts": [],
        "retrievals": [],
        "toolCalls": [],
        "toolCount": 0,
    }

    async def empty_catalog(store, permission):
        """参数: 连接占位和空许可。返回: 空目录；不需要真实PostgreSQL。"""
        assert permission["manifest"] == []
        java.audit.append("pg-catalog")
        return {}

    monkeypatch.setattr(investigation_search, "read_catalog", empty_catalog)
    async with httpx.AsyncClient(transport=httpx.MockTransport(java.handle)) as http:
        result = await investigation_search.search_for_investigation(
            {"query": "W20寄修材料指引"},
            state,
            {
                "includeKnowledge": True,
                "maxToolCalls": 4,
                "runId": str(uuid4()),
                "knowledge": LocalKnowledgeIO(java, http),
                "store": "read-only-test-store",
            },
        )
    assert result["retrievalStatus"] == "NO_AUTHORIZED_DOCUMENT" and result["facts"] == []
    assert java.audit == ["pg-catalog"] and java.calls == []
    trace = state["retrievals"][0]
    assert trace["inputTokens"] == 0 and trace["buildIds"] == []
    assert trace["denseHits"] == trace["keywordHits"] == trace["fusedCandidates"] == []


async def test_postgres_catalog_failure_stops_before_paid_calls(monkeypatch):
    """参数: 数据库断开替身。返回: 无；目录无法确认时转业务错误，不能继续Embedding或查正文。"""
    from app.knowledge.search_store import read_catalog

    java = KnowledgeScenario()
    state = {
        "knowledgeScope": java.scope,
        "knowledgeCache": {},
        "knowledgeReceipts": [],
        "retrievals": [],
        "toolCalls": [],
        "toolCount": 0,
    }

    class UnavailableStore:
        """保留真实目录SQL方法，仅让它建立连接时失败。"""

        def connect(self):
            """参数: 无。返回: 无；模拟连接失败，使实际SQL边界负责转换异常。"""
            java.audit.append("pg-catalog")
            raise psycopg.OperationalError("test database connection unavailable")

    monkeypatch.setattr(investigation_search, "read_catalog", read_catalog)
    async with httpx.AsyncClient(transport=httpx.MockTransport(java.handle)) as http:
        with pytest.raises(AppError) as failed:
            await investigation_search.search_for_investigation(
                {"query": "W20寄修材料指引"},
                state,
                {
                    "includeKnowledge": True,
                    "maxToolCalls": 4,
                    "runId": str(uuid4()),
                    "knowledge": LocalKnowledgeIO(java, http),
                    "store": UnavailableStore(),
                },
            )
    assert failed.value.code == "KNOWLEDGE_STORE_UNAVAILABLE"
    assert isinstance(failed.value.__cause__, psycopg.OperationalError)
    assert java.audit == ["pg-catalog"] and java.calls == []
    assert state["knowledgeCache"] == {} and state["knowledgeReceipts"] == []
    assert state["retrievals"] == [] and state["toolCalls"] == []


async def test_mixed_index_permission_is_rejected_before_storage_or_embedding(monkeypatch):
    """参数: 混合版本许可。返回: 无；不能静默删去旧索引资料，必须在任何付费调用前停止。"""
    java = KnowledgeScenario()
    java.scope["manifest"].append(
        {
            **java.scope["manifest"][0],
            "buildId": str(uuid4()),
            "indexProfile": "KB_BAILIAN_V1",
        }
    )
    state = {
        "knowledgeScope": java.scope,
        "knowledgeCache": {},
        "knowledgeReceipts": [],
        "retrievals": [],
        "toolCalls": [],
        "toolCount": 0,
    }

    async def forbidden_catalog(store, permission):
        """参数: 连接和许可。返回: 无；旧配置必须在进入数据库之前被拒绝。"""
        pytest.fail("混合许可尚未就绪时不应查询PostgreSQL")

    monkeypatch.setattr(investigation_search, "read_catalog", forbidden_catalog)
    async with httpx.AsyncClient(transport=httpx.MockTransport(java.handle)) as http:
        with pytest.raises(AppError) as failed:
            await investigation_search.search_for_investigation(
                {"query": "W20寄修材料指引"},
                state,
                {
                    "includeKnowledge": True,
                    "maxToolCalls": 4,
                    "runId": str(uuid4()),
                    "knowledge": LocalKnowledgeIO(java, http),
                    "store": "read-only-test-store",
                },
            )
    assert failed.value.code == "KNOWLEDGE_HYBRID_NOT_READY"
    assert java.audit == [] and java.calls == []
    assert state["retrievals"] == [] and state["knowledgeReceipts"] == []


async def test_two_searches_send_original_once_and_preserve_tool_pairs(monkeypatch):
    """参数: 外部替换工具。返回: 无；实际模型第二次读知识时原文去重，工具请求与回执仍完整配对。"""
    result, _, model = await run_knowledge(
        monkeypatch, queries=[{"query": "退款中的处理规则"}, {"query": "退款结果不明的限制"}]
    )
    messages = model.received_messages[-1]
    knowledge_messages = [
        item
        for item in messages
        if isinstance(item, ToolMessage) and item.name == "search_knowledge"
    ]
    assert len(knowledge_messages) == 2
    old = json.loads(knowledge_messages[0].content)
    latest = json.loads(knowledge_messages[1].content)
    assert old["receiptKind"] == "MERGED_KNOWLEDGE_HISTORY" and old["facts"] == []
    assert [item["value"] for item in latest["facts"]] == [SCOPE_TEXT, TEXT, EXCEPTION_TEXT]
    assert sum(item.content.count(TEXT) for item in knowledge_messages) == 1
    # 不删除AIMessage或ToolMessage，确保每个工具调用仍收到编号相同的回执。
    calls = [call for item in messages if isinstance(item, AIMessage) for call in item.tool_calls]
    receipts = [item for item in messages if isinstance(item, ToolMessage)]
    assert [call["id"] for call in calls] == [item.tool_call_id for item in receipts]
    assert [call["name"] for call in calls] == [item.name for item in receipts]
    assert result["knowledge"]["knowledgeStatus"] == "SUPPORTED_DRAFT"


async def test_condensed_history_keeps_first_search_context_gap(monkeypatch):
    """参数: 外部替换工具。返回: 无；首轮整节超限、次轮正常命中时，累计回执仍保留不足标记。"""
    java = KnowledgeScenario()
    java.section_statuses = ["CONTEXT_INSUFFICIENT", "FOUND"]

    def explain_gap(candidate):
        """参数: 已检索两轮的候选报告。返回: 无；按模型实际读到的缺口交付待补资料说明。"""
        candidate["knowledge"]["knowledgeStatus"] = "INSUFFICIENT"
        candidate["knowledge"]["knowledgeMissingReason"] = "首轮发现的完整小节超限，需要核对原件。"

    result, _, model = await run_knowledge(
        monkeypatch,
        java=java,
        queries=[{"query": "退款中的处理规则"}, {"query": "退款结果不明的限制"}],
        mutation=explain_gap,
    )
    messages = [
        item
        for item in model.received_messages[-1]
        if isinstance(item, ToolMessage) and item.name == "search_knowledge"
    ]
    assert json.loads(messages[0].content)["facts"] == []
    assert json.loads(messages[-1].content)["contextLimited"] is True
    assert result["knowledge"]["knowledgeStatus"] == "INSUFFICIENT"
    assert result["knowledge"]["knowledgeGap"]["code"] == "CONTEXT_INSUFFICIENT"
    assert [item["status"] for item in result["knowledge"]["retrievals"]] == [
        "CONTEXT_INSUFFICIENT",
        "FOUND",
    ]


async def test_incomplete_section_cannot_be_presented_as_supported(monkeypatch):
    """参数: 外部替换工具。返回: 无；整节超限仍只能说明不足，不能用前半句生成肯定解释。"""
    java = KnowledgeScenario()
    java.section_status = "CONTEXT_INSUFFICIENT"
    with pytest.raises(AppError) as failed:
        await run_knowledge(monkeypatch, java=java)
    assert failed.value.code == "KNOWLEDGE_CONTEXT_LIMIT"


@pytest.mark.parametrize("target", ["report", "claim"])
async def test_knowledge_uuid_cannot_be_mixed_into_business_references(monkeypatch, target):
    """参数: 注入位置。返回: 无；真实知识来源也不能放入业务E编号集合，禁止静默删除后放行。"""

    def mix_reference(candidate):
        """参数: 已有合法候选报告。返回: 无；把已获准知识UUID混入指定的业务引用位置。"""
        reference = candidate["knowledge"]["guidance"][0]["evidenceId"]
        if target == "report":
            candidate["evidenceIds"].append(reference)
        else:
            candidate["confirmedFacts"][0]["evidenceIds"].append(reference)

    with pytest.raises(AppError) as error:
        await run_knowledge(monkeypatch, mutation=mix_reference)
    assert error.value.code == "REPORT_REFERENCE_INVALID"


async def test_two_routes_keep_raw_scores_and_rrf_contributions(monkeypatch):
    """参数: 外部替换工具。返回: 无；证明回执来自两路实际召回，融合只使用名次。"""
    result, _, _ = await run_knowledge(monkeypatch)
    trace = result["knowledge"]["retrievals"][0]
    assert trace["retrievalMode"] == "DENSE_BM25_RRF_V1" and trace["rrfK"] == 60
    assert trace["denseHits"][0]["score"] == 0.95
    assert trace["keywordHits"][0]["score"] == 7.0
    assert trace["fusedCandidates"][0]["rrfScore"] == pytest.approx(2 / 61)
    assert trace["fusedCandidates"][0]["denseRank"] == 1
    assert trace["fusedCandidates"][0]["keywordRank"] == 1


async def test_keyword_empty_is_normal_but_failure_is_not_hidden(monkeypatch):
    """参数: 外部替换工具。返回: 无；正常无关键词命中可以融合，一路故障不能伪装成无命中。"""
    java = KnowledgeScenario()
    java.bm25_empty = True
    result, _, _ = await run_knowledge(monkeypatch, java=java)
    trace = result["knowledge"]["retrievals"][0]
    assert trace["keywordHits"] == [] and trace["denseHits"]
    assert trace["fusedCandidates"][0]["keywordRank"] is None
    assert trace["fusedCandidates"][0]["rrfScore"] == pytest.approx(1 / 61)
    java = KnowledgeScenario()
    java.bm25_error = True
    with pytest.raises(AppError) as failed:
        await run_knowledge(monkeypatch, java=java)
    assert failed.value.code == "KNOWLEDGE_INDEX_UNAVAILABLE"
    assert "pg-original" not in java.audit


async def test_bm25_candidate_outside_scope_is_rejected_before_plaintext(monkeypatch):
    """参数: 外部替换工具。返回: 无；关键词路与向量路拥有相同的候选边界校验。"""
    java = KnowledgeScenario()
    java.wrong_bm25_candidate = True
    with pytest.raises(AppError):
        await run_knowledge(monkeypatch, java=java)
    assert "pg-original" not in java.audit


def test_rrf_uses_identity_ranks_and_one_vote_per_route():
    """参数: 无。返回: 无；检查跨路交集、重复候选和不同build中相同chunk的身份。"""

    def hit(build, chunk, score):
        """参数: 构建、片段、原始分。返回: 仅供RRF纯函数使用的最小候选。"""
        return {"build_id": build, "chunk_id": chunk, "score": score}

    dense = [hit("b", "c1", 0.9), hit("b", "c2", 0.8), hit("b", "c2", 0.8), hit("b", "c3", 0.7)]
    keyword = [hit("b", "c2", 50), hit("b", "c4", 20), hit("b", "c1", 10)]
    fused = investigation_search.fuse_rrf(dense, keyword)
    assert [row["chunk_id"] for row in fused] == ["c2", "c1", "c4", "c3"]
    assert fused[0]["rrf_score"] == pytest.approx(1 / 62 + 1 / 61)
    assert fused[0]["dense_rank"] == 2 and fused[0]["keyword_rank"] == 1
    different_builds = investigation_search.fuse_rrf([hit("b1", "c1", 0.9)], [hit("b2", "c1", 20)])
    assert len(different_builds) == 2


def test_internal_build_requests_accept_frozen_hybrid_profile():
    """参数: 无。返回: 无；防止Java送审的新协议在AI入口被旧Literal白名单拒绝。"""
    from app.knowledge.build_api import BuildRequest

    request = BuildRequest(
        buildId=str(uuid4()),
        documentId="11",
        versionId="12",
        sourceHash="a" * 64,
        indexProfile="KB_BAILIAN_HYBRID_V2",
    )
    assert request.indexProfile == "KB_BAILIAN_HYBRID_V2"


async def test_retrieval_response_keeps_real_sources_without_logging_private_content(
    monkeypatch, caplog
):
    """参数: 外部替身和日志捕获器。返回: 无；过程数据保留在正常响应里，不要求生产日志逐项展开。"""
    caplog.set_level("INFO", logger="ai16.investigation")
    query = "W20寄修前需要准备哪些材料"
    result, java, _ = await run_knowledge(monkeypatch, queries=[{"query": query}])
    trace = result["knowledge"]["retrievals"][0]
    expected_ids = ["1" * 64, "4" * 64, "a" * 64]
    for key in ("denseHits", "keywordHits", "fusedCandidates"):
        assert [row["chunkId"] for row in trace[key]] == expected_ids
        assert all(row["buildId"] == java.build_id for row in trace[key])
    assert trace["returnedChunkIds"] == expected_ids
    assert trace["inputTokens"] == 11
    # 精简日志不影响页面原文；正文仍只能通过经过授权的正常响应返回。
    for private_value in (
        query,
        TEXT,
        SCOPE_TEXT,
        EXCEPTION_TEXT,
        "login-secret",
        "service-secret",
    ):
        assert private_value not in caplog.text


@pytest.mark.parametrize("failure", ["java-denied", "bm25-failed"])
async def test_failed_retrieval_does_not_log_successful_original_location(
    monkeypatch, caplog, failure
):
    """参数: 两种外部失败。返回: 无；未真正读取原文时不能打印仿佛已取得依据的成功定位。"""
    caplog.set_level("INFO", logger="ai16.investigation")
    java = KnowledgeScenario()
    if failure == "java-denied":
        java.deny_candidates = True
    else:
        java.bm25_error = True

    with pytest.raises(AppError):
        await run_knowledge(monkeypatch, java=java)
    assert "pg-original" not in java.audit
    assert not any("原文定位" in record.getMessage() for record in caplog.records)


async def test_cached_query_reuses_actual_candidates_and_original_sources(monkeypatch):
    """参数: 两次相同检索词。返回: 无；复用缓存不再次付费、查Milvus或生成第二份检索轨迹。"""
    result, java, _ = await run_knowledge(monkeypatch, queries=[{"query": "退款指引"}] * 2)
    assert java.audit.count("embedding") == 1
    assert java.audit.count("milvus") == java.audit.count("bm25") == 1
    assert java.audit.count("pg-original") == 1
    assert len(result["knowledge"]["retrievals"]) == 1
    assert result["knowledge"]["citations"][0]["quote"] == TEXT


async def test_embedding_failure_stops_search_and_success_recording(monkeypatch, caplog):
    """参数: Embedding故障替身。返回: 无；问题向量未取得时不能继续双路查询或登记成功回执。"""
    caplog.set_level("INFO", logger="ai16.investigation")
    java = KnowledgeScenario()

    async def failed_embedding(self, profile, texts, *, query=False):
        """参数: 固定配置和问题。返回: 无；只模拟向量服务故障，不进行真实模型请求。"""
        self.java.audit.append("embedding")
        raise AppError("EMBEDDING_UNAVAILABLE", "测试向量服务暂时不可用", 503)

    def forbidden_success_record(*args):
        """参数: 待保存的回执。返回: 无；失败路径若登记成功，立即使本测试失败。"""
        pytest.fail("问题向量尚未生成，不能登记成功检索结果")

    monkeypatch.setattr(LocalKnowledgeIO, "embed", failed_embedding)
    monkeypatch.setattr(investigation_search, "record_search_result", forbidden_success_record)
    with pytest.raises(AppError) as failed:
        await run_knowledge(monkeypatch, java=java)
    assert failed.value.code == "EMBEDDING_UNAVAILABLE"
    assert java.audit.count("embedding") == 1
    for following_step in ("milvus", "bm25", "java-candidates", "pg-original"):
        assert following_step not in java.audit
    assert not any("原文定位" in record.getMessage() for record in caplog.records)
