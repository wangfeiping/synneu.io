"""新闻素材：解析搜索结果、只开公开网址、等广告和加载、录像范围。不上网，不操作屏幕。"""
import json
from datetime import datetime, timezone

import pytest
from PIL import Image

from tools import news


def video(id_, title, owner, length, when="3 hours ago"):
    return {"videoRenderer": {"videoId": id_, "title": {"runs": [{"text": title}]}, "ownerText": {"runs": [{"text": owner}]},
                              "publishedTimeText": {"simpleText": when}, "lengthText": {"simpleText": length}}}


def test_videos():
    data = {"a": [video("1", "小台", "Some Channel", "3:00"), video("2", "直播", "CNBC", "9:00", "Streamed 1h ago"), video("3", "太长", "BBC News", "1:00:00"),
                  video("4", "Markets", "CNBC Television", "3:59"), video("4", "Markets", "CNBC Television", "3:59")]}
    out = news.videos(f"<script>var ytInitialData = {json.dumps(data)};</script>")
    assert [(v["title"], v["seconds"]) for v in out] == [("Markets", 239), ("小台", 180)] and out[0]["url"].endswith("v=4")
    assert news.videos("<html>") == []


def test_articles():
    item = "<item><title>{0} - {1}</title><link>https://x.com/{0}</link><pubDate>{2}</pubDate><source url='u'>{1}</source></item>"
    feed = item.format("A &amp;amp; B", "Blog", "Fri, 25 Dec 2026 08:00:00 GMT") + item.format("旧", "BBC", "Mon, 21 Dec 2026 08:00:00 GMT") + item.format("C", "Reuters", "Fri, 25 Dec 2026 01:00:00 GMT")
    out = news.articles(feed, datetime(2026, 12, 25, 9, tzinfo=timezone.utc))
    assert [(a["title"], a["source"]) for a in out] == [("C", "Reuters"), ("A &amp; B", "Blog")]


@pytest.mark.parametrize("url", ["http://127.0.0.1:42618/mcp", "http://192.168.1.2", "file:///etc/passwd", "http://localhost", "http://mini.local", "https://u:p@x.com", "http://[::1]/"])
def test_private_urls(url):
    with pytest.raises(news.Bad):
        news.check_url(url)


def test_urls():
    assert news.check_url("www.tiktok.com/@cnbc") == "https://www.tiktok.com/@cnbc"


def test_find(monkeypatch):
    with pytest.raises(news.Bad):
        news.find("news", "xx")
    monkeypatch.setattr(news, "_get", lambda *a: (_ for _ in ()).throw(OSError()))
    with pytest.raises(news.Bad, match="YouTube 没有查到"):
        news.find("business")


def test_look(monkeypatch):
    say = lambda t: monkeypatch.setattr(news.gateway, "ask_image_sync", lambda *a, **k: t)
    img = Image.new("RGB", (100, 100))
    say('{"video": true, "box_2d": [79, 16, 832, 662], "ad": false, "blocked": ""}')
    assert news.look(img)["video"] and news.look(img)["box"] == (.016, .079, .662, .832)
    for t in ("看不清", '{"video": true, "box_2d": []}', '{"video": true, "box_2d": [500, 500, 510, 510]}'):
        say(t)
        assert not news.look(img)["video"]


def test_playing():
    a = Image.new("RGB", (1000, 600))
    b, c = a.copy(), a.copy()
    b.paste("white", (480, 280, 520, 320))        # 正在加载的圆圈，下面还有一行提示
    b.paste("white", (350, 345, 650, 370))
    c.paste("white", (200, 520, 700, 560))        # 只有字幕在变也算在播放
    assert not news._playing(a, a) and not news._playing(a, b) and news._playing(a, c)


def test_region():
    x, y, w, h = news._region((155, 200, 1280, 620), (.016, .079, .662, .832))
    assert not any(v % 2 for v in (x, y, w, h)) and 155 < x and x + w < 155 + 1280 * .662 and y + h < 200 + 620 * .832


