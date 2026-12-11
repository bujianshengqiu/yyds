"""独立验证人工更正、补件和换轮不变量；不连接数据库或收费模型。"""

from contextlib import contextmanager
from copy import deepcopy
from uuid import uuid4

import pytest

from app.errors import AppError
from app.review.rules import apply_action, build_view, initial_state


@contextmanager
def expect_error(code):
    """参数: 预期业务错误码。返回: 检查统一AppError的上下文，不依赖中文提示字面值。"""
    with pytest.raises(AppError) as caught:
        yield caught
    assert caught.value.code == code


AT = "2026-11-23T08:00:00Z"
ACTOR = "PUBLIC_SAMPLE"


def material_report(sn="QH-W20-000301", *, source_hash="a" * 64, unclear=False, second_sn=None):
    """参数: 受控识读值、原件摘要及可读状态。返回: 具有 Day11 固定出处的测试报告。"""
    page = {
        "materialId": "SAMPLE-" + source_hash[0],
        "sourceHash": source_hash,
        "pageId": str(uuid4()),
        "pageHash": "c" * 64,
        "pageNo": 1,
        "width": 800,
        "height": 600,
    }
    candidates = []
    for field, value in (("modelCode", "W20"), ("serialNumber", sn)):
        candidate = {
            "candidateId": str(uuid4()),
            "field": field,
            "value": value,
            "quote": "标签上的文字 " + (value or ""),
            "bbox": [10, 10, 800, 100] if value else None,
            "legibility": "UNCLEAR" if field == "serialNumber" and unclear else "READABLE",
            "locationStatus": "MODEL_CANDIDATE" if value else "UNLOCATED",
        }
        for key in ("materialId", "sourceHash", "pageId", "pageHash", "pageNo"):
            candidate[key] = page[key]
        candidates.append(candidate)
    if second_sn is not None:
        other = deepcopy(candidates[1])
        other.update(candidateId=str(uuid4()), value=second_sn, quote="第二台 SN " + second_sn)
        candidates.append(other)
    comparisons = []
    for field, expected in (("modelCode", "W20"), ("serialNumber", "QH-W20-000301")):
        values = sorted(
            {
                item["value"]
                for item in candidates
                if item["field"] == field and item["value"] is not None
            }
        )
        status = "MATCH"
        if len(values) > 1:
            status = "AMBIGUOUS"
        elif not values or (field == "serialNumber" and unclear):
            status = "UNDETERMINED"
        elif values != [expected]:
            status = "MISMATCH"
        comparisons.append(
            {
                "field": field,
                "status": status,
                "expectedValue": expected,
                "observedValues": values,
                "candidateIds": [
                    item["candidateId"] for item in candidates if item["field"] == field
                ],
                "sourceRefs": [
                    {
                        "sourceKey": "SAMPLE_DELIVERY:51",
                        "sourceVersion": "1",
                        "fieldPath": "delivery." + field,
                    }
                ],
                "reason": "受控测试记录",
            }
        )
    return {
        "report": {"comparisons": comparisons, "notice": "机器候选，不是人工审核"},
        "candidates": candidates,
        "pages": [page],
        "basisHash": "d" * 64,
        "trace": ["测试受控识读"],
        "modelCalls": 1,
    }


def completed_run(report):
    """参数: 受控报告。返回: 与 task_store 一致的服务端任务行形状。"""
    return {
        "run_id": str(uuid4()),
        "case_id": "CASE-MATERIAL",
        "profile": "MATERIAL_EXTRACT_V1",
        "tenant_id": ACTOR,
        "company_id": ACTOR,
        "actor_id": ACTOR,
        "status": "SUCCEEDED",
        "result": report,
        "workbookVersion": 3,
    }


def review_body(state, candidate, decision="CONFIRM_VALUE", value=None):
    """参数: 当前工作单和候选、决定、可选人工读法。返回: 带最新人工记录ID的合法命令。"""
    previous = None
    for note in state["reviews"]:
        if (
            note["sourceRunId"] == state["currentRunId"]
            and note["candidateId"] == candidate["candidateId"]
        ):
            previous = note["reviewId"]
    return {
        "candidateId": candidate["candidateId"],
        "decision": decision,
        "value": (candidate["value"] if value is None else value)
        if decision == "CONFIRM_VALUE"
        else None,
        "reason": "查看固定原图并逐个字符核对",
        "expectedPreviousReviewId": previous,
        "expectedVersion": state["workbookVersion"],
        "requestId": str(uuid4()),
    }


