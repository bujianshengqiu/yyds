# 第十天：诊断辅助Agent的停止与人工交接

当前分支为 `course17-day10`，在Day9的同一条七步Service与四节点图上继续。
客户连续两次答“不知道”时停止无效追问；客服也可以在等待反馈时主动结束，写明理由。
停止后按已保存记录整理背景、原问答、最后候选、待核实项与逐轮原文，不再请求模型总结。
这是交给人工核验的排查摘要，不创建Java复核委托，不确认根因或修改正式办理状态。

## 从这三条主线阅读

- 反馈：`api/diagnosis_sessions.py:continue_session` → `services/diagnosis_sessions.py:submit_turn`七步
  → `graphs/diagnosis_assist.py:execute_diagnosis`四节点；连续未知在`check_boundary`判断。
- 主动结束：`handoff_session` → `request_handoff` → `persistence/diagnosis_sessions.py:finish_handoff`。
  明确看到本人范围、短事务行锁、同编号同内容、当前版本及等待反馈条件。
- 查看交接：`view_session`先核验当前权限和各轮来源，再`build_handoff_summary`。
  候选与待核项标明所属轮次，引用用轮次、runId、evidenceId定位；过期时隐藏正文。

## 本日启动与验证

既有Day9表执行增量 `sql/course17-day10/diagnosis_handoff.sql`，只添加会话字段，不清空历史。
课堂库本次已更新；独立环境仍按Day9建表、Day10增量的顺序操作。

```powershell
uv run uvicorn app.investigation_main:app --host 127.0.0.1 --port 8008 --loop asyncio:SelectorEventLoop
```

不新增监听端口或诊断Worker。Java IAM、Business、Gateway和前端使用对应分支，知识配置沿用。
Windows Java命令行启动显式加 `-Dfile.encoding=UTF-8`，避免带中文的Nacos YAML被默认编码误读。

新增SQL文件用于已有会话增量；`tests/course17_day10`分别验证停止规则、摘要来源、HTTP输入与
真实数据库的幂等/版本/身份边界，`conftest.py`复用已有测试基础，不新增生产依赖或封装层。
数据库测试设置 `QH_DIAGNOSIS_TEST_DSN`，只允许专用 `_test` 库；课堂业务库只执行增量SQL。
真实页面操作与模型联调范围见配套Day10验收记录，不能用单元测试结果代替实际模型效果。

以下保留Day9及此前说明；其中“当前分支”均指对应阶段。

# 第九天：诊断辅助Agent的反馈与多轮排查

当前分支为 `course17-day09`，从第八天继续增加同一诊断入口的持久会话。
客服回答上一问 → 保存反馈 → 重新核对背景和资料 → 更新关注方向 → 提出未问过的问题。
“暂时不知道”保留未知；优先关注不等于确诊。危险描述或达到四轮上限时停止自动补问。

## 先沿七步，再看四节点

`app/api/diagnosis_sessions.py` 接收开始、反馈和查询；
`app/services/diagnosis_sessions.py:submit_turn` 显式展示七步：
核输入 → 核岗位 → 登记本轮 → 带历史排查 → 核对更新 → 复核依据 → 保存返回。
`app/persistence/diagnosis_sessions.py` 放直接SQL和短事务，不持锁等待模型。
这三份新文件分别承担HTTP、业务主线和数据库操作，没有增加中转包装层。

四节点继续在 `app/graphs/diagnosis_assist.py:execute_diagnosis`：
`load_context → check_boundary → retrieve_guides → draft_advice`。
节点3先重新核准上轮未决候选的片段，再用新反馈执行向量＋BM25＋RRF。
原文按当前许可从PostgreSQL重读，生成本轮证据编号；历史与新检索共享上下文预算。
节点4只带结构化历史，不把旧引用编号当成本轮证据，不保存JWT或授权凭据。

## 数据与启动

在现有AI数据库执行 `sql/course17-day09/diagnosis_sessions.sql`。
课堂虚拟机已经创建 `ai16_diagnosis.session` 与 `ai16_diagnosis.turn`；不需要重建旧表。
模型、Embedding、知识配置沿用第八天，不增加依赖或监听端口。

```powershell
uv run uvicorn app.investigation_main:app --host 127.0.0.1 --port 8008 --loop asyncio:SelectorEventLoop
```

Java、前端也使用 `course17-day09`。诊断多轮不需要启动案件Worker，导入新指引时才另启知识Worker。
配套《Day9-诊断辅助Agent反馈与多轮排查》及其assets操作清单使用独立案件68、69。
查询已有会话不调用模型；重复提交同一编号且输入相同返回原轮，失败或回执不明不自动重发。

`tests/course17_day09` 包含Service、真实ASGI路由、引用续读和专用PostgreSQL测试。
数据库测试需设置 `QH_DIAGNOSIS_TEST_DSN` 指向专用测试库，不能指向课堂业务库。

以下保留第八天及此前说明；“当前分支”“本日”均指对应阶段当时的功能。

# 第八天：诊断辅助Agent的型号确认与初步排查

当前分支为 `course17-day08`。本日新增第二个专业Agent的单轮入口，保留Day4～Day7案件调查。
页面“智能服务 → 诊断辅助”选择药品质量投诉案件，读取可信批号和药店原反映，检索客服诊断指引，
由百炼选择有依据的可能方向与一个安全补问。候选方向尚未证实，不自动发送消息或推进复核。

## 沿这条主线阅读

`api/diagnosis_assists.py:create_diagnosis` → `services/diagnosis_assist.py:diagnose`：
检查输入 → IAM岗位 → 单案授权 → 四节点图 → 完整原句核验 → 当前依据复核 → 页面结果。

