"""对照新版 Day8 的单笔退款业务：成功、待核、明确查无记录及不得发布的证据组合。"""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.errors import AppError
from app.graphs.case_brief import investigate, prepare_evidence, verify_report
from tests.test_evidence_parity import BASIS, FINANCE, fact, report_case
from tests.test_graph_case_brief import ClassroomModel, MemoryLedger, RecordJava, queued_run


def refund_case(status="UNKNOWN"):
    """参数: 单笔退款状态。返回: 与已有报告格式一致、包含同版状态和原流水的测试工作纸。"""
    state = report_case("summary", "这是一份尚待程序验证的模型草稿")
    state["evidence"]["E1"]["value"] = status
    if status == "SUCCEEDED":
        state["required"] = []
        state["actions"] = ["HUMAN_REVIEW"]
        state["candidate"]["observations"] = [
            {
                "code": "CASE_OPEN",
                "explanation": "案件记录已取得",
                "evidenceIds": ["E3"],
            }
        ]
        state["candidate"]["nextActions"] = [
            {
                "actionCode": "HUMAN_REVIEW",
                "ownerRole": "CASE_OWNER",
                "reason": "人工核对当前记录",
                "evidenceIds": ["E3"],
            }
        ]
    return state


@pytest.mark.parametrize("status", ["UNKNOWN", "SUCCEEDED"])
async def test_refund_fields_survive_when_java_does_not_mark_them_as_blockers(status):
    """参数: 有无阻塞均可能出现的正式状态。返回: 无；资金状态与原流水必须一起到达模型。"""
    rows = [
        fact("CASE:9", "case.status", "OPEN"),
        fact("REFUND:1", "refund.status", status),
        fact("REFUND:1", "refund.refundNo", "RF-ORIGINAL-1"),
    ]
    receipt = {
        "facts": rows,
        "requiredObservations": [],
        "allowedSuggestedActions": ["HUMAN_REVIEW"],
    }
    store = SimpleNamespace(evidence=AsyncMock(return_value=rows))
    runtime = SimpleNamespace(context={"store": store, "run": {"run_id": "test"}})
    view = await prepare_evidence({"basis": BASIS, "receipts": {"case-blockers": receipt}}, runtime)
    assert {row["fieldPath"] for row in view["evidence"].values()} == {
        "case.status",
        "refund.status",
        "refund.refundNo",
    }
    assert not view["required"]


@pytest.mark.parametrize(
    "status,expected",
    [
        ("UNKNOWN", "退款最终结果待核"),
        ("SUCCEEDED", "渠道记录退款成功"),
    ],
)
def test_published_refund_text_and_citations_follow_formal_fields(status, expected):
    """参数: 可信退款状态及预期措辞。返回: 无；同样的模型草稿必须产生随原字段变化的结论。"""
    state = refund_case(status)
    before = deepcopy(state)
    report = verify_report(state)["report"]
    assert expected in report["summary"]
    if status == "SUCCEEDED":
        assert "不保证银行卡的实际入账时间" in report["summary"]
    else:
        assert "暂不重复发起退款" in report["summary"]
    expected_ids = {state["evidence"][label]["evidenceId"] for label in ("E1", "E2")}
    assert any(expected_ids <= set(row["evidenceIds"]) for row in report["observations"])
    assert state == before  # 草稿与原字段仍可用于审计，不能被最终展示文案覆盖。


@pytest.mark.parametrize(
    "change", ["missing", "other-record", "other-version", "empty", "not-text"]
)
def test_refund_number_is_mandatory_and_must_match_the_status_source(change):
    """参数: 原流水证据的缺陷。返回: 无；同版原流水是必需事实，不能因缺失而降成可选引用。"""
    state = refund_case()
    number = state["evidence"]["E2"]
    if change == "missing":
        del state["evidence"]["E2"]
        state["candidate"]["nextActions"][0]["evidenceIds"] = ["E1"]
    elif change == "other-record":
        number["sourceKey"] = "REFUND:2"
    elif change == "other-version":
        number["sourceVersion"] = "9"
    elif change == "empty":
        number["value"] = " "
    else:
        number["value"] = 123
    with pytest.raises(AppError) as stopped:
        verify_report(state)
    assert stopped.value.code == "REPORT_REFUND_SOURCE_INVALID"


@pytest.mark.parametrize("section", ["summary", "observation", "action"])
@pytest.mark.parametrize(
    "invented", ["款项已入账", "顾客已收妥款项", "钱已经打回去了", "建议马上再退一笔"]
)
def test_unrecognized_free_wording_never_becomes_the_published_refund_answer(section, invented):
    """参数: 模型藏入错误资金断言的段落和新说法。返回: 无；无需扩充正则也不会原样发布。"""
    state = report_case(section, invented)
    original = deepcopy(state)
    report = verify_report(state)["report"]
    sections = [report["summary"]]
    sections.extend(row["explanation"] for row in report["observations"])
    sections.extend(row["reason"] for row in report["nextActions"])
    assert all(invented not in text for text in sections)
    assert report["summary"] == "退款最终结果待核；请财务按原流水核对，暂不重复发起退款。"
    assert state == original


