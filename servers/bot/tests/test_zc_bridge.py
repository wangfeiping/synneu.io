from agents.zeroclaw_bridge import denied_keys, needs_nudge
from agents.zeroclaw import Permission


def test_needs_nudge():
    assert needs_nudge("好的，运行一下 df -h 来看看剩余空间", False)
    assert needs_nudge("用 df 命令就能看到各分区的使用情况", False)
    assert not needs_nudge("磁盘还剩 166G", True)
    assert not needs_nudge("一加一等于二", False)


def test_denied_keys():
    assert denied_keys(Permission("Approve file_write?", "", "file_write")) >= {"file_write"}
    assert "shell" not in denied_keys(Permission("Approve shell?", "approved: false, command: rm x", "shell"))
    assert "rm x" in denied_keys(Permission("Approve shell?", "approved: false, command: rm x", "shell"))
