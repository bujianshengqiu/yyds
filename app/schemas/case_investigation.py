"""首次案件调查的数据约定：页面输入、Java事实和模型候选报告分别检查。

这里的类由本项目定义；它们继承Pydantic的BaseModel，获得字段校验/序列化方法。
InvestigationRequest由FastAPI解析请求时创建；BusinessFact由工具回执校验创建；
CandidateReport及内部ReportClaim由图中collect_report解析模型JSON时创建；
TaskPlanItem/SubAgentResult/OrchestrationTrace由多Agent引擎（多Agent编排契约）使用。
这些类只描述数据形状，不发送HTTP、不调用模型，也不是数据库表。
"""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

# 来源速查：BaseModel、ConfigDict、Field、StrictInt由Pydantic提供。
# Field接收长度、正则等限制，供创建对象时校验；不是调用Java查询字段。
# Literal与Any来自Python typing：Literal列出允许的固定值，Any表示该字段可有不同类型。
# 本文件的类与字段名由项目定义；名称采用接口约定的caseId等写法，以便与页面/Java对应。


# 对象由FastAPI按接口参数body的类型声明创建，输入例如：
# {"caseId": "55", "question": "复核完成了吗？"}。
# 创建后用body.caseId、body.question读取；权限仍需Service请求IAM与Business核实。
class InvestigationRequest(BaseModel):
    """页面只选择案件并描述问题；租户、员工和工具权限必须由服务器核实。"""

    # model_config是Pydantic识别的配置名；extra="forbid"拒绝未声明的字段，
    # strict=True按声明的类型校验，例如caseId要求字符串，不把数字55自动转成"55"。
    model_config = ConfigDict(extra="forbid", strict=True)
    # Field没有给default时，该字段必填；pattern要求编号从1-9开头，后跟最多18位数字。
    caseId: str = Field(pattern=r"^[1-9][0-9]{0,18}$")
    question: str = Field(min_length=1, max_length=2000)
    # includeKnowledge由页面勾选，表示允许Agent按需使用知识工具，不强制每题检索。
    # bool仍受strict=True约束，不接受字符串"true"；不传时为默认关闭。
    includeKnowledge: bool = False
    # 预选本案材料即允许按需识读；空列表时不开放视觉工具，也不会调用视觉模型。
    materialIds: list[str] = Field(default_factory=list, max_length=3)


# 对象由工具validate_tool_receipt调用model_validate创建，输入是一条Java事实字典。
# 创建后用fact.fieldPath、fact.value等属性读取；来源与用途均取自Java，不能由模型编造。
class BusinessFact(BaseModel):
    """一条Java事实对应一个来源字段；来源版本是字符串，不能强行当成自增数字。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    # sourceKey标明哪条业务来源记录，例如SIMPLE_REFUND:6；不是属性名或表字段名。
    sourceKey: str = Field(min_length=1, max_length=200)
    # sourceVersion标明读取到的来源版本；fieldPath是Java投影中的字段路径，例如refund.status。
    sourceVersion: str = Field(min_length=1, max_length=160)
    fieldPath: str = Field(min_length=1, max_length=160)
    # value保存该字段原值，例如"PENDING"、189900、True或None；不能统一转成字符串。
    value: Any
    # allowedUsages是Java允许该来源支撑的用途列表；报告核验时要继续检查用途是否匹配。
    allowedUsages: list[str] = Field(min_length=1, max_length=20)


# 对象由Pydantic解析CandidateReport.confirmedFacts时逐项创建，输入例如：
# {"claimType": "REPAIR_TEST_PASSED", "evidenceIds": ["E5"]}。
# E5是否真的证明测试通过，由Service第5步检查后再生成页面文字。
class ReportClaim(BaseModel):
    """模型提出一项结论并引用证据；最终显示的文字由程序用核实后的字段生成。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    claimType: Literal[
        "CASE_TYPE",
        "HANDLING_STAGE",
        "REPAIR_TEST_PASSED",
        "RETURN_ACCEPTED",
        "DEVICE_COLLECTED",
        "DEVICE_NOT_COLLECTED",
        "REFUND_PENDING",
        "REFUND_SUCCEEDED",
        "NO_REFUND",
    ]
    evidenceIds: list[str] = Field(
        min_length=1,
        max_length=20,
        description="只填写支持本项业务结论的本轮E编号，例如E1；禁止知识UUID和材料candidateId。",
    )


