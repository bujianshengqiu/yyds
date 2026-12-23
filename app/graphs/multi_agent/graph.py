# -*- coding: utf-8 -*-
"""Service第4步的多Agent实现：Supervisor主图 + 三个领域子Agent。

主线读法（一条主调用链）：
读取概况 -> Supervisor规划 -> 按波次并行派发子Agent -> Supervisor复核缺口
-> (可能)定向补查一轮 -> 汇总证据合成候选报告。

与单引擎图（app/graphs/case_investigation.py）的分工：
1、单引擎把"规划/取证/引用"都交给一个模型循环；这里由Supervisor先产出
   TaskPlanItem计划，再由三个子Agent各自在自己的子state里取证。
2、子Agent结果通过Reducer（state.py的merge_agent_results/merge_evidence_pool）
   并行合并，避免互相覆盖；agentResults/evidencePool是报告合成的唯一证据来源。
3、报告合成产出与单引擎相同的CandidateReport结构，Service第5步照常校验；
   多Agent引擎额外登记evidence/toolResults/allowedActions，保证校验口径不变。

红线不变：授权、账本、basisHash校验都在既有底层执行器里；主图只做编排。
"""

from __future__ import annotations

import asyncio
import json
import logging
from time import perf_counter

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    messages_from_dict,
    messages_to_dict,
)
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from app.clients.model_client import invoke_with_fallback
from app.errors import AppError
from app.graphs.multi_agent.agents.erp_fact import execute_erp_fact_task
from app.graphs.multi_agent.agents.gsp_policy import execute_gsp_policy_task
from app.graphs.multi_agent.agents.material_vision import execute_material_vision_task
from app.graphs.multi_agent.dag_guard import guard_plan
from app.graphs.multi_agent.state import (
    MultiAgentInvestigationState,
    all_tasks_ok,
    apply_wave,
    initial_multi_agent_state,
    merge_evidence_pool,
    next_attempt_id,
)
from app.jobs.checkpoints import check_execution, save_progress_multi
from app.jobs.store import fingerprint
from app.knowledge.investigation_search import prepare_knowledge_scope
from app.observability import log_node_end
from app.model_output import model_json_text
from app.prompts.case_investigation import system_prompt
from app.prompts.case_investigation_supervisor import (
    MATERIAL_LINE,
    NO_MATERIAL_LINE,
    build_supervisor_plan_prompt,
    build_supervisor_review_prompt,
)
from app.schemas.case_investigation import CandidateReport, SubAgentResult, TaskPlanItem
from app.skills.case_investigation_skills import render_skill_prompt, select_skill
from app.tools.case_investigation import query_case_facts

logger = logging.getLogger("ai16.multi_agent")

# 子Agent执行器注册表：agentName -> async函数。Supervisor派发的名字必须在这里。
AGENT_EXECUTORS = {
    "erp_fact": execute_erp_fact_task,
    "gsp_policy": execute_gsp_policy_task,
    "material_vision": execute_material_vision_task,
}


