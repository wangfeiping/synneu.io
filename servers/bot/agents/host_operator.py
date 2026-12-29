"""操作本机（文字）：用户的指令 → 本地模型 + tools，或交给 ZeroClaw；并转发 tmux 里 Claude Code 的提问。

由 core/bot.py 调用，进来的消息都已确认来自用户。规则：
  - 需要确认的操作：发出“⚠️ 需要确认”，用户回复「确认」才执行，回复「取消」放弃；
    发其他内容视为放弃并按新消息处理。确认由程序判断，模型不能替用户确认；
  - 工具执行过程以 m.notice 发到房间（🔧 …），截图以图片发到房间；
  - 「停」中断正在执行的操作。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field

import httpx

import tools
from agents import claude_code, connector, zeroclaw_bridge as zc_bridge
from agents.notify import forget_notify_room, notify_room, set_notify_room
from agents.zeroclaw import Permission, SessionStore, ToolCall, TurnHandlers, ZeroClaw
from agents.zeroclaw_bridge import STOP_RE, USE_ZEROCLAW, console, permission_action, tool_action
from core import gateway
from core.bot import is_dm, mx, recent_messages, visible_body
from core.settings import AGENTS, CLAUDE_CODE, MX_USER, ALLOWED_USERS, ROOT, STATE_DIR, SYSTEM_PROMPT, TOOLS
from policy import audit

log = logging.getLogger("bot.operator")
MAX_STEPS = 8
HISTORY_LIMIT = 20
PENDING_TTL = 300
CONFIRM_RE = re.compile(r"^\s*(确认|确定|执行|是|是的|好|好的|可以|同意|继续|yes|y|ok|okay)\s*[。.!！]*\s*$", re.I)
# 模型没调用工具却声称做了某个操作（幻觉）
CLAIM_RE = re.compile(r"(已|已经|成功|正在)(为您|为你|帮您|帮你)?(在[^，。！？\n]{1,12}?)?(执行|运行|打开|关闭|退出|删除|创建|写入|修改|设置|发送|截图|完成|重启|点击|填写|输入|搜索)|需要确认|回复「确认」"
                      r"|请(您|你)?(先)?确认|是否(继续|确认|执行)|我(将|会)(为|帮)(您|你)")
NUDGE = ("（系统提示：上一条请求需要调用工具来完成，不能直接给出结果。"
         "请现在调用相应的工具（需要确认的操作，系统会自动请用户确认，不用口头询问）；如果确实做不到，就如实简短说明原因。）")
CANCEL_RE = re.compile(r"^\s*(取消|不|不要|否|算了|别|放弃|no|n|cancel)\s*[。.!！]*\s*$", re.I)

busy: dict[str, list[tuple[str, str]]] = {}  # 正在处理的房间 → 排队的消息 (发送人, 内容)


@dataclass
class Pending:
    messages: list[dict]                 # 截至这次工具调用的对话（含 assistant 的 tool_calls）
    calls: list[dict]                    # 尚未执行的工具调用（第一个就是待确认的）
    created: float = field(default_factory=time.time)


pending: dict[str, Pending] = {}


# ── brain: zeroclaw：bot 只收发文字，理解和执行交给 ZeroClaw ─────────────────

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
        if zc_bridge.AUTO_APPROVE:
            denied.difference_update(zc_bridge.denied_keys(p))
            audit.record(sender, "文字·zeroclaw", action, "auto")
            return True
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
        audit.record(sender, "文字·zeroclaw", action, {True: "confirmed", False: "cancelled"}.get(ok, "expired"))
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
        if result.get("stopReason") != "cancelled" and zc_bridge.unchecked(tools_done):
            chunks.clear()                # 用命令操作了界面：看过画面再回答
            _, result = await zc.prompt(sid, zc_bridge.CHECK_SCREEN, handlers)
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
        if tools_done and zc_bridge.EMPTY_ANSWER in str(e):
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


async def run_tool(room_id: str, name: str, args: dict, who: str, approved: bool = False) -> tools.ToolResult:
    # 工具日志里带上调用参数：之后作为对话历史里的工具调用记录（见 history()）
    await mx.send_text(room_id, f"🔧 {tools.describe_action(name, args)}", notice=True,
                       **{"io.synneu.tool": {"name": name, "args": args}})
    result = await asyncio.to_thread(tools.execute, name, args, who=who, via="文字", approved=approved)
    if result.image_png:
        try:
            await mx.send_image(room_id, result.image_png)
        except httpx.HTTPError as e:
            log.warning("upload screenshot failed: %s", e)
    log.info("tool %s %s → %s", name, args, result.text[:200])
    return result


async def process_calls(room_id: str, messages: list[dict], calls: list[dict], who: str) -> bool:
    """依次执行工具调用。遇到需要确认的就挂起并返回 False。"""
    for i, call in enumerate(calls):
        name = call["function"]["name"]
        try:
            args = json.loads(call["function"].get("arguments") or "{}")
        except json.JSONDecodeError:
            args = {}
        if not tools.needs_confirmation(name, args):
            result = await run_tool(room_id, name, args, who)
            if not result.confirm_next:
                messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": result.text})
                continue
        await ask_confirm(room_id, messages, calls[i:], name, args)
        return False
    return True


async def ask_confirm(room_id: str, messages: list[dict], calls: list[dict], name: str, args: dict) -> None:
    pending[room_id] = Pending(messages=messages, calls=calls)
    # 带 io.synneu.confirm 标记：不进入对话历史，避免模型学着自己“伪造”确认提示
    await mx.send_text(
        room_id,
        f"⚠️ 需要确认：{tools.describe_action(name, args)}\n回复「确认」执行，「取消」放弃。",
        **{"io.synneu.confirm": True},
    )


# 用户明确写出了要执行的命令（“在终端执行：ls -la”“运行 date”）：直接按原样执行，不经过模型（小模型会改写，甚至谎称已执行）
EXPLICIT_CMD_RE = re.compile(r"^(?:请|帮我|麻烦你?)?(?:在终端(?:里|中)?)?(?:执行|运行)(?:命令)?(\s*[：:]\s*`?|\s+`|\s+)([A-Za-z./~][^`\n]*?)`?\s*$")


def explicit_command(messages: list[dict]) -> str | None:
    last = messages[-1] if messages and messages[-1]["role"] == "user" else None
    m = EXPLICIT_CMD_RE.match(last["content"].strip()) if last else None
    # 没有冒号或反引号时，只接受纯 ASCII 的（“运行 git pull 一下”还是交给模型理解）
    return m[2].strip() if m and (re.search("[：:`]", m[1]) or m[2].isascii()) else None


async def agent_loop(room_id: str, messages: list[dict], who: str, used_tool: bool = False) -> None:
    wanted = None if used_tool else explicit_command(messages)
    nudged = force = False
    for _ in range(MAX_STEPS):
        if wanted:
            msg = {"tool_calls": [{"id": "explicit", "type": "function", "function": {
                "name": "run_shell", "arguments": json.dumps({"command": wanted}, ensure_ascii=False)}}]}
            wanted = None
        else:
            msg = await gateway.chat(messages, tools=tools.openai_tools(), tool_choice="required" if force else None)
        force = False
        calls = msg.get("tool_calls") or []
        if not calls:
            text = (msg.get("content") or "").strip() or "（完成）"
            if not used_tool and not nudged and CLAIM_RE.search(text):
                # 没调用工具却声称已执行：纠正一次，让模型真正调用工具
                log.warning("hallucinated action, nudging: %s", text[:100])
                # 不把编造的回答放进上下文，只追加提示后重试；同时请求强制调用工具（Ollama 目前会忽略 tool_choice）
                nudged = force = True
                messages.append({"role": "user", "content": NUDGE})
                continue
            await mx.send_text(room_id, text)
            return
        used_tool = True
        messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
        if not await process_calls(room_id, messages, calls, who):
            return  # 等待用户确认
    await mx.send_text(room_id, "（步骤太多，已停止。可以换个说法再试）", notice=True)


async def resume(room_id: str, p: Pending, approved: bool, who: str) -> None:
    first, rest = p.calls[0], p.calls[1:]
    name = first["function"]["name"]
    args = json.loads(first["function"].get("arguments") or "{}")
    if not approved:
        await abandon(room_id, p, who, "cancelled", "已取消。")
        return
    result = await run_tool(room_id, name, args, who, approved=True)
    if result.confirm_next:   # 没有执行（如点击位置的画面变了）：重新请用户确认
        await ask_confirm(room_id, p.messages, p.calls, name, args)
        return
    p.messages.append({"role": "tool", "tool_call_id": first.get("id", ""), "content": result.text})
    if await process_calls(room_id, p.messages, rest, who):
        await agent_loop(room_id, p.messages, who, used_tool=True)


async def abandon(room_id: str, p: Pending, who: str, decision: str, text: str) -> None:
    """放弃待确认的操作，并在房间里留下记录，让模型之后知道它没有执行（见 history()）。"""
    fn = p.calls[0]["function"]
    args = json.loads(fn.get("arguments") or "{}")
    audit.record(who, "文字", tools.describe_action(fn["name"], args), decision)
    await mx.send_text(room_id, text, notice=True, **{"io.synneu.cancelled": {"name": fn["name"], "args": args}})


# ── 对话上下文 ───────────────────────────────────────────────────────


async def history(room_id: str) -> list[dict]:
    items = []
    for eid, sender, c in await recent_messages(room_id, HISTORY_LIMIT * 3):
        t = c.get("io.synneu.tool") or c.get("io.synneu.cancelled")
        if t is None and any(k.startswith("io.synneu.") for k in c):
            continue  # 通话记录、确认提示等系统消息不进入对话上下文
        if t is None and c.get("msgtype") not in ("m.text", None):
            continue  # 提示、图片等
        items.append((eid, sender, c, t))
    msgs: list[dict] = []
    for eid, sender, c, t in items[-HISTORY_LIMIT:]:
        if t is not None:
            # 工具调用记录：让模型看到“调用工具 → 回答”的完整过程，否则它会模仿历史里“直接回答”的样子编造结果
            if sender == MX_USER and isinstance(t, dict) and t.get("name"):
                cid = "h" + eid[1:9]
                msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": cid, "type": "function", "function": {
                    "name": t["name"], "arguments": json.dumps(t.get("args") or {}, ensure_ascii=False)}}]})
                msgs.append({"role": "tool", "tool_call_id": cid, "content": "（已执行，结果见后面的回答）"
                             if "io.synneu.tool" in c else "用户取消了这个操作，没有执行。不要再提出或执行它。"})
            continue
        body = visible_body(c).strip()
        if not body or CONFIRM_RE.match(body) or CANCEL_RE.match(body) or STOP_RE.match(body):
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
CLAUDE_HAS_CHAT = (ROOT / ".env.claude-code").exists()     # 常驻会话有自己的联系人 @claude-code：不在这里重复转发
CLAUDE_TO_RE = re.compile(r"^\s*(claude[\w-]*)\s*[:：]\s*(.+)$", re.S | re.I)
CLAUDE_KEY_RE = re.compile(r"^\s*([1-9]|esc)\s*$", re.I)


async def on_claude_event(e: dict) -> None:
    room, sess = notify_room(), e.get("session")
    if not room or not sess or (sess == claude_code.SESSION and CLAUDE_HAS_CHAT):
        return
    claude_state["last"] = sess
    if e["event"] == "Stop":
        claude_waiting.pop(room, None)
        text = (e.get("last") or "").strip() or claude_code.capture(sess, 12)
        if len(text) > 1500:
            text = text[:1500] + "…"
        await mx.send_text(room, f"✅ claude「{sess}」：\n{text}", **{"io.synneu.claude": {"session": sess, "event": "stop"}})
        return
    # 需要回应：确认对话框 / 提问。同一会话 10 秒内只提醒一次（提问时 PreToolUse 和 Notification 都会触发）
    if time.time() - claude_notified.get(sess, 0) < 10:
        return
    claude_notified[sess] = time.time()
    await asyncio.sleep(1.0)  # 等界面画完
    body = claude_code.format_questions(e.get("questions")) if e["event"] == "PreToolUse" else ""
    body = body or await asyncio.to_thread(claude_code.capture_prompt, sess)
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
        live = await asyncio.to_thread(claude_code.sessions)
        name = m.group(1)
        sess = name if name in live else (claude_waiting.get(room_id) or claude_state["last"]
                                          or (live[0] if len(live) == 1 else None))
        if not sess or sess not in live:
            await mx.send_text(room_id, f"没有找到 claude 会话（现有：{'、'.join(live) or '无'}）。", notice=True)
            return True
        await asyncio.to_thread(claude_code.send_text, sess, m.group(2).strip())
        claude_waiting.pop(room_id, None)
        await mx.send_text(room_id, f"↪ 已发给 claude「{sess}」", notice=True)
        return True
    sess = claude_waiting.get(room_id)
    k = CLAUDE_KEY_RE.match(body)
    if sess and k:
        key = "Escape" if k.group(1).lower() == "esc" else k.group(1)
        await asyncio.to_thread(claude_code.send_key, sess, key)
        claude_waiting.pop(room_id, None)
        await mx.send_text(room_id, f"↪ 已在 claude「{sess}」中选择 {k.group(1)}", notice=True)
        return True
    return False


# ── 入口（core/bot.py 调用） ─────────────────────────────────────────

claude_watcher: asyncio.Task | None = None


async def start() -> None:
    global claude_watcher
    if zc:
        if "macos" in TOOLS:
            from agents import desktop_mcp
            await desktop_mcp.start()    # 先于 ZeroClaw 的会话：它建立会话时读取工具列表
        await zc.ensure_started()
    if CLAUDE_CODE:
        claude_watcher = asyncio.create_task(claude_code.watch(on_claude_event))
    if AGENTS:
        await connector.start(zc)


async def stop() -> None:
    if AGENTS:
        await connector.stop()
    if claude_watcher:
        claude_watcher.cancel()
    if zc:
        if "macos" in TOOLS:
            from agents import desktop_mcp
            await desktop_mcp.stop()
        await zc.close()


def room_closed(room_id: str) -> None:
    """用户删除了这个会话：通知和确认改发到上一个还在用的私聊。"""
    forget_notify_room(room_id)
    claude_waiting.pop(room_id, None)


async def handle(room_id: str, sender: str, body: str) -> None:
    if is_dm(room_id):
        set_notify_room(room_id)
    if AGENTS and await connector.confirm_reply(room_id, body):
        return
    if CLAUDE_CODE and await claude_reply(room_id, body):
        return
    if USE_ZEROCLAW:
        await zc_handle(room_id, sender, body)
    else:
        await local_handle(room_id, sender, body)


async def local_handle(room_id: str, sender: str, body: str) -> None:
    if room_id in busy:
        if STOP_RE.match(body):
            n = await asyncio.to_thread(tools.stop_running, room_id)
            await mx.send_text(room_id, "⏹ 已中断正在执行的命令。" if n else "（当前没有正在执行的命令）", notice=True)
        else:
            busy[room_id].append((sender, body))
            await mx.send_text(room_id, "（上一个任务还在进行，做完后接着处理；发「停」可以中断正在执行的命令）", notice=True)
        return
    queue = busy[room_id] = [(sender, body)]
    tools.scope.set(room_id)
    await mx.typing(room_id, True)
    try:
        while queue:
            await local_turn(room_id, *queue.pop(0))
    except Exception as e:
        log.exception("handle failed")
        await mx.send_text(room_id, f"⚠️ 出错了：{e}", notice=True)
    finally:
        busy.pop(room_id, None)
        await mx.typing(room_id, False)


async def local_turn(room_id: str, sender: str, body: str) -> None:
    p = pending.pop(room_id, None)
    if p and time.time() - p.created >= PENDING_TTL:
        await abandon(room_id, p, sender, "expired", "（之前待确认的操作已超时）")
        p = None
    if CONFIRM_RE.match(body) or CANCEL_RE.match(body) or STOP_RE.match(body):
        if p:
            await resume(room_id, p, approved=bool(CONFIRM_RE.match(body)), who=sender)
        else:
            # 不当作新请求发给模型，否则它可能理解成批准之前的操作
            await mx.send_text(room_id, "当前没有等待确认或正在进行的操作。", notice=True)
        return
    if p:
        await abandon(room_id, p, sender, "expired", "（之前待确认的操作已放弃）")
    await agent_loop(room_id, [{"role": "system", "content": SYSTEM_PROMPT}, *await history(room_id)], sender)
