"""在命令行里使用各主机上的 agent（经 model-gateway 的 /v1/agents）。

  python scripts/agent.py                              列出 agent
  python scripts/agent.py mac.zeroclaw "看看磁盘空间"     执行一轮
  python scripts/agent.py mac.claude                   多轮对话（空行或 Ctrl-D 结束，Ctrl-C 中断当前一轮）

令牌：环境变量 GATEWAY_TOKEN_PERSONAL，或 servers/.env 里的同名变量。地址：GATEWAY_URL，默认 http://127.0.0.1:50004/v1。
需要确认的操作会发到你和那台主机的 bot 的私聊里，回复「确认 编号」。只依赖 Python 标准库。
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

URL = os.environ.get("GATEWAY_URL", "http://127.0.0.1:50004/v1").rstrip("/")


def token() -> str:
    if t := os.environ.get("GATEWAY_TOKEN_PERSONAL"):
        return t
    for line in (Path(__file__).parent.parent / ".env").read_text().splitlines():
        if line.startswith("GATEWAY_TOKEN_PERSONAL="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("没有 GATEWAY_TOKEN_PERSONAL")


def call(method: str, path: str, body: dict | None = None):
    req = urllib.request.Request(URL + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    try:
        return urllib.request.urlopen(req, timeout=60)
    except urllib.error.HTTPError as e:
        raise SystemExit(f"✘ {json.load(e)['error']['message']}")


def show(type_: str, d: dict) -> None:
    if type_ == "text.delta":
        print(d["text"], end="", flush=True)
    elif type_ == "tool.started":
        print(f"\n🔧 {d['action']}", flush=True)
    elif type_ == "tool.finished":
        print("   " + d.get("output", "").strip().replace("\n", "\n   ")[:1500], flush=True)
    elif type_ == "permission.pending":
        print(f"\n⚠️ 等你在聊天里确认：{d['action']}", flush=True)
    elif type_ == "permission.resolved":
        print({"confirmed": "   已确认", "cancelled": "   已取消"}.get(d["decision"], "   没有得到确认"), flush=True)
    elif type_ == "error":
        print(f"\n✘ {d['message']}")
    elif d.get("stop_reason") == "cancelled":
        print("\n⏹ 已中断")


def read(resp) -> tuple[int, bool]:
    """显示事件，返回（最后的序号，是否结束）。"""
    last, type_ = 0, ""
    for raw in resp:
        line = raw.decode().rstrip("\n")
        if line.startswith("id: "):
            last = int(line[4:])
        elif line.startswith("event: "):
            type_ = line[7:]
        elif line.startswith("data: "):
            show(type_, json.loads(line[6:]))
            if type_ in ("done", "error"):
                return last, True
    return last, False


def turn(sid: str, text: str) -> None:
    after = 0
    try:
        resp = call("POST", f"/sessions/{sid}/turns", {"input": text})
        tid = resp.headers["X-Turn-Id"]
        while True:
            try:
                n, done = read(resp)
                after = max(after, n)
            except OSError:
                done = False
            if done:
                break
            time.sleep(2)                      # 和网关断线：从断开的地方接着读
            try:
                resp = call("GET", f"/sessions/{sid}/turns/{tid}?after={after}")
            except urllib.error.URLError:
                continue
    except KeyboardInterrupt:
        call("POST", f"/sessions/{sid}/cancel")
        print("\n⏹ 已中断")
    print()


TOKEN = token()
if len(sys.argv) < 2:
    for a in json.load(call("GET", "/agents"))["data"]:
        print(f"{'●' if a['online'] else '○'} {a['id']:<16} {a['description'] or '（没有登记过）'}")
    sys.exit()
sid = json.load(call("POST", f"/agents/{sys.argv[1]}/sessions", {}))["id"]
try:
    if len(sys.argv) > 2:
        turn(sid, " ".join(sys.argv[2:]))
    else:
        while text := input("› ").strip():
            turn(sid, text)
except (EOFError, KeyboardInterrupt):
    pass
finally:
    call("DELETE", f"/sessions/{sid}")
