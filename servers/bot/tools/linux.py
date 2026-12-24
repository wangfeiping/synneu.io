"""Linux 工具：执行命令、系统状态、本项目的服务（状态、日志、重启）。

bot 用低权限用户运行，看不到 docker。服务相关操作通过启动固定的 systemd 单元 synneu-op@<操作> 完成：
polkit 只允许它启动这一种单元，单元以 root 运行 deploy/ubuntu/op，由脚本核对操作名单（见 deploy/ubuntu.md）。
"""

from __future__ import annotations

from pathlib import Path

from tools.common import CONFIRM, HIGH, SHELL, ToolResult, clip, run, shell_risk, tool

OP_OUTPUT = Path("/run/synneu-op")
# 可以重启的服务，必须和 deploy/ubuntu/op 里的名单一致。不含 postgres：重启数据库请用户自己操作
SERVICES = ("synapse", "element", "livekit", "rtc-auth", "model-gateway", "speech", "voice-agent", "qwen-bot", "claude-bot",
            "omni", "duplex-agent", "ollama")


def _op(op: str, timeout: int = 120) -> ToolResult:
    code, out = run(["systemctl", "start", "--no-ask-password", f"synneu-op@{op}.service"], timeout)
    try:
        out = (OP_OUTPUT / f"{op}.out").read_text(errors="replace")
    except OSError:
        pass  # 单元没有运行起来：显示 systemctl 的输出
    return ToolResult(("" if code == 0 else f"失败（退出码 {code}）\n") + clip(out))


def _shell_risk(args: dict) -> str:
    risk = shell_risk(args)
    return HIGH if risk == CONFIRM else risk  # 这台机器上运行着全部服务：命令只接受文字确认


@tool("在这台 Ubuntu 服务器上执行一条 shell 命令，返回输出。用于查看文件、系统信息、运行脚本等。有副作用的命令会先请用户确认。"
      "没有 root 权限；查看或重启本项目的服务请用专门的工具。",
      risk=_shell_risk, show=lambda a: f"在终端执行：{a.get('command', '')}", optional=("timeout",),
      command={"type": "string", "description": "要执行的 shell 命令"},
      timeout={"type": "integer", "description": "超时秒数，默认 60"})
def run_shell(command: str, timeout: int = 60) -> ToolResult:
    code, out = run([SHELL, "-c", command], timeout=max(1, min(int(timeout or 60), 600)))
    return ToolResult(f"退出码 {code}\n{clip(out)}")


def _gpu() -> str:
    lines = []
    for busy in sorted(Path("/sys/class/drm").glob("card*/device/gpu_busy_percent")):
        d = busy.parent
        try:
            used, total = (int((d / f"mem_info_vram_{k}").read_text()) / 2**30 for k in ("used", "total"))
            lines.append(f"GPU 使用率 {busy.read_text().strip()}%，显存 {used:.1f}/{total:.1f} GB")
        except (OSError, ValueError):
            continue
    return "\n".join(lines)


@tool("查看这台服务器的状态：开机时长和负载、内存、磁盘、GPU、启动失败的系统服务。")
def system_status() -> ToolResult:
    _, out = run([SHELL, "-c", "uptime; echo; free -h; echo; df -h -x tmpfs -x devtmpfs -x overlay -x efivarfs -x squashfs; echo; "
                               "systemctl --failed --no-pager --no-legend | sed 's/^/启动失败：/'"], timeout=20)
    return ToolResult(clip(f"{out.strip()}\n{_gpu()}"))


@tool("查看私有通信网络各个服务（容器）的运行状态。")
def service_status() -> ToolResult:
    return _op("status", 30)


@tool("查看某个服务最近的日志。", show=lambda a: f"查看日志：{a.get('name', '')}", name={"type": "string", "enum": list(SERVICES)})
def service_logs(name: str) -> ToolResult:
    return _op(f"logs:{name}", 30) if name in SERVICES else ToolResult(f"没有这个服务：{name}。可选：{'、'.join(SERVICES)}")


@tool("重启某个服务。会先请用户确认。", risk=CONFIRM, show=lambda a: f"重启服务：{a.get('name', '')}",
      name={"type": "string", "enum": list(SERVICES)})
def restart_service(name: str) -> ToolResult:
    return _op(f"restart:{name}") if name in SERVICES else ToolResult(f"不能重启：{name}。可选：{'、'.join(SERVICES)}")
