"""做视频项目：FCPXML 的时间、转场余量、字幕位置。读素材用假的代替。"""
import struct
import xml.etree.ElementTree as ET
from fractions import Fraction as F
from pathlib import Path

import pytest

from tools import finalcut as fc


@pytest.fixture
def media(monkeypatch, tmp_path):
    monkeypatch.setattr(fc, "MOVIES", tmp_path)
    all_ = {"a.mp4": fc.Media(tmp_path / "a.mp4", "video", F(6), 1280, 720, F(25), True),
            "b.mov": fc.Media(tmp_path / "b.mov", "video", F(5), 1920, 1080, F(30000, 1001), True, F(108000 * 1001, 30000)),
            "c.jpg": fc.Media(tmp_path / "c.jpg", "image", width=1080, height=1440),
            "m.mp3": fc.Media(tmp_path / "m.mp3", "audio", F(30), audio=True)}
    for n in all_:
        (tmp_path / n).touch()
    monkeypatch.setattr(fc, "probe", lambda p: all_[p.name])
    return tmp_path


def sec(v):
    return F(v.rstrip("s"))


def spine(xml):
    return ET.fromstring(xml.split("<!DOCTYPE fcpxml>")[1]).find(".//spine")


def test_plain(media):
    xml, what = fc.build("测试 & 1", "a | 1 | 3\nb.mov", titles="1.5 | 2 | 你好<b>")
    a, b = spine(xml)
    assert [sec(a.get(k)) for k in ("offset", "start", "duration")] == [0, 1, 2]
    assert sec(b.get("offset")) == 2 and sec(b.get("start")) == F(108000 * 1001, 30000)      # 从素材自己的时间码算起
    t = a.find("title")
    assert sec(t.get("offset")) == 1 + F(int(1.5 * 25), 25) and "你好<b>" in "".join(t.itertext())
    assert "1280×720，共 7.0 秒" in what


def test_transition_leaves_handles(media):
    s = spine(fc.build("x", "a\nc.jpg | 3\nb", transition=True)[0])
    clips, fades = [e for e in s if e.tag != "transition"], [e for e in s if e.tag == "transition"]
    half = sec(fades[0].get("duration")) / 2
    assert len(fades) == 2 and [sec(f.get("offset")) + half for f in fades] == [sec(c.get("offset")) for c in clips[1:]]
    assert sec(clips[0].get("start")) + sec(clips[0].get("duration")) + half <= 6          # 后面留够
    assert sec(clips[1].get("start")) == 3600 and clips[1].tag == "video"                  # 照片前面也留够
    assert sec(clips[2].get("start")) - F(108000 * 1001, 30000) >= half
    for e in s:
        assert (sec(e.get("offset")) * 25).denominator == 1 and (sec(e.get("duration")) * 25).denominator == 1


def test_music_and_low_title(media):
    xml, what = fc.build("x", "a", "0 | 2 | 上\n0:03 | 9 | 下 | 下方", music="m")
    a = spine(xml)[0]
    assert sec(a.find("asset-clip").get("duration")) == 6 and a.find("asset-clip/adjust-volume") is not None
    up, low = a.findall("title")
    assert up.find("param") is None and low.find("param").get("value").startswith("0 -") and sec(low.get("duration")) == 3
    top = spine(fc.build("x", "a", "0 | 2 | 上 | 上方")[0])[0].find("title/param").get("value")
    assert top.startswith("0 ") and int(top.split()[1]) > 0
    assert up.get("lane") != low.get("lane") and "（下方）" in what


@pytest.mark.parametrize("args,msg", [
    (("x", "没有.mp4"), "没有这个文件"), (("x", "a | 7 | 9"), "只有 6.0 秒"), (("x", "a | abc"), "时间写得不对"), (("x", "m.mp3"), "请写在 music"),
    (("x", "a", "9 | 2 | 晚了"), "视频只有 6 秒"), (("x", "a", "你好"), "每行写"), (("x", " "), "没有片段")])
def test_errors(media, args, msg):
    with pytest.raises(fc.Bad, match=msg):
        fc.build(*args)


