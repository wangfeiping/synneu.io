"""和 Claude Code 通话：Gemini Live 负责听和说，用户的话转给常驻的 claude 会话，回答再由它转述。

- 和文字聊天是同一个对话；完整的回答由文字端（agents/claude_chat.py）发到聊天里，这里只负责说；
- 批准操作、选择选项由程序看用户说的话（语音转写）决定，模型不能替用户选；
- 挂断不会中断 Claude，做完后回答照样发到聊天里。
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import TYPE_CHECKING

from livekit.agents import UserInputTranscribedEvent, function_tool

from agents import claude_code
from agents.claude_code import SESSION
from policy import audit
from voice.live_agent import SPACED_RE, LiveAgent
from voice.operator_agents import CONFIRM_WORDS, DENY_WORDS, _Ask

if TYPE_CHECKING:
    from voice.agent import TranscriptPoster as Poster

log = logging.getLogger("bot.voice")
NUM = "一二三四五六七八九"
CHOICE_RE = re.compile(rf"第\s*([1-9{NUM}])|^\s*(?:选|选择)?\s*([1-9{NUM}])\s*(?:号|个)?\s*[。.]?\s*$")
PREFIX = "（电话里说的，语音转写，可能有错字；回答会被念出来，请简短）"

INSTRUCTIONS = """你是用户和 Claude Code 之间的电话接线员，负责听和说。说用户用的语言，默认中文；口语化、简短。
Claude Code 是运行在用户 Mac mini 上的 AI，用户打这个电话就是要和它对话。你不是它，不要替它回答。
- 除了“喂”“听得到吗”这类和通话本身有关的话，用户说的每句话都调用 run_task，把原话完整交过去，不要改写、不要自己回答，也不要先反问。
- run_task 只表示“已经交给它”，不表示做完。调用后只说一句“好的，稍等”。
- 没有收到以“Claude Code 的结果”开头的消息之前，绝不能说已经完成，也不能猜它的回答；用户问进度，就说还在做。
- 收到结果后照实转述，短的可以原样说，长的说重点；没有完成、失败都要说清楚，不要补充里面没有的内容。完整内容在聊天里。
- 只有用户想在自己手机上看到 Mac 的画面（“给我看屏幕”“把画面关掉”）才调用 show_screen，按它返回的结果说。
- 用户要停下正在做的事（“停”“取消”“别做了”），马上调用 stop_task。"""


def choice(text: str) -> str | None:
    m = CHOICE_RE.search(text)
    c = m and (m[1] or m[2])
    return (c if c.isdigit() else str(NUM.index(c) + 1)) if c else None


class ClaudeLiveAgent(LiveAgent):
    doer = "Claude Code"
    post_result = False

    def __init__(self, poster: "Poster | None", caller: str) -> None:
        super().__init__(poster, caller, instructions=INSTRUCTIONS)
        self.events: asyncio.Queue = asyncio.Queue()
        self.watcher: asyncio.Task | None = None
        self.permission = False       # 正在等的是“批准不批准”；否则是选第几个
        self.answered_at = 0.0
        self.stopping = False

    @function_tool
    async def run_task(self, text: str) -> str:
        """把用户说的话交给 Claude Code。马上返回，它的回答稍后送来。

        Args:
            text: 用户的原话，完整，不改写
        """
        if time.monotonic() - self.answered_at < 3:     # 这句是刚才的批准 / 选择，程序已经处理
            return "用户的选择已经交给 Claude Code。现在只说“好的”。"
        return await self._submit(text)

    @function_tool
    async def stop_task(self) -> str:
        """停下 Claude Code 正在做的事，包括排队的。"""
        return "正在停下，等结果。" if await self._stop() else "现在没有正在做的事。"

    def heard(self, ev: UserInputTranscribedEvent) -> None:
        if not (self.perm and not self.perm.done()):
            super().heard(ev)
            return
        text = SPACED_RE.sub("", ev.transcript).strip()
        if not ev.is_final or not text:
            return
        key = None
        if DENY_WORDS.search(text):
            key = "Escape"
        elif self.permission:
            key = "1" if CONFIRM_WORDS.search(text) else None
        else:
            key = choice(text)
        if key:
            self.answered_at = time.monotonic()
            self.perm.set_result(key)

    async def _stop(self) -> bool:
        if not self.busy:
            return False
        self.waiting.clear()
        self.stopping = True
        if self.perm and not self.perm.done():
            self.perm.set_result("Escape")
        elif await asyncio.to_thread(claude_code.state, SESSION) == "working":
            await asyncio.to_thread(claude_code.send_key, f"={SESSION}:", "Escape")
        return True

    async def _on_event(self, e: dict) -> None:
        if e.get("session") == SESSION:
            self.events.put_nowait(e)

    def _start(self, text: str) -> None:
        self.queue = asyncio.Queue()
        self.stopping = False
        self.task = asyncio.create_task(self._ask_claude(text, self.queue))

    async def _ask_claude(self, text: str, q: asyncio.Queue) -> None:
        try:
            if self.watcher is None:
                self.watcher = asyncio.create_task(claude_code.watch(self._on_event))
                await asyncio.sleep(0)      # 先记下事件文件的位置，再发送
            while not self.events.empty():
                self.events.get_nowait()
            st = await claude_code.submit(SESSION, PREFIX + text)
            if st == "none":
                await q.put("没有交过去：Claude Code 现在没有运行，会自动打开，请过半分钟再说。")
                return
            if st == "dialog":
                await q.put("没有交过去：Claude Code 正在等用户回应之前的问题，请先在聊天里回复数字选择，或者回复 esc 取消。")
                return
            audit.record(self.caller, "语音·claude", text, "auto")
            async for kind, out in claude_code.follow(SESSION, self.events):
                if kind == "dialog":
                    await self._dialog(out, q)
                elif self.stopping:
                    await q.put("好的，已经停下了。")
                elif kind == "done":
                    await q.put(out or "做完了，没有文字回答。")
                else:
                    await q.put("Claude Code 停下了，没有给出回答，可以在聊天里看看情况。")
        except Exception:
            log.exception("claude turn failed")
            await q.put("出错了，不知道有没有做完，请在聊天里看看。")
        finally:
            await q.put(None)

    async def _dialog(self, text: str, q: asyncio.Queue) -> None:
        self.permission = claude_code.is_permission(text)
        self.perm = asyncio.get_running_loop().create_future()
        await q.put(_Ask(f"Claude Code 要你批准一个操作：{text[:300]}。确认，还是取消？" if self.permission
                         else f"Claude Code 问你：{text[:500]}。请说选第几个，或者说取消。"))
        perm, waited = self.perm, 0
        while not perm.done() and waited < 180:
            await asyncio.wait({perm}, timeout=1)
            waited += 1
            if not perm.done() and await asyncio.to_thread(claude_code.dialog, SESSION) != text:
                break                       # 已经在聊天、终端或 Claude App 里回答了
        self.perm = None
        if perm.done():
            # 只在还是同一个对话框时按键
            if await asyncio.to_thread(claude_code.dialog, SESSION) == text:
                await asyncio.to_thread(claude_code.send_key, f"={SESSION}:", perm.result())
                audit.record(self.caller, "语音·claude", text, "cancelled" if perm.result() == "Escape" else "confirmed")

    async def aclose(self) -> None:
        for t in (self.watcher, self.task):
            if t:
                t.cancel()
        await super().aclose()
