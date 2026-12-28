"""显示器选择：优先物理显示器，没有时用虚拟显示器。

- list_displays()：在线的显示器及其分类（物理 / 虚拟）
- target_display()：bot 操作的目标显示器（物理优先，其次本程序创建的虚拟显示器）
- 作为 launchd 服务运行（python -m tools.display）时：每隔几秒检查一次，
  物理显示器消失（拔线、关电源、切换输入）6 秒后创建虚拟显示器；物理显示器接回后释放虚拟显示器；并保证目标显示器是“主显示器”，
  这样新打开的应用窗口、菜单栏和截图（screencapture -m）都在它上面。

虚拟显示器用 CoreGraphics 的 CGVirtualDisplay（DeskPad、BetterDisplay 等同款机制，进程退出即消失）。
可以用“屏幕共享”远程查看虚拟显示器上的内容。

配置（.env）：
  VIRTUAL_DISPLAY=auto | off        没有物理显示器时是否创建虚拟显示器（默认 auto）
  VIRTUAL_DISPLAY_SIZE=1920x1080    虚拟显示器分辨率
"""
from __future__ import annotations

import json
import logging
import os
import signal
import sys
import time
from pathlib import Path

from core.settings import ROOT, STATE_DIR

log = logging.getLogger("bot.display")

STATE_FILE = STATE_DIR / "display.json"
VD_VENDOR = 0x5359  # "SY"：本程序创建的虚拟显示器
VD_PRODUCT = 0x0001
VD_NAME = "synneu virtual display"
# 没接显示器时 macOS 自己生成的虚拟屏幕（"unkn" / "virt"）：厂商号非 0，也报告尺寸，只能按编号认
SYSTEM_VIRTUAL = (0x756E6B6E, 0x76697274)
MODE = os.environ.get("VIRTUAL_DISPLAY", "auto").strip().lower()
try:
    VD_W, VD_H = (int(x) for x in os.environ.get("VIRTUAL_DISPLAY_SIZE", "1920x1080").lower().split("x"))
except ValueError:
    VD_W, VD_H = 1920, 1080
POLL_SECONDS = 2
MISSING_GRACE = 6  # 物理显示器消失多少秒后改用虚拟显示器

try:
    import Quartz  # pyobjc-framework-Quartz（仅 macOS）
except ImportError:  # 非 macOS 或未安装
    Quartz = None


def pump(seconds: float) -> None:
    """运行 CFRunLoop 一段时间。CoreGraphics 只在 run loop 里处理显示器变更通知，
    长期运行的进程如果只 sleep，显示器列表会停留在旧状态（拔掉显示器也看不到）。"""
    if Quartz is None:
        time.sleep(seconds)
        return
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        Quartz.CFRunLoopRunInMode(Quartz.kCFRunLoopDefaultMode, min(left, 1.0), False)


def list_displays() -> list[dict]:
    if Quartz is None:
        return []
    err, ids, n = Quartz.CGGetOnlineDisplayList(32, None, None)
    if err:
        return []
    out = []
    for d in ids[:n]:
        if Quartz.CGDisplayMirrorsDisplay(d):  # 镜像的从属显示器不算独立屏幕
            continue
        b = Quartz.CGDisplayBounds(d)
        vendor = int(Quartz.CGDisplayVendorNumber(d))
        model = int(Quartz.CGDisplayModelNumber(d))
        w_mm, h_mm = Quartz.CGDisplayScreenSize(d)
        ours = (vendor, model) == (VD_VENDOR, VD_PRODUCT)
        known_virtual = ours or (vendor, model) == SYSTEM_VIRTUAL
        # 物理显示器有 EDID（厂商号非 0）并报告实际尺寸；虚拟显示器（本程序、屏幕共享、DeskPad 等）尺寸为 0
        physical = bool(Quartz.CGDisplayIsBuiltin(d)) or (
            not known_virtual and vendor != 0 and w_mm > 0 and h_mm > 0)
        out.append({
            "id": int(d),
            "kind": "physical" if physical else "virtual",
            "ours": ours,
            "builtin": bool(Quartz.CGDisplayIsBuiltin(d)),
            "main": bool(Quartz.CGDisplayIsMain(d)),
            "asleep": bool(Quartz.CGDisplayIsAsleep(d)),
            "vendor": f"0x{vendor:x}",
            "model": f"0x{model:x}",
            "bounds": [b.origin.x, b.origin.y, b.size.width, b.size.height],
            "size_mm": [round(w_mm), round(h_mm)],
        })
    return out


