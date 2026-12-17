"""图片去重、同名消歧、网页实拍兜底 —— 三条"用户真的会踩到"的路径。

对应 2026-11-08 的反馈：

1. 同一张图连着出现两次（问完"香港景点"再单独问"维多利亚港"）；
2. 问"星光大道"拿到的是**央视同名节目**的 Logo；
3. 问"港大本部大楼 / 陆佑堂内部"这类细节场景，百科根本没图。
"""

from __future__ import annotations

import json

import pytest

from agent_harness.tools import _baike, _images, _vision, _webimg, travel

IMAGE_URL = "https://bkimg.cdn.bcebos.com/pic"

#: 一张"普通实景照片"的视觉标签。方案A 之后每个下载点都会过这道闸，
#: 无标签（``{}``）等于未判定、放行；这里给的是"确实看清了是照片"。
PHOTO_TAGS = {
    "kind": "photo",
    "water": "none",
    "water_share": 0.0,
    "time": "day",
    "scene": "outdoor",
    "color": "color",
    "confidence": 0.9,
}

#: conftest 的 autouse 夹具会把 ``find_photos`` 换成空实现（防联网）。
#: 这里留一份原函数，给"要验证真实逻辑"的用例装回去。
_REAL_FIND_PHOTOS = _webimg.find_photos
_REAL_STATIC_PAGE_IMAGES = _webimg._static_page_images


@pytest.fixture
def real_find_photos(monkeypatch):
    monkeypatch.setattr(_webimg, "find_photos", _REAL_FIND_PHOTOS)
    return _REAL_FIND_PHOTOS


def _fake_lookup(mapping):
    """按词条名返回预设结果，模拟百科"精确匹配"的行为。"""

    def lookup(keyword, **_kwargs):
        return mapping.get(keyword), None

    return lookup


def _pic(width: int, height: int, suffix: str) -> dict:
    return {
        "url": f"{IMAGE_URL}/{suffix}.jpg",
        "width": width,
        "height": height,
        "summary": True,
    }


# ----------------------------------------------------------------------
# 1) 同名消歧：城市前缀的那条更像"地方"
# ----------------------------------------------------------------------


def test_lookup_best_prefers_city_prefixed_lemma(monkeypatch):
    """`星光大道` 是央视节目，`香港星光大道` 才是海滨长廊。

    纯函数层面的证据：两条候选都在，选中的必须是带城市那条。
    """
    monkeypatch.setattr(
        _baike,
        "lookup",
        _fake_lookup(
            {
                "星光大道": {"title": "星光大道", "image": _pic(2000, 2000, "cctv")},
                "香港星光大道": {
                    "title": "香港星光大道",
                    "image": _pic(4240, 2830, "hk"),
                },
            }
        ),
    )

    info, error = _baike.lookup_best("星光大道", "香港")
    assert error is None
    assert info["title"] == "香港星光大道"


def test_lookup_best_without_city_keeps_exact_match(monkeypatch):
    monkeypatch.setattr(
        _baike,
        "lookup",
        _fake_lookup({"星光大道": {"title": "星光大道", "image": _pic(2000, 2000, "cctv")}}),
    )
    info, _error = _baike.lookup_best("星光大道")
    assert info["title"] == "星光大道"


def test_lookup_best_penalises_non_place_titles(monkeypatch):
    """标题里带"节目/电视剧"字样的，就算带城市也不该赢。"""
    monkeypatch.setattr(
        _baike,
        "lookup",
        _fake_lookup(
            {
                "星光大道": {"title": "星光大道", "image": _pic(1600, 900, "cctv")},
                "香港星光大道": {
                    "title": "星光大道（香港节目）",
                    "image": _pic(4240, 2830, "bad"),
                },
            }
        ),
    )
    info, _error = _baike.lookup_best("星光大道", "香港")
    assert info["title"] == "星光大道"


def test_lookup_best_returns_none_when_nothing_found(monkeypatch):
    monkeypatch.setattr(_baike, "lookup", _fake_lookup({}))
    info, error = _baike.lookup_best("本部大楼", "香港")
    assert info is None and error is None


# ----------------------------------------------------------------------
# 2) 图片去重：短时间不给同一张
# ----------------------------------------------------------------------


def _patch_photo(monkeypatch, url: str = f"{IMAGE_URL}/west-lake.jpg"):
    monkeypatch.setattr(
        _baike, "lookup", _fake_lookup({})
    )  # lookup_best 也走 lookup
    monkeypatch.setattr(
        _baike,
        "lookup_best",
        lambda keyword, city="", **_kw: (
            {"title": keyword, "image": _pic(1600, 900, "west-lake")},
            None,
        ),
    )
    monkeypatch.setattr(
        _images, "localize", lambda *_a, **_k: ("/assets/spots/abc.jpg", None)
    )


def test_second_call_skips_the_same_picture(monkeypatch):
    _patch_photo(monkeypatch)

    first = json.loads(travel.spot_photos("西湖", "杭州"))
    assert len(first["photos"]) == 1

    # 同一轮里立刻再问一次：还没过宽限期，仍然给（模型常先 poi_info 再 spot_photos）
    second = json.loads(travel.spot_photos("西湖", "杭州"))
    assert len(second["photos"]) == 1


def test_repeat_after_grace_window_is_skipped(monkeypatch):
    _patch_photo(monkeypatch)
    travel.spot_photos("西湖", "杭州")

    # 把记录往前拨 5 分钟，模拟"上一条回复里刚展示过"
    with travel._shown_lock:
        for key in list(travel._shown_at):
            travel._shown_at[key] -= 300

    payload = json.loads(travel.spot_photos("西湖", "杭州"))
    assert payload["photos"] == []
    assert payload["skipped"] == ["西湖"]
    assert "already shown" in payload["hint"]


def test_repeat_flag_forces_the_picture_back(monkeypatch):
    _patch_photo(monkeypatch)
    travel.spot_photos("西湖", "杭州")
    with travel._shown_lock:
        for key in list(travel._shown_at):
            travel._shown_at[key] -= 300

    payload = json.loads(travel.spot_photos("西湖", "杭州", repeat=True))
    assert len(payload["photos"]) == 1


def test_dedup_key_is_the_original_url(monkeypatch):
    """同一张图换个本地文件名也算重复 —— 按原图地址记，不按落盘路径。"""
    _patch_photo(monkeypatch)
    travel.spot_photos("西湖", "杭州")
    with travel._shown_lock:
        for key in list(travel._shown_at):
            travel._shown_at[key] -= 300
    assert travel._seen_recently(f"{IMAGE_URL}/west-lake.jpg", 0) is True


# ----------------------------------------------------------------------
# 3) 网页实拍兜底
# ----------------------------------------------------------------------


def test_pick_images_filters_icons_and_banners():
    raw = [
        {"src": "https://cdn.example.com/logo.png", "w": 800, "h": 600},  # 站标
        {"src": "https://cdn.example.com/tiny.png", "w": 120, "h": 90},  # 缩略图
        {"src": "https://cdn.example.com/banner.jpg", "w": 3000, "h": 300},  # 过长
        {"src": "https://cdn.example.com/photo1.jpg", "w": 1600, "h": 900},  # 入选
        {"src": "https://cdn.example.com/photo2.jpg", "w": 2400, "h": 1600},  # 更大
        {"src": "data:image/png;base64,xxx", "w": 1600, "h": 900},  # data URI
    ]
    picked = _webimg.pick_images(raw)
    assert picked == [
        "https://cdn.example.com/photo2.jpg",
        "https://cdn.example.com/photo1.jpg",
    ]


def test_pick_images_skips_unreadable_hosts():
    raw = [{"src": "https://pic.zhihu.com/a.jpg", "w": 1600, "h": 900}]
    assert _webimg.pick_images(raw) == []


def _bing_item(src: str, title: str, page: str = "", thumb: str = "") -> dict:
    return {"src": src, "title": title, "page": page or "https://p.example.com/a", "thumb": thumb}


def test_pick_search_results_requires_a_real_name_match():
    """标题只沾城市名不算数 —— 否则"深圳自由行攻略"会被当成深圳大学图书馆。"""
    items = [
        _bing_item("https://cdn.example.com/city.jpg", "深圳自由行旅游攻略2026:景点推荐"),
        _bing_item("https://cdn.example.com/lib.jpg", "深圳大学图书馆-中央图书馆"),
    ]
    picked = _webimg.pick_search_results(items, "深圳大学图书馆", "深圳")
    assert [item["src"] for item in picked] == ["https://cdn.example.com/lib.jpg"]


def test_pick_search_results_prefers_the_city_for_same_name_buildings():
    """港大的陆佑堂 vs 中大附中的陆佑堂：靠城市那一分分开。"""
    items = [
        _bing_item("https://cdn.example.com/sysu.jpg", "【国旗下讲话】我们在陆佑堂做实验 | 中山大学附属中学"),
        _bing_item("https://cdn.example.com/hku.jpg", "陆佑堂，香港大学历史上第一栋建筑_凤凰网"),
    ]
    picked = _webimg.pick_search_results(items, "陆佑堂", "香港")
    assert picked[0]["src"] == "https://cdn.example.com/hku.jpg"


def test_pick_search_results_drops_stock_and_share_images():
    items = [
        _bing_item("https://imgs.699pic.com/images/700/711/486.jpg", "香港大学本部大楼 正版图片"),
        _bing_item("https://www.lawyershieh.com/og-image.png", "香港大学本部大楼"),
        _bing_item("https://cdn.example.com/real.jpg", "香港大学本部大楼图册"),
    ]
    picked = _webimg.pick_search_results(items, "香港大学本部大楼", "香港")
    assert [item["src"] for item in picked] == ["https://cdn.example.com/real.jpg"]


