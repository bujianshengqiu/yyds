"""多Agent引擎的共享状态与合并规则：子Agent并行写结果时靠Reducer保证不互相覆盖。

StateGraph的节点返回"对state的更新字典"，LangGraph用Reducer把更新合并进state。
普通dict没有Reducer，同一个键直接覆盖；多Agent并行时三个子Agent同时写
agent_results，谁后写谁赢，结果会丢。所以本文件为需要并行写的键声明Reducer：
LangGraph的写法是Annotated[类型, Reducer函数]，合并时调用该函数。

合并规则（按课程设计）：
1. agent_results按taskId保留attemptId更大的结果（重试覆盖旧尝试，旧尝试丢弃）；
2. evidence_pool按(来源键, 字段路径)去重，同键保留sourceVersion更大的事实，
   保证并发读取到新旧版本时证据池里只有一份最新事实。
"""

from typing import Annotated, TypedDict

from app.schemas.case_investigation import SubAgentResult

# 来源速查：Annotated来自typing，LangGraph读取第二个参数作为该键的Reducer；
# SubAgentResult是本项目定义的子Agent结果契约，字段见schemas/case_investigation.py。


def merge_agent_results(
    current: dict[str, SubAgentResult],
    update: dict[str, SubAgentResult],
) -> dict[str, SubAgentResult]:
    """Reducer：按taskId合并子Agent结果，同一任务只保留attemptId更大的那一份。

    参数: current是state里已有的结果字典；update是本轮节点返回的新结果字典。
    返回: 合并后的新字典；LangGraph要求Reducer返回与原键相同的类型。
    """

    # 浅拷贝当前字典，避免直接改LangGraph内部state；教学上等价于"先抄一遍再改"。
    merged = dict(current)
    for task_id, result in update.items():
        existing = merged.get(task_id)
        # 没见过的任务直接记入；见过的任务只在尝试编号更大时覆盖（重试成功替换旧失败）。
        if existing is None or result.attemptId >= existing.attemptId:
            merged[task_id] = result
    return merged


def merge_evidence_pool(
    current: list[dict],
    update: list[dict],
) -> list[dict]:
    """Reducer：按(来源键, 字段路径)合并事实，重复来源只保留sourceVersion更大的一条。

    参数: current是已有证据列表；update是新到的事实列表，每项是BusinessFact.model_dump()。
    返回: 去重后的合并列表，顺序保持"先到的在前"。
    """

    # 先把已有证据按索引排好，方便同键替换时保持原位置。
    merged = list(current)
    # key_map记录每个(来源键,字段路径)在merged里的下标，找不到同键时再追加。
    key_map: dict[tuple[str, str], int] = {}
    for index, fact in enumerate(merged):
        key_map[(fact["sourceKey"], fact["fieldPath"])] = index
    for fact in update:
        key = (fact["sourceKey"], fact["fieldPath"])
        index = key_map.get(key)
        if index is None:
            # 新事实直接追加，并登记它的键。
            key_map[key] = len(merged)
            merged.append(fact)
        else:
            # 同键同版本：什么都不做（幂等，重复派发不产生重复证据）。
            # 同键新版本更大：原地替换；旧版本：丢弃。
            existing_version = merged[index]["sourceVersion"]
            if fact["sourceVersion"] >= existing_version:
                merged[index] = fact
    return merged


def initial_multi_agent_state(case_id: str, question: str, basis_hash: str | None) -> dict:
    """构造主图的初始state：只放必要的键，其余由节点在运行中补齐。

    参数: case_id是案件编号；question是用户问题；basis_hash是授权时返回的初始基准。
    返回: 一份dict，键与图节点约定一一对应。
    """

    return {
        "caseId": case_id,
        "question": question,
        "basisHash": basis_hash,
        # 任务计划与分波结果由Supervisor节点写入；普通dict覆盖语义即可（单写者）。
        "taskPlan": [],
        "waves": [],
        # 两个并行合并的键：Annotated+Reducer在GraphState中声明。
        "agentResults": {},
        "evidencePool": [],
        # 轨迹按轮次追加；由append_orchestration_round工具方法维护。
        "orchestrationRounds": [],
        # 补查轮次计数：0表示还没进入过第2轮；达到max_rounds就不再补查。
        "supplementRounds": 0,
        # 熔断标志：任一子Agent返回DRIFT_CONFLICT时置True，后续只走合成失败路径。
        "driftConflict": False,
        # 最终结果由合成节点写入；结构与单引擎的CandidateReport兼容。
        "finalReport": None,
        # 以下键与单引擎state口径对齐：Service第5-7步在两个引擎之间是共享代码，
        # validate_report读evidence/toolResults/allowedActions；
        # validate_knowledge_report读knowledgeReceipts/retrievals/knowledgeScope/knowledgeRun；
        # build_response读toolCalls/modelCalls；recheck_before_publish读basisHash；
        # material_response读materialResult。多Agent运行中由对应节点填充。
        "evidence": [],
        # 报告合成需要的两类专项证据：dispatch从子Agent结果中展平填充。
        "policyQuotes": [],
        "visionCandidates": [],
        "toolResults": {},
        "toolCalls": [],
        "modelCalls": 0,
        # query_case_facts用state["toolCount"]做查询预算并累加计数（直接下标访问）；
        # 多Agent的load_case也走这个执行器，缺键会KeyError，因此与单引擎同口径初始化。
        "toolCount": 0,
        "allowedActions": [],
        "knowledgeScope": None,
        "knowledgeRun": None,
        "knowledgeReceipts": [],
        "retrievals": [],
        "materialGrant": {},
        "materialResult": {},
        "caseType": None,
        "caseReceipt": {},
        "materialLine": None,
        "candidate": None,
        "nextNode": "load_case",
    }


# GraphState是LangGraph的状态类声明：普通键直接用类型，并行写的键用Annotated+Reducer。
# 用TypedDict而不是BaseModel，与本项目单引擎图（普通dict + StateGraph）保持一致风格。


class MultiAgentInvestigationState(TypedDict, total=False):
    """主图state类型声明；Annotated的第二个参数就是并行合并规则。"""

    caseId: str
    question: str
    basisHash: str | None
    taskPlan: list[dict]
    waves: list[list[str]]
    # 这两个键在并行节点中同时更新，必须走Reducer。
    agentResults: Annotated[dict[str, SubAgentResult], merge_agent_results]
    evidencePool: Annotated[list[dict], merge_evidence_pool]
    orchestrationRounds: list[dict]
    supplementRounds: int
    driftConflict: bool
    finalReport: dict | None
    # 以下键与单引擎state口径对齐（普通覆盖语义，单写者）：compose节点填充
    # evidence/toolResults/allowedActions/candidate；load_case填充
    # caseType/caseReceipt/knowledgeScope/knowledgeRun/materialLine；
    # 子Agent的账本回执登记进toolCalls，供Service第7步组装页面记录。
    caseType: str | None
    caseReceipt: dict
    materialLine: str | None
    evidence: list[dict]
    policyQuotes: list[dict]
    visionCandidates: list[dict]
    toolResults: dict
    toolCalls: list[dict]
    modelCalls: int
    toolCount: int
    allowedActions: list[str]
    knowledgeScope: dict | None
    knowledgeRun: dict | None
    knowledgeReceipts: list[dict]
    retrievals: list[dict]
    materialGrant: dict
    materialResult: dict
    candidate: dict | None
    nextNode: str
