"""@ubuntu 的虚拟桌面：Xvfb + openbox + Chrome，经 unix socket 接受固定的几种操作（见 deploy/ubuntu.md）。

由 synneu-bot-desktop.service 以单独的系统用户运行：网页内容不可信，所以它和 bot 分开，读不到 bot 的对话记录和密钥。
要不要用户确认由 bot 那一侧（tools/desktop.py）判断，这里只负责执行。
协议：每个连接发一行 JSON {"op": 操作, ...参数}，回一行 JSON {"ok": 结果} 或 {"error": 说明}。
{"op": "stream"} 例外：之后一直发画面，直到对方断开，格式见 stream()。
"""

from __future__ import annotations

import asyncio
import base64
import configparser
import inspect
import json
import logging
import os
import re
import shlex
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote_plus

import mss
import mss.tools
from playwright.async_api import Error as PlaywrightError, Page, async_playwright

log = logging.getLogger("bot.desktop")
DISPLAY = os.environ.get("DESKTOP_DISPLAY", ":77")
W, H = 1280, 800
SOCKET = Path(os.environ.get("DESKTOP_SOCKET", "/run/synneu-desktop/sock"))
HOME = Path.home()
CHROME = "/opt/google/chrome/chrome"
SEARCH = "https://duckduckgo.com/?q="  # Google 会要求验证，Bing 给自动化浏览器的结果和搜索词无关
APP_DIRS = [Path("/usr/share/applications"), Path("/usr/local/share/applications")]
OP_TIMEOUT = 60
A11Y = str(Path(__file__).with_name("a11y.py"))
ui_refs: dict[int, tuple[str, str]] = {}  # 编号 → (位置, 名称)

# 列出页面上看得见的可操作元素并编号。编号只增不减：页面变了以后，旧编号不会指到别的元素
SNAPSHOT_JS = """(start) => {
  const sel = 'a[href],button,input:not([type=hidden]),textarea,select,summary,[contenteditable=true],' +
    '[role=button],[role=link],[role=tab],[role=menuitem],[role=checkbox],[role=option],[role=combobox]';
  let n = start; const out = [];
  document.querySelectorAll('[data-synneu-ref]').forEach(e => e.removeAttribute('data-synneu-ref'));
  for (const e of document.querySelectorAll(sel)) {
    if (out.length >= 60) break;
    const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    if (r.width < 2 || r.height < 2 || s.visibility === 'hidden' || s.display === 'none' ||
        s.pointerEvents === 'none' || e.closest('[aria-hidden=true]')) continue;
    const label = (e.getAttribute('aria-label') || e.innerText || e.placeholder || e.title || (e.labels && e.labels[0] && e.labels[0].innerText) ||
      (e.type === 'submit' ? e.value : '') || e.name || e.alt || '')
      .trim().replace(/\\s+/g, ' ').slice(0, 60);
    const toggle = /^(checkbox|radio)$/.test(e.type || '');
    const input = !toggle && !/^(submit|button|reset|image|file)$/.test(e.type || '') &&
      (/^(INPUT|TEXTAREA|SELECT)$/.test(e.tagName) || e.isContentEditable);
    if (!label && !input || input && s.opacity === '0') continue;
    n += 1; e.setAttribute('data-synneu-ref', n);
    out.push({ref: n, kind: input ? '输入框' : toggle ? '选项' : e.tagName === 'A' ? '链接' : '按钮', label});
  }
  return out;
}"""


class Failed(Exception):
    """可以直接告诉用户的失败原因。"""


async def sh(*argv: str) -> str:
    p = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await p.communicate()
    if p.returncode:
        raise Failed((err or out).decode(errors="replace").strip()[:300] or f"{argv[0]} 失败")
    return out.decode(errors="replace").strip()


