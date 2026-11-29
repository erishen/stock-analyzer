"""Stock Analyzer - 股票数据分析工具

注意: 不在包导入顶层加载 analyze_stocks(它依赖 matplotlib/pandas 等重依赖),
否则 web 启动链(仅装 fastapi+uvicorn 的 web extra)会因缺少这些依赖而崩溃。
StockAnalyzer 通过模块级 __getattr__ 惰性导入, 仅在实际使用时才加载。
"""

import sys as _sys
from pathlib import Path as _Path

# 让 `config` / `data.x` / `ml.x` 这类源码根目录下的裸导入可用:
# 任何入口只要 import src(包括 `python -m src.main` 与 console script),
# 这里就把 src 目录挂到 sys.path, 各模块不再各自 sys.path.insert。
_SRC_DIR = str(_Path(__file__).resolve().parent)
if _SRC_DIR in _sys.path:
    _sys.path.remove(_SRC_DIR)
_sys.path.insert(0, _SRC_DIR)

__all__ = ["StockAnalyzer"]


def __getattr__(name: str):
    if name == "StockAnalyzer":
        from .analyze_stocks import StockAnalyzer

        return StockAnalyzer
    raise AttributeError(f"module 'src' has no attribute {name!r}")
