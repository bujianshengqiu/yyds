"""真实PostgreSQL验证主动结束的版本、幂等与历史不变，只允许显式专用_test库。"""

import asyncio
from uuid import uuid4

import pytest

from app.errors import AppError
from app.persistence import diagnosis_sessions as sessions
from tests.diagnosis_sessions.test_session_store import (
    complete_question,
    feedback_payload,
    first_payload,
)

pytestmark = pytest.mark.integration


def handoff_payload(version):
    """参数: 页面当前版本。返回: 与真实API相同的结束申请，不使用调试账号。"""
    return {
        "requestId": str(uuid4()),
        "expectedVersion": version,
        "reason": "独立测试：客户请求由专业人员核实",
        "confirmed": True,
    }


async def test_handoff_keeps_history_and_is_idempotent(diagnosis_store):
    """参数: 专用测试库。返回: 无；结束仅写会话头，重复不增加版本、不改上一轮反馈或报告。"""
    store = diagnosis_store
    row, turn, _ = await sessions.reserve_turn(
        store, store.test_identity, first_payload(), None, 30
    )
    row, turn = await complete_question(store, row, turn)
    payload, sid = handoff_payload(row["version"]), str(row["session_id"])
    await sessions.finish_handoff(store, store.test_identity, sid, payload)
    await sessions.finish_handoff(store, store.test_identity, sid, payload)
    current, turns = await sessions.load_session(store, store.test_identity, session_id=sid)
    assert current["status"] == "NEEDS_MANUAL" and current["stop_reason"] == "STAFF_REQUESTED"
    assert current["version"] == row["version"] + 1
    assert len(turns) == 1 and turns[0] == turn
    assert payload["reason"].encode() not in current["handoff_ciphertext"]
    with pytest.raises(AppError) as caught:
        await sessions.finish_handoff(
            store, store.test_identity, sid, {**payload, "reason": "改理由"}
        )
    assert caught.value.code == "REQUEST_CONFLICT"
    with pytest.raises(AppError) as caught:
        await sessions.reserve_turn(
            store, store.test_identity, feedback_payload(row, turn), sid, 30
        )
    assert caught.value.code == "DIAGNOSIS_NOT_WAITING"


async def test_handoff_rejects_processing_wrong_owner_and_stale_version(diagnosis_store):
    """参数: 专用测试库。返回: 无；无权、处理中和旧页面不能改变会话状态。"""
    store = diagnosis_store
    row, turn, _ = await sessions.reserve_turn(
        store, store.test_identity, first_payload(), None, 30
    )
    sid = str(row["session_id"])
    with pytest.raises(AppError) as caught:
        await sessions.finish_handoff(store, store.test_identity, sid, handoff_payload(1))
    assert caught.value.code == "DIAGNOSIS_NOT_WAITING"
    row, turn = await complete_question(store, row, turn)
    for identity, version, code in [
        ({**store.test_identity, "actorId": "other-user"}, row["version"], "DIAGNOSIS_NOT_FOUND"),
        (store.test_identity, row["version"] + 1, "VERSION_CONFLICT"),
    ]:
        with pytest.raises(AppError) as caught:
            await sessions.finish_handoff(store, identity, sid, handoff_payload(version))
        assert caught.value.code == code


async def test_feedback_and_handoff_race_has_one_winner(diagnosis_store):
    """参数: 专用测试库。返回: 无；并发反馈与主动停止只允许一个通过，不留停止后运行的轮次。"""
    store = diagnosis_store
    row, turn, _ = await sessions.reserve_turn(
        store, store.test_identity, first_payload(), None, 30
    )
    row, turn = await complete_question(store, row, turn)
    sid = str(row["session_id"])
    result = await asyncio.gather(
        sessions.finish_handoff(store, store.test_identity, sid, handoff_payload(row["version"])),
        sessions.reserve_turn(store, store.test_identity, feedback_payload(row, turn), sid, 30),
        return_exceptions=True,
    )
    errors = [item for item in result if isinstance(item, AppError)]
    assert len(errors) == 1 and errors[0].code == "DIAGNOSIS_NOT_WAITING"
    current, turns = await sessions.load_session(store, store.test_identity, session_id=sid)
    assert (current["status"] == "NEEDS_MANUAL" and len(turns) == 1) or (
        current["status"] == "PROCESSING" and len(turns) == 2
    )
