"""多轮建议的业务边界与历史查看测试；真实Service/图运行，Java和数据库用明确替身。"""

import copy
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import AIMessage
from pydantic import SecretStr

from app.errors import AppError
from app.graphs import diagnosis_assist as graph
from app.schemas.diagnosis_assist import DiagnosisFeedback, FollowupDiagnosisDraft
from app.services import diagnosis_sessions as service
from tests.diagnosis_assist.test_diagnosis_flow import Scenario, evidence, suggestion

CAUSE = "不吸水现象可能与收集部件状态有关，但不能认定部件已经损坏。"
OTHER = "不吸水现象可能与吸入通道状态有关，但不能认定通道已经堵塞。"
RULE = "已反馈收集部件相关提示时，可以优先关注收集部件状态，但不能直接排除其他方向。"
QUESTION = "当时的不吸水现象是每次使用都出现，还是只在某次使用时出现？"


def followup_fixture():
    """参数: 无。返回: 有完整原句的正常候选与真实反馈历史，不使用回归测试数据库。"""
    hypotheses = [
        {
            **suggestion(CAUSE),
            "attention": "PRIORITY",
            "reason": "客服核实的提示文字支持先核对收集部件。",
            "feedbackTurnNos": [2],
            "ruleEvidenceId": "K1",
            "ruleQuote": RULE,
        },
        {**suggestion(OTHER), "attention": "KEEP"},
    ]
    draft = {
        "hypotheses": hypotheses,
        "missingInformation": ["发生频率"],
        "nextQuestion": suggestion(QUESTION),
        "insufficientReason": "",
    }
    state = {
        "manualReason": None,
        "status": "NEEDS_INFORMATION",
        "candidate": FollowupDiagnosisDraft.model_validate(draft),
        "knowledgeFacts": [evidence("\n".join((CAUSE, OTHER, RULE, QUESTION)))],
        "allowedQuestions": [{"text": QUESTION, "evidenceId": "K1"}],
    }
    history = [
        {
            "turnNo": 1,
            "feedback": None,
            "result": {"report": {"hypotheses": [suggestion(CAUSE), suggestion(OTHER)]}},
        },
        {
            "turnNo": 2,
            "feedback": {"answerStatus": "ANSWERED", "answer": "当时提示检查收集部件"},
            "result": None,
        },
    ]
    return state, history


def test_valid_attention_change_keeps_all_unconfirmed_candidates():
    """参数: 无。返回: 无；关注变化有反馈与规则原句，但另一候选继续保留。"""
    state, history = followup_fixture()
    report = service.validate_followup(state, history, {"turnNo": 2})
    assert [item["attention"] for item in report["hypotheses"]] == ["PRIORITY", "KEEP"]
    assert report["nextQuestion"]["text"] == QUESTION


@pytest.mark.parametrize("attention", ["PRIORITY", "LOWER"])
def test_unknown_feedback_cannot_raise_or_lower_attention(attention):
    """参数: 关注变化方向。返回: 无；不知道不能被模型当成肯定或否定证据。"""
    state, history = followup_fixture()
    history[-1]["feedback"] = {"answerStatus": "UNKNOWN", "answer": "客户不记得了"}
    state["candidate"].hypotheses[0].attention = attention
    with pytest.raises(AppError) as caught:
        service.validate_followup(state, history, {"turnNo": 2})
    assert caught.value.code == "DIAGNOSIS_PRIORITY_UNSUPPORTED"


@pytest.mark.parametrize("turn_no", [0, 1, 3, 999, True])
def test_nonexistent_or_noninteger_feedback_round_is_rejected(turn_no):
    """参数: 虚假轮次。返回: 无；第1轮没有反馈，未来轮次和布尔值也不能成为证据。"""
    state, history = followup_fixture()
    state["candidate"].hypotheses[0].feedbackTurnNos = [turn_no]
    with pytest.raises(AppError) as caught:
        service.validate_followup(state, history, {"turnNo": 2})
    assert caught.value.code == "DIAGNOSIS_FEEDBACK_REFERENCE_INVALID"