def test_explicit_not_found_is_a_query_receipt_without_a_refund_number():
    """参数: 无。返回: 无；只有明确查询回执可解释为本次未找到，不能编造退款记录和流水。"""
    state = {
        "candidate": {
            "summary": "模型试图总结退款结果",
            "requiresHuman": True,
            "observations": [
                {"code": "QUERY_RESULT", "explanation": "本次查询结果", "evidenceIds": ["E1"]}
            ],
            "nextActions": [
                {
                    "actionCode": "HUMAN_REVIEW",
                    "ownerRole": "CASE_OWNER",
                    "reason": "人工补查原退款资料",
                    "evidenceIds": ["E1"],
                }
            ],
        },
        "evidence": {"E1": fact("REFUND_LOOKUP:9", "refund.lookupResult", "NOT_FOUND")},
        "required": [],
        "actions": ["HUMAN_REVIEW"],
    }
    report = verify_report(state)["report"]
    assert "明确未找到退款记录" in report["summary"]
    assert "不能判为已退款或未退款" in report["summary"]
    assert report["sourceEvidenceIds"] == [state["evidence"]["E1"]["evidenceId"]]
    state["evidence"]["E2"] = fact("REFUND:1", "refund.refundNo", "RF-INVENTED")
    with pytest.raises(AppError) as stopped:
        verify_report(state)
    assert stopped.value.code == "REPORT_REFUND_SOURCE_INVALID"


def test_missing_status_and_multiple_refunds_are_not_silently_narrowed():
    """参数: 无。返回: 无；只有原号或多笔状态时明确超出本节范围，不选一笔容易回答的记录。"""
    for mode in ("missing-status", "multiple-refunds"):
        state = refund_case()
        if mode == "missing-status":
            del state["evidence"]["E1"]
            state["required"] = []
            state["candidate"]["observations"] = [
                {
                    "code": "CASE_FACT",
                    "explanation": "已有流水资料",
                    "evidenceIds": ["E2"],
                }
            ]
            state["candidate"]["nextActions"][0]["evidenceIds"] = ["E2"]
        else:
            state["evidence"]["E4"] = fact("REFUND:2", "refund.status", "SUCCEEDED")
            state["evidence"]["E5"] = fact("REFUND:2", "refund.refundNo", "RF-2")
        with pytest.raises(AppError) as stopped:
            verify_report(state)
        assert stopped.value.code == "REPORT_REFUND_SCOPE_UNSUPPORTED"


async def test_real_agent_loop_receives_successful_refund_even_without_a_refund_blocker():
    """参数: 无。返回: 无；完整调查图仍由模型主动查阻塞，成功退款最终能附同版原号发布。"""

    class SuccessfulRefundJava(RecordJava):
        """只改变可信退款状态，模型取证与图执行仍使用原实现。"""

        async def tool(self, code, run_id, grant_id, operation, basis, trace):
            """参数: 原图实际发出的工具请求。返回: 无阻塞的单笔成功退款回执。"""
            receipt = await super().tool(code, run_id, grant_id, operation, basis, trace)
            for row in receipt["facts"]:
                if row["fieldPath"] == "refund.status":
                    row["value"] = "SUCCEEDED"
            if code == "case-blockers":
                receipt["requiredObservations"] = []
                receipt["allowedSuggestedActions"] = ["HUMAN_REVIEW"]
            return receipt

    store, java, model = MemoryLedger(), SuccessfulRefundJava(), ClassroomModel()
    await investigate(store, java, model, queued_run("退货退款现在怎样？"))
    assert java.tools == ["case-context", "case-blockers"]
    assert model.calls == 3
    assert any("渠道记录退款成功" in row["explanation"] for row in store.report["observations"])
    refunds = [row for row in store.evidences if row["fieldPath"].startswith("refund.")]
    assert {row["fieldPath"] for row in refunds} == {"refund.status", "refund.refundNo"}
    required_ids = {row["evidenceId"] for row in refunds}
    assert any(required_ids <= set(row["evidenceIds"]) for row in store.report["observations"])


def test_refund_rendering_does_not_relax_other_required_evidence():
    """参数: 无。返回: 无；资金文案由程序生成后，其他必答事项仍须有同条发现及完整引用。"""
    state = refund_case()
    state["required"].append({"code": "CASE_OPEN", "evidenceIds": ["E3"]})
    state["candidate"]["observations"].pop()
    with pytest.raises(AppError) as stopped:
        verify_report(state)
    assert stopped.value.code == "REPORT_REQUIRED_OBSERVATION_MISSING"


def test_unknown_refund_still_requires_finance_and_both_correct_references():
    """参数: 无。返回: 无；不能以最终文案正确为借口跳过财务岗位或原流水行动引用。"""
    for change in ("owner", "number-reference"):
        state = refund_case()
        action = state["candidate"]["nextActions"][0]
        assert action["actionCode"] == FINANCE
        if change == "owner":
            action["ownerRole"] = "CASE_OWNER"
        else:
            action["evidenceIds"] = ["E1"]
        with pytest.raises(AppError) as stopped:
            verify_report(state)
        assert stopped.value.code == "REPORT_REFUND_RECONCILIATION_REQUIRED"
