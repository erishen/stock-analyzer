"""
FastAPI Application for Stock Analyzer.
FastAPI 应用
"""

import logging
import os
import re
import sys
import threading
import time
from collections import deque
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from config import get_stock_analysis_db_path

logger = logging.getLogger(__name__)

# 响应里的错误文本可能带本机绝对路径 (CI/容器里还可能是 /data 之类的挂载点),
# 统一打码后再返回, 免得把目录结构暴露给前端。
_ABS_PATH_RE = re.compile(r"(?<![\w/])(?:[A-Za-z]:)?/(?:[\w.\-]+/)+[\w.\-]+")


def _safe_error(exc: Exception) -> str:
    """异常 -> 可返回给前端的文本: 去掉绝对路径, 保留可读原因。"""
    msg = _ABS_PATH_RE.sub("<path>", str(exc)).strip()
    return msg or type(exc).__name__


PROJECT_ROOT = Path(__file__).parent.parent.parent
DATA_DIR = PROJECT_ROOT / "data"
STATIC_DIR = Path(__file__).parent / "static"
ASSETS_DIR = STATIC_DIR / "assets"

db_path = Path(get_stock_analysis_db_path())

# 初始化缓存 (慢接口结果落盘, 数据更新后自动失效)
from .api_cache import init_cache

init_cache(db_path)

# 模拟仓 (懒初始化, 存储于 data/paper_portfolio.json)


def _warm_backtest_panel() -> None:
    """启动后台预热回测面板。

    /api/backtest 与 /api/portfolio 的冷调用要把 5G 分析库的整张宽表读成
    按票的 numpy 数组(7 百万行 × 10 列), 内存吃紧时实测超过 10 分钟, 前端只能超时。
    面板与「数据更新」绑定: 库 mtime 一变 key 就失效, 所以预热放在服务启动时,
    由每日更新后的容器重启自然带上; 请求侧仍按原逻辑缓存结果。
    默认关闭, 由 WEB_WARM_BACKTEST=1 开启(容器 compose 已设), 本地 dev 不必每次
    reload 都重读全库。
    """
    if os.environ.get("WEB_WARM_BACKTEST", "0").strip() != "1":
        return
    started = time.time()
    # 等 uvicorn 起完再抢 IO: 预热要读几百万行, 提前跑会把启动期的健康检查拖成 unhealthy。
    time.sleep(20)
    try:
        from strategy.backtest import BacktestEngine

        # 与页面默认值对齐: 回测面板默认取最近 3 年(面板本身按起始年缓存)
        default_start = (datetime.now() - timedelta(days=365 * 3)).strftime("%Y-%m-%d")
        engine = BacktestEngine(db_path)
        engine.connect()
        try:
            panel = engine.get_all_stock_data(default_start)
        finally:
            engine.close()
    except Exception as e:  # 预热失败不能影响服务可用性
        logger.warning(f"回测面板预热失败({type(e).__name__}): {e}")
        return
    logger.info(f"回测面板预热完成: {len(panel):,} 只 / {time.time() - started:.1f}s")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("\n📊 Stock Analyzer Web Server")
    logger.info(f"   数据库: {db_path}")
    logger.error(f"   状态: {'✅ 已连接' if db_path.exists() else '❌ 不存在'}")
    # 清残留更新状态文件: 上次任务被强杀(kill/重启容器)会留下 running 僵尸态,
    # 阻塞下一次触发。容器 /tmp 不随 restart 清空, 须在 Web 启动时主动清理。
    with suppress(OSError):
        Path(os.environ.get("STOCK_UPDATE_STATUS_FILE", "/tmp/stock_analyzer_update_status.json")).unlink(
            missing_ok=True
        )
    threading.Thread(target=_warm_backtest_panel, name="warm-backtest-panel", daemon=True).start()
    yield
    logger.info("\n👋 服务器关闭")


app = FastAPI(
    title="Stock Analyzer API",
    description="股票分析器 API",
    version="1.0.0",
    lifespan=lifespan,
)

if STATIC_DIR.exists():
    app.mount("/assets", StaticFiles(directory=str(ASSETS_DIR)), name="assets")


