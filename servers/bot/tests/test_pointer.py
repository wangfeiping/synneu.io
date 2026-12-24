"""鼠标：先定位，确认后才点击；画面变了不点。用假的屏幕和假的定位结果。"""
import io
import tomllib

import pytest
from PIL import Image, ImageDraw

import tools
from deploy import zeroclaw_desktop as zd
from tools import locate, pointer


@pytest.fixture
def screen(monkeypatch):
    class S:
        img = Image.new("RGB", (1000, 500), "white")
        done, found = [], {"保存": (.5, .5), "回收站": (.9, .9)}

        def capture(self):
            out = io.BytesIO()
            self.img.save(out, "PNG")
            return out.getvalue()
    s = S()
    s.done = []
    monkeypatch.setattr(pointer, "backend", pointer.Backend(
        s.capture, lambda *a: s.done.append(("move", *a)), lambda *a: s.done.append(("click", *a)),
        lambda *a: s.done.append(("drag", *a)), lambda *a: s.done.append(("scroll", *a))))
    monkeypatch.setattr(pointer, "locate", lambda img, t: s.found.get(t))
    monkeypatch.setattr(pointer.time, "sleep", lambda _: None)
    pointer._plan.clear()
    return s


def run(name, approved=False, **args):
    return tools.execute(name, args, who="@me:x", via="文字", approved=approved)


def test_click_needs_aim_then_confirm(screen):
    a = {"target": "保存"}
    assert not tools.needs_confirmation("mouse_click", a)      # 还没定位：只会移动
    r = run("mouse_click", **a)
    assert "还没有点击" in r.text and r.image_png and [d[0] for d in screen.done] == ["move"]
    assert tools.needs_confirmation("mouse_click", a) and "红圈" in tools.describe_action("mouse_click", a)
    assert "需要用户确认" in run("mouse_click", **a).text and len(screen.done) == 1
    assert "已双击" in run("mouse_click", approved=True, double=True, **a).text
    assert screen.done[-1] == ("click", .5, .5, "left", 2)
    run("mouse_click", approved=True, **a)                     # 一次确认只点一次
    assert [d[0] for d in screen.done] == ["move", "click", "move"]


def test_approval_is_only_for_the_confirmed_target(screen):
    run("mouse_move", target="保存")
    run("mouse_click", approved=True, target="回收站")
    assert [d[0] for d in screen.done] == ["move", "move"]
    assert "没有找到" in run("mouse_click", target="不存在").text
    assert not tools.needs_confirmation("mouse_click", {"target": "回收站"})   # 找不到时旧的定位也作废


def test_changed_screen_is_not_clicked(screen):
    run("mouse_move", target="保存")
    ImageDraw.Draw(screen.img).rectangle((0, 0, 1000, 500), fill="black")
    assert "画面变了" in run("mouse_click", approved=True, target="保存").text
    assert [d[0] for d in screen.done] == ["move", "move"]


def test_expired(screen, monkeypatch):
    run("mouse_move", target="保存")
    monkeypatch.setattr(pointer, "_planned_at", pointer._planned_at - pointer.PLAN_TTL - 1)
    run("mouse_click", approved=True, target="保存")
    assert [d[0] for d in screen.done] == ["move", "move"]


def test_drag_and_scroll(screen):
    a = {"start": "保存", "end": "回收站"}
    run("mouse_drag", **a)
    assert tools.needs_confirmation("mouse_drag", a) and not tools.needs_confirmation("mouse_drag", {"start": "回收站", "end": "保存"})
    run("mouse_drag", approved=True, **a)
    assert screen.done[-1] == ("drag", .5, .5, .9, .9)
    assert not tools.needs_confirmation("mouse_scroll", {"direction": "down"})
    run("mouse_scroll", direction="down", amount=99)
    assert screen.done[-1] == ("scroll", .5, .5, 0, -30)


@pytest.mark.parametrize("text,xy", [
    ('```json\n[\n\t{"point_2d": [344, 266], "label": "x"}\n]\n```', (.344, .266)), ('{"point_2d": [\n 800,\n 548\n ]}', (.8, .548)),
    ('<points x1="160" y1="659" alt="x">x</points>', (.16, .659)), ('{"found": false}', None), ('{"found": false, "point_2d": [5, 5]}', None), ('{"point_2d": [1200, 5]}', None), ("找不到", None)])
def test_parse(text, xy):
    assert locate.parse(text) == xy


CONFIG = """[agents.mac]
model_provider = "x"
risk_profile = "supervised"

[risk_profiles.supervised]
level = "supervised"
# 说明
allowed_commands = ["*"]

[tools]
optional = ["*"]
"""


