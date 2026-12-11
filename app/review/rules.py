"""人工复核的纯业务规则：追加判断、登记草稿、关联新轮和形成交接候选。"""

from copy import deepcopy
from typing import TypedDict
from uuid import uuid4

from app.errors import AppError

FIELDS = ("modelCode", "serialNumber")


class ReviewViewState(TypedDict):
    """人工解释三个步骤使用的工作纸；没有模型调用，也不持有数据库连接。"""

    workbook: dict
    material: dict
    effective: list
    latest: list
    pending: list
    comparisons: list
    view: dict


def initial_state(workbook_id, run, at):
    """参数: 服务器工作单编号、已完成材料任务、服务器时刻。返回: 第一版人工工作单。"""
    # 1. 工作单只承接确实完成的材料任务；身份和案件均来自服务端任务行。
    if not isinstance(run, dict) or run.get("status") != "SUCCEEDED":
        raise AppError("RUN_NOT_READY", "只能复核已经完成的材料任务", 409)
    for key in ("run_id", "case_id", "tenant_id", "company_id", "actor_id"):
        if run.get(key) is None or not str(run[key]).strip():
            raise AppError("RUN_INVALID", "服务端任务缺少案件或所属身份", 409)
    if run.get("profile") != "MATERIAL_EXTRACT_V1":
        raise AppError("SOURCE_INVALID", "材料任务来源不合法", 409)
    validate_report(run.get("result"))
    # 2. 初始状态不复制一份可修改的机器报告；报告仍由原任务负责保存。
    state = {
        "workbookId": str(workbook_id),
        "rootRunId": str(run["run_id"]),
        "caseId": str(run["case_id"]),
        "currentRunId": str(run["run_id"]),
        "currentPages": [
            {key: page[key] for key in ("materialId", "sourceHash", "pageId", "pageHash", "pageNo")}
            for page in run["result"]["pages"]
        ],
        "owner": {
            "tenantId": str(run["tenant_id"]),
            "companyId": str(run["company_id"]),
            "actorId": str(run["actor_id"]),
        },
        "workbookVersion": 1,
        "status": "REVIEWING",
        "runHistory": [
            {
                "runId": str(run["run_id"]),
                "previousRunId": None,
                "reason": "依据已完成的材料任务开始人工复核",
                "at": at,
            }
        ],
        "reviews": [],
        "drafts": [],
    }
    return state


def apply_action(state, action, body, report, actor_id, at, new_run=None):
    """参数: 原工作单、命令及正文、当前报告、可信人员、时刻、可选新任务。返回: 新版本副本。"""
    # 1. 只在副本上办事；失败不会改变调用方持有的工作单、候选或任何任务记录。
    updated = deepcopy(state)
    if not isinstance(body, dict) or action not in ("review", "draft", "attach", "finish"):
        raise AppError("ACTION_INVALID", "请选择人工判断、补件草稿、关联补件或完成复核", 409)
    if updated.get("status") not in ("REVIEWING", "WAITING_MATERIAL"):
        raise AppError("WORKBOOK_FINISHED", "本工作单已完成，请建立新的复核工作单", 409)
    if str(actor_id) != updated.get("owner", {}).get("actorId"):
        raise AppError("WORKBOOK_NOT_FOUND", "当前人员不能修改这份复核工作单", 409)
    if "expectedVersion" in body and (
        type(body["expectedVersion"]) is not int
        or body["expectedVersion"] != updated["workbookVersion"]
    ):
        raise AppError("WORKBOOK_VERSION_CHANGED", "工作单已经变化，请刷新后重新核对", 409)
    forbidden = {"source", "actorId", "field", "pageId", "pageHash", "sourceHash", "currentRunId"}
    if forbidden.intersection(body):
        raise AppError("SOURCE_FIELD_FORBIDDEN", "人员和候选出处只能由服务器确定", 409)
    # 关联新轮时旧报告可能已经失效；只用工作单内固定页摘要与服务端新报告比较。
    view = None if action == "attach" else build_view(updated, report)

    # 2. 一个命令只办一件事；四个普通函数分别展开判断、草稿、补交和完成。
    if action == "review":
        review_candidate(updated, body, report, actor_id, at)
    elif action == "draft":
        create_supplement_draft(updated, body, view, actor_id, at)
    elif action == "attach":
        attach_new_round(updated, body, new_run, actor_id, at)
    else:
        finish_workbook(updated, body, view, actor_id, at)
    # 3. 存储层将在短事务中保存这一版和命令回执；这里不写数据库。
    updated["workbookVersion"] += 1
    return updated


