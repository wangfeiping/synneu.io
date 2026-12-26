"""rtc-auth：用 Matrix 账号换 LiveKit 令牌。

客户端带着自己的 Matrix access token 来请求；服务端向 homeserver 校验身份（whoami），
如果指定了 Matrix 房间，还要校验用户是不是该房间成员，然后签发 LiveKit JWT：

  - LiveKit identity = Matrix 用户 ID（如 @me:synneu.io）：文字和语音共用一套账号
  - 每通电话对应一个 LiveKit 房间：App 每次拨打生成唯一的 call_id，断线重连时带同一个，回到同一个房间和同一个 AI；
    没带 call_id 时每个 Matrix 房间对应一个 LiveKit 房间
  - person=true 是打给真人：不派发 AI，双方带同一个 call_id（由 Matrix 消息 io.synneu.call 告诉对方）进同一个房间
  - agent=true 时在令牌里写入 RoomAgentDispatch：房间创建时 LiveKit 自动把语音 AI 派发进来
  - mode=duplex（真全双工）时不走 agent 派发，而是通知 duplex-agent 加入房间（端到端语音模型，单路）

另外提供用户目录 /v1/users：App 的联系人列表和搜索。名单就是 homeserver 上的账号，AI 的说明写在 ai-users.json。

作用和 Element 的 lk-jwt-service 相同。没有用它，是因为 lk-jwt-service 通过联邦 API
按 server_name 校验 OpenID，而这里关闭了联邦，域名也还没有解析到本机。
"""

import asyncio
import datetime
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from urllib.parse import quote

import asyncpg
import httpx
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from livekit import api
from typing import Literal

from pydantic import BaseModel, Field

log = logging.getLogger("rtc-auth")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

HS = os.environ.get("HOMESERVER_URL", "http://synapse:8008").rstrip("/")
LK_KEY = os.environ["LIVEKIT_API_KEY"]
LK_SECRET = os.environ["LIVEKIT_API_SECRET"]
LK_PUBLIC_URL = os.environ["LIVEKIT_PUBLIC_URL"]
LK_PORT = int(os.environ.get("LIVEKIT_PORT", "50002"))
LK_TLS_PORT = int(os.environ.get("LIVEKIT_TLS_PORT", "50012"))

# 返回给 App 的 LiveKit 地址跟随 App 访问本服务时用的主机名（局域网 IP、公网 IPv6、域名都适用）；
# 设为 0 则总是用 LIVEKIT_PUBLIC_URL
LK_URL_FROM_HOST = os.environ.get("LIVEKIT_URL_FROM_HOST", "1") != "0"
# 语音 AI 列表 "agent_name=@matrix:user,..."；第一个为默认
VOICE_AGENTS: dict[str, str] = dict(
    item.split("=", 1) for item in os.environ.get("VOICE_AGENTS", "voice-ai=").split(",") if "=" in item
)
DEFAULT_AGENT = next(iter(VOICE_AGENTS))
# 真全双工：duplex-agent 的地址、调用密钥，以及它写通话记录用的 Matrix 账号
DUPLEX_AGENT_URL = os.environ.get("DUPLEX_AGENT_URL", "").rstrip("/")
DUPLEX_JOIN_SECRET = os.environ.get("DUPLEX_JOIN_SECRET") or LK_SECRET
DUPLEX_MATRIX_USER = os.environ.get("DUPLEX_MATRIX_USER") or VOICE_AGENTS.get(DEFAULT_AGENT, "")
# App 换用局域网地址前核对服务器身份用的密钥（打包时写进 App）；为空则不提供
IDENTITY_KEY = os.environ.get("SERVER_IDENTITY_KEY", "")
# 用户目录：只读数据库账号（directory-role.sql），以及哪些账号是 AI
DIRECTORY_DB = os.environ.get("DIRECTORY_DB", "")
AI_USERS: dict[str, dict] = json.loads((Path(__file__).parent / "ai-users.json").read_text())
DIRECTORY_CACHE_SECONDS = 5
TOKEN_TTL = datetime.timedelta(hours=6)

app = FastAPI(title="synneu rtc-auth")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
http = httpx.AsyncClient(timeout=10)


class TokenRequest(BaseModel):
    room_id: str | None = None   # Matrix 房间 ID；为空则使用用户自己的私人语音房间
    call_id: str | None = Field(None, pattern="^[0-9a-f]{32}$")  # 这通电话的唯一 ID，重连时不变
    agent: bool = True           # 是否派发语音 AI 进房间
    person: bool = False         # 打给真人：不派发 AI，必须带 room_id 和 call_id
    agent_name: str | None = None  # 指定语音 AI；为空则按房间成员自动选择（有 @mac 就派 mac-ai）
    mode: Literal["standard", "duplex"] = "standard"  # standard：识别→LLM→合成；duplex：端到端真全双工


class TokenResponse(BaseModel):
    url: str
    token: str
    room: str
    identity: str
    agent: str | None = None
    mode: str = "standard"  # 实际使用的模式（和带工具的 AI 通话时会从 duplex 改为 standard）


