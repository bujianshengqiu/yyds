# 案件调查服务运行手册

[返回项目首页](../README.md) · [配置模板](../.env.example) · [运行时资源](../app/investigation_resources.py)

## 1. 从同步调查开始

在仓库根目录完成[依赖安装](../README.md)。以下命令使用 PowerShell。已有配置时保留原文件。

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

默认从仓库根目录读取 `.env`。调查服务可用 `QH_ENV_FILE` 指定其他文件。逐项替换模板中的示例值，生产凭据通过部署环境注入。

| 配置 | 核对项 |
| --- | --- |
| `QH_IAM_BASE_URL`、`QH_BUSINESS_BASE_URL` | 指向同一环境的 Java 服务，确认网络可达 |
| `QH_AI_SERVICE_TOKEN` | 与业务服务约定的内部凭据，不能发给浏览器 |
| `QH_MODEL_NAME`、`QH_MODEL_API_KEY` | 模型已开通且有可用额度。用户令牌与模型密钥分开管理 |
| `QH_MODEL_BASE_URL`、`QH_MODEL_ALLOWED_HOSTS` | 检查 HTTPS 地址及域名白名单，列表按 JSON 数组填写 |
| `QH_CORS_ORIGINS` | 仅列出获准访问的前端来源，包含协议和端口 |
| `QH_INVESTIGATION_ENGINE_MODE` | `single` 或 `multi`，默认 `single`。变更后重启 API 和相关 Worker |

首次联调关闭知识、材料、视觉和后台任务。同步事实调查无需启动 Worker。保持 `QH_DEBUG_TIMEOUTS_ENABLED=false`。

```powershell
uv run --no-sync uvicorn app.investigation_main:app --host 127.0.0.1 --port 8008 --loop asyncio:SelectorEventLoop
```

另开一个终端，检查路由是否注册。

```powershell
$schema = Invoke-RestMethod http://127.0.0.1:8008/openapi.json
if (-not $schema.paths.'/api/ai/case-investigations'.post) { throw '同步调查路由未加载' }
```

这个检查只覆盖 API 启动和路由注册。业务验收需用测试账号和已授权案件调用[首页示例](../README.md)，检查响应的 `code` 为 `SUCCESS`，并将 `data` 中的结论和来源与业务记录逐项核对。再使用无权访问该案的测试账号验证拒绝访问，确保响应不含案件事实。成功调用可能产生模型费用。

## 2. 按需启用能力

### 已有环境升级

新部署默认使用数据库 `qinghe_ai` 和业务 schema `qh_investigation`。已有环境应在升级前显式设置 `QH_PG_DATABASE` 和 `QH_PG_SCHEMA`，分别填入原库名和存放调查、知识表的原 schema 名。API 与相关 Worker 需一致。建表脚本使用新部署名称，自定义 schema 时先核对 SQL 中的目标名称，避免误建空表。此次更新不迁移存量数据。

切换版本前先排空旧调查任务，保留原版本处理旧检查点。测试库连接使用 `QH_TEST_DSN`。历史回归通过 `QH_BASELINE_REPO`、`QH_BASELINE_REF` 指定对照仓库和版本。离线工作台使用 `QH_APP_ENV=sandbox` 和 `QH_SANDBOX_MODE=true`，仅用于隔离环境。测试工作台接口前缀已统一为 `/workbench-api`，正式调查接口保持不变。

### 初始化依赖

先备份并检查目标库的已有结构。以下脚本路径相对于仓库根目录，按部署范围选取。已有环境先审查增量，避免重复初始化。

| 范围 | 准备工作 |
| --- | --- |
| 基础持久化 | 配置 `QH_PG_*` 和 `QH_STATE_AES_KEY_BASE64`。空库依次检查并执行 `sql/core/schema.sql`、`sql/core/checkpoints.sql` |
| 知识检索 | 依次执行 `sql/knowledge/knowledge.sql`、`sql/knowledge/search.sql`。配置 Milvus、对象存储、Embedding 和独立构建令牌，开启 `QH_KNOWLEDGE_ENABLED` |
| 材料识读 | 同步调查从 Java 读取标准页。开启 `QH_MATERIALS_ENABLED` 和 `QH_VISION_ENABLED`，核对视觉模型及材料授权。历史材料持久化和复核流程分别使用 `sql/materials/materials.sql`、`sql/review/review.sql` |
| 后台调查 | 执行 `sql/investigation_jobs/investigation_jobs.sql`，开启 `QH_INVESTIGATION_JOBS_ENABLED`。API 和 Worker 使用相同版本、配置与状态密钥 |
| 诊断会话与交接 | 依次核对 `sql/diagnosis_sessions/diagnosis_sessions.sql`、`sql/diagnosis_handoff/diagnosis_handoff.sql`，验收会话恢复与交接记录 |

新建混合检索集合时，由部署账号执行以下命令。应用账号只授予所需集合权限。建好集合后还需构建并发布资料版本，参见[检索验收](hybrid-retrieval-acceptance.md)。

```powershell
uv run --no-sync python -m app.knowledge.init_index --profile KB_BAILIAN_HYBRID_V2
```

按需在独立进程中启动相应 Worker。知识构建与案件执行使用不同的任务队列。

```powershell
# 后台调查
uv run --no-sync python -m app.jobs.worker
# 知识构建
uv run --no-sync python -m app.knowledge.worker
```

## 3. 测试和发布

知识相关用例首次运行时可能下载分词词表。隔离网络环境应在构建阶段预热，将缓存随部署制品交付，并为运行进程设置相同的缓存路径。其他索引使用的分词器以索引配置为准。

```powershell
$env:TIKTOKEN_CACHE_DIR = Join-Path $env:LOCALAPPDATA 'qinghe-tiktoken'
uv run --no-sync python -c "import tiktoken; print(tiktoken.get_encoding('cl100k_base').name)"
uv run --no-sync pytest -q tests/case_investigation -m "not integration and not live_model"
```

发布前记录提交号、引擎、模型、索引版本和数据库变更。先小范围验证普通退款、材料不清、授权失效和调查中状态变化。按引擎观察成功率、P95 延迟、模型降级次数、报告拦截原因和后台积压。日志以 `traceId` 串联请求，以 `runId` 定位调查。不要记录用户令牌、签名下载链接或原始举证材料。

## 4. 故障排查与回退

| 现象 | 操作 |
| --- | --- |
| 启动失败或接口不存在 | 检查 Python 版本、配置解析和启动模块。确认启动的是 `app.investigation_main` |
| 身份核验或授权失败 | 检查用户令牌、公司、岗位和单案授权。权限恢复后重新发起调查 |
| `INVESTIGATION_TIMEOUT` | 按请求类型检查普通、知识或材料总预算，再对照网关超时和各下游耗时。远端模型可能仍在执行，避免盲目重试 |
| `MODEL_TIMEOUT` / `MODEL_UNAVAILABLE` | 核对配额、提供方状态和[备用模型日志](fallback-and-observability.md)。鉴权失败先修正凭据 |
| `DRIFT_CONFLICT` | 取证期间事实已变化。丢弃旧候选报告，重新获取授权与最新事实 |
| 任务停滞 | 检查 Worker 存活、数据库连接、租约心跳和运行配置摘要。先核对外部调用是否已发出，再决定恢复方式 |

若问题只影响多 Agent，先暂停新任务分派，核对在途任务后将引擎切回 `single`，同步重启相关进程并复验。涉及版本变更时恢复匹配的 API、Worker 和配置，确认数据库兼容性。保留检查点和审计记录，不要强制跳过恢复校验。
