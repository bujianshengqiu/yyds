"""材料路由只传递业务参数；用替身验证HTTP契约，真实数据库流程在材料集成测试中验证。"""

from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from app.main import app
from app.materials import service
from app.persistence.store import workflow_versions
from app.schemas.material import MaterialRunRequest
from app.worker import check_runtime_version


@pytest.mark.parametrize(
    "ids", [["1", "1"], ["01"], ["0"], ["-1"], ["１"], ["9223372036854775808"]]
)
def test_reject_invalid_material_ids(ids):
    """参数: 有重复或不是Java正整数的材料号。返回: 校验失败，不让模糊编号进入授权。"""
    with pytest.raises(ValidationError):
        MaterialRunRequest(requestId=uuid4(), caseId="27", expectedCaseVersion=1, materialIds=ids)


async def test_material_routes_delegate_and_do_not_cache_pages(monkeypatch):
    """参数: 路由业务替身。返回: 受理202、字段正确传递、原图不缓存且不接受越权字段。"""
    run_id, page_id = uuid4(), uuid4()
    captured = []

    async def create(state, body, auth, company, trace):
        """参数: API传递的原参数。返回: 合成受理摘要，只用于路由测试。"""
        captured.append((body, auth, company, trace))
        return {"runId": str(run_id), "status": "QUEUED"}

    async def page(state, run, number, auth, company, trace):
        """参数: 原任务和页号。返回: 代表经过授权的页响应；不替代文件渲染测试。"""
        assert run == run_id and number == page_id
        return {"content": b"png-test", "metadata": {"pageId": str(number)}}

    monkeypatch.setattr(service, "create_run", create)
    monkeypatch.setattr(service, "get_page", page)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer fixture", "X-Company-Id": "4"},
    ) as client:
        body = {
            "requestId": str(uuid4()),
            "caseId": "27",
            "expectedCaseVersion": 4,
            "materialIds": ["12", "2"],
        }
        reply = await client.post("/api/ai/material-runs", json=body)
        assert reply.status_code == 202 and reply.json()["data"]["runId"] == str(run_id)
        assert captured[0][0].materialIds == ["2", "12"]
        assert captured[0][1:3] == ("Bearer fixture", "4")
        assert captured[0][3] == reply.json()["traceId"]
        invalid = await client.post("/api/ai/material-runs", json={**body, "tenantId": "another"})
        assert invalid.status_code == 422 and len(captured) == 1
        image = await client.get(f"/api/ai/material-runs/{run_id}/pages/{page_id}")
        assert image.content == b"png-test" and image.headers["cache-control"] == "no-store"
        assert image.headers["content-type"] == "image/png"


def test_worker_compares_material_snapshot_instead_of_chat_model():
    """参数: 无。返回: 材料任务用视觉快照比对，切换聊天模型不会误判材料任务。"""
    graph, prompt = workflow_versions("MATERIAL_EXTRACT_V1")
    runtime = SimpleNamespace(
        model_snapshot={"name": "chat"}, vision_snapshot={"name": "vision"}, materials_enabled=True
    )
    run = {
        "profile": "MATERIAL_EXTRACT_V1",
        "model_config": runtime.vision_snapshot,
        "graph_version": graph,
        "prompt_version": prompt,
    }
    check_runtime_version(runtime, run)
