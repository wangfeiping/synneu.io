"""agent 接口：把请求转给各主机上的 agent，把它们的事件流式返回。

主机上的 bot 主动连接 WS /v1/agents/connect 并登记本机 agent，网关不主动连接任何主机。
事件带序号并保存在两端：客户端断线后用 GET …/turns/{id}?after=N 接着读；主机断线重连后从网关缺的地方补发。

这里故意没有“批准操作”的接口和消息：确认由执行操作的主机直接发给用户，也由它判断回复。网关只能看到结果。
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, StreamingResponse

from common import ApiError, authenticate, read_json

log = logging.getLogger("model-gateway")
router = APIRouter()
EVENTS = {"text.delta", "tool.started", "tool.finished", "permission.pending", "permission.resolved", "done", "error"}
HOST_GRACE = 60          # 主机断线后，等它回来的秒数
MAX_EVENTS = 20000
SESSION_TTL = 86400


class Turn:
    def __init__(self, tid: str) -> None:
        self.id, self.events, self.done = tid, [], False
        self.started, self.first = time.time(), 0.0
        self._changed = asyncio.Event()

    def add(self, type_: str, data: dict) -> None:
        if self.done:
            return
        self.first = self.first or time.time()
        self.events.append((type_, data))
        self.done = type_ in ("done", "error")
        self.wake()

    def wake(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    async def changed(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self._changed.wait(), timeout)
        except asyncio.TimeoutError:
            pass


class Session:
    def __init__(self, sid: str, agent: str, client: str) -> None:
        self.sid, self.agent, self.client = sid, agent, client
        self.turn: Turn | None = None
        self.used = time.time()

    @property
    def host(self) -> str:
        return self.agent.split(".", 1)[0]


class Host:
    def __init__(self, name: str, ws: WebSocket) -> None:
        self.name, self.ws, self.agents = name, ws, {}
        self._waiting: dict[str, asyncio.Future] = {}

    async def request(self, op: str, **kw) -> None:
        """发一个请求，等主机答复。主机断开或拒绝时抛出 HostError。"""
        rid = secrets.token_hex(4)
        fut = self._waiting[rid] = asyncio.get_running_loop().create_future()
        try:
            await self.ws.send_json({"op": op, "rid": rid, **kw})
            error = await asyncio.wait_for(fut, 30)
        except (asyncio.TimeoutError, RuntimeError, WebSocketDisconnect):
            raise HostError("主机没有响应") from None
        finally:
            self._waiting.pop(rid, None)
        if error:
            raise HostError(error)

    def reply(self, rid: str, error: str | None) -> None:
        if (f := self._waiting.get(rid)) and not f.done():
            f.set_result(error)

    def fail_all(self) -> None:
        for f in self._waiting.values():
            if not f.done():
                f.set_result("主机断开了连接")


class HostError(Exception):
    pass


class Hub:
    def __init__(self, usage) -> None:
        self.usage = usage
        self.hosts: dict[str, Host] = {}
        self.known: dict[str, dict] = {}         # 登记过的 agent（主机离线后仍列出）
        self.offline_since: dict[str, float] = {}
        self.sessions: dict[str, Session] = {}

    def add_event(self, s: Session, turn: Turn, type_: str, data: dict) -> None:
        turn.add(type_, data)
        if turn.done:
            now = time.time()
            status = "ok" if type_ == "done" and data.get("stop_reason") != "cancelled" else ("cancelled" if type_ == "done" else "error")
            self.usage.add(ts=turn.started, client=s.client, endpoint="agent", model=s.agent, provider=s.host, paid=0, status=status,
                           input_tokens=0, output_tokens=0, first_ms=int((turn.first - turn.started) * 1000),
                           total_ms=int((now - turn.started) * 1000))
            log.info("%s agent %s %s 共 %.1fs", s.client, s.agent, status, now - turn.started)

    # ── 主机连接 ──

    async def serve(self, name: str, ws: WebSocket) -> None:
        hello = await asyncio.wait_for(ws.receive_json(), 10)
        host = Host(name, ws)
        host.agents = {f"{name}.{a['id']}": {"kind": a.get("kind", a["id"]), "description": a.get("description", "")}
                       for a in hello.get("agents", [])}
        if old := self.hosts.get(name):
            old.fail_all()
            await _close(old.ws)
        self.hosts[name] = host
        self.offline_since.pop(name, None)
        self.known = {k: v for k, v in self.known.items() if not k.startswith(name + ".")} | host.agents
        log.info("主机 %s 已连接：%s", name, "、".join(host.agents))

        # 以主机报告的会话为准（网关重启过就从这里恢复），并告诉它每一轮从哪里开始补发
        have, alive = {}, set()
        for x in hello.get("sessions", []):
            if x["agent"] not in host.agents:
                continue
            alive.add(x["sid"])
            s = self.sessions.setdefault(x["sid"], Session(x["sid"], x["agent"], x["client"]))
            if t := x.get("turn"):
                if s.turn is None or s.turn.id != t:
                    s.turn = Turn(t)
                have[t] = len(s.turn.events)
        for s in [s for s in self.sessions.values() if s.host == name and s.sid not in alive]:
            if s.turn and not s.turn.done:
                self.add_event(s, s.turn, "error", {"message": "主机上的 bot 重启了，这一轮已丢失", "code": "session_lost"})
            del self.sessions[s.sid]
        await ws.send_json({"op": "welcome", "have": have})
        try:
            while True:
                m = await ws.receive_json()
                if m.get("op") == "reply":
                    host.reply(m.get("rid", ""), m.get("error"))
                elif m.get("op") == "event":
                    s = self.sessions.get(m.get("sid"))
                    # 主机只能更新自己的会话；序号不连续的丢弃（重连后会补发）
                    if (s and s.host == name and s.turn and s.turn.id == m.get("turn") and m.get("type") in EVENTS
                            and m.get("seq") == len(s.turn.events) < MAX_EVENTS):
                        self.add_event(s, s.turn, m["type"], m.get("data") or {})
        finally:
            host.fail_all()
            if self.hosts.get(name) is host:
                del self.hosts[name]
                self.offline_since[name] = time.time()
                log.warning("主机 %s 断开", name)

    # ── 客户端 ──

    def session(self, client, sid: str) -> Session:
        s = self.sessions.get(sid)
        if s is None or s.client != client.name or s.agent not in client.agents:
            raise ApiError(404, "会话不存在", "session_not_found")
        s.used = time.time()
        return s

    def host_of(self, agent: str) -> Host:
        h = self.hosts.get(agent.split(".", 1)[0])
        if h is None or agent not in h.agents:
            raise ApiError(503, f"{agent} 不在线", "agent_offline")
        return h

    async def stream(self, s: Session, turn: Turn, after: int):
        i = after
        while True:
            while i < len(turn.events):
                type_, data = turn.events[i]
                yield f"id: {i + 1}\nevent: {type_}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()
                i += 1
            if turn.done:
                return
            off = self.offline_since.get(s.host)
            if off and time.time() - off > HOST_GRACE:
                yield ('event: error\ndata: ' + json.dumps({"message": "主机断线太久，稍后可以用 after 接着读取", "code": "agent_offline"},
                                                           ensure_ascii=False) + "\n\n").encode()
                return
            n = len(turn.events)
            await turn.changed(10)
            if n == len(turn.events):
                yield b": keepalive\n\n"


async def _close(ws: WebSocket) -> None:
    try:
        await ws.close(1012)
    except RuntimeError:
        pass


def _sse(hub: Hub, s: Session, turn: Turn, after: int = 0) -> StreamingResponse:
    return StreamingResponse(hub.stream(s, turn, after), media_type="text/event-stream", headers={"X-Turn-Id": turn.id})


@router.websocket("/v1/agents/connect")
async def connect(ws: WebSocket):
    auth = ws.headers.get("authorization", "")
    client = ws.app.state.cfg.client_for(auth[7:].strip()) if auth.lower().startswith("bearer ") else None
    if client is None or not client.agent_host:
        await ws.close(1008)
        return
    await ws.accept()
    try:
        await ws.app.state.hub.serve(client.agent_host, ws)
    except (WebSocketDisconnect, asyncio.TimeoutError, RuntimeError):
        pass
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        log.warning("主机 %s 的消息格式不对：%r", client.agent_host, e)
        await _close(ws)


@router.get("/v1/agents")
async def list_agents(req: Request):
    client, hub = authenticate(req), req.app.state.hub
    return {"object": "list", "data": [
        {"id": a, "object": "agent", "host": a.split(".", 1)[0], **hub.known.get(a, {"kind": "", "description": ""}),
         "online": a in getattr(hub.hosts.get(a.split(".", 1)[0]), "agents", {})} for a in client.agents]}


@router.post("/v1/agents/{agent}/sessions")
async def open_session(agent: str, req: Request):
    client, hub = authenticate(req), req.app.state.hub
    if agent not in client.agents:
        raise ApiError(404, f"agent {agent!r} 不存在，或 {client.name} 没有使用权限", "agent_not_found")
    host = hub.host_of(agent)
    for s in [s for s in hub.sessions.values() if time.time() - s.used > SESSION_TTL and (s.turn is None or s.turn.done)]:
        del hub.sessions[s.sid]
    s = Session("s_" + secrets.token_urlsafe(16), agent, client.name)
    hub.sessions[s.sid] = s
    try:
        await host.request("open", sid=s.sid, agent=agent.split(".", 1)[1], client=client.name)
    except HostError as e:
        hub.sessions.pop(s.sid, None)
        raise ApiError(502, f"{agent}：{e}", "agent_error")
    return JSONResponse({"id": s.sid, "object": "agent.session", "agent": agent}, 201)


@router.post("/v1/sessions/{sid}/turns")
async def new_turn(sid: str, req: Request):
    client, hub = authenticate(req), req.app.state.hub
    s, body = hub.session(client, sid), await read_json(req)
    text = body.get("input")
    if not isinstance(text, str) or not text.strip():
        raise ApiError(400, "input 必须是非空文字", "invalid_request_error")
    if s.turn and not s.turn.done:
        raise ApiError(409, "上一轮还没有结束", "turn_in_progress")
    host = hub.host_of(s.agent)
    previous, turn = s.turn, Turn("t_" + secrets.token_urlsafe(8))
    s.turn = turn
    try:
        await host.request("turn", sid=sid, turn=turn.id, text=text)
    except HostError as e:
        s.turn = previous
        raise ApiError(502, f"{s.agent}：{e}", "agent_error")
    return _sse(hub, s, turn)


@router.get("/v1/sessions/{sid}/turns/{tid}")
async def resume_turn(sid: str, tid: str, req: Request, after: int = 0):
    client, hub = authenticate(req), req.app.state.hub
    s = hub.session(client, sid)
    if s.turn is None or tid not in (s.turn.id, "latest"):
        raise ApiError(404, "只保留最近一轮", "turn_not_found")
    return _sse(hub, s, s.turn, max(0, after))


@router.post("/v1/sessions/{sid}/cancel")
async def cancel(sid: str, req: Request):
    client, hub = authenticate(req), req.app.state.hub
    s = hub.session(client, sid)
    if s.turn and not s.turn.done:
        try:
            await hub.host_of(s.agent).request("cancel", sid=sid)
        except HostError as e:
            raise ApiError(502, f"{s.agent}：{e}", "agent_error")
    return Response(status_code=204)


@router.delete("/v1/sessions/{sid}")
async def close_session(sid: str, req: Request):
    client, hub = authenticate(req), req.app.state.hub
    s = hub.session(client, sid)
    try:
        await hub.host_of(s.agent).request("close", sid=sid)
    except HostError as e:
        raise ApiError(502, f"{s.agent}：{e}", "agent_error")
    hub.sessions.pop(sid, None)
    if s.turn and not s.turn.done:
        hub.add_event(s, s.turn, "done", {"stop_reason": "cancelled"})
    return Response(status_code=204)
