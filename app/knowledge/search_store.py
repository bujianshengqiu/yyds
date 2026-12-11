"""核查资料的三次数据库读取：固定案件许可，按 buildId 查完整目录，获准后按 chunkId 取原文。"""

import hashlib
import json
from uuid import UUID, uuid5

import psycopg

from app.errors import AppError
from app.persistence.store import database_io


@database_io
def freeze_scope(store, run, received):
    """参数: 存储、已领取任务、Java 当前的资料许可。返回: 本次调查第一次取得的授权清单。"""
    key = f"{run['run_id']}:knowledge-scope"
    with store.connect() as db:
        # 只有此刻仍持有有效执行权的人才能为本任务登记许可。并发、重试均以第一次写入为准。
        store.lock_execution(db, run)
        db.execute(
            """INSERT INTO knowledge_run_scope(run_id,scope_hash,manifest_ciphertext)
               VALUES(%s,%s,%s) ON CONFLICT(run_id) DO NOTHING""",
            (run["run_id"], received["knowledgeScopeHash"], store.encrypt(received, key)),
        )
        row = db.execute(
            "SELECT * FROM knowledge_run_scope WHERE run_id=%s", (run["run_id"],)
        ).fetchone()
    saved = store.decrypt(row["manifest_ciphertext"], key)
    if (
        row["scope_hash"] != received["knowledgeScopeHash"]
        or saved["manifest"] != received["manifest"]
    ):
        raise AppError(
            "KNOWLEDGE_SCOPE_CHANGED", "本案可读的文档版本或共享范围已经变化，请重新调查", 409
        )
    return saved


@database_io
def read_scope_hash(store, run_id):
    """参数: 存储、本人任务号。返回: 首次登记的知识范围摘要，尚未取证时为空。"""
    with store.connect() as db:
        row = db.execute(
            "SELECT scope_hash FROM knowledge_run_scope WHERE run_id=%s", (run_id,)
        ).fetchone()
    return row["scope_hash"] if row else None


# database_io是本项目已有的数据库装饰器：把下面的同步SQL交给线程执行，因此调用时使用await。
@database_io
def read_catalog(store, scope):
    """第2步：查询获准资料的构建状态和片段目录。

    为什么需要：Java批准的是资料版本，检索前要确认本地已经构建好，并知道片段属于哪份资料。
    参数: store是PostgreSQL连接资源；scope是Java许可，manifest列出允许查询的buildId和版本。
    返回: {buildId: [片段目录行, ...]}。此时只读编号、位置、摘要，不读取正文。
    """
    from app.knowledge.settings import index_config

    catalog = {}
    try:
        with store.connect() as db:
            for document in scope["manifest"]:
                # 1、按租户和获准buildId查构建；未完成或正在修复的资料不能用于回答。
                build = db.execute(
                    """SELECT source,status,chunk_count,manifest_hash,normalized_hash,repair_pending
                       FROM knowledge_build WHERE build_id=%s AND tenant_id=%s""",
                    (document["buildId"], scope["tenantId"]),
                ).fetchone()
                if not build or build["status"] != "READY" or build["repair_pending"]:
                    raise AppError("KNOWLEDGE_INDEX_UNAVAILABLE", "已发布资料的索引尚未就绪", 503)

                # 2、确认构建属于获准版本和型号，且使用同一套向量模型配置。
                source = build["source"]
                for field in (
                    "documentId",
                    "versionId",
                    "ownerCompanyId",
                    "purpose",
                    "audience",
                    "indexProfile",
                ):
                    if str(source.get(field)) != str(document[field]):
                        raise AppError(
                            "KNOWLEDGE_MANIFEST_MISMATCH", "构建的文档版本与发布清单不符", 503
                        )
                if str(source.get("modelId")) != str(scope["modelId"]):
                    raise AppError("KNOWLEDGE_MANIFEST_MISMATCH", "构建的型号与本案不符", 503)
                if source.get("indexConfig") != index_config(document["indexProfile"]):
                    raise AppError("INDEX_PROFILE_MISMATCH", "构建与检索使用的向量配置不一致", 503)
                # 发布时保存的摘要和数量必须仍一致，避免同一个buildId被换成其他内容。
                if (build["normalized_hash"], build["manifest_hash"], build["chunk_count"]) != (
                    document["normalizedHash"],
                    document["chunkManifestHash"],
                    document["chunkCount"],
                ):
                    raise AppError("KNOWLEDGE_MANIFEST_MISMATCH", "构建摘要与发布清单不符", 503)

                # 3、读取片段目录。检索命中后用chunkId核对；最后读取正文时再核对实际原文摘要与位置。
                rows = db.execute(
                    """SELECT chunk_id,chunk_no,heading_path,locator,text_hash,
                       token_count,embedding_input_hash,vector_hash FROM knowledge_chunk
                       WHERE build_id=%s ORDER BY chunk_no""",
                    (document["buildId"],),
                ).fetchall()
                if len(rows) != document["chunkCount"]:
                    raise AppError("KNOWLEDGE_MANIFEST_MISMATCH", "发布资料的片段目录不完整", 503)
                catalog[document["buildId"]] = rows
    except psycopg.Error as error:
        # 只在数据库边界转换一次连接/SQL异常；上层直接接收这个明确错误，不重复包装。
        raise AppError(
            "KNOWLEDGE_STORE_UNAVAILABLE", "知识目录暂时无法读取，请检查PostgreSQL", 503
        ) from error
    return catalog


