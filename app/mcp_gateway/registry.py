# -*- coding: utf-8 -*-
"""MCP风格工具网关（MCP Gateway层）。

把调查Agent能用的工具按业务域组织成三个"虚拟MCP Server"：
ERP履约域（办理/退款进度）、GSP知识域、举证材料域。
网关负责三件事（不引入MCP SDK，纯本进程实现，语义对齐MCP）：
1、动态发现：list_tools按运行时开关（是否开放知识/材料）生成当前可用工具清单，
   模型看到的工具列表就是网关发现的列表（bind_tools与白名单同源）。
2、最小过滤：call时先做白名单+参数契约校验，模型申请未开放工具直接拒绝。
3、敏感参数服务端注入：runId/grantId/expectedBasisHash/X-Service-Token等
   全部由网关在调用底层执行器时注入，模型args只允许业务字段。

红线保持不变：账本、快照、basisHash校验、PROFILE都在底层执行器里，
网关只做"发现+过滤+分发"，不碰校验逻辑。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable


@dataclass(frozen=True)
class ToolDescriptor:
    """一个工具在网关注册表中的描述（对齐MCP tool manifest的最小子集）。

    字段含义：
    name: 工具名（与bind_tools的function.name一致）。
    server: 所属业务域Server标识。
    requires: 调用本工具需要的运行时开关（knowledge/materials）。
    sensitive_injected: 服务端注入的敏感参数名（模型不可见）。
    executor: 实际执行函数，签名与现有执行器保持一致。
    """

    name: str
    server: str
    description: str
    requires: tuple[str, ...]
    sensitive_injected: tuple[str, ...]
    executor: Callable[..., Awaitable[dict[str, Any]]]


def _executor_for(name: str) -> Callable[..., Awaitable[dict[str, Any]]]:
    """按工具名返回底层执行器（延迟导入避免循环依赖）。"""

    from app.knowledge.investigation_search import search_for_investigation
    from app.materials.investigation import read_case_materials as materials_executor
    from app.tools.case_investigation import query_case_facts

    if name == "search_knowledge":
        return search_for_investigation
    if name == "read_case_materials":
        return materials_executor
    return query_case_facts


def build_registry() -> dict[str, ToolDescriptor]:
    """构建三域工具注册表。

    返回:
        工具名 -> ToolDescriptor 的字典；敏感参数全部标注为服务端注入。
    """

    registry: dict[str, ToolDescriptor] = {}
    # ERP履约域：办理进度与退款进度（模型args必须为空对象）。
    for name in ("load_case", "read_handling_progress", "read_refund_progress"):
        registry[name] = ToolDescriptor(
            name=name,
            server="erp-fulfillment",
            description="业务履约域：案件概况与办理/退款进度（敏感单案参数由服务端注入）",
            requires=(),
            sensitive_injected=("runId", "grantId", "operationId", "expectedBasisHash", "X-Service-Token"),
            executor=_executor_for(name),
        )
    # GSP知识域：按需开放。
    registry["search_knowledge"] = ToolDescriptor(
        name="search_knowledge",
        server="gsp-knowledge",
        description="GSP知识域：按需查阅GSP规范与公司SOP知识库",
        requires=("knowledge",),
        sensitive_injected=("grantId", "X-Service-Token"),
        executor=_executor_for("search_knowledge"),
    )
    # 举证材料域：按需开放。
    registry["read_case_materials"] = ToolDescriptor(
        name="read_case_materials",
        server="evidence-materials",
        description="举证材料域：读取获准的举证材料并做程序化比对",
        requires=("materials",),
        sensitive_injected=("grantId", "X-Service-Token"),
        executor=_executor_for("read_case_materials"),
    )
    return registry


# 注册表全量常量：进程内只建一次结构（executor在调用时才解析，避免循环导入）。
REGISTRY: dict[str, ToolDescriptor] = build_registry()


def list_tools(include_knowledge: bool, include_materials: bool) -> list[ToolDescriptor]:
    """动态发现：按本轮运行时开关返回可用工具清单。

    参数:
        include_knowledge: 本轮是否开放知识工具。
        include_materials: 本轮是否开放材料工具。

    返回:
        当前可调用的ToolDescriptor列表；load_case/办理进度永远可用，
        退款进度也常开（由报告校验决定是否必查，网关不做业务裁剪）。
    """

    available: list[ToolDescriptor] = []
    for tool in REGISTRY.values():
        if tool.name == "load_case":
            # load_case是图内部节点专用，不暴露给模型工具清单。
            continue
        if "knowledge" in tool.requires and not include_knowledge:
            continue
        if "materials" in tool.requires and not include_materials:
            continue
        available.append(tool)
    return available


def allowed_tool_names(include_knowledge: bool, include_materials: bool) -> set[str]:
    """动态发现的白名单视图（替换原execute_tools硬编码集合）。"""

    return {tool.name for tool in list_tools(include_knowledge, include_materials)}


def validate_call(name: str, args: dict[str, Any], include_knowledge: bool, include_materials: bool) -> None:
    """最小过滤：校验模型申请的工具与参数契约。

    参数:
        name: 模型申请的工具名。
        args: 模型给出的参数（业务字段）。
        include_knowledge/include_materials: 本轮开关。

    异常:
        KeyError: 工具不在注册表。
        PermissionError: 工具本轮未开放。
        ValueError: 参数契约不满足。
    """

    tool = REGISTRY.get(name)
    if tool is None:
        raise KeyError(name)
    if "knowledge" in tool.requires and not include_knowledge:
        raise PermissionError(name)
    if "materials" in tool.requires and not include_materials:
        raise PermissionError(name)
    # 业务参数契约：进度类工具args必须为空对象（敏感参数全部服务端注入）。
    if tool.server == "erp-fulfillment" and args != {}:
        raise ValueError(name)


async def call_tool(name: str, args: dict[str, Any], state: dict, runtime: dict) -> dict[str, Any]:
    """通过网关分发执行一个工具调用（敏感参数由执行器内部注入）。

    参数:
        name: 工具名（已通过validate_call）。
        args: 模型业务参数。
        state: 调查图状态（账本/证据/basisHash都在state里）。
        runtime: 授权与运行时上下文（grant/identity等）。

    返回:
        底层执行器的回执（与现有账本结构一致）。
    """

    tool = REGISTRY[name]
    if tool.name == "search_knowledge":
        return await tool.executor(args, state, runtime)
    if tool.name == "read_case_materials":
        return await tool.executor(state, runtime)
    return await tool.executor(name, state, runtime)
