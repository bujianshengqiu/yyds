"""在专用测试数据库验证真实SQL并发与失权边界，不使用调试案件。"""

import asyncio
import base64
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio

from app.errors import AppError
from app.jobs.store import JobStore, fingerprint

pytestmark = pytest.mark.integration
IDENTITY = {"tenantId": "1", "companyId": "4", "actorId": "5"}


@pytest_asyncio.fixture
async def store():
    """参数: 无。返回: 专用测试库；测试结束只清理本测试的唯一租户数据。"""
    dsn = os.environ.get("QH_JOB_TEST_DSN")
    if not dsn:
        pytest.skip("需要专用QH_JOB_TEST_DSN")
    async with await psycopg.AsyncConnection.connect(dsn) as db:
        name = (await (await db.execute("SELECT current_database()")).fetchone())[0]
        assert name.endswith("_test"), "只能使用专用测试数据库"
        await db.execute(
            (Path(__file__).parents[2] / "sql/investigation_jobs/investigation_jobs.sql").read_text(
                encoding="utf-8"
            )
        )
    result = JobStore(dsn, base64.b64encode(b"x" * 32).decode(), 10)
    result.test_identity = {**IDENTITY, "tenantId": str(10**12 + uuid4().int % 10**12)}
    yield result
    async with await psycopg.AsyncConnection.connect(dsn) as db:
        await db.execute(
            """DELETE FROM ai16_investigation.external_call WHERE run_id IN
            (SELECT run_id FROM ai16_investigation.job WHERE tenant_id=%s)""",
            (result.test_identity["tenantId"],),
        )
        await db.execute(
            "DELETE FROM ai16_investigation.job WHERE tenant_id=%s",
            (result.test_identity["tenantId"],),
        )


async def new_job(store, *, request_id=None):
    """参数: 测试库和可选同一请求号。返回: 仅测试使用的授权中任务。"""
    request = {
        "requestId": request_id or str(uuid4()),
        "caseId": "700",
        "question": "退款是否完成",
        "includeKnowledge": False,
        "materialIds": [],
    }
    return await store.register(store.test_identity, request, str(uuid4()), "runtime-v1", 240000)


async def queued(store):
    """参数: 测试库。返回: 已排队任务，用于验证领取和恢复。"""
    row = await new_job(store)
    return await store.queue(
        row, {"grant": {"grantId": "test"}}, None, datetime.now(UTC) + timedelta(minutes=5)
    )


async def expire(store, row, *, authorization=False):
    """参数: 测试库、本测试任务和是否过期授权。返回: 无；仅制造专用库故障。"""
    async with await psycopg.AsyncConnection.connect(store.dsn) as db:
        if authorization:
            await db.execute(
                "UPDATE ai16_investigation.job SET grant_expires_at=%s WHERE run_id=%s",
                (datetime.now(UTC)-timedelta(seconds=1),row["run_id"]),
            )
        await db.execute(
            """UPDATE ai16_investigation.job SET heartbeat_at=now()-interval '2 seconds',
            lease_until=now()-interval '1 second' WHERE run_id=%s""",
            (row["run_id"],),
        )


async def test_register_is_idempotent_and_scoped(store):
    """参数: 测试库。返回: 无；重复请求与跨本人访问都由真实SQL约束。"""
    request_id = str(uuid4())
    rows = await asyncio.gather(*[new_job(store, request_id=request_id) for _ in range(8)])
    assert len({row["run_id"] for row in rows}) == 1
    with pytest.raises(AppError, match="本人"):
        await store.find({**store.test_identity, "actorId": "999"}, run_id=str(rows[0]["run_id"]))
    payload = store.open(rows[0]["input_ciphertext"], f"{rows[0]['run_id']}:input")
    payload["question"] = "换成另一个问题"
    with pytest.raises(AppError) as error:
        await store.register(store.test_identity, payload, str(uuid4()), "runtime-v1", 240000)
    assert error.value.code == "REQUEST_CONFLICT"


async def test_only_one_worker_claims_and_heartbeat_preserves_version(store):
    """参数: 测试库。返回: 无；两个Worker不会同时拿到同一任务，心跳不是用户控制版本。"""
    row = await queued(store)
    claims = await asyncio.gather(store.claim("worker-a"), store.claim("worker-b"))
    claim = next(value for value in claims if value)
    assert sum(value is not None for value in claims) == 1
    assert claim["execution_epoch"] == 1 and await store.heartbeat(claim)
    current = await store.find(store.test_identity, run_id=str(row["run_id"]))
    assert current["version"] == claim["version"]


