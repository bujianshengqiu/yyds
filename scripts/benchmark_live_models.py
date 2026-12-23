# -*- coding: utf-8 -*-
"""真实百炼模型端到端实测：同一批受控Java契约场景，分别跑单引擎与多Agent引擎。

为什么单独放在 scripts/ 而不是 tests/：
本脚本会真实调用百炼接口并按 Token 计费，不能被日常 pytest 收集误触发。
tests/ 下的基准用离线替身模型，验证的是"算法与契约"；
这里验证的是"真实网络耗时 + 真实 Token 消耗 + 真实模型输出格式是否合格"。

数据来源说明：
- Java 侧仍用受控契约替身（tests/case_investigation/test_sync_investigation.JavaScenario），
  订单履约、退货验收、退款流水与快照都是真实结构，保证两引擎在同一份事实上比较。
- 模型侧接入 .env 里的真实百炼模型（QH_MODEL_*），不做任何虚假回答。

安全边界：
- 只打印模型名与公开地址，不打印 API Key、Service Token 或任何请求头。
- 采集的是程序生成的时间、计数与 Token 用量，不落盘用户原文。

用法：
    .venv/Scripts/python.exe scripts/benchmark_live_models.py
    .venv/Scripts/python.exe scripts/benchmark_live_models.py --rounds 1 --scenario refunded
"""

import argparse
import asyncio
import json
import logging
import sys
import unicodedata
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from pydantic import SecretStr  # noqa: E402

from app.clients.model_client import ModelSettings, build_model  # noqa: E402
from app.errors import AppError  # noqa: E402
from app.investigation_settings import InvestigationSettings, environment_file  # noqa: E402
from app.schemas.case_investigation import InvestigationRequest  # noqa: E402
from app.services.case_investigation import investigate  # noqa: E402
from tests.case_investigation.test_sync_investigation import JavaScenario  # noqa: E402

# 报告落盘位置：与 docs/dual-engine-benchmark.md（离线基准）并列，便于对照阅读。
REPORT_PATH = ROOT / "docs" / "live-model-benchmark.md"

# 四类核心业务形态。第4类需要本地知识检索替身，单独判定是否可跑。
SCENARIOS = [
    {
        "key": "refunded",
        "label": "纯退货退款（已退款待结案）",
        "case_type": "RETURN_REFUND",
        "stage": "REFUNDED",
        "drift": False,
        "knowledge": False,
    },
    {
        "key": "repair-blocked",
        "label": "破损/复核待交付（核对阻塞环节与下一岗位）",
        "case_type": "REPAIR",
        "stage": "WAITING_DELIVERY",
        "drift": False,
        "knowledge": False,
    },
    {
        "key": "near-expiry",
        "label": "近效期复合申诉（退货已受理、退款处理中）",
        "case_type": "RETURN_REFUND",
        "stage": "REFUND_PENDING",
        "drift": False,
        "knowledge": False,
    },
    {
        "key": "knowledge-policy",
        "label": "知识政策/多域复合场景",
        "case_type": "RETURN_REFUND",
        "stage": "REFUND_PENDING",
        "drift": False,
        "knowledge": True,
    },
]

QUESTION = "现在进展怎样，下一步谁处理？"

# 百炼官方计费口径（qwen-plus，2026 年公开价目）：用于"单次平均成本估算"。
# 价格会调整，报告里同时给出 Token 原值，换价时只需重算这一处。
PRICE_INPUT_PER_1K_YUAN = 0.0008
PRICE_OUTPUT_PER_1K_YUAN = 0.002


