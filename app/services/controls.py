"""从三个按钮进入。取消先收回本地执行权，续权只为原任务换授权，重新调查会生成新任务。"""

from app.clients.java_http import JavaClientError
from app.errors import AppError
from app.persistence.store import workflow_versions
from app.schemas.run import CreateRunRequest
from app.services import runs


async def available_controls(store, run):
    """参数: 存储和本人原任务。返回: 页面按钮是否可点、撤权进度及可用于查重的命令回执。"""
    # 1. 一次调查可以先续权、再取消。把每次操作的编号和结果交给页面，客服能查回具体哪次申请。
    history = await store.control_history(run["run_id"])
    commands = []
    for command in history:
        commands.append(
            {
                "requestId": str(command["request_id"]),
                "expectedVersion": command["expected_version"],
                "type": command["kind"],
                "status": command["status"],
                "errorCode": command["error_code"],
                "resultRunId": str(command["result_run_id"])
                if command.get("result_run_id")
                else None,
            }
        )
    # 2. “已要求停止”与“撤权已完成”在页面上分别显示。CANCEL_PENDING 期间不能再领取任务。
    status = run["status"]
    cleanup = {"CANCEL_PENDING": "PENDING", "CANCELLED": "COMPLETED"}.get(status, "NOT_REQUIRED")
    # 3. 等待本人授权才显示可续权；已有一笔未确认的申请时先查回执，避免再发一笔。
    # 已结束、依据已变或需要人工确认的任务可以另开调查。真正点击时后端会再核对状态和版本。
    return {
        "canCancel": status in ("AUTHORIZING", "QUEUED", "RUNNING", "WAIT_AUTH"),
        "canContinue": status == "WAIT_AUTH"
        and not any(
            c["type"] == "REAUTHORIZE" and c["status"] in ("PENDING", "UNKNOWN") for c in commands
        ),
        "canReinvestigate": run["profile"] != "MATERIAL_EXTRACT_V1"
        and status in ("SUCCEEDED", "FAILED", "CANCELLED", "STALE", "WAIT_MANUAL"),
        "canCreateNewMaterialRun": run["profile"] == "MATERIAL_EXTRACT_V1"
        and status in ("SUCCEEDED", "FAILED", "CANCELLED", "STALE", "WAIT_MANUAL"),
        "authorizationCleanup": cleanup,
        "commands": commands,
    }


async def refresh_pending_command(state, run, trace_id):
    """参数: 资源、本人任务及追踪号。返回: 按原命令核对撤权或续权回执后的任务。"""
    # 刷新时若还在取消，继续核对并撤销已发放的授权。若在等续权，只查已经提交的申请。
    # 这样客服即使上次没收到响应，也能用原任务确认结果，无需再次点击按钮发起新申请。
    if run["profile"] == "MATERIAL_EXTRACT_V1":
        from app.materials import service as materials

        return await materials.refresh_pending_command(state, run, trace_id)
    if run["status"] == "CANCEL_PENDING":
        run, _ = await reconcile_cancellation(state, run, trace_id)
    elif run["status"] == "WAIT_AUTH":
        for cmd in await state.store.control_history(run["run_id"]):
            if cmd["kind"] == "REAUTHORIZE" and cmd["status"] in ("PENDING", "UNKNOWN"):
                run, _ = await check_renewal_receipt(state, run, cmd, trace_id)
    return run


