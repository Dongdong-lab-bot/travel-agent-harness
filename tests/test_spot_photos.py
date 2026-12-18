"""景点配图链路（FR-51）：百科取图 -> 下载到本地 -> 同源路径 -> markdown。

这条链路有三处"看起来能用、其实会静默出错"的地方，本文件专门守它们：

1. **白名单**。``_images.localize()`` 是"按给定 URL 下载文件"的形状，
   不限制域名就等于给模型开了一个打内网的口子。
2. **魔数 > 扩展名**。百科图床带 ``f_auto``，同一个 URL 可能回 webp / avif，
   按扩展名存会得到"名字是 jpg、内容是 webp"的文件，``Content-Type`` 全错。
3. **少给而不是编**。取不到图时，工具必须明说"没有"，不能返回一个像模像样的
   假地址 —— 这与"不许编线路名"是同一条底线。
"""

from __future__ import annotations

import json

import pytest

from agent_harness.tools import _baike, _images, _vision, _webimg, travel

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 200
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200
WEBP = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"\x00" * 100
#: 只需要魔数够 ``sniff_ext`` 认出来 —— 动图是不收的，不必真造一帧画面
GIF = b"GIF89a" + b"\x00" * 100


class _ImgResp:
    def __init__(self, content: bytes = b"", status_code: int = 200):
        self.content = content
        self.status_code = status_code


class _ImgSession:
    """只认 ``url`` 片段路由的假 Session（``.content`` 有字节就行）。"""

    def __init__(self, behavior):
        self.behavior = behavior
        self.calls: list[str] = []

    def get(self, url, params=None, timeout=None, **_kwargs):
        # ``**_kwargs`` 是给 ``stream=True`` 留的：实现改成流式下载后，
        # 假 Session 必须跟 requests 的签名一致，否则测的是假对象而不是代码
        self.calls.append(url)
        if isinstance(self.behavior, Exception):
            raise self.behavior
        return self.behavior


def _patch_images(monkeypatch, behavior) -> _ImgSession:
    session = _ImgSession(behavior)
    monkeypatch.setattr(_images, "build_session", lambda: session)
    return session


def _baike_payload(**image_kwargs) -> dict:
    payload = {
        "key": "西湖",
        "url": "http://baike.baidu.com/view/1598.htm",
        "abstract": "西湖，又名钱塘湖。",
        "card": [
            {"name": "门票价格", "value": ["免费（景区内部分景点需收费）"]},
            {"name": "开放时间", "value": ["全天"]},
            {"name": "著名景点", "value": ['<a href="/item/断桥">断桥</a>、雷峰塔']},
        ],
    }
    if image_kwargs:
        payload.update(image_kwargs)
    return payload


# ----------------------------------------------------------------------
# 1) 纯函数：解析百科响应
# ----------------------------------------------------------------------


def test_parse_payload_extracts_image_and_cards():
    payload = _baike_payload(
        image="https://bkimg.cdn.bcebos.com/pic/abc?x-bce-process=image/format,f_auto",
        imageWidth=860,
        imageHeight=573,
        isSummaryPic="y",
    )
    parsed = _baike.parse_payload(payload, "西湖")
    assert parsed["title"] == "西湖"
    image = parsed["image"]
    assert image["url"].startswith("https://bkimg.cdn.bcebos.com/")
    assert (image["width"], image["height"]) == (860, 573)
    assert image["summary"] is True


def test_parse_payload_strips_html_from_cards():
    """卡片值里带 ``<a>`` 与角标，原样交给模型会污染正文。"""
    parsed = _baike.parse_payload(_baike_payload(), "西湖")
    assert parsed["card"]["门票价格"] == "免费（景区内部分景点需收费）"
    assert parsed["card"]["著名景点"] == "断桥、雷峰塔"


def test_parse_payload_only_keeps_useful_cards():
    """不是把 card 全抄回来 —— 一堆"湖面面积"只会挤占上下文。"""
    parsed = _baike.parse_payload(_baike_payload(), "西湖")
    assert "湖面面积" not in parsed["card"]
    assert set(parsed["card"]) <= set(_baike.CARD_FIELDS)


def test_parse_payload_drops_reference_superscripts():
    """``全年全天开放<sup>10</sup>`` 不能变成"全年全天开放10" —— 那个 10 是引文编号。"""
    payload = _baike_payload()
    payload["card"] = [{"name": "开放时间", "value": ["全年全天开放<sup>10</sup>"]}]
    parsed = _baike.parse_payload(payload, "宽窄巷子")
    assert parsed["card"]["开放时间"] == "全年全天开放"


def test_parse_payload_empty_object_means_no_lemma():
    """词条不存在时接口返回 ``{}``（**不是**错误对象）。"""
    assert _baike.parse_payload({}, "不存在的词条") == {}


def test_parse_payload_no_image_is_not_an_error():
    parsed = _baike.parse_payload(_baike_payload(), "西湖")
    assert "image" not in parsed
    assert parsed["title"] == "西湖"


def test_lookup_empty_keyword_reports_error():
    result, error = _baike.lookup("   ")
    assert result is None and error


def test_lookup_returns_no_result_without_error(monkeypatch):
    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {}

    monkeypatch.setattr(_baike, "build_session", lambda: _ImgSession(_Resp()))
    result, error = _baike.lookup("不存在的词条")
    # "查不到"不是故障，调用方据此降级成"这次没有图"
    assert result is None and error is None


def test_lookup_survives_transport_error(monkeypatch):
    monkeypatch.setattr(_baike, "build_session", lambda: _ImgSession(ConnectionError("boom")))
    result, error = _baike.lookup("西湖")
    assert result is None and "ConnectionError" in error


# ----------------------------------------------------------------------
# 2) 纯函数：图片类型判定
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "expected"),
    [(JPEG, ".jpg"), (PNG, ".png"), (WEBP, ".webp")],
)
def test_sniff_ext(data, expected):
    assert _images.sniff_ext(data) == expected


def test_sniff_ext_rejects_non_image():
    assert _images.sniff_ext(b"<html>403 Forbidden</html>") is None
    assert _images.sniff_ext(b"") is None


# ----------------------------------------------------------------------
# 3) 下载与本地化
# ----------------------------------------------------------------------


def test_localize_rejects_foreign_host():
    """白名单外一律拒绝：这个函数会"按 URL 下载文件"。"""
    url, error = _images.localize("http://127.0.0.1:8000/api/state")
    assert url is None
    assert "host not allowed" in error


def test_localize_downloads_and_returns_same_origin_path(monkeypatch):
    _patch_images(monkeypatch, _ImgResp(JPEG))
    url, error = _images.localize("https://bkimg.cdn.bcebos.com/pic/abc")
    assert error is None
    assert url.startswith("/assets/spots/") and url.endswith(".jpg")
    assert (_images.ASSET_DIR / url.rsplit("/", 1)[1]).read_bytes() == JPEG


def test_localize_reuses_cache(monkeypatch):
    session = _patch_images(monkeypatch, _ImgResp(PNG))
    first, _ = _images.localize("https://bkimg.cdn.bcebos.com/pic/same")
    second, _ = _images.localize("https://bkimg.cdn.bcebos.com/pic/same")
    assert first == second
    assert len(session.calls) == 1, "同一张图不该重复下载"


def test_localize_reports_http_error(monkeypatch):
    _patch_images(monkeypatch, _ImgResp(b"", status_code=403))
    url, error = _images.localize("https://bkimg.cdn.bcebos.com/pic/denied")
    assert url is None and "403" in error


def test_localize_rejects_non_image_body(monkeypatch):
    """图床返回 HTML 错误页时，不能把它存成 .jpg 让浏览器去猜。"""
    _patch_images(monkeypatch, _ImgResp(b"<html>blocked</html>"))
    url, error = _images.localize("https://store.is.autonavi.com/showpic/x")
    assert url is None and "not a recognised image" in error


def test_localize_rejects_a_gif(monkeypatch):
    """GIF 动图不是实景照片：会在聊天里自己播起来，画质也只有 256 色。

    关键是**在 ``_shrink`` 之前判**：超过 3MB 的 GIF 会被 ``_shrink`` 按首帧
    转成 JPEG，之后 ``sniff_ext`` 只看到 ``.jpg``，这条闸就失效了。
    """
    _patch_images(monkeypatch, _ImgResp(GIF))
    url, error = _images.localize("https://bkimg.cdn.bcebos.com/pic/moving", shrink=True)
    assert url is None
    assert "gif" in error.lower()


