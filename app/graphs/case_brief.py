"""Worker 怎样查一个案件。

先看 investigate，它列出完整的调查路线。case_records 中的节点将完整目录与实际查阅
分开，模型选记录和结构化证据，程序逐笔核对。这里保留 Java 外发、账本、授权和发布能力，
以及知识问答仍使用的 prepare_evidence/verify_report；两种流程共用同一后台任务底座。
"""

import hashlib
import json
import re
from datetime import datetime
from typing import Any, TypedDict
from uuid import UUID, uuid5

from langchain.messages import AIMessage
from langchain_core.messages.utils import count_tokens_approximately
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from openai import APIStatusError
from pydantic import ValidationError

from app.agents.case_report import CASE_TOOLS, CaseReport, agent_tools
from app.clients.java_http import JavaClientError
from app.errors import AppError


class Investigation(TypedDict, total=False):
    """图的工作纸。事实、证据和模型正文放在结构化字段内，供加密检查点保存。"""

    basis: str
    receipts: dict
    previous_calls: list
    next_calls: list
    round_no: int
    delivery_note: str
    evidence: dict
    required: list
    actions: list
    candidate: dict
    report: dict
    frozen_facts: list
    catalog: dict
    read_records: list
    record_reads: int
    record_trace: list
    required_records: list
    tool_results: dict


class Resources(TypedDict):
    """Worker 提供的可信资源。身份和案件号不由模型填写。"""

    run: dict
    business: Any
    model: Any
    store: Any


async def investigate(store, business, model, run: dict, *, checkpointer=None) -> None:
    """参数: 仓储、Java、模型、已领任务及可选检查点。返回: 无；成功时报告在同一任务下发布。"""
    from app.graphs.case_records import (
        ask_record_agent,
        prepare_record_evidence,
        read_brief_tools,
        verify_record_report,
    )

    graph = StateGraph(Investigation, context_schema=Resources)
    # 1. 首次只读案件背景；之后的工具由模型根据已取得的证据来选。
    graph.add_node("read_tools", read_brief_tools)
    # 2. 将本轮成功取得的原始字段整理成有编号的证据，并核对原授权。
    graph.add_node("prepare_evidence", prepare_record_evidence)
    graph.add_node("check_access", check_before_model)
    # 3. 模型决定“继续查什么”或“提交报告”。每一次模型决定都写入账本。
    graph.add_node("decide", ask_record_agent)
    # 4. 只有不缺必查工具、证据与建议通过校验的报告才能发布。
    graph.add_node("verify", verify_record_report)
    graph.add_node("publish", publish_report)
    # 上面登记的是“可以做哪些事”，下面的连线才规定先后顺序。
    # decide 是分岔点：模型选择补查，就把新取得的事实再次交给它；模型提交报告，才进入校验。
    graph.add_edge(START, "read_tools")
    graph.add_edge("read_tools", "prepare_evidence")
    graph.add_edge("prepare_evidence", "check_access")
    graph.add_edge("check_access", "decide")
    graph.add_conditional_edges("decide", next_step, {"read": "read_tools", "report": "verify"})
    graph.add_edge("verify", "publish")
    graph.add_edge("publish", END)

    # 5. 一次核查用自己的 run_id 找图进度。同一案件可以调查多次，各次的证据与进度要分开。
    workflow = graph.compile(checkpointer=checkpointer)
    config = {
        "configurable": {"thread_id": str(run["run_id"])},
        "recursion_limit": 10 + 5 * run.get("max_model_calls", 6),
    }
    initial = {"round_no": 0, "receipts": {}, "previous_calls": [], "next_calls": []}
    if checkpointer is not None:
        saved = await workflow.aget_state(config)
        if saved.values:
            # 已有工作纸却没有下一节点，表示图已经走到终点。重新起跑可能再次调用模型或发布报告。
            if not saved.next:
                raise AppError(
                    "CHECKPOINT_ALREADY_ENDED", "调查图已结束，请核对原任务发布回执", 409
                )
            # 暂停期间客服的授权可能到期，案件也可能已经办完退款。
            # 只要工作纸里已经有事实，就带上原授权和事实摘要请 Java 再核实，失败时停在这里。
            if saved.values.get("basis"):
                receipt = await business.validate_basis(
                    run["run_id"], run["grant"]["grantId"], saved.values["basis"], run["trace_id"]
                )
                read_validation_time(receipt, saved.values["basis"])
            initial = None  # LangGraph 收到 None 会从存档的下一节点继续，保留已经取得的证据。
    # 首次运行从空工作纸开始。有检查点时，每步进度保存完成后才往下走，供中断后读取。
    await workflow.ainvoke(
        initial,
        config=config,
        durability="sync" if checkpointer is not None else None,
        context={"run": run, "store": store, "business": business, "model": model},
    )


def next_step(state: Investigation) -> str:
    """参数: 模型已确认的本轮决定。返回: read 继续读工具，或 report 进入报告校验。"""
    return "read" if state["next_calls"] else "report"


