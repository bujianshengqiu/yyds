"""用真实PostgreSQL验证多轮记录；只写专用测试库中本用例的随机租户数据。"""

import asyncio
import base64
import os
import sys
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict

from app.errors import AppError
from app.persistence import diagnosis_sessions as sessions
from app.persistence.store import Store

pytestmark = pytest.mark.integration
if sys.platform == "win32":
    # Psycopg异步连接需要Selector，与正式API启动方式一致。
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


@pytest.fixture
def diagnosis_store():
    """参数: 专用测试库环境变量。返回: 真实连接和随机密钥；最后只删除本测试租户的两张表记录。"""
    dsn = os.getenv("QH_DIAGNOSIS_TEST_DSN")
    if not dsn:
        pytest.skip("需要专用QH_DIAGNOSIS_TEST_DSN")
    assert conninfo_to_dict(dsn)["dbname"].endswith("_test")
    with psycopg.connect(dsn, autocommit=True) as db:
        assert db.execute("SELECT current_database()").fetchone()[0].endswith("_test")
        ddl = Path(__file__).parents[2] / "sql/diagnosis_sessions/diagnosis_sessions.sql"
        db.execute(ddl.read_text(encoding="utf-8"))
        # 当前分支追加人工交接两列；测试库仍沿真实迁移顺序准备，不改历史建表文件。
        ddl = Path(__file__).parents[2] / "sql/diagnosis_handoff/diagnosis_handoff.sql"
        db.execute(ddl.read_text(encoding="utf-8"))
    store = Store(dsn, base64.b64encode(os.urandom(32)).decode())
    store.test_identity = {"tenantId": str(uuid4()), "companyId": "4", "actorId": "5"}
    try:
        yield store
    finally:
        with psycopg.connect(dsn) as db:
            db.execute(
                """DELETE FROM ai16_diagnosis.turn WHERE session_id IN
                (SELECT session_id FROM ai16_diagnosis.session WHERE tenant_id=%s)""",
                (store.test_identity["tenantId"],),
            )
            db.execute(
                "DELETE FROM ai16_diagnosis.session WHERE tenant_id=%s",
                (store.test_identity["tenantId"],),
            )


def first_payload():
    """参数: 无。返回: 一份明确标记的合成首轮输入，不使用调试案件。"""
    return {"requestId": str(uuid4()), "caseId": "99009", "symptomNote": "测试现象：不吸水"}


def feedback_payload(row, turn):
    """参数: 最新会话与已提问轮次。返回: 已由Service核实格式的反馈；保留原题与版本。"""
    return {
        "requestId": str(uuid4()),
        "expectedVersion": row["version"],
        "questionId": str(turn["question_id"]),
        "answerStatus": "ANSWERED",
        "answer": "测试反馈：当时有提示文字",
        "feedbackConfirmed": True,
    }


async def complete_question(store, row, turn, text="当时药品是否出现过变色结块？"):
    """参数: 已登记的一轮及核验问句。返回: 已完成的数据库行；不调用模型，不绕过存储状态转换。"""
    result = {"status": "NEEDS_INFORMATION", "report": {"nextQuestion": {"text": text}}}
    audit = {"basisHash": "a" * 64, "knowledgeScopeHash": "b" * 64, "references": []}
    await sessions.finish_turn(store, row, turn, result, audit)
    current, turns = await sessions.load_session(
        store, store.test_identity, session_id=str(row["session_id"])
    )
    return current, turns[-1]


async def test_initial_request_is_idempotent_and_conflicting_input_is_rejected(diagnosis_store):
    """参数: 测试库。返回: 无；并发首次重发只有一个会话、一轮，改内容不能冒用同一编号。"""
    store, payload = diagnosis_store, first_payload()
    results = await asyncio.gather(
        *[sessions.reserve_turn(store, store.test_identity, payload, None, 30) for _ in range(6)]
    )
    assert sum(is_new for _, _, is_new in results) == 1
    assert len({str(row["session_id"]) for row, _, _ in results}) == 1
    assert len({str(turn["turn_id"]) for _, turn, _ in results}) == 1
    with pytest.raises(AppError) as error:
        await sessions.reserve_turn(
            store, store.test_identity, {**payload, "symptomNote": "不同的现象"}, None, 30
        )
    assert error.value.code == "REQUEST_CONFLICT"