def test_folder_and_listing(media):
    (media / "旅行").mkdir()
    for n in ("a.mp4", "c.jpg", "m.mp3"):
        (media / "旅行" / n).touch()
    assert [e.tag for e in spine(fc.build("x", "旅行")[0])] == ["asset-clip", "video"]
    (media / "TV").mkdir()
    (media / "TV" / "e.mp4").touch()
    with pytest.raises(fc.Bad, match="没有这个文件"):
        fc.find("e.mp4")
    assert "TV" not in fc.listing() and "a.mp4\t视频 6.0 秒" in fc.listing() and "子文件夹：旅行" in fc.listing()
    assert [f.name for f in fc.files(media)] == ["a.mp4", "b.mov", "c.jpg", "m.mp3"]


def test_names(media):
    (media / "旅行").mkdir()
    (media / "旅行" / "d.mp4").touch()
    assert fc.find("d.mp4") == fc.find("d") == media / "旅行" / "d.mp4"
    (media / "旅行" / "a.mp4").touch()
    assert fc.find("a.mp4") == media / "a.mp4"                      # “影片”里直接有的优先
    lib = media / "x.fcpbundle"
    assert fc.unused("甲/乙", lib) == "甲-乙"
    (lib / "甲").mkdir(parents=True)
    assert fc.unused("甲", lib) == "甲 2" and 'event name="甲 2"' in fc.build("甲 2", "a")[0]


def test_timecode(tmp_path):
    def box(kind, *body):
        d = b"".join(body)
        return struct.pack(">I4s", len(d) + 8, kind) + d
    stbl = lambda at: box(b"stbl", box(b"stsd", bytes(4), struct.pack(">I", 1), struct.pack(">I", 34), b"tmcd", bytes(26)), box(b"stco", bytes(4), struct.pack(">II", 1, at)))
    make = lambda at: box(b"moov", box(b"trak", box(b"mdia", box(b"minf", stbl(at))))) + box(b"mdat", struct.pack(">I", 108000))
    p = tmp_path / "t.mov"
    p.write_bytes(make(len(make(0)) - 4))
    assert fc.timecode(p) == 108000
    p.write_bytes(b"xx")
    assert fc.timecode(p) == 0


def test_open_project_reads_title(monkeypatch):
    from PIL import Image

    from tools import macos, pointer, verify
    clicks, titles, sizes = [], [], []
    img = Image.new("RGB", (1600, 900))
    monkeypatch.setattr(pointer, "backend", pointer.Backend(None, None, lambda *a: clicks.append(a), None, None))
    monkeypatch.setattr(pointer, "locate", lambda i, t: (.5, .74) if "以后" in t else (.13, .12))
    monkeypatch.setattr(pointer, "shot", lambda: img)
    monkeypatch.setattr(pointer, "_png", lambda i: sizes.append(i.size))
    monkeypatch.setattr(macos.time, "sleep", lambda _: None)
    monkeypatch.setattr(macos.gateway, "ask_image_sync", lambda *a, **k: titles.pop(0))
    monkeypatch.setattr(verify, "line", lambda *a: "继续")
    titles[:] = ["综合测试", "旅行 2 13:13", "无"]                          # “旅行 2”是另一个项目
    assert not macos._open_project("旅行", img)[0] and len(clicks) == 3      # 读到“继续”就不点
    assert all(h < 100 for _, h in sizes)                                   # 只看时间线上面那一条，不看预览窗口的名称
    clicks.clear()
    titles[:] = ["无", "旅行 13:13"]                                        # 被通知窗口挡住：点“以后”，再打开一次
    monkeypatch.setattr(verify, "line", lambda i, x, y, left=0: "以后" if y > .75 else "")
    assert macos._open_project("旅行", img)[0]
    assert [c[2:] for c in clicks] == [("left", 2), ("left", 1), ("left", 2)]


def test_png_becomes_jpeg(tmp_path, monkeypatch):
    from PIL import Image
    monkeypatch.setattr(fc, "IMAGES", tmp_path / "copies")
    src = tmp_path / "截屏 1.png"
    Image.new("RGBA", (40, 20), (255, 0, 0, 255)).save(src)
    before = src.read_bytes()
    monkeypatch.setattr(fc, "probe", lambda p: fc.Media(p, "image", width=40, height=20))
    xml, _ = fc.build("x", str(src))
    out = fc.jpeg(src)
    assert fc._url(out) in xml and fc._url(src) not in xml and src.read_bytes() == before
    with Image.open(out) as i:
        assert i.format == "JPEG" and i.mode == "RGB" and i.size == (40, 20) and i.getpixel((5, 5))[0] > 240


