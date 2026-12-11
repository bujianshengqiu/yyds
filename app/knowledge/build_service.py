"""知识目录的四个后台操作：登记、查询、重试或修复、审核预览。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from psycopg.types.json import Jsonb

from app.errors import AppError
from app.knowledge.parser import chunk_manifest, text_hash
from app.knowledge.settings import digest
from app.persistence.store import Store, database_io

# TYPE_CHECKING 只供 IDE 读取类型，运行时不导入客户端，保留原来的按需初始化顺序。
# 顶部的 future annotations 将类型注解延后解析，不改变下面函数的业务执行。
if TYPE_CHECKING:
    from psycopg import Connection

    from app.knowledge.clients import KnowledgeIO

BINDING = ("buildId", "documentId", "versionId", "sourceHash", "indexProfile")
RETRYABLE = {
    "DEPENDENCY_UNAVAILABLE",
    "KNOWLEDGE_INDEX_UNAVAILABLE",
    "KNOWLEDGE_INDEX_WRITE_UNKNOWN",
    "KNOWLEDGE_INDEX_INCOMPLETE",
    "KNOWLEDGE_INDEX_NOT_LOADED",
    "KNOWLEDGE_SOURCE_UNAVAILABLE",
    "KNOWLEDGE_SOURCE_TIMEOUT",
    "EMBEDDING_TIMEOUT",
    "EMBEDDING_TRANSPORT_UNKNOWN",
    "EMBEDDING_HTTP_ERROR",
    "EMBEDDING_NOT_CONFIGURED",
    "KNOWLEDGE_UNKNOWN_RETRY_EXHAUSTED",
}


def binding(source: dict) -> dict:
    """参数: Java 返回的完整来源。返回: 标识固定文档版本的五个字段。"""
    return {key: source[key] for key in BINDING}


def require_binding(row, version):
    """参数: 数据库行和 Java 命令。返回: 无；防止复用其他构建的路径取出正文或修改任务。"""
    if not row:
        raise AppError("RESOURCE_NOT_FOUND", "未找到知识构建", 404)
    if any(row["source"].get(key) != version[key] for key in BINDING):
        raise AppError("KNOWLEDGE_BINDING_MISMATCH", "命令所指的版本与原构建不同", 409)


def build_status(row):
    """参数: 完整任务行。返回: 可供 Java 页面展示的真实进度，不包含正文、向量及签名地址。"""
    if not row:
        raise AppError("RESOURCE_NOT_FOUND", "未找到知识构建", 404)
    return {
        **binding(row["source"]),
        "status": row["status"],
        "errorCode": row["error_code"],
        "reportStatus": row["report_status"],
        "deadlineAt": row["deadline_at"].isoformat(),
        "attemptCount": row["claim_count"],
        "embeddingAttempts": row["embedding_attempts"],
        "reservedTokens": row["reserved_tokens"],
        "settledTokens": row["settled_tokens"],
        "normalizedHash": row["normalized_hash"],
        "chunkCount": row["chunk_count"],
        "chunkManifestHash": row["manifest_hash"],
    }


class BuildService:
    """每个入口只处理 Java 当前指向的一版资料；数据库方法使用同一短事务完成校验和状态更新。"""

    def __init__(self, store: Store, knowledge_io: KnowledgeIO) -> None:
        """参数: 本项目任务库和 Java/MinIO/向量服务客户端。返回: 无。"""
        # 这两个属性都是本项目定义的：store 操作 PostgreSQL，io 访问 Java/MinIO/向量服务。
        # 写明具体类型后，点击 self.io.source/download 会定位到真实 KnowledgeIO 实现。
        self.store: Store = store
        self.io: KnowledgeIO = knowledge_io

    async def submit(self, command: dict) -> dict:
        """参数: Java 送来的构建号、版本和文件摘要。返回: 新登记或已经存在的构建状态。"""
        # 1. 先回查 Java。同样的 buildId 可能已被撤回；可信范围和读取地址只能以这次来源决定为准。
        # Java发送请求到这边 跟 最初创建构建的请求 中间隔了一段定时扫描的时间 所以在这段时间内 如果这个构建任务发生了变化 我们要知道
        # 比如: 我们准备构建的这个任务 已经被取消了 那么这边就不需要再构建了
        source = await self.io.source(command)
        # 2. 登记内容、版本和索引配置的摘要。短时签名地址不得进入任务表；Worker 领取时会重新取得。
        # 把Java那边传递过来的任务 直接保存到 PostgreSQL 里面就可以了
        return await self.register(source)

    @database_io
    def register(self, source: dict) -> dict:
        """参数: 通过 Java 来源核验的资料。返回: 幂等登记后的状态，不能重置 Worker 进度。"""
        fixed = {
            k: v for k, v in source.items() if k not in {"readUrl", "urlExpiresAt", "taskHash"}
        }
        if digest(fixed) != source["taskHash"]:
            raise AppError("BUILD_TASK_HASH_MISMATCH", "原件及索引配置与构建摘要不同", 409)
        with self.store.connect() as db:
            db.execute(
                """INSERT INTO knowledge_build
                          (build_id,tenant_id,version_id,task_hash,source,status)
                          VALUES(%s,%s,%s,%s,%s,'QUEUED') ON CONFLICT DO NOTHING""",
                (
                    fixed["buildId"],
                    fixed["tenantId"],
                    fixed["versionId"],
                    source["taskHash"],
                    Jsonb(fixed),
                ),
            )
            row = db.execute(
                "SELECT * FROM knowledge_build WHERE build_id=%s", (fixed["buildId"],)
            ).fetchone()
            if not row or row["task_hash"] != source["taskHash"]:
                raise AppError("IDEMPOTENCY_CONFLICT", "此版本或构建号已绑定不同任务", 409)
            return build_status(row)

    @database_io
    def status(self, build_id):
        """参数: 构建号。返回: 库中真实状态，查询不会再次调用向量模型。"""
        with self.store.connect() as db:
            return build_status(
                db.execute(
                    "SELECT * FROM knowledge_build WHERE build_id=%s", (build_id,)
                ).fetchone()
            )

    @database_io
    def control(self, build_id, command):
        """参数: 原构建编号、固定版本和控制操作。返回: 已保存的受理或拒绝回执。"""
        with self.store.connect() as db:
            # 1. 锁住构建和本次操作号。网络超时后应取回上次回执，不能再消耗一次可领取次数。
            row = db.execute(
                "SELECT * FROM knowledge_build WHERE build_id=%s FOR UPDATE", (build_id,)
            ).fetchone()
            require_binding(row, {**command, "buildId": build_id})
            operation = command["operationId"]
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (operation,))
            command_hash = digest({**command, "buildId": build_id})
            previous = db.execute(
                "SELECT * FROM knowledge_build_control WHERE operation_id=%s", (operation,)
            ).fetchone()
            if previous:
                if previous["request_hash"] != command_hash:
                    raise AppError(
                        "IDEMPOTENCY_CONFLICT", "同一操作编号不能对应不同动作或版本", 409
                    )
                return previous["receipt"]
            n = db.execute(
                "SELECT count(*) AS n FROM knowledge_build_control WHERE build_id=%s", (build_id,)
            ).fetchone()["n"]
            if n >= 16:
                raise AppError("KNOWLEDGE_CONTROL_LIMIT", "控制回执已达上限，请人工处理", 409)
            # 2. 重试继续处理原来的片段，修复仅向 Milvus 补写已登记的向量。两者均不新建文档版本。
            accepted, code, status = self.apply_control(db, row, command["action"])
            # 3. 保存这次点击的独立回执。APPLIED 表示已排队，后台真正完成后才会进入 READY。
            result = {
                "operationId": operation,
                "status": "APPLIED" if accepted else "REJECTED",
                "buildStatus": status,
                "outcomeCode": code,
            }
            db.execute(
                "INSERT INTO knowledge_build_control VALUES(%s,%s,%s,%s)",
                (operation, build_id, command_hash, Jsonb(result)),
            )
            return result

    def apply_control(self, db: Connection[dict], row: dict, action: str) -> tuple[bool, str, str]:
        """参数: 已锁行的事务、当前构建和操作类型。返回: 是否接收、原因与变更后的构建状态。"""
        build_id, status = row["build_id"], row["status"]
        if action == "RETRY" and status == "FAILED" and not row["repair_pending"]:
            # 即使失败是暂时的，也只有原期限、次数和预算足够才接收重试。只补索引不需新模型额度。
            config = row["source"]["indexConfig"]
            total = row["settled_tokens"] + row["reserved_tokens"]
            missing = (
                not row["chunk_count"]
                or db.execute(
                    "SELECT 1 FROM knowledge_chunk WHERE build_id=%s "
                    "AND vector_hash IS NULL LIMIT 1",
                    (build_id,),
                ).fetchone()
            )
            over_budget = total > config["maxEmbeddingTokens"] or (
                missing
                and (
                    total >= config["maxEmbeddingTokens"]
                    or row["embedding_attempts"] >= config["maxEmbeddingAttempts"]
                )
            )
            if row["claim_count"] >= 5 or row["deadline_at"] <= datetime.now(UTC) or over_budget:
                return False, "KNOWLEDGE_BUILD_LIMIT", status
            if row["error_code"] not in RETRYABLE:
                return False, "KNOWLEDGE_FAILURE_REQUIRES_REVIEW", status
            db.execute(
                """UPDATE knowledge_build SET status='QUEUED',error_code=NULL,next_at=now(),
                retry_generation=retry_generation+1,
                lease_epoch=lease_epoch+1,lease_owner=NULL,lease_until=NULL WHERE build_id=%s""",
                (build_id,),
            )
            return True, "KNOWLEDGE_RETRY_QUEUED", "QUEUED"
        if action == "REPAIR_INDEX" and status in {"READY", "FAILED"} and row["manifest_hash"]:
            chunks = db.execute(
                "SELECT * FROM knowledge_chunk WHERE build_id=%s ORDER BY chunk_no", (build_id,)
            ).fetchall()
            if (
                len(chunks) != row["chunk_count"]
                or any(c["vector_hash"] is None for c in chunks)
                or chunk_manifest(chunks, row["source"], row["normalized_hash"])
                != row["manifest_hash"]
            ):
                return False, "KNOWLEDGE_FIXED_VECTOR_CORRUPTED", status
            db.execute(
                """UPDATE knowledge_build SET status='INDEXING',repair_pending=true,repair_claims=0,
                repair_deadline=now()+interval '5 minutes',error_code=NULL,next_at=now(),
                lease_epoch=lease_epoch+1,
                lease_owner=NULL,lease_until=NULL WHERE build_id=%s""",
                (build_id,),
            )
            return True, "KNOWLEDGE_INDEX_REPAIR_QUEUED", "INDEXING"
        return False, "KNOWLEDGE_STATE_REJECTED", status

    @database_io
    def preview(self, build_id, command):
        """参数: 主管经 Java 授权的原版本。返回: 每个片段与整份原文，供审核是否漏掉办理例外。"""
        with self.store.connect() as db:
            # 锁住这一版直到预览装配完成，避免读到修复中的部分索引。
            row = db.execute(
                "SELECT * FROM knowledge_build WHERE build_id=%s FOR SHARE", (build_id,)
            ).fetchone()
            require_binding(row, {**command, "buildId": build_id})
            if row["status"] != "READY":
                raise AppError("KNOWLEDGE_BUILD_NOT_READY", "请等待完整索引", 409)
            rows = db.execute(
                "SELECT * FROM knowledge_chunk WHERE build_id=%s ORDER BY chunk_no", (build_id,)
            ).fetchall()
            if (
                not rows
                or len(rows) != row["chunk_count"]
                or chunk_manifest(rows, row["source"], row["normalized_hash"])
                != row["manifest_hash"]
            ):
                raise AppError("KNOWLEDGE_MANIFEST_CORRUPTED", "片段与完成时的清单不同", 503)
            whole = self.store.decrypt(row["normalized_ciphertext"], f"{build_id}:normalized")
            if text_hash(whole) != row["normalized_hash"]:
                raise AppError("KNOWLEDGE_TEXT_CORRUPTED", "审核全文摘要与完成时不同", 503)
            chunks = []
            for chunk in rows:
                # 即使有正文也要检查它确实是全文对应位置的文字，避免审核到另一段重复文字。
                uid, loc = chunk["chunk_id"], chunk["locator"]
                text = self.store.decrypt(chunk["text_ciphertext"], f"{build_id}:chunk:{uid}")
                if (
                    not 0 <= loc["charStart"] < loc["charEnd"] <= len(whole)
                    or whole[loc["charStart"] : loc["charEnd"]] != text
                    or text_hash(text) != chunk["text_hash"]
                ):
                    raise AppError("KNOWLEDGE_LOCATOR_CORRUPTED", "片段定位与原文不同", 503)
                chunks.append(
                    {
                        "chunkId": uid,
                        "chunkNo": chunk["chunk_no"],
                        "headingPath": chunk["heading_path"],
                        "locator": loc,
                        "text": text,
                        "textHash": chunk["text_hash"],
                        "embeddingInputHash": chunk["embedding_input_hash"],
                    }
                )
            result = {
                **binding(row["source"]),
                "normalizedHash": row["normalized_hash"],
                "normalizedText": whole,
                "chunks": chunks,
            }
            if len(json.dumps(result, ensure_ascii=False).encode()) + 256 > 12 * 1024 * 1024:
                raise AppError("KNOWLEDGE_PREVIEW_TOO_LARGE", "请拆分资料后重新送审", 422)
            return result
