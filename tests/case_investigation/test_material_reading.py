"""材料规则验收：可追溯不等于内容正确，日期覆盖不等于退款到账。"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage

from app.errors import AppError
from app.materials.investigation_reading import (
    compare_coverage,
    compare_material,
    parse_visible_date,
    read_page,
)
from app.materials.rules import validate_candidates

PAGE = {
    "materialId": "101",
    "sourceHash": "a" * 64,
    "pageId": "page-1",
    "pageNo": 1,
    "pageHash": "b" * 64,
}
REFUND = {
    "status": "AVAILABLE",
    "requestedAt": "2026-11-28T03:00:00Z",
    "sourceRefs": [
        {"sourceKey": "SIMPLE_HANDLING:5", "fieldPath": "refund.requestedAt", "sourceVersion": "4"}
    ],
}


def date_rows(start="2026-11-01", end="2026-11-27"):
    """参数: 同页起止日期。返回: 最小可追溯候选；不传入资金状态。"""
    return [
        {"candidateId": str(i), "field": field, "value": value, "legibility": "READABLE"}
        for i, (field, value) in enumerate(
            zip(("coverageStart", "coverageEnd"), (start, end), strict=True)
        )
    ]


@pytest.mark.parametrize(
    "start,end,status",
    [
        ("2026-11-01", "2026-11-27", "OUTDATED"),
        ("2026-11-01", "2026-11-28", "PERIOD_COVERS_REQUEST"),
        ("2026-11-29", "2026-11-30", "INCOMPLETE_PERIOD"),
        ("2026-11-30", "2026-11-01", "AMBIGUOUS"),
        ("11/01", "11/28", "UNDETERMINED"),
        ("2026-11-01 12:00", "2026-11-28 14:00", "UNDETERMINED"),
    ],
)
def test_date_coverage_is_not_money_conclusion(start, end, status):
    """参数: 不同日期组合。返回: 无；各自给出覆盖结果，永远不生产资金成功结论。"""
    result = compare_coverage(date_rows(start, end), REFUND)
    assert result["status"] == status
    assert "实际资金状态只认业务及渠道" in result["limitation"]
    assert result["sourceRefs"] == REFUND["sourceRefs"]


def test_timezone_and_ambiguous_candidates():
    """参数: 无。返回: 无；UTC跨日转北京时间，多个候选不被择优合并。"""
    reference = {**REFUND, "requestedAt": "2026-11-27T17:00:00Z"}
    assert compare_coverage(date_rows(), reference)["status"] == "OUTDATED"
    rows = date_rows() + [
        {
            "candidateId": "3",
            "field": "coverageEnd",
            "value": "2026-11-29",
            "legibility": "READABLE",
        }
    ]
    assert compare_coverage(rows, reference)["status"] == "AMBIGUOUS"


def test_missing_and_unclear_stay_unknown():
    """参数: 无。返回: 无；缺少基准和看不清都不能比较为一致。"""
    rows = date_rows()
    rows[0]["legibility"] = "UNCLEAR"
    assert compare_coverage(rows, REFUND)["status"] == "UNDETERMINED"
    assert (
        compare_coverage(
            date_rows(), {"status": "UNAVAILABLE", "requestedAt": None, "sourceRefs": []}
        )["status"]
        == "UNDETERMINED"
    )


def test_date_parser_never_guesses_year():
    """参数: 无。返回: 无；接受明确年月日，不按今天补全缺失年份或非法日期。"""
    assert str(parse_visible_date("2026年11月28日")) == "2026-11-28"
    assert str(parse_visible_date("2026/11/28")) == "2026-11-28"
    assert parse_visible_date("2026-02-30") is None
    assert parse_visible_date("11月28日") is None


def test_nameplate_o_and_zero_are_not_silently_fixed():
    """参数: 无。返回: 无；SN近似字符不做纠错，冲突必须留给人工查看。"""
    rows = [
        {"candidateId": "1", "field": "modelCode", "value": "W20", "legibility": "READABLE"},
        {"candidateId": "2", "field": "serialNumber", "value": "SN-O1", "legibility": "READABLE"},
    ]
    device = {
        "status": "AVAILABLE",
        "modelCode": "W20",
        "serialNumber": "SN-01",
        "sourceRefs": [{"sourceKey": "DEVICE:8"}],
    }
    comparisons = compare_material({"materialType": "NAMEPLATE"}, rows, {"device": device})
    assert [item["status"] for item in comparisons] == ["MATCH", "MISMATCH"]


def test_model_cannot_supply_its_own_page_or_source():
    """参数: 无。返回: 无；来源必须由受控页面补齐，模型不能自行指向另一页。"""
    content = {
        "fields": [
            {"field": field, "legibility": "NOT_PRESENT", "items": []}
            for field in ("coverageStart", "coverageEnd")
        ]
    }
    candidates = validate_candidates(json.dumps(content), PAGE, ("coverageStart", "coverageEnd"))
    assert all(row["sourceHash"] == PAGE["sourceHash"] and row["pageNo"] == 1 for row in candidates)
    content["pageNo"] = 8
    with pytest.raises(AppError, match="fields"):
        validate_candidates(json.dumps(content), PAGE, ("coverageStart", "coverageEnd"))


def test_vision_only_receives_one_page_not_expected_answer():
    """参数: 无。返回: 无；视觉请求只含固定页和字段规则，不含期望SN、业务时间或授权。"""
    seen = []

    class Vision:
        """测试模型只记录输入，用于检验视觉与可信基准的分离。"""

        async def ainvoke(self, messages, **options):
            """参数: 实际组装消息。返回: 两个明确缺失字段，不虚构可读内容。"""
            assert options["response_format"] == {"type": "json_object"}
            seen.extend(messages)
            return AIMessage(
                content=json.dumps(
                    {
                        "fields": [
                            {"field": field, "legibility": "NOT_PRESENT", "items": []}
                            for field in ("modelCode", "serialNumber")
                        ]
                    }
                )
            )

    runtime = {
        "settings": SimpleNamespace(vision_timeout_seconds=1),
        "visionModel": Vision(),
        "grant": "secret",
        "expectedSN": "DONT-SHOW-THIS",
    }
    result = asyncio.run(read_page(PAGE, b"png-test", "NAMEPLATE", runtime))
    assert len(result) == 2
    serialized = str([message.content for message in seen])
    assert "DONT-SHOW-THIS" not in serialized and "secret" not in serialized
    assert "data:image/png;base64," in serialized
