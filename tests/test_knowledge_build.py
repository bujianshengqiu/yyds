"""送审一份 W20 指引，覆盖构建回传、审核预览、撤回、重试、修复及并发领取。"""

import asyncio
import hashlib
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.errors import AppError
from app.knowledge import build_queue
from app.knowledge.build_api import router
from app.knowledge.build_service import BuildService, binding
from app.knowledge.parser import parse_document
from app.knowledge.settings import digest
from app.knowledge.worker import run_once


class FakeKnowledgeIO:
    """Java、MinIO、Embedding 与 Milvus 的确定性替身；任务和片段仍实际写入 PostgreSQL。"""

    def __init__(self):
        """参数: 无。返回: 无，准备客服能查到原文的业务文档和可信来源。"""
        self.raw = (
            "# W20\n\n## 收货材料\n申请上门时请提交购机凭证。"
            "\n\n## 例外\n已备案的延保单可免交凭证。"
        ).encode()
        self.fixed = {
            "buildId": str(uuid4()),
            "documentId": "8",
            "versionId": "11",
            "tenantId": "1",
            "ownerCompanyId": "4",
            "sourceHash": hashlib.sha256(self.raw).hexdigest(),
            "sourceSize": len(self.raw),
            "mediaType": "text/markdown",
            "modelId": "3",
            "modelCode": "W20",
            "indexProfile": "KB_BAILIAN_V1",
            "title": "W20 指引",
            "purpose": "GUIDE",
            "audience": "SERVICE",
            "indexConfig": {
                "maxBatchSize": 10,
                "maxEmbeddingAttempts": 64,
                "maxEmbeddingTokens": 100000,
            },
        }
        self.embeds = 0
        self.reports = []
        self.cancelled = False
        self.fail_report = False
        self.index = {}

    async def source(self, command):
        """参数: 原投递引用。返回: 当前版本与临时地址，模拟编辑员撤回后的 Java 拒绝。"""
        if self.cancelled:
            raise AppError("BUILD_CANCELLED", "已撤回", 409)
        assert command == binding(self.fixed)
        return {
            **self.fixed,
            "taskHash": digest(self.fixed),
            "readUrl": "signed-url",
            "urlExpiresAt": "expiry",
        }

    async def download(self, source):
        """参数: 核准的资料。返回: 固定版本的原始字节。"""
        return self.raw

    async def check_collection_ready(self, profile):
        """参数: 索引配置。返回: 无，确认使用固定集合。"""
        assert profile == self.fixed["indexProfile"]

    async def embed(self, profile, texts):
        """参数: 目标模型和当前批次的原文。返回: 每块的向量及明确的费用回执。"""
        import struct

        self.embeds += 1
        vec = [1.0] + [0.0] * 1535
        checksum = hashlib.sha256(struct.pack("<1536f", *vec)).hexdigest()
        return {
            "vectors": [vec for _ in texts],
            "vectorHashes": [checksum for _ in texts],
            "inputTokens": 9,
        }

    async def upsert(self, profile, records):
        """参数: 仅含元数据和向量的记录。返回: 无，用不可变片段号写入模拟索引。"""
        assert all("text" not in record for record in records)
        self.index = {item["chunk_id"]: item for item in records}

    async def verify(self, profile, records):
        """参数: 完整构建记录。返回: 无，确认每个片段确实已经写入。"""
        assert all(item["chunk_id"] in self.index for item in records)

    async def report(self, payload):
        """参数: 构建终态。返回: 无；可模拟 Java 已收到消息、AI 却没收到应答的情况。"""
        self.reports.append(payload)
        if self.fail_report:
            raise AppError("KNOWLEDGE_SOURCE_TIMEOUT", "回执未到", 503)


def test_parser_overlap_locations_and_review():
    """参数: 无。返回: 检查长段确实有重叠，连续重复字符与中文行号能还原到同一原文。"""
    io = FakeKnowledgeIO()
    raw = ("# 处理规则\r\n\r\n" + "甲乙丙丁" * 290 + "\r\n\n## 第二节\n单独处理").encode()
    source = {**io.fixed, "sourceHash": hashlib.sha256(raw).hexdigest(), "sourceSize": len(raw)}
    text, chunks = parse_document(raw, source)
    assert len(chunks) >= 4
    a, b = [c["locator"] for c in chunks[:2]]
    assert 0 < a["charEnd"] - b["charStart"] <= 80 and a["startLine"] == 3
    for c in chunks:
        assert text[c["locator"]["charStart"] : c["locator"]["charEnd"]] == c["text"]
    assert len({c["chunk_id"] for c in chunks}) == len(chunks)
    assert parse_document(raw, source) == (text, chunks)
    with pytest.raises(AppError, match="摘要"):
        parse_document(raw, {**source, "sourceHash": "f" * 64})
    code = ("\x60\x60\x60py\n" + "参数" * 3000 + "\n\x60\x60\x60").encode()
    with pytest.raises(AppError, match="表格或代码"):
        parse_document(
            code,
            {**source, "sourceHash": hashlib.sha256(code).hexdigest(), "sourceSize": len(code)},
        )