# collect_report将模型文本交给model_validate_json创建本对象；system_prompt则通过
# model_json_schema读取本类字段规则，告诉模型应当输出怎样的JSON，后者不会创建报告实例。
# Pydantic会把类文档字符串写入JSON Schema的description，因此来源说明放在#注释中，
# 保持模型实际接收的结构说明与业务约定一致。
class KnowledgeGuidance(BaseModel):
    """一条知识解释的候选引用；标题、版本和行号由服务端补齐，模型不能自行编造。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    adviceDraft: str = Field(min_length=1, max_length=200)
    # 原文工具返回UUID形式的证据编号，与业务事实的E编号分开。
    evidenceId: str = Field(min_length=36, max_length=36)
    quote: str = Field(min_length=1, max_length=300)


class KnowledgeDraft(BaseModel):
    """解释草稿的数据结构；Pydantic只验结构，原句和许可由Service另行核验。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    knowledgeStatus: Literal["SUPPORTED_DRAFT", "INSUFFICIENT", "CONFLICT"]
    guidance: list[KnowledgeGuidance] = Field(max_length=4)
    knowledgeMissingReason: str = Field(default="", max_length=300)


class CandidateReport(BaseModel):
    """模型提出的报告草稿，不是可直接发布的最终结果。

    Pydantic只检查字段结构；Service第5步还要把阶段、金额、动作和引用逐一与Java事实比较。
    claimType表示“声称哪种事实”，evidenceIds表示“用哪几条本轮证据支持它”。
    """

    model_config = ConfigDict(extra="forbid", strict=True)
    # Literal限制只能是这两个案件类型；progressCode与建议动作还需核对本案真实阶段。
    caseType: Literal["REPAIR", "RETURN_REFUND"]
    progressCode: str = Field(min_length=1, max_length=50)
    # 列表中的每项都按上面的ReportClaim约定校验，创建后可用item.claimType取值。
    confirmedFacts: list[ReportClaim] = Field(min_length=2, max_length=12)
    suggestedActionCode: str = Field(min_length=1, max_length=64)
    # 金额用整数分，避免模型把189900分误写成189900元；没有退款记录时必须为null。
    # StrictInt是Pydantic严格整数类型，拒绝"189900"文本及True；| None表示允许JSON null。
    # 未设置默认值，因此字段必须出现在模型JSON里，即使本次没有退款也要明确填null。
    refundAmountFen: StrictInt | None
    currency: Literal["CNY"] | None
    # 总引用只收录上面业务分项，不把三种来源合并成一个列表。
    evidenceIds: list[str] = Field(
        min_length=1,
        max_length=60,
        description="仅汇总confirmedFacts各项evidenceIds的去重并集；不收录knowledge或材料引用。",
    )
    knowledge: KnowledgeDraft | None = None


# ========== 多Agent编排契约。single引擎不使用这些类，行为不变。 ==========


