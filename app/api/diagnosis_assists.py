"""诊断页面入口：接收输入，调用七步Service，再返回首次排查结果。"""

import asyncio

from fastapi import APIRouter, Header, Request

from app.errors import AppError
from app.schemas.diagnosis_assist import DiagnosisRequest
from app.schemas.response import success
from app.services.diagnosis_assist import diagnose

router = APIRouter(prefix="/api/ai/diagnosis-assists", tags=["诊断辅助"])


@router.post("", status_code=200)
async def create_diagnosis(
    body: DiagnosisRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    company_id: str | None = Header(default=None, alias="X-Company-Id"),
):
    """在一次请求中取得初步排查建议，不修改案件和复核单。

    参数: body包含caseId和客服补充symptomNote；request是FastAPI请求对象；
        authorization是本人登录凭据；company_id是页面选择的候选公司。
    返回: HTTP200、可信背景、待核方向、安全下一问与原文；拒绝或超时返回明确错误。
    """
    # 1、app.state是FastAPI的应用存储，investigation_resources由启动函数lifespan赋值。
    # 同一字典复用已有HTTP、模型和知识库连接；不会再创建一套AI服务。
    resources = request.app.state.investigation_resources
    timeout = (
        resources.get("debugTimeoutSeconds") or resources["settings"].knowledge_timeout_seconds
    )
    try:
        # 2、asyncio.timeout是Python标准库的有限等待范围；await等待Service返回结果。
        async with asyncio.timeout(timeout):
            result = await diagnose(
                body, authorization, company_id, request.state.trace_id, resources
            )
    except TimeoutError as error:
        raise AppError(
            "DIAGNOSIS_TIMEOUT", "本次排查超时，尚未交付建议，请核实后再发起", 504
        ) from error
    # 3、success是本项目统一返回函数，补code/message/traceId；本接口完成后返回200而非排队202。
    return success(request, result)
