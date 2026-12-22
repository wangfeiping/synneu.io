"""调用 model-gateway（所有模型都经过它）。"""

from __future__ import annotations

import base64
import json
from typing import AsyncIterator

import httpx

from core.settings import DISPLAY_NAME, GATEWAY_TOKEN, GATEWAY_URL, LLM_MODEL, VISION_MODEL

HEADERS = {"Authorization": f"Bearer {GATEWAY_TOKEN}"}
TIMEOUT = httpx.Timeout(300, connect=10)


def _error(raw: bytes, status: int) -> RuntimeError:
    try:
        return RuntimeError(json.loads(raw)["error"]["message"])
    except (ValueError, KeyError, TypeError):
        return RuntimeError(f"模型网关返回 {status}")


async def stream_chat(messages: list[dict], model: str = LLM_MODEL) -> AsyncIterator[str]:
    body = {"model": model, "messages": messages, "stream": True}
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        async with c.stream("POST", f"{GATEWAY_URL}/chat/completions", json=body, headers=HEADERS) as r:
            if r.status_code != 200:
                raise _error(await r.aread(), r.status_code)
            async for line in r.aiter_lines():
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                ev = json.loads(line[6:])
                if "error" in ev:
                    raise RuntimeError(ev["error"]["message"])
                if text := ev["choices"][0].get("delta", {}).get("content"):
                    yield text


async def chat(messages: list[dict], tools: list[dict] | None = None, model: str = LLM_MODEL,
               tool_choice: str | None = None) -> dict:
    """非流式，返回 assistant 消息（可能带 tool_calls）。"""
    body: dict = {"model": model, "messages": messages}
    if tools:
        body["tools"] = tools
        if tool_choice:
            body["tool_choice"] = tool_choice
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        r = await c.post(f"{GATEWAY_URL}/chat/completions", json=body, headers=HEADERS)
        if r.status_code != 200:
            raise _error(r.content, r.status_code)
        return r.json()["choices"][0]["message"]


def describe_image_sync(png: bytes) -> str:
    """用视觉模型描述截图（同步，供工具线程调用）。"""
    if not VISION_MODEL:
        return "（没有配置视觉模型，无法描述屏幕内容）"
    url = "data:image/png;base64," + base64.b64encode(png).decode()
    body = {"model": VISION_MODEL, "messages": [{"role": "user", "content": [
        {"type": "text", "text": f"简要描述“{DISPLAY_NAME}”的这张屏幕截图：有哪些窗口/应用，主要内容是什么。用中文，不超过 150 字。"},
        {"type": "image_url", "image_url": {"url": url}},
    ]}]}
    try:
        r = httpx.post(f"{GATEWAY_URL}/chat/completions", json=body, headers=HEADERS, timeout=300)
        r.raise_for_status()
        return (r.json()["choices"][0]["message"].get("content") or "").strip()
    except Exception as e:
        return f"（视觉模型调用失败：{e}）"
