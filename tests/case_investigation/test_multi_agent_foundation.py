"""多Agent地基单元测试：Reducer幂等合并与dag_guard的环/权限/波次校验。

这些测试不访问网络、不调用模型，只验证Phase 1新增的纯函数；
Phase 2的主图测试在tests/case_investigation/test_multi_agent_graph.py。
"""

import pytest

from app.graphs.multi_agent.dag_guard import (
    detect_cycle,
    guard_plan,
    split_waves,
    validate_plan,
)
from app.graphs.multi_agent.state import (
    all_tasks_ok,
    apply_wave,
    initial_multi_agent_state,
    merge_agent_results,
    merge_evidence_pool,
    next_attempt_id,
)
from app.schemas.case_investigation import BusinessFact, SubAgentResult, TaskPlanItem

# 来源速查：pytest提供参数化与raises；被测函数都是本项目Phase 1新增的纯函数。


def plan_item(
    task_id: str,
    agent: str = "erp_fact",
    depends: list[str] | None = None,
    tools: list[str] | None = None,
) -> TaskPlanItem:
    """构造一条计划条目，减少测试里的重复样板。"""

    return TaskPlanItem(
        taskId=task_id,
        agentName=agent,  # type: ignore[arg-type]
        objective=f"任务{task_id}的目标",
        dependsOn=depends or [],
        requiredTools=tools or [],
        attemptId=1,
    )


def sub_result(task_id: str, attempt: int, status: str = "OK") -> SubAgentResult:
    """构造一条子Agent结果，字段取最小合法集合。"""

    return SubAgentResult(
        taskId=task_id,
        agentName="erp_fact",
        attemptId=attempt,
        status=status,  # type: ignore[arg-type]
    )


class TestMergeAgentResults:
    """验证agent_results按taskId保留更大attemptId的幂等Reducer。"""

    def test_new_task_appended(self) -> None:
        # 没见过的任务直接进入结果字典。
        merged = merge_agent_results({}, {"t1": sub_result("t1", 1)})
        assert set(merged) == {"t1"}

    def test_retry_replaces_older_attempt(self) -> None:
        # 重试成功（attempt=2）应替换旧尝试（attempt=1）。
        merged = merge_agent_results(
            {"t1": sub_result("t1", 1, "FAILED")},
            {"t1": sub_result("t1", 2, "OK")},
        )
        assert merged["t1"].attemptId == 2
        assert merged["t1"].status == "OK"

    def test_stale_update_ignored(self) -> None:
        # 旧尝试的迟到更新不能覆盖新结果（乱序回包场景）。
        merged = merge_agent_results(
            {"t1": sub_result("t1", 2, "OK")},
            {"t1": sub_result("t1", 1, "FAILED")},
        )
        assert merged["t1"].attemptId == 2

    def test_same_attempt_idempotent(self) -> None:
        # 同一attempt重复合并保持幂等：结果完全一致，重复派发不产生副作用。
        first = sub_result("t1", 1, "PARTIAL")
        merged_once = merge_agent_results({}, {"t1": first})
        merged_twice = merge_agent_results(merged_once, {"t1": first})
        assert merged_twice["t1"] is first

    def test_parallel_tasks_do_not_overwrite(self) -> None:
        # 两个并行任务各写各的键，互不覆盖——这是引入Reducer的原因。
        merged = merge_agent_results({}, {"t1": sub_result("t1", 1), "t2": sub_result("t2", 1)})
        assert set(merged) == {"t1", "t2"}


class TestMergeEvidencePool:
    """验证evidence_pool按(来源键,字段路径)去重、保留新版本的幂等Reducer。"""

    def fact(self, source_key: str, version: str, field: str, value) -> dict:
        return {
            "sourceKey": source_key,
            "sourceVersion": version,
            "fieldPath": field,
            "value": value,
            "allowedUsages": ["report"],
        }

    def test_new_facts_appended(self) -> None:
        merged = merge_evidence_pool([], [self.fact("CASE:1", "8", "case.status", "OPEN")])
        assert len(merged) == 1

    def test_duplicate_same_version_deduped(self) -> None:
        # 并行子Agent读到同一字段：同版本只留一条（幂等去重）。
        fact = self.fact("CASE:1", "8", "case.status", "OPEN")
        merged = merge_evidence_pool([fact], [fact])
        assert len(merged) == 1

    def test_newer_version_replaces_in_place(self) -> None:
        # 新版本原地替换，不改变顺序。
        old = self.fact("CASE:1", "8", "case.status", "OPEN")
        new = self.fact("CASE:1", "9", "case.status", "CLOSED")
        merged = merge_evidence_pool([old], [new])
        assert len(merged) == 1
        assert merged[0]["value"] == "CLOSED"

    def test_older_version_ignored(self) -> None:
        # 旧版本事实不能把新版本打回去。
        new = self.fact("CASE:1", "9", "case.status", "CLOSED")
        old = self.fact("CASE:1", "8", "case.status", "OPEN")
        merged = merge_evidence_pool([new], [old])
        assert merged[0]["value"] == "CLOSED"

    def test_different_field_paths_kept_both(self) -> None:
        # 同一来源的不同字段是两条证据。
        merged = merge_evidence_pool(
            [self.fact("CASE:1", "8", "case.status", "OPEN")],
            [self.fact("CASE:1", "8", "case.requestType", "RETURN_REFUND")],
        )
        assert len(merged) == 2

    def test_two_digit_version_beats_one_digit(self) -> None:
        # 版本号按自然序比较：字符串字典序会让"10" < "9"，导致新版本被丢掉。
        old = self.fact("CASE:1", "9", "case.status", "OPEN")
        new = self.fact("CASE:1", "10", "case.status", "CLOSED")
        merged = merge_evidence_pool([old], [new])
        assert len(merged) == 1
        assert merged[0]["value"] == "CLOSED"


