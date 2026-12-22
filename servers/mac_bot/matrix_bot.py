"""mac_bot 文字端：以 @mac 的身份加入私有通信网络，用 Ubuntu 上的本地模型理解指令，并操作这台 Mac。

  python matrix_bot.py

规则：
  - 只执行 ALLOWED_USERS 的指令；私聊里每条都回复，群聊里被提到（@mac / 显示名）才回复；
  - 需要确认的操作：bot 发出“⚠️ 需要确认”，你回复「确认」才执行，回复「取消」放弃；
    发其他内容视为放弃并按新消息处理。确认由程序判断，LLM 不能替你确认；
  - 工具执行过程以 m.notice 发到房间（🔧 …），截图以图片发到房间。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from urllib.parse import quote

import httpx

import mac_tools
from common import (
    DISPLAY_NAME, LOCALPART, MX_USER, OTHER_BOTS, ALLOWED_USERS, STATE_DIR, SYSTEM_PROMPT,
    Matrix, chat_completion, describe_image_sync,
)

log = logging.getLogger("mac_bot.text")
MAX_STEPS = 8
HISTORY_LIMIT = 20
PENDING_TTL = 300
CONFIRM_RE = re.compile(r"^\s*(确认|确定|执行|是|是的|好|好的|可以|同意|继续|yes|y|ok|okay)\s*[。.!！]*\s*$", re.I)
# 模型没调用工具却声称做了某个操作（幻觉）
CLAIM_RE = re.compile(r"(已|已经|成功|正在)(在终端)?(执行|运行|打开|关闭|退出|删除|创建|写入|修改|设置|发送|截图|完成)|需要确认|回复「确认」")
CANCEL_RE = re.compile(r"^\s*(取消|不|不要|否|算了|别|放弃|no|n|cancel)\s*[。.!！]*\s*$", re.I)

mx = Matrix("text")
room_members: dict[str, set[str]] = {}
busy: set[str] = set()
warned: dict[str, float] = {}


@dataclass
class Pending:
    messages: list[dict]                 # 截至这次工具调用的对话（含 assistant 的 tool_calls）
    calls: list[dict]                    # 尚未执行的工具调用（第一个就是待确认的）
    created: float = field(default_factory=time.time)


pending: dict[str, Pending] = {}


# ── 工具调用循环 ─────────────────────────────────────────────────────


async def run_tool(room_id: str, name: str, args: dict) -> str:
    await mx.send_text(room_id, f"🔧 {mac_tools.describe_action(name, args)}", notice=True, **{"io.synneu.tool": True})
    result = await asyncio.to_thread(mac_tools.execute, name, args, describe_image_sync)
    if result.image_png:
        try:
            await mx.send_image(room_id, result.image_png)
        except httpx.HTTPError as e:
            log.warning("upload screenshot failed: %s", e)
    log.info("tool %s %s → %s", name, args, result.text[:200])
    return result.text


async def process_calls(room_id: str, messages: list[dict], calls: list[dict]) -> bool:
    """依次执行工具调用。遇到需要确认的就挂起并返回 False。"""
    for i, call in enumerate(calls):
        name = call["function"]["name"]
        try:
            args = json.loads(call["function"].get("arguments") or "{}")
        except json.JSONDecodeError:
            args = {}
        if mac_tools.needs_confirmation(name, args):
            pending[room_id] = Pending(messages=messages, calls=calls[i:])
            # 带 io.synneu.confirm 标记：不进入对话历史，避免模型学着自己“伪造”确认提示
            await mx.send_text(
                room_id,
                f"⚠️ 需要确认：{mac_tools.describe_action(name, args)}\n回复「确认」执行，「取消」放弃。",
                **{"io.synneu.confirm": True},
            )
            return False
        messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": await run_tool(room_id, name, args)})
    return True


async def agent_loop(room_id: str, messages: list[dict]) -> None:
    used_tool = any(m.get("role") == "tool" for m in messages)
    nudged = False
    for _ in range(MAX_STEPS):
        msg = await chat_completion(messages, tools=mac_tools.openai_tools())
        calls = msg.get("tool_calls") or []
        if not calls:
            text = (msg.get("content") or "").strip() or "（完成）"
            if not used_tool and not nudged and CLAIM_RE.search(text):
                # 没调用工具却声称已执行：纠正一次，让模型真正调用工具
                log.warning("hallucinated action, nudging: %s", text[:100])
                nudged = True
                messages.append({"role": "assistant", "content": text})
                messages.append({"role": "user", "content": "（系统提示：你并没有调用任何工具，操作实际上没有执行。"
                                 "请调用相应的工具来完成；如果做不到，就如实说明。）"})
                continue
            await mx.send_text(room_id, text)
            return
        used_tool = True
        messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
        if not await process_calls(room_id, messages, calls):
            return  # 等待用户确认
    await mx.send_text(room_id, "（步骤太多，已停止。可以换个说法再试）", notice=True)


async def resume(room_id: str, p: Pending, approved: bool) -> None:
    first, rest = p.calls[0], p.calls[1:]
    name = first["function"]["name"]
    args = json.loads(first["function"].get("arguments") or "{}")
    if approved:
        result = await run_tool(room_id, name, args)
    else:
        result = "用户拒绝执行这个操作。"
        await mx.send_text(room_id, "已取消。", notice=True)
    p.messages.append({"role": "tool", "tool_call_id": first.get("id", ""), "content": result})
    if not approved:
        for c in rest:
            p.messages.append({"role": "tool", "tool_call_id": c.get("id", ""), "content": "已跳过（用户拒绝了前一个操作）"})
        rest = []
    if await process_calls(room_id, p.messages, rest):
        await agent_loop(room_id, p.messages)


# ── 对话上下文 ───────────────────────────────────────────────────────


def humans(room_id: str) -> set[str]:
    return {u for u in room_members.get(room_id, ()) if u != MX_USER and u.split(":")[0].lstrip("@") not in OTHER_BOTS}


def is_dm(room_id: str) -> bool:
    return len(humans(room_id)) <= 1


def mentioned(body: str, content: dict) -> bool:
    if MX_USER in content.get("m.mentions", {}).get("user_ids", []):
        return True
    low = body.lower()
    return any(n and n.lower() in low for n in (MX_USER, LOCALPART, DISPLAY_NAME))


async def history(room_id: str) -> list[dict]:
    res = await mx.get(f"/_matrix/client/v3/rooms/{quote(room_id)}/messages", dir="b", limit=HISTORY_LIMIT * 3)
    latest: dict[str, str] = {}
    order: list[tuple[str, str]] = []
    for ev in reversed(res.get("chunk", [])):
        c = ev.get("content", {})
        if ev.get("type") != "m.room.message" or c.get("msgtype") not in ("m.text", None):
            continue  # 跳过 notice（工具日志、确认提示）、图片等
        if any(k.startswith("io.synneu.") for k in c):
            continue  # 通话记录、确认提示、工具日志等系统消息不进入对话上下文
        rel = c.get("m.relates_to", {})
        if rel.get("rel_type") == "m.replace":
            latest[rel.get("event_id", "")] = c.get("m.new_content", c).get("body", "")
            continue
        latest[ev["event_id"]] = c.get("body", "")
        order.append((ev["event_id"], ev["sender"]))
    msgs = []
    for eid, sender in order[-HISTORY_LIMIT:]:
        body = latest[eid].strip()
        if not body or CONFIRM_RE.match(body) or CANCEL_RE.match(body):
            continue
        if sender == MX_USER:
            msgs.append({"role": "assistant", "content": body})
        elif sender in ALLOWED_USERS or not ALLOWED_USERS:
            msgs.append({"role": "user", "content": body if is_dm(room_id) else f"[{sender}] {body}"})
    return msgs


async def handle(room_id: str, ev: dict) -> None:
    sender, content = ev["sender"], ev.get("content", {})
    if sender == MX_USER or content.get("msgtype") not in ("m.text", None):
        return
    if content.get("m.relates_to", {}).get("rel_type") == "m.replace" or content.get("io.synneu.voice_transcript"):
        return
    body = content.get("body", "")
    if room_id not in room_members:
        await refresh_members(room_id)
    if sender.split(":")[0].lstrip("@") in OTHER_BOTS and not mentioned(body, content):
        return
    if not (is_dm(room_id) or mentioned(body, content)):
        return
    if ALLOWED_USERS and sender not in ALLOWED_USERS:
        if time.time() - warned.get(room_id, 0) > 3600:
            warned[room_id] = time.time()
            await mx.send_text(room_id, "抱歉，我只接受指定账号的指令。", notice=True)
        return
    if room_id in busy:
        await mx.send_text(room_id, "上一个任务还在进行，请稍等。", notice=True)
        return

    busy.add(room_id)
    await mx.typing(room_id, True)
    try:
        p = pending.pop(room_id, None)
        if p and time.time() - p.created < PENDING_TTL:
            if CONFIRM_RE.match(body):
                await resume(room_id, p, approved=True)
                return
            if CANCEL_RE.match(body):
                await resume(room_id, p, approved=False)
                return
            await mx.send_text(room_id, "（之前待确认的操作已放弃）", notice=True)
        messages = [{"role": "system", "content": SYSTEM_PROMPT}, *await history(room_id)]
        await agent_loop(room_id, messages)
    except Exception as e:
        log.exception("handle failed")
        await mx.send_text(room_id, f"⚠️ 出错了：{e}", notice=True)
    finally:
        busy.discard(room_id)
        await mx.typing(room_id, False)


async def refresh_members(room_id: str) -> None:
    try:
        res = await mx.get(f"/_matrix/client/v3/rooms/{quote(room_id)}/joined_members")
        room_members[room_id] = set(res.get("joined", {}).keys())
    except httpx.HTTPError:
        pass


async def main() -> None:
    if not ALLOWED_USERS:
        log.warning("ALLOWED_USERS 为空：任何人都能让 mac_bot 操作这台 Mac！请在 .env 里设置 ALLOWED_USERS")
    delay = 5.0
    while True:
        try:
            await mx.login()
            break
        except Exception as e:
            log.warning("login failed (%s), retry in %.0fs", e, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 120)
    log.info("logged in as %s, allowed_users=%s, tools=%d, mac=%s", MX_USER, ALLOWED_USERS, len(mac_tools.TOOL_SPECS), mac_tools.IS_MAC)
    try:
        await mx.put(f"/_matrix/client/v3/profile/{quote(MX_USER)}/displayname", {"displayname": DISPLAY_NAME})
    except httpx.HTTPError:
        pass

    since_file = STATE_DIR / "since-text"
    since = since_file.read_text().strip() if since_file.exists() else None
    first = since is None
    while True:
        try:
            res = await mx.get("/_matrix/client/v3/sync", timeout=30000, **({"since": since} if since else {}))
        except Exception as e:
            log.warning("sync failed: %s", e)
            await asyncio.sleep(3)
            continue
        rooms = res.get("rooms", {})
        for room_id, inv in rooms.get("invite", {}).items():
            inviter = next((e["sender"] for e in inv.get("invite_state", {}).get("events", [])
                            if e.get("type") == "m.room.member" and e.get("state_key") == MX_USER), "")
            if ALLOWED_USERS and inviter and inviter not in ALLOWED_USERS:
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
            if first:
                continue
            for ev in events:
                if ev.get("type") == "m.room.message":
                    asyncio.create_task(handle(room_id, ev))
        since, first = res["next_batch"], False
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        since_file.write_text(since)


if __name__ == "__main__":
    asyncio.run(main())
