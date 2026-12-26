"""model-gateway：项目里所有 AI 调用的统一入口。

  GET  /v1/models                  当前令牌可用的模型
  GET  /v1/usage                   当前令牌今天的用量
  POST /v1/chat/completions        默认接口（OpenAI 格式）：聊天、工具、图片、流式
  POST /v1/messages                Anthropic 原生格式
  POST /v1/embeddings
  POST /v1/audio/transcriptions    语音识别
  POST /v1/audio/speech            语音合成（流式）
  WS   /v1/duplex                  全双工语音，原样转发
  /v1/agents、/v1/sessions          各主机上的 agent，见 agents.py

鉴权：Authorization: Bearer <令牌>（或 x-api-key）。每个调用方一个令牌，只能用配置里允许的模型。
供应商密钥只在这里，不会返回给调用方；日志和用量库不记录内容。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import anthropic
import httpx
import uvicorn
import websockets
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse

import agents
import claude
import tts
from common import MAX_BODY, ApiError, authenticate, read_body, read_json
from config import Client, Config, Model
from limits import Gate, Usage

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("model-gateway")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.cfg = cfg = Config.load(os.environ.get("GATEWAY_CONFIG", Path(__file__).with_name("config.yaml")))
    app.state.http = httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10), limits=httpx.Limits(max_connections=200))
    app.state.gates = {n: Gate(p.max_concurrency, p.reserved_realtime) for n, p in cfg.providers.items()}
    app.state.usage = Usage(Path(os.environ.get("STATE_DIR", "/state")) / "usage.db")
    app.state.claude = {n: anthropic.AsyncAnthropic(api_key=p.api_key, base_url=p.base_url)
                        for n, p in cfg.providers.items() if p.type == "anthropic" and p.api_key}
    app.state.replies = claude.ReplyCache()
    app.state.hub = agents.Hub(app.state.usage)
    log.info("调用方：%s", "、".join(c.name for c in cfg.clients) or "无")
    yield
    await app.state.http.aclose()


app = FastAPI(title="synneu model-gateway", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(agents.router)


@app.exception_handler(ApiError)
async def _api_error(_req: Request, e: ApiError):
    # 同时符合 OpenAI（error.message/code）和 Anthropic（type/error.type）的错误格式
    return error_response(e)


def error_response(e: ApiError) -> JSONResponse:
    return JSONResponse({"type": "error", "error": {"type": e.code, "message": e.message, "code": e.code}}, e.status)


# ── 鉴权、选模型、额度 ────────────────────────────────────────────────


def pick_model(client: Client, name: str | None, kind: str) -> Model:
    if name not in client.models:
        raise ApiError(404, f"模型 {name!r} 不存在，或 {client.name} 没有使用权限", "model_not_found")
    m: Model = app.state.cfg.models[name]
    if m.kind != kind:
        raise ApiError(400, f"模型 {name} 不能用于这个接口")
    if m.provider.type == "anthropic" and not m.provider.api_key:
        raise ApiError(503, f"模型 {name} 未启用：网关没有配置 {m.provider.name} 的 API 密钥", "provider_not_configured")
    if m.provider.paid:
        used, limit = app.state.usage.paid_today(client.name), client.paid_tokens_per_day
        if used >= limit:
            raise ApiError(429, f"{client.name} 今天的付费额度已用完（{used}/{limit} token）", "quota_exceeded")
    return m


# ── 一次调用：排队、记录、释放资源 ────────────────────────────────────


class Call:
    """记录一次调用；close() 只生效一次，无论正常结束、出错还是对方断开。"""

    def __init__(self, client: Client, model: Model, endpoint: str) -> None:
        self.client, self.model, self.endpoint = client, model, endpoint
        self.gate: Gate = app.state.gates[model.provider.name]
        self.started, self.first, self.status = time.time(), 0.0, "ok"
        self.input_tokens = self.output_tokens = 0
        self._held = self._closed = False
        self.finished = False           # 流式：内容已全部发出
        self._cleanup = []

    async def start(self) -> None:
        await self.gate.acquire(self.client.priority == "realtime")
        self._held = True

    def on_close(self, fn) -> None:
        self._cleanup.append(fn)

    def saw_output(self) -> None:
        self.first = self.first or time.time()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._held:
            self.gate.release()
        now = time.time()
        row = dict(ts=self.started, client=self.client.name, endpoint=self.endpoint, model=self.model.name,
                   provider=self.model.provider.name, paid=int(self.model.provider.paid), status=self.status,
                   first_ms=int(((self.first or now) - self.started) * 1000), total_ms=int((now - self.started) * 1000))
        try:
            for fn in self._cleanup:
                await fn()
        except Exception as e:  # 连接可能已经断了
            log.debug("cleanup: %s", e)
        row |= dict(input_tokens=self.input_tokens, output_tokens=self.output_tokens)
        app.state.usage.add(**row)
        log.info("%(client)s %(endpoint)s %(model)s %(status)s 首包 %(first_ms)dms 共 %(total_ms)dms "
                 "输入 %(input_tokens)d 输出 %(output_tokens)d", row)


class CallStream(StreamingResponse):
    """流式响应：即使对方在开始之前就断开，也会释放名额和上游连接。"""

    def __init__(self, call: Call, body, media_type: str) -> None:
        super().__init__(self._track(call, body, media_type == "text/event-stream"), media_type=media_type, headers={"Cache-Control": "no-cache"})
        self.call = call

    @staticmethod
    async def _track(call: Call, body, sse_errors: bool):
        try:
            async for part in body:
                call.saw_output()
                yield part
            call.finished = True
        except (httpx.HTTPError, anthropic.APIError) as e:
            call.status = "error"
            log.warning("%s 流中断：%s", call.model.name, type(e).__name__)
            if sse_errors:
                yield b'data: {"error":{"type":"upstream_error","message":"upstream stream interrupted"}}\n\n'

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            if not self.call.finished and self.call.status == "ok":
                self.call.status = "cancelled"
            await asyncio.shield(self.call.close())


@asynccontextmanager
async def running(call: Call):
    """开始一次调用；出错时关闭并换成统一的错误。成功后由调用者负责 close()。"""
    try:
        await call.start()
        yield
    except BaseException as e:
        call.status = "cancelled" if isinstance(e, asyncio.CancelledError) else "error"
        await asyncio.shield(call.close())
        if isinstance(e, claude.BadRequest):
            raise ApiError(400, str(e)) from e
        if isinstance(e, anthropic.APIStatusError):
            log.warning("anthropic %s: %s", e.status_code, e.message)
            status = 502 if e.status_code in (401, 403) else e.status_code  # 网关自己的密钥问题，不是调用方的
            raise ApiError(status, f"{call.model.name}：{e.message}", "upstream_error") from e
        if isinstance(e, (httpx.HTTPError, anthropic.APIConnectionError)):
            log.warning("%s: %s", call.model.provider.name, repr(e))
            raise ApiError(502, f"{call.model.provider.name} 连接失败", "upstream_unavailable") from e
        raise


async def upstream(call: Call, path: str, headers: dict | None = None, **kw) -> httpx.Response:
    p = call.model.provider
    h = {**(headers or {})}
    if p.type == "anthropic":
        h["x-api-key"] = p.api_key
    elif p.api_key:
        h["Authorization"] = f"Bearer {p.api_key}"
    http: httpx.AsyncClient = app.state.http
    r = await http.send(http.build_request("POST", f"{p.base_url}{path}", headers=h, **kw), stream=True)
    call.on_close(r.aclose)
    if r.status_code >= 400:
        text = (await r.aread()).decode(errors="replace")[:500]
        log.warning("%s %s: %s", p.name, r.status_code, text)
        status = 502 if r.status_code in (401, 403) or r.status_code >= 500 else r.status_code
        raise ApiError(status, f"{call.model.name}：{text}", "upstream_error")
    return r


def note_usage(call: Call, u: dict | None) -> None:
    if not u:
        return
    # 流式的 Anthropic 用量分两次给出，且是累计值
    inp = sum(u.get(k) or 0 for k in ("prompt_tokens", "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    call.input_tokens = max(call.input_tokens, inp)
    call.output_tokens = max(call.output_tokens, u.get("completion_tokens") or u.get("output_tokens") or 0)


# ── 接口 ────────────────────────────────────────────────────────────


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/v1/models")
async def models(req: Request):
    client = authenticate(req)
    out = []
    for name in client.models:
        m: Model = app.state.cfg.models[name]
        out.append({"id": name, "object": "model", "owned_by": m.provider.name, "kind": m.kind, "paid": m.provider.paid,
                    "available": not (m.provider.type == "anthropic" and not m.provider.api_key)})
    return {"object": "list", "data": out}


@app.get("/v1/usage")
async def usage(req: Request):
    client = authenticate(req)
    return {"client": client.name, "today": app.state.usage.today(client.name),
            "paid_tokens_today": app.state.usage.paid_today(client.name), "paid_tokens_per_day": client.paid_tokens_per_day}


def sse(obj: dict) -> bytes:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode()


@app.post("/v1/chat/completions")
async def chat(req: Request):
    client = authenticate(req)
    body = await read_json(req)
    m = pick_model(client, body.get("model"), "chat")
    body = {**m.defaults, **body}
    stream = bool(body.get("stream"))
    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    call = Call(client, m, "chat")

    if m.provider.type == "anthropic":
        async with running(call):
            params = claude.to_anthropic(body, m.model, app.state.replies)
            cc = claude.ClaudeCall(app.state.claude[m.provider.name], params, m.name, app.state.replies)

            async def finish():
                call.input_tokens, call.output_tokens = cc.input_tokens, cc.output_tokens
                await cc.close()
            call.on_close(finish)
            await cc.open()
            if not stream:
                out = await cc.message()
        if not stream:
            await call.close()
            return out

        async def events():
            async for c in cc.chunks(include_usage):
                yield sse(c)
            yield b"data: [DONE]\n\n"
        return CallStream(call, events(), "text/event-stream")

    body["model"] = m.model
    if stream:
        body["stream_options"] = {**(body.get("stream_options") or {}), "include_usage": True}  # 网关总要记录用量
    async with running(call):
        r = await upstream(call, "/chat/completions", json=body)
        if not stream:
            data = json.loads(await r.aread())
            note_usage(call, data.get("usage"))
    if not stream:
        await call.close()
        return JSONResponse(data)

    async def lines():
        async for line in r.aiter_lines():
            if not line:
                continue
            if '"usage"' in line and line.startswith("data: {"):
                ev = json.loads(line[6:])
                note_usage(call, ev.get("usage"))
                if not ev.get("choices") and not include_usage:
                    continue  # 调用方没有要求用量：不能多给它一个 choices 为空的块
            yield (line + "\n\n").encode()
    return CallStream(call, lines(), "text/event-stream")


@app.post("/v1/messages")
async def messages(req: Request):
    client = authenticate(req)
    body = await read_json(req)
    m = pick_model(client, body.get("model"), "chat")
    body["model"] = m.model
    headers = {k: v for k in ("anthropic-version", "anthropic-beta") if (v := req.headers.get(k))}
    headers.setdefault("anthropic-version", "2023-06-01")
    call = Call(client, m, "messages")
    async with running(call):
        r = await upstream(call, "/v1/messages" if m.provider.type == "anthropic" else "/messages", headers, json=body)
        if not body.get("stream"):
            data = json.loads(await r.aread())
            note_usage(call, data.get("usage"))
    if not body.get("stream"):
        await call.close()
        return JSONResponse(data)

    async def lines():
        async for line in r.aiter_lines():
            if '"usage"' in line and line.startswith("data: {"):
                ev = json.loads(line[6:])
                note_usage(call, ev.get("usage") or (ev.get("message") or {}).get("usage"))
            yield (line + "\n").encode()
    return CallStream(call, lines(), "text/event-stream")


@app.post("/v1/embeddings")
async def embeddings(req: Request):
    client = authenticate(req)
    body = await read_json(req)
    m = pick_model(client, body.get("model"), "embedding")
    call = Call(client, m, "embeddings")
    async with running(call):
        data = json.loads(await (await upstream(call, "/embeddings", json={**body, "model": m.model})).aread())
        note_usage(call, data.get("usage"))
    await call.close()
    return JSONResponse(data)


@app.post("/v1/audio/transcriptions")
async def transcriptions(req: Request):
    client = authenticate(req)
    if int(req.headers.get("content-length") or MAX_BODY + 1) > MAX_BODY:
        raise ApiError(413, "音频超过 50 MB，或请求没有注明长度")
    async with req.form() as form:
        file = form.get("file")
        if file is None or isinstance(file, str):
            raise ApiError(400, "缺少 file")
        m = pick_model(client, form.get("model") or "stt", "stt")
        files = {"file": (file.filename or "audio.wav", await file.read(), file.content_type or "application/octet-stream")}
        fields = {k: v for k, v in form.items() if isinstance(v, str)} | {"model": m.model}
    call = Call(client, m, "transcriptions")
    async with running(call):
        r = await upstream(call, "/audio/transcriptions", data=fields, files=files)
        content = await r.aread()
    await call.close()
    return StreamingResponse(iter([content]), media_type=r.headers.get("content-type"))


@app.post("/v1/audio/speech")
async def speech(req: Request):
    client = authenticate(req)
    body = await read_json(req)
    m = pick_model(client, body.get("model") or "tts", "tts")
    call = Call(client, m, "speech")
    async with running(call):
        r = await upstream(call, "/audio/speech", json=tts.speech_body(m, body))
    return CallStream(call, r.aiter_raw(), r.headers.get("content-type", "application/octet-stream"))


@app.websocket("/v1/duplex")
async def duplex(ws: WebSocket):
    """全双工语音：鉴权后把两边的消息原样转发（协议见 duplex-ai/agent/agent.py）。正忙时直接拒绝，不排队。"""
    try:
        client = authenticate(ws)
        m = pick_model(client, ws.query_params.get("model") or "duplex", "duplex")
        call = Call(client, m, "duplex")
        if call.gate.full():
            raise ApiError(409, f"{m.name} 正忙：同一时间只能有 {call.gate.limit} 路通话", "busy")
    except ApiError as e:
        await ws.send_denial_response(error_response(e))
        return
    await call.start()          # 有空位，不会等待
    up = None
    try:
        try:
            up = await websockets.connect(m.provider.base_url, max_size=None, ping_interval=None, compression=None)
        except (OSError, asyncio.TimeoutError, websockets.WebSocketException) as e:
            call.status = "error"
            log.warning("%s: %r", m.provider.name, e)
            await ws.send_denial_response(error_response(ApiError(502, f"{m.provider.name} 连接失败", "upstream_unavailable")))
            return
        await ws.accept()

        async def to_model() -> None:
            while (msg := await ws.receive())["type"] == "websocket.receive":
                await up.send(msg["text"] if msg.get("text") is not None else msg["bytes"])

        async def to_client() -> None:
            async for msg in up:
                call.saw_output()
                await (ws.send_text(msg) if isinstance(msg, str) else ws.send_bytes(msg))

        a, b = asyncio.create_task(to_model()), asyncio.create_task(to_client())
        try:
            await asyncio.wait({a, b}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (a, b):
                t.cancel()
            await asyncio.gather(a, b, return_exceptions=True)
        if up.close_code is not None and up.close_code not in (1000, 1001):
            call.status = "error"
            log.warning("%s 断开（%s）", m.provider.name, up.close_code)
        try:
            await ws.close(1011 if call.status == "error" else 1000)
        except (RuntimeError, WebSocketDisconnect):
            pass                # 对方已经断开
    finally:
        try:
            if up:
                await up.close()
        finally:                # 处理过程被取消时也要释放名额
            await asyncio.shield(call.close())


def listen(addrs: list[str], port: int) -> list[socket.socket]:
    out = []
    for a in dict.fromkeys(addrs):
        # 必须写明 IPPROTO_TCP：asyncio 据此设置 TCP_NODELAY，否则小响应会多等约 40 ms
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if sys.platform == "linux":     # IP_FREEBIND：开机时 Tailscale 等地址还没就绪也能先监听
            s.setsockopt(socket.IPPROTO_IP, 15, 1)
        s.bind((a, port))
        out.append(s)
    return out


if __name__ == "__main__":
    # 只监听本机、局域网和 Tailscale 的 IPv4（GATEWAY_BIND），不监听 IPv6：公网访问不到
    binds = ["127.0.0.1", *[a.strip() for a in os.environ.get("GATEWAY_BIND", "").split(",") if a.strip()]]
    port = int(os.environ.get("PORT", "50004"))
    log.info("监听 %s 端口 %d", "、".join(binds), port)
    server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning", timeout_graceful_shutdown=10))
    asyncio.run(server.serve(sockets=listen(binds, port)))
