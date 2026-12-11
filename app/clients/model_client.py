"""百炼聊天模型客户端：读取配置、检查地址、创建 LangChain 调用对象。

第四天由 investigation_main.lifespan() 先创建 ModelSettings，再传入 build_model。
build_model 只准备客户端；graphs/case_investigation.py 的 model.ainvoke(messages) 才真正提问。
"""

from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from langchain_core.language_models import BaseChatModel
from langchain_openai import ChatOpenAI
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class ModelSettings(BaseSettings):
    """百炼客户端使用的配置。例如 name 读取 QH_MODEL_NAME；系统环境变量优先于项目 .env。"""

    # ModelSettings 是本项目类；BaseSettings、SettingsConfigDict 来自 pydantic-settings。
    # 构造实例时按字段读配置：QH_MODEL_NAME -> settings.name，QH_MODEL_API_KEY -> api_key。
    # 默认 env_file 指向项目根 .env；调用方传入 _env_file 时可使用其指定的路径。
    # Path 来自 Python pathlib：resolve 取得绝对路径，parents[2] 从 clients 目录回到项目根。
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[2] / ".env",
        env_file_encoding="utf-8",
        env_prefix="QH_MODEL_",
        extra="ignore",
        hide_input_in_errors=True,
    )

    # Literal 来自 Python typing，声明有限的可选文本；在此由 Pydantic 创建配置时检查取值。
    provider: Literal["bailian", "scripted"] = "bailian"
    protocol: Literal["chat_completions"] = "chat_completions"
    base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    allowed_hosts: list[str] = ["dashscope.aliyuncs.com"]
    # Field 是 Pydantic 字段声明：default=默认值，min_length=最短长度，gt/ge/le=数值边界。
    name: str = Field(default="qwen-plus", min_length=1)
    # SecretStr 是 Pydantic 敏感字符串，打印对象时遮住原文；不是文件加密，也不代表已获得密钥。
    api_key: SecretStr = SecretStr("")
    temperature: float = 0.0
    timeout_seconds: float = Field(default=45, gt=0)
    max_output_tokens: int = Field(default=2000, ge=1, le=4000)

    def public_endpoint(self) -> str:
        """参数: 无。返回: 可写入任务配置的 HTTPS 地址，拒绝携带凭据或未获允许的域名。"""
        if self.provider != "bailian":
            raise ValueError("正式服务只使用百炼，请将 QH_MODEL_PROVIDER 设为 bailian")
        # 该地址既用于发带 API Key 的模型请求，也会进入任务配置。校验协议和允许的主机，
        # 并排除地址中的用户名、密码和查询参数，避免把凭据写进数据库或发往其他主机。
        # urlsplit 来自 Python urllib.parse，输入 URL 字符串，
        # 输出可读取 scheme/hostname 等属性的对象。
        # 这一步只拆地址，不联网；例如 https://dashscope.aliyuncs.com/... 的 scheme 为 https。
        endpoint = urlsplit(self.base_url)
        if (
            endpoint.scheme != "https"
            or endpoint.hostname not in self.allowed_hosts
            or endpoint.username is not None
            or endpoint.password is not None
            or endpoint.query
            or endpoint.fragment
        ):
            raise ValueError("请为 QH_MODEL_BASE_URL 配置允许列表内的 HTTPS 模型地址")
        return self.base_url

    def snapshot(self, name: str, endpoint: str) -> dict:
        """参数: 实际模型名称和公开地址。返回: API 与 Worker 用于核对任务的一份无密钥配置。"""
        # 普通 dict 只保留可公开的配置，不放 api_key；第四天同步调查不调用本方法。
        return {
            "provider": self.provider,
            "name": name,
            "baseUrl": endpoint,
            "protocol": self.protocol,
            "temperature": self.temperature,
            "maxOutputTokens": self.max_output_tokens,
            "timeoutSeconds": self.timeout_seconds,
        }


def build_model(settings: ModelSettings | None = None) -> BaseChatModel:
    """准备一个可以对接百炼的 LangChain 聊天客户端。

    参数: settings 是百炼的模型配置。
    默认从本地 .env 和系统环境变量读取。
    返回: 已配置的聊天模型。构造过程不发送问题、不产生模型费用。
    异常: 配置不合法、缺少密钥，或目标域名未获允许时抛出 ValueError。
    """
    # ModelSettings | None 表示可以传配置对象或不传；BaseChatModel 是 LangChain 的聊天模型基类。
    # 返回类型注解帮助阅读和 IDE 提示，不会额外创建一层代理或执行一次模型调用。
    if settings is None:
        settings = ModelSettings()

    # get_secret_value 是 SecretStr 的方法，返回真实字符串；strip 去掉两端空白后检查是否为空。
    # 只用于配置检查，不打印该字符串，也不将它加入 Prompt。
    if not settings.api_key.get_secret_value().strip():
        raise ValueError("请先填写 QH_MODEL_API_KEY")

    # ChatOpenAI 来自 langchain-openai。名称中虽然有 OpenAI，这里使用百炼兼容协议地址。
    # 输入：模型名、密钥、服务地址及生成选项；输出：可 bind_tools/ainvoke 的聊天客户端。
    # use_responses_api=False 使用 Chat Completions 协议；extra_body 加入百炼支持的请求参数。
    # timeout 限制客户端网络等待，max_tokens 限制输出 Token 数（不是中文字数）。
    # temperature 控制生成随机性；extra_body 中 enable_thinking 是百炼支持的请求字段，
    # False 表示本次关闭对应模型的思考模式，不是创建一个名为 enable_thinking 的项目变量。
    # max_retries=0 禁用 SDK 自动重试：连接中断时远端可能已计算，不能悄悄重复请求产生费用。
    return ChatOpenAI(
        model=settings.name,
        api_key=settings.api_key,
        base_url=settings.public_endpoint(),
        use_responses_api=False,
        temperature=settings.temperature,
        timeout=settings.timeout_seconds,
        max_tokens=settings.max_output_tokens,
        max_retries=0,
        extra_body={"enable_thinking": False},
    )