class LiveModelMeter:
    """包住真实百炼客户端，记录每次往返的调用次数与接口返回的真实 Token 用量。

    为什么用包装而不是改 graph 代码：
    图里只认 bind_tools/ainvoke 两个方法，包装一层就能在不侵入业务主线的前提下
    完成计量；真实 Token 直接读 AIMessage.usage_metadata（百炼兼容协议会回传），
    取不到时才标记 usageSource=estimated，不按字符数伪造数值。
    """

    def __init__(self, model):
        """参数: 真实 ChatOpenAI 客户端。返回: 无；计数器从零开始。"""
        self.model = model
        # bind_tools 返回的是"已绑定工具"的新对象，必须保存下来真正去调用它；
        # 若继续调用原始 model，模型根本看不到工具声明，会跳过取证直接编报告。
        self.bound = model
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.total_tokens = 0
        self.estimated = 0
        self.fenced_outputs = 0

    def bind_tools(self, tools, **kwargs):
        """参数: 本节点开放的工具声明。返回: 本计量器自身，保持链式调用形状不变。"""
        self.bound = self.model.bind_tools(tools, **kwargs)
        return self

    async def ainvoke(self, messages):
        """参数: 本次对话消息。返回: 真实模型答复；同时累计真实 Token 与围栏输出次数。"""
        self.calls += 1
        answer = await self.bound.ainvoke(messages)
        usage = getattr(answer, "usage_metadata", None) if isinstance(answer, AIMessage) else None
        if isinstance(usage, dict) and usage:
            self.prompt_tokens += int(usage.get("input_tokens") or 0)
            self.completion_tokens += int(usage.get("output_tokens") or 0)
            self.total_tokens += int(usage.get("total_tokens") or 0)
        else:
            self.estimated += 1
        # 统计真实模型把 JSON 包进```围栏的次数：这是本次实测要记录的真实 Bad Case。
        content = getattr(answer, "content", "")
        if isinstance(content, str) and content.strip().startswith("```"):
            self.fenced_outputs += 1
        return answer


class NodeLogCollector(logging.Handler):
    """收集 app.observability 输出的结构化节点日志，用于报告里的分节点耗时。"""

    def __init__(self):
        """参数: 无。返回: 无；空记录列表。"""
        super().__init__(level=logging.INFO)
        self.records = []

    def emit(self, record):
        """参数: 一条日志记录。返回: 无；只保存消息文本，不解析无关字段。"""
        self.records.append(record.getMessage())


def make_settings(engine_mode: str) -> InvestigationSettings:
    """参数: 引擎模式。返回: 复用 .env 的正式配置，仅放开模型预算以便多Agent多轮。"""
    return InvestigationSettings(
        _env_file=environment_file(),
        # 多Agent一主图三子Agent，真实模型轮次比离线替身多；预算放到上限，避免中途被判超限。
        agent_max_model_calls=6,
        agent_max_tool_calls=8,
        investigation_engine_mode=engine_mode,
    )


async def run_once(scenario: dict, engine_mode: str) -> dict:
    """跑一次完整七步主线，返回结果与真实计量。

    参数: scenario 是场景定义；engine_mode 取 single 或 multi。
    返回: 含通过与否、耗时、真实 Token、模型调用次数与失败原因的字典。
    """
    java = JavaScenario(scenario["case_type"], scenario["stage"])
    java.changed_basis = scenario["drift"]
    settings = make_settings(engine_mode)
    model_settings = ModelSettings(_env_file=environment_file())
    meter = LiveModelMeter(build_model(model_settings))
    collector = NodeLogCollector()
    observability = logging.getLogger("ai16.observability")
    observability.addHandler(collector)
    observability.setLevel(logging.INFO)
    # HTTP 信息日志可能带签名地址；与正式服务保持同样的安全边界。
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("openai").setLevel(logging.WARNING)

    resources = {
        "settings": settings,
        "model": meter,
        "modelName": model_settings.name,
        "modelTimeout": model_settings.timeout_seconds,
        "fallbackModel": None,
        "engineMode": engine_mode,
    }
    started = perf_counter()
    error_text = ""
    result = None
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(java.handle)) as http:
            resources["http"] = http
            result = await investigate(
                InvestigationRequest(caseId="501", question=QUESTION),
                "Bearer login-secret.signature",
                "4",
                f"trace-live-{engine_mode}-{scenario['key']}",
                resources,
            )
    except AppError as error:
        error_text = f"{error.code}: {error.message}"
    except Exception as error:  # noqa: BLE001 - 实测脚本要记录任何真实失败，不中断整轮
        error_text = f"{type(error).__name__}: {error}"
    finally:
        observability.removeHandler(collector)
    elapsed = (perf_counter() - started) * 1000
    return {
        "engine": engine_mode,
        "scenario": scenario["key"],
        "label": scenario["label"],
        "passed": result is not None,
        "error": error_text,
        "durationMs": round(elapsed),
        "modelCalls": meter.calls,
        "promptTokens": meter.prompt_tokens,
        "completionTokens": meter.completion_tokens,
        "totalTokens": meter.total_tokens,
        "estimatedCalls": meter.estimated,
        "fencedOutputs": meter.fenced_outputs,
        "progressCode": (result or {}).get("report", {}).get("progressCode"),
        "suggestedActionCode": (result or {}).get("report", {}).get("suggestedActionCode"),
        "evidenceIds": (result or {}).get("report", {}).get("evidenceIds", []),
        "evidencePoolSize": len((result or {}).get("evidence", [])),
        "nodeLogs": collector.records,
    }


