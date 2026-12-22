"""语音端：LiveKit Agents worker（@mac 的 agent_name=mac-ai）。在 bot 目录下运行：

  python -m voice.agent start      # 正式运行
  python -m voice.agent dev        # 开发模式（热重载、详细日志）

- 在含有 @mac 的 Matrix 房间里点“语音通话”，rtc-auth 会派发 mac-ai，这个 worker 以 @mac 的身份入房；
- 语音识别、语音合成、LLM 都通过模型网关调用 Ubuntu 服务器（本机只跑 VAD）；
- 可以用语音让它操作 Mac。需要确认的操作：AI 会复述并询问，你说“确认”后才执行。
  确认由程序判断：只有在 AI 提出确认之后、你最新说的一句话里明确表示确认，才会执行。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from urllib.parse import quote

import httpx
from livekit.agents import (
    Agent, AgentServer, AgentSession, ConversationItemAddedEvent, JobContext, JobProcess, JobRequest,
    RunContext, cli, function_tool, llm,
)
from livekit.plugins import openai, silero

import tools
from agents import zeroclaw_bridge as zc_bridge
from agents.zeroclaw import Permission, ToolCall, TurnHandlers, ZeroClaw
from agents.zeroclaw_bridge import STOP_RE, USE_ZEROCLAW, console, permission_action, tool_action
from core.matrix import Matrix
from core.settings import DISPLAY_NAME, GATEWAY_TOKEN, GATEWAY_URL, LLM_MODEL, MX_USER, OPERATOR, ALLOWED_USERS, SYSTEM_PROMPT
from policy import audit

log = logging.getLogger("bot.voice")
AGENT_NAME = os.environ.get("VOICE_AGENT_NAME", "mac-ai")
TTS_VOICE = os.environ.get("TTS_VOICE", "")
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


class LocalAgent(Agent):
    def __init__(self, poster: "TranscriptPoster | None", caller: str) -> None:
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


class _Ask:
    """ZeroClaw 请求批准：把问题念给用户，等用户下一句话。"""
    def __init__(self, text: str) -> None:
        self.text = text


class ZeroClawVoiceAgent(Agent):
    """brain: zeroclaw：语音识别后的文字交给 ZeroClaw，流式回答直接送去合成。

    - 每通电话一个 ZeroClaw 会话；
    - ZeroClaw 请求批准时念出操作并结束这一段回答，用户下一句“确认 / 取消”决定，然后接着念后面的结果；
    - 用户说“停 / 取消”或插话打断正在执行的任务时，发 session/cancel（正在执行的命令连同子进程被结束）。
    """

    def __init__(self, poster: "TranscriptPoster | None", caller: str) -> None:
        super().__init__(instructions="（由 ZeroClaw 处理）")
        self.poster, self.caller = poster, caller
        self.zc = ZeroClaw()
        self.sid: str | None = None
        self.task: asyncio.Task | None = None
        self.queue: asyncio.Queue | None = None
        self.perm: asyncio.Future | None = None
        self.user_text = ""
        self.mode = "new"  # new：新请求；resume：接着念正在进行的任务
        self.next_text: str | None = None
        self.filler_said = False  # 任务进行中用户提出的新请求，当前任务结束后接着处理

    async def on_user_turn_completed(self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage) -> None:
        text = merge_spelled(new_message.text_content or "")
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
            self.mode = "resume"  # 念出中断后的结果
        elif running:
            self.mode = "resume"  # 还在执行：先把当前任务的结果念完，再处理这句新请求
            self.next_text = text
        else:
            self.mode = "new"

    def _start(self, text: str) -> None:
        log.info("zeroclaw prompt: %r", text)
        self.filler_said = False
        q: asyncio.Queue = asyncio.Queue()
        self.queue = q

        said: list[str] = []
        asked = False  # 这一轮是否用过工具或请求过确认

        async def on_text(chunk: str) -> None:
            said.append(chunk)
            await q.put(chunk)

        async def on_tool_start(tc: ToolCall) -> None:
            nonlocal asked
            if tc.kind == "think" or zc_bridge.rejected(tc, denied):
                return
            asked = True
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
                    self.sid, r = await self.zc.prompt(self.sid, zc_bridge.NUDGE, handlers)
                if r.get("stopReason") == "cancelled":
                    await q.put("好的，已经停下了。")
            except Exception as e:
                if tools_done and "invalid semantic completion" in str(e):
                    log.warning("zeroclaw: empty final answer after %d tool(s)", len(tools_done))
                    await q.put("好的，已经做完了。")
                else:
                    log.exception("zeroclaw turn failed")
                    await q.put("抱歉，出错了，请再说一次。")
            finally:
                await q.put(None)

        self.task = asyncio.create_task(run())

    async def llm_node(self, chat_ctx, tools, model_settings):
        if self.mode == "new" or self.queue is None:
            if not self.user_text.strip():
                return
            self._start(self.user_text)
        elif self.task and self.task.done() and self.queue.empty():
            if not self.next_text:
                return
            text, self.next_text = self.next_text, None
            self._start(text)
        q = self.queue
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
                    if self.next_text:  # 接着处理任务进行中用户说的新请求
                        text, self.next_text = self.next_text, None
                        self._start(text)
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
                # 回答被用户插话打断，而任务还在进行：中断它
                log.info("barge-in during zeroclaw turn → cancel")
                await self.zc.cancel(self.sid or "")
                self.mode = "resume"

    async def aclose(self) -> None:
        if self.sid:
            await self.zc.close_session(self.sid)
        await self.zc.close()


class TranscriptPoster:
    """把通话文字记录、工具执行情况、截图发回发起通话的 Matrix 房间（以 @mac 的身份）。"""

    def __init__(self, room_id: str) -> None:
        self.room_id = room_id
        self.mx = Matrix("voice")

    async def start(self) -> None:
        await self.mx.login()
        await self.mx.join(self.room_id)

    async def send(self, text: str, tool: bool = False) -> None:
        try:
            extra = {"io.synneu.tool": True} if tool else {"io.synneu.voice_transcript": True}
            await self.mx.send_text(self.room_id, text, notice=True, **extra)
        except httpx.HTTPError as e:
            log.warning("matrix send failed: %s", e)

    async def image(self, png: bytes) -> None:
        try:
            await self.mx.send_image(self.room_id, png)
        except httpx.HTTPError as e:
            log.warning("matrix upload failed: %s", e)


def prewarm(proc: JobProcess) -> None:
    proc.userdata["vad"] = silero.VAD.load(min_silence_duration=float(os.environ.get("VAD_MIN_SILENCE", "0.35")))


async def on_request(req: JobRequest) -> None:
    await req.accept(identity=MX_USER, name=DISPLAY_NAME)


# port：worker 的本地健康检查 HTTP 端口
server = AgentServer(setup_fnc=prewarm, num_idle_processes=1, port=int(os.environ.get("AGENT_HTTP_PORT", "50008")))


@server.rtc_session(agent_name=AGENT_NAME, on_request=on_request)
async def entrypoint(ctx: JobContext) -> None:
    meta = {}
    try:
        meta = json.loads(ctx.job.metadata or "{}")
    except json.JSONDecodeError:
        pass
    caller, matrix_room = meta.get("user_id"), meta.get("matrix_room_id")
    log.info("job room=%s matrix_room=%s caller=%s", ctx.room.name, matrix_room, caller)

    if caller not in ALLOWED_USERS:
        # 只为指定账号操作 Mac：其他人打来时只说明一句就挂断
        log.warning("caller %s is not allowed, leaving", caller)
        session = AgentSession(tts=openai.TTS(base_url=GATEWAY_URL, api_key=GATEWAY_TOKEN, model="tts",
                                              voice=TTS_VOICE or "default", response_format="pcm"))
        await session.start(agent=Agent(instructions="只说一句话然后结束"), room=ctx.room)
        await session.say("抱歉，我只接受指定账号的语音指令。", allow_interruptions=False)
        await asyncio.sleep(1)
        ctx.shutdown()
        return

    poster = None
    if matrix_room:
        poster = TranscriptPoster(matrix_room)
        try:
            await poster.start()
        except Exception as e:
            log.warning("matrix poster disabled: %s", e)
            poster = None

    session = AgentSession(
        vad=ctx.proc.userdata["vad"],
        stt=openai.STT(base_url=GATEWAY_URL, api_key=GATEWAY_TOKEN, model="stt", language="zh",
                       use_realtime=False),
        llm=openai.LLM(base_url=GATEWAY_URL, api_key=GATEWAY_TOKEN, model=LLM_MODEL, reasoning_effort="none"),
        tts=openai.TTS(base_url=GATEWAY_URL, api_key=GATEWAY_TOKEN, model="tts", voice=TTS_VOICE or "default",
                       response_format="pcm"),
        turn_handling={
            "turn_detection": "vad",
            "endpointing": {"min_delay": float(os.environ.get("ENDPOINT_MIN_DELAY", "0.2")), "max_delay": 2.0},
            "interruption": {"enabled": True, "mode": "vad", "min_duration": 0.4},
            # ZeroClaw 会执行操作：不能在用户说完之前抢先生成（预生成时 on_user_turn_completed 还没运行，拿不到这句话）
            **({"preemptive_generation": {"enabled": False}} if USE_ZEROCLAW else {}),
        },
    )

    agent = (ZeroClawVoiceAgent if USE_ZEROCLAW else LocalAgent)(poster, caller)
    if USE_ZEROCLAW:
        ctx.add_shutdown_callback(agent.aclose)

    async def _check_claim(text: str) -> None:
        # 工具可能在这句话之后才开始执行：稍等再判断
        await asyncio.sleep(2.0)
        if agent.tool_called or agent.nudged:
            return
        agent.nudged = True
        log.warning("hallucinated action, nudging: %s", text[:100])
        session.generate_reply(instructions=(
            "（系统提示：你刚才说在执行或已经执行操作，但实际上没有调用任何工具，操作没有发生。"
            "现在立即调用相应的工具完成用户的请求；做不到就如实简短说明。）"))

    @session.on("conversation_item_added")
    def _on_item(ev: ConversationItemAddedEvent) -> None:
        item = ev.item
        role = getattr(item, "role", None)
        text = (getattr(item, "text_content", None) or "").strip()
        if role not in ("user", "assistant") or not text:
            return
        if role == "assistant" and not USE_ZEROCLAW and CLAIM_RE.search(text):
            asyncio.create_task(_check_claim(text))
        if poster:
            who = "🎙 你" if role == "user" else f"🔊 {DISPLAY_NAME}"
            asyncio.create_task(poster.send(f"{who}：{text}"))

    await session.start(agent=agent, room=ctx.room)
    if USE_ZEROCLAW:
        await session.say(f"你好，我是{DISPLAY_NAME}，可以帮你操作这台 Mac。")
    else:
        await session.generate_reply(instructions="用一句话简短地打招呼，说明你可以帮忙操作这台 Mac。")


if __name__ == "__main__":
    if not OPERATOR:
        raise SystemExit("这个配置不能操作本机，不需要这个语音端")
    cli.run_app(server)
