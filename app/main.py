"""织坊余纱续绕工单服务（FastAPI）。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或：
    docker compose up --build
演示入口：http://localhost:8000/docs
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

from . import db, service
from .schemas import BreakIn, OrderCreate, ReportIn, RewindIn, ScrapIn
from .wash_routes import router as wash_router

APP_TITLE = "织坊同色余纱续绕与试洗对比系统"
APP_DESCRIPTION = """
织坊两套紧密衔接的能力：

**一、同色余纱续绕接单**（`/api/orders`）
把至多 8 筒同色余纱按给定筒序接成一根经纱，覆盖「废边 + 试布块」排列。

* 接头只能落在**废边**或**已报废的试布**内；
* 续绕单按步骤列出每筒用量与接头坐标（整厘米）；
* 绕工凭当前续绕单的步骤号报实绕长度，**同一步骤重报只记一笔**；
* 实绕短于计划即视为纱筒提前用尽，按实绕位置自动重排，旧单未做步骤停用；
* 断在试布内可「拆回上一道废边再绕」（拆下的纱不回用）或「报废这块再接」；
* 任何重排都保证未报废试布块数 ≥ 最低交样块数；无解时返回缺口并保留全部实绕记录。

**二、两种新洗法同批试布对照**（`/api/wash`，本轮新增）
比较两种新洗法相对原洗法的缩水率差：

* `POST /api/wash/rounds`：每轮填原洗法 + 两种新洗法与一张**完工工单**，
  原子领取三块未报废试布（每种洗法一块）；领不齐整轮不占样，并发也不会占到同一块；
* 凭**领样号** `WL-xxxxxx` 先 `.../start` 登记开洗，再 `.../measurements` 报
  洗前/洗后长度（正整数毫米），**每号只记一份**，重报幂等；
* 回报长度前可 `.../damage` 报损，报损即停用该领样号、该洗法标「待补」，
  其余领样号照常回报；
* 补样任选其一：`POST /api/wash/rounds/{id}/replenish` 从**原工单换一块**并沿用其余实测；
  或 `POST /api/wash/rounds/{id}/switch-order` **换一张完工工单整轮重做**
  （旧号停用，完好未开洗的旧样可再领，已开洗/报损的不可再领，原记录可查）；
* 三法有效实测齐全且样布同单时，轮次详情 `comparison` 给出两种新洗法相对原洗法的
  **缩水率差（百分点）**。

演示建议：打开 `/docs`，先在续绕流程建单并报齐步骤使工单 `completed`
（或用仓库 `scripts/smoke_live.py` 一键走查），再到「试洗对比」分组按
`建轮领样 → 开洗 → 报长度 → （报损补样/换单）→ 查看对比` 操作。
"""

ROOT_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>织坊余纱续绕与试洗对比系统</title>
<style>
body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;max-width:860px;margin:48px auto;padding:0 20px;color:#1f2937;line-height:1.7}
h1{font-size:28px;margin-bottom:8px} .sub{color:#6b7280;margin-top:0}
.card{border:1px solid #e5e7eb;border-radius:12px;padding:20px 24px;margin:20px 0;box-shadow:0 1px 2px rgba(0,0,0,.04)}
a.btn{display:inline-block;background:#0f766e;color:#fff;padding:10px 22px;border-radius:8px;text-decoration:none;font-weight:600;margin-right:12px}
a.btn2{display:inline-block;background:#b45309;color:#fff;padding:10px 22px;border-radius:8px;text-decoration:none;font-weight:600;margin-right:12px}
a.link{color:#0f766e}
code{background:#f3f4f6;padding:2px 6px;border-radius:4px}
ul{padding-left:22px}
</style></head><body>
<h1>织坊同色余纱续绕 · 试洗对比系统</h1>
<p class="sub">FastAPI + SQLite（命名卷持久化）· 整厘米排程 · 接头禁区校验 · 同批试布三法缩水率对照</p>
<div class="card">
  <a class="btn" href="/docs">打开 /docs 交互式演示</a>
  <a class="link" href="/redoc">ReDoc 文档</a> · <a class="link" href="/healthz">健康检查</a>
</div>
<div class="card">
  <strong>① 余纱续绕最快演示路径</strong>
  <ol>
    <li>在 <code>POST /api/orders</code> 用示例体建单（5 段排列 + 2 筒余纱 + 最低 2 块）；</li>
    <li>从响应 <code>current_sheet</code> 读取步骤、每筒用量与接头位置；</li>
    <li>用 <code>POST /api/orders/{id}/reports</code> 按步骤号报实绕长度（可重复提交验证幂等），报齐后工单 <code>completed</code>；</li>
    <li>尝试短报触发“提前用尽重排”，或用 <code>/breaks</code> + 拆回/报废体验断纱恢复；</li>
    <li><code>GET /api/orders/{id}</code> 查看工单、版本、实绕台账与事件流。</li>
  </ol>
</div>
<div class="card">
  <strong>② 试洗对比最快演示路径（两种新洗法 vs 原洗法，同批三块试布）</strong>
  <ol>
    <li>先让一张工单完工（同上，或用含 5 块试布的 wash 示例布局）；</li>
    <li><code>GET /api/wash/orders/{order_id}/cloths</code> 查看可领试布；</li>
    <li><code>POST /api/wash/rounds</code> 填三种洗法名 + <code>order_id</code> + 三块试布角色对应，原子领样，拿到三个 <code>WL-xxxxxx</code> 领样号；</li>
    <li>逐号 <code>POST /api/wash/claims/{claim_no}/start</code> 登记开洗，再 <code>.../measurements</code> 报洗前/洗后毫米长度；</li>
    <li>对坏样 <code>.../damage</code> 报损，然后 <code>POST /api/wash/rounds/{id}/replenish</code> 原单换一块补样（其余实测沿用）；
      或 <code>POST /api/wash/rounds/{id}/switch-order</code> 换完工工单整轮重做；</li>
    <li><code>GET /api/wash/rounds/{id}</code> 查看待补状态、补样链、事件流与 <code>comparison.differences_pp</code> 缩水率差。</li>
  </ol>
  <p>一键 HTTP 走查：<code>python scripts/smoke_live.py</code>（含正常试洗 + 报损补样 + 换单释放旧样）。完整 curl 见仓库 <code>README.md</code>。</p>
</div>
</body></html>"""


