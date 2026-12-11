"""断点调试只放宽本地等待，不连接真实模型、Java、数据库或Milvus。"""

import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

from app import investigation_main, investigation_resources
from app.api import case_investigations
from app.investigation_settings import InvestigationSettings
from app.knowledge.runtime import KnowledgeWorkerSettings, knowledge_resources
from app.knowledge.settings import index_config
from app.knowledge.vectors import HYBRID_PROFILE, KnowledgeVectors
from app.persistence.store import Store


@pytest.fixture
def isolated_settings(monkeypatch, tmp_path):
    """参数: 临时目录及环境隔离工具。返回: 无；全程只使用合成凭据与本机假地址。"""
    monkeypatch.setenv("QH_ENV_FILE", str(tmp_path / "absent.env"))
    values = {
        "QH_AI_SERVICE_TOKEN": "java-test-" + "a" * 32,
        "QH_MODEL_API_KEY": "synthetic-test-key",
        "QH_KNOWLEDGE_ENABLED": "true",
        "QH_KNOWLEDGE_BUILD_TOKEN": "build-test-" + "b" * 32,
        "QH_OBJECT_BUCKET": "knowledge-test",
        "QH_OBJECT_ORIGIN": "http://localhost:9000",
        "QH_MILVUS_URI": "http://localhost:19530",
        "QH_DEV_VM_HOST": "",
        "QH_PG_PASSWORD": "synthetic-password",
        "QH_STATE_AES_KEY_BASE64": base64.b64encode(b"x" * 32).decode(),
        "QH_DEBUG_TIMEOUTS_ENABLED": "false",
        "QH_DEBUG_TIMEOUT_SECONDS": "1800",
        "QH_MODEL_TIMEOUT_SECONDS": "45",
        "QH_RUN_TIMEOUT_SECONDS": "60",
        "QH_KNOWLEDGE_TIMEOUT_SECONDS": "120",
        "QH_MATERIALS_ENABLED": "true",
        "QH_VISION_ENABLED": "true",
        "QH_VISION_TIMEOUT_SECONDS": "45",
        "QH_INVESTIGATION_JOBS_ENABLED": "false",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)


@pytest.mark.parametrize("enabled", [False, True])
async def test_lifespan_passes_budget_to_all_sync_connections(
    isolated_settings, monkeypatch, enabled
):
    """参数: 调试开关。返回: 验证真实启动入口传递各层时限，关闭时保持正常默认值。"""
    monkeypatch.setenv("QH_DEBUG_TIMEOUTS_ENABLED", str(enabled).lower())
    monkeypatch.setattr(
        investigation_resources,
        "build_model",
        lambda settings: SimpleNamespace(timeout_seconds=settings.timeout_seconds),
    )
    application = investigation_main.create_app()
    async with investigation_main.lifespan(application):
        resources = application.state.investigation_resources
        assert resources["debugTimeoutSeconds"] == (1800 if enabled else None)
        assert resources["modelTimeout"] == (1800 if enabled else 45)
        assert resources["visionModel"].timeout_seconds == (1800 if enabled else 45)
        assert resources["http"].timeout.read == (1800 if enabled else 10)
        knowledge = resources["knowledge"]
        assert knowledge.external.timeout.read == (1800 if enabled else 45)
        assert knowledge.external.timeout.connect == (1800 if enabled else 5)
        assert knowledge.query_embedding_timeout_seconds == (1800 if enabled else 15)
        assert knowledge.operation_timeout_seconds == (1800 if enabled else 5)
        store = resources["store"]
        assert store.connect_timeout_seconds == (1800 if enabled else 5)
        assert store.statement_timeout_ms == (1800000 if enabled else 15000)
        assert index_config(HYBRID_PROFILE)["embeddingTimeoutSeconds"] == 45


@pytest.mark.parametrize("enabled, expected_lease", [(False, 30), (True, 1800)])
async def test_api_and_job_worker_share_finite_debug_lease(
    isolated_settings, monkeypatch, enabled, expected_lease
):
    """参数: 调试开关。返回: 共用资源使用同一有限租约，避免暂停整个进程时被误接管。"""
    monkeypatch.setenv("QH_DEBUG_TIMEOUTS_ENABLED", str(enabled).lower())
    monkeypatch.setenv("QH_INVESTIGATION_JOBS_ENABLED", "true")
    monkeypatch.setenv("QH_INVESTIGATION_LEASE_SECONDS", "30")
    monkeypatch.setattr(investigation_resources, "build_model", lambda settings: object())
    seen = []

    def create_store(dsn, key, lease_seconds):
        """参数: 真实启动配置传入的连接与租约。返回: 不连接数据库的启动检查替身。"""
        seen.append(lease_seconds)
        return SimpleNamespace(lease_seconds=lease_seconds, ready=AsyncMock())

    monkeypatch.setattr(investigation_resources, "JobStore", create_store)
    async with investigation_resources.investigation_resources() as resources:
        assert resources["jobs"].lease_seconds == expected_lease
        resources["jobs"].ready.assert_awaited_once()
    assert seen == [expected_lease]


