"""真全双工语音 AI：把 LiveKit 通话桥接到 MiniCPM-o 4.5（llama-omni-server，经 model-gateway 的 WS /v1/duplex）。

和 bot/voice（语音识别 → 千问 → 语音合成）不同，这里是一个端到端语音模型，它一边听一边决定什么时候说话：
  - 用户的麦克风音频（16 kHz）每 1 秒一段送进模型，模型每段判断「听」还是「说」
  - 模型说话时边生成边返回 24 kHz 语音，播进 LiveKit 房间
  - 模型自己决定何时开口、何时停下；用户在 AI 说话时插话，会立即停止播放未播完的语音

调用方式：rtc-auth 在用户选择「真全双工」模式时 POST /v1/join，本服务随即加入对应的 LiveKit 房间。
GPU 上只有一个模型实例，同一时间只能有一路通话，忙时返回 409。

附带：
  - 发布 lk.agent.state（listening/speaking）和 lk.transcription 字幕，App 现有的通话界面直接可用
  - 用户说的话用简单的能量 VAD 切段，经 model-gateway 交给 SenseVoice 转写，用作字幕和通话记录
  - 通话记录以语音 AI 账号写回 Matrix 房间（m.notice，io.synneu.voice_transcript）
"""

import asyncio
import base64
import datetime
import hmac
import io
import json
import logging
import os
import time
import uuid
import wave
from pathlib import Path
from urllib.parse import quote

import httpx
import numpy as np
import uvicorn
import websockets
from fastapi import FastAPI, Header, HTTPException
from livekit import api, rtc
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("duplex-agent")

LK_URL = os.environ.get("LIVEKIT_URL", "ws://127.0.0.1:50002")
LK_KEY = os.environ["LIVEKIT_API_KEY"]
LK_SECRET = os.environ["LIVEKIT_API_SECRET"]
# 对方意外掉线后等多久（秒）；不超过 livekit.yaml 的 departure_timeout，否则房间先关闭
RECONNECT_GRACE = int(os.environ.get("RECONNECT_GRACE", "200"))
# 调用 /v1/join 需要的共享密钥（rtc-auth 也配置同一个值）
JOIN_SECRET = os.environ.get("DUPLEX_JOIN_SECRET") or LK_SECRET
GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://127.0.0.1:50004/v1").rstrip("/")
GATEWAY_TOKEN = os.environ.get("GATEWAY_TOKEN", "")
HS = os.environ.get("HOMESERVER_URL", "http://127.0.0.1:50000").rstrip("/")
MX_USER = os.environ.get("MATRIX_USER", "")
MX_PASSWORD = os.environ.get("MATRIX_PASSWORD", "")
STATE_DIR = Path(os.environ.get("STATE_DIR", "/state"))
SYSTEM_PROMPT = os.environ.get("DUPLEX_SYSTEM_PROMPT", "")  # 留空用模型默认提示词
PORT = int(os.environ.get("PORT", "50006"))
IDENTITY = MX_USER or "duplex-ai"

IN_RATE = 16000    # 模型输入
OUT_RATE = 24000   # 模型输出
CHUNK = IN_RATE    # 每段 1 秒
# 真实麦克风总有底噪；纯数字静音会让模型一直不开口（实测），所以给每段加一点点噪声
NOISE_FLOOR = 0.002
# AI 说话时，用户有声超过这么多帧（20 ms 一帧）就算插话
BARGE_IN_FRAMES = int(float(os.environ.get("BARGE_IN_SECONDS", "0.5")) / 0.02)

app = FastAPI(title="synneu duplex-agent")
http = httpx.AsyncClient(timeout=30)


# ── Matrix 通话记录 ─────────────────────────────────────────────────

