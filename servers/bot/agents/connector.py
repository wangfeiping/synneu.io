"""把本机的 agent 提供给网关（/v1/agents）。

bot 主动连接网关并登记，断线后自动重连。每一轮的事件在本机编号保存，重连后从网关缺的地方补发，任务不会因为断线中止。

需要确认的操作由本机发到用户的聊天里，回复「确认 编号」才执行。网关协议里没有“批准”消息，网关被攻破也批准不了。
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from agents import runners
from agents.notify import notify_room
from core.bot import mx
from core.settings import AGENTS, GATEWAY_TOKEN, GATEWAY_URL
from policy import audit

log = logging.getLogger("bot.connector")
CONFIRM_TTL = 300
SESSION_TTL = 86400
CODE_RE = re.compile(r"^\s*(确认|取消)\s*([0-9A-Za-z]{4})\s*[。.!！]*\s*$")
ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"


@dataclass
class Session:
    """一个会话。runner 用 state 保存自己的数据（ZeroClaw / Claude 的会话 ID、对话历史）。"""
    sid: str
    agent: str
    client: str
    turn: str = ""
    events: list[tuple[str, dict]] = field(default_factory=list)
    task: asyncio.Task | None = None
    cancelled: bool = False
    used: float = field(default_factory=time.time)
    state: dict[str, Any] = field(default_factory=dict)

    @property
    def who(self) -> str:
        return f"网关:{self.client}"

    async def emit(self, type_: str, **data) -> None:
        self.events.append((type_, data))
        await _send_event(self, len(self.events) - 1)

    async def image(self, png: bytes) -> None:
        """把截图发到用户的聊天里（确认之前让用户看到要点哪里）。"""
        if room := notify_room():
            await mx.send_image(room, png)

    async def ask(self, action: str) -> bool | None:
        """请用户确认。True 批准；False 拒绝；None 没有人回答。"""
        room = notify_room()
        if not room:
            await self.emit("permission.resolved", action=action, decision="expired")
            log.warning("没有可以请求确认的聊天：请用户先给本 bot 发一条私聊消息")
            return None
        code = "".join(secrets.choice(ALPHABET) for _ in range(4))
        fut = asyncio.get_running_loop().create_future()
        _asking[code] = (self, fut)
        try:
            await self.emit("permission.pending", action=action)
            await mx.send_text(room, f"⚠️ 需要确认（来自「{self.client}」对 {self.agent} 的请求）：{action}\n"
                                     f"回复「确认 {code}」执行，「取消 {code}」放弃。", notice=True, **{"io.synneu.confirm": True})
            ok = await asyncio.wait_for(fut, CONFIRM_TTL)
        except asyncio.TimeoutError:
            ok = None
        finally:
            _asking.pop(code, None)
        decision = {True: "confirmed", False: "cancelled"}.get(ok, "expired")
        audit.record(self.who, f"agent·{self.agent}", action, decision)
        await self.emit("permission.resolved", action=action, decision=decision)
        return ok


_sessions: dict[str, Session] = {}
_asking: dict[str, tuple[Session, asyncio.Future]] = {}
_ws: aiohttp.ClientWebSocketResponse | None = None
_welcomed = False                  # 补发完成之前，新事件只保存、不直接发送
_task: asyncio.Task | None = None


async def confirm_reply(room_id: str, body: str) -> bool:
    """用户回复「确认 编号」/「取消 编号」。返回 True 表示已处理。"""
    m = CODE_RE.match(body)
    if not m:
        return False
    s, fut = _asking.get(m[2].upper(), (None, None))
    if fut is None or fut.done():
        await mx.send_text(room_id, "这个编号没有等待确认的操作（可能已经超时或中断）。", notice=True)
        return True
    fut.set_result(m[1] == "确认")
    await mx.send_text(room_id, "已确认，开始执行。" if m[1] == "确认" else "已取消。", notice=True)
    return True


# ── 与网关的连接 ─────────────────────────────────────────────────────


async def _send(ws, msg: dict) -> None:
    try:
        await ws.send_json(msg)
    except (ConnectionError, RuntimeError, aiohttp.ClientError):
        pass  # 断线：事件已保存，重连后补发


async def _send_event(s: Session, seq: int) -> None:
    if _ws is not None and _welcomed:
        type_, data = s.events[seq]
        await _send(_ws, {"op": "event", "sid": s.sid, "turn": s.turn, "seq": seq, "type": type_, "data": data})


async def _run_turn(s: Session, text: str) -> None:
    try:
        reason = await runners.RUNNERS[s.agent].run(s, text)
        await s.emit("done", stop_reason="cancelled" if s.cancelled else reason)
    except asyncio.CancelledError:
        await s.emit("done", stop_reason="cancelled")
    except Exception as e:
        log.exception("agent %s failed", s.agent)
        await s.emit("error", message=str(e) or type(e).__name__, code="agent_error")
    s.used = time.time()


async def _stop_turn(s: Session) -> None:
    s.cancelled = True
    for asking, fut in list(_asking.values()):
        if asking is s and not fut.done():
            fut.set_result(None)
    if s.task and not s.task.done():
        await runners.RUNNERS[s.agent].cancel(s)
        done, _ = await asyncio.wait({s.task}, timeout=10)
        if not done:
            s.task.cancel()


async def _handle(m: dict) -> str | None:
    """处理网关的请求，返回错误说明（成功为 None）。"""
    op, s = m.get("op"), _sessions.get(m.get("sid", ""))
    if op == "open":
        if m["agent"] not in runners.RUNNERS:
            return "没有这个 agent"
        for old in [x for x in _sessions.values() if time.time() - x.used > SESSION_TTL and not (x.task and not x.task.done())]:
            await _close_session(old)
        _sessions[m["sid"]] = Session(m["sid"], m["agent"], str(m["client"]))
        return None
    if s is None:
        return "会话不存在"
    if op == "turn":
        if s.task and not s.task.done():
            return "上一轮还没有结束"
        s.turn, s.events, s.cancelled, s.used = m["turn"], [], False, time.time()
        s.task = asyncio.create_task(_run_turn(s, str(m["text"])))
        return None
    if op == "cancel":
        asyncio.create_task(_stop_turn(s))
        return None
    if op == "close":
        await _close_session(s)
        return None
    return "不认识的操作"


async def _close_session(s: Session) -> None:
    _sessions.pop(s.sid, None)
    await _stop_turn(s)
    await runners.RUNNERS[s.agent].close(s)


async def _reply(ws, m: dict) -> None:
    try:
        error = await _handle(m)
    except Exception as e:
        log.exception("gateway request failed")
        error = str(e) or type(e).__name__
    await _send(ws, {"op": "reply", "rid": m.get("rid"), "error": error})


async def _serve() -> None:
    global _ws, _welcomed
    delay = 1.0
    async with aiohttp.ClientSession(headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"}) as http:
        while True:
            try:
                async with http.ws_connect(f"{GATEWAY_URL}/agents/connect", heartbeat=15, max_msg_size=0) as ws:
                    _ws, _welcomed = ws, False
                    await ws.send_json({"op": "hello",
                                        "agents": [{"id": n, "kind": n, "description": r.description} for n, r in runners.RUNNERS.items()],
                                        "sessions": [{"sid": s.sid, "agent": f"{_host}.{s.agent}", "client": s.client, "turn": s.turn or None}
                                                     for s in _sessions.values()]})
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            break
                        m = msg.json()
                        if m.get("op") == "welcome":
                            await _replay(ws, m.get("have") or {})
                            delay = 1.0
                            log.info("已连接网关，登记 agent：%s", "、".join(runners.RUNNERS))
                        else:
                            asyncio.create_task(_reply(ws, m))
                log.warning("与网关的连接断开（%s）", ws.close_code)
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as e:
                log.warning("连不上网关（%s），%.0f 秒后重试", e, delay)
            finally:
                _ws, _welcomed = None, False
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)


async def _replay(ws, have: dict[str, int]) -> None:
    """补发网关缺的事件。发送期间产生的新事件也在 events 里，会一并按顺序发出。"""
    global _welcomed
    pos = {s.sid: have.get(s.turn, 0) for s in _sessions.values() if s.turn}
    while True:
        todo = [(s, pos[s.sid]) for s in _sessions.values() if s.sid in pos and pos[s.sid] < len(s.events)]
        if not todo:
            _welcomed = True   # 和上面的检查之间没有 await，不会漏掉或重复
            return
        for s, i in todo:
            type_, data = s.events[i]
            await ws.send_json({"op": "event", "sid": s.sid, "turn": s.turn, "seq": i, "type": type_, "data": data})
            pos[s.sid] = i + 1


_host = ""


async def start(zc) -> None:
    """zc：host_operator 使用的 ZeroClaw 客户端（没有启用时为 None）。"""
    global _task, _host
    _host = AGENTS["host"]
    runners.setup(AGENTS["offer"], zc)
    if runners.RUNNERS:
        _task = asyncio.create_task(_serve())


async def stop() -> None:
    for s in list(_sessions.values()):
        if s.task and not s.task.done():
            await _stop_turn(s)
    if _task:
        _task.cancel()