def _is_loopback(client_host: str) -> bool:
    """是否本机访问(127.0.0.1 / ::1 / localhost)。"""
    return client_host in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost")


def _chat_auth_required(request: Request, authorization: str | None = Header(default=None)):
    """/api/agent/chat 鉴权: 本机放行; 非本机需 Bearer TOKEN。

    令牌读 WEB_CHAT_TOKEN (.env / 环境变量)。未配置令牌时非本机访问一律拒绝(安全默认)。

    公开演示场景(如 Render 免费 Demo)可通过环境变量 AGENT_CHAT_PUBLIC=1 关闭令牌校验,
    允许任意来源访问 Agent 对话。该接口仅做只读 SQL 查询, 不暴露任何密钥或可写操作, 风险可控。
    本地/私有部署默认仍走令牌或本机放行(不开启公开模式)。
    """
    host = (request.client.host if request.client else "") or ""
    if _is_loopback(host):
        return
    expected = os.environ.get("WEB_CHAT_TOKEN", "").strip()
    if expected:
        given = (authorization or "").removeprefix("Bearer ").strip()
        if given != expected:
            raise HTTPException(status_code=401, detail="认证失败: 无效或缺失令牌")
        return
    # 未配置令牌: 仅在显式开启公开模式时才放行, 否则拒绝
    if os.environ.get("AGENT_CHAT_PUBLIC", "").strip() == "1":
        return
    raise HTTPException(
        status_code=401,
        detail="非本机访问 Agent 对话需配置 WEB_CHAT_TOKEN(或设置 AGENT_CHAT_PUBLIC=1 开启公开演示模式)",
    )


def _require_settings_local(request: Request):
    """模型设置接口仅允许本地(localhost)访问。

    Render 等公网/共享部署下, 设置接口返回 403 使其不可用, 避免全局 LLM 配置
    (含明文 api_key) 被任意访问者读取或篡改。
    如需在远程临时开启(例如一次性配置后关闭), 设置环境变量 SETTINGS_REMOTE_ALLOW=1。
    """
    host = (request.client.host if request.client else "") or ""
    if _is_loopback(host):
        return
    if os.environ.get("SETTINGS_REMOTE_ALLOW", "").strip() == "1":
        return
    raise HTTPException(
        status_code=403,
        detail={"disabled": True, "message": "模型设置仅在本地(localhost)部署可用"},
    )


# ---- 公网 Demo 算力护栏 ---- #
# 背景: Render 免费实例只有 0.1 vCPU, 全市场扫描/回测/参数寻优/GBM 训练都能被匿名批量触发,
# 换一组参数就绕过结果缓存, 很容易把实例刷满(表现为页面整体超时)。原有护栏只挡了模拟仓写接口。
# DEMO_READONLY=1 时:
#   1) 禁"强制刷新"(refresh=true) —— 只允许读缓存或按默认参数算一次
#   2) 禁后台重计算与库刷新(参数寻优 / GBM 训练 / 资产快照刷新)
#   3) 对仍允许的耗时接口(扫描/回测/组合)按来源 IP 做滑动窗口限流
_DEMO_BLOCKED_ACTIONS = {"optimize", "gbm_train", "asset_refresh"}
_DEMO_RATE_LIMITS = {"scan": (60.0, 6), "backtest": (60.0, 4), "portfolio": (60.0, 4)}
_demo_hits: dict[str, deque[float]] = {}
_demo_hits_lock = threading.Lock()


def _demo_mode() -> bool:
    """是否运行在只读演示模式。"""
    return os.environ.get("DEMO_READONLY", "").strip() == "1"


def _client_ip(http_request: Request) -> str:
    """取真实来源 IP: 反代(Render/Nginx)场景优先 X-Forwarded-For 首个地址。"""
    xff = http_request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()
    return (http_request.client.host if http_request.client else "") or "?"


