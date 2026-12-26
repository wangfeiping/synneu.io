"""排队（实时语音优先）和用量记录。只记录调用方、模型、用量、耗时和状态，不记录内容。"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import sqlite3
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from common import ApiError
from config import Model


class Gate:
    """限制同时进行的请求数。普通请求最多占用 limit - reserved 个名额，排队时实时请求优先。"""

    def __init__(self, limit: int, reserved: int = 0) -> None:
        self.limit, self.reserved, self.active = limit, reserved, 0
        self._waiters: list[tuple[int, int, asyncio.Future]] = []
        self._seq = itertools.count()

    def _free(self, realtime: bool) -> bool:
        return self.active < self.limit - (0 if realtime else self.reserved)

    def full(self) -> bool:
        return bool(self.limit) and self.active >= self.limit

    async def acquire(self, realtime: bool) -> None:
        if not self.limit:
            return
        if self._free(realtime) and not any(not f.done() and p <= (not realtime) for p, _, f in self._waiters):
            self.active += 1
            return
        fut = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiters, (int(not realtime), next(self._seq), fut))
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                self.release()  # 刚拿到名额就被取消：还回去
            raise

    def release(self) -> None:
        if not self.limit:
            return
        self.active -= 1
        while self._waiters:
            p, _, fut = self._waiters[0]
            if fut.done():
                heapq.heappop(self._waiters)
            elif self._free(realtime=p == 0):
                heapq.heappop(self._waiters)
                self.active += 1
                fut.set_result(None)
            else:
                return


class Budget:
    """供应商的每分钟、每天次数限制。每次真正发出的请求都算，包括重试；记在数据库里，网关重启后仍然有效。"""

    ZONE = ZoneInfo("America/Los_Angeles")      # Gemini 按太平洋时间的零点重置

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self.recent: dict[str, deque[float]] = {}
        db.execute("CREATE TABLE IF NOT EXISTS attempts (ts REAL, model TEXT)")
        db.execute("CREATE INDEX IF NOT EXISTS attempts_model_ts ON attempts (model, ts)")
        db.execute("DELETE FROM attempts WHERE ts < ?", (time.time() - 3 * 86400,))
        db.commit()

    @staticmethod
    def key(m: Model) -> str:
        return f"{m.provider.name}/{m.model}"

    def used_today(self, m: Model) -> int:
        start = datetime.now(self.ZONE).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        return self.db.execute("SELECT COUNT(*) FROM attempts WHERE model = ? AND ts >= ?", (self.key(m), start)).fetchone()[0]

    async def take(self, m: Model) -> None:
        if not (m.rpm or m.rpd):
            return
        k = self.key(m)
        if k not in self.recent:
            self.recent[k] = deque(r[0] for r in self.db.execute(
                "SELECT ts FROM attempts WHERE model = ? AND ts > ? ORDER BY ts", (k, time.time() - 60)))
        q = self.recent[k]
        while True:
            if m.rpd and (used := self.used_today(m)) >= m.rpd:
                raise ApiError(429, f"{m.model} 今天的次数已用完（{used}/{m.rpd}），太平洋时间零点重置", "quota_exceeded")
            now = time.time()
            while q and q[0] <= now - 60:
                q.popleft()
            if not m.rpm or len(q) < m.rpm:
                break
            await asyncio.sleep(q[0] + 60.05 - now)
        q.append(now)
        self.db.execute("INSERT INTO attempts VALUES (?, ?)", (now, k))
        self.db.commit()


class Usage:
    def __init__(self, path: str | Path, keep_days: int = 90) -> None:
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS calls (
            ts REAL, client TEXT, endpoint TEXT, model TEXT, provider TEXT, paid INTEGER, status TEXT,
            input_tokens INTEGER, output_tokens INTEGER, first_ms INTEGER, total_ms INTEGER)""")
        self.db.execute("CREATE INDEX IF NOT EXISTS calls_client_ts ON calls (client, ts)")
        self.db.execute("DELETE FROM calls WHERE ts < ?", (time.time() - keep_days * 86400,))
        self.db.commit()

    def add(self, **row) -> None:
        self.db.execute(f"INSERT INTO calls ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
        self.db.commit()

    @staticmethod
    def _midnight() -> float:
        t = time.localtime()
        return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))

    def paid_today(self, client: str) -> int:
        return self.db.execute("SELECT COALESCE(SUM(input_tokens + output_tokens), 0) FROM calls "
                               "WHERE client = ? AND paid = 1 AND ts >= ?", (client, self._midnight())).fetchone()[0]

    def today(self, client: str) -> list[dict]:
        cur = self.db.execute(
            "SELECT model, COUNT(*) calls, SUM(status != 'ok') failed, SUM(input_tokens) input_tokens, "
            "SUM(output_tokens) output_tokens, CAST(AVG(first_ms) AS INTEGER) avg_first_ms "
            "FROM calls WHERE client = ? AND ts >= ? GROUP BY model", (client, self._midnight()))
        return [dict(zip([d[0] for d in cur.description], r)) for r in cur]