async def cancel_run(state, run_id, body, authorization, company_id, trace_id):
    """参数: 应用资源、任务、带版本的取消命令及当前身份。返回: 停止执行和撤权的实际结果。"""
    # 1. 先确认操作人。IAM 核验所选公司的岗位权限，任务库核对是谁发起的调查，
    # Business 再查本人现在能否访问这个案件。只知道别人的任务号不能替对方取消。
    identity = await state.iam.current_identity(authorization, company_id, trace_id)
    run = await state.store.owned(run_id, identity)
    if run["profile"] == "MATERIAL_EXTRACT_V1":
        from app.materials import service as materials

        return await materials.cancel_run(state, run_id, body, authorization, company_id, trace_id)
    await state.business.check_case_access(run, authorization, trace_id)
    # 2. 先在数据库登记此次取消。对仍可停止的任务，核对页面版本后改为 CANCEL_PENDING，
    # 清除领取者和租约，并递增执行代次。已领取任务的 Worker 即使随后收到模型答复，
    # 也会因为领取时的代次已失效而无法发布报告。相同命令号重试时沿用已登记的结果。
    run, command, _ = await state.store.begin_control(
        identity, run_id, "CANCEL", body.requestId, body.expectedVersion
    )
    # 3. 停止本地执行后，还要撤回 Java 签发的单案授权。能确认撤完才显示 CANCELLED；
    # Java 超时时保留 CANCEL_PENDING，下一次仍可沿用这笔取消命令继续核对。
    if run["status"] == "CANCEL_PENDING":
        run, command = await reconcile_cancellation(state, run, trace_id)
    return control_result(run, command)


async def reconcile_cancellation(state, run, trace_id):
    """参数: 资源、已冻结的取消任务、追踪号。返回: 最新任务及命令；Java 不可确认时留待下次核对。"""
    if run["profile"] == "MATERIAL_EXTRACT_V1":
        from app.materials import service as materials

        return await materials.reconcile_cancellation(state, run, trace_id)
    run_id = run["run_id"]
    # 1. 找到这项任务最近登记的取消命令。如果其他请求已经确认撤完，直接读回结果。
    history = await state.store.control_history(run_id)
    cancel = next(item for item in reversed(history) if item["kind"] == "CANCEL")
    if cancel["status"] == "SUCCEEDED":
        scope = {
            "tenantId": run["tenant_id"],
            "companyId": run["company_id"],
            "actorId": run["actor_id"],
        }
        return await state.store.owned(run_id, scope), cancel
    info = await state.store.authorization_info(run_id)
    # 2. 先查尚未收到回执的签发记录。客服点击取消时，Java 可能已经签发了授权，
    # 只是 AI 还没收到；漏查一次，就可能遗漏一张仍能读案件的授权。
    try:
        if info["createStatus"] in ("PENDING", "UNKNOWN"):
            grant = await state.business.lookup_grant(run_id, trace_id)
            runs.validate_grant(run, grant, require_active=False)
            await state.store.authorize(run_id, grant)
        for renewal in info["renewals"]:
            grant = await state.business.lookup_grant(run_id, trace_id, renewal["request_id"])
            runs.validate_grant(run, grant, require_active=False)
            # 即使这张授权已过期，也要核对它确实是本申请签发的下一代，才能登记办理结果。
            if grant["generation"] != renewal["expected_generation"] + 1:
                raise AppError("GRANT_SCOPE_MISMATCH", "续权回执代次与原命令不同", 502)
            await state.store.finish_control(run_id, renewal["request_id"], grant=grant)
        # 3. 查回签发结果后重新读授权。比如取消时只知道第 1 代，刚才补查到了第 2 代，
        # 此刻就要按第 2 代的 grantId 请求撤销。若从未签发，使用 0 表示没有待撤的授权代次。
        info = await state.store.authorization_info(run_id)
        generation = 0
        if info["grant"]:
            grant = info["grant"]
            runs.validate_grant(run, grant, require_active=False)
            await state.business.revoke(run_id, grant["grantId"], trace_id)
            generation = grant["generation"]
        # 4. 确认完成前，在事务中对照“刚撤的代次”和“库中最新代次”，再检查是否还有未决签发。
        # 两边一致且签发结果齐全才能标记 CANCELLED，否则保留当前状态继续核对。
        return await state.store.finish_control(
            run_id, cancel["request_id"], revoked_generation=generation
        )
    except AppError as error:
        # 网络错误、暂时查不到或回执与原案不匹配，都不能作为撤销成功的凭据。
        return await state.store.finish_control(
            run_id, cancel["request_id"], error_code=error.code, uncertain=True
        )


