"""直接和 Claude Code 对话：看屏幕判断状态，有对话框时绝不发文字；语音里的批准和选择只看用户说的话。不启动 claude。"""
import asyncio
from types import SimpleNamespace

import pytest

from agents import claude_chat, claude_code

RULE = "─" * 160
WORKING = ["⏺ Waiting 30 seconds · 4s", "✽ Roosting… (8s · ↓ 80 tokens)", RULE, "❯", RULE, "  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt"]
READY = ["⏺ done", RULE, '❯ Try "fix typecheck errors"', RULE, "  ⏵⏵ auto mode on (shift+tab to cycle)"]
ASK = ["❯ 问我", RULE, "  Ask · 颜色偏好", "  你喜欢红色还是蓝色？", "  ❯ 1. 红色", "    2. 蓝色", "  ↑/↓ to navigate · enter to select · esc to cancel"]
PERM = ["  ⎿  $ touch x", RULE, " Bash command", "╌" * 160, " touch x", "╌" * 160, " Do you want to proceed?", " ❯ 1. Yes", "   4. No",
        " tab to amend · ctrl+x r to report unwanted prompt · esc to cancel"]
TRUST = [RULE, " Trust this folder?", " ❯ No, exit", "   Yes, I trust this folder", " enter to confirm · esc to cancel"]


@pytest.mark.parametrize("rows,st", [(WORKING, "working"), (READY, "ready"), (ASK, "dialog"), (PERM, "dialog"), (TRUST, "dialog"), ([], "dialog"),
                                     (READY[:-1] + ["", *ASK[1:]], "dialog"), (["esc to interrupt", *READY], "ready")])
def test_state(rows, st):
    assert claude_code.parse_state(rows) == st


def test_dialog():
    assert claude_code.parse_dialog(PERM) == " Bash command\n touch x\n Do you want to proceed?\n ❯ 1. Yes\n   4. No"
    assert claude_code.is_permission(claude_code.parse_dialog(PERM))
    assert not claude_code.is_permission(claude_code.parse_dialog(ASK)) and not claude_code.is_permission(claude_code.parse_dialog(TRUST))


@pytest.fixture
def term(monkeypatch):
    t = SimpleNamespace(rows=READY, keys=[], pasted=[])
    monkeypatch.setattr(claude_code, "_screen", lambda s: t.rows)
    monkeypatch.setattr(claude_code, "send_key", lambda s, k: t.keys.append(k))
    monkeypatch.setattr(claude_code.subprocess, "run", lambda a, input=None, **k: input is not None and t.pasted.append(input))
    return t


@pytest.fixture
def chat(monkeypatch, term):
    term.sent, term.follows = [], []

    async def post(text, notice=False):
        term.sent.append(text)
    monkeypatch.setattr(claude_chat, "post", post)
    monkeypatch.setattr(claude_chat, "set_notify_room", lambda r: None)
    monkeypatch.setattr(claude_chat, "_follow", lambda: term.follows.append(1))
    return lambda body: asyncio.run(claude_chat.handle("!r", "@me:x", body))


def test_text_is_pasted(chat, term):
    chat("第一行\n第二行\x1b[201~")
    assert term.pasted == ["第一行\n第二行[201~"] and term.keys == ["Enter"] and term.follows


def test_dialog_never_gets_text(chat, term):
    term.rows = PERM
    chat("不要执行")
    assert not term.keys and not term.pasted and "没有发给" in term.sent[0] and "Do you want" in term.sent[0]
    chat("1")
    chat("esc")
    chat("取消")
    assert term.keys == ["1", "Escape", "Escape"] and not term.pasted


def test_stop(chat, term):
    chat("停")
    assert not term.keys and "没有正在做" in term.sent[-1]
    term.rows = WORKING
    chat("停")
    assert term.keys == ["Escape"]


def test_digit_without_dialog_is_text(chat, term):
    chat("2")
    assert term.pasted == ["2"]


def test_not_running(chat, term):
    term.rows = None
    chat("你好")
    assert not term.pasted and "没有运行" in term.sent[0]


def test_follow(term, monkeypatch):
    real = asyncio.wait_for
    monkeypatch.setattr(claude_code.asyncio, "wait_for", lambda aw, t: real(aw, 0.01))
    monkeypatch.setattr(claude_code, "capture", lambda s, n: "屏幕")

    async def go():
        q, got = asyncio.Queue(), []
        term.rows = PERM
        async for kind, text in claude_code.follow("s", q):
            got.append(kind)
            if kind == "dialog":
                term.rows = WORKING
                q.put_nowait({"event": "Notification"})
                q.put_nowait({"event": "Stop", "last": " 好了 "})
        assert got == ["dialog", "done"] and text == "好了"
        term.rows = READY
        assert [k async for k, _ in claude_code.follow("s", q)] == ["idle"]
        term.rows = None
        assert [k async for k, _ in claude_code.follow("s", q)] == ["gone"]
    asyncio.run(go())


