"""mac_bot 语音端：在 Mac 上运行的 LiveKit Agents worker（agent_name=mac-ai）。

  python voice_agent.py start      # 正式运行
  python voice_agent.py dev        # 开发模式（热重载、详细日志）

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

import mac_tools
from common import (
    DISPLAY_NAME, GATEWAY_TOKEN, GATEWAY_URL, HS, LLM_MODEL, MX_USER, ALLOWED_USERS, SYSTEM_PROMPT, Matrix,
    describe_image_sync,
)

log = logging.getLogger("mac_bot.voice")
AGENT_NAME = os.environ.get("VOICE_AGENT_NAME", "mac-ai")
TTS_VOICE = os.environ.get("TTS_VOICE", "")
CONFIRM_WORDS = re.compile(r"(确认|确定|执行吧|可以|好的|没问题|同意|对|是的|yes|ok|go ahead)", re.I)
DENY_WORDS = re.compile(r"(不|别|取消|算了|停|no|don't|cancel)", re.I)

VOICE_RULES = """
现在是实时语音通话：回答要口语化、简短，不要使用 Markdown、列表、代码块或表情；
命令输出只念关键结果（例如“磁盘还剩 120G”），不要逐字念。
如果工具返回“需要用户确认”，就用一句话复述要做的操作并问用户是否确认；
用户明确同意后，调用 confirm_pending_action 执行；用户拒绝就调用 cancel_pending_action。"""


class MacAgent(Agent):
    def __init__(self, poster: "TranscriptPoster | None") -> None:
        self.poster = poster
        self.pending: tuple[str, dict] | None = None
        self.pending_at = 0.0
        self.last_user_text = ""
        self.last_user_at = 0.0
        super().__init__(instructions=SYSTEM_PROMPT + VOICE_RULES, tools=self._build_tools())

    async def on_user_turn_completed(self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage) -> None:
        self.last_user_text = new_message.text_content or ""
        self.last_user_at = time.time()

    # 工具 ------------------------------------------------------------

    def _build_tools(self) -> list:
        # confirm/cancel_pending_action 是类上的 @function_tool 方法，Agent 会自动收集，这里不要重复添加
        return [self._make_tool(spec) for spec in mac_tools.TOOL_SPECS]

    def _make_tool(self, spec: dict):
        name = spec["name"]

        async def handler(raw_arguments: dict[str, object], context: RunContext) -> str:
            args = dict(raw_arguments or {})
            if mac_tools.needs_confirmation(name, args):
                self.pending, self.pending_at = (name, args), time.time()
                return f"需要用户确认才能执行：{mac_tools.describe_action(name, args)}。请向用户复述并询问是否确认。"
            return await self._execute(name, args)

        return function_tool(handler, raw_schema=spec)

    async def _execute(self, name: str, args: dict) -> str:
        if self.poster:
            await self.poster.send(f"🔧 {mac_tools.describe_action(name, args)}", tool=True)
        result = await asyncio.to_thread(mac_tools.execute, name, args, describe_image_sync)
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
        return await self._execute(name, args)

    @function_tool
    async def cancel_pending_action(self, context: RunContext) -> str:
        """用户拒绝时，取消等待确认的操作。"""
        self.pending = None
        return "已取消。"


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

    if ALLOWED_USERS and caller not in ALLOWED_USERS:
        # 只为指定账号操作 Mac：其他人打来时只说明一句就挂断
        log.warning("caller %s is not allowed, leaving", caller)
        session = AgentSession(tts=openai.TTS(base_url=GATEWAY_URL, api_key=GATEWAY_TOKEN, model="kokoro",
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
        stt=openai.STT(base_url=GATEWAY_URL, api_key=GATEWAY_TOKEN, model="sense-voice", language="zh",
                       use_realtime=False),
        llm=openai.LLM(base_url=GATEWAY_URL, api_key=GATEWAY_TOKEN, model=LLM_MODEL, reasoning_effort="none"),
        tts=openai.TTS(base_url=GATEWAY_URL, api_key=GATEWAY_TOKEN, model="kokoro", voice=TTS_VOICE or "default",
                       response_format="pcm"),
        turn_handling={
            "turn_detection": "vad",
            "endpointing": {"min_delay": float(os.environ.get("ENDPOINT_MIN_DELAY", "0.2")), "max_delay": 2.0},
            "interruption": {"enabled": True, "mode": "vad", "min_duration": 0.4},
        },
    )

    if poster:
        @session.on("conversation_item_added")
        def _on_item(ev: ConversationItemAddedEvent) -> None:
            item = ev.item
            role = getattr(item, "role", None)
            text = (getattr(item, "text_content", None) or "").strip()
            if role not in ("user", "assistant") or not text:
                return
            who = "🎙 你" if role == "user" else f"🔊 {DISPLAY_NAME}"
            asyncio.create_task(poster.send(f"{who}：{text}"))

    await session.start(agent=MacAgent(poster), room=ctx.room)
    await session.generate_reply(instructions="用一句话简短地打招呼，说明你可以帮忙操作这台 Mac。")


if __name__ == "__main__":
    if not ALLOWED_USERS:
        log.warning("ALLOWED_USERS 为空：任何人都能通过语音让 mac_bot 操作这台 Mac！")
    cli.run_app(server)