async def test_worker_keeps_normal_limits_even_when_api_debug_enabled(
    isolated_settings, monkeypatch
):
    """参数: API调试环境。返回: 验证独立Worker不继承API调试期限或改变构建租约。"""
    monkeypatch.setenv("QH_DEBUG_TIMEOUTS_ENABLED", "true")
    base = KnowledgeWorkerSettings(_env_file=None)
    async with httpx.AsyncClient() as http:
        async with knowledge_resources(base, http) as resources:
            assert resources["knowledge"].operation_timeout_seconds == 5
            assert resources["knowledge"].query_embedding_timeout_seconds == 15
            assert resources["store"].statement_timeout_ms == 15000
            assert resources["store"].lease_seconds == 60


@pytest.mark.parametrize("enabled, expected", [(False, 504), (True, 200)])
@pytest.mark.parametrize("with_materials", [False, True])
async def test_api_uses_debug_budget_and_still_times_out_normally(
    isolated_settings, monkeypatch, enabled, expected, with_materials
):
    """参数: 开关与预期HTTP状态。返回: 经过实际API验证短正常预算超时，调试预算允许继续。"""
    monkeypatch.setenv("QH_DEBUG_TIMEOUTS_ENABLED", str(enabled).lower())
    monkeypatch.setenv("QH_KNOWLEDGE_TIMEOUT_SECONDS", "0.01")
    monkeypatch.setenv("QH_MATERIAL_TIMEOUT_SECONDS", "0.01")
    monkeypatch.setattr(investigation_resources, "build_model", lambda settings: SimpleNamespace())

    async def wait_for_result(*args):
        """参数: API传入的请求上下文。返回: 延迟后的合成结果，不调用外部业务。"""
        await asyncio.sleep(0.05)
        return {"caseId": "52"}

    monkeypatch.setattr(case_investigations, "investigate", wait_for_result)
    application = investigation_main.create_app()
    async with investigation_main.lifespan(application):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://test"
        ) as http:
            reply = await http.post(
                "/api/ai/case-investigations",
                json={
                    "caseId": "52",
                    "question": "查询公司指引",
                    "includeKnowledge": True,
                    "materialIds": ["101"] if with_materials else [],
                },
            )
    assert reply.status_code == expected
    if not enabled:
        assert reply.json()["code"] == "INVESTIGATION_TIMEOUT"


def test_debug_budget_is_finite_and_normal_cap_is_unchanged(isolated_settings, monkeypatch):
    """参数: 非法配置。返回: 验证调试不能无限等待，也没有放开正常预算的180秒上限。"""
    monkeypatch.setenv("QH_DEBUG_TIMEOUT_SECONDS", "3601")
    with pytest.raises(ValidationError):
        InvestigationSettings(_env_file=None)
    monkeypatch.setenv("QH_DEBUG_TIMEOUT_SECONDS", "1800")
    monkeypatch.setenv("QH_KNOWLEDGE_TIMEOUT_SECONDS", "181")
    with pytest.raises(ValidationError):
        InvestigationSettings(_env_file=None)


def test_store_uses_connection_scoped_timeouts(monkeypatch):
    """参数: 数据库连接替身。返回: 验证等待配置传给单个连接，不修改服务器全局参数。"""
    called = {}

    def connect(dsn, **kwargs):
        """参数: 连接描述及选项。返回: 合成连接标识；不连接数据库。"""
        called.update(kwargs)
        return "test-connection"

    monkeypatch.setattr("app.persistence.store.psycopg.connect", connect)
    store = Store(
        "synthetic-dsn",
        base64.b64encode(b"x" * 32).decode(),
        connect_timeout_seconds=1800,
        statement_timeout_seconds=1800,
    )
    assert store.connect() == "test-connection"
    assert called["connect_timeout"] == 1800
    assert "statement_timeout=1800000" in called["options"]


async def test_both_milvus_routes_receive_debug_timeout(monkeypatch):
    """参数: 两路检索替身。返回: 验证稠密与BM25均传入长等待值，且查询范围保持相同。"""
    io = KnowledgeVectors(SimpleNamespace(), None)
    io.operation_timeout_seconds = 1800
    calls = []

    async def ready(profile):
        """参数: 集合协议。返回: 无；本测试隔离集合准备，专门检查查询参数。"""
        return None

    def search(value, **kwargs):
        """参数: 查询内容与框架参数。返回: 空候选，并记录范围与等待时间。"""
        calls.append(kwargs)
        return []

    monkeypatch.setattr(io, "check_collection_ready", ready)
    monkeypatch.setattr(
        io,
        "_store",
        lambda *args: SimpleNamespace(
            similarity_search_with_score_by_vector=search, similarity_search_with_score=search
        ),
    )
    scope = {
        "tenantId": "1",
        "modelId": "2",
        "manifest": [
            {
                "indexProfile": HYBRID_PROFILE,
                "buildId": "test-build",
                "versionId": "3",
                "purpose": "SERVICE_EXPLANATION",
            }
        ],
    }
    assert await io.search(HYBRID_PROFILE, [1.0] + [0.0] * 1535, scope) == []
    assert await io.search_bm25(HYBRID_PROFILE, "退款跟进", scope) == []
    assert [call["timeout"] for call in calls] == [1800, 1800]
    assert calls[0]["filter_params"] == calls[1]["filter_params"]
