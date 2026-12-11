"""受控Java/模型回执测试：覆盖业务语义与安全边界，不调用真实模型、不修改课堂案例。"""

import asyncio
import copy
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import AIMessage, ToolMessage
from pydantic import SecretStr

from app.errors import AppError
from app.investigation_settings import InvestigationSettings
from app.schemas.case_investigation import InvestigationRequest
from app.services.case_investigation import investigate
from app.services.case_investigation_report import STAGES

PROFILE = "SIMPLE_CASE_INVESTIGATION_V1"
NOW = datetime.now(UTC).isoformat()


class JavaScenario:
    """只给测试使用的Java接口回执；每个场景都保留明确来源、用途和真实业务状态关系。"""

    def __init__(self, case_type="RETURN_REFUND", stage="REFUND_PENDING"):
        """参数: 测试案件类型和办理阶段。返回: 无；准备四种独立API回执。"""
        self.case_type = case_type
        self.stage = stage
        self.run_id = None
        self.calls = []
        self.grant_override = {}
        self.changed_basis = False
        self.deny_after_model = False
        self.tool_failure = False
        self.bad_usage = False

    def fact(self, field, value, usage):
        """参数: 原始字段、值及允许用途。返回: 一条可追溯的Java事实。"""
        source = "AFTERSALE_CASE:501" if field.startswith("case.") else "SIMPLE_HANDLING:301"
        if field.startswith("refund."):
            source = "SIMPLE_REFUND:301"
        if field.startswith("refundFact."):
            source = "REFUND_FACT:401"
        return {
            "sourceKey": source,
            "sourceVersion": "8",
            "fieldPath": field,
            "value": value,
            "allowedUsages": [usage],
        }

    def handle(self, request):
        """参数: mock HTTP请求。返回: 对应Java响应；记录实际访问以检查范围和重复查询。"""
        path = request.url.path
        body = json.loads(request.content)
        self.calls.append((path, body))
        if path.endswith("/access-decisions"):
            checks = sum(item[0].endswith("/access-decisions") for item in self.calls)
            if self.deny_after_model and checks > 1:
                return httpx.Response(403, json={"code": "PERMISSION_DENIED"})
            data = {
                "tenantId": "1",
                "companyId": "4",
                "userId": "9",
                "permissions": ["ai:case-brief"],
            }
        elif path.endswith("/agent-authorizations"):
            self.run_id = body["runId"]
            data = {
                "runId": self.run_id,
                "grantId": str(uuid4()),
                "caseId": "501",
                "tenantId": "1",
                "companyId": "4",
                "actorId": "9",
                "status": "ACTIVE",
                "toolProfile": PROFILE,
                "generation": 1,
                "expiresAt": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
                **self.grant_override,
            }
        elif path.endswith("/validate-basis"):
            if self.changed_basis:
                return httpx.Response(409, json={"code": "BASIS_CHANGED"})
            data = {"basisHash": "a" * 64, "validatedAt": NOW}
        else:
            assert body["arguments"] == {}
            assert body["runId"] == self.run_id
            if self.tool_failure:
                return httpx.Response(503, json={"code": "BUSINESS_UNAVAILABLE"})
            code = path.rsplit("/", 1)[-1]
            if code == "simple-case-summary":
                assert body["expectedBasisHash"] is None
                facts = [
                    self.fact("case.caseId", "501", "CASE_CONTEXT"),
                    self.fact("case.requestType", self.case_type, "CASE_CONTEXT"),
                    self.fact("case.status", "READY_FOR_REVIEW", "CASE_CONTEXT"),
                ]
            elif code == "simple-handling-progress":
                assert body["expectedBasisHash"] == "a" * 64
                facts = [
                    self.fact(
                        "handling.lookupResult",
                        "NOT_CREATED" if self.stage == "NOT_CREATED" else "FOUND",
                        "HANDLING_LOOKUP",
                    ),
                    self.fact("handling.stage", self.stage, self.stage),
                    self.fact("handling.requestType", self.case_type, "CASE_CONTEXT"),
                    self.fact(
                        "handling.testPassed",
                        self.stage == "WAITING_DELIVERY",
                        "REPAIR_TEST_PASSED",
                    ),
                    self.fact(
                        "handling.returnAccepted",
                        self.case_type == "RETURN_REFUND",
                        "RETURN_ACCEPTED",
                    ),
                    self.fact("handling.refund_amount_fen", 189900, "REFUND_AMOUNT"),
                    self.fact("handling.currency", "CNY", "REFUND_AMOUNT"),
                    self.fact(
                        "handling.repairReceived",
                        self.case_type == "REPAIR"
                        and self.stage in ("REPAIRING", "WAITING_DELIVERY"),
                        "REPAIR_RECEIVED",
                    ),
                    self.fact("handling.customerCollected", False, "CUSTOMER_COLLECTED"),
                ]
            else:
                assert code == "simple-refund-progress"
                status = "SUCCEEDED" if self.stage == "REFUNDED" else "PENDING"
                usage = "REFUND_SUCCEEDED" if status == "SUCCEEDED" else "REFUND_PENDING"
                facts = [
                    self.fact("refund.lookupResult", "FOUND", "REFUND_LOOKUP"),
                    self.fact("refund.status", status, usage),
                    self.fact("refund.refundNo", "RF-TEST-301", "REFUND_NUMBER"),
                    self.fact("refund.amount_fen", 189900, "REFUND_AMOUNT"),
                    self.fact("refund.currency", "CNY", "REFUND_AMOUNT"),
                    self.fact("refund.confirmed_success", status == "SUCCEEDED", usage),
                ]
                if status == "SUCCEEDED":
                    facts.extend(
                        [
                            self.fact("refundFact.externalRefundNo", "CHANNEL-RF-401", usage),
                            self.fact("refundFact.succeededAt", NOW, usage),
                        ]
                    )
            if self.bad_usage:
                facts[0]["allowedUsages"] = ["UNRELATED"]
            data = {
                "basisHash": "a" * 64,
                "observedAt": NOW,
                "projectionVersion": PROFILE,
                "complete": True,
                "facts": facts,
                "blockerIds": [],
                "requiredObservations": [],
                "allowedSuggestedActions": [STAGES[self.stage][1]],
            }
        return httpx.Response(200, json={"code": "SUCCESS", "data": data})


