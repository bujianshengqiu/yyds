"""候选完整性与确定性比较；模型读错是测试注入，真实清晰图片可以确认同值。"""

import json
from copy import deepcopy

import pytest

from app.errors import AppError
from app.materials.files import render_material
from app.materials.rules import compare_fields, validate_candidates
from tests.test_day04_material_files import image_bytes, material


def vision_result(model="W20", serial="SN10", *, status="READABLE"):
    """参数: 两个可见值及批号可读状态。返回: 视觉模型约定的原始 JSON 对象。"""
    groups = []
    for field, value, legibility in (
        ("modelCode", model, "READABLE"),
        ("serialNumber", serial, status),
    ):
        items = (
            [{"value": value, "quote": "原话：" + value, "bbox": [10, 20, 300, 200]}]
            if value
            else []
        )
        groups.append({"field": field, "legibility": legibility, "items": items})
    return {"fields": groups}


def page_fixture():
    """参数: 无。返回: 正式渲染器产生的一页固定图，用于检查候选来源。"""
    raw = image_bytes()
    return render_material(raw, material(raw))[0]


def expected():
    """参数: 无。返回: 已核实且保留来源的唯一可信对照。"""
    return {
        "status": "AVAILABLE",
        "modelCode": "W20",
        "serialNumber": "SN10",
        "sourceRefs": [
            {
                "sourceKey": "DELIVERY:9",
                "sourceVersion": "v1",
                "fieldPath": "delivery.serialNo",
                "value": "SN10",
            }
        ],
    }


def test_candidate_source_and_position_are_attached_by_server():
    """参数: 无。返回: 候选保留原文与模型框，固定身份由页图决定且重放稳定。"""
    page = page_fixture()
    raw = json.dumps(vision_result())
    first = validate_candidates(raw, page)
    assert first == validate_candidates(raw, page)
    assert len(first) == 2
    for candidate in first:
        for key in ("materialId", "sourceHash", "pageId", "pageNo", "pageHash"):
            assert candidate[key] == page[key]
        assert candidate["locationStatus"] == "MODEL_CANDIDATE"
        assert candidate["value"] in candidate["quote"]


@pytest.mark.parametrize(
    "fault",
    ["missing", "duplicate", "forged", "box", "quote", "too_many", "unknown_items", "bad_status"],
)
def test_visual_contract_rejects_incomplete_or_forged_output(fault):
    """参数: 视觉格式错误。返回: 不补写、不截候选、不接收模型声称的来源或虚假定位。"""
    content = vision_result()
    group = content["fields"][1]
    if fault == "missing":
        content["fields"].pop()
    elif fault == "duplicate":
        content["fields"].append(deepcopy(group))
    elif fault == "forged":
        group["items"][0]["pageHash"] = "0" * 64
    elif fault == "box":
        group["items"][0]["bbox"] = [10, 20, True, 200]
    elif fault == "quote":
        group["items"][0]["quote"] = "无此值"
    elif fault == "too_many":
        group["items"] *= 9
    elif fault == "unknown_items":
        group["legibility"] = "NOT_PRESENT"
    else:
        group["legibility"] = []
    with pytest.raises(AppError):
        validate_candidates(json.dumps(content), page_fixture())


def test_duplicate_json_keys_cannot_hide_another_candidate_set():
    """参数: 无。返回: 同名 JSON 字段不能由后值覆盖前值。"""
    with pytest.raises(AppError):
        validate_candidates('{"fields":[],"fields":[]}', page_fixture())


@pytest.mark.parametrize("status", ["UNCLEAR", "NOT_PRESENT"])
def test_no_visible_value_keeps_an_explicit_unlocated_candidate(status):
    """参数: 未读清或未发现。返回: 未知行保留原页来源，不伪造值、原话或定位。"""
    candidates = validate_candidates(
        json.dumps(vision_result(serial=None, status=status)), page_fixture()
    )
    row = candidates[1]
    assert row["value"] is None and row["bbox"] is None and row["quote"] == ""
    assert row["locationStatus"] == "UNLOCATED"
    assert compare_fields(candidates, expected())[1]["status"] == "UNDETERMINED"


@pytest.mark.parametrize(
    "serial,status", [("SN10", "MATCH"), ("SN1O", "MISMATCH"), (" sn10 ", "MATCH")]
)
def test_only_case_and_outer_whitespace_are_normalized(serial, status):
    """参数: 可见 SN 与结果。返回: 大小写和首尾空白可统一，O/0 不会被自动纠错。"""
    candidates = validate_candidates(json.dumps(vision_result(serial=serial)), page_fixture())
    before = deepcopy(candidates)
    result = compare_fields(candidates, expected())
    assert result[1]["status"] == status and candidates == before


def test_matching_value_does_not_hide_second_serial_or_unclear_page():
    """参数: 无。返回: 全页多值优先判多义；有看不清区域则不能靠另一页匹配宣称通过。"""
    page = page_fixture()
    normal = validate_candidates(json.dumps(vision_result()), page)
    wrong = validate_candidates(
        json.dumps(vision_result(serial="SN99")), {**page, "pageId": "second"}
    )
    result = compare_fields(normal + wrong, expected())[1]
    assert result["status"] == "AMBIGUOUS" and result["observedValues"] == ["SN10", "SN99"]
    assert len(result["candidateIds"]) == 2
    unclear = validate_candidates(json.dumps(vision_result(serial=None, status="UNCLEAR")), page)
    assert compare_fields(normal + unclear, expected())[1]["status"] == "UNDETERMINED"


@pytest.mark.parametrize(
    "status,result", [("UNAVAILABLE", "UNDETERMINED"), ("AMBIGUOUS", "AMBIGUOUS")]
)
def test_unavailable_reference_is_not_replaced_by_model_guess(status, result):
    """参数: 可信交付状态和预期结果。返回: 无唯一交付时不让视觉候选充当标准答案。"""
    candidates = validate_candidates(json.dumps(vision_result()), page_fixture())
    comparison = compare_fields(candidates, {"status": status, "sourceRefs": []})
    assert {item["status"] for item in comparison} == {result}
    assert all(item["expectedValue"] is None for item in comparison)
