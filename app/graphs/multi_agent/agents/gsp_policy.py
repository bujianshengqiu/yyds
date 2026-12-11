# -*- coding: utf-8 -*-
"""GSP知识子Agent（gsp_policy）：只做知识检索，不查Java事实、不看材料。

封装 app/knowledge/investigation_search.py 的 search_for_investigation：
模型只提出检索词（query），检索、范围过滤、融合排序都由既有实现完成。
子Agent不把检索长文本带回主图，只输出policyQuotes（逐字引文+证据编号），
避免父图context被知识原文撑爆——这是子图“内部消化长文本”的教学示例。
"""

from __future__ import annotations

import asyncio
import json
import logging

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
    messages_from_dict,
    messages_to_dict,
)
from openai import APIError
from pydantic import ValidationError

from app.errors import AppError
from app.jobs.store import fingerprint
from app.mcp_gateway.registry import call_tool, validate_call
from app.prompts.case_investigation import KNOWLEDGE_TOOL
from app.schemas.case_investigation import SubAgentResult

logger = logging.getLogger("ai16.multi_agent")

# gsp_policy允许的模型工具声明：只有知识检索工具。
POLICY_TOOL_DEFINITIONS = [KNOWLEDGE_TOOL]


async def execute_gsp_policy_task(task: dict, parent_state: dict, runtime: dict) -> SubAgentResult:
    """执行一个gsp_policy任务：检索知识库并输出逐字引文清单。

    参数:
        task: TaskPlanItem.model_dump()。
        parent_state: 主图state；子Agent只读取，不写入。
        runtime: 授权与运行时上下文。
    返回:
        SubAgentResult；引文放在policyQuotes，evidenceItems为空（知识不进业务E列表）。
    """
    task_id = task["taskId"]
    attempt_id = task["attemptId"]
    objective = task["objective"]
    settings = runtime["settings"]

    # 子state与单引擎键一致：知识检索写knowledgeReceipts/retrievals，不碰业务evidence。
    sub_state = {
        "messages": [],
        "evidence": [],
        "toolResults": {},
        "toolCalls": [],
        "modelCalls": 0,
        "toolCount": 0,
        "basisHash": runtime.get("basisHash"),
        "allowedActions": [],
        "candidate": None,
        "knowledgeScope": parent_state.get("knowledgeScope"),
        # knowledgeRun是知识检索的许可上下文：由主图load_case的prepare_knowledge_scope
        # 创建（含grant/scope），子Agent沿用主图已获准的范围，不再重复申请。
        "knowledgeRun": parent_state.get("knowledgeRun"),
        "knowledgeCache": {},
        "knowledgeReceipts": [],
        "retrievals": [],
        "materialGrant": {},
        "materialResult": {},
        "nextNode": "load_case",
    }

    def build_result(status: str, hints: list[str]) -> SubAgentResult:
        """统一出口：把知识引文打包进policyQuotes；业务证据与视觉候选为空。

        知识回执结构（read_originals返回）：facts[].value是原文整句，
        facts[].reference含title/version/lineNo/chunkId，evidenceId是UUID证据编号。
        副产物（toolCalls/modelCalls/retrievals）一并带回主图，供账本与轨迹使用。
        """
        quotes: list[dict] = []
        for receipt in sub_state["knowledgeReceipts"]:
            for fact in receipt.get("facts", []):
                reference = fact.get("reference", {})
                quotes.append(
                    {
                        "evidenceId": fact.get("evidenceId"),
                        "quote": fact.get("value"),
                        "title": reference.get("title"),
                        "version": reference.get("version"),
                        "lineNo": reference.get("lineNo"),
                        "chunkId": reference.get("chunkId"),
                    }
                )
        return SubAgentResult(
            taskId=task_id,
            agentName="gsp_policy",
            attemptId=attempt_id,
            status=status,
            basisHash=None,
            evidenceItems=[],
            policyQuotes=quotes,
            visionCandidates=[],
            missingHints=hints,
            toolCalls=list(sub_state["toolCalls"]),
            modelCalls=sub_state["modelCalls"],
            toolResults=dict(sub_state["toolResults"]),
            retrievals=list(sub_state["retrievals"]),
            knowledgeReceipts=list(sub_state["knowledgeReceipts"]),
        )

    # 1、知识子Agent不查案件概况（那是erp_fact的事），直接进入检索循环。
    # 提示词明确职责边界：只检索、只引用原文，不做业务结论。
    task_prompt = (
        "你是医药B2B电商平台售后系统的GSP知识检索助手。本轮调查目标："
        + objective
        + "\n你只能使用search_knowledge工具检索公司已发布指引，不能查询业务事实，"
        + "不能查看案件材料，不能输出业务结论。\n"
        + "【引用规则】\n"
        + "只引用工具返回的原文，逐字复制完整句子，不截掉否定、前提、例外或标点。\n"
        + "引文编号（UUID）由工具分配，不能编造。\n"
        + "检索不到相关规则时，直接给出检索不到的结论，不编造条款。\n"
        + "【结束方式】\n"
        + "收集齐足够的原文后，输出一段简短中文总结（200字以内），说明检索到哪些规则、"
        + "还缺什么；不要再提出工具请求。"
    )
    sub_state["messages"] = [
        SystemMessage(content=task_prompt),
        HumanMessage(content=objective),
    ]
    # 2、bind_tools只绑定知识检索工具。
    model = runtime["model"].bind_tools(POLICY_TOOL_DEFINITIONS, parallel_tool_calls=False)
    model_limit = runtime.get("maxModelCalls", settings.agent_max_model_calls)
    while True:
        if sub_state["modelCalls"] >= model_limit:
            return build_result("PARTIAL", ["模型轮数已达上限，检索未完成"])
        sub_state["modelCalls"] += 1
        call_key = f"chat:gsp:{task_id}:{attempt_id}:{sub_state['modelCalls']}"
        saved_answer = None
        job_store = runtime.get("jobStore")
        if job_store is not None:
            saved_answer = await job_store.before_call(
                runtime["jobRow"],
                call_key,
                "CHAT",
                fingerprint(messages_to_dict(sub_state["messages"])),
            )
        if saved_answer is not None:
            answer = messages_from_dict(saved_answer)[0]
        else:
            try:
                async with asyncio.timeout(runtime["modelTimeout"]):
                    answer = await model.ainvoke(sub_state["messages"])
            except TimeoutError as error:
                raise AppError("MODEL_TIMEOUT", "子Agent模型响应超时", 504) from error
            except APIError as error:
                raise AppError(
                    "MODEL_UNAVAILABLE", "百炼模型暂时不可用，请核对配置或稍后重试", 503
                ) from error
            if job_store is not None:
                await job_store.confirm_call(runtime["jobRow"], call_key, messages_to_dict([answer]))
        if not isinstance(answer, AIMessage):
            return build_result("FAILED", ["模型答复类型异常"])
        if answer.invalid_tool_calls:
            return build_result("FAILED", ["模型工具请求解析失败"])
        sub_state["messages"].append(answer)
        # 3、无工具请求说明模型认为检索完成，进入收尾。
        if not answer.tool_calls:
            if not sub_state["knowledgeReceipts"]:
                return build_result("FAILED", ["未完成任何知识检索"])
            return build_result("OK", [])
        # 4、执行检索：只允许search_knowledge；参数契约由网关校验。
        for call in answer.tool_calls:
            if call["name"] != "search_knowledge":
                return build_result("FAILED", ["知识子Agent只允许search_knowledge工具"])
            try:
                validate_call(call["name"], call["args"], True, False)
            except (KeyError, PermissionError, ValueError):
                return build_result("FAILED", ["检索参数不符合契约"])
            receipt = await call_tool(call["name"], call["args"], sub_state, runtime)
            sub_state["knowledgeReceipts"].append(receipt)
            if "retrievals" in receipt:
                sub_state["retrievals"].extend(receipt["retrievals"])
            sub_state["messages"].append(
                ToolMessage(
                    content=json.dumps(receipt, ensure_ascii=False),
                    tool_call_id=call.get("id") or "",
                    name=call["name"],
                )
            )
