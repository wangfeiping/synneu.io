import asyncio
import json

import pytest
from conftest import T_BOT, T_CLAUDE, h, script, seen

import app as gateway
from limits import Gate

USER = [{"role": "user", "content": "hi"}]


def events(r):
    return [json.loads(x[6:]) for x in r.text.split("\n\n") if x.startswith("data: {")]


@pytest.mark.parametrize("headers", [{}, h(""), h("wrong"), h("sk-secret"), {"Authorization": "Basic x"}])
def test_auth(gw, headers):
    assert gw.get("/v1/models", headers=headers).status_code == 401
    assert gw.post("/v1/chat/completions", headers=headers, json={"model": "chat-default", "messages": USER}).status_code == 401


def test_models_and_permissions(gw):
    ids = {m["id"]: m for m in gw.get("/v1/models", headers=h(T_CLAUDE)).json()["data"]}
    assert set(ids) == {"claude", "nokey"} and ids["claude"]["available"] and not ids["nokey"]["available"]
    post = lambda t, m, p="chat/completions": gw.post(f"/v1/{p}", headers=h(t), json={"model": m, "messages": USER}).status_code
    assert post(T_CLAUDE, "chat-default") == 404          # 没有权限
    assert post(T_BOT, "real") == 404                     # 实际模型名没有登记
    assert post(T_BOT, "stt") == 400
    assert post(T_CLAUDE, "nokey") == 503
    assert post(T_BOT, "claude") == 429                   # 付费额度默认 0
    assert post(T_BOT, "claude", "messages") == 429
    assert seen == []


def test_openai_stream(gw):
    r = gw.post("/v1/chat/completions", headers=h(T_BOT), json={"model": "chat-default", "messages": USER, "stream": True})
    ev = events(r)
    assert [e["choices"][0]["delta"]["content"] for e in ev] == ["你", "好"]   # 没有多出 choices 为空的块
    assert r.text.endswith("data: [DONE]\n\n")
    assert seen[0]["body"]["model"] == "real" and seen[0]["body"]["reasoning_effort"] == "none"
    assert seen[0]["auth"] is None                        # 不把网关令牌转给上游
    r = gw.post("/v1/chat/completions", headers=h(T_BOT), json={
        "model": "chat-default", "messages": USER, "stream": True, "stream_options": {"include_usage": True}, "reasoning_effort": "low"})
    assert events(r)[-1]["usage"]["prompt_tokens"] == 7 and seen[1]["body"]["reasoning_effort"] == "low"
    u = gw.get("/v1/usage", headers=h(T_BOT)).json()["today"][0]
    assert (u["calls"], u["failed"], u["input_tokens"], u["output_tokens"]) == (2, 0, 14, 6)


def test_openai_plain_and_error(gw):
    ok = gw.post("/v1/chat/completions", headers=h(T_BOT), json={"model": "chat-default", "messages": USER})
    assert ok.json()["choices"][0]["message"]["content"] == "hi"
    for stream in (False, True):
        bad = gw.post("/v1/chat/completions", headers=h(T_BOT),
                      json={"model": "chat-default", "messages": [{"role": "user", "content": "fail"}], "stream": stream})
        assert bad.status_code == 502 and "boom" in bad.json()["error"]["message"]
    assert gateway.app.state.gates["local"].active == 0


def test_audio(gw):
    r = gw.post("/v1/audio/transcriptions", headers=h(T_BOT), files={"file": ("a.wav", b"abc")}, data={"model": "stt", "language": "zh"})
    assert r.json() == {"text": "你好"}
    assert seen[0] == {"path": "stt", "model": "sense", "language": "zh", "bytes": 3}
    r = gw.post("/v1/audio/speech", headers=h(T_BOT), json={"input": "x"})
    assert r.content == b"\x01\x02\x03\x04" and seen[1]["body"] == {"model": "koko", "input": "x", "voice": "50"}


