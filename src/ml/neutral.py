"""流动性暴露中性化 + 中段分位评估。

为什么需要它(见 TODO.md「第三轮: ML 因子挖掘」):
  LightGBM 的特征重要性里 `amount` 占 3.4 倍权重, 说明模型主要学到的是"成交额大小"
  这一维度, 而不是价格/动量结构。2025-26 小微盘牛市下, 这种流动性暴露直接变成 regime
  风险: 预测最好的 D10 反而跑输预测较差的 D1(分位呈 U 型)。

本模块提供三件事, 都是可以独立复用的:
  1. ``add_liquidity_exposure`` —— 给每个"股票-日"打上流动性暴露标签
     (成交额 20 日滚动中位数, 只用当日及以前的数据, 无未来信息);
  2. ``neutralize_features`` / ``residualize_predictions`` —— 两种消除该暴露的做法:
     特征级(cell 内重新排名)与预测级(日度截面回归取残差);
  3. ``backtest_decile_band`` / ``mid_decile_summary`` —— 按分位区间而不是 Top-N
     做组合评估, 用来验证"信号在分布中段而非尾部"这一假设。

已知局限(写进报告, 不要当成结论):
  - 成交额中位数是**流动性代理**, 不是真市值; 无流通股本数据时无法做真市值中性化。
  - cell 内排名会让每个流动性桶内的特征分布被强行拉平, 若真实 alpha 就来自流动性
    梯度, 这一步会把 alpha 一起削掉 —— 这正是本实验要量化的代价, 不是 bug。
"""

from __future__ import annotations

from collections.abc import Iterable

import numpy as np
import pandas as pd


