"""synneu 文字 AI 账号：一个极简 Matrix bot，直接使用 Client-Server API（不依赖 SDK）。

行为：
  - 自动接受邀请；
  - 私聊（房间里只有自己和一个人）：每条消息都回复；
  - 群聊：只有被提到（@用户 ID、显示名或本地名）时才回复 → 多人多 AI 群组的基础规则；
  - 不回复其他 AI 的消息（除非被明确提到），避免 AI 之间无限对话；
  - 流式输出：先发一条消息，再用 m.replace 编辑逐步追加内容；
  - 上下文：每次从房间拉取最近的消息作为对话历史（无状态，重启不丢）。

后端（BACKEND）：
  openai     任何 OpenAI 兼容接口（Ollama / vLLM / llama.cpp ...）
  anthropic  Anthropic Messages API（Claude）
"""

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from urllib.parse import quote

import httpx

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ai-bot")
logging.getLogger("httpx").setLevel(logging.WARNING)

HS = os.environ.get("HOMESERVER_URL", "http://127.0.0.1:50000").rstrip("/")
USER = os.environ["MATRIX_USER"]
PASSWORD = os.environ.get("MATRIX_PASSWORD", "")
BACKEND = os.environ.get("BACKEND", "openai")
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "http://127.0.0.1:11434/v1").rstrip("/")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "none")
LLM_MODEL = os.environ.get("LLM_MODEL", "qwen3.5:9b")
LLM_EXTRA_BODY = json.loads(os.environ.get("LLM_EXTRA_BODY", "{}") or "{}")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
DISPLAY_NAME = os.environ.get("BOT_DISPLAY_NAME", "")
SYSTEM_PROMPT = os.environ.get("SYSTEM_PROMPT", "你是一个乐于助人的 AI 助手。")
HISTORY_LIMIT = int(os.environ.get("HISTORY_LIMIT", "30"))
EDIT_INTERVAL = float(os.environ.get("EDIT_INTERVAL", "1.0"))
# 其他 AI 账号的 localpart（逗号分隔）；它们的消息不触发回复，除非明确提到本 bot
OTHER_BOTS = {s.strip() for s in os.environ.get("OTHER_BOTS", "qwen,claude,voice,mac").split(",") if s.strip()}
STATE_DIR = Path(os.environ.get("STATE_DIR", "/state"))

LOCALPART = USER.split(":")[0].lstrip("@")


class Matrix:
    def __init__(self) -> None:
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10))
        self.token = ""
        self._txn = int(time.time() * 1000)

    def _h(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"}

    async def login(self) -> None:
        cache = STATE_DIR / "session.json"
        if cache.exists():
            self.token = json.loads(cache.read_text())["access_token"]
            r = await self.http.get(f"{HS}/_matrix/client/v3/account/whoami", headers=self._h())
            if r.status_code == 200:
                return
            log.info("cached token invalid, logging in again")
        r = await self.http.post(
            f"{HS}/_matrix/client/v3/login",
            json={
                "type": "m.login.password",
                "identifier": {"type": "m.id.user", "user": USER},
                "password": PASSWORD,
                "initial_device_display_name": f"ai-bot ({BACKEND})",
            },
        )
        r.raise_for_status()
        self.token = r.json()["access_token"]
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"access_token": self.token}))

    async def get(self, path: str, **params) -> dict:
        r = await self.http.get(f"{HS}{path}", headers=self._h(), params=params)
        r.raise_for_status()
        return r.json()

    async def post(self, path: str, body: dict) -> dict:
        r = await self.http.post(f"{HS}{path}", headers=self._h(), json=body)
        r.raise_for_status()
        return r.json()

    async def put(self, path: str, body: dict) -> dict:
        r = await self.http.put(f"{HS}{path}", headers=self._h(), json=body)
        r.raise_for_status()
        return r.json()

    async def send(self, room_id: str, content: dict, etype: str = "m.room.message") -> str:
        self._txn += 1
        res = await self.put(f"/_matrix/client/v3/rooms/{quote(room_id)}/send/{etype}/{self._txn}", content)
        return res["event_id"]

    async def typing(self, room_id: str, on: bool) -> None:
        try:
            await self.put(
                f"/_matrix/client/v3/rooms/{quote(room_id)}/typing/{quote(USER)}",
                {"typing": on, "timeout": 30000} if on else {"typing": False},
            )
        except httpx.HTTPError:
            pass


mx = Matrix()


# ── LLM 后端（流式） ────────────────────────────────────────────────


