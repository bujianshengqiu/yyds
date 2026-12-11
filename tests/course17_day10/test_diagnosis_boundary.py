"""第十天停止规则：用真实四节点图验证什么时候继续、什么时候停止付费检索与模型请求。"""

from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.graphs import diagnosis_assist as graph
from tests.course17_day08.test_diagnosis_flow import Scenario


@pytest.mark.parametrize(
    "answers,turn_no,note,expected",
    [
        (["UNKNOWN", "UNKNOWN"], 3, "", "NO_NEW_INFORMATION"),
        (["ANSWERED", "ANSWERED"], 4, "", "ROUND_LIMIT"),
        (["UNKNOWN", "UNKNOWN"], 3, "当时出现焦味", "DANGER_REPORTED"),
        (["UNKNOWN"], 2, "", "NO_GUIDE"),
        (["UNKNOWN", "ANSWERED", "UNKNOWN"], 3, "", "NO_GUIDE"),
    ],
)
async def test_stop_codes_and_consecutive_unknown_rule(answers, turn_no, note, expected):
    """参数: 真实反馈顺序及边界。返回: 无；只有连续未知停止，单次/间隔未知不能提前停。"""
    scenario = Scenario()
    scenario.scope_empty = True  # 允许继续的组合会走到知识范围检查，再以无资料结束。
    history = [{"turnNo": 1, "feedback": None, "result": None}]
    for index, answer in enumerate(answers[:-1], 2):
        history.append(
            {
                "turnNo": index,
                "feedback": {"answerStatus": answer, "answer": "当时信息暂缺"},
                "result": None,
            }
        )
    settings = SimpleNamespace(
        business_base_url="http://business", ai_service_token=SecretStr("synthetic-service-token")
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(scenario.java)) as http:
        state = await graph.execute_diagnosis(
            note,
            {
                "settings": settings,
                "http": http,
                "knowledge": scenario,
                "model": scenario,
                "runId": str(uuid4()),
                "caseId": "66",
                "traceId": "test",
                "grant": {"grantId": str(uuid4()), "toolProfile": "CORE_DIAGNOSIS_V1"},
                "identity": {"tenantId": "1", "companyId": "4", "actorId": "8"},
                "diagnosisSession": True,
                "turnNo": turn_no,
                "sessionHistory": history,
                "currentFeedback": {"answerStatus": answers[-1], "answer": "当时信息暂缺"},
            },
        )
    assert state["stopReason"] == expected
    assert state["modelCalls"] == 0
    assert "model" not in scenario.events and "search" not in scenario.events
    assert ("scope" in scenario.events) == (expected == "NO_GUIDE")


async def test_finished_repair_keeps_distinct_stop_reason(monkeypatch):
    """参数: 替换器。返回: 无；已交付复核与危险反馈不是同一个停止原因。"""
    scenario = Scenario()
    scenario.stage = "DELIVERED"
    result = await scenario.execute(monkeypatch)
    assert result["stopReason"] == "REPAIR_ALREADY_FINISHED"
    assert result["modelCalls"] == 0
