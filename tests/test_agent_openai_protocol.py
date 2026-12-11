"""以 HTTPX 内存传输模拟百炼兼容接口，验证真实 ChatOpenAI 发出的工具协议。"""

import json
from uuid import uuid4

import httpx
from langchain_openai import ChatOpenAI

from app.graphs.case_brief import investigate
from tests.case_investigation.offline_model import classroom_draft
from tests.test_graph_case_brief import MemoryLedger, RecordJava, queued_run


async def test_real_sdk_sends_tools_and_receives_original_provider_id():
    """参数: 无。返回: 验证 SDK 的 JSON、同一工具回执关联、原始响应号与实际用量。"""
    recorded = []

    class ProtocolLedger(MemoryLedger):
        """只为此测试登记模型平台的请求号与返回的 token 数。"""

        async def record_model_reply(
            self, run, op, payload, *, usage, provider_request_id, error_code=None
        ):
            """参数: 真实 SDK 解析后的本轮应答。返回: 无，保存可核查的模拟计费。"""
            assert error_code is None
            recorded.append((provider_request_id, usage["total_tokens"]))
            self.results[op] = payload

    def model_endpoint(request: httpx.Request) -> httpx.Response:
        """参数: 实际 OpenAI SDK 构建的 HTTP 请求。返回: 两轮不同的合成工具调用响应。"""
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        schema = {item["function"]["name"]: item["function"] for item in body["tools"]}
        assert set(schema) == {
            "InvestigationDraft",
            "read_record",
            "get_case_context",
            "get_case_blockers",
            "get_delivery_chain",
        }
        assert all(
            schema[n]["parameters"]["properties"] == {}
            for n in schema
            if n not in {"InvestigationDraft", "read_record"}
        )
        assert body["enable_thinking"] is False
        packet = json.loads(body["messages"][-1]["content"])
        if "case-blockers" not in packet["queriedTools"]:
            name, args, call_id, receipt_id = "get_case_blockers", {}, "call-blockers", "chatcmpl-1"
        elif not packet["readRecords"]:
            feedback = next(m for m in body["messages"] if m["role"] == "tool")
            assert feedback["tool_call_id"] == "call-blockers"
            assert json.loads(feedback["content"])["readKind"] == "JAVA_TOOL"
            name, args, call_id, receipt_id = (
                "read_record",
                {"sourceKey": "REFUND:1"},
                "call-record",
                "chatcmpl-2",
            )
        else:
            feedback = next(m for m in body["messages"] if m["role"] == "tool")
            assert feedback["tool_call_id"] == "call-record"
            assert len(json.loads(feedback["content"])["evidenceIds"]) == 2
            assert json.loads(feedback["content"])["readKind"] == "AUTHORIZED_SNAPSHOT"
            name, args, call_id, receipt_id = (
                "InvestigationDraft",
                classroom_draft(packet),
                "call-report",
                "chatcmpl-3",
            )
        return httpx.Response(
            200,
            json={
                "id": receipt_id,
                "created": 1,
                "object": "chat.completion",
                "model": "classroom-qwen",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": call_id,
                                    "type": "function",
                                    "function": {"name": name, "arguments": json.dumps(args)},
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
            },
        )

    db = ProtocolLedger()
    async with httpx.AsyncClient(transport=httpx.MockTransport(model_endpoint)) as http:
        model = ChatOpenAI(
            model="classroom-qwen",
            api_key=uuid4().hex,
            base_url="https://ai.test/v1",
            http_async_client=http,
            max_retries=0,
            use_responses_api=False,
            extra_body={"enable_thinking": False},
        )
        await investigate(db, RecordJava(), model, queued_run())
    assert db.report and recorded == [("chatcmpl-1", 18), ("chatcmpl-2", 18), ("chatcmpl-3", 18)]
