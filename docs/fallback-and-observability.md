# 备用模型清单与降级开关

本文件说明调用层的降级通道配置。**不要在本文档中记录任何真实密钥**；
`.env` 中的值不进入代码、日志、检查点或文档。

## 1、三项配置

| 环境变量 | 作用 | 默认值 |
|---|---|---|
| `QH_FALLBACK_MODEL_NAME` | 备用通道模型名 | 空（不启用） |
| `QH_FALLBACK_MODEL_BASE_URL` | 备用通道接入地址 | 空（不启用） |
| `QH_FALLBACK_MODEL_API_KEY` | 备用通道密钥 | 空（沿用主模型密钥） |

三项都留空时行为与只有主通道时完全一致，这是默认状态，不改变现有线上行为。

## 2、降级触发条件

只在主通道抛 `TimeoutError`，或抛 `openai.APIError` 且状态码属于
`{429, 500, 502, 503, 504}` 时才切换。
400/401/403 这类参数错误、鉴权失败、内容被拒**不降级**——换模型同样会失败，
只会把一次失败变成两次计费，还会掩盖真实原因。

## 3、降级行为

1. 记录一条 `WARNING` 日志：`traceId`、`runId`、`callKey`、`node`、`fallbackModel`、`errorType`。
2. 用备用通道重试 **1 次**（不无限重试）。
3. 备用通道同样失败时，抛出的错误码与文案与只配主通道时**完全一致**：
   - `MODEL_TIMEOUT`（HTTP 504）
   - `MODEL_UNAVAILABLE`（HTTP 503）

外层错误分类、PG 账本语义、重放安全性都不变。

## 4、实现位置

- `app/clients/model_client.py:fallback_needed` —— 判定是否值得降级。
- `app/clients/model_client.py:invoke_with_fallback` —— 统一调用入口，
  被 `app/graphs/case_investigation.py`（单引擎）与
  `app/graphs/multi_agent/graph.py`、`agents/erp_fact.py`、`agents/gsp_policy.py` 复用。
- `app/investigation_resources.py` —— 启动时按配置构造 `fallbackModel` 放入 `runtime`。
- 单测：`tests/case_investigation/test_model_fallback_observability.py`。

## 5、结构化观测日志字段

每次模型调用与每个图节点结束输出一行 `key=value` 日志，字段固定为：

`traceId`、`runId`、`caseId`、`engineMode`（single/multi）、`node`、
`durationMs`、`modelCalls`、`promptTokens`、`completionTokens`、`totalTokens`、`usedFallback`。

Token 取自模型返回的真实用量（`usage_metadata` 或 `response_metadata["token_usage"]`）；
取不到时标 `usageSource=estimated`，不按字符数伪造。
日志**不打印**用户原文、工具原始明细、任何请求头或 Token。
