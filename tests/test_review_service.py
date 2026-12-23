"""真实底稿存储与正式服务的交接验收；当前材料查看在明确受控的服务边界返回。"""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.errors import AppError
from app.review import service
from app.review import store as reviews
from tests.test_review_rules import material_report, review_body
from tests.test_review_store import material_task
from tests.test_review_store import review_store as review_store
from tests.test_investigation_storage import employee

LOGIN = ("Bearer controlled-test-login", "4", "review-service-test")


def scenario(store, monkeypatch, runs):
    """参数: 隔离库、替换器与受控已完成任务。返回: 记录每次当前查看的应用资源和结果表。"""
    responses = {
        str(run["run_id"]): {
            "runId": str(run["run_id"]),
            "status": "SUCCEEDED",
            "freshness": "CURRENT",
            "report": deepcopy(run["result"]),
        }
        for run in runs
    }
    state = SimpleNamespace(
        store=store,
        iam=SimpleNamespace(
            current_identity=AsyncMock(return_value=employee()),
            current_operator=AsyncMock(return_value=employee()),
        ),
        views=[],
    )

    async def current(app, run_id, *login):
        """参数: 原材料查看入口参数。返回: 明确的受控当前许可，或模拟当前服务拒绝。"""
        assert app is state and login == LOGIN
        state.views.append(str(run_id))
        response = responses[str(run_id)]
        if isinstance(response, Exception):
            raise response
        return deepcopy(response)

    monkeypatch.setattr(service.materials, "get_run", current)
    return state, responses


async def test_full_supplement_journey_preserves_machine_and_closes_only_current_draft(
    review_store, monkeypatch
):
    """参数: 专用PG与替换器。返回: 遮挡→未知→草稿→清晰新轮→逐项人工→交接，全历史可回看。"""
    old = await material_task(review_store, material_report(None, unclear=True))
    new = await material_task(review_store, material_report(source_hash="b" * 64))
    state, _ = scenario(review_store, monkeypatch, [old, new])
    receipt = await service.open_workbook(state, old["run_id"], {"requestId": str(uuid4())}, *LOGIN)
    wid = receipt["workbookId"]
    workbook = await reviews.get_workbook(review_store, employee(), wid)
    unknown = review_body(workbook, old["result"]["candidates"][1], "KEEP_UNKNOWN")
    await service.change_workbook(state, wid, "review", unknown, *LOGIN)
    await service.change_workbook(
        state,
        wid,
        "draft",
        {
            "requestId": str(uuid4()),
            "expectedVersion": 2,
            "reason": "SN尾部遮挡",
            "instruction": "请补拍完整清晰标签",
        },
        *LOGIN,
    )
    before = await service.get_workbook(state, wid, *LOGIN)
    assert before["status"] == "WAITING_MATERIAL" and before["drafts"][0]["status"] == "OPEN"
    await service.change_workbook(
        state,
        wid,
        "attach",
        {
            "requestId": str(uuid4()),
            "expectedVersion": 3,
            "draftId": before["drafts"][0]["draftId"],
            "newRunId": str(new["run_id"]),
            "selectionReason": "本轮只核查补交的清晰原件",
        },
        *LOGIN,
    )
    current = await service.get_workbook(state, wid, *LOGIN)
    assert current["currentReviews"] == [] and len(current["pendingCandidateIds"]) == 2
    assert current["drafts"][0]["status"] == "RECEIVED" and not current["canFinish"]
    for candidate in new["result"]["candidates"]:
        workbook = await reviews.get_workbook(review_store, employee(), wid)
        await service.change_workbook(
            state, wid, "review", review_body(workbook, candidate), *LOGIN
        )
    ready = await service.get_workbook(state, wid, *LOGIN)
    assert ready["canFinish"] and ready["workbookVersion"] == 6
    finish = {"requestId": str(uuid4()), "expectedVersion": 6, "reason": "本轮全部原页核对一致"}
    result = await service.change_workbook(state, wid, "finish", finish, *LOGIN)
    done = await service.get_workbook(state, wid, *LOGIN)
    assert result["workbookVersion"] == 7 and done["status"] == "HANDOFF_READY"
    assert done["drafts"][0]["status"] == "ACCEPTED" and not done["canFinish"]
    assert done["currentReport"] == new["result"] and len(done["history"]) == 3
    assert "Java" in done["handoff"]["notice"] and done["rootRunId"] == str(old["run_id"])
    for original in (old, new):
        saved = await review_store.owned(original["run_id"], employee())
        assert (
            saved["version"] == original["version"]
            and review_store.report(saved) == original["result"]
        )
    with pytest.raises(AppError) as finished:
        await service.change_workbook(
            state,
            wid,
            "finish",
            {
                **finish,
                "requestId": str(uuid4()),
                "expectedVersion": 7,
            },
            *LOGIN,
        )
    assert finished.value.code == "WORKBOOK_FINISHED"


