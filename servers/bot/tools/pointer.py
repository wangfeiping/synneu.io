"""用鼠标操作屏幕（@mac 和 @ubuntu 共用）：模型说出要点的东西，程序看截图找到位置。

分两步，因为模型可能找错位置：
  1. 先把鼠标移过去，把标出位置的截图发给用户（不用确认）；
  2. 用户确认后才点击或拖动。点击前核对那个位置的画面没有变，变了就不点，重新找。
没有先定位就要求点击时只做第 1 步，然后由程序请用户确认（ToolResult.confirm_next）。移动和滚动不需要确认。
CONFIRM_MODE=never 时不用确认：定位后马上点击。
不管要不要用户确认，点击前后程序都自己看画面确认（verify.py）：那里不是要点的东西就不点，点完看有没有生效。
macos.py / desktop.py 用 use() 提供截图和鼠标操作。
"""
from __future__ import annotations

import io
import logging
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable

from PIL import Image, ImageChops, ImageDraw, ImageStat

from core.settings import CONFIRM_MODE
from tools.common import CONFIRM, SAFE, ToolResult, tool
from tools.locate import covers, locate
from tools.looks import cell, cells_in, describe
from tools import cells, verify

log = logging.getLogger("bot.pointer")
PLAN_TTL = 300        # 定位结果的有效时间（和等待确认的时间一致）
CHANGED = 12          # 点击位置附近的平均亮度差超过它就算画面变了
CORNER = "表格左上角的第一个格子"
NO_TABLE = "看不到表格的行号和列标。请先点一下表格里的格子。"
BUTTONS = {"left": "单击", "right": "右键单击", "middle": "中键单击"}
DIRECTIONS = {"up": (0, 1), "down": (0, -1), "left": (-1, 0), "right": (1, 0)}


@dataclass
class Backend:
    capture: Callable[[], bytes]     # 当前屏幕的 PNG，不带鼠标指针；失败时抛异常
    move: Callable[[float, float], None]                              # 坐标都按 0–1 归一化
    click: Callable[[float, float, str, int], None]                   # x, y, left/right/middle, 次数
    drag: Callable[[float, float, float, float], None]
    scroll: Callable[[float, float, int, int], None]                  # x, y, 横向格数（右为正）, 纵向格数（上为正）
    find: Callable[[str], tuple[float, float] | None] = lambda t: None   # 截图前调用：把目标所在的窗口切到最前面；不用看图就知道位置的直接返回


@dataclass
class Spot:
    target: str
    x: float
    y: float
    around: Image.Image | None = None    # 定位时这个位置附近的画面


backend: Backend | None = None
_plan: list[Spot] = []                   # 最近一次定位的结果：点击是一个位置，拖动是起点和终点
_planned_at = 0.0
_tried: deque[tuple[str, float]] = deque(maxlen=8)   # 最近用鼠标点过的东西
_missed: list[float] = []                # 连续没点中的时间；点中了就清空
MISSES, MISS_TTL = 3, 180
_resizing: list[tuple[str, str]] = []    # 正在调整大小的格子：接着说“再宽一点”时不用重复
direct_select: Callable[[tuple[str, str], tuple[str, str]], ToolResult | None] | None = None   # 不用鼠标直接选中一片格子（macos.py），做不到返回 None
ROW = .0222                              # 菜单里一行的高度（占屏幕高度）
_lock = threading.Lock()                 # 文字和通话可能同时来：一次做一件事


def use(b: Backend) -> None:
    global backend
    backend = b


def tried(name: str) -> bool:
    """最近几分钟用鼠标点过它吗（没有名称的不检查）。按名称点击的工具是备用的，用它判断能不能用。"""
    name = _name(name).lower()
    return not name or any(name in t and time.monotonic() - at < PLAN_TTL for t, at in _tried)


def shot() -> Image.Image:
    return Image.open(io.BytesIO(backend.capture())).convert("RGB")


def _png(img: Image.Image) -> bytes:
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def _around(img: Image.Image, s: Spot) -> Image.Image:
    """位置附近的一小块。主要取指针上方：鼠标停留时弹出的提示文字在下方，不算画面变化。"""
    w, h = img.size
    x, y = s.x * w, s.y * h
    return img.crop((int(x - w * .03), int(y - h * .03), int(x + w * .03), int(y + h * .012))).convert("L").resize((48, 24))


