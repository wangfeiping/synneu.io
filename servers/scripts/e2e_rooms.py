"""联调脚本共用：从 servers/.env 读服务器地址；测试结束（包括失败）时删除测试中新建的房间，不在 @test 的会话列表里留下重复会话。"""

import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

import httpx


def default_host() -> str | None:
    """--host 的默认值：环境变量 PUBLIC_HOST，或 servers/.env 里的同名变量；都没有时返回 None。"""
    if h := os.environ.get("PUBLIC_HOST"):
        return h
    env = Path(__file__).resolve().parent.parent / ".env"
    for line in env.read_text().splitlines() if env.is_file() else []:
        if line.startswith("PUBLIC_HOST="):
            return line.split("=", 1)[1].strip() or None
    return None


@asynccontextmanager
async def temp_rooms(client: httpx.AsyncClient):
    created: list[tuple[str, str, str]] = []  # (接口前缀, 房间, 建房账号的 Authorization)

    async def record(r: httpx.Response) -> None:
        if r.request.method == "POST" and r.request.url.path.endswith("/createRoom") and r.status_code == 200:
            await r.aread()
            created.append((str(r.request.url).removesuffix("/createRoom"), r.json()["room_id"],
                            r.request.headers["Authorization"]))

    client.event_hooks = {**client.event_hooks, "response": [*client.event_hooks["response"], record]}
    try:
        yield
    finally:
        for base, room, auth in created:
            for action in ("leave", "forget"):
                try:
                    r = await client.post(f"{base}/rooms/{quote(room)}/{action}", headers={"Authorization": auth}, json={})
                    r.raise_for_status()
                except httpx.HTTPError as e:
                    print(f"  · 测试房间 {room} 没有清理（{action}）：{e}")
                    break
