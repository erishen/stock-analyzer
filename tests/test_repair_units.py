"""
Tests for scripts/repair_kline_units.py unit classifier.
成交量单位判定测试
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from repair_kline_units import classify


def test_classify_hand():
    """成交额 10 万元 / 收盘 10 元 = 1 万股; volume=100(手) → 判为手。"""
    assert classify(volume=100, amount=100000, close=10) == "hand"


def test_classify_share():
    assert classify(volume=10000, amount=100000, close=10) == "share"


def test_classify_unknown_when_amount_missing():
    """腾讯/新浪源没有成交额, 无法自证, 一律不动。"""
    assert classify(volume=10000, amount=0, close=10) == "unknown"


def test_classify_unknown_when_far_off():
    """量价明显不符 (如停牌/拆股), 不猜测。"""
    assert classify(volume=10, amount=100000, close=10) == "unknown"
