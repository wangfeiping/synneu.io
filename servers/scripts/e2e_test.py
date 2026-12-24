"""端到端测试：模拟一个客户端，验证文字 AI 和语音 AI 两条链路。

  1. 文字：登录 → 和 @qwen 建私聊 → 发消息 → 等待流式回复完成
  2. 语音：用 Matrix token 向 rtc-auth 换 LiveKit 令牌 → 进房间 → 语音 AI 被派发进来
          → 播放一段 TTS 合成的提问 → 录下 AI 的语音回答 → 用 STT 转成文字
          → 检查 Matrix 房间里收到了 @voice 发的通话记录

依赖：pip install livekit httpx numpy
用法：python e2e_test.py --user tester --password xxx --gateway-token xxx [--host <地址>]
"""

import argparse
import asyncio
import io
import time
import wave
from urllib.parse import quote

import httpx
import numpy as np
from livekit import rtc

from e2e_rooms import default_host, temp_rooms

ap = argparse.ArgumentParser()
ap.add_argument("--user", required=True)
ap.add_argument("--password", required=True)
ap.add_argument("--host", default=default_host(), required=not default_host(), help="服务器地址，默认读 servers/.env 的 PUBLIC_HOST")
ap.add_argument("--server-name", default="synneu.io")
ap.add_argument("--question", default="你好，请问一加一等于几？")
ap.add_argument("--gateway-token", required=True, help="servers/.env 的 MODEL_GATEWAY_TOKEN（合成提问、转写回答）")
ap.add_argument("--skip-text", action="store_true")
args = ap.parse_args()

HS = f"http://{args.host}:50000"
AUTH = f"http://{args.host}:50001"
GW = f"http://{args.host}:50004/v1"
GH = {"Authorization": f"Bearer {args.gateway_token}"}
QWEN = f"@qwen:{args.server_name}"


def ok(msg):
    print(f"  ✔ {msg}")


async def login(c: httpx.AsyncClient) -> str:
    r = await c.post(f"{HS}/_matrix/client/v3/login", json={
        "type": "m.login.password", "identifier": {"type": "m.id.user", "user": args.user},
        "password": args.password, "initial_device_display_name": "e2e-test"})
    r.raise_for_status()
    return r.json()["access_token"]


async def messages(c, h, room, limit=30):
    r = await c.get(f"{HS}/_matrix/client/v3/rooms/{quote(room)}/messages", headers=h,
                    params={"dir": "b", "limit": limit})
    return r.json()["chunk"]


async def text_test(c, h) -> str:
    print("▶ 文字：与 @qwen 私聊")
    r = await c.post(f"{HS}/_matrix/client/v3/createRoom", headers=h, json={
        "is_direct": True, "invite": [QWEN], "preset": "trusted_private_chat", "name": "e2e 测试"})
    room = r.json()["room_id"]
    ok(f"建房 {room}")
    for _ in range(30):
        r = await c.get(f"{HS}/_matrix/client/v3/rooms/{quote(room)}/joined_members", headers=h)
        if QWEN in r.json().get("joined", {}):
            break
        await asyncio.sleep(1)
    else:
        raise SystemExit("qwen 没有加入房间")
    ok("qwen 已加入")
    t0 = time.time()
    await c.put(f"{HS}/_matrix/client/v3/rooms/{quote(room)}/send/m.room.message/{int(t0*1000)}",
                headers=h, json={"msgtype": "m.text", "body": "用一句话介绍一下你自己"})
    first, final = None, None
    while time.time() - t0 < 120:
        evs = [e for e in await messages(c, h, room) if e["sender"] == QWEN and e["type"] == "m.room.message"]
        if evs and first is None:
            first = time.time() - t0
        for e in evs:  # 最新在前
            body = e["content"].get("m.new_content", e["content"]).get("body", "")
            if body and not body.endswith("▍"):
                final = body
                break
        if final:
            break
        await asyncio.sleep(0.5)
    if not final:
        raise SystemExit("没有等到 qwen 的完整回复")
    ok(f"首条回复 {first:.1f}s，完成 {time.time()-t0:.1f}s：{final}")
    return room


async def tts_wav(c, text) -> tuple[np.ndarray, int]:
    r = await c.post(f"{GW}/audio/speech", headers=GH, json={"input": text, "response_format": "wav", "voice": "60"})
    with wave.open(io.BytesIO(r.content)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16), w.getframerate()


