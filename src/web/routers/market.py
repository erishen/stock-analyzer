"""行情与市场路由: 指标词典 / 全库统计 / 行业轮动 / 市场择时与历史 / 股票列表与个股详情。"""

import logging
import sqlite3

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import api as _api
from ..api_cache import run_cached
from ..schemas import (
    MarketHistoryResponse,
    MarketTimingResponse,
    SectorItem,
    SectorResponse,
    StatsResponse,
    StockDetailResponse,
    StockRowItem,
    StocksResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter()


# stats 全表聚合(700万行)耗时数秒, 结果仅随 ETL 变化, 缓存 10 分钟
_stats_cache: dict = {"data": None, "ts": 0.0}


@router.get("/api/indicators")
async def get_indicators():
    """指标数学词典: 51 个技术指标的数学定义 + 人话含义 + 信号判读。

    与 AI 选股 Agent 提示词同源(见 src/agent/math_glossary.py),
    前端「术语字典」页面据此渲染「指标数学」分类。
    """
    from src.agent.math_glossary import INDICATOR_MATH, SCHEMA_GLOSSARY_KEYS

    return {"success": True, "indicators": INDICATOR_MATH, "core_keys": SCHEMA_GLOSSARY_KEYS}


@router.get("/api/stats")
async def get_stats():
    """获取数据统计"""
    if not _api.db_path.exists():
        return JSONResponse(content=StatsResponse(success=False, error="数据库不存在").to_dict())

    import time as _time

    if _stats_cache["data"] is not None and _time.time() - _stats_cache["ts"] < 600:
        return JSONResponse(content=_stats_cache["data"])

    with sqlite3.connect(str(_api.db_path)) as conn:
        try:
            cursor = conn.execute("""
                SELECT
                    COUNT(DISTINCT code) as stock_count,
                    COUNT(*) as total_records,
                    MIN(date) as min_date,
                    MAX(date) as max_date
                FROM stock_analysis
            """)
            row = cursor.fetchone()

            cursor = conn.execute("PRAGMA table_info(stock_analysis)")
            columns = cursor.fetchall()
            indicator_cols = [
                c[1]
                for c in columns
                if c[1]
                not in [
                    "id",
                    "code",
                    "date",
                    "open",
                    "close",
                    "high",
                    "low",
                    "volume",
                    "amount",
                    "amplitude",
                    "change_percent",
                    "change_amount",
                    "turnover_rate",
                    "created_at",
                ]
            ]

            payload = StatsResponse(
                success=True,
                stock_count=row[0],
                total_records=row[1],
                min_date=row[2] or "",
                max_date=row[3] or "",
                indicator_count=len(indicator_cols),
            ).to_dict()
            _stats_cache["data"] = payload
            _stats_cache["ts"] = _time.time()
            return JSONResponse(content=payload)
        except KeyError as e:
            return JSONResponse(content=StatsResponse(success=False, error=_api._safe_error(e)).to_dict())

        except Exception as e:
            return JSONResponse(content=StatsResponse(success=False, error=_api._safe_error(e)).to_dict())


@router.get("/api/sector")
async def get_sector(http_request: Request, refresh: bool = False):
    """获取行业轮动 (结果带缓存, 数据更新后失效; 可传 refresh=true 强刷)"""
    _api._demo_protect(http_request, "sector", refresh)
    if not _api.db_path.exists():
        return JSONResponse(content=SectorResponse(success=False, error="数据库不存在").to_dict())

    def _compute():
        from strategy import run_sector_analysis

        result = run_sector_analysis(_api.db_path)

        sectors = []
        for s in result.sectors[:20]:
            sectors.append(
                SectorItem(
                    name=s.name,
                    momentum=s.momentum,
                    strength=s.strength.value,
                    stock_count=len(s.stocks),
                    top_stocks=s.stocks[:5],
                )
            )

        rotation_signals = []
        for r in result.rotations:
            rotation_signals.append(
                {
                    "sector": r.sector,
                    "signal": r.signal.value,
                    "score": round(r.score, 2),
                    "confidence": round(r.score, 2),
                    "reason": r.reason,
                }
            )

        return SectorResponse(
            success=True,
            analysis_date=result.date,
            sectors=sectors,
            rotation_signals=rotation_signals,
            snapshot=getattr(result, "snapshot", {}),
        ).to_dict()

    try:
        data = run_cached("sector", {}, _compute, force_refresh=refresh)
        return JSONResponse(content=data)
    except Exception as e:
        return JSONResponse(content=SectorResponse(success=False, error=_api._safe_error(e)).to_dict())


@router.get("/api/market-timing")
async def get_market_timing(http_request: Request, refresh: bool = False):
    """获取大盘择时 (结果带缓存, 数据更新后失效; 可传 refresh=true 强刷)"""
    _api._demo_protect(http_request, "market_timing", refresh)
    if not _api.db_path.exists():
        return JSONResponse(content=MarketTimingResponse(success=False, error="数据库不存在").to_dict())

    def _compute():
        from strategy import run_market_timing

        result = run_market_timing(_api.db_path)

        return MarketTimingResponse(
            success=True,
            state=result.state.value,
            score=result.score,
            position_advice=result.signal,
            indicators={
                "均线趋势": result.ma_trend,
                "RSI强弱": result.rsi_level,
                "波动率": result.volatility,
                "市场广度": {
                    "value": round(result.breadth * 100, 2),
                    "signal": "neutral",
                },
            },
        ).to_dict()

    try:
        data = run_cached("market_timing", {}, _compute, force_refresh=refresh)
        return JSONResponse(content=data)
    except Exception as e:
        return JSONResponse(content=MarketTimingResponse(success=False, error=_api._safe_error(e)).to_dict())


@router.get("/api/market/history")
async def market_history(days: int = 90):
    """获取全市场近期走势 (日均收盘/涨跌/RSI/市场广度/波动率), 用于图表展示"""
    if not _api.db_path.exists():
        return JSONResponse(content=MarketHistoryResponse(success=False, error="数据库不存在").to_dict())

    days = max(10, min(int(days), 500))

    def _compute():
        import pandas as pd

        # 延迟导入: api 既被 `src.web.api` 也被 `web.api`(测试) 两种方式加载,
        # 顶层相对导入 `..data` 在后者会越界。
        from data import market_summary

        with sqlite3.connect(str(_api.db_path)) as conn:
            if market_summary.table_ready(_api.db_path):
                # 快路径: 读 ETL 维护的 market_daily(1,430 行窄表), 毫秒级。
                # 多取 20 行用于算 20 日波动率, 再切回请求的窗口。
                rows = conn.execute(
                    """
                    SELECT date, avg_close, avg_ma5, avg_ma20, avg_change, avg_rsi, breadth
                    FROM market_daily ORDER BY date DESC LIMIT ?
                    """,
                    (days + 20,),
                ).fetchall()[::-1]
            else:
                rows = []

        if not rows:
            return _market_history_slow(days)

        changes_all = [r[4] for r in rows]
        s = pd.Series(changes_all)
        rolling = s.rolling(20).std()
        rows = rows[-days:]
        vol = []
        for i in range(len(rows)):
            idx_all = len(changes_all) - len(rows) + i
            v = rolling.iloc[idx_all]
            vol.append(None if pd.isna(v) else float(v))

        dates = [r[0] for r in rows]
        return MarketHistoryResponse(
            success=True,
            days=len(dates),
            start_date=dates[0],
            end_date=dates[-1],
            dates=dates,
            avg_close=[round(r[1], 2) if r[1] is not None else None for r in rows],
            avg_ma5=[round(r[2], 2) if r[2] is not None else None for r in rows],
            avg_ma20=[round(r[3], 2) if r[3] is not None else None for r in rows],
            avg_change=[round(r[4], 2) if r[4] is not None else None for r in rows],
            avg_rsi=[round(r[5], 2) if r[5] is not None else None for r in rows],
            breadth=[round(r[6] * 100, 2) if r[6] is not None else None for r in rows],
            volatility=[round(v, 4) if v is not None else None for v in vol],
        ).to_dict()

    def _market_history_slow(days: int):

        import pandas as pd

        with sqlite3.connect(str(_api.db_path)) as conn:
            # 最近 days 个交易日
            trade_dates = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT date FROM stock_analysis ORDER BY date DESC LIMIT ?", (days,)
                ).fetchall()
            ][::-1]
            if not trade_dates:
                return MarketHistoryResponse(success=False, error="无数据").to_dict()

            rows = conn.execute(
                """
                SELECT date,
                       AVG(close) as avg_close,
                       AVG(ma5) as avg_ma5,
                       AVG(ma20) as avg_ma20,
                       AVG(change_percent) as avg_change,
                       AVG(rsi) as avg_rsi,
                       SUM(CASE WHEN change_percent > 0 THEN 1 ELSE 0 END) * 1.0
                           / NULLIF(SUM(CASE WHEN change_percent <> 0 THEN 1 ELSE 0 END), 0) as breadth
                FROM stock_analysis
                WHERE date >= ?
                GROUP BY date
                ORDER BY date
                """,
                (trade_dates[0],),
            ).fetchall()

        dates = [r[0] for r in rows]
        closes = [r[1] for r in rows]
        ma5s = [r[2] for r in rows]
        ma20s = [r[3] for r in rows]
        changes = [r[4] for r in rows]
        rsis = [r[5] for r in rows]
        # 广度 = 上涨家数 / 有涨跌家数。全天全平盘(或当日无有效涨跌幅)时分母为 NULL,
        # 此时给 None 让前端断线, 而不是画成 0% —— "0% 上涨"是一个误导性结论。
        breadths = [(r[6] * 100) if r[6] is not None else None for r in rows]

        # 波动率 = 近20个交易日 日均涨跌幅(%) 的滚动标准差
        vol = [None] * len(changes)
        s = pd.Series(changes)
        rolling = s.rolling(20).std()
        for i in range(len(changes)):
            if not pd.isna(rolling.iloc[i]):
                vol[i] = float(rolling.iloc[i])
            else:
                vol[i] = None if i < len(changes) else 0

        return MarketHistoryResponse(
            success=True,
            days=len(dates),
            start_date=dates[0],
            end_date=dates[-1],
            dates=dates,
            avg_close=[round(c, 2) if c is not None else None for c in closes],
            avg_ma5=[round(m, 2) if m is not None else None for m in ma5s],
            avg_ma20=[round(m, 2) if m is not None else None for m in ma20s],
            avg_change=[round(c, 2) if c is not None else None for c in changes],
            avg_rsi=[round(r, 2) if r is not None else None for r in rsis],
            breadth=[round(b, 2) if b is not None else None for b in breadths],
            volatility=[round(v, 4) if v is not None else None for v in vol],
        ).to_dict()

    try:
        data = run_cached("market_history", {"days": days}, _compute, force_refresh=False)
        return JSONResponse(content=data)
    except Exception as e:
        return JSONResponse(content=MarketHistoryResponse(success=False, error=_api._safe_error(e)).to_dict())


