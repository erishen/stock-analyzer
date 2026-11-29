# 推送（钉钉）

> 只支持钉钉自定义机器人。公开仓库自带一套**不依赖 `data_tools/`** 的实现，
> 配置全走环境变量，仓库里没有任何 webhook 或密钥。

## 配置

在 `apps/stock-analyzer/.env` 里加（`.env` 已被 gitignore）：

```bash
# 钉钉群 → 群设置 → 机器人 → 添加自定义机器人 → 复制 Webhook
DINGTALK_WEBHOOK=https://oapi.dingtalk.com/robot/send?access_token=xxxxxxxx

# 安全设置选「加签」时，把密钥也放进环境变量；选「自定义关键词」则不用填
DINGTALK_SECRET=SECxxxxxxxx
```

本机已有 `data_tools/notify.py` 的配置时无需改键名：`src/notify` 会先读
`DINGTALK_WEBHOOK`，没有就回退到 `STOCK_WEBHOOK_URL`（密钥同理回退 `STOCK_WEBHOOK_SECRET`）。

安全设置建议：**加签**，或**自定义关键词**里填 `A股`（本项目的消息标题固定以 `A股速览` 开头，关键词能一直命中）。
选 IP 白名单对家用宽带不友好，不推荐。

## 用法

```bash
# 只打印消息，不发送（推荐先跑这个确认口径）
python -m src.main notify --dry-run

# 真正推送
python -m src.main notify

# 指定条数 / 指定交易日 / 指定库
python -m src.main notify --top 5 --date 2026-11-27 --db data/stock_analysis.db
```

Make 快捷方式：`make notify`、`make notify-dry`。

## 定时任务

推送本身是幂等的（只读库 + 单条消息），交给 cron / launchd 触发即可。示例（交易日 15:45，本地时区）：

```bash
45 15 * * 1-5 cd /path/to/apps/stock-analyzer && DINGTALK_WEBHOOK=... DINGTALK_SECRET=... \
  ../../.venv/bin/python -m src.main notify >> /tmp/stock-notify.log 2>&1
```

## 消息内容与口径

一条 markdown 消息，三块：

| 区块 | 内容 | 口径 |
|---|---|---|
| 头部 | 交易日、覆盖只数、生成时间 | 分析库 `MAX(date)` |
| 市场宽度 | 上涨/下跌/平盘家数、中位涨跌幅、成交额合计 | 当日横截面；成交额按「元 → 亿元」 |
| 动量观察 | 前 N 只（默认 10） | 20 日动量 > 0 且站上 MA20 且 MACD 柱为正，按 20 日动量降序；不足 N 只时按动量补齐并在标题注明 |

末尾固定带一句「以上为本地行情数据整理，不构成投资建议」。

另有一条数据自检：全市场中位绝对涨跌幅超过 2.5%（A 股常态在 0.5%~1% 量级）时，
消息里会多一行 ⚠️ 提示，说明库里的数据可能没更新、口径错了或含模拟数据 ——
推送本身照发，但人能一眼看出这条不该当真。

推送路径上**只做一条 SQL**（`WHERE date = ?`，走 `idx_analysis_date`），实测 0.5 万只票约 5 秒（含 Python 启动），不跑扫描 / 评分 / 回测。

## 失败与限流

- 没配 `DINGTALK_WEBHOOK`：`notify` 自动退化为打印消息（等同 `--dry-run`），退出码 1。
- 网络异常、HTTP 非 200、`errcode != 0`：返回失败原因并记 warning，**不抛异常**，不会把定时任务打挂。
- `errcode=310000`（安全校验不通过）会提示检查加签密钥 / 关键词；`130101` 提示触发钉钉限流。
- 本地做了最小发送间隔 3 秒、单条 4000 字符截断（钉钉 markdown 上限约 5000）。
- 日志里的 webhook 一律脱敏成 `access_token=***`，不会把 token 写进日志文件。

## 与 `data_tools/` 的关系

本机 `data_tools/daily_update.py --notify` 里的推送走的是本地私有的 `data_tools/notify.py`（随 `data_tools/` 一起 gitignore）。`src/notify/` 是它的公开替代品：能力更窄（只有日报摘要 + 钉钉），但克隆即用、可测试、不引入新的第三方依赖（HTTP 走标准库 `urllib`）。

`src/web/notify_hook.py` 仍按文件路径懒加载 `data_tools/notify.py`，公开部署下找不到就静默降级，两者互不冲突。