def _changed(img: Image.Image, s: Spot) -> bool:
    return ImageStat.Stat(ImageChops.difference(_around(img, s), s.around)).mean[0] > CHANGED


def _mark(img: Image.Image, spots: list[Spot]) -> bytes:
    out = img.copy()
    d = ImageDraw.Draw(out)
    w, h = out.size
    pts = [(s.x * w, s.y * h) for s in spots]
    if len(pts) == 2:
        d.line(pts, fill="red", width=3)
    for x, y in pts:
        d.ellipse((x - 22, y - 22, x + 22, y + 22), outline="white", width=6)
        d.ellipse((x - 20, y - 20, x + 20, y + 20), outline="red", width=3)
        d.ellipse((x - 2, y - 2, x + 2, y + 2), fill="red")
    return _png(out)


def _name(v) -> str:
    return " ".join(str(v or "").split())


def _ready(*targets) -> bool:
    return [s.target for s in _plan] == [_name(t) for t in targets] and time.monotonic() - _planned_at < PLAN_TTL


def _unselect(s: Spot) -> None:
    """单元格已经选中时，再点会进入编辑，拖动会变成移动内容：先点它下面的格子。"""
    if cell(s.target):
        backend.click(s.x, min(s.y + .04, .99), "left", 1)
        time.sleep(.6)


def _right(img: Image.Image, s: Spot, look: str, seen: str) -> tuple[bool, str]:
    """要点的位置对不对：(对不对, 那里是什么)。放大核对没通过时，框出的范围和更大的画面都说对，才算对（reflex4 实测误拒 11/18 → 3/18，没有多放错）。"""
    ok, inside = verify.spot(img, s.x, s.y, seen)
    if ok or seen != look:                # 写了专门核对说法的小图标容易认混，只信放大核对
        return ok, inside
    with ThreadPoolExecutor(2) as ex:
        a, b = ex.submit(covers, img, look, s.x, s.y), ex.submit(verify.hits, img, s.x, s.y, look)
        return a.result() and b.result(), inside


def _aim(targets: list[str], then: str, note: str = "", confirm: bool = False) -> ToolResult:
    """定位；连续几次找不到时，让模型停下来问用户，不要一直换说法试。"""
    r = _locate_all(targets, then, note, confirm)
    if _plan:
        return r
    now = time.monotonic()
    _missed[:] = [t for t in _missed if now - t < MISS_TTL] + [now]
    if len(_missed) >= MISSES:
        r.text += f"\n已经连续 {len(_missed)} 次没有找对位置。不要再换说法试了：告诉用户想点的是什么、为什么点不到，问用户怎么办。"
    return r


