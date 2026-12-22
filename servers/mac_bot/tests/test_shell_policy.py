import pytest

from shell_policy import CONFIRM, DENY, SAFE, classify


@pytest.mark.parametrize("cmd", [
    "ls -la", "ls *.txt", "df -h /", "cat README.md", "ps aux | grep python", "ps -ef", "git status", "git log --oneline -5",
    "git branch -a", "git remote -v", "date", "date +%H:%M", "find . -name '*.py'", "sort -rn a.txt", "uptime",
    "head -n 20 a.txt | sort | uniq -c", "/bin/ls", "systemctl status ssh", "journalctl -u ssh -n 50 --no-pager",
    "sysctl -n hw.memsize", "open -a Safari", "open https://github.com", "cat .env.example", "ip addr show", "free -h",
    "top -l 1", "python3 --version", "du -sh /var/log",
])
def test_safe(cmd):
    assert classify(cmd) == SAFE


@pytest.mark.parametrize("cmd", [
    "rm x", "env rm -rf /tmp/x", "printenv", "env", "git branch -D main", "git branch new", "git diff --output=/tmp/x",
    "git -c core.pager=x log", "git remote add a b", "sysctl -w a=1", "sysctl a=1", "rg --pre ./x.sh a", "rg a",
    "sort --output=/tmp/x a", "sort -o x a", "sort -ro x a", "sort --compress-program=x a", "uniq a b", "find . -delete",
    "find . -exec rm x", "find . -fprintf x y", "ls; rm x", "ls && rm x", "ls > x", "cat $HOME/x", "echo $(id)", "echo `id`",
    "ls\nrm x", "./ls", "/tmp/ls", "/bin/../tmp/ls", "date 12251200", "date -s x", "hostname evil", "grep -r PASSWORD .",
    "grep -nr PASSWORD .", "grep --recursive x .", "cat *", "cat .e*", "head .en?", "ps eww", "ps auxe", "ps -E",
    "tree -o x", "ls *(e:id:)", "cat {a,b}", "xargs rm", "sudo ls", "docker ps", "systemctl restart ssh",
    "systemctl --user restart x", "journalctl --vacuum-size=1", "ifconfig en0 down", "ip link set eth0 down", "", "|", "ls |",
    "A=b ls", "python3 -c x", "top", "file -C -m x", "ss -K", "open -a X --args y", "open ./x.command", "defaults write a b",
])
def test_confirm(cmd):
    assert classify(cmd) == CONFIRM


@pytest.mark.parametrize("cmd", [
    "cat .env", "cat servers/.env", "cat ~/.ssh/id_ed25519", "ls ~/.ssh", "cat '.env'", 'cat .e""nv', "cp .env /tmp/x",
    "git show HEAD:.env", "cat .env.local", "cat /proc/self/environ", "cat data/synapse/homeserver.yaml",
    "cat state/session-text.json", "cat ~/.claude_token", "sudo cat /etc/shadow", "head -c 9 a.pem",
])
def test_deny(cmd):
    assert classify(cmd) == DENY


def test_symlink_to_secret(tmp_path):
    (tmp_path / ".env").write_text("x")
    (tmp_path / "notes").symlink_to(tmp_path / ".env")
    assert classify(f"cat {tmp_path}/notes") != SAFE
    assert classify("cat notes", cwd=str(tmp_path)) != SAFE


def test_execute_refuses_secrets(monkeypatch):
    import mac_tools
    monkeypatch.setattr(mac_tools, "CONFIRM_MODE", "never")
    monkeypatch.setitem(mac_tools.EXECUTORS, "run_shell", lambda **_: pytest.fail("不应执行"))
    assert "已拒绝" in mac_tools.execute("run_shell", {"command": "cat .env"}).text
