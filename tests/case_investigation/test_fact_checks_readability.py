"""第四天事实与报告边界回归：错误回执不能因为重写主线而变成可发布报告。"""

import httpx
import pytest

from app.errors import AppError
from tests.case_investigation.test_sync_investigation import JavaScenario, run


class ChangedReceipt(JavaScenario):
    """保留正常的查询过程，只修改指定工具的回执，验证程序在何处停止。"""

    def __init__(self, tool_code, mutation, case_type="RETURN_REFUND", stage="REFUND_PENDING"):
        """参数: 工具路径、修改函数和业务场景。返回: 无；只准备测试替身。"""
        super().__init__(case_type, stage)
        self.tool_code = tool_code
        self.mutation = mutation

    def handle(self, request):
        """参数: 模拟HTTP请求。返回: 只在指定工具响应中植入错误后的Java回执。"""
        response = super().handle(request)
        if not request.url.path.endswith(self.tool_code):
            return response
        payload = response.json()
        self.mutation(payload["data"])
        return httpx.Response(response.status_code, json=payload)


def change_field(field, value):
    """参数: 待篡改的字段和值。返回: 只修改原值、保留来源与引用用途的测试函数。"""

    def mutate(receipt):
        """参数: Java回执。返回: 无；在测试中替换指定字段的值。"""
        for fact in receipt["facts"]:
            if fact["fieldPath"] == field:
                fact["value"] = value
                return
        raise AssertionError(f"场景没有准备待修改字段：{field}")

    return mutate


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("refund.amount_fen", 1899),
        ("refund.amount_fen", True),
        ("refund.currency", "USD"),
        ("refund.confirmed_success", True),
    ],
)
async def test_refund_fields_must_agree_with_current_handling(field, value):
    """处理中的退款不能使用不同金额、布尔金额、其他币种或成功标记。"""
    scenario = ChangedReceipt("simple-refund-progress", change_field(field, value))
    with pytest.raises(AppError) as caught:
        await run(scenario)
    assert caught.value.code == "REFUND_FACTS_INVALID"


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("complete", False, "FACT_RECEIPT_INVALID"),
        ("projectionVersion", "UNKNOWN_PROFILE", "FACT_RECEIPT_INVALID"),
        ("observedAt", "2026-11-29T10:00:00", "FACT_RECEIPT_INVALID"),
        ("requiredObservations", ["extra-review"], "CASE_REQUIRES_REVIEW"),
        ("blockerIds", ["must-check"], "CASE_REQUIRES_REVIEW"),
    ],
)
async def test_incomplete_or_unknown_receipt_is_not_no_record(key, value, expected):
    """未知版本、截断数据、无时区读取时间和必答阻断项必须停止，不能当作查无记录。"""
    scenario = ChangedReceipt("simple-case-summary", lambda data: data.update({key: value}))
    with pytest.raises(AppError) as caught:
        await run(scenario)
    assert caught.value.code == expected


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("basisHash", "b" * 64),
        ("allowedSuggestedActions", ["CLOSE_CASE"]),
    ],
)
async def test_same_investigation_cannot_mix_different_basis_or_allowed_actions(key, value):
    """概况后续查到了不同依据或动作，必须要求重新调查，不能拼成同一轮当前报告。"""
    scenario = ChangedReceipt("simple-handling-progress", lambda data: data.update({key: value}))
    with pytest.raises(AppError) as caught:
        await run(scenario)
    assert caught.value.code == "BASIS_CHANGED"


async def test_wrong_case_summary_is_rejected_before_next_tool():
    """回执即使结构正确，案件编号不等于本次获准案件也不能进入调查。"""
    scenario = ChangedReceipt("simple-case-summary", change_field("case.caseId", "999"))
    with pytest.raises(AppError) as caught:
        await run(scenario)
    assert caught.value.code == "CASE_SCOPE_MISMATCH"
    assert sum("agent-tools" in path for path, _ in scenario.calls) == 1


