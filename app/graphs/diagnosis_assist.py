"""首次诊断四节点：读背景→检查边界→检索指引→选出下一问。

这是第二个专业Agent的第一部分：本日由程序约束检索顺序，模型负责选择相关方向和补问。
state是本函数创建的普通字典；LangGraph只按连线调用节点，不自行猜权限或改业务数据。
"""

import asyncio
import json
import logging
import re

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph
from openai import APIError
from pydantic import ValidationError

from app.clients.java_http import post_java
from app.errors import AppError
from app.knowledge.answer_rules import complete_quote
from app.knowledge.clients import dated, valid_hash
from app.knowledge.investigation_search import (
    prepare_knowledge_scope,
    recheck_candidates,
    search_for_investigation,
)
from app.knowledge.search import load_matching_sections
from app.knowledge.search_store import read_catalog
from app.persistence.diagnosis_sessions import question_key
from app.prompts.diagnosis_assist import diagnosis_prompt
from app.schemas.case_investigation import BusinessFact
from app.schemas.diagnosis_assist import DiagnosisDraft, FollowupDiagnosisDraft, FollowupSelection

logger = logging.getLogger("ai16.diagnosis")


def model_text(text: str, serial_no: str) -> str:
    """参数: 待外发文字与本案SN。返回: 移除常见个人标识后的文字，不改变本地原始记录。

    Embedding与聊天共用同一脱敏；不是全面敏感信息识别，客服仍应只填写必要故障现象。
    """
    cleaned = text.replace(serial_no, "[药品批号]") if serial_no else text
    cleaned = re.sub(
        r"(?:姓名|手机|电话|身份证|银行卡|订单号|详细地址|序列号|SN)\s*[:：=]\s*\S+",
        "[已移除标识]",
        cleaned,
        flags=re.I,
    )
    return re.sub(
        r"[\w.%+-]+@[\w.-]+\.[A-Za-z]{2,}|(?<!\d)(?:1[3-9]\d{9}|\d{13,19}[Xx]?)(?!\d)",
        "[已移除标识]",
        cleaned,
    )


async def reload_previous_evidence(history, state, runtime):
    """参数: 服务端历史、已获准知识范围及资源。返回: 无，把未决候选的当前原文放回本轮证据。

    新问题的前三名可能不含上一轮候选。用保存的buildId/chunkId回查PG，不重新付费算向量，
    但仍核验当前发布范围、正文摘要和位置。合并时继续受知识上下文数量及Token预算约束。
    """
    previous = history[-1]["result"] if history else None
    if not previous:
        return
    # 1、只保留上一轮尚未解决的候选及其关注规则，不携带整份历史原文。
    ids = set()
    for item in previous["report"]["hypotheses"]:
        ids.update(item["evidenceIds"])
        if item.get("ruleEvidenceId"):
            ids.add(item["ruleEvidenceId"])
    if not ids:
        return
    permission = state["knowledgeScope"]
    catalog = await read_catalog(runtime["store"], permission)
    candidates = []
    for fact in previous["knowledge"]["evidence"]:
        if fact["evidenceId"] not in ids:
            continue
        ref = fact["reference"]
        rows = catalog.get(ref["buildId"], [])
        if not any(row["chunk_id"] == ref["chunkId"] for row in rows):
            raise AppError("KNOWLEDGE_SCOPE_CHANGED", "原候选的依据已不可用，请新开排查", 409)
        candidates.append(
            {
                "document_version_id": ref["versionId"],
                "build_id": ref["buildId"],
                "chunk_id": ref["chunkId"],
            }
        )
    if not candidates:
        return
    # 2、Java核准版本后再读PG，取得本轮runId对应的新证据编号；不是把旧编号挪到新轮。
    decision = await recheck_candidates(
        runtime["knowledge"], state["knowledgeRun"], permission, candidates
    )
    status, facts = await load_matching_sections(
        runtime["store"], state["knowledgeRun"], permission, catalog, candidates
    )
    # 3、存入现有回执列表；稍后的双路检索会统一去重、限制总预算并返回两部分原文。
    state["knowledgeReceipts"].append(
        {
            "complete": True,
            "basisHash": permission["basisHash"],
            "knowledgeScopeHash": permission["knowledgeScopeHash"],
            "observedAt": decision["validatedAt"],
            "retrievalStatus": status,
            "contextLimited": status == "CONTEXT_INSUFFICIENT",
            "facts": facts,
            "matchedChunks": [
                {"buildId": row["build_id"], "chunkId": row["chunk_id"]} for row in candidates
            ],
        }
    )