def test_find_photos_uses_image_search_first(monkeypatch, real_find_photos):
    monkeypatch.setattr(
        _webimg,
        "_bing_images",
        lambda query: [
            _bing_item("https://cdn.example.com/main.jpg", "香港大学本部大楼图册_360百科")
        ],
    )
    monkeypatch.setattr(
        _images, "localize", lambda *_a, **_k: ("/assets/spots/web.jpg", None)
    )

    photos, error = _webimg.find_photos("本部大楼", "香港")
    assert error == ""
    assert photos[0]["url"] == "/assets/spots/web.jpg"
    assert "网页" in photos[0]["source"]
    assert photos[0]["origin"] == "https://cdn.example.com/main.jpg"


def test_find_photos_falls_back_to_pages_when_search_is_empty(monkeypatch, real_find_photos):
    monkeypatch.setattr(_webimg, "_bing_images", lambda query: [])
    monkeypatch.setattr(
        _webimg,
        "search",
        lambda *_a, **_k: json.dumps(
            {"results": [{"title": "香港大学本部大楼游记", "url": "https://travel.example.com/hku"}]}
        ),
    )
    monkeypatch.setattr(
        _webimg,
        "_static_page_images",
        lambda url, **_k: ([{"src": "https://cdn.example.com/main.jpg", "w": 1600, "h": 900}], ""),
    )
    monkeypatch.setattr(
        _images, "localize", lambda *_a, **_k: ("/assets/spots/web.jpg", None)
    )

    photos, error = _webimg.find_photos("香港大学本部大楼", "香港")
    assert error == ""
    assert photos[0]["origin"] == "https://cdn.example.com/main.jpg"


def test_find_photos_reports_when_nothing_readable(monkeypatch, real_find_photos):
    monkeypatch.setattr(_webimg, "_bing_images", lambda query: [])
    monkeypatch.setattr(_webimg, "search", lambda *_a, **_k: json.dumps({"results": []}))
    photos, error = _webimg.find_photos("某个不存在的地方")
    assert photos == []
    assert "没搜到" in error


def test_spot_photo_falls_back_to_web_when_nothing_else(monkeypatch):
    """百科查不到、也没城市问高德 → 走网页实拍，而不是直接说"没图"。"""
    monkeypatch.setattr(_baike, "lookup_best", lambda *_a, **_k: (None, None))
    monkeypatch.setattr(
        travel._webimg,
        "find_photos",
        lambda *_a, **_k: (
            [
                {
                    "url": "/assets/spots/web.jpg",
                    "source": "网页（example.com）",
                    "origin": "https://cdn.example.com/main.jpg",
                    "caption": "本部大楼",
                    "credit": "图片来自公开网页 example.com",
                }
            ],
            "",
        ),
    )

    photo, note = travel._spot_photo("本部大楼", "")
    assert photo is not None
    assert photo["markdown"] == "![本部大楼](/assets/spots/web.jpg)"
    assert note == ""


def test_spot_photo_still_returns_emblem_when_web_fails(monkeypatch):
    """网页也找不到 → 退回百科徽标（有图总比没图强）。"""
    monkeypatch.setattr(
        _baike,
        "lookup_best",
        lambda *_a, **_k: ({"title": "深圳技术大学", "image": _pic(1864, 2281, "emblem")}, None),
    )
    monkeypatch.setattr(travel._webimg, "find_photos", lambda *_a, **_k: ([], "没有图"))
    monkeypatch.setattr(
        _images, "localize", lambda *_a, **_k: ("/assets/spots/emblem.jpg", None)
    )

    photo, _note = travel._spot_photo("深圳技术大学")
    assert photo["source"] == "百度百科"


# ----------------------------------------------------------------------
# 4) SSRF：任意域名下载只放行公网
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/api/state",
        "http://localhost/x.png",
        "http://10.0.0.5/a.png",
        "http://192.168.1.1/a.png",
    ],
)
def test_localize_rejects_private_hosts_even_with_allow_any(url):
    local, error = _images.localize(url, allow_any=True)
    assert local is None
    assert "not allowed" in error


# ----------------------------------------------------------------------
# 5) 图必须"确定是它"：名称硬校验 + 同帖多图就降级给链接
# ----------------------------------------------------------------------
# 2026-11-10：高德把「深圳技术大学人工智能学院」的机房照当成了「人工湖」；
# 用户同时定了一条尺度：帖子里好几张图时**别挑**，把原帖链接给出来。


@pytest.mark.parametrize(
    ("title", "name", "expected"),
    [
        # 事故本身：公共前缀 8 个字，但"人工湖"不在"人工智能学院"里
        ("深圳技术大学人工智能学院", "深圳技术大学人工湖", False),
        ("深圳大学图书馆(南馆)", "深圳大学图书馆", True),
        ("西湖风景名胜区", "西湖", True),
        ("星光大道", "香港星光大道", True),
        ("陆佑堂", "陆佑堂", True),
        ("深圳大学图书馆", "深大图书馆", False),  # 简称对不上全称，宁可退化成没图
        ("香港大学本部大楼", "香港大学(本部)", True),  # 先去标点才对得上
        # 2026-12-16：高德对「聚龙山生态公园」返回「聚龙山公园」，尾 3 字「态公园」
        # 对不上被误杀 —— 去掉「生态」后同名，应放行；「湿地公园」是另一处，仍拒。
        ("聚龙山公园", "聚龙山生态公园", True),
        ("聚龙山生态公园", "聚龙山公园", True),
        ("聚龙山湿地公园", "聚龙山生态公园", False),
        ("南山森林公园", "南山国家森林公园", True),
        ("聚龙山城市公园", "聚龙山生态公园", False),
    ],
)
def test_name_matches_is_strict_about_poi_names(title, name, expected):
    assert _webimg.name_matches(title, name) is expected


def test_parse_bing_images_keeps_page_and_dedups_by_src():
    """同一篇帖子里的两张图要各自保留（否则数不出"这帖有几张"）。"""
    html = """
    <a class="iusc" m='{"murl":"https://cdn.example.com/a.jpg","purl":"https://post.example.com/p/1","t":"陆佑堂 内景"}'></a>
    <a class="iusc" m='{"murl":"https://cdn.example.com/b.jpg","purl":"https://post.example.com/p/1","t":"陆佑堂 舞台"}'></a>
    <a class="iusc" m='{"murl":"https://cdn.example.com/a.jpg","purl":"https://post.example.com/p/1","t":"重复"}'></a>
    """
    items = _webimg.parse_bing_images(html)
    assert [item["src"] for item in items] == [
        "https://cdn.example.com/a.jpg",
        "https://cdn.example.com/b.jpg",
    ]
    assert {item["page"] for item in items} == {"https://post.example.com/p/1"}


def test_same_post_with_two_images_degrades_to_link(monkeypatch, real_find_photos):
    """同一帖两张候选**都合格** → 仍然不发图，返回原帖链接。

    2026-11-11 加视觉判定之后这条规则没有被取消，只是**先给视觉一次挑选的机会**：
    两张都判成实景照片、都符合需求，那还是"分不清哪张才是它"。
    """
    page = "https://post.example.com/p/1"
    monkeypatch.setattr(
        _webimg,
        "_bing_images",
        lambda query: [
            _bing_item("https://cdn.example.com/a.jpg", "陆佑堂 内景照", page=page),
            _bing_item("https://cdn.example.com/b.jpg", "陆佑堂 舞台照", page=page),
        ],
    )
    monkeypatch.setattr(
        _images,
        "localize",
        lambda *_a, **_k: ("/assets/spots/web.jpg", None),
    )
    monkeypatch.setattr(_vision, "describe", lambda *_a, **_k: dict(PHOTO_TAGS))

    photos, note, link = _webimg.find_photos("陆佑堂", "香港", with_link=True)
    assert photos == []
    assert link["url"] == page
    assert link["count"] == 2
    assert "无法确定" in note


def test_a_map_in_the_same_post_is_skipped_and_the_photo_is_sent(
    monkeypatch, real_find_photos
):
    """同帖两张：一张**手绘平面图**、一张实景照片 → 挑出实景发。

    这是方案A 的核心收益。2026-11-11 用户截图里，深圳大学图书馆给出的正是
    官网那张"校园导览图"：地点没错，但根本不是"图书馆外景"。以前遇到同帖多图
    只能整页作废，现在能凭"画面里到底是什么"把它挑出来。
    """
    page = "https://post.example.com/p/2"
    monkeypatch.setattr(
        _webimg,
        "_bing_images",
        lambda query: [
            _bing_item(
                "https://cdn.example.com/map.jpg", "深圳大学图书馆 导览图", page=page
            ),
            _bing_item(
                "https://cdn.example.com/shot.jpg", "深圳大学图书馆 外景", page=page
            ),
        ],
    )
    paths = iter(["/assets/spots/map.jpg", "/assets/spots/shot.jpg"])

    def _localize(*_args, **_kwargs):
        return next(paths, "/assets/spots/shot.jpg"), None

    monkeypatch.setattr(_images, "localize", _localize)
    tags = {
        "/assets/spots/map.jpg": {
            "kind": "map", "water": "none", "water_share": 0.0,
            "time": "day", "scene": "outdoor", "confidence": 0.95,
        },
        "/assets/spots/shot.jpg": dict(PHOTO_TAGS),
    }
    monkeypatch.setattr(_vision, "describe", lambda local: tags.get(local, {}))

    photos, error, link = _webimg.find_photos("深圳大学图书馆", "深圳", with_link=True)
    assert error == ""
    assert link is None
    assert photos[0]["url"] == "/assets/spots/shot.jpg"