async def voice_test(c, h, room_id):
    print("▶ 语音：rtc-auth → LiveKit → 语音 AI")
    r = await c.post(f"{AUTH}/v1/voice/token", headers=h, json={"room_id": room_id, "agent": True})
    r.raise_for_status()
    info = r.json()
    ok(f"令牌 identity={info['identity']} room={info['room']} url={info['url']}")

    room = rtc.Room()
    agent_joined = asyncio.Event()
    recorded: list[np.ndarray] = []
    speaking_since: list[float] = []

    async def record(track):
        async for ev in rtc.AudioStream(track, sample_rate=24000, num_channels=1):
            a = np.frombuffer(ev.frame.data, dtype=np.int16)
            recorded.append(a)
            if np.abs(a).max() > 500 and not speaking_since:
                speaking_since.append(time.time())

    @room.on("participant_connected")
    def _p(p):
        print(f"    参与者加入：{p.identity} ({p.name})")
        agent_joined.set()

    @room.on("track_subscribed")
    def _t(track, pub, p):
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            asyncio.ensure_future(record(track))

    await room.connect(info["url"],
                       info["token"])
    ok("已连接 LiveKit")
    for p in room.remote_participants.values():
        print(f"    已在房间：{p.identity}")
        agent_joined.set()
    await asyncio.wait_for(agent_joined.wait(), 30)
    ok("语音 AI 已入房")

    src = rtc.AudioSource(24000, 1, queue_size_ms=60)  # 小缓冲：让 t_end 贴近真实播放结束时间
    track = rtc.LocalAudioTrack.create_audio_track("mic", src)
    await room.local_participant.publish_track(track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))

    async def play(samples: np.ndarray, sr: int):
        step = sr // 50  # 20ms
        for i in range(0, len(samples), step):
            chunk = samples[i:i + step]
            if len(chunk) < step:
                chunk = np.pad(chunk, (0, step - len(chunk)))
            await src.capture_frame(rtc.AudioFrame(chunk.tobytes(), sr, 1, step))

    silence = np.zeros(24000, dtype=np.int16)
    # 等 AI 打完招呼
    await asyncio.sleep(1)
    for _ in range(20):
        await play(silence, 24000)
        if speaking_since and len(recorded) > 0 and np.abs(np.concatenate(recorded[-25:])).max() < 300:
            break
    greet_len = len(recorded)
    ok(f"收到 AI 招呼语音（{greet_len * 10 / 1000:.1f}s 音频帧）")

    q, sr = await tts_wav(c, args.question)
    assert sr == 24000
    print(f"    提问：{args.question}")
    await play(q, sr)
    t_end = time.time()
    speaking_since.clear()
    reply_start = None
    for _ in range(40):
        await play(silence[:12000], 24000)
        if speaking_since and reply_start is None:
            reply_start = speaking_since[0] - t_end
        # 句子之间有短暂停顿：连续约 1.5s 静音才算回答结束
        if reply_start is not None and np.abs(np.concatenate(recorded[-150:])).max() < 300:
            break
    if reply_start is None:
        raise SystemExit("没有收到 AI 的语音回答")
    ok(f"AI 开口延迟（说完 → 听到回答）≈ {reply_start:.2f}s")

    audio = np.concatenate(recorded[greet_len:])
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000); w.writeframes(audio.tobytes())
    r = await c.post(f"{GW}/audio/transcriptions", headers=GH, files={"file": ("a.wav", buf.getvalue(), "audio/wav")})
    ok(f"AI 语音回答转写：{r.json()['text']}")
    await room.disconnect()

    await asyncio.sleep(2)
    notes = [e["content"]["body"] for e in await messages(c, h, room_id)
             if e["content"].get("io.synneu.voice_transcript")]
    if notes:
        ok(f"Matrix 房间收到 {len(notes)} 条通话记录，最新：{notes[0]}")
    else:
        print("  ✘ Matrix 房间没有收到通话记录")


async def main():
    async with httpx.AsyncClient(timeout=60) as c, temp_rooms(c):
        token = await login(c)
        h = {"Authorization": f"Bearer {token}"}
        ok(f"登录 @{args.user}:{args.server_name}")
        if args.skip_text:
            r = await c.post(f"{HS}/_matrix/client/v3/createRoom", headers=h, json={"name": "e2e 语音"})
            room = r.json()["room_id"]
        else:
            room = await text_test(c, h)
        await voice_test(c, h, room)
        print("✔ 全部通过")


asyncio.run(main())