@pytest.mark.integration
async def test_build_replay_preview_repair_and_report(store):
    """参数: 隔离测试库。返回: 验证从 Java 送审到回传可恢复，索引修复不会再次调用模型。"""
    io = FakeKnowledgeIO()
    service = BuildService(store, io)
    command = binding(io.fixed)
    uid = command["buildId"]
    reference = {k: v for k, v in command.items() if k != "buildId"}
    rows = await asyncio.gather(service.submit(command), service.submit(command))
    assert [r["status"] for r in rows] == ["QUEUED", "QUEUED"]
    with pytest.raises(AppError, match="等待"):
        await service.preview(uid, reference)

    assert await run_once(service, "worker-a")
    assert (await service.status(uid))["status"] == "READY" and io.embeds == 1
    preview = await service.preview(uid, reference)
    assert len(preview["chunks"]) == 2
    assert {c["chunkId"] for c in preview["chunks"]} == set(io.index)
    assert "例外" in preview["normalizedText"]
    with store.connect() as db:
        source = db.execute("SELECT source FROM knowledge_build").fetchone()["source"]
        assert "readUrl" not in source and "urlExpiresAt" not in source
        for r in db.execute("SELECT text_ciphertext FROM knowledge_chunk"):
            assert "凭证".encode() not in bytes(r["text_ciphertext"])
    with pytest.raises(AppError, match="版本"):
        await service.preview(uid, {**reference, "versionId": "22"})
    io.fail_report = True
    await run_once(service, "worker-a")
    assert (await service.status(uid))["reportStatus"] == "PENDING"
    io.fail_report = False
    with store.connect() as db:
        db.execute("UPDATE knowledge_build SET next_at=now()")
    await run_once(service, "worker-b")
    assert (await service.status(uid))["reportStatus"] == "ACKED" and io.reports[0] == io.reports[1]
    io.index.clear()
    op = {**reference, "operationId": str(uuid4()), "action": "REPAIR_INDEX"}
    receipt = await service.control(uid, op)
    assert receipt["status"] == "APPLIED"
    await run_once(service, "worker-b")
    assert await service.control(uid, op) == receipt and io.embeds == 1 and len(io.index) == 2
    assert (await service.preview(uid, reference)) == preview


@pytest.mark.integration
async def test_expired_owner_and_withdrawn_source(store):
    """参数: 隔离测试库。返回: 任务只允许一位领取者；撤回后不得计算向量或进入审核。"""
    io = FakeKnowledgeIO()
    service = BuildService(store, io)
    command = binding(io.fixed)
    await service.submit(command)
    a, b = await asyncio.gather(build_queue.claim(store, "a"), build_queue.claim(store, "b"))
    assert bool(a) != bool(b)
    with store.connect() as db:
        db.execute("UPDATE knowledge_build SET lease_until=now()-interval '1 second'")
    io.cancelled = True
    await run_once(service, "c")
    with pytest.raises(AppError, match="领取资格"):
        await build_queue.finish_build(store, a or b, manifest="invalid")
    assert (await service.status(command["buildId"]))["status"] == "CANCELLED"
    assert io.embeds == 0


def test_build_ingress_rejects_before_processing():
    """参数: 无。返回: 即使提交的是无效 JSON，也必须先检查独立的 Java 服务身份。"""
    app = FastAPI()
    app.include_router(router)
    app.state.knowledge_build_token = "integrator"
    app.state.builds = SimpleNamespace()

    @app.exception_handler(AppError)
    async def error_handler(request, error):
        """参数: HTTP 请求及业务异常。返回: 可断言的固定错误码。"""
        from fastapi.responses import JSONResponse

        return JSONResponse({"code": error.code}, status_code=error.status)

    with TestClient(app) as client:
        path = "/internal/ai/knowledge-builds"
        assert client.post(path, content="broken").status_code == 401
        headers = {"X-Service-Token": "integrator"}
        assert (
            client.post(path, headers=headers, content='{"buildId":1,"buildId":2}').json()["code"]
            == "DUPLICATE_JSON_KEY"
        )
        assert client.post(path, headers=headers, content="x" * 65537).status_code == 413


@pytest.mark.integration
async def test_withdraw_during_embedding_only_records_charge(store):
    """参数: 隔离测试库。返回: 已发送的两块资料撤回后，保留实际费用，不能拿迟到的向量发布。"""
    io = FakeKnowledgeIO()
    service = BuildService(store, io)
    command = binding(io.fixed)
    await service.submit(command)
    normal_embed = io.embed

    async def revoke_after_dispatch(profile, texts):
        """参数: 已送出的付费模型批次。返回: 正常回执，同时模拟在等待期间 Java 撤回此版本。"""
        result = await normal_embed(profile, texts)
        io.cancelled = True
        return result

    io.embed = revoke_after_dispatch
    await run_once(service, "paid-worker")
    status = await service.status(command["buildId"])
    assert status["status"] == "CANCELLED" and status["settledTokens"] == 9
    assert status["reservedTokens"] == 0 and not io.index
    with store.connect() as db:
        assert not db.execute(
            "SELECT 1 FROM knowledge_chunk WHERE vector_hash IS NOT NULL"
        ).fetchone()


