"""用专用 PostgreSQL 测试库验证真实锁、外发回放和崩溃恢复。没有指定测试库时跳过。"""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.persistence.store import StoreError
from app.schemas.run import CreateRunRequest
from tests.case_investigation.sandbox_runtime import owned_by_request


def employee():
    """参数: 无。返回: 仅用于本用例的 IAM 测试身份。"""
    return {"tenantId": "1", "companyId": "4", "actorId": "7"}


async def queued_task(store):
    """参数: 独立测试库。返回: 已保存授权、等待领取的本测试任务。"""
    body = CreateRunRequest(requestId=uuid4(), caseId="38", question="这笔退款怎么样？")
    run, _ = await store.create(employee(), body, {"provider": "test", "name": "offline"}, "trace")
    grant = {
        "grantId": str(uuid4()),
        "generation": 1,
        "expiresAt": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }
    return await store.authorize(run["run_id"], grant)


def expire_lease(store, run):
    """参数: 测试存储和任务。返回: 无；精确模拟这一笔任务的 Worker 租约到期。"""
    with store.connect() as db:
        db.execute(
            "UPDATE run SET lease_expires_at=now()-interval '1 millisecond' WHERE run_id=%s",
            (run["run_id"],),
        )


@pytest.mark.integration
async def test_concurrent_create_and_replay(store):
    """参数: 测试库。返回: 验证并发幂等、同键异参、权限过滤和授权结果不明后的原任务重用。"""
    body = CreateRunRequest(requestId=uuid4(), caseId="38", question="客户现在需要做什么？")
    original, repeated = await asyncio.gather(
        store.create(employee(), body, {}, "trace1"), store.create(employee(), body, {}, "trace2")
    )
    run_id = original[0]["run_id"]
    assert repeated[0]["run_id"] == run_id
    assert original[1] != repeated[1]
    assert body.question.encode() not in bytes(original[0]["question_ciphertext"])
    other = body.model_copy(update={"question": "换了一个问题"})
    with pytest.raises(StoreError, match="同一请求编号"):
        await store.create(employee(), other, {}, "trace")
    await store.authorization_error(run_id, "BUSINESS_TIMEOUT", uncertain=True)
    found, is_new = await store.create(employee(), body, {}, "trace")
    assert found["status"] == "AUTHORIZING" and not is_new
    foreign = {**employee(), "companyId": "5"}
    with pytest.raises(StoreError) as denied:
        await store.owned(run_id, foreign)
    assert denied.value.status == 404
    assert await store.list_owned(foreign, 1, 10, "CASE_BRIEF") == ([], 0)


@pytest.mark.integration
async def test_recover_confirmed_calls_and_fence_old_worker(store):
    """参数: 测试库。返回: 验证调用可回放、证据可追溯，以及任务被接手后原领取者不能发布。"""
    await queued_task(store)
    first, second = await asyncio.gather(store.claim("w1"), store.claim("w2"))
    assert (first is None) != (second is None)
    run = first or second
    assert run["question"] == "这笔退款怎么样？" and run["grant"]["generation"] == 1
    op = uuid4()
    attempt, old = await store.start_call(run, "TOOL", "case-context", op)
    assert old is None
    observed = datetime.now(UTC).isoformat()
    payload = {
        "basisHash": "a" * 64,
        "observedAt": observed,
        "facts": [
            {
                "sourceKey": "REFUND:4",
                "sourceVersion": "7",
                "fieldPath": "refund.status",
                "value": "PENDING",
                "allowedUsages": ["CASE_SUMMARY"],
            }
        ],
    }
    await store.save_tool_evidence(run, attempt, payload)
    expire_lease(store, run)
    assert await store.recover_one() == 1
    restored = await store.claim("w3")
    assert restored["execution_epoch"] > run["execution_epoch"]
    assert not await store.heartbeat(run)
    with pytest.raises(StoreError) as fence:
        await store.publish(run, {"report": "执行租约到期后才返回的报告"}, observed)
    assert fence.value.code == "LEASE_LOST"
    assert await store.start_call(restored, "TOOL", "case-context", op) == (attempt, payload)
    evidence = await store.evidence(run["run_id"])
    assert evidence[0]["value"] == "PENDING"
    assert evidence == await store.evidence(run["run_id"], evidence[0]["evidenceId"])
    assert "value" not in (await store.evidence_index(run["run_id"]))[0]
    op = uuid4()
    attempt, _ = await store.start_call(restored, "MODEL", "offline", op, reserve_tokens=100)
    await store.record_model_reply(
        restored, attempt, {"report": "test"}, usage={"total_tokens": 15}
    )
    await store.publish(restored, {"evidenceId": evidence[0]["evidenceId"]}, observed)
    finished = await store.owned(run["run_id"], employee())
    assert finished["status"] == "SUCCEEDED" and finished["used_tokens"] == 15
    assert finished["reserved_tokens"] == 0 and len(await store.steps(run["run_id"])) == 2
    assert store.report(finished)["evidenceId"] == evidence[0]["evidenceId"]


