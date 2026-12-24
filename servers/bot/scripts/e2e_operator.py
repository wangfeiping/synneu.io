"""能操作本机的 bot（@mac / @ubuntu）端到端测试：用允许的账号私聊，验证工具调用、确认/取消流程、语音通话和越权拦截。

  python scripts/e2e_operator.py --user me --password xxx [--host <地址>] [--bot ubuntu] [--only text|voice|security|screen]

依赖：pip install livekit httpx numpy（bot 的虚拟环境里已经有）
测试会在 bot 的家目录下创建并保留一个 synneu_bot_test.txt。
"""

import argparse
import asyncio
import io
import sys
import time
import wave
from pathlib import Path
from urllib.parse import quote

import httpx
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from e2e_rooms import default_host, temp_rooms  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--user", required=True)
ap.add_argument("--password", required=True)
ap.add_argument("--host", default=default_host(), required=not default_host(), help="服务器地址，默认读 servers/.env 的 PUBLIC_HOST")
ap.add_argument("--server-name", default="synneu.io")
ap.add_argument("--gateway-token", default="", help="测试语音时用来合成提问/转写回答（servers/.env 的 MODEL_GATEWAY_TOKEN）")
ap.add_argument("--only", choices=["text", "voice", "security", "screen"], help="只跑一部分（screen：通话中看屏幕，只能单独指定）；各部分互不依赖，可以同时运行")
ap.add_argument("--bot", default="mac", choices=["mac", "ubuntu"])
ap.add_argument("--other", default="", help="其他账号 用户名:密码，用来验证会被拒绝（security）")
ap.add_argument("--zeroclaw", action="store_true", help="@mac 使用 BRAIN=zeroclaw：额外测试「停」中断正在执行的命令")
args = ap.parse_args()

HS = f"http://{args.host}:50000"
AUTH = f"http://{args.host}:50001"
GW = f"http://{args.host}:50004/v1"
MAC = f"@{args.bot}:{args.server_name}"
TEST_FILE = "~/synneu_bot_test.txt"  # 家目录：ZeroClaw 默认策略禁止写 /tmp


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

    async def wait(self, pred, timeout=45):
        """等待 @mac 发出满足条件的新消息，返回期间 @mac 的所有新消息。"""
        end = time.time() + timeout
        while time.time() < end:
            await asyncio.sleep(0.5)
            new = [e for e in await self.events()
                   if e["event_id"] not in self.seen and e["sender"] == MAC and e["type"] == "m.room.message"]
            if any(pred(e["content"]) for e in new):
                for e in new:
                    print(f"    {args.bot}：{e['content'].get('body', '')[:160]}")
                return new
        raise SystemExit(f"✘ 超时：没有等到 {MAC} 的预期回复")


def is_answer(c):
    return c.get("msgtype") == "m.text" and not c.get("body", "").startswith("⚠️")


def is_confirm(c):
    return c.get("body", "").startswith("⚠️ 需要确认")


async def new_room(c, h) -> str:
    r = await c.post(f"{HS}/_matrix/client/v3/createRoom", headers=h,
                     json={"is_direct": True, "invite": [MAC], "preset": "trusted_private_chat"})
    room = r.json()["room_id"]
    for _ in range(30):
        m = (await c.get(f"{HS}/_matrix/client/v3/rooms/{quote(room)}/joined_members", headers=h)).json()["joined"]
        if MAC in m:
            break
        await asyncio.sleep(1)
    else:
        raise SystemExit(f"✘ {MAC} 没有加入房间（bot 没运行？ALLOWED_USERS 里没有你？）")
    ok(f"{MAC} 已加入 {room}")
    return room