`graphs/diagnosis_assist.py:execute_diagnosis` 的四节点是：
`load_context → check_boundary → retrieve_guides → draft_advice`。
危险描述与已完成复核先转人工；无获准资料时说明不足。正常分支复用第五天向量＋BM25＋RRF，
模型只选当前原文中的候选句和问句；`complete_quote`核对句界，局部上下文会明确提示。
本日程序控制读取和检索顺序，模型不自主循环调用工具；反馈、多轮候选更新在后续课程增加。

五份新增代码分别承担API、七步Service、四节点图、请求/候选字段、固定Prompt；
没有新增中转包装层。`tests/course17_day08`验证正常、拒绝、危险、无资料和错误引用。

## 启动与演示

沿用既有IAM、Business、Gateway与知识中间件；Java和前端也切到 `course17-day08`。
AI仍使用同一个API进程：

```powershell
uv run uvicorn app.investigation_main:app --host 127.0.0.1 --port 8008 --loop asyncio:SelectorEventLoop
```

可继续使用PyCharm“Qinghe Case Investigation API”。仅导入新资料才另启知识Worker；
诊断本日不进入Day7案件任务队列。无需新增数据库表、Milvus集合或生产依赖。

配套课件为《Day8-诊断辅助Agent型号确认与初步排查》，assets/Day8操作清单记录独立案件66
和已发布W20诊断资料。真实接口已通过百炼和引用校验；真实浏览器验收状态见配套验收记录。

以下保留第七天及此前说明；其中“当前分支”指该阶段当时使用的分支。

# 第七天：在同一条调查主线上加入后台执行、取消、续权与恢复

当前分支为 `course17-day07`，已衔接最新第六天代码与注释。继续使用七步业务思路和
`load_case → decide → execute_tools → collect_report` 四节点；保留同步入口，新增后台任务入口。
Day5 的向量＋BM25＋RRF 八步与命中优先的上下文补全、Day6 的材料六步都继续使用。

## 从页面到后台

`app/api/investigation_jobs.py` 接收请求 → `app/jobs/service.py` 核权、幂等登记并固定授权
→ PostgreSQL 保存 QUEUED → `app/jobs/worker.py` 领取 → 执行原来的四节点图 → 保存核验报告。
API 与 Worker 不通过函数互调，任务表是它们的交接点。

同步 `services/case_investigation.py:investigate` 保留原七步。
后台 `jobs/worker.py:investigate_claimed` 的七步是：恢复输入 → 核委托权限与依据 → 同一调查图
→ 核对报告 → 再核当前依据 → 组装同一报告 → 条件保存成功。本人登录核验在受理或续权时完成，
Worker 不保存员工 JWT，也不重新发送一个同步调查 HTTP 请求。

## 准备和启动

在现有 AI PostgreSQL 数据库执行 `sql/course17-day07/investigation_jobs.sql`，创建
`ai16_investigation.job` 和 `external_call`。SQL 可以重复执行，不修改 MySQL 课堂案件。
在本地 `.env` 打开 `QH_INVESTIGATION_JOBS_ENABLED=true`，API 与 Worker 使用同一配置。

```powershell
uv run uvicorn app.investigation_main:app --host 127.0.0.1 --port 8008 --loop asyncio:SelectorEventLoop
uv run python -m app.jobs.worker
```

两个命令分别在独立终端运行，也可使用已有 PyCharm API 和案件 Worker 运行配置。
知识构建仍由 `app.knowledge.worker` 完成，仅导入新知识时需要；它不领取案件调查任务。
原来的同步 `/api/ai/case-investigations` 保留，后台页面使用 `/api/ai/case-investigation-jobs`。

## 必须读懂的执行控制

- `jobs/store.py` 中 SQL 直接展示：只领取 QUEUED，使用行锁与 SKIP LOCKED，并取得租约和新执行代次。
- `version` 管理页面并发操作，`execution_epoch` 管理 Worker 写入资格。心跳只续租，不提高页面版本。
- `jobs/checkpoints.py` 在四节点完成后保存状态和下一节点；这是显式 JSON 检查点，没有使用原生 saver。
- CHAT、VISION、EMBEDDING 都先登记 DISPATCHED，响应确认后写为 CONFIRMED。恢复只能回放确定响应。
- 有未明外发记录时进入 UNKNOWN；不把未知结果当成普通失败自动重发。取消后迟到结果也不能发布。
- WAITING_AUTH 由本人续权，输入与依据不变才继续。业务、知识或材料变化则重新调查，不偷换原依据。
- 同一任务恢复可以复用已确认视觉响应；另建任务没有跨任务材料缓存。

材料的 `visionCalls` 和 `visionReplayCalls` 分别表示形成这份材料结果时实际外发与确认回放次数。
恢复完整检查点时保留原统计，不表示重启后新增费用；实际费用不能仅从页面计数推断。

`QH_DEBUG_TIMEOUTS_ENABLED=true` 时，API 与案件 Worker 共用有限的调试等待窗口；
任务累计执行预算及案件 Worker 租约也放宽到该窗口，避免停断点时被另一进程接管。
Java 单案授权仍独立到期；调试取消/租约恢复演示时应关闭调试开关，不能把长租约当作恢复失效。
知识构建 Worker 的租约不会跟随案件调试开关变化。

## 验证与故障演示

`tests/investigation_jobs` 包括任务 SQL、取消、续权、失权写入、确认回放与不明调用测试。
`test_day06_continuity.py` 在实际四节点与混合检索链中模拟中断，确认恢复保留BM25/RRF和原文引用。
真实 SQL 测试使用专用 `QH_JOB_TEST_DSN`，数据库名必须以 `_test` 结尾，不使用课堂案件。

