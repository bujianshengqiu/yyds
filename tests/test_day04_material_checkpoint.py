"""在专用 PostgreSQL schema 验证材料图、原账本、执行代次与原生加密检查点；不产生模型费用。"""

import asyncio
import base64
import json
import secrets
import sys
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4, uuid5

import pytest
from pydantic import SecretStr

from app.errors import AppError
from app.materials import graph
from app.materials import store as material_store
from app.persistence.checkpoints import for_run
from app.schemas.material import MaterialRunRequest
from tests.test_day04_material_files import material, pdf_bytes
from tests.test_day04_material_model import VisionModel
from tests.test_day04_material_rules import vision_result
from tests.test_storage_day01 import employee, expire_lease

MATERIAL_BASIS = "b" * 64
REFERENCE_BASIS = "a" * 64


def delivery_receipt(code):
    """参数: 实际单据工具码。返回: 同一原快照的完整背景或其交付字段子集。"""
    values = [
        ("PURCHASE:1", "purchase.modelCode", "W20"),
        ("DEVICE:1", "device.serialNo", "SN10"),
        ("DEVICE:1", "device.snNamespace", "MAKER"),
        ("DELIVERY:1", "delivery.serialNo", "SN10"),
        ("DELIVERY:1", "delivery.snNamespace", "MAKER"),
        ("DELIVERY:1", "delivery.isCurrent", True),
        ("DELIVERY:1", "delivery.status", "DELIVERED"),
        ("DELIVERY:1", "delivery.deliveredAt", "2026-11-21T10:00:00+08:00"),
    ]
    facts = [
        {
            "sourceKey": source,
            "sourceVersion": "3",
            "fieldPath": field,
            "value": value,
            "allowedUsages": ["CASE_SUMMARY", "BLOCKER_REASON", "NEXT_ACTION"],
        }
        for source, field, value in values
        if code == "case-context" or field.startswith("delivery.")
    ]
    return {
        "basisHash": REFERENCE_BASIS,
        "complete": True,
        "projectionVersion": "CASE_BRIEF_V1",
        "observedAt": "2026-11-23T00:00:00+00:00",
        "facts": facts,
        "requiredObservations": [],
        "allowedSuggestedActions": [],
        "blockerIds": [],
    }


class MaterialJava:
    """只替代 Java 和私有对象下载；正式 service 仍负责组合依据、存证和执行资格校验。"""

    def __init__(self, raw):
        """参数: 已固定原件。返回: 无，初始化外部读取次数。"""
        self.raw = raw
        self.tools = []
        self.downloads = 0
        self.validations = 0

    async def reference_tool(self, run, grant, code, operation, basis):
        """参数: 父任务和单据独立授权。返回: 原 CASE_BRIEF 回执，不接收组合摘要充当单据摘要。"""
        assert grant["runId"] == str(uuid5(run["run_id"], "delivery-reference"))
        assert grant["toolProfile"] == "CASE_BRIEF_V1"
        assert basis == (None if code == "case-context" else REFERENCE_BASIS)
        self.tools.append(code)
        return delivery_receipt(code)

    async def validate(self, run, binding):
        """参数: 当前任务和双域固定绑定。返回: 双摘要有效时刻；组合依据不向任一域冒充原摘要。"""
        assert binding["materialBasisHash"] == MATERIAL_BASIS
        assert binding["referenceBasisHash"] == REFERENCE_BASIS
        assert binding["compositeBasisHash"] == run["basis_hash"]
        assert run["basis_hash"] not in {MATERIAL_BASIS, REFERENCE_BASIS}
        self.validations += 1
        return datetime.now(UTC)

    async def read(self, run, binding, source):
        """参数: 固定原件。返回: 仅供本次下载的许可，不把短 URL 保存到任务。"""
        assert source in binding["materialScope"]["materials"]
        return deepcopy(source)

    async def download(self, permit):
        """参数: 取件许可。返回: 固定原件，记录恢复时是否重复下载。"""
        self.downloads += 1
        return self.raw


