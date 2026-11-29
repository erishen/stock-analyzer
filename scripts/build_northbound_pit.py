#!/usr/bin/env python3
"""构建北向资金 PIT 库：季度持股快照 + 每日前十大活跃成交股。

改制背景（2024-05-13 / 2024-08-19）：
  - 北向实时净额、个股日频持股已永久停披露；
  - 官方保留：每季第 5 个北向交易日公布上季末个股持股；每日盘后前十大活跃股成交总额。
  - 东财 kamt 分钟接口现为占位值（净流入恒 0），不可用。

数据源（东财数据中心）：
  holdings  RPT_MUTUAL_HOLDSTOCKNDATE_STA  INTERVAL_TYPE='1' 日频持股，2017-03~2024-08-16
            按季度末交易日取快照（同日多 INTERVAL_TYPE 的 HOLD_SHARES 相同，去重）。
  top10     RPT_MUTUAL_TOP10DEAL          2014-11 至今，北向 MUTUAL_TYPE 001(沪)/003(深)，
            改制后 NET_BUY_AMT 为 null（无方向），仅 DEAL_AMT 可用。

严格 PIT 约定：
  - 持股：季度末数据实际可获知日在季末后第 5 个北向交易日（官方口径），
    effective_date = 该披露日；保守取 disclosure_date = 季末 + 5 个交易日。
    这样因子在季末后约一周才可见，无前视。
  - 活跃股：盘后数据，effective_date = 下一交易日（T 日盘后公布，T+1 才可交易）。

输出：data/stock_northbound_pit.db
  north_holding：一行一个 (code, quarter_end, mutual_type)
  north_top10：一行一个 (trade_date, mutual_type, rank)

用法：
  python scripts/build_northbound_pit.py --holdings --calendar data/stock_analysis.db
  python scripts/build_northbound_pit.py --top10 --start 2014 --end 2026
"""

from __future__ import annotations

import argparse
import bisect
import json
import sqlite3
import time
import urllib.parse
import urllib.request
from pathlib import Path

BASE = "https://datacenter-web.eastmoney.com/api/data/v1/get"
UA = {"User-Agent": "Mozilla/5.0 (compatible; research-northbound-pit/1.0)"}
PAGE_SIZE = 500
OUT_DB = "data/stock_northbound_pit.db"