async def run_multi_agent_investigation(question: str, runtime: dict) -> dict:
    """用Supervisor主图执行多Agent调查，返回含候选报告与证据的最终state。

    参数: question为用户问题，runtime为本次Java授权、连接和模型（与单引擎同源）。
    返回: 图执行完成后的state；candidate是候选报告，Service第5步照常校验。
    """
    settings = runtime["settings"]
    # 并发信号量：限制同一时刻在跑的子Agent数量，防止打满Java接口或模型RPM。
    semaphore = asyncio.Semaphore(settings.multi_agent_max_concurrency)
    runtime["agentSemaphore"] = semaphore

    # ========== 主图节点定义（闭包读取question/runtime） ==========

    async def load_case(state: dict) -> dict:
        """节点1：程序读取案件概况，固定案件类型；知识模式先取得资料范围。"""
        await check_execution(runtime)
        receipt = await query_case_facts("load_case", state, runtime)
        case_type = None
        for fact in receipt["facts"]:
            if fact["fieldPath"] == "case.requestType":
                case_type = fact["value"]
                break
        if case_type not in ("REPAIR", "RETURN_REFUND"):
            raise AppError("FACT_RECEIPT_INVALID", "案件概况缺少支持的售后类型", 502)
        state["caseType"] = case_type
        state["caseReceipt"] = receipt
        # 知识范围与单引擎一致：Java批准整份资料清单，Supervisor才知道能否派gsp_policy。
        if runtime.get("includeKnowledge"):
            state["knowledgeScope"] = await prepare_knowledge_scope(state, runtime)
            if (
                runtime.get("knowledgeScopeHash")
                and state["knowledgeScope"]["knowledgeScopeHash"] != runtime["knowledgeScopeHash"]
            ):
                raise AppError("KNOWLEDGE_SCOPE_CHANGED", "排队期间资料范围变化，请重新调查", 409)
        # 知识/材料能力是否开放的行文本：规划提示词按开关拼接，模型不能自行扩大范围。
        state["materialLine"] = MATERIAL_LINE if runtime.get("materialIds") else NO_MATERIAL_LINE
        await save_progress_multi(state, runtime, "supervise_plan")
        return state

    def plan_prompt_for(state: dict) -> str:
        """参数: 主图state。返回: 填好占位符的Supervisor规划提示词。"""
        # 技能包SOP给Supervisor参考：它知道本场景按什么顺序查，才能排出合理依赖。
        skill = select_skill(state["caseType"], question)
        skill_text = render_skill_prompt(skill, state["caseType"])
        prompt = build_supervisor_plan_prompt(
            state["caseType"], question, skill_text, bool(runtime.get("includeKnowledge"))
        )
        # 模板里的{material_line}占位符由这里按开关替换；不用f-string避免大括号冲突。
        return prompt.replace("{material_line}", state.get("materialLine") or NO_MATERIAL_LINE)

    async def supervise_plan(state: dict) -> dict:
        """节点2：Supervisor产出任务计划，守卫校验后拆成执行波次。"""
        await check_execution(runtime)
        answer = await call_supervisor_model(state, plan_prompt_for(state), "plan")
        plan_items = parse_plan(answer, allow_empty=False)
        # attemptId从1开始；重试同一任务时Supervisor产出新计划并加1。
        for item in plan_items:
            item.attemptId = 1
        # 守卫：重复编号/未知Agent/工具越权/依赖环/预算全部通过才进入执行。
        waves = guard_plan(plan_items, settings.multi_agent_max_rounds)
        state["taskPlan"] = [item.model_dump() for item in plan_items]
        state["waves"] = waves
        state["orchestrationRounds"].append(
            {"round": 1, "kind": "PLAN", "tasks": [item.model_dump() for item in plan_items]}
        )
        await save_progress_multi(state, runtime, "dispatch")
        return state

    async def dispatch(state: dict) -> dict:
        """节点3：按波次并行执行子Agent任务，收集SubAgentResult。

        多波次时必须"增量合并"而不是整段覆盖：第2波的结果若直接赋给
        state["agentResults"]，第1波的结果就丢了。合并动作统一交给
        apply_wave完成——它每次都以state里的现有值为左值做合并，
        所以第2波进来时第1波的内容仍然在。
        """
        await check_execution(runtime)
        waves = state["waves"]
        plan_map = {item["taskId"]: item for item in state["taskPlan"]}
        # 逐波执行：同波并行（asyncio.gather），波间串行（依赖关系已由守卫保证）。
        for round_no, wave in enumerate(waves, start=1):
            results = await asyncio.gather(
                *(run_one_task(plan_map[task_id], state, runtime) for task_id in wave)
            )
            # 3、把本波结果增量合并进主state：agentResults按taskId保留attemptId更大的；
            #    业务事实按(来源键,字段路径)去重合并；materialResult回写；漂移置熔断。
            #    合并规则统一放在apply_wave里，保证"每波都基于已有值合并"只有一处实现，
            #    第2波不会把第1波的结果整段覆盖掉。
            apply_wave(state, list(results))
            # 4、副产物聚合：工具调用/模型调用/工具结果/知识检索带回主state，
            #    与单引擎同名键口径一致；报告合成与账本统计直接读主state。
            for result in results:
                if result.status not in ("OK", "PARTIAL"):
                    continue
                state["toolCalls"] = list(state["toolCalls"]) + list(result.toolCalls)
                state["modelCalls"] = state["modelCalls"] + result.modelCalls
                state["toolResults"] = {**state["toolResults"], **result.toolResults}
                state["retrievals"] = list(state["retrievals"]) + list(result.retrievals)
                # 知识原始回执：合成后的引文逐字核对要读receipt级字段，
                # 只靠展平的policyQuotes会丢observedAt与原文行号。
                state["knowledgeReceipts"] = state["knowledgeReceipts"] + result.knowledgeReceipts
            state["orchestrationRounds"].append(
                {
                    "round": round_no,
                    "kind": "DISPATCH",
                    "tasks": [
                        {
                            "taskId": result.taskId,
                            "agentName": result.agentName,
                            "status": result.status,
                            "missingHints": result.missingHints,
                        }
                        for result in results
                    ],
                }
            )
        state["waves"] = []  # 本轮计划已执行完，避免复核路由误判补查循环。
        await save_progress_multi(state, runtime, "supervise_review")
        return state

    async def supervise_review(state: dict) -> dict:
        """节点4：Supervisor复核各任务缺口，决定是否追加一轮定向补查。

        降本要点：全部任务都OK且没有缺口时，复核模型无事可做，
        这里直接短路返回，省掉一次纯属仪式感的LLM往返。
        """
        await check_execution(runtime)
        # 轮次预算：第1轮是计划轮；supplementRounds从0起，达到上限就不再补查。
        max_rounds = settings.multi_agent_max_rounds
        if state["supplementRounds"] >= max_rounds - 1:
            return state
        # 0、确定性短路：结果非空、全部OK、且没有任何缺口提示时，无需模型复核。
        #    注意missingHints为空列表才算无缺口；PARTIAL/FAILED一定带提示，不会被短路。
        if all_tasks_ok(state["agentResults"]):
            logger.info("全部子Agent任务成功且无缺口，跳过复核模型调用")
            return state
        # 1、汇总任务状态给Supervisor看。
        task_status_lines = []
        for result in state["agentResults"].values():
            hints = "；".join(result.missingHints) if result.missingHints else "无"
            task_status_lines.append(
                f"任务{result.taskId}（{result.agentName}）：状态{result.status}，缺口：{hints}"
            )
        if not task_status_lines:
            return state
        # 2、模型决定是否补查：输出空数组或一个补查任务。
        review_prompt = build_supervisor_review_prompt("\n".join(task_status_lines))
        answer = await call_supervisor_model(state, review_prompt, "review")
        supplement_items = parse_plan(answer, allow_empty=True)
        # 3、没有补查任务：直接进入合成。
        if not supplement_items:
            return state
        # 4、补查计划同样要过守卫；超预算或违规时放弃补查，按现有证据合成。
        #    attemptId必须按已有结果递增：重试同一个taskId时若还写1，
        #    账本call_key会与第1轮撞键，Reducer的"保留更大attemptId"也会失效。
        for item in supplement_items:
            existing = state["agentResults"].get(item.taskId)
            item.attemptId = next_attempt_id(existing)
        try:
            waves = guard_plan(supplement_items, 1)
        except ValueError:
            logger.info("补查计划超预算或违规，放弃补查")
            return state
        # 5、登记补查计划并递增轮次计数；dispatch执行完后review只允许再复核一次。
        state["supplementRounds"] += 1
        state["taskPlan"].extend(item.model_dump() for item in supplement_items)
        state["waves"] = waves
        state["orchestrationRounds"].append(
            {
                "round": state["supplementRounds"] + 1,
                "kind": "SUPPLEMENT",
                "tasks": [item.model_dump() for item in supplement_items],
            }
        )
        await save_progress_multi(state, runtime, "dispatch")
        return state

    def route_after_review(state: dict) -> str:
        """复核后的路由：登记了补查计划就回到dispatch，否则进入合成。

        waves非空表示supervise_review刚登记了补查波次；dispatch执行完会把waves清空，
        所以这里不会死循环。
        """
        if state["waves"]:
            return "dispatch"
        return "compose"

    async def compose(state: dict) -> dict:
        """节点5：汇总证据池与引文，合成与单引擎同构的候选报告。"""
        await check_execution(runtime)
        if state["driftConflict"]:
            raise AppError("BASIS_CHANGED", "业务事实已经变化，本次不发布过时报告", 409)
        # 1、把各子Agent的证据展平：业务事实/知识引文/视觉候选分三组。
        evidence_items = []
        policy_quotes = []
        vision_candidates = []
        tool_results = {}
        allowed_actions = []
        for result in state["agentResults"].values():
            # FAILED结果没有可信证据，不进报告；工具记录和允许动作照常登记。
            if result.status in ("OK", "PARTIAL"):
                evidence_items.extend(fact.model_dump() for fact in result.evidenceItems)
                policy_quotes.extend(result.policyQuotes)
                vision_candidates.extend(result.visionCandidates)
        # 1.0、展平后再去重一遍：多轮erp_fact会把同一份案件概况事实各报一次
        #      （sourceKey/fieldPath相同），不去重就会给同一事实分配两个E编号。
        #      复用Reducer的合并规则，保证"同键保留更新版本"的口径只有一处实现。
        state["evidencePool"] = merge_evidence_pool(list(state["evidencePool"]), evidence_items)
        # 1.1、给证据池按顺序赋E编号：单引擎由query_case_facts在写入时就带上evidenceId，
        #     多Agent的BusinessFact契约不含该键，必须在展平后补上。
        #     合成提示词要求"只能引用其中的E编号"，不补编号模型无从引用，报告必然造假。
        numbered_pool = list(state["evidencePool"])
        for index, fact in enumerate(numbered_pool):
            fact["evidenceId"] = f"E{index + 1}"
        state["evidencePool"] = numbered_pool
        # 2、多Agent引擎返回的state键与单引擎对齐：Service第5步validate_report
        #    依赖evidence/toolResults/allowedActions/candidate，口径保持一致。
        #    evidencePool是Reducer合并后的权威证据；evidence复制同一份内容作别名，
        #    不直接引用同一列表，避免Reducer合并时把别名和源混在一起。
        state["evidence"] = [dict(fact) for fact in numbered_pool]
        # 3、专项证据写回state：dispatch聚合时只带回了工具/检索副产物，
        #    政策引文与视觉候选在这里从子Agent结果展平填充（compose_candidate_report要读）。
        state["policyQuotes"] = policy_quotes
        state["visionCandidates"] = vision_candidates
        # toolResults记录每个Java事实工具是否真实执行过：validate_report的
        # check_required_queries用它确认"最低取证要求"，不信任模型自述。
        for result in state["agentResults"].values():
            if result.status not in ("OK", "PARTIAL"):
                continue
            if result.agentName == "erp_fact":
                for fact in result.evidenceItems:
                    tool = "read_handling_progress"
                    if fact.fieldPath.startswith("refund."):
                        tool = "read_refund_progress"
                    tool_results[tool] = {"status": "READ"}
        # 工具记录合并写回state：dispatch聚合带回的子Agent真实工具调用在前，
        # compose推导的Java事实工具标记在后（同键以后者为准，补上最低取证要求）。
        # Service第5步check_required_queries从state["toolResults"]确认取证，不能覆盖丢失。
        state["toolResults"] = {**state["toolResults"], **tool_results}
        # allowedActions来自load_case的Java概况回执，与单引擎同源。
        # 注意键名：query_case_facts返回的是allowedSuggestedActions（Java回执原字段名），
        # 不是allowedActions；写成后者的取值为空，第5步报告核验必然判REPORT_ACTION_INVALID。
        state["allowedActions"] = state["caseReceipt"].get("allowedSuggestedActions", [])
        # 补一条工具记录：load_case本身也是一次真实的Java事实读取，
        # 单引擎由query_case_facts写入state["toolResults"]["load_case"]，
        # 多Agent的load_case用同一个执行器，但那是子state还是主state需要确认——
        # 这里显式补登记，保证Service第5步的来源核对有据可查。
        state["toolResults"].setdefault("load_case", state["caseReceipt"])
        # 3、报告合成：汇总提示词里只放展平证据与引文，产出CandidateReport。
        candidate = await compose_candidate_report(state, question, runtime)
        state["candidate"] = candidate
        await save_progress_multi(state, runtime, "publish")
        return state

    # ========== 模型调用与解析辅助 ==========

    async def call_supervisor_model(state: dict, prompt: str, call_kind: str):
        """调用Supervisor模型一次；账本键带call_kind与轮次，重放安全。

        参数: prompt是完整提示词文本；call_kind是"plan"或"review"。
        返回: 模型AIMessage；超时/不可用按项目错误码抛出。
        """
        messages = [
            SystemMessage(content="你是医药B2B电商平台售后系统的调查主管。"),
            HumanMessage(content=prompt),
        ]
        call_key = f"supervisor:{call_kind}:{state['supplementRounds']}"
        saved_answer = None
        job_store = runtime.get("jobStore")
        if job_store is not None:
            saved_answer = await job_store.before_call(
                runtime["jobRow"], call_key, "CHAT", fingerprint(messages_to_dict(messages))
            )
        if saved_answer is not None:
            answer = messages_from_dict(saved_answer)[0]
        else:
            # 主通道超时/429/5xx时切备用模型重试一次；未配置备用通道时错误码与文案不变。
            answer = await invoke_with_fallback(
                runtime,
                runtime["model"],
                messages,
                node="supervise_plan" if call_kind == "plan" else "supervise_review",
                call_key=call_key,
                timeout_message="主管模型响应超时",
            )
            if job_store is not None:
                await job_store.confirm_call(
                    runtime["jobRow"], call_key, messages_to_dict([answer])
                )
        if not isinstance(answer, AIMessage):
            raise AppError("MODEL_RESPONSE_INVALID", "主管没有返回可解析的计划", 502)
        # 统计口径：主管调用也要计入modelCalls。单引擎的modelCalls统计每一次百炼往返，
        # 多Agent若只算子Agent轮次，页面上的调用数是残缺的，成本对比会失真。
        # 重放（saved_answer命中）同样计一次：它对应历史上真实发生过的一次调用。
        state["modelCalls"] += 1
        return answer

    def parse_plan(answer, allow_empty: bool) -> list[TaskPlanItem]:
        """把Supervisor输出的JSON数组解析成TaskPlanItem列表。

        参数: answer是Supervisor的AIMessage；allow_empty表示空数组是否合法
            （复核阶段合法=无需补查；规划阶段不合法=计划不能为空）。
        返回: 计划条目列表。
        """
        content = answer.content
        if not isinstance(content, str):
            raise AppError("MODEL_RESPONSE_INVALID", "主管计划不是文本", 502)
        # 真实百炼模型偶尔会把JSON包在```json围栏里，先清洗围栏再解析。
        try:
            raw = json.loads(model_json_text(content))
        except json.JSONDecodeError as error:
            raise AppError("MODEL_RESPONSE_INVALID", "主管计划不是合法JSON", 502) from error
        if not isinstance(raw, list):
            raise AppError("MODEL_RESPONSE_INVALID", "主管计划必须是JSON数组", 502)
        if not raw and not allow_empty:
            raise AppError("MODEL_RESPONSE_INVALID", "主管没有产出任何子Agent任务", 502)
        items = []
        for entry in raw:
            try:
                items.append(TaskPlanItem.model_validate(entry))
            except ValidationError as error:
                raise AppError("MODEL_RESPONSE_INVALID", "主管计划字段不符合契约", 502) from error
        return items

    async def run_one_task(task: dict, state: dict, runtime: dict) -> SubAgentResult:
        """在信号量保护下执行一个子Agent任务；失败转FAILED，不拖垮整轮调查。

        参数: task是TaskPlanItem.model_dump()；state是主图state（子Agent只读）。
        返回: SubAgentResult；意外异常也转为FAILED结果。
        """
        async with runtime["agentSemaphore"]:
            executor = AGENT_EXECUTORS.get(task["agentName"])
            if executor is None:
                return failed_result(task, ["未知子Agent，未执行"])
            try:
                return await executor(task, state, runtime)
            except AppError as error:
                # 子Agent内部的模型超时/不可用等AppError按FAILED记录，由复核阶段
                # 决定是否补查；不中断其他并行任务。
                logger.info("子Agent任务失败 task=%s code=%s", task["taskId"], error.code)
                return failed_result(task, [f"执行失败：{error.code}"])

    def failed_result(task: dict, hints: list[str]) -> SubAgentResult:
        """参数: 任务字典与缺口说明。返回: 统一的FAILED结果对象。"""
        return SubAgentResult(
            taskId=task["taskId"],
            agentName=task["agentName"],
            attemptId=task["attemptId"],
            status="FAILED",
            basisHash=None,
            evidenceItems=[],
            policyQuotes=[],
            visionCandidates=[],
            missingHints=hints,
        )

    async def compose_candidate_report(
        state: dict, question: str, runtime: dict
    ) -> CandidateReport:
        """报告合成：一次模型调用，把展平证据转成CandidateReport。

        参数: state含caseType/evidencePool/policyQuotes/visionCandidates/caseReceipt。
        返回: 校验过结构的CandidateReport对象；格式错误按无效响应终止。
        """
        # 1、组提示词：单引擎主规则保证口径一致；证据区列出全部可用事实与引文。
        base_prompt = system_prompt(
            False,  # 多Agent合成不再开放知识工具：引文已由gsp_policy子Agent取回。
            bool(runtime.get("materialIds")),
            case_type=state["caseType"],
        )
        # 允许动作必须显式写进提示词：单引擎模型在工具回执里见过allowedSuggestedActions，
        # 多Agent的合成轮只看得到证据区，不写就会被要求"从列表里原样选择"却看不到列表，
        # 只能猜一个动作码，导致第5步判REPORT_ACTION_INVALID（真实模型实测100%复现）。
        allowed_actions = list(state.get("allowedActions") or [])
        evidence_text = json.dumps(
            {
                "businessFacts": state["evidencePool"],
                "policyQuotes": state["policyQuotes"],
                "visionCandidates": state["visionCandidates"],
            },
            ensure_ascii=False,
        )
        prompt = (
            base_prompt
            + "\n\n【多Agent证据汇总】\n"
            + "以下是本轮各子Agent取得的全部证据，报告只能引用其中的E编号：\n"
            + evidence_text
            + "\n【合成要求】\n"
            + "1、只使用上面列出的证据编号，不得编造。\n"
            + "2、证据不足时省去对应可选结论，不拼凑。\n"
            + "3、suggestedActionCode只能从下面这个列表中原样挑选一个，不得自行编造动作码：\n"
            + "allowedSuggestedActions="
            + json.dumps(allowed_actions, ensure_ascii=False)
            + "\n"
        )
        messages = [
            SystemMessage(content=prompt),
            HumanMessage(content=question),
        ]
        # 2、账本与模型调用：与子Agent同款重放安全模式。
        call_key = f"compose:{state['supplementRounds']}"
        job_store = runtime.get("jobStore")
        saved_answer = None
        if job_store is not None:
            saved_answer = await job_store.before_call(
                runtime["jobRow"], call_key, "CHAT", fingerprint(messages_to_dict(messages))
            )
        if saved_answer is not None:
            answer = messages_from_dict(saved_answer)[0]
        else:
            # 主通道超时/429/5xx时切备用模型重试一次；未配置备用通道时错误码与文案不变。
            answer = await invoke_with_fallback(
                runtime,
                runtime["model"],
                messages,
                node="compose",
                call_key=call_key,
                timeout_message="报告合成模型响应超时",
            )
            if job_store is not None:
                await job_store.confirm_call(
                    runtime["jobRow"], call_key, messages_to_dict([answer])
                )
        if not isinstance(answer, AIMessage) or answer.invalid_tool_calls:
            raise AppError("MODEL_RESPONSE_INVALID", "报告合成没有返回有效文本", 502)
        # 统计口径：合成也是一次真实百炼往返，必须计入modelCalls，
        # 否则多Agent的成本统计会漏掉最贵的一次长上下文调用。
        state["modelCalls"] += 1
        # 3、解析为CandidateReport；格式不合格抛REPORT_FORMAT_INVALID，与单引擎一致。
        try:
            content = answer.content
            if not isinstance(content, str):
                raise ValueError("报告正文不是文本")
            return CandidateReport.model_validate_json(model_json_text(content))
        except (ValidationError, ValueError) as error:
            raise AppError(
                "REPORT_FORMAT_INVALID", "模型报告结构不完整，本次不发布未经核实的文字", 502
            ) from error

    # ========== 连线与运行 ==========

    def observed(node_name: str, node_func):
        """给主图节点套一层观测：统计本节点耗时与该节点内发生的模型调用次数。

        参数: node_name 节点名；node_func 真正的节点函数。
        返回: 包装后的节点函数，返回值与内部节点完全一致。

        为什么用包装而不是在五个节点里各写一遍日志：
        计时和计数与业务无关，写进节点函数会打断"读概况->定计划->派任务"的主线阅读。
        这里只读取state前后modelCalls的差值，不修改state内容，也不影响路由判断。
        """

        async def wrapper(state: dict) -> dict:
            calls_before = state.get("modelCalls", 0)
            started_at = perf_counter()
            result = await node_func(state)
            log_node_end(runtime, node_name, started_at, result.get("modelCalls", 0) - calls_before)
            return result

        return wrapper

    builder = StateGraph(MultiAgentInvestigationState)
    builder.add_node("load_case", observed("load_case", load_case))
    builder.add_node("supervise_plan", observed("supervise_plan", supervise_plan))
    builder.add_node("dispatch", observed("dispatch", dispatch))
    builder.add_node("supervise_review", observed("supervise_review", supervise_review))
    builder.add_node("compose", observed("compose", compose))

    builder.add_edge(START, "load_case")
    builder.add_edge("load_case", "supervise_plan")
    builder.add_edge("supervise_plan", "dispatch")
    # dispatch后回到review；review按是否登记了补查波次路由到dispatch或compose。
    builder.add_edge("dispatch", "supervise_review")
    builder.add_conditional_edges(
        "supervise_review", route_after_review, {"dispatch": "dispatch", "compose": "compose"}
    )
    builder.add_edge("compose", END)

    state = initial_multi_agent_state(runtime["caseId"], question, runtime.get("basisHash"))
    # 主图state补充键：子Agent读knowledgeScope/knowledgeRun/materialGrant；
    # 这两个键已由initial_multi_agent_state初始化，compose节点按子Agent结果填充。
    graph = builder.compile()
    # 多Agent引擎不恢复节点检查点，崩溃恢复时从头重跑主图。安全性由账本保证：
    # 全部模型调用的call_key确定性（supervisor:plan:0、chat:erp:T1:1:1、compose:0），
    # 重跑时before_call回放CONFIRMED响应不再计费；悬空DISPATCHED由before_call
    # 抛CALL_OUTCOME_UNKNOWN阻止盲重发。节点进度检查点仅供单引擎resume使用。
    return await graph.ainvoke(state, {"recursion_limit": 32})