async def read_requested_tools(
    state: Investigation, runtime: Runtime[Resources], *, snapshot_facts=None
) -> dict:
    """参数: 已选工具、可信资源；案件调查流程还传首次完整快照，知识流程默认不传。

    返回: 已校验且成功落账的原始回执，供后续节点选择模型实际可读的字段。
    """
    run, store = runtime.context["run"], runtime.context["store"]
    run_id = UUID(str(run["run_id"]))
    selected = state.get("next_calls", [])
    # 1. 首次先读背景，让模型知道客服在查什么。补查时才使用模型选的工具，
    # 工具名在白名单中查，案件范围由本任务向 Java 申请的授权决定。
    queries = [(CASE_TOOLS[call["name"]], call["id"]) for call in selected]
    if not queries:
        queries = [("case-context", None)]
    receipts = dict(state.get("receipts", {}))
    basis = state.get("basis")
    for code, call_id in queries:
        # 2. 为一次工具调用算出稳定的操作号。恢复到这一步时能认出同一笔调用；
        # 模型在下一轮主动再查同一工具有独立编号，可以保留两次读取的经过。
        if call_id is None:
            operation = uuid5(run_id, "preflight:case-context")
        else:
            operation = uuid5(run_id, f"tool:{state['round_no']}:{call_id}:{code}")
        attempt, receipt = await store.start_call(
            run, "TOOL", code, operation, basis, tool_call_id=call_id
        )
        if receipt is None:
            # 3. 没有已确认的回执才请求 Java。携带授权限定读取范围，携带摘要核对事实版本。
            # 只有 validate_tool_receipt 接受的回执才能进入证据表，之后模型才有原文可引用。
            try:
                receipt = await runtime.context["business"].tool(
                    code, run_id, run["grant"]["grantId"], operation, basis, run["trace_id"]
                )
                validate_tool_receipt(receipt, basis, code)
                if snapshot_facts is not None:
                    from app.graphs.case_records import validate_snapshot_receipt

                    validate_snapshot_receipt(receipt, snapshot_facts, code)
            except JavaClientError as error:
                # 超时或服务不可用时，本端不知道请求究竟处理到了哪里，账本要保留这份不确定性。
                uncertain = error.code in {"BUSINESS_TIMEOUT", "BUSINESS_UNAVAILABLE"}
                await store.fail_call(
                    run, "TOOL", attempt, error.code, uncertain, status_code=error.status
                )
                raise
            except AppError as error:
                # 这里已经收到 Java 的内容，并知道哪项校验失败，登记确定的失败原因供客服查看。
                await store.fail_call(run, "TOOL", attempt, error.code, False)
                raise
            await store.save_tool_evidence(run, attempt, receipt)
        elif snapshot_facts is not None:
            from app.graphs.case_records import validate_snapshot_receipt

            validate_tool_receipt(receipt, basis, code)
            validate_snapshot_receipt(receipt, snapshot_facts, code)
        # 本次新取得和账本已确认的回执都可供下一节点使用，后续工具要接着核对同一个案件摘要。
        receipts[code] = receipt
        basis = receipt["basisHash"]

    # 4. 区分“还没查交付”和“查了却没有记录”。后一种只能提示缺少资料，不能推断已签收。
    delivery = receipts.get("delivery-chain")
    note = "尚未专门查询交付链。"
    if delivery is not None:
        note = "已查询交付链。" if delivery["facts"] else "已查询交付链，当前没有可核实的交付记录。"
    return {
        "basis": basis,
        "receipts": receipts,
        "previous_calls": selected,
        "delivery_note": note,
    }


def validate_tool_receipt(receipt: dict, basis: str | None, code: str) -> None:
    """决定这份 Java 回执能否写进本次调查的证据账本。

    参数: receipt 是刚收到的回执；basis 是前一次取证的案件摘要，首次为 None；code 是工具码。
    返回: 无。任一步不通过都会抛出 AppError，调用方记录失败，本轮事实不入库。
    """
    # 1. 核对回执格式和案件摘要，防止把案件变更前后的事实拼到一起。
    _check_receipt_basis(receipt, basis)

    # 2. 逐条检查事实，并记住每条事实的位置，后面要用它核对引用。
    fact_sources = _collect_fact_sources(receipt.get("facts"), code)

    # 3. 确认证据有带时区的读取时间，客服才能知道这次调查依据的是何时的记录。
    _check_observed_at(receipt.get("observedAt"))

    # 4. 核对 Java 给出的办理指引，每个必答事项都要能在本次回执中找到依据。
    _check_report_instructions(receipt, fact_sources)


def _check_receipt_basis(receipt: dict, previous_basis: str | None) -> None:
    """参数: Java 回执、此前案件摘要。返回: 无；回执不合格或案件事实已变化时抛出异常。"""
    # 缺了一部分事实时，空清单可能被误读成“没有待办”；先要 Java 明确确认本次结果完整。
    if not isinstance(receipt, dict) or receipt.get("complete") is not True:
        raise AppError("TOOL_RESPONSE_INVALID", "Java 尚未给出完整的案件事实", 502)
    # 本工具按 CASE_BRIEF_V1 解释金额、状态等字段，格式版本不同就不能沿用这套解释。
    if receipt.get("projectionVersion") != "CASE_BRIEF_V1":
        raise AppError("TOOL_RESPONSE_INVALID", "案件事实格式版本不匹配", 502)
    # projectionVersion 是约定的数据格式；basisHash 标记本次所读的案件事实。
    current_basis = receipt.get("basisHash")
    if not isinstance(current_basis, str) or not re.fullmatch(r"[a-f0-9]{64}", current_basis):
        raise AppError("TOOL_RESPONSE_INVALID", "案件事实缺少有效摘要", 502)
    # 第一次读取时还没有可比较的摘要。第二次起，每次取证都必须与前次一致。
    if previous_basis is not None and current_basis != previous_basis:
        raise AppError("BASIS_CHANGED", "案件在两次读取之间已经变化", 409)


