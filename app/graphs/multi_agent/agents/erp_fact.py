# -*- coding: utf-8 -*-
"""ERP事实子Agent（erp_fact）：只查Java事实，不查知识、不看材料。

子Agent是普通async函数（不是StateGraph）：任务是有序流程
（读概况 -> 模型决定 -> 执行工具 -> 解析报告），拉平后一条主调用链可读。
执行完成后打包SubAgentResult交回主图。

与单引擎的关键差别：
1、单引擎里query_case_facts直接写主state的evidence/toolResults；
   子Agent里它写子Agent自己的子state，结束后主图把evidenceItems
   汇总进evidencePool（Reducer按来源去重合并）。
2、basisHash：erp_fact把最后一次Java回执的basisHash带回主图；
   与授权基准不同即DRIFT_CONFLICT，触发主图全局熔断。
红线不变：账本、快照、basisHash校验都在query_case_facts底层执行器里。
"""

from __future__ import annotations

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
from pydantic import ValidationError

from app.clients.model_client import invoke_with_fallback
from app.errors import AppError
from app.jobs.store import fingerprint
from app.mcp_gateway.registry import allowed_tool_names, call_tool, validate_call
from app.model_output import model_json_text
from app.prompts.case_investigation import TOOL_DEFINITIONS, system_prompt
from app.schemas.case_investigation import BusinessFact, CandidateReport, SubAgentResult
from app.tools.case_investigation import query_case_facts

logger = logging.getLogger("ai16.multi_agent")

# erp_fact允许的模型工具声明：只有Java事实工具（履约/退款）。
ERP_TOOL_DEFINITIONS = list(TOOL_DEFINITIONS)

# ERP事实工具白名单：快路径只允许直接调用这里的工具名。
# 与dag_guard.AGENT_TOOL_WHITELIST["erp_fact"]同源，写在这里是为了让erp_fact
# 不依赖守卫模块也能判断"计划点名的工具是否全都确定可查"。
ERP_TOOL_NAMES = {"read_handling_progress", "read_refund_progress"}


