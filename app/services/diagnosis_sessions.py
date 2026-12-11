"""Day9七步：核输入→核岗位→登记本轮→带历史排查→核对更新→复核依据→保存返回。

会话SQL在persistence/diagnosis_sessions.py；四节点继续使用Day8的图，不增加新的Agent包装层。
反馈是客服核实后的药店转述，仅存AI会话。正式检测、复核、退款仍由Java业务流程办理。
"""

import asyncio

from app.clients.java_http import bearer_header, positive_id, post_java
from app.errors import AppError
from app.graphs.diagnosis_assist import execute_diagnosis
from app.knowledge.answer_rules import complete_quote
from app.persistence import diagnosis_sessions as records
from app.schemas.diagnosis_assist import StartDiagnosisSession
from app.services.diagnosis_assist import (
    authorize_diagnosis,
    build_diagnosis_response,
    check_diagnosis_permission,
    recheck_diagnosis,
    validate_diagnosis,
)


async def submit_turn(body, authorization, company_id, trace_id, resources, session_id=None):
    """参数: 首轮或反馈输入、本人凭据、公司、追踪号、连接及可选会话号。返回: 保存后的会话视图。"""
    # 1、检查这次输入：答“不知道”和“已经取得答案”是两种状态，不能用空白默认表示否定。
    request, payload = validate_submission(body, authorization, company_id)
    # 2、核验本人岗位：只相信IAM返回的租户、公司、员工，不相信浏览器附带的历史和身份。
    identity = await check_diagnosis_permission(request, trace_id, resources)
    # 3、短事务登记：原编号重发取原轮；续轮要同时匹配会话版本与上一问编号。
    store = require_store(resources)
    budget = resources.get("debugTimeoutSeconds") or resources["settings"].knowledge_timeout_seconds
    row, turn, is_new = await records.reserve_turn(store, identity, payload, session_id, budget)
    if not is_new:
        return await view_session(
            authorization, company_id, trace_id, resources, session_id=str(row["session_id"])
        )
    try:
        # 4、读服务端历史，申请本人本案的新授权，沿Day8四节点执行；没有保存或复用旧JWT。
        runtime, state, history = await run_next_turn(
            request, identity, trace_id, resources, row, turn
        )
        # 5、核对引用和更新：下一问不能重复，关注变化须有真实反馈与当前原文规则支持。
        report = validate_followup(state, history, runtime)
        # 6、复核本人和当前依据：期间案件或知识变化，就停止旧会话，不悄悄改用另一份事实。
        checked_at = await recheck_diagnosis(request, identity, runtime, state)
        # 7、报告与轮次原子保存。浏览器只收到已保存的结果，刷新时可按会话号查回来。
        result = build_diagnosis_response(runtime, state, report, checked_at)
        await save_completed_turn(store, row, turn, result, state)
    except (Exception, asyncio.CancelledError) as error:
        # 失败也留明确状态。取消等待/网络结果未明时禁止自动重发；数据库异常仍向上抛出。
        code = error.code if isinstance(error, AppError) else "DIAGNOSIS_EXECUTION_FAILED"
        unknown = not isinstance(error, AppError) or error.status >= 500
        await asyncio.shield(records.stop_turn(store, row, turn, code, unknown=unknown))
        raise
    # 刚保存仍走同一个当前查看入口，核验通过才返回正文；查看本身不会调用模型。
    return await view_session(
        authorization, company_id, trace_id, resources, session_id=str(row["session_id"])
    )


