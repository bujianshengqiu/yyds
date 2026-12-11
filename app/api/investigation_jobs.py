"""后台案件调查接口：只接收参数并调用业务主线，不在接口里等待模型。"""

from uuid import UUID

from fastapi import APIRouter, Header, Request
from pydantic import BaseModel, ConfigDict, Field

from app.jobs import service
from app.schemas.case_investigation import InvestigationRequest
from app.schemas.response import success

router = APIRouter(prefix="/api/ai/case-investigation-jobs", tags=["后台案件调查"])


class CreateJob(InvestigationRequest):
    """案件输入沿用前几天，另加幂等提交编号及可选的原调查编号。"""

    requestId: UUID = Field(strict=False)
    predecessorRunId: UUID | None = Field(default=None, strict=False)


class CancelJob(BaseModel):
    """页面最后看到的控制版本；数据库据此阻止覆盖另一次操作。"""

    model_config = ConfigDict(extra="forbid")
    expectedVersion: int = Field(ge=1)


class ContinueJob(CancelJob):
    """续权命令号是本次本人操作的幂等编号，回执丢失时保持原编号和原版本。"""

    commandId: UUID


@router.post("", status_code=202)
async def create(
    body: CreateJob,
    request: Request,
    authorization: str | None = Header(default=None),
    company_id: str | None = Header(default=None, alias="X-Company-Id"),
):
    """参数: body为案件/问题/选项/请求号，request为资源，两个请求头为本人身份。
    返回: HTTP202任务受理状态。"""
    data = await service.create_job(
        body,
        authorization,
        company_id,
        request.state.trace_id,
        request.app.state.investigation_resources,
    )
    return success(request, data)


@router.get("")
async def recent(
    request: Request,
    authorization: str | None = Header(default=None),
    company_id: str | None = Header(default=None, alias="X-Company-Id"),
):
    """参数: 当前请求及本人登录/公司。返回: 本人最近20条可见任务，不执行模型。"""
    data = await service.list_jobs(
        authorization, company_id, request.state.trace_id, request.app.state.investigation_resources
    )
    return success(request, data)


@router.get("/by-request/{request_id}")
async def find_request(
    request_id: UUID,
    request: Request,
    authorization: str | None = Header(default=None),
    company_id: str | None = Header(default=None, alias="X-Company-Id"),
):
    """参数: 提交前生成的原请求号、当前请求和本人身份。返回: 原受理状态，解决提交回执丢失。"""
    data = await service.get_job(
        authorization,
        company_id,
        request.state.trace_id,
        request.app.state.investigation_resources,
        request_id=str(request_id),
    )
    return success(request, data)


@router.get("/{run_id}")
async def find_run(
    run_id: UUID,
    request: Request,
    authorization: str | None = Header(default=None),
    company_id: str | None = Header(default=None, alias="X-Company-Id"),
):
    """参数: 原运行号、当前请求和本人身份。返回: 任务状态、可用操作及当前有权查看的结果。"""
    data = await service.get_job(
        authorization,
        company_id,
        request.state.trace_id,
        request.app.state.investigation_resources,
        run_id=str(run_id),
    )
    return success(request, data)


@router.post("/{run_id}/cancel")
async def cancel(
    run_id: UUID,
    body: CancelJob,
    request: Request,
    authorization: str | None = Header(default=None),
    company_id: str | None = Header(default=None, alias="X-Company-Id"),
):
    """参数: 原运行号、页面版本、当前本人身份。返回: 取消状态，不将取消描述为供应商一定停止计费。"""
    data = await service.cancel_job(
        str(run_id),
        body.expectedVersion,
        authorization,
        company_id,
        request.state.trace_id,
        request.app.state.investigation_resources,
    )
    return success(request, data)


@router.post("/{run_id}/continue")
async def continue_run(
    run_id: UUID,
    body: ContinueJob,
    request: Request,
    authorization: str | None = Header(default=None),
    company_id: str | None = Header(default=None, alias="X-Company-Id"),
):
    """参数: 原运行号、续权号、原页面版本和当前登录。返回: 本人重新授权后的原任务状态。"""
    data = await service.continue_job(
        str(run_id),
        str(body.commandId),
        body.expectedVersion,
        authorization,
        company_id,
        request.state.trace_id,
        request.app.state.investigation_resources,
    )
    return success(request, data)
