"""macOS 工具：终端、应用、AppleScript、截图、鼠标、系统状态、音量、通知。"""

from __future__ import annotations

import io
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

from PIL import Image

from core import gateway
from core.settings import STATE_DIR, WORK_DIR
from policy import shell as shell_policy
from tools import cells, finalcut, looks, numbers, pointer, verify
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


@tool("在用户的 Mac 终端（zsh）里执行一条命令，返回输出。用于查看文件、系统信息、运行脚本等。有副作用的命令会先请用户确认。", screen=lambda a: shell_policy.touches_screen(str(a.get("command", ""))),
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


def running() -> dict[str, str]:
    """开着的应用（程序坞里会显示的那种）：名称 → 路径。后台程序不算。

    不用 NSWorkspace.runningApplications：没有主循环的进程里它不会更新。"""
    from AppKit import NSRunningApplication
    out = {}
    for line in _run(["ps", "-axo", "pid=,comm="])[1].splitlines():
        pid, _, comm = line.strip().partition(" ")
        if ".app/Contents/MacOS/" in comm and (a := NSRunningApplication.runningApplicationWithProcessIdentifier_(int(pid))) and a.activationPolicy() == 0 and a.bundleURL():
            out[a.localizedName()] = a.bundleURL().path()
    return out


FINDER = "/System/Library/CoreServices/Finder.app"


def _which(name: str, apps: dict[str, str]) -> str | None:
    """用户说的是哪个开着的应用（路径）。不管空格和大小写；中文名、英文文件名都认，说一部分时必须只有一个对得上。"""
    key = lambda t: re.sub(r"\s", "", t).lower()
    names = {n: {key(n), key(os.path.basename(p)[:-4])} for n, p in apps.items()}
    want = key(name)
    hits = [n for n, ks in names.items() if want in ks] or [n for n, ks in names.items() if want and any(want in k or k in want for k in ks)]
    return apps[hits[0]] if len(hits) == 1 else None


def _front(path: str) -> bool:
    """把开着的应用切到最前面，并确认真的在最前面。"""
    _run(["open", path])
    for _ in range(8):
        time.sleep(.4)
        asn = _run(["lsappinfo", "front"])[1].strip()
        if f'"{path}"' in _run(["lsappinfo", "info", "-only", "bundlepath", asn])[1]:
            return True
    return False


@tool("列出 Mac 上现在开着的应用（准确名称、有几个窗口）。要关闭应用、或想知道开着什么时先调用它，不要看截图猜。")
def open_apps() -> ToolResult:
    if r := _mac_only():
        return r
    wins = [w[1] for w in _windows()]
    lines = [f"{n}\t{wins.count(p)} 个窗口" + ("（系统自带，不能退出，只能关窗口）" if p == FINDER else "") for n, p in running().items() if p != FINDER or p in wins]
    return ToolResult("开着的应用：\n" + "\n".join(lines) if lines else "没有开着的应用，桌面上也没有访达窗口。")


@tool("打开（或切换到）Mac 上的应用，例如 Safari、Music、Terminal、Visual Studio Code。", screen=True, show=lambda a: f"打开应用：{a.get('name', '')}",
      name={"type": "string", "description": "应用名称（英文名）"})
def open_app(name: str) -> ToolResult:
    if r := _mac_only():
        return r
    _ensure_display()
    path = _which(name, running()) if name.strip() else None        # 已经开着的用中文名也能切过去（open -a 不认“终端”）
    code, out = _run(["open", path] if path else ["open", "-a", name])
    if code and name.strip() and len(apps := [a for a in os.listdir("/Applications") if a.lower().startswith(name.strip().lower()) and a.endswith(".app")]) == 1:
        code, out = _run(["open", "-a", f"/Applications/{apps[0]}"])      # 例如“Final Cut Pro”实际叫“Final Cut Pro Creator Studio”
    if code == 0:
        _keep_on_target()
    return ToolResult("已打开 " + name if code == 0 else f"打开失败：{_clip(out)}")


@tool("退出 Mac 上正在运行的应用。先用鼠标点它的关闭按钮，不行才用这个。", screen=True, risk=CONFIRM, show=lambda a: f"退出应用：{a.get('name', '')}",
      name={"type": "string"})
def quit_app(name: str) -> ToolResult:
    code, out = _osascript(f'tell application "{name}" to quit')
    return ToolResult("已退出 " + name if code == 0 else f"退出失败：{_clip(out)}")


@tool("用默认浏览器打开网址。", screen=True, show=lambda a: f"打开网址：{a.get('url', '')}", url={"type": "string"})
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


@tool("执行一段 AppleScript，用于控制应用（如让 Music 播放、在 Safari 里操作、用 System Events 输入文字或按键）。点击界面用 mouse_click，不行才用这个。会先请用户确认。", screen=True,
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


def _clipboard(text: str | None = None, html: str = "") -> str:
    """读剪贴板里的文字；给了 text 就写入，html 是同样内容的表格格式。"""
    from AppKit import NSPasteboard
    board = NSPasteboard.generalPasteboard()
    if text is None:
        return board.stringForType_("public.utf8-plain-text") or ""
    board.clearContents()
    if html:
        board.setString_forType_(html, "public.html")
    board.setString_forType_(text, "public.utf8-plain-text")
    return text


def _in_numbers(target: str) -> bool:
    """说的是 Numbers，或者没说是哪个应用、最前面的窗口就是 Numbers。"""
    if "numbers" in target.lower():
        return True
    wins = _windows()
    return bool(wins) and any(n.startswith("numbers") for n in wins[0][0])


def _numbers(target: str, do) -> ToolResult | None:
    """直接读写 Numbers（tools/numbers.py），完成后截图给用户看。不是 Numbers、没有权限时返回 None，改用鼠标。"""
    if not IS_MAC or not _in_numbers(target):
        return None
    with pointer._lock:
        try:
            _ensure_display()
            _find("numbers")                 # 切到最前面，用户能看到变化
            text = do()
        except numbers.Unavailable as e:
            log.warning("改用鼠标操作 Numbers：%s", e)
            return None
        except numbers.Failed as e:
            text = f"没有完成：{e}"
        time.sleep(.4)
        return ToolResult(text, image_png=take_screenshot())


@tool("读出 Numbers 表格现在的内容和公式。回答表格里的问题、说出计算结果之前都要先调用它，不要凭记忆回答：用户可能刚改过。", optional=("table",),
      table={"type": "string", "description": "表格名称，例如“表格 1”。只有一个表格时不写"})
def read_table(table: str = "") -> ToolResult:
    if r := _mac_only():
        return r
    with pointer._lock:
        try:
            return ToolResult(_clip(numbers.read(table)))
        except (numbers.Unavailable, numbers.Failed) as e:
            return ToolResult(f"没有读到：{e}。可以用 screenshot(describe=true) 看画面。")


@tool("输入文字：先点 target（输入框、单元格），再把文字粘贴进去。打字都用它。表格可以一次填一整片：列之间用制表符，行之间换行，"
      "target 写左上角的单元格，公式以 = 开头。不要用来输入密码。", risk=CONFIRM, optional=("target",),
      show=lambda a: f"在“{a.get('target') or '当前位置'}”输入：\n{str(a.get('text', ''))[:300]}",
      text={"type": "string", "description": "要输入的内容"},
      target={"type": "string", "description": "输入到哪里，例如“Numbers 的 A1 单元格”。已经选中了就不写"})
def type_text(text: str, target: str = "") -> ToolResult:
    if r := _mac_only():
        return r
    if not text:
        return ToolResult("没有输入：text 是空的")
    # 模型有时写成反斜杠加字母 t、n，不是真的制表符和换行
    if "\t" not in text and "\n" not in text:
        text = text.replace("\\t", "\t").replace("\\n", "\n")
    at = looks.cell(target)
    if at and (r := _numbers(target, lambda: numbers.write(cells.number(at[0]), int(at[1]), text))):
        return r
    html = cells.paste_html(text, *at) if at and ("\t" in text or "\n" in text) else ""
    old = _clipboard()
    try:
        return pointer.paste(target, lambda: _clipboard(text, html), item="粘贴并匹配样式" if html else "粘贴", done=f"已输入“{text[:60]}”" + (f"到“{target}”" if target else ""))
    finally:
        if old:
            _clipboard(old)               # 还原用户剪贴板里的文字


def _finalcut_ready(wait: float = 45) -> bool:
    """等主窗口出现。刚启动、还在读资源库时就导入项目，Final Cut 会崩溃。"""
    main = lambda: any("Final Cut Pro" in os.path.basename(path) and b[2] > 700 and b[3] > 400 for _, path, b in _windows())
    if main():
        return True
    end = time.monotonic() + wait
    while time.monotonic() < end:
        time.sleep(1)
        if main():
            time.sleep(6)                              # 窗口出来后还在读上次的项目
            return main()
    return False


def _later(img: Image.Image) -> bool:
    """Final Cut 重启后会弹出“接收通知”的窗口，挡住一切操作。只有读出来确实是“以后”才点。"""
    if p := pointer.locate(img, "屏幕中央弹窗里的“以后”按钮"):
        for dy in (0, .02, -.02):       # 常常定位到“继续”和“以后”之间的空隙
            if verify.line(img, p[0], p[1] + dy).strip(" 。“”") == "以后":
                pointer.backend.click(p[0], p[1] + dy, "left", 1)
                time.sleep(1.5)
                return True
    return False


def _timeline_title(img: Image.Image) -> str:
    """时间线正上方写的项目名称。只看那一条：上面预览窗口也写着名称，但那只是浏览器里选中的项目。"""
    w, h = img.size
    c = img.crop((int(w * .38), int(h * .5), int(w * .62), int(h * .525)))
    title = gateway.ask_image_sync(pointer._png(c.resize((c.width * 3, c.height * 3), Image.LANCZOS)),
                                   "照原样写出图片里的文字（项目名称和时长）。只输出文字；没有文字就输出“无”。", temperature=0)
    return re.sub(r"\s+[\d:;]{4,}\s*$", "", title).strip()


def _open_project(name: str, img: Image.Image) -> tuple[bool, Image.Image]:
    """双击刚导入的项目。导入后会选中它的事件，里面只有这一个项目，缩略图总在搜索框左端的下面；按名称找会点到左边栏的同名事件。"""
    try:
        for _ in range(3):
            if p := pointer.locate(img, "Final Cut Pro 浏览器顶部搜索框左端的放大镜图标"):
                pointer.backend.click(p[0] + .025, p[1] + .08, "left", 2)
                time.sleep(2.5)
                img = pointer.shot()
            title = _timeline_title(img)
            log.info("timeline title: %s", title)
            if "".join(title.split()) == "".join(name.split()):
                return True, img
            if _later(img):
                img = pointer.shot()
    except Exception as e:
        log.warning("open project: %s", e)
    return False, img


@tool("列出文件夹里的视频、音频、图片和各自的时长。做视频之前先调用它，拿到准确的文件名。", optional=("folder",),
      folder={"type": "string", "description": "文件夹，不写就是用户的“影片”文件夹；也可以写其中的子文件夹名"})
def list_media(folder: str = "") -> ToolResult:
    if r := _mac_only():
        return r
    try:
        return ToolResult(_clip(finalcut.listing(folder)))
    except (finalcut.Bad, OSError) as e:
        return ToolResult(f"没有列出：{e}")


@tool("找最近一天的新闻视频（YouTube）和报道，返回标题、来源、时间、简介、网址。做新闻简报时先调用它。", optional=("language", "source"),
      topic={"type": "string", "description": "主题，用新闻的语言写，例如英文财经写 business news"},
      language={"type": "string", "description": "视频里说话的语言，不是字幕的语言。默认 en；中文 zh，日语 ja，法语 fr，俄语 ru，德语 de，希腊语 el"},
      source={"type": "string", "description": "用户说用 TikTok 时写 tiktok；用户说出了 TikTok 账号才写 @账号，不要自己猜；没有合适的频道时写 #关键词，在 TikTok 上按关键词找，例如 #météo #météofrance。不写是 YouTube 和新闻网站。用户指定了网站就不能换成别的"})
def find_news(topic: str, language: str = "en", source: str = "") -> ToolResult:
    from tools import news
    try:
        return ToolResult(_clip(news.find(topic, language, source)))
    except news.Bad as e:
        return ToolResult(f"没有找到：{e}")


@tool("在浏览器里打开一条新闻，取一份素材：页面上有视频就等广告过去再录一段（带声音），没有视频就截图。返回文件名（直接写进 make_video 的 clips）和里面说的原话（用来写字幕）。一次只取一条，约半分钟到一分钟。",
      optional=("seconds", "start", "sound", "language"), show=lambda a: f"录制或截图：{a.get('name', '')} {a.get('url', '')}",
      url={"type": "string", "description": "网址，照抄 find_news 的结果，或用户指定的；已经在浏览器里打开了就写 当前页面"}, name={"type": "string", "description": "简短的文件名，例如 cnbc-market-open"},
      seconds={"type": "integer", "description": "录几秒，3–20，默认 8"}, start={"type": "integer", "description": "先放几秒再录，用来跳过片头，0–30"},
      sound={"type": "boolean", "description": "默认 true 连声音一起录；false 只录画面"},
      language={"type": "string", "description": "用户要的新闻语言，写代码，例如 zh、ja、fr。原声不是这种语言就不要"})
def capture_news(url: str, name: str, seconds: int = 8, start: int = 0, sound: bool = True, language: str = "") -> ToolResult:
    from tools import news
    if r := _mac_only():
        return r
    with pointer._lock:
        try:
            return ToolResult(news.capture(url, name, seconds, start, sound is not False, language))
        except (news.Bad, finalcut.Bad, OSError, RuntimeError) as e:
            why = e
            if not (news.OPENED or isinstance(e, news.Stuck)):
                return ToolResult(f"没有取到素材：{e}")
    pointer.menu(["文件", "关闭标签页"], "已关闭")
    return ToolResult(f"没有取到素材：{why}")


@tool("用 Final Cut Pro 做一个视频项目：一次写好片段、字幕、转场、配乐，自动排好时间线。做完会在时间线里打开。每次都新建一个项目，不改原文件；要改内容就写全所有参数再调用一次。",
      risk=CONFIRM, optional=("titles", "subtitles", "transition", "music"),
      show=lambda a: f"在 Final Cut Pro 里新建项目“{a.get('name', '')}”，片段：\n{str(a.get('clips', ''))[:300]}",
      name={"type": "string", "description": "项目名称"},
      clips={"type": "string", "description": "按顺序，每行一个：文件 | 从第几秒 | 到第几秒。用整段就只写文件；写文件夹表示里面全部。照片写：文件 | 显示几秒"},
      titles={"type": "string", "description": "字幕，每行一条：从第几秒 | 显示几秒 | 文字。放在画面底部就在最后加 | 下方，放在顶部加 | 上方"},
      subtitles={"type": "string", "description": "字幕的语言代码，用户要什么就写什么，例如 zh 或 ja；双字幕写两种，例如 zh,ja。做新闻简报必须写，会逐行检查"},
      transition={"type": "boolean", "description": "片段之间要不要 1 秒的淡入淡出转场"},
      music={"type": "string", "description": "配乐的音频文件"})
def make_video(name: str, clips: str, titles: str = "", transition: bool = False, music: str = "", subtitles: str = "") -> ToolResult:
    if r := _mac_only():
        return r
    if not finalcut.installed():
        return ToolResult("没有做：这台 Mac 没有安装 Final Cut Pro")
    from tools import news
    try:
        news.check_clips(name, clips)
        langs = finalcut.subtitle_languages(subtitles, name, titles, clips)
        name = finalcut.unused(name)
        xml, what = finalcut.build(name, clips, titles, transition, music, langs=langs)
        path = finalcut.save(name, xml)
    except (finalcut.Bad, news.Bad, OSError) as e:
        return ToolResult(f"没有做：{e}")
    if err := finalcut.check(path):
        log.error("fcpxml %s: %s", path, err)
        return ToolResult(f"没有做：生成的项目文件有错误：{err}")
    with pointer._lock:
        _ensure_display()
        _run(["open", "-a", finalcut.APP])
        if not _finalcut_ready():
            return ToolResult("没有做：Final Cut Pro 没有正常打开。用 screenshot(describe=true) 看看是不是有对话框。", image_png=pointer._png(pointer.shot()))
        before = pointer.shot()
        code, out = _run(["open", "-a", finalcut.APP, str(path)])
        if code:
            return ToolResult(f"没有做：打不开 Final Cut Pro：{_clip(out)}")
        after = verify.settled(before, pointer.shot, wait=2)
        opened, now = _open_project(name, after)       # 以时间线上的名称为准：能打开就是导入了
        if opened:
            seen, after = f"看画面确认：已导入，并在时间线里打开了“{name}”。", now
        else:
            ok, seen = verify.effect(before, after, f"把项目“{name}”导入 Final Cut Pro，浏览器里应该出现这个项目，没有报错的对话框")
            after = now
            if ok:
                seen = "看画面确认：项目已经导入，但还没有在时间线里打开。请用 mouse_click 双击“Final Cut Pro 搜索框下面第一个项目的缩略图”，不要再做一遍。"
        return ToolResult(f"项目“{name}”的内容：{what}\n{seen}", image_png=pointer._png(after))


MENUS = {"文件", "编辑", "显示", "视图", "窗口", "前往", "格式", "插入", "工具", "帮助", "历史记录", "书签", "Shell"}


@tool("点屏幕最上方菜单栏里的菜单，可以一次走完几级，例如 path 写“插入 > 图表 > 二维柱形图”“文件 > 保存…”。比点工具栏的小图标可靠，优先用它。"
      "前面可以写上应用的名称，会先把它切到最前面：“日历 > 退出”退出日历，“访达 > 文件 > 关闭窗口”。",
      risk=CONFIRM, show=lambda a: f"点菜单“{a.get('path', '')}”",
      path={"type": "string", "description": "各级菜单的文字，用 > 隔开，写画面上的原文；退出应用写“应用名称 > 退出”"})
def menu_click(path: str) -> ToolResult:
    items = [p.strip(" “”\"") for p in re.split(r"[>›→]", path) if p.strip(" “”\"")]
    if len(items) < 2:
        return ToolResult("没有点击：path 至少要两级，例如“文件 > 保存…”")
    if r := _mac_only():
        return r
    done, app = f"已点菜单“{' > '.join(items)}”", None
    if items[0] not in MENUS:
        _ensure_display()
        apps = running()
        if app := _which(items[0], apps):
            if not _front(app):
                return ToolResult(f"没有点击：“{items[0]}”没能切到最前面，可能有对话框挡着。用 screenshot(describe=true) 看看。")
            if len(items) > 2 and _which(items[1], {n: p for n, p in apps.items() if p == app}):
                del items[1]                       # “音乐 > 音乐 > 退出”：第二个是应用菜单自己的名称
            items = items[1:] if len(items) > 2 and items[1] in MENUS else [pointer.APP_MENU, *items[1:]]
        elif items[1].startswith("退出"):       # 不能去点最前面那个应用的菜单
            return ToolResult(f"没有点击：“{items[0]}”没有开着，或者名称对不上。开着的有：{'、'.join(apps)}")
    r = pointer.menu(items, done)
    if app and items[-1].startswith("退出") and r.text.startswith("已点"):      # 直接查，比看画面准
        r.text = f"{done}。" + ("应用已经退出。" if _gone(app) else
                                "应用还没有退出：多半有对话框挡着（欢迎页、要不要保存等）。用 screenshot(describe=true) 看看。"
                                "欢迎页、新功能介绍可以关掉再退出；要不要保存、要不要允许权限（位置、通知、麦克风、控制其他应用等），停下来问用户，不要自己选。不要重复点退出，也不要说已经完成。")
    if items[-1] in ("从头播放", "播放") and r.text.startswith("已点") and _moving():      # 播放时画面一直在变，看前后两张图容易误判成没有生效，再点一次就暂停了
        r.text = f"{done}。看画面确认：正在播放。播放这一步已经完成：不要再调用任何工具（再点会暂停），直接告诉用户结果。"
    return r


def _gone(path: str, wait: float = 4) -> bool:
    end = time.monotonic() + wait
    while path in running().values():
        if time.monotonic() > end:
            return False
        time.sleep(.5)
    return True


def _moving() -> bool:
    a = pointer.shot()
    time.sleep(1)
    return bool(verify.diff(a, pointer.shot()))


@tool("拖分隔线调整表格的列宽和行高（Numbers）。cells 写格子，可以几个，例如“A11 B9”；用户接着说“再宽一点”“再往下拖一些”时不写 cells，继续调整刚才的。"
      "right 是往右拖多少像素（变宽，负数变窄），down 是往下拖多少（变高，负数变矮）：“一点”用 20，“一些”用 40，“很多”用 100。"
      "内容很长时先把列拖宽 100–300，行高会跟着内容自动变。用户说“好了”就停，不要再调用。",
      risk=CONFIRM, optional=("cells", "right", "down"),
      show=lambda a: f"调整{a.get('cells') or '刚才的格子'}的大小：往右 {a.get('right') or 0}，往下 {a.get('down') or 0}",
      cells={"type": "string"}, right={"type": "integer"}, down={"type": "integer"})
def resize_cells(cells: str = "", right: int = 0, down: int = 0) -> ToolResult:
    right, down = (max(-600, min(600, int(v or 0))) for v in (right, down))
    if not (right or down):
        return ToolResult("没有调整：right、down 至少写一个")
    if r := _mac_only():
        return r
    if which := looks.cells_in(cells) or list(pointer._resizing):
        if r := _numbers("numbers", lambda: numbers.resize([(numbers.number(c), int(n)) for c, n in which], right, down)):
            pointer.last_resized(which)
            return r
    return pointer.resize_cells(cells, right, down)


@tool("精确滚动表格（Numbers）：rows 是向下几行（负数向上），cols 是向右几列（负数向左）。滚完目标行、列正好贴着表头。"
      "普通窗口用 mouse_scroll。", optional=("rows", "cols"),
      show=lambda a: f"滚动表格：向下 {a.get('rows') or 0} 行，向右 {a.get('cols') or 0} 列",
      rows={"type": "integer", "description": "向下滚动几行，负数向上"}, cols={"type": "integer", "description": "向右滚动几列，负数向左"})
def scroll_table(rows: int = 0, cols: int = 0) -> ToolResult:
    rows, cols = int(rows or 0), int(cols or 0)
    if not rows and not cols:
        return ToolResult("没有滚动：rows 和 cols 都是 0")
    return _mac_only() or pointer.scroll_table(rows, cols)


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


# 窗口左上角的三个按钮：很小，模型看截图容易点偏；知道是哪个窗口就能按颜色准确找到
CONTROLS = ((re.compile(r"关闭|红色|close", re.I), lambda r, g, b: r > 200 and g < 125 and b < 125),
            (re.compile(r"最小化|黄色|minimi[sz]e", re.I), lambda r, g, b: r > 200 and 150 < g < 215 and b < 110),
            (re.compile(r"最大化|全屏|缩放|绿色|zoom|maximi[sz]e", re.I), lambda r, g, b: r < 110 and g > 160 and b < 120))
NOT_WINDOW = re.compile(r"程序坞|dock|菜单栏|桌面|标签|弹窗|对话框|提示|广告|通知", re.I)
ALIASES = {"system settings": ("设置",), "safari": ("浏览器",), "google chrome": ("浏览器", "chrome"), "terminal": ("命令行",), "finder": ("文件夹窗口",)}


def _windows() -> list[tuple[set[str], str, tuple[float, ...]]]:
    """屏幕上的普通窗口，最前面的在最前：（应用的各种名称，应用路径，位置和大小）。不需要额外的权限。"""
    import Quartz
    from AppKit import NSRunningApplication
    out = []
    for w in Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements, 0) or []:
        b = w["kCGWindowBounds"]
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(w["kCGWindowOwnerPID"])
        if w["kCGWindowLayer"] != 0 or b["Width"] < 80 or b["Height"] < 60 or not app or not app.bundleURL():
            continue
        path = app.bundleURL().path()
        names = {n.lower() for n in (w.get("kCGWindowOwnerName"), app.localizedName(), os.path.basename(path)[:-4]) if n}
        out.append((names, path, (b["X"], b["Y"], b["Width"], b["Height"])))
    return out


def _button_at(img, bounds: tuple[float, ...], screen: list[float], is_color) -> tuple[float, float] | None:
    """在窗口左上角找指定颜色的圆按钮，返回归一化坐标。"""
    k = img.width / screen[2]
    left, top = int((bounds[0] - screen[0]) * k), int((bounds[1] - screen[1]) * k)
    pts = [(x, y) for y in range(max(top, 0), min(top + int(50 * k), img.height)) for x in range(max(left, 0), min(left + int(90 * k), img.width))
           if is_color(*img.getpixel((x, y))[:3])]
    # 鼠标停在上面时，黄色按钮里的“–”也是红色的：按左右间隔分开，取最大的一团
    groups: list[list[tuple[int, int]]] = []
    for p in sorted(pts):
        if not groups or p[0] - groups[-1][-1][0] > 2:
            groups.append([])
        groups[-1].append(p)
    pts = max(groups, key=len, default=[])
    if len(pts) < 40 * k * k:
        return None
    xs, ys = sorted(p[0] for p in pts), sorted(p[1] for p in pts)
    if xs[-1] - xs[0] > 20 * k or ys[-1] - ys[0] > 20 * k:   # 不是一个小圆点
        return None
    return (xs[0] + xs[-1] + 1) / 2 / img.width, (ys[0] + ys[-1] + 1) / 2 / img.height


def _find(target: str) -> tuple[float, float] | None:
    """目标里提到的应用被别的窗口挡住时，先把它切到最前面；要点的是窗口的关闭、最小化、全屏按钮时返回准确位置。"""
    t = target.lower()
    if not IS_MAC or NOT_WINDOW.search(t):
        return None
    wins = _windows()
    hit = next((w for w in wins if any(n in t for n in w[0])), None) or \
        next((w for w in wins if any(a in t for n in w[0] for a in ALIASES.get(n, ()))), None)
    if hit is None and wins and re.match(r"(当前|最前面的?|这个)?窗口", t):
        hit = wins[0]
    if hit is None:
        return None
    if hit is not wins[0]:
        _run(["open", "-a", hit[1]])
        time.sleep(1)
        hit = next((w for w in _windows() if w[1] == hit[1]), hit)
    is_color = next((c for words, c in CONTROLS if words.search(t)), None)
    if not is_color or not re.search(r"按钮|button|圆", t):
        return None
    from tools import display
    _, screen = display.current()
    return _button_at(Image.open(io.BytesIO(_pointer_capture())).convert("RGB"), hit[2], screen["bounds"], is_color) if screen else None


pointer.use(pointer.Backend(
    find=_find,
    capture=_pointer_capture,
    move=lambda x, y: _mouse(f"move {_at(x, y)}"),
    click=lambda x, y, button, count: _mouse(f"click {_at(x, y)} {('left', 'right', 'middle').index(button)} {count}"),
    drag=lambda x, y, x2, y2: _mouse(f"drag {_at(x, y)} {_at(x2, y2)}"),
    scroll=lambda x, y, dx, dy: _mouse(f"scroll {_at(x, y)} {dx} {dy}")))


def _table_window(img: Image.Image) -> Image.Image:
    """涂黑最前面的 Numbers 窗口以外的部分。"""
    from tools import display
    win = next((b for names, _, b in _windows() if any(n.startswith("numbers") for n in names) and b[2] > 500 and b[3] > 300), None)
    _, screen = display.current()
    if not win or not screen:
        return img
    left, top, w, h = screen["bounds"]
    k = img.width / w
    box = [round(v) for v in ((win[0] - left) * k, (win[1] - top) * k, (win[0] + win[2] - left) * k, (win[1] + win[3] - top) * k)]
    box = (max(box[0], 0), max(box[1], 0), min(box[2], img.width), min(box[3], img.height))
    if box[0] >= box[2] or box[1] >= box[3]:
        return img
    out = Image.new(img.mode, img.size)
    out.paste(img.crop(box), box[:2])
    return out


if IS_MAC:
    cells.window = _table_window
    pointer.direct_select = lambda a, b: _numbers("", lambda: numbers.select(a, b))
