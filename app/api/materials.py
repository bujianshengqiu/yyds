"""材料核对接口：接收输入，调用清楚的业务主线，返回任务或经过当前授权的标准页。"""

from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import Response

from app.api.runs import CompanyHeader, LoginHeader
from app.materials import service
from app.schemas.material import MaterialControlRequest, MaterialRunRequest
from app.schemas.response import ApiResponse, success

router = APIRouter(prefix="/api/ai/material-runs", tags=["案件材料核对"])


@router.post("", status_code=202, response_model=ApiResponse, summary="提交本案材料核对")
async def create_material_run(
    body: MaterialRunRequest,
    request: Request,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """参数: 案件版本、材料编号、问题、重试号及本人登录与公司。返回: 202和受理任务摘要。

    这里不下载文件或执行视觉模型。Service固定输入并取得双授权，Worker随后领取原任务。
    """
    result = await service.create_run(
        request.app.state, body, authorization, company_id, request.state.trace_id
    )
    return success(request, result)


@router.get("/{run_id}", response_model=ApiResponse, summary="查看材料核对进度与报告")
async def get_material_run(
    run_id: UUID,
    request: Request,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """参数: 原任务号和当前本人身份。返回: 当前状态、可见的候选与比较结果；不再次调用模型。"""
    result = await service.get_run(
        request.app.state, run_id, authorization, company_id, request.state.trace_id
    )
    return success(request, result)


@router.get("/{run_id}/pages/{page_id}", summary="打开报告引用的标准页")
async def get_material_page(
    run_id: UUID,
    page_id: UUID,
    request: Request,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """参数: 任务和报告内的页图编号、当前身份。返回: 核对摘要后的PNG，禁止浏览器持久缓存。"""
    page = await service.get_page(
        request.app.state, run_id, page_id, authorization, company_id, request.state.trace_id
    )
    return Response(
        content=page["content"],
        media_type="image/png",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.post("/{run_id}/cancel", response_model=ApiResponse, summary="取消材料核对")
async def cancel_material_run(
    run_id: UUID,
    body: MaterialControlRequest,
    request: Request,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """参数: 原任务、固定命令和页面版本、本人身份。返回: 本地取消及两份授权清理的实际状态。"""
    result = await service.cancel_run(
        request.app.state, run_id, body, authorization, company_id, request.state.trace_id
    )
    return success(request, result)


@router.post("/{run_id}/continue", response_model=ApiResponse, summary="本人续权并继续材料核对")
async def continue_material_run(
    run_id: UUID,
    body: MaterialControlRequest,
    request: Request,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """参数: 待续权任务、原命令编号与版本、本人身份。返回: 原输入取得两份许可后的继续状态。"""
    result = await service.continue_run(
        request.app.state, run_id, body, authorization, company_id, request.state.trace_id
    )
    return success(request, result)
