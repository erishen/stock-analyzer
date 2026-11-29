"""数据体检 / 方法论 / 标的池 (幸存者偏差) 路由。"""

import logging
import sqlite3

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from config import get_stock_klines_db_path

from .. import api as _api

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/api/data-health")
async def data_health(date: str | None = None):
    """日级数据体检 (成交额缺失/涨跌分布/量能/OHLC 一致性)。"""
    try:
        from data.quality import daily_health as _daily_health

        health = _daily_health(get_stock_klines_db_path(), date=date)
        return JSONResponse(content={"success": True, "health": health.to_dict()})
    except Exception as e:
        return JSONResponse(content={"success": False, "error": _api._safe_error(e)}, status_code=500)


@router.get("/api/methodology")
async def methodology():
    """方法论/算法说明 (静态内容, 含各算法的近似口径与未建模项)。"""
    from ..methodology import get_methodology

    return JSONResponse(content=get_methodology())


@router.get("/api/universe/survivorship")
async def universe_survivorship(start: str | None = None, end: str | None = None):
    """幸存者偏差口径: 窗口内新上市/中途停止更新/两端可交易标的数量。

    数据来自 ``code_lifecycle`` 窄表 (``make universe`` 重建), 不扫行情全表。
    """
    from data.universe import survivorship_report

    report = survivorship_report(start, end, _api.DATA_DIR / "stock_klines.db")
    if not report.get("ok"):
        return JSONResponse(content={"success": False, "error": report.get("error")})
    return JSONResponse(content={"success": True, "report": report})


@router.get("/api/universe/asof")
async def universe_asof(date: str | None = None):
    """某交易日真实存在的标的 (first_date <= date <= last_date)。"""
    from data.universe import has_lifecycle, universe_as_of

    klines_db = _api.DATA_DIR / "stock_klines.db"
    if not has_lifecycle(klines_db):
        return JSONResponse(content={"success": False, "error": "缺少 code_lifecycle 表 (请先运行 make universe)"})
    with sqlite3.connect(f"file:{klines_db}?mode=ro", uri=True) as conn:
        target = date or conn.execute("SELECT MAX(last_date) FROM code_lifecycle").fetchone()[0]
    codes = universe_as_of(target, klines_db)
    return JSONResponse(content={"success": True, "date": target, "count": len(codes), "codes": codes})
