"""LangGraph 自己保存节点进度，数据库任务行决定哪个 Worker 有资格写本次进度。"""

import asyncio
import base64
from contextlib import asynccontextmanager

import psycopg
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.encrypted import EncryptedSerializer
from psycopg.rows import dict_row

from app.errors import AppError
from app.persistence.store import database_io


class RunCheckpoints(AsyncPostgresSaver):
    """每次保存图进度都在同一事务内核对任务和执行代次，避免已失去执行权的进程覆盖本次进度。"""

    def __init__(self, connection, key, run):
        """参数: 本任务专用连接、32字节加密密钥、已领取任务。返回: 无。"""
        super().__init__(connection, serde=EncryptedSerializer.from_pycryptodome_aes(key=key))
        self.connection = connection
        self.run = run
        self.write_lock = asyncio.Lock()

    @asynccontextmanager
    async def owned_transaction(self, config):
        """参数: 图执行配置。返回: 写进度的短事务，校验线程编号和租约，只持锁到本次落库。"""
        # 1. 每个案件核查任务各有一份图进度，thread_id 必须等于 run_id，防止把进度存进另一笔调查。
        if config["configurable"]["thread_id"] != str(self.run["run_id"]):
            raise AppError("CHECKPOINT_SCOPE_MISMATCH", "图进度与当前任务不匹配", 409)
        async with self.write_lock, self.connection.transaction():
            # 2. 锁住任务行，核对进程编号和领取时的代次。调查期间要有有效租约；发布成功后，
            #    同一次执行的图还可以保存收尾进度。取消或换人接手后，原领取者不能再写检查点。
            cursor = await self.connection.execute(
                """SELECT 1 FROM run WHERE run_id=%s AND worker_id=%s AND execution_epoch=%s
                   AND ((status='RUNNING' AND lease_expires_at>clock_timestamp())
                        OR status='SUCCEEDED') FOR SHARE""",
                (self.run["run_id"], self.run["worker_id"], self.run["execution_epoch"]),
            )
            if await cursor.fetchone() is None:
                raise AppError("LEASE_LOST", "这一次执行已失去保存调查进度的资格", 409)
            # yield 让下面 aput 或 aput_writes 的 async with 块开始写进度。
            # 块执行期间仍持有锁；退出后上面的事务正常提交，发生异常则回滚并释放锁。
            yield

    async def aput(self, config, checkpoint, metadata, new_versions):
        """参数: 图配置、节点快照、框架元数据和新通道版本。返回: 已保存的快照位置。"""
        async with self.owned_transaction(config):
            return await super().aput(config, checkpoint, metadata, new_versions)

    async def aput_writes(self, config, writes, task_id, task_path=""):
        """参数: 图配置、待合并写入、节点任务号和路径。返回: 无，数据已随当前代次提交。"""
        async with self.owned_transaction(config):
            await super().aput_writes(config, writes, task_id, task_path)


@asynccontextmanager
async def for_run(runtime, run):
    """参数: 进程资源和已领取任务。返回: 本笔任务的保存器；单元测试可显式注入内存保存器。"""
    if not hasattr(runtime, "checkpoint_key"):
        yield getattr(runtime, "checkpointer", None)
        return
    # 每次核查独立打开连接，使用项目密钥加密保存图中的问题和证据，供中断后接着执行。
    key = base64.b64decode(runtime.checkpoint_key.get_secret_value(), validate=True)
    async with await psycopg.AsyncConnection.connect(
        runtime.store.dsn,
        autocommit=True,
        row_factory=dict_row,
        prepare_threshold=0,
        options=f"-c search_path=pg_catalog,{runtime.store.schema} -c statement_timeout=15000",
    ) as connection:
        # Worker 的 async with for_run(...) as saver 会拿到这个保存器。
        # Worker 离开代码块时回到这里，外层连接上下文负责关闭本次连接。
        yield RunCheckpoints(connection, key, run)


