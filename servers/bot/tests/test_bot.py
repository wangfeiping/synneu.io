"""配置、工具登记、对话历史和确认流程（不连接任何服务）。"""
import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import tools
from agents import host_operator as op
from core import bot, gateway
from tools import common

ROOT = Path(__file__).parent.parent
ME = "@mac:synneu.io"


def start(profile, **env):
    return subprocess.run([sys.executable, "-c", "from core import settings as s; print(s.OPERATOR)"], cwd=ROOT, text=True,
                          capture_output=True, env={"PATH": os.environ["PATH"], "BOT_PROFILE": profile, **env})


def test_profiles():
    assert start("qwen").stdout.strip() == start("claude").stdout.strip() == "False"
    assert start("mac", ALLOWED_USERS="@me:x").stdout.strip() == "True"
    r = start("mac")
    assert r.returncode != 0 and "拒绝启动" in r.stderr
    assert start("mac", ALLOWED_USERS=" , ").returncode != 0
    assert start("mac", ALLOWED_USERS="@me:x", CONFIRM_MODE="nevr").returncode != 0


def test_registry():
    names = set(tools.REGISTRY)
    assert {"run_shell", "open_app", "quit_app", "run_applescript", "screenshot", "notify"} <= names
    spec = tools.REGISTRY["run_shell"].spec["parameters"]
    assert spec["required"] == ["command"] and set(spec["properties"]) == {"command", "timeout"}
    assert tools.needs_confirmation("quit_app", {"name": "X"}) and not tools.needs_confirmation("list_apps", {})
    assert tools.needs_confirmation("run_shell", {"command": "rm x"}) and not tools.needs_confirmation("run_shell", {"command": "ls"})
    assert tools.needs_confirmation("没有这个工具", {})


def test_execute_refuses_secrets(monkeypatch):
    monkeypatch.setattr(common, "CONFIRM_MODE", "never")
    monkeypatch.setattr(tools.REGISTRY["run_shell"], "fn", lambda **_: pytest.fail("不应执行"))
    assert "已拒绝" in tools.execute("run_shell", {"command": "cat .env"}).text


def test_run_timeout_and_stop():
    t = time.time()
    code, out = common.run(["sh", "-c", "echo a; sleep 30 & sleep 30"], timeout=1)
    assert code != 0 and out.startswith("a") and "超过 1 秒" in out and time.time() - t < 5
    res = []
    th = threading.Thread(target=lambda: res.append(common.run(["sh", "-c", "sleep 30"])))
    th.start()
    time.sleep(0.3)
    assert tools.stop_running() == 1
    th.join(5)
    assert "中断" in res[0][1]


class FakeRoom:
    """记录发到房间的消息，并作为对话历史返回。"""
    def __init__(self, monkeypatch, replies):
        self.events, self.requests = [], []
        self.replies = list(replies)
        for obj, name in ((bot.mx, "send"), (bot.mx, "typing"), (bot.mx, "get"), (gateway, "chat")):
            monkeypatch.setattr(obj, name, getattr(self, name))
        monkeypatch.setitem(bot.room_members, "!r", {"@me:x", ME})
        self.ran = []
        monkeypatch.setattr(tools.REGISTRY["run_shell"], "fn", lambda command: self.ran.append(command) or tools.ToolResult("ok"))

    async def send(self, room, content, sender=ME):
        self.events.append({"type": "m.room.message", "event_id": f"$e{len(self.events):09}", "sender": sender, "content": content})
        return self.events[-1]["event_id"]

    async def typing(self, *_): ...

    async def get(self, path, **_):
        return {"chunk": self.events[::-1]}

    async def chat(self, messages, **_):
        self.requests.append(json.loads(json.dumps(messages)))
        return self.replies.pop(0)

    async def say(self, text, sender="@me:x"):
        await self.send("!r", {"msgtype": "m.text", "body": text}, sender)
        await bot.on_message("!r", self.events[-1], op)

    @property
    def last(self):
        return self.events[-1]["content"]["body"]


def call(cmd):
    return {"content": "", "tool_calls": [{"id": "c", "type": "function", "function": {
        "name": "run_shell", "arguments": json.dumps({"command": cmd})}}]}


def test_confirm_cancel_history(monkeypatch):
    r = FakeRoom(monkeypatch, [call("rm a"), {"content": "删好了"}, call("rm b"), {"content": "没有删除"}, {"content": "嗯"}])

    async def run():
        await r.say("删掉 a")
        assert r.last.startswith("⚠️ 需要确认：在终端执行：rm a") and r.ran == []
        await r.say("确认")
        assert r.ran == ["rm a"] and r.last == "删好了"
        await r.say("确认")                              # 没有待确认的操作：不交给模型
        assert "没有等待确认" in r.last and len(r.requests) == 2
        await r.say("删掉 b")
        await r.say("取消")
        assert r.ran == ["rm a"]
        await r.say("你好")
        await r.say("在吗", sender="@other:x")           # 不是允许的账号
        assert r.ran == ["rm a"] and len(r.requests) == 5
    asyncio.run(run())
    # 历史里保留“调用工具 → 回答”，不含确认提示和「确认 / 取消」
    h = r.requests[2][1:]
    assert [m["role"] for m in h] == ["user", "assistant", "tool", "assistant", "user"]
    assert json.loads(h[1]["tool_calls"][0]["function"]["arguments"]) == {"command": "rm a"}
    assert not any("确认" in str(m["content"]) for m in r.requests[4][1:])


def test_mention_rules(monkeypatch):
    monkeypatch.setitem(bot.room_members, "!dm", {"@me:x", ME, "@qwen:x"})
    monkeypatch.setitem(bot.room_members, "!g", {"@me:x", "@you:x", ME})
    assert bot.is_dm("!dm") and not bot.is_dm("!g")
    assert bot.is_bot("@qwen:x") and not bot.is_bot(ME)
    assert bot.is_mentioned("问问 mac mini", {}) and not bot.is_mentioned("你好", {})
