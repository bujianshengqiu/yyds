"""直接读取标准页并比较候选：模型抄原文，程序比较，人工核实位置和业务意义。"""

import asyncio
import base64
import re
from datetime import datetime, timedelta, timezone

from langchain_core.messages import (
    HumanMessage,
    SystemMessage,
    messages_from_dict,
    messages_to_dict,
)
from openai import APIError

from app.errors import AppError
from app.jobs.store import fingerprint
from app.materials.rules import compare_fields, validate_candidates
from app.prompts.material_investigation import material_reading_prompt

DATE_FIELDS = ("coverageStart", "coverageEnd")


async def read_page(
    page: dict, png: bytes, material_type: str, runtime: dict, *, call_stats: dict | None = None
) -> list[dict]:
    """参数: Java固定标准页、同页PNG、材料类型与视觉连接。返回: 带来源的全部字段候选。

    call_stats是调用方创建的本次材料执行计数，分别记录实际外发和账本回放；不表示费用。
    视觉模型不接收可信SN和退款申请时间，避免拿标准答案去补出图片里没有的字。
    """
    # 1、把已经过来源校验的页图作为Base64传给模型；不让模型自行下载任意URL。
    messages = [
        SystemMessage(content=material_reading_prompt(material_type)),
        HumanMessage(
            content=[
                {"type": "text", "text": "请按规则抄录这一页。"},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": "data:image/png;base64," + base64.b64encode(png).decode("ascii")
                    },
                },
            ]
        ),
    ]
    # 2、每页只发一次请求。超时后不知道平台是否已经处理，不在本轮自动重发收费调用。
    # 与API共用明确的本地调试开关，避免总时限已放宽、单页仍在断点期间提前结束。
    timeout_seconds = (
        runtime.get("debugTimeoutSeconds") or runtime["settings"].vision_timeout_seconds
    )
    try:
        async with asyncio.timeout(timeout_seconds):
            # 百炼JSON模式约束输出为JSON；具体fields数组、字段与来源仍由下面程序逐项校验。
            # runtime["visionModel"]是启动时创建的视觉客户端；模型名来自QH_VISION_MODEL。
            # 视觉专用Key未配置时只共用聊天Key，不能因此把文本模型当作视觉模型。
            store = runtime.get("jobStore")
            call_key = f"vision:{page['materialId']}:{page['pageNo']}"
            saved = None
            if store is not None:
                # messages_to_dict来自LangChain，将包含本页PNG和Prompt的消息变成可计算摘要的JSON。
                # 同一任务、同一材料页、相同输入才可以回放；DISPATCHED未确认时直接停止。
                saved = await store.before_call(
                    runtime["jobRow"], call_key, "VISION", fingerprint(messages_to_dict(messages))
                )
            if saved is not None:
                response = messages_from_dict(saved)[0]
                if call_stats is not None:
                    call_stats["replayed"] += 1
            else:
                if call_stats is not None:
                    call_stats["sent"] += 1
                response = await runtime["visionModel"].ainvoke(
                    messages, response_format={"type": "json_object"}
                )
                if store is not None:
                    # 收到确定响应后先加密入账，再解析候选；此后中断仍可回放，不再次付费发送。
                    await store.confirm_call(
                        runtime["jobRow"], call_key, messages_to_dict([response])
                    )
    except TimeoutError as error:
        raise AppError("VISION_TIMEOUT", "材料模型响应超时，本次未发布识读结果", 504) from error
    except APIError as error:
        raise AppError(
            "VISION_UNAVAILABLE", "材料模型暂时不可用，请核对视觉模型配置", 503
        ) from error
    # 3、合法JSON也不一定是可靠材料：检查字段、候选、原句和框；来源由服务端补齐。
    fields = ("modelCode", "serialNumber") if material_type == "NAMEPLATE" else DATE_FIELDS
    return validate_candidates(response.content, page, fields)


def compare_material(material: dict, candidates: list[dict], reference: dict) -> list[dict]:
    """参数: 一份固定材料、该材料全部页的候选、Java可信参考。返回: 程序比较结果。

    每份材料独立比较，不能用另一份材料的日期拼成一段不存在的查询范围。
    """
    if material["materialType"] == "NAMEPLATE":
        return compare_fields(candidates, reference["device"])
    return [compare_coverage(candidates, reference["refund"])]


def parse_visible_date(value: str | None):
    """参数: 页面原样抄录日期。返回: 明确到年月日的日期；缺年份或不支持的格式返回None。

    不推测11/28属于哪一年，也不按当前年份补全；含时分秒的范围暂交人工比较。
    """
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"\s*(\d{4})(?:-|/|年)(\d{1,2})(?:-|/|月)(\d{1,2})日?\s*", value)
    if not match:
        return None
    try:
        return datetime(*(int(part) for part in match.groups())).date()
    except ValueError:
        return None


def compare_coverage(candidates: list[dict], refund: dict) -> dict:
    """参数: 同一材料全部日期候选、可信原退款申请时间及其来源。返回: 日期覆盖核对。

    时间范围覆盖只证明“截图筛选时段覆盖了申请日期”，从来不证明资金到账或未到账。
    """
    # 1、同时检查起止日期，保留重复页的来源；不同的可读日期不能擅自择优。
    values = {
        field: sorted(
            {
                row["value"]
                for row in candidates
                if row["field"] == field and row["value"] is not None
            }
        )
        for field in DATE_FIELDS
    }
    unclear = any(row["legibility"] == "UNCLEAR" for row in candidates)
    status = "UNDETERMINED"
    reason = "日期范围未明确、看不清或缺少可信退款申请时间，需要补充材料。"
    start = end = None
    if any(len(rows) > 1 for rows in values.values()):
        status, reason = "AMBIGUOUS", "材料出现多组不同日期范围，不能选一组代替全部页面。"
    elif all(len(rows) == 1 for rows in values.values()) and not unclear:
        start = parse_visible_date(values["coverageStart"][0])
        end = parse_visible_date(values["coverageEnd"][0])
        if start and end and start > end:
            status, reason = "AMBIGUOUS", "起始日期晚于截止日期，请核对模型候选和原页。"
        elif start and end and refund["status"] == "AVAILABLE":
            # 2、系统时间带时区，统一转为本业务的北京时间，再与页面的日期粒度比较。
            requested = datetime.fromisoformat(refund["requestedAt"].replace("Z", "+00:00"))
            if requested.tzinfo is None:
                raise AppError("MATERIAL_REFERENCE_INVALID", "退款申请时间缺少时区", 502)
            request_date = requested.astimezone(timezone(timedelta(hours=8))).date()
            if end < request_date:
                status, reason = (
                    "OUTDATED",
                    "截图截止日期早于退款申请日期，不能说明申请后的交易情况。",
                )
            elif start > request_date:
                status, reason = "INCOMPLETE_PERIOD", "截图从退款申请日期之后开始，遗漏了较早时段。"
            else:
                status, reason = (
                    "PERIOD_COVERS_REQUEST",
                    ("截图筛选日期范围覆盖退款申请日期；这仍不能证明退款到账或未到账。"),
                )
    # 3、结果由普通程序生成，不让聊天模型改写成资金结论；全部候选仍能点回原页。
    return {
        "field": "statementCoverage",
        "status": status,
        "reason": reason,
        "observedValues": values,
        "expectedValue": refund.get("requestedAt"),
        "candidateIds": [row["candidateId"] for row in candidates],
        "sourceRefs": refund["sourceRefs"],
        "limitation": "页面抄录和日期对照均需人工核对；实际资金状态只认业务及渠道退款记录。",
    }