@pytest.mark.parametrize("missing", ["rule", "quote", "reason", "feedback"])
def test_attention_change_needs_actual_feedback_and_complete_rule(missing):
    """参数: 缺失的依据。返回: 无；有真实方向原句不代表关注变化也有根据。"""
    state, history = followup_fixture()
    candidate = state["candidate"].hypotheses[0]
    if missing == "rule":
        candidate.ruleEvidenceId = "K999"
    elif missing == "quote":
        candidate.ruleQuote = "可以优先关注收集部件状态"
    elif missing == "reason":
        candidate.reason = " "
    else:
        candidate.feedbackTurnNos = []
    with pytest.raises(AppError) as caught:
        service.validate_followup(state, history, {"turnNo": 2})
    assert caught.value.code == "DIAGNOSIS_PRIORITY_UNSUPPORTED"


def test_previous_candidate_cannot_disappear_silently():
    """参数: 无。返回: 无；降低关注仍应保留候选，不能直接删除未验证的另一方向。"""
    state, history = followup_fixture()
    state["candidate"].hypotheses.pop()
    with pytest.raises(AppError) as caught:
        service.validate_followup(state, history, {"turnNo": 2})
    assert caught.value.code == "DIAGNOSIS_CANDIDATE_DROPPED"


def test_question_must_be_in_current_unasked_source_list():
    """参数: 无。返回: 无；即便问句原文存在，问过以后也不能重新提问同一句。"""
    state, history = followup_fixture()
    state["allowedQuestions"] = []
    with pytest.raises(AppError) as caught:
        service.validate_followup(state, history, {"turnNo": 2})
    assert caught.value.code == "DIAGNOSIS_QUESTION_REPEATED"


def test_unknown_input_is_not_converted_to_no_symptom():
    """参数: 无。返回: 无；空白未知输入明确保留未知，不能被转换成没有异常。"""
    body = DiagnosisFeedback(
        requestId=uuid4(),
        expectedVersion=1,
        questionId=uuid4(),
        answerStatus="UNKNOWN",
        confirmed=True,
    )
    _, payload = service.validate_submission(body, "Bearer synthetic-login", "4")
    assert payload["answerStatus"] == "UNKNOWN"
    assert payload["answer"] == "药店暂时不能确认这一项信息。"
    assert "authorization" not in payload


