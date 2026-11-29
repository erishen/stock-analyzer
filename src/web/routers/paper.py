"""模拟仓路由: 持仓诊断 / 建仓 / 平仓 / 一键清仓 / 策略自动交易。

迁出 web.api 后仍复用 api 模块里的全局状态 (db_path / DATA_DIR),
因此通过 ``from .. import api as _api`` 在调用时按属性取值 —— 这样测试里
``patch("src.web.api.db_path")`` 依然对所有路由生效。
"""

import asyncio
import logging
import os
from datetime import datetime

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

from .. import api as _api
from .. import notify_hook
from ..paper_trading import get_paper
from ..schemas import PaperAddRequest, PaperAutoRequest, PaperClearRequest, PaperCloseRequest

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/api/paper")
async def paper_status():
    """获取模拟仓持仓与实时诊断"""
    if not _api.db_path.exists():
        return JSONResponse(content={"success": False, "message": "分析数据库不存在"})
    pf = get_paper(_api.db_path)
    return JSONResponse(content=pf.get_diagnosis())


def _paper_write_guard() -> None:
    """模拟仓写接口护栏: PAPER_WRITE_DISABLED=1 时禁掉建仓/平仓/清仓/自动交易。

    用于公网 demo (render.yaml): 合成库 + 免费实例, 禁写防止被第三方刷算力。
    本地/私有部署不设该变量, 行为不变。读接口 /api/paper 不受影响。
    """
    if os.environ.get("PAPER_WRITE_DISABLED", "").strip() == "1":
        raise HTTPException(
            status_code=403,
            detail="模拟仓写接口已在演示环境禁用 (PAPER_WRITE_DISABLED=1)",
        )


@router.post("/api/paper/position")
async def paper_add_position(req: PaperAddRequest):
    """模拟建仓 (消耗现金余额, 计入佣金)"""
    _paper_write_guard()
    pf = get_paper(_api.db_path)
    return JSONResponse(
        content=pf.add_position(
            req.code,
            req.buy_price,
            req.shares,
            req.buy_date,
            req.stop_loss,
            req.take_profit,
            deduct_cash=True,
        )
    )


@router.post("/api/paper/close")
async def paper_close_position(req: PaperCloseRequest):
    """模拟卖出"""
    _paper_write_guard()
    pf = get_paper(_api.db_path)
    return JSONResponse(content=pf.close_position(req.code, req.sell_price, req.sell_date, req.shares))


def _notify_clear(result: dict) -> None:
    """把一键清仓结果渲染成 Markdown 推到钉钉群 (尽力而为, 失败只记日志)。"""
    try:
        if not notify_hook.configured():
            return
        details = result.get("details") or []
        skipped = result.get("skipped") or []
        date = datetime.now().strftime("%Y-%m-%d")
        lines = [f"**🧹 模拟仓一键清仓 {date}**", ""]
        if details:
            lines.append(f"**卖出 {len(details)} 只**")
            for d in details:
                lines.append(
                    f"- {d.get('name', '')} {d.get('code', '')} @ {d.get('sell_price', '')}"
                    f" → 回款 {float(d.get('proceeds') or 0):,.2f}"
                )
        if skipped:
            lines.append("")
            lines.append(f"**⚠️ 跳过 {len(skipped)} 只（无最新行情/停牌）**")
            for s in skipped:
                lines.append(f"- {s.get('name', '')} {s.get('code', '')} · {s.get('reason', '')}")
        lines.append("")
        lines.append(f"合计回款 {float(result.get('total_proceeds') or 0):,.2f} | {result.get('message', '')}")
        ok, msg = notify_hook.send_markdown("\n".join(lines), title="模拟仓一键清仓")
        if not ok:
            logger.warning("钉钉推送失败: %s", msg)
    except Exception as e:
        logger.warning("钉钉推送异常: %s", e)


@router.post("/api/paper/clear")
async def paper_clear_all(req: PaperClearRequest):
    """一键清仓: 按最新收盘价卖出全部持仓, 并撤销待成交订单"""
    _paper_write_guard()
    pf = get_paper(_api.db_path)
    result = pf.close_all(req.sell_date)
    # 可选: 推送到钉钉群 (无 data_tools/webhook 时静默跳过, 不影响返回)
    if result.get("success") and (result.get("closed_count") or 0) > 0:
        await asyncio.to_thread(_notify_clear, result)
    return JSONResponse(content=result)


@router.post("/api/paper/auto")
async def paper_auto_run(req: PaperAutoRequest):
    """策略驱动的模拟仓自动交易: 生成信号 -> 次日开盘成交 -> 止损/止盈/到期卖出"""
    _paper_write_guard()
    if not _api.db_path.exists():
        return JSONResponse(content={"success": False, "error": "数据库不存在"})
    try:
        from ..paper_auto_trader import AutoTraderConfig, PaperAutoTrader

        cfg = AutoTraderConfig(
            strategy_type=req.strategy,
            max_positions=req.max_positions,
            position_pct=req.position_pct,
            initial_capital=req.initial_capital,
        )
        trader = PaperAutoTrader(_api.db_path, _api.DATA_DIR / "paper_portfolio.json", cfg)
        if req.reset:
            trader.reset(cfg.initial_capital)
        result = await asyncio.to_thread(trader.run, req.date, req.dry_run)
        return JSONResponse(content=result)
    except Exception as e:  # pragma: no cover
        logger.exception("模拟仓自动交易失败")
        return JSONResponse(content={"success": False, "error": str(e)})
