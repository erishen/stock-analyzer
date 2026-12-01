.PHONY: help install deps sync-env fetch fetch-sample etl scan visualize analyze accuracy score monitor trade-report export market-timing compare sector sector-validate portfolio portfolio-sharpe web dev web-dev web-build web-public backtest backtest-momentum backtest-reversion backtest-trend backtest-multifactor backtest-optimized backtest-viz backtest-full backtest-benchmark optimize optimize-momentum optimize-reversion db-optimize stats test test-cov lint format clean privacycheck docker-build docker-up docker-down docker-logs docker-restart docker-ps daily-update daily-update-ml daily-update-backfill backfill-etl data-refresh data-refresh-backfill push-report push-paper check-stale check-coverage check-gaps fill-gaps build-factors market-summary ml-gbm ml-walkforward ml-anomaly ml-cluster ml-garch universe notify notify-dry

help:
	@echo "Stock Analyzer - 股票数据分析工具"
	@echo ""
	@echo "使用方法: make [命令]"
	@echo ""
	@echo "命令:"
	@echo "  install     安装依赖"
	@echo "  deps        同步依赖"
	@echo "  fetch       获取股票 K 线数据 (全市场, 同时自动刷新资产快照)"
	@echo "  fetch-sample 获取样本数据 (10只股票)"
	@echo "  fetch-codes 获取指定股票数据"
	@echo "  asset-snapshot 拉取并更新全市场资产快照 (市值/股本/估值)"
	@echo "  sync-env    从外部项目同步环境变量"
	@echo "  refresh-names 刷新股票名称缓存"
	@echo "  etl         运行 ETL 数据管道"
	@echo "  scan        全市场信号扫描"
	@echo "  monitor     市场实时监控"
	@echo "  visualize   生成可视化图表"
	@echo "  analyze     运行股票分析"
	@echo "  accuracy    信号准确率分析"
	@echo "  score       选股评分排名"
	@echo "  trade-report  交易报告生成"
	@echo "  export      数据导出 (CSV/JSON)"
	@echo "  market-timing   大盘择时分析"
	@echo "  compare     策略对比"
	@echo "  sector      行业轮动分析"
	@echo "  sector-validate  行业轮动验证"
	@echo "  portfolio   多策略组合回测"
	@echo "  portfolio-sharpe  夏普加权组合回测"
	@echo "  web         启动 Web 界面 (生产模式)"
	@echo "  dev         开发模式: 后端 + 前端 Vite 热更新 (Ctrl+C 一键停止)"
	@echo "  web-dev     启动 Web 界面 (开发模式，热更新)"
	@echo "  web-build   构建 React 前端"
	@echo "  web-public  启动 Web 界面 (公开访问)"
	@echo "  docker-build    构建 Docker 镜像"
	@echo "  docker-up       启动容器 (数据与宿主共享, 端口 18001; 可用 PORT=xxx 覆盖)"
	@echo "  docker-down     停止并移除容器"
	@echo "  docker-logs     实时查看容器日志"
	@echo "  docker-restart  重启容器"
	@echo "  docker-ps       查看容器状态"
	@echo "  daily-update    每日增量更新 (含 ML 巡检与钉钉推送; 补数用 daily-update-backfill)"
	@echo "  daily-update-ml 每日增量更新 + LightGBM 全量训练 (较重, 数分钟)"
	@echo "  daily-update-backfill  补数更新 (所有落后股票, 含钉钉推送)"
	@echo "  backfill-etl    宿主补算指标缺口 (klines 有数据但 analysis 未算的股票)"
	@echo "  data-refresh    一键刷新: 宿主更新 + 重启容器 (容器长驻进程缓存旧数据, 须重启才能读到最新)"
	@echo "  notify          推送当日横截面摘要到钉钉 (需 DINGTALK_WEBHOOK)"
	@echo "  notify-dry      只打印当日摘要, 不发送"
	@echo "  push-report     推送最新更新报告到钉钉群"
	@echo "  push-paper      推送最新模拟仓自动交易摘要到钉钉群"
	@echo "  check-coverage  当日覆盖校验+缺口补拉 (源端晚发布当日 bar 时会缺 4% 而不报错)"
	@echo "  check-gaps      逐票历史空洞体检 (某只票中间成片缺交易日, 单日校验看不出来)"
	@echo "  fill-gaps       体检并补拉历史空洞, 补到的票全量重跑 ETL"
	@echo "  build-factors   构建比例复权因子表 (原始价+分红送转, 源端 qfq 不能用)"
	@echo "  market-summary  全量重建大盘汇总表 market_daily (ETL 每日自动增量维护)"
	@echo "  backtest    策略回测 (默认)"
	@echo "  backtest-momentum   动量策略回测"
	@echo "  backtest-reversion  均值回归策略回测"
	@echo "  backtest-trend      趋势跟踪策略回测"
	@echo "  backtest-multifactor 多因子策略回测"
	@echo "  backtest-optimized  优化参数回测"
	@echo "  backtest-viz        回测结果可视化"
	@echo "  backtest-full       回测+可视化"
	@echo "  backtest-benchmark  回测+基准对比"
	@echo "  optimize            策略参数优化"
	@echo "  optimize-momentum   动量策略参数优化"
	@echo "  optimize-reversion  均值回归策略参数优化"
	@echo "  db-optimize         数据库性能优化"
	@echo "  stats       显示数据统计"
	@echo "  test        运行测试"
	@echo "  test-cov    运行测试并生成覆盖率报告"
	@echo "  lint        运行代码检查"
	@echo "  format      格式化代码"
	@echo "  clean       清理缓存文件"
	@echo "  ml-gbm      LightGBM 横截面排名模型 (选股排序, 需 uv sync --extra ml)"
	@echo "  ml-walkforward  滚动样本外验证 (逐期 IC + bootstrap 显著性)"
	@echo "  ml-anomaly  Isolation Forest 异常检测"
	@echo "  ml-cluster  K-Means 聚类"
	@echo "  ml-garch    GARCH(1,1) 波动率建模"
	@echo "  universe    PIT 标的池重建 + 幸存者偏差口径"