DDL = """
CREATE TABLE IF NOT EXISTS north_holding (
    code TEXT NOT NULL,
    quarter_end TEXT NOT NULL,       -- 季度末交易日（数据日期）
    effective_date TEXT NOT NULL,    -- PIT 可获知日 = 季末后第5个交易日
    mutual_type TEXT NOT NULL,       -- 001 沪股通 / 003 深股通
    close REAL,
    hold_shares REAL,
    hold_market_cap REAL,
    hold_ratio REAL,                 -- HOLD_SHARES_RATIO 占总股本%
    free_ratio REAL,                 -- FREE_SHARES_RATIO 占流通股%
    fetched_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (code, quarter_end, mutual_type)
);
CREATE INDEX IF NOT EXISTS idx_nh_eff ON north_holding(effective_date);
CREATE INDEX IF NOT EXISTS idx_nh_code ON north_holding(code, quarter_end);

CREATE TABLE IF NOT EXISTS north_top10 (
    trade_date TEXT NOT NULL,
    effective_date TEXT NOT NULL,    -- T+1（盘后公布）
    mutual_type TEXT NOT NULL,       -- 001/003 北向
    rank INTEGER NOT NULL,
    code TEXT NOT NULL,
    name TEXT,
    close REAL,
    change_rate REAL,
    deal_amt REAL,                   -- 成交总额（元），改制后唯一可用方向中性字段
    net_buy_amt REAL,                -- 改制前可能有值，改制后 null
    deal_amount REAL,                -- 成交数量
    mutual_ratio REAL,
    fetched_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (trade_date, mutual_type, rank)
);
CREATE INDEX IF NOT EXISTS idx_nt_eff ON north_top10(effective_date);
CREATE INDEX IF NOT EXISTS idx_nt_code ON north_top10(code, trade_date);

CREATE TABLE IF NOT EXISTS north_fetch_done (
    job_key TEXT PRIMARY KEY,
    rows INTEGER NOT NULL,
    fetched_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

INSERT_H = """INSERT OR REPLACE INTO north_holding
    (code,quarter_end,effective_date,mutual_type,close,hold_shares,hold_market_cap,hold_ratio,free_ratio)
    VALUES (?,?,?,?,?,?,?,?,?)"""
INSERT_T = """INSERT OR REPLACE INTO north_top10
    (trade_date,effective_date,mutual_type,rank,code,name,close,change_rate,deal_amt,net_buy_amt,deal_amount,mutual_ratio)
    VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"""


def fetch(report: str, filt: str, page: int, retries: int = 4) -> dict:
    params = {
        "reportName": report,
        "columns": "ALL",
        "pageNumber": str(page),
        "pageSize": str(PAGE_SIZE),
        "source": "WEB",
        "client": "WEB",
        "filter": filt,
    }
    url = BASE + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=UA)
    last: Exception | None = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last = exc
            time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"fetch failed {report} {filt} page={page}: {last}")


def all_pages(report: str, filt: str) -> list[dict]:
    first = fetch(report, filt, 1)
    result = first.get("result") or {}
    if not first.get("success") or not result:
        return []
    pages = int(result.get("pages") or 0)
    rows = list(result.get("data") or [])
    for page in range(2, pages + 1):
        rows.extend((fetch(report, filt, page).get("result") or {}).get("data") or [])
    return rows


def num(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        v = float(value)
        return None if v != v else v
    except (TypeError, ValueError):
        return None


def norm_date(value: object) -> str:
    return str(value)[:10] if value else ""


def load_calendar(path: str) -> list[str]:
    """读取交易日历（升序）。支持 CSV（每行 YYYY-MM-DD）或既有 SQLite 库。"""
    if path.endswith(".csv"):
        with open(path) as f:
            return sorted({line.strip()[:10] for line in f if line.strip()})
    con = sqlite3.connect(path)
    dates = [
        r[0] for r in con.execute("SELECT DISTINCT date FROM market_daily WHERE date>=? ORDER BY date", ("2016-01-01",))
    ]
    con.close()
    return dates


def quarter_ends(dates: list[str], start: int, end: int) -> list[str]:
    """从交易日历里取每个季度的最后一个交易日。"""
    by_q: dict[str, str] = {}
    for d in dates:
        y, m, _ = d.split("-")
        q = f"{y}-Q{(int(m) - 1) // 3 + 1}"
        by_q[q] = d  # 升序覆盖，最后一个是季末交易日
    out = []
    for q, d in sorted(by_q.items()):
        y = int(q[:4])
        if start <= y <= end:
            out.append(d)
    return out


def effective_after(dates: list[str], trade_date: str, n: int) -> str:
    """trade_date 之后第 n 个交易日作为可获知日（二分查找）。"""
    idx = bisect.bisect_right(dates, trade_date) + n - 1
    return dates[idx] if idx < len(dates) else ""


def build_holdings(con: sqlite3.Connection, calendar_path: str, start: int, end: int) -> int:
    dates = load_calendar(calendar_path)
    if not dates:
        raise RuntimeError(f"交易日历为空：{calendar_path}")
    qends = quarter_ends(dates, start, end)
    # 接口止于 2024-08-16，超出的季度末直接跳过
    qends = [d for d in qends if d <= "2024-08-16"]
    total = 0
    for qe in qends:
        key = f"holding:{qe}"
        if con.execute("SELECT 1 FROM north_fetch_done WHERE job_key=?", (key,)).fetchone():
            continue
        # 季末最后 1-2 交易日偶发无数据：往前回退找最近有数据日
        data_date = qe
        rows = all_pages("RPT_MUTUAL_HOLDSTOCKNDATE_STA", f"(TRADE_DATE='{qe}')")
        if not rows:
            for back in range(1, 6):
                i = bisect.bisect_left(dates, qe) - back
                if i < 0:
                    break
                data_date = dates[i]
                rows = all_pages("RPT_MUTUAL_HOLDSTOCKNDATE_STA", f"(TRADE_DATE='{data_date}')")
                if rows:
                    break
        eff = effective_after(dates, qe, 5)
        batch, seen = [], set()
        for r in rows:
            # 接口 filter 对 INTERVAL_TYPE 无效，这里在代码里过滤；
            # 同 code+mt+date 的多 INTERVAL_TYPE 行 HOLD_SHARES 相同，取第一条。
            if str(r.get("INTERVAL_TYPE") or "") != "1":
                continue
            code = str(r.get("SECURITY_CODE") or "")
            mt = str(r.get("MUTUAL_TYPE") or "")
            if len(code) != 6 or mt not in {"001", "003"}:
                continue
            k = (code, qe, mt)
            if k in seen:
                continue
            seen.add(k)
            batch.append(
                (
                    code,
                    qe,
                    eff,
                    mt,
                    num(r.get("CLOSE_PRICE")),
                    num(r.get("HOLD_SHARES")),
                    num(r.get("HOLD_MARKET_CAP")),
                    num(r.get("HOLD_SHARES_RATIO")),
                    num(r.get("FREE_SHARES_RATIO")),
                )
            )
        con.executemany(INSERT_H, batch)
        con.execute("INSERT OR REPLACE INTO north_fetch_done(job_key,rows) VALUES (?,?)", (key, len(batch)))
        con.commit()
        total += len(batch)
        print(f"  holding {qe} eff={eff}: {len(batch)} rows", flush=True)
    return total


def build_top10(con: sqlite3.Connection, calendar_path: str, start: int, end: int) -> int:
    """按年区间批量拉取北向前十大活跃股，显著减少请求数。"""
    dates = load_calendar(calendar_path)
    if not dates:
        raise RuntimeError(f"交易日历为空：{calendar_path}")
    date_set = set(dates)
    total = 0
    for year in range(start, end + 1):
        key = f"top10:{year}"
        if con.execute("SELECT 1 FROM north_fetch_done WHERE job_key=?", (key,)).fetchone():
            continue
        rows = []
        for mt in ("001", "003"):
            rows.extend(
                all_pages(
                    "RPT_MUTUAL_TOP10DEAL",
                    f"(TRADE_DATE>='{year}-01-01')(TRADE_DATE<='{year}-12-31')(MUTUAL_TYPE='{mt}')",
                )
            )
        batch = []
        for r in rows:
            td = norm_date(r.get("TRADE_DATE"))
            mt = str(r.get("MUTUAL_TYPE") or "")
            if mt not in {"001", "003"} or td not in date_set:  # 只保留交易日、北向
                continue
            eff = effective_after(dates, td, 1)
            batch.append(
                (
                    td,
                    eff,
                    mt,
                    int(r.get("RANK") or 0),
                    str(r.get("SECURITY_CODE") or ""),
                    str(r.get("SECURITY_NAME") or ""),
                    num(r.get("CLOSE_PRICE")),
                    num(r.get("CHANGE_RATE")),
                    num(r.get("DEAL_AMT")),
                    num(r.get("NET_BUY_AMT")),
                    num(r.get("DEAL_AMOUNT")),
                    num(r.get("MUTUAL_RATIO")),
                )
            )
        con.executemany(INSERT_T, batch)
        con.execute("INSERT OR REPLACE INTO north_fetch_done(job_key,rows) VALUES (?,?)", (key, len(batch)))
        con.commit()
        total += len(batch)
        print(f"  top10 {year}: {len(batch)} rows (total {total})", flush=True)
    return total


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--holdings", action="store_true", help="抓取季度持股快照")
    ap.add_argument("--top10", action="store_true", help="抓取每日前十大活跃股")
    ap.add_argument("--calendar", default="data/stock_analysis.db", help="交易日历来源库")
    ap.add_argument("--start", type=int, default=2014)
    ap.add_argument("--end", type=int, default=2026)
    ap.add_argument("--out", default=OUT_DB)
    args = ap.parse_args()

    if not (args.holdings or args.top10):
        ap.error("请指定 --holdings 或 --top10")

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(args.out)
    con.executescript(DDL)
    if args.holdings:
        n = build_holdings(con, args.calendar, args.start, args.end)
        print(f"holdings total: {n}")
    if args.top10:
        n = build_top10(con, args.calendar, args.start, args.end)
        print(f"top10 total: {n}")
    con.close()


if __name__ == "__main__":
    main()
