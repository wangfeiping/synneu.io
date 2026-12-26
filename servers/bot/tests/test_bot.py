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
from core import bot, gateway, settings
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
    assert "已拒绝" in tools.execute("run_shell", {"command": "cat .env"}, who="@me:x", via="文字").text
    monkeypatch.setattr(common, "CONFIRM_MODE", "risky")
    assert "需要用户确认" in tools.execute("run_shell", {"command": "rm x"}, who="@me:x", via="文字").text
    assert [json.loads(x)["decision"] for x in (settings.STATE_DIR / "audit.jsonl").read_text().splitlines()[-2:]] == ["refused"] * 2


def test_commands_do_not_see_secrets(monkeypatch):
    monkeypatch.setenv("GATEWAY_TOKEN", "s3cret")
    assert "s3cret" not in common.run(["env"])[1] and "PATH=" in common.run(["env"])[1]


def test_linux_tools():
    code = ("import tools, tools.linux as l, re, pathlib\n"
            "assert {'run_shell', 'system_status', 'service_status', 'service_logs', 'restart_service', 'browser_open'} <= set(tools.REGISTRY)\n"
            "sh = {'command': 'touch x'}\n"
            "assert tools.text_only('run_shell', sh) and tools.needs_confirmation('run_shell', sh)\n"
            "assert not tools.needs_confirmation('run_shell', {'command': 'df -h'})\n"
            "assert tools.needs_confirmation('restart_service', {'name': 'speech'}) and not tools.text_only('restart_service', {'name': 'speech'})\n"
            "assert '不能重启' in l.restart_service('postgres').text\n"
            "op = pathlib.Path('deploy/ubuntu/op').read_text()\n"
            "assert tuple(re.search(r'SERVICES=\" (.*) \"', op)[1].split()) == l.SERVICES\n")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, env={
        "PATH": os.environ["PATH"], "BOT_PROFILE": "ubuntu", "ALLOWED_USERS": "@me:x", "STATE_DIR": os.environ["STATE_DIR"]})
    assert r.returncode == 0, r.stderr
    for op in ("", "status:x", "restart:postgres", "restart:speech;id", "restart:../x", "rm", "logs:", "restart:speech\nid", "restart: "):
        assert subprocess.run(["bash", "deploy/ubuntu/op", op], cwd=ROOT).returncode == 2, op


def test_desktop_tools(tmp_path):
    """用假的桌面服务：哪些要确认、确认时显示元素名称、失败要说清楚。"""
    code = r"""
import base64, io, json, socket, threading, tools, tools.desktop as d
from PIL import Image
out = io.BytesIO(); Image.new("RGB", (100, 80)).save(out, "PNG"); shot = base64.b64encode(out.getvalue()).decode()
page = {"url": "u", "title": "t", "text": "x", "elements": [{"ref": 7, "kind": "按钮", "label": "付款"}]}
seen = []
srv = socket.socket(socket.AF_UNIX); srv.bind(d.SOCKET); srv.listen()
def serve():
    while True:
        c, _ = srv.accept(); q = json.loads(c.makefile().readline())
        if q["op"] != "shot": seen.append(q["op"])
        c.sendall(json.dumps({"ok": shot} if q["op"] == "shot" else {"ok": page} if q["op"] in ("browse", "read") else {"error": "没有这个窗口"}).encode()); c.close()
threading.Thread(target=serve, daemon=True).start()
ask = tools.needs_confirmation
assert not any(ask(n, {}) for n in ("browser_open", "browser_read", "desktop_status", "open_app", "app_read", "screenshot"))
assert all(ask(n, {}) for n in ("close_window", "screen_type", "screen_key"))
assert all(tools.text_only(n, {}) for n in ("screen_type", "screen_key"))
assert "[7] 按钮 付款" in tools.execute("browser_open", {"url": "u"}, who="@me:x", via="文字").text
pay = {"name": "付款"}
assert "按钮“付款”" in tools.describe_action("browser_click", pay)
# 优先用鼠标：没用鼠标试过的，按名称点击不执行，也不问用户
assert not ask("browser_click", pay) and "先用鼠标" in tools.execute("browser_click", pay, who="@me:x", via="文字", approved=True).text
assert "先用鼠标" in tools.execute("app_click", pay, who="@me:x", via="文字", approved=True).text and seen == ["browse"]
import time
from tools import pointer
pointer._tried.extend([("付款按钮", time.monotonic()), ("7", time.monotonic())])
assert all(ask(n, {**pay, "text": "x"}) for n in ("browser_click", "browser_type"))
assert "没有得到" not in (t := tools.execute("browser_click", pay, who="@me:x", via="文字").text) and "需要用户确认" in t
# 名称对不上（模型猜的编号）：不问用户，也绝不点击，只返回当前元素
assert not ask("browser_click", {"name": "7", "ref": 7}) and not ask("app_click", pay)
t = tools.execute("browser_click", {"name": "7", "ref": 7}, who="@me:x", via="文字").text
assert "没有执行" in t and "[7] 按钮 付款" in t
assert seen == ["browse", "read"]
r = tools.execute("close_window", {"title": "x"}, who="@me:x", via="文字", approved=True).text
assert "没有成功" in r and "没有这个窗口" in r
"""
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, env={
        "PATH": os.environ["PATH"], "BOT_PROFILE": "ubuntu", "ALLOWED_USERS": "@me:x", "STATE_DIR": os.environ["STATE_DIR"],
        "DESKTOP_SOCKET": str(tmp_path / "s")})
    assert r.returncode == 0, r.stderr


