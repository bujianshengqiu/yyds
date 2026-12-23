"""后台异步调查Worker：领取持久任务，继续同一调查图，核对依据后提交结果。"""

import asyncio
import logging
import signal
import sys
from contextlib import suppress
from datetime import datetime
from uuid import uuid4

import psycopg
from cryptography.exceptions import InvalidTag

from app.clients.java_http import post_java
from app.errors import AppError
from app.graphs.case_investigation import execute_investigation
from app.graphs.multi_agent.graph import run_multi_agent_investigation
from app.investigation_resources import investigation_resources
from app.jobs.service import cleanup_authorization, require_jobs
from app.jobs.store import fingerprint
from app.knowledge.investigation_search import validate_knowledge_report
from app.materials.investigation import recheck_materials
from app.services.case_investigation import build_response
from app.services.case_investigation_report import validate_report
from app.tools.case_investigation import PROFILE

logger = logging.getLogger("ai16.investigation.worker")


async def run_once(resources: dict, owner: str) -> bool:
    """参数: 本进程连接资源和Worker实例号。返回: 本轮是否处理过取消、恢复或执行任务。"""
    store = require_jobs(resources)
    worked = False
    # 1、先回收已取消任务的Java授权。取消已经在本地生效，网络失败不能把任务改回运行中。
    cancelled = await store.pending_cancellation()
    if cancelled:
        worked = True
        try:
            await cleanup_authorization(cancelled, resources)
        except AppError as error:
            logger.warning(
                "任务 runId=%s phase=cancel_cleanup code=%s",
                cancelled["run_id"],
                error.code,
            )
    # 2、只检查RUNNING且租约到期的任务。SQL同时检查外发账本，不明调用不会自动重新排队。
    recovered = await store.recover_one(resources["runtimeHash"])
    if recovered:
        worked = True
        logger.info(
            "任务 runId=%s phase=recover code=%s",
            recovered["run_id"],
            recovered["error_code"] or recovered["status"],
        )
    # 3、只领取QUEUED，并取得新的owner/epoch。具体查询条件在JobStore.claim中直接可见。
    row = await store.claim(owner)
    if row is None:
        return worked
    logger.info("任务 runId=%s phase=claim code=RUNNING", row["run_id"])
    # 4、领取之后才执行同一条调查主线；租约丢失时不能覆盖取消、恢复或其他Worker的新状态。
    await run_claimed(row, resources)
    return True


async def run_claimed(row: dict, resources: dict) -> None:
    """参数: 本次领取的任务快照和资源。返回: 无；并行维持租约，停止原因按实际事实保存。"""
    store = resources["jobs"]
    work = asyncio.create_task(investigate_claimed(row, resources))
    heartbeat = asyncio.create_task(keep_lease(row, store))
    try:
        # 等待的是“调查结束”或“心跳无法证明执行权”，不是等两个任务都结束。
        done, _ = await asyncio.wait({work, heartbeat}, return_when=asyncio.FIRST_COMPLETED)
        if heartbeat in done:
            # 心跳失败应立刻取消本地等待。供应商可能仍在处理，账本保留DISPATCHED供恢复判定。
            await heartbeat
        await work
    except AppError as error:
        if error.code in {"LEASE_LOST", "LEASE_UNCERTAIN"}:
            # 不能确认本Worker仍有执行权，就不改终态；租约到期后由恢复流程统一裁决。
            logger.warning("任务 runId=%s phase=lease code=%s", row["run_id"], error.code)
        else:
            await stop_failed_run(row, store, error)
    except asyncio.CancelledError:
        # 进程停机不等于业务取消。保留RUNNING和调用账本，后续按检查点/外发状态安全恢复。
        logger.info("任务 runId=%s phase=shutdown code=INTERRUPTED", row["run_id"])
        raise
    except psycopg.Error:
        # 数据库不可达时无法可靠写终态，保留租约记录，避免把未落库结果当成成功。
        logger.warning("任务 runId=%s phase=database code=DATABASE_UNAVAILABLE", row["run_id"])
    except TimeoutError:
        await stop_failed_run(
            row,
            store,
            AppError("ACTIVE_BUDGET_EXCEEDED", "原调查累计执行时间已达到上限", 409),
        )
    except Exception:
        # 不打印异常全文：供应商或数据库异常可能包含请求、凭据或材料内容。
        await stop_failed_run(
            row,
            store,
            AppError("WORKER_FAILED", "本次调查执行失败，请检查服务日志", 500),
        )
    finally:
        # 两个协程都属于本次领取，离开时一并结束；不会影响API、知识Worker或别的进程。
        for task in (work, heartbeat):
            if not task.done():
                task.cancel()
        for task in (work, heartbeat):
            with suppress(asyncio.CancelledError, Exception):
                await task


