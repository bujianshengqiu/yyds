"""客服本人在 Java 回执迟到时仍能停止、续权和重新调查。测试使用真实独立 PostgreSQL 表。"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.clients.java_http import JavaClientError
from app.errors import AppError
from app.schemas.run import ControlRequest, CreateRunRequest
from app.services import controls, runs


@pytest.fixture
def setup_state(store):
    """参数: 测试库。返回: 本人的可信身份和一个能模拟授权代次的 Java 服务。"""
    identity = {"tenantId": "1", "companyId": "2", "actorId": "3"}
    state = SimpleNamespace(
        store=store,
        iam=AsyncMock(),
        business=AsyncMock(),
        model_configured=True,
        model_snapshot={"provider": "scripted"},
    )
    state.iam.current_identity.return_value = identity
    state.business.authorization_state.return_value = 1

    async def issue(
        run_id,
        case_id,
        company_id,
        authorization,
        trace_id,
        *,
        command_id=None,
        generation=0,
        profile="CASE_BRIEF_V1",
    ):
        """参数: 已确认身份、案件、稳定命令与预期代次。返回: 该 run 的下一代只读授权。"""
        return {
            **identity,
            "runId": str(run_id),
            "caseId": case_id,
            "toolProfile": profile,
            "status": "ACTIVE",
            "grantId": str(uuid4()),
            "generation": generation + 1,
            "expiresAt": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        }

    state.business.create_grant.side_effect = issue
    return state, identity


@pytest.mark.integration
async def test_cancellation_reconciles_and_reinvestigation_stays_idempotent(setup_state):
    """参数: 已通过 IAM 的客服。返回: 撤权丢回执时先冻结，确认后另开，重试只返回同一后继任务。"""
    state, who = setup_state
    auth = "Bearer synthetic"
    req = CreateRunRequest(caseId="38", question="现在可以怎么处理？", requestId=uuid4())
    original = await runs.create_run(state, req, auth, "2", "t1")
    run_id = UUID(original["runId"])
    cancel = ControlRequest(requestId=uuid4(), expectedVersion=original["version"])
    state.business.revoke.side_effect = JavaClientError("BUSINESS_TIMEOUT", "回执不明", 503)
    first = await controls.cancel_run(state, run_id, cancel, auth, "2", "t2")
    assert first["status"] == "CANCEL_PENDING"
    assert await state.store.claim("other") is None
    state.business.revoke.side_effect = None
    again = await controls.cancel_run(state, run_id, cancel, auth, "2", "t3")
    assert again["status"] == "CANCELLED" and again["commandStatus"] == "SUCCEEDED"
    new = ControlRequest(
        requestId=uuid4(), expectedVersion=again["version"], question="新问题是什么？"
    )
    one = await controls.reinvestigate(state, run_id, new, auth, "2", "t4")
    two = await controls.reinvestigate(state, run_id, new, auth, "2", "t5")
    assert one["resultRunId"] == two["resultRunId"] != str(run_id)
    child = await state.store.owned(UUID(one["resultRunId"]), who)
    assert child["predecessor_run_id"] == run_id and child["status"] == "QUEUED"
    assert (await state.store.owned(run_id, who))["status"] == "CANCELLED"


@pytest.mark.integration
async def test_waiting_owner_renews_one_command_after_receipt_loss(setup_state):
    """参数: 真实任务库和模拟Java。返回: 续权请求只外发一次，命令重试能取回并使用第二代授权。"""
    state, who = setup_state
    req = CreateRunRequest(caseId="38", question="进度是什么？", requestId=uuid4())
    original = await runs.create_run(state, req, "Bearer old", "2", "t1")
    run_id = UUID(original["runId"])
    claimed = await state.store.claim("worker")
    await state.store.stop_execution(claimed, "WAIT_AUTH", "GRANT_EXPIRED")
    expired = await state.store.owned(run_id, who)
    command = ControlRequest(requestId=uuid4(), expectedVersion=expired["version"])
    issue = state.business.create_grant.side_effect
    later = await issue(
        run_id, "38", "2", "Bearer renewed", "t2", command_id=command.requestId, generation=1
    )
    state.business.create_grant.side_effect = JavaClientError("BUSINESS_TIMEOUT", "模拟丢回执", 503)
    first = await controls.continue_run(state, run_id, command, "Bearer renewed", "2", "t2")
    assert first["commandStatus"] == "UNKNOWN"
    state.business.lookup_grant.return_value = later
    retry = await controls.continue_run(state, run_id, command, "Bearer renewed", "2", "t3")
    assert retry["status"] == "QUEUED" and retry["commandStatus"] == "SUCCEEDED"
    assert state.business.create_grant.await_count == 2  # 首授一次，续权一次。
    assert (await state.store.owned(run_id, who))["grant_generation"] == 2


@pytest.mark.integration
async def test_owner_can_renew_from_zero_after_definitive_denials(setup_state):
    """首授和上次零代续权都明确被拒且从未执行，客服可再次申请，得到第一代有效授权。"""
    state, who = setup_state
    request = CreateRunRequest(caseId="38", question="请核查这次退款", requestId=uuid4())
    run, _ = await state.store.create(who, request, state.model_snapshot, "create")
    run_id = run["run_id"]
    denied = await state.store.authorization_error(
        run_id, "PERMISSION_DENIED", False, http_status=403
    )
    state.business.authorization_state.side_effect = JavaClientError(
        "RESOURCE_NOT_FOUND", "该任务从未签发授权", 404
    )
    issue = state.business.create_grant.side_effect
    state.business.create_grant.side_effect = JavaClientError("PERMISSION_DENIED", "拒绝签发", 403)
    first = ControlRequest(requestId=uuid4(), expectedVersion=denied["version"])
    refused = await controls.continue_run(state, run_id, first, "Bearer test", "2", "first")
    assert refused["commandStatus"] == "FAILED"

    state.business.create_grant.side_effect = issue
    second = ControlRequest(requestId=uuid4(), expectedVersion=refused["version"])
    renewed = await controls.continue_run(state, run_id, second, "Bearer test", "2", "second")
    assert (renewed["status"], renewed["commandStatus"]) == ("QUEUED", "SUCCEEDED")
    assert (await state.store.owned(run_id, who))["grant_generation"] == 1
    assert [call.kwargs["generation"] for call in state.business.create_grant.await_args_list] == [
        0,
        0,
    ]


@pytest.mark.integration
async def test_missing_java_grant_after_execution_blocks_new_renewal(setup_state):
    """Worker 已经执行过，即使 Java 一时查不到授权，也不能把原任务当成从未签发。"""
    state, who = setup_state
    request = CreateRunRequest(caseId="38", question="请核查这次退款", requestId=uuid4())
    original = await runs.create_run(state, request, "Bearer test", "2", "create")
    run_id = UUID(original["runId"])
    claimed = await state.store.claim("worker")
    await state.store.stop_execution(claimed, "WAIT_AUTH", "GRANT_EXPIRED")
    run = await state.store.owned(run_id, who)
    state.business.authorization_state.side_effect = JavaClientError(
        "RESOURCE_NOT_FOUND", "Java 查不到原任务授权", 404
    )
    command = ControlRequest(requestId=uuid4(), expectedVersion=run["version"])
    with pytest.raises(AppError) as denied:
        await controls.continue_run(state, run_id, command, "Bearer test", "2", "renew")
    assert denied.value.code == "GRANT_STATE_UNKNOWN"
    assert await state.store.control_history(run_id) == []
    assert state.business.create_grant.await_count == 1  # 只有原来的首授。


@pytest.mark.integration
async def test_expired_renewal_retains_actual_generation(setup_state):
    """参数: 已到期的原任务。返回: 迟到的续权回执记录真实代次，失效授权无法用于执行。"""
    state, who = setup_state
    request = CreateRunRequest(caseId="38", question="请核查退款进度", requestId=uuid4())
    summary = await runs.create_run(state, request, "Bearer test", "2", "create")
    run_id = UUID(summary["runId"])
    claimed = await state.store.claim("worker")
    await state.store.stop_execution(claimed, "WAIT_AUTH", "GRANT_EXPIRED")
    run = await state.store.owned(run_id, who)
    command = ControlRequest(requestId=uuid4(), expectedVersion=run["version"])
    grant = await state.business.create_grant.side_effect(
        run_id, "38", "2", "Bearer test", "renew", command_id=command.requestId, generation=1
    )
    grant["expiresAt"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    state.business.create_grant.side_effect = None
    state.business.create_grant.return_value = grant
    result = await controls.continue_run(state, run_id, command, "Bearer test", "2", "renew")
    assert (result["status"], result["errorCode"]) == ("WAIT_AUTH", "GRANT_EXPIRED")
    assert (await state.store.owned(run_id, who))["grant_generation"] == 2
    assert await state.store.claim("worker") is None
