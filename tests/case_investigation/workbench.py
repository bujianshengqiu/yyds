"""案件核查联调页面，与正式 Vue 工作台分开启动。

项目根目录执行以下命令后，打开 http://127.0.0.1:8009/。
uv run uvicorn tests.case_investigation.workbench:app --host 127.0.0.1 --port 8009
使用后台调查时，配套 Worker 的命令是 uv run python -m tests.case_investigation.worker。
默认使用 .env 所选模型。离线时，两个进程都设置 QH_MODEL_PROVIDER=scripted、
QH_APP_ENV=sandbox、QH_SANDBOX_MODE=true。与正式 Worker 同时运行时，两个离线进程都应将
QH_PG_DATABASE 指向已经建好业务表的独立测试库，让两种模型各自领取本库的任务。
"""

import asyncio
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4, uuid5

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from app.api.runs import CompanyHeader, LoginHeader
from app.clients.java_http import JavaClientError, post_java
from app.errors import AppError
from app.main import create_app
from app.schemas.response import success
from app.schemas.run import ControlRequest, CreateRunRequest
from app.services import controls, runs
from app.worker import run_one
from tests.case_investigation.sandbox_runtime import offline_resources, owned_by_request

router = APIRouter(tags=["本机调试联调"])


class LoginForm(BaseModel):
    """只在本次请求中转交给 IAM 的登录信息。"""

    model_config = ConfigDict(extra="forbid")
    tenantCode: str = Field(min_length=1, max_length=64)
    username: str = Field(min_length=1, max_length=80)
    password: SecretStr = Field(min_length=1, max_length=256)


class WorkbenchQuestion(CreateRunRequest):
    """调试页面可以传入整数型案件号，先转成创建接口约定的编号格式。"""

    @field_validator("caseId", mode="before")
    @classmethod
    def normalize_case_number(cls, value):
        """参数: 页面案件号。返回: 原整数的十进制字符串，其他值交由正式请求模型校验。"""
        return str(value) if type(value) is int else value


class WorkbenchCommand(BaseModel):
    """点击控制按钮时的编号及版本；调试页面续权时可以只传 commandId。"""

    model_config = ConfigDict(extra="forbid")
    commandId: UUID
    expectedVersion: int | None = Field(default=None, ge=1, strict=True)


async def offline_guard(request: Request, call_next):
    """参数: 请求和下一个处理节点。返回: 本机同源、禁止缓存的调试响应，其他路由照常处理。"""
    if request.url.path != "/" and not request.url.path.startswith("/workbench-api/"):
        return await call_next(request)
    # 即使浏览器从其他网页访问了本机地址，也不能借调试登录入口读取令牌或案件资料。
    host = request.headers.get("host", "")
    origin = request.headers.get("origin")
    try:
        address = urlsplit("//" + host)
        local = address.hostname in {"127.0.0.1", "localhost", "::1"}
        local = local and address.username is None and not address.path and not address.query
        same_origin = origin is None or origin.lower() == f"{request.url.scheme}://{host}".lower()
    except ValueError:
        local = same_origin = False
    if not local or not same_origin or request.headers.get("sec-fetch-site") == "cross-site":
        result = JSONResponse(
            {"code": "ORIGIN_DENIED", "message": "请从本机调试页面访问。", "data": None},
            status_code=403,
        )
    else:
        result = await call_next(request)
    result.headers["Cache-Control"] = "no-store"
    result.headers["Referrer-Policy"] = "no-referrer"
    result.headers["X-Content-Type-Options"] = "nosniff"
    result.headers["X-Frame-Options"] = "DENY"
    return result


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def offline():
    """参数: 无。返回: 可在本地浏览器直接打开的案件核查调试工作台。"""
    return HTMLResponse(Path(__file__).with_name("workbench.html").read_text(encoding="utf-8"))


@router.post("/workbench-api/login", summary="本机调试工作台登录")
async def login(body: LoginForm, request: Request):
    """参数: 租户编码、员工用户名和密码，请求提供追踪号。返回: IAM 签发的员工 accessToken。"""
    # 调试页面代转本次登录。只带追踪号发往 IAM 的登录接口，内部服务凭据不参与员工登录。
    iam = request.app.state.iam
    reply = await post_java(
        iam.http,
        iam.base_url + "/api/iam/auth/login",
        {
            "tenantCode": body.tenantCode,
            "username": body.username,
            "password": body.password.get_secret_value(),
        },
        {"X-Trace-Id": request.state.trace_id},
        service="IAM",
    )
    token = reply.get("accessToken")
    if not isinstance(token, str) or not token.strip():
        raise JavaClientError("IAM_PROTOCOL_INVALID", "登录回执缺少令牌", 502)
    return success(request, {"accessToken": token})


