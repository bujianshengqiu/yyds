"""两轮知识检索的证据、费用和恢复边界；外部平台均使用确定性替身。"""

import asyncio
import base64
import json
import secrets
import sys
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from pydantic import SecretStr

from app.errors import AppError
from app.knowledge.answer import check_next_query, investigate_knowledge, view_knowledge
from app.knowledge.answer_rules import Guidance, merge_retrievals, verify_guidance
from app.knowledge.search_store import check_embedding_budget, search_receipt
from app.knowledge.settings import index_config
from app.persistence.checkpoints import for_run
from app.schemas.run import CreateRunRequest
from tests.test_knowledge_answer import (
    GUIDE,
    LINE,
    AccessJava,
    SampleKnowledgeIO,
    SampleModel,
    queued_knowledge,
    seed_published_guide,
)
from tests.test_graph_case_brief import BASIS
from tests.test_investigation_storage import employee, expire_lease

SECOND_LINE = "若药品周围有洒落，请勿靠近拍摄并联系人工客服。"
TWO_SECTIONS = GUIDE + "\n## 安全例外\n\n" + SECOND_LINE + "\n"


class TwoRoundModel(SampleModel):
    """先查拍摄方式，再主动查安全例外，最后同时引用两轮取到的原句。"""

    def __init__(self, *, duplicate=False, third_query=False, cite_both=True):
        """参数: 是否请求重复或超限检索、是否同时引用两轮。返回: 无，初始化确定性模型。"""
        self.calls = 0
        self.duplicate = duplicate
        self.third_query = third_query
        self.cite_both = cite_both
        self.history_sizes = []

    async def ainvoke(self, messages):
        """参数: 含成对工具回执的真实模型消息。返回: 两次不同检索或一份可验证的报告。"""
        self.calls += 1
        results = [msg for msg in messages if isinstance(msg, ToolMessage)]
        self.history_sizes.append(len(results))
        if self.calls == 2 or (self.calls == 3 and self.third_query):
            query = "W20 拍摄安全例外"
            if self.duplicate:
                query = "  w20   外盒标签反光需要补拍什么？  "
            if self.calls == 3:
                query = "W20 第三个检索"
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": f"search-{self.calls}",
                        "name": "search_knowledge",
                        "args": {"query": query},
                        "type": "tool_call",
                    }
                ],
                usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            )
        reply = await super().ainvoke(messages)
        if self.calls == 3 and self.cite_both:
            fact = json.loads(results[1].content)["facts"][0]
            reply.tool_calls[0]["args"]["guidance"].append(
                {
                    "adviceDraft": "积水时请人工协助。",
                    "quote": SECOND_LINE,
                    "evidenceId": fact["evidenceId"],
                }
            )
        return reply


class TwoRoundIO(SampleKnowledgeIO):
    """每个索引空间独立返回第一或第二节，检索调用不会把另一空间的向量混进来。"""

    def __init__(self, scope):
        """参数: 固定资料范围。返回: 无，初始化各索引空间的候选与查询次数。"""
        super().__init__(scope)
        self.by_profile = {}
        self.query_counts = {}

    async def verify(self, profile, records):
        """参数: 一个已发布构建的全量目录。返回: 无，记住本次索引空间确实包含的片段。"""
        self.by_profile[profile] = records

    async def search(self, profile, vector, scope):
        """参数: 指定空间的查询向量和冻结范围。返回: 第一轮命中拍摄，第二轮命中安全例外。"""
        self.searches += 1
        number = self.query_counts.get(profile, 0)
        self.query_counts[profile] = number + 1
        records = self.by_profile[profile]
        return [{**records[min(number, len(records) - 1)], "score": 0.9}]


def runtime_for(store, scope, model=None):
    """参数: 测试存储、范围和可选模型。返回: 使用真实图与账本、外部服务替身的运行环境。"""
    return SimpleNamespace(
        store=store,
        model=model or TwoRoundModel(),
        knowledge_io=TwoRoundIO(scope),
        business=AccessJava(),
        checkpoint_key=SecretStr(base64.b64encode(secrets.token_bytes(32)).decode()),
    )


