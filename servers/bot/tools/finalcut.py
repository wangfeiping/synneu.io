"""Final Cut Pro：把“哪些片段、字幕、转场、配乐”写成 FCPXML（Final Cut 官方的项目格式）再导入，直接得到排好的时间线。

比用鼠标一段一段拖准确。导入到单独的资源库 ~/Movies/synneu.fcpbundle，不改用户自己的资源库；素材只引用、不复制，不改原文件。
播放、微调、导出仍用菜单和鼠标（tools/pointer.py），步骤见 deploy/zeroclaw_skills/final-cut-pro。
"""
from __future__ import annotations

import io
import os
import re
import struct
import time
import unicodedata
from dataclasses import dataclass, field
from fractions import Fraction as F
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import quoteattr as q, escape

from PIL import Image, ImageCms

from core.settings import STATE_DIR
from tools import lang
from tools.common import run

APP = "/Applications/Final Cut Pro Creator Studio.app"
MOVIES = Path.home() / "Movies"
NEWS = "简报素材"                          # news.py 录的素材放在“影片”里的这个文件夹
LIBRARY = MOVIES / "synneu.fcpbundle"
IMAGES = MOVIES / ".synneu-images"     # PNG 的 JPG 副本。项目一直引用它们，不能当临时文件删；隐藏起来，免得和原图重名
PLACES = {"桌面": "Desktop", "desktop": "Desktop", "下载": "Downloads", "downloads": "Downloads", "文稿": "Documents", "documents": "Documents"}
VIDEO, AUDIO, IMAGE = ({".mp4", ".mov", ".m4v"}, {".mp3", ".m4a", ".wav", ".aif", ".aiff"}, {".jpg", ".jpeg", ".png", ".heic", ".tif", ".tiff"})
STILL = F(4)                 # 照片默认显示几秒
FADE = F(1)                  # 转场多长
MUSIC_DB = -12               # 配乐比原声小一些
_RATES = [F(24000, 1001), F(24), F(25), F(30000, 1001), F(30), F(50), F(60000, 1001), F(60)]


class Bad(Exception):
    """参数或素材有问题，原因可以告诉用户。"""


@dataclass
class Media:
    path: Path
    kind: str                # video / audio / image
    duration: F = F(0)
    width: int = 0
    height: int = 0
    rate: F = F(0)
    audio: bool = False
    base: F = F(0)           # 文件自带的起始时间码（相机的 mov 常从 01:00:00:00 开始）：Final Cut 里的时间从它算起


@dataclass
class Clip:
    media: Media
    start: F
    duration: F
    offset: F = F(0)
    extra: list[str] = field(default_factory=list)


def _atoms(f, start: int, end: int):
    """依次读出 mov/mp4 的各个 atom：（类型，内容开始，内容结束）。"""
    while start + 8 <= end:
        f.seek(start)
        n, kind = struct.unpack(">I4s", f.read(8))
        head = 8
        if n == 1:
            n, head = struct.unpack(">Q", f.read(8))[0], 16
        n = n or end - start
        if n < head:
            return
        yield kind, start + head, min(start + n, end)
        start += n


def _down(f, span: tuple[int, int], *path: bytes) -> tuple[int, int] | None:
    for want in path:
        span = next(((a, b) for k, a, b in _atoms(f, *span) if k == want), None)
        if not span:
            return None
    return span


def timecode(path: Path) -> int:
    """时间码轨道里的起始帧数；没有就是 0。"""
    try:
        with open(path, "rb") as f:
            if not (moov := _down(f, (0, path.stat().st_size), b"moov")):
                return 0
            for kind, a, b in _atoms(f, *moov):
                stbl = kind == b"trak" and _down(f, (a, b), b"mdia", b"minf", b"stbl")
                stsd = stbl and _down(f, stbl, b"stsd")
                if not stsd:
                    continue
                f.seek(stsd[0] + 12)
                if f.read(4) != b"tmcd":
                    continue
                for box, size in ((b"stco", 4), (b"co64", 8)):
                    if at := _down(f, stbl, box):
                        f.seek(at[0] + 8)
                        f.seek(int.from_bytes(f.read(size), "big"))
                        return struct.unpack(">I", f.read(4))[0]
    except (OSError, struct.error):
        pass
    return 0


