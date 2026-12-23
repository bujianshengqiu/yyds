"""双引擎基准对比测试：同一场景分别走单引擎与多Agent引擎，比较成本与结果一致性。

这些测试不访问网络、不调用真实模型；替身模型按消息特征分流，
同时扮演单引擎执行器和多引擎的Supervisor+子Agent。
"""

import json
import math
from time import perf_counter

import httpx
import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from pydantic import SecretStr

from app.errors import AppError
from app.investigation_settings import InvestigationSettings
from app.schemas.case_investigation import InvestigationRequest
from app.services.case_investigation import investigate
from tests.case_investigation.test_sync_investigation import STAGES, JavaScenario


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
            {
                "claimType": "HANDLING_STAGE",
                "evidenceIds": [fields["handling.stage"]["evidenceId"]],
            },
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
                tool_calls=[{"name": name, "args": {}, "id": "call-sub-1", "type": "tool_call"}],
            )
        # 汇总案件概况回执与工具回执里的事实，构造候选报告（与单引擎同构）。
        summary = json.loads(messages[2].content.split("：", 1)[1])
        evidence = list(summary["facts"])
        for message in tools:
            evidence.extend(json.loads(message.content)["facts"])
        fields = {item["fieldPath"]: item for item in evidence}
        claims = [
            {"claimType": "CASE_TYPE", "evidenceIds": [fields["case.requestType"]["evidenceId"]]},
            {
                "claimType": "HANDLING_STAGE",
                "evidenceIds": [fields["handling.stage"]["evidenceId"]],
            },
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


class ModelMeter:
    """包住替身模型，记录每次模型调用的Token估算与调用次数。

    为什么用包装而不是改替身：ScriptedModel/MultiEngineModel 被多个测试共用，
    在里面加计数会改变其他测试的语义；包装只在本基准文件内生效。
    Token口径：langchain_core的count_tokens_approximately按字符估算，
    不联网、不加载分词模型，只用于两引擎之间的相对比较。
    """

    def __init__(self, model):
        """参数: 真正的替身模型。返回: 无；计数从零开始。"""
        self.model = model
        self.calls = 0
        self.tokens = 0

    def bind_tools(self, tools, **kwargs):
        """参数: 工具声明。返回: 自身；保持链式调用可用。"""
        self.model.bind_tools(tools, **kwargs)
        return self

    async def ainvoke(self, messages):
        """参数: 本次对话消息。返回: 替身模型答复；同时累计提示词与答复Token。"""
        self.calls += 1
        self.tokens += count_tokens_approximately(messages)
        answer = await self.model.ainvoke(messages)
        if isinstance(answer, AIMessage):
            self.tokens += count_tokens_approximately([answer])
        return answer


async def run_engine(engine_mode, scenario=None):
    """参数: 引擎模式和Java场景。返回: 七步主线结果（两引擎共用Service入口）。

    这是既有测试沿用的函数形状：结果、Java场景、替身模型。
    """
    result, scenario, meter = await run_engine_metered(engine_mode, scenario)
    return result, scenario, meter.model


async def run_engine_metered(engine_mode, scenario=None):
    """参数: 引擎模式和Java场景。返回: 结果、场景和ModelMeter计量器。

    与run_engine的唯一区别是把模型包在ModelMeter里，
    这样才能在同一份证据上比较两引擎的模型调用次数与Token消耗。
    """
    scenario = scenario or JavaScenario()
    if engine_mode == "single":
        from tests.case_investigation.test_sync_investigation import ScriptedModel

        raw_model = ScriptedModel(scenario)
    else:
        raw_model = MultiEngineModel(scenario)
    meter = ModelMeter(raw_model)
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
                "model": meter,
                "modelName": "unit-test-only",
                "modelTimeout": 0.05,
            },
        )
    return result, scenario, meter


@pytest.mark.parametrize(
    ("case_type", "stage"),
    [
        ("REPAIR", "NOT_CREATED"),
        ("REPAIR", "WAITING_DELIVERY"),
        ("RETURN_REFUND", "REFUND_PENDING"),
        ("RETURN_REFUND", "REFUNDED"),
    ],
)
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
    # 复核阶段因"全部OK且无缺口"被确定性短路，不再产生模型往返（降本目标1），
    # 所以主管调用次数必须恰好等于规划那一次：多一次就说明短路没生效。
    assert model.supervisor_calls == 1
    # 计划点名的工具全部在ERP白名单内，erp_fact走确定性直调快路径（降本目标2），
    # 不启动LLM循环，因此子Agent的模型调用次数为0；取证本身已由上面的OK状态与
    # 工具调用路径断言覆盖。
    assert model.subagent_calls == 0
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


# ========== Phase 4：双引擎基准对比 ==========
# 四类用例对应计划里点名的业务形态；中途漂移单独处理（两引擎都必须拒绝发布）。
BENCHMARK_SCENARIOS = [
    ("纯退款", "RETURN_REFUND", "REFUNDED", False),
    ("破损批号不符", "REPAIR", "WAITING_DELIVERY", False),
    ("近效期复合申诉", "RETURN_REFUND", "REFUND_PENDING", False),
    ("中途快照漂移", "REPAIR", "WAITING_DELIVERY", True),
]

# 每类用例重复次数：替身模型在本进程内同步返回，重复主要用于拿分位数。
BENCHMARK_ROUNDS = 5