def target_display(displays: list[dict] | None = None) -> dict | None:
    """物理显示器优先（已是主显示器的优先，其次外接优先于内建），否则本程序的虚拟显示器，否则任意一个。"""
    ds = list_displays() if displays is None else displays
    phys = [d for d in ds if d["kind"] == "physical"]
    if phys:
        return sorted(phys, key=lambda d: (not d["main"], d["builtin"]))[0]
    ours = [d for d in ds if d["ours"]]
    if ours:
        return ours[0]
    return ds[0] if ds else None


def current() -> tuple[list[dict], dict | None]:
    """其他常驻进程（文字 / 语音）用：优先读 display 服务写的状态文件（30 秒内有效），
    因为长期运行的进程直接查询 CoreGraphics 可能拿到旧的显示器列表；否则直接查询。"""
    try:
        st = json.loads(STATE_FILE.read_text())
        if time.time() - st.get("updated", 0) < 30:
            return st["displays"], st["target"]
    except (OSError, ValueError, KeyError):
        pass
    ds = list_displays()
    return ds, target_display(ds)


def describe() -> str:
    """给 system_status 用的一行说明。"""
    ds, t = current()
    if not ds:
        return "显示器：无（或无法读取）"
    parts = []
    for d in ds:
        w, h = int(d["bounds"][2]), int(d["bounds"][3])
        tag = "物理" if d["kind"] == "physical" else ("虚拟·bot" if d["ours"] else "虚拟")
        mark = "（目标" + ("·主显示器" if d["main"] else "") + "）" if t and d["id"] == t["id"] else ""
        parts.append(f"{tag} {w}x{h}{mark}" + ("，休眠中（操作屏幕时自动唤醒）" if d.get("asleep") else ""))
    return "显示器：" + "；".join(parts)


def _make_main(target: dict, displays: list[dict]) -> bool:
    """把 target 移到坐标原点，使它成为主显示器（菜单栏和新窗口所在的屏幕）。"""
    tx, ty = target["bounds"][0], target["bounds"][1]
    err, cfg = Quartz.CGBeginDisplayConfiguration(None)
    if err:
        return False
    for d in displays:
        Quartz.CGConfigureDisplayOrigin(cfg, d["id"], int(d["bounds"][0] - tx), int(d["bounds"][1] - ty))
    # 只对本次登录生效：拔掉 / 接回显示器后由本服务重新决定
    return Quartz.CGCompleteDisplayConfiguration(cfg, Quartz.kCGConfigureForSession) == 0


def make_main_subprocess(display_id: int) -> bool:
    """在子进程里切换主显示器。调用过 CGCompleteDisplayConfiguration 的进程之后收不到显示器变更
    （列表停在旧状态，拔掉显示器也看不到），所以常驻服务自己不做这一步。"""
    import subprocess
    r = subprocess.run([sys.executable, "-m", "tools.display", "make-main", str(display_id)], cwd=ROOT,
                       capture_output=True, text=True, timeout=20)
    if r.returncode != 0:
        log.warning("切换主显示器失败：%s", (r.stdout + r.stderr).strip()[-300:])
    return r.returncode == 0


