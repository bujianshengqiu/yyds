"""使用正式ASGI路由验证主动结束接口，只替换Service，不启动网络服务。"""

from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from app.api import diagnosis_sessions as api
from app.schemas.diagnosis_assist import DiagnosisHandoff
from tests.diagnosis_sessions.test_diagnosis_routes import BASE, HEADERS


@pytest.mark.parametrize("invalid", [None, "version", "confirmed", "reason", "extra"])
async def test_handoff_route_validates_input_then_calls_service(route_app, monkeypatch, invalid):
    """参数: 应用、替换器和错误字段。返回: 无；正常传原身份/版本，错误输入不进入交接业务。"""
    application, resources, *_ = route_app
    handler = AsyncMock(return_value={"status": "NEEDS_MANUAL", "stopReason": "STAFF_REQUESTED"})
    monkeypatch.setattr(api, "request_handoff", handler)
    body = {
        "requestId": str(uuid4()),
        "expectedVersion": 1,
        "reason": "请求人工继续",
        "confirmed": True,
    }
    if invalid == "version":
        body["expectedVersion"] = 0
    elif invalid == "confirmed":
        body["confirmed"] = False
    elif invalid == "reason":
        body["reason"] = ""
    elif invalid == "extra":
        body["history"] = []
    sid = str(uuid4())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.post(BASE + f"/{sid}/handoff", headers=HEADERS, json=body)
    if invalid:
        assert response.status_code == 422
        handler.assert_not_awaited()
    else:
        assert response.status_code == 200
        args = handler.await_args.args
        assert isinstance(args[0], DiagnosisHandoff)
        assert args[1:3] == (HEADERS["Authorization"], "4")
        assert args[4] is resources and args[5] == sid
