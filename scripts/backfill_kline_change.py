#!/usr/bin/env python
"""一次性回填 stock_klines.change_percent / change_amount。

背景: 腾讯与北交所源不提供涨跌幅, 落库长期为 0; 而 stock_analysis 侧一直
按 close / 前收盘现算, 同一概念两套口径, 跨表 join 很容易静默取到 0。
写入侧已在 `StockDataFetcher.save_klines` 改为"写入即按前收盘推导",
本脚本用于把历史里仍是 0 的行补齐 (已有非 0 值代表源端口径, 保留不动)。

用法:
    python scripts/backfill_kline_change.py            # 干跑, 只统计
    python scripts/backfill_kline_change.py --apply    # 实际写入
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from config import get_stock_klines_db_path

_CREATE_LAG = """
CREATE TEMP TABLE _lag AS
SELECT code, date, close,
       LAG(close) OVER (PARTITION BY code ORDER BY date) AS prev
FROM stock_klines
"""

_UPDATE = """
UPDATE stock_klines
SET change_percent = ROUND((_lag.close / _lag.prev - 1) * 100, 4),
    change_amount  = ROUND(_lag.close - _lag.prev, 2)
FROM _lag
WHERE stock_klines.code = _lag.code
  AND stock_klines.date = _lag.date
  AND stock_klines.change_percent = 0
  AND _lag.prev IS NOT NULL
  AND _lag.prev > 0
"""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=None, help="klines 库路径 (默认取 config)")
    ap.add_argument("--apply", action="store_true", help="实际写入; 默认干跑")
    args = ap.parse_args(argv)

    db = Path(args.db) if args.db else Path(get_stock_klines_db_path())
    if not db.exists():
        print(f"库不存在: {db}")
        return 2

    conn = sqlite3.connect(str(db), timeout=60)
    conn.execute("PRAGMA busy_timeout=60000")
    try:
        conn.execute(_CREATE_LAG)
        pending = conn.execute(
            "SELECT COUNT(*) FROM _lag l JOIN stock_klines k USING (code, date) "
            "WHERE k.change_percent = 0 AND l.prev IS NOT NULL AND l.prev > 0"
        ).fetchone()[0]
        total = conn.execute("SELECT COUNT(*) FROM stock_klines").fetchone()[0]
        print(f"库: {db}")
        print(f"总行: {total:,} / 可回填: {pending:,}")
        if not args.apply:
            print("干跑结束; 加 --apply 实际写入")
            return 0

        # 按年分批提交: 单事务 270 万行会留一个巨大的 hot journal,
        # 容器侧只读挂载在事务期间会读到中间状态而报 malformed。
        t0 = time.time()
        updated = 0
        for year in range(2015, 2027):
            conn.execute(
                _UPDATE.replace(
                    "AND _lag.prev IS NOT NULL",
                    f"AND stock_klines.date >= '{year}-01-01' "
                    f"AND stock_klines.date <= '{year}-12-31' "
                    "AND _lag.prev IS NOT NULL",
                )
            )
            chunk = conn.total_changes - updated
            conn.commit()
            if chunk:
                print(f"  {year}: {chunk:,} 行")
            updated = conn.total_changes
        elapsed = time.time() - t0
        left = conn.execute("SELECT COUNT(*) FROM stock_klines WHERE change_percent = 0").fetchone()[0]
        print(f"已更新 {updated:,} 行, 耗时 {elapsed:.1f}s; 剩余 0 值 {left:,} 行 (多为序列首根/无效价)")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
