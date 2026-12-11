"""跟着同一笔核查读代码。

提交按钮 → 本文件 create_run，看到 QUEUED，说明客服已经可以拿着 runId 查进度。
后台领取 → app/worker.py 的 run_one → app/graphs/case_brief.py 的 investigate，取证并发布。
页面刷新 → 回到本文件 get_run，核对现在的权限和事实版本，再交付这份报告。
"""

from datetime import UTC, datetime
from uuid import UUID

from app.clients.java_http import JavaClientError, positive_id
from app.errors import AppError
from app.schemas.run import CreateRunRequest
from app.services import controls


async def create_run(
    state,
    body: CreateRunRequest,
    authorization,
    company_id,
    trace_id,
    *,
    predecessor_run_id=None,
    expected_parent_version=None,
):
    """受理一次客服核查。参数: state 提供数据库和 Java 客户端，body 是案件和问题，
    authorization 是登录令牌，company_id 是所选公司，trace_id 是追踪号。
    另开调查时可指定原任务和版本。
    返回: 任务摘要。
    """
    # 1. FastAPI 已检查问题长度和请求编号。这里还要确认案件号是 Java long 能表示的正整数；
    # 即使字符串都是数字，超出上限也无法对应 Java 案件，应该在登记任务之前报错。
    positive_id(body.caseId)
    # 2. 用登录令牌和所选公司请求 IAM，确认操作者在这家公司有案件核查权限。
    # 后续只按 IAM 确认的租户、公司、员工编号建任务，页面填入的公司编号本身不能证明归属。
    identity = await state.iam.current_identity(authorization, company_id, trace_id)
    # 3. 在本人范围内用 requestId 查重。相同内容重试时取回原任务；同一编号改了案件或问题则报冲突。
    # 首次提交通过模型配置等检查后，先在 PostgreSQL 登记等待授权的任务，取得稳定的 runId。
    run, first_submit = await state.store.create(
        identity,
        body,
        state.model_snapshot,
        trace_id,
        model_configured=state.model_configured,
        knowledge_enabled=getattr(state, "knowledge_io", None) is not None,
        predecessor_run_id=predecessor_run_id,
        expected_parent_version=expected_parent_version,
    )
    # 4. 岗位权限说明“能使用核查功能”，Business 签发的授权进一步限定“本任务能读取哪个案件”。
    # 首次提交用本人令牌申请；重复提交先按原任务核对回执，避免重复签发。
    grant = await request_case_grant(state, run, trace_id, authorization, first_submit)
    # 5. 核对回执签给的员工、案件、任务和有效期。确认有效才进入 QUEUED，允许 Worker 领取；
    # Java 超时而签发结果未知时，任务继续等待授权，避免在还没有读案资格时取证。
    run = await save_authorization(state.store, run, grant)
    # 6. 页面现在拿到任务号。模型调查由独立 Worker 继续，HTTP 不必等到报告完成。
    return run_summary(run)


async def get_run(state, run_id, authorization, company_id, trace_id):
    """打开任务和报告。参数: state 是应用资源，run_id 是任务号，其余为当前登录令牌、
    所选公司与追踪号。返回: 任务摘要和当前允许展示的报告，未出报告时 report 为空。
    """
    # 1. 刷新详情是一次新的查看请求。用当前登录取得租户、公司和员工，再在本人范围内找 runId；
    # 其他员工即使拿到这个编号，也无法打开这项调查。
    identity = await state.iam.current_identity(authorization, company_id, trace_id)
    run = await state.store.owned(run_id, identity)
    if run["profile"] == "MATERIAL_EXTRACT_V1":
        # 材料报告需要同时核对原件和参照事实，不能走只检查案件字段的查看分支。
        from app.materials import service as materials

        return await materials.get_run(state, run_id, authorization, company_id, trace_id)
    # 2. 创建时如果没有收到授权回执，这次刷新只查询原申请；已经排队的任务直接往下走。
    grant = await request_case_grant(state, run, trace_id)
    run = await save_authorization(state.store, run, grant)
    # 若客服上一次点过取消或续权，核对那次申请的办理结果，让页面展示此刻的进度。
    run = await controls.refresh_pending_command(state, run, trace_id)
    # 知识报告还引用了文档原文。先检查已发布版本和共享范围，再决定能否展示正文和控制按钮。
    if run["profile"] == "CASE_KNOWLEDGE_V1":
        data = await read_knowledge(state, run, authorization, trace_id, "report")
        if data["status"] != run["status"]:
            run = await state.store.owned(run_id, identity)
        data["controls"] = await controls.available_controls(state.store, run)
        return data
    # 3. 请 Business 根据本人的当前登录列出还能查看哪些字段，并比较调查时与此刻的事实摘要。
    # 客服岗位可能调整，退款状态也可能变化，创建时获得过授权不足以证明今天仍可展示。
    run, allowed = await current_view(state, run, authorization, trace_id)
    # 4. 返回任务摘要和按钮状态。整份报告用过的证据都必须仍可见；尚未保存案件依据时，
    # 页面只显示任务进度，步骤列表为空。
    data = run_summary(run)
    data["report"] = await visible_report(state.store, run, allowed)
    data["controls"] = await controls.available_controls(state.store, run)
    if run["basis_hash"] is None:
        data["steps"] = []
    return data


