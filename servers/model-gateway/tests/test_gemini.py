"""Gemini 供应商：签名、流式整理、识别、限速、重试。用假的上游，不访问外网。"""
import asyncio
import json
import socket
import threading
import time
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

fake = FastAPI()
seen: list[dict] = []
plan: list = []        # 依次返回的错误：(状态码, 内容) 或要拖延的秒数

SIG = {"google": {"thought_signature": "SIG"}}
CALL = {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}, "extra_content": SIG}


@fake.post("/v1beta/openai/chat/completions")
async def chat(req: Request):
    body = await req.json()
    seen.append({"body": body, "auth": req.headers.get("authorization")})
    if plan and plan[0] != "cut":
        p = plan.pop(0)
        if isinstance(p, tuple):
            return JSONResponse(p[1], p[0])
        await asyncio.sleep(p)
    if not body.get("stream"):
        return {"choices": [{"message": {"role": "assistant", "tool_calls": [CALL]}, "finish_reason": "tool_calls"}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3}}

    cut = bool(plan) and plan[0] == "cut" and plan.pop(0)

    async def gen():
        if cut:
            yield 'data: {"choices": [{"index": 0, "delta": {"content": "半截"}}]}\n\n'
            return
        yield f'data: {json.dumps({"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [CALL]}}]})}\n\n'
        yield 'data: {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}\n\ndata: [DONE]\n\n'
    return StreamingResponse(gen(), media_type="text/event-stream")


@fake.post("/v1beta/interactions")
async def interactions(req: Request):
    seen.append({"body": await req.json(), "key": req.headers.get("x-goog-api-key"), "auth": req.headers.get("authorization")})
    return {"steps": [{"type": "model_output", "content": [{"type": "text", "text": " 你好 "}]}], "usage": {"total_input_tokens": 9, "total_output_tokens": 2}}


@fake.websocket("/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent")
async def live(ws: WebSocket):
    await ws.accept()
    seen.append({"setup": await ws.receive_json(), "key": ws.headers.get("x-goog-api-key")})
    await ws.send_bytes(b'{"setupComplete": {}}')
    seen.append(await ws.receive_json())
    await ws.send_bytes(b'{"usageMetadata": {"promptTokenCount": 5, "responseTokenCount": 4}}')
    await ws.close(1007, "bad \u53c2\u6570")


@pytest.fixture(scope="module")
def upstream():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(fake, log_level="error"))
    threading.Thread(target=server.run, kwargs={"sockets": [s]}, daemon=True).start()
    while not server.started:
        time.sleep(0.01)
    yield f"http://127.0.0.1:{s.getsockname()[1]}/v1beta"
    server.should_exit = True


