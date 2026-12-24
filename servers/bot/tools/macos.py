"""macOS 工具：终端、应用、AppleScript、截图、鼠标、系统状态、音量、通知。"""

from __future__ import annotations

import logging
import os
import platform
import re
import shlex
import shutil
import socket
import tempfile
import threading
import time

from core import gateway
from core.settings import STATE_DIR, WORK_DIR
from policy import shell as shell_policy
from tools import pointer
from tools.common import CONFIRM, SHELL, ToolResult, clip as _clip, run as _run, shell_risk, tool

log = logging.getLogger("bot.macos")
IS_MAC = platform.system() == "Darwin"
# 终端命令在“终端”App 的窗口里执行（能看到命令和输出，需要时可以在窗口里输入密码等）；
# off：在后台执行（看不到）。需要“自动化 → 终端”权限，没有权限时自动退回后台执行
SHOW_TERMINAL = os.environ.get("SHOW_TERMINAL", "on").strip().lower() not in ("off", "0", "false", "no")


def _osascript(script: str, timeout: int = 30) -> tuple[int, str]:
    if not IS_MAC:
        return -1, "仅支持 macOS（当前不是 Mac，无法执行 AppleScript）"
    return _run(["osascript", "-e", script], timeout)


def _target_bounds() -> tuple[float, float, float, float] | None:
    """目标显示器（物理优先，没有时用虚拟显示器，见 display.py）；只有一块屏幕时返回 None。"""
    try:
        from tools import display
        ds, t = display.current()
        if len(ds) < 2:
            return None
        return tuple(t["bounds"]) if t else None
    except Exception:
        return None


def _ensure_display() -> str:
    """操作屏幕前：物理显示器休眠就唤醒；确实没有物理显示器则改用虚拟显示器（见 display.py）。"""
    if not IS_MAC:
        return ""
    try:
        from tools import display
        return display.ensure_awake()
    except Exception:
        return ""


def _keep_on_target(delay: float = 1.0) -> None:
    """有多块屏幕时，把最前面应用的窗口挪到目标显示器上（需要“辅助功能”权限；失败则忽略）。"""
    b = _target_bounds()
    if not b:
        return
    x, y, w, h = (int(v) for v in b)
    time.sleep(delay)  # 等应用把窗口画出来
    _osascript(
        'tell application "System Events" to tell (first application process whose frontmost is true)\n'
        '  repeat with win in (windows whose visible is true)\n'
        '    set {px, py} to position of win\n'
        f'    if px < {x} or px >= {x + w} or py < {y} or py >= {y + h} then set position of win to {{{x + 60}, {y + 60}}}\n'
        '  end repeat\n'
        'end tell',
        timeout=10,
    )


def _mac_only() -> ToolResult | None:
    return None if IS_MAC else ToolResult("仅支持 macOS：当前运行环境不是 Mac")


def _run_in_terminal(command: str, timeout: int) -> tuple[int, str] | None:
    """在“终端”App 里执行并等待结束，返回 (退出码, 输出)；无法使用终端（没有权限等）时返回 None。"""
    work = tempfile.mkdtemp(prefix="synneu-run-")
    script, out_path, code_path = (os.path.join(work, n) for n in ("run.zsh", "out.log", "exit"))
    with open(script, "w") as f:
        f.write(
            f"cd {shlex.quote(WORK_DIR)}\n"
            "print -P \"\\n%F{cyan}── bot 执行 %D{%H:%M:%S} ──%f\"\n"
            f"print -r -- {shlex.quote('$ ' + command)}\n"
            f"{{\n{command}\n}} 2>&1 | tee {shlex.quote(out_path)}\n"
            f"print -r -- ${{pipestatus[1]}} > {shlex.quote(code_path)}\n"
            f"print -P \"%F{{cyan}}── 退出码 $(<{shlex.quote(code_path)}) ──%f\"\n"
        )
    line = f"zsh {shlex.quote(script)}".replace("\\", "\\\\").replace('"', '\\"')
    code, out = _osascript(
        'tell application "Terminal"\n'
        '  activate\n'
        '  if (count of windows) > 0 then\n'
        '    if not busy of selected tab of front window then\n'
        f'      do script "{line}" in selected tab of front window\n'
        '      return "ok"\n'
        '    end if\n'
        '  end if\n'
        f'  do script "{line}"\n'
        '  return "ok"\n'
        'end tell',
        timeout=60,  # 第一次会弹出“自动化”授权框，给用户时间点“允许”；授权 / 拒绝之后都是立即返回
    )
    if code != 0 or "ok" not in out:
        # 没有“自动化 → 终端”权限等：删掉脚本，避免稍后授权时又执行一次，改为后台执行
        log.warning("无法在终端 App 中执行，改为后台执行：%s", out.strip()[-300:])
        shutil.rmtree(work, ignore_errors=True)
        return None
    _keep_on_target(delay=0.5)
    end = time.time() + timeout
    while time.time() < end and not os.path.exists(code_path):
        time.sleep(0.3)
    output = open(out_path, errors="replace").read() if os.path.exists(out_path) else ""
    if not os.path.exists(code_path):
        return 124, output + f"\n（{timeout} 秒内没有结束，命令仍在终端窗口里运行；可能在等待输入）"
    time.sleep(0.2)
    try:
        rc = int(open(code_path).read().strip() or 0)
    except ValueError:
        rc = 0
    threading.Timer(5, shutil.rmtree, args=(work,), kwargs={"ignore_errors": True}).start()  # 等终端里的收尾输出读完文件
    return rc, output


