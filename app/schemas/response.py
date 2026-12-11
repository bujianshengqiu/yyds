"""工作台所有接口使用同一种 JSON 外壳，具体业务结果放在 data 中。"""

from fastapi import Request
from pydantic import BaseModel, Field


class ApiResponse(BaseModel):
    """本项目声明的响应结构，继承 Pydantic 的 BaseModel。

    Field(description=...) 给字段添加说明；本类描述结构，不会自动查询业务或创建报告。
    第四天 success() 直接返回同结构的字典，不需要额外创建这个类的实例。
    """

    code: str = Field(description="成功为 SUCCESS，失败时为具体错误码")
    message: str = Field(description="给调用方的结果说明")
    data: dict | list | None = Field(description="该接口的结果；失败时为空或包含字段错误列表")
    traceId: str = Field(description="服务器为本次 HTTP 请求生成的追踪编号")


def success(request: Request, data: dict | list) -> dict:
    """生成成功响应。参数: request 提供本次追踪号，data 是已经取得的结果。返回: 统一响应字典。"""
    # request.state 是框架的当前请求存储；trace_id 在启动模块的 trace_request() 中提前赋值。
    # 第四天 data 来自 case_investigation.build_response()，包含报告、证据和工具记录。
    # 此处只组装 dict；接口将它返回给 FastAPI 后，框架才将字典序列化为 JSON 响应。
    return {"code": "SUCCESS", "message": "OK", "data": data, "traceId": request.state.trace_id}
