"""调试故障启动器：仅对指定独立联调任务中断一次进程，正式Worker没有故障开关。"""

import argparse
import asyncio
import os
import sys
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row

from app.investigation_resources import investigation_resources
from app.jobs.service import require_jobs
from app.jobs.store import JobStore
from app.jobs.worker import run_claimed


async def simulate_fault(run_id: str, mode: str) -> None:
    """参数: 已排队的独立联调任务及中断位置。返回: 故障未触发时正常退出，否则进程以73退出。

    after-dispatch仅模拟“已经登记外发，但无确定回执”的保守判断窗口，不真实请求模型。
    after-confirmation会真实调用一次模型，明确响应先保存，随后在图进度保存前中断。
    """
    original_before = JobStore.before_call
    original_confirm = JobStore.confirm_call

    async def before_call(store, row, key, kind, input_hash):
        """参数: 原调用登记输入。返回: 已确认回放；仅指定任务的新CHAT登记后模拟强制停机。"""
        response = await original_before(store, row, key, kind, input_hash)
        if (
            mode == "after-dispatch"
            and str(row["run_id"]) == run_id
            and kind == "CHAT"
            and response is None
        ):
            print(
                f"runId={run_id} 已保存DISPATCHED，尚未实际请求模型；联调保守UNKNOWN。", flush=True
            )
            os._exit(73)
        return response

    async def confirm_call(store, row, key, response):
        """参数: 已收到的真实模型响应。返回: 无；明确回执提交后、图节点推进前中断指定任务。"""
        await original_confirm(store, row, key, response)
        if (
            mode == "after-confirmation"
            and str(row["run_id"]) == run_id
            and key.startswith("chat:")
        ):
            print(
                f"runId={run_id} CHAT响应已CONFIRMED，图节点尚未推进；恢复应回放本轮。", flush=True
            )
            os._exit(73)

    # 只替换当前测试进程中的两次调用边界；退出后正常app.jobs.worker不会保留这些行为。
    with (
        patch.object(JobStore, "before_call", before_call),
        patch.object(JobStore, "confirm_call", confirm_call),
    ):
        async with investigation_resources() as resources:
            store = require_jobs(resources)
            async with await psycopg.AsyncConnection.connect(store.dsn, row_factory=dict_row) as db:
                # 必须显式指定独立任务，禁止从队列随意取另一人的任务进行故障联调。
                row = await (
                    await db.execute(
                        """UPDATE ai16_investigation.job SET status='RUNNING',lease_owner=%s,
                    lease_until=now()+make_interval(secs=>%s),heartbeat_at=now(),
                    execution_epoch=execution_epoch+1,version=version+1,updated_at=now()
                    WHERE run_id=%s AND status='QUEUED' RETURNING *""",
                        (str(uuid4()), store.lease_seconds, run_id),
                    )
                ).fetchone()
            if row is None:
                raise RuntimeError("指定任务必须是QUEUED；请停止正常案件Worker再新建独立联调任务")
            await run_claimed(row, resources)


def main() -> None:
    """参数: 命令行--run-id与--mode。返回: 无；仅启动一次指定任务，不执行全队列恢复。"""
    parser = argparse.ArgumentParser(description="指定任务的Worker故障联调；不要用于调试既有案件")
    parser.add_argument("--run-id", type=UUID, required=True)
    parser.add_argument("--mode", choices=("after-dispatch", "after-confirmation"), required=True)
    options = parser.parse_args()
    # 与正式Worker保持同一数据库IO方式，故障只发生在明确选择的账本边界。
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(simulate_fault(str(options.run_id), options.mode), loop_factory=factory)


if __name__ == "__main__":
    main()
