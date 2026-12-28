"""brain: claude：聊天内容直接送进常驻的 Claude Code 会话（tmux），它的回答、提问和确认发回聊天。

不经过其他模型。和终端、手机 Claude App（Remote Control）里是同一个对话，在那边说的，回答也会发到这里。
由 core/bot.py 调用，进来的消息都已确认来自允许的账号。
"""
from __future__ import annotations

import asyncio
import logging
import re

from agents import claude_code
from agents.claude_code import SESSION
from agents.notify import forget_notify_room, notify_room, set_notify_room
from agents.zeroclaw_bridge import STOP_RE
from core.bot import mx
from policy import audit

log = logging.getLogger("bot.claude")
KEY_RE = re.compile(r"^\s*([1-9]|esc)\s*[。.]?\s*$", re.I)
CHOOSE = "回复数字选择（如「1」），「esc」取消。"
MAX_LEN = 15000

events: asyncio.Queue = asyncio.Queue()
turn: asyncio.Task | None = None
watcher: asyncio.Task | None = None
stopped = False      # 这一轮是用户自己中断的
sending = asyncio.Lock()


async def post(text: str, notice: bool = False) -> None:
    if room := notify_room():
        await mx.send_text(room, text[:MAX_LEN] + ("…（太长，后面省略）" if len(text) > MAX_LEN else ""), notice=notice)


async def answer(text: str) -> None:
    await post(text or "（做完了，没有文字回答）", notice=not text)


async def _typing() -> None:
    while room := notify_room():
        await mx.typing(room, True)
        await asyncio.sleep(40)


async def _turn() -> None:
    typing = asyncio.create_task(_typing())
    try:
        async for kind, text in claude_code.follow(SESSION, events):
            if kind == "dialog":
                await post(f"🔔 Claude 在等你回应：\n\n{text}\n\n{CHOOSE}", notice=True)
            elif kind == "done":
                await answer(text)
            elif kind == "gone":
                await post("⚠️ Claude Code 退出了，30 秒左右会自动重新打开（新的对话）。", notice=True)
            elif not stopped:      # idle：没有回答，把屏幕内容发来
                await post(f"（没有收到回答，现在的屏幕：）\n{text}", notice=True)
    except Exception:
        log.exception("follow failed")
    finally:
        typing.cancel()
        if room := notify_room():
            await mx.typing(room, False)


def _follow() -> None:
    global turn, stopped
    stopped = False
    if turn is None or turn.done():
        while not events.empty():
            events.get_nowait()
        turn = asyncio.create_task(_turn())


async def on_event(e: dict) -> None:
    if e.get("session") != SESSION:
        return
    if turn and not turn.done():
        events.put_nowait(e)
    elif e["event"] == "Stop":           # 在终端、Claude App 或通话里说的
        await answer((e.get("last") or "").strip())
    else:
        _follow()


# ── core/bot.py 调用 ─────────────────────────────────────────────────


async def start() -> None:
    global watcher
    watcher = asyncio.create_task(claude_code.watch(on_event))


async def stop() -> None:
    for t in (watcher, turn):
        if t:
            t.cancel()


def room_closed(room_id: str) -> None:
    forget_notify_room(room_id)


async def handle(room_id: str, sender: str, body: str) -> None:
    global stopped
    set_notify_room(room_id)
    body = body.strip()
    if not body:
        return
    async with sending:
        st = await asyncio.to_thread(claude_code.state, SESSION)
        key = KEY_RE.match(body)
        if st == "dialog" and (key or STOP_RE.match(body)):
            k = key[1] if key and key[1].lower() != "esc" else "Escape"
            await asyncio.to_thread(claude_code.send_key, f"={SESSION}:", k)
            audit.record(sender, "文字·claude", f"选择 {k}", "confirmed" if k != "Escape" else "cancelled")
            _follow()
            return
        if STOP_RE.match(body):
            if st == "working":
                await asyncio.to_thread(claude_code.send_key, f"={SESSION}:", "Escape")
                stopped = True
            await post("⏹ 已中断（已经做完的不会撤销）。" if st == "working" else "现在没有正在做的事。", notice=True)
            return
        st = await claude_code.submit(SESSION, body)
        if st == "none":
            await post("Claude Code 现在没有运行，会自动打开，请过半分钟再发。", notice=True)
        elif st == "dialog":
            await post(f"没有发给 Claude：它在等你先回应。{CHOOSE}\n\n"
                       + await asyncio.to_thread(claude_code.dialog, SESSION), notice=True)
        else:
            audit.record(sender, "文字·claude", body, "auto")
            _follow()
