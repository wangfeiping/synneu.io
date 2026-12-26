"""语音合成请求：按模型配置补上音色、语言等参数，调用方不用知道后面是哪个模型。"""

from __future__ import annotations

import re

from config import Model

_KANA = re.compile(r"[\u3041-\u30fa\uff66-\uff9d]")     # 不含中文里也会出现的 ・ ー
_HANGUL = re.compile(r"[\uac00-\ud7a3]")
_HAN = re.compile(r"[\u3400-\u9fff]")


def language(text: str) -> str:
    """有假名是日语，有谚文是韩语，有汉字是中文（中英混读也算），其余是英语。只有汉字的日语短句会当成中文。"""
    for lang, chars in (("ja", _KANA), ("ko", _HANGUL), ("zh", _HAN)):
        if chars.search(text):
            return lang
    return "en"


def speech_body(m: Model, body: dict) -> dict:
    # stream_format：LiveKit 会要求 sse，本地模型都没有；直接返回音频它也能收，所以不转发，由配置决定
    body = {k: v for k, v in body.items() if v is not None and k != "stream_format"}
    if body.get("voice") in ("", "default") or "speaker_ref_b64" in m.defaults:
        body.pop("voice", None)     # 用配置里的音色；靠参考声音的模型没有音色名，传了会报错
    out = {**m.defaults, **body, "model": m.model}
    if out.get("lang") == "auto":
        out["lang"] = language(str(out.get("input", "")))
    if out.get("response_format") != "pcm":
        out.pop("stream_format", None)  # 流式 wav 的文件头没有长度，有些播放器打不开
    return out
