"""各接口共用：错误、鉴权、读取请求。"""

from __future__ import annotations

import json

from fastapi import Request

from config import Client

MAX_BODY = 50 * 1024 * 1024


class ApiError(Exception):
    def __init__(self, status: int, message: str, code: str = "invalid_request_error") -> None:
        self.status, self.message, self.code = status, message, code


def authenticate(req: Request, key_header: str = "x-api-key") -> Client:
    auth = req.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else req.headers.get(key_header, "")
    client = req.app.state.cfg.client_for(token) if token else None
    if client is None:
        raise ApiError(401, "令牌无效", "authentication_error")
    return client


async def read_json(req: Request) -> dict:
    raw = await read_body(req)
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise ApiError(400, "请求体不是 JSON 对象")
    return body


async def read_body(req: Request) -> bytes:
    data = bytearray()
    async for part in req.stream():
        data += part
        if len(data) > MAX_BODY:
            raise ApiError(413, "请求体超过 50 MB")
    return bytes(data)
