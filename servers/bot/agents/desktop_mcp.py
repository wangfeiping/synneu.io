"""把鼠标和截图工具提供给 ZeroClaw（MCP，只监听本机，要带令牌）。

ZeroClaw 执行命令的沙箱不能截图和操作鼠标，所以由文字 bot 进程执行：它有“屏幕录制”权限，鼠标由 Synneu Mouse 操作。
确认由 ZeroClaw 发起（install-macos.sh 把点击和拖动写进 always_ask），经 bot 问用户；到这里的点击都已经确认过。
截图发到用户最近私聊的房间。
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import threading

import httpx
from aiohttp import web

import tools
from tools import news
from agents.notify import notify_room
from core.bot import mx
from core.settings import ALLOWED_USERS, CONFIRM_MODE

log = logging.getLogger("bot.mcp")
TOKEN = os.environ.get("DESKTOP_MCP_TOKEN", "")
PORT = int(os.environ.get("DESKTOP_MCP_PORT", "42618"))
NAMES = ("mouse_move", "mouse_click", "mouse_drag", "mouse_scroll", "screenshot", "open_app", "open_url", "type_text", "menu_click", "scroll_table", "resize_cells", "read_table",
         "list_media", "make_video", "open_apps", "find_news", "capture_news")
FIRST_MOVE = {"mouse_click": "必须先用 mouse_move 把鼠标移到同一个 target 上（用户会看到标出位置的截图），再调用它；系统会请用户确认。",
              "mouse_drag": "第一次调用只定位并截图给用户看，用同样的参数再调用一次才拖动；两次系统都会请用户确认。"}
if CONFIRM_MODE == "never":
    FIRST_MOVE = dict.fromkeys(FIRST_MOVE, "直接调用，不用先截图或移动鼠标：程序会自己找到位置并操作。")
_runner: web.AppRunner | None = None


def _list() -> list[dict]:
    out = []
    for n in NAMES:
        spec = tools.REGISTRY[n].spec
        out.append({"name": n, "description": spec["description"].split("直接调用")[0] + FIRST_MOVE.get(n, ""), "inputSchema": spec["parameters"]})
    return out


_running: dict[object, threading.Event] = {}       # 正在执行的调用：请求编号 → 要求停下


async def _call(name: str, args: dict, rid: object = None, gone=lambda: False) -> dict:
    if name not in NAMES:
        return {"content": [{"type": "text", "text": f"没有这个工具：{name}"}], "isError": True}
    stop = _running[rid] = threading.Event()
    news.STOP.set(stop)                  # to_thread 会带上当前的上下文
    try:
        job = asyncio.ensure_future(asyncio.to_thread(tools.execute, name, args, who=",".join(sorted(ALLOWED_USERS)), via="zeroclaw", approved=True))
        while not (await asyncio.wait({job}, timeout=0.5))[0]:
            if gone() and not stop.is_set():        # ZeroClaw 取消时直接断开连接，不发通知
                log.info("%s: caller is gone, stopping", name)
                stop.set()
        r = job.result()
    finally:
        _running.pop(rid, None)
    if r.image_png and (room := notify_room()):
        try:
            await mx.send_image(room, r.image_png)
        except httpx.HTTPError as e:
            log.warning("upload screenshot failed: %s", e)
            r.text += "（截图没有发送成功）"
    log.info("%s %s → %s", name, args, r.text[:200])
    return {"content": [{"type": "text", "text": r.text}]}


async def _handle(req: web.Request) -> web.Response:
    if not hmac.compare_digest(req.headers.get("Authorization", "").encode(), f"Bearer {TOKEN}".encode()):
        return web.Response(status=401)
    try:
        m = await req.json()
        method, rid, p = m["method"], m.get("id"), m.get("params") or {}
    except (ValueError, KeyError, TypeError, AttributeError):
        return web.Response(status=400)
    if rid is None:                      # 通知，不需要回答
        if method == "notifications/cancelled" and (ev := _running.get(p.get("requestId"))):
            log.info("cancelled: %s", p.get("requestId"))
            ev.set()
        return web.Response(status=202)
    if method == "initialize":
        result = {"protocolVersion": p.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                  "serverInfo": {"name": "synneu-desktop", "version": "1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": _list()}
    elif method == "tools/call":
        result = await _call(p.get("name", ""), p.get("arguments") or {}, rid, lambda: req.transport is None or req.transport.is_closing())
    else:
        return web.json_response({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}})
    return web.json_response({"jsonrpc": "2.0", "id": rid, "result": result})


async def start() -> None:
    global _runner
    if not TOKEN:
        log.warning("没有 DESKTOP_MCP_TOKEN：ZeroClaw 不能操作鼠标，重新运行 deploy/install-macos.sh 会自动生成")
        return
    app = web.Application()
    app.router.add_post("/mcp", _handle)
    _runner = web.AppRunner(app, access_log=None)
    await _runner.setup()
    await web.TCPSite(_runner, "127.0.0.1", PORT).start()
    log.info("desktop mcp on 127.0.0.1:%d", PORT)


async def stop() -> None:
    if _runner:
        await _runner.cleanup()
