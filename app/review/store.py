"""人工底稿短事务：本人范围、命令回执、版本锁和加密历史按顺序处理。"""

import hashlib
import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

from app.errors import AppError
from app.persistence.store import database_io
from app.review import rules


@database_io
def find_open_receipt(store, identity, run_id, request_id):
    """参数: 原Store、可信身份、起始任务及请求号。返回: 已打开底稿当前的安全回执或None。"""
    run_id, request_id = uuid_text(run_id), uuid_text(request_id)
    with store.connect() as db:
        row = db.execute(
            """SELECT * FROM review_workbook WHERE tenant_id=%s AND company_id=%s
            AND actor_id=%s AND open_request_id=%s""",
            (*scope(identity), request_id),
        ).fetchone()
    if row is None:
        return None
    if str(row["root_run_id"]) != run_id:
        raise AppError("IDEMPOTENCY_CONFLICT", "打开编号已经用于另一个材料任务", 409)
    return metadata(row, request_id, True)


@database_io
def open_workbook(store, identity, run, request_id):
    """参数: 原Store、可信身份、已复验成功材料任务和请求号。返回: 安全开单回执。"""
    # 1. 业务身份来自IAM，原报告来自材料服务；这里只保存固定关联和独立人工状态。
    check_run_scope(identity, run)
    request_id, run_id = uuid_text(request_id), uuid_text(run["run_id"])
    fingerprint = request_hash("OPEN", {"runId": run_id})
    workbook_id, at = str(uuid4()), datetime.now(UTC).isoformat()
    state = rules.initial_state(workbook_id, run, at)
    with store.connect() as db:
        # 2. 同本人同请求并发打开时，唯一约束只允许一份头和第一版密文提交。
        row = db.execute(
            """INSERT INTO review_workbook
            (workbook_id,tenant_id,company_id,actor_id,case_id,root_run_id,current_run_id,
             workbook_version,status,open_request_id,open_request_hash)
            VALUES (%s,%s,%s,%s,%s,%s,%s,1,'REVIEWING',%s,%s)
            ON CONFLICT(tenant_id,company_id,actor_id,open_request_id) DO NOTHING RETURNING *""",
            (
                workbook_id,
                *scope(identity),
                str(run["case_id"]),
                run_id,
                run_id,
                request_id,
                fingerprint,
            ),
        ).fetchone()
        if row is not None:
            state = with_metadata(state, row)
            db.execute(
                """INSERT INTO review_revision
                (workbook_id,workbook_version,request_id,request_hash,action,status,
                 current_run_id,state_ciphertext,actor_id)
                VALUES (%s,1,%s,%s,'OPEN','REVIEWING',%s,%s,%s)""",
                (
                    workbook_id,
                    request_id,
                    fingerprint,
                    run_id,
                    store.encrypt(state, f"{workbook_id}:review:1"),
                    identity["actorId"],
                ),
            )
            return metadata(row, request_id, False)
        # 3. 重复打开允许返回原底稿当前版本，但绝不借旧回执返回材料或人工正文。
        row = db.execute(
            """SELECT * FROM review_workbook WHERE tenant_id=%s AND company_id=%s
            AND actor_id=%s AND open_request_id=%s""",
            (*scope(identity), request_id),
        ).fetchone()
        if row["open_request_hash"] != fingerprint:
            raise AppError("IDEMPOTENCY_CONFLICT", "打开编号已经用于另一个材料任务", 409)
        return metadata(row, request_id, True)


@database_io
def get_workbook(store, identity, workbook_id):
    """参数: 原Store、可信身份及底稿号。返回: 本人当前内部状态；服务层仍须复验正文查看权。"""
    with store.connect() as db:
        row = db.execute(
            """SELECT w.*,r.state_ciphertext FROM review_workbook w JOIN review_revision r
            ON r.workbook_id=w.workbook_id AND r.workbook_version=w.workbook_version
            WHERE w.tenant_id=%s AND w.company_id=%s AND w.actor_id=%s AND w.workbook_id=%s""",
            (*scope(identity), uuid_text(workbook_id)),
        ).fetchone()
    if row is None:
        raise AppError("WORKBOOK_NOT_FOUND", "当前本人范围没有这份底稿", 404)
    state = store.decrypt(
        row["state_ciphertext"], f"{row['workbook_id']}:review:{row['workbook_version']}"
    )
    return with_metadata(state, row)


