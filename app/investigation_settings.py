"""同步调查的配置定义：启动时读取配置，请求处理时只读取已经加载的对象属性。

InvestigationSettings 是本项目类，继承 pydantic-settings 的 BaseSettings。
investigation_main.py 创建它，并把用于调查的实例放在 resources["settings"] 中。
"""

import os
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


def environment_file() -> Path:
    """参数: 无。返回: QH_ENV_FILE指定的文件，未指定时读取项目根目录的.env。"""
    # Path 来自 Python 的 pathlib；__file__ 是 Python 提供的当前文件路径。
    # resolve() 得到绝对路径，parents[0] 是 app 目录，parents[1] 是项目根目录。
    root = Path(__file__).resolve().parents[1]
    # os.getenv 只读取进程环境变量；不存在 QH_ENV_FILE 时返回默认字符串 ".env"。
    # Path 将字符串变成路径对象；此处只确定位置，真正读取内容由 BaseSettings 完成。
    configured = Path(os.getenv("QH_ENV_FILE", ".env"))
    if configured.is_absolute():
        return configured
    # Path 的 / 运算符用于拼接目录，得到“项目根目录/配置文件名”。
    return root / configured


class InvestigationSettings(BaseSettings):
    """声明同步主线要用的配置字段，由 Pydantic 读取并检查类型和范围。

    例如启动时传入 _env_file=environment_file()，框架从指定文件读取 QH_RUN_TIMEOUT_SECONDS。
    一般取值优先级：构造时显式传入字段值 > 进程环境变量 > .env 内容 > 下面的默认值。
    创建成功后，settings.run_timeout_seconds 就是 float，不会在读取属性时再次读文件。
    """

    # model_config 是 Pydantic 约定的配置名；SettingsConfigDict 是它提供的配置字典构造方式。
    # env_prefix 将字段名 run_timeout_seconds 对应到 QH_RUN_TIMEOUT_SECONDS。
    # extra="ignore" 允许 .env 同时包含其他模块的配置项；utf-8 用于正确读取中文。
    # hide_input_in_errors 防止配置错误信息直接展示输入的凭据值。
    model_config = SettingsConfigDict(
        env_prefix="QH_",
        extra="ignore",
        hide_input_in_errors=True,
        env_file_encoding="utf-8",
    )
    iam_base_url: str = "http://127.0.0.1:8081"
    business_base_url: str = "http://127.0.0.1:8082"
    # SecretStr 是 Pydantic 的敏感字符串类型，普通显示会遮住原值，并非对 .env 文件加密。
    # 需要向 Java 发送内部凭据时，代码明确调用 get_secret_value() 取得字符串。
    ai_service_token: SecretStr
    cors_origins: list[str] = ["http://127.0.0.1:5173", "http://localhost:5173"]
    # Field 是 Pydantic 的字段声明：default=默认值，ge=大于等于，gt=严格大于，le=小于等于。
    # 配置不满足范围时，实例创建就报错；不会带着负超时或无限模型预算开始服务。
    agent_max_model_calls: int = Field(default=4, ge=1, le=6)
    agent_max_tool_calls: int = Field(default=3, ge=1, le=8)
    run_timeout_seconds: float = Field(default=60, gt=0, le=180)
    # 只给本机断点调试使用。关闭时仍按上面的正常预算，不改变正式请求的等待上限。
    # QH_DEBUG_TIMEOUTS_ENABLED=true 才启用；修改 .env 后重启同步 API。
    debug_timeouts_enabled: bool = False
    debug_timeout_seconds: int = Field(default=1800, ge=60, le=3600)
    # 知识模式需要检索和解释，使用单独预算；读取QH_KNOWLEDGE_*环境变量。
    # 未勾选知识时仍使用上面的普通调查限制，不为所有请求增加模型调用次数。
    knowledge_max_model_calls: int = Field(default=6, ge=1, le=8)
    knowledge_max_tool_calls: int = Field(default=6, ge=1, le=8)
    knowledge_timeout_seconds: float = Field(default=120, gt=0, le=180)
    # 材料模式要逐页识读，独立设置总预算。普通调查仍使用上面的短预算。
    materials_enabled: bool = False
    vision_enabled: bool = False
    vision_model: str = "qwen3-vl-plus"
    vision_api_key: SecretStr = SecretStr("")
    vision_timeout_seconds: float = Field(default=45, gt=0, le=60)
    material_timeout_seconds: float = Field(default=240, gt=0, le=240)
    material_max_model_calls: int = Field(default=6, ge=1, le=8)
    material_max_tool_calls: int = Field(default=7, ge=1, le=8)

    # 关闭时保留前几天同步入口；开启后同一调查增加登记、后台执行和安全恢复。
    investigation_jobs_enabled: bool = False
    investigation_lease_seconds: int = Field(default=30, ge=10, le=120)
    investigation_poll_seconds: float = Field(default=1, ge=0.2, le=10)

    # 多Agent引擎开关：single保持原有单图行为（默认，不改变线上行为）；
    # multi时第4步改走Supervisor + 3个领域子Agent的主图。读取QH_INVESTIGATION_ENGINE_MODE。
    investigation_engine_mode: Literal["single", "multi"] = "single"
    # 并行派发子Agent时的最大并发数；防止单案多子图同时打满Java接口或模型RPM。
    multi_agent_max_concurrency: int = Field(default=3, ge=1, le=6)
    # Supervisor最多几轮调查：第1轮按计划并行，之后只允许定向补查，防止无限循环计费。
    multi_agent_max_rounds: int = Field(default=2, ge=1, le=4)

    # 备用模型通道：主通道超时或返回429/5xx时自动切换重试一次。
    # 三项都留空表示不启用备用通道，行为与只有主通道时完全一致（默认即如此）。
    # 读取 QH_FALLBACK_MODEL_NAME / QH_FALLBACK_MODEL_BASE_URL / QH_FALLBACK_MODEL_API_KEY。
    fallback_model_name: str = ""
    fallback_model_base_url: str = ""
    # 与主模型密钥同样使用 SecretStr，普通打印和错误信息里都不会出现原文。
    fallback_model_api_key: SecretStr = SecretStr("")
