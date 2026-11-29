"""
Stock Data Fetcher for Stock Analyzer.
股票数据获取模块 - 从 AkShare 获取 A 股 K 线数据

数据源: AkShare (开源免费，无需 API Key)
"""

import json
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

_VALID_ADJUST = ("", "qfq", "hfq")
_ADJUST_WARNED = False


def _resolve_adjust(adjust: str | None) -> str:
    """解析复权口径: 显式参数优先, 否则读 STOCK_FETCH_ADJUST, 缺省 ""(不复权)。

    统一口径的前提是所有源按同一个 adjust 取数; 北交所新浪源不支持复权(仅不复权)。
    历史上默认 "qfq" 但腾讯源没透传 adjust, 同一列 close 因此混过两种口径。

    另需注意 (2026-11-28 实测): 腾讯与东财的 "qfq" 都是**减法(等额)前复权**
    (qfq = 原始价 - 累计分红), 且锚点是"最新交易日", 同一条历史隔天再拉数值就变。
    因此它是派生视图而非事实, **不要写进库**; 库内一律存原始价(raw)。
    """
    a = str(adjust).strip().lower() if adjust is not None else os.environ.get("STOCK_FETCH_ADJUST", "").strip().lower()
    return a if a in _VALID_ADJUST else ""


# akshare 内部请求无超时, 远端挂起(TLS 无响应)时会永久阻塞, 让调用方
# (daily_update.py / update_task.py 等) 卡死在拉取阶段。
# 给 requests 全局默认超时, 挂起请求快速失败 -> 上层降级/重试。
# 显式传了 timeout 的调用不受影响(setdefault)。
_orig_session_request = requests.Session.request


def _request_with_timeout(self, method, url, **kwargs):
    kwargs.setdefault("timeout", 15)
    return _orig_session_request(self, method, url, **kwargs)


requests.Session.request = _request_with_timeout

from config import get_stock_klines_db_path

logger = logging.getLogger(__name__)


@dataclass
class FetchResult:
    """获取结果"""

    success: bool
    stocks_fetched: int = 0
    total_records: int = 0
    errors: list[str] = None
    message: str = ""

    def __post_init__(self):
        if self.errors is None:
            self.errors = []

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": self.success,
            "stocks_fetched": self.stocks_fetched,
            "total_records": self.total_records,
            "errors": self.errors,
            "message": self.message,
        }


