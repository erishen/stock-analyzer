"""研究路由: 回测 / 参数寻优任务 / 组合回测。"""

import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import api as _api
from ..api_cache import run_cached
from ..schemas import (
    BacktestRequest,
    BacktestResponse,
    OptimizeRequest,
    OptimizeResponse,
    PortfolioRequest,
    PortfolioResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/api/backtest")
def run_backtest(request: BacktestRequest, http_request: Request):
    """运行回测 (结果带缓存, 数据更新后失效; 可传 refresh=true 强刷)"""
    _api._demo_protect(http_request, "backtest", request.refresh)
    if not _api.db_path.exists():
        return JSONResponse(content=BacktestResponse(success=False, error="数据库不存在").to_dict())

    def _compute():
        from strategy import run_backtest as run_strategy_backtest

        result = run_strategy_backtest(
            db_path=_api.db_path,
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
                _api.db_path, result.start_date, result.end_date, cost_rate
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
        return JSONResponse(content=BacktestResponse(success=False, error=_api._safe_error(e)).to_dict())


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


@router.post("/api/optimize")
def submit_optimize(request: OptimizeRequest, http_request: Request):
    """提交参数寻优任务 (异步执行, 返回 task_id)"""
    _api._demo_protect(http_request, "optimize")
    if not _api.db_path.exists():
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
                db_path=_api.db_path,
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


@router.get("/api/optimize/status/{task_id}")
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


@router.post("/api/portfolio")
def run_portfolio(request: PortfolioRequest, http_request: Request):
    """运行组合回测 (结果带缓存, 数据更新后失效; 可传 refresh=true 强刷)"""
    _api._demo_protect(http_request, "portfolio", request.refresh)
    if not _api.db_path.exists():
        return JSONResponse(content=PortfolioResponse(success=False, error="数据库不存在").to_dict())

    def _compute():
        from strategy import run_portfolio_backtest

        strategies = [
            {"name": s, "type": s, "weight": 0, "params": {"holding_days": request.holding_days}}
            for s in request.strategies
        ]

        result = run_portfolio_backtest(
            db_path=_api.db_path,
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
        return JSONResponse(content=PortfolioResponse(success=False, error=_api._safe_error(e)).to_dict())
