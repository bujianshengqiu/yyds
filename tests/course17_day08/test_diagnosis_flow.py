"""真实执行第八天七步Service和四节点图；仅替换Java、知识检索和模型外部依赖。"""

import copy
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import SecretStr

from app.errors import AppError
from app.graphs import diagnosis_assist as graph
from app.schemas.diagnosis_assist import DiagnosisDraft, DiagnosisRequest
from app.services.diagnosis_assist import diagnose, validate_diagnosis

NOW = "2026-12-02T00:00:00+00:00"
CAUSE = "不吸水现象可能与吸入通道的状态有关，但没有现场检查不能认定已经堵塞。"
QUESTION = "当时药品是否出现过提示文字？"


def evidence(text=CAUSE + "\n" + QUESTION):
    """参数: 合成指引正文。返回: 有完整句界和来源的知识片段，不访问课堂库。"""
    return {
        "evidenceId": "K1",
        "value": text,
        "startsMidSentence": False,
        "endsMidSentence": False,
        "reference": {"documentId": "7", "versionId": "18"},
    }


def suggestion(text, evidence_id="K1"):
    """参数: 完整原句及引用号。返回: 模型协议中的建议，默认保留完整逐字引文。"""
    return {"text": text, "quote": text, "evidenceIds": [evidence_id]}


class Scenario:
    """一份独立的药品质量投诉案件和可控外部回执；记录真实主线调用顺序供测试断言。"""

    def __init__(self):
        """参数: 无。返回: 无；准备正常案件事实，不加载.env、不发出真实网络请求。"""
        self.events = []
        self.problem = None
        self.symptom = "标准档清洁时不吸水，原因待检查。"
        self.stage = "REPAIRING"
        self.case_status = "READY_FOR_REVIEW"
        self.scope_empty = False
        self.no_hits = False
        self.model_messages = []
        self.search_queries = []
        self.draft = {
            "hypotheses": [suggestion(CAUSE)],
            "missingInformation": ["当时提示文字"],
            "nextQuestion": suggestion(QUESTION),
            "insufficientReason": "",
        }

    def java(self, request):
        """参数: HTTPX实际发送的请求。返回: 按固定路由生成Java回执，未登记的接口立即失败。"""
        payload = json.loads(request.content)
        path = request.url.path
        assert request.headers["X-Service-Token"] == "synthetic-service-token"
        if path == "/internal/iam/access-decisions":
            self.events.append("iam")
            assert payload == {"companyId": "4", "permissionCode": "ai:diagnosis-assist"}
            data = {
                "tenantId": "1",
                "companyId": "4",
                "userId": "8",
                "permissions": ["ai:diagnosis-assist"],
            }
        elif path == "/api/business/aftersale-cases/66/agent-authorizations":
            self.events.append("grant")
            data = {
                "tenantId": "1",
                "companyId": "4",
                "actorId": "8",
                "caseId": "66",
                "runId": payload["runId"],
                "grantId": str(uuid4()),
                "toolProfile": "CORE_DIAGNOSIS_V1",
                "status": "ACTIVE",
                "expiresAt": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            }
            if self.problem == "grant_profile":
                data["toolProfile"] = "SIMPLE_CASE_KNOWLEDGE_V1"
        elif path.startswith("/internal/business/agent-tools/"):
            tool = path.rsplit("/", 1)[1]
            self.events.append(tool)
            assert payload["arguments"] == {}
            assert payload["expectedBasisHash"] == (None if tool == "core-context" else "a" * 64)
            fields = {
                "case.caseId": "99" if self.problem == "wrong_case" else "66",
                "case.requestType": "REPAIR",
                "case.status": self.case_status,
                "device.modelCode": "QH-W20",
                "device.sn": "SYNTHETIC-SN-66",
                "diagnosis.complaint": self.symptom,
                "handling.stage": self.stage,
                "handlingRecord.inspectionSummary": "已登记进水异常，原因仍待检测。",
            }
            data = {
                "projectionVersion": "CORE_CASE_ASSIST_V1",
                "complete": True,
                "availableExperts": ["DIAGNOSIS"],
                "basisHash": "a" * 64,
                "observedAt": NOW,
                "facts": [
                    {
                        "sourceKey": "AFTERSALE_CASE:66",
                        "sourceVersion": "b" * 64,
                        "fieldPath": field,
                        "value": value,
                        "allowedUsages": ["CASE_CONTEXT"],
                    }
                    for field, value in fields.items()
                ],
            }
            if self.problem == "receipt_profile":
                data["projectionVersion"] = "SIMPLE_CASE_INVESTIGATION_V1"
            if self.problem == "changed_between_tools" and tool == "core-diagnosis-context":
                data["basisHash"] = "c" * 64
        elif path == "/internal/business/agent-runs/validate-basis":
            self.events.append("business_recheck")
            data = {"basisHash": "a" * 64, "validatedAt": NOW}
        else:
            raise AssertionError("不应调用其他Java业务接口：" + path)
        return httpx.Response(200, json={"code": "SUCCESS", "data": data})

    async def scope(self, run):
        """参数: 程序固定的本案运行。返回: 模拟的已发布诊断范围，不接受模型指定型号或build。"""
        self.events.append("scope")
        assert run["tool_profile"] == "CORE_DIAGNOSIS_V1" and run["case_id"] == "66"
        return {
            "modelCode": "QH-W20",
            "knowledgeScopeHash": "d" * 64,
            "manifest": [] if self.scope_empty else [{"purpose": "DIAGNOSIS_GUIDE"}],
        }

    async def search(self, arguments, state, runtime):
        """参数: 图产生的检索词和状态。返回: 本次真实候选的模拟原文，记录是否调用了检索。"""
        self.events.append("search")
        self.search_queries.append(arguments["query"])
        assert runtime["grant"]["toolProfile"] == "CORE_DIAGNOSIS_V1"
        state["retrievals"].append(
            {"algorithm": "RRF", "denseCandidates": 1, "keywordCandidates": 1}
        )
        return {"observedAt": NOW, "facts": [] if self.no_hits else [evidence()]}

    async def validate_basis(self, run, knowledge_hash):
        """参数: 本轮运行与已冻结知识摘要。返回: 发布前复核，可模拟资料或业务发生变化。"""
        self.events.append("knowledge_recheck")
        assert knowledge_hash == "d" * 64
        changed = self.problem == "final_basis" and self.events.count("knowledge_recheck") == 2
        return {"basisHash": ("f" if changed else "a") * 64, "validatedAt": NOW}

    async def ainvoke(self, messages):
        """参数: 真LangGraph节点组装的LangChain消息。返回: 一份结构化模型答复，不调用模型供应商。"""
        self.events.append("model")
        self.model_messages = messages
        return AIMessage(content=json.dumps(self.draft, ensure_ascii=False))

    async def execute(self, monkeypatch, note=""):
        """参数: pytest替换器和客服现象。返回: 真七步Service和四节点图的最终输出。"""
        monkeypatch.setattr(graph, "search_for_investigation", self.search)
        settings = SimpleNamespace(
            iam_base_url="http://iam",
            business_base_url="http://business",
            ai_service_token=SecretStr("synthetic-service-token"),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.java)) as http:
            return await diagnose(
                DiagnosisRequest(caseId="66", symptomNote=note),
                "Bearer synthetic-login",
                "4",
                "trace-test",
                {
                    "http": http,
                    "settings": settings,
                    "knowledge": self,
                    "model": self,
                    "modelTimeout": 2,
                },
            )