def test_speech_defaults(gw):
    def sent(**body):
        assert gw.post("/v1/audio/speech", headers=h(T_BOT), json=body).status_code == 200
        return seen[-1]["body"]
    assert sent(input="x", voice="default")["voice"] == "50" and sent(input="x", voice="7")["voice"] == "7"
    b = sent(model="clone", input="打开 TikTok", voice="default", response_format="pcm", stream_format="sse")
    assert b == {"model": "q3", "input": "打开 TikTok", "response_format": "pcm", "lang": "zh", "stream_format": "audio", "speaker_ref_b64": "cmVm"}
    assert "stream_format" not in sent(model="clone", input="x", response_format="wav")
    for text, lang in (("Hello, 2026.", "en"), ("明日の会議です", "ja"), ("コーヒー", "ja"), ("안녕", "ko"), ("史蒂夫・乔布斯", "zh")):
        assert sent(model="clone", input=text)["lang"] == lang
    assert sent(model="clone", input="東京駅", lang="ja")["lang"] == "ja"


def test_tts_alias(monkeypatch, tmp_path):
    from config import Config
    src = "providers: {p: {type: openai, base_url: x}}\nclients: {}\nmodels:\n  tts: {alias: '${TTS_MODEL:-a}'}\n  a: {provider: p, model: ma, kind: tts}\n  b: {provider: p, model: mb, kind: tts}\n"
    (f := tmp_path / "c.yaml").write_text(src)
    assert Config.load(f).models["tts"].model == "ma"
    monkeypatch.setenv("TTS_MODEL", "b")
    m = Config.load(f).models["tts"]
    assert (m.name, m.model, m.kind) == ("tts", "mb", "tts")
    monkeypatch.setenv("TTS_MODEL", "nope")
    with pytest.raises(ValueError):
        Config.load(f)


TOOLS = [{"type": "function", "function": {"name": "run", "description": "d", "parameters": {"properties": {"c": {"type": "string"}}}}}]


@pytest.mark.parametrize("stream", [False, True])
def test_claude_tool_loop(gw, stream):
    script.update(stop="tool_use", blocks=[
        {"type": "thinking", "signature": "SIG"}, {"type": "text", "text": "我看看"},
        {"type": "tool_use", "id": "tu_1", "name": "run", "json": ['{"c": ', '"ls"}']}])
    req = {"model": "claude", "stream": stream, "temperature": 0.3, "tool_choice": "required", "tools": TOOLS,
           "messages": [{"role": "system", "content": "S"}, *USER]}
    r = gw.post("/v1/chat/completions", headers=h(T_CLAUDE), json=req)
    assert r.status_code == 200, r.text
    if stream:
        ds = [e["choices"][0] for e in events(r)]
        assert "".join(d["delta"].get("content") or "" for d in ds) == "我看看"
        tc = [d["delta"]["tool_calls"][0] for d in ds if "tool_calls" in d["delta"]]
        assert tc[0]["id"] == "tu_1" and json.loads("".join(t["function"]["arguments"] for t in tc)) == {"c": "ls"}
        assert ds[-1]["finish_reason"] == "tool_calls"
    else:
        c = r.json()["choices"][0]
        assert c["finish_reason"] == "tool_calls" and json.loads(c["message"]["tool_calls"][0]["function"]["arguments"]) == {"c": "ls"}
    b = seen[0]["body"]
    assert "temperature" not in b and b["tool_choice"] == {"type": "auto"} and b["system"] == "S"
    assert b["output_config"] == {"effort": "medium"} and b["tools"][0]["input_schema"]["type"] == "object"
    assert seen[0]["key"] == "sk-secret"

    # 下一步带着工具结果回来：思考块要原样还原
    script.update(stop="end_turn", blocks=[{"type": "text", "text": "完成"}])
    call = {"id": "tu_1", "type": "function", "function": {"name": "run", "arguments": '{"c": "ls"}'}}
    req["messages"] += [{"role": "assistant", "content": "我看看", "tool_calls": [call]},
                        {"role": "tool", "tool_call_id": "tu_1", "content": "a.txt"}]
    gw.post("/v1/chat/completions", headers=h(T_CLAUDE), json=req)
    m = seen[1]["body"]["messages"]
    assert [x["type"] for x in m[1]["content"]] == ["thinking", "text", "tool_use"] and m[1]["content"][0]["signature"] == "SIG"
    assert m[2]["content"][0]["type"] == "tool_result"

    # 两次共 300 token，超过每天 200 的额度
    assert gw.post("/v1/chat/completions", headers=h(T_CLAUDE), json=req).status_code == 429


