"""三个固定的只读查询。模型选择工具，查询范围和实际HTTP请求始终由Python控制。

读法：query_case_facts的五步是本文件主线；两个校验函数分别检查回执结构与字段范围。
输入state由graphs/case_investigation.py创建，runtime由Service的authorize_case创建。
Java回执先转成BusinessFact对象，核验后再转成带E编号的字典，供模型和页面共同使用。
"""

import logging
import re
from datetime import datetime
from time import monotonic
from uuid import uuid4

from pydantic import ValidationError

from app.clients.java_http import post_java
from app.errors import AppError
from app.schemas.case_investigation import BusinessFact

logger = logging.getLogger("ai16.investigation")
# 以下常量是本项目与Java约定的协议，不是LangChain内置工具。
# PROFILE标识Java回执的结构版本；TOOL_CODES把模型可选名称映射到固定接口末段。
PROFILE = "SIMPLE_CASE_INVESTIGATION_V1"
TOOL_CODES = {
    "load_case": "simple-case-summary",
    "read_handling_progress": "simple-handling-progress",
    "read_refund_progress": "simple-refund-progress",
}
# REQUIRED_FIELDS的值是Python集合：列出每个查询必须返回的业务字段名，不表示数据库列名。
REQUIRED_FIELDS = {
    "load_case": {"case.caseId", "case.requestType", "case.status"},
    "read_handling_progress": {"handling.lookupResult", "handling.stage"},
    "read_refund_progress": {
        "refund.lookupResult",
        "refund.status",
        "refund.amount_fen",
        "refund.currency",
        "refund.refundNo",
        "refund.confirmed_success",
    },
}


async def query_case_facts(name: str, state: dict, runtime: dict) -> dict:
    """查询一组本案事实，核对回执后登记E编号，并留下本轮实际查询记录。

    参数: name为工具名；state保存本轮事实与计数；runtime提供单案授权、配置和连接。
    返回: 普通字典，含facts、observedAt、allowedSuggestedActions。
        facts中的每项含sourceKey、sourceVersion、fieldPath、value、allowedUsages、evidenceId等。
        同时更新state中的evidence、toolResults和toolCalls；不会返回Token，失败直接停止调查。
    """
    # 1、先检查工具名和预算。接口路径由代码固定，模型不能传网址、SQL或另一个案件。
    if name not in TOOL_CODES:
        raise AppError("TOOL_NOT_ALLOWED", "本次调查没有开放该工具", 422)
    # toolResults是以工具名为键的本轮缓存；本函数第5步首次写入，后续命中就返回同一份结果。
    if name in state["toolResults"]:
        # 同一轮重复查询使用已经核验的事实，不重复消耗Java读取，也不重新编E编号。
        # 这是本轮缓存；发布之前Service仍会请求Java检查依据有没有变化。
        result = state["toolResults"][name]
        evidence_ids = []
        for item in result["facts"]:
            evidence_ids.append(item["evidenceId"])
        state["toolCalls"].append(
            {
                "toolName": name,
                "status": "SUCCEEDED",
                "observedAt": result["observedAt"],
                "durationMs": 0,
                "reused": True,
                "evidenceIds": evidence_ids,
            }
        )
        return result
    # settings是启动时创建的InvestigationSettings配置对象，不是在这里重新读取.env。
    settings = runtime["settings"]
    if state["toolCount"] >= runtime.get("maxToolCalls", settings.agent_max_tool_calls):
        raise AppError("TOOL_BUDGET_EXCEEDED", "调查查询次数已达上限，请缩小问题范围", 422)

    # 2、这里才真正请求Java。arguments为空，因为本案范围已经由grantId绑定。
    # 首次查询没有basisHash；此后要求Java返回同一份依据，避免混用调查前后的不同事实。
    state["toolCount"] += 1
    # monotonic来自Python time标准库，返回持续递增的计时秒数；用差值测耗时，不作为业务日期。
    started = monotonic()
    # rstrip是字符串方法，去掉地址末尾的/，避免拼成两个斜杠；路径取自本文件固定映射。
    url = (
        settings.business_base_url.rstrip("/")
        + "/internal/business/agent-tools/"
        + TOOL_CODES[name]
    )
    # post_java是本项目clients/java_http.py定义的函数，不是第三方API。
    # 输入HTTP客户端、固定URL、JSON请求体和请求头；发送一次请求并检查Java的SUCCESS业务码，
    # 返回响应data部分的普通字典receipt。http来自应用启动时创建的httpx.AsyncClient。
    # uuid4是Python标准库生成的随机UUID；str转成JSON可传输的文本，用作本次操作编号。
    # get_secret_value是Pydantic SecretStr的方法，只在发请求时取出真实服务凭据，不要打印。
    receipt = await post_java(
        runtime["http"],
        url,
        {
            "runId": runtime["runId"],
            "grantId": runtime["grant"]["grantId"],
            "operationId": str(uuid4()),
            "expectedBasisHash": state["basisHash"],
            "arguments": {},
        },
        {
            "X-Service-Token": settings.ai_service_token.get_secret_value(),
            "X-Trace-Id": runtime["traceId"],
        },
        service="BUSINESS",
    )

    # 3、HTTP成功不代表事实可用：先检查完整性、时间和本轮依据，再核对工具范围与必要字段。
    # 两个函数各检查一件事，不在内部再调用其他业务辅助函数。
    facts = validate_tool_receipt(receipt, state)
    check_fact_scope(name, facts, runtime["caseId"])

    # 4、只有检查通过的事实才分配E编号。来源和原值保留Java原样，不让模型编来源。
    registered = []
    evidence_ids = []
    for fact in facts:
        # fact是schemas/case_investigation.py定义的BusinessFact对象。
        # model_dump继承自Pydantic：无需输入参数，把已校验的属性转回普通字典item。
        # 此处转字典是为了追加本轮evidenceId，并让HTTP响应和模型消息可以序列化它。
        item = fact.model_dump()
        # f字符串拼接E前缀与下一个序号；E1等仅在当前调查内有效，不是数据库主键。
        item["evidenceId"] = f"E{len(state['evidence']) + 1}"
        item["observedAt"] = receipt["observedAt"]
        state["evidence"].append(item)  # 后面报告校验和页面展开都读取这一份来源。
        registered.append(item)
        evidence_ids.append(item["evidenceId"])
    state["basisHash"] = receipt["basisHash"]
    state["allowedActions"] = receipt["allowedSuggestedActions"]
    # result是本函数创建的对外工具结果，facts与页面evidence引用相同的已核验来源内容。
    result = {
        "facts": registered,
        "observedAt": receipt["observedAt"],
        "allowedSuggestedActions": receipt["allowedSuggestedActions"],
    }

    # 5、记录本次实际读取，页面能看见哪些工具真正执行过；内部凭据不写入日志或响应。
    state["toolResults"][name] = result
    # round是Python内置取整函数；秒差乘1000转成毫秒，供页面展示这次Java查询耗时。
    duration = round((monotonic() - started) * 1000)
    state["toolCalls"].append(
        {
            "toolName": name,
            "status": "SUCCEEDED",
            "observedAt": receipt["observedAt"],
            "durationMs": duration,
            "reused": False,
            "evidenceIds": evidence_ids,
        }
    )
    logger.info(
        "调查取证 runId=%s tool=%s facts=%s durationMs=%s",
        runtime["runId"],
        name,
        len(registered),
        duration,
    )
    return result


