"""用同一笔退款回执说明哪些事实可以入账、哪些必须在调用模型之前拒绝。"""

import pytest

from app.errors import AppError
from app.graphs.case_brief import validate_tool_receipt
from tests.test_graph_case_brief import BASIS, case_receipt


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [
        ("complete", 1),
        ("projectionVersion", "OTHER"),
        ("basisHash", "A" * 64),
        ("facts", []),
        ("observedAt", "2026-11-21T08:30:00"),
        ("requiredObservations", None),
        ("allowedSuggestedActions", [""]),
    ],
)
def test_invalid_refund_receipt_is_rejected(field, invalid_value):
    """参数: 被修改的回执字段及错误值。返回: 无；检查各组校验会拒绝不能用于调查的回执。"""
    receipt = case_receipt("case-blockers")
    receipt[field] = invalid_value
    with pytest.raises(AppError) as stopped:
        validate_tool_receipt(receipt, BASIS, "case-blockers")
    assert (stopped.value.code, stopped.value.status) == ("TOOL_RESPONSE_INVALID", 502)


def test_changed_basis_stops_before_reading_its_facts():
    """参数: 无。返回: 无；前后摘要不同，即使新回执事实为空，仍优先报告案件已变化。"""
    receipt = case_receipt("case-blockers")
    receipt.update(basisHash="b" * 64, facts=[])
    with pytest.raises(AppError) as stopped:
        validate_tool_receipt(receipt, BASIS, "case-blockers")
    assert (stopped.value.code, stopped.value.status) == ("BASIS_CHANGED", 409)


def test_fact_source_includes_record_version_and_field():
    """参数: 无。返回: 无；同一字段两个来源版本可共存，重复同一版本或跨版本错引会被拒绝。"""
    receipt = case_receipt("case-blockers")
    fact = receipt["facts"][0]
    receipt["facts"].append({**fact, "sourceVersion": "3", "value": None})
    validate_tool_receipt(receipt, None, "case-blockers")

    receipt["facts"].append(fact.copy())
    with pytest.raises(AppError, match="同一回执重复返回同一来源字段"):
        validate_tool_receipt(receipt, None, "case-blockers")

    receipt["facts"].pop()
    receipt["requiredObservations"][0]["evidenceSources"][0]["sourceVersion"] = "4"
    with pytest.raises(AppError, match="必答事项的来源未出现在 Java 回执中"):
        validate_tool_receipt(receipt, None, "case-blockers")


def test_fact_count_and_empty_delivery_chain():
    """参数: 无。返回: 无；交付可以暂时无记录，单份回执最多接收一千条事实。"""
    receipt = case_receipt("delivery-chain")
    original = receipt["facts"][0]
    receipt["facts"] = []
    validate_tool_receipt(receipt, BASIS, "delivery-chain")

    receipt["facts"] = [{**original, "sourceKey": str(index)} for index in range(1000)]
    validate_tool_receipt(receipt, BASIS, "delivery-chain")
    receipt["facts"].append({**original, "sourceKey": "1000"})
    with pytest.raises(AppError, match="Java 缺少可追溯的案件事实列表"):
        validate_tool_receipt(receipt, BASIS, "delivery-chain")
