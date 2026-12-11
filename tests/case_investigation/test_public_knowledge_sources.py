"""检索回读与页面可展开来源的边界：裁剪累计上下文时保留真实查询记录。"""

from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.knowledge.answer_rules import merge_retrievals
from app.knowledge.investigation_search import (
    record_search_result,
    search_for_investigation,
    validate_knowledge_report,
)
from app.knowledge.settings import index_config
from app.schemas.case_investigation import KnowledgeDraft
from app.services.case_investigation import build_response

NOW = "2026-11-30T00:00:00Z"


@pytest.mark.parametrize("reuse_second_query", [False, True])
async def test_public_sources_follow_final_context_without_changing_audit(reuse_second_query):
    """参数: 是否重复查询部分保留的小节。返回: 无；核对部分原文来源闭环与原始记录不变。"""
    # 1、第一轮读两片、第二轮读三片。各轮都未超限，但累计五片超过正式配置的四片上限。
    # 先保留两轮命中，再补剩余块；第二节可以保留两片，但必须明确上下文不足。
    build_id = str(uuid4())
    scope = {
        "basisHash": "a" * 64,
        "knowledgeScopeHash": "b" * 64,
        "indexConfig": index_config("KB_BAILIAN_HYBRID_V2"),
    }
    assert scope["indexConfig"]["maxContextChunks"] == 4
    business_call = {
        "toolName": "get_case_summary",
        "status": "SUCCEEDED",
        "reused": False,
        "observedAt": NOW,
        "durationMs": 1,
        "evidenceIds": ["E1"],
    }
    state = {
        "knowledgeScope": scope,
        "knowledgeCache": {},
        "knowledgeReceipts": [],
        "retrievals": [],
        "toolCalls": [deepcopy(business_call)],
        "toolCount": 1,
        "evidence": [{"evidenceId": "E1"}],
        "modelCalls": 3,
        "candidate": SimpleNamespace(
            knowledge=KnowledgeDraft(
                knowledgeStatus="INSUFFICIENT",
                guidance=[],
                knowledgeMissingReason="累计上下文只能保留部分原文，需要人工核对原件。",
            )
        ),
    }
    queries = ["退款处理规则", "退款结果不明时的限制条件"]
    receipts = []
    for section_no, chunk_count in enumerate([2, 3], start=1):
        facts = []
        for position in range(chunk_count):
            facts.append(
                {
                    "evidenceId": str(uuid4()),
                    "sourceKind": "KNOWLEDGE_CHUNK",
                    "allowedUsages": ["CASE_GUIDANCE"],
                    "value": "请先核对原渠道处理结果。",
                    "reference": {
                        "buildId": build_id,
                        "chunkId": f"section-{section_no}-{position}",
                        "sectionNo": section_no,
                        "sectionChunkCount": chunk_count,
                        "title": "退款指引",
                        "headingPath": f"处理规则第{section_no}节",
                    },
                }
            )
        receipt = {
            "complete": True,
            "basisHash": scope["basisHash"],
            "knowledgeScopeHash": scope["knowledgeScopeHash"],
            "observedAt": NOW,
            "retrievalStatus": "FOUND",
            "contextLimited": False,
            "facts": facts,
            "matchedChunks": [{"buildId": build_id, "chunkId": facts[0]["reference"]["chunkId"]}],
        }
        receipts.append(receipt)
        # 使用实际累计函数；这里不需要模型、数据库或真实Embedding，只验证回执的去向。
        record_search_result(
            state,
            receipt,
            {
                "query": queries[section_no - 1],
                "buildIds": [build_id],
                "denseHits": [],
                "keywordHits": [],
                "fusedCandidates": [],
                "inputTokens": 0,
                "denseDurationMs": 0,
                "keywordDurationMs": 0,
                "durationMs": 0,
            },
        )
        merged = merge_retrievals(state["knowledgeReceipts"], scope["indexConfig"])
    assert merged["contextLimited"] is True
    final_facts = [*receipts[0]["facts"], *receipts[1]["facts"][:2]]
    assert merged["facts"] == final_facts

    runtime = {
        "runId": str(uuid4()),
        "caseId": "52",
        "modelName": "unit-test-only",
        "includeKnowledge": True,
        "maxToolCalls": 4,
    }
    # 2、相同检索词走真实缓存分支，不增加检索回执；原始记录仍记下实际复用的三片来源。
    if reuse_second_query:
        cached = await search_for_investigation({"query": queries[1]}, state, runtime)
        assert cached["facts"] == final_facts
        assert cached["contextLimited"] is True
        assert state["toolCalls"][-1]["reused"] is True
    assert len(state["retrievals"]) == 2
    second_query_ids = [fact["evidenceId"] for fact in receipts[1]["facts"]]
    assert state["toolCalls"][-1]["evidenceIds"] == second_query_ids

    # 3、按正式知识核验逻辑生成“资料不足”。响应只引用最终保留的原文，不覆盖原始审计状态。
    knowledge = validate_knowledge_report(state, runtime)
    original_state = deepcopy(state)
    result = build_response(runtime, state, {"progressCode": "REFUND_PENDING"}, NOW, knowledge)
    assert state == original_state
    assert result["knowledge"]["knowledgeStatus"] == "INSUFFICIENT"
    assert result["knowledge"]["knowledgeGap"]["code"] == "CONTEXT_INSUFFICIENT"
    retained_ids = [fact["evidenceId"] for fact in knowledge["evidence"]]
    assert retained_ids == [fact["evidenceId"] for fact in final_facts]
    assert result["toolCalls"][0] == business_call
    assert result["toolCalls"][1]["evidenceIds"] == [
        fact["evidenceId"] for fact in receipts[0]["facts"]
    ]
    assert result["toolCalls"][2]["evidenceIds"] == second_query_ids[:2]
    if reuse_second_query:
        assert result["toolCalls"][3]["evidenceIds"] == second_query_ids[:2]
        assert result["toolCalls"][3]["reused"] is True

    # 4、前端仍可严格检查每一个来源编号。真实回读列表保留被排除的chunkId，不伪装为没查过。
    public_ids = {"E1", *retained_ids}
    assert all(set(call["evidenceIds"]) <= public_ids for call in result["toolCalls"])
    assert knowledge["retrievals"][1]["returnedChunkIds"] == [
        fact["reference"]["chunkId"] for fact in receipts[1]["facts"]
    ]
    assert state["toolCalls"][-1]["evidenceIds"] == second_query_ids


def test_fact_tools_are_unchanged_without_knowledge():
    """参数: 无。返回: 无；不开知识时仍交付原业务来源，不通过知识裁剪掩盖事实引用问题。"""
    call = {
        "toolName": "get_refund_status",
        "status": "SUCCEEDED",
        "reused": False,
        "observedAt": NOW,
        "durationMs": 2,
        "evidenceIds": ["E1", "E2"],
    }
    state = {"toolCalls": [call], "evidence": [], "modelCalls": 1}
    original = deepcopy(state)
    result = build_response(
        {"runId": str(uuid4()), "caseId": "52", "modelName": "unit-test-only"},
        state,
        {"progressCode": "REFUND_PENDING"},
        NOW,
    )
    assert result["knowledge"] is None
    assert result["toolCalls"] == [call]
    assert state == original
