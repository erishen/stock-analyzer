"""把分析库的当日横截面整理成一条可推送的 markdown 摘要。

只读分析库的**最新交易日**一张横截面 (单条 SQL, 走 ``idx_analysis_date`` 索引),
不在推送路径上跑全市场扫描 / 评分 / 回测 —— 定时任务里应该秒级完成。

口径说明 (写进消息尾部, 免得被当成推荐):
- 「市场宽度」= 当日涨/跌/平家数与中位涨跌幅, 成交额为全市场合计 (元 → 亿元)。
- 「动量观察」= 20 日动量 > 0 且站上 MA20 且 MACD 柱为正, 按 20 日动量降序;
  这是横截面排序的中间产物, 不是买入建议。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import statistics
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

DISCLAIMER = "以上为本地行情数据整理, 不构成投资建议。"
# 全市场中位绝对涨跌幅的健康阈值。A 股正常交易日通常在 0.5%~1% 量级;
# 超过这个数基本意味着库里是模拟数据、口径错了或数据没更新, 推之前先提示一下。
HEALTH_ALERT_PCT = 2.5
TOP_RULE = "20 日动量 > 0 且站上 MA20 且 MACD 柱为正, 按 20 日动量降序"


@dataclass
class Digest:
    title: str
    markdown: str
    date: str
    total_stocks: int
    up: int = 0
    down: int = 0
    flat: int = 0
    median_change_pct: float | None = None
    turnover_yi: float = 0.0
    top: list[dict] = field(default_factory=list)


def _app_root() -> Path:
    # src/notify/digest.py -> parents[2] = apps/stock-analyzer
    return Path(__file__).resolve().parents[2]


def load_names(path: Path | None = None) -> dict[str, str]:
    """股票代码 → 名称; 缓存缺失时返回空表 (消息里退化成只显示代码)。"""
    p = path or (_app_root() / "data" / "stock_info_cache.json")
    try:
        with open(p, encoding="utf-8") as f:
            raw = json.load(f)
        stocks = raw.get("stocks") or {}
        return {k: str(v.get("name") or "") for k, v in stocks.items() if v.get("name")}
    except (OSError, json.JSONDecodeError, AttributeError):
        return {}


def fetch_rows(db_path: Path, date: str | None = None) -> tuple[str, list[dict]]:
    """读最新交易日横截面; 返回 (交易日, 行列表)。"""
    if not Path(db_path).exists():
        raise FileNotFoundError(f"分析库不存在: {db_path}")
    conn = sqlite3.connect(f"file:{Path(db_path)}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        if date is None:
            row = conn.execute("SELECT MAX(date) AS d FROM stock_analysis").fetchone()
            date = row["d"] if row else None
        if not date:
            return "", []
        rows = conn.execute(
            """
            SELECT code, close, change_percent, amount, momentum_20d, close_ma20_ratio, macd_hist
            FROM stock_analysis
            WHERE date = ?
            """,
            (date,),
        ).fetchall()
        return date, [dict(r) for r in rows]
    finally:
        conn.close()


def _pct(value: float | None, digits: int = 2) -> str:
    """已是百分比单位的字段 (change_percent = 4.05 → "+4.05%")。"""
    if value is None:
        return "—"
    return f"{value:+.{digits}f}%"


def _ratio_pct(value: float | None, digits: int = 2) -> str:
    """比率型字段 (动量 0.0942 → "+9.42%", MA20 偏离 0.021 → "+2.10%")。"""
    if value is None:
        return "—"
    return f"{value * 100:+.{digits}f}%"


def _num(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "—"
    return f"{value:,.{digits}f}"


def _rank(rows: list[dict], top_n: int) -> tuple[list[dict], bool]:
    """按动量降序挑观察名单; 返回 (名单, 是否用了补齐)。"""
    ranked = sorted(
        (r for r in rows if r.get("momentum_20d") is not None and r.get("close") is not None),
        key=lambda r: r["momentum_20d"],
        reverse=True,
    )
    strong = [
        r
        for r in ranked
        if r["momentum_20d"] > 0 and (r.get("close_ma20_ratio") or 0) > 1 and (r.get("macd_hist") or 0) > 0
    ][:top_n]
    if len(strong) >= top_n:
        return strong, False
    picked = list(strong)
    for r in ranked:
        if len(picked) >= top_n:
            break
        if r not in picked:
            picked.append(r)
    return picked, True


def format_markdown(
    date: str,
    rows: list[dict],
    *,
    top_n: int = 10,
    names: dict[str, str] | None = None,
    generated_at: str | None = None,
) -> str:
    """把横截面行渲染成钉钉 markdown (纯函数, 便于测试)。"""
    names = names or {}
    generated_at = generated_at or datetime.now().strftime("%Y-%m-%d %H:%M")

    changes = [r["change_percent"] for r in rows if r.get("change_percent") is not None]
    up = sum(1 for c in changes if c > 0)
    down = sum(1 for c in changes if c < 0)
    flat = sum(1 for c in changes if c == 0)
    median_pct = statistics.median(changes) if changes else None
    median_abs = statistics.median(abs(c) for c in changes) if changes else None
    turnover = sum(r.get("amount") or 0 for r in rows) / 1e8

    picked, filled = _rank(rows, top_n)
    suffix = " · 强票不足, 按动量补齐" if filled else ""

    lines = [
        f"### A股速览 {date}",
        f"> 本地分析库 · 覆盖 {len(rows):,} 只 · 生成于 {generated_at}",
        "",
        "**市场宽度**",
        f"- 上涨 {up:,} / 下跌 {down:,} / 平盘 {flat:,}",
        f"- 中位涨跌幅 {_pct(median_pct)} · 成交额合计 {turnover:,.0f} 亿",
    ]
    if median_abs is not None and median_abs >= HEALTH_ALERT_PCT:
        lines.append(f"> ⚠️ 全市场中位绝对涨跌 {median_abs:.2f}% 明显高于常态, 请先确认数据已更新、且库内不是模拟数据")
    lines += [
        "",
        f"**动量观察 (前 {len(picked)} 只{suffix})**",
        f"> 筛选条件: {TOP_RULE}",
    ]
    for i, r in enumerate(picked, 1):
        name = names.get(r["code"], "")
        label = f"{r['code']} {name}".strip()
        lines.append(
            f"{i}. {label} — 收 {_num(r.get('close'))} · 涨跌 {_pct(r.get('change_percent'))}"
            f" · 20日动量 {_ratio_pct(r.get('momentum_20d'))}"
            f" · 距MA20 {_ratio_pct((r.get('close_ma20_ratio') or 1) - 1)}"
        )
    lines += ["", f"> {DISCLAIMER}"]
    return "\n".join(lines)


def build_digest(
    db_path: Path | None = None,
    *,
    top_n: int = 10,
    date: str | None = None,
    names: dict[str, str] | None = None,
) -> Digest:
    """构造当日摘要 (含标题与 markdown 正文)。"""
    from config import get_stock_analysis_db_path

    db = Path(db_path) if db_path else Path(get_stock_analysis_db_path())
    trade_date, rows = fetch_rows(db, date)
    if not trade_date or not rows:
        raise ValueError(f"分析库里没有可用数据: {db}")

    md = format_markdown(trade_date, rows, top_n=top_n, names=names if names is not None else load_names())
    changes = [r["change_percent"] for r in rows if r.get("change_percent") is not None]
    picked, _filled = _rank(rows, top_n)
    return Digest(
        title=f"A股速览 {trade_date}",
        markdown=md,
        date=trade_date,
        total_stocks=len(rows),
        up=sum(1 for c in changes if c > 0),
        down=sum(1 for c in changes if c < 0),
        flat=sum(1 for c in changes if c == 0),
        median_change_pct=statistics.median(changes) if changes else None,
        turnover_yi=sum(r.get("amount") or 0 for r in rows) / 1e8,
        top=picked,
    )