install:
	uv sync --extra dev --extra web

deps:
	uv sync

fetch:
	@echo "获取全市场股票 K 线数据..."
	@echo "警告: 这将需要较长时间 (约 5000+ 只股票)"
	uv run python -m src.main fetch

fetch-sample:
	@echo "获取样本数据 (10只股票)..."
	uv run python -m src.main fetch --limit 10

fetch-codes:
	@read -p "输入股票代码(逗号分隔): " codes; \
	uv run python -m src.main fetch --codes $$codes

asset-snapshot:
	@echo "拉取全市场资产快照 (市值/股本/估值)..."
	@echo "用法: make asset-snapshot   (东财优先, 限流自动回退腾讯)"
	@echo "      make asset-snapshot SOURCE=tencent   (强制腾讯源)"
	@echo "      make asset-snapshot SOURCE=eastmoney (强制东财源)"
	@if [ -n "$(SOURCE)" ]; then \
		uv run python -m src.main asset-snapshot --source $(SOURCE); \
	else \
		uv run python -m src.main asset-snapshot; \
	fi

sync-env:
	@echo "使用方法:"
	@echo "  make sync-env SOURCE=/path/to/.env"
	@echo "  或设置环境变量: export SYNC_ENV_SOURCE=/path/to/.env"
	@if [ -n "$(SOURCE)" ]; then \
		uv run python -m src.main sync-env --source $(SOURCE); \
	else \
		uv run python -m src.main sync-env; \
	fi

refresh-names:
	uv run python -m src.main refresh-names

etl:
	uv run python -m src.main etl

daily-update:
	@echo "每日增量更新: 活跃股票增量拉取 -> 增量 ETL -> 信号扫描 -> ML 巡检(异常+聚类) -> 钉钉推送"
	uv run python data_tools/daily_update.py --notify --ml

daily-update-ml:
	@echo "每日增量更新 + 全量 ML: 在上面的基础上加跑 LightGBM 全量训练(较重, 数分钟)"
	uv run python data_tools/daily_update.py --notify --ml --ml-gbm

