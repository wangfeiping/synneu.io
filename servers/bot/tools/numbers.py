"""直接读写最前面的 Numbers 表格（AppleScript 接口，用 JavaScript 写）：读内容、写格子、选中、列宽行高。

比看画面快，也不会认错窗口；写完从 Numbers 里读回来核对。需要“自动化 → Numbers”权限，没有权限时抛 Unavailable，由调用的一方退回鼠标。
图表、滚动、一点一点拖动仍用鼠标（tools/pointer.py）。
"""
from __future__ import annotations

import json
import re

from tools.cells import letters, number  # noqa: F401  number 给 macos.py 用
from tools.common import run

MAX_READ = 2000          # 一次最多读多少格

_JS = r"""
function run(argv) {
  var a = JSON.parse(argv[0]), n = Application('com.apple.Numbers');
  if (!n.running()) return JSON.stringify({unavailable: 'Numbers 没有打开'});
  var ws = n.windows(), w = null;
  for (var i = 0; i < ws.length && !w; i++) try { if (ws[i].visible() && !ws[i].miniaturized() && ws[i].document()) w = ws[i]; } catch (e) {}
  if (!w) return JSON.stringify({error: '没有打开的表格，或者表格窗口最小化了'});
  var d = w.document(), s = d.activeSheet(), ts = s.tables(), t = null;
  if (!ts.length) return JSON.stringify({error: '当前工作表“' + s.name() + '”里没有表格'});
  if (a.table) { for (var i = 0; i < ts.length; i++) if (ts[i].name() === a.table) t = ts[i]; if (!t) return JSON.stringify({error: '没有叫“' + a.table + '”的表格，有：' + ts.map(function (x) { return x.name(); }).join('、')}); }
  for (var i = 0; i < ts.length && !t; i++) try { if (ts[i].selectionRange()) t = ts[i]; } catch (e) {}
  t = t || ts[0];
  var R = t.rowCount(), C = t.columnCount(), out = {doc: d.name(), sheet: s.name(), table: t.name(), tables: ts.length, charts: s.charts.length};
  function plain(v) { return v === null || v === undefined ? '' : v instanceof Date ? v.toISOString() : v; }
  if (a.op === 'read') {
    if (R * C > a.max) R = Math.max(1, Math.floor(a.max / C));
    var r = t.ranges['A1:' + a.last(C) + R], v = r.cells.value(), f = r.cells.formattedValue(), q = r.cells.formula();
    out.rows = R; out.cols = C; out.total = t.rowCount(); out.values = v.map(plain); out.shown = f.map(plain); out.formulas = q.map(plain);
  } else if (a.op === 'write') {
    var h = a.data.length, k = Math.max.apply(null, a.data.map(function (x) { return x.length; }));
    if (a.row + h - 1 > R) { t.rowCount = a.row + h - 1; R = a.row + h - 1; }
    if (a.col + k - 1 > C) { t.columnCount = a.col + k - 1; C = a.col + k - 1; }
    out.before = []; out.values = []; out.shown = []; out.formulas = [];
    function at(i, j) { return t.cells[(a.row - 1 + i) * C + a.col - 1 + j]; }
    a.data.forEach(function (x, i) { x.forEach(function (v, j) { var c = at(i, j); if (a.old) out.before.push(plain(c.value())); if (v === '') c.clear(); else c.value = v; }); });
    a.data.forEach(function (x, i) { x.forEach(function (v, j) { var c = at(i, j); out.values.push(plain(c.value())); out.shown.push(plain(c.formattedValue())); out.formulas.push(plain(c.formula())); }); });
    if (h * k > 1) try { t.selectionRange = t.ranges[last(a.col) + a.row + ':' + last(a.col + k - 1) + (a.row + h - 1)]; } catch (e) {}   // 接着插图表时用
  } else if (a.op === 'select') {
    t.selectionRange = t.ranges[a.range]; out.range = t.selectionRange().name();
  } else if (a.op === 'size') {
    out.sizes = [];
    a.cols.forEach(function (c) { var x = t.columns[c - 1], o = x.width(); x.width = Math.max(14, o + a.right); out.sizes.push(['c', c, o, x.width()]); });
    a.rows.forEach(function (c) { var x = t.rows[c - 1], o = x.height(); x.height = Math.max(14, o + a.down); out.sizes.push(['r', c, o, x.height()]); });
  }
  return JSON.stringify(out);
}
""".replace("a.last(C)", "last(C)") + r"""
function last(c) { var s = ''; while (c > 0) { s = String.fromCharCode(65 + (c - 1) % 26) + s; c = Math.floor((c - 1) / 26); } return s; }
"""


class Unavailable(Exception):
    """不能直接读写（没有权限、没打开）：退回鼠标。"""


class Failed(Exception):
    """Numbers 说不行，原因可以告诉用户。"""


def call(op: str, timeout: int = 15, **a) -> dict:
    code, out = run(["osascript", "-l", "JavaScript", "-e", _JS, json.dumps({"op": op, **a}, ensure_ascii=False)], timeout)
    if "-1743" in out or "Not authorized" in out or "未获得授权" in out:
        raise Unavailable("没有控制 Numbers 的权限（系统设置 → 隐私与安全性 → 自动化）")
    if code != 0:
        if code < 0 or "timed out" in out or "超时" in out or "-1712" in out:
            raise Failed("Numbers 没有回应，可能有对话框挡着。先用 screenshot(describe=true) 看看，处理完对话框再试；不确定有没有做到一部分，先用 read_table 核对")
        raise Failed(out.strip()[-200:])
    r = json.loads(out.split("\n[stderr]\n")[0])
    if "unavailable" in r:
        raise Unavailable(r["unavailable"])
    if "error" in r:
        raise Failed(r["error"])
    return r


