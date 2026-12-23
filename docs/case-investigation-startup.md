案件调查Agent首次有据核查

本分支 `course17-day04` 对应《case-investigation-overview.md》。
本次实现是客服在页面提交一次问题，在这一次请求中取得完整报告。
正常路径使用真实Java接口与已配置的百炼模型，不使用演示答案。

启动与配置

1. 虚拟机中的MySQL、Nacos等既有基础业务环境保持运行。
2. 启动IAM、Business、Gateway以及前端。Business必须使用本分支的编译结果。
3. qinghe-ai-16根目录保留本地.env，沿用Java服务凭据和百炼API Key。
   本次会读取以下配置：
   QH_IAM_BASE_URL=http://127.0.0.1:8081
   QH_BUSINESS_BASE_URL=http://127.0.0.1:8082
   QH_AI_SERVICE_TOKEN=与Java当前配置一致的服务凭据
   QH_MODEL_PROVIDER=bailian
   QH_MODEL_NAME=qwen-plus
   QH_MODEL_BASE_URL=百炼控制台对应的兼容接口地址
   QH_MODEL_API_KEY=本地已配置的密钥
   QH_MODEL_TIMEOUT_SECONDS=12
   QH_MODEL_MAX_OUTPUT_TOKENS=2000
   QH_AGENT_MAX_MODEL_CALLS=4
   QH_AGENT_MAX_TOOL_CALLS=3
   QH_RUN_TIMEOUT_SECONDS=60
   实际地址与端口以当前环境为准；不要用空值覆盖已经配置好的密钥。
4. PyCharm选择“Qinghe Case Investigation API”运行配置。
   或在AI工程根目录执行：
   uv run uvicorn app.investigation_main:app --host 127.0.0.1 --port 8008
5. 本条同步流程不用启动调查Worker、知识Worker、PostgreSQL或Milvus。
   既有后台任务功能仍使用其原入口；两个API不能同时绑定8008。
6. 页面进入“智能服务 → 案件调查”。也可以从售后案件详情点击“调查当前案件”。
   选择真实案件，填写问题，点击“发起调查”。页面等待本次报告，不轮询后台任务。

先抓住一条主线

页面POST /api/ai/case-investigations
  → 检查案件、问题、Token和公司格式
  → IAM核验本人身份与ai:case-brief岗位权限
  → Business签发本次单案件只读授权
  → LangGraph先读概况，再让模型选择办理或退款查询
  → 校验模型候选的阶段、金额、动作及引用
  → 再核验本人权限、授权与案件依据是否变化
  → 返回报告、实际查询记录和本轮来源

本次返回HTTP200，表示报告已经核验完成。不是202后台受理。
runId是本次调用的追踪标识，不是已经保存到PostgreSQL的后台任务。
刷新页面不会恢复这份内存报告；再次提问会产生新调查和新的模型调用。

按照这个顺序读代码

1. app/api/case_investigations.py → create_investigation
   只接收参数，设置总等待上限，调用业务主线并返回统一响应。

2. app/services/case_investigation.py → investigate
   七个编号步骤就是本次完整业务主线。按需要点进同文件的输入、身份、授权和发布前校验。

3. app/graphs/case_investigation.py → execute_investigation
   load_case固定先读案件；decide调用真实模型；execute_tools执行模型提出的合法查询；
   collect_report收集结构化候选。条件边负责“继续查询”还是“交回报告”。
   这里能直接看到bind_tools、ainvoke、AIMessage与ToolMessage的对应关系。

4. app/tools/case_investigation.py → query_case_facts
   这里直接发送Business的三个HTTP查询，检查回执，登记E编号，保存本轮查询记录。
   validate_tool_receipt检查投影、完整性、依据摘要、字段范围和来源。
   未知工具、非空工具参数、重复来源以及中途改变的依据都会明确报错。

5. app/prompts/case_investigation.py
   TOOL_DEFINITIONS是给模型看的两项工具说明，system_prompt是实际调用时使用的系统提示词。
   它们不包含员工Token、服务凭据或数据库连接信息。

6. app/services/case_investigation_report.py → validate_report / validate_claims
   这里放业务语义校验：必要查询是否做过，阶段是否真实，资金结果与原记录是否一致，
   每项引用是否有资格支持该断言。模型报告的JSON格式正确，不等于这些校验已经通过。
   页面上的关键结论由核实字段生成，不把模型随意编写的摘要当成可信事实。

