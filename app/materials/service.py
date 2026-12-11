"""材料主线：原子登记输入 → 分别确认双授权 → 原 Worker 识读 → 当前双域许可下查看。"""

from datetime import UTC, datetime
from uuid import uuid5

from app.errors import AppError
from app.graphs.case_brief import validate_tool_receipt
from app.materials import store as material_store
from app.materials.client import check_source, dated
from app.services.controls import available_controls, control_result
from app.services.runs import run_summary


async def create_run(state, body, authorization, company_id, trace_id):
    """参数: 应用资源、已校验原输入与当前本人登录。返回: 本人任务摘要；模型由原Worker领取。"""
    # 1. 两份 Java 授权各验自己的权限；IAM 先固定当前案件核查人，不接受页面指定员工或租户。
    identity = await state.iam.current_identity(authorization, company_id, trace_id)
    if not getattr(state, "materials_enabled", False):
        raise AppError("MATERIALS_DISABLED", "材料核对尚未启用", 503)
    form = body.model_dump(mode="json")
    # 2. 原输入与父任务同事务保存。相同请求重试先找原任务，不换材料、版本、模型或请求号。
    run, _ = await state.store.create(
        identity,
        body,
        state.vision_snapshot,
        trace_id,
        model_configured=state.vision_configured,
        material_input=form,
    )
    command = uuid5(run["run_id"], "grant-create")
    if run["status"] == "AUTHORIZING":
        await material_store.ensure_parts(
            state.store, run, command, {"MATERIAL": 0, "REFERENCE": 0}
        )
        run = await authorize_pair(state, run, command, authorization, allow_send=True)
    return {**run_summary(run), "controls": await available_controls(state.store, run)}


async def authorize_pair(
    state, run, command, authorization=None, *, allow_send=False, renewal=False
):
    """参数: 原任务和同一次双授权命令、可选本人登录。返回: 当前任务；每份回执先落盘再处理下一份。"""
    form = await material_store.load_input(state.store, run)
    rows = await material_store.parts(state.store, run, command)
    for part in rows:
        if part["status"] in {"SUCCEEDED", "FAILED"}:
            continue
        if part["status"] == "PENDING" and not allow_send:
            continue
        send = False
        try:
            send = allow_send and await material_store.begin_part(state.store, run, part)
            receipt = (
                await state.material_client.create(run, part, form, authorization)
                if send
                else await state.material_client.lookup(run, part, form)
            )
            # 一份到手就保存；另一边超时、失权或进程退出时也能撤销已经签发的这一份。
            await material_store.save_part(state.store, run, part, receipt)
        except AppError as error:
            uncertain = error.status >= 500
            await material_store.save_part(
                state.store, run, part, code=error.code, uncertain=uncertain or not send
            )
            if renewal:
                run, _ = await state.store.finish_control(
                    run["run_id"], command, error_code=error.code, uncertain=uncertain
                )
            else:
                run = await state.store.authorization_error(
                    run["run_id"], error.code, uncertain, http_status=error.status
                )
            return run
    rows = await material_store.parts(state.store, run, command)
    if len(rows) != 2 or any(part["status"] != "SUCCEEDED" for part in rows):
        return run
    try:
        grant = material_store.pair_grant(rows)
        for source in grant["materialScope"]["materials"]:
            check_source(source)
        old = await material_store.saved_material_basis(state.store, run)
        if old is not None and old != grant["basisHash"]:
            raise AppError("MATERIAL_BASIS_CHANGED", "续权不能更换原材料依据", 409)
    except AppError as error:
        if renewal:
            run, _ = await state.store.finish_control(run["run_id"], command, error_code=error.code)
            if error.code == "MATERIAL_BASIS_CHANGED":
                run = await state.store.mark_stale(run["run_id"])
        else:
            run = await state.store.authorization_error(
                run["run_id"], error.code, False, http_status=error.status
            )
        return run
    if renewal:
        run, _ = await state.store.finish_control(run["run_id"], command, grant=grant)
    else:
        run = await state.store.authorize(run["run_id"], grant)
    return run