@database_io
def find_receipt(store, identity, workbook_id, action, body):
    """参数: 原Store、本人、底稿、动作及完整请求。返回: 不解密正文的已提交回执或None。"""
    workbook_id = uuid_text(workbook_id)
    action, request_id, fingerprint = checked_request(action, body)
    with store.connect() as db:
        owner = db.execute(
            """SELECT workbook_id FROM review_workbook WHERE tenant_id=%s AND company_id=%s
            AND actor_id=%s AND workbook_id=%s""",
            (*scope(identity), workbook_id),
        ).fetchone()
        if owner is None:
            raise AppError("WORKBOOK_NOT_FOUND", "当前本人范围没有这份底稿", 404)
        row = read_receipt(db, workbook_id, request_id)
    return replay(row, action, fingerprint, request_id)


@database_io
def apply_change(store, identity, workbook_id, action, body, report, new_run=None):
    """参数: 原Store、本人、动作和已复验输入。返回: 已提交安全回执；事务内没有网络调用。"""
    workbook_id = uuid_text(workbook_id)
    action, request_id, fingerprint = checked_request(action, body)
    with store.connect() as db:
        # 1. 先锁本人底稿，再查原命令。成功重试先返回回执，不受后来的版本或完成状态影响。
        row = db.execute(
            """SELECT * FROM review_workbook WHERE tenant_id=%s AND company_id=%s
            AND actor_id=%s AND workbook_id=%s FOR UPDATE""",
            (*scope(identity), workbook_id),
        ).fetchone()
        if row is None:
            raise AppError("WORKBOOK_NOT_FOUND", "当前本人范围没有这份底稿", 404)
        old = replay(read_receipt(db, workbook_id, request_id), action, fingerprint, request_id)
        if old is not None:
            return old
        if type(body.get("expectedVersion")) is not int or (
            body["expectedVersion"] != row["workbook_version"]
        ):
            raise AppError("WORKBOOK_VERSION_CHANGED", "底稿已变化，请刷新后提交", 409)
        # 2. 只读取当前指针对应的快照，纯规则在副本上追加记录，不覆盖原材料报告。
        revision = db.execute(
            """SELECT state_ciphertext FROM review_revision
            WHERE workbook_id=%s AND workbook_version=%s""",
            (workbook_id, row["workbook_version"]),
        ).fetchone()
        state = with_metadata(
            store.decrypt(
                revision["state_ciphertext"], f"{workbook_id}:review:{row['workbook_version']}"
            ),
            row,
        )
        if new_run is not None:
            check_run_scope(identity, new_run)
        at = datetime.now(UTC).isoformat()
        changed = rules.apply_action(
            state, action.lower(), body, report, identity["actorId"], at, new_run
        )
        next_version = row["workbook_version"] + 1
        # 3. 先追加密文版本和安全回执，再推进头；任一个写入失败都回滚这一整个短事务。
        db.execute(
            """INSERT INTO review_revision
            (workbook_id,workbook_version,request_id,request_hash,action,status,current_run_id,
             state_ciphertext,actor_id,created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                workbook_id,
                next_version,
                request_id,
                fingerprint,
                action,
                changed["status"],
                changed["currentRunId"],
                store.encrypt(changed, f"{workbook_id}:review:{next_version}"),
                identity["actorId"],
                at,
            ),
        )
        head = db.execute(
            """UPDATE review_workbook SET workbook_version=%s,status=%s,current_run_id=%s,
            updated_at=%s WHERE workbook_id=%s RETURNING *""",
            (next_version, changed["status"], changed["currentRunId"], at, workbook_id),
        ).fetchone()
        return metadata(head, request_id, False)


def read_receipt(db, workbook_id, request_id):
    """参数: 已核本人范围的连接、底稿号及请求号。返回: 已提交版本的安全回执列或None。"""
    return db.execute(
        """SELECT r.workbook_id,r.workbook_version,r.request_hash,r.action,r.status,
        r.current_run_id,w.root_run_id,w.case_id,w.created_at,r.created_at AS updated_at
        FROM review_revision r JOIN review_workbook w ON w.workbook_id=r.workbook_id
        WHERE r.workbook_id=%s AND r.request_id=%s""",
        (workbook_id, request_id),
    ).fetchone()


def replay(row, action, fingerprint, request_id):
    """参数: 已提交安全列与当前命令摘要。返回: 原动作的安全回执；同号异体直接冲突。"""
    if row is None:
        return None
    if row["action"] != action or row["request_hash"] != fingerprint:
        raise AppError("IDEMPOTENCY_CONFLICT", "原请求号已经用于不同人工操作", 409)
    return metadata(row, request_id, True)


def metadata(row, request_id=None, replayed=False):
    """参数: 安全数据库列与可选回执标记。返回: 不含人工值、理由、草稿或材料正文的元信息。"""
    result = {
        "workbookId": str(row["workbook_id"]),
        "workbookVersion": row["workbook_version"],
        "status": row["status"],
        "rootRunId": str(row["root_run_id"]),
        "currentRunId": str(row["current_run_id"]),
        "caseId": str(row["case_id"]),
        "createdAt": row["created_at"].isoformat(),
        "updatedAt": row["updated_at"].isoformat(),
    }
    if request_id is not None:
        result.update(requestId=str(request_id), replayed=replayed)
    return result


def with_metadata(state, row):
    """参数: 解密状态与当前表头。返回: 用可信身份、指针和版本覆盖元信息的内部工作纸。"""
    return {
        **state,
        **metadata(row),
        "owner": {
            "tenantId": str(row["tenant_id"]),
            "companyId": str(row["company_id"]),
            "actorId": str(row["actor_id"]),
        },
    }


def check_run_scope(identity, run):
    """参数: IAM身份和材料服务已复验任务。返回: 无；错误身份或用途必须拒绝。"""
    if run.get("profile") != "MATERIAL_EXTRACT_V1" or any(
        str(run.get(key)) != value
        for key, value in zip(("tenant_id", "company_id", "actor_id"), scope(identity), strict=True)
    ):
        raise AppError("RUN_SCOPE_CHANGED", "材料任务不属于当前本人的材料核对范围", 404)


def checked_request(action, body):
    """参数: 路由动作和完整JSON正文。返回: 大写动作、规范请求号和一致的请求摘要。"""
    if not isinstance(action, str) or action.upper() not in {"REVIEW", "DRAFT", "ATTACH", "FINISH"}:
        raise AppError("REQUEST_INVALID", "人工动作不合法", 422)
    if not isinstance(body, dict):
        raise AppError("REQUEST_INVALID", "人工请求必须是JSON对象", 422)
    return action.upper(), uuid_text(body.get("requestId")), request_hash(action.upper(), body)


def request_hash(action, body):
    """参数: 动作与完整请求正文。返回: 规范SHA256摘要；不把人工理由或值写入日志。"""
    try:
        content = json.dumps(
            {"action": action, "body": body},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as error:
        raise AppError("REQUEST_INVALID", "人工请求包含非JSON值", 422) from error
    return hashlib.sha256(content.encode()).hexdigest()


def scope(identity):
    """参数: IAM可信身份。返回: SQL使用的租户、公司、原员工三项范围。"""
    return tuple(str(identity[key]) for key in ("tenantId", "companyId", "actorId"))


def uuid_text(value):
    """参数: 请求或资源编号。返回: 规范UUID文本；异常不回显输入。"""
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError) as error:
        raise AppError("REQUEST_INVALID", "底稿、任务或请求编号格式不正确", 422) from error
