"""语音端：LiveKit Agents worker（断句 → 识别 → 模型 → 合成，支持随时打断）。在 bot 目录下运行：

  python -m voice.agent start      # 正式运行
  python -m voice.agent dev        # 开发模式（热重载、详细日志）

- rtc-auth 按房间里的 AI 账号派发（profile 的 voice.agent_name 对应 docker-compose.yml 的 VOICE_AGENTS），以本 bot 的身份入房；
- 识别、合成、模型都通过模型网关，本机只跑断句（VAD）；profile 写了 voice.live 时改用 Gemini Live 直接听和说，见 live_agent.py；
- 只聊天的 bot（@voice）谁都能打；能操作本机的 bot（@mac、@ubuntu）只接听指定账号的电话，见 operator_agents.py；
- 通话文字记录发回发起通话的 Matrix 房间。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os

import httpx
from livekit import rtc
from livekit.agents import (
    Agent, AgentServer, AgentSession, CloseEvent, ConversationItemAddedEvent, JobContext, JobProcess, JobRequest, cli,
)
from livekit.plugins import openai, silero

from core.matrix import Matrix
from core.settings import (
    BRAIN, DISPLAY_NAME, GATEWAY_TOKEN, GATEWAY_URL, LLM_MODEL, MX_USER, OPERATOR, ALLOWED_USERS, PROFILE, SYSTEM_PROMPT, VOICE,
)

if OPERATOR:
    from agents.notify import set_notify_room
    from tools import screen_capture
    from voice import operator_agents
    from voice.screen_share import ScreenShare
LIVE = VOICE.get("live") or ""
if LIVE:
    if BRAIN not in ("zeroclaw", "claude"):
        raise SystemExit("voice.live 要和 brain: zeroclaw 或 claude 一起用")
    from voice import live_agent
elif BRAIN == "claude":
    raise SystemExit("brain: claude 的通话要设置 voice.live（VOICE_LIVE_MODEL）")
if BRAIN == "claude":
    from voice.claude_voice import ClaudeLiveAgent

log = logging.getLogger("bot.voice")
logging.getLogger().handlers.clear()         # livekit 有自己的日志输出（子进程的也由它转发），避免每行出现两次
TTS_VOICE = os.environ.get("TTS_VOICE", "")  # 空 = speech 服务的默认说话人
ZEROCLAW = BRAIN == "zeroclaw"
if not VOICE.get("agent_name"):
    raise SystemExit(f"profiles/{PROFILE}.yaml 没有 voice.agent_name：这个 bot 不接听通话")


class TranscriptPoster:
    """把通话文字记录、工具执行情况、截图发回发起通话的 Matrix 房间（以本 bot 的身份）。"""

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
    if LIVE:
        return
    # min_silence_duration：静音多久算一句话结束（默认 0.55s）；越小响应越快，但越容易把停顿当成说完
    proc.userdata["vad"] = silero.VAD.load(min_silence_duration=float(os.environ.get("VAD_MIN_SILENCE", "0.35")))


async def on_request(req: JobRequest) -> None:
    await req.accept(identity=MX_USER, name=DISPLAY_NAME)


def make_tts() -> openai.TTS:
    return openai.TTS(base_url=GATEWAY_URL, api_key=GATEWAY_TOKEN, model="tts", voice=TTS_VOICE or "default", response_format="pcm")


# host / port：worker 的健康检查，只给本机用
# 默认按 CPU 占用决定接不接电话：机器上有别的程序在忙时就没人接听。这里是个人服务器，改为只按通话数量，同时最多 4 路
server = AgentServer(setup_fnc=prewarm, num_idle_processes=1, load_fnc=lambda s: len(s.active_jobs) / 4, load_threshold=0.99,
                     host="127.0.0.1", port=int(os.environ.get("AGENT_HTTP_PORT", "50008")))


@server.rtc_session(agent_name=VOICE["agent_name"], on_request=on_request)
async def entrypoint(ctx: JobContext) -> None:
    meta = {}
    try:
        meta = json.loads(ctx.job.metadata or "{}")
    except json.JSONDecodeError:
        pass
    caller, matrix_room = meta.get("user_id"), meta.get("matrix_room_id")
    log.info("job room=%s matrix_room=%s caller=%s", ctx.room.name, matrix_room, caller)

    if OPERATOR and caller not in ALLOWED_USERS:
        # 能操作本机的 bot 只为指定账号服务：其他人打来时只说明一句就挂断
        log.warning("caller %s is not allowed, leaving", caller)
        if LIVE:
            await ctx.delete_room()
            ctx.shutdown()
            return
        session = AgentSession(tts=make_tts())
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

    session = AgentSession(llm=live_agent.make_model(LIVE)) if LIVE else AgentSession(
        vad=ctx.proc.userdata["vad"],
        stt=openai.STT(base_url=GATEWAY_URL, api_key=GATEWAY_TOKEN, model="stt", language="zh", use_realtime=False),
        llm=openai.LLM(base_url=GATEWAY_URL, api_key=GATEWAY_TOKEN, model=LLM_MODEL, reasoning_effort="none"),
        tts=make_tts(),
        turn_handling={
            "turn_detection": "vad",
            "endpointing": {"min_delay": float(os.environ.get("ENDPOINT_MIN_DELAY", "0.2")), "max_delay": 2.0},
            "interruption": {"enabled": True, "mode": "vad", "min_duration": 0.4},
            # ZeroClaw 会执行操作：不能在用户说完之前抢先生成（预生成时 on_user_turn_completed 还没运行，拿不到这句话）
            **({"preemptive_generation": {"enabled": False}} if ZEROCLAW else {}),
        },
    )

    if LIVE:
        agent = (ClaudeLiveAgent if BRAIN == "claude" else live_agent.LiveAgent)(poster, caller)
        if BRAIN == "claude" and matrix_room:
            set_notify_room(matrix_room)       # 完整的回答由文字端发到这个会话
        session.on("user_input_transcribed", agent.heard)
        ctx.add_shutdown_callback(agent.aclose)
    elif ZEROCLAW:
        agent = operator_agents.ZeroClawVoiceAgent(poster, caller)
        ctx.add_shutdown_callback(agent.aclose)
    elif OPERATOR:
        agent = operator_agents.LocalAgent(poster, caller)
    else:
        agent = Agent(instructions=SYSTEM_PROMPT)

    share = None
    if OPERATOR and screen_capture.available():
        async def note(text: str) -> None:
            if poster:
                await poster.send(text, tool=True)

        def say(text: str) -> None:
            if LIVE:
                saying.append(asyncio.create_task(agent.tell(f"告诉用户：{text}")))
            else:
                session.say(text)
        saying: list[asyncio.Task] = []
        share = agent.screen = ScreenShare(ctx.room, caller, note, say)
        ctx.add_shutdown_callback(share.aclose)

        @session.on("agent_state_changed")
        def _on_state(ev) -> None:
            share.speaking = ev.new_state == "speaking"

    @session.on("conversation_item_added")
    def _on_item(ev: ConversationItemAddedEvent) -> None:
        item = ev.item
        role = getattr(item, "role", None)
        text = (getattr(item, "text_content", None) or "").strip()
        if role not in ("user", "assistant") or not text:
            return
        # 每轮延迟：用户侧 = 断句 / 转写耗时；AI 侧 = 模型首字、合成首包
        m = {k: round(v, 3) for k, v in (getattr(item, "metrics", None) or {}).items() if k.endswith(("_delay", "_ttft", "_ttfb"))}
        log.info("turn %s: %s %s", role, text[:60], m)
        if role == "assistant" and OPERATOR and not ZEROCLAW and not LIVE:
            asyncio.create_task(operator_agents.check_claim(session, agent, text))
        if poster:
            if getattr(item, "interrupted", False):
                text += " …（被打断）"
            who = "🎙 你" if role == "user" else f"🔊 {DISPLAY_NAME if OPERATOR else 'AI'}"
            asyncio.create_task(poster.send(f"{who}：{text}"))

    @session.on("close")
    def _on_close(ev: CloseEvent) -> None:
        # 对方挂断：房间会为掉线重连保留几分钟，这里主动收掉，否则马上重拨会进到没有 AI 应答的旧房间
        async def end() -> None:
            if not any(p.identity != caller and p.kind == rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD
                       for p in ctx.room.remote_participants.values()):
                await ctx.delete_room()
            ctx.shutdown(reason=f"session closed: {ev.reason}")
        closing.append(asyncio.create_task(end()))

    closing: list[asyncio.Task] = []
    await session.start(agent=agent, room=ctx.room)
    if share:
        await share.setup()
    greeting = VOICE.get("greeting") or f"你好，我是{DISPLAY_NAME}。"
    if LIVE:
        await agent.tell(f"电话刚接通。只说这一句，然后等用户说话：{greeting}")
    else:
        await session.say(greeting)


if __name__ == "__main__":
    cli.run_app(server)
