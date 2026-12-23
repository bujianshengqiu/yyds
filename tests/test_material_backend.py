"""真实 PostgreSQL 上验证材料双授权、组合依据、当前查看和部分失败的恢复。"""

import asyncio
import hashlib
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4, uuid5

import pytest
from PIL import Image

from app.errors import AppError
from app.materials import service
from app.materials import store as material_store
from app.materials.client import external_id
from app.materials.files import render_material
from app.schemas.material import MaterialControlRequest, MaterialRunRequest
from tests.test_investigation_storage import employee

MATERIAL_BASIS = "a" * 64
REFERENCE_BASIS = "b" * 64


def reference_receipt(code):
    """参数: 固定单据工具名。返回: 同版完整背景和真实交付子集，供原件识读后的确定性比较。"""
    values = [
        ("CASE:38", "case.status", "COLLECTING"),
        ("ORDER:1", "purchase.modelCode", "QH-W20"),
        ("DEVICE:1", "device.serialNo", "SN-TEST-001"),
        ("DEVICE:1", "device.snNamespace", "QINGHE"),
        ("DELIVERY:1", "delivery.serialNo", "SN-TEST-001"),
        ("DELIVERY:1", "delivery.snNamespace", "QINGHE"),
        ("DELIVERY:1", "delivery.isCurrent", True),
        ("DELIVERY:1", "delivery.status", "DELIVERED"),
        ("DELIVERY:1", "delivery.deliveredAt", "2026-11-20T00:00:00+00:00"),
    ]
    return {
        "basisHash": REFERENCE_BASIS,
        "complete": True,
        "projectionVersion": "CASE_BRIEF_V1",
        "observedAt": datetime.now(UTC).isoformat(),
        "blockerIds": [],
        "requiredObservations": [],
        "allowedSuggestedActions": [],
        "facts": [
            {
                "sourceKey": source,
                "sourceVersion": "1",
                "fieldPath": field,
                "value": value,
                "allowedUsages": ["CASE_SUMMARY"],
            }
            for source, field, value in values
            if code == "case-context" or field.startswith("delivery.")
        ],
    }