def review_candidate(updated, body, report, actor_id, at):
    """参数: 工作单副本、人工命令、当前报告、可信人员和时刻。返回: 无；追加一个候选的判断。"""
    # 1. 引用本轮固定候选，页面不能重写字段或原件出处。
    candidate = None
    for item in report["candidates"]:
        if item["candidateId"] == body.get("candidateId"):
            candidate = item
    if candidate is None:
        raise AppError("CANDIDATE_NOT_FOUND", "本轮报告没有这个候选", 409)
    decision = body.get("decision")
    if decision not in ("CONFIRM_VALUE", "KEEP_UNKNOWN", "WITHDRAW"):
        raise AppError("REVIEW_DECISION_INVALID", "人工判断类型不合法", 409)
    reason = body.get("reason")
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 1000:
        raise AppError("REASON_REQUIRED", "请填写一至一千字的核图依据和理由", 409)
    # 2. 更正和撤销都必须基于当前最新人工记录，不能跳过别人的新判断。
    previous = None
    for note in updated["reviews"]:
        if (
            note["sourceRunId"] == updated["currentRunId"]
            and note["candidateId"] == candidate["candidateId"]
        ):
            previous = note
    previous_id = previous["reviewId"] if previous else None
    if "expectedPreviousReviewId" not in body or body["expectedPreviousReviewId"] != previous_id:
        raise AppError("PREVIOUS_REVIEW_CHANGED", "人工判断已变化，请刷新当前候选的历史", 409)
    if decision == "WITHDRAW" and (previous is None or previous["decision"] == "WITHDRAW"):
        raise AppError("REVIEW_NOT_ACTIVE", "当前没有可以撤销的人工判断", 409)
    # 3. 确认才保存人工读法；未知和撤销不能夹带一个貌似确定的值。
    value = body.get("value")
    if decision == "CONFIRM_VALUE":
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 200:
            raise AppError("REVIEW_VALUE_REQUIRED", "确认时必须填写一至二百字的原件读法", 409)
        value = value.strip()
    elif value is not None:
        raise AppError("REVIEW_VALUE_FORBIDDEN", "保留未知或撤销时不能夹带确认值", 409)
    # 4. 只追加带身份和原件出处的新记录，机器候选保持原样。
    provenance = deepcopy(candidate)
    updated["reviews"].append(
        {
            "reviewId": str(uuid4()),
            "candidateId": candidate["candidateId"],
            "decision": decision,
            "value": value,
            "reason": reason.strip(),
            "actorId": str(actor_id),
            "at": at,
            "sourceRunId": updated["currentRunId"],
            "previousReviewId": previous_id,
            "provenance": provenance,
        }
    )


def create_supplement_draft(updated, body, view, actor_id, at):
    """参数: 工作单副本、补件要求、当前视图、可信人员和时刻。返回: 无；登记一份待补草稿。"""
    # 1. 草稿由客服明确确认原因和要求；没有人工判断时也可先要求补充清晰资料。
    reason, instruction = body.get("reason"), body.get("instruction")
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 1000:
        raise AppError("REASON_REQUIRED", "补件原因应为一至一千字", 409)
    if not isinstance(instruction, str) or not 1 <= len(instruction.strip()) <= 1000:
        raise AppError("INSTRUCTION_REQUIRED", "请用一至一千字说明客户应怎样补交", 409)
    # 2. 一次只保留一份待补草稿；已经人工核对一致时不能无故再要求客户补件。
    if any(item["status"] == "OPEN" for item in updated["drafts"]):
        raise AppError("DRAFT_ALREADY_OPEN", "已有待补草稿，请先处理原草稿", 409)
    if not view["pendingCandidateIds"] and all(
        item["status"] == "MATCH" for item in view["humanComparisons"]
    ):
        raise AppError("SUPPLEMENT_NOT_NEEDED", "当前人工核对已一致，没有需要补充的未决项", 409)
    # 3. 保存草稿和待补状态，这不等于 Java 已建立正式补件单或已经发送通知。
    updated["drafts"].append(
        {
            "draftId": str(uuid4()),
            "sourceRunId": updated["currentRunId"],
            "status": "OPEN",
            "reason": reason.strip(),
            "instruction": instruction.strip(),
            "actorId": str(actor_id),
            "at": at,
        }
    )
    updated["status"] = "WAITING_MATERIAL"


