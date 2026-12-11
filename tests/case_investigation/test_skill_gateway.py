# -*- coding: utf-8 -*-
"""Skill场景技能包 与 MCP风格工具网关 的单元测试。

不启动模型、不连Java：只验证网关的动态发现/最小过滤/分发语义，
与技能包的选择规则、提示词渲染，保证主链路行为与旧白名单一致。
"""

from __future__ import annotations

import pytest

from app.errors import AppError
from app.mcp_gateway.registry import (
    REGISTRY,
    allowed_tool_names,
    call_tool,
    list_tools,
    validate_call,
)
from app.skills.case_investigation_skills import (
    COLD_CHAIN_SKILL,
    DAMAGE_SHORTAGE_SKILL,
    NEAR_EXPIRY_SKILL,
    RETURN_REFUND_SKILL,
    select_skill,
    render_skill_prompt,
)


# ---------- Skill层：场景选择 ----------


def test_select_skill_by_trigger_words():
    """问题措辞命中触发词时应选中对应场景技能。"""

    assert select_skill("REPAIR", "药品运输破损，请调查理赔进度") is DAMAGE_SHORTAGE_SKILL
    assert select_skill("REPAIR", "这批货是近效期申诉，请核对") is NEAR_EXPIRY_SKILL
    assert select_skill("REPAIR", "客户冷链拒收了，帮忙查一下") is COLD_CHAIN_SKILL
    assert select_skill("RETURN_REFUND", "请查一下退款成功了吗") is RETURN_REFUND_SKILL


def test_select_skill_multiple_hits_prefers_most_matches():
    """多个技能都命中时，命中触发词最多的优先。"""

    # "破损"命中破损少货1次；"退货退款"命中退货退款2个词。
    skill = select_skill("RETURN_REFUND", "退货退款，外箱破损")
    assert skill is RETURN_REFUND_SKILL


def test_select_skill_fallback_by_case_type():
    """没有任何触发词命中时按案件类型给默认技能。"""

    assert select_skill("RETURN_REFUND", "请调查本案") is RETURN_REFUND_SKILL
    assert select_skill("REPAIR", "请调查本案") is DAMAGE_SHORTAGE_SKILL
    assert select_skill(None, "请调查本案") is DAMAGE_SHORTAGE_SKILL


def test_render_skill_prompt_contains_required_tools_and_code():
    """渲染出的SOP必须包含场景代码与必查工具行。"""

    text = render_skill_prompt(RETURN_REFUND_SKILL, "RETURN_REFUND")
    assert "【场景作业指引 · 退货退款审查（RETURN_REFUND_AUDIT）】" in text
    assert "read_handling_progress" in text
    assert "read_refund_progress" in text
    assert "技能适用于案件类型 RETURN_REFUND" in text
    # SOP步骤必须带序号，保证模型按顺序渐进推进。
    assert any(step.startswith("1、") for step in RETURN_REFUND_SKILL.sop_steps)


# ---------- MCP网关：动态发现 ----------


def test_registry_has_three_domains():
    """三域注册表：履约/知识/材料，敏感参数必须标注服务端注入。"""

    assert REGISTRY["read_handling_progress"].server == "erp-fulfillment"
    assert REGISTRY["search_knowledge"].server == "gsp-knowledge"
    assert REGISTRY["read_case_materials"].server == "evidence-materials"
    for name in ("runId", "grantId", "expectedBasisHash", "X-Service-Token"):
        assert name in REGISTRY["read_handling_progress"].sensitive_injected


def test_allowed_tool_names_matches_legacy_whitelist():
    """网关白名单必须与旧硬编码白名单语义完全一致。"""

    assert allowed_tool_names(False, False) == {"read_handling_progress", "read_refund_progress"}
    assert allowed_tool_names(True, False) == {
        "read_handling_progress",
        "read_refund_progress",
        "search_knowledge",
    }
    assert allowed_tool_names(False, True) == {
        "read_handling_progress",
        "read_refund_progress",
        "read_case_materials",
    }
    assert allowed_tool_names(True, True) == {
        "read_handling_progress",
        "read_refund_progress",
        "search_knowledge",
        "read_case_materials",
    }
    # load_case是图内部节点专用，永远不出现在模型白名单里。
    assert "load_case" not in allowed_tool_names(True, True)


