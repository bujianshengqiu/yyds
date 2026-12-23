"""交接摘要只整理当前获准的真实历史；不改原报告，不把未知或候选变成复核结论。"""

import base64
import copy
import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.errors import AppError
from app.persistence.store import Store
from app.schemas.diagnosis_assist import DiagnosisHandoff
from app.services import diagnosis_sessions as service
from tests.diagnosis_assist.test_diagnosis_flow import CAUSE, evidence, suggestion
from tests.diagnosis_sessions.test_session_service import HistoryScenario


def summary_fixture():
    """参数: 无。返回: 两轮候选与最终未知反馈，使用真实AES但不访问数据库。"""
    store = Store("unused", base64.b64encode(os.urandom(32)).decode())
    sid, now = str(uuid4()), datetime.now(UTC)
    row = {
        "session_id": sid,
        "case_id": "99010",
        "stop_reason": "NO_NEW_INFORMATION",
        "status": "NEEDS_MANUAL",
        "updated_at": now,
        "handoff_ciphertext": None,
        "note_ciphertext": store.encrypt("客服记录：之前出现不吸水", sid + ":note"),
    }
    history = []
    for number in (1, 2, 3):
        stopped = number == 3
        report = {
            "hypotheses": [] if stopped else [{**suggestion(CAUSE), "attention": "KEEP"}],
            "missingInformation": [] if stopped else ["提示文字"],
            "nextQuestion": None if stopped else suggestion(f"第{number}项当时是否有提示？"),
            "manualReason": "连续两次不知道，请交人工核实。" if stopped else None,
        }
        history.append(
            {
                "turnNo": number,
                "runId": str(uuid4()),
                "status": "SUCCEEDED",
                "result": {
                    "context": {"modelCode": "QH-W20", "complaint": "不吸水"},
                    "report": report,
                    "knowledge": {"evidence": [evidence()]},
                },
                "feedback": None
                if number == 1
                else {
                    "answerStatus": "UNKNOWN",
                    "answer": f"第{number}轮暂时不知道",
                    "confirmedAt": now.isoformat(),
                },
            }
        )
    return store, row, history


def test_terminal_empty_report_keeps_last_candidates_and_all_feedback():
    """参数: 无。返回: 无；最后一轮没有模型结果也不抹掉前一轮候选，反馈完整、来源不串轮。"""
    store, row, history = summary_fixture()
    original = copy.deepcopy(history)
    summary = service.build_handoff_summary(row, history, store)
    assert summary["hypothesisTurnNo"] == 2
    assert summary["hypotheses"][0]["text"] == CAUSE
    assert [item["answerStatus"] for item in summary["feedbackHistory"]] == ["UNKNOWN", "UNKNOWN"]
    assert summary["feedbackHistory"][1]["question"] == "第2项当时是否有提示？"
    assert [item["turnNo"] for item in summary["references"]] == [1, 2]
    assert summary["references"][1]["runId"] == history[1]["runId"]
    assert summary["references"][0]["source"]["value"] == evidence()["value"]
    assert "未创建复核委托" in summary["copyText"]
    assert summary["missingInformationTurnNo"] == 2
    assert "后续反馈可能已经补充" in summary["copyText"]
    assert "药品批号：QH-W20" in summary["copyText"]
    assert history == original


def test_staff_reason_is_not_rewritten_as_customer_feedback():
    """参数: 无。返回: 无；主动停止理由独立保存，不伪造客户答过问题。"""
    store, row, history = summary_fixture()
    history = history[:1]
    row["stop_reason"] = "STAFF_REQUESTED"
    row["handoff_ciphertext"] = store.encrypt(
        {"reason": "客户请求由专业人员继续核实", "confirmedAt": row["updated_at"].isoformat()},
        str(row["session_id"]) + ":handoff",
    )
    summary = service.build_handoff_summary(row, history, store)
    assert summary["feedbackHistory"] == []
    assert summary["stopMessage"] == "客户请求由专业人员继续核实"
    assert summary["hypothesisTurnNo"] == 1


@pytest.mark.parametrize("domain", ["business", "knowledge"])
async def test_stale_scope_hides_summary_and_disables_handoff(monkeypatch, domain):
    """参数: 已变化的业务/知识。返回: 无；看过一次原文不代表以后永久有权复制摘要。"""
    result = await HistoryScenario(domain + "_stale").execute(monkeypatch)
    assert result["handoff"] is None and result["canHandoff"] is False
    assert result["stopReason"] == "BASIS_CHANGED"


async def test_handoff_refuses_changed_basis_before_writing(monkeypatch):
    """参数: 替换器。返回: 无；请求虽有当前IAM岗位，但依据过期不能写入交接决定。"""
    monkeypatch.setattr(service, "check_diagnosis_permission", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "view_session", AsyncMock(return_value={"freshness": "STALE"}))
    write = AsyncMock()
    monkeypatch.setattr(service.records, "finish_handoff", write)
    with pytest.raises(AppError) as caught:
        await service.request_handoff(
            DiagnosisHandoff(
                requestId=uuid4(), expectedVersion=1, reason="转人工核实", confirmed=True
            ),
            "Bearer synthetic-login",
            "4",
            "trace",
            {},
            str(uuid4()),
        )
    assert caught.value.code == "BASIS_CHANGED"
    write.assert_not_awaited()
