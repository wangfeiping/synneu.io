"""工具的公共部分：登记、风险判断、执行。文字和语音、macOS 和 Linux 共用。

安全模型：
  - 只有用户能让 bot 做事（在 bot 层检查）；
  - 每个工具有风险等级：safe 直接执行；confirm 要用户明确回复“确认”；deny 即使确认也不执行。
    确认由程序判断（文字：用户下一条消息；语音：用户最后一句话），模型不能替用户确认；
  - run_shell 按 policy/shell.py 判断每条命令；
  - 配置 confirm: always 时所有工具都要确认，never 时都不用（不建议）。deny 不受影响。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
from dataclasses import dataclass
from typing import Callable

from core.settings import CONFIRM_MODE, WORK_DIR
from policy import shell as shell_policy

SAFE, CONFIRM, DENY = shell_policy.SAFE, shell_policy.CONFIRM, shell_policy.DENY
SHELL = os.environ.get("SHELL_PATH") or ("/bin/zsh" if os.path.exists("/bin/zsh") else "/bin/bash")
MAX_OUTPUT = int(os.environ.get("MAX_TOOL_OUTPUT", "6000"))


@dataclass
class ToolResult:
    text: str                        # 返回给模型的结果
    image_png: bytes | None = None   # 截图（由 bot 发给用户）


@dataclass
class Tool:
    spec: dict                                     # OpenAI function calling 格式
    fn: Callable[..., ToolResult]
    risk: str | Callable[[dict], str]              # safe / confirm，或按参数判断的函数（还可以返回 deny）
    describe: Callable[[dict], str] | None = None  # 给用户看的操作说明


REGISTRY: dict[str, Tool] = {}


def tool(description: str, risk: str | Callable[[dict], str] = SAFE, show: Callable[[dict], str] | None = None,
         optional: tuple[str, ...] = (), **params: dict):
    """登记一个工具：工具名是函数名，show 生成给用户看的操作说明，params 是各参数的 JSON Schema。"""
    def register(fn: Callable[..., ToolResult]):
        REGISTRY[fn.__name__] = Tool(
            {"name": fn.__name__, "description": description, "parameters": {
                "type": "object", "properties": params, "required": [p for p in params if p not in optional]}},
            fn, risk, show)
        return fn
    return register


def openai_tools() -> list[dict]:
    return [{"type": "function", "function": t.spec} for t in REGISTRY.values()]


# ── 风险判断 ─────────────────────────────────────────────────────────


def risk_of(name: str, args: dict) -> str:
    t = REGISTRY.get(name)
    if t is None:
        return CONFIRM
    return t.risk(args) if callable(t.risk) else t.risk


def shell_risk(args: dict) -> str:
    return shell_policy.classify(str(args.get("command", "")), WORK_DIR)


def denied_reason(name: str, args: dict) -> str | None:
    """不允许执行（即使用户确认）的操作，返回原因。"""
    if risk_of(name, args) == DENY:
        return "已拒绝：命令涉及密钥或密码文件，bot 不能读取或改动它们。请用户自己在终端里操作。"
    return None


def needs_confirmation(name: str, args: dict) -> bool:
    risk = risk_of(name, args)
    if risk == DENY or CONFIRM_MODE == "never":
        return False  # deny 不必询问，execute() 会直接拒绝
    return CONFIRM_MODE == "always" or risk != SAFE


def describe_action(name: str, args: dict) -> str:
    """给用户看的操作说明（确认提示用）。"""
    t = REGISTRY.get(name)
    if t and t.describe:
        return t.describe(args)
    return f"{name} {json.dumps(args, ensure_ascii=False)}" if args else name


# ── 执行 ─────────────────────────────────────────────────────────────

_running: set[subprocess.Popen] = set()
_lock = threading.Lock()


def clip(s: str) -> str:
    s = s.strip()
    if len(s) > MAX_OUTPUT:
        s = s[:MAX_OUTPUT // 2] + f"\n…（省略 {len(s) - MAX_OUTPUT} 字符）…\n" + s[-MAX_OUTPUT // 2:]
    return s or "（无输出）"


def _kill(p: subprocess.Popen) -> None:
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def run(argv: list[str], timeout: int = 60, cwd: str | None = None, env: dict | None = None) -> tuple[int, str]:
    """执行命令，返回 (退出码, 输出)。放在独立的进程组里，超时或中断时连同子进程一起结束。"""
    try:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, errors="replace", cwd=cwd or WORK_DIR, env=env, start_new_session=True)
    except FileNotFoundError as e:
        return -1, f"命令或目录不存在：{e}"
    with _lock:
        _running.add(p)
    try:
        out, err = p.communicate(timeout=timeout)
        note = "" if p.returncode != -signal.SIGKILL else "\n（命令被中断）"
    except subprocess.TimeoutExpired:
        _kill(p)
        out, err = p.communicate()
        note = f"\n（超过 {timeout} 秒，已结束）"
    finally:
        with _lock:
            _running.discard(p)
    return p.returncode, out + (f"\n[stderr]\n{err}" if err.strip() else "") + note


def stop_running() -> int:
    """中断正在执行的命令，返回中断了几个。"""
    with _lock:
        procs = list(_running)
    for p in procs:
        _kill(p)
    return len(procs)


def execute(name: str, args: dict) -> ToolResult:
    """同步执行工具（调用方放到线程里跑）。"""
    if reason := denied_reason(name, args):
        return ToolResult(reason)
    t = REGISTRY.get(name)
    if t is None:
        return ToolResult(f"未知工具 {name}")
    try:
        return t.fn(**args)
    except TypeError as e:
        return ToolResult(f"参数错误：{e}")
    except Exception as e:  # 工具出错不能让 bot 崩溃
        return ToolResult(f"执行出错：{e}")