class FakeMaterialClient:
    """不访问真实Java或对象服务，保留两份独立授权、回执未知及当前权限变化语义。"""

    def __init__(self):
        """参数: 无。返回: 无，准备一份可以实际转换的PNG和可重复的双授权平台。"""
        image = Image.new("RGB", (120, 80), "white")
        output = BytesIO()
        image.save(output, format="PNG")
        self.raw = output.getvalue()
        self.source = {
            "materialId": "2",
            "materialType": "NAMEPLATE",
            "sourceKind": "CUSTOMER",
            "objectVersionId": "object-v1",
            "sourceHash": hashlib.sha256(self.raw).hexdigest(),
            "sourceSize": len(self.raw),
            "mediaType": "image/png",
            "reviewStatus": "UNREVIEWED",
            "replacesMaterialId": None,
        }
        self.issued = {}
        self.creates, self.lookups, self.revocations = [], [], []
        self.reference_calls, self.validations = [], []
        self.fail_reference = None
        self.lookup_expired = False
        self.stale = False
        self.denied = False
        self.material_basis = MATERIAL_BASIS

    async def create(self, run, part, form, authorization):
        """参数: 原分项申请。返回: 单份真实形状回执；可模拟参考授权已签但响应丢失。"""
        self.creates.append(part["role"])
        if part["role"] == "REFERENCE" and self.fail_reference == "DENIED":
            raise AppError("PERMISSION_DENIED", "参考读取无权", 403)
        generation = part["expected_generation"] + 1
        grant = {
            "runId": str(part["external_run_id"]),
            "grantId": str(uuid5(part["external_run_id"], str(generation))),
            "caseId": run["case_id"],
            "tenantId": run["tenant_id"],
            "companyId": run["company_id"],
            "actorId": run["actor_id"],
            "generation": generation,
            "status": "ACTIVE",
            "expiresAt": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            "toolProfile": "MATERIAL_EXTRACT_V1" if part["role"] == "MATERIAL" else "CASE_BRIEF_V1",
        }
        if part["role"] == "MATERIAL":
            grant.update(
                basisHash=self.material_basis,
                projectionVersion="MATERIAL_INPUT_V1",
                materialScope={
                    "caseVersion": form["expectedCaseVersion"],
                    "materials": [self.source],
                },
            )
        self.issued[str(part["command_id"])] = deepcopy(grant)
        if part["role"] == "REFERENCE" and self.fail_reference == "TIMEOUT":
            raise AppError("BUSINESS_TIMEOUT", "参考签发响应丢失", 503)
        return grant

    async def lookup(self, run, part, form):
        """参数: 原命令。返回: 仍有效的已签回执，过期时明确不能用它当历史档案。"""
        self.lookups.append(part["role"])
        if self.lookup_expired:
            raise AppError("GRANT_EXPIRED", "原委托已到期", 403)
        if str(part["command_id"]) not in self.issued:
            raise AppError("RESOURCE_NOT_FOUND", "该命令未签发", 404)
        return deepcopy(self.issued[str(part["command_id"])])

    async def state(self, run, role, authorization):
        """参数: 当前本人及原Java任务。返回: 最新授权元数据，过期时也可用于撤销原授权。"""
        rows = [r for r in self.issued.values() if r["runId"] == external_id(run["run_id"], role)]
        if not rows:
            raise AppError("RESOURCE_NOT_FOUND", "尚未签发", 404)
        row = max(rows, key=lambda item: item["generation"])
        return {
            "runId": row["runId"],
            "caseId": row["caseId"],
            "toolProfile": row["toolProfile"],
            "latestGeneration": row["generation"],
            "latestGrantId": row["grantId"],
            "expiresAt": row["expiresAt"],
            "status": "ACTIVE",
            "expired": self.lookup_expired,
        }

    async def reference_tool(self, run, grant, code, operation, basis):
        """参数: 子任务授权、工具和单据摘要。返回: 同版Java原回执，绝不接收组合摘要。"""
        assert grant["runId"] == external_id(run["run_id"], "REFERENCE")
        assert basis == (None if code == "case-context" else REFERENCE_BASIS)
        self.reference_calls.append(code)
        return reference_receipt(code)

    async def validate(self, run, binding):
        """参数: 同任务双域绑定。返回: 当前核验时间；模拟依据变更时整笔停止。"""
        assert binding["materialBasisHash"] == MATERIAL_BASIS
        assert binding["referenceBasisHash"] == REFERENCE_BASIS
        self.validations.append((binding["materialBasisHash"], binding["referenceBasisHash"]))
        if self.stale:
            raise AppError("MATERIAL_BASIS_CHANGED", "材料已变化", 409)
        return datetime.now(UTC)

    async def read(self, run, binding, source):
        """参数: 原清单中的材料。返回: 只在当前内存使用的临时读取许可。"""
        return {**source, "readUrl": "https://objects.test/private/synthetic?versionId=object-v1"}

    async def download(self, permit):
        """参数: 临时许可。返回: 本例实际可渲染原件。"""
        return self.raw

    async def view(self, run, binding, authorization):
        """参数: 当前本人和原双域依据。返回: 无，或明确的当前权限/依据错误。"""
        if self.stale:
            raise AppError("MATERIAL_BASIS_CHANGED", "原件已更新", 409)
        if self.denied:
            raise AppError("MATERIAL_VIEW_DENIED", "当前单据字段不可见", 403)

    async def revoke(self, run, grant):
        """参数: 一份已核实目标授权。返回: 无，保存实际撤销的授权号用于断言。"""
        self.revocations.append(grant["grantId"])


def material_runtime(store):
    """参数: 原真实Store。返回: 本人身份、真实材料服务和受控Java替身的运行资源。"""
    iam = AsyncMock()
    iam.current_identity.return_value = employee()
    return SimpleNamespace(
        store=store,
        iam=iam,
        material_client=FakeMaterialClient(),
        materials_enabled=True,
        vision_configured=True,
        vision_snapshot={"provider": "test", "name": "vision-test", "maxOutputTokens": 1024},
    )


