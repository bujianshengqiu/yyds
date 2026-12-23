"""任务、节点进度与付费调用账本。每个方法直接展示短事务SQL，不在事务中等待模型。"""

import base64
import hashlib
import json
import os
from datetime import UTC, datetime

import psycopg
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.errors import AppError

TERMINAL = {"SUCCEEDED", "CANCELLED", "FAILED", "UNKNOWN", "STALE"}


def fingerprint(value):
    """参数: 非秘密业务输入。返回: 稳定摘要，用于幂等和外部调用输入核对。"""
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


class JobStore:
    """只负责后台调查任务表与任务检查点表；所有执行写入必须带领取时的owner和epoch。"""

    def __init__(self, dsn, key, lease_seconds=30):
        """参数: 连接串、Base64 AES密钥、租约秒数。返回: 无；构造不创建表。"""
        self.dsn = dsn
        raw = base64.b64decode(key, validate=True)
        if len(raw) != 32:
            raise ValueError("状态加密需要32字节密钥")
        self.cipher = AESGCM(raw)
        self.lease_seconds = lease_seconds

    def seal(self, value, context):
        """参数: JSON数据和任务字段标识。返回: 随机nonce加认证密文，禁止跨任务替换。"""
        nonce = os.urandom(12)
        data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        return nonce + self.cipher.encrypt(nonce, data, context.encode())

    def open(self, value, context):
        """参数: 密文和原任务字段标识。返回: 解密JSON；损坏或错密钥直接报错。"""
        if value is None:
            return None
        raw = bytes(value)
        return json.loads(self.cipher.decrypt(raw[:12], raw[12:], context.encode()))

    async def ready(self):
        """参数: 无。返回: 无；明确检查两张表，启动时不自动执行DDL。"""
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            await db.execute(
                "SELECT run_id,checkpoint_ciphertext FROM ai16_investigation.job LIMIT 0"
            )
            await db.execute(
                "SELECT call_key,response_ciphertext FROM ai16_investigation.external_call LIMIT 0"
            )

    async def register(self, identity, request, run_id, runtime_hash, budget_ms):
        """参数: 可信身份、无Token输入、确定运行号、运行版本和预算。返回: 同一次提交的任务。"""
        payload_hash = fingerprint(request)
        scope = tuple(identity[key] for key in ("tenantId", "companyId", "actorId"))
        encrypted = self.seal(request, f"{run_id}:input")
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            # 唯一键由数据库裁决；两个API同时收到同一编号，只有一条任务，不覆盖已有进度。
            await db.execute(
                """INSERT INTO ai16_investigation.job
                (run_id,tenant_id,company_id,actor_id,case_id,request_id,request_hash,
                 input_ciphertext,runtime_hash,max_active_ms,predecessor_run_id,status)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'AUTHORIZING')
                ON CONFLICT(tenant_id,company_id,actor_id,request_id) DO NOTHING""",
                (
                    run_id,
                    *scope,
                    request["caseId"],
                    request["requestId"],
                    payload_hash,
                    encrypted,
                    runtime_hash,
                    budget_ms,
                    request.get("predecessorRunId"),
                ),
            )
            row = await (
                await db.execute(
                    """SELECT * FROM ai16_investigation.job
                WHERE tenant_id=%s AND company_id=%s AND actor_id=%s AND request_id=%s""",
                    (*scope, request["requestId"]),
                )
            ).fetchone()
            if row["request_hash"] != payload_hash:
                raise AppError("REQUEST_CONFLICT", "同一请求编号对应了不同案件、问题或选项", 409)
            return row

    async def find(self, identity, *, run_id=None, request_id=None):
        """参数: 当前可信身份及运行号或请求号。返回: 本人本公司任务，其他范围一律不可见。"""
        scope = tuple(identity[key] for key in ("tenantId", "companyId", "actorId"))
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            row = await (
                await db.execute(
                    """SELECT * FROM ai16_investigation.job
                WHERE tenant_id=%s AND company_id=%s AND actor_id=%s
                AND ((%s::uuid IS NOT NULL AND run_id=%s) OR
                     (%s::uuid IS NOT NULL AND request_id=%s))""",
                    (*scope, run_id, run_id, request_id, request_id),
                )
            ).fetchone()
        if row is None:
            raise AppError("JOB_NOT_FOUND", "未找到本人在当前公司的调查任务", 404)
        return row

    async def list_owned(self, identity):
        """参数: 当前身份。返回: 本人本公司最近20笔任务，正文仍需单案当前查看核验。"""
        scope = tuple(identity[key] for key in ("tenantId", "companyId", "actorId"))
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            return await (
                await db.execute(
                    """SELECT * FROM ai16_investigation.job
                WHERE tenant_id=%s AND company_id=%s AND actor_id=%s
                ORDER BY created_at DESC LIMIT 20""",
                    scope,
                )
            ).fetchall()

    async def queue(self, row, runtime, state, expires_at, *, renewal_id=None):
        """参数: 受理/续权时的任务、无Token运行资料、节点状态和到期时间。返回: 排队后任务。"""
        run_id = str(row["run_id"])
        encrypted_runtime = self.seal(runtime, f"{run_id}:runtime")
        encrypted_state = self.seal(state, f"{run_id}:checkpoint") if state is not None else None
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            result = await (
                await db.execute(
                    """UPDATE ai16_investigation.job SET
                status='QUEUED',runtime_ciphertext=%s,checkpoint_ciphertext=%s,
                grant_expires_at=%s,phase=%s,error_code=NULL,version=version+1,updated_at=now(),
                renewal_completed=CASE WHEN renewal_id IS NULL THEN false ELSE true END
                WHERE run_id=%s AND execution_epoch=%s
                AND ((status='AUTHORIZING' AND %s::uuid IS NULL)
                     OR (status='WAITING_AUTH' AND renewal_id=%s)) RETURNING *""",
                    (
                        encrypted_runtime,
                        encrypted_state,
                        expires_at,
                        state.get("nextNode", "load_case") if state else "load_case",
                        run_id,
                        row["execution_epoch"],
                        renewal_id,
                        renewal_id,
                    ),
                )
            ).fetchone()
            if result is None:
                raise AppError("JOB_CHANGED", "任务已取消或发生变化，不能覆盖当前状态", 409)
            return result

    async def begin_renewal(self, row, command_id, expected_version):
        """参数: 已核验本人任务、续权编号和页面版本。返回: 固定同一续权意图后的任务。"""
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            current = await (
                await db.execute(
                    "SELECT * FROM ai16_investigation.job WHERE run_id=%s FOR UPDATE",
                    (row["run_id"],),
                )
            ).fetchone()
            # 同一命令允许回执重查；不能将旧命令号用于另一版本的续权。
            if str(current["renewal_id"]) == command_id:
                if current["renewal_version"] != expected_version:
                    raise AppError("COMMAND_CONFLICT", "续权编号与原页面版本不一致", 409)
                return current
            if current["status"] != "WAITING_AUTH" or current["version"] != expected_version:
                raise AppError("JOB_CHANGED", "任务不再等待续权，请刷新后核对状态", 409)
            if (
                current["renewal_id"]
                and not current["renewal_completed"]
                and current["renewal_version"] == current["version"] - 1
            ):
                raise AppError("RENEWAL_PENDING", "上次续权回执待确认，请保留原续权编号重试", 409)
            return await (
                await db.execute(
                    """UPDATE ai16_investigation.job SET
                renewal_id=%s,renewal_version=%s,renewal_completed=false,version=version+1,updated_at=now()
                WHERE run_id=%s RETURNING *""",
                    (command_id, expected_version, row["run_id"]),
                )
            ).fetchone()

    async def cancel(self, row, expected_version):
        """参数: 本人任务与页面版本。返回: 已取消任务；立即递增epoch收回执行权。"""
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            current = await (
                await db.execute(
                    "SELECT * FROM ai16_investigation.job WHERE run_id=%s FOR UPDATE",
                    (row["run_id"],),
                )
            ).fetchone()
            if current["status"] == "CANCELLED":
                return current
            if (
                current["status"] not in {"AUTHORIZING", "QUEUED", "RUNNING", "WAITING_AUTH"}
                or current["version"] != expected_version
            ):
                raise AppError("JOB_CHANGED", "任务状态或版本已经变化，请刷新再操作", 409)
            return await (
                await db.execute(
                    """UPDATE ai16_investigation.job SET
                status='CANCELLED',phase='cancelled',execution_epoch=execution_epoch+1,
                version=version+1,lease_owner=NULL,lease_until=NULL,cancellation_pending=true,
                updated_at=now(),finished_at=now() WHERE run_id=%s RETURNING *""",
                    (row["run_id"],),
                )
            ).fetchone()

    async def claim(self, owner):
        """参数: Worker实例号。返回: 一笔已取得租约的排队任务；无任务返回None。"""
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            # 查询条件就在这里：只领取QUEUED；SKIP LOCKED让多个Worker跳过别人正在领取的行。
            return await (
                await db.execute(
                    """WITH candidate AS (
                SELECT run_id FROM ai16_investigation.job WHERE status='QUEUED'
                ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED)
                UPDATE ai16_investigation.job j SET status='RUNNING',lease_owner=%s,
                lease_until=now()+make_interval(secs=>%s),heartbeat_at=now(),
                execution_epoch=execution_epoch+1,version=version+1,updated_at=now()
                FROM candidate c WHERE j.run_id=c.run_id RETURNING j.*""",
                    (owner, self.lease_seconds),
                )
            ).fetchone()

    async def guard(self, db, row, *, authorization=True):
        """参数: 短事务连接、本次领取快照、是否检查Java授权到期。返回: 锁定的当前有效任务。"""
        current = await (
            await db.execute(
                """SELECT * FROM ai16_investigation.job
            WHERE run_id=%s AND status='RUNNING' AND execution_epoch=%s
            AND lease_owner=%s AND lease_until>now() FOR UPDATE""",
                (row["run_id"], row["execution_epoch"], row["lease_owner"]),
            )
        ).fetchone()
        if current is None:
            raise AppError("LEASE_LOST", "本次Worker已失去任务执行权", 409)
        if authorization and (
            current["grant_expires_at"] is None or current["grant_expires_at"] <= datetime.now(UTC)
        ):
            raise AppError("GRANT_EXPIRED", "单案授权已到期，需要本人续权", 403)
        if authorization:
            # 执行预算跨心跳和恢复累计；恢复一次不能重新获得一整轮模型等待时间。
            db_now = await (await db.execute("SELECT now() AS current_time")).fetchone()
            elapsed = max(
                0, (db_now["current_time"] - current["heartbeat_at"]).total_seconds() * 1000
            )
            if current["active_ms"] + elapsed >= current["max_active_ms"]:
                raise AppError("INVESTIGATION_TIMEOUT", "本次调查累计执行时间已达上限", 409)
        return current

    async def heartbeat(self, row):
        """参数: 本次领取快照。返回: 是否仍持有执行权；数据库连接正常不代表有权续租。"""
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            result = await (
                await db.execute(
                    """UPDATE ai16_investigation.job SET
                active_ms=active_ms+
                    GREATEST(0,EXTRACT(EPOCH FROM(now()-heartbeat_at))*1000)::bigint,
                heartbeat_at=now(),lease_until=now()+make_interval(secs=>%s)
                WHERE run_id=%s AND status='RUNNING' AND execution_epoch=%s
                AND lease_owner=%s AND lease_until>now() RETURNING run_id""",
                    (self.lease_seconds, row["run_id"], row["execution_epoch"], row["lease_owner"]),
                )
            ).fetchone()
            return result is not None

    async def checkpoint(self, row, state):
        """参数: 领取快照和可序列化节点状态。返回: 无；进度、下一节点作为一个事务保存。"""
        encrypted = self.seal(state, f"{row['run_id']}:checkpoint")
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            await self.guard(db, row, authorization=False)
            await db.execute(
                """UPDATE ai16_investigation.job SET checkpoint_ciphertext=%s,
                phase=%s,updated_at=now() WHERE run_id=%s""",
                (encrypted, state["nextNode"], row["run_id"]),
            )

    async def before_call(self, row, key, kind, input_hash):
        """参数: 任务、稳定调用位置、类别和输入摘要。返回: 已确认响应或None；不明调用明确停止。"""
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            await self.guard(db, row)
            call = await (
                await db.execute(
                    """SELECT * FROM ai16_investigation.external_call
                WHERE run_id=%s AND call_key=%s""",
                    (row["run_id"], key),
                )
            ).fetchone()
            if call:
                if call["request_hash"] != input_hash or call["kind"] != kind:
                    raise AppError("RUNTIME_CHANGED", "同一调用位置的输入已变化，不能回放", 409)
                if call["status"] != "CONFIRMED":
                    raise AppError("CALL_OUTCOME_UNKNOWN", "原外部调用结果不明，禁止自动重发", 409)
                return self.open(call["response_ciphertext"], f"{row['run_id']}:call:{key}")
            # 必须先提交DISPATCHED，再释放数据库事务，最后才允许调用外部模型。
            await db.execute(
                """INSERT INTO ai16_investigation.external_call
                (run_id,call_key,kind,request_hash,status) VALUES(%s,%s,%s,%s,'DISPATCHED')""",
                (row["run_id"], key, kind, input_hash),
            )
            return None

    async def confirm_call(self, row, key, response):
        """参数: 任务、调用位置和明确响应。返回: 无；失权后不允许将迟到响应用于发布。"""
        encrypted = self.seal(response, f"{row['run_id']}:call:{key}")
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            await self.guard(db, row, authorization=False)
            changed = await db.execute(
                """UPDATE ai16_investigation.external_call SET status='CONFIRMED',
                response_ciphertext=%s,completed_at=now() WHERE run_id=%s AND call_key=%s
                AND status='DISPATCHED' """,
                (encrypted, row["run_id"], key),
            )
            if changed.rowcount != 1:
                raise AppError("CALL_STATE_CHANGED", "调用账本已变化，不能覆盖原回执", 409)

    async def finish(self, row, result):
        """参数: 本次领取和已核验报告。返回: 无；取消与发布通过行锁确定先后。"""
        encrypted = self.seal(result, f"{row['run_id']}:result")
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            await self.guard(db, row)
            await db.execute(
                """UPDATE ai16_investigation.job SET status='SUCCEEDED',phase='finished',
                result_ciphertext=%s,version=version+1,
                active_ms=active_ms+
                    GREATEST(0,EXTRACT(EPOCH FROM(now()-heartbeat_at))*1000)::bigint,
                lease_owner=NULL,lease_until=NULL,
                updated_at=now(),finished_at=now() WHERE run_id=%s""",
                (encrypted, row["run_id"]),
            )

    async def stop(self, row, status, code):
        """参数: 领取快照、停止状态与错误码。返回: 无；外发不明优先UNKNOWN。"""
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            await self.guard(db, row, authorization=False)
            pending = await (
                await db.execute(
                    """SELECT 1 FROM ai16_investigation.external_call
                WHERE run_id=%s AND status IN ('DISPATCHED','UNKNOWN') LIMIT 1""",
                    (row["run_id"],),
                )
            ).fetchone()
            if pending:
                status, code = "UNKNOWN", "CALL_OUTCOME_UNKNOWN"
            await db.execute(
                """UPDATE ai16_investigation.job SET status=%s,error_code=%s,
                version=version+1,
                active_ms=active_ms+
                    GREATEST(0,EXTRACT(EPOCH FROM(now()-heartbeat_at))*1000)::bigint,
                lease_owner=NULL,lease_until=NULL,updated_at=now(),
                finished_at=CASE WHEN %s='WAITING_AUTH' THEN NULL ELSE now() END WHERE run_id=%s""",
                (status, code, status, row["run_id"]),
            )

    async def recover_one(self, runtime_hash):
        """参数: 当前代码与模型配置摘要。返回: 恢复的一笔任务或None；未确认外发绝不重入队列。"""
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            row = await (
                await db.execute("""SELECT * FROM ai16_investigation.job
                WHERE status='RUNNING' AND lease_until<=now()
                ORDER BY lease_until LIMIT 1 FOR UPDATE SKIP LOCKED""")
            ).fetchone()
            if row is None:
                return None
            pending = await (
                await db.execute(
                    """SELECT 1 FROM ai16_investigation.external_call
                WHERE run_id=%s AND status IN ('DISPATCHED','UNKNOWN') LIMIT 1""",
                    (row["run_id"],),
                )
            ).fetchone()
            elapsed_ms = max(0, (row["lease_until"] - row["heartbeat_at"]).total_seconds() * 1000)
            status, code = "QUEUED", None
            if pending:
                status, code = "UNKNOWN", "CALL_OUTCOME_UNKNOWN"
            elif row["runtime_hash"] != runtime_hash:
                status, code = "FAILED", "RUNTIME_CHANGED"
            elif (
                row["recovery_count"] >= 3 or row["active_ms"] + elapsed_ms >= row["max_active_ms"]
            ):
                status, code = "FAILED", "RECOVERY_BUDGET_EXCEEDED"
            elif row["grant_expires_at"] is None or row["grant_expires_at"] <= datetime.now(UTC):
                status, code = "WAITING_AUTH", "GRANT_EXPIRED"
            return await (
                await db.execute(
                    """UPDATE ai16_investigation.job SET status=%s,error_code=%s,
                execution_epoch=execution_epoch+1,version=version+1,recovery_count=recovery_count+1,
                active_ms=active_ms+
                    GREATEST(0,EXTRACT(EPOCH FROM(lease_until-heartbeat_at))*1000)::bigint,
                lease_owner=NULL,lease_until=NULL,updated_at=now(),
                finished_at=CASE WHEN %s IN ('QUEUED','WAITING_AUTH') THEN NULL ELSE now() END
                WHERE run_id=%s RETURNING *""",
                    (status, code, status, row["run_id"]),
                )
            ).fetchone()

    async def authorization_command(self, row, command):
        """参数: 本人任务和冻结授权参数。返回: 原命令参数；先登记再外发，取消可以追踪迟到授权。"""
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            current = await (
                await db.execute(
                    "SELECT * FROM ai16_investigation.job WHERE run_id=%s FOR UPDATE",
                    (row["run_id"],),
                )
            ).fetchone()
            for previous in current["authorization_commands"]:
                if previous["commandId"] == command["commandId"]:
                    return previous
            if (
                current["status"] not in {"AUTHORIZING", "WAITING_AUTH"}
                or current["execution_epoch"] != row["execution_epoch"]
            ):
                raise AppError("JOB_CHANGED", "任务已取消或不再等待授权，不再签发许可", 409)
            commands = [*current["authorization_commands"], command]
            await db.execute(
                "UPDATE ai16_investigation.job SET authorization_commands=%s WHERE run_id=%s",
                (Jsonb(commands), row["run_id"]),
            )
            return command

    async def authorization_failed(self, row, code, *, stale=False, waiting=False):
        """参数: 受理任务、安全原因、依据变化/授权失效标记。返回: 无；取消结果始终不可被覆盖。"""
        status = "STALE" if stale else ("WAITING_AUTH" if waiting else row["status"])
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            await db.execute(
                """UPDATE ai16_investigation.job SET status=%s,error_code=%s,
                version=CASE WHEN status<>%s THEN version+1 ELSE version END,updated_at=now(),
                finished_at=CASE WHEN %s='STALE' THEN now() ELSE NULL END
                WHERE run_id=%s AND status IN ('AUTHORIZING','WAITING_AUTH')
                AND execution_epoch=%s""",
                (status, code, status, status, row["run_id"], row["execution_epoch"]),
            )

    async def pending_cancellation(self):
        """参数: 无。返回: 一笔需要核对Java撤权的任务；每笔至少间隔15秒，避免忙等。"""
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            return await (
                await db.execute("""WITH candidate AS (
                SELECT run_id FROM ai16_investigation.job
                WHERE status='CANCELLED' AND cancellation_pending
                AND (cancel_checked_at IS NULL OR cancel_checked_at<now()-interval '15 seconds')
                ORDER BY cancel_checked_at NULLS FIRST LIMIT 1 FOR UPDATE SKIP LOCKED)
                UPDATE ai16_investigation.job j SET cancel_checked_at=now()
                FROM candidate c WHERE j.run_id=c.run_id RETURNING j.*""")
            ).fetchone()

    async def cancellation_confirmed(self, row):
        """参数: 已核对全部登记命令的取消任务。返回: 无；只清理收尾标记，不改变CANCELLED状态。"""
        async with await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row) as db:
            await db.execute(
                """UPDATE ai16_investigation.job SET cancellation_pending=false
                WHERE run_id=%s AND status='CANCELLED' AND authorization_commands=%s""",
                (row["run_id"], Jsonb(row["authorization_commands"])),
            )
