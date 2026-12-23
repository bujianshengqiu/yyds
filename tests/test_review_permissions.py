"""真实IAM客户端和HTTP契约验收：识读资格不能代替人工办理需要的售后操作权。"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from app.clients.iam_client import IamClient
from app.errors import AppError
from app.review import service
from app.review import store as reviews
from tests.test_review_rules import review_body
from tests.test_review_service import LOGIN
from tests.test_review_store import material_task
from tests.test_review_store import review_store as review_store
from tests.test_investigation_storage import employee


def permission_transport(calls, *, denied=False, changed_field=None):
    """参数: 请求记录、操作拒绝或身份变化情形。返回: 只模拟IAM HTTP响应的传输层。"""

    def respond(request):
        """参数: 正式IamClient发出的HTTP请求。返回: 对所申请权限作出的精确身份回执。"""
        assert request.url.path == "/internal/iam/access-decisions"
        assert request.headers["Authorization"] == LOGIN[0]
        assert request.headers["X-Service-Token"] == "test-service-only"
        assert request.headers["X-Trace-Id"] == LOGIN[2]
        body = json.loads(request.content)
        permission = body["permissionCode"]
        assert body["companyId"] == "4"
        assert permission in ("ai:case-brief", "aftersale:operate")
        calls.append(permission)
        if permission == "aftersale:operate" and denied:
            return httpx.Response(403, json={"code": "PERMISSION_DENIED", "data": None})
        identity = employee()
        if permission == "aftersale:operate" and changed_field is not None:
            identity[changed_field] = "999"
        return httpx.Response(
            200,
            json={
                "code": "SUCCESS",
                "data": {
                    "tenantId": identity["tenantId"],
                    "companyId": identity["companyId"],
                    "userId": identity["actorId"],
                    "permissions": [permission],
                },
            },
        )

    return httpx.MockTransport(respond)


def counts(store):
    """参数: 独立测试库。返回: 两张底稿表的行数，用于证明拒绝前后没有产生人工写入。"""
    with store.connect() as db:
        heads = db.execute("SELECT count(*) AS n FROM review_workbook").fetchone()["n"]
        revisions = db.execute("SELECT count(*) AS n FROM review_revision").fetchone()["n"]
    return heads, revisions


@pytest.mark.parametrize("operation", ["new_open", "open_receipt", "new_review", "review_receipt"])
async def test_read_permission_without_operate_never_writes_or_returns_receipt(
    review_store, monkeypatch, operation
):
    """参数: 专用PG、替换器和首次/重放入口。返回: AI识读许可通过但售后无权时先拒绝。"""
    store = review_store
    run = await material_task(store)
    open_body = {"requestId": str(uuid4())}
    opened, body = None, None
    if operation != "new_open":
        opened = await reviews.open_workbook(store, employee(), run, open_body["requestId"])
    if operation in ("new_review", "review_receipt"):
        workbook = await reviews.get_workbook(store, employee(), opened["workbookId"])
        body = review_body(workbook, run["result"]["candidates"][0])
    if operation == "review_receipt":
        await reviews.apply_change(
            store, employee(), opened["workbookId"], "review", body, run["result"]
        )
    before = counts(store)
    find_open = AsyncMock(wraps=reviews.find_open_receipt)
    find_change = AsyncMock(wraps=reviews.find_receipt)
    material_view = AsyncMock(side_effect=AssertionError("无操作权时不能查材料正文"))
    monkeypatch.setattr(reviews, "find_open_receipt", find_open)
    monkeypatch.setattr(reviews, "find_receipt", find_change)
    monkeypatch.setattr(service.materials, "get_run", material_view)
    calls = []
    async with httpx.AsyncClient(transport=permission_transport(calls, denied=True)) as http:
        state = SimpleNamespace(
            store=store, iam=IamClient("http://iam.test", "test-service-only", http)
        )
        with pytest.raises(AppError) as stopped:
            if operation in ("new_open", "open_receipt"):
                await service.open_workbook(state, run["run_id"], open_body, *LOGIN)
            else:
                await service.change_workbook(state, opened["workbookId"], "review", body, *LOGIN)
    assert stopped.value.code == "PERMISSION_DENIED" and stopped.value.status == 403
    assert calls == ["ai:case-brief", "aftersale:operate"] and counts(store) == before
    find_open.assert_not_awaited()
    find_change.assert_not_awaited()
    material_view.assert_not_awaited()


@pytest.mark.parametrize("field", ["tenantId", "companyId", "actorId"])
@pytest.mark.parametrize("operation", ["open", "review"])
async def test_permission_receipts_must_confirm_the_same_identity(
    review_store, monkeypatch, field, operation
):
    """参数: 专用PG、变化身份维度及写入口。返回: 两份许可员工或范围不同，不能取旧写回执。"""
    store = review_store
    run = await material_task(store)
    open_body = {"requestId": str(uuid4())}
    opened = await reviews.open_workbook(store, employee(), run, open_body["requestId"])
    workbook = await reviews.get_workbook(store, employee(), opened["workbookId"])
    body = review_body(workbook, run["result"]["candidates"][0])
    await reviews.apply_change(
        store, employee(), opened["workbookId"], "review", body, run["result"]
    )
    before = counts(store)
    denied_view = AsyncMock(side_effect=AssertionError("身份变化后不能查询材料"))
    monkeypatch.setattr(service.materials, "get_run", denied_view)
    calls = []
    async with httpx.AsyncClient(
        transport=permission_transport(calls, changed_field=field)
    ) as http:
        state = SimpleNamespace(
            store=store, iam=IamClient("http://iam.test", "test-service-only", http)
        )
        with pytest.raises(AppError) as stopped:
            if operation == "open":
                await service.open_workbook(state, run["run_id"], open_body, *LOGIN)
            else:
                await service.change_workbook(state, opened["workbookId"], "review", body, *LOGIN)
    # 公司错误已被真实IAM客户端拒绝；租户和员工在人工服务的两份许可比较处拒绝。
    expected = "IAM_SCOPE_MISMATCH" if field == "companyId" else "IAM_IDENTITY_CHANGED"
    assert stopped.value.code == expected and counts(store) == before
    assert calls == ["ai:case-brief", "aftersale:operate"]
    denied_view.assert_not_awaited()


async def test_read_only_view_does_not_require_after_sale_operate(review_store, monkeypatch):
    """参数: 专用PG与替换器。返回: 只读仍只核识读资格与材料当前查看，不扩大为写权限要求。"""
    store = review_store
    run = await material_task(store)
    opened = await reviews.open_workbook(store, employee(), run, uuid4())
    view = AsyncMock(
        return_value={"status": "SUCCEEDED", "freshness": "CURRENT", "report": run["result"]}
    )
    monkeypatch.setattr(service.materials, "get_run", view)
    calls = []
    async with httpx.AsyncClient(transport=permission_transport(calls, denied=True)) as http:
        state = SimpleNamespace(
            store=store, iam=IamClient("http://iam.test", "test-service-only", http)
        )
        result = await service.get_workbook(state, opened["workbookId"], *LOGIN)
    assert calls == ["ai:case-brief"] and result["currentReport"] == run["result"]
    view.assert_awaited_once()


async def test_both_permissions_allow_open_and_safe_retry(review_store, monkeypatch):
    """参数: 专用PG与替换器。返回: 同一身份的两项许可允许开单，每次回执重放也重新验两项。"""
    store = review_store
    run = await material_task(store)
    view = AsyncMock(
        return_value={"status": "SUCCEEDED", "freshness": "CURRENT", "report": run["result"]}
    )
    monkeypatch.setattr(service.materials, "get_run", view)
    calls = []
    async with httpx.AsyncClient(transport=permission_transport(calls)) as http:
        state = SimpleNamespace(
            store=store, iam=IamClient("http://iam.test", "test-service-only", http)
        )
        body = {"requestId": str(uuid4())}
        first = await service.open_workbook(state, run["run_id"], body, *LOGIN)
        second = await service.open_workbook(state, run["run_id"], body, *LOGIN)
    assert second == {**first, "replayed": True} and counts(store) == (1, 1)
    assert calls == ["ai:case-brief", "aftersale:operate"] * 2
    view.assert_awaited_once()
