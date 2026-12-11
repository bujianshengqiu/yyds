"""课堂知识检索：主方法八步，每一步的输出直接保存在search字典中。

search只是本方法创建的普通Python字典，不是框架对象或新的上下文类。
从search_for_investigation开始，依次看：请求→目录→问题向量→向量候选→BM25候选→融合→核准→原文。
各步骤的方法说明都写明“做什么、为什么需要、参数、返回”；不用先读计时和页面记录代码。
"""

import logging
from time import monotonic

import psycopg
from pydantic import ValidationError

from app.errors import AppError
from app.jobs.store import fingerprint
from app.knowledge.answer_rules import KnowledgeQuery, merge_retrievals, verify_guidance
from app.knowledge.clients import KnowledgeIO
from app.knowledge.search import load_matching_sections
from app.knowledge.search_store import read_catalog
from app.knowledge.vectors import search_keywords, search_vector

logger = logging.getLogger("ai16.investigation")
HYBRID_PROFILE = "KB_BAILIAN_HYBRID_V2"


async def prepare_knowledge_scope(state: dict, runtime: dict) -> dict:
    """参数: 已取得案件概况的状态、本案资源。返回: Java批准的整份资料清单，只存于本轮内存。

    这里不调用Embedding，也不读取正文。允许使用哪些版本必须在模型挑选资料之前确定。
    """
    identity = runtime["identity"]
    # 将本次可信身份转换为现有知识客户端需要的字段，不创建后台run，也不要求案件任务表。
    state["knowledgeRun"] = {
        "run_id": runtime["runId"],
        "case_id": runtime["caseId"],
        "tenant_id": identity["tenantId"],
        "company_id": identity["companyId"],
        "actor_id": identity["actorId"],
        "grant": runtime["grant"],
        "tool_profile": runtime["grant"]["toolProfile"],
        "basis_hash": state["basisHash"],
        "trace_id": runtime["traceId"],
    }
    scope = await runtime["knowledge"].scope(state["knowledgeRun"])
    logger.info(
        "知识范围 runId=%s publishedVersions=%s",
        runtime["runId"],
        len(scope["manifest"]),
    )
    return scope


async def search_for_investigation(arguments: dict, state: dict, runtime: dict) -> dict:
    """按八步完成一次知识检索，把有出处的原文交回Agent。

    参数: arguments是模型给出的检索词；state是本轮图状态；runtime提供Java、模型和数据库连接。
    返回: 原文、引用位置及检索状态。search保存每一步的真实结果，各字段在下面明确赋值。
    """
    # 1、检查问题和查询许可；相同检索词已经查过时直接复用。
    search = check_search_request(arguments, state, runtime)
    if search["cachedResult"] is not None:
        return search["cachedResult"]
    client: KnowledgeIO = runtime["knowledge"]
    permission = search["permission"]

    # 2、按获准buildId查询PostgreSQL，确认资料已构建完成，并取得片段目录。
    search["catalog"] = await read_catalog(runtime["store"], permission)

    # 3、把问题文字交给Embedding模型，得到问题向量。
    search["embedding"] = await embed_question(client, search["query"], permission, runtime=runtime)

    # 4、用问题向量执行LangChain向量检索，取得语义相近的片段。
    search["dense"] = await search_vector(
        client, search["embedding"]["vector"], permission, search["catalog"]
    )

    # 5、用相同问题执行LangChain BM25检索，取得关键词相关的片段。
    search["keyword"] = await search_keywords(
        client, search["query"], permission, search["catalog"]
    )

    # 6、按两路名次执行RRF融合，重复片段合并，相关候选排在前面。
    search["fused"] = fuse_rrf(search["dense"]["hits"], search["keyword"]["hits"])

    # 7、请Java再次核准前3个候选对应的资料版本，然后才能读取原文。
    search["readPermission"] = await recheck_candidates(
        client, state["knowledgeRun"], permission, search["fused"][:3]
    )

    # 8、按buildId和chunkId读原文：先命中片段，再补上下文，记录引用及完整性。
    # 回查 PGSQL 拿到原文信息 + 完整的小节内容 A段落 A1 A2 A3
    return await read_originals(search, state, runtime)


