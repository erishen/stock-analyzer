"""
Strategy Backtester for Stock Analyzer.
策略回测模块 - 验证交易策略的历史表现

支持策略:
- 动量策略: 基于涨跌幅动量选股
- 均值回归: RSI 超卖反弹
- 趋势跟踪: MA 均线策略
- 突破策略: 价格突破布林带
"""

import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from config import get_stock_analysis_db_path
from constants import is_excluded_stock
from data import get_stock_info_fetcher, get_stock_name

# 风控限制: PositionLimit (risk_control 无反向依赖, 可安全导入; 直接按模块路径加载时回退局部导入)
try:
    from strategy.risk_control import PositionLimit
except ImportError:  # pragma: no cover
    try:
        from .risk_control import PositionLimit
    except ImportError:
        PositionLimit = None  # type: ignore

logger = logging.getLogger(__name__)

# 预计算指标的统一窗口 (动量回看 & 波动率滚动窗口), 与各策略默认参数一致
PRECOMP_LOOKBACK = 20
PRECOMP_VOL_WINDOW = 20

# 模块级缓存: (db_path, db_mtime) -> dict[code, dict[列名, np.ndarray]]
# 避免每次回测重复全量 SQL 加载 (全市场 ~600 万行) 与 pandas 转换
_COMPILED_CACHE: dict[tuple, dict[str, dict[str, np.ndarray]]] = {}

# 选股热点需要的列 (转成 numpy 避免逐日构造 pandas Series)
_COMPILED_COLUMNS = (
    "close",
    "volume",
    "rsi",
    "boll_upper",
    "boll_lower",
    "ma5",
    "ma10",
    "ma20",
    "momentum",
    "volatility",
    "mom_sum",
)

# 从库里读的原始列 (按票拼接后交给 _compile_code_arrays 补预计算列)
_RAW_QUERY_COLUMNS = ("close", "volume", "rsi", "boll_upper", "boll_lower", "ma5", "ma10", "ma20")
_RAW_COLUMNS = (*_RAW_QUERY_COLUMNS, "dates")


def _compile_code_arrays(raw: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    """把一只票的原始列编译成选股热点需要的数组 (含预计算列)。"""
    close = np.asarray(raw["close"], dtype=float)
    n = close.size

    # 预计算动量/波动率/多因子动量 (窗口=PRECOMP_VOL_WINDOW), 避免选股时逐日重复窗口计算。
    # 向量化 rolling 实现, 与原始实现语义逐位一致 (skipna + ddof=1)。
    # momentum[i] = close[i]/close[i-L] - 1
    momentum = np.full(n, np.nan, dtype=float)
    if n > PRECOMP_LOOKBACK:
        momentum[PRECOMP_LOOKBACK:] = close[PRECOMP_LOOKBACK:] / close[:-PRECOMP_LOOKBACK] - 1.0

    # ret[k] = close[k]/close[k-1] - 1
    ret = np.full(n, np.nan, dtype=float)
    ret[1:] = close[1:] / close[:-1] - 1.0
    ret_s = pd.Series(ret)

    # volatility[i] = std(ret[i-W+1..i-1]) 忽略 NaN, ddof=1;
    # 等价原始 `close[i-W:i].pct_change().std()`。
    W = PRECOMP_VOL_WINDOW
    vol = ret_s.rolling(W - 1).std().shift(1).values
    vol = np.where(np.isnan(vol), 1.0, vol)
    vol[:W] = 1.0  # 与原实现 date_idx<window 返回 1.0 一致

    # 多因子动量: mom_sum[i] = sum(ret[i-W+1..i-1]) 忽略 NaN
    vol_sum = ret_s.rolling(W - 1).sum().shift(1).values

    columns: dict[str, np.ndarray] = {}
    for col in _COMPILED_COLUMNS:
        if col == "momentum":
            columns[col] = momentum
        elif col == "volatility":
            columns[col] = vol
        elif col == "mom_sum":
            columns[col] = vol_sum
        else:
            columns[col] = np.asarray(raw[col], dtype=float)
    columns["dates"] = raw["dates"]
    return columns


@dataclass
class Trade:
    """交易记录"""

    code: str
    name: str
    entry_date: str
    entry_price: float
    exit_date: str = ""
    exit_price: float = 0.0
    shares: int = 0
    original_shares: int = 0  # 入场原始股数; 成交量截断部分成交后 shares 递减, 盈亏分母始终用 original_shares
    profit: float = 0.0
    profit_percent: float = 0.0
    holding_days: int = 0
    signal: str = ""
    commission: float = 0.0
    stamp_tax: float = 0.0
    total_cost: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "entry_date": self.entry_date,
            "entry_price": round(self.entry_price, 2),
            "exit_date": self.exit_date,
            "exit_price": round(self.exit_price, 2),
            "shares": self.shares,
            "profit": round(self.profit, 2),
            "profit_percent": round(self.profit_percent, 2),
            "holding_days": self.holding_days,
            "signal": self.signal,
            "commission": round(self.commission, 2),
            "stamp_tax": round(self.stamp_tax, 2),
            "total_cost": round(self.total_cost, 2),
        }


def build_cost_sensitivity(initial_capital: float, final_capital: float, cost_total: float) -> dict:
    """成本敏感性三档: 0x / 1x / 3x 同一持仓路径只缩放显式费用。

    滑点已含在成交价里, 不随倍数变化。这是近似口径: 仓位规模由当时的资金
    决定, 费用翻倍后实际下单股数会略变, 这里没有重解。
    """
    if initial_capital <= 0:
        return {}
    gross_capital = final_capital + cost_total
    return {
        "cost_0x_pct": round((gross_capital - initial_capital) / initial_capital * 100, 2),
        "cost_1x_pct": round((final_capital - initial_capital) / initial_capital * 100, 2),
        "cost_3x_pct": round((gross_capital - 3.0 * cost_total - initial_capital) / initial_capital * 100, 2),
        "cost_total": round(cost_total, 2),
        "note": "同一持仓路径, 仅缩放显式费用; 未重解仓位规模, 属近似口径",
    }