def create_app() -> FastAPI:
    app = FastAPI(
        title=APP_TITLE,
        description=APP_DESCRIPTION,
        version="1.0.0",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_tags=[
            {"name": "工单", "description": "建单、查询工单与续绕单"},
            {"name": "进度", "description": "绕工报实绕长度（幂等）"},
            {"name": "断纱恢复", "description": "断在试布内后的拆回 / 报废处理"},
            {"name": "试洗对比", "description": "两种新洗法 vs 原洗法：同批三块试布领样、开洗、毫米实测、报损补样/整轮换单、缩水率差"},
        ],
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # 试洗对比子系统路由（/api/wash/...）
    app.include_router(wash_router)

    # 启动即建表（幂等），便于直接 uvicorn 与测试 TestClient 使用。
    db.init_db()

    @app.exception_handler(service.ApiError)
    async def api_error_handler(_: Request, exc: service.ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "请求参数校验失败：续绕长度须为正整数整厘米；试洗长度须为正整数毫米；筒数至多 8；步骤号为正整数。",
                    "details": jsonable_encoder(exc.errors()),
                }
            },
        )

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def root() -> HTMLResponse:
        return HTMLResponse(ROOT_HTML)

    @app.get("/healthz", tags=["工单"], summary="健康检查")
    async def healthz() -> dict:
        conn = db.connect()
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return {"status": "ok", "service": "weaving-continuation", "db": db.DB_PATH}

    # ---- 工单 -------------------------------------------------------------

    @app.post(
        "/api/orders",
        tags=["工单"],
        status_code=201,
        summary="创建工单并生成首版续绕单（无解时返回 no_solution 与缺口）",
    )
    async def create_order(payload: OrderCreate) -> dict:
        return service.create_order(payload)

    @app.get("/api/orders", tags=["工单"], summary="工单列表")
    async def list_orders() -> list[dict]:
        return service.list_orders()

    @app.get("/api/orders/{order_id}", tags=["工单"], summary="工单详情（含当前续绕单、版本、实绕记录、事件流）")
    async def get_order(order_id: str) -> dict:
        return service.get_order_safe(order_id)

    # ---- 进度 -------------------------------------------------------------

    @app.post(
        "/api/orders/{order_id}/reports",
        tags=["进度"],
        summary="按步骤号报实绕长度；同一步骤重复提交只记一笔",
    )
    async def report(order_id: str, payload: ReportIn) -> dict:
        return service.submit_report(order_id, payload)

    # ---- 断纱 -------------------------------------------------------------

    @app.post(
        "/api/orders/{order_id}/breaks",
        tags=["断纱恢复"],
        status_code=201,
        summary="登记断在试布内的断纱（给出步骤号与断前实绕长度/绝对坐标）",
    )
    async def open_break(order_id: str, payload: BreakIn) -> dict:
        return service.open_break(order_id, payload)

    @app.post(
        "/api/orders/{order_id}/breaks/{incident_id}/rewind",
        tags=["断纱恢复"],
        summary="拆回上一道废边再绕（拆下的纱不回用），按回拆点重排",
    )
    async def rewind_break(order_id: str, incident_id: str, payload: RewindIn | None = None) -> dict:
        note = payload.note if payload else None
        return service.resolve_rewind(order_id, incident_id, note=note)

    @app.post(
        "/api/orders/{order_id}/breaks/{incident_id}/scrap",
        tags=["断纱恢复"],
        summary="报废断口所在试布块并从断口处再接重排",
    )
    async def scrap_break(order_id: str, incident_id: str) -> dict:
        return service.resolve_scrap_break(order_id, incident_id)

    @app.post(
        "/api/orders/{order_id}/scrap",
        tags=["断纱恢复"],
        summary="报废指定试布块并重排（用于提前用尽点落在合格试布内的决策）",
    )
    async def scrap_block(order_id: str, payload: ScrapIn) -> dict:
        return service.scrap_decision(order_id, payload)

    return app


app = create_app()
