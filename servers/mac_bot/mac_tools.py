"""mac_bot 的工具：操作 Mac 的终端和应用。文字 bot 和语音 agent 共用。

安全模型：
  - 只有 ALLOWED_USERS 里的 Matrix 用户能让 mac_bot 做事（在 bot 层检查）；
  - 每个工具有风险等级：safe 直接执行；confirm 需要用户明确回复“确认”后才执行。
    确认由程序判断（文字：用户下一条消息；语音：用户最后一句话），LLM 不能替用户确认；
  - run_shell：只读白名单内、且不含重定向/命令替换等的命令视为 safe，其余都要确认；
  - CONFIRM_MODE=always 时所有工具都要确认，never 时都不用（不建议）。
"""

from __future__ import annotations

import base64
import json
import os
import platform
import re
import shlex
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

IS_MAC = platform.system() == "Darwin"
CONFIRM_MODE = os.environ.get("CONFIRM_MODE", "risky")  # risky | always | never
WORK_DIR = os.path.expanduser(os.environ.get("WORK_DIR", "~"))
SHELL = os.environ.get("SHELL_PATH") or ("/bin/zsh" if os.path.exists("/bin/zsh") else "/bin/bash")
MAX_OUTPUT = int(os.environ.get("MAX_TOOL_OUTPUT", "6000"))
# 终端命令在“终端”App 的窗口里执行（能看到命令和输出，需要时可以在窗口里输入密码等）；
# off：在后台执行（看不到）。需要“自动化 → 终端”权限，没有权限时自动退回后台执行
SHOW_TERMINAL = os.environ.get("SHOW_TERMINAL", "on").strip().lower() not in ("off", "0", "false", "no")


# ── 工具描述（OpenAI function calling 格式） ───────────────────────────

