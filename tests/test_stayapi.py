"""StayAPI 酒店价兜底的离线测试：Key 轮换、城市匹配、解析与缓存。

不联网：每个用例都把 ``_stayapi._http_get`` 换成假响应。
"""

from __future__ import annotations

import json

from agent_harness.tools import _stayapi


class FakeResp:
    def __init__(self, status_code: int, payload, headers: dict | None = None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.text = ""

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def _keys(monkeypatch, *keys: str) -> None:
    monkeypatch.setattr(
        _stayapi, "get_stayapi_keys", lambda: list(enumerate(keys, start=1))
    )


def test_keys_read_in_order_and_deduped(monkeypatch):
    env = {
        "STAYAPI_KEY": " first ",
        "STAYAPI_KEY_2": "second",
        "STAYAPI_KEY_3": "",
        "STAYAPI_KEY_4": "first",
        "STAYAPI_KEY_5": "third",
    }
    monkeypatch.setattr(_stayapi, "get_env", lambda name, default="": env.get(name, default))
    assert _stayapi.get_stayapi_keys() == [
        (1, "first"),
        (2, "second"),
        (5, "third"),
    ]


def test_402_free_tier_moves_to_next_key_and_remembers(monkeypatch):
    _keys(monkeypatch, "k1", "k2", "k3")
    seen: list[str] = []

    def fake_get(url, params, key):
        seen.append(key)
        if key == "k1":
            return FakeResp(
                402,
                {
                    "error": {
                        "code": "quota_exceeded",
                        "data": {"code": "free_tier_limit_reached", "message": "free"},
                    }
                },
            )
        return FakeResp(200, {"success": True, "dest_id": 1})

    monkeypatch.setattr(_stayapi, "_http_get", fake_get)
    payload, err = _stayapi._request("/v1/booking/destinations/lookup", {"query": "x"})
    assert err is None and payload["success"] is True
    assert seen == ["k1", "k2"]

    payload, err = _stayapi._request("/v1/booking/destinations/lookup", {"query": "x"})
    assert err is None
    # 第二把 Key 直接顶上；已用尽的 k1 不再重复打
    assert seen == ["k1", "k2", "k2"]
    snap = _stayapi.snapshot()
    assert snap["exhausted"] == [1] and snap["keys"] == 3


def test_invalid_key_and_quota_429_rotate_to_third_key(monkeypatch):
    _keys(monkeypatch, "bad", "quota", "good")
    seen: list[str] = []

    def fake_get(url, params, key):
        seen.append(key)
        if key == "bad":
            return FakeResp(401, {"error": {"code": "INVALID_API_KEY"}})
        if key == "quota":
            return FakeResp(
                429,
                {
                    "error": {
                        "code": "quota_exceeded",
                        "data": {"code": "quota_exceeded", "reset_at": "2099-01-01T00:00:00Z"},
                    }
                },
            )
        return FakeResp(200, {"success": True})

    monkeypatch.setattr(_stayapi, "_http_get", fake_get)
    payload, err = _stayapi._request("/v1/booking/destinations/lookup", {"query": "x"})
    assert err is None and payload == {"success": True}
    assert seen == ["bad", "quota", "good"]
    assert _stayapi.snapshot()["exhausted"] == [1, 2]


def test_rate_limit_429_is_cooldown_not_permanent(monkeypatch):
    _keys(monkeypatch, "k1", "k2")
    seen: list[str] = []

    def fake_get(url, params, key):
        seen.append(key)
        if key == "k1":
            return FakeResp(
                429,
                {"error": {"code": "rate_limit_exceeded", "data": {"retry_after": 30}}},
            )
        return FakeResp(200, {"success": True})

    monkeypatch.setattr(_stayapi, "_http_get", fake_get)
    payload, err = _stayapi._request("/v1/booking/destinations/lookup", {"query": "x"})
    assert err is None and payload["success"] is True
    assert seen == ["k1", "k2"]
    snap = _stayapi.snapshot()
    assert snap["exhausted"] == [] and snap["rate_limited"] == [1]

    # 冷却期内直接跳过 k1，不再打它
    payload, err = _stayapi._request("/v1/booking/destinations/lookup", {"query": "x"})
    assert err is None and seen == ["k1", "k2", "k2"]


def test_all_keys_exhausted_reports_without_leaking_key(monkeypatch):
    _keys(monkeypatch, "secret-a", "secret-b")

    def fake_get(url, params, key):
        return FakeResp(
            402,
            {"error": {"data": {"code": "free_tier_limit_reached", "message": "used up"}}},
        )

    monkeypatch.setattr(_stayapi, "_http_get", fake_get)
    payload, err = _stayapi._request("/v1/booking/destinations/lookup", {"query": "x"})
    assert payload is None
    assert "quota exhausted" in err
    assert "secret-a" not in err and "secret-b" not in err
    assert _stayapi.snapshot()["exhausted"] == [1, 2]


def test_destination_lookup_uses_zh_cn_and_picks_city_not_first_hotel(monkeypatch):
    _keys(monkeypatch, "k1")
    calls: list[dict] = []

    def fake_get(url, params, key):
        calls.append({"url": url, "params": params, "key": key})
        return FakeResp(
            200,
            {
                "success": True,
                "query": "茂名",
                "dest_id": 2292640,
                "dest_type": "HOTEL",
                "normalized_query": "维也纳国际酒店茂名信宜新尚路店, 信宜, 广东, 中国",
                "suggestions": [
                    {"dest_id": 2292640, "dest_type": "HOTEL", "label": "维也纳国际酒店茂名信宜新尚路店, 信宜, 广东, 中国"},
                    {"dest_id": 5817435, "dest_type": "HOTEL", "label": "维也纳国际酒店 (广东茂名万达广场店), 茂名, 广东, 中国"},
                    {"dest_id": -1917982, "dest_type": "CITY", "label": "茂名, 广东, 中国"},
                    {"dest_id": 4131889, "dest_type": "HOTEL", "label": "茂名温德姆至尊酒店, 茂名, 广东, 中国"},
                ],
            },
        )

    monkeypatch.setattr(_stayapi, "_http_get", fake_get)
    dest, err = _stayapi.lookup_booking_destination("茂名市")
    assert err is None
    assert dest["dest_id"] == -1917982 and dest["dest_type"] == "CITY"
    assert dest["label"] == "茂名, 广东, 中国"
    assert calls[0]["params"] == {"query": "茂名市", "language": "zh-cn"}

    # 同一城市第二次走进程内缓存，不再花 credit
    dest2, err = _stayapi.lookup_booking_destination("茂名")
    assert err is None and dest2["dest_id"] == -1917982
    assert len(calls) == 1


def test_destination_lookup_rejects_non_city_or_mismatched_city(monkeypatch):
    _keys(monkeypatch, "k1")

    def fake_get(url, params, key):
        return FakeResp(
            200,
            {
                "success": True,
                "dest_id": 2292640,
                "dest_type": "HOTEL",
                "suggestions": [
                    {"dest_id": 2292640, "dest_type": "HOTEL", "label": "某酒店, 茂名, 广东, 中国"},
                    {"dest_id": -237874, "dest_type": "CITY", "label": "名古屋市, 愛知県, 日本"},
                ],
            },
        )

    monkeypatch.setattr(_stayapi, "_http_get", fake_get)
    dest, err = _stayapi.lookup_booking_destination("茂名")
    assert dest is None
    assert "没匹配到城市" in err
    assert _stayapi.snapshot()["dest_cached"] == 0


def test_booking_search_parses_cny_total_nightly_filters_and_caches(monkeypatch):
    _keys(monkeypatch, "k1")
    calls: list[tuple[str, dict]] = []

    def fake_get(url, params, key):
        path = url.replace(_stayapi.BASE, "")
        calls.append((path, params))
        if path.endswith("/destinations/lookup"):
            return FakeResp(
                200,
                {
                    "success": True,
                    "suggestions": [
                        {"dest_id": -1917982, "dest_type": "CITY", "label": "茂名, 广东, 中国"}
                    ],
                },
            )
        assert path == "/v1/booking/search"
        return FakeResp(
            200,
            {
                "success": True,
                "url": "https://www.booking.com/searchresults.html?dest_id=-1917982",
                "data": {
                    "search_url": "https://www.booking.com/searchresults.html?dest_id=-1917982",
                    "hotels": [
                        {
                            "hotel_id": "1",
                            "name": "茂名温德姆至尊酒店",
                            "price": {"amount": 1145.8, "currency": "CNY"},
                            "free_cancellation": False,
                            "rating": {"score": 9.0, "review_count": 100},
                            "address": "茂名市",
                        },
                        {
                            "hotel_id": "2",
                            "name": "维也纳酒店茂名火车站店",
                            "price": {"amount": 534.0, "currency": "CNY"},
                            "free_cancellation": True,
                        },
                        {
                            "hotel_id": "3",
                            "name": "外币酒店",
                            "price": {"amount": 641.0, "currency": "USD"},
                        },
                        {"hotel_id": "4", "name": "无价酒店", "price": None},
                        {
                            "hotel_id": "5",
                            "name": "亚朵酒店",
                            "price": {"amount": 642.0, "currency": "CNY"},
                            "free_cancellation": True,
                        },
                    ],
                },
            },
        )

    monkeypatch.setattr(_stayapi, "_http_get", fake_get)
    result, err = _stayapi.search_booking_hotels(
        "茂名", "2026-12-26", "2026-12-28", adults=2, rooms=1, limit=5,
        min_price=300, max_price=600,
    )
    assert err is None and result is not None
    # 维也纳 534 两晚→每晚 267，低于 min_price=300 被过滤；外币/无价跳过
    assert [h["name"] for h in result["hotels"]] == ["亚朵酒店", "茂名温德姆至尊酒店"]
    assert [h["total_price_cny"] for h in result["hotels"]] == [642, 1146]
    assert [h["price_per_night_cny"] for h in result["hotels"]] == [321, 573]
    assert all(h["total_includes_taxes"] is None for h in result["hotels"])
    assert result["hotels"][0]["free_cancellation"] is True
    assert result["hotels"][0]["booking_url"] == "https://www.booking.com/searchresults.html?dest_id=-1917982"
    assert result["dest_id"] == -1917982 and result["count"] == 2
    assert result["source_url"].startswith("https://www.booking.com/")

    search_params = calls[1][1]
    assert search_params["market"] == "cn" and search_params["language"] == "zh-cn"
    assert search_params["currency"] == "CNY"
    assert search_params["dest_id"] == "-1917982" and search_params["dest_type"] == "CITY"
    assert search_params["checkin"] == "2026-12-26" and search_params["checkout"] == "2026-12-28"
    assert search_params["adults"] == 2 and search_params["rooms"] == 1

    # 同城市同日期再查（不同 limit/价格筛选）只重解析缓存，不再请求网络
    result2, err2 = _stayapi.search_booking_hotels(
        "茂名", "2026-12-26", "2026-12-28", adults=2, rooms=1, limit=1,
    )
    assert err2 is None and result2["hotels"][0]["name"] == "维也纳酒店茂名火车站店"
    assert len(result2["hotels"]) == 1
    assert len(calls) == 2


def test_booking_search_rejects_bad_dates_without_network(monkeypatch):
    _keys(monkeypatch, "k1")

    def forbidden(*_a, **_k):
        raise AssertionError("日期非法时不应联网")

    monkeypatch.setattr(_stayapi, "_http_get", forbidden)
    assert _stayapi.search_booking_hotels("茂名", "2026-12-28", "2026-12-26")[1]
    assert _stayapi.search_booking_hotels("茂名", "12-26", "2026-12-28")[1]


def test_no_keys_means_no_network(monkeypatch):
    monkeypatch.setattr(_stayapi, "get_stayapi_keys", lambda: [])
    monkeypatch.setattr(
        _stayapi, "_http_get", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("不应联网"))
    )
    payload, err = _stayapi._request("/v1/booking/destinations/lookup", {"query": "x"})
    assert payload is None and "no STAYAPI_KEY" in err
    assert _stayapi.has_keys() is False


