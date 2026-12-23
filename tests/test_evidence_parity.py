"""使用固定的退款陈述和 Java 事实样本，验证证据筛选与退款结论，可离线运行。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.errors import AppError
from app.graphs.case_brief import prepare_evidence, select_tool_sources, verify_report

BASIS = "a" * 64
FINANCE = "CONTACT_FINANCE_FOR_REFUND_RECONCILIATION"
TEXT_CASES = [
    ("summary", "款项已经到账。", "REPORT_REFUND_CONTRADICTION"),
    ("observation", "退款已经到账。", "REPORT_REFUND_CONTRADICTION"),
    ("action", "客户已收到退款。", "REPORT_REFUND_CONTRADICTION"),
    ("observation", "不能确认该笔退款。退款成功。", "REPORT_REFUND_CONTRADICTION"),
    ("summary", "尚未确认款项已经到账，请财务核对原流水。", "SUCCESS"),
    ("action", "不要说退款已经成功，仍需财务确认。", "SUCCESS"),
    ("summary", "退款结果待核实。", "SUCCESS"),
]


def fact(source: str, field: str, value, *, version: str = "8") -> dict:
    """参数: 来源记录、字段、值及版本。返回: 合成的、已分配证据编号的只读事实。"""
    return {
        "sourceKey": source,
        "fieldPath": field,
        "value": value,
        "sourceVersion": version,
        "basisHash": BASIS,
        "evidenceId": f"{source}/{version}/{field}",
        "allowedUsages": ["CASE_SUMMARY", "BLOCKER_REASON", "NEXT_ACTION"],
    }


def background_receipt(count: int) -> dict:
    """参数: 回执总条数。返回: 客户原诉、型号和分摊实付始终相同的案件，其他行模拟历史字段。"""
    facts = [
        fact("CASE:9", "case.complaint", "换货两次后这里仍漏水"),
        fact("MODEL:3", "purchase.modelCode", "W20"),
        fact("UNIT:5", "purchaseUnit.paidShareFen", 156600),
        fact("CASE:9", "case.status", "OPEN"),
    ]
    for seq in range(count - len(facts)):
        facts.append(fact(f"PLAN:{seq}", "plan.contentHash", "archive"))
    return {"facts": facts, "requiredObservations": [], "allowedSuggestedActions": []}


def blocker_receipt(material_pending=False) -> dict:
    """参数: 是否需要补充资料。返回: 退款流水、材料及技术字段并存的阻塞事项投影。"""
    facts = [
        fact("REFUND:1", "refund.status", "UNKNOWN"),
        fact("REFUND:1", "refund.refundNo", "ORDER-REFUND-1"),
        fact("REFUND:1", "refund.currency", "CNY"),
        fact("REFUND:1", "refund.version", 8),
        fact("MATERIAL:1", "material.reviewStatus", "PENDING"),
        fact("MATERIAL:2", "material.technicalStatus", "CLEAN"),
        fact("MATERIAL:2", "material.contentHash", "technical"),
        fact("PLAN:7", "plan.evidenceHash", "required-digest"),
    ]
    observations = []
    pairs = [("REFUND_UNKNOWN", facts[0]), ("VERIFY_PLAN", facts[7])]
    if material_pending:
        pairs.append(("MATERIALS_PENDING", facts[4]))
    for code, evidence in pairs:
        ref = {key: evidence[key] for key in ("sourceKey", "sourceVersion", "fieldPath")}
        observations.append({"code": code, "evidenceSources": [ref]})
    return {
        "facts": facts,
        "requiredObservations": observations,
        "allowedSuggestedActions": [FINANCE],
    }


def report_case(section: str, text: str) -> dict:
    """参数: 要替换的报告段落、测试文本。返回: 一笔 UNKNOWN 退款及一项引用其他事实的发现。"""
    rows = [
        fact("REFUND:1", "refund.status", "UNKNOWN"),
        fact("REFUND:1", "refund.refundNo", "ORDER-REFUND-1"),
        fact("CASE:9", "case.status", "OPEN"),
    ]
    evidence = {f"E{seq}": row for seq, row in enumerate(rows, start=1)}
    report = {
        "summary": "退款需核账。",
        "requiresHuman": True,
        "observations": [
            {"code": "REFUND_UNKNOWN", "explanation": "待财务核对。", "evidenceIds": ["E1"]},
            {"code": "CASE_OPEN", "explanation": "案件还在办理。", "evidenceIds": ["E3"]},
        ],
        "nextActions": [
            {
                "actionCode": FINANCE,
                "ownerRole": "FINANCE_OPERATOR",
                "reason": "请用原渠道流水核对。",
                "evidenceIds": ["E1", "E2"],
            },
            {
                "actionCode": "HUMAN_REVIEW",
                "ownerRole": "CASE_OWNER",
                "reason": "客服核对。",
                "evidenceIds": ["E3"],
            },
        ],
    }
    if section == "summary":
        report["summary"] = text
    elif section == "observation":
        report["observations"][1]["explanation"] = text
    else:
        report["nextActions"][1]["reason"] = text
    return {
        "candidate": report,
        "evidence": evidence,
        "actions": [FINANCE, "HUMAN_REVIEW"],
        "required": [{"code": "REFUND_UNKNOWN", "evidenceIds": ["E1"]}],
    }


@pytest.mark.parametrize("section,text,expected", TEXT_CASES)
def test_unknown_refund_checks_the_whole_report(section, text, expected):
    """参数: 段落、候选原文、预期结果。返回: 无，验证跨引用的成功断言和否定句分别处理。"""
    case = report_case(section, text)
    if expected == "SUCCESS":
        assert verify_report(case)["report"]["requiresHuman"]
    else:
        with pytest.raises(AppError) as stopped:
            verify_report(case)
        assert stopped.value.code == expected


@pytest.mark.parametrize("count", [32, 33, 120])
async def test_original_complaint_model_and_paid_share_survive_large_cases(count):
    """参数: 同一案件的背景行数。返回: 无，验证可用业务事实不随大案历史行数变化。"""
    packet = background_receipt(count)
    store = SimpleNamespace(evidence=AsyncMock(return_value=packet["facts"]))
    runtime = SimpleNamespace(context={"store": store, "run": {"run_id": "sandbox"}})
    view = await prepare_evidence({"basis": BASIS, "receipts": {"case-context": packet}}, runtime)
    result = {row["fieldPath"]: row["value"] for row in view["evidence"].values()}
    assert result == {
        "case.complaint": "换货两次后这里仍漏水",
        "purchase.modelCode": "W20",
        "purchaseUnit.paidShareFen": 156600,
        "case.status": "OPEN",
    }


@pytest.mark.parametrize("material_pending", [True, False])
def test_projection_retains_related_records_and_required_technical_fields(material_pending):
    """参数: 材料是否是待办。返回: 无，验证同笔退款扩展、必答摘要及材料权限范围。"""
    receipt = blocker_receipt(material_pending)
    selected = select_tool_sources("case-blockers", receipt)
    expected = {
        ("REFUND:1", "8", "refund.status"),
        ("REFUND:1", "8", "refund.refundNo"),
        ("REFUND:1", "8", "refund.currency"),
        ("PLAN:7", "8", "plan.evidenceHash"),
    }
    if material_pending:
        expected.update(
            {
                ("MATERIAL:1", "8", "material.reviewStatus"),
                ("MATERIAL:2", "8", "material.technicalStatus"),
            }
        )
    assert selected == expected


async def test_followup_adds_new_short_ids_and_preserves_original_citations():
    """参数: 无。返回: 无，验证补查后 E1 仍指向第一次的同一字段，越权事实无法进入模型。"""
    background = background_receipt(33)
    blockers = blocker_receipt()
    private = fact("CASE:9", "case.caseNo", "PRIVATE")
    private["allowedUsages"] = ["INTERNAL_ONLY"]
    background["facts"].append(private)
    records = background["facts"] + blockers["facts"]
    store = SimpleNamespace(evidence=AsyncMock(return_value=records))
    runtime = SimpleNamespace(context={"store": store, "run": {"run_id": "sandbox"}})
    state = {"basis": BASIS, "receipts": {"case-context": background}}
    first = await prepare_evidence(state, runtime)
    assert "refund.status" not in {item["fieldPath"] for item in first["evidence"].values()}
    state["evidence"] = first["evidence"]
    state["receipts"]["case-blockers"] = blockers
    second = await prepare_evidence(state, runtime)
    assert all(second["evidence"][label] == item for label, item in first["evidence"].items())
    assert "PRIVATE" not in {item["value"] for item in second["evidence"].values()}
    assert second["required"] and second["actions"] == [FINANCE]


@pytest.mark.parametrize(
    ("sentence", "blocked"),
    [
        ("已经到账。", True),
        ("退款已退回原账户。", True),
        ("不能补录凭证但退款已到账。", True),
        ("财务目前无法据此确认这笔退款已到账。", False),
        ("请询问财务，退款到账了吗？", False),
    ],
)
def test_refund_wording_in_offline_reports(sentence, blocked):
    """参数: 调试常见的省略、否定及追问。返回: 核对尚待确认的退款是否被写成确已到账。"""
    case = report_case("summary", sentence)
    if blocked:
        with pytest.raises(AppError) as stopped:
            verify_report(case)
        assert stopped.value.code == "REPORT_REFUND_CONTRADICTION"
    else:
        assert verify_report(case)["report"]["requiresHuman"]
