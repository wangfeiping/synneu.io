from agents import zeroclaw_bridge as zc_bridge
from agents.zeroclaw_bridge import StreamCleaner, clean_reply, denied_keys, needs_nudge, permission_action, rejected, tool_action
from agents.zeroclaw import Permission, ToolCall


def test_needs_nudge():
    assert needs_nudge("好的，运行一下 df -h 来看看剩余空间", False)
    assert needs_nudge("用 df 命令就能看到各分区的使用情况", False)
    assert not needs_nudge("磁盘还剩 166G", True)
    assert not needs_nudge("一加一等于二", False)


def test_denied_keys():
    assert denied_keys(Permission("Approve file_write?", "", "file_write")) >= {"file_write"}
    assert "shell" not in denied_keys(Permission("Approve shell?", "approved: false, command: rm x", "shell"))
    assert "rm x" in denied_keys(Permission("Approve shell?", "approved: false, command: rm x", "shell"))


def test_truncated_command():
    p = Permission("Approve shell?", "approved: false, command: echo a && echo b…", "shell")
    assert "看不到" in permission_action(p)
    denied = denied_keys(p)
    assert rejected(ToolCall("1", "echo a && echo bcd; rm x"), denied) and not rejected(ToolCall("1", "echo c"), denied)
    assert "看不到" not in permission_action(Permission("Approve shell?", "approved: false, command: ls", "shell"))


def test_made_up_data():
    made_up = "好的，帮你统计各分区磁盘空间：\n\nroot 文件系统 / 使用 68%，还剩 128G 左右" + "，其他分区正常" * 40
    assert needs_nudge(made_up, False) and not needs_nudge(made_up, True)
    assert needs_nudge("内存还有 12 GB 可用", False)
    assert not needs_nudge("一加一等于 2。", False)
    assert not needs_nudge("1 GB 等于 1024 MB。", False)


def test_mouse_actions():
    def ask(tool, detail):
        return permission_action(Permission(f"Approve {tool}?", detail, tool))
    assert ask("desktop__mouse_click", "button: left, double: true, target: 设置, 第二个按钮") == "用鼠标双击“设置, 第二个按钮”"
    assert ask("desktop__mouse_click", "button: right, target: 桌面") == "用鼠标右键单击“桌面”"
    assert ask("desktop__mouse_drag", "end: 废纸篓, start: 文件 a") == "用鼠标把“文件 a”拖到“废纸篓”"
    assert ask("desktop__type_text", "target: A1 单元格, text: 甲, 乙") == "在“A1 单元格”输入：\n甲, 乙"
    assert tool_action(ToolCall("1", "desktop__mouse_move", raw_input={"target": "保存"})) == "把鼠标移到“保存”"
    p = Permission("Approve desktop__mouse_click?", "target: x", "desktop__mouse_click")
    assert rejected(ToolCall("1", "desktop__mouse_click"), denied_keys(p))


def test_collapsed_placeholder():
    mark = "[Tool exchange: 1 tool call(s) — results collapsed]"
    assert needs_nudge(mark, False) and not needs_nudge(mark, True)
    assert clean_reply(mark) == "" and clean_reply(f"明白了。{mark}屏幕上") == "明白了。\n屏幕上"
    for text, want in ((f"明白了。{mark}屏幕上[1]和[Too", "明白了。屏幕上[1]和[Too"), (mark, ""), (mark[:30], "")):
        c = StreamCleaner()
        assert "".join(map(c.feed, text)) + c.flush() == want       # 逐字到达
        c = StreamCleaner()
        assert c.feed(text) + c.flush() == want


def test_unchecked():
    """用命令操作了界面却没再看画面，要补看；查询类命令不用。"""
    t = lambda *names: [ToolCall(str(i), n) for i, n in enumerate(names)]
    un = zc_bridge.unchecked
    assert un(t("osascript -e 'quit app \"Calculator\"'")) and un(t("desktop__screenshot", "open -a Safari")) and un(t("browser_open"))
    assert not un(t("open -a Safari", "desktop__screenshot")) and not un(t("df -h", "cat open.txt")) and not un([]) and not un(t("desktop__mouse_click"))
