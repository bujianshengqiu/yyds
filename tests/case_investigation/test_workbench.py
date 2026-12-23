"""调试页面只负责收集输入，测试其本机边界、原请求编号及同一任务的续办。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest

from app.errors import AppError
from app.main import app as production_app
from tests.case_investigation import workbench


@pytest.fixture
def local_workbench(monkeypatch):
    """参数: monkeypatch 临时装配 Java 和存储回执。返回: 实际调试应用以及可核对的调用记录。"""
    app = workbench.app
    row = {"run_id": uuid4(), "request_id": uuid4(), "version": 5}
    identity = {"tenantId": "1", "companyId": "4", "actorId": "7"}
    login_request = AsyncMock(
        return_value=httpx.Response(
            200, json={"code": "SUCCESS", "data": {"accessToken": "fixture"}}
        )
    )
    iam = SimpleNamespace(
        http=SimpleNamespace(request=login_request),
        base_url="http://iam.test",
        current_identity=AsyncMock(return_value=identity),
    )
    store = SimpleNamespace(owned=AsyncMock(), control_history=AsyncMock(return_value=[]))
    monkeypatch.setattr(app.state, "iam", iam, raising=False)
    monkeypatch.setattr(app.state, "store", store, raising=False)
    lookup = AsyncMock(return_value=row)
    monkeypatch.setattr(workbench, "owned_by_request", lookup)
    queued = {"runId": str(row["run_id"]), "caseId": "38", "version": 5, "status": "QUEUED"}
    submit = AsyncMock(return_value=queued)
    view = AsyncMock(return_value={**queued, "report": None})
    cancel = AsyncMock(return_value={"runId": queued["runId"], "status": "CANCELLED"})
    renew = AsyncMock(return_value=queued)
    monkeypatch.setattr(workbench.runs, "create_run", submit)
    monkeypatch.setattr(workbench.runs, "get_run", view)
    monkeypatch.setattr(workbench.controls, "cancel_run", cancel)
    monkeypatch.setattr(workbench.controls, "continue_run", renew)
    return SimpleNamespace(
        app=app,
        row=row,
        identity=identity,
        submit=submit,
        view=view,
        cancel=cancel,
        renew=renew,
        login_request=login_request,
        lookup=lookup,
    )


HEADERS = {"X-Company-Id": "4", "Authorization": "Bearer employee"}


async def test_offline_login_and_background_flow(local_workbench):
    """参数: 本机调试应用。返回: 无，核实调试页面登录、受理、查询、取消和续权的入口及编号。"""
    fixture = local_workbench
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.app), base_url="http://127.0.0.1:8009"
    ) as client:
        form = await client.get("/")
        assert form.status_code == 200 and "本人续权并继续" in form.text
        assert form.headers["cache-control"] == "no-store"
        login = await client.post(
            "/workbench-api/login",
            json={"tenantCode": "TEST", "username": "staff", "password": "only-test"},
        )
        assert login.json()["data"] == {"accessToken": "fixture"}
        fixture.login_request.assert_awaited_once_with(
            "POST",
            "http://iam.test/api/iam/auth/login",
            json={"tenantCode": "TEST", "username": "staff", "password": "only-test"},
            headers={"X-Trace-Id": login.headers["X-Trace-Id"]},
            follow_redirects=False,
        )
        base = "/workbench-api/background-investigations"
        request_id = str(fixture.row["request_id"])
        submit = await client.post(
            base,
            headers=HEADERS,
            json={"caseId": 38, "question": "查询案件进度", "requestId": request_id},
        )
        assert submit.status_code == 202 and submit.json()["data"]["requestId"] == request_id
        assert fixture.submit.await_args.args[1].caseId == "38"
        original = base + "/" + request_id
        shown = await client.get(original, headers=HEADERS)
        assert shown.status_code == 200 and shown.json()["data"]["runId"] == str(
            fixture.row["run_id"]
        )
        fixture.lookup.assert_awaited_once_with(
            fixture.app.state.store, fixture.row["request_id"], fixture.identity
        )
        # 老页面取消时没有命令体：首次使用稳定 ID，再次点击要沿用原版本。
        cancelled = await client.post(original + "/cancel", headers=HEADERS)
        assert cancelled.json()["data"]["status"] == "CANCELLED"
        cancel_id = UUID(cancelled.json()["data"]["commandId"])
        fixture.app.state.store.control_history.return_value = [
            {"request_id": cancel_id, "expected_version": 3}
        ]
        await client.post(original + "/cancel", headers=HEADERS)
        repeated = fixture.cancel.await_args.args[2]
        assert repeated.requestId == cancel_id and repeated.expectedVersion == 3
        # 本人续权明确沿用页面事先保存的命令号，即使原请求已经完成过。
        command = {"commandId": str(uuid4()), "expectedVersion": 5}
        renewed = await client.post(original + "/continue", json=command, headers=HEADERS)
        assert (
            renewed.status_code == 202
            and renewed.json()["data"]["commandId"] == command["commandId"]
        )
        assert fixture.renew.await_args.args[1] == fixture.row["run_id"]


@pytest.mark.parametrize(
    "extra",
    [
        {"host": "external.local:8009"},
        {"origin": "http://localhost:9999"},
        {"sec-fetch-site": "cross-site"},
        {"origin": "null"},
    ],
)
async def test_offline_rejects_untrusted_browser(local_workbench, extra):
    """参数: 调试应用、可疑浏览器头。返回: 无，确保禁止跨站登录并禁止缓存拒绝响应。"""
    app = local_workbench.app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost:8009"
    ) as client:
        result = await client.post("/workbench-api/login", headers=extra, json={})
    assert result.status_code == 403 and result.headers["cache-control"] == "no-store"
    local_workbench.login_request.assert_not_awaited()


@pytest.mark.parametrize("status,http_code", [("SUCCEEDED", 200), ("RUNNING", 202)])
async def test_sync_reports_real_state_after_wait(local_workbench, monkeypatch, status, http_code):
    """参数: 调试应用、测试中执行完毕或仍在办理的任务。返回: 无，明确区分 200 与 202。"""
    fixture = local_workbench
    worker = Mock()
    monkeypatch.setattr(workbench, "run_requested_job", worker)
    fixture.view.return_value["status"] = status
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.app), base_url="http://localhost:8009"
    ) as client:
        reply = await client.post(
            "/workbench-api/investigations",
            headers=HEADERS,
            json={
                "caseId": "38",
                "requestId": str(fixture.row["request_id"]),
                "question": "核对一下退款",
            },
        )
        assert reply.status_code == http_code and reply.json()["data"]["status"] == status
        worker.assert_called_once_with(fixture.row["run_id"])
        fixture.submit.return_value["status"] = "RUNNING"
        await client.post(
            "/workbench-api/investigations",
            headers=HEADERS,
            json={
                "caseId": "38",
                "requestId": str(fixture.row["request_id"]),
                "question": "核对一下退款",
            },
        )
        worker.assert_called_once()


async def test_offline_cross_user_does_not_reach_control(local_workbench):
    """参数: 临时应用。返回: 无，确保申请编号和任务编号都必须通过本人的范围检查。"""
    fixture = local_workbench
    store = fixture.app.state.store
    fixture.lookup.side_effect = AppError("RUN_NOT_FOUND", "未找到", 404)
    store.owned.side_effect = AppError("RUN_NOT_FOUND", "未找到", 404)
    foreign_number = uuid4()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.app), base_url="http://localhost:8009"
    ) as client:
        reply = await client.post(
            "/workbench-api/background-investigations/" + str(foreign_number) + "/cancel",
            headers=HEADERS,
        )
    assert reply.status_code == 404
    fixture.lookup.assert_awaited_once_with(store, foreign_number, fixture.identity)
    store.owned.assert_awaited_once_with(foreign_number, fixture.identity)
    fixture.cancel.assert_not_awaited()


async def test_vue_api_and_offline_have_separate_routes(local_workbench, monkeypatch):
    """参数: 调试应用和模拟证据。返回: 确认调试按钮与正式 API 隔离，引用仍在调试页面同源读取。"""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=production_app), base_url="http://127.0.0.1:8008"
    ) as api:
        assert (await api.get("/")).status_code == 404
        assert (await api.post("/workbench-api/login", json={})).status_code == 404
        assert (await api.get("/health/live")).status_code == 200
        paths = (await api.get("/openapi.json")).json()["paths"]
        assert "/api/ai/runs" in paths and not any(p.startswith("/workbench-api/") for p in paths)

    fixture = local_workbench
    run_id, evidence_id = fixture.row["run_id"], uuid4()
    evidence = AsyncMock(
        return_value={"evidenceId": str(evidence_id), "fieldPath": "refund.status"}
    )
    monkeypatch.setattr(workbench.runs, "get_evidence", evidence)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.app), base_url="http://127.0.0.1:8009"
    ) as offline:
        reply = await offline.get(
            f"/api/ai/runs/{run_id}/evidence/{evidence_id}", headers=HEADERS
        )
    assert reply.status_code == 200 and reply.json()["data"]["fieldPath"] == "refund.status"
    evidence.assert_awaited_once_with(
        fixture.app.state,
        run_id,
        evidence_id,
        HEADERS["Authorization"],
        HEADERS["X-Company-Id"],
        reply.headers["X-Trace-Id"],
    )