def _collect_fact_sources(facts: object, tool_code: str) -> set[tuple[str, str, str]]:
    """参数: 回执中的事实列表、工具码。返回: 本次回执中所有可追溯的字段位置。"""
    # 这个接口单次最多接收 1000 条。超限时整份拒收，截断可能正好丢掉必答事项引用的那条事实。
    if not isinstance(facts, list) or len(facts) > 1000:
        raise AppError("TOOL_RESPONSE_INVALID", "Java 缺少可追溯的案件事实列表", 502)
    # 交付链可能确实还没有记录；案件背景和待办阻碍工具至少要给出一条事实。
    if not facts and tool_code != "delivery-chain":
        raise AppError("TOOL_RESPONSE_INVALID", "Java 缺少可追溯的案件事实列表", 502)

    sources = set()
    for fact in facts:
        if not isinstance(fact, dict):
            raise AppError("TOOL_RESPONSE_INVALID", "证据格式错误", 502)
        # ("REFUND_INTENT:3", "8", "refund.status") 指向 ID 为 3 的退款意向记录第 8 版的状态字段。
        for name, limit in (("sourceKey", 256), ("sourceVersion", 256), ("fieldPath", 512)):
            value = fact.get(name)
            if not isinstance(value, str) or not value or len(value) > limit:
                raise AppError("TOOL_RESPONSE_INVALID", "事实缺少原记录、来源版本或原始字段", 502)
        source = (fact["sourceKey"], fact["sourceVersion"], fact["fieldPath"])
        # 一份回执中，每个来源的同一版本、同一字段应当只有一个值，重复时无法唯一定位。
        if source in sources:
            raise AppError("TOOL_RESPONSE_INVALID", "同一回执重复返回同一来源字段", 502)
        sources.add(source)
        # 已读到的字段可以取值为 None；没有 value 键则表示 Java 根本没有交回这个值。
        usages = fact.get("allowedUsages")
        if "value" not in fact or not isinstance(usages, list) or not usages:
            raise AppError("TOOL_RESPONSE_INVALID", "缺少事实取值或使用范围", 502)
        # 用途是 Java 下发的编码列表，后面会按编码决定能否用它解释案情或建议下一步。
        if any(not isinstance(item, str) for item in usages):
            raise AppError("TOOL_RESPONSE_INVALID", "证据用途格式错误", 502)
    return sources


def _check_observed_at(value: object) -> None:
    """参数: Java 记录的证据读取时间。返回: 无；缺少日期或时区时抛出异常。"""
    message = "事实读取时间缺少日期或时区"
    if not isinstance(value, str):
        raise AppError("TOOL_RESPONSE_INVALID", message, 502)
    try:
        observed = datetime.fromisoformat(value)
    except ValueError as error:
        raise AppError("TOOL_RESPONSE_INVALID", message, 502) from error
    # 单有“上午八点”无法判断它与其他地区记录的先后，必须能还原为一个明确的时刻。
    if observed.tzinfo is None:
        raise AppError("TOOL_RESPONSE_INVALID", message, 502)


def _check_report_instructions(receipt: dict, fact_sources: set[tuple[str, str, str]]) -> None:
    """参数: Java 回执及本次已核对的字段位置。返回: 无；办理指引格式或引用有误时抛出异常。"""
    rules = receipt.get("requiredObservations")
    actions = receipt.get("allowedSuggestedActions")
    # 空列表可以表示本案没有必答事项或可做动作。字段缺失则无法确定 Java 是否给过这些限制。
    if not isinstance(rules, list) or not isinstance(actions, list):
        raise AppError("TOOL_RESPONSE_INVALID", "缺少必答事项或允许的下一步动作清单", 502)
    if any(not isinstance(action, str) or not action for action in actions):
        raise AppError("TOOL_RESPONSE_INVALID", "允许的动作格式错误", 502)
    # 例如 Java 要求解释“退款结果待确认”，就必须指明支持这项判断的原始字段。
    for rule in rules:
        if not isinstance(rule, dict) or not isinstance(rule.get("code"), str) or not rule["code"]:
            raise AppError("TOOL_RESPONSE_INVALID", "必答事项缺少编码", 502)
        references = rule.get("evidenceSources")
        if not isinstance(references, list) or not references:
            raise AppError("TOOL_RESPONSE_INVALID", "必答事项未指向原始字段", 502)
        for ref in references:
            if not isinstance(ref, dict):
                raise AppError("TOOL_RESPONSE_INVALID", "必答事项的来源标识格式错误", 502)
            source = (ref.get("sourceKey"), ref.get("sourceVersion"), ref.get("fieldPath"))
            if not all(isinstance(part, str) for part in source):
                raise AppError("TOOL_RESPONSE_INVALID", "必答事项的来源标识格式错误", 502)
            # 原记录、版本、字段必须同时匹配。即使同一退款意向曾有这个字段，也要本次确实读到它。
            if source not in fact_sources:
                raise AppError("TOOL_RESPONSE_INVALID", "必答事项的来源未出现在 Java 回执中", 502)


# 背景工具给客服建立案件和交易的全貌。字段名对应 Java 的只读投影。
BACKGROUND_FIELDS = {
    "case.caseNo",
    "case.status",
    "case.serviceStage",
    "case.requestType",
    "case.complaint",
    "order.paymentStatus",
    "purchase.modelCode",
    "purchase.modelName",
    "purchase.skuCode",
    "purchase.quantity",
    "purchaseUnit.paidShareFen",
    "returnReceipt.inspectionStatus",
    "returnReceipt.ownershipStatus",
    "returnReceipt.qualityStatus",
}


