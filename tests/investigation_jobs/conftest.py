"""PostgreSQL异步测试使用Windows兼容的Selector事件循环。"""
import asyncio
import sys

if sys.platform == "win32":
    # psycopg要求可等待socket的Selector；只影响本测试进程，不修改系统配置。
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from tests.investigation_jobs.test_job_store import store  # noqa: E402,F401
