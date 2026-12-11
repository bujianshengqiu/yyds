"""历史调查的查看边界：当前本人有权、案件依据未变、原文仍获准，才交付正文。"""

from app.clients.java_http import post_java
from app.errors import AppError

PHASES = {
    "authorize": "正在核对单案授权",
    "load_case": "等待读取案件概况",
    "decide": "整理事实并决定下一步",
    "execute_tools": "查询业务事实、资料或材料",
    "collect_report": "整理报告",
    # 多Agent引擎的阶段节点：save_progress_multi按主图节点写入。
    "supervise_plan": "Supervisor正在制定任务计划",
    "dispatch": "正在并行派发子Agent",
    "supervise_review": "Supervisor正在复核子Agent结果",
    "publish": "发布前复核",
    "finished": "调查完成",
    "cancelled": "调查已取消",
}
MESSAGES = {
    "GRANT_EXPIRED": "单案授权已到期，请本人续权后继续。",
    "CALL_OUTCOME_UNKNOWN": "外部调用可能已执行，系统不会自动重发；请确认后另开调查。",
    "RUNTIME_CHANGED": "程序或模型配置发生变化，请另开调查。",
    "BASIS_CHANGED": "案件事实已变化，请调查当前情况。",
    "KNOWLEDGE_SCOPE_CHANGED": "资料版本或可用范围发生变化，请重新调查。",
    "MATERIAL_BASIS_CHANGED": "材料依据发生变化，请重新调查。",
    "BUSINESS_TIMEOUT": "授权回执暂未确认，请保留原编号重试。",
    "BUSINESS_UNAVAILABLE": "业务服务暂不可达，请稍后查询原任务。",
}


async def job_view(row, identity, authorization, trace_id, resources):
    """参数: 本人任务、当前IAM身份、JWT和资源。返回: 当前可见的任务与报告；不调用模型、不续权。"""
    store = resources["jobs"]
    run_id = str(row["run_id"])
    settings = resources["settings"]
    headers = {
        "Authorization": authorization,
        "X-Company-Id": identity["companyId"],
        "X-Service-Token": settings.ai_service_token.get_secret_value(),
        "X-Trace-Id": trace_id,
    }
    base = settings.business_base_url.rstrip("/")
    # 1、即使还没授权成功，也要用本人现在的权限确认案件可见；数据库归属不能代替业务权限。
    await post_java(
        resources["http"],
        base + f"/api/business/aftersale-cases/{row['case_id']}",
        {},
        headers,
        service="BUSINESS",
        method="GET",
    )
    payload = store.open(row["input_ciphertext"], f"{run_id}:input")
    runtime = store.open(row["runtime_ciphertext"], f"{run_id}:runtime")
    result = None
    freshness = "STALE" if row["status"] == "STALE" else "CURRENT"
    # 2、只有成功报告才解密并核验正文。执行授权到期不等于禁止本人查看历史结果。
    if row["status"] == "SUCCEEDED":
        decision = await post_java(
            resources["http"],
            base + f"/api/business/aftersale-cases/{row['case_id']}/agent-view-decisions",
            {"runId": run_id, "expectedBasisHash": runtime["basisHash"]},
            headers,
            service="BUSINESS",
        )
        expected = {**identity, "caseId": row["case_id"], "runId": run_id}
        if any(
            str(decision.get(key)) != str(value) for key, value in expected.items()
        ) or decision.get("freshness") not in ("CURRENT", "STALE"):
            raise AppError("VIEW_SCOPE_MISMATCH", "报告查看回执的身份、案件或范围不匹配", 502)
        freshness = decision["freshness"]
        if freshness == "CURRENT":
            if decision.get("basisHash") != runtime["basisHash"] or not isinstance(
                decision.get("allowedFields"), list
            ):
                raise AppError("VIEW_SCOPE_MISMATCH", "查看许可缺少准确依据或字段范围", 502)
            result = store.open(row["result_ciphertext"], f"{run_id}:result")
            allowed = {(item["sourceKey"], item["fieldPath"]) for item in decision["allowedFields"]}
            if any(
                (item["sourceKey"], item["fieldPath"]) not in allowed for item in result["evidence"]
            ):
                raise AppError("REPORT_SCOPE_CHANGED", "报告依赖的部分字段当前已不可查看", 403)
            # 3、知识原文与材料候选各自核验当前权限，不能拿业务事实许可替代文件查看许可。
            freshness = await check_optional_sources(
                row, runtime, result, headers, authorization, resources
            )
            if freshness != "CURRENT":
                result = None
    actions = []
    if row["status"] in {"AUTHORIZING", "QUEUED", "RUNNING", "WAITING_AUTH"}:
        actions.append("CANCEL")
    if row["status"] == "AUTHORIZING":
        actions.append("RETRY_AUTHORIZATION")
    if row["status"] == "WAITING_AUTH":
        actions.append("CONTINUE")
    if row["status"] in {"CANCELLED", "FAILED", "UNKNOWN", "SUCCEEDED", "STALE"}:
        actions.append("REINVESTIGATE")
    return {
        **{key: payload[key] for key in ("caseId", "question", "includeKnowledge", "materialIds")},
        "runId": run_id,
        "requestId": str(row["request_id"]),
        "predecessorRunId": payload.get("predecessorRunId"),
        "status": row["status"],
        "version": row["version"],
        "executionEpoch": row["execution_epoch"],
        "renewalStatus": ("CONFIRMED" if row["renewal_completed"] else "PENDING")
        if row["renewal_id"]
        else None,
        "renewalCommandId": str(row["renewal_id"]) if row["renewal_id"] else None,
        "createdAt": row["created_at"].isoformat(),
        "updatedAt": row["updated_at"].isoformat(),
        "progress": {"node": row["phase"], "label": PHASES.get(row["phase"], "等待后续处理")},
        "errorCode": row["error_code"],
        "errorMessage": MESSAGES.get(row["error_code"], "调查已停止，请根据错误码核对后另开调查。")
        if row["error_code"]
        else None,
        "freshness": freshness,
        "result": result,
        "availableActions": actions,
    }


