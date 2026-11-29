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
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from config import get_stock_analysis_db_path

from .schemas import (
    BacktestRequest,
    BacktestResponse,
    OptimizeRequest,
    OptimizeResponse,
    PortfolioRequest,
    PortfolioResponse,
    ScanRequest,
    ScanResponse,
    ScreenerCondition,
    ScreenerRequest,
    ScreenerResponse,
    SignalItem,
)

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
sys.path.insert(0, str(PROJECT_ROOT / "src"))
STATIC_DIR = Path(__file__).parent / "static"
ASSETS_DIR = STATIC_DIR / "assets"

db_path = Path(get_stock_analysis_db_path())

# 初始化缓存 (慢接口结果落盘, 数据更新后自动失效)
from .api_cache import init_cache, run_cached

init_cache(db_path)

# 模拟仓 (懒初始化, 存储于 data/paper_portfolio.json)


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


@app.post("/api/scan")
async def scan_signals(request: ScanRequest, http_request: Request):
    """扫描信号

    只缓存「一次全量扫描结果」, signal_type / min_score / limit 在内存中对
    全量结果做过滤与截断, 因此任何筛选组合都无需重跑昂贵的全市场扫描。
    """
    _demo_protect(http_request, "scan", request.refresh)
    if not db_path.exists():
        return JSONResponse(content=ScanResponse(success=False, error="数据库不存在").to_dict())

    from scanner import SignalType

    def _fetch_full():
        from scanner import run_scan

        result = run_scan(
            db_path=db_path,
            signal_type=None,
            min_score=0,
            parallel=True,
            max_workers=8,
        )
        return {
            "total_stocks": result.total_stocks,
            "summary": result.summary,
            "signals": [s.to_dict() for s in result.signals],  # 全量, 未过滤
            "diagnostics": result.diagnostics or {},
        }

    try:
        # 固定参数: 全量结果只受数据日期影响, 与过滤参数无关
        data = run_cached("scan", {"all": 1}, _fetch_full, force_refresh=request.refresh)
    except Exception as e:
        return JSONResponse(content=ScanResponse(success=False, error=_safe_error(e)).to_dict())

    # 内存中对全量结果做筛选 + 排序 + 取前 N, 秒回
    # 漏斗: 全市场 → 有数据可分析 → 每级过滤后剩余信号数 → 实际返回。
    # 这些计数以前是"静默"的: 数据缺失/异常/过滤过多都表现为"结果变少"。
    diag = data.get("diagnostics") or {}
    funnel = {
        "codes": int(diag.get("codes", data["total_stocks"])),
        "scanned": int(diag.get("scanned", data["total_stocks"])),
        "no_data": int(diag.get("no_data", 0)),
        "error": int(diag.get("error", 0)),
        "stocks_with_signals": int(diag.get("with_signals", 0)),
        "signals": len(data["signals"]),
    }

    if request.signal_type:
        st = None
        with suppress(ValueError):
            st = SignalType(request.signal_type)
        if st is not None:
            want = st.value
            filtered = [s for s in data["signals"] if s["signal_type"] == want]
            data = {**data, "signals": filtered}
            funnel["after_signal_type"] = len(filtered)

    if request.min_score > 0:
        data = {**data, "signals": [s for s in data["signals"] if s["score"] >= request.min_score]}
        funnel["after_min_score"] = len(data["signals"])

    top = sorted(data["signals"], key=lambda s: s["score"], reverse=True)[: request.limit]
    funnel["returned"] = len(top)
    signals = [
        SignalItem(
            code=s["code"],
            name=s.get("name") or s["code"],
            signal_type=s["signal_type"],
            strength=s["strength"],
            score=s["score"],
            price=s["price"],
            change_percent=s.get("change_percent", 0),
            date=s.get("date", ""),
        )
        for s in top
    ]
    return JSONResponse(
        content=ScanResponse(
            success=True,
            total_stocks=data["total_stocks"],
            signals_found=len(data["signals"]),
            signals=signals,
            summary=data["summary"],
            funnel=funnel,
        ).to_dict()
    )


@app.get("/api/screener/fields")
async def screener_fields():
    """返回自定义规则可选的字段列表(字段名 + 中文注释 + 分组)"""
    from scanner.screener import list_fields

    if not db_path.exists():
        return JSONResponse(content={"success": False, "items": [], "error": "数据库不存在"})
    try:
        fields = list_fields(db_path)
    except Exception as e:
        return JSONResponse(content={"success": False, "items": [], "error": str(e)})
    return JSONResponse(content={"success": True, "items": fields})