async def continue_run(state, run_id, body, authorization, company_id, trace_id):
    """参数: 资源、原任务、带版本的续权命令及当前登录。返回: 原任务号和本次续权回执。"""
    # 1. 本人带当前登录令牌申请续权。即使之前成功调查过，岗位或案件可见范围也可能已变，
    # 所以这次仍要核对公司岗位、任务归属和原案件的访问权。
    identity = await state.iam.current_identity(authorization, company_id, trace_id)
    run = await state.store.owned(run_id, identity)
    if run["profile"] == "MATERIAL_EXTRACT_V1":
        from app.materials import service as materials

        return await materials.continue_run(
            state, run_id, body, authorization, company_id, trace_id
        )
    await state.business.check_case_access(run, authorization, trace_id)

    # 2. 用续权申请编号查重。页面重试时先找原回执，即使原任务已经回到队列，也能确认结果。
    history = await state.store.control_history(run_id)
    previous = await _find_renewal_result(state, run, body, history, trace_id)
    if previous is not None:
        return previous

    # 3. 新申请只接受 WAIT_AUTH（调查因授权问题而等待）。取消或已完成的调查不能靠续权启动。
    # 原有证据和模型决定是在当时的流程、提示词、模型配置下取得的；配置变了，需要另开调查。
    if run["status"] != "WAIT_AUTH":
        raise AppError("CONTINUE_NOT_ALLOWED", "只有等待本人授权的任务可以继续", 409)
    if run["model_config"] != state.model_snapshot or (
        run["graph_version"],
        run["prompt_version"],
    ) != workflow_versions(run["profile"]):
        raise AppError("RUNTIME_CHANGED", "运行配置已改变，不能继续原调查", 409)

    # 4. 先查清 Java 当前授权是第几代，再登记“在哪个页面版本、基于哪代授权申请续签”。
    # 数据库把并发的两次提交分开，只有首次登记者向 Java 签发，另一方读回已登记的命令。
    generation = await _current_grant_generation(state, run, history, authorization, trace_id)
    run, command, is_first_submission = await state.store.begin_control(
        identity, run_id, "REAUTHORIZE", body.requestId, body.expectedVersion, generation
    )
    if not is_first_submission:
        return control_result(run, command)

    # 5. 用本人的登录令牌、原任务号和本次申请编号向 Java 续签。Java 明确拒绝时登记失败；
    # 如果超时，Java 可能已经签发，将结果记为待确认，以后凭同一个申请编号查询。
    try:
        grant = await state.business.create_grant(
            run_id,
            run["case_id"],
            run["company_id"],
            authorization,
            trace_id,
            command_id=body.requestId,
            generation=generation,
            profile=run["profile"],
        )
    except JavaClientError as error:
        run, command = await state.store.finish_control(
            run_id,
            body.requestId,
            error_code=error.code,
            uncertain=runs.grant_outcome_unknown(error),
        )
    else:
        # 收到回执后核对任务、本人、案件和代次。有效授权让原任务带着原证据和剩余预算回队列。
        run, command = await accept_renewal(state.store, run, command, grant)
    return control_result(run, command)


async def _find_renewal_result(state, run, body, history, trace_id):
    """参数: 资源、本人任务、续权申请、操作历史、追踪号。返回: 原申请结果或首次申请的 None。"""
    for command in history:
        if command["request_id"] != body.requestId:
            continue
        # 同一编号只代表一次确定的操作。若把取消的编号拿来续权，或改了提交时的版本，应报冲突。
        if command["kind"] != "REAUTHORIZE" or command["expected_version"] != body.expectedVersion:
            raise AppError("IDEMPOTENCY_CONFLICT", "同一命令编号不能更改操作或版本", 409)
        if command["status"] in ("PENDING", "UNKNOWN"):
            # 本地已经登记发送，能做的是向 Java 查询原申请的签发结果。
            run, command = await check_renewal_receipt(state, run, command, trace_id)
        return control_result(run, command)
    return None