async def test_feedback_requires_current_question_and_version(diagnosis_store):
    """参数: 测试库。返回: 无；错误版本和非当前问题都拒绝，不插入新的收费轮次。"""
    store = diagnosis_store
    row, turn, _ = await sessions.reserve_turn(
        store, store.test_identity, first_payload(), None, 30
    )
    row, turn = await complete_question(store, row, turn)
    payload = feedback_payload(row, turn)
    for change, code in (
        ({"expectedVersion": 0}, "VERSION_CONFLICT"),
        ({"questionId": str(uuid4())}, "QUESTION_CHANGED"),
    ):
        with pytest.raises(AppError) as error:
            await sessions.reserve_turn(
                store, store.test_identity, {**payload, **change}, str(row["session_id"]), 30
            )
        assert error.value.code == code
    _, turns = await sessions.load_session(
        store, store.test_identity, session_id=str(row["session_id"])
    )
    assert len(turns) == 1


async def test_concurrent_different_feedback_can_reserve_only_one_round(diagnosis_store):
    """参数: 测试库。返回: 无；两个页面都回答最新一问时，行锁只放行其中一次提交。"""
    store = diagnosis_store
    row, turn, _ = await sessions.reserve_turn(
        store, store.test_identity, first_payload(), None, 30
    )
    row, turn = await complete_question(store, row, turn)
    results = await asyncio.gather(
        *[
            sessions.reserve_turn(
                store, store.test_identity, feedback_payload(row, turn), str(row["session_id"]), 30
            )
            for _ in range(5)
        ],
        return_exceptions=True,
    )
    accepted = [value for value in results if not isinstance(value, Exception)]
    rejected = [value for value in results if isinstance(value, AppError)]
    assert len(accepted) == 1 and accepted[0][1]["turn_no"] == 2
    assert len(rejected) == 4
    assert {error.code for error in rejected} == {"DIAGNOSIS_NOT_WAITING"}


async def test_repeated_feedback_returns_original_round_after_version_advanced(diagnosis_store):
    """参数: 测试库。返回: 无；相同反馈查回执不再新增一轮，改回答则出现幂等冲突。"""
    store = diagnosis_store
    row, turn, _ = await sessions.reserve_turn(
        store, store.test_identity, first_payload(), None, 30
    )
    row, turn = await complete_question(store, row, turn)
    payload = feedback_payload(row, turn)
    second_row, second, _ = await sessions.reserve_turn(
        store, store.test_identity, payload, str(row["session_id"]), 30
    )
    await complete_question(store, second_row, second, "当时是否每次使用都出现？")
    current, repeated, is_new = await sessions.reserve_turn(
        store, store.test_identity, payload, str(row["session_id"]), 30
    )
    assert current["version"] == 2 and not is_new
    assert repeated["turn_id"] == second["turn_id"] and repeated["status"] == "SUCCEEDED"
    with pytest.raises(AppError) as error:
        await sessions.reserve_turn(
            store,
            store.test_identity,
            {**payload, "answer": "修改原回答"},
            str(row["session_id"]),
            30,
        )
    assert error.value.code == "REQUEST_CONFLICT"


async def test_expired_round_becomes_unknown_and_late_result_cannot_publish(diagnosis_store):
    """参数: 测试库。返回: 无；模拟进程中断而非重发模型，超时查询只收敛UNKNOWN。"""
    store = diagnosis_store
    row, turn, _ = await sessions.reserve_turn(
        store, store.test_identity, first_payload(), None, 30
    )
    with psycopg.connect(store.dsn) as db:
        db.execute(
            "UPDATE ai16_diagnosis.turn SET deadline_at=now()-interval '1 second' WHERE turn_id=%s",
            (turn["turn_id"],),
        )
    current, turns = await sessions.load_session(
        store, store.test_identity, session_id=str(row["session_id"])
    )
    assert current["status"] == turns[0]["status"] == "UNKNOWN"
    assert current["version"] == 1
    with pytest.raises(AppError) as error:
        await complete_question(store, row, turn)
    assert error.value.code == "DIAGNOSIS_OUTCOME_UNKNOWN"
    current, turns = await sessions.load_session(
        store, store.test_identity, session_id=str(row["session_id"])
    )
    assert current["version"] == 1 and turns[0]["result_ciphertext"] is None


