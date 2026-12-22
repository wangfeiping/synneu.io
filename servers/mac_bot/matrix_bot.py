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
import signal
import json
import logging
import re
import time
from dataclasses import dataclass, field
from urllib.parse import quote

import httpx

import mac_tools
import claude_bridge
import zc_bridge
from zc_bridge import STOP_RE, USE_ZEROCLAW, console, permission_action, tool_action
from zeroclaw_client import Permission, SessionStore, ToolCall, TurnHandlers, ZeroClaw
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


# ── BRAIN=zeroclaw：mac_bot 只收发文字，理解和执行交给 ZeroClaw ─────────────────

@dataclass
class ZcTurn:
    sid: str | None
    perm: asyncio.Future | None = None  # 等待用户回复「确认 / 取消」
    queued: list[tuple[str, str]] = field(default_factory=list)  # 进行中收到的新消息，做完当前任务后依次处理


zc = ZeroClaw() if USE_ZEROCLAW else None
zc_sessions = SessionStore(STATE_DIR / "zeroclaw-sessions.json")
zc_turns: dict[str, ZcTurn] = {}


async def zc_handle(room_id: str, sender: str, body: str) -> None:
    turn = zc_turns.get(room_id)
    if turn:
        # 有任务在进行：回复确认 / 取消，或者发「停」中断
        if turn.perm and not turn.perm.done():
            if CONFIRM_RE.match(body):
                turn.perm.set_result(True)
                return
            if CANCEL_RE.match(body):
                turn.perm.set_result(False)
                return
        if STOP_RE.match(body):
            if turn.perm and not turn.perm.done():
                turn.perm.set_result(None)
            await zc.cancel(turn.sid or "")
            await mx.send_text(room_id, "⏹ 已中断（已经执行完的步骤不会撤销）。", notice=True)
            await console.note("⏹ 用户中断")
            return
        turn.queued.append((sender, body))
        await mx.send_text(room_id, "（上一个任务还在进行，这条做完后接着处理；发「停」可以中断）", notice=True)
        return
    if CONFIRM_RE.match(body) or CANCEL_RE.match(body) or STOP_RE.match(body):
        # 没有等待确认的操作时，单独的「确认 / 取消 / 停」不当作新请求发给 ZeroClaw（否则模型可能把它理解成批准之前的操作）
        await mx.send_text(room_id, "当前没有等待确认或正在进行的操作。", notice=True)
        return

    turn = zc_turns[room_id] = ZcTurn(sid=zc_sessions.get(room_id))
    try:
        await zc_run(room_id, turn, sender, body)
        while turn.queued:
            sender, body = turn.queued.pop(0)
            await zc_run(room_id, turn, sender, body)
    finally:
        zc_turns.pop(room_id, None)


