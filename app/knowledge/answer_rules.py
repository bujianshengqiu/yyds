"""模型先提出检索词，再提交案件事实和指引引文。程序逐句检查模型引用的文字。"""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.agents.case_report import CaseReport
from app.errors import AppError

# 文档可能以 Markdown 列表开头。千字长句经切分后分片首尾也可能正好落在句中。
END_MARKS = "。！？!?；;\n"
BULLET = r"[^\S\n]*(?:(?:[-+*]|\d+[.)])[^\S\n]*)?"


def sentence_start(text, position, *, edge=True):
    """参数: 原文、预期起点和本块是否从句首开始。返回: 引用是否保留了开头条件。"""
    prefix = text[:position]
    return bool(
        (edge and re.fullmatch(BULLET, prefix)) or re.search(f"[{END_MARKS}]{BULLET}\\Z", prefix)
    )


def sentence_end(text, position, *, edge=True):
    """参数: 原文、预期结束位置和本块是否到达句末。返回: 引用是否保留整句结尾。"""
    if position > 0 and text[position - 1] in END_MARKS:
        return True
    if position < len(text) and text[position] in END_MARKS:
        return True
    return edge and not text[position:].strip()


class KnowledgeQuery(BaseModel):
    """模型为资料检索提炼的问题；工具的公司、案件和文档范围由服务端提供。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    query: str = Field(min_length=1, max_length=500)

    @field_validator("query")
    @classmethod
    def no_customer_identifiers(cls, value):
        """参数: 提炼后的检索词。返回: 可用于查询向量的业务问题；个人标识不会发送至向量平台。"""
        query = value.strip()
        identifiers = (
            r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)",
            r"(?<!\d)\d{13,19}[Xx]?(?!\d)",
            r"[\w.%+-]+@[\w.-]+\.[A-Za-z]{2,}",
            r"(?:姓名|手机|电话|身份证|银行卡|支付流水|交易流水|订单号|详细地址|序列号|SN)\s*[:：=]\s*\S+",
        )
        if not query or any(re.search(pattern, query, re.I) for pattern in identifiers):
            raise ValueError("请输入不含客户身份、订单号或流水号的简短业务问题")
        return query


class Guidance(BaseModel):
    """客服可以怎样解释、对应哪条资料和哪句原文。文档标题和版本由服务端填写。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    adviceDraft: str = Field(min_length=1, max_length=200)
    evidenceId: str = Field(min_length=36, max_length=36)
    quote: str = Field(min_length=1, max_length=300)


class CaseKnowledgeResult(CaseReport):
    """沿用案件核查报告，增加资料充分性和必须经人工确认的指引。"""

    knowledgeStatus: Literal["SUPPORTED_DRAFT", "INSUFFICIENT", "CONFLICT"]
    guidance: list[Guidance] = Field(max_length=4)
    knowledgeMissingReason: str = Field(default="", max_length=300)


