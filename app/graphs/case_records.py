"""逐记录调查节点：固定完整目录，按需展示正文，再逐笔核对并生成报告。"""

import json
from copy import deepcopy

from langchain.messages import AIMessage
from pydantic import ValidationError

from app.agents.case_report import CASE_TOOLS
from app.agents.record_report import InvestigationDraft, investigation_messages, investigation_tools
from app.errors import AppError
from app.graphs.case_brief import (
    DELIVERY_TERMS,
    check_before_model,
    check_citations,
    read_or_request_decision,
    read_requested_tools,
)

MAX_RECORDS = 64
MAX_RECORD_READS = 8
REFUND_ACTION = "CONTACT_FINANCE_FOR_REFUND_RECONCILIATION"
REQUIRED_FIELDS = {
    "refund.status",
    "refund.refundNo",
    "refund.lookupResult",
    "returnReceipt.inspectionStatus",
}


def fact_key(fact):
    """参数: 原始事实。返回: 区分记录、版本和字段的唯一三元组。"""
    return fact["sourceKey"], fact["sourceVersion"], fact["fieldPath"]


def validate_snapshot_receipt(receipt, frozen_facts, code):
    """参数: 已通过基础校验的回执、首次完整事实、工具码。返回: 无；同依据必须同事实。"""
    # 1. 同一目录记录只能有一个版本，64条记录和1000个字段的上限均拒绝整案，不截断。
    facts = receipt["facts"]
    versions = {}
    for fact in facts:
        key, version = fact["sourceKey"], fact["sourceVersion"]
        if key in versions and versions[key] != version:
            raise AppError("CATALOG_INVALID", "同一记录出现多个版本，不能混合调查", 502)
        versions[key] = version
    if len(versions) > MAX_RECORDS:
        raise AppError("CASE_SCOPE_LIMIT", "本次目录超过64条记录，请缩小业务范围后人工核查", 422)
    if not frozen_facts:
        return
    # 2. 列表顺序不是事实；允许用途也按集合比较。原值、来源或字段集合变化必须停止。
    original = {fact_key(fact): fact for fact in frozen_facts}
    actual = {fact_key(fact): fact for fact in facts}
    if code == "delivery-chain":
        delivery_prefixes = {
            "originalDelivery",
            "delivery",
            "exchange",
            "repairReturn",
            "device",
            "purchaseUnit",
        }
        expected = {key for key in original if key[2].split(".", 1)[0] in delivery_prefixes}
        if actual.keys() != expected:
            raise AppError("TOOL_RESPONSE_INVALID", "交付回执未完整返回目录内的交付字段", 502)
    if code != "delivery-chain" and actual.keys() != original.keys():
        raise AppError("TOOL_RESPONSE_INVALID", "相同依据的背景与阻塞工具没有返回相同完整事实", 502)
    for key, fact in actual.items():
        prior = original.get(key)
        if (
            prior is None
            or prior["value"] != fact["value"]
            or set(prior["allowedUsages"]) != set(fact["allowedUsages"])
        ):
            raise AppError("TOOL_RESPONSE_INVALID", "相同依据返回目录外字段或不同事实", 502)


async def read_brief_tools(state, runtime):
    """参数: 模型已选择的工具和可信任务资源。返回: 外部回执、本地查阅记录和逐项反馈。"""
    # 1. Java 工具仍走原调用账本。只读本地记录时不伪造一次 Java 外发，也不再次自动查背景。
    selected = state.get("next_calls", [])
    external = [call for call in selected if call["name"] in CASE_TOOLS]
    update = {}
    frozen = state.get("frozen_facts", [])
    if external or not state.get("receipts"):
        update = await read_requested_tools(
            {**state, "next_calls": external}, runtime, snapshot_facts=frozen
        )
    current = {**state, **update}
    if not frozen:
        frozen = sorted(deepcopy(current["receipts"]["case-context"]["facts"]), key=fact_key)

    # 2. sourceKey 只能命中原目录。先核对本轮全部参数和预算，再读取，避免半轮查到后才越界。
    local = [call for call in selected if call["name"] == "read_record"]
    catalog_keys = {fact["sourceKey"] for fact in frozen}
    if local and "case-blockers" not in current["receipts"]:
        raise AppError("REPORT_TOOL_REQUIRED", "先核对必答事项，再选择逐条记录", 422)
    if state.get("record_reads", 0) + len(local) > MAX_RECORD_READS:
        raise AppError("RECORD_BUDGET_EXCEEDED", "本次最多查阅8次记录，不能无限重复补查", 409)
    for call in local:
        if call["args"]["sourceKey"] not in catalog_keys:
            raise AppError("RECORD_NOT_ALLOWED", "记录不在本任务的完整授权目录内", 403)
    if local:
        await check_before_model(current, runtime)

    # 3. 查阅清单与轨迹进入原加密检查点；恢复时从上一节点状态重做，不会重复追加同一轮。
    read_records = set(state.get("read_records", []))
    trace = list(state.get("record_trace", []))
    for call in local:
        key = call["args"]["sourceKey"]
        read_records.add(key)
        trace.append({"round": state["round_no"], "toolCallId": call["id"], "sourceKey": key})
    return {
        **update,
        "frozen_facts": frozen,
        "previous_calls": selected,
        "read_records": sorted(read_records),
        "record_reads": state.get("record_reads", 0) + len(local),
        "record_trace": trace,
    }


