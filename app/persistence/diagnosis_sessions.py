"""辅助诊断会话两张表的直接SQL：短事务登记一轮，网络调用在事务外，最后一次性保存结果。

store是既有任务存储的连接配置与AES对象，只复用dsn/encrypt/decrypt，不调用其旧任务方法。
这里没有Worker、装饰器或通用Repository；每个函数只完成一种明确的数据库操作。
"""

import re
from datetime import UTC, datetime
from uuid import UUID, uuid4, uuid5

import psycopg
from psycopg.rows import dict_row

from app.errors import AppError
from app.jobs.store import fingerprint


def question_key(text: str) -> str:
    """参数: 已核验的原文问句。返回: 去空白及标点后的确定摘要，只做原句判重，不冒充语义识别。"""
    normalized = re.sub(r"[\W_]+", "", text).casefold()
    return fingerprint(normalized)


async def reserve_turn(store, identity, payload, session_id, timeout_seconds):
    """参数: 存储、可信身份、固定输入、可选会话号、有限时长。返回: 会话行、本轮行、是否首次受理。

    唯一约束处理首次重发；后续行锁检查版本和问题号。返回后事务已提交，不持锁等待模型。
    """
    scope = tuple(identity[key] for key in ("tenantId", "companyId", "actorId"))
    request_hash = fingerprint(payload)
    async with await psycopg.AsyncConnection.connect(store.dsn, row_factory=dict_row) as db:
        # 1、首次请求按本人+requestId唯一。重复请求只找到原会话，不新建第二份收费排查。
        if session_id is None:
            new_id = str(uuid4())
            await db.execute(
                """INSERT INTO ai16_diagnosis.session
                (session_id,tenant_id,company_id,actor_id,case_id,request_id,request_hash,note_ciphertext,status)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'PROCESSING')
                ON CONFLICT(tenant_id,company_id,actor_id,request_id) DO NOTHING""",
                (
                    new_id,
                    *scope,
                    payload["caseId"],
                    payload["requestId"],
                    request_hash,
                    store.encrypt(payload["symptomNote"], new_id + ":note"),
                ),
            )
            row = await (
                await db.execute(
                    """SELECT * FROM ai16_diagnosis.session WHERE tenant_id=%s AND company_id=%s
                AND actor_id=%s AND request_id=%s FOR UPDATE""",
                    (*scope, payload["requestId"]),
                )
            ).fetchone()
            session_id = str(row["session_id"])
            if row["request_hash"] != request_hash:
                raise AppError("REQUEST_CONFLICT", "原请求编号对应了不同的首次排查内容", 409)
        else:
            row = await (
                await db.execute(
                    """SELECT * FROM ai16_diagnosis.session WHERE tenant_id=%s AND company_id=%s
                AND actor_id=%s AND session_id=%s FOR UPDATE""",
                    (*scope, session_id),
                )
            ).fetchone()
            if row is None:
                raise AppError("DIAGNOSIS_NOT_FOUND", "当前身份没有这份诊断会话", 404)
        # 2、同一反馈重试先对照原输入，再返回原轮次；不能因版本已增加而误认为应该再执行一次。
        prior = await (
            await db.execute(
                "SELECT * FROM ai16_diagnosis.turn WHERE session_id=%s AND request_id=%s",
                (session_id, payload["requestId"]),
            )
        ).fetchone()
        if prior is not None:
            if prior["request_hash"] != request_hash:
                raise AppError("REQUEST_CONFLICT", "同一反馈编号不能修改回答、问题或版本", 409)
            return row, prior, False
        # 3、续轮必须回答最新待答问题。两页同时提交，只有先拿锁且状态匹配的请求能继续。
        previous = await (
            await db.execute(
                """SELECT * FROM ai16_diagnosis.turn WHERE session_id=%s
                ORDER BY turn_no DESC LIMIT 1""",
                (session_id,),
            )
        ).fetchone()
        turn_no = 1
        feedback = None
        if previous is not None:
            if row["status"] != "WAITING_FEEDBACK":
                raise AppError("DIAGNOSIS_NOT_WAITING", "当前会话不在等待反馈状态，请先刷新", 409)
            if payload.get("expectedVersion") != row["version"]:
                raise AppError(
                    "VERSION_CONFLICT", "另一操作已经更新会话，请刷新后核对最新问题", 409
                )
            if payload.get("questionId") != str(previous["question_id"]):
                raise AppError("QUESTION_CHANGED", "这条反馈不是回答当前最新问题", 409)
            turn_no = previous["turn_no"] + 1
            if turn_no > 4:
                raise AppError("DIAGNOSIS_ROUND_LIMIT", "已到本次排查上限，请转人工", 409)
            feedback = {key: payload[key] for key in ("questionId", "answerStatus", "answer")}
            feedback["confirmedAt"] = datetime.now(UTC).isoformat()
        # 4、先登记本轮，再释放事务；真实输入用AES加密，JWT不在payload中，也不进入数据库。
        turn_id, run_id = str(uuid4()), str(uuid4())
        saved_feedback = store.encrypt(feedback, turn_id + ":feedback") if feedback else None
        turn = await (
            await db.execute(
                """INSERT INTO ai16_diagnosis.turn
            (turn_id,session_id,turn_no,request_id,request_hash,run_id,status,feedback_ciphertext,deadline_at)
            VALUES(%s,%s,%s,%s,%s,%s,'RUNNING',%s,now()+(%s * interval '1 second')) RETURNING *""",
                (
                    turn_id,
                    session_id,
                    turn_no,
                    payload["requestId"],
                    request_hash,
                    run_id,
                    saved_feedback,
                    timeout_seconds + 30,
                ),
            )
        ).fetchone()
        await db.execute(
            """UPDATE ai16_diagnosis.session SET status='PROCESSING',updated_at=now()
            WHERE session_id=%s""",
            (session_id,),
        )
        row["status"] = "PROCESSING"
        return row, turn, True


