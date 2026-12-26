"""Gemini 的特殊处理。聊天走它的 OpenAI 兼容接口，语音识别走 Interactions API（兼容接口没有）。

和 OpenAI 格式的差别，由这里处理：
  - 工具调用带签名（tool_calls[].extra_content.google.thought_signature），下一步请求必须带回，否则 400。
    调用方多半会丢掉它：按 tool_call id 暂存，请求时补上；找不到的（网关重启过、bot 自己构造的调用）填官方的跳过值；
  - 流式回答偶尔中途断掉，没有结束标记（实测 ZeroClaw 会因此整轮失败）：收完整再转发，断了就重试；
  - 流式返回工具调用时 finish_reason 是 stop，也可能没有 index：改成 OpenAI 的写法，否则调用方会当作已经说完。
"""

from __future__ import annotations

import base64
from collections import OrderedDict

SKIP = "skip_thought_signature_validator"
CHAT, STT = "/openai/chat/completions", "/interactions"
LIVE = "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"


def _signature(call: dict) -> str | None:
    return ((call.get("extra_content") or {}).get("google") or {}).get("thought_signature")


class Signatures:
    """tool_call id → 签名。只在内存里，用来接续正在进行的工具调用。"""

    def __init__(self, size: int = 2000) -> None:
        self.size, self.items = size, OrderedDict()

    def save(self, calls: list[dict] | None) -> None:
        for c in calls or []:
            if c.get("id") and (s := _signature(c)):
                self.items[c["id"]] = s
        while len(self.items) > self.size:
            self.items.popitem(last=False)

    def restore(self, messages: list[dict]) -> list[dict]:
        out = []
        for m in messages:
            if calls := m.get("tool_calls"):
                calls = [dict(c) for c in calls]
                for i, c in enumerate(calls):
                    # 同时调用几个工具时只有第一个有签名
                    s = _signature(c) or self.items.get(c.get("id")) or (SKIP if i == 0 else None)
                    if s:
                        c["extra_content"] = {"google": {"thought_signature": s}}
                m = {**m, "tool_calls": calls}
            out.append(m)
        return out


class Stream:
    """整理一次流式回答里的每一块。"""

    def __init__(self, signatures: Signatures) -> None:
        self.signatures, self.calls, self.finished = signatures, 0, False

    def fix(self, ev: dict) -> dict:
        for ch in ev.get("choices") or []:
            calls = (ch.get("delta") or {}).get("tool_calls") or []
            self.signatures.save(calls)
            for c in calls:
                c.setdefault("index", self.calls)
                self.calls = max(self.calls, c["index"] + 1)
            self.finished = self.finished or bool(ch.get("finish_reason"))
            if self.calls and ch.get("finish_reason") == "stop":
                ch["finish_reason"] = "tool_calls"
        return ev


def stt_body(model: str, audio: bytes, mime: str) -> dict:
    return {"model": model, "input": [{"type": "audio", "data": base64.b64encode(audio).decode(), "mime_type": mime}]}


def stt_text(data: dict) -> str:
    return "".join(c.get("text") or "" for s in data.get("steps") or [] if s.get("type") == "model_output"
                   for c in s.get("content") or [] if c.get("type") == "text").strip()