def test_a_cached_gif_is_not_served(monkeypatch):
    """只堵下载不堵缓存，历史落盘的 gif 会从 ``_existing`` 原样发出去。"""
    stem = _images.served_name("https://bkimg.cdn.bcebos.com/pic/old-gif")
    _images.ASSET_DIR.mkdir(parents=True, exist_ok=True)
    (_images.ASSET_DIR / f"{stem}.gif").write_bytes(GIF)
    session = _patch_images(monkeypatch, _ImgResp(JPEG))

    url, error = _images.localize("https://bkimg.cdn.bcebos.com/pic/old-gif")

    assert url is None
    assert "gif" in error.lower()
    assert session.calls == [], "命中缓存就不该再下载"


# ----------------------------------------------------------------------
# 4) 工具层：_spot_photo / poi_info / spot_photos
# ----------------------------------------------------------------------


def _patch_baike(monkeypatch, payload: dict | None):
    """把百科查询钉死成同一个结果。

    ``_spot_photo`` 现在走的是 ``lookup_best``（带城市会多试几个名字），
    所以两个入口都要打桩，否则用例会真的去试"城市+名字"那些变体。
    """
    monkeypatch.setattr(_baike, "lookup", lambda keyword, **_kw: (payload, None))
    monkeypatch.setattr(
        _baike, "lookup_best", lambda keyword, city="", **_kw: (payload, None)
    )


def _patch_baike_failure(monkeypatch, exc: Exception):
    def boom(keyword, **_kw):
        raise exc

    monkeypatch.setattr(_baike, "lookup", boom)
    monkeypatch.setattr(_baike, "lookup_best", lambda *a, **k: boom(*a, **k))


IMAGE_URL = "https://bkimg.cdn.bcebos.com/pic/8694a4c27d1e"


def test_spot_photo_returns_local_path_and_markdown(monkeypatch):
    _patch_baike(monkeypatch, _baike.parse_payload(_baike_payload(image=IMAGE_URL), "西湖"))
    _patch_images(monkeypatch, _ImgResp(JPEG))

    photo, note = travel._spot_photo("西湖", "杭州")
    assert note == ""
    assert photo["url"].startswith("/assets/spots/")
    assert photo["source"] == "百度百科"
    # 模型只需要照抄这一行，不用自己拼 URL
    assert photo["markdown"].startswith("![西湖](/assets/spots/")
    assert photo["origin"] == IMAGE_URL


def test_spot_photo_without_image_says_so(monkeypatch):
    _patch_baike(monkeypatch, _baike.parse_payload(_baike_payload(), "西湖"))
    photo, note = travel._spot_photo("西湖")
    assert photo is None
    assert note, "取不到图必须给一句话说明，否则模型会自己补一张"


def test_spot_photo_download_failure_is_not_fatal(monkeypatch):
    _patch_baike(monkeypatch, _baike.parse_payload(_baike_payload(image=IMAGE_URL), "西湖"))
    _patch_images(monkeypatch, ConnectionError("no route"))
    photo, note = travel._spot_photo("西湖")
    assert photo is None
    assert "图片下载失败" in note


def test_spot_photo_never_raises_on_baike_exception(monkeypatch):
    _patch_baike_failure(monkeypatch, RuntimeError("unexpected"))
    photo, note = travel._spot_photo("西湖")
    assert photo is None
    assert "异常" in note


def test_poi_info_includes_images(monkeypatch):
    monkeypatch.setattr(
        travel,
        "search",
        lambda query, max_results=5: json.dumps(
            {"results": [{"title": "灵隐寺", "url": "https://example.com/a"}]}
        ),
    )
    monkeypatch.setattr(
        travel,
        "fetch",
        lambda url, max_chars=4000: json.dumps(
            {"url": url, "title": "灵隐寺", "content": "门票 45 元。开放时间 06:30-18:00。"}
        ),
    )
    _patch_baike(monkeypatch, _baike.parse_payload(_baike_payload(image=IMAGE_URL), "灵隐寺"))
    _patch_images(monkeypatch, _ImgResp(JPEG))

    payload = json.loads(travel.poi_info("灵隐寺", "杭州"))
    assert len(payload["images"]) == 1
    assert payload["images"][0]["url"].startswith("/assets/spots/")
    assert "images_note" not in payload


def test_poi_info_survives_photo_failure(monkeypatch):
    """配图是附加信息：拿不到也必须把门票/开放时间原样交回来。"""
    monkeypatch.setattr(
        travel,
        "search",
        lambda query, max_results=5: json.dumps(
            {"results": [{"title": "灵隐寺", "url": "https://example.com/a"}]}
        ),
    )
    monkeypatch.setattr(
        travel,
        "fetch",
        lambda url, max_chars=4000: json.dumps(
            {"url": url, "title": "灵隐寺", "content": "门票 45 元。"}
        ),
    )
    _patch_baike_failure(monkeypatch, RuntimeError("down"))

    payload = json.loads(travel.poi_info("灵隐寺"))
    assert payload["images"] == []
    assert payload["images_note"]
    assert payload["pages"][0]["facts"]


def test_spot_photos_caps_names_and_lists_missing(monkeypatch):
    def lookup(keyword, **_kw):
        if keyword == "没有图的点":
            return None, None
        return _baike.parse_payload(_baike_payload(image=f"{IMAGE_URL}/{keyword}"), keyword), None

    monkeypatch.setattr(_baike, "lookup", lookup)
    monkeypatch.setattr(
        _baike, "lookup_best", lambda keyword, city="", **_kw: lookup(keyword)
    )
    _patch_images(monkeypatch, _ImgResp(JPEG))

    payload = json.loads(
        travel.spot_photos("西湖,没有图的点,雷峰塔,断桥,苏堤,河坊街,六和塔", "杭州")
    )
    assert len(payload["photos"]) + len(payload["missing"]) == travel.MAX_SPOT_PHOTOS
    assert payload["missing"] == ["没有图的点"]


def test_spot_photos_urls_are_all_local(monkeypatch):
    """违例守门：回答里能出现的图，地址只能来自工具（本地 /assets/）。"""
    _patch_baike(monkeypatch, _baike.parse_payload(_baike_payload(image=IMAGE_URL), "西湖"))
    _patch_images(monkeypatch, _ImgResp(JPEG))

    payload = json.loads(travel.spot_photos("西湖", "杭州"))
    for photo in payload["photos"]:
        assert photo["url"].startswith("/assets/spots/")
        assert photo["markdown"] == f"![西湖]({photo['url']})"


def test_spot_photos_with_no_image_does_not_invent(monkeypatch):
    _patch_baike(monkeypatch, None)
    payload = json.loads(travel.spot_photos("查不到的点", "杭州"))
    assert payload["photos"] == []
    assert payload["missing"] == ["查不到的点"]
    assert "hint" in payload


def test_spot_photos_refuses_a_point_without_region():
    """缺 region 一个都不查：那是同名景点漏进来的口子。"""
    payload = json.loads(travel.spot_photos(points=[{"spot": "星光大道"}]))
    assert "星光大道" in payload["error"] and "region" in payload["error"]


def test_spot_photos_rejects_empty_names():
    assert "error" in json.loads(travel.spot_photos("  "))


def test_spot_photo_does_not_call_amap_without_city(monkeypatch):
    """没有城市就不去查高德：``place/text`` 一次 1 个搜索额度，个人只有 100/日。"""
    from agent_harness.tools import _amap

    def boom(*_args, **_kwargs):
        raise AssertionError("不该在没有城市时调用高德")

    _patch_baike(monkeypatch, None)
    monkeypatch.setattr(_amap, "poi_search", boom)
    photo, _note = travel._spot_photo("某个点", city="")
    assert photo is None


def test_spot_photo_falls_back_to_amap_photos(monkeypatch):
    """百科没图时兜一次高德——**只在有 city 时**，且只用它已返回的 photos，不额外请求。"""
    from agent_harness.tools import _amap

    _patch_baike(monkeypatch, None)
    monkeypatch.setattr(
        _amap,
        "poi_search",
        lambda *_a, **_k: (
            {
                "status": 0,
                "data": [{"title": "某个点", "photos": ["https://store.is.autonavi.com/showpic/x"]}],
            },
            None,
        ),
    )
    _patch_images(monkeypatch, _ImgResp(JPEG))

    photo, note = travel._spot_photo("某个点", "成都")
    assert note == ""
    assert photo["source"] == "高德地图"
    assert photo["url"].startswith("/assets/spots/")


def test_spot_photo_reports_amap_failure(monkeypatch):
    from agent_harness.tools import _amap

    _patch_baike(monkeypatch, None)
    monkeypatch.setattr(_amap, "poi_search", lambda *_a, **_k: (None, "no AMAP_KEY configured"))
    photo, note = travel._spot_photo("某个点", "成都")
    assert photo is None
    assert "高德" in note