class ScriptedModel:
    """只在tests中使用的模型替身，用受控响应证明程序不会把错误候选报告发布出去。"""

    def __init__(self, scenario, mutation=None):
        """参数: 业务场景和可选坏报告修改函数。返回: 无。"""
        self.scenario = scenario
        self.mutation = mutation
        self.messages = []
        self.tool_name = "read_handling_progress"
        self.tool_args = {}
        self.delay = 0
        self.always_query = False

    def bind_tools(self, tools, **kwargs):
        """参数: 真实业务给模型的工具说明。返回: 本测试替身，检查只开放两种固定查询。"""
        assert [item["function"]["name"] for item in tools] == [
            "read_handling_progress",
            "read_refund_progress",
        ]
        return self

    async def ainvoke(self, messages):
        """参数: 含既有事实的对话。返回: 先请求办理、按类型补查退款，再提交结构化候选。"""
        await asyncio.sleep(self.delay)
        self.messages = copy.deepcopy(messages)
        tools = [item for item in messages if isinstance(item, ToolMessage)]
        name = self.tool_name
        if tools and self.scenario.case_type == "RETURN_REFUND":
            name = "read_refund_progress"
        needed = 2 if self.scenario.case_type == "RETURN_REFUND" else 1
        if len(tools) < needed or self.always_query:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": name,
                        "args": self.tool_args,
                        "id": str(uuid4()),
                        "type": "tool_call",
                    }
                ],
            )
        summary = json.loads(messages[2].content.split("：", 1)[1])
        evidence = list(summary["facts"])
        for message in tools:
            evidence.extend(json.loads(message.content)["facts"])
        fields = {item["fieldPath"]: item for item in evidence}
        claims = [
            {"claimType": "CASE_TYPE", "evidenceIds": [fields["case.requestType"]["evidenceId"]]},
            {
                "claimType": "HANDLING_STAGE",
                "evidenceIds": [fields["handling.stage"]["evidenceId"]],
            },
        ]
        if self.scenario.case_type == "RETURN_REFUND":
            claims.append(
                {
                    "claimType": "REFUND_SUCCEEDED"
                    if self.scenario.stage == "REFUNDED"
                    else "REFUND_PENDING",
                    "evidenceIds": [
                        item["evidenceId"]
                        for key, item in fields.items()
                        if key.startswith(("refund.", "refundFact."))
                    ],
                }
            )
        candidate = {
            "caseType": self.scenario.case_type,
            "progressCode": self.scenario.stage,
            "suggestedActionCode": STAGES[self.scenario.stage][1],
            "confirmedFacts": claims,
            "refundAmountFen": 189900 if self.scenario.case_type == "RETURN_REFUND" else None,
            "currency": "CNY" if self.scenario.case_type == "RETURN_REFUND" else None,
            "evidenceIds": [item["evidenceId"] for item in evidence],
        }
        if self.mutation:
            self.mutation(candidate)
        return AIMessage(content=json.dumps(candidate, ensure_ascii=False))


