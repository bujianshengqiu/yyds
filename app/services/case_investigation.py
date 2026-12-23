"""一次客服提问的七步主线，顺序与既有调查流程保持一致。

从investigate开始读。前3步拿到合法输入和单案范围，第4步进入四节点调查图，
第5、6步核对模型结论和当前依据，第7步才把结果交给页面。
辅助函数直接完成当前步骤。知识工具在第4步的原调查图中按需执行，不另起一套主线。

先认清沿主线传递的对象，它们都不是框架偷偷生成的业务对象：
- body：api/case_investigations.py接收请求时，由FastAPI按InvestigationRequest生成。
- resources：investigation_main.py的lifespan创建的普通字典，保存settings、http、model等。
- request：validate_request创建的普通字典，含caseId、question、companyId、authorization。
  它不是API接口参数中的FastAPI Request对象；本文件只使用已经整理好的业务输入。
- identity：check_permission根据IAM回执整理的字典，含tenantId、companyId、actorId。
- runtime：authorize_case创建的新字典，在resources的连接配置上补充runId、grant等单案范围。
- state：graphs/case_investigation.py创建并逐节点填充的字典，含candidate、evidence、toolResults等。
- report：validate_report核验后创建的页面报告字典；checked_at是Java最后核验的时间字符串。

必须理解七步顺序、每步输入输出和关键校验。logging、UUID和时间解析先掌握用途即可，
具体使用处均说明其来源；这些基础API本身不决定案件是否可以理赔或退款。
"""

import logging
from datetime import UTC, datetime
from uuid import UUID, uuid4, uuid5

from app.clients.java_http import bearer_header, positive_id, post_java
from app.errors import AppError
from app.graphs.case_investigation import execute_investigation
from app.graphs.multi_agent.graph import run_multi_agent_investigation
from app.knowledge.investigation_search import validate_knowledge_report
from app.materials.investigation import material_response, recheck_materials
from app.schemas.case_investigation import InvestigationRequest
from app.services.case_investigation_report import validate_report
from app.tools.case_investigation import PROFILE

# 上面app.*导入的名称均由本项目定义：AppError代表可向页面说明的业务错误；
# PROFILE是tools/case_investigation.py中的工具范围标识，交给Java申请这组只读工具的权限。
# logging、datetime和uuid来自Python标准库，不需要额外安装依赖。
# logging是Python标准库；getLogger取得指定名称的日志对象，不发送业务请求。
# 后面的logger.info把步骤名写入日志，%s由后续参数替换；不记录Token或完整案件资料。
logger = logging.getLogger("ai16.investigation")


async def investigate(body, authorization, company_id, trace_id, resources) -> dict:
    """在当前HTTP请求内查清一个案件，返回可查看来源的报告。

    参数: body是InvestigationRequest对象；authorization是本人登录令牌；company_id是所选公司；
        trace_id由investigation_main.trace_request赋值；resources由该文件的lifespan创建。
    返回: 已完成权限、依据、引用和关键结论校验的同步调查结果。
    """
    # 1、检查输入：先确认有明确案件和有效问题，格式错误时不消耗Java查询和模型调用。
    logger.info("调查步骤1/7 检查输入 traceId=%s", trace_id)
    request = validate_request(body, authorization, company_id)

    # 2、检查岗位权限：身份从IAM取得，不能相信浏览器自行填写的租户或员工编号。
    # await是Python语法：等待异步函数完成并取得返回值；等待HTTP时允许事件循环处理其他请求。
    logger.info("调查步骤2/7 核验岗位权限 traceId=%s", trace_id)
    identity = await check_permission(request, trace_id, resources)

    # 3、申请单案授权：岗位有权限不代表可以查看任意案件，本轮只读选中的这一件。
    logger.info("调查步骤3/7 申请单案授权 traceId=%s", trace_id)
    runtime = await authorize_case(request, identity, trace_id, resources)

    # 4、执行调查：先查概况，再由模型选择查询工具；返回的是候选报告和真实证据。
    # 引擎按配置选择：single=单引擎模型循环；multi=Supervisor主图+三个领域子Agent。
    # 两个引擎返回的state键口径一致，第5-7步校验代码完全复用，不区分引擎。
    engine_mode = runtime["settings"].investigation_engine_mode
    logger.info(
        "调查步骤4/7 执行调查图 traceId=%s runId=%s engine=%s",
        trace_id,
        runtime["runId"],
        engine_mode,
    )
    if engine_mode == "multi":
        state = await run_multi_agent_investigation(request["question"], runtime)
    else:
        state = await execute_investigation(request["question"], runtime)

    # 5、核对结论：阶段、金额、动作和引用都要符合事实，验收通过不能当成退款成功。
    logger.info("调查步骤5/7 核验候选报告 runId=%s", runtime["runId"])
    report = validate_report(state)
    # 知识原文只能解释规则，不能证明本笔退款成功。独立核对引用后仍保留“待客服确认”。
    knowledge = validate_knowledge_report(state, runtime)

    # 6、发布前复核：模型等待期间业务可能更新或权限被收回，不能继续发布旧结论。
    logger.info("调查步骤6/7 复核当前依据 runId=%s", runtime["runId"])
    checked_at = await recheck_before_publish(request, identity, runtime, state)

    # 7、返回结果：只返回已核验报告、来源和实际查询记录，内部凭据不进入页面。
    logger.info("调查步骤7/7 返回核验报告 runId=%s", runtime["runId"])
    return build_response(runtime, state, report, checked_at, knowledge)