async def list_runs(state, page_no, page_size, agent_type, authorization, company_id, trace_id):
    """分页找回本人发起的任务。参数: state 是应用资源，page_no、page_size、agent_type
    是已校验的页码、每页数量与类型，其余为登录令牌、公司、追踪号。返回: 摘要分页。
    """
    # 1. 根据当前登录取得可信身份，浏览器不可以指定查询其他人的任务。
    identity = await state.iam.current_identity(authorization, company_id, trace_id)
    # 2. 数据库按本人范围分页，只取列表需要的摘要。
    rows, total = await state.store.list_owned(identity, page_no, page_size, agent_type)
    # 3. 页面只拿到记录和总数；点击具体报告时再核对案件查看许可。
    records = [run_summary(row) for row in rows]
    return {"records": records, "total": total, "pageNo": page_no, "pageSize": page_size}


async def get_steps(state, run_id, authorization, company_id, trace_id):
    """查看真实调用时间线。参数: state 是应用资源，run_id 是任务号，其余为登录令牌、
    公司和追踪号。返回: 任务摘要和 steps 列表，包含工具及模型的调用状态。
    """
    # 1. 查当前身份，只读取这名员工在当前公司发起的任务。
    identity = await state.iam.current_identity(authorization, company_id, trace_id)
    run = await state.store.owned(run_id, identity)
    if run["profile"] == "MATERIAL_EXTRACT_V1":
        from app.materials import service as materials

        return await materials.get_steps(state, run_id, authorization, company_id, trace_id)
    # 2. 创建时可能因响应超时没有记下授权。按原任务查回已签回执，避免把真实进度留在等待授权。
    grant = await request_case_grant(state, run, trace_id)
    run = await save_authorization(state.store, run, grant)
    if run["profile"] == "CASE_KNOWLEDGE_V1":
        return await read_knowledge(state, run, authorization, trace_id, "steps")
    # 3. 调用记录也能透露调查过什么。由 Business 核对本人当前查看范围和调查依据是否仍有效。
    run, allowed = await current_view(state, run, authorization, trace_id)
    # 4. 有可展示的依据才从调用记录读时间线；否则交给页面空列表。读取时间线不会再次执行工具或模型。
    data = run_summary(run)
    data["steps"] = [] if allowed is None else await state.store.steps(run_id)
    if allowed is None:
        data["report"] = None
    return data


