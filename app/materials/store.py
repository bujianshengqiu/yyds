"""材料固定输入、两份授权和标准页；执行权与收费账本仍由原 Store 管理。"""

import base64
import hashlib
import json
from datetime import UTC, datetime
from uuid import UUID, uuid5

from app.errors import AppError
from app.materials.client import dated, external_id
from app.persistence.store import database_io


def digest(value):
    """参数: 参与固定依据的 JSON。返回: 排序、无多余空白的 SHA256，供同一输入重入核对。"""
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


@database_io
def readiness(store):
    """参数: 应用现有Store。返回: 已核验材料表名；开关已开而迁移缺失时明确阻止就绪。"""
    expected = {
        "material_run": {
            "run_id": "uuid",
            "input_ciphertext": "bytea",
            "binding_ciphertext": "bytea",
            "composite_basis_hash": "character varying",
            "page_manifest_hash": "character varying",
        },
        "authorization_part": {
            "run_id": "uuid",
            "command_id": "uuid",
            "external_run_id": "uuid",
            "role": "character varying",
            "expected_generation": "bigint",
            "status": "character varying",
            "receipt_ciphertext": "bytea",
            "revoked": "boolean",
        },
        "material_page": {
            "run_id": "uuid",
            "page_id": "uuid",
            "material_id": "character varying",
            "page_no": "integer",
            "page_hash": "character varying",
            "metadata_ciphertext": "bytea",
            "png_ciphertext": "bytea",
        },
    }
    with store.connect() as db:
        rows = db.execute(
            """SELECT table_name,column_name,data_type FROM information_schema.columns
               WHERE table_schema=%s
               AND table_name IN ('material_run','authorization_part','material_page')""",
            (store.schema,),
        ).fetchall()
    actual = {(row["table_name"], row["column_name"]): row["data_type"] for row in rows}
    if any(
        actual.get((table, column)) != kind
        for table, columns in expected.items()
        for column, kind in columns.items()
    ):
        raise AppError(
            "MATERIAL_SCHEMA_NOT_READY", "请执行并核对 sql/materials/materials.sql 材料表迁移", 503
        )
    return {"materialTables": list(expected)}


@database_io
def load_input(store, run):
    """参数: 原存储和已核实归属的任务。返回: 创建时原子保存的案件版本及材料清单。"""
    with store.connect() as db:
        row = db.execute(
            "SELECT input_ciphertext FROM material_run WHERE run_id=%s", (run["run_id"],)
        ).fetchone()
    if not row:
        raise AppError("MATERIAL_RUN_NOT_FOUND", "找不到原材料任务输入", 404)
    return store.decrypt(row["input_ciphertext"], f"{run['run_id']}:material-input")


@database_io
def ensure_parts(store, run, command_id, generations):
    """参数: 原任务、稳定主命令号及当前两边代次。返回: 无，网络外发前原子登记两份申请。"""
    with store.connect() as db:
        db.execute("SELECT run_id FROM run WHERE run_id=%s FOR UPDATE", (run["run_id"],))
        for role in ("MATERIAL", "REFERENCE"):
            command = (
                UUID(str(command_id))
                if role == "MATERIAL"
                else uuid5(UUID(str(command_id)), "delivery-reference")
            )
            db.execute(
                """INSERT INTO authorization_part(run_id,command_id,role,external_run_id,
                   expected_generation,status) VALUES(%s,%s,%s,%s,%s,'PENDING')
                   ON CONFLICT DO NOTHING""",
                (run["run_id"], command, role, external_id(run["run_id"], role), generations[role]),
            )
            existing = db.execute(
                "SELECT expected_generation FROM authorization_part "
                "WHERE run_id=%s AND command_id=%s AND role=%s",
                (run["run_id"], command, role),
            ).fetchone()
            if existing["expected_generation"] != generations[role]:
                raise AppError("IDEMPOTENCY_CONFLICT", "原授权命令不能改用另一代次", 409)