@tool("在用户的 Mac 终端（zsh）里执行一条命令，返回输出。用于查看文件、系统信息、运行脚本等。有副作用的命令会先请用户确认。",
      risk=shell_risk, show=lambda a: f"在终端执行：{a.get('command', '')}", optional=("timeout",),
      command={"type": "string", "description": "要执行的 shell 命令"},
      timeout={"type": "integer", "description": "超时秒数，默认 60"})
def run_shell(command: str, timeout: int = 60) -> ToolResult:
    timeout = max(1, min(int(timeout or 60), 600))
    if shell_policy.is_simple_open(command):
        _ensure_display()
    elif IS_MAC and SHOW_TERMINAL:
        _ensure_display()
        r = _run_in_terminal(command, timeout)
        if r is not None:
            return ToolResult(f"退出码 {r[0]}（在终端窗口中执行）\n{_clip(r[1])}")
    code, out = _run([SHELL, "-lc", command], timeout=timeout)
    if code == 0 and shell_policy.is_simple_open(command):
        _keep_on_target()
    return ToolResult(f"退出码 {code}\n{_clip(out)}")


@tool("打开（或切换到）Mac 上的应用，例如 Safari、Music、Terminal、Visual Studio Code。",
      name={"type": "string", "description": "应用名称（英文名）"})
def open_app(name: str) -> ToolResult:
    if r := _mac_only():
        return r
    _ensure_display()
    code, out = _run(["open", "-a", name])
    if code == 0:
        _keep_on_target()
    return ToolResult("已打开 " + name if code == 0 else f"打开失败：{_clip(out)}")


@tool("退出 Mac 上正在运行的应用。", risk=CONFIRM, show=lambda a: f"退出应用：{a.get('name', '')}",
      name={"type": "string"})
def quit_app(name: str) -> ToolResult:
    code, out = _osascript(f'tell application "{name}" to quit')
    return ToolResult("已退出 " + name if code == 0 else f"退出失败：{_clip(out)}")


@tool("用默认浏览器打开网址。", url={"type": "string"})
def open_url(url: str) -> ToolResult:
    if r := _mac_only():
        return r
    if not re.match(r"^(https?|mailto|file)://|^mailto:", url):
        url = "https://" + url
    _ensure_display()
    code, out = _run(["open", url])
    if code == 0:
        _keep_on_target()
    return ToolResult("已打开 " + url if code == 0 else f"打开失败：{_clip(out)}")


@tool("列出 Mac 上正在运行的应用，以及当前在最前面的应用。")
def list_apps() -> ToolResult:
    code, out = _osascript(
        'tell application "System Events"\n'
        '  set front to name of first application process whose frontmost is true\n'
        '  set apps to name of every application process whose background only is false\n'
        'end tell\n'
        'return "最前面：" & front & linefeed & "运行中：" & (apps as text)'
    )
    return ToolResult(_clip(out) if code == 0 else f"获取失败（可能需要“自动化/辅助功能”权限）：{_clip(out)}")


@tool("执行一段 AppleScript，用于控制应用（如让 Music 播放、在 Safari 里操作、用 System Events 输入文字或按键）。会先请用户确认。",
      risk=CONFIRM, show=lambda a: f"执行 AppleScript：\n{a.get('script', '')}",
      script={"type": "string", "description": "AppleScript 源码"})
def run_applescript(script: str) -> ToolResult:
    _ensure_display()
    code, out = _osascript(script, timeout=60)
    return ToolResult(f"退出码 {code}\n{_clip(out)}")


@tool("查看 Mac 的系统状态：系统版本、开机时长、电量、磁盘、内存压力、最前面的应用。")
def system_status() -> ToolResult:
    if r := _mac_only():
        return r
    script = (
        "sw_vers; echo; uptime; echo; pmset -g batt | tail -n +2; echo; df -h / | tail -1; echo; "
        "memory_pressure | tail -1"
    )
    _, out = _run([SHELL, "-lc", script])
    _, front = _osascript('tell application "System Events" to name of first application process whose frontmost is true')
    try:
        from tools import display
        screens = display.describe()
    except Exception as e:
        screens = f"显示器：无法读取（{e}）"
    return ToolResult(_clip(out + "\n最前面的应用：" + front.strip() + "\n" + screens))