def validate_request(
    body: InvestigationRequest, authorization: str | None, company_id: str | None
) -> dict:
    """检查请求能否开始调查，这一步尚不判断是否有业务权限。

    参数: body是schemas/case_investigation.py定义的请求模型；authorization是本人登录凭据；
        company_id是浏览器选择的公司编号，尚未得到IAM授权确认。
    返回: 去除问题首尾空白、检查编号和Bearer格式后的普通字典，仅在本次请求内使用。
    """
    # question是自定义请求模型的字段；strip是Python字符串方法，返回去掉首尾空白的新字符串。
    # FastAPI已按请求模型检查字段结构，这里继续防止“全是空格”的问题进入收费模型调用。
    question = body.question.strip()
    if not question:
        raise AppError("QUESTION_REQUIRED", "请填写需要调查的问题", 422)
    # 缺登录或公司时不调用模型猜身份。编号合法也不代表有权，下一步还要交给IAM核验。
    if not authorization or not company_id:
        raise AppError("LOGIN_REQUIRED", "请先登录并选择当前公司", 401)
    material_ids = [positive_id(value) for value in body.materialIds]
    if len(material_ids) != len(set(material_ids)):
        raise AppError("MATERIAL_SELECTION_INVALID", "同一份材料不应重复选择", 422)

    # positive_id和bearer_header是本项目clients/java_http.py中的函数，不是Python内置API。
    # 前者检查正整数范围并返回字符串编号；后者检查Bearer头格式并返回凭据，尚不验证登录权限。
    # 正整数上限与Java long一致，避免把拼接路径当成模型或浏览器的任意输入通道。
    return {
        "caseId": positive_id(body.caseId),
        "question": question,
        "includeKnowledge": body.includeKnowledge,
        "materialIds": material_ids,
        "companyId": positive_id(company_id),
        "authorization": bearer_header(authorization),
    }


async def check_permission(request: dict, trace_id: str, resources: dict) -> dict:
    """向IAM核对当前员工能否在所选公司发起案件调查。

    参数: request是validate_request返回的普通字典；trace_id串联日志；
        resources含lifespan创建的HTTP客户端和InvestigationSettings配置对象。
    返回: 新建identity字典，保存IAM确认的tenantId、companyId、actorId，值均为字符串编号。
    """
    # ["settings"]是字典取值；settings.iam_base_url是本项目配置类定义的属性。
    # 配置在启动时已从环境加载，这里读取对象属性，不会重新打开.env文件。
    settings = resources["settings"]
    # rstrip是Python字符串方法，去掉地址末尾的/，避免拼接路径时出现两个/。
    iam_url = settings.iam_base_url.rstrip("/") + "/internal/iam/access-decisions"
    # ai_service_token是Pydantic的SecretStr，get_secret_value返回发送HTTP所需的原始字符串。
    # 只在向获准Java地址发请求时取值，不能把该值打印到日志或放进模型对话。
    service_token = settings.ai_service_token.get_secret_value()
    # 权限码由服务端固定。浏览器只传Token和候选公司，不允许自己填写“已获得什么权限”。
    # post_java是项目自定义HTTP函数：输入连接、URL、正文和请求头，检查Java成功码后返回data字典。
    # reply因此已是IAM业务数据，不是httpx.Response，也不是整个{code, message, data}响应外壳。
    reply = await post_java(
        resources["http"],
        iam_url,
        {"companyId": request["companyId"], "permissionCode": "ai:case-brief"},
        {
            "Authorization": request["authorization"],
            "X-Trace-Id": trace_id,
            "X-Service-Token": service_token,
        },
        service="IAM",
    )
    # 请求成功不代表回执范围正确。先比对公司，再确认权限列表确实包含本次固定操作。
    # dict.get是Python字典方法：按键取值，缺键时返回None；str把数值编号统一成字符串后比较。
    # 缺失companyId会比较失败，而不是自动相信浏览器传入的公司。
    if str(reply.get("companyId")) != request["companyId"]:
        raise AppError("IAM_SCOPE_MISMATCH", "IAM回执不是本次选择的公司", 403)
    permissions = reply.get("permissions")
    # isinstance是Python内置类型检查，先保证permissions是列表，再检查是否含指定权限码。
    if not isinstance(permissions, list):
        raise AppError("IAM_SCOPE_MISMATCH", "IAM没有确认当前公司的案件调查权限", 403)

    # 校验当前登录用户的岗位中是否有我们需要的权限
    # IAM先根据Token识别身份，再查询岗位，最后返回该用户当前公司岗位拥有的权限列表。
    if "ai:case-brief" not in permissions:
        raise AppError("IAM_SCOPE_MISMATCH", "IAM没有确认当前公司的案件调查权限", 403)
    # 租户和员工只取IAM回执，忽略浏览器可能伪造的X-Tenant-Id或X-User-Id。
    return {
        "tenantId": positive_id(reply.get("tenantId")),  # 租户ID
        "companyId": positive_id(reply.get("companyId")),  # 公司ID
        "actorId": positive_id(reply.get("userId")),  # 操作员ID === 当前登录用户
    }


