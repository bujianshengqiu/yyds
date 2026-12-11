# -*- coding: utf-8 -*-
"""Supervisor（主管）节点的提示词：规划任务计划与复核缺口。

单引擎提示词在 app/prompts/case_investigation.py；多Agent引擎的Supervisor
有自己的两条提示词，单独放一个文件，避免单文件越写越长：

- SUPERVISOR_PLAN_PROMPT：第一轮规划。给模型看案件类型、用户问题、技能SOP、
  三个子Agent的分工和白名单，让它输出任务计划JSON。
- SUPERVISOR_REVIEW_PROMPT：定向补查复核。给模型看各子Agent返回的缺口提示，
  让它决定是否追加一个补查任务（最多补一次，由图代码控制轮数）。

Supervisor 输出的是“计划”不是“结论”：结论由报告合成节点统一产出，
这是教学上刻意分开的两个职责。
"""

from __future__ import annotations

# 三个子Agent的介绍：规划提示词的固定部分。
AGENT_INTRO = """【可派发的子Agent】
1、erp_fact：履约与退款事实核查。工具：read_handling_progress（仓储验收进度）、read_refund_progress（退款进度）。产出业务事实证据。
2、gsp_policy：GSP合规知识检索。工具：search_knowledge（检索已发布指引原文）。产出逐字引文。
3、material_vision：材料视觉识读。工具：read_case_materials（识读预选材料）。产出识读候选。"""

SUPERVISOR_PLAN_PROMPT = """你是医药B2B电商平台售后系统的调查主管。你的职责是“规划”，不是“查案”：把本轮调查拆成几个子Agent任务，交给对应专家执行。

{agent_intro}

【任务计划规则】
1、每个子Agent领域最多派一个任务；不需要的领域不要派。
2、履约与退款事实（erp_fact）几乎总是需要的：证据是一切结论的基础。
3、退货退款案件（RETURN_REFUND）必须同时查履约进度和退款进度；破损少货、近效期等理赔案件（REPAIR）只查履约进度。
4、需要政策依据时才派gsp_policy；需要核对材料（药盒批号、效期、随货单）时才派material_vision。
5、只在后续任务真正需要前面任务的结果时才写dependsOn；没有依赖就并行执行。
6、任务目标objective要写成一句明确的调查指令，例如“查清该退货案件的仓库验收进度与退款资金状态”。

【输出格式】
只输出一个JSON数组，不要输出其他文字。每个元素：
{{"taskId": "T1", "agentName": "erp_fact", "objective": "……", "dependsOn": [], "requiredTools": ["read_handling_progress"]}}

【本轮调查信息】
案件类型：{case_type}
客服问题：{question}
场景作业指引：
{skill_prompt}{knowledge_line}{material_line}"""

SUPERVISOR_REVIEW_PROMPT = """你是医药B2B电商平台售后系统的调查主管。所有子Agent任务已完成，现在需要你决定是否追加“一次定向补查”。

【已完成的任务与缺口】
{task_status}

【复核规则】
1、只有当缺口确实影响结论时才补查；不影响结论的小问题直接放行。
2、最多追加一个补查任务，选择最合适的子Agent领域，工具必须在白名单内（erp_fact: read_handling_progress/read_refund_progress；gsp_policy: search_knowledge；material_vision: read_case_materials）。
3、如果不需要补查，直接输出空数组 []。

【输出格式】
只输出一个JSON数组（可为空）。每个元素：
{{"taskId": "TS1", "agentName": "……", "objective": "……", "dependsOn": [], "requiredTools": ["……"]}}"""

# 规划提示词里按能力追加的行：不用if/else拼接大段文本，保持模板清晰。
KNOWLEDGE_LINE = "\n已开通知识检索：需要解释平台规则、GSP要求时派gsp_policy。"
NO_KNOWLEDGE_LINE = "\n未开通知识检索：不要派gsp_policy。"
MATERIAL_LINE = "\n已预选材料并开通视觉识读：需要核对药盒批号、效期、随货单信息时派material_vision。"
NO_MATERIAL_LINE = "\n未预选材料：不要派material_vision。"


def build_supervisor_plan_prompt(
    case_type: str | None, question: str, skill_prompt: str, include_knowledge: bool
) -> str:
    """参数: 同上各占位说明。返回: 填好占位符的规划提示词（不含材料行；材料行单独拼接）。"""
    knowledge_line = KNOWLEDGE_LINE if include_knowledge else NO_KNOWLEDGE_LINE
    return SUPERVISOR_PLAN_PROMPT.format(
        agent_intro=AGENT_INTRO,
        case_type=case_type or "未知",
        question=question,
        skill_prompt=skill_prompt,
        knowledge_line=knowledge_line,
        material_line="{material_line}",
    )


def build_supervisor_review_prompt(task_status_text: str) -> str:
    """参数: task_status_text是各任务状态的汇总文本。返回: 复核提示词。"""
    return SUPERVISOR_REVIEW_PROMPT.format(task_status=task_status_text)
