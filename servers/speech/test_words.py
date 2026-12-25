"""python -m pytest speech/test_words.py"""
import pytest

from words import BRANDS, Speller, load

say = Speller({"open", "new", "som", "youtube", "us", "chat", "safari", "news", "cyber", "truck", "it", "the", "fox"} | load(BRANDS) | set("abcdefghijklmnopqrstuvwxyz"))


@pytest.mark.parametrize("text,out", [
    ("打开 TikTok 和 YouTube。", "打开 TikTok 和 YouTube。"), ("用CNBC的新闻", "用C N B C的新闻"), ("OpenAI 上市", "Open A I 上市"),
    ("ChatGPT", "Chat G P T"), ("Newsom's", "new som"), ("US 和 AI", "U S 和 A I"), ("us, it", "us, it"), ("the CEOs", "the C E O s"),
    ("Cybertruck", "cyber truck"), ("Zxqv", "Z X Q V"), ("iPhone17", "iPhone17"), ("GPT5", "G P T 5"), ("没有英文，12.5%", "没有英文，12.5%"), ("Fox's", "Fox's")])
def test_spell(text, out):
    assert say(text) == out


def test_brands_use_known_symbols():
    for line in open(BRANDS, encoding="utf-8"):
        assert all(len(p) == 1 for p in line.split()[1:]), line