# ----------------------------------------------------------------------
# 4b) 二级 point：父景点必须同现，否则就是"另一座塔的地宫"
# ----------------------------------------------------------------------


def test_point_matches_requires_the_parent_in_the_title():
    """一级 point 只看点位名；二级 point 还要求父景点出现在名字里。"""
    assert travel._point_matches("杭州西湖风景名胜区-断桥残雪", "断桥残雪", "西湖")
    # 2026-11-13 实测的那张错图：名字里有"地宫"，但和雷峰塔毫无关系
    assert not travel._point_matches("东方文化园-万佛金塔地宫", "地宫", "雷峰塔")
    # 一级 point（推荐"地宫"这个泛名时没有父景点可查）行为不变
    assert travel._point_matches("东方文化园-万佛金塔地宫", "地宫")


def test_sub_point_rejects_a_namesake_from_another_scenic_area(monkeypatch):
    """问「雷峰塔 · 地宫」，高德回「东方文化园-万佛金塔地宫」→ 一张都不发。"""
    from agent_harness.tools import _amap, _webimg

    _patch_baike(monkeypatch, None)
    # 网页层也钉死：这条用例守的是"高德那张错图不许出现"，不该被真实搜索干扰
    monkeypatch.setattr(_webimg, "find_photos", lambda *_a, **_k: ([], "", None))
    monkeypatch.setattr(
        _amap,
        "poi_search",
        lambda *_a, **_k: (
            {
                "status": 0,
                "data": [
                    {
                        "title": "东方文化园-万佛金塔地宫",
                        "photos": ["https://store.is.autonavi.com/showpic/wrong"],
                    }
                ],
            },
            None,
        ),
    )
    _patch_images(monkeypatch, _ImgResp(JPEG))

    payload = json.loads(
        travel.spot_photos(
            points=[{"region": "杭州", "spot": "地宫", "parent": "雷峰塔"}]
        )
    )

    assert payload["photos"] == []
    assert payload["missing"] == ["地宫"]
    # 二级 point 的 note 键是「父景点 · 点位」，模型据此知道是哪一座塔的地宫没图
    assert "东方文化园" in payload["notes"]["雷峰塔 · 地宫"]


def test_sub_point_keeps_the_photo_when_the_parent_is_in_the_poi_name(monkeypatch):
    """名字里既有父景点又有点位 → 正常发图；锚点不能严到把对的也挡掉。"""
    from agent_harness.tools import _amap

    _patch_baike(monkeypatch, None)
    monkeypatch.setattr(
        _amap,
        "poi_search",
        lambda *_a, **_k: (
            {
                "status": 0,
                "data": [
                    {
                        "title": "杭州西湖风景名胜区-断桥残雪",
                        "photos": ["https://store.is.autonavi.com/showpic/right"],
                    }
                ],
            },
            None,
        ),
    )
    _patch_images(monkeypatch, _ImgResp(JPEG))

    payload = json.loads(
        travel.spot_photos(
            points=[{"region": "杭州", "spot": "断桥残雪", "parent": "西湖"}]
        )
    )

    assert len(payload["photos"]) == 1
    assert payload["photos"][0]["source"] == "高德地图"


# ----------------------------------------------------------------------
# 5) 前端与服务端：图能真的被发出去、被画出来
# ----------------------------------------------------------------------

def test_jpg_is_a_servable_suffix():
    """``_media_type`` 必须认得图片后缀 —— 少了 .jpg 就是"文件在、发不出"。"""
    from pathlib import Path

    from app.api import _media_type

    assert _media_type(Path("a.jpg")) == "image/jpeg"
    assert _media_type(Path("a.webp")) == "image/webp"


def test_spot_images_live_in_the_only_frontend_dir():
    """图片目录必须在唯一前端目录 ``webapp/`` 下，且服务端挂了 ``/assets``。

    旧的 ``web/assets/spots`` + ``web_server.resolve_static`` 随旧前端一起删了；
    路径写错**不会报错**，只会让每张景点图 404（页面上表现为"图裂"）。
    """
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    # 不读 ``_images.ASSET_DIR``：conftest 的离线夹具会把它 monkeypatch 到 tmp，
    # 那样这条断言永远拿不到真实值。读源码里的常量声明。
    images_src = (root / "agent_harness" / "tools" / "_images.py").read_text(
        encoding="utf-8"
    )
    assert '_PROJECT_ROOT / "webapp" / "assets" / "spots"' in images_src

    api_src = (root / "app" / "api.py").read_text(encoding="utf-8")
    assert 'app.mount("/assets"' in api_src


def test_frontend_escapes_before_rendering_images():
    """顺序必须是"先转义 → 再图片 → 最后链接"：反过来就是 XSS。"""
    from pathlib import Path

    md_js = (Path(__file__).resolve().parent.parent / "webapp" / "md.js").read_text(
        encoding="utf-8"
    )
    assert "function escapeHtml" in md_js
    # 只放行本站 /assets/ 与白名单域名，原址 http 不进 <img>
    assert 'url.indexOf("/assets/") === 0' in md_js
    # 图片必须排在链接之前：`![a](b)` 里也含 `[a](b)`，顺序反了图片语法会被吃掉。
    assert md_js.index("var out = escapeHtml(text);") < md_js.index("// 图片：")
    assert md_js.index("// 图片：") < md_js.index("// 链接：")


def test_frontend_renders_https_links_only():
    """多图帖降级时要把原帖给出去，所以前端得认 `[文字](https://…)`。

    但**只认 https**：``javascript:`` 是脚本注入，``http`` 在安全上下文里会被拦，
    放行进 href 只会多一个坑。
    """
    from pathlib import Path

    md_js = (Path(__file__).resolve().parent.parent / "webapp" / "md.js").read_text(
        encoding="utf-8"
    )
    assert "function safeUrl" in md_js
    assert 'target="_blank"' in md_js
    assert 'rel="noopener noreferrer"' in md_js
    safe_line = next(line for line in md_js.splitlines() if "https:\\/\\/" in line)
    assert "https?:\\/\\/" not in safe_line      # 不许放宽成 http
    assert "javascript" not in safe_line


def test_system_prompt_tells_model_to_use_spot_photos():
    """系统提示必须点名 `spot_photos`。

    教训（2026-11-08）：用户问"深圳技术大学的实景图"，工具明明返回了可用的
    站内路径，但系统提示里没提这个工具、工具描述又只写 "attraction"，
    模型于是判定"大学不算景点"，改用 `search` 找网页链接，回复里一张图都没有，
    还跟用户解释"那是站内路径、打不开"。提示里不写清楚，工具做得再对也用不上。
    """
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT as prompt

    assert "spot_photos" in prompt
    assert "/assets/spots/" in prompt
    # 范围不能被读成"只有景点"—— 大学/博物馆/车站这类地点同样有百科词条
    assert "大学" in prompt
    # 必须明确否掉"这个地址打不开"这种自我发挥
    assert "打不开" in prompt


def test_system_prompt_says_bullet_points_are_not_photo_slots():
    """分点是文字结构，不是配图位。

    用户说"介绍一下深圳博物馆"时，回答会分成位置/时间/门票/看点/交通几条。
    没有这条约束，模型有两个走法都会翻车：为每条各要一张（同一地点四五张同景图），
    或者把"展厅""大厅"当成第二个 point（拿机位冒充地点）。
    反过来也要说清：分点讲几个不同地点时，仍然是一地点一张。
    """
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT as prompt

    assert "分几点" in prompt
    assert "不是五个配图位" in prompt
    # 机位归 theme，不许当第二个 point
    assert "机位，要它们就传 `theme`" in prompt
    # 多个地点时的口径不能被这段带偏
    assert "五个 point 五张图" in prompt


def test_tool_description_explains_same_origin_path_is_displayable():
    """工具描述要堵住模型的两条歧路：换外链、宣称地址无效。"""
    from agent_harness.tools import build_default_registry

    spec = build_default_registry().get("spot_photos")
    text = spec.description
    assert "/assets/spots/" in text
    assert "not a dead link" in text.lower()
    # 大学这类非景点地点也在范围内
    assert "universities" in text or "大学" in text


def test_looks_like_emblem_from_aspect_ratio():
    """校徽是竖的、实景是横的 —— 只凭长宽比就能把大部分徽标筛出来。"""
    assert travel._looks_like_emblem({"width": 1864, "height": 2281}) is True
    assert travel._looks_like_emblem({"width": 1600, "height": 900}) is False
    # 正方形（1.0）不判成徽标：宁可多显示一张方形实景，也不轻易换源
    assert travel._looks_like_emblem({"width": 1200, "height": 1200}) is False
    assert travel._looks_like_emblem({}) is False
    assert travel._looks_like_emblem({"width": None, "height": 900}) is False


