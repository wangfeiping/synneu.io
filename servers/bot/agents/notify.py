"""用户最近私聊本 bot 的房间：Claude Code 的通知、来自网关的请求需要确认时，都发到这里。"""

from __future__ import annotations

import os

from core.settings import STATE_DIR

# 每行一个房间，最近私聊的在最前；用户删除会话后退回到上一个
_FILE = STATE_DIR / "claude-notify-room"
KEEP = 20


def _rooms() -> list[str]:
    return _FILE.read_text().split() if _FILE.exists() else []


def _save(rooms: list[str]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    _FILE.write_text("\n".join(rooms[:KEEP]))


def notify_room() -> str | None:
    return next(iter(_rooms()), None) or os.environ.get("CLAUDE_NOTIFY_ROOM") or None


def set_notify_room(room_id: str) -> None:
    rooms = _rooms()
    if rooms[:1] != [room_id]:
        _save([room_id, *(r for r in rooms if r != room_id)])


def forget_notify_room(room_id: str) -> None:
    rooms = _rooms()
    if room_id in rooms:
        _save([r for r in rooms if r != room_id])
