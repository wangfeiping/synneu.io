"""bot ↔ ZeroClaw 的公共部分（文字和语音共用）。

brain: zeroclaw 时 bot 只做收发：Matrix 文字、LiveKit 语音（识别 / 合成仍用 Ubuntu 上的本地模型），
理解、调用工具、风险判断都交给 ZeroClaw（见 zeroclaw.py）。
"""
from __future__ import annotations

import asyncio
import os
import re
import shlex
import time
from pathlib import Path

from agents.zeroclaw import Permission, ToolCall
from core.settings import BRAIN, CONFIRM_MODE
from policy.shell import touches_screen

USE_ZEROCLAW = BRAIN == "zeroclaw"
# CONFIRM_MODE=never：文字和语音里 ZeroClaw 的批准请求直接通过，只写审计（经网关来的请求仍要确认，见 runners.py）
AUTO_APPROVE = CONFIRM_MODE == "never"

# 用户发这些就中断正在进行的任务（session/cancel：正在执行的命令连同子进程一起结束）
STOP_RE = re.compile(r"^\s*(停|停止|停下|中断|别做了|不要做了|取消|算了|stop|cancel)\s*[。.!！]*\s*$", re.I)
CONSOLE_LOG = Path(os.path.expanduser("~/Library/Logs/synneu/zeroclaw-tools.log"))
CONSOLE_TITLE = "bot · ZeroClaw"


DESKTOP = "desktop__"   # 鼠标和截图工具（agents/desktop_mcp.py）在 ZeroClaw 里的名称前缀


def desktop_action(name: str, args: dict) -> str:
    """例如“用鼠标双击“保存””。"""
    import tools
    return tools.describe_action(name.removeprefix(DESKTOP), args).removesuffix("：先定位")


def tool_action(tc: ToolCall) -> str:
    """工具调用的说明，例如“在终端执行：df -h”。"""
    if (tc.title or "").startswith(DESKTOP):
        return desktop_action(tc.title, tc.raw_input if isinstance(tc.raw_input, dict) else {})
    if tc.kind == "execute" and tc.title:
        return f"在终端执行：{tc.title}"
    return tc.title or "调用工具"


def permission_action(p: Permission) -> str:
    """待批准操作的说明。ZeroClaw 的 detail 形如 "approved: false, command: rm x"。"""
    if p.tool.startswith(DESKTOP):   # detail 形如 "button: left, double: true, target: 保存按钮"
        args = dict(re.findall(r"(\w+): (.*?)(?=, (?:button|double|end|start|target|text|path|cells|right|down): |$)", p.detail or "", re.S))
        return desktop_action(p.tool, {**args, "double": args.get("double") == "true"})
    m = re.search(r"command:\s*(.+)$", p.detail or "", re.S)
    if m:
        cmd = m.group(1).strip()
        # ZeroClaw 会截断长命令（约 100 字），协议里拿不到完整内容：明确告诉用户，避免在看不到后半段时放心批准
        return f"在终端执行：{cmd}" + ("\n（注意：命令太长，ZeroClaw 只给出了前面这部分，后面的内容看不到。不放心就取消，让它分成几条短命令）"
                                  if cmd.endswith("…") else "")
    return (p.detail or p.title or "未知操作").strip()


def permission_command(p: Permission) -> str:
    m = re.search(r"command:\s*(.+)$", p.detail or "", re.S)
    return m.group(1).strip() if m else (p.title or "").strip()


def denied_keys(p: Permission) -> set[str]:
    """用户拒绝的操作对应的工具事件标题：终端命令是命令本身，其他工具（如 file_write）是工具名。"""
    m = re.match(r"Approve (\S+?)\?$", (p.title or "").strip())
    return {k for k in (permission_command(p), "" if p.tool == "shell" else p.tool, m.group(1) if m else "") if k and k != "shell"}


def rejected(tc: ToolCall, denied: set[str] | None = None) -> bool:
    """ZeroClaw 对被拒绝的操作也会发工具事件：先发 tool_call（和批准的一样），结果里才有 “Denied by user”。
    所以要记下用户拒绝的命令（denied），按命令跳过；确认请求里的长命令是截断的，按开头匹配。"""
    title = (tc.title or "").strip()
    return any(title == d or d.endswith("…") and title.startswith(d[:-1]) for d in denied or ()) or \
        (tc.output or "").startswith("Denied by user")


# 小模型有时把最终回答写进“思考”里，ZeroClaw 报这个错；操作其实已经做完
EMPTY_ANSWER = "invalid semantic completion"


# ZeroClaw 把较早的工具记录换成这样的占位文字，小模型会照着输出它，而不去调用工具（见 deploy/zeroclaw_desktop.py 的 KEEP_TURNS）
COLLAPSED = "[Tool exchange:"
COLLAPSED_RE = re.compile(r"\s*\[Tool exchange:[^\]]*(\]|$)\s*")


def clean_reply(text: str) -> str:
    """去掉 ZeroClaw 的内部标记（如中断时的 “[turn cancelled via client]”）。"""
    return re.sub(r"\s*\[turn cancelled[^\]]*\]\s*", "\n", COLLAPSED_RE.sub("\n", text or "")).strip()