def add_liquidity_exposure(
    df: pd.DataFrame,
    *,
    window: int = 20,
    buckets: int = 3,
    amount_col: str = "amount",
) -> pd.DataFrame:
    """给样本加流动性暴露列: liq_med_amount / liq_pct / liq_bucket。

    口径:
      - liq_med_amount: 每只股票成交额的 ``window`` 日滚动中位数(只用当日及以前);
      - liq_pct: 当日横截面排名百分位(0~1, 越大越"大票/高成交额");
      - liq_bucket: 当日按 liq_pct 等频切 ``buckets`` 档(默认三档)。

    Args:
        df: 需含 code / date / amount, 且按 code/date 稳定排序(加载器已保证)。
        window: 滚动窗口交易日数。
        buckets: 流动性分档数。
        amount_col: 成交额列名。

    Returns:
        新的 DataFrame(不修改入参), 额外三列。
    """
    out = df.copy()
    if amount_col not in out.columns:
        raise KeyError(f"缺少成交额列 {amount_col}, 无法度量流动性暴露")

    amt = out[amount_col].astype("float64")
    # 按股票滚动中位数: 只用当日及以前的数据, 避免未来信息
    out["liq_med_amount"] = amt.groupby(out["code"], sort=False).transform(
        lambda s: s.rolling(window, min_periods=max(3, window // 4)).median()
    )
    # log 压缩后做日内排名, 消除量纲与市场整体成交额漂移
    liq_level = np.log1p(out["liq_med_amount"].clip(lower=0))
    out["liq_pct"] = liq_level.groupby(out["date"]).rank(pct=True).astype("float32")
    # liq_pct 已经是 [0,1] 的等频排名, 直接按区间切档即可(避免逐日 qcut 的开销)
    out["liq_bucket"] = np.minimum(np.floor(out["liq_pct"].to_numpy() * buckets), buckets - 1).astype("float32")
    return out


def neutralize_features(
    df: pd.DataFrame,
    features: Iterable[str],
    *,
    bucket_col: str = "liq_bucket",
    batches: int = 2,
) -> pd.DataFrame:
    """特征级中性化: 在每个 (date, 流动性档) cell 内重新做横截面排名。

    与 ``add_cross_sectional_ranks``(全市场排名)相比, 这样得到的特征值不携带
    "这只票在哪个流动性档"这一信息, 模型无法再靠它区分标的。

    Args:
        df: 含 date / bucket_col / features。
        features: 待中性化的特征列。
        bucket_col: 流动性分档列(由 ``add_liquidity_exposure`` 产出)。
        batches: 分几批计算以控内存。

    Returns:
        新的 DataFrame, features 列被替换为 cell 内排名百分位。
    """
    feats = list(dict.fromkeys(features))
    if bucket_col not in df.columns:
        raise KeyError(f"缺少 {bucket_col}, 请先调用 add_liquidity_exposure")
    out = df.copy()
    n = max(1, len(feats) // batches)
    for i in range(0, len(feats), n):
        batch = feats[i : i + n]
        out[batch] = out.groupby(["date", bucket_col])[batch].rank(pct=True).astype("float32")
    return out


def residualize_predictions(
    df: pd.DataFrame,
    *,
    pred_col: str = "pred",
    control_col: str = "liq_pct",
    degree: int = 2,
    out_col: str = "pred_neutral",
) -> pd.DataFrame:
    """预测级中性化: 逐日把 pred 对流动性暴露做多项式回归, 取残差再排名。

    比特征级温和: 不动模型输入, 只把"预测里能被流动性解释的部分"扣掉,
    因此不会破坏模型学到的其它结构。

    Args:
        df: 含 date / pred_col / control_col。
        pred_col: 原始预测列。
        control_col: 暴露控制变量(默认 liq_pct)。
        degree: 回归多项式阶数; 2 阶可吸收"两端高、中间低"这类非线性。
        out_col: 输出列名。

    Returns:
        新的 DataFrame, 追加 ``out_col``(残差的日内排名百分位 0~1)。
    """
    if pred_col not in df.columns or control_col not in df.columns:
        raise KeyError(f"缺少 {pred_col} 或 {control_col}")
    out = df.copy()
    out[out_col] = np.nan

    for _date, g in out.groupby("date", sort=False):
        y = g[pred_col].to_numpy(dtype="float64")
        x = g[control_col].to_numpy(dtype="float64")
        mask = np.isfinite(y) & np.isfinite(x)
        if mask.sum() < 30:
            continue
        design = np.vander(x[mask], degree + 1, increasing=True)
        coef, *_ = np.linalg.lstsq(design, y[mask], rcond=None)
        resid = y[mask] - design @ coef
        idx = g.index[mask]
        out.loc[idx, out_col] = pd.Series(resid, index=idx).rank(pct=True).to_numpy()

    out[out_col] = out[out_col].astype("float32")
    return out


def exposure_ic(
    df: pd.DataFrame,
    *,
    control_col: str = "liq_pct",
    pred_col: str = "pred",
    fwd_col: str = "fwd",
) -> dict:
    """度量"预测中有多少是流动性本身": pred 与流动性暴露的日度截面相关。"""
    ics = []
    for _date, g in df.groupby("date", sort=False):
        g = g[[pred_col, control_col]].dropna()
        if len(g) < 30:
            continue
        p = g[pred_col].rank()
        c = g[control_col].rank()
        if p.std() == 0 or c.std() == 0:
            continue
        ics.append(float(np.corrcoef(p, c)[0, 1]))
    if not ics:
        return {"mean": None, "std": None, "abs_mean": None, "n_days": 0}
    arr = np.asarray(ics)
    return {
        "mean": round(float(arr.mean()), 4),
        "std": round(float(arr.std()), 4),
        "abs_mean": round(float(np.abs(arr).mean()), 4),
        "n_days": len(arr),
    }


def backtest_decile_band(
    test: pd.DataFrame,
    rebalance_dates: list[str],
    *,
    decile_lo: int,
    decile_hi: int,
    pred_col: str = "pred",
    n_deciles: int = 10,
    initial_capital: float = 100_000.0,
    comm_rate: float = 0.0003,
    stamp_rate: float = 0.001,
) -> dict:
    """等权持有"预测分位落在 [lo, hi] 区间"的组合, 含费。

    与 Top-N 相比更接近"中段组合"检验: 抓的不是尾部极值, 而是分布中段。
    费率为大分散近似(双边佣金 + 卖出印花税), 不含最低佣金。

    Returns:
        含 total_return_pct / avg_period_return_pct / periods 的统计。
    """
    cost_rate = comm_rate * 2 + stamp_rate
    capital = initial_capital
    period_rets: list[float] = []
    for t in rebalance_dates:
        start_capital = capital
        day = test[test["date"] == t].dropna(subset=[pred_col, "fwd"]).copy()
        if len(day) < n_deciles * 30:
            continue
        day["_decile"] = pd.qcut(day[pred_col].rank(method="first"), n_deciles, labels=False) + 1
        band = day[(day["_decile"] >= decile_lo) & (day["_decile"] <= decile_hi)]
        if band.empty:
            continue
        capital *= 1 + float(band["fwd"].mean()) - cost_rate
        period_rets.append(capital / start_capital - 1)
    if not period_rets:
        return {"periods": 0}
    return {
        "periods": len(period_rets),
        "final_capital": round(capital, 0),
        "total_return_pct": round((capital / initial_capital - 1) * 100, 1),
        "avg_period_return_pct": round(float(np.mean(period_rets)) * 100, 3),
    }


def mid_decile_summary(
    test: pd.DataFrame,
    rebalance_dates: list[str],
    *,
    pred_col: str = "pred",
    n_deciles: int = 10,
) -> dict:
    """分位结构汇总: 中段收益、尾部价差、单调性方向。

    回答两件事:
      - 信号是否只在尾部有效(D10-D1), 还是在中间也有效(D5 vs 全市场);
      - 是否呈 U 型(两端都好、中间差), 这类信号不能简单做 Top-N。
    """
    rows: list[dict] = []
    market: list[float] = []
    for t in rebalance_dates:
        day = test[test["date"] == t].dropna(subset=[pred_col, "fwd"]).copy()
        if len(day) < n_deciles * 30:
            continue
        day["_decile"] = pd.qcut(day[pred_col].rank(method="first"), n_deciles, labels=False) + 1
        g = day.groupby("_decile")["fwd"].mean()
        for d, r in g.items():
            rows.append({"date": t, "decile": int(d), "fwd": float(r)})
        market.append(float(day["fwd"].mean()))
    if not rows:
        return {"periods": 0}

    dec = pd.DataFrame(rows)
    table = {f"D{int(d)}": round(v * 100, 3) for d, v in dec.groupby("decile")["fwd"].mean().items()}
    mid = [table[f"D{d}"] for d in range(3, 8) if f"D{d}" in table]
    top, bottom = table.get("D10"), table.get("D1")
    market_mean = round(float(np.mean(market)) * 100, 3)

    return {
        "periods": len(market),
        "decile_mean_fwd_pct": table,
        "market_mean_fwd_pct": market_mean,
        "top_bottom_spread_pct": round(top - bottom, 3) if top is not None and bottom is not None else None,
        "mid_mean_pct": round(float(np.mean(mid)), 3) if mid else None,
        "mid_vs_market_pct": round(float(np.mean(mid)) - market_mean, 3) if mid else None,
        "shape": _describe_shape(table),
    }


def _describe_shape(table: dict) -> str:
    """给分位曲线一个粗分类: monotonic / u_shape / inverted_u / flat / mixed。"""
    keys = [f"D{d}" for d in range(1, 11)]
    if not all(k in table for k in keys):
        return "unknown"
    vals = [table[k] for k in keys]
    d1, mid, d10 = vals[0], vals[4], vals[-1]
    if d10 > mid > d1 or d10 < mid < d1:
        return "monotonic_up" if d10 > d1 else "monotonic_down"
    if d1 > mid and d10 > mid:
        return "u_shape"
    if d1 < mid and d10 < mid:
        return "inverted_u"
    if max(vals) - min(vals) < 0.5:
        return "flat"
    return "mixed"


__all__ = [
    "add_liquidity_exposure",
    "backtest_decile_band",
    "exposure_ic",
    "mid_decile_summary",
    "neutralize_features",
    "residualize_predictions",
]
