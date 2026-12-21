# Stock Analyzer

[![Python](https://img.shields.io/badge/Python-3.11+-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![CI](https://github.com/erishen/stock-analyzer/actions/workflows/ci.yml/badge.svg)](https://github.com/erishen/stock-analyzer/actions/workflows/ci.yml)
[![Docker](https://img.shields.io/badge/docker-standalone-2496ED?logo=docker&logoColor=white)](Dockerfile.standalone)

[中文文档](README.zh.md)

An A-share stock market analysis toolkit — ETL pipeline for daily K-line data, full-market technical signal scanning, strategy backtesting, and a React + FastAPI web dashboard with an AI stock-picking assistant (Text2SQL).

## ⚠️ Disclaimer

This project is a quantitative-research / paper-trading tool for educational and research purposes only. It does not execute real money, and its outputs are **not investment advice**.

- All backtest results, technical indicators, signals, and AI answers are for reference only and do not guarantee accuracy
- Market data is sourced from public feeds (akshare / Tencent / EastMoney), for research purposes only; data belongs to their respective owners
- Backtests are built on historical data and are subject to overfitting and survivorship bias; past performance does not guarantee future results
- Stock market investment carries risk; never rely on this tool for actual trading decisions. The author is not responsible for any losses

### Privacy: what leaves your machine

- Everything is **local by default**: market data, paper portfolio, backtests and models live in `data/`; the databases are gitignored and never uploaded
- The only outbound path is the **AI stock-picking / agent chat** tab: your question text (plus the auto-attached market context) is sent to whatever `LLM_BASE_URL` in `.env` points at, which may be a foreign provider. Skip that tab and nothing leaves the machine
- "Fetch latest data" only calls the market data feeds from local scripts; no private data is uploaded

## ✨ Features

- **ETL Pipeline** — Ingest raw daily K-line data and compute 51 technical indicators with a true incremental window (only recent rows are recomputed, ~6x less writes)
- **Signal Scanner** — Full-market technical signal detection with configurable score thresholds
- **Custom Rule Screener** — Screens full market by AND-combined conditions over 70+ technical + asset fields (market cap, float value, P/E, P/B, volume ratio…)
- **Asset Snapshot** — Market-wide market-cap / shares / valuation fields stored independently (`asset_snapshot.db`), enabling asset-based screening
- **Strategy Backtesting & Optimization** — Multiple strategies with risk metrics and parameter sweeps
- **Market Analysis** — Market timing (bull/bear/range), market breadth pulse charts, sector rotation
- **Paper Trading** — Simulated portfolio: record positions, get MA/MACD/RSI-based diagnostics, stop-loss/take-profit alerts, and trade history
- **🤖 AI Stock Picking** — Ask questions in natural language; the system runs a read-only Text2SQL pipeline against real data and answers with charts, portfolio diagnostics, and dynamic follow-up questions
- **ML Models** — LightGBM cross-sectional ranking (stock picking), Isolation Forest anomaly detection, K-Means style clustering, and GARCH(1,1) volatility modeling (`src/ml/`, see [docs/ML_MODELS.md](docs/ML_MODELS.md))
- **DingTalk Digest (optional)** — Push the latest cross-section as one markdown card to a DingTalk bot (signed webhook, no extra deps); failure never breaks the caller (`src/notify/`, see [docs/NOTIFICATIONS.md](docs/NOTIFICATIONS.md))
- **Data Quality Gate** — Row-level K-line validity checks at write time (OHLC envelope, non-positive prices) plus a day-level cross-section health check (dispersion / missing amount / volume-unit jump / coverage), exposed as the `data-health` CLI and `GET /api/data-health` (`src/data/quality.py`, see [docs/DATA_QUALITY.md](docs/DATA_QUALITY.md))
- **Web UI** — React + Vite + TypeScript frontend with ECharts, 12 tabs, red-up/green-down coloring, and a terminology dictionary

## 🚀 Quick Start

```bash
# 1. Install dependencies
uv sync --extra web

# 2. Run ETL to compute technical indicators
make etl

# 3. Start the web interface (backend :8001 + frontend :3000, hot reload)
make dev
# → open http://localhost:3000
```

> For the **AI tab**, configure the LLM in `.env` (see [LLM Configuration](#llm-configuration)). Without credentials the other tabs still work.

## 🐳 Docker

Two modes depending on your repository layout:

| Layout | Files | Build context |
|---|---|---|
| monorepo (root has `pyproject.toml` / `uv.lock` / `libs/`) | `docker-compose.yml` + `Dockerfile` | `../..` |
| **this repo cloned alone** | `docker-compose.standalone.yml` + `Dockerfile.standalone` | `.` (repo root) |

```bash
cp .env.example .env                 # optional; without it there is just no LLM
# put stock_analysis.db / stock_klines.db under ./data/
docker compose -f docker-compose.standalone.yml up -d --build
# → http://127.0.0.1:18001
```

Two caveats:

- `data_tools/` (fetching / ETL helpers) is **not distributed**; the standalone image only carries a placeholder README, so there is no "fetch latest data" capability. Missing modules degrade to a "not ready" response, everything else works
- The default compose files are tuned for **private, local-only** deployment (auth off, update endpoints on). Before exposing it publicly, change `WEB_CHAT_TOKEN`, `AGENT_CHAT_PUBLIC`, `SETTINGS_REMOTE_ALLOW`, `WEB_ENABLE_UPDATE` per the ⚠️ block at the top of `docker-compose.yml`, and keep the `127.0.0.1:` port binding

## Web Interface

The dashboard has 11 tabs:

| Tab | Description |
|-----|-------------|
| 🤖 AI Stock Picking | Ask questions in natural language; read-only Text2SQL against real data, answers with charts + portfolio diagnosis + follow-up questions |
| 📋 Stock Data | Browse stocks, filter by market/date, view K-line details with multiple time ranges |
| 🔍 Signal Scan | Full-market signal scanning; includes a **Custom Rule** sub-tab to screen by technical + asset conditions |
| 📒 Paper Trading | Paper trading: record positions, get diagnostics, stop-loss/take-profit alerts, trade history |
| 📈 Market Analysis | Market timing + market breadth pulse charts |
| 📊 Strategy Backtesting | Backtest built-in strategies, view equity curve and risk metrics |
| 📦 Portfolio Analysis | Multi-strategy portfolio backtesting, correlation matrix, weight allocation |
| 🏭 Sector Rotation | Sector strength ranking and rotation signals |
| 🧠 ML Models | LightGBM ranking, Isolation Forest anomaly, K-Means clustering, GARCH volatility |
| 📖 Glossary | A-share/indicator glossary with search |
| ⚙️ Settings | Configure the LLM model at runtime (saved to `data/llm_settings.json`) |

### LLM Configuration

Copy `.env.example` to `.env` and fill in the model credentials:

```ini
WEB_PORT=8001
VITE_PORT=3000

LLM_BASE_URL=https://api.openai.com/v1
LLM_API_KEY=your-key
LLM_MODEL=gpt-4o-mini
```

Precedence: runtime settings tab → project-root `.env` (already gitignored; credentials never leave the repo) → environment variables.

### Security

The AI agent is restricted to **read-only** queries:

- Database opened with `mode=ro`
- SQL validated against a read-only allowlist (blocks writes, dangerous functions, multiple statements, oversized `LIMIT`)
- Results capped at 200 rows

**Agent chat endpoint (`/api/agent/chat`) access control** — three modes, pick one:

| Mode | Config | Behavior |
|---|---|---|
| Local / loopback | (default) | Requests from `127.0.0.1`/`::1` are always allowed. |
| Public demo | `AGENT_CHAT_PUBLIC=1` (no `WEB_CHAT_TOKEN`) | Non-loopback requests allowed **without** a token. Interface is read-only SQL only — safe for public demos. This is what the hosted demo uses. |
| Token-protected | `WEB_CHAT_TOKEN=<secret>` (no `AGENT_CHAT_PUBLIC`) | Non-loopback requests require `Authorization: Bearer <secret>`. Frontend: click the "设置访问令牌（可选）" ("Access token (optional)") button in the AI chat panel and paste the same value. |

Generate a token:

```bash
openssl rand -hex 32
# or
python -c "import secrets; print(secrets.token_hex(32))"
```

Setting both `WEB_CHAT_TOKEN` and `AGENT_CHAT_PUBLIC=1`: token takes precedence for non-loopback (Bearer still checked); loopback is always allowed. If you run your own deployment and want real LLM answers (free-form Q&A / portfolio diagnosis) instead of the read-only SQL fallback, set `LLM_API_KEY` (+ `LLM_BASE_URL`/`LLM_MODEL`) **and** `WEB_CHAT_TOKEN`, then remove `AGENT_CHAT_PUBLIC`.

**Hosted demo compute guard (`DEMO_READONLY=1`)** — the free demo instance has 0.1 vCPU, so every expensive endpoint that can be re-triggered anonymously is throttled or disabled:

| Behavior | Endpoints |
|---|---|
| `refresh=true` rejected | `/api/scan`, `/api/backtest`, `/api/portfolio`, `/api/sector`, `/api/market-timing`, `/api/ml/anomaly`, `/api/ml/cluster` |
| Blocked entirely (403) | `/api/optimize`, `/api/ml/gbm/train`, `/api/asset/refresh` |
| Per-IP sliding-window limit (429) | `/api/scan` 6/min, `/api/backtest` 4/min, `/api/portfolio` 4/min |

Unset it for local/private deployments — every guard becomes a no-op.

## Project Structure

```
stock-analyzer/
├── data/                       # Data directory
│   ├── stock_klines.db         # Raw daily K-line data (source)
│   ├── stock_analysis.db       # Analysis DB (~7M rows, 51 indicators)
│   ├── asset_snapshot.db       # Market-wide asset snapshot (mkt cap / valuation)
│   ├── stock_info_cache.json   # Stock name ↔ code cache
│   ├── cache/                  # Slow-API result cache (auto-cleaned after 14 days)
│   ├── paper_portfolio.json    # Paper trading portfolio
│   └── llm_settings.json       # Runtime LLM overrides (from settings tab)
├── frontend/                   # React + Vite + TS web UI
│   └── src/components/         # 10 tab panels
├── output/                     # Reports & charts
├── scripts/                    # strategy mining / param sweep / demo scripts
├── src/                        # Source code
│   ├── agent/                  # Text2SQL: llm, sqlsafety, schema, pipeline, portfolio
│   ├── data/                   # fetcher, stock_info, asset snapshot, sync_env
│   ├── etl/                    # ETL pipeline
│   ├── ml/                     # LightGBM rank, Isolation Forest, K-Means, GARCH
│   ├── scanner/                # signals, screener, monitor, accuracy
│   ├── strategy/               # backtest, timing, sector rotation, portfolio, risk
│   ├── web/                    # FastAPI, api_cache, paper_trading
│   └── main.py                 # CLI entry point
├── tests/                      # pytest suite
├── Makefile                    # Common tasks (make dev / etl …)
├── pyproject.toml
└── README.md
```

Database schema (table structures) is documented in [docs/DATABASE_SCHEMA.md](docs/DATABASE_SCHEMA.md); the database files are not distributed with the repo. ML model methodology is in [docs/ML_MODELS.md](docs/ML_MODELS.md). What we tried and **failed to confirm** is recorded in [docs/negative-results.md](docs/negative-results.md).

## CLI / Make Commands

```bash
make etl              # incremental ETL (computes indicators)
make scan             # full-market signal scan
make backtest / optimize / compare / sector / portfolio   # strategy work
make paper-auto       # strategy-driven paper trading: signals → next-day-open fills, stops/take-profit
make ml-gbm           # LightGBM cross-sectional rank model (needs `uv sync --extra ml`)
make ml-walkforward   # rolling out-of-sample: retrain every N days + per-period IC + bootstrap
make universe         # rebuild code_lifecycle (point-in-time universe) + survivorship report
make ml-anomaly       # Isolation Forest anomaly detection
make ml-cluster       # K-Means clustering
make ml-garch CODE=600000   # GARCH(1,1) volatility model for one stock
make daily-update     # daily incremental update + ML sweep (anomaly+cluster) + DingTalk push
make daily-update-ml  # daily update + full LightGBM retrain (heavier)
make notify           # push today's digest to DingTalk (needs DINGTALK_WEBHOOK / optional DINGTALK_SECRET)
make dev              # backend :8001 + frontend :3000 with hot reload, Ctrl+C stops both
make web-build        # build frontend into src/web/static (served by FastAPI)
make web-public       # build + serve on 0.0.0.0
make check-coverage   # verify today's coverage (source vs prior trading day's code set)
make check-gaps       # scan per-stock history holes (>=10 consecutive missing days)
make build-factors    # build ratio adjustment factors (dividends/splits, for backtests)
make test             # run the full pytest suite
```

### 风险定仓 (sizing) — ② 实盘优化

`portfolio_review` 除**诊断**外，新增**行动层**：把风险指标翻译成「持多少 / 止损设哪 / 何时降仓」。
全部是**风险预算**规则（约束单笔亏损与组合波动，**不创造收益**）——止损/定仓不能把亏损信号
变盈利，只能把亏损控住。方法：k·σ 止损位、单笔风险预算÷止损距离定仓、波动率目标定仓、
回撤 kill-switch 降仓、**组合层历史 CVaR95 整仓降仓**（尾部风险超预算 → 建议缩到 `budget/cvar`）。

另有**执行纪律闸门**（`execution.py`）：买入前对候选票判断「明天能不能追/该不该追」——
近/封涨停（硬板，买不进且可买子集历史为负）→ BLOCK；大涨/近 52 周高/换手异常 → CAUTION；
否则 PASS。这是**执行纪律，非预测**（固化龙虎榜「买不进的硬板」教训）。

```bash
# 对股票持仓 CSV 输出定仓建议（资金 10 万，单笔风险 1%，目标波动 15%，单票上限 20%）
uv run python -m data_tools.portfolio_review.sizing \
    --stocks data/portfolio/stocks.csv --capital 100000 \
    --risk-budget 0.01 --target-vol 0.15 --max-weight 0.20

# 执行纪律闸门（候选票：近涨停/已拉升/阶段高位/换手异常）
uv run python -m data_tools.portfolio_review.execution --codes 600519,000858,300750

# 诊断 + 定仓一起跑（需 --positions 产品快照目录 + --stocks）
uv run python data_tools/portfolio_review/cli.py --positions <目录> --stocks stocks.csv --sizing
```

**个股持仓跟踪**（`holdings.py`，② 博股市实盘纪律）：对**已买入**个股做逐票止损/纪律 +
组合 CVaR/回撤降仓。输入持仓 CSV（`code,name,shares,cost[,buy_date][,stop_pct]`，stop_pct 默认 0.10）：

```bash
uv run python data_tools/portfolio_review/cli.py --holdings data/portfolio/holdings.csv
# 输出: 每票 现价/盈亏/距止损/破位 + 再买纪律(PASS/CAUTION/BLOCK) + 组合 CVaR95 + kill-switch 降仓系数
```

`holdings.py` 复用 `stock_metrics`（单票）+ `execution.screen`（再买纪律）+ `sleeve_returns`/
`portfolio_cvar`（组合历史 CVaR95）+ `kill_switch_scale`（回撤降仓）——与三件套同源，不自造。
诚实：止损/纪律是**风险控制，不创造 alpha**；CVaR 是历史尾部经验，不预测收益。

**周度纪律流程**（2026-12 新增）：从本地快照目录读取 `money_csv_*/投资产品-表格 1.csv`
周快照（多账户列，含到期时间）。快照目录由 `.env` 的 `PORTFOLIO_SNAPSHOTS_DIR` 指定，
未配置时回退到仓库内 `data/portfolio/snapshots/`（该目录已 gitignore，真实持仓永不入库）。
`weekly.py` 自动定位最新快照 → 跑组合诊断 → 存档到同样被忽略的
`data/portfolio/weekly/portfolio_<日期>.txt`：

```bash
# 每周跑一次：组合层诊断（配置/集中度/流动性/风险等级）
uv run python data_tools/portfolio_review/weekly.py
# 显式指定快照目录（也可写入 .env 的 PORTFOLIO_SNAPSHOTS_DIR）
uv run python data_tools/portfolio_review/weekly.py --data-dir /path/to/snapshots
# 有 A 股个股时，追加个股定仓（--sizing 需 --stocks）
uv run python data_tools/portfolio_review/weekly.py --stocks my_stocks.csv --sizing
```

诚实口径：周度诊断覆盖**配置/集中度/流动性/风险等级**；**组合层 CVaR 尾部风险需个股 K 线**，
基金/债券无日频数据时算不了（脚本会提示）。组合以固收+理财为主、无 A 股个股时，
个股定仓/执行纪律留待未来买入个股时使用。

组合层 CVaR 口径：**历史** CVaR（无正态假设，对尖峰厚尾稳健），取最差 5% 日的平均损失；
权重表达真实敞口（含现金部分=0 收益，半仓即一半风险）。执行纪律按板块涨停口径（主板 10%/
创业/科创 20%/北交所 30%/ST 5%）自动识别。阈值可经 `.env` 覆盖（`PORTFOLIO_*`，
含 `PORTFOLIO_SLEEVE_CVAR_BUDGET`，见 `config.py`）。测试：`pytest data_tools/portfolio_review/tests/`。

## Related Articles
- [51 Indicators × 5000 Stocks: Engineering Practices for Full-Market Technical Scanning](https://erishen.cn/stock_analyzer-en/)

## License

MIT (see [LICENSE](LICENSE)). Third-party dependency licenses: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).


MIT