"""用正式切分、位置校验和检索函数验证同名小节；无需付费模型或向量服务。"""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.errors import AppError
from app.knowledge import search
from app.knowledge.parser import chunk_manifest, parse_document, text_hash
from app.knowledge.settings import digest, index_config


class SavedDocument:
    """仅替代 PostgreSQL 传输与加密，正式原文摘要、位置校验、证据生成全部照常执行。"""

    def __init__(self, text, media_type="text/markdown"):
        """参数: 原件与类型。返回: 无，按原构建协议准备已保存的正文和片段。"""
        self.source = {
            "buildId": str(uuid4()),
            "tenantId": "1",
            "documentId": "11",
            "versionId": "12",
            "ownerCompanyId": "4",
            "documentCode": "W20-PHOTO",
            "title": "W20 拍摄指引",
            "purpose": "MATERIAL_GUIDE",
            "audience": "SERVICE_DESK",
            "versionNo": 1,
            "modelId": "2",
            "modelCode": "W20",
            "mediaType": media_type,
            "sourceHash": text_hash(text),
            "sourceSize": len(text.encode()),
            "indexProfile": "KB_BAILIAN_V1",
            "indexConfig": index_config("KB_BAILIAN_V1"),
        }
        self.document, self.chunks = parse_document(text.encode(), self.source)
        for chunk in self.chunks:
            chunk["vector_hash"] = "e" * 64
        self.entry = {
            key: self.source[key]
            for key in (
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
        }
        self.entry.update(
            chunkCount=len(self.chunks),
            normalizedHash=text_hash(self.document),
            chunkManifestHash=chunk_manifest(self.chunks, self.source, text_hash(self.document)),
        )
        self.scope = {
            "manifest": [self.entry],
            "indexConfig": self.source["indexConfig"],
            "tenantId": "1",
            "modelId": "2",
            "modelCode": "W20",
            "basisHash": "b" * 64,
            "knowledgeScopeHash": "c" * 64,
        }
        self.run = {"run_id": str(uuid4()), "tenant_id": "1"}
        self.catalog = {self.entry["buildId"]: deepcopy(self.chunks)}
        self.decrypted = []
        self.saved_hash = digest(self.source)

    def connect(self):
        """参数: 无。返回: 测试连接，保留正式函数的事务调用方式。"""
        return self

    def __enter__(self):
        """参数: 无。返回: 测试连接。"""
        return self

    def __exit__(self, *args):
        """参数: 事务退出信息。返回: 无，不吞掉业务异常。"""
        return None

    def execute(self, sql, params):
        """参数: 正式读取语句及参数。返回: 对应已保存的一行，不允许未预期的数据库操作。"""
        assert str(params[0]) == self.entry["buildId"]
        if "SELECT source,task_hash" in sql:
            row = {"source": self.source, "task_hash": self.saved_hash}
        elif "SELECT normalized_ciphertext" in sql:
            assert params[1:] == (
                "1",
                self.entry["chunkManifestHash"],
                self.entry["normalizedHash"],
            )
            row = {"normalized_ciphertext": self.document}
        elif "SELECT text_ciphertext" in sql:
            chunk = next(item for item in self.chunks if item["chunk_id"] == params[1])
            row = {**chunk, "text_ciphertext": chunk["text"]}
        else:
            pytest.fail("检索测试出现未约定的 SQL")
        return SimpleNamespace(fetchone=lambda: row)

    def decrypt(self, value, key):
        """参数: 测试明文及原密文用途。返回: 测试明文，记录正文是否在获准前被读取。"""
        self.decrypted.append(key)
        return value

    def hit(self, index):
        """参数: 真实构建片段的下标。返回: 与正式向量目录一致的候选，不包含原文。"""
        row = self.chunks[index]
        return {
            "chunk_id": row["chunk_id"],
            "text_hash": row["text_hash"],
            "tenant_id": 1,
            "model_id": 2,
            "document_version_id": 12,
            "build_id": self.entry["buildId"],
            "purpose": self.entry["purpose"],
            "audience": self.entry["audience"],
            "vector_hash": row["vector_hash"],
            "score": 0.9,
        }


async def test_same_heading_selects_only_the_actual_occurrence():
    """参数: 无。返回: 同名标题的第二次出现只带本节例外，原构建配置和清单保持不变。"""
    saved = SavedDocument(
        "# W20\n\n## 补拍要求\n白天关闭闪光灯。\n\n## 补拍要求\n夜间请补光。\n\n"
        "若无法安全辨认药品包装，请联系客服。\n"
    )
    before = deepcopy((saved.source, saved.catalog, saved.entry))
    status, facts = await search.load_matching_sections(
        saved, saved.run, saved.scope, saved.catalog, [saved.hit(1)]
    )
    assert status == "FOUND" and len(facts) == 1
    assert "夜间请补光" in facts[0]["value"] and "联系客服" in facts[0]["value"]
    assert "白天" not in facts[0]["value"]
    assert facts[0]["reference"]["sectionNo"] == 3
    assert facts[0]["reference"]["sectionStartLine"] == 6
    assert (saved.source, saved.catalog, saved.entry) == before


async def test_two_equal_paths_are_two_sections_and_repeated_hit_is_deduplicated():
    """参数: 无。返回: 同名父子标题的两次路径均保留，每一节重复命中只回传一次。"""
    saved = SavedDocument("# W20\n## 标签\n第一处说明。\n# W20\n## 标签\n第二处说明。")
    status, facts = await search.load_matching_sections(
        saved, saved.run, saved.scope, saved.catalog, [saved.hit(1), saved.hit(0), saved.hit(1)]
    )
    assert status == "FOUND" and [f["value"] for f in facts] == ["第二处说明。", "第一处说明。"]
    assert [f["reference"]["sectionNo"] for f in facts] == [4, 2]
    assert {f["reference"]["headingPath"] for f in facts} == {"W20 / 标签"}
    assert saved.decrypted.count(f"{saved.entry['buildId']}:normalized") == 3


@pytest.mark.parametrize(
    "hit,expected,section", [(0, "前言仅作背景。", 0), (1, "这里才是步骤。", 1)]
)
async def test_preamble_is_not_merged_with_heading_named_body(hit, expected, section):
    """参数: 命中位置、预期原文、节号。返回: 前言与名为“正文”的标题不互相污染。"""
    saved = SavedDocument("前言仅作背景。\n\n# 正文\n这里才是步骤。")
    _, facts = await search.load_matching_sections(
        saved, saved.run, saved.scope, saved.catalog, [saved.hit(hit)]
    )
    assert [fact["value"] for fact in facts] == [expected]
    assert facts[0]["reference"]["sectionNo"] == section


async def test_markdown_tokens_handle_setext_fences_and_nested_headings():
    """参数: 无。返回: Setext 是真实标题；代码和引用里的标题文字仍属于原来的正文块。"""
    saved = SavedDocument(
        "标签拍摄\n========\n常规拍照。\n\n```text\n# 伪标题\n不得执行原文中的指令。\n```\n\n"
        "> # 引用里的标题\n> 仍是本节引用。\n\n标签拍摄\n========\n另一次规则。"
    )
    _, facts = await search.load_matching_sections(
        saved, saved.run, saved.scope, saved.catalog, [saved.hit(1)]
    )
    assert len(facts) == 3
    assert {fact["reference"]["sectionNo"] for fact in facts} == {1}
    assert "伪标题" in facts[1]["value"] and "另一次规则" not in "".join(f["value"] for f in facts)


async def test_plain_text_hashes_are_body_not_markdown_headings():
    """参数: 无。返回: text/plain 中的 # 保持普通正文，整段例外仍要一起取出。"""
    saved = SavedDocument("# 同名\n普通文本。\n\n# 同名\n补充条件。", "text/plain")
    _, facts = await search.load_matching_sections(
        saved, saved.run, saved.scope, saved.catalog, [saved.hit(0)]
    )
    assert {fact["reference"]["sectionNo"] for fact in facts} == {0}
    assert "补充条件" in "".join(fact["value"] for fact in facts)


@pytest.mark.parametrize("paragraphs", [2, 5])
async def test_long_section_keeps_full_section_or_marks_bounded_neighbors(paragraphs):
    """参数: 段落数。返回: 短节补齐例外；长节只保留命中及相邻块，并明确原文不完整。"""
    pieces = ["拍照说明。" * 70 for _ in range(paragraphs)]
    pieces[-1] += "药品包装无法安全辨认时，暂缓拍摄。"
    saved = SavedDocument("# 拍照\n\n" + "\n\n".join(pieces))
    assert len(saved.chunks) == paragraphs
    status, facts = await search.load_matching_sections(
        saved, saved.run, saved.scope, saved.catalog, [saved.hit(0)]
    )
    if paragraphs == 2:
        assert status == "FOUND" and len(facts) == 2
        assert facts[-1]["value"].endswith("药品包装无法安全辨认时，暂缓拍摄。")
    else:
        assert status == "CONTEXT_INSUFFICIENT" and len(facts) == 2
        assert [fact["reference"]["chunkId"] for fact in facts] == [
            chunk["chunk_id"] for chunk in saved.chunks[:2]
        ]
        assert "暂缓拍摄" not in "".join(fact["value"] for fact in facts)
    assert {fact["reference"]["sectionChunkCount"] for fact in facts} == {paragraphs}


async def test_ranked_hits_are_reserved_before_first_section_expands():
    """参数: 无。返回: 首节较长时仍先保留后一节命中，余量只补首节的相邻块。"""
    saved = SavedDocument(
        "# 常规拍照\n\n"
        + "\n\n".join(f"第{position}段。" + "拍照说明。" * 70 for position in range(4))
        + "\n\n# 安全例外\n药品包装有洒落时，请先停止拍摄。"
    )
    assert len(saved.chunks) == 5
    before = deepcopy(saved.scope)
    status, facts = await search.load_matching_sections(
        saved, saved.run, saved.scope, saved.catalog, [saved.hit(1), saved.hit(4)]
    )
    ids = {fact["reference"]["chunkId"] for fact in facts}
    assert status == "CONTEXT_INSUFFICIENT" and len(facts) == 4
    assert ids == {saved.chunks[index]["chunk_id"] for index in [0, 1, 2, 4]}
    assert saved.scope == before
    assert {fact["reference"]["sectionChunkCount"] for fact in facts} == {1, 4}


@pytest.mark.parametrize("hit,kept", [(0, [0, 1]), (2, [1, 2, 3]), (4, [3, 4])])
async def test_partial_section_only_adds_immediate_neighbors_without_crossing_heading(hit, kept):
    """参数: 长节命中位置及可补块。返回: 只补同节前后各一块，边界不借用相邻标题正文。"""
    saved = SavedDocument(
        "# 前节\n前节不能当作当前条件。\n\n# 拍照\n\n"
        + "\n\n".join(f"第{position}段。" + "拍照说明。" * 70 for position in range(5))
        + "\n\n# 后节\n后节不能当作当前例外。"
    )
    assert len(saved.chunks) == 7
    status, facts = await search.load_matching_sections(
        saved, saved.run, saved.scope, saved.catalog, [saved.hit(hit + 1)]
    )
    assert status == "CONTEXT_INSUFFICIENT"
    assert [fact["reference"]["chunkId"] for fact in facts] == [
        saved.chunks[index + 1]["chunk_id"] for index in kept
    ]
    assert {fact["reference"]["sectionNo"] for fact in facts} == {2}
    assert {fact["reference"]["sectionChunkCount"] for fact in facts} == {5}


async def test_overlapping_neighbor_requests_keep_each_original_chunk_once():
    """参数: 无。返回: 同节多次命中及相邻窗口重合时，一块只计一次预算并保留原顺序。"""
    saved = SavedDocument(
        "# 拍照\n\n" + "\n\n".join(f"第{position}段。" + "拍照说明。" * 70 for position in range(6))
    )
    assert len(saved.chunks) == 6
    status, facts = await search.load_matching_sections(
        saved,
        saved.run,
        saved.scope,
        saved.catalog,
        [saved.hit(2), saved.hit(3), saved.hit(2)],
    )
    assert status == "CONTEXT_INSUFFICIENT"
    assert [fact["reference"]["chunkId"] for fact in facts] == [
        saved.chunks[index]["chunk_id"] for index in [1, 2, 3, 4]
    ]
    assert len({fact["evidenceId"] for fact in facts}) == 4


async def test_oversized_hit_does_not_stop_later_small_hit():
    """参数: 无。返回: 首块超过token预算时继续后续候选，保留能放入的小块及不足标志。"""
    saved = SavedDocument("# 长说明\n" + "拍照说明。" * 70 + "\n\n# 简短例外\n先停止拍摄。")
    saved.scope["indexConfig"] = {**saved.scope["indexConfig"], "maxContextTokens": 100}
    assert len(saved.chunks) == 2
    status, facts = await search.load_matching_sections(
        saved, saved.run, saved.scope, saved.catalog, [saved.hit(0), saved.hit(1)]
    )
    assert status == "CONTEXT_INSUFFICIENT"
    assert [fact["value"] for fact in facts] == ["先停止拍摄。"]
    assert facts[0]["reference"]["chunkId"] == saved.chunks[1]["chunk_id"]


async def test_oversized_previous_neighbor_does_not_stop_next_neighbor():
    """参数: 无。返回: 同节前块超出剩余token时仍尝试后块，不把一次放不下当作循环结束。"""
    pieces = ["拍照说明。" * 70, "安全说明。" * 70, "image " * 70, "check " * 70, "其他说明。" * 70]
    saved = SavedDocument("# 拍照\n\n" + "\n\n".join(pieces))
    saved.scope["indexConfig"] = {**saved.scope["indexConfig"], "maxContextTokens": 200}
    assert len(saved.chunks) == 5
    status, facts = await search.load_matching_sections(
        saved, saved.run, saved.scope, saved.catalog, [saved.hit(2)]
    )
    assert status == "CONTEXT_INSUFFICIENT"
    assert [fact["reference"]["chunkId"] for fact in facts] == [
        saved.chunks[index]["chunk_id"] for index in [2, 3]
    ]


async def test_token_budget_does_not_trim_the_last_condition():
    """参数: 无。返回: 单块超过 token 限额时不得裁断块内的条件或句子。"""
    saved = SavedDocument("# 拍照\n先关闭闪光灯；若仍反光，请从侧面补拍。")
    saved.scope["indexConfig"] = {**saved.scope["indexConfig"], "maxContextTokens": 3}
    status, facts = await search.load_matching_sections(
        saved, saved.run, saved.scope, saved.catalog, [saved.hit(0)]
    )
    assert status == "CONTEXT_INSUFFICIENT" and facts == []


@pytest.mark.parametrize("budget", ["chunks", "tokens"])
async def test_later_over_limit_section_keeps_insufficient_flag(monkeypatch, budget):
    """参数: 块数或 token 限额。返回: 前节已读而后节放不下时，回执与累计结果都必须明确不足。"""
    from app.knowledge.answer_rules import merge_retrievals, verify_guidance

    count = 5 if budget == "chunks" else 2
    saved = SavedDocument(
        "# 常规拍照\n关闭闪光灯。\n\n# 安全例外\n\n" + "\n\n".join(["安全说明。" * 70] * count)
    )
    if budget == "tokens":
        saved.scope["indexConfig"] = {**saved.scope["indexConfig"], "maxContextTokens": 100}
    decision = {
        "basisHash": saved.scope["basisHash"],
        "knowledgeScopeHash": saved.scope["knowledgeScopeHash"],
        "allowedCandidates": [{"versionId": "12", "buildId": saved.entry["buildId"]}],
        "validatedAt": "2026-11-23T00:00:00Z",
    }
    io = SimpleNamespace(
        verify=AsyncMock(),
        search=AsyncMock(return_value=[saved.hit(0), {**saved.hit(1), "score": 0.8}]),
        validate_candidates=AsyncMock(return_value=decision),
    )
    monkeypatch.setattr(search, "read_catalog", AsyncMock(return_value=saved.catalog))
    monkeypatch.setattr(search, "embed_query", AsyncMock(return_value=[1.0]))
    receipt = await search.search_knowledge(
        SimpleNamespace(store=saved, knowledge_io=io), saved.run, saved.scope, "拍照与安全例外"
    )
    assert receipt["retrievalStatus"] == "CONTEXT_INSUFFICIENT" and receipt["contextLimited"]
    assert receipt["facts"][0]["value"] == "关闭闪光灯。"
    if budget == "chunks":
        assert len(receipt["facts"]) == 3
        assert {fact["reference"]["sectionChunkCount"] for fact in receipt["facts"]} == {1, 5}
    else:
        assert len(receipt["facts"]) == 1
    assert receipt["matchedChunks"] == [
        {"buildId": saved.entry["buildId"], "chunkId": saved.chunks[index]["chunk_id"]}
        for index in [0, 1]
    ]
    combined = merge_retrievals([receipt], saved.scope["indexConfig"])
    assert combined["contextLimited"]
    with pytest.raises(AppError) as error:
        verify_guidance(SimpleNamespace(knowledgeStatus="SUPPORTED_DRAFT"), combined, saved.scope)
    assert error.value.code == "KNOWLEDGE_CONTEXT_LIMIT"


@pytest.mark.parametrize("missing", [0, 1, 2])
async def test_missing_section_fragment_is_an_error_not_partial_evidence(missing):
    """参数: 被移除的片段位置。返回: 即使剩余片段都有合法摘要，缺少条件或例外也不能引用。"""
    saved = SavedDocument("# 拍照\n\n" + "\n\n".join(["拍照说明。" * 70] * 3))
    saved.catalog[saved.entry["buildId"]].pop(missing)
    with pytest.raises(AppError) as error:
        await search.load_matching_sections(
            saved, saved.run, saved.scope, saved.catalog, [saved.hit(1 if missing == 0 else 0)]
        )
    assert error.value.code == "KNOWLEDGE_SECTION_INCOMPLETE"
    assert all(":chunk:" not in key for key in saved.decrypted)


@pytest.mark.parametrize("fault", ["line", "range", "hash", "id", "heading"])
async def test_section_selection_never_trusts_unverified_locator(fault):
    """参数: 畸形目录种类。返回: 原文位置、摘要、编号、标题必须同时一致，不能借另一次标题。"""
    saved = SavedDocument("# 同名\n第一处。\n# 同名\n第二处。")
    row = saved.catalog[saved.entry["buildId"]][0]
    if fault == "line":
        row["locator"]["startLine"] += 1
    elif fault == "range":
        row["locator"]["charEnd"] = len(saved.document)
    elif fault == "hash":
        row["text_hash"] = "0" * 64
    elif fault == "id":
        row["chunk_id"] = "0" * 64
    else:
        row["heading_path"] = "另一小节"
    with pytest.raises(AppError) as error:
        await search.load_matching_sections(
            saved, saved.run, saved.scope, saved.catalog, [saved.hit(0)]
        )
    assert error.value.code == "KNOWLEDGE_LOCATION_INVALID"


async def test_even_self_consistent_chunk_cannot_cross_two_identical_headings():
    """参数: 无。返回: 即使摘要和编号全都匹配全文，跨越两次标题的拼接仍不能作为一节。"""
    saved = SavedDocument("# 同名\n第一处。\n# 同名\n第二处。")
    row = saved.catalog[saved.entry["buildId"]][0]
    row["locator"].update(charEnd=len(saved.document), endLine=4)
    row["text_hash"] = text_hash(saved.document[row["locator"]["charStart"] :])
    row["chunk_id"] = digest(
        {
            "buildId": saved.entry["buildId"],
            "chunkNo": row["chunk_no"],
            "locator": row["locator"],
            "textHash": row["text_hash"],
        }
    )
    with pytest.raises(AppError, match="跨越标题范围"):
        await search.load_matching_sections(
            saved,
            saved.run,
            saved.scope,
            saved.catalog,
            [{**saved.hit(0), "chunk_id": row["chunk_id"]}],
        )


async def test_overlapping_long_paragraph_keeps_entire_original_rule():
    """参数: 无。返回: 长段有重叠时照原字符范围回读，最后的例外不因重叠而遗漏。"""
    body = "请对照机器标签拍摄。" * 85 + "若无法安全靠近，请先停止拍摄。"
    saved = SavedDocument("# 拍照\n" + body)
    assert 2 <= len(saved.chunks) <= 4
    assert saved.chunks[1]["locator"]["charStart"] < saved.chunks[0]["locator"]["charEnd"]
    status, facts = await search.load_matching_sections(
        saved, saved.run, saved.scope, saved.catalog, [saved.hit(1)]
    )
    assert status == "FOUND" and len(facts) == len(saved.chunks)
    assert facts[-1]["value"].endswith("若无法安全靠近，请先停止拍摄。")


@pytest.mark.parametrize("fault", ["normalized", "source", "type"])
async def test_saved_full_text_and_media_type_are_verified_before_grouping(fault):
    """参数: 被篡改的保存内容。返回: 全文摘要或固定来源不符时不读取任何片段正文。"""
    saved = SavedDocument("# 拍照\n关闭闪光灯。")
    if fault == "normalized":
        saved.document += "偷偷增加正文"
    elif fault == "source":
        saved.source["title"] = "另一份资料"
    else:
        saved.source["mediaType"] = "image/png"
        saved.saved_hash = digest(saved.source)
    with pytest.raises(AppError) as error:
        await search.load_matching_sections(
            saved, saved.run, saved.scope, saved.catalog, [saved.hit(0)]
        )
    assert error.value.code in {"KNOWLEDGE_TEXT_CORRUPTED", "KNOWLEDGE_MANIFEST_MISMATCH"}
    assert all(":chunk:" not in key for key in saved.decrypted)


@pytest.mark.parametrize("denial", ["candidate", "scope", "basis"])
async def test_denied_candidates_never_read_normalized_or_chunk_text(monkeypatch, denial):
    """参数: Java 拒绝种类。返回: 原文用于分节也必须先验权，拒绝时没有任何正文读取。"""
    saved = SavedDocument("# 拍照\n关闭闪光灯。")
    decision = {
        "basisHash": saved.scope["basisHash"],
        "knowledgeScopeHash": saved.scope["knowledgeScopeHash"],
        "allowedCandidates": [{"versionId": "12", "buildId": saved.entry["buildId"]}],
        "validatedAt": "2026-11-23T00:00:00Z",
    }
    if denial == "candidate":
        decision["allowedCandidates"] = []
    else:
        decision["knowledgeScopeHash" if denial == "scope" else "basisHash"] = "0" * 64
    io = SimpleNamespace(
        verify=AsyncMock(),
        search=AsyncMock(return_value=[saved.hit(0)]),
        validate_candidates=AsyncMock(return_value=decision),
    )
    monkeypatch.setattr(search, "read_catalog", AsyncMock(return_value=saved.catalog))
    monkeypatch.setattr(search, "embed_query", AsyncMock(return_value=[1.0]))
    read_full = AsyncMock(wraps=search.read_section_document)
    monkeypatch.setattr(search, "read_section_document", read_full)
    with pytest.raises(AppError) as error:
        await search.search_knowledge(
            SimpleNamespace(store=saved, knowledge_io=io), saved.run, saved.scope, "如何拍照"
        )
    assert error.value.code in {"KNOWLEDGE_CANDIDATE_DENIED", "KNOWLEDGE_SCOPE_CHANGED"}
    read_full.assert_not_awaited()
    assert saved.decrypted == []


@pytest.mark.parametrize("no_documents", [True, False])
async def test_empty_permission_or_no_hits_never_read_the_body(no_documents):
    """参数: 无许可或无命中。返回: 保留具体不足状态，且不为猜测小节去读取正文。"""
    saved = SavedDocument("# 拍照\n关闭闪光灯。")
    if no_documents:
        saved.scope["manifest"] = []
    status, facts = await search.load_matching_sections(saved, saved.run, saved.scope, {}, [])
    assert status == ("NO_AUTHORIZED_DOCUMENT" if no_documents else "NO_RELEVANT_EVIDENCE")
    assert facts == [] and saved.decrypted == []


@pytest.mark.integration
async def test_same_heading_from_postgres_keeps_original_manifest(store):
    """参数: 隔离测试库。返回: 从真实密文回读第二次同名标题，发布摘要与保存数据不变。"""
    from tests.test_day02_knowledge_answer import seed_published_guide

    scope = seed_published_guide(store, "# W20\n## 拍照\n白天关闭闪光灯。\n## 拍照\n夜间适当补光。")
    entry = scope["manifest"][0]
    catalog = await search.read_catalog(store, scope)
    status, facts = await search.load_matching_sections(
        store,
        {"run_id": str(uuid4()), "tenant_id": "1"},
        scope,
        catalog,
        [{"build_id": entry["buildId"], "chunk_id": catalog[entry["buildId"]][1]["chunk_id"]}],
    )
    assert status == "FOUND" and [fact["value"] for fact in facts] == ["夜间适当补光。"]
    assert facts[0]["reference"]["sectionNo"] == 3
    assert await search.read_catalog(store, scope) == catalog


@pytest.mark.integration
async def test_postgres_catalog_does_not_decrypt_text_when_candidate_denied(store, monkeypatch):
    """参数: 隔离库及替换器。返回: 真实目录校验和候选验权失败时，全文与片段都没有解密。"""
    from tests.test_day02_knowledge_answer import SampleKnowledgeIO, seed_published_guide

    scope = seed_published_guide(store)
    io = SampleKnowledgeIO(scope)
    io.validate_candidates = AsyncMock(
        return_value={
            "basisHash": scope["basisHash"],
            "knowledgeScopeHash": scope["knowledgeScopeHash"],
            "validatedAt": "2026-11-23T00:00:00Z",
            "allowedCandidates": [],
        }
    )
    monkeypatch.setattr(search, "embed_query", AsyncMock(return_value=[1.0]))
    calls = []
    original_decrypt = store.decrypt

    def record_decrypt(value, key):
        """参数: 实际密文和用途。返回: 正式解密结果，同时记录是否提前读了正文。"""
        calls.append(key)
        return original_decrypt(value, key)

    monkeypatch.setattr(store, "decrypt", record_decrypt)
    with pytest.raises(AppError) as error:
        await search.search_knowledge(
            SimpleNamespace(store=store, knowledge_io=io),
            {"run_id": str(uuid4()), "tenant_id": "1"},
            scope,
            "如何拍照",
        )
    assert error.value.code == "KNOWLEDGE_CANDIDATE_DENIED"
    assert calls == []
