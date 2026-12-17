"""多图返回规则（2026-11-12 用户定）。

原话：「允许返回多张图，仅在用户要多张图时或多机位才返回；其余情况，如推荐
目的景点都默认一景点一张（有则发，找不到时遵循之前规定的直接发链接）」。

这条规则的三个落点，每个都要有用例守着：

1. **多个地点各一张** —— 推荐景点是最高频的用法，`count` 写大了也不许翻倍；
2. **单个地点/区域才可能多张** —— 用户明说"来几张"或"换个角度"；
3. **多张不等于放宽判据** —— 原链路说"分不清/打不开"时仍然交链接。
"""

from __future__ import annotations

import json

import pytest

from agent_harness.tools import _images, _webimg, travel

#: conftest 的 autouse 夹具把 ``find_more_photos`` 换成了空实现（防联网）。
#: 这里留一份原函数，给"要验证真实逻辑"的用例装回去。
_REAL_FIND_MORE = _webimg.find_more_photos


def _photo(origin: str = "https://x/a.jpg", source: str = "高德地图") -> dict:
    slug = origin.rstrip("/").split("/")[-1]
    return {
        "url": f"/assets/spots/{slug}",
        "origin": origin,
        "source": source,
        "caption": "某地",
        "markdown": f"![](/assets/spots/{slug})",
    }


# ----------------------------------------------------------------------
# 1) 数量口径：多个地点各一张，单个地点才按 count 走
# ----------------------------------------------------------------------


def test_recommending_several_spots_gives_one_picture_each(monkeypatch):
    """一次问四个景点时 `count=5` 不该变成二十张 —— 每景点一张才是默认语义。"""
    seen: dict[str, int] = {}

    def _ex(name, city="", theme="", want=1, parent=""):
        seen[name] = want
        return [_photo(f"https://x/{name}.jpg")], "", None

    monkeypatch.setattr(travel, "_spot_photos_ex", _ex)

    payload = json.loads(
        travel.spot_photos("西湖,灵隐寺,雷峰塔,河坊街", "杭州", count=5)
    )

    assert seen == {"西湖": 1, "灵隐寺": 1, "雷峰塔": 1, "河坊街": 1}
    assert len(payload["photos"]) == 4


def test_a_single_place_honours_count(monkeypatch):
    """只有单独一个名字时，`count` 才代表"这个地点要几张"。"""
    seen: dict[str, int] = {}

    def _ex(name, city="", theme="", want=1, parent=""):
        seen[name] = want
        return [_photo()], "", None

    monkeypatch.setattr(travel, "_spot_photos_ex", _ex)

    travel.spot_photos("深圳技术大学人工湖", "深圳", count=5)

    assert seen == {"深圳技术大学人工湖": 5}


def test_count_is_capped_to_the_documented_default(monkeypatch):
    """用户没给数时说 5 张；给了 99 也不许真去凑 99 张。"""
    seen: dict[str, int] = {}

    def _ex(name, city="", theme="", want=1, parent=""):
        seen[name] = want
        return [_photo()], "", None

    monkeypatch.setattr(travel, "_spot_photos_ex", _ex)

    travel.spot_photos("福田区", "深圳", count=99)

    assert seen == {"福田区": _webimg.DEFAULT_REGION_PHOTOS}


# ----------------------------------------------------------------------
# 2) 一个地点要 N 张：首图 + 补机位
# ----------------------------------------------------------------------


def test_point_with_count_goes_through_the_multi_shot_path(monkeypatch):
    """单地点 + want>1 必须走多机位那条路，而不是区域文章那条。"""
    called: list[tuple] = []

    monkeypatch.setattr(
        travel,
        "_spot_photos_at_point",
        lambda name, city="", theme="", want=1, parent="": (
            called.append((name, want)) or ([_photo()], "", None)
        ),
    )
    monkeypatch.setattr(
        travel, "_spot_photo_ex", lambda *a, **k: pytest.fail("不该走单张链路")
    )

    photos, _note, link = travel._spot_photos_ex("深圳湾公园", "深圳", want=3)

    assert called == [("深圳湾公园", 3)]
    assert len(photos) == 1 and link is None


