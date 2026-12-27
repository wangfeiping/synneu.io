"""按文字特征判断语言：新闻标题、原声、字幕的语言对不对，由工具自己检查，不靠模型记得检查。

只分得清用不同文字的语言；英语、法语、德语等都用拉丁字母，互相分不清（原声的语言另由模型判断）。
"""
from __future__ import annotations

import re

NAMES = {"en": "英语", "zh": "中文", "ja": "日语", "fr": "法语", "ru": "俄语", "de": "德语", "el": "希腊语", "es": "西班牙语", "it": "意大利语", "pt": "葡萄牙语",
         "ko": "韩语", "ar": "阿拉伯语", "hi": "印地语"}
SCRIPTS = {"kana": r"[\u3041-\u3096\u30a1-\u30fa]", "han": r"[\u3400-\u9fff]", "hangul": r"[\uac00-\ud7a3]", "cyrillic": r"[\u0400-\u04ff]", "greek": r"[\u0370-\u03ff\u1f00-\u1fff]",
           "arabic": r"[\u0600-\u06ff]", "devanagari": r"[\u0900-\u097f]", "bengali": r"[\u0980-\u09ff]", "latin": r"[A-Za-z\u00c0-\u024f]"}
OWN = {"ru": "cyrillic", "el": "greek", "ko": "hangul", "ar": "arabic", "hi": "devanagari"}


def code(text: str) -> str:
    """“ja-JP”“日语”“日文” → ja；不认识返回空。"""
    t = text.strip().lower()
    t = {"简体中文": "zh", "汉语": "zh", "cn": "zh", "chinese": "zh", "jp": "ja", "gr": "el", "greek": "el", "german": "de", "spanish": "es"}.get(t, t)
    return t[:2] if t[:2] in NAMES else next((k for k, v in NAMES.items() if t and t.replace("文", "语") == v.replace("文", "语")), "")


def _count(text: str) -> dict[str, int]:
    out = {k: len(re.findall(p, text)) for k, p in SCRIPTS.items()}
    # 上面没有列出的文字（泰米尔文等），以及越南语、土耳其语专用的字母：都不是这里支持的语言
    return out | {"other": sum(c.isalpha() for c in re.sub("|".join(SCRIPTS.values()) + "|[ー々〆ｦ-ﾟ]", "", text)) + len(re.findall("[\u1ea0-\u1ef9ơưƠƯğĞşŞıİ]", text))}


def _odd(text: str, enc: str) -> int:
    """有几个汉字不在这个字符集里：gb2312 是简体字，cp932 是日文汉字。"""
    n = 0
    for c in re.findall(SCRIPTS["han"], text):
        try:
            c.encode(enc)
        except UnicodeEncodeError:
            n += 1
    return n


def _rare(text: str) -> bool:
    """有日文里不常用的汉字（JIS 第二水准）：繁体中文的“價”“漲”都在这里。"""
    return any(c.encode("cp932", "ignore")[:1] >= b"\x98" for c in re.findall(SCRIPTS["han"], text))


def fits(text: str, lang: str) -> bool:
    """这句话可能是这种语言吗。夹着外语的名称可以；没有文字的（只有数字）也可以。"""
    n = _count(text)
    if not sum(n.values()):
        return True
    others = lambda *ok: any(v for k, v in n.items() if k not in (*ok, "latin"))
    if lang == "zh":
        return n["han"] > 0 and not others("han")
    if lang == "ja":                                   # 没有假名的短标题也可能是日文；长句没有假名、或有日文里没有的简体字，就是中文
        return n["kana"] + n["han"] > 0 and not others("kana", "han") and _odd(text, "cp932") == 0 and (n["kana"] > 0 or n["han"] <= 10 and not _rare(text))
    if own := OWN.get(lang):
        return n[own] > 0 and not others(own) and not (lang == "ru" and re.search("[іїєґІЇЄҐ]", text))     # 乌克兰语
    return n["latin"] > 0 and not others()


def simplified(text: str) -> bool:
    """中文是不是简体。一个字不算：人名常有生僻字。"""
    return _odd(text, "gb2312") < 2


def split(text: str, langs: list[str]) -> tuple[str, str] | None:
    """“第一种译文 第二种译文”从哪个空格分开；分不出（少写了一种）返回 None。都用拉丁字母时按长度居中分。"""
    ways = [(text[:m.start()].strip(), text[m.end():].strip()) for m in re.finditer(r"\s+|\s*[／/]\s*", text)]
    ways = [w for w in ways if all(w) and fits(w[0], langs[0]) and fits(w[1], langs[1])]
    if {"zh", "ja"} == set(langs):                     # 假名只能在日文那一半，中文那一半不能只有一两个字
        ways = [w for w in ways if re.search(SCRIPTS["kana"], w[langs.index("ja")])]
    ways = [w for w in ways if min(map(len, w)) >= 2]
    # 名称等拉丁字母归哪一边都行：让两半各自的文字最纯，再考虑长短
    own = lambda s, l: len(re.findall("|".join(SCRIPTS[k] for k in {"zh": ("han",), "ja": ("kana", "han")}.get(l, (OWN.get(l, "latin"),))), s)) / max(1, sum(_count(s).values()))
    return max(ways, key=lambda w: (round(own(w[0], langs[0]) + own(w[1], langs[1]), 2), -abs(len(w[0]) - len(w[1]))), default=None)