class Browser:
    def __init__(self) -> None:
        self.pw = self.ctx = None
        self.page: Page | None = None
        self.ref = 0

    async def ensure(self) -> Page:
        if self.ctx is None:
            self.pw = self.pw or await async_playwright().start()
            ctx = await self.pw.chromium.launch_persistent_context(
                str(HOME / "chrome"), executable_path=CHROME, headless=False, chromium_sandbox=True, no_viewport=True,
                locale="zh-CN", accept_downloads=True, downloads_path=str(HOME / "downloads"),
                args=[f"--window-size={W},{H}", "--window-position=0,0", "--no-first-run", "--hide-crash-restore-bubble", "--disable-gpu"])
            ctx.set_default_timeout(15000)
            ctx.on("close", lambda *_: self._closed())
            ctx.on("page", self._opened)
            self.ctx = ctx
            self.page = ctx.pages[0] if ctx.pages else None
        if self.page is None or self.page.is_closed():
            self.page = self.ctx.pages[-1] if self.ctx.pages else await self.ctx.new_page()
        return self.page

    def _closed(self) -> None:
        self.ctx = self.page = None

    def _opened(self, page: Page) -> None:  # 点链接打开的新标签页成为当前页
        self.page = page

    async def snapshot(self) -> dict:
        page = await self.ensure()
        try:
            await page.wait_for_load_state("networkidle", timeout=4000)
        except PlaywrightError:
            pass  # 一直有请求的页面：按当前内容读
        els = await page.evaluate(SNAPSHOT_JS, self.ref)
        self.ref = max([self.ref, *(e["ref"] for e in els)])
        text = await page.evaluate("document.body ? document.body.innerText : ''")
        return {"url": page.url, "title": await page.title(), "elements": els,
                "text": re.sub(r"\n\s*\n+", "\n", text).strip()[:20000]}

    async def element(self, ref: int):
        page = await self.ensure()
        loc = page.locator(f'[data-synneu-ref="{int(ref)}"]')
        if await loc.count() != 1:
            raise Failed(f"页面上已经没有编号 {ref} 的元素，请重新读取页面")
        return loc

    async def close(self) -> None:
        if self.ctx:
            await self.ctx.close()
        if self.pw:
            await self.pw.stop()


browser = Browser()


# ── 浏览器 ───────────────────────────────────────────────────────────

async def op_browse(url: str) -> dict:
    url = url.strip()
    if re.match(r"^[a-z][a-z0-9+.-]*:", url, re.I) and not re.match(r"^[\w.-]+:\d+(/|$)", url):
        if not re.match(r"^https?://", url, re.I):
            raise Failed("只能打开 http / https 网址")
    elif re.match(r"^[\w-]+(\.[\w-]+)+(:\d+)?([/?#]\S*)?$", url):
        url = "https://" + url
    else:
        url = SEARCH + quote_plus(url)
    page = await browser.ensure()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
    except PlaywrightError as e:
        raise Failed(f"打不开 {url}：{e.message.splitlines()[0]}")
    await page.bring_to_front()
    return await browser.snapshot()


async def op_read() -> dict:
    return await browser.snapshot()


async def op_click(ref: int) -> dict:
    await (await browser.element(ref)).click()
    await asyncio.sleep(1)
    return await browser.snapshot()


async def op_fill(ref: int, text: str, submit: bool = False) -> dict:
    loc = await browser.element(ref)
    if await loc.evaluate("e => e.tagName") == "SELECT":
        await loc.select_option(label=text)
    else:
        await loc.fill(text)
    if submit:
        await loc.press("Enter")
        await asyncio.sleep(1.5)
    return await browser.snapshot()


# ── 应用、窗口、屏幕 ───────────────────────────────────────────────────

def apps() -> dict[str, tuple[str, list[str]]]:
    """可以打开的图形应用：小写名称 → (显示名, 命令)。snap 应用和需要终端的除外（在这个用户下运行不了）。"""
    out = {}
    for f in sorted(p for d in APP_DIRS for p in d.glob("*.desktop")):
        c = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            c.read(f, encoding="utf-8")
            e = c["Desktop Entry"]
        except (configparser.Error, KeyError, UnicodeDecodeError):
            continue
        cmd = [a for a in shlex.split(e.get("Exec", "")) if not re.fullmatch(r"%\w", a)]
        if not cmd or e.get("Type") != "Application" or "snap" in cmd[0] or cmd[0] == "gnome-control-center" or \
                "true" in (e.get("NoDisplay", "").lower(), e.get("Terminal", "").lower(), e.get("Hidden", "").lower()):
            continue
        for key in {e.get("Name", f.stem), e.get("Name[zh_CN]", ""), f.stem.split(".")[-1]} - {""}:
            out.setdefault(key.lower(), (e.get("Name", f.stem), cmd))
    return out


async def windows() -> list[tuple[str, str]]:
    try:
        ids = (await sh("xdotool", "search", "--onlyvisible", "--name", ".+")).split()
    except Failed:
        return []  # 没有匹配的窗口时 xdotool 返回 1
    out = []
    for i in ids:
        try:
            await sh("xdotool", "get_desktop_for_window", i)  # 没有桌面编号的是窗口管理器自己的窗口
            out.append((i, await sh("xdotool", "getwindowname", i)))
        except Failed:
            continue
    return out