async def test_four_node_success_keeps_context_citation_and_rechecks(monkeypatch):
    """正常流程先取得真实背景和知识，再发一次模型；最后再次核验身份与依据后才交付原文。"""
    scenario = Scenario()
    result = await scenario.execute(monkeypatch, "当时没有注意提示信息。")
    assert result["status"] == "NEEDS_INFORMATION" and result["modelCalls"] == 1
    assert result["context"]["sn"] == "SYNTHETIC-SN-66"
    assert result["report"]["nextQuestion"]["text"] == QUESTION
    assert result["knowledge"]["evidence"][0]["value"] == evidence()["value"]
    assert scenario.events == [
        "iam",
        "grant",
        "core-context",
        "core-diagnosis-context",
        "scope",
        "search",
        "knowledge_recheck",
        "model",
        "iam",
        "knowledge_recheck",
    ]
    assert "grantId" not in json.dumps(result)


@pytest.mark.parametrize(
    "note,stage,case_status",
    [
        ("当时出现冒烟。", "REPAIRING", "READY_FOR_REVIEW"),
        ("没有冒烟。", "REPAIRING", "READY_FOR_REVIEW"),
        ("", "WAITING_DELIVERY", "READY_FOR_REVIEW"),
        ("", "WAITING_DELIVERY_CONFIRMATION", "READY_FOR_REVIEW"),
        ("", "DELIVERED", "READY_FOR_REVIEW"),
        ("", "CLOSED", "CLOSED"),
    ],
)
async def test_manual_boundary_never_searches_or_calls_model(monkeypatch, note, stage, case_status):
    """危险词包括否定句均保守转人工；已完成复核不当作进行中排查，也不产生额外模型费用。"""
    scenario = Scenario()
    scenario.stage, scenario.case_status = stage, case_status
    result = await scenario.execute(monkeypatch, note)
    assert result["status"] == "NEEDS_MANUAL" and result["modelCalls"] == 0
    assert result["report"]["nextQuestion"] is None
    assert not {"scope", "search", "model", "knowledge_recheck"}.intersection(scenario.events)
    assert scenario.events[-2:] == ["iam", "business_recheck"]


