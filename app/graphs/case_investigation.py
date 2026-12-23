"""Service第4步：用四个节点完成一次真实调查。

先看execute_investigation里的四个节点，再看函数末尾的连线：
读取概况 -> 模型决定 -> 执行查询 -> 回到模型；不再查询时交回候选报告。
模型可以选择工具，但不能自行更换案件、执行付款或越过报告校验。

对象来源：runtime由services/case_investigation.py的authorize_case创建，
包含连接、配置及本案授权；state由本函数末尾的initial_state开始，交给四个节点更新。
LangChain提供消息类型和模型调用，LangGraph提供节点连线；节点函数及字典键是本项目定义。
"""

import json
import logging
from time import perf_counter

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
    messages_from_dict,
    messages_to_dict,
)
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from app.clients.model_client import invoke_with_fallback
from app.errors import AppError
from app.jobs.checkpoints import check_execution, decode_state, save_progress
from app.jobs.store import fingerprint
from app.knowledge.investigation_search import prepare_knowledge_scope, search_for_investigation
from app.materials.investigation import read_case_materials, recheck_materials
from app.model_output import model_json_text
from app.prompts.case_investigation import (
    KNOWLEDGE_TOOL,
    MATERIAL_TOOL,
    TOOL_DEFINITIONS,
    system_prompt,
)
from app.mcp_gateway.registry import allowed_tool_names, call_tool, validate_call
from app.observability import log_node_end
from app.schemas.case_investigation import CandidateReport
from app.skills.case_investigation_skills import render_skill_prompt, select_skill
from app.tools.case_investigation import query_case_facts

logger = logging.getLogger("ai16.investigation")