def check_search_request(arguments, state, runtime):
    """第1步：检查问题、取得Java已批准的资料范围，并处理同轮缓存。

    为什么需要：模型只决定查什么，不能决定查哪个租户；同一问题也不应重复付费检索。
    参数: 模型参数arguments、本轮状态state、资源runtime。返回: 普通search字典，
        包含query、permission、startedAt、cachedResult；后续结果由主方法继续赋值。
    """
    # 1、确认页面允许查询知识。Pydantic按KnowledgeQuery检查空问题、额外字段和客户标识。
    if not runtime.get("includeKnowledge"):
        raise AppError("TOOL_NOT_ALLOWED", "本次没有允许查询知识指引", 403)
    try:
        query = KnowledgeQuery.model_validate(arguments).query
    except ValidationError as error:
        raise AppError(
            "KNOWLEDGE_QUERY_INVALID", "请使用不含客户标识的简短业务检索词", 422
        ) from error
    permission = state.get("knowledgeScope")
    if not isinstance(permission, dict):
        raise AppError("KNOWLEDGE_SCOPE_MISSING", "尚未取得Java知识许可，不能搜索资料", 403)

    # 2、相同检索词复用本轮结果；记录一次缓存命中，但不再消耗工具次数。
    cached_result = None
    if query in state["knowledgeCache"]:
        cached = state["knowledgeCache"][query]
        state["toolCalls"].append(
            {
                "toolName": "search_knowledge",
                "status": "SUCCEEDED",
                "reused": True,
                "observedAt": cached["observedAt"],
                "durationMs": 0,
                "evidenceIds": [fact["evidenceId"] for fact in cached["facts"]],
            }
        )
        cached_result = merge_retrievals(state["knowledgeReceipts"], permission["indexConfig"])
    else:
        # 3、新查询检查次数和索引类型；不能静默漏掉尚未完成BM25构建的资料。
        if len(state["retrievals"]) >= 2 or state["toolCount"] >= runtime["maxToolCalls"]:
            raise AppError("KNOWLEDGE_BUDGET_EXCEEDED", "本次知识检索次数已达上限", 422)
        for document in permission["manifest"]:
            if document["indexProfile"] != HYBRID_PROFILE:
                raise AppError(
                    "KNOWLEDGE_HYBRID_NOT_READY",
                    "获准资料尚有未完成混合构建的版本，请先完成升级与审核",
                    503,
                )
        state["toolCount"] += 1
    return {
        "query": query,
        "permission": permission,
        "startedAt": monotonic(),
        "cachedResult": cached_result,
    }


async def embed_question(client: KnowledgeIO, query, permission, *, runtime=None):
    """第3步：将检索问题转换成向量。

    为什么需要：向量检索比较数字表示，不能直接把问题文字拿去与文档向量比较。
    参数: 已有KnowledgeIO客户端、检索词query、Java许可permission；runtime可提供后台调用账本。
    返回: {vector: 问题向量, inputTokens: 实际用量, durationMs: 实际耗时}。
    """
    # 1、没有获准资料时不花钱生成向量。空向量只表示本次跳过检索，不表示请求失败。
    if not permission["manifest"]:
        return {"vector": [], "inputTokens": 0, "durationMs": 0}
    # 2、embed是本项目现有的百炼HTTP客户端方法；它会核对模型返回的维度和用量。
    # 型号文字沿用资料的嵌入约定；实际权限仍由Milvus查询时的过滤条件限定。
    started = monotonic()
    text = f"型号：{permission['modelCode']}。检索问题：{query}"
    # 后台恢复先看相同问题向量的确定回执；两路检索与RRF仍在原来的第4至6步执行。
    # 账本只围住这一次可能收费的Embedding，不把整个八步流程藏进新包装器。
    store = runtime.get("jobStore") if runtime else None
    request_hash = fingerprint({"profile": HYBRID_PROFILE, "texts": [text]})
    call_key = "embedding:" + request_hash
    reply = None
    if store is not None:
        reply = await store.before_call(runtime["jobRow"], call_key, "EMBEDDING", request_hash)
    if reply is None:
        reply = await client.embed(HYBRID_PROFILE, [text], query=True)
        if store is not None:
            await store.confirm_call(runtime["jobRow"], call_key, reply)
    # 3、一条问题只取一组向量。网络或模型失败直接向上抛错，不伪造空结果继续查询。
    return {
        "vector": reply["vectors"][0],
        "inputTokens": reply["inputTokens"],
        "durationMs": round((monotonic() - started) * 1000),
    }


