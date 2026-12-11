"""材料核对只接收本案材料编号；原件地址、标准SN和授权范围由服务器取得。"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class MaterialRunRequest(BaseModel):
    """一轮材料核对的固定输入；换照片或案件版本时使用新的请求编号。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    requestId: UUID = Field(description="本次提交的稳定编号，回执不明时沿用原编号与原输入。")
    caseId: str = Field(pattern=r"^[1-9][0-9]{0,18}$", description="本公司真实售后案件主键。")
    question: str = Field(
        default="请核对本案药品外盒的批准文号与生产批号，并保留看不清或冲突的内容。",
        min_length=2,
        max_length=2000,
        description="本轮核对目标，不作为修改授权或猜测原件的指令。",
    )
    expectedCaseVersion: int = Field(ge=1, strict=True, description="选择材料时的当前案件版本。")
    materialIds: list[str] = Field(
        min_length=1, max_length=3, description="一至三份本案NAMEPLATE材料主键，不能重复。"
    )
    agentType: Literal["CASE_BRIEF"] = "CASE_BRIEF"
    taskMode: Literal["MATERIAL_EXTRACT"] = "MATERIAL_EXTRACT"

    @field_validator("materialIds")
    @classmethod
    def ordered_material_ids(cls, values):
        """参数: 页面选中的材料编号。返回: 校验后的数值排序列表，不用去重掩盖重复输入。"""
        for value in values:
            if (
                not value.isascii()
                or not value.isdigit()
                or value.startswith("0")
                or not 0 < int(value) < 2**63
            ):
                raise ValueError("材料编号必须是Java可表示的正整数主键")
        if len(set(values)) != len(values):
            raise ValueError("同一轮不能重复选择相同材料")
        return sorted(values, key=int)

    @property
    def tool_profile(self):
        """参数: 无。返回: 固定材料抽取用途，页面不能用请求字段提升工具权限。"""
        return "MATERIAL_EXTRACT_V1"


class MaterialControlRequest(BaseModel):
    """取消或本人续权只控制原任务；这里不接受替换材料或修改案件。"""

    model_config = ConfigDict(extra="forbid")
    requestId: UUID = Field(description="本次控制动作的稳定请求编号。")
    expectedVersion: int = Field(ge=1, strict=True, description="当前页面看到的任务版本。")