def test_live_price_falls_back_to_stayapi_for_unknown_city(monkeypatch):
    from agent_harness.tools import live_price

    monkeypatch.setattr(live_price, "_china_today", lambda: __import__("datetime").date(2026, 12, 18))
    monkeypatch.setattr(live_price, "resolve_hotel_city_id_dynamic", lambda _city: None)
    monkeypatch.setattr(
        live_price,
        "_fetch_hotel_html",
        lambda url: (_ for _ in ()).throw(AssertionError("unknown city 不该先打 Trip.com")),
    )
    monkeypatch.setattr(_stayapi, "get_stayapi_keys", lambda: [(1, "k1")])

    def fake_search(*_args, **_kwargs):
        return {
            "hotels": [
                {
                    "name": "茂名温德姆至尊酒店",
                    "price_per_night_cny": 573,
                    "total_price_cny": 1146,
                    "total_includes_taxes": None,
                    "free_cancellation": False,
                    "hotel_id": "1",
                    "booking_url": "https://www.booking.com/searchresults.html?dest_id=-1917982",
                    "currency": "CNY",
                    "rank": 1,
                }
            ],
            "count": 1,
            "source_url": "https://www.booking.com/searchresults.html?dest_id=-1917982",
            "dest_id": -1917982,
            "dest_label": "茂名, 广东, 中国",
            "nights": 2,
            "adults": 2,
            "rooms": 1,
        }, None

    monkeypatch.setattr(_stayapi, "search_booking_hotels", fake_search)
    data = json.loads(live_price.search_live_hotels("未知小城", "2026-12-26", "2026-12-28"))
    assert "error" not in data
    assert data["fallback"] is True and data["fallback_reason"] == "trip_unknown_city"
    assert "StayAPI" in data["source"] and "Booking.com" in data["source"]
    assert data["count"] == 1 and data["hotels"][0]["total_price_cny"] == 1146
    assert data["city_id"] is None
    assert "以 Booking.com 预订页支付金额为准" in data["price_note"]
    assert "查询时间" in data["price_note"]
    assert data["stayapi_dest_id"] == -1917982
    assert data["read_method"] == "stayapi_booking" and data["is_live"] is True