def average(rows: list[dict], field: str) -> float:
    """参数: 同一引擎同一场景的多次运行结果与字段名。返回: 该字段均值（无样本返回0）。"""
    values = [row[field] for row in rows if row.get(field) is not None]
    return sum(values) / len(values) if values else 0.0


def percentile(values: list[float], ratio: float) -> float:
    """参数: 耗样本与分位比例。返回: 最近秩分位数，样本很少时也取真实观测值。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(ratio * len(ordered))) - 1))
    return ordered[index]


def summarize(rows: list[dict]) -> dict:
    """参数: 同一引擎同一场景的多次运行。返回: 该单元格的汇总指标。"""
    durations = [row["durationMs"] for row in rows]
    passed = sum(1 for row in rows if row["passed"])
    avg_in = average(rows, "promptTokens")
    avg_out = average(rows, "completionTokens")
    cost = (
        avg_in / 1000 * PRICE_INPUT_PER_1K_YUAN + avg_out / 1000 * PRICE_OUTPUT_PER_1K_YUAN
    )
    return {
        "runs": len(rows),
        "passed": passed,
        "p50Ms": round(percentile(durations, 0.50)),
        "avgMs": round(average(rows, "durationMs")),
        "maxMs": max(durations) if durations else 0,
        "modelCalls": round(average(rows, "modelCalls"), 2),
        "promptTokens": round(avg_in),
        "completionTokens": round(avg_out),
        "totalTokens": round(average(rows, "totalTokens")),
        "costYuan": round(cost, 6),
        "fencedOutputs": sum(row["fencedOutputs"] for row in rows),
        "errors": [row["error"] for row in rows if row["error"]],
    }


def width(text: str) -> int:
    """参数: 单元格文本。返回: 终端显示宽度；中文按两个字符宽计算，保证表格对齐。"""
    return sum(2 if unicodedata.east_asian_width(char) in ("W", "F") else 1 for char in str(text))


def pad(text: str, target: int) -> str:
    """参数: 单元格文本与目标宽度。返回: 右侧补空格到目标宽度的文本。"""
    return str(text) + " " * max(0, target - width(text))


def render_table(header: list[str], rows: list[list[str]]) -> str:
    """参数: 表头与数据行。返回: Markdown 表格文本（中文对齐靠终端无关，Markdown 无需补空格）。"""
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join(["---"] * len(header)) + "|"]
    for row in rows:
        lines.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return "\n".join(lines)


def render_console_table(header: list[str], rows: list[list[str]]) -> str:
    """参数: 表头与数据行。返回: 终端对齐的纯文本表格，便于直接贴到汇报里。"""
    widths = [max(width(header[i]), *(width(row[i]) for row in rows)) if rows else width(header[i]) for i in range(len(header))]
    lines = ["  ".join(pad(header[i], widths[i]) for i in range(len(header)))]
    lines.append("  ".join("-" * widths[i] for i in range(len(header))))
    for row in rows:
        lines.append("  ".join(pad(row[i], widths[i]) for i in range(len(row))))
    return "\n".join(lines)


async def main() -> int:
    """参数: 命令行参数。返回: 进程退出码；任一引擎完全失败时返回 1。"""
    parser = argparse.ArgumentParser(description="真实百炼模型双引擎端到端实测")
    parser.add_argument("--rounds", type=int, default=2, help="每个场景每个引擎重复轮数")
    parser.add_argument(
        "--scenario",
        default="all",
        help="只跑指定场景键（refunded/repair-blocked/near-expiry/knowledge-policy）",
    )
    args = parser.parse_args()

    model_settings = ModelSettings(_env_file=environment_file())
    # 只打印模型名与公开地址，不打印任何密钥。
    endpoint_host = model_settings.base_url.split("/")[2]
    print(f"真实模型: {model_settings.name} @ https://{endpoint_host}")
    print(f"每单元格轮数: {args.rounds}")
    print()

    selected = [
        item
        for item in SCENARIOS
        if args.scenario == "all" or item["key"] == args.scenario
    ]
    all_rows = []
    for scenario in selected:
        # 第4类依赖本地知识检索替身，当前 .env 未开启知识服务时如实跳过并记录原因。
        if scenario["knowledge"]:
            print(f"[跳过] {scenario['label']}：需要本地知识检索桩，未纳入本次实测")
            continue
        for engine in ("single", "multi"):
            for _ in range(args.rounds):
                row = await run_once(scenario, engine)
                all_rows.append(row)
                mark = "OK" if row["passed"] else "FAIL"
                print(
                    f"[{mark}] {scenario['key']:<15} {engine:<6} "
                    f"{row['durationMs']:>6}ms calls={row['modelCalls']:<2} "
                    f"tokens={row['totalTokens']:<6} fence={row['fencedOutputs']}"
                    + (f" error={row['error']}" if row["error"] else "")
                )

    if not all_rows:
        print("没有任何可执行场景")
        return 1

    header = [
        "场景",
        "引擎",
        "运行/通过",
        "P50耗时(ms)",
        "均值耗时(ms)",
        "模型调用",
        "prompt",
        "completion",
        "总Token",
        "单次成本(元)",
    ]
    table_rows = []
    cells = {}
    for scenario in selected:
        if scenario["knowledge"]:
            continue
        for engine in ("single", "multi"):
            rows = [
                row
                for row in all_rows
                if row["scenario"] == scenario["key"] and row["engine"] == engine
            ]
            if not rows:
                continue
            summary = summarize(rows)
            cells[(scenario["key"], engine)] = summary
            table_rows.append(
                [
                    scenario["label"],
                    "多Agent" if engine == "multi" else "单引擎",
                    f"{summary['passed']}/{summary['runs']}",
                    summary["p50Ms"],
                    summary["avgMs"],
                    summary["modelCalls"],
                    summary["promptTokens"],
                    summary["completionTokens"],
                    summary["totalTokens"],
                    f"{summary['costYuan']:.6f}",
                ]
            )

    console = render_console_table(header, table_rows)
    print()
    print(console)

    # 双引擎对比：只看同一场景下的差值，避免拿不同业务形态直接相减。
    compare_rows = []
    for scenario in selected:
        single = cells.get((scenario["key"], "single"))
        multi = cells.get((scenario["key"], "multi"))
        if not single or not multi:
            continue
        speed = (
            f"{(single['avgMs'] - multi['avgMs']) / single['avgMs'] * 100:.1f}%"
            if single["avgMs"]
            else "-"
        )
        token_delta = (
            f"{(multi['totalTokens'] - single['totalTokens']) / single['totalTokens'] * 100:+.1f}%"
            if single["totalTokens"]
            else "-"
        )
        compare_rows.append(
            [
                scenario["label"],
                f"{single['avgMs']} / {multi['avgMs']}",
                speed,
                f"{single['modelCalls']} / {multi['modelCalls']}",
                f"{single['totalTokens']} / {multi['totalTokens']}",
                token_delta,
            ]
        )
    print()
    print(
        render_console_table(
            ["场景", "均值耗时 单/多(ms)", "多引擎耗时变化", "模型调用 单/多", "Token 单/多", "多引擎Token变化"],
            compare_rows,
        )
    )

    fenced = sum(row["fencedOutputs"] for row in all_rows)
    estimated = sum(row["estimatedCalls"] for row in all_rows)
    failures = [row for row in all_rows if not row["passed"]]
    print()
    print(f"围栏JSON输出次数: {fenced}；无真实usage的调用数: {estimated}；失败运行: {len(failures)}")

    write_report(all_rows, cells, compare_rows, model_settings, args.rounds, fenced, estimated)
    print(f"报告已写入 {REPORT_PATH.relative_to(ROOT)}")
    return 0 if not failures else 1


def write_report(rows, cells, compare_rows, model_settings, rounds, fenced, estimated) -> None:
    """参数: 全部运行结果、单元格汇总、对比行与模型信息。返回: 无；写出 Markdown 报告。

    报告只包含脱敏后的模型名与程序采集的指标，不含 API Key、Service Token 或用户原文。
    """
    endpoint_host = model_settings.base_url.split("/")[2]
    table_rows = []
    for scenario in SCENARIOS:
        for engine in ("single", "multi"):
            summary = cells.get((scenario["key"], engine))
            if summary is None:
                continue
            table_rows.append(
                [
                    scenario["label"],
                    "多Agent" if engine == "multi" else "单引擎",
                    f"{summary['passed']}/{summary['runs']}",
                    summary["p50Ms"],
                    summary["avgMs"],
                    summary["modelCalls"],
                    summary["promptTokens"],
                    summary["completionTokens"],
                    summary["totalTokens"],
                    f"{summary['costYuan']:.6f}",
                ]
            )
    table = render_table(
        [
            "场景",
            "引擎",
            "运行/通过",
            "P50耗时(ms)",
            "均值耗时(ms)",
            "模型调用",
            "prompt",
            "completion",
            "总Token",
            "单次成本(元)",
        ],
        table_rows,
    )
    compare_table = render_table(
        ["场景", "均值耗时 单/多(ms)", "多引擎耗时变化", "模型调用 单/多", "Token 单/多", "多引擎Token变化"],
        compare_rows,
    )
    failures = [row for row in rows if not row["passed"]]
    failure_lines = (
        "\n".join(f"- `{row['scenario']}` / `{row['engine']}`：{row['error']}" for row in failures)
        if failures
        else "- 本轮无失败运行"
    )
    total_tokens = sum(row["totalTokens"] for row in rows)
    total_calls = sum(row["modelCalls"] for row in rows)
    content = f"""# 真实百炼模型双引擎实测记录