class VirtualDisplay:
    """持有 CGVirtualDisplay 对象期间虚拟显示器存在；release() 或进程退出即消失。"""

    def __init__(self) -> None:
        self._vd = None
        self._queue = None

    @property
    def active(self) -> bool:
        return self._vd is not None

    def create(self) -> bool:
        import libdispatch
        import objc

        Desc = objc.lookUpClass("CGVirtualDisplayDescriptor")
        VD = objc.lookUpClass("CGVirtualDisplay")
        Settings = objc.lookUpClass("CGVirtualDisplaySettings")
        Mode = objc.lookUpClass("CGVirtualDisplayMode")
        self._queue = libdispatch.dispatch_queue_create(b"io.synneu.virtual-display", None)
        desc = Desc.alloc().init()
        desc.setName_(VD_NAME)
        desc.setMaxPixelsWide_(VD_W)
        desc.setMaxPixelsHigh_(VD_H)
        desc.setSizeInMillimeters_((VD_W * 0.2745, VD_H * 0.2745))  # 约 92 DPI
        desc.setVendorID_(VD_VENDOR)
        desc.setProductID_(VD_PRODUCT)
        desc.setSerialNum_(1)
        desc.setQueue_(self._queue)
        vd = VD.alloc().initWithDescriptor_(desc)
        if vd is None:
            return False
        settings = Settings.alloc().init()
        settings.setHiDPI_(0)
        settings.setModes_([Mode.alloc().initWithWidth_height_refreshRate_(VD_W, VD_H, 60.0)])
        if not vd.applySettings_(settings):
            return False
        self._vd = vd
        log.info("virtual display created: id=%s %dx%d", vd.displayID(), VD_W, VD_H)
        return True

    def release(self) -> None:
        if self._vd is not None:
            log.info("virtual display released: id=%s", self._vd.displayID())
        self._vd = None


def wake_display(seconds: int = 15) -> None:
    """声明用户活动，点亮休眠的显示器（等同于动一下鼠标）。"""
    import subprocess
    subprocess.Popen(["caffeinate", "-u", "-t", str(seconds)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _write_state(displays: list[dict], target: dict | None) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"updated": time.time(), "target": target, "displays": displays}, ensure_ascii=False))
    tmp.replace(STATE_FILE)


def ensure_awake() -> str:
    """工具操作屏幕前调用：目标显示器休眠时先唤醒它（休眠的显示器上看不到操作，截图也是黑的）。"""
    _, t = current()
    if not t or not t.get("asleep"):
        return ""
    wake_display()
    time.sleep(2.0)
    return "已唤醒显示器"


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if Quartz is None:
        log.error("需要 macOS 和 pyobjc-framework-Quartz")
        sys.exit(1)
    vd = VirtualDisplay()
    stop = False

    def _stop(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log.info("display service started (VIRTUAL_DISPLAY=%s, size %dx%d)", MODE, VD_W, VD_H)

    missing_since: float | None = None
    last = None
    while not stop:
        try:
            ds = list_displays()
            now = time.time()
            has_physical = any(d["kind"] == "physical" for d in ds)
            if has_physical:
                missing_since = None
                if vd.active:
                    vd.release()  # 物理显示器接回：不再需要虚拟显示器
                    pump(1.5)
                    ds = list_displays()
            else:
                missing_since = missing_since or now
                # 消失满 6 秒才改用虚拟显示器，避免信号短暂中断（切换输入、重新握手）时来回切换
                if now - missing_since >= MISSING_GRACE and not vd.active and MODE != "off":
                    if not vd.create():
                        log.warning("创建虚拟显示器失败，%ds 后重试", POLL_SECONDS * 6)
                        pump(POLL_SECONDS * 6)
                        continue
                    pump(1.5)
                    ds = list_displays()
            target = target_display(ds)
            if target and not target["main"] and make_main_subprocess(target["id"]):
                log.info("main display → %s %s", target["kind"], target["id"])
                pump(1)
                ds = list_displays()
                target = target_display(ds)
            summary = [(d["id"], d["kind"], d["main"]) for d in ds]
            if summary != last:
                log.info("displays: %s; target=%s", summary, target and (target["id"], target["kind"]))
                last = summary
            _write_state(ds, target)
        except Exception:
            log.exception("display check failed")
        pump(POLL_SECONDS)
    vd.release()


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "make-main":
        ds = list_displays()
        t = next((d for d in ds if d["id"] == int(sys.argv[2])), None)
        sys.exit(0 if t and (t["main"] or _make_main(t, ds)) else 1)
    elif len(sys.argv) > 1 and sys.argv[1] == "status":
        print(describe())
        print(json.dumps(list_displays(), ensure_ascii=False, indent=1))
    else:
        run()