async def _mx_get(path: str, token: str) -> httpx.Response:
    return await http.get(f"{HS}{path}", headers={"Authorization": f"Bearer {token}"})


def _livekit_url(host_header: str, proto: str = "") -> str:
    """Host 头 → ws://同一主机:LiveKit 端口；App 经 HTTPS（nginx）访问时返回 wss 地址。IPv6 形如 [2400::1]:50001。"""
    h = host_header.strip()
    if not (LK_URL_FROM_HOST and h):
        return LK_PUBLIC_URL
    if h.startswith("["):
        host = h[: h.find("]") + 1] if "]" in h else ""
    else:
        host = h.rsplit(":", 1)[0] if h.count(":") == 1 else h
    if not host or any(c in host for c in "/@?#"):
        return LK_PUBLIC_URL
    return f"wss://{host}:{LK_TLS_PORT}" if proto == "https" else f"ws://{host}:{LK_PORT}"


def _room_name(prefix: str, key: str) -> str:
    return f"{prefix}_{hashlib.sha256(key.encode()).hexdigest()[:20]}"


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/v1/identity")
async def identity(nonce: str = Query(pattern="^[0-9a-f]{32}$")):
    """证明这里是自己的服务器：App 离开家后，同一个局域网 IP 可能是别人的设备，不能直接把登录凭据发过去。"""
    if not IDENTITY_KEY:
        raise HTTPException(404, "SERVER_IDENTITY_KEY 未设置")
    return {"proof": hmac.new(IDENTITY_KEY.encode(), f"synneu-identity:{nonce}".encode(), hashlib.sha256).hexdigest()}


async def _authenticate(authorization: str) -> tuple[str, str]:
    """校验 Matrix access token，返回 (token, 用户 ID)。"""
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "missing Matrix access token")
    mx_token = authorization[7:].strip()

    r = await _mx_get("/_matrix/client/v3/account/whoami", mx_token)
    if r.status_code != 200:
        raise HTTPException(401, "invalid Matrix access token")
    return mx_token, r.json()["user_id"]


# ── 用户目录 ─────────────────────────────────────────────────────────

class User(BaseModel):
    user_id: str
    name: str
    ai: bool
    about: str = ""
    call: bool   # 能不能打电话：真人都可以，AI 要有语音端


_directory: tuple[float, list[User]] = (0.0, [])


USERS_SQL = ("SELECT u.name AS user_id, p.displayname FROM users u LEFT JOIN profiles p ON p.full_user_id = u.name "
             "WHERE u.deactivated = 0 AND u.is_guest = 0 AND NOT u.locked AND NOT u.suspended")


def _sqlite_users(path: str) -> list[dict]:
    db = sqlite3.connect(f"file:{quote(path)}?mode=ro", uri=True, timeout=5)      # 只读
    try:
        return [{"user_id": u, "displayname": n} for u, n in db.execute(USERS_SQL)]
    finally:
        db.close()


async def _users() -> list[User]:
    """全部可用账号：AI 在前，其余按名称排序。"""
    global _directory
    if time.monotonic() - _directory[0] < DIRECTORY_CACHE_SECONDS and _directory[1]:
        return _directory[1]
    if not DIRECTORY_DB:
        raise HTTPException(503, "用户目录未启用（DIRECTORY_DB 未设置，先运行 scripts/init.sh）")
    try:
        if DIRECTORY_DB.startswith("sqlite:"):      # Mac 上的 Synapse 用 SQLite（servers/macos），值是 sqlite:<文件路径>
            rows = await asyncio.to_thread(_sqlite_users, DIRECTORY_DB.removeprefix("sqlite:"))
        else:
            db = await asyncpg.connect(DIRECTORY_DB, timeout=5)
            try:
                rows = await db.fetch(USERS_SQL, timeout=5)
            finally:
                await db.close()
    except (OSError, asyncpg.PostgresError, sqlite3.Error, TimeoutError) as e:
        log.error("directory: %r", e)
        raise HTTPException(503, "用户目录暂时不可用") from e
    callable_ai = set(VOICE_AGENTS.values())
    order = list(AI_USERS)
    out = []
    for row in rows:
        uid = row["user_id"]
        local = uid[1:].split(":", 1)[0]
        ai = AI_USERS.get(local)
        name = row["displayname"] or local
        if ai and name == local:
            name = ai["name"]  # AI 没有设置过显示名
        out.append(User(user_id=uid, name=name, ai=ai is not None, about=ai["about"] if ai else "",
                        call=ai is None or uid in callable_ai))
    out.sort(key=lambda u: (0, order.index(u.user_id[1:].split(":", 1)[0]), "") if u.ai else (1, 0, u.name.lower()))
    _directory = (time.monotonic(), out)
    return out


@app.get("/v1/users", response_model=list[User])
async def users(q: str = Query("", max_length=100), limit: int = Query(100, ge=1, le=500), authorization: str = Header("")):
    """联系人列表；q 按用户 ID、名称、说明搜索（多个词都要匹配）。测试阶段所有账号互相可见，可以直接聊天和通话。"""
    _, me = await _authenticate(authorization)
    words = q.lower().split()
    found = [u for u in await _users() if u.user_id != me
             and all(w in f"{u.user_id} {u.name} {u.about}".lower() for w in words)]
    return found[:limit]


