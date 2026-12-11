"""IAM 和 Business 共用的 HTTP 通信函数，负责把 HTTP 响应变成业务 data 字典。

post_java 是本项目函数，并非 HTTPX 的 API；真正联网的是函数中的 http.request()。
第四天调用方传入的 http 来自 investigation_main.lifespan() 创建的 httpx.AsyncClient。
"""

import re
from typing import Literal

import httpx

from app.errors import AppError


class JavaClientError(AppError):
    """Java 拒绝业务或通信失败。调用方使用同一个业务错误码和 HTTP 状态处理。"""


def positive_id(value: str | int) -> str:
    """参数: 公司或案件编号。返回: Java 正 long 范围的十进制编号，可安全放入固定接口路径。"""
    # str 是 Python 内置类型转换；把 55 和 "55" 统一成路径可用的字符串 "55"。
    digits = str(value)
    # re.fullmatch 来自 Python 正则模块，整串符合规则才返回匹配对象，否则返回 None。
    # [1-9] 首位不能是0，[0-9]{0,18} 允许后续最多18位；int 再检查 Java long 的正数上限。
    if not re.fullmatch(r"[1-9][0-9]{0,18}", digits) or int(digits) > 2**63 - 1:
        raise JavaClientError("INVALID_ID", "编号应为有效的正整数", 400)
    return digits


def bearer_header(value: str) -> str:
    """参数: 本次登录的 Authorization 请求头。返回: 可供 IAM 或 Business 核验的 Bearer 凭据。"""
    # isinstance 是 Python 内置类型检查；or 的左边成立就不会继续执行右侧正则。
    # (?i:Bearer) 允许前缀大小写，后面的规则限制凭据字符；这里只查格式，不验签或判断权限。
    # 真正的身份核验仍由 Java IAM 完成。此函数不会从 Token 文本自行推断租户和用户。
    if not isinstance(value, str) or not re.fullmatch(r"(?i:Bearer) [A-Za-z0-9._~+/-]+=*", value):
        raise JavaClientError("LOGIN_REQUIRED", "请提供有效的 Bearer 登录凭据", 401)
    return value


async def post_java(
    http: httpx.AsyncClient,
    url: str,
    body: dict,
    headers: dict[str, str],
    *,
    service: Literal["IAM", "BUSINESS"],
    allow_empty: bool = False,
    method: Literal["GET", "POST"] = "POST",
    timeout_seconds: float | None = None,
) -> dict:
    """只发送一次请求，从 Java 的统一 JSON 响应中取出 data。

    参数: http 是调用方管理的连接，url 是客户端指定的接口地址，body 和 headers 是请求数据，
        service 标明错误来源；allow_empty 仅用于 Java 的无正文成功回执；
        method是固定的GET或POST；timeout_seconds为标准页等慢操作的等待秒数，默认沿用连接配置。
    返回: Java 确认成功后的 data 字典。请求被拒绝、响应格式错误或网络故障时抛出 JavaClientError。
    """
    # * 后面的参数须按名称传入；Literal是类型提示，并不会替业务代码检查权限。
    # 每次业务操作只发一次 HTTP 请求。首次申请、续权等请求超时后，由业务层按命令号查询结果。
    options = {}
    if timeout_seconds is not None:
        # 页图下载与渲染比普通查询更慢；只调整这一次请求，连接仍最多等10秒。
        options["timeout"] = httpx.Timeout(timeout_seconds, connect=10.0)
    try:
        # http.request 是 HTTPX 方法：输入方法、URL、JSON字典和请求头，await 后得到 Response 对象。
        # json=body 让 HTTPX 把 dict 编码为 JSON；GET 不发送 JSON 正文，follow_redirects=False
        # 防止内部凭据随重定向请求发到其他地址。此时 response 还不是业务 data。
        response = await http.request(
            method,
            url,
            json=body if method == "POST" else None,
            headers=headers,
            follow_redirects=False,
            **options,
        )
    except httpx.TimeoutException as error:
        # HTTPX 的网络阶段超时，和外层 asyncio.timeout 的整次调查时间预算是两层限制。
        # 申请授权时即使超时，Java 也可能已经受理；由调用方决定如何核对原回执。
        code = "BUSINESS_TIMEOUT" if service == "BUSINESS" else "IAM_UNAVAILABLE"
        raise JavaClientError(code, f"{service} 响应超时", 503) from error
    except httpx.RequestError as error:
        raise JavaClientError(f"{service}_UNAVAILABLE", f"暂时无法连接 {service}", 503) from error

    try:
        # Response.json() 将响应正文解析为 Python 值，可能是 dict/list 或其他值。
        # 正文不是合法 JSON 时抛出 ValueError。
        reply = response.json()
    except ValueError as error:
        raise JavaClientError(f"{service}_PROTOCOL_INVALID", "Java 未返回 JSON", 502) from error
    if not isinstance(reply, dict):
        raise JavaClientError(f"{service}_PROTOCOL_INVALID", "Java 响应应为 JSON 对象", 502)
    # HTTPX 的 is_success 表示状态码为2xx，is_error 表示4xx/5xx；status_code 是具体整数。
    # reply 是普通字典，get("code") 取键值，键不存在则为 None，不会抛 KeyError。
    # Java 还可能用 HTTP200 返回业务拒绝，因此业务码也必须为 SUCCESS。
    if not response.is_success or reply.get("code") != "SUCCESS":
        status = response.status_code if response.is_error else 502
        if service == "IAM" and response.is_success:
            status = 403
        code = reply.get("code")
        if not isinstance(code, str) or not code or code == "SUCCESS":
            code = f"{service}_REJECTED"
        raise JavaClientError(code, f"{service} 拒绝了本次请求", status)
    # Java 外层形状：{"code": "SUCCESS", "data": {...}}；只把内部 data 交回 Service/工具函数。
    data = reply.get("data")
    # 撤权接口允许成功但 data 为空；读取身份、授权或案件事实时缺少 data 则没有可用的业务回执。
    if allow_empty and data is None:
        return {}
    if not isinstance(data, dict):
        raise JavaClientError(f"{service}_PROTOCOL_INVALID", "成功响应缺少 data 对象", 502)
    return data