def test_zeroclaw_config():
    new = zd.update(CONFIG, "mac", "tok")
    c = tomllib.loads(new)
    r = c["risk_profiles"]["supervised"]
    assert set(zd.ASK) <= set(r["always_ask"]) and "file_read" in r["auto_approve"] and not set(zd.ASK) & set(r["auto_approve"])
    assert c["agents"]["mac"]["mcp_bundles"] == ["desktop"] and c["agents"]["mac"]["acp_enable_mcp"] is True
    assert c["mcp"]["servers"][0]["headers"]["Authorization"] == "Bearer tok" and "# 说明" in new
    assert zd.update(new, "mac", "tok") == new                 # 重复运行不再改动
    own = CONFIG.replace("# 说明", 'auto_approve = [\n  "shell",\n  "desktop__mouse_click"\n]\nalways_ask = ["file_write"]')
    r = tomllib.loads(zd.update(own, "mac", "t"))["risk_profiles"]["supervised"]
    assert r["auto_approve"] == ["shell", *zd.AUTO] and r["always_ask"] == ["file_write", *zd.ASK]


def test_mcp(screen, monkeypatch):
    import asyncio
    from types import SimpleNamespace as NS

    from agents import desktop_mcp as m
    monkeypatch.setattr(m, "TOKEN", "t")
    sent = []

    async def send_image(room, png):
        sent.append(room)
    monkeypatch.setattr(m, "mx", NS(send_image=send_image))
    monkeypatch.setattr(m, "notify_room", lambda: "!r")

    def post(method, params=None, token="t", rid=1):
        async def body():
            return {"id": rid, "method": method, "params": params}
        return asyncio.run(m._handle(NS(headers={"Authorization": f"Bearer {token}"}, json=body)))
    assert post("tools/list", token="x").status == 401 and post("notifications/initialized", rid=None).status == 202
    assert '"mouse_click"' in post("tools/list").text
    assert "isError" in post("tools/call", {"name": "run_shell", "arguments": {"command": "ls"}}).text
    post("tools/call", {"name": "mouse_move", "arguments": {"target": "保存"}})
    post("tools/call", {"name": "mouse_click", "arguments": {"target": "保存"}})
    assert [d[0] for d in screen.done] == ["move", "click"] and sent == ["!r", "!r"]


def test_program_asks_after_aiming(screen, monkeypatch):
    """定位后由程序请用户确认，不靠模型再调用一次；画面变了就重新定位、重新确认。"""
    import asyncio
    import json

    from agents import host_operator as op
    said, images = [], []

    class Mx:
        async def send_text(self, room, text, **_):
            said.append(text)

        async def send_image(self, room, png):
            images.append(png)
    monkeypatch.setattr(op, "mx", Mx())

    async def chat(*_, **__):
        return {"content": "好了"}
    monkeypatch.setattr(op.gateway, "chat", chat)
    calls = [{"id": "c", "function": {"name": "mouse_click", "arguments": json.dumps({"target": "保存"})}}]

    async def flow():
        assert not await op.process_calls("!p", [], calls, "@me:x")
        assert "需要确认：用鼠标单击“保存”" in said[-1] and len(images) == 1
        ImageDraw.Draw(screen.img).rectangle((0, 0, 1000, 500), fill="black")
        await op.resume("!p", op.pending.pop("!p"), True, "@me:x")
        assert "需要确认" in said[-1] and len(images) == 2 and "click" not in [d[0] for d in screen.done]
        await op.resume("!p", op.pending.pop("!p"), True, "@me:x")
        assert screen.done[-1][0] == "click" and said[-1] == "好了" and "!p" not in op.pending
    asyncio.run(flow())


def test_mouse_helper_restarts_once_after_permission(monkeypatch):
    from tools import macos
    monkeypatch.setattr(macos, "_locked", lambda: False)
    monkeypatch.setattr(macos.time, "sleep", lambda _: None)
    ran, answers = [], ["denied", "ok"]
    monkeypatch.setattr(macos, "_run", lambda argv, **_: ran.append(argv))
    monkeypatch.setattr(macos, "_send_mouse", lambda _: answers.pop(0))
    macos._mouse("move 1 1")
    assert len(ran) == 1 and not answers
    answers += ["denied", "denied"]
    with pytest.raises(RuntimeError, match="没有控制 Mac 的权限"):
        macos._mouse("move 1 1")
    assert len(ran) == 2 and not answers


def test_mouse_wakes_display_but_respects_real_lock(monkeypatch):
    from tools import macos
    locked, sent = [True], []
    monkeypatch.setattr(macos.time, "sleep", lambda _: None)
    monkeypatch.setattr(macos, "_locked", lambda: locked[0])
    monkeypatch.setattr(macos, "_send_mouse", lambda c: sent.append(c) or "ok")
    monkeypatch.setattr(macos, "_ensure_display", lambda: None)
    with pytest.raises(RuntimeError, match="已锁屏"):
        macos._mouse("scroll")
    assert not sent
    monkeypatch.setattr(macos, "_ensure_display", lambda: locked.__setitem__(0, False))
    macos._mouse("scroll")
    assert sent == ["scroll"]