def fuse_rrf(dense_hits, keyword_hits, limit=12):
    """第6步：合并两份排名，选出优先读取的片段。

    为什么需要：向量分数和BM25分数不能直接相加；RRF按名次累计贡献，让两路共同命中靠前。

    参数: dense_hits是向量候选，keyword_hits是BM25候选；两者已经按各自分数降序排列。
        limit是最多保留多少条融合候选。返回: 带两路名次和rrf_score的去重候选列表。
    例: C7在向量第2、BM25第1，则分数为1/(60+2)+1/(60+1)。没有命中的路线贡献为0。
    """
    # 1、先登记向量路线。字典的键是(buildId, chunkId)，用来识别两路中的同一片段。
    # candidates_by_id只是普通Python字典，不是模型或框架对象；60是RRF平滑常数，不是TopK。
    candidates_by_id = {}
    seen = set()
    rank = 0
    for candidate in dense_hits:
        chunk_key = (candidate["build_id"], candidate["chunk_id"])
        if chunk_key in seen:
            continue  # 同一路重复返回同一片段只能贡献一次，避免重复数据把名次抬高。
        seen.add(chunk_key)
        rank += 1
        merged = dict(candidate)  # 复制候选，保留原始两路结果供页面核对。
        merged["dense_rank"] = rank
        merged["keyword_rank"] = None  # 尚未在BM25中发现它。
        merged["rrf_score"] = 1.0 / (60 + rank)
        candidates_by_id[chunk_key] = merged

    # 2、再处理BM25。向量已经找到的片段就累加分数；仅关键词找到的片段也能进入候选。
    seen = set()
    rank = 0
    for candidate in keyword_hits:
        chunk_key = (candidate["build_id"], candidate["chunk_id"])
        if chunk_key in seen:
            continue
        seen.add(chunk_key)
        rank += 1
        if chunk_key not in candidates_by_id:
            merged = dict(candidate)
            merged["dense_rank"] = None
            merged["rrf_score"] = 0.0
            candidates_by_id[chunk_key] = merged
        merged = candidates_by_id[chunk_key]
        merged["keyword_rank"] = rank
        merged["rrf_score"] += 1.0 / (60 + rank)

    # 3、按融合分数从高到低排。原COSINE分数与BM25分数含义不同，不能直接相加。
    # sorted是Python排序API；负号表示分数降序，同分时按构建/片段编号稳定排序。
    fused_candidates = sorted(
        candidates_by_id.values(),
        key=lambda candidate: (
            -candidate["rrf_score"],
            candidate["build_id"],
            candidate["chunk_id"],
        ),
    )
    return fused_candidates[:limit]


async def recheck_candidates(
    knowledge_client: KnowledgeIO,
    investigation,
    knowledge_permission,
    selected_candidates,
):
    """第7步：请Java核准准备读取的资料版本。

    为什么需要：查询期间资料可能被撤回；相关性高不代表当前仍有权引用。

    参数: KnowledgeIO客户端、本案身份及临时授权、知识许可、RRF选中的候选。
    返回: Java核准结果，含validatedAt读取时刻；Java拒绝时立即停止，后续不读正文。
    """
    if not selected_candidates:
        return {"validatedAt": knowledge_permission["validatedAt"]}
    # 同一资料可能命中多个片段。Java按版本和构建核准，因此先去重，保持请求稳定。
    document_pairs = set()
    for candidate in selected_candidates:
        document_pairs.add((str(candidate["document_version_id"]), candidate["build_id"]))
    document_references = []
    for version_id, build_id in sorted(document_pairs):
        document_references.append({"versionId": version_id, "buildId": build_id})
    return await knowledge_client.validate_candidates(
        investigation, knowledge_permission["knowledgeScopeHash"], document_references
    )