async def prepare_record_evidence(state, runtime):
    """参数: 固定完整事实、本轮查阅清单和证据库。返回: 稳定目录、已读正文与完整必答来源。"""
    # 1. 短号按完整目录排序，先读退款B还是退款A不会改变证据编号。目录不携带单据正文。
    catalog, labels = {}, {}
    for index, fact in enumerate(state["frozen_facts"], 1):
        key = fact_key(fact)
        labels[key] = f"E{index}"
        record = catalog.setdefault(
            key[0], {"sourceKey": key[0], "sourceVersion": key[1], "fields": []}
        )
        record["fields"].append(key[2])
    # 2. 只有case背景和read_record真正选择的记录才向模型展开。正文及UUID来自实际入库证据。
    stored = await runtime.context["store"].evidence(runtime.context["run"]["run_id"])
    indexed = {}
    for fact in stored:
        key = fact_key(fact)
        if fact["basisHash"] != state["basis"] or key not in labels:
            raise AppError("BASIS_CHANGED", "证据库包含本次完整目录之外的事实", 409)
        indexed[key] = fact
    evidence = {}
    for fact in state["frozen_facts"]:
        key = fact_key(fact)
        if key[0] not in state["read_records"] and not key[2].startswith("case."):
            continue
        record = indexed.get(key)
        if (
            record is None
            or record["value"] != fact["value"]
            or set(record["allowedUsages"]) != set(fact["allowedUsages"])
        ):
            raise AppError("REPORT_EVIDENCE_INVALID", "已查阅的完整字段尚未正确存证", 422)
        if not {"CASE_SUMMARY", "BLOCKER_REASON", "NEXT_ACTION"}.intersection(
            record["allowedUsages"]
        ):
            raise AppError("REPORT_EVIDENCE_USAGE_DENIED", "记录包含未获准用于调查的字段", 403)
        evidence[labels[key]] = record

    # 3. 同一必答编码取所有来源的并集，不能让后出现的一笔覆盖前一笔。
    required = {}
    blockers = state["receipts"].get("case-blockers")
    actions = sorted(set(blockers["allowedSuggestedActions"])) if blockers else []
    needed_records = {
        fact["sourceKey"] for fact in state["frozen_facts"] if fact["fieldPath"] in REQUIRED_FIELDS
    }
    for rule in blockers["requiredObservations"] if blockers else []:
        refs = required.setdefault(rule["code"], set())
        for ref in rule["evidenceSources"]:
            key = fact_key(ref)
            if key not in labels:
                raise AppError("REPORT_EVIDENCE_INVALID", "必答来源不在完整记录目录中", 422)
            refs.add(labels[key])
            needed_records.add(key[0])
    rules = [{"code": code, "evidenceIds": sorted(refs)} for code, refs in sorted(required.items())]

    # 4. 逐个工具反馈明确真实外发或本地读取。反馈只引用已展开字段，不能泄露目录中未读正文。
    results = {}
    for call in state.get("previous_calls", []):
        local = call["name"] == "read_record"
        keys = {call["args"]["sourceKey"]} if local else set()
        refs = (
            [label for label, fact in evidence.items() if fact["sourceKey"] in keys]
            if local
            else []
        )
        results[call["id"]] = {
            "complete": True,
            "basisHash": state["basis"],
            "evidenceIds": refs,
            "readKind": "AUTHORIZED_SNAPSHOT" if local else "JAVA_TOOL",
        }
    return {
        "catalog": catalog,
        "evidence": evidence,
        "required": rules,
        "actions": actions,
        "required_records": sorted(needed_records),
        "tool_results": results,
    }


