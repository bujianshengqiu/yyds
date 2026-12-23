"""验证离线替身与正式模型的装配边界。测试只创建客户端，不连接数据库、Java 或模型平台。"""

import base64
import os

import pytest

from app.runtime import resources
from tests.case_investigation.sandbox_runtime import offline_resources
from tests.case_investigation.offline_model import OfflineModel


@pytest.fixture
def offline_environment(monkeypatch):
    """参数: 隔离的测试环境。返回: 无，为联调设定离线模型，不读取本机凭据。"""
    monkeypatch.setenv("QH_ENV_FILE", os.devnull)
    monkeypatch.setenv("QH_APP_ENV", "sandbox")
    monkeypatch.setenv("QH_SANDBOX_MODE", "true")
    monkeypatch.setenv("QH_MODEL_PROVIDER", "scripted")
    monkeypatch.setenv("QH_MODEL_API_KEY", "")
    monkeypatch.setenv("QH_PG_PASSWORD", "test")
    monkeypatch.setenv("QH_AI_SERVICE_TOKEN", "test")
    monkeypatch.setenv("QH_STATE_AES_KEY_BASE64", base64.b64encode(os.urandom(32)).decode())


async def test_offline_api_and_worker_use_the_same_model_without_a_key(offline_environment):
    """参数: 无密钥的联调配置。返回: 验证页面受理与 Worker 执行选择同一个离线模型。"""
    async with offline_resources() as api, offline_resources(for_worker=True) as worker:
        assert api.model_configured and api.model is None
        assert isinstance(worker.model, OfflineModel)
        assert worker.model.metadata["fixed_reservation_tokens"] == 1000
        assert api.model_snapshot == worker.model_snapshot
        assert api.model_snapshot["provider"] == "scripted"
        assert api.model_snapshot["name"] == "offline-investigation"
        assert api.model_snapshot["baseUrl"] == "local"


@pytest.mark.parametrize("for_worker", [False, True])
async def test_production_refuses_the_offline_provider(offline_environment, for_worker):
    """参数: 联调配置及进程角色。返回: 验证正式 API 和 Worker 都不能将离线结果当作真实调用。"""
    with pytest.raises(ValueError, match="QH_MODEL_PROVIDER"):
        async with resources(for_worker=for_worker):
            pytest.fail("正式进程不应接受离线替身模型")


async def test_offline_model_requires_explicit_sandbox_mode(offline_environment, monkeypatch):
    """参数: 已选择离线模型的环境。返回: 验证未允许联调时，调试入口不会悄悄加载模拟模型。"""
    monkeypatch.setenv("QH_SANDBOX_MODE", "false")
    with pytest.raises(ValueError, match="QH_SANDBOX_MODE"):
        async with offline_resources(for_worker=True):
            pytest.fail("关闭联调开关后仍加载了离线模型")