def test_single_image_post_still_sends_photo(monkeypatch, real_find_photos):
    """只有一张候选就照常发 —— 别把"能确定"的情况也一起降级了。"""
    monkeypatch.setattr(
        _webimg,
        "_bing_images",
        lambda query: [_bing_item("https://cdn.example.com/only.jpg", "陆佑堂 内景照")],
    )
    monkeypatch.setattr(
        _images, "localize", lambda *_a, **_k: ("/assets/spots/web.jpg", None)
    )

    photos, error, link = _webimg.find_photos("陆佑堂", "香港", with_link=True)
    assert error == ""
    assert link is None
    assert photos[0]["origin"] == "https://cdn.example.com/only.jpg"


def test_ambiguous_head_post_wins_over_a_later_single_post(monkeypatch, real_find_photos):
    """头名是多图帖就降级，不许"换个帖子猜"——要的是确定，不是尽量给一张。"""
    head = "https://post.example.com/multi"
    monkeypatch.setattr(
        _webimg,
        "_bing_images",
        lambda query: [
            _bing_item("https://cdn.example.com/a.jpg", "陆佑堂 图集", page=head),
            _bing_item("https://cdn.example.com/b.jpg", "陆佑堂 图集", page=head),
            _bing_item("https://cdn.example.com/c.jpg", "陆佑堂", page="https://other.example.com/one"),
        ],
    )
    monkeypatch.setattr(
        _images, "localize", lambda *_a, **_k: ("/assets/spots/web.jpg", None)
    )

    photos, _note, link = _webimg.find_photos("陆佑堂", "香港", with_link=True)
    assert photos == []
    assert link["url"] == head


def test_page_with_two_big_images_degrades_to_link(monkeypatch, real_find_photos):
    """抓帖子兜底同理：页里两张合格大图 → 只给链接。"""
    page = "https://travel.example.com/hku"
    monkeypatch.setattr(_webimg, "_bing_images", lambda query: [])
    monkeypatch.setattr(
        _webimg,
        "search",
        lambda *_a, **_k: json.dumps(
            {"results": [{"title": "陆佑堂游记", "url": page}]}
        ),
    )
    monkeypatch.setattr(
        _webimg,
        "_static_page_images",
        lambda url, **_k: (
            [
                {"src": "https://cdn.example.com/1.jpg", "w": 1600, "h": 900},
                {"src": "https://cdn.example.com/2.jpg", "w": 1600, "h": 900},
            ],
            "",
        ),
    )
    monkeypatch.setattr(
        _images, "localize", lambda *_a, **_k: ("/assets/spots/web.jpg", None)
    )

    photos, _note, link = _webimg.find_photos("陆佑堂", "香港", with_link=True)
    assert photos == []
    assert link["url"] == page


def test_find_photos_default_still_returns_two_tuple(monkeypatch, real_find_photos):
    """老调用方（含测试夹具的桩）只解包两项 —— 默认签名不能变。"""
    monkeypatch.setattr(_webimg, "_bing_images", lambda query: [])
    monkeypatch.setattr(_webimg, "search", lambda *_a, **_k: json.dumps({"results": []}))
    assert len(_webimg.find_photos("某个不存在的地方")) == 2


# ----------------------------------------------------------------------
# 6) 机构官网那一轮：官网才是最早、最全的图源
# ----------------------------------------------------------------------
# 2026-11-11 用户拿深圳技术大学新材料学院官网的《2021年4月30日 湖畔》来问
# "是无法到达这个网页吗"。结论：**页面能抓，是我们从没去问过官网** ——
# 候选页只搜过"游记 图片"，而官网文章几乎不出现在这类查询里。


@pytest.mark.parametrize(
    ("name", "org", "obj"),
    [
        ("深圳技术大学人工湖", "深圳技术大学", "人工湖"),
        ("深圳大学图书馆", "深圳大学", "图书馆"),  # 机构词取"最右且非结尾"
        ("西湖", "", "西湖"),
        ("香港大学本部大楼", "香港大学", "本部大楼"),
    ],
)
def test_split_place_separates_institution_from_the_thing(name, org, obj):
    assert _webimg._split_place(name) == (org, obj)


def test_page_from_another_school_is_rejected():
    """「南宁师范大学师园学院·人工湖」不是深圳技术大学的人工湖。

    实测踩过：只判"对象词出现"，这条会当成目标页，然后把别人学校的湖发出去 ——
    与高德把「人工智能学院」当「人工湖」是同一类错。
    """
    assert not _webimg._page_matches("人工湖-南宁师范大学师园学院", "深圳技术大学人工湖")
    assert _webimg._page_matches("2021年4月30日 湖畔-深圳技术大学-新材料与新能源", "深圳技术大学人工湖")


def test_official_round_learns_the_domain_from_an_irrelevant_page(monkeypatch):
    """官网那条"锦鲤"文章本身不能用，但它把 ``sztu.edu.cn`` 暴露了出来。

    丢了这一步，站内搜索就没有域名可用，官网那一层等于白走。
    """
    target = "https://nmne.sztu.edu.cn/info/1261/3542.htm"

    def fake_search(query, max_results=8):
        if query.startswith("site:sztu.edu.cn"):
            return json.dumps(
                {
                    "results": [
                        {
                            "title": "2024年1月1日鱼跃润湖-深圳技术大学-新材料与新能源",
                            "url": target,
                        }
                    ]
                }
            )
        return json.dumps(
            {
                "results": [
                    {
                        "title": "后勤保障部投放一批锦鲤-深圳技术大学后勤保障部",
                        "url": "https://hq.sztu.edu.cn/info/1038/2225.htm",
                    }
                ]
            }
        )

    monkeypatch.setattr(_webimg, "search", fake_search)
    # 本用例只验"从不相干的页面里学根域"这一件事；正文探测与图搜借召回
    # 另有专门用例，这里都关掉，避免它们联网把别的文章捞进来。
    monkeypatch.setattr(_webimg, "_page_text_has", lambda *a, **k: False)
    monkeypatch.setattr(_webimg, "_bing_images", lambda query: [])
    pages = _webimg._candidate_pages("深圳技术大学人工湖", "深圳技术大学人工湖")
    assert pages == [target]


def test_official_page_with_a_collage_degrades_to_link(monkeypatch, real_find_photos):
    """官网正文图是"多张照片拼成的长条"时，不给图，给这一页的链接。

    实测那页的正文图是 1170×2532 的拼图：既不是单张实拍，也没法指出哪一块是湖。
    按用户 2026-11-10 的约束，这种"分不清"就该给链接，而不是挑一张。
    """
    page = "https://nmne.sztu.edu.cn/info/1261/3542.htm"
    monkeypatch.setattr(_webimg, "_bing_images", lambda query: [])
    monkeypatch.setattr(
        _webimg,
        "search",
        lambda *_a, **_k: json.dumps(
            {
                "results": [
                    {
                        "title": "2024年1月1日鱼跃润湖-深圳技术大学-新材料与新能源",
                        "url": page,
                    }
                ]
            }
        ),
    )
    monkeypatch.setattr(
        _webimg,
        "_static_page_images",
        lambda url, **_k: (
            [{"src": "https://nmne.sztu.edu.cn/__local/x.jpg", "w": 1170, "h": 2532}],
            "",
        ),
    )
    calls: list = []
    monkeypatch.setattr(
        _images,
        "localize",
        lambda *args, **_k: (calls.append(args), ("/assets/spots/x.jpg", None))[1],
    )

    photos, note, link = _webimg.find_photos("深圳技术大学人工湖", "深圳", with_link=True)
    assert photos == []
    assert link["url"] == page
    assert link["reason"] == "official_page"
    assert link["title"] == "2024年1月1日鱼跃润湖"
    assert "拼图" in note
    assert calls == []


def test_administrative_pages_are_not_candidates():
    """采购公示、招标、通知也会带校名和地名，但配图是设计图/表格。"""
    pages = _webimg._collect_pages(
        [
            {
                "title": "湖景餐厅完善工程设计服务-SZTUDY2021020 -深圳技术大学采购与招投标",
                "url": "https://bidding.sztu.edu.cn/info/1.htm",
            }
        ],
        "深圳技术大学人工湖",
        official_only=True,
    )
    assert pages == []


# ----------------------------------------------------------------------
# 7) 机构归属可以由**域名**担保：标题不必复述校名
# ----------------------------------------------------------------------
# 2026-11-11 用户拿深圳技术大学招生网《润园湖》来问"官网有图为什么拿不到"。
# 那篇的标题只有"润园湖"三个字（高校写湖从不写校名），URL 是拼音缩写 + 数字 ID，
# 旧判据要求"机构名出现在标题里"，等于把最好的一张图挡在门外。


def test_official_page_without_the_school_name_is_allowed_once_the_domain_is_known():
    url = "https://zs.sztu.edu.cn/info/1086/4169.htm"
    items = [{"title": "润园湖", "url": url}]

    # 域名还没确认时，标题里既没有校对也没有对象词 → 拒（不能凭"湖"字乱收）
    assert (
        _webimg._collect_pages(items, "深圳技术大学人工湖", official_only=True) == []
    )
    # 域名已被本轮搜索确认属于本机构 → 机构归属由域名担保，标题只要写清景物
    assert _webimg._collect_pages(
        items, "深圳技术大学人工湖", official_only=True, roots=["sztu.edu.cn"]
    ) == [url]