```powershell
uv run python -m tests.investigation_jobs.fault_worker --run-id <独立排队任务UUID> --mode after-confirmation
uv run python -m tests.investigation_jobs.fault_worker --run-id <另一独立排队任务UUID> --mode after-dispatch
```

运行故障演示前停止普通案件 Worker。after-confirmation 确认真实模型回执后中断，恢复时回放。
after-dispatch 在登记外发意图后、真正发出前中断，只模拟无法证明请求结果的边界，不能描述为实际调用成功。
原页查看只重新核权取图，不再次调用模型。运行摘要变化后请创建新调查，不强行恢复不同版本的任务。

以下保留前三天已经完成的能力说明；关于启动、持久化和后台行为，以本节为准。

# 第六天：同一个案件调查 Agent，按需查事实、查指引、读材料

第六天阶段基于最新第五天的主线、注释和混合检索继续实现。
一次请求仍沿着第四天的七步 Service 和四节点 LangGraph 执行。第五天增加知识工具，
第六天再增加材料识读工具；型号、SN和截图日期由视觉模型提取，程序比较，客服核对原页。

## 材料能力如何接入

Service 第1步接受最多3份本案材料，第3步准备视觉资源；第4步的 `execute_tools` 按需调用
`app/materials/investigation.py:read_case_materials`，其六步是：确认选择 → 取得业务参考 →
固定材料授权 → 取齐标准页 → 视觉识读与程序比较 → 保存本请求结果。
第5步继续核验业务报告，第6步复核材料来源，第7步返回独立的材料结果和原页按钮。

`app/materials/investigation_reading.py:read_page` 只向视觉模型发送获准PNG和提取规则，
不发送期望SN；`compare_material` 按原业务记录比较。同一轮复用已识读结果，跨请求不冒充缓存。
Java持有MySQL材料登记与MinIO原件，返回固定标准页；材料本身不写PostgreSQL或Milvus。
这两种存储继续用于第五天的知识工具。材料识读不需要单独启动Worker。

启用 `QH_MATERIALS_ENABLED=true`、`QH_VISION_ENABLED=true`，视觉模型使用
`QH_VISION_MODEL=qwen3-vl-plus`；视觉Key未单独配置时复用已有聊天Key。
同步依赖使用 `uv sync --extra rag --extra materials`。Java还需启用材料授权与原页复核，
将渲染解释器、驱动和脚本配置为本机实际路径。正常调查材料预算240秒；显式本地调试开关
会放宽API、Java与视觉等待，仍保留权限核验和有限的模型次数。

## 先看不变的主线

1. `app/api/case_investigations.py:create_investigation`：接收案件、问题、知识开关，调用Service。
2. `app/services/case_investigation.py:investigate`：检查输入 → IAM岗位权限 → 单案授权 → 调查图 → 核对报告 → 发布前复核 → 返回。
3. `app/graphs/case_investigation.py:execute_investigation`：读取概况 → 模型决定 → 执行查询 → 再决定；无需查询时收集报告。

四个节点仍是 `load_case`、`decide`、`execute_tools`、`collect_report`。
勾选“允许查询知识指引”表示开放 `search_knowledge` 工具，模型可以根据问题选择使用，
并不代表每个进度问题都必须检索。未勾选时工具不可见，也不能通过伪造参数调用。

`resources` 在启动入口调用的 `investigation_resources()` 中创建，`runtime` 在 Service 单案授权后创建，`state` 在图函数中创建。
陌生API和自定义字段的来源、输入输出，写在第一次使用的位置；不需要跳转到新装配层。

## 知识导入的六步

先看 `app/knowledge/worker.py:process_build`：

1. 核对 Java 冻结的资料版本、来源和构建号。
2. 核对本次索引配置和 Milvus 集合，准备租约和资源。
3. 下载固定原件，按标题识别小节，用 LangChain 按长度和重叠切分，保存 PostgreSQL 原文与位置。
4. 调用百炼 Embedding，保存已确认向量和用量。
5. 把正文、元数据和已确认向量交给 LangChain Milvus `upsert`，回读核验完整清单。
6. 再核原件状态，标记构建 READY；Worker 回传 Java，之后仍需独立审核发布。

`build_queue.py:claim` 中直接写着领取条件和锁行SQL；`parser.py` 负责切分。
`vectors.py:upsert/search/search_bm25` 分别是写入、向量召回、关键词召回。
写入使用 `upsert` 保持重试幂等，并按本批次原文顺序复用 PostgreSQL 已确认的向量，不重复付费生成。

| 存储 | 保存什么 |
| --- | --- |
| MySQL | 资料归属、适用范围、审核状态、当前版本和buildId |
| MinIO | 上传的固定原始文件和对象版本 |
| PostgreSQL | 构建状态、加密全文和片段、位置、摘要、已确认向量和费用记录 |
| Milvus | 检索元数据、原始片段text、dense embedding，以及由text自动生成的BM25 sparse索引 |

Milvus 的 text 是检索副本。引用仍按获准的 buildId/chunkId 回到 PostgreSQL 核对原文、位置和完整小节。
新配置 `KB_BAILIAN_HYBRID_V2` 使用独立集合，历史集合、版本和引用保持可追溯。
同一授权范围中尚有未升级资料时明确报错，不能悄悄跳过它。

## Agent 按需检索的八步

从 `app/knowledge/investigation_search.py:search_for_investigation` 顺着编号看：

1. 校验检索词和知识许可，检查调用次数；同轮相同词复用已核验回执。
2. 按 Java 给出的全部 buildId 查询 PostgreSQL 目录，核对完整索引。
3. 调用Embedding生成问题向量；后台模式可回放已确认的相同调用。
4. 在相同权限和版本过滤范围内执行LangChain向量检索。
5. 同一检索词执行LangChain BM25检索，不再次请求Embedding。
6. 按片段身份和两路名次执行RRF融合。
7. 请Java再核候选版本和案件依据。
8. 按buildId/chunkId回查PG，先保留命中，再补整节或有限邻片，并登记原文引用与检索轨迹。

