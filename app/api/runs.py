"""案件核查的页面接口。先看 create_run 受理请求，再看 get_run 读取结果。"""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header, Path, Query, Request, Response

from app.errors import AppError
from app.schemas.response import ApiResponse, success
from app.schemas.run import ControlRequest, CreateRunRequest, ReinvestigationRequest
from app.services import controls, runs

router = APIRouter(prefix="/api/ai/runs", tags=["案件核查"])

# Annotated 同时说明类型和取值位置。例如 CompanyHeader 让 FastAPI 读取 X-Company-Id 请求头。
LoginHeader = Annotated[
    str | None, Header(alias="Authorization", description="当前员工的 Bearer 登录令牌。")
]
CompanyHeader = Annotated[
    str | None, Header(alias="X-Company-Id", description="当前员工在页面上选择的公司编号。")
]
RunId = Annotated[UUID, Path(description="受理接口返回的核查任务 runId。")]
EvidenceId = Annotated[UUID, Path(description="报告中引用的证据编号 evidenceId。")]

ERROR_RESPONSES = {
    422: {"model": ApiResponse, "description": "请求字段格式不正确。"},
    401: {"model": ApiResponse, "description": "需要当前员工的登录令牌。"},
    403: {"model": ApiResponse, "description": "没有该公司、案件或字段的查看权限。"},
    404: {"model": ApiResponse, "description": "在本人可访问的范围内找不到记录。"},
    409: {"model": ApiResponse, "description": "请求编号冲突，或原案件依据已经变化。"},
    503: {"model": ApiResponse, "description": "外部服务或数据库暂时无法完成请求。"},
}


