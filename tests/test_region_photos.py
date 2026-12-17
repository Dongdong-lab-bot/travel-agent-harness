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
    else:
        # 没给主题时先搜"去哪儿玩"，不搜「实景」——「实景」会吸来楼盘/二手成交/政府新闻
        assert any(word in queries[0] for word in ("景点", "好玩", "攻略"))
        assert all("实景" not in query for query in queries)


def test_region_page_slots_are_enough_for_default_five() -> None:
    """每页最多 2 张，页数上限乘以 2 必须够默认的 5 张（旧值 2×2=4 永远凑不满）。"""
    assert (
        _webimg._REGION_PAGES * _webimg._MAX_PER_REGION_PAGE
        >= _webimg.DEFAULT_REGION_PHOTOS
    )


@pytest.mark.parametrize(
    "title",
    [
        "深圳福田区二手成交数据。都说福田是豪宅区",
        "深圳福田区卓越缦悦楼盘介绍：户型面积与在售房源",
        "深圳新世界香蜜四季售楼处官方线上预约看房流程指南",
        "636套! 深圳福田区公租房今日开始认租!",
    ],
)
def test_region_junk_filter_drops_real_estate_pages(title: str) -> None:
    """区域内搜到的楼盘/成交/公租房页不是景点攻略：它们的图是户型图、沙盘和新闻图。"""
    assert _webimg._is_junk_title(title) is True


@pytest.mark.parametrize(
    "title",
    [
        "不愁没地方去! 福田区游玩景点汇总来啦",
        "盘点深圳福田好玩的10大景点",
        "福田区夜景打卡地推荐",
    ],
)
def test_region_junk_filter_keeps_travel_pages(title: str) -> None:
    assert _webimg._is_junk_title(title) is False


def test_region_collect_skips_real_estate_pages(monkeypatch) -> None:
    """候选页筛选直接把楼盘页剔掉，不让它占前 3 页名额。"""
    monkeypatch.setattr(_webimg, "_page_kind", lambda url: "fetch")
    monkeypatch.setattr(_webimg, "_remember_title", lambda url, title: None)
    items = [
        {"url": "https://a.example/loupan", "title": "深圳福田区卓越缦悦楼盘介绍"},
        {"url": "https://b.example/chengjiao", "title": "深圳福田区二手成交数据"},
        {"url": "https://c.example/jingdian", "title": "深圳福田区景点推荐"},
    ]

    pages = _webimg._collect_region_pages(items, "福田区", city="深圳", theme="")

    assert pages == ["https://c.example/jingdian"]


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


def test_region_zero_yield_page_does_not_consume_a_slot(monkeypatch) -> None:
    """0 张的候选页不占「出图页」名额 —— 后面还有页就继续试。

    实测福田区：前 3 页里第 1 页是纯文字列表（浏览器兜底后仍 0 张），后两页各 2 张，
    只凑到 4 张；第 4 个候选页根本没轮到。
    """
    _stub_search(
        monkeypatch,
        [f"https://p{i}.example/x" for i in range(4)],
    )
    opened: list[str] = []

    def _page(page, name, **k):
        opened.append(page)
        if "p0.example" in page:
            return []
        return [_photo(f"{page}#1"), _photo(f"{page}#2")]

    monkeypatch.setattr(_webimg, "_photos_from_page", _page)

    photos, _note, link = _webimg._from_region_articles(
        "深圳福田区", "福田区", theme="夜景", want=5
    )

    assert len(photos) == 5 and link is None
    assert len(opened) == 4, "0 张的第 1 页不该把第 4 页挤掉"


def test_region_candidate_tries_are_capped(monkeypatch) -> None:
    """全是 0 张页也不能无限开下去：打开数封顶在 ``_REGION_PAGE_TRIES``。"""
    _stub_search(
        monkeypatch,
        [f"https://p{i}.example/x" for i in range(9)],
    )
    opened: list[str] = []

    def _page(page, name, **k):
        opened.append(page)
        return []

    monkeypatch.setattr(_webimg, "_photos_from_page", _page)

    _webimg._from_region_articles("深圳福田区", "福田区", theme="夜景", want=5)

    assert len(opened) == _webimg._REGION_PAGE_TRIES
    assert _webimg._REGION_PAGE_TRIES >= _webimg._REGION_PAGES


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


def test_region_allows_browser_fallback_for_every_page(monkeypatch) -> None:
    """每页都允许浏览器兜底（是否真开由 ``_photos_from_page`` 按"静态有没有图"决定）。

    2026-12-17：只给第一页开的话，第一页本地宝开完仍是 0，第三页澎湃静态 0、
    开浏览器却可以拿到 2 张 —— 每页允许兜底、但静态能出图就不开，才不白等。
    """
    _stub_search(monkeypatch, ["https://a.example/1", "https://b.example/2"])
    flags: list[bool] = []

    def _page(page, name, *, demand=None, limit=2, browser=False):
        flags.append(browser)
        return []

    monkeypatch.setattr(_webimg, "_photos_from_page", _page)

    _webimg._from_region_articles("深圳福田区", "福田区", theme="夜景", want=5)

    assert flags == [True, True]


def test_region_page_only_uses_browser_when_static_yields_nothing(monkeypatch) -> None:
    """静态读已有合格图 → 不碰浏览器；静态 0 张 → 才开浏览器。"""
    static_calls: list[str] = []
    browser_calls: list[str] = []

    monkeypatch.setattr(
        _webimg,
        "_static_page_images",
        lambda url: static_calls.append(url) or ([{"src": "https://img.example/s.jpg", "w": 1000, "h": 600}], ""),
    )
    monkeypatch.setattr(
        _webimg,
        "page_images",
        lambda url: browser_calls.append(url) or ([{"src": "https://img.example/b.jpg", "w": 1000, "h": 600}], ""),
    )
    monkeypatch.setattr(
        _webimg,
        "pick_images",
        lambda images, **k: [img["src"] for img in images],
    )
    monkeypatch.setattr(
        _webimg,
        "_photos_from_many",
        lambda cands, name, page, demand, limit, **k: [_photo(cands[0]["src"])],
    )

    out = _webimg._photos_from_page("https://a.example/1", "福田区", browser=True)
    assert len(out) == 1 and browser_calls == []  # 静态有图，不开浏览器

    # 静态 0 张 → 开浏览器兜底
    monkeypatch.setattr(_webimg, "_static_page_images", lambda url: ([], "NoImages"))
    browser_calls.clear()
    out = _webimg._photos_from_page("https://a.example/2", "福田区", browser=True)
    assert len(out) == 1 and browser_calls == ["https://a.example/2"]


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