@pytest.mark.integration
async def test_two_rounds_keep_first_and_second_citations(store):
    """参数: 独立测试库。返回: 无，两轮证据都能点开，查看不再调用模型或向量平台。"""
    runtime = runtime_for(store, seed_published_guide(store, TWO_SECTIONS))
    run = await queued_knowledge(store)
    await investigate_knowledge(runtime, run)
    done = await store.owned(run["run_id"], employee())
    assert done["status"] == "SUCCEEDED"
    assert done["max_model_calls"] == 7 and done["model_call_count"] == 5
    assert runtime.model.history_sizes == [0, 1, 2]
    receipt = await search_receipt(store, run["run_id"])
    assert receipt["retrievalCount"] == 2 and len(receipt["facts"]) == 2
    report = (await view_knowledge(runtime, done, "Bearer staff", "view"))["report"]
    assert {item["quote"] for item in report["citations"]} == {LINE, SECOND_LINE}
    for citation in report["citations"]:
        detail = await view_knowledge(
            runtime, done, "Bearer staff", "view", "evidence", citation["evidenceId"]
        )
        assert citation["quote"] in detail["value"]
    assert runtime.knowledge_io.embeddings == runtime.knowledge_io.searches == 2
    assert runtime.model.calls == 3


@pytest.mark.integration
async def test_two_profiles_two_rounds_fit_seven_model_calls(store):
    """参数: 测试库。返回: 无，两轮各查两种向量空间，四次 embedding 加三次决策恰好封顶。"""
    scope = seed_published_guide(store, TWO_SECTIONS)
    other = seed_published_guide(
        store, TWO_SECTIONS, profile="KB_TEXT_V1", document_id="21", version_id="22"
    )
    scope["manifest"].extend(other["manifest"])
    runtime = runtime_for(store, scope, TwoRoundModel(cite_both=False))
    run = await queued_knowledge(store)
    await investigate_knowledge(runtime, run)
    done = await store.owned(run["run_id"], employee())
    assert done["status"] == "SUCCEEDED" and done["model_call_count"] == 7
    assert runtime.knowledge_io.embeddings == runtime.knowledge_io.searches == 4
    assert set(runtime.knowledge_io.query_counts.values()) == {2}


@pytest.mark.integration
@pytest.mark.parametrize(
    "duplicate,expected", [(True, "KNOWLEDGE_QUERY_REPEATED"), (False, "KNOWLEDGE_QUERY_LIMIT")]
)
async def test_repeated_or_third_query_is_not_sent(store, duplicate, expected):
    """参数: 测试库、重复或超限模式。返回: 无，非法检索只结算模型回复，不外发新向量请求。"""
    model = TwoRoundModel(duplicate=duplicate, third_query=not duplicate)
    runtime = runtime_for(store, seed_published_guide(store, TWO_SECTIONS), model)
    run = await queued_knowledge(store)
    with pytest.raises(AppError) as failed:
        await investigate_knowledge(runtime, run)
    assert failed.value.code == expected
    assert runtime.knowledge_io.embeddings == (1 if duplicate else 2)
    assert (await store.owned(run["run_id"], employee()))["report_ciphertext"] is None


@pytest.mark.integration
@pytest.mark.parametrize("when", ["before", "after"])
async def test_scope_change_around_second_query_stops_report(store, when):
    """参数: 范围变更发生在第二轮外发前或后。返回: 无，不允许换范围补查或发布旧引用。"""
    runtime = runtime_for(store, seed_published_guide(store, TWO_SECTIONS))
    original = runtime.knowledge_io.validate_basis

    async def validate(run, scope_hash):
        """参数: 冻结范围。返回: 测试中按指定边界模拟 Java 已换发布版本。"""
        ready = runtime.model.calls >= 2 if when == "before" else runtime.knowledge_io.searches >= 2
        if ready:
            raise AppError("KNOWLEDGE_SCOPE_CHANGED", "资料版本已变化", 409)
        return await original(run, scope_hash)

    runtime.knowledge_io.validate_basis = validate
    run = await queued_knowledge(store)
    with pytest.raises(AppError, match="资料版本已变化"):
        await investigate_knowledge(runtime, run)
    assert runtime.knowledge_io.embeddings == (1 if when == "before" else 2)
    assert (await store.owned(run["run_id"], employee()))["report_ciphertext"] is None


@pytest.mark.integration
def test_resume_after_second_receipt_does_not_pay_again(store):
    """参数: 测试库。返回: 无，第二轮已保存时从决策节点恢复，仍只产生原来的两次向量费。"""
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(resume_second_receipt(store), loop_factory=factory)


