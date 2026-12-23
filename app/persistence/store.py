"""案件任务与调用账本。数据库使用短事务，访问 Java 或模型前先释放锁。"""

import asyncio
import base64
import hashlib
import json
import os
import re
from datetime import UTC, datetime
from functools import wraps
from uuid import uuid4, uuid5

import psycopg
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.errors import AppError
from app.persistence.schema_check import check_schema

GRAPH_VERSION = "ai16-case-brief-v1"
PROMPT_VERSION = "ai16-records-v1"


def workflow_versions(profile):
    """参数: 任务向 Java 申请的工具范围。返回: 本次应执行的调查图和提示词版本。"""
    if profile == "CASE_BRIEF_V1":
        return GRAPH_VERSION, PROMPT_VERSION
    if profile == "CASE_KNOWLEDGE_V1":
        return "ai16-knowledge-v2", "ai16-guidance-v2"
    if profile == "MATERIAL_EXTRACT_V1":
        return "ai16-material-v1", "ai16-material-fields-v1"
    raise AppError("RUNTIME_CHANGED", "无法识别本任务的工具范围", 409)


class StoreError(AppError):
    """存储层可以安全展示给调用方的状态或范围错误。"""


def interrupted_status(code, http_status=None):
    """参数: 已确认的错误码和可选 HTTP 状态。返回: 立即停止或租约到期恢复时应进入的状态。"""
    # 案件依据已经变动，已有证据不能再支持报告；状态标为 STALE，供客服重新调查。
    if code in {
        "BASIS_CHANGED",
        "STALE_BASIS",
        "KNOWLEDGE_SCOPE_CHANGED",
        "MATERIAL_BASIS_CHANGED",
    }:
        return "STALE"
    # 授权失效或访问被拒绝时暂停，保留进度，让本人用当前身份核实是否能续权。
    if http_status in (401, 403) or code in {
        "PERMISSION_DENIED",
        "GRANT_EXPIRED",
        "AUTHORIZATION_EXPIRED",
        "GRANT_NOT_ACTIVE",
        "GRANT_REVOKED",
    }:
        return "WAIT_AUTH"
    # 超时或回执不明时，模型可能已经处理了请求。交由人工核对，防止自动重复调用。
    if code in {
        "RUN_TIMEOUT",
        "OUTCOME_UNKNOWN",
        "MODEL_OUTCOME_UNKNOWN",
        "TOOL_OUTCOME_UNKNOWN",
        "QUERY_EMBEDDING_UNKNOWN",
    }:
        return "WAIT_MANUAL"
    return "FAILED"


def database_io(method):
    """让异步 API 或 Worker 等待同步 SQL 时，仍能处理其他工作。

    参数: method 是下面带 @database_io 的原函数，例如 Store.claim。
    返回: 一个可以 await 的函数。读代码时，@database_io 可理解为把原函数交给这里包装一次。
    Worker 写 await store.claim(owner) 时，原 claim 里的同步 SQL 在工作线程中执行；
    调用方等到执行结果，原函数抛出的异常也会传回。事务的提交和回滚由原函数的 with 管理。
    """

    # @wraps 让包装后的函数保留原方法名和文档，便于在 PyCharm 中查看 claim 的说明。
    @wraps(method)
    async def run_in_thread(*args, **kwargs):
        """参数: 原方法收到的位置参数和关键字参数。返回: 原方法在线程中执行的结果。"""
        return await asyncio.to_thread(method, *args, **kwargs)

    return run_in_thread


