"""语音 AI：LiveKit Agents worker（级联式 VAD → STT → LLM → TTS，支持随时打断）。

- 由 rtc-auth 签发的令牌里的 RoomAgentDispatch 派发进房间（agent_name=voice-ai）
- 以独立身份 @voice:synneu.io 加入房间（与它的 Matrix 账号一致）
- STT/TTS 走本地 speech 服务（OpenAI 兼容接口），LLM 走宿主机 Ollama
- 如果通话是从某个 Matrix 房间发起的，会把对话文字记录以 @voice 的身份发回该房间
"""

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from urllib.parse import quote

import httpx
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    ConversationItemAddedEvent,
    JobContext,
    JobProcess,
    JobRequest,
    cli,
)
from livekit.plugins import openai, silero

log = logging.getLogger("voice-agent")

AGENT_NAME = os.environ.get("AGENT_NAME", "voice-ai")
SPEECH_BASE_URL = os.environ.get("SPEECH_BASE_URL", "http://127.0.0.1:8091/v1")
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "http://127.0.0.1:11434/v1")
LLM_MODEL = os.environ.get("LLM_MODEL", "qwen3.5:9b")
TTS_VOICE = os.environ.get("TTS_VOICE", "")  # 空 = speech 服务的默认说话人
HS = os.environ.get("HOMESERVER_URL", "http://127.0.0.1:50000").rstrip("/")
MX_USER = os.environ.get("MATRIX_USER", "")
MX_PASSWORD = os.environ.get("MATRIX_PASSWORD", "")
STATE_DIR = Path(os.environ.get("STATE_DIR", "/state"))

INSTRUCTIONS = """你是 synneu 私有通信网络里的语音助手，正在和用户实时语音通话。
- 回答要口语化、简短（通常一两句话），像打电话一样自然；
- 不要使用 Markdown、列表、表情符号或代码块，因为你的回答会被直接念出来；
- 用户说中文就用中文回答，说英文就用英文回答。"""


# ── Matrix：把通话文字记录发回房间（可选） ─────────────────────────────


class MatrixPoster:
    def __init__(self) -> None:
        self._token: str | None = None
        self._http = httpx.AsyncClient(timeout=10)
        self._txn = int(time.time() * 1000)

    async def _login(self) -> str | None:
        if self._token:
            return self._token
        cache = STATE_DIR / "matrix_token"
        if cache.exists():
            self._token = cache.read_text().strip()
            return self._token
        if not (MX_USER and MX_PASSWORD):
            return None
        r = await self._http.post(
            f"{HS}/_matrix/client/v3/login",
            json={
                "type": "m.login.password",
                "identifier": {"type": "m.id.user", "user": MX_USER},
                "password": MX_PASSWORD,
                "initial_device_display_name": "voice-agent",
            },
        )
        if r.status_code != 200:
            log.warning("matrix login failed: %s", r.text)
            return None
        self._token = r.json()["access_token"]
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(self._token)
        return self._token

    async def ensure_joined(self, room_id: str) -> None:
        token = await self._login()
        if token:
            await self._http.post(
                f"{HS}/_matrix/client/v3/join/{quote(room_id)}",
                headers={"Authorization": f"Bearer {token}"},
                json={},
            )

    async def send(self, room_id: str, body: str) -> None:
        token = await self._login()
        if not token:
            return
        self._txn += 1
        r = await self._http.put(
            f"{HS}/_matrix/client/v3/rooms/{quote(room_id)}/send/m.room.message/{self._txn}",
            headers={"Authorization": f"Bearer {token}"},
            json={"msgtype": "m.notice", "body": body, "io.synneu.voice_transcript": True},
        )
        if r.status_code == 401:  # token 失效：清掉缓存，下次重新登录
            self._token = None
            (STATE_DIR / "matrix_token").unlink(missing_ok=True)
        elif r.status_code != 200:
            log.warning("matrix send failed %s: %s", r.status_code, r.text)


# ── LiveKit worker ──────────────────────────────────────────────────


def prewarm(proc: JobProcess) -> None:
    # min_silence_duration：静音多久算一句话结束（默认 0.55s）；越小响应越快，但越容易把停顿当成说完
    proc.userdata["vad"] = silero.VAD.load(min_silence_duration=float(os.environ.get("VAD_MIN_SILENCE", "0.35")))


async def on_request(req: JobRequest) -> None:
    # 以与 Matrix 账号一致的身份加入房间
    await req.accept(identity=MX_USER or "voice-ai", name="语音助手")


server = AgentServer(setup_fnc=prewarm, num_idle_processes=1, port=int(os.environ.get("AGENT_HTTP_PORT", "50007")))


@server.rtc_session(agent_name=AGENT_NAME, on_request=on_request)
async def entrypoint(ctx: JobContext) -> None:
    meta = {}
    try:
        meta = json.loads(ctx.job.metadata or "{}")
    except json.JSONDecodeError:
        pass
    matrix_room = meta.get("matrix_room_id")
    log.info("job room=%s matrix_room=%s user=%s", ctx.room.name, matrix_room, meta.get("user_id"))

    session = AgentSession(
        vad=ctx.proc.userdata["vad"],
        stt=openai.STT(base_url=SPEECH_BASE_URL, api_key="local", model="sense-voice", language="zh",
                       use_realtime=False),
        llm=openai.LLM(base_url=LLM_BASE_URL, api_key="ollama", model=LLM_MODEL, reasoning_effort="none"),
        tts=openai.TTS(base_url=SPEECH_BASE_URL, api_key="local", model="kokoro", voice=TTS_VOICE or "default",
                       response_format="pcm"),
        turn_handling={
            "turn_detection": "vad",
            "endpointing": {"min_delay": float(os.environ.get("ENDPOINT_MIN_DELAY", "0.2")), "max_delay": 2.0},
            "interruption": {"enabled": True, "mode": "vad", "min_duration": 0.4},
        },
    )

    @session.on("conversation_item_added")
    def _log_turn(ev: ConversationItemAddedEvent) -> None:
        if getattr(ev.item, "role", None) not in ("user", "assistant"):
            return
        # 每轮延迟：用户侧 = 断句/转写耗时；AI 侧 = LLM 首 token、TTS 首包
        m = {k: round(v, 3) for k, v in (getattr(ev.item, "metrics", None) or {}).items()
             if k.endswith(("_delay", "_ttft", "_ttfb"))}
        log.info("turn %s: %s %s", getattr(ev.item, "role", "?"), (getattr(ev.item, "text_content", "") or "")[:60], m)

    if matrix_room:
        poster = MatrixPoster()
        await poster.ensure_joined(matrix_room)

        @session.on("conversation_item_added")
        def _on_item(ev: ConversationItemAddedEvent) -> None:
            item = ev.item
            text = (getattr(item, "text_content", None) or "").strip()
            if not text or getattr(item, "role", None) not in ("user", "assistant"):
                return
            who = "🎙 你" if item.role == "user" else "🔊 AI"
            if getattr(item, "interrupted", False):
                text += " …（被打断）"
            asyncio.create_task(poster.send(matrix_room, f"{who}：{text}"))

    await session.start(agent=Agent(instructions=INSTRUCTIONS), room=ctx.room)
    await session.generate_reply(instructions="用一句话简短地向用户打招呼，问有什么可以帮忙。")


if __name__ == "__main__":
    cli.run_app(server)
