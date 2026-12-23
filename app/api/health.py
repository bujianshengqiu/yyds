"""健康探针。live 回答进程是否能响应，ready 回答业务依赖是否已经就绪。"""

from fastapi import APIRouter, Request

from app.errors import AppError
from app.persistence.checkpoints import checkpoint_readiness
from app.persistence.store import database_io
from app.schemas.response import ApiResponse, success

router = APIRouter(prefix="/health", tags=["健康检查"])


# @router.get 把路径与下面的函数关联起来。访问 GET /health/live 时，由 FastAPI 调用 live。
@router.get(
    "/live",
    summary="检查 API 进程是否存活",
    response_model=ApiResponse,
    response_description="进程能处理请求时，返回 live=true。",
)
async def live(request: Request):
    """检查当前 Web 服务是否能够接收并响应 HTTP 请求。

    参数: 调用方无需填写参数。request 由 FastAPI 提供，用于回传本次请求的追踪号。
    返回: HTTP 200，统一响应的 data 为 {"live": true}。
    """
    return success(request, {"live": True})


@router.get(
    "/ready",
    summary="检查案件核查服务是否就绪",
    response_model=ApiResponse,
    response_description="业务依赖检查通过后返回就绪状态和数据库结构摘要。",
    responses={
        503: {"model": ApiResponse, "description": "数据库不可用或缺少本项目所需的数据表。"}
    },
)
async def ready(request: Request):
    """供部署人员确认运行配置及所需 PostgreSQL 表能否支持核查。

    参数: 调用方无需填写参数。request 由 FastAPI 提供，用于回传本次请求的追踪号。
    返回: 就绪时为 HTTP 200，data 包含 ready、database、appTables、
    checkpointTables 和 checkpointVersion。同时核对业务表、约束和框架检查点版本。
    """
    store = request.app.state.store
    data = await store.ready()
    data.update(await checkpoint_readiness(store))
    # 打开知识功能后再检查它的表，部署人员可以在送审第一份资料前发现漏执行的 SQL。
    if getattr(request.app.state, "builds", None) is not None:
        data["knowledgeTables"] = await knowledge_tables(store)
    if getattr(request.app.state, "materials_enabled", False):
        from app.materials.store import readiness

        data["materialTables"] = await readiness(store)
        data["reviewTables"] = await review_tables(store)
    return success(request, data)


@database_io
def knowledge_tables(store):
    """参数: API 正在使用的 PostgreSQL 存储。返回: 在任务所属 schema 核实过的知识表名。"""
    required = {
        "knowledge_build",
        "knowledge_chunk",
        "knowledge_build_control",
        "knowledge_embedding_attempt",
        "knowledge_run_scope",
    }
    with store.connect() as db:
        rows = db.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname=%s AND tablename=ANY(%s)",
            (store.schema, sorted(required)),
        ).fetchall()
    missing = required - {row["tablename"] for row in rows}
    if missing:
        raise AppError(
            "KNOWLEDGE_SCHEMA_NOT_READY",
            "请在当前 AI 数据库执行 sql/knowledge/knowledge.sql 和 sql/knowledge/search.sql，缺表 "
            + ", ".join(sorted(missing)),
            503,
        )
    return sorted(required)


@database_io
def review_tables(store):
    """参数: API的原数据库连接配置。返回: 人工底稿表清单；缺表时指出需要执行的脚本。"""
    # 开启材料办理后，人工底稿也要能落库，不能等到确认候选时才发现漏建表。
    required = {"review_workbook", "review_revision"}
    with store.connect() as db:
        rows = db.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname=%s AND tablename=ANY(%s)",
            (store.schema, sorted(required)),
        ).fetchall()
    if required != {row["tablename"] for row in rows}:
        raise AppError("REVIEW_SCHEMA_NOT_READY", "请在当前AI数据库执行 sql/review/review.sql", 503)
    return sorted(required)
