"""连续采集屏幕画面，给通话中的“看屏幕”用（voice/screen_share.py）。

- MacCapture：ScreenCaptureKit，由系统缩放到指定大小、带鼠标指针；需要“屏幕录制”权限。只在画面变化时产生新的一帧。
- DesktopCapture：@ubuntu 的虚拟桌面，画面由 desktop/server.py 经 unix socket 发来。
- TestCapture：移动的测试图案，不需要权限，用来检查链路（.env 设 SCREEN_SHARE=test）。

用法：cap = create(); cap.start(); cap.latest() → Frame；失败时抛 CaptureError（文字可以直接给用户看）。
"""
from __future__ import annotations

import json
import logging
import os
import platform
import socket
import threading
import time
from dataclasses import dataclass

from core.settings import TOOLS

log = logging.getLogger("bot.screen")
MODE = os.environ.get("SCREEN_SHARE", "on").strip().lower()   # on / off / test
MAX_WIDTH, MAX_HEIGHT = 1920, 1080
FPS = 12
STALL_SECONDS = 2.5
NO_PERMISSION = ("没有“屏幕录制”权限。请在 Mac 的“系统设置 → 隐私与安全性 → 录屏与系统录音”里允许 python3.12，"
                 "然后重启语音服务")


class CaptureError(Exception):
    pass


@dataclass(frozen=True)
class Frame:
    seq: int
    width: int
    height: int
    data: bytes
    kind: str = "NV12"      # 像素格式，livekit 的 VideoBufferType 名称