async def load_session(store, identity, *, session_id=None, request_id=None):
    """参数: 本人范围和会话号或首请求号。返回: 元数据与原始轮次行；此处尚不解密或放行历史正文。"""
    scope = tuple(identity[key] for key in ("tenantId", "companyId", "actorId"))
    async with await psycopg.AsyncConnection.connect(store.dsn, row_factory=dict_row) as db:
        row = await (
            await db.execute(
                """SELECT * FROM ai16_diagnosis.session
                WHERE tenant_id=%s AND company_id=%s AND actor_id=%s
            AND (session_id=%s OR request_id=%s) FOR UPDATE""",
                (*scope, session_id, request_id),
            )
        ).fetchone()
        if row is None:
            raise AppError("DIAGNOSIS_NOT_FOUND", "当前身份没有这份诊断会话", 404)
        # 查询时收敛进程突然退出留下的执行状态；只标UNKNOWN，绝不把超时轮重新自动执行。
        expired = await (
            await db.execute(
                """UPDATE ai16_diagnosis.turn
            SET status='UNKNOWN',error_code='DIAGNOSIS_OUTCOME_UNKNOWN',finished_at=now()
            WHERE session_id=%s AND status='RUNNING' AND deadline_at < now() RETURNING turn_id""",
                (row["session_id"],),
            )
        ).fetchone()
        if expired:
            row = await (
                await db.execute(
                    """UPDATE ai16_diagnosis.session
                SET status='UNKNOWN',stop_reason='OUTCOME_UNKNOWN',
                version=version+1,updated_at=now()
                WHERE session_id=%s RETURNING *""",
                    (row["session_id"],),
                )
            ).fetchone()
        turns = await (
            await db.execute(
                "SELECT * FROM ai16_diagnosis.turn WHERE session_id=%s ORDER BY turn_no",
                (row["session_id"],),
            )
        ).fetchall()
        return row, turns


