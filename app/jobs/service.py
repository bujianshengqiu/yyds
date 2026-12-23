"""页面操作主线：创建登记并授权，查询只查看，取消收权，续权只继续原任务。"""

from datetime import datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from app.clients.java_http import bearer_header, positive_id, post_java
from app.errors import AppError
from app.jobs.views import job_view
from app.knowledge.investigation_search import prepare_knowledge_scope
from app.materials.investigation import authorize_materials
from app.services.case_investigation import authorize_case, check_permission, validate_request
from app.tools.case_investigation import query_case_facts


async def create_job(body, authorization, company_id, trace_id, resources):
    """参数: 页面案件/问题/请求编号、本人凭据、公司、追踪号、资源。返回: 已登记任务，不等待模型。"""
    # 1、先校验格式和当前IAM权限；请求编号只用于去重，不是查看任何任务的通行证。
    request = validate_request(body, authorization, company_id)
    identity = await check_permission(request, trace_id, resources)
    store = require_jobs(resources)
    payload = {
        key: request[key] for key in ("caseId", "question", "includeKnowledge", "materialIds")
    }
    payload.update(
        requestId=str(body.requestId),
        predecessorRunId=str(body.predecessorRunId) if body.predecessorRunId else None,
    )
    # 2、另开调查必须指向本人同案件任务；保留原报告和错误记录，不能将原任务状态重置。
    if body.predecessorRunId:
        previous = await store.find(identity, run_id=str(body.predecessorRunId))
        if previous["case_id"] != request["caseId"]:
            raise AppError("PREDECESSOR_MISMATCH", "重新调查必须仍是原案件", 409)
    # 3、数据库唯一键先登记；同一请求、同一输入只有一条，回执丢失后再次提交不会重复调用模型。
    run_id = str(
        uuid5(
            NAMESPACE_URL,
            "qinghe-investigation:"
            + ":".join(
                [identity[key] for key in ("tenantId", "companyId", "actorId")]
                + [str(body.requestId)]
            ),
        )
    )
    settings = resources["settings"]
    budget = settings.run_timeout_seconds
    if body.includeKnowledge:
        budget = settings.knowledge_timeout_seconds
    if body.materialIds:
        budget = settings.material_timeout_seconds
    # 断点暂停计入墙钟时长；显式调试时任务累计预算也采用同一有限窗口。
    budget = resources.get("debugTimeoutSeconds") or budget
    row = await store.register(
        identity, payload, run_id, resources["runtimeHash"], round(budget * 1000)
    )
    # 4、只有初次授权未完成才申请；已经排队或结束的重复请求只返回原结果。
    if row["status"] == "AUTHORIZING":
        await authorize_and_queue(row, request, identity, trace_id, resources)
        row = await store.find(identity, run_id=run_id)
    # 5、返回当前任务及允许按钮；202仅表示受理，SUCCEEDED才表示已有核验报告。
    return await job_view(row, identity, request["authorization"], trace_id, resources)


async def current_identity(authorization, company_id, trace_id, resources):
    """参数: 当前请求头及资源。返回: IAM核验的本人身份，不从请求头相信租户或员工编号。"""
    if not authorization or not company_id:
        raise AppError("LOGIN_REQUIRED", "请先登录并选择当前公司", 401)
    return await check_permission(
        {"authorization": bearer_header(authorization), "companyId": positive_id(company_id)},
        trace_id,
        resources,
    )


async def get_job(authorization, company_id, trace_id, resources, *, run_id=None, request_id=None):
    """参数: 当前本人身份及运行号或请求号。返回: 当前可见结果；查询不续权、不调用模型。"""
    identity = await current_identity(authorization, company_id, trace_id, resources)
    row = await require_jobs(resources).find(identity, run_id=run_id, request_id=request_id)
    return await job_view(row, identity, authorization, trace_id, resources)