def test_spot_photo_prefers_amap_when_baike_image_is_emblem(monkeypatch):
    """百科给校徽时改问高德实拍。

    教训（2026-11-08）：问"深圳技术大学的实景图"，百科返回 1864×2281 的校徽，
    页面照实显示了 —— 图是有了，但答错了。
    """
    from agent_harness.tools import _amap

    emblem_url = f"{IMAGE_URL}/emblem.png"
    amap_url = "https://aos-comment.amap.com/B0FFK4HFDB/comment/real.jpg"
    _patch_baike(
        monkeypatch,
        _baike.parse_payload(
            _baike_payload(image=emblem_url, imageWidth=1864, imageHeight=2281),
            "深圳技术大学",
        ),
    )
    _patch_images(monkeypatch, _ImgResp(JPEG))
    monkeypatch.setattr(
        _amap,
        "poi_search",
        lambda *_a, **_k: (
            {"status": 0, "data": [{"title": "深圳技术大学", "photos": [amap_url]}]},
            None,
        ),
    )

    photo, _note = travel._spot_photo("深圳技术大学", "深圳")
    assert photo["source"] == "高德地图"
    assert photo["origin"] == amap_url


def test_spot_photo_keeps_baike_emblem_when_no_city(monkeypatch):
    """没城市就不问高德（省额度），徽标也比空着强。"""
    from agent_harness.tools import _amap

    emblem_url = f"{IMAGE_URL}/emblem.png"
    _patch_baike(
        monkeypatch,
        _baike.parse_payload(
            _baike_payload(image=emblem_url, imageWidth=1864, imageHeight=2281),
            "深圳技术大学",
        ),
    )
    _patch_images(monkeypatch, _ImgResp(JPEG))

    def boom(*_args, **_kwargs):
        raise AssertionError("没有城市时不该调用高德")

    monkeypatch.setattr(_amap, "poi_search", boom)
    photo, _note = travel._spot_photo("深圳技术大学")
    assert photo["source"] == "百度百科"


class _HugeResp:
    """只声明了一个大 ``Content-Length`` 的响应：正文根本不该被读完。"""

    def __init__(self, declared: int):
        self.content = JPEG
        self.status_code = 200
        self.headers = {"Content-Length": str(declared)}
        self.closed = False

    def close(self):
        self.closed = True


def test_localize_rejects_oversized_image_before_downloading(monkeypatch):
    """先看长度再收。6MB 的原图收完再拒，等于让用户干等 8 秒（实测）。"""
    response = _HugeResp(6 * 1024 * 1024)
    _patch_images(monkeypatch, response)

    url, error = _images.localize("https://bkimg.cdn.bcebos.com/pic/huge")
    assert url is None
    assert "too large" in error
    assert response.closed is True


class _StreamResp:
    """没有 ``Content-Length``、只能边收边数的响应。"""

    def __init__(self, chunks: list[bytes]):
        self.status_code = 200
        self.headers: dict[str, str] = {}
        self._chunks = chunks
        self.closed = False

    def iter_content(self, chunk_size: int = 8192):
        yield from self._chunks

    def close(self):
        self.closed = True


def test_localize_stops_streaming_when_the_body_is_too_big(monkeypatch):
    chunk = b"\xff\xd8\xff" + b"\x00" * (1024 * 1024 - 3)
    response = _StreamResp([chunk] * 5)  # 5MB，分块传输，没有 Content-Length
    _patch_images(monkeypatch, response)

    url, error = _images.localize("https://bkimg.cdn.bcebos.com/pic/stream")
    assert url is None
    assert "too large" in error
    assert response.closed is True


def _patch_emblem_case(monkeypatch, key: str, width: int, height: int) -> str:
    """装一套"百科给了 width×height 的图 + 高德有实拍"的环境。"""
    from agent_harness.tools import _amap

    amap_url = "https://aos-comment.amap.com/B0FFK4HFDB/comment/real.jpg"
    _patch_baike(
        monkeypatch,
        _baike.parse_payload(
            _baike_payload(image=f"{IMAGE_URL}/card.png", imageWidth=width, imageHeight=height),
            key,
        ),
    )
    _patch_images(monkeypatch, _ImgResp(JPEG))
    monkeypatch.setattr(
        _amap,
        "poi_search",
        lambda *_a, **_k: (
            {"status": 0, "data": [{"title": key, "photos": [amap_url]}]},
            None,
        ),
    )
    return amap_url


def test_square_logo_of_an_institution_counts_as_emblem(monkeypatch):
    """图书馆/博物馆这类词条，**近正方形的图**多半是馆徽而不是建筑。

    实测（2026-11-08）：深圳大学图书馆的百科摘要是 640×640 的馆徽
    （圆形印章 + "深圳大学图书馆 1983"），长宽比正好 1.0，按旧规则漏过去了。
    """
    amap_url = _patch_emblem_case(monkeypatch, "深圳大学图书馆", 640, 640)

    photo, _note = travel._spot_photo("深圳大学图书馆", "深圳")
    assert photo["source"] == "高德地图"
    assert photo["origin"] == amap_url


def test_square_photo_of_a_place_is_kept(monkeypatch):
    """不是机构名就别按形状一刀切 —— 方形照片也可能是好照片。"""
    from agent_harness.tools import _amap

    _patch_baike(
        monkeypatch,
        _baike.parse_payload(
            _baike_payload(image=f"{IMAGE_URL}/square.jpg", imageWidth=800, imageHeight=800),
            "西湖",
        ),
    )
    _patch_images(monkeypatch, _ImgResp(JPEG))

    def boom(*_args, **_kwargs):
        raise AssertionError("方形照片不该被当成徽标去问高德")

    monkeypatch.setattr(_amap, "poi_search", boom)
    photo, _note = travel._spot_photo("西湖", "杭州")
    assert photo["source"] == "百度百科"


# ----------------------------------------------------------------------
# 6) 图必须"确定是它"：POI 名硬校验 + 多图帖降级给链接
# ----------------------------------------------------------------------
# 事故（2026-11-10）：问「深圳技术大学人工湖的图片」，高德 ``place/text``
# 模糊匹配到「深圳技术大学人工智能学院」，把该点位评论区的**机房照**当成湖发出去，
# 还配了"湖面开阔"的说明。用户在手机高德上核实过，那张图与"湖"毫无关系。

_POI_PHOTO = "https://store.is.autonavi.com/showpic/884831d85b11e18b0000003194360359"
_POST_LINK = "https://www.example.com/post/123"


def _patch_amap_poi(monkeypatch, title: str, photos: list[str] | None = None) -> None:
    from agent_harness.tools import _amap

    monkeypatch.setattr(
        _amap,
        "poi_search",
        lambda *_a, **_k: (
            {
                "status": 0,
                "data": [{"title": title, "photos": photos or [_POI_PHOTO]}],
            },
            None,
        ),
    )


def _count_localize(monkeypatch) -> list:
    """把下载换成计数器：这一次**一张都不该下**。"""
    calls: list = []
    monkeypatch.setattr(
        _images,
        "localize",
        lambda *args, **_kwargs: (calls.append(args), ("/assets/spots/x.jpg", None))[1],
    )
    return calls


def test_amap_poi_name_mismatch_is_rejected(monkeypatch):
    """高德命中了「人工智能学院」→ 名称对不上，**不许拿它的评论图充数**。"""
    _patch_baike(monkeypatch, None)
    _patch_amap_poi(monkeypatch, "深圳技术大学人工智能学院")
    calls = _count_localize(monkeypatch)

    photo, note = travel._spot_photo("深圳技术大学人工湖", "深圳")
    assert photo is None
    assert "与名称不符" in note
    assert calls == [], "名称不匹配时不该下载任何图片"


def test_amap_name_mismatch_falls_back_to_web_link(monkeypatch):
    """名称不符 + 网页只找到多图帖 → 不发图，把原帖链接交出去。"""
    from agent_harness.tools import _webimg

    _patch_baike(monkeypatch, None)
    _patch_amap_poi(monkeypatch, "深圳技术大学人工智能学院")
    monkeypatch.setattr(
        _webimg,
        "find_photos",
        lambda *_a, **_k: (
            [],
            "图片搜索：同一篇帖子里有多张候选图，无法确定哪张是它",
            {"url": _POST_LINK, "title": "深技大校园随手拍", "count": 3},
        ),
    )

    photo, _note, link = travel._spot_photo_ex("深圳技术大学人工湖", "深圳")
    assert photo is None
    assert link["url"] == _POST_LINK
    assert link["count"] == 3