@database_io
def read_section_document(store, run, entry):
    """参数: 存储、当前任务及 Java 刚允许的版本。返回: 核准全文和类型，仅用于推导真实小节位置。"""
    from app.knowledge.settings import digest, index_config

    with store.connect() as db:
        # 1. 只能在候选版本获准后调用；重新核对构建来源，媒体类型也不能由模型决定。
        row = db.execute(
            """SELECT source,task_hash FROM knowledge_build
               WHERE build_id=%s AND tenant_id=%s FOR SHARE""",
            (entry["buildId"], run["tenant_id"]),
        ).fetchone()
        if not row or digest(row["source"]) != row["task_hash"]:
            raise AppError("KNOWLEDGE_MANIFEST_MISMATCH", "构建来源与登记摘要不一致", 503)
        source = row["source"]
        keys = (
            "buildId",
            "documentId",
            "versionId",
            "ownerCompanyId",
            "documentCode",
            "title",
            "purpose",
            "audience",
            "versionNo",
            "sourceHash",
            "indexProfile",
        )
        if (
            any(str(source.get(key)) != str(entry[key]) for key in keys)
            or str(source.get("tenantId")) != str(run["tenant_id"])
            or source.get("indexConfig") != index_config(entry["indexProfile"])
            or source.get("mediaType") not in {"text/plain", "text/markdown"}
        ):
            raise AppError("KNOWLEDGE_MANIFEST_MISMATCH", "构建来源与本次允许的资料不符", 503)
        # 2. 摘要与发布状态验证通过才解密全文；之后按标题出现位置划节，不改变原构建的清单。
        document = read_published_document(db, store, run["tenant_id"], entry)
        return {"normalizedText": document, "mediaType": source["mediaType"]}


@database_io
def read_section(store, run, entry, rows):
    """参数: 存储、任务、Java 刚允许的文档版本、同小节片段。返回: 带出处的本案证据。"""
    facts = []
    with store.connect() as db:
        # 1. 先按 buildId 核对已发布的全文。构建正在修复，或实际内容和发布摘要不同，就不能引用。
        document = read_published_document(db, store, run["tenant_id"], entry)
        for row in rows:
            # 2. Milvus 提供 chunkId。片段正文要用这个编号和 buildId 一起从 PostgreSQL 取出。
            chunk_id = row["chunk_id"]
            saved = db.execute(
                """SELECT text_ciphertext,locator,text_hash FROM knowledge_chunk
                   WHERE build_id=%s AND chunk_id=%s""",
                (entry["buildId"], chunk_id),
            ).fetchone()
            # 3. 核对两次读到的片段身份、原文哈希、行号和字符范围，保证点开看到的正是发布时那句话。
            text = verify_chunk_text(store, entry["buildId"], row, saved, document)
            # 4. 将真实位置、版本、原句与本案 runId 绑定。同一段指引用于另一个案件时证据号也不同。
            facts.append(make_knowledge_evidence(run["run_id"], entry, row, text, document))
    return facts


