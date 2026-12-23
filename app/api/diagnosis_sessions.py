"""辅助诊断会话接口：接收首轮/反馈，交七步Service；查询接口只读取已保存结果。"""

import asyncio
from uuid import UUID

from fastapi import APIRouter, Header, Request

from app.errors import AppError
from app.schemas.diagnosis_assist import DiagnosisFeedback, DiagnosisHandoff, StartDiagnosisSession
from app.schemas.response import success
from app.services.diagnosis_sessions import (
    find_sessions,
    request_handoff,
    submit_turn,
    view_session,
)

router = APIRouter(prefix="/api/ai/diagnosis-sessions", tags=["多轮诊断"])


@router.post("")
async def start_session(
    body: StartDiagnosisSession,
    request: Request,
    authorization: str = Header(),
    company_id: str = Header(alias="X-Company-Id"),
):
    """参数: 案件、补充现象、请求编号及本人请求头。返回: 已保存的首轮会话；不写复核结果。"""
    resources = request.app.state.investigation_resources
    seconds = (
        resources.get("debugTimeoutSeconds") or resources["settings"].knowledge_timeout_seconds
    )
    try:
        # asyncio.timeout限定同步请求总等待；超时后查原requestId，不能自动创建新的收费轮次。
        async with asyncio.timeout(seconds):
            data = await submit_turn(
                body, authorization, company_id, request.state.trace_id, resources
            )
    except TimeoutError as error:
        raise AppError("DIAGNOSIS_TIMEOUT", "本轮等待超时，请按原请求编号查询状态", 504) from error
    return success(request, data)


@router.post("/{session_id}/handoff")
async def handoff_session(
    session_id: UUID,
    body: DiagnosisHandoff,
    request: Request,
    authorization: str = Header(),
    company_id: str = Header(alias="X-Company-Id"),
):
    """参数: 会话号、原版本、结束理由、幂等编号及本人身份。返回: 停止AI追问后的交接草稿。

    API只接收参数并调用Service；这个操作不派工、不确认根因，也不产生新的模型请求。
    """
    data = await request_handoff(
        body,
        authorization,
        company_id,
        request.state.trace_id,
        request.app.state.investigation_resources,
        str(session_id),
    )
    return success(request, data)


@router.get("")
async def list_sessions(
    caseId: str,
    request: Request,
    authorization: str = Header(),
    company_id: str = Header(alias="X-Company-Id"),
):
    """参数: 案件号及当前本人身份。返回: 本人本案最近会话列表，不调用模型。"""
    data = await find_sessions(
        caseId,
        authorization,
        company_id,
        request.state.trace_id,
        request.app.state.investigation_resources,
    )
    return success(request, data)


@router.get("/by-request/{request_id}")
async def find_by_request(
    request_id: UUID,
    request: Request,
    authorization: str = Header(),
    company_id: str = Header(alias="X-Company-Id"),
):
    """参数: 首次提交保存的requestId及当前身份。返回: 原会话，不再次发起诊断。"""
    data = await view_session(
        authorization,
        company_id,
        request.state.trace_id,
        request.app.state.investigation_resources,
        request_id=str(request_id),
    )
    return success(request, data)


@router.get("/{session_id}")
async def find_session(
    session_id: UUID,
    request: Request,
    authorization: str = Header(),
    company_id: str = Header(alias="X-Company-Id"),
):
    """参数: 会话号和当前本人身份。返回: 重新核权后的各轮记录；过期时不展示旧原文。"""
    data = await view_session(
        authorization,
        company_id,
        request.state.trace_id,
        request.app.state.investigation_resources,
        session_id=str(session_id),
    )
    return success(request, data)


@router.post("/{session_id}/feedback")
async def continue_session(
    session_id: UUID,
    body: DiagnosisFeedback,
    request: Request,
    authorization: str = Header(),
    company_id: str = Header(alias="X-Company-Id"),
):
    """参数: 原会话、原问题、并发版本、核实反馈和请求编号。返回: 已保存的下一轮及完整历史。"""
    resources = request.app.state.investigation_resources
    seconds = (
        resources.get("debugTimeoutSeconds") or resources["settings"].knowledge_timeout_seconds
    )
    try:
        async with asyncio.timeout(seconds):
            data = await submit_turn(
                body, authorization, company_id, request.state.trace_id, resources, str(session_id)
            )
    except TimeoutError as error:
        raise AppError(
            "DIAGNOSIS_TIMEOUT", "反馈处理等待超时，请查询原会话，不自动重发", 504
        ) from error
    return success(request, data)