def get_market_by_code(code: str) -> str:
    """按代码前缀判断市场板块

    上交所: 60x 主板, 688/689 科创板
    深交所: 000/001/002/003 主板, 300/301/302 创业板
    北交所: 43x/83x/87x/88x/920 (当前库暂无)

    兼容带市场前缀的代码 (sh600519 / sz000001 / bj8xxxxx) 与纯六位代码。
    """
    raw = str(code or "").strip().lower()
    if raw[:2] in ("sh", "sz", "bj"):
        raw = raw[2:]
    if not raw or not raw.isdigit():
        return "其他"
    if raw.startswith(("688", "689")):
        return "科创板"
    if raw.startswith("60"):
        return "上证主板"
    if raw.startswith(("300", "301", "302")):
        return "创业板"
    if raw.startswith(("000", "001", "002", "003")):
        return "深证主板"
    if raw.startswith(("43", "83", "87", "88", "920")):
        return "北交所"
    return "其他"


# 市场筛选值 -> 板块名集合
MARKET_FILTERS: dict[str, set[str]] = {
    "sh": {"上证主板", "科创板"},
    "sz": {"深证主板", "创业板"},
    "bj": {"北交所"},
    "sh_main": {"上证主板"},
    "star": {"科创板"},
    "sz_main": {"深证主板"},
    "chinext": {"创业板"},
    "bse": {"北交所"},
}