async def queued_material(store, *, pages=2, replies=None):
    """参数: 隔离存储、页数和可选回复。返回: 已固定双授权并由原 Worker 队列领取的材料任务。"""
    raw = pdf_bytes(pages)
    source = {
        **material(raw, "application/pdf"),
        "sourceKind": "CUSTOMER_PROVIDED",
        "objectVersionId": "fixed-object-v1",
        "reviewStatus": "UNREVIEWED",
        "replacesMaterialId": None,
    }
    body = MaterialRunRequest(
        requestId=uuid4(), caseId="38", expectedCaseVersion=7, materialIds=["31"]
    )
    model_config = {"provider": "test", "name": "vision-fixture", "maxOutputTokens": 4000}
    run, _ = await store.create(
        employee(), body, model_config, "material-test", material_input=body.model_dump(mode="json")
    )
    grant = {
        "runId": str(run["run_id"]),
        "grantId": str(uuid4()),
        "generation": 1,
        "expiresAt": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        "status": "ACTIVE",
        "toolProfile": "MATERIAL_EXTRACT_V1",
        "projectionVersion": "MATERIAL_INPUT_V1",
        "basisHash": MATERIAL_BASIS,
        "materialScope": {"caseVersion": 7, "materials": [source]},
    }
    grant["referenceGrant"] = {
        "runId": str(uuid5(run["run_id"], "delivery-reference")),
        "grantId": str(uuid4()),
        "generation": 1,
        "expiresAt": grant["expiresAt"],
        "status": "ACTIVE",
        "toolProfile": "CASE_BRIEF_V1",
    }
    await store.authorize(run["run_id"], grant)
    claimed = await store.claim("material-worker", run["run_id"])
    state = SimpleNamespace(
        store=store,
        material_client=MaterialJava(raw),
        vision_model=VisionModel(
            replies if replies is not None else [json.dumps(vision_result())] * pages
        ),
        checkpoint_key=SecretStr(base64.b64encode(secrets.token_bytes(32)).decode()),
    )
    return state, claimed


@pytest.mark.integration
async def test_six_pages_use_original_queue_attempts_and_encrypted_page_store(store):
    """参数: 专用测试库。返回: 六页均执行，账本仅含两次事实工具和六次视觉，原件和页图不明文保存。"""
    state, run = await queued_material(store, pages=6)
    await graph.investigate_material(state, run)
    done = await store.owned(run["run_id"], employee())
    report = store.report(done)
    assert done["status"] == "SUCCEEDED" and done["model_call_count"] == 6
    assert done["used_tokens"] == 90 and done["reserved_tokens"] == 0
    assert done["tool_call_count"] == 2 and state.material_client.tools == [
        "case-context",
        "delivery-chain",
    ]
    assert report["processedPageCount"] == 6 and len(report["candidates"]) == 12
    assert {item["status"] for item in report["report"]["comparisons"]} == {"MATCH"}
    assert len(await material_store.load_pages(store, run)) == 6
    with store.connect() as db:
        rows = db.execute(
            "SELECT png_ciphertext FROM material_page WHERE run_id=%s", (run["run_id"],)
        ).fetchall()
        assert len(rows) == 6 and all(b"PNG" not in bytes(row["png_ciphertext"]) for row in rows)
        attempts = db.execute(
            "SELECT status,result_ciphertext FROM attempt WHERE run_id=%s", (run["run_id"],)
        ).fetchall()
        assert len(attempts) == 8 and {row["status"] for row in attempts} == {"SUCCEEDED"}
        assert all(b"SN10" not in bytes(row["result_ciphertext"]) for row in attempts)


@pytest.mark.integration
def test_native_encrypted_checkpoint_resumes_paid_page_after_worker_reclaim(store, monkeypatch):
    """参数: 专用库和替换器。返回: 原生检查点加密保存，接手后回放已确认页并拒绝旧执行。"""
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(resume_paid_page(store, monkeypatch), loop_factory=factory)


