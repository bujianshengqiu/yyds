"""HTTP接口接真实材料图和PostgreSQL底稿；只有Java与视觉平台采用明确的外部替身。"""

import base64
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from app import runtime as app_runtime
from app.main import app
from app.materials.graph import investigate_material
from tests.test_day04_material_backend import queued_material
from tests.test_day04_material_model import VisionModel
from tests.test_day04_material_rules import vision_result
from tests.test_storage_day01 import employee


@pytest.mark.integration
async def test_real_material_report_to_http_human_handoff(store, monkeypatch):
    """参数: 专用测试库和资源装配。返回: 真实图的候选可打开底稿、逐项确认及幂等完成。"""
    runtime, run, _ = await queued_material(store)
    runtime.iam.current_operator = AsyncMock(return_value=employee())
    runtime.vision_model = VisionModel([json.dumps(vision_result("QH-W20", "SN-TEST-001"))])
    await investigate_material(runtime, run)
    original = await store.owned(run["run_id"], employee())
    machine = store.report(original)
    assert original["status"] == "SUCCEEDED" and machine["requiresHuman"]
    for name, value in vars(runtime).items():
        monkeypatch.setattr(app.state, name, value, raising=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer staff", "X-Company-Id": "4"},
    ) as client:
        path = f"/api/ai/material-runs/{run['run_id']}/workbooks"
        opened = await client.post(path, json={"requestId": str(uuid4())})
        assert opened.status_code == 201, opened.text
        workbook = "/api/ai/review-workbooks/" + opened.json()["data"]["workbookId"]
        current = (await client.get(workbook)).json()["data"]
        assert current["workbookVersion"] == 1 and not current["canFinish"]
        # 模型比较为一致也不能直接完成，必须逐候选人工确认。
        refused = await client.post(
            workbook + "/finish",
            json={"requestId": str(uuid4()), "expectedVersion": 1, "reason": "试图跳过人工核对"},
        )
        assert refused.status_code == 409 and refused.json()["code"] == "REVIEW_NOT_COMPLETE"
        for candidate in machine["candidates"]:
            command = {
                "requestId": str(uuid4()),
                "expectedVersion": current["workbookVersion"],
                "candidateId": candidate["candidateId"],
                "decision": "CONFIRM_VALUE",
                "value": candidate["value"],
                "reason": "逐字核对原页确认",
                "expectedPreviousReviewId": None,
            }
            result = await client.post(workbook + "/review", json=command)
            assert result.status_code == 200, result.text
            repeated = await client.post(workbook + "/review", json=command)
            assert repeated.json()["data"]["replayed"]
            assert (
                repeated.json()["data"]["workbookVersion"]
                == result.json()["data"]["workbookVersion"]
            )
            current = (await client.get(workbook)).json()["data"]
        assert current["canFinish"]
        finish = {
            "requestId": str(uuid4()),
            "expectedVersion": current["workbookVersion"],
            "reason": "本轮原件和交付已核对",
        }
        done = await client.post(workbook + "/finish", json=finish)
        assert done.json()["data"]["status"] == "HANDOFF_READY"
        view = await client.get(workbook)
        assert view.headers["cache-control"] == "no-store"
        assert view.json()["data"]["currentReport"] == machine
        assert not view.json()["data"]["canFinish"]
        assert (
            await client.post(path, json={"requestId": str(uuid4()), "actorId": "other"})
        ).status_code == 422
    # 人工办理不修改任务版本或机器报告，也不发起第二次模型调用。
    saved = await store.owned(run["run_id"], employee())
    assert saved["version"] == original["version"] and store.report(saved) == machine
    assert len(runtime.vision_model.messages) == 1


async def test_disabling_vision_keeps_client_for_existing_authorization_cleanup(
    monkeypatch, tmp_path
):
    """参数: 不连接外部服务的设置替身。返回: 关闭新视觉任务仍保留当前查看和撤权客户端。"""
    settings = app_runtime.Settings(
        _env_file=None,
        pg_password="test-only",
        ai_service_token="test-only",
        state_aes_key_base64=base64.b64encode(b"k" * 32).decode(),
        materials_enabled=False,
        vision_enabled=False,
    )
    monkeypatch.setattr(app_runtime, "Settings", lambda **kwargs: settings)
    monkeypatch.setattr(app_runtime, "env_file", lambda: tmp_path / "no-real-env")

    @asynccontextmanager
    async def no_knowledge(*args, **kwargs):
        """参数: 装配输入。返回: 知识关闭的空资源，不连接Milvus或真实模型。"""
        yield None

    def no_model(state, model_settings, for_worker):
        """参数: 装配输入。返回: 无，不在配置测试中创建真实模型连接。"""
        state.model = None

    monkeypatch.setattr(app_runtime, "open_knowledge", no_knowledge)
    async with app_runtime.resources(configure_model=no_model) as state:
        assert not state.materials_enabled and state.vision_model is None
        assert state.material_client is not None