async def get_evidence(state, run_id, evidence_id, authorization, company_id, trace_id):
    """打开报告中的一条引用。参数: state 是应用资源，run_id 和 evidence_id 为任务与证据编号，
    其余为登录令牌、公司和追踪号。返回: 当前允许的来源记录、字段和值，或依据已失效的状态。
    """
    # 1. 先核对当前员工，再找本人提交的原任务。
    identity = await state.iam.current_identity(authorization, company_id, trace_id)
    run = await state.store.owned(run_id, identity)
    if run["profile"] == "MATERIAL_EXTRACT_V1":
        # 材料候选的出处是固定原页，不让页面把页图编号冒充单据证据编号。
        raise AppError("MATERIAL_PAGE_REQUIRED", "请从材料核对报告打开候选的标准原页", 409)
    # 2. 如果首授仍未确认，就查原申请并保存可信回执。打开引用只做查询，不替员工签发授权。
    grant = await request_case_grant(state, run, trace_id)
    run = await save_authorization(state.store, run, grant)
    if run["profile"] == "CASE_KNOWLEDGE_V1":
        return await read_knowledge(state, run, authorization, trace_id, "evidence", evidence_id)
    # 3. 请 Business 核对查看范围和依据。如果退款等案件事实已变，返回 STALE 任务摘要，
    # 让页面撤下基于当时事实的报告，避免客服把过期证据当作此刻的办理依据。
    run, allowed = await current_view(state, run, authorization, trace_id)
    if run["status"] == "STALE":
        return run_summary(run)
    # 4. 只有点选的证据属于本任务、事实摘要一致、原字段现在仍允许查看，才读取正文。
    return await visible_evidence(state.store, run, allowed, evidence_id)


async def read_knowledge(state, run, authorization, trace_id, section, evidence_id=None):
    """参数: 本人任务、当前登录、追踪号及查看目标。返回: 按此刻的案件与知识权限过滤的结果。"""
    # 功能关闭时不能退回普通报告路径，否则会跳过文档发布状态和共享范围的核验。
    if getattr(state, "knowledge_io", None) is None:
        raise AppError("KNOWLEDGE_DISABLED", "知识问答尚未启用", 503)
    from app.knowledge.answer import view_knowledge

    return await view_knowledge(state, run, authorization, trace_id, section, evidence_id)


async def request_case_grant(state, run, trace_id, authorization=None, first_submit=False):
    """找回或申请原任务的单案授权。参数: state 提供 Java 和库，run 是任务，trace_id 是追踪号。
    authorization 只有 POST 提交时传入；first_submit 表示刚创建任务。返回: 回执或待核对的 None。
    """
    # 1. 只有首次授权尚未完成的任务需要进入这里。已排队、已结束或正在取消的任务保持当前进度。
    if run["status"] != "AUTHORIZING":
        return None
    run_id = run["run_id"]
    # 2. 重复 POST 和页面刷新都先查询原回执。Java 可能已签发，只是首次响应在途中丢失。
    # 明确查无记录且本次是带本人令牌的主动提交才允许补发；纯查询不会代替客服签发。
    if not first_submit:
        try:
            return await state.business.lookup_grant(run_id, trace_id)
        except JavaClientError as error:
            missing = error.status == 404 and error.code == "RESOURCE_NOT_FOUND"
            if grant_outcome_unknown(error):
                return None
            if not missing:
                await state.store.authorization_error(
                    run_id, error.code, uncertain=False, http_status=error.status
                )
                raise
            if authorization is None:
                return None

    # 3. 首次提交或明确缺回执的主动提交，按同一 runId 派生的命令编号申请。
    # 明确拒绝就记录失败原因；如果只是通信中断，仍有签发成功的可能，需要继续核对。
    try:
        return await state.business.create_grant(
            run_id,
            run["case_id"],
            run["company_id"],
            authorization,
            trace_id,
            profile=run["profile"],
        )
    except JavaClientError as error:
        if not grant_outcome_unknown(error):
            await state.store.authorization_error(
                run_id, error.code, uncertain=False, http_status=error.status
            )
            raise

    # 4. 立刻按原编号查一次。如果仍未查到或通信不确定，返回 None 让任务等待下次核对。
    try:
        return await state.business.lookup_grant(run_id, trace_id)
    except JavaClientError as error:
        missing = error.status == 404 and error.code == "RESOURCE_NOT_FOUND"
        if missing or grant_outcome_unknown(error):
            return None
        await state.store.authorization_error(
            run_id, error.code, uncertain=False, http_status=error.status
        )
        raise