daily-update-backfill:
	@echo "补数更新: 所有落后股票 -> 增量 ETL -> 信号扫描 -> 钉钉推送"
	uv run python data_tools/daily_update.py --backfill --notify

backfill-etl:
	@echo "宿主补算指标缺口: klines 有数据但 analysis 未算的股票 (macOS Docker 下容器内 ETL 不稳定, 统一宿主执行)"
	uv run python data_tools/backfill_etl_today.py

data-refresh: daily-update
	@echo "✅ 宿主更新完成"
data-refresh-backfill: daily-update-backfill
	@echo "✅ 宿主补数更新完成"


notify:
	@echo "推送当日横截面摘要到钉钉 (需 DINGTALK_WEBHOOK; 公开版不依赖 data_tools/)"
	uv run python -m src.main notify

notify-dry:
	@echo "只打印当日摘要, 不发送"
	uv run python -m src.main notify --dry-run

push-report:
	@echo "推送最新 daily_update 报告到钉钉群"
	uv run python data_tools/push_report.py

push-paper:
	@echo "推送最新模拟仓自动交易摘要到钉钉群"
	uv run python data_tools/push_paper.py

check-stale:
	@echo "定时更新健康自检: 报告停更 >3 天推钉钉告警 (--days 可调)"
	uv run python data_tools/check_stale.py

check-coverage:
	@echo "当日覆盖校验: 对比前一交易日的代码集, 缺的补拉并增量重跑 ETL (--dry-run 只看缺口)"
	uv run python data_tools/coverage_guard.py

check-gaps:
	@echo "逐票历史空洞体检: 以全市场日历为基准, 找连续缺失 >=10 个交易日的票 (--min-run 可调)"
	uv run python data_tools/coverage_guard.py --gaps

fill-gaps:
	@echo "历史空洞补拉: 对体检命中的票整段重拉原始价并全量重跑 ETL (--dry-run 只看)"
	uv run python data_tools/coverage_guard.py --fill-gaps

build-factors:
	@echo "比例复权因子: 从分红送转事件自建 data/stock_adjust_factors.db (长周期回测用)"
	uv run python scripts/build_adjust_factors.py

market-summary:
	@echo "大盘汇总: 全量重建 stock_analysis 里的 market_daily (约 90s, 日常由 ETL 增量维护)"
	uv run python -c "import sys; sys.path.insert(0, 'src'); from data.market_summary import refresh_market_summary; print('rows', refresh_market_summary('data/stock_analysis.db'))"

etl-codes:
	@read -p "输入股票代码(逗号分隔): " codes; \
	uv run python -m src.main etl --codes $$codes

scan:
	uv run python -m src.main scan --output output/reports/scan_result.json

scan-type:
	@read -p "输入信号类型: " signal_type; \
	uv run python -m src.main scan --type "$$signal_type" --output output/reports/scan_result.json

visualize:
	uv run python -m src.main visualize

analyze:
	uv run python -m src.main analyze

accuracy:
	uv run python -m src.main accuracy --output output/reports/accuracy_report.json

accuracy-10:
	uv run python -m src.main accuracy --holding-days 10 --output output/reports/accuracy_report_10d.json

score:
	uv run python -m src.main score --output output/reports/scoring_report.json

score-100:
	uv run python -m src.main score --top-n 100 --output output/reports/scoring_report_100.json

backtest:
	uv run python -m src.main backtest --output output/reports/backtest_report.json

backtest-momentum:
	uv run python -m src.main backtest --strategy momentum --lookback 20 --holding 5 --min-momentum 0.02 --max-momentum 0.5 --max-volatility 0.08 --min-price 3.0 --output output/reports/backtest_momentum.json

backtest-reversion:
	uv run python -m src.main backtest --strategy mean_reversion --holding 5 --min-price 3.0 --output output/reports/backtest_reversion.json

backtest-trend:
	uv run python -m src.main backtest --strategy trend_following --holding 5 --min-price 3.0 --output output/reports/backtest_trend.json

