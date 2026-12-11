"""使用真实 LangGraph 和 LangChain；只有外部 Java、付费模型和数据库换成课堂样本。"""

import json
from copy import deepcopy
from uuid import uuid4, uuid5

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver

from app.errors import AppError
from app.graphs.case_brief import investigate, verify_report
from tests.case_investigation.offline_model import ClassroomModel as OfflineModel

BASIS = "a" * 64
TIME = "2026-11-21T08:00:00+00:00"
ACTION = "CONTACT_FINANCE_FOR_REFUND_RECONCILIATION"


def case_receipt(code: str) -> dict:
    """参数: Java 工具码。返回: 标记为课堂样本的退货退款事实回执。"""
    usages = ["CASE_SUMMARY", "BLOCKER_REASON", "NEXT_ACTION"]
    values = {
        "case-context": [("CASE:1", "case.status", "OPEN")],
        "case-blockers": [
            ("REFUND:1", "refund.status", "UNKNOWN"),
            ("REFUND:1", "refund.refundNo", "DEMO-1"),
        ],
        "delivery-chain": [("DELIVERY:1", "delivery.serialNo", "DEMO-SN")],
    }
    facts = [
        {
            "sourceKey": source,
            "sourceVersion": "2",
            "fieldPath": field,
            "value": value,
            "allowedUsages": usages,
        }
        for source, field, value in values[code]
    ]
    rules = []
    if code == "case-blockers":
        source = {"sourceKey": "REFUND:1", "sourceVersion": "2", "fieldPath": "refund.status"}
        rules.append({"code": "REFUND_UNKNOWN", "evidenceSources": [source]})
    return {
        "basisHash": BASIS,
        "complete": True,
        "projectionVersion": "CASE_BRIEF_V1",
        "observedAt": TIME,
        "facts": facts,
        "blockerIds": [],
        "requiredObservations": rules,
        "allowedSuggestedActions": [ACTION] if rules else [],
    }


class ClassroomModel(OfflineModel):
    """测试驱动器。正常时使用教师可启动的模型；错误模式覆盖可控的模型回执。"""

    calls: int = 0
    mode: str = "success"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        """参数: LangChain 消息和框架选项。返回: 记录回合数并按所选模式响应的课堂模型输出。"""
        self.calls += 1
        if self.mode == "timeout":
            raise TimeoutError
        # 验证从第二轮开始，真正的 AI 工具调用与每一个 ToolMessage 的回执相互对应。
        decisions = [item for item in messages if isinstance(item, AIMessage)]
        feedback = [item for item in messages if isinstance(item, ToolMessage)]
        if decisions:
            assert [item.tool_call_id for item in feedback] == [
                c["id"] for c in decisions[-1].tool_calls
            ]
            assert all(json.loads(item.content)["complete"] for item in feedback)
        result = super()._generate(messages, stop, run_manager, **kwargs)
        answer = result.generations[0].message
        if self.mode == "parallel" and answer.tool_calls[0]["name"] == "get_case_blockers":
            answer.tool_calls.append(
                {
                    "name": "get_delivery_chain",
                    "args": {},
                    "id": "parallel-delivery",
                    "type": "tool_call",
                }
            )
        if self.mode == "inject":
            answer.tool_calls[0]["args"] = {"caseId": "999"}
        if self.mode == "invent" and answer.tool_calls[0]["name"] == "InvestigationDraft":
            answer.tool_calls[0]["args"]["observations"][0]["evidenceIds"] = ["E9999"]
        if self.mode == "unstructured":
            answer.tool_calls = []
        if self.mode == "skip":
            answer.tool_calls[0]["name"] = "InvestigationDraft"
            answer.tool_calls[0]["args"] = {
                "observations": [],
                "refunds": [],
            }
        return result