# Supervisor为每个子Agent生成一条任务；attempt_id用于区分同一任务的多次尝试，
# 重试时创建新的plan并递增attempt，Reducer按task_id+attempt_id决定保留哪个结果。
class TaskPlanItem(BaseModel):
    """一条子Agent任务计划；字段来自Supervisor规划，工具范围由dag_guard再核验。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    # task_id在本案内唯一，例如"t1"；子Agent结果用它回填，缺了就对不上账。
    taskId: str = Field(min_length=1, max_length=50)
    # agent_name只能是三个领域子Agent之一；Literal拒绝未知Agent，防止派发给不存在的执行者。
    agentName: Literal["erp_fact", "gsp_policy", "material_vision"]
    # objective用一句中文说明要查什么，例如"查退货是否已验收"。
    objective: str = Field(min_length=1, max_length=200)
    # depends_on列出必须先完成的taskId，空列表表示第1波可立即执行。
    dependsOn: list[str] = Field(default_factory=list, max_length=8)
    # required_tools限定该子Agent允许调用的工具名；dag_guard按agent白名单再过滤一次。
    requiredTools: list[str] = Field(default_factory=list, max_length=4)
    # attempt_id从1开始；重试同一任务时使用新plan并加1，便于回放和排错。
    attemptId: int = Field(default=1, ge=1, le=5)


# 一个子Agent完成后的结构化结果；status语义由dag_guard与合成节点解释。
class SubAgentResult(BaseModel):
    """一个子Agent的执行结果；只有OK/PARTIAL的证据才能进入证据池供报告引用。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    taskId: str = Field(min_length=1, max_length=50)
    agentName: Literal["erp_fact", "gsp_policy", "material_vision"]
    attemptId: int = Field(ge=1, le=5)
    # OK=完成且证据齐；PARTIAL=部分完成；DRIFT_CONFLICT=数据基准漂移，需全局熔断；
    # FAILED=失败或超预算，missing_hints说明缺什么。
    status: Literal["OK", "PARTIAL", "DRIFT_CONFLICT", "FAILED"]
    # basisHash是子Agent最后一次读取Java回执的基准哈希；erp_fact必须带回，
    # 主图用它检测并发漂移；policy/vision子Agent没有Java回执时为None。
    basisHash: str | None = Field(default=None, max_length=64)
    # 本子Agent产出的证据条目：直接复用Java事实形状，Reducer按来源合并去重。
    evidenceItems: list[BusinessFact] = Field(default_factory=list, max_length=100)
    # 知识子Agent的引用清单；chunkId与原文引文由知识工具回执提供，模型只许搬运。
    policyQuotes: list[dict[str, Any]] = Field(default_factory=list, max_length=8)
    # 视觉子Agent的候选结论；沿用材料识读的结构，字段由材料子图校验。
    visionCandidates: list[dict[str, Any]] = Field(default_factory=list, max_length=6)
    # 材料识读原始结果（read_case_materials回执）：主图dispatch要把它写回主state的
    # materialResult，发布前recheck_materials与页面材料高亮都读这份回执；
    # visionCandidates只是给模型看的候选摘要，缺少页面需要的字段，不能互相替代。
    materialResult: dict[str, Any] = Field(default_factory=dict)
    # 缺口说明：PARTIAL/FAILED时描述缺哪些字段或哪一步失败，供Supervisor定向补查。
    missingHints: list[str] = Field(default_factory=list, max_length=8)
    # 副产物聚合：主图按Reducer合并进主state，供Service账本与前端轨迹使用。
    # toolCalls/modelCalls/toolResults与单引擎state键同名同形状，retrievals来自知识检索。
    toolCalls: list[dict[str, Any]] = Field(default_factory=list, max_length=64)
    modelCalls: int = Field(default=0, ge=0)
    toolResults: dict[str, Any] = Field(default_factory=dict)
    retrievals: list[dict[str, Any]] = Field(default_factory=list, max_length=64)
    # 知识检索原始回执：主图合成后要用它逐字核对引文（validate_knowledge_report），
    # policyQuotes只是展平后的引文清单，缺少observedAt等回执级字段，不能替代回执。
    knowledgeReceipts: list[dict[str, Any]] = Field(default_factory=list, max_length=8)


# 发送给前端的编排轨迹：按波次记录每轮派发的任务和结果摘要，单Agent模式不返回该字段。
class OrchestrationTrace(BaseModel):
    """多Agent编排轨迹；只汇总轮次与任务状态，不展开完整证据内容。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    rounds: list[dict[str, Any]] = Field(default_factory=list, max_length=4)
