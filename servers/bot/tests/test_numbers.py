"""直接读写 Numbers：解析、核对、退回鼠标。osascript 用假的代替。"""
import json

import pytest
from PIL import Image

from tools import macos, numbers, pointer
from tools.common import ToolResult

HEAD = {"doc": "账本", "sheet": "工作表 1", "table": "表格 1", "tables": 1, "charts": 0}


@pytest.fixture
def osa(monkeypatch):
    calls, box = [], {"code": 0, "out": {}}

    def run(argv, timeout=0):
        calls.append(json.loads(argv[-1]))
        out = box["out"]
        return box["code"], out if isinstance(out, str) else json.dumps({**HEAD, **out})
    monkeypatch.setattr(numbers, "run", run)
    box["calls"] = calls
    return box


def test_read(osa):
    osa["out"] = {"rows": 3, "cols": 3, "total": 3, "values": ["季度", "结余", "", "二季度", 105, "", "", "", ""],
                  "shown": ["季度", "结余", "", "二季度", "105", "", "", "", ""], "formulas": ["", "", "", "", "=B2-C2", "", "", "", ""]}
    out = numbers.read()
    assert "1\t季度\t结余\n2\t二季度\t105" in out and "B2 =B2-C2" in out and "“账本”" in out
    osa["out"] = {"rows": 4, "cols": 1, "total": 4, "values": ["占比", "", "", .15], "shown": ["占比", "", "", "15%"], "formulas": [""] * 4}
    assert numbers.read().endswith("\tA\n1\t占比\n4\t15%")
    osa["out"].update(rows=1, total=500)
    assert "只读了前 1 行，共 500 行" in numbers.read()


def test_write(osa):
    osa["out"] = {"before": [150, 55], "values": [200, 105], "shown": ["200", "105"], "formulas": ["", "=B3-C3"]}
    out = numbers.write(2, 3, "200\t=B3-C3")
    assert osa["calls"][0]["data"] == [["200", "=B3-C3"]] and (osa["calls"][0]["row"], osa["calls"][0]["col"]) == (3, 2)
    assert "B3–C3" in out and "核对，内容正确" in out and "C3=105" in out and "“150”" in out


def test_write_mismatch(osa):
    osa["out"] = {"before": [150], "values": [200150], "shown": ["200150"], "formulas": [""]}
    assert "不要说已经完成" in numbers.write(2, 3, "200")
    osa["out"] = {"before": [""], "values": [""], "shown": [""], "formulas": [""]}
    assert "没有算出结果" in numbers.write(4, 2, "=B2-C2")


@pytest.mark.parametrize("want,value,shown,ok", [
    ("1,200", 1200, "1,200", True), ("15%", .15, "15%", True), ("¥30", 30, "¥30", True), ("", "", "", True), ("", 5, "5", False),
    ("苹果", "苹果", "苹果", True), ("苹果", "香蕉", "香蕉", False), ("abc", 12, "12", False), ("2026-01-02", "2026-01-02T00:00:00.000Z", "2026/1/2", True)])
def test_same(want, value, shown, ok):
    assert numbers._same(want, value, shown) is ok


def test_errors(osa):
    osa.update(code=1, out="execution error: Error: 未获得授权 (-1743)")
    with pytest.raises(numbers.Unavailable):
        numbers.read()
    osa.update(code=-9, out="（超过 15 秒，已结束）")
    with pytest.raises(numbers.Failed, match="对话框"):
        numbers.read()
    osa.update(code=0, out='{"error": "没有打开的表格"}')
    with pytest.raises(numbers.Failed, match="没有打开"):
        numbers.read()


def test_tools_use_numbers_then_fall_back(monkeypatch):
    monkeypatch.setattr(macos, "IS_MAC", True)
    monkeypatch.setattr(macos, "_ensure_display", lambda: "")
    monkeypatch.setattr(macos, "_find", lambda t: None)
    monkeypatch.setattr(macos, "take_screenshot", lambda: b"png")
    monkeypatch.setattr(macos, "_windows", lambda: [({"safari"}, "/A/Safari.app", (0, 0, 900, 900))])
    monkeypatch.setattr(macos, "_clipboard", lambda *a: "")
    monkeypatch.setattr(pointer, "paste", lambda *a, **k: ToolResult("鼠标"))
    monkeypatch.setattr(pointer, "resize_cells", lambda *a: ToolResult("鼠标"))
    monkeypatch.setattr(numbers, "write", lambda c, r, t: f"写 {c},{r} {t!r}")
    sizes = []
    monkeypatch.setattr(numbers, "resize", lambda c, right, down: sizes.append((c, right, down)) or "调整")
    r = macos.type_text("1\\t2", "Numbers 的 B3 单元格")
    assert r.text == "写 2,3 '1\\t2'" and r.image_png == b"png"
    assert macos.type_text("1", "Excel 的 B3 单元格").text == "鼠标"        # 最前面不是 Numbers
    assert macos.type_text("1", "Numbers 的搜索栏").text == "鼠标"          # 不是格子
    macos.resize_cells("A11 B9", 20)
    macos.resize_cells("", 0, 40)                                         # 接着说：还是刚才的格子
    assert sizes == [([(1, 11), (2, 9)], 20, 0), ([(1, 11), (2, 9)], 0, 40)]

    def no(*a):
        raise numbers.Unavailable("没有权限")
    monkeypatch.setattr(numbers, "write", no)
    monkeypatch.setattr(numbers, "resize", no)
    monkeypatch.setattr(numbers, "read", no)
    assert macos.type_text("1", "Numbers 的 B3 单元格").text == "鼠标" and macos.resize_cells("B9", 20).text == "鼠标"
    assert "没有读到" in macos.read_table().text


def test_table_window(monkeypatch):
    from tools import display
    monkeypatch.setattr(display, "current", lambda: ([1], {"bounds": (0, 0, 1000, 500)}))
    monkeypatch.setattr(macos, "_windows", lambda: [({"numbers表格"}, "/A/N.app", (100, 50, 600, 400)), ({"numbers表格"}, "/A/N.app", (0, 0, 990, 490))])
    out = macos._table_window(Image.new("RGB", (2000, 1000), "white"))
    assert out.size == (2000, 1000) and out.getpixel((210, 110)) == (255, 255, 255) and out.getpixel((190, 110)) == (0, 0, 0)