def test_spot_photos_returns_links_instead_of_ambiguous_photo(monkeypatch):
    """``links[]`` 与 ``missing[]`` 是两回事：名字要落在 links 里，不能算"没找到"。"""
    from agent_harness.tools import _webimg

    _patch_baike(monkeypatch, None)
    _patch_amap_poi(monkeypatch, "深圳技术大学人工智能学院")
    monkeypatch.setattr(
        _webimg,
        "find_photos",
        lambda *_a, **_k: (
            [],
            "图片搜索：同一篇帖子里有多张候选图，无法确定哪张是它",
            {"url": _POST_LINK, "title": "深技大校园随手拍", "count": 2},
        ),
    )

    payload = json.loads(travel.spot_photos("深圳技术大学人工湖", "深圳"))
    assert payload["photos"] == []
    assert payload["missing"] == []
    assert payload["links"][0]["url"] == _POST_LINK
    assert payload["links"][0]["candidates"] == 2
    assert "深圳技术大学人工湖" in payload["notes"]


def test_spot_photos_rejects_non_https_link(monkeypatch):
    """http 链接在前端会被白名单丢掉，给出去就是死链 —— 宁可算"没找到"。"""
    from agent_harness.tools import _webimg

    _patch_baike(monkeypatch, None)
    _patch_amap_poi(monkeypatch, "深圳技术大学人工智能学院")
    monkeypatch.setattr(
        _webimg,
        "find_photos",
        lambda *_a, **_k: (
            [],
            "网页图片：这一页有 2 张合格大图，无法确定哪张是它",
            {"url": "http://insecure.example.com/p/1", "title": "", "count": 2},
        ),
    )

    payload = json.loads(travel.spot_photos("深圳技术大学人工湖", "深圳"))
    assert "links" not in payload
    assert payload["missing"] == ["深圳技术大学人工湖"]


def test_spot_photos_links_are_not_deduped(monkeypatch):
    """链接不参与 30 分钟去重：第二次问还要给，不能被说成"刚给你看过"。"""
    from agent_harness.tools import _webimg

    _patch_baike(monkeypatch, None)
    _patch_amap_poi(monkeypatch, "深圳技术大学人工智能学院")
    monkeypatch.setattr(
        _webimg,
        "find_photos",
        lambda *_a, **_k: (
            [],
            "图片搜索：同一篇帖子里有多张候选图，无法确定哪张是它",
            {"url": _POST_LINK, "title": "深技大校园随手拍", "count": 2},
        ),
    )

    first = json.loads(travel.spot_photos("深圳技术大学人工湖", "深圳"))
    second = json.loads(travel.spot_photos("深圳技术大学人工湖", "深圳"))
    assert first["links"][0]["url"] == _POST_LINK
    assert second["links"][0]["url"] == _POST_LINK


def test_spot_photos_reports_the_matched_poi_name(monkeypatch):
    """返回里带 ``matched_name``：出了错，一眼能看出图来自哪个点位。"""
    _patch_baike(monkeypatch, None)
    _patch_amap_poi(monkeypatch, "深圳大学图书馆")
    _patch_images(monkeypatch, _ImgResp(JPEG))

    payload = json.loads(travel.spot_photos("深圳大学图书馆", "深圳"))
    assert payload["photos"][0]["matched_name"] == "深圳大学图书馆"


def test_prompt_forbids_falling_back_to_a_broader_name():
    """事故补丁（2026-11-10）：说"没找到"之后，模型又拿"深圳技术大学"顶了一张。

    工具已经拒绝把「人工智能学院」的机房照当湖，但模型自己换个更宽的名字再问一次，
    结果还是"拿别的凑"。提示词必须把这条也堵上，否则判据只在工具层生效。
    """
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT as prompt

    assert "换个更宽的名字" in prompt
    assert "校门" in prompt


def test_hint_tells_the_model_not_to_widen_the_query(monkeypatch):
    """`missing` 的 hint 也要说清楚：别再拿上一级地名补图。"""
    _patch_baike(monkeypatch, None)
    _patch_amap_poi(monkeypatch, "深圳技术大学人工智能学院")

    payload = json.loads(travel.spot_photos("深圳技术大学人工湖", "深圳"))
    assert payload["photos"] == []
    assert payload["missing"] == ["深圳技术大学人工湖"]
    assert "broader name" in payload["hint"]


def test_prompt_forbids_falling_back_to_a_broader_name():
    """事故补丁（2026-11-10）：说"没找到"之后，模型又拿"深圳技术大学"顶了一张。

    工具已经拒绝把「人工智能学院」的机房照当湖，但模型自己换个更宽的名字再问一次，
    结果还是"拿别的凑"。提示词必须把这条也堵上，否则判据只在工具层生效。
    """
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT as prompt

    assert "换个更宽的名字" in prompt
    assert "校门" in prompt


def test_hint_tells_the_model_not_to_widen_the_query(monkeypatch):
    """`missing` 的 hint 也要说清楚：别再拿上一级地名补图。"""
    _patch_baike(monkeypatch, None)
    _patch_amap_poi(monkeypatch, "深圳技术大学人工智能学院")

    payload = json.loads(travel.spot_photos("深圳技术大学人工湖", "深圳"))
    assert payload["photos"] == []
    assert payload["missing"] == ["深圳技术大学人工湖"]
    assert "broader name" in payload["hint"]


# ----------------------------------------------------------------------
# 公众场所（学校 / 博物馆 / 图书馆…）先问官网
# ----------------------------------------------------------------------
# 2026-11-11 用户的要求：直接询问博物馆、学校这类公众场所的信息与图片时，
# 应当**优先查官网**。官网是唯一一手图源，百科摘要图可能是徽标，高德是 UGC。


OFFICIAL_PAGE = {
    "url": "https://zs.sztu.edu.cn/info/1086/4169.htm",
    "title": "润园湖",
    "reason": "official_page",
}


def test_public_site_hands_over_the_link_at_once_when_the_official_page_has_several_pictures(
    monkeypatch,
):
    """官网说"这一页好几张，分不清哪张是它" —— 这就是结论，别再换地方猜。"""
    monkeypatch.setattr(
        travel,
        "_official_photo",
        lambda name, city="": (
            None,
            "网页图片：这一页有 3 张合格大图，无法确定哪张是它",
            {**OFFICIAL_PAGE, "count": 3},
        ),
    )
    called: list[str] = []
    monkeypatch.setattr(
        _baike, "lookup_best", lambda *a, **_k: (called.append("baike"), (None, ""))[1]
    )

    photo, note, link = travel._spot_photo_ex("深圳大学图书馆", "深圳")
    assert photo is None
    assert link["count"] == 3
    assert "无法确定" in note
    assert called == []  # 官网已经给出结论，不该再去问百科


def test_public_site_keeps_a_collage_page_as_fallback_not_as_the_answer(monkeypatch):
    """官网"有页、但配图是拼图"只是兜底 —— 还要接着问百科，别把好图挡在外面。

    实测踩过：「深圳大学图书馆」的官网先命中一页"使用指南视频"，图是播放器缩略图；
    当场就把这页当答案，结果百科/高德里明明有实景图，用户却只拿到一个链接。
    """
    monkeypatch.setattr(
        travel,
        "_official_photo",
        lambda name, city="": (None, "官网有这一页，但配图是一张拼图", {**OFFICIAL_PAGE, "count": 0}),
    )
    called: list[str] = []
    monkeypatch.setattr(
        _baike, "lookup_best", lambda *a, **_k: (called.append("baike"), (None, "no entry"))[1]
    )

    photo, note, link = travel._spot_photo_ex("深圳技术大学人工湖", "深圳")
    assert called == ["baike"]  # 继续问了百科
    assert photo is None
    assert link["url"] == OFFICIAL_PAGE["url"]
    assert "拼图" in note