def test_a_foreign_school_domain_is_still_rejected():
    """域名不是本机构的，title 里写全了"人工湖"也不算。"""
    items = [{"title": "人工湖", "url": "https://gxsy.edu.cn/info/1.htm"}]
    assert (
        _webimg._collect_pages(
            items, "深圳技术大学人工湖", official_only=True, roots=["sztu.edu.cn"]
        )
        == []
    )


def test_head_noun_must_sit_at_the_end_of_the_title():
    """「松山湖·网球赛」里有"湖"，但那是场比赛，不是这个湖。

    放宽机构校验之后，同站标题只要含通名就会进来 —— 位置这一条就是拦它的。
    """
    items = [
        {
            "title": "深技大获2024松山湖·科技精英网球赛院士组亚军-深圳技术大学本科招生网",
            "url": "https://zs.sztu.edu.cn/info/1075/4184.htm",
        }
    ]
    assert (
        _webimg._collect_pages(
            items, "深圳技术大学人工湖", official_only=True, roots=["sztu.edu.cn"]
        )
        == []
    )


@pytest.mark.parametrize(
    ("title", "head"),
    [
        ("2024年1月1日鱼跃润湖-深圳技术大学-新材料与新能源", "2024年1月1日鱼跃润湖"),
        ("润园湖", "润园湖"),
        ("C4会堂-深圳技术大学-校园风光", "C4会堂"),
        ("", ""),
    ],
)
def test_title_head_strips_the_section_suffix(title, head):
    assert _webimg._title_head(title) == head


# ----------------------------------------------------------------------
# 8) official_first：官网先问，官网有图就发（多张都合格取第一张），官网给不出图才给链接
# ----------------------------------------------------------------------


def test_official_first_trusts_official_page_with_multiple_valid_photos(
    monkeypatch, real_find_photos
):
    """机构官网图片「绝对可信」（2026-12-17）：一页多张都合格时不再判"分不清"，
    直接按图片面积顺序取第一张，不再降级成链接，也不回落图搜。"""
    page = "https://nmne.sztu.edu.cn/info/1261/3542.htm"
    searched: list[str] = []
    monkeypatch.setattr(_webimg, "_bing_images", lambda q: searched.append(q) or [])
    monkeypatch.setattr(_webimg, "_official_pages", lambda *a, **k: [page])
    monkeypatch.setattr(
        _webimg,
        "_static_page_images",
        lambda url, **_k: (
            [
                {"src": "https://nmne.sztu.edu.cn/a.jpg", "w": 1600, "h": 900},
                {"src": "https://nmne.sztu.edu.cn/b.jpg", "w": 1200, "h": 800},
            ],
            "",
        ),
    )

    monkeypatch.setattr(
        _images,
        "localize",
        lambda *_a, **_k: ("/assets/spots/lake.jpg", None),
    )
    # 两张都判成"有湖面的实景照"——都合格，按官网可信取面积更大的第一张
    monkeypatch.setattr(
        _vision,
        "describe",
        lambda *_a, **_k: {**PHOTO_TAGS, "water": "lake", "water_share": 0.6},
    )

    photos, note, link = _webimg.find_photos(
        "深圳技术大学人工湖", "深圳", with_link=True, official_first=True
    )
    assert link is None
    assert note == ""
    assert len(photos) == 1
    assert photos[0]["origin"] == "https://nmne.sztu.edu.cn/a.jpg"
    assert searched == []  # 官网有图就不会再去游记里碰运气


def test_image_search_on_official_page_takes_first_valid_photo(monkeypatch):
    """图搜命中的页面本身是机构官网时同样「绝对可信」（2026-12-17）。

    本地实测「深圳大学」走的正是这条路：官网检索没命中页面，图搜把官网首页的
    几张图召回来了 —— 以前在 ``_from_search`` 里按"同页多图分不清"降级给链接，
    现在只要是官网页面就取第一张（视觉判定仍逐张过闸）。
    """
    page = "https://www.szu.edu.cn/"
    items = [
        {
            "src": "https://www.szu.edu.cn/a.jpg",
            "title": "深圳大学校园夜景",
            "page": page,
            "thumb": "",
        },
        {
            "src": "https://www.szu.edu.cn/b.jpg",
            "title": "深圳大学校园夜景",
            "page": page,
            "thumb": "",
        },
    ]
    monkeypatch.setattr(_webimg, "_image_items", lambda *a, **k: list(items))
    monkeypatch.setattr(
        _images,
        "localize",
        lambda src, *_a, **_k: ("/assets/spots/" + str(src).rsplit("/", 1)[-1], None),
    )
    monkeypatch.setattr(_vision, "describe", lambda *_a, **_k: dict(PHOTO_TAGS))

    photo, note, link = _webimg._from_search("深圳大学", "深圳大学", "深圳")
    assert link is None
    assert note == ""
    assert photo is not None
    assert photo["origin"] == "https://www.szu.edu.cn/a.jpg"


def test_official_page_still_skips_a_cartoon_and_keeps_the_real_photo(
    monkeypatch, real_find_photos
):
    """「绝对可信」不等于不过闸：官网页面第一张是插画/卡通时仍判否，取后面那张
    实拍；形态闸由 ``_vision.fits`` 逐张判，与"取第一张"不冲突。"""
    page = "https://nmne.sztu.edu.cn/info/1261/3542.htm"
    monkeypatch.setattr(_webimg, "_bing_images", lambda q: [])
    monkeypatch.setattr(_webimg, "_official_pages", lambda *a, **k: [page])
    monkeypatch.setattr(
        _webimg,
        "_static_page_images",
        lambda url, **_k: (
            [
                {"src": "https://nmne.sztu.edu.cn/cartoon.jpg", "w": 1600, "h": 900},
                {"src": "https://nmne.sztu.edu.cn/real.jpg", "w": 1200, "h": 800},
            ],
            "",
        ),
    )
    monkeypatch.setattr(
        _images,
        "localize",
        lambda src, *_a, **_k: ("/assets/spots/" + str(src).rsplit("/", 1)[-1], None),
    )

    lake_tags = {**PHOTO_TAGS, "water": "lake", "water_share": 0.6}

    def fake_describe(path, *_a, **_k):
        if "cartoon" in str(path):
            return {**lake_tags, "kind": "illustration"}
        return dict(lake_tags)

    monkeypatch.setattr(_vision, "describe", fake_describe)

    photos, note, link = _webimg.find_photos(
        "深圳技术大学人工湖", "深圳", with_link=True, official_first=True
    )
    assert link is None
    assert note == ""
    assert len(photos) == 1
    assert photos[0]["origin"] == "https://nmne.sztu.edu.cn/real.jpg"


def test_official_page_still_rejects_daytime_photos_when_night_is_demanded(
    monkeypatch, real_find_photos
):
    """用户要夜景时，官网图照样按需求闸判否：两张全是白天 → 不给图，只交链接。"""
    page = "https://nmne.sztu.edu.cn/info/1261/3542.htm"
    monkeypatch.setattr(_webimg, "_bing_images", lambda q: [])
    monkeypatch.setattr(_webimg, "_official_pages", lambda *a, **k: [page])
    monkeypatch.setattr(
        _webimg,
        "_static_page_images",
        lambda url, **_k: (
            [
                {"src": "https://nmne.sztu.edu.cn/a.jpg", "w": 1600, "h": 900},
                {"src": "https://nmne.sztu.edu.cn/b.jpg", "w": 1200, "h": 800},
            ],
            "",
        ),
    )
    monkeypatch.setattr(
        _images,
        "localize",
        lambda src, *_a, **_k: ("/assets/spots/" + str(src).rsplit("/", 1)[-1], None),
    )
    monkeypatch.setattr(
        _vision,
        "describe",
        lambda *_a, **_k: {
            **PHOTO_TAGS,
            "water": "lake",
            "water_share": 0.6,
            "time": "day",
        },
    )

    photos, note, link = _webimg.find_photos(
        "深圳技术大学人工湖",
        "深圳",
        with_link=True,
        official_first=True,
        demand={"time": "night"},
    )
    assert photos == []
    assert link is not None and link["url"] == page
    assert link["count"] == 2


def test_gov_page_with_two_valid_photos_still_degrades_to_a_link(monkeypatch):
    """政府门户（gov.cn）不是机构自己的官网：即使标题/图片都对得上、两张都合格，
    也不能享"绝对可信取第一张"，仍按多图分不清降级给链接（2026-12-17 收紧）。"""
    page = "https://www.sz.gov.cn/edu/notice/2026.html"
    items = [
        {
            "src": "https://www.sz.gov.cn/img/a.jpg",
            "title": "深圳大学校园开放日",
            "page": page,
            "thumb": "",
        },
        {
            "src": "https://www.sz.gov.cn/img/b.jpg",
            "title": "深圳大学校园开放日",
            "page": page,
            "thumb": "",
        },
    ]
    monkeypatch.setattr(_webimg, "_image_items", lambda *a, **k: list(items))
    monkeypatch.setitem(_webimg._PAGE_TITLES, page, "深圳大学校园开放日")
    monkeypatch.setattr(
        _images,
        "localize",
        lambda src, *_a, **_k: ("/assets/spots/" + str(src).rsplit("/", 1)[-1], None),
    )
    monkeypatch.setattr(_vision, "describe", lambda *_a, **_k: dict(PHOTO_TAGS))

    photo, note, link = _webimg._from_search("深圳大学", "深圳大学", "深圳")
    assert photo is None
    assert link is not None and link["url"] == page
    assert link["count"] == 2
    assert "无法确定" in note