class TestApplyWave:
    """验证dispatch逐波增量合并：后一波不能把前一波的结果整段覆盖。"""

    def fact(self, source_key: str, field: str, value) -> dict:
        return {
            "sourceKey": source_key,
            "sourceVersion": "8",
            "fieldPath": field,
            "value": value,
            "allowedUsages": ["report"],
        }

    def test_second_wave_keeps_first_wave_results(self) -> None:
        # 两波先后执行：第2波合并后，第1波的t1必须还在结果字典里。
        # 直接赋值 state["agentResults"] = 第2波结果会丢掉t1，这里防的正是那种写法。
        state = initial_multi_agent_state("CASE:1", "问题", "hash-1")
        apply_wave(state, [sub_result("t1", 1)])
        apply_wave(state, [sub_result("t2", 1)])
        assert set(state["agentResults"]) == {"t1", "t2"}

    def test_second_wave_keeps_first_wave_evidence(self) -> None:
        # 证据池同理：两波各带回一条不同字段的事实，合并后两条都在。
        state = initial_multi_agent_state("CASE:1", "问题", "hash-1")
        first = self.fact("CASE:1", "case.status", "OPEN")
        apply_wave(
            state,
            [
                SubAgentResult(
                    taskId="t1",
                    agentName="erp_fact",
                    attemptId=1,
                    status="OK",
                    evidenceItems=[BusinessFact.model_validate(first)],
                )
            ],
        )
        second = self.fact("CASE:1", "case.requestType", "REPAIR")
        apply_wave(
            state,
            [
                SubAgentResult(
                    taskId="t2",
                    agentName="erp_fact",
                    attemptId=1,
                    status="OK",
                    evidenceItems=[BusinessFact.model_validate(second)],
                )
            ],
        )
        assert len(state["evidencePool"]) == 2

    def test_material_result_written_back_to_state(self) -> None:
        # material_vision把原始识读回执带在SubAgentResult里，dispatch要写回主state；
        # 只留visionCandidates的话，发布前recheck_materials与页面材料高亮都取不到数据。
        state = initial_multi_agent_state("CASE:1", "问题", "hash-1")
        receipt = {"status": "READ", "pages": 3, "hash": "material-hash"}
        apply_wave(
            state,
            [
                SubAgentResult(
                    taskId="t1",
                    agentName="material_vision",
                    attemptId=1,
                    status="OK",
                    materialResult=receipt,
                )
            ],
        )
        assert state["materialResult"] == receipt

    def test_failed_result_does_not_write_material_result(self) -> None:
        # FAILED结果不可信，不能污染主state的材料回执。
        state = initial_multi_agent_state("CASE:1", "问题", "hash-1")
        apply_wave(
            state,
            [
                SubAgentResult(
                    taskId="t1",
                    agentName="material_vision",
                    attemptId=1,
                    status="FAILED",
                    materialResult={"status": "BROKEN"},
                )
            ],
        )
        assert state["materialResult"] == {}

    def test_drift_conflict_sets_flag(self) -> None:
        # 任一子Agent报告漂移，主图熔断标志必须被置位，后续只能走合成失败路径。
        state = initial_multi_agent_state("CASE:1", "问题", "hash-1")
        apply_wave(state, [sub_result("t1", 1, "DRIFT_CONFLICT")])
        assert state["driftConflict"] is True