async def list_jobs(authorization, company_id, trace_id, resources):
    """参数: 当前请求身份及资源。返回: 本人本公司最近20条的可见任务，不返回他人调查。"""
    identity = await current_identity(authorization, company_id, trace_id, resources)
    rows = await require_jobs(resources).list_owned(identity)
    records = []
    for row in rows:
        try:
            records.append(await job_view(row, identity, authorization, trace_id, resources))
        except AppError as error:
            # 某一案件已撤销查看权时不显示它；网络故障仍明确报错，不能伪装为空列表。
            if error.status not in (403, 404):
                raise
    return {"records": records}


async def cancel_job(run_id, expected_version, authorization, company_id, trace_id, resources):
    """参数: 原任务、页面版本、当前本人身份。返回: 已取消状态；模型供应商可能仍完成已发请求。"""
    # 1、当前登录与任务归属必须匹配，取消自己的调查不依赖已经过期的执行授权。
    identity = await current_identity(authorization, company_id, trace_id, resources)
    store = require_jobs(resources)
    row = await store.find(identity, run_id=run_id)
    # 2、先在本地短事务取消并递增执行代次；正在处理本任务的Worker此后无法发布迟到报告。
    row = await store.cancel(row, expected_version)
    # 3、再撤销已登记的Java授权命令。服务暂不可达由Worker继续收尾，不把取消改回运行中。
    try:
        await cleanup_authorization(row, resources)
    except AppError as error:
        if error.status < 500:
            raise
    return await job_view(row, identity, authorization, trace_id, resources)


async def continue_job(
    run_id, command_id, expected_version, authorization, company_id, trace_id, resources
):
    """参数: 原任务、稳定续权命令号、原页面版本和本人当前登录。返回: 原任务续权后的状态。"""
    # 1、当前本人再次明确同意，不能由Worker保存登录Token并自动延长访问范围。
    identity = await current_identity(authorization, company_id, trace_id, resources)
    store = require_jobs(resources)
    row = await store.find(identity, run_id=run_id)
    # 2、先登记续权意图。同一命令回执丢失时可重试；更换命令不能掩盖上一命令仍待确认。
    row = await store.begin_renewal(row, command_id, expected_version)
    if row["status"] == "WAITING_AUTH" and not row["renewal_completed"]:
        payload = store.open(row["input_ciphertext"], f"{run_id}:input")
        request = {
            **payload,
            "authorization": bearer_header(authorization),
            "companyId": identity["companyId"],
        }
        # 3、保持问题、材料清单和原依据不变；重新取得许可后沿原节点继续，依据变了则另开调查。
        await authorize_and_queue(
            row, request, identity, trace_id, resources, renewal_id=command_id
        )
        row = await store.find(identity, run_id=run_id)
    return await job_view(row, identity, authorization, trace_id, resources)


def require_jobs(resources):
    """参数: 应用资源。返回: 已开启的任务库；开关关闭明确拒绝，而不是默默执行同步模型。"""
    if resources.get("jobs") is None:
        raise AppError(
            "INVESTIGATION_JOBS_DISABLED", "请开启后台调查开关并先执行后台调查建表SQL", 503
        )
    return resources["jobs"]