backtest-multifactor:
	uv run python -m src.main backtest --strategy multi_factor --holding 5 --min-price 3.0 --output output/reports/backtest_multifactor.json

backtest-optimized:
	uv run python -m src.main backtest --strategy momentum --lookback 10 --holding 3 --min-momentum 0.05 --max-momentum 0.3 --max-volatility 0.06 --min-price 5.0 --output output/reports/backtest_optimized.json

backtest-viz:
	uv run python -m src.main backtest-viz

backtest-full: backtest backtest-viz
	@echo "✅ 回测完成并生成可视化图表"

optimize:
	uv run python -m src.main optimize --output output/reports/optimization_report.json

optimize-momentum:
	uv run python -m src.main optimize --strategy momentum --output output/reports/optimization_momentum.json

optimize-reversion:
	uv run python -m src.main optimize --strategy mean_reversion --output output/reports/optimization_reversion.json

db-optimize:
	uv run python -m src.main db-optimize

backtest-benchmark:
	uv run python -m src.main backtest --strategy mean_reversion --holding 9 --benchmark

monitor:
	uv run python -m src.main monitor --output output/reports/market_monitor.json

trade-report:
	uv run python -m src.main trade-report --strategy mean_reversion --holding 9 --output output/reports/trade_report.json

export:
	uv run python -m src.main export --type trades --format csv --output-dir output/exports

market-timing:
	uv run python -m src.main market-timing

compare:
	uv run python -m src.main compare --holding 5 --output output/reports/strategy_comparison.json

sector:
	uv run python -m src.main sector --output output/reports/sector_rotation.json

sector-validate:
	uv run python -m src.main sector --validate

portfolio:
	uv run python -m src.main portfolio --holding 5 --output output/reports/portfolio_result.json

portfolio-sharpe:
	uv run python -m src.main portfolio --weight-method sharpe --holding 5 --output output/reports/portfolio_sharpe.json

portfolio-risk-parity:
	uv run python -m src.main portfolio --weight-method risk_parity --holding 5 --output output/reports/portfolio_risk_parity.json

paper-auto:
	@echo "模拟仓自动交易: 策略信号 -> 次日开盘建仓 -> 止损/止盈/到期平仓"
	uv run python -m src.main paper-auto

paper-auto-dry:
	@echo "模拟仓自动交易 (dry-run, 不落盘)"
	uv run python -m src.main paper-auto --dry-run

web:
	uv sync --extra web
	cd frontend && pnpm install && pnpm run build
	uv run python -m src.main web

