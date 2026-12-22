"""文字 bot ↔ 在 tmux 里运行的 Claude Code。

- claude_hook.py 把 claude 的事件写进 state/claude-events.jsonl，这里读取并交给文字 bot 发到聊天里；
- 读取 tmux 会话的屏幕、往会话里发文字或按键（选项数字、Esc）。

新建会话：scripts/claude_session.sh <名字> [目录]（默认目录 ~/claude-work/<名字>）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Awaitable, Callable

from core.settings import STATE_DIR

log = logging.getLogger("bot.claude")
EVENTS = STATE_DIR / "claude-events.jsonl"
NOTIFY_ROOM_FILE = STATE_DIR / "claude-notify-room"
TMUX = shutil.which("tmux") or os.path.expanduser("~/.local/bin/tmux")
DECOR_RE = re.compile(r"^[\s─╌━═│▔▁▎]*$")


def tmux(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([TMUX, *args], capture_output=True, text=True, timeout=5)


def sessions() -> list[str]:
    r = tmux("list-sessions", "-F", "#S")
    return r.stdout.split() if r.returncode == 0 else []


def capture(session: str, lines: int = 18) -> str:
    """会话屏幕的最后几行（去掉空行和分隔线）。"""
    r = tmux("capture-pane", "-p", "-J", "-t", session)
    rows = [ln.rstrip() for ln in r.stdout.splitlines() if ln.strip() and not DECOR_RE.match(ln)]
    return "\n".join(rows[-lines:])


PROMPT_RE = re.compile(r"Do you want|Would you like|needs your|\?\s*$")
HINT_RE = re.compile(r"(enter to (confirm|select)|esc to cancel|tab to amend|↑/↓ to navigate)", re.I)


def capture_prompt(session: str) -> str:
    """确认对话框：从当前这次操作（最后一个“⏺”行）截到菜单结束，去掉操作提示行。"""
    r = tmux("capture-pane", "-p", "-J", "-t", session)
    rows = [ln.rstrip() for ln in r.stdout.splitlines() if ln.strip() and not DECOR_RE.match(ln)]
    ask = max((i for i, ln in enumerate(rows) if PROMPT_RE.search(ln)), default=None)
    if ask is None:
        return capture(session)
    start = max((i for i, ln in enumerate(rows[:ask]) if ln.lstrip().startswith("⏺")), default=max(0, ask - 6))
    return "\n".join(ln for ln in rows[start:][:30] if not HINT_RE.search(ln))


def send_text(session: str, text: str) -> None:
    tmux("send-keys", "-t", session, "-l", text)
    tmux("send-keys", "-t", session, "Enter")


def send_key(session: str, key: str) -> None:
    tmux("send-keys", "-t", session, key)


def notify_room() -> str | None:
    if NOTIFY_ROOM_FILE.exists():
        return NOTIFY_ROOM_FILE.read_text().strip() or None
    return os.environ.get("CLAUDE_NOTIFY_ROOM") or None


def set_notify_room(room_id: str) -> None:
    if notify_room() != room_id:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        NOTIFY_ROOM_FILE.write_text(room_id)


def format_questions(questions) -> str:
    """AskUserQuestion 的问题和选项 → 文字。字段不确定时返回空串（改用屏幕内容）。"""
    out = []
    try:
        for q in questions or []:
            out.append(q.get("question") or q.get("header") or "")
            for i, opt in enumerate(q.get("options") or [], 1):
                label = opt.get("label") if isinstance(opt, dict) else str(opt)
                desc = opt.get("description") if isinstance(opt, dict) else ""
                out.append(f"  {i}. {label}" + (f"：{desc}" if desc else ""))
    except AttributeError:
        return ""
    return "\n".join(x for x in out if x)


async def watch(on_event: Callable[[dict], Awaitable[None]]) -> None:
    """持续读取事件文件新增的行（启动前的旧事件跳过）。"""
    pos = EVENTS.stat().st_size if EVENTS.exists() else 0
    while True:
        await asyncio.sleep(1)
        try:
            size = EVENTS.stat().st_size if EVENTS.exists() else 0
            if size < pos:
                pos = 0  # 文件被清空 / 轮转
            if size == pos:
                continue
            with EVENTS.open() as f:
                f.seek(pos)
                chunk = f.read()
                pos = f.tell()
            for line in chunk.splitlines():
                if line.strip():
                    try:
                        await on_event(json.loads(line))
                    except Exception:
                        log.exception("claude event failed: %s", line[:200])
        except OSError as e:
            log.warning("read %s: %s", EVENTS, e)