def test_multi_shot_keeps_the_first_picture_and_tops_up(monkeypatch):
    """首图来自原链路，高德先补、网页再补 —— 五张齐了。

    2026-12-16 用户定：补图顺序是**高德 POI 在前、网页图搜在后**（与旧版
    2026-11-13 的网页优先对调）。所以高德先拿走它的 2 张，网页只补剩下的 2 张。
    """
    order: list[str] = []
    monkeypatch.setattr(
        travel,
        "_spot_photo_ex",
        lambda *a, **k: (_photo("https://baike/1.jpg", "百度百科"), "", None),
    )

    def _amap(*a, **k):
        order.append("amap")
        return [
            _photo("https://amap/1.jpg"),
            _photo("https://amap/2.jpg"),
        ]

    monkeypatch.setattr(travel, "_amap_more_photos", _amap)
    seen_want: list[int] = []

    def _more(
        name, city="", *, want=2, demand=None, official_first=False, anchor="", skip=None
    ):
        order.append("web")
        seen_want.append(want)
        return [_photo("https://web/1.jpg", "网页"), _photo("https://web/2.jpg", "网页")], "", None

    monkeypatch.setattr(_webimg, "find_more_photos", _more)

    photos, note, link = travel._spot_photos_at_point(
        "深圳湾公园", "深圳", "", want=5
    )

    assert len(photos) == 5
    assert order == ["amap", "web"], "高德先补，网页后补"
    assert [p["source"] for p in photos] == [
        "百度百科",
        "高德地图",
        "高德地图",
        "网页",
        "网页",
    ]
    assert photos[0]["source"] == "百度百科", "首图必须还是原链路那张"
    assert note == "" and link is None
    # 网页这一层只补剩下的 2 张，不是整批 5 张
    assert seen_want == [2]


def test_amap_does_not_take_more_than_two_shots(monkeypatch):
    """高德 photos[] 有六张也最多拿两张 —— 一个节点不许把整组占满。"""
    monkeypatch.setattr(travel, "_visual_ok", lambda url, demand=None: (True, "", f"/assets/{url[-1]}.jpg", {}))
    monkeypatch.setattr(
        travel._amap,
        "poi_search",
        lambda query, region, page_size=3: (
            {
                "status": 0,
                "data": [
                    {
                        "title": "深圳湾公园",
                        "photos": [f"https://amap/{i}.jpg" for i in range(6)],
                    }
                ],
            },
            "",
        ),
    )

    photos = travel._amap_more_photos("深圳湾公园", "深圳", None, limit=5)

    assert len(photos) == travel._MAX_PHOTOS_PER_SOURCE == 2


def test_first_picture_from_amap_consumes_one_of_its_two_slots(monkeypatch):
    """首图本身来自高德时，这一层只剩一张额度 —— 否则同一个来源会出现三张。"""
    monkeypatch.setattr(
        travel, "_spot_photo_ex", lambda *a, **k: (_photo("https://amap/0.jpg"), "", None)
    )
    quotas: list[int] = []

    def _amap(subject, city, demand, *, limit=2, skip=None, parent=""):
        quotas.append(limit)
        return []

    monkeypatch.setattr(travel, "_amap_more_photos", _amap)
    monkeypatch.setattr(_webimg, "find_more_photos", lambda *a, **k: ([], "", None))

    travel._spot_photos_at_point("深圳湾公园", "深圳", "", want=5)

    assert quotas == [1]


def test_multi_shot_says_how_many_when_it_cannot_fill(monkeypatch):
    """凑不满就明说凑到几张 —— 模型会照抄这句话，不许写成"都在这儿了"。"""
    monkeypatch.setattr(
        travel, "_spot_photo_ex", lambda *a, **k: (_photo("https://baike/1.jpg"), "", None)
    )
    monkeypatch.setattr(travel, "_amap_more_photos", lambda *a, **k: [])
    monkeypatch.setattr(_webimg, "find_more_photos", lambda *a, **k: ([], "", None))

    photos, note, _link = travel._spot_photos_at_point("某小湖", "深圳", "", want=5)

    assert len(photos) == 1
    assert "只凑到 1 张" in note and "5 张" in note


