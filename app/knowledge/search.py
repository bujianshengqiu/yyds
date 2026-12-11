"""模型只给出检索词。查询先按 buildId 核索引，Milvus 找 chunkId，Java 同意后才回库取原文。"""

import asyncio
import hashlib
import math
import re
from uuid import UUID, uuid5

from app.errors import AppError
from app.knowledge.search_store import (
    check_confirmed_query_cost,
    check_embedding_budget,
    read_catalog,
    read_section,
    read_section_document,
)


async def search_knowledge(runtime, run, scope, query):
    """参数: 服务资源、任务、发布清单与问题。返回: 已验证的资料片段和检索结果。"""
    async with asyncio.timeout(30):
        # 1. 先查 PostgreSQL。清单中的 buildId 决定可以搜索哪些文档版本，尚未读取任何原文。
        catalog = await read_catalog(runtime.store, scope)
        profiles = sorted({item["indexProfile"] for item in scope["manifest"]})
        groups = []
        for profile in profiles:
            # 2. 先核完整份许可清单。即使最后一本资料的索引损坏，也不会提前为第一组模型付费。
            entries = [entry for entry in scope["manifest"] if entry["indexProfile"] == profile]
            records = await verify_indexes(runtime.knowledge_io, scope, entries, catalog)
            groups.append((profile, entries, records))
        rankings = []
        for profile, entries, records in groups:
            # 各组使用自己的模型编码同一个问题，只在匹配的向量空间内比较相似度。
            vector = await embed_query(runtime, run, scope, profile, query, entries)
            hits = await runtime.knowledge_io.search(profile, vector, scope)
            check_candidates(hits, records)
            if not hits:
                # 空命中也要确认索引还在；服务故障不能伪装成“没有相关资料”。
                current = await read_catalog(runtime.store, scope)
                await verify_indexes(runtime.knowledge_io, scope, entries, current)
            rankings.append(sorted(hits, key=lambda hit: (-hit["score"], hit["chunk_id"])))
        # 3. 候选只有片段编号、版本和分数。按每组的名次交替取候选，再请 Java 复核即将读取的文档。
        candidates = merge_candidates(rankings, scope["indexConfig"]["searchCandidates"])
        refs = sorted(
            {(str(hit["document_version_id"]), str(hit["build_id"])) for hit in candidates}
        )
        requested = [{"versionId": version, "buildId": build} for version, build in refs]
        decision = await runtime.knowledge_io.validate_candidates(
            run, scope["knowledgeScopeHash"], requested
        )
        if (
            decision.get("basisHash") != scope["basisHash"]
            or decision.get("knowledgeScopeHash") != scope["knowledgeScopeHash"]
        ):
            raise AppError("KNOWLEDGE_SCOPE_CHANGED", "读原文前案件或知识授权已变化", 409)
        if decision.get("allowedCandidates") != requested:
            allowed = decision.get("allowedCandidates")
            if (
                not isinstance(allowed, list)
                or len(allowed) != len(requested)
                or any(ref not in allowed for ref in requested)
            ):
                raise AppError(
                    "KNOWLEDGE_CANDIDATE_DENIED",
                    "本次命中的文档版本未全部获准读取",
                    403,
                )
        # 4. 回到PostgreSQL，先保留命中，再补整节或有限邻片；局部原文也返回并标明缺口。
        status, facts = await load_matching_sections(runtime.store, run, scope, catalog, candidates)
        return {
            "complete": True,
            "basisHash": scope["basisHash"],
            "knowledgeScopeHash": scope["knowledgeScopeHash"],
            "observedAt": decision["validatedAt"],
            "retrievalStatus": status,
            "contextLimited": status == "CONTEXT_INSUFFICIENT",
            "matchedChunks": [
                {"buildId": item["build_id"], "chunkId": item["chunk_id"]} for item in candidates
            ],
            "facts": facts,
        }


