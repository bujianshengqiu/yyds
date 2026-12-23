"""使用真实 PostgreSQL、LangGraph 和三份业务回执，完整验证 W20 提问、报告、原文与撤回。"""

import asyncio
import base64
import json
import secrets
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from app.errors import AppError
from app.knowledge.answer import investigate_knowledge, view_knowledge
from app.knowledge.answer_rules import KnowledgeQuery, complete_quote
from app.knowledge.parser import chunk_manifest, parse_document, text_hash
from app.knowledge.search import check_candidates
from app.knowledge.search_store import search_receipt
from app.knowledge.settings import digest, index_config
from app.knowledge.vectors import EmbeddingError
from app.persistence.checkpoints import for_run
from app.schemas.run import CreateRunRequest
from tests.test_graph_case_brief import BASIS, TIME, OfflineJava, case_receipt
from tests.test_investigation_storage import employee, expire_lease

LINE = "若外盒标签照片反光，请关闭闪光灯并从侧面补拍。"
GUIDE = "# W20 资料指引\n\n## 标签拍摄\n\n" + LINE + "\n若无法安全靠近设备，请先联系客服。\n"


def seed_published_guide(
    store, guide=GUIDE, *, profile="KB_BAILIAN_V1", document_id="11", version_id="12"
):
    """参数: 测试数据库。返回: 与 SQL 构建、片段和密文逐项对应的 Java 已发布授权清单。"""
    build_id = str(uuid4())
    raw = guide.encode()
    source = {
        "buildId": build_id,
        "tenantId": "1",
        "documentId": document_id,
        "versionId": version_id,
        "ownerCompanyId": "4",
        "documentCode": "W20-PHOTO",
        "title": "W20 标签补拍指引",
        "purpose": "MATERIAL_GUIDE",
        "audience": "SERVICE_DESK",
        "versionNo": 1,
        "modelId": "2",
        "modelCode": "W20",
        "mediaType": "text/markdown",
        "sourceHash": text_hash(guide),
        "sourceSize": len(raw),
        "indexProfile": profile,
        "indexConfig": index_config(profile),
    }
    document, chunks = parse_document(raw, source)
    for row in chunks:
        row["vector_hash"] = "e" * 64
    manifest_hash = chunk_manifest(chunks, source, text_hash(document))
    with store.connect() as db:
        db.execute(
            """INSERT INTO knowledge_build(build_id,tenant_id,version_id,task_hash,source,status,
                    normalized_ciphertext,normalized_hash,chunk_count,manifest_hash)
                    VALUES(%s,'1',%s,%s,%s,'READY',%s,%s,%s,%s)""",
            (
                build_id,
                version_id,
                digest(source),
                Jsonb(source),
                store.encrypt(document, f"{build_id}:normalized"),
                text_hash(document),
                len(chunks),
                manifest_hash,
            ),
        )
        for row in chunks:
            db.execute(
                """INSERT INTO knowledge_chunk(build_id,chunk_id,chunk_no,heading_path,locator,
                       text_hash,embedding_input_hash,token_count,text_ciphertext,vector_ciphertext,vector_hash)
                       VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    build_id,
                    row["chunk_id"],
                    row["chunk_no"],
                    row["heading_path"],
                    Jsonb(row["locator"]),
                    row["text_hash"],
                    row["embedding_input_hash"],
                    row["token_count"],
                    store.encrypt(row["text"], f"{build_id}:chunk:{row['chunk_id']}"),
                    store.encrypt([1.0], "test-vector"),
                    row["vector_hash"],
                ),
            )
    ref = {
        k: source[k]
        for k in (
            "buildId",
            "documentId",
            "versionId",
            "ownerCompanyId",
            "documentCode",
            "title",
            "purpose",
            "audience",
            "versionNo",
            "sourceHash",
            "indexProfile",
        )
    }
    ref.update(
        chunkCount=len(chunks),
        normalizedHash=text_hash(document),
        chunkManifestHash=manifest_hash,
        shareControlVersion=None,
    )
    return {
        "knowledgeScopeHash": "b" * 64,
        "basisHash": BASIS,
        "modelCode": "W20",
        "modelId": "2",
        "caseId": "38",
        "companyId": "4",
        "tenantId": "1",
        "toolProfile": "CASE_KNOWLEDGE_V1",
        "validatedAt": TIME,
        "indexProfile": source["indexProfile"],
        "indexConfig": source["indexConfig"],
        "manifest": [ref],
    }


class SampleKnowledgeIO:
    """代替外部付费平台和 Java；原文、引用、编排、加密、计量都使用正式代码。"""

    def __init__(self, scope):
        """参数: 测试许可。返回: 无，记录向量调用次数以及候选版本是否验权。"""
        self.manifest = scope
        self.records = []
        self.searches = 0
        self.embeddings = 0
        self.unknown = False
        self.revoked = False

    async def scope(self, run):
        """参数: 任务。返回: Java 模拟的本案许可。"""
        assert run["case_id"] == self.manifest["caseId"]
        return self.manifest

    async def validate_basis(self, run, scope_hash):
        """参数: 任务与授权摘要。返回: 本次核验时间。"""
        return {
            "basisHash": BASIS,
            "knowledgeScopeHash": scope_hash,
            "validatedAt": TIME,
            "projectionVersion": "CASE_BRIEF_V1",
        }

    async def verify(self, profile, records):
        """参数: 本组索引配置和获准的目录。返回: 无，保存本例 Milvus 要返回的片段元数据。"""
        self.records = records

    async def embed(self, profile, inputs, *, query=False):
        """参数: 向量引擎和检索问题。返回: 单次受控查询向量，也可模拟收费回执丢失。"""
        assert query
        self.embeddings += 1
        if self.unknown:
            raise EmbeddingError("QUERY_EMBEDDING_UNKNOWN", "测试中断", unknown=True)
        return {
            "vectors": [[1.0]],
            "vectorHashes": ["e" * 64],
            "inputTokens": 4,
            "providerId": "sandbox-query",
        }

    async def search(self, profile, vector, scope):
        """参数: 范围和向量。返回: 只有片段元数据，无原文；真实正文必须按片段号回库取。"""
        self.searches += 1
        return [{**self.records[0], "score": 0.9}]

    async def validate_candidates(self, run, scope_hash, refs):
        """参数: 候选版本。返回: 本次检索允许的版本。"""
        return {
            "basisHash": BASIS,
            "knowledgeScopeHash": scope_hash,
            "validatedAt": TIME,
            "allowedCandidates": refs,
        }

    async def view(self, run, authorization, scope_hash, refs):
        """参数: 当前员工及引用。返回: 模拟撤回后的查看结果。"""
        return {"freshness": "STALE" if self.revoked else "CURRENT", "allowedReferences": refs}


class AccessJava(OfflineJava):
    """真实图使用的只读回执，以及报告查看时获准的具体字段。"""

    async def view(self, run_id, case, company, authorization, basis, trace):
        """参数: 本人查看范围。返回: 本次事实所需的全部字段许可。"""
        fields = [
            {k: f[k] for k in ("sourceKey", "fieldPath")}
            for tool in ("case-context", "case-blockers")
            for f in case_receipt(tool)["facts"]
        ]
        return {
            **employee(),
            "runId": str(run_id),
            "caseId": case,
            "freshness": "CURRENT",
            "basisHash": basis,
            "allowedFields": fields,
        }


class SampleModel:
    """走真实的工具选择和结构化报告协议，避免测试产生费用。"""

    metadata = {"fixed_reservation_tokens": 128}

    def bind_tools(self, tools, *, tool_choice):
        """参数: 当前允许的检索和交卷工具。返回: 默认一次检索后交卷的测试调用器。"""
        names = [tool["function"]["name"] for tool in tools]
        self.tool = "CaseKnowledgeResult" if tool_choice == "required" else tool_choice
        assert self.tool in names
        return self

    async def ainvoke(self, messages):
        """参数: 交给模型的消息。返回: 第一轮检索请求，或基于刚收到的 E 短号和知识原句的报告。"""
        if self.tool == "search_knowledge":
            args = {"query": "W20 外盒标签反光需要补拍什么？"}
        else:
            packet = json.loads(messages[-1].content)
            material = json.loads(
                next(msg.content for msg in messages if isinstance(msg, ToolMessage))
            )
            fact = material["facts"][0] if material["facts"] else None
            labels = [label for label, parts in packet["facts"].items() if parts[0] == "REFUND:1"]
            args = {
                "summary": "退款状态待核实，照片的补拍方式请参考指引。",
                "requiresHuman": True,
                "observations": [
                    {
                        "code": "REFUND_UNKNOWN",
                        "explanation": "本案退款待确认",
                        "evidenceIds": labels,
                    }
                ],
                "nextActions": [
                    {
                        "actionCode": "CONTACT_FINANCE_FOR_REFUND_RECONCILIATION",
                        "ownerRole": "FINANCE_OPERATOR",
                        "reason": "请财务核对该笔原流水",
                        "evidenceIds": labels,
                    }
                ],
                "knowledgeStatus": (
                    "SUPPORTED_DRAFT"
                    if fact and not material.get("contextLimited")
                    else "INSUFFICIENT"
                ),
                "guidance": [
                    {
                        "adviceDraft": "请关闭闪光灯后从侧面补拍。",
                        "quote": LINE,
                        "evidenceId": fact["evidenceId"],
                    }
                ]
                if fact
                else [],
            }
        return AIMessage(
            content="",
            tool_calls=[{"name": self.tool, "args": args, "id": self.tool, "type": "tool_call"}],
            usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
        )


async def queued_knowledge(store):
    """参数: 测试库。返回: 已授予单案件知识权限并被领取的调查。"""
    body = CreateRunRequest(
        requestId=uuid4(),
        caseId="38",
        question="W20 标签反光要怎么补拍？",
        taskMode="CASE_KNOWLEDGE",
    )
    created, _ = await store.create(
        employee(),
        body,
        {"provider": "test", "maxOutputTokens": 300},
        "trace",
        knowledge_enabled=True,
    )
    await store.authorize(
        created["run_id"],
        {
            "grantId": str(uuid4()),
            "generation": 1,
            "expiresAt": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        },
    )
    return await store.claim("knowledge-worker")


@pytest.mark.integration
async def test_question_report_reference_and_withdrawal(store):
    """参数: 独立 schema。返回: 无，验证问题→模型选工具→Milvus 编号→SQL 原文→报告→撤回。"""
    io = SampleKnowledgeIO(seed_published_guide(store))
    runtime = SimpleNamespace(
        store=store, model=SampleModel(), business=AccessJava(), knowledge_io=io
    )
    run = await queued_knowledge(store)
    await investigate_knowledge(runtime, run)
    completed = await store.owned(run["run_id"], employee())
    assert completed["status"] == "SUCCEEDED" and completed["model_call_count"] == 3
    assert io.searches == io.embeddings == 1
    assert completed["used_tokens"] == 8 and completed["reserved_tokens"] == 0
    report = (await view_knowledge(runtime, completed, "Bearer test", "view"))["report"]
    citation = report["citations"][0]
    assert citation["quote"] == LINE and citation["headingPath"].endswith("标签拍摄")
    detail = await view_knowledge(
        runtime, completed, "Bearer test", "view", "evidence", citation["evidenceId"]
    )
    assert detail["reference"]["chunkId"] == citation["chunkId"] and LINE in detail["value"]
    io.revoked = True
    stale = await view_knowledge(runtime, completed, "Bearer test", "view")
    assert stale["status"] == "STALE" and stale["report"] is None
    with pytest.raises(AppError, match="变化"):
        await view_knowledge(
            runtime,
            await store.owned(run["run_id"], employee()),
            "Bearer test",
            "view",
            "evidence",
            citation["evidenceId"],
        )


@pytest.mark.integration
async def test_unknown_embedding_is_not_resent(store):
    """参数: 测试库。返回: 无，验证向量回执不明时不会再次付费且不可发布报告。"""
    io = SampleKnowledgeIO(seed_published_guide(store))
    io.unknown = True
    runtime = SimpleNamespace(
        store=store, model=SampleModel(), business=AccessJava(), knowledge_io=io
    )
    run = await queued_knowledge(store)
    with pytest.raises(AppError, match="中断"):
        await investigate_knowledge(runtime, run)
    with pytest.raises(AppError):
        await investigate_knowledge(runtime, run)
    assert io.embeddings == 1 and io.searches == 0
    row = await store.owned(run["run_id"], employee())
    assert row["used_tokens"] == 2 and row["reserved_tokens"] > 0
    with store.connect() as db:
        row = db.execute("SELECT status FROM attempt WHERE name='knowledge-embedding'").fetchone()
        assert row["status"] == "UNKNOWN"


def test_never_quote_only_half_a_negative_or_conditional_sentence():
    """参数: 无。返回: 无，确认不能在否定或前提之后截取半句作为依据。"""
    f = {"value": "若未审核，不得寄回药品。", "startsMidSentence": False, "endsMidSentence": False}
    assert complete_quote(f, f["value"]) and not complete_quote(f, "得寄回设备。")
    assert not complete_quote(
        {**f, "value": "得寄回设备。", "startsMidSentence": True}, "得寄回设备。"
    )


def test_reject_private_search_and_foreign_milvus_candidate():
    """参数: 无。返回: 无，拒绝客户手机号、额外范围和不在允许目录的命中项。"""
    with pytest.raises(ValueError):
        KnowledgeQuery(query="手机号：13812345678")
    with pytest.raises(ValueError):
        KnowledgeQuery.model_validate({"query": "批号", "tenantId": "2"})
    with pytest.raises(AppError):
        check_candidates([{"chunk_id": "foreign", "score": 1}], [])


@pytest.mark.integration
async def test_refresh_before_scope_freezes_does_not_cancel_running_investigation(store):
    """参数: 临时数据库。返回: 无，元数据专用 STALE 不使尚在取证的任务变成 STALE。"""
    io = SampleKnowledgeIO(seed_published_guide(store))
    run = await queued_knowledge(store)
    with store.connect() as db:
        db.execute("UPDATE run SET basis_hash=%s WHERE run_id=%s", (BASIS, run["run_id"]))
    run = await store.owned(run["run_id"], employee())
    io.revoked = True  # Java 在两个预期摘要为空的请求中也返回 STALE。
    runtime = SimpleNamespace(store=store, knowledge_io=io, business=AccessJava())
    assert (await view_knowledge(runtime, run, "Bearer test", "view"))["status"] == "RUNNING"
    with pytest.raises(AppError) as error:
        await view_knowledge(runtime, run, "Bearer test", "view", "evidence", str(uuid4()))
    assert error.value.status == 404
    assert (await store.owned(run["run_id"], employee()))["status"] == "RUNNING"


async def test_two_builds_in_one_index_each_get_a_complete_verification():
    """参数: 无。返回: 无，同一向量模型下两份授权手册分别校验，不把多个构建混作一个。"""
    from app.knowledge.search import verify_indexes

    scope = {"tenantId": "1", "modelId": "2"}
    entries = [
        {
            "buildId": str(uuid4()),
            "versionId": str(version),
            "purpose": "MATERIAL_GUIDE",
            "audience": "SERVICE_DESK",
            "indexProfile": "KB_BAILIAN_V1",
        }
        for version in (12, 13)
    ]
    catalog = {
        entry["buildId"]: [{"chunk_id": entry["versionId"], "vector_hash": "v", "text_hash": "t"}]
        for entry in entries
    }
    from unittest.mock import AsyncMock

    io = AsyncMock()
    records = await verify_indexes(io, scope, entries, catalog)
    assert [x["document_version_id"] for x in records] == [12, 13]
    assert [len(call.args[1]) for call in io.verify.await_args_list] == [1, 1]


@pytest.mark.integration
async def test_no_authorized_documents_is_an_insufficient_report_without_embedding(store):
    """参数: 测试库。返回: 无，权限清单为空仍能说明资料不足，不发查询向量或搜索 Milvus。"""
    manifest = seed_published_guide(store)
    manifest["manifest"] = []
    io = SampleKnowledgeIO(manifest)
    runtime = SimpleNamespace(
        store=store, model=SampleModel(), knowledge_io=io, business=AccessJava()
    )
    run = await queued_knowledge(store)
    await investigate_knowledge(runtime, run)
    receipt = await search_receipt(store, run["run_id"])
    assert receipt["retrievalStatus"] == "NO_AUTHORIZED_DOCUMENT" and not receipt["facts"]
    report = store.report(await store.owned(run["run_id"], employee()))
    assert report["knowledgeStatus"] == "INSUFFICIENT" and report["citations"] == []
    assert report["knowledgeGap"]["code"] == "NO_AUTHORIZED_DOCUMENT"
    assert report["knowledgeGap"]["detail"]
    assert io.searches == io.embeddings == 0


@pytest.mark.integration
@pytest.mark.parametrize("missing", ["postgres", "milvus"])
async def test_incomplete_index_is_an_error_before_embedding(store, missing):
    """参数: 片段缺失的位置。返回: 无，索引损坏须修复，不能告诉客服本案没有资料。"""
    from unittest.mock import AsyncMock

    io = SampleKnowledgeIO(seed_published_guide(store))
    if missing == "postgres":
        with store.connect() as db:
            db.execute(
                "DELETE FROM knowledge_chunk WHERE build_id=%s",
                (io.manifest["manifest"][0]["buildId"],),
            )
    else:
        io.verify = AsyncMock(
            side_effect=AppError("KNOWLEDGE_INDEX_INCOMPLETE", "Milvus 缺块", 503)
        )
    runtime = SimpleNamespace(
        store=store, model=SampleModel(), knowledge_io=io, business=AccessJava()
    )
    run = await queued_knowledge(store)
    with pytest.raises(AppError) as caught:
        await investigate_knowledge(runtime, run)
    assert caught.value.code in {"KNOWLEDGE_MANIFEST_MISMATCH", "KNOWLEDGE_INDEX_INCOMPLETE"}
    assert io.embeddings == 0 and io.searches == 0
    assert not await search_receipt(store, run["run_id"])


@pytest.mark.integration
@pytest.mark.parametrize("paragraphs", [2, 5])
async def test_section_expansion_keeps_exception_or_partial_sources(store, paragraphs):
    """参数: 同一节段数。返回: 无，短节保留末段例外，长节保留真实命中及邻块并明确依据不足。"""
    exception = "药品包装无法安全辨认时，暂缓拍摄。"
    # 每段约 360 字，按正式的 500 字上限，两段无法合进一个片段。
    pieces = [("测试说明。" * 70) for _ in range(paragraphs)]
    pieces[0] = LINE + pieces[0]
    pieces[-1] += exception
    guide = "# W20\n\n## 标签拍摄\n\n" + "\n\n".join(pieces)
    io = SampleKnowledgeIO(seed_published_guide(store, guide))
    runtime = SimpleNamespace(
        store=store, model=SampleModel(), knowledge_io=io, business=AccessJava()
    )
    run = await queued_knowledge(store)
    await investigate_knowledge(runtime, run)
    receipt = await search_receipt(store, run["run_id"])
    assert len(io.records) == paragraphs
    if paragraphs == 2:
        assert receipt["retrievalStatus"] == "FOUND" and len(receipt["facts"]) == 2
        assert receipt["facts"][-1]["value"].endswith(exception)
    else:
        assert receipt["contextLimited"] is True and len(receipt["facts"]) == 2
        assert LINE in receipt["facts"][0]["value"]
        assert exception not in "".join(fact["value"] for fact in receipt["facts"])
        assert {fact["reference"]["sectionChunkCount"] for fact in receipt["facts"]} == {5}
        report = store.report(await store.owned(run["run_id"], employee()))
        assert report["knowledgeStatus"] == "INSUFFICIENT"
        assert report["knowledgeGap"]["code"] == "CONTEXT_INSUFFICIENT"
        assert report["citations"][0]["quote"] == LINE
        assert report["citations"][0]["evidenceId"] == receipt["facts"][0]["evidenceId"]


@pytest.mark.integration
async def test_embedding_provider_charge_exceeds_budget_is_recorded_before_stop(store):
    """参数: 单案库。返回: 无，即使提供方报告超额，仍记录实付数并阻止继续搜索和生成答复。"""
    from unittest.mock import AsyncMock

    io = SampleKnowledgeIO(seed_published_guide(store))
    io.embed = AsyncMock(
        return_value={
            "vectors": [[1.0]],
            "vectorHashes": ["e" * 64],
            "inputTokens": 4200,
            "providerId": "meter",
        }
    )
    runtime = SimpleNamespace(
        store=store, model=SampleModel(), knowledge_io=io, business=AccessJava()
    )
    run = await queued_knowledge(store)
    with pytest.raises(AppError) as caught:
        await investigate_knowledge(runtime, run)
    assert caught.value.code == "KNOWLEDGE_BUDGET_EXCEEDED" and not io.searches
    bill = await store.owned(run["run_id"], employee())
    assert bill["used_tokens"] == 4202 and bill["reserved_tokens"] == 0


@pytest.mark.integration
def test_reclaimed_worker_continues_after_search_without_repaying(store):
    """参数: 测试库。返回: 无，用数据库加密检查点恢复到写报告节点，不重发已完成的搜索或向量调用。"""
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(reclaim_after_search(store), loop_factory=factory)


async def reclaim_after_search(store):
    """参数: 真实测试库。返回: 无，模拟 Worker 在检索成功后、答复模型外发前退出并被接手。"""
    io = SampleKnowledgeIO(seed_published_guide(store))
    runtime = SimpleNamespace(
        store=store,
        model=SampleModel(),
        knowledge_io=io,
        business=AccessJava(),
        checkpoint_key=SecretStr(base64.b64encode(secrets.token_bytes(32)).decode()),
    )
    original = io.validate_basis
    checks = 0

    async def stop_once(run, scope_hash):
        """参数: 任务与已冻结范围。返回: 实际核验；仅在写答复节点第一次运行时模拟进程退出。"""
        nonlocal checks
        checks += 1
        if checks == 4:
            raise ConnectionError("模拟在生成答复前进程退出")
        return await original(run, scope_hash)

    io.validate_basis = stop_once
    first = await queued_knowledge(store)
    async with for_run(runtime, first) as saver:
        with pytest.raises(ConnectionError, match="进程退出"):
            await investigate_knowledge(runtime, first, checkpointer=saver)
    assert io.searches == io.embeddings == 1
    expire_lease(store, first)
    assert await store.recover_one() == 1
    second = await store.claim("another-worker", first["run_id"])
    assert second["execution_epoch"] > first["execution_epoch"]
    async with for_run(runtime, second) as saver:
        await investigate_knowledge(runtime, second, checkpointer=saver)
    done = await store.owned(second["run_id"], employee())
    assert done["status"] == "SUCCEEDED" and done["used_tokens"] == 8
    assert io.searches == io.embeddings == 1


async def test_validate_every_authorized_profile_before_paying_for_first_query(monkeypatch):
    """参数: 两种向量模型的已发布资料。返回: 无，后一组缺块也须在任意计费调用之前停止。"""
    from unittest.mock import AsyncMock

    from app.knowledge import search

    io = SimpleNamespace(embed=AsyncMock())
    io.verify = AsyncMock(
        side_effect=[None, AppError("KNOWLEDGE_INDEX_INCOMPLETE", "第二组缺块", 503)]
    )
    versions = [
        {
            "indexProfile": name,
            "buildId": str(uuid4()),
            "versionId": str(n),
            "purpose": "MATERIAL_GUIDE",
            "audience": "SERVICE_DESK",
        }
        for n, name in enumerate(("KB_BAILIAN_V1", "KB_TEXT_V1"), 1)
    ]
    catalog = {
        v["buildId"]: [{"text_hash": "h", "chunk_id": v["versionId"], "vector_hash": "v"}]
        for v in versions
    }
    monkeypatch.setattr(search, "read_catalog", AsyncMock(return_value=catalog))
    with pytest.raises(AppError, match="第二组缺块"):
        await search.search_knowledge(
            SimpleNamespace(knowledge_io=io, store=object()),
            {},
            {"manifest": versions, "modelId": "2", "tenantId": "1"},
            "标签",
        )
    assert io.verify.await_count == 2
    io.embed.assert_not_called()
