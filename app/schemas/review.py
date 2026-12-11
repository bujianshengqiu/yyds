"""人工底稿的输入只包含本人的决定；材料来源、原图和机器候选均由原任务读取。"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class OpenWorkbook(BaseModel):
    """首次建立底稿的固定请求编号；超时重试必须保留它。"""

    model_config = ConfigDict(extra="forbid")
    requestId: UUID


class WorkbookCommand(OpenWorkbook):
    """所有人工动作都带页面刚取得的底稿版本，防止覆盖已发生的新判断。"""

    expectedVersion: int = Field(ge=1, strict=True)


class ReviewCandidate(WorkbookCommand):
    """记录候选上的人工意见，保留上一判断引用；不能直接更新机器值。"""

    candidateId: UUID
    decision: Literal["CONFIRM_VALUE", "KEEP_UNKNOWN", "WITHDRAW"]
    value: str | None = Field(default=None, max_length=200)
    reason: str = Field(min_length=1, max_length=1000)
    expectedPreviousReviewId: UUID | None = None


class DraftSupplement(WorkbookCommand):
    """补件原因和可执行的拍摄要求；此动作只登记AI底稿，不发送正式通知。"""

    reason: str = Field(min_length=1, max_length=1000)
    instruction: str = Field(min_length=1, max_length=1000)


class AttachMaterialRun(WorkbookCommand):
    """将已经成功的新材料任务接到原草稿，记录为何采用新一轮材料。"""

    draftId: UUID
    newRunId: UUID
    selectionReason: str = Field(min_length=1, max_length=1000)


class FinishWorkbook(WorkbookCommand):
    """人工确认工作底稿已核对的理由；不是批准退款、受理或材料审核命令。"""

    reason: str = Field(min_length=1, max_length=1000)