async def _current_grant_generation(state, run, history, authorization, trace_id):
    """参数: 资源、任务、操作历史、本人令牌、追踪号。返回: 最新授权代次，确认从未签发时为 0。"""
    # 向签发方核对最新代次。仅凭 AI 库的记录推算，可能漏掉 Java 已签发但回执尚未到达的授权。
    try:
        return await state.business.authorization_state(run, authorization, trace_id)
    except JavaClientError as error:
        # 只有 Java 明确表示找不到这笔授权时，才有必要检查它是否从未签发。
        if error.status != 404 or error.code != "RESOURCE_NOT_FOUND":
            raise
        info = await state.store.authorization_info(run["run_id"])
        # 本地首授必须已明确失败，任务也没有拿到过授权、保存过依据或被 Worker 领取过。
        never_started = not (run["grant_generation"] or run["basis_hash"] or run["execution_epoch"])
        # 此前的续权也要逐条对上：没有待确认回执，且每次都是从零代申请并已明确失败。
        all_renewals_denied = not info["renewals"]
        for command in history:
            if command["kind"] != "REAUTHORIZE":
                continue
            if command["status"] != "FAILED" or command["expected_generation"] != 0:
                all_renewals_denied = False
                break
        if info["createStatus"] == "FAILED" and never_started and all_renewals_denied:
            return 0
        raise AppError("GRANT_STATE_UNKNOWN", "不能确认原授权，不能从零代重新签发", 409) from error


async def check_renewal_receipt(state, run, command, trace_id):
    """参数: 应用资源、本人任务及已发送的续权命令、追踪号。返回: 查回的续权结果或原等待状态。"""
    # 同一任务可能申请过多次续权，按申请编号查询才能确认具体是哪一次。暂时查无记录或
    # 通信结果不确定时保留命令，等待下次核对；其余错误交给调用方处理。
    try:
        grant = await state.business.lookup_grant(run["run_id"], trace_id, command["request_id"])
    except JavaClientError as error:
        if (
            error.status == 404
            and error.code == "RESOURCE_NOT_FOUND"
            or runs.grant_outcome_unknown(error)
        ):
            return run, command
        raise
    return await accept_renewal(state.store, run, command, grant)


async def accept_renewal(store, run, command, grant):
    """参数: 任务库、原任务、已登记续权及 Java 回执。返回: 更新后的任务和命令。"""
    try:
        # 即使收到时已经过期，也要保存实际签发的代次，库内据有效期决定是否回队。
        runs.validate_grant(run, grant, require_active=False)
        # 例如基于第 2 代申请，只接受第 3 代的回执，以免某次重复响应让任务用错授权。
        if grant["generation"] != command["expected_generation"] + 1:
            raise AppError("GRANT_SCOPE_MISMATCH", "回执代次与此次续权不符", 502)
    except AppError as error:
        # 无法归属于本申请的回执不能恢复执行。把失败原因记在这个申请编号上，方便客服核对。
        await store.finish_control(run["run_id"], command["request_id"], error_code=error.code)
        raise
    # 由数据库根据任务此刻的状态决定能否排队。如果等待签发期间已请求取消，保留授权供撤销。
    return await store.finish_control(run["run_id"], command["request_id"], grant=grant)