async def authorize_case(
    request: dict, identity: dict, trace_id: str, resources: dict, *, command: dict | None = None
) -> dict:
    """取得只读当前案件的许可，将案件范围固定下来。

    参数: request含所选案件及本人凭据；identity来自IAM；trace_id和resources提供通信信息。
        command是后台API已登记的授权命令；同步请求不传，按原流程产生新运行号。
    返回: runtime字典，包含资源连接及runId、grant、caseId、traceId；其中grant是Java授权回执。
        整个runtime只在程序内使用，不会整体发送给模型。
    """
    # 1、每次明确提交产生一次运行。commandId只用于这次Java授权命令，不是模型消息编号。
    # uuid4来自Python标准库uuid，生成随机UUID对象；str将其转成可传输的编号字符串。
    # 浏览器只表达用途，具体权限配置由服务端决定，不能任意填写工具权限码。
    include_knowledge = request["includeKnowledge"]
    if include_knowledge and not resources.get("knowledge"):
        raise AppError("KNOWLEDGE_DISABLED", "知识功能尚未启用，请先配置并启动知识服务", 503)
    if request["materialIds"] and not resources.get("visionModel"):
        raise AppError("MATERIALS_DISABLED", "材料识读尚未启用，请先配置视觉模型", 503)
    # 这不是让浏览器指定权限码。服务端根据明确的用途选择固定授权配置。
    profile = "SIMPLE_CASE_KNOWLEDGE_V1" if include_knowledge else PROFILE
    # 后台受理或续权复用已登记的命令；不能换一个编号造成重复签发。
    run_id = command["runId"] if command else str(uuid4())
    settings = resources["settings"]
    # UUID把编号字符串解析为UUID对象；uuid5按“命名空间+固定名称”生成确定的命令编号。
    # 相同run_id和grant-create会得到相同commandId，便于Java识别这一条授权申请命令。
    command_id = command["commandId"] if command else str(uuid5(UUID(run_id), "grant-create"))
    # 2、向真实Business申请本人单案许可。Java核对案件归属和可见范围，拒绝时直接停止。
    grant = await post_java(
        resources["http"],
        settings.business_base_url.rstrip("/")
        + f"/api/business/aftersale-cases/{request['caseId']}/agent-authorizations",
        {
            "runId": run_id,
            "commandId": command_id,
            "toolProfile": profile,
            # 这是首次申请，预期原授权代次为0；不是模型轮数或查询工具次数。
            "expectedGrantGeneration": command["expectedGrantGeneration"] if command else 0,
        },
        {
            "Authorization": request["authorization"],
            "X-Company-Id": identity["companyId"],
            "X-Service-Token": settings.ai_service_token.get_secret_value(),
            "X-Trace-Id": trace_id,
        },
        service="BUSINESS",
    )
    # 3、逐项比对归属，避免将另一员工、另一案件或更大范围的授权放进本次工具调用。
    # **identity是Python字典展开：把三个可信身份字段复制进这个新字典，再补案件和授权条件。
    # expected是本方法定义的“预期回执”字典；grant是上面post_java返回的“实际回执”字典。
    expected = {
        **identity,
        "caseId": request["caseId"],
        "runId": run_id,
        "toolProfile": profile,
        "status": "ACTIVE",
    }
    # items是字典方法，每轮交出一对“键、值”；逐项检查能避免漏比对租户、员工或工具范围。
    for field, expected_value in expected.items():
        if str(grant.get(field)) != expected_value:
            raise AppError("GRANT_SCOPE_MISMATCH", "单案授权与本次身份、案件或工具范围不一致", 502)
    # 4、授权号必须有效，到期时间必须带时区且晚于现在。失效许可不能继续发查询。
    try:
        # UUID(...)在这里用于验证编号格式，格式错误会抛ValueError，不生成新授权。
        UUID(grant["grantId"])
        # Java返回ISO时间字符串；Z表示UTC，replace将它写成等价的+00:00时区偏移。
        # datetime.fromisoformat是Python标准库API，输入时间文本，输出可比较的datetime对象。
        expires_text = grant["expiresAt"].replace("Z", "+00:00")
        expires = datetime.fromisoformat(expires_text)
        # tzinfo保存时区信息；datetime.now(UTC)取得当前UTC时间，防止不同电脑时区导致误判。
        if expires.tzinfo is None or expires <= datetime.now(UTC):
            raise ValueError("授权已过期")
    except (KeyError, ValueError, TypeError, AttributeError) as error:
        # 捕获缺字段、错误格式等回执问题，统一转换成项目AppError。
        # “raise ... from error”保留原始错误原因，页面由统一异常处理器只展示安全的业务信息。
        raise AppError("GRANT_INVALID", "Business未返回可用的单案授权", 502) from error
    # 按本次允许能力设置有限预算；逐项展开，避免用嵌套条件表达式隐藏优先级。
    model_limit = settings.agent_max_model_calls
    tool_limit = settings.agent_max_tool_calls
    if include_knowledge:
        model_limit = settings.knowledge_max_model_calls
        tool_limit = settings.knowledge_max_tool_calls
    if request["materialIds"]:
        model_limit = settings.material_max_model_calls
        tool_limit = settings.material_max_tool_calls
    # runtime只在程序内部传递。图只将明确整理的messages交给模型，不把这个字典序列化到Prompt。

    # 5、保留已经通过核验的单案范围。图只把整理后的messages给模型，不序列化runtime。
    # **resources只复制字典项，http/model仍引用启动时创建的连接对象；这里不另建连接或模型。
    return {
        **resources,
        "runId": run_id,
        "grant": grant,
        "identity": identity,
        "includeKnowledge": include_knowledge,
        "materialIds": request["materialIds"],
        # 凭据只供材料工具申请本人单案只读范围，不会整体写入Prompt或报告。
        "authorization": request["authorization"],
        "maxModelCalls": model_limit,
        "maxToolCalls": tool_limit,
        "caseId": request["caseId"],
        "traceId": trace_id,
    }


