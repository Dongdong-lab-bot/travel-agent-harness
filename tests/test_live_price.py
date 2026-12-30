"""个人自用实时价格工具（公开页浏览器读取）的离线测试。

不发任何真实网络请求 / 不启动浏览器：只测 URL 构造、日期校验、HTML 解析和
降级报错。真实 Edge 实机验证在开发时单独执行。
"""

from __future__ import annotations

import json
from datetime import date

from agent_harness.tools import build_default_registry, live_price


FLIGHT_HTML = """
<div class="flight-item">
  <div class="airline-name">甲航空</div>
  <span class="plane-No">AB1234 测试机型</span>
  <div class="time">08:00</div><div class="airport">出发机场 T1</div>
  <div class="time">10:00</div><div class="airport">到达机场 T2</div>
  <span class="price">￥500 起</span>
</div>
<div class="flight-item">
  <div class="airline-name">乙航空</div>
  <span class="plane-No">CD5678 测试机型</span>
  <div class="time">22:50</div><div class="airport">宝安国际机场 T3</div>
  <div class="time">01:00 +1天</div><div class="airport">萧山国际机场 T3</div>
  <span class="price">￥360 起</span>
</div>
<div class="flight-item">
  <div class="airline-name">通程航班</div>
  <span class="plane-No">东航 MU2478</span><span class="plane-No">东航 MU2645</span>
  <div class="time">10:55</div><div class="airport">宝安国际机场 T3</div>
  <div class="time">16:35</div><div class="airport">萧山国际机场 T4</div>
  <span class="price">￥610 起</span>
</div>
"""

HOTEL_HTML = """
<div class="hotel-card-versionb" id="111">
  <span class="hotelName"> 测试酒店A </span>
  <div class="room-price">CNY 300 CNY 250 總額： CNY500 1間 x 2晚（連稅及附加費） 免費取消</div>
  <span class="sale">CNY250</span>
</div>
<div class="hotel-card-versionb" id="222">
  <span class="hotelName"> 测试酒店B </span>
  <div class="room-price">CNY 520 CNY 471 總額： CNY999 1間 x 2晚（連稅及附加費） 免費取消</div>
  <span class="sale">CNY471</span>
</div>
<div class="hotel-card-versionb" id="333">
  <span class="hotelName"> 测试酒店C </span>
  <div class="room-price">CNY 900 CNY 800 總額： CNY1600 1間 x 2晚（連稅及附加費）</div>
  <span class="sale">CNY800</span>
</div>
"""


def test_parse_ctrip_flights_sorted_fields_and_transfer_flag():
    rows = live_price.parse_ctrip_flights_html(FLIGHT_HTML, limit=5)
    assert [r["flight_numbers"] for r in rows] == [
        ["CD5678"],
        ["AB1234"],
        ["MU2478", "MU2645"],
    ]
    assert [r["price_cny"] for r in rows] == [360, 500, 610]
    first = rows[0]
    assert first["airline"] == "乙航空"
    assert first["departure_time"] == "22:50"
    assert first["arrival_time"] == "01:00"
    assert first["arrival_day_offset"] == 1
    assert first["is_direct"] is True
    assert first["departure_airport"] == "宝安国际机场 T3"
    assert rows[2]["is_direct"] is False


def test_parse_trip_hotels_real_names_prices_taxes_and_links():
    rows = live_price.parse_trip_hotels_html(
        HOTEL_HTML,
        city_id=17,
        checkin="2026-12-25",
        checkout="2026-12-27",
        adults=3,
        rooms=2,
        final_url="https://hk.trip.com/hotels/list?city=17",
        limit=5,
    )
    assert [r["name"] for r in rows] == ["测试酒店A", "测试酒店B", "测试酒店C"]
    assert [r["price_per_night_cny"] for r in rows] == [250, 471, 800]
    assert [r["total_price_cny"] for r in rows] == [500, 999, 1600]
    assert all(r["total_includes_taxes"] for r in rows)
    assert rows[0]["free_cancellation"] is True
    assert rows[2]["free_cancellation"] is False
    assert "hotelId=111" in rows[0]["booking_url"]
    assert "crn=2" in rows[0]["booking_url"] and "adult=3" in rows[0]["booking_url"]
    assert [r["rank"] for r in rows] == [1, 2, 3]