# ----------------------------------------------------------------------
# 2b) 单点“更多图片”（2026-12-17）：目标 10 张，宽模式只给这一个场景
# ----------------------------------------------------------------------


def test_single_point_more_images_asks_web_for_wide_mode(monkeypatch):
    monkeypatch.setattr(
        travel, "_spot_photo_ex", lambda *a, **k: (_photo("https://baike/1.jpg", "百度百科"), "", None)
    )
    monkeypatch.setattr(travel, "_amap_more_photos", lambda *a, **k: [])
    calls: list[dict] = []

    def _more(name, city="", **k):
        calls.append(k)
        return [_photo(f"https://web/{i}.jpg", "网页") for i in range(9)], "", None

    monkeypatch.setattr(_webimg, "find_more_photos", _more)

    photos, note, link = travel._spot_photos_at_point("市民中心", "深圳", "", want=10)

    assert len(photos) == 10
    assert calls[0]["want"] == 9
    assert calls[0].get("wide") is True
    assert note == "" and link is None


def test_single_point_more_images_passes_wide_cap_to_amap(monkeypatch):
    """want=10 时高德同源上限从 2 放到 4（首图不是高德时最多补 4 张）。"""
    monkeypatch.setattr(
        travel, "_spot_photo_ex", lambda *a, **k: (_photo("https://baike/1.jpg", "百度百科"), "", None)
    )
    seen: dict = {}

    def _amap(subject, city, demand, **k):
        seen.update(k)
        return []

    monkeypatch.setattr(travel, "_amap_more_photos", _amap)
    monkeypatch.setattr(_webimg, "find_more_photos", lambda *a, **k: ([], "", None))

    travel._spot_photos_at_point("市民中心", "深圳", "", want=10)

    assert seen.get("cap") == travel._MULTI_PHOTOS_PER_SOURCE == 4
    assert seen.get("limit") == 4


def test_amap_more_photos_honours_widened_cap(monkeypatch):
    monkeypatch.setattr(
        travel,
        "_visual_ok",
        lambda url, demand=None: (True, "", f"/assets/{url[-1]}.jpg", {}),
    )
    monkeypatch.setattr(
        travel._amap,
        "poi_search",
        lambda query, region, page_size=3: (
            {
                "status": 0,
                "data": [
                    {
                        "title": "市民中心",
                        "photos": [f"https://amap/{i}.jpg" for i in range(8)],
                    }
                ],
            },
            "",
        ),
    )

    photos = travel._amap_more_photos("市民中心", "深圳", None, limit=8, cap=4)

    assert len(photos) == 4


# ----------------------------------------------------------------------
# 3) 多张不等于放宽判据
# ----------------------------------------------------------------------


def test_multi_shot_hands_over_the_link_when_the_first_pass_says_ambiguous(monkeypatch):
    """原链路说"帖里多图分不清"时，多要几张不能变成"随便挑几张凑数"。"""
    link = {"url": "https://x/p.html", "title": "某地随手拍", "count": 3, "reason": "multiple_images"}
    monkeypatch.setattr(
        travel, "_spot_photo_ex", lambda *a, **k: (None, "网页图片：一页定不下", link)
    )
    monkeypatch.setattr(
        travel, "_amap_more_photos", lambda *a, **k: pytest.fail("不该去补图")
    )
    monkeypatch.setattr(
        _webimg, "find_more_photos", lambda *a, **k: pytest.fail("不该去补图")
    )

    photos, note, got = travel._spot_photos_at_point("某地", "深圳", "", want=5)

    assert photos == [] and got is link
    assert "定不下" in note


# ----------------------------------------------------------------------
# 4) 网页层的「多机位」入口：每页最多两张、累计四张（首图另算）
# ----------------------------------------------------------------------


