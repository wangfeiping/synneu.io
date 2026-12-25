"""表格（Numbers）：在截图里准确找到某个单元格，例如 B12；把一片内容换成能正确粘贴的格式（paste_html）。

让视觉模型直接找会数错行，小小的行号也常常找错。所以按像素找到行号栏、列标栏和分隔线，再把其中两格放大念出来，确定是第几行第几列。
表格要选中了才显示列标和行号（Numbers）；看不到时返回 None。
"""
from __future__ import annotations

import html
import io
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np
from PIL import Image

from core import gateway


def _read(img: Image.Image, x: float, y: float, w: int, h: int) -> str:
    """把一小块放大，念出上面的字母或数字。"""
    box = (int(max(x - w, 0)), int(max(y - h, 0)), int(min(x + w, img.width)), int(min(y + h, img.height)))
    out = io.BytesIO()
    c = img.crop(box)
    c.resize((c.width * 8, c.height * 8), Image.LANCZOS).save(out, "PNG")
    a = gateway.ask_image_sync(out.getvalue(), "图里写着什么字母或数字？只输出它本身；没有就输出“无”。", temperature=0)
    return a.strip(" \n。.`“”\"").upper()


def _gray(img: Image.Image) -> np.ndarray:
    return np.asarray(img.convert("L"), dtype=np.int16)


def _labels(img: Image.Image, axis: int) -> np.ndarray:
    """灰度图。选中整行、整列时标号是深绿底白字，两边没有灰线：当作白底，把绿色的边当作分隔线。"""
    rgb = np.asarray(img.convert("RGB"), dtype=np.int16)
    g = _gray(img).copy()
    on = (rgb[..., 1] - np.maximum(rgb[..., 0], rgb[..., 2]) > 90)
    g[on] = np.where(rgb[..., 1][on] < 200, 120, 255)            # 相邻几个都选中时，中间是颜色深一点的绿线
    edge = np.zeros_like(on)
    if axis:
        edge[:, 1:] = on[:, 1:] != on[:, :-1]
    else:
        edge[1:] = on[1:] != on[:-1]
    g[edge] = 120
    return g


def _bands(strip: np.ndarray) -> list[tuple[int, int]]:
    """strip 是一条窄带（长 × 宽）。横贯整个宽度、比前后都暗的线是分隔线；返回相邻两条线之间的明亮的格子。"""
    mid = strip[3:-3]
    dark = np.flatnonzero((np.minimum(strip[:-6], strip[6:]) - mid >= 8).all(axis=1)) + 3
    lines: list[int] = []
    for y in dark.tolist():
        if lines and y - lines[-1] <= 2:
            lines[-1] = y
        else:
            lines.append(y)
    return [(a, b) for a, b in zip(lines, lines[1:]) if 3 <= b - a <= 1000 and np.median(strip[a + 1:b]) > 185]


def _strip(g: np.ndarray, need: int, start: int = 0) -> tuple[int, list[tuple[int, int]]] | None:
    """从左往右找第一条有 need 个以上连续格子的窄带：行号栏。返回（中间的 x，各格的范围）。"""
    for x in range(max(start, 6), g.shape[1] - 6, 2):
        b = _bands(g[:, x - 5:x + 5])
        run = max((len(r) for r in _runs(b)), default=0)
        if run >= need:
            more = [(x + d, _bands(g[:, x + d - 5:x + d + 5])) for d in (2, 4)]      # 往里一点，念数字时更居中
            return max([(x, b), *more], key=lambda t: len(t[1]))
    return None