async def run(scenario=None, mutation=None, tool_budget=3, **options):
    """参数: 业务和模型故障选项。返回: 七步主线真实执行结果、模拟连接和可检查的消息。"""
    scenario = scenario or JavaScenario()
    model = ScriptedModel(scenario, mutation)
    for key, value in options.items():
        setattr(model, key, value)
    settings = InvestigationSettings(
        _env_file=None,
        ai_service_token=SecretStr("service-secret"),
        agent_max_tool_calls=tool_budget,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(scenario.handle)) as http:
        result = await investigate(
            InvestigationRequest(caseId="501", question="现在进展怎样，下一步谁处理？"),
            "Bearer login-secret.signature",
            "4",
            "trace-test",
            {
                "http": http,
                "settings": settings,
                "model": model,
                "modelName": "unit-test-only",
                "modelTimeout": 0.05,
            },
        )
    return result, scenario, model


@pytest.mark.parametrize(
    ("case_type", "stage", "tool_count"),
    [
        ("REPAIR", "NOT_CREATED", 2),
        ("REPAIR", "WAITING_DELIVERY", 2),
        ("RETURN_REFUND", "REFUND_PENDING", 3),
        ("RETURN_REFUND", "REFUNDED", 3),
    ],
)
async def test_four_business_routes(case_type, stage, tool_count):
    """四种页面演示状态都通过同一主线，理赔无需为了凑流程查询退款。"""
    result, java, model = await run(JavaScenario(case_type, stage))
    assert result["report"]["progressCode"] == stage
    assert len(result["toolCalls"]) == tool_count
    assert java.calls[-1][0].endswith("/validate-basis")
    assert sum(path.endswith("/access-decisions") for path, _ in java.calls) == 2
    assert "login-secret" not in str(model.messages)
    assert "service-secret" not in str(model.messages)
    assert "grantId" not in str(result)
    if case_type == "RETURN_REFUND":
        assert "1899.00元" in result["report"]["confirmedFacts"][-1]["text"]


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("progressCode", "REFUNDED", "REPORT_STAGE_INVALID"),
        ("refundAmountFen", 1899, "REPORT_AMOUNT_INVALID"),
        ("suggestedActionCode", "PAY_AGAIN", "REPORT_ACTION_INVALID"),
        ("evidenceIds", ["E9999"], "REPORT_REFERENCE_INVALID"),
        ("caseType", "REPAIR", "REPORT_CASE_TYPE_INVALID"),
    ],
)
async def test_rejects_false_candidate(field, value, code):
    """JSON正确仍不能放行：阶段、金额、下一动作、案件类型和引用各有业务核对。"""
    with pytest.raises(AppError, match=".") as caught:
        await run(mutation=lambda candidate: candidate.update({field: value}))
    assert caught.value.code == code


