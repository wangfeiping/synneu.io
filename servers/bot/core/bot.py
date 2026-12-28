"""文字端主循环：登录、同步、判断要不要回应；只聊天的 bot 直接流式回复，能操作本机的交给 agents/host_operator.py。

  - 私聊（房间里只有一个真人）：每条消息都回应；群聊：被提到（@用户 ID、显示名、本地名）才回应；
  - 不回应其他 AI 的消息，除非明确提到本 bot；
  - 能操作本机的 bot 只听指定账号的，也只接受指定账号的邀请。
"""

from __future__ import annotations

import asyncio
import logging
import re
import signal
import time
from urllib.parse import quote

import httpx

from core import gateway
from core.matrix import Matrix
from core.settings import (
    BRAIN, DISPLAY_NAME, LLM_MODEL, LOCALPART, MX_USER, OPERATOR, OTHER_BOTS, ALLOWED_USERS, PROFILE, STATE_DIR, SYSTEM_PROMPT,
)

log = logging.getLogger("bot")
HISTORY_LIMIT = 30
EDIT_INTERVAL = 1.0

mx = Matrix("text")
room_members: dict[str, set[str]] = {}
warned: dict[str, float] = {}


# ── 房间和消息 ───────────────────────────────────────────────────────


async def refresh_members(room_id: str) -> None:
    try:
        res = await mx.get(f"/_matrix/client/v3/rooms/{quote(room_id)}/joined_members")
        room_members[room_id] = set(res.get("joined", {}))
    except httpx.HTTPError:
        pass


def is_bot(user_id: str) -> bool:
    return user_id.split(":")[0].lstrip("@") in OTHER_BOTS


def is_dm(room_id: str) -> bool:
    """只有一个真人（可能还有其他 AI）：当作私聊，每条都回应。"""
    return len([u for u in room_members.get(room_id, ()) if u != MX_USER and not is_bot(u)]) <= 1


def nobody_left(room_id: str) -> bool:
    """真人都退出了（在 App 里删除了会话），只剩 AI。"""
    members = room_members.get(room_id)
    return bool(members) and all(u == MX_USER or is_bot(u) for u in members)


async def close_room(room_id: str, operator) -> None:
    """用户删除了会话：不再往这里发通知，自己也退出。对方再次发起聊天时会新建房间。"""
    if operator:
        operator.room_closed(room_id)
    try:
        await mx.leave(room_id)
        room_members.pop(room_id, None)
        log.info("left %s: no user in it any more", room_id)
    except httpx.HTTPError as e:
        log.warning("leave failed: %s", e)


def is_mentioned(body: str, content: dict) -> bool:
    if MX_USER in content.get("m.mentions", {}).get("user_ids", []):
        return True
    low = body.lower()
    return any(n and n.lower() in low for n in (MX_USER, LOCALPART, DISPLAY_NAME))


def visible_body(content: dict) -> str:
    """消息的最终文字（编辑过的取新内容），去掉回复引用。"""
    return re.sub(r"^(> .*\n)+\n?", "", content.get("m.new_content", content).get("body", ""))


async def recent_messages(room_id: str, limit: int) -> list[tuple[str, str, dict]]:
    """最近的消息，按时间顺序：(事件 ID, 发送人, 最终内容)。编辑已合并到原消息。"""
    res = await mx.get(f"/_matrix/client/v3/rooms/{quote(room_id)}/messages", dir="b", limit=limit)
    latest: dict[str, dict] = {}
    order: list[tuple[str, str]] = []
    for ev in reversed(res.get("chunk", [])):
        if ev.get("type") != "m.room.message":
            continue
        c = ev.get("content", {})
        rel = c.get("m.relates_to", {})
        if rel.get("rel_type") == "m.replace":
            if rel.get("event_id") in latest:
                latest[rel["event_id"]] = c.get("m.new_content", c)
            continue
        latest[ev["event_id"]] = c
        order.append((ev["event_id"], ev["sender"]))
    return [(eid, sender, latest[eid]) for eid, sender in order]


# ── 只聊天的 bot ─────────────────────────────────────────────────────

replying: dict[str, bool] = {}   # 房间 → 回复期间又来了新消息


async def chat_history(room_id: str) -> list[dict]:
    msgs = []
    for _, sender, c in (await recent_messages(room_id, HISTORY_LIMIT * 2))[-HISTORY_LIMIT:]:
        body = visible_body(c).strip()
        if not body or c.get("io.synneu.voice_transcript"):
            continue  # 语音通话记录不进入文字对话
        if sender == MX_USER:
            msgs.append({"role": "assistant", "content": body})
        else:
            msgs.append({"role": "user", "content": body if is_dm(room_id) else f"[{sender}] {body}"})  # 群聊注明是谁说的
    return msgs