async def read_reference(state, run):
    """参数: 原Worker持有执行权的材料任务。返回: 双域绑定与有出处的唯一可信型号/SN或明确不足。"""
    # 1. 取得两份已经分别保存的授权。参考单据走独立子任务，不能把组合摘要发送给 Java。
    binding = await material_store.load_binding(state.store, run)
    grant = binding["referenceGrant"]
    if min(dated(binding["materialGrant"]["expiresAt"]), dated(grant["expiresAt"])) <= datetime.now(
        UTC
    ):
        raise AppError("GRANT_EXPIRED", "材料或单据授权已到期", 403)
    receipts = {}
    for code in ("case-context", "delivery-chain"):
        operation = uuid5(run["run_id"], "material-reference:" + code)
        expected = None if code == "case-context" else run["basis_hash"]
        attempt, receipt = await state.store.start_call(
            run, "TOOL", "material-reference-" + code, operation, expected
        )
        if receipt is None:
            try:
                reference_basis = None if code == "case-context" else binding["referenceBasisHash"]
                receipt = await state.material_client.reference_tool(
                    run, grant, code, operation, reference_basis
                )
                validate_tool_receipt(receipt, reference_basis, code)
                if code == "case-context":
                    fixed = {
                        "materialBasisHash": binding["materialBasisHash"],
                        "referenceBasisHash": receipt["basisHash"],
                        "referenceReceipt": receipt,
                    }
                    composite = material_store.digest(
                        {
                            "materialBasis": fixed["materialBasisHash"],
                            "caseBasis": fixed["referenceBasisHash"],
                        }
                    )
                    fixed["compositeBasisHash"] = composite
                    # 原回执、引用、组合摘要和首份绑定在同一事务提交，恢复时不会混两版单据。
                    await state.store.save_tool_evidence(
                        run, attempt, receipt, storage_basis=composite, material_binding=fixed
                    )
                else:
                    check_delivery_subset(binding["referenceReceipt"], receipt)
                    await state.store.save_tool_evidence(
                        run, attempt, receipt, storage_basis=run["basis_hash"]
                    )
            except AppError as error:
                await state.store.fail_call(
                    run, "TOOL", attempt, error.code, error.status >= 500, status_code=error.status
                )
                raise
        receipts[code] = receipt
        binding = await material_store.load_binding(state.store, run)
        run["basis_hash"] = binding["compositeBasisHash"]
    # 2. 先验证双域仍当前，再按同记录同版本选择单据值；模型读出的SN从不参与全库查询。
    await validate_execution(state, run)
    binding["trustedExpected"] = trusted_expected(
        receipts["case-context"], receipts["delivery-chain"]
    )
    return binding


def check_delivery_subset(context, delivery):
    """参数: 已冻结完整快照和交付回执。返回: 无，交付字段必须来自同一快照且值和用途相同。"""
    originals = {(f["sourceKey"], f["sourceVersion"], f["fieldPath"]): f for f in context["facts"]}
    for fact in delivery["facts"]:
        key = (fact["sourceKey"], fact["sourceVersion"], fact["fieldPath"])
        if originals.get(key) != fact:
            raise AppError("MATERIAL_BASIS_CHANGED", "交付回执不属于已固定的单据快照", 409)


