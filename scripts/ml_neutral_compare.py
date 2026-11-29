"""流动性中性化对照实验: base / feature / pred / both 四档一次算完。

为什么单独写脚本而不是调用 `ml-gbm` 四次:
  - 6 年分析库读进内存要 ~6 分钟/次 (每年 80 秒), 四次就是半小时白等;
  - `pred` 档不需要重新训练(只是对已有预测取截面残差), 复用 base 模型即可;
  - 四档必须用同一批样本、同一切分、同一份随机基线, 否则结论不可比。

口径:
  - 样本: 2022-01~2026-11 全市场 (ST/低价过滤后 ~610 万行)
  - 切分: train ~2023-11-30 / valid ~2024-11-30 / test 2025-01-01~ (尾部 embargo 见 DEFAULT_*)
  - 目标: 未来 20 日收益的当日横截面排名
  - 评估: RankIC、十分位结构、Top-10 含费、D3–D7 中段含费、流动性暴露相关度

用法:
  python scripts/ml_neutral_compare.py --start-year 2022 \
      --output output/reports/ml_neutral_compare.json
"""

from __future__ import annotations

import argparse
import gc
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from ml.common import (
    GBM_FEATURES,
    add_cross_sectional_ranks,
    add_target_rank,
    compute_forward_return,
    daily_rankic,
    filter_universe,
    load_analysis_data,
    save_json_report,
)
from ml.gbm_rank import (
    DEFAULT_TEST_START,
    DEFAULT_TRAIN_END,
    DEFAULT_VALID_END,
    GBMRankModel,
    backtest_topn,
    equal_weight_baseline,
    evaluate_deciles,
)
from ml.neutral import (
    add_liquidity_exposure,
    backtest_decile_band,
    exposure_ic,
    mid_decile_summary,
    neutralize_features,
    residualize_predictions,
)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", type=str, default=None, help="分析库路径")
    p.add_argument("--start-year", type=int, default=2022)
    p.add_argument("--end-year", type=int, default=2027)
    p.add_argument("--horizon", type=int, default=20)
    p.add_argument("--top-n", type=int, default=10)
    p.add_argument("--min-price", type=float, default=2.0)
    p.add_argument("--train-end", type=str, default=DEFAULT_TRAIN_END)
    p.add_argument("--valid-end", type=str, default=DEFAULT_VALID_END)
    p.add_argument("--test-start", type=str, default=DEFAULT_TEST_START)
    p.add_argument("--num-threads", type=int, default=4)
    p.add_argument("--output", type=str, default=None)
    p.add_argument("--cache-dir", type=str, default=None, help="样本缓存目录(默认 output/cache)")
    return p.parse_args()


def _ic_stats(ic: pd.Series) -> dict:
    ic = ic.dropna()
    if ic.empty:
        return {"n_days": 0}
    return {
        "mean_ic": round(float(ic.mean()), 4),
        "ic_std": round(float(ic.std()), 4),
        "icir": round(float(ic.mean() / ic.std()), 4),
        "t_stat": round(float(ic.mean() / ic.std() * np.sqrt(len(ic))), 2),
        "positive_rate": round(float((ic > 0).mean()), 4),
        "n_days": len(ic),
    }


def evaluate(test: pd.DataFrame, pred_col: str, horizon: int, top_n: int) -> dict:
    """对一组样本外预测做统一评估(四档共用口径)。"""
    rebalance = sorted(test["date"].unique())[::horizon][:-1]
    _, topn = backtest_topn(test, rebalance, top_n, pred_col=pred_col)
    _, rand = backtest_topn(test, rebalance, top_n, seed=42, pred_col=pred_col)
    mid_band = backtest_decile_band(test, rebalance, decile_lo=3, decile_hi=7, pred_col=pred_col)
    return {
        "rankic": _ic_stats(daily_rankic(test, pred=pred_col)),
        "exposure_ic": exposure_ic(test, pred_col=pred_col),
        "decile": evaluate_deciles(test, rebalance, pred_col=pred_col),
        "mid_decile": mid_decile_summary(test, rebalance, pred_col=pred_col),
        "backtest": {
            "ml_topn": topn,
            "random_n": rand,
            "equal_weight": equal_weight_baseline(test, rebalance),
            "mid_band_d3_d7": mid_band,
        },
    }


def split(frame: pd.DataFrame, args: argparse.Namespace) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    train = frame[(frame["date"] <= args.train_end) & frame["target"].notna()]
    valid = frame[(frame["date"] > args.train_end) & (frame["date"] <= args.valid_end) & frame["target"].notna()]
    test = frame[(frame["date"] >= args.test_start) & frame["fwd"].notna()].copy()
    return train, valid, test


