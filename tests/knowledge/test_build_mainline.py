"""知识构建六步主线的离线回归：真实切分，外部调用和数据库写入使用替身。"""

import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID

import pytest

from app.errors import AppError
from app.knowledge import build_queue, worker
from app.knowledge.build_service import BuildService, binding
from app.knowledge.parser import parse_document
from app.knowledge.settings import digest


@pytest.fixture
def build_example(monkeypatch):
    """参数: pytest提供的方法替换器。返回: 一份固定资料及可记录操作顺序的边界替身。

    不替换process_build或它的业务步骤函数，确保测试执行真正的六步主线。
    只隔离Java、MinIO、Embedding、Milvus和PostgreSQL，不连接真实服务或产生费用。
    """
    raw = "# W20退款说明\n\n渠道处理中表示尚未得到退款成功回执。".encode()
    build_id = UUID("3d500544-f164-4e96-9c36-035408359fd1")
    fixed = {
        "buildId": str(build_id),
        "documentId": "8",
        "versionId": "11",
        "sourceHash": hashlib.sha256(raw).hexdigest(),
        "sourceSize": len(raw),
        "mediaType": "text/markdown",
        "indexProfile": "KB_BAILIAN_HYBRID_V2",
        "title": "W20退款说明",
        "modelCode": "W20",
    }
    source = {**fixed, "taskHash": digest(fixed)}
    task = {
        "build_id": build_id,
        "source": fixed,
        "task_hash": source["taskHash"],
        "normalized_hash": None,
        "repair_pending": False,
    }
    original_text, chunks = parse_document(raw, source)
    operation = UUID("3e579a62-d3c9-49fb-9936-8e4f5bb9bbf8")
    texts = [chunk["text"] for chunk in chunks]
    chunk_ids = [chunk["chunk_id"] for chunk in chunks]
    embedding_answer = {"vectors": [[1.0] for _ in chunks], "inputTokens": 9}
    records = [{"chunk_id": chunk["chunk_id"], "text": chunk["text"]} for chunk in chunks]
    manifest = "a" * 64

    io = SimpleNamespace(
        source=AsyncMock(return_value=source),
        check_collection_ready=AsyncMock(),
        download=AsyncMock(return_value=raw),
        embed=AsyncMock(return_value=embedding_answer),
        upsert=AsyncMock(),
        verify=AsyncMock(),
    )
    queue = SimpleNamespace(
        save_chunks=AsyncMock(),
        next_embedding=AsyncMock(side_effect=[(operation, chunk_ids, texts), None]),
        finish_embedding=AsyncMock(),
        index_records=AsyncMock(return_value=(records, manifest)),
        finish_build=AsyncMock(),
    )
    # 统一记录跨客户端、数据库的调用顺序，不依赖日志文字或业务辅助方法名称。
    operations = Mock()
    for name, boundary in vars(io).items():
        operations.attach_mock(boundary, name)
    for name, boundary in vars(queue).items():
        monkeypatch.setattr(build_queue, name, boundary)
        operations.attach_mock(boundary, name)
    store = object()
    return SimpleNamespace(
        service=BuildService(store, io),
        task=task,
        source=source,
        io=io,
        queue=queue,
        operations=operations,
        original_text=original_text,
        chunks=chunks,
        operation=operation,
        texts=texts,
        embedding_answer=embedding_answer,
        records=records,
        manifest=manifest,
    )