def read_turns(store, turns):
    """参数: 已限定本人且随后还需Java核验的轮次行。

    返回: 解密结构化历史；此函数不代表已允许外发页面。
    """
    history = []
    for row in turns:
        key = str(row["turn_id"])
        history.append(
            {
                "turnNo": row["turn_no"],
                "status": row["status"],
                "runId": str(row["run_id"]),
                "questionId": str(row["question_id"]) if row["question_id"] else None,
                "feedback": store.decrypt(row["feedback_ciphertext"], key + ":feedback")
                if row["feedback_ciphertext"]
                else None,
                "result": store.decrypt(row["result_ciphertext"], key + ":result")
                if row["result_ciphertext"]
                else None,
                "audit": store.decrypt(row["audit_ciphertext"], key + ":audit")
                if row["audit_ciphertext"]
                else None,
                "errorCode": row["error_code"],
            }
        )
    return history


async def finish_turn(store, row, turn, result, audit):
    """参数: 原会话/轮次、核验报告和依据定位。返回: 无；本轮报告和会话版本在同一短事务提交。"""
    session_id, turn_id = str(row["session_id"]), str(turn["turn_id"])
    question = result["report"]["nextQuestion"]
    question_id = str(uuid5(UUID(session_id), question_key(question["text"]))) if question else None
    status = (
        "WAITING_FEEDBACK"
        if question and result["status"] == "NEEDS_INFORMATION"
        else result["status"]
    )
    async with await psycopg.AsyncConnection.connect(store.dsn, row_factory=dict_row) as db:
        # 固定锁顺序session再turn，与受理/查询相同。执行过期或已被收敛后禁止迟到结果覆盖。
        await db.execute(
            "SELECT session_id FROM ai16_diagnosis.session WHERE session_id=%s FOR UPDATE",
            (session_id,),
        )
        saved = await (
            await db.execute(
                """UPDATE ai16_diagnosis.turn
            SET status='SUCCEEDED',question_id=%s,result_ciphertext=%s,
            audit_ciphertext=%s,finished_at=now() WHERE turn_id=%s AND status='RUNNING'
            AND deadline_at >= now() RETURNING turn_id""",
                (
                    question_id,
                    store.encrypt(result, turn_id + ":result"),
                    store.encrypt(audit, turn_id + ":audit"),
                    turn_id,
                ),
            )
        ).fetchone()
        if saved is None:
            raise AppError(
                "DIAGNOSIS_OUTCOME_UNKNOWN", "本轮已经超出有效执行时间，迟到结果不再发布", 409
            )
        await db.execute(
            """UPDATE ai16_diagnosis.session SET status=%s,version=version+1,
            basis_hash=COALESCE(basis_hash,%s),knowledge_scope_hash=COALESCE(knowledge_scope_hash,%s),
            stop_reason=%s,updated_at=now() WHERE session_id=%s""",
            (
                status,
                audit["basisHash"],
                audit.get("knowledgeScopeHash"),
                result.get("stopReason"),
                session_id,
            ),
        )


async def stop_turn(store, row, turn, code, *, unknown=False):
    """参数: 原会话/轮次、安全错误码、是否回执未明。返回: 无；明确留痕，不自动重发付费请求。"""
    status = "UNKNOWN" if unknown else "FAILED"
    session_status = "STALE" if code in {"BASIS_CHANGED", "KNOWLEDGE_SCOPE_CHANGED"} else status
    reason = "OUTCOME_UNKNOWN" if unknown else "EXECUTION_FAILED"
    if session_status == "STALE":
        reason = "BASIS_CHANGED"
    async with await psycopg.AsyncConnection.connect(store.dsn, row_factory=dict_row) as db:
        await db.execute(
            "SELECT session_id FROM ai16_diagnosis.session WHERE session_id=%s FOR UPDATE",
            (row["session_id"],),
        )
        changed = await (
            await db.execute(
                """UPDATE ai16_diagnosis.turn SET status=%s,error_code=%s,finished_at=now()
            WHERE turn_id=%s AND status='RUNNING' RETURNING turn_id""",
                (status, code, turn["turn_id"]),
            )
        ).fetchone()
        if changed:
            await db.execute(
                """UPDATE ai16_diagnosis.session SET status=%s,stop_reason=%s,
                version=version+1,updated_at=now()
                WHERE session_id=%s""",
                (session_status, reason, row["session_id"]),
            )


