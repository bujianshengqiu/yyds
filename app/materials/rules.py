"""视觉只抄录，普通规则负责比较；所有候选与未知标记都留给人工核对。"""

import json
from copy import deepcopy
from uuid import NAMESPACE_URL, uuid5

from app.errors import AppError
from app.knowledge.settings import strict_json

FIELDS = ("modelCode", "serialNumber")


def validate_candidates(content, page, fields=FIELDS):
    """参数: 模型原始JSON、服务端固定页、允许识读的字段（默认型号和SN）。
    返回: 全部候选及缺失标记；材料号、页码和摘要只能由程序填写。
    """
    if not isinstance(content, str) or len(content) > 16000:
        raise AppError("VISION_OUTPUT_INVALID", "视觉结果必须为有限长度的 JSON 文本", 422)
    try:
        result = strict_json(content.encode())
    except (ValueError, TypeError) as exc:
        raise AppError("VISION_OUTPUT_INVALID", "视觉结果不是完整且字段唯一的 JSON", 422) from exc
    if (
        not isinstance(result, dict)
        or set(result) != {"fields"}
        or not isinstance(result["fields"], list)
    ):
        raise AppError("VISION_OUTPUT_INVALID", "视觉结果只能包含 fields 列表", 422)
    groups, candidates = set(), []
    for group in result["fields"]:
        # 1. 两字段各有一个组。看不清或未发现也必须显式给出，不能只提交成功的部分。
        if not isinstance(group, dict) or set(group) != {"field", "legibility", "items"}:
            raise AppError("VISION_OUTPUT_INVALID", "字段组必须完整且不能自行添加来源", 422)
        field, legibility, items = group["field"], group["legibility"], group["items"]
        if (
            field not in fields
            or field in groups
            or legibility not in ("READABLE", "UNCLEAR", "NOT_PRESENT")
        ):
            raise AppError("VISION_OUTPUT_INVALID", "字段或可读状态不合法、重复", 422)
        if not isinstance(items, list) or len(items) > 8:
            raise AppError("CANDIDATE_LIMIT", "每字段每页最多八个候选，超限不能截断", 422)
        if (legibility == "READABLE" and not items) or (legibility == "NOT_PRESENT" and items):
            raise AppError("VISION_OUTPUT_INVALID", "可读状态与候选数不一致", 422)
        groups.add(field)
        seen = set()
        for item in items or [{"value": None, "quote": "", "bbox": None}]:
            if not isinstance(item, dict) or set(item) != {"value", "quote", "bbox"}:
                raise AppError("CANDIDATE_INVALID", "候选只能包含原值、抄录原话与定位框", 422)
            value, quote, box = item["value"], item["quote"], item["bbox"]
            if items and (
                not isinstance(value, str)
                or not 1 <= len(value.strip()) <= 128
                or not isinstance(quote, str)
                or not 1 <= len(quote) <= 500
                or value not in quote
            ):
                raise AppError("CANDIDATE_INVALID", "候选值必须完整出现在抄录原话中", 422)
            if items and (
                not isinstance(box, list)
                or len(box) != 4
                or any(type(x) is not int or not 0 <= x <= 1000 for x in box)
                or box[0] >= box[2]
                or box[1] >= box[3]
            ):
                raise AppError("LOCATION_INVALID", "候选框必须是 0 至 1000 的有效矩形", 422)
            signature = json.dumps([field, legibility, value, quote, box], ensure_ascii=False)
            if signature in seen:
                raise AppError(
                    "CANDIDATE_DUPLICATED", "同一页同一位置不能重复提交完全相同候选", 422
                )
            seen.add(signature)
            # 2. 模型不能声明材料号、页码或摘要。框只是模型建议位置，不是人工校准的 OCR 结果。
            candidates.append(
                {
                    "candidateId": str(uuid5(NAMESPACE_URL, page["pageId"] + signature)),
                    "field": field,
                    "value": value,
                    "quote": quote,
                    "bbox": box,
                    "legibility": legibility,
                    **{
                        key: page[key]
                        for key in ("materialId", "sourceHash", "pageId", "pageNo", "pageHash")
                    },
                    "locationStatus": "MODEL_CANDIDATE" if box else "UNLOCATED",
                }
            )
    if groups != set(fields):
        raise AppError("VISION_OUTPUT_INVALID", "每页必须给出全部约定字段的可读状态", 422)
    return candidates


def compare_fields(candidates, expected):
    """参数: 全页候选、已核唯一交付或明确缺失状态。返回: 两字段的确定性比较，保留全部候选来源。"""
    if expected.get("status") not in ("AVAILABLE", "UNAVAILABLE", "AMBIGUOUS"):
        raise AppError("DELIVERY_INVALID", "可信交付没有明确给出可比较状态", 502)
    refs = expected.get("sourceRefs")
    if not isinstance(refs, list):
        raise AppError("DELIVERY_INVALID", "可信交付必须保留来源清单", 502)
    if expected["status"] == "AVAILABLE" and (
        not refs
        or any(
            not isinstance(expected.get(field), str) or not expected[field].strip()
            for field in FIELDS
        )
    ):
        raise AppError("DELIVERY_INVALID", "可用交付必须具有药品编码、生产批号和原始来源", 502)
    comparisons = []
    for field in FIELDS:
        # 只去首尾空白并统一大小写，不把 O/0 或 I/1 改成看起来更匹配的字符。
        rows = [candidate for candidate in candidates if candidate["field"] == field]
        values = sorted({row["value"].strip().upper() for row in rows if row["value"] is not None})
        unclear = any(row["legibility"] == "UNCLEAR" for row in rows)
        wanted = expected.get(field) if expected["status"] == "AVAILABLE" else None
        if expected["status"] == "AMBIGUOUS" or len(values) > 1:
            status, reason = "AMBIGUOUS", "存在多个交付或材料候选，不能挑一个匹配值代替全部证据。"
        elif expected["status"] != "AVAILABLE" or not values or unclear:
            status, reason = (
                "UNDETERMINED",
                "交付不可用、字段未找到或仍有看不清区域，暂不能判断一致。",
            )
        elif values[0] == wanted.strip().upper():
            status, reason = "MATCH", "可读候选与可信交付相符，仍需人工复核。"
        else:
            status, reason = "MISMATCH", "可读候选与可信交付不同，请核对原件及关联药品。"
        comparisons.append(
            {
                "field": field,
                "status": status,
                "observedValues": values,
                "expectedValue": wanted,
                "candidateIds": [row["candidateId"] for row in rows],
                "sourceRefs": deepcopy(refs),
                "reason": reason,
            }
        )
    return comparisons
