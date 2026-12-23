"""在新版四节点中验证中断回放，保留双路RAG、原文引用和视觉计数；不调用收费模型。"""

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr

from app.errors import AppError
from app.graphs import case_investigation as graph_module
from app.investigation_settings import InvestigationSettings
from app.knowledge.investigation_search import validate_knowledge_report
from app.materials.investigation_reading import read_page
from app.schemas.case_investigation import InvestigationRequest
from app.services.case_investigation import authorize_case, check_permission, validate_request
from app.services.case_investigation_report import validate_report
from tests.case_investigation.test_material_reading import PAGE
from tests.case_investigation.test_sync_knowledge import (
    TEXT,
    KnowledgeModel,
    KnowledgeScenario,
    LocalKnowledgeIO,
    patch_storage,
)
from tests.case_investigation.test_sync_materials import Vision


class SimulatedInterruption(Exception):
    """只用于模拟响应已经保存、节点检查点尚未写入时中断进程。"""


class MemoryLedger:
    """隔离数据库IO，保留确定/未明回执和最近检查点；真实SQL另由专用PG测试验证。"""

    def __init__(self, interrupt_kind=None):
        """参数: 指定首次确认后中断的调用种类。返回: 无；建立仅本测试使用的记录。"""
        self.calls = {}
        self.saved_state = None
        self.interrupt_kind = interrupt_kind
        self.interrupted = False
        self.replays = []

    async def before_call(self, row, key, kind, input_hash):
        """参数: 任务、位置、类别和输入。返回: 已确认响应；首次登记或拒绝未知输入。"""
        previous = self.calls.get(key)
        if previous:
            assert previous["kind"] == kind and previous["input_hash"] == input_hash
            if previous["status"] != "CONFIRMED":
                raise AppError("CALL_OUTCOME_UNKNOWN", "测试调用未确认", 409)
            self.replays.append(kind)
            return copy.deepcopy(previous["response"])
        self.calls[key] = {"kind": kind, "input_hash": input_hash, "status": "DISPATCHED"}
        return None

    async def confirm_call(self, row, key, response):
        """参数: 明确响应。返回: 无；先保存响应，再在指定位置模拟进程中断。"""
        call = self.calls[key]
        call.update(status="CONFIRMED", response=copy.deepcopy(response))
        if call["kind"] == self.interrupt_kind and not self.interrupted:
            self.interrupted = True
            raise SimulatedInterruption()

    async def checkpoint(self, row, state):
        """参数: 节点完成后的可序列化状态。返回: 无；保留真实图生成的检查点副本。"""
        self.saved_state = copy.deepcopy(state)


@pytest.mark.parametrize("interrupt_kind", ["CHAT", "EMBEDDING"])
async def test_confirmed_call_resume_keeps_hybrid_search_and_original_citation(
    monkeypatch, interrupt_kind
):
    """参数: 聊天或Embedding确认后中断。返回: 恢复后仍双路检索，费用调用仅执行一次。"""
    java = KnowledgeScenario()
    patch_storage(monkeypatch, java)
    # 数据库执行资格已有独立SQL测试，这里只替换节点开始的IO，图和检索八步实际执行。
    monkeypatch.setattr(graph_module, "check_execution", AsyncMock())
    ledger = MemoryLedger(interrupt_kind)
    settings = InvestigationSettings(_env_file=None, ai_service_token=SecretStr("service-secret"))
    model = KnowledgeModel(java, [{"query": "W20退款处理中如何解释"}])
    async with httpx.AsyncClient(transport=httpx.MockTransport(java.handle)) as http:
        resources = {
            "http": http,
            "settings": settings,
            "model": model,
            "modelName": "controlled-test",
            "modelTimeout": 1,
            "store": "read-only-test-store",
            "knowledge": LocalKnowledgeIO(java, http),
        }
        request = validate_request(
            InvestigationRequest(
                caseId="501", question="按指引解释退款进度", includeKnowledge=True
            ),
            "Bearer login-secret.signature",
            "4",
        )
        identity = await check_permission(request, "recovery-test", resources)
        runtime = await authorize_case(request, identity, "recovery-test", resources)
        runtime.update(jobStore=ledger, jobRow={})
        with pytest.raises(SimulatedInterruption):
            await graph_module.execute_investigation(request["question"], runtime)
        assert ledger.saved_state is not None
        assert ledger.saved_state["nextNode"] == (
            "decide" if interrupt_kind == "CHAT" else "execute_tools"
        )
        runtime["resumeState"] = ledger.saved_state
        state = await graph_module.execute_investigation(request["question"], runtime)

    assert interrupt_kind in ledger.replays
    assert java.audit.count("embedding") == 1
    assert java.audit.count("milvus") == 1 and java.audit.count("bm25") == 1
    assert validate_report(state)["progressCode"] == "REFUND_PENDING"
    knowledge = validate_knowledge_report(state, runtime)
    assert knowledge["citations"][0]["quote"] == TEXT
    assert knowledge["citations"][0]["chunkId"] == "4" * 64
    trace = state["retrievals"][0]
    assert trace["retrievalMode"] == "DENSE_BM25_RRF_V1" and trace["rrfK"] == 60
    assert trace["denseHits"] and trace["keywordHits"] and trace["fusedCandidates"]
    assert trace["returnedChunkIds"]
    assert ledger.saved_state["nextNode"] == "publish"


async def test_vision_confirmed_response_replays_without_new_request():
    """参数: 无。返回: 同页响应已确认但后续中断时，恢复只回放，分别统计请求与回放。"""
    ledger = MemoryLedger("VISION")
    vision = Vision()
    runtime = {
        "settings": SimpleNamespace(vision_timeout_seconds=1),
        "visionModel": vision,
        "jobStore": ledger,
        "jobRow": {},
    }
    first_stats = {"sent": 0, "replayed": 0}
    with pytest.raises(SimulatedInterruption):
        await read_page(PAGE, b"fixed-png", "OTHER", runtime, call_stats=first_stats)
    second_stats = {"sent": 0, "replayed": 0}
    candidates = await read_page(PAGE, b"fixed-png", "OTHER", runtime, call_stats=second_stats)
    assert vision.calls == 1
    assert first_stats == {"sent": 1, "replayed": 0}
    assert second_stats == {"sent": 0, "replayed": 1}
    assert {item["field"] for item in candidates} == {"coverageStart", "coverageEnd"}
    assert all(item["pageHash"] == PAGE["pageHash"] for item in candidates)


async def test_unconfirmed_vision_request_is_not_sent_again():
    """参数: 无。返回: 外发记录没有明确响应时，重复进入不能再请求视觉模型。"""
    ledger = MemoryLedger()
    vision = SimpleNamespace(ainvoke=AsyncMock(side_effect=TimeoutError()))
    runtime = {
        "settings": SimpleNamespace(vision_timeout_seconds=1),
        "visionModel": vision,
        "jobStore": ledger,
        "jobRow": {},
    }
    with pytest.raises(AppError) as initial:
        await read_page(PAGE, b"fixed-png", "OTHER", runtime)
    assert initial.value.code == "VISION_TIMEOUT"
    with pytest.raises(AppError) as recovered:
        await read_page(PAGE, b"fixed-png", "OTHER", runtime)
    assert recovered.value.code == "CALL_OUTCOME_UNKNOWN"
    assert vision.ainvoke.await_count == 1
