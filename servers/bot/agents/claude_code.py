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
from typing import AsyncIterator, Awaitable, Callable

from core.settings import ROOT

log = logging.getLogger("bot.claude")
EVENTS = ROOT / "state" / "claude-events.jsonl"     # 和 claude_hook.py 一致，几个 bot 共用
SESSION = os.environ.get("CLAUDE_CLI_SESSION") or "claude-cli"      # 常驻会话（scripts/claude_cli_keeper.sh）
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


# ── 直接和一个会话对话（claude_chat.py、voice/claude_voice.py） ──

RULE_RE = re.compile(r"^\s*─{20,}")


def _screen(session: str) -> list[str] | None:
    r = tmux("capture-pane", "-p", "-J", "-t", f"={session}:")
    return [ln.rstrip() for ln in r.stdout.splitlines() if ln.strip()] if r.returncode == 0 else None


def parse_state(rows: list[str]) -> str:
    """working 正在做 / ready 可以输入 / dialog 其他（在提问、要确认、开着菜单、还没启动好）：这时发文字加回车会选中默认项。"""
    rules = [i for i, ln in enumerate(rows) if RULE_RE.match(ln)]
    if len(rules) < 2 or not rows[rules[-2] + 1].lstrip().startswith("❯"):   # 输入框夹在最后两条横线中间
        return "dialog"
    return "working" if any("esc to interrupt" in ln for ln in rows[rules[-1] + 1:]) else "ready"


def state(session: str) -> str:
    rows = _screen(session)
    return "none" if rows is None else parse_state(rows)


def parse_dialog(rows: list[str]) -> str:
    rules = [i for i, ln in enumerate(rows) if RULE_RE.match(ln)]
    body = rows[rules[-1] + 1:] if rules else rows
    return "\n".join(ln for ln in body[-40:] if not HINT_RE.search(ln) and not DECOR_RE.match(ln))


def dialog(session: str) -> str:
    return parse_dialog(_screen(session) or [])


def is_permission(dialog: str) -> bool:
    """第一项是 Yes 的确认框（提问和其他菜单不算）。"""
    return bool(re.search(r"^[\s❯]*1\.\s*Yes\b", dialog, re.M))


async def submit(session: str, text: str) -> str:
    """把一段话（可以多行）交给 claude。返回发送前的状态；是 dialog / none 时没有发送。"""
    st = await asyncio.to_thread(state, session)
    if st in ("dialog", "none"):
        return st

    def paste() -> None:
        # 用粘贴而不是逐键输入：换行不会被当成回车。去掉控制字符，免得提前结束粘贴、变成按键
        clean = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text.replace("\r\n", "\n"))
        buf = f"bot-{os.getpid()}"
        subprocess.run([TMUX, "load-buffer", "-b", buf, "-"], input=clean, text=True, timeout=5, check=True)
        subprocess.run([TMUX, "paste-buffer", "-p", "-d", "-b", buf, "-t", f"={session}:"], timeout=5, check=True)
    await asyncio.to_thread(paste)
    await asyncio.sleep(0.5)
    await asyncio.to_thread(send_key, f"={session}:", "Enter")
    return st


async def follow(session: str, events: asyncio.Queue) -> AsyncIterator[tuple[str, str]]:
    """跟着这一轮直到结束：("dialog", 内容) 可以有多次；最后是 ("done", 回答)、("idle", 屏幕) 或 ("gone", "")。

    idle：回到了输入状态却没有 Stop 事件（被中断、出错，或 /clear 这类不产生回答的命令）。
    """
    quiet, seen, told = 0, "", ""
    while True:
        try:
            e = await asyncio.wait_for(events.get(), 1)
            if e["event"] == "Stop":
                yield "done", (e.get("last") or "").strip()
                return
        except asyncio.TimeoutError:
            pass
        rows = await asyncio.to_thread(_screen, session)
        if rows is None:
            yield "gone", ""
            return
        st = parse_state(rows)
        quiet = quiet + 1 if st == "ready" else 0
        if quiet >= 6:
            yield "idle", await asyncio.to_thread(capture, session, 12)
            return
        if st != "dialog":
            seen = told = ""
        elif (text := parse_dialog(rows)) != seen:
            seen = text                  # 等界面画完
        elif text != told:
            told = text
            yield "dialog", text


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