def grant_outcome_unknown(error: JavaClientError) -> bool:
    """区分通信故障和已收到的无效回执。参数: error 为 Java 客户端异常。返回: 是否仍需查回执。"""
    # 格式非法或签给了别的任务，是已经发现的回执问题。限流、请求超时和其他服务端错误，
    # 都无法单凭这个响应确认是否已经签发，因此留下原申请供查询。
    if error.code in {"BUSINESS_PROTOCOL_INVALID", "GRANT_SCOPE_MISMATCH"}:
        return False
    return error.status >= 500 or error.status in (408, 429)


async def save_authorization(store, run, grant):
    """把验证合格的授权和排队状态一起保存。参数: store 为任务库，run 是原任务，grant 是回执。
    返回: 最新任务；仍收不到回执则保留待授权状态，不让 Worker 提前执行。
    """
    # 1. 只处理正在等待首次授权的任务。已经前进到其他阶段时，刷新不能把状态倒回授权流程。
    if run["status"] != "AUTHORIZING":
        return run
    run_id = run["run_id"]
    if grant is None:
        # 2. 未取得回执，记录 AUTHORIZATION_PENDING 供下次查询。相同等待原因无需每次刷新都重写。
        if run.get("last_error_code") == "AUTHORIZATION_PENDING":
            return run
        return await store.authorization_error(run_id, "AUTHORIZATION_PENDING", uncertain=True)

    # 3. 拿到回执后，先逐项核对归属、代次和期限。不合格就登记真实错误，让客服知道卡在哪里。
    try:
        validate_grant(run, grant)
    except AppError as error:
        await store.authorization_error(
            run_id, error.code, uncertain=False, http_status=error.status
        )
        raise
    # 4. 在同一事务中保存授权和任务状态。如果这段时间有人取消，授权仅登记供撤销，不再入队。
    return await store.authorize(run_id, grant)


def validate_grant(run, grant, *, require_active=True):
    """参数: 原任务、Java 回执、是否需要当前有效的执行权。返回: 无，范围与期限已核对。"""
    run_id = run["run_id"]
    # 1. 将 Java 回执逐项对照本地任务。员工、租户、公司、案件、任务或工具范围任一项对不上，
    # 就有可能使用其他调查的许可，必须中止。
    expected = {
        "runId": str(run_id),
        "caseId": run["case_id"],
        "actorId": run["actor_id"],
        "companyId": run["company_id"],
        "tenantId": run["tenant_id"],
        "toolProfile": run["profile"],
    }
    if not isinstance(grant, dict):
        raise AppError("GRANT_RESPONSE_INVALID", "授权回执内容不完整", 502)
    for name, value in expected.items():
        if str(grant.get(name)) != str(value):
            raise AppError("GRANT_SCOPE_MISMATCH", "授权归属或工具范围与本次核查不一致", 502)
    # 2. grantId 要能标识一张授权，generation 是从 1 开始的签发代次。
    # 到期时间必须带时区，才能与当前时间可靠比较；无法识别的编号或期限不能用于办案。
    try:
        UUID(str(grant["grantId"]))
        expires_at = datetime.fromisoformat(grant["expiresAt"])
    except (KeyError, ValueError, TypeError) as error:
        raise AppError("GRANT_RESPONSE_INVALID", "授权编号或到期时间无效", 502) from error
    if (
        expires_at.tzinfo is None
        or type(grant.get("generation")) is not int
        or grant["generation"] < 1
    ):
        raise AppError("GRANT_RESPONSE_INVALID", "授权缺少时区或有效的授权代次", 502)
    # 3. 准备开始取证，要求授权处于 ACTIVE 且尚未到期。仅核对签发历史或办理撤权时，
    # 也需要认领已过期的回执，这时调用方会传 require_active=False，前面的归属检查照常执行。
    if require_active and (grant.get("status") != "ACTIVE" or expires_at <= datetime.now(UTC)):
        raise AppError("GRANT_EXPIRED", "案件执行授权已失效，请本人续权后继续", 401)