class Store:
    """SQL 直接写在对应操作中。连接按事务使用，敏感正文按任务和用途加密。"""

    def __init__(
        self,
        dsn,
        aes_key_base64,
        lease_seconds=60,
        *,
        schema="qh_investigation",
        max_active_runs=3,
        max_model_calls=6,
        max_tool_calls=8,
        max_tokens=16000,
        knowledge_max_tokens=32000,
        knowledge_max_model_calls=7,
        material_max_tokens=128000,
        material_max_model_calls=6,
        material_run_timeout_seconds=360,
        run_timeout_seconds=180,
        connect_timeout_seconds=5,
        statement_timeout_seconds=15,
    ):
        """参数: PostgreSQL连接串、Base64密钥、执行租约、独立schema和配额，
            connect_timeout_seconds/statement_timeout_seconds为连接/单条SQL等待秒数。
        返回: 存储实例；仅在connect时创建连接，不修改数据库全局配置。
        """
        # schema 会写进连接配置。只接受合法的专用名称，防止把调查表放进公共 schema。
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", schema) or schema in {"app", "public"}:
            raise ValueError("请使用调查专用的独立数据库 schema")
        self.dsn = dsn
        self.schema = schema
        # 问题、证据和报告都要用同一把配置密钥解密，启动时先检查其是否符合 AES-256 长度。
        key = base64.b64decode(aes_key_base64, validate=True)
        if len(key) != 32:
            raise ValueError("状态加密需要 32 字节的 AES 密钥")
        self.cipher = AESGCM(key)
        self.lease_seconds = lease_seconds
        self.max_active_runs = max_active_runs
        self.max_model_calls = max_model_calls
        self.max_tool_calls = max_tool_calls
        self.max_tokens = max_tokens
        self.knowledge_max_tokens = knowledge_max_tokens
        self.knowledge_max_model_calls = knowledge_max_model_calls
        self.material_max_tokens = material_max_tokens
        self.material_max_model_calls = material_max_model_calls
        self.material_max_active_ms = int(material_run_timeout_seconds * 1000)
        self.max_active_ms = int(run_timeout_seconds * 1000)
        # 单位分别为秒和毫秒。默认仍是5秒连接、15秒SQL；同步API调试时显式传入较长值。
        # 不更改数据库全局参数，也不更改案件Worker的执行租约。
        self.connect_timeout_seconds = int(connect_timeout_seconds)
        self.statement_timeout_ms = int(statement_timeout_seconds * 1000)
        if (
            not 1 <= self.connect_timeout_seconds <= 3600
            or not 1000 <= self.statement_timeout_ms <= 3600000
        ):
            raise ValueError("数据库等待时间必须为1秒至1小时之间的有限值")

    def connect(self) -> psycopg.Connection[dict]:
        """参数: 无。返回: 字典行格式的 Psycopg 连接；with 退出时提交或回滚并关闭。

        返回类型让 IDE 知道 db.execute 属于 Psycopg；dict 对应下方 row_factory=dict_row。
        """
        return psycopg.connect(
            self.dsn,
            row_factory=dict_row,
            connect_timeout=self.connect_timeout_seconds,
            options=(
                f"-c search_path=pg_catalog,{self.schema} "
                f"-c statement_timeout={self.statement_timeout_ms}"
            ),
        )

    def encrypt(self, value, context):
        """参数: JSON 值及绑定的任务/字段标识。返回: 包含随机 nonce 的认证密文。"""
        # 每次加密都生成随机数；context 把密文绑定到具体任务和用途，防止不同任务的正文被互换。
        nonce = os.urandom(12)
        cleartext = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        return nonce + self.cipher.encrypt(nonce, cleartext, context.encode())

    def decrypt(self, ciphertext, context):
        """参数: 密文和写入时使用的任务/字段标识。返回: 认证通过后的 JSON 原值。"""
        # 前 12 字节是写入时保存的随机数。密钥或 context 对不上会报错，不能把损坏的数据交给客服。
        data = bytes(ciphertext)
        return json.loads(self.cipher.decrypt(data[:12], data[12:], context.encode()))

    def report(self, row):
        """参数: 已经核验查看权的任务。返回: 已发布并解密的报告，否则为空。"""
        # 只有成功发布的任务才开放报告；任务被标为依据变化后，即使库里还有密文也不能展示。
        if row["status"] != "SUCCEEDED" or row["report_ciphertext"] is None:
            return None
        return self.decrypt(row["report_ciphertext"], f"{row['run_id']}:report")

    @database_io
    def ready(self):
        """参数: 无。返回: 已连接的数据库和本服务使用的业务表；缺表时返回就绪错误。"""
        # 既要能连接数据库，也要确认案件表结构可用，页面才可以开始受理新核查。
        with self.connect() as db:
            database = db.execute("SELECT current_database() AS name").fetchone()["name"]
            names = check_schema(db, self.schema)
        return {
            "ready": True,
            "database": database,
            "appTables": names,
        }

    @database_io
    def create(
        self,
        identity,
        body,
        model_snapshot,
        trace_id,
        *,
        model_configured=True,
        knowledge_enabled=False,
        predecessor_run_id=None,
        expected_parent_version=None,
        material_input=None,
    ):
        """参数: IAM 身份、请求、模型快照、追踪号，以及新任务所需的模型可用标记。
        另开调查时指定原任务及其页面版本。返回: 任务和是否首次受理。
        """
        # 1. 用案件、问题等提交内容计算摘要。同一请求号再次出现时，用摘要判断是否为同一次点击。
        # 默认案件概览沿用原摘要；查知识属于另一种请求，同一编号不能跨模式复用。
        form = body.model_dump(mode="json", exclude={"taskMode"})
        if body.taskMode != "CASE_BRIEF":
            form["taskMode"] = body.taskMode
        digest = hashlib.sha256(json.dumps(form, sort_keys=True).encode()).hexdigest()
        scope = (identity["tenantId"], identity["companyId"], identity["actorId"])
        with self.connect() as db:
            # 2. 同一员工的两次提交在这里排队检查。匹配到原任务时，直接返回上次的受理结果。
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (json.dumps(scope),))
            existing = self._find_repeated_submission(
                db, scope, body.requestId, digest, predecessor_run_id, expected_parent_version
            )
            if existing is not None:
                return existing, False

            # 3. 首次受理才占用资源：模型必须可用，另开调查必须指向本人的原案，还要有空余名额。
            if body.taskMode == "CASE_KNOWLEDGE" and not knowledge_enabled:
                raise StoreError("KNOWLEDGE_DISABLED", "知识问答尚未启用", 503)
            if not model_configured:
                raise StoreError("MODEL_NOT_CONFIGURED", "请先配置模型，再发起新的核查", 503)
            if body.tool_profile == "MATERIAL_EXTRACT_V1" and material_input is None:
                raise StoreError("MATERIAL_INPUT_REQUIRED", "材料任务必须同时保存固定输入", 422)
            if predecessor_run_id is not None:
                expected_parent_version = self._check_parent_for_reinvestigation(
                    db, scope, predecessor_run_id, body, expected_parent_version
                )
            # 授权中、排队中和执行中都占用本人的办理名额。先前的事务锁保证并发提交不会一起超额。
            active = db.execute(
                """SELECT count(*) AS count FROM run WHERE tenant_id=%s AND company_id=%s
                   AND actor_id=%s AND status IN ('AUTHORIZING','QUEUED','RUNNING')""",
                scope,
            ).fetchone()["count"]
            if active >= self.max_active_runs:
                raise StoreError("TOO_MANY_RUNS", "当前仍有多笔核查在进行，请稍后提交", 429)

            # 4. 在同一事务里保存调查和回执。任一步失败就一起回滚；授权成功后 Worker 才能领取。
            row = self._insert_pending_run(
                db, scope, body, digest, model_snapshot, trace_id, predecessor_run_id
            )
            self._record_submission_receipts(
                db, row["run_id"], body.requestId, predecessor_run_id, expected_parent_version
            )
            if body.tool_profile == "MATERIAL_EXTRACT_V1":
                # 材料原输入与任务原子登记；不能留下一个没有原件清单、却可进入队列的任务。
                db.execute(
                    "INSERT INTO material_run(run_id,input_ciphertext) VALUES(%s,%s)",
                    (
                        row["run_id"],
                        self.encrypt(material_input, f"{row['run_id']}:material-input"),
                    ),
                )
            return row, True

    def _find_repeated_submission(self, db, scope, request_id, digest, parent_id, parent_version):
        """参数: 当前事务、本人范围、请求号、内容摘要，以及可选的原任务和版本。
        返回: 同一提交的已有任务；首次提交返回 None，借用原编号提交不同内容时报冲突。
        """
        # 查询带上租户、公司和员工：另一位客服恰好用了相同请求号，也不会得到对方的任务。
        existing = db.execute(
            """SELECT * FROM run WHERE tenant_id=%s AND company_id=%s
               AND actor_id=%s AND request_id=%s""",
            (*scope, request_id),
        ).fetchone()
        if existing is None:
            return None
        # 同一编号只能确认原提交；换问题或原任务却沿用编号，会让页面误把另一份调查当成回执。
        if existing["request_hash"] != digest or existing["predecessor_run_id"] != parent_id:
            raise StoreError("IDEMPOTENCY_CONFLICT", "同一请求编号的案件或问题不同", 409)
        if parent_id is not None:
            # 已受理的重新调查，应核对首次点击所凭的版本。原任务今天的版本可能又变了。
            receipt = db.execute(
                "SELECT expected_version FROM control_command WHERE request_id=%s", (request_id,)
            ).fetchone()
            if not receipt or (
                parent_version is not None and receipt["expected_version"] != parent_version
            ):
                raise StoreError("IDEMPOTENCY_CONFLICT", "重试时应沿用原请求的版本", 409)
        return existing

    def _check_parent_for_reinvestigation(self, db, scope, parent_id, body, expected_version):
        """参数: 当前事务、本人范围、原任务、新请求和页面版本。返回: 锁定时核实的原任务版本。"""
        # 锁住原任务后再对版本和状态作判断，直到新调查创建完毕才释放。
        parent = db.execute(
            """SELECT * FROM run WHERE run_id=%s AND tenant_id=%s AND company_id=%s
               AND actor_id=%s FOR UPDATE""",
            (parent_id, *scope),
        ).fetchone()
        # 先核对案件归属，再比对页面看到的版本，避免从另一个案件或过期的页面状态发起调查。
        if not parent or parent["case_id"] != body.caseId or parent["profile"] != body.tool_profile:
            raise StoreError("RUN_NOT_FOUND", "未找到本案的原核查", 404)
        if expected_version is not None and parent["version"] != expected_version:
            raise StoreError("VERSION_CONFLICT", "原调查版本变化，请刷新", 409)
        # 允许从已结束、依据变化或等待人工核对的调查另开一笔；仍在办理时避免两笔同时推进。
        if parent["status"] not in {"CANCELLED", "STALE", "SUCCEEDED", "FAILED", "WAIT_MANUAL"}:
            raise StoreError("REINVESTIGATE_NOT_ALLOWED", "原任务尚在办理，不能另开调查", 409)
        # 知识工作台只发送新问题，由当前短事务固定原版本，写入可查询的操作回执。
        return parent["version"]

    def _insert_pending_run(self, db, scope, body, digest, model_snapshot, trace_id, parent_id):
        """参数: 当前事务、本人范围、请求、摘要、模型配置、追踪号和可选的原任务。
        返回: 新增的 AUTHORIZING 任务，保留本次调查能使用的额度与版本。
        """
        # 状态先写 AUTHORIZING。模型配置、用量上限和流程版本随任务保存，执行和恢复时都以此为准。
        graph_version, prompt_version = workflow_versions(body.tool_profile)
        run_id = uuid4()
        return db.execute(
            """INSERT INTO run (run_id,tenant_id,company_id,actor_id,case_id,request_id,
               request_hash,question_ciphertext,profile,graph_version,prompt_version,model_config,
               status,trace_id,max_model_calls,max_tool_calls,max_tokens,max_active_ms,predecessor_run_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'AUTHORIZING',%s,%s,%s,%s,%s,%s)
               RETURNING *""",
            (
                run_id,
                *scope,
                body.caseId,
                body.requestId,
                digest,
                self.encrypt(body.question, f"{run_id}:question"),
                body.tool_profile,
                graph_version,
                prompt_version,
                Jsonb(model_snapshot),
                trace_id,
                self.material_max_model_calls
                if body.taskMode == "MATERIAL_EXTRACT"
                else (
                    self.knowledge_max_model_calls
                    if body.taskMode == "CASE_KNOWLEDGE"
                    else self.max_model_calls
                ),
                self.max_tool_calls,
                self.material_max_tokens
                if body.taskMode == "MATERIAL_EXTRACT"
                else (
                    self.knowledge_max_tokens
                    if body.taskMode == "CASE_KNOWLEDGE"
                    else self.max_tokens
                ),
                self.material_max_active_ms
                if body.taskMode == "MATERIAL_EXTRACT"
                else self.max_active_ms,
                parent_id,
            ),
        ).fetchone()

    def _record_submission_receipts(self, db, run_id, request_id, parent_id, parent_version):
        """参数: 当前事务、新任务号、本次请求号、可选的原任务和版本。返回: 无，创建对应的回执。"""
        # 固定命令编号先入库。稍后即使没有收到 Java 的回复，也能用同一编号查授权。
        db.execute(
            "INSERT INTO command_receipt(run_id,request_id,status) VALUES (%s,%s,'PENDING')",
            (run_id, uuid5(run_id, "grant-create")),
        )
        if parent_id is not None:
            # 把本次申请、原任务和新任务号记在一起，页面重试能找回同一笔。编号冲突会回滚本次创建。
            receipt = db.execute(
                """INSERT INTO control_command(request_id,run_id,kind,expected_version,status,
                      result_run_id,completed_at)
                   VALUES (%s,%s,'REINVESTIGATE',%s,'SUCCEEDED',%s,now())
                   ON CONFLICT DO NOTHING""",
                (request_id, parent_id, parent_version, run_id),
            )
            if not receipt.rowcount:
                raise StoreError("IDEMPOTENCY_CONFLICT", "请求编号已用于其他操作", 409)

    @database_io
    def authorize(self, run_id, grant):
        """参数: 已核验的 Java 授权和任务编号。返回: 排队后的任务，或并发操作已更新的任务。"""
        with self.connect() as db:
            # 锁定任务后再接收首次授权。只有授权中或正在取消的任务会接纳它，重复回调直接读现状。
            row = db.execute("SELECT * FROM run WHERE run_id=%s FOR UPDATE", (run_id,)).fetchone()
            if row["status"] not in ("AUTHORIZING", "CANCEL_PENDING"):
                return row
            # 同一首授回执只从“等待/不确定”确认一次，避免重复排队或误推进任务版本。
            receipt = db.execute(
                """UPDATE command_receipt SET status='SUCCEEDED',error_code=NULL,completed_at=now()
                   WHERE run_id=%s AND status IN ('PENDING','UNKNOWN') RETURNING request_id""",
                (run_id,),
            ).fetchone()
            if not receipt:
                return row
            # 取消与创建重叠时仅保存迟到授权供撤销，不能让 Worker 再领取这一笔。
            return db.execute(
                """UPDATE run SET grant_ciphertext=%s,grant_generation=%s,grant_expires_at=%s,
                   status=CASE WHEN status='CANCEL_PENDING' THEN status ELSE 'QUEUED' END,
                   version=version+1,updated_at=now(),last_error_code=NULL
                   WHERE run_id=%s RETURNING *""",
                (
                    self.encrypt(grant, f"{run_id}:grant"),
                    grant["generation"],
                    grant["expiresAt"],
                    run_id,
                ),
            ).fetchone()

    @database_io
    def authorization_error(self, run_id, code, uncertain, *, http_status=None):
        """参数: 任务、错误码、回执是否未知。返回: 保存首授结果的原任务，不让取消任务复活。"""
        with self.connect() as db:
            # 首授回执和任务可能同时被取消流程处理，先锁定再核对当前状态，避免错误回执覆盖后续操作。
            row = db.execute("SELECT * FROM run WHERE run_id=%s FOR UPDATE", (run_id,)).fetchone()
            if row["status"] not in ("AUTHORIZING", "CANCEL_PENDING"):
                return row
            # 明确拒绝就结束这次申请；超时只能记 UNKNOWN，保留请求编号，供之后向 Java 查实。
            receipt = db.execute(
                """UPDATE command_receipt SET status=%s,error_code=%s,
                   completed_at=CASE WHEN %s THEN NULL ELSE now() END
                   WHERE run_id=%s AND status IN ('PENDING','UNKNOWN') RETURNING request_id""",
                ("UNKNOWN" if uncertain else "FAILED", code, uncertain, run_id),
            ).fetchone()
            if not receipt:
                return row
            # 回执不明确时继续等首授，明确失败才按原因转状态；已经进入撤权流程的任务继续撤权。
            status = "AUTHORIZING" if uncertain else interrupted_status(code, http_status)
            if row["status"] == "CANCEL_PENDING":
                status = "CANCEL_PENDING"
            return db.execute(
                """UPDATE run SET status=%s,last_error_code=%s,updated_at=now(),version=version+1,
                   finished_at=CASE WHEN %s='FAILED' THEN now() ELSE NULL END
                   WHERE run_id=%s RETURNING *""",
                (status, code, status, run_id),
            ).fetchone()

    @database_io
    def owned(self, run_id, identity):
        """参数: 任务号与 IAM 已确认的当前身份。返回: 本人任务行，找不到或越权统一 404。"""
        with self.connect() as db:
            # 检查任务号的同时限定租户、公司和本人；即使猜到了别人的任务号，也无法查出其是否存在。
            row = db.execute(
                """SELECT * FROM run WHERE run_id=%s AND tenant_id=%s
                                AND company_id=%s AND actor_id=%s""",
                (run_id, identity["tenantId"], identity["companyId"], identity["actorId"]),
            ).fetchone()
        if not row:
            raise StoreError("RUN_NOT_FOUND", "未找到该核查任务", 404)
        return row

    @database_io
    def list_owned(self, identity, page_no, page_size, agent_type):
        """参数: 身份、页码、每页数量、类型。返回: 这一页的行和同一数据库快照中的总数。"""
        scope = (identity["tenantId"], identity["companyId"], identity["actorId"], agent_type)
        with self.connect() as db:
            # 总数和列表分两次查询，共享同一份只读快照，避免中途新增一笔导致两次统计对不上。
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            total = db.execute(
                """SELECT count(*) AS n FROM run WHERE tenant_id=%s AND company_id=%s
                                  AND actor_id=%s AND agent_type=%s""",
                scope,
            ).fetchone()["n"]
            rows = db.execute(
                """SELECT run_id,case_id,agent_type,profile,status,version,last_error_code,
                                 model_config,model_call_count,tool_call_count,used_tokens,
                                 reserved_tokens,created_at,predecessor_run_id,grant_generation,max_model_calls,
                                 max_tool_calls,max_active_ms,active_ms,active_started_at,report_observed_at,
                                 basis_hash,cleanup_after FROM run
                                 WHERE tenant_id=%s AND company_id=%s
                                 AND actor_id=%s AND agent_type=%s ORDER BY created_at DESC,run_id
                                 LIMIT %s OFFSET %s""",
                (*scope, page_size, (page_no - 1) * page_size),
            ).fetchall()
        return rows, total

    @database_io
    def steps(self, run_id):
        """参数: 已核验查看权的任务号。返回: 按时间顺序排列的脱敏模型与工具外发记录。"""
        # 详情页用这些记录说明调用了什么、结果如何、用量多少；查询只取步骤摘要，不读取案件正文。
        with self.connect() as db:
            return db.execute(
                """SELECT a.kind,CASE WHEN a.kind='MODEL' THEN r.model_config->>'name'
                       ELSE a.name END AS name,a.status,a.operation_id::text AS "operationId",
                   a.created_at AS "createdAt",a.total_tokens AS "totalTokens",
                   a.input_tokens AS "inputTokens",a.output_tokens AS "outputTokens",
                   a.provider_request_id AS "providerRequestId",
                   a.error_code AS "errorCode", a.attempt_id::text AS "stepId",
                   a.kind AS "stepType",
                   row_number() OVER (ORDER BY a.created_at,a.attempt_id) AS "stepNo",
                   row_number() OVER (PARTITION BY COALESCE(a.logical_operation_id,a.operation_id)
                       ORDER BY a.created_at,a.attempt_id) AS "attemptNo",
                   a.execution_epoch AS "leaseEpoch",a.reserved_tokens AS "reservedTokens",
                   (a.budget_settled_at IS NOT NULL) AS "usageSettled",
                   a.created_at AS "startedAt", a.completed_at AS "endedAt"
                   FROM attempt a JOIN run r ON r.run_id=a.run_id
                   WHERE a.run_id=%s ORDER BY a.created_at,a.attempt_id""",
                (run_id,),
            ).fetchall()

    @database_io
    def evidence_index(self, run_id):
        """参数: 已限域的任务号。返回: 引用编号与权限所需字段位置；此步骤不读取原始值。"""
        # 先列出引用编号和来源位置，服务层可以先向 Java 核对这些字段的查看权，再读具体值。
        with self.connect() as db:
            return db.execute(
                """SELECT evidence_id::text AS "evidenceId",source_key AS "sourceKey",
                   field_path AS "fieldPath",basis_hash AS "basisHash",
                   source_version AS "sourceVersion"
                   FROM evidence WHERE run_id=%s""",
                (run_id,),
            ).fetchall()

    @database_io
    def evidence(self, run_id, evidence_id=None):
        """参数: 已限域任务号、可选的单条证据编号。返回: 符合范围的已解密事实和允许用途。"""
        with self.connect() as db:
            # 必须连同任务号查证据；两个任务即便引用同一笔退款，也只能打开当前调查保存的那一条。
            rows = db.execute(
                """SELECT * FROM evidence WHERE run_id=%s
                                 AND (%s::uuid IS NULL OR evidence_id=%s)
                                 ORDER BY source_key,field_path,evidence_id""",
                (run_id, evidence_id, evidence_id),
            ).fetchall()
        # 按任务号和证据号解密，把取值、允许用途和读取时间交给上层，用于展示可核对的引用。
        result = []
        for row in rows:
            evidence_id = row["evidence_id"]
            content = self.decrypt(row["value_ciphertext"], f"{run_id}:evidence:{evidence_id}")
            result.append(
                {
                    "evidenceId": str(evidence_id),
                    "sourceKey": row["source_key"],
                    "sourceVersion": row["source_version"],
                    "fieldPath": row["field_path"],
                    "observedAt": row["observed_at"].isoformat(),
                    "basisHash": row["basis_hash"],
                    **content,
                }
            )
        return result

    @database_io
    def mark_stale(self, run_id):
        """参数: Java 已确认依据变化的任务号。返回: 将依赖该依据的报告停止展示后的任务状态。"""
        with self.connect() as db:
            # 将仍可受影响的任务标为 STALE 并结束租约；已失败或进入取消流程的任务保留原处置结果。
            row = db.execute(
                """UPDATE run SET status='STALE',version=version+1,last_error_code='BASIS_CHANGED',
                   active_ms=active_ms+COALESCE(
                     (extract(epoch FROM (now()-active_started_at))*1000)::bigint,0),
                   lease_expires_at=NULL,active_started_at=NULL,updated_at=now(),finished_at=now()
                   WHERE run_id=%s
                   AND status NOT IN ('STALE','FAILED','CANCELLED','CANCEL_PENDING') RETURNING *""",
                (run_id,),
            ).fetchone()
            if row:
                # 已外发的调用可能产生费用，记为 UNKNOWN；依据改变后，任务转为 STALE，停止展示报告。
                db.execute(
                    """UPDATE attempt SET status='UNKNOWN',error_code='BASIS_CHANGED',
                              completed_at=now() WHERE run_id=%s AND status='SENT'""",
                    (run_id,),
                )
                return row
            return db.execute("SELECT * FROM run WHERE run_id=%s", (run_id,)).fetchone()

    @database_io
    def claim(self, owner, run_id=None):
        """参数: 进程编号及可选的指定任务。返回: 领到的任务、问题和授权；无可领任务返回 None。"""
        with self.connect() as db:
            # 1. 按创建时间选一笔 QUEUED。FOR UPDATE 锁住这一行，SKIP LOCKED 让其他进程跳过。
            # 2. 同条 SQL 改为 RUNNING，写入领取者、代次和租约截止时间，避免两个进程领到同一笔。
            row = db.execute(
                """WITH next_run AS (
                       SELECT run_id FROM run WHERE status='QUEUED'
                       AND (%s::uuid IS NULL OR run_id=%s)
                       ORDER BY created_at, run_id LIMIT 1 FOR UPDATE SKIP LOCKED)
                   UPDATE run SET status='RUNNING',worker_id=%s,execution_epoch=execution_epoch+1,
                       version=version+1,heartbeat_at=now(),active_started_at=now(),updated_at=now(),
                       lease_expires_at=now()+make_interval(secs=>%s)
                   FROM next_run WHERE run.run_id=next_run.run_id RETURNING run.*""",
                (run_id, run_id, owner, self.lease_seconds),
            ).fetchone()
            if row:
                # 3. 取得执行权后再解密本任务的问题和授权，后面的 Java 取证需要这份单案授权。
                run_id = row["run_id"]
                try:
                    row["question"] = self.decrypt(row["question_ciphertext"], f"{run_id}:question")
                    row["grant"] = self.decrypt(row["grant_ciphertext"], f"{run_id}:grant")
                except (InvalidTag, TypeError, ValueError):
                    # 更换了 AES 密钥或密文损坏时只停下这笔任务，继续服务后面的正常请求。
                    db.execute(
                        """UPDATE run SET status='WAIT_MANUAL',version=version+1,
                                  last_error_code='STATE_DECRYPT_FAILED',updated_at=now(),
                                  active_started_at=NULL,lease_expires_at=NULL WHERE run_id=%s""",
                        (run_id,),
                    )
                    return None
        return row

    @database_io
    def heartbeat(self, run):
        """参数: 当前任务与执行代次。返回: 是否成功延长本 Worker 尚未到期的租约。"""
        with self.connect() as db:
            # 心跳只给同一任务、同一领取者和同一代次延长有效租约。影响 0 行意味着本次执行要停下。
            return (
                db.execute(
                    """UPDATE run SET heartbeat_at=now(),
                      lease_expires_at=now()+make_interval(secs=>%s)
                   WHERE run_id=%s AND execution_epoch=%s AND worker_id=%s AND status='RUNNING'
                     AND lease_expires_at>now()""",
                    (self.lease_seconds, run["run_id"], run["execution_epoch"], run["worker_id"]),
                ).rowcount
                == 1
            )

    @database_io
    def recover_one(self):
        """参数: 无。返回: 本轮处置的崩溃任务数(0或1)；结果不明的外发绝不自动重发。"""
        with self.connect() as db:
            # 1. 只处理仍显示 RUNNING、租约却已到期的任务。一次锁一笔，其他进程可同时检查其他任务。
            row = db.execute(
                """SELECT * FROM run WHERE status='RUNNING'
                   AND lease_expires_at<=now() ORDER BY lease_expires_at
                   LIMIT 1 FOR UPDATE SKIP LOCKED""",
            ).fetchone()
            if not row:
                return 0
            run_id = row["run_id"]
            # 2. 进程停在发请求和存回执之间时，数据库只能看到 SENT。把它标为 UNKNOWN，防止重复外发。
            db.execute(
                """UPDATE attempt SET status='UNKNOWN',error_code='OUTCOME_UNKNOWN',
                          completed_at=now() WHERE run_id=%s AND status='SENT'""",
                (run_id,),
            )
            # 先查任一代次结果未知的调用，再看本次授权下已确认的失败；已成功的回执留给恢复时复用。
            outcomes = db.execute(
                """SELECT status,error_code,error_http_status FROM attempt WHERE run_id=%s
                   AND (status='UNKNOWN' OR (status='FAILED' AND grant_generation=%s))
                   ORDER BY (status='UNKNOWN') DESC LIMIT 1""",
                (run_id, row["grant_generation"]),
            ).fetchone()
            if outcomes:
                code = outcomes["error_code"]
                status = (
                    "WAIT_MANUAL"
                    if outcomes["status"] == "UNKNOWN"
                    else interrupted_status(code, outcomes["error_http_status"])
                )
            # 3. 没有上述异常，再看授权是否过期、是否已多次恢复。到期等本人续权，多次恢复转人工。
            elif row["grant_expires_at"] <= datetime.now(UTC):
                status, code = "WAIT_AUTH", "GRANT_EXPIRED"
            elif row["retry_count"] >= 2:
                status, code = "WAIT_MANUAL", "RECOVERY_LIMIT"
            else:
                # 满足自动恢复条件才回队列。再次领取会取得新的执行代次，已确认的调用按账本回放。
                status, code = "QUEUED", None
            # 4. 释放本轮租约、记录恢复次数。执行时长只计到租约截止时，进程停机等待的时间不算。
            db.execute(
                """UPDATE run SET status=%s,last_error_code=%s,retry_count=retry_count+1,
                       version=version+1,worker_id=NULL,active_ms=active_ms+GREATEST(0,
                       (extract(epoch FROM (lease_expires_at-active_started_at))*1000)::bigint),
                       lease_expires_at=NULL,active_started_at=NULL,updated_at=now(),
                       finished_at=CASE WHEN %s IN ('FAILED','STALE') THEN now() ELSE NULL END
                   WHERE run_id=%s""",
                (status, code, status, run_id),
            )
            return 1

    def lock_execution(self, db, run):
        """参数: 当前事务、执行任务。返回: 拥有有效租约、单案授权和时间预算的锁定记录。"""
        # 在同一事务里同时锁定任务并核对领取者、代次、RUNNING 状态和租约。取消或转交后查不到行。
        row = db.execute(
            """SELECT * FROM run WHERE run_id=%s AND execution_epoch=%s AND worker_id=%s
               AND status='RUNNING' AND lease_expires_at>clock_timestamp() FOR UPDATE""",
            (run["run_id"], run["execution_epoch"], run["worker_id"]),
        ).fetchone()
        if not row:
            raise StoreError("LEASE_LOST", "当前 Worker 已无权继续执行", 409)
        # 持有租约说明现在由谁执行；单案授权另有自己的截止时间，过期后不能继续读取案件。
        now = datetime.now(UTC)
        if row["grant_expires_at"] <= now:
            raise StoreError("GRANT_EXPIRED", "本案执行授权已到期", 403)
        # 累加先前各轮执行时间和本次已用时间，防止反复恢复让同一任务绕开总时限。
        elapsed = (now - row["active_started_at"]).total_seconds() * 1000 + row["active_ms"]
        if elapsed >= row["max_active_ms"]:
            raise StoreError("RUN_TIMEOUT", "任务执行时间已用尽", 409)
        return row

    @database_io
    def start_call(
        self,
        run,
        kind,
        name,
        operation_id,
        expected_basis=None,
        reserve_tokens=0,
        tool_call_id=None,
    ):
        """参数: 执行任务、调用种类/名称、稳定操作号、依据、模型预估额度及工具引用号。

        返回: (尝试编号，已确认结果或 None)。只有返回 None 才表示本次获得首次外发资格。
        """
        run_id = run["run_id"]
        with self.connect() as db:
            # 1. 先取得本次执行权，再查同一个业务操作是否已有回执，避免 Worker 恢复时重复请求。
            row = self.lock_execution(db, run)
            old = db.execute(
                """SELECT * FROM attempt WHERE run_id=%s AND
                   (operation_id=%s OR logical_operation_id=%s) ORDER BY created_at DESC LIMIT 1""",
                (run_id, operation_id, operation_id),
            ).fetchone()
            if old:
                # 2. 相同编号只能复用相同工具/模型在相同依据下的结果，防止上一次的回答串入本轮。
                if old["kind"] != kind or old["name"] != name:
                    raise StoreError("OPERATION_CONFLICT", "同一操作编号对应了不同步骤", 409)
                if old["expected_basis_hash"] != expected_basis:
                    raise StoreError("BASIS_CHANGED", "原调用使用了不同的案件依据，无法回放", 409)
                if old["status"] == "SUCCEEDED":
                    attempt_id = old["attempt_id"]
                    cached = self.decrypt(
                        old["result_ciphertext"], f"{run_id}:attempt:{attempt_id}"
                    )
                    return attempt_id, cached
                # 上次明确因授权失败且已经取得更高代次授权，才能再发。保留上次被拒的回执。
                retry_authorized = (
                    old["status"] == "FAILED"
                    and old["grant_generation"] < row["grant_generation"]
                    and interrupted_status(old["error_code"], old["error_http_status"])
                    == "WAIT_AUTH"
                )
                if not retry_authorized:
                    raise StoreError("OUTCOME_UNKNOWN", "原调用不可重新外发，请检查调用回执", 409)
            # 续权后的重试有独立的实际调用号，又保留相同的业务操作号，以便区分两次尝试。
            physical_operation = (
                uuid5(operation_id, f"renew:{row['grant_generation']}") if old else operation_id
            )
            if expected_basis and expected_basis != row["basis_hash"]:
                raise StoreError("BASIS_CHANGED", "本次读取的事实依据已经改变", 409)
            # 3. 发送前先核算预算。模型可能产生 token 用量，要预占；只读工具按调用次数扣减名额。
            if kind == "MODEL":
                if (
                    reserve_tokens <= 0
                    or row["model_call_count"] >= row["max_model_calls"]
                    or row["used_tokens"] + row["reserved_tokens"] + reserve_tokens
                    > row["max_tokens"]
                ):
                    raise StoreError("MODEL_BUDGET_EXCEEDED", "模型调用次数或 token 额度不足", 409)
                db.execute(
                    """UPDATE run SET model_call_count=model_call_count+1,
                              reserved_tokens=reserved_tokens+%s WHERE run_id=%s""",
                    (reserve_tokens, run_id),
                )
            elif kind == "TOOL":
                if row["tool_call_count"] >= row["max_tool_calls"]:
                    raise StoreError("TOOL_BUDGET_EXCEEDED", "案件工具调用次数已用完", 409)
                db.execute(
                    "UPDATE run SET tool_call_count=tool_call_count+1 WHERE run_id=%s", (run_id,)
                )
            else:
                raise ValueError("调用种类应为 MODEL 或 TOOL")
            # 4. 额度和 SENT 记录在同一事务写入。提交后调用方才能发请求，中途停机也有记录可核查。
            attempt_id = uuid4()
            db.execute(
                """INSERT INTO attempt(attempt_id,run_id,operation_id,execution_epoch,kind,name,
                   tool_call_id,expected_basis_hash,status,reserved_tokens,grant_generation,logical_operation_id)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'SENT',%s,%s,%s)""",
                (
                    attempt_id,
                    run_id,
                    physical_operation,
                    run["execution_epoch"],
                    kind,
                    name,
                    tool_call_id,
                    expected_basis,
                    reserve_tokens,
                    row["grant_generation"],
                    operation_id,
                ),
            )
            return attempt_id, None

    @database_io
    def record_model_reply(
        self, run, attempt_id, payload, *, usage=None, provider_request_id=None, error_code=None
    ):
        """参数: 原外发任务、尝试、模型回执、用量、平台编号及格式错误。返回: 无，已单次结算。"""
        run_id = run["run_id"]
        usage = usage or {}
        with self.connect() as db:
            # 1. 平台回执可能迟于取消或授权失效。它证明这次已经发生的费用，不恢复执行权。
            db.execute("SELECT run_id FROM run WHERE run_id=%s FOR UPDATE", (run_id,))
            entry = db.execute(
                """SELECT * FROM attempt WHERE run_id=%s AND attempt_id=%s AND kind='MODEL'
                   AND execution_epoch=%s FOR UPDATE""",
                (run_id, attempt_id, run["execution_epoch"]),
            ).fetchone()
            if not entry:
                raise StoreError("ATTEMPT_NOT_FOUND", "无法定位本次模型外发", 409)
            # 2. 实际用量有时晚于正文。只释放一次预占，避免重复回调两次累计费用。
            total = usage.get("total_tokens")
            inputs, outputs = usage.get("input_tokens"), usage.get("output_tokens")
            # 有的平台提供总量，有的仅提供输入与输出。无有效总量时保留预占，避免低估本次用量。
            if type(inputs) is not int or inputs < 0:
                inputs = None
            if type(outputs) is not int or outputs < 0:
                outputs = None
            if type(total) is not int or total < 0:
                total = inputs + outputs if inputs is not None and outputs is not None else None
            if total is not None and entry["budget_settled_at"] is None:
                db.execute(
                    """UPDATE run SET used_tokens=used_tokens+%s,reserved_tokens=reserved_tokens-%s
                       WHERE run_id=%s""",
                    (total, entry["reserved_tokens"], run_id),
                )
                db.execute(
                    """UPDATE attempt SET total_tokens=%s,budget_settled_at=now()
                       WHERE attempt_id=%s""",
                    (total, attempt_id),
                )
            # 3. 第一次明确的回执定案。格式不合格仍然有费用，但该步骤必须标为 FAILED。
            db.execute(
                """UPDATE attempt SET input_tokens=COALESCE(input_tokens,%s),
                      output_tokens=COALESCE(output_tokens,%s),
                      provider_request_id=COALESCE(provider_request_id,%s)
                   WHERE attempt_id=%s""",
                (inputs, outputs, provider_request_id, attempt_id),
            )
            if entry["status"] in ("SENT", "UNKNOWN"):
                db.execute(
                    """UPDATE attempt SET status=%s,error_code=%s,result_ciphertext=%s,
                       completed_at=now() WHERE attempt_id=%s""",
                    (
                        "FAILED" if error_code else "SUCCEEDED",
                        error_code,
                        self.encrypt(payload, f"{run_id}:attempt:{attempt_id}"),
                        attempt_id,
                    ),
                )
        # 4. 完成账本事务后另行核验本 Worker 权限。迟到的回复能结算，却不能发布或打开新工具。
        with self.connect() as db:
            self.lock_execution(db, run)

    @database_io
    def save_tool_evidence(
        self, run, attempt_id, payload, *, storage_basis=None, material_binding=None
    ):
        """参数: 当前执行、工具尝试及已校验回执。返回: 无；工具成功和事实证据原子落库。"""
        run_id = run["run_id"]
        with self.connect() as db:
            # 1. 回执抵达时任务可能已取消。只能为仍持有执行权、本代次仍待回执的那一次工具调用存证。
            row = self.lock_execution(db, run)
            attempt = db.execute(
                """SELECT attempt_id FROM attempt WHERE run_id=%s AND attempt_id=%s
                   AND execution_epoch=%s AND kind='TOOL' AND status='SENT'""",
                (run_id, attempt_id, run["execution_epoch"]),
            ).fetchone()
            if not attempt:
                raise StoreError("ATTEMPT_CLOSED", "工具调用已结束或执行权已改变", 409)
            # 2. 首次取证保存案件摘要，后续工具必须读到同一摘要，避免混用退款变更前后的事实。
            basis = payload["basisHash"] if storage_basis is None else storage_basis
            if storage_basis is not None and row["profile"] != "MATERIAL_EXTRACT_V1":
                raise StoreError("BASIS_CHANGED", "仅材料双域任务允许使用组合依据存证", 409)
            if row["basis_hash"] and row["basis_hash"] != basis:
                raise StoreError("BASIS_CHANGED", "工具回执来自另一个版本的案件", 409)
            db.execute("UPDATE run SET basis_hash=%s WHERE run_id=%s", (basis, run_id))
            if material_binding is not None:
                # Java 原回执仍按原样入账；材料父任务的执行与证据仅绑定双域组合摘要。
                fixed = db.execute(
                    "SELECT binding_ciphertext FROM material_run WHERE run_id=%s FOR UPDATE",
                    (run_id,),
                ).fetchone()
                context = f"{run_id}:material-binding"
                if not fixed:
                    raise StoreError("MATERIAL_INPUT_REQUIRED", "没有已固定的材料输入", 409)
                if fixed["binding_ciphertext"] and (
                    self.decrypt(fixed["binding_ciphertext"], context) != material_binding
                ):
                    raise StoreError("MATERIAL_BASIS_CHANGED", "材料或单据依据已变化", 409)
                db.execute(
                    """UPDATE material_run SET binding_ciphertext=%s,material_basis_hash=%s,
                       reference_basis_hash=%s,composite_basis_hash=%s WHERE run_id=%s""",
                    (
                        self.encrypt(material_binding, context),
                        material_binding["materialBasisHash"],
                        material_binding["referenceBasisHash"],
                        basis,
                        run_id,
                    ),
                )
            for fact in payload["facts"]:
                # 3. 用来源记录、版本和字段生成证据号；不同工具读到本任务同一事实时共用引用。
                source = [fact["sourceKey"], str(fact["sourceVersion"]), fact["fieldPath"]]
                evidence_id = uuid5(run_id, json.dumps(source, ensure_ascii=False))
                content = {"value": fact["value"], "allowedUsages": fact["allowedUsages"]}
                context = f"{run_id}:evidence:{evidence_id}"
                created = db.execute(
                    """INSERT INTO evidence(evidence_id,run_id,tool_attempt_id,source_key,
                       source_version,field_path,basis_hash,value_ciphertext,observed_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT(run_id,source_key,source_version,field_path) DO NOTHING""",
                    (
                        evidence_id,
                        run_id,
                        attempt_id,
                        *source,
                        basis,
                        self.encrypt(content, context),
                        payload["observedAt"],
                    ),
                )
                # 重复读到某来源时再比对取值和允许用途。相同则复用；同版本出现矛盾就回滚整份回执。
                if created.rowcount == 0:
                    existing = db.execute(
                        "SELECT value_ciphertext FROM evidence WHERE evidence_id=%s",
                        (evidence_id,),
                    ).fetchone()
                    if self.decrypt(existing["value_ciphertext"], context) != content:
                        raise StoreError("EVIDENCE_CONFLICT", "同一版本事实出现矛盾值", 409)
            # 4. 所有证据均已核对并写入，才把这次调用标为成功，一起提交，防止出现有回执却无证据。
            db.execute(
                """UPDATE attempt SET status='SUCCEEDED',result_ciphertext=%s,completed_at=now()
                   WHERE attempt_id=%s""",
                (self.encrypt(payload, f"{run_id}:attempt:{attempt_id}"), attempt_id),
            )
        run["basis_hash"] = basis

    @database_io
    def fail_call(self, run, kind, attempt_id, code, uncertain, *, status_code=None):
        """参数: 任务、种类、尝试号、错误及结果未知标记、HTTP状态。返回: 无，保存错误账本。"""
        run_id = run["run_id"]
        with self.connect() as db:
            # 先锁任务再锁账本，顺序与回执结算、取消事务一致。迟到确认不授予任务发布权。
            db.execute("SELECT run_id FROM run WHERE run_id=%s FOR UPDATE", (run_id,))
            row = db.execute(
                """SELECT * FROM attempt WHERE run_id=%s AND attempt_id=%s AND kind=%s
                   AND execution_epoch=%s FOR UPDATE""",
                (run_id, attempt_id, kind, run["execution_epoch"]),
            ).fetchone()
            # 只接收本次发送或结果未知的尝试；已经确认过的失败/成功不会被迟到的错误改写。
            if not row or row["status"] not in ("SENT", "UNKNOWN"):
                return
            if not uncertain and kind == "MODEL" and row["budget_settled_at"] is None:
                # 平台明确拒绝、未产生推理：释放本次预占；HTTP 超时、5xx 仍保留全部预占。
                db.execute(
                    "UPDATE run SET reserved_tokens=reserved_tokens-%s WHERE run_id=%s",
                    (row["reserved_tokens"], run_id),
                )
                db.execute(
                    "UPDATE attempt SET budget_settled_at=now() WHERE attempt_id=%s", (attempt_id,)
                )
            # 明确失败记 FAILED，可按原因处理；结果不明记 UNKNOWN，恢复时必须先核实外部处理结果。
            db.execute(
                """UPDATE attempt SET status=%s,error_code=%s,error_http_status=%s,
                   completed_at=now()
                   WHERE attempt_id=%s""",
                ("UNKNOWN" if uncertain else "FAILED", code, status_code, attempt_id),
            )

    @database_io
    def publish(self, run, report, observed_at):
        """参数: 当前执行任务、经引用及 Java 依据校验的报告、校验时刻。返回: 无，原子发布。"""
        with self.connect() as db:
            # 1. 发布前再锁任务核对执行权。客服可能在模型思考期间取消；此时即使拿到回答也不能发布。
            row = self.lock_execution(db, run)
            # 2. 对照报告使用的案件摘要，并检查最终用量。依据改变或超出预算都不能把报告标为成功。
            if not row["basis_hash"] or row["basis_hash"] != run["basis_hash"]:
                raise StoreError("BASIS_CHANGED", "不能发布其他依据版本的报告", 409)
            if row["used_tokens"] + row["reserved_tokens"] > row["max_tokens"]:
                raise StoreError("MODEL_BUDGET_EXCEEDED", "实际模型用量已超出任务额度", 409)
            # 3. 同一事务写入加密报告、核验时间和 SUCCEEDED，再结束本轮租约，页面才能取到完整结果。
            db.execute(
                """UPDATE run SET status='SUCCEEDED',report_ciphertext=%s,report_observed_at=%s,
                   version=version+1,active_ms=active_ms+
                   (extract(epoch FROM (now()-active_started_at))*1000)::bigint,
                   active_started_at=NULL,lease_expires_at=NULL,updated_at=now(),finished_at=now()
                   WHERE run_id=%s""",
                (self.encrypt(report, f"{run['run_id']}:report"), observed_at, run["run_id"]),
            )

    @database_io
    def stop_execution(self, run, status, code):
        """参数: 本次领取的任务、等待或结束状态、脱敏错误码。返回: 无，仅当前持有租约者可停任务。"""
        if status not in {"WAIT_AUTH", "WAIT_MANUAL", "STALE", "FAILED"}:
            raise ValueError("无效的 Worker 异常状态")
        with self.connect() as db:
            # 只有当前仍在执行这笔任务的进程才能记录中断。如果取消或交接已先完成，保留当时的状态。
            row = db.execute(
                """SELECT run_id FROM run WHERE run_id=%s AND execution_epoch=%s
                                AND worker_id=%s AND status='RUNNING' AND lease_expires_at>now()
                                FOR UPDATE""",
                (run["run_id"], run["execution_epoch"], run["worker_id"]),
            ).fetchone()
            if not row:
                return
            # 网络等待被打断时，连“已收到错误回执”都不能假设。先核对账本再决定能否重发。
            db.execute(
                """UPDATE attempt SET status='UNKNOWN',error_code='OUTCOME_UNKNOWN',
                          completed_at=now() WHERE run_id=%s AND status='SENT'""",
                (run["run_id"],),
            )
            unknown = db.execute(
                "SELECT 1 FROM attempt WHERE run_id=%s AND status='UNKNOWN' LIMIT 1",
                (run["run_id"],),
            ).fetchone()
            # 任何一次外发结果不明，都优先转 WAIT_MANUAL；继续执行可能再次发起同一付费推理。
            if unknown:
                status = "WAIT_MANUAL"
                if code not in {"MODEL_OUTCOME_UNKNOWN", "TOOL_OUTCOME_UNKNOWN"}:
                    code = "OUTCOME_UNKNOWN"
            # 清理租约并累计运行时间。等待授权或人工处理时保留任务，失败或依据失效才记结束时间。
            db.execute(
                """UPDATE run SET status=%s,last_error_code=%s,version=version+1,
                          active_ms=active_ms+(extract(epoch FROM (now()-active_started_at))*1000)
                          ::bigint,lease_expires_at=NULL,active_started_at=NULL,updated_at=now(),
                          finished_at=CASE WHEN %s IN ('FAILED','STALE') THEN now() ELSE NULL END
                          WHERE run_id=%s""",
                (status, code, status, run["run_id"]),
            )

    @database_io
    def begin_control(
        self, identity, run_id, kind, request_id, expected_version, expected_generation=None
    ):
        """参数: 身份、任务、命令、编号、版本和授权代次。返回: 任务、回执、是否首次。"""
        if kind not in {"CANCEL", "REAUTHORIZE"}:
            raise ValueError("未知控制类型")
        with self.connect() as db:
            # 1. 锁住本人任务，先查原编号，再对新申请验版本，避免将重复确认误判为版本冲突。
            row = db.execute(
                """SELECT * FROM run WHERE run_id=%s AND tenant_id=%s AND company_id=%s
                   AND actor_id=%s FOR UPDATE""",
                (run_id, identity["tenantId"], identity["companyId"], identity["actorId"]),
            ).fetchone()
            if not row:
                raise StoreError("RUN_NOT_FOUND", "未找到本人原调查", 404)
            old = db.execute(
                "SELECT * FROM control_command WHERE request_id=%s", (request_id,)
            ).fetchone()
            if old:
                if (
                    old["run_id"] != run_id
                    or old["kind"] != kind
                    or old["expected_version"] != expected_version
                ):
                    raise StoreError("IDEMPOTENCY_CONFLICT", "该编号已用于不同的控制请求", 409)
                return row, old, False
            # 页面新发起的操作要基于当前任务版本；版本不同表示期间已有进展，先刷新再决定是否操作。
            if row["version"] != expected_version:
                raise StoreError("VERSION_CONFLICT", "原调查状态已更新，请刷新", 409)

            # 2. 续权只对等待授权的原任务有效，不能用它重新发送结果未知的收费请求。
            if kind == "REAUTHORIZE":
                if row["status"] != "WAIT_AUTH":
                    raise StoreError("CONTINUE_NOT_ALLOWED", "只有等待本人授权的任务才能继续", 409)
                versions = workflow_versions(row["profile"])
                if (row["graph_version"], row["prompt_version"]) != versions:
                    raise StoreError("RUNTIME_CHANGED", "请按当前版本另开调查", 409)
                # 查模型和工具账本；任一调用还在等待回执或结果未明时，续权并不能消除重复外发的风险。
                pending = db.execute(
                    "SELECT 1 FROM attempt WHERE run_id=%s "
                    "AND status IN ('SENT','UNKNOWN') LIMIT 1",
                    (run_id,),
                ).fetchone()
                if pending:
                    raise StoreError("OUTCOME_UNKNOWN", "须先核对原调用回执", 409)
                # 以 Java 核实的代次续权，低于本地已记录的代次要重新核实。零代指从未取得首授。
                if expected_generation is None or expected_generation < row["grant_generation"]:
                    raise StoreError("GRANT_GENERATION_MISMATCH", "授权代次需要重新核对", 409)
                if expected_generation == 0:
                    # 从零代重来须证明首授已失败，并且尚无授权密文、执行代次、取证依据或模型调用。
                    first_receipt = db.execute(
                        "SELECT status FROM command_receipt WHERE run_id=%s", (run_id,)
                    ).fetchone()
                    if (
                        not first_receipt
                        or first_receipt["status"] != "FAILED"
                        or row["grant_ciphertext"] is not None
                        or row["execution_epoch"]
                        or row["basis_hash"]
                        or row["model_call_count"]
                    ):
                        raise StoreError("AUTHORIZATION_STATE_UNKNOWN", "无法安全从第零代续权", 409)

            # 3. 登记操作后才能发请求。相同任务的未决续权只能有一个。
            terminal = row["status"] in {"STALE", "FAILED", "SUCCEEDED", "WAIT_MANUAL", "CANCELLED"}
            # 已结束或等人工的任务无需再停执行；仍登记“取消”回执，页面重试时能确认这次点击的结果。
            cmd_status = "SUCCEEDED" if kind == "CANCEL" and terminal else "PENDING"
            cmd = db.execute(
                """INSERT INTO control_command(request_id,run_id,kind,expected_version,
                      expected_generation,status,completed_at)
                   VALUES(%s,%s,%s,%s,%s,%s,CASE WHEN %s='SUCCEEDED' THEN now() ELSE NULL END)
                   ON CONFLICT DO NOTHING RETURNING *""",
                (
                    request_id,
                    run_id,
                    kind,
                    expected_version,
                    expected_generation,
                    cmd_status,
                    cmd_status,
                ),
            ).fetchone()
            if not cmd:
                raise StoreError("CONTROL_COMMAND_CONFLICT", "已有待核实命令，请使用其原编号", 409)
            if cmd_status == "SUCCEEDED":
                return row, cmd, True
            if kind == "CANCEL":
                # 4. 取消时递增执行代次，清空领取者和租约。当时正在处理这笔任务的进程将无法发布。
                # 此刻本地已收回执行权，Java 的单案授权仍要核实撤销，所以页面先显示“取消处理中”。
                row = db.execute(
                    """UPDATE run SET status='CANCEL_PENDING',execution_epoch=execution_epoch+1,
                       active_ms=active_ms+COALESCE((extract(epoch FROM
                       (now()-active_started_at))*1000)::bigint,0),worker_id=NULL,
                       lease_expires_at=NULL,active_started_at=NULL,cleanup_after=now(),
                       version=version+1,updated_at=now() WHERE run_id=%s RETURNING *""",
                    (run_id,),
                ).fetchone()
                # 已发送的调用不能靠本地取消来证明没发生；暂记 UNKNOWN，仍能对照其回执核算费用。
                db.execute(
                    """UPDATE attempt SET status='UNKNOWN',error_code='CANCEL_REQUESTED',
                          completed_at=now()
                       WHERE run_id=%s AND status='SENT'""",
                    (run_id,),
                )
            else:
                # 续权先记录申请、推进页面版本；等 Java 返回新的有效授权后才具备重新排队的条件。
                row = db.execute(
                    "UPDATE run SET version=version+1,updated_at=now() WHERE run_id=%s RETURNING *",
                    (run_id,),
                ).fetchone()
            return row, cmd, True

    @database_io
    def finish_control(
        self,
        run_id,
        request_id,
        *,
        grant=None,
        error_code=None,
        uncertain=False,
        revoked_generation=None,
    ):
        """参数: 原任务、命令号、续权回执或错误、已撤代次。返回: 当前任务和确切的命令结果。"""
        with self.connect() as db:
            # 1. 同时锁住任务与原申请，只处理尚未定案的回执；页面重试已完成的操作直接得到原结果。
            row = db.execute("SELECT * FROM run WHERE run_id=%s FOR UPDATE", (run_id,)).fetchone()
            cmd = db.execute(
                "SELECT * FROM control_command WHERE run_id=%s AND request_id=%s FOR UPDATE",
                (run_id, request_id),
            ).fetchone()
            if not row or not cmd:
                raise StoreError("CONTROL_NOT_FOUND", "未找到原控制命令", 404)
            if cmd["status"] in {"SUCCEEDED", "FAILED"}:
                return row, cmd
            status = "UNKNOWN" if uncertain else ("FAILED" if error_code else "SUCCEEDED")
            if status == "SUCCEEDED" and cmd["kind"] == "REAUTHORIZE":
                # 2. 续权回执必须是本次所申请的下一代，防止把另一代授权用于恢复当前案件。
                if not grant or grant.get("generation") != cmd["expected_generation"] + 1:
                    raise StoreError("GRANT_GENERATION_MISMATCH", "续权回执代次不匹配", 502)
                if row["status"] not in {"WAIT_AUTH", "CANCEL_PENDING"}:
                    raise StoreError("CONTROL_STATE_CHANGED", "原调查状态不接受续权回执", 409)
                # 已签发的授权也可能在回执抵达前到期。核对 ACTIVE 和截止时间后才决定是否排队。
                expires = datetime.fromisoformat(grant["expiresAt"])
                active = (
                    grant.get("status") == "ACTIVE"
                    and expires.tzinfo
                    and expires > datetime.now(UTC)
                )
                # 正在取消时，保存授权供撤销；等待续权时，有效才回队列，到期则继续等本人处理。
                new_status = (
                    row["status"]
                    if row["status"] == "CANCEL_PENDING"
                    else ("QUEUED" if active else "WAIT_AUTH")
                )
                row = db.execute(
                    """UPDATE run SET status=%s,grant_ciphertext=%s,grant_generation=%s,
                       grant_expires_at=%s,updated_at=now(),version=version+1,
                       last_error_code=%s WHERE run_id=%s RETURNING *""",
                    (
                        new_status,
                        self.encrypt(grant, f"{run_id}:grant"),
                        grant["generation"],
                        expires,
                        None if active else "GRANT_EXPIRED",
                        run_id,
                    ),
                ).fetchone()
                if not active:
                    status, error_code = "FAILED", "GRANT_EXPIRED"
            elif status == "SUCCEEDED" and cmd["kind"] == "CANCEL":
                # 3. 撤权时可能另有续权在途。核清所有申请，且已撤代次与当前一致，才完成取消。
                unconfirmed = db.execute(
                    """SELECT 1 FROM command_receipt WHERE run_id=%s
                       AND status IN ('PENDING','UNKNOWN')
                       UNION ALL SELECT 1 FROM control_command WHERE run_id=%s
                       AND kind='REAUTHORIZE'
                       AND status IN ('PENDING','UNKNOWN') LIMIT 1""",
                    (run_id, run_id),
                ).fetchone()
                if unconfirmed or revoked_generation != row["grant_generation"]:
                    return row, cmd
                row = db.execute(
                    """UPDATE run SET status='CANCELLED',cleanup_after=NULL,updated_at=now(),
                       finished_at=now(),version=version+1,last_error_code=NULL
                       WHERE run_id=%s AND status='CANCEL_PENDING' RETURNING *""",
                    (run_id,),
                ).fetchone()
                if not row:
                    raise StoreError("CONTROL_STATE_CHANGED", "原调查已离开取消流程", 409)
            # 4. 任务和命令一并提交。结果不确定的命令保留待查状态，明确成功或失败才写入完成时间。
            cmd = db.execute(
                """UPDATE control_command SET status=%s,error_code=%s,
                   completed_at=CASE WHEN %s IN ('SUCCEEDED','FAILED') THEN now() ELSE NULL END
                   WHERE request_id=%s RETURNING *""",
                (status, error_code, status, request_id),
            ).fetchone()
            return row, cmd

    @database_io
    def authorization_info(self, run_id):
        """参数: 已核实归属或 Worker 领取的任务号。返回: 首授状态、最新授权、未决的续权记录。"""
        with self.connect() as db:
            # 同时找首授处理结果与最近一次已保存的授权：可能尚未签发，也可能已经签发、等待撤销。
            row = db.execute(
                """SELECT r.grant_ciphertext,c.status FROM run r JOIN command_receipt c
                   ON r.run_id=c.run_id WHERE r.run_id=%s""",
                (run_id,),
            ).fetchone()
            if not row:
                raise StoreError("RUN_NOT_FOUND", "找不到授权申请", 404)
            # 续权按申请顺序查回待确认回执，避免遗漏一份已经签发但尚未写回本地的授权。
            renewals = db.execute(
                """SELECT * FROM control_command WHERE run_id=%s AND kind='REAUTHORIZE'
                   AND status IN ('PENDING','UNKNOWN') ORDER BY created_at""",
                (run_id,),
            ).fetchall()
        grant = (
            self.decrypt(row["grant_ciphertext"], f"{run_id}:grant")
            if row["grant_ciphertext"]
            else None
        )
        return {"createStatus": row["status"], "grant": grant, "renewals": renewals}

    @database_io
    def control_history(self, run_id):
        """参数: 已核实归属的任务号。返回: 此任务的控制回执，含原请求编号与新调查编号。"""
        # 按申请顺序列出同一任务的命令，服务层据原编号处理重试，客服也能看到每次操作的结果。
        with self.connect() as db:
            return db.execute(
                "SELECT * FROM control_command WHERE run_id=%s ORDER BY created_at,request_id",
                (run_id,),
            ).fetchall()

    @database_io
    def pending_cancel(self):
        """参数: 无。返回: 本轮应重新向 Java 核实撤权的一个任务；延时后才再次查询同一笔。"""
        with self.connect() as db:
            # 每轮挑一笔到期的撤权复查任务，并把下次复查推迟五秒。其他 Worker 跳过已锁定的行。
            return db.execute(
                """WITH next_job AS (SELECT run_id FROM run WHERE status='CANCEL_PENDING'
                      AND cleanup_after<=now() ORDER BY cleanup_after
                      LIMIT 1 FOR UPDATE SKIP LOCKED)
                   UPDATE run SET cleanup_after=now()+interval '5 seconds' FROM next_job
                   WHERE run.run_id=next_job.run_id RETURNING run.*"""
            ).fetchone()
