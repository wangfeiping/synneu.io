"""mac_bot 公共部分：配置、Matrix 客户端、模型网关（LLM / 视觉）。"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from urllib.parse import quote

import httpx

BASE_DIR = Path(__file__).resolve().parent


def load_env(path: Path = BASE_DIR / ".env") -> None:
    """读取 .env（不依赖 python-dotenv）。已存在的环境变量优先。"""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

HS = os.environ.get("HOMESERVER_URL", "http://192.168.3.7:50000").rstrip("/")
MX_USER = os.environ.get("MATRIX_USER", "@mac:synneu.io")
MX_PASSWORD = os.environ.get("MATRIX_PASSWORD", "")
ALLOWED_USERS = {u.strip() for u in os.environ.get("ALLOWED_USERS", "").split(",") if u.strip()}
GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://192.168.3.7:50004/v1").rstrip("/")
GATEWAY_TOKEN = os.environ.get("GATEWAY_TOKEN", "")
LLM_MODEL = os.environ.get("LLM_MODEL", "qwen3.5:9b")
VISION_MODEL = os.environ.get("VISION_MODEL", "")  # 例如 qwen3-vl:32b；为空则截图不做描述
STATE_DIR = Path(os.path.expanduser(os.environ.get("STATE_DIR", str(BASE_DIR / "state"))))
DISPLAY_NAME = os.environ.get("BOT_DISPLAY_NAME", "Mac mini")
OTHER_BOTS = {s.strip() for s in os.environ.get("OTHER_BOTS", "qwen,claude,voice").split(",") if s.strip()}
LOCALPART = MX_USER.split(":")[0].lstrip("@")

SYSTEM_PROMPT = os.environ.get("SYSTEM_PROMPT") or f"""你是“{DISPLAY_NAME}”，运行在用户的 Mac mini 上的 AI 助手，是 synneu 私有通信网络的成员。
你可以通过工具操作这台 Mac：执行终端命令、打开/退出应用、打开网址、执行 AppleScript、截图、查看系统状态、调音量、发通知。
- 需要操作 Mac 时直接调用工具，不要只给出命令让用户自己执行；
- 只有真正调用了工具并拿到结果，才能说“已执行/已打开/已完成”；绝不能编造执行结果；
- 每个新请求都要重新调用工具，即使和之前的请求一样（用户重复说，通常是想再做一次或没看到结果）；
- 只处理用户最新的一条消息；历史里的命令只是参考，不要执行与最新请求无关的命令；
- 有风险的操作系统会自动请用户确认，你不需要再口头询问；
- 回答简洁，使用用户的语言；展示命令输出时只摘取关键信息。"""

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)


def gateway_headers() -> dict:
    return {"Authorization": f"Bearer {GATEWAY_TOKEN}"}


# ── Matrix ──────────────────────────────────────────────────────────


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
            "initial_device_display_name": f"mac_bot ({self.device_name})",
        })
        r.raise_for_status()
        self.token = r.json()["access_token"]
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self._cache.write_text(json.dumps({"access_token": self.token}))
        self._cache.chmod(0o600)

    async def get(self, path: str, **params) -> dict:
        r = await self.http.get(f"{HS}{path}", headers=self._h(), params=params)
        r.raise_for_status()
        return r.json()

    async def post(self, path: str, body: dict) -> dict:
        r = await self.http.post(f"{HS}{path}", headers=self._h(), json=body)
        r.raise_for_status()
        return r.json()

    async def put(self, path: str, body: dict) -> dict:
        r = await self.http.put(f"{HS}{path}", headers=self._h(), json=body)
        r.raise_for_status()
        return r.json()

    async def send(self, room_id: str, content: dict) -> str:
        self._txn += 1
        res = await self.put(f"/_matrix/client/v3/rooms/{quote(room_id)}/send/m.room.message/{self._txn}", content)
        return res["event_id"]

    async def send_text(self, room_id: str, text: str, notice: bool = False, **extra) -> str:
        return await self.send(room_id, {"msgtype": "m.notice" if notice else "m.text", "body": text, **extra})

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


# ── 模型网关 ───────────────────────────────────────────────────────


async def chat_completion(messages: list[dict], tools: list[dict] | None = None, model: str | None = None,
                          tool_choice: str | None = None) -> dict:
    body = {"model": model or LLM_MODEL, "messages": messages, "stream": False, "reasoning_effort": "none"}
    if tools:
        body["tools"] = tools
        if tool_choice:
            body["tool_choice"] = tool_choice  # "required"：必须调用工具
    async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=10)) as c:
        r = await c.post(f"{GATEWAY_URL}/chat/completions", json=body, headers=gateway_headers())
        r.raise_for_status()
        return r.json()["choices"][0]["message"]


def describe_image_sync(png: bytes) -> str:
    """用视觉模型描述截图（同步，供工具线程调用）。"""
    if not VISION_MODEL:
        return "（未配置 VISION_MODEL，无法描述屏幕内容）"
    from mac_tools import png_data_url

    body = {
        "model": VISION_MODEL,
        "stream": False,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "简要描述这张 Mac 屏幕截图：有哪些窗口/应用，主要内容是什么。用中文，不超过 150 字。"},
            {"type": "image_url", "image_url": {"url": png_data_url(png)}},
        ]}],
    }
    try:
        r = httpx.post(f"{GATEWAY_URL}/chat/completions", json=body, headers=gateway_headers(), timeout=300)
        r.raise_for_status()
        return r.json()["choices"][0]["message"].get("content", "").strip()
    except Exception as e:
        return f"（视觉模型调用失败：{e}）"