两路各取最多12个候选，RRF常数60，融合后最多12个，选前三个小节起点。
最多两轮不同检索，累计最多4片、2400本地token；命中优先，余量补上下文，不把局部片段描述为完整政策。
本阶段没有独立重排序模型。BM25正常未命中可以返回空列表，一路故障必须明确报错。

模型只能提出query。租户、型号、用途、受众、已发布版本和共享权限由Java及程序决定。
最终报告把业务事实和指引解释分开；引文逐字核对，解释草稿仍需客服确认。
查看本轮引用只展开已经返回的原文，不重新发起模型请求。

## 启动与页面验收

虚拟机需要 MySQL、Redis、Nacos、MinIO、ClamAV、PostgreSQL 和 Milvus。
Java启动 IAM、Business、Gateway，开启知识功能和构建投递开关。
Python沿用本项目 `.env`，安装已有的 `rag` 可选依赖，不增加新的生产依赖。

```powershell
uv sync --extra rag
# 由部署账号初始化新集合，再给应用账号该集合的必要读写权限；不要改用管理员常驻运行API。
uv run python -m app.knowledge.init_index --profile KB_BAILIAN_HYBRID_V2
# API与知识Worker分别运行。调查仍同步完成，知识Worker只处理资料构建。
uv run uvicorn app.investigation_main:app --host 127.0.0.1 --port 8008 --loop asyncio:SelectorEventLoop
uv run python -m app.knowledge.worker
```

首次准备知识库需执行 `sql/day02/knowledge.sql`、`sql/day02/search.sql`；现有课堂库已经建表时不要重复清空或重置。
本次混合检索没有新增PostgreSQL表，新增的是独立Milvus集合和新的资料版本。
知识开关是 `QH_KNOWLEDGE_ENABLED=true`；百炼向量凭据使用已有 `QH_BAILIAN_EMBEDDING_API_KEY`。
知识调查默认120秒、最多6轮模型和6次工具查询，均在 `InvestigationSettings` 中明确声明。

登录QINGHE的dataops，选择清禾销售公司，进入“智能服务 → 案件调查”。
案件52：`AFS-61666808209746D58F3D9B6EF76DF2A6`。

- 不勾选知识：问“这笔退款现在进行到哪一步，金额多少，下一步谁处理？”应只显示实际业务事实。
- 勾选知识：问“请先查询这笔退货退款的当前进度，再查阅公司发布的《W20 退款处理中说明与例外》。针对本案当前状态，财务下一步需要核对什么？客服应怎样向客户说明，哪些事项不能作出承诺？请附上指引中的对应原文。”
- 展开检索过程：分别看到向量候选、BM25候选、两路名次和RRF融合分。
- 展开原文引用：核对资料名称、版本、buildId、chunkId、行号和逐字原文；不能把指引当成本笔退款成功的凭证。

演示前读取案件当前状态；不推进渠道退款、复核交付或结案，也不使用前三天预留的课堂案例。
原有已发布资料需按“新版本 → 新构建 → 独立审核发布”升级；不能原地改历史buildId或只升级其中一份而漏掉其余获准资料。

真实环境的已发布版本、演示问题和验收记录见 [第五天混合检索验收说明](docs/Day5-混合检索验收说明.md)。

## 测试

```powershell
uv run pytest tests/case_investigation tests/knowledge
```

这些测试用受控回执覆盖错引用、越权、预算、两路故障、RRF和数据变化，不冒充真实模型验收。
需要专用数据库的测试必须配置测试库；真实页面演示使用上面的案件52和正常发布资料。

## 历史阶段资料

以下内容保留为历史参考。当前第五天入口、启动方式和阅读顺序以上文为准。

# 案件调查 Agent：从主动取证到人工交接

当前 `day05` 对应十四天版 Day12。`day01` 至 `day05` 是同一工程的五个连续阶段，分别对应 Day8 至 Day12。每个分支继承前一阶段，保留独立的中文提交。

| 分支 | 课件 | 已实现的核心业务 | 主线入口 |
|---|---|---|---|
| day01 | Day8 | 只读案件调查、主动工具选择、退款状态与同笔原号核验、带出处报告 | `app/services/runs.py:create_run` → `app/graphs/case_brief.py:investigate` |
| day02 | Day9 | 知识构建、原文与向量关联、两轮主动补查、完整小节与跨轮引用 | `app/knowledge/build_service.py`、`answer.py` |
| day03 | Day10 | 完整记录目录、逐笔读取、多笔退款与验收覆盖、后台恢复和本人控制 | `app/graphs/case_records.py`、`app/worker.py` |
| day04 | Day11 | 固定原件、逐页视觉识读、可信交付比较、标准页引用、双授权管理 | `app/materials/service.py`、`graph.py` |
| day05 | Day12 | 原值与人工意见分离、补件草稿、新材料新一轮、逐项核对与交接 | `app/review/service.py`、`rules.py` |

本工程沿用真实 Java 业务和现有任务表。课件中的独立 Demo 用来拆解思路，正式接口路径以本工程 `/docs` 为准；不会为了和 Demo 文件名一样，再创建一套任务系统或发布系统。材料识读和知识检索都是案件调查 Agent 的能力，不另算两个专业 Agent。

## 人工核对的完整主线

