"""视觉输入和账本恢复边界；使用真实 LangChain 消息和确定性模型替身，不产生费用。"""

import json
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage

from app.errors import AppError
from app.materials.model import read_candidates
from tests.test_day04_material_rules import page_fixture, vision_result


class MemoryLedger:
    """仅代替持久层，保留首次外发、成功回放、失败不可自动重发的账本约束。"""

    def __init__(self):
        """参数: 无。返回: 无，准备独立的尝试记录和发布槽。"""
        self.entries = {}
        self.used = 0
        self.report = None
        self.pages = []

    async def start_call(self, run, kind, name, operation, basis, reserve):
        """参数: 正式调用身份及预占。返回: 首次外发标记，或同输入的已确认回执。"""
        key = str(operation)
        if key in self.entries:
            record = self.entries[key]
            assert (record["kind"], record["name"], record["basis"]) == (kind, name, basis)
            if record["status"] != "SUCCEEDED":
                raise AppError("OUTCOME_UNKNOWN", "原调用尚不可重发", 409)
            return key, deepcopy(record["payload"])
        self.entries[key] = {
            "kind": kind,
            "name": name,
            "basis": basis,
            "status": "SENT",
            "reserve": reserve,
        }
        return key, None

    async def record_model_reply(
        self, run, attempt, payload, *, usage=None, provider_request_id=None, error_code=None
    ):
        """参数: 平台原稿和用量。返回: 无，保存确认结果并结算一次。"""
        record = self.entries[attempt]
        record.update(
            status="FAILED" if error_code else "SUCCEEDED",
            payload=deepcopy(payload),
            error=error_code,
        )
        self.used += (usage or {}).get("total_tokens", 0)

    async def fail_call(self, run, kind, attempt, code, uncertain, **kwargs):
        """参数: 失败原因和是否未明。返回: 无，原尝试保留而不是伪装从未发出。"""
        self.entries[attempt].update(status="UNKNOWN" if uncertain else "FAILED", error=code)

    async def publish(self, run, report, observed):
        """参数: 原任务报告及核验时刻。返回: 无，记录图最终发布结果。"""
        self.report = deepcopy(report)


class VisionModel:
    """逐次返回指定的视觉原稿，也可模拟请求已发出但结果未明。"""

    def __init__(self, replies):
        """参数: 原稿或异常列表。返回: 无，初始化实际调用次数和输入消息。"""
        self.replies = list(replies)
        self.calls = 0
        self.messages = []

    async def ainvoke(self, messages):
        """参数: 真实模型消息。返回: 带用量的回复；异常代表外部调用没有可用回执。"""
        self.messages.append(messages)
        reply = self.replies[self.calls]
        self.calls += 1
        if isinstance(reply, Exception):
            raise reply
        return AIMessage(
            content=reply,
            usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        )


def model_run():
    """参数: 无。返回: 已固定视觉模型配置的最小任务身份。"""
    return {
        "run_id": uuid4(),
        "case_id": "38",
        "model_config": {"provider": "test", "maxOutputTokens": 4000},
    }


async def test_confirmed_page_replays_original_reply_without_second_charge():
    """参数: 无。返回: 同页恢复复用成功回执，候选和原稿保持一致且只计费一次。"""
    services = SimpleNamespace(
        store=MemoryLedger(), vision_model=VisionModel([json.dumps(vision_result())])
    )
    run, page = model_run(), page_fixture()
    first = await read_candidates(services, run, page, "basis")
    assert await read_candidates(services, run, page, "basis") == first
    assert services.vision_model.calls == 1 and services.store.used == 15
    assert len(services.store.entries) == 1
    messages = services.vision_model.messages[0]
    assert "W20" not in messages[0].content and "SN10" not in messages[0].content
    assert messages[1].content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    payload = next(iter(services.store.entries.values()))["payload"]
    assert set(payload) == {"inputHash", "content", "message"}
    assert payload["message"]["content"] == payload["content"]


@pytest.mark.parametrize(
    "reply,error",
    [("not json", "VISION_OUTPUT_INVALID"), (TimeoutError(), "MODEL_OUTCOME_UNKNOWN")],
)
async def test_invalid_or_unknown_reply_is_not_automatically_retried(reply, error):
    """参数: 畸形原稿或网络未明。返回: 原调用保留失败或未明状态，后续恢复不能自动再付费。"""
    services = SimpleNamespace(store=MemoryLedger(), vision_model=VisionModel([reply]))
    run, page = model_run(), page_fixture()
    with pytest.raises(AppError) as caught:
        await read_candidates(services, run, page, "basis")
    assert caught.value.code == error
    with pytest.raises(AppError) as repeated:
        await read_candidates(services, run, page, "basis")
    assert repeated.value.code == "OUTCOME_UNKNOWN" and services.vision_model.calls == 1
    assert services.store.used == (15 if isinstance(reply, str) else 0)


async def test_wrong_saved_input_and_changed_page_are_rejected_before_new_call():
    """参数: 无。返回: 既有回执不能用于别的提示词，页图变化也不能沿用原 pageHash。"""
    services = SimpleNamespace(
        store=MemoryLedger(), vision_model=VisionModel([json.dumps(vision_result())])
    )
    run, page = model_run(), page_fixture()
    await read_candidates(services, run, page, "basis")
    record = next(iter(services.store.entries.values()))
    record["payload"]["inputHash"] = "different"
    with pytest.raises(AppError) as caught:
        await read_candidates(services, run, page, "basis")
    assert caught.value.code == "MODEL_REPLAY_MISMATCH"
    with pytest.raises(AppError) as changed:
        await read_candidates(services, run, {**page, "png": b"changed"}, "basis")
    assert changed.value.code == "PAGE_CHANGED" and services.vision_model.calls == 1
