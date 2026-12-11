"""真实任务SQL和LangGraph联动测试；Java及模型受控，不消耗真实模型额度。"""

import copy
import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.api.investigation_jobs import CreateJob
from app.errors import AppError
from app.graphs.case_investigation import execute_investigation
from app.investigation_settings import InvestigationSettings
from app.jobs import service
from app.services.case_investigation import build_response
from app.services.case_investigation_report import validate_report
from tests.case_investigation.test_sync_investigation import JavaScenario, ScriptedModel

pytestmark = pytest.mark.integration


class JobJava(JavaScenario):
    """在既有可信业务投影上补当前查看和稳定授权命令回执，专供后台测试。"""

    def __init__(self, identity):
        """参数: 本测试身份。返回: 无；冻结授权回执，记录所有实际请求。"""
        super().__init__()
        self.identity = identity
        self.fields = []
        self.grants = {}
        self.deny_view = False
        self.grant_timeout = False

    def handle(self, request):
        """参数: 实际服务发出的HTTP请求。返回: 固定身份和案件的Java回执。"""
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if request.method == "GET":
            if self.deny_view:
                return httpx.Response(403, json={"code": "PERMISSION_DENIED"})
            return httpx.Response(200, json={"code": "SUCCESS", "data": {"caseId": "501"}})
        if path.endswith("/agent-authorization-state"):
            data = {"runId": body["runId"], "caseId": "501", "latestGeneration": 1}
        elif path.endswith("/agent-view-decisions"):
            data = {
                **self.identity,
                "runId": body["runId"],
                "caseId": "501",
                "basisHash": "b" * 64 if self.changed_basis else "a" * 64,
                "freshness": "STALE" if self.changed_basis else "CURRENT",
                "allowedFields": self.fields,
            }
        elif path.endswith("/revoke-command"):
            data = {**body, "found": True, "inactive": True}
        else:
            if path.endswith("/agent-authorizations") and self.grant_timeout:
                raise httpx.ReadTimeout("test timeout", request=request)
            forwarded = request
            if path.endswith("/simple-case-summary") and body.get("expectedBasisHash"):
                assert body["expectedBasisHash"] == "a" * 64
                forwarded = httpx.Request(
                    "POST",
                    request.url,
                    headers=request.headers,
                    json={**body, "expectedBasisHash": None},
                )
            response = super().handle(forwarded)
            if response.status_code != 200:
                return response
            data = response.json()["data"]
            if path.endswith("/access-decisions"):
                data.update(
                    tenantId=self.identity["tenantId"],
                    companyId=self.identity["companyId"],
                    userId=self.identity["actorId"],
                )
            if path.endswith("/agent-authorizations"):
                data.update(self.identity)
                if body["commandId"] in self.grants:
                    data = self.grants[body["commandId"]]
                else:
                    self.grants[body["commandId"]] = copy.deepcopy(data)
            if "facts" in data:
                for item in data["facts"]:
                    field = {key: item[key] for key in ("sourceKey", "fieldPath")}
                    if field not in self.fields:
                        self.fields.append(field)
        return httpx.Response(200, json={"code": "SUCCESS", "data": data})


def resources(store, java, http):
    """参数: 专用任务库、Java场景与HTTP连接。返回: 没有生产密钥的受控资源。"""
    settings = InvestigationSettings(
        _env_file=None,
        ai_service_token=SecretStr("service-test"),
        iam_base_url="http://java",
        business_base_url="http://java",
    )
    return {
        "jobs": store,
        "runtimeHash": "runtime-v1",
        "settings": settings,
        "http": http,
        "model": ScriptedModel(java),
        "modelName": "test-model",
        "modelTimeout": 10,
        "knowledge": None,
        "visionModel": None,
    }


async def test_create_run_query_and_stale_result(store):
    """参数: 专用数据库。返回: 无；登记只做授权，Worker图完成后可查，依据变化立即不交付正文。"""
    java = JobJava(store.test_identity)
    async with httpx.AsyncClient(transport=httpx.MockTransport(java.handle)) as http:
        app = resources(store, java, http)
        body = CreateJob(requestId=uuid4(), caseId="501", question="退款到哪一步")
        created = await service.create_job(body, "Bearer login.signature", "4", "trace", app)
        assert created["status"] == "QUEUED" and app["model"].messages == []
        same = await service.create_job(body, "Bearer login.signature", "4", "trace", app)
        assert same["runId"] == created["runId"]
        row = await store.claim("test-worker")
        saved = store.open(row["runtime_ciphertext"], f"{row['run_id']}:runtime")
        assert "authorization" not in saved
        runtime = {**app, **saved, "jobStore": store, "jobRow": row}
        state = await execute_investigation(body.question, runtime)
        report = validate_report(state)
        await store.finish(
            row, build_response(runtime, state, report, datetime.now(UTC).isoformat())
        )
        result = await service.get_job(
            "Bearer login.signature", "4", "trace", app, run_id=created["runId"]
        )
        assert (
            result["status"] == "SUCCEEDED"
            and result["result"]["report"]["progressCode"] == "REFUND_PENDING"
        )
        java.changed_basis = True
        stale = await service.get_job(
            "Bearer login.signature", "4", "trace", app, run_id=created["runId"]
        )
        assert stale["freshness"] == "STALE" and stale["result"] is None
        java.deny_view = True
        with pytest.raises(AppError) as denied:
            await service.get_job(
                "Bearer login.signature", "4", "trace", app, run_id=created["runId"]
            )
        assert denied.value.status == 403


