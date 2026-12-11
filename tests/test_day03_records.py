"""Day03反例：完整目录、逐笔状态、实际查阅、当前依据和结构化输出不可互相替代。"""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import NAMESPACE_URL, uuid5

import pytest
from langchain.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from app.agents.record_report import InvestigationDraft, investigation_messages
from app.errors import AppError
from app.graphs.case_brief import investigate
from app.graphs.case_records import (
    fact_key,
    prepare_record_evidence,
    read_brief_tools,
    validate_record_decision,
    validate_snapshot_receipt,
    verify_record_report,
)
from tests.case_investigation.offline_model import classroom_draft
from tests.test_graph_case_brief import BASIS, TIME, ClassroomModel, MemoryLedger, queued_run

FINANCE = "CONTACT_FINANCE_FOR_REFUND_RECONCILIATION"


def facts():
    """参数: 无。返回: 一份已验收、两笔退款不同状态、另一条未必需要读取的业务记录。"""
    values = [
        ("CASE:1", "case.status", "OPEN"),
        ("REFUND:A", "refund.status", "UNKNOWN"),
        ("REFUND:A", "refund.refundNo", "RF-A"),
        ("REFUND:B", "refund.status", "SUCCEEDED"),
        ("REFUND:B", "refund.refundNo", "RF-B"),
        ("RETURN:1", "returnReceipt.inspectionStatus", "ACCEPTED"),
        ("OTHER:1", "repair.note", "此字段尚未读取"),
    ]
    return [
        {
            "sourceKey": source,
            "sourceVersion": "2",
            "fieldPath": field,
            "value": value,
            "allowedUsages": ["CASE_SUMMARY", "BLOCKER_REASON", "NEXT_ACTION"],
        }
        for source, field, value in values
    ]


def receipt(rows, code="case-blockers"):
    """参数: 完整事实和工具码。返回: 同一依据下完整的Java回执。"""
    rules = []
    if code == "case-blockers":
        for fact in rows:
            if fact["fieldPath"] == "refund.status" and fact["value"] == "UNKNOWN":
                rules.append(
                    {
                        "code": "REFUND_UNKNOWN",
                        "evidenceSources": [
                            {key: fact[key] for key in ("sourceKey", "sourceVersion", "fieldPath")}
                        ],
                    }
                )
    return {
        "basisHash": BASIS,
        "complete": True,
        "projectionVersion": "CASE_BRIEF_V1",
        "observedAt": TIME,
        "facts": deepcopy(rows),
        "requiredObservations": rules,
        "allowedSuggestedActions": [FINANCE],
        "blockerIds": [],
    }


async def working_state(rows=None, read=None):
    """参数: 可替换的可信事实和已读记录。返回: 使用真实整理节点产生的工作纸和资源替身。"""
    rows = facts() if rows is None else rows
    stored = [
        {
            **row,
            "basisHash": BASIS,
            "evidenceId": str(uuid5(NAMESPACE_URL, json.dumps(fact_key(row)))),
        }
        for row in rows
    ]
    runtime = SimpleNamespace(
        context={
            "run": queued_run(),
            "store": SimpleNamespace(evidence=AsyncMock(return_value=stored)),
            "business": SimpleNamespace(
                validate_basis=AsyncMock(
                    return_value={
                        "basisHash": BASIS,
                        "projectionVersion": "CASE_BRIEF_V1",
                        "validatedAt": TIME,
                    }
                )
            ),
        }
    )
    read = ["REFUND:A", "REFUND:B", "RETURN:1"] if read is None else read
    state = {
        "basis": BASIS,
        "receipts": {"case-context": receipt(rows, "case-context"), "case-blockers": receipt(rows)},
        "frozen_facts": sorted(rows, key=fact_key),
        "read_records": read,
        "record_reads": len(read),
        "record_trace": [],
        "previous_calls": [],
        "delivery_note": "尚未专门查询交付链。",
        "round_no": 2,
    }
    state.update(await prepare_record_evidence(state, runtime))
    packet = json.loads(investigation_messages("核查每笔退款", state)[-1].content)
    state["candidate"] = classroom_draft(packet)
    return state, runtime


async def test_publication_requires_the_blocker_receipt():
    """参数: 无。返回: 即使已有候选报告，也不能跳过完整必答事项回执。"""
    state, _ = await working_state()
    del state["receipts"]["case-blockers"]
    with pytest.raises(AppError) as stopped:
        verify_record_report(state)
    assert stopped.value.code == "REPORT_TOOL_REQUIRED"