dev:
	@backend_port=$$(grep -E '^WEB_PORT=' .env 2>/dev/null | cut -d= -f2 | tr -d ' '); \
	backend_port=$${backend_port:-8001}; \
	frontend_port=$$(grep -E '^VITE_PORT=' .env 2>/dev/null | cut -d= -f2 | tr -d ' '); \
	frontend_port=$${frontend_port:-3000}; \
	echo "开发模式: 后端 http://127.0.0.1:$$backend_port + 前端 http://localhost:$$frontend_port (热更新)"; \
	echo "Ctrl+C 一次性停止前后端"; \
	for port in $$backend_port $$frontend_port; do \
		pids=$$(lsof -ti :$$port 2>/dev/null); \
		if [ -n "$$pids" ]; then \
			echo "清理端口 $$port 上的残留进程 (PID: $$pids)"; \
			echo "$$pids" | xargs kill 2>/dev/null || true; \
		fi; \
	done; \
	sleep 1
	@uv sync --extra web >/dev/null 2>&1 || uv sync --extra web
	@cd frontend && (pnpm install --silent 2>/dev/null || pnpm install)
	@backend_port=$$(grep -E '^WEB_PORT=' .env 2>/dev/null | cut -d= -f2 | tr -d ' '); \
	backend_port=$${backend_port:-8001}; \
	trap 'echo ""; echo "🛑 正在停止服务..."; bp=$$(grep -E "^WEB_PORT=" .env 2>/dev/null | cut -d= -f2 | tr -d " "); bp=$${bp:-8001}; fp=$$(grep -E "^VITE_PORT=" .env 2>/dev/null | cut -d= -f2 | tr -d " "); fp=$${fp:-3000}; for p in $$bp $$fp; do pids=$$(lsof -ti :$$p 2>/dev/null); if [ -n "$$pids" ]; then echo "清理端口 $$p (PID: $$pids)"; echo "$$pids" | xargs kill 2>/dev/null || true; fi; done; sleep 1; for p in $$bp $$fp; do pids=$$(lsof -ti :$$p 2>/dev/null); if [ -n "$$pids" ]; then echo "强制清理端口 $$p"; echo "$$pids" | xargs kill -9 2>/dev/null || true; fi; done' INT TERM EXIT; \
	echo "🚀 启动后端..."; \
	uv run python -m src.main web & \
	BACKEND_PID=$$!; \
	echo "⏳ 等待后端就绪 (http://127.0.0.1:$$backend_port)"; \
	ready=0; \
	for i in $$(seq 1 60); do \
		if curl -sf -m 3 -o /dev/null "http://127.0.0.1:$$backend_port/docs"; then ready=1; break; fi; \
		if ! kill -0 $$BACKEND_PID 2>/dev/null; then echo "❌ 后端启动失败"; break; fi; \
		sleep 1; \
	done; \
	if [ $$ready -eq 1 ]; then \
		echo "✅ 后端就绪, 启动前端..."; \
		cd frontend && pnpm run dev & \
		FRONTEND_PID=$$!; \
	else \
		echo "❌ 后端未就绪, 不启动前端"; \
		exit 1; \
	fi; \
	wait

web-dev:
	uv sync --extra web
	cd frontend && pnpm install && pnpm run dev &

web-build:
	cd frontend && pnpm install && pnpm run build

web-public:
	uv sync --extra web
	cd frontend && pnpm install && pnpm run build
	uv run python -m src.main web --host 0.0.0.0

# ---------- Docker（数据目录 data/ 与宿主共享） ----------

docker-build:
	docker compose build

docker-up:
	@STOCK_ANALYZER_PORT=$(PORT) docker compose up -d --build
	@echo "✅ 容器已启动: http://localhost:$${STOCK_ANALYZER_PORT:-18001} (数据目录 data/ 与宿主共享)"

docker-down:
	docker compose down

docker-logs:
	docker compose logs -f

docker-restart:
	docker compose restart

docker-ps:
	docker compose ps

stats:
	uv run python -m src.main stats

# ---------- ML 模型 (uv sync --extra ml) ----------

ml-gbm:
	uv sync --extra ml
	uv run python -m src.main ml-gbm --output output/reports/ml_gbm_report.json

ml-walkforward:
	uv sync --extra ml
	uv run python -m src.main ml-walkforward --output output/reports/ml_walkforward_report.json

ml-anomaly:
	uv sync --extra ml
	uv run python -m src.main ml-anomaly --output output/reports/ml_anomaly_report.json

ml-cluster:
	uv sync --extra ml
	uv run python -m src.main ml-cluster --output output/reports/ml_cluster_report.json

universe:
	uv run python -m src.main universe

ml-garch:
	uv sync --extra ml
	uv run python -m src.main ml-garch --code $(CODE) --output output/reports/ml_garch_$(CODE).json

test: privacycheck
	uv run pytest tests/ -v

# Byte-level privacy guard: HEAD blobs + staged index + dirty worktree files.
# Runs first in `test` so a leak cannot slip in beside a green test suite.
privacycheck:
	python3 scripts/check-repo-privacy.py

test-cov:
	uv run pytest tests/ -v --cov=src --cov-report=term-missing

lint:
	uv run ruff check src/ tests/

format:
	uv run ruff format src/ tests/

clean:
	find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name ".pytest_cache" -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name ".ruff_cache" -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete 2>/dev/null || true
	rm -rf .coverage htmlcov/ 2>/dev/null || true

all: install etl scan visualize
	@echo "✅ 全部完成！"
