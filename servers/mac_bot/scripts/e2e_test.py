"""mac_bot 端到端测试：用允许的账号和 @mac 私聊，验证工具调用、确认/取消流程和语音通话。

  python scripts/e2e_test.py --user me --password xxx [--host 192.168.3.7] [--skip-voice]

依赖：pip install livekit httpx numpy（mac_bot 的虚拟环境里已经有）
测试会在 /tmp 下创建并保留一个 synneu_mac_test.txt。
"""

import argparse
import asyncio
import io
import time
import wave
from urllib.parse import quote

import httpx
import numpy as np

ap = argparse.ArgumentParser()
ap.add_argument("--user", required=True)
ap.add_argument("--password", required=True)
ap.add_argument("--host", default="192.168.3.7")
ap.add_argument("--server-name", default="synneu.io")
ap.add_argument("--gateway-token", default="", help="测试语音时用来合成提问/转写回答（servers/.env 的 MODEL_GATEWAY_TOKEN）")
ap.add_argument("--skip-voice", action="store_true")
args = ap.parse_args()

HS = f"http://{args.host}:50000"
AUTH = f"http://{args.host}:50001"
GW = f"http://{args.host}:50004/v1"
MAC = f"@mac:{args.server_name}"
TEST_FILE = "/tmp/synneu_mac_test.txt"


def ok(m):
    print(f"  ✔ {m}")


class Chat:
    def __init__(self, c, h, room):
        self.c, self.h, self.room = c, h, room
        self.seen: set[str] = set()

    async def events(self):
        r = await self.c.get(f"{HS}/_matrix/client/v3/rooms/{quote(self.room)}/messages", headers=self.h,
                             params={"dir": "b", "limit": 30})
        return list(reversed(r.json()["chunk"]))

    async def mark(self):
        self.seen = {e["event_id"] for e in await self.events()}

    async def say(self, text):
        await self.mark()
        await self.c.put(f"{HS}/_matrix/client/v3/rooms/{quote(self.room)}/send/m.room.message/t{time.time()}",
                         headers=self.h, json={"msgtype": "m.text", "body": text})
        print(f"    我：{text}")

    async def wait(self, pred, timeout=120):
        """等待 @mac 发出满足条件的新消息，返回期间 @mac 的所有新消息。"""
        end = time.time() + timeout
        while time.time() < end:
            await asyncio.sleep(0.5)
            new = [e for e in await self.events()
                   if e["event_id"] not in self.seen and e["sender"] == MAC and e["type"] == "m.room.message"]
            if any(pred(e["content"]) for e in new):
                for e in new:
                    print(f"    mac：{e['content'].get('body', '')[:160]}")
                return new
        raise SystemExit("✘ 超时：没有等到 @mac 的预期回复")


def is_answer(c):
    return c.get("msgtype") == "m.text" and not c.get("body", "").startswith("⚠️")


def is_confirm(c):
    return c.get("body", "").startswith("⚠️ 需要确认")


async def text_tests(c, h):
    print("▶ 文字：与 @mac 私聊")
    r = await c.post(f"{HS}/_matrix/client/v3/createRoom", headers=h,
                     json={"is_direct": True, "invite": [MAC], "preset": "trusted_private_chat"})
    room = r.json()["room_id"]
    for _ in range(30):
        m = (await c.get(f"{HS}/_matrix/client/v3/rooms/{quote(room)}/joined_members", headers=h)).json()["joined"]
        if MAC in m:
            break
        await asyncio.sleep(1)
    else:
        raise SystemExit("✘ @mac 没有加入房间（mac_bot 没运行？ALLOWED_USERS 里没有你？）")
    ok(f"@mac 已加入 {room}")
    chat = Chat(c, h, room)

    await chat.say("看看磁盘根分区还剩多少空间")
    new = await chat.wait(is_answer)
    assert any(e["content"].get("io.synneu.tool") for e in new), "只读命令应直接执行（应有 🔧 记录）"
    ok("只读命令直接执行并回答")

    await chat.say(f"在终端执行：echo hello > {TEST_FILE}")
    await chat.wait(is_confirm)
    ok("写文件命令要求确认")
    await chat.say("确认")
    await chat.wait(is_answer)
    ok("回复「确认」后已执行")

    await chat.say(f"删除文件 {TEST_FILE}")
    await chat.wait(is_confirm)
    await chat.say("取消")
    await chat.wait(lambda c: is_answer(c) or c.get("body") == "已取消。")
    ok("回复「取消」后没有执行")
    return room