def test_a_similar_school_domain_is_not_trusted_as_the_official_site(monkeypatch):
    """别家学校的官网（sztu.edu.cn）即使混进了本校的图搜标题，也不能通过
    "本机构官网"校验 —— 页面标题写的是「深圳技术大学」，`_org_in` 整串比对
    「深圳大学」不通过（两者最长连续公共片段只有 2 字）。"""
    page = "https://www.sztu.edu.cn/xw/2026.htm"
    items = [
        {
            "src": "https://www.sztu.edu.cn/img/a.jpg",
            "title": "深圳大学校园夜景",
            "page": page,
            "thumb": "",
        },
        {
            "src": "https://www.sztu.edu.cn/img/b.jpg",
            "title": "深圳大学校园夜景",
            "page": page,
            "thumb": "",
        },
    ]
    monkeypatch.setattr(_webimg, "_image_items", lambda *a, **k: list(items))
    monkeypatch.setitem(_webimg._PAGE_TITLES, page, "深圳技术大学新闻网")
    monkeypatch.setattr(
        _images,
        "localize",
        lambda src, *_a, **_k: ("/assets/spots/" + str(src).rsplit("/", 1)[-1], None),
    )
    monkeypatch.setattr(_vision, "describe", lambda *_a, **_k: dict(PHOTO_TAGS))

    photo, note, link = _webimg._from_search("深圳大学", "深圳大学", "深圳")
    assert photo is None
    assert link is not None and link["url"] == page
    assert link["count"] == 2


@pytest.mark.parametrize(
    "page,title,expected",
    [
        ("https://www.szu.edu.cn/", "深圳大学", True),
        ("https://www.szu.edu.cn/xxgk/", "深圳大学 - 学校概况", True),
        ("https://www.sztu.edu.cn/", "深圳技术大学", False),
        ("https://www.sztu.edu.cn/", "深圳技术大学新闻网", False),
        ("https://www.sz.gov.cn/edu/", "深圳大学 - 深圳市教育局", False),
        ("https://www.sz.gov.cn/edu/", "深圳技术大学 - 深圳市教育局", False),
    ],
)
def test_own_official_page_requires_strict_org_name_and_excludes_gov_ports(
    monkeypatch, page, title, expected
):
    """``_own_official_page``：政府门户排除；官网页面标题必须严格含机构全名。

    深圳大学 vs 深圳技术大学：整串出现或漏一字（≥4 字连续），两校互不通过。
    """
    monkeypatch.setitem(_webimg._PAGE_TITLES, page, title)
    assert _webimg._own_official_page(page, "深圳大学") is expected


def test_org_scope_only_treats_real_institutions_as_org_names():
    """机构名校验只对学校/场馆/医院这类机构开；公园/景区不享受"官网绝对可信"。"""
    assert _webimg._org_scope("深圳大学") == "深圳大学"
    assert _webimg._org_scope("深圳技术大学人工湖") == "深圳技术大学"
    assert _webimg._org_scope("深圳大学图书馆") == "深圳大学"
    assert _webimg._org_scope("坪山河湿地公园") == ""
    assert _webimg._org_scope("深圳湾公园") == ""


def test_official_pages_do_not_take_a_gov_portal_or_another_school_as_root_domain(
    monkeypatch,
):
    """官网根域发现要核标题机构名、并排除 gov 门户：问「深圳大学」时结果里
    出现「深圳大学 - 深圳市教育局」（sz.gov.cn）和「深圳技术大学」
    （sztu.edu.cn），两条都不能当成本机构的官网根域。"""
    monkeypatch.setattr(
        _webimg,
        "_search_items",
        lambda *a, **k: [
            {"title": "深圳大学 - 深圳市教育局", "url": "https://www.sz.gov.cn/edu/"},
            {"title": "深圳技术大学", "url": "https://www.sztu.edu.cn/"},
        ],
    )
    pages = _webimg._official_pages("深圳大学", "深圳大学")
    assert pages == []


def test_official_first_falls_through_to_image_search_when_there_is_no_official_page(
    monkeypatch, real_find_photos
):
    monkeypatch.setattr(_webimg, "_official_pages", lambda *a, **k: [])
    monkeypatch.setattr(
        _webimg,
        "_bing_images",
        lambda q: [
            {
                "src": "https://cdn.example.com/lake.jpg",
                "title": "深圳技术大学人工湖实景",
                "page": "https://example.com/p/1",
                "thumb": "",
            }
        ],
    )
    monkeypatch.setattr(
        _images, "localize", lambda *_a, **_k: ("/assets/spots/lake.jpg", None)
    )

    photos, error = _webimg.find_photos("深圳技术大学人工湖", "深圳", official_first=True)
    assert error == ""
    assert photos[0]["url"] == "/assets/spots/lake.jpg"


# ----------------------------------------------------------------------
# 9) 官网原图太大：3MB 硬闸 + 「问一句就缩」的例外
# ----------------------------------------------------------------------
# 深圳技术大学招生网那张润园湖是 10662×5584 / 28MB —— 直接按 3MB 拒掉，
# 等于"官网明明有最好的图，却因为图太清楚拿不到"。


def _big_jpeg() -> bytes:
    """造一张超过 ``MAX_BYTES`` 的真图片（随机像素压不下去）。

    用 PNG 而不是 JPEG：quality=100 的 JPEG 仍会把随机噪点压到 3MB 以下，
    「超限」这个前提就没了。
    """
    import io as _io
    import os as _os

    from PIL import Image

    img = Image.frombytes("RGB", (1400, 1000), _os.urandom(1400 * 1000 * 3))
    buf = _io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _FakeResponse:
    def __init__(self, body: bytes):
        self.status_code = 200
        self.headers = {"Content-Length": str(len(body))}
        self.content = body
        self._body = body
        self.closed = False

    def iter_content(self, chunk_size: int = 64 * 1024):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i : i + chunk_size]

    def close(self):
        self.closed = True


class _FakeSession:
    def __init__(self, response):
        self._response = response

    def get(self, *_a, **_k):
        return self._response


def test_localize_refuses_a_huge_photo_unless_shrink_is_asked(monkeypatch, tmp_path):
    pytest.importorskip("PIL")
    big = _big_jpeg()
    assert len(big) > _images.MAX_BYTES

    monkeypatch.setattr(_images, "ASSET_DIR", tmp_path)
    url = "https://bkimg.cdn.bcebos.com/pic/lake.jpg"

    path, error = _images.localize(url, session=_FakeSession(_FakeResponse(big)))
    assert path is None
    assert "too large" in (error or "")

    path, error = _images.localize(
        url, session=_FakeSession(_FakeResponse(big)), shrink=True
    )
    assert error is None, error
    assert path.startswith("/assets/spots/")
    saved = tmp_path / path.rsplit("/", 1)[-1]
    assert saved.stat().st_size < _images.MAX_BYTES


def test_shrink_caps_the_long_side():
    pytest.importorskip("PIL")
    import io as _io

    from PIL import Image

    small, error = _images._shrink(_big_jpeg())
    assert error == ""
    with Image.open(_io.BytesIO(small)) as img:
        assert max(img.size) <= _images.SHRINK_SIDE


# ----------------------------------------------------------------------
# 7) 三档出口：打不开的页面也给链接（2026-11-11 用户定的兜底）
# ----------------------------------------------------------------------
# 此前 `_usable_page` 用一个 True/False 把「知乎」和「图库站」一起否掉，
# 于是知乎的图文攻略既不出图也不出链接，在整条链里等于不存在。用户要的是：
# 图拿不到没关系，把地址交给用户自己开 —— 这是能力边界的出口，不是图源。


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        # 抓不到，但值得给链接：登录墙 / 反爬
        ("https://zhuanlan.zhihu.com/p/123", "link"),
        ("https://www.xiaohongshu.com/explore/abc", "link"),
        ("https://m.weibo.cn/status/1", "link"),
        # 取不出实拍图，但地址有用
        ("https://www.sztu.edu.cn/zhaosheng/2024.pdf", "link"),
        # 正常可抓
        ("https://www.sztu.edu.cn/info/1.htm", "fetch"),
        ("https://www.bendibao.com/tour/1.shtm", "fetch"),
        # 打开了也没用：图库付费预览 / 文档站 / 搜索与图床
        ("https://699pic.com/tupian/x.html", "drop"),
        ("https://www.vcg.com/detail/1", "drop"),
        ("https://img.zhimg.com/v2-a.jpg", "drop"),
        ("https://www.baidu.com/s?wd=x", "drop"),
        ("ftp://example.com/a", "drop"),
    ],
)
def test_page_kind_separates_unreadable_from_worthless(url, kind):
    """「读不到」和「不值得给」是两件事，必须给出三种结论。"""
    assert _webimg._page_kind(url) == kind


def test_zhihu_image_host_is_still_blocked_for_download():
    """页面能给链接，不代表图能下。知乎图床照旧拦在下载之前。"""
    assert _webimg._skipped_url("https://pic1.zhimg.com/v2-abc.jpg")
    assert _webimg._page_kind("https://pic1.zhimg.com/v2-abc.jpg") == "drop"


def test_a_video_cover_is_not_a_picture_of_the_place():
    """2026-11-13 实测：搜「雷峰塔 地宫」补上来一张腾讯视频封面 —— 古装剧截帧。

    页面确实在讲地宫、名字也全对得上，但封面是演员剧照。视频封面不是实景
    照片，拦在下载之前，不等视觉模型去猜。
    """
    assert _webimg._skipped_url(
        "https://puui.qpic.cn/vpic_cover/k331248s9xo/k331248s9xo_hz.jpg/1280"
    )