def test_mac_does_not_forward_twice(monkeypatch):
    from agents import host_operator as op
    sent = []

    async def send(room, text, **k):
        sent.append(text)
    monkeypatch.setattr(op, "notify_room", lambda: "!r")
    monkeypatch.setattr(op.mx, "send_text", send)
    monkeypatch.setattr(op, "CLAUDE_HAS_CHAT", True)
    for s in (claude_code.SESSION, "claude-other"):
        asyncio.run(op.on_claude_event({"event": "Stop", "session": s, "last": "x"}))
    assert len(sent) == 1 and "claude-other" in sent[0]


# ── 通话 ──


@pytest.fixture
def voice(monkeypatch, term):
    pytest.importorskip("livekit.agents")
    from voice import claude_voice as cv

    async def none(*a):
        pass

    async def watch(_):
        await asyncio.sleep(60)
    monkeypatch.setattr(cv, "screen_command", none)
    monkeypatch.setattr(cv.claude_code, "watch", watch)
    return cv.ClaudeVoiceAgent(None, "@me:x")


async def say(a, text):
    """用户说一句话；返回（念出来的内容，念的任务）。"""
    await a.on_user_turn_completed(None, SimpleNamespace(text_content=text))
    out = []

    async def speak():
        async for t in a.llm_node(None, None, None):
            out.append(t)
    return out, asyncio.create_task(speak())


def stop_event(text, session=claude_code.SESSION):
    return {"session": session, "event": "Stop", "last": text}


async def until(cond):
    async with asyncio.timeout(8):
        while not cond():
            await asyncio.sleep(0.01)


def test_voice_turn(voice, term):
    async def go():
        out, t = await say(voice, "现在几点")
        await until(lambda: term.keys)
        assert term.pasted[0].endswith("）现在几点")
        await voice._on_event(stop_event("不是这个", "other"))
        await voice._on_event(stop_event("**三点**"))
        await t
        assert out == ["三点"]
        await voice.aclose()
    asyncio.run(go())


def test_voice_new_request_waits(voice, term):
    """做事时说的新要求排在后面，不打断 Claude。"""
    async def go():
        _, t = await say(voice, "查一下日志")
        await until(lambda: term.keys)
        t.cancel()                                          # 用户开口，停止说话
        await asyncio.gather(t, return_exceptions=True)
        term.rows = WORKING
        out, t = await say(voice, "再看看磁盘")
        await until(lambda: out)
        assert "记下了" in out[0] and len(term.pasted) == 1
        await voice._on_event(stop_event("日志正常"))
        await until(lambda: len(term.keys) == 2)
        await voice._on_event(stop_event("磁盘还多"))
        await t
        assert out[1:] == ["日志正常", "磁盘还多"] and term.keys == ["Enter", "Enter"] and term.pasted[1].endswith("再看看磁盘")
        await voice.aclose()
    asyncio.run(go())


def test_voice_stop(voice, term, monkeypatch):
    async def go():
        _, t = await say(voice, "查一下日志")
        await until(lambda: term.keys)
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
        term.rows = WORKING
        out, t = await say(voice, "停")
        assert term.keys == ["Enter", "Escape"]
        term.rows = None                                    # 不等 6 秒：当作会话结束
        await t
        assert out == ["好的，已经停下了。"]
        await voice.aclose()
    asyncio.run(go())


@pytest.mark.parametrize("rows,said,key", [(PERM, "确认", "1"), (PERM, "不要", "Escape"), (ASK, "第二个", "2"), (ASK, "选一", "1"), (ASK, "算了", "Escape")])
def test_voice_choice(voice, term, rows, said, key):
    async def go():
        out, t = await say(voice, "做这件事")
        await until(lambda: term.keys)
        term.rows = rows
        await t                                             # 念出问题后等用户
        assert "Claude Code" in out[-1] and voice.perm
        out, t = await say(voice, "嗯，我想想")
        await t
        assert "没听清" in out[-1] and not voice.perm.done()
        out, t = await say(voice, said)
        await until(lambda: len(term.keys) == 2)
        assert term.keys == ["Enter", key] and len(term.pasted) == 1
        term.rows = WORKING
        await voice._on_event(stop_event("好了"))
        await t
        assert out[-1] == "好了"
        await voice.aclose()
    asyncio.run(go())


def test_voice_choice_gone(voice, term):
    """对话框已经在别处回答了：不再按键。"""
    async def go():
        term.rows = PERM
        t = asyncio.create_task(voice._dialog(claude_code.parse_dialog(PERM), asyncio.Queue()))
        await asyncio.sleep(0.05)
        term.rows = READY
        voice.perm.set_result("1")
        await t
        assert not term.keys
        await voice.aclose()
    asyncio.run(go())


def test_speakable():
    pytest.importorskip("livekit.agents")
    from voice.claude_voice import speakable
    assert speakable("看 [文档](https://a.b/c)\n```py\nx=1\n```") == "看 文档\n（代码在聊天里）"
    long = speakable("这是一句话。" * 200)
    assert len(long) < 430 and "完整内容在聊天里" in long
