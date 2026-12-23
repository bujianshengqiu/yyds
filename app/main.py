"""案件核查与知识辅助解释的 API 入口。启动后访问 /docs 查看业务接口。"""

import json
import os
from contextlib import asynccontextmanager
from uuid import uuid4

import psycopg
from dotenv import dotenv_values
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.health import router as health_router
from app.api.materials import router as materials_router
from app.api.reviews import router as reviews_router
from app.api.runs import router as runs_router
from app.errors import AppError
from app.knowledge.build_api import router as knowledge_build_router
from app.runtime import env_file, resources


def browser_origins() -> list[str]:
    """参数: 无。返回: 可访问 API 的前端地址列表，优先用环境变量，其次用项目 .env。"""
    value = os.getenv("QH_CORS_ORIGINS")
    if value is None:
        value = dotenv_values(env_file()).get("QH_CORS_ORIGINS")
    if value is None:
        return ["http://localhost:5173", "http://127.0.0.1:5173"]
    origins = json.loads(value)
    if not isinstance(origins, list) or any(not isinstance(item, str) for item in origins):
        raise ValueError("QH_CORS_ORIGINS 应为前端地址的 JSON 数组")
    return origins


async def trace_request(request: Request, call_next):
    """参数: request 是本次请求，call_next 会执行对应接口。返回: 带 X-Trace-Id 的响应。"""
    request.state.trace_id = str(uuid4())
    response = await call_next(request)
    response.headers["X-Trace-Id"] = request.state.trace_id
    return response


async def invalid_request(request: Request, error: RequestValidationError) -> JSONResponse:
    """参数: request 提供追踪号，error 包含格式错误。返回: HTTP 422、字段名称和错误原因。"""
    fields = []
    for item in error.errors():
        field = ".".join(str(part) for part in item["loc"])
        fields.append({"field": field, "reason": item["msg"]})
    return JSONResponse(
        status_code=422,
        content={
            "code": "REQUEST_INVALID",
            "message": "请求字段格式不正确",
            "data": fields,
            "traceId": request.state.trace_id,
        },
    )


async def business_error(request: Request, error: AppError) -> JSONResponse:
    """参数: request 是请求，error 是可公开的业务错误。返回: 统一错误响应，页面可以按追踪号排查。"""
    return JSONResponse(
        status_code=error.status,
        content={
            "code": error.code,
            "message": error.message,
            "data": None,
            "traceId": request.state.trace_id,
        },
    )


async def database_error(request: Request, error: psycopg.Error) -> JSONResponse:
    """参数: request 是请求，error 是数据库错误。返回: HTTP 503，不含连接信息。"""
    message = "请确认 PostgreSQL 可用，并按当前分支顺序执行 sql/core、knowledge、materials、review 的脚本"
    return JSONResponse(
        status_code=503,
        content={
            "code": "DATABASE_UNAVAILABLE",
            "message": message,
            "data": None,
            "traceId": request.state.trace_id,
        },
    )


def create_app(resource_provider=resources) -> FastAPI:
    """参数: resource_provider 管理数据库、Java 和模型客户端。返回: 独立的案件核查 API 应用。"""

    # Python 的 @asynccontextmanager 让 FastAPI 可以用 async with 进入和退出 lifespan。
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        """服务启动时准备共享资源。到达 yield 后开始接收请求，服务关闭时退出资源上下文。"""
        async with resource_provider(application.state):
            yield

    api = FastAPI(
        lifespan=lifespan,
        title="清禾售后 AI · 案件核查",
        description="客服发起案件核查，Worker 在后台取证。工作台可查询报告、执行步骤和引用原文。",
    )
    api.add_middleware(
        CORSMiddleware,
        allow_origins=browser_origins(),
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "X-Company-Id", "Content-Type"],
        expose_headers=["X-Trace-Id"],
    )
    api.middleware("http")(trace_request)
    api.add_exception_handler(RequestValidationError, invalid_request)
    api.add_exception_handler(AppError, business_error)
    api.add_exception_handler(psycopg.Error, database_error)
    api.include_router(health_router)
    api.include_router(runs_router)
    api.include_router(materials_router)
    api.include_router(reviews_router)
    api.include_router(knowledge_build_router)
    return api


app = create_app()
