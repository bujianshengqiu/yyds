"""真实ASGI验证辅助诊断的五个接口；只替换Service，不启动连接池、Worker或真实模型。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest

from app.api import diagnosis_sessions as api
from app.errors import AppError
from app.schemas.diagnosis_assist import DiagnosisFeedback, StartDiagnosisSession

BASE = "/api/ai/diagnosis-sessions"
HEADERS = {"Authorization": "Bearer synthetic-route-login", "X-Company-Id": "4"}
INVALID_MESSAGE = "请核对案件或会话编号、请求编号；反馈需匹配当前问题和版本，并确认已核实"


@pytest.fixture
def route_app(monkeypatch, tmp_path):
    """参数: 替换器与临时目录。返回: 正式路由组成的ASGI应用和三个可断言的Service替身。"""
    # 不读取本机.env；不进入lifespan，所以不会创建PG/Java/模型连接。
    monkeypatch.setenv("QH_ENV_FILE", str(tmp_path / "not-used.env"))
    monkeypatch.setenv("QH_AI_SERVICE_TOKEN", "synthetic-only-service-token")
    from app import investigation_main

    application = investigation_main.create_app()
    resources = {"settings": SimpleNamespace(knowledge_timeout_seconds=30)}
    application.state.investigation_resources = resources
    submit = AsyncMock(return_value={"status": "WAITING_FEEDBACK", "turns": []})
    view = AsyncMock(return_value={"status": "WAITING_FEEDBACK", "freshness": "CURRENT"})
    find = AsyncMock(return_value={"records": []})
    monkeypatch.setattr(api, "submit_turn", submit)
    monkeypatch.setattr(api, "view_session", view)
    monkeypatch.setattr(api, "find_sessions", find)
    return application, resources, submit, view, find


def feedback_body():
    """参数: 无。返回: 一份带原问题、原版本、本人确认的合成反馈。"""
    return {
        "requestId": str(uuid4()),
        "expectedVersion": 2,
        "questionId": str(uuid4()),
        "answerStatus": "ANSWERED",
        "answer": "测试反馈：此前几次均出现",
        "confirmed": True,
    }


def test_routes_are_registered_on_the_actual_application(route_app):
    """参数: 正式ASGI应用。返回: 无；查询、恢复、首轮与反馈路由均登记在同一个API中。"""
    application = route_app[0]
    paths = application.openapi()["paths"]
    assert {"get", "post"} <= set(paths[BASE])
    assert "get" in paths[BASE + "/by-request/{request_id}"]
    assert "get" in paths[BASE + "/{session_id}"]
    assert "post" in paths[BASE + "/{session_id}/feedback"]


async def test_start_passes_parsed_uuid_identity_trace_and_shared_resources(route_app):
    """参数: ASGI应用。返回: 无；浏览器UUID字符串解析为模型字段，身份头和追踪号原样传Service。"""
    application, resources, submit, view, find = route_app
    request_id = str(uuid4())
    body = {"caseId": "68", "requestId": request_id, "symptomNote": "标准档不吸水"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.post(BASE, headers=HEADERS, json=body)
    assert response.status_code == 200 and response.json()["code"] == "SUCCESS"
    assert response.json()["data"]["status"] == "WAITING_FEEDBACK"
    args = submit.await_args.args
    assert isinstance(args[0], StartDiagnosisSession)
    assert isinstance(args[0].requestId, UUID) and str(args[0].requestId) == request_id
    assert args[0].caseId == "68" and args[0].symptomNote == body["symptomNote"]
    assert args[1:3] == (HEADERS["Authorization"], "4")
    assert args[3] == response.headers["X-Trace-Id"] == response.json()["traceId"]
    UUID(args[3])
    assert args[4] is resources and len(args) == 5
    submit.assert_awaited_once()
    view.assert_not_awaited()
    find.assert_not_awaited()


async def test_feedback_passes_original_question_version_and_session(route_app):
    """参数: ASGI应用。返回: 无；反馈不能丢失原题编号、并发版本或会话归属。"""
    application, resources, submit, view, find = route_app
    session_id, body = str(uuid4()), feedback_body()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.post(BASE + f"/{session_id}/feedback", headers=HEADERS, json=body)
    assert response.status_code == 200
    args = submit.await_args.args
    parsed = args[0]
    assert isinstance(parsed, DiagnosisFeedback)
    assert str(parsed.requestId) == body["requestId"] and isinstance(parsed.requestId, UUID)
    assert str(parsed.questionId) == body["questionId"] and isinstance(parsed.questionId, UUID)
    assert parsed.expectedVersion == 2 and parsed.confirmed is True
    assert parsed.answerStatus == "ANSWERED" and parsed.answer == body["answer"]
    assert args[1:3] == (HEADERS["Authorization"], "4")
    assert args[3] == response.json()["traceId"] and args[4] is resources
    assert args[5] == session_id
    view.assert_not_awaited()
    find.assert_not_awaited()


@pytest.mark.parametrize("lookup", ["session_id", "request_id"])
async def test_history_routes_pass_only_lookup_and_current_identity(route_app, lookup):
    """参数: 查询方式。返回: 无；原请求恢复路由不会被动态会话路由吞掉，也不会调用提交接口。"""
    application, resources, submit, view, find = route_app
    identifier = str(uuid4())
    suffix = "/by-request/" if lookup == "request_id" else "/"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.get(BASE + suffix + identifier, headers=HEADERS)
    assert response.status_code == 200 and response.json()["data"]["freshness"] == "CURRENT"
    assert view.await_args.args[:2] == (HEADERS["Authorization"], "4")
    assert view.await_args.args[2] == response.json()["traceId"]
    assert view.await_args.args[3] is resources
    assert view.await_args.kwargs == {lookup: identifier}
    submit.assert_not_awaited()
    find.assert_not_awaited()


async def test_list_passes_selected_case_and_current_identity(route_app):
    """参数: ASGI应用。返回: 无；列表按本次案件号交由Service继续核权，不偷偷进行首次排查。"""
    application, resources, submit, view, find = route_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.get(BASE, params={"caseId": "68"}, headers=HEADERS)
    assert response.status_code == 200 and response.json()["data"] == {"records": []}
    assert find.await_args.args == (
        "68",
        HEADERS["Authorization"],
        "4",
        response.json()["traceId"],
        resources,
    )
    submit.assert_not_awaited()
    view.assert_not_awaited()


@pytest.mark.parametrize(
    "change",
    [
        {"confirmed": False},
        {"confirmed": None},
        {"expectedVersion": None},
        {"questionId": None},
        {"requestId": None},
        {"expectedVersion": "2"},
        {"expectedVersion": False},
        {"expectedVersion": 0},
        {"questionId": "not-a-uuid"},
        {"requestId": "not-a-uuid"},
        {"answerStatus": "NO"},
        {"extraHistory": []},
    ],
)
async def test_invalid_feedback_stops_before_service_with_session_message(route_app, change):
    """参数: 无效或缺少的字段。返回: 无；缺原题、版本或明确确认时直接422，不调用模型业务。"""
    application, _, submit, view, find = route_app
    body = feedback_body()
    for key, value in change.items():
        if value is None:
            body.pop(key, None)
        else:
            body[key] = value
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.post(BASE + f"/{uuid4()}/feedback", headers=HEADERS, json=body)
    assert response.status_code == 422
    payload = response.json()
    assert payload["code"] == "REQUEST_INVALID" and payload["message"] == INVALID_MESSAGE
    assert payload["data"] is None
    assert payload["traceId"] == response.headers["X-Trace-Id"]
    assert body["answer"] not in response.text and HEADERS["Authorization"] not in response.text
    submit.assert_not_awaited()
    view.assert_not_awaited()
    find.assert_not_awaited()


@pytest.mark.parametrize("path", ["/bad-session", "/by-request/bad-request"])
async def test_malformed_lookup_uuid_is_rejected_by_actual_route(route_app, path):
    """参数: 无效查询路径。返回: 无；UUID解析失败有诊断提示和追踪号，业务尚未开始。"""
    application, _, submit, view, find = route_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.get(BASE + path, headers=HEADERS)
    assert response.status_code == 422 and response.json()["message"] == INVALID_MESSAGE
    submit.assert_not_awaited()
    view.assert_not_awaited()
    find.assert_not_awaited()


@pytest.mark.parametrize("invalid", ["uuid", "missing_request", "case", "injected_history"])
async def test_invalid_initial_request_never_creates_session(route_app, invalid):
    """参数: 无效首次输入。返回: 无；缺请求号、错误案件号或自编历史都不能开始收费排查。"""
    application, _, submit, _, _ = route_app
    body = {"caseId": "68", "requestId": str(uuid4())}
    if invalid == "uuid":
        body["requestId"] = "bad-request"
    elif invalid == "missing_request":
        body.pop("requestId")
    elif invalid == "case":
        body["caseId"] = "-1"
    else:
        body["sessionHistory"] = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.post(BASE, headers=HEADERS, json=body)
    assert response.status_code == 422 and response.json()["message"] == INVALID_MESSAGE
    submit.assert_not_awaited()


@pytest.mark.parametrize("missing_header", ["Authorization", "X-Company-Id"])
async def test_required_identity_headers_cannot_be_omitted(route_app, missing_header):
    """参数: 缺少的身份头。返回: 无；没有本人凭据或候选公司时，不进入会话查询。"""
    application, _, _, view, _ = route_app
    headers = {key: value for key, value in HEADERS.items() if key != missing_header}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.get(BASE + f"/{uuid4()}", headers=headers)
    assert response.status_code == 422 and response.json()["message"] == INVALID_MESSAGE
    view.assert_not_awaited()


@pytest.mark.parametrize("feedback", [False, True])
async def test_timeout_returns_original_request_recovery_message(route_app, feedback):
    """参数: 首轮或反馈。返回: 无；超时沿统一错误返回504，提示查询原记录而不是新建重试。"""
    application, _, submit, _, _ = route_app
    submit.side_effect = TimeoutError("synthetic-private-error")
    body = feedback_body() if feedback else {"caseId": "68", "requestId": str(uuid4())}
    path = BASE + f"/{uuid4()}/feedback" if feedback else BASE
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.post(path, headers=HEADERS, json=body)
    assert response.status_code == 504 and response.json()["code"] == "DIAGNOSIS_TIMEOUT"
    expected_recovery = "原会话" if feedback else "原请求编号"
    assert expected_recovery in response.json()["message"]
    assert "synthetic-private-error" not in response.text
    assert response.json()["traceId"] == response.headers["X-Trace-Id"]


async def test_service_denial_keeps_original_error_and_trace(route_app):
    """参数: ASGI应用。返回: 无；当前授权拒绝不能被接口包装成成功结果。"""
    application, _, _, view, _ = route_app
    view.side_effect = AppError("DIAGNOSIS_NOT_FOUND", "当前身份没有这份诊断会话", 404)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.get(BASE + f"/{uuid4()}", headers=HEADERS)
    assert response.status_code == 404 and response.json()["code"] == "DIAGNOSIS_NOT_FOUND"
    assert response.json()["data"] is None
    assert response.json()["traceId"] == response.headers["X-Trace-Id"]
