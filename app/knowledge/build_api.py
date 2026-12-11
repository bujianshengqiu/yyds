"""Java 知识目录向 AI 投递已送审的版本、查询构建进度、控制重试及读取审核原文。"""

import json
from hmac import compare_digest
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.errors import AppError
from app.schemas.response import success


class VersionReference(BaseModel):
    """Java 已核过权限的版本引用。内部接口不接收模型参数、裸文件地址或任意对象路径。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    documentId: str = Field(pattern=r"^[1-9][0-9]{0,18}$")
    versionId: str = Field(pattern=r"^[1-9][0-9]{0,18}$")
    sourceHash: str = Field(pattern=r"^[0-9a-f]{64}$")
    # Java冻结构建配置；新增混合协议，历史版本的配置仍可查询与复核。
    indexProfile: Literal["KB_TEXT_V1", "KB_BAILIAN_V1", "KB_BAILIAN_HYBRID_V2"]

    @field_validator("documentId", "versionId")
    @classmethod
    def check_java_id(cls, value):
        """参数: 文档或版本编号。返回: Java 能安全表示的正整数编号。"""
        if int(value) >= 2**63:
            raise ValueError("文档或版本编号超出范围")
        return value


Identifier = Annotated[
    str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
]


class BuildRequest(VersionReference):
    """送审一次就固定 buildId；Java 超时重投时必须使用同一编号。"""

    buildId: Identifier


class ControlRequest(VersionReference):
    """操作编号用于查重，修索引时只复用这版已经生成的向量。"""

    operationId: Identifier
    action: Literal["RETRY", "REPAIR_INDEX"]


def unique_fields(pairs):
    """参数: JSON 键值对。返回: 无重复字段的对象，避免两个系统读取不同 buildId。"""
    result = {}
    for key, value in pairs:
        if key in result:
            raise AppError("DUPLICATE_JSON_KEY", "同一条指令含有重复字段", 422)
        result[key] = value
    return result


class BuildRoute(APIRoute):
    """所有知识内部接口先识别 Java 身份，再读取有限大小的请求正文。"""

    def get_route_handler(self):
        """参数: 无。返回: 带入站身份验证的 FastAPI 处理函数。"""
        handle = super().get_route_handler()

        async def authenticated(request):
            """参数: 内部请求。返回: 通过身份、大小与 JSON 校验后的业务响应。"""
            expected = getattr(request.app.state, "knowledge_build_token", "")
            if getattr(request.app.state, "builds", None) is None:
                raise AppError("KNOWLEDGE_DISABLED", "知识构建尚未启用", 503)
            tokens = request.headers.getlist("X-Service-Token")
            if (
                not expected
                or len(tokens) != 1
                or not compare_digest(tokens[0].encode(), expected.encode())
            ):
                raise AppError("SERVICE_UNAUTHENTICATED", "内部知识接口需要服务凭据", 401)
            if request.method == "POST":
                raw = bytearray()
                async for block in request.stream():
                    if len(raw) + len(block) > 65536:
                        raise AppError("REQUEST_TOO_LARGE", "构建命令超过 64 KiB", 413)
                    raw.extend(block)
                try:
                    json.loads(bytes(raw), object_pairs_hook=unique_fields)
                except (ValueError, RecursionError) as error:
                    raise AppError("REQUEST_INVALID", "需要完整的 JSON 命令", 422) from error

                async def receive():
                    """参数: 无。返回: 向 FastAPI 提供已检查的正文，仍由请求模型检查各业务字段。"""
                    return {"type": "http.request", "body": bytes(raw), "more_body": False}

                request = Request(request.scope, receive)
            return await handle(request)

        return authenticated

# 这个接口是用来接收 Java 业务系统发送过来的请求
# 当页面上有新的资料进行提交的时候 然后Java的后台定时任务开始执行构建的时候 就会发送这个请求
router = APIRouter(
    prefix="/internal/ai/knowledge-builds", tags=["知识构建"], route_class=BuildRoute
)

# 真正的接口处理逻辑
# 接收Java的数据 然后把数据存储到 PostgreSQL 中就好了
@router.post("", status_code=202)
async def submit_build(body: BuildRequest, request: Request):
    """登记已送审的知识版本。参数: Java 版本引用和构建号。返回: 持久化状态；重复请求沿用原任务。"""
    data = await request.app.state.builds.submit(body.model_dump())
    return success(request, data)


@router.get("/{build_id}")
async def build_status(build_id: UUID, request: Request):
    """查询构建进度。参数: Java 登记的构建编号。返回: 当前阶段、回传进度、用量及片段统计。"""
    data = await request.app.state.builds.status(str(build_id))
    return success(request, data)


@router.post("/{build_id}/controls")
async def control_build(build_id: UUID, body: ControlRequest, request: Request):
    """重试构建或用已保存的向量修复索引。参数: 构建号、原版本、操作号及动作。返回: 本次操作回执。"""
    data = await request.app.state.builds.control(str(build_id), body.model_dump())
    return success(request, data)


@router.post("/{build_id}/review-previews")
async def preview_build(build_id: UUID, body: VersionReference, request: Request):
    """审核主管预览已完成的构建。参数: 构建号与固定版本引用。返回: 全文、片段及原文位置。"""
    data = await request.app.state.builds.preview(str(build_id), body.model_dump())
    return success(request, data)