class MatrixPoster:
    def __init__(self) -> None:
        self._token: str | None = None
        self._txn = int(time.time() * 1000)
        self._cache = STATE_DIR / "matrix_token_duplex"

    async def _login(self) -> str | None:
        if self._token:
            return self._token
        if self._cache.exists():
            self._token = self._cache.read_text().strip()
            return self._token
        if not (MX_USER and MX_PASSWORD):
            return None
        r = await http.post(f"{HS}/_matrix/client/v3/login", json={
            "type": "m.login.password",
            "identifier": {"type": "m.id.user", "user": MX_USER},
            "password": MX_PASSWORD,
            "initial_device_display_name": "duplex-agent",
        })
        if r.status_code != 200:
            log.warning("matrix login failed: %s", r.text)
            return None
        self._token = r.json()["access_token"]
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self._cache.write_text(self._token)
        return self._token

    async def join(self, room_id: str) -> None:
        token = await self._login()
        if token:
            await http.post(f"{HS}/_matrix/client/v3/join/{quote(room_id)}",
                            headers={"Authorization": f"Bearer {token}"}, json={})

    async def send(self, room_id: str | None, body: str) -> None:
        token = await self._login() if room_id else None
        if not token:
            return
        self._txn += 1
        r = await http.put(
            f"{HS}/_matrix/client/v3/rooms/{quote(room_id)}/send/m.room.message/dx{self._txn}",
            headers={"Authorization": f"Bearer {token}"},
            json={"msgtype": "m.notice", "body": body, "io.synneu.voice_transcript": True},
        )
        if r.status_code == 401:
            self._token = None
            self._cache.unlink(missing_ok=True)
        elif r.status_code != 200:
            log.warning("matrix send failed %s: %s", r.status_code, r.text[:200])


poster = MatrixPoster()


# ── 用户语音切段（能量 VAD）→ 转写 ──────────────────────────────────

class UserSegmenter:
    """20 ms 一帧算能量，自适应噪声底；连续 0.6 s 安静就认为一句话说完。"""

    FRAME = 320  # 20 ms @ 16 kHz

    def __init__(self) -> None:
        self.noise = 0.003
        self.buf: list[np.ndarray] = []
        self.speech_frames = 0
        self.silence_frames = 0
        self.speaking = False
        self.voiced_frames = 0  # 当前这句话里有声的帧数（判断插话用）
        self._rest = np.zeros(0, np.float32)

    def feed(self, pcm: np.ndarray) -> list[np.ndarray]:
        """返回本次切出的完整语音段。"""
        out = []
        pcm = np.concatenate([self._rest, pcm])
        n = len(pcm) // self.FRAME
        self._rest = pcm[n * self.FRAME:]
        for i in range(n):
            f = pcm[i * self.FRAME:(i + 1) * self.FRAME]
            rms = float(np.sqrt(np.mean(f * f)) + 1e-9)
            is_speech = rms > max(0.012, self.noise * 3)
            if not is_speech:
                self.noise = 0.98 * self.noise + 0.02 * rms
            if self.speaking:
                self.buf.append(f)
                self.voiced_frames += is_speech
                self.silence_frames = 0 if is_speech else self.silence_frames + 1
                if self.silence_frames >= 30:  # 0.6 s
                    seg = np.concatenate(self.buf)
                    self.buf, self.speaking = [], False
                    if len(seg) >= IN_RATE * 0.5:
                        out.append(seg)
            else:
                self.buf.append(f)
                self.buf = self.buf[-10:]  # 保留 0.2 s 前导
                self.speech_frames = self.speech_frames + 1 if is_speech else 0
                if self.speech_frames >= 4:  # 80 ms 连续有声
                    self.speaking, self.silence_frames, self.voiced_frames = True, 0, self.speech_frames
        return out


