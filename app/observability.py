# -*- coding: utf-8 -*-
"""结构化运行观测：按 traceId 串联一次调查的模型调用耗时与真实 Token 用量。

为什么单独一个模块：单引擎图、多Agent主图和三个子Agent都要记录同一套指标，
把组装逻辑放在各自的业务函数里会复制四份、字段口径也会慢慢走偏。
这里只做两件事：
1、从 LangChain 的 AIMessage 里取出真实 Token 用量（取不到时明确标注为估算）；
2、用标准 logging 输出单行 key=value 日志，字段固定，便于日志平台按 traceId 聚合。

安全边界：这里只记录标识、耗时和计数，不打印用户问题原文、工具返回明细，
也不记录任何请求头、API Key 或 Token。日志字段全部是程序生成的标识或数值。
"""

from __future__ import annotations

import logging
from time import perf_counter

logger = logging.getLogger("ai16.observability")

# 累计器挂在 runtime 字典上，键名固定；每个请求（每次调查）各有一份。
USAGE_KEY = "modelUsage"


def new_usage() -> dict:
    """参数: 无。返回: 一份全零的 Token 与降级累计器。"""

    return {
        "promptTokens": 0,
        "completionTokens": 0,
        "totalTokens": 0,
        # usageSource=api 表示来自模型返回的真实用量；estimated 表示离线替身没有真实用量。
        "usageSource": "estimated",
        # 只要本次调查出现过一次降级重试，就置 True，便于在汇总日志里统计降级率。
        "usedFallback": False,
    }


def usage_of(runtime: dict) -> dict:
    """参数: 运行时上下文。返回: 本次调查的累计器；不存在时先创建后返回。"""

    return runtime.setdefault(USAGE_KEY, new_usage())


def token_usage(answer) -> dict:
    """从模型答复中提取 Token 用量。

    参数: answer 是 LangChain 的 AIMessage（也可能不是，需容错）。
    返回: {promptTokens, completionTokens, totalTokens, usageSource}。

    兼容两处来源：新版 LangChain 放在 usage_metadata（input_tokens/output_tokens），
    部分兼容层放在 response_metadata["token_usage"]（prompt_tokens/completion_tokens）。
    两处都没有时返回全零并标注 usageSource=estimated，不猜数值、不按字符数伪造。
    """

    usage = getattr(answer, "usage_metadata", None)
    if isinstance(usage, dict):
        prompt = int(usage.get("input_tokens") or 0)
        completion = int(usage.get("output_tokens") or 0)
        total = int(usage.get("total_tokens") or 0)
        if total or prompt or completion:
            return {
                "promptTokens": prompt,
                "completionTokens": completion,
                "totalTokens": total or (prompt + completion),
                "usageSource": "api",
            }
    metadata = getattr(answer, "response_metadata", None) or {}
    token_usage_metadata = metadata.get("token_usage") or {}
    if isinstance(token_usage_metadata, dict):
        prompt = int(token_usage_metadata.get("prompt_tokens") or 0)
        completion = int(token_usage_metadata.get("completion_tokens") or 0)
        total = int(token_usage_metadata.get("total_tokens") or 0)
        if total or prompt or completion:
            return {
                "promptTokens": prompt,
                "completionTokens": completion,
                "totalTokens": total or (prompt + completion),
                "usageSource": "api",
            }
    return {
        "promptTokens": 0,
        "completionTokens": 0,
        "totalTokens": 0,
        "usageSource": "estimated",
    }


def record_usage(runtime: dict, answer, used_fallback: bool) -> dict:
    """把一次模型答复的用量累加进本次调查的累计器。

    参数: runtime 是运行时上下文；answer 是模型答复；used_fallback 表示本次是否走了备用模型。
    返回: 累加后的累计器（内容与 runtime 里的是同一份字典）。
    """

    usage = usage_of(runtime)
    single = token_usage(answer)
    usage["promptTokens"] += single["promptTokens"]
    usage["completionTokens"] += single["completionTokens"]
    usage["totalTokens"] += single["totalTokens"]
    if single["usageSource"] == "api":
        usage["usageSource"] = "api"
    if used_fallback:
        usage["usedFallback"] = True
    return usage


def _identity(runtime: dict) -> dict:
    """参数: 运行时上下文。返回: 日志里用于串联同一次调查的标识字段。

    这些标识都是程序生成的编号或枚举，不含业务正文，可以安全写入日志。
    """

    settings = runtime.get("settings")
    engine_mode = getattr(settings, "investigation_engine_mode", None)
    if engine_mode is None:
        engine_mode = runtime.get("engineMode") or "single"
    return {
        "traceId": runtime.get("traceId") or "-",
        "runId": runtime.get("runId") or "-",
        "caseId": runtime.get("caseId") or "-",
        "engineMode": engine_mode,
    }


def _format(fields: dict) -> str:
    """参数: 字段字典。返回: 单行 key=value 文本；值里有空格时加引号，保证可被逐列解析。"""

    parts = []
    for key, value in fields.items():
        text = str(value)
        if any(char in text for char in (" ", "=", "\t", "\n")):
            text = '"' + text.replace('"', "'") + '"'
        parts.append(f"{key}={text}")
    return " ".join(parts)


def log_model_call(
    runtime: dict,
    node: str,
    call_key: str,
    started_at: float,
    answer,
    used_fallback: bool,
) -> None:
    """记录一次模型调用的耗时与用量。

    参数: runtime 运行时上下文；node 节点名；call_key 账本调用键；
        started_at 是 perf_counter() 的开始时刻；answer 模型答复；used_fallback 是否降级。
    返回: 无返回值；输出一行 INFO 日志。
    """

    usage = record_usage(runtime, answer, used_fallback)
    single = token_usage(answer)
    fields = _identity(runtime)
    fields.update(
        {
            "node": node,
            "callKey": call_key,
            "durationMs": round((perf_counter() - started_at) * 1000),
            "promptTokens": single["promptTokens"],
            "completionTokens": single["completionTokens"],
            "totalTokens": single["totalTokens"],
            "usageSource": single["usageSource"],
            "usedFallback": used_fallback,
            "cumulativeTotalTokens": usage["totalTokens"],
        }
    )
    logger.info("模型调用 %s", _format(fields))


def log_node_end(runtime: dict, node: str, started_at: float, model_calls: int = 0) -> None:
    """记录一个图节点的结束耗时与本次调查的累计指标。

    参数: runtime 运行时上下文；node 节点名；started_at 节点开始时的 perf_counter()；
        model_calls 是本节点内发生的模型调用次数（由调用方用调用前后计数相减得到）。
    返回: 无返回值；输出一行 INFO 日志。
    """

    usage = usage_of(runtime)
    fields = _identity(runtime)
    fields.update(
        {
            "node": node,
            "durationMs": round((perf_counter() - started_at) * 1000),
            "modelCalls": model_calls,
            "promptTokens": usage["promptTokens"],
            "completionTokens": usage["completionTokens"],
            "totalTokens": usage["totalTokens"],
            "usageSource": usage["usageSource"],
            "usedFallback": usage["usedFallback"],
        }
    )
    logger.info("节点结束 %s", _format(fields))
