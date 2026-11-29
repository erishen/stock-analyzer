"""中性化与中段分位评估的单测（全部用合成数据，不依赖真实行情库）。"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from ml.neutral import (
    add_liquidity_exposure,
    backtest_decile_band,
    exposure_ic,
    mid_decile_summary,
    neutralize_features,
    residualize_predictions,
)


def _panel(n_codes: int = 60, n_days: int = 40, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2025-01-01", periods=n_days).strftime("%Y-%m-%d")
    rows = []
    for i in range(n_codes):
        # 成交额与市值代理: 每只票有自己的量级, 模拟"大小票"结构
        base = float(np.exp(rng.uniform(12, 18)))
        drift = rng.normal(0, 0.15)
        for j, d in enumerate(dates):
            rows.append(
                {
                    "code": f"{i:06d}",
                    "date": d,
                    "close": 10 + drift,
                    "amount": base * float(np.exp(rng.normal(0, 0.4))),
                }
            )
    df = pd.DataFrame(rows).sort_values(["code", "date"], ignore_index=True)
    # 造一个"只由流动性决定"的预测: 大票预测高, 小票预测低
    df["pred"] = df["amount"].rank(pct=True).to_numpy()
    # 未来收益: 两端高、中间低 —— 模拟 U 型结构(TODO 里 D1/D10 都跑赢中段)
    df["fwd"] = (df["pred"] - 0.5) ** 2 + 0.05 + rng.normal(0, 0.01, len(df))
    return df


def test_add_liquidity_exposure_basic():
    df = _panel()
    out = add_liquidity_exposure(df)
    for col in ("liq_med_amount", "liq_pct", "liq_bucket"):
        assert col in out.columns
    # 每桶落点合理(股票自身前 window 日样本不足时 liq_pct 允许缺失)
    valid = out["liq_pct"].dropna()
    assert valid.between(0, 1).all()
    assert set(out["liq_bucket"].dropna().unique()) <= {0.0, 1.0, 2.0}
    # 头部股票滚出样本后的 NaN 数量应远小于总行数
    assert out["liq_med_amount"].isna().sum() < 0.2 * len(out)


def test_liquidity_exposure_is_point_in_time():
    """滚动中位数只能用当日及以前的数据: 改末日的未来成交额不应影响当日 liq_med_amount。"""
    df = _panel()
    base = add_liquidity_exposure(df)
    mutated = df.copy()
    last = mutated["date"].max()
    mutated.loc[mutated["date"] == last, "amount"] *= 100
    changed = add_liquidity_exposure(mutated)
    # 末日当天的 liq_med_amount 会变(当日成交额参与中位数), 但前一日必须完全不变
    prev = sorted(df["date"].unique())[-2]
    a = base[base["date"] == prev]["liq_med_amount"].to_numpy()
    b = changed[changed["date"] == prev]["liq_med_amount"].to_numpy()
    np.testing.assert_allclose(a, b, rtol=1e-12)


def test_neutralize_features_removes_level_shift():
    """桶内重排名后, 特征在当日各档之间的均值差应被抹平。"""
    df = add_liquidity_exposure(_panel())
    df["amount"] = df["amount"].astype("float32")
    feats = ["amount", "close"]
    out = neutralize_features(df, feats)
    # 每个 (date, bucket) 内是排名百分位, 均值应接近 0.5
    cell_mean = out.groupby(["date", "liq_bucket"])["amount"].mean()
    assert ((cell_mean - 0.5).abs() < 0.05).mean() > 0.95


def test_residualize_predictions_kills_linear_exposure():
    df = add_liquidity_exposure(_panel(n_codes=200))
    before = exposure_ic(df)
    after_df = residualize_predictions(df)
    after = exposure_ic(after_df, pred_col="pred_neutral")
    assert abs(after["mean"]) < abs(before["mean"])
    assert abs(after["mean"]) < 0.05
    # 残差列不应出现大面积缺失
    assert after_df["pred_neutral"].notna().mean() > 0.75


def test_mid_decile_summary_detects_u_shape():
    df = add_liquidity_exposure(_panel(n_codes=400))
    dates = sorted(df["date"].unique())
    out = mid_decile_summary(df, dates, pred_col="pred")
    assert out["periods"] > 0
    assert out["shape"] == "u_shape"
    assert out["mid_mean_pct"] < out["decile_mean_fwd_pct"]["D1"]
    assert out["top_bottom_spread_pct"] is not None


def test_backtest_decile_band_reports_periods():
    df = add_liquidity_exposure(_panel(n_codes=400))
    dates = sorted(df["date"].unique())
    mid = backtest_decile_band(df, dates, decile_lo=3, decile_hi=7, pred_col="pred")
    assert mid["periods"] > 0
    assert "total_return_pct" in mid
    # 区间外(如空区间)应优雅返回而非报错
    empty = backtest_decile_band(df, dates, decile_lo=1, decile_hi=1, pred_col="pred")
    assert empty["periods"] > 0


@pytest.mark.parametrize("mode", ["feature", "pred"])
def test_neutral_modes_reduce_exposure(mode):
    """两种中性化都应把"预测=成交额排名"的暴露显著压低(分档不消除桶内梯度)。"""
    df = add_liquidity_exposure(_panel())
    before = abs(exposure_ic(df)["mean"])
    if mode == "feature":
        out = neutralize_features(df, ["amount"])
        after = abs(exposure_ic(out.assign(pred=out["amount"]))["mean"])
    else:
        out = residualize_predictions(df)
        after = abs(exposure_ic(out, pred_col="pred_neutral")["mean"])
    assert after < before
    if mode == "pred":
        assert after < 0.1