def test_claude_finish_reasons_and_errors(gw):
    script.update(stop="refusal", blocks=[])
    r = gw.post("/v1/chat/completions", headers=h(T_CLAUDE), json={"model": "claude", "messages": USER})
    assert r.json()["choices"][0]["finish_reason"] == "content_filter"
    for upstream_status, expected in ((401, 502), (400, 400)):
        script["status"] = upstream_status
        r = gw.post("/v1/chat/completions", headers=h(T_CLAUDE), json={"model": "claude", "messages": USER, "stream": True})
        assert r.status_code == expected and "sk-secret" not in r.text
    bad = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
    assert gw.post("/v1/chat/completions", headers=h(T_CLAUDE), json={"model": "claude", "messages": bad}).status_code == 400


def test_messages_passthrough(gw):
    script.update(stop="end_turn", blocks=[{"type": "text", "text": "完成"}])
    r = gw.post("/v1/messages", headers={"x-api-key": T_CLAUDE, "anthropic-version": "2023-06-01"},
                json={"model": "claude", "max_tokens": 9, "messages": USER, "stream": True})
    assert "event: message_stop" in r.text and seen[0]["key"] == "sk-secret" and seen[0]["body"]["model"] == "claude-opus-5-5"
    assert gw.get("/v1/usage", headers=h(T_CLAUDE)).json()["paid_tokens_today"] == 150


def test_image_conversion():
    from claude import ReplyCache, to_anthropic
    url = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    out = to_anthropic({"messages": [{"role": "user", "content": [{"type": "text", "text": "看"}, url]}]}, "m", ReplyCache())
    assert out["messages"][0]["content"][1]["source"] == {"type": "base64", "media_type": "image/png", "data": "AAAA"}


def test_gate_priority():
    async def run():
        g, order = Gate(2, 1), []

        async def job(name, realtime, hold=0.02):
            await g.acquire(realtime)
            order.append(name)
            await asyncio.sleep(hold)
            g.release()
        await asyncio.gather(*(job(n, r) for n, r in (("n1", 0), ("n2", 0), ("rt1", 1), ("rt2", 1), ("n3", 0))))
        assert order[:2] == ["n1", "rt1"] and order.index("rt2") < order.index("n2") < order.index("n3")
        # 排队时取消，不占名额
        await g.acquire(False)
        t = asyncio.create_task(g.acquire(False))
        await asyncio.sleep(0)
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
        g.release()
        assert g.active == 0
        await asyncio.wait_for(g.acquire(False), 1)
    asyncio.run(run())


def test_disconnect_releases_slot(gw):
    """对方中途断开：记为 cancelled，并归还名额。"""
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "POST",
             "path": "/v1/chat/completions", "raw_path": b"", "query_string": b"", "scheme": "http", "server": ("x", 1), "client": ("y", 2),
             "headers": [(b"authorization", f"Bearer {T_BOT}".encode())]}
    body = json.dumps({"model": "chat-default", "stream": True, "messages": [{"role": "user", "content": "slow"}]}).encode()

    async def run():
        got = asyncio.Event()
        first = [True]

        async def receive():
            if first.pop() if first else False:
                return {"type": "http.request", "body": body, "more_body": False}
            await got.wait()
            return {"type": "http.disconnect"}

        async def send(m):
            if m["type"] == "http.response.body" and m.get("body"):
                got.set()
        await asyncio.wait_for(gateway.app(scope, receive, send), 3)
        return gateway.app.state.usage.db.execute("SELECT status FROM calls").fetchall()
    assert gw.portal.call(run) == [("cancelled",)]
    assert gateway.app.state.gates["local"].active == 0


def test_listen_before_address_ready():
    """开机时 Tailscale 的地址可能还没就绪：Linux 上也要能先监听，不能让整个网关起不来。"""
    import sys

    listen = gateway.listen
    if sys.platform != "linux":
        pytest.skip("只有 Linux 支持 IP_FREEBIND")
    socks = listen(["127.0.0.1", "192.0.2.1"], 0)
    assert [s.getsockname()[0] for s in socks] == ["127.0.0.1", "192.0.2.1"]
    for s in socks:
        s.close()