def select_tool_sources(code: str, receipt: dict) -> set:
    """参数: 已执行的 Java 工具码和原回执。返回: 此工具应向模型提供的来源、版本、字段三元组。"""
    # 1. Java 点名的每个必答依据都要留下，包括通常会被省略的版本或摘要字段。
    required = set()
    related_records = set()
    materials_pending = False
    for observation in receipt["requiredObservations"]:
        if observation["code"] == "MATERIALS_PENDING":
            materials_pending = True
        for ref in observation["evidenceSources"]:
            required.add((ref["sourceKey"], ref["sourceVersion"], ref["fieldPath"]))
            related_records.add(ref["sourceKey"])

    # 2. 阻塞工具只展开待办所涉的记录。例如同笔退款的状态、原流水、币种与金额。
    # 退款成功通常不再产生阻塞事项，但客服仍然要回答“钱现在怎样”。
    # 因而这三类字段始终是退款核查依据，不能只在 UNKNOWN 被列为必答时才保留。
    blocker_fields = {
        "case.status",
        "case.requestType",
        "refund.status",
        "refund.refundNo",
        "refund.lookupResult",
    }
    if materials_pending:
        blocker_fields.update(
            {"material.type", "material.technicalStatus", "material.reviewStatus"}
        )
    selected = set(required)
    for fact in receipt["facts"]:
        source, version, field = fact["sourceKey"], fact["sourceVersion"], fact["fieldPath"]
        if field.endswith((".contentHash", ".evidenceHash", ".sourceHash", ".version")):
            continue  # 必答的技术字段已经在 selected；普通技术字段不消耗模型预算。
        if code == "case-context" and field in BACKGROUND_FIELDS:
            selected.add((source, version, field))
        elif code == "case-blockers" and (field in blocker_fields or source in related_records):
            selected.add((source, version, field))
        elif code == "delivery-chain":
            # Java 已把本工具限定在设备与交付链，SN、签收状态等事实可以直接提供。
            selected.add((source, version, field))
    return selected


async def prepare_evidence(state: Investigation, runtime: Runtime[Resources]) -> dict:
    """参数: 本轮已读回执和本案存储。返回: 可用于提问的证据、必答事项及允许的办理建议。"""
    # 1. 大案件可能有很多事实。按客服查过的工具和必答事项选字段，
    # 这样即使客户诉求或待核退款排在列表末尾，也能进入此次调查。
    selected = set()
    for code, receipt in state["receipts"].items():
        selected.update(select_tool_sources(code, receipt))

    # 2. 回执说明要看什么，数据库才提供真正存证的值和证据编号。依次核对版本、字段与用途。
    records = await runtime.context["store"].evidence(runtime.context["run"]["run_id"])
    evidence = dict(state.get("evidence", {}))
    labels = {
        (fact["sourceKey"], fact["sourceVersion"], fact["fieldPath"]): label
        for label, fact in evidence.items()
    }
    for fact in sorted(
        records, key=lambda item: (item["sourceKey"], item["sourceVersion"], item["fieldPath"])
    ):
        # 数据库里存的是本次调查分多轮读到的事实。摘要不同就停下，不能让模型拼接不同时间的案情。
        if fact["basisHash"] != state["basis"]:
            raise AppError("BASIS_CHANGED", "本次取证混入了其他版本的案件事实", 409)
        key = (fact["sourceKey"], fact["sourceVersion"], fact["fieldPath"])
        if key not in selected or key in labels:
            continue
        # 每条事实都要获准用于至少一种报告用途。没有适用用途时，连这条原文也不发给模型。
        if not {"CASE_SUMMARY", "BLOCKER_REASON", "NEXT_ACTION"}.intersection(
            fact["allowedUsages"]
        ):
            continue
        # 已发给模型的 E1/E2 继续指向原证据，新一轮补查的字段只追加新短号。
        label = f"E{len(evidence) + 1}"
        labels[key] = label
        evidence[label] = fact

    # 3. 将阻塞工具返回的必答来源翻译成短号，给模型明确的作答范围。
    # Agent 第一次只看了案件背景，此时必须等它补查阻塞事项才能知道允许的操作。
    blockers = state["receipts"].get("case-blockers")
    required = []
    actions = []
    if blockers is not None:
        actions = blockers["allowedSuggestedActions"]
        for rule in blockers["requiredObservations"]:
            needed = []
            for ref in rule["evidenceSources"]:
                key = (ref["sourceKey"], ref["sourceVersion"], ref["fieldPath"])
                # 若一项必答事项连可引用的字段都找不到，模型只剩猜测，所以在调用模型前就终止。
                if key not in labels:
                    raise AppError("REPORT_EVIDENCE_INVALID", "必答事项缺少本案可使用的证据", 422)
                needed.append(labels[key])
            required.append({"code": rule["code"], "evidenceIds": needed})
    return {"evidence": evidence, "required": required, "actions": actions}


