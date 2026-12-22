"""操作审计：谁、何时、从哪里、做了什么、怎么批准的、结果如何。每行一个 JSON。

写两份：STATE_DIR/audit.jsonl（方便查看），以及 Linux 的系统日志（bot 只能追加，不能改；
查看：sudo journalctl -t synneu-bot-audit）。
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import sys
import time

from core.settings import PROFILE, STATE_DIR

log = logging.getLogger("bot.audit")
_sys = logging.getLogger("synneu-bot-audit")
_sys.propagate = False
if sys.platform == "linux" and os.path.exists("/dev/log"):
    try:
        _h = logging.handlers.SysLogHandler("/dev/log", facility=logging.handlers.SysLogHandler.LOG_AUTHPRIV)
        _h.ident = "synneu-bot-audit: "
        _sys.addHandler(_h)
        _sys.setLevel(logging.INFO)
    except OSError:
        log.warning("系统日志不可用，审计只写文件")


def record(who: str, via: str, action: str, decision: str, result: str = "") -> None:
    """decision：auto 直接执行 / confirmed 用户确认后执行 / cancelled 用户取消 / expired 超时或放弃 / refused 规则拒绝"""
    line = json.dumps({"time": time.strftime("%FT%T%z"), "bot": PROFILE, "who": who, "via": via, "decision": decision,
                       "action": action[:2000], "result": result[:300]}, ensure_ascii=False)
    if _sys.handlers:
        _sys.info(line)
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with (STATE_DIR / "audit.jsonl").open("a") as f:
            f.write(line + "\n")
    except OSError as e:
        log.error("审计日志写入失败：%s", e)