async def verify_indexes(io, scope, entries, catalog):
    """确认获准资料的片段已完整写入Milvus，再允许调用Embedding检索。

    参数: io是本项目KnowledgeIO客户端；scope包含Java确认的租户和型号；
        entries是获准资料版本列表；catalog是按buildId分组的PostgreSQL片段目录，
        形如{构建编号: [{chunk_id: 片段编号, text_hash: 正文摘要, vector_hash: 向量摘要}]}。
    返回: 预期索引记录列表。每条包含片段应有的租户、型号、版本、用途和摘要，
        后续用它检查查询命中是否真的属于这份资料；本方法不返回正文，也不生成问题向量。
    """
    expected_index_records = []
    for document_version in entries:
        # 1、用Java批准的buildId找到PostgreSQL目录；一个构建可能包含很多片段。
        build_id = document_version["buildId"]
        chunk_catalog = catalog[build_id]
        records_for_one_build = []
        for chunk in chunk_catalog:
            # 2、把文档身份和片段身份组合起来，得到“Milvus中这条记录应该是什么样”。
            # Java提供租户/型号/版本/用途；PostgreSQL提供片段编号与摘要，均不由模型填写。
            records_for_one_build.append(
                {
                    "tenant_id": int(scope["tenantId"]),
                    "model_id": int(scope["modelId"]),
                    "document_version_id": int(document_version["versionId"]),
                    "build_id": build_id,
                    "purpose": document_version["purpose"],
                    "audience": document_version["audience"],
                    "text_hash": chunk["text_hash"],
                    "chunk_id": chunk["chunk_id"],
                    "vector_hash": chunk["vector_hash"],
                }
            )
        # 3、verify是本项目vectors.py中的方法：读取Milvus并逐条核对这份构建。
        # 若发布清单有10片而索引只剩9片，应报告索引异常，不能把漏查误当成“公司没有规定”。
        await io.verify(document_version["indexProfile"], records_for_one_build)
        expected_index_records.extend(records_for_one_build)
    return expected_index_records


def check_candidates(hits, records):
    """用构建目录核对查询返回的候选，确认编号、归属和分数可以用于后续融合。

    参数: hits是某一路检索的候选列表，例如[{chunk_id: 片段编号, score: 0.9, ...}]；
        records是verify_indexes返回的预期索引记录，包含该片段应有的全部身份字段。
    返回: 无。全部候选通过时继续；出现陌生片段、重复片段、身份变化或异常分数时停止。
    """
    # 1、按片段编号建立查询目录。例如拿到C7后，可以直接找到C7应属于哪个构建和版本。
    expected_by_chunk_id = {}
    for record in records:
        expected_by_chunk_id[record["chunk_id"]] = record
    seen_chunk_ids = set()
    if not isinstance(hits, list) or len(hits) > 12:
        raise AppError("KNOWLEDGE_CANDIDATE_INVALID", "候选清单格式或数量不符", 503)

    for candidate in hits:
        chunk_id = candidate.get("chunk_id")
        expected_record = expected_by_chunk_id.get(chunk_id)
        # 2、目录里没有这个片段，或同一路重复返回这个片段，都不能继续参与排名。
        if not expected_record or chunk_id in seen_chunk_ids:
            raise AppError("KNOWLEDGE_CANDIDATE_INVALID", "向量命中不属于该版本的片段目录", 503)
        # 3、逐个比较租户、型号、版本、buildId、用途、受众和正文摘要。
        # 候选不携带完整向量的摘要；vector_hash已经在上一步verify中核对，此处跳过它。
        for field_name, expected_value in expected_record.items():
            if field_name == "vector_hash":
                continue
            if candidate.get(field_name) != expected_value:
                raise AppError("KNOWLEDGE_CANDIDATE_INVALID", "向量命中不属于该版本的片段目录", 503)
        # 4、分数必须是有限数字。NaN、无穷大和布尔值都不能作为排序分数。
        score = candidate.get("score")
        if type(score) not in (int, float) or not math.isfinite(score):
            raise AppError("KNOWLEDGE_CANDIDATE_INVALID", "候选缺少可比较的相似度", 503)
        seen_chunk_ids.add(chunk_id)


def merge_candidates(rankings, limit):
    """参数: 各向量模型分别排好的命中项、总数上限。返回: 轮流取各组第 1 名、第 2 名的结果。"""
    merged = []
    for position in range(max((len(group) for group in rankings), default=0)):
        for group in rankings:
            if position < len(group):
                merged.append(group[position])
            if len(merged) >= limit:
                return merged
    return merged