async def list_sessions(store, identity, case_id):
    """参数: 当前可信身份与案件号。返回: 最近20份会话元数据，不解密反馈、报告或原文。"""
    scope = tuple(identity[key] for key in ("tenantId", "companyId", "actorId"))
    async with await psycopg.AsyncConnection.connect(store.dsn, row_factory=dict_row) as db:
        rows = await (
            await db.execute(
                """SELECT * FROM ai16_diagnosis.session
            WHERE tenant_id=%s AND company_id=%s AND actor_id=%s
            AND case_id=%s ORDER BY created_at DESC LIMIT 20""",
                (*scope, case_id),
            )
        ).fetchall()
    return [session_header(row) for row in rows]


def session_header(row):
    """参数: 一份已限定范围的会话行。返回: 页面元数据，密文/凭据/内部摘要不直接返回。"""
    return {
        "sessionId": str(row["session_id"]),
        "caseId": row["case_id"],
        "requestId": str(row["request_id"]),
        "version": row["version"],
        "status": row["status"],
        "stopReason": row.get("stop_reason"),
        "createdAt": row["created_at"].isoformat(),
        "updatedAt": row["updated_at"].isoformat(),
    }


async def finish_handoff(store, identity, session_id, payload):
    """参数: 已核权本人、会话号与主动结束输入。返回: 无；短事务保存决定，不改任何历史轮次。

    FOR UPDATE是PostgreSQL行锁。两个页面同时提交时排队检查，只有最新版本能改变状态。
    """
    scope = tuple(identity[key] for key in ("tenantId", "companyId", "actorId"))
    async with await psycopg.AsyncConnection.connect(store.dsn, row_factory=dict_row) as db:
        # 1、用IAM身份限定查询，不能仅拿一个浏览器传来的会话编号就结束其他员工的排查。
        row = await (
            await db.execute(
                """SELECT * FROM ai16_diagnosis.session WHERE tenant_id=%s AND company_id=%s
            AND actor_id=%s AND session_id=%s FOR UPDATE""",
                (*scope, session_id),
            )
        ).fetchone()
        if row is None:
            raise AppError("DIAGNOSIS_NOT_FOUND", "当前身份没有这份诊断会话", 404)
        # 2、同请求重发只返回原决定；先查幂等，再查版本，避免回执丢失后原版本已失效。
        digest = fingerprint(payload)
        if row["handoff_ciphertext"]:
            saved = store.decrypt(row["handoff_ciphertext"], session_id + ":handoff")
            if saved["requestId"] != payload["requestId"]:
                raise AppError(
                    "DIAGNOSIS_ALREADY_STOPPED", "本会话已结束自动排查，请查看交接摘要", 409
                )
            if saved["requestHash"] != digest:
                raise AppError("REQUEST_CONFLICT", "原结束申请编号不能对应另一份理由或版本", 409)
            return
        # 3、只在等待反馈时停止。处理中可能已有模型请求，不能把未明执行伪装成安全结束。
        if row["status"] != "WAITING_FEEDBACK":
            raise AppError("DIAGNOSIS_NOT_WAITING", "仅等待药店反馈的会话可以主动结束，请刷新", 409)
        if payload["expectedVersion"] != row["version"]:
            raise AppError("VERSION_CONFLICT", "会话已有新操作，请刷新后核对再结束", 409)
        # 4、只更新会话头。原因属于客服决定，不冒充药店反馈，也不覆盖上一轮AI报告。
        saved = {**payload, "requestHash": digest, "confirmedAt": datetime.now(UTC).isoformat()}
        await db.execute(
            """UPDATE ai16_diagnosis.session SET status='NEEDS_MANUAL',
            stop_reason='STAFF_REQUESTED',handoff_ciphertext=%s,version=version+1,updated_at=now()
            WHERE session_id=%s""",
            (store.encrypt(saved, session_id + ":handoff"), session_id),
        )