async def test_receipt_retry_precedes_old_source_and_expected_version(review_store, monkeypatch):
    """参数: 专用PG与替换器。返回: 已提交OPEN和动作在旧材料失效后仍返回安全回执，不再看正文。"""
    run = await material_task(review_store)
    state, responses = scenario(review_store, monkeypatch, [run])
    open_body = {"requestId": str(uuid4())}
    opened = await service.open_workbook(state, run["run_id"], open_body, *LOGIN)
    workbook = await reviews.get_workbook(review_store, employee(), opened["workbookId"])
    body = review_body(workbook, run["result"]["candidates"][0])
    done = await service.change_workbook(state, opened["workbookId"], "review", body, *LOGIN)
    responses[str(run["run_id"])] = AppError("PERMISSION_DENIED", "旧材料权限已收回", 403)
    previous_views = len(state.views)
    assert (await service.open_workbook(state, run["run_id"], open_body, *LOGIN))[
        "workbookVersion"
    ] == 2
    replayed = await service.change_workbook(state, opened["workbookId"], "review", body, *LOGIN)
    assert replayed == {**done, "replayed": True} and len(state.views) == previous_views
    assert "reason" not in str(replayed) and "currentReport" not in replayed
    state.iam.current_identity.side_effect = AppError("PERMISSION_DENIED", "本人办理权限收回", 403)
    with pytest.raises(AppError) as denied:
        await service.change_workbook(state, opened["workbookId"], "review", body, *LOGIN)
    assert denied.value.status == 403


async def test_stale_hides_old_body_but_allows_attach_then_filters_old_history(
    review_store, monkeypatch
):
    """参数: 专用PG与替换器。返回: 旧来源STALE只给安全关联信息，新轮许可不能解锁旧人工正文。"""
    old = await material_task(review_store, material_report(None, unclear=True))
    new = await material_task(review_store, material_report(source_hash="b" * 64))
    state, responses = scenario(review_store, monkeypatch, [old, new])
    open_body = {"requestId": str(uuid4())}
    opened = await service.open_workbook(state, old["run_id"], open_body, *LOGIN)
    wid = opened["workbookId"]
    await service.change_workbook(
        state,
        wid,
        "draft",
        {
            "requestId": str(uuid4()),
            "expectedVersion": 1,
            "reason": "PRIVATE-OLD-REASON",
            "instruction": "PRIVATE-OLD-INSTRUCTION",
        },
        *LOGIN,
    )
    responses[str(old["run_id"])] = {"status": "STALE", "freshness": "STALE", "report": None}
    stale = await service.get_workbook(state, wid, *LOGIN)
    assert stale["currentReport"] is None and stale["history"] == [] and stale["canAttach"]
    assert "PRIVATE" not in str(stale) and stale["drafts"][0]["visible"] is False
    with pytest.raises(AppError) as stopped:
        await service.change_workbook(
            state,
            wid,
            "finish",
            {
                "requestId": str(uuid4()),
                "expectedVersion": 2,
                "reason": "旧图已经核对",
            },
            *LOGIN,
        )
    assert stopped.value.code == "MATERIAL_REPORT_UNAVAILABLE"
    await service.change_workbook(
        state,
        wid,
        "attach",
        {
            "requestId": str(uuid4()),
            "expectedVersion": 2,
            "draftId": stale["drafts"][0]["draftId"],
            "newRunId": str(new["run_id"]),
            "selectionReason": "PRIVATE-OLD-ROUND-SELECTION",
        },
        *LOGIN,
    )
    current = await service.get_workbook(state, wid, *LOGIN)
    assert current["freshness"] == "CURRENT" and "PRIVATE" not in str(current)
    assert current["drafts"][0]["status"] == "RECEIVED" and not current["drafts"][0]["visible"]
    assert current["currentReviews"] == [] and len(current["pendingCandidateIds"]) == 2
    replayed = await service.open_workbook(state, old["run_id"], open_body, *LOGIN)
    assert replayed["currentRunId"] == str(new["run_id"]) and replayed["workbookVersion"] == 3
    assert replayed["rootRunId"] == str(old["run_id"]) and replayed["replayed"]
    with pytest.raises(AppError) as conflict:
        await service.open_workbook(state, new["run_id"], open_body, *LOGIN)
    assert conflict.value.code == "IDEMPOTENCY_CONFLICT"


@pytest.mark.parametrize("status", ["FAILED", "RUNNING", "STALE"])
async def test_open_rejects_unfinished_or_unavailable_source(review_store, monkeypatch, status):
    """参数: 专用PG、替换器和不合格材料状态。返回: 不能在未成功且当前可见前创建底稿。"""
    run = await material_task(review_store)
    state, responses = scenario(review_store, monkeypatch, [run])
    responses[str(run["run_id"])] = {"status": status, "freshness": status, "report": None}
    with pytest.raises(AppError) as stopped:
        await service.open_workbook(state, run["run_id"], {"requestId": str(uuid4())}, *LOGIN)
    assert stopped.value.code == "MATERIAL_REPORT_UNAVAILABLE"
    with review_store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM review_workbook").fetchone()["n"] == 0