async def queued_material(store):
    """参数: 隔离测试库。返回: 资源、已领取任务和原提交体，供真实图与检查点测试复用。"""
    runtime = material_runtime(store)
    body = MaterialRunRequest(
        requestId=uuid4(), caseId="38", expectedCaseVersion=1, materialIds=["2"]
    )
    data = await service.create_run(runtime, body, "Bearer staff", "4", "test-material")
    run = await store.claim("material-test", UUID(data["runId"]))
    return runtime, run, body


@pytest.mark.integration
async def test_partial_authorization_is_saved_before_lookup_recovery(store):
    """参数: 测试库。返回: 无，第一份到手即入库；第二份超时后只查原命令，不重发签发。"""
    runtime = material_runtime(store)
    runtime.material_client.fail_reference = "TIMEOUT"
    body = MaterialRunRequest(
        requestId=uuid4(), caseId="38", expectedCaseVersion=1, materialIds=["2"]
    )
    data = await service.create_run(runtime, body, "Bearer staff", "4", "partial")
    run = await store.owned(UUID(data["runId"]), employee())
    parts = await material_store.parts(store, run)
    assert run["status"] == "AUTHORIZING"
    assert {p["role"]: p["status"] for p in parts} == {
        "MATERIAL": "SUCCEEDED",
        "REFERENCE": "UNKNOWN",
    }
    assert next(p for p in parts if p["role"] == "MATERIAL")["receipt"]["grantId"]
    runtime.material_client.fail_reference = None
    again = await service.create_run(runtime, body, "Bearer staff", "4", "retry")
    assert again["status"] == "QUEUED" and again["runId"] == data["runId"]
    assert runtime.material_client.creates == ["MATERIAL", "REFERENCE"]
    assert runtime.material_client.lookups == ["REFERENCE"]


@pytest.mark.integration
async def test_reference_rejection_can_renew_two_independent_generations(store):
    """参数: 测试库。返回: 无，材料已有一代、参考尚无授权时，续权分别使用一代和零代。"""
    runtime = material_runtime(store)
    runtime.material_client.fail_reference = "DENIED"
    body = MaterialRunRequest(
        requestId=uuid4(), caseId="38", expectedCaseVersion=1, materialIds=["2"]
    )
    data = await service.create_run(runtime, body, "Bearer staff", "4", "denied")
    assert data["status"] == "WAIT_AUTH"
    runtime.material_client.fail_reference = None
    command = MaterialControlRequest(requestId=uuid4(), expectedVersion=data["version"])
    result = await service.continue_run(
        runtime, UUID(data["runId"]), command, "Bearer staff", "4", "renew"
    )
    assert result["status"] == "QUEUED" and result["commandStatus"] == "SUCCEEDED"
    run = await store.owned(UUID(data["runId"]), employee())
    parts = await material_store.parts(store, run, command.requestId)
    assert {p["role"]: p["receipt"]["generation"] for p in parts} == {"MATERIAL": 2, "REFERENCE": 1}
    before = len(runtime.material_client.creates)
    await service.continue_run(runtime, run["run_id"], command, "Bearer staff", "4", "retry")
    assert len(runtime.material_client.creates) == before


@pytest.mark.integration
async def test_expired_unknown_receipt_still_needs_real_revocation(store):
    """参数: 测试库。返回: 无，lookup过期不等于未签发；本人当前state取到目标后两份都实际撤销。"""
    runtime = material_runtime(store)
    runtime.material_client.fail_reference = "TIMEOUT"
    body = MaterialRunRequest(
        requestId=uuid4(), caseId="38", expectedCaseVersion=1, materialIds=["2"]
    )
    first = await service.create_run(runtime, body, "Bearer staff", "4", "cancel")
    runtime.material_client.lookup_expired = True
    current = await service.get_run(runtime, UUID(first["runId"]), "Bearer staff", "4", "lookup")
    assert current["status"] == "WAIT_AUTH"
    command = MaterialControlRequest(requestId=uuid4(), expectedVersion=current["version"])
    done = await service.cancel_run(
        runtime, UUID(first["runId"]), command, "Bearer staff", "4", "cancel"
    )
    assert done["status"] == "CANCELLED" and done["commandStatus"] == "SUCCEEDED"
    assert len(set(runtime.material_client.revocations)) == 2