async def current_view(state, run, authorization, trace_id):
    """核对当前查看权、案件依据和字段白名单。参数: state 为应用资源，run 为原任务，其余为
    查看人的登录令牌与追踪号。返回: 最新任务、可读的 (来源,字段) 集合；None 表示暂不展示内容。
    """
    # 1. 尚未取得本案授权，或调查已经开始取消，页面只展示任务本身，不交付案件内容。
    if run["grant_ciphertext"] is None or run["status"] in ("CANCEL_PENDING", "CANCELLED"):
        return run, None
    permission = await state.business.view(
        run["run_id"], run["case_id"], run["company_id"], authorization, run["basis_hash"], trace_id
    )
    # 2. 打开报告用的是客服现在的查看权。把 Business 回执中的租户、公司、员工、案件和任务
    # 都与本次调查对齐，避免将同公司另一案件的查看许可用于眼前这份报告。
    expected = {
        "tenantId": run["tenant_id"],
        "companyId": run["company_id"],
        "actorId": run["actor_id"],
        "caseId": run["case_id"],
        "runId": str(run["run_id"]),
    }
    for name, value in expected.items():
        if str(permission.get(name)) != str(value):
            raise AppError("VIEW_SCOPE_MISMATCH", "查看许可与原任务归属不一致", 502)

    # 3. 首次取证尚未形成摘要时，没有可比对的依据。已标记过期的调查也不会因刷新而恢复。
    if run["basis_hash"] is None or run["status"] == "STALE":
        return run, None
    freshness = permission.get("freshness")
    current_basis = permission.get("basisHash")
    if freshness not in ("CURRENT", "STALE") or not isinstance(current_basis, str):
        raise AppError("VIEW_RESPONSE_INVALID", "查看回执缺少明确的依据核对结果", 502)
    # Java 明确指出事实已变，或两次摘要不一致，任一条件都足以停止展示本次调查的内容。
    if freshness == "STALE" or current_basis != run["basis_hash"]:
        stale = await state.store.mark_stale(run["run_id"])
        return stale, None
    # 4. 按“来源记录 + 原始字段”建立允许查看的清单。即使都是同一笔退款，能看状态也不代表能看金额。
    allowed = set()
    fields = permission.get("allowedFields")
    if not isinstance(fields, list):
        raise AppError("VIEW_RESPONSE_INVALID", "查看回执缺少字段许可清单", 502)
    for field in fields:
        if not isinstance(field, dict):
            raise AppError("VIEW_RESPONSE_INVALID", "字段许可记录格式不正确", 502)
        source, path = field.get("sourceKey"), field.get("fieldPath")
        if not isinstance(source, str) or not source or not isinstance(path, str) or not path:
            raise AppError("VIEW_RESPONSE_INVALID", "字段许可未指明来源和字段", 502)
        allowed.add((source, path))
    return run, allowed


async def visible_report(store, run, allowed):
    """核对整份报告的可见性。参数: store 为任务库，run 为任务，allowed 为当前字段白名单。
    返回: 经核验的报告；尚未发布或原依据失效时返回 None。
    """
    # 1. 只在已成功发布、且具备当前查看依据时解密报告。缺少输入证据编号就无法核实可见范围。
    if run["status"] != "SUCCEEDED" or allowed is None:
        return None
    report = store.report(run)
    if not isinstance(report, dict) or not report.get("sourceEvidenceIds"):
        raise AppError("REPORT_INVALID", "已发布的报告缺少证据清单，无法确认查看范围", 502)
    # 2. 汇总必须能看的证据编号：包括送给模型的所有事实，以及各条结论和建议显式标注的引用。
    # 摘要里也可能概括某个字段，只检查页面上能点击的引用会漏掉这部分内容。
    needed = set(report["sourceEvidenceIds"])
    for statement in report["observations"] + report["nextActions"]:
        needed.update(statement["evidenceIds"])
    # 3. 查证据索引，每找到一条属于原依据、且其来源和字段仍允许查看的证据，就划掉该编号。
    # 最后仍有未划掉的编号，说明整篇报告可能泄露当前不可见的内容，要拒绝展示。
    for fact in await store.evidence_index(run["run_id"]):
        if (
            fact["basisHash"] == run["basis_hash"]
            and (fact["sourceKey"], fact["fieldPath"]) in allowed
        ):
            needed.discard(fact["evidenceId"])
    if needed:
        raise AppError("REPORT_SCOPE_CHANGED", "报告依赖了当前不可见的字段，请重新核查", 403)
    # 这份内部清单仅供访问检查，页面上的引用由 observations 和 nextActions 给出。
    return {key: value for key, value in report.items() if key != "sourceEvidenceIds"}


