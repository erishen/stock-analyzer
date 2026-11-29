#!/usr/bin/env python3
"""构建 A 股事件 PIT 库：每个事件只在其「可获知日」之后可见。

四类事件（source 字段区分）：
  forecast  业绩预告   RPT_PUBLIC_OP_NEWPREDICT  生效日 NOTICE_DATE
  dividend  分红预案   RPT_SHAREBONUS_DET        生效日 PLAN_NOTICE_DATE（预案首次披露）
  buyback   股票回购   RPTA_WEB_GETHGLIST_NEW    生效日 LBRQ（最新公告日期，保守：不用更早的起始日）
  index     指数进出   RPT_INDEX_CONSTITUENT     生效日 TRADE_DATE（半年采样差分，保守下界）

严格 PIT 约定：
  - forecast/dividend：按报告期拉取，取首次公告日；同一 (code, source, event_date) 保留最新抓取版本。
  - buyback：东财只给最新公告进度（LBRQ），无法还原首次公告日 ⇒ 只用最新公告日生效，
    宁可漏掉早期事件也不引入前视偏差； Plans with missing LBRQ 直接跳过。
  - index：接口只保留成分快照，按半年度采样点对比成分集合得到进入/退出，
    真实调整生效日早于或等于采样日 ⇒ 采样日是保守下界（signal 偏晚，无前视）。

输出：data/stock_event_pit.db
  event_pit：一行一个 (code, event_date, source, subtype)
  event_fetch_done：断点（forecast/dividend 按报告期，buyback/index 用标记）

用法：
  python scripts/build_event_pit.py --start 2014 --end 2026
  python scripts/build_event_pit.py --sources forecast,dividend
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
UA = {"User-Agent": "Mozilla/5.0 (compatible; research-event-pit/1.0)"}
PAGE_SIZE = 500
INDEX_CODES = ["000300", "000905", "000852"]  # 沪深300 / 中证500 / 中证1000

DDL = """
CREATE TABLE IF NOT EXISTS event_pit (
    code TEXT NOT NULL,
    event_date TEXT NOT NULL,          -- PIT 生效日 YYYY-MM-DD
    source TEXT NOT NULL,              -- forecast/dividend/buyback/index
    subtype TEXT,                      -- 预告类型/指数代码/回购进度...
    report_date TEXT,
    value1 REAL,                       -- 预告幅度%/分红率/回购金额/进出(±1)
    value2 REAL,                       -- 预告上限/送转比例/回购占总股本比
    detail TEXT,
    fetched_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (code, event_date, source, subtype)
);
CREATE INDEX IF NOT EXISTS idx_event_date ON event_pit(event_date, source);
CREATE INDEX IF NOT EXISTS idx_event_code ON event_pit(code, event_date);
CREATE TABLE IF NOT EXISTS event_fetch_done (
    job_key TEXT PRIMARY KEY,
    rows INTEGER NOT NULL,
    fetched_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

INSERT = """INSERT OR REPLACE INTO event_pit
    (code,event_date,source,subtype,report_date,value1,value2,detail)
    VALUES (?,?,?,?,?,?,?,?)"""


def norm_date(value: object) -> str:
    if not value:
        return ""
    return str(value)[:10]


def num(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        v = float(value)
        return None if v != v else v
    except (TypeError, ValueError):
        return None


def fetch(
    report: str, filt: str | None, page: int, retries: int = 3, sort_col: str | None = None, sort_type: str = "1"
) -> dict:
    params = {
        "reportName": report,
        "columns": "ALL",
        "pageNumber": str(page),
        "pageSize": str(PAGE_SIZE),
        "source": "WEB",
        "client": "WEB",
    }
    if filt:
        params["filter"] = filt
    if sort_col:
        params["sortColumns"] = sort_col
        params["sortTypes"] = sort_type
    url = BASE + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=UA)
    last = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last = exc
            time.sleep(0.6 * (attempt + 1))
    raise RuntimeError(f"fetch failed {report} {filt} page={page}: {last}")


def all_pages(report: str, filt: str | None = None, sort_col: str | None = None) -> list[dict]:
    first = fetch(report, filt, 1, sort_col=sort_col)
    result = first.get("result") or {}
    if not first.get("success") or not result:
        return []
    pages = int(result.get("pages") or 0)
    rows = list(result.get("data") or [])
    for page in range(2, pages + 1):
        result = fetch(report, filt, page, sort_col=sort_col).get("result") or {}
        rows.extend(result.get("data") or [])
    return rows


def report_dates(start_year: int, end_year: int) -> list[str]:
    out = []
    for year in range(start_year, end_year + 1):
        for md in ("03-31", "06-30", "09-30", "12-31"):
            day = f"{year}-{md}"
            if date.today().isoformat() >= day:  # 未来报告期无数据，跳过
                out.append(day)
    return out


def is_a_share(code: str, sec_type: str | None = None) -> bool:
    if sec_type and sec_type != "A股":
        return False
    return len(code) == 6 and code[:2] in {"00", "30", "60", "68"}


def build_forecast(con: sqlite3.Connection, years: tuple[int, int]) -> int:
    total = 0
    for rd in report_dates(*years):
        key = f"forecast:{rd}"
        if con.execute("SELECT 1 FROM event_fetch_done WHERE job_key=?", (key,)).fetchone():
            continue
        rows = all_pages("RPT_PUBLIC_OP_NEWPREDICT", f"(REPORT_DATE='{rd}')")
        batch = []
        for r in rows:
            code = str(r.get("SECURITY_CODE") or "")
            notice = norm_date(r.get("NOTICE_DATE"))
            if not is_a_share(code, r.get("SECURITY_TYPE")) or not notice:
                continue
            lower = num(r.get("PREDICT_RATIO_LOWER"))
            upper = num(r.get("PREDICT_RATIO_UPPER"))
            if lower is not None and upper is not None:
                lower, upper = min(lower, upper), max(lower, upper)
            batch.append(
                (
                    code,
                    notice,
                    "forecast",
                    str(r.get("PREDICT_TYPE") or ""),
                    rd,
                    lower,
                    upper,
                    str(r.get("PREDICT_CONTENT") or "")[:200],
                )
            )
        con.executemany(INSERT, batch)
        con.execute("INSERT OR REPLACE INTO event_fetch_done(job_key,rows) VALUES (?,?)", (key, len(batch)))
        con.commit()
        total += len(batch)
        print(f"  forecast {rd}: {len(batch)} events", flush=True)
    return total


def build_dividend(con: sqlite3.Connection, years: tuple[int, int]) -> int:
    total = 0
    for rd in report_dates(*years):
        key = f"dividend:{rd}"
        if con.execute("SELECT 1 FROM event_fetch_done WHERE job_key=?", (key,)).fetchone():
            continue
        rows = all_pages("RPT_SHAREBONUS_DET", f"(REPORT_DATE='{rd}')")
        batch = []
        for r in rows:
            code = str(r.get("SECURITY_CODE") or "")
            notice = norm_date(r.get("PLAN_NOTICE_DATE"))  # 预案首次披露
            if not is_a_share(code) or not notice:
                continue
            # DIVIDENT_RATIO 每10股派息(元), IT_RATIO 转增, BONUS_RATIO 送股
            batch.append(
                (
                    code,
                    notice,
                    "dividend",
                    "plan",
                    rd,
                    num(r.get("DIVIDENT_RATIO")),
                    num(r.get("IT_RATIO")),
                    f"bonus={r.get('BONUS_RATIO')} progress={r.get('ASSIGN_PROGRESS')}",
                )
            )
        con.executemany(INSERT, batch)
        con.execute("INSERT OR REPLACE INTO event_fetch_done(job_key,rows) VALUES (?,?)", (key, len(batch)))
        con.commit()
        total += len(batch)
        print(f"  dividend {rd}: {len(batch)} events", flush=True)
    return total


def build_buyback(con: sqlite3.Connection) -> int:
    if con.execute("SELECT 1 FROM event_fetch_done WHERE job_key='buyback:all'").fetchone():
        return 0
    rows = all_pages("RPTA_WEB_GETHGLIST_NEW", sort_col="UPD")
    batch = []
    for r in rows:
        code = str(r.get("DIM_SCODE") or "")
        notice = norm_date(r.get("LBRQ"))  # 最新公告日期（保守：不还原首次公告）
        if not is_a_share(code) or not notice:
            continue
        batch.append(
            (
                code,
                notice,
                "buyback",
                str(r.get("REPURPROGRESS") or ""),
                norm_date(r.get("DIM_TRADEDATE")),
                num(r.get("JEXX")),
                num(r.get("ZSZXX")),
                f"lower={r.get('JEXX')} pct={r.get('ZSZXX')}",
            )
        )
    con.executemany(INSERT, batch)
    con.execute("INSERT OR REPLACE INTO event_fetch_done(job_key,rows) VALUES ('buyback:all',?)", (len(batch),))
    con.commit()
    print(f"  buyback: {len(batch)} events", flush=True)
    return len(batch)


def build_index(con: sqlite3.Connection, years: tuple[int, int]) -> int:
    """接口按指数返回「当前成分各自的纳入日」流水，无退出记录。

    只用纳入事件（value1=+1），event_date=TRADE_DATE；被剔除成分不在表里
    ⇒ 幸存者偏差，仅作方向性初筛，不可当完整事件研究。
    """
    total = 0
    for idx in INDEX_CODES:
        key = f"index:{idx}"
        if con.execute("SELECT 1 FROM event_fetch_done WHERE job_key=?", (key,)).fetchone():
            continue
        rows = all_pages("RPT_INDEX_CONSTITUENT", f'(INDEX_CODE="{idx}")', sort_col="TRADE_DATE")
        batch = []
        for r in rows:
            code = str(r.get("SECURITY_CODE") or "")
            day = norm_date(r.get("TRADE_DATE"))
            if not is_a_share(code) or not day or day[:4] < str(years[0]):
                continue
            batch.append((code, day, "index", idx, day, 1.0, None, "enter-only"))
        con.executemany(INSERT, batch)
        con.execute("INSERT OR REPLACE INTO event_fetch_done(job_key,rows) VALUES (?,?)", (key, len(batch)))
        con.commit()
        total += len(batch)
        print(f"  index {idx}: {len(batch)} entries", flush=True)
    return total


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=int, default=2014)
    ap.add_argument("--end", type=int, default=2026)
    ap.add_argument("--sources", default="forecast,dividend,buyback,index")
    ap.add_argument("--db", default="data/stock_event_pit.db")
    args = ap.parse_args()

    db = Path(args.db).expanduser().resolve()
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.executescript(DDL)
    sources = {x.strip() for x in args.sources.split(",") if x.strip()}
    t0 = time.time()
    total = 0
    if "forecast" in sources:
        total += build_forecast(con, (args.start, args.end))
    if "dividend" in sources:
        total += build_dividend(con, (args.start, args.end))
    if "buyback" in sources:
        total += build_buyback(con)
    if "index" in sources:
        total += build_index(con, (args.start, args.end))
    con.close()
    print(f"done: {total} events in {time.time() - t0:.0f}s -> {db}", flush=True)


if __name__ == "__main__":
    main()
