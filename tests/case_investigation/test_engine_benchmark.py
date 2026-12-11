"""双引擎基准对比测试：同一场景分别走单引擎与多Agent引擎，比较成本与结果一致性。

这些测试不访问网络、不调用真实模型；替身模型按消息特征分流，
同时扮演单引擎执行器和多引擎的Supervisor+子Agent。
"""

import json

import httpx
import pytest
from langchain_core.messages import AIMessage, ToolMessage
from pydantic import SecretStr

from app.investigation_settings import InvestigationSettings
from app.schemas.case_investigation import InvestigationRequest
from app.services.case_investigation import investigate

# 来源速查：JavaScenario与ScriptedModel来自单引擎受控测试；STAGES是阶段->动作映射表。
from tests.case_investigation.test_sync_investigation import JavaScenario
from tests.case_investigation.test_sync_investigation import STAGES


class MultiEngineModel:
    """多引擎替身模型：主管轮回计划JSON，子Agent轮复用单引擎脚本的取证+报告逻辑。

    分流依据：主管消息的System含"调查主管"；子Agent消息与单引擎相同
    （bind_tools只开放两种固定查询，最后一步产出CandidateReport JSON）。
    """

    def __init__(self, scenario):
        """参数: 与单引擎相同的Java回执场景。返回: 无。"""
        self.scenario = scenario
        self.supervisor_calls = 0
        self.subagent_calls = 0
        self.compose_calls = 0
        self.messages = []

    def bind_tools(self, tools, **kwargs):
        """参数: 业务给模型的工具说明。返回: 本替身；子Agent只开放两种固定查询。"""
        assert [item["function"]["name"] for item in tools] == [
            "read_handling_progress",
            "read_refund_progress",
        ]
        return self

    async def ainvoke(self, messages):
        """参数: 主管/子Agent/合成三类对话。返回: 按消息特征分流的三类受控答复。

        分流依据是System提示词文本：主管提示词含"调查主管"；合成提示词含
        "【多Agent证据汇总】"；其余按子Agent处理（与单引擎取证脚本同构）。
        """
        system_text = messages[0].content if isinstance(messages[0].content, str) else ""
        if "调查主管" in system_text:
            return self._answer_supervisor(messages)
        if "【多Agent证据汇总】" in system_text:
            return self._answer_compose(system_text)
        return await self._answer_subagent(messages)

    def _answer_compose(self, system_text):
        """合成轮：从提示词里的证据区取E编号，按阶段拼出候选报告。"""
        self.compose_calls += 1
        evidence_text = system_text.split("报告只能引用其中的E编号：\n", 1)[1]
        evidence_text = evidence_text.split("\n【合成要求】", 1)[0]
        business_facts = json.loads(evidence_text)["businessFacts"]
        fields = {item["fieldPath"]: item for item in business_facts}
        claims = [
            {"claimType": "CASE_TYPE", "evidenceIds": [fields["case.requestType"]["evidenceId"]]},
            {"claimType": "HANDLING_STAGE", "evidenceIds": [fields["handling.stage"]["evidenceId"]]},
        ]
        # 退款案件必须补退款结论claim，否则第5步判REPORT_CLAIM_MISSING（与单引擎同规则）。
        if self.scenario.case_type == "RETURN_REFUND":
            claims.append(
                {
                    "claimType": "REFUND_SUCCEEDED"
                    if self.scenario.stage == "REFUNDED"
                    else "REFUND_PENDING",
                    "evidenceIds": [
                        item["evidenceId"]
                        for key, item in fields.items()
                        if key.startswith(("refund.", "refundFact."))
                    ],
                }
            )
        candidate = {
            "caseType": self.scenario.case_type,
            "progressCode": self.scenario.stage,
            "suggestedActionCode": STAGES[self.scenario.stage][1],
            "confirmedFacts": claims,
            "refundAmountFen": 189900 if self.scenario.case_type == "RETURN_REFUND" else None,
            "currency": "CNY" if self.scenario.case_type == "RETURN_REFUND" else None,
            "evidenceIds": [item["evidenceId"] for item in business_facts],
        }
        return AIMessage(content=json.dumps(candidate, ensure_ascii=False))

    def _answer_supervisor(self, messages):
        """主管轮：首轮产出erp_fact任务计划，补查轮回空数组（复核通过）。"""
        self.supervisor_calls += 1
        self.messages = messages
        if self.supervisor_calls == 1:
            plan = [
                {
                    "taskId": "t1",
                    "agentName": "erp_fact",
                    "objective": "核实当前办理阶段与下一步动作",
                    "dependsOn": [],
                    "requiredTools": ["read_handling_progress"],
                    "attemptId": 1,
                }
            ]
            return AIMessage(content=json.dumps(plan, ensure_ascii=False))
        return AIMessage(content="[]")

    async def _answer_subagent(self, messages):
        """子Agent轮：与单引擎ScriptedModel相同——先取证再交结构化候选。"""
        self.subagent_calls += 1
        self.messages = messages
        tools = [item for item in messages if isinstance(item, ToolMessage)]
        name = "read_handling_progress"
        if tools and self.scenario.case_type == "RETURN_REFUND":
            name = "read_refund_progress"
        needed = 2 if self.scenario.case_type == "RETURN_REFUND" else 1
        if len(tools) < needed:
            return AIMessage(
                content="",
                tool_calls=[
                    {"name": name, "args": {}, "id": "call-sub-1", "type": "tool_call"}
                ],
            )
        # 汇总案件概况回执与工具回执里的事实，构造候选报告（与单引擎同构）。
        summary = json.loads(messages[2].content.split("：", 1)[1])
        evidence = list(summary["facts"])
        for message in tools:
            evidence.extend(json.loads(message.content)["facts"])
        fields = {item["fieldPath"]: item for item in evidence}
        claims = [
            {"claimType": "CASE_TYPE", "evidenceIds": [fields["case.requestType"]["evidenceId"]]},
            {"claimType": "HANDLING_STAGE", "evidenceIds": [fields["handling.stage"]["evidenceId"]]},
        ]
        candidate = {
            "caseType": self.scenario.case_type,
            "progressCode": self.scenario.stage,
            "suggestedActionCode": STAGES[self.scenario.stage][1],
            "confirmedFacts": claims,
            "refundAmountFen": 189900 if self.scenario.case_type == "RETURN_REFUND" else None,
            "currency": "CNY" if self.scenario.case_type == "RETURN_REFUND" else None,
            "evidenceIds": [item["evidenceId"] for item in evidence],
        }
        return AIMessage(content=json.dumps(candidate, ensure_ascii=False))