async def chat_reply(room_id: str) -> None:
    """流式回复：先发一条消息，再不断编辑它。回复期间来的新消息，回复完接着处理。"""
    if room_id in replying:
        replying[room_id] = True
        return
    replying[room_id] = True
    await mx.typing(room_id, True)
    try:
        while replying[room_id]:
            replying[room_id] = False
            text, event_id, last_edit = "", None, 0.0
            messages = await chat_history(room_id)
            async for piece in gateway.stream_chat([{"role": "system", "content": SYSTEM_PROMPT}, *messages]):
                text += piece
                now = time.monotonic()
                if event_id is None and text.strip():
                    event_id = await mx.send_text(room_id, text + " ▍")
                    last_edit = now
                elif event_id and now - last_edit >= EDIT_INTERVAL:
                    await mx.edit(room_id, event_id, text + " ▍")
                    last_edit = now
            text = text.strip() or "（没有生成内容）"
            if event_id:
                await mx.edit(room_id, event_id, text)
            else:
                await mx.send_text(room_id, text)
    except Exception as e:
        log.exception("reply failed")
        await mx.send_text(room_id, f"⚠️ 出错了：{e}", notice=True)
    finally:
        replying.pop(room_id, None)
        await mx.typing(room_id, False)


# ── 收到消息 ─────────────────────────────────────────────────────────


async def on_message(room_id: str, ev: dict, operator) -> None:
    sender, content = ev["sender"], ev.get("content", {})
    if sender == MX_USER or content.get("msgtype") not in ("m.text", None):
        return
    if content.get("m.relates_to", {}).get("rel_type") == "m.replace" or content.get("io.synneu.voice_transcript"):
        return
    body = visible_body(content)
    if room_id not in room_members:
        await refresh_members(room_id)
    if not is_mentioned(body, content) and (is_bot(sender) or not is_dm(room_id)):
        return
    if operator is None:
        await chat_reply(room_id)
        return
    if sender not in ALLOWED_USERS:
        if time.time() - warned.get(room_id, 0) > 3600:
            warned[room_id] = time.time()
            await mx.send_text(room_id, "抱歉，我只接受指定账号的指令。", notice=True)
        return
    await operator.handle(room_id, sender, body)


async def login() -> None:
    delay = 5.0
    while True:
        try:
            return await mx.login()
        except httpx.HTTPStatusError as e:
            # 429 按服务端给的时间等；其他错误（如账号还没创建）逐渐拉长间隔
            retry = e.response.json().get("retry_after_ms", 0) / 1000 if e.response.status_code == 429 else 0
            wait = max(retry, delay)
            log.warning("login failed (%s), retry in %.0fs", e.response.status_code, wait)
        except Exception as e:
            wait = delay
            log.warning("login failed (%s), retry in %.0fs", e, wait)
        await asyncio.sleep(wait)
        delay = min(delay * 2, 120)


async def main() -> None:
    operator = None
    if BRAIN == "claude":
        from agents import claude_chat as operator
    elif OPERATOR:
        from agents import host_operator as operator  # 只聊天的镜像里没有这个目录
    await login()
    log.info("logged in as %s (profile=%s, model=%s, brain=%s, allowed_users=%s)", MX_USER, PROFILE, LLM_MODEL, BRAIN,
             "、".join(sorted(ALLOWED_USERS)) or "-")
    if operator:
        await operator.start()
    try:
        await mx.put(f"/_matrix/client/v3/profile/{quote(MX_USER)}/displayname", {"displayname": DISPLAY_NAME})
    except httpx.HTTPError:
        pass

    since_file = STATE_DIR / "since-text"
    since = since_file.read_text().strip() if since_file.exists() else None
    first = since is None  # 首次启动跳过历史消息
    # 重启时先把正在处理的请求做完再退出；退出期间新到的消息不确认（since 不推进），重启后接着处理
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    tasks: set[asyncio.Task] = set()
    while not stop.is_set():
        try:
            sync = asyncio.ensure_future(mx.get("/_matrix/client/v3/sync", timeout=30000, **({"since": since} if since else {})))
            stopper = asyncio.ensure_future(stop.wait())
            await asyncio.wait({sync, stopper}, return_when=asyncio.FIRST_COMPLETED)
            stopper.cancel()
            if stop.is_set():
                sync.cancel()
                break
            res = sync.result()
        except Exception as e:
            log.warning("sync failed: %s", e)
            await asyncio.sleep(3)
            continue
        rooms = res.get("rooms", {})
        for room_id, inv in rooms.get("invite", {}).items():
            inviter = next((e["sender"] for e in inv.get("invite_state", {}).get("events", [])
                            if e.get("type") == "m.room.member" and e.get("state_key") == MX_USER), "")
            if operator and inviter not in ALLOWED_USERS:
                log.info("ignore invite to %s from %s", room_id, inviter)
                continue
            try:
                await mx.join(room_id)
                log.info("joined %s (invited by %s)", room_id, inviter)
            except httpx.HTTPError as e:
                log.warning("join failed: %s", e)
        for room_id, room in rooms.get("join", {}).items():
            events = room.get("timeline", {}).get("events", [])
            if any(e.get("type") == "m.room.member" for e in events + room.get("state", {}).get("events", [])):
                await refresh_members(room_id)
                if nobody_left(room_id):
                    await close_room(room_id, operator)
                    continue
            if first:
                continue
            for ev in events:
                if ev.get("type") == "m.room.message":
                    t = asyncio.create_task(on_message(room_id, ev, operator))
                    tasks.add(t)
                    t.add_done_callback(tasks.discard)
        since, first = res["next_batch"], False
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        since_file.write_text(since)
    if tasks:
        log.info("stopping: waiting for %d request(s) in progress", len(tasks))
        await asyncio.wait(tasks, timeout=15)
    if operator:
        await operator.stop()
    log.info("stopped")