class ClassroomJava:
    """受控工具端。保存进来的工具名与案件依据，方便断言发起了哪些真实调用。"""

    def __init__(self, *, change_on_publish=False, empty_delivery=False):
        """参数: 是否在发布时更改事实、是否令交付记录为空。返回: 无，准备测试端。"""
        self.tools = []
        self.checks = 0
        self.change = change_on_publish
        self.empty_delivery = empty_delivery

    async def tool(self, code, run_id, grant_id, operation, basis, trace):
        """参数: 已获授权的工具请求。返回: 原案件的样本回执。"""
        assert grant_id and trace
        assert basis == (None if code == "case-context" else BASIS)
        self.tools.append(code)
        receipt = case_receipt(code)
        if self.empty_delivery and code == "delivery-chain":
            receipt["facts"] = []
        return receipt

    async def validate_basis(self, run_id, grant_id, basis, trace):
        """参数: 原任务、授权、依据摘要和追踪号。返回: 核验回执，依据已变化时拒绝。"""
        self.checks += 1
        if self.change and self.checks == 2:
            raise AppError("BASIS_CHANGED", "样本已变更", 409)
        return {"basisHash": basis, "projectionVersion": "CASE_BRIEF_V1", "validatedAt": TIME}


def complete_case_receipt(code, *, empty_delivery=False):
    """参数: 工具码及交付是否为空。返回: 与真实Java一致的完整背景/阻塞投影和交付子集。"""
    receipt = case_receipt(code)
    if code in ("case-context", "case-blockers"):
        receipt["facts"] = (
            case_receipt("case-context")["facts"] + case_receipt("case-blockers")["facts"]
        )
        if not empty_delivery:
            receipt["facts"] += case_receipt("delivery-chain")["facts"]
    elif empty_delivery:
        receipt["facts"] = []
    return receipt


class RecordJava(ClassroomJava):
    """新主图的完整快照替身；旧知识测试仍可独立使用ClassroomJava。"""

    async def tool(self, code, run_id, grant_id, operation, basis, trace):
        """参数: 固定案件工具请求。返回: 与当前目录一致的完整快照。"""
        await super().tool(code, run_id, grant_id, operation, basis, trace)
        return complete_case_receipt(code, empty_delivery=self.empty_delivery)


class MemoryLedger:
    """内存账本只供图测试。生产账本、锁与加密由 PostgreSQL 集成测试单独检验。"""

    def __init__(self):
        """参数: 无。返回: 无，初始化空账本。"""
        self.attempts = {}
        self.results = {}
        self.evidences = []
        self.report = None
        self.unknown = set()

    async def start_call(self, run, kind, name, op, basis, reserve=0, tool_call_id=None):
        """参数: 任务、稳定操作号和预算。返回: 原回执；无法确认外发结果时停止。"""
        if op in self.unknown:
            raise AppError("OPERATION_UNKNOWN", "待人工查明", 409)
        self.attempts[op] = kind, name
        if kind == "MODEL":
            assert 0 < reserve <= 16_000
        return op, self.results.get(op)

    async def save_tool_evidence(self, run, op, payload):
        """参数: 任务、调用编号、工具回执。返回: 无，保存本次回执及其可引用的事实。"""
        self.results[op] = payload
        for fact in payload["facts"]:
            self.evidences.append(
                {
                    **fact,
                    "evidenceId": str(
                        uuid5(
                            run["run_id"],
                            json.dumps(
                                [fact["sourceKey"], fact["sourceVersion"], fact["fieldPath"]]
                            ),
                        )
                    ),
                    "basisHash": payload["basisHash"],
                }
            )

    async def record_model_reply(
        self, run, op, payload, *, usage=None, provider_request_id=None, error_code=None
    ):
        """参数: 模型真实回执、用量、请求号与错误码。返回: 无；正常回执可在恢复时重放。"""
        assert usage["total_tokens"] == 0
        if error_code:
            self.attempts[op] = "FAILED", error_code
        else:
            self.results[op] = deepcopy(payload)

    async def fail_call(self, run, kind, op, code, uncertain, status_code=None):
        """参数: 原任务、操作号、失败原因和不确定标记。返回: 无，对不明外发设防重限制。"""
        if uncertain:
            self.unknown.add(op)

    async def evidence(self, run_id):
        """参数: 当前任务。返回: 样本中已落账的全部事实。"""
        return self.evidences

    async def publish(self, run, report, observed_at):
        """参数: 原任务、正式报告与核验时间。返回: 无，保存发布结果。"""
        self.report = report


def queued_run(question="这笔退款如何办理？"):
    """参数: 客服问题。返回: 模拟 Worker 领取后得到的任务。"""
    return {
        "run_id": uuid4(),
        "question": question,
        "trace_id": "classroom",
        "grant": {"grantId": str(uuid4())},
        "model_config": {"provider": "scripted", "maxOutputTokens": 1500},
    }