class TestNextAttemptId:
    """验证补查时的尝试编号递增，避免账本call_key撞键。"""

    def test_first_attempt_is_one(self) -> None:
        # 计划里第一次派发的任务从1开始。
        assert next_attempt_id(None) == 1

    def test_retry_increments_attempt(self) -> None:
        # 同名taskId补查时必须是2，否则call_key与第1轮撞键，Reducer也覆盖不掉旧失败记录。
        assert next_attempt_id(sub_result("t1", 1, "FAILED")) == 2

    def test_third_attempt_increments_again(self) -> None:
        # 再补查一次继续递增到3。
        assert next_attempt_id(sub_result("t1", 2, "PARTIAL")) == 3


class TestAllTasksOk:
    """验证复核短路的判定口径：全部OK且无缺口才允许跳过模型。"""

    def test_all_ok_without_hints_returns_true(self) -> None:
        assert all_tasks_ok({"t1": sub_result("t1", 1), "t2": sub_result("t2", 1)}) is True

    def test_partial_result_returns_false(self) -> None:
        # PARTIAL一定带缺口，需要模型复核决定补查什么。
        assert all_tasks_ok({"t1": sub_result("t1", 1, "PARTIAL")}) is False

    def test_failed_result_returns_false(self) -> None:
        assert all_tasks_ok({"t1": sub_result("t1", 1, "FAILED")}) is False

    def test_ok_with_missing_hints_returns_false(self) -> None:
        # 状态OK但带了缺口提示时同样不能短路，缺口本身就是要复核的内容。
        result = SubAgentResult(
            taskId="t1",
            agentName="erp_fact",
            attemptId=1,
            status="OK",
            missingHints=["缺少退款资金结果"],
        )
        assert all_tasks_ok({"t1": result}) is False

    def test_empty_results_returns_false(self) -> None:
        # 一条结果都没有时短路会把整轮复核跳掉，必须返回False。
        assert all_tasks_ok({}) is False


class TestDagGuard:
    """验证计划校验、环检测、波次拆解与轮数门控。"""

    def test_empty_plan_rejected(self) -> None:
        with pytest.raises(ValueError, match="任务计划为空"):
            validate_plan([])

    def test_duplicate_task_id_rejected(self) -> None:
        with pytest.raises(ValueError, match="任务编号重复"):
            validate_plan([plan_item("t1"), plan_item("t1")])

    def test_tool_outside_whitelist_rejected(self) -> None:
        # 知识子Agent不允许调ERP工具。
        bad = plan_item("t1", agent="gsp_policy", tools=["read_handling_progress"])
        with pytest.raises(ValueError, match="只允许"):
            validate_plan([bad])

    def test_unknown_dependency_rejected(self) -> None:
        with pytest.raises(ValueError, match="不存在的任务"):
            detect_cycle([plan_item("t1", depends=["t9"])])

    def test_cycle_detected(self) -> None:
        # t1依赖t2、t2又依赖t1：经典环。
        plan = [plan_item("t1", depends=["t2"]), plan_item("t2", depends=["t1"])]
        with pytest.raises(ValueError, match="存在环"):
            detect_cycle(plan)

    def test_self_dependency_detected(self) -> None:
        with pytest.raises(ValueError, match="存在环"):
            detect_cycle([plan_item("t1", depends=["t1"])])

    def test_waves_respect_dependencies(self) -> None:
        # t3依赖t1和t2：应拆成两波[["t1","t2"],["t3"]]。
        plan = [
            plan_item("t1"),
            plan_item("t2"),
            plan_item("t3", depends=["t1", "t2"]),
        ]
        waves = split_waves(plan)
        assert waves == [["t1", "t2"], ["t3"]]

    def test_guard_rejects_too_many_rounds(self) -> None:
        # 三级链需要3波，但max_rounds=2时应拒绝。
        plan = [
            plan_item("t1"),
            plan_item("t2", depends=["t1"]),
            plan_item("t3", depends=["t2"]),
        ]
        with pytest.raises(ValueError, match="最大轮数"):
            guard_plan(plan, max_rounds=2)

    def test_guard_accepts_valid_plan(self) -> None:
        plan = [plan_item("t1"), plan_item("t2", depends=["t1"])]
        assert guard_plan(plan, max_rounds=2) == [["t1"], ["t2"]]

    def test_guard_rejects_over_planning(self) -> None:
        # 9个任务超过MAX_TASKS=8，防止Supervisor过度规划。
        plan = [plan_item(f"t{i}") for i in range(1, 10)]
        with pytest.raises(ValueError, match="上限"):
            guard_plan(plan, max_rounds=4)


class TestInitialState:
    """验证初始state的键与Reducer声明的键一致。"""

    def test_initial_state_keys(self) -> None:
        state = initial_multi_agent_state("501", "退款到哪一步了？", "a" * 64)
        assert state["caseId"] == "501"
        assert state["basisHash"] == "a" * 64
        assert state["agentResults"] == {}
        assert state["evidencePool"] == []
        assert state["driftConflict"] is False
        assert state["supplementRounds"] == 0