@router.get("/api/stocks")
async def get_stocks(
    page: int = 1,
    page_size: int = 50,
    search: str = "",
    date: str = "",
    market: str = "",
    sort_by: str = "code",
    sort_order: str = "asc",
):
    """全市场行情分页查询

    Args:
        page: 页码 (从 1 开始)
        page_size: 每页数量 (1-200)
        search: 按代码或名称模糊搜索
        date: 交易日 (默认最新)
        market: 市场筛选 sh|sz|bj 或板块 sh_main|star|sz_main|chinext|bse
        sort_by: 排序字段 code|change_percent|volume|amount|turnover_rate
        sort_order: asc|desc
    """
    if not _api.db_path.exists():
        return JSONResponse(content=StocksResponse(success=False, error="数据库不存在").to_dict())

    try:
        page = max(1, page)
        page_size = min(200, max(1, page_size))

        with sqlite3.connect(str(_api.db_path)) as conn:
            # 交易日: 默认取最近的完整交易日
            # 最新日期可能只有部分市场完成更新(如北交所先入库、沪深增量未跑, 或
            # 收盘后过早拉取时源端尚未发布部分深市当日 bar), 覆盖不足近期峰值 97%
            # 时向前回退, 保证默认视图是全市场统一列表。
            # 阈值曾为 90%: 2026-11-27 缺 216 只(4%)仍被判为完整交易日, 界面把残缺
            # 的一天当全市场展示, 下游横截面选股/信号随之失真, 故收紧到 97%。
            if not date:
                recent = conn.execute(
                    """
                    SELECT date, COUNT(DISTINCT code) AS c
                    FROM stock_analysis
                    WHERE date IN (SELECT DISTINCT date FROM stock_analysis ORDER BY date DESC LIMIT 7)
                    GROUP BY date
                    ORDER BY date DESC
                    """
                ).fetchall()
                if recent:
                    peak = max(r[1] for r in recent)
                    date = next((r[0] for r in recent if r[1] >= peak * 0.97), recent[0][0])
                else:
                    date = ""

            rows = conn.execute(
                """
                SELECT code, open, high, low, close, change_percent, volume, amount, turnover_rate
                FROM stock_analysis
                WHERE date = ?
                """,
                (date,),
            ).fetchall()

        if not rows:
            return JSONResponse(
                content=StocksResponse(success=True, date=date, page=page, page_size=page_size).to_dict()
            )

        # 名称: 仅从本地缓存取, 不触发网络请求
        from data import get_stock_info_fetcher

        fetcher = get_stock_info_fetcher()
        items: list[StockRowItem] = []
        for r in rows:
            items.append(
                StockRowItem(
                    code=r[0],
                    name=fetcher.get_cached_name(r[0]) or r[0],
                    market=get_market_by_code(r[0]),
                    open=r[1] or 0,
                    high=r[2] or 0,
                    low=r[3] or 0,
                    close=r[4] or 0,
                    change_percent=r[5] or 0,
                    volume=r[6] or 0,
                    amount=r[7] or 0,
                    turnover_rate=round(r[8] or 0, 4),
                )
            )

        # 搜索: 代码前缀或名称包含
        if search:
            s = search.strip().lower()
            items = [i for i in items if i.code.startswith(s) or (i.name and s in i.name.lower())]

        # 市场筛选
        markets = MARKET_FILTERS.get(market)
        if markets:
            items = [i for i in items if i.market in markets]

        # 排序
        sort_keys = {"code", "change_percent", "volume", "amount", "turnover_rate", "close"}
        if sort_by not in sort_keys:
            sort_by = "code"
        items.sort(key=lambda i: getattr(i, sort_by), reverse=(sort_order == "desc"))

        total = len(items)
        total_pages = (total + page_size - 1) // page_size
        start = (page - 1) * page_size

        return JSONResponse(
            content=StocksResponse(
                success=True,
                date=date,
                total=total,
                page=page,
                page_size=page_size,
                total_pages=total_pages,
                items=items[start : start + page_size],
            ).to_dict()
        )
    except Exception as e:
        return JSONResponse(content=StocksResponse(success=False, error=_api._safe_error(e)).to_dict())


