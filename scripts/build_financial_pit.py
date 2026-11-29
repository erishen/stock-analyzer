#!/usr/bin/env python3
"""构建 A 股财报 PIT 库：按「公告日期」生效，保留重述版本。

数据源：东方财富数据中心 RPT_LICO_FN_CPD（业绩报表），按报告期批量拉取。
每个 (code, report_date) 可有多条记录（首次披露 / 修订），用 notice_date +
eit_time 区分版本。查询侧必须按 as_of_date 取 notice_date <= as_of 的最新
版本，禁止用 report_date 直接对齐交易日（那会引入未来函数）。

输出：data/stock_financial_pit.db
  - financial_pit：逐版本财报原始指标
  - pit_fetch_done：报告期断点，支持增量续跑

用法：
  python scripts/build_financial_pit.py --start 2014 --end 2026
  python scripts/build_financial_pit.py --report-dates 2025-12-31,2026-09-30
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

BASE = "https://datacenter-web.eastmoney.com/api/data/v1/get"
REPORT = "RPT_LICO_FN_CPD"
UA = {"User-Agent": "Mozilla/5.0 (compatible; research-pit/1.0)"}
PAGE_SIZE = 500

# 东财字段 -> 本地列（保持原名便于溯源）
COLUMNS = [
    "SECURITY_CODE",
    "SECURITY_NAME_ABBR",
    "SECURITY_TYPE",
    "REPORTDATE",
    "NOTICE_DATE",
    "EITIME",
    "UPDATE_DATE",
    "DATATYPE",
    "QDATE",
    "BASIC_EPS",
    "DEDUCT_BASIC_EPS",
    "TOTAL_OPERATE_INCOME",
    "PARENT_NETPROFIT",
    "WEIGHTAVG_ROE",
    "YSTZ",
    "SJLTZ",
    "YSHZ",
    "SJLHZ",
    "BPS",
    "MGJYXJJE",
    "XSMLL",
    "ZXGXL",
    "ASSIGNDSCRPT",
    "ORG_CODE",
]
NUMERIC = {
    "BASIC_EPS",
    "DEDUCT_BASIC_EPS",
    "TOTAL_OPERATE_INCOME",
    "PARENT_NETPROFIT",
    "WEIGHTAVG_ROE",
    "YSTZ",
    "SJLTZ",
    "YSHZ",
    "SJLHZ",
    "BPS",
    "MGJYXJJE",
    "XSMLL",
    "ZXGXL",
}
DATE_COLS = {"REPORTDATE", "NOTICE_DATE", "UPDATE_DATE"}

DDL = """
CREATE TABLE IF NOT EXISTS financial_pit (
    code TEXT NOT NULL,
    name TEXT,
    security_type TEXT,
    report_date TEXT NOT NULL,       -- 报告期 YYYY-MM-DD
    notice_date TEXT,                -- 首次公告日 YYYY-MM-DD（PIT 生效日）
    eit_time TEXT,                   -- 东财更新时间（区分重述版本）
    update_date TEXT,
    datatype TEXT,
    qdate TEXT,
    basic_eps REAL,
    deduct_basic_eps REAL,
    total_operate_income REAL,
    parent_netprofit REAL,
    weightavg_roe REAL,
    ystz REAL,                       -- 营收同比 %
    sjltz REAL,                      -- 净利同比 %
    yshz REAL,
    sjlhz REAL,
    bps REAL,
    mgjyxjje REAL,                   -- 每股经营现金流
    xsmll REAL,                      -- 销售毛利率
    zxgxl REAL,                      -- 最新股息率
    assign_dscrpt TEXT,
    org_code TEXT,
    source TEXT NOT NULL DEFAULT 'eastmoney:RPT_LICO_FN_CPD',
    fetched_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (code, report_date, notice_date, eit_time)
);
CREATE INDEX IF NOT EXISTS idx_pit_notice ON financial_pit(notice_date, code);
CREATE INDEX IF NOT EXISTS idx_pit_code_report ON financial_pit(code, report_date, eit_time);
CREATE TABLE IF NOT EXISTS pit_fetch_done (
    report_date TEXT PRIMARY KEY,
    rows INTEGER NOT NULL,
    pages INTEGER NOT NULL,
    fetched_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

INSERT = """INSERT OR REPLACE INTO financial_pit (
    code,name,security_type,report_date,notice_date,eit_time,update_date,
    datatype,qdate,basic_eps,deduct_basic_eps,total_operate_income,
    parent_netprofit,weightavg_roe,ystz,sjltz,yshz,sjlhz,bps,mgjyxjje,
    xsmll,zxgxl,assign_dscrpt,org_code,source
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""


def norm_date(value: object) -> str:
    if not value:
        return ""
    return str(value)[:10]


def fetch_page(report_date: str, page: int, retries: int = 3) -> tuple[list[dict], int]:
    params = {
        "reportName": REPORT,
        "columns": ",".join(COLUMNS),
        "filter": f"(REPORTDATE='{report_date}')",
        "pageNumber": str(page),
        "pageSize": str(PAGE_SIZE),
        "sortTypes": "1",
        "sortColumns": "SECURITY_CODE",
        "source": "WEB",
        "client": "WEB",
    }
    url = BASE + "?" + urllib.parse.urlencode(params)
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if not data.get("success") or not data.get("result"):
                raise RuntimeError(f"api error: {data.get('message', data)}")
            return data["result"].get("data", []), int(data["result"].get("pages", 0))
        except Exception as exc:
            last = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"fetch {report_date} page {page} failed: {last}")


def report_dates(start: int, end: int) -> list[str]:
    out = []
    for year in range(start, end + 1):
        for md in ("03-31", "06-30", "09-30", "12-31"):
            out.append(f"{year}-{md}")
    return out


def init_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript(DDL)
    return con


def ingest(con: sqlite3.Connection, report_date: str, delay: float) -> tuple[int, int]:
    rows, pages = fetch_page(report_date, 1)
    if pages > 1:
        for page in range(2, pages + 1):
            time.sleep(delay)
            part, _ = fetch_page(report_date, page)
            rows.extend(part)
    recs = []
    for raw in rows:
        code = str(raw.get("SECURITY_CODE") or "").zfill(6)
        if len(code) != 6 or not code.isdigit():
            continue
        recs.append(
            (
                code,
                raw.get("SECURITY_NAME_ABBR"),
                raw.get("SECURITY_TYPE"),
                norm_date(raw.get("REPORTDATE")),
                norm_date(raw.get("NOTICE_DATE")),
                str(raw.get("EITIME") or ""),
                norm_date(raw.get("UPDATE_DATE")),
                raw.get("DATATYPE"),
                raw.get("QDATE"),
                *[
                    float(raw[k]) if raw.get(k) is not None else None
                    for k in (
                        "BASIC_EPS",
                        "DEDUCT_BASIC_EPS",
                        "TOTAL_OPERATE_INCOME",
                        "PARENT_NETPROFIT",
                        "WEIGHTAVG_ROE",
                        "YSTZ",
                        "SJLTZ",
                        "YSHZ",
                        "SJLHZ",
                        "BPS",
                        "MGJYXJJE",
                        "XSMLL",
                        "ZXGXL",
                    )
                ],
                raw.get("ASSIGNDSCRPT"),
                raw.get("ORG_CODE"),
                "eastmoney:RPT_LICO_FN_CPD",
            )
        )
    with con:
        con.executemany(INSERT, recs)
        con.execute(
            "INSERT OR REPLACE INTO pit_fetch_done(report_date,rows,pages) VALUES(?,?,?)",
            (report_date, len(recs), pages),
        )
    return len(recs), pages


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", type=Path, default=None, help="输出 SQLite 路径")
    ap.add_argument("--start", type=int, default=2014)
    ap.add_argument("--end", type=int, default=2026)
    ap.add_argument("--report-dates", default=None, help="逗号分隔，显式指定报告期")
    ap.add_argument("--delay", type=float, default=0.12, help="翻页间隔秒")
    ap.add_argument("--force", action="store_true", help="重拉已完成报告期")
    args = ap.parse_args()

    here = Path(__file__).resolve().parent
    db_path = args.db or here.parent / "data" / "stock_financial_pit.db"
    dates = (
        [x.strip() for x in args.report_dates.split(",") if x.strip()]
        if args.report_dates
        else report_dates(args.start, args.end)
    )
    # 未来报告期尚无数据（如当前 11 月时请求 12-31 年报），直接跳过
    today = date.today().isoformat()
    dates = [d for d in dates if d <= today]

    con = init_db(db_path)
    done = {r[0] for r in con.execute("select report_date from pit_fetch_done")}
    todo = [d for d in dates if args.force or d not in done]
    print(f"db={db_path}  total={len(dates)}  todo={len(todo)}", flush=True)
    t0 = time.time()
    for i, d in enumerate(todo, 1):
        try:
            n, pages = ingest(con, d, args.delay)
            print(f"  [{i}/{len(todo)}] {d}: {n:,} rows / {pages} pages ({time.time() - t0:.0f}s)", flush=True)
        except Exception as exc:
            print(f"  [{i}/{len(todo)}] {d}: FAILED {exc}", flush=True)
            return 1
    n, codes, dmin, dmax = con.execute(
        "select count(*),count(distinct code),min(report_date),max(report_date) from financial_pit"
    ).fetchone()
    print(f"DONE rows={n:,} codes={codes:,} report={dmin}..{dmax} ({time.time() - t0:.0f}s)", flush=True)
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