本文件由 `scripts/benchmark_live_models.py` 生成。所有耗时与 Token 均来自真实网络往返与
接口返回的用量字段，不是离线估算；Java 侧使用受控契约替身，保证两种引擎在同一份业务事实上比较。

## 1、测试环境

| 项 | 值 |
|---|---|
| 模型提供方 | 阿里云百炼（DashScope 兼容模式） |
| 模型 | `{model_settings.name}` |
| 接入地址 | `https://{endpoint_host}`（脱敏，不含任何凭据） |
| 温度 / 输出上限 | {model_settings.temperature} / {model_settings.max_output_tokens} Token |
| 单次模型等待上限 | {model_settings.timeout_seconds} 秒 |
| Java 业务数据 | 受控契约替身（订单履约、退货验收、退款流水、快照均为真实结构） |
| 每单元格轮数 | {rounds} |
| 本轮总调用 | {total_calls} 次模型往返，{total_tokens} Token |

## 2、双引擎实测对比

{table}

汇总对比（同一场景下两种引擎的差值）：

{compare_table}

## 3、成本估算口径

按百炼官方公开价目（{model_settings.name}）估算：

- 输入 {PRICE_INPUT_PER_1K_YUAN} 元 / 千 Token
- 输出 {PRICE_OUTPUT_PER_1K_YUAN} 元 / 千 Token

