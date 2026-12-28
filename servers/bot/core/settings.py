"""实例配置：profiles/<名字>.yaml + 环境变量（.env）。

一套代码按配置运行成不同的 bot。能不能操作本机只看 profile 里的 tools / brain / claude_code：
都没有就是只聊天的 bot，相关代码不会加载（它的容器镜像里也没有）。
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
import sys
from pathlib import Path

import yaml

from core.rules import MOUSE_FIRST

ROOT = Path(__file__).resolve().parent.parent
_VAR = re.compile(r"\$\{(\w+)(?::-([^}]*))?\}")


def load_env(path: Path) -> None:
    """读取 .env（不依赖 python-dotenv）。已存在的环境变量优先。"""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _expand(v):
    if isinstance(v, str):
        return _VAR.sub(lambda m: os.environ.get(m[1]) or m[2] or "", v)
    if isinstance(v, dict):
        return {k: _expand(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_expand(x) for x in v]
    return v


def _names(v) -> set[str]:
    """列表，或逗号分隔的字符串。"""
    items = v.split(",") if isinstance(v, str) else [y for x in (v or []) for y in str(x).split(",")]
    return {x.strip() for x in items if x.strip()}


KEYS = {"user", "display_name", "model", "vision_model", "system_prompt", "other_bots", "allowed_users", "brain", "tools", "confirm",
        "claude_code", "work_dir", "agents", "voice"}

if os.environ.get("BOT_PROFILE"):      # 同一台机器上的第二个 bot：自己的账号和目录写在 .env.<配置名>，其余沿用 .env
    load_env(ROOT / f".env.{os.environ['BOT_PROFILE']}")
load_env(ROOT / ".env")
PROFILE = os.environ.get("BOT_PROFILE", "")
if not PROFILE:
    raise SystemExit("没有设置 BOT_PROFILE（profiles/ 下的配置名，如 qwen、mac）")
_p = _expand(yaml.safe_load((ROOT / "profiles" / f"{PROFILE}.yaml").read_text()))
if _unknown := set(_p) - KEYS:
    raise SystemExit(f"profiles/{PROFILE}.yaml 有不认识的配置项：{'、'.join(sorted(_unknown))}")

HS = os.environ.get("HOMESERVER_URL", "http://127.0.0.1:50000").rstrip("/")
MX_USER: str = _p["user"]
MX_PASSWORD = os.environ.get("MATRIX_PASSWORD", "")
LOCALPART = MX_USER.split(":")[0].lstrip("@")
DISPLAY_NAME: str = _p.get("display_name") or LOCALPART
GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://127.0.0.1:50004/v1").rstrip("/")
GATEWAY_TOKEN = os.environ.get("GATEWAY_TOKEN", "")
LLM_MODEL: str = _p.get("model") or "chat-default"
VISION_MODEL: str = _p.get("vision_model") or ""
STATE_DIR = Path(os.path.expanduser(os.environ.get("STATE_DIR") or str(ROOT / "state")))
# 其他 AI 账号：它们的消息不触发回复，除非明确提到本 bot，避免 AI 之间无限对话
OTHER_BOTS = _names(_p.get("other_bots") or "qwen,claude,voice,mac,ubuntu,claude-code") - {LOCALPART}
SYSTEM_PROMPT: str = (_p.get("system_prompt") or "你是一个乐于助人的 AI 助手。").strip().replace("{name}", DISPLAY_NAME)

# ── 操作本机 ──
ALLOWED_USERS = _names(_p.get("allowed_users"))
TOOLS: list[str] = list(_p.get("tools") or [])
BRAIN: str = (_p.get("brain") or ("local" if TOOLS else "none")).lower()   # none | local（本地模型 + tools）| zeroclaw | claude（tmux 里的 Claude Code）
CLAUDE_CODE = str(_p.get("claude_code") or "").lower() in ("1", "true", "yes", "on")
CONFIRM_MODE: str = _p.get("confirm") or "risky"                            # risky | always | never
WORK_DIR = os.path.expanduser(_p.get("work_dir") or "~")
AGENTS: dict = _p.get("agents") or {}   # 提供给网关的 agent：{host: 网关里登记的主机名, offer: [local | zeroclaw | claude]}
VOICE: dict = {k: v.replace("{name}", DISPLAY_NAME) for k, v in (_p.get("voice") or {}).items()}     # 接听通话：{agent_name: rtc-auth 派发用的名字, greeting: 接通后说的第一句话}
if {"macos", "desktop"} & set(TOOLS):
    SYSTEM_PROMPT += "\n\n" + MOUSE_FIRST
OPERATOR = bool(AGENTS or TOOLS or CLAUDE_CODE or BRAIN != "none")

if BRAIN not in ("none", "local", "zeroclaw", "claude"):
    raise SystemExit(f"brain 只能是 none / local / zeroclaw / claude，现在是 {BRAIN}")
if CONFIRM_MODE not in ("risky", "always", "never"):
    raise SystemExit(f"confirm 只能是 risky / always / never，现在是 {CONFIRM_MODE}")
if OPERATOR and not ALLOWED_USERS:
    raise SystemExit(f"{PROFILE} 能操作本机，但没有设置允许的账号（allowed_users）：拒绝启动")

if OPERATOR and sys.platform == "linux":
    # 能执行命令的 bot：同一用户的其他进程（包括它自己执行的命令）不能从 /proc 读到它的环境变量和内存
    ctypes.CDLL(None).prctl(4, 0)  # PR_SET_DUMPABLE

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
