"""API 和 Worker 读取同一份本地配置。这里仅准备连接，不申请授权、不创建任务。"""

import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
from psycopg.conninfo import make_conninfo
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.clients.business_client import BusinessClient
from app.clients.iam_client import IamClient
from app.clients.model_client import ModelSettings, build_model
from app.knowledge.settings import open_knowledge
from app.persistence.store import Store


def env_file() -> Path:
    """返回 API 和 Worker 共用的配置文件。可用 QH_ENV_FILE 指定另一份本地配置。"""
    return Path(os.environ.get("QH_ENV_FILE") or Path(__file__).resolve().parents[1] / ".env")


class Settings(BaseSettings):
    """只读取本次核查会用到的设置。.env 中的其他模块开关可以原样保留。"""

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[1] / ".env",
        env_file_encoding="utf-8",
        env_prefix="QH_",
        extra="ignore",
        hide_input_in_errors=True,
    )
    pg_host: str = "127.0.0.1"
    pg_port: int = Field(default=5432, ge=1, le=65535)
    pg_database: str = "qinghe_ai"
    pg_schema: str = "qh_investigation"
    pg_user: str = "postgres"
    pg_password: SecretStr
    pg_sslmode: str = "prefer"
    state_aes_key_base64: SecretStr
    ai_service_token: SecretStr = Field(min_length=1)
    iam_base_url: str = "http://127.0.0.1:8081"
    business_base_url: str = "http://127.0.0.1:8082"
    http_connect_timeout_seconds: float = Field(default=3, gt=0)
    http_read_timeout_seconds: float = Field(default=10, gt=0)
    agent_max_model_calls: int = Field(default=6, gt=0)
    agent_max_tool_calls: int = Field(default=8, gt=0)
    agent_max_total_tokens: int = Field(default=16000, gt=0)
    knowledge_max_total_tokens: int = Field(default=32000, gt=0)
    knowledge_max_model_calls: int = Field(default=7, ge=1, le=7)
    run_timeout_seconds: int = Field(default=180, gt=0)
    worker_poll_seconds: float = Field(default=1, gt=0)
    max_active_runs_per_user: int = Field(default=2, gt=0)
    materials_enabled: bool = False
    vision_enabled: bool = False
    vision_model: str = "qwen3-vl-plus"
    vision_api_key: SecretStr = SecretStr("")
    material_object_origin: str = "http://192.168.186.128:19000"
    material_object_bucket: str = ""
    material_max_total_tokens: int = Field(default=128000, ge=1)
    material_max_model_calls: int = Field(default=6, ge=1, le=6)
    material_run_timeout_seconds: int = Field(default=360, gt=0)

    def database_dsn(self) -> str:
        """参数: 无。返回: PostgreSQL 连接串。由驱动转义密码，只用于连接，不能写入日志。"""
        return make_conninfo(
            host=self.pg_host,
            port=self.pg_port,
            dbname=self.pg_database,
            user=self.pg_user,
            password=self.pg_password.get_secret_value(),
            sslmode=self.pg_sslmode,
            connect_timeout=5,
        )


def configure_bailian(state, model_settings: ModelSettings, for_worker: bool):
    """参数: 进程状态、模型设置、是否执行后台任务。返回: 无，冻结配置，仅 Worker 创建模型。"""
    # 先校验平台及公开地址；API 与 Worker 对同一笔任务必须记录相同模型配置。
    endpoint = model_settings.public_endpoint()
    # 将模型名、公开地址等可比对的选项存入任务。Worker 领取时会核对，API Key 不进入快照。
    state.model_snapshot = model_settings.snapshot(model_settings.name, endpoint)
    state.model_configured = bool(model_settings.api_key.get_secret_value().strip())
    state.model = build_model(model_settings) if for_worker else None


