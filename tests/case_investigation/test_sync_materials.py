"""真实执行七步Service和LangGraph，只替换外部Java与模型，核对材料与资金不混用。"""

import base64
import copy
import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import AIMessage, ToolMessage
from pydantic import SecretStr

from app.errors import AppError
from app.investigation_settings import InvestigationSettings
from app.materials.investigation import PROFILE, PROJECTION, RENDERER
from app.schemas.case_investigation import InvestigationRequest
from app.services.case_investigation import investigate
from tests.case_investigation.test_sync_investigation import NOW, JavaScenario, ScriptedModel

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aen8AAAAASUVORK5CYII="
)


class MaterialsScenario(JavaScenario):
    """内存中的Java材料契约，用于证明身份、固定原件、分页和最终复核均被执行。"""

    def __init__(self):
        """参数: 无。返回: 无；准备退款处理中、固定交易截图和独立材料授权。"""
        super().__init__()
        self.grant = None
        self.bad_page = False
        self.deny_final = False
        self.check_count = 0
        self.page_count = 1
        self.source = {
            "materialId": "101",
            "materialType": "OTHER",
            "sourceHash": "c" * 64,
            "sourceSize": 123,
            "mediaType": "image/png",
            "objectVersionId": "fixed-v1",
            "reviewStatus": "UNREVIEWED",
        }

    def handle(self, request):
        """参数: 本次真实程序发出的HTTP请求。返回: 有明确来源的受控Java回执。"""
        path, body = request.url.path, json.loads(request.content)
        if path.endswith("/agent-authorizations") and body.get("toolProfile") == PROFILE:
            assert body["materialIds"] == ["101"] and body["expectedCaseVersion"] == 14
            assert request.headers["authorization"] == "Bearer login-secret.signature"
            self.grant = {
                "runId": body["runId"],
                "grantId": str(uuid4()),
                "tenantId": "1",
                "companyId": "4",
                "actorId": "9",
                "caseId": "501",
                "toolProfile": PROFILE,
                "projectionVersion": PROJECTION,
                "status": "ACTIVE",
                "expiresAt": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
                "basisHash": "b" * 64,
                "materialScope": {"caseVersion": 14, "materials": [self.source]},
            }
            data = copy.deepcopy(self.grant)
        elif path.endswith("/standard-pages"):
            # 标准页允许下载及渲染所需时间，不能被普通Java查询的短超时提前切断。
            assert request.extensions["timeout"]["read"] == 45.0
            assert request.extensions["timeout"]["connect"] == 10.0
            assert body["grantId"] == self.grant["grantId"] and body["materialId"] == "101"
            assert body["expectedBasisHash"] == "b" * 64
            data = {
                **self.grant,
                **self.source,
                "pageNo": body["pageNo"],
                "pageCount": self.page_count,
                "pageHash": hashlib.sha256(PNG).hexdigest(),
                "width": 1,
                "height": 1,
                "rendererVersion": RENDERER,
                "imageBase64": base64.b64encode(PNG).decode(),
            }
            if self.bad_page:
                data["sourceHash"] = "d" * 64
        elif (
            path.endswith("/validate-basis") and self.grant and body["runId"] == self.grant["runId"]
        ):
            self.check_count += 1
            if self.deny_final and self.check_count >= 3:
                return httpx.Response(409, json={"code": "MATERIAL_BASIS_CHANGED"})
            data = {"basisHash": "b" * 64, "projectionVersion": PROJECTION, "validatedAt": NOW}
        else:
            response = super().handle(request)
            if response.status_code != 200:
                return response
            data = response.json()["data"]
            if path.endswith("/simple-case-summary"):
                data["facts"].extend(
                    [
                        self.fact("case.caseVersion", 14, "CASE_CONTEXT"),
                        self.fact("case.modelCode", "W20", "CASE_CONTEXT"),
                        self.fact("case.serialNo", "SN-01", "CASE_CONTEXT"),
                    ]
                )
            if path.endswith("/simple-refund-progress"):
                data["facts"].append(
                    self.fact("refund.requestedAt", "2026-11-28T03:00:00Z", "REFUND_TIMING")
                )
        return httpx.Response(200, json={"code": "SUCCESS", "data": data})


class MaterialModel(ScriptedModel):
    """先查业务再主动提出材料工具请求，最终只提交受限业务报告。"""

    def bind_tools(self, tools, **kwargs):
        """参数: 实际开放工具。返回: 自身；断言本次确实开放材料工具。"""
        assert "read_case_materials" in {item["function"]["name"] for item in tools}
        return self

    async def ainvoke(self, messages):
        """参数: 完整消息。返回: 下一个事实/材料请求，或保留真实资金状态的候选报告。"""
        material_messages = [
            item
            for item in messages
            if isinstance(item, ToolMessage) and item.name == "read_case_materials"
        ]
        facts = [item for item in messages if item not in material_messages]
        if sum(isinstance(item, ToolMessage) for item in facts) >= 2 and not material_messages:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "read_case_materials",
                        "args": {},
                        "id": str(uuid4()),
                        "type": "tool_call",
                    }
                ],
            )
        return await super().ainvoke(facts)