def attach_new_round(updated, body, new_run, actor_id, at):
    """参数: 工作单副本、关联命令、服务端新任务、可信人员和时刻。返回: 无；保留旧轮并关联新轮。"""
    # 1. 只关联同案同本人已完成的新材料任务，不调用模型或重新排队旧任务。
    draft = None
    for item in updated["drafts"]:
        if item["draftId"] == body.get("draftId") and item["status"] == "OPEN":
            draft = item
    if draft is None or draft["sourceRunId"] != updated["currentRunId"]:
        raise AppError("DRAFT_NOT_OPEN", "本轮没有这份待补草稿", 409)
    reason = body.get("selectionReason")
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 1000:
        raise AppError("SELECTION_REASON_REQUIRED", "请用一至一千字解释新一轮材料选择", 409)
    # 2. 服务层已经验权，纯规则仍核实完成状态、所属身份及案件范围。
    if not isinstance(new_run, dict) or new_run.get("status") != "SUCCEEDED":
        raise AppError("RUN_NOT_READY", "补交材料任务必须已经完成", 409)
    if str(new_run.get("run_id")) != body.get("newRunId"):
        raise AppError("RUN_NOT_FOUND", "服务器取得的任务与要关联的编号不一致", 409)
    if any(item["runId"] == str(new_run["run_id"]) for item in updated["runHistory"]):
        raise AppError("RUN_ALREADY_ATTACHED", "不能把已经处理过的旧轮次再关联为补件", 409)
    if (
        str(new_run.get("case_id")) != updated["caseId"]
        or new_run.get("profile") != "MATERIAL_EXTRACT_V1"
    ):
        raise AppError("RUN_SCOPE_CHANGED", "补交任务必须属于同一案件和来源", 409)
    for key, owner_key in (
        ("tenant_id", "tenantId"),
        ("company_id", "companyId"),
        ("actor_id", "actorId"),
    ):
        if str(new_run.get(key)) != updated["owner"][owner_key]:
            raise AppError("RUN_SCOPE_CHANGED", "补交任务必须属于同一租户、公司和本人", 409)
    # 3. 使用旧轮固定页元数据比较，旧报告过期也不需要重新读取它的正文。
    validate_report(new_run.get("result"))
    old_hashes = {item["sourceHash"] for item in updated["currentPages"]}
    new_hashes = {item["sourceHash"] for item in new_run["result"]["candidates"]}
    if not new_hashes.difference(old_hashes):
        raise AppError("NEW_MATERIAL_REQUIRED", "补件至少应包含一份与本轮摘要不同的新原件", 409)
    # 4. 追加前后轮关系并改用新输入；旧轮人工记录保留，但不会作用于新轮。
    previous_run_id = updated["currentRunId"]
    updated["currentRunId"] = str(new_run["run_id"])
    updated["currentPages"] = [
        {key: page[key] for key in ("materialId", "sourceHash", "pageId", "pageHash", "pageNo")}
        for page in new_run["result"]["pages"]
    ]
    updated["runHistory"].append(
        {
            "runId": updated["currentRunId"],
            "previousRunId": previous_run_id,
            "reason": reason.strip(),
            "at": at,
        }
    )
    draft.update(
        status="RECEIVED",
        receivedRunId=updated["currentRunId"],
        selectionReason=reason.strip(),
        receivedBy=str(actor_id),
        receivedAt=at,
    )
    updated["status"] = "REVIEWING"


def finish_workbook(updated, body, view, actor_id, at):
    """参数: 工作单副本、完成理由、当前视图、可信人员和时刻。返回: 无；形成 AI 人工交接候选。"""
    # 1. 逐项人工判断且两字段一致才可完成；这个结果不改变 Java 正式业务状态。
    reason = body.get("reason")
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 1000:
        raise AppError("REASON_REQUIRED", "请用一至一千字说明本轮人工完成依据", 409)
    # 2. 不能只看模型的 MATCH；所有本轮候选还必须有有效人工判断。
    if not view["canFinish"]:
        raise AppError("REVIEW_NOT_COMPLETE", "尚有未复核候选、未知或冲突字段，或者待补草稿", 409)
    # 3. 只接受此次已逐项核对的补交轮次，不把此前未通过的图片顺便标为接受。
    for draft in updated["drafts"]:
        if draft["status"] == "RECEIVED" and draft.get("receivedRunId") == updated["currentRunId"]:
            draft.update(status="ACCEPTED", acceptedBy=str(actor_id), acceptedAt=at)
    # 4. 留下完成依据与所用人工记录，交付的是 AI 工作记录而非正式业务批准。
    updated["status"] = "HANDOFF_READY"
    updated["handoff"] = {
        "runId": updated["currentRunId"],
        "reason": reason.strip(),
        "actorId": str(actor_id),
        "at": at,
        "reviewIds": [note["reviewId"] for note in view["currentReviews"]],
        "notice": "仅形成 AI 人工交接候选，不改变 Java 材料审核或正式受理状态。",
    }