async def reinvestigate(state, run_id, body, authorization, company_id, trace_id):
    """参数: 原任务、命令号/原版本、可选新问题和本人登录。返回: 原任务和新任务号。"""
    # 1. 重新调查会重新读取案件，可能产生模型费用；先核对本人岗位、原任务归属和当前案件访问权。
    identity = await state.iam.current_identity(authorization, company_id, trace_id)
    original = await state.store.owned(run_id, identity)
    if original["profile"] == "MATERIAL_EXTRACT_V1":
        # 补交材料会改变原件和案件版本，必须显式提交新的材料输入，不能暗中沿用旧照片。
        raise AppError(
            "MATERIAL_INPUT_REQUIRED", "请重新选择当前案件版本和材料，创建新的材料核对", 409
        )
    await state.business.check_case_access(original, authorization, trace_id)
    # 2. 有新问题就用新问题，否则解密原问题。案件号取自原任务，避免把另一个案件挂进这次调查。
    if body.expectedVersion is None and (
        original["profile"] != "CASE_KNOWLEDGE_V1" or not body.question
    ):
        raise AppError("REQUEST_INVALID", "请提交原任务版本；知识工作台另开调查时需填写新问题", 422)
    question = body.question or state.store.decrypt(
        original["question_ciphertext"], f"{run_id}:question"
    )
    request = CreateRunRequest(
        requestId=body.requestId,
        caseId=original["case_id"],
        question=question,
        taskMode="CASE_KNOWLEDGE" if original["profile"] == "CASE_KNOWLEDGE_V1" else "CASE_BRIEF",
    )
    # 3. 按创建流程申请单案授权。以本次操作编号作为新任务的请求编号，重试只得到同一项新调查。
    # 同时传入原任务号和点击时所见的版本，由数据库检查原任务是否仍可重新调查并建立关联。
    created = await runs.create_run(
        state,
        request,
        authorization,
        company_id,
        trace_id,
        predecessor_run_id=run_id,
        expected_parent_version=body.expectedVersion,
    )
    # 4. 页面收到两个任务号：runId 用于查看原调查，resultRunId 用于跟踪新调查的进度。
    if original["profile"] == "CASE_KNOWLEDGE_V1":
        # 知识工作台根据 runId 跳转到新任务，predecessorRunId 用于回到本命令的原任务。
        return {
            **created,
            "resultRunId": created["runId"],
            "requestId": str(body.requestId),
            "commandStatus": "SUCCEEDED",
        }
    return {
        "runId": str(run_id),
        "resultRunId": created["runId"],
        "currentRun": created,
        "status": original["status"],
        "version": original["version"],
        "requestId": str(body.requestId),
        "commandStatus": "SUCCEEDED",
    }


async def latest_receipt(state, run_id, authorization, company_id, trace_id):
    """参数: 本人任务号、当前登录、公司和追踪号。返回: 最近一次控制命令的公开回执。"""
    # 先核对岗位、任务归属和案件访问权。操作回执可能含有后继调查的编号。
    identity = await state.iam.current_identity(authorization, company_id, trace_id)
    run = await state.store.owned(run_id, identity)
    await state.business.check_case_access(run, authorization, trace_id)
    history = await state.store.control_history(run_id)
    if not history:
        return {"runId": str(run_id), "hasReceipt": False}
    # 回执状态只说明这次命令是否办完；任务本身可能已经继续执行，两种状态分别展示。
    command = history[-1]
    return {
        "runId": str(run_id),
        "hasReceipt": True,
        "commandType": command["kind"],
        "requestId": str(command["request_id"]),
        "expectedVersion": command["expected_version"],
        "status": command["status"],
        "errorCode": command["error_code"],
        "resultRunId": str(command["result_run_id"]) if command["result_run_id"] else None,
    }


def control_result(run, command):
    """参数: 任务和持久化的控制命令。返回: 页面确认操作所需的任务号、命令号、状态与版本。"""
    # status 说的是整项调查，commandStatus 说的是这一次操作。例如撤权回执未到时，
    # 调查可以是 CANCEL_PENDING，取消命令的办理结果仍有待确认。
    if run["profile"] == "CASE_KNOWLEDGE_V1":
        return {
            "runId": str(run["run_id"]),
            "runStatus": run["status"],
            "toolProfile": run["profile"],
            "commandType": command["kind"],
            "expectedVersion": command["expected_version"],
            "requestId": str(command["request_id"]),
            "commandStatus": command["status"],
            "status": command["status"],
            "version": run["version"],
            "errorCode": command["error_code"],
        }
    return {
        "runId": str(run["run_id"]),
        "status": run["status"],
        "version": run["version"],
        "requestId": str(command["request_id"]),
        "commandStatus": command["status"],
        "errorCode": command["error_code"],
    }
