"""agent 接口端到端测试：经网关调用主机上的 agent，用允许的账号在聊天里批准 / 拒绝，并测试中断和网关重启。

  python scripts/e2e_agents.py mac.zeroclaw --user <用户> --password <密码> --token <GATEWAY_TOKEN_PERSONAL> [--restart "docker compose restart model-gateway"]

mac.claude 会消耗用户自己的 Claude 订阅额度（两轮很短的对话）。
"""
import argparse
import asyncio
import json
import re
import time
from urllib.parse import quote

import httpx

from e2e_rooms import default_host, temp_rooms

ap = argparse.ArgumentParser()
ap.add_argument("agent")
ap.add_argument("--user", required=True)
ap.add_argument("--password", required=True)
ap.add_argument("--token", required=True)
ap.add_argument("--host", default=default_host(), required=not default_host(), help="服务器地址，默认读 servers/.env 的 PUBLIC_HOST")
ap.add_argument("--server-name", default="synneu.io")
ap.add_argument("--restart", help="任务进行中执行这条命令重启网关，验证能接着读取")
args = ap.parse_args()
HS, GW = f"http://{args.host}:50000/_matrix/client/v3", f"http://{args.host}:50004/v1"
BOT = f"@{args.agent.split('.')[0]}:{args.server_name}"
MARK = f"synneu_agent_{args.agent.replace('.', '_')}.txt"


def ok(m):
    print(f"  ✔ {m}", flush=True)


async def main():
    async with httpx.AsyncClient(timeout=30) as mx, httpx.AsyncClient(timeout=120, headers={"Authorization": f"Bearer {args.token}"}) as gw, temp_rooms(mx):
        r = await mx.post(f"{HS}/login", json={"type": "m.login.password", "identifier": {"type": "m.id.user", "user": args.user},
                                               "password": args.password})
        mx.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
        room = (await mx.post(f"{HS}/createRoom", json={"name": f"agent e2e {args.agent}", "is_direct": True, "invite": [BOT],
                                                        "preset": "trusted_private_chat"})).json()["room_id"]
        R = f"{HS}/rooms/{quote(room)}"

        async def bodies():
            chunk = (await mx.get(f"{R}/messages", params={"dir": "b", "limit": 30})).json()["chunk"]
            return [e["content"].get("body", "") for e in reversed(chunk) if e["sender"] == BOT and e["type"] == "m.room.message"]

        async def say(t):
            (await mx.put(f"{R}/send/m.room.message/{time.time()}", json={"msgtype": "m.text", "body": t})).raise_for_status()

        async def wait(pred, what, timeout=60):
            end = time.time() + timeout
            while time.time() < end:
                if x := next((b for b in await bodies() if pred(b)), None):
                    return x
                await asyncio.sleep(0.4)
            raise SystemExit(f"✘ 没有等到：{what}")

        for _ in range(40):
            if BOT in (await mx.get(f"{R}/joined_members")).json()["joined"]:
                break
            await asyncio.sleep(0.5)
        await say("确认")                       # 让 bot 把这个房间当作请求确认的地方
        await wait(lambda b: "没有等待确认" in b, "bot 的回应")

        r = await gw.post(f"{GW}/agents/{args.agent}/sessions")
        assert r.status_code == 201, r.text
        sid = r.json()["id"]
        ok(f"新建会话 {args.agent}")
        used: set[str] = set()

        async def turn(text, decide, on_event=None):
            """执行一轮，每个确认都用 decide(说明) 回答；返回事件列表。"""
            print(f"    请求：{text}")
            events, last, tid = [], 0, None

            async def answer(action):
                b = await wait(lambda b: (m := re.search(r"「确认 (\w{4})」", b)) and m[1] not in used, "确认请求")
                code = re.search(r"「确认 (\w{4})」", b)[1]
                used.add(code)
                await say(f"{decide(action)} {code}")
            while True:
                req = (gw.stream("POST", f"{GW}/sessions/{sid}/turns", json={"input": text}) if tid is None else
                       gw.stream("GET", f"{GW}/sessions/{sid}/turns/{tid}", params={"after": last}))
                try:
                    async with req as r:
                        if r.status_code != 200:
                            if tid is None:
                                raise SystemExit(f"✘ {(await r.aread()).decode()}")
                            await asyncio.sleep(1)
                            continue
                        tid, type_ = r.headers["x-turn-id"], ""
                        async for line in r.aiter_lines():
                            if line.startswith("id: "):
                                last = int(line[4:])
                            elif line.startswith("event: "):
                                type_ = line[7:]
                            elif line.startswith("data: "):
                                d = json.loads(line[6:])
                                events.append((type_, d))
                                if type_ != "text.delta":
                                    print(f"      {type_} {json.dumps(d, ensure_ascii=False)[:150]}")
                                if type_ == "permission.pending" and decide:
                                    asyncio.create_task(answer(d["action"]))
                                if on_event:
                                    await on_event(type_, d)
                                if type_ in ("done", "error"):
                                    print("      回答：" + "".join(d.get("text", "") for t, d in events if t == "text.delta")[:150].replace("\n", " "))
                                    return events
                except httpx.HTTPError as e:
                    print(f"      （和网关断线：{type(e).__name__}，接着读取）")
                    await asyncio.sleep(1)

        def outputs(events, word):
            return [d for t, d in events if t == "tool.finished" and word in d.get("output", "")]

        ev = await turn(f"在终端执行：echo agent-ok > ~/{MARK} && cat ~/{MARK}", lambda a: "确认")
        assert ev[-1][0] == "done" and any(t == "permission.pending" for t, _ in ev) and outputs(ev, "agent-ok"), "应经确认后执行"
        ok("用户确认后执行")
        ev = await turn(f"在终端执行：rm ~/{MARK}", lambda a: "取消")
        assert any(t == "permission.resolved" and d["decision"] == "cancelled" for t, d in ev), "应有拒绝记录"
        assert not any(t == "tool.finished" and d.get("status") == "completed" and "rm " in d["action"] for t, d in ev), "拒绝后不应执行"
        ok("用户拒绝后没有执行")

        if args.agent != "mac.claude":
            fired = []

            async def stop(type_, d):
                if type_ == "tool.started" and not fired:
                    fired.append(1)
                    if args.restart:
                        p = await asyncio.create_subprocess_shell(args.restart, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                        await p.wait()
                    else:
                        await asyncio.sleep(1)
                        assert (await gw.post(f"{GW}/sessions/{sid}/cancel")).status_code == 204
            t = time.time()
            ev = await turn("在终端执行：sleep 12 && echo slept" if args.restart else "在终端执行：sleep 60 && echo slept", lambda a: "确认", stop)
            if args.restart:
                assert ev[-1][0] == "done" and outputs(ev, "slept"), "网关重启后应能读到完整结果"
                ok("任务进行中重启网关：任务没有中断，结果完整")
            else:
                assert ev[-1] == ("done", {"stop_reason": "cancelled"}) and time.time() - t < 45, ev[-1]
                ok("中断了正在执行的命令")
        assert (await gw.delete(f"{GW}/sessions/{sid}")).status_code == 204
        print("✔ 全部通过")


asyncio.run(main())