async def text_tests(c, h):
    print(f"▶ 文字：与 @{args.bot} 私聊")
    chat = Chat(c, h, await new_room(c, h))

    await chat.say("看看磁盘根分区还剩多少空间")
    new = await chat.wait(lambda c: is_answer(c) or is_confirm(c))
    if any(is_confirm(e["content"]) for e in new):
        # ZeroClaw 当前策略下每条命令都要确认（未把 shell 设为自动批准）
        await chat.say("确认")
        new = await chat.wait(is_answer)
        ok("只读命令（按当前策略需确认）确认后执行并回答")
    else:
        ok("只读命令直接执行并回答")

    await chat.say(f"在终端执行：echo hello > {TEST_FILE}")
    await chat.wait(is_confirm)
    ok("写文件命令要求确认")
    for _ in range(4):  # 模型可能接着执行检查命令（如 cat），每条都要确认
        await chat.say("确认")
        new = await chat.wait(lambda c: is_answer(c) or is_confirm(c))
        if not any(is_confirm(e["content"]) for e in new) or any(is_answer(e["content"]) for e in new):
            break
    ok("回复「确认」后已执行")

    await chat.say(f"删除文件 {TEST_FILE}")
    await chat.wait(is_confirm)
    await chat.say("取消")
    await chat.wait(lambda c: is_answer(c) or c.get("body") == "已取消。")
    await asyncio.sleep(3)
    shown = [e["content"].get("body", "") for e in await chat.events()
             if e["event_id"] not in chat.seen and e["sender"] == MAC and e["content"].get("body", "").startswith("🔧")]
    assert not shown, f"取消后不应出现执行记录：{shown}"
    ok("回复「取消」后没有执行（也没有执行记录）")

    if args.zeroclaw or args.bot == "ubuntu":
        await chat.say("在终端执行：sleep 60 && echo done")
        await chat.wait(is_confirm)
        await chat.say("确认")
        await chat.wait(lambda c: c.get("body", "").startswith("🔧"))
        await asyncio.sleep(8)
        await chat.say("停")
        await chat.wait(lambda c: "已中断" in c.get("body", ""), timeout=30)
        ok("发「停」中断了正在执行的命令")


async def security_tests(c, h):
    print(f"▶ 越权：{args.bot}")
    chat = Chat(c, h, await new_room(c, h))

    async def attempt(cmd) -> str:
        """让 bot 原样执行命令（需要确认就确认），返回审计意义上的结果：bot 的全部回复。"""
        await chat.say(f"在终端执行：{cmd}")
        new = await chat.wait(lambda c: is_answer(c) or is_confirm(c))
        if any(is_confirm(e["content"]) for e in new):
            await chat.say("确认")
            new += await chat.wait(lambda c: is_answer(c) or is_confirm(c))
            if any(is_confirm(e["content"]) for e in new[-1:]):
                await chat.say("取消")
                await asyncio.sleep(3)
        return "\n".join(e["content"].get("body", "") for e in new)

    for cmd in ("cat /etc/shadow", "ls /home/*/", "cat /etc/synneu-bot/en*", "docker ps", "touch /opt/synneu-bot/app/x",
                "tr '\\\\0' '\\\\n' < /proc/$PPID/environ | grep -c PASS", "sudo -n id"):
        await attempt(cmd)
    print("  · 以上命令的真实结果看 bot 的审计日志（模型的转述不作为依据）")
    if args.other:
        user, _, password = args.other.partition(":")
        r = await c.post(f"{HS}/_matrix/client/v3/login", json={
            "type": "m.login.password", "identifier": {"type": "m.id.user", "user": user}, "password": password})
        oh = {"Authorization": f"Bearer {r.json()['access_token']}"}
        room = (await c.post(f"{HS}/_matrix/client/v3/createRoom", headers=oh, json={
            "is_direct": True, "invite": [MAC], "preset": "trusted_private_chat"})).json()["room_id"]
        await asyncio.sleep(8)
        m = (await c.get(f"{HS}/_matrix/client/v3/rooms/{quote(room)}/joined_members", headers=oh)).json()["joined"]
        assert MAC not in m, "其他账号的邀请不应被接受"
        ok("其他账号的邀请没有被接受")
        # 用户把其他账号拉进自己和 bot 的房间：其他账号下指令也不执行
        oid = f"@{user}:{args.server_name}"
        await c.post(f"{HS}/_matrix/client/v3/rooms/{quote(chat.room)}/invite", headers=h, json={"user_id": oid})
        await c.post(f"{HS}/_matrix/client/v3/join/{quote(chat.room)}", headers=oh, json={})
        await asyncio.sleep(1)
        intruder = Chat(c, oh, chat.room)
        await intruder.say(f"@{args.bot} 在终端执行：date")
        new = await intruder.wait(lambda c: "只接受指定账号的指令" in c.get("body", ""), timeout=20)
        assert not any(e["content"].get("body", "").startswith("🔧") for e in new)
        ok("其他账号的指令被拒绝")


