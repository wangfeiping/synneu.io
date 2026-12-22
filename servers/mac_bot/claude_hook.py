"""Claude Code 的 hook：把 claude 的事件（需要确认、提问、完成一轮）记到 mac_bot 的事件文件里。

  python claude_hook.py install     # 在 ~/.claude/settings.json 里注册（可重复运行）
  python claude_hook.py uninstall   # 移除
  （Claude Code 调用时不带参数，事件 JSON 从 stdin 读入）

只处理在 tmux 会话里运行的 claude（mac_bot 要靠会话名把你的回复送回去）；`claude -p` 等不在 tmux 里的直接忽略。
hook 总是以退出码 0 结束、异步运行，不会阻塞或改变 claude 的行为。只用标准库。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVENTS = HERE / "state" / "claude-events.jsonl"
SETTINGS = Path.home() / ".claude" / "settings.json"
TMUX = next((p for p in (Path.home() / ".local/bin/tmux", Path("/opt/homebrew/bin/tmux"), Path("/usr/bin/tmux"))
             if p.exists()), Path("tmux"))
MARK = "claude_hook.py"
# 需要用户回应的通知；idle_prompt（空闲 60 秒提醒）等不转发
NOTIFY_TYPES = {"permission_prompt", "elicitation_dialog", "elicitation_url_dialog", "agent_needs_input"}


def record() -> None:
    pane = os.environ.get("TMUX_PANE")
    if not pane:
        return
    data = json.load(sys.stdin)
    event = data.get("hook_event_name", "")
    if event == "Notification" and data.get("notification_type") not in NOTIFY_TYPES:
        return
    if event == "PreToolUse" and data.get("tool_name") != "AskUserQuestion":
        return
    session = subprocess.run([str(TMUX), "display-message", "-p", "-t", pane, "#S"],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    if not session:
        return
    out = {
        "time": time.time(), "event": event, "session": session, "pane": pane, "cwd": data.get("cwd"),
        "type": data.get("notification_type"), "message": data.get("message"),
        "last": (data.get("last_assistant_message") or "")[:4000] if event == "Stop" else None,
        "questions": (data.get("tool_input") or {}).get("questions") if event == "PreToolUse" else None,
    }
    EVENTS.parent.mkdir(parents=True, exist_ok=True)
    with EVENTS.open("a") as f:
        f.write(json.dumps(out, ensure_ascii=False) + "\n")


def _hook_entries() -> dict:
    cmd = f'"{sys.executable}" "{Path(__file__).resolve()}"'
    h = {"type": "command", "command": cmd, "async": True, "timeout": 10}
    return {
        "Notification": [{"hooks": [h]}],
        "Stop": [{"hooks": [h]}],
        "PreToolUse": [{"matcher": "AskUserQuestion", "hooks": [h]}],
    }


def _strip_ours(cfg: dict) -> dict:
    hooks = cfg.get("hooks", {})
    for event in list(hooks):
        groups = [g for g in hooks[event] if not any(MARK in h.get("command", "") for h in g.get("hooks", []))]
        if groups:
            hooks[event] = groups
        else:
            del hooks[event]
    if not hooks:
        cfg.pop("hooks", None)
    return cfg


def install(remove: bool = False) -> None:
    cfg = json.loads(SETTINGS.read_text()) if SETTINGS.exists() else {}
    cfg = _strip_ours(cfg)
    if not remove:
        for event, groups in _hook_entries().items():
            cfg.setdefault("hooks", {}).setdefault(event, []).extend(groups)
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    print(("已移除" if remove else "已注册") + f" mac_bot 的 claude hooks：{SETTINGS}")


if __name__ == "__main__":
    if sys.argv[1:] == ["install"]:
        install()
    elif sys.argv[1:] == ["uninstall"]:
        install(remove=True)
    else:
        try:
            record()
        except Exception as e:  # 永远不影响 claude
            print(f"mac_bot claude hook: {e}", file=sys.stderr)
        sys.exit(0)
