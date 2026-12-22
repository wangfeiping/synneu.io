import time

import pytest
from conftest import T_BOT, T_HOST, h
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

import app as gateway

OK = h(T_HOST)


def rejected(gw, url, headers):
    with pytest.raises(WebSocketDenialResponse) as e:
        with gw.websocket_connect(url, headers=headers):
            pass
    return e.value.status_code


def rows(gw):
    async def q():
        return gateway.app.state.usage.db.execute("SELECT client, endpoint, model, status FROM calls").fetchall()
    return gw.portal.call(q)


def wait_free(gw):
    end = time.time() + 5
    while gateway.app.state.gates["omni"].active and time.time() < end:
        time.sleep(0.02)
    assert gateway.app.state.gates["omni"].active == 0


def test_relay_and_busy(gw):
    with gw.websocket_connect("/v1/duplex", headers=OK) as ws:
        ws.send_text("你好")
        assert ws.receive_text() == "echo:你好"
        ws.send_bytes(b"\x00\x01")
        assert ws.receive_bytes() == b"\x00\x01"
        assert rejected(gw, "/v1/duplex", OK) == 409        # 同时只能一路，不排队
    wait_free(gw)                                           # 客户端断开后释放
    with gw.websocket_connect("/v1/duplex", headers=OK) as ws:
        ws.send_text("bye")
        with pytest.raises(WebSocketDisconnect):            # 模型端结束，客户端也收到
            ws.receive_text()
    wait_free(gw)
    assert rows(gw) == [("host", "duplex", "duplex", "ok")] * 2


def test_rejections(gw):
    assert rejected(gw, "/v1/duplex", {}) == 401
    assert rejected(gw, "/v1/duplex", h(T_BOT)) == 404      # 没有使用权限
    assert rejected(gw, "/v1/duplex?model=gone", OK) == 502
    assert rows(gw) == [("host", "duplex", "gone", "error")]