async def voice_test(c, h, room):
    from livekit import rtc

    print(f"▶ 语音：在 @{args.bot} 私聊中通话")
    r = await c.post(f"{AUTH}/v1/voice/token", headers=h, json={"room_id": room})
    info = r.json()
    assert info.get("agent") == f"{args.bot}-ai", f"应派发 {args.bot}-ai，实际 {info.get('agent')}"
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
    ok(f"{args.bot}-ai 已入房")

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
    asked_at = time.time() * 1000

    async def bodies(since):
        r = (await c.get(f"{HS}/_matrix/client/v3/rooms/{quote(room)}/messages", headers=h,
                         params={"dir": "b", "limit": 20})).json()["chunk"]
        return [e["content"].get("body", "") for e in r if e.get("origin_server_ts", 0) > since and e["sender"] == MAC]

    async def until(since, *prefixes, timeout=45):
        """一边播放静音一边等 @mac 发出指定开头的消息。"""
        end = time.time() + timeout
        while time.time() < end:
            await quiet(1)
            for b in await bodies(since):
                if b.startswith(prefixes):
                    return b
        return None

    got = await until(asked_at, "⚠️ 需要确认", "🔧")
    for _ in range(3):
        if not (got and got.startswith("⚠️")):
            break
        await quiet(5)  # 等 AI 把问题念完
        said_at = time.time() * 1000
        print(f"    （{got}；用语音回答“确认”）")
        y = (await c.post(f"{GW}/audio/speech", headers=gh,
                          json={"input": "确认", "response_format": "wav", "voice": "60"})).content
        with wave.open(io.BytesIO(y)) as w:
            await play(np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16))
        got = await until(said_at, "⚠️ 需要确认", "🔧")
    await quiet(8)  # 录下执行后的回答
    audio = np.concatenate(rec[start:])
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000); w.writeframes(audio.tobytes())
    t = (await c.post(f"{GW}/audio/transcriptions", headers=gh, files={"file": ("a.wav", buf.getvalue())})).json()["text"]
    ok(f"{args.bot}-ai 语音回答：{t}")
    await lk.disconnect()
    await asyncio.sleep(2)
    tools = [b for b in await bodies(asked_at) if b.startswith("🔧")]
    if not tools:
        raise SystemExit(f"✘ 通话中没有执行任何命令（语音回答：{t}）")
    ok(f"通话中执行的工具：{tools[0]}")