def test_official_all_rejected_falls_back_to_amap_photo(monkeypatch):
    """官网首页候选全被判否时，不能停在链接：继续问百科/高德，拿到真实的校园照。

    对应 2026-12-18 本地实测：深圳技术大学官网首页最新 3 张是活动新闻图
    （室内展台/人物合影等），视觉闸全判否；旧逻辑因 count>=2 立刻返回链接，
    高德同一 POI 明明有合格的校园建筑照却根本没去问。
    """
    monkeypatch.setattr(
        travel,
        "_official_photo",
        lambda name, city="": (
            None,
            "网页图片：这一页 3 张候选都不符合（视觉判否）",
            {**OFFICIAL_PAGE, "count": 3, "_all_rejected": True},
        ),
    )
    baike_calls: list[str] = []
    monkeypatch.setattr(
        _baike,
        "lookup_best",
        lambda *a, **k: (baike_calls.append("baike"), (None, "no entry"))[1],
    )
    first = "https://store.is.autonavi.com/showpic/not-scenery-sign"
    good = "https://store.is.autonavi.com/showpic/campus-building"
    _patch_amap_poi(monkeypatch, "深圳技术大学", photos=[first, good])
    viewed: list[str] = []

    def fake_visual(remote, demand=None):
        viewed.append(remote)
        if remote == first:
            return False, "不是风景或建筑画面（标牌/文字牌）", None, {}
        return True, "", "/assets/spots/campus-building.jpg", {"kind": "photo"}

    monkeypatch.setattr(travel, "_visual_ok", fake_visual)
    monkeypatch.setattr(
        _images,
        "localize",
        lambda *a, **k: ("/assets/spots/campus-building.jpg", None),
    )

    photo, note, link = travel._spot_photo_ex("深圳技术大学", "深圳")

    assert baike_calls == ["baike"], "官网候选全判否后应继续问百科"
    assert viewed == [first, good], "高德候选要逐张过视觉闸，第一张被拒后试第二张"
    assert photo is not None
    assert photo["source"] == "高德地图"
    assert photo["origin"] == good
    assert photo["url"] == "/assets/spots/campus-building.jpg"
    assert link is None and note == ""


def test_official_all_rejected_marks_internal_marker(monkeypatch):
    """只有官网多张候选**全部**被视觉闸判否才打内部标记，不能冒充“分不清”。"""
    page = "https://www.sztu.edu.cn/"
    monkeypatch.setattr(
        _webimg,
        "_static_page_images",
        lambda _url, **_k: (
            [
                {"src": "https://www.sztu.edu.cn/a.jpg", "w": 1600, "h": 900},
                {"src": "https://www.sztu.edu.cn/b.jpg", "w": 1600, "h": 900},
            ],
            "",
        ),
    )
    monkeypatch.setattr(
        _images,
        "localize",
        lambda src, *a, **k: ("/assets/spots/" + str(src).rsplit("/", 1)[-1], None),
    )
    monkeypatch.setattr(
        _vision,
        "describe",
        lambda *a, **k: {
            "kind": "photo",
            "subject": "object",
            "water": "none",
            "water_share": 0.0,
            "time": "day",
            "scene": "outdoor",
            "color": "color",
            "confidence": 0.9,
        },
    )

    photo, note, link = _webimg._photo_from_page(
        page, "深圳技术大学", official=True
    )

    assert photo is None
    assert note and "都不符合" in note
    assert link is not None and link["count"] == 2
    assert link["_all_rejected"] is True


def test_all_rejected_official_page_does_not_stop_next_official_page(monkeypatch):
    """第一张官网页候选全被判否，仍要试下一张官网页，而不是立刻收工给链接。"""
    first = "https://www.sztu.edu.cn/"
    second = "https://www.sztu.edu.cn/xs.htm"
    tried: list[str] = []

    def fake_photo_from_page(page, name, **kwargs):
        tried.append(page)
        if page == first:
            return (
                None,
                "网页图片：这一页 2 张候选都不符合（视觉判否）",
                {"url": first, "title": "首页", "count": 2, "_all_rejected": True},
            )
        return (
            {"url": "/assets/spots/ok.jpg", "origin": "https://www.sztu.edu.cn/ok.jpg"},
            "",
            None,
        )

    monkeypatch.setattr(_webimg, "_official_pages", lambda *a, **k: [first, second])
    monkeypatch.setattr(_webimg, "_photo_from_page", fake_photo_from_page)

    photo, note, link = _webimg._from_pages(
        "深圳深圳技术大学", "深圳技术大学", official_first=True
    )

    assert tried == [first, second]
    assert photo is not None and photo["origin"].endswith("/ok.jpg")
    assert link is None and note == ""


def test_all_rejected_official_link_is_reported_as_no_usable_image(monkeypatch):
    """所有来源都失败时，链接的 reason 要说“没有合适实拍图”，不能说成“分不清”。"""
    monkeypatch.setattr(
        travel,
        "_spot_photos_ex",
        lambda *a, **k: (
            [],
            "官网这一页的候选图没有通过实拍检查",
            {**OFFICIAL_PAGE, "count": 3, "_all_rejected": True},
        ),
    )

    payload = json.loads(
        travel.spot_photos(points=[{"region": "深圳", "spot": "深圳技术大学"}])
    )

    assert payload["photos"] == []
    link = payload["links"][0]
    assert link["reason"] == "no_usable_image"
    assert link["candidates"] == 3
    assert "no_usable_image" in payload["hint"]
    assert "no suitable" in payload["hint"]
    assert "do NOT claim the pictures were ambiguous" in payload["hint"]
    assert "no_usable_image" in payload["note"]


def test_system_prompt_covers_some_images_and_nonempty_photos_must_be_attached():
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT as prompt

    assert "能不能给我一些学校的图片" in prompt
    assert "points=[{\"region\":\"深圳\",\"spot\":\"深圳技术大学\"}]" in prompt
    assert "只要 `photos[]` 非空" in prompt
    assert "不能只写文字介绍而不贴图" in prompt
    assert "no_usable_image" in prompt
    assert "不许说成“几张图分不清" in prompt
    # 原有的硬约束仍在：不许编图、必须逐字复制工具 markdown
    assert "逐字复制本轮工具" in prompt
    assert "16 位哈希" in prompt


def test_a_plain_scenic_spot_is_not_routed_to_the_official_site(monkeypatch):
    """西湖没有"官网"，别为它白跑一趟官网搜索。"""
    asked: list[str] = []
    monkeypatch.setattr(
        travel, "_official_photo", lambda name, city="": (asked.append(name), (None, "", None))[1]
    )
    monkeypatch.setattr(_baike, "lookup_best", lambda *_a, **_k: (None, "no entry"))

    travel._spot_photo_ex("西湖", "杭州")
    assert asked == []


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("深圳技术大学人工湖", True),
        ("深圳博物馆", True),
        ("深圳大学图书馆", True),
        ("深圳湾公园", False),  # 公园只有横幅图，图片搜索本来就更准
        ("西湖", False),
    ],
)
def test_which_names_count_as_public_sites(name, expected):
    assert travel._is_public_site(name) is expected


def test_blocked_link_keeps_its_own_reason_and_wording(monkeypatch):
    """打不开的页面：链接照给，但话术不能混成「图分不清」。

    模型同时看得到 `note` 和 `hint`，而 `hint` 更短、更容易照做。只写一种说法，
    模型就会对着一页它根本没看见的网页编内容。
    """
    from agent_harness.tools import _webimg

    _patch_baike(monkeypatch, None)
    _patch_amap_poi(monkeypatch, "深圳技术大学人工智能学院")
    monkeypatch.setattr(
        _webimg,
        "find_photos",
        lambda *_a, **_k: (
            [],
            "网页图片：搜到了这一页，但打不开（登录墙/反爬），没有取到图",
            {
                "url": _POST_LINK,
                "title": "深技大人工湖怎么走 - 知乎",
                "count": None,
                "reason": "blocked",
            },
        ),
    )

    payload = json.loads(travel.spot_photos("深圳技术大学人工湖", "深圳"))
    assert payload["photos"] == []
    assert payload["links"][0]["reason"] == "blocked"
    assert payload["links"][0]["candidates"] is None
    hint = payload["hint"]
    assert "could not open" in hint
    assert "could not tell which picture" not in hint


def test_hint_covers_both_reasons_when_links_are_mixed(monkeypatch):
    """一条链接定不下、另一条打不开时，两种说法都得给出来。"""
    from agent_harness.tools import _webimg

    _patch_baike(monkeypatch, None)
    _patch_amap_poi(monkeypatch, "深圳技术大学人工智能学院")
    monkeypatch.setattr(
        _webimg,
        "find_photos",
        lambda *_a, **_k: (
            [],
            "网页图片：一页定不下、一页打不开",
            {
                "url": _POST_LINK,
                "title": "深技大校园随手拍",
                "count": 2,
                "reason": "multiple_images",
            },
        ),
    )

    payload = json.loads(travel.spot_photos("深圳技术大学人工湖", "深圳"))
    hint = payload["hint"]
    assert "could not tell which picture" in hint