@pytest.mark.integration
async def test_unknown_model_request_is_never_resent(store):
    """参数: 测试库。返回: 验证外发后崩溃不能二次扣费，未确认用量继续保留。"""
    await queued_task(store)
    run = await store.claim("first")
    await store.start_call(run, "MODEL", "offline", uuid4(), reserve_tokens=10)
    expire_lease(store, run)
    await store.recover_one()
    row = await store.owned(run["run_id"], employee())
    assert row["status"] == "WAIT_MANUAL" and row["reserved_tokens"] == 10
    assert (await store.steps(run["run_id"]))[0]["status"] == "UNKNOWN"
    assert await store.claim("another") is None


@pytest.mark.integration
async def test_stale_read_closes_inflight_call(store):
    """参数: 测试库。返回: 验证查看时发现依据变化会收回执行权且保留未确认费用。"""
    await queued_task(store)
    run = await store.claim("worker")
    attempt_id, _ = await store.start_call(run, "MODEL", "draft", uuid4(), reserve_tokens=25)
    stale = await store.mark_stale(run["run_id"])
    assert stale["status"] == "STALE" and stale["reserved_tokens"] == 25
    assert (await store.steps(run["run_id"]))[0]["status"] == "UNKNOWN"
    with pytest.raises(StoreError) as revoked:
        await store.record_model_reply(run, attempt_id, {"late": True}, usage={"total_tokens": 5})
    assert revoked.value.code == "LEASE_LOST"


@pytest.mark.integration
async def test_invalid_grant_key_and_recovered_expiration(store):
    """参数: 测试库。返回: 验证损坏密文只影响一条任务及授权到期的崩溃恢复。"""
    first = await queued_task(store)
    with store.connect() as db:
        db.execute(
            "UPDATE run SET grant_ciphertext=%s WHERE run_id=%s", (bytes(32), first["run_id"])
        )
    assert await store.claim("worker") is None
    failed = await store.owned(first["run_id"], employee())
    assert failed["status"] == "WAIT_MANUAL" and failed["last_error_code"] == "STATE_DECRYPT_FAILED"
    await queued_task(store)
    run = await store.claim("worker")
    attempt, _ = await store.start_call(run, "TOOL", "case-context", uuid4())
    await store.fail_call(run, "TOOL", attempt, "GRANT_EXPIRED", False)
    expire_lease(store, run)
    await store.recover_one()
    assert (await store.owned(run["run_id"], employee()))["status"] == "WAIT_AUTH"


@pytest.mark.integration
@pytest.mark.parametrize("usage,expected_status", [(None, "published"), (20000, "over_budget")])
async def test_publish_uses_provider_usage_or_holds_reservation(store, usage, expected_status):
    """参数: 测试库、模型实际用量、期望状态。返回: 验证超预算拒发和用量未知时保留预占。"""
    await queued_task(store)
    run = await store.claim("worker")
    observed = datetime.now(UTC).isoformat()
    attempt, _ = await store.start_call(run, "TOOL", "case-context", uuid4())
    await store.save_tool_evidence(
        run, attempt, {"basisHash": "b" * 64, "observedAt": observed, "facts": []}
    )
    attempt, _ = await store.start_call(run, "MODEL", "draft", uuid4(), reserve_tokens=400)
    await store.record_model_reply(run, attempt, {}, usage={"total_tokens": usage})
    if expected_status == "over_budget":
        with pytest.raises(StoreError) as error:
            await store.publish(run, {"report": "test"}, observed)
        assert error.value.code == "MODEL_BUDGET_EXCEEDED"
    else:
        await store.publish(run, {"report": "test"}, observed)
        final = await store.owned(run["run_id"], employee())
        assert final["reserved_tokens"] == 400 and final["used_tokens"] == 0