def test_find_more_photos_takes_two_per_page_and_four_in_total(monkeypatch):
    monkeypatch.setattr(_webimg, "find_more_photos", _REAL_FIND_MORE)
    # 图搜这一层单独有用例；这里只验翻页路径的上限，关掉图搜别联网。
    monkeypatch.setattr(_webimg, "_bing_images", lambda query: [])
    pages = ["https://a.example/1", "https://b.example/2", "https://c.example/3"]
    monkeypatch.setattr(_webimg, "_candidate_pages", lambda *a, **k: pages)
    calls: list[tuple[str, int]] = []

    def _page(page, name, *, demand=None, limit=2, browser=False, skip=None):
        calls.append((page, limit))
        return [_photo(f"{page}#{i}") for i in range(3)]

    monkeypatch.setattr(_webimg, "_photos_from_page", _page)

    photos, note, link = _webimg.find_more_photos("某地", "深圳", want=5)

    assert len(photos) == _webimg._MULTI_MAX == 4, "一页两张，累计四张"
    assert calls and calls[0][1] == 2
    assert note == "" and link is None


def test_find_more_photos_widens_candidate_pool_beyond_twelve(monkeypatch):
    """「更多图片」候选池 24 条：跳过前 13 张已看过的，还能拿到后面帖子那张。"""
    items = [
        {
            "src": f"https://cdn.example.com/p{i}.jpg",
            "title": "深圳湾公园",
            "page": f"https://news.example.com/p{i}",
        }
        for i in range(14)
    ]
    seen_limits: list[int] = []

    def fake_pick(items_arg, name, city, *, limit, anchor):
        seen_limits.append(limit)
        return items_arg[:limit]

    def fake_many(group, name, page, demand, limit, skip=None):
        for item in group:
            src = str(item.get("src") or "")
            if skip and src in skip:
                continue
            return [dict(_photo(src), page=page)]
        return []

    monkeypatch.setattr(_webimg, "_image_items", lambda q, **k: items)
    monkeypatch.setattr(_webimg, "_pick_with_tiers", fake_pick)
    monkeypatch.setattr(_webimg, "_photos_from_many", fake_many)
    skip = {f"https://cdn.example.com/p{i}.jpg" for i in range(13)}

    photos = _webimg._from_search_many(
        "深圳湾公园", "深圳湾公园", "深圳", want=1, skip=skip
    )

    assert seen_limits == [_webimg._MORE_SEARCH_LIMIT]
    assert [photo["url"] for photo in photos] == ["/assets/spots/p13.jpg"]


def test_from_search_many_wide_merges_queries_and_takes_four_per_page(monkeypatch):
    """宽模式：两句查询都跑、优先浏览器图搜、每页最多 4 张、候选池 60。"""
    queries: list[tuple[str, dict]] = []
    monkeypatch.setattr(_webimg, "_looks_institutional", lambda *a, **k: False)

    def _items(query, **k):
        queries.append((query, k))
        return [
            {
                "src": f"https://cdn.example.com/{query}/{i}.jpg",
                "title": "深圳市民中心",
                "page": f"https://news.example.com/{query}/{i}",
            }
            for i in range(2)
        ]

    monkeypatch.setattr(_webimg, "_image_items", _items)
    page_limits: list[int] = []
    pick_limits: list[int] = []

    def fake_pick(items, name, city, *, limit, anchor):
        pick_limits.append(limit)
        return items

    monkeypatch.setattr(_webimg, "_pick_with_tiers", fake_pick)

    def _many(group, name, page, demand, limit, skip=None):
        page_limits.append(limit)
        return [dict(_photo(group[0]["src"]), page=page)]

    monkeypatch.setattr(_webimg, "_photos_from_many", _many)

    photos = _webimg._from_search_many(
        "深圳市民中心", "市民中心", "深圳", want=10, wide=True
    )

    assert [q for q, _ in queries] == ["深圳市民中心", "市民中心"]
    assert all(k.get("prefer_browser") is True for _, k in queries)
    assert pick_limits == [_webimg._WIDE_SEARCH_LIMIT, _webimg._WIDE_SEARCH_LIMIT]
    assert page_limits and set(page_limits) == {_webimg._MULTI_PAGE_LIMIT}
    assert len(photos) == 4


