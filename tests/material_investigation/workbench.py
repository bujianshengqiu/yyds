"""启动本机材料工作台：uv run uvicorn tests.material_investigation.workbench:app --port 8009。

此页调用真实API、Java和数据库；没有模拟视觉结果。后台仍启动 python -m app.worker。
"""

from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse

from app.main import create_app
from tests.case_investigation.workbench import login

app = create_app()
app.add_api_route("/workbench-api/login", login, methods=["POST"])


@app.middleware("http")
async def material_guard(request: Request, call_next):
    """参数: 本机页面或 API 请求及后续处理。返回: 同源、禁止缓存的工作台响应。"""
    # /reviews 和真实 API 也受本机限制，不能只保护首页和登录入口。
    host, origin = request.headers.get("host", ""), request.headers.get("origin")
    try:
        address = urlsplit("//" + host)
        local = address.hostname in {"127.0.0.1", "localhost", "::1"}
        local = local and address.username is None and not address.path and not address.query
        same_origin = origin is None or origin.lower() == f"{request.url.scheme}://{host}".lower()
    except ValueError:
        local = same_origin = False
    if not local or not same_origin or request.headers.get("sec-fetch-site") == "cross-site":
        response = JSONResponse(
            {"code": "ORIGIN_DENIED", "message": "请从本机同源材料工作台访问。", "data": None},
            status_code=403,
        )
    else:
        response = await call_next(request)
    response.headers.update(
        {
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        }
    )
    return response


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
@app.get("/reviews", response_class=HTMLResponse, include_in_schema=False)
async def material_workbench():
    """参数: 无。返回: 材料及人工底稿页，操作调用真实 API，登录只留在内存。"""
    return HTMLResponse(Path(__file__).with_name("workbench.html").read_text(encoding="utf-8"))