@tool("设置 Mac 的输出音量（0-100）。", level={"type": "integer"})
def set_volume(level: int) -> ToolResult:
    level = max(0, min(100, int(level)))
    code, out = _osascript(f"set volume output volume {level}")
    return ToolResult(f"音量已设为 {level}" if code == 0 else f"设置失败：{_clip(out)}")


@tool("在 Mac 上弹出一条系统通知。", optional=("title",), message={"type": "string"}, title={"type": "string"})
def notify(message: str, title: str = "synneu") -> ToolResult:
    msg = message.replace('"', '\\"')
    ttl = (title or "synneu").replace('"', '\\"')
    code, out = _osascript(f'display notification "{msg}" with title "{ttl}"')
    return ToolResult("已发送通知" if code == 0 else f"通知失败：{_clip(out)}")


def take_screenshot() -> bytes | None:
    if not IS_MAC:
        return None
    _ensure_display()
    path = os.path.join(tempfile.gettempdir(), f"synneu-shot-{int(time.time())}.png")
    try:
        # -x 不出声；-m 只截主显示器（display 服务保证它是目标显示器：物理优先，否则虚拟）；缩到最长边 1600
        code, _ = _run(["screencapture", "-x", "-m", "-t", "png", path], timeout=15)
        if code != 0 or not os.path.exists(path):
            return None
        _run(["sips", "-Z", "1600", path], timeout=15)
        with open(path, "rb") as f:
            return f.read()
    finally:
        if os.path.exists(path):
            os.remove(path)


@tool("截取 Mac 当前屏幕。截图会发给用户；describe=true 时用视觉模型描述屏幕内容并返回文字。", optional=("describe",),
      describe={"type": "boolean", "description": "是否返回屏幕内容的文字描述"})
def screenshot(describe: bool = False) -> ToolResult:
    png = take_screenshot()
    if png is None:
        return ToolResult("截图失败：当前不是 Mac，或没有“屏幕录制”权限")
    text = "已截图并发给用户。"
    if describe:
        text += "\n屏幕内容：" + gateway.describe_image_sync(png)
    return ToolResult(text, image_png=png)


# ── 鼠标（工具见 pointer.py） ─────────────────────────────────────────

MOUSE_SOCKET = STATE_DIR / "mouse.sock"   # Synneu Mouse.app（deploy/mouse/mouse.c）
NO_ACCESSIBILITY = ("Synneu Mouse 没有控制 Mac 的权限，不能操作鼠标。请在 Mac 的“系统设置 → 隐私与安全 → 系统与App保护覆盖”"
                    "（旧版系统叫“辅助功能”）里允许 Synneu Mouse")


def _pointer_capture() -> bytes:
    png = take_screenshot()
    if png is None:
        raise RuntimeError("截图失败：当前不是 Mac，或没有“屏幕录制”权限")
    return png


def _at(x: float, y: float) -> str:
    """归一化坐标 → 屏幕坐标。截图只截主显示器，也就是目标显示器（见 display.py）。"""
    from tools import display
    _, target = display.current()
    if not target:
        raise RuntimeError("没有可用的显示器")
    left, top, w, h = target["bounds"]
    # 最右、最下边缘的坐标已经在屏幕外
    return f"{left + min(x * w, w - 1):.1f} {top + min(y * h, h - 1):.1f}"


def _locked() -> bool:
    import Quartz
    return bool((Quartz.CGSessionCopyCurrentDictionary() or {}).get("CGSSessionScreenIsLocked"))


def _mouse(command: str) -> None:
    if _locked():
        # 显示器熄灭时系统也报“已锁屏”；没设置“需要密码”的话，唤醒后就解锁了
        _ensure_display()
        for _ in range(6):
            if not _locked():
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("Mac 已锁屏，不能操作鼠标。请先解锁")
    r = _send_mouse(command)
    if r == "denied":   # 刚授权时，已经在运行的进程看不到新权限（macOS 27 实测）：重启它再试一次
        _run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/io.synneu.mouse"], timeout=10)
        time.sleep(1.5)
        r = _send_mouse(command)
    if r != "ok":
        raise RuntimeError(NO_ACCESSIBILITY if r == "denied" else f"鼠标操作失败：{r or '没有回应'}")


def _send_mouse(command: str) -> str:
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(10)
            s.connect(str(MOUSE_SOCKET))
            s.sendall(command.encode() + b"\n")
            return s.recv(20).decode()
    except OSError as e:
        raise RuntimeError(f"Synneu Mouse 没有运行，重新运行 deploy/install-macos.sh：{e}") from e


pointer.use(pointer.Backend(
    capture=_pointer_capture,
    move=lambda x, y: _mouse(f"move {_at(x, y)}"),
    click=lambda x, y, button, count: _mouse(f"click {_at(x, y)} {('left', 'right', 'middle').index(button)} {count}"),
    drag=lambda x, y, x2, y2: _mouse(f"drag {_at(x, y)} {_at(x2, y2)}"),
    scroll=lambda x, y, dx, dy: _mouse(f"scroll {_at(x, y)} {dx} {dy}")))
