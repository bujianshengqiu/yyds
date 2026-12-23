"""用真实 PostgreSQL 账本、加密检查点与正式 Worker 接续同一案件。模型与 Java 采用调试样本。"""

import asyncio
import base64
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import SecretStr

from app.graphs.case_brief import investigate
from app.persistence.checkpoints import for_run
from app.schemas.run import CreateRunRequest
from app.worker import run_one
from tests.test_graph_case_brief import BASIS, OfflineModel, RecordJava
from tests.test_investigation_storage import employee, expire_lease


class InterruptedJava(RecordJava):
    """第一轮模型已选择工具，第二轮调用模型之前模拟 Worker 突然退出。"""

    async def validate_basis(self, run_id, grant_id, basis, trace):
        """参数: 原任务、授权、依据与追踪号。返回: 正常回执，仅在第二次核验时中断一次。"""
        receipt = await super().validate_basis(run_id, grant_id, basis, trace)
        if self.checks == 2:
            raise ConnectionError("模拟第二轮模型调用前的进程中断")
        return receipt


@pytest.mark.integration
def test_paid_call_replay_and_encrypted_checkpoints_across_workers(store):
    """参数: 单独测试 schema。返回: 无；检查跨 Worker 恢复、可追溯报告及落盘数据保密性。"""
    # Windows 的 psycopg 异步连接使用 SelectorEventLoop，与正式 Worker 启动方式一致。
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(run_interrupted_investigation(store), loop_factory=factory)


async def run_interrupted_investigation(store):
    """参数: 临时 PostgreSQL 仓储。返回: 无；走一遍真正的图保存、退出、接管和发布。"""
    question = "OFFLINE-PRIVATE-SENTINEL 这笔退款下一步怎么处理？"
    body = CreateRunRequest(requestId=uuid4(), caseId="38", question=question)
    snapshot = {"provider": "scripted", "name": "offline", "maxOutputTokens": 700}
    created, _ = await store.create(employee(), body, snapshot, "pg-graph-test")
    run_id = created["run_id"]
    grant = {
        "grantId": str(uuid4()),
        "generation": 1,
        "expiresAt": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }
    await store.authorize(run_id, grant)
    first = await store.claim("first-worker")
    runtime = SimpleNamespace(
        store=store,
        business=InterruptedJava(),
        model=OfflineModel(),
        model_snapshot=snapshot,
        checkpoint_key=SecretStr(base64.b64encode(os.urandom(32)).decode()),
    )

    # 1. 第一位 Worker 已读两份 Java 回执，已得到一次模型决定，停在调用第二轮模型前。
    async with for_run(runtime, first) as saver:
        with pytest.raises(ConnectionError, match="进程中断"):
            await investigate(store, runtime.business, runtime.model, first, checkpointer=saver)
        saved = await saver.aget_tuple({"configurable": {"thread_id": str(run_id)}})
        assert saved.checkpoint["channel_values"]["round_no"] == 1
        assert set(saved.checkpoint["channel_values"]["receipts"]) == {
            "case-context",
            "case-blockers",
        }
    assert runtime.model.calls == 1

    # 2. 关闭第一条数据库连接，模拟租约到期；让 Worker 从另一条连接恢复该案件。
    expire_lease(store, first)
    assert await store.recover_one() == 1
    second = await store.claim("second-worker")
    assert second["run_id"] == run_id and second["execution_epoch"] > first["execution_epoch"]
    await run_one(runtime, second)
    finished = await store.owned(run_id, employee())
    assert finished["status"] == "SUCCEEDED", finished["last_error_code"]
    assert runtime.business.tools == ["case-context", "case-blockers"]
    assert finished["model_call_count"] == runtime.model.calls == 3
    assert finished["reserved_tokens"] == 0
    report = store.report(finished)
    referenced = {item["evidenceId"] for item in await store.evidence_index(run_id)}
    assert report["modelSource"] == "SCRIPTED" and report["basisHash"] == BASIS
    assert report["sourceEvidenceIds"] and set(report["sourceEvidenceIds"]) == referenced

    # 3. 原生保存器解密后能读到正式结果；物理表里没有客服问题和退款单号的明文。
    async with for_run(runtime, second) as saver:
        latest = await saver.aget_tuple({"configurable": {"thread_id": str(run_id)}})
        checked_report = latest.checkpoint["channel_values"]["report"]
        # 图保留已校验的业务结果；发布时数据库另加任务号、核验时间等收件信息。
        assert checked_report["sourceEvidenceIds"] == report["sourceEvidenceIds"]
        assert checked_report == {key: report[key] for key in checked_report}
    with store.connect() as db:
        history = db.execute(
            "SELECT checkpoint,metadata FROM checkpoints WHERE thread_id=%s", (str(run_id),)
        ).fetchall()
        blobs = db.execute(
            """SELECT type,blob FROM checkpoint_blobs WHERE thread_id=%s AND blob IS NOT NULL
               UNION ALL
               SELECT type,blob FROM checkpoint_writes WHERE thread_id=%s AND blob IS NOT NULL""",
            (str(run_id), str(run_id)),
        ).fetchall()
    assert len(history) > 2 and any("aes" in row["type"] for row in blobs)
    raw = json.dumps(history, default=str).encode() + b"".join(bytes(row["blob"]) for row in blobs)
    for private_value in (b"OFFLINE-PRIVATE-SENTINEL", b"SANDBOX-1", grant["grantId"].encode()):
        assert private_value not in raw