@dataclass
class BacktestResult:
    """回测结果"""

    strategy_name: str
    start_date: str
    end_date: str
    initial_capital: float
    final_capital: float
    total_return: float
    annualized_return: float
    max_drawdown: float
    win_rate: float
    total_trades: int
    winning_trades: int
    losing_trades: int
    avg_profit: float
    avg_loss: float
    profit_factor: float
    sharpe_ratio: float
    trades: list[Trade]
    equity_curve: list[dict]
    total_commission: float = 0.0
    total_stamp_tax: float = 0.0
    total_trading_cost: float = 0.0
    sortino_ratio: float = 0.0
    calmar_ratio: float = 0.0
    volatility: float = 0.0
    cost_sensitivity: dict = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_name": self.strategy_name,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "initial_capital": round(self.initial_capital, 2),
            "final_capital": round(self.final_capital, 2),
            "total_return": round(self.total_return * 100, 2),
            "annualized_return": round(self.annualized_return * 100, 2),
            "max_drawdown": round(self.max_drawdown * 100, 2),
            "win_rate": round(self.win_rate * 100, 2),
            "total_trades": self.total_trades,
            "winning_trades": self.winning_trades,
            "losing_trades": self.losing_trades,
            "avg_profit": round(self.avg_profit * 100, 2),
            "avg_loss": round(self.avg_loss * 100, 2),
            "profit_factor": round(self.profit_factor, 2),
            "sharpe_ratio": round(self.sharpe_ratio, 2),
            "sortino_ratio": round(self.sortino_ratio, 2),
            "calmar_ratio": round(self.calmar_ratio, 2),
            "volatility": round(self.volatility * 100, 2),
            "trades": [t.to_dict() for t in self.trades[:20]],
            "equity_curve": self.equity_curve,
            "total_commission": round(self.total_commission, 2),
            "total_stamp_tax": round(self.total_stamp_tax, 2),
            "total_trading_cost": round(self.total_trading_cost, 2),
            "cost_sensitivity": self.cost_sensitivity,
        }


class MomentumStrategy:
    """动量策略"""

    def __init__(
        self,
        lookback_days: int = 20,
        top_n: int = 10,
        holding_days: int = 20,
        min_momentum: float = 0.0,
        max_momentum: float = 1.0,
        max_volatility: float = 0.15,
        min_price: float = 2.0,
        exclude_st: bool = True,
        stop_loss: float = 0.0,
        take_profit: float = 0.0,
        market_filter: bool = False,
        market_filter_threshold: float = 0.0,
    ):
        """
        初始化动量策略

        Args:
            lookback_days: 回看天数，计算动量的周期
            top_n: 选择动量最强的前 N 只股票
            holding_days: 持有天数 (默认 20: 全市场回测 2020-2026 实测优于 5 日,
                收益 +28.3% vs +15.4%, 交易次数 796 vs 3159, 手续费拖累显著降低)
            min_momentum: 最小动量阈值 (避免选择下跌股票)
            max_momentum: 最大动量阈值 (避免追涨过头)
            max_volatility: 最大波动率阈值
            min_price: 最低价格过滤
            exclude_st: 是否排除 ST 股票
            stop_loss: 止损比例 (如 0.05 表示 5% 止损，0 表示不止损)
            take_profit: 止盈比例 (如 0.1 表示 10% 止盈，0 表示不止盈)
            market_filter: 市场宽度过滤 (全市场中位动量低于阈值时不开仓)。
                实测警告: A股短期均值回归强, 该过滤会追高错杀反弹, 默认关闭。
            market_filter_threshold: 中位动量阈值 (默认 0)
        """
        self.lookback_days = lookback_days
        self.top_n = top_n
        self.holding_days = holding_days
        self.min_momentum = min_momentum
        self.max_momentum = max_momentum
        self.max_volatility = max_volatility
        self.min_price = min_price
        self.exclude_st = exclude_st
        self.stop_loss = stop_loss
        self.take_profit = take_profit
        self.market_filter = market_filter
        self.market_filter_threshold = market_filter_threshold

    def calculate_momentum(self, columns: dict[str, np.ndarray], date_idx: int) -> float:
        """计算动量 (收益率)"""
        if self.lookback_days == PRECOMP_LOOKBACK:
            v = columns["momentum"][date_idx]
            return 0.0 if np.isnan(v) else float(v)

        if date_idx < self.lookback_days:
            return 0.0

        close = columns["close"]
        start_price = close[date_idx - self.lookback_days]
        end_price = close[date_idx]
        if start_price <= 0 or np.isnan(start_price):
            return 0.0
        return (end_price - start_price) / start_price

    def calculate_volatility(
        self, columns: dict[str, np.ndarray], date_idx: int, window: int = PRECOMP_VOL_WINDOW
    ) -> float:
        """计算波动率"""
        if window == PRECOMP_VOL_WINDOW:
            return float(columns["volatility"][date_idx])

        if date_idx < window:
            return 1.0

        close = columns["close"]
        if np.isnan(close[date_idx - window : date_idx]).all():
            return 1.0
        seg = np.diff(close[date_idx - window : date_idx])
        return float(np.nanstd(seg))

    def is_excluded(self, name: str) -> bool:
        return is_excluded_stock(name, self.exclude_st)

    def select_stocks(
        self,
        all_data: dict[str, dict[str, np.ndarray]],
        date_idx: int,
        date: str,
        stock_names: dict[str, str] | None = None,
        lookup=None,
    ) -> list[tuple[str, float]]:
        """
        选择股票

        Returns:
            [(code, momentum), ...]
        """
        momentums = []
        market_momentums = []  # 全市场动量样本(未做动量区间过滤), 用于市场宽度判断

        if lookup is None:
            lookup = BacktestEngine._row_pos

        for code, df in all_data.items():
            if stock_names and self.is_excluded(stock_names.get(code, "")):
                continue

            stock_idx = lookup(df, date)
            if stock_idx < 0 or stock_idx >= len(df["close"]):
                continue
            if stock_idx < self.lookback_days:
                continue

            close_price = df["close"][stock_idx]
            if np.isnan(close_price) or close_price < self.min_price:
                continue

            momentum = self.calculate_momentum(df, stock_idx)
            market_momentums.append(momentum)

            if momentum < self.min_momentum or momentum > self.max_momentum:
                continue

            volatility = self.calculate_volatility(df, stock_idx)
            if not np.isnan(volatility) and volatility > self.max_volatility:
                continue

            momentums.append((code, momentum))

        # 市场宽度过滤: 全市场中位动量低于阈值时, 视为系统性弱势, 不开仓
        if self.market_filter and market_momentums:
            median_momentum = float(np.median(market_momentums))
            if median_momentum < self.market_filter_threshold:
                return []

        momentums.sort(key=lambda x: x[1], reverse=True)
        return momentums[: self.top_n]