def test_parse_trip_hotels_support_english_total_and_max_price_filter():
    html = """
    <div class="hotel-card-versionb" id="999">
      <span class="hotelName">Example Hotel</span>
      <div class="room-price">CNY 300 CNY 149 Total price: CNY 316 1 room × 2 nights incl. taxes &amp; fees Free Cancellation</div>
      <span class="sale">CNY 149</span>
    </div>
    """
    rows = live_price.parse_trip_hotels_html(html, limit=5, max_price=100)
    assert rows == [], "max_price 应过滤掉 nightly>100 的酒店"
    rows = live_price.parse_trip_hotels_html(html, limit=5, min_price=100, max_price=200)
    assert len(rows) == 1
    assert rows[0]["price_per_night_cny"] == 149
    assert rows[0]["total_price_cny"] == 316
    assert rows[0]["total_includes_taxes"] is True
    assert rows[0]["free_cancellation"] is True


def test_city_and_airport_resolution_does_not_guess_unknown():
    assert live_price.resolve_airport_code("深圳") == "SZX"
    assert live_price.resolve_airport_code(" 杭州市 ") == "HGH"
    assert live_price.resolve_airport_code("hgh") == "HGH"
    assert live_price.resolve_airport_code("不存在的城市") == ""
    assert live_price.resolve_hotel_city_id("杭州") == 17
    assert live_price.resolve_hotel_city_id("杭州市") == 17
    assert live_price.resolve_hotel_city_id("17") == 17
    assert live_price.resolve_hotel_city_id("不存在") is None
    assert live_price.resolve_hotel_city_id("0") is None


def test_dynamic_city_resolution_uses_keyword_lookup_and_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(live_price, "_DYNAMIC_CITY_IDS_PATH", tmp_path / "dyn.json")
    called = {}

    def fake_lookup(keywords, **kwargs):
        called["keywords"] = keywords
        return [{"query": "毕节", "keyword": "畢節", "trip_type": "CT", "hotel_id": "",
                 "city_id": 22031, "city_name": "畢節"}]

    monkeypatch.setattr(live_price, "keyword_lookup", fake_lookup)
    assert live_price.resolve_hotel_city_id_dynamic("毕节") == 22031
    assert called["keywords"] == ["毕节"]
    assert (tmp_path / "dyn.json").exists()

    def forbidden(*_a, **_k):
        raise AssertionError("写入缓存后不应再次启动浏览器")

    monkeypatch.setattr(live_price, "keyword_lookup", forbidden)
    assert live_price.resolve_hotel_city_id_dynamic("毕节") == 22031

    monkeypatch.setattr(live_price, "keyword_lookup", lambda *a, **k: [])
    assert live_price.resolve_hotel_city_id_dynamic("完全不存在的地方") is None


def test_named_hotel_url_carries_hotel_id_search_value():
    url = live_price._named_hotel_url(305, "121052474", "海友酒店", "2026-12-29", "2026-12-31", 2, 1)
    assert "city=305" in url and "searchType=H" in url
    assert "searchValue=31%7C121052474_31_121052474_1" in url
    assert "crn=1" in url and "checkin=2026-12-29" in url


def test_city_table_covers_prefecture_level_cold_cities():
    assert live_price.resolve_hotel_city_id("毕节") == 22031
    assert live_price.resolve_hotel_city_id("汕尾") == 1436
    assert live_price.resolve_hotel_city_id("恩施") is not None
    assert live_price.resolve_hotel_city_id("大兴安岭") is not None