def validate_report(report):
    """参数: 服务端读取的 Day11 完整结果。返回: 无；缺失候选、固定页或对照时明确拒绝。"""
    if not isinstance(report, dict):
        raise AppError("REPORT_INVALID", "已完成任务缺少材料报告", 409)
    candidates, pages = report.get("candidates"), report.get("pages")
    machine_report = report.get("report")
    comparisons = machine_report.get("comparisons") if isinstance(machine_report, dict) else None
    if (
        not isinstance(candidates, list)
        or not candidates
        or not isinstance(pages, list)
        or not pages
        or not isinstance(comparisons, list)
        or len(comparisons) != 2
    ):
        raise AppError("REPORT_INVALID", "报告必须包含候选、固定页和两类字段对照", 409)
    page_map = {}
    for page in pages:
        if not isinstance(page, dict):
            raise AppError("REPORT_INVALID", "报告固定页不完整", 409)
        for key in ("materialId", "sourceHash", "pageId", "pageHash"):
            if not isinstance(page.get(key), str) or not page[key]:
                raise AppError("REPORT_INVALID", "报告固定页缺少原件及页面标识", 409)
        if type(page.get("pageNo")) is not int or page["pageNo"] < 1:
            raise AppError("REPORT_INVALID", "报告固定页页码必须是正整数", 409)
        if page["pageId"] in page_map:
            raise AppError("REPORT_INVALID", "报告固定页编号重复", 409)
        page_map[page["pageId"]] = page
    seen, fields = set(), set()
    for candidate in candidates:
        if (
            not isinstance(candidate, dict)
            or not isinstance(candidate.get("candidateId"), str)
            or not candidate["candidateId"]
            or candidate["candidateId"] in seen
            or candidate.get("field") not in FIELDS
            or "value" not in candidate
            or candidate.get("legibility") not in ("READABLE", "UNCLEAR", "NOT_PRESENT")
        ):
            raise AppError("REPORT_INVALID", "候选编号、字段或可读状态不合法", 409)
        value = candidate.get("value")
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise AppError("REPORT_INVALID", "机器候选值必须是非空文字或未知", 409)
        if candidate["legibility"] == "READABLE" and value is None:
            raise AppError("REPORT_INVALID", "可读候选缺少文字", 409)
        if candidate["legibility"] == "NOT_PRESENT" and value is not None:
            raise AppError("REPORT_INVALID", "未发现字段不能带有候选值", 409)
        page = page_map.get(candidate.get("pageId"))
        if page is None:
            raise AppError("REPORT_INVALID", "候选没有对应的固定原件页面", 409)
        for key in ("materialId", "sourceHash", "pageHash", "pageNo"):
            if key not in candidate or candidate[key] != page.get(key):
                raise AppError("REPORT_INVALID", "候选出处与固定页记录不一致", 409)
        seen.add(candidate["candidateId"])
        fields.add(candidate["field"])
    comparison_fields = set()
    for item in comparisons:
        if (
            not isinstance(item, dict)
            or item.get("field") not in FIELDS
            or item["field"] in comparison_fields
            or "expectedValue" not in item
            or not isinstance(item.get("sourceRefs"), list)
            or item.get("status") not in ("MATCH", "MISMATCH", "AMBIGUOUS", "UNDETERMINED")
        ):
            raise AppError("REPORT_INVALID", "可信字段对照缺失或重复", 409)
        wanted = item.get("expectedValue")
        if wanted is not None and (not isinstance(wanted, str) or not wanted.strip()):
            raise AppError("REPORT_INVALID", "可信对照值必须是非空文字或不可用", 409)
        comparison_fields.add(item["field"])
    if fields != set(FIELDS) or comparison_fields != set(FIELDS):
        raise AppError("REPORT_INVALID", "报告必须保留药品编码与生产批号两类字段", 409)


def build_view(state, report):
    """参数: 工作单和本轮原始报告。返回: 机器原报告、人工解释、未决候选和可完成标记。"""
    # 1. 固定输入后再派生，绝不把人工答案写回机器报告或重算模型成绩。
    validate_report(report)
    supplied_pages = [
        {key: page[key] for key in ("materialId", "sourceHash", "pageId", "pageHash", "pageNo")}
        for page in report["pages"]
    ]
    if supplied_pages != state.get("currentPages"):
        raise AppError("REPORT_CHANGED", "本轮原件或固定页与工作单记录不一致", 409)
    work = ReviewViewState(
        workbook=deepcopy(state),
        material=deepcopy(report),
        effective=[],
        latest=[],
        pending=[],
        comparisons=[],
        view={},
    )
    # 2. 三个普通函数直接展开人工解释，不创建模型、队列或第二套调查图。
    collect_reviews(work)
    compare_reviewed(work)
    summarize_review(work)
    return work["view"]