@router.post("/workbench-api/background-investigations", status_code=202, summary="提交后台核查")
async def submit_background(
    body: WorkbenchQuestion,
    request: Request,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """参数: 案件、问题和原请求号，令牌与所选公司。返回: 已受理的任务号、原请求号和状态。"""
    data = await runs.create_run(
        request.app.state, body, authorization, company_id, request.state.trace_id
    )
    return success(request, {**data, "requestId": str(body.requestId)})


@router.get("/workbench-api/investigations/{request_id}", summary="查看同步调查")
@router.get("/workbench-api/background-investigations/{request_id}", summary="查看后台调查")
async def find_investigation(
    request_id: UUID,
    request: Request,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """参数: 受理前保存的请求号（或 runId）、员工身份、所选公司。返回: 可见进度和报告。"""
    row = await find_owned(request, request_id, authorization, company_id)
    result = await runs.get_run(
        request.app.state, row["run_id"], authorization, company_id, request.state.trace_id
    )
    return success(request, {**result, "requestId": str(row["request_id"])})


async def find_owned(request, number, authorization, company_id):
    """参数: HTTP 请求、任务/请求 UUID、登录身份和公司。返回: 本人在该公司提交的原任务。"""
    identity = await request.app.state.iam.current_identity(
        authorization, company_id, request.state.trace_id
    )
    # 回执丢失的人只有 requestId；拿到回执的人也可以用 runId。两次查找都带 IAM 确认的范围。
    try:
        return await owned_by_request(request.app.state.store, number, identity)
    except AppError as error:
        if error.code != "RUN_NOT_FOUND":
            raise
    return await request.app.state.store.owned(number, identity)


@router.post("/workbench-api/investigations", summary="同步复习，短时间内等待原任务")
async def submit_in_class(
    body: WorkbenchQuestion,
    request: Request,
    response: Response,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """参数: 案件、问题、幂等编号、令牌和公司。返回: 已结束时 200；仍在办理时 202 和原编号。"""
    # 1. 和后台模式复用受理过程。只有数据库确实接受的任务才可能进入下方执行步骤。
    state = request.app.state
    submitted = await runs.create_run(
        state, body, authorization, company_id, request.state.trace_id
    )
    run_id = UUID(submitted["runId"])
    # 2. 仅领取本次请求对应的任务。独立 Worker 已经领取时，本请求只查询原进度。
    if submitted["status"] == "QUEUED":
        try:
            await asyncio.wait_for(asyncio.to_thread(run_requested_job, run_id), timeout=20)
        except TimeoutError:
            pass  # 取消等待不会杀死执行线程。下一步仍用同一 runId 读取真实状态。
    # 3. 页面展示前重新验权；超时只返回进度，禁止伪造一份同步成功的报告。
    data = await runs.get_run(state, run_id, authorization, company_id, request.state.trace_id)
    if data["status"] in {"AUTHORIZING", "QUEUED", "RUNNING", "CANCEL_PENDING"}:
        response.status_code = 202
    return success(request, {**data, "requestId": str(body.requestId)})


def run_requested_job(run_id: UUID):
    """参数: 这次同步复习的任务号。返回: 无，使用短生命周期的 Worker 资源执行这一笔。"""
    # PostgreSQL 异步检查点在 Windows 上需要 Selector 事件循环。整个 Worker 在该线程内创建与关闭。
    if sys.platform == "win32":
        asyncio.run(execute_requested_job(run_id), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(execute_requested_job(run_id))


async def execute_requested_job(run_id: UUID):
    """参数: 已受理的任务号。返回: 无；已被其他进程领取时不会重复执行。"""
    async with offline_resources(for_worker=True) as runtime:
        run = await runtime.store.claim(f"offline-{uuid4()}", run_id=run_id)
        if run:
            await run_one(runtime, run)


@router.post("/workbench-api/background-investigations/{request_id}/cancel", summary="取消原调查")
async def cancel(
    request_id: UUID,
    request: Request,
    body: WorkbenchCommand | None = None,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """参数: 原调查编号、可选取消编号和版本、员工身份和公司。返回: 取消与 Java 撤权的状态。"""
    row = await find_owned(request, request_id, authorization, company_id)
    command = await control_parameters(request.app.state.store, row, body)
    data = await controls.cancel_run(
        request.app.state, row["run_id"], command, authorization, company_id, request.state.trace_id
    )
    return success(
        request, {**data, "requestId": str(row["request_id"]), "commandId": str(command.requestId)}
    )


@router.post(
    "/workbench-api/background-investigations/{request_id}/continue",
    status_code=202,
    summary="本人续权并继续原调查",
)
async def continue_investigation(
    request_id: UUID,
    body: WorkbenchCommand,
    request: Request,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """参数: 原调查号、用于重试的续权命令号与版本、当前登录和公司。返回: 同一调查的续权回执。"""
    row = await find_owned(request, request_id, authorization, company_id)
    command = await control_parameters(request.app.state.store, row, body)
    data = await controls.continue_run(
        request.app.state, row["run_id"], command, authorization, company_id, request.state.trace_id
    )
    return success(
        request, {**data, "requestId": str(row["request_id"]), "commandId": str(command.requestId)}
    )


async def control_parameters(store, row: dict, body: WorkbenchCommand | None) -> ControlRequest:
    """参数: 本人任务、数据库及页面命令。返回: 保留首次版本的正式控制请求，以便查重。"""
    command_id = body.commandId if body else uuid5(row["run_id"], "offline:cancel")
    version = body.expectedVersion if body else None
    if version is None:
        version = row["version"]
        # 刷新后只保留命令编号也能核对原回执。使用原版本，避免把重试解释成另一条命令。
        for past in await store.control_history(row["run_id"]):
            if str(past["request_id"]) == str(command_id):
                version = past["expected_version"]
                break
    return ControlRequest(requestId=command_id, expectedVersion=version)


# 本机调试工作台复用正式的报告和证据接口；登录和联调按钮只注册到这一份独立应用。
app = create_app(offline_resources)
app.middleware("http")(offline_guard)
app.include_router(router)