@database_io
def parts(store, run, command_id=None):
    """参数: 本人任务和可选主命令。返回: 各份原申请及各自已落盘的回执，绝不依赖另一份成功。"""
    with store.connect() as db:
        if command_id is None:
            rows = db.execute(
                "SELECT * FROM authorization_part WHERE run_id=%s ORDER BY created_at,role",
                (run["run_id"],),
            ).fetchall()
        else:
            commands = (UUID(str(command_id)), uuid5(UUID(str(command_id)), "delivery-reference"))
            rows = db.execute(
                """SELECT * FROM authorization_part WHERE run_id=%s AND command_id IN (%s,%s)
                   ORDER BY CASE role WHEN 'MATERIAL' THEN 0 ELSE 1 END""",
                (run["run_id"], *commands),
            ).fetchall()
    for row in rows:
        row["receipt"] = (
            store.decrypt(
                row["receipt_ciphertext"], f"{run['run_id']}:authorization:{row['command_id']}"
            )
            if row["receipt_ciphertext"]
            else None
        )
    return rows


@database_io
def begin_part(store, run, part):
    """参数: 已登记的授权分项。返回: 本次是否首次取得发送资格；并发重复只允许查原回执。"""
    with store.connect() as db:
        current = db.execute(
            "SELECT status FROM run WHERE run_id=%s FOR UPDATE", (run["run_id"],)
        ).fetchone()
        if current["status"] not in {"AUTHORIZING", "WAIT_AUTH"}:
            return False
        changed = db.execute(
            """UPDATE authorization_part SET status='SENT' WHERE run_id=%s AND command_id=%s
               AND role=%s AND status='PENDING' RETURNING command_id""",
            (run["run_id"], part["command_id"], part["role"]),
        ).fetchone()
        return changed is not None


@database_io
def save_part(store, run, part, receipt=None, *, code=None, uncertain=False):
    """参数: 一份 Java 回执或错误。返回: 无；每份签发到手即保存，包括取消期间迟到的回执。"""
    with store.connect() as db:
        db.execute("SELECT run_id FROM run WHERE run_id=%s FOR UPDATE", (run["run_id"],))
        original = db.execute(
            "SELECT * FROM authorization_part "
            "WHERE run_id=%s AND command_id=%s AND role=%s FOR UPDATE",
            (run["run_id"], part["command_id"], part["role"]),
        ).fetchone()
        if not original:
            raise AppError("AUTHORIZATION_PART_MISSING", "授权分项未登记", 409)
        if original["status"] == "SUCCEEDED":
            return
        status = "SUCCEEDED" if receipt is not None else ("UNKNOWN" if uncertain else "FAILED")
        ciphertext = store.encrypt(receipt, f"{run['run_id']}:authorization:{part['command_id']}")
        db.execute(
            """UPDATE authorization_part SET status=%s,receipt_ciphertext=%s,error_code=%s,
               completed_at=CASE WHEN %s='UNKNOWN' THEN NULL ELSE now() END
               WHERE run_id=%s AND command_id=%s AND role=%s""",
            (
                status,
                ciphertext if receipt is not None else None,
                code,
                status,
                run["run_id"],
                part["command_id"],
                part["role"],
            ),
        )


def pair_grant(rows):
    """参数: 同一次申请的两份成功回执。返回: 父任务的执行许可，期限取两边较早值。"""
    by_role = {row["role"]: row["receipt"] for row in rows if row["status"] == "SUCCEEDED"}
    if set(by_role) != {"MATERIAL", "REFERENCE"}:
        raise AppError("MATERIAL_AUTHORIZATION_INCOMPLETE", "两份原始授权尚未全部确认", 409)
    material, reference = by_role["MATERIAL"], by_role["REFERENCE"]
    expires = min(dated(material["expiresAt"]), dated(reference["expiresAt"]))
    if expires <= datetime.now(UTC):
        raise AppError("GRANT_EXPIRED", "两份授权中至少一份已到期，请本人续权", 403)
    return {**material, "expiresAt": expires.isoformat(), "referenceGrant": reference}