@pytest.fixture
def page(monkeypatch, tmp_path):
    from tools import display, finalcut, macos
    acts, state = [], {"looks": [], "n": 0}
    def shot():
        state["n"] += 1
        img = Image.new("RGB", (1600, 900))
        img.paste("white", (300 + state["n"] % 2 * 200, 400, 400 + state["n"] % 2 * 200, 500))
        return img
    def run(cmd, t):
        acts.append(cmd)
        if cmd[0] == "screencapture":
            open(cmd[-1], "w").close()
        return 0, ""
    clock = iter(range(0, 100000, 2))
    monkeypatch.setattr(news.time, "sleep", lambda s: None)
    monkeypatch.setattr(news.time, "time", lambda: next(clock))
    monkeypatch.setattr(news, "FOLDER", tmp_path)
    monkeypatch.setattr(news, "run", run)
    monkeypatch.setattr(news, "look", lambda img: state["looks"].pop(0) if len(state["looks"]) > 1 else state["looks"][0])
    monkeypatch.setattr(news.pointer, "shot", shot)
    monkeypatch.setattr(news.pointer, "locate", lambda *a: None)
    monkeypatch.setattr(news.pointer, "backend", type("B", (), {"move": lambda s, *a: None, "click": lambda s, *a: acts.append(["click"])})())
    monkeypatch.setattr(macos, "_ensure_display", lambda: "")
    monkeypatch.setattr(macos, "_windows", lambda: [({"safari"}, "/x/Safari.app", (155, 100, 1295, 710))])
    monkeypatch.setattr(display, "current", lambda: ([], {"bounds": (0, 0, 1600, 900)}))
    monkeypatch.setattr(finalcut, "probe", lambda p: finalcut.Media(p, "video", 8, 988, 556, 30, True))
    state["ok"] = [(True, True)]
    monkeypatch.setattr(news, "recorded", lambda p: state["ok"].pop(0) if len(state["ok"]) > 1 else state["ok"][0])
    state["words"] = ("Stocks rose", "en", False)
    monkeypatch.setattr(news, "words", lambda p, title="": state["words"])
    monkeypatch.setattr(news, "FOUND", {})
    monkeypatch.setattr(news, "SPOKE", {})
    state["acts"], state["dir"] = acts, tmp_path
    return state


V = {"video": True, "box": (0, 0, .7, .9), "ad": False, "blocked": ""}


def test_capture_waits_for_the_ad(page):
    page["looks"] = [V | {"ad": True}, V, V]
    assert "已录好视频：简报素材/" in news.capture("https://youtu.be/1", "cnbc open!", 99, 20)
    rec = next(c for c in page["acts"] if c[0] == "screencapture")
    assert "Stocks rose" in news.capture("https://youtu.be/1", "y")
    assert rec[rec.index("-V") + 1] == "20" and page["acts"][0][-1] == "https://youtu.be/1" and "-A" in rec and page["acts"][-1] == ["click"]


def test_capture_drops_a_clip_with_an_ad(page):
    page["looks"] = [V, V | {"ad": True}]
    with pytest.raises(news.Bad, match="插进了广告"):
        news.capture("https://youtu.be/1", "x")
    assert not list(page["dir"].iterdir())


def test_capture_screenshot_blocked_and_current_page(page):
    page["looks"] = [V | {"video": False, "box": None}]
    assert "已截图" in news.capture("当前页面", "x") and page["acts"][0] == ["open", "-a", "Safari"]
    page["looks"] = [V | {"video": False, "box": None, "blocked": "Cookie 弹窗"}]
    with pytest.raises(news.Bad, match="Cookie"):
        news.capture("https://cnbc.com/a", "x")


def test_capture_gives_up_on_endless_ads(page):
    page["looks"] = [V | {"ad": True}]
    with pytest.raises(news.Bad, match="广告一直没有结束"):
        news.capture("https://youtu.be/1", "x")


def test_capture_again_when_the_recording_is_frozen(page):
    page["looks"], page["ok"] = [V], [(False, False), (True, True)]
    assert "有声音" in news.capture("https://youtu.be/1", "x")
    assert [c[0] for c in page["acts"]] == ["open", "screencapture", "click", "click", "screencapture", "click"]      # 暂停、继续、重录、暂停


def test_no_click_while_loading(page, monkeypatch):
    """加载时点画面会变成暂停。"""
    page["looks"] = [V]
    n = iter(range(10 ** 6))
    def spinner():
        img = Image.new("RGB", (1600, 900))
        if next(n) % 2:
            img.paste("white", (580, 440, 620, 480))
        return img
    monkeypatch.setattr(news.pointer, "shot", spinner)
    with pytest.raises(news.Bad, match="一直没有开始播放"):
        news.capture("https://youtu.be/1", "x")
    assert ["click"] not in page["acts"]


def test_capture_skips_the_intro_and_can_leave_out_sound(page, monkeypatch):
    slept = []
    monkeypatch.setattr(news.time, "sleep", slept.append)
    page["looks"] = [V, V | {"ad": True}, V]                  # 等片头时插进广告：继续等
    news.capture("https://youtu.be/1", "x", 8, 12, sound=False)
    rec = next(c for c in page["acts"] if c[0] == "screencapture")
    assert 12 in slept and "-A" not in rec


