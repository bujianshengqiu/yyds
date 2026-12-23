"""知识启动边界：没有案件run表也能准备API与Worker，不访问Java、模型或真实数据库。"""

import base64
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr

from app.knowledge import clients, runtime, worker
from app.persistence.store import Store


@pytest.fixture
def knowledge_environment(monkeypatch, tmp_path):
    """参数: 独立环境与临时目录。返回: 只含合成凭据的设置，不读取本机.env或连接外部服务。"""
    monkeypatch.setenv("QH_ENV_FILE", str(tmp_path / "absent.env"))
    monkeypatch.setenv("QH_KNOWLEDGE_ENABLED", "true")
    monkeypatch.setenv("QH_KNOWLEDGE_BUILD_TOKEN", "build-test-" + "b" * 32)
    monkeypatch.setenv("QH_AI_SERVICE_TOKEN", "java-test-" + "a" * 32)
    monkeypatch.setenv("QH_PG_PASSWORD", "synthetic-password")
    monkeypatch.setenv("QH_STATE_AES_KEY_BASE64", base64.b64encode(b"x" * 32).decode())
    monkeypatch.setenv("QH_OBJECT_BUCKET", "knowledge-test")
    monkeypatch.setenv("QH_OBJECT_ORIGIN", "http://localhost:9000")
    monkeypatch.setenv("QH_MILVUS_URI", "http://localhost:19530")
    monkeypatch.setenv("QH_DEV_VM_HOST", "")
    return SimpleNamespace(
        business_base_url="http://localhost:8082",
        ai_service_token=SecretStr("java-test-" + "a" * 32),
    )


async def test_disabled_knowledge_needs_no_database_settings(knowledge_environment, monkeypatch):
    """参数: 关闭知识且没有PG/AES设置。返回: 验证四项资源均为None，不创建Store。"""
    monkeypatch.setenv("QH_KNOWLEDGE_ENABLED", "false")
    monkeypatch.delenv("QH_PG_PASSWORD")
    monkeypatch.delenv("QH_STATE_AES_KEY_BASE64")

    def forbidden_store(*args, **kwargs):
        """参数: 任意构造参数。返回: 无；关闭知识时尝试构造数据库对象就是测试失败。"""
        raise AssertionError("关闭知识后仍然创建了Store")

    monkeypatch.setattr(runtime, "Store", forbidden_store)
    async with httpx.AsyncClient() as http:
        # 关闭时甚至不需要Java凭据；这能证明知识开关先于所有外部资源校验。
        async with runtime.knowledge_resources(SimpleNamespace(), http) as state:
            assert state == {
                "store": None,
                "knowledge": None,
                "builds": None,
                "knowledgeBuildToken": None,
            }


async def test_enabled_resources_never_check_run_table(knowledge_environment, monkeypatch):
    """参数: 已启用知识。返回: 启动不查案件表；退出关闭知识IO，保留调用方管理的HTTP。"""
    monkeypatch.setenv("QH_PG_SCHEMA", "integration_knowledge")
    ready = AsyncMock(side_effect=AssertionError("知识启动不能检查案件run表"))
    monkeypatch.setattr(Store, "ready", ready)

    def no_database(self):
        """参数: 存储实例。返回: 无；如果启动尝试连接数据库，立即让本测试失败。"""
        raise AssertionError("知识资源准备时不应读取任何数据库表")

    monkeypatch.setattr(Store, "connect", no_database)
    closed = []
    original_close = clients.KnowledgeIO.close

    async def observe_close(self):
        """参数: 实际知识客户端。返回: 无，记录关闭并执行原有向量连接清理。"""
        closed.append(self)
        await original_close(self)

    monkeypatch.setattr(clients.KnowledgeIO, "close", observe_close)
    async with httpx.AsyncClient() as http:
        async with runtime.knowledge_resources(knowledge_environment, http) as state:
            assert state["store"].schema == "integration_knowledge"
            assert state["builds"].store is state["store"]
            assert state["builds"].io is state["knowledge"]
            assert state["knowledgeBuildToken"] == "build-test-" + "b" * 32
            io = state["knowledge"]
            assert io.http is http and not io.external.is_closed
        assert closed == [io]
        assert io.external.is_closed
        assert not http.is_closed
    ready.assert_not_awaited()


async def test_setup_failure_still_closes_knowledge_connections(knowledge_environment, monkeypatch):
    """参数: 长度错误的AES密钥。返回: 验证Store准备失败会清理已创建的知识连接，不假装启动成功。"""
    monkeypatch.setenv("QH_STATE_AES_KEY_BASE64", base64.b64encode(b"short").decode())
    closed = []
    original_close = clients.KnowledgeIO.close

    async def observe_close(self):
        """参数: 实际知识客户端。返回: 无，记录关闭并执行原清理方法。"""
        closed.append(self)
        await original_close(self)

    monkeypatch.setattr(clients.KnowledgeIO, "close", observe_close)
    async with httpx.AsyncClient() as http:
        with pytest.raises(ValueError, match="32"):
            async with runtime.knowledge_resources(knowledge_environment, http):
                pytest.fail("错误密钥不能被当成有效配置")
        assert len(closed) == 1
        assert closed[0].external.is_closed
        assert not http.is_closed


async def test_worker_once_uses_only_knowledge_resources(knowledge_environment, monkeypatch):
    """参数: 合成知识配置。返回: 验证Worker单轮把独立BuildService交给原run_once，不校验案件表。"""
    monkeypatch.setattr(Store, "ready", AsyncMock(side_effect=AssertionError("不得依赖run表")))
    monkeypatch.setattr(worker.signal, "signal", lambda *args: None)
    run_once = AsyncMock(return_value=False)
    monkeypatch.setattr(worker, "run_once", run_once)
    await worker.main(once=True)
    run_once.assert_awaited_once()
    service, owner, stop = run_once.await_args.args
    assert service.store.schema == "qh_investigation"
    assert owner.startswith("knowledge-") and not stop.is_set()
    assert service.io.external.is_closed
    assert service.io.http.is_closed
    Store.ready.assert_not_awaited()


def test_worker_import_does_not_load_case_runtime():
    """参数: 无。返回: 在新解释器中禁止导入完整案件runtime，验证知识启动仍可正常导入。"""
    script = """
import builtins
import sys
original_import = builtins.__import__
def check_import(name, *args, **kwargs):
    if name == 'app.runtime':
        raise AssertionError('知识Worker不得导入案件runtime')
    return original_import(name, *args, **kwargs)
builtins.__import__ = check_import
import app.knowledge.worker
assert 'app.runtime' not in sys.modules
"""
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=root, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
