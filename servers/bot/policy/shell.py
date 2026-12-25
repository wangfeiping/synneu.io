"""终端命令的风险判断：safe（直接执行）/ confirm（需要用户确认）/ deny（拒绝）。

原则：
  - 白名单：只有明确认识、并且参数也在允许范围内的只读命令才算 safe，其余一律 confirm；
  - 会启动其他程序（env、xargs、rg --pre …）、能写文件（sort -o、uniq 输出文件 …）或批量读内容（grep -r、通配符）的
    用法都不算只读；
  - 明显指向密钥、密码文件的命令直接 deny。这只是防误操作的一层：真正的边界是运行 bot 的系统用户读不读得到这些文件。
"""

from __future__ import annotations

import os
import re
import shlex
from typing import Callable

SAFE, CONFIRM, DENY = "safe", "confirm", "deny"

# 重定向、命令串联、变量 / 命令替换、子 shell、花括号展开（含 zsh 通配符里的 (e:…:)）
UNSAFE_SYNTAX = re.compile(r"[;&<>`$(){}\\\n\r]")
GLOB = re.compile(r"[*?\[]")
SYSTEM_BIN = ("/bin/", "/usr/bin/", "/sbin/", "/usr/sbin/", "/usr/local/bin/", "/opt/homebrew/bin/")

SENSITIVE = re.compile(
    r"(^|[/\s:='\"@])("
    r"\.env(\.(?!example\b)[\w.-]+)?|\.ssh|\.gnupg|\.aws|\.kube|\.netrc|\.pgpass|\.git-credentials|\.claude_token"
    r"|\.credentials\.json|\.docker/config\.json|\.zeroclaw|\.config/gh|id_(rsa|ed25519|ecdsa|dsa)[\w.-]*"
    r"|homeserver\.yaml|livekit\.yaml|[\w.-]+\.signing\.key|[\w.-]+\.(pem|p12|pfx|keystore|jks)|key\.properties"
    r"|session(-[\w]+)?\.json|matrix_token|Keychains|(master\.)?shadow|sudoers(\.d)?|environ"
    r")(?=$|[/\s:'\"*?])",
    re.I,
)


def is_sensitive(text: str) -> bool:
    return bool(SENSITIVE.search(text))


# ── 参数检查：参数（不含命令名）→ 是否只读 ──────────────────────────────

Check = Callable[[list[str]], bool]


def anything(_a: list[str]) -> bool:
    return True


def no_args(a: list[str]) -> bool:
    return not a


def only(*allowed: str) -> Check:
    return lambda a: all(x in allowed for x in a)


def without(*prefixes: str) -> Check:
    return lambda a: not any(x.startswith(p) for x in a for p in prefixes)


def positional(a: list[str]) -> list[str]:
    return [x for x in a if not x.startswith("-")]


_cwd = os.getcwd()  # classify() 期间的工作目录，用来解析相对路径


def reads(check: Check = anything) -> Check:
    """读取文件内容的命令：不接受通配符（可能展开成密钥文件），软链接按实际指向判断。"""
    def f(a: list[str]) -> bool:
        if not check(a) or any(GLOB.search(x) for x in a):
            return False
        return not any(is_sensitive(os.path.realpath(os.path.join(_cwd, os.path.expanduser(x)))) for x in positional(a))
    return f


def sub(**table: Check) -> Check:
    """带子命令的程序；子命令必须是第一个参数（这样 git -c …、brew --x 之类不会通过）。键里的 _ 代表 -。"""
    t = {k.replace("_", "-"): v for k, v in table.items()}
    return lambda a: bool(a) and a[0] in t and t[a[0]](a[1:])


def _grep(a: list[str]) -> bool:
    # 模式里的 * ? [ 是正则，不是文件通配符：只有不带引号才会展开，这里无法区分，所以交给 reads 统一拒绝
    recursive = any(re.match(r"^-[A-Za-z]*[rRd]", x) or x.startswith(("--recursive", "--dereference", "--dir")) for x in a)
    return not recursive


def _sort(a: list[str]) -> bool:
    return all(re.match(r"^-([bdfghiMnRrVuz]+|k[\d.,bdfghinrMV]+|t.)$", x) for x in a if x.startswith("-"))


def _date(a: list[str]) -> bool:
    return all(x.startswith("+") or x in ("-u", "-R", "-I") for x in a)


def _ps(a: list[str]) -> bool:
    # BSD 风格的 e / mac 的 -E 会显示进程的环境变量（可能含密钥）
    return all(x.startswith("-") and "E" not in x and "-e" not in x[1:] or
               not x.startswith("-") and not re.search(r"^[a-zA-Z]*e[a-zA-Z]*$", x) for x in a)


def _sysctl(a: list[str]) -> bool:
    return all(x in ("-n", "-a") or re.match(r"^[\w.]+$", x) for x in a)


def _ip(a: list[str]) -> bool:
    a = [x for x in a if x not in ("-4", "-6", "-br", "-brief", "-s", "-c")]
    return bool(a) and a[0] in ("a", "addr", "address", "r", "route", "l", "link", "n", "neigh") and \
        (len(a) == 1 or a[1] in ("show", "list", "ls"))


