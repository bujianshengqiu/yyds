"""知识库的独立启动资源。API与知识Worker共用，不启动案件任务，也不检查案件run表。"""

from contextlib import asynccontextmanager

from psycopg.conninfo import make_conninfo
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.knowledge.build_service import BuildService
from app.knowledge.settings import env_file, open_knowledge
from app.persistence.store import Store


class KnowledgeDatabaseSettings(BaseSettings):
    """知识正文与片段使用的PostgreSQL连接和加密密钥，不要求案件预算、聊天模型或任务表。"""

    model_config = SettingsConfigDict(
        env_prefix="QH_", extra="ignore", hide_input_in_errors=True, env_file_encoding="utf-8"
    )
    pg_host: str = "127.0.0.1"
    pg_port: int = Field(default=5432, ge=1, le=65535)
    pg_database: str = "qinghe_ai"
    pg_schema: str = "qh_investigation"
    pg_user: str = "postgres"
    pg_password: SecretStr
    pg_sslmode: str = "prefer"
    state_aes_key_base64: SecretStr

    def database_dsn(self) -> str:
        """参数: 无。返回: 驱动正确转义后的连接串，仅用于连接，不能打印或交给模型。"""
        return make_conninfo(
            host=self.pg_host,
            port=self.pg_port,
            dbname=self.pg_database,
            user=self.pg_user,
            password=self.pg_password.get_secret_value(),
            sslmode=self.pg_sslmode,
            connect_timeout=5,
        )


class KnowledgeWorkerSettings(BaseSettings):
    """知识Worker的Java连接与轮询间隔，不加载案件API、聊天模型和案件执行器的设置。"""

    model_config = SettingsConfigDict(
        env_prefix="QH_", extra="ignore", hide_input_in_errors=True, env_file_encoding="utf-8"
    )
    business_base_url: str = "http://127.0.0.1:8082"
    ai_service_token: SecretStr = Field(min_length=1)
    http_connect_timeout_seconds: float = Field(default=3, gt=0)
    http_read_timeout_seconds: float = Field(default=10, gt=0)
    worker_poll_seconds: float = Field(default=1, gt=0)


@asynccontextmanager
async def knowledge_resources(base_settings, http):
    """参数: 包含Java地址和服务凭据的设置、调用方管理的HTTP连接。
    返回: async with中可用的store、knowledge、builds、knowledgeBuildToken四项资源。
    @asynccontextmanager将yield前的代码作为进入准备，退出时执行内部资源的清理。
    """
    # 1. 先检查知识开关。关闭时不要求数据库密码和AES密钥，也不会建立数据库连接。
    async with open_knowledge(base_settings, http) as knowledge:
        if knowledge is None:
            yield {"store": None, "knowledge": None, "builds": None, "knowledgeBuildToken": None}
            return

        # 2. 只创建知识操作需要的连接描述和加密器。Store构造函数本身不会访问数据库。
        database = KnowledgeDatabaseSettings(_env_file=env_file())
        connect_seconds, statement_seconds = 5, 15
        if getattr(base_settings, "debug_timeouts_enabled", False):
            # 仅同步API具有此开关；只放宽本进程创建的连接，不改共享PostgreSQL服务器配置。
            connect_seconds = base_settings.debug_timeout_seconds
            statement_seconds = base_settings.debug_timeout_seconds
        store = Store(
            database.database_dsn(),
            database.state_aes_key_base64.get_secret_value(),
            schema=database.pg_schema,
            connect_timeout_seconds=connect_seconds,
            statement_timeout_seconds=statement_seconds,
        )
        # 不调用Store.ready()：它检查的是案件run表，知识构建不应依赖案件任务是否已经建表。
        # BuildService的SQL只在实际受理、查询或领取知识任务时运行，连接由各自with事务关闭。
        builds = BuildService(store, knowledge)

        # 3. API和Worker拿到同一组资源。Java构建凭据只用于内部认证，不放进文档或模型消息。
        yield {
            "store": store,
            "knowledge": knowledge,
            "builds": builds,
            "knowledgeBuildToken": knowledge.config.knowledge_build_token.get_secret_value(),
        }
        # 4. 退出async with后，open_knowledge关闭向量和外部HTTP连接；传入的http仍由调用方关闭。
        # Store不持有连接池或长连接，因此这里没有额外的数据库连接需要关闭。
