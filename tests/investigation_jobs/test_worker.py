"""案件Worker主线与失败边界；全部替换外部IO，不调用模型、不连接回归测试数据库。"""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from pydantic import SecretStr

from app.errors import AppError
from app.jobs import worker
from app.jobs.store import fingerprint


@pytest.fixture
def sample():
    """参数: 无。返回: 一笔已领取任务、无JWT冻结资料及外部资源替身。"""
    run_id = str(uuid4())
    payload = {
        "caseId": "56",
        "question": "退款到哪一步了？",
        "includeKnowledge": False,
        "materialIds": [],
        "requestId": str(uuid4()),
        "predecessorRunId": None,
    }
    identity = {"tenantId": "1", "companyId": "4", "actorId": "13"}
    frozen = {
        "runId": run_id,
        "caseId": "56",
        "identity": identity,
        "includeKnowledge": False,
        "materialIds": [],
        "traceId": "test-trace",
        "basisHash": "a" * 64,
        "grant": {"grantId": str(uuid4())},
    }
    row = {
        "run_id": run_id,
        "tenant_id": "1",
        "company_id": "4",
        "actor_id": "13",
        "case_id": "56",
        "runtime_hash": "test-runtime",
        "max_active_ms": 30000,
        "active_ms": 1000,
        "request_hash": fingerprint(payload),
        "input_ciphertext": payload,
        "runtime_ciphertext": frozen,
        "checkpoint_ciphertext": None,
        "execution_epoch": 2,
        "lease_owner": "test-worker",
        "grant_expires_at": datetime.now(UTC) + timedelta(minutes=1),
    }
    store = SimpleNamespace(
        open=lambda value, context: value,
        lease_seconds=30,
        pending_cancellation=AsyncMock(return_value=None),
        recover_one=AsyncMock(return_value=None),
        claim=AsyncMock(return_value=row),
        finish=AsyncMock(),
        stop=AsyncMock(),
        heartbeat=AsyncMock(return_value=True),
    )
    settings = SimpleNamespace(
        business_base_url="http://java.test",
        ai_service_token=SecretStr("test-secret"),
        # Worker按引擎模式路由；本文件全部用例测单引擎主线，显式固定single。
        investigation_engine_mode="single",
    )
    resources = {
        "jobs": store,
        "runtimeHash": "test-runtime",
        "http": object(),
        "settings": settings,
        "model": object(),
    }
    return row, resources, frozen


async def test_mainline_uses_same_graph_and_checks_before_publish(sample, monkeypatch):
    """参数: 本人领取场景。返回: 无；证明核验→图→结论校验→再核验→条件发布的顺序。"""
    row, resources, frozen = sample
    order = []
    state = {"basisHash": frozen["basisHash"]}

    async def basis(runtime, current=None):
        """参数: 无JWT运行资料及可选完成状态。返回: 确定核验时间并记录调用顺序。"""
        assert "authorization" not in runtime
        order.append("check-final" if current else "check-before")
        return "2026-11-28T12:00:00Z"

    async def graph(question, runtime):
        """参数: 原问题和同一图资源。返回: 确定性状态，不替换为另一个旧应用。"""
        assert question == "退款到哪一步了？"
        assert runtime["jobRow"] is row
        order.append("graph")
        return state

    monkeypatch.setattr(worker, "validate_delegated_basis", basis)
    monkeypatch.setattr(worker, "execute_investigation", graph)
    monkeypatch.setattr(worker, "validate_report", lambda value: order.append("report") or {})
    monkeypatch.setattr(
        worker,
        "validate_knowledge_report",
        lambda value, runtime: order.append("knowledge"),
    )
    monkeypatch.setattr(worker, "build_response", lambda *args: {"report": "checked"})
    await worker.investigate_claimed(row, resources)
    assert order == ["check-before", "graph", "report", "knowledge", "check-final"]
    resources["jobs"].finish.assert_awaited_once_with(row, {"report": "checked"})