# ----------------------------------------------------------------------
# 8) 冷却按图片内容算，不按地址（2026-11-11 用户："取过的图要有冷却"）
# ----------------------------------------------------------------------
# 原先 `_shown_at` 记的是 `photo["origin"]`。同一张图从百科、高德、帖子三个
# 入口进来是三个地址，图床再加个签名参数又变一次 —— 按地址记等于没记。


def test_photo_key_follows_content_not_address(tmp_path, monkeypatch):
    """两个不同地址、同样的字节 → 同一个键。"""
    monkeypatch.setattr(_images, "ASSET_DIR", tmp_path)
    (tmp_path / "from-baike.jpg").write_bytes(JPEG)
    (tmp_path / "from-amap.jpg").write_bytes(JPEG)

    a = travel._photo_key({"url": "/assets/spots/from-baike.jpg", "origin": "https://a/1.jpg"})
    b = travel._photo_key({"url": "/assets/spots/from-amap.jpg", "origin": "https://b/2.jpg"})

    assert a == b, "同一张图换了地址也要认出来"
    assert a.startswith("sha1:")


def test_photo_key_differs_for_different_content(tmp_path, monkeypatch):
    monkeypatch.setattr(_images, "ASSET_DIR", tmp_path)
    (tmp_path / "a.jpg").write_bytes(JPEG)
    (tmp_path / "b.png").write_bytes(PNG)

    a = travel._photo_key({"url": "/assets/spots/a.jpg", "origin": "https://a/1.jpg"})
    b = travel._photo_key({"url": "/assets/spots/b.png", "origin": "https://b/2.png"})

    assert a != b


def test_photo_key_falls_back_to_origin_when_file_is_gone(tmp_path, monkeypatch):
    """文件被清理时退回地址：宁可少拦一次，也不能抛。"""
    monkeypatch.setattr(_images, "ASSET_DIR", tmp_path)

    key = travel._photo_key({"url": "/assets/spots/gone.jpg", "origin": "https://a/1.jpg"})

    assert key == "https://a/1.jpg"


def test_same_picture_from_two_sources_is_shown_once(tmp_path, monkeypatch):
    """百科给的和帖子给的是同一张照片时，第二次不该再出现。"""
    monkeypatch.setattr(_images, "ASSET_DIR", tmp_path)
    (tmp_path / "x.jpg").write_bytes(JPEG)
    (tmp_path / "y.jpg").write_bytes(JPEG)

    def _once(name, city="", theme="", want=1, parent=""):
        photo = {
            "url": f"/assets/spots/{'x.jpg' if name == '第一次' else 'y.jpg'}",
            "origin": f"https://{'baike' if name == '第一次' else 'post'}/p.jpg",
            "source": "百度百科",
            "markdown": "![]()",
        }
        return [photo], "", None

    monkeypatch.setattr(travel, "_spot_photos_ex", _once)
    # 同一轮内 15 秒的宽限是给"先 poi_info、再 spot_photos"那种连调用的；
    # 这里验的是**跨轮**冷却，把宽限归零。
    monkeypatch.setattr(travel, "_SAME_TURN_GRACE_S", 0.0)

    first = json.loads(travel.spot_photos("第一次", "深圳"))
    second = json.loads(travel.spot_photos("第二次", "深圳"))

    assert len(first["photos"]) == 1
    assert second["photos"] == []
    assert second["skipped"] == ["第二次"]


# ----------------------------------------------------------------------
# 9) 用户只要链接时，直接给页面（2026-11-11 用户：'特别提出要链接时就直接给相关链接'）
# ----------------------------------------------------------------------
# 这一档以前不存在：要么给图，要么报"没找到"。可是用户没要图时，
# 下载失败、视觉判否都不该让一个**确实存在**的页面消失。


def test_links_only_hands_over_pages_and_no_pictures(monkeypatch):
    from agent_harness.tools import _webimg

    called: list[str] = []

    def _page(name, city="", **k):
        called.append(name)
        return {
            "url": "https://www.lib.szu.edu.cn/",
            "title": "深圳大学图书馆",
            "count": None,
            "reason": "page",
        }

    monkeypatch.setattr(_webimg, "find_page", _page)
    monkeypatch.setattr(
        travel, "_spot_photos_ex", lambda *a, **k: pytest.fail("不该去取图")
    )

    payload = json.loads(travel.spot_photos("深圳大学图书馆", "深圳", links_only=True))

    assert called == ["深圳大学图书馆"]
    assert payload["photos"] == []
    assert payload["links"][0]["url"] == "https://www.lib.szu.edu.cn/"
    assert payload["links"][0]["reason"] == "page"
    # 没打开过页面，就不知道里面有几张图 —— 必须是 None，不是 0
    assert payload["links"][0]["candidates"] is None
    assert "links" in payload["hint"].lower() and "image" in payload["hint"].lower()


def test_links_only_says_so_when_no_page_exists(monkeypatch):
    from agent_harness.tools import _webimg

    monkeypatch.setattr(_webimg, "find_page", lambda *a, **k: None)

    payload = json.loads(travel.spot_photos("某不存在的地方", "深圳", links_only=True))

    assert payload["photos"] == [] and "links" not in payload
    assert payload["missing"] == ["某不存在的地方"]
    assert "never invent" in payload["hint"]


def test_page_kind_and_reason_stay_distinct_for_link_only():
    """`page` 和 `blocked` 必须分开：一个是"没去取图"，一个是"取不到图"。"""
    from agent_harness.tools import _webimg

    assert _webimg._page_kind("https://zhuanlan.zhihu.com/p/1") == "link"
    assert _webimg._site_root("https://www.lib.szu.edu.cn/help/guide/x") == (
        "https://www.lib.szu.edu.cn/"
    )


def test_guide_page_sinks_below_a_real_article():
    from agent_harness.tools import _webimg

    ordered = _webimg._prefer_readable_pages(
        [
            "https://www.lib.szu.edu.cn/help/guide/videos/02",
            "https://www.lib.szu.edu.cn/news/reading-room",
        ]
    )

    assert ordered[0].endswith("/news/reading-room"), "教程页要沉底，不是删掉"


def test_student_essay_page_is_not_a_usable_link():
    """《游深圳博物馆》小学作文：标题里有完整地名，但正文是学生习作。"""
    from agent_harness.tools import _webimg

    items = [
        {
            "title": "游深圳博物馆小学作文",
            "url": "https://www.kxl100.com/zuowen/show/x.html",
        }
    ]
    pool: list[str] = []
    pages = _webimg._collect_pages(
        items, "深圳博物馆", official_only=False, link_pool=pool
    )

    assert pages == [] and pool == []


def test_note_counts_what_is_actually_delivered(tmp_path, monkeypatch):
    """冷却挡掉一张之后，`notes` 不能还写着"凑到 2 张"却只贴 1 张。

    2026-11-12 实测：区域图集第二次提问返回 1 张，`notes` 却写"凑到 2 张（要 5 张）"。
    模型会照抄这句话，然后贴出一张 —— 数字对不上就是自相矛盾。
    """
    monkeypatch.setattr(_images, "ASSET_DIR", tmp_path)
    for name in ("a.jpg", "b.jpg", "c.png"):
        (tmp_path / name).write_bytes(JPEG if name.endswith(".jpg") else PNG)

    def _two(name, city="", theme="", want=1, parent=""):
        files = ["a.jpg", "b.jpg"] if name == "第一次" else ["a.jpg", "c.png"]
        photos = [
            {
                "url": f"/assets/spots/{f}",
                "origin": f"https://x/{f}",
                "source": "网页（sz.bendibao.com）",
                "markdown": "![]()",
            }
            for f in files
        ]
        return photos, "网页图片：凑到 2 张符合的实拍图（要 5 张）", None

    monkeypatch.setattr(travel, "_spot_photos_ex", _two)
    monkeypatch.setattr(travel, "_SAME_TURN_GRACE_S", 0.0)

    travel.spot_photos("第一次", "深圳", count=5)
    second = json.loads(travel.spot_photos("第二次", "深圳", count=5))

    assert len(second["photos"]) == 1, "a.jpg 刚给过、c.png 是新的"
    note = second["notes"]["第二次"]
    assert "1 张这次不重复了" in note, note


# --------------------------------------------------------------------------- #
# point 契约：一个地点 = 一个 point，(region, spot) 必填
# --------------------------------------------------------------------------- #