1. 先完成 Day11 材料任务，取得 SUCCEEDED 的原报告。报告中的型号、SN、页图和出处都已经固定；模型报告成功不等于材料审核通过。
2. 客服打开本任务的人工底稿。API分别核验 ai:case-brief 与 aftersale:operate，并确认两次返回同一租户、公司和本人；再查原请求回执、向材料服务核验当前双域查看权。系统建立一份独立的 `workbookId`，初始 `workbookVersion=1`，原任务和原报告不变。
3. 客服打开原页，逐个候选选择确认可见值、保持未知或撤销前次意见。确认可以更正识读错误，必须填写理由；人工值另存，机器值和原件摘要不覆盖。WITHDRAW是最新的一条意见，撤销后不会自动复活更早的确认。
4. 资料看不清或冲突无法消除时，填写补件原因与明确的拍摄要求，生成 OPEN 草稿。此时只在 AI 底稿登记，正式补件通知仍走 Java 现有业务入口。
5. 新材料通过 Java 上传与技术检查后，新建一笔材料任务。不要修改旧 runId 的材料清单。新任务成功后，将它关联原底稿和 OPEN 草稿；服务核验同租户、公司、本人、案件，并要求至少一份新的原件摘要。旧轮保留，新轮成为当前轮，草稿变为 RECEIVED。
6. 新一轮所有候选重新人工核对。旧轮判断不会替新图自动盖章。原轮已经 STALE 时，可以凭安全的草稿编号接入新报告；旧原文和人工理由仍按当前权限隐藏。
7. 本轮候选全部处理，型号和SN都与可信交付一致，且没有 OPEN 草稿，才能完成为 HANDOFF_READY。本轮已接收草稿变为 ACCEPTED。交接记录说明谁在何时基于哪一轮完成核对；这个状态不是 Java 的 READY_FOR_REVIEW，也不会自动审核材料、受理案件或执行退款。

每个写动作先核验当前售后操作权限，再查同请求号的成功回执，最后校验页面版本。只读查看不要求新增写权限。回执丢失时保持原请求号、原版本和原内容重试；不同内容复用原号直接冲突。事务内锁住本人底稿，追加一版加密历史并推进当前指针，一步失败就一起回滚。`workbookVersion`、`run.version` 和 Worker 的 `execution_epoch` 是不同用途，不能互相代用。

## 沿着代码读这一段

| 层次 | 文件与方法 | 要理解的内容 |
|---|---|---|
| 接口 | `app/api/reviews.py` | 接收动作与版本，直接调用对应服务，不在API里写办理逻辑 |
| 业务主线 | `app/review/service.py:open_workbook/get_workbook/change_workbook` | 本人身份、原回执、当前材料许可、短事务，按中文编号顺序阅读 |
| 核心规则 | `app/review/rules.py:apply_action` | 确认、保持未知、撤销、草稿、接新轮、完成各自的条件 |
| 事务与历史 | `app/review/store.py:apply_change` | 看得见的SELECT FOR UPDATE、幂等回执、版本校验、加密版本追加与头更新 |
| 当前展示 | `service.py:get_workbook/filtered_history` | 当前轮和旧轮分别核验，不能借新报告权限展示旧轮正文 |
| 页图引用 | `app/materials/service.py:get_page` | 取的是实际送模的标准页，当前双域许可通过才返回 |

新增 review 模块的三个文件分别承担业务顺序、普通规则和数据库事务；schema只定义输入，API只定义接口。没有新增 Worker、模型框架或底稿专用数据库。演示HTML和测试夹具留在 tests。必须先理解以上主线，再阅读固定格式的应用装配和响应模型。

## 启动与页面操作

已有 Day11 环境只需在同一 PostgreSQL 数据库执行 `sql/day05/review.sql`，再重启API。首次从空库开始则按以下顺序执行：

1. `sql/day01/schema.sql`、`sql/day01/checkpoints.sql`
2. `sql/day02/knowledge.sql`、`sql/day02/search.sql`
3. `sql/day04/materials.sql`
4. `sql/day05/review.sql`

Day03复用前两天表，无新建表脚本。每个SQL按首次引入分支存放；不要清空课堂库或更换原加密密钥。安装命令仍是 `uv sync --extra rag --extra materials`，其余配置见下方Day11说明及 `.env.example`。本次开发没有替你在课堂业务库执行新增DDL，也没有修改本地密钥。

API运行 `uv run uvicorn app.main:app --host 127.0.0.1 --port 8008`，案件Worker运行 `uv run python -m app.worker`。只有构建知识资料时才需要额外启动知识Worker。新材料识读开关控制新受理和执行；关闭后，已存在任务仍保留当前查看与撤权所需的Java客户端。

本机演示工作台：

```powershell
uv run uvicorn tests.material_investigation.workbench:app --host 127.0.0.1 --port 8009
```

打开 `http://127.0.0.1:8009/` 或 `/reviews`。用同时具有 ai:case-brief 和 aftersale:operate 的真实本人账号和公司登录，先按上半区完成材料核对，再在人工底稿区打开该runId：

- 清晰标签：逐候选打开原图、确认值和理由，刷新看到可完成，再完成交接。
- 遮挡标签：SN保持未知，填写“补拍完整标签且SN无遮挡”的草稿；到Java上传新图，再发起新材料任务，将成功的新runId关联草稿；新候选重新确认后完成。
- 人工更正：保留机器原值，填入原图可见的正确值；查看追加历史，撤销后应恢复为待核对，不恢复更早意见。
- 回执丢失：按页面保留的原命令重试，底稿版本只增加一次；另一窗口持有旧版本再提交应冲突。
- 原材料变化：旧报告正文隐藏；底稿仍显示可以关联的草稿安全编号，允许用本人同案的新成功报告继续。

该工作台调用真实接口，不预设模型成功结果。现有Vue业务页面继续负责正式材料复核、补件通知和受理。本工程没有擅自添加一个会自动改变Java正式状态的“完成”按钮。

