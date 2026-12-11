"""只核对材料首签中断恢复与运行规则冻结，不访问真实数据库或模型。"""

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4, uuid5

import pytest
from pydantic import SecretStr

from app import investigation_resources as environment
from app.errors import AppError
from app.jobs import service


@pytest.fixture
def pending_material():
    """参数: 无。返回: 主授权曾中断、材料尚未登记的本人任务、固定输入及资源替身。"""
    run_id = str(uuid4())
    material_run = str(uuid5(UUID(run_id), "selected-materials"))
    row = {
        "run_id": run_id,
        "case_id": "56",
        "company_id": "4",
        "runtime_ciphertext": None,
        "input_ciphertext": {"materialIds": ["90"]},
        "authorization_commands": [],
    }
    request = {
        "caseId": "56",
        "companyId": "4",
        "materialIds": ["90"],
        "authorization": "Bearer test.signature",
    }
    store = SimpleNamespace(
        open=lambda value, context: value,
        authorization_command=AsyncMock(side_effect=lambda row, command: command),
    )
    resources = {
        "jobs": store,
        "http": object(),
        "settings": SimpleNamespace(
            business_base_url="http://java.test", ai_service_token=SecretStr("test-service")
        ),
    }
    return row, request, resources, material_run


async def test_first_material_grant_can_be_created_during_explicit_renewal(
    pending_material, monkeypatch
):
    """参数: Java明确没有材料子授权且本地未登记。返回: 无；本人续权可同时补齐首次材料授权。"""
    row, request, resources, child = pending_material
    monkeypatch.setattr(
        service, "post_java", AsyncMock(side_effect=AppError("RESOURCE_NOT_FOUND", "无授权", 404))
    )
    renewal = str(uuid4())
    command = await service.authorization_command(
        row, child, request, "trace", resources, renewal, case_version=6
    )
    assert command == {
        "runId": child,
        "commandId": str(uuid5(UUID(child), f"continue:{renewal}")),
        "expectedGrantGeneration": 0,
        "expectedCaseVersion": 6,
    }
    resources["jobs"].authorization_command.assert_awaited_once_with(row, command)


async def test_uncertain_first_material_command_is_replayed_exactly(pending_material, monkeypatch):
    """参数: 原初次材料命令已登记但Java尚未确认。返回: 无；原编号、代次、案件版本都必须保留。"""
    row, request, resources, child = pending_material
    original = {
        "runId": child,
        "commandId": str(uuid5(UUID(child), "grant-create")),
        "expectedGrantGeneration": 0,
        "expectedCaseVersion": 6,
    }
    row["authorization_commands"] = [original]
    monkeypatch.setattr(
        service, "post_java", AsyncMock(side_effect=AppError("RESOURCE_NOT_FOUND", "无授权", 404))
    )
    command = await service.authorization_command(
        row, child, request, "trace", resources, str(uuid4()), case_version=6
    )
    assert command is original
    resources["jobs"].authorization_command.assert_not_awaited()
    with pytest.raises(AppError) as changed:
        await service.authorization_command(
            row, child, request, "trace", resources, str(uuid4()), case_version=7
        )
    assert changed.value.code == "MATERIAL_BASIS_CHANGED"


@pytest.mark.parametrize(
    "cause",
    ["known_grant", "different_case", "different_company", "different_material", "more_commands"],
)
async def test_missing_child_never_resets_known_scope(pending_material, monkeypatch, cause):
    """参数: 已知授权或范围不符。返回: 无；404不能成为重置原授权或更换材料的理由。"""
    row, request, resources, child = pending_material
    if cause == "known_grant":
        row["runtime_ciphertext"] = {"materialGrant": {"grantId": str(uuid4())}}
    elif cause == "different_case":
        request["caseId"] = "999"
    elif cause == "different_company":
        request["companyId"] = "999"
    elif cause == "different_material":
        request["materialIds"] = ["999"]
    else:
        row["authorization_commands"] = [
            {
                "runId": child,
                "commandId": str(uuid4()),
                "expectedGrantGeneration": generation,
                "expectedCaseVersion": 6,
            }
            for generation in (0, 1)
        ]
    monkeypatch.setattr(
        service, "post_java", AsyncMock(side_effect=AppError("RESOURCE_NOT_FOUND", "无授权", 404))
    )
    with pytest.raises(AppError):
        await service.authorization_command(
            row, child, request, "trace", resources, str(uuid4()), case_version=6
        )
    resources["jobs"].authorization_command.assert_not_awaited()


