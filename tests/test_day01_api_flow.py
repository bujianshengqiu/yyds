"""让真实 HTTP 路由、数据库、Worker 和图接力；Java 与模型使用可重复的测试回执。"""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from app.clients.business_client import BusinessClient
from app.clients.iam_client import IamClient
from app.main import app
from app.worker import run_one
from tests.test_graph_case_brief import ClassroomModel, complete_case_receipt


@pytest.mark.integration
async def test_submit_investigate_and_follow_citation(store, monkeypatch):
    """参数: store 为测试库，monkeypatch 装配依赖。返回: 验证报告引用及权限收窄。"""
    tenant = str(uuid4().int % 10**17 + 1)
    company, actor, case_id = "4", "75", "38"
    grant_id = str(uuid4())
    model = ClassroomModel()
    scope = {"tenantId": tenant, "companyId": company, "actorId": actor, "caseId": case_id}
    snapshot = {"provider": "scripted", "name": "调试模拟", "maxOutputTokens": 700}
    blocked_fields = set()
    observed = datetime.now(UTC).isoformat()

    def java_reply(request: httpx.Request):
        """参数: 客户端发出的 HTTP 请求。返回: 与 Java 契约一致的合成身份、授权或案件证据。"""
        path = request.url.path
        data = json.loads(request.content)
        assert request.headers["X-Service-Token"] == "fixture-service"
        if path == "/internal/iam/access-decisions":
            assert request.headers["Authorization"] == "Bearer test-customer-service"
            result = {
                "tenantId": tenant,
                "companyId": company,
                "userId": actor,
                "permissions": ["ai:case-brief"],
            }
        elif path.endswith("/agent-authorizations"):
            result = {
                **scope,
                "runId": data["runId"],
                "grantId": grant_id,
                "status": "ACTIVE",
                "generation": 1,
                "toolProfile": "CASE_BRIEF_V1",
                "expiresAt": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
            }
        elif "/agent-tools/" in path:
            result = complete_case_receipt(path.split("/")[-1])
        elif path.endswith("/validate-basis"):
            result = {
                "basisHash": data["expectedBasisHash"],
                "validatedAt": observed,
                "projectionVersion": "CASE_BRIEF_V1",
            }
        elif path.endswith("/agent-view-decisions"):
            visible = []
            for tool in ["case-context", "case-blockers"]:
                for fact in complete_case_receipt(tool)["facts"]:
                    if fact["fieldPath"] not in blocked_fields:
                        visible.append(
                            {"sourceKey": fact["sourceKey"], "fieldPath": fact["fieldPath"]}
                        )
            result = {
                **scope,
                "runId": data["runId"],
                "basisHash": data["expectedBasisHash"],
                "freshness": "CURRENT",
                "allowedFields": visible,
            }
        else:
            pytest.fail(f"意外的 Java 调用路径 {path}")
        return httpx.Response(200, json={"code": "SUCCESS", "data": result})

    async with httpx.AsyncClient(transport=httpx.MockTransport(java_reply)) as java:
        runtime = SimpleNamespace(
            store=store,
            model=model,
            model_snapshot=snapshot,
            model_configured=True,
            iam=IamClient("http://iam.test", "fixture-service", java),
            business=BusinessClient("http://business.test", "fixture-service", java),
        )
        for name, value in vars(runtime).items():
            monkeypatch.setattr(app.state, name, value, raising=False)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer test-customer-service", "X-Company-Id": company},
        ) as api:
            assert (await api.get("/health/live")).status_code == 200
            assert (await api.get("/health/ready")).json()["data"]["ready"]
            body = {
                "caseId": case_id,
                "requestId": str(uuid4()),
                "agentType": "CASE_BRIEF",
                "question": "该案件的进度怎么样了",
            }
            # 通用工作台显式发送 taskMode，调试页面省略它。两个按钮必须指向同一项核查。
            first = await api.post("/api/ai/runs", json={**body, "taskMode": "CASE_BRIEF"})
            assert first.status_code == 202, first.text
            result = first.json()["data"]
            detail = "/api/ai/runs/" + result["runId"]
            assert result["status"] == "QUEUED"
            # 首次提交和重试可能分别省略或传入 taskMode。两者意图相同，应当得到同一个任务号。
            with store.connect() as db:
                recorded = db.execute(
                    "SELECT request_hash FROM run WHERE run_id=%s", (result["runId"],)
                ).fetchone()
            assert (
                recorded["request_hash"]
                == hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
            )
            assert (await api.post("/api/ai/runs", json=body)).json()["data"]["runId"] == result[
                "runId"
            ]
            assert (
                await api.post("/api/ai/runs", json={**body, "question": "另一项问题"})
            ).status_code == 409
            # 两种已登记的业务模式以外的值和额外字段，都应在受理前拒绝。
            for extra, field in [
                ({"taskMode": "UNKNOWN_MODE"}, "taskMode"),
                ({"other": 1}, "other"),
            ]:
                invalid = await api.post("/api/ai/runs", json={**body, **extra})
                assert invalid.status_code == 422
                assert invalid.json()["data"][0]["field"] == "body." + field
            assert (await api.get("/api/ai/runs")).json()["data"]["total"] == 1
            work = await store.claim("api-flow-test")
            assert str(work["run_id"]) == result["runId"]
            await run_one(runtime, work)
            detail_response = await api.get(detail)
            assert detail_response.status_code == 200, detail_response.text
            done = detail_response.json()["data"]
            assert done["status"] == "SUCCEEDED", done["errorCode"]
            assert done["modelCalls"] == 3
            steps = (await api.get(detail + "/steps")).json()["data"]["steps"]
            assert {step["kind"] for step in steps} == {"MODEL", "TOOL"}
            citation = done["report"]["observations"][0]["evidenceIds"][0]
            evidence_url = detail + "/evidence/" + citation
            evidence = (await api.get(evidence_url)).json()["data"]
            assert evidence["evidenceId"] == citation
            assert evidence["sourceKey"] and evidence["sourceVersion"] and evidence["fieldPath"]
            blocked_fields.add(evidence["fieldPath"])
            assert (await api.get(detail)).status_code == 403
            assert (await api.get(evidence_url)).status_code == 404