def confirmed_state(state, report):
    """参数: 当前工作单与报告。返回: 对每个可读候选按原值确认后的工作单。"""
    for candidate in report["candidates"]:
        state = apply_action(state, "review", review_body(state, candidate), report, ACTOR, AT)
    return state


def test_correction_appends_human_value_without_modifying_original_report_or_state():
    """参数: 无。返回: 无；受控错字可人工更正，但机器输出和既有工作单逐字不变。"""
    report = material_report("QH-W20-OO0301")
    run = completed_run(report)
    state = initial_state(str(uuid4()), run, AT)
    original_report, original_state, original_run = deepcopy(report), deepcopy(state), deepcopy(run)
    candidate = report["candidates"][1]
    body = review_body(state, candidate, value="QH-W20-000301")
    changed = apply_action(state, "review", body, report, ACTOR, AT)
    view = build_view(changed, report)
    assert report == original_report and state == original_state and run == original_run
    assert changed["workbookVersion"] == state["workbookVersion"] + 1
    assert view["machineReport"] == report["report"]
    assert view["machineReport"]["comparisons"][1]["status"] == "MISMATCH"
    assert view["humanComparisons"][1]["status"] == "MATCH"
    note = changed["reviews"][0]
    assert note["provenance"] == candidate
    assert note["sourceRunId"] == str(run["run_id"])
    assert note["actorId"] == ACTOR and note["at"] == AT
    assert note["reason"] == body["reason"] and note["reviewId"]
    assert view["effectiveCandidates"][1]["machineValue"] == "QH-W20-OO0301"
    assert view["effectiveCandidates"][1]["value"] == "QH-W20-000301"
    assert view["pendingCandidateIds"] == [report["candidates"][0]["candidateId"]]
    assert not view["canFinish"]


def test_withdraw_keeps_latest_id_and_does_not_revive_an_older_confirmation():
    """参数: 无。返回: 无；撤销追加记录，显示机器原值而非更早人工值，后续必须引用撤销ID。"""
    report = material_report("QH-W20-OO0301")
    state = initial_state(str(uuid4()), completed_run(report), AT)
    candidate = report["candidates"][1]
    state = apply_action(
        state, "review", review_body(state, candidate, value="QH-W20-000301"), report, ACTOR, AT
    )
    first_id = state["reviews"][-1]["reviewId"]
    state = apply_action(
        state, "review", review_body(state, candidate, value="QH-W20-000302"), report, ACTOR, AT
    )
    state = apply_action(
        state, "review", review_body(state, candidate, "WITHDRAW"), report, ACTOR, AT
    )
    view = build_view(state, report)
    assert len(state["reviews"]) == 3
    assert view["effectiveCandidates"][1]["value"] == candidate["value"]
    assert candidate["candidateId"] in view["pendingCandidateIds"]
    assert view["currentReviews"][0]["decision"] == "WITHDRAW"
    body = review_body(state, candidate, value="QH-W20-000301")
    body["expectedPreviousReviewId"] = first_id
    with expect_error("PREVIOUS_REVIEW_CHANGED"):
        apply_action(state, "review", body, report, ACTOR, AT)
    body["expectedPreviousReviewId"] = state["reviews"][-1]["reviewId"]
    state = apply_action(state, "review", body, report, ACTOR, AT)
    assert state["reviews"][-1]["previousReviewId"] == body["expectedPreviousReviewId"]


