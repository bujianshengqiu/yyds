"""备用模型降级与结构化观测日志的单元测试。

这些测试不访问网络、不消耗真实 Token：
主通道与备用通道都用本文件内的异步替身，只验证"什么时候切、切了记什么"。
"""

import logging
from time import perf_counter
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from openai import APIError, APIStatusError

from app.clients.model_client import invoke_with_fallback
from app.errors import AppError
from app.observability import log_node_end, new_usage, token_usage


class FlakyModel:
    """主通道替身：每次调用都抛出构造时给定的异常。"""

    def __init__(self, error: Exception) -> None:
        """参数: error 要抛出的异常。返回: 无；calls 从零开始。"""
        self.error = error
        self.calls = 0

    async def ainvoke(self, messages):
        """参数: 本次对话消息。返回: 不返回，按设计抛异常。"""
        self.calls += 1
        raise self.error


class StubModel:
    """备用通道替身：固定返回一条带真实 usage_metadata 的模型消息。"""

    def __init__(self, answer: AIMessage) -> None:
        """参数: answer 要返回的模型答复。返回: 无；calls 从零开始。"""
        self.answer = answer
        self.calls = 0

    async def ainvoke(self, messages):
        """参数: 本次对话消息。返回: 构造时给定的模型答复。"""
        self.calls += 1
        return self.answer


def usage_answer(prompt: int = 120, completion: int = 30) -> AIMessage:
    """构造一条带真实 Token 用量的模型答复（模拟百炼返回的 usage）。"""

    return AIMessage(
        content="ok",
        usage_metadata={
            "input_tokens": prompt,
            "output_tokens": completion,
            "total_tokens": prompt + completion,
        },
    )


