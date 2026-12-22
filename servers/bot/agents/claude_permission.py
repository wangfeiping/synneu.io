"""claude 的确认工具（--permission-prompt-tool）：一个很小的 MCP 服务，把请求转给 bot，由 bot 在聊天里问用户。

由 claude 按 agents/runners.py 传入的配置启动，通过标准输入输出通信。任何出错都按“不批准”处理。
"""
import json
import os
import socket
import sys

TOOL = {"name": "approve", "description": "请用户确认一个操作", "inputSchema": {
    "type": "object", "properties": {"tool_name": {"type": "string"}, "input": {"type": "object"}, "tool_use_id": {"type": "string"}},
    "required": ["tool_name", "input"]}}


def ask(args: dict) -> dict:
    try:
        with socket.socket(socket.AF_UNIX) as c:
            c.settimeout(390)
            c.connect(os.environ["BOT_PERMISSION_SOCK"])
            c.sendall(json.dumps({"key": os.environ["BOT_PERMISSION_KEY"], "tool": args["tool_name"], "input": args["input"]}).encode() + b"\n")
            return json.loads(c.makefile().readline())
    except Exception as e:
        return {"behavior": "deny", "message": f"无法请求确认：{e}"}


def main() -> None:
    for line in sys.stdin:
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if "id" not in m:
            continue
        method, result = m.get("method"), None
        if method == "initialize":
            result = {"protocolVersion": m["params"].get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                      "serverInfo": {"name": "bot", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [TOOL]}
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": json.dumps(ask(m["params"].get("arguments") or {}), ensure_ascii=False)}]}
        elif method == "ping":
            result = {}
        out = {"jsonrpc": "2.0", "id": m["id"], **({"result": result} if result is not None else
                                                  {"error": {"code": -32601, "message": "not supported"}})}
        print(json.dumps(out, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
