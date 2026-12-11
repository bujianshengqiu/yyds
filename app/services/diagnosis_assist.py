"""首次诊断的七步主线：合法输入→岗位→单案→四节点图→核对引用→复核依据→结果。

request/identity/runtime/state均为本项目创建的普通字典，不是框架自动生成的业务对象。
资源由investigation_resources创建；runtime在authorize_diagnosis补入本轮授权和运行号。
"""

import logging
from datetime import UTC, datetime
from uuid import UUID, uuid4, uuid5

from app.clients.java_http import bearer_header, positive_id, post_java
from app.errors import AppError
from app.graphs.diagnosis_assist import execute_diagnosis
from app.knowledge.answer_rules import complete_quote

logger = logging.getLogger("ai16.diagnosis")
PROFILE = "CORE_DIAGNOSIS_V1"


async def diagnose(body, authorization, company_id, trace_id, resources) -> dict:
    """参数: 页面输入、本人凭据、候选公司、追踪号及已有连接。返回: 已核对的首次诊断辅助结果。"""
    # 1、检查输入：页面不能选择型号、租户或工具权限，只能选择案件并补充现象。
    request = validate_input(body, authorization, company_id)
    # 2、核验岗位：当前员工是否有权在所选公司使用诊断辅助。
    identity = await check_diagnosis_permission(request, trace_id, resources)
    # 3、申请单案授权：把本轮读取范围固定在一个真实案件。
    runtime = await authorize_diagnosis(request, identity, trace_id, resources)
    # 4、运行四节点：读取上下文→风险分流→检索诊断指引→生成初步建议。
    state = await execute_diagnosis(request["symptomNote"], runtime)
    # 5、核对建议：可能原因与下一问都必须引用实际读到的完整原句。
    report = validate_diagnosis(state)
    # 6、发布前复核：等待模型期间，身份、案件、资料版本都可能变化。
    checked_at = await recheck_diagnosis(request, identity, runtime, state)
    # 7、返回页面：保留来源和检索过程，所有建议都等待人工核实。
    return build_diagnosis_response(runtime, state, report, checked_at)


def validate_input(body, authorization, company_id) -> dict:
    """参数: FastAPI按DiagnosisRequest解析的输入与请求头。返回: 格式正确的普通请求字典。"""
    if not authorization or not company_id:
        raise AppError("LOGIN_REQUIRED", "请登录并选择当前公司", 401)
    return {
        "caseId": positive_id(body.caseId),
        "companyId": positive_id(company_id),
        "authorization": bearer_header(authorization),
        "symptomNote": body.symptomNote.strip(),
    }


async def check_diagnosis_permission(request, trace_id, resources) -> dict:
    """参数: 候选请求、追踪号与连接。返回: IAM确认的租户/公司/员工；页面自报身份不可信。"""
    settings = resources["settings"]
    reply = await post_java(
        resources["http"],
        settings.iam_base_url.rstrip("/") + "/internal/iam/access-decisions",
        {"companyId": request["companyId"], "permissionCode": "ai:diagnosis-assist"},
        {
            "Authorization": request["authorization"],
            "X-Trace-Id": trace_id,
            "X-Service-Token": settings.ai_service_token.get_secret_value(),
        },
        service="IAM",
    )
    # HTTP成功不代表范围正确；公司与操作权限都必须由IAM明确确认。
    if str(reply.get("companyId")) != request["companyId"] or "ai:diagnosis-assist" not in (
        reply.get("permissions") or []
    ):
        raise AppError("IAM_SCOPE_MISMATCH", "IAM没有确认当前公司的诊断辅助权限", 403)
    return {
        "tenantId": positive_id(reply.get("tenantId")),
        "companyId": positive_id(reply.get("companyId")),
        "actorId": positive_id(reply.get("userId")),
    }


async def authorize_diagnosis(request, identity, trace_id, resources, *, run_id=None) -> dict:
    """参数: 合法请求、可信身份及资源。返回: 本轮runtime；单案授权不交给模型或浏览器。"""
    # 1、uuid4生成运行号；uuid5为这个运行生成稳定授权命令号，不能让模型编写授权范围。
    # 第九天先持久登记本轮runId再授权；第八天单轮仍在这里生成运行号。
    run_id = run_id or str(uuid4())
    settings = resources["settings"]
    grant = await post_java(
        resources["http"],
        settings.business_base_url.rstrip("/")
        + f"/api/business/aftersale-cases/{request['caseId']}/agent-authorizations",
        {
            "runId": run_id,
            "commandId": str(uuid5(UUID(run_id), "diagnosis-grant")),
            "toolProfile": PROFILE,
            "expectedGrantGeneration": 0,
        },
        {
            "Authorization": request["authorization"],
            "X-Company-Id": identity["companyId"],
            "X-Service-Token": settings.ai_service_token.get_secret_value(),
            "X-Trace-Id": trace_id,
        },
        service="BUSINESS",
    )
    # 2、逐项核对归属；仅有grantId不能证明它属于本员工、本案和诊断工具。
    expected = {
        **identity,
        "runId": run_id,
        "caseId": request["caseId"],
        "toolProfile": PROFILE,
        "status": "ACTIVE",
    }
    for field, value in expected.items():
        if str(grant.get(field)) != value:
            raise AppError("GRANT_SCOPE_MISMATCH", "单案授权与本次诊断范围不一致", 502)
    try:
        UUID(grant["grantId"])
        expires = datetime.fromisoformat(grant["expiresAt"])
        if expires.tzinfo is None or expires <= datetime.now(UTC):
            raise ValueError("expired")
    except (KeyError, TypeError, ValueError) as error:
        raise AppError("GRANT_INVALID", "没有取得可用的单案授权", 502) from error
    return {
        **resources,
        "identity": identity,
        "grant": grant,
        "runId": run_id,
        "caseId": request["caseId"],
        "traceId": trace_id,
        "includeKnowledge": True,
        "maxToolCalls": 3,
    }


