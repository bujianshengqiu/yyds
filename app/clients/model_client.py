"""百炼聊天模型客户端：读取配置、检查地址、创建 LangChain 调用对象。

investigation_main.lifespan() 先创建 ModelSettings，再传入 build_model。
build_model 只准备客户端；graphs/case_investigation.py 的 model.ainvoke(messages) 才真正提问。

备用通道：主模型超时或返回 5xx/429 时切换到备用模型重试一次，见 invoke_with_fallback。
备用通道默认不启用——三项配置都留空时，行为与只有主通道时完全一致。
"""

import asyncio
import logging
from pathlib import Path
from time import perf_counter
from typing import Literal
from urllib.parse import urlsplit

from langchain_core.language_models import BaseChatModel
from langchain_openai import ChatOpenAI
from openai import APIError
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.errors import AppError
from app.observability import log_model_call

logger = logging.getLogger("ai16.model")

# 只有"主通道暂时不行、换一个通道可能成功"的错误才降级：
# 超时（本地等待超时）与 429 限流 / 5xx 服务端错误。
# 参数校验错误、鉴权 401、内容审核拒绝都不在其中——换个模型也解决不了，只会多花钱。
# 这几类都属于 openai.APIError 的子类，所以要先取出状态码再判断。
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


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
        # 普通 dict 只保留可公开的配置，不放 api_key。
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


def build_fallback_model(primary: ModelSettings, settings) -> BaseChatModel | None:
    """按 InvestigationSettings 里的备用通道配置创建备用模型。

    参数:
        primary: 主通道的 ModelSettings，用于补齐未配置的地址与密钥。
        settings: InvestigationSettings，读取三个 QH_FALLBACK_MODEL_* 字段。
    返回: QH_FALLBACK_MODEL_NAME 非空时返回备用模型客户端；为空时返回 None，不改变现有行为。
    异常: 备用地址不合法时抛出 ValueError（配置写错应当启动即报，而不是悄悄不生效）。

    取默认值的规则：只换模型名是最常见的降级用法（同一平台的便宜模型），
    所以地址留空就沿用它主通道的地址，密钥留空就沿用它主通道的密钥。
    地址仍然要过 ModelSettings.public_endpoint() 的 HTTPS 与域名允许列表校验，
    防止把带 API Key 的请求发往非预期主机；需要换到其他域名时，
    显式在 QH_MODEL_ALLOWED_HOSTS 里追加即可，不在这里放宽校验。
    """

    # getattr取默认值：少数离线替身只实现主通道字段，没有备用通道三项配置，
    # 那种情况下等价于"未启用备用通道"，行为与改动前一致。
    name = (getattr(settings, "fallback_model_name", "") or "").strip()
    # 模型名为空即视为"未启用备用通道"，这是唯一开关；另外两项允许沿用主通道。
    if not name:
        return None
    base_url = (getattr(settings, "fallback_model_base_url", "") or "").strip() or primary.base_url
    # get_secret_value 取真实字符串只用于组装客户端，不打印、不写日志、不进 Prompt。
    fallback_key_setting = getattr(settings, "fallback_model_api_key", None)
    api_key = ""
    if fallback_key_setting is not None:
        api_key = fallback_key_setting.get_secret_value().strip()
    if not api_key:
        api_key = primary.api_key.get_secret_value()
    fallback_settings = ModelSettings(
        _env_file=None,
        provider=primary.provider,
        name=name,
        base_url=base_url,
        api_key=SecretStr(api_key),
        allowed_hosts=list(primary.allowed_hosts),
        temperature=primary.temperature,
        timeout_seconds=primary.timeout_seconds,
        max_output_tokens=primary.max_output_tokens,
    )
    return build_model(fallback_settings)


def fallback_needed(error: Exception) -> bool:
    """判断这个异常是否值得切到备用通道重试。

    参数: error 是主通道抛出的异常。
    返回: 超时、429 限流或 5xx 服务端错误返回True；其他异常返回False。

    为什么不全降级：参数不合法、鉴权失败、内容被拒绝时换模型同样会失败，
    只会把一次失败变成两次计费的失败，还会掩盖真实原因。所以这里看具体状态码，
    而不是见到 APIError 就降级（400/401/403 都是 APIError 的子类）。
    """

    if isinstance(error, TimeoutError):
        return True
    if isinstance(error, APIError):
        status = getattr(error, "status_code", None)
        return status in RETRYABLE_STATUS
    return False


async def invoke_with_fallback(
    runtime: dict,
    model,
    messages,
    *,
    node: str,
    call_key: str,
    timeout_message: str = "模型响应超时，本次没有发布调查报告",
    unavailable_message: str = "百炼模型暂时不可用，请核对配置或稍后重试",
):
    """调用主模型；主通道暂时不可用时切到备用模型重试一次。

    参数:
        runtime: 运行时上下文；读取 modelTimeout、fallbackModel、modelUsage 累计器。
        model: 主模型（调用方已按需 bind_tools，这里不改变工具声明）。
        messages: 要发给模型的对话消息列表。
        node: 日志用的节点名（load_case/supervise_plan/dispatch/compose 等）。
        call_key: 账本调用键，只用于日志串联，不参与模型请求。
        timeout_message / unavailable_message: 与调用方原有文案一致，切换与否都不改变对外提示。
    返回: 模型答复对象（LangChain AIMessage）。
    异常: 备用模型未配置、或备用模型同样失败时，抛出与原来完全相同的
        MODEL_TIMEOUT(504) / MODEL_UNAVAILABLE(503)，外层错误分类与账本语义不变。

    安全边界：日志只记 traceId/runId/callKey/模型名，不记提示词正文和请求头。
    """

    started_at = perf_counter()
    timeout_seconds = runtime["modelTimeout"]
    try:
        async with asyncio.timeout(timeout_seconds):
            answer = await model.ainvoke(messages)
    except Exception as error:  # noqa: BLE001 - 需要按错误类型分流，不是吞异常
        if not fallback_needed(error):
            raise
        fallback = runtime.get("fallbackModel")
        if fallback is None:
            # 未配置备用通道：保持原有错误码与文案，不新增对外可见的错误分类。
            log_model_call(runtime, node, call_key, started_at, None, False)
            if isinstance(error, TimeoutError):
                raise AppError("MODEL_TIMEOUT", timeout_message, 504) from error
            raise AppError("MODEL_UNAVAILABLE", unavailable_message, 503) from error
        # 已配置备用通道：记录一条 WARNING（含 traceId/runId/callKey/备用模型名），再重试一次。
        logger.warning(
            "主模型调用失败，切换到备用模型 traceId=%s runId=%s callKey=%s node=%s "
            "fallbackModel=%s errorType=%s",
            runtime.get("traceId") or "-",
            runtime.get("runId") or "-",
            call_key,
            node,
            runtime.get("fallbackModelName") or "-",
            type(error).__name__,
        )
        try:
            async with asyncio.timeout(timeout_seconds):
                answer = await fallback.ainvoke(messages)
        except TimeoutError as fallback_timeout:
            log_model_call(runtime, node, call_key, started_at, None, True)
            raise AppError("MODEL_TIMEOUT", timeout_message, 504) from fallback_timeout
        except APIError as fallback_error:
            log_model_call(runtime, node, call_key, started_at, None, True)
            raise AppError("MODEL_UNAVAILABLE", unavailable_message, 503) from fallback_error
        log_model_call(runtime, node, call_key, started_at, answer, True)
        return answer
    log_model_call(runtime, node, call_key, started_at, answer, False)
    return answer
