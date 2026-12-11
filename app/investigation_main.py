"""案件调查入口：保留同步接口，增加后台受理查询；两类Worker分别处理调查与知识构建。

先看 create_app：创建应用并登记接口；再看 lifespan：启动时准备配置和客户端。
请求进入后，trace_request 给本次请求写入追踪号，再进入 api/case_investigations.py。
本文件负责应用的准备与收尾，案件调查的七步业务仍在 Service 中顺序执行。
"""

import logging
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.case_investigations import router
from app.api.diagnosis_assists import router as diagnosis_router
from app.api.diagnosis_sessions import router as diagnosis_sessions_router
from app.api.investigation_jobs import router as jobs_router
from app.errors import AppError
from app.investigation_resources import investigation_resources
from app.investigation_settings import InvestigationSettings, environment_file
from app.knowledge.build_api import router as build_router

# logging 是 Python 标准库；getLogger 输入日志名称，返回可调用 info/warning 的日志对象。
logger = logging.getLogger("ai16.investigation")


@asynccontextmanager
async def lifespan(application: FastAPI):
    """在服务启动时准备可复用资源，停机时释放连接。

    参数: application 是 create_app() 创建、由 FastAPI 传入的应用对象。
    返回: 经装饰器转换的异步上下文管理器，供 FastAPI 管理启动和退出，不返回业务报告。
    @asynccontextmanager 来自 Python 的 contextlib，使带 yield 的异步函数支持 async with。
    FastAPI 启动时执行到 yield 并开始接收请求，正常停机时继续往下退出客户端的上下文。
    """
    # 控制台只打印步骤、runId和计数，便于对照主线；不打印问题正文、事实内容或凭据。
    # basicConfig 来自 logging，设置默认日志级别和格式；%(levelname)s 等占位符填入日志属性。
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:%(message)s")
    # setLevel 设置此日志对象的最低输出级别，HTTPX 只输出 WARNING 及以上，减少请求地址日志。
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # investigation_resources是本项目的启动资源函数。API与案件Worker共用它，
    # 保证Java连接、模型配置、调试时限和运行摘要相同；这里不查询案件、不运行模型。
    # 配置对象、HTTPX客户端及visionModel的具体创建过程均在该函数里按顺序展开。
    async with investigation_resources() as resources:
        application.state.builds = resources["builds"]
        application.state.knowledge_build_token = resources["knowledgeBuildToken"]
        # application.state是FastAPI提供的应用存储；investigation_resources属性是我们添加的。
        # 同步API和后台任务API从request.app.state读取同一个普通资源字典。
        application.state.investigation_resources = resources
        logger.info("案件调查API已准备：同步调查、后台受理、查询取消续权；案件Worker独立执行")
        # yield将控制权交回FastAPI；停机后继续退出上面的上下文，释放连接。
        yield


async def trace_request(request: Request, call_next):
    """为每次请求分配追踪号，便于把页面错误与 Java、模型调用日志对应起来。

    参数: request 是框架传入的 Request；call_next 是框架提供的后续请求处理函数。
    返回: 接口处理后的响应对象，并在响应头附带本次追踪号。
    """
    # uuid4 是 Python uuid 模块生成随机 UUID 的函数；str 把 UUID 对象转成可写入头部的字符串。
    # request.state 是框架提供的“本次请求”存储位置，trace_id 是我们添加的属性名。
    request.state.trace_id = str(uuid4())
    # await call_next(request) 让请求继续到接口，等待其产生响应；不是调用同名业务 Service。
    response = await call_next(request)
    # response.headers 是响应头集合；浏览器拿到的是 X-Trace-Id 字符串，不是整个 state 对象。
    response.headers["X-Trace-Id"] = request.state.trace_id
    return response


async def business_error(request: Request, error: AppError) -> JSONResponse:
    """参数: 本次请求与明确的业务错误。返回: 含错误码及追踪号的响应，不暴露凭据。"""
    # AppError 由本项目 errors.py 定义，code/message/status 都在它的 __init__ 中赋值。
    logger.warning("调查停止 traceId=%s code=%s", request.state.trace_id, error.code)
    # JSONResponse 来自 Starlette，经 FastAPI 导出；接收状态码和可序列化数据，返回 HTTP 响应。
    return JSONResponse(
        status_code=error.status,
        content={
            "code": error.code,
            "message": error.message,
            "data": None,
            "traceId": request.state.trace_id,
        },
    )