def test_multiple_serials_remain_visible_and_unknown_does_not_hide_the_other_serial():
    """参数: 无。返回: 无；全部候选保留，只确认匹配项或把另一项标未知不能完成交接。"""
    report = material_report(second_sn="QH-W20-000302")
    state = initial_state(str(uuid4()), completed_run(report), AT)
    state = confirmed_state(state, {**report, "candidates": report["candidates"][:2]})
    view = build_view(state, report)
    assert len(view["effectiveCandidates"]) == 3
    assert view["humanComparisons"][1]["status"] == "AMBIGUOUS"
    candidate = report["candidates"][2]
    state = apply_action(
        state, "review", review_body(state, candidate, "KEEP_UNKNOWN"), report, ACTOR, AT
    )
    view = build_view(state, report)
    assert not view["pendingCandidateIds"]
    assert view["effectiveCandidates"][2]["value"] == "QH-W20-000302"
    assert view["humanComparisons"][1]["status"] == "AMBIGUOUS"
    with expect_error("REVIEW_NOT_COMPLETE"):
        apply_action(state, "finish", {"reason": "所有候选都已经看过"}, report, ACTOR, AT)


def test_covered_original_requires_explicit_new_round_and_all_new_reviews():
    """参数: 无。返回: 无；新清晰图显式替代本轮输入，旧任务及判断保留，新轮重新逐项确认。"""
    old_report = material_report(None, unclear=True)
    old_run = completed_run(old_report)
    state = initial_state(str(uuid4()), old_run, AT)
    state = apply_action(
        state, "review", review_body(state, old_report["candidates"][0]), old_report, ACTOR, AT
    )
    state = apply_action(
        state,
        "review",
        review_body(state, old_report["candidates"][1], "KEEP_UNKNOWN"),
        old_report,
        ACTOR,
        AT,
    )
    assert not build_view(state, old_report)["pendingCandidateIds"]
    assert build_view(state, old_report)["humanComparisons"][1]["status"] == "UNDETERMINED"
    state = apply_action(
        state,
        "draft",
        {
            "reason": "标签尾部被遮挡无法辨认",
            "instruction": "请拍摄完整且不反光的清晰标签",
        },
        old_report,
        ACTOR,
        AT,
    )
    assert state["status"] == "WAITING_MATERIAL"
    new_report = material_report(source_hash="b" * 64)
    new_run = completed_run(new_report)
    old_task_snapshot, new_task_snapshot = deepcopy(old_run), deepcopy(new_run)
    state = apply_action(
        state,
        "attach",
        {
            "draftId": state["drafts"][0]["draftId"],
            "newRunId": str(new_run["run_id"]),
            "selectionReason": "补交完整清晰图作为本轮核对材料，保留旧图历史",
        },
        new_report,
        ACTOR,
        AT,
        new_run,
    )
    assert old_run == old_task_snapshot and new_run == new_task_snapshot
    assert state["currentRunId"] == str(new_run["run_id"])
    assert state["currentPages"][0]["sourceHash"] == "b" * 64
    assert state["runHistory"][-1]["previousRunId"] == str(old_run["run_id"])
    assert state["drafts"][0]["status"] == "RECEIVED"
    view = build_view(state, new_report)
    assert len(view["pendingCandidateIds"]) == 2 and not view["currentReviews"]
    assert len(view["historicalNotes"]) == 2
    assert state["status"] == "REVIEWING"
    with expect_error("REVIEW_NOT_COMPLETE"):
        apply_action(state, "finish", {"reason": "新图机器读法已经一致"}, new_report, ACTOR, AT)
    state = confirmed_state(state, new_report)
    assert build_view(state, new_report)["canFinish"]
    state = apply_action(
        state, "finish", {"reason": "逐项查看新图并核对一致"}, new_report, ACTOR, AT
    )
    assert state["status"] == "HANDOFF_READY"
    assert state["drafts"][0]["status"] == "ACCEPTED"
    assert len(state["reviews"]) == 4
    assert old_run == old_task_snapshot and new_run == new_task_snapshot
    assert state["handoff"]["runId"] == str(new_run["run_id"])