async def test_real_graph_reads_java_and_replays_confirmed_model():
    """参数: 无。返回: 无，通过断言确认查询范围、模型调用次数和证据回放。"""
    db, java, model = MemoryLedger(), RecordJava(), ClassroomModel()
    run = queued_run("退款现在怎样？目前是哪件药品、批号是多少？")
    await investigate(db, java, model, run)
    assert java.tools == ["case-context", "case-blockers", "delivery-chain"]
    assert model.calls == 4 and java.checks == 6
    evidence_ids = {row["evidenceId"] for row in db.evidences}
    assert set(db.report["sourceEvidenceIds"]) == evidence_ids
    assert set(db.report["nextActions"][0]["evidenceIds"]) <= evidence_ids
    assert db.report["modelSource"] == "SCRIPTED" and db.report["basisHash"] == BASIS
    await investigate(db, java, model, run)
    assert len(java.tools) == 3 and model.calls == 4 and java.checks == 12


@pytest.mark.parametrize(
    "mode,code",
    [
        ("invent", "REPORT_EVIDENCE_INVALID"),
        ("unstructured", "REPORT_SCHEMA_INVALID"),
        ("timeout", "MODEL_OUTCOME_UNKNOWN"),
        ("inject", "TOOL_ARGUMENTS_INVALID"),
        ("skip", "REPORT_TOOL_REQUIRED"),
    ],
)
async def test_bad_model_never_publishes(mode, code):
    """参数: 模拟错误类型、预期错误码。返回: 无，通过断言确认没有误发布或重复调用。"""
    db, java, model = MemoryLedger(), RecordJava(), ClassroomModel(mode=mode)
    run = queued_run()
    with pytest.raises(AppError) as failure:
        await investigate(db, java, model, run)
    assert failure.value.code == code and db.report is None
    assert model.calls == (3 if mode == "invent" else 1)
    assert len(java.tools) == (2 if mode == "invent" else 1)
    if mode == "unstructured":
        assert ("FAILED", "REPORT_SCHEMA_INVALID") in db.attempts.values()
    if mode == "timeout":
        with pytest.raises(AppError, match="待人工查明"):
            await investigate(db, java, model, run)
        assert model.calls == 1


async def test_java_basis_changes_between_answer_and_publication():
    """参数: 无。返回: 无，通过断言确认案件依据在模型答复后变化时会阻止发布。"""
    db, java, model = MemoryLedger(), RecordJava(change_on_publish=True), ClassroomModel()
    with pytest.raises(AppError) as failure:
        await investigate(db, java, model, queued_run())
    assert failure.value.code == "BASIS_CHANGED" and db.report is None


async def test_empty_delivery_does_not_block_other_findings():
    """参数: 无。返回: 测试结果；无交付记录仍能提供退款事实，明确标注交付资料缺失。"""
    db, java = MemoryLedger(), RecordJava(empty_delivery=True)
    await investigate(db, java, ClassroomModel(), queued_run("退款如何，发货了吗？"))
    assert java.tools[-1] == "delivery-chain"
    assert "当前没有可核实的交付记录" in db.report["warning"]


@pytest.mark.parametrize("has_delivery_problem, expected_rounds", [(False, 3), (True, 4)])
async def test_agent_selects_next_tool_from_new_facts(has_delivery_problem, expected_rounds):
    """参数: 工具是否揭示物流问题、预期模型轮数。返回: 断言同一提问因新事实走不同工具路径。"""

    class CaseDesk(RecordJava):
        """在正常退款样本上添加一项由 Java 真实返回的附加处置事项。"""

        async def tool(self, code, run_id, grant_id, operation, basis, trace):
            """参数: 本次已授权的工具操作。返回: 测试场景指定的可信业务事实。"""
            receipt = await super().tool(code, run_id, grant_id, operation, basis, trace)
            if has_delivery_problem:
                key = {
                    "sourceKey": "DELIVERY:2",
                    "sourceVersion": "3",
                    "fieldPath": "originalDelivery.exceptionOpen",
                }
                receipt["facts"].append({**key, "value": True, "allowedUsages": ["BLOCKER_REASON"]})
                if code == "case-blockers":
                    receipt["requiredObservations"].append(
                        {"code": "DELIVERY_EXCEPTION", "evidenceSources": [key]}
                    )
            return receipt

    db, java, model = MemoryLedger(), CaseDesk(), ClassroomModel()
    await investigate(db, java, model, queued_run("下一步应该怎么办？"))
    assert java.tools == ["case-context", "case-blockers"] + (
        ["delivery-chain"] if has_delivery_problem else []
    )
    assert model.calls == expected_rounds and db.report is not None


