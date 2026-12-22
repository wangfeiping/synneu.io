"""mac_bot ↔ ZeroClaw 的公共部分（文字和语音共用）。

BRAIN=zeroclaw 时 mac_bot 只做收发：Matrix 文字、LiveKit 语音（识别 / 合成仍用 Ubuntu 上的本地模型），
理解、调用工具、风险判断都交给 ZeroClaw（见 zeroclaw_client.py）。
"""
from __future__ import annotations

import asyncio
import os
import re
import shlex
import time
from pathlib import Path

import common  # noqa: F401  先加载 .env（BRAIN、ZEROCLAW_* 在导入时读取）
import mac_tools
from zeroclaw_client import Permission, ToolCall

BRAIN = os.environ.get("BRAIN", "local").strip().lower()  # local：原来的本地模型 + mac_tools；zeroclaw
USE_ZEROCLAW = BRAIN == "zeroclaw"

# 用户发这些就中断正在进行的任务（session/cancel：正在执行的命令连同子进程一起结束）
STOP_RE = re.compile(r"^\s*(停|停止|停下|中断|别做了|不要做了|取消|算了|stop|cancel)\s*[。.!！]*\s*$", re.I)
CONSOLE_LOG = Path(os.path.expanduser("~/Library/Logs/synneu/zeroclaw-tools.log"))
CONSOLE_TITLE = "mac_bot · ZeroClaw"


def tool_action(tc: ToolCall) -> str:
    """工具调用的说明，例如“在终端执行：df -h”。"""
    if tc.kind == "execute" and tc.title:
        return f"在终端执行：{tc.title}"
    return tc.title or "调用工具"


def permission_action(p: Permission) -> str:
    """待批准操作的说明。ZeroClaw 的 detail 形如 "approved: false, command: rm x"。"""
    m = re.search(r"command:\s*(.+)$", p.detail or "", re.S)
    if m:
        return f"在终端执行：{m.group(1).strip()}"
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
    所以要记下用户拒绝的命令（denied），按命令跳过。"""
    return bool(denied and (tc.title or "").strip() in denied) or (tc.output or "").startswith("Denied by user")


def clean_reply(text: str) -> str:
    """去掉 ZeroClaw 的内部标记（如中断时的 “[turn cancelled via client]”）。"""
    return re.sub(r"\s*\[turn cancelled[^\]]*\]\s*", "\n", text or "").strip()


# 小模型常常只说“我来看看 / 用命令检查一下”，却没有调用工具就结束这一轮
INTENT_RE = re.compile(r"(运行|执行|查看|检查|查询|打开|关闭|搜索|安装|删除|创建|看一?下|看看|看到|命令|稍等|正在|马上|这就)")
NUDGE = ("（系统提示：你刚才只说了要做什么，没有调用任何工具，操作并没有发生。需要操作就现在直接调用工具；"
         "如果不需要工具或做不到，就用一句话直接回答。不要重复刚才的话。）")


def needs_nudge(reply: str, tools_used: bool) -> bool:
    return not tools_used and len(reply) < 200 and bool(INTENT_RE.search(reply))


def short_output(text: str, limit: int = 1500) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + f"\n…（共 {len(text)} 字）"


# ── 终端窗口：实时显示 ZeroClaw 执行的命令和输出 ─────────────────────────

class ToolConsole:
    """ZeroClaw 在后台执行命令；把每次工具调用写进日志，并在“终端”里开一个窗口 tail -F 显示（只读）。"""

    def __init__(self) -> None:
        self._checked = 0.0
        CONSOLE_LOG.parent.mkdir(parents=True, exist_ok=True)

    def _write(self, text: str) -> None:
        with CONSOLE_LOG.open("a") as f:
            f.write(text)

    def _ensure_window(self) -> None:
        if not (mac_tools.IS_MAC and mac_tools.SHOW_TERMINAL) or time.time() - self._checked < 30:
            return
        self._checked = time.time()
        mac_tools._ensure_display()
        cmd = f"clear; tail -n 40 -F {shlex.quote(str(CONSOLE_LOG))}".replace("\\", "\\\\").replace('"', '\\"')
        mac_tools._osascript(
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
