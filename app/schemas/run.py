"""页面提交案件核查时填写的请求体。"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class CreateRunRequest(BaseModel):
    """一次提交只需案件号、问题和请求编号。重复提交同一请求时沿用 requestId。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    requestId: UUID = Field(description="页面为本次提交生成的 UUID，网络重试时使用原值。")
    caseId: str = Field(
        pattern=r"^[1-9][0-9]{0,18}$",
        description="Java 系统中的案件编号，以字符串传入，最多 19 位数字且首位不能为零。",
    )
    question: str = Field(
        min_length=2,
        max_length=2000,
        description="客服希望核实的具体问题，去除首尾空白后为 2 到 2000 个字符。",
    )
    agentType: Literal["CASE_BRIEF"] = Field(
        default="CASE_BRIEF", description="案件核查类型，本阶段支持 CASE_BRIEF，可以省略。"
    )
    # 页面只选办理意图。资料范围、允许的工具和索引都由服务端按案件授权确定。
    taskMode: Literal["CASE_BRIEF", "CASE_KNOWLEDGE"] = Field(
        default="CASE_BRIEF",
        description="CASE_BRIEF 查案件事实；CASE_KNOWLEDGE 同时查询本人可见的已发布指引。",
    )

    @property
    def tool_profile(self) -> str:
        """参数: 无。返回: 当前办理模式向 Java 申请的固定工具授权范围。"""
        if self.taskMode == "CASE_KNOWLEDGE":
            return "CASE_KNOWLEDGE_V1"
        return "CASE_BRIEF_V1"


class ControlRequest(BaseModel):
    """本人对已看到的一个任务版本执行操作。网络重试时两个编号都要沿用。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    requestId: UUID = Field(description="这一次控制命令的稳定 UUID。")
    expectedVersion: int = Field(ge=1, strict=True, description="点击按钮时页面看到的任务版本。")
    question: str | None = Field(
        default=None, min_length=2, max_length=2000, description="仅重新调查可以改问题。"
    )


class ReinvestigationRequest(ControlRequest):
    """知识工作台提交新问题和请求号。若页面提供原任务版本，仍需核对该版本。"""

    expectedVersion: int | None = Field(default=None, ge=1, strict=True)