def merge_retrievals(receipts, config=None):
    """合并多轮检索：先去重，再优先保留命中，最后保留能放下的补充片段。

    参数: receipts是每轮真实回执，matchedChunks记录命中编号；config是累计上下文限额。
    返回: 合并后的回执。facts可以有原文而contextLimited仍为True，表示证据只是局部。
    不传config时用于历史原文查看，返回取证全集，不能把它当作无限额的模型上下文。
    """
    if not receipts:
        return None

    # 1、同一证据号只能对应同一份原文。命中/邻片角色只放回执，不修改证据身份。
    first = receipts[0]
    facts = {}
    matched_order = {}
    limited = False
    for receipt in receipts:
        if receipt.get("complete") is not True or any(
            receipt.get(key) != first.get(key) for key in ("basisHash", "knowledgeScopeHash")
        ):
            raise AppError("KNOWLEDGE_SCOPE_CHANGED", "多轮检索不属于同一份调查依据", 409)
        limited = (
            limited
            or bool(receipt.get("contextLimited"))
            or receipt["retrievalStatus"] == "CONTEXT_INSUFFICIENT"
        )
        for fact in receipt["facts"]:
            evidence_id = fact["evidenceId"]
            previous = facts.get(evidence_id)
            if previous is not None and previous != fact:
                # 已保存的历史回执可能没有小节总片数。只允许补充这个派生字段，
                # 正文、编号、位置等仍逐项一致；两边都有总数时也必须一致。
                previous_ref = dict(previous["reference"])
                current_ref = dict(fact["reference"])
                previous_count = previous_ref.pop("sectionChunkCount", None)
                current_count = current_ref.pop("sectionChunkCount", None)
                if {**previous, "reference": previous_ref} != {
                    **fact,
                    "reference": current_ref,
                } or (
                    previous_count is not None
                    and current_count is not None
                    and previous_count != current_count
                ):
                    raise AppError(
                        "KNOWLEDGE_REFERENCE_CHANGED", "同一知识证据的原文或出处发生变化", 409
                    )
                if current_count is None:
                    fact = previous  # 后遇到旧回执时，不丢掉已经核对过的总片数。
            facts[evidence_id] = fact
        for match in receipt.get("matchedChunks", []):
            key = (match["buildId"], match["chunkId"])
            if key not in matched_order:
                matched_order[key] = len(matched_order)

    # 2、先安排每轮的真正命中，再安排补充块。老回执没有matchedChunks时沿用原文顺序。
    all_facts = list(facts.values())
    matched_facts, extra_facts = [], []
    for fact in all_facts:
        ref = fact["reference"]
        if (ref["buildId"], ref.get("chunkId")) in matched_order:
            matched_facts.append(fact)
        else:
            extra_facts.append(fact)
    matched_facts.sort(
        key=lambda fact: matched_order[(fact["reference"]["buildId"], fact["reference"]["chunkId"])]
    )
    selected_ids = set(facts)
    if config is not None:
        import tiktoken

        encoder = tiktoken.get_encoding(config["tokenizer"])
        selected_ids, used_tokens = set(), 0
        for fact in matched_facts + extra_facts:
            ref = fact["reference"]
            text = f"{ref['title']}\n{ref['headingPath']}\n{fact['value']}"
            tokens = len(encoder.encode_ordinary(text))
            if (
                len(selected_ids) >= config["maxContextChunks"]
                or used_tokens + tokens > config["maxContextTokens"]
            ):
                # 超限只跳过当前片段；后面可能还有能放下的短片段。
                limited = True
                continue
            selected_ids.add(fact["evidenceId"])
            used_tokens += tokens

    # 3、选择按相关性，展示仍保留原文顺序；不截短value，原引用的编号、位置和句界保持有效。
    selected = [fact for fact in all_facts if fact["evidenceId"] in selected_ids]
    sections = {}
    for fact in selected:
        ref = fact["reference"]
        key = (ref["buildId"], ref.get("sectionNo", ref["headingPath"]))
        sections.setdefault(key, []).append(fact)
    for section in sections.values():
        expected_count = section[0]["reference"].get("sectionChunkCount")
        if expected_count is not None and len(section) < expected_count:
            limited = True

    # 4、FOUND只表示有相关原文；contextLimited单独说明是否存在已知缺口。
    # 后一轮命中不会自动抹去前一轮的缺口；没有核实补全前，报告只能给出有边界的说明。
    status = "FOUND" if selected else receipts[-1]["retrievalStatus"]
    if limited and not selected:
        status = "CONTEXT_INSUFFICIENT"
    return {
        **receipts[-1],
        "facts": selected,
        "matchedChunks": [{"buildId": key[0], "chunkId": key[1]} for key in matched_order],
        "retrievalStatus": status,
        "contextLimited": limited,
        "retrievalCount": len(receipts),
    }