async def test_expired_result_is_rejected_even_before_a_refresh(diagnosis_store):
    """参数: 测试库。返回: 无；发布自身检查deadline，不依赖刚好有人查询才能阻止迟到结果。"""
    store = diagnosis_store
    row, turn, _ = await sessions.reserve_turn(
        store, store.test_identity, first_payload(), None, 30
    )
    with psycopg.connect(store.dsn) as db:
        db.execute(
            "UPDATE ai16_diagnosis.turn SET deadline_at=now()-interval '1 second' WHERE turn_id=%s",
            (turn["turn_id"],),
        )
    with pytest.raises(AppError) as error:
        await complete_question(store, row, turn)
    assert error.value.code == "DIAGNOSIS_OUTCOME_UNKNOWN"


async def test_text_is_encrypted_and_other_scope_cannot_load(diagnosis_store):
    """参数: 测试库。返回: 无；正文使用真实AES，租户、公司和员工范围在SQL层分别隔离。"""
    store, payload = diagnosis_store, first_payload()
    row, turn, _ = await sessions.reserve_turn(store, store.test_identity, payload, None, 30)
    assert isinstance(row["note_ciphertext"], bytes)
    assert payload["symptomNote"].encode() not in row["note_ciphertext"]
    assert (
        store.decrypt(row["note_ciphertext"], str(row["session_id"]) + ":note")
        == payload["symptomNote"]
    )
    row, turn = await complete_question(store, row, turn)
    payload2 = feedback_payload(row, turn)
    second_row, second, _ = await sessions.reserve_turn(
        store, store.test_identity, payload2, str(row["session_id"]), 30
    )
    await complete_question(store, second_row, second, "当时是否每次使用都出现？")
    _, turns = await sessions.load_session(
        store, store.test_identity, request_id=payload["requestId"]
    )
    assert payload2["answer"].encode() not in turns[-1]["feedback_ciphertext"]
    history = sessions.read_turns(store, turns)
    assert history[-1]["feedback"]["answer"] == payload2["answer"]
    assert history[-1]["feedback"]["confirmedAt"]
    for key in ("tenantId", "companyId", "actorId"):
        other = {**store.test_identity, key: str(uuid4())}
        with pytest.raises(AppError) as error:
            await sessions.load_session(store, other, session_id=str(row["session_id"]))
        assert error.value.code == "DIAGNOSIS_NOT_FOUND"
        assert await sessions.list_sessions(store, other, payload["caseId"]) == []
    assert len(await sessions.list_sessions(store, store.test_identity, payload["caseId"])) == 1


async def test_fifth_round_is_never_inserted(diagnosis_store):
    """参数: 测试库。返回: 无；即便错误上层仍给第四轮下一问，数据库受理也不能创建第五轮。"""
    store = diagnosis_store
    row, turn, _ = await sessions.reserve_turn(
        store, store.test_identity, first_payload(), None, 30
    )
    for number in range(1, 5):
        row, turn = await complete_question(store, row, turn, f"测试第{number}个不同问题？")
        if number < 4:
            row, turn, _ = await sessions.reserve_turn(
                store,
                store.test_identity,
                feedback_payload(row, turn),
                str(row["session_id"]),
                30,
            )
    with pytest.raises(AppError) as error:
        await sessions.reserve_turn(
            store, store.test_identity, feedback_payload(row, turn), str(row["session_id"]), 30
        )
    assert error.value.code == "DIAGNOSIS_ROUND_LIMIT"
    _, turns = await sessions.load_session(
        store, store.test_identity, session_id=str(row["session_id"])
    )
    assert len(turns) == 4


async def test_stop_preserves_failed_turn_and_freezes_changed_basis(diagnosis_store):
    """参数: 测试库。返回: 无；依据变化终止当前会话，重复失败回报不再次推进版本。"""
    store = diagnosis_store
    row, turn, _ = await sessions.reserve_turn(
        store, store.test_identity, first_payload(), None, 30
    )
    await sessions.stop_turn(store, row, turn, "BASIS_CHANGED")
    await sessions.stop_turn(store, row, turn, "MODEL_TIMEOUT", unknown=True)
    current, turns = await sessions.load_session(
        store, store.test_identity, session_id=str(row["session_id"])
    )
    assert current["status"] == "STALE" and current["version"] == 1
    assert turns[0]["status"] == "FAILED" and turns[0]["error_code"] == "BASIS_CHANGED"