def configure_material_model(state, settings, model_settings, for_worker):
    """参数: 共享资源、应用配置、聊天连接配置、进程用途。返回: 无，准备材料专用模型快照。"""
    # 1. 材料与视觉两个开关一起开启；没有启用时不实例化视觉模型，也不要求安装图片依赖。
    state.materials_enabled = settings.materials_enabled and settings.vision_enabled
    state.vision_model = None
    state.vision_snapshot = None
    state.vision_configured = False
    if not state.materials_enabled:
        return
    # 2. 同一百炼账户可共用Key；模型名称单独配置，避免把仅支持文本的模型当作视觉模型。
    key = settings.vision_api_key
    if not key.get_secret_value().strip():
        key = model_settings.api_key
    vision = ModelSettings(
        _env_file=env_file(),
        name=settings.vision_model,
        api_key=key,
        temperature=0,
    )
    state.vision_snapshot = vision.snapshot(vision.name, vision.public_endpoint())
    state.vision_configured = bool(key.get_secret_value().strip())
    # 3. API只保存无密钥配置；独立Worker才持有执行视觉调用的LangChain客户端。
    if for_worker:
        state.vision_model = build_model(vision)


@asynccontextmanager
async def resources(state=None, *, for_worker: bool = False, configure_model=configure_bailian):
    """供 API 和 Worker 用 async with 使用。进入时装配本进程的资源，for_worker 决定是否创建模型。"""
    settings = Settings(_env_file=env_file())
    model_settings = ModelSettings(_env_file=env_file())
    if state is None:
        state = SimpleNamespace()
    # API 把受理的任务写入配置的业务 schema，Worker 从同一 schema 领取。两边连到不同库就看不到同一队列。
    state.store = Store(
        settings.database_dsn(),
        settings.state_aes_key_base64.get_secret_value(),
        schema=settings.pg_schema,
        max_active_runs=settings.max_active_runs_per_user,
        max_model_calls=settings.agent_max_model_calls,
        max_tool_calls=settings.agent_max_tool_calls,
        max_tokens=settings.agent_max_total_tokens,
        knowledge_max_tokens=settings.knowledge_max_total_tokens,
        knowledge_max_model_calls=settings.knowledge_max_model_calls,
        run_timeout_seconds=settings.run_timeout_seconds,
        material_max_tokens=settings.material_max_total_tokens,
        material_max_model_calls=settings.material_max_model_calls,
        material_run_timeout_seconds=settings.material_run_timeout_seconds,
    )
    # 检查点保存调查中的问题和证据。API 和 Worker 使用同一密钥，重启后才能读回已存的内容。
    state.checkpoint_key = settings.state_aes_key_base64
    configure_model(state, model_settings, for_worker)
    configure_material_model(state, settings, model_settings, for_worker)
    state.poll_seconds = settings.worker_poll_seconds

    # API 和 Worker 各自复用 HTTP 连接。员工 JWT 只随单次授权请求传递。
    timeout = httpx.Timeout(
        settings.http_read_timeout_seconds, connect=settings.http_connect_timeout_seconds
    )
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as http:
        token = settings.ai_service_token.get_secret_value()
        state.iam = IamClient(settings.iam_base_url, token, http)
        state.business = BusinessClient(settings.business_base_url, token, http)
        from app.materials.client import MaterialClient

        # 关闭新材料识读后，已签发的授权仍需能撤销，已有报告仍需核验当前查看权。
        # 装配客户端不发网络请求，也不加载图像库；开关继续在新受理和Worker执行时检查。
        state.material_client = MaterialClient(
            settings.business_base_url,
            token,
            http,
            object_origin=settings.material_object_origin,
            object_bucket=settings.material_object_bucket,
        )
        # 知识开关只决定本进程能否受理或执行知识任务。普通案件和知识案件共用身份、任务库与查询入口。
        from app.knowledge.build_service import BuildService

        async with open_knowledge(settings, http, for_worker=for_worker) as io:
            state.knowledge_io = io
            state.builds = BuildService(state.store, io) if io is not None else None
            state.knowledge_build_token = (
                io.config.knowledge_build_token.get_secret_value() if io else ""
            )
            yield state