async def recheck_before_publish(request: dict, identity: dict, runtime: dict, state: dict) -> str:
    """发布前检查“这个人现在还能看吗”和“这份依据现在还一致吗”。

    参数: request由validate_request整理；identity由check_permission首次确认；
        runtime由authorize_case创建；state由调查图填充，basisHash来自本轮Java取证回执。
    返回: Java最后核验通过的时间；权限失效或依据变化时抛错，不交付旧报告。
    """
    # 1、再次核验当前员工权限。等待模型时岗位可能被撤销，初次允许不能代替当前检查。
    current = await check_permission(request, runtime["traceId"], runtime)
    # 两个普通字典可直接比较内容；任何租户、公司或员工值变化都不能沿用本轮事实。
    if current != identity:
        raise AppError("IDENTITY_CHANGED", "调查期间当前身份范围发生变化，请重新发起", 409)
    # 材料有自己的固定清单和内容摘要，不能用案件事实摘要替代；未识读时不增加调用。
    if state.get("materialResult"):
        await recheck_materials(state, runtime)
    # 知识模式同时复核案件摘要与整份已发布资料清单，不能只检查某个命中的片段。
    if runtime["includeKnowledge"]:
        receipt = await runtime["knowledge"].validate_basis(
            state["knowledgeRun"], state["knowledgeScope"]["knowledgeScopeHash"]
        )
        return receipt["validatedAt"]
    # 2、请Java重新核验单案授权并计算当前依据，不能只比较本地缓存或案件表单独一列版本。
    settings = runtime["settings"]
    receipt = await post_java(
        runtime["http"],
        settings.business_base_url.rstrip("/") + "/internal/business/agent-runs/validate-basis",
        {
            "runId": runtime["runId"],
            "grantId": runtime["grant"]["grantId"],
            "expectedBasisHash": state["basisHash"],
        },
        {
            "X-Service-Token": settings.ai_service_token.get_secret_value(),
            "X-Trace-Id": runtime["traceId"],
        },
        service="BUSINESS",
    )
    # 3、同轮依据必须一致。退款刚从处理中变为成功时，旧候选不能冒充当前结果发布。
    if receipt.get("basisHash") != state["basisHash"]:
        raise AppError("BASIS_CHANGED", "业务事实已经变化，本次不发布过时报告", 409)
    try:
        # 用与授权到期时间相同的ISO解析方式确认Java返回了带时区的核验时间。
        # 这里只验证格式；最终返回原字符串，页面再按本地时区展示。
        validated_at_text = receipt["validatedAt"].replace("Z", "+00:00")
        checked = datetime.fromisoformat(validated_at_text)
        if checked.tzinfo is None:
            raise ValueError("缺少时区")
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise AppError("FACT_RECEIPT_INVALID", "最后一次依据核验缺少可信时间", 502) from error
    return receipt["validatedAt"]