def _journalctl(a: list[str]) -> bool:
    ok = re.compile(r"^(-[uneprkbo]|-n\d+|--(no-pager|user|since|until|unit|lines|priority|output|reverse|boot)(=.*)?)$")
    return all(ok.match(x) for x in a if x.startswith("-"))


_git_read = without("--output", "--ext-diff", "--textconv", "--no-index", "--contents", "-O")

COMMANDS: dict[str, Check] = {
    **{c: anything for c in (
        "ls pwd whoami id cal uptime df du which whereis type echo uname sw_vers system_profiler vm_stat stat "
        "mdfind mdls free lscpu nproc lsusb lspci tr").split()},
    **{c: reads() for c in "cat head tail wc cut".split()},
    "grep": reads(_grep), "egrep": reads(_grep),
    "sort": reads(_sort),
    "uniq": reads(lambda a: len(positional(a)) <= 1),
    "file": reads(without("-C", "--compile", "-f", "--files-from")),
    "tree": without("-o", "--output", "-R"),
    "find": without("-delete", "-exec", "-ok", "-fprint", "-fls", "-files0-from"),
    "date": _date,
    "ps": _ps,
    "hostname": only("-I", "-f", "-s", "-i"),
    "sysctl": _sysctl,
    "ifconfig": lambda a: len(a) <= 1,
    "ipconfig": sub(getifaddr=anything, getpacket=anything, ifcount=no_args),
    "ip": _ip,
    "ss": without("-K", "--kill", "-D", "--diag", "-F", "--filter"),
    "netstat": anything,
    "lsof": without("-D"),
    "lsblk": anything,
    "top": lambda a: a[:1] in (["-l"], ["-bn1"]) or a[:3] == ["-b", "-n", "1"],
    "scutil": sub(**{"--get": anything, "--dns": no_args, "--proxy": no_args, "--nwi": no_args}),
    "pmset": sub(**{"-g": anything}),
    "networksetup": sub(**{x: anything for x in (
        "-listallhardwareports", "-listallnetworkservices", "-getinfo", "-getairportnetwork", "-getcurrentlocation")}),
    "diskutil": sub(list=anything, info=anything, apfs=lambda a: a == ["list"]),
    "defaults": sub(read=anything, domains=no_args, read_type=anything),
    "git": sub(status=anything, log=_git_read, diff=_git_read, show=_git_read, rev_parse=anything, describe=anything,
               blame=_git_read, ls_files=anything,
               branch=only("-a", "-r", "-v", "-vv", "--list", "--show-current"),
               remote=lambda a: a in ([], ["-v"]) or a[:1] == ["get-url"]),
    "brew": sub(list=anything, info=anything, search=anything, outdated=anything, config=no_args, doctor=no_args,
                deps=anything, **{"--version": no_args}),
    "npm": sub(list=anything, ls=anything, outdated=anything, view=anything, **{"--version": no_args, "-v": no_args}),
    "pip3": sub(list=anything, show=anything, freeze=no_args, **{"--version": no_args}),
    "python3": lambda a: a in (["--version"], ["-V"]),
    "node": lambda a: a in (["--version"], ["-v"]),
    "ollama": sub(list=no_args, ps=no_args, show=anything, **{"--version": no_args}),
    "systemctl": sub(status=anything, is_active=anything, is_enabled=anything, is_failed=anything, list_units=anything,
                     list_timers=anything, **{"--user": sub(status=anything, is_active=anything, list_units=anything),
                                              "--failed": no_args}),
    "journalctl": _journalctl,
}

_OPEN_RE = re.compile(r"^\s*open\s+(-a\s+(\"[^\"]+\"|'[^']+'|[\w.-]+)|(https?://|mailto:)\S+)\s*$")


def is_simple_open(command: str) -> bool:
    """macOS 的 open -a 应用 / open 网址：和 open_app / open_url 工具等价（打开文件、-e 等其他用法不算）。"""
    return bool(_OPEN_RE.match(command)) and not UNSAFE_SYNTAX.search(command)


def classify(command: str, cwd: str | None = None) -> str:
    global _cwd
    _cwd = cwd or os.getcwd()
    if is_sensitive(command):
        return DENY
    if is_simple_open(command):
        return SAFE
    if UNSAFE_SYNTAX.search(command):
        return CONFIRM
    for segment in command.split("|"):
        try:
            words = shlex.split(segment)
        except ValueError:
            return CONFIRM
        if not words:
            return CONFIRM
        if any(is_sensitive(w) for w in words):  # 引号拆开写的路径（.e""nv）还原后再查一次
            return DENY
        cmd = words[0]
        if "/" in cmd:
            if not cmd.startswith(SYSTEM_BIN) or ".." in cmd:
                return CONFIRM  # ./ls 可能是任意程序
            cmd = os.path.basename(cmd)
        check = COMMANDS.get(cmd)
        if check is None or not check(words[1:]):
            return CONFIRM
    return SAFE


_SCREEN = re.compile(r"(^|[;&|(\s/])(osascript|open|killall|pkill|kill|xdotool|xdg-open)\s|^browser_open\b")


def touches_screen(command: str) -> bool:
    """命令会不会改变屏幕上的窗口（打开、退出应用，控制界面）：这些做完要看画面确认。"""
    return bool(_SCREEN.search(command))