TOOL_SPECS: list[dict] = [
    {
        "name": "run_shell",
        "description": "在用户的 Mac 终端（zsh）里执行一条命令，返回输出。用于查看文件、系统信息、运行脚本等。"
        "有副作用的命令会先请用户确认。",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "要执行的 shell 命令"},
                "timeout": {"type": "integer", "description": "超时秒数，默认 60"},
            },
            "required": ["command"],
        },
    },
    {
        "name": "open_app",
        "description": "打开（或切换到）Mac 上的应用，例如 Safari、Music、Terminal、Visual Studio Code。",
        "parameters": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "应用名称（英文名）"}},
            "required": ["name"],
        },
    },
    {
        "name": "quit_app",
        "description": "退出 Mac 上正在运行的应用。",
        "parameters": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
    {
        "name": "open_url",
        "description": "用默认浏览器打开网址。",
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
    {
        "name": "list_apps",
        "description": "列出 Mac 上正在运行的应用，以及当前在最前面的应用。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "run_applescript",
        "description": "执行一段 AppleScript，用于控制应用（如让 Music 播放、在 Safari 里操作、"
        "用 System Events 输入文字或按键）。会先请用户确认。",
        "parameters": {
            "type": "object",
            "properties": {"script": {"type": "string", "description": "AppleScript 源码"}},
            "required": ["script"],
        },
    },
    {
        "name": "screenshot",
        "description": "截取 Mac 当前屏幕。截图会发给用户；describe=true 时用视觉模型描述屏幕内容并返回文字。",
        "parameters": {
            "type": "object",
            "properties": {"describe": {"type": "boolean", "description": "是否返回屏幕内容的文字描述"}},
        },
    },
    {
        "name": "system_status",
        "description": "查看 Mac 的系统状态：系统版本、开机时长、电量、磁盘、内存压力、最前面的应用。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "set_volume",
        "description": "设置 Mac 的输出音量（0-100）。",
        "parameters": {
            "type": "object",
            "properties": {"level": {"type": "integer"}},
            "required": ["level"],
        },
    },
    {
        "name": "notify",
        "description": "在 Mac 上弹出一条系统通知。",
        "parameters": {
            "type": "object",
            "properties": {"title": {"type": "string"}, "message": {"type": "string"}},
            "required": ["message"],
        },
    },
]


def openai_tools() -> list[dict]:
    return [{"type": "function", "function": spec} for spec in TOOL_SPECS]


# ── 风险判断 ─────────────────────────────────────────────────────────

# 只读命令白名单：命令名 → 禁止出现的参数（为空表示任意参数都只读）
SAFE_COMMANDS: dict[str, set[str]] = {
    **{c: set() for c in (
        "ls pwd whoami id date cal uptime df du cat head tail wc grep egrep rg which whereis type echo "
        "ps hostname uname sw_vers system_profiler sysctl vm_stat top env printenv stat file tree "
        "mdfind mdls ifconfig ipconfig scutil pmset diskutil networksetup lsof netstat "
        "defaults brew git python3 node npm pip3 ollama sort uniq cut tr"
    ).split()},
    "find": {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fls"},
}
# 带子命令的工具：只有这些子命令算只读
SAFE_SUBCOMMANDS: dict[str, set[str]] = {
    "git": {"status", "log", "diff", "show", "branch", "remote", "rev-parse", "describe", "blame", "ls-files"},
    "brew": {"list", "info", "search", "outdated", "config", "doctor", "--version", "deps"},
    "defaults": {"read", "domains", "read-type"},
    "diskutil": {"list", "info", "apfs"},
    "pmset": {"-g"},
    "networksetup": {"-listallhardwareports", "-listallnetworkservices", "-getinfo", "-getairportnetwork",
                     "-getcurrentlocation"},
    "python3": {"--version", "-V"},
    "node": {"--version", "-v"},
    "npm": {"--version", "-v", "list", "ls", "outdated", "view"},
    "pip3": {"list", "show", "--version", "freeze"},
    "ollama": {"list", "ps", "show", "--version"},
    "scutil": {"--get", "--dns", "--proxy", "--nwi"},
    "top": {"-l"},
}
UNSAFE_SHELL_SYNTAX = re.compile(r"[;&<>`]|\$\(|\|\||\n")


_OPEN_RE = re.compile(r"^\s*open\s+(-a\s+(\"[^\"]+\"|'[^']+'|\S+)|(https?://|mailto:)\S+)\s*$")


def _is_simple_open(command: str) -> bool:
    """open -a 应用 / open 网址：和 open_app / open_url 工具等价（打开文件、-e 等其他用法不算）。"""
    return bool(_OPEN_RE.match(command)) and not UNSAFE_SHELL_SYNTAX.search(command)


def shell_is_safe(command: str) -> bool:
    if _is_simple_open(command):
        return True
    if UNSAFE_SHELL_SYNTAX.search(command):
        return False
    for segment in command.split("|"):
        try:
            words = shlex.split(segment)
        except ValueError:
            return False
        if not words:
            return False
        cmd = os.path.basename(words[0])
        if cmd not in SAFE_COMMANDS:
            return False
        if SAFE_COMMANDS[cmd] & set(words[1:]):
            return False
        if cmd in SAFE_SUBCOMMANDS and (len(words) < 2 or words[1] not in SAFE_SUBCOMMANDS[cmd]):
            return False
        if cmd == "sort" and "-o" in words:
            return False
    return True


TOOL_RISK: dict[str, str] = {
    "run_shell": "dynamic",
    "open_app": "safe",
    "quit_app": "confirm",
    "open_url": "safe",
    "list_apps": "safe",
    "run_applescript": "confirm",
    "screenshot": "safe",
    "system_status": "safe",
    "set_volume": "safe",
    "notify": "safe",
}


def needs_confirmation(name: str, args: dict) -> bool:
    if CONFIRM_MODE == "never":
        return False
    if CONFIRM_MODE == "always":
        return True
    risk = TOOL_RISK.get(name, "confirm")
    if risk == "dynamic":
        return not shell_is_safe(str(args.get("command", "")))
    return risk == "confirm"


def describe_action(name: str, args: dict) -> str:
    """给用户看的操作说明（确认提示用）。"""
    if name == "run_shell":
        return f"在终端执行：{args.get('command', '')}"
    if name == "run_applescript":
        return f"执行 AppleScript：\n{args.get('script', '')}"
    if name == "quit_app":
        return f"退出应用：{args.get('name', '')}"
    return f"{name} {json.dumps(args, ensure_ascii=False)}"


# ── 执行 ─────────────────────────────────────────────────────────────


@dataclass
class ToolResult:
    text: str                              # 返回给 LLM 的结果
    image_png: bytes | None = None         # 截图（由 bot 发给用户）
    extra: dict[str, Any] = field(default_factory=dict)


def _clip(s: str) -> str:
    s = s.strip()
    if len(s) > MAX_OUTPUT:
        s = s[:MAX_OUTPUT // 2] + f"\n…（省略 {len(s) - MAX_OUTPUT} 字符）…\n" + s[-MAX_OUTPUT // 2:]
    return s or "（无输出）"


def _run(argv: list[str], timeout: int = 60, cwd: str | None = None) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=cwd or WORK_DIR)
        out = p.stdout + (("\n[stderr]\n" + p.stderr) if p.stderr.strip() else "")
        return p.returncode, out
    except subprocess.TimeoutExpired:
        return -1, f"超时（{timeout}s）"
    except FileNotFoundError as e:
        return -1, f"命令不存在：{e}"


def _osascript(script: str, timeout: int = 30) -> tuple[int, str]:
    if not IS_MAC:
        return -1, "仅支持 macOS（当前不是 Mac，无法执行 AppleScript）"
    return _run(["osascript", "-e", script], timeout)


def _target_bounds() -> tuple[float, float, float, float] | None:
    """mac_bot 的目标显示器（物理优先，没有时用虚拟显示器，见 display.py）；只有一块屏幕时返回 None。"""
    try:
        import display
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
        import display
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
            "print -P \"\\n%F{cyan}── mac_bot 执行 %D{%H:%M:%S} ──%f\"\n"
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
        import logging
        import shutil
        logging.getLogger("mac_bot.tools").warning("无法在终端 App 中执行，改为后台执行：%s", out.strip()[-300:])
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
    import shutil
    threading.Timer(5, shutil.rmtree, args=(work,), kwargs={"ignore_errors": True}).start()  # 等终端里的收尾输出读完文件
    return rc, output


def run_shell(command: str, timeout: int = 60) -> ToolResult:
    timeout = max(1, min(int(timeout or 60), 600))
    if _is_simple_open(command):
        _ensure_display()
    elif IS_MAC and SHOW_TERMINAL:
        _ensure_display()
        r = _run_in_terminal(command, timeout)
        if r is not None:
            return ToolResult(f"退出码 {r[0]}（在终端窗口中执行）\n{_clip(r[1])}")
    code, out = _run([SHELL, "-lc", command], timeout=timeout)
    if code == 0 and _is_simple_open(command):
        _keep_on_target()
    return ToolResult(f"退出码 {code}\n{_clip(out)}")


def open_app(name: str) -> ToolResult:
    if r := _mac_only():
        return r
    _ensure_display()
    code, out = _run(["open", "-a", name])
    if code == 0:
        _keep_on_target()
    return ToolResult("已打开 " + name if code == 0 else f"打开失败：{_clip(out)}")


def quit_app(name: str) -> ToolResult:
    code, out = _osascript(f'tell application "{name}" to quit')
    return ToolResult("已退出 " + name if code == 0 else f"退出失败：{_clip(out)}")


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


def list_apps() -> ToolResult:
    code, out = _osascript(
        'tell application "System Events"\n'
        '  set front to name of first application process whose frontmost is true\n'
        '  set apps to name of every application process whose background only is false\n'
        'end tell\n'
        'return "最前面：" & front & linefeed & "运行中：" & (apps as text)'
    )
    return ToolResult(_clip(out) if code == 0 else f"获取失败（可能需要“自动化/辅助功能”权限）：{_clip(out)}")


def run_applescript(script: str) -> ToolResult:
    _ensure_display()
    code, out = _osascript(script, timeout=60)
    return ToolResult(f"退出码 {code}\n{_clip(out)}")


def system_status() -> ToolResult:
    if not IS_MAC:
        code, out = _run([SHELL, "-lc", "uname -a; uptime; df -h /"])
        return ToolResult(_clip(out))
    script = (
        "sw_vers; echo; uptime; echo; pmset -g batt | tail -n +2; echo; df -h / | tail -1; echo; "
        "memory_pressure | tail -1"
    )
    _, out = _run([SHELL, "-lc", script])
    _, front = _osascript('tell application "System Events" to name of first application process whose frontmost is true')
    try:
        import display
        screens = display.describe()
    except Exception as e:
        screens = f"显示器：无法读取（{e}）"
    return ToolResult(_clip(out + "\n最前面的应用：" + front.strip() + "\n" + screens))


def set_volume(level: int) -> ToolResult:
    level = max(0, min(100, int(level)))
    code, out = _osascript(f"set volume output volume {level}")
    return ToolResult(f"音量已设为 {level}" if code == 0 else f"设置失败：{_clip(out)}")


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


EXECUTORS: dict[str, Callable[..., ToolResult]] = {
    "run_shell": run_shell,
    "open_app": open_app,
    "quit_app": quit_app,
    "open_url": open_url,
    "list_apps": list_apps,
    "run_applescript": run_applescript,
    "system_status": system_status,
    "set_volume": set_volume,
    "notify": notify,
}


def execute(name: str, args: dict, describe_image: Callable[[bytes], str] | None = None) -> ToolResult:
    """同步执行工具（调用方放到线程里跑）。screenshot 需要 describe_image 回调（视觉模型）。"""
    try:
        if name == "screenshot":
            png = take_screenshot()
            if png is None:
                return ToolResult("截图失败：当前不是 Mac，或没有“屏幕录制”权限")
            text = "已截图并发给用户。"
            if args.get("describe") and describe_image:
                text += "\n屏幕内容：" + describe_image(png)
            return ToolResult(text, image_png=png)
        fn = EXECUTORS.get(name)
        if fn is None:
            return ToolResult(f"未知工具 {name}")
        return fn(**args)
    except TypeError as e:
        return ToolResult(f"参数错误：{e}")
    except Exception as e:  # 工具出错不能让 bot 崩溃
        return ToolResult(f"执行出错：{e}")


def png_data_url(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode()