async def invalid_request(request: Request, error: RequestValidationError) -> JSONResponse:
    """参数: 请求与格式错误。返回: HTTP422；不把包含问题或Token的输入原样复制到错误中。"""
    # 同一应用服务两个入口：构建命令错误不能误报成客服案件编号错误。
    message = "请提供正确的案件编号、1至2000字的问题及知识查询选项"
    if request.url.path.startswith("/internal/ai/knowledge-builds"):
        message = "请提供正确的知识构建编号、文档版本和构建命令字段"
    elif request.url.path.startswith("/api/ai/diagnosis-assists"):
        message = "请选择正确的案件编号，补充现象不超过1000字"
    elif request.url.path.startswith("/api/ai/diagnosis-sessions"):
        if request.url.path.endswith("/handoff"):
            message = "请提供会话编号、原版本、请求编号及1至500字的结束理由，并确认交人工核实"
        else:
            message = "请核对案件或会话编号、请求编号；反馈需匹配当前问题和版本，并确认已核实"
    else:
        message = "请提供正确的案件编号、1至2000字的问题、知识选项及最多三份材料编号"

    # RequestValidationError 是 FastAPI 在请求不能满足参数模型时产生的异常，例如 question 过长。
    # 此时 Service 尚未开始；不直接返回 error 的完整输入，避免把凭据或问题正文写到错误响应。
    return JSONResponse(
        status_code=422,
        content={
            "code": "REQUEST_INVALID",
            "message": message,
            "data": None,
            "traceId": request.state.trace_id,
        },
    )


def create_app() -> FastAPI:
    """参数: 无。返回: 包含同步调查和内部知识构建路由的应用，知识Worker单独启动。"""
    # 此处读取配置供路由/CORS注册使用；lifespan 中的配置实例会另存入共享资源供调查使用。
    settings = InvestigationSettings(_env_file=environment_file())
    # FastAPI 是框架类，构造后得到 ASGI 应用；lifespan=lifespan 登记上面的启动/退出函数。
    application = FastAPI(title="清禾AI·案件调查", lifespan=lifespan)
    # CORSMiddleware 是浏览器跨域响应处理组件；输入允许的来源、方法和请求头。
    # 它不会核验登录身份，业务权限仍由 Service 调用 IAM 检查。
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "X-Company-Id", "Content-Type"],
        expose_headers=["X-Trace-Id"],
    )
    # middleware("http") 返回登记函数；后面的 (trace_request) 将我们写的函数登记为中间件。
    # 等价于常见的 @application.middleware("http") 装饰器写法，这里没有新增业务层级。
    application.middleware("http")(trace_request)
    # add_exception_handler 将异常类型与处理函数配对；发生错误时框架才调用对应函数生成响应。
    application.add_exception_handler(AppError, business_error)
    application.add_exception_handler(RequestValidationError, invalid_request)
    # router 在 api/case_investigations.py 创建；include_router 把其中的 POST 接口加入应用。
    application.include_router(router)
    # 第二专业Agent首日仍是同步单轮；复用已有资源，独立显示诊断建议，不改案件调查的任务链。
    application.include_router(diagnosis_router)
    # Day9在同一API增加持久会话，仍保留Day8单轮接口，不启新的监听进程。
    application.include_router(diagnosis_sessions_router)
    # 后台接口只受理与控制；独立Worker从数据库领取任务，API不会直接调用Worker。
    application.include_router(jobs_router)
    # Java投递构建命令走内部接口；该接口登记任务，不在请求中处理整份文件。
    application.include_router(build_router)
    return application


# app 是本项目的模块变量。uvicorn app.investigation_main:app 中冒号后指的就是它。
# Uvicorn 负责监听端口并把 HTTP 请求交给这个应用；lifespan 随服务启动执行。
app = create_app()
