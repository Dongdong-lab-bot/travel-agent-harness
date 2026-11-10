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

from agent_harness.tools import _baike, _images, travel

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 200
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200
WEBP = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"\x00" * 100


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


def test_spot_photos_caps_at_four_and_lists_missing(monkeypatch):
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
        travel.spot_photos("西湖,没有图的点,雷峰塔,断桥,苏堤", "杭州")
    )
    assert len(payload["photos"]) + len(payload["missing"]) == travel.MAX_SPOT_PHOTOS
    assert payload["missing"] == ["没有图的点"]


def test_spot_photos_urls_are_all_local(monkeypatch):
    """违例守门：回答里能出现的图，地址只能来自工具（本地 /assets/）。"""
    _patch_baike(monkeypatch, _baike.parse_payload(_baike_payload(image=IMAGE_URL), "西湖"))
    _patch_images(monkeypatch, _ImgResp(JPEG))

    payload = json.loads(travel.spot_photos("西湖"))
    for photo in payload["photos"]:
        assert photo["url"].startswith("/assets/spots/")
        assert photo["markdown"] == f"![西湖]({photo['url']})"


def test_spot_photos_with_no_image_does_not_invent(monkeypatch):
    _patch_baike(monkeypatch, None)
    payload = json.loads(travel.spot_photos("查不到的点"))
    assert payload["photos"] == []
    assert payload["missing"] == ["查不到的点"]
    assert "hint" in payload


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
# 5) 前端与服务端：图能真的被发出去、被画出来
# ----------------------------------------------------------------------


def test_jpg_is_a_servable_suffix():
    """``resolve_static`` 的第二道闸是后缀白名单 —— 少了 .jpg 就是"文件在、发不出"。"""
    import web_server

    assert web_server._CONTENT_TYPES[".jpg"] == "image/jpeg"
    assert web_server._CONTENT_TYPES[".webp"] == "image/webp"


def test_resolve_static_serves_spot_image():
    import web_server

    target = web_server.WEB_DIR / "assets" / "spots"
    target.mkdir(parents=True, exist_ok=True)
    sample = target / "__probe__.jpg"
    sample.write_bytes(JPEG)
    try:
        resolved = web_server.resolve_static("assets/spots/__probe__.jpg")
        assert resolved is not None and resolved.name == "__probe__.jpg"
    finally:
        sample.unlink(missing_ok=True)


def test_frontend_escapes_before_rendering_images():
    """顺序必须是"先转义 → 再图片 → 最后链接"：反过来就是 XSS。"""
    from pathlib import Path

    app_js = (Path(__file__).resolve().parent.parent / "web" / "app.js").read_text(
        encoding="utf-8"
    )
    assert "function escapeHtml" in app_js
    # 只放行本站 /assets/ 与 https，原型 http 不进 <img>
    assert "(?:\\/assets\\/|https:\\/\\/)" in app_js
    # 图片必须排在链接之前：`![a](b)` 里也含 `[a](b)`，顺序反了图片语法会被吃掉。
    assert app_js.index("escapeHtml(text)") < app_js.index(".replace(IMG_RE")
    assert app_js.index(".replace(IMG_RE") < app_js.index(".replace(LINK_RE")


def test_frontend_renders_https_links_only():
    """多图帖降级时要把原帖给出去，所以前端得认 `[文字](https://…)`。

    但**只认 https**：``javascript:`` 是脚本注入，``http`` 在安全上下文里会被拦，
    放行进 href 只会多一个坑。
    """
    from pathlib import Path

    app_js = (Path(__file__).resolve().parent.parent / "web" / "app.js").read_text(
        encoding="utf-8"
    )
    assert "var LINK_RE" in app_js
    assert 'target="_blank"' in app_js
    assert 'rel="noopener' in app_js
    link_line = next(line for line in app_js.splitlines() if "var LINK_RE" in line)
    assert "https:\\/\\/" in link_line
    assert "javascript" not in link_line
    assert "http:" not in link_line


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