def _demo_rate_limit(http_request: Request, action: str) -> None:
    """按 (接口, IP) 做滑动窗口限流, 超限返回 429。"""
    window, limit = _DEMO_RATE_LIMITS[action]
    key = f"{action}:{_client_ip(http_request)}"
    now = time.time()
    with _demo_hits_lock:
        hits = _demo_hits.setdefault(key, deque())
        while hits and now - hits[0] > window:
            hits.popleft()
        if len(hits) >= limit:
            raise HTTPException(
                status_code=429,
                detail={"disabled": True, "message": f"演示环境限流: 每 {int(window)} 秒最多 {limit} 次"},
            )
        hits.append(now)


def _demo_protect(http_request: Request, action: str, refresh: bool = False) -> None:
    """演示模式护栏: 拦截禁用的重计算入口、强制刷新与超频请求。非演示模式下是空操作。"""
    if not _demo_mode():
        return
    if action in _DEMO_BLOCKED_ACTIONS:
        raise HTTPException(
            status_code=403,
            detail={"disabled": True, "message": "演示环境已禁用该操作(算力保护), 本地部署可用"},
        )
    if refresh:
        raise HTTPException(
            status_code=403,
            detail={"disabled": True, "message": "演示环境不支持强制刷新(refresh), 请使用缓存结果"},
        )
    if action in _DEMO_RATE_LIMITS:
        _demo_rate_limit(http_request, action)


@app.get("/", response_class=HTMLResponse)
async def index():
    """主页"""
    html_file = STATIC_DIR / "index.html"
    if html_file.exists():
        return HTMLResponse(content=html_file.read_text(encoding="utf-8"))
    return HTMLResponse(content=get_default_html())


def _update_enabled() -> bool:
    """数据更新功能开关 (WEB_ENABLE_UPDATE): 默认关闭, 仅在本机 .env 显式开启后可用。

    该能力对应 data_tools/ 的抓取/ETL——不随仓库分发。
    """
    return os.environ.get("WEB_ENABLE_UPDATE", "").strip() == "1"


def _load_update_task():
    """从 data_tools 动态加载更新任务模块 (该目录不随仓库分发)。

    data_tools 不在 src 包内, 需按 PROJECT_ROOT 注入 sys.path 后以包形式导入。
    """
    sys.path.insert(0, str(PROJECT_ROOT))
    from data_tools import update_task

    return update_task


def _import_asset_fetch():
    """从 data_tools 动态加载资产快照抓取模块; 缺失时返回 None。"""
    try:
        sys.path.insert(0, str(PROJECT_ROOT))
        from data_tools import asset_fetch

        return asset_fetch
    except Exception as e:  # pragma: no cover
        logger.error("加载资产抓取模块失败: %s", e)
        return None


def _spawn_update_task() -> dict:
    """用独立子进程执行更新任务 (而非 Web 进程内线程)。

    macOS Docker Desktop 的 bind mount(FUSE) 文件缓存不会随外部写入失效:
    Web 长驻进程持有的旧页缓存会让更新任务误判"指标全缺"而全量重算 5506 只。
    独立子进程的新缓存能读到最新数据(已实测), 且容器内子进程写→Web 读同侧一致。
    """
    import subprocess

    ut = _load_update_task()
    cur = ut.load_status()
    if cur.get("status") == "running":
        # 僵尸态判定: 上次进程被强杀未收尾时状态文件停在 running; mtime 超过
        # 5 分钟且无真实任务(子进程早已退出)视为僵尸, 允许重置重启。
        try:
            stale = time.time() - ut.STATUS_FILE.stat().st_mtime > 300
        except OSError:
            stale = True
        if not stale:
            return {"success": False, "message": "更新任务已在运行中", "status": cur}
    # 先重置状态并落盘 (running), 避免子进程尚未写盘时 API 读到旧状态
    ut._set(
        status="running",
        stage="prepare",
        total=0,
        current=0,
        fetched_rows=0,
        failed=0,
        skipped=0,
        no_new=0,
        etl_loaded=0,
        message="准备中...",
        started_at=datetime.now().isoformat(),
        finished_at="",
        error="",
    )
    script = PROJECT_ROOT / "data_tools" / "update_task.py"
    env = os.environ.copy()
    env["STOCK_UPDATE_STATUS_FILE"] = str(ut.STATUS_FILE)
    try:
        subprocess.Popen(
            [sys.executable, str(script)],
            env=env,
            cwd=str(PROJECT_ROOT),
        )
    except Exception as e:  # pragma: no cover
        ut._set(
            status="error",
            stage="done",
            error=f"{type(e).__name__}: {e}",
            finished_at=datetime.now().isoformat(),
        )
        return {"success": False, "message": f"启动更新失败: {e}", "status": ut.load_status()}
    return {"success": True, "message": "更新任务已启动", "status": ut.load_status()}


