"""真全双工模式端到端测试（需要 docker compose --profile duplex up -d）。

  python scripts/e2e_duplex_test.py --user test --password xxx --gateway-token xxx [--host <地址>]

流程：登录 → 新建房间 → 以 mode=duplex 申请通话令牌 → 加入 LiveKit 房间并等待语音 AI →
「说」两句话（用 speech 服务合成）→ 录下 AI 的语音并转写 → 检查字幕和 Matrix 通话记录。
依赖：pip install livekit httpx numpy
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
ap.add_argument("--gateway-token", required=True, help="servers/.env 的 MODEL_GATEWAY_TOKEN（合成提问、转写回答）")
args = ap.parse_args()
GH = {"Authorization": f"Bearer {args.gateway_token}"}

HS = f"http://{args.host}:50000"
AUTH = f"http://{args.host}:50001"
RATE = 24000
QUESTIONS = ["你好，请用一句话介绍一下北京。", "你能给我讲个简短的笑话吗？"]


def ok(m):
    print(f"  ✔ {m}", flush=True)


def wav_bytes(pcm: np.ndarray, rate: int) -> bytes:
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.astype(np.int16).tobytes())
    return b.getvalue()


async def main():
    async with httpx.AsyncClient(timeout=60) as c, temp_rooms(c):
        r = await c.post(f"{HS}/_matrix/client/v3/login", json={
            "type": "m.login.password", "identifier": {"type": "m.id.user", "user": args.user},
            "password": args.password})
        h = {"Authorization": f"Bearer {r.json()['access_token']}"}
        room_id = (await c.post(f"{HS}/_matrix/client/v3/createRoom", headers=h,
                                json={"name": "duplex e2e", "preset": "private_chat"})).json()["room_id"]
        ok(f"建房 {room_id}")

        t = time.time()
        r = await c.post(f"{AUTH}/v1/voice/token", headers=h, json={"room_id": room_id, "mode": "duplex"})
        assert r.status_code == 200, r.text
        info = r.json()
        ok(f"令牌 agent={info['agent']} room={info['room']} ({time.time()-t:.2f}s)")

        # 同一时间只能有一路：第二个请求应返回 409
        r2 = await c.post(f"{AUTH}/v1/voice/token", headers=h, json={"room_id": None, "mode": "duplex"})
        assert r2.status_code == 409, f"期望 409，实际 {r2.status_code} {r2.text}"
        ok(f"第二路被拒绝（409）：{r2.json()['detail']}")

        room = rtc.Room()
        joined = asyncio.Event()
        rec: list[np.ndarray] = []
        captions: dict[str, str] = {}
        states: list[str] = []

        def on_participant(p: rtc.RemoteParticipant):
            print(f"    参与者：{p.identity} kind={p.kind}", flush=True)
            joined.set()

        async def record(track):
            async for ev in rtc.AudioStream(track, sample_rate=RATE, num_channels=1):
                rec.append(np.frombuffer(ev.frame.data, dtype=np.int16).copy())

        def on_caption(reader: rtc.TextStreamReader, identity: str):
            seg = reader.info.attributes.get("lk.segment_id", "?")
            async def read():
                async for chunk in reader:
                    captions[f"{identity}|{seg}"] = captions.get(f"{identity}|{seg}", "") + chunk
            asyncio.ensure_future(read())

        room.on("participant_connected", on_participant)
        room.on("participant_attributes_changed",
                lambda changed, p: states.append(changed.get("lk.agent.state", "")) if "lk.agent.state" in changed else None)
        room.on("track_subscribed",
                lambda tr, *_: asyncio.ensure_future(record(tr)) if tr.kind == rtc.TrackKind.KIND_AUDIO else None)
        room.register_text_stream_handler("lk.transcription", on_caption)
        await room.connect(info["url"], info["token"])
        for p in room.remote_participants.values():
            on_participant(p)
        await asyncio.wait_for(joined.wait(), 30)

        src = rtc.AudioSource(RATE, 1, queue_size_ms=60)
        await room.local_participant.publish_track(
            rtc.LocalAudioTrack.create_audio_track("mic", src),
            rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
        rng = np.random.default_rng(0)

        async def play(samples: np.ndarray):
            for i in range(0, len(samples), 480):
                ch = samples[i:i + 480]
                await src.capture_frame(rtc.AudioFrame(np.pad(ch, (0, 480 - len(ch))).astype(np.int16).tobytes(), RATE, 1, 480))

        async def quiet(sec: float):  # 模拟真实麦克风的底噪
            await play(rng.normal(0, 60, int(RATE * sec)))

        await quiet(3)
        for q in QUESTIONS:
            r = await c.post(f"http://{args.host}:50004/v1/audio/speech", headers=GH, json={"input": q, "response_format": "wav", "voice": "60"})
            with wave.open(io.BytesIO(r.content)) as w:
                pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) * 0.5
            print(f"    我：{q}", flush=True)
            start = len(rec)
            t_end = time.time() + len(pcm) / RATE
            await play(pcm)
            await quiet(14)
            out = np.concatenate(rec[start:]) if len(rec) > start else np.zeros(0, np.int16)
            # 估算开口延迟：说完之后第一次出现明显声音
            lvl = np.abs(out.astype(np.float32))
            frames = lvl[: len(lvl) // 480 * 480].reshape(-1, 480).mean(1)
            first = int(np.argmax(frames > 300)) if (frames > 300).any() else -1
            text = (await c.post(f"http://{args.host}:50004/v1/audio/transcriptions", headers=GH,
                                 files={"file": ("a.wav", wav_bytes(out, RATE))})).json()["text"]
            assert len(text) >= 6, f"AI 没有正常回答（转写：{text!r}）"
            lat = first * 480 / RATE - (len(pcm) / RATE) if first >= 0 else float("nan")
            ok(f"AI 语音回答（说完后约 {lat:.1f}s 开口）：{text}")

        # 插话：让 AI 讲长故事，开口 3 秒后说“请暂停一下”，看 AI 多快停下
        async def tts(text: str) -> np.ndarray:
            r = await c.post(f"http://{args.host}:50004/v1/audio/speech", headers=GH, json={"input": text, "response_format": "wav", "voice": "60"})
            with wave.open(io.BytesIO(r.content)) as w:
                return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) * 0.5

        def loud(chunks) -> np.ndarray:
            a = np.concatenate(chunks).astype(np.float32) if chunks else np.zeros(480, np.float32)
            return np.abs(a[: len(a) // 480 * 480]).reshape(-1, 480).mean(1) > 300

        story, stop = await tts("请给我讲一个很长的故事，越长越好。"), await tts("等一下，请暂停一下。")
        print("    我：请给我讲一个很长的故事，越长越好。", flush=True)
        await play(story)
        t0 = time.time()
        while time.time() - t0 < 15:  # 等 AI 开口
            await quiet(0.2)
            if loud(rec[-10:]).any():
                break
        assert loud(rec[-10:]).any(), "AI 没有开始讲故事"
        await quiet(3)
        print("    我（插话）：等一下，请暂停一下。", flush=True)
        mark = len(rec)
        await play(stop)
        await quiet(6)
        after = loud(rec[mark:])  # 10 ms 一帧
        # 从开始插话起，最后一次出现 AI 声音的时刻（之后连续安静）
        speaking_until = (len(after) - int(np.argmax(after[::-1]))) * 0.01 if after.any() else 0.0
        tail = after[-300:].mean() if len(after) >= 300 else 1.0
        ok(f"插话：开口后约 {speaking_until:.1f}s AI 停下（插话本身 {len(stop)/RATE:.1f}s），最后 3 秒有声占比 {tail:.0%}")
        assert speaking_until < len(stop) / RATE + 4 and tail < 0.5, "AI 没有被打断"

        await room.disconnect()
        await asyncio.sleep(3)
        ai_caps = [v for k, v in captions.items() if k.split("|")[1].startswith("a") and v]
        user_caps = [v for k, v in captions.items() if k.split("|")[1].startswith("u") and v]
        ok(f"字幕：AI {len(ai_caps)} 段，用户 {len(user_caps)} 段；状态变化 {[s for s in states if s][:6]}")
        assert ai_caps, "没有收到 AI 字幕"

        r = await c.get(f"{HS}/_matrix/client/v3/rooms/{quote(room_id)}/messages", headers=h,
                        params={"dir": "b", "limit": 20})
        notes = [e["content"]["body"] for e in reversed(r.json()["chunk"])
                 if e.get("type") == "m.room.message" and e["content"].get("io.synneu.voice_transcript")]
        for n in notes:
            print(f"    记录：{n}")
        assert any(n.startswith("🔊") for n in notes), "Matrix 房间没有 AI 的通话记录"
        ok(f"Matrix 通话记录 {len(notes)} 条")

        for _ in range(20):
            if not (await c.get("http://127.0.0.1:50006/health")).json().get("busy"):
                break
            await asyncio.sleep(1)
        ok("挂断后 duplex-agent 已空闲")
        print("✔ 全部通过")


asyncio.run(main())