@pytest.mark.parametrize(
    "code,status",
    [("RESOURCE_NOT_FOUND", 503), ("BUSINESS_UNAVAILABLE", 404), ("PERMISSION_DENIED", 403)],
)
async def test_only_exact_business_missing_receipt_allows_first_child(
    pending_material, monkeypatch, code, status
):
    """参数: 通信失败或岗位拒绝。返回: 无；不能把不明回执、不同404或无权限当成从未签发。"""
    row, request, resources, child = pending_material
    monkeypatch.setattr(service, "post_java", AsyncMock(side_effect=AppError(code, "test", status)))
    with pytest.raises(AppError) as failure:
        await service.authorization_command(
            row, child, request, "trace", resources, str(uuid4()), case_version=6
        )
    assert failure.value.code == code
    resources["jobs"].authorization_command.assert_not_awaited()


async def test_missing_primary_grant_is_not_replaced_with_generation_zero(
    pending_material, monkeypatch
):
    """参数: 查不到主运行授权。返回: 无；仅材料子运行允许补首次登记，主授权丢失仍明确失败。"""
    row, request, resources, _ = pending_material
    monkeypatch.setattr(
        service, "post_java", AsyncMock(side_effect=AppError("RESOURCE_NOT_FOUND", "无授权", 404))
    )
    with pytest.raises(AppError) as failure:
        await service.authorization_command(
            row, str(row["run_id"]), request, "trace", resources, str(uuid4())
        )
    assert failure.value.code == "RESOURCE_NOT_FOUND"
    resources["jobs"].authorization_command.assert_not_awaited()


async def test_restoration_hash_changes_with_material_rules_and_checkpoint_implementation(
    monkeypatch,
):
    """参数: 模型和知识资源替身。返回: 无；关键规则改变后不能沿用原运行摘要。"""
    settings = SimpleNamespace(
        materials_enabled=False,
        vision_enabled=False,
        investigation_jobs_enabled=False,
        debug_timeouts_enabled=False,
        model_dump=lambda **kwargs: {"investigation_jobs_enabled": False},
    )
    model = SimpleNamespace(
        name="test-model",
        timeout_seconds=10,
        temperature=0,
        public_endpoint=lambda: "https://model.test",
        snapshot=lambda name, endpoint: {"name": name, "endpoint": endpoint},
    )

    @asynccontextmanager
    async def knowledge(settings, http):
        """参数: 本地假配置和空HTTP连接。返回: 禁用知识资源，不接入外部系统。"""
        yield {"knowledge": None}

    monkeypatch.setattr(environment, "InvestigationSettings", lambda **kwargs: settings)
    monkeypatch.setattr(environment, "ModelSettings", lambda **kwargs: model)
    monkeypatch.setattr(environment, "build_model", lambda settings: object())
    monkeypatch.setattr(environment, "knowledge_resources", knowledge)
    async with environment.investigation_resources() as resources:
        original = resources["runtimeHash"]
    async with environment.investigation_resources() as resources:
        assert original == resources["runtimeHash"]

    actual_read = Path.read_bytes
    for suffix in (
        "materials/rules.py",
        "knowledge/answer_rules.py",
        "knowledge/vectors.py",
        "knowledge/search.py",
        "knowledge/search_store.py",
        "schemas/case_investigation.py",
        "jobs/checkpoints.py",
        "jobs/worker.py",
        "jobs/service.py",
        "jobs/store.py",
    ):

        def changed_bytes(path, selected=suffix):
            """参数: 实际源文件路径。返回: 仅指定规则的模拟变更，不修改任何工程文件。"""
            data = actual_read(path)
            return data + b"\n# changed-rule" if path.as_posix().endswith(selected) else data

        monkeypatch.setattr(Path, "read_bytes", changed_bytes)
        async with environment.investigation_resources() as resources:
            assert resources["runtimeHash"] != original, suffix