def test_a_gif_url_is_skipped_before_download():
    """地址带 .gif 的候选在下载前就丢；不带后缀的由 ``_images.localize`` 按文件头判。"""
    assert _webimg._skipped_url("https://example.com/pic/a.gif")
    assert _webimg._skipped_url("https://example.com/pic/a.gif?x=1")
    # 不能把普通图片误伤：`.gif` 是带点的子串，`.jpg` / `.gift` 都不该命中
    assert not _webimg._skipped_url("https://example.com/pic/a.jpg")
    assert not _webimg._skipped_url("https://example.com/pic/a.gifted.jpg")


def test_unreadable_page_goes_to_the_link_pool_not_the_page_list():
    items = [
        {
            "title": "深圳技术大学人工湖怎么走，附实拍 - 知乎",
            "url": "https://zhuanlan.zhihu.com/p/123",
        }
    ]
    pool: list[str] = []
    pages = _webimg._collect_pages(
        items, "深圳技术大学人工湖", official_only=False, link_pool=pool
    )
    assert pages == []  # 不开浏览器
    assert pool == ["https://zhuanlan.zhihu.com/p/123"]  # 但记住它
    assert _webimg.page_title("https://zhuanlan.zhihu.com/p/123")  # 标题要能显示


def test_unreadable_page_off_topic_is_dropped_entirely():
    """标题都不沾边的知乎页不能进兜底池 —— 那等于瞎给。"""
    items = [
        {"title": "某明星的减肥食谱", "url": "https://zhuanlan.zhihu.com/p/999"}
    ]
    pool: list[str] = []
    pages = _webimg._collect_pages(
        items, "深圳技术大学人工湖", official_only=False, link_pool=pool
    )
    assert pages == [] and pool == []


def test_stock_site_is_neither_fetched_nor_linked():
    items = [
        {
            "title": "深圳技术大学人工湖 高清图片下载",
            "url": "https://699pic.com/tupian/x.html",
        }
    ]
    pool: list[str] = []
    pages = _webimg._collect_pages(
        items, "深圳技术大学人工湖", official_only=False, link_pool=pool
    )
    assert pages == [] and pool == []


def test_from_pages_returns_the_blocked_link_when_nothing_is_readable(monkeypatch):
    monkeypatch.setattr(_webimg, "_official_pages", lambda *a, **k: [])
    # 图搜也是联网路径：不桩掉时，本机能联网就会先拿到媒体页并直接 return，
    # 根本走不到下面 stub 的文本搜索，用例结果随网络环境漂移。
    monkeypatch.setattr(_webimg, "_bing_images", lambda q: [])
    monkeypatch.setattr(
        _webimg,
        "_search_items",
        lambda *a, **k: [
            {
                "title": "深圳技术大学人工湖怎么走 - 知乎",
                "url": "https://zhuanlan.zhihu.com/p/123",
            }
        ],
    )
    photo, note, link = _webimg._from_pages("深圳技术大学人工湖", "深圳技术大学人工湖")
    assert photo is None
    assert link is not None and link["reason"] == "blocked"
    assert link["url"] == "https://zhuanlan.zhihu.com/p/123"
    # 没打开过，就不知道里面有几张：必须是 None，不能写成 0
    assert link["count"] is None
    assert "打不开" in note


def test_official_blocked_page_does_not_stop_the_image_search(
    monkeypatch, real_find_photos
):
    """官网只有一个招生简章 PDF 时，别把它当成结论 —— 继续去找图。"""
    tried: list[str] = []

    def fake_from_pages(base, name, *, official_first=False, demand=None, anchor="", allow_browser=False):
        if official_first:
            return (
                None,
                "网页图片：搜到了这一页，但打不开（登录墙/反爬），没有取到图",
                {
                    "url": "https://www.sztu.edu.cn/zhaosheng/2024.pdf",
                    "title": "2024年招生简章",
                    "count": None,
                    "reason": "blocked",
                },
            )
        return None, "网页图片：没有可用的实拍大图", None

    def fake_from_search(base, name, city="", demand=None, anchor=""):
        tried.append(base)
        return {"url": "/assets/spots/a.jpg", "origin": "https://x/a.jpg"}, "", None

    monkeypatch.setattr(_webimg, "_from_pages", fake_from_pages)
    monkeypatch.setattr(_webimg, "_from_search", fake_from_search)

    photos, _note, link = real_find_photos(
        "深圳技术大学人工湖", "深圳", official_first=True, with_link=True
    )
    assert tried == ["深圳技术大学人工湖"], "官网 blocked 之后必须继续走图片搜索"
    assert photos and photos[0]["url"] == "/assets/spots/a.jpg"
    assert link is None


def test_official_blocked_page_becomes_the_fallback_when_nothing_is_found(
    monkeypatch, real_find_photos
):
    def fake_from_pages(base, name, *, official_first=False, demand=None, anchor="", allow_browser=False):
        if official_first:
            return (
                None,
                "网页图片：搜到了这一页，但打不开（登录墙/反爬），没有取到图",
                {
                    "url": "https://www.sztu.edu.cn/zhaosheng/2024.pdf",
                    "title": "2024年招生简章",
                    "count": None,
                    "reason": "blocked",
                },
            )
        return None, "网页图片：没有可用的实拍大图", None

    monkeypatch.setattr(_webimg, "_from_pages", fake_from_pages)
    monkeypatch.setattr(
        _webimg, "_from_search", lambda *a, **k: (None, "图片搜索：没有结果", None)
    )

    photos, _note, link = real_find_photos(
        "深圳技术大学人工湖", "深圳", official_first=True, with_link=True
    )
    assert photos == []
    assert link is not None and link["reason"] == "blocked"
    assert link["url"] == "https://www.sztu.edu.cn/zhaosheng/2024.pdf"
# --------------------------------------------------------------------------- #
# 地名是硬锚点：城市与父景点必须同时出现
# --------------------------------------------------------------------------- #


def test_every_anchor_must_appear_not_just_one():
    """``[城市, 父景点]`` 是 AND：只命中一个仍然不采纳。"""
    assert _webimg._anchor_ok("杭州西湖断桥残雪", ["杭州", "西湖"])
    assert not _webimg._anchor_ok("西湖断桥残雪", ["杭州", "西湖"])
    assert not _webimg._anchor_ok("杭州断桥残雪", ["杭州", "西湖"])
    assert _webimg._anchor_ok("随便什么", []), "没有锚点时不收紧"


def test_a_page_without_the_city_is_rejected():
    """「断桥残雪 游记」不提杭州 —— 可能是别的城市的断桥，不采纳。"""
    assert not _webimg._page_matches(
        "断桥残雪 游记", "断桥残雪", anchor=["杭州", "西湖"]
    )
    assert _webimg._page_matches(
        "杭州西湖断桥残雪 游记", "断桥残雪", anchor=["杭州", "西湖"]
    )



# --------------------------------------------------------------------------- #
# 2026-11-13：锚点分档 / 正文认页 / 按所在页判图
# --------------------------------------------------------------------------- #


def test_anchor_gate_relaxes_for_a_famous_name():
    """故宫的图标题不写「北京」—— 严档为空时要能退到不设锚点，而不是全丢。"""
    items = [
        {"src": "https://x/1.jpg", "title": "日出时的故宫有多美", "page": "https://p/1"},
        {"src": "https://x/2.jpg", "title": "雪后的故宫", "page": "https://p/2"},
    ]
    strict = _webimg.pick_search_results(items, "故宫", "北京", anchor=["北京", ""])
    assert strict == [], "严档确实一条都没有，说明分档不是为了绕过判据"

    picked = _webimg._pick_with_tiers(items, "故宫", "北京", limit=12, anchor=["北京", ""])
    assert {item["title"] for item in picked} == {"日出时的故宫有多美", "雪后的故宫"}


def test_anchor_gate_keeps_the_parent_when_it_is_given():
    """有父景点时不放松到「不设锚点」：断桥残雪仍须带西湖。"""
    items = [
        {"src": "https://x/1.jpg", "title": "断桥残雪", "page": "https://p/1"},
        {"src": "https://x/2.jpg", "title": "杭州西湖断桥残雪", "page": "https://p/2"},
    ]
    picked = _webimg._pick_with_tiers(
        items, "断桥残雪", "杭州", limit=12, anchor=["杭州", "西湖"]
    )
    assert [item["page"] for item in picked] == ["https://p/2"], "只留带西湖的那条"


def test_stock_library_page_is_not_a_candidate():
    """图库站的**页面**也要拦：图床域名干净，但那是素材预览。"""
    items = [
        {
            "src": "https://img.wenmiyuan.com/a.jpg",
            "title": "文山湖,深圳大学文山湖_文秘苑图库",
            "page": "http://www.wenmiyuan.com/postimg_1.html",
        },
        {
            "src": "https://img.nengquna.com/b.jpg",
            "title": "深圳大学文山湖-能去哪",
            "page": "https://www.nengquna.com/gongyuan/2104.html",
        },
    ]
    picked = _webimg.pick_search_results(items, "深圳大学文山湖", "深圳")
    assert [item["page"] for item in picked] == [
        "https://www.nengquna.com/gongyuan/2104.html"
    ]


def test_a_page_whose_body_names_the_spot_is_accepted(monkeypatch):
    """标题只写「投放一批锦鲤」，正文写「人工湖」—— 官网页面应当被认下。"""
    monkeypatch.setattr(
        _webimg,
        "_page_text_has",
        lambda url, name, anchor="": "人工湖" in name or name in "人工湖",
    )
    items = [
        {
            "title": "后勤保障部投放一批锦鲤-深圳技术大学后勤保障部",
            "url": "https://hq.sztu.edu.cn/info/1038/2225.htm",
        }
    ]
    pages = _webimg._collect_pages(
        items,
        "深圳技术大学人工湖",
        official_only=True,
        roots=["sztu.edu.cn"],
        body_probe=[2],
    )
    assert pages == ["https://hq.sztu.edu.cn/info/1038/2225.htm"]