def validate_tool_receipt(receipt: dict, state: dict) -> list[BusinessFact]:
    """检查整份Java回执能否作为本轮证据，解析每条事实的固定结构。

    参数: receipt为Java成功回执；state含本轮依据摘要和允许动作。
    返回: 结构合格的事实列表；具体字段是否属于所请求工具，接着由check_fact_scope核对。
    """
    # 1、只接收约定的完整投影。截断响应和未知格式不能被解释成“没有其他问题”。
    if receipt.get("projectionVersion") != PROFILE or receipt.get("complete") is not True:
        raise AppError("FACT_RECEIPT_INVALID", "业务事实的版本或完整性不符合约定", 502)
    # dict.get是Python字典方法，字段不存在时返回None，方便给出业务错误而不是KeyError。
    basis = receipt.get("basisHash")
    if not isinstance(basis, str):
        raise AppError("FACT_RECEIPT_INVALID", "业务事实缺少合法的依据摘要", 502)
    # re.fullmatch来自Python正则标准库：整段文本必须是64位小写十六进制，匹配失败返回None。
    # 这里只查摘要格式；是否仍是同一轮事实，由下面与state中已保存的摘要比较。
    if not re.fullmatch(r"[0-9a-f]{64}", basis):
        raise AppError("FACT_RECEIPT_INVALID", "业务事实缺少合法的依据摘要", 502)
    if state["basisHash"] is not None and basis != state["basisHash"]:
        raise AppError("BASIS_CHANGED", "调查期间案件已变化，请重新调查当前进度", 409)

    # 2、读取时间要有时区，事实数量和结构必须完整。解析失败不能伪装成空查询结果。
    try:
        # observedAt是Java返回的ISO日期文本；replace把UTC标记Z写成+00:00偏移。
        # datetime.fromisoformat来自Python标准库，输入日期文本，返回datetime对象。
        observed_text = receipt["observedAt"].replace("Z", "+00:00")
        observed = datetime.fromisoformat(observed_text)
        # tzinfo为None表示日期没写时区；跨服务核对来源时间时不能猜它属于哪个时区。
        if observed.tzinfo is None:
            raise ValueError("缺少时区")
        raw = receipt["facts"]
        if not isinstance(raw, list):
            raise ValueError("事实数量无效")
        if not 1 <= len(raw) <= 400:
            raise ValueError("事实数量无效")
        facts = []
        for item in raw:
            # BusinessFact是本项目的数据约定；model_validate是Pydantic提供的类方法。
            # 输入一条Java事实字典，检查字段/类型后返回BusinessFact对象；失败抛ValidationError。
            # 例如sourceKey应为字符串；业务原值value允许不同类型，还要由报告校验判断其含义。
            facts.append(BusinessFact.model_validate(item))
    except (KeyError, TypeError, AttributeError, ValueError, ValidationError) as error:
        raise AppError("FACT_RECEIPT_INVALID", "业务事实或读取时间格式不完整", 502) from error

    # 3、当前调查不支持的必答项必须明示停止，不能略过这些事项后输出“已经查清”。
    if receipt.get("requiredObservations") != [] or receipt.get("blockerIds") != []:
        raise AppError("CASE_REQUIRES_REVIEW", "案件存在当前调查尚不支持的必答事项", 409)
    actions = receipt.get("allowedSuggestedActions")
    if not isinstance(actions, list):
        raise AppError("FACT_RECEIPT_INVALID", "案件缺少可验证的下一步动作", 502)
    if not actions:
        raise AppError("FACT_RECEIPT_INVALID", "案件缺少可验证的下一步动作", 502)
    for action in actions:
        if not isinstance(action, str) or not action:
            raise AppError("FACT_RECEIPT_INVALID", "允许动作包含空值或错误类型", 502)
    if state["allowedActions"] and actions != state["allowedActions"]:
        raise AppError("BASIS_CHANGED", "本轮读取的允许动作不一致，请重新调查", 409)
    return facts