@app.get("/api/asset/snapshot")
async def asset_snapshot():
    """获取资产快照(市值/股本/估值)。无快照时返回 updated_at 为空。"""
    from data.asset import load_snapshot

    snap = load_snapshot()
    return JSONResponse(content={"success": True, **snap})


@app.post("/api/asset/refresh")
async def asset_refresh(http_request: Request):
    """拉取并更新全市场资产快照(东财源, 可能耗时数秒~数十秒)

    与 /api/update 同属「外部行情抓取」能力, 受 WEB_ENABLE_UPDATE 开关控制。
    抓取逻辑位于 data_tools/asset_fetch.py (不随仓库分发)。
    """
    _demo_protect(http_request, "asset_refresh")
    if not _update_enabled():
        return JSONResponse(
            content={"success": False, "message": "数据更新功能未开启 (WEB_ENABLE_UPDATE)"},
            status_code=403,
        )
    module = _import_asset_fetch()
    if module is None:
        return JSONResponse(
            content={"success": False, "message": "资产抓取模块未就绪 (data_tools/asset_fetch.py)"},
            status_code=500,
        )
    result = module.refresh_snapshot()
    code = 200 if result.get("success") else 500
    return JSONResponse(content={"success": result.get("success"), **result}, status_code=code)


@app.post("/api/screener")
async def screener_scan(request: ScreenerRequest):
    """自定义规则选股: 全部条件 AND 匹配, 结果取每只股票最近一天数据"""
    if not db_path.exists():
        return JSONResponse(content=ScreenerResponse(success=False, error="数据库不存在").to_dict())

    from scanner.screener import scan as screener_scan

    try:
        conds = [
            ScreenerCondition(
                field=str(d.get("field") or "").strip(),
                op=str(d.get("op") or ">").strip(),
                value=float(d.get("value", 0) or 0),
            )
            for d in (request.conditions or [])
            if d.get("field")
        ]
        result = screener_scan(
            db_path,
            conditions=conds,
            limit=request.limit if request.limit > 0 else 50,
            offset=max(0, request.offset),
            sort_field=request.sort_field,
            sort_dir=request.sort_dir,
        )
    except ValueError as e:
        return JSONResponse(content=ScreenerResponse(success=False, error=_safe_error(e)).to_dict())
    except Exception as e:  # pragma: no cover
        return JSONResponse(content=ScreenerResponse(success=False, error=_safe_error(e)).to_dict())

    return JSONResponse(
        content=ScreenerResponse(
            success=True,
            total=result["total"],
            date=result["date"],
            items=result["items"],
        ).to_dict()
    )


