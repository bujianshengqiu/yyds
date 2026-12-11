"""同步案件调查接口：接收请求→调用七步业务主线→返回已核验报告。

对象来源：Request、Header、APIRouter 来自 FastAPI；InvestigationRequest、investigate、
success 是本项目定义。resources 是启动入口创建的普通字典，不是框架自动注入的服务容器。
"""

import asyncio

from fastapi import APIRouter, Header, Request

from app.errors import AppError
from app.schemas.case_investigation import InvestigationRequest
from app.schemas.response import success
from app.services.case_investigation import investigate

# APIRouter 接收路径前缀和文档分组，返回一组路由的登记对象。
# investigation_main.create_app() 用 include_router(router) 把这组接口加入应用。
router = APIRouter(prefix="/api/ai/case-investigations", tags=["案件调查"])


# @router.post 是 FastAPI 的路由装饰器：将下面的函数登记为这个路径的 POST 处理函数。
# 200 是正常完成后的状态码；参数错误、无权限、超时仍由异常处理器返回各自的错误状态码。
@router.post("", status_code=200)
async def create_investigation(
    body: InvestigationRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    company_id: str | None = Header(default=None, alias="X-Company-Id"),
):
    """在一次请求内完成真实案件调查。

    参数: body包含caseId、question、是否允许知识检索的includeKnowledge，
        以及允许按需识读的本案materialIds（最多3份，可为空）；
        request提供服务端资源与追踪号；
        authorization为本人Bearer登录凭据；company_id为当前选择的公司。
    返回: HTTP200及报告、事实来源和工具记录。权限、依赖、预算或校验失败时返回明确错误。
    """
    # FastAPI 把请求 JSON 按本项目 InvestigationRequest 的字段规则转成 body 对象。
    # request 是框架传入的本次 HTTP 请求，不是 body；Header 从请求头中读取字符串。
    # authorization 默认匹配 Authorization；alias 明确指定 company_id 读取 X-Company-Id。
    # str | None 表示允许缺失，Header(default=None) 让缺失时交给 Service 给出业务提示。

    # 1、取得输入和启动时准备好的连接。
    # request.app 是框架提供的属性，取出当前 FastAPI 应用；application 是我们起的局部变量名。
    application = request.app
    # app.state 是框架提供的应用级存储位置。同一进程的请求可复用其中的连接和配置。
    # investigation_resources 是本项目在 investigation_main.lifespan() 中添加的属性，值为 dict。
    # 主要键：settings=调查配置对象，http=HTTPX客户端，model=LangChain模型客户端。
    resources = application.state.investigation_resources
    # request.state 是本次请求的存储位置，与 app.state 不同。
    # trace_id 是本项目 trace_request() 提前写入的字符串，不是框架自动生成的属性。
    trace_id = request.state.trace_id
    # 先按字典键取配置对象，再读对象属性；这里不会重新打开 .env 文件。
    settings = resources["settings"]
    timeout_seconds = settings.run_timeout_seconds
    # 同一个接口仍只调用七步Service。知识模式增加等待额度，不在接口里执行检索。
    if body.includeKnowledge:
        timeout_seconds = settings.knowledge_timeout_seconds
    # 材料需要逐页调用视觉模型，先选材料预算；下面显式的调试预算仍具有最高优先级。
    if body.materialIds:
        timeout_seconds = settings.material_timeout_seconds
    # 启动时只有明确打开本地调试开关才填入这个秒数；关闭时为None，继续使用正常预算。
    # 不删除timeout：调试也有有限等待上限，浏览器/网关应比这里多留一些返回时间。
    debug_timeout_seconds = resources.get("debugTimeoutSeconds")
    if debug_timeout_seconds is not None:
        timeout_seconds = debug_timeout_seconds
    try:
        # 2、只调用一次Service，由investigate展示完整七步主线。
        # asyncio.timeout 来自 Python 标准库，输入为秒数，得到限制异步等待的上下文管理器。
        # async with 让缩进内整次调查共用这个总预算，包含 IAM、Business 和模型等待。
        # 超时会取消当前受控异步任务，在退出代码块时抛出 TimeoutError；不保证远端模型已停止。
        async with asyncio.timeout(timeout_seconds):
            # investigate 是我们定义的异步业务函数；await 等它完成后取得报告字典 result。
            # 等待网络时可让同一事件循环处理其他请求，不会在这里新建 Worker 或后台任务。
            result = await investigate(
                body,
                authorization,
                company_id,
                trace_id,
                resources,
            )
    except TimeoutError as error:
        # TimeoutError 是 Python 异常；AppError 是本项目异常，由启动入口转换成 JSON 错误响应。
        # raise ... from error 保留异常原因，返回给页面的仍是下面这句公开提示。
        raise AppError(
            "INVESTIGATION_TIMEOUT", "本次调查超过等待上限，没有发布报告", 504
        ) from error
    # 3、success 是 schemas/response.py 的普通函数，给 result 加上 code、message 和 traceId。
    # FastAPI 再把返回字典转成 JSON；200表示本轮完成，不是后台任务刚受理。
    return success(request, result)
