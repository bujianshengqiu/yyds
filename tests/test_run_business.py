"""验证受理、回执核对和当前查看权。所有身份、案件、授权和报告均为合成数据。"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.clients.java_http import JavaClientError
from app.errors import AppError
from app.schemas.run import CreateRunRequest
from app.services import runs


@pytest.fixture
def scene():
    """准备一个本案、一份授权和两条证据。参数: 无。返回: 测试可按需调整的应用资源与样本。"""
    run_id = uuid4()
    identity = {"tenantId": "10", "companyId": "20", "actorId": "30"}
    row = {
        "run_id": run_id,
        "case_id": "40",
        "agent_type": "CASE_BRIEF",
        "profile": "CASE_BRIEF_V1",
        "tenant_id": "10",
        "company_id": "20",
        "actor_id": "30",
        "status": "AUTHORIZING",
        "version": 1,
        "model_config": {"provider": "scripted"},
        "last_error_code": None,
        "model_call_count": 0,
        "tool_call_count": 0,
        "used_tokens": 0,
        "reserved_tokens": 0,
        "created_at": datetime.now(UTC),
        "basis_hash": None,
        "grant_ciphertext": None,
    }
    scope = {**identity, "caseId": "40", "runId": str(run_id)}
    grant = {
        **scope,
        "grantId": str(uuid4()),
        "toolProfile": "CASE_BRIEF_V1",
        "generation": 1,
        "status": "ACTIVE",
        "expiresAt": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    }
    evidence = [
        {
            "sourceKey": "REFUND:8",
            "sourceVersion": "1",
            "fieldPath": path,
            "evidenceId": str(uuid4()),
            "basisHash": "basis-A",
            "value": value,
        }
        for path, value in [("refund.status", "UNKNOWN"), ("refund.refundNo", "SYN-8")]
    ]
    permission = {
        **scope,
        "freshness": "CURRENT",
        "basisHash": "basis-A",
        "allowedFields": [
            {"sourceKey": fact["sourceKey"], "fieldPath": fact["fieldPath"]} for fact in evidence
        ],
    }
    report = {
        "summary": "款项状态待核对",
        "sourceEvidenceIds": [fact["evidenceId"] for fact in evidence],
        "observations": [{"evidenceIds": [evidence[0]["evidenceId"]]}],
        "nextActions": [],
    }
    store = AsyncMock()
    store.control_history.return_value = []
    store.create.return_value = row, True
    store.owned.return_value = row
    store.authorize.return_value = {**row, "status": "QUEUED", "grant_ciphertext": b"sealed"}
    store.authorization_error.return_value = {**row, "last_error_code": "AUTHORIZATION_PENDING"}
    store.evidence_index.return_value = evidence
    store.evidence.return_value = [evidence[0]]
    store.steps.return_value = [{"kind": "TOOL", "status": "SUCCEEDED"}]
    store.list_owned.return_value = [row], 1
    store.report = Mock(return_value=report)
    state = SimpleNamespace(
        iam=AsyncMock(),
        store=store,
        business=AsyncMock(),
        model_configured=True,
        model_snapshot={"provider": "scripted"},
    )
    state.iam.current_identity.return_value = identity
    state.business.create_grant.return_value = grant
    state.business.lookup_grant.return_value = grant
    state.business.view.return_value = permission
    body = CreateRunRequest(requestId=uuid4(), caseId="40", question="退款到什么状态了？")
    return SimpleNamespace(
        state=state,
        row=row,
        grant=grant,
        evidence=evidence,
        report=report,
        permission=permission,
        identity=identity,
        body=body,
    )


async def test_submit_and_retry(scene):
    """参数: 首次提交样本。返回: 无；同一申请重试只看回执，等待中的任务拿不到执行权。"""
    state, run_id = scene.state, scene.row["run_id"]
    data = await runs.create_run(state, scene.body, "Bearer user", "20", "trace")
    assert data["status"] == "QUEUED"
    state.iam.current_identity.assert_awaited_once_with("Bearer user", "20", "trace")
    state.store.create.assert_awaited_once_with(
        scene.identity,
        scene.body,
        state.model_snapshot,
        "trace",
        model_configured=True,
        knowledge_enabled=False,
        predecessor_run_id=None,
        expected_parent_version=None,
    )
    state.business.create_grant.assert_awaited_once_with(
        run_id, "40", "20", "Bearer user", "trace", profile="CASE_BRIEF_V1"
    )
    state.business.lookup_grant.assert_not_awaited()
    state.store.create.return_value = scene.row, False
    await runs.create_run(state, scene.body, "Bearer user", "20", "retry")
    state.business.lookup_grant.assert_awaited_once_with(run_id, "retry")
    assert state.business.create_grant.await_count == 1
    state.store.create.return_value = state.store.authorize.return_value, False
    await runs.create_run(state, scene.body, "Bearer user", "20", "queued-retry")
    assert state.business.lookup_grant.await_count == state.business.create_grant.await_count == 1


async def test_unknown_grant_is_reconciled_without_blind_retry(scene):
    """参数: 首次发出的申请超时。返回: 无；未收到确切回执时只查原申请，不重复申请。"""
    state, run_id = scene.state, scene.row["run_id"]
    state.business.create_grant.side_effect = JavaClientError("BUSINESS_TIMEOUT", "测试超时", 503)
    state.business.lookup_grant.side_effect = JavaClientError("RESOURCE_NOT_FOUND", "无回执", 404)
    data = await runs.create_run(state, scene.body, "Bearer user", "20", "trace")
    assert data["status"] == "AUTHORIZING" and data["errorCode"] == "AUTHORIZATION_PENDING"
    # 尽管 GET 拥有登录令牌，刷新状态也只能核对原命令。
    read = await runs.get_run(state, run_id, "Bearer user", "20", "view")
    assert read["report"] is None and state.business.create_grant.await_count == 1
    assert state.business.lookup_grant.await_count == 2
    state.store.authorize.assert_not_awaited()
    # 一旦 Java 回执到达，刷新原调查就能排队，全程仅发过一次申请。
    state.business.lookup_grant.side_effect = None
    data = await runs.get_run(state, run_id, "Bearer user", "20", "view-again")
    assert data["status"] == "QUEUED" and state.business.create_grant.await_count == 1


async def test_only_explicit_missing_receipt_can_reissue(scene):
    """参数: 重复 POST 样本。返回: 无；明确查无原命令才允许补申请，查询超时必须等待。"""
    state = scene.state
    state.store.create.return_value = scene.row, False
    state.business.lookup_grant.side_effect = JavaClientError("BUSINESS_TIMEOUT", "超时", 503)
    result = await runs.create_run(state, scene.body, "Bearer user", "20", "retry")
    assert result["status"] == "AUTHORIZING"
    state.business.create_grant.assert_not_awaited()
    state.business.lookup_grant.side_effect = JavaClientError("RESOURCE_NOT_FOUND", "无回执", 404)
    result = await runs.create_run(state, scene.body, "Bearer user", "20", "retry")
    assert result["status"] == "QUEUED"
    assert state.business.create_grant.await_count == 1


@pytest.mark.parametrize(
    ("bad", "code"),
    [
        ({"tenantId": "11"}, "GRANT_SCOPE_MISMATCH"),
        ({"actorId": "300"}, "GRANT_SCOPE_MISMATCH"),
        ({"expiresAt": "2000-01-01T00:00:00Z"}, "GRANT_EXPIRED"),
        ({"generation": True}, "GRANT_RESPONSE_INVALID"),
        ({"expiresAt": "2000-01-01"}, "GRANT_RESPONSE_INVALID"),
    ],
)
async def test_invalid_grant_stays_out_of_queue(scene, bad, code):
    """参数: 授权回执中的错误字段和预期错误码。返回: 无；核查不能获得执行权。"""
    scene.state.business.create_grant.return_value = {**scene.grant, **bad}
    with pytest.raises(AppError) as caught:
        await runs.create_run(scene.state, scene.body, "Bearer user", "20", "trace")
    assert caught.value.code == code
    scene.state.store.authorization_error.assert_awaited_once_with(
        scene.row["run_id"], code, uncertain=False, http_status=caught.value.status
    )
    scene.state.store.authorize.assert_not_awaited()


async def test_current_report_steps_and_single_evidence(scene):
    """参数: 已完成且拥有全部字段权限的核查。返回: 无；只取已落库的报告、步骤和引用。"""
    state, run_id = scene.state, scene.row["run_id"]
    scene.row.update(status="SUCCEEDED", basis_hash="basis-A", grant_ciphertext=b"sealed")
    answer = await runs.get_run(state, run_id, "Bearer user", "20", "view")
    assert answer["report"]["summary"] == scene.report["summary"]
    assert "sourceEvidenceIds" not in answer["report"]
    state.store.evidence.assert_not_awaited()
    timeline = await runs.get_steps(state, run_id, "Bearer user", "20", "steps")
    assert timeline["steps"][0]["status"] == "SUCCEEDED"
    fact = scene.evidence[0]
    reply = await runs.get_evidence(state, run_id, fact["evidenceId"], "Bearer user", "20", "fact")
    assert reply["sourceKey"] == "REFUND:8" and reply["value"] == "UNKNOWN"
    state.store.evidence.assert_awaited_once_with(run_id, fact["evidenceId"])
    assert state.business.view.await_count == state.iam.current_identity.await_count == 3
    state.business.create_grant.assert_not_awaited()


async def test_removed_field_blocks_summary_and_its_private_evidence(scene):
    """参数: 主管收窄了字段许可。返回: 无；整份摘要和受限字段都不能展示，其他字段仍可读。"""
    state, run_id = scene.state, scene.row["run_id"]
    scene.row.update(status="SUCCEEDED", basis_hash="basis-A", grant_ciphertext=b"sealed")
    scene.permission["allowedFields"].pop()  # 这项事实进入模型输入，但未在观察项中显式引用。
    with pytest.raises(AppError, match="当前不可见") as caught:
        await runs.get_run(state, run_id, "Bearer user", "20", "view")
    assert caught.value.status == 403
    with pytest.raises(AppError) as caught:
        await runs.get_evidence(
            state, run_id, scene.evidence[1]["evidenceId"], "Bearer user", "20", "fact"
        )
    assert caught.value.code == "EVIDENCE_NOT_FOUND"
    state.store.evidence.assert_not_awaited()


async def test_changed_basis_hides_stale_evidence_and_steps(scene):
    """参数: 原核查后 Java 案件依据已变。返回: 无；详情、步骤和点击引用均会撤下依据已失效的内容。"""
    state, run_id = scene.state, scene.row["run_id"]
    scene.row.update(status="SUCCEEDED", basis_hash="basis-A", grant_ciphertext=b"sealed")
    state.store.mark_stale.return_value = {**scene.row, "status": "STALE", "version": 2}
    scene.permission["basisHash"] = "basis-B"
    report = await runs.get_run(state, run_id, "Bearer user", "20", "view")
    evidence = await runs.get_evidence(state, run_id, uuid4(), "Bearer user", "20", "fact")
    steps = await runs.get_steps(state, run_id, "Bearer user", "20", "steps")
    assert report["status"] == evidence["status"] == steps["status"] == "STALE"
    assert report["report"] is None and steps["steps"] == [] and "value" not in evidence
    state.store.report.assert_not_called()
    state.store.evidence.assert_not_awaited()
    state.store.steps.assert_not_awaited()


async def test_cross_actor_and_iam_denial(scene):
    """参数: 错误查看回执或当前登录已无权限。返回: 无；身份不匹配时不查任何案件正文。"""
    state = scene.state
    scene.row.update(status="SUCCEEDED", basis_hash="basis-A", grant_ciphertext=b"sealed")
    scene.permission["actorId"] = "999"
    with pytest.raises(AppError) as caught:
        await runs.get_run(state, scene.row["run_id"], "Bearer user", "20", "view")
    assert caught.value.code == "VIEW_SCOPE_MISMATCH"
    state.store.report.assert_not_called()
    state.iam.current_identity.side_effect = JavaClientError("ACCESS_DENIED", "没有岗位权限", 403)
    with pytest.raises(JavaClientError):
        await runs.create_run(state, scene.body, "Bearer user", "20", "create")
    state.store.create.assert_not_awaited()


async def test_list_and_config_validation(scene):
    """参数: 任务分页与未配置模型环境。返回: 无；列表仍然可用，无法执行的新核查会明确报错。"""
    state = scene.state
    state.model_configured = False
    data = await runs.list_runs(state, 2, 5, "CASE_BRIEF", "Bearer user", "20", "list")
    state.store.list_owned.assert_awaited_once_with(scene.identity, 2, 5, "CASE_BRIEF")
    assert data["total"] == 1 and "report" not in data["records"][0]
    state.store.create.side_effect = AppError("MODEL_NOT_CONFIGURED", "尚未配置模型", 503)
    with pytest.raises(AppError) as caught:
        await runs.create_run(state, scene.body, "Bearer user", "20", "create")
    assert caught.value.code == "MODEL_NOT_CONFIGURED"
    assert state.store.create.await_args.kwargs["model_configured"] is False