async def visible_evidence(store, run, allowed, evidence_id):
    """取得单条可见事实。参数: store 为任务库，run 为任务，allowed 为字段白名单，
    evidence_id 为页面点选的证据编号。返回: 该事实的来源、版本、字段和值。
    """
    if allowed:
        # 先用不含正文的索引确认客服点的是本任务的哪条证据，并核对案件依据摘要。
        # 再将它的“来源记录 + 原始字段”与当前查看清单核对，全部符合才读取并解密这一条事实。
        for fact in await store.evidence_index(run["run_id"]):
            if fact["evidenceId"] != str(evidence_id) or fact["basisHash"] != run["basis_hash"]:
                continue
            if (fact["sourceKey"], fact["fieldPath"]) in allowed:
                records = await store.evidence(run["run_id"], evidence_id)
                if records:
                    return records[0]
    # 对方从这个错误看不出编号是不存在，还是属于其他案件或受限字段。
    raise AppError("EVIDENCE_NOT_FOUND", "当前范围没有这条可见证据", 404)


def run_summary(run: dict) -> dict:
    """生成工作台的公开任务摘要。参数: run 是数据库任务行。返回: 任务状态、调用统计与时间。"""
    # 列表、详情和操作回执共用这组公开字段。页面用 version 表示当前看到的任务版本，
    # 下次取消或续权时带回来，就能发现两次操作之间是否已有其他变化。
    data = {
        "runId": str(run["run_id"]),
        "caseId": run["case_id"],
        "agentType": run["agent_type"],
        "toolProfile": run["profile"],
        "taskMode": {
            "CASE_BRIEF_V1": "CASE_BRIEF",
            "CASE_KNOWLEDGE_V1": "CASE_KNOWLEDGE",
            "MATERIAL_EXTRACT_V1": "MATERIAL_EXTRACT",
        }[run["profile"]],
        "outcomeCode": run["last_error_code"],
        "grantGeneration": run.get("grant_generation", 0),
        "nextAttemptAt": run["cleanup_after"].isoformat() if run.get("cleanup_after") else None,
        "status": run["status"],
        "version": run["version"],
        "errorCode": run["last_error_code"],
        "modelSource": run["model_config"]["provider"].upper(),
        "modelCalls": run["model_call_count"],
        "toolCalls": run["tool_call_count"],
        "usedTokens": run["used_tokens"],
        "reservedTokens": run["reserved_tokens"],
        "createdAt": run["created_at"].isoformat(),
    }
    # 总耗时含已经结算的时间与本次领取后经过的时间，页面刷新时便能看到实际进度。
    elapsed = run.get("active_ms", 0)
    if run.get("active_started_at"):
        elapsed += max(
            0, int((datetime.now(UTC) - run["active_started_at"]).total_seconds() * 1000)
        )
    data["budget"] = {
        "modelAttempts": run["model_call_count"],
        "modelAttemptLimit": run.get("max_model_calls"),
        "toolAttempts": run["tool_call_count"],
        "settledTokens": run["used_tokens"],
        "reservedTokens": run["reserved_tokens"],
        "activeElapsedMs": elapsed,
        "activeLimitMs": run.get("max_active_ms"),
        "resumeDeadline": None,
    }
    committed = None
    if run.get("report_observed_at"):
        committed = "报告已发布"
    elif run.get("basis_hash"):
        committed = "已读取案件依据"
    data["recovery"] = {
        "committedNode": committed,
        "checkpointRevision": None,
        "businessStateChangedByRun": False,
    }
    # 另开调查时提供原任务号以便回溯。依据已变化时附上重新核查的提示，提醒客服重新取证。
    if run.get("predecessor_run_id"):
        data["predecessorRunId"] = str(run["predecessor_run_id"])
    if run["status"] == "STALE":
        data["message"] = "案件事实已变化，请重新核查"
    return data