async def read_originals(search, state, runtime):
    """第8步：取得命中原文和相关上下文，返回引用及是否仍有缺口。

    为什么需要：Milvus命中只是候选；回到已发布原文核对后，才可展示原句和出处。
    完整小节放不下时仍返回能放下的片段，并明确说明可能缺少条件或例外。
    参数: search包含前七步输出；state保存本轮缓存；runtime提供PostgreSQL连接。
    返回: 已合并的原文回执。正文在facts[].value，文档、片段和行号在facts[].reference。
    """
    permission = search["permission"]
    # 1、按RRF前3名回PG。load_matching_sections先保留命中，再补整节或有限邻片。
    # 片段数量和Token都受预算约束；缺少整节时返回局部原文，不伪装成完整政策。
    try:
        status, facts = await load_matching_sections(
            runtime["store"],
            state["knowledgeRun"],
            permission,
            search["catalog"],
            search["fused"][:3],
        )
    except psycopg.Error as error:
        raise AppError(
            "KNOWLEDGE_STORE_UNAVAILABLE", "知识原文暂时无法读取，请检查PostgreSQL", 503
        ) from error
    # 2、用Java核准的时间和范围绑定原文；这些字段由程序填写，不交给模型编造。
    result = {
        "complete": True,
        "basisHash": permission["basisHash"],
        "knowledgeScopeHash": permission["knowledgeScopeHash"],
        "observedAt": search["readPermission"]["validatedAt"],
        "retrievalStatus": status,
        "contextLimited": status == "CONTEXT_INSUFFICIENT",
        # 命中角色放回执：同一片段下轮可能从邻片变为命中，但证据内容和编号不能变化。
        "matchedChunks": [
            {"buildId": item["build_id"], "chunkId": item["chunk_id"]}
            for item in search["fused"][:3]
        ],
        "facts": facts,
    }
    # 3、保留前端已有的候选排名和引用展示；计时与字段转换在出口完成，不穿插在主方法中。
    trace = {
        "query": search["query"],
        "buildIds": list(search["catalog"]),
        "inputTokens": search["embedding"]["inputTokens"],
        "denseHits": search["dense"]["hits"],
        "keywordHits": search["keyword"]["hits"],
        "fusedCandidates": search["fused"],
        "denseDurationMs": search["embedding"]["durationMs"] + search["dense"]["durationMs"],
        "keywordDurationMs": search["keyword"]["durationMs"],
        "durationMs": round((monotonic() - search["startedAt"]) * 1000),
    }
    record_search_result(state, result, trace)
    # 4、多轮合并也优先保留命中，避免再次按整节丢掉已读取的局部原文。
    return merge_retrievals(state["knowledgeReceipts"], permission["indexConfig"])


