"""通过工作台实际 HTTP 报文验证案件知识任务的受理、续权、取消、另开调查及命令回执。"""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest

from app.clients.business_client import BusinessClient
from app.clients.iam_client import IamClient
from app.main import create_app


@pytest.mark.integration
async def test_workbench_commands_keep_the_knowledge_profile(store):
    """参数: 独立测试库、API 资源。返回: 验证同一客服从提交到重新调查，授权和模式始终对应原案。"""
    app = create_app()
    identity = {"tenantId": "1", "companyId": "4", "actorId": "8", "caseId": "38"}
    received_profiles = []
    grants = {}

    def business_response(request):
        """参数: AI 实际发出的 Java 请求。返回: 该案件在不同办理阶段应当取得的身份或授权回执。"""
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if path.endswith("access-decisions"):
            data = {
                "tenantId": "1",
                "companyId": "4",
                "userId": "8",
                "permissions": ["ai:case-brief"],
            }
        elif path.endswith("/agent-authorizations"):
            received_profiles.append(body["toolProfile"])
            data = {
                **identity,
                "runId": body["runId"],
                "grantId": str(uuid4()),
                "generation": body["expectedGrantGeneration"] + 1,
                "toolProfile": body["toolProfile"],
                "status": "ACTIVE",
                "expiresAt": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            }
            grants[body["runId"]] = data
        elif path.endswith("/agent-authorization-state"):
            data = {
                **grants[body["runId"]],
                "latestGeneration": grants[body["runId"]]["generation"],
            }
        elif path.endswith("/revocations"):
            data = None
        elif path.endswith("/aftersale-cases/38"):
            data = {"caseId": "38"}
        else:
            pytest.fail(f"意外的 Java 调用 {path}")
        return httpx.Response(200, json={"code": "SUCCESS", "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(business_response)) as java:
        state = SimpleNamespace(
            store=store,
            iam=IamClient("http://iam", "fixture", java),
            business=BusinessClient("http://business", "fixture", java),
            model_snapshot={"provider": "test"},
            model_configured=True,
        )
        for name, value in vars(state).items():
            setattr(app.state, name, value)
        app.state.knowledge_io = None
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app),
            base_url="http://ai",
            headers={"Authorization": "Bearer employee", "X-Company-Id": "4"},
        ) as api:
            root = "/api/ai/runs"
            body = {
                "requestId": str(uuid4()),
                "caseId": "38",
                "question": "W20 的标签应该怎么拍？",
                "taskMode": "CASE_KNOWLEDGE",
            }
            # 功能关闭时，提交不会创建任务或签发授权。打开后同一份请求正常受理。
            disabled = await api.post(root, json=body)
            assert (disabled.status_code, disabled.json()["code"]) == (503, "KNOWLEDGE_DISABLED")
            assert received_profiles == []
            app.state.knowledge_io = object()
            created = await api.post(root, json=body)
            assert created.status_code == 202, created.text
            data = created.json()["data"]
            run_id, path = data["runId"], root + "/" + data["runId"]
            assert data["toolProfile"] == "CASE_KNOWLEDGE_V1" and data["status"] == "QUEUED"
            assert (await api.post(root, json=body)).json()["data"]["runId"] == run_id
            assert (
                await api.post(root, json={**body, "taskMode": "CASE_BRIEF"})
            ).status_code == 409
            assert (await api.get(root)).json()["data"]["records"][0]["budget"][
                "settledTokens"
            ] == 0
            assert not (await api.get(path + "/control-receipt")).json()["data"]["hasReceipt"]

            # 模拟本次授权到期。本人续权时仍须申请知识调查范围，才能继续查文档。
            claimed = await store.claim("classroom", UUID(run_id))
            await store.stop_execution(claimed, "WAIT_AUTH", "GRANT_EXPIRED")
            waiting = await store.owned(UUID(run_id), identity)
            command = {"requestId": str(uuid4()), "expectedVersion": waiting["version"]}
            refreshed = await api.post(path + "/reauthorizations", json=command)
            assert refreshed.status_code == 202, refreshed.text
            assert refreshed.json()["data"]["runStatus"] == "QUEUED"

            # 取消后，知识工作台重新调查只提交新问题和请求编号；应返回可直接跳转的新任务。
            cancel = {
                "requestId": str(uuid4()),
                "expectedVersion": refreshed.json()["data"]["version"],
            }
            cancelled = await api.post(path + "/cancellations", json=cancel)
            assert cancelled.json()["data"]["runStatus"] == "CANCELLED", cancelled.text
            new_question = {
                "requestId": str(uuid4()),
                "question": "请按当前发布的 W20 指引重新说明",
            }
            created_again = await api.post(path + "/reinvestigations", json=new_question)
            assert created_again.status_code == 202, created_again.text
            successor = created_again.json()["data"]
            assert successor["runId"] != run_id and successor["predecessorRunId"] == run_id
            assert (await api.post(path + "/reinvestigations", json=new_question)).json()["data"][
                "runId"
            ] == successor["runId"]
            latest = (await api.get(path + "/control-receipt")).json()["data"]
            assert (latest["status"], latest["resultRunId"]) == ("SUCCEEDED", successor["runId"])
            assert received_profiles == ["CASE_KNOWLEDGE_V1"] * 3