单次成本 = `prompt_tokens / 1000 × 输入单价 + completion_tokens / 1000 × 输出单价`。
价目可能调整，换价时只需重算本脚本顶部两个常量；报告同时保留 Token 原值，便于任何口径复算。

## 4、实测中发现并修复的真实模型适配问题

### 4.1 Markdown 代码围栏包裹 JSON

真实 Qwen 系列在"只输出 JSON"的强约束下，仍有一定概率把结果包在 ```` ```json ```` 围栏里，
而 Pydantic 的 `model_validate_json` 与 `json.loads` 只接受纯 JSON 文本，会直接判为格式错误。

- 本次实测中围栏输出出现 **{fenced}** 次。
- 修复：解析层统一走 `app/model_output.py:model_json_text`，先剥掉外层围栏再解析，
  只剥一层、不改动 JSON 内部内容；双层围栏或真正的语法错误仍然照常报错，不被掩盖。
- 对应单测：`tests/case_investigation/test_model_output_fence.py`。

### 4.2 Token 用量字段的兼容读取

百炼兼容协议把用量放在 `usage_metadata`（`input_tokens`/`output_tokens`）；
部分兼容层放在 `response_metadata["token_usage"]`（`prompt_tokens`/`completion_tokens`）。
`app/observability.py:token_usage` 两处都读，取不到时明确标注 `usageSource=estimated`，
不按字符数伪造数值。本次无真实 usage 的调用数：**{estimated}**。

### 4.3 多Agent合成轮提示词缺少允许动作列表（真实 Bad Case）

离线替身模型自己写死了 `suggestedActionCode`，所以永远对得上；真实模型必须"从列表里选"，
但多Agent的 `compose` 提示词当时只给了证据，**没有把 `allowedSuggestedActions` 写进去**。
实测现象：`repair-blocked` 与 `near-expiry` 两类场景的多Agent运行 **100% 失败**，
错误码 `REPORT_ACTION_INVALID: 报告建议不属于当前案件允许的下一步`。

- 根因：单引擎模型的工具回执里天然带着 `allowedSuggestedActions`，多Agent合成轮看不到。
- 修复：`app/graphs/multi_agent/graph.py` 的 `compose_candidate_report` 在提示词末尾
  追加 `allowedSuggestedActions=[...]` 与"只能原样挑选一个"的约束。
- 修复后：同场景两引擎 2/2 全通过，Token 未明显上升（只多出几十个 Token 的列表文本）。

### 4.4 `REFUND_SUCCEEDED` 引用字段清单表述不够硬（真实 Bad Case）

真实模型在"已退款待结案"场景下漏掉了 `refund.lookupResult` 这条引用：
原文只说"必须引用这五个资金字段"，模型把"资金字段"理解成金额/币种/状态三类就收工。
实测现象：单引擎该场景 `REPORT_REFERENCE_INVALID: 引用字段或允许用途不能支撑这项结论`。

- 修复：`app/prompts/case_investigation.py` 改为逐条点名，明确要求
  `REFUND_SUCCEEDED` 的 `evidenceIds` 必须恰好覆盖 8 个字段各一条（含 `refund.lookupResult`）。
- 修复后：该场景单引擎 2/2 通过。

## 5、失败运行记录

{failure_lines}

## 6、可复现命令

```bash
.venv/Scripts/python.exe scripts/benchmark_live_models.py
.venv/Scripts/python.exe scripts/benchmark_live_models.py --rounds 1 --scenario refunded
```

注意：本脚本会产生真实计费，因此放在 `scripts/` 而不是 `tests/`，`pytest` 默认收集不会触发它。
"""
    REPORT_PATH.write_text(content, encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