def test_search_live_flights_uses_ctrip_page_and_returns_live_metadata(monkeypatch):
    called: dict = {}
    monkeypatch.setattr(live_price, "_china_today", lambda: date(2026, 12, 18))

    def fake_render(url):
        called["url"] = url
        # 正常页面页脚也会有“验证码登录”，不能被当成拦截页
        return FLIGHT_HTML, url, "深圳到杭州机票", "深圳航空 登录 注册 验证码登录 安全中心"

    monkeypatch.setattr(live_price, "_render_flights", fake_render)
    data = json.loads(
        live_price.search_live_flights("深圳", "杭州", "2026-12-25", 2, 2)
    )
    assert called["url"] == (
        "https://flights.ctrip.com/online/list/oneway-szx-hgh"
        "?depdate=2026-12-25&cabin=y_s_c_f&adult=2&child=0&infant=0"
    )
    assert data["count"] == 2 and data["total_parsed"] == 3
    assert [f["price_cny"] for f in data["flights"]] == [360, 500]
    assert data["flights"][0]["arrival_day_offset"] == 1
    assert data["is_live"] is True and data["currency"] == "CNY"
    assert data["source_url"] == called["url"]
    assert data["fetched_at"] and data["price_note"]
    assert "以支付页为准" in data["price_note"]


def test_search_live_flights_rejects_bad_input_before_browser(monkeypatch):
    def forbidden(*_a, **_k):
        raise AssertionError("参数错误时不应打开浏览器")

    monkeypatch.setattr(live_price, "_render_flights", forbidden)
    monkeypatch.setattr(live_price, "_china_today", lambda: date(2026, 12, 18))
    bad_airport = json.loads(live_price.search_live_flights("不存在", "杭州", "2026-12-25"))
    assert "error" in bad_airport and "unknown airport" in bad_airport["error"]
    past = json.loads(live_price.search_live_flights("深圳", "杭州", "2020-01-01"))
    assert "error" in past and "past" in past["error"]
    bad_date = json.loads(live_price.search_live_flights("深圳", "杭州", "12-25"))
    assert "error" in bad_date
    same = json.loads(live_price.search_live_flights("SZX", "深圳", "2026-12-25"))
    assert "error" in same and "same" in same["error"]


def test_search_live_flights_does_not_bypass_captcha(monkeypatch):
    monkeypatch.setattr(live_price, "_china_today", lambda: date(2026, 12, 18))
    monkeypatch.setattr(
        live_price,
        "_render_flights",
        lambda url: ("", url, "验证", "请完成安全验证，拖动滑块"),
    )
    data = json.loads(live_price.search_live_flights("深圳", "杭州", "2026-12-25"))
    assert "error" in data and "人机验证" in data["error"]
    assert "不要绕过" in data["hint"] and "source_url" in data


def test_search_live_hotels_uses_city_id_crn_and_filters(monkeypatch):
    called: dict = {}
    monkeypatch.setattr(live_price, "_china_today", lambda: date(2026, 12, 18))

    def fake_fetch(url):
        called["url"] = url
        return HOTEL_HTML, url, "http_html"

    monkeypatch.setattr(live_price, "_fetch_hotel_html", fake_fetch)
    data = json.loads(
        live_price.search_live_hotels(
            "杭州", "2026-12-25", "2026-12-27", adults=3, rooms=2, limit=2
        )
    )
    assert "city=17" in called["url"]
    assert "crn=2" in called["url"] and "adult=3" in called["url"]
    assert "checkin=2026-12-25" in called["url"]
    assert data["nights"] == 2 and data["adults"] == 3 and data["rooms"] == 2
    assert data["count"] == 2 and data["is_live"] is True
    assert [h["total_price_cny"] for h in data["hotels"]] == [500, 999]
    assert data["source_url"] == called["url"]
    assert data["fetched_at"] and "以Trip.com 预订支付页为准" in data["price_note"]
    assert "非官方实时 API" in data["source"]