def validate_submission(body, authorization, company_id):
    """参数: API已解析的模型与请求头。返回: 仅内存使用的凭据request、不含凭据的可保存payload。"""
    if not authorization or not company_id:
        raise AppError("LOGIN_REQUIRED", "请登录并选择当前公司", 401)
    request = {"authorization": bearer_header(authorization), "companyId": positive_id(company_id)}
    payload = body.model_dump(mode="json")
    if isinstance(body, StartDiagnosisSession):
        payload["caseId"] = positive_id(body.caseId)
        payload["symptomNote"] = body.symptomNote.strip()
    else:
        if body.confirmed is not True:
            raise AppError("FEEDBACK_CONFIRMATION_REQUIRED", "请确认已核对药店反馈后再继续", 422)
        payload["answer"] = body.answer.strip()
        if body.answerStatus == "ANSWERED" and not payload["answer"]:
            raise AppError(
                "FEEDBACK_REQUIRED", "取得答案时请填写核实后的原意，不清楚请选择暂时不知道", 422
            )
        if body.answerStatus == "UNKNOWN" and not payload["answer"]:
            payload["answer"] = "药店暂时不能确认这一项信息。"
    return request, payload


def require_store(resources):
    """参数: 启动资源。返回: 既有PG/AES对象；未配置时明确停止，不用内存假装保存会话。"""
    if resources.get("store") is None:
        raise AppError("DIAGNOSIS_STORE_DISABLED", "请启用知识服务并执行Day9会话建表SQL", 503)
    return resources["store"]


async def run_next_turn(request, identity, trace_id, resources, row, turn):
    """参数: 当前请求与身份、资源、已登记轮次。返回: 本轮runtime、四节点状态及真实历史。"""
    store = resources["store"]
    saved_row, saved_turns = await records.load_session(
        store, identity, session_id=str(row["session_id"])
    )
    if saved_row["status"] != "PROCESSING":
        raise AppError("DIAGNOSIS_OUTCOME_UNKNOWN", "本轮已不在执行中，请查询已保存状态", 409)
    history = records.read_turns(store, saved_turns)
    request["caseId"] = saved_row["case_id"]
    note = store.decrypt(saved_row["note_ciphertext"], str(saved_row["session_id"]) + ":note")
    runtime = await authorize_diagnosis(
        request, identity, trace_id, resources, run_id=str(turn["run_id"])
    )
    # 这些字典键是本项目定义的图输入；模型不会自行读取数据库或自动记住上一次请求。
    runtime.update(
        {
            "diagnosisSession": True,
            "turnNo": turn["turn_no"],
            "sessionHistory": [item for item in history if item["turnNo"] < turn["turn_no"]],
            "currentFeedback": history[-1]["feedback"],
            "expectedBasisHash": saved_row["basis_hash"],
            "expectedKnowledgeScopeHash": saved_row["knowledge_scope_hash"],
        }
    )
    state = await execute_diagnosis(note, runtime)
    return runtime, state, history