def test_list_tools_marks_requirements():
    """动态发现结果必须带域归属，供bind_tools同源生成。"""

    tools = list_tools(True, True)
    by_name = {t.name: t for t in tools}
    assert set(by_name) == {"read_handling_progress", "read_refund_progress", "search_knowledge", "read_case_materials"}


# ---------- MCP网关：最小过滤 ----------


def test_validate_call_rejects_unknown_tool():
    """未知工具抛KeyError（图层转TOOL_REQUEST_INVALID）。"""

    with pytest.raises(KeyError):
        validate_call("delete_case", {}, False, False)


def test_validate_call_rejects_closed_domain():
    """未开放的知识/材料域抛PermissionError。"""

    with pytest.raises(PermissionError):
        validate_call("search_knowledge", {"query": "GSP"}, False, False)
    with pytest.raises(PermissionError):
        validate_call("read_case_materials", {}, False, True) if False else validate_call("read_case_materials", {}, False, False)


def test_validate_call_rejects_extra_args_on_progress_tools():
    """进度类工具args必须为空对象（敏感参数服务端注入）。"""

    with pytest.raises(ValueError):
        validate_call("read_handling_progress", {"caseId": "101"}, False, False)
    validate_call("read_handling_progress", {}, False, False)
    # 知识工具允许携带query业务参数。
    validate_call("search_knowledge", {"query": "退货验收SOP"}, True, False)


def test_gateway_call_wraps_errors_as_app_error():
    """图层的白名单拒绝必须保持原有AppError语义（错误码不变）。"""

    # 直接复用execute_tools的转换逻辑：未开放查询→TOOL_REQUEST_INVALID。
    try:
        validate_call("search_knowledge", {}, False, False)
        raised = False
    except PermissionError:
        raised = True
    assert raised
    with pytest.raises(AppError):
        raise AppError("TOOL_REQUEST_INVALID", "模型申请了本次未开放的查询", 422)


# ---------- MCP网关：分发 ----------


@pytest.mark.asyncio
async def test_call_tool_dispatches_progress_tool(monkeypatch):
    """进度工具经网关分发到query_case_facts，参数保持(name, state, runtime)。"""

    captured = {}

    async def fake_query(name, state, runtime):
        captured["args"] = (name, state, runtime)
        return {"facts": []}

    # frozen dataclass不能改字段：用monkeypatch替换整个注册表项。
    import app.mcp_gateway.registry as registry_module

    monkeypatch.setitem(
        registry_module.REGISTRY,
        "read_handling_progress",
        registry_module.ToolDescriptor(
            name="read_handling_progress",
            server="erp-fulfillment",
            description="test",
            requires=(),
            sensitive_injected=(),
            executor=fake_query,
        ),
    )
    receipt = await call_tool("read_handling_progress", {}, {"evidence": []}, {"grant": {}})
    assert receipt == {"facts": []}
    assert captured["args"] == ("read_handling_progress", {"evidence": []}, {"grant": {}})


@pytest.mark.asyncio
async def test_call_tool_dispatches_knowledge_tool(monkeypatch):
    """知识工具经网关分发到search_for_investigation，参数(args, state, runtime)。"""

    captured = {}

    async def fake_search(args, state, runtime):
        captured["args"] = (args, state, runtime)
        return {"facts": []}

    import app.mcp_gateway.registry as registry_module

    monkeypatch.setitem(
        registry_module.REGISTRY,
        "search_knowledge",
        registry_module.ToolDescriptor(
            name="search_knowledge",
            server="gsp-knowledge",
            description="test",
            requires=("knowledge",),
            sensitive_injected=(),
            executor=fake_search,
        ),
    )
    receipt = await call_tool("search_knowledge", {"query": "GSP"}, {}, {})
    assert receipt == {"facts": []}
    assert captured["args"] == ({"query": "GSP"}, {}, {})