async def test_mixed_refunds_and_inspection_are_separate_cited_results():
    """参数: 无。返回: 成功退款不掩盖待核退款，验收不能证明到账，原稿保持不变。"""
    state, _ = await working_state()
    original = deepcopy(state)
    result = verify_record_report(state)["report"]
    rows = [row for row in result["observations"] if row["code"] == "REFUND_PROGRESS"]
    assert len(rows) == 2
    assert "REFUND:A" in rows[0]["explanation"] and "结果待核" in rows[0]["explanation"]
    assert "REFUND:B" in rows[1]["explanation"] and "渠道记录退款成功" in rows[1]["explanation"]
    assert "不保证银行卡" in rows[1]["explanation"]
    assert any(row["code"] == "RETURN_INSPECTION" for row in result["observations"])
    assert len(result["nextActions"]) == 1
    assert all(len(row["evidenceIds"]) == 2 for row in rows)
    assert state == original


@pytest.mark.parametrize("source", ["REFUND:A", "REFUND:B", "RETURN:1"])
async def test_unread_required_record_cannot_be_hidden_by_the_draft(source):
    """参数: 被省略的记录。返回: 未读成功退款或验收也必须停止，不能只检查阻塞记录。"""
    state, _ = await working_state()
    state["read_records"].remove(source)
    with pytest.raises(AppError, match="未实际读取") as stopped:
        verify_record_report(state)
    assert stopped.value.code == "REPORT_EVIDENCE_MISSING"


async def test_omitted_successful_refund_and_duplicate_refund_are_rejected():
    """参数: 无。返回: 每笔状态只出现一次，漏掉成功记录也不能交卷。"""
    state, _ = await working_state()
    state["candidate"]["refunds"].pop()
    with pytest.raises(AppError) as stopped:
        verify_record_report(state)
    assert stopped.value.code == "REPORT_REFUND_MISSING"
    state["candidate"]["refunds"] *= 2
    with pytest.raises(AppError) as stopped:
        verify_record_report(state)
    assert stopped.value.code == "REPORT_REFUND_SOURCE_INVALID"


@pytest.mark.parametrize(
    "change", ["other-number", "empty-number", "missing-number", "denied-action", "denied-use"]
)
async def test_unknown_refund_needs_its_own_number_and_finance_permission(change):
    """参数: 待核退款证据或权限缺陷。返回: 不能借用别笔编号，也不能在无权时补造建议。"""
    state, _ = await working_state()
    refund = state["candidate"]["refunds"][0]
    if change == "other-number":
        refund["numberEvidence"] = state["candidate"]["refunds"][1]["numberEvidence"]
    elif change == "empty-number":
        state["evidence"][refund["numberEvidence"]]["value"] = " "
    elif change == "missing-number":
        del state["evidence"][refund["numberEvidence"]]
        state["candidate"]["selectedEvidenceIds"] = []
        refund["numberEvidence"] = None
    elif change == "denied-action":
        state["actions"] = []
    else:
        state["evidence"][refund["numberEvidence"]]["allowedUsages"] = ["CASE_SUMMARY"]
    with pytest.raises(AppError):
        verify_record_report(state)


async def test_same_required_code_unions_both_refunds_and_rejects_partial_answer():
    """参数: 无。返回: 两笔待核退款共享编码时，两份来源不能相互覆盖。"""
    rows = facts()
    rows[3]["value"] = "UNKNOWN"
    state, _ = await working_state(rows)
    assert len(state["required"]) == 1 and len(state["required"][0]["evidenceIds"]) == 2
    assert len(verify_record_report(state)["report"]["nextActions"]) == 2
    state["candidate"]["observations"][0]["evidenceIds"].pop()
    with pytest.raises(AppError) as stopped:
        verify_record_report(state)
    assert stopped.value.code == "REPORT_REQUIRED_OBSERVATION_MISSING"


async def test_directory_order_and_read_order_do_not_change_short_labels():
    """参数: 无。返回: Java顺序和模型读取顺序变化时，同三元组短号保持稳定。"""
    one, _ = await working_state()
    two, _ = await working_state(list(reversed(facts())), ["RETURN:1", "REFUND:B", "REFUND:A"])
    assert one["evidence"] == two["evidence"]
    assert one["catalog"] == two["catalog"]
    packet = json.loads(investigation_messages("核查退款", one)[-1].content)
    assert "OTHER:1" in one["catalog"] and "此字段尚未读取" not in json.dumps(
        packet, ensure_ascii=False
    )


async def test_selected_fact_and_action_must_have_been_read_and_allowed():
    """参数: 无。返回: 目录中的字段也不能直接引用，动作只能来自Java清单。"""
    state, _ = await working_state()
    unread_label = "E2"  # 完整排序：CASE:1后是尚未查阅的OTHER:1。
    state["candidate"]["selectedEvidenceIds"] = [unread_label]
    with pytest.raises(AppError) as stopped:
        verify_record_report(state)
    assert stopped.value.code == "REPORT_EVIDENCE_INVALID"
    state["candidate"]["selectedEvidenceIds"] = []
    state["candidate"]["nextActions"] = [
        {"actionCode": "EXECUTE_REFUND", "ownerRole": "FINANCE_OPERATOR", "evidenceIds": ["E1"]}
    ]
    with pytest.raises(AppError) as stopped:
        verify_record_report(state)
    assert stopped.value.code == "REPORT_ACTION_DENIED"