def validate_followup(state, history, runtime):
    """参数: 图结果、全部真实反馈和运行范围。返回: 已核验报告；只是排查草稿，不证明模型推断正确。"""
    # 1、保留Day8逐字原句/安全问句校验，不因多轮而放宽引用要求。
    report = validate_diagnosis(state)
    if state["manualReason"]:
        return report
    question = report["nextQuestion"]
    if question is None:
        state["status"] = "NEEDS_MANUAL"
        state["stopReason"] = "NO_SAFE_QUESTION"
    else:
        # 服务端提前给出本轮尚未问过的原文问题；模型必须从中选择，不能换个编号重复询问。
        allowed = state["allowedQuestions"]
        if not any(
            question["text"] == item["text"] and question["evidenceIds"] == [item["evidenceId"]]
            for item in allowed
        ):
            raise AppError("DIAGNOSIS_QUESTION_REPEATED", "下一问重复或不在本轮安全原文列表中", 422)
    # 2、关注变化必须引用实际取得答案的轮次，不把UNKNOWN当作“没有该现象”。
    feedback_by_turn = {item["turnNo"]: item["feedback"] for item in history if item["feedback"]}
    facts = {fact["evidenceId"]: fact for fact in state["knowledgeFacts"]}
    for item in report["hypotheses"]:
        for number in item["feedbackTurnNos"]:
            if type(number) is not int or number not in feedback_by_turn:
                raise AppError(
                    "DIAGNOSIS_FEEDBACK_REFERENCE_INVALID", "候选方向引用了不存在的反馈轮次", 422
                )
        if item["attention"] != "KEEP":
            replies = [feedback_by_turn[number] for number in item["feedbackTurnNos"]]
            fact = facts.get(item["ruleEvidenceId"])
            if (
                not replies
                or any(reply["answerStatus"] != "ANSWERED" for reply in replies)
                or not fact
                or not complete_quote(fact, item["ruleQuote"])
                or not item["reason"].strip()
            ):
                raise AppError(
                    "DIAGNOSIS_PRIORITY_UNSUPPORTED",
                    "调整关注程度必须有明确反馈及完整规则原文",
                    422,
                )
        elif item["ruleEvidenceId"] is not None:
            fact = facts.get(item["ruleEvidenceId"])
            if not fact or not complete_quote(fact, item["ruleQuote"]):
                raise AppError(
                    "DIAGNOSIS_CITATION_INVALID", "继续保留的解释也必须引用真实规则原文", 422
                )
    # 3、不能凭空抹掉上一轮候选。降低关注仍保留，只有真人正式检测才有排除或确认依据。
    previous = [item for item in history if item["result"]]
    if previous:
        old_texts = {
            records.question_key(item["text"])
            for item in previous[-1]["result"]["report"]["hypotheses"]
        }
        new_texts = {records.question_key(item["text"]) for item in report["hypotheses"]}
        if not old_texts <= new_texts:
            raise AppError("DIAGNOSIS_CANDIDATE_DROPPED", "不能无依据删除尚未核实的候选方向", 422)
    return report


async def save_completed_turn(store, row, turn, result, state):
    """参数: 原轮次、已核验结果与图状态。返回: 无；保存精确的资料版本，供以后重新核权查看。"""
    references = []
    for fact in state["knowledgeFacts"]:
        reference = {key: fact["reference"][key] for key in ("documentId", "versionId", "buildId")}
        if reference not in references:
            references.append(reference)
    audit = {
        "basisHash": state["basisHash"],
        "knowledgeScopeHash": state.get("knowledgeScope", {}).get("knowledgeScopeHash"),
        "references": references,
    }
    await records.finish_turn(store, row, turn, result, audit)


async def require_case_access(request, resources):
    """参数: 当前本人登录和服务连接。

    返回: 无；当前仍能读取本案才允许列会话或查看处理中状态。
    """
    settings = resources["settings"]
    response = await resources["http"].get(
        settings.business_base_url.rstrip("/")
        + f"/api/business/aftersale-cases/{request['caseId']}",
        headers={"Authorization": request["authorization"], "X-Company-Id": request["companyId"]},
    )
    if response.status_code != 200:
        raise AppError("DIAGNOSIS_CASE_ACCESS_DENIED", "当前身份不能读取此案件", 403)
    data = response.json().get("data") or {}
    if str(data.get("caseId")) != request["caseId"] or data.get("requestType") != "REPAIR":
        raise AppError("DIAGNOSIS_CASE_ACCESS_DENIED", "当前没有取得本案件的查看范围", 403)


