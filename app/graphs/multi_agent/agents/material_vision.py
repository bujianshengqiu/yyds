# -*- coding: utf-8 -*-
"""视觉举证子Agent（material_vision）：只做材料盲识读，不查Java事实、不查知识。

直接调用 app/materials/investigation.py 的 read_case_materials：
授权、加载标准页、视觉识读、候选比较、缓存回放都由既有实现完成。
子Agent没有模型循环——材料识读是确定性流程（不需要LLM决定查什么），
所以本文件没有bind_tools；这是"简单接口确定性直调"的工程实践。
红线不变：PROFILE契约、basisHash校验、账本都在read_case_materials底层。
"""

from __future__ import annotations

import logging

from app.mcp_gateway.registry import call_tool
from app.schemas.case_investigation import SubAgentResult

logger = logging.getLogger("ai16.multi_agent")


async def execute_material_vision_task(
    task: dict, parent_state: dict, runtime: dict
) -> SubAgentResult:
    """执行一个material_vision任务：识读预选材料并输出候选结论。

    参数:
        task: TaskPlanItem.model_dump()。
        parent_state: 主图state；子Agent只读取，不写入。
        runtime: 授权与运行时上下文（materialGrant/visionModel等由Service授权时注入）。
    返回:
        SubAgentResult；识读候选放在visionCandidates，evidenceItems/policyQuotes为空。
    """
    task_id = task["taskId"]
    attempt_id = task["attemptId"]

    def build_result(status: str, hints: list[str]) -> SubAgentResult:
        """统一出口：把材料识读候选打包进visionCandidates。

        materialResult.items[].candidates是视觉识读候选（candidateId/pageHash/字段值），
        comparisons是程序与可信基准的三态比较——但出库批号基准不传给视觉模型，
        比较在材料模块内部完成，子Agent只搬运候选，不做二次判断。
        """
        candidates: list[dict] = []
        result = sub_state.get("materialResult") or {}
        for item in result.get("items", []):
            for candidate in item.get("candidates", []):
                candidates.append(
                    {
                        "materialId": item.get("materialId"),
                        "materialType": item.get("materialType"),
                        "candidate": candidate,
                    }
                )
        return SubAgentResult(
            taskId=task_id,
            agentName="material_vision",
            attemptId=attempt_id,
            status=status,
            basisHash=None,
            evidenceItems=[],
            policyQuotes=[],
            visionCandidates=candidates,
            missingHints=hints,
            toolCalls=list(sub_state["toolCalls"]),
            modelCalls=sub_state["modelCalls"],
            toolResults=dict(sub_state["toolResults"]),
            retrievals=list(sub_state["retrievals"]),
            # 原始识读回执原样带回主图：dispatch要把它写回state["materialResult"]，
            # 发布前的recheck_materials与页面材料高亮读的就是这份回执，不能只留候选摘要。
            materialResult=dict(sub_state.get("materialResult") or {}),
        )

    # 子state：材料模块需要的键与单引擎一致；materialGrant沿用主图授权。
    sub_state = {
        "messages": [],
        "evidence": [],
        "toolResults": {},
        "toolCalls": [],
        "modelCalls": 0,
        "toolCount": 0,
        "basisHash": runtime.get("basisHash"),
        "allowedActions": [],
        "candidate": None,
        "knowledgeScope": None,
        "knowledgeRun": None,
        "knowledgeCache": {},
        "knowledgeReceipts": [],
        "retrievals": [],
        # 材料授权来自主图：Service授权后写入runtime["materialGrant"]，主图再放进state。
        "materialGrant": parent_state.get("materialGrant") or runtime.get("materialGrant", {}),
        "materialResult": {},
        "nextNode": "load_case",
    }

    # 1、未预选材料时任务无事可做：返回OK空结果，不算失败。
    if not runtime.get("materialIds"):
        return build_result("OK", ["本轮未预选材料，无需识读"])
    # 2、确定性直调材料识读：授权、读页、识读、比较都在read_case_materials内完成。
    #    异常（授权失效/材料变更/页数超限）向上抛给主图统一处理，不在这里吞掉。
    receipt = await call_tool("read_case_materials", {}, sub_state, runtime)
    # 3、检查识读结果状态：READ是成功；其他状态转PARTIAL并说明缺口。
    status = receipt.get("status")
    if status == "READ":
        return build_result("OK", [])
    hints = [f"材料识读状态异常：{status}"]
    notice = receipt.get("notice")
    if notice:
        hints.append(str(notice))
    return build_result("PARTIAL", hints)
