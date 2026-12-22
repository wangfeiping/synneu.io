"""ZeroClaw ACP 客户端：bot 只负责文字 / 语音收发，理解和执行交给 ZeroClaw。

两种连接方式（JSON-RPC 2.0）：
  - ZEROCLAW_URL=ws://127.0.0.1:42617/acp：连接 `zeroclaw daemon` 的网关（推荐；文字和语音两个进程共用一个 ZeroClaw，
    需要配对令牌 ZEROCLAW_TOKEN）。ZeroClaw 同一时间只允许一个进程拥有数据目录，所以多进程必须走守护进程。
  - 不设 ZEROCLAW_URL：通过 stdio 启动 `zeroclaw acp` 子进程（只适合单进程调试）。
协议见 ZeroClaw 文档 channels/acp.md：
  initialize → session/new | session/resume → session/prompt（流式 session/update）→ 结果
  ZeroClaw 需要用户批准时发来 session/request_permission（服务端请求，id 形如 "zc-out-N"）
  session/cancel 中止当前这一轮（正在执行的命令连同子进程一起被结束）

配置（.env）：
  ZEROCLAW_BIN=~/.local/bin/zeroclaw
  ZEROCLAW_AGENT=mac            ZeroClaw 配置里 [agents.<alias>]
  ZEROCLAW_CWD=~                会话的工作目录（文件工具的边界）
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from core import settings  # noqa: F401  先加载 .env

log = logging.getLogger("bot.zeroclaw")

ZEROCLAW_BIN = os.path.expanduser(os.environ.get("ZEROCLAW_BIN", "~/.local/bin/zeroclaw"))
ZEROCLAW_AGENT = os.environ.get("ZEROCLAW_AGENT", "mac")
ZEROCLAW_CWD = os.path.expanduser(os.environ.get("ZEROCLAW_CWD", "~"))
ZEROCLAW_URL = os.environ.get("ZEROCLAW_URL", "").strip()
ZEROCLAW_TOKEN = os.environ.get("ZEROCLAW_TOKEN", "").strip()
SESSION_NOT_FOUND = -32000


class ACPError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.data = code, message, data


@dataclass
class ToolCall:
    id: str
    title: str = ""
    kind: str = ""
    raw_input: Any = None
    status: str = "pending"
    output: str = ""


@dataclass
class Permission:
    """ZeroClaw 请求批准的操作。"""
    title: str
    detail: str
    tool: str
    options: list[dict] = field(default_factory=list)

    def option(self, kind: str) -> str | None:
        return next((o["optionId"] for o in self.options if o.get("kind") == kind), None)


@dataclass
class TurnHandlers:
    """一轮对话的回调。on_permission 返回 True（批准一次）/ False（拒绝）/ None（无人回答，视为取消）。"""
    on_text: Callable[[str], Awaitable[None] | None] | None = None
    on_tool_start: Callable[[ToolCall], Awaitable[None] | None] | None = None
    on_tool_end: Callable[[ToolCall], Awaitable[None] | None] | None = None
    on_permission: Callable[[Permission], Awaitable[bool | None]] | None = None


async def _maybe(r):
    if asyncio.iscoroutine(r):
        return await r
    return r


def _text_of(content: Any) -> str:
    """从 ACP content（字符串 / {"type":"text","text"} / 列表 / 嵌套 content）里取文字。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(_text_of(c) for c in content)
    if isinstance(content, dict):
        if "text" in content and isinstance(content["text"], str):
            return content["text"]
        if "content" in content:
            return _text_of(content["content"])
    return ""


