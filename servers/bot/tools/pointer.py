"""用鼠标操作屏幕（@mac 和 @ubuntu 共用）：模型说出要点的东西，程序看截图找到位置。

分两步，因为模型可能找错位置：
  1. 先把鼠标移过去，把标出位置的截图发给用户（不用确认）；
  2. 用户确认后才点击或拖动。点击前核对那个位置的画面没有变，变了就不点，重新找。
没有先定位就要求点击时只做第 1 步，然后由程序请用户确认（ToolResult.confirm_next）。移动和滚动不需要确认。
macos.py / desktop.py 用 use() 提供截图和鼠标操作。
"""
from __future__ import annotations

import io
import threading
import time
from dataclasses import dataclass
from typing import Callable

from PIL import Image, ImageChops, ImageDraw, ImageStat

from tools.common import CONFIRM, SAFE, ToolResult, tool
from tools.locate import locate

PLAN_TTL = 300        # 定位结果的有效时间（和等待确认的时间一致）
CHANGED = 12          # 点击位置附近的平均亮度差超过它就算画面变了
BUTTONS = {"left": "单击", "right": "右键单击", "middle": "中键单击"}
DIRECTIONS = {"up": (0, 1), "down": (0, -1), "left": (-1, 0), "right": (1, 0)}


@dataclass
class Backend:
    capture: Callable[[], bytes]     # 当前屏幕的 PNG，不带鼠标指针；失败时抛异常
    move: Callable[[float, float], None]                              # 坐标都按 0–1 归一化
    click: Callable[[float, float, str, int], None]                   # x, y, left/right/middle, 次数
    drag: Callable[[float, float, float, float], None]
    scroll: Callable[[float, float, int, int], None]                  # x, y, 横向格数（右为正）, 纵向格数（上为正）


@dataclass
class Spot:
    target: str
    x: float
    y: float
    around: Image.Image | None = None    # 定位时这个位置附近的画面


backend: Backend | None = None
_plan: list[Spot] = []                   # 最近一次定位的结果：点击是一个位置，拖动是起点和终点
_planned_at = 0.0
_lock = threading.Lock()                 # 文字和通话可能同时来：一次做一件事


def use(b: Backend) -> None:
    global backend
    backend = b


def _shot() -> Image.Image:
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


def _aim(targets: list[str], then: str, note: str = "", confirm: bool = False) -> ToolResult:
    """找到各个位置，把鼠标移到第一个上，返回标出位置的截图。"""
    global _planned_at
    _plan.clear()
    img = _shot()
    spots = []
    for t in map(_name, targets):
        if not t or not (p := locate(img, t)):
            return ToolResult(f"{note}没有点击。屏幕上没有找到“{t}”。请换个说法描述它（上面的文字、颜色、在哪个窗口的什么位置），"
                              "或者用 screenshot(describe=true) 看看屏幕上有什么。")
        spots.append(Spot(t, *p))
    backend.move(spots[0].x, spots[0].y)
    time.sleep(0.6)                       # 等鼠标悬停的高亮显示出来，作为之后比较的基准
    img = _shot()
    for s in spots:
        s.around = _around(img, s)
    _plan.extend(spots)
    _planned_at = time.monotonic()
    return ToolResult(f"{note}鼠标已移到“{spots[0].target}”，标出位置的截图已发给用户。只移动了鼠标，还没有点击。{then}",
                      image_png=_mark(img, spots), confirm_next=confirm)


def _act(targets: list[str], do: Callable[[list[Spot]], None], done: str, again: str) -> ToolResult:
    with _lock:
        if not _ready(*targets):
            return _aim(targets, again, confirm=True)
        img = _shot()
        if any(_changed(img, s) for s in _plan):
            return _aim(targets, again, "那个位置的画面变了，所以没有点击，已重新定位。", confirm=True)
        spots = list(_plan)
        _plan.clear()                     # 一次确认只点一次
        do(spots)
        time.sleep(0.9)
        return ToolResult(f"{done}，操作后的截图已发给用户。要知道结果，用 screenshot(describe=true) 看屏幕，不要猜。", image_png=_png(_shot()))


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
        backend.scroll(x, y, dx * n, dy * n)
        time.sleep(0.6)
        return ToolResult("已滚动，截图已发给用户。", image_png=_png(_shot()))
