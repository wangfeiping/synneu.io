"""工具的公共部分：登记、风险判断、执行。文字和语音、macOS 和 Linux 共用。

安全模型：
  - 只有允许的账号能让 bot 做事（在 bot 层检查）；
  - 每个工具有风险等级：safe 直接执行；confirm 要用户明确回复“确认”；deny 即使确认也不执行。
    确认由程序判断（文字：用户下一条消息；语音：用户最后一句话），模型不能替用户确认；
  - high 只接受文字确认，不接受语音（语音识别可能听错）；
  - run_shell 按 policy/shell.py 判断每条命令；
  - 配置 confirm: always 时所有工具都要确认，never 时都不用（不建议）。deny 不受影响。
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Callable

from core.settings import CONFIRM_MODE, WORK_DIR
from policy import audit, shell as shell_policy

SAFE, CONFIRM, DENY = shell_policy.SAFE, shell_policy.CONFIRM, shell_policy.DENY
HIGH = "high"
SHELL = os.environ.get("SHELL_PATH") or ("/bin/zsh" if os.path.exists("/bin/zsh") else "/bin/bash")
MAX_OUTPUT = int(os.environ.get("MAX_TOOL_OUTPUT", "6000"))


@dataclass
class ToolResult:
    text: str                        # 返回给模型的结果
    image_png: bytes | None = None   # 截图（由 bot 发给用户）
    confirm_next: bool = False       # 只做了准备（如把鼠标移过去）：由程序接着请用户确认同一个操作，不靠模型再调用一次


@dataclass
class Tool:
    spec: dict                                     # OpenAI function calling 格式
    fn: Callable[..., ToolResult]
    risk: str | Callable[[dict], str]              # safe / confirm / high，或按参数判断的函数（还可以返回 deny）
    describe: Callable[[dict], str] | None = None  # 给用户看的操作说明
    screen: Callable[[dict], bool] | None = None   # 是否操作界面：是的话执行前后都看画面确认（见 verify.py）


REGISTRY: dict[str, Tool] = {}


def tool(description: str, risk: str | Callable[[dict], str] = SAFE, show: Callable[[dict], str] | None = None,
         optional: tuple[str, ...] = (), screen: bool | Callable[[dict], bool] = False, **params: dict):
    """登记一个工具：工具名是函数名，show 生成给用户看的操作说明，params 是各参数的 JSON Schema。"""
    def register(fn: Callable[..., ToolResult]):
        REGISTRY[fn.__name__] = Tool(
            {"name": fn.__name__, "description": description, "parameters": {
                "type": "object", "properties": params, "required": [p for p in params if p not in optional]}},
            fn, risk, show, screen if callable(screen) else (lambda _: True) if screen else None)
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


def text_only(name: str, args: dict) -> bool:
    """只能用文字确认的操作。"""
    return risk_of(name, args) == HIGH


def describe_action(name: str, args: dict) -> str:
    """给用户看的操作说明（确认提示用）。"""
    t = REGISTRY.get(name)
    if t and t.describe:
        return t.describe(args)
    return f"{name} {json.dumps(args, ensure_ascii=False)}" if args else name


# ── 执行 ─────────────────────────────────────────────────────────────

scope: ContextVar[str] = ContextVar("scope", default="")  # 哪个房间 / 哪通电话在执行（asyncio.to_thread 会带到线程里）
_running: dict[subprocess.Popen, str] = {}
_lock = threading.Lock()
_SECRET_ENV = re.compile(r"PASSWORD|TOKEN|SECRET|KEY", re.I)


def _clean_env() -> dict:
    """执行命令时不带 bot 自己的密码和令牌。"""
    return {k: v for k, v in os.environ.items() if not _SECRET_ENV.search(k)}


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


def run(argv: list[str], timeout: int = 60, cwd: str | None = None) -> tuple[int, str]:
    """执行命令，返回 (退出码, 输出)。放在独立的进程组里，超时或中断时连同子进程一起结束。"""
    try:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, errors="replace", cwd=cwd or WORK_DIR, env=_clean_env(), start_new_session=True)
    except FileNotFoundError as e:
        return -1, f"命令或目录不存在：{e}"
    with _lock:
        _running[p] = scope.get()
    try:
        out, err = p.communicate(timeout=timeout)
        note = "" if p.returncode != -signal.SIGKILL else "\n（命令被中断）"
    except subprocess.TimeoutExpired:
        _kill(p)
        out, err = p.communicate()
        note = f"\n（超过 {timeout} 秒，已结束）"
    finally:
        with _lock:
            _running.pop(p, None)
    return p.returncode, out + (f"\n[stderr]\n{err}" if err.strip() else "") + note


def stop_running(where: str) -> int:
    """中断某个房间（或通话）正在执行的命令，返回中断了几个。"""
    with _lock:
        procs = [p for p, s in _running.items() if s == where]
    for p in procs:
        _kill(p)
    return len(procs)


def execute(name: str, args: dict, *, who: str, via: str, approved: bool = False) -> ToolResult:
    """同步执行工具（调用方放到线程里跑），并写审计日志。需要确认而没有 approved 的不会执行。"""
    action = describe_action(name, args)
    if reason := denied_reason(name, args):
        audit.record(who, via, action, "refused")
        return ToolResult(reason)
    t = REGISTRY.get(name)
    if t is None:
        return ToolResult(f"未知工具 {name}")
    if needs_confirmation(name, args) and not approved:
        audit.record(who, via, action, "refused", "没有得到确认")
        return ToolResult("没有执行：这个操作需要用户确认。")
    try:
        if t.screen and t.screen(args):
            from tools import verify
            r = verify.around(action, lambda: t.fn(**args))
        else:
            r = t.fn(**args)
    except TypeError as e:
        r = ToolResult(f"参数错误：{e}")
    except Exception as e:  # 工具出错不能让 bot 崩溃
        r = ToolResult(f"执行出错：{e}")
    audit.record(who, via, action, "confirmed" if approved else "auto", r.text)
    return r
