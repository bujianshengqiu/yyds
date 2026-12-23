# 真实百炼模型双引擎实测记录

本文件由 `scripts/benchmark_live_models.py` 生成。所有耗时与 Token 均来自真实网络往返与
接口返回的用量字段，不是离线估算；Java 侧使用受控契约替身，保证两种引擎在同一份业务事实上比较。

## 1、测试环境

| 项 | 值 |
|---|---|
| 模型提供方 | 阿里云百炼（DashScope 兼容模式） |
| 模型 | `qwen-plus` |
| 接入地址 | `https://dashscope.aliyuncs.com`（脱敏，不含任何凭据） |
| 温度 / 输出上限 | 0.0 / 2000 Token |
| 单次模型等待上限 | 45.0 秒 |
| Java 业务数据 | 受控契约替身（订单履约、退货验收、退款流水、快照均为真实结构） |
| 每单元格轮数 | 2 |
| 本轮总调用 | 28 次模型往返，95902 Token |

## 2、双引擎实测对比

| 场景 | 引擎 | 运行/通过 | P50耗时(ms) | 均值耗时(ms) | 模型调用 | prompt | completion | 总Token | 单次成本(元) |
|---|---|---|---|---|---|---|---|---|---|
| 纯退货退款（已退款待结案） | 单引擎 | 2/2 | 8303 | 8355 | 3.0 | 12994 | 311 | 13305 | 0.011017 |
| 纯退货退款（已退款待结案） | 多Agent | 2/2 | 8917 | 8932 | 2.0 | 4524 | 368 | 4892 | 0.004355 |
| 破损/复核待交付（核对阻塞环节与下一岗位） | 单引擎 | 2/2 | 5313 | 5327 | 2.0 | 7604 | 203 | 7807 | 0.006489 |
| 破损/复核待交付（核对阻塞环节与下一岗位） | 多Agent | 2/2 | 6148 | 6325 | 2.0 | 3946 | 254 | 4200 | 0.003666 |
| 近效期复合申诉（退货已受理、退款处理中） | 单引擎 | 2/2 | 7356 | 7518 | 3.0 | 12784 | 284 | 13068 | 0.010795 |
| 近效期复合申诉（退货已受理、退款处理中） | 多Agent | 2/2 | 7175 | 7640 | 2.0 | 4372 | 306 | 4678 | 0.004111 |

汇总对比（同一场景下两种引擎的差值）：

| 场景 | 均值耗时 单/多(ms) | 多引擎耗时变化 | 模型调用 单/多 | Token 单/多 | 多引擎Token变化 |
|---|---|---|---|---|---|
| 纯退货退款（已退款待结案） | 8355 / 8932 | -6.9% | 3.0 / 2.0 | 13305 / 4892 | -63.2% |
| 破损/复核待交付（核对阻塞环节与下一岗位） | 5327 / 6325 | -18.7% | 2.0 / 2.0 | 7807 / 4200 | -46.2% |
| 近效期复合申诉（退货已受理、退款处理中） | 7518 / 7640 | -1.6% | 3.0 / 2.0 | 13068 / 4678 | -64.2% |

## 3、成本估算口径

按百炼官方公开价目（qwen-plus）估算：

- 输入 0.0008 元 / 千 Token
- 输出 0.002 元 / 千 Token

单次成本 = `prompt_tokens / 1000 × 输入单价 + completion_tokens / 1000 × 输出单价`。
价目可能调整，换价时只需重算本脚本顶部两个常量；报告同时保留 Token 原值，便于任何口径复算。

## 4、实测中发现并修复的真实模型适配问题

### 4.1 Markdown 代码围栏包裹 JSON

真实 Qwen 系列在"只输出 JSON"的强约束下，仍有一定概率把结果包在 ```` ```json ```` 围栏里，
而 Pydantic 的 `model_validate_json` 与 `json.loads` 只接受纯 JSON 文本，会直接判为格式错误。

- 本次实测中围栏输出出现 **0** 次。
- 修复：解析层统一走 `app/model_output.py:model_json_text`，先剥掉外层围栏再解析，
  只剥一层、不改动 JSON 内部内容；双层围栏或真正的语法错误仍然照常报错，不被掩盖。
- 对应单测：`tests/case_investigation/test_model_output_fence.py`。

### 4.2 Token 用量字段的兼容读取

百炼兼容协议把用量放在 `usage_metadata`（`input_tokens`/`output_tokens`）；
部分兼容层放在 `response_metadata["token_usage"]`（`prompt_tokens`/`completion_tokens`）。
`app/observability.py:token_usage` 两处都读，取不到时明确标注 `usageSource=estimated`，
不按字符数伪造数值。本次无真实 usage 的调用数：**0**。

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

- 本轮无失败运行

## 6、可复现命令

```bash
.venv/Scripts/python.exe scripts/benchmark_live_models.py
.venv/Scripts/python.exe scripts/benchmark_live_models.py --rounds 1 --scenario refunded
```

注意：本脚本会产生真实计费，因此放在 `scripts/` 而不是 `tests/`，`pytest` 默认收集不会触发它。
