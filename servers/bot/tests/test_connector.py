"""主机端和真实网关一起测试：确认编号、中断、网关重启后补发。需要旁边有 model-gateway/。"""
import asyncio
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from agents import connector, notify, runners
from agents import host_operator as op
from core import bot, gateway

GW = Path(__file__).parents[2] / "model-gateway"
pytest.importorskip("fastapi")
pytestmark = pytest.mark.skipif(not (GW / "app.py").exists(), reason="没有 model-gateway")
HOST, PERSONAL = "host-token-0123456789", "personal-token-0123456789"


class Gateway:
    def __init__(self, tmp):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        (tmp / "c.yaml").write_text(f"providers: {{}}\nmodels: {{}}\nclients:\n  mac: {{token: {HOST}, agent_host: mac}}\n"
                                    f"  personal: {{token: {PERSONAL}, agents: [mac.fake, mac.local]}}\n")
        self.tmp = tmp

    def start(self):
        self.p = subprocess.Popen([sys.executable, "app.py"], cwd=GW, stderr=subprocess.DEVNULL, env={
            **os.environ, "PORT": str(self.port), "GATEWAY_BIND": "", "STATE_DIR": str(self.tmp), "GATEWAY_CONFIG": str(self.tmp / "c.yaml")})

    def stop(self):
        self.p.kill()
        self.p.wait()


class Fake:
    description = "测试"

    def __init__(self):
        self.go = asyncio.Event()

    async def run(self, s, text):
        await s.emit("text.delta", text="一")
        if text == "wait":
            await self.go.wait()
        await s.emit("text.delta", text="二")
        return "end_turn"

    async def cancel(self, s): self.go.set()
    async def close(self, s): ...


@pytest.fixture
def env(tmp_path, monkeypatch):
    sent = []

    async def send(room, content):
        sent.append(content["body"])
        return "$x"
    monkeypatch.setattr(bot.mx, "send", send)
    monkeypatch.setattr(notify, "notify_room", lambda: "!me")
    monkeypatch.setattr(connector, "notify_room", lambda: "!me")
    g = Gateway(tmp_path)
    monkeypatch.setattr(connector, "GATEWAY_URL", f"http://127.0.0.1:{g.port}/v1")
    monkeypatch.setattr(connector, "GATEWAY_TOKEN", HOST)
    monkeypatch.setattr(connector, "AGENTS", {"host": "mac", "offer": ["local"]})
    runners.RUNNERS.clear()
    connector._sessions.clear()
    yield g, sent
    g.stop()
    runners.RUNNERS.clear()


async def until(fn, timeout=10):
    for _ in range(int(timeout / 0.05)):
        try:
            if r := await fn():
                return r
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.05)
    raise AssertionError("超时")


async def collect(c, method, url, **kw):
    out = []
    async with c.stream(method, url, **kw) as r:
        async for line in r.aiter_lines():
            if line.startswith("event: "):
                out.append(line[7:])
            elif line.startswith("data: "):
                out[-1] = (out[-1], json.loads(line[6:]))
    return out


def client(g):
    return httpx.AsyncClient(base_url=f"http://127.0.0.1:{g.port}/v1", headers={"Authorization": f"Bearer {PERSONAL}"}, timeout=20)


async def online(c):
    async def ok():
        return any(a["online"] for a in (await c.get("/agents")).json()["data"])
    await until(ok, 15)


def test_gateway_restart_replays(env):
    g, _ = env

    async def run():
        g.start()
        await connector.start(None)
        fake = runners.RUNNERS["fake"] = Fake()
        async with client(g) as c:
            await online(c)
            sid = (await c.post("/agents/mac.fake/sessions")).json().get("id")
            if not sid:                                   # 登记在加入 fake 之前就完成了：重连一次
                await connector._ws.close()
                await asyncio.sleep(1.5)
                sid = (await c.post("/agents/mac.fake/sessions")).json()["id"]
            t = asyncio.create_task(collect(c, "POST", f"/sessions/{sid}/turns", json={"input": "wait"}))
            await asyncio.sleep(0.3)
            g.stop()                                      # 网关崩溃：任务继续
            with pytest.raises(httpx.HTTPError):
                await t
            fake.go.set()
            await asyncio.sleep(0.2)
            g.start()
        async with client(g) as c:
            await online(c)
            ev = await collect(c, "GET", f"/sessions/{sid}/turns/latest")
            assert [d.get("text") for _, d in ev] == ["一", "二", None] and ev[-1][0] == "done"
            assert (await collect(c, "POST", f"/sessions/{sid}/turns", json={"input": "x"}))[-1][0] == "done"   # 会话还能用
        await connector.stop()
    asyncio.run(run())


def test_confirmation_happens_on_host(env, monkeypatch):
    g, sent = env
    ran = []
    replies = []

    async def chat(messages, **_):
        return replies.pop(0)
    monkeypatch.setattr(gateway, "chat", chat)
    import tools
    monkeypatch.setattr(tools.REGISTRY["run_shell"], "fn", lambda command: ran.append(command) or tools.ToolResult("ok"))

    async def run():
        g.start()
        await connector.start(None)
        async with client(g) as c:
            await online(c)
            sid = (await c.post("/agents/mac.local/sessions")).json()["id"]
            for word, expect in (("取消", []), ("确认", ["rm a"])):
                replies[:] = [{"content": "完成"}]
                sent.clear()
                t = asyncio.create_task(collect(c, "POST", f"/sessions/{sid}/turns", json={"input": "在终端执行：rm a"}))

                async def asked():
                    return next((re.search(r"确认 (\w{4})", b)[1] for b in sent if "需要确认" in b), None)
                code = await until(asked)
                assert "来自「personal」" in sent[0]
                await op.handle("!me", "@me:x", "确认")      # 不带编号的确认不算
                await op.handle("!me", "@me:x", "确认 ZZZZ")
                assert ran == []
                await op.handle("!me", "@me:x", f"{word} {code.lower()}")
                ev = [e for e, _ in await t]
                assert ran == expect, word
            assert ev == ["permission.pending", "permission.resolved", "tool.started", "tool.finished", "text.delta", "done"]
            # 等待确认时中断
            sent.clear()
            t = asyncio.create_task(collect(c, "POST", f"/sessions/{sid}/turns", json={"input": "在终端执行：rm b"}))
            replies[:] = [{"content": "x"}]
            code = await until(asked)
            assert (await c.post(f"/sessions/{sid}/cancel")).status_code == 204
            assert (await t)[-1] == ("done", {"stop_reason": "cancelled"}) and ran == ["rm a"]
            await op.handle("!me", "@me:x", f"确认 {code}")
            assert ran == ["rm a"]
            assert (await c.delete(f"/sessions/{sid}")).status_code == 204
        await connector.stop()
    asyncio.run(run())
