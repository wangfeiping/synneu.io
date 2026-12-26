"""可以提供给网关的本机 agent：local（本地模型 + tools）、zeroclaw、claude（Claude Code）。

每个 runner：run(会话, 文字) 执行一轮并返回结束原因，cancel(会话) 中断，close(会话) 清理。
过程用 s.emit() 上报；需要确认时用 s.ask() 问用户。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import signal
import sys
import uuid
from pathlib import Path

import tools
from agents import zeroclaw_bridge as zc_bridge
from agents.zeroclaw import Permission, ToolCall, TurnHandlers
from core import gateway
from core.settings import ROOT, STATE_DIR, SYSTEM_PROMPT

log = logging.getLogger("bot.runners")
MAX_STEPS = 12
OUTPUT_LIMIT = 4000


def _short(text: str) -> str:
    text = text or ""
    return text if len(text) <= OUTPUT_LIMIT else text[:OUTPUT_LIMIT] + f"…（共 {len(text)} 字）"


class Local:
    description = "本地模型 + 本机工具"

    async def run(self, s, text: str) -> str:
        from agents.host_operator import CLAIM_RE, NUDGE, explicit_command

        tools.scope.set(s.sid)
        msgs = s.state.setdefault("messages", [{"role": "system", "content": SYSTEM_PROMPT}])
        msgs.append({"role": "user", "content": text})
        wanted, used, nudged = explicit_command(msgs), False, False
        for _ in range(MAX_STEPS):
            if s.cancelled:
                return "cancelled"
            if wanted:
                m = {"tool_calls": [{"id": "explicit", "type": "function", "function": {
                    "name": "run_shell", "arguments": json.dumps({"command": wanted}, ensure_ascii=False)}}]}
                wanted = None
            else:
                m = await gateway.chat(msgs, tools=tools.openai_tools())
            calls = m.get("tool_calls") or []
            if not calls:
                answer = (m.get("content") or "").strip()
                if not used and not nudged and CLAIM_RE.search(answer):
                    nudged = True
                    msgs.append({"role": "user", "content": NUDGE})
                    continue
                msgs.append({"role": "assistant", "content": answer})
                await s.emit("text.delta", text=answer)
                return "end_turn"
            used = True
            msgs.append({"role": "assistant", "content": m.get("content") or "", "tool_calls": calls})
            for c in calls:
                msgs.append({"role": "tool", "tool_call_id": c.get("id", ""), "content": await self._call(s, c)})
        return "max_steps"

    async def _call(self, s, call: dict) -> str:
        if s.cancelled:
            return "已跳过（用户中断）"
        name, cid = call["function"]["name"], secrets.token_hex(4)
        try:
            args = json.loads(call["function"].get("arguments") or "{}")
        except ValueError:
            return "参数不是合法的 JSON"
        action, approved = tools.describe_action(name, args), False
        if tools.needs_confirmation(name, args):
            approved = await s.ask(action) is True
            if not approved:
                return "用户没有批准这个操作，没有执行。不要再尝试。"
        await s.emit("tool.started", id=cid, action=action)
        r = await asyncio.to_thread(tools.execute, name, args, who=s.who, via="agent·local", approved=approved)
        while r.confirm_next:   # 只定位了要点的位置：把截图发给用户，确认后才点击
            await s.image(r.image_png)
            if await s.ask(tools.describe_action(name, args)) is not True:
                r = tools.ToolResult("用户没有批准这个操作，没有执行。不要再尝试。")
                break
            r = await asyncio.to_thread(tools.execute, name, args, who=s.who, via="agent·local", approved=True)
        await s.emit("tool.finished", id=cid, action=action, status="completed", output=_short(r.text))
        return r.text

    async def cancel(self, s) -> None:
        await asyncio.to_thread(tools.stop_running, s.sid)

    async def close(self, s) -> None: ...


class ZeroClawRunner:
    description = "ZeroClaw（本地模型）"

    def __init__(self, zc) -> None:
        self.zc = zc

    async def run(self, s, text: str) -> str:
        said: list[str] = []
        used = False
        denied: set[str] = set()
        done: list[ToolCall] = []

        cleaner = zc_bridge.StreamCleaner()

        async def on_text(t: str) -> None:
            said.append(t)
            if t := cleaner.feed(t):
                await s.emit("text.delta", text=t)

        async def on_start(tc: ToolCall) -> None:
            nonlocal used
            if tc.kind != "think" and not zc_bridge.rejected(tc, denied):
                used = True
                await s.emit("tool.started", id=tc.id, action=zc_bridge.tool_action(tc))

        async def on_end(tc: ToolCall) -> None:
            if tc.kind != "think" and not zc_bridge.rejected(tc, denied):
                done.append(tc)
                await s.emit("tool.finished", id=tc.id, action=zc_bridge.tool_action(tc), status=tc.status, output=_short(tc.output))

        async def on_permission(p: Permission) -> bool | None:
            nonlocal used
            used = True
            ok = await s.ask(zc_bridge.permission_action(p))
            (denied.difference_update if ok is True else denied.update)(zc_bridge.denied_keys(p))
            return ok

        h = TurnHandlers(on_text=on_text, on_tool_start=on_start, on_tool_end=on_end, on_permission=on_permission)
        if "zc" not in s.state:
            s.state["zc"] = await self.zc.new_session()     # 先记下会话 ID，第一轮也能中断
        try:
            s.state["zc"], r = await self.zc.prompt(s.state["zc"], text, h)
        except Exception as e:
            if not used or zc_bridge.EMPTY_ANSWER not in str(e):
                raise
            log.warning("zeroclaw: empty final answer after tools")
            await s.emit("text.delta", text="（操作已经处理完，模型没有给出说明，请看上面的执行结果）")
            return "end_turn"
        if r.get("stopReason") != "cancelled" and not s.cancelled and zc_bridge.needs_nudge("".join(said), used):
            s.state["zc"], r = await self.zc.prompt(s.state["zc"], zc_bridge.NUDGE, h)
        if r.get("stopReason") != "cancelled" and not s.cancelled and zc_bridge.unchecked(done):
            s.state["zc"], r = await self.zc.prompt(s.state["zc"], zc_bridge.CHECK_SCREEN, h)
        if rest := cleaner.flush():
            await s.emit("text.delta", text=rest)
        return r.get("stopReason") or "end_turn"

    async def cancel(self, s) -> None:
        if sid := s.state.get("zc"):
            await self.zc.cancel(sid)

    async def close(self, s) -> None:
        if sid := s.state.get("zc"):
            await self.zc.close_session(sid)


class ClaudeCode:
    """运行官方、未修改的 claude 程序（claude -p），使用用户本人在这台机器上的登录。只能供用户本人使用。

    需要确认的操作由 claude 通过 --permission-prompt-tool 交给 agents/claude_permission.py，再经本机的 unix socket 问到这里。
    """
    description = "Claude Code（用户本人的登录，仅限用户使用）"

    def __init__(self) -> None:
        self.sock = STATE_DIR / "claude-permission.sock"
        self.keys: dict[str, object] = {}     # 每一轮一个随机密钥 → 会话
        self.server: asyncio.Server | None = None
        self.dir = Path(os.path.expanduser(os.environ.get("CLAUDE_AGENT_DIR", "~/claude-work/gateway")))

    async def _listen(self) -> None:
        if self.server:
            return
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.sock.unlink(missing_ok=True)
        self.server = await asyncio.start_unix_server(self._on_permission, str(self.sock), limit=8 * 1024 * 1024)
        self.sock.chmod(0o600)

    async def _on_permission(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        out = {"behavior": "deny", "message": "用户没有批准"}
        try:
            req = json.loads(await reader.readline())
            s = self.keys.get(req.get("key", ""))
            if s and not s.cancelled:
                if req["tool"] == "AskUserQuestion":
                    out["message"] = "这里不能提问，请直接用文字说明问题和选项，然后结束这一轮。"
                elif await s.ask(claude_action(req["tool"], req["input"])) is True:
                    out = {"behavior": "allow", "updatedInput": req["input"]}
            writer.write(json.dumps(out).encode() + b"\n")
            await writer.drain()
        except (ValueError, KeyError, ConnectionError) as e:
            log.warning("claude permission request failed: %r", e)
        finally:
            writer.close()

    async def run(self, s, text: str) -> str:
        await self._listen()
        self.dir.mkdir(parents=True, exist_ok=True)
        key = secrets.token_urlsafe(24)
        mcp = {"mcpServers": {"bot": {"command": sys.executable, "args": [str(ROOT / "agents" / "claude_permission.py")],
                                      "env": {"BOT_PERMISSION_SOCK": str(self.sock), "BOT_PERMISSION_KEY": key}}}}
        cid = s.state.get("claude")
        args = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
                "--permission-mode", "manual", "--permission-prompt-tool", "mcp__bot__approve",
                "--strict-mcp-config", "--mcp-config", json.dumps(mcp), *(["--resume", cid] if cid else ["--session-id", str(uuid.uuid4())])]
        # 登录 shell：由它按用户平时的方式设置环境（登录信息不经过 bot）；不带 bot 自己的密码和令牌
        shell = os.environ.get("SHELL") or "/bin/sh"
        env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "PATH", "LANG", "TMPDIR") if k in os.environ}
        env["MCP_TOOL_TIMEOUT"] = "400000"
        self.keys[key] = s
        proc = s.state["proc"] = await asyncio.create_subprocess_exec(
            shell, "-lc", 'exec "$@"', shell, *args, cwd=self.dir, env=env, limit=32 * 1024 * 1024, start_new_session=True,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        err = asyncio.create_task(proc.stderr.read())
        actions: dict[str, str] = {}
        result: dict | None = None
        try:
            proc.stdin.write(text.encode())
            proc.stdin.close()
            async for line in proc.stdout:
                try:
                    m = json.loads(line)
                except ValueError:
                    continue
                if m.get("session_id"):
                    s.state["claude"] = m["session_id"]
                if m.get("type") == "result":
                    result = m
                else:
                    await self._event(s, m, actions)
            await proc.wait()
        finally:
            self.keys.pop(key, None)
            s.state.pop("proc", None)
            if proc.returncode is None:
                _signal(proc, signal.SIGKILL)
        if s.cancelled:
            return "cancelled"
        if result is None:
            raise RuntimeError(f"claude 退出（{proc.returncode}）：{(await err).decode(errors='replace').strip()[-300:]}")
        if result.get("is_error"):
            raise RuntimeError(f"claude：{str(result.get('result') or result.get('subtype'))[:300]}")
        return result.get("stop_reason") or "end_turn"

    @staticmethod
    async def _event(s, m: dict, actions: dict[str, str]) -> None:
        if m.get("type") == "stream_event" and not m.get("parent_tool_use_id"):
            d = m["event"].get("delta") or {}
            if d.get("type") == "text_delta" and d.get("text"):
                await s.emit("text.delta", text=d["text"])
            return
        content = (m.get("message") or {}).get("content")
        for b in content if isinstance(content, list) else []:
            if m["type"] == "assistant" and b.get("type") == "tool_use":
                actions[b["id"]] = claude_action(b["name"], b.get("input") or {})
                await s.emit("tool.started", id=b["id"], action=actions[b["id"]])
            elif m["type"] == "user" and b.get("type") == "tool_result":
                c = b.get("content")
                out = c if isinstance(c, str) else "".join(x.get("text", "") for x in c or [] if isinstance(x, dict))
                await s.emit("tool.finished", id=b["tool_use_id"], action=actions.get(b["tool_use_id"], ""),
                             status="failed" if b.get("is_error") else "completed", output=_short(out))

    async def cancel(self, s) -> None:
        if proc := s.state.get("proc"):
            _signal(proc, signal.SIGINT)
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except asyncio.TimeoutError:
                _signal(proc, signal.SIGKILL)

    async def close(self, s) -> None: ...


def _signal(proc, sig) -> None:
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass


def claude_action(tool: str, args: dict) -> str:
    if tool == "Bash":
        return f"在终端执行：{args.get('command', '')}"
    if tool in ("Write", "Edit", "NotebookEdit"):
        body = args.get("content") or args.get("new_string") or args.get("new_source") or ""
        return f"{'写入' if tool == 'Write' else '修改'}文件：{args.get('file_path') or args.get('notebook_path', '')}\n{body[:600]}{'…' if len(body) > 600 else ''}"
    return f"{tool} {json.dumps(args, ensure_ascii=False)[:800]}"


RUNNERS: dict[str, Local | ZeroClawRunner | ClaudeCode] = {}


def setup(names: list[str], zc) -> None:
    for n in names:
        if n == "local":
            RUNNERS[n] = Local()
        elif n == "claude":
            RUNNERS[n] = ClaudeCode()
        elif n == "zeroclaw" and zc:
            RUNNERS[n] = ZeroClawRunner(zc)
        elif n != "zeroclaw":
            raise SystemExit(f"agents.offer 里有不认识的 agent：{n}")