async def test_first_build_saves_chunks_and_vectors_before_publishing_index(build_example):
    """参数: 固定资料及边界替身。返回: 验证首次构建的实际切分结果和六步处理顺序。"""
    example = build_example
    await worker.process_build(example.service, example.task)

    example.queue.save_chunks.assert_awaited_once_with(
        example.service.store, example.task, example.original_text, example.chunks
    )
    example.io.embed.assert_awaited_once_with(example.source["indexProfile"], example.texts)
    example.queue.finish_embedding.assert_awaited_once_with(
        example.service.store,
        example.task,
        example.operation,
        result=example.embedding_answer,
    )
    example.io.upsert.assert_awaited_once_with(example.source["indexProfile"], example.records)
    example.io.verify.assert_awaited_once_with(example.source["indexProfile"], example.records)
    example.queue.finish_build.assert_awaited_once_with(
        example.service.store, example.task, manifest=example.manifest
    )
    # 许可允许在关键位置重复核对；它每次必须查询同一份固定资料，不能换成其他版本。
    assert example.io.source.await_count >= 2
    assert all(
        request == call(binding(example.task["source"]))
        for request in example.io.source.await_args_list
    )
    business_order = [
        name
        for name, _, _ in example.operations.mock_calls
        if name not in {"source", "next_embedding"}
    ]
    assert business_order == [
        "check_collection_ready",
        "download",
        "save_chunks",
        "embed",
        "finish_embedding",
        "index_records",
        "upsert",
        "verify",
        "finish_build",
    ]


async def test_saved_document_reuses_chunks_and_only_generates_pending_vectors(build_example):
    """参数: 已保存全文摘要的任务。返回: 恢复时不重新下载切分，但仍完成待生成向量和索引。"""
    example = build_example
    example.task["normalized_hash"] = hashlib.sha256(example.original_text.encode()).hexdigest()

    await worker.process_build(example.service, example.task)

    example.io.download.assert_not_awaited()
    example.queue.save_chunks.assert_not_awaited()
    example.io.embed.assert_awaited_once()
    example.io.verify.assert_awaited_once()
    example.queue.finish_build.assert_awaited_once()


async def test_index_repair_uses_saved_vectors_without_embedding_charge(build_example):
    """参数: 已有原文及确认向量的索引修复任务。返回: 修复只重写、核对索引，不调用模型。"""
    example = build_example
    example.task["normalized_hash"] = hashlib.sha256(example.original_text.encode()).hexdigest()
    example.task["repair_pending"] = True

    await worker.process_build(example.service, example.task)

    example.io.download.assert_not_awaited()
    example.queue.next_embedding.assert_not_awaited()
    example.io.embed.assert_not_awaited()
    example.queue.finish_embedding.assert_not_awaited()
    example.io.upsert.assert_awaited_once()
    example.io.verify.assert_awaited_once()
    example.queue.finish_build.assert_awaited_once()


async def test_invalid_collection_stops_before_downloading_or_spending(build_example):
    """参数: Milvus集合配置不匹配的任务。返回: 提前停止，不下载、不切分、不支付模型费用。"""
    example = build_example
    example.io.check_collection_ready.side_effect = AppError(
        "KNOWLEDGE_INDEX_SCHEMA_MISMATCH", "集合配置不匹配", 503
    )

    with pytest.raises(AppError) as rejected:
        await worker.process_build(example.service, example.task)

    assert rejected.value.code == "KNOWLEDGE_INDEX_SCHEMA_MISMATCH"
    example.io.download.assert_not_awaited()
    example.queue.save_chunks.assert_not_awaited()
    example.queue.next_embedding.assert_not_awaited()
    example.io.embed.assert_not_awaited()
    example.queue.finish_build.assert_not_awaited()


async def test_incomplete_index_cannot_be_marked_ready(build_example):
    """参数: 写入成功但完整回读失败的任务。返回: 不把尚未核验完整的资料登记为技术READY。"""
    example = build_example
    example.io.verify.side_effect = AppError("KNOWLEDGE_INDEX_INCOMPLETE", "完整清单缺少片段", 503)

    with pytest.raises(AppError) as rejected:
        await worker.process_build(example.service, example.task)

    assert rejected.value.code == "KNOWLEDGE_INDEX_INCOMPLETE"
    example.io.upsert.assert_awaited_once()
    example.io.verify.assert_awaited_once()
    example.queue.finish_build.assert_not_awaited()