async def resume_second_receipt(store):
    """参数: 独立测试库。返回: 无，模拟收到第二次工具回执后进程退出再接手。"""
    runtime = runtime_for(store, seed_published_guide(store, TWO_SECTIONS))
    original = runtime.knowledge_io.validate_basis
    checks_after_second = 0

    async def stop_once(run, scope_hash):
        """参数: 当前任务与范围。返回: 原核验回执；第二轮保存后仅中断一次。"""
        nonlocal checks_after_second
        if runtime.knowledge_io.searches == 2:
            checks_after_second += 1
            if checks_after_second == 2:
                raise ConnectionError("第二轮保存后退出")
        return await original(run, scope_hash)

    runtime.knowledge_io.validate_basis = stop_once
    first = await queued_knowledge(store)
    async with for_run(runtime, first) as saver:
        with pytest.raises(ConnectionError, match="保存后退出"):
            await investigate_knowledge(runtime, first, checkpointer=saver)
    expire_lease(store, first)
    assert await store.recover_one() == 1
    second = await store.claim("replacement", first["run_id"])
    async with for_run(runtime, second) as saver:
        await investigate_knowledge(runtime, second, checkpointer=saver)
    assert runtime.knowledge_io.embeddings == runtime.knowledge_io.searches == 2
    assert runtime.model.calls == 3
    assert (await store.owned(first["run_id"], employee()))["status"] == "SUCCEEDED"


@pytest.mark.integration
async def test_frozen_budget_does_not_change_with_deployment_setting(store):
    """参数: 测试库。返回: 无，普通案件保留原预算，新知识任务独立冻结，旧任务不会被提额。"""
    run = await queued_knowledge(store)
    store.knowledge_max_model_calls = 3
    assert (await store.owned(run["run_id"], employee()))["max_model_calls"] == 7
    ordinary, _ = await store.create(
        employee(),
        CreateRunRequest(requestId=uuid4(), caseId="38", question="普通案件核查"),
        {"provider": "test"},
        "trace",
    )
    assert ordinary["max_model_calls"] == store.max_model_calls == 6
    other, _ = await store.create(
        employee(),
        CreateRunRequest(
            requestId=uuid4(), caseId="38", question="新知识核查", taskMode="CASE_KNOWLEDGE"
        ),
        {"provider": "test"},
        "trace",
        knowledge_enabled=True,
    )
    assert other["max_model_calls"] == 3


@pytest.mark.integration
@pytest.mark.parametrize("version,limit", [("ai16-knowledge-v1", 2), ("ai16-knowledge-v2", 4)])
async def test_embedding_limit_uses_frozen_version(store, version, limit):
    """参数: 测试库、旧新图版本及其固定上限。返回: 无，第 N+1 次向量外发前被专用预算阻止。"""
    run = await queued_knowledge(store)
    with store.connect() as db:
        db.execute(
            "UPDATE run SET graph_version=%s,basis_hash=%s WHERE run_id=%s",
            (version, BASIS, run["run_id"]),
        )
    for _ in range(limit):
        operation = uuid4()
        await check_embedding_budget(store, run, operation, 10)
        attempt, _ = await store.start_call(
            run, "MODEL", "knowledge-embedding", operation, BASIS, 10
        )
        await store.record_model_reply(run, attempt, {}, usage={"total_tokens": 1})
        await check_embedding_budget(store, run, operation, 10)
    with pytest.raises(AppError) as failed:
        await check_embedding_budget(store, run, uuid4(), 10)
    assert failed.value.code == "KNOWLEDGE_BUDGET_EXCEEDED"


def one_fact(number, *, section=1, section_count=1):
    """参数: 证据序号和派生小节号。返回: 用于累计上下文的最小真实回执形状。"""
    return {
        "evidenceId": str(number),
        "sourceKind": "KNOWLEDGE_CHUNK",
        "allowedUsages": ["CASE_GUIDANCE"],
        "startsMidSentence": False,
        "endsMidSentence": False,
        "value": f"原句{number}。",
        "reference": {
            "buildId": "build",
            "chunkId": f"chunk-{number}",
            "sectionNo": section,
            "sectionChunkCount": section_count,
            "title": "指引",
            "headingPath": "同名标题",
        },
    }


def receipt(facts, *, matched=None):
    """参数: 一轮实际证据。返回: 固定双摘要的成功检索回执。"""
    return {
        "complete": True,
        "basisHash": "basis",
        "knowledgeScopeHash": "scope",
        "facts": facts,
        "matchedChunks": [
            {"buildId": fact["reference"]["buildId"], "chunkId": fact["reference"]["chunkId"]}
            for fact in (facts if matched is None else matched)
        ],
        "retrievalStatus": "FOUND",
        "observedAt": "now",
    }


