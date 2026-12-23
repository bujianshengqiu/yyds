"""在专用测试库验证真正的 LangGraph 存档、断点续跑和执行资格到期后的写入保护。"""

import asyncio
import base64
import secrets
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TypedDict
from uuid import uuid4

import pytest
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import SecretStr

from app.errors import AppError
from app.persistence.checkpoints import checkpoint_readiness, for_run
from app.schemas.run import CreateRunRequest


class Sheet(TypedDict, total=False):
    """测试图保留一份案件工作纸，机密正文位于经加密的字典通道。"""

    packet: dict
    accepted: bool


def review(sheet):
    """参数: 当前工作纸。返回: 同意继续后的确认标记；首次执行暂停在图节点中。"""
    return {"accepted": interrupt("等待测试确认") is True}


@pytest.mark.integration
@pytest.mark.parametrize(
    ("change_in_test_schema", "expected_message"),
    [
        ("ALTER TABLE checkpoint_blobs ALTER COLUMN blob SET NOT NULL", "核对图存档结构"),
        ("ALTER TABLE checkpoint_blobs DROP CONSTRAINT checkpoint_blobs_pkey", "核对图存档结构"),
        ("DELETE FROM checkpoint_migrations WHERE v=1", "版本与锁定的 LangGraph 依赖不一致"),
    ],
)
def test_checkpoint_readiness_checks_each_time(store, change_in_test_schema, expected_message):
    """先连续检查两次正常库，再制造一种缺损，确认检查使用的是本次从数据库读到的结构。"""
    first = asyncio.run(checkpoint_readiness(store))
    assert asyncio.run(checkpoint_readiness(store)) == first
    with store.connect() as db:
        db.execute(change_in_test_schema)
    with pytest.raises(AppError, match=expected_message) as error:
        asyncio.run(checkpoint_readiness(store))
    assert error.value.code == "CHECKPOINT_NOT_READY"


@pytest.mark.integration
def test_native_postgres_resume_and_epoch_fence(store):
    """参数: 专用临时 schema。返回: 验证另一保存器能接着运行且过期 Worker 无法写进度。"""

    async def exercise():
        """参数: 无。返回: 在同一事件循环内验证真实异步 PostgreSQL 持久化行为。"""
        key = SecretStr(base64.b64encode(secrets.token_bytes(32)).decode())
        runtime = SimpleNamespace(store=store, checkpoint_key=key)
        data = await checkpoint_readiness(store)
        assert data["checkpointVersion"] == 9
        body = CreateRunRequest(requestId=uuid4(), caseId="38", question="核实该笔退款")
        run, _ = await store.create(
            {"tenantId": "1", "companyId": "4", "actorId": "9"}, body, {}, "test"
        )
        run_id = run["run_id"]
        await store.authorize(
            run_id,
            {
                "grantId": str(uuid4()),
                "generation": 1,
                "expiresAt": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            },
        )
        run = await store.claim("recovery-worker")
        cfg = {"configurable": {"thread_id": str(run_id)}}
        graph = StateGraph(Sheet)
        graph.add_node("review", review)
        graph.add_edge(START, "review")
        graph.add_edge("review", END)
        sentinel = "secret-checkpoint-" + uuid4().hex
        async with for_run(runtime, run) as saver:
            await graph.compile(checkpointer=saver).ainvoke({"packet": {"detail": sentinel}}, cfg)
        # 重新创建对象以证明实际读回数据库；框架元数据和加密通道中均不能搜到案件原文。
        with store.connect() as db:
            assert not db.execute(
                "SELECT 1 FROM checkpoints WHERE checkpoint::text LIKE %s "
                "OR metadata::text LIKE %s",
                ("%" + sentinel + "%",) * 2,
            ).fetchone()
            blobs = db.execute(
                "SELECT blob FROM checkpoint_blobs WHERE blob IS NOT NULL"
            ).fetchall()
            assert blobs and all(sentinel.encode() not in bytes(r["blob"]) for r in blobs)
        async with for_run(runtime, run) as saver:
            flow = graph.compile(checkpointer=saver)
            state = await flow.aget_state(cfg)
            assert state.values["packet"]["detail"] == sentinel
            result = await flow.ainvoke(Command(resume=True), cfg)
            assert result["accepted"] is True
            with store.connect() as db:
                db.execute(
                    "UPDATE run SET execution_epoch=execution_epoch+1 WHERE run_id=%s", (run_id,)
                )
            with pytest.raises(AppError, match="资格"):
                await saver.aput_writes(state.config, [("accepted", False)], "late-worker")

    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    asyncio.run(exercise(), loop_factory=factory)
