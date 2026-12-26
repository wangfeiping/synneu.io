"""用假的上游服务（OpenAI 兼容 + Anthropic）测试网关，不访问外网。"""
import asyncio
import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent))

fake = FastAPI()
seen: list[dict] = []          # 上游收到的请求
script: dict = {}              # 让 Anthropic 端返回什么


@fake.post("/v1/chat/completions")
async def chat(req: Request):
    body = await req.json()
    seen.append({"path": "chat", "body": body, "auth": req.headers.get("authorization")})
    if body["messages"][-1]["content"] == "fail":
        return JSONResponse({"error": "boom"}, 500)
    if not body.get("stream"):
        return {"choices": [{"message": {"role": "assistant", "content": "hi"}}], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}

    async def gen():
        for t in ("你", "好"):
            yield f'data: {json.dumps({"choices": [{"index": 0, "delta": {"content": t}}]})}\n\n'
            if body["messages"][-1]["content"] == "slow":
                await asyncio.sleep(5)
        yield 'data: {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}\n\ndata: [DONE]\n\n'
    return StreamingResponse(gen(), media_type="text/event-stream")


@fake.post("/v1/audio/transcriptions")
async def stt(req: Request):
    form = await req.form()
    seen.append({"path": "stt", "model": form["model"], "language": form.get("language"), "bytes": len(await form["file"].read())})
    return {"text": "你好"}


@fake.post("/v1/audio/speech")
async def tts(req: Request):
    seen.append({"path": "tts", "body": await req.json()})
    return StreamingResponse(iter([b"\x01\x02", b"\x03\x04"]), media_type="audio/pcm")


@fake.post("/v1/messages")
async def messages(req: Request):
    body = await req.json()
    seen.append({"path": "messages", "body": body, "key": req.headers.get("x-api-key") or req.headers.get("authorization", "")[7:], "beta": req.headers.get("anthropic-beta")})
    if script.get("status"):
        return JSONResponse({"type": "error", "error": {"type": "x", "message": "上游错误"}}, script["status"])
    out = []

    def ev(type_, **kw):
        out.append(f"event: {type_}\ndata: {json.dumps({'type': type_, **kw})}\n\n")
    ev("message_start", message={"id": "msg_1", "type": "message", "role": "assistant", "model": body["model"], "content": [],
                                 "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 100, "output_tokens": 1}})
    for i, b in enumerate(script["blocks"]):
        start = {"thinking": {"type": "thinking", "thinking": "", "signature": ""}, "text": {"type": "text", "text": ""},
                 "tool_use": {"type": "tool_use", "id": b.get("id"), "name": b.get("name"), "input": {}}}[b["type"]]
        ev("content_block_start", index=i, content_block=start)
        if b["type"] == "thinking":
            ev("content_block_delta", index=i, delta={"type": "signature_delta", "signature": b["signature"]})
        elif b["type"] == "text":
            ev("content_block_delta", index=i, delta={"type": "text_delta", "text": b["text"]})
        else:
            for part in b["json"]:
                ev("content_block_delta", index=i, delta={"type": "input_json_delta", "partial_json": part})
        ev("content_block_stop", index=i)
    ev("message_delta", delta={"stop_reason": script["stop"], "stop_sequence": None}, usage={"output_tokens": 50})
    ev("message_stop")
    return Response("".join(out), media_type="text/event-stream")


@fake.websocket("/backend")
async def backend(ws: WebSocket):
    await ws.accept()
    while True:
        m = await ws.receive()
        if m["type"] != "websocket.receive":
            return
        if m.get("text") == "bye":
            await ws.close()
            return
        await (ws.send_text("echo:" + m["text"]) if m.get("text") is not None else ws.send_bytes(m["bytes"]))


@pytest.fixture(scope="session")
def upstream():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(fake, log_level="error"))
    threading.Thread(target=server.run, kwargs={"sockets": [s]}, daemon=True).start()
    while not server.started:
        time.sleep(0.01)
    yield f"http://127.0.0.1:{s.getsockname()[1]}"
    server.should_exit = True


T_BOT, T_CLAUDE = "bot-token-0123456789", "claude-token-0123456789"
T_HOST, T_PERSONAL = "host-token-0123456789", "personal-token-0123456789"


@pytest.fixture
def gw(upstream, tmp_path, monkeypatch):
    seen.clear()
    script.clear()
    cfg = tmp_path / "config.yaml"
    (tmp_path / "ref.wav").write_bytes(b"ref")
    cfg.write_text(f"""
providers:
  local: {{type: openai, base_url: "{upstream}/v1", max_concurrency: 2, reserved_realtime: 1}}
  anthropic: {{type: anthropic, base_url: "{upstream}", api_key: "${{KEY:-}}", paid: true}}
  nokey: {{type: anthropic, base_url: "{upstream}", paid: true}}
  omni: {{type: duplex, base_url: "{upstream.replace('http', 'ws')}/backend", max_concurrency: 1}}
  gone: {{type: duplex, base_url: "ws://127.0.0.1:1/x"}}
models:
  duplex: {{provider: omni, model: o, kind: duplex}}
  gone: {{provider: gone, model: o, kind: duplex}}
  chat-default: {{provider: local, model: real, defaults: {{reasoning_effort: none}}}}
  claude: {{provider: anthropic, model: claude-opus-5-5, defaults: {{reasoning_effort: medium}}}}
  nokey: {{provider: nokey, model: x}}
  stt: {{provider: local, model: sense, kind: stt}}
  tts: {{alias: "${{TTS_MODEL:-koko}}"}}
  koko: {{provider: local, model: koko, kind: tts, defaults: {{voice: "50"}}}}
  clone: {{provider: local, model: q3, kind: tts, defaults: {{lang: auto, stream_format: audio, speaker_ref: ref.wav}}}}
clients:
  bot: {{token: {T_BOT}, models: [chat-default, claude, stt, tts, clone]}}
  cl: {{token: {T_CLAUDE}, models: [claude, nokey], paid_tokens_per_day: 200}}
  host: {{token: {T_HOST}, models: [duplex, gone], agent_host: pc}}
  personal: {{token: {T_PERSONAL}, agents: [pc.local, pc.other]}}
  disabled: {{token: "${{NOPE:-}}", models: [claude]}}
""")
    monkeypatch.setenv("KEY", "sk-secret")
    monkeypatch.setenv("GATEWAY_CONFIG", str(cfg))
    monkeypatch.setenv("STATE_DIR", str(tmp_path))
    import app
    with TestClient(app.app) as c:
        yield c


def h(token):
    return {"Authorization": f"Bearer {token}"}
