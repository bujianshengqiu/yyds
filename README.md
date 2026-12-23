# 清禾医药 · B2B 售后调查服务

面向医药电商客服的 Python 服务。客服选择一笔售后案件并提出问题，服务核对履约记录、政策条款和举证材料，返回带来源的调查报告，供客服判断当前进度和下一处理岗位。

[启动与运维](docs/operations.md) · [双引擎评测](docs/dual-engine-benchmark.md) · [模型降级与日志](docs/fallback-and-observability.md) · [历史设计记录](docs/history.md)

## 一笔退款调查如何完成

药店问“退货已经签收，为什么还没收到退款？”时，签收记录只能证明物流到达。调查还要核对验收结果和退款流水。若没有成功流水，报告不能声称已到账。政策条款可以解释处理条件，不能代替这笔交易的凭证。

```mermaid
flowchart TD
    A[客服提交案件和问题] --> B[FastAPI 校验输入]
    B --> C[Java IAM 身份核验与业务系统单案授权]
    C --> D{调查引擎}
    D -->|single 默认| E[单图工具调用]
    D -->|multi| F[Supervisor 规划与依赖检查]
    F --> G[履约事实]
    F --> H[合规检索]
    F --> I[材料识读]
    G & H & I --> J[证据汇总]
    E & J --> K[校验金额、阶段、动作与引用]
    K --> L{发布前复核授权与事实}
    L -->|通过| M[返回报告与来源]
    L -->|发生变化| N[停止发布并重新核查]
```

**调查权限只覆盖已授权案件。** 调查接口不执行退款、审批或结案。Java 业务系统负责提供交易事实。知识检索和视觉识读按请求、配置及授权启用。两个引擎共用[报告校验和发布前复核](app/services/case_investigation.py)。

## 快速验证

从仓库根目录执行。使用 Python 3.12 和 uv 0.12.24 至 0.13.x。下面的测试使用受控替身，适合在接入 Java 和真实模型前验证主流程。首次安装依赖需要访问软件源。

```powershell
uv sync --locked --extra rag --extra materials
uv run --no-sync pytest -q tests/case_investigation/test_engine_benchmark.py tests/case_investigation/test_model_fallback_observability.py tests/case_investigation/test_model_output_fence.py
```

本地联调还需要 Java IAM、业务服务和模型凭据。按[运维手册](docs/operations.md)配置后启动 **`app.investigation_main:app`**。本仓库不包含完整的 Java 后端或客服前端。

## 接口与调用约定

同步调查使用 `POST /api/ai/case-investigations`。请求头携带 `Authorization: Bearer <用户令牌>` 和 `X-Company-Id: <公司编号>`。以下为示例数据，联调时替换为当前用户有权访问的内部案件 ID。

```json
{
  "caseId": "54",
  "question": "退货是否已验收？目前有没有退款成功的流水？",
  "includeKnowledge": false,
  "materialIds": []
}
```

- `caseId` 是数字字符串。渠道订单号、售后展示编号和药品批号均不可代用。
- `includeKnowledge` 允许按需检索。每次最多指定 3 个材料 ID。字段类型和长度见[请求模型](app/schemas/case_investigation.py)。
- 同步请求成功时 HTTP 200 表示调查已完成。保存响应中的 `traceId` 用于排障。超时或复核失败时不要展示旧报告。

| 能力 | 路由前缀 | 代码入口 |
| --- | --- | --- |
| 同步调查 | `/api/ai/case-investigations` | [请求处理](app/api/case_investigations.py) |
| 后台调查 | `/api/ai/case-investigation-jobs` | [任务管理](app/api/investigation_jobs.py) |
| 诊断辅助 | `/api/ai/diagnosis-assists` | [初步排查](app/api/diagnosis_assists.py) |
| 多轮诊断 | `/api/ai/diagnosis-sessions` | [会话与人工交接](app/api/diagnosis_sessions.py) |
| 内部知识构建 | `/internal/ai/knowledge-builds` | [构建接口](app/knowledge/build_api.py) |

## 引擎选择与评测

`QH_INVESTIGATION_ENGINE_MODE` 默认值为 `single`。若需要分开处理履约、政策与图像证据，可在测试环境切换为 `multi`，检查[领域分工与编排](app/graphs/multi_agent/)。启用多 Agent 不会自动开启知识库或视觉模型。

上线前用同一批案件比较证据完整性、错误结论、拒绝发布行为、调用次数和延迟。先检查快照变化时能否停止发布，再比较成本。离线 Token 数为估算值，不能用来承诺线上费用或响应时间。

- [离线对照评测](docs/dual-engine-benchmark.md)覆盖退款、材料、复合申诉和快照变化。
- [真实模型评测](docs/live-model-benchmark.md)涉及外部请求和计费，使用经过授权的测试数据。
- [混合检索验收记录](docs/hybrid-retrieval-acceptance.md)用于核对召回来源与引用，记录中的环境和数据仅供参考。
