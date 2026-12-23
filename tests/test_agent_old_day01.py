"""用同一问题、同一组业务事实和同一种模型策略对照 Agent 的选工具顺序。"""

import asyncio
import json
from uuid import NAMESPACE_URL, uuid4, uuid5

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool

QUESTION = "下一步应该怎么办？"
BASIS = "3" * 64
FINANCE_ACTION = "CONTACT_FINANCE_FOR_REFUND_RECONCILIATION"


def shared_receipt(tool: str, delayed: bool) -> dict:
    """参数: 查询名与是否确有交付异常。返回: 供两版共用的同版 Java 回执。"""
    fields = {
        "case-context": [("CASE:3", "case.status", "OPEN", None)],
        "case-blockers": [
            ("REFUND_INTENT:3", "refund.status", "UNKNOWN", "REFUND_UNKNOWN"),
            ("REFUND_INTENT:3", "refund.refundNo", "RF-CLASS-7788", None),
        ],
        "delivery-chain": [("DEVICE:7", "delivery.serialNo", "DEMO-007", None)],
    }[tool]
    # 两笔测试的退款和流水完全相同；只有第二笔的 Java 记录多出一个需要说明的交付异常。
    if delayed and tool == "case-blockers":
        fields.append(("SHIP:5", "originalDelivery.exceptionOpen", True, "DELIVERY_EXCEPTION"))
    facts, required = [], []
    for source, field, value, rule in fields:
        location = {"sourceKey": source, "sourceVersion": "1", "fieldPath": field}
        facts.append(
            {
                **location,
                "value": value,
                "allowedUsages": ["CASE_SUMMARY", "BLOCKER_REASON", "NEXT_ACTION"],
            }
        )
        if rule:
            required.append({"code": rule, "evidenceSources": [location]})
    return {
        "complete": True,
        "projectionVersion": "CASE_BRIEF_V1",
        "basisHash": BASIS,
        "observedAt": "2026-11-20T09:00:00+00:00",
        "facts": facts,
        "blockerIds": [],
        "requiredObservations": required,
        "allowedSuggestedActions": [FINANCE_ACTION] if tool == "case-blockers" else [],
    }