def test_find_more_photos_wide_mode_can_fill_ten(monkeypatch):
    """宽模式翻页路径：每页 4 张、最多看 ``_MULTI_PAGES_WIDE`` 页。"""
    monkeypatch.setattr(_webimg, "_image_items", lambda *a, **k: [])
    pages = [f"https://a.example/{i}" for i in range(6)]
    monkeypatch.setattr(_webimg, "_candidate_pages", lambda *a, **k: pages)
    limits: list[int] = []

    def _page(page, name, *, demand=None, limit=2, browser=False, skip=None):
        limits.append(limit)
        return [
            dict(_photo(f"{page}#{i}"), page=page) for i in range(min(limit, 3))
        ]

    monkeypatch.setattr(_webimg, "_photos_from_page", _page)

    photos, note, link = _REAL_FIND_MORE(
        "市民中心", "深圳", want=10, wide=True
    )

    assert len(photos) == 10
    assert note == "" and link is None
    assert limits and set(limits) == {_webimg._MULTI_PAGE_LIMIT}


def test_find_more_photos_falls_back_to_the_blocked_link(monkeypatch):
    """网页层一张都拿不到时，仍然走"打不开的链接"这一档，不静默返回空。"""
    monkeypatch.setattr(_webimg, "find_more_photos", _REAL_FIND_MORE)

    def _pages(query, name="", limit=3, link_pool=None, anchor=""):
        if link_pool is not None:
            link_pool.append("https://zhuanlan.zhihu.com/p/1")
        return ["https://zhuanlan.zhihu.com/p/1"]

    monkeypatch.setattr(_webimg, "_candidate_pages", _pages)
    monkeypatch.setattr(_webimg, "_photos_from_page", lambda *a, **k: [])

    photos, note, link = _webimg.find_more_photos("某地", "深圳", want=2)

    assert photos == []
    assert link is not None and link["reason"] == "blocked"
    assert "打不开" in note


# ----------------------------------------------------------------------
# 5) 整条工具：多张要能真的出现在 payload 里，且数量与 notes 对得上
# ----------------------------------------------------------------------


def test_payload_carries_all_pictures_of_one_place(tmp_path, monkeypatch):
    monkeypatch.setattr(_images, "ASSET_DIR", tmp_path)
    monkeypatch.setattr(
        travel,
        "_spot_photos_ex",
        lambda name, city="", theme="", want=1, parent="": (
            [_photo(f"https://x/{i}.jpg") for i in range(want)],
            "",
            None,
        ),
    )

    payload = json.loads(travel.spot_photos("深圳湾公园", "深圳", count=5))

    assert len(payload["photos"]) == 5
    assert all(p["name"] == "深圳湾公园" for p in payload["photos"])
    assert len({p["markdown"] for p in payload["photos"]}) == 5


def test_web_top_up_pictures_carry_their_markdown(monkeypatch):
    """网页补来的图必须带 `markdown` —— `_webimg` 只管"图能不能用"，不拼语法。

    少这一行，模型拿到的是一条没有 `markdown` 的图、照着别处拼地址，或者干脆
    不贴（2026-11-12 实测抛 KeyError 才发现）。
    """
    monkeypatch.setattr(
        travel, "_spot_photo_ex", lambda *a, **k: (_photo("https://baike/1.jpg"), "", None)
    )
    monkeypatch.setattr(travel, "_amap_more_photos", lambda *a, **k: [])
    monkeypatch.setattr(
        _webimg,
        "find_more_photos",
        lambda *a, **k: (
            [
                {
                    "url": "/assets/spots/web1.jpg",
                    "origin": "https://web/1.jpg",
                    "source": "网页（example.com）",
                }
            ],
            "",
            None,
        ),
    )

    photos, _note, _link = travel._spot_photos_at_point("某地", "深圳", "", want=3)

    assert len(photos) == 2
    assert all(p.get("markdown") for p in photos)
    assert photos[1]["markdown"] == "![某地](/assets/spots/web1.jpg)"


# ----------------------------------------------------------------------
# 5) 校内具体场景：馆/楼走官网（并且开浏览器），湖/广场仍走图搜
# ----------------------------------------------------------------------