async def investigate_claimed(row: dict, resources: dict) -> None:
    """参数: 已取得租约的任务和共享连接。返回: 无；沿七步主线产出并保存一份可信报告。"""
    # 1、解密本任务输入和检查点，核对身份、运行版本与剩余预算；这里不会读取员工JWT。
    request, runtime, seconds = restore_runtime(row, resources)
    async with asyncio.timeout(seconds):
        # 2、排队或停机期间可能撤权、变更案件或发布新资料；进入模型前重新向Java核验。
        await validate_delegated_basis(runtime)
        # 3、按配置路由引擎：multi走Supervisor主图，single沿用单引擎LangGraph。
        # 两个引擎的Service第5-7步校验与发布完全共享，state键口径已对齐。
        if runtime["settings"].investigation_engine_mode == "multi":
            state = await run_multi_agent_investigation(request["question"], runtime)
        else:
            state = await execute_investigation(request["question"], runtime)
        # 4、模型只提出候选。业务关键结论、业务引用与知识引文仍由已有程序逐项校验。
        report = validate_report(state)
        knowledge = validate_knowledge_report(state, runtime)
        # 5、等待模型期间可能再次发生变化；发布前复核业务、知识和预选材料全部固定依据。
        checked_at = await validate_delegated_basis(runtime, state)
        # 6、复用同一个页面报告结构，仍分开业务事实、知识解释及材料识读，不提升材料为财务事实。
        result = build_response(runtime, state, report, checked_at, knowledge)
        # 7、最后短事务校验owner、epoch、租约和授权期限。取消先提交时，这里就无法发布。
        await resources["jobs"].finish(row, result)
    logger.info("任务 runId=%s phase=finish code=SUCCEEDED", row["run_id"])


def restore_runtime(row: dict, resources: dict) -> tuple[dict, dict, float]:
    """参数: 本次领取的任务和当前进程资源。返回: 无JWT输入、固定运行资源及剩余执行秒数。"""
    if row["runtime_hash"] != resources["runtimeHash"]:
        raise AppError("RUNTIME_CHANGED", "代码或模型配置已经变化，请重新调查", 409)
    remaining = row["max_active_ms"] - row["active_ms"]
    if remaining <= 0:
        raise AppError("ACTIVE_BUDGET_EXCEEDED", "原调查累计执行时间已达到上限", 409)
    store, run_id = resources["jobs"], str(row["run_id"])
    try:
        request = store.open(row["input_ciphertext"], f"{run_id}:input")
        frozen = store.open(row["runtime_ciphertext"], f"{run_id}:runtime")
        saved = store.open(row["checkpoint_ciphertext"], f"{run_id}:checkpoint")
        identity = {
            key: str(row[column])
            for key, column in (
                ("tenantId", "tenant_id"),
                ("companyId", "company_id"),
                ("actorId", "actor_id"),
            )
        }
        if (
            not isinstance(request, dict)
            or not isinstance(frozen, dict)
            or fingerprint(request) != row["request_hash"]
            or frozen["runId"] != run_id
            or frozen["identity"] != identity
            or frozen["caseId"] != str(row["case_id"])
            or request["caseId"] != frozen["caseId"]
            or any(key in frozen for key in ("authorization", "apiKey", "token"))
        ):
            raise ValueError("持久任务范围不一致")
        if saved is not None and (
            not isinstance(saved, dict)
            # 检查点白名单同时覆盖两个引擎的节点边界：单引擎五个节点 +
            # 多Agent的supervise_plan/dispatch/supervise_review（publish共用）。
            or saved.get("nextNode")
            not in {
                "load_case",
                "decide",
                "execute_tools",
                "collect_report",
                "supervise_plan",
                "dispatch",
                "supervise_review",
                "publish",
            }
            or saved.get("basisHash") != frozen["basisHash"]
        ):
            raise ValueError("节点进度与原依据不一致")
    except (InvalidTag, KeyError, TypeError, ValueError) as error:
        raise AppError("CHECKPOINT_INVALID", "原任务数据或检查点无法安全恢复", 409) from error
    # 运行连接只取当前进程资源；解密内容仅能补充创建任务时白名单保存的业务字段。
    runtime = {
        **resources,
        **frozen,
        "jobStore": store,
        "jobRow": row,
        "resumeState": saved,
    }
    return request, runtime, remaining / 1000