async def zc_run(room_id: str, turn: ZcTurn, sender: str, body: str) -> None:
    chunks: list[str] = []

    async def on_tool_start(tc: ToolCall) -> None:
        if tc.kind == "think" or zc_bridge.rejected(tc, denied):  # 内部事件（如 turn-cancelled）/ 用户已拒绝、没有执行
            return
        await mx.send_text(room_id, f"🔧 {tool_action(tc)}", notice=True, **{"io.synneu.tool": {"zeroclaw": tc.title}})
        await console.tool_start(tc, "文字")
        log.info("zeroclaw tool %s: %s", tc.kind, tc.title[:200])

    tools_done: list[ToolCall] = []
    denied: set[str] = set()  # 用户拒绝的命令（ZeroClaw 仍会为它们发工具事件）

    async def on_tool_end(tc: ToolCall) -> None:
        if tc.kind != "think" and not zc_bridge.rejected(tc, denied):
            tools_done.append(tc)
            await console.tool_end(tc)

    async def on_permission(p: Permission) -> bool | None:
        action = permission_action(p)
        turn.perm = asyncio.get_running_loop().create_future()
        await mx.send_text(room_id, f"⚠️ 需要确认：{action}\n回复「确认」执行，「取消」放弃。", notice=True,
                           **{"io.synneu.confirm": True})
        try:
            ok = await asyncio.wait_for(turn.perm, PENDING_TTL)
        except asyncio.TimeoutError:
            ok = None
            await mx.send_text(room_id, "（等待确认超时，已放弃这个操作）", notice=True)
        if ok is True:
            denied.difference_update(zc_bridge.denied_keys(p))
        else:
            denied.update(zc_bridge.denied_keys(p))
        if ok is False:
            await mx.send_text(room_id, "已取消。", notice=True)
        turn.perm = None
        return ok

    text = body if is_dm(room_id) else f"[{sender}] {body}"
    await mx.typing(room_id, True)
    try:
        handlers = TurnHandlers(on_text=chunks.append, on_tool_start=on_tool_start, on_tool_end=on_tool_end,
                                on_permission=on_permission)
        sid, result = await zc.prompt(turn.sid, text, handlers)
        turn.sid = sid
        if result.get("stopReason") != "cancelled" and zc_bridge.needs_nudge("".join(chunks), bool(tools_done or denied)):
            log.warning("no tool called, nudging: %s", "".join(chunks)[:100])
            chunks.clear()
            _, result = await zc.prompt(sid, zc_bridge.NUDGE, handlers)
        zc_sessions.set(room_id, sid)
        content = result.get("content")
        if isinstance(content, list):  # ACP 内容块
            content = "".join(c.get("text", "") for c in content if isinstance(c, dict))
        reply = zc_bridge.clean_reply(content or "".join(chunks))
        log.info("zeroclaw turn done: stop=%s, reply=%d chars, tools=%d",
                 result.get("stopReason"), len(reply), len(tools_done))
        if result.get("stopReason") == "cancelled":
            if reply:
                await mx.send_text(room_id, reply + "\n（已中断）")
        elif reply:
            await mx.send_text(room_id, reply)
        elif tools_done:
            # 模型执行完没有给出文字说明：至少告诉用户结果，避免没有回音
            last = tools_done[-1]
            ok = "已完成" if last.status == "completed" else f"结束（{last.status}）"
            await mx.send_text(room_id, f"✅ {tool_action(last)} —— {ok}。")
        else:
            await mx.send_text(room_id, "（ZeroClaw 没有给出回答）", notice=True)
    except Exception as e:
        if tools_done and "invalid semantic completion" in str(e):
            # 小模型有时把最终回答写进“思考”而不是回答里，ZeroClaw 报错；操作其实已经做完，告诉用户结果
            log.warning("zeroclaw: empty final answer after %d tool(s): %s", len(tools_done), e)
            last = tools_done[-1]
            ok = "已完成" if last.status == "completed" else f"结束（{last.status}）"
            await mx.send_text(room_id, f"✅ {tool_action(last)} —— {ok}。")
        else:
            log.exception("zeroclaw turn failed")
            await mx.send_text(room_id, f"⚠️ ZeroClaw 出错了：{e}", notice=True)
    finally:
        await mx.typing(room_id, False)


# ── 工具调用循环 ─────────────────────────────────────────────────────


async def run_tool(room_id: str, name: str, args: dict) -> str:
    # 工具日志里带上调用参数：之后作为对话历史里的工具调用记录（见 history()）
    await mx.send_text(room_id, f"🔧 {mac_tools.describe_action(name, args)}", notice=True,
                       **{"io.synneu.tool": {"name": name, "args": args}})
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


# 用户明确写出了要执行的命令（“在终端执行 date”“运行：ls -la”），就按原样执行，不让模型改写
EXPLICIT_CMD_RE = re.compile(r"(?:在终端|终端里|终端中)?(?:执行|运行)(?:命令)?[：:\s]+`?([A-Za-z./~][^`\n]*?)`?\s*$")


def explicit_command(messages: list[dict]) -> str | None:
    last = next((m for m in reversed(messages) if m.get("role") == "user"), None)
    if not last or last["content"].startswith("（系统提示"):
        return None
    m = EXPLICIT_CMD_RE.search(last["content"].strip())
    return m.group(1).strip() if m else None


async def agent_loop(room_id: str, messages: list[dict], used_tool: bool = False) -> None:
    wanted = None if used_tool else explicit_command(messages)
    nudged = force = False
    for _ in range(MAX_STEPS):
        msg = await chat_completion(messages, tools=mac_tools.openai_tools(), tool_choice="required" if force else None)
        force = False
        calls = msg.get("tool_calls") or []
        if not calls:
            text = (msg.get("content") or "").strip() or "（完成）"
            if not used_tool and not nudged and CLAIM_RE.search(text):
                # 没调用工具却声称已执行：纠正一次，让模型真正调用工具
                log.warning("hallucinated action, nudging: %s", text[:100])
                # 不把编造的回答放进上下文，只追加提示后重试；同时请求强制调用工具（Ollama 目前会忽略 tool_choice）
                nudged = force = True
                messages.append({"role": "user", "content": "（系统提示：上一条请求需要调用工具来完成，不能直接给出结果。"
                                 "请现在调用相应的工具；如果确实做不到，就如实简短说明原因。）"})
                continue
            await mx.send_text(room_id, text)
            return
        if wanted and not used_tool and len(calls) == 1 and calls[0]["function"]["name"] == "run_shell":
            args = json.loads(calls[0]["function"].get("arguments") or "{}")
            if args.get("command", "").strip() != wanted:
                log.warning("model changed explicit command %r → %r; using the user's", wanted, args.get("command"))
                args["command"] = wanted
                calls[0]["function"]["arguments"] = json.dumps(args, ensure_ascii=False)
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
        await agent_loop(room_id, p.messages, used_tool=True)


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