async def execute_erp_fact_task(task: dict, parent_state: dict, runtime: dict) -> SubAgentResult:
    """执行一个erp_fact任务：独立子流程，查完Java事实后打包SubAgentResult。

    参数:
        task: TaskPlanItem.model_dump()，含taskId/objective/requiredTools/attemptId。
        parent_state: 主图state；子Agent只读取，不写入（并行安全的关键）。
        runtime: 授权与运行时上下文（runId/grant/model/settings/jobStore等）。
    返回:
        SubAgentResult；模型/格式类失败转为FAILED或PARTIAL并写missingHints，不抛出。
    """
    task_id = task["taskId"]
    attempt_id = task["attemptId"]
    objective = task["objective"]
    settings = runtime["settings"]

    # 子Agent自己的state：键与单引擎兼容，但它是独立字典，不写回主图。
    sub_state = {
        "messages": [],
        "evidence": [],
        "toolResults": {},
        "toolCalls": [],
        "modelCalls": 0,
        "toolCount": 0,
        # basisHash以主图当前值为准：主图load_case读概况后会把Java回执的基准写回state，
        # 那里才是本次调查真正要防漂移的基准；runtime里的只是排队时的初值。
        "basisHash": parent_state.get("basisHash") or runtime.get("basisHash"),
        "allowedActions": [],
        "candidate": None,
        "knowledgeScope": None,
        "knowledgeRun": None,
        "knowledgeCache": {},
        "knowledgeReceipts": [],
        "retrievals": [],
        "materialGrant": {},
        "materialResult": {},
        "nextNode": "load_case",
    }

    def build_result(status: str, hints: list[str]) -> SubAgentResult:
        """统一出口：从子state提取basisHash与证据，打包SubAgentResult。

        副产物（toolCalls/toolResults/modelCalls/retrievals）一并带回主图，
        由dispatch按Reducer合并进主state，与单引擎state键口径一致。
        """
        return SubAgentResult(
            taskId=task_id,
            agentName="erp_fact",
            attemptId=attempt_id,
            status=status,
            basisHash=sub_state["basisHash"],
            # evidence里每项带程序追加的evidenceId/observedAt扩展键，
            # BusinessFact是extra=forbid的严格契约，打包前剥掉这两个程序键。
            evidenceItems=[
                BusinessFact.model_validate(
                    {
                        key: fact[key]
                        for key in (
                            "sourceKey",
                            "sourceVersion",
                            "fieldPath",
                            "value",
                            "allowedUsages",
                        )
                    }
                )
                for fact in sub_state["evidence"]
            ],
            policyQuotes=[],
            visionCandidates=[],
            missingHints=hints,
            toolCalls=list(sub_state["toolCalls"]),
            modelCalls=sub_state["modelCalls"],
            toolResults=dict(sub_state["toolResults"]),
            retrievals=list(sub_state["retrievals"]),
        )

    # 1、取得案件概况：主图load_case已经读过一次，这里直接复用那份回执。
    #    理由：query_case_facts每次调用都占java查询预算并写一条toolCalls，
    #    子Agent再读一遍会让同一案件被读两次（同一事实、双倍成本、重复记录）。
    #    只有主图没留下可用回执（例如单测直接调用子Agent）时，才自己查一次。
    parent_receipt = parent_state.get("caseReceipt") or {}
    receipt = parent_receipt if parent_receipt.get("facts") else None
    if receipt is None:
        receipt = await query_case_facts("load_case", sub_state, runtime)
    # 无论复用还是自己查，都要让这份事实进入子state的evidence：
    # build_result只取BusinessFact的五个字段打包，程序追加的evidenceId/observedAt会被剥掉，
    # 主图compose再按顺序统一重新编号，所以这里直接装原样即可，不会出现重复编号。
    sub_state["evidence"] = list(receipt["facts"])
    case_type = None
    for fact in receipt["facts"]:
        if fact["fieldPath"] == "case.requestType":
            case_type = fact["value"]
            break
    if case_type not in ("REPAIR", "RETURN_REFUND"):
        raise AppError("FACT_RECEIPT_INVALID", "案件概况缺少支持的售后类型", 502)

    # 漂移基准：以主图load_case写回的基准为准，runtime里只是排队时的初值。
    # 同步模式（单测/联调）下runtime可能没有basisHash，只用runtime判断会漏检；
    # 反过来主图基准也存在，单用runtime会让"调查期间被更新"的事实逃过检测。
    expected_basis = parent_state.get("basisHash") or runtime.get("basisHash")

    def check_drift() -> list[str] | None:
        """比对子Agent最后一次Java回执的基准与本次调查基准。

        参数: 无，读取闭包里的expected_basis与sub_state["basisHash"]。
        返回: 发生漂移时返回缺口说明列表；未漂移返回None。
        """
        if expected_basis and sub_state["basisHash"] != expected_basis:
            return ["数据基准漂移，案件数据在调查期间被更新"]
        return None

    # 2、确定性直调快路径：计划已点名要查的工具且全部在ERP白名单内时，
    #    查什么已经确定，没有"由模型决定下一步查什么"的空间，直接按序执行。
    #    这样省掉一个LLM循环（通常2轮以上），也省掉一份主图根本不用的候选报告。
    #    只有requiredTools为空（计划没指定工具）时才降级走下面的受控LLM循环。
    required_tools = list(task.get("requiredTools") or [])
    if required_tools and all(tool in ERP_TOOL_NAMES for tool in required_tools):
        # 最低取证要求是程序口径，不是模型决定：第5步check_required_queries要求
        # 任何调查都必须查过办理进度，退货退款案件还必须核对过资金结果。
        # 计划只点名了其中一部分时（例如只写了read_handling_progress），
        # 这里按键补齐，否则主图第5步会判REQUIRED_TOOL_MISSING，整轮调查白跑。
        run_tools = list(required_tools)
        minimum_tools = ["read_handling_progress"]
        if case_type == "RETURN_REFUND":
            minimum_tools.append("read_refund_progress")
        for tool_name in minimum_tools:
            if tool_name not in run_tools:
                run_tools.append(tool_name)
        for tool_name in run_tools:
            await call_tool(tool_name, {}, sub_state, runtime)
        drift_hints = check_drift()
        if drift_hints is not None:
            return build_result("DRIFT_CONFLICT", drift_hints)
        return build_result("OK", [])

    # 3、子Agent提示词：单引擎主规则+本任务目标；不加入知识/材料规则。
    base_prompt = system_prompt(False, False, case_type=case_type)
    task_prompt = (
        base_prompt
        + "\n\n【本次子Agent任务】\n"
        + "你只能使用ERP事实工具（read_handling_progress / read_refund_progress），"
        + "没有知识工具和材料工具。调查目标："
        + objective
        + "。事实齐全后只输出符合结构的候选报告JSON，不要再提出工具请求。"
    )
    sub_state["messages"] = [
        SystemMessage(content=task_prompt),
        HumanMessage(content=objective),
        HumanMessage(
            content="程序已读取的获准案件概况：" + json.dumps(receipt, ensure_ascii=False)
        ),
    ]
    # 4、bind_tools只绑定ERP工具；parallel_tool_calls=False声明不要并行提出调用。
    model = runtime["model"].bind_tools(ERP_TOOL_DEFINITIONS, parallel_tool_calls=False)
    model_limit = runtime.get("maxModelCalls", settings.agent_max_model_calls)
    while True:
        # 模型预算：子Agent共用主图预算，超了返回FAILED而不是抛出。
        if sub_state["modelCalls"] >= model_limit:
            return build_result("FAILED", ["模型轮数已达上限，未能形成候选报告"])
        sub_state["modelCalls"] += 1
        # 账本：call_key带taskId与attemptId，并行子Agent之间不会冲突。
        call_key = f"chat:erp:{task_id}:{attempt_id}:{sub_state['modelCalls']}"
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
            # 已确认响应只恢复消息对象，不重新请求百炼。
            answer = messages_from_dict(saved_answer)[0]
        else:
            # 主通道超时/429/5xx时切备用模型重试一次；未配置备用通道时错误码与文案不变。
            answer = await invoke_with_fallback(
                runtime,
                model,
                sub_state["messages"],
                node="erp_fact",
                call_key=call_key,
                timeout_message="子Agent模型响应超时",
            )
            if job_store is not None:
                await job_store.confirm_call(
                    runtime["jobRow"], call_key, messages_to_dict([answer])
                )
        if not isinstance(answer, AIMessage):
            return build_result("FAILED", ["模型答复类型异常"])
        if answer.invalid_tool_calls:
            return build_result("FAILED", ["模型工具请求解析失败"])
        sub_state["messages"].append(answer)
        # 5、模型提出工具请求时执行；否则尝试解析为候选报告。
        if answer.tool_calls:
            allowed_names = allowed_tool_names(False, False)
            for call in answer.tool_calls:
                if call["name"] not in allowed_names:
                    return build_result("FAILED", ["申请了本次未开放的查询"])
                try:
                    validate_call(call["name"], call["args"], False, False)
                except KeyError:
                    return build_result("FAILED", ["申请了未知工具"])
                except PermissionError:
                    return build_result("FAILED", ["申请了本次未开放的查询"])
                except ValueError:
                    return build_result("FAILED", ["本案查询参数必须为空对象"])
                call_id = call.get("id")
                if not call_id:
                    return build_result("FAILED", ["查询调用编号缺失"])
                # 通过网关执行Java事实查询：写的是子state，不碰主图。
                tool_receipt = await call_tool(call["name"], call["args"], sub_state, runtime)
                sub_state["messages"].append(
                    ToolMessage(
                        content=json.dumps(tool_receipt, ensure_ascii=False),
                        tool_call_id=call_id,
                        name=call["name"],
                    )
                )
            continue
        # 6、模型提交候选报告：解析失败转PARTIAL，交由主图决定补查或失败。
        try:
            content = sub_state["messages"][-1].content
            if not isinstance(content, str):
                raise ValueError("报告正文不是文本")
            candidate = CandidateReport.model_validate_json(model_json_text(content))
        except (ValidationError, ValueError):
            logger.info("erp_fact候选报告格式不合法 task=%s", task_id)
            return build_result("PARTIAL", ["报告结构不完整，需要重试"])
        # 7、漂移检测：最后一次Java回执的basisHash与本次调查基准不同即漂移。
        drift_hints = check_drift()
        if drift_hints is not None:
            return build_result("DRIFT_CONFLICT", drift_hints)
        # 8、OK结果：evidenceItems是子图事实；主图Reducer按(sourceKey,fieldPath)合并。
        return build_result("OK", [])
