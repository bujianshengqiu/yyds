"""明确保存LangGraph节点边界；检查点是已完成的程序进度，不是重新调用模型的理由。"""

from langchain_core.messages import messages_from_dict, messages_to_dict

from app.schemas.case_investigation import CandidateReport, SubAgentResult


def encode_state(state):
    """参数: 图内存状态。返回: 可加密存入PostgreSQL的JSON，不序列化连接、Token或模型对象。"""
    saved = dict(state)
    saved["messages"] = messages_to_dict(state["messages"])
    saved["candidate"] = state["candidate"].model_dump() if state["candidate"] else None
    return saved


def decode_state(saved):
    """参数: 已通过任务归属与解密校验的检查点。返回: 恢复框架消息与结构化候选的图状态。"""
    state = dict(saved)
    state["messages"] = messages_from_dict(saved["messages"])
    state["candidate"] = (
        CandidateReport.model_validate(saved["candidate"]) if saved["candidate"] else None
    )
    return state


async def save_progress(state, runtime, next_node):
    """参数: 完成本节点的状态、本轮资源、下一节点。返回: 无；同步模式只更新内存。"""
    state["nextNode"] = next_node
    if runtime.get("jobStore") is not None:
        # 状态与下一节点一并提交；提交失败不能宣称已经完成这个节点。
        await runtime["jobStore"].checkpoint(runtime["jobRow"], encode_state(state))


def encode_multi_agent_state(state):
    """把多Agent主图的state转成可存JSON；结构与单引擎encode_state分开，互不影响。

    参数: state是多Agent主图的图内存状态，含SubAgentResult对象与候选报告对象。
    返回: 普通字典副本；Pydantic对象转dict，连接、Token和模型对象不进入检查点。
    """
    saved = dict(state)
    # agentResults的值是SubAgentResult对象：逐个model_dump后才能存入JSON字段。
    saved["agentResults"] = {
        task_id: result.model_dump() for task_id, result in state.get("agentResults", {}).items()
    }
    # candidate是CandidateReport对象：与单引擎同款处理，空值保留None。
    saved["candidate"] = state["candidate"].model_dump() if state.get("candidate") else None
    return saved


def decode_multi_agent_state(saved):
    """参数: 已通过任务归属与解密校验的多Agent检查点。返回: 恢复Pydantic对象的图状态。"""
    state = dict(saved)
    # 子Agent结果恢复成SubAgentResult对象：dispatch/compose按对象属性读取字段。
    state["agentResults"] = {
        task_id: SubAgentResult.model_validate(result)
        for task_id, result in saved.get("agentResults", {}).items()
    }
    state["candidate"] = (
        CandidateReport.model_validate(saved["candidate"]) if saved.get("candidate") else None
    )
    return state


async def save_progress_multi(state, runtime, next_node):
    """多Agent主图的节点边界保存：先登记下一节点，再提交检查点。

    参数: 完成本节点的多Agent主图状态、本轮资源、下一节点名。
    返回: 无；jobStore为空（同步模式）时只更新内存中的nextNode。
    """
    state["nextNode"] = next_node
    if runtime.get("jobStore") is not None:
        # 提交失败不能宣称已经完成这个节点；与save_progress同一约定。
        await runtime["jobStore"].checkpoint(
            runtime["jobRow"], encode_multi_agent_state(state)
        )


async def check_execution(runtime):
    """参数: 本轮资源。返回: 无；后台模式每个节点开始前检查租约、代次和授权到期。"""
    store = runtime.get("jobStore")
    if store is None:
        return
    import psycopg
    from psycopg.rows import dict_row

    async with await psycopg.AsyncConnection.connect(store.dsn, row_factory=dict_row) as db:
        await store.guard(db, runtime["jobRow"])