async def view_session(
    authorization, company_id, trace_id, resources, *, session_id=None, request_id=None
):
    """参数: 当前本人身份、连接和会话号/首请求号。返回: 当前可看的历史；不执行模型或Embedding。"""
    request = {"authorization": bearer_header(authorization), "companyId": positive_id(company_id)}
    identity = await check_diagnosis_permission(request, trace_id, resources)
    store = require_store(resources)
    row, turns = await records.load_session(
        store, identity, session_id=session_id, request_id=request_id
    )
    request["caseId"] = row["case_id"]
    await require_case_access(request, resources)
    history = records.read_turns(store, turns)
    header = records.session_header(row)
    # 每一轮可能引用不同片段，逐轮让Java检查当前查看范围；不因报告已加密保存就永久授权。
    current = row["status"] != "STALE"
    for turn in history:
        if turn["audit"] is not None:
            current = (
                await check_history_access(request, identity, turn, trace_id, resources) and current
            )
    if not current:
        return {
            **header,
            "status": "STALE",
            "freshness": "STALE",
            "turns": [],
            "stopReason": "BASIS_CHANGED",
            "canHandoff": False,
            "handoff": None,
            "message": "案件或资料已更新，旧依据不能继续使用，请新开诊断会话。",
        }
    for turn in history:
        turn.pop("audit")  # 页面不需要内部摘要；不能把内部凭据随整行记录直接返回。
    # 只有全部历史的当前查看权和来源已核验，才整理交接内容；摘要不是另一条绕过核权的入口。
    handoff = None
    if row["status"] in {"NEEDS_MANUAL", "NO_GUIDE"}:
        handoff = build_handoff_summary(row, history, store)
    return {
        **header,
        "freshness": "CURRENT",
        "turns": history,
        "canHandoff": row["status"] == "WAITING_FEEDBACK",
        "handoff": handoff,
    }


async def check_history_access(request, identity, turn, trace_id, resources):
    """参数: 当前身份、本轮已存来源定位与资源。返回: 是否仍为当前依据；撤权则Java直接拒绝。"""
    settings, audit = resources["settings"], turn["audit"]
    headers = {
        "Authorization": request["authorization"],
        "X-Company-Id": identity["companyId"],
        "X-Service-Token": settings.ai_service_token.get_secret_value(),
        "X-Trace-Id": trace_id,
    }
    # 旧执行grant可到期，但当前JWT仍须通过IAM与单案读取权；不为看历史悄悄发一次模型请求。
    url = settings.business_base_url.rstrip("/")
    decision = await post_java(
        resources["http"],
        url + f"/api/business/aftersale-cases/{request['caseId']}/agent-view-decisions",
        {"runId": turn["runId"], "expectedBasisHash": audit["basisHash"], "allowHistorical": False},
        headers,
        service="BUSINESS",
    )
    expected = {
        **identity,
        "caseId": request["caseId"],
        "runId": turn["runId"],
        "toolProfile": "CORE_DIAGNOSIS_V1",
    }
    for key, value in expected.items():
        if str(decision.get(key)) != value:
            raise AppError("DIAGNOSIS_VIEW_MISMATCH", "历史查看回执不属于本诊断会话", 502)
    if decision.get("freshness") == "STALE":
        return False
    if decision.get("freshness") != "CURRENT" or decision.get("basisHash") != audit["basisHash"]:
        raise AppError("DIAGNOSIS_VIEW_MISMATCH", "历史查看缺少当前依据确认", 502)
    if audit.get("knowledgeScopeHash"):
        decision = await post_java(
            resources["http"],
            url + "/internal/business/agent-knowledge/view-decisions",
            {
                "runId": turn["runId"],
                "caseId": request["caseId"],
                "expectedBasisHash": audit["basisHash"],
                "expectedKnowledgeScopeHash": audit["knowledgeScopeHash"],
                "references": audit["references"],
            },
            headers,
            service="BUSINESS",
        )
        for key, value in expected.items():
            if str(decision.get(key)) != value:
                raise AppError("DIAGNOSIS_VIEW_MISMATCH", "原文查看回执不属于本诊断会话", 502)
        if decision.get("freshness") == "STALE":
            return False
        if (
            decision.get("freshness") != "CURRENT"
            or decision.get("knowledgeScopeHash") != audit["knowledgeScopeHash"]
            or decision.get("basisHash") != audit["basisHash"]
            or decision.get("allowedReferences") != audit["references"]
        ):
            raise AppError("DIAGNOSIS_VIEW_MISMATCH", "当前已不能查看全部原文引用", 403)
    return True