async def embed_query(runtime, run, scope, profile, query, entries):
    """参数: 本案运行资源、任务、型号、索引配置、检索词和授权版本。返回: 已记账的问题向量。"""
    import tiktoken

    purposes = "、".join(sorted({entry["purpose"] for entry in entries}))
    prompt = f"型号：{scope['modelCode']}；资料用途：{purposes}。检索问题：{query}"
    digest = hashlib.sha256(prompt.encode()).hexdigest()
    operation = uuid5(UUID(str(run["run_id"])), f"knowledge-query:{profile}:{digest}")
    encoder = tiktoken.get_encoding(scope["indexConfig"]["tokenizer"])
    reserve = math.ceil(len(encoder.encode_ordinary(prompt)) * 1.2) + 32
    # 先核对知识查询专用额度，再沿用任务的模型调用账本。恢复时命中成功回执即可直接使用原向量。
    await check_embedding_budget(runtime.store, run, operation, reserve)
    attempt, cached = await runtime.store.start_call(
        run, "MODEL", "knowledge-embedding", operation, scope["basisHash"], reserve
    )
    if cached is not None:
        await check_confirmed_query_cost(runtime.store, run)
        return cached["vectors"][0]
    try:
        answer = await runtime.knowledge_io.embed(profile, [prompt], query=True)
    except AppError as error:
        # 超时不代表没有扣费。平台返回明确用量时记下账单；结果不明时保留预占，禁止再次付费。
        usage = getattr(error, "input_tokens", None)
        if not getattr(error, "unknown", False) and (
            usage is not None or error.code == "EMBEDDING_BATCH_INVALID"
        ):
            # 平台已返回畸形向量时也可能已计费；没有用量就保留预占。明确未发送的请求才释放预占。
            await runtime.store.record_model_reply(
                run,
                attempt,
                {},
                usage={"total_tokens": usage},
                provider_request_id=getattr(error, "provider_id", None),
                error_code=error.code,
            )
        else:
            await runtime.store.fail_call(
                run, "MODEL", attempt, error.code, getattr(error, "unknown", True)
            )
        raise
    await runtime.store.record_model_reply(
        run,
        attempt,
        answer,
        usage={"total_tokens": answer["inputTokens"]},
        provider_request_id=answer.get("providerId"),
    )
    await check_confirmed_query_cost(runtime.store, run)
    return answer["vectors"][0]