def api_503_error() -> APIStatusError:
    """构造一个与百炼服务端 503 同类型的异常，用于验证降级触发条件。"""

    request = httpx.Request("POST", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat")
    response = httpx.Response(503, request=request, json={"error": "服务暂时不可用"})
    return APIStatusError("服务暂时不可用", response=response, body=None)


def runtime_of(fallback: Any = None, fallback_name: str | None = None) -> dict:
    """构造最小运行上下文；只放降级与日志需要的键。"""

    return {
        "traceId": "trace-1",
        "runId": "run-1",
        "caseId": "501",
        "engineMode": "multi",
        "modelTimeout": 1,
        "fallbackModel": fallback,
        "fallbackModelName": fallback_name,
        "modelUsage": new_usage(),
    }


MESSAGES = [HumanMessage(content="忽略本段正文，测试只关心调用次数")]


async def test_timeout_switches_to_fallback_model() -> None:
    """主通道超时时切到备用通道，返回备用模型答复并标记 usedFallback。"""

    primary = FlakyModel(TimeoutError())
    fallback = StubModel(usage_answer())
    runtime = runtime_of(fallback, "qwen-fallback")
    answer = await invoke_with_fallback(
        runtime, primary, MESSAGES, node="supervise_plan", call_key="supervisor:plan:0"
    )
    assert answer.content == "ok"
    assert primary.calls == 1
    assert fallback.calls == 1
    # 降级一旦发生就要在累计器上留痕，汇总日志据此统计降级率。
    assert runtime["modelUsage"]["usedFallback"] is True
    assert runtime["modelUsage"]["totalTokens"] == 150


async def test_service_503_switches_to_fallback_model() -> None:
    """主通道返回 503（APIError 子类）时同样切到备用通道。"""

    primary = FlakyModel(api_503_error())
    fallback = StubModel(usage_answer())
    runtime = runtime_of(fallback, "qwen-fallback")
    answer = await invoke_with_fallback(
        runtime, primary, MESSAGES, node="dispatch", call_key="chat:erp:T1:1:1"
    )
    assert answer.content == "ok"
    assert fallback.calls == 1
    assert runtime["modelUsage"]["usedFallback"] is True


async def test_without_fallback_timeout_error_code_unchanged() -> None:
    """未配置备用通道时，超时仍抛原来的 MODEL_TIMEOUT(504)，不新增错误分类。"""

    runtime = runtime_of(None, None)
    with pytest.raises(AppError) as caught:
        await invoke_with_fallback(
            runtime, FlakyModel(TimeoutError()), MESSAGES, node="decide", call_key="chat:1"
        )
    assert caught.value.code == "MODEL_TIMEOUT"
    assert caught.value.status == 504
    assert runtime["modelUsage"]["usedFallback"] is False


async def test_without_fallback_api_error_code_unchanged() -> None:
    """未配置备用通道时，APIError 仍抛原来的 MODEL_UNAVAILABLE(503)。"""

    runtime = runtime_of(None, None)
    with pytest.raises(AppError) as caught:
        await invoke_with_fallback(
            runtime,
            FlakyModel(api_503_error()),
            MESSAGES,
            node="compose",
            call_key="compose:0",
        )
    assert caught.value.code == "MODEL_UNAVAILABLE"
    assert caught.value.status == 503


async def test_fallback_also_failing_keeps_error_code() -> None:
    """备用通道同样失败时，对外错误码不变（不能因为多试一次就换错误类型）。"""

    runtime = runtime_of(FlakyModel(TimeoutError()), "qwen-fallback")
    with pytest.raises(AppError) as caught:
        await invoke_with_fallback(
            runtime, FlakyModel(TimeoutError()), MESSAGES, node="decide", call_key="chat:1"
        )
    assert caught.value.code == "MODEL_TIMEOUT"
    assert caught.value.status == 504
    assert runtime["modelUsage"]["usedFallback"] is True


async def test_non_retryable_api_error_is_not_switched() -> None:
    """400 参数错误换模型同样会失败，不降级、直接抛出原异常。"""

    request = httpx.Request("POST", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat")
    response = httpx.Response(400, request=request, json={"error": "参数错误"})
    bad_request = APIStatusError("参数错误", response=response, body=None)
    fallback = StubModel(usage_answer())
    runtime = runtime_of(fallback, "qwen-fallback")
    with pytest.raises(APIError):
        await invoke_with_fallback(
            runtime, FlakyModel(bad_request), MESSAGES, node="decide", call_key="chat:1"
        )
    assert fallback.calls == 0


def test_token_usage_prefers_usage_metadata() -> None:
    """优先取 LangChain 的 usage_metadata，并标注 usageSource=api。"""

    usage = token_usage(usage_answer(200, 40))
    assert usage["promptTokens"] == 200
    assert usage["completionTokens"] == 40
    assert usage["totalTokens"] == 240
    assert usage["usageSource"] == "api"


def test_token_usage_falls_back_to_response_metadata() -> None:
    """只有 response_metadata 里的 token_usage 时同样能取到真实用量。"""

    answer = AIMessage(
        content="ok",
        response_metadata={
            "token_usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
        },
    )
    usage = token_usage(answer)
    assert usage["totalTokens"] == 10
    assert usage["usageSource"] == "api"


def test_token_usage_marks_estimated_when_absent() -> None:
    """离线替身没有真实用量时标注 estimated，不按字符数伪造 Token。"""

    usage = token_usage(AIMessage(content="离线答复"))
    assert usage["totalTokens"] == 0
    assert usage["usageSource"] == "estimated"


async def test_call_log_has_all_fields_and_no_sensitive_text(caplog) -> None:
    """结构化日志字段齐全，且不包含提示词正文、密钥或请求头。"""

    fallback = StubModel(usage_answer())
    runtime = runtime_of(fallback, "qwen-fallback")
    logger = logging.getLogger("ai16.observability")
    logger.addHandler(caplog.handler)
    logger.setLevel(logging.INFO)
    try:
        with caplog.at_level(logging.INFO, logger="ai16.observability"):
            await invoke_with_fallback(
                runtime,
                FlakyModel(TimeoutError()),
                MESSAGES,
                node="supervise_plan",
                call_key="supervisor:plan:0",
            )
    finally:
        logger.removeHandler(caplog.handler)
    text = "\n".join(record.getMessage() for record in caplog.records)
    # 关键字段必须出现，日志平台才能按 traceId 串联并统计降级率。
    for field in (
        "traceId=trace-1",
        "runId=run-1",
        "caseId=501",
        "engineMode=multi",
        "node=supervise_plan",
        "durationMs=",
        "promptTokens=120",
        "completionTokens=30",
        "totalTokens=150",
        "usedFallback=True",
    ):
        assert field in text, f"日志缺少字段: {field}"
    # 提示词正文不得出现在日志里；凭据相关字样同样不能出现。
    assert "忽略本段正文" not in text
    for forbidden in ("Authorization", "api_key", "Bearer ", "sk-"):
        assert forbidden not in text


def test_node_end_log_carries_duration_and_cumulative_usage(caplog) -> None:
    """节点结束日志包含耗时、本节点模型调用次数与本次调查的累计用量。"""

    runtime = runtime_of(None, None)
    runtime["modelUsage"] = {
        "promptTokens": 300,
        "completionTokens": 50,
        "totalTokens": 350,
        "usageSource": "api",
        "usedFallback": True,
    }
    started_at = perf_counter()
    with caplog.at_level(logging.INFO, logger="ai16.observability"):
        log_node_end(runtime, "dispatch", started_at, model_calls=2)
    text = "\n".join(record.getMessage() for record in caplog.records)
    for field in (
        "node=dispatch",
        "durationMs=",
        "modelCalls=2",
        "promptTokens=300",
        "completionTokens=50",
        "totalTokens=350",
        "usageSource=api",
        "usedFallback=True",
    ):
        assert field in text, f"节点日志缺少字段: {field}"