@pytest.mark.integration
async def test_composite_basis_pages_and_current_view(store):
    """参数: 测试库。返回: 无，原Java回执保留原摘要，父任务存组合摘要，删页与失权都不能读图。"""
    runtime, run, _ = await queued_material(store)
    binding = await service.read_reference(runtime, run)
    assert binding["trustedExpected"]["status"] == "AVAILABLE"
    assert run["basis_hash"] not in {MATERIAL_BASIS, REFERENCE_BASIS}
    assert (
        run["max_model_calls"] == 6
        and run["max_tokens"] == 128000
        and run["max_active_ms"] == 360000
    )
    with store.connect() as db:
        attempts = db.execute("SELECT * FROM attempt WHERE run_id=%s", (run["run_id"],)).fetchall()
    for attempt in attempts:
        saved = store.decrypt(
            attempt["result_ciphertext"], f"{run['run_id']}:attempt:{attempt['attempt_id']}"
        )
        assert saved["basisHash"] == REFERENCE_BASIS
    assert {f["basisHash"] for f in await store.evidence(run["run_id"])} == {run["basis_hash"]}
    pages = render_material(runtime.material_client.raw, runtime.material_client.source)
    await material_store.save_pages(store, run, pages)
    report = {
        "basisHash": run["basis_hash"],
        "pages": [{k: v for k, v in pages[0].items() if k != "png"}],
    }
    await store.publish(run, report, datetime.now(UTC))
    shown = await service.get_page(
        runtime, run["run_id"], UUID(pages[0]["pageId"]), "Bearer staff", "4", "page"
    )
    assert shown["content"] == pages[0]["png"]
    runtime.material_client.denied = True
    with pytest.raises(AppError, match="不可见"):
        await service.get_page(
            runtime, run["run_id"], UUID(pages[0]["pageId"]), "Bearer staff", "4", "denied"
        )
    runtime.material_client.denied = False
    with store.connect() as db:
        db.execute("DELETE FROM material_page WHERE run_id=%s", (run["run_id"],))
    with pytest.raises(AppError, match="清单不完整"):
        await material_store.load_pages(store, run)
    runtime.material_client.stale = True
    hidden = await service.get_run(runtime, run["run_id"], "Bearer staff", "4", "stale")
    assert hidden["status"] == "STALE" and hidden["report"] is None


@pytest.mark.integration
async def test_duplicate_input_and_cross_actor_never_change_material_scope(store):
    """参数: 测试库。返回: 无，同请求号换材料被拒绝，其他员工不能取得原任务输入或报告。"""
    runtime, run, body = await queued_material(store)
    changed = body.model_copy(update={"materialIds": ["3"]})
    with pytest.raises(AppError) as conflict:
        await service.create_run(runtime, changed, "Bearer staff", "4", "conflict")
    assert conflict.value.code == "IDEMPOTENCY_CONFLICT"
    runtime.iam.current_identity.return_value = {**employee(), "actorId": "99"}
    with pytest.raises(AppError) as denied:
        await service.get_run(runtime, run["run_id"], "Bearer other", "4", "other")
    assert denied.value.code == "RUN_NOT_FOUND"


def test_expected_device_requires_same_record_version_and_unique_current_delivery():
    """参数: 无。返回: 无，不能混接生产批号与不同版本命名空间，也不能在多个当前交付中任选。"""
    context, delivery = reference_receipt("case-context"), reference_receipt("delivery-chain")
    assert service.trusted_expected(context, delivery)["status"] == "AVAILABLE"
    changed = deepcopy(context)
    next(f for f in changed["facts"] if f["fieldPath"] == "device.snNamespace")["sourceVersion"] = (
        "2"
    )
    assert service.trusted_expected(changed, delivery)["status"] == "AMBIGUOUS"
    another = deepcopy(delivery["facts"])
    for fact in another:
        fact["sourceKey"] = "DELIVERY:2"
    delivery["facts"].extend(another)
    assert service.trusted_expected(context, delivery)["status"] == "AMBIGUOUS"