async def check_optional_sources(row, runtime, result, headers, authorization, resources):
    """参数: 原任务、固定范围、报告、当前身份和资源。返回: 知识/材料原文的当前有效性。"""
    # 知识引用按实际发送给模型的全部片段核权，而不只是最终点选的一条引用。
    if runtime["includeKnowledge"]:
        if resources.get("knowledge") is None:
            raise AppError("KNOWLEDGE_DISABLED", "知识功能未启用，暂不能核验历史原文", 503)
        refs = []
        for fact in (result.get("knowledge") or {}).get("evidence", []):
            ref = {key: fact["reference"][key] for key in ("documentId", "versionId", "buildId")}
            if ref not in refs:
                refs.append(ref)
        run = {
            "run_id": runtime["runId"],
            "case_id": runtime["caseId"],
            "company_id": runtime["identity"]["companyId"],
            "basis_hash": runtime["basisHash"],
            "trace_id": runtime["traceId"],
        }
        decision = await resources["knowledge"].view(
            run, authorization, runtime["knowledgeScopeHash"], refs
        )
        if decision["freshness"] == "STALE":
            return "STALE"
    if runtime.get("materialGrant"):
        grant = runtime["materialGrant"]
        settings = resources["settings"]
        decision = await post_java(
            resources["http"],
            settings.business_base_url.rstrip("/")
            + "/internal/business/agent-materials/view-decisions",
            {
                "runId": grant["runId"],
                "expectedBasisHash": grant["basisHash"],
                "materialIds": runtime["materialIds"],
                "allowHistorical": False,
            },
            headers,
            service="BUSINESS",
        )
        expected = {**runtime["identity"], "caseId": runtime["caseId"], "runId": grant["runId"]}
        if any(str(decision.get(key)) != str(value) for key, value in expected.items()):
            raise AppError("MATERIAL_VIEW_DENIED", "材料查看许可与本人案件不一致", 403)
        if decision.get("status") == "STALE":
            return "STALE"
        allowed = decision.get("allowedMaterials")
        if (
            decision.get("status") != "CURRENT"
            or decision.get("basisHash") != grant["basisHash"]
            or decision.get("toolProfile") != "SIMPLE_CASE_MATERIALS_V1"
            or decision.get("projectionVersion") != "SIMPLE_MATERIAL_INPUT_V1"
            or not isinstance(allowed, list)
            or len(allowed) != len(grant["materialScope"]["materials"])
        ):
            raise AppError("MATERIAL_VIEW_DENIED", "未取得当前完整材料查看许可", 403)
        for source in grant["materialScope"]["materials"]:
            matches = [
                item for item in allowed if str(item.get("materialId")) == str(source["materialId"])
            ]
            if (
                len(matches) != 1
                or matches[0].get("sourceHash") != source["sourceHash"]
                or matches[0].get("objectVersionId") != source["objectVersionId"]
                or matches[0].get("viewMode") != "CURRENT"
                or matches[0].get("currentTechnicalStatus") != "READY"
            ):
                raise AppError("MATERIAL_VIEW_DENIED", "材料原件或版本当前不可见", 403)
    return "CURRENT"
