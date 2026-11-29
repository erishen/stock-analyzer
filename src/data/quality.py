"""行情数据健康自检 + 单条 K 线合法性拦截。

背景: 2026-10 下旬起本地库出现连续多日「全市场中位绝对涨跌 3%~7%」的横截面,
2026-11-27 还有 97% 的成交额缺失、平均成交量约为前一日的 3 倍 —— 这类数据一旦流进
回测/ML/推送, 结论会整体失真, 但不会报错。本模块提供两道闸:

1. :func:`check_bar` / :func:`filter_valid_bars` —— 单条 K 线的硬性一致性检查
   (OHLC 必须为正、high/low 必须包住 open/close), 在写库前拦截;
2. :func:`daily_health` —— 某交易日的横截面体检 (成交额缺失率、中位涨跌幅、
   成交量量级、OHLC 矛盾行数), 给出 ok / warn / fail 三档结论, 供 CLI / Web /
   定时任务共用。

判定阈值都写成常量, 便于按市场变化调整; 结论不做"数据真假"的断言,
只指出"这条横截面不像正常交易日, 请先核对来源"。
"""

from __future__ import annotations

import itertools
import logging
import math
import sqlite3
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# ---- 阈值 (可按经验调整) ----
DISPERSION_WARN_PCT = 2.5  # 全市场中位绝对涨跌幅, A 股常态 0.5%~1%
DISPERSION_FAIL_PCT = 5.0
AMOUNT_ZERO_WARN = 0.50  # 成交额缺失率 (与前一交易日相比的增量也看)
AMOUNT_ZERO_JUMP = 0.20
VOLUME_RATIO_WARN = 2.5  # 当日成交量中位数 / 前一交易日
VOLUME_RATIO_FAIL = 4.0
COVERAGE_WARN = 0.95  # 当日覆盖只数 / 前一交易日

VERDICT_OK = "ok"
VERDICT_WARN = "warn"
VERDICT_FAIL = "fail"


def price_limit_pct(code: str) -> float:
    """按板块推断涨跌幅限制 (仅用于粗筛异常, 不用于交易规则)。"""
    c = code.lower()
    for prefix in ("sh", "sz", "bj"):
        if c.startswith(prefix):
            c = c[len(prefix) :]
            break
    if c.startswith(("300", "301", "688", "689")):
        return 20.0
    if c.startswith(("920", "43", "83", "87")):
        return 30.0
    return 10.0


def check_bar(record: dict[str, Any]) -> str | None:
    """单条 K 线合法性; 合法返回 None, 否则返回原因。"""
    try:
        o, c, h, low = (float(record["open"]), float(record["close"]), float(record["high"]), float(record["low"]))
    except (KeyError, TypeError, ValueError):
        return "OHLC 字段缺失"
    if any(not math.isfinite(v) or v <= 0 for v in (o, c, h, low)):
        return "OHLC 非正或 NaN"
    if h + 1e-6 < max(o, c) or low - 1e-6 > min(o, c):
        return "high/low 未包住 open/close"
    try:
        vol = float(record.get("volume") or 0)
    except (TypeError, ValueError):
        vol = 0.0
    if vol < 0:
        return "volume 为负"
    return None


def filter_valid_bars(records: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """批量过滤, 返回 (保留的行, 丢弃原因计数)。"""
    kept: list[dict[str, Any]] = []
    dropped: dict[str, int] = {}
    for rec in records:
        reason = check_bar(rec)
        if reason is None:
            kept.append(rec)
        else:
            dropped[reason] = dropped.get(reason, 0) + 1
    return kept, dropped


@dataclass
class DailyHealth:
    """某交易日的横截面体检结果。"""

    date: str
    prev_date: str
    rows: int
    prev_rows: int
    coverage: float
    amount_zero_ratio: float
    prev_amount_zero_ratio: float
    median_abs_change_pct: float | None
    baseline_dispersion: float | None
    volume_ratio: float | None
    ohlc_bad: int
    flags: list[str] = field(default_factory=list)
    verdict: str = VERDICT_OK

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "prev_date": self.prev_date,
            "rows": self.rows,
            "prev_rows": self.prev_rows,
            "coverage": round(self.coverage, 4),
            "amount_zero_ratio": round(self.amount_zero_ratio, 4),
            "prev_amount_zero_ratio": round(self.prev_amount_zero_ratio, 4),
            "median_abs_change_pct": None
            if self.median_abs_change_pct is None
            else round(self.median_abs_change_pct, 2),
            "baseline_dispersion": None if self.baseline_dispersion is None else round(self.baseline_dispersion, 2),
            "volume_ratio": None if self.volume_ratio is None else round(self.volume_ratio, 2),
            "ohlc_bad": self.ohlc_bad,
            "flags": list(self.flags),
            "verdict": self.verdict,
        }

    def summary(self) -> str:
        """一行中文结论, 供日志/推送复用。"""
        parts = [f"{self.date} 覆盖 {self.rows:,} 只"]
        if self.median_abs_change_pct is not None:
            parts.append(f"中位绝对涨跌 {self.median_abs_change_pct:.2f}%")
        parts.append(f"成交额缺失 {self.amount_zero_ratio * 100:.0f}%")
        if self.volume_ratio is not None:
            parts.append(f"量能×{self.volume_ratio:.1f}")
        return f"[{self.verdict}] " + " · ".join(parts)