class MeanReversionStrategy:
    """均值回归策略 (RSI 超卖反弹)"""

    def __init__(
        self,
        rsi_oversold: float = 30,
        rsi_overbought: float = 70,
        holding_days: int = 5,
        max_stocks: int = 10,
        min_price: float = 2.0,
        exclude_st: bool = True,
        stop_loss: float = 0.0,
        take_profit: float = 0.0,
    ):
        self.rsi_oversold = rsi_oversold
        self.rsi_overbought = rsi_overbought
        self.holding_days = holding_days
        self.max_stocks = max_stocks
        self.min_price = min_price
        self.exclude_st = exclude_st
        self.stop_loss = stop_loss
        self.take_profit = take_profit

    def is_excluded(self, name: str) -> bool:
        return is_excluded_stock(name, self.exclude_st)

    def select_stocks(
        self,
        all_data: dict[str, dict[str, np.ndarray]],
        date_idx: int,
        date: str,
        stock_names: dict[str, str] | None = None,
        lookup=None,
    ) -> list[tuple[str, float]]:
        """选择 RSI 超卖的股票"""
        if lookup is None:
            lookup = BacktestEngine._row_pos
        selected = []

        for code, df in all_data.items():
            if stock_names and self.is_excluded(stock_names.get(code, "")):
                continue

            pos = lookup(df, date)
            if pos < 0 or pos >= len(df["close"]):
                continue

            close_price = df["close"][pos]
            if np.isnan(close_price) or close_price < self.min_price:
                continue

            rsi = df["rsi"][pos]
            if np.isnan(rsi):
                continue
            if rsi < self.rsi_oversold:
                selected.append((code, float(rsi)))

        selected.sort(key=lambda x: x[1])
        return selected[: self.max_stocks]


class TrendFollowingStrategy:
    """趋势跟踪策略 (布林带突破)"""

    def __init__(
        self,
        holding_days: int = 5,
        max_stocks: int = 10,
        min_price: float = 2.0,
        exclude_st: bool = True,
        stop_loss: float = 0.0,
        take_profit: float = 0.0,
        use_ma_cross: bool = False,
    ):
        self.holding_days = holding_days
        self.max_stocks = max_stocks
        self.min_price = min_price
        self.exclude_st = exclude_st
        self.stop_loss = stop_loss
        self.take_profit = take_profit
        self.use_ma_cross = use_ma_cross

    def is_excluded(self, name: str) -> bool:
        return is_excluded_stock(name, self.exclude_st)

    def select_stocks(
        self,
        all_data: dict[str, dict[str, np.ndarray]],
        date_idx: int,
        date: str,
        stock_names: dict[str, str] | None = None,
        lookup=None,
    ) -> list[tuple[str, float]]:
        """选择突破布林带上轨或均线金叉的股票"""
        if lookup is None:
            lookup = BacktestEngine._row_pos
        selected = []

        for code, df in all_data.items():
            if stock_names and self.is_excluded(stock_names.get(code, "")):
                continue

            pos = lookup(df, date)
            if pos < 0 or pos >= len(df["close"]):
                continue

            close_price = df["close"][pos]
            if np.isnan(close_price) or close_price < self.min_price:
                continue

            boll_upper = df["boll_upper"][pos]
            ma5 = df["ma5"][pos]
            ma10 = df["ma10"][pos]
            ma20 = df["ma20"][pos]

            signal_score = 0

            if self.use_ma_cross:
                if not (np.isnan(ma5) or np.isnan(ma10) or np.isnan(ma20)) and ma5 > ma10 > ma20:
                    signal_score = (ma5 - ma20) / ma20 * 100 if ma20 > 0 else 0
            else:
                if (
                    not np.isnan(close_price)
                    and not np.isnan(boll_upper)
                    and close_price > boll_upper
                    and boll_upper > 0
                ):
                    signal_score = (close_price - boll_upper) / boll_upper * 100

            if signal_score > 0:
                selected.append((code, signal_score))

        selected.sort(key=lambda x: x[1], reverse=True)
        return selected[: self.max_stocks]