def test_a_hall_inside_a_campus_falls_back_to_web_after_official(monkeypatch):
    """「深圳技术大学图书馆」官网只给出一张时，仍要回落通用图搜补图。

    2026-12-17：原 public 路线的「只认官网」分支已删除 —— 实测
    lib.sztu.edu.cn 是 JS 单页，浏览器每页 0 张，卡着不回落的结果是每次
    「更多图片」都只剩首图（自助还书机），还会被复用成"还是前面那张"。
    首图仍由 ``_spot_photo_ex``（官网优先）给出，官网不够再由网页层补。
    """
    first = _photo("https://lib/1.jpg", "网页")
    monkeypatch.setattr(travel, "_spot_photo_ex", lambda *a, **k: (first, "", None))
    monkeypatch.setattr(travel, "_amap_more_photos", lambda *a, **k: [])
    called: list[tuple] = []

    def fake_more(name, city="", *, want=1, demand=None, anchor="", skip=None, **kw):
        called.append((name, want, bool(kw.get("wide"))))
        return ([_photo("https://web/2.jpg", "网页")], "", None)

    monkeypatch.setattr(_webimg, "find_more_photos", fake_more)

    photos, _note, link = travel._spot_photos_at_point(
        "深圳技术大学图书馆", "深圳", "", want=2
    )

    assert called == [("深圳技术大学图书馆", 1, False)]
    assert [p["origin"] for p in photos] == ["https://lib/1.jpg", "https://web/2.jpg"]
    assert link is None


def test_a_lake_inside_a_campus_still_uses_image_search(monkeypatch):
    """「湖畔」是校园景物、没有自己的站点 —— 仍走图搜，不硬拉官网。

    实测相反方向：官网检索「深圳技术大学 湖畔」命中的是新材料学院的
    「湖畔新楼」，那是另一栋楼；学生拍的湖在图搜里反而更准。
    """
    monkeypatch.setattr(travel, "_spot_photo_ex", lambda *a, **k: (None, "", None))
    monkeypatch.setattr(
        _webimg, "find_official_photos", lambda *a, **k: pytest.fail("湖不该只认官网")
    )
    monkeypatch.setattr(
        _webimg,
        "find_more_photos",
        lambda name, city="", *, want=1, demand=None, anchor="", skip=None: (
            [_photo("https://web/lake.jpg", "网页")],
            "",
            None,
        ),
    )

    photos, _note, link = travel._spot_photos_at_point(
        "深圳技术大学湖畔", "深圳", "", want=1
    )

    assert len(photos) == 1 and link is None


def test_the_building_split_only_looks_at_the_object_word(monkeypatch):
    """判据看对象词，不看整串名字：「深圳大学」本身不是"一栋楼"。"""
    assert travel._is_building_scene("深圳技术大学图书馆") is True
    assert travel._is_building_scene("故宫太和殿") is True
    assert travel._is_building_scene("深圳技术大学湖畔") is False
    assert travel._is_building_scene("深圳技术大学") is False


def test_a_shown_picture_is_not_served_again_when_asking_for_more(monkeypatch):
    """用户说"再来些"时，上一轮那张要**在选图阶段**就被跳过。

    旧实现是"先全部取回、再按内容哈希过滤"，结果同样那几张被逐张丢弃，
    最后一张不剩 —— 用户看到的是"没有新的了"。
    """
    shown = _photo("https://web/old.jpg", "网页")
    travel.reset_shown_cache()
    travel._remember_shown(travel._photo_key(shown), "https://web/old.jpg")

    seen_skip: list[set] = []
    monkeypatch.setattr(travel, "_spot_photo_ex", lambda *a, **k: (None, "", None))
    monkeypatch.setattr(
        _webimg,
        "find_more_photos",
        lambda name, city="", *, want=1, demand=None, anchor="", skip=None: (
            seen_skip.append(set(skip or ()))
            or ([_photo("https://web/new.jpg", "网页")], "", None)
        ),
    )

    photos, _note, _link = travel._spot_photos_at_point("故宫", "北京", "", want=1)

    assert "https://web/old.jpg" in seen_skip[0], "上一轮的原址必须进跳过集合"
    assert [p["origin"] for p in photos] == ["https://web/new.jpg"]