def _load_cross_section(conn: sqlite3.Connection, date: str) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT code, open, close, high, low, volume, amount
        FROM stock_klines WHERE date = ?
        """,
        (date,),
    ).fetchall()


def _baseline_dispersion(conn: sqlite3.Connection, dates: list[str]) -> float | None:
    """近 N 日逐日中位绝对涨跌的中位数。

    dates 为倒序交易日 (dates[0] 最新)。逐对计算 (前一日 → 当日) 的中位绝对涨跌,
    再取这些日值的中位数作为基线; 样本太少 (<5 天) 返回 None, 退回绝对阈值。
    """
    values: list[float] = []
    for cur, prev in itertools.pairwise(dates):
        rows = conn.execute(
            """
            SELECT (k.close / p.close - 1) * 100 AS ch
            FROM stock_klines k JOIN stock_klines p
              ON p.code = k.code AND p.date = ?
            WHERE k.date = ? AND p.close > 0 AND k.close > 0
            """,
            (prev, cur),
        ).fetchall()
        if rows:
            values.append(statistics.median(abs(r["ch"]) for r in rows))
    if len(values) < 5:
        return None
    return statistics.median(values)


def daily_health(db_path: Path | str, date: str | None = None) -> DailyHealth:
    """体检某交易日 (默认最新); 库为空时抛 ValueError。"""
    db = Path(db_path)
    if not db.exists():
        raise FileNotFoundError(f"K 线库不存在: {db}")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        if date is None:
            row = conn.execute("SELECT MAX(date) AS d FROM stock_klines").fetchone()
            date = row["d"] if row else None
        if not date:
            raise ValueError("K 线库没有任何数据")
        prev = conn.execute("SELECT MAX(date) AS d FROM stock_klines WHERE date < ?", (date,)).fetchone()["d"]
        cur_rows = _load_cross_section(conn, date)
        prev_rows = _load_cross_section(conn, prev) if prev else []
        # 近 20 个交易日的"逐日中位绝对涨跌", 用作离散度的相对基线。
        # 绝对阈值(2.5%/5%)假定市场日波动 0.5%~1%, 对噪声偏大的库会天天误报,
        # 因此真实判定条件是"显著高于自身基线", 绝对阈值只作为下限。
        dates_before = [
            r["date"]
            for r in conn.execute(
                "SELECT DISTINCT date FROM stock_klines WHERE date < ? ORDER BY date DESC LIMIT 21", (date,)
            ).fetchall()
        ]
        baseline = _baseline_dispersion(conn, dates_before)
    finally:
        conn.close()

    if not cur_rows:
        raise ValueError(f"{date} 没有任何 K 线记录")

    cur = {r["code"]: r for r in cur_rows}
    prev_map = {r["code"]: r for r in prev_rows}

    rows = len(cur)
    prev_n = len(prev_map)
    coverage = rows / prev_n if prev_n else 0.0

    zero_ratio = sum(1 for r in cur.values() if not (r["amount"] or 0)) / rows
    prev_zero_ratio = sum(1 for r in prev_map.values() if not (r["amount"] or 0)) / prev_n if prev_n else 0.0

    changes = []
    for code, r in cur.items():
        p = prev_map.get(code)
        if p and p["close"]:
            changes.append(abs(r["close"] / p["close"] - 1) * 100)
    median_abs = statistics.median(changes) if changes else None

    vols_cur = [r["volume"] for r in cur.values() if r["volume"]]
    vols_prev = [p["volume"] for p in prev_map.values() if p["volume"]]
    volume_ratio = (
        statistics.median(vols_cur) / statistics.median(vols_prev)
        if vols_cur and vols_prev and statistics.median(vols_prev)
        else None
    )

    ohlc_bad = sum(1 for r in cur.values() if check_bar(dict(r)) is not None)

    disp_warn = max(DISPERSION_WARN_PCT, 2 * baseline) if baseline else DISPERSION_WARN_PCT
    disp_fail = max(DISPERSION_FAIL_PCT, 3 * baseline) if baseline else DISPERSION_FAIL_PCT

    flags: list[str] = []
    if median_abs is not None and median_abs >= disp_warn:
        baseline_note = f", 近 20 日基线 {baseline:.2f}%" if baseline else ", 常态 0.5%~1%"
        flags.append(f"全市场中位绝对涨跌 {median_abs:.2f}% 异常{baseline_note}")
    if zero_ratio >= AMOUNT_ZERO_WARN and zero_ratio - prev_zero_ratio >= AMOUNT_ZERO_JUMP:
        flags.append(f"成交额缺失率 {zero_ratio * 100:.0f}% (前一日 {prev_zero_ratio * 100:.0f}%)")
    if volume_ratio is not None and (volume_ratio >= VOLUME_RATIO_WARN or volume_ratio <= 1 / VOLUME_RATIO_WARN):
        flags.append(f"成交量中位数为前一日的 {volume_ratio:.2f} 倍 (疑似单位从手变股)")
    if prev_n and coverage < COVERAGE_WARN:
        flags.append(f"覆盖 {rows} 只 / 前一日 {prev_n} 只")
    if ohlc_bad:
        flags.append(f"{ohlc_bad} 行 OHLC 自相矛盾 (high/low 未包住 open/close)")

    if (
        (median_abs is not None and median_abs >= disp_fail)
        or (volume_ratio is not None and volume_ratio >= VOLUME_RATIO_FAIL)
        or (prev_n and coverage < 0.85)
    ):
        verdict = VERDICT_FAIL
    elif flags:
        verdict = VERDICT_WARN
    else:
        verdict = VERDICT_OK

    return DailyHealth(
        date=date,
        prev_date=prev or "",
        rows=rows,
        prev_rows=prev_n,
        coverage=coverage,
        amount_zero_ratio=zero_ratio,
        prev_amount_zero_ratio=prev_zero_ratio,
        median_abs_change_pct=median_abs,
        baseline_dispersion=baseline,
        volume_ratio=volume_ratio,
        ohlc_bad=ohlc_bad,
        flags=flags,
        verdict=verdict,
    )