class MultiFactorStrategy:
    """多因子策略 (综合评分选股)"""

    def __init__(
        self,
        holding_days: int = 5,
        max_stocks: int = 10,
        min_price: float = 2.0,
        exclude_st: bool = True,
        stop_loss: float = 0.0,
        take_profit: float = 0.0,
        trend_weight: float = 0.3,
        momentum_weight: float = 0.3,
        volatility_weight: float = 0.2,
        volume_weight: float = 0.2,
    ):
        self.holding_days = holding_days
        self.max_stocks = max_stocks
        self.min_price = min_price
        self.exclude_st = exclude_st
        self.stop_loss = stop_loss
        self.take_profit = take_profit
        self.trend_weight = trend_weight
        self.momentum_weight = momentum_weight
        self.volatility_weight = volatility_weight
        self.volume_weight = volume_weight

    def is_excluded(self, name: str) -> bool:
        return is_excluded_stock(name, self.exclude_st)

    def calculate_factors(self, columns: dict[str, np.ndarray], date_idx: int) -> dict:
        """计算因子得分"""
        if date_idx < 20:
            return {}

        close = columns["close"][date_idx]
        ma5 = columns["ma5"][date_idx]
        ma10 = columns["ma10"][date_idx]
        ma20 = columns["ma20"][date_idx]
        volume = columns["volume"][date_idx]

        trend_score = 0
        if (
            not (np.isnan(close) or np.isnan(ma5) or np.isnan(ma10) or np.isnan(ma20))
            and ma5 > ma10 > ma20
            and close > ma5
        ):
            trend_score = (close - ma20) / ma20 * 100 if ma20 > 0 else 0

        # 动量/波动率直接用预计算列 (窗口 20), 与逐日重算语义一致
        mom_val = columns["mom_sum"][date_idx]
        momentum_score = (0.0 if np.isnan(mom_val) else mom_val) * 100

        vol_val = columns["volatility"][date_idx]
        vv = 1.0 if np.isnan(vol_val) else vol_val
        volatility_score = max(0, 10 - vv * 100)

        volume_score = 0
        if date_idx >= 5 and not np.isnan(volume) and volume > 0:
            seg = columns["volume"][date_idx - 5 : date_idx]
            avg_volume = np.nanmean(seg) if np.isfinite(seg).any() else 0.0
            if avg_volume > 0:
                volume_score = (volume / avg_volume - 1) * 10

        return {
            "trend": trend_score,
            "momentum": momentum_score,
            "volatility": volatility_score,
            "volume": volume_score,
        }

    def select_stocks(
        self,
        all_data: dict[str, dict[str, np.ndarray]],
        date_idx: int,
        date: str,
        stock_names: dict[str, str] | None = None,
        lookup=None,
    ) -> list[tuple[str, float]]:
        """选择综合评分最高的股票"""
        if lookup is None:
            lookup = BacktestEngine._row_pos
        selected = []

        for code, df in all_data.items():
            if stock_names and self.is_excluded(stock_names.get(code, "")):
                continue

            pos = lookup(df, date)
            if pos < 0 or pos >= len(df["close"]):
                continue

            close_price = df["close"][pos]
            if np.isnan(close_price) or close_price < self.min_price:
                continue

            factors = self.calculate_factors(df, pos)

            if not factors:
                continue

            total_score = (
                factors["trend"] * self.trend_weight
                + factors["momentum"] * self.momentum_weight
                + factors["volatility"] * self.volatility_weight
                + factors["volume"] * self.volume_weight
            )

            if total_score > 0:
                selected.append((code, total_score))

        selected.sort(key=lambda x: x[1], reverse=True)
        return selected[: self.max_stocks]


class PositionManager:
    """仓位管理器"""

    @staticmethod
    def kelly_criterion(win_rate: float, avg_win: float, avg_loss: float) -> float:
        """凯利公式计算最优仓位"""
        if avg_loss == 0 or win_rate <= 0 or win_rate >= 1:
            return 0.1

        b = avg_win / abs(avg_loss)
        q = 1 - win_rate
        kelly = (win_rate * b - q) / b

        return max(0.05, min(kelly * 0.5, 0.2))

    @staticmethod
    def risk_parity(volatilities: dict[str, float]) -> dict[str, float]:
        """风险平价仓位分配"""
        if not volatilities:
            return {}

        inv_vols = {k: 1 / v for k, v in volatilities.items() if v > 0}
        total_inv_vol = sum(inv_vols.values())

        if total_inv_vol == 0:
            return {k: 1 / len(volatilities) for k in volatilities}

        return {k: v / total_inv_vol for k, v in inv_vols.items()}

    @staticmethod
    def equal_weight(n: int) -> float:
        """等权分配"""
        return 1.0 / n if n > 0 else 0.0


class DynamicStopLoss:
    """动态止损管理器"""

    def __init__(
        self,
        atr_multiplier: float = 2.0,
        trailing_stop: float = 0.0,
        max_hold_days: int = 20,
    ):
        self.atr_multiplier = atr_multiplier
        self.trailing_stop = trailing_stop
        self.max_hold_days = max_hold_days

    def calculate_atr_stop(
        self,
        entry_price: float,
        atr: float,
        highest_price: float | None = None,
    ) -> tuple[float, str]:
        """计算 ATR 止损价"""
        stop_price = entry_price - self.atr_multiplier * atr
        stop_type = "ATR止损"

        if self.trailing_stop > 0 and highest_price:
            trailing_stop_price = highest_price * (1 - self.trailing_stop)
            if trailing_stop_price > stop_price:
                stop_price = trailing_stop_price
                stop_type = "移动止损"

        return stop_price, stop_type

    def should_stop(
        self,
        current_price: float,
        entry_price: float,
        highest_price: float,
        atr: float,
        holding_days: int,
    ) -> tuple[bool, str]:
        """判断是否应该止损"""
        if holding_days >= self.max_hold_days:
            return True, "最大持仓天数"

        stop_price, stop_type = self.calculate_atr_stop(entry_price, atr, highest_price)

        if current_price <= stop_price:
            return True, stop_type

        return False, ""