def record_search_result(state, knowledge_result, retrieval_trace):
    """在出口保存本轮缓存和可展示的检索轨迹，不再负责查询或生成回答。

    参数: 图状态、带出处的原文结果、主方法在出口集中整理的两路候选/融合结果/用量/耗时。
    为什么需要：前端已有双路排名和引用展示，且重复检索应复用本轮结果。
    返回: 无。仅登记已有页面字段与缓存，不再创建额外的调试摘要或逐条日志。
    """
    # 主方法保存的是完整候选；页面只需要编号、分数和名次，不能把内部向量或连接信息返回。
    dense_rows = []
    for rank, candidate in enumerate(retrieval_trace["denseHits"], start=1):
        dense_rows.append(
            {
                "buildId": candidate["build_id"],
                "chunkId": candidate["chunk_id"],
                "score": candidate["score"],
                "rank": rank,
            }
        )
    keyword_rows = []
    for rank, candidate in enumerate(retrieval_trace["keywordHits"], start=1):
        keyword_rows.append(
            {
                "buildId": candidate["build_id"],
                "chunkId": candidate["chunk_id"],
                "score": candidate["score"],
                "rank": rank,
            }
        )
    fused_rows = []
    for candidate in retrieval_trace["fusedCandidates"]:
        fused_rows.append(
            {
                "buildId": candidate["build_id"],
                "chunkId": candidate["chunk_id"],
                "denseRank": candidate["dense_rank"],
                "keywordRank": candidate["keyword_rank"],
                "rrfScore": candidate["rrf_score"],
            }
        )
    state["knowledgeCache"][retrieval_trace["query"]] = knowledge_result
    state["knowledgeReceipts"].append(knowledge_result)
    state["retrievals"].append(
        {
            "query": retrieval_trace["query"],
            "status": knowledge_result["retrievalStatus"],
            "buildIds": retrieval_trace["buildIds"],
            "retrievalMode": "DENSE_BM25_RRF_V1",
            "rrfK": 60,
            "denseHits": dense_rows,
            "keywordHits": keyword_rows,
            "fusedCandidates": fused_rows,
            "hitChunkIds": [
                candidate["chunk_id"] for candidate in retrieval_trace["fusedCandidates"]
            ],
            # returnedChunkIds来自真正读到的原文；它可能包含补全小节时增加的相邻片段。
            "returnedChunkIds": [
                fact["reference"]["chunkId"] for fact in knowledge_result["facts"]
            ],
            "inputTokens": retrieval_trace["inputTokens"],
            "denseDurationMs": retrieval_trace["denseDurationMs"],
            "keywordDurationMs": retrieval_trace["keywordDurationMs"],
            "durationMs": retrieval_trace["durationMs"],
        }
    )
    state["toolCalls"].append(
        {
            "toolName": "search_knowledge",
            "status": "SUCCEEDED",
            "reused": False,
            "observedAt": knowledge_result["observedAt"],
            "durationMs": retrieval_trace["durationMs"],
            "evidenceIds": [fact["evidenceId"] for fact in knowledge_result["facts"]],
        }
    )


def validate_knowledge_report(state: dict, runtime: dict) -> dict | None:
    """参数: 本轮模型候选、真实检索回执及许可。返回: 逐字校验过引文的解释草稿或明确缺口。

    逐字核对证明引文确实存在，不能证明模型所有解释都正确；因此页面仍要求客服确认。
    """
    draft = state["candidate"].knowledge
    if not runtime.get("includeKnowledge"):
        if draft is not None:
            raise AppError("KNOWLEDGE_NOT_REQUESTED", "未允许知识检索，不能交付政策解释", 422)
        return None
    if not state["knowledgeReceipts"]:
        if draft is not None:
            raise AppError("KNOWLEDGE_NOT_RETRIEVED", "尚未取得原文，不能声称已查询到指引", 422)
        return {
            "knowledgeStatus": "NOT_USED",
            "guidance": [],
            "citations": [],
            "knowledgeGap": None,
            "evidence": [],
            "retrievals": [],
        }
    if draft is None:
        raise AppError("KNOWLEDGE_REPORT_REQUIRED", "已检索资料，必须交代解释或缺少什么依据", 422)
    scope = state["knowledgeScope"]
    receipt = merge_retrievals(state["knowledgeReceipts"], scope["indexConfig"])
    result = verify_guidance(draft, receipt, scope)
    if result["knowledgeStatus"] == "CONFLICT":
        result["knowledgeGap"] = {
            "code": "KNOWLEDGE_CONFLICT",
            "detail": draft.knowledgeMissingReason.strip()
            or "资料存在不同说法，请客服核对完整原文后再解释。",
        }
    # observedAt表示这一轮读取时刻；版本、标题、行号均来自已核对的reference，不由模型编造。
    result["evidence"] = [
        {**fact, "observedAt": receipt["observedAt"]} for fact in receipt["facts"]
    ]
    result["retrievals"] = state["retrievals"]
    return result