async def validate_delegated_basis(runtime: dict, state: dict | None = None) -> str:
    """参数: 无JWT的授权资源及可选完成状态。返回: Java最后确认同案依据与权限的带时区时间。"""
    basis = runtime["basisHash"]
    knowledge_hash = runtime.get("knowledgeScopeHash")
    if state and (
        state.get("basisHash") != basis
        or (
            runtime["includeKnowledge"]
            and state.get("knowledgeScope", {}).get("knowledgeScopeHash") != knowledge_hash
        )
    ):
        raise AppError("BASIS_CHANGED", "恢复后取得的依据与原任务不一致", 409)
    # 材料授权独立于主授权。即使模型本轮未选择材料工具，也不能忽略已排队的材料范围变化。
    if runtime.get("materialGrant"):
        await recheck_materials({"materialGrant": runtime["materialGrant"]}, runtime)
    settings = runtime["settings"]
    body = {
        "runId": runtime["runId"],
        "grantId": runtime["grant"]["grantId"],
        "expectedBasisHash": basis,
    }
    if runtime["includeKnowledge"]:
        body["expectedKnowledgeScopeHash"] = knowledge_hash
    # 服务凭据只确认调用方是AI；Java仍按grant绑定的原session向IAM检查本人现在是否有权。
    reply = await post_java(
        runtime["http"],
        settings.business_base_url.rstrip("/") + "/internal/business/agent-runs/validate-basis",
        body,
        {
            "X-Service-Token": settings.ai_service_token.get_secret_value(),
            "X-Trace-Id": runtime["traceId"],
        },
        service="BUSINESS",
    )
    if (
        reply.get("basisHash") != basis
        or reply.get("projectionVersion") != PROFILE
        or (runtime["includeKnowledge"] and reply.get("knowledgeScopeHash") != knowledge_hash)
    ):
        raise AppError("BASIS_CHANGED", "业务或知识依据变化，不能发布原调查", 409)
    try:
        checked = datetime.fromisoformat(reply["validatedAt"].replace("Z", "+00:00"))
        if checked.tzinfo is None:
            raise ValueError("缺少时区")
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise AppError("FACT_RECEIPT_INVALID", "最后依据校验没有返回可信时间", 502) from error
    return reply["validatedAt"]


async def keep_lease(row: dict, store) -> None:
    """参数: 本次领取快照和数据库。返回: 正常运行不返回；失去执行权或数据库不可达立即停止。"""
    while True:
        # 心跳频率小于租约；它续的是本次执行权，不是数据库连接，也不是Java单案授权。
        await asyncio.sleep(max(1, store.lease_seconds / 3))
        try:
            current = await store.heartbeat(row)
        except psycopg.Error as error:
            raise AppError("LEASE_UNCERTAIN", "暂时无法确认任务执行权", 503) from error
        if not current:
            raise AppError("LEASE_LOST", "本次执行权已取消、过期或被其他Worker接替", 409)


async def stop_failed_run(row: dict, store, error: AppError) -> None:
    """参数: 本次领取、数据库和安全业务错误。返回: 无；准确分类停止原因，外发不明由账本优先裁决。"""
    status = "FAILED"
    if error.code in {
        "GRANT_EXPIRED",
        "GRANT_REVOKED",
        "AGENT_AUTHORIZATION_EXPIRED",
        "AUTH_REQUIRED",
        "PERMISSION_DENIED",
        "COMPANY_ACCESS_DENIED",
        "ACCESS_DENIED",
        "LOGIN_REQUIRED",
    }:
        status = "WAITING_AUTH"
    elif error.code in {
        "BASIS_CHANGED",
        "KNOWLEDGE_SCOPE_CHANGED",
        "MATERIAL_BASIS_CHANGED",
        "CASE_VERSION_CONFLICT",
    }:
        status = "STALE"
    elif error.code == "CALL_OUTCOME_UNKNOWN":
        status = "UNKNOWN"
    # store.stop在同一短事务再次核对epoch；若有DISPATCHED/UNKNOWN，覆盖为UNKNOWN而非误导重试。
    try:
        await store.stop(row, status, error.code)
        logger.warning("任务 runId=%s phase=stop code=%s", row["run_id"], error.code)
    except AppError as changed:
        if changed.code != "LEASE_LOST":
            raise
        logger.warning("任务 runId=%s phase=stop code=LEASE_LOST", row["run_id"])


async def main() -> None:
    """参数: 无，从当前项目.env读取配置。返回: 收到停止信号后关闭本进程资源，不操作其他服务。"""
    stop = asyncio.Event()
    owner = str(uuid4())
    loop = asyncio.get_running_loop()

    def request_stop(signum, frame):
        """参数: 操作系统信号与当时栈帧。返回: 无；只通知本Worker退出。"""
        loop.call_soon_threadsafe(stop.set)

    previous = {}
    for signum in (signal.SIGINT, signal.SIGTERM):
        previous[signum] = signal.signal(signum, request_stop)
    try:
        async with investigation_resources() as resources:
            require_jobs(resources)
            while not stop.is_set():
                work = asyncio.create_task(run_once(resources, owner))
                stopping = asyncio.create_task(stop.wait())
                try:
                    done, _ = await asyncio.wait(
                        {work, stopping}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if stopping in done:
                        break
                    worked = await work
                except psycopg.Error:
                    logger.warning("任务 runId=- phase=poll code=DATABASE_UNAVAILABLE")
                    worked = False
                finally:
                    for task in (work, stopping):
                        if not task.done():
                            task.cancel()
                    for task in (work, stopping):
                        with suppress(asyncio.CancelledError, Exception):
                            await task
                if not worked:
                    # 空闲等待可被停止信号立即唤醒，不持续空转占用数据库。
                    with suppress(TimeoutError):
                        await asyncio.wait_for(
                            stop.wait(),
                            resources["settings"].investigation_poll_seconds,
                        )
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    # Windows默认的Proactor不能供psycopg等待数据库socket；只为本进程选择兼容事件循环。
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(main(), loop_factory=factory)
