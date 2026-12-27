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
    monkeypatch.setattr(pointer, "locate", lambda img, t, note="": s.found.get(t + "+" if note else t))
    monkeypatch.setattr(pointer.time, "sleep", lambda _: None)
    monkeypatch.setattr(pointer.verify, "spot", lambda img, x, y, t: s.right(x, y, t))
    monkeypatch.setattr(pointer.verify.gateway, "ask_image_sync", lambda *_, **__: '{"change": "按钮按下去了", "ok": true}')
    monkeypatch.setattr(pointer.verify, "line", lambda img, x, y, left=0: next((k.split("里的")[1] for k, v in s.found.items() if v == (x, y) and "里的" in k), ""))
    monkeypatch.setattr(pointer.verify, "word", lambda img, x, y: next((k.split("“")[1].split("”")[0] for k, v in s.found.items() if v == (x, y) and k.startswith("菜单栏的")), ""))
    monkeypatch.setattr(pointer, "covers", lambda img, t, x, y: s.covers)
    monkeypatch.setattr(pointer.verify, "hits", lambda img, x, y, t: s.hits)
    s.covers = s.hits = False
    s.right = lambda x, y, t: (True, t)
    pointer._plan.clear()
    return s


def run(tool, approved=False, **args):
    return tools.execute(tool, args, who="@me:x", via="文字", approved=approved)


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
    ('```json\n{"found": true, "box_2d": [266, 300, 286, 388]}\n```', (.344, .276)), ('{"box_2d": [\n 100,\n 800, 200, 900\n ]}', (.85, .15)),
    ('{"found": false}', None), ('{"found": false, "box_2d": [5, 5, 9, 9]}', None), ('{"box_2d": [0, 1200, 5, 1300]}', None),
    ('{"box_2d": [50, 50, 10, 10]}', None), ('{"point_2d": [344, 266]}', None), ("找不到", None)])
def test_parse(text, xy):
    assert locate.parse(text) == (pytest.approx(xy) if xy else None)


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
    assert c["agents"]["mac"]["skill_bundles"] == ["synneu"] and c["skill_bundles"]["synneu"]["directory"] == "shared/skills/synneu"
    assert c["agents"]["mac"]["mcp_bundles"] == ["desktop"] and c["agents"]["mac"]["acp_enable_mcp"] is True
    assert c["mcp"]["servers"][0]["headers"]["Authorization"] == "Bearer tok" and "# 说明" in new
    assert zd.update(new, "mac", "tok") == new                 # 重复运行不再改动
    assert c["runtime_profiles"][c["agents"]["mac"]["runtime_profile"]]["keep_tool_context_turns"] == zd.KEEP_TURNS
    has = CONFIG.replace('model_provider', 'runtime_profile = "r"\nmodel_provider') + "\n[runtime_profiles.r]\nmax_context_tokens = 9\n"
    assert tomllib.loads(zd.update(has, "mac", "t"))["runtime_profiles"] == {"r": {"keep_tool_context_turns": zd.KEEP_TURNS, "max_tool_iterations": zd.MAX_STEPS, "max_context_tokens": 9}}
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


def test_never_clicks_right_after_aiming(screen, monkeypatch):
    """CONFIRM_MODE=never：不用先移动、不用确认；画面变了重新定位后接着点；找不到仍然不点。"""
    monkeypatch.setattr(pointer, "CONFIRM_MODE", "never")
    r = run("mouse_click", approved=True, target="保存")
    assert "已单击" in r.text and not r.confirm_next and [d[0] for d in screen.done] == ["move", "click"]
    run("mouse_move", target="保存")
    ImageDraw.Draw(screen.img).rectangle((0, 0, 1000, 500), fill="black")
    assert "已单击" in run("mouse_click", approved=True, target="保存").text and screen.done[-1][0] == "click"
    n = len(screen.done)
    assert "没有找到" in run("mouse_click", approved=True, target="不存在").text and len(screen.done) == n