def _trip_hotel_html() -> str:
    return (
        '<div class="hotel-card-versionb" id="111">'
        '<span class="hotelName">测试酒店A</span>'
        '<div class="room-price">CNY 300 CNY 250 總額： CNY500 1間 x 2晚（連稅及附加費） 免費取消</div>'
        '<span class="sale">CNY250</span></div>'
    )


def test_live_price_trip_success_does_not_touch_stayapi(monkeypatch):
    from datetime import date
    from agent_harness.tools import live_price

    monkeypatch.setattr(live_price, "_china_today", lambda: date(2026, 12, 18))
    monkeypatch.setattr(live_price, "_fetch_hotel_html", lambda url: (_trip_hotel_html(), url, "http_html"))
    monkeypatch.setattr(_stayapi, "get_stayapi_keys", lambda: [(1, "k1")])
    monkeypatch.setattr(
        _stayapi,
        "search_booking_hotels",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("Trip.com 有结果时不该兜底")),
    )
    data = json.loads(live_price.search_live_hotels("杭州", "2026-12-25", "2026-12-27"))
    assert data["count"] == 1 and "fallback" not in data


def test_live_price_falls_back_when_trip_page_has_no_priced_hotel(monkeypatch):
    from datetime import date
    from agent_harness.tools import live_price

    monkeypatch.setattr(live_price, "_china_today", lambda: date(2026, 12, 18))
    monkeypatch.setattr(
        live_price,
        "_fetch_hotel_html",
        lambda url: ("<html><body><div class='empty'>暂无酒店</div></body></html>", url, "http_html"),
    )
    monkeypatch.setattr(_stayapi, "get_stayapi_keys", lambda: [(1, "k1")])
    monkeypatch.setattr(
        _stayapi,
        "search_booking_hotels",
        lambda *_a, **_k: ({"hotels": [{"name": "兜底酒店", "price_per_night_cny": 200, "total_price_cny": 400}], "count": 1, "source_url": "https://www.booking.com/x", "dest_id": -1, "dest_label": "杭州", "nights": 2, "adults": 2, "rooms": 1}, None),
    )
    data = json.loads(live_price.search_live_hotels("杭州", "2026-12-25", "2026-12-27"))
    assert data["fallback"] is True and data["fallback_reason"] == "trip_no_priced_hotels"
    assert data["hotels"][0]["name"] == "兜底酒店"


