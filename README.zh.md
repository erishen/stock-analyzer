# Stock Analyzer

[![Python](https://img.shields.io/badge/Python-3.11+-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![CI](https://github.com/erishen/stock-analyzer/actions/workflows/ci.yml/badge.svg)](https://github.com/erishen/stock-analyzer/actions/workflows/ci.yml)
[![Docker](https://img.shields.io/badge/docker-standalone-2496ED?logo=docker&logoColor=white)](Dockerfile.standalone)

[English](README.md)

A 股市场分析工具集 —— 面向日线 K 线的 ETL 数据管道、全市场技术信号扫描、策略回测，以及一个集成 AI 选股助手（Text2SQL）的 React + FastAPI Web 仪表盘。

## ⚠️ 免责声明

本项目是**量化研究 / 模拟交易（paper trading）工具**，仅供技术学习和研究使用，不涉及真实资金交易，所有输出**均不构成投资建议**。

- 所有回测结果、技术指标、信号和 AI 回答仅供参考，不保证准确性
- 市场数据来自公开行情源（akshare / 腾讯 / 东财），仅供研究用途，版权归原作者所有
- 回测基于历史数据，存在过拟合与幸存者偏差风险，历史表现不代表未来结果
- 股市有风险，投资需谨慎，请勿将本工具用于实际投资决策；作者不对使用本工具造成的任何损失负责

### 隐私说明（数据会不会离开本机）

- 默认**全本地**：行情、持仓、回测、模型都在本机 `data/` 下，数据库不进仓库、也不上传
- 唯一的外发路径是 **AI 选股 / Agent 对话**：你的问题文本（含自动附带的选股上下文）会发到
  `.env` 里 `LLM_BASE_URL` 指向的服务，可能是境外厂商。不用这个 Tab 就不会外发
- 页面「设置」里改了 LLM 地址后，同样按该地址外发；`data/llm_settings.json` 只存本机
- 「拉取最新数据」只在本地脚本里请求行情源，不上传任何自有数据

## ✨ 功能特点

- **ETL 数据管道** — 摄取原始日线 K 线数据并计算 51 个技术指标，采用真正的增量窗口（只重算近期数据，写入量减少约 6 倍）
- **信号扫描器** — 全市场技术信号检测，支持可配置的分数阈值
- **自定义规则选股** — 基于 70+ 个技术与资产字段（市值、流通市值、市盈率、市净率、量比…）做 AND 组合条件筛选全市场
- **资产快照** — 全市场市值 / 股本 / 估值字段独立存储（`asset_snapshot.db`），支持基于资产的筛选
- **策略回测与优化** — 多种内置策略，含风险指标与参数扫描
- **市场分析** — 大盘择时（牛 / 熊 / 震荡）、市场广度脉搏图、行业轮动
- **模拟交易** — 模拟持仓：记录仓位，基于 MA/MACD/RSI 的持仓诊断、止损 / 止盈提醒、交易历史
- **🤖 AI 选股** — 用自然语言提问，系统对真实数据运行只读 Text2SQL 数据管道，并以图表、持仓诊断和动态追问给出回答
- **ML 模型** — LightGBM 横截面排名（选股）、Isolation Forest 异常检测、K-Means 风格聚类、GARCH(1,1) 波动率建模（`src/ml/`，详见 [docs/ML_MODELS.md](docs/ML_MODELS.md)）
- **钉钉日报推送（可选）** — 把最新横截面整理成一条 markdown 推到钉钉群机器人（支持加签，零新增依赖），推送失败不影响调用方（`src/notify/`，详见 [docs/NOTIFICATIONS.md](docs/NOTIFICATIONS.md)）
- **数据质量闸门** — 入库前逐行校验 K 线合法性（OHLC 包络、非正价格），并按日对比横截面体检（涨跌离散度 / 成交额缺失 / 量能单位跳变 / 覆盖面），对应 `data-health` 命令与 `GET /api/data-health`（`src/data/quality.py`，详见 [docs/DATA_QUALITY.md](docs/DATA_QUALITY.md)）
- **Web 界面** — React + Vite + TypeScript 前端，基于 ECharts，共 12 个 Tab，红涨绿跌配色，含术语字典与方法论说明

## 🚀 快速开始

```bash
# 1. 安装依赖
uv sync --extra web

# 2. 运行 ETL，计算技术指标
make etl

# 3. 启动 Web 界面 (后端 :8001 + 前端 :3000，热更新)
make dev
# → 打开 http://localhost:3000
```

> 使用 **AI 选股** Tab 需在 `.env` 中配置 LLM（见 [LLM 配置](#llm-配置)）。未配置凭据时，其他 Tab 仍可正常使用。

## 🐳 Docker 部署

两种模式，按你的仓库布局选一种：

| 场景 | 文件 | 构建上下文 |
|---|---|---|
| monorepo（根目录有 `pyproject.toml` / `uv.lock` / `libs/`） | `docker-compose.yml` + `Dockerfile` | `../..` |
| **单独克隆本仓库** | `docker-compose.standalone.yml` + `Dockerfile.standalone` | `.`（本仓库根） |

```bash
# 单仓库部署（公开克隆即可用）
cp .env.example .env          # 不填也能起，只是没有 LLM 能力
# 把 stock_analysis.db / stock_klines.db 放进 ./data/
docker compose -f docker-compose.standalone.yml up -d --build
# → http://127.0.0.1:18001
```

两点必须知道：

- `data_tools/`（行情抓取/ETL）**不随公开仓库分发**，standalone 镜像里只有占位 README，
  因此没有「拉取最新数据」能力；缺少模块时相关端点返回"未就绪"，其余功能正常
- 默认 compose 是**本机私有部署**配置（免鉴权 + 开放更新入口）。要放到公网/反代后面，
  先按 `docker-compose.yml` 顶部的 ⚠️ 清单改掉 `WEB_CHAT_TOKEN`、`AGENT_CHAT_PUBLIC`、
  `SETTINGS_REMOTE_ALLOW`、`WEB_ENABLE_UPDATE` 四项，并保持 `127.0.0.1:` 端口绑定

## Web 界面

仪表盘共 12 个 Tab：

| Tab | 说明 |
|-----|------|
| 🤖 AI 选股 | 自然语言提问，对真实数据执行只读 Text2SQL，以图表 + 持仓诊断 + 追问的方式回答 |
| 📋 股票数据 | 浏览股票，按市场 / 日期筛选，查看多时间周期的 K 线详情 |
| 🔍 信号扫描 | 全市场信号扫描；内置 **自定义规则** 子页面，可按技术指标 + 资产字段组合筛选 |
| 📒 模拟仓 | 模拟交易：记录仓位、持仓诊断、止损 / 止盈提醒、交易历史 |
| 📈 市场分析 | 大盘择时 + 市场广度脉搏图 |
| 📊 策略回测 | 回测内置策略，查看资金曲线与风险指标 |
| 📦 组合分析 | 多策略组合回测、相关性矩阵、权重配置 |
| 🏭 行业轮动 | 行业强度排名与轮动信号 |
| 🧠 ML 模型 | LightGBM 排名、Isolation Forest 异常检测、K-Means 聚类、GARCH 波动率 |
| 📖 术语字典 | A 股 / 指标术语词典（含算法与口径分类），支持搜索 |
| 📐 方法论 | 各算法做什么 / 怎么算 / 近似口径 / 未建模项，内容源 `src/web/methodology.py`，接口 `/api/methodology` |
| ⚙️ 设置 | 运行时配置 LLM 模型（保存到 `data/llm_settings.json`） |

### LLM 配置

复制 `.env.example` 为 `.env` 并填写模型凭据：

```ini
WEB_PORT=8001
VITE_PORT=3000

LLM_BASE_URL=https://api.openai.com/v1
LLM_API_KEY=your-key
LLM_MODEL=gpt-4o-mini
```

配置优先级：运行时设置 Tab → 项目根 `.env`（已 gitignore，凭证不会进仓库）→ 环境变量。

### 安全机制

AI 智能体被限制为 **只读** 查询：

- 数据库以 `mode=ro` 只读方式打开
- SQL 经过只读白名单校验（拦截写操作、危险函数、多条语句、过大的 `LIMIT`）
- 结果最多返回 200 行

**线上 Demo 算力护栏（`DEMO_READONLY=1`）**：免费实例只有 0.1 vCPU，所有可被匿名重复触发的耗时接口都做了限制：

| 行为 | 接口 |
|---|---|
| 拒绝 `refresh=true` 强制刷新 | `/api/scan`、`/api/backtest`、`/api/portfolio`、`/api/sector`、`/api/market-timing`、`/api/ml/anomaly`、`/api/ml/cluster` |
| 直接禁用（403） | `/api/optimize`、`/api/ml/gbm/train`、`/api/asset/refresh` |
| 按来源 IP 滑动窗口限流（429） | `/api/scan` 6 次/分，`/api/backtest` 4 次/分，`/api/portfolio` 4 次/分 |

本地/私有部署不设该变量，全部护栏自动失效，能力不受影响。

## 项目结构

```
stock-analyzer/
├── data/                       # 数据目录
│   ├── stock_klines.db         # 原始日线 K 线数据 (源库)
│   ├── stock_analysis.db       # 分析数据库 (~700 万行，51 个指标) —— 本地正式全市场数据, 由 make etl 从 stock_klines.db 生成
│   ├── stock_analysis_demo.db  # 演示库 (12 只 DemoXX 占位股, 模拟行情) —— 线上 Render 通过 STOCK_ANALYSIS_DB_PATH 指向此库, 与本地正式库隔离
│   ├── asset_snapshot.db       # 全市场资产快照 (市值 / 估值)
│   ├── stock_info_cache.json   # 股票名称 ↔ 代码缓存
│   ├── cache/                  # 慢接口结果缓存 (14 天后自动清理)
│   ├── paper_portfolio.json    # 模拟交易持仓
│   └── llm_settings.json       # 运行时 LLM 配置覆盖 (设置 Tab)
├── frontend/                   # React + Vite + TS Web 界面
│   └── src/components/         # 12 个 Tab 面板
├── output/                     # 报告与图表
├── scripts/                    # 策略挖掘 / 参数扫描 / 演示数据脚本
├── src/                        # 源代码
│   ├── agent/                  # Text2SQL: llm、sqlsafety、schema、pipeline、portfolio
│   ├── data/                   # fetcher、stock_info、资产快照、sync_env
│   ├── etl/                    # ETL 数据管道
│   ├── ml/                     # LightGBM 排名、Isolation Forest、K-Means、GARCH
│   ├── scanner/                # signals、screener、monitor、accuracy
│   ├── strategy/               # backtest、timing、行业轮动、portfolio、risk
│   ├── web/                    # FastAPI、api_cache、paper_trading
│   └── main.py                 # CLI 入口
├── tests/                      # pytest 测试套件
├── Makefile                    # 常用任务 (make dev / etl …)
├── pyproject.toml
└── README.md
```

数据库 Schema（表结构）见 [docs/DATABASE_SCHEMA.md](docs/DATABASE_SCHEMA.md)；数据库本体不随仓库分发。ML 模型方法论见 [docs/ML_MODELS.md](docs/ML_MODELS.md)；试过但**未获证实**的方向见 [docs/negative-results.md](docs/negative-results.md)。

## CLI / Make 命令

```bash
make etl              # 增量 ETL (计算指标)
make scan             # 全市场信号扫描
make backtest / optimize / compare / sector / portfolio   # 策略相关
make paper-auto       # 策略驱动模拟仓自动交易: 信号 → 次日开盘成交, 自动止损/止盈
make ml-gbm           # LightGBM 横截面排名模型 (需 uv sync --extra ml)
make ml-walkforward   # 滚动样本外验证: 每 step 日重训 + 逐期 IC + bootstrap 显著性
make universe         # 重建 code_lifecycle(PIT 标的池) + 幸存者偏差口径
make ml-anomaly       # Isolation Forest 异常检测
make ml-cluster       # K-Means 聚类
make ml-garch CODE=600000   # GARCH(1,1) 单股波动率建模
make daily-update     # 每日增量更新 + ML 巡检(异常+聚类) + 钉钉推送
make daily-update-ml  # 每日更新 + LightGBM 全量训练(较重)
make notify           # 推送当日横截面摘要到钉钉 (需 DINGTALK_WEBHOOK / 可选 DINGTALK_SECRET)
make dev              # 后端 :8001 + 前端 :3000，热更新，Ctrl+C 同时停止
make web-build        # 构建前端到 src/web/static (由 FastAPI 托管)
make web-public       # 构建并在 0.0.0.0 提供服务
make check-coverage   # 校验当日覆盖 (源库 vs 前一交易日代码集)
make check-gaps       # 体检逐票历史空洞 (连续缺失 >=10 交易日)
make build-factors    # 构建比例复权因子表 (分红送转自建, 回测用)
make test             # 运行完整 pytest 测试套件
```

## 相关文章
- [51个指标 × 5000只股票：全市场技术扫描的工程实践](https://erishen.cn/stock_analyzer/)

## License

MIT（见 [LICENSE](LICENSE)）。第三方依赖的许可证见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。


MIT