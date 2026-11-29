"""本机推送能力 (目前只做钉钉群机器人)。

- :mod:`src.notify.dingtalk` —— webhook + 加签的发送层, 失败不抛异常;
- :mod:`src.notify.digest`   —— 从分析库最新交易日横截面拼一条 markdown 摘要。

公开仓库不含任何 webhook 配置, 全部走环境变量 (``DINGTALK_WEBHOOK`` / ``DINGTALK_SECRET``)。
"""

from .digest import Digest, build_digest
from .dingtalk import SendResult, configured, send_markdown

__all__ = ["Digest", "SendResult", "build_digest", "configured", "send_markdown"]
