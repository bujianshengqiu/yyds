"""单独运行 python -m app.worker。API 只受理，Worker 从 PostgreSQL 领取并执行核查。"""

import argparse
import asyncio
import logging
import sys
from uuid import uuid4

from psycopg import Error as DatabaseError

from app.errors import AppError
from app.graphs.case_brief import investigate
from app.persistence.checkpoints import checkpoint_readiness, for_run
from app.persistence.store import interrupted_status, workflow_versions
from app.runtime import resources

logger = logging.getLogger("ai16.worker")


async def main(once=False, *, open_resources=resources):
    """参数: 是否只检查一轮队列及进程资源的打开方式。返回: 无，退出前释放连接。"""
    # 同一台机器可以启动多个 Worker；每次启动分配独立编号，供数据库核对是谁领走了任务。
    owner = f"worker-{uuid4()}"
    async with open_resources(for_worker=True) as runtime:
        # 开始接单前，检查任务、证据和图进度表。缺表时在这里报错，避免接单后才发现无法保存。
        await runtime.store.ready()
        await checkpoint_readiness(runtime.store)
        if getattr(runtime, "materials_enabled", False):
            from app.materials.store import readiness

            await readiness(runtime.store)
        from app.services.controls import reconcile_cancellation

        logger.info("Worker 已就绪，开始等待案件核查任务")
        while True:
            try:
                # 1. 找一笔执行租约已到期的任务。数据库查看调用记录：请求已发出却没有回执时，
                #    转人工确认；能安全继续的任务重新排队，授权已过期的任务等本人续权。
                recovered = await runtime.store.recover_one()
                # 2. 再查一笔尚未撤完授权的取消请求。即使客服已经关闭页面，后台也会向 Java 核对。
                pending = await runtime.store.pending_cancel()
                if pending:
                    try:
                        await reconcile_cancellation(runtime, pending, str(uuid4()))
                    except AppError as error:
                        logger.warning(
                            "取消授权清理待确认 runId=%s error=%s", pending["run_id"], error.code
                        )

                # 3. 只领取 QUEUED 任务。领取成功会得到执行代次，后续写进度、发报告都要核对它。
                run = await runtime.store.claim(owner)
                # 4. 领到任务便调查。没领到任务、也没有处理过到期任务时，稍等再查，避免空转。
                if run:
                    await run_one(runtime, run)
                elif not once and not recovered:
                    await asyncio.sleep(runtime.poll_seconds)
            except DatabaseError:
                # 临时断网不能证明上次事务成功或失败；重连后依赖已提交账本判断。
                if once:
                    raise
                logger.warning("PostgreSQL 暂不可用，稍后重新检查队列")
                await asyncio.sleep(runtime.poll_seconds)
            if once:
                return


async def run_one(runtime, run):
    """参数: 本进程资源和已领取任务。返回: 报告已发布或失败原因已登记；超时不会自动重发。"""
    logger.info("领取核查任务 runId=%s epoch=%s", run["run_id"], run["execution_epoch"])
    try:
        # 1. 核对受理时记录的模型、流程和提示词版本。配置变化后，如果沿用先前进度，
        #    同一份报告可能混用两种调查规则，所以在发送任何请求前停下。
        check_runtime_version(runtime, run)
        # 2. 运行案件核查图，同时向数据库续租。客服取消或任务被接手后，这次领取就失去写入资格。
        await run_graph_with_lease(runtime, run)
        logger.info("核查报告已发布 runId=%s", run["run_id"])
    except Exception as error:
        # 3. 调查抛出异常时，把原因交给停止流程；例如授权到期可等本人续权，回执不明要先核对。
        await record_interruption(runtime.store, run, error)


def check_runtime_version(runtime, run):
    """参数: 本进程配置、已领取的任务。返回: 无；配置不一致时阻止外发。"""
    # 三项都必须相同：模型负责生成答复，图决定调查顺序，提示词约束怎样依据证据作答。
    snapshot = runtime.model_snapshot
    if run["profile"] == "MATERIAL_EXTRACT_V1":
        snapshot = getattr(runtime, "vision_snapshot", None)
        if not getattr(runtime, "materials_enabled", False) or snapshot is None:
            raise AppError("MATERIALS_DISABLED", "本进程尚未启用材料视觉核对", 503)
    if run["model_config"] != snapshot or (
        run["graph_version"],
        run["prompt_version"],
    ) != workflow_versions(run["profile"]):
        raise AppError("RUNTIME_CHANGED", "创建任务后核查配置已变化", 409)