def test_long_title_wraps():
    assert fc.fit("明天见", 26) == ("明天见", 1)
    text, small = fc.fit("12月21日 美国众议院通过芯片出口管制法案 来源：BBC中文网", 26)
    assert text.count("\n") == 1 and text.startswith("12月21日 ")
    assert small == 1 and all(fc._wide(l) <= 26 for l in text.split("\n"))
    text, small = fc.fit("很" * 80, 26)
    assert text.count("\n") == 1 and small == 26 / 40


def test_desktop_by_name(tmp_path, monkeypatch):
    monkeypatch.setattr(fc, "MOVIES", tmp_path)
    assert fc._path("桌面") == fc.Path.home() / "Desktop" and fc._path("桌面/a.png") == fc.Path.home() / "Desktop/a.png"
    assert fc._path("a.mp4") == tmp_path / "a.mp4" and fc._path("") == tmp_path


def test_screen_recording_uses_a_standard_size(monkeypatch, tmp_path):
    (tmp_path / "r.mov").touch()
    monkeypatch.setattr(fc, "MOVIES", tmp_path)
    monkeypatch.setattr(fc, "probe", lambda p: fc.Media(p, "video", F(8), 988, 556, F(5751, 100), True))
    xml, what = fc.build("x", "r")
    assert "1920×1080" in what and 'frameDuration="1/30s"' in xml


def test_waits_until_final_cut_is_open(monkeypatch):
    from tools import macos
    app = ({"final cut pro"}, "/Applications/Final Cut Pro Creator Studio.app", (0, 30, 1920, 963))
    small, slept = (app[0], app[1], (0, 0, 251, 101)), []
    seen = iter([[], [small], [small, app], [small, app]])
    monkeypatch.setattr(macos, "_windows", lambda: next(seen))
    monkeypatch.setattr(macos.time, "sleep", slept.append)
    assert macos._finalcut_ready() and slept == [1, 1, 6]
    monkeypatch.setattr(macos, "_windows", lambda: [])
    clock = iter(range(1000))
    monkeypatch.setattr(macos.time, "monotonic", lambda: next(clock))
    assert not macos._finalcut_ready()


def test_news_titles_go_to_the_top(media, monkeypatch):
    d = media / fc.NEWS
    d.mkdir()
    (d / "n.mov").touch()
    probe = fc.probe
    monkeypatch.setattr(fc, "probe", lambda p: fc.Media(p, "video", F(8), 988, 556, F(30), True) if p.name == "n.mov" else probe(p))
    what = fc.build("x", f"{fc.NEWS}/n.mov\na", "0 | 3 | 新闻\n4 | 2 | 中间 | 中间\n9 | 2 | 普通")[1]
    assert "“新闻”（上方）" in what and "“中间”（" not in what and "“普通”（" not in what


@pytest.mark.parametrize("moving", [True, False])
def test_playing_is_not_reported_as_failed(monkeypatch, moving):
    from tools import macos
    from tools.common import ToolResult
    monkeypatch.setattr(macos, "IS_MAC", True)
    monkeypatch.setattr(macos.pointer, "menu", lambda items, done: ToolResult(done + "。看画面确认：没有达到目的。"))
    monkeypatch.setattr(macos, "_moving", lambda: moving)
    assert ("正在播放" in macos.menu_click("显示 > 播放 > 从头播放").text) is moving
    assert "没有达到目的" in macos.menu_click("编辑 > 撤销").text


NEWS = f"{fc.NEWS}/n.mov"