## 自动化验收范围

外部Java和模型采用明确的协议替身；PNG/PDF解析、LangGraph、PostgreSQL存储和加密检查点使用真实实现。测试覆盖同号并发、旧版本覆盖、事务回滚、跨人跨案、旧来源失效、历史正文过滤、迟到模型响应、调用未知、候选遗漏与完整补件交接。另有HTTP整合测试直接使用Day11真实图产出的报告，进入人工核对并完成交接，确认机器结果和任务版本始终不变。

设置专用、名称以 `_test` 结尾的 `QH_DAY01_TEST_DSN` 后执行 `uv run pytest`。测试只在随机隔离schema中运行；不要使用课堂业务库作为测试库。两项可选历史项目对照测试还需要显式提供旧项目路径，未配置时跳过。自动化通过不代表已经使用当前Java进程和真实百炼模型做过现场演示。

下面保留Day11及之前阶段的具体流程，便于逐步回看。

# 案件调查 Agent：材料识读与药品核对

`day04` 对应十四天版 Day11，继承前三天的任务、知识检索与案件事实调查。新增的是同一 Agent 的材料能力，没有新增独立的业务 Agent，也没有另建任务队列。

## 本日主线怎样阅读

1. `app/api/materials.py` 接收案件、当前案件版本和一至三份材料编号。`app/materials/service.py:create_run` 先确认本人身份，再把固定输入与原任务同事务登记。
2. `authorize_pair` 分别申请标签原件和正式交付事实的许可。每拿到一份先落库，不能因另一份超时就丢掉已经发出的授权。
3. 原 `app/worker.py` 领取任务，进入 `app/materials/graph.py:investigate_material`。主线只有固定全部页面、逐页抄录、规则比较、核验后发布四步。
4. `prepare_pages` 通过 Java 获准地址下载固定原件，核对字节数、摘要和对象版本；`files.py` 使用 Pillow/PDFium 把全部页转为 PNG。保存原件摘要、页码、标准页摘要和加密页图。超过总页数就停止，不截取前几页形成部分结论。
5. `model.py:read_candidates` 通过 LangChain 发送当前页图和提取规则，保留所有候选、看不清和未发现。可信型号/SN 不放入视觉提示词，避免模型照抄标准答案。调用前记账，已确认响应可以恢复回放。
6. `rules.py:compare_fields` 将所有页的候选与唯一实际交付信息比较，得到 MATCH、MISMATCH、AMBIGUOUS 或 UNDETERMINED。多个批号、遮挡或缺少可信交付都不能猜成一致。
7. 发布前再核对双份授权和原依据。页面每次读取报告、打开标准页仍核对当前权限；执行许可到期不等于永久失去历史查看权。正式材料审核、保修判断、退款仍由业务系统办理。

必须理解的文件是 service、graph、files、rules，以及 store 中保存固定来源和页面的 SQL。客户端固定请求格式、应用装配与检查点驱动可在理清主线后阅读。新增 materials 模块是为了把原件下载、真实媒体处理、视觉提示词、普通比较规则和存储分别放在能直接找到的位置；不是在每一步外面再套转发层。

## 在已有环境增加本日能力

- 安装项目已经声明的依赖：`uv sync --extra rag --extra materials`。保留 rag，避免同步环境时移除前一天的依赖。
- 在原 PostgreSQL 数据库中执行 `sql/day04/materials.sql`。前三天的 SQL 保留，不能删除重建课堂表。新脚本增加固定材料输入、授权分项和标准页三张表，并有中文注释。
- 按 `.env.example` 增加 `QH_MATERIALS_ENABLED=true`、`QH_VISION_ENABLED=true`，设置视觉模型和 Java 实际材料桶、MinIO 地址。视觉 Key 留空时复用聊天 Key；不要把空示例覆盖本地已配密码或密钥。
- Java 必须已经开启材料授权功能，IAM、Business 正常运行，所选案件有真实原订单/交付依据。材料先通过现有业务页面上传和技术检查，使用 NAMEPLATE 的 PNG/JPEG/PDF，每份不超过 5 MiB、合计最多六页。
- 继续运行 `uv run uvicorn app.main:app --host 127.0.0.1 --port 8008` 和 `uv run python -m app.worker`。不启动额外材料 Worker。

## 演示与验收

本仓库附本机材料工作台，放在 tests，核心代码区不放演示替身：

```powershell
uv run uvicorn tests.material_investigation.workbench:app --host 127.0.0.1 --port 8009
```

打开 `http://127.0.0.1:8009/`，用本人真实账号登录，填写公司、案件 ID、刚查询的案件版本和真实材料 ID。提交后复制 runId，再查询报告，打开每一张实际送入视觉模型的标准页。该工作台使用真实 API 和 Worker，不预置模型答案；8008 API可供现有前端继续使用，8009工作台内也注册相同API，两个进程连接同一数据库。

先测清晰且一致的标签，再测不一致、遮挡、同页多个 SN、两页矛盾和超过六页。预期分别为 MATCH、MISMATCH、UNDETERMINED、AMBIGUOUS、AMBIGUOUS 和明确失败。不能将“成功生成候选报告”解释成“材料审核通过”。

取消先失效本地执行代次，再逐份撤回授权；续权只续原材料清单；换新图片必须新建请求。测试覆盖双授权只成功一份、回执不明、当前范围收窄、PDF全部页、图像摘要变化、模型回执回放和发布前事实变化。

自动化测试的 Java/模型外部回执使用协议替身，PNG/PDF是真实解析，数据库集成使用专用 `_test` 库临时 schema。没有因这些测试而修改课堂数据、发送真实视觉请求或自动审批材料。