async def test_authorization_timeout_reuses_original_request_and_command(store):
    """参数: 专用数据库。返回: 无；授权回执不明时可重试原提交，实际模型始终没有执行。"""
    java = JobJava(store.test_identity)
    java.grant_timeout = True
    async with httpx.AsyncClient(transport=httpx.MockTransport(java.handle)) as http:
        app = resources(store, java, http)
        body = CreateJob(requestId=uuid4(), caseId="501", question="退款到哪一步")
        pending = await service.create_job(body, "Bearer login.signature", "4", "trace", app)
        assert (
            pending["status"] == "AUTHORIZING"
            and "RETRY_AUTHORIZATION" in pending["availableActions"]
        )
        row = await store.find(store.test_identity, run_id=pending["runId"])
        first = copy.deepcopy(row["authorization_commands"])
        java.grant_timeout = False
        completed = await service.create_job(body, "Bearer login.signature", "4", "trace", app)
        row = await store.find(store.test_identity, run_id=pending["runId"])
        assert completed["status"] == "QUEUED" and row["authorization_commands"] == first
        assert app["model"].messages == []


async def test_completed_renewal_is_not_reissued_after_second_expiry(store):
    """参数: 专用数据库。返回: 无；先前成功续权的回执丢失，不能变成第二轮自动续权。"""
    java = JobJava(store.test_identity)
    async with httpx.AsyncClient(transport=httpx.MockTransport(java.handle)) as http:
        app = resources(store, java, http)
        body = CreateJob(requestId=uuid4(), caseId="501", question="退款到哪一步")
        created = await service.create_job(body, "Bearer login.signature", "4", "trace", app)
        row = await store.claim("test-worker")
        await store.stop(row, "WAITING_AUTH", "GRANT_EXPIRED")
        waiting = await store.find(store.test_identity, run_id=created["runId"])
        command = str(uuid4())
        first = await service.continue_job(
            created["runId"],
            command,
            waiting["version"],
            "Bearer login.signature",
            "4",
            "trace",
            app,
        )
        assert first["status"] == "QUEUED" and first["renewalStatus"] == "CONFIRMED"
        claimed = await store.claim("test-worker")
        await store.stop(claimed, "WAITING_AUTH", "GRANT_EXPIRED")
        count = len(java.grants)
        replay = await service.continue_job(
            created["runId"],
            command,
            waiting["version"],
            "Bearer login.signature",
            "4",
            "trace",
            app,
        )
        assert replay["status"] == "WAITING_AUTH" and replay["renewalStatus"] == "CONFIRMED"
        assert len(java.grants) == count


async def test_waiting_authorization_timeout_keeps_pending_command(store):
    """参数: 专用数据库。返回: 无；HTTP成功返回等待状态不表示续权命令已经确认。"""
    java = JobJava(store.test_identity)
    async with httpx.AsyncClient(transport=httpx.MockTransport(java.handle)) as http:
        app = resources(store, java, http)
        created = await service.create_job(
            CreateJob(requestId=uuid4(), caseId="501", question="退款到哪一步"),
            "Bearer login.signature",
            "4",
            "trace",
            app,
        )
        row = await store.claim("test-worker")
        await store.stop(row, "WAITING_AUTH", "GRANT_EXPIRED")
        row = await store.find(store.test_identity, run_id=created["runId"])
        java.grant_timeout = True
        command = str(uuid4())
        waiting = await service.continue_job(
            created["runId"], command, row["version"], "Bearer login.signature", "4", "trace", app
        )
        assert waiting["status"] == "WAITING_AUTH" and waiting["renewalStatus"] == "PENDING"
        java.grant_timeout = False
        confirmed = await service.continue_job(
            created["runId"], command, row["version"], "Bearer login.signature", "4", "trace", app
        )
        assert confirmed["status"] == "QUEUED" and confirmed["renewalStatus"] == "CONFIRMED"