def test_search_live_hotels_bad_city_and_dates_do_not_fetch(monkeypatch):
    # 未知城市会走浏览器联想查询；离线单测模拟未命中。
    monkeypatch.setattr(live_price, "keyword_lookup", lambda *args, **kwargs: [])
    def forbidden(_url):
        raise AssertionError("参数错误时不应联网")

    monkeypatch.setattr(live_price, "_fetch_hotel_html", forbidden)
    monkeypatch.setattr(live_price, "_china_today", lambda: date(2026, 12, 18))
    assert "error" in json.loads(
        live_price.search_live_hotels("火星", "2026-12-25", "2026-12-27")
    )
    assert "error" in json.loads(
        live_price.search_live_hotels("杭州", "2026-12-27", "2026-12-25")
    )
    assert "error" in json.loads(
        live_price.search_live_hotels("杭州", "2020-12-25", "2020-12-27")
    )
    assert "error" in json.loads(
        live_price.search_live_hotels("杭州", "2026-12-25", "2026-12-27", min_price=500, max_price=200)
    )


def test_live_price_tools_are_registered_and_prompt_describes_them():
    registry = build_default_registry()
    names = set(registry.names())
    assert {"search_live_flights", "search_live_hotels"} <= names
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT as prompt

    assert "search_live_flights" in prompt
    assert "search_live_hotels" in prompt
    assert "以预订页" in prompt
    assert "页面展示价，以支付页为准" in prompt
    assert "绝不拿模拟价" in prompt


def test_prompt_and_descriptions_keep_nearby_poi_and_live_prices_separate():
    """附近地图 POI 与实时价是两套数据：规则层必须明说不可拼接（防店名对不上）。"""
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT as prompt
    from agent_harness.tools import build_default_registry

    assert "附近位置与实时价是两套互相独立的数据，绝不能混着报" in prompt
    assert "没有共同编号，同一家店写法也可能" in prompt
    assert "未按离你的距离筛选" in prompt
    assert "禁止把地图店名和实时价金额合成一行" in prompt
    assert 'search_nearby(keyword="酒店")' in prompt
    assert "每条结果同时写出工具返回的 `address` 作为具体地址" in prompt
    assert "不能编造或补全门牌号" in prompt
    # 按景点/地标查附近带价酒店（near）：建议酒店就是景点旁那家，不得拿全城最低价顶替
    assert "**加传 `near`**" in prompt
    assert "住迪士尼旁边" in prompt
    assert "不要拿全城最低价酒店顶替" in prompt
    assert "按 `distance_m` 由近到远排序" in prompt
    assert "必须加传 `near`" in prompt

    registry = build_default_registry()
    live_desc = registry.get("search_live_hotels").description
    assert "不传 near 时按城市整城查询、按总价排序" in live_desc
    assert "带 near 时还返回每家的 distance_m" in live_desc
    assert "rank=1 就是离该点最近的有价酒店" in live_desc
    assert "不要把这些价格挂到" in live_desc
    nearby_desc = registry.get("search_nearby").description
    assert "NO prices" in nearby_desc
    assert "search_live_hotels" in nearby_desc
    find_stay_desc = registry.get("find_stay").description
    assert "NO prices" in find_stay_desc

    # 标位置：多点一次传入；行政区只用地理编码中心点、必须先有城市
    assert "一次要标**多个**地点" in prompt
    assert "行政区/区域" in prompt and "必须带上已知城市" in prompt
    assert "不是行政区边界/范围" in prompt
    mark_desc = registry.get("mark_location").description
    assert "pass `places` (up to 10)" in mark_desc
    assert "NOT its boundary" in mark_desc
    assert "straight-line (great-circle) distance" in mark_desc

    # 只在明确问位置时标点；问「离我多远」只给直线距离，不调路线
    assert "只在用户明确要位置信息时才调用 `mark_location`" in prompt
    assert "避免多开无谓的进程" in prompt
    assert "`distance_meters`" in prompt and "**直线距离**" in prompt
    assert '把用户当前位置坐标' in prompt and "放进 `origin`" in prompt


