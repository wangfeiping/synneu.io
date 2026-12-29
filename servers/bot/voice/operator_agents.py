"""通话中操作本机：LocalAgent（本地模型 + tools）和 ZeroClawVoiceAgent。只有能操作本机的配置才加载这个文件。

需要确认的操作：AI 会复述并询问，用户说“确认”后才执行。确认由程序判断：只有在 AI 提出确认之后、
用户最新说的一句话里明确表示确认，才会执行。风险高的操作（tools 里的 HIGH）不接受语音确认。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import TYPE_CHECKING

from livekit.agents import Agent, AgentSession, RunContext, StopResponse, function_tool, llm

import tools
from agents import zeroclaw_bridge as zc_bridge
from agents.zeroclaw import Permission, ToolCall, TurnHandlers, ZeroClaw
from agents.zeroclaw_bridge import STOP_RE, console, permission_action, tool_action
from core.settings import SYSTEM_PROMPT
from policy import audit
from voice.screen_share import ScreenShare, voice_command

if TYPE_CHECKING:
    from voice.agent import TranscriptPoster as Poster

log = logging.getLogger("bot.voice")
CONFIRM_WORDS = re.compile(r"(确认|确定|执行吧|可以|好的|没问题|同意|对|是的|yes|ok|go ahead)", re.I)
DENY_WORDS = re.compile(r"(不|别|取消|算了|停|no|don't|cancel)", re.I)

# 没调用工具却声称在执行 / 已执行（同文字 bot 的检查，语音里也常见“正在为你搜索”）
CLAIM_RE = re.compile(r"(已|已经|成功|正在|这就|马上|现在)(为您|为你|帮您|帮你)?(在终端|在浏览器|在浏览器中)?"
                      r"(执行|运行|打开|关闭|退出|删除|创建|写入|修改|设置|发送|截图|完成|搜索|安装|输入|滚动|跳转)")
# 语音识别会把逐个拼读的字母分开（“C L A U D E”），合并成单词再交给模型
SPELLED_RE = re.compile(r"(?<![A-Za-z])((?:[A-Za-z][\s,，、.。]+){2,}[A-Za-z])(?![A-Za-z])")


def merge_spelled(text: str) -> str:
    return SPELLED_RE.sub(lambda m: re.sub(r"[^A-Za-z]", "", m.group(1)), text)


VOICE_RULES = """
现在是实时语音通话：回答要口语化、简短，不要使用 Markdown、列表、代码块或表情；
命令输出只念关键结果（例如“磁盘还剩 120G”），不要逐字念。
如果工具返回“需要用户确认”，就用一句话复述要做的操作并问用户是否确认；
用户明确同意后，调用 confirm_pending_action 执行；用户拒绝就调用 cancel_pending_action。
语音识别可能出错：英文单词常被识别成发音相近的词（例如 Claude 被识别成 CLOUD），要结合上下文判断用户真正想说的词。
每次用户提出新的操作都要重新调用工具，不能因为之前做过类似的操作就只口头答应。"""


async def screen_command(agent: "LocalAgent | ZeroClawVoiceAgent", text: str) -> None:
    """“给我看屏幕 / 关掉屏幕”由程序直接处理，不经过模型；处理后抛 StopResponse，这句话不再生成回答。"""
    want = voice_command(text) if agent.screen else None
    if want is None:
        return
    err = await agent.screen.set(want)
    log.info("screen command %r → %s", text, err or want)
    agent.session.say(f"没能打开画面。{err}。" if err else "好的，画面已经打开。" if want else "好的，画面已经关掉。")
    raise StopResponse()


class LocalAgent(Agent):
    screen: ScreenShare | None = None

    def __init__(self, poster: "Poster | None", caller: str) -> None:
        self.poster, self.caller = poster, caller
        self.pending: tuple[str, dict] | None = None
        self.pending_at = 0.0
        self.last_user_text = ""
        self.last_user_at = 0.0
        self.tool_called = False  # 本轮（用户说完一句话之后）是否调用过工具
        self.nudged = False
        super().__init__(instructions=SYSTEM_PROMPT + VOICE_RULES, tools=self._build_tools())

    async def on_user_turn_completed(self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage) -> None:
        text = new_message.text_content or ""
        merged = merge_spelled(text)
        if merged != text:
            log.info("spelled letters merged: %r → %r", text, merged)
            new_message.content = [merged]
        await screen_command(self, merged)
        self.last_user_text = merged
        self.last_user_at = time.time()
        self.tool_called = False
        self.nudged = False

    # 工具 ------------------------------------------------------------

    def _build_tools(self) -> list:
        # confirm/cancel_pending_action 是类上的 @function_tool 方法，Agent 会自动收集，这里不要重复添加
        return [self._make_tool(t.spec) for t in tools.REGISTRY.values()]

    def _make_tool(self, spec: dict):
        name = spec["name"]

        async def handler(raw_arguments: dict[str, object], context: RunContext) -> str:
            args = dict(raw_arguments or {})
            if tools.needs_confirmation(name, args) and tools.text_only(name, args):
                self.tool_called = True
                return (f"没有执行：{tools.describe_action(name, args)}。这个操作风险较高，不接受语音确认。"
                        "请告诉用户挂断后在文字聊天里提出，再用文字确认。")
            if tools.needs_confirmation(name, args):
                self.pending, self.pending_at = (name, args), time.time()
                return f"需要用户确认才能执行：{tools.describe_action(name, args)}。请向用户复述并询问是否确认。"
            return await self._execute(name, args)

        return function_tool(handler, raw_schema=spec)

    async def _execute(self, name: str, args: dict, approved: bool = False) -> str:
        self.tool_called = True
        if self.poster:
            await self.poster.send(f"🔧 {tools.describe_action(name, args)}", tool=True)
        result = await asyncio.to_thread(tools.execute, name, args, who=self.caller, via="语音", approved=approved)
        if result.image_png and self.poster:
            await self.poster.image(result.image_png)
        log.info("tool %s %s → %s", name, args, result.text[:200])
        if result.confirm_next:   # 只定位了，还没有点击：接着请用户确认
            self.pending, self.pending_at = (name, args), time.time()
            return f"还没有执行，需要用户确认：{tools.describe_action(name, args)}。请向用户复述并询问是否确认。"
        return result.text

    @function_tool
    async def confirm_pending_action(self, context: RunContext) -> str:
        """用户口头确认后，执行之前等待确认的操作。"""
        if not self.pending:
            return "没有等待确认的操作。"
        # 程序校验：AI 提出确认之后，用户最新说的话里明确表示同意
        said = self.last_user_text
        if self.last_user_at < self.pending_at or not CONFIRM_WORDS.search(said) or DENY_WORDS.search(said):
            return "用户还没有明确确认（需要用户亲口说“确认”）。请再次询问用户。"
        name, args = self.pending
        self.pending = None
        return await self._execute(name, args, approved=True)

    @function_tool
    async def cancel_pending_action(self, context: RunContext) -> str:
        """用户拒绝时，取消等待确认的操作。"""
        if self.pending:
            audit.record(self.caller, "语音", tools.describe_action(*self.pending), "cancelled")
        self.pending = None
        return "已取消。"


VOICE_PREFIX = ("（这是实时语音通话，用户的话来自语音识别，可能有错字或同音词，请结合上下文理解；"
                "回答要口语化、简短，不要用 Markdown、列表、代码块或表情；命令输出只说关键结果。"
                "需要查看或操作电脑时，先直接调用工具，拿到结果再回答，不要只说打算做什么。）\n")
MARKDOWN_RE = re.compile(r"[*`#>|]+|^\s*[-•]\s+", re.M)


# 任务进行中用户插话，按说的内容决定怎么办（停止见 STOP_RE）
NOTHING_RE = re.compile(r"^[\s，。！？、,.!?嗯啊哦噢呃唉哎喂好的行吧对是]*((再|稍微)?快(一?点|些)[儿啊吧呀]*|继续(做|吧)?|没事|不急|慢慢来|谢谢)?[\s，。！？、,.!?嗯啊哦噢呃唉哎喂好的行吧对是]*$")
PROGRESS_RE = re.compile(r"(到哪|哪一?步|进度|进展|怎么样了|(好|做完|完成|弄好|搞定|结束)了?[吗没]|还要多久|(在|正)(做|干|忙)(什么|啥|嘛))")
LATER_RE = re.compile(r"^\s*(然后|接着|之后|随后|另外|顺便|还有|(等|先)?.{0,10}(做完|完成|弄完|结束|搞定|好了)(之后|以后|后|了|再)|.{0,10}(之后|以后)再)")


def interruption(text: str) -> str:
    """插话的种类：stop 停下 / nothing 接着做 / progress 问进度 / later 排在后面 / change 改正、补充或换一件事。"""
    if STOP_RE.match(text):
        return "stop"
    if NOTHING_RE.match(text):
        return "nothing"
    if len(text) <= 16 and PROGRESS_RE.search(text):
        return "progress"
    return "later" if LATER_RE.match(text) else "change"


class _Ask:
    """ZeroClaw 请求批准：把问题念给用户，等用户下一句话。"""
    def __init__(self, text: str) -> None:
        self.text = text


class ZeroClawVoiceAgent(Agent):
    """brain: zeroclaw：语音识别后的文字交给 ZeroClaw，流式回答直接送去合成。

    - 每通电话一个 ZeroClaw 会话；
    - ZeroClaw 请求批准时念出操作并结束这一段回答，用户下一句“确认 / 取消”决定，然后接着念后面的结果；
    - 任务进行中听到声音，只停止说话，任务照常做；识别出内容后按 interruption() 处理：
      “停 / 取消”和新的要求发 session/cancel（正在执行的命令连同子进程被结束），杂音、“快点”、问进度不影响任务。
    """

    screen: ScreenShare | None = None

    def __init__(self, poster: "Poster | None", caller: str) -> None:
        super().__init__(instructions="（由 ZeroClaw 处理）")
        self.poster, self.caller = poster, caller
        self.zc = ZeroClaw()
        self.sid: str | None = None
        self.task: asyncio.Task | None = None
        self.queue: asyncio.Queue | None = None
        self.perm: asyncio.Future | None = None
        self.user_text = ""
        self.mode = "new"  # new：新请求；resume：接着念正在进行的任务
        self.waiting: list[str] = []  # 当前任务结束后接着做的事
        self.doing = ""               # 正在做的事（用户的原话）
        self.step = ""                # 最近一次调用的工具
        self.replacing = False        # 停下是为了换成新的要求：不用说“已经停下了”
        self.report = False           # 用户问了进度
        self.heard = 0                # 每次开始回答加一，用来判断被打断后有没有人接着说
        self.filler_said = False
        self._resume: asyncio.Task | None = None

    async def on_user_turn_completed(self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage) -> None:
        text = merge_spelled(new_message.text_content or "")
        await screen_command(self, text)
        self.user_text = text
        running = self.task is not None and not self.task.done()
        log.info("user turn: %r (running=%s, waiting_permission=%s)", text, running,
                 bool(self.perm and not self.perm.done()))
        if self.perm and not self.perm.done():
            if DENY_WORDS.search(text) and not re.search(r"不(用|要)?(取消|拒绝)", text):
                self.perm.set_result(False)
            elif CONFIRM_WORDS.search(text):
                self.perm.set_result(True)
            else:
                self.perm.set_result(None)  # 没听清是否同意：按放弃处理，避免误执行
            self.mode = "resume"
        elif running and STOP_RE.match(text):
            await self.zc.cancel(self.sid or "")
            await console.note("⏹ 用户（语音）中断")
            self.waiting.clear()
            self.mode = "resume"  # 念出中断后的结果
        elif running:
            self.mode = "resume"
            kind = interruption(text)
            log.info("while working: %s %r", kind, text)
            if kind == "progress":
                self.report = True
            elif kind == "later":
                self.waiting.append(text)
            elif kind == "change":
                self.waiting.insert(0, f"（上一个要求“{self.doing}”还没做完就被用户打断了{f'，最后一步是：{self.step}' if self.step else ''}。"
                                       f"用户接着说了下面这句话，可能是改正、补充，也可能是换一件事。结合起来判断现在要做什么，直接做。）\n{text}")
                self.replacing = True
                self.doing = f"{self.doing} → {text}"[-200:]
                await self.zc.cancel(self.sid or "")
        else:
            self.mode = "new"

    def _start(self, text: str) -> None:
        log.info("zeroclaw prompt: %r", text)
        self.filler_said = self.replacing = self.report = False
        self.step = ""
        if not text.startswith("（上一个要求"):
            self.doing = text[:200]
        q: asyncio.Queue = asyncio.Queue()
        self.queue = q

        said: list[str] = []
        asked = False  # 这一轮是否用过工具或请求过确认

        cleaner = zc_bridge.StreamCleaner()

        async def on_text(chunk: str) -> None:
            said.append(chunk)
            if text := cleaner.feed(chunk):
                await q.put(text)

        async def on_tool_start(tc: ToolCall) -> None:
            nonlocal asked
            if tc.kind == "think" or zc_bridge.rejected(tc, denied):
                return
            asked = True
            self.step = tool_action(tc)[:120]
            if self.poster:
                await self.poster.send(f"🔧 {tool_action(tc)}", tool=True)
            await console.tool_start(tc, "语音")

        tools_done: list[ToolCall] = []
        denied: set[str] = set()

        async def on_tool_end(tc: ToolCall) -> None:
            if tc.kind != "think" and not zc_bridge.rejected(tc, denied):
                tools_done.append(tc)
                await console.tool_end(tc)

        async def on_permission(p: Permission) -> bool | None:
            nonlocal asked
            asked = True
            action = permission_action(p)
            if zc_bridge.AUTO_APPROVE:
                denied.difference_update(zc_bridge.denied_keys(p))
                audit.record(self.caller, "语音·zeroclaw", action, "auto")
                return True
            self.perm = asyncio.get_running_loop().create_future()
            if self.poster:
                await self.poster.send(f"⚠️ 需要确认：{action}", tool=True)
            await q.put(_Ask(f"这个操作需要你确认：{action.replace('在终端执行：', '在终端执行 ')}。确认吗？"))
            try:
                ok = await asyncio.wait_for(self.perm, 120)
            except asyncio.TimeoutError:
                ok = None
            self.perm = None
            audit.record(self.caller, "语音·zeroclaw", action, {True: "confirmed", False: "cancelled"}.get(ok, "expired"))
            if ok is True:
                denied.difference_update(zc_bridge.denied_keys(p))
            else:
                denied.update(zc_bridge.denied_keys(p))
            return ok

        async def run() -> None:
            try:
                handlers = TurnHandlers(on_text=on_text, on_tool_start=on_tool_start, on_tool_end=on_tool_end,
                                        on_permission=on_permission)
                self.sid, r = await self.zc.prompt(self.sid, VOICE_PREFIX + text, handlers)
                if r.get("stopReason") != "cancelled" and zc_bridge.needs_nudge("".join(said), asked):
                    log.warning("no tool called, nudging: %s", "".join(said)[:100])
                    said.clear()
                    self.sid, r = await self.zc.prompt(self.sid, zc_bridge.NUDGE, handlers)
                if r.get("stopReason") != "cancelled" and zc_bridge.unchecked(tools_done):
                    self.sid, r = await self.zc.prompt(self.sid, zc_bridge.CHECK_SCREEN, handlers)
                if rest := cleaner.flush():
                    await q.put(rest)
                if zc_bridge.COLLAPSED in "".join(said) and not zc_bridge.clean_reply("".join(said)):  # 只有占位文字：不能没有回音
                    await q.put("好的，已经做完了。" if tools_done else "抱歉，刚才没有执行，请再说一次。")
                if r.get("stopReason") == "cancelled" and not self.replacing:
                    await q.put("好的，已经停下了。")
            except Exception as e:
                if tools_done and zc_bridge.EMPTY_ANSWER in str(e):
                    log.warning("zeroclaw: empty final answer after %d tool(s)", len(tools_done))
                    await q.put("好的，已经做完了。")
                else:
                    log.exception("zeroclaw turn failed")
                    await q.put("抱歉，出错了，请再说一次。")
            finally:
                await q.put(None)

        self.task = asyncio.create_task(run())

    def progress(self) -> str:
        return f"还在做，现在这一步是：{self.step}。" if self.step else "还在想怎么做，没有做完。"

    async def _carry_on(self, heard: int) -> None:
        """回答被声音打断、之后没有识别出话（杂音）：接着念任务的结果。"""
        await asyncio.sleep(2.5)
        while self.session.user_state == "speaking":
            await asyncio.sleep(.3)
        await asyncio.sleep(.7)                    # 刚说完：等识别结果
        if heard == self.heard and self.queue and not (self.task.done() and self.queue.empty()):
            log.info("nothing was said, carry on")
            self.mode = "resume"
            self.session.generate_reply()

    async def llm_node(self, chat_ctx, tools, model_settings):
        self.heard += 1
        if self.mode == "new" or self.queue is None:
            if not self.user_text.strip():
                return
            self._start(self.user_text)
        elif self.task and self.task.done() and self.queue.empty():
            if not self.waiting:
                return
            self._start(self.waiting.pop(0))
        q = self.queue
        if self.report:
            self.report = False
            yield self.progress()
            self.filler_said = True
        finished = False
        try:
            first = True
            while True:
                try:
                    item = await asyncio.wait_for(q.get(), 2.5 if first else None)
                except asyncio.TimeoutError:
                    if not self.filler_said:
                        self.filler_said = True
                        yield "好的，稍等。"  # 模型 / 执行命令较慢时先回应一声（每个请求只说一次）
                    first = False
                    continue
                first = False
                if item is None:
                    if self.waiting:  # 接着处理任务进行中用户说的新请求
                        self._start(self.waiting.pop(0))
                        q = self.queue
                        first = True
                        continue
                    finished = True
                    return
                if isinstance(item, _Ask):
                    finished = True  # 这段回答到此结束，等用户确认
                    yield item.text
                    return
                text = MARKDOWN_RE.sub("", item)
                if text:
                    yield text
        finally:
            if not finished and self.task and not self.task.done() and not (self.perm and not self.perm.done()):
                # 只停止说话；任务要不要停，等识别出用户说了什么再决定（on_user_turn_completed）
                log.info("interrupted while working, task goes on")
                self.mode = "resume"
                self._resume = asyncio.create_task(self._carry_on(self.heard))

    async def aclose(self) -> None:
        if self._resume:
            self._resume.cancel()
        if self.sid:
            await self.zc.close_session(self.sid)
        await self.zc.close()


async def check_claim(session: AgentSession, agent: LocalAgent, text: str) -> None:
    """AI 说“已经执行”却没有调用工具：让它重新处理。"""
    if not CLAIM_RE.search(text):
        return
    await asyncio.sleep(2.0)  # 工具可能在这句话之后才开始执行：稍等再判断
    if agent.tool_called or agent.nudged:
        return
    agent.nudged = True
    log.warning("hallucinated action, nudging: %s", text[:100])
    session.generate_reply(instructions=(
        "（系统提示：你刚才说在执行或已经执行操作，但实际上没有调用任何工具，操作没有发生。"
        "现在立即调用相应的工具完成用户的请求；做不到就如实简短说明。）"))