async def op_status() -> dict:
    return {"windows": [n for _, n in await windows()], "apps": sorted({n for n, _ in apps().values()})}


async def op_launch(name: str) -> str:
    table = apps()
    key = name.strip().lower()
    hit = table.get(key) or next((v for k, v in table.items() if key and key in k), None)
    if not hit:
        raise Failed(f"没有找到应用“{name}”。可以打开：{'、'.join(sorted({n for n, _ in table.values()}))}")
    if "chrome" in hit[1][0]:
        await (await browser.ensure()).bring_to_front()
        return hit[0]
    now = await windows()
    if same := [i for i, n in now if n.lower() == hit[0].lower()]:  # 已经打开：切换过去，不再开一个
        await sh("xdotool", "windowactivate", "--sync", same[-1])
        return hit[0]
    before = {i for i, _ in now}
    p = await asyncio.create_subprocess_exec(*hit[1], cwd=HOME, stdin=asyncio.subprocess.DEVNULL, start_new_session=True)
    for _ in range(30):
        await asyncio.sleep(0.5)
        if new := [i for i, _ in await windows() if i not in before]:
            await sh("xdotool", "windowactivate", new[-1])
            return hit[0]
        if p.returncode:
            raise Failed(f"{hit[0]} 启动失败（退出码 {p.returncode}）")
    raise Failed(f"{hit[0]} 已启动，但 15 秒内没有出现窗口")


async def op_close(name: str) -> str:
    hits = [(i, n) for i, n in await windows() if name.strip().lower() in n.lower() or n.lower() in name.lower()]
    if len({n for _, n in hits}) != 1:  # 标题完全相同的几个窗口：关最上面的一个
        raise Failed(f"有 {len(hits)} 个窗口的标题包含“{name}”。现在的窗口：{'、'.join(n for _, n in await windows()) or '无'}")
    await sh("xdotool", "windowactivate", "--sync", hits[-1][0], "key", "alt+F4")
    return hits[-1][1]


def _shot() -> bytes:
    with mss.MSS(display=DISPLAY) as s:
        img = s.grab(s.monitors[0])
        return mss.tools.to_png(img.rgb, img.size)


async def op_shot() -> str:
    return base64.b64encode(await asyncio.to_thread(_shot)).decode()


FPS = 12


async def stream(w: asyncio.StreamWriter) -> None:
    """通话中看屏幕：先发一行 JSON {"ok": {"width", "height"}}，再不断发 4 字节长度 + 一帧 BGRA（带鼠标指针）。

    画面没变时每秒发一个长度 0，表示还活着。不占用 lock：操作进行时画面也要更新。
    """
    # X 连接只能在创建它的线程里用
    with ThreadPoolExecutor(1) as pool:
        run = asyncio.get_running_loop().run_in_executor
        screen = await run(pool, lambda: mss.MSS(display=DISPLAY, with_cursor=True))
        try:
            w.write(json.dumps({"ok": {"width": W, "height": H}}).encode() + b"\n")
            last, sent = b"", 0.0
            while not w.is_closing():
                t = time.monotonic()
                data = await run(pool, lambda: bytes(screen.grab(screen.monitors[0]).raw))
                if data != last:
                    w.write(len(data).to_bytes(4, "big") + data)
                    last, sent = data, t
                elif t - sent >= 1:
                    w.write(bytes(4))
                    sent = t
                await w.drain()
                await asyncio.sleep(max(0.0, 1 / FPS - (time.monotonic() - t)))
        finally:
            await run(pool, screen.close)


async def op_mouse(do: str, x: float, y: float, button: str = "left", count: int = 1, x2: float = 0, y2: float = 0,
                   dx: int = 0, dy: int = 0) -> str:
    """坐标按 0–1 归一化。"""
    def at(fx: float, fy: float) -> list[str]:
        return ["mousemove", str(min(max(int(fx * W), 0), W - 1)), str(min(max(int(fy * H), 0), H - 1))]
    await sh("xdotool", *at(x, y))
    if do == "click":
        await sh("xdotool", "click", "--repeat", str(int(count)), "--delay", "80", {"left": "1", "middle": "2", "right": "3"}[button])
    elif do == "drag":
        await sh("xdotool", "mousedown", "1")
        try:
            for i in range(1, 21):
                await sh("xdotool", *at(x + (x2 - x) * i / 20, y + (y2 - y) * i / 20))
                await asyncio.sleep(0.02)
        finally:
            await sh("xdotool", "mouseup", "1")
    elif do == "scroll":
        for n, plus, minus in ((int(dy), "4", "5"), (int(dx), "7", "6")):
            if n:
                await sh("xdotool", "click", "--repeat", str(min(abs(n), 30)), "--delay", "20", plus if n > 0 else minus)
    elif do != "move":
        raise Failed("未知的鼠标操作")
    return "ok"