def available_questions(facts, history):
    """参数: 本轮原文、服务端历史。返回: 尚未问过的完整安全问句；只按规范原句判重。"""
    # 1、已问过但回答UNKNOWN也算已处理，不能为了补齐答案反复要求药店回答同一题。
    asked = set()
    for turn in history:
        previous = turn.get("result")
        question = previous["report"]["nextQuestion"] if previous else None
        if question:
            asked.add(question_key(question["text"]))
    # 2、只留下已读原文中的完整问题，并排除要求用户操作药品的明显危险措辞。
    questions = []
    unsafe = ("拆封", "砸开", "通电", "服用", "试吃", "加热", "冷冻", "复现", "混装")
    for fact in facts:
        for match in re.finditer(r"[^\n。！？?]*[？?]", fact["value"]):
            question = match.group().strip().removeprefix("- ")
            if (
                question_key(question) not in asked
                and complete_quote(fact, question)
                and not any(word in question for word in unsafe)
            ):
                questions.append({"text": question, "evidenceId": fact["evidenceId"]})
    return questions


def resolve_sentence_choices(selection, sentences, question_ids, candidate_ids):
    """参数: 模型选择、当前原句表、允许提问/候选编号。返回: 按真实原文回填的报告对象。

    这一步只翻译编号，不替模型改变选择。编号不属于本轮就拒绝；反馈理由仍在Service核验。
    """
    # 1、每个编号只映射到服务端从已核原文提取的那一句，不接受模型自造正文或来源。
    items = {item["sentenceId"]: item for item in sentences}
    hypotheses = []
    for choice in selection.hypotheses:
        if choice.sentenceId not in candidate_ids or (
            choice.ruleSentenceId is not None and choice.ruleSentenceId not in items
        ):
            raise AppError("DIAGNOSIS_CITATION_INVALID", "候选或规则编号不在本轮原文中", 422)
        sentence = items[choice.sentenceId]
        rule = items.get(choice.ruleSentenceId)
        hypotheses.append(
            {
                "text": sentence["text"],
                "quote": sentence["text"],
                "evidenceIds": [sentence["evidenceId"]],
                "attention": choice.attention,
                "reason": choice.reason,
                "feedbackTurnNos": choice.feedbackTurnNos,
                "ruleEvidenceId": rule["evidenceId"] if rule else None,
                "ruleQuote": rule["text"] if rule else "",
            }
        )
    # 2、下一问也只能选择本轮尚未问过的安全问句；空编号表示模型明确认为不能继续。
    question = None
    if selection.nextQuestionId is not None:
        if selection.nextQuestionId not in question_ids:
            raise AppError("DIAGNOSIS_QUESTION_REPEATED", "下一问重复或不在本轮安全原句中", 422)
        sentence = items[selection.nextQuestionId]
        question = {
            "text": sentence["text"],
            "quote": sentence["text"],
            "evidenceIds": [sentence["evidenceId"]],
        }
    return FollowupDiagnosisDraft.model_validate(
        {
            "hypotheses": hypotheses,
            "missingInformation": selection.missingInformation,
            "nextQuestion": question,
            "insufficientReason": selection.insufficientReason,
        }
    )