def test_stuck_page_is_closed(monkeypatch):
    from tools import macos
    closed = []
    def stuck(*a):
        raise news.Stuck("没有开始播放")
    monkeypatch.setattr(macos, "IS_MAC", True)
    monkeypatch.setattr(news, "capture", stuck)
    monkeypatch.setattr(macos.pointer, "menu", lambda items, done: closed.append(items))
    assert "没有开始播放" in macos.capture_news("https://youtu.be/1", "x").text and closed == [["文件", "关闭标签页"]]


def test_words(monkeypatch, tmp_path):
    import av
    mov = tmp_path / "a.mp4"
    with av.open(str(mov), "w") as f:
        v = f.add_stream("mpeg4", rate=10)
        v.width, v.height, v.pix_fmt = 320, 180, "yuv420p"
        for _ in range(45):
            f.mux(v.encode(av.VideoFrame.from_image(Image.new("RGB", (320, 180)))))
        f.mux(v.encode())
    asked = []
    monkeypatch.setattr(news.gateway, "ask_image_sync", lambda pngs, q, **k: asked.append((len(pngs), q)) or '{"words": "The  Dow up", "language": "en", "ad": true}')
    assert news._heard(mov) == ""                                # 没有录声音
    assert news.words(mov) == ("The Dow up", "en", True) and asked[0][0] == 3 and "没有听出来" in asked[0][1]
    monkeypatch.setattr(news, "_heard", lambda p: "THE DOEW UP")
    monkeypatch.setattr(news.gateway, "ask_image_sync", lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
    assert news.words(mov) == ("THE DOEW UP", "", False)                      # 视觉模型不能用时退回听写


def tiktok_page(name, *ats):
    data = {"a": {"videoList": [{"id": str(int(t) << 32), "desc": f"{name}\n {i}", "authorUniqueId": name} for i, t in enumerate(ats)]}}
    return f'<script id="__FRONTITY_CONNECT_STATE__" type="application/json">{json.dumps(data)}</script>'


def test_tiktok_sources(monkeypatch):
    now, asked = news.time.time(), []
    def get(url, lang):
        asked.append(url.rsplit("@", 1)[1])
        if asked[-1] == "cnn":
            raise OSError
        return tiktok_page(asked[-1], now - 90, now - 60, now - 99999999)
    monkeypatch.setattr(news, "_get", get)
    out = news.find("world news", "en", "TikTok")
    assert asked == news.TIKTOK and "@cnn 没有查到" in out and out.index("@reuters") < out.rindex("@bbcnews")      # 轮流取
    assert "视频 1. bbcnews 1" in out and "/@bbcnews/video/" in out
    asked.clear()
    news.find("business news", "en", "tiktok")
    assert asked == news.TIKTOK_MONEY
    asked.clear()
    news.find("news", "ja", "@nhk")
    assert asked == ["nhk"]
    with pytest.raises(news.Bad, match="没有法语的.*不要自己换成 YouTube"):      # 没有内置的语言：问用户，不猜账号、不换网站
        news.find("actualités", "fr", "tiktok")
    with pytest.raises(news.Bad, match="不要自己换成 YouTube"):
        news.find("天気予報", "ja", "@cnn")


def test_tiktok_keywords(monkeypatch):
    now, asked = news.time.time(), []
    def account(name, title, verified=True, at=60):
        v = {"id": str(int(now - at) << 32), "desc": title, "authorUniqueId": name}
        return f'<script id="__FRONTITY_CONNECT_STATE__" type="application/json">{json.dumps({"a": {"userInfo": {"verified": verified}, "videoList": [v]}})}</script>'
    pages = {"@lameteo": account("lameteo", "Bulletin météo : la pluie arrive dans le nord de la France"),
             "@fan": account("fan", "La météo est vraiment mauvaise dans toute la France", verified=False),
             "@vieux": account("vieux", "La météo du week-end dans toute la France", at=99999999),
             "@foot": account("foot", "Le match de football est reporté dans le nord de la France"),
             "@russe": account("russe", "Прогноз погоды на выходные meteo")}
    tag = {"a": {"videoList": [{"id": "1", "desc": "x", "authorUniqueId": n[1:]} for n in pages]}}
    def get(url, lang):
        asked.append(news.urllib.parse.unquote(url.rsplit("/embed/", 1)[1]))
        if asked[-1] == "tag/vide":
            raise OSError
        return pages.get(asked[-1]) or f'<script id="__FRONTITY_CONNECT_STATE__" type="application/json">{json.dumps(tag)}</script>'
    monkeypatch.setattr(news, "_get", get)
    out = news.find("météo France", "fr", "#Météo, #vide")
    assert asked[0].startswith("tag/") and "/@lameteo/video/" in out
    assert not any(f"@{n}" in out for n in ("fan", "vieux", "foot", "russe"))    # 没认证、太旧、无关、语言不对
    with pytest.raises(news.Bad, match="不要自己换成 YouTube"):
        news.find("météo", "fr", "#vide")
    with pytest.raises(news.Bad, match="没有写关键词"):
        news.find("météo", "fr", "#")


def test_tiktok_japanese(monkeypatch):
    now, asked = news.time.time(), []
    def get(url, lang):
        asked.append(url.rsplit("@", 1)[1])
        return tiktok_page(asked[-1], now - 60).replace("tbsnewsdig\\n 0", "北陸で大雪のおそれ").replace("weathernewslive\\n 0", "今日の天気")
    monkeypatch.setattr(news, "_get", get)
    out = news.find("天気予報", "ja", "tiktok")
    assert asked == [news.TIKTOK_JA_WEATHER, *news.TIKTOK_JA]
    assert "/@weathernewslive/" in out and "大雪のおそれ" in out and "/@ntv.news/" not in out and "youtube" not in out.lower()
    asked.clear()
    out = news.find("ニュース", "ja", "tiktok")
    assert asked == news.TIKTOK_JA and "/@ntv.news/" in out and "没有按主题筛选" in out


def test_tiktok_ratio(monkeypatch):
    data = {"videoList": [{"id": "7", "width": "720", "height": "960"}]}
    monkeypatch.setattr(news, "_get", lambda *a: f'<script id="__FRONTITY_CONNECT_STATE__">{json.dumps(data)}</script>')
    assert news._ratio("https://www.tiktok.com/@abcnews/video/7") == .75 and news._ratio("https://www.tiktok.com/@abcnews/video/8") == 9 / 16
    monkeypatch.setattr(news, "_get", lambda *a: "")
    assert news._ratio("https://www.tiktok.com/@abcnews/video/7") == 9 / 16


def test_tiktok_is_unmuted_and_cropped(page, monkeypatch):
    monkeypatch.setattr(news, "_ratio", lambda u: 9 / 16)
    page["looks"] = [V | {"box": (.18, .02, .75, .98)}]
    monkeypatch.setattr(news.verify, "spot", lambda *a: (True, ""))
    news.capture("https://www.tiktok.com/@bbcnews/video/1", "x")
    acts = [a[0] for a in page["acts"]]
    assert acts == ["open", "click", "screencapture", "click"]                  # 取消静音、录、暂停
    x, y, w, h = map(int, page["acts"][2][page["acts"][2].index("-R") + 1].split(","))
    assert h > w > 200 and w < h
    page["acts"].clear()
    news.capture("https://www.tiktok.com/@bbcnews/video/1", "x", sound=False)
    assert [a[0] for a in page["acts"]] == ["open", "screencapture", "click"]


@pytest.mark.parametrize("how", ["notify", "disconnect"])
def test_stop_in_the_middle(monkeypatch, how):
    """ZeroClaw 取消时发来 notifications/cancelled，或直接断开连接：正在等待的录制马上停下。"""
    import asyncio
    import json
    from types import SimpleNamespace

    from agents import desktop_mcp as m
    monkeypatch.setattr(m, "TOKEN", "t")

    def slow(name, args, **kw):
        try:
            news._wait(5)
        except news.Bad as e:
            return SimpleNamespace(text=str(e), image_png=None)
    monkeypatch.setattr(m.tools, "execute", slow)

    closed = []

    def post(body):
        async def js():
            return body
        return m._handle(SimpleNamespace(headers={"Authorization": "Bearer t"}, json=js, transport=SimpleNamespace(is_closing=lambda: bool(closed))))

    async def go():
        t = asyncio.create_task(post({"id": 7, "method": "tools/call", "params": {"name": "capture_news", "arguments": {}}}))
        await asyncio.sleep(.05)
        await post({"method": "notifications/cancelled", "params": {"requestId": 8}})
        await asyncio.sleep(.05)
        assert not t.done()
        if how == "notify":
            await post({"method": "notifications/cancelled", "params": {"requestId": 7}})
        else:
            closed.append(1)
        r = await asyncio.wait_for(t, 2)
        assert "用户要求停下" in json.loads(r.text)["result"]["content"][0]["text"] and not m._running
    asyncio.run(go())


def test_find_drops_translated_titles(monkeypatch):
    """YouTube 把英文视频的标题翻译成法文显示：和原标题对比就看得出来。"""
    data = {"a": [video("1", "Inquiétude mondiale", "Fox News", "3:00"), video("2", "L\u2019info du jour", "euronews (en français)", "4:00")]}
    monkeypatch.setattr(news, "FOUND", {})
    monkeypatch.setattr(news, "_get", lambda url, lang: f"<script>var ytInitialData = {json.dumps(data)};</script>" if "results" in url else
                        json.dumps({"title": "Global concern" if "%3D1" in url else "L'info du jour"}) if "oembed" in url else "")
    out = news.find("actualités monde", "fr")
    assert "info du jour" in out and "Fox News" not in out and "1 个视频不是法语" in out and [v[0] for v in news.FOUND.values()] == ["fr"]


@pytest.mark.parametrize("lang,topic", [("zh", "business news"), ("ja", "weather forecast"), ("ru", "world news"), ("el", "world news")])
def test_find_needs_a_topic_in_that_language(lang, topic):
    with pytest.raises(news.Bad, match="topic 要用"):
        news.find(topic, lang)


@pytest.mark.parametrize("words,language,msg", [
    (("Toy brands", "en", False), "zh", "原声不是中文，是英语"), (("Ucraina, dove", "it", False), "fr", "是意大利语"),
    (("新種の蚕で挑む", "ja", True), "ja", "广告"), (("Toy brands", "", False), "zh", "原声不是中文")])
def test_capture_rejects_other_languages_and_ads(page, words, language, msg):
    page["looks"], page["words"] = [V], words
    with pytest.raises(news.Bad, match=msg):
        news.capture("https://youtu.be/1", "x", language=language)
    assert not list(page["dir"].iterdir())


def test_capture_checks_the_language_that_was_searched(page):
    page["looks"] = [V]
    news.FOUND["https://youtu.be/1"] = ("ja", "天気")
    with pytest.raises(news.Bad, match="原声不是日语"):
        news.capture("https://youtu.be/1", "x")
    news.capture("https://youtu.be/2", "x")                      # 用户指定的网址，没有说语言：不检查
    with pytest.raises(news.Bad, match="用户要的是中文新闻"):
        news.check_clips("12月27日中文财经简报（日语字幕）", f"简报素材/{next(iter(news.SPOKE))}")
    news.check_clips("12月27日英文财经简报（日语字幕）", f"简报素材/{next(iter(news.SPOKE))}")


def test_capture_rejects_the_small_player_and_silence(page, monkeypatch):
    from tools import finalcut
    page["looks"], page["ok"] = [V], [(True, False)]
    with pytest.raises(news.Bad, match="没有录到声音"):
        news.capture("https://youtu.be/1", "x", language="en")
    monkeypatch.setattr(finalcut, "probe", lambda p: finalcut.Media(p, "video", 8, 420, 232, 30, True))
    with pytest.raises(news.Bad, match="小窗口"):
        news.capture("https://youtu.be/1", "x")
    assert not list(page["dir"].iterdir())


def test_page_is_closed_after_any_failure(page, monkeypatch):
    """识图次数用完等错误：打开的网页也要关掉，不然会一直播放。"""
    from tools import macos
    closed = []
    monkeypatch.setattr(macos, "IS_MAC", True)
    monkeypatch.setattr(macos.pointer, "menu", lambda items, done: closed.append(items))
    monkeypatch.setattr(news, "look", lambda img: (_ for _ in ()).throw(RuntimeError("今天的次数已用完")))
    assert "次数已用完" in macos.capture_news("https://youtu.be/1", "x").text and closed == [["文件", "关闭标签页"]]
    assert "不能打开" in macos.capture_news("http://127.0.0.1", "x").text
    assert "次数已用完" in macos.capture_news("当前页面", "x").text and len(closed) == 1      # 用户自己打开的页面不关


def test_page_is_not_opened_without_enough_looks(page, monkeypatch):
    from core import gateway
    monkeypatch.setattr(gateway, "looks_left", lambda: news.LOOKS - 1)
    news.OPENED = False
    with pytest.raises(news.Bad, match="没有打开网页"):
        news.capture("https://youtu.be/1", "x")
    assert news.OPENED is False


def test_looks_left(monkeypatch):
    from types import SimpleNamespace as NS
    from core import gateway
    monkeypatch.setattr(gateway, "VISION_MODEL", "vision")
    for body, want in (({"requests_left": {"vision": 7}}, 7), ({"requests_left": {}}, None), ({"client": "mac"}, None)):
        monkeypatch.setattr(gateway.httpx, "get", lambda *a, **k: NS(json=lambda: body))
        assert gateway.looks_left() == want