def trusted_expected(context, delivery):
    """参数: 同版完整单据与已查询的交付回执。返回: 带原始出处的唯一可信比较值或歧义/不足。"""
    facts = context["facts"]
    models = [f for f in facts if f["fieldPath"] == "purchase.modelCode"]
    devices = [f for f in facts if f["fieldPath"] == "device.serialNo"]
    namespaces = [f for f in facts if f["fieldPath"] == "device.snNamespace"]
    groups = {}
    for fact in delivery["facts"]:
        if fact["fieldPath"].startswith("delivery."):
            groups.setdefault((fact["sourceKey"], fact["sourceVersion"]), {})[fact["fieldPath"]] = (
                fact
            )
    current = [
        fields
        for fields in groups.values()
        if (
            type(fields.get("delivery.isCurrent", {}).get("value")) in {bool, int}
            and fields["delivery.isCurrent"]["value"] == 1
        )
    ]
    refs = models + devices + namespaces + [f for fields in current for f in fields.values()]
    if any(len(rows) > 1 for rows in (models, devices, namespaces, current)):
        return {"status": "AMBIGUOUS", "sourceRefs": refs, "reason": "存在多个批号、药品或当前交付"}
    if any(len(rows) != 1 for rows in (models, devices, namespaces, current)):
        return {"status": "UNAVAILABLE", "sourceRefs": refs, "reason": "缺少唯一完整的药品交付依据"}
    fields = current[0]
    required = (
        "delivery.serialNo",
        "delivery.snNamespace",
        "delivery.status",
        "delivery.deliveredAt",
    )
    if (
        any(key not in fields for key in required)
        or fields["delivery.status"]["value"] != "DELIVERED"
    ):
        return {
            "status": "UNAVAILABLE",
            "sourceRefs": refs,
            "reason": "当前交付未确认签收或字段缺失",
        }
    if not fields["delivery.deliveredAt"]["value"]:
        return {"status": "UNAVAILABLE", "sourceRefs": refs, "reason": "缺少实际签收时间"}
    dated(fields["delivery.deliveredAt"]["value"])
    if (
        devices[0]["sourceKey"] != namespaces[0]["sourceKey"]
        or devices[0]["sourceVersion"] != namespaces[0]["sourceVersion"]
        or devices[0]["value"] != fields["delivery.serialNo"]["value"]
        or namespaces[0]["value"] != fields["delivery.snNamespace"]["value"]
    ):
        return {"status": "AMBIGUOUS", "sourceRefs": refs, "reason": "药品记录与当前签收对象不一致"}
    if any(
        not isinstance(row["value"], str) or not row["value"].strip()
        for row in models + devices + namespaces
    ):
        raise AppError("MATERIAL_PROTOCOL_INVALID", "可信型号或SN字段格式错误", 502)
    return {
        "status": "AVAILABLE",
        "modelCode": models[0]["value"],
        "serialNumber": devices[0]["value"],
        "snNamespace": namespaces[0]["value"],
        "sourceRefs": refs,
        "reason": "唯一当前签收药品",
    }


async def validate_execution(state, run):
    """参数: 正在执行的原任务。返回: Java 对两份原依据均确认有效的时间。"""
    await material_store.check_execution(state.store, run)
    binding = await material_store.load_binding(state.store, run)
    if not binding.get("referenceBasisHash"):
        raise AppError("MATERIAL_BASIS_REQUIRED", "尚未固定原单据依据", 409)
    expected = material_store.digest(
        {"materialBasis": binding["materialBasisHash"], "caseBasis": binding["referenceBasisHash"]}
    )
    if expected != binding["compositeBasisHash"] or expected != run["basis_hash"]:
        raise AppError("MATERIAL_BASIS_CHANGED", "任务组合摘要与原双域依据不一致", 409)
    return await state.material_client.validate(run, binding)


async def read_source(state, run, source):
    """参数: 原执行任务和固定清单中的原件。返回: 已核对摘要的字节；短URL只在当前调用中使用。"""
    binding = await material_store.load_binding(state.store, run)
    if source not in binding["materialScope"]["materials"]:
        raise AppError("MATERIAL_SCOPE_MISMATCH", "原件不属于本次固定材料清单", 403)
    await validate_execution(state, run)
    permit = await state.material_client.read(run, binding, source)
    raw = await state.material_client.download(permit)
    await validate_execution(state, run)
    return raw