async def test_multi_mode_routes_to_supervisor_graph(sample, monkeypatch):
    """参数: engine_mode=multi的领取场景。返回: 无；证明Worker按配置把任务交给Supervisor主图。"""
    row, resources, frozen = sample
    resources["settings"].investigation_engine_mode = "multi"
    order = []
    state = {"basisHash": frozen["basisHash"]}

    async def multi_graph(question, runtime):
        """参数: 原问题和主图资源。返回: 确定性state，记录路由到了多Agent引擎。"""
        assert question == "退款到哪一步了？"
        assert runtime["jobRow"] is row
        order.append("multi-graph")
        return state

    async def single_graph(question, runtime):
        """参数: 同上。返回: 若被调用即失败——multi模式不能落回单引擎。"""
        order.append("single-graph")
        return state

    monkeypatch.setattr(worker, "run_multi_agent_investigation", multi_graph)
    monkeypatch.setattr(worker, "execute_investigation", single_graph)
    monkeypatch.setattr(
        worker, "validate_delegated_basis", AsyncMock(return_value="2026-11-28T12:00:00Z")
    )
    monkeypatch.setattr(worker, "validate_report", lambda value: {})
    monkeypatch.setattr(worker, "validate_knowledge_report", lambda *args: None)
    monkeypatch.setattr(worker, "build_response", lambda *args: {"report": "checked"})
    await worker.investigate_claimed(row, resources)
    assert order == ["multi-graph"]
    resources["jobs"].finish.assert_awaited_once_with(row, {"report": "checked"})


async def test_final_basis_change_never_finishes(sample, monkeypatch):
    """参数: 模型等待期间依据变化。返回: 无；旧报告必须留作STALE，不能提交成功结果。"""
    row, resources, _ = sample
    monkeypatch.setattr(
        worker,
        "validate_delegated_basis",
        AsyncMock(side_effect=["2026-11-28T12:00:00Z", AppError("BASIS_CHANGED", "变更", 409)]),
    )
    monkeypatch.setattr(worker, "execute_investigation", AsyncMock(return_value={}))
    monkeypatch.setattr(worker, "validate_report", lambda value: {})
    monkeypatch.setattr(worker, "validate_knowledge_report", lambda *args: None)
    await worker.run_claimed(row, resources)
    resources["jobs"].finish.assert_not_awaited()
    resources["jobs"].stop.assert_awaited_once_with(row, "STALE", "BASIS_CHANGED")


@pytest.mark.parametrize(
    "code,status",
    [
        ("GRANT_EXPIRED", "WAITING_AUTH"),
        ("PERMISSION_DENIED", "WAITING_AUTH"),
        ("AUTH_REQUIRED", "WAITING_AUTH"),
        ("MATERIAL_BASIS_CHANGED", "STALE"),
        ("KNOWLEDGE_SCOPE_CHANGED", "STALE"),
        ("CALL_OUTCOME_UNKNOWN", "UNKNOWN"),
        ("SERVICE_AUTH_REQUIRED", "FAILED"),
    ],
)
async def test_stop_classification_keeps_user_auth_separate(sample, code, status):
    """参数: 真实停止原因。返回: 无；只有本人可补的授权问题等待续权，服务Key错误不能误导本人。"""
    row, resources, _ = sample
    await worker.stop_failed_run(row, resources["jobs"], AppError(code, "test", 403))
    resources["jobs"].stop.assert_awaited_once_with(row, status, code)


async def test_lost_lease_cancels_local_work_without_overwriting_state(sample, monkeypatch):
    """参数: 心跳失权场景。返回: 无；取消本地等待，但不把另一执行者或页面的状态覆盖掉。"""
    row, resources, _ = sample
    interrupted = asyncio.Event()

    async def executing(*args):
        """参数: 领取信息。返回: 等待期间仅记录协程是否被停止。"""
        try:
            await asyncio.Event().wait()
        finally:
            interrupted.set()

    monkeypatch.setattr(worker, "investigate_claimed", executing)
    monkeypatch.setattr(
        worker, "keep_lease", AsyncMock(side_effect=AppError("LEASE_LOST", "lost", 409))
    )
    await worker.run_claimed(row, resources)
    assert interrupted.is_set()
    resources["jobs"].finish.assert_not_awaited()
    resources["jobs"].stop.assert_not_awaited()