def test_cumulative_context_keeps_available_chunks_and_deduplicates():
    """参数: 无。返回: 无，重复回执不增加上下文，同名不同节独立，超限逐块保留并报告不足。"""
    first = one_fact(1)
    later = [one_fact(2, section=2, section_count=2), one_fact(3, section=2, section_count=2)]
    config = {**index_config("KB_BAILIAN_V1"), "maxContextChunks": 2}
    result = merge_retrievals([receipt([first]), receipt([first, *later])], config)
    assert result["facts"] == [first, later[0]] and result["contextLimited"]
    all_saved = merge_retrievals([receipt([first]), receipt([first, *later])])
    assert all_saved["facts"] == [first, *later]
    changed = deepcopy(first)
    changed["value"] = "被替换"
    with pytest.raises(AppError, match="发生变化"):
        merge_retrievals([receipt([first]), receipt([changed])])
    wrong_scope = {**receipt([first]), "knowledgeScopeHash": "another"}
    with pytest.raises(AppError, match="同一份"):
        merge_retrievals([receipt([first]), wrong_scope])


def test_cumulative_context_reserves_later_matches_before_earlier_supplements():
    """参数: 无。返回: 无，后轮命中先于前轮补充块占用预算，最终展示仍保持输入原文顺序。"""
    first_section = [one_fact(number, section_count=4) for number in range(1, 5)]
    second_hit = one_fact(5, section=2)
    receipts = [
        receipt(first_section, matched=[first_section[0]]),
        receipt([first_section[3], second_hit], matched=[first_section[3], second_hit]),
    ]
    original = deepcopy(receipts)
    result = merge_retrievals(receipts, index_config("KB_BAILIAN_V1"))
    assert result["facts"] == [first_section[0], first_section[1], first_section[3], second_hit]
    assert result["contextLimited"] is True
    assert receipts == original


def test_cumulative_context_skips_oversized_match_and_keeps_later_small_match():
    """参数: 无。返回: 无，累计token限额拒绝大块后仍尝试后续命中，不丢掉能够引用的小块。"""
    too_large = one_fact(1)
    too_large["value"] = "拍照说明。" * 70
    later = one_fact(2, section=2)
    config = {**index_config("KB_BAILIAN_V1"), "maxContextTokens": 100}
    result = merge_retrievals([receipt([too_large]), receipt([later])], config)
    assert result["facts"] == [later]
    assert result["contextLimited"] is True


def test_same_chunk_keeps_stable_reference_when_later_query_adds_section_context():
    """参数: 无。返回: 无，整节块数是稳定出处，后轮补到原文不会被误判为同一证据发生变化。"""
    first, second = [one_fact(number, section_count=2) for number in [1, 2]]
    partial = {
        **receipt([first]),
        "contextLimited": True,
        "retrievalStatus": "CONTEXT_INSUFFICIENT",
    }
    complete = receipt([deepcopy(first), second], matched=[second])
    result = merge_retrievals([partial, complete], index_config("KB_BAILIAN_V1"))
    assert result["facts"] == [first, second]
    assert result["contextLimited"] is True


def test_partial_context_still_allows_verified_quote_under_insufficient_status():
    """参数: 无。返回: 无，部分原文可逐字引用，但不能宣称完整依据，也不能放松句界校验。"""
    fact = one_fact(1, section_count=5)
    fact.update(evidenceId=str(uuid4()), value="未受理前不得寄回药品。")
    saved = {**receipt([fact]), "contextLimited": True, "retrievalStatus": "CONTEXT_INSUFFICIENT"}
    scope = {"basisHash": "basis", "knowledgeScopeHash": "scope"}
    guidance = Guidance(
        adviceDraft="请先确认是否已受理。", evidenceId=fact["evidenceId"], quote=fact["value"]
    )
    draft = SimpleNamespace(
        knowledgeStatus="INSUFFICIENT", guidance=[guidance], knowledgeMissingReason=""
    )
    result = verify_guidance(draft, saved, scope)
    assert result["citations"][0]["quote"] == fact["value"]
    assert result["knowledgeGap"]["code"] == "CONTEXT_INSUFFICIENT"
    draft.knowledgeStatus = "SUPPORTED_DRAFT"
    with pytest.raises(AppError) as unsupported:
        verify_guidance(draft, saved, scope)
    assert unsupported.value.code == "KNOWLEDGE_CONTEXT_LIMIT"
    draft.knowledgeStatus = "INSUFFICIENT"
    guidance.quote = "得寄回设备。"
    with pytest.raises(AppError) as invalid_quote:
        verify_guidance(draft, saved, scope)
    assert invalid_quote.value.code == "KNOWLEDGE_QUOTE_INVALID"