def test_prompt_and_descriptions_cover_nearby_stay_table_and_meals():
    """住宿表格两步走（先附近、询问后报价）、同名参考价与餐食列必须写进规则。"""
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT as prompt
    from agent_harness.tools import build_default_registry

    assert "「住宿」选项卡的表格" in prompt
    assert "询问是否需要查询这几家的" in prompt and "参考价" in prompt
    assert "用户住宿要求" in prompt and "「价格」列" in prompt
    assert "reference_price" in prompt and "可能是连锁店" in prompt
    assert "可能是平台暂时没收录" in prompt and "价格可能与实际到店询问价格不同" in prompt
    assert 'meal="info"' in prompt and 'meal="require"' in prompt
    assert "「是否提供」列" in prompt and "不确定" in prompt

    desc = build_default_registry().get("search_nearby_prices").description
    assert "reference_price" in desc and "meal='info'" in desc and "meal='require'" in desc


def test_prompt_allows_xiaoyou_self_reference_on_completion():
    """回答可以用小游口吻报喜（「小游已经帮你把路线规划好啦」），但不强制每句都带。"""
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT as prompt

    assert "可以自称「小游」来报喜" in prompt
    assert "小游已经帮你把路线规划好啦" in prompt
    assert "不用每句都挂名字" in prompt


def test_prompt_only_fetches_photos_when_explicitly_or_introducing_spot():
    """问门票/开放时间这类信息走 poi_info 文字回答，不要自动配图触发 spot_photos。"""
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT as prompt

    assert "配图只在这两种情况下调 `spot_photos`" in prompt
    assert "用户明确要图" in prompt and "推荐景点" in prompt and "想了解某个景点" in prompt
    assert "不要调 `spot_photos`" in prompt
    assert "广州长隆门票" in prompt


def test_search_live_hotels_near_keeps_only_in_radius_and_sorts_by_distance(monkeypatch):
    """near：只留半径内、有坐标、有展示价的酒店，按直线距离由近到远（不是按价格）。"""
    monkeypatch.setattr(live_price, "_china_today", lambda: date(2026, 12, 18))
    monkeypatch.setattr(
        live_price,
        "_resolve_near_anchor",
        lambda near, city: {"name": "测试乐园", "lat": 31.1000, "lng": 121.6000},
    )
    monkeypatch.setattr(
        live_price,
        "_near_candidate_hotels",
        lambda *args, **kwargs: ({"501": "近店", "504": "更近店", "502": "远店", "503": "无坐标店"}, []),
    )
    monkeypatch.setattr(live_price, "_fetch_hotel_html", lambda url: (HOTEL_HTML, url, "http_html"))
    named = {
        "501": [{"name": "近店", "price_per_night_cny": 300, "total_price_cny": 600,
                 "hotel_id": "501", "booking_url": "u501",
                 "location": {"lat": 31.1010, "lng": 121.6000}}],
        "504": [{"name": "更近店", "price_per_night_cny": 900, "total_price_cny": 1800,
                 "hotel_id": "504", "booking_url": "u504",
                 "location": {"lat": 31.1003, "lng": 121.6000}}],
        "502": [{"name": "远店", "price_per_night_cny": 100, "total_price_cny": 200,
                 "hotel_id": "502", "booking_url": "u502",
                 "location": {"lat": 31.3000, "lng": 121.6000}}],
        "503": [{"name": "无坐标店", "price_per_night_cny": 50, "total_price_cny": 100,
                 "hotel_id": "503", "booking_url": "u503"}],
    }
    monkeypatch.setattr(
        live_price,
        "search_named_hotel_rows",
        lambda city_id, hid, word, ci, co, a, r: (named.get(hid, []), "u"),
    )

    data = json.loads(
        live_price.search_live_hotels("杭州", "2026-12-25", "2026-12-27",
                                      near="测试乐园", radius=2000)
    )
    assert "error" not in data
    assert data["sort"] == "distance"
    assert [h["name"] for h in data["hotels"]] == ["更近店", "近店"]
    assert [h["rank"] for h in data["hotels"]] == [1, 2]
    assert data["hotels"][0]["distance_m"] < data["hotels"][1]["distance_m"] < 2000
    assert data["near"]["query"] == "测试乐园" and data["near"]["name"] == "测试乐园"
    assert data["near"]["radius_m"] == 2000
    assert data["near"]["in_radius_count"] == 2
    assert "distance_m" in data["price_note"]
    # 整城页那几张没有坐标的便宜卡不能冒充附近酒店
    assert all(h["hotel_id"] in ("501", "504") for h in data["hotels"])