class HistoryScenario:
    """只模拟历史查询所需Java接口；任何额外模型、Embedding或业务写调用立即失败。"""

    def __init__(self, problem=None):
        """参数: 要触发的回执问题。返回: 无；建立本人已存的一轮合成记录。"""
        self.problem = problem
        self.identity = {"tenantId": "1", "companyId": "4", "actorId": "8"}
        self.calls = []
        self.run = str(uuid4())
        self.reference = {"documentId": "8", "versionId": "19", "buildId": str(uuid4())}
        self.history = [
            {
                "turnNo": 1,
                "status": "SUCCEEDED",
                "runId": self.run,
                "questionId": str(uuid4()),
                "feedback": None,
                "result": {"protectedText": "只在当前核验通过后返回"},
                "errorCode": None,
                "audit": {
                    "basisHash": "a" * 64,
                    "knowledgeScopeHash": "b" * 64,
                    "references": [self.reference],
                },
            }
        ]

    def java(self, request):
        """参数: 当前HTTP请求。返回: 对应IAM、案件或查看回执，不做真实网络请求。"""
        path = request.url.path
        self.calls.append(path)
        assert request.headers["Authorization"] == "Bearer current-login"
        if path == "/internal/iam/access-decisions":
            if self.problem == "revoked":
                return httpx.Response(403, json={"code": "PERMISSION_DENIED", "message": "已撤权"})
            data = {
                "tenantId": "1",
                "companyId": "4",
                "userId": "8",
                "permissions": ["ai:diagnosis-assist"],
            }
        elif path == "/api/business/aftersale-cases/68":
            data = {
                "caseId": "99" if self.problem == "case_denied" else "68",
                "requestType": "REPAIR",
            }
        elif path.endswith("/agent-view-decisions") or path.endswith("/view-decisions"):
            domain = "knowledge" if "agent-knowledge" in path else "business"
            data = {
                **self.identity,
                "caseId": "68",
                "runId": self.run,
                "toolProfile": "CORE_DIAGNOSIS_V1",
                "basisHash": "a" * 64,
                "freshness": "STALE" if self.problem == domain + "_stale" else "CURRENT",
            }
            if domain == "knowledge":
                data.update(
                    {
                        "knowledgeScopeHash": "b" * 64,
                        "allowedReferences": []
                        if self.problem == "missing_reference"
                        else [self.reference],
                    }
                )
            if self.problem and self.problem.startswith(domain + ":"):
                data[self.problem.split(":")[1]] = "wrong-binding"
        else:
            raise AssertionError("不应调用其他接口：" + path)
        return httpx.Response(200, json={"code": "SUCCESS", "data": data})

    async def execute(self, monkeypatch):
        """参数: pytest替换器。返回: 真实历史Service返回值；只有PG取行/解密由明确替身提供。"""
        now = datetime.now(UTC)
        row = {
            "session_id": uuid4(),
            "case_id": "68",
            "request_id": uuid4(),
            "version": 1,
            "status": "WAITING_FEEDBACK",
            "created_at": now,
            "updated_at": now,
        }

        async def load(store, identity, **kwargs):
            """参数: 当前IAM身份。返回: 本人测试行；确保Service没有拿浏览器自报身份查历史。"""
            assert identity == self.identity
            return row, []

        monkeypatch.setattr(service.records, "load_session", load)
        monkeypatch.setattr(
            service.records, "read_turns", lambda *args: copy.deepcopy(self.history)
        )
        settings = SimpleNamespace(
            iam_base_url="http://iam",
            business_base_url="http://business",
            ai_service_token=SecretStr("synthetic-service-token"),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.java)) as http:
            return await service.view_session(
                "Bearer current-login",
                "4",
                "trace",
                {"http": http, "settings": settings, "store": object()},
                session_id=str(row["session_id"]),
            )


async def test_history_checks_current_identity_case_and_both_scopes(monkeypatch):
    """参数: 替换器。返回: 无；当前IAM→案件可见→业务依据→知识引用，全部核验后才展示正文。"""
    scenario = HistoryScenario()
    result = await scenario.execute(monkeypatch)
    assert result["freshness"] == "CURRENT" and len(result["turns"]) == 1
    assert "audit" not in result["turns"][0]
    assert result["turns"][0]["result"]["protectedText"]
    assert scenario.calls == [
        "/internal/iam/access-decisions",
        "/api/business/aftersale-cases/68",
        "/api/business/aftersale-cases/68/agent-view-decisions",
        "/internal/business/agent-knowledge/view-decisions",
    ]


@pytest.mark.parametrize("domain", ["business", "knowledge"])
async def test_stale_history_never_returns_saved_text(monkeypatch, domain):
    """参数: 变更的依据域。返回: 无；任意一项过期就隐藏整份旧轮次正文，不仅隐藏引用链接。"""
    result = await HistoryScenario(domain + "_stale").execute(monkeypatch)
    assert result["status"] == result["freshness"] == "STALE" and result["turns"] == []
    assert "protectedText" not in json.dumps(result)


@pytest.mark.parametrize("domain", ["business", "knowledge"])
@pytest.mark.parametrize(
    "field", ["tenantId", "companyId", "actorId", "caseId", "runId", "toolProfile"]
)
async def test_view_receipts_must_match_every_identity_binding(monkeypatch, domain, field):
    """参数: 错误回执域与绑定字段。返回: 无；HTTP200和CURRENT不能替代逐项归属核对。"""
    with pytest.raises(AppError) as caught:
        await HistoryScenario(domain + ":" + field).execute(monkeypatch)
    assert caught.value.code == "DIAGNOSIS_VIEW_MISMATCH"


@pytest.mark.parametrize("problem", ["revoked", "case_denied", "missing_reference"])
async def test_revoked_or_incomplete_access_does_not_leak_saved_report(monkeypatch, problem):
    """参数: 当前撤权或缺失引用。返回: 无；已存密文不是永久查看许可。"""
    with pytest.raises(AppError):
        await HistoryScenario(problem).execute(monkeypatch)