def read_published_document(db, store, tenant_id, entry):
    """参数: 当前事务、解密工具、租户和许可版本。返回: 与发布摘要相同的标准化全文。"""
    build_id = entry["buildId"]
    row = db.execute(
        """SELECT normalized_ciphertext FROM knowledge_build WHERE build_id=%s
           AND tenant_id=%s AND status='READY' AND NOT repair_pending AND manifest_hash=%s
           AND normalized_hash=%s FOR SHARE""",
        (build_id, tenant_id, entry["chunkManifestHash"], entry["normalizedHash"]),
    ).fetchone()
    if not row:
        raise AppError("KNOWLEDGE_INDEX_UNAVAILABLE", "原文读取前构建状态已变化", 503)
    document = store.decrypt(row["normalized_ciphertext"], f"{build_id}:normalized")
    if hashlib.sha256(document.encode()).hexdigest() != entry["normalizedHash"]:
        raise AppError("KNOWLEDGE_TEXT_CORRUPTED", "资料全文与发布时的摘要不符", 503)
    return document


def verify_chunk_text(store, build_id, expected, saved, document):
    """参数: 解密工具、构建号、检索目录、按片段号找到的行和全文。返回: 已核对的片段正文。"""
    from app.knowledge.settings import digest

    # 比较这次实际查到的行与最初的片段目录。复核期间的改动不能悄悄进入本次答复。
    loc = expected["locator"]
    if not saved or saved["locator"] != loc or saved["text_hash"] != expected["text_hash"]:
        raise AppError("KNOWLEDGE_LOCATION_INVALID", "片段或原文位置已变化", 503)
    if (
        not isinstance(loc, dict)
        or set(loc) != {"charStart", "charEnd", "startLine", "endLine"}
        or any(type(v) is not int for v in loc.values())
    ):
        raise AppError("KNOWLEDGE_LOCATION_INVALID", "原文位置需要完整的字符范围和行号", 503)
    # 编号包含位置和文本摘要，同一句话出现在文档两处也有各自的来源。
    identity = {
        "buildId": build_id,
        "chunkNo": expected["chunk_no"],
        "locator": loc,
        "textHash": expected["text_hash"],
    }
    if digest(identity) != expected["chunk_id"]:
        raise AppError("KNOWLEDGE_LOCATION_INVALID", "片段号与原文位置不符", 503)
    value = store.decrypt(saved["text_ciphertext"], f"{build_id}:chunk:{expected['chunk_id']}")
    start, end = loc["charStart"], loc["charEnd"]
    if (
        not 0 <= start < end <= len(document)
        or value != document[start:end]
        or hashlib.sha256(value.encode()).hexdigest() != expected["text_hash"]
        or loc["startLine"] != document.count("\n", 0, start) + 1
        or loc["endLine"] != document.count("\n", 0, end - 1) + 1
    ):
        raise AppError("KNOWLEDGE_LOCATION_INVALID", "片段正文、字符范围或行号对不上", 503)
    return value