def _locate_all(targets: list[str], then: str, note: str, confirm: bool) -> ToolResult:
    """找到各个位置，把鼠标移到第一个上，返回标出位置的截图。"""
    global _planned_at
    _plan.clear()
    targets = [_name(t) for t in targets]
    _tried.extend((t.lower(), time.monotonic()) for t in targets)
    known = [backend.find(t) for t in targets]
    img = shot()
    for i, t in enumerate(targets):
        if not known[i] and (c := cell(t)):
            if t_ := _table(img):                         # 不在画面里就先滚动过去
                img, *a = t_
                goal = [int(c[1]), cells.number(c[0])]
                if any(hidden := [not x.band(n) for x, n in zip(a, goal)]):
                    img = _scroll_to(a, [max(n, 2) for n in goal], hidden)[0]
                    known = [p if k == i or not p else backend.find(targets[k]) or (cells.find(img, *cell(targets[k])) if cell(targets[k]) else None)
                             for k, p in enumerate(known)]        # 画面动了，前面找到的位置要重新找
            else:
                img = shot()
            known[i] = cells.find(img, *c)
            if not known[i]:
                return ToolResult(f"{note}没有点击。屏幕上没有找到“{t}”：看不到它的列标或行号。请先点一下表格再试。")
    spots = []
    for t, p in zip(targets, known):
        if not t or not (p := p or locate(img, describe(t))):
            return ToolResult(f"{note}没有点击。屏幕上没有找到“{t}”。请换个说法描述它（上面的文字、颜色、在哪个窗口的什么位置），"
                              "或者用 screenshot(describe=true) 看看屏幕上有什么。")
        spots.append(Spot(t, *p))
    for s in spots:                       # 点之前看画面确认：那里是不是要点的东西；不是就再找一次
        if cell(s.target):
            continue                      # 找的时候已经核对过列标和行号
        look, seen = describe(s.target), describe(s.target, check=True)
        ok, inside = _right(img, s, look, seen)
        if not ok and (p := locate(img, look, f"注意：y={s.y * 1000:.0f}、x={s.x * 1000:.0f} 处是“{inside}”，不是它。")):
            s.x, s.y = p
            ok, inside = _right(img, s, look, seen)
        if not ok:
            return ToolResult(f"{note}没有点击。看画面确认：找到的位置是“{inside}”，不是“{s.target}”。请换个更具体的说法，"
                              "或者用 screenshot(describe=true) 看看屏幕上有什么。", image_png=_mark(img, [s]))
    backend.move(spots[0].x, spots[0].y)
    time.sleep(0.6)                       # 等鼠标悬停的高亮显示出来，作为之后比较的基准
    img = shot()
    for s in spots:
        s.around = _around(img, s)
    _plan.extend(spots)
    _planned_at = time.monotonic()
    _missed.clear()
    return ToolResult(f"{note}鼠标已移到“{spots[0].target}”，标出位置的截图已发给用户。只移动了鼠标，还没有点击。{then}",
                      image_png=_mark(img, spots), confirm_next=confirm)


def _act(targets: list[str], do: Callable[[list[Spot]], None], done: str, again: str) -> ToolResult:
    with _lock:
        note = ""
        for _ in range(3):
            if _ready(*targets):
                before = shot()
                if not any(_changed(before, s) for s in _plan):
                    break
                note = "那个位置的画面变了，所以没有点击，已重新定位。"
            r = _aim(targets, again, note, confirm=True)
            if CONFIRM_MODE != "never" or not _plan:
                return r
        else:
            return ToolResult("没有点击：那个位置的画面一直在变。请等一下再试。")
        spots = list(_plan)
        _plan.clear()                     # 一次确认只点一次
        _unselect(spots[0])
        do(spots)
        after = verify.settled(before, shot)
        return ToolResult(f"{done}，操作后的截图已发给用户。{verify.effect(before, after, done)[1]}", image_png=_png(after))


def _same(item: str, read: str) -> bool:
    """念出来的菜单文字是不是这一项。“粘贴”和“粘贴并匹配样式”是两项；撤销、重做后面会带上刚才的操作，退出后面是应用名。"""
    a, b = (re.sub(r"[⌘⌥⇧⌃^].*|[\s.…·>›“”\"'’‘]", "", t) for t in (item, read))
    return a.lower() == b.lower() or a in ("撤销", "重做", "退出") and b.startswith(a)


APP_MENU = "应用菜单"             # 苹果图标右边、用应用名字命名的那个菜单


def _bar(img: Image.Image, name: str) -> tuple[float, float] | None:
    """菜单栏里的一个菜单。整屏和放大的菜单栏都可能偏到旁边一个（实测各错一部分），所以念出来对上了才算找到。"""
    if name == APP_MENU:                    # 总在这个位置，不用认名字（“Safari浏览器”多写一个空格就找不到）
        return .036, .013
    want, w, h = f"菜单栏的“{name}”菜单", int(img.width * .5), int(img.height * .1)
    for zoom in (False, True):
        p = locate(img.crop((0, 0, w, h)).resize((w * 2, h * 2), Image.LANCZOS) if zoom else img, want)
        if p and zoom:
            p = p[0] * .5, p[1] * .1
        if p and p[1] <= .05 and _same(name, verify.word(img, *p)):
            return p
    return None