# ----------------------------------------------------------------------
# 5) 校内具体场景：馆/楼走官网（并且开浏览器），湖/广场仍走图搜
# ----------------------------------------------------------------------


def test_a_hall_inside_a_campus_falls_back_to_web_after_official(monkeypatch):
    """「深圳技术大学图书馆」官网只给出一张时，仍要回落通用图搜补图。

    2026-12-17：原 public 路线的「只认官网」分支已删除 —— 实测
    lib.sztu.edu.cn 是 JS 单页，浏览器每页 0 张，卡着不回落的结果是每次
    「更多图片」都只剩首图（自助还书机），还会被复用成"还是前面那张"。
    首图仍由 ``_spot_photo_ex``（官网优先）给出，官网不够再由网页层补。
    """
    first = _photo("https://lib/1.jpg", "网页")
    monkeypatch.setattr(travel, "_spot_photo_ex", lambda *a, **k: (first, "", None))
    monkeypatch.setattr(travel, "_amap_more_photos", lambda *a, **k: [])
    called: list[tuple] = []

    def fake_more(name, city="", *, want=1, demand=None, anchor="", skip=None, **kw):
        called.append((name, want, bool(kw.get("wide"))))
        return ([_photo("https://web/2.jpg", "网页")], "", None)

    monkeypatch.setattr(_webimg, "find_more_photos", fake_more)

    photos, _note, link = travel._spot_photos_at_point(
        "深圳技术大学图书馆", "深圳", "", want=2
    )

    assert called == [("深圳技术大学图书馆", 1, False)]
    assert [p["origin"] for p in photos] == ["https://lib/1.jpg", "https://web/2.jpg"]
    assert link is None


def test_a_lake_inside_a_campus_still_uses_image_search(monkeypatch):
    """「湖畔」是校园景物、没有自己的站点 —— 仍走图搜，不硬拉官网。

    实测相反方向：官网检索「深圳技术大学 湖畔」命中的是新材料学院的
    「湖畔新楼」，那是另一栋楼；学生拍的湖在图搜里反而更准。
    """
    monkeypatch.setattr(travel, "_spot_photo_ex", lambda *a, **k: (None, "", None))
    monkeypatch.setattr(
        _webimg, "find_official_photos", lambda *a, **k: pytest.fail("湖不该只认官网")
    )
    monkeypatch.setattr(
        _webimg,
        "find_more_photos",
        lambda name, city="", *, want=1, demand=None, anchor="", skip=None: (
            [_photo("https://web/lake.jpg", "网页")],
            "",
            None,
        ),
    )

    photos, _note, link = travel._spot_photos_at_point(
        "深圳技术大学湖畔", "深圳", "", want=1
    )

    assert len(photos) == 1 and link is None


def test_the_building_split_only_looks_at_the_object_word(monkeypatch):
    """判据看对象词，不看整串名字：「深圳大学」本身不是"一栋楼"。"""
    assert travel._is_building_scene("深圳技术大学图书馆") is True
    assert travel._is_building_scene("故宫太和殿") is True
    assert travel._is_building_scene("深圳技术大学湖畔") is False
    assert travel._is_building_scene("深圳技术大学") is False


def test_a_shown_picture_is_not_served_again_when_asking_for_more(monkeypatch):
    """用户说"再来些"时，上一轮那张要**在选图阶段**就被跳过。

    旧实现是"先全部取回、再按内容哈希过滤"，结果同样那几张被逐张丢弃，
    最后一张不剩 —— 用户看到的是"没有新的了"。
    """
    shown = _photo("https://web/old.jpg", "网页")
    travel.reset_shown_cache()
    travel._remember_shown(travel._photo_key(shown), "https://web/old.jpg")

    seen_skip: list[set] = []
    monkeypatch.setattr(travel, "_spot_photo_ex", lambda *a, **k: (None, "", None))
    monkeypatch.setattr(
        _webimg,
        "find_more_photos",
        lambda name, city="", *, want=1, demand=None, anchor="", skip=None: (
            seen_skip.append(set(skip or ()))
            or ([_photo("https://web/new.jpg", "网页")], "", None)
        ),
    )

    photos, _note, _link = travel._spot_photos_at_point("故宫", "北京", "", want=1)

    assert "https://web/old.jpg" in seen_skip[0], "上一轮的原址必须进跳过集合"
    assert [p["origin"] for p in photos] == ["https://web/new.jpg"]


