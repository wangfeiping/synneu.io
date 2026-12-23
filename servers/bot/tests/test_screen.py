"""看屏幕：语音口令的判断、画面尺寸、像素整理。"""
import platform

import pytest

pytest.importorskip("livekit.rtc")
from tools import screen_capture as sc  # noqa: E402
from voice.screen_share import voice_command  # noqa: E402


@pytest.mark.parametrize("text", ["给我看屏幕", "给我看一下屏幕。", "让我看看你的屏幕", "好的，给我看看电脑屏幕吧", "我想看实时画面",
                                  "共享屏幕", "打开屏幕共享。", "开始共享屏幕"])
def test_on(text):
    assert voice_command(text) is True


@pytest.mark.parametrize("text", ["关掉屏幕", "关闭屏幕共享。", "停止共享屏幕", "不要看屏幕了", "把画面关掉", "别共享屏幕了", "关闭画面吧"])
def test_off(text):
    assert voice_command(text) is False


@pytest.mark.parametrize("text", ["打开屏幕使用时间设置", "屏幕亮度调低一点", "看看磁盘还剩多少空间", "把屏幕上的文件删掉", "关掉浏览器",
                                  "给我看屏幕上那个文件里写了什么", "确认", "桌面上有哪些文件", "关闭屏幕保护程序"])
def test_other(text):
    assert voice_command(text) is None


def test_fit():
    assert sc.fit(1920, 1080) == (1920, 1080)
    assert sc.fit(3840, 2160) == (1920, 1080)
    w, h = sc.fit(3440, 1441)
    assert w <= 1920 and w % 2 == 0 and h % 2 == 0 and abs(w / h - 3440 / 1441) < 0.01


def test_test_capture():
    c = sc.TestCapture()
    c.start()
    f = c.latest()
    assert len(f.data) == f.width * f.height * 3 // 2


@pytest.mark.skipif(platform.system() != "Darwin", reason="仅 macOS")
def test_nv12_removes_row_padding():
    import Quartz as Q
    err, pb = Q.CVPixelBufferCreate(None, 1910, 1080, int.from_bytes(b"420v", "big"), None, None)
    assert err == 0
    Q.CVPixelBufferLockBaseAddress(pb, 0)
    for plane, rows, base in ((0, 1080, 1), (1, 540, 101)):
        stride = Q.CVPixelBufferGetBytesPerRowOfPlane(pb, plane)
        assert plane or stride > 1910   # 确实有填充，测试才有意义
        buf = Q.CVPixelBufferGetBaseAddressOfPlane(pb, plane).as_buffer(stride * rows)
        for r in range(rows):
            buf[r * stride:r * stride + 1910] = bytes([base + r % 100]) * 1910
            buf[r * stride + 1910:(r + 1) * stride] = b"\xff" * (stride - 1910)
    Q.CVPixelBufferUnlockBaseAddress(pb, 0)
    w, h, data = sc.nv12_bytes(pb)
    assert (w, h, len(data)) == (1910, 1080, 1910 * 1080 * 3 // 2)
    assert b"\xff" not in data
    assert data[1910 * 7] == 8 and data[1910 * 1080 + 1910 * 3] == 104


def test_only_caller_switches_and_only_allowed_see():
    import asyncio
    from types import SimpleNamespace as NS

    from livekit import rtc
    from voice.screen_share import ScreenShare

    class Local:
        track_publications = {"a": NS(kind=rtc.TrackKind.KIND_AUDIO, sid="TR_a"), "v": NS(kind=rtc.TrackKind.KIND_VIDEO, sid="TR_v")}

        def set_track_subscription_permissions(self, **kw):
            self.kw = kw
    room = NS(local_participant=Local(), remote_participants={"@me:x": None, "@other:x": None})
    share = ScreenShare(room, "@me:x")
    share._apply_permissions()
    kw = room.local_participant.kw
    perms = {p.participant_identity: p for p in kw["participant_permissions"]}
    assert kw["allow_all_participants"] is False
    assert perms["@me:x"].allow_all and not perms["@other:x"].allow_all
    assert list(perms["@other:x"].allowed_track_sids) == ["TR_a"]
    with pytest.raises(rtc.RpcError):
        asyncio.run(share._rpc(NS(caller_identity="@other:x", payload='{"on": true}')))
    with pytest.raises(rtc.RpcError):
        asyncio.run(share._rpc(NS(caller_identity="@me:x", payload="on")))
    assert asyncio.run(ScreenShare(room, "@other:x").set(True))   # 不在允许名单：返回原因，不打开


def test_stalled_capture_is_an_error(monkeypatch):
    c = sc.MacCapture()
    assert c.error() is None          # 还没开始
    now = 100.0
    monkeypatch.setattr(sc.time, "monotonic", lambda: now)
    c._beat = now
    assert c.error() is None
    now += sc.STALL_SECONDS + 0.1     # 系统不再回调，也没有出错通知
    assert c.error()
