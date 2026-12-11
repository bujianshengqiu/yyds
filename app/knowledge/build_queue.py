"""知识 Worker 的 PostgreSQL 操作。先看 claim：页面提交了构建，为什么这一轮会轮到它。"""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.types.json import Jsonb

from app.errors import AppError
from app.knowledge.build_service import RETRYABLE
from app.knowledge.parser import chunk_manifest, embedding_text, text_hash
from app.persistence.store import Store, database_io

# @database_io 是 persistence/store.py 中的本项目装饰器，不是 PostgreSQL 语法。
# 它把下面的同步数据库函数交给线程执行，所以 Worker 可以 await，心跳不会被同步 SQL 阻塞。
# store 的具体类型连接到 Store.connect；db 的类型连接到 Psycopg 的 execute/fetchone。
# 注解只说明对象来源，领取条件、事务和执行资格仍由下面的原有 SQL 决定。


@database_io
def claim(store: Store, owner: str) -> dict | None:
    """参数: 任务库、Worker 进程编号。返回: 已领取的构建行，队列为空返回 None。"""
    with store.connect() as db:
        # 同一行同时只能被一个进程领取。终态且尚未送达的回执优先；这类任务只回传，不重新切分。
        row = db.execute("""SELECT * FROM knowledge_build
            WHERE next_at<=now() AND (lease_until IS NULL OR lease_until<=now())
              AND (status IN ('QUEUED','PARSING','EMBEDDING','INDEXING')
                   OR (status IN ('READY','FAILED','CANCELLED') AND report_status='PENDING'))
            ORDER BY (status IN ('READY','FAILED','CANCELLED')) DESC,next_at,created_at,build_id
            LIMIT 1 FOR UPDATE SKIP LOCKED""").fetchone()
        if not row:
            return None
        report = row["status"] in {"READY", "FAILED", "CANCELLED"}
        # 普通构建的时间和领取次数跨进程累计；索引修复另有短时窗口，只能重放冻结向量。
        if not report:
            repair = row["repair_pending"]
            limit_time = row["repair_deadline"] if repair else row["deadline_at"]
            claims = row["repair_claims"] if repair else row["claim_count"]
            if limit_time <= datetime.now(UTC) or claims >= 5:
                db.execute(
                    """UPDATE knowledge_build SET status='FAILED',
                       error_code='KNOWLEDGE_BUILD_LIMIT',
                       report_status='PENDING',next_at=now(),lease_owner=NULL,lease_until=NULL
                       WHERE build_id=%s""",
                    (row["build_id"],),
                )
                return None
            # 上次发送后进程可能中断。保留不明确的预留额度，不能把提供方还未回执的费用记成零。
            db.execute(
                "UPDATE knowledge_embedding_attempt SET status='UNKNOWN' "
                "WHERE build_id=%s AND status='SENT'",
                (row["build_id"],),
            )
        return db.execute(
            """UPDATE knowledge_build SET
               status=CASE WHEN status='QUEUED' THEN
                   CASE WHEN normalized_hash IS NULL THEN 'PARSING' ELSE 'EMBEDDING' END
                   ELSE status END,
               lease_owner=%s,lease_epoch=lease_epoch+1,lease_until=now()+interval '30 seconds',
               claim_count=claim_count+CASE WHEN NOT %s AND NOT repair_pending THEN 1 ELSE 0 END,
               repair_claims=repair_claims+CASE WHEN NOT %s AND repair_pending THEN 1 ELSE 0 END
               WHERE build_id=%s RETURNING *""",
            (owner, report, report, row["build_id"]),
        ).fetchone()