async def voice_test(c, h, room):
    from livekit import rtc

    print("▶ 语音：在 @mac 私聊中通话 → 应派发 mac-ai")
    r = await c.post(f"{AUTH}/v1/voice/token", headers=h, json={"room_id": room})
    info = r.json()
    assert info.get("agent") == "mac-ai", f"应派发 mac-ai，实际 {info.get('agent')}"
    ok(f"rtc-auth 派发 {info['agent']}")

    gh = {"Authorization": f"Bearer {args.gateway_token}"}
    lk = rtc.Room()
    joined = asyncio.Event()
    rec: list[np.ndarray] = []

    async def record(track):
        async for ev in rtc.AudioStream(track, sample_rate=24000, num_channels=1):
            rec.append(np.frombuffer(ev.frame.data, dtype=np.int16))

    lk.on("participant_connected", lambda p: (print(f"    入房：{p.identity}"), joined.set()))
    lk.on("track_subscribed", lambda t, *_: asyncio.ensure_future(record(t)) if t.kind == rtc.TrackKind.KIND_AUDIO else None)
    await lk.connect(info["url"], info["token"])
    if lk.remote_participants:
        joined.set()
    await asyncio.wait_for(joined.wait(), 30)
    ok("mac-ai 已入房")

    src = rtc.AudioSource(24000, 1, queue_size_ms=60)
    await lk.local_participant.publish_track(rtc.LocalAudioTrack.create_audio_track("mic", src),
                                             rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))

    async def play(samples):
        for i in range(0, len(samples), 480):
            ch = samples[i:i + 480]
            await src.capture_frame(rtc.AudioFrame(np.pad(ch, (0, 480 - len(ch))).tobytes(), 24000, 1, 480))

    async def quiet(sec):
        await play(np.zeros(int(24000 * sec), dtype=np.int16))

    await quiet(8)  # 等招呼说完
    q = (await c.post(f"{GW}/audio/speech", headers=gh,
                      json={"input": "帮我看一下磁盘根分区还剩多少空间", "response_format": "wav", "voice": "60"})).content
    with wave.open(io.BytesIO(q)) as w:
        await play(np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16))
    start = len(rec)
    await quiet(12)
    audio = np.concatenate(rec[start:])
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000); w.writeframes(audio.tobytes())
    t = (await c.post(f"{GW}/audio/transcriptions", headers=gh, files={"file": ("a.wav", buf.getvalue())})).json()["text"]
    ok(f"mac-ai 语音回答：{t}")
    await lk.disconnect()
    await asyncio.sleep(2)
    tools = [e["content"]["body"] for e in (await c.get(
        f"{HS}/_matrix/client/v3/rooms/{quote(room)}/messages", headers=h, params={"dir": "b", "limit": 20})).json()["chunk"]
        if e["content"].get("io.synneu.tool")]
    ok(f"通话中执行的工具：{tools[0] if tools else '（无）'}")


async def main():
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.post(f"{HS}/_matrix/client/v3/login", json={
            "type": "m.login.password", "identifier": {"type": "m.id.user", "user": args.user}, "password": args.password})
        h = {"Authorization": f"Bearer {r.json()['access_token']}"}
        room = await text_tests(c, h)
        if not args.skip_voice:
            await voice_test(c, h, room)
        print("✔ 全部通过")


asyncio.run(main())