async def run_engine(engine_mode, scenario=None):
    """参数: 引擎模式和Java场景。返回: 七步主线结果（两引擎共用Service入口）。"""
    scenario = scenario or JavaScenario()
    if engine_mode == "single":
        from tests.case_investigation.test_sync_investigation import ScriptedModel

        model = ScriptedModel(scenario)
    else:
        model = MultiEngineModel(scenario)
    settings = InvestigationSettings(
        _env_file=None,
        ai_service_token=SecretStr("service-secret"),
        investigation_engine_mode=engine_mode,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(scenario.handle)) as http:
        result = await investigate(
            InvestigationRequest(caseId="501", question="现在进展怎样，下一步谁处理？"),
            "Bearer login-secret.signature",
            "4",
            "trace-test",
            {
                "http": http,
                "settings": settings,
                "model": model,
                "modelName": "unit-test-only",
                "modelTimeout": 0.05,
            },
        )
    return result, scenario, model


@pytest.mark.parametrize(("case_type", "stage"), [
    ("REPAIR", "NOT_CREATED"),
    ("REPAIR", "WAITING_DELIVERY"),
    ("RETURN_REFUND", "REFUND_PENDING"),
    ("RETURN_REFUND", "REFUNDED"),
])
async def test_both_engines_agree_on_report(case_type, stage):
    """两种引擎对同一场景给出一致的结论：阶段与建议动作完全相同。"""
    single, _, _ = await run_engine("single", JavaScenario(case_type, stage))
    multi, _, _ = await run_engine("multi", JavaScenario(case_type, stage))
    assert single["report"]["progressCode"] == stage
    assert multi["report"]["progressCode"] == stage
    assert single["report"]["suggestedActionCode"] == multi["report"]["suggestedActionCode"]
    assert single["report"]["caseType"] == multi["report"]["caseType"]
    assert multi["report"]["refundAmountFen"] == single["report"]["refundAmountFen"]


async def test_multi_engine_orchestration_is_visible():
    """多引擎结果带编排轨迹：计划轮+派发轮，erp_fact任务全部成功。"""
    result, _, model = await run_engine("multi", JavaScenario())
    rounds = result["orchestration"]["rounds"]
    assert len(rounds) >= 2
    # 计划轮与派发轮都要有；状态只在派发轮里有意义。
    kinds = [round_["kind"] for round_ in rounds]
    assert "PLAN" in kinds and "DISPATCH" in kinds
    dispatch_tasks = [
        task for round_ in rounds if round_["kind"] == "DISPATCH" for task in round_["tasks"]
    ]
    assert dispatch_tasks[0]["agentName"] == "erp_fact"
    assert all(task["status"] == "OK" for task in dispatch_tasks)
    # 主管至少调用一次规划+一次复核；子Agent完成取证与报告；合成一次。
    assert model.supervisor_calls >= 2
    assert model.subagent_calls >= 2
    assert model.compose_calls == 1


async def test_multi_engine_tool_calls_match_scenario_route():
    """多引擎的Java查询次数与单引擎同源：退款案多一次退款进度查询。"""
    for case_type, stage, expected in [
        ("REPAIR", "NOT_CREATED", 2),
        ("RETURN_REFUND", "REFUND_PENDING", 3),
    ]:
        single, java_single, _ = await run_engine("single", JavaScenario(case_type, stage))
        multi, java_multi, _ = await run_engine("multi", JavaScenario(case_type, stage))
        # agent-tools是Java事实查询的固定路径前缀（load_case+业务进度查询都走它）。
        query_paths = [path for path, _ in java_single.calls if "agent-tools" in path]
        multi_query_paths = [path for path, _ in java_multi.calls if "agent-tools" in path]
        assert len(query_paths) == expected
        assert len(multi_query_paths) == expected
        assert single["report"]["progressCode"] == multi["report"]["progressCode"] == stage