def percentile(values, ratio):
    """参数: 已排序的样本列表与分位比例(0~1)。返回: 该分位的耗时毫秒值。

    这里用"最近秩"取法（向上取整），样本很少时也能取到真实观测值，
    不用线性插值，避免报出一个从未发生过的耗时。
    """
    if not values:
        raise ValueError("分位数需要至少一个样本")
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(ratio * len(ordered)) - 1))
    return ordered[index]


async def measure_engine(engine_mode, case_type, stage, drift, rounds=BENCHMARK_ROUNDS):
    """参数: 引擎模式、案件类型、阶段、是否制造漂移、重复次数。
    返回: 该类用例的耗时、模型调用次数、Token估算、一次通过率与证据完整率。

    一次通过率口径：七步主线一次跑完并发布报告即算通过；
    漂移用例两引擎都应被第6步拦下，因此通过率为0是预期结果而不是缺陷。
    证据完整率口径：报告引用的证据编号能全部在本轮取证集合中找到的比例。
    报告本来只引用支撑结论的字段，不会引用全部事实，所以这里衡量的是
    "引用有没有凭空编造或指向本轮不存在的来源"，而不是"用掉了多少条事实"。
    """
    durations = []
    model_calls = 0
    tokens = 0
    passed = 0
    coverage = []
    for _ in range(rounds):
        scenario = JavaScenario(case_type, stage)
        scenario.changed_basis = drift
        started = perf_counter()
        try:
            result, _, meter = await run_engine_metered(engine_mode, scenario)
        except AppError as error:
            # 只有漂移用例允许（且必须）失败；其他用例失败说明引擎行为不一致。
            durations.append((perf_counter() - started) * 1000)
            if drift and error.code == "BASIS_CHANGED":
                continue
            raise
        durations.append((perf_counter() - started) * 1000)
        passed += 1
        model_calls += meter.calls
        tokens += meter.tokens
        available = {item["evidenceId"] for item in result["evidence"]}
        cited = set(result["report"]["evidenceIds"])
        # 引用为空或引用到本轮不存在的编号都算证据不完整。
        coverage.append(len(cited & available) / len(cited) if cited else 0.0)
    return {
        "engine": engine_mode,
        "p50": percentile(durations, 0.50),
        "p95": percentile(durations, 0.95),
        "modelCalls": model_calls / rounds,
        "tokens": tokens / rounds if passed else 0,
        "passRate": passed / rounds,
        "coverage": (sum(coverage) / len(coverage)) if coverage else 0.0,
    }


@pytest.mark.parametrize(("label", "case_type", "stage", "drift"), BENCHMARK_SCENARIOS)
async def test_both_engines_benchmark_same_scenario(label, case_type, stage, drift):
    """四类业务场景下两引擎结论一致，并给出可比较的成本与质量指标。

    参数: label是中文场景名，case_type/stage是受控Java事实，drift表示是否制造依据漂移。
    返回: 无；断言两引擎在同一场景下的业务结论完全相同，且多引擎的模型开销不高于单引擎。
    """
    single = await measure_engine("single", case_type, stage, drift)
    multi = await measure_engine("multi", case_type, stage, drift)
    # 1、业务结论必须一致：漂移场景两引擎都应发布失败（通过率0）。
    assert single["passRate"] == multi["passRate"] == (0 if drift else 1), label
    # 2、降本口径：确定性短路 + 直调快路径生效后，多Agent不再"必然更贵"。
    #    旧断言要求多引擎严格多花模型调用，那是优化前的行为；现在要求它不高于单引擎，
    #    并且Token不高于单引擎——这才是本次优化的验收目标。
    if not drift:
        assert multi["modelCalls"] <= single["modelCalls"], label
        assert multi["tokens"] <= single["tokens"], label
    # 3、证据完整率两边都要100%：报告引用的编号必须都能在本轮取证集合里找到。
    if not drift:
        assert single["coverage"] == multi["coverage"] == 1.0, label
    # 4、分钟级以下的本地耗时没有业务含义，只要求是正的有限值。
    for metric in (single, multi):
        assert 0 < metric["p50"] < metric["p95"] or metric["p50"] == metric["p95"]


async def test_benchmark_report_is_reproducible():
    """把四类场景的实测数据整理成一张表，供文档与简历引用。

    参数: 无。返回: 无；断言表格行数与场景数一致，并至少包含一个漂移用例。
    """
    rows = []
    for label, case_type, stage, drift in BENCHMARK_SCENARIOS:
        single = await measure_engine("single", case_type, stage, drift)
        multi = await measure_engine("multi", case_type, stage, drift)
        rows.append(
            {
                "场景": label,
                "单一引擎P50(ms)": round(single["p50"], 2),
                "单一引擎P95(ms)": round(single["p95"], 2),
                "多AgentP50(ms)": round(multi["p50"], 2),
                "多AgentP95(ms)": round(multi["p95"], 2),
                "单一引擎模型调用": single["modelCalls"],
                "多Agent模型调用": multi["modelCalls"],
                "单一引擎Token": single["tokens"],
                "多AgentToken": multi["tokens"],
                "一次通过率": f"{single['passRate']}/{multi['passRate']}",
                "证据完整率": f"{single['coverage']:.2f}/{multi['coverage']:.2f}",
            }
        )
    # 漂移用例两引擎都应0通过；其余3类都应1通过。
    assert len(rows) == len(BENCHMARK_SCENARIOS) == 4
    assert any(row["一次通过率"] == "0.0/0.0" for row in rows)
    assert sum(1 for row in rows if row["一次通过率"] == "1.0/1.0") == 3
    print(json.dumps(rows, ensure_ascii=False, indent=2))
