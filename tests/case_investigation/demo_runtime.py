"""本机调试工作台与离线 Worker 共用的模型配置，以及按调试请求编号找回本人调查的查询。"""

from pydantic_settings import BaseSettings, SettingsConfigDict

from app.clients.model_client import ModelSettings
from app.persistence.store import StoreError, database_io
from app.runtime import configure_bailian, env_file, resources
from tests.case_investigation.offline_model import ClassroomModel


class DemoSettings(BaseSettings):
    """只读取控制离线演示的两个开关；其他服务配置继续由正式应用管理。"""

    model_config = SettingsConfigDict(env_prefix="QH_", env_file_encoding="utf-8", extra="ignore")
    app_env: str = "local"
    demo_mode: bool = False


def configure_classroom_model(state, model_settings: ModelSettings, for_worker: bool) -> None:
    """参数: 进程状态、所选模型配置、是否执行调查。返回: 无，为本进程准备相应的模型及快照。"""
    # 1. 教师选择百炼时走与正式系统相同的配置和鉴权，错误会直接报告给教师。
    if model_settings.provider == "bailian":
        configure_bailian(state, model_settings, for_worker)
        return

    # 2. 只有明确选择离线模型并开启演示或测试环境，才允许使用合成回答。
    demo = DemoSettings(_env_file=env_file())
    if demo.app_env != "test" and not (demo.app_env == "demo" and demo.demo_mode):
        raise ValueError("离线模型需要显式设置 QH_APP_ENV=demo 和 QH_DEMO_MODE=true")

    # 3. API 冻结快照，后台和同步调查使用同一份快照。仅执行调查的进程创建模型。
    state.model_snapshot = model_settings.snapshot("classroom-day01", "local")
    state.model_configured = True
    state.model = ClassroomModel() if for_worker else None


def classroom_resources(state=None, *, for_worker: bool = False):
    """参数: 可选的 API 状态及是否执行调查。返回: 包含离线替身模型选择的进程资源上下文。"""
    return resources(state, for_worker=for_worker, configure_model=configure_classroom_model)


@database_io
def owned_by_request(store, request_id, identity):
    """参数: 案件存储、调试请求号、IAM 核实的身份。返回: 该员工的原调查，查不到统一返回 404。"""
    with store.connect() as db:
        row = db.execute(
            """SELECT * FROM run WHERE request_id=%s AND tenant_id=%s AND company_id=%s
               AND actor_id=%s""",
            (request_id, identity["tenantId"], identity["companyId"], identity["actorId"]),
        ).fetchone()
    if not row:
        raise StoreError("RUN_NOT_FOUND", "尚未找到本人这次请求", 404)
    return row
