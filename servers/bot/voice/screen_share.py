"""通话中“看屏幕”：把本机屏幕（@ubuntu 是它的虚拟桌面）作为一路视频发布到通话房间。只能看，不能在画面上点；让 AI 点见 tools/pointer.py。

- 默认关闭；拨打电话的人点 App 里的“看屏幕”（RPC io.synneu.screen）或说“给我看屏幕”才开始，挂断、断线或说“关掉屏幕”就停；
- 只有允许操作本机的账号（ALLOWED_USERS）能收到画面：房间里有其他人时，他们只能听到声音；
- 看屏幕时可以再打开“电脑声音”（RPC io.synneu.screen_audio，默认关），画面关掉时一起停；AI 说话时自动调低；
- 本 bot 的参与者属性 io.synneu.screen = off / on 告诉 App 是否支持、当前是否打开。没有这个属性就不显示按钮。
  声音同理，用 io.synneu.screen_audio。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import time
from typing import Awaitable, Callable

from livekit import rtc

from core.settings import ALLOWED_USERS
from policy import audit
from tools import screen_capture as sc

log = logging.getLogger("bot.screen")
KEY = "io.synneu.screen"
AUDIO_KEY = "io.synneu.screen_audio"
DUCK = 0.15                  # AI 说话时电脑声音的音量
IDLE_FRAME_SECONDS = 1.0     # 画面不变时也每秒补发一帧：新加入或丢包的一端能尽快看到画面

_WHAT = r"(屏幕|桌面|画面|显示器)"
_TAIL = r"(吧|呀|啊|一下|好吗|可以吗)*[。！？!?，,\s]*$"
_HEAD = r"^\s*(嗯|好的?|那|请|麻烦你?|帮我|你|现在|能不能|可以)*[，,\s]*"
OFF_RE = re.compile(_HEAD + rf"((关掉?|关闭|停止|结束|不要?|别)(再)?(看|显示|共享|分享|传|传输|投)?(你的|电脑|实时|共享的?)*{_WHAT}(共享|分享|传输)?(了|关掉|关了)?"
                    rf"|把(你的|电脑|实时)*{_WHAT}(共享|分享)?(关掉|关了|关闭|停掉))" + _TAIL)
ON_RE = re.compile(_HEAD + rf"((让我|给我|我要|我想)(看看?|看一下|看一看|显示)(你的|电脑的?|实时的?|mac的?)*{_WHAT}"
                   rf"|(打开|开始|开启)?(共享|分享)(你的|电脑的?|实时的?)*{_WHAT}|(打开|开始|开启){_WHAT}(共享|分享))" + _TAIL, re.I)


def voice_command(text: str) -> bool | None:
    """整句话就是要求打开 / 关闭画面时返回 True / False；其他内容（例如“打开屏幕使用时间设置”）返回 None。"""
    if OFF_RE.match(text):
        return False
    return True if ON_RE.match(text) else None


def fade(data: bytes, start: float, goal: float) -> tuple[bytes, float]:
    """调音量，从 start 渐变到 goal（全程约 0.2 秒）。返回（声音，这一段结束时的音量）。"""
    if start == goal == 1.0:
        return data, goal
    import numpy as np
    a = np.frombuffer(data, np.int16).reshape(-1, sc.AUDIO_CHANNELS)
    step = 5.0 / sc.AUDIO_RATE * (1 if goal > start else -1)
    g = start + step * np.arange(1, len(a) + 1)
    g = np.minimum(g, goal) if goal > start else np.maximum(g, goal)
    return (a * g[:, None]).astype(np.int16).tobytes(), float(g[-1])


class ScreenShare:
    def __init__(self, room: rtc.Room, caller: str, note: Callable[[str], Awaitable[None]] | None = None,
                 say: Callable[[str], object] | None = None) -> None:
        self.room, self.caller, self.note, self.say = room, caller, note, say
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._pub: rtc.LocalTrackPublication | None = None
        self._source: rtc.VideoSource | None = None
        self._cap: sc.MacCapture | sc.DesktopCapture | sc.TestCapture | None = None
        self._awake: subprocess.Popen | None = None
        self.speaking = False                          # AI 正在说话，由 voice/agent.py 设置
        self._audio: sc.MacAudio | sc.TestAudio | None = None
        self._audio_pub: rtc.LocalTrackPublication | None = None
        self._audio_source: rtc.AudioSource | None = None
        self._audio_task: asyncio.Task | None = None
        self._bg: set[asyncio.Task] = set()

    @property
    def on(self) -> bool:
        return self._pub is not None

    async def setup(self) -> None:
        """通话开始时调用：登记 App 的开关，并告诉 App 支持看屏幕。"""
        lp = self.room.local_participant
        lp.register_rpc_method(KEY, self._rpc)
        self.room.on("participant_connected", lambda p: self._apply_permissions())
        self.room.on("local_track_published", lambda *a: self._apply_permissions())
        self.room.on("participant_disconnected", self._left)
        self._apply_permissions()
        attrs = {KEY: "off"}
        if sc.audio_available():
            lp.register_rpc_method(AUDIO_KEY, self._rpc_audio)
            attrs[AUDIO_KEY] = "off"
        await lp.set_attributes(attrs)

    async def _rpc(self, data: rtc.RpcInvocationData) -> str:
        return await self._switch(data, self.set)

    async def _rpc_audio(self, data: rtc.RpcInvocationData) -> str:
        return await self._switch(data, self.set_audio)

    async def _switch(self, data: rtc.RpcInvocationData, do: Callable[[bool], Awaitable[str | None]]) -> str:
        if data.caller_identity != self.caller:
            log.warning("screen request from %s refused", data.caller_identity)
            raise rtc.RpcError(1403, "只有拨打这通电话的人可以打开画面")
        try:
            want = json.loads(data.payload)["on"] is True
        except (ValueError, KeyError, TypeError):
            raise rtc.RpcError(1400, "请求格式不对") from None
        err = await do(want)
        if err:
            raise rtc.RpcError(1500, err)
        return "ok"

    def _left(self, p: rtc.RemoteParticipant) -> None:
        if p.identity == self.caller and self.on:   # 对方断线：不再继续采集，回来后 App 会重新请求
            t = asyncio.create_task(self.set(False))
            self._bg.add(t)
            t.add_done_callback(self._bg.discard)

    def _apply_permissions(self) -> None:
        """画面和电脑声音只给 ALLOWED_USERS；其他人只能听 bot 说话。"""
        lp = self.room.local_participant
        audio = [p.sid for p in lp.track_publications.values() if p.kind == rtc.TrackKind.KIND_AUDIO and p.sid and p is not self._audio_pub
                 and getattr(p, "source", None) != rtc.TrackSource.SOURCE_SCREENSHARE_AUDIO]
        perms = []
        for ident in {self.caller, *self.room.remote_participants}:
            if ident in ALLOWED_USERS:
                perms.append(rtc.ParticipantTrackPermission(participant_identity=ident, allow_all=True))
            else:
                perms.append(rtc.ParticipantTrackPermission(participant_identity=ident, allow_all=False, allowed_track_sids=audio))
        lp.set_track_subscription_permissions(allow_all_participants=False, participant_permissions=perms)

    async def set(self, want: bool) -> str | None:
        """打开或关闭画面；失败时返回给用户看的原因。"""
        async with self._lock:
            if want == self.on:
                return None
            if not want:
                await self._stop()
                return None
            if self.caller not in ALLOWED_USERS:
                return "这个账号不能查看屏幕"
            try:
                await self._start()
            except sc.CaptureError as e:
                log.warning("screen share: %s", e)
                await self._stop()
                return str(e)
            except Exception:
                log.exception("screen share failed")
                await self._stop()
                return "打开画面失败，请看语音服务的日志"
            return None

    async def set_audio(self, want: bool) -> str | None:
        """打开或关闭电脑声音；失败时返回给用户看的原因。"""
        async with self._lock:
            if want == (self._audio_pub is not None):
                return None
            if not want:
                await self._stop_audio()
                return None
            if not self.on:
                return "先打开画面，再打开电脑声音"
            try:
                await self._start_audio()
            except sc.CaptureError as e:
                log.warning("system audio: %s", e)
                await self._stop_audio()
                return str(e)
            except Exception:
                log.exception("system audio failed")
                await self._stop_audio()
                return "打开电脑声音失败，请看语音服务的日志"
            return None

    async def _start_audio(self) -> None:
        self._audio = sc.create_audio()
        await asyncio.to_thread(self._audio.start)
        self._audio_source = rtc.AudioSource(sc.AUDIO_RATE, sc.AUDIO_CHANNELS, queue_size_ms=200)
        track = rtc.LocalAudioTrack.create_audio_track("screen-audio", self._audio_source)
        opts = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_SCREENSHARE_AUDIO, dtx=False)
        opts.audio_encoding.max_bitrate = 96_000
        self._audio_pub = await self.room.local_participant.publish_track(track, opts)
        self._apply_permissions()
        self._audio_task = asyncio.create_task(self._pump_audio())
        await self.room.local_participant.set_attributes({AUDIO_KEY: "on"})
        audit.record(self.caller, "语音", "开始听电脑声音", "auto")
        if self.note:
            await self.note("🔊 开始传输电脑声音")

    async def _pump_audio(self) -> None:
        """把电脑声音送出去；AI 说话时调低，音量渐变，不会“咔”一声。"""
        gain = 1.0
        try:
            while True:
                if data := self._audio.read():
                    data, gain = fade(data, gain, DUCK if self.speaking else 1.0)
                    await self._audio_source.capture_frame(rtc.AudioFrame(data, sc.AUDIO_RATE, sc.AUDIO_CHANNELS, len(data) // 2 // sc.AUDIO_CHANNELS))
                elif e := self._audio.error():         # 换了显示器等，系统会停掉采集
                    log.info("restart system audio (error=%s)", e)
                    await asyncio.to_thread(self._audio.stop)
                    await asyncio.sleep(1)
                    self._audio = sc.create_audio()
                    try:
                        await asyncio.to_thread(self._audio.start)
                    except sc.CaptureError as err:
                        log.warning("restart system audio: %s", err)
                        self._audio._error = str(err)
                await asyncio.sleep(0.02)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("system audio stopped")
            t = asyncio.create_task(self.set_audio(False))
            self._bg.add(t)
            t.add_done_callback(self._bg.discard)

    async def _stop_audio(self) -> None:
        was_on = self._audio_pub is not None
        if self._audio_task and self._audio_task is not asyncio.current_task():
            self._audio_task.cancel()
            await asyncio.gather(self._audio_task, return_exceptions=True)
        self._audio_task = None
        if self._audio_pub:
            try:
                await self.room.local_participant.unpublish_track(self._audio_pub.sid)
            except Exception as e:  # 房间已经关闭
                log.info("unpublish audio: %s", e)
            self._audio_pub = None
        if self._audio:
            await asyncio.to_thread(self._audio.stop)
            self._audio = None
        if self._audio_source:
            await self._audio_source.aclose()
            self._audio_source = None
        if was_on:
            audit.record(self.caller, "语音", "停止听电脑声音", "auto")
            try:
                await self.room.local_participant.set_attributes({AUDIO_KEY: "off"})
            except Exception as e:
                log.info("set attributes: %s", e)
            if self.note:
                await self.note("🔊 已停止传输电脑声音")

    async def _first_frame(self, cap) -> sc.Frame:
        for _ in range(50):
            if f := cap.latest():
                return f
            if e := cap.error():
                raise sc.CaptureError(e)
            await asyncio.sleep(0.1)
        raise sc.CaptureError("没有收到屏幕画面（屏幕可能已锁定）")

    async def _start(self) -> None:
        self._cap = sc.create()
        if isinstance(self._cap, sc.MacCapture):
            # 看屏幕期间保持显示器点亮。锁屏时系统不理会 -d，要用 -u（相当于一直有人在操作）；-w：本进程退出时它也退出
            self._awake = subprocess.Popen(["caffeinate", "-d", "-u", "-t", "86400", "-w", str(os.getpid())],
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        await asyncio.to_thread(self._cap.start)
        frame = await self._first_frame(self._cap)
        self._source = rtc.VideoSource(frame.width, frame.height, is_screencast=True)
        track = rtc.LocalVideoTrack.create_video_track("screen", self._source)
        self._pub = await self.room.local_participant.publish_track(track, rtc.TrackPublishOptions(
            source=rtc.TrackSource.SOURCE_SCREENSHARE, video_codec=rtc.VideoCodec.VP8, simulcast=True,
            video_encoding=rtc.VideoEncoding(max_bitrate=2_500_000, max_framerate=sc.FPS)))
        self._apply_permissions()
        self._task = asyncio.create_task(self._pump())
        await self.room.local_participant.set_attributes({KEY: "on"})
        audit.record(self.caller, "语音", "开始看屏幕", "auto")
        if self.note:
            await self.note("🖥 开始传输屏幕画面")
        if self.say and sc.locked():
            self.say("电脑现在是锁屏状态，要先解锁才能看到桌面。")

    async def _pump(self) -> None:
        """把最新的画面按固定节奏送出去；显示器变了（接上 / 拔掉）就换到新的显示器。"""
        seq, sent, checked = -1, 0.0, time.monotonic()
        try:
            while True:
                now = time.monotonic()
                f = self._cap.latest()
                if f and (f.seq != seq or now - sent >= IDLE_FRAME_SECONDS):
                    self._source.capture_frame(rtc.VideoFrame(f.width, f.height, getattr(rtc.VideoBufferType, f.kind), f.data))
                    seq, sent = f.seq, now
                if now - checked >= 1:
                    checked = now
                    if await self._display_changed() or self._cap.error():
                        await self._restart_capture()
                        seq = -1
                await asyncio.sleep(max(0.0, 1 / sc.FPS - (time.monotonic() - now)))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("screen share stopped")
            t = asyncio.create_task(self.set(False))
            self._bg.add(t)
            t.add_done_callback(self._bg.discard)

    async def _display_changed(self) -> bool:
        if not isinstance(self._cap, sc.MacCapture):
            return False
        from tools import display
        _, target = await asyncio.to_thread(display.current)
        return bool(target) and target["id"] != self._cap.display_id

    async def _restart_capture(self) -> None:
        log.info("restart screen capture (error=%s)", self._cap.error())
        await asyncio.to_thread(self._cap.stop)
        for i in range(5):
            cap = self._cap = sc.create()   # 先登记：等待期间如果关闭画面，_stop() 才能停掉它
            try:
                await asyncio.to_thread(cap.start)
                await self._first_frame(cap)
                return
            except sc.CaptureError as e:
                log.warning("restart %d: %s", i + 1, e)
                await asyncio.to_thread(cap.stop)
                await asyncio.sleep(2)
        raise RuntimeError("screen capture could not be restarted")

    async def _stop(self) -> None:
        await self._stop_audio()
        was_on = self.on
        if self._task and self._task is not asyncio.current_task():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._task = None
        if self._pub:
            try:
                await self.room.local_participant.unpublish_track(self._pub.sid)
            except Exception as e:  # 房间已经关闭
                log.info("unpublish: %s", e)
            self._pub = None
        if self._cap:
            await asyncio.to_thread(self._cap.stop)
            self._cap = None
        if self._source:
            await self._source.aclose()
            self._source = None
        if self._awake:
            self._awake.kill()   # 不能用 terminate()：通话进程忽略 SIGTERM，子进程继承了这个设置
            await asyncio.to_thread(self._awake.wait)
            self._awake = None
        if was_on:
            audit.record(self.caller, "语音", "停止看屏幕", "auto")
            try:
                await self.room.local_participant.set_attributes({KEY: "off"})
            except Exception as e:
                log.info("set attributes: %s", e)
            if self.note:
                await self.note("🖥 已停止传输屏幕画面")

    async def aclose(self) -> None:
        await self.set(False)