async def run_graph_with_lease(runtime, run):
    """参数: 当前进程资源和本次领取的任务。返回: 无；调查运行期间持续核对执行资格。"""
    # 1. 只在本次核查期间打开检查点。图通过 saver 保存进度，以便中断后恢复。
    async with for_run(runtime, run) as saver:
        # 2. 在同一个事件循环中安排两项工作。核查在等 Java 或模型回应时，心跳仍可以续租。
        # 授权范围在受理时已固定。知识模式要再查资料；两种调查共用本次租约、超时和取消保护。
        if run["profile"] == "MATERIAL_EXTRACT_V1":
            from app.materials.graph import investigate_material

            work = investigate_material(runtime, run, checkpointer=saver)
        elif run["profile"] == "CASE_KNOWLEDGE_V1":
            from app.knowledge.answer import investigate_knowledge

            if getattr(runtime, "knowledge_io", None) is None:
                raise AppError("KNOWLEDGE_DISABLED", "本进程尚未启用知识问答", 503)
            work = investigate_knowledge(runtime, run, checkpointer=saver)
        else:
            work = investigate(
                runtime.store, runtime.business, runtime.model, run, checkpointer=saver
            )
        investigation = asyncio.create_task(work)
        heartbeat = asyncio.create_task(renew_lease(runtime.store, run))
        try:
            # 3. 在剩余执行时间内等待任一项结束。心跳正常时会一直循环，若它先退出，要取出异常。
            # 接手一次中断的调查时，扣除先前已经使用的执行时间，防止重启就获得一整份新预算。
            remaining_seconds = (run["max_active_ms"] - run["active_ms"]) / 1000
            async with asyncio.timeout(max(0, remaining_seconds)):
                finished_tasks, _ = await asyncio.wait(
                    (investigation, heartbeat), return_when=asyncio.FIRST_COMPLETED
                )
                if investigation not in finished_tasks:
                    await heartbeat
                await investigation
        finally:
            # 4. 核查结束就停心跳；续租失败或超时就停核查。等两项都退出，再关闭检查点。
            investigation.cancel()
            heartbeat.cancel()
            await asyncio.gather(investigation, heartbeat, return_exceptions=True)


async def record_interruption(store, run, error):
    """参数: 数据库、当前执行任务、异常。返回: 无；按错误原因和实际外发账本记录停止状态。"""
    code = getattr(
        error, "code", "RUN_TIMEOUT" if isinstance(error, TimeoutError) else "INVESTIGATION_FAILED"
    )
    # 已失去租约时，这次执行无权改状态；数据库暂不可用时，也无法可靠登记结果。
    # 留给后续恢复流程按已提交的调用记录判断，避免覆盖取消结果或重复发模型请求。
    if code in {"LEASE_LOST", "DATABASE_UNAVAILABLE"}:
        return
    await store.stop_execution(run, interrupted_status(code, getattr(error, "status", None)), code)
    logger.warning("核查已停止 runId=%s errorCode=%s", run["run_id"], code)


async def renew_lease(store, run):
    """参数: 存储及所领任务。返回: 无；丧失本代执行资格时通知主协程停止。"""
    while True:
        # 在租约时长的三分之一处续一次，给数据库响应留出时间。连得上数据库也可能已经失权。
        await asyncio.sleep(store.lease_seconds / 3)
        # SQL 只给当前 Worker 持有、执行代次相同且未过期的 RUNNING 任务续租。
        if not await store.heartbeat(run):
            raise AppError("LEASE_LOST", "任务已不属于本 Worker", 409)


def run_cli(open_resources=resources):
    """参数: 进程资源的打开方式。返回: 无，从命令行启动 Worker，Ctrl+C 时退出。"""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description="案件核查 Worker")
    parser.add_argument("--once", action="store_true", help="只查看一次队列，处理至多一笔任务")
    try:
        factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
        asyncio.run(
            main(once=parser.parse_args().once, open_resources=open_resources), loop_factory=factory
        )
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    run_cli()