下面保留此前阶段的流程和启动说明。

# 案件调查 Agent：逐笔取证与可靠后台执行

`day03` 对应十四天版课程的 Day10，继承案件调查与知识能力。这一天把“找到一条事实”推进到“完整调查本案的每条必要记录”，并讲清 API、Worker、授权、数据库和恢复怎样共同完成一次任务。

## 本日案件调查主线

1. 客服提交本案问题。API核对本人身份，用稳定请求编号登记任务，并取得Java单案许可。
2. Worker凭租约领取任务，取得同一依据下的完整获准快照。程序按来源记录与版本建立目录，不把未读取的目录项当成已经核实的结论。
3. 模型查看目录与已有事实，选择 `read_record` 继续查阅具体记录。该工具只从本次已验证快照中取数据，不接受任意SQL，不把来源编号拼成新Java接口。
4. 模型可以同轮查不同记录，再按结构化合同交卷。程序核对必答事项、每笔退款、验收状态以及所选证据的范围，漏掉成功的一笔也不能发布。
5. 程序按各条正式状态生成最后表述。一笔UNKNOWN和另一笔SUCCEEDED可以同时存在；状态与原流水必须同记录同版本，不能用另一笔的成功证明本笔已到账。
6. 发布前再核对依据与当前执行权。页面读取时使用当前身份重新检查范围；查询已经保存的报告不重新调用模型。

主入口仍是 `app/graphs/case_brief.py:investigate`。新增 `app/graphs/case_records.py` 放置目录、按记录查阅与逐笔报告校验节点，`app/agents/record_report.py` 定义模型可提交的结构化内容。API与Worker继续沿用原来的入口，不另建一套任务系统。

本地查阅轨迹与Java外部调用分开：`read_record` 没有发网络请求，不能伪装成一次Java调用；它的输入与结果保存在加密调查进度中。真正的Java与模型请求仍由原调用账本记录。

## 后台任务怎样保证可解释

`app/api/runs.py` 受理后返回202；`app/services/runs.py` 负责身份、任务与许可；`app/worker.py` 明确循环检查到期任务、处理待取消授权、领取QUEUED任务并执行图。领取条件和状态写入SQL在 `app/persistence/store.py` 的对应方法中。

请求号防止重复受理，任务版本防止旧页面覆盖新决定，执行代次防止失去租约的执行者写回。模型调用先记账，已确认响应可以回放；只有外发记录而没有确定响应时保留WAIT_MANUAL，不能靠重启自动再付费调用一次。

本人续权只继续原输入、原模型和原流程版本的任务。取消先撤去本地执行权，再核对Java授权清理。正式事实改变则重新调查，不能把旧任务手改为QUEUED。

本阶段没有新增数据库表。已有部署继续使用 `sql/day01` 与 `sql/day02`；事实调查的图和提示词版本已提升，旧任务不会用新规则解释旧检查点。API、案件Worker与知识Worker的启动命令保持不变。

## 本阶段验收重点

- 同案两笔退款分别待核与成功，加一笔验收：逐项展示并引用各自来源。
- 遗漏一笔记录、引用没有实际查阅的字段、跨版本拼接原流水：拒绝发布。
- 目录外编号、同轮重复查阅、超出调用或阅读预算：在执行前明确拒绝。
- 修改事实排列或查阅顺序，证据编号与最终对应关系仍稳定。
- 原有知识问答、取消、续权、检查点和数据库事务回归仍通过。

下面保留前两阶段已经完成的知识流程和运行步骤，方便从同一个工程继续操作。

## 知识业务的完整主线

编辑员在现有 Java 页面上传资料并送审。Java 保存原件版本与业务状态，投递固定 `buildId`；AI 接口先登记构建，知识 Worker 再下载原件、核验摘要、识别小节、用 LangChain 切分，保存 PostgreSQL 原文与位置，调用 Embedding，再通过 LangChain Milvus 写入索引并完整回读。构建完成的回执返回 Java，审核发布仍由 Java 负责。构建 `READY` 不等于业务已经发布。

客服选择本案和“知识辅助解释”，API 创建 `CASE_KNOWLEDGE_V1` 任务。案件 Worker 获取当前获准的发布版本与构建清单，模型提出查询词，Milvus 返回候选片段编号，程序再按 `buildId/chunkId` 到 PostgreSQL 校验并读取原文。相同标题的两个位置仍是两节，不能用标题文字把它们合并。

模型根据已读证据决定提交报告或换词补查，最多两轮检索；每次仍受同一案件与知识范围约束。最后核对结论引用、原文完整句界、案例事实与知识适用范围。查询历史引用使用本任务已经保存的全部成功检索回执，不重新搜索，也不因补查而丢失第一轮出处。

这里是结合案件事实的知识报告。没有获准的发布资料时不查询向量、不编造知识引用，报告明确知识缺失；案件事实仍可说明。它与课件中只问知识的独立实验入口不同，不另建一套发布系统。

| 执行步骤 | 文件 | 阅读重点 |
|---|---|---|
| Java 提交构建 | `app/knowledge/build_api.py`、`build_service.py` | 服务身份、固定版本与幂等构建号 |
| Worker 拉取构建 | `app/knowledge/worker.py`、`build_queue.py` | 排队条件、租约、回传与重试 |
| 下载与切分 | `app/knowledge/clients.py`、`parser.py` | 原件摘要、小节、长度和重叠、原文位置 |
| 存原文与向量 | `build_service.py`、`vectors.py`、`milvus_store.py` | 两份存储各自职责、索引回读校验 |
| 案件知识调查 | `app/knowledge/answer.py` | 读案件、定范围、决策、检索、补查或交卷 |
| 检索与回原文 | `search.py`、`search_store.py` | 编号与正文分开、整节读取、累计回执 |
| 报告与点击引用 | `answer_rules.py`、`answer.py` | 引用属于本次实际阅读，当前范围仍可用 |