def where(r: dict) -> str:
    return f"“{r['doc']}”的“{r['sheet']}”里的“{r['table']}”"


def _num(v) -> str:
    return f"{v:.10g}" if isinstance(v, (int, float)) and not isinstance(v, bool) else str(v)


def _text(value, shown) -> str:
    """数字用原值，其余用显示的样子（日期、百分比、货币）。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and not str(shown).endswith("%"):
        return _num(value)
    return str(shown or value)


def read(table: str = "") -> str:
    r = call("read", 30, table=table, max=MAX_READ)
    c = r["cols"]
    grid = [[_text(v, s) for v, s in zip(r["values"][i:i + c], r["shown"][i:i + c])] for i in range(0, len(r["values"]), c)]
    height = max((i + 1 for i, row in enumerate(grid) if any(row)), default=0)
    width = max((j + 1 for row in grid for j, v in enumerate(row) if v), default=0)
    if not height:
        return f"{where(r)}是空的（{r['total']} 行 {c} 列）。"
    lines = ["\t".join(["", *(letters(j + 1) for j in range(width))])]
    lines += ["\t".join([str(i + 1), *(v.replace("\n", " ") for v in row[:width])]) for i, row in enumerate(grid[:height]) if any(row)]
    fs = [f"{letters(i % c + 1)}{i // c + 1} {f}" for i, f in enumerate(r["formulas"]) if f]
    text = f"{where(r)}，现在的内容（第一列是行号，第一行是列标，空行没有列出）：\n" + "\n".join(lines)
    if fs:
        text += "\n公式：" + "；".join(fs[:30]) + (f"……共 {len(fs)} 个" if len(fs) > 30 else "")
    if r["rows"] < r["total"]:
        text += f"\n表格太大，只读了前 {r['rows']} 行，共 {r['total']} 行。"
    if r["tables"] > 1:
        text += f"\n这张工作表里共有 {r['tables']} 个表格。"
    return text


def _same(want: str, value, shown) -> bool:
    if want == "":
        return value == ""
    if want.startswith("="):
        return True                       # 公式另外看结果
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        n = re.sub(r"[,，\s¥￥$€%]", "", want)
        try:
            return abs(float(n) - value) < 1e-6 * max(1, abs(value)) or "%" in want and abs(float(n) / 100 - value) < 1e-9
        except ValueError:
            return False
    return str(value) == want or str(shown) == want or not isinstance(value, str) or value.endswith("Z")   # 日期等会换成别的写法


def write(col: int, row: int, text: str) -> str:
    """从（列，行）开始写，制表符分列、换行分行。返回给模型看的结果。"""
    data = [line.split("\t") for line in text.strip("\r\n").replace("\r\n", "\n").split("\n")]
    n = sum(map(len, data))
    r = call("write", 20 + n // 5, col=col, row=row, data=data, old=n <= 4)
    names = [f"{letters(col + j)}{row + i}" for i, line in enumerate(data) for j in range(len(line))]
    flat = [v for line in data for v in line]
    bad = [f"{a} 应是“{w}”，实际是“{_text(v, s)}”" for a, w, v, s in zip(names, flat, r["values"], r["shown"]) if not _same(w, v, s)]
    bad += [f"{a} 的公式 {w} 没有算出结果" for a, w, v, f in zip(names, flat, r["values"], r["formulas"]) if w.startswith("=") and (v == "" or not f)]
    if bad:
        return f"写到了{where(r)}，但读回来不对：{'；'.join(bad[:8])}。不要说已经完成。"
    out = f"已写入{where(r)}的 {names[0]}" + (f"–{names[-1]}" if n > 1 else "") + "，已从表格里读回来核对，内容正确。"
    if n <= 4:
        out += "原来是" + "、".join(f"“{_num(v)}”" if v != "" else "空的" for v in r["before"]) + "。"
    fs = [f"{a}={_text(v, s)}" for a, w, v, s in zip(names, flat, r["values"], r["shown"]) if w.startswith("=")]
    if fs:
        out += "公式的结果：" + "，".join(fs[:20]) + "。"
    return out + ("其他格子里的公式会跟着变，要说出新的结果先用 read_table。" if not fs else "")


def select(start: tuple[str, str], end: tuple[str, str]) -> str:
    r = call("select", range=f"{start[0]}{start[1]}:{end[0]}{end[1]}")
    return f"已选中{where(r)}的 {r['range']}。"


def resize(cells: list[tuple[int, int]], right: int, down: int) -> str:
    """cells：[(列, 行)]。"""
    r = call("size", cols=sorted({c for c, _ in cells}) if right else [], rows=sorted({n for _, n in cells}) if down else [], right=right, down=down)
    return f"已调整{where(r)}：" + "，".join(f"{letters(n) + ' 列宽' if k == 'c' else f'第 {n} 行高'} {_num(round(a, 1))} → {_num(round(b, 1))}" for k, n, a, b in r["sizes"]) + "。"
