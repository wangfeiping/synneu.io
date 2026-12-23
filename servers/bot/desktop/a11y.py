"""列出虚拟桌面当前窗口里的按钮、输入框等，并按位置点击。用系统的 Python 运行（需要 python3-gi 和 gir1.2-atspi-2.0），由 server.py 调用。

  a11y.py list                      → JSON：{"window": 标题, "elements": [{"path", "kind", "label"}]}
  a11y.py click <path> <label>      → 点击；label 用来核对窗口没有变化
"""
import json
import sys

import gi

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi  # noqa: E402

KINDS = {Atspi.Role.PUSH_BUTTON: "按钮", Atspi.Role.TOGGLE_BUTTON: "按钮", Atspi.Role.CHECK_BOX: "复选框", Atspi.Role.RADIO_BUTTON: "单选",
         Atspi.Role.MENU_ITEM: "菜单项", Atspi.Role.MENU: "菜单", Atspi.Role.PAGE_TAB: "标签页", Atspi.Role.LINK: "链接",
         Atspi.Role.LIST_ITEM: "列表项", Atspi.Role.TABLE_CELL: "列表项", Atspi.Role.COMBO_BOX: "下拉框", Atspi.Role.SWITCH: "开关",
         Atspi.Role.ENTRY: "输入框", Atspi.Role.TEXT: "文字", Atspi.Role.LABEL: "文字"}
MAX = 80


def frames():
    desk = Atspi.get_desktop(0)
    for i in range(desk.get_child_count()):
        app = desk.get_child_at_index(i)
        for j in range(app.get_child_count() if app else 0):
            w = app.get_child_at_index(j)
            if w and w.get_state_set().contains(Atspi.StateType.ACTIVE):
                yield f"{i}/{j}", w


def label(node) -> str:
    text = node.get_name() or node.get_description() or ""
    if not text and (t := node.get_text_iface()):
        text = Atspi.Text.get_text(t, 0, min(300, Atspi.Text.get_character_count(t)))
    if not text:  # 图标按钮：名称在里面的文字上
        for i in range(min(node.get_child_count(), 5)):
            c = node.get_child_at_index(i)
            if c and (text := c.get_name()):
                break
    return " ".join((text or "").split())[:80]


def walk(node, path, out):
    if len(out) >= MAX or not node:
        return
    if not node.get_state_set().contains(Atspi.StateType.SHOWING):
        return
    if kind := KINDS.get(node.get_role()):
        if text := label(node):
            out.append({"path": path, "kind": kind, "label": text})
        if kind == "按钮":
            return
    for i in range(min(node.get_child_count(), 200)):
        walk(node.get_child_at_index(i), f"{path}/{i}", out)


def main():
    if sys.argv[1] == "list":
        for path, w in frames():
            out = []
            walk(w, path, out)
            print(json.dumps({"window": w.get_name() or "", "elements": out}, ensure_ascii=False))
            return
        sys.exit("没有找到当前窗口，或这个应用不提供界面信息")
    node = Atspi.get_desktop(0)
    for i in sys.argv[2].split("/"):
        node = node and node.get_child_at_index(int(i))
    if not node or label(node) != sys.argv[3]:
        sys.exit("窗口内容已经变化，请重新读取")
    act = node.get_action_iface()
    if not act or not Atspi.Action.get_n_actions(act):
        if not (c := node.get_component_iface()) or not Atspi.Component.grab_focus(c):
            sys.exit("这个元素不能点击")
        return
    if not Atspi.Action.do_action(act, 0):
        sys.exit("点击没有成功")


main()