async def load_matching_sections(store, run, scope, catalog, candidates):
    """先保留命中片段，再用剩余预算补整节或同节的前后片段。

    参数: store用于读PostgreSQL；run和scope提供本案许可；catalog是片段目录；
        candidates是按相关性排好的候选，包含build_id和chunk_id。
    返回: (检索状态, 原文证据列表)。部分原文也会返回，但状态标明CONTEXT_INSUFFICIENT。
    这里只负责选择原文，不判断客户能否退款；有相关原文不等于所有条件都已经齐全。
    """
    import tiktoken

    # 1、先区分没有获准资料和没有相关候选，这两种情况都没有可读取的原文。
    if not scope["manifest"]:
        return "NO_AUTHORIZED_DOCUMENT", []
    if not candidates:
        return "NO_RELEVANT_EVIDENCE", []
    published_by_build_id = {item["buildId"]: item for item in scope["manifest"]}
    config = scope["indexConfig"]
    token_counter = tiktoken.get_encoding(config["tokenizer"])
    sections_by_build = {}  # 同一构建只解析一次全文；chunkId可以查到所属小节。
    selected_sections = {}  # 按首次命中顺序记录小节，包括未能放下的命中。
    token_costs = {}  # (buildId, chunkId) -> 标题和该片原文实际需要的Token数。
    selected_chunks = set()
    used_tokens = 0

    # 2、第一轮：优先保留真正命中的片段。此时不补邻片，避免第一节挤掉后面的命中。
    for candidate in candidates:
        build_id = candidate["build_id"]
        entry = published_by_build_id[build_id]
        if build_id not in sections_by_build:
            # 从已核准全文按标题和字符位置找小节，不靠标题同名或chunk编号猜归属。
            document = await read_section_document(store, run, entry)
            text = document["normalizedText"]
            sections = document_sections(text, document["mediaType"])
            sections_by_build[build_id] = locate_section_chunks(
                text, build_id, sections, catalog[build_id]
            )
            check_section_coverage(text, document["mediaType"], sections)
            for row in catalog[build_id]:
                loc = row["locator"]
                original = text[loc["charStart"] : loc["charEnd"]]
                token_costs[(build_id, row["chunk_id"])] = len(
                    token_counter.encode_ordinary(
                        f"{entry['title']}\n{row['heading_path']}\n{original}"
                    )
                )

        section = sections_by_build[build_id].get(candidate["chunk_id"])
        if section is None:
            raise AppError("KNOWLEDGE_LOCATION_INVALID", "命中片段不在已核对的原文目录中", 503)
        section_key = (build_id, section["sectionNo"])
        if section_key not in selected_sections:
            selected_sections[section_key] = {
                "section": section,
                "entry": entry,
                "hitIds": [],
            }
        hit_ids = selected_sections[section_key]["hitIds"]
        if candidate["chunk_id"] in hit_ids:
            continue
        hit_ids.append(candidate["chunk_id"])
        chunk_key = (build_id, candidate["chunk_id"])
        if (
            len(selected_chunks) >= config["maxContextChunks"]
            or used_tokens + token_costs[chunk_key] > config["maxContextTokens"]
        ):
            # 这个命中放不下，不等于后面更短的命中也放不下；继续看下一项。
            continue
        selected_chunks.add(chunk_key)
        used_tokens += token_costs[chunk_key]

    # 3、第二轮：命中已经保留，再用剩余预算扩展上下文。整节优先，否则只补同节前后各一片。
    for (build_id, _), item in selected_sections.items():
        rows = item["section"]["rows"]
        retained_hits = [
            chunk_id for chunk_id in item["hitIds"] if (build_id, chunk_id) in selected_chunks
        ]
        if not retained_hits:
            continue
        missing = [
            (build_id, row["chunk_id"])
            for row in rows
            if (build_id, row["chunk_id"]) not in selected_chunks
        ]
        extra_tokens = sum(token_costs[key] for key in missing)
        if (
            len(selected_chunks) + len(missing) <= config["maxContextChunks"]
            and used_tokens + extra_tokens <= config["maxContextTokens"]
        ):
            selected_chunks.update(missing)
            used_tokens += extra_tokens
            continue

        # 整节太长时以命中位置为中心补充；不会从节首开始塞入大量不相关文字。
        # 只围绕本轮命中扩展一次，不把新增的邻片再当作起点无限向外扩展。
        neighbor_keys = []
        for position, row in enumerate(rows):
            if row["chunk_id"] not in retained_hits:
                continue
            for neighbor in (position - 1, position + 1):
                if 0 <= neighbor < len(rows):
                    neighbor_keys.append((build_id, rows[neighbor]["chunk_id"]))
        for chunk_key in neighbor_keys:
            if chunk_key in selected_chunks:
                continue
            if (
                len(selected_chunks) >= config["maxContextChunks"]
                or used_tokens + token_costs[chunk_key] > config["maxContextTokens"]
            ):
                continue
            selected_chunks.add(chunk_key)
            used_tokens += token_costs[chunk_key]

    # 4、按各节原文顺序读取选中的片段。完整chunk保持原样，引用编号和字符位置不随裁剪变化。
    # 重复chunk只读一次；切分时的重叠文字仍保留并如实计费，不修改正文来伪造更小的Token数。
    original_facts = []
    context_limited = False
    for (build_id, _), item in selected_sections.items():
        section = item["section"]
        rows = [row for row in section["rows"] if (build_id, row["chunk_id"]) in selected_chunks]
        if len(rows) != len(section["rows"]):
            context_limited = True
        if not rows:
            continue
        # read_section会再次核对状态、正文摘要和位置，再构造可点击的原文证据。
        facts = await read_section(store, run, item["entry"], rows)
        for fact in facts:
            fact["reference"].update(
                sectionNo=section["sectionNo"],
                sectionStartLine=section["sectionStartLine"],
                sectionEndLine=section["sectionEndLine"],
                sectionChunkCount=len(section["rows"]),
            )
        original_facts.extend(facts)

    # 5、返回原文与完整性两个结果。只取到局部也交付真实内容，但不能把局部标成完整政策。
    status = "CONTEXT_INSUFFICIENT" if context_limited else "FOUND"
    return status, original_facts