def validate_diagnosis(state) -> dict:
    """参数: 四节点返回的状态。返回: 有逐字引用且保持不确定性的建议；安全分流直接返回固定说明。"""
    # 1、规则分流没有调用模型，使用程序明确说明原因，不伪造一份模型报告。
    if state["manualReason"]:
        return {
            "summary": "暂不提供自动排查建议，请人工核实。",
            "hypotheses": [],
            "missingInformation": [],
            "nextQuestion": None,
            "manualReason": state["manualReason"],
        }
    draft = state["candidate"]
    originals = {fact["evidenceId"]: fact for fact in state["knowledgeFacts"]}
    suggestions = list(draft.hypotheses)
    if draft.nextQuestion:
        suggestions.append(draft.nextQuestion)
    # 2、每项只引用一个来源，按该编号找到原文，并要求完整原句；不能只摘掉“不能”等限制词。
    for item in suggestions:
        fact = originals.get(item.evidenceIds[0])
        # 片段边界若处在半句，不能把截断部分冒充完整原句；复用第五天句界核验。
        if item.text != item.quote or not fact or not complete_quote(fact, item.quote):
            raise AppError("DIAGNOSIS_CITATION_INVALID", "建议没有保留已读取原文的完整句子", 422)
    # 3、候选原因必须保持可能性措辞；“真实存在该原句”不等于“已证明本药品就是此原因”。
    for item in draft.hypotheses:
        if "可能" not in item.text:
            raise AppError(
                "DIAGNOSIS_CERTAINTY_INVALID", "初步排查只能给出可能方向，不能认定根因", 422
            )
    if draft.nextQuestion:
        question = draft.nextQuestion.text
        unsafe = ("拆封", "砸开", "通电", "服用", "试吃", "加热", "冷冻", "复现", "混装")
        if not question.endswith(("？", "?")) or any(word in question for word in unsafe):
            raise AppError(
                "DIAGNOSIS_UNSAFE_QUESTION", "下一步只允许询问已有现象，不能要求危险操作", 422
            )
    if any(not value.strip() or len(value) > 100 for value in draft.missingInformation):
        raise AppError("DIAGNOSIS_DRAFT_INVALID", "待补信息应是简短、明确的现象信息", 422)
    if draft.nextQuestion is None and not draft.insufficientReason.strip():
        raise AppError("DIAGNOSIS_DRAFT_INVALID", "未给出安全下一问时必须说明资料缺口", 422)
    if draft.nextQuestion is None:
        state["status"] = "NO_GUIDE"
        state["stopReason"] = "NO_SAFE_QUESTION"
    return {
        "summary": "以下是依据指引整理的初步方向，尚未确认故障原因。",
        "hypotheses": [item.model_dump() for item in draft.hypotheses],
        "missingInformation": draft.missingInformation,
        "nextQuestion": draft.nextQuestion.model_dump() if draft.nextQuestion else None,
        "manualReason": draft.insufficientReason or None,
    }


async def recheck_diagnosis(request, identity, runtime, state) -> str:
    """参数: 原请求、身份、本轮授权与图状态。返回: Java最后核验时间；变化时不发布过时建议。"""
    current = await check_diagnosis_permission(request, runtime["traceId"], runtime)
    if current != identity:
        raise AppError("IDENTITY_CHANGED", "排查期间身份范围改变，请重新发起", 409)
    # 正常检索同时复核知识摘要；危险分流尚未读知识，只复核本次业务依据。
    if state.get("knowledgeScope"):
        receipt = await runtime["knowledge"].validate_basis(
            state["knowledgeRun"], state["knowledgeScope"]["knowledgeScopeHash"]
        )
    else:
        settings = runtime["settings"]
        receipt = await post_java(
            runtime["http"],
            settings.business_base_url.rstrip("/") + "/internal/business/agent-runs/validate-basis",
            {
                "runId": runtime["runId"],
                "grantId": runtime["grant"]["grantId"],
                "expectedBasisHash": state["basisHash"],
            },
            {
                "X-Service-Token": settings.ai_service_token.get_secret_value(),
                "X-Trace-Id": runtime["traceId"],
            },
            service="BUSINESS",
        )
    if receipt.get("basisHash") != state["basisHash"]:
        raise AppError("BASIS_CHANGED", "案件依据已改变，请重新排查", 409)
    return receipt["validatedAt"]


def build_diagnosis_response(runtime, state, report, checked_at) -> dict:
    """参数: 本轮资源、真实结果、已核验建议与时间。返回: 页面字段，不带内部授权、连接或密钥。"""
    knowledge_status = "NOT_NEEDED"
    if state.get("knowledgeScope"):
        knowledge_status = "AVAILABLE" if state["knowledgeFacts"] else "NO_MATCH"
    logger.info(
        "诊断完成 runId=%s status=%s stopReason=%s modelCalls=%s",
        runtime["runId"],
        state["status"],
        state.get("stopReason"),
        state["modelCalls"],
    )
    return {
        "runId": runtime["runId"],
        "caseId": runtime["caseId"],
        "checkedAt": checked_at,
        "status": state["status"],
        "stopReason": state.get("stopReason"),
        "context": state["context"],
        "report": report,
        "knowledge": {
            "status": knowledge_status,
            "contextLimited": state.get("contextLimited", False),
            "evidence": state["knowledgeFacts"],
            "retrievals": state["retrievals"],
        },
        "modelCalls": state["modelCalls"],
        "toolCalls": state["toolCalls"],
    }
