"""钉钉群机器人推送 (自定义机器人 Webhook + 可选加签)。

只走一条路: 自定义机器人 Webhook。不加签时 URL 形如
``https://oapi.dingtalk.com/robot/send?access_token=xxx``;
开启「加签」后需要在 URL 上追加 ``timestamp`` 与 ``sign``。

安全与边界:
- webhook / secret 只从环境变量读 (``DINGTALK_WEBHOOK`` / ``DINGTALK_SECRET``),
  任何时候都不落盘、不进仓库; 日志与错误信息里的 ``access_token`` 一律脱敏。
- 推送失败只返回 ``SendResult(ok=False, ...)``, 不抛异常 —— 定时任务里推送挂了
  不应该影响主流程。
- 钉钉自定义机器人限 20 条/分钟, 这里做最小发送间隔与单条长度截断, 避免被限流。

仅本机 / 自建部署使用, 公开仓库不附带任何 webhook 配置。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

WEBHOOK_ENV = "DINGTALK_WEBHOOK"
SECRET_ENV = "DINGTALK_SECRET"
# 兼容本机已有配置 (data_tools/notify.py 用的键名): 新键优先, 老键兜底
LEGACY_WEBHOOK_ENV = "STOCK_WEBHOOK_URL"
LEGACY_SECRET_ENV = "STOCK_WEBHOOK_SECRET"

# 钉钉 markdown 单条上限约 5000 字符, 留点余量
MAX_CHARS = 4000
# 单条消息最小间隔 (秒), 远低于 20 条/分钟的限制但足以拦住循环误发
MIN_INTERVAL_SECONDS = 3.0
DEFAULT_TIMEOUT = 8.0

_last_send_at: float = 0.0
_send_count = 0


@dataclass
class SendResult:
    """一次推送的结果; ``ok=False`` 时 ``detail`` 说明原因。"""

    ok: bool
    detail: str = ""
    errcode: int | None = None

    def __bool__(self) -> bool:
        return self.ok


def _env(primary: str, legacy: str) -> str:
    return (os.getenv(primary) or os.getenv(legacy) or "").strip()


def webhook() -> str:
    """webhook 地址: DINGTALK_WEBHOOK 优先, 回退到本机已有的 STOCK_WEBHOOK_URL。"""
    return _env(WEBHOOK_ENV, LEGACY_WEBHOOK_ENV)


def secret() -> str:
    return _env(SECRET_ENV, LEGACY_SECRET_ENV)


def configured() -> bool:
    """是否配置了 webhook (未配置时调用方应跳过拼消息与发送)。"""
    return bool(webhook())


def sign(secret_key: str, timestamp_ms: int) -> str:
    """钉钉加签: base64(HMAC-SHA256(key=secret, msg=f"{timestamp}\\n{secret}"))。"""
    string_to_sign = f"{timestamp_ms}\n{secret_key}".encode()
    digest = hmac.new(secret_key.encode(), string_to_sign, hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def build_url(url: str, secret_key: str | None = None, timestamp_ms: int | None = None) -> str:
    """在 webhook 上追加加签参数 (未配 secret 时原样返回)。"""
    if not secret_key:
        return url
    ts = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000)
    params = {"timestamp": str(ts), "sign": sign(secret_key, ts)}
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{urllib.parse.urlencode(params)}"


def redact(url: str) -> str:
    """脱敏 webhook: token/sign/timestamp 一律打码, 可用于日志。"""
    parts = urllib.parse.urlsplit(url)
    if not parts.query:
        return url
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    masked = "&".join(
        f"{k}=***" if k in {"access_token", "sign", "timestamp", "secret"} else f"{k}={v}" for k, v in query
    )
    return urllib.parse.urlunsplit(parts._replace(query=masked))


def _post_json(url: str, payload: dict[str, Any], timeout: float) -> tuple[int, str]:
    """POST JSON, 返回 (HTTP 状态码, 响应文本)。测试通过替换本函数注入假网络。"""
    body = json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", "replace")


def truncate(text: str, limit: int = MAX_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 12].rstrip() + "\n\n…(已截断)"


def send_markdown(
    title: str,
    text: str,
    *,
    url: str | None = None,
    secret_key: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    force: bool = False,
) -> SendResult:
    """推送一条 markdown 消息。

    Args:
        title: 消息标题 (钉钉会话列表里展示)。
        text: markdown 正文, 超长自动截断。
        url: webhook; 默认取环境变量 ``DINGTALK_WEBHOOK``。
        secret_key: 加签密钥; 默认取 ``DINGTALK_SECRET``。
        timeout: 请求超时秒数。
        force: 跳过最小发送间隔 (测试或手工重发时使用)。
    """
    global _last_send_at, _send_count

    if not text.startswith("【内容·投资】"):
        text = "【内容·投资】\n" + text

    hook = (url or webhook()).strip()
    if not hook:
        return SendResult(False, f"未配置 {WEBHOOK_ENV} (或 {LEGACY_WEBHOOK_ENV})")

    key = secret_key if secret_key is not None else secret()
    now = time.monotonic()
    if not force and _send_count and now - _last_send_at < MIN_INTERVAL_SECONDS:
        return SendResult(False, f"发送过于频繁 (最小间隔 {MIN_INTERVAL_SECONDS:.0f}s)")

    target = build_url(hook, key)
    payload = {
        "msgtype": "markdown",
        "markdown": {"title": title, "text": truncate(text)},
        "at": {"isAtAll": False},
    }

    try:
        status, raw = _post_json(target, payload, timeout)
    except Exception as e:  # 网络异常一律降级为失败结果
        logger.warning("钉钉推送异常 (%s): %s", redact(target), type(e).__name__)
        return SendResult(False, f"网络异常: {type(e).__name__}")

    _last_send_at = time.monotonic()
    _send_count += 1

    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        return SendResult(False, f"响应不是 JSON (HTTP {status})")

    errcode = body.get("errcode")
    errmsg = str(body.get("errmsg") or "")
    if status == 200 and errcode == 0:
        return SendResult(True, "ok", 0)

    # 钉钉常见错误: 310000 (关键词/加签校验失败), 130101 (发送过快)
    hint = ""
    if errcode == 310000:
        hint = " (安全检查未通过: 检查加签密钥或安全设置的关键词)"
    elif errcode == 130101:
        hint = " (触发钉钉限流, 稍后重试)"
    return SendResult(False, f"HTTP {status} errcode={errcode} {errmsg}{hint}".strip(), errcode)


def reset_throttle() -> None:
    """清空发送节流状态 (测试用)。"""
    global _last_send_at, _send_count
    _last_send_at = 0.0
    _send_count = 0
