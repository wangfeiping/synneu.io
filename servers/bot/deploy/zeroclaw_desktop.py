"""让 ZeroClaw 能用鼠标和截图工具（agents/desktop_mcp.py）：修改 ~/.zeroclaw/config.toml，由 install-macos.sh 调用。

  python deploy/zeroclaw_desktop.py <agent>      令牌从环境变量 DESKTOP_MCP_TOKEN 读取；有改动时输出 changed
只添加缺少的内容，不改动已有的设置；改之前把原文件备份为 config.toml.bak-desktop。
"""
import os
import re
import sys
import tomllib
from pathlib import Path

PATH = Path(os.environ.get("ZEROCLAW_CONFIG", "~/.zeroclaw/config.toml")).expanduser()
PORT = os.environ.get("DESKTOP_MCP_PORT", "42618")
# 不写 auto_approve 时 ZeroClaw 0.9.1 的默认值；写了就要带上它们
DEFAULT_AUTO = ["file_read", "memory_recall", "web_search_tool", "web_fetch", "calculator", "glob_search", "content_search", "image_info",
                "weather", "tool_search", "browser_open"]
AUTO = ["desktop__mouse_move", "desktop__mouse_scroll", "desktop__screenshot"]
ASK = ["desktop__mouse_click", "desktop__mouse_drag"]


def toml(v) -> str:
    return "true" if v is True else "[" + ", ".join(f'"{x}"' for x in v) + "]"


def update(text: str, agent: str, token: str) -> str:
    cfg = tomllib.loads(text)
    a = cfg["agents"][agent]
    risk = cfg.get("risk_profiles", {}).get(a.get("risk_profile"))
    if risk is None:
        raise SystemExit(f"✘ ZeroClaw 的 agents.{agent} 没有对应的 risk_profiles，不能保证点击前会确认")
    want = {f"agents.{agent}": {"acp_enable_mcp": True, "mcp_bundles": [*a.get("mcp_bundles", []), "desktop"]},
            f"risk_profiles.{a['risk_profile']}": {"auto_approve": [*risk.get("auto_approve", DEFAULT_AUTO), *AUTO],
                                                   "always_ask": [*risk.get("always_ask", []), *ASK]}}
    for section, keys in want.items():
        old = a if section.startswith("agents.") else risk
        for k, v in keys.items():
            v = v if v is True else list(dict.fromkeys(x for x in v if k != "auto_approve" or x not in ASK))
            if old.get(k) == v:
                continue
            head = re.search(rf"^\[{re.escape(section)}\][^\n]*\n", text, re.M)
            if not head:
                raise SystemExit(f"✘ 在 {PATH} 里找不到 [{section}]")
            end = re.search(r"^\[", text[head.end():], re.M)
            stop = head.end() + end.start() if end else len(text)
            body = text[head.end():stop]
            if k in old:
                body = re.sub(rf"^{k}\s*=\s*(\[.*?\]|\w+)[^\n]*\n", "", body, count=1, flags=re.M | re.S)
            text = text[:head.end()] + f"{k} = {toml(v)}\n" + body + text[stop:]
    if not any(s.get("name") == "desktop" for s in cfg.get("mcp", {}).get("servers", [])):
        text = text.rstrip("\n") + (f'\n\n# 鼠标和截图：由文字 bot 提供（synneu bot/agents/desktop_mcp.py）\n[[mcp.servers]]\nname = "desktop"\ntransport = "http"\n'
                                    f'url = "http://127.0.0.1:{PORT}/mcp"\nheaders = {{ Authorization = "Bearer {token}" }}\n'
                                    'enforce_path_policy = false\ntool_timeout_secs = 120\n')
    if "desktop" not in cfg.get("mcp_bundles", {}):
        text = text.rstrip("\n") + '\n\n[mcp_bundles.desktop]\nservers = ["desktop"]\n'
    # 改完再核对一遍：点击和拖动必须要确认
    new = tomllib.loads(text)
    r = new["risk_profiles"][a["risk_profile"]]
    assert set(ASK) <= set(r["always_ask"]) and not set(ASK) & set(r["auto_approve"]) and new["agents"][agent]["mcp_bundles"]
    return text


if __name__ == "__main__":
    old = PATH.read_text()
    new = update(old, sys.argv[1], os.environ["DESKTOP_MCP_TOKEN"])
    if new != old:
        for p, t in ((PATH.with_name("config.toml.bak-desktop"), old), (PATH, new)):
            tmp = p.with_name(p.name + ".tmp")
            tmp.touch(mode=0o600)
            tmp.write_text(t)
            tmp.replace(p)
        print("changed")
