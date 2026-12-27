"""通话中插话：先只停止说话，识别出内容后再决定任务要不要停。"""
import asyncio
from types import SimpleNamespace as NS

import pytest

oa = pytest.importorskip("voice.operator_agents")


@pytest.mark.parametrize("text, kind", [
    ("停", "stop"), ("取消。", "stop"), ("", "nothing"), ("嗯", "nothing"), ("快点", "nothing"), ("好的，快一点吧", "nothing"), ("继续", "nothing"),
    ("到哪一步了", "progress"), ("好了吗", "progress"), ("做完了没有", "progress"), ("你在做什么", "progress"),
    ("然后打开第二个视频", "later"), ("做完之后再关掉浏览器", "later"), ("另外打开日历", "later"), ("播放完以后再打开音乐", "later"),
    ("搜索 TOP HITS 二零二六", "change"), ("判断是否是音乐", "change"), ("不是第一个是第二个", "change"), ("先关闭桌面上的所有应用", "change"),
    ("点击弹出窗口的取消按钮", "change"), ("好的打开浏览器", "change"), ("把进度条拖到一半然后截图发给我看一下", "change")])
def test_interruption(text, kind):
    assert oa.interruption(text) == kind


class ZC:
    """prompt 一直等到 done 或 cancel。"""
    def __init__(self):
        self.prompts, self.cancels = [], 0

    async def prompt(self, sid, text, h):
        self.prompts.append(text)
        self.end = asyncio.get_running_loop().create_future()
        await h.on_tool_start(NS(kind="other", title="打开 Safari", raw_input=None))
        r = await self.end
        if r == "end_turn":
            await h.on_text(f"做完了{len(self.prompts)}")
        return "s", {"stopReason": r}

    async def cancel(self, sid):
        self.cancels += 1
        self.end.set_result("cancelled")


@pytest.fixture
def agent(monkeypatch):
    async def none(*a, **k):
        pass
    monkeypatch.setattr(oa, "screen_command", none)
    for k in ("tool_start", "tool_end", "note"):
        monkeypatch.setattr(oa.console, k, none)
    monkeypatch.setattr(oa.zc_bridge, "rejected", lambda *a: False)
    monkeypatch.setattr(oa.zc_bridge, "unchecked", lambda *a: False)
    monkeypatch.setattr(oa.zc_bridge, "needs_nudge", lambda *a: False)
    monkeypatch.setattr(oa, "ZeroClaw", ZC)
    return oa.ZeroClawVoiceAgent(None, "@me:x")


async def say(a, text):
    await a.on_user_turn_completed(None, NS(text_content=text))
    out = []

    async def speak():
        async for t in a.llm_node(None, None, None):
            out.append(t)
    return out, asyncio.create_task(speak())


async def interrupt(t):
    await asyncio.sleep(.05)
    t.cancel()
    await asyncio.gather(t, return_exceptions=True)


@pytest.mark.parametrize("text, cancels, prompts", [("快点", 0, 1), ("到哪一步了", 0, 1), ("停", 1, 1), ("然后打开日历", 0, 2), ("搜索第二个", 1, 2)])
def test_speaking_while_working(agent, text, cancels, prompts):
    async def go():
        _, t = await say(agent, "搜索第一个")
        await interrupt(t)
        assert agent.zc.cancels == 0                       # 只听到声音，任务不停
        out, t = await say(agent, text)
        await asyncio.sleep(.05)
        if not cancels:
            agent.zc.end.set_result("end_turn")
            await asyncio.sleep(.05)
        if prompts == 2:
            agent.zc.end.set_result("end_turn")
        await asyncio.wait_for(t, 3)
        said, sent = "".join(out), agent.zc.prompts
        assert agent.zc.cancels == cancels and len(sent) == prompts
        assert ("已经停下" in said) == (text == "停")
        assert (f"做完了{prompts}" in said) == (text != "停")
        assert ("打开 Safari" in said) == (text == "到哪一步了")
        if text == "搜索第二个":
            assert "搜索第一个" in sent[1] and "打开 Safari" in sent[1] and sent[1].endswith("搜索第二个")
        agent._resume.cancel()
    asyncio.run(go())


def test_noise_carries_on(agent, monkeypatch):
    """被杂音打断、没有识别出话：过一会儿自己接着念结果。"""
    replies = []
    monkeypatch.setattr(oa.ZeroClawVoiceAgent, "session", property(lambda self: NS(user_state="listening", generate_reply=lambda: replies.append(1))))
    real = asyncio.sleep
    monkeypatch.setattr(oa.asyncio, "sleep", lambda s: real(s / 50))

    async def go():
        _, t = await say(agent, "搜索")
        await real(.05)
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
        await real(.3)
        assert replies == [1] and agent.zc.cancels == 0 and agent.mode == "resume"
        agent.zc.end.set_result("end_turn")
        out = [x async for x in agent.llm_node(None, None, None)]
        assert "做完了1" in "".join(out)
    asyncio.run(go())