@pytest.mark.parametrize(
    "override",
    [{"actorId": "99"}, {"companyId": "5"}, {"caseId": "999"}, {"toolProfile": "CASE_BRIEF_V1"}],
)
async def test_refuses_wrong_grant(override):
    """错员工、错公司、错案件或工具范围的回执不得进入模型。"""
    java = JavaScenario()
    java.grant_override = override
    with pytest.raises(AppError) as caught:
        await run(java)
    assert caught.value.code == "GRANT_SCOPE_MISMATCH"
    assert not any("agent-tools" in path for path, _ in java.calls)


@pytest.mark.parametrize(
    "options", [{"tool_name": "execute_sql"}, {"tool_args": {"caseId": "999"}}]
)
async def test_model_cannot_expand_tool_scope(options):
    """模型工具名和参数都要检查，不能被用户提示扩大为任意数据库或其他案件。"""
    with pytest.raises(AppError) as caught:
        await run(**options)
    assert caught.value.code == "TOOL_REQUEST_INVALID"


async def test_dependency_failure_is_not_no_record():
    """Java不可用必须报错，不能生成NOT_CREATED并继续用模型解释。"""
    java = JavaScenario()
    java.tool_failure = True
    with pytest.raises(AppError) as caught:
        await run(java)
    assert caught.value.code == "BUSINESS_UNAVAILABLE"


async def test_timeout_and_model_loop_are_bounded():
    """单次模型超时和重复工具循环都有限制，重复请求复用证据但不能无限耗费模型。"""
    with pytest.raises(AppError) as caught:
        await run(delay=0.1)
    assert caught.value.code == "MODEL_TIMEOUT"
    java = JavaScenario("REPAIR", "WAITING_DELIVERY")
    with pytest.raises(AppError) as caught:
        await run(java, always_query=True)
    assert caught.value.code == "MODEL_BUDGET_EXCEEDED"
    assert sum("agent-tools" in path for path, _ in java.calls) == 2


@pytest.mark.parametrize(
    ("option", "code"),
    [("changed_basis", "BASIS_CHANGED"), ("deny_after_model", "PERMISSION_DENIED")],
)
async def test_recheck_blocks_stale_or_revoked_result(option, code):
    """报告已生成也不代表可以发布；最后一刻依据变化或权限撤销必须阻断。"""
    java = JavaScenario()
    setattr(java, option, True)
    with pytest.raises(AppError) as caught:
        await run(java)
    assert caught.value.code == code


@pytest.mark.parametrize("position", ["report", "claim"])
async def test_invalid_model_reference_logs_counts_without_arbitrary_text(caplog, position):
    """参数: 日志捕获器和错误引用位置。返回: 无；模型误填的任意正文不能作为编号写入日志。"""
    marker = "SYNTHETIC_CUSTOMER_PRIVATE_TEXT_NOT_AN_ID"

    def put_invalid_reference(candidate):
        """参数: 原本合格的模型草稿。返回: 无；模拟模型把客户正文误填到引用编号。"""
        if position == "report":
            candidate["evidenceIds"].append(marker)
        else:
            candidate["confirmedFacts"][-1]["evidenceIds"].append(marker)

    with caplog.at_level("WARNING"):
        with pytest.raises(AppError) as failed:
            await run(mutation=put_invalid_reference)
    assert failed.value.code == "REPORT_REFERENCE_INVALID"
    assert marker not in caplog.text
    assert all(marker not in str(record.args) for record in caplog.records)
    # 第四天简化主线直接拒绝非法引用；可以不打印计数，但不能泄露模型填入的任意正文。


