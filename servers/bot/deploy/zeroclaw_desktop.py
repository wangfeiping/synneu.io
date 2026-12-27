"""让 ZeroClaw 能用鼠标和截图工具（agents/desktop_mcp.py）：修改 ~/.zeroclaw/config.toml，由 install-macos.sh 调用。

  python deploy/zeroclaw_desktop.py <agent>      令牌从环境变量 DESKTOP_MCP_TOKEN 读取；有改动时输出 changed
同时安装 zeroclaw_skills/ 里的 skill（各个应用的操作步骤），并把操作界面的规则（core/rules.py）写进它的 AGENTS.md，只改标记之间的部分。
只添加缺少的内容，不改动已有的设置；改之前把原文件备份为 config.toml.bak-desktop。
"""
import os
import re
import shutil
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core.rules import MOUSE_FIRST  # noqa: E402

PATH = Path(os.environ.get("ZEROCLAW_CONFIG", "~/.zeroclaw/config.toml")).expanduser()
PORT = os.environ.get("DESKTOP_MCP_PORT", "42618")
# 不写 auto_approve 时 ZeroClaw 0.9.1 的默认值；写了就要带上它们
DEFAULT_AUTO = ["file_read", "memory_recall", "web_search_tool", "web_fetch", "calculator", "glob_search", "content_search", "image_info",
                "weather", "tool_search", "browser_open"]
AUTO = ["desktop__mouse_move", "desktop__mouse_scroll", "desktop__screenshot", "desktop__open_app", "desktop__open_url", "desktop__scroll_table",
        "desktop__read_table", "desktop__list_media", "desktop__open_apps",
        "desktop__find_news", "desktop__capture_news"]
ASK = ["desktop__mouse_click", "desktop__mouse_drag", "desktop__type_text", "desktop__menu_click", "desktop__resize_cells", "desktop__make_video"]
# 默认只保留最近 2 轮的工具记录，更早的换成 “[Tool exchange: … collapsed]”；小模型会照着输出这句话而不调用工具，
# 所以保留全部（和 max_history_messages 的默认值 50 轮一样；总长度仍受 max_context_tokens 限制）
KEEP_TURNS = 50
# 默认一轮只能用 10 次工具，用满就停下来写总结，稍长的任务会做到一半；连续点不中时由 tools/pointer.py 提醒它停下
MAX_STEPS = 30
SKILLS = Path(__file__).resolve().parent / "zeroclaw_skills"
BEGIN, END = "<!-- synneu:begin 由 deploy/zeroclaw_desktop.py 写入 -->", "<!-- synneu:end -->"


def toml(v) -> str:
    return "true" if v is True else "[" + ", ".join(f'"{x}"' for x in v) + "]"


def update(text: str, agent: str, token: str) -> str:
    cfg = tomllib.loads(text)
    a = cfg["agents"][agent]
    risk = cfg.get("risk_profiles", {}).get(a.get("risk_profile"))
    if risk is None:
        raise SystemExit(f"✘ ZeroClaw 的 agents.{agent} 没有对应的 risk_profiles，不能保证点击前会确认")
    want = {f"agents.{agent}": {"acp_enable_mcp": True, "mcp_bundles": [*a.get("mcp_bundles", []), "desktop"],
                                  "skill_bundles": [*a.get("skill_bundles", []), "synneu"]},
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
    profile = a.get("runtime_profile")
    if not profile:
        profile = "synneu"
        text = re.sub(rf"^(\[agents\.{re.escape(agent)}\][^\n]*\n)", rf'\1runtime_profile = "{profile}"\n', text, count=1, flags=re.M)
    if profile not in cfg.get("runtime_profiles", {}):
        text = text.rstrip("\n") + f"\n\n[runtime_profiles.{profile}]\nkeep_tool_context_turns = {KEEP_TURNS}\nmax_tool_iterations = {MAX_STEPS}\n"
    else:
        for k, v in (("max_tool_iterations", MAX_STEPS), ("keep_tool_context_turns", KEEP_TURNS)):
            if k not in cfg["runtime_profiles"][profile]:
                text = re.sub(rf"^(\[runtime_profiles\.{re.escape(profile)}\][^\n]*\n)", rf"\g<1>{k} = {v}\n", text, count=1, flags=re.M)
    if not any(s.get("name") == "desktop" for s in cfg.get("mcp", {}).get("servers", [])):
        text = text.rstrip("\n") + (f'\n\n# 鼠标和截图：由文字 bot 提供（synneu bot/agents/desktop_mcp.py）\n[[mcp.servers]]\nname = "desktop"\ntransport = "http"\n'
                                    f'url = "http://127.0.0.1:{PORT}/mcp"\nheaders = {{ Authorization = "Bearer {token}" }}\n'
                                    'enforce_path_policy = false\ntool_timeout_secs = 120\n')
    if "desktop" not in cfg.get("mcp_bundles", {}):
        text = text.rstrip("\n") + '\n\n[mcp_bundles.desktop]\nservers = ["desktop"]\n'
    if "synneu" not in cfg.get("skill_bundles", {}):
        text = text.rstrip("\n") + '\n\n[skill_bundles.synneu]\ndirectory = "shared/skills/synneu"\n'
    # 改完再核对一遍：点击和拖动必须要确认
    new = tomllib.loads(text)
    r = new["risk_profiles"][a["risk_profile"]]
    assert set(ASK) <= set(r["always_ask"]) and not set(ASK) & set(r["auto_approve"]) and new["agents"][agent]["mcp_bundles"]
    return text


def rules(text: str) -> str:
    """把规则放在 AGENTS.md 末尾；已经有的就更新。"""
    block = f"{BEGIN}\n## 操作电脑\n\n{MOUSE_FIRST}\n{END}"
    if BEGIN in text:
        head, rest = text.split(BEGIN, 1)
        return head + block + rest.split(END, 1)[1]
    return text.rstrip("\n") + f"\n\n{block}\n"


if __name__ == "__main__":
    md = PATH.parent / "agents" / sys.argv[1] / "workspace" / "AGENTS.md"
    if md.exists() and (t := rules(md.read_text())) != md.read_text():   # 每个新会话都会重新读，不用重启
        md.write_text(t)
    for d in SKILLS.iterdir():                       # 只覆盖同名的，用户自己加的 skill 不动
        shutil.copytree(d, PATH.parent / "shared" / "skills" / "synneu" / d.name, dirs_exist_ok=True)
    old = PATH.read_text()
    new = update(old, sys.argv[1], os.environ["DESKTOP_MCP_TOKEN"])
    if new != old:
        for p, t in ((PATH.with_name("config.toml.bak-desktop"), old), (PATH, new)):
            tmp = p.with_name(p.name + ".tmp")
            tmp.touch(mode=0o600)
            tmp.write_text(t)
            tmp.replace(p)
        print("changed")