async def find_sessions(case_id, authorization, company_id, trace_id, resources):
    """参数: 当前本人、公司、案件与连接。返回: 该本人本案最近20份会话，不返回其他人记录。"""
    request = {
        "authorization": bearer_header(authorization),
        "companyId": positive_id(company_id),
        "caseId": positive_id(case_id),
    }
    identity = await check_diagnosis_permission(request, trace_id, resources)
    await require_case_access(request, resources)
    return {
        "records": await records.list_sessions(
            require_store(resources), identity, request["caseId"]
        )
    }


async def request_handoff(body, authorization, company_id, trace_id, resources, session_id):
    """参数: 主动结束理由、本人登录、公司、追踪号、资源、会话号。返回: 已保存的人工核验摘要。

    此入口不调用模型、不发复核委托。它结束AI追问，让客服带已有记录回到人工办理流程。
    """
    # 1、明确这次决定与操作人。理由不能是空格，requestId用于回执丢失后的原请求重试。
    payload = body.model_dump(mode="json")
    payload["reason"] = body.reason.strip()
    if not payload["reason"]:
        raise AppError("HANDOFF_REASON_REQUIRED", "请填写结束自动排查并交人工核实的原因", 422)
    request = {"authorization": bearer_header(authorization), "companyId": positive_id(company_id)}
    identity = await check_diagnosis_permission(request, trace_id, resources)
    # 2、查看当前会话会再次检查Java案件与知识来源；依据已变不能复制旧内容做交接。
    current = await view_session(
        authorization, company_id, trace_id, resources, session_id=session_id
    )
    if current["freshness"] != "CURRENT":
        raise AppError("BASIS_CHANGED", "案件或指引已经变化，请重新核实后再整理交接", 409)
    # 3、在短事务内核对本人、原版本与原请求，然后保存停止决定；历史问题/反馈不做修改。
    await records.finish_handoff(require_store(resources), identity, session_id, payload)
    # 4、按同一查看规则返回摘要。生成摘要只整理已保存记录，不另外请求模型重新编写事实。
    return await view_session(authorization, company_id, trace_id, resources, session_id=session_id)