async def stream_openai(messages: list[dict]):
    body = {"model": LLM_MODEL, "messages": [{"role": "system", "content": SYSTEM_PROMPT}, *messages],
            "stream": True, **LLM_EXTRA_BODY}
    async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=10)) as c:
        async with c.stream("POST", f"{LLM_BASE_URL}/chat/completions", json=body,
                            headers={"Authorization": f"Bearer {LLM_API_KEY}"}) as r:
            r.raise_for_status()
            async for line in r.aiter_lines():
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                delta = json.loads(line[6:])["choices"][0].get("delta", {})
                if delta.get("content"):
                    yield delta["content"]


async def stream_anthropic(messages: list[dict]):
    # Anthropic 要求 user/assistant 交替且以 user 开头：合并相邻同角色消息
    merged: list[dict] = []
    for m in messages:
        if merged and merged[-1]["role"] == m["role"]:
            merged[-1]["content"] += "\n\n" + m["content"]
        else:
            merged.append(dict(m))
    while merged and merged[0]["role"] != "user":
        merged.pop(0)
    body = {"model": LLM_MODEL, "max_tokens": 4096, "system": SYSTEM_PROMPT, "messages": merged, "stream": True}
    headers = {"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01"}
    async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=10)) as c:
        async with c.stream("POST", "https://api.anthropic.com/v1/messages", json=body, headers=headers) as r:
            if r.status_code != 200:
                raise RuntimeError(f"anthropic {r.status_code}: {(await r.aread()).decode()[:300]}")
            async for line in r.aiter_lines():
                if not line.startswith("data: "):
                    continue
                ev = json.loads(line[6:])
                if ev.get("type") == "content_block_delta" and ev["delta"].get("type") == "text_delta":
                    yield ev["delta"]["text"]


def llm_stream(messages):
    return stream_anthropic(messages) if BACKEND == "anthropic" else stream_openai(messages)


# ── 对话逻辑 ─────────────────────────────────────────────────────────

room_members: dict[str, set[str]] = {}
busy_rooms: set[str] = set()


def humans(room_id: str) -> set[str]:
    """房间里的真人成员（排除自己和其他 AI 账号）。"""
    return {u for u in room_members.get(room_id, ()) if u != USER and u.split(":")[0].lstrip("@") not in OTHER_BOTS}


def is_dm(room_id: str) -> bool:
    # 只有一个真人（可能还有语音助手等其他 AI）：当作私聊，每条都回复
    return len(humans(room_id)) <= 1


def is_mentioned(body: str, content: dict) -> bool:
    mentions = content.get("m.mentions", {}).get("user_ids", [])
    if USER in mentions:
        return True
    names = [USER, LOCALPART] + ([DISPLAY_NAME] if DISPLAY_NAME else [])
    low = body.lower()
    return any(n and n.lower() in low for n in names)


def visible_body(content: dict) -> str:
    """取消息最终文本（编辑过的取新内容），去掉回复引用。"""
    c = content.get("m.new_content", content)
    body = c.get("body", "")
    return re.sub(r"^(> .*\n)+\n?", "", body)


async def history(room_id: str) -> list[dict]:
    res = await mx.get(f"/_matrix/client/v3/rooms/{quote(room_id)}/messages", dir="b", limit=HISTORY_LIMIT * 2)
    latest: dict[str, dict] = {}   # 原事件 ID → 最终内容（处理编辑）
    order: list[tuple[str, str]] = []
    for ev in reversed(res.get("chunk", [])):
        if ev.get("type") != "m.room.message":
            continue
        c = ev.get("content", {})
        rel = c.get("m.relates_to", {})
        if rel.get("rel_type") == "m.replace":
            latest[rel.get("event_id", "")] = c.get("m.new_content", c)
            continue
        if c.get("io.synneu.voice_transcript"):
            continue  # 语音通话记录不进入文字对话上下文
        latest[ev["event_id"]] = c
        order.append((ev["event_id"], ev["sender"]))
    msgs = []
    for eid, sender in order[-HISTORY_LIMIT:]:
        body = visible_body(latest[eid]).strip()
        if not body:
            continue
        if sender == USER:
            msgs.append({"role": "assistant", "content": body})
        else:
            # 群聊里让模型知道是谁在说话
            who = "" if is_dm(room_id) else sender
            msgs.append({"role": "user", "content": f"[{who}] {body}" if who else body})
    return msgs