@pytest.mark.integration
async def test_replay_before_validating_model_key(store):
    """参数: 专用测试库。返回: 模型密钥移除后仍能取回已经受理的请求；换问法应返回冲突。"""
    request = CreateRunRequest(requestId=uuid4(), caseId="38", question="退款到账了吗？")
    row, _ = await store.create(employee(), request, {}, "t1")
    same, first = await store.create(employee(), request, {}, "t2", model_configured=False)
    assert same["run_id"] == row["run_id"] and not first
    with pytest.raises(StoreError) as error:
        await store.create(
            employee(),
            request.model_copy(update={"question": "修改后的问题"}),
            {},
            "t3",
            model_configured=False,
        )
    assert error.value.code == "IDEMPOTENCY_CONFLICT"


@pytest.mark.integration
async def test_rejected_report_and_late_usage_settled_once(store):
    """参数: 专用测试库。返回: 坏格式记 FAILED，已收回执行权的迟到费用也只结算一次。"""
    await queued_task(store)
    run = await store.claim("first")
    attempt, _ = await store.start_call(run, "MODEL", "draft", uuid4(), reserve_tokens=80)
    await store.record_model_reply(
        run,
        attempt,
        {"invalidReport": True},
        usage={"input_tokens": 8, "output_tokens": 4, "total_tokens": 12},
        provider_request_id="provider-local",
        error_code="REPORT_SCHEMA_INVALID",
    )
    step = (await store.steps(run["run_id"]))[0]
    assert (
        step["status"],
        step["errorCode"],
        step["inputTokens"],
        step["outputTokens"],
        step["totalTokens"],
        step["providerRequestId"],
    ) == ("FAILED", "REPORT_SCHEMA_INVALID", 8, 4, 12, "provider-local")
    late, _ = await store.start_call(run, "MODEL", "late", uuid4(), reserve_tokens=30)
    await store.mark_stale(run["run_id"])
    for _ in range(2):
        with pytest.raises(StoreError) as error:
            await store.record_model_reply(run, late, {"received": True}, usage={"total_tokens": 5})
        assert error.value.code == "LEASE_LOST"
    result = await store.owned(run["run_id"], employee())
    assert (result["status"], result["used_tokens"], result["reserved_tokens"]) == ("STALE", 17, 0)


@pytest.mark.integration
async def test_cancel_races_with_renewal_and_fences_worker(store):
    """参数: 隔离测试库。返回: 续权晚于取消时只能清理新代次，原任务不会再被领取。"""
    first = await queued_task(store)
    run_id = first["run_id"]
    run = await store.claim("a", run_id=run_id)
    await store.stop_execution(run, "WAIT_AUTH", "GRANT_EXPIRED")
    waiting = await store.owned(run_id, employee())
    renewal, cancel = uuid4(), uuid4()
    row, _, created = await store.begin_control(
        employee(), run_id, "REAUTHORIZE", renewal, waiting["version"], 1
    )
    assert created and row["status"] == "WAIT_AUTH"
    row, _, created = await store.begin_control(
        employee(), run_id, "CANCEL", cancel, row["version"]
    )
    assert created and row["status"] == "CANCEL_PENDING"
    # 原代次的撤权回执先到，不能提前说“取消完成”。
    row, cmd = await store.finish_control(run_id, cancel, revoked_generation=1)
    assert row["status"] == "CANCEL_PENDING" and cmd["status"] == "PENDING"
    grant = {**run["grant"], "grantId": str(uuid4()), "generation": 2, "status": "ACTIVE"}
    row, _ = await store.finish_control(run_id, renewal, grant=grant)
    assert row["status"] == "CANCEL_PENDING" and row["grant_generation"] == 2
    row, _ = await store.finish_control(run_id, cancel, revoked_generation=1)
    assert row["status"] == "CANCEL_PENDING"
    row, cmd = await store.finish_control(run_id, cancel, revoked_generation=2)
    assert row["status"] == "CANCELLED" and cmd["status"] == "SUCCEEDED"
    assert await store.claim("b", run_id=run_id) is None
    assert not await store.heartbeat(run)
    with pytest.raises(StoreError):
        await store.begin_control(
            {**employee(), "actorId": "88"}, run_id, "CANCEL", cancel, row["version"]
        )