async def test_cancel_fences_late_response_and_publish(store):
    """参数: 测试库。返回: 无；取消与真实外发竞争时，迟到响应不能重新发布报告。"""
    await queued(store)
    claim = await store.claim("worker")
    await store.before_call(claim, "chat:1", "CHAT", fingerprint({"question": "x"}))
    cancelled = await store.cancel(claim, claim["version"])
    assert cancelled["execution_epoch"] == claim["execution_epoch"] + 1
    for operation in (
        store.confirm_call(claim, "chat:1", {"answer": "late"}),
        store.finish(claim, {"answer": "late"}),
    ):
        with pytest.raises(AppError) as error:
            await operation
        assert error.value.code == "LEASE_LOST"
    assert (await store.cancel(cancelled, 1))["status"] == "CANCELLED"


async def test_confirmed_reply_replays_after_recovery(store):
    """参数: 测试库。返回: 无；明确回执先保存，节点来不及保存也不会重复付费。"""
    await queued(store)
    claim = await store.claim("worker")
    input_hash = fingerprint({"messages": ["x"]})
    assert await store.before_call(claim, "chat:1", "CHAT", input_hash) is None
    await store.confirm_call(claim, "chat:1", {"answer": "confirmed"})
    await expire(store, claim)
    recovered = await store.recover_one("runtime-v1")
    assert recovered["status"] == "QUEUED"
    new = await store.claim("replacement")
    assert new["execution_epoch"] > claim["execution_epoch"]
    assert await store.before_call(new, "chat:1", "CHAT", input_hash) == {"answer": "confirmed"}
    with pytest.raises(AppError) as error:
        await store.before_call(new, "chat:1", "CHAT", fingerprint("changed"))
    assert error.value.code == "RUNTIME_CHANGED"


@pytest.mark.parametrize("kind", ["CHAT", "VISION", "EMBEDDING"])
async def test_unconfirmed_external_call_never_auto_repeats(store, kind):
    """参数: 测试库与三种付费请求。返回: 无；授权到期同时发生时仍优先UNKNOWN。"""
    await queued(store)
    claim = await store.claim("worker")
    await store.before_call(claim, "call:1", kind, fingerprint("input"))
    await expire(store, claim, authorization=True)
    row = await store.recover_one("runtime-v1")
    assert row["status"] == "UNKNOWN" and row["error_code"] == "CALL_OUTCOME_UNKNOWN"
    assert await store.claim("replacement") is None


@pytest.mark.parametrize(
    "mode,status", [("expired", "WAITING_AUTH"), ("changed", "FAILED"), ("budget", "FAILED")]
)
async def test_recovery_respects_grant_runtime_and_budget(store, mode, status):
    """参数: 测试库和故障类型。返回: 无；恢复不会自动续权、换模型或重置累计预算。"""
    await queued(store)
    claim = await store.claim("worker")
    if mode == "budget":
        async with await psycopg.AsyncConnection.connect(store.dsn) as db:
            await db.execute(
                "UPDATE ai16_investigation.job SET active_ms=max_active_ms WHERE run_id=%s",
                (claim["run_id"],),
            )
    await expire(store, claim, authorization=mode == "expired")
    row = await store.recover_one("runtime-v2" if mode == "changed" else "runtime-v1")
    assert row["status"] == status and row["active_ms"] > 0


async def test_renewal_keeps_command_and_original_version(store):
    """参数: 测试库。返回: 无；续权回执丢失时幂等，取消后绝不能续权复活。"""
    await queued(store)
    claim = await store.claim("worker")
    await expire(store, claim, authorization=True)
    waiting = await store.recover_one("runtime-v1")
    command = str(uuid4())
    started = await store.begin_renewal(waiting, command, waiting["version"])
    replay = await store.begin_renewal(started, command, waiting["version"])
    assert replay["version"] == started["version"]
    with pytest.raises(AppError):
        await store.begin_renewal(started, str(uuid4()), started["version"])
    cancelled = await store.cancel(started, started["version"])
    with pytest.raises(AppError):
        await store.queue(
            started, {}, None, datetime.now(UTC) + timedelta(minutes=5), renewal_id=command
        )
    assert cancelled["status"] == "CANCELLED"


async def test_encrypted_checkpoint_not_interchangeable(store):
    """参数: 测试库。返回: 无；持久化只保存密文，并且不能跨字段或任务替换。"""
    from cryptography.exceptions import InvalidTag

    await queued(store)
    claim = await store.claim("worker")
    state = {"nextNode": "decide", "evidence": [{"value": "私有事实"}]}
    await store.checkpoint(claim, state)
    row = await store.find(store.test_identity, run_id=str(claim["run_id"]))
    assert "私有事实".encode() not in row["checkpoint_ciphertext"]
    assert store.open(row["checkpoint_ciphertext"], f"{row['run_id']}:checkpoint") == state
    with pytest.raises(InvalidTag):
        store.open(row["checkpoint_ciphertext"], f"{row['run_id']}:result")
