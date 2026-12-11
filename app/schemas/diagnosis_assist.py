"""诊断输入与模型候选：这里只声明字段，既不查数据库，也不调用模型。"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class DiagnosisRequest(BaseModel):
    """客服选择药品质量投诉案件，补充已经发生的现象；批号和身份由Java核实。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    caseId: str = Field(pattern=r"^[1-9][0-9]{0,18}$")
    symptomNote: str = Field(default="", max_length=1000)


class CitedSuggestion(BaseModel):
    """模型从已检索原文选出的一句话；不是已经确认的药品质量问题。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(min_length=1, max_length=300)
    evidenceIds: list[str] = Field(min_length=1, max_length=1)
    # quote保留原句，Service要求text等于quote并且整句确实存在于对应片段。
    quote: str = Field(min_length=1, max_length=300)


class DiagnosisDraft(BaseModel):
    """模型只能提出可能方向与安全补问，不能填写确定根因或自动理赔动作。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    hypotheses: list[CitedSuggestion] = Field(max_length=3)
    missingInformation: list[str] = Field(max_length=3)
    nextQuestion: CitedSuggestion | None
    # 资料没有相关完整问句时说明缺口，不强迫模型硬凑问题。
    insufficientReason: str = Field(default="", max_length=300)


class StartDiagnosisSession(DiagnosisRequest):
    """沿用首轮输入，增加本次请求编号；网络重试必须保留同一个编号。"""

    requestId: UUID = Field(strict=False)


class DiagnosisFeedback(BaseModel):
    """客服对上一问的核实转述，不是药店签名，也不是质检记录。"""

    model_config = ConfigDict(extra="forbid")
    requestId: UUID
    expectedVersion: int = Field(strict=True, ge=1)
    questionId: UUID
    answerStatus: Literal["ANSWERED", "UNKNOWN"]
    answer: str = Field(default="", strict=True, max_length=1000)
    confirmed: Literal[True]


class TrackedHypothesis(CitedSuggestion):
    """有出处的候选方向，加上本轮关注程度；没有已确认或已排除状态。"""

    attention: Literal["PRIORITY", "KEEP", "LOWER"] = "KEEP"
    reason: str = Field(default="尚缺少能区分方向的反馈，继续保留。", max_length=300)
    feedbackTurnNos: list[int] = Field(default_factory=list, max_length=3)
    ruleEvidenceId: str | None = None
    ruleQuote: str = Field(default="", max_length=300)


class DiagnosisHandoff(BaseModel):
    """客服主动结束自动追问；只登记AI交接说明，不创建复核委托或指派人员。"""

    model_config = ConfigDict(extra="forbid")
    requestId: UUID
    expectedVersion: int = Field(strict=True, ge=1)
    reason: str = Field(strict=True, min_length=1, max_length=500)
    confirmed: Literal[True]


class FollowupDiagnosisDraft(DiagnosisDraft):
    """多轮沿用首轮结构，增加反馈为什么改变关注程度的可核对依据。"""

    hypotheses: list[TrackedHypothesis] = Field(max_length=3)


class HypothesisChoice(BaseModel):
    """模型选择本轮原句编号并解释关注变化；不让模型重复抄写引用正文。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    sentenceId: str
    attention: Literal["PRIORITY", "KEEP", "LOWER"]
    reason: str = Field(min_length=1, max_length=300)
    feedbackTurnNos: list[int] = Field(default_factory=list, max_length=3)
    ruleSentenceId: str | None = None


class FollowupSelection(BaseModel):
    """Day9模型输出协议；程序按选中的编号回填原句，转换成页面沿用的诊断报告。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    hypotheses: list[HypothesisChoice] = Field(max_length=3)
    missingInformation: list[str] = Field(max_length=3)
    nextQuestionId: str | None
    insufficientReason: str = Field(default="", max_length=300)