def verify_guidance(draft, receipt, scope):
    """参数: 模型候选、查到的原文和冻结清单。返回: 页面可点击的引文及待复核的答复。"""
    # 1、先核对本案许可。局部原文可以展示和引用，但不能把有片段误说成已核对全部规则。
    if (
        receipt.get("complete") is not True
        or receipt.get("basisHash") != scope["basisHash"]
        or receipt.get("knowledgeScopeHash") != scope["knowledgeScopeHash"]
    ):
        raise AppError("KNOWLEDGE_SCOPE_CHANGED", "知识回执不属于本次调查的依据", 409)
    status = draft.knowledgeStatus
    if receipt.get("contextLimited") and status != "INSUFFICIENT":
        raise AppError(
            "KNOWLEDGE_CONTEXT_LIMIT",
            "仅取得部分相关原文，可以引用已核实内容，但必须说明完整条件和例外尚未核对",
            422,
        )
    if receipt["retrievalStatus"] != "FOUND" and status != "INSUFFICIENT":
        raise AppError("KNOWLEDGE_INSUFFICIENT", "资料不足时无法发布有依据的解释", 422)
    facts = {fact["evidenceId"]: fact for fact in receipt["facts"]}
    citations = []
    seen = set()
    for item in draft.guidance:
        # 2. 例如“未受理前不得寄件”，只抄“得寄件”会倒置原意。要求逐字匹配，且两端确实是句界。
        fact = facts.get(item.evidenceId)
        if (
            not fact
            or fact["sourceKind"] != "KNOWLEDGE_CHUNK"
            or "CASE_GUIDANCE" not in fact["allowedUsages"]
        ):
            raise AppError("UNKNOWN_KNOWLEDGE_EVIDENCE", "引用不属于本人这次取到的指引", 422)
        if not complete_quote(fact, item.quote):
            raise AppError("KNOWLEDGE_QUOTE_INVALID", "请保留资料原句及其前提、例外与否定", 422)
        pair = (item.evidenceId, item.quote)
        if pair in seen:
            raise AppError("DUPLICATE_KNOWLEDGE_QUOTE", "引用重复，无法作为两条不同的说明", 422)
        seen.add(pair)
        # 3. 行号和版本从已验证的服务端证据填充，模型没有自行填写链接或文档版本的入口。
        citations.append(
            {
                **fact["reference"],
                "evidenceId": item.evidenceId,
                "quote": item.quote,
                "currentValidity": "VALID",
            }
        )
    if status == "SUPPORTED_DRAFT" and not citations:
        raise AppError("KNOWLEDGE_SUPPORT_REQUIRED", "有依据的解释需要至少一条引文", 422)
    if status == "CONFLICT" and len({item["quote"] for item in citations}) < 2:
        raise AppError(
            "KNOWLEDGE_CONFLICT_REFERENCES_REQUIRED",
            "请具体指出构成冲突的两处说法",
            422,
        )
    # 4、INSUFFICIENT也允许上面已校验的guidance和citations，不把局部原文全部丢掉。
    # 缺口必须单独说明；资料不全时不能借一条原句推导退款资格或“没有其他例外”。
    gap = None
    if status == "INSUFFICIENT":
        code = receipt["retrievalStatus"]
        if receipt.get("contextLimited"):
            code = "CONTEXT_INSUFFICIENT"
        elif code == "FOUND":
            code = "ANSWER_NOT_COVERED"
        reasons = {
            "NO_AUTHORIZED_DOCUMENT": "本案当前没有获准使用的已发布知识资料。",
            "NO_RELEVANT_EVIDENCE": "已检索的资料未返回相关原文。",
            "CONTEXT_INSUFFICIENT": "本次仅取得部分相关原文，完整条件及例外仍需补查或人工核对。",
        }
        reason = draft.knowledgeMissingReason.strip() or reasons.get(code, "")
        if not reason:
            raise AppError("KNOWLEDGE_GAP_REQUIRED", "资料不足时请具体说明还缺什么依据", 422)
        gap = {"code": code, "detail": reason}
    return {
        "knowledgeStatus": status,
        "guidance": [item.model_dump() for item in draft.guidance],
        "citations": citations,
        "knowledgeGap": gap,
    }


def complete_quote(fact, quote):
    """参数: 带句界标志的真实资料以及模型引用。返回: 至少有一处原样、完整地包含引文。"""
    if not quote.strip():
        return False
    text = fact["value"]
    position = text.find(quote)
    while position >= 0:
        if sentence_start(text, position, edge=not fact["startsMidSentence"]) and sentence_end(
            text, position + len(quote), edge=not fact["endsMidSentence"]
        ):
            return True
        position = text.find(quote, position + 1)
    return False
