"""人工核对入口：接收一次动作，调用明确业务方法，返回同一请求的办理回执。"""

from uuid import UUID

from fastapi import APIRouter, Request, Response

from app.api.runs import CompanyHeader, LoginHeader
from app.review import service
from app.schemas.response import ApiResponse, success
from app.schemas.review import (
    AttachMaterialRun,
    DraftSupplement,
    FinishWorkbook,
    OpenWorkbook,
    ReviewCandidate,
)

router = APIRouter(tags=["人工核对与补件底稿"])


@router.post(
    "/api/ai/material-runs/{run_id}/workbooks", status_code=201, response_model=ApiResponse
)
async def open_workbook(
    run_id: UUID,
    body: OpenWorkbook,
    request: Request,
    response: Response,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """参数: 成功材料任务、固定请求号、当前登录与公司。返回: 已建立底稿编号及独立版本。"""
    response.headers["Cache-Control"] = "no-store"
    data = await service.open_workbook(
        request.app.state,
        run_id,
        body.model_dump(mode="json"),
        authorization,
        company_id,
        request.state.trace_id,
    )
    return success(request, data)


@router.get("/api/ai/review-workbooks/{workbook_id}", response_model=ApiResponse)
async def get_workbook(
    workbook_id: UUID,
    request: Request,
    response: Response,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """参数: 本人底稿号与当前身份。返回: 当前获准的原报告、人工记录、补件草稿和比较结果。"""
    response.headers["Cache-Control"] = "no-store"
    data = await service.get_workbook(
        request.app.state, workbook_id, authorization, company_id, request.state.trace_id
    )
    return success(request, data)


@router.post("/api/ai/review-workbooks/{workbook_id}/review", response_model=ApiResponse)
async def review_candidate(
    workbook_id: UUID,
    body: ReviewCandidate,
    request: Request,
    response: Response,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """参数: 候选、决定、原页确认值、理由及前次判断和底稿版本。返回: 追加判断后的回执。"""
    response.headers["Cache-Control"] = "no-store"
    data = await service.change_workbook(
        request.app.state,
        workbook_id,
        "review",
        body.model_dump(mode="json"),
        authorization,
        company_id,
        request.state.trace_id,
    )
    return success(request, data)


@router.post("/api/ai/review-workbooks/{workbook_id}/draft", response_model=ApiResponse)
async def draft_supplement(
    workbook_id: UUID,
    body: DraftSupplement,
    request: Request,
    response: Response,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """参数: 需要补件的原因、明确要求及幂等编号和版本。返回: OPEN草稿回执，尚未发送通知。"""
    response.headers["Cache-Control"] = "no-store"
    data = await service.change_workbook(
        request.app.state,
        workbook_id,
        "draft",
        body.model_dump(mode="json"),
        authorization,
        company_id,
        request.state.trace_id,
    )
    return success(request, data)


@router.post("/api/ai/review-workbooks/{workbook_id}/attach", response_model=ApiResponse)
async def attach_material_run(
    workbook_id: UUID,
    body: AttachMaterialRun,
    request: Request,
    response: Response,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """参数: 原草稿、新成功任务、采用理由与版本。返回: 接入新轮的回执；新候选重新人工核对。"""
    response.headers["Cache-Control"] = "no-store"
    data = await service.change_workbook(
        request.app.state,
        workbook_id,
        "attach",
        body.model_dump(mode="json"),
        authorization,
        company_id,
        request.state.trace_id,
    )
    return success(request, data)


@router.post("/api/ai/review-workbooks/{workbook_id}/finish", response_model=ApiResponse)
async def finish_workbook(
    workbook_id: UUID,
    body: FinishWorkbook,
    request: Request,
    response: Response,
    authorization: LoginHeader = None,
    company_id: CompanyHeader = None,
):
    """参数: 完成本轮核对的理由及版本。返回: 条件齐全时HANDOFF_READY；正式业务仍由Java办理。"""
    response.headers["Cache-Control"] = "no-store"
    data = await service.change_workbook(
        request.app.state,
        workbook_id,
        "finish",
        body.model_dump(mode="json"),
        authorization,
        company_id,
        request.state.trace_id,
    )
    return success(request, data)
