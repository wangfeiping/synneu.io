"""和 Claude Code 通话：识别出的话交给常驻的 claude 会话，它的回答直接念出来（识别和合成都经模型网关，中间没有别的模型）。

- 和文字聊天是同一个对话；完整的回答由文字端（agents/claude_chat.py）发到聊天里，这里只负责听和说；
- 听、说、插话的流程沿用 ZeroClawVoiceAgent；Claude 正在做事时说的新要求排在后面，不打断它；
- 挂断不会中断 Claude，做完后回答照样发到聊天里。
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING

from livekit.agents import StopResponse, llm

from agents import claude_code
from agents.claude_code import SESSION
from agents.zeroclaw_bridge import STOP_RE
from policy import audit
from voice.operator_agents import CONFIRM_WORDS, DENY_WORDS, ZeroClawVoiceAgent, _Ask, interruption, merge_spelled, screen_command

if TYPE_CHECKING:
    from voice.agent import TranscriptPoster as Poster

log = logging.getLogger("bot.voice")
NUM = "一二三四五六七八九"
CHOICE_RE = re.compile(rf"第\s*([1-9{NUM}])|^\s*(?:选|选择)?\s*([1-9{NUM}])\s*(?:号|个)?\s*[。.]?\s*$")
PREFIX = "（电话里说的，语音转写，可能有错字；回答会被念出来，请口语化、简短，不用 Markdown）"
SPOKEN = 400        # 最多念多少字，其余看聊天
CODE_RE = re.compile(r"```.*?(```|$)", re.S)
LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
URL_RE = re.compile(r"https?://[^\s，。）)]+")


def choice(text: str) -> str | None:
    m = CHOICE_RE.search(text)
    c = m and (m[1] or m[2])
    return (c if c.isdigit() else str(NUM.index(c) + 1)) if c else None


def speakable(text: str) -> str:
    """适合念的内容：去掉代码和网址，太长时在句子结尾处截断。"""
    text = URL_RE.sub("网址", LINK_RE.sub(r"\1", CODE_RE.sub("（代码在聊天里）", text))).strip()
    if len(text) <= SPOKEN:
        return text
    head = text[:SPOKEN]
    end = max(head.rfind(c) for c in "。！？\n")
    return (head[:end + 1] if end > SPOKEN // 3 else head + "……") + "\n后面还有，完整内容在聊天里。"


class ClaudeVoiceAgent(ZeroClawVoiceAgent):
    def __init__(self, poster: "Poster | None", caller: str) -> None:
        super().__init__(poster, caller)
        self.events: asyncio.Queue = asyncio.Queue()
        self.watcher: asyncio.Task | None = None
        self.permission = False       # 正在等的是“批准不批准”；否则是选第几个
        self.stopping = False
        self.note = ""

    def progress(self) -> str:
        return self.note

    async def on_user_turn_completed(self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage) -> None:
        text = merge_spelled(new_message.text_content or "").strip()
        await screen_command(self, text)
        self.user_text = text
        running = self.task is not None and not self.task.done()
        asking = self.perm is not None and not self.perm.done()
        log.info("user turn: %r (running=%s, waiting_answer=%s)", text, running, asking)
        self.mode = "resume" if running else "new"
        if asking:
            # 批准和选择由程序看用户说的话决定；听不清就再问，不替用户选
            if DENY_WORDS.search(text):
                self.stopping = True
                self.perm.set_result("Escape")
            elif key := ("1" if CONFIRM_WORDS.search(text) else None) if self.permission else choice(text):
                self.perm.set_result(key)
            elif text:
                await self.queue.put(_Ask("没听清。请说确认，或者取消。" if self.permission else "没听清。请说选第几个，或者说取消。"))
        elif STOP_RE.match(text):
            stopped = await self._interrupt()
            if not running:
                self.session.say("好的，已经停下了。" if stopped else "现在没有正在做的事。")
                raise StopResponse()
            self.waiting.clear()
            self.stopping = True
        elif running and (kind := interruption(text)) != "nothing":
            if kind != "progress":
                self.waiting.append(text)
            self.note = "Claude 还在做，没有做完。" if kind == "progress" else "记下了，等 Claude 做完手上的事就交给它。"
            self.report = True

    async def _interrupt(self) -> bool:
        if await asyncio.to_thread(claude_code.state, SESSION) != "working":
            return False
        await asyncio.to_thread(claude_code.send_key, f"={SESSION}:", "Escape")
        return True

    async def _on_event(self, e: dict) -> None:
        if e.get("session") == SESSION:
            self.events.put_nowait(e)

    def _start(self, text: str) -> None:
        self.filler_said = self.report = self.stopping = False
        self.queue = asyncio.Queue()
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
                await q.put("Claude Code 现在没有运行，会自动打开，请过半分钟再说。")
                return
            if st == "dialog":
                await q.put("没有交过去：Claude Code 正在等你回应之前的问题，请先在聊天里回复数字选择，或者回复 esc 取消。")
                return
            audit.record(self.caller, "语音·claude", text, "auto")
            async for kind, out in claude_code.follow(SESSION, self.events):
                if kind == "dialog":
                    await self._dialog(out, q)
                elif kind == "done":
                    await q.put(speakable(out) or "做完了，没有文字回答。")
                elif self.stopping:
                    await q.put("好的，已经停下了。")
                else:
                    await q.put("Claude Code 停下了，没有给出回答，可以在聊天里看看情况。")
        except Exception:
            log.exception("claude turn failed")
            await q.put("出错了，不知道有没有做完，请在聊天里看看。")
        finally:
            await q.put(None)

    async def _dialog(self, text: str, q: asyncio.Queue) -> None:
        self.permission = claude_code.is_permission(text)
        perm = self.perm = asyncio.get_running_loop().create_future()
        await q.put(_Ask(f"Claude Code 要你批准一个操作：{speakable(text[:300])}。确认，还是取消？" if self.permission
                         else f"Claude Code 问你：{speakable(text[:500])}。请说选第几个，或者说取消。"))
        while not perm.done():
            await asyncio.wait({perm}, timeout=1)
            if not perm.done() and await asyncio.to_thread(claude_code.dialog, SESSION) != text:
                break                       # 已经在聊天、终端或 Claude App 里回答了
        self.perm = None
        # 只在还是同一个对话框时按键
        if perm.done() and await asyncio.to_thread(claude_code.dialog, SESSION) == text:
            await asyncio.to_thread(claude_code.send_key, f"={SESSION}:", perm.result())
            audit.record(self.caller, "语音·claude", text, "cancelled" if perm.result() == "Escape" else "confirmed")

    async def aclose(self) -> None:
        for t in (self.watcher, self.task):
            if t:
                t.cancel()
        await super().aclose()