async def resume_paid_page(store, monkeypatch):
    """参数: 隔离库与替换器。返回: 无，精确中断在视觉回执落账后、提取节点写入检查点前。"""
    state, first = await queued_material(store)
    original = graph.read_candidates
    stopped = False

    async def exit_after_receipt(services, run, page, basis):
        """参数: 当前视觉调用。返回: 原候选；首次付费回执确认后模拟进程退出。"""
        nonlocal stopped
        candidates = await original(services, run, page, basis)
        if not stopped:
            stopped = True
            raise ConnectionError("页回执已入账，图节点还未提交")
        return candidates

    monkeypatch.setattr(graph, "read_candidates", exit_after_receipt)
    async with for_run(state, first) as saver:
        with pytest.raises(ConnectionError, match="已入账"):
            await graph.investigate_material(state, first, checkpointer=saver)
    assert state.vision_model.calls == 1
    with store.connect() as db:
        rows = db.execute(
            "SELECT blob FROM checkpoint_blobs WHERE thread_id=%s AND blob IS NOT NULL",
            (str(first["run_id"]),),
        ).fetchall()
        assert rows and all(b"SN10" not in bytes(row["blob"]) for row in rows)
    expire_lease(store, first)
    assert await store.recover_one() == 1
    second = await store.claim("material-replacement", first["run_id"])
    assert second["execution_epoch"] > first["execution_epoch"]
    assert second["version"] > first["version"]
    with pytest.raises(AppError) as old_worker:
        await material_store.check_execution(store, first)
    assert old_worker.value.code == "LEASE_LOST"
    async with for_run(state, second) as saver:
        await graph.investigate_material(state, second, checkpointer=saver)
    done = await store.owned(second["run_id"], employee())
    assert done["status"] == "SUCCEEDED" and done["model_call_count"] == 2
    assert done["used_tokens"] == 30 and state.vision_model.calls == 2
    assert state.material_client.downloads == 1 and len(state.material_client.tools) == 2
    assert len(store.report(done)["candidates"]) == 4


@pytest.mark.integration
async def test_unknown_visual_response_keeps_reservation_and_requires_manual_reconciliation(store):
    """参数: 专用测试库。返回: 视觉结果未明保留预占；租约到期后转人工，不再次外发该页。"""
    state, run = await queued_material(store, pages=1, replies=[TimeoutError()])
    with pytest.raises(AppError) as error:
        await graph.investigate_material(state, run)
    assert error.value.code == "MODEL_OUTCOME_UNKNOWN"
    expire_lease(store, run)
    assert await store.recover_one() == 1
    waiting = await store.owned(run["run_id"], employee())
    assert waiting["status"] == "WAIT_MANUAL" and waiting["reserved_tokens"] > 0
    assert waiting["used_tokens"] == 0 and waiting["report_ciphertext"] is None
    assert await store.claim("cannot-repay", run["run_id"]) is None
    assert state.vision_model.calls == 1


@pytest.mark.integration
async def test_late_known_visual_reply_settles_fee_but_lost_worker_cannot_publish(store):
    """参数: 专用测试库。返回: 执行代次被收回后迟到回执仍可记费，原 Worker 无权继续或发布。"""
    state, run = await queued_material(store, pages=2)
    original = state.vision_model.ainvoke

    async def lose_execution_before_reply(messages):
        """参数: 已外发消息。返回: 视觉原回复，期间模拟任务被收回执行权。"""
        answer = await original(messages)
        with store.connect() as db:
            db.execute(
                "UPDATE run SET execution_epoch=execution_epoch+1,version=version+1 "
                "WHERE run_id=%s",
                (run["run_id"],),
            )
        return answer

    state.vision_model.ainvoke = lose_execution_before_reply
    with pytest.raises(AppError) as error:
        await graph.investigate_material(state, run)
    assert error.value.code == "LEASE_LOST"
    current = await store.owned(run["run_id"], employee())
    assert current["used_tokens"] == 15 and current["reserved_tokens"] == 0
    assert current["report_ciphertext"] is None and state.vision_model.calls == 1