async def authorization_command(
    row, run_id, request, trace_id, resources, renewal_id, *, case_version=None
):
    """参数: 任务、主/材料运行号、本人请求、续权号和材料案件版本。返回: 已冻结并登记的授权参数。"""
    command_id = str(
        uuid5(UUID(run_id), f"continue:{renewal_id}" if renewal_id else "grant-create")
    )
    # 先找本地原命令；超时重试必须使用原generation，不能换成刚读到的新代次造成语义变化。
    for previous in row["authorization_commands"]:
        if previous["commandId"] == command_id:
            return previous
    generation = 0
    if renewal_id:
        settings = resources["settings"]
        try:
            reply = await post_java(
                resources["http"],
                settings.business_base_url.rstrip("/")
                + f"/api/business/aftersale-cases/{request['caseId']}/agent-authorization-state",
                {"runId": run_id},
                {
                    "Authorization": request["authorization"],
                    "X-Company-Id": request["companyId"],
                    "X-Service-Token": settings.ai_service_token.get_secret_value(),
                    "X-Trace-Id": trace_id,
                },
                service="BUSINESS",
            )
        except AppError as error:
            # 首次提交可能只完成主授权便停止，材料子授权还未产生。只有这一个固定子运行可补首签。
            material_run = str(uuid5(UUID(str(row["run_id"])), "selected-materials"))
            if (
                error.status != 404
                or error.code != "RESOURCE_NOT_FOUND"
                or run_id != material_run
                or case_version is None
                or not request["materialIds"]
            ):
                raise
            saved = resources["jobs"].open(row["runtime_ciphertext"], f"{row['run_id']}:runtime")
            original_input = resources["jobs"].open(
                row["input_ciphertext"], f"{row['run_id']}:input"
            )
            if (
                request["caseId"] != str(row["case_id"])
                or request["companyId"] != str(row["company_id"])
                or request["materialIds"] != original_input["materialIds"]
            ):
                raise AppError(
                    "GRANT_SCOPE_MISMATCH", "补办材料授权不能更换原案件、公司或清单", 409
                ) from error
            if saved and saved.get("materialGrant"):
                # 明确签发过的授权现在查不到，不能谎称从未签发，更不能回到generation=0。
                raise AppError(
                    "GRANT_STATE_INVALID", "原材料授权无法核对，不能另建授权覆盖它", 409
                ) from error
            previous_commands = [
                item for item in row["authorization_commands"] if item["runId"] == material_run
            ]
            if previous_commands:
                # 有已登记但未确认的初次命令时，只能原样重试。新编号可能和迟到的原命令竞争。
                if (
                    len(previous_commands) != 1
                    or previous_commands[0]["expectedGrantGeneration"] != 0
                ):
                    raise AppError(
                        "GRANT_STATE_INVALID", "原材料授权命令尚不明确，请核对原回执", 409
                    ) from error
                original = previous_commands[0]
                if original.get("expectedCaseVersion") != case_version:
                    raise AppError(
                        "MATERIAL_BASIS_CHANGED", "材料申请所依据的案件已变化，请重新调查", 409
                    ) from error
                return original
            # 当前本人已核权、Java明确未找到且本地从未登记此子命令，才允许初次材料授权。
            reply = None
        if reply is not None:
            generation = reply.get("latestGeneration")
            if (
                reply.get("runId") != run_id
                or str(reply.get("caseId")) != request["caseId"]
                or type(generation) is not int
                or generation < 0
            ):
                raise AppError("GRANT_STATE_INVALID", "未取得本任务准确的授权代次", 502)
    command = {"runId": run_id, "commandId": command_id, "expectedGrantGeneration": generation}
    if case_version is not None:
        command["expectedCaseVersion"] = case_version
    return await resources["jobs"].authorization_command(row, command)