@app.post("/api/backtest")
def run_backtest(request: BacktestRequest, http_request: Request):
    """运行回测 (结果带缓存, 数据更新后失效; 可传 refresh=true 强刷)"""
    _demo_protect(http_request, "backtest", request.refresh)
    if not db_path.exists():
        return JSONResponse(content=BacktestResponse(success=False, error="数据库不存在").to_dict())

    def _compute():
        from strategy import run_backtest as run_strategy_backtest

        result = run_strategy_backtest(
            db_path=db_path,
            strategy_type=request.strategy,
            holding_days=request.holding_days,
            lookback_days=request.lookback_days,
            initial_capital=request.initial_capital,
            min_price=request.min_price,
            max_volatility=request.max_volatility,
            stop_loss=request.stop_loss,
            take_profit=request.take_profit,
            exclude_st=request.exclude_st,
            start_date=request.start_date,
            end_date=request.end_date,
            **{
                k: getattr(request, k)
                for k in (
                    "slippage_rate",
                    "max_participation",
                    "enable_limit",
                    "enable_slippage",
                    "enable_volume_cap",
                )
                if hasattr(request, k)
            },
        )

        trades = []
        for t in result.trades:
            trades.append(
                {
                    "code": t.code,
                    "name": t.name,
                    "entry_date": t.entry_date,
                    "exit_date": t.exit_date,
                    "entry_price": round(t.entry_price, 2),
                    "exit_price": round(t.exit_price, 2),
                    "profit_percent": round(t.profit_percent * 100, 2),
                }
            )

        payload = BacktestResponse(
            success=True,
            strategy_name=result.strategy_name,
            start_date=result.start_date,
            end_date=result.end_date,
            initial_capital=result.initial_capital,
            final_capital=result.final_capital,
            total_return=result.total_return,
            annualized_return=result.annualized_return,
            max_drawdown=result.max_drawdown,
            sharpe_ratio=result.sharpe_ratio,
            sortino_ratio=result.sortino_ratio,
            calmar_ratio=result.calmar_ratio,
            volatility=result.volatility,
            total_trades=result.total_trades,
            win_rate=result.win_rate,
            profit_factor=result.profit_factor,
            trades=trades,
            equity_curve=result.equity_curve,
            cost_sensitivity=result.cost_sensitivity,
        ).to_dict()

        # 基准对比(同窗口、同成本口径): 逐票全表读要 5s+, 这里走 market_daily 汇总表。
        try:
            from strategy.benchmark import calculate_equal_weight_benchmark_from_summary

            cost_rate = 2 * 0.0003 + 0.001 + 2 * float(request.slippage_rate or 0.0005)
            curve = calculate_equal_weight_benchmark_from_summary(
                db_path, result.start_date, result.end_date, cost_rate
            )
            if len(curve) > 1:
                b0, b1 = curve[0]["equity"], curve[-1]["equity"]
                bench_return = (b1 - b0) / b0
                step = max(1, len(curve) // 120)
                payload["benchmark"] = {
                    "return": round(bench_return * 100, 2),
                    "excess_return": round((result.total_return - bench_return) * 100, 2),
                    "cost_pct": round(cost_rate * 100, 3),
                    "method": "全市场等权日收益连乘(market_daily), 建仓+清仓一次性成本",
                    "curve": curve[::step],
                }
        except Exception as e:  # 基准是附加信息, 失败不影响回测本身
            logger.warning(f"基准对比计算失败: {e}")

        payload["methodology"] = {
            "modeled": [
                "佣金/印花税/最低佣金",
                "固定比例滑点",
                "成交额参与率上限",
                "T+1 禁卖",
                "涨停不可买/跌停不可卖",
            ],
            "not_modeled": [
                "真实盘口与冲击成本",
                "历史 ST 状态(用当前名称)",
                "退市路径(按最后收盘价退出)",
                "停牌日按最后收盘价估值",
            ],
            "cost_sensitivity": result.cost_sensitivity,
        }
        return payload

    try:
        params = {
            "strategy": request.strategy,
            "holding_days": request.holding_days,
            "lookback_days": request.lookback_days,
            "initial_capital": request.initial_capital,
            "min_price": request.min_price,
            "max_volatility": request.max_volatility,
            "stop_loss": request.stop_loss,
            "take_profit": request.take_profit,
            "exclude_st": request.exclude_st,
            "start_date": request.start_date,
            "end_date": request.end_date,
        }
        data = run_cached("backtest", params, _compute, force_refresh=request.refresh)
        return JSONResponse(content=data)
    except Exception as e:
        return JSONResponse(content=BacktestResponse(success=False, error=_safe_error(e)).to_dict())


# ---- 后台寻优任务 (异步执行 + 进度回传) ----
# 动量寻优网格可达数百组, 串行执行需数分钟, 交互体验差。
# 改用后台线程池执行, 提交即返回 task_id, 前端轮询状态接口获取进度与结果。
_optimize_tasks: dict[str, dict] = {}
_optimize_lock = threading.Lock()
_optimize_pool = ThreadPoolExecutor(max_workers=1)  # 单并发, 避免多个寻优抢占计算资源

# 完成的寻优任务保留时长(秒), 过期清理
_TASK_TTL = 3600.0


def _poll_optimize_tasks():
    now = time.monotonic()
    stale = [
        tid
        for tid, t in _optimize_tasks.items()
        if t["status"] in ("done", "error") and now - t["finished_at"] > _TASK_TTL
    ]
    for tid in stale:
        _optimize_tasks.pop(tid, None)


@app.post("/api/optimize")
def submit_optimize(request: OptimizeRequest, http_request: Request):
    """提交参数寻优任务 (异步执行, 返回 task_id)"""
    _demo_protect(http_request, "optimize")
    if not db_path.exists():
        return JSONResponse(content=OptimizeResponse(success=False, error="数据库不存在").to_dict())
    if request.strategy not in ("momentum", "mean_reversion"):
        return JSONResponse(content={"success": False, "error": f"暂只支持动量/均值回归策略, 当前: {request.strategy}"})

    task_id = uuid.uuid4().hex[:16]
    task = {
        "task_id": task_id,
        "status": "running",  # running / done / error
        "progress": 0,  # 已完成组合数
        "total": 0,  # 总组合数
        "stage": "排队中...",
        "started_at": time.monotonic(),
        "finished_at": None,
        "result": None,
        "error": "",
    }
    with _optimize_lock:
        _optimize_tasks[task_id] = task
        _poll_optimize_tasks()

    def _progress(done: int, total: int):
        task["progress"] = done
        task["total"] = total
        task["stage"] = f"寻优中 {done}/{total}"

    def _run():
        try:
            from strategy.optimization import optimize_with_split

            result = optimize_with_split(
                db_path=db_path,
                strategy_type=request.strategy,
                start_date=request.start_date,
                end_date=request.end_date,
                initial_capital=request.initial_capital,
                progress_callback=_progress,
            )
            data = OptimizeResponse(
                success=True,
                strategy=request.strategy,
                best_params=result.best_params,
                best_return=result.best_return,
                best_sharpe=result.best_sharpe,
                best_drawdown=result.best_drawdown,
                total_combinations=result.total_combinations,
                train_start=result.train_start,
                train_end=result.train_end,
                val_start=result.val_start,
                val_end=result.val_end,
                val_return=result.val_return,
                val_sharpe=result.val_sharpe,
                val_drawdown=result.val_drawdown,
                top_results=[
                    {
                        "params": r["params"],
                        "total_return": r["total_return"],
                        "sharpe_ratio": r["sharpe_ratio"],
                        "max_drawdown": r["max_drawdown"],
                        "win_rate": r["win_rate"],
                    }
                    for r in result.all_results
                ],
            ).to_dict()
            task["status"] = "done"
            task["stage"] = "完成"
            task["result"] = data
        except Exception as e:
            logger.exception("寻优任务失败")
            task["status"] = "error"
            task["stage"] = "失败"
            task["error"] = str(e)
        finally:
            task["finished_at"] = time.monotonic()

    _optimize_pool.submit(_run)

    return JSONResponse(
        content={
            "success": True,
            "task_id": task_id,
            "status": "running",
            "progress": 0,
            "stage": task["stage"],
        }
    )


@app.get("/api/optimize/status/{task_id}")
def optimize_status(task_id: str):
    """查询寻优任务状态与进度"""
    with _optimize_lock:
        task = _optimize_tasks.get(task_id)
    if task is None:
        return JSONResponse(content={"success": False, "error": "任务不存在"})
    return JSONResponse(
        content={
            "success": True,
            "task_id": task_id,
            "status": task["status"],
            "progress": task["progress"],
            "total": task["total"],
            "stage": task["stage"],
            "result": task["result"],
            "error": task["error"],
        }
    )


@app.post("/api/portfolio")
def run_portfolio(request: PortfolioRequest, http_request: Request):
    """运行组合回测 (结果带缓存, 数据更新后失效; 可传 refresh=true 强刷)"""
    _demo_protect(http_request, "portfolio", request.refresh)
    if not db_path.exists():
        return JSONResponse(content=PortfolioResponse(success=False, error="数据库不存在").to_dict())

    def _compute():
        from strategy import run_portfolio_backtest

        strategies = [
            {"name": s, "type": s, "weight": 0, "params": {"holding_days": request.holding_days}}
            for s in request.strategies
        ]

        result = run_portfolio_backtest(
            db_path=db_path,
            strategies=strategies,
            weight_method=request.weight_method,
            initial_capital=request.initial_capital,
            start_date=request.start_date,
            end_date=request.end_date,
        )

        strategy_results = []
        for r in result.strategy_results:
            strategy_results.append(
                {
                    "name": r.strategy_name,
                    "total_return": round(r.total_return * 100, 2),
                    "sharpe_ratio": round(r.sharpe_ratio, 2),
                    "max_drawdown": round(r.max_drawdown * 100, 2),
                }
            )

        return PortfolioResponse(
            success=True,
            name=result.name,
            start_date=result.start_date,
            end_date=result.end_date,
            initial_capital=result.initial_capital,
            final_capital=result.final_capital,
            total_return=result.total_return,
            annualized_return=result.annualized_return,
            max_drawdown=result.max_drawdown,
            sharpe_ratio=result.sharpe_ratio,
            volatility=result.volatility,
            diversification_ratio=result.diversification_ratio,
            strategy_weights=result.strategy_weights,
            correlation_matrix=result.correlation_matrix,
            strategy_results=strategy_results,
        ).to_dict()

    try:
        params = {
            "strategies": request.strategies,
            "weight_method": request.weight_method,
            "holding_days": request.holding_days,
            "initial_capital": request.initial_capital,
            "start_date": request.start_date,
            "end_date": request.end_date,
        }
        data = run_cached("portfolio", params, _compute, force_refresh=request.refresh)
        return JSONResponse(content=data)
    except Exception as e:
        return JSONResponse(content=PortfolioResponse(success=False, error=_safe_error(e)).to_dict())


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

app.include_router(_paper_router.router)
app.include_router(_market_router.router)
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
