"""显示器分类：物理 / 虚拟（用假的 Quartz，不需要 Mac）。"""
from types import SimpleNamespace

import pytest

from tools import display

DELL = (0x10AC, 0xA0C4, 597, 336)
SYSTEM = (0x756E6B6E, 0x76697274, 677.3, 381.0)  # 没接显示器时 macOS 自己生成的
OURS = (display.VD_VENDOR, display.VD_PRODUCT, 527, 296)
SHARING = (0, 0, 0, 0)


def fake_quartz(*screens):
    at = lambda d: screens[d - 1]
    rect = SimpleNamespace(origin=SimpleNamespace(x=0, y=0), size=SimpleNamespace(width=1920, height=1080))
    return SimpleNamespace(
        CGGetOnlineDisplayList=lambda *_: (0, list(range(1, len(screens) + 1)), len(screens)),
        CGDisplayMirrorsDisplay=lambda d: 0,
        CGDisplayBounds=lambda d: rect,
        CGDisplayVendorNumber=lambda d: at(d)[0],
        CGDisplayModelNumber=lambda d: at(d)[1],
        CGDisplayScreenSize=lambda d: at(d)[2:],
        CGDisplayIsBuiltin=lambda d: 0,
        CGDisplayIsMain=lambda d: d == 1,
        CGDisplayIsAsleep=lambda d: 0,
    )


@pytest.mark.parametrize("screen,kind", [(DELL, "physical"), (SYSTEM, "virtual"), (OURS, "virtual"), (SHARING, "virtual")])
def test_kind(monkeypatch, screen, kind):
    monkeypatch.setattr(display, "Quartz", fake_quartz(screen))
    assert display.list_displays()[0]["kind"] == kind


@pytest.mark.parametrize("other", [OURS, DELL])
def test_target_is_not_system_virtual(monkeypatch, other):
    monkeypatch.setattr(display, "Quartz", fake_quartz(SYSTEM, other))
    assert display.target_display()["id"] == 2
