# 第五天混合检索验收说明

本次实现位于三端的 `course17-day05`。Python通过正常合并继承第四天 `c81d4f9` 的最新注释，
没有覆盖第四天分支。Service保持七步、LangGraph保持四节点；知识检索在原工具节点按需执行。

## 已完成的真实环境准备

Milvus 2.6.17新增独立集合 `qh_knowledge_bailian_v4_1536_hybrid_v2`。
中文BM25使用jieba分词，text生成sparse，语义向量来自百炼text-embedding-v4（1536维）。
应用账号仅获得新集合所需的已有同等权限，未授予建库建集合等管理员权限。
旧集合、旧版本和旧引用均保留；PostgreSQL沿用已有知识表，不需要新增表。

案件52当前获准使用的三份资料全部走正常上传、技术检查、构建及独立审核流程升级：

| 资料 | 版本ID/版本号 | buildId | 片段数 |
| --- | --- | --- | --- |
| W20售后材料登记指引 | 7 / V2 | ac7b2f92-383f-428b-a909-73960e5f5427 | 4 |
| W20课堂演示用 | 8 / V5 | 3212c41d-0374-4950-9cec-abdc0ea7ae49 | 4 |
| W20退款处理中说明与例外 | 9 / V2 | 038f865a-1be7-408c-a153-cc04e1bd1bae | 5 |

全部使用 `KB_BAILIAN_HYBRID_V2`，构建READY、回报ACKED、审核PUBLISHED。
各份原件字节及SHA256与原发布版本相同；只新增版本和索引，不替换业务内容。
未操作前三天预留案例，未推进案件52的退款、交付或结案。

## 页面演示

启动Java IAM、Business、Gateway，本项目案件调查API、知识构建Worker和前端。
API启动入口 `app.investigation_main:app`，知识Worker入口 `app.knowledge.worker`。
客服提问在API请求中同步完成，只有资料构建需要知识Worker。

登录租户QINGHE的dataops，选择清禾销售公司，进入“智能服务 → 案件调查”。
选案号 `AFS-61666808209746D58F3D9B6EF76DF2A6`（caseId=52）。密码沿用已有课堂账号配置。

先不勾选“允许查询知识指引”，输入：

> 这笔退款现在进行到哪一步，金额多少，下一步谁处理？

点击发起调查。2026年11月30日实际验收返回：退款处理中，1899.00元，财务查询原退款请求。
本轮使用qwen-plus真实调用3次，没有知识检索和知识引用。
验收runId：`7b4c6e4b-8975-40f9-b4e2-473049ffd3cb`。

再勾选知识开关，输入：

> 请先查询这笔退货退款的当前进度，再查阅公司发布的《W20 退款处理中说明与例外》。针对本案当前状态，财务下一步需要核对什么？客服应怎样向客户说明，哪些事项不能作出承诺？请附上指引中的对应原文。

本轮实际验收使用qwen-plus调用4次，Agent主动请求1次search_knowledge，检索词为“W20 退款处理中说明与例外”。
验收runId：`a279c58a-4901-446d-9d6a-2282d4d6961f`。
结果仍为退款处理中；新增两条待客服确认的解释草稿，分别引用原退款核对要求和不能承诺退款成功/到账时间的原文。

展开“查看本轮检索过程”：

- 完整授权范围包含上表三个buildId。
- 向量候选12个，BM25候选11个，RRF融合后保留12个；两路都是真实Milvus查询。
- 第一个候选两路均排名1，RRF分为1/61+1/61，页面显示约0.032787。
- 向量第3、BM25第2的片段融合后排第2；页面可看到两路原始分和名次。
- 原始分只在对应路线中比较，不直接相加，不代表答案正确率。

点击“查看原文 · 引用1”，再展开来源定位：

- 资料：W20退款处理中说明与例外，V2，版本ID9。
- 小节：退款处理中优先核对原申请；位置：第17–18行。
- buildId：`038f865a-1be7-408c-a153-cc04e1bd1bae`。
- chunkId：`0c6f36f95e65f225943c612cf63333f73ff015734f0262ad21ad5caf4d85c3ae`。
- 原文要求优先查询原退款申请和渠道流水，不能因客户再次咨询重复退款。

查看本轮原文只展开已返回的快照，不增加模型请求。案件或权限变化后需重新调查。
模型表述和检索名次可能随问题改变，验收依据是事实正确、真实双路过程和可逐字核对的引用，不要求背诵相同措辞。

## 代码阅读顺序

1. `app/services/case_investigation.py:investigate`：七步主线不变。
2. `app/graphs/case_investigation.py:execute_investigation`：四节点，模型决定是否调用search_knowledge。
3. `app/knowledge/investigation_search.py:search_for_investigation`：参数 → 目录 → 向量 → BM25 → RRF → 许可复核 → 完整小节 → 回执。
4. 同文件的 `fuse_rrf`：普通for循环，根据两路名次计算融合分，独立重排序暂未实现。
5. `app/knowledge/vectors.py:search/search_bm25`：LangChain两路实际查询，共用同一Java授权过滤条件。
6. `app/knowledge/search_store.py:read_catalog/read_section`：buildId查目录，chunkId核原文及位置。
7. `app/knowledge/worker.py:process_build`：六步构建主线，向量写入前先保存已确认结果；重试复用向量。

构建和检索的校验数据不同：构建时有完整正文；检索前的PostgreSQL目录只有可信text_hash。
检索索引核验将Milvus实际正文重算SHA256，与目录比对；通过候选授权后才从PostgreSQL读取权威原文。
这项边界已增加回归测试，不能要求目录提前携带正文来绕开原文读取顺序。

多轮检索超出累计上下文预算时，实际回读记录仍保留在retrievals中；页面工具来源按钮只引用最终可展开的原文，避免出现点击后没有来源的编号。
未升级的获准资料、索引缺失、任一路服务故障、过期权限、错误引用均明确失败，不静默漏查或伪造成功。