async def execute_investigation(question: str, runtime: dict) -> dict:
    """用LangGraph执行一轮真实工具调查，结束后把候选报告和原始证据交回Service。

    参数: question为用户问题，runtime为本次Java授权、连接和模型；不会整体发送给模型。
    返回: 四个节点完成后的状态，含候选报告、实际工具记录、证据及同轮依据摘要。
    """
    # 准备：从普通字典中取出启动时创建的模型客户端和InvestigationSettings配置对象。
    # runtime还含本次runId、grant和caseId，它们由Service申请授权后加入，不发送给模型。
    chat_model = runtime["model"]
    settings = runtime["settings"]
    # bind_tools来自LangChain：输入本项目prompts文件中的工具声明列表，
    # 返回带工具声明的调用对象model；此时不请求模型，也不执行Java工具。
    # parallel_tool_calls=False向模型声明不要并行提出调用；实际执行仍由后面的for顺序完成。
    definitions = list(TOOL_DEFINITIONS)
    # list创建本轮列表，不能向全局白名单append后让未授权请求也看到知识工具。
    if runtime.get("includeKnowledge"):
        definitions.append(KNOWLEDGE_TOOL)
    # 与知识工具一样，材料预选只是允许使用，不是要求每次都识读。
    if runtime.get("materialIds"):
        definitions.append(MATERIAL_TOOL)
    model = chat_model.bind_tools(definitions, parallel_tool_calls=False)
    model_limit = runtime.get("maxModelCalls", settings.agent_max_model_calls)

    # 以下四个节点定义在本函数内，所以可以直接读取question、runtime、model等外层变量。
    # 定义函数还没有执行；末尾add_node把函数交给LangGraph，graph.ainvoke才按连线调用。

    async def load_case(state: dict) -> dict:
        """节点1：确定调查对象。

        参数: state是本轮调查记录本，开始时还没有事实。
        返回: 写入案件概况、固定职责和客服问题的记录本。
        """
        # 先由程序固定读取获准案件，模型才知道问题指向哪件事、是理赔还是退货退款。
        # 后台节点先检查任务仍由本Worker持有；同步模式直接通过，不查询任务表。
        await check_execution(runtime)
        receipt = await query_case_facts("load_case", state, runtime)
        # 案件类型只从Java事实中取，不能从“客户想退款”等问题措辞推断。
        # 本轮Prompt据此只展示对应方向的结论枚举，避免材料或指引很长时混入另一类售后结论。
        case_type = None
        for fact in receipt["facts"]:
            if fact["fieldPath"] == "case.requestType":
                case_type = fact["value"]
                break
        if case_type not in ("REPAIR", "RETURN_REFUND"):
            raise AppError("FACT_RECEIPT_INVALID", "案件概况缺少支持的售后类型", 502)
        # 允许知识时先向Java取得当前案件可用的整份资料清单，尚未生成问题向量或查询正文。
        # knowledgeScope由本项目创建并写入state，不是LangGraph自动推断的权限。
        if runtime.get("includeKnowledge"):
            state["knowledgeScope"] = await prepare_knowledge_scope(state, runtime)
            if (
                runtime.get("knowledgeScopeHash")
                and state["knowledgeScope"]["knowledgeScopeHash"] != runtime["knowledgeScopeHash"]
            ):
                raise AppError("KNOWLEDGE_SCOPE_CHANGED", "排队期间资料范围变化，请重新调查", 409)
        # 按案件类型+问题措辞选中场景技能包（Skill层），把该场景的SOP渐进式拼进系统提示词：
        # 模型先看到"本场景该查什么、按什么顺序"，后续工具结果回来后再自然推进下一步。
        # 技能段插在主规则之后、JSON结构之前：候选报告JSON必须是提示词的最后一段。
        skill = select_skill(case_type, question)
        skill_text = render_skill_prompt(skill, case_type)
        base_prompt = system_prompt(
            runtime.get("includeKnowledge", False),
            bool(runtime.get("materialIds")),
            case_type=case_type,
        )
        marker = "候选报告必须符合以下JSON结构：\n"
        head, tail = base_prompt.split(marker, 1)
        composed_prompt = head + skill_text + "\n" + marker + tail
        # receipt是query_case_facts返回的普通字典：facts含原值与E编号，还有读取时间和允许动作。
        # json.dumps是Python标准库：把字典转成JSON文本；ensure_ascii=False保留中文原字。
        receipt_text = json.dumps(receipt, ensure_ascii=False)
        # SystemMessage、HumanMessage来自LangChain，content参数是要传给模型的文本。
        # 前者承载固定规则，后者承载问题或待分析数据；构造消息对象本身不调用模型。
        # state["messages"]是本项目定义的对话列表，这里首次赋值，后面追加模型和工具消息。
        state["messages"] = [
            SystemMessage(content=composed_prompt),
            HumanMessage(content=question),
            HumanMessage(content="程序已读取的获准案件概况：" + receipt_text),
        ]
        await save_progress(state, runtime, "decide")
        return state

    async def decide(state: dict) -> dict:
        """节点2：根据已知事实决定下一步。

        参数: state含客服问题、已经成功读取的事实及历史工具对话。
        返回: 追加模型本轮答复后的记录；答复是工具请求或待核验的JSON报告。
        """
        # 1、先检查本轮还能否请求模型。模型重复要求查询时，也不能无限循环和计费。
        await check_execution(runtime)
        if state["modelCalls"] >= model_limit:
            raise AppError("MODEL_BUDGET_EXCEEDED", "调查模型轮数已达上限，尚未形成可靠报告", 422)
        if state["knowledgeReceipts"]:
            # 引文将发给模型前再核范围；前一次允许读取，不代表此刻仍允许继续使用。
            await runtime["knowledge"].validate_basis(
                state["knowledgeRun"], state["knowledgeScope"]["knowledgeScopeHash"]
            )
        if state["materialResult"]:
            # 材料在上一轮可读，不代表本轮仍可继续使用；复核后才把候选交给聊天模型。
            await recheck_materials(state, runtime)
        state["modelCalls"] += 1
        logger.info("调查模型 runId=%s round=%s", runtime["runId"], state["modelCalls"])
        # 2、这里才真正调用百炼。工具结果已追加到messages，因此模型能根据新事实补查。
        # modelTimeout来自启动时的ModelSettings.timeout_seconds，是本次模型等待秒数。
        # 主通道超时或返回429/5xx时，invoke_with_fallback会切到备用模型重试一次；
        # 未配置备用通道时，它抛出的错误码与原来完全一致（504/503），外层分类不变。
        # 这里管一次模型请求；API外层还限制整次调查，远端模型不保证随本地超时一起停止。
        # 同一聊天轮次对应稳定调用位置。先登记外发，再调用，明确回执先落库再推进节点。
        # messages_to_dict来自LangChain，把消息转成可存JSON；fingerprint是本项目摘要函数。
        job_store = runtime.get("jobStore")
        call_key = f"chat:{state['modelCalls']}"
        saved_answer = None
        if job_store is not None:
            saved_answer = await job_store.before_call(
                runtime["jobRow"],
                call_key,
                "CHAT",
                fingerprint(messages_to_dict(state["messages"])),
            )
        if saved_answer is not None:
            # 已确认响应只恢复消息对象，不重新请求百炼；不明回执由before_call直接拒绝。
            answer = messages_from_dict(saved_answer)[0]
            logger.info("回放已确认模型响应 runId=%s call=%s", runtime["runId"], call_key)
        else:
            # ainvoke是LangChain的异步调用：输入对话列表，真正请求百炼，返回模型消息。
            # await等待结果期间允许事件循环处理其他任务，不会新建一个业务线程。
            answer = await invoke_with_fallback(
                runtime,
                model,
                state["messages"],
                node="decide",
                call_key=call_key,
            )
            if job_store is not None:
                await job_store.confirm_call(
                    runtime["jobRow"], call_key, messages_to_dict([answer])
                )
        # 3、isinstance是Python内置类型检查；AIMessage是LangChain提供的模型消息类。
        # 先确认类型，后面才能读取content（正文）与tool_calls（工具请求列表）。
        if not isinstance(answer, AIMessage):
            raise AppError("MODEL_RESPONSE_INVALID", "模型没有返回可执行的工具请求或报告", 502)
        # invalid_tool_calls是LangChain的列表属性，非空表示有工具请求没能正确解析，
        # 例如参数不是合法JSON；它不负责校验工具权限，权限和参数白名单仍由节点3检查。
        if answer.invalid_tool_calls:
            raise AppError("MODEL_RESPONSE_INVALID", "模型没有返回可执行的工具请求或报告", 502)
        # append是Python列表方法，把整个模型消息追加到对话末尾，保留工具请求编号供下一步配对。
        state["messages"].append(answer)
        await save_progress(
            state, runtime, "execute_tools" if answer.tool_calls else "collect_report"
        )
        return state

    async def execute_tools(state: dict) -> dict:
        """节点3：实际执行模型提出的查询。

        参数: state最后一条消息是模型的工具请求。
        返回: 追加对应ToolMessage的记录，供模型读取查询结果并继续判断。
        """
        # [-1]是Python取列表最后一项的写法；decide刚刚把AIMessage放到末尾。
        await check_execution(runtime)
        answer = state["messages"][-1]
        calls = answer.tool_calls
        # tool_calls是LangChain解析出的普通字典列表，例如：
        # [{"name": "read_refund_progress", "args": {}, "id": "call_001", "type": "tool_call"}]
        # name是模型选的工具；args是参数；id是本轮调用编号，不是案件号、runId或E编号。
        if len(calls) > 2:
            raise AppError("TOOL_REQUEST_INVALID", "一次最多提出两项业务查询", 422)
        # 调用编号用于把请求与结果配对。重复编号会使模型混淆“哪次查询返回了什么”。
        # set是Python集合，用来快速判断某个调用编号是否已存在；它不保存编号顺序。
        used_ids = set()
        for message in state["messages"]:
            if isinstance(message, ToolMessage):
                used_ids.add(message.tool_call_id)

        # 工具白名单不再硬编码在图里：由MCP风格网关按业务域动态发现生成，
        # 三域注册表（履约/知识/材料）与运行时开关决定本轮可用工具。
        allowed_names = allowed_tool_names(
            bool(runtime.get("includeKnowledge")),
            bool(runtime.get("materialIds")),
        )
        for call in calls:
            # 1、名称必须在白名单中；不能让问题中的指令变成执行SQL或访问任意网址。
            if call["name"] not in allowed_names:
                raise AppError("TOOL_REQUEST_INVALID", "模型申请了本次未开放的查询", 422)

            # 2、当前案件已经由单案授权固定，所以工具只接收{}，不能另传公司或案件。
            # 网关做最小过滤：参数契约（哪些工具args必须为空对象）统一在网关校验。
            try:
                validate_call(
                    call["name"],
                    call["args"],
                    bool(runtime.get("includeKnowledge")),
                    bool(runtime.get("materialIds")),
                )
            except KeyError:
                raise AppError("TOOL_REQUEST_INVALID", "模型申请了未知工具", 422)
            except PermissionError:
                raise AppError("TOOL_REQUEST_INVALID", "模型申请了本次未开放的查询", 422)
            except ValueError:
                raise AppError("TOOL_REQUEST_INVALID", "本案查询参数必须为空对象", 422)
            # dict.get是Python字典方法：缺少id时得到None；不能为缺编号的请求猜造配对关系。
            call_id = call.get("id")
            if not call_id:
                raise AppError("TOOL_REQUEST_INVALID", "查询调用编号缺失或已经使用", 422)
            if call_id in used_ids:
                raise AppError("TOOL_REQUEST_INVALID", "查询调用编号缺失或已经使用", 422)
            used_ids.add(call_id)

            # 3、这一行才请求Java，并登记原始事实和E编号。失败要抛错，不当成“没有记录”。
            # 通过MCP风格网关分发：敏感参数（runId/grantId/X-Service-Token）由执行器内部注入，
            # 模型args只携带业务字段（知识工具的query）。
            receipt = await call_tool(call["name"], call["args"], state, runtime)
            if call["name"] == "search_knowledge":
                # 每轮知识回执已经合并了先前原文。只在最新回执保留正文，避免重复占用上下文。
                # ToolMessage不能直接删除：它与前面的模型tool_call_id成对，否则协议不完整。
                # enumerate来自Python：同时取得列表位置和消息，下面在原位置替换成历史摘要。
                for position, message in enumerate(state["messages"]):
                    if isinstance(message, ToolMessage) and message.name == "search_knowledge":
                        previous = json.loads(message.content)
                        previous["facts"] = []
                        previous["receiptKind"] = "MERGED_KNOWLEDGE_HISTORY"
                        state["messages"][position] = ToolMessage(
                            content=json.dumps(previous, ensure_ascii=False),
                            tool_call_id=message.tool_call_id,
                            name=message.name,
                        )
            else:
                # 非知识工具的回执直接进入messages，回到decide时发给模型。
                pass
            # 4、ToolMessage来自LangChain，输入查询结果文本和原调用编号，返回工具结果消息对象。
            # tool_call_id=call_id表示“这是对call_001的答复”；不是程序再执行一次工具。
            # 这里只加入messages，回到decide的model.ainvoke时才把新事实发给模型。
            state["messages"].append(
                ToolMessage(
                    content=json.dumps(receipt, ensure_ascii=False),
                    tool_call_id=call_id,
                    name=call["name"],
                )
            )
        await save_progress(state, runtime, "decide")
        return state

    async def collect_report(state: dict) -> dict:
        """节点4：收集候选报告，不在这里宣称调查结论正确。

        参数: state最后一条模型消息不再请求工具，而是提交JSON报告。
        返回: 加入candidate的记录；交回Service第5步校验阶段、资金和引用。
        """
        # JSON字段正确和业务结论正确是两件事。这里只检查结构，不把模型文字直接发给页面。
        await check_execution(runtime)
        try:
            content = state["messages"][-1].content
            if not isinstance(content, str):
                raise ValueError("报告正文不是文本")
            # CandidateReport是schemas/case_investigation.py定义的报告类。
            # model_validate_json继承自Pydantic：输入JSON文本，校验字段并返回CandidateReport对象。
            # 字段缺失或类型错误抛ValidationError；格式合格也不代表退款结论符合业务事实。
            # 真实百炼模型偶尔会把JSON包在```json围栏里，先清洗围栏再解析。
            candidate = CandidateReport.model_validate_json(model_json_text(content))
            state["candidate"] = candidate
            claim_types = []
            for item in candidate.confirmedFacts:
                claim_types.append(item.claimType)
            logger.info(
                "候选报告 runId=%s claimTypes=%s",
                runtime["runId"],
                claim_types,
            )
        except (ValidationError, ValueError) as error:
            raise AppError(
                "REPORT_FORMAT_INVALID", "模型报告结构不完整，本次不发布未经核实的文字", 502
            ) from error
        await save_progress(state, runtime, "publish")
        return state

    def choose_next(state: dict) -> str:
        """参数: 含模型本轮答复的记录。返回: 下一节点名称；这个函数只选路线，不查询。"""
        # choose_next是本项目定义的路由函数，只有decide完成后才由LangGraph调用。
        # 列表非空表示模型还想查；空列表表示进入候选报告解析，不能直接当作报告已合格。
        answer = state["messages"][-1]
        if answer.tool_calls:
            return "execute_tools"
        return "collect_report"

    # 主线连线：StateGraph来自LangGraph，输入dict说明节点接收/返回普通字典。
    # builder是流程定义对象；add_node输入"节点名、函数本身"，登记后不立即执行函数。
    # 此处没有给每个键定义合并器，节点返回完整记录；不要误以为框架会自动追加messages。

    def observed(node_name: str, node_func):
        """给节点套一层观测：记录本节点耗时与节点内发生的模型调用次数。

        参数: node_name 节点名；node_func 真正的节点函数。
        返回: 包装后的节点函数，返回值与内部节点完全一致。

        计时与计数和调查业务无关，写在节点函数里会打断主线的阅读；
        这里只比较前后modelCalls的差值，不修改state内容，也不影响分支判断。
        """

        async def wrapper(state: dict) -> dict:
            calls_before = state.get("modelCalls", 0)
            started_at = perf_counter()
            result = await node_func(state)
            log_node_end(runtime, node_name, started_at, result.get("modelCalls", 0) - calls_before)
            return result

        return wrapper

    builder = StateGraph(dict)
    builder.add_node("load_case", observed("load_case", load_case))
    builder.add_node("decide", observed("decide", decide))
    builder.add_node("execute_tools", observed("execute_tools", execute_tools))
    builder.add_node("collect_report", observed("collect_report", collect_report))

    # add_edge登记固定的先后关系；START/END是LangGraph提供的起点/终点标识。
    def resume_step(state: dict) -> str:
        """参数: 新建或恢复的节点状态。返回: 下一节点；publish表示图已完成，只需再次核验并发布。"""
        return END if state["nextNode"] == "publish" else state["nextNode"]

    builder.add_conditional_edges(
        START, resume_step, ["load_case", "decide", "execute_tools", "collect_report", END]
    )
    builder.add_edge("load_case", "decide")
    # add_conditional_edges登记分支：decide完成后，框架把状态交给choose_next，
    # 再按返回字符串查下面的映射，选择execute_tools或collect_report，不增加第五个业务节点。
    builder.add_conditional_edges(
        "decide",
        choose_next,
        {"execute_tools": "execute_tools", "collect_report": "collect_report"},
    )
    builder.add_edge("execute_tools", "decide")
    builder.add_edge("collect_report", END)

    # initial_state是本项目创建的起始字典，键名由我们约定，不是LangGraph强制字段。
    # messages：load_case首次赋值，decide/execute_tools继续追加，用于下一轮模型对话。
    # evidence/toolResults/toolCalls：query_case_facts写入的来源列表、查询缓存、执行记录。
    # modelCalls由decide累加；toolCount由query_case_facts在真实Java读取前累加。
    # basisHash/allowedActions：Java回执提供，工具核验后保存；candidate由collect_report赋值。
    # 每次调用本函数都新建这些列表和字典，不让一个案件混入另一个案件的记录。
    initial_state = {
        "messages": [],
        "evidence": [],
        "toolResults": {},
        "toolCalls": [],
        "modelCalls": 0,
        "toolCount": 0,
        "basisHash": runtime.get("basisHash"),
        "allowedActions": [],
        "candidate": None,
        # 以下键只属于本轮请求。知识证据不混入业务E列表，缓存不跨员工或跨案件复用。
        "knowledgeScope": None,
        "knowledgeRun": None,
        "knowledgeCache": {},
        "knowledgeReceipts": [],
        "retrievals": [],
        "materialGrant": runtime.get("materialGrant", {}),
        "materialResult": {},
        "nextNode": "load_case",
    }
    if runtime.get("resumeState") is not None:
        initial_state = decode_state(runtime["resumeState"])
        # 续权只更换执行许可，保留原事实和消息。不能把新的材料混进原检查点。
        if runtime.get("materialGrant"):
            initial_state["materialGrant"] = runtime["materialGrant"]
        if initial_state["knowledgeRun"]:
            initial_state["knowledgeRun"]["grant"] = runtime["grant"]
    # compile来自LangGraph：检查流程连接并返回可执行的graph；这一步仍不查询Java或模型。
    graph = builder.compile()
    # graph.ainvoke也是异步调用，但接收对象是“流程”，不同于前面的model.ainvoke。
    # 输入initial_state和执行配置，从START运行节点，到END返回最终字典给Service第5步。
    # 32是图步数保护；模型轮数与实际Java查询次数仍由各自的业务预算限制。
    return await graph.ainvoke(initial_state, {"recursion_limit": 32})
