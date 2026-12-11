"""人工底稿入口：本人识读与售后操作权 → 已提交回执 → 当前材料查看 → 短事务追加。"""

from copy import deepcopy
from uuid import UUID

from app.errors import AppError
from app.materials import service as materials
from app.review import rules
from app.review import store as reviews

SAFE_FIELDS = (
    "workbookId",
    "workbookVersion",
    "status",
    "caseId",
    "rootRunId",
    "currentRunId",
    "createdAt",
    "updatedAt",
)


async def open_workbook(state, run_id, body, authorization, company_id, trace_id):
    """参数: 应用资源、起始材料任务、请求字典及本人登录。返回: 新建或重放的安全底稿回执。"""
    # 1. 先确认当前员工的案件识读资格，页面不能填写另一个客服的身份。
    identity = await state.iam.current_identity(authorization, company_id, trace_id)
    # 2. 人工写入另需售后操作权；两份许可必须属于同一租户、公司和员工，才可查写回执。
    operator = await state.iam.current_operator(authorization, company_id, trace_id)
    if any(operator[key] != identity[key] for key in ("tenantId", "companyId", "actorId")):
        raise AppError("IAM_IDENTITY_CHANGED", "两次权限核验的身份不一致，请重新登录后办理", 403)
    request_id = reviews.uuid_text(body.get("requestId"))
    # 3. 已有办理资格后先查已提交回执；原材料后来过期或底稿已推进，都不丢失原成功结果。
    old = await reviews.find_open_receipt(state.store, identity, run_id, request_id)
    if old is not None:
        return old
    # 4. 新开底稿必须取得当前双域允许展示的成功材料报告，再读取同本人任务身份。
    data = await materials.get_run(state, run_id, authorization, company_id, trace_id)
    require_current_report(data)
    run = await state.store.owned(run_id, identity)
    run = {**run, "result": data["report"]}
    # 5. 原Store的连接和密钥保存头与第一版；不会创建新task，也不改变原机器结果。
    return await reviews.open_workbook(state.store, identity, run, request_id)


async def get_workbook(state, workbook_id, authorization, company_id, trace_id):
    """参数: 应用资源、底稿号和当前本人登录。返回: 安全元信息及当前仍允许展示的人工解释。"""
    # 1. 先按本人归属读取内部底稿；解密不代表已经获得对外返回正文的许可。
    identity = await state.iam.current_identity(authorization, company_id, trace_id)
    workbook = await reviews.get_workbook(state.store, identity, workbook_id)
    data = await materials.get_run(
        state, UUID(workbook["currentRunId"]), authorization, company_id, trace_id
    )
    safe = safe_workbook(workbook)
    # 2. 旧来源失效时只显示安全元信息，仍可用新的成功材料任务执行关联动作。
    if data.get("freshness") != "CURRENT" or data.get("status") != "SUCCEEDED":
        _, drafts, run_history = filtered_history(workbook, set())
        return {
            **safe,
            "freshness": data.get("freshness", data["status"]),
            "currentReport": None,
            "currentReviews": [],
            "history": [],
            "drafts": drafts,
            "runHistory": run_history,
            "comparisons": [],
            "effectiveCandidates": [],
            "pendingCandidateIds": [],
            "canFinish": False,
            "canAttach": workbook["status"] == "WAITING_MATERIAL"
            and (data.get("freshness") == "STALE" or data["status"] == "STALE"),
        }
    # 3. 当前轮只派生人工解释，机器结果原样交付；旧轮的每一段正文另验它自己的材料查看权。
    report = data["report"]
    view = rules.build_view(workbook, report)
    visible = {workbook["currentRunId"]}
    for item in workbook["runHistory"]:
        run_id = item["runId"]
        if run_id in visible:
            continue
        try:
            old = await materials.get_run(state, UUID(run_id), authorization, company_id, trace_id)
        except AppError as error:
            if error.status not in (403, 404):
                raise
            # 已失去旧轮查看权是可以处理的情况：只保留关联元信息，绝不返回旧正文。
            continue
        if old.get("freshness") == "CURRENT" and old.get("status") == "SUCCEEDED":
            visible.add(run_id)
    # 4. 历史理由、旧机器值和旧补件要求都按所属轮次过滤，不能借新轮许可泄露旧轮。
    history, drafts, run_history = filtered_history(workbook, visible)
    return {
        **safe,
        "freshness": "CURRENT",
        "currentReport": deepcopy(report),
        "currentReviews": view["currentReviews"],
        "history": history,
        "drafts": drafts,
        "runHistory": run_history,
        "comparisons": view["humanComparisons"],
        "effectiveCandidates": view["effectiveCandidates"],
        "pendingCandidateIds": view["pendingCandidateIds"],
        "canFinish": view["canFinish"],
        "canAttach": workbook["status"] == "WAITING_MATERIAL",
        "handoff": deepcopy(workbook.get("handoff")),
    }


