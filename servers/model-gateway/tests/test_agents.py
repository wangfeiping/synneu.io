import json
import threading

import pytest
from conftest import T_BOT, T_HOST, T_PERSONAL, h
from starlette.websockets import WebSocketDisconnect

import app as gateway

URL = "/v1/agents/connect"
OWN = h(T_PERSONAL)


_open = []


@pytest.fixture(autouse=True)
def close_all(gw):
    yield
    while _open:
        _open.pop().__exit__(None, None, None)


def connect(gw, sessions=(), agents=("local",)):
    cm = gw.websocket_connect(URL, headers=h(T_HOST))
    ws = cm.__enter__()
    _open.append(cm)
    ws.send_json({"op": "hello", "agents": [{"id": a, "kind": a, "description": "d"} for a in agents], "sessions": list(sessions)})
    return ws, ws.receive_json()


def in_thread(fn):
    out = []
    t = threading.Thread(target=lambda: out.append(fn()))
    t.start()
    return t, out


def reply(ws, error=None):
    m = ws.receive_json()
    ws.send_json({"op": "reply", "rid": m["rid"], "error": error})
    return m


def open_session(gw, ws):
    t, out = in_thread(lambda: gw.post("/v1/agents/pc.local/sessions", headers=OWN))
    m = reply(ws)
    t.join(5)
    assert out[0].status_code == 201 and (m["op"], m["agent"], m["client"]) == ("open", "local", "personal")
    return out[0].json()["id"]


def parse(text):
    out = []
    for block in text.split("\n\n"):
        f = dict(x.split(": ", 1) for x in block.splitlines() if ": " in x and not x.startswith(":"))
        if f:
            out.append((f.get("id"), f["event"], json.loads(f["data"])))
    return out


def ev(ws, m, seq, type_, **data):
    ws.send_json({"op": "event", "sid": m["sid"], "turn": m["turn"], "seq": seq, "type": type_, "data": data})


def test_only_hosts_connect(gw):
    for token in (T_BOT, T_PERSONAL, "wrong"):
        with pytest.raises(WebSocketDisconnect):
            with gw.websocket_connect(URL, headers=h(token)):
                pass


def test_turn_and_permissions(gw):
    assert [a["online"] for a in gw.get("/v1/agents", headers=OWN).json()["data"]] == [False, False]
    assert gw.post("/v1/agents/pc.local/sessions", headers=OWN).status_code == 503
    ws, _ = connect(gw)
    assert [a["online"] for a in gw.get("/v1/agents", headers=OWN).json()["data"]] == [True, False]
    assert gw.get("/v1/agents", headers=h(T_BOT)).json()["data"] == []
    assert gw.post("/v1/agents/pc.local/sessions", headers=h(T_BOT)).status_code == 404
    sid = open_session(gw, ws)
    assert gw.post(f"/v1/sessions/{sid}/turns", headers=h(T_BOT), json={"input": "x"}).status_code == 404   # 别人的会话
    assert gw.post(f"/v1/sessions/{sid}/turns", headers=OWN, json={"input": " "}).status_code == 400

    t, out = in_thread(lambda: gw.post(f"/v1/sessions/{sid}/turns", headers=OWN, json={"input": "干活"}))
    m = reply(ws)
    assert m["op"] == "turn" and m["text"] == "干活"
    ev(ws, m, 0, "permission.pending", action="rm x")
    ev(ws, m, 5, "text.delta", text="序号不连续，丢弃")
    ev(ws, m, 1, "approve", action="rm x")                       # 不认识的事件，丢弃
    ev(ws, m, 1, "text.delta", text="好")
    ev(ws, m, 2, "done", stop_reason="end_turn")
    t.join(5)
    assert [(i, e) for i, e, _ in parse(out[0].text)] == [("1", "permission.pending"), ("2", "text.delta"), ("3", "done")]
    tid = out[0].headers["x-turn-id"]
    again = gw.get(f"/v1/sessions/{sid}/turns/{tid}?after=2", headers=OWN)
    assert [e for _, e, _ in parse(again.text)] == ["done"]
    
    async def row():
        return gateway.app.state.usage.db.execute("SELECT client, endpoint, model, status FROM calls").fetchall()
    assert gw.portal.call(row) == [("personal", "agent", "pc.local", "ok")]


def test_no_approve_endpoint(gw):
    """接口里不能有任何批准操作的入口。"""
    from agents import router
    paths = {(r.path, tuple(sorted(getattr(r, "methods", None) or ["WS"]))) for r in router.routes}
    assert paths == {("/v1/agents/connect", ("WS",)), ("/v1/agents", ("GET",)), ("/v1/agents/{agent}/sessions", ("POST",)),
                     ("/v1/sessions/{sid}/turns", ("POST",)), ("/v1/sessions/{sid}/turns/{tid}", ("GET",)),
                     ("/v1/sessions/{sid}/cancel", ("POST",)), ("/v1/sessions/{sid}", ("DELETE",))}


def test_host_reconnects_and_restarts(gw):
    ws, _ = connect(gw)
    sid = open_session(gw, ws)
    t, out = in_thread(lambda: gw.post(f"/v1/sessions/{sid}/turns", headers=OWN, json={"input": "x"}))
    m = reply(ws)
    ev(ws, m, 0, "text.delta", text="一")
    # 断线重连：网关说明已收到 1 个事件，主机从第 2 个补发
    listed = [{"sid": sid, "agent": "pc.local", "client": "personal", "turn": m["turn"]}]
    ws2, w = connect(gw, listed)
    assert w == {"op": "welcome", "have": {m["turn"]: 1}}
    ev(ws2, m, 1, "text.delta", text="二")
    ev(ws2, m, 2, "done", stop_reason="end_turn")
    t.join(5)
    assert [d.get("text") for _, _, d in parse(out[0].text)] == ["一", "二", None]

    # 主机重启，会话丢失：进行中的一轮报错，会话不再存在
    t, out = in_thread(lambda: gw.post(f"/v1/sessions/{sid}/turns", headers=OWN, json={"input": "y"}))
    reply(ws2)
    ws3, _ = connect(gw)
    t.join(5)
    assert parse(out[0].text)[-1][2]["code"] == "session_lost"
    assert gw.post(f"/v1/sessions/{sid}/cancel", headers=OWN).status_code == 404


def test_host_cannot_claim_other_hosts(gw):
    ws, w = connect(gw, [{"sid": "s_x", "agent": "mac.claude", "client": "personal", "turn": "t"}])
    assert w["have"] == {} and "s_x" not in gateway.app.state.hub.sessions