# @router.post 登记路由。页面发送 POST /api/ai/runs 时，FastAPI 调用下面的 create_run。
@router.post(
    "",
    summary="发起案件核查",
    status_code=202,
    response_model=ApiResponse,
    response_description="受理成功后返回任务编号和状态。",
    responses=ERROR_RESPONSES,
)
async def create_run(
    body: CreateRunRequest,
    request: Request,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """为客服的一次提问申请案件核查。页面随后用 runId 查看进度和报告。

    参数: body 包含案件编号 caseId、问题 question、幂等请求编号 requestId，以及可省略的
    agentType。authorization 是登录令牌，company_id 是当前所选公司。request 由 FastAPI
    提供，响应会带上本次 HTTP 请求的追踪号。

    返回: 成功为 HTTP 202，data 包含 runId、caseId、agentType、status 等任务
    信息。相同请求重试时沿用原任务。
    """
    data = await runs.create_run(
        request.app.state, body, authorization, company_id, request.state.trace_id
    )
    return success(request, data)


@router.get(
    "/{run_id}",
    summary="查看核查进度和报告",
    response_model=ApiResponse,
    response_description="返回任务状态以及当前允许查看的报告。",
    responses=ERROR_RESPONSES,
)
async def get_run(
    run_id: RunId,
    request: Request,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """打开一项已有的核查。工作台可重复查询同一个任务来刷新进度。

    参数: run_id 是受理时取得的任务 UUID。authorization 是查看人的登录令牌，
    company_id 是查看时所选公司，request 用于取得本次请求的追踪号。

    返回: 成功为 HTTP 200，data 包含任务状态 status 和报告 report。
    报告尚未生成或依据已失效时 report 为 null。
    """
    data = await runs.get_run(
        request.app.state, run_id, authorization, company_id, request.state.trace_id
    )
    return success(request, data)


@router.get(
    "",
    summary="查询本人发起的核查",
    response_model=ApiResponse,
    response_description="返回当前员工在所选公司发起的任务分页。",
    responses=ERROR_RESPONSES,
)
async def list_runs(
    request: Request,
    page_no: Annotated[int, Query(alias="pageNo", ge=1, le=10000, description="页码。")] = 1,
    page_size: Annotated[int, Query(alias="pageSize", ge=1, le=100, description="每页数量。")] = 20,
    agent_type: Annotated[
        Literal["CASE_BRIEF"], Query(alias="agentType", description="筛选核查类型。")
    ] = "CASE_BRIEF",
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """让客服在任务列表中找回本人发起的一次核查。

    参数: pageNo 默认 1，范围 1 到 10000。pageSize 默认 20，范围 1 到 100。
    agentType 默认为 CASE_BRIEF。authorization 是登录令牌，company_id 是所选公司，
    request 用于取得本次请求的追踪号。

    返回: 成功为 HTTP 200，data 含 records 列表、total 总条数、pageNo 页码和
    pageSize 每页数量。每条记录提供 runId、caseId、status 等摘要。
    """
    data = await runs.list_runs(
        request.app.state,
        page_no,
        page_size,
        agent_type,
        authorization,
        company_id,
        request.state.trace_id,
    )
    return success(request, data)


@router.get(
    "/{run_id}/steps",
    summary="查看任务的执行步骤",
    response_model=ApiResponse,
    response_description="返回任务元数据和模型、工具调用时间线。",
    responses=ERROR_RESPONSES,
)
async def get_steps(
    run_id: RunId,
    request: Request,
    page_no: Annotated[int, Query(alias="pageNo", ge=1, le=10000)] = 1,
    page_size: Annotated[int, Query(alias="pageSize", ge=1, le=100)] = 20,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """查看核查过程中已经发生的模型调用和工具调用。

    参数: run_id 是要查看的任务 UUID。authorization 是查看人的登录令牌，company_id
    是所选公司，request 用于取得本次请求的追踪号。

    返回: 成功为 HTTP 200，data 含任务元数据和 steps 列表。每一步包含调用
    类别 kind、名称 name、状态 status 等。pageNo 和 pageSize 指定本页的 records。
    """
    data = await runs.get_steps(
        request.app.state, run_id, authorization, company_id, request.state.trace_id
    )
    # 分页只对本次已核准展示的时间线进行，翻页不会再次执行工具或模型。
    steps = data["steps"]
    start = (page_no - 1) * page_size
    data.update(
        records=steps[start : start + page_size],
        pageNo=page_no,
        pageSize=page_size,
        total=len(steps),
    )
    return success(request, data)


@router.get(
    "/{run_id}/evidence/{evidence_id}",
    summary="查看报告引用的一条证据",
    response_model=ApiResponse,
    response_description="返回本次任务中当前允许查看的证据。",
    responses=ERROR_RESPONSES,
)
async def get_evidence(
    run_id: RunId,
    evidence_id: EvidenceId,
    request: Request,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """客服点击报告中的引用编号时，查看该结论依据的是哪条业务记录、哪个字段。

    参数: run_id 是报告所属任务的 UUID，evidence_id 是报告中引用的证据 UUID。
    authorization 是查看人的登录令牌，company_id 是所选公司，request 用于取得本次请求追踪号。

    返回: 成功为 HTTP 200，data 含 evidenceId、来源记录 sourceKey、来源版本
    sourceVersion、原始字段 fieldPath 和事实值 value 等。
    """
    data = await runs.get_evidence(
        request.app.state, run_id, evidence_id, authorization, company_id, request.state.trace_id
    )
    return success(request, data)


@router.post(
    "/{run_id}/cancellations",
    summary="取消本次核查",
    response_model=ApiResponse,
    responses=ERROR_RESPONSES,
)
async def cancel_run(
    run_id: RunId,
    body: ControlRequest,
    request: Request,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """取消正在办理的调查，先让本次领取资格失效，再核对本案临时授权是否已撤回。

    参数: run_id 是要取消的任务。body 包含本次取消命令编号和页面看到的任务版本。
    authorization 为本人登录凭据，company_id 为当前公司，request 提供应用和追踪号。
    返回: 命令回执、任务号和当前状态。
    """
    # 取消只作用于页面上这笔任务。若同时提交新问题，拒绝请求，避免客服误以为新问题也已受理。
    if body.question is not None:
        raise AppError("REQUEST_INVALID", "只有另开调查可以修改问题", 422)
    data = await controls.cancel_run(
        request.app.state, run_id, body, authorization, company_id, request.state.trace_id
    )
    return success(request, data)


@router.post(
    "/{run_id}/reauthorizations",
    summary="本人续权并继续",
    response_model=ApiResponse,
    responses={
        **ERROR_RESPONSES,
        202: {"model": ApiResponse, "description": "知识调查续权申请已受理"},
    },
)
async def continue_run(
    run_id: RunId,
    body: ControlRequest,
    request: Request,
    response: Response,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """为等待授权的调查申请续权，使 Worker 可以继续处理原问题。

    参数: run_id 是等待续权的任务。body 包含本次续权命令编号和页面看到的任务版本。
    authorization 为本人登录凭据，company_id 为当前公司，request 提供应用和追踪号。
    返回: 命令回执、任务号和当前状态。
    """
    # 续权会接着原问题和已有证据调查。允许在这里改题，会让后续结论混用两个问题的调查进度。
    if body.question is not None:
        raise AppError("REQUEST_INVALID", "只有另开调查可以修改问题", 422)
    data = await controls.continue_run(
        request.app.state, run_id, body, authorization, company_id, request.state.trace_id
    )
    if data.get("toolProfile") == "CASE_KNOWLEDGE_V1":
        response.status_code = 202
    return success(request, data)


@router.post(
    "/{run_id}/reinvestigations",
    summary="另开一次调查",
    response_model=ApiResponse,
    responses={**ERROR_RESPONSES, 202: {"model": ApiResponse, "description": "新的知识调查已受理"}},
)
async def reinvestigate(
    run_id: RunId,
    body: ReinvestigationRequest,
    request: Request,
    response: Response,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """原任务保留，返回重新核查的新任务编号。

    参数: run_id 为原任务，body 包含命令编号和可选的新问题。案件概览还须传页面看到的任务版本。
    authorization 为本人登录凭据，company_id 为当前公司，request 提供应用和追踪号。
    返回: 命令回执、任务号和当前状态。
    """
    data = await controls.reinvestigate(
        request.app.state, run_id, body, authorization, company_id, request.state.trace_id
    )
    if data.get("toolProfile") == "CASE_KNOWLEDGE_V1":
        response.status_code = 202
    return success(request, data)


@router.get("/{run_id}/control-receipt", summary="查看最近一次操作回执", response_model=ApiResponse)
async def control_receipt(
    run_id: RunId,
    request: Request,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """查询取消、续权或重新调查有没有办完。刷新只查询，不重复执行命令。

    参数: run_id 为原任务号，authorization 和 company_id 标识本人登录范围，request 提供追踪号。
    返回: hasReceipt 为假表示尚无操作，有回执时附命令编号、状态和可选的后继任务编号。
    """
    data = await controls.latest_receipt(
        request.app.state, run_id, authorization, company_id, request.state.trace_id
    )
    return success(request, data)