def test_window_buttons(monkeypatch):
    """目标窗口被挡住时先切到最前面；窗口按钮按颜色找到准确位置；其他目标交给模型看图。"""
    from tools import display, macos
    calc = ({"计算器", "calculator"}, "/Calculator.app", (500, 400, 230, 400))
    term = ({"终端", "terminal"}, "/Terminal.app", (100, 100, 800, 500))
    order, opened = [term, calc], []

    def run_(argv, **_):
        opened.append(argv[-1])
        order.sort(key=lambda w: w[1] != argv[-1])
    img = Image.new("RGB", (1600, 900), "black")
    d = ImageDraw.Draw(img)
    for i, c in enumerate([(255, 95, 87), (254, 188, 46), (40, 200, 64)]):
        x, y = (526 + 23 * i) / 1.2, 426 / 1.2
        d.ellipse((x - 6, y - 6, x + 6, y + 6), fill=c)
        d.line((x - 3, y, x + 3, y), fill=(224, 32, 32))               # 鼠标停在上面时出现的符号
    out = io.BytesIO()
    img.save(out, "PNG")
    for k, v in {"IS_MAC": True, "_windows": lambda: list(order), "_run": run_, "_pointer_capture": out.getvalue}.items():
        monkeypatch.setattr(macos, k, v)
    monkeypatch.setattr(macos.time, "sleep", lambda _: None)
    monkeypatch.setattr(display, "current", lambda: ([], {"bounds": [0, 0, 1920, 1080]}))

    def at(t):
        p = macos._find(t)
        return p and (round(p[0] * 1920), round(p[1] * 1080))
    near = lambda p, x: p and abs(p[0] - x) <= 2 and abs(p[1] - 426) <= 2
    assert near(at("计算器的关闭按钮"), 526) and opened == ["/Calculator.app"]
    assert near(at("计算器窗口左上角的红色按钮"), 526) and near(at("Calculator 的最小化按钮"), 549) and near(at("当前窗口的全屏按钮"), 572)
    assert at("计算器的按键 7") is None and len(opened) == 1             # 已经在最前面，位置看图找
    assert at("终端的按钮") is None and opened[-1] == "/Terminal.app"
    assert at("终端的关闭按钮") is None                                   # 那里没有红色圆点：看图找
    n = len(opened)
    assert at("程序坞里的计算器图标") is None and at("弹窗的关闭按钮") is None and len(opened) == n


def test_mouse_first_rule():
    from core.rules import MOUSE_FIRST
    from core.settings import SYSTEM_PROMPT
    assert MOUSE_FIRST in SYSTEM_PROMPT
    once = zd.rules("# AGENTS\n自己写的\n")
    assert MOUSE_FIRST in once and once.startswith("# AGENTS\n自己写的\n") and zd.rules(once) == once
    assert zd.rules(once.replace("优先用鼠标", "旧规则") + "后面的\n") == once + "后面的\n"


def test_tried(screen, monkeypatch):
    monkeypatch.setattr(pointer, "_tried", type(pointer._tried)(maxlen=8))
    assert pointer.tried("") and not pointer.tried("保存")
    run("mouse_click", target="不存在的 按钮")                    # 找不到也算试过
    assert pointer.tried("不存在的") and not pointer.tried("保存")
    monkeypatch.setattr(pointer.time, "monotonic", lambda t=pointer.time.monotonic(): t + pointer.PLAN_TTL + 9)
    assert not pointer.tried("不存在的")


def test_check_before_click(screen, monkeypatch):
    """点之前看画面：位置不对就再找一次，还不对就不点，鼠标也不动。"""
    monkeypatch.setattr(pointer, "CONFIRM_MODE", "never")
    screen.right = lambda x, y, t: (x == .9, "取消按钮")
    r = run("mouse_click", target="保存")
    assert "没有点击" in r.text and "取消按钮" in r.text and not screen.done
    screen.found["保存+"] = (.9, .1)                             # 第二次找对了
    assert "已单击" in run("mouse_click", target="保存").text and screen.done[-1] == ("click", .9, .1, "left", 1)


def test_check_after_click(screen, monkeypatch):
    monkeypatch.setattr(pointer, "CONFIRM_MODE", "never")
    assert "画面没有变化" in run("mouse_click", target="保存").text
    click = lambda *a: ImageDraw.Draw(screen.img).rectangle((300, 200, 700, 400), fill="black")
    monkeypatch.setattr(pointer.backend, "click", click)
    assert "已生效。按钮按下去了。" in run("mouse_click", target="回收站").text
    screen.img = Image.new("RGB", (1000, 500), "white")
    monkeypatch.setattr(pointer.verify.gateway, "ask_image_sync", lambda *_, **__: "不知道")
    assert "没有达到目的" in run("mouse_click", target="回收站").text        # 读不懂的回答不算成功

    def broken(*_, **__):
        raise RuntimeError("网关断开")
    screen.img = Image.new("RGB", (1000, 500), "white")
    monkeypatch.setattr(pointer.verify.gateway, "ask_image_sync", broken)
    r = run("mouse_click", target="回收站").text
    assert "已单击" in r and "没能看画面确认" in r


