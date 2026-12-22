"""用户最近私聊本 bot 的房间：Claude Code 的通知、来自网关的请求需要确认时，都发到这里。"""

from __future__ import annotations

import os

from core.settings import STATE_DIR

_FILE = STATE_DIR / "claude-notify-room"


def notify_room() -> str | None:
    if _FILE.exists():
        return _FILE.read_text().strip() or None
    return os.environ.get("CLAUDE_NOTIFY_ROOM") or None


def set_notify_room(room_id: str) -> None:
    if notify_room() != room_id:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        _FILE.write_text(room_id)