def _tool_call_from_notice(c: dict) -> tuple[str, dict] | None:
    """从工具日志还原 (工具名, 参数)。新日志直接带参数；旧日志（值为 True）从文字里解析。"""
    t = c.get("io.synneu.tool")
    if isinstance(t, dict) and t.get("name"):
        return t["name"], t.get("args") or {}
    body = c.get("body", "").removeprefix("🔧 ").strip()
    if body.startswith("在终端执行："):
        return "run_shell", {"command": body.removeprefix("在终端执行：")}
    if body.startswith("执行 AppleScript："):
        return "run_applescript", {"script": body.removeprefix("执行 AppleScript：").strip()}
    if body.startswith("退出应用："):
        return "quit_app", {"name": body.removeprefix("退出应用：")}
    name, _, rest = body.partition(" ")
    if name in mac_tools.EXECUTORS or name == "screenshot":
        try:
            return name, json.loads(rest or "{}")
        except ValueError:
            return None
    return None


async def history(room_id: str) -> list[dict]:
    res = await mx.get(f"/_matrix/client/v3/rooms/{quote(room_id)}/messages", dir="b", limit=HISTORY_LIMIT * 3)
    latest: dict[str, str] = {}
    order: list[tuple[str, str]] = []
    for ev in reversed(res.get("chunk", [])):
        c = ev.get("content", {})
        if ev.get("type") != "m.room.message" or c.get("msgtype") not in ("m.text", None):
            continue  # 跳过 notice（工具日志、确认提示）、图片等
        if c.get("io.synneu.tool"):
            call = _tool_call_from_notice(c)
            if call:
                order.append((ev["event_id"], "tool"))
                latest[ev["event_id"]] = call
            continue
        if any(k.startswith("io.synneu.") for k in c):
            continue  # 通话记录、确认提示等系统消息不进入对话上下文
        rel = c.get("m.relates_to", {})
        if rel.get("rel_type") == "m.replace":
            latest[rel.get("event_id", "")] = c.get("m.new_content", c).get("body", "")
            continue
        latest[ev["event_id"]] = c.get("body", "")
        order.append((ev["event_id"], ev["sender"]))
    msgs = []
    for eid, sender in order[-HISTORY_LIMIT:]:
        if sender == "tool":
            # 工具调用记录：让模型看到“调用工具 → 回答”的完整过程，否则它会模仿历史里“直接回答”的样子编造结果
            name, args = latest[eid]
            cid = "h" + eid[1:9]
            msgs.append({"role": "assistant", "content": "", "tool_calls": [
                {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]})
            msgs.append({"role": "tool", "tool_call_id": cid, "content": "（已执行，结果见后面的回答）"})
            continue
        body = latest[eid].strip()
        if not body or CONFIRM_RE.match(body) or CANCEL_RE.match(body):
            continue
        if sender == MX_USER:
            # 只保留紧跟在工具调用之后的回答。没有工具调用的回答可能是编造的结果或“请自己执行”之类的话，
            # 留在历史里会被模型模仿，导致之后不调用工具（实测：全量历史 2/4 次调用工具，过滤后 4/4）
            if msgs and msgs[-1]["role"] == "tool":
                msgs.append({"role": "assistant", "content": body})
        elif sender in ALLOWED_USERS:
            msgs.append({"role": "user", "content": body if is_dm(room_id) else f"[{sender}] {body}"})
    return msgs


# ── 在 tmux 里运行的 Claude Code：转发它的提问 / 确认 / 完成，回复直接送回会话 ─────────────

claude_waiting: dict[str, str] = {}   # 房间 → 正在等你回应的 claude 会话
claude_state = {"last": None}         # 最近有动静的 claude 会话
claude_notified: dict[str, float] = {}
CLAUDE_TO_RE = re.compile(r"^\s*(claude[\w-]*)\s*[:：]\s*(.+)$", re.S | re.I)
CLAUDE_KEY_RE = re.compile(r"^\s*([1-9]|esc)\s*$", re.I)


async def on_claude_event(e: dict) -> None:
    room, sess = claude_bridge.notify_room(), e.get("session")
    if not room or not sess:
        return
    claude_state["last"] = sess
    if e["event"] == "Stop":
        claude_waiting.pop(room, None)
        text = (e.get("last") or "").strip() or claude_bridge.capture(sess, 12)
        if len(text) > 1500:
            text = text[:1500] + "…"
        await mx.send_text(room, f"✅ claude「{sess}」：\n{text}", **{"io.synneu.claude": {"session": sess, "event": "stop"}})
        return
    # 需要回应：确认对话框 / 提问。同一会话 10 秒内只提醒一次（提问时 PreToolUse 和 Notification 都会触发）
    if time.time() - claude_notified.get(sess, 0) < 10:
        return
    claude_notified[sess] = time.time()
    await asyncio.sleep(1.0)  # 等界面画完
    body = claude_bridge.format_questions(e.get("questions")) if e["event"] == "PreToolUse" else ""
    body = body or await asyncio.to_thread(claude_bridge.capture_prompt, sess)
    what = e.get("message") or ("claude 在问你问题" if e["event"] == "PreToolUse" else "claude 在等你回应")
    claude_waiting[room] = sess
    await mx.send_text(
        room, f"🔔 claude「{sess}」：{what}\n\n{body}\n\n回复数字选择（如「1」），「esc」取消；"
              f"或用「claude：要说的话」直接发给它。", notice=True,
        **{"io.synneu.claude": {"session": sess, "event": e["event"]}})


async def claude_reply(room_id: str, body: str) -> bool:
    """你对 claude 的回复：直接送进 tmux 会话（不经过模型）。返回 True 表示已处理。"""
    m = CLAUDE_TO_RE.match(body)
    if m:
        live = await asyncio.to_thread(claude_bridge.sessions)
        name = m.group(1)
        sess = name if name in live else (claude_waiting.get(room_id) or claude_state["last"]
                                          or (live[0] if len(live) == 1 else None))
        if not sess or sess not in live:
            await mx.send_text(room_id, f"没有找到 claude 会话（现有：{'、'.join(live) or '无'}）。", notice=True)
            return True
        await asyncio.to_thread(claude_bridge.send_text, sess, m.group(2).strip())
        claude_waiting.pop(room_id, None)
        await mx.send_text(room_id, f"↪ 已发给 claude「{sess}」", notice=True)
        return True
    sess = claude_waiting.get(room_id)
    k = CLAUDE_KEY_RE.match(body)
    if sess and k:
        key = "Escape" if k.group(1).lower() == "esc" else k.group(1)
        await asyncio.to_thread(claude_bridge.send_key, sess, key)
        claude_waiting.pop(room_id, None)
        await mx.send_text(room_id, f"↪ 已在 claude「{sess}」中选择 {k.group(1)}", notice=True)
        return True
    return False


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
    if sender not in ALLOWED_USERS:
        if time.time() - warned.get(room_id, 0) > 3600:
            warned[room_id] = time.time()
            await mx.send_text(room_id, "抱歉，我只接受指定账号的指令。", notice=True)
        return
    if is_dm(room_id):
        claude_bridge.set_notify_room(room_id)  # claude 的通知发到你最近和 @mac 私聊的房间
    if await claude_reply(room_id, body):
        return
    if USE_ZEROCLAW:
        await zc_handle(room_id, sender, body)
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
        raise SystemExit("ALLOWED_USERS 为空：拒绝启动。请在 .env 里填写允许操作这台机器的账号")
    delay = 5.0
    while True:
        try:
            await mx.login()
            break
        except Exception as e:
            log.warning("login failed (%s), retry in %.0fs", e, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 120)
    log.info("logged in as %s, allowed_users=%s, brain=%s, mac=%s", MX_USER, ALLOWED_USERS, zc_bridge.BRAIN, mac_tools.IS_MAC)
    if zc:
        await zc.ensure_started()
    try:
        await mx.put(f"/_matrix/client/v3/profile/{quote(MX_USER)}/displayname", {"displayname": DISPLAY_NAME})
    except httpx.HTTPError:
        pass

    since_file = STATE_DIR / "since-text"
    since = since_file.read_text().strip() if since_file.exists() else None
    first = since is None
    # 重启（launchctl kickstart、更新代码）时先把正在处理的请求做完再退出，避免用户的消息被吞掉；
    # 退出期间新到的消息不会被确认（since 不再推进），重启后接着处理
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    tasks: set[asyncio.Task] = set()
    claude_watcher = asyncio.create_task(claude_bridge.watch(on_claude_event))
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
            if inviter not in ALLOWED_USERS:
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
                    t = asyncio.create_task(handle(room_id, ev))
                    tasks.add(t)
                    t.add_done_callback(tasks.discard)
        since, first = res["next_batch"], False
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        since_file.write_text(since)
    if tasks:
        log.info("stopping: waiting for %d request(s) in progress", len(tasks))
        await asyncio.wait(tasks, timeout=15)
    claude_watcher.cancel()
    if zc:
        await zc.close()
    log.info("stopped")


if __name__ == "__main__":
    asyncio.run(main())