def test_live_price_unknown_city_keeps_error_when_fallback_has_no_hotels(monkeypatch):
    from agent_harness.tools import live_price

    monkeypatch.setattr(live_price, "resolve_hotel_city_id_dynamic", lambda _city: None)
    monkeypatch.setattr(_stayapi, "get_stayapi_keys", lambda: [(1, "k1")])
    monkeypatch.setattr(
        _stayapi,
        "search_booking_hotels",
        lambda *_a, **_k: ({"hotels": [], "count": 0, "source_url": "", "dest_id": None, "dest_label": ""}, None),
    )
    data = json.loads(live_price.search_live_hotels("未知小城", "2026-12-26", "2026-12-28"))
    assert "unknown city" in data["error"]
    assert "fallback" not in data


def test_prefecture_city_known_in_table_no_longer_unknown():
    """茂名、毕节这类地级市已补进城市表，不应再走 unknown city 兜底。"""
    from agent_harness.tools import live_price

    assert live_price.resolve_hotel_city_id("茂名") == live_price.resolve_hotel_city_id("茂名市")
    assert live_price.resolve_hotel_city_id("茂名") is not None
    assert live_price.resolve_hotel_city_id("毕节") == 22031


def test_live_price_exposes_stayapi_in_tool_description_and_prompt():
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT as prompt
    from agent_harness.tools import build_default_registry

    registry = build_default_registry()
    assert "StayAPI" in prompt or "Booking.com" in prompt
    assert "Booking.com 公开搜索页" in prompt
    assert "total_includes_taxes" in prompt and "不要声称已含税" in prompt
    desc = registry.get("search_live_hotels").description
    assert "StayAPI" in desc
    assert "fallback" in desc