def build_response(
    runtime: dict, state: dict, report: dict, checked_at: str, knowledge=None
) -> dict:
    """组装已经通过校验的页面结果，本步骤不再调用模型或查另一份业务数据。

    参数: runtime由authorize_case创建；state由调查图返回，保留证据和工具记录；
        report由validate_report整理；checked_at由recheck_before_publish核实；
        knowledge为独立核验的知识草稿，未允许知识时是None。
    返回: 报告、原值来源、工具记录和模型调用信息，不返回任何身份凭据或内部授权。
    """
    # 1、取得最终预算内保留的知识原文编号：先保留命中片段，再用余量补整节或有限邻片。
    # knowledge由validate_knowledge_report生成；这里读取已核验结果，不重新决定哪些资料可用。
    knowledge_ids = set()
    if knowledge is not None:
        for fact in knowledge["evidence"]:
            knowledge_ids.add(fact["evidenceId"])

    # 2、复制页面工具记录；不能直接改state，否则会覆盖实际执行过的查询与原始取证记录。
    # dict(call)是Python的浅复制：复制记录字段，知识evidenceIds另建列表，原列表保持不变。
    public_tool_calls = []
    for call in state["toolCalls"]:
        public_call = dict(call)
        if call["toolName"] == "search_knowledge":
            # 页面上的来源按钮必须对应最终返回的原文；缓存重用也可能指向已被总预算排除的小节。
            # 完整回读过程仍保留在retrievals.returnedChunkIds，不能把排除来源解释成从未检索过。
            public_call["evidenceIds"] = [
                evidence_id for evidence_id in call["evidenceIds"] if evidence_id in knowledge_ids
            ]
        public_tool_calls.append(public_call)

    # 3、明确挑选可展示字段，不直接返回runtime，避免泄露HTTP连接、模型配置或单案授权。
    # 业务事实工具的E编号保持原值，不能用知识过滤掩盖错误的业务引用；前端仍会逐一核对。
    # 普通dict交给API的success后，由FastAPI转换成JSON响应，不需要这里手动json.dumps。
    # 多Agent引擎在state里记录编排轨迹（计划/派发/复核轮次）；单引擎state无此键，自然省略。
    # 只挑选轮次号、类型和每个子任务的用户可见字段，不返回子Agent内部提示词或完整证据。
    orchestration = None
    if state.get("orchestrationRounds"):
        orchestration = {
            "rounds": [
                {
                    "round": item.get("round"),
                    "kind": item.get("kind"),
                    "tasks": [
                        {
                            "taskId": task.get("taskId"),
                            "agentName": task.get("agentName"),
                            "status": task.get("status"),
                            "missingHints": task.get("missingHints", []),
                        }
                        for task in item.get("tasks", [])
                    ],
                }
                for item in state["orchestrationRounds"]
            ]
        }
    return {
        "runId": runtime["runId"],
        "caseId": runtime["caseId"],
        "observedAt": checked_at,
        "report": report,
        "knowledge": knowledge,
        "materials": material_response(state, runtime),
        "evidence": state["evidence"],
        "toolCalls": public_tool_calls,
        "modelSource": "BAILIAN_REAL",
        "modelName": runtime["modelName"],
        "modelCalls": state["modelCalls"],
        "orchestration": orchestration,
    }
