"""Gemini Live 通话：任务在后台做、结果照原文转交、停下和确认只看用户说的话。不连外网。"""
import asyncio
import json
from types import SimpleNamespace

import pytest

pytest.importorskip("livekit.plugins.google")
from agents.zeroclaw import Permission
from voice import live_agent
from voice.live_agent import LiveAgent


class FakeZC:
    def __init__(self):
        self.prompts, self.cancelled, self.go, self.ask, self.answer = [], [], asyncio.Event(), None, None

    async def new_session(self):
        return "s"

    async def prompt(self, sid, text, h):
        self.prompts.append(text)
        if self.ask:
            self.answer = await h.on_permission(self.ask)
        await self.go.wait()
        if self.cancelled:
            return "s", {"stopReason": "cancelled"}
        await h.on_text("没有完成：只录到 **2** 条")
        return "s", {"stopReason": "end_turn"}

    async def cancel(self, sid):
        self.cancelled.append(sid)
        self.go.set()


@pytest.fixture
def agent(monkeypatch):
    a = LiveAgent(None, "@me:x")
    a.told = []

    async def tell(text):
        a.told.append(text)

    async def quiet(*_):
        pass
    monkeypatch.setattr(a, "tell", tell)
    monkeypatch.setattr(live_agent.console, "note", quiet)
    return a


def says(a, text, final=True):
    a.heard(SimpleNamespace(transcript=text, is_final=final))


async def until(cond):
    async with asyncio.timeout(3):
        while not cond():
            await asyncio.sleep(0.01)


def test_task_runs_in_background_and_queues(agent):
    async def go():
        zc = agent.zc = FakeZC()
        assert "还没有结果" in await agent.run_task("做新闻简报")
        await until(lambda: zc.prompts)
        assert not agent.told and "排在后面" in await agent.run_task("然后打开备忘录")
        zc.go.set()
        await agent.worker
        assert [p.splitlines()[-1] for p in zc.prompts] == ["做新闻简报", "然后打开备忘录"]
        assert "没有完成：只录到 2 条" in agent.told[0] and len(agent.told) == 2
    asyncio.run(go())


@pytest.mark.parametrize("how", ["voice", "run_task", "stop_task"])
def test_stop(agent, how):
    async def go():
        zc = agent.zc = FakeZC()
        assert "没有正在做" in await agent.run_task("停")
        await agent.run_task("做新闻简报")
        await until(lambda: zc.prompts)
        await agent.run_task("再做一个")
        says(agent, "停", final=False)
        says(agent, "停车场在哪")
        await asyncio.sleep(0)
        assert not zc.cancelled
        if how == "voice":
            says(agent, "停 下 。")
        else:
            await (agent.stop_task() if how == "stop_task" else agent.run_task("停"))
        await agent.worker
        assert zc.cancelled == ["s"] and len(zc.prompts) == 1 and "停下了，没有做完" in agent.told[0]
    asyncio.run(go())


@pytest.mark.parametrize("said,ok", [("确认", True), ("不可以", False)])
def test_only_the_user_confirms(agent, monkeypatch, said, ok):
    monkeypatch.setattr(live_agent.zc_bridge, "AUTO_APPROVE", False)

    async def go():
        zc = agent.zc = FakeZC()
        zc.ask = Permission("Approve shell?", "approved: false, command: rm x", "shell")
        zc.go.set()
        await agent.run_task("删掉 x")
        await until(lambda: agent.told)
        assert "rm x" in agent.told[0]
        assert "亲口" in await agent.run_task("确认") and zc.answer is None      # 模型不能替用户确认
        says(agent, "那是什么")
        assert not agent.perm.done()
        says(agent, said)
        await agent.worker
        assert zc.answer is ok
    asyncio.run(go())


def test_screen(agent):
    async def go():
        assert "没有打开" in await agent.show_screen(True)

        async def set_(on):
            return "屏幕已锁定" if on else None
        agent.screen = SimpleNamespace(set=set_)
        assert "没有成功：屏幕已锁定" == await agent.show_screen(True) and "已经关掉" in await agent.show_screen(False)
    asyncio.run(go())


def test_connects_through_the_gateway(monkeypatch):
    """真的连一次本机的 WebSocket：地址、令牌、模型都对。"""
    import websockets

    async def go():
        got = asyncio.get_running_loop().create_future()

        async def gateway(ws):
            got.set_result((ws.request.path, ws.request.headers.get("x-goog-api-key"), json.loads(await ws.recv())["setup"]["model"]))
            await ws.wait_closed()
        async with websockets.serve(gateway, "127.0.0.1", 0) as srv:
            monkeypatch.setattr(live_agent, "GATEWAY_URL", f"http://127.0.0.1:{srv.sockets[0].getsockname()[1]}/v1")
            monkeypatch.setattr(live_agent, "GATEWAY_TOKEN", "t" * 20)
            s = live_agent.make_model("gemini-4-live").session()
            path, key, model = await asyncio.wait_for(got, 5)
            await s.aclose()
        assert path.endswith("v1beta.GenerativeService.BidiGenerateContent") and key == "t" * 20 and model == "models/gemini-4-live"
    asyncio.run(go())


def test_hang_up_stops_the_task(agent):
    """挂断时先取消再关会话，否则 ZeroClaw 在后台一直做下去。"""
    async def go():
        zc, done = FakeZC(), []
        agent.zc = zc

        async def close_session(sid):
            done.append(("close", sid, list(zc.cancelled)))

        async def close():
            done.append("closed")
        zc.close_session, zc.close = close_session, close
        await agent.run_task("做新闻简报")
        await until(lambda: zc.prompts)
        await agent.aclose()
        assert done == [("close", "s", ["s"]), "closed"]
    asyncio.run(go())