def test_search_live_hotels_near_empty_does_not_fall_back_to_city_cheapest(monkeypatch):
    monkeypatch.setattr(live_price, "_china_today", lambda: date(2026, 12, 18))
    monkeypatch.setattr(
        live_price,
        "_resolve_near_anchor",
        lambda near, city: {"name": "测试乐园", "lat": 31.1000, "lng": 121.6000},
    )
    monkeypatch.setattr(live_price, "_near_candidate_hotels", lambda *a, **k: ({"502": "远店"}, []))
    monkeypatch.setattr(live_price, "_fetch_hotel_html", lambda url: (HOTEL_HTML, url, "http_html"))
    monkeypatch.setattr(
        live_price,
        "search_named_hotel_rows",
        lambda *a, **k: ([{"name": "远店", "price_per_night_cny": 100, "total_price_cny": 200,
                           "hotel_id": "502", "location": {"lat": 31.3000, "lng": 121.6000}}], "u"),
    )
    data = json.loads(
        live_price.search_live_hotels("杭州", "2026-12-25", "2026-12-27", near="测试乐园", radius=1000)
    )
    assert data["hotels"] == [] and data["count"] == 0
    assert data["near"]["in_radius_count"] == 0
    assert "不要拿全城低价酒店顶替" in data["note"]


def test_search_live_hotels_near_unknown_place_errors_without_fetching(monkeypatch):
    monkeypatch.setattr(live_price, "_china_today", lambda: date(2026, 12, 18))
    monkeypatch.setattr(live_price, "_resolve_near_anchor", lambda near, city: None)

    def forbidden(_url):
        raise AssertionError("near 无法定位时不应联网")

    monkeypatch.setattr(live_price, "_fetch_hotel_html", forbidden)
    data = json.loads(
        live_price.search_live_hotels("杭州", "2026-12-25", "2026-12-27", near="完全不存在的地点")
    )
    assert "cannot locate" in data["error"]
    assert "不要拿全城结果冒充附近酒店" in data["hint"]


def test_near_candidates_use_map_nearby_hotel_names_as_keyword_queries(monkeypatch):
    """Trip.com 对景点名联想不全（迪士尼漏了玩具总动员酒店），要拿地图周边酒店名补联想。"""
    from agent_harness.tools import map as maps

    seen: dict = {}

    def fake_nearby(keyword, **kwargs):
        seen["nearby_kwargs"] = kwargs
        return json.dumps({"results": [{"name": "上海迪士尼度假区玩具总动员酒店"}]})

    def fake_hits(*args, **kwargs):
        seen["keywords"] = args[1]
        return [
            {"query": "上海迪士尼度假区玩具总动员酒店", "keyword": "玩具總動員酒店",
             "trip_type": "H", "hotel_id": "4687213", "city_id": 2},
            {"query": "x", "keyword": "别城酒店", "trip_type": "H", "hotel_id": "999", "city_id": 33},
        ]

    monkeypatch.setattr(maps, "search_nearby", fake_nearby)
    monkeypatch.setattr(live_price, "keyword_hotel_candidates", fake_hits)
    got, pois = live_price._near_candidate_hotels(
        "上海", 2, {"name": "上海迪士尼乐园", "lat": 31.144039, "lng": 121.660317},
        3000, "2026-12-25", "2026-12-27",
    )
    assert got == {"4687213": "玩具總動員酒店"}
    # 没有坐标的地图结果不进 POI 名单（无法参与同名核验）
    assert pois == []
    assert "上海迪士尼乐园" in seen["keywords"]
    assert "上海迪士尼度假区玩具总动员酒店" in seen["keywords"]
    assert seen["nearby_kwargs"]["radius"] == 3000