async def execute_diagnosis(symptom_note: str, runtime: dict) -> dict:
    """参数: 客服补充现象及单案资源。返回: 图状态，含真实背景、候选建议和原文，尚待Service校验。"""

    # Day9历史由Service从PG读取，不接收页面自编的聊天历史；没有这些键时保持Day8单轮行为。
    history = runtime.get("sessionHistory", [])
    feedback = runtime.get("currentFeedback")
    multiturn = runtime.get("diagnosisSession", False)

    async def load_context(state: dict) -> dict:
        """节点1。参数: 空白记录本。返回: 写入Java可信背景与药店原反映的记录本。"""
        # 1、两次固定只读工具：先取得本案摘要，再要求诊断正文与第一次观察一致。
        # 模型尚未执行，不能自行指定案件、型号或任意Java接口。
        settings = runtime["settings"]
        for tool in ("core-context", "core-diagnosis-context"):
            receipt = await post_java(
                runtime["http"],
                settings.business_base_url.rstrip("/") + "/internal/business/agent-tools/" + tool,
                {
                    "runId": runtime["runId"],
                    "grantId": runtime["grant"]["grantId"],
                    "expectedBasisHash": state["basisHash"],
                    "arguments": {},
                },
                {
                    "X-Service-Token": settings.ai_service_token.get_secret_value(),
                    "X-Trace-Id": runtime["traceId"],
                },
                service="BUSINESS",
            )
            # 2、确认回执完整、专业范围正确且没有混入另一次观察；缺字段时停止而不是猜默认值。
            if (
                receipt.get("projectionVersion") != "CORE_CASE_ASSIST_V1"
                or receipt.get("complete") is not True
                or receipt.get("availableExperts") != ["DIAGNOSIS"]
                or not valid_hash(receipt.get("basisHash"))
            ):
                raise AppError("DIAGNOSIS_RECEIPT_INVALID", "Java没有返回完整的诊断上下文", 502)
            if state["basisHash"] and receipt["basisHash"] != state["basisHash"]:
                raise AppError("BASIS_CHANGED", "两次查询之间案件依据发生变化", 409)
            dated(receipt.get("observedAt"))
            try:
                facts = [BusinessFact.model_validate(item) for item in receipt["facts"]]
            except (KeyError, TypeError, ValidationError) as error:
                raise AppError("DIAGNOSIS_RECEIPT_INVALID", "诊断字段缺少来源信息", 502) from error
            state["basisHash"] = receipt["basisHash"]
            state["toolCalls"].append(
                {"toolName": tool, "status": "SUCCEEDED", "observedAt": receipt["observedAt"]}
            )
        # 3、第二次回执已含基础事实和诊断正文；只整理明确字段，不把全部业务资料发送给模型。
        values = {fact.fieldPath: fact.value for fact in facts}
        if str(values.get("case.caseId")) != runtime["caseId"]:
            raise AppError("DIAGNOSIS_SCOPE_MISMATCH", "返回的背景不属于本次案件", 502)
        if values.get("case.requestType") != "REPAIR":
            raise AppError("DIAGNOSIS_CASE_TYPE_UNSUPPORTED", "首次诊断请选择药品质量投诉案件", 422)
        required = ("device.modelCode", "device.sn", "diagnosis.complaint", "handling.stage")
        if any(not isinstance(values.get(key), str) or not values[key].strip() for key in required):
            raise AppError("DIAGNOSIS_CONTEXT_INCOMPLETE", "案件缺少可信型号、主诉或办理背景", 409)
        state["context"] = {
            "modelCode": values["device.modelCode"],
            "sn": values["device.sn"],
            "complaint": values["diagnosis.complaint"],
            "handlingStage": values["handling.stage"],
        }
        state["caseStatus"] = values.get("case.status")
        state["inspectionSummary"] = values.get("handlingRecord.inspectionSummary")
        return state

    def check_boundary(state: dict) -> dict:
        """节点2。参数: 真实背景与补充现象。返回: 明确是否转人工；危险分支不执行Embedding或聊天。"""
        # 1、规则优先处理明显危险词。它是保守的课堂守卫，不声称能识别所有危险场景。
        # “没有冒烟”也会转人工确认，宁可多核对一次；漏检风险仍需客服判断，不能当安全认证。
        description = state["context"]["complaint"] + " " + symptom_note
        # 当轮新反馈同样进入安全判断；不能因第一轮安全就忽略后来出现的危险现象。
        if feedback:
            description += " " + feedback["answer"]
        for word in ("冒烟", "焦味", "烧焦", "漏电", "触电", "起火", "火花", "爆炸"):
            if word in description:
                state["status"] = "NEEDS_MANUAL"
                state["stopReason"] = "DANGER_REPORTED"
                state["manualReason"] = "描述涉及危险现象，请停止继续使用，交由专业人员处理。"
                return state
        # 2、已完成的复核不能再次被当作正在排查；新问题需要人工核实是否建立新业务记录。
        if state["caseStatus"] == "CLOSED" or state["context"]["handlingStage"] in {
            "WAITING_DELIVERY",
            "WAITING_DELIVERY_CONFIRMATION",
            "DELIVERED",
            "CLOSED",
        }:
            state["status"] = "NEEDS_MANUAL"
            state["stopReason"] = "REPAIR_ALREADY_FINISHED"
            state["manualReason"] = "当前案件已进入完成或交付阶段，请先人工确认是否出现新的质量问题。"
        # 3、连续两次明确答“不知道”说明暂时收集不到新信息，不再让药店换题回答同样的未知。
        # history来自已保存轮次，feedback是这次刚登记的回答；不能用页面自编历史凑这个次数。
        # 这里的UNKNOWN是“药店不知道”，与任务状态UNKNOWN（模型执行结果未明）是两回事。
        replies = [item["feedback"] for item in history if item.get("feedback")]
        if feedback:
            replies.append(feedback)
        if (
            multiturn
            and not state["manualReason"]
            and len(replies) >= 2
            and replies[-1]["answerStatus"] == replies[-2]["answerStatus"] == "UNKNOWN"
        ):
            state["status"] = "NEEDS_MANUAL"
            state["stopReason"] = "NO_NEW_INFORMATION"
            state["manualReason"] = "连续两次无法确认现象，已保留原问题和反馈，请交人工核实。"
        # 4、总轮数是最后一道边界。停止轮仍保存本次反馈，但不继续Embedding和模型调用。
        if multiturn and runtime["turnNo"] >= 4 and not state["manualReason"]:
            state["status"] = "NEEDS_MANUAL"
            state["stopReason"] = "ROUND_LIMIT"
            state["manualReason"] = (
                "已记录本次反馈，达到四轮排查上限；请带现有记录交专业人员继续核实。"
            )
        return state

    async def retrieve_guides(state: dict) -> dict:
        """节点3。参数: 允许继续的背景。返回: 按可信型号读取的诊断原文及双路检索轨迹。"""
        # 1、Java决定哪些已发布资料可读，浏览器和模型都不提供buildId或自行扩大用途。
        if runtime.get("knowledge") is None:
            raise AppError("KNOWLEDGE_DISABLED", "请先启用知识服务，才能读取诊断指引", 503)
        state["knowledgeScope"] = await prepare_knowledge_scope(state, runtime)
        scope = state["knowledgeScope"]
        if (
            runtime.get("expectedKnowledgeScopeHash")
            and scope["knowledgeScopeHash"] != runtime["expectedKnowledgeScopeHash"]
        ):
            raise AppError("KNOWLEDGE_SCOPE_CHANGED", "前后轮资料范围已变化，请新开会话", 409)
        if scope["modelCode"] != state["context"]["modelCode"]:
            raise AppError("DIAGNOSIS_MODEL_MISMATCH", "诊断资料批号与案件药品不一致", 409)
        if not scope["manifest"]:
            state["status"] = "NO_GUIDE"
            state["stopReason"] = "NO_GUIDE"
            state["manualReason"] = "本型号暂无获准且已发布的客服诊断指引，请补齐资料或转人工。"
            return state
        if multiturn and history:
            # 多轮不能因本轮排名变了就丢掉尚未解决的候选；先重读其当前原文，再查新反馈。
            await reload_previous_evidence(history, state, runtime)
        # 2、本日以主诉和补充现象作为检索词。先剔除常见标识，SN不交给Embedding。
        # re.sub来自Python正则库：输入匹配规则和文字，返回替换后的文字，不调用大模型。
        text = state["context"]["complaint"] + " " + symptom_note
        if feedback:
            # “不知道”或“没有”不能独立做检索词；先拼上正在回答的原问题，再拼核实反馈。
            # 原问题来自PG历史，不相信浏览器另传一段可能被改写的问题。
            last_question = history[-1]["result"]["report"]["nextQuestion"] if history else None
            question_text = last_question["text"] if last_question else ""
            text = (
                question_text
                + " "
                + feedback["answerStatus"]
                + " "
                + feedback["answer"]
                + " "
                + text
            )
        query = model_text(text, state["context"]["sn"])
        query = query.strip()[:400] + " 可能原因 已有现象 安全补问"
        if feedback:
            query += " 反馈规则 优先关注 继续保留"
        # 3、复用第五天完整八步：PG目录→Embedding→向量/BM25→RRF→Java复核→PG原文。
        result = await search_for_investigation({"query": query}, state, runtime)
        if multiturn and history and not available_questions(result["facts"], history):
            # 首次命中可能都是已经问过的内容，不立即声称资料没有下一步。
            # 按上一轮尚缺信息补查一次；仍用相同权限和总预算，不能无限扩大检索范围。
            missing = history[-1]["result"]["report"].get("missingInformation", [])
            if missing:
                followup_query = model_text(" ".join(missing), state["context"]["sn"])
                result = await search_for_investigation(
                    {"query": "后续尚缺的现象信息：" + followup_query[:400] + " 安全补问"},
                    state,
                    runtime,
                )
        state["contextLimited"] = result.get("contextLimited", False)
        state["knowledgeFacts"] = [
            {**fact, "observedAt": result["observedAt"]} for fact in result["facts"]
        ]
        if not state["knowledgeFacts"]:
            state["status"] = "NO_GUIDE"
            state["stopReason"] = "NO_GUIDE"
            state["manualReason"] = "已检查获准资料，但没有取得可支持本次排查的原文。"
        if multiturn:
            state["allowedQuestions"] = available_questions(state["knowledgeFacts"], history)
            if not state["allowedQuestions"] and not state["manualReason"]:
                state["status"] = "NEEDS_MANUAL"
                state["stopReason"] = "NO_SAFE_QUESTION"
                state["manualReason"] = (
                    "本轮读到的安全原文问句已询问过或不足以继续，请带已记录反馈转人工。"
                )
        return state

    async def draft_advice(state: dict) -> dict:
        """节点4。参数: 真实背景、现象与已读原文。返回: 模型候选；此时还不能直接交给页面。"""
        # 1、发模型前复核当前依据；撤回的资料不应继续交给模型使用。
        await runtime["knowledge"].validate_basis(
            state["knowledgeRun"], state["knowledgeScope"]["knowledgeScopeHash"]
        )
        # 2、SystemMessage是LangChain的规则消息；HumanMessage是待分析资料消息。
        # 只发送诊断所需内容，不发送整个runtime、批号、授权、药店联系方式和任意SQL。
        payload = {
            "modelCode": state["context"]["modelCode"],
            "customerReported": model_text(state["context"]["complaint"], state["context"]["sn"]),
            "staffReported": model_text(symptom_note, state["context"]["sn"]),
            "handlingStage": state["context"]["handlingStage"],
            "recordedInspection": model_text(
                str(state["inspectionSummary"] or ""), state["context"]["sn"]
            ),
            "contextLimited": state.get("contextLimited", False),
            "sources": [
                {"evidenceId": fact["evidenceId"], "text": fact["value"]}
                for fact in state["knowledgeFacts"]
            ],
        }
        if multiturn:
            # 只带最多三轮的结构化事实，不把旧全文、身份凭据或整个HTTP对象当聊天记忆。
            payload["history"] = []
            for turn in history:
                prior = turn.get("result")
                if prior is None:
                    continue
                payload["history"].append(
                    {
                        "turnNo": turn["turnNo"],
                        "question": (
                            prior["report"]["nextQuestion"]["text"]
                            if prior["report"]["nextQuestion"]
                            else None
                        ),
                        "feedback": (
                            {
                                **turn["feedback"],
                                "answer": model_text(
                                    turn["feedback"]["answer"], state["context"]["sn"]
                                ),
                            }
                            if turn["feedback"]
                            else None
                        ),
                        # 历史只讲当时保留的方向，不把上一轮的证据号混入本轮引用空间。
                        "hypotheses": [
                            {"text": item["text"], "attention": item.get("attention", "KEEP")}
                            for item in prior["report"]["hypotheses"]
                        ],
                    }
                )
            # 每一条反馈的文字先脱敏再组JSON，避免正则误删JSON的引号或逗号。
            payload["currentFeedback"] = (
                {**feedback, "answer": model_text(feedback["answer"], state["context"]["sn"])}
                if feedback
                else None
            )
            payload["currentTurnNo"] = runtime["turnNo"]
            # 给完整原句编本轮S1、S2…编号。模型选择编号，程序回填文字，避免生成时抄错限制词。
            sentences, candidate_ids, question_ids = [], [], []
            for fact in state["knowledgeFacts"]:
                for match in re.finditer(r"[^\n。！？?]*[。！？?]", fact["value"]):
                    sentence = match.group().strip().removeprefix("- ")
                    if len(sentence) > 300 or not complete_quote(fact, sentence):
                        continue
                    sentence_id = "S" + str(len(sentences) + 1)
                    sentences.append(
                        {
                            "sentenceId": sentence_id,
                            "text": sentence,
                            "evidenceId": fact["evidenceId"],
                        }
                    )
                    # “药店可能这样回答”是示例，不是故障候选；候选句还应表达原因关联。
                    if "可能" in sentence and any(
                        word in sentence for word in ("有关", "导致", "引起", "原因")
                    ):
                        candidate_ids.append(sentence_id)
                    if {"text": sentence, "evidenceId": fact["evidenceId"]} in state[
                        "allowedQuestions"
                    ]:
                        question_ids.append(sentence_id)
            payload["sentences"] = sentences
            payload["candidateIds"] = candidate_ids
            payload["questionIds"] = question_ids
        messages = [
            SystemMessage(content=diagnosis_prompt(multiturn)),
            HumanMessage(content=json.dumps(payload, ensure_ascii=False)),
        ]
        try:
            # 3、ainvoke才真正收费请求百炼；本日最多一次聊天，没有失败时偷偷自动重发。
            state["modelCalls"] += 1
            async with asyncio.timeout(runtime["modelTimeout"]):
                answer = await runtime["model"].ainvoke(messages)
        except APIError as error:
            raise AppError(
                "MODEL_UNAVAILABLE", "模型暂时无法完成初步排查，请稍后核实再试", 503
            ) from error
        if (
            not isinstance(answer, AIMessage)
            or not isinstance(answer.content, str)
            or answer.tool_calls
            or answer.invalid_tool_calls
        ):
            raise AppError("DIAGNOSIS_DRAFT_INVALID", "模型没有返回约定的候选建议", 422)
        try:
            # model_validate_json来自Pydantic：输入JSON文本，输出本项目DiagnosisDraft对象。
            if multiturn:
                selection = FollowupSelection.model_validate_json(answer.content)
                state["candidate"] = resolve_sentence_choices(
                    selection, sentences, question_ids, candidate_ids
                )
            else:
                state["candidate"] = DiagnosisDraft.model_validate_json(answer.content)
        except ValidationError as error:
            # 只记录不匹配的字段路径和错误类型，便于定位协议问题；不输出模型正文或药店输入。
            issues = [(item["loc"], item["type"]) for item in error.errors(include_input=False)]
            logger.warning("诊断输出结构不匹配 runId=%s fields=%s", runtime["runId"], issues)
            raise AppError(
                "DIAGNOSIS_DRAFT_INVALID", "模型建议格式不符合约定，尚未发布", 422
            ) from error
        return state

    def next_node(state: dict) -> str:
        """参数: 当前状态。返回: STOP或CONTINUE；仅决定是否继续，不隐含业务调用。"""
        return "STOP" if state["manualReason"] else "CONTINUE"

    # StateGraph来自LangGraph：dict是状态形状，节点是上面四个普通函数，连线直接显示业务顺序。
    graph = StateGraph(dict)
    graph.add_node("load_context", load_context)
    graph.add_node("check_boundary", check_boundary)
    graph.add_node("retrieve_guides", retrieve_guides)
    graph.add_node("draft_advice", draft_advice)
    graph.add_edge(START, "load_context")
    graph.add_edge("load_context", "check_boundary")
    graph.add_conditional_edges(
        "check_boundary", next_node, {"STOP": END, "CONTINUE": "retrieve_guides"}
    )
    graph.add_conditional_edges(
        "retrieve_guides", next_node, {"STOP": END, "CONTINUE": "draft_advice"}
    )
    graph.add_edge("draft_advice", END)
    initial = {
        "basisHash": runtime.get("expectedBasisHash"),
        "context": {},
        "candidate": None,
        "manualReason": None,
        "stopReason": None,
        "status": "NEEDS_INFORMATION",
        "knowledgeFacts": [],
        "knowledgeCache": {},
        "knowledgeReceipts": [],
        "retrievals": [],
        "toolCalls": [],
        "toolCount": 0,
        "modelCalls": 0,
    }
    logger.info("开始首次诊断 runId=%s 四节点流程", runtime["runId"])
    # compile得到可执行图；ainvoke传入初始记录本，等待完整路径执行，返回最后的state。
    return await graph.compile().ainvoke(initial)