async def test_one_model_turn_can_select_two_tools():
    """参数: 无。返回: 同一回复选择两个只读工具时，每个结果带独立调用号交给下一轮。"""
    db, java, model = MemoryLedger(), RecordJava(), ClassroomModel(mode="parallel")
    await investigate(db, java, model, queued_run("哪台机器要处理？"))
    assert java.tools == ["case-context", "case-blockers", "delivery-chain"]
    assert model.calls == 3 and db.report is not None


async def test_resume_langgraph_node_does_not_duplicate_paid_step():
    """参数: 无。返回: 从失败节点续跑时，已读工具和已确认的模型决定都不重复发出。"""

    class InterruptedJava(RecordJava):
        """模拟第一次模型决定后，Worker 的复核连接被中断。"""

        async def validate_basis(self, run_id, grant_id, basis, trace):
            """参数: 原任务与摘要。返回: 测试回执；第一次断线时模拟进程退出当前位置。"""
            reply = await super().validate_basis(run_id, grant_id, basis, trace)
            if self.checks == 2:
                raise ConnectionError("教学测试：在模型下一轮之前中断")
            return reply

    db, java, model = MemoryLedger(), InterruptedJava(), ClassroomModel()
    run, saver = queued_run(), InMemorySaver()
    with pytest.raises(ConnectionError, match="中断"):
        await investigate(db, java, model, run, checkpointer=saver)
    assert model.calls == 1 and java.tools == ["case-context", "case-blockers"]
    await investigate(db, java, model, run, checkpointer=saver)
    assert model.calls == 3 and java.tools == ["case-context", "case-blockers"]
    with pytest.raises(AppError, match="已结束"):
        await investigate(db, java, model, run, checkpointer=saver)


@pytest.mark.parametrize(
    "change,expected",
    [
        ("omitted", "REPORT_REQUIRED_OBSERVATION_MISSING"),
        ("action", "REPORT_ACTION_DENIED"),
        ("wrong-source", "REPORT_REFUND_SOURCE_INVALID"),
        ("purpose", "REPORT_EVIDENCE_USAGE_DENIED"),
        ("claims-paid", "REPORT_REFUND_CONTRADICTION"),
    ],
)
def test_semantic_report_checks(change, expected):
    """参数: 违反的业务规则、预期错误码。返回: 无，通过断言验证报告的业务语义校验。"""
    facts = case_receipt("case-blockers")["facts"]
    evidence = {f"E{i}": {**fact, "evidenceId": str(uuid4())} for i, fact in enumerate(facts, 1)}
    report = {
        "summary": "原退款待核对",
        "observations": [
            {"code": "REFUND_UNKNOWN", "explanation": "待确认", "evidenceIds": ["E1"]}
        ],
        "nextActions": [
            {
                "actionCode": ACTION,
                "ownerRole": "FINANCE_OPERATOR",
                "reason": "财务核对",
                "evidenceIds": ["E1", "E2"],
            }
        ],
        "requiresHuman": True,
    }
    if change == "omitted":
        report["observations"][0]["code"] = "OTHER"
    elif change == "action":
        report["nextActions"][0]["actionCode"] = "REFUND_AGAIN"
    elif change == "wrong-source":
        evidence["E3"] = {**deepcopy(evidence["E2"]), "sourceKey": "REFUND:2"}
        report["nextActions"][0]["evidenceIds"] = ["E1", "E3"]
    elif change == "purpose":
        evidence["E2"]["allowedUsages"] = ["CASE_SUMMARY"]
    else:
        report["summary"] = "退款已经到账。"
    with pytest.raises(AppError) as failure:
        verify_report(
            {
                "candidate": report,
                "evidence": evidence,
                "required": [{"code": "REFUND_UNKNOWN", "evidenceIds": ["E1"]}],
                "actions": [ACTION],
            }
        )
    assert failure.value.code == expected