def test_parse_booking_hotels_keeps_location_when_present():
    payload = {"data": {"hotels": [{
        "hotel_id": "9", "name": "海边酒店", "price": {"amount": 800, "currency": "CNY"},
        "latitude": 18.25, "longitude": 109.51, "address": "三亚市某路",
    }], "search_url": "https://example.org"}}
    rows, _ = _stayapi.parse_booking_hotels(payload, nights=2, rooms=1)
    assert rows[0]["location"] == {"lat": 18.25, "lng": 109.51}
    assert rows[0]["hotel_id"] == "9"


def test_hotel_meal_status_yes_no_unknown(monkeypatch):
    _stayapi.reset_state()
    monkeypatch.setattr(_stayapi, "_request", lambda path, params: (
        {"success": True, "data": {"rates": [
            {"breakfast_included": False, "mealplan": "BREAKFAST_EXCLUDED"},
            {"breakfast_included": True, "mealplan": "BREAKFAST_INCLUDED"},
        ]}}, None))
    assert _stayapi.hotel_meal_status("111", "2026-12-29", "2026-12-31") == "yes"

    _stayapi.reset_state()
    monkeypatch.setattr(_stayapi, "_request", lambda path, params: (
        {"success": True, "data": {"rates": [{"breakfast_included": False}]}}, None))
    assert _stayapi.hotel_meal_status("222", "2026-12-29", "2026-12-31") == "no"

    _stayapi.reset_state()
    monkeypatch.setattr(_stayapi, "_request", lambda path, params: (None, "offline"))
    assert _stayapi.hotel_meal_status("333", "2026-12-29", "2026-12-31") == "unknown"
    _stayapi.reset_state()
    monkeypatch.setattr(_stayapi, "_request", lambda path, params: (
        {"success": True, "data": {"rates": [{"breakfast_included": False}]}}, None))
    assert _stayapi.hotel_meal_status("https://ab", "2026-12-29", "2026-12-31") == "unknown"
    _stayapi.reset_state()


def test_booking_search_paginates_when_multi_page_requested(monkeypatch):
    """默认只给 25 家/页；附近核验要显式带 rows_per_page=100 并翻页，
    否则像深圳 477 家里第 4 页才出现的附近酒店永远查不到。"""
    _stayapi.reset_state()
    _keys(monkeypatch, "k1")
    monkeypatch.setattr(
        _stayapi,
        "lookup_booking_destination",
        lambda city: ({"dest_id": -1925268, "dest_type": "CITY", "label": "深圳"}, None),
    )
    calls = []

    def fake_get(url, params, key):
        calls.append((url, dict(params)))
        page = int(params.get("offset", 0)) // int(params.get("rows_per_page", 100))
        hotels = [
            {
                "hotel_id": str(page + 1),
                "name": f"第{page + 1}页酒店",
                "price": {"amount": 300 + page, "currency": "CNY"},
                "latitude": 22.54,
                "longitude": 114.06,
            }
        ]
        return FakeResp(200, {
            "success": True,
            "data": {
                "hotels": hotels,
                "search_url": "https://www.booking.com/searchresults.html",
                "pagination": {"has_next_page": page < 1, "total_pages": 2},
            },
        })

    monkeypatch.setattr(_stayapi, "_http_get", fake_get)
    result, err = _stayapi.search_booking_hotels(
        "深圳", "2026-12-26", "2026-12-28", adults=1, rooms=1,
        limit=500, max_pages=2,
    )
    assert err is None and result is not None
    assert len(calls) == 2
    assert calls[0][1]["rows_per_page"] == 100 and calls[0][1]["offset"] == 0
    assert calls[1][1]["rows_per_page"] == 100 and calls[1][1]["offset"] == 100
    assert [h["name"] for h in result["hotels"]] == ["第1页酒店", "第2页酒店"]
    assert result["count"] == 2

    # 同一页数上限 + 同条件命中缓存，不再翻页
    result2, _ = _stayapi.search_booking_hotels(
        "深圳", "2026-12-26", "2026-12-28", adults=1, rooms=1, limit=1, max_pages=2,
    )
    assert len(calls) == 2 and len(result2["hotels"]) == 1
    _stayapi.reset_state()