@pytest.mark.parametrize(
    "change", ["different-version", "changed-value", "missing-field", "extra-field"]
)
def test_snapshot_changes_are_not_accepted_under_the_same_basis(change):
    """参数: 回执变化。返回: 同摘要异事实、缺字段或额外来源都不能作为完整回执落账。"""
    original = facts()
    actual = deepcopy(original)
    if change == "different-version":
        actual[1]["sourceVersion"] = "3"
    elif change == "changed-value":
        actual[1]["value"] = "SUCCEEDED"
    elif change == "missing-field":
        actual.pop()
    else:
        actual.append({**actual[0], "sourceKey": "CASE:999"})
    with pytest.raises(AppError):
        validate_snapshot_receipt(receipt(actual), original, "case-blockers")


async def test_local_record_scope_and_budget_fail_before_network():
    """参数: 无。返回: 越界或超预算时不打Java；成功本地查阅不创建外部TOOL记录。"""
    state, runtime = await working_state()
    state["next_calls"] = [{"name": "read_record", "args": {"sourceKey": "OTHER:999"}, "id": "x"}]
    with pytest.raises(AppError) as stopped:
        await read_brief_tools(state, runtime)
    assert stopped.value.code == "RECORD_NOT_ALLOWED"
    runtime.context["business"].validate_basis.assert_not_awaited()
    state["next_calls"][0]["args"]["sourceKey"] = "OTHER:1"
    state["record_reads"] = 8
    with pytest.raises(AppError) as stopped:
        await read_brief_tools(state, runtime)
    assert stopped.value.code == "RECORD_BUDGET_EXCEEDED"
    state["record_reads"] = 3
    update = await read_brief_tools(state, runtime)
    assert update["record_reads"] == 4 and update["record_trace"][-1]["sourceKey"] == "OTHER:1"


def test_model_protocol_forbids_scope_changes_duplicate_reads_and_free_text():
    """参数: 无。返回: 同轮不同记录可读，重复记录、扩大范围或自由报告均被拒绝。"""
    calls = [
        {"name": "read_record", "args": {"sourceKey": source}, "id": source, "type": "tool_call"}
        for source in ("REFUND:A", "REFUND:B")
    ]
    assert len(validate_record_decision(AIMessage(content="", tool_calls=calls))) == 2
    calls[1]["args"] = calls[0]["args"]
    with pytest.raises(AppError):
        validate_record_decision(AIMessage(content="", tool_calls=calls))
    with pytest.raises(ValueError):
        InvestigationDraft.model_validate(
            {"observations": [], "refunds": [], "summary": "钱已到账"}
        )


async def test_explicit_not_found_and_missing_status_remain_different():
    """参数: 无。返回: 明确查询回执可展示，只有原号但缺状态不能被解释成无记录。"""
    rows = [facts()[0], {**facts()[1], "fieldPath": "refund.lookupResult", "value": "NOT_FOUND"}]
    state, _ = await working_state(rows, ["REFUND:A"])
    report = verify_record_report(state)["report"]
    assert any("明确未找到" in row["explanation"] for row in report["observations"])
    state, _ = await working_state([facts()[0], facts()[2]], ["REFUND:A"])
    with pytest.raises(AppError) as stopped:
        verify_record_report(state)
    assert stopped.value.code == "REPORT_REFUND_SOURCE_INVALID"


async def test_complete_mixed_case_uses_one_queue_and_checkpoints_local_reads():
    """参数: 无。返回: 真LangGraph保留本地取证轨迹，Java仍只收到原来两个空参数工具。"""

    class Java:
        """只提供受控完整投影；没有read_record网络入口。"""

        def __init__(self):
            """参数: 无。返回: 无，记录实际外部调用。"""
            self.tools = []

        async def tool(self, code, *args):
            """参数: 原Java工具码及授权参数。返回: 全量合法投影。"""
            self.tools.append(code)
            return receipt(facts(), code)

        async def validate_basis(self, *args):
            """参数: 原授权和摘要。返回: 当前依据确认。"""
            return {"basisHash": BASIS, "projectionVersion": "CASE_BRIEF_V1", "validatedAt": TIME}

    store, java, model, saver = MemoryLedger(), Java(), ClassroomModel(), InMemorySaver()
    run = queued_run()
    await investigate(store, java, model, run, checkpointer=saver)
    saved = await saver.aget_tuple({"configurable": {"thread_id": str(run["run_id"])}})
    assert len(saved.checkpoint["channel_values"]["record_trace"]) == 4
    assert java.tools == ["case-context", "case-blockers"] and model.calls == 3
    assert len([item for item in store.attempts.values() if item[0] == "TOOL"]) == 2
    assert (
        len([row for row in store.report["observations"] if row["code"] == "REFUND_PROGRESS"]) == 2
    )