def _update_host() -> str:
    """宿主更新服务地址 (STOCK_UPDATE_HOST): 配置后按钮转发宿主执行。
    容器内跑更新受 Docker FUSE 缓存限制不可靠(见 _spawn_update_task 注释),
    宿主执行 + HTTP 状态回传是最稳路径。"""
    return os.environ.get("STOCK_UPDATE_HOST", "").strip()


def _forward_update(path: str, method: str = "get", timeout: int = 10) -> dict:
    import requests

    r = requests.request(method, f"{_update_host()}{path}", timeout=timeout)
    return r.json()


@app.get("/api/enabled")
async def get_enabled_features():
    """功能开关 (供前端决定是否展示数据更新入口)

    ``demo``: 只读演示模式(DEMO_READONLY=1) —— 前端据此显示"演示环境"横幅,
    并让被 403 拦下的操作按普通错误提示, 而不是静默变成空结果。
    """
    return JSONResponse(content={"update": _update_enabled(), "demo": _demo_mode()})


@app.post("/api/update")
async def start_data_update():
    """触发数据更新。

    优先转发宿主更新服务(STOCK_UPDATE_HOST); 未配置时退回容器内子进程(仅
    macOS Docker FUSE 缓存不可靠的已知问题下不建议使用)。
    """
    if not _update_enabled():
        return JSONResponse(
            content={"success": False, "message": "数据更新功能未开启 (WEB_ENABLE_UPDATE)"},
            status_code=403,
        )
    if _update_host():
        try:
            return JSONResponse(content=_forward_update("/update", method="post"))
        except Exception as e:
            return JSONResponse(
                content={"success": False, "message": f"宿主更新服务不可达: {e}"},
                status_code=502,
            )
    return JSONResponse(content=_spawn_update_task())


@app.get("/api/update/status")
async def get_update_status():
    """查询数据更新任务进度 (优先转发宿主服务, 仅开启时可用)"""
    if not _update_enabled():
        return JSONResponse(content={"status": "disabled", "message": "数据更新功能未开启 (WEB_ENABLE_UPDATE)"})
    if _update_host():
        try:
            return JSONResponse(content=_forward_update("/status"))
        except Exception as e:
            return JSONResponse(content={"status": "error", "message": f"宿主更新服务不可达: {e}"})
    return JSONResponse(content=_load_update_task().load_status())


# 路由装配: 各业务域 router 统一挂载 (导入放文件末尾, 保证 api 内部工具/全局状态已定义)
from .routers import agent as _agent_router
from .routers import data as _data_router
from .routers import market as _market_router
from .routers import ml as _ml_router
from .routers import paper as _paper_router
from .routers import research as _research_router
from .routers import screen as _screen_router

app.include_router(_paper_router.router)
app.include_router(_market_router.router)
app.include_router(_screen_router.router)
app.include_router(_research_router.router)
app.include_router(_agent_router.router)
app.include_router(_data_router.router)
app.include_router(_ml_router.router)


def get_default_html() -> str:
    """获取默认 HTML"""
    return """
<!DOCTYPE html>
<html>
<head>
    <title>Stock Analyzer</title>
    <meta charset="utf-8">
</head>
<body>
    <h1>Stock Analyzer Web</h1>
    <p>请访问 <a href="/docs">/docs</a> 查看 API 文档</p>
</body>
</html>
"""


def run_server(host: str = "127.0.0.1", port: int = 8000):
    """运行服务器"""
    import uvicorn

    logger.info("\n🚀 启动 Web 服务器")
    logger.info(f"   地址: http://{host}:{port}")
    logger.info(f"   文档: http://{host}:{port}/docs")
    uvicorn.run(app, host=host, port=port, log_level="warning")
