"""OpenAI chat completions ↔ Anthropic Messages API。

用官方 SDK 调用原生 Messages API（不用 Anthropic 的 OpenAI 兼容层，它只适合测试）。
和 OpenAI 格式的差别，由这里处理：
  - temperature / top_p 等采样参数当前的 Claude 模型不接受，忽略；reasoning_effort → output_config.effort；
  - 不能强制调用工具：tool_choice 为 required 或指定函数时按 auto 处理；
  - 多步工具调用要把思考内容原样带回，而 OpenAI 格式放不下：按 tool_call id 暂存原始回复，下一步请求时还原。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections import OrderedDict
from typing import AsyncIterator

import anthropic

EFFORT = {"none": "low", "minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}
FINISH = {"end_turn": "stop", "stop_sequence": "stop", "pause_turn": "stop", "tool_use": "tool_calls", "max_tokens": "length",
          "model_context_window_exceeded": "length", "refusal": "content_filter", "schema_enforcement_failed": "content_filter"}
DATA_URL = re.compile(r"^data:(image/[\w.+-]+);base64,(.+)$", re.S)
DEFAULT_MAX_TOKENS = 16000


class BadRequest(ValueError):
    pass


class ReplyCache:
    """tool_call id → Claude 的原始回复内容（含思考块）。只在内存里，用来接续正在进行的工具调用。"""

    def __init__(self, size: int = 500) -> None:
        self.size, self.items = size, OrderedDict()

    def put(self, content: list[dict]) -> None:
        for b in content:
            if b.get("type") == "tool_use":
                self.items[b["id"]] = content
        while len(self.items) > self.size:
            self.items.popitem(last=False)

    def get(self, tool_id: str) -> list[dict] | None:
        return self.items.get(tool_id)


def _blocks(content) -> list[dict]:
    if not content:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    out = []
    for p in content:
        if p.get("type") == "text":
            if p.get("text"):
                out.append({"type": "text", "text": p["text"]})
        elif p.get("type") == "image_url":
            url = p["image_url"]["url"]
            m = DATA_URL.match(url)
            out.append({"type": "image", "source": {"type": "base64", "media_type": m[1], "data": m[2]} if m
                        else {"type": "url", "url": url}})
        else:
            raise BadRequest(f"不支持的内容类型 {p.get('type')}")
    return out


def _arguments(call: dict) -> dict:
    try:
        v = json.loads(call["function"].get("arguments") or "{}")
    except json.JSONDecodeError as e:
        raise BadRequest(f"tool_calls 的 arguments 不是合法 JSON：{e}") from e
    if not isinstance(v, dict):
        raise BadRequest("tool_calls 的 arguments 必须是对象")
    return v


def to_anthropic(body: dict, model: str, cache: ReplyCache) -> dict:
    """OpenAI 请求 → Messages API 参数。"""
    system, msgs = [], []
    source = body.get("messages") or []
    # 最后一条真正的用户消息之后，是正在进行的工具调用：只有这一段需要还原思考内容
    last_user = max((i for i, m in enumerate(source) if m.get("role") == "user"), default=-1)

    def add(role: str, blocks: list[dict]) -> None:
        if not blocks:
            return
        if msgs and msgs[-1]["role"] == role:
            msgs[-1]["content"].extend(blocks)
        else:
            msgs.append({"role": role, "content": list(blocks)})

    for i, m in enumerate(source):
        role = m.get("role")
        if role in ("system", "developer"):
            system += [b["text"] for b in _blocks(m.get("content")) if b["type"] == "text"]
        elif role == "user":
            add("user", _blocks(m.get("content")))
        elif role == "assistant":
            calls = m.get("tool_calls") or []
            original = cache.get(calls[0]["id"]) if calls and i > last_user else None
            add("assistant", original or _blocks(m.get("content")) + [
                {"type": "tool_use", "id": c["id"], "name": c["function"]["name"], "input": _arguments(c)} for c in calls])
        elif role == "tool":
            add("user", [{"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": _blocks(m.get("content"))}])
        else:
            raise BadRequest(f"不支持的角色 {role}")
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    if not msgs or msgs[-1]["role"] != "user":
        raise BadRequest("最后一条消息必须来自用户或工具")

    out: dict = {"model": model, "messages": msgs,
                 "max_tokens": body.get("max_completion_tokens") or body.get("max_tokens") or DEFAULT_MAX_TOKENS}
    if system:
        out["system"] = "\n\n".join(system)
    cfg: dict = {}
    if effort := body.get("reasoning_effort"):
        if effort not in EFFORT:
            raise BadRequest(f"不支持的 reasoning_effort：{effort}")
        cfg["effort"] = EFFORT[effort]
    fmt = body.get("response_format") or {}
    if fmt.get("type") == "json_schema":
        cfg["format"] = {"type": "json_schema", "schema": fmt["json_schema"]["schema"]}
    if cfg:
        out["output_config"] = cfg
    if stop := body.get("stop"):
        out["stop_sequences"] = [stop] if isinstance(stop, str) else stop
    if tools := body.get("tools"):
        out["tools"] = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
                         "input_schema": {"type": "object", **(t["function"].get("parameters") or {})}} for t in tools]
        out["tool_choice"] = {"type": "none" if body.get("tool_choice") == "none" else "auto"}
        if body.get("parallel_tool_calls") is False and out["tool_choice"]["type"] == "auto":
            out["tool_choice"]["disable_parallel_tool_use"] = True
    return out


def _input_tokens(u) -> int:
    return (u.input_tokens or 0) + (u.cache_creation_input_tokens or 0) + (u.cache_read_input_tokens or 0)


class ClaudeCall:
    """一次请求。open() 成功后再开始回应调用方，这样上游的错误能以正确的状态码返回。"""

    def __init__(self, client: anthropic.AsyncAnthropic, params: dict, name: str, cache: ReplyCache) -> None:
        self.name, self.cache = name, cache
        self.id, self.created = f"chatcmpl-{uuid.uuid4().hex[:24]}", int(time.time())
        self.input_tokens = self.output_tokens = 0
        # 安全分类器拒绝时，由服务端换用合适的模型继续（见 Anthropic 文档 refusals-and-fallback）
        self._cm = client.beta.messages.stream(**params, betas=["server-side-fallback-2026-07-01"], fallbacks="default")
        self._stream = None

    async def open(self) -> None:
        self._stream = await self._cm.__aenter__()

    async def close(self) -> None:
        if self._stream is not None:
            await self._cm.__aexit__(None, None, None)

    async def _finish(self):
        msg = await self._stream.get_final_message()
        self.input_tokens, self.output_tokens = _input_tokens(msg.usage), msg.usage.output_tokens or 0
        if msg.stop_reason == "tool_use":
            self.cache.put([b.model_dump(mode="json", exclude_none=True) for b in msg.content])
        return msg

    def _usage(self) -> dict:
        return {"prompt_tokens": self.input_tokens, "completion_tokens": self.output_tokens,
                "total_tokens": self.input_tokens + self.output_tokens}

    async def message(self) -> dict:
        async for _ in self._stream:
            pass
        msg = await self._finish()
        out: dict = {"role": "assistant", "content": "".join(b.text for b in msg.content if b.type == "text") or None}
        # 只有 stop_reason 为 tool_use 时，工具调用才是完整的
        calls = [{"id": b.id, "type": "function", "function": {"name": b.name, "arguments": json.dumps(b.input, ensure_ascii=False)}}
                 for b in msg.content if b.type == "tool_use"] if msg.stop_reason == "tool_use" else []
        if calls:
            out["tool_calls"] = calls
        return {"id": self.id, "object": "chat.completion", "created": self.created, "model": self.name,
                "choices": [{"index": 0, "message": out, "finish_reason": FINISH.get(msg.stop_reason, "stop")}],
                "usage": self._usage()}

    def _chunk(self, delta: dict, finish: str | None = None) -> dict:
        return {"id": self.id, "object": "chat.completion.chunk", "created": self.created, "model": self.name,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

    async def chunks(self, include_usage: bool) -> AsyncIterator[dict]:
        yield self._chunk({"role": "assistant", "content": ""})
        tool_index: dict[int, int] = {}   # 内容块序号 → tool_calls 序号
        async for ev in self._stream:
            if ev.type == "message_start":
                self.input_tokens = _input_tokens(ev.message.usage)
            elif ev.type == "content_block_start" and ev.content_block.type == "tool_use":
                tool_index[ev.index] = len(tool_index)
                yield self._chunk({"tool_calls": [{"index": tool_index[ev.index], "id": ev.content_block.id, "type": "function",
                                                   "function": {"name": ev.content_block.name, "arguments": ""}}]})
            elif ev.type == "content_block_delta":
                if ev.delta.type == "text_delta":
                    self.output_tokens += max(1, len(ev.delta.text) // 2)  # 中途断开时的估算；正常结束会换成准确值
                    yield self._chunk({"content": ev.delta.text})
                elif ev.delta.type == "input_json_delta" and ev.index in tool_index:
                    yield self._chunk({"tool_calls": [{"index": tool_index[ev.index],
                                                       "function": {"arguments": ev.delta.partial_json}}]})
        msg = await self._finish()
        yield self._chunk({}, FINISH.get(msg.stop_reason, "stop"))
        if include_usage:
            yield {**self._chunk({}), "choices": [], "usage": self._usage()}
