"""英文词的念法。Kokoro 只会念词典里有的英文词，别的会整个跳过（听起来像漏了字），所以合成前先换成念得出来的写法。

  - brands.txt：常见品牌名的音标，和模型自带的词典一起加载；
  - 大写缩写逐个字母念（CNBC → C N B C），合成词拆开（OpenAI → Open A I，Newsom → new som）；都不行就逐个字母念。
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

BRANDS = Path(__file__).with_name("brands.txt")
WORD = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)*")


def load(*paths: str | Path) -> set[str]:
    return {line.split(" ", 1)[0].lower() for p in paths for line in open(p, encoding="utf-8") if " " in line}


class Speller:
    def __init__(self, known: set[str]):
        self.known = known
        self._word = lru_cache(4096)(self._spell)

    def __call__(self, text: str) -> str:
        """只改念不出来的英文词，其他原样返回。"""
        out, at = [], 0
        for m in WORD.finditer(text):
            new = self._word(m[0])
            if new != m[0]:                    # 拆开后和前后的数字、字母隔开，免得又连成一个词
                new = (" " if text[at:m.start()][-1:].isalnum() and text[m.start() - 1].isascii() else "") + new + \
                      (" " if text[m.end():m.end() + 1].isalnum() and text[m.end()].isascii() else "")
            out += [text[at:m.start()], new]
            at = m.end()
        return "".join(out) + text[at:]

    def _spell(self, w: str) -> str:
        w = w.replace("’", "'")
        low = w.lower()
        if 2 <= len(w) <= 3 and w.isupper():   # US、AI、CEO：即使词典里有同形的词，也按字母念
            return " ".join(w)
        if low in self.known:
            return w
        if "'" in w:
            head, tail = w.split("'", 1)
            return f"{self._spell(head)}'{tail}" if head.lower() in self.known else self._spell(head)
        if w.isupper() and len(w) <= 5:
            return " ".join(w)
        if len(w) > 3 and w[-1] == "s" and w[:-1].isupper():       # CEOs
            return " ".join(w)
        parts = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", w)
        if len(parts) > 1:
            return " ".join(self._spell(p) for p in parts)
        return " ".join(self._split(low) or w.upper())

    def _split(self, w: str) -> list[str]:
        """拆成最少的几个词典里有的词，每段至少 3 个字母；一样多时要最短的那段尽量长。"""
        best: dict[int, list[str]] = {0: []}
        rank = lambda ps: (len(ps), -min(map(len, ps)))
        for end in range(3, len(w) + 1):
            options = [best[i] + [w[i:end]] for i in range(end - 2) if i in best and w[i:end] in self.known]
            if options:
                best[end] = min(options, key=rank)
        out = best.get(len(w), [])
        return out if len(out) <= 4 else []