class ZeroClaw:
    """一个 `zeroclaw acp` 子进程；可同时承载多个会话（每个 Matrix 房间 / 每通电话一个）。"""

    def __init__(self, agent: str = ZEROCLAW_AGENT) -> None:
        self.agent = agent
        self.proc: asyncio.subprocess.Process | None = None
        self._inbox: asyncio.Queue = asyncio.Queue()
        self._inbox_task: asyncio.Task | None = None
        self._http = None  # aiohttp.ClientSession（WebSocket 方式）
        self._ws = None
        self._reader: asyncio.Task | None = None
        self._stderr: asyncio.Task | None = None
        self._next_id = 0
        self._pending: dict[Any, asyncio.Future] = {}
        self._turns: dict[str, TurnHandlers] = {}  # sessionId → 当前这一轮的回调
        self._tools: dict[str, dict[str, ToolCall]] = {}
        self._active: set[str] = set()  # 本进程里已激活的会话
        self._lock = asyncio.Lock()
        self.info: dict = {}

    # ── 进程 ─────────────────────────────────────────────────────────

    def _alive(self) -> bool:
        if ZEROCLAW_URL:
            return self._ws is not None and not self._ws.closed
        return self.proc is not None and self.proc.returncode is None

    async def ensure_started(self) -> None:
        async with self._lock:
            if self._alive():
                return
            self._active.clear()
            if self._inbox_task is None or self._inbox_task.done():
                self._inbox_task = asyncio.create_task(self._inbox_loop())
            if ZEROCLAW_URL:
                import aiohttp
                if self._http is None or self._http.closed:
                    self._http = aiohttp.ClientSession()
                headers = {"Authorization": f"Bearer {ZEROCLAW_TOKEN}"} if ZEROCLAW_TOKEN else {}
                sep = "&" if "?" in ZEROCLAW_URL else "?"
                self._ws = await self._http.ws_connect(f"{ZEROCLAW_URL}{sep}agent={self.agent}", headers=headers,
                                                      heartbeat=30, max_msg_size=0)
                self._reader = asyncio.create_task(self._ws_loop(self._ws))
            else:
                self.proc = await asyncio.create_subprocess_exec(
                    ZEROCLAW_BIN, "acp", "--agent", self.agent,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    cwd=ZEROCLAW_CWD, limit=16 * 1024 * 1024,
                )
                self._reader = asyncio.create_task(self._read_loop(self.proc))
                self._stderr = asyncio.create_task(self._stderr_loop(self.proc))
            self.info = await self._request("initialize", {"protocolVersion": 1, "clientInfo": {"name": "synneu-bot"}})
            meta = self.info.get("_meta", {}).get("zeroclaw", {})
            log.info("zeroclaw acp connected (%s, %s, model %s)", ZEROCLAW_URL or f"pid {self.proc.pid}",
                     self.info.get("agentInfo", {}).get("version"), meta.get("defaultModel"))

    async def close(self) -> None:
        if self._ws is not None:
            await self._ws.close()
        if self._http is not None:
            await self._http.close()
        if self.proc and self.proc.returncode is None:
            self.proc.stdin.close()
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except asyncio.TimeoutError:
                self.proc.kill()

    async def _stderr_loop(self, proc) -> None:
        async for line in proc.stderr:
            s = line.decode(errors="replace").rstrip()
            if s:
                log.debug("zeroclaw: %s", s[:500])

    async def _dispatch(self, line: str | bytes) -> None:
        line = line.strip()
        if not line:
            return
        try:
            msg = json.loads(line)
        except ValueError:
            log.warning("非 JSON 输出：%s", line[:200])
            return
        if "method" in msg and "id" in msg:
            # 请求批准要等用户回复：单独处理，不挡住后面的消息
            asyncio.create_task(self._on_server_request(msg))
            return
        # 通知和响应必须按到达顺序处理（否则一轮的结果可能先于它前面的文字片段，回答就丢了）；
        # 放进队列由 _inbox_loop 依次处理，读循环本身不被回调（发 Matrix 消息等）阻塞
        self._inbox.put_nowait(msg)

    async def _inbox_loop(self) -> None:
        while True:
            msg = await self._inbox.get()
            try:
                await self._handle_in_order(msg)
            except Exception:
                log.exception("handling %s failed", msg.get("method") or msg.get("id"))

    async def _handle_in_order(self, msg: dict) -> None:
        if "method" in msg:
            await self._on_notification(msg)
        elif "id" in msg:
            fut = self._pending.pop(msg["id"], None)
            if fut and not fut.done():
                if "error" in msg:
                    e = msg["error"]
                    fut.set_exception(ACPError(e.get("code", 0), e.get("message", ""), e.get("data")))
                else:
                    fut.set_result(msg.get("result") or {})

    def _fail_pending(self, why: str) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(ACPError(-1, why))
        self._pending.clear()

    async def _read_loop(self, proc) -> None:
        try:
            async for line in proc.stdout:
                await self._dispatch(line)
        finally:
            code = await proc.wait()
            log.warning("zeroclaw acp exited (code %s)", code)
            self._fail_pending("zeroclaw acp exited")

    async def _ws_loop(self, ws) -> None:
        import aiohttp
        try:
            async for m in ws:
                if m.type == aiohttp.WSMsgType.TEXT:
                    for line in m.data.splitlines():
                        await self._dispatch(line)
                elif m.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                    break
        finally:
            log.warning("zeroclaw gateway connection closed (%s)", ws.close_code)
            self._fail_pending("zeroclaw gateway connection closed")

    async def _send(self, msg: dict) -> None:
        data = json.dumps(msg, ensure_ascii=False)
        if ZEROCLAW_URL:
            await self._ws.send_str(data)
        else:
            self.proc.stdin.write((data + "\n").encode())
            await self.proc.stdin.drain()

    async def _request(self, method: str, params: dict, timeout: float | None = None) -> dict:
        self._next_id += 1
        rid = self._next_id
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        return await asyncio.wait_for(fut, timeout) if timeout else await fut

    # ── 服务端消息 ───────────────────────────────────────────────────

    async def _on_notification(self, msg: dict) -> None:
        if msg.get("method") != "session/update":
            return
        p = msg.get("params", {})
        sid, up = p.get("sessionId", ""), p.get("update", {})
        h = self._turns.get(sid)
        kind = up.get("sessionUpdate")
        tools = self._tools.setdefault(sid, {})
        try:
            if kind == "agent_message_chunk":
                text = _text_of(up.get("content"))
                if text and h and h.on_text:
                    await _maybe(h.on_text(text))
            elif kind == "tool_call":
                tc = ToolCall(id=up.get("toolCallId", ""), title=up.get("title", ""), kind=up.get("kind", ""),
                              raw_input=up.get("rawInput"))
                tools[tc.id] = tc
                if h and h.on_tool_start:
                    await _maybe(h.on_tool_start(tc))
            elif kind == "tool_call_update":
                tc = tools.pop(up.get("toolCallId", ""), None) or ToolCall(id=up.get("toolCallId", ""))
                tc.status = up.get("status", "completed")
                tc.title = up.get("title") or tc.title
                raw = up.get("rawOutput")
                tc.output = raw if isinstance(raw, str) else (_text_of(up.get("content")) or
                                                              (json.dumps(raw, ensure_ascii=False) if raw else ""))
                if h and h.on_tool_end:
                    await _maybe(h.on_tool_end(tc))
        except Exception:
            log.exception("handler failed for %s", kind)

    async def _on_server_request(self, msg: dict) -> None:
        rid, method, p = msg["id"], msg.get("method"), msg.get("params", {})
        if method != "session/request_permission":
            await self._send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "not supported"}})
            return
        tc = p.get("toolCall", {})
        raw = tc.get("rawInput") or {}
        perm = Permission(
            title=tc.get("title", ""),
            detail=_text_of(tc.get("content")) or (raw.get("summary", "") if isinstance(raw, dict) else str(raw)),
            tool=raw.get("tool", "") if isinstance(raw, dict) else "",
            options=p.get("options", []),
        )
        h = self._turns.get(p.get("sessionId", ""))
        decision = None
        if h and h.on_permission:
            try:
                decision = await h.on_permission(perm)
            except Exception:
                log.exception("permission handler failed")
        if decision is True:
            outcome = {"outcome": "selected", "optionId": perm.option("allow_once") or "allow-once"}
        elif decision is False:
            outcome = {"outcome": "selected", "optionId": perm.option("reject_once") or "reject-once"}
        else:
            outcome = {"outcome": "cancelled"}
        log.info("permission %r → %s", perm.detail[:80] or perm.title, outcome)
        await self._send({"jsonrpc": "2.0", "id": rid, "result": {"outcome": outcome}})

    # ── 会话 ─────────────────────────────────────────────────────────

    async def new_session(self) -> str:
        await self.ensure_started()
        r = await self._request("session/new", {"agentAlias": self.agent, "cwd": ZEROCLAW_CWD})
        sid = r["sessionId"]
        self._active.add(sid)
        return sid

    async def _activate(self, sid: str) -> bool:
        """让本进程接管已保存的会话（ZeroClaw 重启后需要 resume）。"""
        if sid in self._active:
            return True
        try:
            await self._request("session/resume", {"sessionId": sid})
        except ACPError as e:
            if "already active" not in e.message:
                log.info("resume %s failed: %s", sid, e)
                return False
        self._active.add(sid)
        return True

    async def prompt(self, sid: str | None, text: str, handlers: TurnHandlers) -> tuple[str, dict]:
        """发一轮对话，返回 (实际使用的 sessionId, 结果)。sid 无效时自动新建会话。"""
        await self.ensure_started()
        if not sid or not await self._activate(sid):
            sid = await self.new_session()
        self._turns[sid] = handlers
        try:
            try:
                r = await self._request("session/prompt", {"sessionId": sid, "prompt": text})
            except ACPError as e:
                if e.code != SESSION_NOT_FOUND:
                    raise
                self._active.discard(sid)
                sid = await self.new_session()
                self._turns[sid] = handlers
                r = await self._request("session/prompt", {"sessionId": sid, "prompt": text})
            return sid, r
        finally:
            self._turns.pop(sid, None)

    async def cancel(self, sid: str) -> None:
        if self._alive() and sid:
            await self._send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}})

    async def close_session(self, sid: str) -> None:
        if sid in self._active:
            try:
                await self._request("session/close", {"sessionId": sid}, timeout=10)
            except Exception:
                pass
            self._active.discard(sid)


class SessionStore:
    """Matrix 房间 → ZeroClaw sessionId（存盘，bot 重启后接着原来的对话）。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            self.map: dict[str, str] = json.loads(path.read_text())
        except (OSError, ValueError):
            self.map = {}

    def get(self, key: str) -> str | None:
        return self.map.get(key)

    def set(self, key: str, sid: str) -> None:
        if self.map.get(key) != sid:
            self.map[key] = sid
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.map, ensure_ascii=False, indent=1))
