"""区域需求（"福田区夜景""深圳湾日落"）的找图规则。

三条不变式，每一条都对应一次实测失败：

1. **形态只看名字，不看 theme**。「市民中心夜景」是点状需求（百科和高德的图
   都能对得上），只有名字本身指一片地方时才该走区域图集。把"带不带夜景"
   混进形态判断，会把点状需求误送进区域通道。
2. **区域通道不碰百科、不进高德**。行政区词条给的是区划图，高德搜"福田区"
   命中的是行政区 POI —— 两层都答不了"这片区的夜景"，只会抢先交出一张白天的
   图，还把后面的好图挡在"先到先得"之外。
3. **区域可以多张，但每页最多两张**。同一篇攻略里的图风格重复度高，第三张
   开始基本是同机位换角度；少给了要如实说，不许让模型以为"要的都在这里了"。
"""

from __future__ import annotations

import pytest

from agent_harness.tools import _webimg, travel


def _photo(origin: str) -> dict:
    return {
        "url": "/assets/spots/x.jpg",
        "source": "网页（example.com）",
        "origin": origin,
        "caption": "福田区",
    }


# --------------------------------------------------------------------------- #
# 形态判断
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "name,expected",
    [
        ("福田区", "region"),
        ("南山区", "region"),
        ("罗湖区东门商圈", "region"),
        ("龙岗区大鹏新区", "region"),
        ("深圳华侨城一带", "region"),
        # 反例：以"区/镇"结尾，但要的是一个具体的点
        ("世界之窗景区", "point"),
        ("深圳大学图书馆", "point"),
        ("深圳技术大学人工湖", "point"),
        ("宽窄巷子", "point"),
        ("深圳湾", "point"),
        ("市民中心", "point"),
        ("", "point"),
    ],
)
def test_need_shape(name: str, expected: str) -> None:
    assert _webimg.need_shape(name) == expected


def test_need_shape_is_case_of_name_only() -> None:
    """形态判断没有 theme 入口 —— 这是刻意的（见模块头第 1 条）。

    签名里若哪天多出个 ``theme``，这个用例会失败，提醒改动者回去读为什么。
    """
    import inspect

    params = inspect.signature(_webimg.need_shape).parameters
    assert list(params) == ["name"]


# --------------------------------------------------------------------------- #
# 查询词
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("theme,expect_theme", [("夜景", True), ("", False)])
def test_region_queries_have_intent_and_no_image_word(theme: str, expect_theme: bool) -> None:
    """查询词必须带"哪里看/打卡地/攻略"这类意图词，且**不出现"图片"**。

    加意图词的目的是把搜索引擎的意图分类从"图片素材"切到"攻略内容" ——
    素材站（699pic 等）被拦掉之后，图片频道里就只剩空了，真正的候选在文章里。
    """
    queries = _webimg._region_queries("深圳福田区", theme)
    assert queries
    assert all("图片" not in query for query in queries)
    if expect_theme:
        assert all(theme in query for query in queries)
        assert any("哪里看" in query for query in queries)
        assert any("打卡地" in query for query in queries)


# --------------------------------------------------------------------------- #
# 取图数量
# --------------------------------------------------------------------------- #


def _stub_search(monkeypatch, pages: list[str]) -> None:
    monkeypatch.setattr(
        _webimg,
        "_search_items",
        lambda query, *a, **k: [{"url": p, "title": "深圳福田区夜景打卡地"} for p in pages],
    )
    monkeypatch.setattr(
        _webimg,
        "_collect_region_pages",
        lambda items, name, **k: [item["url"] for item in items],
    )
    # 图搜兜底也要关掉：不然"专题页只给了 3 张"的用例会真去问 Bing。
    monkeypatch.setattr(_webimg, "_bing_images", lambda query: [])


def test_region_collects_up_to_want(monkeypatch) -> None:
    pages = ["https://a.example/1", "https://b.example/2", "https://c.example/3"]
    _stub_search(monkeypatch, pages)
    monkeypatch.setattr(
        _webimg,
        "_photos_from_page",
        lambda page, name, **k: [_photo(f"{page}#1"), _photo(f"{page}#2")],
    )

    photos, note, link = _webimg._from_region_articles(
        "深圳福田区", "福田区", theme="夜景", want=4
    )

    assert len(photos) == 4, "两页各两张，够了就要停"
    assert note == "" and link is None