def probe(path: Path) -> Media:
    ext = path.suffix.lower()
    if ext in IMAGE:
        _, out = run(["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(path)], 20)
        size = [int(n) for n in re.findall(r"pixel(?:Width|Height): (\d+)", out)]
        if len(size) != 2:
            raise Bad(f"读不出这张图片：{path.name}")
        return Media(path, "image", width=size[0], height=size[1])
    if ext not in VIDEO | AUDIO:
        raise Bad(f"不支持这种文件：{path.name}")
    _, out = run(["avmediainfo", str(path)], 30)
    d = re.search(r"^Duration: .*?\((\d+)/(\d+)\)", out, re.M)
    if not d:
        raise Bad(f"读不出这个文件：{path.name}")
    size = re.search(r"Presentation Dimensions: (\d+) x (\d+)", out)
    fps = re.search(r"Nominal frame rate: ([\d.]+)", out)
    m = Media(path, "video" if size else "audio", F(int(d[1]), int(d[2])), audio="'soun'" in out)
    if size:
        m.width, m.height = int(size[1]), int(size[2])
        m.rate = min(_RATES, key=lambda r: abs(float(r) - float(fps[1] if fps else 30)))
        m.base = timecode(path) / m.rate
    return m


def _path(name: str) -> Path:
    """绝对路径、“桌面”“桌面/a.png”这样的说法，其余的都从“影片”文件夹算起。"""
    p = Path(name.strip().strip("“”\"'")).expanduser()
    if p.is_absolute():
        return p
    if p.parts and (d := PLACES.get(p.parts[0].lower())) and not (MOVIES / p.parts[0]).exists():
        return Path.home().joinpath(d, *p.parts[1:])
    return MOVIES / p


def jpeg(path: Path) -> Path:
    """PNG（截屏都是）导入后画面是黑的，换成 sRGB 的 JPG 副本，原图不动。"""
    out = IMAGES / f"{path.stem}-{path.stat().st_mtime_ns:x}.jpg"
    if out.exists():
        return out
    with Image.open(path) as src:
        img = src.convert("RGBA")
        flat = Image.new("RGB", img.size, "white")
        flat.paste(img, mask=img.getchannel("A"))
        if icc := src.info.get("icc_profile"):
            try:
                flat = ImageCms.profileToProfile(flat, ImageCms.ImageCmsProfile(io.BytesIO(icc)), ImageCms.createProfile("sRGB"))
            except ImageCms.PyCMSError:
                pass                                   # 灰度等不配套的色彩配置：颜色略有差别，不影响使用
    IMAGES.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    flat.save(tmp, "JPEG", quality=95, icc_profile=ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
    tmp.replace(out)
    return out


def _wide(text: str) -> float:
    """占几个汉字宽。"""
    return sum(1 if unicodedata.east_asian_width(c) in "WF" else .6 for c in text)


def fit(text: str, room: float) -> tuple[str, float]:
    """一行放不下就分成两行，还放不下再缩小。room：一行能放几个汉字。返回（文字，字号倍数）。"""
    if _wide(text) <= room:
        return text, 1
    def cost(i: int) -> float:                         # 都放得下就尽量在空格、标点后面断，再考虑两行差不多长；不拆开数字和英文单词
        a, b = text[i - 1], text[i]
        gap = 0 if a.isspace() or b.isspace() or a in "，。；：、！？,;:!?" else 20
        over = 9 * max(0, _wide(text[:i].strip()) - room, _wide(text[i:].strip()) - room)
        return abs(_wide(text[:i]) - _wide(text[i:])) + gap + over + (99 if (a.isascii() and b.isascii() and a.isalnum() and b.isalnum()) or b in "，。；：、！？,;:!?”》）" else 0)
    i = min(range(1, len(text)), key=cost)
    lines = text[:i].strip(), text[i:].strip()
    return "\n".join(lines), min(1, room / max(map(_wide, lines)))


def find(name: str) -> Path:
    """路径，或者“影片”文件夹里的文件名（可以不写扩展名）。"""
    p = _path(name)
    if p.exists():
        return p
    folders = [p.parent] if p.parent.is_dir() else []
    if p.parent == MOVIES:                             # 只说了文件名：也看看子文件夹
        folders += subfolders(MOVIES)
    match = lambda ds: [f for d in ds for f in files(d) if p.name in (f.name, f.stem)]
    near = match(folders[:1]) or match(folders[1:])
    if len(near) == 1:
        return near[0]
    if near:
        raise Bad("有几个同名的文件，请写明文件夹：" + "、".join(str(f.relative_to(MOVIES)) for f in near[:5]))
    raise Bad(f"没有这个文件：{p}。先用 list_media 看看有哪些")


def subfolders(folder: Path) -> list[Path]:
    """资源库（带扩展名）不算。系统的 TV 文件夹不能碰：一读就弹出“访问 Apple Music 媒体资料库”的授权框，程序会一直等。"""
    return sorted(d for d in folder.iterdir() if d.name != "TV" and not d.suffix and not d.name.startswith(".") and d.is_dir())


def files(folder: Path) -> list[Path]:
    """文件夹里的素材，按名称里的数字排序。"""
    key = lambda f: [(0, int(t), "") if t.isdigit() else (1, 0, t.lower()) for t in re.split(r"(\d+)", f.name) if t]
    return sorted((f for f in folder.iterdir() if f.suffix.lower() in VIDEO | AUDIO | IMAGE and not f.name.startswith(".")), key=key)


def listing(folder: str = "") -> str:
    p = _path(folder)
    if not p.is_dir():
        raise Bad(f"没有这个文件夹：{p}")
    fs, lines = files(p), []
    for f in fs[:40]:
        try:
            m = probe(f)
            lines.append(f"{f.name}\t" + {"video": f"视频 {float(m.duration):.1f} 秒 {m.width}×{m.height}", "audio": f"音频 {float(m.duration):.1f} 秒", "image": f"图片 {m.width}×{m.height}"}[m.kind])
        except Bad as e:
            lines.append(f"{f.name}\t{e}")
    dirs = [d.name for d in subfolders(p)]
    return (f"{p} 里的素材：\n" + "\n".join(lines) if lines else f"{p} 里没有视频、音频或图片。") + \
        (f"\n……共 {len(fs)} 个，只列出前 40 个" if len(fs) > 40 else "") + (f"\n子文件夹：{'、'.join(dirs)}" if dirs else "")


def _sec(text: str) -> F:
    """“12.5”“12.5秒”“1:05” → 秒。"""
    t = text.strip().rstrip("秒sS").strip()
    if not re.fullmatch(r"(\d+:){0,2}\d+(\.\d+)?", t):
        raise Bad(f"时间写得不对：“{text.strip()}”，写秒数或 分:秒")
    out = F(0)
    for part in t.split(":"):
        out = out * 60 + F(part)
    return out


def _fields(text: str) -> list[list[str]]:
    lines = [l for l in text.replace("\\n", "\n").split("\n") if l.strip()]
    return [[f.strip() for f in re.split(r"[|｜]", l)] for l in lines]


def _t(x: F) -> str:
    return f"{x.numerator}s" if x.denominator == 1 else f"{x.numerator}/{x.denominator}s"


def _url(p: Path) -> str:
    return "file://" + quote(str(p))


def unused(name: str, library: Path | None = None) -> str:
    """每个视频放在自己的事件里（事件就是资源库里的一个文件夹），名称用过了就加编号。"""
    name = re.sub(r"[/:]", "-", name.strip())[:60] or "未命名"
    n, out = 1, name
    while ((library or LIBRARY) / out).exists():
        n += 1
        out = f"{name} {n}"
    return out


def subtitle_languages(text: str, name: str, titles: str, clips: str) -> list[str]:
    """字幕用哪几种语言，并检查每一行；不对就说明哪一行、怎么改。新闻简报必须写明，其他视频不写就不检查。"""
    parts = [p for p in re.split(r"[,，、+/\s]+", text) if p]
    out = list(dict.fromkeys(lang.code(p) for p in parts))
    if "" in out or len(out) > 2:
        raise Bad(f"subtitles 写得不对：“{text}”。写语言代码，例如 zh；双字幕写 zh,ja")
    rows = _fields(titles)
    if not out:
        if rows and NEWS in clips:
            raise Bad("没有写 subtitles：写用户要的字幕语言，例如 zh；双字幕写 zh,ja。titles 每一行都要用这种语言")
        return []
    if m := re.search(r"[（(]([^（）()]*)字幕[）)]", name):
        said = [k for k, v in lang.NAMES.items() if v in m[1] or v[:-1] + "文" in m[1]] or ({"zh", "ja"} if "中日" in m[1] else [])
        if said and set(said) != set(out):
            raise Bad(f"项目名称写的是“{m[1]}字幕”，subtitles 却是 {text}。按用户的要求改成一样的")
    names, wrong = [lang.NAMES[c] for c in out], []
    for fs in rows:
        if len(fs) < 3:
            continue                                   # 格式不对，由 build 说明
        body = re.split(r"\s+[—–-]+\s+", fs[2])[0]       # 后面是媒体名称，可以是原文
        if len(out) == 2 and not (len(fs) > 3 and "上" in fs[3]):
            if not lang.split(fs[2], out):
                wrong.append(f"“{fs[2]}”要同时写{names[0]}和{names[1]}，中间一个空格")
        elif not lang.fits(body, out[0]):
            wrong.append(f"“{fs[2]}”不是{names[0]}")
        elif out[0] == "zh" and not lang.simplified(body):
            wrong.append(f"“{fs[2]}”要用简体字")
    if wrong:
        raise Bad("字幕的语言不对：\n" + "\n".join(wrong) + f"\n把这些行改成{'和'.join(names)}，其他参数不变，再调用一次 make_video")
    return out


def build(name: str, clips: str, titles: str = "", transition: bool = False, music: str = "", library: Path = LIBRARY, langs: list[str] = ()) -> tuple[str, str]:
    """langs：字幕的语言；两种时在两种语言之间分行。返回（FCPXML，给用户看的说明）。"""
    todo: list[tuple[Media, F | None, F | None]] = []
    for fs in _fields(clips):
        p = find(fs[0])
        start, end = (_sec(fs[i]) if len(fs) > i and fs[i] else None for i in (1, 2))
        todo += [(m, start, end) for f in (files(p) if p.is_dir() else [p]) if (m := probe(f)).kind != "audio" or not p.is_dir()]
    if not todo:
        raise Bad("没有片段：clips 每行写一个文件")
    if bad := [m.path.name for m, _, _ in todo if m.kind == "audio"]:
        raise Bad(f"{bad[0]} 是音频，请写在 music 里")
    main = next((m for m, _, _ in todo if m.kind == "video"), None)
    rate = main.rate if main else F(30)
    size = (main.width, main.height) if main else (1920, 1080)
    if main and min(size) not in (720, 1080, 1440, 2160):      # 录屏的大小不固定：用标准的画面和帧率，Final Cut 会把素材放大到合适
        size, rate = ((1920, 1080) if size[0] >= size[1] else (1080, 1920)), F(30)
    snap = lambda x: F(int(x * rate)) / rate           # 对齐到帧，否则 Final Cut 会警告
    fade = snap(FADE) if transition and len(todo) > 1 else F(0)
    half = snap(fade / 2)
    fade = half * 2

    line: list[Clip] = []
    notes, at = [], F(0)
    for i, (m, start, end) in enumerate(todo):
        if m.kind == "image":
            a, b = F(0), (end or start or STILL) - (start or 0 if end else 0)
        else:
            a, b = start or F(0), min(end or m.duration, m.duration)
            if a >= b:
                raise Bad(f"{m.path.name} 只有 {float(m.duration):.1f} 秒，截不出 {float(a):g}–{float(end or b):g} 秒")
            if fade:                                   # 转场要用到剪掉的部分：两头不够时多剪一点
                a = max(a, half) if i else a
                b = min(b, m.duration - half) if i < len(todo) - 1 else b
        a, d = snap(a), snap(b) - snap(a) if m.kind == "video" else snap(b)
        if d < max(fade, 1 / rate):
            raise Bad(f"{m.path.name} 用的部分太短" + ("，放不下转场" if fade else ""))
        # 照片没有自己的时间，从 3600 秒开始，前后都够转场用
        line.append(Clip(m, F(3600) if m.kind == "image" else m.base + a, d, at))
        notes.append(f"{i + 1}. {m.path.name} {float(a):g}–{float(a + d):g} 秒" if m.kind == "video" else f"{i + 1}. {m.path.name} 显示 {float(d):g} 秒")
        at += d
    total = at

    res = [f'<format id="seq" frameDuration="{_t(1 / rate)}" width="{size[0]}" height="{size[1]}" colorSpace="1-1-1 (Rec. 709)"/>',
           '<format id="still" name="FFVideoFormatRateUndefined" width="%d" height="%d"/>' % size]
    ids: dict[Path, str] = {}

    def asset(m: Media) -> str:
        if m.path in ids:
            return ids[m.path]
        ids[m.path] = n = f"a{len(ids) + 1}"
        attr = f'id="{n}" name={q(m.path.stem)} start="{_t(m.base)}" duration="{_t(m.duration)}"'
        if m.kind != "audio":
            fr = "" if m.kind == "image" else f' frameDuration="{_t(1 / m.rate)}"'
            nm = ' name="FFVideoFormatRateUndefined"' if m.kind == "image" else ""
            res.append(f'<format id="f{n}"{nm}{fr} width="{m.width}" height="{m.height}"/>')
            attr += f' hasVideo="1" format="f{n}"'
        if m.audio or m.kind == "audio":
            attr += ' hasAudio="1" audioSources="1" audioChannels="2"'
        res.append(f'<asset {attr}><media-rep kind="original-media" src="{_url(jpeg(m.path) if m.path.suffix.lower() == ".png" else m.path)}"/></asset>')
        return n

    if music:
        m = probe(find(music))
        if m.kind != "audio" and not m.audio:
            raise Bad(f"{m.path.name} 里没有声音")
        d = snap(min(m.duration, total))
        line[0].extra.append(f'<asset-clip ref="{asset(m)}" lane="-1" name={q(m.path.stem)} offset="{_t(line[0].start)}" start="{_t(m.base)}" duration="{_t(d)}" srcEnable="audio">'
                             f'<adjust-volume amount="{MUSIC_DB}dB"/></asset-clip>')
        notes.append(f"配乐：{m.path.name}" + (f"（只有 {float(m.duration):.1f} 秒，后面没有音乐）" if d < total - 1 else ""))
    texts = _fields(titles)
    if texts:
        res.append('<effect id="title" name="Basic Title" uid=".../Titles.localized/Bumper:Opener.localized/Basic Title.localized/Basic Title.moti"/>')
    for i, fs in enumerate(texts):
        if len(fs) < 3:
            raise Bad(f"字幕写得不对：“{' | '.join(fs)}”，每行写 开始秒 | 持续秒 | 文字，最后可以加 | 下方 或 | 上方")
        t, d, text = snap(_sec(fs[0])), snap(_sec(fs[1])), fs[2]
        low, high = ("下" in fs[3], "上" in fs[3]) if len(fs) > 3 else (False, False)
        if t >= total or not d:
            raise Bad(f"字幕“{text}”从 {float(t):g} 秒开始，但视频只有 {float(total):g} 秒")
        d = min(d, total - t)
        c = next(c for c in line if c.offset <= t < c.offset + c.duration)
        news = c.media.path.parent.name == NEWS
        if langs and len(fs) < 4 and not re.search(r"\s[—–-]+\s", text):
            low = True                                 # 翻译忘了写“下方”：不能和标题叠在一起
        high = high or len(fs) < 4 and news and not low      # 新闻画面中间是主体，下面常有自带的字幕
        big = round(1080 * (.06 if low or high else .1) * min(1, size[0] / size[1] / 1.2))   # 字号和位置都按画面高 1080 算，Final Cut 自己缩放
        room = 1080 * size[0] / size[1] * .9 / big
        if len(langs) == 2 and not high and (two := lang.split(text, langs)):
            shown, small = "\n".join(two), min(1, room / max(map(_wide, two)))
        else:
            shown, small = fit(text, room)
        big = round(big * small)
        up = big * 1.2 * shown.count("\n")             # 两行时整体上移一行，不然第二行会出画面
        pos = f'<param name="Position" key="9999/999166631/999166633/1/100/101" value="0 {round(1080 * .41 if high else up - 1080 * (.28 if news else .39))}"/>' if low or high else ""
        c.extra.append(f'<title ref="title" lane="{i % 5 + 1}" name={q(text[:20])} offset="{_t(c.start + t - c.offset)}" start="3600s" duration="{_t(d)}">{pos}'
                       f'<text><text-style ref="ts{i}">{escape(shown)}</text-style></text><text-style-def id="ts{i}"><text-style font="PingFang SC" fontSize="{big}" '
                       'fontColor="1 1 1 1" bold="1" strokeColor="0 0 0 1" strokeWidth="-4" shadowColor="0 0 0 0.75" shadowOffset="4 315" alignment="center"/></text-style-def></title>')
        notes.append(f"字幕：{float(t):g}–{float(t + d):g} 秒“{text}”" + ("（下方）" if low else "（上方）" if high else ""))
    if fade:
        res.append('<effect id="fade" name="Cross Dissolve" uid="FxPlug:4731E73A-8DAC-4113-9A30-AE85B1761265"/>')
        notes.append(f"片段之间都有 {float(fade):g} 秒的交叉叠化")

    spine = []
    for i, c in enumerate(line):
        if fade and i:
            spine.append(f'<transition name="Cross Dissolve" offset="{_t(c.offset - half)}" duration="{_t(fade)}"><filter-video ref="fade" name="Cross Dissolve"/></transition>')
        tag = "video" if c.media.kind == "image" else "asset-clip"
        spine.append(f'<{tag} ref="{asset(c.media)}" name={q(c.media.path.stem)} offset="{_t(c.offset)}" start="{_t(c.start)}" duration="{_t(c.duration)}">{"".join(c.extra)}</{tag}>')
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n<fcpxml version="1.11">\n<import-options>'
           f'<option key="library location" value="{_url(library)}/"/><option key="copy assets" value="0"/><option key="suppress warnings" value="0"/></import-options>\n'
           f"<resources>\n{chr(10).join(res)}\n</resources>\n<event name={q(name)}><project name={q(name)}><sequence format=\"seq\" tcStart=\"0s\" tcFormat=\"NDF\"><spine>\n"
           f"{chr(10).join(spine)}\n</spine></sequence></project></event>\n</fcpxml>\n")
    return xml, f"“{name}”，{size[0]}×{size[1]}，共 {float(total):.1f} 秒：\n" + "\n".join(notes)


def check(path: Path) -> str:
    """用 Final Cut 自带的格式定义检查，返回错误（没有就是空的）。"""
    dtd = Path(APP) / "Contents/Frameworks/Interchange.framework/Versions/A/Resources/FCPXMLv1_11.dtd"
    if not dtd.exists():
        return ""
    code, out = run(["xmllint", "--noout", "--dtdvalid", _url(dtd), str(path)], 20)
    return out.strip()[:300] if code else ""


def save(name: str, xml: str) -> Path:
    folder = Path(STATE_DIR) / "finalcut"
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / f"{re.sub(r'[/:]', '-', name)[:60]}-{time.strftime('%m%d-%H%M%S')}.fcpxml"
    p.write_text(xml, encoding="utf-8")
    return p


def installed() -> bool:
    return os.path.isdir(APP)