def test_body_probe_is_off_by_default(monkeypatch):
    """不给 ``body_probe`` 时绝不多开一个页面 —— 那是额外的网络开销。"""
    called: list[str] = []
    monkeypatch.setattr(
        _webimg,
        "_page_text_has",
        lambda url, name, anchor="": called.append(url) or True,
    )
    items = [
        {
            "title": "后勤保障部投放一批锦鲤-深圳技术大学后勤保障部",
            "url": "https://hq.sztu.edu.cn/info/1038/2225.htm",
        }
    ]
    pages = _webimg._collect_pages(
        items, "深圳技术大学人工湖", official_only=True, roots=["sztu.edu.cn"]
    )

# --------------------------------------------------------------------------- #
# 2026-11-13：机构/校园场景先走浏览器图搜（用户："edge 前几张通常没问题"）
# --------------------------------------------------------------------------- #


def test_a_campus_scene_is_recognised_as_institutional():
    """学校/馆/机关这类"机构 + 小地名"的写法要被认出来。"""
    assert _webimg._looks_institutional("深圳技术大学湖畔", "深圳")
    assert _webimg._looks_institutional("图书馆", "深圳大学")
    assert _webimg._looks_institutional("故宫博物院", "")

    # 普通景点不走浏览器：它更在意快，而文字搜索本来就准
    assert not _webimg._looks_institutional("西湖", "杭州")
    assert not _webimg._looks_institutional("文山湖", "深圳")


def test_the_browser_is_asked_first_for_an_institution(monkeypatch):
    order: list[str] = []
    monkeypatch.setattr(_webimg, "_BROWSER_SEARCH", True)
    monkeypatch.setattr(_webimg, "browser_images_available", lambda: True)
    monkeypatch.setattr(
        _webimg,
        "_browser_images",
        lambda q: order.append("browser")
        or [{"src": "https://x/1.jpg", "title": "深圳技术大学湖畔", "page": "https://p/1"}],
    )
    monkeypatch.setattr(
        _webimg, "_bing_images", lambda q: order.append("http") or []
    )

    items = _webimg._image_items("深圳技术大学湖畔", prefer_browser=True)

    assert order == ["browser"], "机构类不该先去问 HTTP"
    assert items[0]["src"] == "https://x/1.jpg"


def test_an_ordinary_spot_still_uses_the_fast_http_path(monkeypatch):
    order: list[str] = []
    monkeypatch.setattr(
        _webimg,
        "_bing_images",
        lambda q: order.append("http")
        or [{"src": "https://x/1.jpg", "title": "西湖", "page": "https://p/1"}],
    )
    monkeypatch.setattr(_webimg, "browser_images_available", lambda: True)
    monkeypatch.setattr(
        _webimg, "_browser_images", lambda q: order.append("browser") or []
    )

    _webimg._image_items("西湖", prefer_browser=False)

    assert order == ["http"]


def test_a_junk_http_result_is_retried_in_the_browser(monkeypatch):
    """HTTP 回来一堆图、却一条都不沾边 → 换浏览器再搜一次同一句。

    实测「深圳技术大学 人工湖」的 HTTP 结果是别的学校的湖、甚至是小说《湖畔》；
    浏览器里的图片频道按整句理解，第一屏就是校内实拍。
    """
    used: list[str] = []
    monkeypatch.setattr(_webimg, "browser_images_available", lambda: True)
    monkeypatch.setattr(
        _webimg,
        "_bing_images",
        lambda q: [
            {"src": "https://x/a.jpg", "title": "东野圭吾《湖畔》", "page": "https://x/p"}
        ],
    )
    monkeypatch.setattr(
        _webimg, "_browser_images", lambda q: used.append(q) or []
    )

    _webimg._from_search("深圳技术大学湖畔", "深圳技术大学湖畔", "深圳")

    assert used, "一条都不沾边时必须换浏览器再搜一次"


def test_browser_results_are_cached_per_query(monkeypatch):
    """同一句查询一轮里会用两三次 —— 每用一次起一个浏览器就是 2~5 秒。"""
    calls: list[str] = []
    monkeypatch.setattr(_webimg, "_BROWSER_SEARCH", True)
    monkeypatch.setattr(_webimg, "_BROWSER_CACHE", {})
    monkeypatch.setitem(_webimg.__dict__, "_browser_cache_hits", 0)
    monkeypatch.setattr(
        _webimg,
        "search_images",
        lambda q, **_k: (calls.append(q) or [{"src": "https://x/1.jpg", "title": q}], ""),
    )

    first = _webimg._browser_images("深圳技术大学湖畔")
    second = _webimg._browser_images("深圳技术大学湖畔")

    assert calls == ["深圳技术大学湖畔"], "第二次必须命中缓存"
    assert first == second


# --------------------------------------------------------------------------- #
# 2026-11-13：站内首页不许"读正文认页"
# --------------------------------------------------------------------------- #


def test_site_root_is_recognised_but_an_article_is_not():
    assert _webimg._is_index_page("https://www.sztu.edu.cn/")
    assert _webimg._is_index_page("https://lib.sztu.edu.cn")
    assert _webimg._is_index_page("https://x.edu.cn/index.htm")
    assert not _webimg._is_index_page("https://hq.sztu.edu.cn/info/1038/2225.htm")
    assert not _webimg._is_index_page("https://nmne.sztu.edu.cn/ts_ld/hpxl.htm")


def test_a_campus_homepage_is_not_accepted_by_its_body_text(monkeypatch):
    """首页必然提到"图书馆"（校园简介里全有），一读正文就过 → 横幅冒充实拍。

    实测：就是这一步把 `www.sztu.edu.cn` 的首页横幅、`qsa` 的"新闻中心"栏目图
    当成了图书馆的图。
    """
    monkeypatch.setattr(_webimg, "_page_text_has", lambda *a, **k: True)
    items = [
        {"title": "深圳技术大学", "url": "https://www.sztu.edu.cn/"},
        {"title": "图书馆简介", "url": "https://lib.sztu.edu.cn/navigation/web_detailspage1?id=1"},
    ]
    pages = _webimg._collect_pages(
        items,
        "深圳技术大学图书馆",
        official_only=True,
        roots=["sztu.edu.cn"],
        body_probe=[2],
    )
    assert pages == ["https://lib.sztu.edu.cn/navigation/web_detailspage1?id=1"]


def test_a_library_homepage_is_kept_when_its_title_is_the_scene(monkeypatch):
    """专站首页（标题就叫「深圳技术大学图书馆」）不受上面那条限制。"""
    monkeypatch.setattr(_webimg, "_page_text_has", lambda *a, **k: False)
    items = [{"title": "深圳技术大学图书馆", "url": "https://lib.sztu.edu.cn/"}]
    pages = _webimg._collect_pages(
        items,
        "深圳技术大学图书馆",
        official_only=True,
        roots=["sztu.edu.cn"],
    )
    assert pages == ["https://lib.sztu.edu.cn/"]


# --------------------------------------------------------------------------- #
# 2026-12-16：静态抓图往下探正文图；标题/锚点认地名变体
# --------------------------------------------------------------------------- #


def test_template_images_are_skipped_but_normal_article_images_are_kept():
    assert _webimg._skipped_url("http://cgj.sz.gov.cn/images/index20230710_1.png")
    assert _webimg._skipped_url("https://x.gov.cn/static/index_2.jpg")
    assert not _webimg._skipped_url("https://x.gov.cn/upload/index_photo_1.jpg")
    assert not _webimg._skipped_url("https://x.gov.cn/upload/photo_1.jpg")


def test_static_page_images_probe_past_icons_and_template_to_reach_body(monkeypatch):
    """前 6 张全是小图标与站点模板图时，正文图仍要被探到（最多探 24 个）。"""
    icons = "".join(f'<img src="/static/tiny{i}.png">' for i in range(8))
    template = '<img src="/images/index20230710_1.png">'
    body = "".join(f'<img src="/upload/photo{i}.jpg">' for i in range(1, 9))
    html = f"<html><body>{icons}{template}{body}</body></html>"

    class _Resp:
        status_code = 200
        apparent_encoding = "utf-8"
        text = html

    class _Session:
        def get(self, url, timeout=None):
            return _Resp()

    probed: list[str] = []

    def fake_probe(http, url):
        probed.append(url)
        if "tiny" in url:
            return 32, 32
        if "index20230710" in url:
            return 1920, 1021
        return 1600, 900

    monkeypatch.setattr(_webimg, "build_session", lambda: _Session())
    monkeypatch.setattr(_webimg, "_probe_image_size", fake_probe)
    monkeypatch.setattr(_webimg, "_static_page_images", _REAL_STATIC_PAGE_IMAGES)

    images, error = _webimg._static_page_images("https://cgj.sz.gov.cn/x/sm.html")
    assert error == ""
    srcs = [item["src"] for item in images]
    assert "https://cgj.sz.gov.cn/upload/photo1.jpg" in srcs
    assert len(images) == _webimg._STATIC_PHOTO_TARGET
    assert all("tiny" not in src and "index20230710" not in src for src in srcs)
    assert not any("index20230710" in url for url in probed), "模板图在解析阶段就该被跳过"