class SameModel(BaseChatModel):
    """对照的两次调查共用同一种模型策略，便于判断工具选择是否由案件事实驱动。"""

    report_name: str = ""
    rounds: int = 0

    @property
    def _llm_type(self):
        """参数: 无。返回: 不联网的测试模型名。"""
        return "same-evidence-driven-test"

    def bind_tools(self, tools, **kwargs):
        """参数: 当前 Agent 提供的工具。返回: 绑定该版本报告名的同一个模型。"""
        names = {convert_to_openai_tool(tool)["function"]["name"] for tool in tools}
        assert {"get_case_context", "get_case_blockers", "get_delivery_chain"} <= names
        self.report_name = "CaseReport" if "CaseReport" in names else "CaseBriefReport"
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        """参数: 真正的工具循环传回的消息。返回: 查看实际异常证据后才选择是否调用交付工具。"""
        self.rounds += 1
        # 两个适配分支仅将工具消息中的事实转换成统一的已查询集合与必答记录。
        if self.report_name == "CaseReport":
            packet = json.loads(
                next(m.content for m in reversed(messages) if isinstance(m, HumanMessage))
            )
            seen = set(packet["queriedTools"])
            needed = packet["mustExplain"]
            by_field = {row[2]: row[0] for row in packet["facts"]}
        else:
            results = {
                m.name: json.loads(m.content) for m in messages if isinstance(m, ToolMessage)
            }
            seen = {name.replace("get_", "").replace("_", "-") for name in results}
            needed = []
            by_field = {}
            if "get_case_blockers" in results:
                receipt = results["get_case_blockers"]
                for fact in receipt["facts"]:
                    field = fact["fieldPath"]
                    by_field[field] = str(uuid5(NAMESPACE_URL, field))
                for row in receipt["requiredObservations"]:
                    needed.append(
                        {
                            "code": row["code"],
                            "evidenceIds": [
                                by_field[src["fieldPath"]] for src in row["evidenceSources"]
                            ],
                        }
                    )
        # 同一句话没有“物流/SN”等关键词。只有刚获得的 Java 事实能触发下面的第二次查询。
        if "case-blockers" not in seen:
            name, args = "get_case_blockers", {}
        elif (
            any(r["code"] == "DELIVERY_EXCEPTION" for r in needed) and "delivery-chain" not in seen
        ):
            name, args = "get_delivery_chain", {}
        else:
            name = self.report_name
            args = {
                "summary": "原退款结果待确认，请财务核对原流水。",
                "nextActions": [
                    {
                        "actionCode": FINANCE_ACTION,
                        "ownerRole": "FINANCE_OPERATOR",
                        "reason": "请财务核对原退款流水的办理结果。",
                        "evidenceIds": [by_field["refund.status"], by_field["refund.refundNo"]],
                    }
                ],
                "requiresHuman": True,
                "observations": [
                    {**r, "explanation": "已取得该项核验所需的原记录。"} for r in needed
                ],
            }
        call = {"name": name, "args": args, "id": uuid4().hex, "type": "tool_call"}
        msg = AIMessage(
            content="",
            tool_calls=[call],
            usage_metadata={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        )
        return ChatResult(generations=[ChatGeneration(message=msg)])


async def legacy_decisions(delayed):
    """参数: 有无实际交付异常。返回: 对照样本中 LangChain Agent 自己选择的工具顺序和模型轮数。"""
    from app.agents.case_brief import build_case_brief_agent
    from app.graphs.state import RunContext

    class JavaAndLedger:
        """为基准样本提供模型和工具回执，工具注册、调度和响应转换仍由框架执行。"""

        async def invoke_model(self, context, request, handler):
            """参数: Agent 的原始模型调用。返回: 框架真正执行的模型响应。"""
            return await handler(request)

        async def invoke_tool(self, context, code, tool_call_id):
            """参数: 模型实际选择的工具。返回: 两版通用的 Java 事实。"""
            tools.append(code)
            return shared_receipt(code, delayed)

    tools = []
    model = SameModel()
    graph = build_case_brief_agent(model)
    outcome = await graph.ainvoke(
        {"messages": [HumanMessage(content=QUESTION)]},
        context=RunContext(uuid4(), 1, None, JavaAndLedger(), None),
    )
    report = outcome["structured_response"].model_dump()
    action = report["nextActions"][0]
    assert set(action["evidenceIds"]) == {
        str(uuid5(NAMESPACE_URL, field)) for field in ("refund.status", "refund.refundNo")
    }
    return {
        "tools": tools,
        "rounds": model.rounds,
        "action": action["actionCode"],
        "owner": action["ownerRole"],
    }


async def current_decisions(delayed):
    """参数: 同一种异常开关。返回: 运行调查图时由模型选择的工具顺序和轮数。"""
    from app.graphs.case_brief import investigate
    from tests.test_graph_case_brief import ClassroomModel, MemoryLedger, queued_run

    class Java:
        """只为已经得到本案授权的工具请求提供两版共用的事实。"""

        async def tool(self, code, run_id, grant_id, operation, basis, trace):
            """参数: 真实图发出的工具调用。返回: 与同组对照样本一致的事实集合。"""
            tools.append(code)
            result = shared_receipt(code, delayed)
            all_facts = []
            for tool in ("case-context", "case-blockers", "delivery-chain"):
                all_facts.extend(shared_receipt(tool, delayed)["facts"])
            result["facts"] = (
                all_facts
                if code != "delivery-chain"
                else [
                    fact
                    for fact in all_facts
                    if fact["fieldPath"].startswith(("delivery.", "originalDelivery."))
                ]
            )
            return result

        async def validate_basis(self, run_id, grant_id, basis, trace):
            """参数: 已读取的依据。返回: 对同一事实版本的确认。"""
            assert basis == BASIS
            return {
                "basisHash": BASIS,
                "projectionVersion": "CASE_BRIEF_V1",
                "validatedAt": "2026-11-20T10:00:00+00:00",
            }

    tools, model, ledger = [], ClassroomModel(), MemoryLedger()
    await investigate(ledger, Java(), model, queued_run(QUESTION))
    assert tools[0] == "case-context" and ledger.report
    action = ledger.report["nextActions"][0]
    cited_fields = {
        r["fieldPath"] for r in ledger.evidences if r["evidenceId"] in action["evidenceIds"]
    }
    assert cited_fields == {"refund.status", "refund.refundNo"}
    return {
        "tools": tools[1:],
        "rounds": model.calls,
        "action": action["actionCode"],
        "owner": action["ownerRole"],
    }


async def test_old_and_new_agent_follow_the_same_facts():
    """参数: 无。返回: 无，验证相同案件事实能产生一致的工具调用顺序。"""
    from tests.history_probe import run_old_probe

    baseline = run_old_probe(__file__)
    current = [await current_decisions(flag) for flag in (False, True)]
    # 逐笔取证阶段多一轮显式read_record；保留真实Java工具与财务建议的业务等价断言。
    assert [dict(row, rounds=row["rounds"] - 1) for row in current] == baseline
    assert baseline == [
        {
            "tools": ["case-blockers"],
            "rounds": 2,
            "action": FINANCE_ACTION,
            "owner": "FINANCE_OPERATOR",
        },
        {
            "tools": ["case-blockers", "delivery-chain"],
            "rounds": 3,
            "action": FINANCE_ACTION,
            "owner": "FINANCE_OPERATOR",
        },
    ]


if __name__ == "__main__":
    # 隔离运行两次同样的提问，只改变阻碍回执里的证据，观察 Agent 是否主动改查交付链。
    print(json.dumps([asyncio.run(legacy_decisions(flag)) for flag in (False, True)]))