async def reply(room_id: str) -> None:
    if room_id in busy_rooms:
        return
    busy_rooms.add(room_id)
    try:
        await mx.typing(room_id, True)
        msgs = await history(room_id)
        text, event_id, last_edit = "", None, 0.0
        async for piece in llm_stream(msgs):
            text += piece
            now = time.monotonic()
            if event_id is None and text.strip():
                event_id = await mx.send(room_id, {"msgtype": "m.text", "body": text + " ▍"})
                last_edit = now
            elif event_id and now - last_edit >= EDIT_INTERVAL:
                await edit(room_id, event_id, text + " ▍")
                last_edit = now
        text = text.strip() or "（没有生成内容）"
        if event_id:
            await edit(room_id, event_id, text)
        else:
            await mx.send(room_id, {"msgtype": "m.text", "body": text})
    except Exception as e:
        log.exception("reply failed")
        await mx.send(room_id, {"msgtype": "m.notice", "body": f"⚠️ 出错了：{e}"})
    finally:
        busy_rooms.discard(room_id)
        await mx.typing(room_id, False)


async def edit(room_id: str, event_id: str, text: str) -> None:
    await mx.send(room_id, {
        "msgtype": "m.text",
        "body": "* " + text,
        "m.new_content": {"msgtype": "m.text", "body": text},
        "m.relates_to": {"rel_type": "m.replace", "event_id": event_id},
    })


async def refresh_members(room_id: str) -> None:
    try:
        res = await mx.get(f"/_matrix/client/v3/rooms/{quote(room_id)}/joined_members")
        room_members[room_id] = set(res.get("joined", {}).keys())
    except httpx.HTTPError:
        pass


async def handle_message(room_id: str, ev: dict) -> None:
    sender, content = ev["sender"], ev.get("content", {})
    if sender == USER or content.get("m.relates_to", {}).get("rel_type") == "m.replace":
        return
    if content.get("msgtype") not in ("m.text", None) or content.get("io.synneu.voice_transcript"):
        return
    body = visible_body(content)
    if room_id not in room_members:
        await refresh_members(room_id)
    from_bot = sender.split(":")[0].lstrip("@") in OTHER_BOTS
    mentioned = is_mentioned(body, content)
    if (is_dm(room_id) and not from_bot) or mentioned:
        asyncio.create_task(reply(room_id))


async def main() -> None:
    delay = 5.0
    while True:
        try:
            await mx.login()
            break
        except httpx.HTTPStatusError as e:
            # 429：按服务端给的 retry_after_ms 退避；其他错误（如账号尚未创建）指数退避
            retry_ms = 0
            if e.response.status_code == 429:
                retry_ms = e.response.json().get("retry_after_ms", 0)
            wait = max(retry_ms / 1000, delay)
            log.warning("login failed (%s), retry in %.0fs", e.response.status_code, wait)
            await asyncio.sleep(wait)
            delay = min(delay * 2, 120)
        except Exception as e:
            log.warning("login failed (%s), retry in %.0fs", e, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 120)
    log.info("logged in as %s (backend=%s, model=%s)", USER, BACKEND, LLM_MODEL)
    if DISPLAY_NAME:
        try:
            await mx.put(f"/_matrix/client/v3/profile/{quote(USER)}/displayname", {"displayname": DISPLAY_NAME})
        except httpx.HTTPError:
            pass

    since_file = STATE_DIR / "since"
    since = since_file.read_text().strip() if since_file.exists() else None
    first = since is None  # 首次启动：跳过历史消息，只处理之后的新消息
    while True:
        try:
            params = {"timeout": 30000}
            if since:
                params["since"] = since
            res = await mx.get("/_matrix/client/v3/sync", **params)
        except Exception as e:
            log.warning("sync failed: %s", e)
            await asyncio.sleep(3)
            continue
        rooms = res.get("rooms", {})
        for room_id in rooms.get("invite", {}):
            log.info("joining %s", room_id)
            try:
                await mx.post(f"/_matrix/client/v3/join/{quote(room_id)}", {})
            except httpx.HTTPError as e:
                log.warning("join failed: %s", e)
        for room_id, room in rooms.get("join", {}).items():
            events = room.get("timeline", {}).get("events", [])
            if any(e.get("type") == "m.room.member" for e in events + room.get("state", {}).get("events", [])):
                await refresh_members(room_id)
            if first:
                continue
            for ev in events:
                if ev.get("type") == "m.room.message":
                    await handle_message(room_id, ev)
        since, first = res["next_batch"], False
        since_file.write_text(since)


if __name__ == "__main__":
    asyncio.run(main())