async def check_before_model(state: Investigation, runtime: Runtime[Resources]) -> dict:
    """参数: 状态、Java 客户端。返回: 空更新；发送资料前重新核验授权和案件事实摘要。"""
    run = runtime.context["run"]
    # 取证与调用模型之间也有时间差。让 Java 确认这份授权仍允许读本案、材料仍是同一版，
    # 校验异常会中断本轮；已经存下的事实不会因为本地持有副本就被发给模型。
    receipt = await runtime.context["business"].validate_basis(
        run["run_id"], run["grant"]["grantId"], state["basis"], run["trace_id"]
    )
    read_validation_time(receipt, state["basis"])
    return {}


DELIVERY_TERMS = (
    "换新",
    "换货",
    "哪台",
    "哪件",
    "哪一台",
    "哪一件",
    "当前药品",
    "批号",
    "交付",
    "发货",
    "签收",
)


async def read_or_request_decision(
    run,
    store,
    model,
    messages,
    basis,
    number,
    *,
    tools=None,
    tool_choice=None,
    validate=None,
    operation_family="investigation",
) -> list[dict]:
    """参数: 任务、账本、模型、本轮消息、依据和轮次。返回: 新生成或从原回执读回的工具调用。"""
    # 1. 固定“本任务第几轮”的操作编号，并给本轮消息和工具定义计算摘要。
    # 恢复时既要找到这一轮的回执，也要证明回执回答的是同一份问题、证据和工具约定。
    # 案件核查可选择多种工具；知识解释每轮只开放检索或交卷，计费和恢复使用同一套账本。
    tools = agent_tools() if tools is None else tools
    agent = (
        model.bind_tools(tools)
        if tool_choice is None
        else model.bind_tools(tools, tool_choice=tool_choice)
    )
    wire = json.dumps(
        [tools, [item.model_dump(mode="json") for item in messages]],
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    fingerprint = hashlib.sha256(wire.encode()).hexdigest()
    # 输入摘要用于认出相同请求。下面另行估算本轮 token，用于请求前检查剩余额度；
    # 这个估值不能当作平台已经发生的实际用量。
    estimated = count_tokens_approximately(
        messages, tools=tools, chars_per_token=2.0, use_usage_metadata_scaling=False
    )
    # 预占值由服务端的模型配置决定。有固定额度时沿用它，否则按输入、输出和余量估算。
    reserve = (model.metadata or {}).get(
        "fixed_reservation_tokens", estimated + run["model_config"]["maxOutputTokens"] + 1024
    )
    operation = uuid5(UUID(str(run["run_id"])), f"model:{operation_family}:{number}")
    attempt, cached = await store.start_call(
        run, "MODEL", f"decision-{number}", operation, basis, reserve
    )
    if cached is not None:
        if cached.get("inputHash") != fingerprint:
            raise AppError("MODEL_REPLAY_MISMATCH", "恢复时的输入与原模型回执不一致", 409)
        return cached["calls"]

    # 2. LangChain 把消息和四个工具的参数约定发送给百炼。模型只负责决定，Java 调用在另一个节点。
    try:
        answer = await agent.ainvoke(messages)
    except APIStatusError as error:
        # 超时或平台内部故障有可能发生在模型处理之后。先记成结果未明，避免恢复时重复付费。
        # 如果平台已经明确拒绝，还要分清认证失败和限流，供后续排查。
        uncertain = error.status_code >= 500 or error.status_code == 408
        code = "MODEL_OUTCOME_UNKNOWN" if uncertain else "MODEL_REQUEST_REJECTED"
        if error.status_code in (401, 403):
            code = "MODEL_AUTH_REJECTED"
        if error.status_code == 429:
            code = "MODEL_RATE_LIMITED"
        await store.fail_call(run, "MODEL", attempt, code, uncertain, status_code=error.status_code)
        raise AppError(code, "模型平台未返回可用回执", 503) from error
    except Exception as error:
        # 没有可解释的平台回执，也无法证明模型没有执行过。登记这次外发，再交给上层处理。
        await store.fail_call(run, "MODEL", attempt, "MODEL_OUTCOME_UNKNOWN", True)
        raise AppError("MODEL_OUTCOME_UNKNOWN", "模型是否已处理暂时无法确认", 503) from error

    # 3. 平台已明确返回时，应结算本次已知用量。格式错误仍记失败，不能把失败步骤展示为成功。
    saved = {"inputHash": fingerprint, "message": answer.model_dump(mode="json")}
    usage = answer.usage_metadata if isinstance(answer, AIMessage) else None
    request_id = answer.response_metadata.get("request_id") or answer.response_metadata.get("id")
    try:
        calls = validate_decision(answer) if validate is None else validate(answer)
    except AppError as error:
        # 回复格式有错也可能已经计费，把原答复、用量和失败原因一起保存供核对。
        await store.record_model_reply(
            run, attempt, saved, usage=usage, provider_request_id=request_id, error_code=error.code
        )
        raise
    saved["calls"] = calls
    await store.record_model_reply(run, attempt, saved, usage=usage, provider_request_id=request_id)
    return calls


def validate_decision(answer: AIMessage) -> list[dict]:
    """参数: 模型原始回复。返回: 白名单工具调用或唯一的报告，不接受模型传案件号或自行编造 URL。"""
    # 自由文本无法可靠地派发下一步。先要求模型给出能解析的工具调用，再逐项解释它要做什么。
    if not isinstance(answer, AIMessage) or answer.invalid_tool_calls or not answer.tool_calls:
        raise AppError("REPORT_SCHEMA_INVALID", "模型没有返回格式正确的工具选择或报告", 422)
    calls = answer.tool_calls
    ids = set()
    for call in calls:
        name = call["name"]
        call_id = call.get("id")
        # 下轮消息靠 call_id 把某个工具的结果还给模型。两个调用共用编号，就会分不清回执归谁。
        if not isinstance(call_id, str) or not call_id or len(call_id) > 256 or call_id in ids:
            raise AppError("TOOL_CALL_INVALID", "同轮工具调用缺少独立的关联编号", 422)
        ids.add(call_id)
        if name == "CaseReport":
            # 提交报告意味着本轮调查已得到结论；若同时还要补查，报告引用的事实尚未取得。
            if len(calls) != 1:
                raise AppError("REPORT_SCHEMA_INVALID", "提交报告与补查工具需要在不同轮次执行", 422)
            try:
                CaseReport.model_validate(call["args"])
            except ValidationError as error:
                raise AppError("REPORT_SCHEMA_INVALID", "模型报告字段格式不合格", 422) from error
        # 能查的工具由程序列出，范围由本案授权决定。模型选择工具即可，不能自行填写另一案件号。
        elif name not in CASE_TOOLS:
            raise AppError("TOOL_NOT_ALLOWED", "调查 Agent 只能选择本案的三个只读工具", 403)
        elif call["args"] != {}:
            raise AppError(
                "TOOL_ARGUMENTS_INVALID", "本案工具的范围由原授权决定，不接受模型参数", 400
            )
    # 同一轮并行查背景和交付是合理的；重复查两次同一工具只会重复取证。
    if len(calls) > len(CASE_TOOLS) or len({call["name"] for call in calls}) != len(calls):
        raise AppError("TOOL_CALL_INVALID", "同一轮重复申请相同的工具", 422)
    return calls


def verify_report(state: Investigation) -> dict:
    """参数: 候选报告与已取证的调查状态。返回: 已验证且可追溯到真实证据编号的报告。"""
    # 1. 先按约定格式读取候选报告，模型不能自行添加授权和身份信息。
    report = CaseReport.model_validate(state["candidate"]).model_dump()
    evidence = state["evidence"]

    # 2. 逐条核对“办案发现”和“下一步建议”引用的证据，再核对必答事项是否答全。
    check_citations(report, evidence, state["required"], state["actions"])

    # 3. 当前流程只核对一笔退款；状态与原流水必须同来源同版本，缺字段不能当作查无记录。
    refund = check_single_refund(evidence)
    # 4. 明显的自相矛盾先拒绝；最终展示仍由确定规则生成，不能靠关键词穷举保证语义正确。
    check_unconfirmed_refunds(report, evidence)
    if refund is not None:
        render_refund_report(report, evidence, refund, state["required"])
        # 程序补出的退款结论也要经过相同用途校验，不因是本地生成就跳过证据权限。
        check_citations(report, evidence, state["required"], state["actions"])

    # 5. 将本轮短号换成页面可点击的证据 UUID；保留完整读过的证据范围供查看时复核权限。
    for row in report["observations"] + report["nextActions"]:
        row["evidenceIds"] = [str(evidence[label]["evidenceId"]) for label in row["evidenceIds"]]
    report["sourceEvidenceIds"] = [str(fact["evidenceId"]) for fact in evidence.values()]
    return {"report": report}


def check_citations(report: dict, evidence: dict, required: list, actions: list) -> None:
    """参数: 报告、证据、Java 必答事项和允许动作。返回: 无，引用或用途越界时拒绝发布。"""
    # 情况说明可使用背景或阻塞依据。办理建议只可使用允许作行动依据的证据。
    for group, usages in (
        ("observations", {"CASE_SUMMARY", "BLOCKER_REASON"}),
        ("nextActions", {"NEXT_ACTION"}),
    ):
        for row in report[group]:
            if group == "nextActions" and row["actionCode"] not in actions:
                raise AppError("REPORT_ACTION_DENIED", "模型建议了 Java 未允许的动作", 422)
            for label in row["evidenceIds"]:
                if label not in evidence:
                    raise AppError("REPORT_EVIDENCE_INVALID", "报告引用了不存在的本案证据", 422)
                if not usages.intersection(evidence[label]["allowedUsages"]):
                    raise AppError(
                        "REPORT_EVIDENCE_USAGE_DENIED", "该证据未获准用于此结论或动作", 422
                    )
    # 一项必答问题可能依靠多个字段。必须在同一条发现中同时找到问题编码和全部依据，
    # 即使报告在其他位置提过相同的 E 编号，也不能算已经解释了这一项。
    for rule in required:
        for observation in report["observations"]:
            if rule["code"] == observation["code"] and set(rule["evidenceIds"]) <= set(
                observation["evidenceIds"]
            ):
                break
        else:
            raise AppError("REPORT_REQUIRED_OBSERVATION_MISSING", "必答事项缺少结论或对应证据", 422)


def check_single_refund(evidence: dict) -> dict | None:
    """参数: 本次实际取到的字段证据。返回: 唯一退款的状态及引用；没有退款字段时返回 None。"""
    # 1. 当前流程只覆盖单笔退款；多笔、多版本不挑一笔发布，逐笔结论留待后续迭代扩展。
    states, numbers = [], []
    for label, fact in evidence.items():
        if fact["fieldPath"] in {"refund.status", "refund.lookupResult"}:
            states.append((label, fact))
        elif fact["fieldPath"] == "refund.refundNo":
            numbers.append((label, fact))
    if not states and not numbers:
        return None  # 这是不涉及退款的通用案件；不是“已经查询且没有退款记录”。
    if len(states) != 1:
        raise AppError(
            "REPORT_REFUND_SCOPE_UNSUPPORTED", "当前流程需要唯一退款状态或明确的查无记录回执", 422
        )
    status_label, status_fact = states[0]
    status = status_fact["value"]
    # 2. NOT_FOUND 必须来自一次明确查询，不能由字段缺失、接口超时或空列表推导。
    if status_fact["fieldPath"] == "refund.lookupResult":
        if status != "NOT_FOUND" or numbers:
            raise AppError("REPORT_REFUND_SOURCE_INVALID", "查无记录回执不能混入原退款号", 422)
        return {"status": status, "evidenceIds": [status_label]}
    if status not in {"UNKNOWN", "SUCCEEDED"}:
        raise AppError("REPORT_REFUND_SCOPE_UNSUPPORTED", "当前流程暂只核查待核或成功的唯一退款", 422)

    # 3. 状态与原号是完整的一组事实。没有同版原号时明确失败，不把它降成可选引用。
    if len(numbers) != 1:
        raise AppError("REPORT_REFUND_SOURCE_INVALID", "本笔退款缺少唯一的原退款号证据", 422)
    number_label, number_fact = numbers[0]
    if (
        number_fact["sourceKey"] != status_fact["sourceKey"]
        or number_fact["sourceVersion"] != status_fact["sourceVersion"]
        or not isinstance(number_fact["value"], str)
        or not number_fact["value"].strip()
    ):
        raise AppError(
            "REPORT_REFUND_SOURCE_INVALID", "退款状态与有效原号必须来自同记录同版本", 422
        )
    return {"status": status, "evidenceIds": [status_label, number_label]}


def render_refund_report(report: dict, evidence: dict, refund: dict, required: list) -> None:
    """参数: 已校验草稿、证据、唯一退款事实与必答事项。返回: 无；替换可发布文案，原稿仍在账本。"""
    # 1. 不论模型用“入账”“收妥”或其他说法，最终资金结论只由结构化状态决定。
    # 这是当前流程单退款报告的明确取舍：保留 Agent 自主取证，发布时不信任任何自由段落。
    texts = {
        "UNKNOWN": "退款最终结果待核；请财务按原流水核对，暂不重复发起退款。",
        "SUCCEEDED": "渠道记录退款成功；这不保证银行卡的实际入账时间。",
        "NOT_FOUND": "本次明确未找到退款记录；需补查原流水，不能判为已退款或未退款。",
    }
    text = texts[refund["status"]]
    report["summary"] = text
    trusted_codes = {item["code"] for item in required}
    has_refund_observation = False

    # 2. 模型可能把错误资金断言藏在另一条发现里，因此所有自由解释都重新组织。
    # 非退款事项仍保留原引用及 Java 必答编码；具体原文通过证据入口查看，不擅自作业务推断。
    for observation in report["observations"]:
        if observation["code"] not in trusted_codes:
            observation["code"] = "CASE_FACT"
        observation["explanation"] = "本项已关联当前可用的原始字段，请按引用核对具体记录。"
        for label in observation["evidenceIds"]:
            fact = evidence[label]
            if fact["fieldPath"] == "returnReceipt.inspectionStatus":
                observation["explanation"] = (
                    "退货验收记录为通过；实物验收不能证明退款到账。"
                    if fact["value"] == "ACCEPTED"
                    else "当前验收字段不能证明验收通过，请人工核对原记录。"
                )
        if set(refund["evidenceIds"]) <= set(observation["evidenceIds"]):
            observation["explanation"] = text
            has_refund_observation = True
    # 即使成功退款没有必答事项，也要把状态和原流水的对应证据交给页面。
    if not has_refund_observation:
        if len(report["observations"]) >= 40:
            raise AppError(
                "REPORT_REQUIRED_OBSERVATION_MISSING", "报告需为退款状态与原号保留一项发现", 422
            )
        report["observations"].append(
            {
                "code": "REFUND_PROGRESS",
                "explanation": text,
                "evidenceIds": list(refund["evidenceIds"]),
            }
        )

    # 3. 建议编码已经按 Java 允许清单检查；资金建议只解释原流水，不创建或重复执行退款。
    for action in report["nextActions"]:
        if action["actionCode"] == "CONTACT_FINANCE_FOR_REFUND_RECONCILIATION":
            action["ownerRole"] = "FINANCE_OPERATOR"
            action["reason"] = "请财务核对引用的原流水；调查报告不会代替财务办理或再次发起退款。"
        else:
            action["reason"] = "请对应岗位核对引用资料后，按当前允许的业务动作继续人工办理。"


def check_unconfirmed_refunds(report: dict, evidence: dict) -> None:
    """参数: 候选报告、当前调查的证据短号表。返回: 无，核对退款来源并拦截与未知状态冲突的断言。"""
    # 1. 用“原记录 + 原记录版本”关联退款状态和原流水号，多笔退款各自核对。
    unknown = {}
    refund_numbers = {}
    for label, fact in evidence.items():
        refund = (fact["sourceKey"], fact["sourceVersion"])
        if fact["fieldPath"] == "refund.status" and fact["value"] == "UNKNOWN":
            unknown[refund] = label
        if fact["fieldPath"] == "refund.refundNo" and fact["value"]:
            refund_numbers[refund] = label
    # 只有证据明确含 UNKNOWN 退款才触发下面的专项核对。其他案件仍要通过前面的通用引用校验。
    if not unknown:
        return

    # 2. 每笔未知退款都要找到一条交给财务核对的建议。若已取得这笔退款号，建议须同时引用它。
    # 这样客服能指明找谁、查哪一笔，避免同案另一笔退款的凭据被拿来证明这一笔。
    for refund, status_label in unknown.items():
        needed = {status_label}
        if refund in refund_numbers:
            needed.add(refund_numbers[refund])
        for action in report["nextActions"]:
            if (
                action["actionCode"] == "CONTACT_FINANCE_FOR_REFUND_RECONCILIATION"
                and action["ownerRole"] == "FINANCE_OPERATOR"
                and needed.issubset(action["evidenceIds"])
            ):
                break
        else:
            raise AppError(
                "REPORT_REFUND_RECONCILIATION_REQUIRED", "待确认退款必须交财务核对原流水", 422
            )

    # 3. 保留对已有明显矛盾的快速拒绝，但这不是完整的自然语言判定器。
    # render_refund_report 还会重建全部可发布段落，未被这里识别的新说法也不会原样泄露。
    sections = [report["summary"]]
    sections.extend(row["explanation"] for row in report["observations"])
    sections.extend(row["reason"] for row in report["nextActions"])
    success = (
        r"退款(?:款项)?(?:已经|已)?(?:成功|到账|退回原账户)"
        r"|客户(?:已经|已)?收到(?:这笔|该笔)?退款|款项(?:已经|已)到账"
        r"|(?:^|[：:])\s*(?:已经|已)到账"
    )
    # 只认可直接修饰这项结论的否定/待核实用语。“不能补材料但退款已到账”仍是肯定到账。
    uncertain = (
        r"(?:不能|未能|无法|尚未|并非|未确认|不代表|不等于|不可|不要|不得|不是|是否|尚待|有待)"
        r"(?:再|直接|就此|据此|认定|确认|确定|证明|表明|宣称|声称|判断|说|表示|"
        r"告知|客户|该笔|本笔|这笔|这次|为|是|其|\s)*$"
    )
    for section in sections:
        # 只接受同一短句附近的否定或待核实说明，不能用上一句的“不能确认”掩盖下一句的断言。
        for clause in re.split(r"[，,。！？；;\n]|但是|然而|不过|但|却", section):
            for match in re.finditer(success, clause):
                prefix = clause[max(0, match.start() - 16) : match.start()]
                suffix = clause[match.end() :].lstrip()
                if not re.search(uncertain, prefix) and not suffix.startswith(
                    ("了吗", "吗", "与否")
                ):
                    raise AppError(
                        "REPORT_REFUND_CONTRADICTION", "退款结果未知，不能宣称已到账", 422
                    )


async def publish_report(state: Investigation, runtime: Runtime[Resources]) -> dict:
    """参数: 已验证的报告、当前执行资源。返回: 空更新；复验成功后在同一事务发布报告。"""
    run = runtime.context["run"]
    # 1. 模型作答可能花了几十秒。发布前再向 Java 核对授权和案件依据，
    # 避免客服看到一份刚生成、却已经落后于实际退款进度的报告。
    receipt = await runtime.context["business"].validate_basis(
        run["run_id"], run["grant"]["grantId"], state["basis"], run["trace_id"]
    )
    observed = read_validation_time(receipt, state["basis"])
    # 2. 使用系统掌握的任务号、模型来源和 Java 实际核验时间，方便客服判断报告属于哪次调查。
    report = {
        **state["report"],
        "basisHash": state["basis"],
        "runId": str(run["run_id"]),
        "observedAt": observed.isoformat(),
        "modelSource": run["model_config"]["provider"].upper(),
        "warning": "本报告依据核验时刻的案件记录生成，实际办理前需由对应岗位复核。",
    }
    # 查过交付链但回执里没有事实时，要在报告中提醒客服这个限制。
    delivery = state["receipts"].get("delivery-chain")
    if delivery is not None and not delivery["facts"]:
        report["warning"] += state["delivery_note"]
    # 3. 真正发布由数据库事务完成。即使模型已经作答，若客服刚取消了任务，执行权检查会拒绝写入；
    # 通过后才把报告与 SUCCEEDED 一起保存，页面不会读到只有成功状态、却没有正文的任务。
    await runtime.context["store"].publish(run, report, observed)
    return {}


def read_validation_time(receipt: dict, expected_basis: str) -> datetime:
    """参数: Java 核验回执、已保存的案件摘要。返回: 确认授权与事实版本时带时区的时间。"""
    # 对比原调查的摘要和 Java 此刻返回的摘要。两者不同说明事实已变化，这次核验不能认可原依据。
    if receipt.get("basisHash") != expected_basis:
        raise AppError("BASIS_CHANGED", "案件在调查期间发生变化", 409)
    if receipt.get("projectionVersion") != "CASE_BRIEF_V1":
        raise AppError("TOOL_RESPONSE_INVALID", "核验回执中的案件投影版本不匹配", 502)
    # 报告上要展示最后一次核实的时刻。缺少 Java 核验时间或时区时，不用本机当前时间代填。
    try:
        observed = datetime.fromisoformat(receipt["validatedAt"])
        if observed.tzinfo is None:
            raise ValueError
    except (KeyError, ValueError, TypeError) as error:
        raise AppError("TOOL_RESPONSE_INVALID", "缺少带时区的核验时间", 502) from error
    return observed