7. app/schemas/case_investigation.py
   页面输入、Java事实和模型候选分别定义，避免把三种不同来源的数据混为一谈。
   sourceVersion使用字符串；金额使用整数分；模型不能创建E编号。

先认清对象 再沿业务主线阅读

Request、FastAPI、Header来自框架；investigate、query_case_facts、success来自本项目。
asyncio、json、uuid、datetime来自Python标准库；AIMessage、ToolMessage来自LangChain。
每个陌生API首次使用处都说明来源、输入、作用和输出；自定义字典同时说明创建位置。

应用启动时，investigation_main.lifespan()创建resources并存入app.state.investigation_resources。
resources是普通字典，主要存settings配置对象、http客户端和model客户端，供同一进程复用。
请求进入时，trace_request()在request.state写入trace_id；这份数据只属于本次请求。
Service第3步authorize_case()创建runtime，加入本轮身份、单案授权和运行编号。
图函数execute_investigation()创建initial_state；图的state记录messages、evidence和工具结果。
app.state、request.state是框架存储对象；图的state是我们自己的普通字典，三者不能混用。

resources["settings"]先取字典里的配置对象，再用.run_timeout_seconds读取属性。
InvestigationSettings在创建实例时加载.env，QH_RUN_TIMEOUT_SECONDS对应run_timeout_seconds。
普通属性读取不会反复读文件；QH_ENV_FILE可指定文件，进程环境变量优先于.env的同名配置。
asyncio.timeout限制异步等待，HTTPX负责Java网络请求；两者都不是业务权限检查。

bind_tools只是给模型登记可用工具说明；model.ainvoke(messages)才发送真实模型请求。
graph.ainvoke(initial_state)执行整个调查图，虽然也叫ainvoke，作用取决于前面的对象。
AIMessage.tool_calls是模型提出的查询；ToolMessage把程序实际查询的结果按调用编号交回模型。
model_validate_json只把JSON转成字段合格的候选报告；validate_report继续判断业务结论是否成立。

框架准备部分需要了解到什么程度

app/investigation_main.py负责FastAPI启动、生命周期、跨域和错误响应；
app/investigation_settings.py负责读取配置与预算；
.run中的XML负责PyCharm按钮启动。
这些文件不决定案件是待处理、退款中还是已退款，业务判断在上面的主线和校验中。
首次阅读仍要知道对象在哪里创建、配置在哪里加载、请求如何取得它们，不需要钻进框架源码。
完整说明见同目录的 case-investigation-overview.md；它与发布文档同步保存。

Java事实从哪里来

Business的SimpleCaseProjectionService在一个短只读事务中读取原案、简化办理、操作记录和资金来源。
它直接限定租户、原销售公司和本案，生成整案basisHash，再返回所查询工具负责的那部分事实。
三个工具为simple-case-summary、simple-handling-progress、simple-refund-progress。
使用SIMPLE_CASE_INVESTIGATION_V1单案授权，继续使用既有IAM及Business授权接口。
本次不新增业务表，也不改写既有阶段的维修、退款和结案流程。

最重要的业务区别

READY_FOR_REVIEW是资料已提交，不代表复核或退款还没开展。实际进度要看handling.stage。
复核通过不等于已经交付，交付也不等于药店已经领取。
退回验收接受不等于退款成功，退款申请已发起也不等于渠道成功。
退款成功必须匹配原付款、退款分配、金额币种及可信渠道成功事实。
渠道已确认退款成功，也不能推断客户银行卡的显示到账时间。
NOT_CREATED来自完整且成功的查询；Java或模型超时不会被解释成没有记录。

为什么需要这些技术

LangGraph把工具循环画成可见节点，让模型根据已取得的事实决定还需要查什么。
LangChain负责模型和工具消息协议，程序仍掌握工具白名单、空参数和单案授权。
E编号指向本轮实际来源，包含sourceKey、sourceVersion、fieldPath、原值和读取时间。
允许用途与关键字段一起校验，防止“引用真实，但结论与引用没有关系”。
最后再次核验IAM和basisHash，防止等待模型时业务变化后仍发布过时结论。

测试入口

不调用模型的自动检查：
uv run pytest tests/case_investigation/test_sync_investigation.py -q

真实页面使用配套《case-investigation-demo-guide.md》的四件独立 TD4 案例。
这些案例只用于进度查询，不需要再审核、收货、退款或结案，因而可以反复提问。
每次提问会实际调用模型；只点击“查看依据”不会调用模型，也不会改变案件状态。