async def test_history_contact_redaction_preserves_json_and_original_record(monkeypatch):
    """参数: 替换器。返回: 无；逐字段脱敏不能破坏JSON，也不能改写PG原历史对象。"""
    scenario = Scenario()
    first = {
        "turnNo": 1,
        "result": {
            "report": {"hypotheses": [], "nextQuestion": suggestion("当时药品是否出现过提示文字？")}
        },
        "feedback": None,
    }
    second = {
        "turnNo": 2,
        "result": {"report": {"hypotheses": [], "nextQuestion": None}},
        "feedback": {"answerStatus": "ANSWERED", "answer": "手机：13800138000"},
    }
    original = copy.deepcopy(second)

    async def search(arguments, state, runtime):
        """参数: 图检索输入。返回: 只有合成原文；让真实图继续完成Prompt与JSON组装。"""
        return {"observedAt": "2026-12-02T00:00:00+00:00", "facts": [evidence(QUESTION)]}

    async def select_sentence(messages):
        """参数: 真实图组装的原句表。返回: 动态选择该表的安全问句编号，不重新抄写引用。"""
        scenario.model_messages = messages
        payload = json.loads(messages[1].content)
        selected = next(row for row in payload["sentences"] if row["text"] == QUESTION)
        assert selected["sentenceId"] in payload["questionIds"]
        return AIMessage(
            content=json.dumps(
                {
                    "hypotheses": [],
                    "missingInformation": ["发生频率"],
                    "nextQuestionId": selected["sentenceId"],
                    "insufficientReason": "",
                }
            )
        )

    monkeypatch.setattr(scenario, "ainvoke", select_sentence)
    monkeypatch.setattr(graph, "search_for_investigation", search)
    settings = SimpleNamespace(
        business_base_url="http://business", ai_service_token=SecretStr("synthetic-service-token")
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(scenario.java)) as http:
        await graph.execute_diagnosis(
            "",
            {
                "settings": settings,
                "http": http,
                "knowledge": scenario,
                "model": scenario,
                "modelTimeout": 2,
                "runId": str(uuid4()),
                "caseId": "66",
                "traceId": "trace",
                "grant": {"grantId": str(uuid4()), "toolProfile": "CORE_DIAGNOSIS_V1"},
                "identity": {"tenantId": "1", "companyId": "4", "actorId": "8"},
                "diagnosisSession": True,
                "turnNo": 3,
                "sessionHistory": [first, second],
                "currentFeedback": {"answerStatus": "UNKNOWN", "answer": "客户暂时不知道"},
            },
        )
    prompt = json.loads(scenario.model_messages[1].content)
    assert "13800138000" not in json.dumps(prompt, ensure_ascii=False)
    assert prompt["history"][1]["feedback"]["answer"] == "[已移除标识]"
    assert second == original


async def test_repeated_request_only_reads_saved_session_without_model(monkeypatch):
    """参数: 替换器。返回: 无；重复requestId只进入当前查看，不再授权、检索或调用模型。"""
    from app.schemas.diagnosis_assist import StartDiagnosisSession

    row = {"session_id": uuid4()}
    monkeypatch.setattr(service, "check_diagnosis_permission", AsyncMock(return_value={}))
    monkeypatch.setattr(service.records, "reserve_turn", AsyncMock(return_value=(row, {}, False)))
    view = AsyncMock(return_value={"status": "WAITING_FEEDBACK"})
    graph_call = AsyncMock(side_effect=AssertionError("重复请求不该再调用图"))
    monkeypatch.setattr(service, "view_session", view)
    monkeypatch.setattr(service, "run_next_turn", graph_call)
    result = await service.submit_turn(
        StartDiagnosisSession(caseId="68", requestId=uuid4()),
        "Bearer current-login",
        "4",
        "trace",
        {"store": object(), "settings": SimpleNamespace(knowledge_timeout_seconds=60)},
    )
    assert result["status"] == "WAITING_FEEDBACK"
    view.assert_awaited_once()
    graph_call.assert_not_awaited()