def validate_record_decision(answer):
    """参数: 模型原始回复。返回: 格式明确且同轮不重复的只读工具调用，或唯一结构化交卷。"""
    if not isinstance(answer, AIMessage) or answer.invalid_tool_calls or not answer.tool_calls:
        raise AppError("REPORT_SCHEMA_INVALID", "模型必须返回受控工具调用或结构化草稿", 422)
    calls, ids, operations = answer.tool_calls, set(), set()
    if len(calls) > MAX_RECORD_READS + len(CASE_TOOLS):
        raise AppError("TOOL_CALL_INVALID", "同轮工具数量超过受控上限", 422)
    for call in calls:
        name, args, call_id = call["name"], call["args"], call.get("id")
        if not isinstance(call_id, str) or not 1 <= len(call_id) <= 256 or call_id in ids:
            raise AppError("TOOL_CALL_INVALID", "每项调用需要唯一关联编号", 422)
        ids.add(call_id)
        if name == "InvestigationDraft":
            if len(calls) != 1:
                raise AppError("TOOL_CALL_INVALID", "提交报告不能与补查处于同一轮", 422)
            try:
                InvestigationDraft.model_validate(args)
            except ValidationError as error:
                raise AppError("REPORT_SCHEMA_INVALID", "结构化调查草稿字段不合格", 422) from error
        elif name == "read_record":
            if (
                set(args) != {"sourceKey"}
                or not isinstance(args["sourceKey"], str)
                or not 1 <= len(args["sourceKey"]) <= 256
            ):
                raise AppError("TOOL_ARGUMENTS_INVALID", "逐记录读取只接受目录中的sourceKey", 400)
        elif name in CASE_TOOLS:
            if args != {}:
                raise AppError("TOOL_ARGUMENTS_INVALID", "Java工具不接受模型改变案件范围", 400)
        else:
            raise AppError("TOOL_NOT_ALLOWED", "本次调查没有开放这个工具", 403)
        operation = (name, args.get("sourceKey") if name == "read_record" else None)
        if operation in operations:
            raise AppError("TOOL_CALL_INVALID", "同一轮不能重复查询同一工具或同一记录", 422)
        operations.add(operation)
    return calls


async def ask_record_agent(state, runtime):
    """参数: 当前完整目录与已读证据。返回: 下一轮工具清单，或待程序核对的结构化草稿。"""
    run = runtime.context["run"]
    number = state.get("round_no", 0) + 1
    limit = run.get("max_model_calls", 6)
    if number > limit:
        raise AppError("MODEL_BUDGET_EXCEEDED", "本次调查已达到模型轮次上限", 409)
    # 1. 继续使用同一模型账本、费用与恢复保护；知识模式保留自己的协议和operation_family。
    calls = await read_or_request_decision(
        run,
        runtime.context["store"],
        runtime.context["model"],
        investigation_messages(run["question"], state),
        state["basis"],
        number,
        tools=investigation_tools(),
        validate=validate_record_decision,
        operation_family="record-investigation",
    )
    # 2. 补查必须为最后交卷保留一轮。不同记录可在同一轮分别查阅，避免机械增加模型费用。
    if calls[0]["name"] != "InvestigationDraft":
        if number >= limit:
            raise AppError("MODEL_BUDGET_EXCEEDED", "剩余额度不足以在补查后完成报告", 409)
        return {"next_calls": calls, "round_no": number}
    if "case-blockers" not in state["receipts"]:
        raise AppError("REPORT_TOOL_REQUIRED", "提交报告前必须成功核对全部必答事项", 422)
    if (
        any(term in run["question"].lower() for term in DELIVERY_TERMS)
        and "delivery-chain" not in state["receipts"]
    ):
        raise AppError("REPORT_TOOL_REQUIRED", "药品与交付问题必须成功核对交付链", 422)
    return {"next_calls": [], "round_no": number, "candidate": calls[0]["args"]}


def evidence_text(evidence, labels):
    """参数: 已核验的证据及选择短号。返回: 按真实字段显示的记录值，不把业务原文当作程序断言。"""
    values = []
    for label in labels:
        fact = evidence[label]
        value = json.dumps(fact["value"], ensure_ascii=False, separators=(",", ":"))
        values.append(
            f"{fact['sourceKey']}（版本{fact['sourceVersion']}）的 "
            f"{fact['fieldPath']} 原始值：{value}"
        )
    return "；".join(values) + "。请按引用核对原记录。"