def test_hotel_cache_key_separates_near_and_radius():
    base = live_price._hotel_cache_key("上海", "2026-12-25", "2026-12-27")
    near = live_price._hotel_cache_key("上海", "2026-12-25", "2026-12-27", near="上海迪士尼乐园")
    wider = live_price._hotel_cache_key("上海", "2026-12-25", "2026-12-27",
                                        near="上海迪士尼乐园", radius=8000)
    assert base != near and near != wider


def test_parse_trip_hotels_converts_traditional_names_to_simplified():
    """hk.trip.com 返回繁体店名（玩具總動員酒店），解析时统一转简体，不能原样透给用户。"""
    assert live_price._to_simplified("玩具總動員酒店") == "玩具总动员酒店"
    html = HOTEL_HTML.replace("测试酒店A", "測試酒店A").replace("测试酒店B", "玩具總動員酒店")
    rows = live_price.parse_trip_hotels_html(html, limit=5)
    assert [r["name"] for r in rows] == ["测试酒店A", "玩具总动员酒店", "测试酒店C"]


def test_near_hotel_names_prefer_tencent_map_names(monkeypatch):
    """带 near 时最终店名取腾讯地图同名 POI 的规范简体名；Trip.com 原名留在 platform_name。"""
    from datetime import date

    monkeypatch.setattr(live_price, "_china_today", lambda: date(2026, 12, 18))
    monkeypatch.setattr(
        live_price, "_resolve_near_anchor",
        lambda near, city: {"name": "上海迪士尼乐园", "lat": 31.144039, "lng": 121.660317},
    )
    pois = [{
        "name": "上海迪士尼度假区玩具总动员酒店", "poi_id": "poi-1", "city": "上海",
        "location": {"lat": 31.14420, "lng": 121.66040},
    }]
    monkeypatch.setattr(
        live_price, "_near_candidate_hotels",
        lambda *a, **k: ({"4687213": "玩具總動員酒店"}, pois),
    )
    monkeypatch.setattr(live_price, "_fetch_hotel_html", lambda url: ("<html></html>", url, "http_html"))
    monkeypatch.setattr(
        live_price, "search_named_hotel_rows",
        lambda *a, **k: ([{
            "name": "玩具總動員酒店", "price_per_night_cny": 1990, "total_price_cny": 4218,
            "hotel_id": "4687213", "booking_url": "u",
            "location": {"lat": 31.14410, "lng": 121.66030},
        }], "u"),
    )
    data = json.loads(
        live_price.search_live_hotels("上海", "2026-12-25", "2026-12-27",
                                      near="上海迪士尼乐园", radius=2000)
    )
    hotel = data["hotels"][0]
    assert hotel["name"] == "上海迪士尼度假区玩具总动员酒店"
    assert hotel["name_source"] == "tencent_map"
    assert hotel["platform_name"] == "玩具总动员酒店"
    assert hotel["poi_id"] == "poi-1"
    # 页面按 CNY 展示：工具明确标注人民币，不需要再换算
    assert data["currency"] == "CNY" and hotel["currency"] == "CNY"
    assert "不需要再做汇率换算" in data["price_note"]