@pytest.mark.parametrize("empty_scope", [True, False])
async def test_no_guide_distinguishes_empty_scope_from_no_hits(monkeypatch, empty_scope):
    """无授权资料时不检索，有资料无相关命中时不调用聊天模型，两者都明确返回资料不足。"""
    scenario = Scenario()
    scenario.scope_empty, scenario.no_hits = empty_scope, not empty_scope
    result = await scenario.execute(monkeypatch)
    assert result["status"] == "NO_GUIDE" and result["modelCalls"] == 0
    assert ("search" in scenario.events) is not empty_scope
    assert "model" not in scenario.events


@pytest.mark.parametrize(
    "problem,code",
    [
        ("grant_profile", "GRANT_SCOPE_MISMATCH"),
        ("receipt_profile", "DIAGNOSIS_RECEIPT_INVALID"),
        ("wrong_case", "DIAGNOSIS_SCOPE_MISMATCH"),
        ("changed_between_tools", "BASIS_CHANGED"),
        ("final_basis", "BASIS_CHANGED"),
    ],
)
async def test_scope_and_basis_changes_cannot_publish(monkeypatch, problem, code):
    """别案、错profile、两次工具不一致或模型等待期间改变依据，都必须拒绝发布结果。"""
    scenario = Scenario()
    scenario.problem = problem
    with pytest.raises(AppError) as caught:
        await scenario.execute(monkeypatch)
    assert caught.value.code == code
    if problem != "final_basis":
        assert "model" not in scenario.events


async def test_customer_identifiers_never_enter_embedding_or_chat(monkeypatch):
    """页面保留本案SN，但模型与Embedding只需要现象，不能收到已知SN或常见联系方式。"""
    scenario = Scenario()
    scenario.symptom = "设备SYNTHETIC-SN-66不吸水，手机13800138000。"
    await scenario.execute(monkeypatch, "联系test@example.com，电话：13800138000")
    messages = json.dumps(
        [message.content for message in scenario.model_messages], ensure_ascii=False
    )
    query = scenario.search_queries[0]
    for private_value in ("SYNTHETIC-SN-66", "13800138000", "test@example.com"):
        assert private_value not in messages and private_value not in query
    assert isinstance(scenario.model_messages[1], HumanMessage)


@pytest.mark.parametrize(
    "bad", ["unknown_reference", "half_sentence", "unsafe_question", "certainty"]
)
def test_report_must_keep_source_conditions_and_safe_question(bad):
    """引用存在还不够：必须保留原句条件、不伪造来源、不确认根因，也不能要求客户冒险复现。"""
    draft = copy.deepcopy(Scenario().draft)
    fact = evidence()
    expected = "DIAGNOSIS_CITATION_INVALID"
    if bad == "unknown_reference":
        draft["hypotheses"][0]["evidenceIds"] = ["K999"]
    elif bad == "half_sentence":
        draft["hypotheses"] = [suggestion("不吸水现象可能与吸入通道的状态有关")]
    elif bad == "unsafe_question":
        dangerous = "请砸开药品包装再查看是否变色好吗？"
        fact["value"] += "\n" + dangerous
        draft["nextQuestion"] = suggestion(dangerous)
        expected = "DIAGNOSIS_UNSAFE_QUESTION"
    else:
        certain = "本药品包装已经受潮变形。"
        fact["value"] += "\n" + certain
        draft["hypotheses"] = [suggestion(certain)]
        expected = "DIAGNOSIS_CERTAINTY_INVALID"
    state = {
        "manualReason": None,
        "candidate": DiagnosisDraft.model_validate(draft),
        "knowledgeFacts": [fact],
    }
    with pytest.raises(AppError) as caught:
        validate_diagnosis(state)
    assert caught.value.code == expected


def test_fragment_starting_mid_sentence_cannot_be_used_as_full_sentence():
    """片段开头恰好从句中截断时，即使引文等于整块文字，也不能丢掉块外前提条件。"""
    fact = evidence(CAUSE)
    fact["startsMidSentence"] = True
    draft = {
        "hypotheses": [suggestion(CAUSE)],
        "missingInformation": [],
        "nextQuestion": None,
        "insufficientReason": "未取得安全补问原句。",
    }
    with pytest.raises(AppError, match="完整句子"):
        validate_diagnosis(
            {
                "manualReason": None,
                "candidate": DiagnosisDraft.model_validate(draft),
                "knowledgeFacts": [fact],
            }
        )