def _record_points(monkeypatch, calls):
    """替身：记录每个 point 拿到的 (spot, region, parent, want)，回一张图。"""

    def _ex(name, city="", theme="", want=1, parent=""):
        calls.append((name, city, parent, want))
        url = f"/assets/spots/{name}.jpg"
        return (
            [
                {
                    "url": url,
                    "origin": f"https://x/{name}.jpg",
                    "source": "百度百科",
                    "markdown": f"![{name}]({url})",
                }
            ],
            "",
            None,
        )

    monkeypatch.setattr(travel, "_spot_photos_ex", _ex)


def test_points_carry_their_own_region_and_get_one_picture_each(monkeypatch):
    """一条回复横跨两个城市时，每个 point 带自己的 region —— 全局 city 表达不了。"""
    calls: list[tuple] = []
    _record_points(monkeypatch, calls)

    payload = json.loads(
        travel.spot_photos(
            points=[
                {"region": "北京", "spot": "故宫太和殿"},
                {"region": "香港", "spot": "星光大道"},
            ]
        )
    )

    assert calls == [("故宫太和殿", "北京", "", 1), ("星光大道", "香港", "", 1)]
    assert [p["name"] for p in payload["photos"]] == ["故宫太和殿", "星光大道"]
    assert [p["region"] for p in payload["photos"]] == ["北京", "香港"]


def test_viewpoints_of_a_scenic_area_are_separate_points(monkeypatch):
    """景区内的观光点各自走一遍 point，parent 指回景区，各出一张。"""
    calls: list[tuple] = []
    _record_points(monkeypatch, calls)

    payload = json.loads(
        travel.spot_photos(
            points=[
                {"region": "杭州", "spot": "断桥残雪", "parent": "西湖"},
                {"region": "杭州", "spot": "苏堤春晓", "parent": "西湖"},
                {"region": "杭州", "spot": "雷峰塔", "parent": "西湖"},
            ]
        )
    )

    assert calls == [
        ("断桥残雪", "杭州", "西湖", 1),
        ("苏堤春晓", "杭州", "西湖", 1),
        ("雷峰塔", "杭州", "西湖", 1),
    ]
    assert len(payload["photos"]) == 3
    assert {p["parent"] for p in payload["photos"]} == {"西湖"}


def test_count_cannot_multiply_across_points(monkeypatch):
    """多个 point 时 count 必须失效：否则 3 个点 × 5 张 = 15 张。"""
    calls: list[tuple] = []
    _record_points(monkeypatch, calls)

    travel.spot_photos(
        points=[
            {"region": "杭州", "spot": "断桥残雪", "parent": "西湖"},
            {"region": "杭州", "spot": "苏堤春晓", "parent": "西湖"},
            {"region": "杭州", "spot": "雷峰塔", "parent": "西湖"},
        ],
        count=5,
    )

    assert [call[3] for call in calls] == [1, 1, 1]


def test_a_single_viewpoint_does_not_take_count(monkeypatch):
    """景区里的**一个**点位也不是"多机位"：count 同样不生效。"""
    calls: list[tuple] = []
    _record_points(monkeypatch, calls)

    travel.spot_photos(
        points=[{"region": "杭州", "spot": "断桥残雪", "parent": "西湖"}], count=5
    )

    assert calls == [("断桥残雪", "杭州", "西湖", 1)]


def test_an_image_on_the_same_site_is_allowed_even_on_a_private_ip(monkeypatch):
    """校园网里官网常解析到 10.x —— 页面已经打开了，它的图就不该被"公网"判死。

    2026-11-13 实测：``www.sztu.edu.cn`` → ``10.11.154.80``，
    ``public_host`` 判私有，4 张候选全部 "host not allowed"，用户看到的是
    "找到了但下载失败"。同站放行的前提是**这个页面本身已经抓过**，不扩大访问面。
    """
    _patch_images(monkeypatch, _ImgResp(JPEG))
    monkeypatch.setattr(_images, "public_host", lambda host: False)

    url, error = _images.localize(
        "https://zs.sztu.edu.cn/__local/a.jpg",
        allow_any=True,
        trusted_host="zs.sztu.edu.cn",
    )
    assert error is None and url and url.startswith("/assets/spots/")

    # 换了站在同样条件下仍然拒绝：放行只对"同一个站"有效
    url, error = _images.localize(
        "https://evil.example/a.jpg",
        allow_any=True,
        trusted_host="zs.sztu.edu.cn",
    )
    assert url is None and "host not allowed" in error


def test_an_image_on_the_same_site_is_allowed_even_on_a_private_ip(monkeypatch):
    """校园网里官网常解析到 10.x —— 页面已经打开了，它的图就不该被"公网"判死。

    2026-11-13 实测：``www.sztu.edu.cn`` → ``10.11.154.80``，
    ``public_host`` 判私有，4 张候选全部 "host not allowed"，用户看到的是
    "找到了但下载失败"。同站放行的前提是**这个页面本身已经抓过**，不扩大访问面。
    """
    _patch_images(monkeypatch, _ImgResp(JPEG))
    monkeypatch.setattr(_images, "public_host", lambda host: False)

    url, error = _images.localize(
        "https://zs.sztu.edu.cn/__local/a.jpg",
        allow_any=True,
        trusted_host="zs.sztu.edu.cn",
    )
    assert error is None and url and url.startswith("/assets/spots/")

    # 换了站在同样条件下仍然拒绝：放行只对"同一个站"有效
    url, error = _images.localize(
        "https://evil.example/a.jpg",
        allow_any=True,
        trusted_host="zs.sztu.edu.cn",
    )
    assert url is None and "host not allowed" in error


# --------------------------------------------------------------------------- #
# 说话方式：内部规矩与技术细节不许出现在用户面前
# --------------------------------------------------------------------------- #


def test_the_assistant_has_a_name_and_a_warm_voice():
    """用户 2026-11-13 定的：应用叫「旅小游」，语气要天真可爱、有"人味"。"""
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT as prompt

    assert "旅小游" in prompt
    assert "语气词" in prompt
    # 示例要有，否则模型只会"亲切地"说套话
    assert "你好呀" in prompt
    assert "找到啦" in prompt


def test_internal_rules_are_marked_as_not_for_the_user():
    """张数上限、图源名、反爬这类内部信息，只给模型看，不许说给用户。"""
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT as prompt

    assert "永远不要出现在回答里" in prompt
    assert "不要对用户说" in prompt  # 5 张上限那一条
    # 图源与画面标签不许出现在回答里
    assert "不要报图片来源" in prompt
    assert "第二张是夜景" in prompt
    # 没图时用软话，不解释技术原因
    assert "这次没找到合适的图呀" in prompt
    assert "不要解释为什么没图" in prompt


def test_asking_for_more_just_reruns_the_chain():
    """用户说"再来些"时直接重跑，不绕弯、不先解释"上次发过了"。"""
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT as prompt

    assert "再来些" in prompt
    assert "直接照做" in prompt
    # 2026-11-16：再来一张走 repeat=true，由工具优先换角度；复用时必须如实说
    assert "repeat=true" in prompt
    assert "没有新的角度" in prompt or "没有新角度" in prompt


# ----------------------------------------------------------------------
# city 不再必填（2026-11-16：只传 points 时被注册表 0 秒拒绝）
# ----------------------------------------------------------------------


def test_schema_does_not_require_city():
    from agent_harness.tools import build_default_registry

    spec = build_default_registry().get("spot_photos")
    assert spec.parameters.get("required") == []


def test_points_pass_the_registry_gate_without_city(monkeypatch):
    """推荐写法 `points` 自带 region，不该再被 `MissingArguments: ['city']` 秒拒。

    这是用户实测「× 找图片 · 0s」的直接回归锚点 —— 必须走 registry，
    直调函数绕过了那道校验，测不出这个 bug。
    """
    from agent_harness.tools import build_default_registry

    monkeypatch.setattr(
        travel,
        "_spot_photos_ex",
        lambda name, city="", theme="", want=1, parent="": (
            [
                {
                    "url": "/assets/spots/ok.jpg",
                    "origin": "https://x/ok.jpg",
                    "caption": name,
                    "markdown": f"![{name}](/assets/spots/ok.jpg)",
                }
            ],
            "",
            None,
        ),
    )

    out = json.loads(
        build_default_registry().execute(
            "spot_photos",
            json.dumps({"points": [{"region": "深圳", "spot": "深圳湾公园"}]}),
        )
    )
    assert "error" not in out
    assert len(out["photos"]) == 1


def test_names_without_city_tell_the_model_to_add_region():
    """旧写法只给 names 时，给的是可自纠的错误，不是"缺参数"的死胡同。"""
    from agent_harness.tools import build_default_registry

    out = json.loads(
        build_default_registry().execute(
            "spot_photos", json.dumps({"names": "西湖"})
        )
    )
    assert "error" in out
    assert "region" in out["error"]