def verify_record_report(state):
    """参数: 结构化草稿和实际查阅状态。返回: 完整核验后、兼容现有页面的报告。"""
    if "case-blockers" not in state["receipts"]:
        raise AppError("REPORT_TOOL_REQUIRED", "没有取得完整必答事项，不能发布报告", 422)
    draft = InvestigationDraft.model_validate(state["candidate"]).model_dump()
    evidence = state["evidence"]
    # 1. 目录中每笔退款、验收和必答来源都要实际查阅；资料存在不代表已经取得正文。
    if not set(state["required_records"]).issubset(state["read_records"]):
        raise AppError("REPORT_EVIDENCE_MISSING", "仍有必答、验收或退款记录未实际读取", 422)
    required = {row["code"]: set(row["evidenceIds"]) for row in state["required"]}
    seen, observations = set(), []
    for row in draft["observations"]:
        code, refs = row["code"], row["evidenceIds"]
        if not set(refs).issubset(evidence):
            raise AppError("REPORT_EVIDENCE_INVALID", "必答事项引用了未查阅的字段", 422)
        if (
            code in seen
            or code not in required
            or len(refs) != len(set(refs))
            or set(refs) != required[code]
        ):
            raise AppError("REPORT_REQUIRED_OBSERVATION_MISSING", "必答编码或全部来源不匹配", 422)
        observations.append({**row, "explanation": evidence_text(evidence, refs)})
        seen.add(code)
    if seen != set(required):
        raise AppError("REPORT_REQUIRED_OBSERVATION_MISSING", "报告遗漏必答事项", 422)

    # 2. 每笔退款独立配对，正文和行动由真实状态生成，不让自由段落推翻结构化结果。
    refunds, refund_actions = verify_refund_choices(draft["refunds"], evidence, state["actions"])
    observations.extend(refunds)
    for label, fact in evidence.items():
        if fact["fieldPath"] == "returnReceipt.inspectionStatus":
            status = json.dumps(fact["value"], ensure_ascii=False)
            observations.append(
                {
                    "code": "RETURN_INSPECTION",
                    "explanation": (
                        f"{fact['sourceKey']}的退货验收记录为 {status}；"
                        "实物验收不能证明退款到账。"
                    ),
                    "evidenceIds": [label],
                }
            )
    # 3. 补选事实和动作也只能引用已读且获准的证据；模型无权追加自由解释。
    selected = draft["selectedEvidenceIds"]
    if len(selected) != len(set(selected)) or not set(selected).issubset(evidence):
        raise AppError("REPORT_EVIDENCE_INVALID", "补选字段必须是本次已查阅的唯一证据", 422)
    if selected:
        observations.append(
            {
                "code": "CASE_FACT",
                "explanation": evidence_text(evidence, selected),
                "evidenceIds": selected,
            }
        )
    actions = list(refund_actions)
    for row in draft["nextActions"]:
        if len(row["evidenceIds"]) != len(set(row["evidenceIds"])):
            raise AppError("REPORT_EVIDENCE_INVALID", "建议不能重复引用同一证据", 422)
        action = {**row, "reason": "请对应岗位核对引用资料后，按当前允许的业务动作继续人工办理。"}
        if row["actionCode"] == REFUND_ACTION:
            if row["ownerRole"] != "FINANCE_OPERATOR":
                raise AppError(
                    "REPORT_REFUND_RECONCILIATION_REQUIRED", "原流水核对必须交财务岗位", 422
                )
            action["reason"] = "请财务核对引用的原流水；本报告不执行或重复发起退款。"
        if not any(
            old["actionCode"] == action["actionCode"]
            and old["evidenceIds"] == action["evidenceIds"]
            for old in actions
        ):
            actions.append(action)
    if not observations:
        # 没有退款或阻塞的通用案件也要提供实际查过的依据，不生成无引用的空报告。
        refs = list(evidence)
        if not refs:
            raise AppError(
                "REPORT_EVIDENCE_MISSING", "没有实际查阅的可引用字段，不能发布空报告", 422
            )
        observations.append(
            {"code": "CASE_FACT", "explanation": evidence_text(evidence, refs), "evidenceIds": refs}
        )
    report = {
        "summary": (
            f"已核查{len(state['read_records'])}条记录，逐笔核对{len(refunds)}项退款结果。"
            "报告仅说明记录状态，需由对应岗位复核办理。"
        ),
        "observations": observations,
        "nextActions": actions,
        "requiresHuman": True,
    }
    if not refunds:
        report["summary"] += "本次未取得明确的退款状态或查询结果，不能据此推断有无退款。"
    check_citations(report, evidence, state["required"], state["actions"])
    # 4. 页面仍使用原证据UUID；全部送入模型的事实继续参与当前查看权检查。
    for row in observations + actions:
        row["evidenceIds"] = [str(evidence[label]["evidenceId"]) for label in row["evidenceIds"]]
    report["sourceEvidenceIds"] = [str(fact["evidenceId"]) for fact in evidence.values()]
    return {"report": report}


