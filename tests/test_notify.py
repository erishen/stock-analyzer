"""钉钉推送与当日摘要的测试 (不触网, 全部走假网络)。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sqlite3
import urllib.parse

import pytest

from src.notify import digest, dingtalk


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    """每个用例前后: 清环境变量与节流状态。"""
    for key in ("DINGTALK_WEBHOOK", "DINGTALK_SECRET", "STOCK_WEBHOOK_URL", "STOCK_WEBHOOK_SECRET"):
        monkeypatch.delenv(key, raising=False)
    dingtalk.reset_throttle()
    yield
    dingtalk.reset_throttle()


# ---------------------------------------------------------------- 发送层


def test_configured_reflects_env(monkeypatch):
    assert dingtalk.configured() is False
    monkeypatch.setenv("DINGTALK_WEBHOOK", "https://oapi.dingtalk.com/robot/send?access_token=abc")
    assert dingtalk.configured() is True


def test_legacy_webhook_env_is_reused(monkeypatch):
    """本机已有配置用 STOCK_WEBHOOK_URL / STOCK_WEBHOOK_SECRET, 新实现要能直接复用。"""
    monkeypatch.setenv("STOCK_WEBHOOK_URL", "https://oapi.dingtalk.com/robot/send?access_token=legacy")
    monkeypatch.setenv("STOCK_WEBHOOK_SECRET", "SEClegacy")
    assert dingtalk.configured() is True
    assert dingtalk.webhook().endswith("access_token=legacy")
    assert dingtalk.secret() == "SEClegacy"

    monkeypatch.setattr(dingtalk, "_post_json", lambda *a: (200, '{"errcode":0}'))
    result = dingtalk.send_markdown("t", "b", force=True)
    assert result.ok is True


def test_new_env_wins_over_legacy(monkeypatch):
    monkeypatch.setenv("STOCK_WEBHOOK_URL", "https://oapi.dingtalk.com/robot/send?access_token=legacy")
    monkeypatch.setenv("DINGTALK_WEBHOOK", "https://oapi.dingtalk.com/robot/send?access_token=new")
    assert dingtalk.webhook().endswith("access_token=new")


def test_sign_is_hmac_sha256_of_timestamp_and_secret():
    ts = 1700000000000
    secret = "SECabc"
    expected = base64.b64encode(hmac.new(secret.encode(), f"{ts}\n{secret}".encode(), hashlib.sha256).digest()).decode()
    assert dingtalk.sign(secret, ts) == expected
    # base64 解码后应为 32 字节摘要
    assert len(base64.b64decode(dingtalk.sign(secret, ts))) == 32


def test_build_url_without_secret_keeps_url():
    url = "https://oapi.dingtalk.com/robot/send?access_token=abc"
    assert dingtalk.build_url(url) == url


def test_build_url_appends_signature_params():
    url = "https://oapi.dingtalk.com/robot/send?access_token=abc"
    signed = dingtalk.build_url(url, "SECabc", 1700000000000)
    assert signed.startswith(url + "&")
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(signed).query)
    assert qs["timestamp"] == ["1700000000000"]
    assert qs["sign"] == [dingtalk.sign("SECabc", 1700000000000)]


def test_redact_masks_token_and_sign():
    url = "https://oapi.dingtalk.com/robot/send?access_token=SECRET-TOKEN&timestamp=1&sign=abc"
    redacted = dingtalk.redact(url)
    assert "SECRET-TOKEN" not in redacted
    assert "sign=***" in redacted
    assert "access_token=***" in redacted


def test_truncate_short_and_long():
    assert dingtalk.truncate("短消息") == "短消息"
    long_text = "行" * 5000
    cut = dingtalk.truncate(long_text, 100)
    assert len(cut) <= 100
    assert cut.endswith("…(已截断)")


def test_send_markdown_without_webhook_is_soft_failure():
    result = dingtalk.send_markdown("标题", "正文")
    assert result.ok is False
    assert "DINGTALK_WEBHOOK" in result.detail


def test_send_markdown_success(monkeypatch):
    captured = {}

    def fake_post(url, payload, timeout):
        captured["url"] = url
        captured["payload"] = payload
        return 200, json.dumps({"errcode": 0, "errmsg": "ok"})

    monkeypatch.setattr(dingtalk, "_post_json", fake_post)
    result = dingtalk.send_markdown(
        "A股速览", "### 测试", url="https://oapi.dingtalk.com/robot/send?access_token=t", force=True
    )
    assert result.ok is True
    assert captured["payload"]["msgtype"] == "markdown"
    assert captured["payload"]["markdown"]["title"] == "A股速览"
    assert captured["payload"]["at"] == {"isAtAll": False}


def test_send_markdown_signature_error_hint(monkeypatch):
    monkeypatch.setattr(
        dingtalk, "_post_json", lambda *a: (200, json.dumps({"errcode": 310000, "errmsg": "sign not match"}))
    )
    result = dingtalk.send_markdown(
        "t", "b", url="https://oapi.dingtalk.com/robot/send?access_token=t", secret_key="s", force=True
    )
    assert result.ok is False
    assert result.errcode == 310000
    assert "加签" in result.detail


def test_send_markdown_network_error_is_soft(monkeypatch):
    def boom(*_a):
        raise OSError("connection reset")

    monkeypatch.setattr(dingtalk, "_post_json", boom)
    result = dingtalk.send_markdown("t", "b", url="https://x/robot/send?access_token=t", force=True)
    assert result.ok is False
    assert "网络异常" in result.detail


def test_send_markdown_throttled(monkeypatch):
    monkeypatch.setattr(dingtalk, "_post_json", lambda *a: (200, '{"errcode":0}'))
    url = "https://oapi.dingtalk.com/robot/send?access_token=t"
    assert dingtalk.send_markdown("t", "b", url=url, force=True).ok is True
    second = dingtalk.send_markdown("t", "b", url=url)
    assert second.ok is False
    assert "频繁" in second.detail


def test_send_markdown_non_json_response(monkeypatch):
    monkeypatch.setattr(dingtalk, "_post_json", lambda *a: (500, "<html>gateway</html>"))
    result = dingtalk.send_markdown("t", "b", url="https://x/robot/send?access_token=t", force=True)
    assert result.ok is False
    assert "JSON" in result.detail


# ---------------------------------------------------------------- 摘要


ROWS = [
    {
        "code": "sh600001",
        "close": 10.0,
        "change_percent": 2.5,
        "amount": 1.2e9,
        "momentum_20d": 0.0942,
        "close_ma20_ratio": 1.021,
        "macd_hist": 0.03,
    },
    {
        "code": "sz000002",
        "close": 20.0,
        "change_percent": -1.0,
        "amount": 8.0e8,
        "momentum_20d": 0.041,
        "close_ma20_ratio": 0.98,
        "macd_hist": 0.01,
    },
    {
        "code": "sh600003",
        "close": 5.0,
        "change_percent": 0.0,
        "amount": 3.0e8,
        "momentum_20d": -0.02,
        "close_ma20_ratio": 0.95,
        "macd_hist": -0.02,
    },
    {
        "code": "sz000004",
        "close": 30.0,
        "change_percent": 6.0,
        "amount": 2.0e9,
        "momentum_20d": 0.12,
        "close_ma20_ratio": 1.05,
        "macd_hist": 0.05,
    },
]


def test_format_markdown_core_sections():
    md = digest.format_markdown("2026-11-27", ROWS, top_n=2, names={"sh600001": "测试股"}, generated_at="固定")
    assert md.startswith("### A股速览 2026-11-27")
    assert "覆盖 4 只" in md
    assert "上涨 2 / 下跌 1 / 平盘 1" in md
    assert "中位涨跌幅 +1.25%" in md  # median(2.5, -1.0, 0.0, 6.0) = 1.25
    assert "成交额合计 43 亿" in md
    assert digest.DISCLAIMER in md
    # 强票按动量降序: 000004 (12%) -> 600001 (9.42%)
    assert md.index("sz000004") < md.index("sh600001")
    assert "测试股" in md
    assert md.index("sz000004") < md.index("测试股")
    # 600001 动量 0.0942 -> +9.42%, MA20 偏离 0.021 -> +2.10%
    assert "20日动量 +9.42%" in md
    assert "距MA20 +2.10%" in md


def test_format_markdown_falls_back_when_too_few_strong_rows():
    md = digest.format_markdown("2026-11-27", ROWS[:1], top_n=3, generated_at="固定")
    assert "强票不足" in md
    assert "sh600001" in md


def _make_db(path) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(
        """CREATE TABLE stock_analysis (
            code TEXT, date TEXT, close REAL, change_percent REAL, amount REAL,
            momentum_20d REAL, close_ma20_ratio REAL, macd_hist REAL
        )"""
    )
    for r in ROWS:
        conn.execute(
            "INSERT INTO stock_analysis VALUES (?, '2026-11-27', ?, ?, ?, ?, ?, ?)",
            (
                r["code"],
                r["close"],
                r["change_percent"],
                r["amount"],
                r["momentum_20d"],
                r["close_ma20_ratio"],
                r["macd_hist"],
            ),
        )
    conn.commit()
    conn.close()


def test_build_digest_from_temp_db(tmp_path):
    db = tmp_path / "analysis.db"
    _make_db(db)
    d = digest.build_digest(db_path=db, top_n=2, names={})
    assert d.date == "2026-11-27"
    assert d.total_stocks == 4
    assert d.up == 2 and d.down == 1 and d.flat == 1
    assert round(d.turnover_yi, 1) == 43.0
    assert d.title == "A股速览 2026-11-27"
    assert "不构成投资建议" in d.markdown
    assert len(d.top) == 2


def test_build_digest_missing_db_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        digest.build_digest(db_path=tmp_path / "nope.db")


def test_build_digest_empty_db_raises(tmp_path):
    db = tmp_path / "empty.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE stock_analysis (code TEXT, date TEXT, close REAL, change_percent REAL)")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError):
        digest.build_digest(db_path=db)


def test_format_markdown_flags_abnormal_breadth():
    """中位绝对涨跌超过阈值时给出数据健康提示。"""
    wild = [dict(r, change_percent=c) for r, c in zip(ROWS, [8.0, -7.5, 6.0, 9.0], strict=True)]
    md = digest.format_markdown("2026-11-27", wild, top_n=1, generated_at="固定")
    assert "明显高于常态" in md

    calm = [dict(r, change_percent=c) for r, c in zip(ROWS, [1.0, -0.8, 0.3, 1.2], strict=True)]
    md2 = digest.format_markdown("2026-11-27", calm, top_n=1, generated_at="固定")
    assert "明显高于常态" not in md2