class Vision:
    """受控视觉只抄日期，用调用次数证明查询/最终复核不会重复付费识读。"""

    def __init__(self):
        """参数: 无。返回: 无；初始化调用计数。"""
        self.calls = 0

    async def ainvoke(self, messages, **options):
        """参数: 单页消息和JSON输出选项。返回: 两个有框的日期候选。"""
        assert options["response_format"] == {"type": "json_object"}
        self.calls += 1
        return AIMessage(
            content=json.dumps(
                {
                    "fields": [
                        {
                            "field": field,
                            "legibility": "READABLE",
                            "items": [{"value": value, "quote": value, "bbox": [1, 1, 100, 100]}],
                        }
                        for field, value in (
                            ("coverageStart", "2026-11-01"),
                            ("coverageEnd", "2026-11-27"),
                        )
                    ]
                }
            )
        )


async def run_material(java=None, model_type=MaterialModel):
    """参数: 可注入异常的Java回执。返回: 报告与视觉计数；不用真实文件、数据库或模型费用。"""
    java, vision = java or MaterialsScenario(), Vision()
    settings = InvestigationSettings(
        _env_file=None,
        ai_service_token=SecretStr("service-secret"),
        materials_enabled=True,
        vision_enabled=True,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(java.handle)) as http:
        result = await investigate(
            InvestigationRequest(
                caseId="501", question="截图日期是否支持未到账的说法？", materialIds=["101"]
            ),
            "Bearer login-secret.signature",
            "4",
            "trace-material",
            {
                "settings": settings,
                "http": http,
                "model": model_type(java),
                "modelName": "test-chat",
                "modelTimeout": 2,
                "visionModel": vision,
            },
        )
    return result, java, vision


async def test_full_graph_reads_candidate_and_keeps_refund_pending():
    """参数: 无。返回: 无；已识读材料独立于已核实资金事实，原文来源保留固定页。"""
    report, java, vision = await run_material()
    assert report["report"]["progressCode"] == "REFUND_PENDING"
    assert report["materials"]["items"][0]["comparisons"][0]["status"] == "OUTDATED"
    assert report["materials"]["items"][0]["reviewStatus"] == "UNREVIEWED"
    assert (
        report["materials"]["items"][0]["candidates"][0]["pageHash"]
        == hashlib.sha256(PNG).hexdigest()
    )
    assert vision.calls == 1 and java.check_count >= 3
    assert "grantId" not in str(report) and "login-secret" not in str(report)


async def test_wrong_original_page_rejected_before_model():
    """参数: 无。返回: 无；错误材料摘要不能借合法PNG骗过固定范围检查。"""
    java = MaterialsScenario()
    java.bad_page = True
    with pytest.raises(AppError) as error:
        await run_material(java)
    assert error.value.code == "MATERIAL_PAGE_MISMATCH"


async def test_material_changed_at_publication_blocks_entire_report():
    """参数: 无。返回: 无；模型答复已收到，也不能发布已经失效的材料结果。"""
    java = MaterialsScenario()
    java.deny_final = True
    with pytest.raises(AppError) as error:
        await run_material(java)
    assert error.value.code == "MATERIAL_BASIS_CHANGED"


async def test_all_pdf_pages_are_read_without_silent_truncation():
    """参数: 无。返回: 无；两页均调用视觉并保留两处原页来源。"""
    java = MaterialsScenario()
    java.page_count = 2
    report, _, vision = await run_material(java)
    assert vision.calls == 2
    assert [row["pageNo"] for row in report["materials"]["items"][0]["pages"]] == [1, 2]


class MaterialFirstModel(MaterialModel):
    """测试模型先要求看材料，再根据工具补查回执直接形成业务报告。"""

    async def ainvoke(self, messages):
        """参数: 实际图消息。返回: 材料调用或基于已收到原值的报告，不再补调相同业务工具。"""
        material_messages = [item for item in messages if isinstance(item, ToolMessage)]
        if not material_messages:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "read_case_materials",
                        "args": {},
                        "id": str(uuid4()),
                        "type": "tool_call",
                    }
                ],
            )
        receipt = json.loads(material_messages[-1].content)
        business = receipt["supportingBusinessReceipts"]
        assert set(business) == {"read_handling_progress", "read_refund_progress"}
        values = {
            row["fieldPath"]: row["value"]
            for result in business.values()
            for row in result["facts"]
        }
        assert values["handling.stage"] == "REFUND_PENDING"
        assert values["refund.amount_fen"] == 189900
        # 测试报告生成器从这份实际收到的原回执取值，不能偷偷访问图的私有state。
        source_messages = [item for item in messages if not isinstance(item, ToolMessage)]
        for name, result in business.items():
            source_messages.append(
                ToolMessage(content=json.dumps(result), name=name, tool_call_id=name)
            )
        return await ScriptedModel.ainvoke(self, source_messages)


async def test_material_first_returns_supporting_business_values_without_redundant_tools():
    """参数: 无。返回: 无；证明模型选材料优先时，两轮即可看到完整基准并交回合法报告。"""
    result, java, vision = await run_material(model_type=MaterialFirstModel)
    assert result["modelCalls"] == 2
    assert result["report"]["progressCode"] == "REFUND_PENDING"
    assert vision.calls == 1
    assert all(not item["reused"] for item in result["toolCalls"])