@pytest.mark.parametrize("code,titles", [
    ("zh", "0 | 8 | 东京物价上涨3.1% — 日テレNEWS | 上方\n0 | 4 | 比去年同月上涨了3.1% | 下方"),
    ("ja", "0 | 8 | TSMC株が最高値更新 — 第一财经 | 上方\n0 | 4 | 海外投資家は5日連続の買い越し | 下方\n4 | 4 | 東京物価上昇 | 下方"),
    ("zh,ja", "0 | 8 | 俄军恢复轰炸 — FRANCE 24 | 上方\n0 | 4 | 停火结束后俄军恢复轰炸 停戦直後にロシア軍が爆撃再開 | 下方"),
    ("ru", "0 | 4 | Цены на нефть выросли — DW | 上方"), ("el", "0 | 4 | Ισχυρός σεισμός στην Κρήτη | 下方"), ("de", "0 | 4 | Die Börse schließt höher | 下方")])
def test_subtitle_languages(code, titles):
    assert fc.subtitle_languages(code, "x", titles, NEWS) == code.split(",")


@pytest.mark.parametrize("code,name,line,msg", [
    ("ja", "x", "女股神本月狂扫逾6万股台积电 | 下方", "不是日语"), ("zh", "x", "全国的に大荒れの天気 | 下方", "不是中文"), ("zh", "x", "女股神本月狂掃逾6萬股台積電 | 下方", "简体"),
    ("zh,ja", "x", "活动将持续到明年1月 | 下方", "同时写中文和日语"), ("zh,ja", "x", "本日の重要ニュース をお伝えします | 下方", "同时写"), ("ru", "x", "Ціни на нафту зросли | 下方", "不是俄语"),
    ("ja", "x", "台積電目標價看漲 — 非凡財經新聞 | 上方", "不是日语"), ("", "x", "你好 | 下方", "没有写 subtitles"), ("zh", "中文财经简报（日语字幕）", "你好 | 下方", "改成一样的"), ("xx", "x", "你好 | 下方", "写得不对")])
def test_wrong_subtitle_language(code, name, line, msg):
    with pytest.raises(fc.Bad, match=msg):
        fc.subtitle_languages(code, name, f"0 | 4 | {line}", NEWS)


def test_translation_without_a_position_goes_below(media, monkeypatch):
    d = media / fc.NEWS
    d.mkdir()
    (d / "n.mov").touch()
    monkeypatch.setattr(fc, "probe", lambda p: fc.Media(p, "video", F(8), 988, 556, F(30), True))
    what = fc.build("x", NEWS, "0 | 4 | 大雪持续 — NHK\n0 | 4 | 北陆仍有大雪", langs=["zh"])[1]
    assert "NHK”（上方）" in what and "北陆仍有大雪”（下方）" in what


def test_other_videos_need_no_language():
    assert fc.subtitle_languages("", "旅行", "0 | 2 | Hello | 下方", "a.mp4") == []


@pytest.mark.parametrize("codes,a,b", [
    ("zh,ja", "圣诞停火一结束俄军就恢复了轰炸", "クリスマス停戦直後に ロシア軍が爆撃再開"), ("zh,ru", "俄军恢复轰炸乌克兰多座城市", "Россия возобновила удары по Украине"),
    ("zh,fr", "圣诞节气温创下历史新高", "Record de chaleur le jour de Noël"), ("ja,de", "クリスマスの気温が過去最高", "Hitzerekord an Weihnachten in Europa"),
    ("el,zh", "Ισχυρός σεισμός στην Κρήτη", "克里特岛发生强烈地震"), ("zh,en", "美联储维持利率不变", "Fed holds rates steady at year end")])
def test_two_languages_break_between_them(media, codes, a, b):
    xml, _ = fc.build("x", "a", f"0 | 2 | {a} {b} | 下方", langs=codes.split(","))
    assert "".join(spine(xml)[0].find("title/text").itertext()) == f"{a}\n{b}"


@pytest.mark.parametrize("text,code,ok", [
    ("Năm 2026 nhiều biến động của các thị trường", "de", False), ("Süt ürünlerinde fiyat tartışması", "de", False), ("இந்தியாவை நோக்கி", "en", False),
    ("Größere Städte schließen früher", "de", True), ("L’été à Noël : cœur brisé", "fr", True), ("データセンターの電力・人々", "ja", True), ("TOP 10 καιρού στην Ελλάδα ΰ", "el", True)])
def test_letters(text, code, ok):
    from tools import lang
    assert lang.fits(text, code) is ok