@pytest.mark.integration
async def test_one_revoke_timeout_does_not_skip_the_other_grant(store):
    """参数: 测试库。返回: 无，第一份撤权回执未知时仍撤第二份，原取消命令重试只补未完成项。"""
    runtime, run, _ = await queued_material(store)
    original = runtime.material_client.revoke
    fail = True

    async def revoke(current, grant):
        """参数: 已核实的撤销目标。返回: 无；仅主材料撤权第一次模拟响应超时。"""
        if fail and grant["toolProfile"] == "MATERIAL_EXTRACT_V1":
            raise AppError("BUSINESS_TIMEOUT", "撤权回执未知", 503)
        await original(current, grant)

    runtime.material_client.revoke = revoke
    command = MaterialControlRequest(requestId=uuid4(), expectedVersion=run["version"])
    pending = await service.cancel_run(
        runtime, run["run_id"], command, "Bearer staff", "4", "cancel"
    )
    assert pending["status"] == "CANCEL_PENDING"
    assert len(runtime.material_client.revocations) == 1
    fail = False
    done = await service.cancel_run(runtime, run["run_id"], command, "Bearer staff", "4", "retry")
    assert done["status"] == "CANCELLED" and len(set(runtime.material_client.revocations)) == 2


@pytest.mark.integration
async def test_inflight_grant_not_found_cannot_finish_cancellation(store):
    """参数: 测试库。返回: 无，在途签发此刻查不到不等于未签发，迟到授权保存后仍必须撤销。"""
    runtime = material_runtime(store)
    entered, release = asyncio.Event(), asyncio.Event()
    original = runtime.material_client.create

    async def delayed_create(run, part, form, authorization):
        """参数: 已登记且在途的参考分项。返回: 等取消开始后才提交的授权回执。"""
        if part["role"] == "REFERENCE":
            entered.set()
            await release.wait()
        return await original(run, part, form, authorization)

    runtime.material_client.create = delayed_create
    body = MaterialRunRequest(
        requestId=uuid4(), caseId="38", expectedCaseVersion=1, materialIds=["2"]
    )
    creating = asyncio.create_task(service.create_run(runtime, body, "Bearer staff", "4", "create"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        with store.connect() as db:
            row = db.execute(
                "SELECT run_id FROM run WHERE request_id=%s", (body.requestId,)
            ).fetchone()
        run = await store.owned(row["run_id"], employee())
        command = MaterialControlRequest(requestId=uuid4(), expectedVersion=run["version"])
        pending = await service.cancel_run(
            runtime, run["run_id"], command, "Bearer staff", "4", "cancel"
        )
        assert pending["status"] == "CANCEL_PENDING"
    finally:
        release.set()
        await creating
    current = await store.owned(run["run_id"], employee())
    assert current["status"] == "CANCEL_PENDING"
    done, receipt = await service.reconcile_cancellation(runtime, current, "cleanup")
    assert done["status"] == "CANCELLED" and receipt["status"] == "SUCCEEDED"
    assert len(set(runtime.material_client.revocations)) == 2


@pytest.mark.integration
async def test_material_readiness_checks_required_columns(store):
    """参数: 测试库。返回: 无，启用材料能力时缺少标准页密文字段明确指向应补的SQL迁移。"""
    assert len((await material_store.readiness(store))["materialTables"]) == 3
    with store.connect() as db:
        db.execute("ALTER TABLE material_page DROP COLUMN png_ciphertext")
    with pytest.raises(AppError) as missing:
        await material_store.readiness(store)
    assert missing.value.code == "MATERIAL_SCHEMA_NOT_READY"
    assert "sql/materials/materials.sql" in str(missing.value)
