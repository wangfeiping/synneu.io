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


def looks_left() -> int | None:
    """今天还能识图几次；没有次数限制、或者查不到时是 None。"""
    try:
        r = httpx.get(f"{GATEWAY_URL}/usage", headers=HEADERS, timeout=5)
        return r.json()["requests_left"].get(VISION_MODEL)
    except (httpx.HTTPError, ValueError, KeyError, AttributeError):
        return None


def ask_image_sync(png: bytes | list[bytes], prompt: str, **params) -> str:
    """让视觉模型看图回答（同步，供工具线程调用）。"""
    if not VISION_MODEL:
        raise RuntimeError("没有配置视觉模型")
    images = [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(p).decode()}}
              for p in (png if isinstance(png, list) else [png])]
    body = {"model": VISION_MODEL, **params, "messages": [{"role": "user", "content": [
        *images, {"type": "text", "text": prompt}]}]}
    r = httpx.post(f"{GATEWAY_URL}/chat/completions", json=body, headers=HEADERS, timeout=300)
    if r.status_code != 200:
        raise _error(r.content, r.status_code)
    return (r.json()["choices"][0]["message"].get("content") or "").strip()


def describe_image_sync(png: bytes) -> str:
    """用视觉模型描述截图。"""
    try:
        return ask_image_sync(png, f"简要描述“{DISPLAY_NAME}”的这张屏幕截图：有哪些窗口/应用，主要内容是什么。用中文，不超过 150 字。")
    except Exception as e:
        return f"（视觉模型调用失败：{e}）"


def transcribe_sync(wav: bytes, language: str = "auto") -> str:
    """听写一段录音（同步，供工具线程调用）。"""
    r = httpx.post(f"{GATEWAY_URL}/audio/transcriptions", data={"model": "stt", "language": language},
                   files={"file": ("a.wav", wav, "audio/wav")}, headers=HEADERS, timeout=60)
    if r.status_code != 200:
        raise _error(r.content, r.status_code)
    return (r.json().get("text") or "").strip()