def _item(img: Image.Image, up: str, item: str, left: int = 0, box: tuple[int, int, int, int] | None = None) -> tuple[tuple[float, float] | None, str]:
    """菜单里的一项（位置，念出来的文字）。看图常常偏一行，念出来不对就看看上下两行。box 是打开菜单后变化的范围。"""
    first = ""
    for zoom in ((True, False) if box else (False,)):       # 整屏里字太小，会漏看或认成别的：先只看菜单那一块，放大了找
        if zoom:
            l, t, r, b = box
            c = img.crop(box)
            if p := locate(c.resize((c.width * 2, c.height * 2), Image.LANCZOS), f"菜单里的“{item}”"):
                p = (l + p[0] * (r - l)) / img.width, (t + p[1] * (b - t)) / img.height
        else:
            p = locate(img, f"“{up}”菜单里的“{item}”")
        for dy in (0, -ROW, ROW) if p else ():
            read = verify.line(img, p[0], p[1] + dy, left)
            if _same(item, read):
                return (p[0], p[1] + dy), read
            first = first or read
    return None, first


def _menu(path: list[str], ready: Callable[[], None] = lambda: None) -> str:
    """依次点菜单栏里的各级菜单；ready 在点最后一项之前调用。返回失败的原因，成功是空的。"""
    before = shot()
    if not (bar := _bar(before, path[0])):
        return f"最前面的应用没有“{path[0]}”菜单。"
    backend.click(*bar, "left", 1)
    for up, item in zip(path, path[1:]):
        for wait in (.8, 1.5):              # 有的应用菜单出来得慢（Final Cut Pro），没找到就再看一次
            time.sleep(wait)
            img = shot()
            box = verify.diff(before, img)      # 和打开前不一样的地方就是菜单
            p, read = _item(img, up, item, box[0] if box and box[0] < bar[0] * img.width else 0, box)
            if p:
                break
        else:
            log.info("menu %s > %s: %s %s", up, item, p, read)
            backend.click(*bar, "left", 1)      # 关掉菜单
            return f"在“{up}”菜单里没有找到“{item}”，也可能是灰色的、现在不能用。"
        if item.startswith("撤销") and "导入" in read and "导入" not in item:
            backend.click(*bar, "left", 1)
            return f"现在能撤销的只有“{read}”，点了会删掉刚导入的整个项目，之后没有别的改动可以撤销。"
        if item == path[-1]:
            ready()
            backend.click(*p, "left", 1)
        else:
            backend.move(*p)                # 停在上面就会展开下一级；再点一下，有的应用（Final Cut Pro）反而会收起来
    return ""


def menu(path: list[str], done: str) -> ToolResult:
    with _lock:
        before = shot()
        if err := _menu(path):
            return ToolResult(f"没有点击：{err}可以用 screenshot(describe=true) 看看菜单里有什么。")
        after = verify.settled(before, shot)
        return ToolResult(f"{done}。{verify.effect(before, after, done)[1]}", image_png=_png(after))


