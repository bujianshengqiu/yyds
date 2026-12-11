# -*- coding: utf-8 -*-
"""医药B2B售后场景技能包（Skill层）。

每个Skill描述一类售后场景的"标准作业程序"（SOP）：
模型按SOP决定查什么、按什么顺序查、允许下什么结论。
Skill是纯Python数据，不引入新框架；由调查图在load_case节点按
案件类型+用户问题动态选中后渐进式拼进系统提示词。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class SkillSpec:
    """一个售后场景技能包的完整定义。

    字段含义：
    code: 场景代码，出现在系统提示词里，便于日志定位。
    title: 场景中文名。
    triggers: 触发词列表，用户问题命中任一即优先选本技能。
    sop_steps: 渐进式披露的SOP步骤（按顺序展示给模型）。
    required_tools: 本场景必须成功调用的工具名（与报告校验呼应）。
    focus_claims: 本场景最相关的结论码提示（不改变校验枚举，仅引导）。
    """

    code: str
    title: str
    triggers: tuple[str, ...]
    sop_steps: tuple[str, ...]
    required_tools: tuple[str, ...]
    focus_claims: tuple[str, ...] = field(default_factory=tuple)


RETURN_REFUND_SKILL = SkillSpec(
    code="RETURN_REFUND_AUDIT",
    title="退货退款审查",
    triggers=("退货", "退款", "仅退款", "退款成功", "原路退回"),
    sop_steps=(
        "1、先读案件概况，确认案件类型是RETURN_REFUND且处于退货退款链路。",
        "2、必查read_handling_progress：确认客户已确认退货、平台仓库已收货验收（RECEIVE_RETURN阶段）。",
        "3、必查read_refund_progress：核对退款请求、金额币种与原渠道成功事实，"
        "REFUND_SUCCEEDED结论必须同时引用externalRefundNo与succeededAt。",
        "4、验收通过不等于退款成功，两个进度都查完才能下资金结论。",
        "5、按仓库验收结果给出唯一下一步动作建议（RECEIVE_RETURN_DEVICE或后续结案动作）。",
    ),
    required_tools=("read_handling_progress", "read_refund_progress"),
    focus_claims=("RETURN_ACCEPTED", "REFUND_PENDING", "REFUND_SUCCEEDED", "NO_REFUND"),
)

DAMAGE_SHORTAGE_SKILL = SkillSpec(
    code="DAMAGE_SHORTAGE_CLAIM",
    title="破损少货理赔",
    triggers=("破损", "少货", "短装", "破碎", "漏发", "缺失"),
    sop_steps=(
        "1、先读案件概况，确认案件类型是REPAIR（医药语境即破损/少货理赔）。",
        "2、必查read_handling_progress：确认药店已确认问题、平台仓库已收货并完成QA质检（REPAIR_TEST_PASSED）。",
        "3、破损少货不需要查退款进度，报告claimType不得使用RETURN_REFUND专属结论码。",
        "4、结论引用证据时优先引用QA质检与仓库收货记录，再给理赔建议。",
    ),
    required_tools=("read_handling_progress",),
    focus_claims=("REPAIR_TEST_PASSED",),
)

NEAR_EXPIRY_SKILL = SkillSpec(
    code="NEAR_EXPIRY_APPEAL",
    title="近效期申诉",
    triggers=("近效期", "效期", "临期", "过期"),
    sop_steps=(
        "1、先读案件概况，确认案件类型是REPAIR（近效期理赔走理赔链路）。",
        "2、必查read_handling_progress：确认仓库收货与QA质检结论，近效期以质检记录为准。",
        "3、如需核对生产批号/效期信息，可在获准材料后调用read_case_materials读取随货单据。",
        "4、给出理赔建议时必须引用质检证据，不得凭问题描述直接下结论。",
    ),
    required_tools=("read_handling_progress",),
    focus_claims=("REPAIR_TEST_PASSED",),
)

COLD_CHAIN_SKILL = SkillSpec(
    code="COLD_CHAIN_REJECTION",
    title="冷链拒收",
    triggers=("冷链", "拒收", "温控", "运输异常"),
    sop_steps=(
        "1、先读案件概况，确认案件类型；冷链拒收通常发生在签收前，走REPAIR理赔链路。",
        "2、必查read_handling_progress：确认客户确认与仓库收货状态，拒收场景重点是确认未签收。",
        "3、拒收未签收的案件不需要查退款进度；资金结论留空并说明原因。",
        "4、建议动作按当前stage的唯一动作码给出，不得跳阶段。",
    ),
    required_tools=("read_handling_progress",),
    focus_claims=(),
)

SKILLS: tuple[SkillSpec, ...] = (
    RETURN_REFUND_SKILL,
    DAMAGE_SHORTAGE_SKILL,
    NEAR_EXPIRY_SKILL,
    COLD_CHAIN_SKILL,
)


def select_skill(case_type: str | None, question: str) -> SkillSpec:
    """按案件类型与用户问题选择技能包。

    参数:
        case_type: load_case读到的案件类型（REPAIR或RETURN_REFUND），未知时为None。
        question: 用户的调查问题原文。

    返回:
        命中的SkillSpec；没有任何触发词命中时按案件类型给默认技能。
    """

    matched = [s for s in SKILLS if any(t in question for t in s.triggers)]
    if matched:
        # 触发词命中最多的技能优先，保证问题明确时选得准。
        best = max(matched, key=lambda s: sum(1 for t in s.triggers if t in question))
        return best
    if case_type == "RETURN_REFUND":
        return RETURN_REFUND_SKILL
    return DAMAGE_SHORTAGE_SKILL


def render_skill_prompt(skill: SkillSpec, case_type: str | None) -> str:
    """把技能包渲染成可拼进系统提示词的文本段。

    参数:
        skill: 选中的技能包。
        case_type: 当前案件类型，用于标注技能与链路的对应关系。

    返回:
        一段以【场景作业指引】开头的中文文本。
    """

    lines = [f"【场景作业指引 · {skill.title}（{skill.code}）】"]
    lines.append("本轮问题命中场景技能，请按以下步骤渐进式推进：")
    lines.extend(skill.sop_steps)
    if skill.required_tools:
        lines.append("本场景必查工具：" + "、".join(skill.required_tools) + "；未查完不得发布报告。")
    if skill.focus_claims:
        lines.append("本场景重点结论码提示（最终仍以报告校验为准）：" + "、".join(skill.focus_claims))
    if case_type:
        lines.append(f"技能适用于案件类型 {case_type}，结论码与动作码仍受报告校验约束。")
    return "\n".join(lines)