def test_other_screen_tools_are_checked(screen, monkeypatch):
    from tools import macos
    opened = []

    def run_(argv, **_):
        opened.append(argv)
        ImageDraw.Draw(screen.img).rectangle((300, 200, 700, 400), fill="black")
        return 0, ""
    for k, v in {"IS_MAC": True, "_run": run_, "_ensure_display": lambda: None, "_keep_on_target": lambda: None, "running": dict}.items():
        monkeypatch.setattr(macos, k, v)
    app = {"name": "Calendar"}
    r = run("open_app", **app).text
    assert "已打开 Calendar" in r and "看画面确认：已生效" in r
    r = run("open_app", **app).text
    assert "画面没有变化" in r and len(opened) == 2

    def dark():
        raise RuntimeError("没有录屏权限")
    monkeypatch.setattr(pointer.backend, "capture", dark)
    assert "没有执行" in run("open_app", **app).text and len(opened) == 2    # 看不到画面就不做
    screened = {n for n, t in tools.REGISTRY.items() if t.screen}
    assert screened == {"open_app", "quit_app", "open_url", "run_applescript", "run_shell"}
    assert not tools.REGISTRY["run_shell"].screen({"command": "df -h"}) and tools.REGISTRY["run_shell"].screen({"command": "open -a Safari"})


def test_looks():
    """认得的图标换成外观说法，单元格说明行列；其他的原样。"""
    from tools.looks import cell, describe
    assert describe("程序坞里的访达图标") == describe("Dock 上的 Finder") == "程序坞最左边的蓝白笑脸图标"
    assert "“{" not in describe("菜单栏的控制中心图标") and "月" in describe("菜单栏的控制中心图标")
    assert "饼图形状" in describe("Numbers 的插入图表按钮") and describe("Numbers 的添加工作表按钮", check=True) == "加号"
    assert cell("Numbers 的 B12 单元格") == cell("单元格b12") == ("B", "12") and not cell("保存按钮") and not cell("Pixel7 图标")
    for t in ("访达窗口的关闭按钮", "网页里的“日历”", "保存按钮", "计算器的按键 7", "Numbers“文件”菜单里的“保存…”"):
        assert describe(t) == t


def test_looks_used_for_finding_and_checking(screen, monkeypatch):
    monkeypatch.setattr(pointer, "CONFIRM_MODE", "never")
    look, checked = "程序坞最左边的蓝白笑脸图标", []
    screen.found[look] = (.1, .9)
    screen.right = lambda x, y, t: (checked.append(t) or True, t)
    r = run("mouse_click", target="程序坞里的访达图标").text
    assert "已单击“程序坞里的访达图标”" in r and checked == [look] and look not in r


def test_type_text(screen, monkeypatch):
    from tools import macos
    monkeypatch.setattr(macos, "_numbers", lambda *a: None)      # 只测鼠标；直接写入见 test_numbers.py
    board = ["用户原来的"]

    def clip(text=None, html=""):
        if text is not None:
            board.append(text)
        return board[-1]
    monkeypatch.setattr(macos, "IS_MAC", True)
    monkeypatch.setattr(macos, "_clipboard", clip)
    a = {"text": "a\\tb", "target": "Numbers 的 A1 单元格"}
    assert tools.needs_confirmation("type_text", a) and "A1" in tools.describe_action("type_text", a)
    monkeypatch.setattr(pointer, "_tried", type(pointer._tried)(maxlen=8))
    assert "请先用 mouse_click" in run("type_text", approved=True, **a).text and not screen.done      # 要确认时，没点过就不输入

    monkeypatch.setattr(pointer, "CONFIRM_MODE", "never")
    menu, paste = "菜单栏的“编辑”菜单", "“编辑”菜单里的“粘贴并匹配样式”"
    at = {}
    monkeypatch.setattr(pointer.cells, "find", lambda img, c, r: at.get(c + r))
    assert "看不到它的列标" in run("type_text", approved=True, **a).text and not screen.done
    at["A1"] = (.3, .3)
    screen.found[menu] = (.1, .01)
    assert "没有找到“粘贴并匹配样式”" in run("type_text", approved=True, **a).text
    assert [tuple(round(v, 3) for v in d[1:3]) for d in screen.done if d[0] == "click"] == [(.3, .34), (.3, .3), (.1, .01), (.1, .01)] and board[-1] == "用户原来的"   # 菜单关掉了
    screen.found[paste] = (.1, .2)
    screen.done.clear()
    r = run("type_text", approved=True, **a).text
    assert "已输入" in r and "看画面确认" in r and [tuple(round(v, 3) for v in d[1:3]) for d in screen.done if d[0] == "click"] == [(.3, .34), (.3, .3), (.1, .01), (.1, .2)]
    assert board[-2:] == ["a\tb", "用户原来的"]                   # 粘贴完还原剪贴板
    del screen.found[menu]
    assert "没有“编辑”菜单" in run("type_text", approved=True, text="x").text