def test_region_stops_after_configured_pages(monkeypatch) -> None:
    """页面开得再多也不该是无上限的 —— 每多开一页就是一次 VLM 判定。"""
    _stub_search(
        monkeypatch,
        [f"https://p{i}.example/x" for i in range(6)],
    )
    opened: list[str] = []

    def _page(page, name, **k):
        opened.append(page)
        return [_photo(f"{page}#1")]

    monkeypatch.setattr(_webimg, "_photos_from_page", _page)

    _webimg._from_region_articles("深圳福田区", "福田区", theme="夜景", want=99)

    assert len(opened) == _webimg._REGION_PAGES


def test_region_asks_two_per_page(monkeypatch) -> None:
    """每页最多两张 —— 传下去的 ``limit`` 必须是 2，不是 5。"""
    _stub_search(monkeypatch, ["https://a.example/1"])
    seen: list[int] = []

    def _page(page, name, *, demand=None, limit=2, browser=False):
        seen.append(limit)
        return [_photo(f"{page}#1"), _photo(f"{page}#2")]

    monkeypatch.setattr(_webimg, "_photos_from_page", _page)

    _webimg._from_region_articles("深圳福田区", "福田区", theme="夜景", want=5)

    assert seen and set(seen) == {_webimg._MAX_PER_REGION_PAGE}


def test_region_opens_browser_only_for_first_page(monkeypatch) -> None:
    """只给第一页开浏览器：它是唯一值得付 5~8 秒的候选。

    本地宝的正文图是懒加载的，静态读只能拿到侧栏六张 500×200 的广告位。
    """
    _stub_search(monkeypatch, ["https://a.example/1", "https://b.example/2"])
    flags: list[bool] = []

    def _page(page, name, *, demand=None, limit=2, browser=False):
        flags.append(browser)
        return []

    monkeypatch.setattr(_webimg, "_photos_from_page", _page)

    _webimg._from_region_articles("深圳福田区", "福田区", theme="夜景", want=5)

    assert flags == [True, False]


def test_region_says_how_many_when_short(monkeypatch) -> None:
    """凑不满就明说凑到几张 —— 这是"少给"与"给错"之间的那条线。"""
    _stub_search(
        monkeypatch,
        ["https://a.example/1", "https://b.example/2", "https://c.example/3"],
    )
    monkeypatch.setattr(
        _webimg,
        "_photos_from_page",
        lambda page, name, **k: [_photo(f"{page}#1")],
    )

    photos, note, link = _webimg._from_region_articles(
        "深圳福田区", "福田区", theme="夜景", want=5
    )

    assert len(photos) == _webimg._REGION_PAGES
    assert f"{len(photos)} 张" in note


def test_region_dedupes_same_image_across_pages(monkeypatch) -> None:
    """同一张图被两个页面引用时只给一次（转载站很常见）。"""
    _stub_search(monkeypatch, ["https://a.example/1", "https://b.example/2"])
    monkeypatch.setattr(
        _webimg,
        "_photos_from_page",
        lambda page, name, **k: [_photo("https://img.example/same.jpg")],
    )

    photos, _note, _link = _webimg._from_region_articles(
        "深圳福田区", "福田区", theme="夜景", want=5
    )

    assert len(photos) == 1


def test_region_falls_back_to_blocked_link(monkeypatch) -> None:
    """一个能开的页面都没有、但搜到了打不开的页面 → 交链接（三档出口第三档）。"""
    def _collect(items, name, *, city="", theme="", link_pool=None):
        if link_pool is not None:
            link_pool.append("https://zhuanlan.zhihu.com/p/1")
        return []

    monkeypatch.setattr(_webimg, "_search_items", lambda q, *a, **k: [{"url": "https://x"}])
    monkeypatch.setattr(_webimg, "_collect_region_pages", _collect)
    monkeypatch.setattr(_webimg, "_bing_images", lambda query: [])
    monkeypatch.setattr(_webimg, "_remember_title", lambda url, title: None)
    monkeypatch.setattr(
        _webimg, "page_title", lambda url: "深圳福田区夜景攻略"
    )

    photos, note, link = _webimg._from_region_articles(
        "深圳福田区", "福田区", theme="夜景"
    )

    assert photos == []
    assert link and link["reason"] == "blocked"
    assert "打不开" in note


def test_region_without_any_page_is_honest(monkeypatch) -> None:
    _stub_search(monkeypatch, [])
    monkeypatch.setattr(_webimg, "_bing_images", lambda query: [])

    photos, note, link = _webimg._from_region_articles(
        "深圳福田区", "福田区", theme="夜景"
    )

    assert photos == [] and link is None
    assert "没搜到" in note