def lock_build(db: Connection[dict], lease: dict, *, check_deadline: bool = True) -> dict:
    """参数: 当前短事务、领取回执。返回: 仍归本次执行的构建行，否则阻止任何进度回写。"""
    row = db.execute(
        """SELECT * FROM knowledge_build WHERE build_id=%s AND lease_owner=%s
               AND lease_epoch=%s AND lease_until>clock_timestamp() FOR UPDATE""",
        (lease["build_id"], lease["lease_owner"], lease["lease_epoch"]),
    ).fetchone()
    if not row:
        raise AppError("LEASE_LOST", "本次领取资格已到期，不能覆盖正在处理的构建", 409)
    if check_deadline and row["status"] in ("PARSING", "EMBEDDING", "INDEXING"):
        deadline = row["repair_deadline"] if row["repair_pending"] else row["deadline_at"]
        if deadline <= datetime.now(UTC):
            raise AppError("KNOWLEDGE_BUILD_LIMIT", "本次构建已经超过完成期限", 409)
    return row


@database_io
def heartbeat(store: Store, lease: dict) -> None:
    """参数: 数据库和领取凭据。返回: 无，仍有执行权才延长租约，防止并行覆盖。"""
    with store.connect() as db:
        lock_build(db, lease)
        db.execute(
            "UPDATE knowledge_build SET lease_until=now()+interval '30 seconds' WHERE build_id=%s",
            (lease["build_id"],),
        )