class StockDataFetcher:
    """股票数据获取器"""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self._akshare = None
        self._conn = None
        self._em_failures = 0  # 东财源连续失败计数(熔断用)

    @property
    def akshare(self):
        """延迟加载 AkShare"""
        if self._akshare is None:
            try:
                import akshare as ak

                self._akshare = ak
            except ImportError:
                raise ImportError("请安装 akshare: pip install akshare") from None
        return self._akshare

    def connect(self):
        """连接数据库"""
        self._conn = sqlite3.connect(str(self.db_path))

    def close(self):
        """关闭连接"""
        if self._conn:
            self._conn.close()
            self._conn = None

    def create_tables(self):
        """创建数据表"""
        if not self._conn:
            self.connect()

        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS stock_klines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL,
                date TEXT NOT NULL,
                open REAL,
                close REAL,
                high REAL,
                low REAL,
                volume REAL,
                amount REAL,
                amplitude REAL,
                change_percent REAL,
                change_amount REAL,
                turnover_rate REAL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(code, date)
            )
        """)

        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_klines_code ON stock_klines(code)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_klines_date ON stock_klines(date)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_klines_code_date ON stock_klines(code, date)")

        self._conn.commit()

    def get_stock_list(self) -> list[dict]:
        """获取 A 股股票列表 (东财源优先, 失败自动回退新浪源)"""
        try:
            stocks = self._get_stock_list_em()
            if stocks:
                return stocks
            raise ValueError("东财源返回空列表")
        except Exception as e:
            logger.warning(f"东财源获取股票列表失败({str(e)[:80]}), 回退新浪源...")
        return self._get_stock_list_sina()

    def _get_stock_list_em(self) -> list[dict]:
        """东财源股票列表 (akshare stock_zh_a_spot_em, 纯6位代码)"""
        df = self.akshare.stock_zh_a_spot_em()
        if df is None or df.empty:
            return []
        stocks = []
        for _, row in df.iterrows():
            code = str(row.get("代码", "")).strip()
            name = str(row.get("名称", "")).strip()
            if code and name and not code.startswith(("688", "300", "301")):
                stocks.append({"code": code, "name": name})
        return stocks

    def _get_stock_list_sina(self) -> list[dict]:
        """新浪源股票列表 (stock_zh_a_spot, 代码带 sh/sz/bj 前缀需规范化)"""
        df = self.akshare.stock_zh_a_spot()
        if df is None or df.empty:
            return []
        stocks = []
        for _, row in df.iterrows():
            code = self._normalize_code(str(row.get("代码", "")))
            name = str(row.get("名称", "")).strip()
            if code and name and not code.startswith(("688", "300", "301")):
                stocks.append({"code": code, "name": name})
        return stocks

    @staticmethod
    def _normalize_code(c: str) -> str:
        """去掉 sh/sz/bj 等市场前缀, 只留纯6位代码。"""
        c = c.lower().strip()
        for p in ("sh", "sz", "bj", "sse.", "szse.", "bse."):
            if c.startswith(p):
                return c[len(p) :]
        return c

    def fetch_stock_klines(
        self,
        code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        adjust: str | None = None,
    ) -> list[dict]:
        """
        获取单只股票的 K 线数据

        Args:
            code: 股票代码 (如 "000001")
            start_date: 开始日期 (如 "20240101")
            end_date: 结束日期 (如 "20241231")
            adjust: 复权类型 ("qfq" 前复权, "hfq" 后复权, "" 不复权);
                    None 时取环境变量 STOCK_FETCH_ADJUST, 默认 ""(不复权)。
                    历史教训: 原先默认 "qfq", 但腾讯源调用时根本没把 adjust 传下去,
                    导致同一列 close 混了"腾讯不复权 + 东财前复权"两种口径。
        """
        adj = _resolve_adjust(adjust)

        # 北交所代码走新浪源 (东财/腾讯均无北交所 K 线; 新浪源只提供不复权价)
        if code.startswith(("43", "83", "87", "92")):
            if adj:
                logger.debug(f"北交所 {code} 走新浪源, 仅支持不复权, 忽略 adjust={adj}")
            return self._fetch_bj_sina(code, start_date, end_date)

        if self._resolve_source() == "tencent":
            # 默认腾讯源: 东财被 TLS 指纹拦截频繁, 腾讯更快; 腾讯失败再试东财(字段全)
            records = self._fetch_from_tencent(code, start_date, end_date, adj)
            if records:
                return records
            try:
                return self._fetch_from_eastmoney(code, start_date, end_date, adj)
            except Exception as e:
                logger.error(f"腾讯+东财源获取 {code} 均失败: {type(e).__name__}: {e}")
                return []

        # eastmoney/auto: 东财优先, 失败降级腾讯 (连续失败熔断)
        if self._em_failures >= 10:
            return self._fetch_from_tencent(code, start_date, end_date, adj)
        try:
            return self._fetch_from_eastmoney(code, start_date, end_date, adj)
        except (requests.RequestException, ValueError) as e:
            # 东财源失败(如 TLS 指纹拦截)，降级到腾讯源重试
            self._em_failures += 1
            if self._em_failures == 10:
                logger.warning("东财源连续失败 10 次，本次运行剩余请求直接走腾讯源")
            else:
                logger.warning(f"东财源获取 {code} 失败({type(e).__name__})，尝试腾讯源...")
            return self._fetch_from_tencent(code, start_date, end_date, adj)
        except Exception as e:
            logger.error(f"获取 {code} K线数据失败: {e}")
            return []

    @staticmethod
    def _resolve_source() -> str:
        """数据源选择: 环境变量 STOCK_FETCH_SOURCE (tencent/eastmoney/auto, 默认 tencent)。

        tencent  : 腾讯源优先, 失败降级东财 (东财被 TLS 拦截频繁, 腾讯更快; 默认)
        eastmoney: 东财优先, 失败降级腾讯, 连续失败 10 次熔断 (字段最全, 含成交额/换手率)
        auto     : 同 eastmoney (自适应)
        """
        v = os.environ.get("STOCK_FETCH_SOURCE", "tencent").strip().lower()
        return v if v in ("tencent", "eastmoney", "auto") else "tencent"

    def _fetch_from_eastmoney(self, code: str, start_date: str | None, end_date: str | None, adjust: str) -> list[dict]:
        """东财源 K 线 (stock_zh_a_hist): 字段最全, 含成交额/振幅/涨跌幅/换手率。

        单位: 东财 `成交量` 是手、`成交额` 是元; 落库前成交量统一 ×100 转股。
        """
        df = self.akshare.stock_zh_a_hist(
            symbol=code,
            period="daily",
            start_date=start_date or "20200101",
            end_date=end_date or datetime.now().strftime("%Y%m%d"),
            adjust=adjust,
        )

        if df is None or df.empty:
            return []

        self._em_failures = 0

        records = []
        for _, row in df.iterrows():
            records.append(
                {
                    "code": code,
                    "date": row.get("日期", "").strftime("%Y-%m-%d")
                    if hasattr(row.get("日期"), "strftime")
                    else str(row.get("日期", "")),
                    "open": float(row.get("开盘", 0)),
                    "close": float(row.get("收盘", 0)),
                    "high": float(row.get("最高", 0)),
                    "low": float(row.get("最低", 0)),
                    # 东财 `成交量` 单位是手, 库内统一为股 (腾讯/新浪源已是股)。
                    # 历史 bug: 这里直接写了手, 导致凡走东财回退的票, 量能比别处小 100 倍
                    # (2026-11-27 体检发现的"量能×51.8"根因之一)。
                    "volume": float(row.get("成交量", 0)) * 100,
                    "amount": float(row.get("成交额", 0)),
                    "amplitude": float(row.get("振幅", 0)),
                    "change_percent": float(row.get("涨跌幅", 0)),
                    "change_amount": float(row.get("涨跌额", 0)),
                    "turnover_rate": float(row.get("换手率", 0)),
                }
            )
        return records

    def _fetch_bj_sina(self, code: str, start_date: str | None, end_date: str | None) -> list[dict]:
        """北交所新浪源 (腾讯 K 线接口无北交所数据, 东财被 TLS 拦截)

        接口: CN_MarketDataService.getKLineData, volume 单位为股, 单次上限 1023 条。
        成交额/换手率缺失填 0, 由 ETL/换手率补算模块处理。
        """
        try:
            resp = requests.get(
                "https://quotes.sina.cn/cn/api/jsonp_v2.php/var/CN_MarketDataService.getKLineData",
                params={"symbol": f"bj{code}", "scale": 240, "ma": "no", "datalen": 1023},
                headers={
                    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
                },
                timeout=15,
            )
            m = re.search(r"\((\[.*\])\)", resp.text, re.S)
            if not m:
                return []
            records = []
            for row in json.loads(m.group(1)):
                date_str = str(row["day"]).replace("/", "-")
                if start_date and date_str.replace("-", "") < start_date:
                    continue
                if end_date and date_str.replace("-", "") > end_date:
                    continue
                records.append(
                    {
                        "code": code,
                        "date": date_str,
                        "open": float(row["open"]),
                        "close": float(row["close"]),
                        "high": float(row["high"]),
                        "low": float(row["low"]),
                        "volume": float(row["volume"]),
                        "amount": 0.0,
                    }
                )
            logger.info(f"✅ 新浪北交所源获取 {code} 成功: {len(records)} 条")
            return records
        except Exception as e:
            logger.error(f"新浪北交所源获取 {code} 失败: {e}")
            return []

    def _fetch_from_tencent(
        self, code: str, start_date: str | None, end_date: str | None, adjust: str = ""
    ) -> list[dict]:
        """从腾讯源获取 K 线数据 (stock_zh_a_hist_tx 降级方案)

        腾讯源返回列: date/open/close/high/low/amount，其中 amount 为成交量，
        无成交额/振幅/换手率，缺失字段以 0 填充。源端支持 qfq/hfq, 必须把 adjust
        透传下去, 否则同一列 close 会混口径(2026-11-17 复盘结论)。

        单位注意 (经成交额交叉验证): 科创板(688/689)返回的是股，其余板块返回的是手(×100 转股)。
        """
        try:
            prefix = "sh" if code.startswith(("6", "9")) else "sz"
            df = self.akshare.stock_zh_a_hist_tx(
                symbol=f"{prefix}{code}",
                start_date=start_date or "20200101",
                end_date=end_date or datetime.now().strftime("%Y%m%d"),
                adjust=adjust,
            )
            if df is None or df.empty:
                return []

            is_star = code.startswith(("688", "689"))  # 科创板: 源已是股
            records = []
            for _, row in df.iterrows():
                d = row.get("date", "")
                date_str = d.strftime("%Y-%m-%d") if hasattr(d, "strftime") else str(d)
                vol = float(row.get("amount", 0))
                records.append(
                    {
                        "code": code,
                        "date": date_str,
                        "open": float(row.get("open", 0)),
                        "close": float(row.get("close", 0)),
                        "high": float(row.get("high", 0)),
                        "low": float(row.get("low", 0)),
                        "volume": vol if is_star else vol * 100,  # 手 -> 股 (科创板已是股)
                        "amount": 0.0,
                    }
                )
            logger.info(f"✅ 腾讯源获取 {code} 成功: {len(records)} 条")
            return records
        except Exception as e:
            logger.error(f"腾讯源获取 {code} K线数据失败: {e}")
            return []

    def save_klines(self, records: list[dict]):
        """保存 K 线数据

        源头合法性护栏: 丢弃任一 OHLC 价格 <= 0 的行 (历史脏数据形态:
        O=H=L=C 全为同值负数/零数, 量正常 = 源端缺失哨兵/缩放 bug)。
        A 股真实成交价恒 > 0, 故 close<=0 的行必为坏数据。

        口径护栏: 库内只允许原始价。若 STOCK_FETCH_ADJUST 非空(复权价),
        这里只告警不阻断 —— 复权价落库必然与原始价混口径(锚点随日期漂移)。
        """
        global _ADJUST_WARNED
        if not _ADJUST_WARNED:
            adj = _resolve_adjust(None)
            if adj:
                _ADJUST_WARNED = True
                logger.warning(
                    f"STOCK_FETCH_ADJUST={adj}: 复权价正在写入库, 与原始价混口径(前复权锚点随日期前移); "
                    "库内应只存原始价, 复权请当派生视图"
                )
        if not self._conn:
            self.connect()

        # 统一走 data/quality 的硬性校验: OHLC 非正/NaN、high-low 未包住 open-close 一律丢弃。
        # (跨截面的异常 —— 例如成交额缺失率暴涨、成交量单位从"手"变"股" —— 单只票看不出来,
        #  由 `python -m src.main data-health` 在日级体检里拦。)
        from data.quality import filter_valid_bars

        valid, dropped = filter_valid_bars(records)
        if dropped:
            detail = ", ".join(f"{k}: {v}" for k, v in dropped.items())
            logger.warning(f"K线 {sum(dropped.values())} 条未通过合法性校验, 已丢弃 ({detail})")

        if not valid:
            if records:
                logger.warning(f"K线全部行未通过合法性校验, 丢弃 {len(records)} 条")
            return

        for record in valid:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO stock_klines
                (code, date, open, close, high, low, volume, amount,
                 amplitude, change_percent, change_amount, turnover_rate)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["code"],
                    record["date"],
                    record["open"],
                    record["close"],
                    record["high"],
                    record["low"],
                    record["volume"],
                    record["amount"],
                    record.get("amplitude", 0),
                    record.get("change_percent", 0),
                    record.get("change_amount", 0),
                    record.get("turnover_rate", 0),
                ),
            )

        self._backfill_change_fields(valid)
        self._conn.commit()

    def _backfill_change_fields(self, records: list[dict]) -> None:
        """用库内前收盘补算 change_percent / change_amount。

        各数据源给的涨跌幅口径不一(部分源直接给 0), 与 ETL/接口侧按 close 现算的
        口径形成两套。这里在写入时统一按"本次写入序列 + 库内上一根 bar"重算,
        保证 stock_klines.change_percent 与 close 一致; 源端有值的行也覆盖,
        避免同一列在不同日期来自不同口径。
        """
        if not self._conn or not records:
            return
        by_code: dict[str, list[dict]] = {}
        for r in records:
            by_code.setdefault(str(r["code"]), []).append(r)
        updates = []
        for code, rows in by_code.items():
            rows.sort(key=lambda r: r["date"])
            prior = self._conn.execute(
                "SELECT close FROM stock_klines WHERE code = ? AND date < ? ORDER BY date DESC LIMIT 1",
                (code, rows[0]["date"]),
            ).fetchone()
            prev_close = float(prior[0]) if prior and prior[0] else None
            for r in rows:
                close = float(r["close"])
                if prev_close:
                    pct = (close / prev_close - 1.0) * 100.0
                    updates.append((round(pct, 4), round(close - prev_close, 2), code, r["date"]))
                prev_close = close
        if updates:
            self._conn.executemany(
                "UPDATE stock_klines SET change_percent = ?, change_amount = ? WHERE code = ? AND date = ?",
                updates,
            )

    def fetch_all_stocks(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int | None = None,
        delay: float = 0.5,
        progress_callback: Any = None,
    ) -> FetchResult:
        """
        获取所有股票的 K 线数据

        Args:
            start_date: 开始日期
            end_date: 结束日期
            limit: 限制获取数量 (用于测试)
            delay: 请求间隔 (秒)，避免请求过快
            progress_callback: 进度回调函数
        """
        self.create_tables()

        stocks = self.get_stock_list()
        if not stocks:
            return FetchResult(success=False, message="获取股票列表失败")

        if limit:
            stocks = stocks[:limit]

        result = FetchResult(success=True, stocks_fetched=0, total_records=0, errors=[])

        total = len(stocks)
        for i, stock in enumerate(stocks):
            try:
                records = self.fetch_stock_klines(
                    code=stock["code"],
                    start_date=start_date,
                    end_date=end_date,
                )

                if records:
                    self.save_klines(records)
                    result.stocks_fetched += 1
                    result.total_records += len(records)

                if progress_callback:
                    progress_callback(i + 1, total, stock["code"], len(records))

                time.sleep(delay)

            except KeyError as e:
                result.errors.append(f"{stock['code']}: {e!s}")

            except Exception as e:
                result.errors.append(f"{stock['code']}: {e!s}")

        result.message = f"成功获取 {result.stocks_fetched} 只股票，共 {result.total_records:,} 条记录"
        return result

    def fetch_stocks(
        self,
        codes: list[str],
        start_date: str | None = None,
        end_date: str | None = None,
        delay: float = 0.5,
    ) -> FetchResult:
        """
        获取指定股票的 K 线数据

        Args:
            codes: 股票代码列表
            start_date: 开始日期
            end_date: 结束日期
            delay: 请求间隔 (秒)
        """
        self.create_tables()

        result = FetchResult(success=True, stocks_fetched=0, total_records=0, errors=[])

        for code in codes:
            try:
                records = self.fetch_stock_klines(
                    code=code,
                    start_date=start_date,
                    end_date=end_date,
                )

                if records:
                    self.save_klines(records)
                    result.stocks_fetched += 1
                    result.total_records += len(records)
                    logger.info(f"  ✓ {code}: {len(records)} 条记录")

                time.sleep(delay)

            except Exception as e:
                result.errors.append(f"{code}: {e!s}")
                logger.info(f"  ✗ {code}: {e}")

        result.message = f"成功获取 {result.stocks_fetched} 只股票，共 {result.total_records:,} 条记录"
        return result

    def get_stats(self) -> dict:
        """获取数据库统计信息"""
        if not self._conn:
            self.connect()

        cursor = self._conn.execute("SELECT COUNT(DISTINCT code) FROM stock_klines")
        stock_count = cursor.fetchone()[0]

        cursor = self._conn.execute("SELECT COUNT(*) FROM stock_klines")
        total_records = cursor.fetchone()[0]

        cursor = self._conn.execute("SELECT MIN(date), MAX(date) FROM stock_klines")
        date_range = cursor.fetchone()

        return {
            "stock_count": stock_count,
            "total_records": total_records,
            "min_date": date_range[0],
            "max_date": date_range[1],
        }


def run_fetch(
    db_path: Path | str | None = None,
    codes: list[str] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int | None = None,
) -> FetchResult:
    """
    运行数据获取

    Args:
        db_path: 数据库路径
        codes: 指定股票代码列表
        start_date: 开始日期
        end_date: 结束日期
        limit: 限制获取数量
    """
    logger.info("\n" + "=" * 60)
    logger.info("📥 获取股票数据")
    logger.info("=" * 60)

    if db_path is None:
        db_path = get_stock_klines_db_path()

    fetcher = StockDataFetcher(db_path)

    if codes:
        logger.info(f"\n📊 获取指定股票: {', '.join(codes)}")
        result = fetcher.fetch_stocks(
            codes=codes,
            start_date=start_date,
            end_date=end_date,
        )
    else:
        logger.info("\n📊 获取全市场股票数据...")
        if limit:
            logger.info(f"   限制数量: {limit} 只")

        def progress(current, total, code, records):
            pct = current / total * 100
            logger.info(f"\r   进度: {current}/{total} ({pct:.1f}%) - {code}: {records} 条", end="")

        result = fetcher.fetch_all_stocks(
            start_date=start_date,
            end_date=end_date,
            limit=limit,
            progress_callback=progress,
        )
        logger.info("")

    logger.error(f"\n{'✅' if result.success else '❌'} {result.message}")

    if result.errors:
        logger.error(f"\n⚠️ 有 {len(result.errors)} 个错误:")
        for err in result.errors[:5]:
            logger.info(f"   - {err}")

    stats = fetcher.get_stats()
    logger.info("\n📊 数据库统计:")
    logger.info(f"   股票数量: {stats['stock_count']:,}")
    logger.info(f"   总记录数: {stats['total_records']:,}")
    logger.info(f"   日期范围: {stats['min_date']} ~ {stats['max_date']}")

    fetcher.close()

    return result