def fit(w: int, h: int) -> tuple[int, int]:
    """按比例缩小到上限以内；编码要求宽高是偶数。"""
    k = min(1.0, MAX_WIDTH / w, MAX_HEIGHT / h)
    return max(2, int(w * k) // 2 * 2), max(2, int(h * k) // 2 * 2)


def available() -> bool:
    return MODE == "test" or (MODE == "on" and (platform.system() == "Darwin" or "desktop" in TOOLS))


def locked() -> bool:
    if MODE == "test" or platform.system() != "Darwin":
        return False
    import Quartz
    return bool((Quartz.CGSessionCopyCurrentDictionary() or {}).get("CGSSessionScreenIsLocked"))


def create() -> "MacCapture | DesktopCapture | TestCapture":
    if MODE == "test":
        return TestCapture()
    return DesktopCapture() if "desktop" in TOOLS else MacCapture()


class TestCapture:
    size = (1280, 720)

    def start(self) -> None:
        self.t0 = time.monotonic()

    def stop(self) -> None:
        pass

    def error(self) -> str | None:
        return None

    def latest(self) -> Frame:
        import numpy as np
        w, h = self.size
        n = int((time.monotonic() - self.t0) * FPS)
        y = np.tile(np.linspace(40, 200, w, dtype=np.uint8), (h, 1))
        x = n * 12 % (w - 80)
        y[h // 2 - 40:h // 2 + 40, x:x + 80] = 235
        return Frame(n, w, h, y.tobytes() + b"\x80" * (w * h // 2))


class DesktopCapture:
    def __init__(self) -> None:
        self._sock: socket.socket | None = None
        self._frame: Frame | None = None
        self._error: str | None = None
        self._beat = 0.0

    def start(self) -> None:
        from tools.desktop import SOCKET
        s = self._sock = socket.socket(socket.AF_UNIX)
        s.settimeout(5)
        try:
            s.connect(SOCKET)
            s.sendall(b'{"op": "stream"}\n')
            f = s.makefile("rb")
            head = json.loads(f.readline() or b"{}")
        except (OSError, ValueError) as e:
            raise CaptureError(f"虚拟桌面没有运行（synneu-bot-desktop）：{e}") from e
        if "ok" not in head:   # 桌面服务还是旧版本时回“未知操作”
            raise CaptureError(f"虚拟桌面不能提供画面：{head.get('error') or '没有回应'}")
        self._beat = time.monotonic()
        threading.Thread(target=self._read, args=(f, head["ok"]["width"], head["ok"]["height"]), daemon=True).start()

    def _read(self, f, w: int, h: int) -> None:
        seq = 0
        try:
            while len(n := f.read(4)) == 4:
                if size := int.from_bytes(n, "big"):
                    data = f.read(size)
                    if len(data) != w * h * 4:
                        break
                    seq += 1
                    self._frame = Frame(seq, w, h, data, "BGRA")
                self._beat = time.monotonic()
            self._error = "虚拟桌面断开了"
        except (OSError, ValueError) as e:
            self._error = f"虚拟桌面断开了：{e}"
        finally:
            f.close()

    def error(self) -> str | None:
        if not self._error and self._beat and time.monotonic() - self._beat > STALL_SECONDS:
            return f"超过 {STALL_SECONDS} 秒没有收到虚拟桌面的画面"
        return self._error

    def latest(self) -> Frame | None:
        return self._frame

    def stop(self) -> None:
        if self._sock:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)   # 让读取线程立即结束
            except OSError:
                pass
            self._sock.close()
            self._sock = None


_output_class = None


def _make_output_class():
    """ScreenCaptureKit 的回调对象。Objective-C 类名在进程里只能注册一次。"""
    global _output_class
    if _output_class is None:
        import objc
        from Foundation import NSObject

        class SynneuScreenOutput(NSObject, protocols=[objc.protocolNamed("SCStreamOutput"), objc.protocolNamed("SCStreamDelegate")]):
            def stream_didOutputSampleBuffer_ofType_(self, stream, sample, kind):
                self.owner._on_sample(sample)

            def stream_didStopWithError_(self, stream, err):
                self.owner._error = str(err.localizedDescription())

        _output_class = SynneuScreenOutput
    return _output_class


def nv12_bytes(pixel_buffer) -> tuple[int, int, bytes]:
    """CVPixelBuffer（420v）→ 紧密排列的 NV12；原始数据每行末尾可能有填充。"""
    import numpy as np
    import Quartz as Q
    Q.CVPixelBufferLockBaseAddress(pixel_buffer, Q.kCVPixelBufferLock_ReadOnly)
    try:
        w, h = Q.CVPixelBufferGetWidth(pixel_buffer), Q.CVPixelBufferGetHeight(pixel_buffer)
        parts = []
        for plane, rows in ((0, h), (1, h // 2)):
            stride = Q.CVPixelBufferGetBytesPerRowOfPlane(pixel_buffer, plane)
            base = Q.CVPixelBufferGetBaseAddressOfPlane(pixel_buffer, plane)
            data = np.frombuffer(base.as_buffer(stride * rows), np.uint8).reshape(rows, stride)
            parts.append(data[:, :w].tobytes())
        return w, h, b"".join(parts)
    finally:
        Q.CVPixelBufferUnlockBaseAddress(pixel_buffer, Q.kCVPixelBufferLock_ReadOnly)


class MacCapture:
    def __init__(self) -> None:
        self._stream = self._out = self._queue = None
        self._frame: Frame | None = None
        self._error: str | None = None
        self.display_id = 0
        self._closed = False
        self._beat = 0.0   # 最近一次收到系统回调的时间；0 = 还没开始

    def error(self) -> str | None:
        """采集中断的原因；正常时为 None。

        画面不变时系统也会按帧率回调（空帧），停了就是采集已经中断。不能只靠出错通知：另一个同名的 python 进程
        （例如上一通电话的）退出时，系统会把本进程的采集一起停掉，而且不通知。
        """
        if self._error:
            return self._error
        if self._beat and time.monotonic() - self._beat > STALL_SECONDS:
            return f"超过 {STALL_SECONDS} 秒没有收到系统的画面回调"
        return None

    def latest(self) -> Frame | None:
        return self._frame

    def _on_sample(self, sample) -> None:
        self._beat = time.monotonic()
        try:
            import CoreMedia
            pb = CoreMedia.CMSampleBufferGetImageBuffer(sample)
            if pb is None:   # 画面没有变化时的空帧
                return
            w, h, data = nv12_bytes(pb)
            self._frame = Frame((self._frame.seq if self._frame else 0) + 1, w, h, data)
        except Exception as e:  # 不能让异常传回系统的回调线程
            log.exception("screen frame failed")
            self._error = f"读取画面失败：{e}"

    @staticmethod
    def _wait(call, what: str, timeout: float = 10):
        """把带完成回调的系统接口变成同步调用，返回回调参数。"""
        done, box = threading.Event(), []

        def handler(*args):
            box.extend(args)
            done.set()
        call(handler)
        if not done.wait(timeout):
            raise CaptureError(f"{what}没有响应")
        return box

    def start(self) -> None:
        import Quartz as Q
        if not Q.CGPreflightScreenCaptureAccess():
            Q.CGRequestScreenCaptureAccess()   # 让系统弹窗，并把本程序加进权限列表
            raise CaptureError(NO_PERMISSION)
        import CoreMedia
        import libdispatch
        import ScreenCaptureKit as SC

        from tools import display
        display.ensure_awake()
        _, target = display.current()
        content, err = self._wait(SC.SCShareableContent.getShareableContentWithCompletionHandler_, "系统的屏幕列表")
        if content is None:
            raise CaptureError(f"无法读取屏幕：{err.localizedDescription()}")
        screens = list(content.displays())
        if not screens:
            raise CaptureError("没有可用的显示器")
        want = target and target["id"]
        screen = next((s for s in screens if s.displayID() == want), screens[0])
        self.display_id = int(screen.displayID())
        w, h = fit(screen.width(), screen.height())

        cfg = SC.SCStreamConfiguration.alloc().init()
        cfg.setWidth_(w)
        cfg.setHeight_(h)
        cfg.setPixelFormat_(int.from_bytes(b"420v", "big"))
        cfg.setMinimumFrameInterval_(CoreMedia.CMTimeMake(1, FPS))
        cfg.setShowsCursor_(True)
        cfg.setQueueDepth_(4)
        self._out = _make_output_class().alloc().init()
        self._out.owner = self
        self._queue = libdispatch.dispatch_queue_create(b"io.synneu.screen", None)
        flt = SC.SCContentFilter.alloc().initWithDisplay_excludingWindows_(screen, [])
        self._stream = SC.SCStream.alloc().initWithFilter_configuration_delegate_(flt, cfg, self._out)
        ok, err = self._stream.addStreamOutput_type_sampleHandlerQueue_error_(
            self._out, SC.SCStreamOutputTypeScreen, self._queue, None)
        if not ok:
            raise CaptureError(f"无法采集屏幕：{err.localizedDescription()}")
        (err,) = self._wait(self._stream.startCaptureWithCompletionHandler_, "屏幕采集")
        if err is not None:
            self._stream = None
            raise CaptureError(f"无法采集屏幕：{err.localizedDescription()}")
        self._beat = self._beat or time.monotonic()
        log.info("screen capture started: display %s → %dx%d", self.display_id, w, h)
        if self._closed:   # 启动途中已经要求停止
            self.stop()

    def stop(self) -> None:
        self._closed = True
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                self._wait(stream.stopCaptureWithCompletionHandler_, "停止采集", 3)
            except CaptureError as e:
                log.warning("%s", e)
        if self._out is not None:
            self._out.owner = None
            self._out = None
        log.info("screen capture stopped")
