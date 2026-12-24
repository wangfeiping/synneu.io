"""Matrix Client-Server API（只用到的部分，不依赖 SDK）。"""

from __future__ import annotations

import json
import time
from urllib.parse import quote

import httpx

from core.settings import HS, MX_PASSWORD, MX_USER, STATE_DIR


class Matrix:
    def __init__(self, device_name: str) -> None:
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10))
        self.token = ""
        self.device_name = device_name
        self._txn = int(time.time() * 1000)
        self._cache = STATE_DIR / f"session-{device_name}.json"

    def _h(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"}

    async def login(self) -> None:
        if self._cache.exists():
            self.token = json.loads(self._cache.read_text())["access_token"]
            r = await self.http.get(f"{HS}/_matrix/client/v3/account/whoami", headers=self._h())
            if r.status_code == 200:
                return
        r = await self.http.post(f"{HS}/_matrix/client/v3/login", json={
            "type": "m.login.password",
            "identifier": {"type": "m.id.user", "user": MX_USER},
            "password": MX_PASSWORD,
            "initial_device_display_name": f"bot ({self.device_name})",
        })
        r.raise_for_status()
        self.token = r.json()["access_token"]
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self._cache.touch(mode=0o600)
        self._cache.write_text(json.dumps({"access_token": self.token}))

    async def _request(self, method: str, path: str, **kw) -> dict:
        r = await self.http.request(method, f"{HS}{path}", headers=self._h(), **kw)
        r.raise_for_status()
        return r.json()

    async def get(self, path: str, **params) -> dict:
        return await self._request("GET", path, params=params)

    async def post(self, path: str, body: dict) -> dict:
        return await self._request("POST", path, json=body)

    async def put(self, path: str, body: dict) -> dict:
        return await self._request("PUT", path, json=body)

    async def send(self, room_id: str, content: dict) -> str:
        self._txn += 1
        res = await self.put(f"/_matrix/client/v3/rooms/{quote(room_id)}/send/m.room.message/{self._txn}", content)
        return res["event_id"]

    async def send_text(self, room_id: str, text: str, notice: bool = False, **extra) -> str:
        return await self.send(room_id, {"msgtype": "m.notice" if notice else "m.text", "body": text, **extra})

    async def edit(self, room_id: str, event_id: str, text: str) -> None:
        await self.send(room_id, {
            "msgtype": "m.text", "body": "* " + text,
            "m.new_content": {"msgtype": "m.text", "body": text},
            "m.relates_to": {"rel_type": "m.replace", "event_id": event_id},
        })

    async def send_image(self, room_id: str, png: bytes, name: str = "screenshot.png") -> None:
        r = await self.http.post(
            f"{HS}/_matrix/media/v3/upload", params={"filename": name},
            headers={**self._h(), "Content-Type": "image/png"}, content=png,
        )
        r.raise_for_status()
        await self.send(room_id, {
            "msgtype": "m.image", "body": name, "url": r.json()["content_uri"],
            "info": {"mimetype": "image/png", "size": len(png)},
        })

    async def typing(self, room_id: str, on: bool) -> None:
        try:
            await self.put(f"/_matrix/client/v3/rooms/{quote(room_id)}/typing/{quote(MX_USER)}",
                           {"typing": on, "timeout": 60000} if on else {"typing": False})
        except httpx.HTTPError:
            pass

    async def join(self, room_id: str) -> None:
        await self.post(f"/_matrix/client/v3/join/{quote(room_id)}", {})

    async def leave(self, room_id: str) -> None:
        await self.post(f"/_matrix/client/v3/rooms/{quote(room_id)}/leave", {})