def _middle(a, img: Image.Image) -> tuple[float, float]:
    """表格中间的位置（归一化），在这里滚轮。"""
    return (a[0].at + sum(a[1].bands[-1]) / 2) / 2 / img.width, sum(a[0].bands[len(a[0].bands) // 2]) / 2 / img.height


def _scroll_to(a, goal: list[int], want):
    """滚轮走大段，剩下几个像素拖滚动条；每一步都从画面上量，直到目标行、列正好贴着表头。want：（行，列）要不要动。
    返回（最后的截图，行，列，各方向到位了没有）。"""
    known: list[dict[int, int]] = [{}, {}]               # 各行的高度、各列的宽度
    last, backed = None, {}                            # backed：上次退回之后，目标格子的末端在哪里
    for _ in range(12):
        img = shot()
        a = cells.axes(img) or a
        for x, k in zip(a, known):
            k.update(x.sizes())
        gaps = [x.gap(n, k) if m else 0. for x, n, m, k in zip(a, goal, want, known)]
        # 目标格子紧挨着表头、又没见过它完整的样子：可能被盖住了一部分。往回退，直到露出它前面的格子，或者退不动
        unsure = [bool(m) and x.top == n and n not in k for x, n, m, k in zip(a, goal, want, known)]
        if any(unsure):
            for i, (x, n, k) in enumerate(zip(a, goal, known)):
                if unsure[i]:
                    end = x.band(n)[1] if x.band(n) else x.edge
                    if backed.get(i) == end:
                        k[n] = end - x.edge                  # 退不动：已经在最前面，看到的就是完整的
                        unsure[i] = False
                    backed[i] = end
            if any(unsure):
                for dx, dy in ((0, 4 * unsure[0]), (-4 * unsure[1], 0)):
                    if dx or dy:
                        backend.scroll(*_middle(a, img), dx, dy)
                        time.sleep(.25)
                time.sleep(.7)
            last = None
            continue
        if max(map(abs, gaps)) <= 2 or last and max(abs(p - q) for p, q in zip(gaps, last)) < 1:
            break                                        # 到位了，或者滚不动了（到头）
        last = gaps
        notch = [max(-30, min(30, round(g / (img.width / 64)))) for g in gaps]      # Numbers 里滚轮一格是屏幕宽度的 1/64（实测）
        for dx, dy in ((0, -notch[0]), (notch[1], 0)):               # 分开滚：一起滚时系统只认一个方向
            if dx or dy:
                backend.scroll(*_middle(a, img), dx, dy)
                time.sleep(.25)
        for i, gap in enumerate(gaps):
            if not notch[i] and abs(gap) > 2 and (t := cells.thumb(img, a, not i)):
                x, y, size = t
                view = a[i].bands[-1][1] - a[1 - i].at               # 内容走的距离 ÷ 滑块走的距离 ≈ 可见部分 ÷ 滑块长度
                d = gap * size / view
                dx, dy = (d, 0) if i else (0, d)
                backend.drag(x / img.width, y / img.height, (x + dx) / img.width, (y + dy) / img.height)
        time.sleep(.7)
    return img, *a, [not m or abs(x.gap(n, k)) <= 3 for x, n, m, k in zip(a, goal, want, known)]


def scroll_table(rows: int, cols: int) -> ToolResult:
    """表格精确滚动几行、几列。"""
    with _lock:
        if not (t := _table()):
            return ToolResult(f"没有滚动：{NO_TABLE}")
        a = t[1:]
        start = [x.top for x in a]
        goal = [max(t + n, 2) for t, n in zip(start, (rows, cols))]
        img, *a, ok = _scroll_to(a, goal, (rows, cols))
        now = f"现在表头下面第一行是第 {a[0].top} 行，左边第一列是 {cells.letters(a[1].top)} 列"
        was = f"（原来是第 {start[0]} 行、{cells.letters(start[1])} 列）"
        return ToolResult(f"已精确滚动到位。看画面确认：{now}{was}。" if all(ok) else
                          f"滚动了，但没有正好到位，可能已经到头。看画面确认：{now}{was}，目标是第 {goal[0]} 行、{cells.letters(goal[1])} 列。", image_png=_png(img))


def last_resized(new: list[tuple[str, str]]) -> None:
    """记住刚调整过的格子：接着说“再宽一点”时用。"""
    _resizing[:] = new


def _table(img: Image.Image | None = None):
    """（截图，行，列）；表格没选中时先点左上角。看不到表格返回 None。"""
    img = img or shot()
    a = cells.axes(img)
    if not a and CONFIRM_MODE == "never" and not cells.labeled(img) and (p := locate(cells.window(img), CORNER)):
        backend.click(*p, "left", 1)
        time.sleep(.8)
        img = shot()
        a = cells.axes(img)
    return (img, *a) if a else None


def _rows(start: str, end: str) -> tuple[int, int] | None:
    """从格子拖到格子、从行号拖到行号：要选中的是哪几行。"""
    out = []
    for t in (start, end):
        m = cell(t) or (re.search(r"行号\D{0,3}(\d+)", t) or re.search(r"第\s*(\d+)\s*行", t) or [None, None])
        out.append(int(m[1]) if m[1] else 0)
    return (min(out), max(out)) if all(out) else None


def select_rows(top: int, bottom: int) -> ToolResult:
    """选中几整行：拖行号。Numbers 里从格子拖到格子选不中一片。"""
    with _lock:
        if not (t := _table()):
            return ToolResult(f"没有选中：{NO_TABLE}")
        img, r, c = t
        if not (a := r.band(top)) or not (b := r.band(bottom)):
            return ToolResult("没有选中：画面上看不全这几行，请先用 scroll_table 滚动过去。")
        at = lambda x, y: (x / img.width, y / img.height)
        backend.click(*at(sum(c.band(c.top)) / 2, sum(a) / 2), "left", 1)      # 行已经选中时，拖行号会变成移动整行：先点一个格子
        time.sleep(.6)
        p, q = at(r.at, sum(a) / 2), at(r.at, sum(b) / 2)
        backend.click(*p, "left", 1) if top == bottom else backend.drag(*p, *q)
        time.sleep(.6)
        after = shot()
        now = cells.axes(after)
        got = cells.picked(after, now[0]) if now else []
        ok = got == list(range(top, bottom + 1))
        return ToolResult(f"看画面确认：{f'已选中第 {top}–{bottom} 行（整行）' if ok else f'没有选对，现在选中的行是 {got}'}。", image_png=_png(after))


def resize_cells(names: str, right: float, down: float) -> ToolResult:
    """拖列标右边、行号下边的分隔线，调整格子所在的列宽和行高。"""
    with _lock:
        if new := cells_in(names):
            _resizing[:] = new
        if not _resizing:
            return ToolResult("没有调整：不知道是哪个格子，请写上，例如 A11")
        if not (t := _table()):
            return ToolResult(f"没有调整：{NO_TABLE}")
        img, r, c = t
        want = [(r, sorted({int(n) for _, n in _resizing}, reverse=True), down), (c, sorted({cells.number(l) for l, _ in _resizing}, reverse=True), right)]
        for ax, ns, by in want:
            if by and (gone := [n for n in ns if not ax.band(n)]):
                return ToolResult(f"没有调整：画面上看不到{_label(ax is c, gone[0])}，请先用 scroll_table 滚动过去。")
        for ax, ns, by in want:
            for n in ns if by else ():                    # 从后往前拖，前面的位置不会变
                edge = ax.band(n)[1]
                d = max(by, 14 - (edge - ax.band(n)[0]))  # 不要拖没了
                p = [(edge, ax.at), (edge + d, ax.at)] if ax is c else [(ax.at, edge), (ax.at, edge + d)]
                backend.drag(*(v / m for q in p for v, m in zip(q, img.size)))
                time.sleep(.5)
        time.sleep(.5)
        after = shot()
        a = cells.axes(after)
        if not a:
            return ToolResult("拖了分隔线，但现在看不清行号和列标，没能确认结果。请用 screenshot(describe=true) 看看。", image_png=_png(after))
        out, ok = [], True
        for (ax, ns, by), now in zip(want, a):
            for n in reversed(ns) if by else ():
                x, y = ax.band(n), now.band(n)
                x, y = x[1] - x[0], y[1] - y[0] if y else 0
                ok &= abs(y - x - by) <= max(4, abs(by) * .3) or y <= 16
                out.append(f"{_label(ax is t[2], n)}{'宽' if ax is t[2] else '高'} {x} → {y}")
        return ToolResult(f"看画面确认：{'已调整' if ok else '变化和要求的不一样'}，{'，'.join(out)}（像素）。", image_png=_png(after))


def _label(is_col: bool, n: int) -> str:
    return f"{cells.letters(n)} 列" if is_col else f"第 {n} 行"


def paste(target: str, put: Callable[[], None], done: str, item: str = "粘贴") -> ToolResult:
    """用鼠标点“编辑 → 粘贴”来输入文字：Synneu Mouse 只有鼠标功能，没有键盘。put 把内容放进剪贴板。"""
    with _lock:
        if target:                        # 只在不用确认时替用户点；这里不判断点击是否生效，因为它可能本来就选中了
            if CONFIRM_MODE == "never":
                r = _aim([target], "")
                if not _plan:
                    return r
                s = _plan[0]
                _plan.clear()
                _unselect(s)
                backend.click(s.x, s.y, "left", 1)
                time.sleep(.6)
            elif not tried(target):
                return ToolResult(f"没有输入：请先用 mouse_click 点“{_name(target)}”，再调用一次。")
        before = shot()
        if err := _menu(["编辑", item], put):
            return ToolResult(f"没有输入：{err}")
        after = verify.settled(before, shot)
        return ToolResult(f"{done}。{verify.effect(before, after, done + "（文字很长时上面只写了开头；公式显示成计算结果、文字自动换行、有些格子在画面外，都算成功）")[1]}", image_png=_png(after))


TARGET = {"type": "string", "description": "屏幕上要点的东西，照用户的原话写，例如“保存按钮”。不要自己加上颜色、位置（容易写错而找不到），不要写坐标"}


def _risk(*names: str):
    # 还没有定位好的不会点击，只移动鼠标，不必让用户确认
    return lambda a: CONFIRM if _ready(*(a.get(n) for n in names)) else SAFE


def _click_name(a: dict) -> str:
    return "双击" if a.get("double") else BUTTONS.get(a.get("button") or "left", "单击")


@tool("把鼠标移到屏幕上的某个东西上（不点击），并把标出位置的截图发给用户。", show=lambda a: f"把鼠标移到“{a.get('target', '')}”", target=TARGET)
def mouse_move(target: str) -> ToolResult:
    with _lock:
        return _aim([target], "用户要求点击的话，现在调用 mouse_click，target 照抄同样的文字。")


@tool("用鼠标点击屏幕上的某个东西。直接调用，不用先截图：程序会自己找到位置、截图给用户看并请用户确认，确认后才点击。",
      risk=_risk("target"), optional=("button", "double"),
      show=lambda a: f"用鼠标{_click_name(a)}“{a.get('target', '')}”" + ("（位置见上面截图里的红圈）" if _ready(a.get("target")) else "：先定位"),
      target=TARGET, button={"type": "string", "enum": list(BUTTONS), "description": "默认 left"},
      double={"type": "boolean", "description": "是否双击"})
def mouse_click(target: str, button: str = "left", double: bool = False) -> ToolResult:
    button = button or "left"
    if button not in BUTTONS:
        return ToolResult("没有点击：button 只能是 left、right、middle")
    return _act([target], lambda s: backend.click(s[0].x, s[0].y, button, 2 if double else 1),
                f"已{_click_name({'button': button, 'double': double})}“{_name(target)}”",
                "现在用同样的 target 再调用一次 mouse_click，系统会请用户确认。")


@tool("用鼠标把一个东西拖到另一个位置。直接调用，不用先截图：程序会自己找到位置、截图给用户看并请用户确认，确认后才拖动。",
      risk=_risk("start", "end"),
      show=lambda a: f"用鼠标把“{a.get('start', '')}”拖到“{a.get('end', '')}”" +
      ("（起点和终点见上面的截图）" if _ready(a.get("start"), a.get("end")) else "：先定位"),
      start={**TARGET, "description": "要拖动的东西"}, end={**TARGET, "description": "拖到哪里"})
def mouse_drag(start: str, end: str) -> ToolResult:
    if CONFIRM_MODE == "never" and (r := _rows(_name(start), _name(end))):
        a, b = cell(_name(start)), cell(_name(end))
        return a and b and direct_select and direct_select(a, b) or select_rows(*r)
    return _act([start, end], lambda s: backend.drag(s[0].x, s[0].y, s[1].x, s[1].y), f"已把“{_name(start)}”拖到“{_name(end)}”",
                "现在用同样的参数再调用一次 mouse_drag，系统会请用户确认。")


@tool("在鼠标所在的位置滚动屏幕（没有移动过鼠标就在屏幕中间）。要滚动某个窗口里的内容，先用 mouse_move 移过去。", optional=("amount",),
      show=lambda a: f"滚动屏幕：{ {'up': '向上', 'down': '向下', 'left': '向左', 'right': '向右'}.get(a.get('direction'), '')}",
      direction={"type": "string", "enum": list(DIRECTIONS)}, amount={"type": "integer", "description": "滚动几格，1–30，默认 5"})
def mouse_scroll(direction: str, amount: int = 5) -> ToolResult:
    if direction not in DIRECTIONS:
        return ToolResult("没有滚动：direction 只能是 up、down、left、right")
    n = max(1, min(int(amount or 5), 30))
    with _lock:
        x, y = (_plan[0].x, _plan[0].y) if _plan else (.5, .5)
        _plan.clear()
        dx, dy = DIRECTIONS[direction]
        before = shot()
        backend.scroll(x, y, dx * n, dy * n)
        after = verify.settled(before, shot, tries=3)
        seen = "画面已滚动。" if verify.diff(before, after) else "画面没有变化，可能已经到头，或鼠标不在能滚动的地方。"
        return ToolResult(f"滚动完成，截图已发给用户。看画面确认：{seen}", image_png=_png(after))