async def change_workbook(state, workbook_id, action, body, authorization, company_id, trace_id):
    """参数: 应用资源、底稿、路由动作、请求字典和本人登录。返回: 成功提交或重放的安全回执。"""
    # 1. 当前本人必须先有案件识读资格；创建底稿时的旧权限不能代替今天的核验。
    identity = await state.iam.current_identity(authorization, company_id, trace_id)
    # 2. 每次人工动作及写回执重放都另验售后操作权，两份许可的身份三元组必须相同。
    operator = await state.iam.current_operator(authorization, company_id, trace_id)
    if any(operator[key] != identity[key] for key in ("tenantId", "companyId", "actorId")):
        raise AppError("IAM_IDENTITY_CHANGED", "两次权限核验的身份不一致，请重新登录后办理", 403)
    # 3. 有办理资格后先查已提交动作，再验旧版本和旧来源，避免丢失原成功回执。
    old = await reviews.find_receipt(state.store, identity, workbook_id, action, body)
    if old is not None:
        return old
    workbook = await reviews.get_workbook(state.store, identity, workbook_id)
    # 4. 在事务外复验当前来源。关联补件允许旧轮STALE，其余动作必须有当前成功报告。
    current = await materials.get_run(
        state, UUID(workbook["currentRunId"]), authorization, company_id, trace_id
    )
    new_run = None
    if action == "attach":
        if current.get("status") != "STALE" and current.get("freshness") != "STALE":
            require_current_report(current)
        new_id = UUID(reviews.uuid_text(body.get("newRunId")))
        data = await materials.get_run(state, new_id, authorization, company_id, trace_id)
        require_current_report(data)
        new_run = {**await state.store.owned(new_id, identity), "result": data["report"]}
    else:
        require_current_report(current)
    # 5. 事务只锁本底稿、核对expectedVersion、追加密文及推进头，不在锁内调用外部服务。
    return await reviews.apply_change(
        state.store, identity, workbook_id, action, body, current.get("report"), new_run
    )


def require_current_report(data):
    """参数: 材料服务当前查看结果。返回: 无；未完成、过期或无正文均不能新办人工意见。"""
    if (
        data.get("status") != "SUCCEEDED"
        or data.get("freshness") != "CURRENT"
        or not isinstance(data.get("report"), dict)
    ):
        raise AppError("MATERIAL_REPORT_UNAVAILABLE", "当前没有可办理的成功材料报告", 409)


def safe_workbook(workbook):
    """参数: 内部底稿状态。返回: 固定白名单元信息，不包含值、出处、理由或草稿。"""
    return {field: workbook[field] for field in SAFE_FIELDS}


def filtered_history(workbook, visible):
    """参数: 内部底稿和当前逐轮核验可见的任务集合。返回: 经范围过滤的人工、草稿与轮次历史。"""
    history = [deepcopy(note) for note in workbook["reviews"] if note["sourceRunId"] in visible]
    drafts = []
    for draft in workbook["drafts"]:
        required = {draft["sourceRunId"]}
        if draft.get("receivedRunId"):
            required.add(draft["receivedRunId"])
        if required.issubset(visible):
            drafts.append({**deepcopy(draft), "visible": True})
        else:
            drafts.append(
                {
                    key: draft[key]
                    for key in ("draftId", "sourceRunId", "status", "receivedRunId")
                    if key in draft
                }
                | {"visible": False}
            )
    run_history = []
    for item in workbook["runHistory"]:
        required = {item["runId"]}
        if item["previousRunId"] is not None:
            required.add(item["previousRunId"])
        if required.issubset(visible):
            run_history.append({**deepcopy(item), "visible": True})
        else:
            run_history.append(
                {key: item[key] for key in ("runId", "previousRunId", "at")} | {"visible": False}
            )
    return history, drafts, run_history