def build_handoff_summary(row, history, store):
    """参数: 当前可查看的会话、全部轮次、解密工具。返回: 交接草稿及可复制文字，不生成新的诊断。

    最后一轮可能因危险/上限提前停止、没有候选。因此从成功历史中保留最后有候选的一轮，
    同时完整收集后来反馈；“模型当时的方向”与“药店后来怎么回答”分开列出，不替人工定论。
    """
    # 1、取已保存的真实背景、原始补充现象和停止说明，不把客服结束理由写成药店说过的话。
    session_id = str(row["session_id"])
    note = store.decrypt(row["note_ciphertext"], session_id + ":note")
    stopped = (
        store.decrypt(row["handoff_ciphertext"], session_id + ":handoff")
        if row.get("handoff_ciphertext")
        else None
    )
    context, stop_message, missing = {}, "请带已有记录交人工继续核实。", []
    hypothesis_turn, missing_turn = None, None
    for turn in history:
        result = turn["result"]
        if turn["status"] != "SUCCEEDED" or not result:
            continue
        context = result["context"]
        if result["report"]["manualReason"]:
            stop_message = result["report"]["manualReason"]
        if result["report"]["hypotheses"]:
            hypothesis_turn = turn
        if result["report"]["missingInformation"]:
            missing = result["report"]["missingInformation"]
            missing_turn = turn["turnNo"]
    if stopped:
        stop_message = stopped["reason"]
    # 2、按原顺序配对“上一轮问什么、本轮答什么”。UNKNOWN保留为未知，不能解释成没有故障。
    feedback_history, previous_question = [], ""
    for turn in history:
        feedback = turn["feedback"]
        if feedback:
            feedback_history.append(
                {
                    "turnNo": turn["turnNo"],
                    "question": previous_question,
                    "answerStatus": feedback["answerStatus"],
                    "answer": feedback["answer"],
                    "confirmedAt": feedback.get("confirmedAt"),
                }
            )
        question = turn["result"]["report"]["nextQuestion"] if turn["result"] else None
        if question:
            previous_question = question["text"]
    # 3、候选与原文必须属于同一轮。每轮都可能有K1，所以来源用轮次+runId+evidenceId定位。
    hypotheses, references = [], []
    if hypothesis_turn:
        hypotheses = hypothesis_turn["result"]["report"]["hypotheses"]
    for turn in history:
        result = turn["result"]
        if turn["status"] != "SUCCEEDED" or not result:
            continue
        ids = set()
        if turn is hypothesis_turn:
            for item in hypotheses:
                ids.update(item["evidenceIds"])
                if item.get("ruleEvidenceId"):
                    ids.add(item["ruleEvidenceId"])
        # 每一轮原问题也能找到原文；同轮候选/问题引用同一片段时，set只保留一次编号。
        if result["report"]["nextQuestion"]:
            ids.update(result["report"]["nextQuestion"]["evidenceIds"])
        for source in result["knowledge"]["evidence"]:
            if source["evidenceId"] in ids:
                references.append(
                    {
                        "turnNo": turn["turnNo"],
                        "runId": turn["runId"],
                        "evidenceId": source["evidenceId"],
                        "source": source,
                    }
                )
                ids.discard(source["evidenceId"])  # 同一轮同一来源只列一次，跨轮仍分别保留。
    # 4、复制内容完全由上述记录组成，标明未确认根因、未派工，避免摘要被误当正式检测结果。
    notice = "这是待人工核验的排查记录，尚未确认根因、未排除其他原因，也未创建复核委托。"
    lines = [
        "诊断排查交接摘要",
        f"案件编号：{row['case_id']}；会话编号：{session_id}",
        f"药品批号：{context.get('modelCode', '')}；生产批号：{context.get('sn', '')}",
        f"读取时的办理阶段：{context.get('handlingStage', '')}",
        f"停止原因：{stop_message}",
        f"原登记现象：{context.get('complaint', '')}",
        f"客服最初补充：{note or '无'}",
        "逐轮问答：",
    ]
    for item in feedback_history:
        answer_status = "暂时不知道" if item["answerStatus"] == "UNKNOWN" else "已核实转述"
        lines.append(
            f"第{item['turnNo']}轮：问：{item['question']} 答（{answer_status}）：{item['answer']}"
        )
    lines.append("仍待核实的候选方向（不代表确定故障）：")
    for item in hypotheses:
        lines.append(f"第{hypothesis_turn['turnNo']}轮：{item['text']}；{item.get('reason', '')}")
    # 不根据自然语言猜测后来的回答是否补齐全部缺口；明确这些待核项形成在哪一轮。
    if missing:
        lines.append(f"第{missing_turn}轮记录的待核信息：" + "；".join(missing))
        lines.append("后续反馈可能已经补充其中信息，请人工对照完整问答，不把旧待核项当当前结论。")
    for item in references:
        source = item["source"]
        ref = source["reference"]
        lines.append(
            f"原文[第{item['turnNo']}轮/{item['runId']}/{item['evidenceId']}] "
            f"资料{ref['documentId']} 版本{ref['versionId']}：{source['value']}"
        )
    lines.append(notice)
    return {
        "stopReason": row.get("stop_reason") or row["status"],
        "stopMessage": stop_message,
        "createdAt": stopped["confirmedAt"] if stopped else row["updated_at"].isoformat(),
        "context": context,
        "symptomNote": note,
        "feedbackHistory": feedback_history,
        "hypotheses": hypotheses,
        "hypothesisTurnNo": hypothesis_turn["turnNo"] if hypothesis_turn else None,
        "missingInformation": missing,
        "missingInformationTurnNo": missing_turn,
        "references": references,
        "notice": notice,
        "copyText": "\n".join(lines),
    }