## 本阶段新增启动步骤

安装已声明的知识依赖：`uv sync --extra rag`。在已有任务数据库继续执行 `sql/day02/knowledge.sql`、`sql/day02/search.sql`；不要重建 Day8 的已有表。

在 `.env` 开启 `QH_KNOWLEDGE_ENABLED=true`，配置 Java 与 AI 约定的独立构建 Token、Java 知识资料桶、MinIO 来源地址、Milvus 地址以及对应 Embedding Key。百炼索引使用 `KB_BAILIAN_V1` 与 `text-embedding-v4`，其 Key 填在 `QH_BAILIAN_EMBEDDING_API_KEY`；不能因为聊天 Key 已填，就假定该独立配置也已经填写。

用 `uv run python -m app.knowledge.init_index` 初始化约定集合；已有集合会核对协议，不要手工删除已有索引。原有 API 和案件 Worker 之外，再启动知识构建 Worker：

```powershell
uv run python -m app.knowledge.worker
```

模型、提示词或调查图版本调整后，旧的未完成任务会明确提示配置变化；重新调查创建新任务，不把旧任务手改为排队。新知识任务使用 `QH_KNOWLEDGE_MAX_MODEL_CALLS=7`：最多三次决策及两种索引协议各两次查询向量请求，还受总 token 限额约束。增加补查能力不能改写已创建任务的额度。

下面保留原案件核查的启动与阅读方式。新阶段的验收还包括：第一轮和第二轮引用都可查看、重复查询或第三轮提前拒绝、同名标题不混节、撤回/换版不能沿旧范围继续、恢复不重复产生已确认费用。

本工程沿用已有 API、数据库和 Worker；这些底座已经存在，不必在第一天同时理解。先看“工具选择 → 取回事实 → 再选择工具或形成结论”这条业务主线，Day10 再展开后台可靠性。

## 从需求到代码

| 业务步骤 | 文件与入口 | 必须理解的判断 |
|---|---|---|
| 接收案件、问题与请求号 | `app/api/runs.py:create_run` | 请求格式合法，不接受页面自报租户或权限 |
| 确认本人身份、登记任务、申请案件许可 | `app/services/runs.py:create_run` | 本人、公司、案件和用途一致；重试不能创建两次 |
| 执行案件调查 | `app/graphs/case_brief.py:investigate` | 在 LangGraph 中按步骤保存调查进度 |
| 模型主动选工具 | `app/agents/case_report.py` | 工具来自服务器允许清单，模型只能提供工具业务参数 |
| 核对证据与最终报告 | `app/graphs/case_brief.py` | 字段、来源记录和版本配套；未知退款不能变成成功 |
| 展示当前可查看的结果 | `app/services/runs.py:get_run` | 重新核对当前人的查看范围，查报告不再次调模型 |

本日重点是单笔退款的有据核查。原记录中的验收通过与退款到账是两个不同事实；退款流水号存在也不能证明款项到账。模型负责主动调查，最终可发布的退款状态由已经核实的事实决定。多笔退款的逐笔覆盖在 `day03` 展开。

必须理解业务主线、工具与证据关联、报告判断。连接池、配置装配、加密与框架启动先理解用途即可，之后再逐项展开。

## 运行

1. 使用 Python 3.12，在仓库根目录执行 `uv sync`。
2. 参照 `.env.example` 配置本地 `.env`。API 与 Worker 必须使用同一数据库、密钥和模型配置；已有配置保留原值。
3. 在 PostgreSQL 的课程数据库执行 `sql/day01/schema.sql` 和 `sql/day01/checkpoints.sql`。已有这些表时不要重复重建。
4. 启动真实 Java IAM、Business、Gateway 和前端。
5. 两个终端分别执行：

```powershell
uv run uvicorn app.main:app --host 127.0.0.1 --port 8008
uv run python -m app.worker
```

前端输入真实案件 ID 和问题，带当前员工登录令牌及公司。正式服务调用配置的大模型，不用测试代码中的固定回答。可访问 `http://127.0.0.1:8008/docs` 查看接口。

调查需要真实案件与岗位许可，不能把公开示例编号当成 Java 数据库主键。测试工作台和离线回执只位于 `tests/case_investigation`，不混入业务模块。

## 验收

```powershell
uv run pytest -q
uv run ruff check app tests
```

不配置测试库时数据库集成用例会明确跳过。要验证真实 SQL，设置 `QH_DAY01_TEST_DSN` 指向名称以 `_test` 结尾的专用 PostgreSQL 测试库；每个用例创建独立临时 schema，并仅清理自己创建的表。不要指向课堂业务库。

应验证：明确成功有对应来源；未决退款保留未知；跨流水或跨版本拼接被拒绝；漏读状态不能得出成功；同一请求重试不重复受理；取消和恢复不能使迟到响应覆盖当前结果。真实模型效果还需要配置真实 API Key 后另行验收，自动测试不代表模型准确率。

## 分支与课程

| 分支 | 课件 | 本阶段能力 |
|---|---|---|
| day01 | Day8 | 案件调查入门、主动工具调用与有据结论 |
| day02 | Day9 | 共享知识构建、检索补查与原文引用 |
| day03 | Day10 | 正式案件接入、逐笔调查与后台可靠性 |
| day04 | Day11 | 图片及 PDF 识读、原页定位与设备核对 |
| day05 | Day12 | 人工核对、补件新轮与调查交接 |

后续分支在前一阶段基础上递进；该表说明目标顺序，不表示当前 `day03` 已包含后续全部功能。