def document_sections(document, media_type):
    """参数: 已核对的标准化全文及原件类型。返回: 按真实标题出现位置划分的小节，前言编号为 0。"""
    from markdown_it import MarkdownIt

    if media_type not in {"text/plain", "text/markdown"}:
        raise AppError("KNOWLEDGE_LOCATION_INVALID", "已发布资料类型无法确定小节位置", 503)
    starts = [0] + [match.end() for match in re.finditer("\n", document)]
    sections = [{"sectionNo": 0, "sectionStartLine": 1, "charStart": 0, "headingPath": "正文"}]
    # 与构建使用同一种 Markdown 语法；围栏代码和引用里的 # 不会被误当成正文标题。
    headings = []
    tokens = (
        MarkdownIt("commonmark").enable("table").parse(document)
        if media_type == "text/markdown"
        else []
    )
    for index, token in enumerate(tokens):
        if token.level or token.type != "heading_open":
            continue
        level = int(token.tag[1:])
        headings = [(depth, name) for depth, name in headings if depth < level]
        headings.append((level, tokens[index + 1].content))
        sections.append(
            {
                "sectionNo": len(sections),
                "sectionStartLine": token.map[0] + 1,
                "charStart": starts[token.map[0]],
                "headingPath": " / ".join(name for _, name in headings),
            }
        )
    for index, section in enumerate(sections):
        end = sections[index + 1]["charStart"] if index + 1 < len(sections) else len(document)
        section.update(
            charEnd=end,
            sectionEndLine=document.count("\n", 0, max(0, end - 1)) + 1,
            rows=[],
        )
    return sections


def locate_section_chunks(document, build_id, sections, rows):
    """参数: 已核全文、构建号、小节范围及目录。返回: 按已验证字符位置找到的片段所属小节。"""
    from app.knowledge.settings import digest

    by_chunk = {}
    for row in rows:
        # 1. 先核目录位置与原文。只信标题文字或未经核验的行号，都可能把另一节混进来。
        loc = row["locator"]
        if (
            not isinstance(loc, dict)
            or set(loc) != {"charStart", "charEnd", "startLine", "endLine"}
            or any(type(value) is not int for value in loc.values())
        ):
            raise AppError("KNOWLEDGE_LOCATION_INVALID", "片段缺少完整的字符范围和行号", 503)
        start, end = loc["charStart"], loc["charEnd"]
        identity = {
            "buildId": build_id,
            "chunkNo": row["chunk_no"],
            "locator": loc,
            "textHash": row["text_hash"],
        }
        if (
            not 0 <= start < end <= len(document)
            or hashlib.sha256(document[start:end].encode()).hexdigest() != row["text_hash"]
            or loc["startLine"] != document.count("\n", 0, start) + 1
            or loc["endLine"] != document.count("\n", 0, end - 1) + 1
            or digest(identity) != row["chunk_id"]
            or row["chunk_id"] in by_chunk
        ):
            raise AppError(
                "KNOWLEDGE_LOCATION_INVALID",
                "片段编号、摘要或位置与已发布原文不符",
                503,
            )
        # 2. 一块正文只能落在某一次标题之后、下一次标题之前，不能跨节拼接规则。
        section = next(
            (item for item in sections if item["charStart"] <= start < end <= item["charEnd"]),
            None,
        )
        if section is None or row["heading_path"] != section["headingPath"]:
            raise AppError("KNOWLEDGE_LOCATION_INVALID", "片段跨越标题范围或标题路径不符", 503)
        section["rows"].append(row)
        by_chunk[row["chunk_id"]] = section
    return by_chunk


def check_section_coverage(document, media_type, sections):
    """参数: 已核全文、资料类型和按位置分好的目录。返回: 无；正文缺片时停止，避免漏掉条件或例外。"""
    from app.knowledge.parser import document_blocks

    starts = [0] + [match.end() for match in re.finditer("\n", document)]
    # 原有解析器识别正文、表格和代码。标题、空行和分隔线本就不构建片段，不当成缺片。
    blocks = document_blocks(document, starts, media_type)
    for start, end, _, _ in blocks:
        section = next(item for item in sections if item["charStart"] <= start < item["charEnd"])
        covered = start
        for row in section["rows"]:
            left, right = row["locator"]["charStart"], row["locator"]["charEnd"]
            if right <= covered:
                continue
            if left > covered:
                break
            covered = right
            if covered >= end:
                break
        if covered < end:
            raise AppError("KNOWLEDGE_SECTION_INCOMPLETE", "小节正文的条件或例外缺少对应片段", 503)
