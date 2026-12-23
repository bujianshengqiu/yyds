"""显式离线替身模型。它执行相同的 LangChain 工具调用协议，输出始终标为离线演示。"""

import json
from typing import Any
from uuid import uuid4

from langchain.messages import AIMessage, HumanMessage
from langchain_core.language_models import BaseChatModel
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field


class ClassroomModel(BaseChatModel):
    """供教师离线运行，不发送外部请求；根据本轮实际取得的证据继续选择工具或交回报告。"""

    # 离线模型只预占固定额度，回执结算为 0。该设置来自本地模型，不接受页面或模型输出传入。
    metadata: dict[str, Any] | None = Field(
        default={"fixed_reservation_tokens": 1000}, exclude=True
    )

    @property
    def _llm_type(self) -> str:
        """参数: 无。返回: 供 LangChain 识别的离线替身模型类型。"""
        return "ai16-classroom"

    def bind_tools(self, tools, **kwargs):
        """参数: 允许的工具定义、框架参数。返回: 当前可按受控工具协议回答的模型。"""
        names = {tool["function"]["name"] for tool in tools}
        if not {
            "get_case_blockers",
            "get_delivery_chain",
            "read_record",
            "InvestigationDraft",
        }.issubset(names):
            raise ValueError("离线替身模型需要案件工具、逐条取证和结构化草稿")
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        """参数: 本轮消息、停止条件与框架选项。返回: 新的只读工具调用或最终报告的合成响应。"""
        packet = json.loads(
            next(m.content for m in reversed(messages) if isinstance(m, HumanMessage))
        )
        seen = packet["queriedTools"]
        calls = []
        # 1. 先取 Java 规定的可办理事项。只有看到了实际回执，才判断是否要进一步查药品。
        if "case-blockers" not in seen:
            name, arguments = "get_case_blockers", {}
        else:
            question = packet["question"].lower()
            delivery = any(
                word in question
                for word in (
                    "换货",
                    "换新",
                    "哪台",
                    "哪件",
                    "哪一台",
                    "哪一件",
                    "当前药品",
                    "批号",
                    "交付",
                    "发货",
                    "签收",
                )
            )
            # 即使客服只问“下一步怎么办”，新证据揭示换货、退回药品或物流异常时也能主动补查。
            for rule in packet["mustExplain"]:
                if rule["code"].startswith(("EXCHANGE_", "DELIVERY_")):
                    delivery = True
            for _, _, field, value, _ in packet["facts"]:
                if field == "case.requestType" and str(value).upper() in {
                    "EXCHANGE",
                    "REPLACEMENT",
                }:
                    delivery = True
            if delivery and "delivery-chain" not in seen:
                name, arguments = "get_delivery_chain", {}
            else:
                # 2. 目录只有字段名。主动选择尚未读取的业务记录，读取后才把字段短号交给草稿。
                sources = [
                    row["sourceKey"]
                    for row in packet["records"]
                    if row["sourceKey"] not in packet["readRecords"]
                    and (
                        row["sourceKey"] in packet["requiredRecords"]
                        or any(not field.startswith("case.") for field in row["fields"])
                    )
                ]
                if sources:
                    calls = [
                        {
                            "name": "read_record",
                            "args": {"sourceKey": source},
                            "id": "demo-" + uuid4().hex,
                            "type": "tool_call",
                        }
                        for source in sources
                    ]
                else:
                    name, arguments = "InvestigationDraft", classroom_draft(packet)
        if not calls:
            calls = [
                {"name": name, "args": arguments, "id": "demo-" + uuid4().hex, "type": "tool_call"}
            ]
        # 虚构的 token 数会误导学生。显式给离线调用记 0，不冒充百炼的账单。
        answer = AIMessage(
            content="",
            tool_calls=calls,
            usage_metadata={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        )
        return ChatResult(generations=[ChatGeneration(message=answer)])


def classroom_draft(packet: dict) -> dict:
    """参数: 实际读过的字段短号和服务端规定。返回: 不含自由文案、逐笔引用的结构化草稿。"""
    # 1. 只选择已读证据；文案由正式 renderer 按这些来源生成。
    report = classroom_report(packet)
    observations = [
        {"code": row["code"], "evidenceIds": row["evidenceIds"]} for row in packet["mustExplain"]
    ]
    refunds = []
    for label, source, field, value, _ in packet["facts"]:
        if field not in {"refund.status", "refund.lookupResult"}:
            continue
        numbers = [
            other
            for other, origin, key, number, _ in packet["facts"]
            if origin == source
            and key == "refund.refundNo"
            and packet["sourceVersions"][label] == packet["sourceVersions"][other]
        ]
        refunds.append(
            {
                "statusEvidence": label,
                "numberEvidence": numbers[0] if numbers else None,
                "actionCode": "CONTACT_FINANCE_FOR_REFUND_RECONCILIATION"
                if value == "UNKNOWN"
                else None,
            }
        )
    # 2. 退款行动由逐笔退款项表达；其他岗位建议仍须引用允许的来源，不能提交自由理由。
    return {
        "observations": observations,
        "refunds": refunds,
        "selectedEvidenceIds": [row[0] for row in packet["facts"]],
        "nextActions": [
            {key: row[key] for key in ("actionCode", "ownerRole", "evidenceIds")}
            for row in report["nextActions"]
            if row["actionCode"] != "CONTACT_FINANCE_FOR_REFUND_RECONCILIATION"
        ],
    }


def classroom_report(packet: dict) -> dict:
    """参数: 已取得的实际字段、Java 要求及可建议动作。返回: 需要人工复核的离线草稿报告。"""
    facts = packet["facts"]
    by_label = {row[0]: row for row in facts}
    observations, actions = [], []
    for rule in packet["mustExplain"]:
        labels = rule["evidenceIds"]
        locations = "、".join(str(by_label[label][2]) for label in labels)
        observations.append(
            {
                "code": rule["code"],
                "evidenceIds": labels,
                "explanation": f"已核对 {locations}，Java 给出的事项为 {rule['code']}。",
            }
        )
    if not observations:
        for label, _, field, value, uses in facts:
            if {"CASE_SUMMARY", "BLOCKER_REASON"}.intersection(uses):
                observations.append(
                    {
                        "code": "CASE_FACT",
                        "explanation": f"{field} 的记录值为 {value}。",
                        "evidenceIds": [label],
                    }
                )
                break
    summary = "离线演示：已核对本案记录，请客服对照来源处理。"
    for label, source, field, value, uses in facts:
        if field == "refund.status" and value == "UNKNOWN" and "NEXT_ACTION" in uses:
            related = [label]
            for other, origin, key, val, _ in facts:
                same_version = packet["sourceVersions"][label] == packet["sourceVersions"][other]
                if origin == source and same_version and key == "refund.refundNo" and val:
                    related.append(other)
            if "CONTACT_FINANCE_FOR_REFUND_RECONCILIATION" in packet["allowedActions"]:
                actions.append(
                    {
                        "actionCode": "CONTACT_FINANCE_FOR_REFUND_RECONCILIATION",
                        "ownerRole": "FINANCE_OPERATOR",
                        "reason": "请财务核对这一笔原退款流水。",
                        "evidenceIds": related,
                    }
                )
                summary = "离线演示：原退款结果待财务核对，当前不能确认到账。"
    for item in observations:
        labels = [k for k in item["evidenceIds"] if "NEXT_ACTION" in by_label[k][4]]
        if item["code"] == "MATERIALS_PENDING" and labels:
            if "FOLLOW_UP_CUSTOMER_MATERIALS" in packet["allowedActions"]:
                actions.append(
                    {
                        "actionCode": "FOLLOW_UP_CUSTOMER_MATERIALS",
                        "ownerRole": "CUSTOMER_SERVICE",
                        "reason": "请按原补件记录核对材料及人工复核进度。",
                        "evidenceIds": labels,
                    }
                )
    if "delivery-chain" in packet["queriedTools"]:
        for label, source, field, value, uses in facts:
            if field == "delivery.isCurrent" and value in (True, 1, "1") and "CASE_SUMMARY" in uses:
                for sn, origin, key, serial, allowed in facts:
                    if "CASE_SUMMARY" not in allowed:
                        continue
                    same_version = packet["sourceVersions"][label] == packet["sourceVersions"][sn]
                    if origin == source and same_version and key == "delivery.serialNo" and serial:
                        observations.append(
                            {
                                "code": "CURRENT_DEVICE",
                                "explanation": f"当前药品的原记录生产批号为 {serial}。",
                                "evidenceIds": [label, sn],
                            }
                        )
    if not observations:
        raise ValueError("离线替身模型缺少可以用于案件说明的证据")
    return {
        "summary": summary,
        "observations": observations,
        "nextActions": actions,
        "requiresHuman": True,
    }