# ----------------------------------------------------------------------
# 6) 「已展示」的口径与"再要一次"的行为（2026-11-16）
# ----------------------------------------------------------------------


def test_picture_returned_but_not_pasted_is_offered_again(monkeypatch):
    """工具返回过、但正文没贴 = 用户没看到：下一轮必须还能给。"""
    from agent_harness import photo_shown

    photo_shown.begin([("assistant", "深圳两天这样排：第一天…（正文里没有图）")])
    try:
        monkeypatch.setattr(
            travel,
            "_spot_photos_ex",
            lambda name, city="", theme="", want=1, parent="": (
                [_photo("https://x/a.jpg")], "", None
            ),
        )
        payload = json.loads(travel.spot_photos("深圳湾公园", "深圳"))
        assert len(payload["photos"]) == 1
        assert not payload.get("skipped")
    finally:
        photo_shown.end()


def test_picture_pasted_in_the_answer_is_skipped_next_turn(monkeypatch):
    """正文真的贴过，才算看过；下一轮按 skipped 处理。"""
    from agent_harness import photo_shown

    photo_shown.begin([("assistant", "![深圳湾公园](/assets/spots/a.jpg)")])
    try:
        monkeypatch.setattr(
            travel,
            "_spot_photos_ex",
            lambda name, city="", theme="", want=1, parent="": (
                [_photo("https://x/a.jpg")], "", None
            ),
        )
        payload = json.loads(travel.spot_photos("深圳湾公园", "深圳"))
        assert payload["photos"] == []
        assert payload["skipped"] == ["深圳湾公园"]
    finally:
        photo_shown.end()


def test_repeat_single_searches_two_but_delivers_one(monkeypatch):
    """repeat + 单点 + count=1：内部多搜一张找角度，交付仍是一张。"""
    seen: dict[str, int] = {}

    def _ex(name, city="", theme="", want=1, parent=""):
        seen["want"] = want
        return [_photo("https://x/new.jpg")], "", None

    monkeypatch.setattr(travel, "_spot_photos_ex", _ex)
    payload = json.loads(travel.spot_photos("深圳湾公园", "深圳", repeat=True))

    assert seen["want"] == 2
    assert len(payload["photos"]) == 1


def test_repeat_marks_reused_when_the_same_picture_comes_back(monkeypatch):
    old = _photo("https://x/old.jpg")
    travel.reset_shown_cache()
    travel._remember_shown(travel._photo_key(old), "https://x/old.jpg", "old.jpg")
    with travel._shown_lock:
        for key in list(travel._shown_at):
            travel._shown_at[key] -= 300

    monkeypatch.setattr(travel, "_spot_photos_ex", lambda *a, **k: ([old], "", None))
    payload = json.loads(travel.spot_photos("深圳湾公园", "深圳", repeat=True))

    assert len(payload["photos"]) == 1
    assert payload["photos"][0].get("reused") is True
    assert payload["reused"] == ["深圳湾公园"]


def test_repeat_falls_back_to_reuse_instead_of_saying_not_found(monkeypatch):
    """选图层把旧角度全跳过时，回退复用原图 —— 不能报"没找到"。"""
    old = _photo("https://x/old.jpg")
    travel.reset_shown_cache()
    travel._remember_shown(travel._photo_key(old), "https://x/old.jpg", "old.jpg")
    with travel._shown_lock:
        for key in list(travel._shown_at):
            travel._shown_at[key] -= 300

    monkeypatch.setattr(travel, "_spot_photos_ex", lambda *a, **k: ([], "", None))
    monkeypatch.setattr(travel, "_spot_photo_ex", lambda *a, **k: (old, "", None))
    payload = json.loads(travel.spot_photos("深圳湾公园", "深圳", repeat=True))

    assert len(payload["photos"]) == 1
    assert not payload.get("skipped")
    assert not payload.get("missing")
    assert "深圳湾公园" in payload.get("reused", [])
