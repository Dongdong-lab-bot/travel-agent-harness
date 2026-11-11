"""图片去重、同名消歧、网页实拍兜底 —— 三条"用户真的会踩到"的路径。

对应 2026-11-08 的反馈：

1. 同一张图连着出现两次（问完"香港景点"再单独问"维多利亚港"）；
2. 问"星光大道"拿到的是**央视同名节目**的 Logo；
3. 问"港大本部大楼 / 陆佑堂内部"这类细节场景，百科根本没图。
"""

from __future__ import annotations

import json

import pytest

from agent_harness.tools import _baike, _images, _webimg, travel

IMAGE_URL = "https://bkimg.cdn.bcebos.com/pic"

#: conftest 的 autouse 夹具会把 ``find_photos`` 换成空实现（防联网）。
#: 这里留一份原函数，给"要验证真实逻辑"的用例装回去。
_REAL_FIND_PHOTOS = _webimg.find_photos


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
        "page_images",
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
    """同一帖两张候选 → 不发图，返回原帖链接，而且**一张都不下载**。"""
    page = "https://post.example.com/p/1"
    monkeypatch.setattr(
        _webimg,
        "_bing_images",
        lambda query: [
            _bing_item("https://cdn.example.com/a.jpg", "陆佑堂 内景照", page=page),
            _bing_item("https://cdn.example.com/b.jpg", "陆佑堂 舞台照", page=page),
        ],
    )
    calls: list = []
    monkeypatch.setattr(
        _images,
        "localize",
        lambda *args, **_k: (calls.append(args), ("/assets/spots/web.jpg", None))[1],
    )

    photos, note, link = _webimg.find_photos("陆佑堂", "香港", with_link=True)
    assert photos == []
    assert link["url"] == page
    assert link["count"] == 2
    assert "无法确定" in note
    assert calls == []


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
        "page_images",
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
        "page_images",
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
        "page_images",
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
