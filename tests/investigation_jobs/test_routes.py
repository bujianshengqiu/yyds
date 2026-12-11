"""通过真正的HTTP JSON入口验证UUID解析，不以直接构造Python对象代替页面请求。"""

from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.api.investigation_jobs import router, service


@pytest.mark.parametrize("predecessor", [False, True])
def test_browser_uuid_strings_reach_service(monkeypatch, predecessor):
    """参数: 是否重新调查。返回: 无；页面发送字符串UUID仍保留其它字段严格校验。"""
    app = FastAPI()
    app.include_router(router)
    app.state.investigation_resources = {}

    @app.middleware("http")
    async def trace(request: Request, call_next):
        """参数: 测试HTTP请求与下一处理。返回: 附带固定追踪上下文的响应。"""
        request.state.trace_id = "test-trace"
        return await call_next(request)

    create = AsyncMock(return_value={"status": "QUEUED"})
    monkeypatch.setattr(service, "create_job", create)
    payload = {
        "requestId": str(uuid4()),
        "caseId": "60",
        "question": "查询进度",
        "includeKnowledge": False,
        "materialIds": [],
    }
    if predecessor:
        payload["predecessorRunId"] = str(uuid4())
    with TestClient(app) as client:
        response = client.post("/api/ai/case-investigation-jobs", json=payload)
        assert response.status_code == 202
        body = create.await_args.args[0]
        assert isinstance(body.requestId, UUID)
        if predecessor:
            assert isinstance(body.predecessorRunId, UUID)
        invalid = client.post(
            "/api/ai/case-investigation-jobs", json={**payload, "includeKnowledge": "false"}
        )
        assert invalid.status_code == 422
        malformed = client.post(
            "/api/ai/case-investigation-jobs", json={**payload, "requestId": "not-uuid"}
        )
        assert malformed.status_code == 422
    assert create.await_count == 1