class BacktestEngine:
    """回测引擎"""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.conn = None

    def connect(self):
        """连接数据库"""
        if not self.db_path.exists():
            raise FileNotFoundError(f"数据库不存在: {self.db_path}")
        self.conn = sqlite3.connect(str(self.db_path))

    def close(self):
        """关闭连接"""
        if self.conn:
            self.conn.close()

    # 面板起点相对回测起点再留的缓冲: 动量/波动率窗口 20 根, 加上节假日与停牌,
    # 150 个自然日足够覆盖; 少读的部分不影响 [start_date, end_date] 内的任何选股日。
    PANEL_LOOKBACK_DAYS = 150

    def _panel_floor(self, start_date: str | None) -> str | None:
        if not start_date:
            return None
        try:
            begin = datetime.strptime(str(start_date)[:10], "%Y-%m-%d").date()
        except ValueError:
            return None
        floor = begin - timedelta(days=self.PANEL_LOOKBACK_DAYS)
        # 对齐到年初: 面板按 (库, mtime, 起始年) 缓存, 同一年内不同 start_date 共用一份,
        # 否则预热出来的面板和真实请求的 key 几乎永远对不上。
        return f"{floor.year}-01-01"

    def get_all_stock_data(self, start_date: str | None = None) -> dict[str, dict[str, np.ndarray]]:
        """获取股票数据, 编译为按列 numpy 数组并缓存。

        Args:
            start_date: 回测起始日; 给了就只读到 (起始日 - PANEL_LOOKBACK_DAYS),
                否则读全历史。慢接口的痛点是整表 5G 的随机行查找, 少读 3 年能砍掉一半以上。

        Returns:
            dict[code, dict[列名, np.ndarray]]; 含预计算动量/波动率/多因子动量列。
        """
        floor = self._panel_floor(start_date)
        key = (
            str(self.db_path),
            getattr(self.db_path, "stat", None) and self.db_path.stat().st_mtime,
            floor,
        )
        if key in _COMPILED_CACHE:
            return _COMPILED_CACHE[key]

        # 分年读: 整表一次进 pandas 是 700 万行 × 10 列, 峰值 2~3GB, 容器 3.9G 限额下
        # 会被杀(实测服务重启 4 次)。这里按年切片, 只在内存里保留每票的原始列,
        # 峰值降到约 600MB; 预计算列仍在拼接后按票算, 窗口可跨年不截断。
        buffers: dict[str, dict[str, list[np.ndarray]]] = {}
        dropped = 0
        for year in self._analysis_years(floor):
            lower = f"max('{year}-01-01', '{floor}')" if floor else f"'{year}-01-01'"
            df = pd.read_sql_query(
                "SELECT code, date, close, volume, rsi, boll_upper, boll_lower, ma5, ma10, ma20 "
                f"FROM stock_analysis WHERE date >= {lower} AND date < '{year + 1}-01-01' "
                "ORDER BY code, date",
                self.conn,
            )
            if df.empty:
                continue
            # 纵深防御: 价格合法性 (close 必须 > 0)。历史脏数据形态 O=H=L=C 同值负数/零数,
            # 已在源头(fetcher)+ETL 拦截, 此处兜底防"库里已存在的旧脏行"污染动量/止损/权益计算。
            bad = df["close"].isna() | (df["close"] <= 0)
            if bad.any():
                dropped += int(bad.sum())
                df = df[~bad]
            for code, group in df.groupby("code", sort=False):
                slot = buffers.setdefault(code, {c: [] for c in _RAW_COLUMNS})
                for col in _RAW_QUERY_COLUMNS:
                    slot[col].append(group[col].to_numpy(dtype=float, copy=False))
                slot["dates"].append(pd.to_datetime(group["date"]).to_numpy())

        if dropped:
            logger.warning(f"回测数据加载过滤 {dropped} 行非法价格(close<=0/NaN)")

        all_data: dict[str, dict[str, np.ndarray]] = {}
        for code, slot in buffers.items():
            raw = {col: np.concatenate(chunks) for col, chunks in slot.items()}
            all_data[code] = _compile_code_arrays(raw)

        _COMPILED_CACHE[key] = all_data
        return all_data

    def _analysis_years(self, floor: str | None = None) -> range:
        """分析库覆盖的年份区间; 用来按年切片, 避免一次性读整表。"""
        row = self.conn.execute("SELECT MIN(date), MAX(date) FROM stock_analysis").fetchone()
        if not row or not row[0] or not row[1]:
            return range(0)
        first = int(str(row[0])[:4])
        if floor:
            first = max(first, int(floor[:4]))
        return range(first, int(str(row[1])[:4]) + 1)

    def get_date_range(self, all_data: dict[str, dict[str, np.ndarray]]) -> list[str]:
        """获取日期范围"""
        all_dates = set()
        for columns in all_data.values():
            for d in columns["dates"]:
                all_dates.add(str(d)[:10])

        return sorted(list(all_dates))

    @staticmethod
    def _row_pos(columns: dict[str, np.ndarray], date: str) -> int:
        """在已按 date 升序的数组 (columns["dates"]) 中二分定位 date 所在行位置; 找不到返回 -1。

        替代 `df[df["date"] == date]` 的全表布尔过滤, 是回测加速的关键。
        """
        arr = columns["dates"]
        pos = int(np.searchsorted(arr, np.datetime64(date)))
        if pos < len(arr) and arr[pos] == np.datetime64(date):
            return pos
        return -1

    def get_stock_names(self) -> dict[str, str]:
        """获取所有股票名称"""
        fetcher = get_stock_info_fetcher()
        codes = []
        try:
            df = pd.read_sql_query("SELECT DISTINCT code FROM stock_analysis", self.conn)
            codes = df["code"].tolist()
        except Exception:
            pass

        if codes:
            return fetcher.batch_get_names(codes)
        return {}

    def _get_limit_pct(self, code: str) -> float:
        """根据代码判断涨跌停幅度（A股常用）"""
        c = str(code).lower()
        # 北交所 bjxxxxxx
        if c.startswith("bj"):
            return 0.30
        # 科创板/创业板 20%
        if c.startswith(("sz300", "sh688", "sz688", "300", "688")) or (
            len(c) >= 6 and c[-6:].startswith(("300", "688"))
        ):
            return 0.20
        # 主板 10%
        return 0.10

    def run_backtest(
        self,
        strategy: MomentumStrategy | MeanReversionStrategy,
        initial_capital: float = 100000.0,
        position_size: float = 0.1,
        commission_rate: float = 0.0003,
        stamp_tax_rate: float = 0.001,
        min_commission: float = 5.0,
        slippage_rate: float = 0.0005,
        max_participation: float = 0.10,
        enable_limit: bool = True,
        enable_slippage: bool = True,
        enable_volume_cap: bool = True,
        start_date: str | None = None,
        end_date: str | None = None,
        position_limit: "PositionLimit | None" = None,
    ) -> BacktestResult:
        """
        运行回测

        Args:
            strategy: 策略实例
            initial_capital: 初始资金
            position_size: 单只股票仓位比例
            commission_rate: 佣金费率 (默认万三)
            stamp_tax_rate: 印花税率 (默认千一，仅卖出)
            min_commission: 最低佣金 (默认5元)
            start_date: 回测起始日期 (YYYY-MM-DD, 默认全历史最早)
            end_date: 回测结束日期 (YYYY-MM-DD, 默认全历史最新)
            position_limit: 风控持仓限制 (risk_control.PositionLimit)。None=不限制(默认, 向后兼容)。
                生效字段: max_positions(同时持仓上限) + max_single_position_pct(单票仓位上限,
                与 position_size 取较小者)。用 create_position_limit(...) 构造。

        Returns:
            回测结果
        """
        all_data = self.get_all_stock_data(start_date)
        dates = self.get_date_range(all_data)

        # 时间段过滤: 取 [start_date, end_date] 闭区间内的交易日
        if start_date:
            dates = [d for d in dates if d >= start_date]
        if end_date:
            dates = [d for d in dates if d <= end_date]

        if not dates:
            raise ValueError("回测区间内无交易日数据")

        stock_names = self.get_stock_names()

        capital = initial_capital
        equity_curve = []
        trades: list[Trade] = []
        holdings: dict[str, Trade] = {}
        total_commission = 0.0
        total_stamp_tax = 0.0

        holding_days = getattr(strategy, "holding_days", 5)

        def calc_commission(amount: float) -> float:
            return max(amount * commission_rate, min_commission)

        logger.info(f"\n📈 回测策略: {strategy.__class__.__name__}")
        logger.info(f"   初始资金: {initial_capital:,.0f}")
        logger.info(f"   回测区间: {dates[0]} ~ {dates[-1]}")
        logger.info(f"   佣金费率: {commission_rate * 100:.3f}% (最低{min_commission}元)")
        logger.info(f"   印花税率: {stamp_tax_rate * 100:.2f}% (仅卖出)")
        if enable_slippage:
            logger.info(f"   滑点: {slippage_rate * 100:.3f}%")
        if enable_volume_cap:
            logger.info(f"   成交量上限: {max_participation * 100:.1f}%")
        if enable_limit:
            logger.info("   涨跌停限制: 开启")

        # 风控持仓限制 (PositionLimit): 默认 None=不限制, 保持与历史回测结果兼容
        max_positions: int | None = getattr(position_limit, "max_positions", None) if position_limit else None
        max_single_pct: float | None = (
            getattr(position_limit, "max_single_position_pct", None) if position_limit else None
        )
        # 生效单票仓位: 设了风控上限时取 min(仓位比例, 上限), 否则维持原 position_size
        eff_pos_pct = min(position_size, max_single_pct) if max_single_pct else position_size
        if position_limit:
            logger.info(
                f"   风控限制: 持仓上限 {max_positions} 只, 单票上限 "
                f"{(max_single_pct * 100 if max_single_pct else 0):.1f}% (单票仓位压至 {eff_pos_pct * 100:.1f}%)"
            )

        stop_loss = getattr(strategy, "stop_loss", 0.0)
        take_profit = getattr(strategy, "take_profit", 0.0)
        if stop_loss > 0:
            logger.info(f"   止损比例: {stop_loss * 100:.1f}%")
        if take_profit > 0:
            logger.info(f"   止盈比例: {take_profit * 100:.1f}%")

        for i, date in enumerate(dates):
            for code, trade in list(holdings.items()):
                if code not in all_data:
                    continue
                # T+1 显式护栏: 入场当日禁止卖出(A股 T+1 规则)。当前「先卖检→后买入」
                # 的循环顺序已结构性保证此点, 护栏用于防未来结构调整时误出 T+0 卖出。
                if trade.entry_date == date:
                    continue

                df = all_data[code]
                pos = self._row_pos(df, date)
                if pos < 0:
                    continue

                trade.holding_days += 1
                current_price = float(df["close"][pos])
                pnl_percent = (current_price - trade.entry_price) / trade.entry_price

                should_exit = False
                exit_reason = ""

                if stop_loss > 0 and pnl_percent <= -stop_loss:
                    should_exit = True
                    exit_reason = "止损"
                elif take_profit > 0 and pnl_percent >= take_profit:
                    should_exit = True
                    exit_reason = "止盈"

                if should_exit or trade.holding_days >= holding_days:
                    exit_price = current_price
                    # 涨跌停限制: 若跌停, 暂不卖出
                    if enable_limit:
                        limit_pct = self._get_limit_pct(code)
                        # 估算涨跌幅
                        try:
                            if pos > 0 and code in all_data:
                                prev_pos = pos - 1
                                prev_close = float(all_data[code]["close"][prev_pos]) if prev_pos >= 0 else exit_price
                                chg = (exit_price - prev_close) / prev_close if prev_close > 0 else 0
                            else:
                                chg = 0
                        except Exception:
                            chg = 0
                        if chg <= -limit_pct + 1e-4:
                            # 跌停，暂不止盈止损强制卖出
                            should_exit = False
                            exit_reason = ""
                    if should_exit:
                        exec_price = exit_price
                        if enable_slippage:
                            exec_price = exec_price * (1 - slippage_rate)
                        sell_shares = trade.shares
                        if enable_volume_cap and code in all_data:
                            try:
                                vol = float(all_data[code]["volume"][pos])
                                max_shares = int(vol * max_participation)
                                if max_shares < sell_shares and max_shares > 0:
                                    sell_shares = max_shares
                            except Exception:
                                pass
                        if sell_shares <= 0:
                            should_exit = False
                        if should_exit:
                            total_shares = trade.shares  # 卖出前该 Trade 剩余股数
                            trade.exit_date = date
                            trade.exit_price = exec_price
                            if exit_reason:
                                trade.signal = f"{trade.signal} ({exit_reason})"
                            sell_amount = exec_price * sell_shares
                            sell_commission = calc_commission(sell_amount)
                            sell_stamp_tax = sell_amount * stamp_tax_rate
                            sell_cost = sell_commission + sell_stamp_tax
                            trade.commission += sell_commission
                            trade.stamp_tax += sell_stamp_tax
                            trade.total_cost += sell_cost
                            total_commission += sell_commission
                            total_stamp_tax += sell_stamp_tax
                            # 实现盈亏(按本次实际成交 sell_shares 计, 部分成交日跨日累加到同一 Trade)
                            trade.profit += (exec_price - trade.entry_price) * sell_shares - (
                                sell_commission + sell_stamp_tax
                            )
                            capital += sell_amount - sell_cost
                            if sell_shares < total_shares:
                                # 成交量截断: 仅成交 sell_shares, 剩余股保留在 holdings 顺延次日继续卖, 不再凭空蒸发
                                trade.shares = total_shares - sell_shares
                            else:
                                # 分母用入场原始股数(部分成交累加后 profit 已含全部实现盈亏)
                                orig = trade.original_shares or total_shares
                                trade.profit_percent = trade.profit / (trade.entry_price * orig) if orig else 0.0
                                trades.append(trade)
                                del holdings[code]

            if i % holding_days == 0:
                selected = strategy.select_stocks(
                    all_data, date_idx=i, date=date, stock_names=stock_names, lookup=self._row_pos
                )

                for code, signal_value in selected:
                    if code in holdings or code not in all_data:
                        continue
                    # 风控: 持仓数量上限 (PositionLimit.max_positions)。达到上限则跳过本轮新买入。
                    if max_positions is not None and len(holdings) >= max_positions:
                        break

                    df = all_data[code]
                    pos = self._row_pos(df, date)
                    if pos < 0:
                        continue

                    entry_price = float(df["close"][pos])
                    # 涨跌停限制：涨停无法买入
                    can_buy = True
                    if enable_limit:
                        limit_pct = self._get_limit_pct(code)
                        try:
                            if pos > 0:
                                prev_close = float(df["close"][pos - 1])
                                chg = (entry_price - prev_close) / prev_close if prev_close > 0 else 0
                                if chg >= limit_pct - 1e-4:
                                    can_buy = False
                            # else ignore
                        except Exception:
                            pass
                    if not can_buy:
                        continue
                    exec_price = entry_price
                    if enable_slippage:
                        exec_price = exec_price * (1 + slippage_rate)
                    position_value = capital * eff_pos_pct
                    shares = int(position_value / exec_price)
                    if enable_volume_cap:
                        try:
                            vol = float(df["volume"][pos])
                            max_shares = int(vol * max_participation)
                            if max_shares < shares:
                                shares = max_shares
                        except Exception:
                            pass
                    if shares <= 0:
                        continue
                    buy_amount = exec_price * shares
                    buy_commission = calc_commission(buy_amount)
                    trade = Trade(
                        code=code,
                        name=get_stock_name(code),
                        entry_date=date,
                        entry_price=exec_price,
                        shares=shares,
                        original_shares=shares,
                        signal=f"{signal_value:.4f}",
                        commission=buy_commission,
                        total_cost=buy_commission,
                    )
                    total_commission += buy_commission
                    holdings[code] = trade
                    capital -= buy_amount + buy_commission

            holdings_value = 0.0
            for h_code, h_trade in holdings.items():
                if h_code in all_data:
                    df = all_data[h_code]
                    pos = self._row_pos(df, date)
                    if pos >= 0:
                        current_price = float(df["close"][pos])
                        holdings_value += current_price * h_trade.shares

            total_equity = capital + holdings_value
            equity_curve.append(
                {
                    "date": date,
                    "equity": round(total_equity, 2),
                }
            )

        for trade in holdings.values():
            if trade.code in all_data:
                df = all_data[trade.code]
                if len(df["close"]) > 0:
                    last_price = float(df["close"][-1])
                    exec_price = last_price
                    if enable_slippage:
                        exec_price = exec_price * (1 - slippage_rate)
                    sell_shares = trade.shares
                    trade.exit_price = exec_price
                    trade.exit_date = str(df["dates"][-1])[:10]
                    sell_amount = exec_price * sell_shares
                    sell_commission = max(sell_amount * commission_rate, min_commission)
                    sell_stamp_tax = sell_amount * stamp_tax_rate
                    sell_cost = sell_commission + sell_stamp_tax
                    trade.commission += sell_commission
                    trade.stamp_tax += sell_stamp_tax
                    trade.total_cost += sell_cost
                    total_commission += sell_commission
                    total_stamp_tax += sell_stamp_tax
                    # 累加到已实现盈亏(前面部分成交日可能已累加过部分), 分母用原始股数
                    trade.profit += (exec_price - trade.entry_price) * sell_shares - (sell_commission + sell_stamp_tax)
                    orig = trade.original_shares or sell_shares
                    trade.profit_percent = trade.profit / (trade.entry_price * orig) if orig else 0.0
                    capital += sell_amount - sell_cost
            trades.append(trade)

        return self._calculate_result(
            strategy.__class__.__name__,
            dates,
            initial_capital,
            equity_curve[-1]["equity"] if equity_curve else capital,
            trades,
            equity_curve,
            total_commission,
            total_stamp_tax,
        )

    def _calculate_result(
        self,
        strategy_name: str,
        dates: list[str],
        initial_capital: float,
        final_capital: float,
        trades: list[Trade],
        equity_curve: list[dict],
        total_commission: float = 0.0,
        total_stamp_tax: float = 0.0,
    ) -> BacktestResult:
        """计算回测结果"""
        total_return = (final_capital - initial_capital) / initial_capital

        days = (datetime.strptime(dates[-1], "%Y-%m-%d") - datetime.strptime(dates[0], "%Y-%m-%d")).days
        annualized_return = (1 + total_return) ** (365 / max(days, 1)) - 1

        equities = [e["equity"] for e in equity_curve]
        peak = initial_capital
        max_drawdown = 0.0
        for equity in equities:
            if equity > peak:
                peak = equity
            drawdown = (peak - equity) / peak
            if drawdown > max_drawdown:
                max_drawdown = drawdown

        winning_trades = [t for t in trades if t.profit > 0]
        losing_trades = [t for t in trades if t.profit <= 0]

        win_rate = len(winning_trades) / len(trades) if trades else 0

        avg_profit = np.mean([t.profit_percent for t in winning_trades]) if winning_trades else 0
        avg_loss = np.mean([t.profit_percent for t in losing_trades]) if losing_trades else 0

        total_profit = sum(t.profit_percent for t in winning_trades)
        total_loss = abs(sum(t.profit_percent for t in losing_trades))
        profit_factor = total_profit / total_loss if total_loss > 0 else float("inf")

        returns = []
        for i in range(1, len(equities)):
            ret = (equities[i] - equities[i - 1]) / equities[i - 1]
            returns.append(ret)

        sharpe_ratio = 0.0
        sortino_ratio = 0.0
        calmar_ratio = 0.0
        volatility = 0.0

        if returns:
            avg_return = np.mean(returns)
            std_return = np.std(returns)
            volatility = std_return * np.sqrt(252)

            if std_return > 0:
                sharpe_ratio = avg_return / std_return * np.sqrt(252)

            negative_returns = [r for r in returns if r < 0]
            if negative_returns:
                downside_std = np.std(negative_returns)
                if downside_std > 0:
                    sortino_ratio = avg_return / downside_std * np.sqrt(252)

            if max_drawdown > 0:
                calmar_ratio = annualized_return / max_drawdown

        cost_total = float(total_commission + total_stamp_tax)
        cost_sensitivity = build_cost_sensitivity(initial_capital, final_capital, cost_total)

        return BacktestResult(
            strategy_name=strategy_name,
            start_date=dates[0],
            end_date=dates[-1],
            initial_capital=initial_capital,
            final_capital=final_capital,
            total_return=total_return,
            annualized_return=annualized_return,
            max_drawdown=max_drawdown,
            win_rate=win_rate,
            total_trades=len(trades),
            winning_trades=len(winning_trades),
            losing_trades=len(losing_trades),
            avg_profit=avg_profit,
            avg_loss=avg_loss,
            profit_factor=profit_factor,
            sharpe_ratio=sharpe_ratio,
            trades=trades,
            equity_curve=equity_curve,
            total_commission=total_commission,
            total_stamp_tax=total_stamp_tax,
            total_trading_cost=total_commission + total_stamp_tax,
            sortino_ratio=sortino_ratio,
            calmar_ratio=calmar_ratio,
            volatility=volatility,
            cost_sensitivity=cost_sensitivity,
        )