async def transcribe(seg: np.ndarray) -> str:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(IN_RATE)
        w.writeframes((np.clip(seg, -1, 1) * 32767).astype(np.int16).tobytes())
    try:
        r = await http.post(f"{GATEWAY_URL}/audio/transcriptions", files={"file": ("u.wav", buf.getvalue())},
                            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"})
        r.raise_for_status()
        return (r.json().get("text") or "").strip()
    except Exception as e:  # noqa: BLE001 —— 转写失败只影响字幕
        log.warning("transcribe failed: %s", e)
        return ""


# ── 一路通话 ────────────────────────────────────────────────────────

class DuplexCall:
    def __init__(self, room_name: str, matrix_room: str | None, caller: str) -> None:
        self.room_name = room_name
        self.matrix_room = matrix_room
        self.caller = caller
        self.room = rtc.Room()
        self.source = rtc.AudioSource(OUT_RATE, 1, queue_size_ms=400)
        self.playback: asyncio.Queue[np.ndarray] = asyncio.Queue()
        self.ws = None
        self.done = asyncio.Event()
        self.lost = False  # 对方掉线，正在等他重连
        self.ai_speaking = False
        self.turn_text = ""
        self.segment_id = ""
        self.user_seg = UserSegmenter()
        # 插话：模型自己经常不肯停（实测连说 49 秒不理会“请暂停”），所以由这里判断：
        # AI 说话时用户持续开口 ≥ BARGE_IN_FRAMES → 立刻停播，并在用户说完之前的每一段都带 force_listen，
        # 让模型只听不说；用户说完后恢复正常，模型针对新的话来回应。期间到达的旧回答一律丢弃。
        self.barge = False
        self.play_gen = 0  # 打断时 +1，播放循环看到变化就丢掉手里正在播的那段
        self.stats = {"chunks": 0, "speak": 0, "started": time.time()}
        self.levels: list[float] = []  # 每段输入的音量（RMS），每 10 段汇总打印一次，排查麦克风音量过低

    # LiveKit ----------------------------------------------------------
    def _token(self) -> str:
        return (
            api.AccessToken(LK_KEY, LK_SECRET)
            .with_identity(IDENTITY)
            .with_name("全双工语音")
            .with_kind("agent")
            .with_ttl(datetime.timedelta(hours=6))
            .with_grants(api.VideoGrants(room_join=True, room=self.room_name, can_publish=True,
                                         can_subscribe=True, can_publish_data=True,
                                         can_update_own_metadata=True))
            .to_jwt()
        )

    async def _set_state(self, state: str) -> None:
        try:
            await self.room.local_participant.set_attributes({"lk.agent.state": state})
        except Exception as e:  # noqa: BLE001
            log.warning("set agent state failed: %s", e)

    async def _caption(self, text: str, *, agent: bool, seg: str, final: bool) -> None:
        attrs = {"lk.segment_id": seg, "lk.transcription_final": "true" if final else "false"}
        try:
            w = await self.room.local_participant.stream_text(
                topic="lk.transcription", attributes=attrs,
                sender_identity=None if agent else self.caller,
            )
            await w.write(text)
            await w.aclose()
        except Exception as e:  # noqa: BLE001
            log.debug("caption failed: %s", e)

    async def run(self) -> None:
        try:
            await self._run()
        except Exception:
            log.exception("call failed")
        finally:
            await self._close()

    async def _run(self) -> None:
        caller_track: asyncio.Future[rtc.Track] = asyncio.get_running_loop().create_future()

        uplink: asyncio.Task | None = None
        leaving: asyncio.TimerHandle | None = None

        @self.room.on("participant_connected")
        def _on_back(p: rtc.RemoteParticipant) -> None:
            nonlocal leaving
            if p.identity == self.caller and leaving:
                log.info("caller is back")
                leaving.cancel()
                leaving = None
                self.lost = False

        @self.room.on("track_subscribed")
        def _on_track(track: rtc.Track, pub, participant: rtc.RemoteParticipant) -> None:
            if participant.identity == self.caller and track.kind == rtc.TrackKind.KIND_AUDIO:
                nonlocal uplink
                if not caller_track.done():
                    caller_track.set_result(track)
                elif uplink:  # 断线重连后是一条新的音轨
                    uplink.cancel()
                    uplink = asyncio.create_task(self._uplink(track))

        @self.room.on("participant_disconnected")
        def _on_left(p: rtc.RemoteParticipant) -> None:
            nonlocal leaving
            if p.identity != self.caller:
                return
            if p.disconnect_reason == rtc.DisconnectReason.CLIENT_INITIATED:
                log.info("caller left")
                self.done.set()
            elif leaving is None and p.disconnect_reason != rtc.DisconnectReason.DUPLICATE_IDENTITY:
                # 网络中断（换 Wi-Fi、丢失 IPv6）：等对方重连，超时才结束，让出唯一的一路
                log.info("caller lost (%s), waiting %ds", p.disconnect_reason, RECONNECT_GRACE)
                self.lost = True
                leaving = asyncio.get_running_loop().call_later(RECONNECT_GRACE, self.done.set)

        @self.room.on("disconnected")
        def _on_disc(*_) -> None:
            self.done.set()

        await self.room.connect(LK_URL, self._token())
        track = rtc.LocalAudioTrack.create_audio_track("duplex-ai", self.source)
        await self.room.local_participant.publish_track(
            track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
        await self._set_state("initializing")
        if self.matrix_room:
            asyncio.create_task(poster.join(self.matrix_room))
        for p in self.room.remote_participants.values():
            for pub in p.track_publications.values():
                if p.identity == self.caller and pub.track and pub.kind == rtc.TrackKind.KIND_AUDIO and not caller_track.done():
                    caller_track.set_result(pub.track)

        self.ws = await websockets.connect(
            f"{GATEWAY_URL.replace('http', 'ws', 1)}/duplex", max_size=None, ping_interval=None, compression=None,
            additional_headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"})
        init = {"type": "session.init", "payload": {"mode": "full_duplex", "config": {}}}
        if SYSTEM_PROMPT:
            init["payload"]["system_prompt"] = SYSTEM_PROMPT
        await self.ws.send(json.dumps(init))
        while True:
            m = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=120))
            if m.get("type") == "session.created":
                break
            if m.get("type") in ("error", "session.closed"):
                raise RuntimeError(f"omni session.init failed: {m}")
        ended = asyncio.create_task(self.done.wait())
        await asyncio.wait({caller_track, ended}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
        ended.cancel()
        if self.done.is_set():
            return
        if not caller_track.done():
            raise TimeoutError("caller has no audio track")
        track = caller_track.result()
        log.info("session ready (room=%s caller=%s)", self.room_name, self.caller)
        await self._set_state("listening")

        tasks = [
            asyncio.create_task(self._downlink()),
            asyncio.create_task(self._player()),
        ]
        uplink = asyncio.create_task(self._uplink(track))
        await self.done.wait()
        for t in (*tasks, uplink):
            t.cancel()

    async def _uplink(self, track: rtc.Track) -> None:
        """用户音频 → 每 1 秒一段送进模型；同时切段转写。"""
        buf = np.zeros(0, np.float32)
        rng = np.random.default_rng()
        async for ev in rtc.AudioStream(track, sample_rate=IN_RATE, num_channels=1):
            pcm = np.frombuffer(ev.frame.data, dtype=np.int16).astype(np.float32) / 32768.0
            buf = np.concatenate([buf, pcm])
            segs = self.user_seg.feed(pcm)
            if (self.ai_speaking and not self.barge and self.user_seg.speaking
                    and self.user_seg.voiced_frames >= BARGE_IN_FRAMES):
                await self._barge_in()
            for seg in segs:
                log.info("user segment %.1fs ended (chunk %d + %.2fs)", len(seg) / IN_RATE, self.stats["chunks"], len(buf) / IN_RATE)
                asyncio.create_task(self._user_said(seg))
            while len(buf) >= CHUNK:
                chunk, buf = buf[:CHUNK], buf[CHUNK:]
                self.levels.append(float(np.sqrt(np.mean(chunk * chunk))))
                if len(self.levels) >= 10:
                    lv = np.array(self.levels)
                    log.info("input level chunks %d-%d: rms mean %.4f max %.4f (peak %.3f)",
                             self.stats["chunks"] - 8, self.stats["chunks"] + 1, lv.mean(), lv.max(),
                             float(np.abs(chunk).max()))
                    self.levels.clear()
                chunk = chunk + rng.normal(0, NOISE_FLOOR, CHUNK).astype(np.float32)
                self.stats["chunks"] += 1
                log.debug("chunk %d sent rms=%.4f", self.stats["chunks"], float(np.sqrt(np.mean(chunk * chunk))))
                inp = {
                    "audio": base64.b64encode(chunk.astype(np.float32).tobytes()).decode(),
                    "input_id": str(self.stats["chunks"]),
                }
                if self.barge:
                    inp["force_listen"] = True
                    if not self.user_seg.speaking:  # 用户已经说完：这一段之后让模型回应
                        self.barge = False
                        log.info("barge-in done after chunk %d", self.stats["chunks"])
                await self.ws.send(json.dumps({"type": "input.append", "input": inp}))

    async def _user_said(self, seg: np.ndarray) -> None:
        text = await transcribe(seg)
        if not text:
            return
        await self._caption(text, agent=False, seg=f"u{uuid.uuid4().hex[:8]}", final=True)
        await poster.send(self.matrix_room, f"🎙 你：{text}")

    async def _downlink(self) -> None:
        """模型输出：文字（字幕）、语音（播放）、listen（AI 停下来听）。"""
        async for raw in self.ws:
            m = json.loads(raw)
            typ, kind = m.get("type"), m.get("kind")
            log.debug("omni %s %s +%.2fs", typ, kind, time.time() - self.stats["started"])
            if typ == "response.output.delta" and kind in ("text", "audio") and self.barge:
                continue  # 被打断的旧回答，丢弃
            if typ == "response.output.delta" and kind == "text":
                if not self.ai_speaking:
                    await self._start_turn()
                self.turn_text += m.get("text", "")
                await self._caption(m.get("text", ""), agent=True, seg=self.segment_id, final=False)
            elif typ == "response.output.delta" and kind == "audio":
                if not self.ai_speaking:
                    await self._start_turn()
                a = np.frombuffer(base64.b64decode(m["audio"]), dtype=np.float32)
                await self.playback.put(a)
            elif typ == "response.output.delta" and kind == "listen":
                if self.ai_speaking:
                    await self._end_turn(interrupted=self.user_seg.speaking)
            elif typ in ("error", "session.closed"):
                log.warning("omni: %s", str(m)[:300])
                self.done.set()
                return

    async def _barge_in(self) -> None:
        self.barge = True
        log.info("barge-in at chunk %d (voiced %.2fs)", self.stats["chunks"], self.user_seg.voiced_frames * 0.02)
        await self._end_turn(interrupted=True)

    async def _start_turn(self) -> None:
        self.ai_speaking = True
        self.turn_text = ""
        self.segment_id = f"a{uuid.uuid4().hex[:8]}"
        self.stats["speak"] += 1
        log.info("turn %d start after chunk %d", self.stats["speak"], self.stats["chunks"])
        await self._set_state("speaking")

    async def _end_turn(self, interrupted: bool) -> None:
        self.ai_speaking = False
        if interrupted:
            # 用户正在说话时模型转为「听」：丢掉还没播完的语音，实现打断
            self.play_gen += 1
            while not self.playback.empty():
                self.playback.get_nowait()
            self.source.clear_queue()
        text = self.turn_text.strip()
        await self._caption("", agent=True, seg=self.segment_id, final=True)
        await self._set_state("listening")
        if text:
            await poster.send(self.matrix_room, f"🔊 AI：{text}" + (" …（被打断）" if interrupted else ""))

    async def _player(self) -> None:
        """24 kHz float32 → 20 ms 一帧推给 LiveKit。"""
        n = OUT_RATE // 50
        while True:
            a = await self.playback.get()
            gen = self.play_gen
            pcm = (np.clip(a, -1, 1) * 32767).astype(np.int16)
            for i in range(0, len(pcm), n):
                if gen != self.play_gen:
                    break
                f = pcm[i:i + n]
                if len(f) < n:
                    f = np.pad(f, (0, n - len(f)))
                await self.source.capture_frame(rtc.AudioFrame(f.tobytes(), OUT_RATE, 1, n))

    async def _close(self) -> None:
        if self.ai_speaking and self.turn_text.strip():
            await poster.send(self.matrix_room, f"🔊 AI：{self.turn_text.strip()}")
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            await self.room.disconnect()
        except Exception:  # noqa: BLE001
            pass
        dur = time.time() - self.stats["started"]
        log.info("call ended (room=%s, %.0fs, %d chunks, %d turns)", self.room_name, dur,
                 self.stats["chunks"], self.stats["speak"])


# ── HTTP：由 rtc-auth 调用 ──────────────────────────────────────────

class JoinRequest(BaseModel):
    room: str                      # LiveKit 房间名
    caller: str                    # 发起人的 LiveKit identity（Matrix 用户 ID）
    matrix_room_id: str | None = None


current: DuplexCall | None = None
lock = asyncio.Lock()


@app.get("/health")
async def health():
    return {"ok": True, "busy": current is not None}


@app.post("/v1/join")
async def join(req: JoinRequest, authorization: str = Header("")):
    global current
    if not hmac.compare_digest(authorization.encode(), f"Bearer {JOIN_SECRET}".encode()):
        raise HTTPException(401, "bad secret")
    async with lock:
        if current is not None:
            if current.room_name == req.room and current.caller == req.caller:
                return {"ok": True, "already": True}
            if current.caller == req.caller and current.lost:
                # 上一通掉线后还在等他重连，而他重新拨打了：结束上一通
                log.info("same caller redialled, ending room=%s", current.room_name)
                current.done.set()
                for _ in range(50):
                    if current is None:
                        break
                    await asyncio.sleep(0.1)
        if current is not None:
            raise HTTPException(409, "真全双工通话正忙（GPU 上同一时间只能有一路），请稍后再试或使用标准语音")
        call = DuplexCall(req.room, req.matrix_room_id, req.caller)
        current = call

    async def runner() -> None:
        global current
        try:
            await call.run()
        finally:
            current = None

    asyncio.create_task(runner())
    log.info("join: room=%s caller=%s matrix=%s", req.room, req.caller, req.matrix_room_id)
    return {"ok": True}


if __name__ == "__main__":
    uvicorn.run(app, host=os.environ.get("HOST", "0.0.0.0"), port=PORT, log_level="warning")