@pytest.mark.parametrize("internal", [False, True])
async def test_validation_message_matches_case_or_build_entry(monkeypatch, tmp_path, internal):
    """参数: 独立配置和入口类型。返回: 无；案件参数错与构建参数错分别提示，不调用实际业务。"""
    monkeypatch.setenv("QH_ENV_FILE", str(tmp_path / "absent.env"))
    monkeypatch.setenv("QH_AI_SERVICE_TOKEN", "synthetic-service-token")
    from app.investigation_main import create_app

    application = create_app()
    # 不启动lifespan或连接数据库；内部认证通过后只验证请求模型，不应进入构建Service。
    application.state.builds = object()
    application.state.knowledge_build_token = "synthetic-build-token"
    path = "/internal/ai/knowledge-builds" if internal else "/api/ai/case-investigations"
    body = (
        {
            "buildId": "not-a-uuid",
            "documentId": "1",
            "versionId": "2",
            "sourceHash": "a" * 64,
            "indexProfile": "KB_BAILIAN_V1",
        }
        if internal
        else {"caseId": "invalid", "question": "检查进度"}
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as http:
        response = await http.post(
            path, json=body, headers={"X-Service-Token": "synthetic-build-token"}
        )
    assert response.status_code == 422 and response.json()["code"] == "REQUEST_INVALID"
    message = response.json()["message"]
    if internal:
        assert "知识构建编号" in message and "案件编号" not in message
    else:
        assert "案件编号" in message and "知识构建编号" not in message
    assert response.headers["X-Trace-Id"] == response.json()["traceId"]


async def test_cannot_use_real_acceptance_evidence_to_prove_refund():
    """验收引用确实存在，但其字段与允许用途不支持资金成功结论。"""

    def wrong_source(candidate):
        """参数: 候选报告。返回: 无；故意替换退款引用为办理阶段引用。"""
        candidate["confirmedFacts"][-1]["evidenceIds"] = candidate["confirmedFacts"][1][
            "evidenceIds"
        ]

    with pytest.raises(AppError) as caught:
        await run(mutation=wrong_source)
    assert caught.value.code == "REPORT_REFERENCE_INVALID"


async def test_api_registered_and_blank_question_rejected():
    """接口按课件提供200同步路由，空白问题在IAM和模型前直接拒绝。"""
    from app.investigation_main import create_app

    application = create_app()
    application.state.investigation_resources = {
        "settings": SimpleNamespace(run_timeout_seconds=1),
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as http:
        response = await http.post(
            "/api/ai/case-investigations", json={"caseId": "501", "question": " "}
        )
    assert response.status_code == 422
    assert response.json()["code"] == "QUESTION_REQUIRED"
    assert response.headers["X-Trace-Id"] == response.json()["traceId"]


async def test_query_budget_is_checked_before_another_java_read():
    """预算包含固定概况查询；不因模型要求继续而无限读取外部业务。"""
    java = JavaScenario()
    with pytest.raises(AppError) as caught:
        await run(java, tool_budget=1)
    assert caught.value.code == "TOOL_BUDGET_EXCEEDED"
    assert sum("agent-tools" in path for path, _ in java.calls) == 1


async def test_refund_success_needs_actual_channel_fact_references():
    """只引用聚合成功标签仍不够，报告必须同时指向可信渠道流水和成功时间来源。"""

    def omit_channel_sources(candidate):
        """参数: 候选报告。返回: 无；保留金额和状态，故意漏掉最后两项真实资金来源。"""
        candidate["confirmedFacts"][-1]["evidenceIds"] = candidate["confirmedFacts"][-1][
            "evidenceIds"
        ][:-2]

    with pytest.raises(AppError) as caught:
        await run(JavaScenario("RETURN_REFUND", "REFUNDED"), omit_channel_sources)
    assert caught.value.code == "REPORT_REFERENCE_INVALID"


@pytest.mark.parametrize("stage", ["REPAIRING", "WAITING_DELIVERY"])
async def test_false_collection_value_cannot_become_positive_claim(stage):
    """服务方已经收货也不表示客户领回；真实E编号不能把false改成已领取。"""
    scenario = JavaScenario("REPAIR", stage)
    result, _, _ = await run(scenario)
    source = next(
        item for item in result["evidence"] if item["fieldPath"] == "handling.customerCollected"
    )

    def add_positive_claim(candidate):
        """参数: 候选报告。返回: 无；用真实但为false的证据提出错误正面断言。"""
        candidate["confirmedFacts"].append(
            {"claimType": "DEVICE_COLLECTED", "evidenceIds": [source["evidenceId"]]}
        )

    with pytest.raises(AppError) as caught:
        await run(JavaScenario("REPAIR", stage), add_positive_claim)
    assert caught.value.code == "REPORT_CLAIM_INVALID"


async def test_refund_report_cannot_mix_repair_collection_conclusions():
    """退款不以复核后返还药品为目标，即使同名布尔字段为false也不混入理赔领取结论。"""

    def add_irrelevant_claim(candidate):
        """参数: 候选报告。返回: 无；让退款问题误用理赔领域结论。"""
        candidate["confirmedFacts"].append(
            {"claimType": "DEVICE_NOT_COLLECTED", "evidenceIds": ["E1"]}
        )

    with pytest.raises(AppError) as caught:
        await run(mutation=add_irrelevant_claim)
    assert caught.value.code == "REPORT_CLAIM_INVALID"


async def test_free_text_cannot_bypass_verified_report_fields():
    """未经验证的任意摘要不能作为额外字段绕过金额、阶段和引用检查。"""
    with pytest.raises(AppError) as caught:
        await run(mutation=lambda candidate: candidate.update({"summary": "药店银行账户已经到账"}))
    assert caught.value.code == "REPORT_FORMAT_INVALID"


async def test_repair_received_uses_stage_not_customer_collection():
    """已收货但药店未领取时，七步主线接受最小进度报告，并确实把主语说明发给模型。"""
    result, _, model = await run(JavaScenario("REPAIR", "REPAIRING"))
    facts = {item["fieldPath"]: item["value"] for item in result["evidence"]}
    assert facts["handling.repairReceived"] is True
    assert facts["handling.customerCollected"] is False
    assert result["report"]["progressCode"] == "REPAIRING"
    assert result["report"]["suggestedActionCode"] == "REPAIR_AND_TEST"
    assert [item["claimType"] for item in result["report"]["confirmedFacts"]] == [
        "CASE_TYPE",
        "HANDLING_STAGE",
    ]
    prompt = model.messages[0].content
    assert "DEVICE_COLLECTED表示药店已经确认拿回" in prompt
    assert "平台仓库收到待处理的异常药品" in prompt
    assert "不能输出DEVICE_COLLECTED" in prompt
    assert "本报告没有独立的“平台已收货”结论类型" in prompt


async def test_false_collection_can_support_only_negative_claim():
    """需要说明尚未领取时可以引用false，保持正确的否定结论，而不是放宽正面结论。"""
    result, _, _ = await run(JavaScenario("REPAIR", "REPAIRING"))
    source = next(
        item for item in result["evidence"] if item["fieldPath"] == "handling.customerCollected"
    )

    def add_negative_claim(candidate):
        """参数: 模型候选。返回: 无；添加由明确false支持的未领取结论。"""
        candidate["confirmedFacts"].append(
            {"claimType": "DEVICE_NOT_COLLECTED", "evidenceIds": [source["evidenceId"]]}
        )

    checked, _, _ = await run(JavaScenario("REPAIR", "REPAIRING"), add_negative_claim)
    assert checked["report"]["confirmedFacts"][-1]["claimType"] == "DEVICE_NOT_COLLECTED"


@pytest.mark.parametrize("stage", ["REFUND_PENDING", "REFUNDED"])
@pytest.mark.parametrize(
    "field", ["refund.amount_fen", "refund.currency", "refund.confirmed_success"]
)
async def test_refund_conclusion_keeps_required_field_references(stage, field):
    """精简Prompt不能精简资金证据：处理中和成功都必须引用金额、币种及确认标记。"""
    result, _, _ = await run(JavaScenario("RETURN_REFUND", stage))
    omitted = next(item["evidenceId"] for item in result["evidence"] if item["fieldPath"] == field)

    def omit_reference(candidate):
        """参数: 模型候选。返回: 无；故意删除一项资金结论必需的字段引用。"""
        candidate["confirmedFacts"][-1]["evidenceIds"].remove(omitted)

    with pytest.raises(AppError) as caught:
        await run(JavaScenario("RETURN_REFUND", stage), omit_reference)
    assert caught.value.code == "REPORT_REFERENCE_INVALID"


@pytest.mark.parametrize(
    "auxiliary_id", ["a3f9b644-81d2-4442-9236-1a852e004e1a", "candidate-page-1"]
)
async def test_auxiliary_sources_cannot_replace_business_evidence(auxiliary_id):
    """知识UUID和材料候选即使出现在模型总引用中，也不能证明本笔退款的业务结果。"""

    def substitute_auxiliary_source(candidate):
        """参数: 模型候选。返回: 无；把辅助来源误填到必要的退款结论和业务总引用。"""
        candidate["confirmedFacts"][-1]["evidenceIds"] = [auxiliary_id]
        candidate["evidenceIds"].append(auxiliary_id)

    with pytest.raises(AppError) as caught:
        await run(mutation=substitute_auxiliary_source)
    assert caught.value.code == "REPORT_REFERENCE_INVALID"


@pytest.mark.parametrize("stage", ["REFUND_PENDING", "REFUNDED"])
@pytest.mark.parametrize(
    "field_pair",
    [
        ("refund.amount_fen", "handling.refund_amount_fen"),
        ("refund.currency", "handling.currency"),
    ],
)
async def test_matching_handling_amount_does_not_replace_refund_reference(stage, field_pair):
    """办理金额与退款金额同值也不能互换引用；资金结论必须来自本笔退款的指定字段。"""
    result, _, model = await run(JavaScenario("RETURN_REFUND", stage))
    sources = {item["fieldPath"]: item for item in result["evidence"]}
    correct = sources[field_pair[0]]
    substitute = sources[field_pair[1]]
    assert correct["value"] == substitute["value"]
    assert correct["allowedUsages"] == substitute["allowedUsages"]
    assert "handling.refund_amount_fen不能替代refund.amount_fen" in model.messages[0].content

    def replace_with_handling(candidate):
        """参数: 模型候选。返回: 无；用相同金额的办理来源替换一项退款来源。"""
        ids = candidate["confirmedFacts"][-1]["evidenceIds"]
        position = ids.index(correct["evidenceId"])
        ids[position] = substitute["evidenceId"]

    with pytest.raises(AppError) as caught:
        await run(JavaScenario("RETURN_REFUND", stage), replace_with_handling)
    assert caught.value.code == "REPORT_REFERENCE_INVALID"


@pytest.mark.parametrize(
    "case_type,stage,expected",
    [
        (
            "REPAIR",
            "REPAIRING",
            {
                "CASE_TYPE",
                "HANDLING_STAGE",
                "REPAIR_TEST_PASSED",
                "DEVICE_COLLECTED",
                "DEVICE_NOT_COLLECTED",
            },
        ),
        (
            "RETURN_REFUND",
            "REFUND_PENDING",
            {
                "CASE_TYPE",
                "HANDLING_STAGE",
                "RETURN_ACCEPTED",
                "REFUND_PENDING",
                "REFUND_SUCCEEDED",
                "NO_REFUND",
            },
        ),
    ],
)
async def test_graph_sends_only_current_case_claim_enum(case_type, stage, expected):
    """真实四节点把Java已核验类型传入Prompt，模型收到的枚举只含本轮业务方向。"""
    from app.schemas.case_investigation import CandidateReport

    _, _, model = await run(JavaScenario(case_type, stage))
    prompt = model.messages[0].content
    schema = json.loads(prompt.split("候选报告必须符合以下JSON结构：\n", 1)[1])
    claims = schema["$defs"]["ReportClaim"]["properties"]["claimType"]["enum"]
    assert set(claims) == expected
    assert f"本轮唯一案件类型是{case_type}" in prompt
    # 提示词收窄不能污染全局类定义；服务端仍检查所有约定类型，并拒绝跨方向结论。
    original = CandidateReport.model_json_schema()["$defs"]["ReportClaim"]["properties"]
    assert len(original["claimType"]["enum"]) == 9


def test_case_prompt_retains_compatibility_and_rejects_unknown_type():
    """兼容未传类型的独立调用；明确传入错误类型时不猜成理赔，也不取消枚举约束。"""
    from app.prompts.case_investigation import system_prompt

    prompt = system_prompt()
    schema = json.loads(prompt.split("候选报告必须符合以下JSON结构：\n", 1)[1])
    assert len(schema["$defs"]["ReportClaim"]["properties"]["claimType"]["enum"]) == 9
    with pytest.raises(ValueError, match="案件类型|理赔或退货退款"):
        system_prompt(case_type="UNKNOWN")