async def get_run(state, run_id, authorization, company_id, trace_id):
    """参数: 本人任务号及当前登录。返回: 安全元数据；只有双域此刻均允许才返回报告正文。"""
    identity = await state.iam.current_identity(authorization, company_id, trace_id)
    run = await state.store.owned(run_id, identity)
    require_material(run)
    if run["status"] == "AUTHORIZING":
        run = await authorize_pair(state, run, uuid5(run["run_id"], "grant-create"))
    run = await refresh_pending_command(state, run, trace_id)
    data = {
        **run_summary(run),
        "report": None,
        "result": None,
        "controls": await available_controls(state.store, run),
    }
    if run["status"] in {"CANCEL_PENDING", "CANCELLED", "STALE"} or not run["basis_hash"]:
        return data
    binding = await material_store.load_binding(state.store, run)
    try:
        await state.material_client.view(run, binding, authorization)
    except AppError as error:
        if error.code == "MATERIAL_BASIS_CHANGED":
            current = await state.store.mark_stale(run["run_id"])
            return {**data, **run_summary(current), "freshness": "STALE"}
        raise
    report = state.store.report(run)
    if report is not None and (
        report.get("basisHash") != run["basis_hash"]
        or run["basis_hash"] != binding["compositeBasisHash"]
    ):
        raise AppError("MATERIAL_REPORT_INVALID", "保存报告不属于本次固定双域依据", 409)
    return {**data, "report": report, "result": report, "freshness": "CURRENT"}


def require_material(run):
    """参数: 本人任务行。返回: 无，防止材料接口查看或控制其他类型任务。"""
    if run["profile"] != "MATERIAL_EXTRACT_V1":
        raise AppError("MATERIAL_RUN_NOT_FOUND", "这不是材料核对任务", 404)


async def get_page(state, run_id, page_id, authorization, company_id, trace_id):
    """参数: 本人任务、标准页号和当前登录。返回: 元数据与PNG；当前双域不许可时不读取页正文。"""
    data = await get_run(state, run_id, authorization, company_id, trace_id)
    if data.get("freshness") != "CURRENT" or data["status"] != "SUCCEEDED":
        raise AppError("MATERIAL_PAGE_UNAVAILABLE", "当前任务没有可展示的标准页", 409)
    identity = await state.iam.current_identity(authorization, company_id, trace_id)
    run = await state.store.owned(run_id, identity)
    pages = await material_store.load_pages(state.store, run)
    for page in pages:
        if page["pageId"] == str(page_id):
            return {
                "metadata": {k: v for k, v in page.items() if k != "png"},
                "content": page["png"],
            }
    raise AppError("MATERIAL_PAGE_NOT_FOUND", "原任务没有此标准页", 404)


async def get_steps(state, run_id, authorization, company_id, trace_id):
    """参数: 本人任务及当前登录。返回: 当前双域允许时的原调用时间线，不触发任何模型调用。"""
    data = await get_run(state, run_id, authorization, company_id, trace_id)
    data["steps"] = await state.store.steps(run_id) if data.get("freshness") == "CURRENT" else []
    return data


async def continue_run(state, run_id, body, authorization, company_id, trace_id):
    """参数: 本人原任务、稳定续权命令和当前登录。返回: 两份原范围续权的命令回执。"""
    identity = await state.iam.current_identity(authorization, company_id, trace_id)
    run = await state.store.owned(run_id, identity)
    require_material(run)
    history = await state.store.control_history(run_id)
    old = next((c for c in history if c["request_id"] == body.requestId), None)
    if old:
        if old["kind"] != "REAUTHORIZE" or old["expected_version"] != body.expectedVersion:
            raise AppError("IDEMPOTENCY_CONFLICT", "原控制编号对应其他操作", 409)
        if old["status"] not in {"PENDING", "UNKNOWN"}:
            return control_result(run, old)
        run = await authorize_pair(
            state, run, body.requestId, authorization, allow_send=True, renewal=True
        )
    else:
        # 两边各自从 Java 已提交的最新代次续权，不能把主材料代次误用到单据子任务。
        generations = {}
        for role in ("MATERIAL", "REFERENCE"):
            try:
                current = await state.material_client.state(run, role, authorization)
                generations[role] = current["latestGeneration"]
            except AppError as error:
                if error.code != "RESOURCE_NOT_FOUND":
                    raise
                generations[role] = 0
        run, _, _ = await state.store.begin_control(
            identity,
            run_id,
            "REAUTHORIZE",
            body.requestId,
            body.expectedVersion,
            generations["MATERIAL"],
        )
        await material_store.ensure_parts(state.store, run, body.requestId, generations)
        run = await authorize_pair(
            state, run, body.requestId, authorization, allow_send=True, renewal=True
        )
    commands = await state.store.control_history(run_id)
    return control_result(run, next(c for c in commands if c["request_id"] == body.requestId))