def test_query_normalization_and_limit_are_checked_before_io():
    """参数: 无。返回: 无，大小写和空白变化不成为一次新检索，第三轮也不能执行。"""
    history = [{"call": {"id": "first", "args": {"query": "W20 安全  例外"}}}]
    with pytest.raises(AppError) as duplicate:
        check_next_query({"id": "second", "args": {"query": " w20  安全 例外 "}}, history)
    assert duplicate.value.code == "KNOWLEDGE_QUERY_REPEATED"
    with pytest.raises(AppError) as exceeded:
        check_next_query({"id": "third", "args": {"query": "其他"}}, history * 2)
    assert exceeded.value.code == "KNOWLEDGE_QUERY_LIMIT"


@pytest.mark.parametrize("historical_first", [True, False])
def test_historical_receipt_can_gain_verified_section_count(historical_first):
    """参数: 历史回执先后顺序。返回: 补充稳定目录信息不改变原文身份，真实篡改仍拒绝。"""
    historical = one_fact(1)
    current = deepcopy(historical)
    current["reference"]["sectionChunkCount"] = 1
    ordered = [historical, current] if historical_first else [current, historical]
    combined = merge_retrievals([receipt([fact]) for fact in ordered])
    assert combined["facts"] == [current]
    changed_count = deepcopy(current)
    changed_count["reference"]["sectionChunkCount"] = 2
    with pytest.raises(AppError, match="发生变化"):
        merge_retrievals([receipt([current]), receipt([changed_count])])
    changed_text = deepcopy(current)
    changed_text["value"] = "不同原文。"
    with pytest.raises(AppError, match="发生变化"):
        merge_retrievals([receipt([historical]), receipt([changed_text])])


def test_context_limit_requires_explicit_insufficient_result():
    """参数: 无。返回: 无，放不下完整小节时必须明确不足，不能靠第一轮原句发布充分结论。"""
    saved = {**receipt([]), "contextLimited": True}
    scope = {"basisHash": "basis", "knowledgeScopeHash": "scope"}
    draft = SimpleNamespace(knowledgeStatus="SUPPORTED_DRAFT")
    with pytest.raises(AppError) as failed:
        verify_guidance(draft, saved, scope)
    assert failed.value.code == "KNOWLEDGE_CONTEXT_LIMIT"
    draft = SimpleNamespace(knowledgeStatus="INSUFFICIENT", guidance=[], knowledgeMissingReason="")
    result = verify_guidance(draft, saved, scope)
    assert result["knowledgeGap"]["code"] == "CONTEXT_INSUFFICIENT"


@pytest.mark.parametrize("earlier_status", ["FOUND", "CONTEXT_INSUFFICIENT"])
def test_later_found_cannot_clear_previous_context_limit(earlier_status):
    """参数: 早轮部分命中或整节放不下。返回: 无，后轮新命中保留引用，但不能抹去已知缺口。"""
    first = receipt([one_fact(1)] if earlier_status == "FOUND" else [])
    first["retrievalStatus"] = earlier_status
    if earlier_status == "FOUND":
        first["contextLimited"] = True
    later = receipt([one_fact(2, section=2)])
    combined = merge_retrievals([first, later], index_config("KB_BAILIAN_V1"))
    assert combined["contextLimited"] is True
    assert combined["facts"] == [*first["facts"], *later["facts"]]
    assert combined["retrievalStatus"] == "FOUND"
    assert merge_retrievals([first, later])["contextLimited"] is True
    scope = {"basisHash": "basis", "knowledgeScopeHash": "scope"}
    with pytest.raises(AppError) as failed:
        verify_guidance(SimpleNamespace(knowledgeStatus="SUPPORTED_DRAFT"), combined, scope)
    assert failed.value.code == "KNOWLEDGE_CONTEXT_LIMIT"
    draft = SimpleNamespace(knowledgeStatus="INSUFFICIENT", guidance=[], knowledgeMissingReason="")
    assert verify_guidance(draft, combined, scope)["knowledgeGap"]["code"] == "CONTEXT_INSUFFICIENT"
