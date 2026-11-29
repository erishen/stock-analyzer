"""行情数据质量: 单条校验与日级体检。"""

from __future__ import annotations

import sqlite3

import pytest

from data.quality import (
    VERDICT_FAIL,
    VERDICT_OK,
    VERDICT_WARN,
    check_bar,
    daily_health,
    filter_valid_bars,
    price_limit_pct,
)


def _bar(**overrides) -> dict:
    """一条正常 K 线; 用例通过关键字覆盖任一字段来构造坏数据。"""
    bar = {
        "code": "000001",
        "date": "2026-11-27",
        "open": 10.0,
        "close": 10.2,
        "high": 10.3,
        "low": 9.9,
        "volume": 1000.0,
        "amount": 1.0e7,
    }
    bar.update(overrides)
    return bar


def test_check_bar_accepts_normal_row():
    assert check_bar(_bar()) is None


@pytest.mark.parametrize(
    ("patch", "reason"),
    [
        ({"close": 0.0}, "OHLC 非正或 NaN"),
        ({"open": float("nan")}, "OHLC 非正或 NaN"),
        ({"high": 9.8}, "high/low 未包住 open/close"),
        ({"low": 10.5}, "high/low 未包住 open/close"),
        ({"volume": -5}, "volume 为负"),
    ],
)
def test_check_bar_rejects_broken_rows(patch, reason):
    row = _bar(**patch)
    assert check_bar(row) == reason


def test_check_bar_handles_missing_fields():
    assert check_bar({"code": "000001"}) == "OHLC 字段缺失"


def test_filter_valid_bars_collects_reason_counts():
    rows = [_bar(), _bar(high=9.0), _bar(close=-1.0)]
    kept, dropped = filter_valid_bars(rows)
    assert len(kept) == 1
    assert dropped == {"high/low 未包住 open/close": 1, "OHLC 非正或 NaN": 1}


def test_price_limit_by_board():
    assert price_limit_pct("600519") == 10.0
    assert price_limit_pct("sh600519") == 10.0
    assert price_limit_pct("300750") == 20.0
    assert price_limit_pct("sh688111") == 20.0
    assert price_limit_pct("920592") == 30.0


def _make_klines(path, day_rows, prev_rows) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE stock_klines (code TEXT, date TEXT, open REAL, close REAL, high REAL, low REAL, volume REAL, amount REAL)"
    )
    for date, rows in (("2026-11-26", prev_rows), ("2026-11-27", day_rows)):
        for code, close, vol, amt in rows:
            conn.execute(
                "INSERT INTO stock_klines VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (code, date, close, close, close * 1.01, close * 0.99, vol, amt),
            )
    conn.commit()
    conn.close()


def test_daily_health_ok_on_normal_day(tmp_path):
    db = tmp_path / "klines.db"
    prev = [(f"6000{i:02d}", 10.0 + i, 1000.0, 1e7) for i in range(20)]
    cur = [(f"6000{i:02d}", 10.0 + i * 1.01, 1000.0, 1e7) for i in range(20)]
    _make_klines(db, cur, prev)
    h = daily_health(db)
    assert h.verdict == VERDICT_OK
    assert h.flags == []
    assert h.rows == 20


def test_daily_health_fails_on_unit_shift_day(tmp_path):
    """成交额全空 + 量能放大 50 倍, 是 2026-11-27 的真实形态。"""
    db = tmp_path / "klines.db"
    prev = [(f"6000{i:02d}", 10.0 + i, 1000.0, 1e7) for i in range(20)]
    cur = [(f"6000{i:02d}", (10.0 + i) * 1.07, 50000.0, 0.0) for i in range(20)]
    _make_klines(db, cur, prev)
    h = daily_health(db)
    assert h.verdict == VERDICT_FAIL
    assert any("成交额缺失" in f for f in h.flags)
    assert any("成交量中位数" in f for f in h.flags)


def test_daily_health_warn_on_single_flag(tmp_path):
    db = tmp_path / "klines.db"
    prev = [(f"6000{i:02d}", 10.0 + i, 1000.0, 1e7) for i in range(20)]
    cur = [(f"6000{i:02d}", (10.0 + i) * 1.03, 1000.0, 1e7) for i in range(20)]
    _make_klines(db, cur, prev)
    h = daily_health(db)
    assert h.verdict == VERDICT_WARN
    assert len(h.flags) == 1


def test_daily_health_missing_db_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        daily_health(tmp_path / "none.db")


def test_daily_health_empty_db_raises(tmp_path):
    db = tmp_path / "empty.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE stock_klines (code TEXT, date TEXT)")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError):
        daily_health(db)


def _make_multi_day_klines(path, days: int, daily_pct: float) -> None:
    """N 个交易日, 每天全市场统一涨跌幅 daily_pct (%)。"""
    import sqlite3

    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE stock_klines (code TEXT, date TEXT, open REAL, close REAL, high REAL, low REAL, volume REAL, amount REAL)"
    )
    close = 10.0
    for d in range(days):
        date = f"2026-11-{d + 1:02d}"
        close = close * (1 + daily_pct / 100)
        for i in range(20):
            c = close + i * 0.1
            conn.execute(
                "INSERT INTO stock_klines VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (f"6000{i:02d}", date, c, c, c * 1.01, c * 0.99, 1000.0, 1e7),
            )
    conn.commit()
    conn.close()


def test_daily_health_dispersion_is_relative_to_baseline(tmp_path):
    """成交额量能都正常, 只有离散度: 与自身基线同量级时不应报警。

    这份库每天中位涨跌 ~7%, 绝对阈值(2.5%)会天天误报, 相对基线(2x/3x)才合理。
    """
    db = tmp_path / "klines.db"
    _make_multi_day_klines(db, days=8, daily_pct=7.0)
    h = daily_health(db)
    assert h.baseline_dispersion is not None
    assert h.baseline_dispersion > 5.0
    assert h.median_abs_change_pct is not None
    assert not any("中位绝对涨跌" in f for f in h.flags)
    assert h.verdict == VERDICT_OK


def test_daily_health_flags_dispersion_far_above_baseline(tmp_path):
    """同一份 7% 噪声库里插一天 20% 的跳变 → 超过 2x 基线, 必须报。"""
    import sqlite3

    db = tmp_path / "klines.db"
    _make_multi_day_klines(db, days=8, daily_pct=7.0)
    conn = sqlite3.connect(str(db))
    close = 10.0 * (1.07**8) * 1.20
    for i in range(20):
        c = close + i * 0.1
        conn.execute(
            "INSERT INTO stock_klines VALUES (?, '2026-11-09', ?, ?, ?, ?, 1000.0, 10000000.0)",
            (f"6000{i:02d}", c, c, c * 1.01, c * 0.99),
        )
    conn.commit()
    conn.close()
    h = daily_health(db, "2026-11-09")
    assert any("中位绝对涨跌" in f for f in h.flags)