@pytest.mark.parametrize(
    ("text", "name", "expected"),
    [
        ("漫步坪山河湿地", "坪山河湿地公园", True),
        ("坪山河公园游记", "坪山河湿地公园", True),
        ("坪山河湿地", "坪山河公园", True),
        ("深圳湾骑行攻略", "深圳湾公园", True),
        ("聚龙山徒步路线", "聚龙山生态公园", True),
        ("深圳自由行旅游攻略", "深圳大学图书馆", False),
        ("别处的公园", "坪山河湿地公园", False),
    ],
)
def test_relevant_accepts_stripped_place_variants(text, name, expected):
    assert _webimg._relevant(text, name) is expected


def test_city_anchor_can_be_satisfied_by_the_place_stem():
    assert _webimg._anchor_ok("漫步坪山河湿地", ["深圳"], name="坪山河湿地公园")
    assert not _webimg._anchor_ok("漫步别处湿地", ["深圳"], name="坪山河湿地公园")
    # 未剥通名的普通名称不放宽：断桥残雪仍要带杭州
    assert not _webimg._anchor_ok("断桥残雪", ["杭州"], name="断桥残雪")


def test_page_matches_and_pick_accept_variant_title_without_city():
    assert _webimg._page_matches(
        "漫步坪山河湿地 实拍图", "坪山河湿地公园", anchor=["深圳"]
    )
    items = [
        {
            "src": "https://cdn.example.com/psh.jpg",
            "title": "漫步坪山河湿地 实拍图",
            "page": "https://news.example.com/psh",
        }
    ]
    picked = _webimg.pick_search_results(
        items, "坪山河湿地公园", "深圳", anchor=["深圳"]
    )
    assert [item["src"] for item in picked] == ["https://cdn.example.com/psh.jpg"]


# --------------------------------------------------------------------------- #
# 2026-12-16：错城否决（A 方案）—— 标题只写变体主干时，别的城市的同名景点不许进来
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("name", "city", "title"),
    [
        ("凤凰山森林公园", "深圳", "丹东凤凰山攻略"),
        ("凤凰山森林公园", "深圳", "丹东凤凰山森林公园攻略"),
        ("凤凰山森林公园", "深圳", "凤凰山（丹东市）森林公园"),
        ("凤凰山森林公园", "深圳", "辽宁省凤凰山森林公园"),
        ("莲花山公园", "深圳", "鞍山莲花山公园游记"),
        ("天鹅湖公园", "深圳", "合肥天鹅湖公园夜景"),
    ],
)
def test_wrong_city_same_named_spot_is_vetoed(name, city, title):
    assert _webimg._place_conflict(title, name, city) is True
    items = [
        {
            "src": "https://news.example.com/wrong.jpg",
            "title": title,
            "page": "https://news.example.com/wrong",
        }
    ]
    # 严档（带城市锚点）与松档（无锚点兜底）都要拦：错城不是靠降档能捡回来的
    assert _webimg.pick_search_results(items, name, city, anchor=[city]) == []
    assert _webimg.pick_search_results(items, name, city, anchor="") == []
    assert not _webimg._page_matches(title, name, anchor=[city])
    assert not _webimg._anchor_ok(title, [city], name)


@pytest.mark.parametrize(
    ("name", "city", "title"),
    [
        ("坪山河湿地公园", "深圳", "到坪山河赴一场春天之约"),
        ("坪山河湿地公园", "深圳", "广东省坪山河湿地"),
        ("凤凰山森林公园", "深圳", "深圳凤凰山森林公园徒步"),
        # 「白山」藏在「长白山」里，是景点名自身不是错城前缀 —— 不能误杀
        ("长白山天池森林公园", "延边", "长白山天池攻略"),
    ],
)
def test_own_city_or_province_and_landmark_words_are_not_conflicts(name, city, title):
    assert _webimg._place_conflict(title, name, city) is False
    items = [
        {
            "src": "https://news.example.com/ok.jpg",
            "title": title,
            "page": "https://news.example.com/ok",
        }
    ]
    picked = _webimg.pick_search_results(items, name, city, anchor=[city])
    assert [item["src"] for item in picked] == ["https://news.example.com/ok.jpg"]
    assert _webimg._page_matches(title, name, anchor=[city])


def test_right_city_candidate_survives_when_other_city_candidate_is_present():
    items = [
        {
            "src": "https://news.example.com/bad.jpg",
            "title": "丹东凤凰山攻略",
            "page": "https://news.example.com/bad",
        },
        {
            "src": "https://news.example.com/good.jpg",
            "title": "深圳凤凰山森林公园徒步",
            "page": "https://news.example.com/good",
        },
    ]
    picked = _webimg.pick_search_results(items, "凤凰山森林公园", "深圳", anchor=["深圳"])
    assert [item["src"] for item in picked] == ["https://news.example.com/good.jpg"]


def test_city_name_with_admin_suffix_is_normalized_before_conflict_check():
    assert _webimg._norm_city("深圳市") == "深圳"
    assert _webimg._norm_city("内蒙古自治区") == "内蒙古"
    assert _webimg._place_conflict("丹东凤凰山", "凤凰山", "深圳市") is True


# --------------------------------------------------------------------------- #
# 2026-12-16：第 3/4 条 —— 百家号放行、候选页新闻查询与媒体页
# --------------------------------------------------------------------------- #


def test_baijiahao_article_and_feed_images_are_allowed_but_other_baidu_stays_blocked():
    assert _webimg._page_kind("https://baijiahao.baidu.com/s?id=1") == "fetch"
    assert not _webimg._skipped_url(
        "https://pics1.baidu.com/feed/abc.jpg@f_auto?token=x"
    )
    # 百度搜索/图片搜索/文库/贴吧/知道仍是硬拦；百度图床缩略图也不放
    for url in (
        "https://www.baidu.com/s?wd=x",
        "https://image.baidu.com/search/index",
        "https://wenku.baidu.com/view/1.html",
        "https://tieba.baidu.com/p/1",
        "https://zhidao.baidu.com/question/1",
    ):
        assert _webimg._page_kind(url) == "drop"
    assert _webimg._skipped_url("https://img0.baidu.com/it/u=1,2&fm=253")
    items = [
        {
            "src": "https://pics1.baidu.com/feed/abc.jpg@f_auto?token=x",
            "title": "深圳坪山河：一条河的重生",
            "page": "https://baijiahao.baidu.com/s?id=1",
        },
        {
            "src": "https://img0.baidu.com/it/u=1,2&fm=253",
            "title": "深圳坪山河 图片",
            "page": "https://baijiahao.baidu.com/s?id=2",
        },
    ]
    picked = _webimg.pick_search_results(
        items, "坪山河湿地公园", "深圳", anchor="深圳"
    )
    assert [item["src"] for item in picked] == [
        "https://pics1.baidu.com/feed/abc.jpg@f_auto?token=x"
    ]


def test_bing_image_media_page_is_collected_ahead_of_text_search(monkeypatch):
    queries: list[str] = []
    monkeypatch.setattr(_webimg, "_official_pages", lambda *a, **k: [])
    monkeypatch.setattr(
        _webimg,
        "_bing_images",
        lambda q: [
            {
                "src": "https://cdn.example.com/1.jpg",
                "title": "夏日坪山漫游记_深圳新闻网",
                "page": "https://www.sznews.com/news/content/2025-07/18/content_31633766.htm",
            }
        ],
    )
    monkeypatch.setattr(
        _webimg,
        "_search_items",
        lambda q, **k: queries.append(q)
        or [
            {
                "title": "深圳坪山河湿地公园 游记 图片",
                "url": "https://www.sohu.com/a/123",
            }
        ],
    )
    pages = _webimg._candidate_pages(
        "深圳坪山河湿地公园", "坪山河湿地公园", limit=1, anchor="深圳"
    )
    assert pages[0].startswith("https://www.sznews.com/")
    assert queries == [], "图搜的媒体页已补齐候选，不该再跑文本搜索"


def test_candidate_pages_tries_news_query_and_collects_media_page(monkeypatch):
    queries: list[str] = []

    def fake_search(q, max_results=8):
        queries.append(q)
        if "新闻 实拍" in q:
            return [
                {
                    "title": "深圳坪山河湿地公园风光如画 - 读特新闻",
                    "url": "https://www.dutenews.com/p/123456.html",
                }
            ]
        return []

    monkeypatch.setattr(_webimg, "_official_pages", lambda *a, **k: [])
    monkeypatch.setattr(_webimg, "_bing_images", lambda q: [])
    monkeypatch.setattr(_webimg, "_search_items", fake_search)

    pages = _webimg._candidate_pages(
        "深圳坪山河湿地公园",
        "坪山河湿地公园",
        limit=2,
        anchor=["深圳", "坪山河湿地公园"],
    )
    assert "https://www.dutenews.com/p/123456.html" in pages
    assert any("新闻 实拍" in q for q in queries)


def test_media_page_match_needs_city_anchor_and_stem():
    assert _webimg._media_page_matches(
        "夏日坪山漫游记_深圳新闻网 https://www.sznews.com/x",
        "https://www.sznews.com/x",
        "坪山河湿地公园",
        "深圳",
    )
    # 错城否决仍在
    assert not _webimg._media_page_matches(
        "丹东凤凰山森林公园攻略 https://www.sznews.com/y",
        "https://www.sznews.com/y",
        "凤凰山森林公园",
        "深圳",
    )
    # 非媒体站点不走这条放宽
    assert not _webimg._media_page_matches(
        "夏日坪山漫游记 https://example.com/x",
        "https://example.com/x",
        "坪山河湿地公园",
        "深圳",
    )