def make_knowledge_evidence(run_id, entry, chunk, text, document):
    """参数: 任务号、版本清单、片段目录和已核原文。返回: 本案可点击的资料证据及断句标志。"""
    from app.knowledge.answer_rules import sentence_end, sentence_start

    loc = chunk["locator"]
    start, end = loc["charStart"], loc["charEnd"]
    source = [
        f"KNOWLEDGE_CHUNK:{chunk['chunk_id']}",
        entry["sourceHash"],
        f"normalizedText[{start}:{end}]",
    ]
    evidence_id = str(uuid5(UUID(str(run_id)), json.dumps(source, ensure_ascii=False)))
    reference = {
        key: entry[key]
        for key in (
            "documentId",
            "versionId",
            "versionNo",
            "buildId",
            "title",
            "sourceHash",
            "normalizedHash",
        )
    }
    reference.update(
        chunkId=chunk["chunk_id"],
        textHash=chunk["text_hash"],
        headingPath=chunk["heading_path"],
        locator=loc,
    )
    # 片段两端有时落在长句中。把原始句界一并保存，生成报告时不能把后半句话当作完整指引。
    return {
        "evidenceId": evidence_id,
        "sourceKind": "KNOWLEDGE_CHUNK",
        "sourceKey": source[0],
        "sourceVersion": source[1],
        "fieldPath": source[2],
        "allowedUsages": ["CASE_GUIDANCE"],
        "value": text,
        "reference": reference,
        "startsMidSentence": not sentence_start(document, start),
        "endsMidSentence": not sentence_end(document, end),
    }


@database_io
def search_receipt(store, run_id):
    """参数: 存储和本人任务号。返回: 全部成功检索的累计回执，查看时保留第一轮的真实出处。"""
    from app.knowledge.answer_rules import merge_retrievals

    with store.connect() as db:
        rows = db.execute(
            """SELECT attempt_id,result_ciphertext FROM attempt WHERE run_id=%s
                AND kind='TOOL' AND name='search-knowledge' AND status='SUCCEEDED'
                ORDER BY completed_at,attempt_id""",
            (run_id,),
        ).fetchall()
    receipts = [
        store.decrypt(row["result_ciphertext"], f"{run_id}:attempt:{row['attempt_id']}")
        for row in rows
    ]
    return merge_retrievals(receipts)


@database_io
def check_embedding_budget(store, run, operation, reserve):
    """参数: 任务、查询操作号和预估 token。返回: 无；按冻结图版本限制向量次数，共 4000 tokens。"""
    with store.connect() as db:
        current = store.lock_execution(db, run)
        rows = db.execute(
            """SELECT operation_id,total_tokens,reserved_tokens FROM attempt
                 WHERE run_id=%s AND kind='MODEL' AND name='knowledge-embedding'""",
            (run["run_id"],),
        ).fetchall()
        if any(row["operation_id"] == operation for row in rows):
            return
        used = sum(
            row["total_tokens"] if row["total_tokens"] is not None else row["reserved_tokens"]
            for row in rows
        )
        # 新图最多两轮检索，每轮两个索引空间。旧任务仍沿用原先两次上限，不能随部署提额。
        limit = 4 if current["graph_version"] == "ai16-knowledge-v2" else 2
        if len(rows) >= limit or used + reserve > 4000:
            raise AppError("KNOWLEDGE_BUDGET_EXCEEDED", "本次调查的查询向量次数或额度已用完", 409)


@database_io
def check_confirmed_query_cost(store, run):
    """参数: 本次任务与账本。返回: 无；计费回执高于预估时先记实付费用，再阻止继续生成。"""
    with store.connect() as db:
        row = store.lock_execution(db, run)
        spent = db.execute(
            """SELECT COALESCE(sum(COALESCE(total_tokens,reserved_tokens)),0) AS tokens
               FROM attempt WHERE run_id=%s AND kind='MODEL' AND name='knowledge-embedding'""",
            (run["run_id"],),
        ).fetchone()["tokens"]
        if spent > 4000 or row["used_tokens"] + row["reserved_tokens"] > row["max_tokens"]:
            raise AppError(
                "KNOWLEDGE_BUDGET_EXCEEDED", "查询的实际费用超过任务额度，停止继续调用模型", 409
            )