def main() -> int:
    args = parse_args()

    cache_dir = Path(args.cache_dir or ROOT / "output/cache")
    # 用 pickle 而非 parquet: 环境里没有 pyarrow, 不想为一个缓存引入新依赖
    cache_file = cache_dir / f"ml_panel_{args.start_year}_{args.horizon}.pkl.gz"
    if cache_file.exists():
        print(f">>> 复用样本缓存 {cache_file}", file=sys.stderr, flush=True)
        raw = pd.read_pickle(cache_file)
    else:
        print(">>> 加载数据", file=sys.stderr, flush=True)
        raw = load_analysis_data(list(GBM_FEATURES), args.start_year, args.end_year, args.db)
        raw = compute_forward_return(raw, args.horizon)
        raw = filter_universe(raw, args.min_price)
        raw = add_liquidity_exposure(raw)
        raw = add_target_rank(raw)
        cache_dir.mkdir(parents=True, exist_ok=True)
        raw.to_pickle(cache_file, compression="gzip")
        print(f"  已缓存样本 {cache_file}", file=sys.stderr, flush=True)
    print(f"  样本: {len(raw):,} 行 / {raw['code'].nunique():,} 只", file=sys.stderr, flush=True)

    feats = list(GBM_FEATURES)

    # --- 基准: 全市场横截面排名, 不中性化 ---
    print(">>> 基准档 (none): 全市场排名 + 训练", file=sys.stderr, flush=True)
    ranked = add_cross_sectional_ranks(raw, feats)
    train, valid, test = split(ranked, args)
    del ranked
    gc.collect()

    model = GBMRankModel(features=feats, horizon=args.horizon, params={"num_threads": args.num_threads})
    model.fit(train, valid)
    del train, valid
    gc.collect()

    base_test = test[["code", "date", "close", "fwd", "liq_pct"]].copy()
    base_test["pred"] = model.predict(test)
    del test
    gc.collect()

    results: dict = {
        "config": {
            "train_end": args.train_end,
            "valid_end": args.valid_end,
            "test_start": args.test_start,
            "horizon": args.horizon,
            "top_n": args.top_n,
            "features": len(feats),
            "best_iteration": model.best_iteration,
        }
    }
    base_test.to_pickle(cache_dir / "base_test_preds.pkl.gz", compression="gzip")
    print(
        f"  base 预测非空 {base_test['pred'].notna().mean():.3f} / liq 非空 {base_test['liq_pct'].notna().mean():.3f}",
        file=sys.stderr,
        flush=True,
    )
    results["base"] = evaluate(base_test, "pred", args.horizon, args.top_n)
    results["base"]["feature_importance_top10"] = model.feature_importance("gain")[:10]

    # --- pred 档: 同一模型, 预测残差化(无需重训) ---
    print(">>> pred 档: 预测残差化", file=sys.stderr, flush=True)
    pred_test = residualize_predictions(base_test, out_col="pred_neutral")
    results["pred"] = evaluate(pred_test, "pred_neutral", args.horizon, args.top_n)

    # --- feature 档: 流动性档内重排名后重训 ---
    print(">>> feature 档: 桶内重排名 + 重训", file=sys.stderr, flush=True)
    neutral = neutralize_features(raw, feats)
    del raw
    gc.collect()
    train_n, valid_n, test_n = split(neutral, args)
    del neutral
    gc.collect()

    model_n = GBMRankModel(features=feats, horizon=args.horizon, params={"num_threads": args.num_threads})
    model_n.fit(train_n, valid_n)
    del train_n, valid_n
    gc.collect()

    feat_test = test_n[["code", "date", "close", "fwd", "liq_pct"]].copy()
    feat_test["pred"] = model_n.predict(test_n)
    del test_n
    gc.collect()

    results["feature"] = evaluate(feat_test, "pred", args.horizon, args.top_n)
    results["feature"]["feature_importance_top10"] = model_n.feature_importance("gain")[:10]

    # --- both 档: 桶内重排名 + 预测残差化 ---
    print(">>> both 档: 桶内重排名 + 预测残差化", file=sys.stderr, flush=True)
    both_test = residualize_predictions(feat_test, out_col="pred_neutral")
    feat_test.to_pickle(cache_dir / "feature_test_preds.pkl.gz", compression="gzip")
    results["both"] = evaluate(both_test, "pred_neutral", args.horizon, args.top_n)

    results["limitations"] = [
        "成交额 20 日滚动中位数是流动性代理, 不是流通市值; 无股本数据无法做真市值中性化",
        "ST 过滤基于当前名称, 历史 ST 状态无法回溯",
        "无滑点假设; Top-10 组合实盘冲击成本更高",
        "单一切分(2025-01 起样本外), 未做滚动重训; 结论只对这段 regime 有效",
        "流动性分档把桶内分布拉平, 若 alpha 本身来自桶间流动性梯度, 会被一起削掉",
    ]

    out = Path(args.output or ROOT / "output/reports/ml_neutral_compare.json")
    save_json_report(results, out)
    print(f"\n💾 已保存: {out}")

    for name in ("base", "pred", "feature", "both"):
        r = results[name]
        rankic = r["rankic"]
        bt = r["backtest"]
        print(
            f"{name:<8} IC {rankic.get('mean_ic', float('nan')):+.4f} | 暴露相关 {r['exposure_ic'].get('mean')} "
            f"| Top{args.top_n} {bt['ml_topn']['total_return_pct']:+.1f}% "
            f"| 随机 {bt['random_n']['total_return_pct']:+.1f}% "
            f"| 等权 {bt['equal_weight']['total_return_pct']:+.1f}% "
            f"| D3-D7 {bt['mid_band_d3_d7']['total_return_pct']:+.1f}% "
            f"| 形状 {r['mid_decile']['shape']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