# ── 通话令牌 ─────────────────────────────────────────────────────────

@app.post("/v1/voice/token", response_model=TokenResponse)
async def voice_token(req: TokenRequest, authorization: str = Header(""), host: str = Header(""),
                      x_forwarded_proto: str = Header("")):
    mx_token, user_id = await _authenticate(authorization)

    if req.person:
        if not (req.room_id and req.call_id):
            raise HTTPException(422, "person call requires room_id and call_id")
        req.agent, req.agent_name, req.mode = False, None, "standard"
    duplex = req.mode == "duplex"
    if duplex and not DUPLEX_AGENT_URL:
        raise HTTPException(503, "真全双工模式未启用（服务端需要 docker compose --profile duplex up -d）")
    if req.agent_name and req.agent_name not in VOICE_AGENTS:
        raise HTTPException(400, f"unknown agent {req.agent_name}")
    agent_name = req.agent_name or DEFAULT_AGENT

    if req.room_id:
        r = await _mx_get(f"/_matrix/client/v3/rooms/{quote(req.room_id)}/members", mx_token)
        if r.status_code != 200:
            raise HTTPException(403, "not a member of this room")
        membership = {
            e["state_key"]: e["content"].get("membership")
            for e in r.json().get("chunk", [])
            if e.get("type") == "m.room.member"
        }
        if membership.get(user_id) != "join":
            raise HTTPException(403, "not a member of this room")
        room = _room_name("mx", req.room_id)
        if not req.agent_name:
            # 房间里有哪个语音 AI 的账号（已加入或已邀请）就派发它，例如和 @mac 的私聊 → mac-ai。
            # 默认的语音助手排最后：它可能因为以前的通话被邀请进来过，不能抢接打给 @mac 的电话
            for name, mx_user in sorted(VOICE_AGENTS.items(), key=lambda kv: kv[0] == DEFAULT_AGENT):
                if membership.get(mx_user) in ("join", "invite"):
                    agent_name = name
                    break
            if duplex and agent_name != DEFAULT_AGENT:
                # 真全双工模型不能调用工具：和 @mac 这类能操作设备的 AI 通话时改用标准语音，由它自己的语音 AI 接听
                log.info("duplex → standard: room has tool agent %s", agent_name)
                duplex = False
        agent_user = DUPLEX_MATRIX_USER if duplex else VOICE_AGENTS.get(agent_name, "")
        if req.agent and agent_user and membership.get(agent_user) not in ("join", "invite"):
            # 用发起人的身份把语音 AI 邀请进 Matrix 房间，它才能把通话记录发回来
            await http.post(
                f"{HS}/_matrix/client/v3/rooms/{quote(req.room_id)}/invite",
                headers={"Authorization": f"Bearer {mx_token}"},
                json={"user_id": agent_user, "reason": "voice call"},
            )
    else:
        room = _room_name("me", user_id)

    if req.person:
        # 双方是同一个 Matrix 房间的成员（上面已核对），带同一个 call_id，进同一个通话房间
        room = _room_name("person", f"{req.room_id}|{req.call_id}")
    elif req.call_id:
        # 带上用户 ID 一起算：别人拿到 call_id 也进不了这通电话
        room = _room_name("call", f"{room}|{user_id}|{req.call_id}")

    name = user_id
    r = await _mx_get(f"/_matrix/client/v3/profile/{quote(user_id)}/displayname", mx_token)
    if r.status_code == 200:
        name = r.json().get("displayname") or user_id

    token = (
        api.AccessToken(LK_KEY, LK_SECRET)
        .with_identity(user_id)
        .with_name(name)
        .with_ttl(TOKEN_TTL)
        .with_grants(api.VideoGrants(room_join=True, room=room, can_publish=True, can_subscribe=True))
    )
    if duplex:
        if req.agent:
            r = await http.post(
                f"{DUPLEX_AGENT_URL}/v1/join",
                headers={"Authorization": f"Bearer {DUPLEX_JOIN_SECRET}"},
                json={"room": room, "caller": user_id, "matrix_room_id": req.room_id},
            )
            if r.status_code != 200:
                detail = r.json().get("detail") if r.headers.get("content-type", "").startswith("application/json") else r.text
                raise HTTPException(r.status_code if r.status_code in (409, 503) else 502, detail or "duplex-agent 不可用")
        agent_name = "duplex-ai"
    elif req.agent:
        meta = json.dumps({"matrix_room_id": req.room_id, "user_id": user_id})
        token = token.with_room_config(
            api.RoomConfiguration(agents=[api.RoomAgentDispatch(agent_name=agent_name, metadata=meta)])
        )

    mode = "duplex" if duplex else "standard"
    log.info("token: %s → %s (room_id=%s, mode=%s, agent=%s)", user_id, room, req.room_id, mode,
             agent_name if req.agent else None)
    return TokenResponse(url=_livekit_url(host, x_forwarded_proto), token=token.to_jwt(), room=room, identity=user_id,
                         agent=agent_name if req.agent else None, mode=mode)
