"""读取 config.yaml：供应商、模型、调用方。"""

from __future__ import annotations

import base64
import hmac
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

_VAR = re.compile(r"\$\{(\w+)(?::-([^}]*))?\}")


@dataclass
class Provider:
    name: str
    type: str
    base_url: str
    api_key: str = ""
    paid: bool = False
    max_concurrency: int = 0
    reserved_realtime: int = 0

    @property
    def missing_key(self) -> bool:
        return self.type in ("anthropic", "gemini") and not self.api_key


@dataclass
class Model:
    name: str
    provider: Provider
    model: str
    kind: str = "chat"
    defaults: dict = field(default_factory=dict)
    # 供应商的次数限制（按实际模型计算，几个名字指向同一个模型时合在一起）；0 = 不限
    rpm: int = 0                    # 每分钟，超出时排队
    rpd: int = 0                    # 每天，用完当天拒绝
    timeout: float = 0              # 等多少秒没有开始回答就放弃这一次；0 = 不限
    retries: int = 0                # 超时、限流、上游故障时最多重试几次（重试也占次数）


@dataclass
class Client:
    name: str
    token: str
    models: list[str]
    priority: str = "normal"        # normal | realtime
    paid_tokens_per_day: int = 0
    agents: list[str] = field(default_factory=list)   # 可以使用的 agent（<主机>.<名字>）
    agent_host: str = ""                              # 允许以这个主机名登记 agent


def _expand(v):
    if isinstance(v, str):
        # 变量存在但为空时也用默认值（compose 会把未设置的变量传成空串）
        return _VAR.sub(lambda m: os.environ.get(m[1]) or m[2] or "", v)
    if isinstance(v, dict):
        return {k: _expand(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_expand(x) for x in v]
    return v


@dataclass
class Config:
    providers: dict[str, Provider]
    models: dict[str, Model]
    clients: list[Client]

    @classmethod
    def load(cls, path: str | Path) -> "Config":
        raw = _expand(yaml.safe_load(Path(path).read_text()))
        providers = {}
        for n, p in raw["providers"].items():
            if p["type"] not in ("openai", "anthropic", "duplex", "gemini"):
                raise ValueError(f"供应商 {n}：未知类型 {p['type']}")
            providers[n] = Provider(name=n, **{**p, "base_url": p["base_url"].rstrip("/")})
        models = {}
        for n, m in raw["models"].items():
            if target := m.get("alias"):        # 另一个模型的别名，参数也用它的
                if target not in raw["models"] or "alias" in raw["models"][target]:
                    raise ValueError(f"模型 {n} 指向不存在的模型 {target}")
                m = raw["models"][target]
            defaults = dict(m.get("defaults") or {})
            if ref := defaults.pop("speaker_ref", None):    # 参考声音文件，相对于 config.yaml
                defaults["speaker_ref_b64"] = base64.b64encode((Path(path).parent / ref).read_bytes()).decode()
            models[n] = Model(name=n, **{**m, "provider": providers[m["provider"]], "defaults": defaults})
        clients = []
        for n, c in raw["clients"].items():
            if not c.get("token"):
                continue
            if len(c["token"]) < 16:
                raise ValueError(f"调用方 {n} 的令牌太短（至少 16 位）")
            if unknown := [m for m in c.get("models", []) if m not in models]:
                raise ValueError(f"调用方 {n} 引用了不存在的模型：{unknown}")
            clients.append(Client(name=n, **{"models": [], **c, "paid_tokens_per_day": int(c.get("paid_tokens_per_day") or 0)}))
        if len({c.token for c in clients}) != len(clients):
            raise ValueError("有两个调用方使用了相同的令牌")
        hosts = [c.agent_host for c in clients if c.agent_host]
        if len(set(hosts)) != len(hosts) or any("." in h for h in hosts):
            raise ValueError("agent_host 重复，或含有 “.”")
        return cls(providers, models, clients)

    def client_for(self, token: str) -> Client | None:
        found = None
        for c in self.clients:
            if hmac.compare_digest(c.token.encode(), token.encode()):
                found = c
        return found