async def test_missing_stage_does_not_turn_into_not_created():
    """缺少办理阶段不是尚未安排办理，不能用缺字段生成NOT_CREATED报告。"""

    def remove_stage(receipt):
        """参数: Java回执。返回: 无；模拟遗漏必要字段。"""
        receipt["facts"] = [
            item for item in receipt["facts"] if item["fieldPath"] != "handling.stage"
        ]

    with pytest.raises(AppError) as caught:
        await run(ChangedReceipt("simple-handling-progress", remove_stage))
    assert caught.value.code == "FACT_RECEIPT_INVALID"


async def test_duplicate_source_is_not_registered_as_multiple_evidence():
    """同一来源字段的重复项不能得到两个E编号，让模型误认为有多份证明。"""

    def duplicate_source(receipt):
        """参数: Java回执。返回: 无；模拟重复来源。"""
        receipt["facts"].append(dict(receipt["facts"][0]))

    with pytest.raises(AppError) as caught:
        await run(ChangedReceipt("simple-refund-progress", duplicate_source))
    assert caught.value.code == "FACT_RECEIPT_INVALID"


async def test_channel_success_source_cannot_be_replaced_by_handling_record():
    """成功字段有值仍不够，渠道流水必须来自REFUND_FACT，不能指向办理标签。"""

    def replace_source(receipt):
        """参数: Java回执。返回: 无；保留字段和值，故意替换来源类型。"""
        for fact in receipt["facts"]:
            if fact["fieldPath"] == "refundFact.externalRefundNo":
                fact["sourceKey"] = "SIMPLE_HANDLING:301"

    scenario = ChangedReceipt("simple-refund-progress", replace_source, stage="REFUNDED")
    with pytest.raises(AppError) as caught:
        await run(scenario)
    assert caught.value.code == "FACT_RECEIPT_INVALID"


async def test_accepted_return_is_required_before_refund_processing():
    """资金进入处理前必须已经接受原机退回，矛盾的阶段和操作记录不能共同发布。"""
    scenario = ChangedReceipt(
        "simple-handling-progress", change_field("handling.returnAccepted", False)
    )
    with pytest.raises(AppError) as caught:
        await run(scenario)
    assert caught.value.code == "HANDLING_FACTS_INVALID"


async def test_report_cannot_hide_refund_status_by_only_stating_type_and_stage():
    """每句都真实仍可能遗漏关键事实，退款报告必须明确资金结论。"""

    def omit_refund(candidate):
        """参数: 模型候选。返回: 无；模拟刻意省略资金结论。"""
        candidate["confirmedFacts"] = candidate["confirmedFacts"][:2]

    with pytest.raises(AppError) as caught:
        await run(mutation=omit_refund)
    assert caught.value.code == "REPORT_CLAIM_MISSING"


async def test_report_references_only_summarize_verified_claims_without_losing_tool_evidence():
    """模型可多列本轮合法编号，但展示汇总只含分项引用，工具取证记录仍完整保留。"""
    submitted_ids = []

    def remember_candidate(candidate):
        """参数: 模型候选。返回: 无；记住替身提交的全部真实E编号，不改变候选。"""
        submitted_ids.extend(candidate["evidenceIds"])

    result, _, _ = await run(mutation=remember_candidate)
    expected = []
    for claim in result["report"]["confirmedFacts"]:
        for evidence_id in claim["evidenceIds"]:
            if evidence_id not in expected:
                expected.append(evidence_id)
    assert result["report"]["evidenceIds"] == expected
    assert set(submitted_ids) > set(expected)

    # E来源表仍保留所有已取得的事实，实际工具记录中的编号也不能因展示整理而丢失。
    evidence_ids = {item["evidenceId"] for item in result["evidence"]}
    tool_evidence_ids = set()
    for record in result["toolCalls"]:
        tool_evidence_ids.update(record["evidenceIds"])
    assert evidence_ids == set(submitted_ids) == tool_evidence_ids
