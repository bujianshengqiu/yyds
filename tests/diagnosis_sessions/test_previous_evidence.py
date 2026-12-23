"""多轮候选原文续读：重验本轮范围再回PG，旧证据编号不能进入新一轮模型引用空间。"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import AIMessage
from pydantic import SecretStr

from app.errors import AppError
from app.graphs import diagnosis_assist as graph
from app.schemas.diagnosis_assist import FollowupSelection
from tests.diagnosis_assist.test_diagnosis_flow import CAUSE, Scenario, evidence, suggestion


def saved_context():
    """参数: 无。返回: 上轮候选、关注规则和未引用片段，便于检查只补读必要来源。"""
    facts = []
    for name in ("candidate", "rule", "unrelated"):
        facts.append(
            {
                "evidenceId": "old-" + name,
                "value": "过往缓存正文不可直接复用：" + name,
                "reference": {
                    "documentId": "8",
                    "versionId": "19",
                    "buildId": "build-current",
                    "chunkId": "chunk-" + name,
                },
            }
        )
    previous = {
        "report": {
            "hypotheses": [{"evidenceIds": ["old-candidate"], "ruleEvidenceId": "old-rule"}]
        },
        "knowledge": {"evidence": facts},
    }
    state = {
        "knowledgeScope": {"basisHash": "a" * 64, "knowledgeScopeHash": "b" * 64},
        "knowledgeRun": {"run_id": "new-run"},
        "knowledgeReceipts": [],
    }
    runtime = {"store": object(), "knowledge": object()}
    catalog = {
        "build-current": [
            {"chunk_id": "chunk-" + name} for name in ("candidate", "rule", "unrelated")
        ]
    }
    return [{"result": previous}], state, runtime, catalog


@pytest.mark.parametrize("missing", ["build", "chunk"])
async def test_previous_source_outside_current_scope_stops_before_original_read(
    monkeypatch, missing
):
    """参数: 缺构建或缺片段。返回: 无；曾看过不等于现在仍可看，目录不匹配立即终止。"""
    history, state, runtime, catalog = saved_context()
    catalog = {} if missing == "build" else {"build-current": [{"chunk_id": "different"}]}
    read = AsyncMock(return_value=catalog)
    verify = AsyncMock()
    originals = AsyncMock()
    monkeypatch.setattr(graph, "read_catalog", read)
    monkeypatch.setattr(graph, "recheck_candidates", verify)
    monkeypatch.setattr(graph, "load_matching_sections", originals)
    with pytest.raises(AppError) as caught:
        await graph.reload_previous_evidence(history, state, runtime)
    assert caught.value.code == "KNOWLEDGE_SCOPE_CHANGED"
    verify.assert_not_awaited()
    originals.assert_not_awaited()
    assert state["knowledgeReceipts"] == []


async def test_current_permission_then_pg_reload_only_candidate_and_rule(monkeypatch):
    """参数: 替换器。返回: 无；目录→Java→PG顺序固定，只补候选/规则，不复制整份历史正文。"""
    history, state, runtime, catalog = saved_context()
    # 更早一轮中的其他来源与本次未决候选无关，也不能成为本轮隐式读取理由。
    history.insert(0, {"result": {"report": {"hypotheses": [{"evidenceIds": ["much-older"]}]}}})
    events = []
    fresh_facts = [{"evidenceId": "new-current-run-evidence", "value": "PG重新核验的本轮原文"}]

    async def read(store, permission):
        """参数: 连接和当前许可。返回: 仅当前许可对应的目录替身。"""
        assert store is runtime["store"] and permission is state["knowledgeScope"]
        events.append("catalog")
        return catalog

    async def verify(client, run, permission, candidates):
        """参数: 当前Java许可及候选。返回: 当前核验时间；只接受候选和规则两片段。"""
        assert client is runtime["knowledge"] and run is state["knowledgeRun"]
        assert [row["chunk_id"] for row in candidates] == ["chunk-candidate", "chunk-rule"]
        events.append("java")
        return {"validatedAt": "2026-12-02T00:00:00Z"}

    async def originals(store, run, permission, current_catalog, candidates):
        """参数: 已经Java核准的候选。返回: PG本轮新证据，不从history中直接拿正文。"""
        assert events == ["catalog", "java"] and current_catalog is catalog
        assert len(candidates) == 2
        events.append("postgres-original")
        return "CONTEXT_INSUFFICIENT", fresh_facts

    monkeypatch.setattr(graph, "read_catalog", read)
    monkeypatch.setattr(graph, "recheck_candidates", verify)
    monkeypatch.setattr(graph, "load_matching_sections", originals)
    await graph.reload_previous_evidence(history, state, runtime)
    receipt = state["knowledgeReceipts"][0]
    assert events == ["catalog", "java", "postgres-original"]
    assert receipt["facts"] is fresh_facts
    assert receipt["basisHash"] == "a" * 64 and receipt["knowledgeScopeHash"] == "b" * 64
    assert receipt["contextLimited"] is True
    assert receipt["matchedChunks"] == [
        {"buildId": "build-current", "chunkId": "chunk-candidate"},
        {"buildId": "build-current", "chunkId": "chunk-rule"},
    ]
    assert "过往缓存正文" not in json.dumps(receipt, ensure_ascii=False)


async def test_java_revocation_prevents_postgres_original_read(monkeypatch):
    """参数: 替换器。返回: 无；即便PG目录还在，Java当前拒绝后也不能读取正文入模。"""
    history, state, runtime, catalog = saved_context()
    monkeypatch.setattr(graph, "read_catalog", AsyncMock(return_value=catalog))
    monkeypatch.setattr(
        graph,
        "recheck_candidates",
        AsyncMock(side_effect=AppError("KNOWLEDGE_SCOPE_CHANGED", "资料已撤回", 409)),
    )
    originals = AsyncMock()
    monkeypatch.setattr(graph, "load_matching_sections", originals)
    with pytest.raises(AppError) as caught:
        await graph.reload_previous_evidence(history, state, runtime)
    assert caught.value.code == "KNOWLEDGE_SCOPE_CHANGED"
    originals.assert_not_awaited()
    assert state["knowledgeReceipts"] == []


async def test_no_prior_hypotheses_does_not_load_the_whole_catalog(monkeypatch):
    """参数: 替换器。返回: 无；上轮无未决候选时不额外读取整份旧资料。"""
    read = AsyncMock()
    monkeypatch.setattr(graph, "read_catalog", read)
    await graph.reload_previous_evidence([{"result": {"report": {"hypotheses": []}}}], {}, {})
    read.assert_not_awaited()


async def test_model_history_has_text_and_attention_but_no_old_evidence_ids(monkeypatch):
    """参数: 替换器。返回: 无；执行真实四节点，历史只传方向文字，本轮sources提供新引用编号。"""
    question = "当时的不吸水现象是每次使用都出现，还是只在某次使用时出现？"
    scenario = Scenario()
    previous = {
        "turnNo": 1,
        "feedback": None,
        "result": {
            "report": {
                "hypotheses": [
                    {
                        **suggestion(CAUSE, "old-candidate-id"),
                        "attention": "KEEP",
                        "ruleEvidenceId": "old-rule-id",
                        "ruleQuote": "旧规则",
                    }
                ],
                "nextQuestion": suggestion("当时药品是否出现过提示文字？", "old-question-id"),
            }
        },
    }
    # helper本身在上面真实执行；图级测试仅替换它的外部数据准备，专门检查入模协议。
    reload = AsyncMock()
    monkeypatch.setattr(graph, "reload_previous_evidence", reload)
    search = AsyncMock(
        return_value={
            "observedAt": "2026-12-02T00:00:00Z",
            "facts": [evidence(CAUSE + "\n" + question)],
        }
    )
    monkeypatch.setattr(graph, "search_for_investigation", search)

    async def select_sentence(messages):
        """参数: 当前原句表。返回: 在候选和问句白名单内按编号选择，不沿用历史引用。"""
        scenario.model_messages = messages
        payload = json.loads(messages[1].content)
        candidate = next(row for row in payload["sentences"] if row["text"] == CAUSE)
        next_question = next(row for row in payload["sentences"] if row["text"] == question)
        assert candidate["sentenceId"] in payload["candidateIds"]
        assert next_question["sentenceId"] in payload["questionIds"]
        return AIMessage(
            content=json.dumps(
                {
                    "hypotheses": [
                        {
                            "sentenceId": candidate["sentenceId"],
                            "attention": "KEEP",
                            "reason": "尚无正式检测，继续保留",
                            "feedbackTurnNos": [],
                        }
                    ],
                    "missingInformation": ["发生频率"],
                    "nextQuestionId": next_question["sentenceId"],
                    "insufficientReason": "",
                }
            )
        )

    monkeypatch.setattr(scenario, "ainvoke", select_sentence)
    settings = SimpleNamespace(
        business_base_url="http://business", ai_service_token=SecretStr("synthetic-service-token")
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(scenario.java)) as http:
        await graph.execute_diagnosis(
            "",
            {
                "settings": settings,
                "http": http,
                "knowledge": scenario,
                "model": scenario,
                "modelTimeout": 2,
                "runId": str(uuid4()),
                "caseId": "66",
                "traceId": "trace",
                "grant": {"grantId": str(uuid4()), "toolProfile": "CORE_DIAGNOSIS_V1"},
                "identity": {"tenantId": "1", "companyId": "4", "actorId": "8"},
                "diagnosisSession": True,
                "turnNo": 2,
                "sessionHistory": [previous],
                "currentFeedback": {"answerStatus": "ANSWERED", "answer": "有提示文字"},
            },
        )
    reload.assert_awaited_once()
    query = search.await_args.args[0]["query"]
    assert "当时药品是否出现过提示文字？" in query
    assert "ANSWERED 有提示文字" in query
    payload = json.loads(scenario.model_messages[1].content)
    assert payload["history"][0]["hypotheses"] == [{"text": CAUSE, "attention": "KEEP"}]
    assert payload["history"][0]["question"] == "当时药品是否出现过提示文字？"
    for old_id in ("old-candidate-id", "old-rule-id", "old-question-id"):
        assert old_id not in scenario.model_messages[1].content
    assert payload["sources"][0]["evidenceId"] == "K1"


def sentence_fixture():
    """参数: 无。返回: 服务端已核原句表及模型选择；包含限制词以验证逐字回填。"""
    sentences = [
        {"sentenceId": "S1", "text": CAUSE, "evidenceId": "current-K1"},
        {
            "sentenceId": "S2",
            "text": "出现提示可优先关注，但不能认定部件损坏。",
            "evidenceId": "current-K2",
        },
        {"sentenceId": "S3", "text": "当时药品是否出现过提示文字？", "evidenceId": "current-K3"},
        {"sentenceId": "S4", "text": "当时发生频率是怎样的？", "evidenceId": "current-K4"},
    ]
    selected = FollowupSelection.model_validate(
        {
            "hypotheses": [
                {
                    "sentenceId": "S1",
                    "attention": "PRIORITY",
                    "reason": "本轮已取得提示反馈",
                    "feedbackTurnNos": [2],
                    "ruleSentenceId": "S2",
                }
            ],
            "missingInformation": ["发生频率"],
            "nextQuestionId": "S4",
            "insufficientReason": "",
        }
    )
    return sentences, selected


def test_selected_sentences_are_filled_exactly_without_model_rewriting():
    """参数: 无。返回: 无；候选、规则、问句均使用服务端精确正文，保留“但不能”等限制词。"""
    sentences, selection = sentence_fixture()
    result = graph.resolve_sentence_choices(selection, sentences, ["S4"], ["S1"])
    candidate = result.hypotheses[0]
    assert candidate.text == candidate.quote == sentences[0]["text"]
    assert candidate.evidenceIds == ["current-K1"]
    assert candidate.ruleQuote == "出现提示可优先关注，但不能认定部件损坏。"
    assert candidate.ruleEvidenceId == "current-K2" and candidate.feedbackTurnNos == [2]
    assert candidate.attention == "PRIORITY" and candidate.reason == "本轮已取得提示反馈"
    assert result.nextQuestion.text == result.nextQuestion.quote == sentences[3]["text"]
    assert result.nextQuestion.evidenceIds == ["current-K4"]


@pytest.mark.parametrize(
    "field,foreign",
    [("sentenceId", "other-run-S1"), ("sentenceId", "S2"), ("ruleSentenceId", "old-K99")],
)
def test_foreign_or_wrong_category_sentence_id_is_rejected(field, foreign):
    """参数: 外来编号或把规则冒充候选。返回: 无；只认可本轮候选白名单和本轮存在的规则。"""
    sentences, selection = sentence_fixture()
    setattr(selection.hypotheses[0], field, foreign)
    with pytest.raises(AppError) as caught:
        graph.resolve_sentence_choices(selection, sentences, ["S4"], ["S1"])
    assert caught.value.code == "DIAGNOSIS_CITATION_INVALID"


@pytest.mark.parametrize("question_id", ["S3", "other-run-S4", "S1"])
def test_asked_foreign_or_nonquestion_id_is_rejected(question_id):
    """参数: 已问过、外来或非问句编号。返回: 无；原句存在也不能绕过本轮未问问题清单。"""
    sentences, selection = sentence_fixture()
    selection.nextQuestionId = question_id
    with pytest.raises(AppError) as caught:
        graph.resolve_sentence_choices(selection, sentences, ["S4"], ["S1"])
    assert caught.value.code == "DIAGNOSIS_QUESTION_REPEATED"


@pytest.mark.parametrize("has_new_question", [True, False])
async def test_bounded_second_search_uses_missing_information_then_stops(
    monkeypatch, has_new_question
):
    """参数: 第二次是否找到新问句。返回: 无；至多补查一次，成功后仅调一次模型，否则转人工。"""
    old_question = "当时药品是否出现过提示文字？"
    new_question = "当时的不吸水现象是每次使用都出现，还是只在某次使用时出现？"
    example = "客户可能这样回答。"
    scenario = Scenario()
    history = [
        {
            "turnNo": 1,
            "feedback": None,
            "result": {
                "report": {
                    "hypotheses": [],
                    "nextQuestion": suggestion(old_question),
                    "missingInformation": ["发生频率"],
                }
            },
        }
    ]
    queries, scopes, executions = [], [], []

    async def search(arguments, state, runtime):
        """参数: 真图产生的查询及同一本轮状态。返回: 首次只有已问句，补查按情境提供新问句。"""
        queries.append(arguments["query"])
        scopes.append(state["knowledgeScope"])
        executions.append(state["knowledgeRun"])
        assert len(queries) <= 2, "不得无界重试检索"
        text = old_question
        if len(queries) == 2 and has_new_question:
            text = "\n".join((CAUSE, example, old_question, new_question))
        return {"observedAt": "2026-12-02T00:00:00Z", "facts": [evidence(text)]}

    async def select_sentence(messages):
        """参数: 补查后原句清单。返回: 选择有原因关联的候选和新问；示例回答不属于候选。"""
        scenario.events.append("model")
        payload = json.loads(messages[1].content)
        sentences = {item["sentenceId"]: item["text"] for item in payload["sentences"]}
        assert [sentences[key] for key in payload["candidateIds"]] == [CAUSE]
        assert example in sentences.values(), "示例仍可用于解释，但不能误归到故障候选"
        assert [sentences[key] for key in payload["questionIds"]] == [new_question]
        return AIMessage(
            content=json.dumps(
                {
                    "hypotheses": [
                        {
                            "sentenceId": payload["candidateIds"][0],
                            "attention": "KEEP",
                            "reason": "原因仍待确认",
                            "feedbackTurnNos": [],
                        }
                    ],
                    "missingInformation": ["发生频率"],
                    "nextQuestionId": payload["questionIds"][0],
                    "insufficientReason": "",
                }
            )
        )

    monkeypatch.setattr(graph, "search_for_investigation", search)
    monkeypatch.setattr(scenario, "ainvoke", select_sentence)
    settings = SimpleNamespace(
        business_base_url="http://business", ai_service_token=SecretStr("synthetic-service-token")
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(scenario.java)) as http:
        result = await graph.execute_diagnosis(
            "",
            {
                "settings": settings,
                "http": http,
                "knowledge": scenario,
                "model": scenario,
                "modelTimeout": 2,
                "runId": str(uuid4()),
                "caseId": "66",
                "traceId": "trace",
                "grant": {"grantId": str(uuid4()), "toolProfile": "CORE_DIAGNOSIS_V1"},
                "identity": {"tenantId": "1", "companyId": "4", "actorId": "8"},
                "diagnosisSession": True,
                "turnNo": 2,
                "sessionHistory": history,
                "currentFeedback": {"answerStatus": "UNKNOWN", "answer": "客户暂时不清楚"},
            },
        )
    assert len(queries) == 2
    assert old_question in queries[0] and "UNKNOWN 客户暂时不清楚" in queries[0]
    assert queries[1] == "后续尚缺的现象信息：发生频率 安全补问"
    assert scopes[0] is scopes[1] and executions[0] is executions[1]
    assert scenario.events.count("scope") == 1
    if has_new_question:
        assert result["modelCalls"] == scenario.events.count("model") == 1
        assert result["candidate"].nextQuestion.text == new_question
        assert result["manualReason"] is None
    else:
        assert result["status"] == "NEEDS_MANUAL" and result["manualReason"]
        assert result["modelCalls"] == 0 and "model" not in scenario.events