async def authorize_and_queue(row, request, identity, trace_id, resources, *, renewal_id=None):
    """参数: 已登记任务、当前本人请求、身份、资源和续权号。返回: 无；只在授权和依据均有效时入队。"""
    store = resources["jobs"]
    run_id = str(row["run_id"])
    previous = store.open(row["runtime_ciphertext"], f"{run_id}:runtime")
    if row["runtime_hash"] != resources["runtimeHash"]:
        raise AppError("RUNTIME_CHANGED", "程序或模型配置已变，请另开调查", 409)
    try:
        # 1、登记命令再向Java申请固定单案权限；凭据仅存在于当前API内存，不写入PostgreSQL。
        command = await authorization_command(row, run_id, request, trace_id, resources, renewal_id)
        runtime = await authorize_case(request, identity, trace_id, resources, command=command)
        # 2、排队前固定案件依据；续权也使用原basis，不能将变化后的事实悄悄拼进原报告。
        state = {
            "basisHash": previous.get("basisHash") if previous else None,
            "toolResults": {},
            "toolCalls": [],
            "toolCount": 0,
            "evidence": [],
            "allowedActions": [],
        }
        await query_case_facts("load_case", state, runtime)
        runtime["basisHash"] = state["basisHash"]
        if request["includeKnowledge"]:
            scope = await prepare_knowledge_scope(state, runtime)
            runtime["knowledgeScopeHash"] = scope["knowledgeScopeHash"]
            if previous and previous.get("knowledgeScopeHash") != scope["knowledgeScopeHash"]:
                raise AppError("KNOWLEDGE_SCOPE_CHANGED", "资料范围变化，请重新调查", 409)
        # 3、材料范围也在本人操作期间固定；Worker仅使用服务凭据和这一份受限授权。
        if request["materialIds"]:
            version = next(
                item["value"]
                for item in state["evidence"]
                if item["fieldPath"] == "case.caseVersion"
            )
            material_run = str(uuid5(UUID(run_id), "selected-materials"))
            command = await authorization_command(
                row, material_run, request, trace_id, resources, renewal_id, case_version=version
            )
            runtime["materialGrant"] = await authorize_materials(state, runtime, command=command)
            if (
                previous
                and previous.get("materialGrant", {}).get("basisHash")
                != runtime["materialGrant"]["basisHash"]
            ):
                raise AppError("MATERIAL_BASIS_CHANGED", "材料清单或原文变化，请重新调查", 409)
        # 4、只保存白名单字段；授权、检查点、结果分别加密，没有JWT、APIKey、连接对象或下载URL。
        fields = (
            "runId",
            "caseId",
            "grant",
            "identity",
            "includeKnowledge",
            "materialIds",
            "maxModelCalls",
            "maxToolCalls",
            "traceId",
            "basisHash",
            "knowledgeScopeHash",
            "materialGrant",
        )
        frozen = {key: runtime[key] for key in fields if key in runtime}
        expires = datetime.fromisoformat(runtime["grant"]["expiresAt"].replace("Z", "+00:00"))
        if runtime.get("materialGrant"):
            expires = min(
                expires,
                datetime.fromisoformat(
                    runtime["materialGrant"]["expiresAt"].replace("Z", "+00:00")
                ),
            )
        checkpoint = store.open(row["checkpoint_ciphertext"], f"{run_id}:checkpoint")
        # 5、条件更新阻止取消竞态；同一请求在另一API实例入队后，不会覆盖它已经执行的进度。
        await store.queue(row, frozen, checkpoint, expires, renewal_id=renewal_id)
    except AppError as error:
        stale = error.code in {
            "BASIS_CHANGED",
            "KNOWLEDGE_SCOPE_CHANGED",
            "MATERIAL_BASIS_CHANGED",
            "CASE_VERSION_CONFLICT",
        }
        waiting = error.code in {
            "GRANT_INVALID",
            "GRANT_EXPIRED",
            "AGENT_AUTHORIZATION_EXPIRED",
            "GRANT_REVOKED",
        }
        await store.authorization_failed(row, error.code, stale=stale, waiting=waiting)
        if not stale and not waiting and error.status < 500 and error.code != "JOB_CHANGED":
            raise


async def cleanup_authorization(row, resources):
    """参数: 已取消任务及Java资源。返回: 无；明确每个已发送命令已撤销后才结束收尾。"""
    settings = resources["settings"]
    complete = True
    for command in row["authorization_commands"]:
        reply = await post_java(
            resources["http"],
            settings.business_base_url.rstrip("/")
            + "/internal/business/agent-authorizations/revoke-command",
            {"runId": command["runId"], "commandId": command["commandId"]},
            {
                "X-Service-Token": settings.ai_service_token.get_secret_value(),
                "X-Trace-Id": str(row["run_id"]),
            },
            service="BUSINESS",
        )
        if reply.get("runId") != command["runId"] or reply.get("commandId") != command["commandId"]:
            raise AppError("REVOKE_SCOPE_MISMATCH", "撤权回执不属于本次命令", 502)
        # found=false可能是首次申请尚未提交；保留收尾标记，不能误称Java已经完成撤权。
        if reply.get("found") is not True or reply.get("inactive") is not True:
            complete = False
    if complete:
        await resources["jobs"].cancellation_confirmed(row)