def test_cell_selects_table_first(screen, monkeypatch):
    """没选中表格时没有列标：先点左上角，再找。"""
    monkeypatch.setattr(pointer, "CONFIRM_MODE", "never")
    screen.found[pointer.CORNER] = (.2, .2)
    monkeypatch.setattr(pointer.cells, "find", lambda img, c, r: (.6, .4) if c + r == "D4" and any(d[0] == "click" for d in screen.done) else None)
    assert "已单击" in run("mouse_click", target="Numbers 的 D4 单元格").text
    assert [tuple(round(v, 3) for v in d[1:3]) for d in screen.done if d[0] == "click"] == [(.2, .2), (.6, .44), (.6, .4)]


def _sheet(top=5, green=None):
    """画一张表：第 1 行、A 列是灰色表头，后面从第 top 行、第 C 列开始。返回（图，念标号的假函数）。"""
    img = Image.new("RGB", (800, 600), "white")
    d = ImageDraw.Draw(img)
    d.rectangle((60, 100, 800, 130), fill=(180, 180, 180))
    d.rectangle((60, 100, 160, 600), fill=(210, 210, 210))
    ys, xs = [100, *range(130, 600, 30)], [60, *range(160, 800, 100)]
    for y in ys:
        d.line((20, y, 800, y), fill=(120, 120, 120))
    for x in xs:
        d.line((x, 60, x, 90), fill=(120, 120, 120))
        d.line((x, 100, x, 600), fill=(120, 120, 120))
    if green:
        d.rectangle((160 + (green - 3) * 100, 58, 260 + (green - 3) * 100, 92), fill=(0, 210, 78))

    def read(im, x, y, w, h):
        if x > 60:
            return "A" if x < 160 else chr(ord("C") + int((x - 160) // 100)) if 60 < y < 90 else "无"
        return "1" if y < 130 else str(top + int((y - 130) // 30))
    return img, read


@pytest.mark.parametrize("green", [None, 5])
def test_find_cell(monkeypatch, green):
    """按像素找行号栏、列标栏，念出标号确定序号；滚出画面的找不到。"""
    from tools import cells
    img, read = _sheet(green=green)
    monkeypatch.setattr(cells, "_read", read)
    x, y = cells.find(img, "D", "7")
    assert abs(x * 800 - 310) < 4 and abs(y * 600 - 205) < 4
    x, y = cells.find(img, "E", "1")
    assert abs(x * 800 - 410) < 4 and abs(y * 600 - 115) < 8
    assert all(cells.find(img, c, r) is None for c, r in (("D", "4"), ("D", "40"), ("B", "7"), ("Z", "7")))
    r, c = cells.axes(img)
    assert (r.top, c.top) == (5, 3) and abs(r.gap(8, {}) - 90) < 3 and abs(c.gap(4, {}) - 100) < 3
    monkeypatch.setattr(cells, "_read", lambda *a: "7")             # 念出来的对不上，就当作找不到
    assert cells.axes(img) is None


def test_resize_cells(screen, monkeypatch):
    """拖分隔线；接着说“再宽一点”时不用再写是哪个格子。"""
    from tools import cells
    A = lambda bands: cells.Axis(50, bands, 1, 0)
    monkeypatch.setattr(pointer, "_resizing", [])
    monkeypatch.setattr(pointer.cells, "axes", lambda img: tuple(A([(i * n, i * n + n) for i in range(8)]) for n in (30, 100)))
    assert "不知道是哪个格子" in pointer.resize_cells("", 20, 0).text
    pointer.resize_cells("b3 格", 40, 0)
    d = [v for v in screen.done if v[0] == "drag"]
    w, h = screen.img.size
    assert len(d) == 1 and abs(d[0][1] * w - 200) < 1 and abs(d[0][3] * w - 240) < 1
    out = pointer.resize_cells("", 0, 20)
    d = [v for v in screen.done if v[0] == "drag"]
    assert len(d) == 2 and abs(d[1][2] * h - 90) < 1 and abs(d[1][4] * h - 110) < 1
    assert "变化和要求的不一样" in out.text                                    # 假画面没有变：不能说成功
    assert "看不到" in pointer.resize_cells("B30", 0, 20).text


def test_cells_in():
    from tools.looks import cells_in
    assert cells_in("需要调整a11 b9数据格") == [("A", "11"), ("B", "9")] and cells_in("再宽一点") == []


def test_paste_html():
    """公式按“从 A1 开始”换算；换算不了的写成绝对引用。"""
    from tools.cells import paste_html
    cells_ = lambda t, c, r: __import__("re").findall(r"<td>(.*?)</td>", paste_html(t, c, r))
    assert cells_("梨\t4\t6\t=B5*C5", "A", "5") == ["梨", "4", "6", "=B1*C1"]
    assert cells_("=B2*C2\n=SUM(D2:D3)", "A", "1") == ["=B2*C2", "=SUM(D2:D3)"]
    assert cells_("合计\t=SUM(D2:D8)", "A", "9") == ["合计", "=SUM($D$2:$D$8)"]
    assert cells_("=$B$2+AB12\t=IF(C7>1,\"B7\",LOG10(C7))", "C", "7") == ["=$B$2+Z6", "=IF(A1&gt;1,&quot;B7&quot;,LOG10(A1))"]


def test_menu(screen, monkeypatch):
    from tools import macos
    monkeypatch.setattr(macos, "IS_MAC", True)
    screen.found |= {"菜单栏的“插入”菜单": (.1, .01), "“插入”菜单里的“图表”": (.1, .2), "“图表”菜单里的“二维饼图”": (.2, .3)}
    clicks = lambda: [d[1:3] for d in screen.done if d[0] == "click"]
    assert tools.needs_confirmation("menu_click", {"path": "插入 > 图表"})
    assert "已点菜单" in run("menu_click", approved=True, path="插入 > 图表 > 二维饼图").text and clicks() == [(.1, .01), (.2, .3)] and ("move", .1, .2) in screen.done   # 中间一级只停在上面
    screen.done.clear()
    assert "没有找到“三维”" in run("menu_click", approved=True, path="插入 > 图表 > 三维").text and clicks() == [(.1, .01), (.1, .01)]
    assert "至少要两级" in run("menu_click", approved=True, path="文件").text


def test_menu_never_undoes_an_import(screen, monkeypatch):
    """“撤销”那一行会写明撤销什么：是“撤销导入 XML”就不点，否则整个项目会消失。"""
    from tools import macos
    monkeypatch.setattr(macos, "IS_MAC", True)
    screen.found |= {"菜单栏的“编辑”菜单": (.1, .01), "“编辑”菜单里的“撤销”": (.1, .05), "“编辑”菜单里的“撤销导入 XML”": (.1, .05)}
    clicks = lambda: [d[1:3] for d in screen.done if d[0] == "click"]
    monkeypatch.setattr(pointer.verify, "line", lambda *a: "撤销导入 XML")
    assert "删掉刚导入的整个项目" in run("menu_click", approved=True, path="编辑 > 撤销").text and clicks() == [(.1, .01), (.1, .01)]
    screen.done.clear()
    assert "已点菜单" in run("menu_click", approved=True, path="编辑 > 撤销导入 XML").text and clicks()[-1] == (.1, .05)     # 写明了就可以
    monkeypatch.setattr(pointer.verify, "line", lambda *a: "撤销切割")
    assert "已点菜单" in run("menu_click", approved=True, path="编辑 > 撤销").text


def test_menu_text():
    assert pointer._same("保存…", "保存...") and pointer._same("撤销", "撤销粘贴") and pointer._same("粘贴", "粘贴 ⌘V")
    assert not pointer._same("粘贴", "粘贴并匹配样式") and not pointer._same("图表", "表格")


def test_scroll_table(screen, monkeypatch):
    """假的表格：滚轮每格 25 像素，滚动条一像素走 2.5 像素。最后目标行、列要正好贴着表头。"""
    from tools import cells
    pos, W, H = {"x": 7., "y": 13.}, 1600, 900
    heights, widths = [21] * 5 + [66] + [21] * 60, [100, 132] + [100] * 20
    screen.img = Image.new("RGB", (W, H), "white")

    def axis(sizes, off, view, at, low):
        """第 1 格是固定表头，其余的滚动，被表头盖住的部分看不到。"""
        edge, y, bands, first = low + sizes[0], low + sizes[0] - off, [], None
        for i, s in enumerate(sizes[1:], 2):
            if y + s > edge + 1 and y < view:
                first = first or i
                bands.append((round(max(y, edge)), round(y + s)))
            y += s
        return cells.Axis(at, [(low, edge), *bands], first - 1, edge)

    def scroll(x, y, dx, dy):
        pos["x"], pos["y"] = (max(0, min(900, pos["x"] + dx * 25)), max(0, min(700, pos["y"] - dy * 25)))

    def drag(x1, y1, x2, y2):
        pos["x"], pos["y"] = pos["x"] + (x2 - x1) * W * 2.5, pos["y"] + (y2 - y1) * H * 2.5
    monkeypatch.setattr(pointer.cells, "axes", lambda img: (axis(heights, pos["y"], 800, 290, 160), axis(widths, pos["x"], 1090, 115, 300)))
    monkeypatch.setattr(pointer.cells, "thumb", lambda img, a, v: (1093, 300, 256) if v else (600, 791, 320))
    monkeypatch.setattr(pointer.backend, "scroll", scroll)
    monkeypatch.setattr(pointer.backend, "drag", drag)
    out = pointer.scroll_table(3, 5).text
    assert "已精确滚动到位" in out and "第 5 行" in out and "G 列" in out
    assert abs(pos["y"] - 63) <= 3 and abs(pos["x"] - 532) <= 3
    out = pointer.scroll_table(2, -5).text                      # 第 6 行很高，B 列比别的宽
    assert "已精确滚动到位" in out and abs(pos["y"] - (63 + 21 + 66)) <= 3 and pos["x"] <= 3
    out = pointer.scroll_table(-2, 0).text
    assert "已精确滚动到位" in out and "第 5 行" in out and abs(pos["y"] - 63) <= 3
    pos["y"] = 90.                                              # 高的第 6 行被盖住一点，还没量过它
    out = pointer.scroll_table(-2, 0).text
    assert "第 4 行" in out and abs(pos["y"] - 42) <= 3
    assert "没有正好到位" in pointer.scroll_table(500, 0).text


def test_drag_selects_rows(screen, monkeypatch):
    """格子拖到格子：改成拖行号，选中整行；之后按行号的颜色核对。"""
    assert pointer._rows("Numbers 的 A1 单元格", "Numbers 的 D4 单元格") == (1, 4) == pointer._rows("左侧的行号“4”", "左侧的行号 1")
    assert pointer._rows("Numbers 的 A1 单元格", "废纸篓") is None and pointer._rows("文件夹", "废纸篓") is None
    from tools import cells
    monkeypatch.setattr(pointer, "CONFIRM_MODE", "never")
    r = cells.Axis(20, [(100 + i * 30, 130 + i * 30) for i in range(8)], 1, 130)
    c = cells.Axis(70, [(60 + i * 100, 160 + i * 100) for i in range(5)], 1, 160, 60)
    monkeypatch.setattr(pointer.cells, "axes", lambda img: (r, c))
    screen.img = Image.new("RGB", (1000, 500), "white")
    a = {"start": "Numbers 的 A2 单元格", "end": "Numbers 的 D4 单元格"}
    assert "没有选对" in run("mouse_drag", **a).text                       # 画面没变
    d = screen.done[-1]
    assert d[0] == "drag" and [round(v * n) for v, n in zip(d[1:], (1000, 500) * 2)] == [20, 145, 20, 205]
    ImageDraw.Draw(screen.img).rectangle((8, 131, 32, 219), fill=(0, 210, 78))
    assert "已选中第 2–4 行" in run("mouse_drag", **a).text


def test_small_menu_item_is_enlarged(monkeypatch):
    """先在菜单那一块放大后找，位置要换算回整屏。"""
    img = Image.new("RGB", (1600, 900))
    seen = []
    monkeypatch.setattr(pointer, "locate", lambda i, t: seen.append(i.size) or (None if i.size == img.size else (.25, .5)))
    monkeypatch.setattr(pointer.verify, "line", lambda *a: "播放")
    assert pointer._item(img, "显示", "播放", 0, (400, 100, 800, 300)) == ((500 / 1600, 200 / 900), "播放") and seen == [(800, 400)]
    assert pointer._item(img, "显示", "播放") == (None, "")
    # 放大后认成了别的：再看整屏
    seen.clear()
    monkeypatch.setattr(pointer, "locate", lambda i, t: seen.append(i.size) or ((.5, .5) if i.size == img.size else (.25, .9)))
    monkeypatch.setattr(pointer.verify, "line", lambda i, x, y, left: "播放" if x == .5 else "时间线历史记录向前")
    assert pointer._item(img, "显示", "播放", 0, (400, 100, 800, 300)) == ((.5, .5), "播放") and seen == [(800, 400), (1600, 900)]


def test_menu_bar_name_is_checked(monkeypatch):
    """整屏里偏到旁边的菜单时不点，放大菜单栏再找；还是对不上就算没找到。"""
    img = Image.new("RGB", (1600, 900))
    monkeypatch.setattr(pointer, "locate", lambda i, t: (.3, .018) if i.size == img.size else (.46, .12))
    monkeypatch.setattr(pointer.verify, "word", lambda i, x, y: "显示" if round(x, 3) == .23 else "窗口")
    assert pointer._bar(img, "显示") == pytest.approx((.23, .012)) and pointer._bar(img, "窗口") == (.3, .018)
    assert pointer._bar(img, "编辑") is None


def test_line_above_the_screen():
    from tools import verify
    assert verify.line(Image.new("RGB", (1600, 900)), .5, -.02) == ""


def test_menu_of_a_named_app(screen, monkeypatch):
    """“关闭所有应用”：先把应用切到最前面，没切成功就不点，免得退出了别的应用。"""
    from tools import macos
    monkeypatch.setattr(macos, "IS_MAC", True)
    apps = {"Safari浏览器": "/x/Safari.app", "终端": "/x/Terminal.app", "Final Cut Pro": "/x/Final Cut Pro Creator Studio.app"}
    fronts = []
    monkeypatch.setattr(macos, "running", lambda: apps)
    monkeypatch.setattr(macos, "_front", lambda p: fronts.append(p) or p != "/x/Terminal.app")
    screen.found |= {"“应用菜单”菜单里的“退出”": (.05, .3)}
    monkeypatch.setattr(pointer.verify, "line", lambda *a: "退出Safari浏览器")
    clicks = lambda: [d[1:3] for d in screen.done if d[0] == "click"]
    assert "已点菜单" in run("menu_click", approved=True, path="Safari 浏览器 > 退出").text
    assert fronts == ["/x/Safari.app"] and clicks() == [(.036, .013), (.05, .3)]
    screen.done.clear()
    assert "没能切到最前面" in run("menu_click", approved=True, path="终端 > 退出").text
    assert "没有开着" in run("menu_click", approved=True, path="邮件 > 退出").text and not clicks()
    screen.found |= {"菜单栏的“文件”菜单": (.1, .01), "“文件”菜单里的“关闭窗口”": (.1, .2)}
    monkeypatch.setattr(pointer.verify, "line", lambda *a: "关闭窗口")
    assert "已点菜单" in run("menu_click", approved=True, path="Safari浏览器 > 文件 > 关闭窗口").text and clicks() == [(.1, .01), (.1, .2)]


def test_which_app():
    from tools.macos import _which
    apps = {"Safari浏览器": "/x/Safari.app", "终端": "/x/Terminal.app", "Pages 文稿": "/x/Pages.app", "Pixelmator Pro": "/x/Pixelmator Pro.app", "Final Cut Pro": "/x/Final Cut Pro Creator Studio.app"}
    assert _which("safari 浏览器", apps) == _which("Safari", apps) == "/x/Safari.app"
    assert _which("Terminal", apps) == _which("终端", apps) == "/x/Terminal.app" and _which("Final Cut", apps) == "/x/Final Cut Pro Creator Studio.app"
    assert _which("Pro", apps) is None and _which("邮件", apps) is None and _which(" ", apps) is None


def test_open_apps(monkeypatch):
    from tools import macos
    monkeypatch.setattr(macos, "IS_MAC", True)
    monkeypatch.setattr(macos, "running", lambda: {"访达": macos.FINDER, "日历": "/x/Calendar.app"})
    monkeypatch.setattr(macos, "_windows", lambda: [])
    assert "日历\t0 个窗口" in run("open_apps").text and "访达" not in run("open_apps").text
    monkeypatch.setattr(macos, "_windows", lambda: [({"访达"}, macos.FINDER, (0, 0, 900, 500))] * 2)
    assert "访达\t2 个窗口（系统自带" in run("open_apps").text
    monkeypatch.setattr(macos, "running", lambda: {"访达": macos.FINDER})
    monkeypatch.setattr(macos, "_windows", lambda: [])
    assert "没有开着的应用" in run("open_apps").text


def test_quit_reports_whether_the_app_is_gone(screen, monkeypatch):
    """应用名写了两遍也认；弹窗挡着退不掉时，提示先处理弹窗。"""
    from tools import macos
    monkeypatch.setattr(macos, "IS_MAC", True)
    apps = {"音乐": "/x/Music.app"}
    monkeypatch.setattr(macos, "running", lambda: apps)
    monkeypatch.setattr(macos, "_front", lambda p: True)
    monkeypatch.setattr(macos.time, "monotonic", iter(range(0, 9999, 3)).__next__)
    screen.found |= {"“应用菜单”菜单里的“退出”": (.05, .3)}
    monkeypatch.setattr(pointer.verify, "line", lambda *a: "退出音乐")
    assert "停下来问用户" in run("menu_click", approved=True, path="音乐 > 音乐 > 退出").text
    monkeypatch.setattr(macos, "_gone", lambda p: True)
    assert "应用已经退出" in run("menu_click", approved=True, path="音乐 > 退出").text


def test_second_check_needs_both(screen):
    """放大核对说不是（点在人脸、一个字上）：框和更大的画面都说对才点。"""
    screen.right = lambda x, y, t: (False, "花蕊")
    for screen.covers, screen.hits, want in ((True, True, True), (True, False, False), (False, True, False)):
        assert ("还没有点击" in run("mouse_click", target="保存").text) is want
    screen.covers = screen.hits = True
    icon = pointer.Spot("x", .5, .5)
    assert pointer._right(screen.img, icon, "小图标", "带斜线的喇叭") == (False, "花蕊")      # 容易认混的小图标只信放大核对


def test_covers(monkeypatch):
    from tools import locate
    img = Image.new("RGB", (100, 100))
    answer = lambda t: monkeypatch.setattr(locate.gateway, "ask_image_sync", lambda *a, **k: t)
    answer('{"found": true, "box_2d": [200, 100, 400, 300]}')      # 横 0.1–0.3，纵 0.2–0.4
    assert locate.covers(img, "x", .2, .39) and not locate.covers(img, "x", .39, .2)
    for bad in ('{"found": false, "box_2d": [0, 0, 1000, 1000]}', "不知道"):
        answer(bad)
        assert not locate.covers(img, "x", .5, .5)


def test_nth_item_is_not_an_ad():
    from tools.looks import describe
    for t in ("YouTube 搜索结果中第一个视频的缩略图", "搜索结果里的第一首歌曲"):
        assert "不算" in describe(t) and describe(t) == describe(t, check=True)      # 两次说法相同，才会用框再核对一次
    for t in ("第一个广告视频", "“保存”按钮", "第一个标签页"):
        assert describe(t) == t


def test_stops_after_repeated_misses(screen):
    pointer._missed.clear()
    texts = [run("mouse_click", target=f"没有的东西{i}").text for i in range(3)]
    assert ["问用户怎么办" in t for t in texts] == [False, False, True]
    run("mouse_click", target="保存")                          # 找到了就重新数
    assert "问用户怎么办" not in run("mouse_click", target="没有的东西").text