def verify_refund_choices(choices, evidence, allowed_actions):
    """参数: 逐笔退款选择、已读证据与允许动作。返回: 确定性退款结论及必需的财务建议。"""
    statuses = {
        label: fact
        for label, fact in evidence.items()
        if fact["fieldPath"] in {"refund.status", "refund.lookupResult"}
    }
    numbers = {
        fact_key(fact): label
        for label, fact in evidence.items()
        if fact["fieldPath"] == "refund.refundNo"
    }
    status_sources = [(fact["sourceKey"], fact["sourceVersion"]) for fact in statuses.values()]
    if len(status_sources) != len(set(status_sources)) or any(
        key[:2] not in status_sources for key in numbers
    ):
        raise AppError(
            "REPORT_REFUND_SOURCE_INVALID", "退款号缺少对应状态，或同一记录混入多个查询状态", 422
        )
    seen, rows, actions = set(), [], []
    for choice in choices:
        label = choice["statusEvidence"]
        if label not in statuses or label in seen:
            raise AppError("REPORT_REFUND_SOURCE_INVALID", "退款状态必须属于唯一的已读记录", 422)
        fact = statuses[label]
        number = numbers.get((fact["sourceKey"], fact["sourceVersion"], "refund.refundNo"))
        if choice["numberEvidence"] != number:
            raise AppError("REPORT_REFUND_SOURCE_INVALID", "原退款号必须与状态同记录同版本", 422)
        status = fact["value"]
        if not isinstance(status, str) or not status.strip():
            raise AppError("REPORT_REFUND_SOURCE_INVALID", "退款记录缺少明确状态值", 422)
        if fact["fieldPath"] == "refund.lookupResult" and (status != "NOT_FOUND" or number):
            raise AppError(
                "REPORT_REFUND_SOURCE_INVALID", "查无记录必须是明确回执且不能混入原号", 422
            )
        if fact["fieldPath"] == "refund.status" and status == "NOT_FOUND":
            raise AppError(
                "REPORT_REFUND_SOURCE_INVALID", "NOT_FOUND必须来自明确的查询结果字段", 422
            )
        refs = [label] + ([number] if number else [])
        text = (
            f"记录状态为 {json.dumps(status, ensure_ascii=False)}；"
            "需要按原记录核对进度，不能承诺办理结果。"
        )
        if status == "UNKNOWN":
            if (
                number is None
                or not isinstance(evidence[number]["value"], str)
                or not evidence[number]["value"].strip()
            ):
                raise AppError("REPORT_REFUND_SOURCE_INVALID", "待核退款缺少同版非空原流水号", 422)
            if choice["actionCode"] != REFUND_ACTION or REFUND_ACTION not in allowed_actions:
                raise AppError(
                    "REPORT_REFUND_RECONCILIATION_REQUIRED",
                    "待核退款只能建议获准的财务原流水核对",
                    422,
                )
            text = "退款最终结果待核；请财务按原流水核对，暂不重复发起退款。"
            actions.append(
                {
                    "actionCode": REFUND_ACTION,
                    "ownerRole": "FINANCE_OPERATOR",
                    "reason": text,
                    "evidenceIds": list(refs),
                }
            )
        elif choice["actionCode"] is not None:
            raise AppError("REPORT_ACTION_DENIED", "其他退款状态不能套用待核退款动作", 422)
        elif status == "SUCCEEDED":
            text = "渠道记录退款成功；这不保证银行卡的实际入账时间。"
        elif status == "NOT_FOUND":
            text = "本次明确未找到退款记录；需补查原流水，不能判为已退款或未退款。"
        rows.append(
            {
                "code": "REFUND_PROGRESS",
                "explanation": f"{fact['sourceKey']}（版本{fact['sourceVersion']}）：{text}",
                "evidenceIds": refs,
            }
        )
        seen.add(label)
    if seen != set(statuses):
        raise AppError("REPORT_REFUND_MISSING", "报告必须逐笔覆盖全部已读退款和明确查询结果", 422)
    return rows, actions