@database_io
def load_binding(store, run):
    """参数: 本人或执行中的父任务。返回: 固定材料清单、原单据回执、各自摘要和当前两份授权。"""
    with store.connect() as db:
        row = db.execute(
            "SELECT binding_ciphertext FROM material_run WHERE run_id=%s", (run["run_id"],)
        ).fetchone()
        parent = db.execute(
            "SELECT grant_ciphertext FROM run WHERE run_id=%s", (run["run_id"],)
        ).fetchone()
    if not row or not parent or not parent["grant_ciphertext"]:
        raise AppError("MATERIAL_AUTHORIZATION_INCOMPLETE", "双授权尚未就绪", 409)
    grant = store.decrypt(parent["grant_ciphertext"], f"{run['run_id']}:grant")
    binding = (
        store.decrypt(row["binding_ciphertext"], f"{run['run_id']}:material-binding")
        if row["binding_ciphertext"]
        else {}
    )
    material = {key: value for key, value in grant.items() if key != "referenceGrant"}
    if binding and binding["materialBasisHash"] != grant["basisHash"]:
        raise AppError("MATERIAL_BASIS_CHANGED", "当前材料授权不能替换原固定依据", 409)
    return {
        **binding,
        "materialGrant": material,
        "referenceGrant": grant["referenceGrant"],
        "materialBasisHash": grant["basisHash"],
        "materialScope": grant["materialScope"],
        "referenceRunId": grant["referenceGrant"]["runId"],
    }