# 区间收益窗口 (交易日); None 表示上市以来(整个可用历史)
_PERIOD_WINDOWS = {"1月": 22, "3月": 66, "6月": 132, "1年": 244, "2年": 488, "3年": 732, "5年": 1220, "全部": None}


@router.get("/api/stock/{code}")
async def get_stock_detail(code: str, limit: int = 120, days: int = 250):
    """单只股票详情: 历史 K 线 + 最新指标 + 区间收益

    Args:
        code: 六位股票代码
        limit: 返回的 K 线条数 (最近 limit 个交易日)
        days: 用于计算区间收益与指标的历史窗口 (默认 250, 覆盖约 1 年)
    """
    if not _api.db_path.exists():
        return JSONResponse(content=StockDetailResponse(success=False, error="数据库不存在").to_dict())

    try:
        limit = min(3000, max(10, limit))
        days = min(3000, max(60, days))
        with sqlite3.connect(str(_api.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT date, open, high, low, close, volume, amount, turnover_rate,
                       change_percent, ma5, ma10, ma20, ma60,
                       macd, macd_hist, rsi, kdj_k, kdj_d, kdj_j,
                       boll_upper, boll_mid, boll_lower, atr
                FROM stock_analysis
                WHERE code = ?
                ORDER BY date DESC
                LIMIT ?
                """,
                (code, days),
            ).fetchall()
            rows = [dict(r) for r in rows]

        if not rows:
            return JSONResponse(
                content=StockDetailResponse(success=False, code=code, error="未找到该股票数据").to_dict()
            )

        rows.reverse()  # 升序: 旧 → 新

        # 名称: 仅从本地缓存取, 不触发网络请求
        from data import get_stock_info_fetcher

        fetcher = get_stock_info_fetcher()
        name = fetcher.get_cached_name(code) or code
        market = get_market_by_code(code)

        # 资产快照 (市值/股本/估值, 本地 asset_snapshot.db)。无记录则返回空 dict
        from data.asset import load_snapshot

        asset = {}
        for a in load_snapshot().get("items", []):
            if a.get("code") == code:
                asset = a
                break

        last = rows[-1]
        latest = {
            "date": last["date"],
            "open": round(last["open"] or 0, 2),
            "high": round(last["high"] or 0, 2),
            "low": round(last["low"] or 0, 2),
            "close": round(last["close"] or 0, 2),
            "volume": last["volume"] or 0,
            "amount": last["amount"] or 0,
            "turnover_rate": round(last["turnover_rate"] or 0, 4),
            "change_percent": round(last["change_percent"] or 0, 2),
        }

        indicators = {
            "ma5": round(last["ma5"] or 0, 2),
            "ma10": round(last["ma10"] or 0, 2),
            "ma20": round(last["ma20"] or 0, 2),
            "ma60": round(last["ma60"] or 0, 2),
            "macd": round(last["macd"] or 0, 3),
            "macd_hist": round(last["macd_hist"] or 0, 3),
            "rsi": round(last["rsi"] or 0, 2),
            "kdj_k": round(last["kdj_k"] or 0, 2),
            "kdj_d": round(last["kdj_d"] or 0, 2),
            "kdj_j": round(last["kdj_j"] or 0, 2),
            "boll_upper": round(last["boll_upper"] or 0, 2),
            "boll_mid": round(last["boll_mid"] or 0, 2),
            "boll_lower": round(last["boll_lower"] or 0, 2),
            "atr": round(last["atr"] or 0, 2),
        }

        # 区间收益: 当前收盘价相对 N 个交易日前 (或上市以来) 收盘价
        closes = [r["close"] for r in rows]
        cur = closes[-1]
        period_returns: dict[str, float] = {}
        for label, w in _PERIOD_WINDOWS.items():
            base = closes[0] if w is None else (closes[len(closes) - 1 - w] if len(closes) - 1 - w >= 0 else None)
            if base is None:
                period_returns[label] = None  # 历史不足
            else:
                period_returns[label] = round(((cur / base) - 1) * 100, 2) if base else None

        kline = [
            {
                "date": r["date"],
                "open": round(r["open"] or 0, 2),
                "high": round(r["high"] or 0, 2),
                "low": round(r["low"] or 0, 2),
                "close": round(r["close"] or 0, 2),
                "volume": r["volume"] or 0,
                "change_percent": round(r["change_percent"] or 0, 2),
                "ma5": round(r["ma5"] or 0, 2),
                "ma10": round(r["ma10"] or 0, 2),
                "ma20": round(r["ma20"] or 0, 2),
                "ma60": round(r["ma60"] or 0, 2),
            }
            for r in rows[-limit:]
        ]

        return JSONResponse(
            content=StockDetailResponse(
                success=True,
                code=code,
                name=name,
                market=market,
                latest=latest,
                indicators=indicators,
                period_returns=period_returns,
                kline=kline,
                asset=asset,
            ).to_dict()
        )
    except Exception as e:
        return JSONResponse(content=StockDetailResponse(success=False, code=code, error=_api._safe_error(e)).to_dict())