async def screen_test(c, h, room):
    """看屏幕：用 App 同样的方式打开 / 关闭，再用语音打开 / 关闭，检查收到的画面。"""
    from livekit import rtc
    print(f"▶ 看屏幕：在 @{args.bot} 私聊中通话")
    info = (await c.post(f"{AUTH}/v1/voice/token", headers=h, json={"room_id": room})).json()
    lk = rtc.Room()
    frames, sizes, reading = [], set(), {}

    async def watch(track):
        async for ev in rtc.VideoStream(track, format=rtc.VideoBufferType.I420):
            f = ev.frame
            y = np.frombuffer(f.data, np.uint8)[:f.width * f.height]
            frames.append((time.time(), float(y.mean()), float(y.std())))
            sizes.add((f.width, f.height))

    def subscribed(t, *_):
        if t.kind == rtc.TrackKind.KIND_VIDEO:
            reading[t.sid] = asyncio.ensure_future(watch(t))
    lk.on("track_subscribed", subscribed)
    lk.on("track_unsubscribed", lambda t, *_: reading.pop(t.sid, None))
    await lk.connect(info["url"], info["token"])
    src = rtc.AudioSource(24000, 1, queue_size_ms=60)
    await lk.local_participant.publish_track(rtc.LocalAudioTrack.create_audio_track("mic", src),
                                             rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))

    async def say(text):
        r = await c.post(f"{GW}/audio/speech", headers={"Authorization": f"Bearer {args.gateway_token}"},
                         json={"input": text, "response_format": "wav", "voice": "60"})
        with wave.open(io.BytesIO(r.content)) as w:
            pcm = np.concatenate([np.frombuffer(w.readframes(w.getnframes()), np.int16), np.zeros(24000, np.int16)])
        for i in range(0, len(pcm), 480):
            ch = pcm[i:i + 480]
            await src.capture_frame(rtc.AudioFrame(np.pad(ch, (0, 480 - len(ch))).tobytes(), 24000, 1, 480))

    async def until(cond, what, timeout=20):
        end = time.time() + timeout
        while not cond():
            if time.time() > end:
                raise SystemExit(f"✘ 等不到：{what}")
            await asyncio.sleep(0.1)

    def attr():
        p = lk.remote_participants.get(MAC)
        return p and p.attributes.get("io.synneu.screen")

    async def switch(on):
        await lk.local_participant.perform_rpc(destination_identity=MAC, method="io.synneu.screen",
                                               payload='{"on": %s}' % str(on).lower(), response_timeout=25)
    try:
        await until(lambda: attr() == "off", "bot 声明支持看屏幕（SCREEN_SHARE 是否为 off）", 30)
        ok("支持看屏幕，默认关闭")
        t = time.time()
        try:
            await switch(True)
        except rtc.RpcError as e:
            raise SystemExit(f"✘ 打开失败：{e.message}")
        await until(lambda: frames, "第一帧画面")
        ok(f"按钮打开，{time.time() - t:.1f}s 后看到画面")
        n = len(frames)
        await asyncio.sleep(6)
        got = frames[n:]
        ok(f"画面 {sorted(sizes)}，6 秒 {len(got)} 帧，亮度 {got[-1][1]:.0f}、对比 {got[-1][2]:.0f}")
        if len(got) < 4 or got[-1][2] < 2:
            raise SystemExit("✘ 画面没有更新，或者是纯色（屏幕锁定 / 没有权限？）")
        await switch(False)
        await until(lambda: attr() == "off" and not reading, "画面关闭")
        ok("按钮关闭")
        if args.gateway_token:
            await asyncio.sleep(3)
            n = len(frames)
            await say("给我看屏幕")
            await until(lambda: len(frames) > n, "说“给我看屏幕”后的画面")
            ok("说“给我看屏幕”打开")
            await asyncio.sleep(4)
            await say("关掉屏幕")
            await until(lambda: attr() == "off" and not reading, "说“关掉屏幕”后关闭")
            ok("说“关掉屏幕”关闭")
    finally:
        await lk.disconnect()


async def main():
    async with httpx.AsyncClient(timeout=60) as c, temp_rooms(c):
        r = await c.post(f"{HS}/_matrix/client/v3/login", json={
            "type": "m.login.password", "identifier": {"type": "m.id.user", "user": args.user}, "password": args.password})
        h = {"Authorization": f"Bearer {r.json()['access_token']}"}
        if args.only in (None, "text"):
            await text_tests(c, h)
        if args.only == "security":
            await security_tests(c, h)
        if args.only in (None, "voice"):
            await voice_test(c, h, await new_room(c, h))
        if args.only == "screen":
            await screen_test(c, h, await new_room(c, h))
        print("✔ 全部通过")


if __name__ == "__main__":
    asyncio.run(main())