class StreamCleaner:
    """流式回答里去掉占位文字：可能是占位文字开头的部分先留着，确定不是再输出。"""

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, chunk: str) -> str:
        self._buf += chunk
        out = ""
        while self._buf:
            i = self._buf.find("[")
            if i < 0:
                out, self._buf = out + self._buf, ""
                break
            out, self._buf = out + self._buf[:i], self._buf[i:]
            if self._buf.startswith(COLLAPSED):
                end = self._buf.find("]")
                if end < 0:
                    break
                self._buf = self._buf[end + 1:]
            elif COLLAPSED.startswith(self._buf):
                break
            else:
                out, self._buf = out + "[", self._buf[1:]
        return out

    def flush(self) -> str:
        rest, self._buf = self._buf, ""
        return "" if rest.startswith(COLLAPSED) else rest


# 小模型常常只说“我来看看 / 用命令检查一下”，却没有调用工具就结束这一轮
INTENT_RE = re.compile(r"(运行|执行|查看|检查|查询|打开|关闭|搜索|安装|删除|创建|看一?下|查一?下|看看|看到|命令|稍等|正在|马上|这就)")
# 没有调用工具却报出这台电脑的数据（如“磁盘还剩 128G”）：是编造的
MADE_UP_RE = re.compile(r"(磁盘|硬盘|分区|内存|空间|文件系统|CPU|处理器|负载|电量|进程)[^。！？]{0,60}?\d+(\.\d+)?\s*(%|％|[KMGT]i?B?\b|个)", re.I | re.S)
NUDGE = ("（系统提示：你刚才没有调用任何工具，所以操作并没有发生，说出的数据也不是查出来的。需要操作或查询这台电脑，"
         "就现在直接调用工具，拿到结果后更正；如果不需要工具或做不到，就用一句话直接回答。不要重复刚才的话。）")


def needs_nudge(reply: str, tools_used: bool) -> bool:
    if tools_used:
        return False
    if COLLAPSED in reply:
        return True
    return bool(MADE_UP_RE.search(reply)) or (len(reply) < 200 and bool(INTENT_RE.search(reply)))


CHECK_SCREEN = ("（系统提示：你刚才用命令操作了界面，但还没有看画面确认。现在调用 screenshot(describe=true) 看屏幕，"
                "确认有没有达到用户要的结果，然后只用一句话说明看到的结果；没有达到就如实说。不要重复刚才的话。）")


def unchecked(done: list[ToolCall]) -> bool:
    """用命令操作了界面，之后没有看过画面。鼠标等 desktop 工具自己会确认（tools/verify.py）。"""
    last = max((i for i, tc in enumerate(done) if tc.title and not tc.title.startswith(DESKTOP) and touches_screen(tc.title)), default=None)
    return last is not None and not any((tc.title or "").startswith(DESKTOP) for tc in done[last + 1:])


def short_output(text: str, limit: int = 1500) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + f"\n…（共 {len(text)} 字）"


# ── 终端窗口：实时显示 ZeroClaw 执行的命令和输出 ─────────────────────────

class ToolConsole:
    """ZeroClaw 在后台执行命令；把每次工具调用写进日志，并在“终端”里开一个窗口 tail -F 显示（只读）。"""

    def __init__(self) -> None:
        self._checked = 0.0

    def _write(self, text: str) -> None:
        CONSOLE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with CONSOLE_LOG.open("a") as f:
            f.write(text)

    def _ensure_window(self) -> None:
        from tools import macos

        if not (macos.IS_MAC and macos.SHOW_TERMINAL) or time.time() - self._checked < 30:
            return
        self._checked = time.time()
        macos._ensure_display()
        cmd = f"clear; tail -n 40 -F {shlex.quote(str(CONSOLE_LOG))}".replace("\\", "\\\\").replace('"', '\\"')
        macos._osascript(
            'tell application "Terminal"\n'
            '  repeat with w in windows\n'
            '    repeat with t in tabs of w\n'
            f'      if custom title of t is "{CONSOLE_TITLE}" then return "exists"\n'
            '    end repeat\n'
            '  end repeat\n'
            f'  set t to do script "{cmd}"\n'
            f'  set custom title of t to "{CONSOLE_TITLE}"\n'
            '  return "created"\n'
            'end tell',
            timeout=30,
        )

    async def tool_start(self, tc: ToolCall, source: str) -> None:
        def run():
            self._ensure_window()
            self._write(f"\n\033[36m── {time.strftime('%H:%M:%S')} · {source} ──\033[0m\n$ {tool_action(tc)}\n")
        await asyncio.to_thread(run)

    async def tool_end(self, tc: ToolCall) -> None:
        mark = "\033[32m── 完成 ──\033[0m" if tc.status == "completed" else f"\033[31m── {tc.status} ──\033[0m"
        await asyncio.to_thread(self._write, short_output(tc.output, 20000) + f"\n{mark}\n")

    async def note(self, text: str) -> None:
        await asyncio.to_thread(self._write, f"\033[33m{text}\033[0m\n")


console = ToolConsole()