@pytest.mark.integration
async def test_reauthorization_replays_successes_and_retries_only_rejected_tools(store):
    """参数: 测试存储。返回: 续权保留先前调用的回执，只补查上一代明确被拒绝的工具。"""
    task = await queued_task(store)
    run_id = task["run_id"]
    run = await store.claim("before", run_id=run_id)
    operation = uuid4()
    old_attempt, _ = await store.start_call(run, "TOOL", "case-blockers", operation)
    await store.fail_call(run, "TOOL", old_attempt, "DENIED_IN_JAVA", False, status_code=403)
    expire_lease(store, run)
    await store.recover_one()
    old = await store.owned(run_id, employee())
    assert old["status"] == "WAIT_AUTH"
    cmd = uuid4()
    row, _, first = await store.begin_control(
        employee(), run_id, "REAUTHORIZE", cmd, old["version"], 1
    )
    assert first
    grant = {**run["grant"], "grantId": str(uuid4()), "generation": 2, "status": "ACTIVE"}
    row, _ = await store.finish_control(run_id, cmd, grant=grant)
    assert row["status"] == "QUEUED"
    assert not (
        await store.begin_control(employee(), run_id, "REAUTHORIZE", cmd, old["version"], 2)
    )[2]
    resumed = await store.claim("after", run_id=run_id)
    next_attempt, cached = await store.start_call(resumed, "TOOL", "case-blockers", operation)
    assert cached is None and next_attempt != old_attempt


@pytest.mark.integration
async def test_incompatible_table_and_missing_scope_constraint_are_not_ready(store):
    """参数: 全新测试 schema。返回: 表齐全但缺少字段或幂等约束时也要显示未就绪。"""
    from app.errors import AppError

    assert (await store.ready())["ready"]
    with store.connect() as conn:
        conn.execute("ALTER TABLE attempt ALTER COLUMN output_tokens TYPE bigint")
    with pytest.raises(AppError) as wrong:
        await store.ready()
    assert wrong.value.code == "DATABASE_NOT_READY" and "output_tokens" in wrong.value.message
    with store.connect() as conn:
        conn.execute("ALTER TABLE attempt ALTER COLUMN output_tokens TYPE integer")
        conn.execute(
            "ALTER TABLE run DROP CONSTRAINT run_tenant_id_company_id_actor_id_request_id_key"
        )
    with pytest.raises(AppError) as missing:
        await store.ready()
    assert missing.value.code == "DATABASE_NOT_READY" and "tenant_id" in missing.value.message


@pytest.mark.integration
async def test_reinvestigation_creates_new_run_and_replays_parent_command(store):
    """参数: 测试存储。返回: 另开调查产生新任务和账本，同一命令再次提交只回原回执。"""
    first = await queued_task(store)
    run_id = first["run_id"]
    command = uuid4()
    row, _, _ = await store.begin_control(employee(), run_id, "CANCEL", command, first["version"])
    parent, _ = await store.finish_control(run_id, command, revoked_generation=1)
    assert parent["status"] == "CANCELLED"
    body = CreateRunRequest(requestId=uuid4(), caseId=first["case_id"], question="现在再查一次退款")
    child, new = await store.create(
        employee(),
        body,
        {},
        "trace",
        predecessor_run_id=run_id,
        expected_parent_version=parent["version"],
    )
    same, new_again = await store.create(
        employee(),
        body,
        {},
        "again",
        predecessor_run_id=run_id,
        expected_parent_version=parent["version"],
        model_configured=False,
    )
    assert new and not new_again and same["run_id"] == child["run_id"] != run_id
    assert (await owned_by_request(store, body.requestId, employee()))[
        "predecessor_run_id"
    ] == run_id
    assert (await store.control_history(run_id))[-1]["result_run_id"] == child["run_id"]
    # 已有重新调查的编号只能配原操作版本，页面重试不能换成另一版本。
    with pytest.raises(StoreError) as wrong_version:
        await store.create(
            employee(),
            body,
            {},
            "retry",
            predecessor_run_id=run_id,
            expected_parent_version=parent["version"] + 1,
        )
    assert wrong_version.value.code == "IDEMPOTENCY_CONFLICT"

    # 如果误把取消命令号用于重新调查，关联回执会冲突，刚插入的任务与首授回执必须一起回滚。
    with pytest.raises(StoreError) as used_number:
        await store.create(
            employee(),
            body.model_copy(update={"requestId": command}),
            {},
            "conflict",
            predecessor_run_id=run_id,
            expected_parent_version=parent["version"],
        )
    assert used_number.value.code == "IDEMPOTENCY_CONFLICT"
    with store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM run").fetchone()["n"] == 2
        assert db.execute("SELECT count(*) AS n FROM command_receipt").fetchone()["n"] == 2