@database_io
def save_chunks(store: Store, lease: dict, text: str, chunks: list[dict]) -> None:
    """参数: 领取凭据和完整切分结果。返回: 无，全文和所有片段一起提交，不暴露半份文档。"""
    uid = lease["build_id"]
    # Psycopg 的连接上下文会在正常退出时提交，异常退出时回滚；全文和片段属于同一个短事务。
    with store.connect() as db:
        row = lock_build(db, lease)
        if row["normalized_hash"]:
            raise AppError("KNOWLEDGE_PARSE_CONFLICT", "该版本已保存切分结果", 409)
        for chunk in chunks:
            cid = chunk["chunk_id"]
            db.execute(
                """INSERT INTO knowledge_chunk
                          (build_id,chunk_id,chunk_no,heading_path,locator,text_hash,
                           embedding_input_hash,token_count,text_ciphertext)
                          VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    uid,
                    cid,
                    chunk["chunk_no"],
                    chunk["heading_path"],
                    Jsonb(chunk["locator"]),
                    chunk["text_hash"],
                    chunk["embedding_input_hash"],
                    chunk["token_count"],
                    store.encrypt(chunk["text"], f"{uid}:chunk:{cid}"),
                ),
            )
        # normalized_hash 与全文、片段一起提交：下次 Worker 看到摘要，就知道不必重新下载切分。
        db.execute(
            """UPDATE knowledge_build SET normalized_hash=%s,normalized_ciphertext=%s,
                      chunk_count=%s,status='EMBEDDING' WHERE build_id=%s""",
            (text_hash(text), store.encrypt(text, f"{uid}:normalized"), len(chunks), uid),
        )


@database_io
def next_embedding(store: Store, lease: dict) -> tuple[UUID, list[str], list[str]] | None:
    """参数: 构建的领取回执。返回: 批次、片段编号及待发送文字；全部完成返回 None。"""
    uid = lease["build_id"]
    with store.connect() as db:
        build = lock_build(db, lease)
        profile = build["source"]["indexConfig"]
        # 只取当前构建尚未保存确认向量的片段。首次导入会选中全部，恢复时只选中剩余部分。
        # 按 chunk_no 排序、每次最多 maxBatchSize 条，保证模型输入和返回结果能逐项对应。
        rows = db.execute(
            """SELECT * FROM knowledge_chunk WHERE build_id=%s AND vector_ciphertext IS NULL
                             ORDER BY chunk_no LIMIT %s""",
            (uid, profile["maxBatchSize"]),
        ).fetchall()
        if not rows:
            return None
        # 付费之前先算本批输入并预留 token。相同片段若已有两次不明回执，停止自动重发。
        ids = [r["chunk_id"] for r in rows]
        unknowns = db.execute(
            """SELECT count(*) AS n FROM knowledge_embedding_attempt WHERE build_id=%s
                                 AND chunk_ids=%s AND status='UNKNOWN' AND generation=%s""",
            (uid, ids, build["retry_generation"]),
        ).fetchone()["n"]
        if unknowns >= 2:
            raise AppError(
                "KNOWLEDGE_UNKNOWN_RETRY_EXHAUSTED", "该批两次未收到向量回执，请人工核对", 409
            )
        reserve = sum(r["token_count"] for r in rows)
        if (
            build["embedding_attempts"] >= profile["maxEmbeddingAttempts"]
            or reserve + build["reserved_tokens"] + build["settled_tokens"]
            > profile["maxEmbeddingTokens"]
        ):
            raise AppError("KNOWLEDGE_BUILD_LIMIT", "本次构建的调用次数或 token 已用尽", 409)
        texts = []
        for c in rows:
            body = store.decrypt(c["text_ciphertext"], f"{uid}:chunk:{c['chunk_id']}")
            prompt = embedding_text(build["source"], c["heading_path"], body)
            if text_hash(prompt) != c["embedding_input_hash"]:
                raise AppError("KNOWLEDGE_TEXT_CORRUPTED", "该片段的向量输入已变化", 503)
            texts.append(prompt)
        attempt = uuid4()
        db.execute(
            """INSERT INTO knowledge_embedding_attempt
                      (attempt_id,build_id,chunk_ids,reserved,status,generation)
                      VALUES(%s,%s,%s,%s,'SENT',%s)""",
            (attempt, uid, ids, reserve, build["retry_generation"]),
        )
        db.execute(
            """UPDATE knowledge_build SET reserved_tokens=reserved_tokens+%s,
                      embedding_attempts=embedding_attempts+1 WHERE build_id=%s""",
            (reserve, uid),
        )
        return attempt, ids, texts


@database_io
def finish_embedding(
    store: Store,
    lease: dict,
    attempt: UUID,
    result: dict | None = None,
    error: AppError | None = None,
    *,
    usage_only: bool = False,
) -> None:
    """参数: 原调用及提供方回执或异常。返回: 无，真实费用只结算一次，向量只写入仍有执行权的版本。"""
    uid = lease["build_id"]
    with store.connect() as db:
        # 先按 build 行、再按外发账本行加锁，与领取顺序相同，避免发生交叉锁等待。
        build = db.execute(
            "SELECT * FROM knowledge_build WHERE build_id=%s FOR UPDATE", (uid,)
        ).fetchone()
        job = db.execute(
            "SELECT * FROM knowledge_embedding_attempt "
            "WHERE attempt_id=%s AND build_id=%s FOR UPDATE",
            (attempt, uid),
        ).fetchone()
        if not job or job["status"] not in ("SENT", "UNKNOWN"):
            return
        usage = result.get("inputTokens") if result else getattr(error, "input_tokens", None)
        provider = result.get("providerId") if result else getattr(error, "provider_id", None)
        if usage is not None and (type(usage) is not int or usage < 0):
            raise AppError("EMBEDDING_USAGE_INVALID", "模型用量无效", 502)
        # 有实际用量才释放预留；若之前已结算，迟到的相同响应不能重复记费。
        if usage is not None and job["usage"] is None:
            db.execute(
                """UPDATE knowledge_build SET reserved_tokens=reserved_tokens-%s,
                          settled_tokens=settled_tokens+%s WHERE build_id=%s""",
                (job["reserved"], usage, uid),
            )
        valid_lease = (
            build["lease_epoch"] == lease["lease_epoch"]
            and build["lease_owner"] == lease["lease_owner"]
            and build["lease_until"] is not None
            and build["lease_until"] > datetime.now(UTC)
        )
        status = "UNKNOWN" if error is not None and getattr(error, "unknown", False) else "FAILED"
        artifact_error = None
        if result is not None and valid_lease and not usage_only:
            # 先核对整批再写入。第 2 个向量损坏时，第 1 个也不能发布，但实际账单仍要随事务提交。
            try:
                vectors = confirmed_vectors(job["chunk_ids"], result)
            except AppError as invalid:
                artifact_error = invalid
            else:
                for cid, vec, vhash in vectors:
                    db.execute(
                        """UPDATE knowledge_chunk SET vector_ciphertext=%s,vector_hash=%s
                           WHERE build_id=%s AND chunk_id=%s AND vector_hash IS NULL""",
                        (store.encrypt(vec, f"{uid}:vector:{cid}"), vhash, uid, cid),
                    )
                status = "SUCCEEDED"
        db.execute(
            """UPDATE knowledge_embedding_attempt SET status=%s,
                      usage=COALESCE(usage,%s),provider_id=%s
                      WHERE attempt_id=%s""",
            (status, usage, provider, attempt),
        )

    if artifact_error is not None:
        raise artifact_error


def confirmed_vectors(ids, result):
    """参数: 原片段编号和模型已计费回执。返回: 数量、维度、浮点值及摘要都正确的完整批次。"""
    from app.knowledge.vectors import normalized_vector

    vectors = result.get("vectors")
    hashes = result.get("vectorHashes")
    if (
        not isinstance(vectors, list)
        or not isinstance(hashes, list)
        or len(vectors) != len(ids)
        or len(hashes) != len(ids)
    ):
        raise AppError("EMBEDDING_PROTOCOL_INVALID", "向量数量与实际发出的片段不一致", 502)
    complete = []
    for cid, vec, expected in zip(ids, vectors, hashes, strict=True):
        values, actual = normalized_vector(vec)
        if actual != expected:
            raise AppError("EMBEDDING_HASH_MISMATCH", "向量摘要与提供方确认的值不同", 502)
        complete.append((cid, values, actual))
    return complete


@database_io
def index_records(store: Store, lease: dict) -> tuple[list[dict], str]:
    """参数: 已有向量的构建。返回: 固定索引记录及清单指纹。

    混合配置还带已核验的原样正文，供Milvus建立BM25索引。
    """
    uid = lease["build_id"]
    with store.connect() as db:
        row = lock_build(db, lease)
        chunks = db.execute(
            "SELECT * FROM knowledge_chunk WHERE build_id=%s ORDER BY chunk_no", (uid,)
        ).fetchall()
        if (
            not chunks
            or len(chunks) != row["chunk_count"]
            or any(not c["vector_hash"] for c in chunks)
        ):
            raise AppError("KNOWLEDGE_INDEX_INCOMPLETE", "存在尚未取得向量的片段", 503)
        digest = chunk_manifest(chunks, row["source"], row["normalized_hash"])
        if row["manifest_hash"] and row["manifest_hash"] != digest:
            raise AppError(
                "KNOWLEDGE_MANIFEST_CORRUPTED", "修复使用的片段与首次完成的清单不一致", 503
            )
        if (
            row["reserved_tokens"] + row["settled_tokens"]
            > row["source"]["indexConfig"]["maxEmbeddingTokens"]
        ):
            raise AppError("KNOWLEDGE_BUILD_LIMIT", "模型回报的实际用量超出预算", 409)
        records = []
        src = row["source"]
        hybrid = src["indexProfile"] == "KB_BAILIAN_HYBRID_V2"
        # BM25需要可分词的正文副本。先核对全文，再按精确位置取片段，不能把标题拼进text。
        whole = None
        if hybrid:
            whole = store.decrypt(row["normalized_ciphertext"], f"{uid}:normalized")
            if text_hash(whole) != row["normalized_hash"]:
                raise AppError("KNOWLEDGE_TEXT_CORRUPTED", "构建全文与固定摘要不同", 503)
        for c in chunks:
            cid = c["chunk_id"]
            records.append(
                {
                    "chunk_id": cid,
                    "build_id": str(uid),
                    "tenant_id": int(src["tenantId"]),
                    "document_version_id": int(src["versionId"]),
                    "model_id": int(src["modelId"]),
                    "purpose": src["purpose"],
                    "audience": src["audience"],
                    "text_hash": c["text_hash"],
                    "embedding": store.decrypt(c["vector_ciphertext"], f"{uid}:vector:{cid}"),
                    "vector_hash": c["vector_hash"],
                }
            )
            if hybrid:
                body = store.decrypt(c["text_ciphertext"], f"{uid}:chunk:{cid}")
                loc = c["locator"]
                if (
                    not 0 <= loc["charStart"] < loc["charEnd"] <= len(whole)
                    or whole[loc["charStart"] : loc["charEnd"]] != body
                    or text_hash(body) != c["text_hash"]
                ):
                    raise AppError("KNOWLEDGE_LOCATOR_CORRUPTED", "索引正文与固定原文位置不同", 503)
                records[-1]["text"] = body
        db.execute("UPDATE knowledge_build SET status='INDEXING' WHERE build_id=%s", (uid,))
        return records, digest


@database_io
def finish_build(
    store: Store, lease: dict, manifest: str | None = None, error: AppError | None = None
) -> None:
    """参数: 领取凭据、已核验清单或失败原因。返回: 无，只有当前代次能写入最终状态。"""
    with store.connect() as db:
        row = lock_build(db, lease, check_deadline=error is None)
        status, report = "READY", "PENDING"
        retry = False
        if error is not None:
            # Java 确认撤回时丢弃执行资格；依赖暂不可用可在同一预算内接着走，不能绕开领取上限。
            cancelled = error.code in {"BUILD_CANCELLED", "BUILD_NOT_FOUND", "DOCUMENT_DISABLED"}
            status, report = ("CANCELLED", "REJECTED") if cancelled else ("FAILED", "PENDING")
            claims = row["repair_claims"] if row["repair_pending"] else row["claim_count"]
            end = row["repair_deadline"] if row["repair_pending"] else row["deadline_at"]
            retry = (
                error.code in RETRYABLE
                and error.code != "KNOWLEDGE_UNKNOWN_RETRY_EXHAUSTED"
                and claims < 5
                and end > datetime.now(UTC)
            )
            if retry:
                status = "INDEXING" if row["repair_pending"] else "QUEUED"
        db.execute(
            """UPDATE knowledge_build SET status=%s,report_status=%s,
            manifest_hash=COALESCE(%s,manifest_hash),
            error_code=%s,repair_pending=CASE WHEN %s='READY' THEN false ELSE repair_pending END,
            next_at=now()+make_interval(secs=>%s),lease_owner=NULL,lease_until=NULL
            WHERE build_id=%s""",
            (
                status,
                report,
                manifest,
                error.code if error else None,
                status,
                2 if retry else 0,
                lease["build_id"],
            ),
        )


@database_io
def finish_report(store: Store, lease: dict, outcome: str) -> None:
    """参数: 回传任务和 Java 对这份回执的决定。返回: 无；超时只重发同一回执，不重新算向量。"""
    with store.connect() as db:
        lock_build(db, lease)
        db.execute(
            """UPDATE knowledge_build SET report_status=%s,next_at=now()+make_interval(secs=>%s),
                      lease_owner=NULL,lease_until=NULL WHERE build_id=%s""",
            (outcome, 3 if outcome == "PENDING" else 0, lease["build_id"]),
        )


@database_io
def release(store: Store, lease: dict) -> None:
    """参数: 已完成当前批次的领取回执。返回: 无，保留原向量和计量，交由另一进程接手。"""
    with store.connect() as db:
        lock_build(db, lease, check_deadline=False)
        db.execute(
            """UPDATE knowledge_build SET lease_until=NULL,lease_owner=NULL,next_at=now()
                      WHERE build_id=%s""",
            (lease["build_id"],),
        )
