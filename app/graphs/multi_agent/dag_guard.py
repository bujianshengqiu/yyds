"""多Agent任务计划的守卫：环检测、Agent与工具白名单校验、波次拆解、预算门控。

Supervisor（模型）输出的任务计划不可直接信任：模型可能写出A依赖B、B又依赖A的环，
可能派发给不存在的子Agent，也可能让知识子Agent去调ERP工具。dag_guard在派发前
把计划检查一遍：任何违规都不进入执行，直接报错并返回给用户，而不是中途失败。

设计上只有四个纯函数，不访问网络、不读state，方便单独单元测试。
"""

from app.schemas.case_investigation import TaskPlanItem

# 来源速查：TaskPlanItem是Supervisor输出的计划条目契约；本文件不导入LangGraph。

# 每个子Agent允许使用的工具白名单：erp_fact只用Java事实工具；
# gsp_policy只用知识检索；material_vision只用材料识读。
AGENT_TOOL_WHITELIST: dict[str, set[str]] = {
    "erp_fact": {"read_handling_progress", "read_refund_progress"},
    "gsp_policy": {"search_knowledge"},
    "material_vision": {"read_case_materials"},
}

# 计划总预算上限：任务数超过它说明Supervisor在过度规划，直接拒绝防止计费失控。
MAX_TASKS = 8


def validate_plan(plan: list[TaskPlanItem]) -> None:
    """校验整份计划：重复任务、未知Agent、工具越权、任务数量都在这里拦下。

    参数: plan是Supervisor输出的任务列表。
    返回: 无返回值；不合规时抛出ValueError，消息写明第一条违规原因。
    """

    if not plan:
        raise ValueError("任务计划为空：Supervisor没有产出任何子Agent任务")
    if len(plan) > MAX_TASKS:
        raise ValueError(f"任务数量{len(plan)}超过上限{MAX_TASKS}，拒绝执行以控制预算")

    seen: set[str] = set()
    for item in plan:
        # 任务编号重复会导致结果回填对不上账，必须唯一。
        if item.taskId in seen:
            raise ValueError(f"任务编号重复：{item.taskId}")
        seen.add(item.taskId)
        # agentName是Literal，Pydantic已拦未知值；这里再查工具是否在该Agent白名单内。
        allowed = AGENT_TOOL_WHITELIST.get(item.agentName, set())
        for tool in item.requiredTools:
            if tool not in allowed:
                raise ValueError(
                    f"任务{item.taskId}要求工具{tool}，但子Agent{item.agentName}只允许{sorted(allowed)}"
                )


def detect_cycle(plan: list[TaskPlanItem]) -> None:
    """检测计划中的依赖环：A依赖B、B依赖A这类计划会永远等不到执行。

    参数: plan是任务列表。
    返回: 无返回值；发现环时抛出ValueError并写明环上的任务编号。
    """

    # dependsOn引用了不存在的任务同样无法调度，顺带检查。
    ids = {item.taskId for item in plan}
    for item in plan:
        for dep in item.dependsOn:
            if dep not in ids:
                raise ValueError(f"任务{item.taskId}依赖不存在的任务{dep}")

    # 经典三色标记DFS：white未访问、gray在当前递归栈、black已完成。
    # 遇到gray节点说明走回了正在访问的路径，即存在环。
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {item.taskId: WHITE for item in plan}
    # 每个任务最多被访问一次，整体复杂度O(任务数+依赖数)。
    for item in plan:
        if color[item.taskId] != WHITE:
            continue
        stack = [(item.taskId, iter(item.dependsOn))]
        color[item.taskId] = GRAY
        while stack:
            node, deps = stack[-1]
            advanced = False
            for dep in deps:
                if color[dep] == GRAY:
                    raise ValueError(f"任务依赖存在环：{dep} -> {node}")
                if color[dep] == WHITE:
                    color[dep] = GRAY
                    next_item = next(p for p in plan if p.taskId == dep)
                    stack.append((dep, iter(next_item.dependsOn)))
                    advanced = True
                    break
            if not advanced:
                # 该节点的依赖全部处理完，标记黑色并退栈。
                color[node] = BLACK
                stack.pop()


def split_waves(plan: list[TaskPlanItem]) -> list[list[str]]:
    """把无环计划拆成执行波次：同一波内的任务互不依赖，可以并行派发。

    参数: plan是已经通过detect_cycle检查的任务列表。
    返回: 波次列表，每波是taskId列表；全部任务恰好出现一次。
    """

    remaining = {item.taskId: item for item in plan}
    done: set[str] = set()
    waves: list[list[str]] = []
    while remaining:
        # 本波收集所有依赖已完成的任务；顺序按计划声明顺序，便于轨迹回看。
        wave = [
            item.taskId
            for item in plan
            if item.taskId in remaining and all(dep in done for dep in item.dependsOn)
        ]
        # detect_cycle已保证无环，理论上wave不可能为空；防御式检查避免死循环。
        if not wave:
            raise ValueError("波次拆解失败：剩余任务互相依赖，计划可能存在环")
        for task_id in wave:
            remaining.pop(task_id)
            done.add(task_id)
        waves.append(wave)
    return waves


def guard_plan(plan: list[TaskPlanItem], max_rounds: int) -> list[list[str]]:
    """一键守卫：先校验再查环再拆波；供Supervisor节点在派发前调用。

    参数: plan是Supervisor输出的任务列表；max_rounds是配置允许的最大轮数。
    返回: 可执行的波次列表。
    """

    validate_plan(plan)
    detect_cycle(plan)
    waves = split_waves(plan)
    # 波次数超过允许轮数时，说明计划横向铺得太开；拒绝而不是悄悄截断。
    if len(waves) > max_rounds:
        raise ValueError(
            f"计划需要{len(waves)}波执行，超过配置的最大轮数{max_rounds}；请精简任务或调大QH_MULTI_AGENT_MAX_ROUNDS"
        )
    return waves