async def ui() -> dict:
    """当前窗口的按钮、输入框等，带编号（经无障碍接口，见 a11y.py）。"""
    r = json.loads(await sh("/usr/bin/python3", A11Y, "list"))
    start = max(ui_refs, default=0)  # 编号只增不减，旧编号失效
    ui_refs.clear()
    for n, e in enumerate(r["elements"], start + 1):
        ui_refs[n] = (e.pop("path"), e["label"])
        e["ref"] = n
    return r


async def op_ui() -> dict:
    return await ui()


async def op_press(ref: int) -> dict:
    if ref not in ui_refs:
        raise Failed(f"没有编号 {ref} 的元素，请重新读取窗口")
    await sh("/usr/bin/python3", A11Y, "click", *ui_refs[ref])
    await asyncio.sleep(0.7)
    return await ui()


async def op_text(text: str) -> str:
    await sh("xdotool", "type", "--delay", "20", "--", text)
    return "ok"


async def op_key(key: str) -> str:
    if not re.fullmatch(r"\w+(\+\w+)*", key):
        raise Failed("按键格式不对，例如 Return、ctrl+s、alt+F4")
    await sh("xdotool", "key", "--", key)
    await asyncio.sleep(0.5)
    return "ok"


OPS = {k[3:]: v for k, v in list(globals().items()) if k.startswith("op_") and inspect.iscoroutinefunction(v)}
lock = asyncio.Lock()


async def dispatch(req: dict) -> dict:
    fn = OPS.get(req.pop("op", None))
    if not fn:
        return {"error": "未知操作"}
    try:
        async with asyncio.timeout(OP_TIMEOUT), lock:  # 文字和通话共用一个桌面：一次做一件事
            return {"ok": await fn(**req)}
    except Failed as e:
        return {"error": str(e)}
    except TimeoutError:
        return {"error": f"超过 {OP_TIMEOUT} 秒没有完成"}
    except (PlaywrightError, TypeError, ValueError, KeyError, OSError) as e:
        log.warning("%s failed: %s", fn.__name__, e)
        return {"error": str(e).splitlines()[0][:300]}


async def serve(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    try:
        req = json.loads(await asyncio.wait_for(r.readline(), 10))
        if req.get("op") == "stream":
            await stream(w)
            return
        res = await dispatch(req)
        w.write(json.dumps(res, ensure_ascii=False).encode() + b"\n")
        await w.drain()
    except (ValueError, OSError, asyncio.TimeoutError) as e:
        log.warning("bad request: %s", e)
    finally:
        w.close()


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    os.environ["DISPLAY"] = DISPLAY
    os.environ.pop("WAYLAND_DISPLAY", None)
    # 不监听 TCP 和抽象 socket：只有本服务（PrivateTmp）能连上这个屏幕
    xvfb = await asyncio.create_subprocess_exec(
        "Xvfb", DISPLAY, "-screen", "0", f"{W}x{H}x24", "-nolisten", "tcp", "-nolisten", "local", "-noreset")
    for _ in range(50):
        await asyncio.sleep(0.2)
        try:
            await sh("xdotool", "getdisplaygeometry")
            break
        except Failed:
            if xvfb.returncode is not None:
                sys.exit("Xvfb 启动失败")
    else:
        sys.exit("Xvfb 没有就绪")
    wm = await asyncio.create_subprocess_exec("openbox")
    SOCKET.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(serve, SOCKET)
    SOCKET.chmod(0o660)
    log.info("desktop ready: %s %dx%d, %s", DISPLAY, W, H, SOCKET)
    try:
        # 屏幕或窗口管理器退出就整个重来（systemd 会重启本服务）
        await asyncio.wait([asyncio.create_task(xvfb.wait()), asyncio.create_task(wm.wait())], return_when=asyncio.FIRST_COMPLETED)
        sys.exit("Xvfb 或 openbox 退出了")
    finally:
        server.close()
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