def run_backtest(
    db_path: Path | None = None,
    strategy_type: str = "momentum",
    lookback_days: int = 20,
    top_n: int = 10,
    holding_days: int = 20,
    initial_capital: float = 100000.0,
    min_momentum: float = 0.0,
    max_momentum: float = 1.0,
    max_volatility: float = 0.15,
    min_price: float = 2.0,
    exclude_st: bool = True,
    stop_loss: float = 0.0,
    take_profit: float = 0.0,
    use_ma_cross: bool = False,
    market_filter: bool = False,
    market_filter_threshold: float = 0.0,
    slippage_rate: float = 0.0005,
    max_participation: float = 0.10,
    enable_limit: bool = True,
    enable_slippage: bool = True,
    enable_volume_cap: bool = True,
    start_date: str | None = None,
    end_date: str | None = None,
    **kwargs,
) -> BacktestResult:
    """
    运行回测的便捷函数

    Args:
        db_path: 数据库路径
        strategy_type: 策略类型 ("momentum", "mean_reversion", "trend_following", "multi_factor")
        lookback_days: 动量回看天数
        top_n: 选股数量
        holding_days: 持有天数
        initial_capital: 初始资金
        min_momentum: 最小动量阈值
        max_momentum: 最大动量阈值
        max_volatility: 最大波动率阈值
        min_price: 最低价格过滤
        exclude_st: 是否排除 ST 股票
        stop_loss: 止损比例
        take_profit: 止盈比例
        use_ma_cross: 趋势策略是否使用均线交叉
        start_date: 回测起始日期 (YYYY-MM-DD, 默认全历史最早)
        end_date: 回测结束日期 (YYYY-MM-DD, 默认全历史最新)

    Returns:
        回测结果
    """
    project_root = Path(__file__).parent.parent.parent
    project_root / "data"

    db_path = db_path or get_stock_analysis_db_path()

    engine = BacktestEngine(db_path)
    engine.connect()

    try:
        if strategy_type == "momentum":
            strategy = MomentumStrategy(
                lookback_days=lookback_days,
                top_n=top_n,
                holding_days=holding_days,
                min_momentum=min_momentum,
                max_momentum=max_momentum,
                max_volatility=max_volatility,
                min_price=min_price,
                exclude_st=exclude_st,
                stop_loss=stop_loss,
                take_profit=take_profit,
                market_filter=market_filter,
                market_filter_threshold=market_filter_threshold,
            )
        elif strategy_type == "mean_reversion":
            strategy = MeanReversionStrategy(
                holding_days=holding_days,
                max_stocks=top_n,
                min_price=min_price,
                exclude_st=exclude_st,
                stop_loss=stop_loss,
                take_profit=take_profit,
            )
        elif strategy_type == "trend_following":
            strategy = TrendFollowingStrategy(
                holding_days=holding_days,
                max_stocks=top_n,
                min_price=min_price,
                exclude_st=exclude_st,
                stop_loss=stop_loss,
                take_profit=take_profit,
                use_ma_cross=use_ma_cross,
            )
        elif strategy_type == "multi_factor":
            strategy = MultiFactorStrategy(
                holding_days=holding_days,
                max_stocks=top_n,
                min_price=min_price,
                exclude_st=exclude_st,
                stop_loss=stop_loss,
                take_profit=take_profit,
            )
        else:
            raise ValueError(f"未知策略类型: {strategy_type}")

        return engine.run_backtest(
            strategy,
            initial_capital=initial_capital,
            position_size=0.1,
            commission_rate=0.0003,
            stamp_tax_rate=0.001,
            min_commission=5.0,
            slippage_rate=slippage_rate,
            max_participation=max_participation,
            enable_limit=enable_limit,
            enable_slippage=enable_slippage,
            enable_volume_cap=enable_volume_cap,
            start_date=start_date,
            end_date=end_date,
        )
    finally:
        engine.close()
