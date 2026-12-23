"""案件调查页面契约测试：真实执行同步路由，外部Java/模型使用明确的协议替身。"""

import httpx
import pytest
from pydantic import SecretStr

from app.investigation_main import create_app
from app.investigation_settings import InvestigationSettings
from tests.case_investigation.test_sync_investigation import JavaScenario, ScriptedModel


@pytest.mark.parametrize(
    "case_type,stage", [("REPAIR", "WAITING_DELIVERY"), ("RETURN_REFUND", "REFUND_PENDING")]
)
async def test_sync_route_accepts_explicit_empty_future_options(case_type, stage):
    """页面提交空知识/材料选项仍走同步主线，200必须包含报告和可以找到的引用原值。"""
    scenario = JavaScenario(case_type, stage)
    settings = InvestigationSettings(_env_file=None, ai_service_token=SecretStr("test-service"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(scenario.handle)) as java:
        application = create_app()
        application.state.investigation_resources = {
            "settings": settings,
            "http": java,
            "model": ScriptedModel(scenario),
            "modelName": "test-only",
            "modelTimeout": 1,
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://test"
        ) as client:
            reply = await client.post(
                "/api/ai/case-investigations",
                headers={"Authorization": "Bearer test-login", "X-Company-Id": "4"},
                json={
                    "caseId": "501",
                    "question": "目前到哪一步了？",
                    "includeKnowledge": False,
                    "materialIds": [],
                },
            )
    assert reply.status_code == 200
    data = reply.json()["data"]
    assert data["report"]["progressCode"] == stage
    evidence = {item["evidenceId"]: item for item in data["evidence"]}
    for claim in data["report"]["confirmedFacts"]:
        for key in claim["evidenceIds"]:
            assert evidence[key]["sourceKey"]
            assert "value" in evidence[key]
    assert scenario.calls[-1][0].endswith("/validate-basis")


@pytest.mark.parametrize(
    "extra",
    [{"includeKnowledge": "true"}, {"materialIds": ["1", "2", "3", "4"]}, {"tenantId": "other"}],
)
async def test_route_rejects_invalid_selection_before_io(extra):
    """错误类型、超过三份材料或伪造身份不能继续调查；在访问IAM和模型前返回422。"""
    application = create_app()
    # 不提供任何外部资源：若非法请求穿过输入校验，接口会失败而不是悄悄发查询。
    application.state.investigation_resources = {}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        reply = await client.post(
            "/api/ai/case-investigations", json={"caseId": "501", "question": "进度？", **extra}
        )
    assert reply.status_code == 422
    assert reply.json()["code"] == "REQUEST_INVALID"