def collect_reviews(work):
    """参数: 本轮工作纸。返回: 保留全部机器实例并叠加各实例最新人工判断的工作纸。"""
    latest_by_candidate = {}
    for note in work["workbook"]["reviews"]:
        if note["sourceRunId"] == work["workbook"]["currentRunId"]:
            latest_by_candidate[note["candidateId"]] = note
    effective, latest, pending = [], [], []
    for candidate in work["material"]["candidates"]:
        item = deepcopy(candidate)
        item.update(
            machineValue=candidate["value"],
            machineLegibility=candidate["legibility"],
            effectiveSource="MACHINE",
            reviewId=None,
            decision=None,
            reviewed=False,
        )
        note = latest_by_candidate.get(candidate["candidateId"])
        if note is not None:
            latest.append(deepcopy(note))
            item.update(reviewId=note["reviewId"], decision=note["decision"])
        # WITHDRAW 保留为最新事件，但不回退查找更早的 CONFIRM_VALUE。
        if note is None or note["decision"] == "WITHDRAW":
            pending.append(candidate["candidateId"])
        else:
            item.update(reviewed=True, effectiveSource="HUMAN_REVIEW")
            if note["decision"] == "CONFIRM_VALUE":
                item.update(value=note["value"], legibility="READABLE")
            else:
                # 保留原可见值和其他实例；把一个 SN 改为未知不能悄悄删除它造成唯一匹配。
                item["legibility"] = (
                    "NOT_PRESENT" if candidate["legibility"] == "NOT_PRESENT" else "UNCLEAR"
                )
        effective.append(item)
    work.update(effective=effective, latest=latest, pending=pending)
    return work


def compare_reviewed(work):
    """参数: 全部有效候选及原报告对照。返回: 按 Day11 普通比较规则计算的人工解释。"""
    comparisons = []
    for field in FIELDS:
        original = None
        for item in work["material"]["report"]["comparisons"]:
            if item["field"] == field:
                original = item
        rows, values = [], set()
        unclear = False
        for candidate in work["effective"]:
            if candidate["field"] != field:
                continue
            rows.append(candidate)
            if candidate["value"] is not None:
                values.add(candidate["value"].strip().upper())
            if candidate["legibility"] == "UNCLEAR":
                unclear = True
        wanted = original["expectedValue"]
        # 可信对照只能取原报告，人工值绝不能反过来成为订单或交付标准值。
        if len(values) > 1 or (wanted is None and original["status"] == "AMBIGUOUS"):
            status, reason = "AMBIGUOUS", "仍有多个材料候选或多义交付，不能只选匹配的一个。"
        elif wanted is None or not values or unclear:
            status, reason = "UNDETERMINED", "可信对照缺失、没有可读值或仍有看不清的区域。"
        elif next(iter(values)) == wanted.strip().upper():
            status, reason = "MATCH", "本轮有效读法与原报告的可信交付字段一致。"
        else:
            status, reason = "MISMATCH", "本轮有效读法与可信交付字段不同，仍需核对材料及药品。"
        comparisons.append(
            {
                "field": field,
                "status": status,
                "observedValues": sorted(values),
                "expectedValue": wanted,
                "candidateIds": [row["candidateId"] for row in rows],
                "sourceRefs": deepcopy(original["sourceRefs"]),
                "reason": reason,
            }
        )
    work["comparisons"] = comparisons
    return work


def summarize_review(work):
    """参数: 比较完成的工作纸。返回: 页面派生视图；历史正文仍须服务层按当前权限过滤。"""
    has_open = any(item["status"] == "OPEN" for item in work["workbook"]["drafts"])
    matched = all(item["status"] == "MATCH" for item in work["comparisons"])
    work["view"] = {
        "machineReport": deepcopy(work["material"]["report"]),
        "effectiveCandidates": work["effective"],
        "humanComparisons": work["comparisons"],
        "pendingCandidateIds": work["pending"],
        "currentReviews": work["latest"],
        "historicalNotes": deepcopy(work["workbook"]["reviews"]),
        "canFinish": not work["pending"]
        and matched
        and not has_open
        and work["workbook"]["status"] != "HANDOFF_READY",
    }
    return work
