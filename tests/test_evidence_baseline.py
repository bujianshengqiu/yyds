"""使用同一组 JSON 案件对照证据筛选和退款结论，逐项核对证据编号与验收结果。"""

import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock


async def old_result(job):
    """参数: 一组共享的 JSON 输入。返回: 对照样本中筛出的证据列表或发布校验结果码。"""
    from app.services.call_service import CallService
    from app.services.report_service import ReportService

    data = job["input"]
    if job["kind"] == "projection":
        response = CallService(None, None, None).for_model(data, job["tool"])
        return sorted(item["evidenceId"] for item in response["facts"])

    # 把样本里的 E 短号还原成 evidenceId，再比较引用，确保两种写法指向同一条证据。
    candidate, evidence = data["candidate"], data["evidence"]
    for row in candidate["observations"] + candidate["nextActions"]:
        row["evidenceIds"] = [evidence[label]["evidenceId"] for label in row["evidenceIds"]]
    requirements = []
    for item in data["required"]:
        sources = [
            {field: evidence[label][field] for field in ("sourceKey", "sourceVersion", "fieldPath")}
            for label in item["evidenceIds"]
        ]
        requirements.append({"code": item["code"], "evidenceSources": sources})
    facts = list(evidence.values())
    receipt = {
        "complete": True,
        "projectionVersion": "CASE_BRIEF_V1",
        "basisHash": facts[0]["basisHash"],
        "allowedSuggestedActions": data["actions"],
        "requiredObservations": requirements,
    }
    repository = SimpleNamespace(
        evidence=AsyncMock(return_value=facts),
        tool_results=AsyncMock(return_value=[{"toolCode": "case-blockers", "payload": receipt}]),
    )
    try:
        await ReportService(repository, None, None).validate_report(
            "comparison", candidate, "退款结果怎样"
        )
    except Exception as error:
        if type(error).__module__ != "app.errors" or not hasattr(error, "code"):
            raise
        return error.code
    return "SUCCESS"


async def test_same_refund_and_evidence_scenarios_across_branches():
    """参数: 无。返回: 无，逐项核对五种查询与七种报告的结果。"""
    from app.errors import AppError
    from app.graphs.case_brief import prepare_evidence, verify_report
    from tests.history_probe import run_old_probe
    from tests.test_evidence_parity import (
        BASIS,
        TEXT_CASES,
        background_receipt,
        blocker_receipt,
        report_case,
    )

    jobs = [
        {"kind": "projection", "tool": "case-context", "input": background_receipt(size)}
        for size in (32, 33, 120)
    ]
    for pending in (False, True):
        jobs.append(
            {"kind": "projection", "tool": "case-blockers", "input": blocker_receipt(pending)}
        )
    for section, text, _ in TEXT_CASES:
        jobs.append({"kind": "report", "input": report_case(section, text)})
    legacy = run_old_probe(__file__, jobs)
    for job, old in zip(jobs, legacy, strict=True):
        if job["kind"] == "projection":
            packet = job["input"]
            store = SimpleNamespace(evidence=AsyncMock(return_value=packet["facts"]))
            runtime = SimpleNamespace(context={"store": store, "run": {"run_id": "comparison"}})
            view = await prepare_evidence(
                {"basis": BASIS, "receipts": {job["tool"]: packet}}, runtime
            )
            assert sorted(f["evidenceId"] for f in view["evidence"].values()) == old
        else:
            try:
                verify_report(job["input"])
                result = "SUCCESS"
            except AppError as error:
                result = error.code
            assert result == old


if __name__ == "__main__":
    # 隔离的解释器从标准输入接收合成样本，输出本次对照使用的结果。
    print(json.dumps([asyncio.run(old_result(job)) for job in json.load(sys.stdin)]))