@pytest.fixture
def gw(upstream, tmp_path, monkeypatch):
    seen.clear()
    plan.clear()
    (tmp_path / "config.yaml").write_text(f"""
providers:
  g: {{type: gemini, base_url: "{upstream}", api_key: gkey}}
  nokey: {{type: gemini, base_url: "{upstream}"}}
models:
  chat: {{provider: g, model: a, timeout: 0.3, retries: 1}}
  few: {{provider: g, model: b, rpd: 2}}
  live: {{provider: g, model: real-live, kind: live}}
  same: {{provider: g, model: b, rpd: 2}}
  stt: {{provider: g, model: t, kind: stt}}
  nokey: {{provider: nokey, model: x}}
clients:
  mac: {{token: mac-token-0123456789, models: [chat, few, same, stt, nokey, live]}}
""")
    monkeypatch.setenv("GATEWAY_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("STATE_DIR", str(tmp_path))
    import app
    with TestClient(app.app, headers={"Authorization": "Bearer mac-token-0123456789"}) as c:
        yield c


USER = [{"role": "user", "content": "x"}]


def ask(gw, model="chat", messages=USER, **kw):
    return gw.post("/v1/chat/completions", json={"model": model, "messages": messages, **kw})


@pytest.mark.parametrize("stream", [False, True])
def test_signature_restored(gw, stream):
    r = ask(gw, stream=stream)
    if stream:
        evs = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: {")]
        assert evs[0]["choices"][0]["delta"]["tool_calls"][0]["index"] == 0
        assert evs[-1]["choices"][0]["finish_reason"] == "tool_calls"
    assert seen[0]["auth"] == "Bearer gkey"
    bare = [{k: v for k, v in CALL.items() if k != "extra_content"}, {"id": "c2", "function": {"name": "g", "arguments": "{}"}}]
    ask(gw, messages=[*USER, {"role": "assistant", "tool_calls": bare}, {"role": "tool", "tool_call_id": "c1", "content": "ok"},
                      {"role": "assistant", "tool_calls": [{"id": "explicit", "function": {"name": "f", "arguments": "{}"}}]}])
    m = seen[1]["body"]["messages"]
    assert m[1]["tool_calls"][0]["extra_content"] == SIG and "extra_content" not in m[1]["tool_calls"][1]      # 同时调用时只有第一个要签名
    assert m[3]["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "skip_thought_signature_validator"


def test_stt(gw):
    r = gw.post("/v1/audio/transcriptions", data={"model": "stt"}, files={"file": ("a.wav", b"abc", "audio/wav")})
    assert r.json() == {"text": "你好"}
    assert seen[0]["key"] == "gkey" and seen[0]["auth"] is None
    assert seen[0]["body"]["input"] == [{"type": "audio", "data": "YWJj", "mime_type": "audio/wav"}]


def test_retry(gw):
    plan[:] = [1]                                   # 第一次没有回应，第二次正常
    assert ask(gw).status_code == 200 and len(seen) == 2
    seen.clear()
    plan[:] = [1, 1]
    r = ask(gw)
    assert r.status_code == 504 and "没有回应" in r.json()["error"]["message"] and len(seen) == 2
    seen.clear()
    plan[:] = [(429, {"error": {"details": [{"retryDelay": "0.1s"}]}})]
    assert ask(gw).status_code == 200 and len(seen) == 2
    seen.clear()
    plan[:] = [(429, {"error": {"quotaId": "RequestsPerDay"}})]
    assert ask(gw).status_code == 429 and len(seen) == 1         # 当天用完：不重试
    seen.clear()
    plan[:] = [(400, {"error": "bad"})]
    assert ask(gw).status_code == 400 and len(seen) == 1


def test_cut_stream(gw):
    plan[:] = ["cut"]
    r = ask(gw, stream=True)
    assert "半截" not in r.text and r.text.endswith("data: [DONE]\n\n") and len(seen) == 2
    plan[:] = ["cut", "cut"]
    assert ask(gw, stream=True).status_code == 502
    assert {x["model"]: x["failed"] for x in gw.get("/v1/usage").json()["today"]} == {"chat": 1}


def test_daily_limit(gw):
    assert ask(gw, "few").status_code == ask(gw, "same").status_code == 200      # 两个名字、同一个模型：合在一起算
    r = ask(gw, "few")
    assert r.status_code == 429 and "2/2" in r.json()["error"]["message"] and len(seen) == 2
    assert gw.get("/v1/usage").json()["requests_today"] == {"b": "2/2"}
    assert gw.get("/v1/usage").json()["requests_left"] == {"few": 0, "same": 0}
    assert ask(gw, "nokey").status_code == 503


def test_rpm(tmp_path, monkeypatch):
    import sqlite3

    import limits
    from config import Model, Provider
    m = Model("m", Provider("g", "gemini", "x"), "a", rpm=2)
    now, slept = [1000.0], []

    async def sleep(s):
        slept.append(s)
        now[0] += s
    # 只换掉 limits 里的名字：改全局的 asyncio.sleep 会影响别的线程里的假上游
    monkeypatch.setattr(limits, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(limits, "asyncio", SimpleNamespace(sleep=sleep))
    db = sqlite3.connect(tmp_path / "x.db")

    async def go():
        b = limits.Budget(db)
        for _ in range(3):
            await b.take(m)
        assert len(slept) == 1 and 60 <= slept[0] <= 61
        await limits.Budget(db).take(m)            # 重启后仍然记得最近一分钟的次数
        await limits.Budget(db).take(m)
        assert len(slept) == 2
    asyncio.run(go())


def test_mini_config(monkeypatch):
    from pathlib import Path

    from config import Config
    monkeypatch.setenv("GATEWAY_TOKEN", "x" * 20)
    c = Config.load(Path(__file__).parent.parent / "config.gemini.yaml")
    assert {p.type for p in c.providers.values()} == {"gemini"} and c.models["chat-default"].rpd == 500


LIVE = "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"


def test_live_relay(gw):
    """换上真正的密钥和模型名，两边消息原样转发，记录用量，把供应商的关闭原因带回来。"""
    from starlette.websockets import WebSocketDisconnect
    with gw.websocket_connect(LIVE, headers={"authorization": "", "x-goog-api-key": "mac-token-0123456789"}) as ws:
        ws.send_json({"setup": {"model": "models/real-live", "x": 1}})
        assert json.loads(ws.receive_bytes()) == {"setupComplete": {}}
        ws.send_json({"realtimeInput": 1})
        ws.receive_bytes()
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_bytes()
        assert e.value.code == 1011 and e.value.reason == "bad 参数"
    assert seen == [{"setup": {"setup": {"model": "models/real-live", "x": 1}}, "key": "gkey"}, {"realtimeInput": 1}]
    row = next(x for x in gw.get("/v1/usage").json()["today"] if x["model"] == "live")
    assert (row["input_tokens"], row["output_tokens"]) == (5, 4)


def test_live_refuses(gw):
    from starlette.testclient import WebSocketDenialResponse
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDenialResponse):
        with gw.websocket_connect(LIVE, headers={"authorization": "", "x-goog-api-key": "wrong"}):
            pass
    for first in ('{"setup": {"model": "models/chat"}}', "[]", "x"):       # 不是 live 模型，或不是 setup
        with gw.websocket_connect(LIVE) as ws:
            ws.send_text(first)
            with pytest.raises(WebSocketDisconnect) as e:
                ws.receive_text()
            assert e.value.code == 1008
    assert not seen
