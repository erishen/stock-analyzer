"""一次性修复 stock_klines 里的成交量单位 (手 vs 股)。

背景
----
库内约定 volume 单位是**股**。腾讯/新浪源返回的就是股, 但东财源 (`stock_zh_a_hist`)
的 `成交量` 是**手**, 早期落库没有换算, 于是凡走东财回退的票, 其历史 volume 比真实值
小 100 倍。结果是同一只股票的量能序列会在"源切换日"凭空跳 100 倍; 跨这段的回测、
量比/换手率、以及日级体检的 `volume_ratio` 全部失真 (2026-11-27 体检的 ×51.8 就是
这批票和正常票混在一起的产物)。

判定依据
--------
只修**能用成交额自证**的行: 东财同时给了 `成交额`(元), 所以
`隐含股数 = 成交额 / 收盘价`。若 `volume ≈ 隐含股数 / 100` 则该行是手; 若
`volume ≈ 隐含股数` 则已经是股; 其余(含成交额缺失、停牌、数据异常)一律不动, 只统计。

用法
----
    python scripts/repair_kline_units.py                    # 干跑, 只出报告
    python scripts/repair_kline_units.py --date 2026-11-27   # 只看某一天
    python scripts/repair_kline_units.py --apply             # 真正写库(先备份)
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from investkit_utils.db import get_stock_klines_db_path

# 判定容差: 隐含股数与 volume 的比值落在 [0.9, 1.1] 视为"就是这个口径"。
# 留 10% 是因为收盘价与当日 VWAP 存在天然差异(集合竞价/大单冲击)。
TOL = 0.10


def classify(volume: float, amount: float, close: float) -> str:
    """返回 'share' / 'hand' / 'unknown'。"""
    if volume <= 0 or amount <= 0 or close <= 0:
        return "unknown"
    implied_shares = amount / close
    if implied_shares <= 0:
        return "unknown"
    if abs(volume / implied_shares - 1) <= TOL:
        return "share"
    if abs(volume / (implied_shares / 100) - 1) <= TOL:
        return "hand"
    return "unknown"


def main() -> int:
    ap = argparse.ArgumentParser(description="修复 K 线成交量单位(手→股)")
    ap.add_argument("--db", default=None, help="K 线库路径(默认取 INVESTKIT 配置)")
    ap.add_argument("--date", default=None, help="只处理某一天(YYYY-MM-DD)")
    ap.add_argument("--apply", action="store_true", help="写库(默认只干跑)")
    args = ap.parse_args()

    db = Path(args.db or get_stock_klines_db_path())
    if not db.exists():
        print(f"[error] 库不存在: {db}")
        return 2

    sql = "SELECT code, date, volume, amount, close FROM stock_klines WHERE amount > 0 AND close > 0 AND volume > 0"
    if args.date:
        sql += " AND date = ?"

    con = sqlite3.connect(str(db))
    cur = con.cursor()
    stats = {"share": 0, "hand": 0, "unknown": 0}
    fixes: list[tuple[float, str, str]] = []
    years: dict[str, int] = {}

    for row in cur.execute(sql, (args.date,) if args.date else ()):
        code, date, volume, amount, close = row
        kind = classify(volume, amount, close)
        stats[kind] += 1
        if kind == "hand":
            fixes.append((round(volume * 100), code, date))
            years[date[:4]] = years.get(date[:4], 0) + 1

    total = sum(stats.values())
    print(f"库: {db}")
    print(
        f"可自证行: {total:,}  (已按股: {stats['share']:,} / 实为手: {stats['hand']:,} / 判不出: {stats['unknown']:,})"
    )
    if years:
        print("待修行按年份:", ", ".join(f"{y}:{n:,}" for y, n in sorted(years.items())))
    if not fixes:
        print("没有需要修的行。")
        con.close()
        return 0

    print(f"待修行示例: {fixes[:3]}")
    if not args.apply:
        print("干跑结束, 未写库。确认无误后加 --apply。")
        con.close()
        return 0

    backup = db.with_suffix(db.suffix + f".bak_units_{datetime.now():%Y%m%d-%H%M%S}")
    shutil.copy2(db, backup)
    print(f"已备份: {backup}")

    cur.executemany("UPDATE stock_klines SET volume = ? WHERE code = ? AND date = ?", fixes)
    con.commit()
    con.close()
    print(f"已修复 {len(fixes):,} 行 (volume ×100)。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