@pytest.mark.integration
async def test_unknown_batch_manual_retry_preserves_prior_budget(store):
    """参数: 隔离测试库。返回: 手动重试允许新一轮尝试，原来回执不明的预留费用仍存在。"""
    from app.knowledge.vectors import EmbeddingError

    io = FakeKnowledgeIO()
    normal_embed = io.embed
    service = BuildService(store, io)
    ref = binding(io.fixed)
    await service.submit(ref)

    async def timeout(profile, texts):
        """参数: 已外发的一批输入。返回: 无，模拟等不到回执且用量不明。"""
        raise EmbeddingError("EMBEDDING_TRANSPORT_UNKNOWN", "无回执", unknown=True)

    io.embed = timeout
    for _ in range(3):
        with store.connect() as db:
            db.execute("UPDATE knowledge_build SET next_at=now()")
        await run_once(service, "worker")
    failed = await service.status(ref["buildId"])
    assert failed["errorCode"] == "KNOWLEDGE_UNKNOWN_RETRY_EXHAUSTED"
    assert failed["status"] == "FAILED" and failed["reservedTokens"] > 0
    # 相同的按钮命令不重复排队；同一编号换个动作会被拒绝。
    cmd = {k: v for k, v in ref.items() if k != "buildId"}
    cmd.update(operationId=str(uuid4()), action="RETRY")
    receipt = await service.control(ref["buildId"], cmd)
    assert receipt["status"] == "APPLIED" and await service.control(ref["buildId"], cmd) == receipt
    with pytest.raises(AppError) as conflict:
        await service.control(ref["buildId"], {**cmd, "action": "REPAIR_INDEX"})
    assert conflict.value.code == "IDEMPOTENCY_CONFLICT"
    io.embed = normal_embed
    await run_once(service, "worker")
    final = await service.status(ref["buildId"])
    assert final["status"] == "READY" and final["reservedTokens"] == failed["reservedTokens"]
    assert final["embeddingAttempts"] == 3 and final["settledTokens"] == 9


@pytest.mark.integration
async def test_stopping_worker_saves_inflight_batch(store):
    """参数: 隔离测试库。返回: 正常停机等在途向量结算完成，接手后只补索引。"""
    io = FakeKnowledgeIO()
    normal_embed = io.embed
    service = BuildService(store, io)
    ref = binding(io.fixed)
    await service.submit(ref)
    stop = asyncio.Event()

    async def quit_after_dispatch(profile, texts):
        """参数: 外发的一批模型输入。返回: 停机信号到达后仍让本次请求完成。"""
        stop.set()
        return await normal_embed(profile, texts)

    io.embed = quit_after_dispatch
    await run_once(service, "first", stop)
    staged = await service.status(ref["buildId"])
    assert staged["status"] == "EMBEDDING" and staged["settledTokens"] == 9
    io.embed = normal_embed
    await run_once(service, "second")
    assert (await service.status(ref["buildId"]))["status"] == "READY"
    assert io.embeds == 1


@pytest.mark.integration
async def test_invalid_vector_keeps_cost_and_rolls_back_entire_batch(store):
    """参数: 隔离测试库。返回: 模型已计费但第二条向量损坏，整批都不会进入 PostgreSQL 或索引。"""
    io = FakeKnowledgeIO()
    normal = io.embed
    service = BuildService(store, io)
    ref = binding(io.fixed)
    await service.submit(ref)

    async def bad_second_vector(profile, texts):
        """参数: 正常送出的同一批片段。返回: 带真实用量但最后一条向量形状异常的回执。"""
        result = await normal(profile, texts)
        result["vectors"][-1] = [0.0]
        return result

    io.embed = bad_second_vector
    await run_once(service, "worker")
    failed = await service.status(ref["buildId"])
    assert failed["status"] == "FAILED" and failed["settledTokens"] == 9
    assert failed["reservedTokens"] == 0 and not io.index
    with store.connect() as db:
        assert not db.execute(
            "SELECT 1 FROM knowledge_chunk WHERE vector_hash IS NOT NULL"
        ).fetchone()


def test_long_sentences_use_real_boundaries():
    """参数: 无。返回: 对照售后连续规则，确认短句在句尾切分且文本覆盖连续。"""
    io = FakeKnowledgeIO()
    raw = (
        "# 边界\n" + "".join(f"第{i}条规则只说明接收检测，不承诺免费理赔。" for i in range(180))
    ).encode()
    src = {**io.fixed, "sourceSize": len(raw), "sourceHash": hashlib.sha256(raw).hexdigest()}
    doc, chunks = parse_document(raw, src)
    assert len(chunks) > 2 and all(c["text"].endswith("。") for c in chunks)
    assert chunks[-1]["locator"]["charEnd"] == len(doc)