@database_io
def save_pages(store, run, pages):
    """参数: 执行任务及含 png 字节的标准页。返回: 无，原子固定一至六页及其摘要，恢复不换图。"""
    if not 1 <= len(pages) <= 6:
        raise AppError("MATERIAL_PAGE_LIMIT", "整项任务只能保留一至六页", 422)
    pages = sorted(pages, key=lambda page: (int(page["materialId"]), page["pageNo"]))
    metadata = [{key: value for key, value in page.items() if key != "png"} for page in pages]
    manifest = digest(metadata)
    with store.connect() as db:
        store.lock_execution(db, run)
        saved = db.execute(
            "SELECT page_manifest_hash FROM material_run WHERE run_id=%s FOR UPDATE",
            (run["run_id"],),
        ).fetchone()
        if saved["page_manifest_hash"]:
            if saved["page_manifest_hash"] != manifest:
                raise AppError("MATERIAL_BASIS_CHANGED", "标准页内容与原任务不一致", 409)
            return
        for page, meta in zip(pages, metadata, strict=True):
            if hashlib.sha256(page["png"]).hexdigest() != page["pageHash"]:
                raise AppError("MATERIAL_PAGE_INVALID", "标准页摘要不正确", 422)
            page_id = UUID(str(page["pageId"]))
            context = f"{run['run_id']}:page:{page_id}"
            db.execute(
                """INSERT INTO material_page(run_id,page_id,material_id,page_no,source_hash,
                   page_hash,metadata_ciphertext,png_ciphertext) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    run["run_id"],
                    page_id,
                    page["materialId"],
                    page["pageNo"],
                    page["sourceHash"],
                    page["pageHash"],
                    store.encrypt(meta, context + ":metadata"),
                    store.encrypt(base64.b64encode(page["png"]).decode(), context + ":png"),
                ),
            )
        db.execute(
            "UPDATE material_run SET page_manifest_hash=%s WHERE run_id=%s",
            (manifest, run["run_id"]),
        )


@database_io
def load_pages(store, run):
    """参数: 已核实归属或执行权的任务。返回: 原来保存的页与PNG，摘要不符即停止展示或模型调用。"""
    with store.connect() as db:
        manifest = db.execute(
            "SELECT page_manifest_hash FROM material_run WHERE run_id=%s", (run["run_id"],)
        ).fetchone()
        rows = db.execute(
            "SELECT * FROM material_page WHERE run_id=%s ORDER BY material_id::bigint,page_no",
            (run["run_id"],),
        ).fetchall()
    pages = []
    for row in rows:
        context = f"{run['run_id']}:page:{row['page_id']}"
        meta = store.decrypt(row["metadata_ciphertext"], context + ":metadata")
        raw = base64.b64decode(
            store.decrypt(row["png_ciphertext"], context + ":png"), validate=True
        )
        if (
            hashlib.sha256(raw).hexdigest() != row["page_hash"]
            or meta["pageHash"] != row["page_hash"]
        ):
            raise AppError("MATERIAL_PAGE_INVALID", "已保存标准页与摘要不一致", 503)
        pages.append({**meta, "png": raw})
    metadata = [{key: value for key, value in page.items() if key != "png"} for page in pages]
    if (
        not manifest
        or (manifest["page_manifest_hash"] is None and pages)
        or (
            manifest["page_manifest_hash"] is not None
            and (not 1 <= len(pages) <= 6 or digest(metadata) != manifest["page_manifest_hash"])
        )
    ):
        raise AppError("MATERIAL_PAGE_INVALID", "标准页清单不完整或与固定摘要不一致", 503)
    return pages


@database_io
def mark_revoked(store, run, part):
    """参数: Java 已确认撤销的分项。返回: 无，保存逐份撤销进度供后台接续。"""
    with store.connect() as db:
        db.execute(
            "UPDATE authorization_part SET revoked=true "
            "WHERE run_id=%s AND command_id=%s AND role=%s",
            (run["run_id"], part["command_id"], part["role"]),
        )


@database_io
def record_revoke_error(store, run, part, code):
    """参数: 未能确认撤销的分项及脱敏错误码。返回: 无，保留授权回执和未撤标志供下一次核实。"""
    with store.connect() as db:
        db.execute(
            """UPDATE authorization_part SET error_code=%s WHERE run_id=%s
               AND command_id=%s AND role=%s AND NOT revoked""",
            (code, run["run_id"], part["command_id"], part["role"]),
        )


@database_io
def cancel_unissued_parts(store, run):
    """参数: 已收回本地执行权的任务。返回: 无，明确没有发送的申请可结束，已发送的仍待核实。"""
    with store.connect() as db:
        db.execute(
            """UPDATE authorization_part SET status='FAILED',error_code='CANCELLED_BEFORE_SEND',
               completed_at=now() WHERE run_id=%s AND status='PENDING'""",
            (run["run_id"],),
        )


@database_io
def complete_cancellation(store, run, command):
    """参数: 所有分项已经明确撤销或未签发的任务及取消命令。返回: 当前任务和命令回执。"""
    with store.connect() as db:
        row = db.execute(
            "SELECT * FROM run WHERE run_id=%s FOR UPDATE", (run["run_id"],)
        ).fetchone()
        pending = db.execute(
            """SELECT 1 FROM authorization_part WHERE run_id=%s AND
               (status IN ('PENDING','SENT','UNKNOWN') OR (status='SUCCEEDED' AND NOT revoked))
               LIMIT 1""",
            (run["run_id"],),
        ).fetchone()
        if pending:
            return row, command
        db.execute(
            """UPDATE command_receipt SET status='FAILED',error_code='CANCELLED',completed_at=now()
               WHERE run_id=%s AND status IN ('PENDING','UNKNOWN')""",
            (run["run_id"],),
        )
        db.execute(
            """UPDATE control_command SET status='FAILED',error_code='CANCELLED',completed_at=now()
               WHERE run_id=%s AND kind='REAUTHORIZE' AND status IN ('PENDING','UNKNOWN')""",
            (run["run_id"],),
        )
        row = db.execute(
            """UPDATE run SET status='CANCELLED',cleanup_after=NULL,updated_at=now(),
               finished_at=now(),
               version=version+1,last_error_code=NULL WHERE run_id=%s RETURNING *""",
            (run["run_id"],),
        ).fetchone()
        cmd = db.execute(
            """UPDATE control_command SET status='SUCCEEDED',completed_at=now(),error_code=NULL
               WHERE request_id=%s RETURNING *""",
            (command["request_id"],),
        ).fetchone()
        return row, cmd


@database_io
def saved_material_basis(store, run):
    """参数: 原材料任务。返回: 第一份已经到手的材料依据；部分双授权失败也不能更换原件。"""
    with store.connect() as db:
        row = db.execute(
            """SELECT command_id,receipt_ciphertext FROM authorization_part WHERE run_id=%s
               AND role='MATERIAL' AND receipt_ciphertext IS NOT NULL
               ORDER BY created_at,command_id LIMIT 1""",
            (run["run_id"],),
        ).fetchone()
    if row is None:
        return None
    receipt = store.decrypt(
        row["receipt_ciphertext"], f"{run['run_id']}:authorization:{row['command_id']}"
    )
    return receipt.get("basisHash")


@database_io
def check_execution(store, run):
    """参数: Worker原领取凭据。返回: 无，在发出下一次双域读取前核对原执行代次与租约。"""
    with store.connect() as db:
        store.lock_execution(db, run)


@database_io
def prepare_cancellation(store, run, command):
    """参数: 已通过原控制幂等校验的本人任务。返回: 收回执行权后的材料取消状态。"""
    with store.connect() as db:
        row = db.execute(
            "SELECT * FROM run WHERE run_id=%s FOR UPDATE", (run["run_id"],)
        ).fetchone()
        if row["status"] == "CANCELLED":
            return row, command
        # 已完成的报告也有两份尚可能有效的授权；材料取消须逐份确认，不能只因报告完成就跳过撤权。
        if row["status"] != "CANCEL_PENDING":
            row = db.execute(
                """UPDATE run SET status='CANCEL_PENDING',execution_epoch=execution_epoch+1,
                   worker_id=NULL,lease_expires_at=NULL,active_started_at=NULL,cleanup_after=now(),
                   version=version+1,updated_at=now() WHERE run_id=%s RETURNING *""",
                (run["run_id"],),
            ).fetchone()
        command = db.execute(
            """UPDATE control_command SET status='PENDING',completed_at=NULL WHERE request_id=%s
               RETURNING *""",
            (command["request_id"],),
        ).fetchone()
        return row, command


@database_io
def save_cancel_target(store, run, part, current):
    """参数: 当前本人取得的同一Java任务最新授权状态。返回: 无，仅为撤销保存可追溯目标。"""
    target = {
        "grantId": current["latestGrantId"],
        "runId": current["runId"],
        "generation": current["latestGeneration"],
        "expiresAt": current["expiresAt"],
        "status": current["status"],
        "toolProfile": current["toolProfile"],
        "revokeOnly": True,
    }
    with store.connect() as db:
        row = db.execute(
            "SELECT status FROM run WHERE run_id=%s FOR UPDATE", (run["run_id"],)
        ).fetchone()
        if row["status"] != "CANCEL_PENDING":
            raise AppError("CONTROL_STATE_CHANGED", "仅取消流程可保存撤权目标", 409)
        db.execute(
            """UPDATE authorization_part SET status='SUCCEEDED',receipt_ciphertext=%s,
               error_code=NULL,completed_at=now() WHERE run_id=%s AND command_id=%s AND role=%s
               AND receipt_ciphertext IS NULL""",
            (
                store.encrypt(target, f"{run['run_id']}:authorization:{part['command_id']}"),
                run["run_id"],
                part["command_id"],
                part["role"],
            ),
        )