def check_fact_scope(name: str, facts: list[BusinessFact], case_id: str) -> None:
    """检查字段属于当前工具、没有冲突，并具备回答问题所必需的信息。

    参数: name为固定工具名；facts为已解析的事实；case_id为本次获准案件编号。
    返回: 无；范围、来源或字段不符合约定时抛出异常。
    """
    # prefix是本项目约定的字段前缀；例如办理工具允许handling.stage，不允许case.caseId。
    prefix = {
        "load_case": "case.",
        "read_handling_progress": "handling.",
        "read_refund_progress": "refund.",
    }[name]
    # fields在本函数中收集“字段名 -> 原始值”；sources集合登记“来源+版本+字段”的唯一组合。
    fields = {}
    sources = set()
    for fact in facts:
        # 同一来源版本的同一个字段不能重复登记；否则模型可能把重复事实当作多份证明。
        # 小括号构造Python元组，作为集合元素一次比较三个值；同字段的新版本属于不同来源组合。
        source = (fact.sourceKey, fact.sourceVersion, fact.fieldPath)
        if source in sources:
            raise AppError("FACT_RECEIPT_INVALID", "事实来源重复", 502)
        sources.add(source)

        # 常规字段必须属于当前工具。办理历史可以多条，但不能覆盖单一当前办理字段。
        # startswith是Python字符串方法，判断字段名是否以指定前缀开头，结果是True/False。
        # is_history和is_refund_fact是本函数临时变量，用来明确两种被允许的例外字段。
        is_history = name == "read_handling_progress" and fact.fieldPath.startswith(
            "handlingRecord."
        )
        is_refund_fact = (
            name == "read_refund_progress"
            and fact.fieldPath in {"refundFact.externalRefundNo", "refundFact.succeededAt"}
            and fact.sourceKey.startswith("REFUND_FACT:")
        )
        if not (fact.fieldPath.startswith(prefix) or is_history or is_refund_fact):
            raise AppError("FACT_RECEIPT_INVALID", "事实字段或来源不属于当前工具", 502)
        if not is_history and fact.fieldPath in fields:
            raise AppError("FACT_RECEIPT_INVALID", "同一关键字段出现多份不明确的事实", 502)
        fields[fact.fieldPath] = fact.value

    # 必须区分缺字段与合法的NOT_CREATED。一个残缺的200响应不能支持任何缺失结论。
    # issubset是集合方法：检查“必需字段集合”是否全部存在于fields的字典键中，返回布尔值。
    # 这一步不要求只有这些字段，其他获准字段也可以一并返回。
    if not REQUIRED_FIELDS[name].issubset(fields):
        raise AppError("FACT_RECEIPT_INVALID", "查询成功但缺少必要业务字段", 502)
    if name == "load_case" and str(fields["case.caseId"]) != case_id:
        raise AppError("CASE_SCOPE_MISMATCH", "返回的事实不属于本次获准案件", 502)