def _mend(bands: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """数字的一横偶尔像分隔线，把一格切成了两半：合起来正好是平常的大小，就接回去。"""
    usual = np.median([b - a for a, b in bands])
    out: list[tuple[int, int]] = []
    for a, b in bands:
        if out and out[-1][1] == a and min(b - a, a - out[-1][0]) < usual * .7 and abs(b - out[-1][0] - usual) <= 2:
            out[-1] = (out[-1][0], b)
        else:
            out.append((a, b))
    return out


def _runs(bands: list[tuple[int, int]]) -> list[list[tuple[int, int]]]:
    out: list[list[tuple[int, int]]] = []
    for b in bands:
        if out and b[0] == out[-1][-1][1]:
            out[-1].append(b)
        else:
            out.append([b])
    return out


@dataclass
class Axis:
    """行号栏或列标栏。at：栏的中线；bands：各格的范围（像素）；first：bands[i] 的序号减去 i；edge：固定表头的末端。"""
    at: int
    bands: list[tuple[int, int]]
    first: int
    edge: int
    low: int = 0      # 列标：A 列从哪里开始（圆角，量不到分隔线）

    def band(self, n: int) -> tuple[int, int] | None:
        """第 n 格的范围；滚到表头下面、看不到的是 None。"""
        i = n - self.first
        b = self.bands[i] if 0 <= i < len(self.bands) else None
        if n == 1:                         # 第 1 行、A 列是固定的表头，滚动后也一直在
            if self.low:
                return (self.low, self.edge)
            return b if b and abs(b[1] - self.edge) <= 4 else (self.edge - 16, self.edge)
        return (max(b[0], self.edge), b[1]) if b and b[1] - self.edge > 7 else None

    def sizes(self) -> dict[int, int]:
        """完整露出的各格的大小。表头后面第一格可能被盖住一部分，不算。"""
        lo = self.top - self.first
        return {self.first + i: b - a for i, (a, b) in enumerate(self.bands) if i > lo}

    def gap(self, n: int, known: dict[int, int]) -> float:
        """第 n 格的开头离表头末端多少像素：正数表示还要往后滚。known 是已经量到的各格大小，没量到的按中间值估计。"""
        usual = float(np.median(list((known | self.sizes()).values()) or [20]))
        lo, hi = self.top - self.first, len(self.bands) - 1
        k = min(max(n - self.first, lo), hi)
        end = self.bands[k][1] - self.edge                     # 从格子的末端往回算：开头可能被表头盖住
        at = self.first + k
        size = lambda m: known.get(m, usual if m != at else self.bands[k][1] - self.bands[k][0] if k > lo else max(usual, end))      # 贴着表头的至少有露出来的那么大
        if n >= at:
            return end - size(at) + sum(size(m) for m in range(at, n))
        return end - size(at) - sum(size(m) for m in range(n, at))

    @property
    def top(self) -> int:
        """表头后面第一个格子的序号（可能只露出一部分）。"""
        return self.first + next(i for i, b in enumerate(self.bands) if b[1] > self.edge + 3)


def window(img: Image.Image) -> Image.Image:
    """只留下表格所在的窗口，其余涂黑（macos.py 会换成真正的实现）：窗口重叠时，不要读到后面那个窗口的行号。"""
    return img


def axes(img: Image.Image) -> tuple[Axis, Axis] | None:
    """（行，列）。行号和列标的位置由像素找，念出中间一格的数字、字母来确定序号。表格没选中时返回 None。"""
    img = window(img)
    g = _gray(img)
    r = _strip(_labels(img, 0), 6)
    if not r:
        return None
    x, rb = r
    rb = _mend(max(_runs(rb), key=len))
    # 列标栏在第一格的上方，紧挨着行号栏的右边
    side = _labels(img, 1)
    lines = [(y, max(_runs(b), key=len)) for y in range(rb[0][0] + 20, 60, -1) if (b := [v for v in _bands(side[y - 5:y + 5].T) if v[1] > x])]
    lines.sort(key=lambda t: (-len(t[1]), t[0]))              # 格子最多、最靠上的那条最可能是列标栏

    def nums(at: int, bands: list[tuple[int, int]], vertical: bool, picks: list[int]) -> list[int]:
        """念出几格的标号，换算成第一格的序号。"""
        def one(i: int) -> int | None:
            m = sum(bands[i]) / 2
            if vertical:
                t = _read(img, at, m, 14, min((bands[i][1] - bands[i][0]) // 2, 14))
                return int(t) - i if t.isdigit() else None
            t = _read(img, m, at, 14, 8)
            return number(t) - i if re.fullmatch("[A-Z]{1,2}", t) else None
        with ThreadPoolExecutor(2) as pool:
            return [n for n in pool.map(one, picks) if n is not None]

    def first(at: int, bands: list[tuple[int, int]], vertical: bool) -> int | None:
        """念两处，对得上就行；对不上再念两处，看哪个多。"""
        n = len(bands)
        picks = [n // 2, min(n // 2 + 1, n - 1)] if not vertical else [n // 2, n * 2 // 3]
        got = nums(at, bands, vertical, picks)
        if len(got) == 2 and got[0] == got[1] and picks[0] != picks[1]:
            return got[0]
        if not got:
            return None
        got += nums(at, bands, vertical, sorted({n // 3, n * 5 // 6} - set(picks)))
        best = max(got, key=got.count)
        return best if got.count(best) >= 2 else None

    def columns() -> tuple[int, list[tuple[int, int]], int] | None:
        return next(((y, b, n) for y, b in lines[:8] if len(b) >= 2 and (n := first(y, b, False)) is not None), None)

    with ThreadPoolExecutor(2) as pool:
        col, row = pool.submit(columns), pool.submit(first, x, rb, True)
        c, rn = col.result(), row.result()
    if not c or rn is None:
        return None
    y, cb, cn = c

    def edge(bands: list[tuple[int, int]], other: list[tuple[int, int]], vertical: bool) -> int:
        """固定的表头有底色：在靠近分隔线、没有字的几个地方，找它变回白色的位置。个别位置可能碰到文字，取中间值。"""
        ends = sorted(e for p, _ in other[1:] if (e := _edge(g[:, p + 3] if vertical else g[p + 3, :], (y if vertical else x) + 9)))
        return ends[len(ends) // 2] if ends else bands[0][0]
    return Axis(x, rb, rn, edge(rb, cb, True)), Axis(y, cb, cn, edge(cb, rb, False), x + 16)


def _edge(line: np.ndarray, start: int) -> int | None:
    """第一段有底色的部分（至少 10 像素）在哪里结束。"""
    i = start
    while i < len(line) - 12:
        if line[i] > 235 or line[i + 4] > 235:
            i += 1
            continue
        j = i + 4
        while j < len(line) and abs(line[j] - line[i + 4]) <= 10:
            j += 1
        if j - i >= 10:
            return j
        i = j
    return None


def labeled(img: Image.Image) -> bool:
    """画面上有没有行号栏（表格选中了才有）：念得出连续的数字才算，表格自己的 A 列不算。"""
    img = window(img)
    if not (r := _strip(_labels(img, 0), 6)):
        return False
    x, rb = r
    rb = _mend(max(_runs(rb), key=len))
    i, j = len(rb) // 2, len(rb) - 2
    m, n = (_read(img, x, sum(rb[k]) / 2, 14, min((rb[k][1] - rb[k][0]) // 2, 14)) for k in (i, j))
    return m.isdigit() and n.isdigit() and int(n) - int(m) == j - i


def find(img: Image.Image, col: str, row: str) -> tuple[float, float] | None:
    """单元格的中心（归一化）。看不到就返回 None。"""
    if not (a := axes(img)):
        return None
    r, c = (ax.band(n) for ax, n in zip(a, (int(row), number(col))))
    return ((c[0] + c[1]) / 2 / img.width, (r[0] + r[1]) / 2 / img.height) if r and c else None


def picked(img: Image.Image, r: Axis) -> list[int]:
    """整行选中的行：行号是深绿色的。"""
    return [n for n in range(r.first, r.first + len(r.bands)) if (b := r.band(n)) and
            (lambda c: c[1] - max(c[0], c[2]) > 90)(img.convert("RGB").getpixel((r.at - 4, b[0] + 4)))]


def thumb(img: Image.Image, a: tuple[Axis, Axis], vertical: bool) -> tuple[float, float, float] | None:
    """滚动条的滑块：中心 (x, y)（像素）和长度。它是半透明的灰色长条。"""
    g = _gray(img)
    r, c = a
    g = g[c.at:, r.at:] if vertical else g[c.at:, r.at:].T
    best = (0, 0, 0)
    for i in range(g.shape[1] // 3, g.shape[1]):             # 滑块在右边、下边
        on = np.flatnonzero((g[:, i] >= 98) & (g[:, i] <= 136))
        if len(on) < 40:
            continue
        for run in np.split(on, np.flatnonzero(np.diff(on) > 4) + 1):
            if len(run) > best[0]:
                best = (len(run), i, int(run[0] + run[-1]) // 2)
    n, i, m = best
    if n < 40:
        return None
    return (r.at + i + 3, c.at + m, n) if vertical else (r.at + m, c.at + i + 3, n)


_REF = re.compile(r"(?<![A-Za-z0-9$_.])([A-Za-z]{1,2})(\d{1,5})(?![\w(])")


def number(col: str) -> int:
    n = 0
    for ch in col.upper():
        n = n * 26 + ord(ch) - 64
    return n


def letters(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def paste_html(text: str, col: str, row: str) -> str:
    """制表符和换行分隔的内容 → HTML 表格，用来从 col+row 这一格开始粘贴。

    普通文本只有一行时，Numbers 会把它全放进一格。粘贴的公式，Numbers 按“这片内容从 A1 开始”理解引用，贴到别处会跟着偏移：
    所以先减去偏移；减不了的（引用这片左边或上面的格子）写成 $D$2 这样的绝对引用，它不会偏移。
    """
    dc, dr = number(col) - 1, int(row) - 1

    def ref(m: re.Match) -> str:
        c, r = number(m[1]) - dc, int(m[2]) - dr
        return f"{letters(c)}{r}" if c > 0 and r > 0 else f"${m[1].upper()}${m[2]}"

    def one(v: str) -> str:
        if v.startswith("="):                                # 引号里的是文字，不改
            v = "".join(p if i % 2 else _REF.sub(ref, p) for i, p in enumerate(re.split(r'("[^"]*")', v)))
        return f"<td>{html.escape(v)}</td>"
    return ('<meta charset="utf-8"><table>' +
            "".join("<tr>" + "".join(map(one, line.split("\t"))) + "</tr>" for line in text.rstrip("\n").split("\n")) + "</table>")