async def cancel_run(state, run_id, body, authorization, company_id, trace_id):
    """参数: 本人原任务、稳定取消命令及当前登录。返回: 逐份撤销后的真实进度，未核实不报已取消。"""
    identity = await state.iam.current_identity(authorization, company_id, trace_id)
    run = await state.store.owned(run_id, identity)
    require_material(run)
    run, command, _ = await state.store.begin_control(
        identity, run_id, "CANCEL", body.requestId, body.expectedVersion
    )
    run, command = await material_store.prepare_cancellation(state.store, run, command)
    await material_store.cancel_unissued_parts(state.store, run)
    # lookup并非历史档案。若原回执因过期查不到，只有当前本人查询最新授权状态才能取得撤销目标。
    for part in await material_store.parts(state.store, run):
        if part["receipt"] is None and part["status"] != "FAILED":
            try:
                target = await state.material_client.state(run, part["role"], authorization)
                await material_store.save_cancel_target(state.store, run, part, target)
            except AppError as error:
                if error.code == "RESOURCE_NOT_FOUND":
                    # 签发可能仍在另一请求中提交；此刻查不到不能证明从未签发，等待原分项回执。
                    continue
                elif error.status < 500:
                    raise
    run, command = await reconcile_cancellation(state, run, trace_id)
    return control_result(run, command)


async def reconcile_cancellation(state, run, trace_id):
    """参数: 已收回本地执行权的任务和追踪号。返回: 逐份撤销已保存授权后的任务及原取消回执。"""
    history = await state.store.control_history(run["run_id"])
    commands = [c for c in history if c["kind"] == "CANCEL"]
    if not commands:
        raise AppError("CONTROL_NOT_FOUND", "未登记材料取消命令", 404)
    command = commands[-1]
    if run["status"] == "CANCELLED":
        return run, command
    await material_store.cancel_unissued_parts(state.store, run)
    form = await material_store.load_input(state.store, run)
    for part in await material_store.parts(state.store, run):
        if part["revoked"] or part["status"] == "FAILED":
            continue
        try:
            receipt = part["receipt"]
            if receipt is None:
                receipt = await state.material_client.lookup(run, part, form)
                await material_store.save_part(state.store, run, part, receipt)
            await state.material_client.revoke(run, receipt)
            await material_store.mark_revoked(state.store, run, part)
        except AppError as error:
            # 一份超时不阻止撤另一份；未明分项继续阻止最终取消完成，后台不把过期lookup当成未签发。
            await material_store.record_revoke_error(state.store, run, part, error.code)
            continue
    return await material_store.complete_cancellation(state.store, run, command)


async def refresh_pending_command(state, run, trace_id):
    """参数: 本人任务及追踪号。返回: 查原命令后的当前状态；查询不发送新的签发或模型请求。"""
    if run["status"] == "CANCEL_PENDING":
        return (await reconcile_cancellation(state, run, trace_id))[0]
    for command in await state.store.control_history(run["run_id"]):
        if command["kind"] == "REAUTHORIZE" and command["status"] in {"PENDING", "UNKNOWN"}:
            run = await authorize_pair(state, run, command["request_id"], renewal=True)
    return run
