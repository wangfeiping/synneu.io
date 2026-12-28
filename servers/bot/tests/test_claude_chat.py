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
    pytest.importorskip("livekit.plugins.google")
    from voice import claude_voice

    async def watch(_):
        await asyncio.sleep(60)
    monkeypatch.setattr(claude_voice.claude_code, "watch", watch)
    a = claude_voice.ClaudeLiveAgent(None, "@me:x")
    a.told = []

    async def tell(text):
        a.told.append(text)
    monkeypatch.setattr(a, "tell", tell)
    return a


def says(a, text):
    a.heard(SimpleNamespace(transcript=text, is_final=True))


async def until(cond):
    async with asyncio.timeout(8):
        while not cond():
            await asyncio.sleep(0.01)


def test_voice_turn(voice, term):
    async def go():
        term.rows = READY
        await voice._submit("现在几点")
        await until(lambda: term.keys)
        assert term.pasted[0].endswith("）现在几点")
        await voice._on_event({"session": "other", "event": "Stop", "last": "不是这个"})
        await voice._on_event({"session": claude_code.SESSION, "event": "Stop", "last": "三点"})
        await until(lambda: voice.told)
        assert "Claude Code 的结果" in voice.told[0] and "三点" in voice.told[0] and "不是这个" not in voice.told[0]
        await voice.aclose()
    asyncio.run(go())


@pytest.mark.parametrize("rows,said,key", [(PERM, "确认", "1"), (PERM, "不要", "Escape"), (ASK, "第二个", "2"), (ASK, "选一", "1"), (ASK, "算了", "Escape")])
def test_voice_choice(voice, term, rows, said, key):
    async def go():
        term.rows = rows
        q = asyncio.Queue()
        t = asyncio.create_task(voice._dialog(claude_code.parse_dialog(rows), q))
        await until(lambda: not q.empty())
        says(voice, "嗯，我想想")
        assert not voice.perm.done()
        says(voice, said)
        await t
        assert term.keys == [key]
        assert "已经交给" in await voice.run_task(said) and not term.pasted     # 模型又把这句转来：不当成新的话
        await voice.aclose()
    asyncio.run(go())


def test_voice_choice_gone(voice, term):
    """对话框已经在别处回答了：不再按键。"""
    async def go():
        term.rows = PERM
        t = asyncio.create_task(voice._dialog(claude_code.parse_dialog(PERM), asyncio.Queue()))
        await asyncio.sleep(0.05)
        term.rows = READY
        says(voice, "确认")
        await t
        assert not term.keys
        await voice.aclose()
    asyncio.run(go())