@database_io
def checkpoint_readiness(store):
    """启动时检查当前库能否保存和恢复图进度，返回已核对的表名和迁移版本。"""
    with store.connect() as db:
        # 1. 先核对表结构。字段负责装下进度，联合主键负责按任务和版本找回正确的进度。
        columns_ok = _checkpoint_columns_match(db, store.schema)
        keys_ok = _checkpoint_primary_keys_match(db, store.schema)
        if not columns_ok or not keys_ok:
            raise AppError(
                "CHECKPOINT_NOT_READY",
                "请执行 sql/day01/checkpoints.sql 并核对图存档结构",
                503,
            )

        # 2. 再核对迁移记录。中间少执行一版，即使最后一个版本号正确，也无法确认结构兼容。
        versions = [
            row["v"] for row in db.execute("SELECT v FROM checkpoint_migrations ORDER BY v")
        ]
        if versions != list(range(len(AsyncPostgresSaver.MIGRATIONS))):
            raise AppError("CHECKPOINT_NOT_READY", "图存档版本与锁定的 LangGraph 依赖不一致", 503)

        return {"checkpointTables": sorted(CHECKPOINT_COLUMNS), "checkpointVersion": versions[-1]}


def _checkpoint_columns_match(db, schema):
    """逐列核对 LangGraph 需要的字段和类型，允许数据库有额外字段。"""
    rows = db.execute(
        """SELECT table_name,column_name,data_type,is_nullable FROM information_schema.columns
           WHERE table_schema=%s AND table_name=ANY(%s)""",
        (schema, list(CHECKPOINT_COLUMNS)),
    ).fetchall()
    actual = {(row["table_name"], row["column_name"]): row for row in rows}
    for table, required_columns in CHECKPOINT_COLUMNS.items():
        for column, expected_type in required_columns.items():
            found = actual.get((table, column))
            if found is None or found["data_type"] != expected_type:
                return False
            # LangGraph 用 NULL 表示这个通道在该版本没有值，blob 设成必填会导致中途写入失败。
            if (table, column) == ("checkpoint_blobs", "blob") and found["is_nullable"] != "YES":
                return False
    return True


def _checkpoint_primary_keys_match(db, schema):
    """从数据库读取每张表的主键，连同联合主键的列顺序一起核对。"""
    keys = db.execute(
        """SELECT c.relname, array_agg(a.attname::text ORDER BY k.pos) AS cols
           FROM pg_constraint con JOIN pg_class c ON c.oid=con.conrelid
           JOIN pg_namespace n ON c.relnamespace=n.oid
           CROSS JOIN LATERAL unnest(con.conkey) WITH ORDINALITY k(num,pos)
           JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum=k.num
           WHERE n.nspname=%s AND con.contype='p' AND c.relname=ANY(%s)
           GROUP BY c.relname""",
        (schema, list(CHECKPOINT_PRIMARY_KEYS)),
    ).fetchall()
    return {row["relname"]: row["cols"] for row in keys} == CHECKPOINT_PRIMARY_KEYS


# 图框架需要的 PostgreSQL 表结构。逐列检查时使用这两份对照表。
CHECKPOINT_COLUMNS = {
    "checkpoints": {
        "thread_id": "text",
        "checkpoint_ns": "text",
        "checkpoint_id": "text",
        "parent_checkpoint_id": "text",
        "type": "text",
        "checkpoint": "jsonb",
        "metadata": "jsonb",
    },
    "checkpoint_migrations": {"v": "integer"},
    "checkpoint_writes": {
        "thread_id": "text",
        "checkpoint_id": "text",
        "checkpoint_ns": "text",
        "task_id": "text",
        "idx": "integer",
        "channel": "text",
        "type": "text",
        "blob": "bytea",
        "task_path": "text",
    },
    "checkpoint_blobs": {
        "thread_id": "text",
        "checkpoint_ns": "text",
        "channel": "text",
        "version": "text",
        "type": "text",
        "blob": "bytea",
    },
}
CHECKPOINT_PRIMARY_KEYS = {
    "checkpoints": ["thread_id", "checkpoint_ns", "checkpoint_id"],
    "checkpoint_writes": ["thread_id", "checkpoint_ns", "checkpoint_id", "task_id", "idx"],
    "checkpoint_blobs": ["thread_id", "checkpoint_ns", "channel", "version"],
    "checkpoint_migrations": ["v"],
}