@pytest.mark.parametrize(
    "name,core",
    [("福田区", "福田"), ("龙岗区大鹏新区", "龙岗区大鹏"), ("深圳湾", "深圳湾")],
)
def test_region_core_drops_the_tail(name: str, core: str) -> None:
    """图搜标题里很少写"区"字 —— 拿"福田区"去比"深圳福田夜景"永远判不相关。"""
    assert _webimg._region_core(name) == core


def test_region_falls_back_to_image_search(monkeypatch) -> None:
    """专题页一张都没拿到 → 图片搜索补位。

    必须补这一档：中文攻略站（本地宝、查查吧）大量是纯文字列表，正文里二十个
    ``<img>`` 全是 500×200 的广告位。只走专题页的结果是"永远零张"。
    """
    _stub_search(monkeypatch, [])
    monkeypatch.setattr(
        _webimg,
        "_bing_images",
        lambda query: [
            {
                "src": "https://img.example/a.jpg",
                "page": "https://p.example/1",
                "title": "深圳福田夜景",
                "thumb": "",
            }
        ],
    )
    monkeypatch.setattr(
        _webimg,
        "_photos_from_many",
        lambda cands, name, page, demand=None, limit=5: [
            _photo("https://img.example/a.jpg")
        ],
    )

    photos, _note, link = _webimg._from_region_articles(
        "深圳福田区", "福田区", city="深圳", theme="夜景"
    )

    assert len(photos) == 1
    assert link is None


# --------------------------------------------------------------------------- #
# 通道分流：区域不进百科、不进高德
# --------------------------------------------------------------------------- #


def test_region_skips_baike_and_amap(monkeypatch) -> None:
    """问"福田区"时百科和高德**一次都不该被调用**。

    它们不是"效果差一点"，是必然答错：行政区词条给区划图，高德给行政 POI，
    两层都只会交出一张白天的图。高德还要吃一次搜索额度（个人 100 次/日）。
    """
    calls: list[str] = []
    monkeypatch.setattr(_webimg, "find_photos", lambda *a, **k: ([], "区域通道已接管"))
    monkeypatch.setattr(
        travel._baike, "lookup_best", lambda *a, **k: calls.append("baike") or ({}, None)
    )
    monkeypatch.setattr(
        travel._amap,
        "poi_search",
        lambda *a, **k: calls.append("amap") or ({}, None),
    )

    photo, note, link = travel._spot_photo_ex("福田区", "深圳", theme="夜景")

    assert photo is None
    assert calls == [], "区域需求不该碰百科/高德"
    assert "区域通道" in note


# --------------------------------------------------------------------------- #
# 数量口径：地点永远一张，区域可以一组
# --------------------------------------------------------------------------- #


def test_spot_photos_gives_one_for_a_point(monkeypatch) -> None:
    monkeypatch.setattr(
        travel,
        "_spot_photo_ex",
        lambda *a, **k: (
            {"url": "/a.jpg", "origin": "https://img.example/a.jpg", "markdown": "![]()"},
            "",
            None,
        ),
    )

    import json

    payload = json.loads(travel.spot_photos("市民中心", city="深圳", count=5))

    assert len(payload["photos"]) == 1, "地点给多张＝分不清哪张是它"


def test_spot_photos_gives_a_set_for_a_region(monkeypatch) -> None:
    fake = [_photo(f"https://img.example/{i}.jpg") for i in range(5)]
    for item in fake:
        item["markdown"] = "![]()"

    monkeypatch.setattr(travel, "_spot_photos_ex", lambda *a, **k: (fake, "", None))

    import json

    payload = json.loads(travel.spot_photos("福田区", city="深圳", count=5))

    assert len(payload["photos"]) == 5


def test_spot_photos_caps_count(monkeypatch) -> None:
    """``count=99`` 不该刷出一屏：封顶到默认值。"""
    seen: list[int] = []

    def _ex(name, city="", theme="", want=1, parent=""):
        seen.append(want)
        return [_photo("https://img.example/1.jpg")], "", None

    monkeypatch.setattr(travel, "_spot_photos_ex", _ex)

    travel.spot_photos("福田区", city="深圳", count=99)

    assert seen == [_webimg.DEFAULT_REGION_PHOTOS]


def test_spot_photos_reports_short_count(monkeypatch) -> None:
    """少给了就把"凑到 3 张"写进 notes，交给模型照说。"""
    photos = [_photo(f"https://img.example/{i}.jpg") for i in range(3)]
    monkeypatch.setattr(
        travel,
        "_spot_photos_ex",
        lambda *a, **k: (photos, "网页图片：凑到 3 张符合的实拍图（要 5 张）", None),
    )

    import json

    payload = json.loads(travel.spot_photos("福田区", city="深圳", count=5))

    assert "3 张" in payload["notes"]["福田区"]