@pytest.mark.parametrize(
    "action,body",
    [
        ("review", {"candidateId": "unused"}),
        ("draft", {"reason": "尚有其他材料需要核对", "instruction": "请再次提供新的材料"}),
        ("attach", {"draftId": "unused"}),
        ("finish", {"reason": "再重复完成同一工作单"}),
    ],
)
def test_completed_workbook_rejects_all_further_actions(action, body):
    """参数: 结束后提交的操作。返回: 无；已完成的人工工作单不能再次修改。"""
    report = material_report()
    state = confirmed_state(initial_state(str(uuid4()), completed_run(report), AT), report)
    state = apply_action(state, "finish", {"reason": "人工逐项核对已经完成"}, report, ACTOR, AT)
    original = deepcopy(state)
    with expect_error("WORKBOOK_FINISHED"):
        apply_action(state, action, body, report, ACTOR, AT)
    assert state == original


@pytest.mark.parametrize(
    "change,code",
    [
        ({"reason": " "}, "REASON_REQUIRED"),
        ({"value": " "}, "REVIEW_VALUE_REQUIRED"),
        ({"candidateId": "another-task-candidate"}, "CANDIDATE_NOT_FOUND"),
        ({"field": "serialNumber"}, "SOURCE_FIELD_FORBIDDEN"),
        ({"source": "sample"}, "SOURCE_FIELD_FORBIDDEN"),
        ({"pageHash": "e" * 64}, "SOURCE_FIELD_FORBIDDEN"),
        ({"actorId": "fake-user"}, "SOURCE_FIELD_FORBIDDEN"),
        ({"expectedVersion": 0}, "WORKBOOK_VERSION_CHANGED"),
        ({"expectedVersion": True}, "WORKBOOK_VERSION_CHANGED"),
        ({"expectedPreviousReviewId": "another-note"}, "PREVIOUS_REVIEW_CHANGED"),
        ({"decision": "WITHDRAW", "value": None}, "REVIEW_NOT_ACTIVE"),
        ({"decision": "KEEP_UNKNOWN", "value": "QH-W20-000301"}, "REVIEW_VALUE_FORBIDDEN"),
    ],
)
def test_invalid_review_is_atomic_and_never_changes_original_sources(change, code):
    """参数: 不合法人工命令及预期码。返回: 无；失败不修改任何输入，来源字段不可自报。"""
    report = material_report()
    state = initial_state(str(uuid4()), completed_run(report), AT)
    before_state, before_report = deepcopy(state), deepcopy(report)
    body = review_body(state, report["candidates"][0])
    body.update(change)
    with expect_error(code):
        apply_action(state, "review", body, report, ACTOR, AT)
    assert state == before_state and report == before_report


def test_stale_previous_review_and_other_actor_cannot_override_current_judgment():
    """参数: 无。返回: 无；旧判断ID与非本人修改都被拒绝。"""
    report = material_report()
    state = initial_state(str(uuid4()), completed_run(report), AT)
    body = review_body(state, report["candidates"][0])
    changed = apply_action(state, "review", body, report, ACTOR, AT)
    body["expectedVersion"] = changed["workbookVersion"]
    with expect_error("PREVIOUS_REVIEW_CHANGED"):
        apply_action(changed, "review", body, report, ACTOR, AT)
    with expect_error("WORKBOOK_NOT_FOUND"):
        apply_action(state, "review", body, report, "OTHER_STAFF", AT)


@pytest.mark.parametrize(
    "change,code",
    [
        ({"status": "RUNNING"}, "RUN_NOT_READY"),
        ({"case_id": "OTHER_CASE"}, "RUN_SCOPE_CHANGED"),
        ({"profile": "CASE_BRIEF_V1"}, "RUN_SCOPE_CHANGED"),
        ({"actor_id": "OTHER_STAFF"}, "RUN_SCOPE_CHANGED"),
        ({"tenant_id": "OTHER_TENANT"}, "RUN_SCOPE_CHANGED"),
        ({"company_id": "OTHER_COMPANY"}, "RUN_SCOPE_CHANGED"),
        ({"result": None}, "REPORT_INVALID"),
    ],
)
def test_attach_rejects_incomplete_or_out_of_scope_new_tasks(change, code):
    """参数: 新任务的错误属性。返回: 无；新任务必须成功且同案、同来源、同本人。"""
    report = material_report(None, unclear=True)
    state = initial_state(str(uuid4()), completed_run(report), AT)
    state = apply_action(
        state,
        "draft",
        {"reason": "需要清晰图重新辨认", "instruction": "请提供完整清晰标签"},
        report,
        ACTOR,
        AT,
    )
    new_run = completed_run(material_report(source_hash="b" * 64))
    new_run.update(change)
    body = {
        "draftId": state["drafts"][0]["draftId"],
        "newRunId": new_run["run_id"],
        "selectionReason": "改用补交的新清晰照片",
    }
    before = deepcopy(state)
    with expect_error(code):
        apply_action(state, "attach", body, new_run.get("result"), ACTOR, AT, new_run)
    assert state == before