async def test_shutdown_keeps_running_record_for_recovery(sample, monkeypatch):
    """参数: 进程停止而非业务取消。返回: 无；不伪造FAILED或CANCELLED，不吞掉中断。"""
    row, resources, _ = sample
    started = asyncio.Event()

    async def executing(*args):
        """参数: 领取信息。返回: 无，仅等待进程停止。"""
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "investigate_claimed", executing)
    task = asyncio.create_task(worker.run_claimed(row, resources))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    resources["jobs"].finish.assert_not_awaited()
    resources["jobs"].stop.assert_not_awaited()


def test_restore_checks_runtime_input_and_checkpoint(sample):
    """参数: 原任务。返回: 无；恢复不能改输入/依据/身份，也不能从不认识的节点开始。"""
    row, resources, frozen = sample
    checkpoint = {"nextNode": "publish", "basisHash": frozen["basisHash"]}
    row["checkpoint_ciphertext"] = checkpoint
    payload, runtime, seconds = worker.restore_runtime(row, resources)
    assert runtime["resumeState"] is checkpoint
    assert runtime["jobStore"] is resources["jobs"]
    assert seconds == 29
    assert payload["caseId"] == "56"
    for key, value, expected in [
        ("runtime_hash", "changed", "RUNTIME_CHANGED"),
        ("active_ms", 30000, "ACTIVE_BUDGET_EXCEEDED"),
        ("request_hash", "wrong", "CHECKPOINT_INVALID"),
        ("actor_id", "999", "CHECKPOINT_INVALID"),
        ("checkpoint_ciphertext", {"nextNode": "unknown"}, "CHECKPOINT_INVALID"),
    ]:
        changed = dict(row, **{key: value})
        with pytest.raises(AppError) as failure:
            worker.restore_runtime(changed, resources)
        assert failure.value.code == expected


async def test_delegated_check_is_no_jwt_and_validates_both_domains(sample, monkeypatch):
    """参数: 启用知识与材料的后台任务。返回: 无；三份依据都核验，仅传服务凭据。"""
    _, resources, frozen = sample
    runtime = {
        **resources,
        **frozen,
        "includeKnowledge": True,
        "knowledgeScopeHash": "b" * 64,
        "materialGrant": {"grantId": "material-grant"},
    }
    material = AsyncMock()
    post = AsyncMock(
        return_value={
            "basisHash": "a" * 64,
            "knowledgeScopeHash": "b" * 64,
            "projectionVersion": worker.PROFILE,
            "validatedAt": "2026-11-28T12:00:00Z",
        }
    )
    monkeypatch.setattr(worker, "recheck_materials", material)
    monkeypatch.setattr(worker, "post_java", post)
    assert await worker.validate_delegated_basis(runtime) == "2026-11-28T12:00:00Z"
    material.assert_awaited_once_with({"materialGrant": runtime["materialGrant"]}, runtime)
    assert "Authorization" not in post.call_args.args[3]
    assert post.call_args.args[2]["expectedKnowledgeScopeHash"] == "b" * 64
    post.return_value["knowledgeScopeHash"] = "changed"
    with pytest.raises(AppError, match="依据变化"):
        await worker.validate_delegated_basis(runtime)


async def test_poll_cleans_cancelled_and_recovers_before_claim(sample, monkeypatch):
    """参数: 取消和恢复候选。返回: 无；明确轮询顺序，空队列不会偷偷调用模型。"""
    row, resources, _ = sample
    store = resources["jobs"]
    store.pending_cancellation.return_value = row
    store.recover_one.return_value = {
        "run_id": row["run_id"],
        "status": "UNKNOWN",
        "error_code": "CALL_OUTCOME_UNKNOWN",
    }
    store.claim.return_value = None
    order = Mock()
    cleanup = AsyncMock()
    monkeypatch.setattr(worker, "cleanup_authorization", cleanup)
    execute = AsyncMock()
    monkeypatch.setattr(worker, "run_claimed", execute)
    for name, function in [
        ("cancel", store.pending_cancellation),
        ("cleanup", cleanup),
        ("recover", store.recover_one),
        ("claim", store.claim),
    ]:
        order.attach_mock(function, name)
    assert await worker.run_once(resources, "worker") is True
    assert [call[0] for call in order.mock_calls] == [
        "cancel",
        "cleanup",
        "recover",
        "claim",
    ]
    execute.assert_not_awaited()