def test_claims():
    assert all(op.CLAIM_RE.search(x) for x in ("我已经为您在虚拟桌面上打开了计算器", "已为您关闭窗口", "已在搜索框里填写"))
    assert not op.CLAIM_RE.search("今天东京多云，7 度")


def test_run_timeout_and_stop():
    t = time.time()
    code, out = common.run(["sh", "-c", "echo a; sleep 30 & sleep 30"], timeout=1)
    assert code != 0 and out.startswith("a") and "超过 1 秒" in out and time.time() - t < 5
    res = []
    def work():
        tools.scope.set("!a")
        res.append(common.run(["sh", "-c", "sleep 30"]))
    th = threading.Thread(target=work)
    th.start()
    time.sleep(0.3)
    assert tools.stop_running("!b") == 0 and tools.stop_running("!a") == 1   # 只影响自己的房间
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
    r = FakeRoom(monkeypatch, [call("rm a"), {"content": "删好了"}, call("rm b"), {"content": "嗯"}])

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
        assert r.ran == ["rm a"] and len(r.requests) == 4
    asyncio.run(run())
    log = [json.loads(x) for x in (settings.STATE_DIR / "audit.jsonl").read_text().splitlines()[-2:]]
    assert [(x["who"], x["decision"], x["action"]) for x in log] == [
        ("@me:x", "confirmed", "在终端执行：rm a"), ("@me:x", "cancelled", "在终端执行：rm b")]
    # 历史里保留“调用工具 → 回答”，不含确认提示和「确认 / 取消」
    h = r.requests[2][1:]
    assert [m["role"] for m in h] == ["user", "assistant", "tool", "assistant", "user"]
    assert json.loads(h[1]["tool_calls"][0]["function"]["arguments"]) == {"command": "rm a"}
    last = r.requests[3][1:]
    assert not any("需要确认" in str(m["content"]) for m in last)
    assert any(m["role"] == "tool" and "用户取消了" in m["content"] for m in last)   # 模型知道 rm b 已取消


def test_explicit_command(monkeypatch):
    """用户写明了命令：按原样执行，不经过模型。"""
    r = FakeRoom(monkeypatch, [{"content": "好"}])

    async def run():
        await r.say("在终端执行：sleep 60 && echo done")
        assert r.last.startswith("⚠️ 需要确认：在终端执行：sleep 60 && echo done") and not r.requests
        await r.say("确认")
    asyncio.run(run())
    assert r.ran == ["sleep 60 && echo done"] and len(r.requests) == 1


@pytest.mark.parametrize("text,cmd", [
    ("运行 date", "date"), ("在终端执行：echo 你好", "echo 你好"), ("请执行命令 `ls -la`", "ls -la"), ("执行:df -h", "df -h"),
    ("运行 git pull 一下", None), ("不要执行：rm x", None), ("昨天运行 date 了吗", None), ("看看磁盘", None),
])
def test_explicit_command_parsing(text, cmd):
    assert op.explicit_command([{"role": "user", "content": text}]) == cmd


def test_verbal_confirmation_is_nudged(monkeypatch):
    r = FakeRoom(monkeypatch, [{"content": "请确认是否继续执行重启操作"}, call("rm a")])
    asyncio.run(r.say("重启一下"))
    assert r.last.startswith("⚠️ 需要确认：在终端执行：rm a")


def test_mention_rules(monkeypatch):
    monkeypatch.setitem(bot.room_members, "!dm", {"@me:x", ME, "@qwen:x"})
    monkeypatch.setitem(bot.room_members, "!g", {"@me:x", "@you:x", ME})
    assert bot.is_dm("!dm") and not bot.is_dm("!g")
    assert bot.is_bot("@qwen:x") and not bot.is_bot(ME)
    assert bot.is_mentioned("问问 mac mini", {}) and not bot.is_mentioned("你好", {})


def test_messages_queue_while_busy(monkeypatch):
    r = FakeRoom(monkeypatch, [call("ls"), {"content": "一"}, {"content": "二"}])
    monkeypatch.setattr(tools.REGISTRY["run_shell"], "fn", lambda command: time.sleep(0.3) or tools.ToolResult("ok"))

    async def run():
        first = asyncio.create_task(r.say("列出文件"))
        await asyncio.sleep(0.1)
        await r.say("你好")
        assert "接着处理" in r.last
        await first
        assert r.last == "二" and not op.busy
    asyncio.run(run())


def test_user_deletes_chat(monkeypatch, tmp_path):
    """用户删除会话：bot 退出空房间，通知退回到上一个还在用的私聊；还有真人时不退出。"""
    from agents import notify
    monkeypatch.setattr(notify, "_FILE", tmp_path / "room")
    monkeypatch.setattr(notify, "STATE_DIR", tmp_path)
    monkeypatch.delenv("CLAUDE_NOTIFY_ROOM", raising=False)
    left = []

    async def leave(room_id):
        left.append(room_id)
    monkeypatch.setattr(bot.mx, "leave", leave)
    for room in ("!old", "!new", "!old", "!new"):
        notify.set_notify_room(room)
    assert notify.notify_room() == "!new"

    monkeypatch.setitem(bot.room_members, "!new", {ME, "@voice:x"})
    monkeypatch.setitem(bot.room_members, "!g", {ME, "@me:x"})
    assert bot.nobody_left("!new") and not bot.nobody_left("!g") and not bot.nobody_left("!unknown")
    asyncio.run(bot.close_room("!new", op))
    assert left == ["!new"] and notify.notify_room() == "!old"
    notify.forget_notify_room("!old")
    assert notify.notify_room() is None