def test_same_original_in_a_new_run_is_not_new_supplement_material():
    """参数: 无。返回: 无；不同runId不能把相同原件伪装为新补件。"""
    report = material_report(None, unclear=True)
    state = initial_state(str(uuid4()), completed_run(report), AT)
    state = apply_action(
        state,
        "draft",
        {"reason": "需要清晰图重新辨认", "instruction": "请提供完整清晰标签"},
        report,
        ACTOR,
        AT,
    )
    new_run = completed_run(deepcopy(report))
    body = {
        "draftId": state["drafts"][0]["draftId"],
        "newRunId": new_run["run_id"],
        "selectionReason": "准备关联另一份已完成任务",
    }
    with expect_error("NEW_MATERIAL_REQUIRED"):
        apply_action(state, "attach", body, new_run["result"], ACTOR, AT, new_run)


def test_draft_requires_unresolved_work_and_only_one_open_draft():
    """参数: 无。返回: 无；已经人工确认一致不再补件，同一工作单不能重复开待补草稿。"""
    report = material_report()
    state = initial_state(str(uuid4()), completed_run(report), AT)
    body = {"reason": "需要清晰图重新辨认", "instruction": "请提供完整清晰标签"}
    drafted = apply_action(state, "draft", body, report, ACTOR, AT)
    with expect_error("DRAFT_ALREADY_OPEN"):
        apply_action(drafted, "draft", body, report, ACTOR, AT)
    complete = confirmed_state(state, report)
    with expect_error("SUPPLEMENT_NOT_NEEDED"):
        apply_action(complete, "draft", body, report, ACTOR, AT)
    pending_draft = confirmed_state(drafted, report)
    assert not build_view(pending_draft, report)["canFinish"]


def test_missing_or_ambiguous_trusted_delivery_cannot_be_filled_by_human_values():
    """参数: 无。返回: 无；人工读出材料字段，也不能替代缺失或多义的可信交付。"""
    for original_status, expected_status in (
        ("UNDETERMINED", "UNDETERMINED"),
        ("AMBIGUOUS", "AMBIGUOUS"),
    ):
        report = material_report()
        report["report"]["comparisons"][1].update(expectedValue=None, status=original_status)
        state = confirmed_state(initial_state(str(uuid4()), completed_run(report), AT), report)
        view = build_view(state, report)
        assert view["humanComparisons"][1]["status"] == expected_status
        assert view["humanComparisons"][1]["expectedValue"] is None
        assert not view["canFinish"]


def test_candidate_and_page_must_reference_the_same_original_before_review():
    """参数: 无。返回: 无；候选定位与固定页摘要不符时不得建立人工工作单。"""
    report = material_report()
    report["candidates"][1]["pageHash"] = "f" * 64
    with expect_error("REPORT_INVALID"):
        initial_state(str(uuid4()), completed_run(report), AT)


@pytest.mark.parametrize("missing", ["candidateValue", "expectedValue", "pageNo"])
def test_missing_fixed_report_fields_fail_with_a_clear_business_error(missing):
    """参数: 被破坏的报告字段。返回: 无；缺失不是未知，必须明确拒绝而非产生部分人工记录。"""
    report = material_report(None, unclear=True)
    if missing == "candidateValue":
        del report["candidates"][1]["value"]
    elif missing == "expectedValue":
        del report["report"]["comparisons"][1]["expectedValue"]
    else:
        del report["pages"][0]["pageNo"]
    with expect_error("REPORT_INVALID"):
        initial_state(str(uuid4()), completed_run(report), AT)
