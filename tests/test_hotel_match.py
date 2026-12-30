import json
from datetime import date

import pytest
from bs4 import BeautifulSoup

from agent_harness.tools import build_default_registry, hotel_match as hm


LOC = {"lat": 22.544638, "lng": 114.091156}
POI = {"name": "深圳福田华强北希尔顿欢朋酒店", "location": LOC, "city": "深圳市"}
ROW = {"name": "深圳福田華強北希爾頓歡朋酒店", "location": LOC,
       "price_per_night_cny": 500, "total_price_cny": 1100, "total_includes_taxes": True}


def prices(*rows):
    return {"hotels": rows, "is_live": True, "currency": "CNY", "fetched_at": "2026-12-20T10:00",
            "source_url": "https://example.org/search"}


def test_trip_total_is_not_a_nightly_rate():
    html = """<div class="hotel-card-versionb" id="123">
        <span class="hotelName">某酒店</span>
        <div class="room-price">總額（連稅及附加費）： CNY1,200</div></div>"""
    row = hm.live_price.parse_trip_hotels_html(html)[0]
    assert row["total_price_cny"] == 1200 and row["total_includes_taxes"]
    assert row["price_per_night_cny"] is None


def test_trip_uses_hotel_id_and_gcj02_only():
    record = {"summary": {"hotelId": 123}, "positionInfo": {"mapCoordinate": [
        {"gcoordType": "WGS84", "latitude": 30, "longitude": 105},
        {"gcoordType": "GCJ02", "latitude": str(LOC["lat"]), "longitude": str(LOC["lng"])},
    ]}}
    chunk = json.dumps([1, "Jb:" + json.dumps([record])])
    soup = BeautifulSoup(f"<script>self.__next_f.push({chunk})</script>", "html.parser")
    assert hm.live_price._trip_locations(soup) == {"123": LOC}
    broken = BeautifulSoup("<script>self.__next_f.push([mapCoordinate</script>", "html.parser")
    assert hm.live_price._trip_locations(broken) == {}


def test_reordered_branch_requires_close_coordinates():
    hotel = dict(POI, name="全季酒店（深圳福田中心店）")
    offer = dict(ROW, name="深圳福田中心全季酒店")
    assert hm._evidence(hotel, offer, "深圳")
    assert not hm._evidence(hotel, dict(offer, name="深圳福田口岸全季酒店"), "深圳")
    assert not hm._evidence(hotel, dict(offer, location=None), "深圳")


def test_bilingual_name_is_matched_when_coordinates_agree():
    """个别候选店名把英文和中文拼在一起：坐标 ≤120m 且中文名是子串就认。"""
    poi = dict(
        POI,
        name="深圳福田CBD市民中心亚朵酒店",
        location={"lat": 22.547425, "lng": 114.067442},
    )
    row = dict(
        ROW,
        name="Atour Hotel Shenzhen Futian CBD Civic Center深圳福田CBD市民中心亚朵酒店",
        location={"lat": 22.5474, "lng": 114.0674},
    )
    assert hm._evidence(poi, row, "深圳") == "名称包含且坐标相近"
    # 坐标不一致（>120m）仍不能被名字包含带过去
    far = dict(row, location={"lat": 22.56, "lng": 114.09})
    assert hm._evidence(poi, far, "深圳") is None


@pytest.mark.parametrize("change", [
    {"location": {"lat": 22.56, "lng": 114.09}},
    {"name": "深圳福田华强南希尔顿欢朋酒店"},
    {"name": "深圳福田华强北希尔顿欢朋酒店2店"},
    {"currency": "USD"}, {"is_mock": True}, {"location": None},
])
def test_reject_unverified_prices(change):
    poi = POI.copy()
    hm._bind([poi], prices(dict(ROW, name=POI["name"]) | change), "深圳")
    assert "quote" not in poi


def test_no_ambiguous_or_cross_city_binding():
    a, b = POI.copy(), POI.copy()
    row = dict(ROW, name=POI["name"])
    hm._bind([a, b], prices(row), "深圳")
    hm._bind([a], prices(row, row), "深圳")
    hm._bind([b], prices(row), "广州")
    assert "quote" not in a and "quote" not in b


def test_address_only_candidate_requires_matching_street_number():
    poi = dict(POI, address="广东省深圳市福田区振华路60号")
    row = dict(ROW, name=POI["name"], location=None, address="福田区振华路61号")
    hm._bind([poi], prices(row), "深圳")
    assert "quote" not in poi
    row["address"] = "福田区振华路60号"
    hm._bind([poi], prices(row), "深圳")
    assert poi["quote"]["source"] == "Trip.com"


def test_nearby_price_tool_only_returns_confirmed_rows(monkeypatch):
    assert build_default_registry().get("search_nearby_prices")
    monkeypatch.setattr(hm.live_price, "_china_today", lambda: date(2026, 12, 20))
    monkeypatch.setattr(hm.maps, "search_nearby", lambda *a, **kw: json.dumps({
        "results": [POI, dict(POI, name="同楼另一家酒店")], "auto_extend": False}))
    monkeypatch.setattr(hm.live_price, "_hotel_search", lambda *args:
                        json.dumps(prices(ROW, dict(ROW, name="无关酒店", price_per_night_cny=12))))
    monkeypatch.setattr(hm.live_price, "keyword_hotel_candidates", lambda *a, **kw: [])
    args = ("深圳", "22.544638,114.091156", "2026-12-29", "2026-12-31")
    data = json.loads(hm.search_nearby_prices(*args))
    assert data["matched_count"] == 1 and data["nights"] == 2
    assert "address" in data["note"] and "具体地址" in data["note"]
    first, other = data["results"]
    assert first["quote"]["total_price_cny"] == 1100
    assert first["quote"]["source"] == "Trip.com"
    assert "quote" not in other and "无关酒店" not in str(data)
    monkeypatch.setattr(hm.live_price, "_hotel_search", lambda *a: '{"error":"offline"}')
    data = json.loads(hm.search_nearby_prices(*args))
    assert not data["matched_count"] and data["results"][0]["status"] == "本次报价查询失败"
    assert "error" in json.loads(hm.search_nearby_prices(*args[:3], "2026-12-28"))


def test_restaurant_inside_hotel_is_not_lodging():
    assert not hm.maps._stay_type("观景餐厅·深圳福田华强北希尔顿欢朋酒店", "酒店宾馆:星级酒店")


def test_same_name_far_becomes_reference_price_not_quote():
    """同名但坐标相距太远：不冒充本店核验价，作为参考价采纳。"""
    poi = {"name": "茂名温德姆至尊酒店", "city": "茂名市",
           "location": {"lat": 21.65407, "lng": 110.94310}}
    row = {"name": "茂名温德姆至尊酒店", "hotel_id": "4131889",
           "location": {"lat": 21.392, "lng": 110.5618},
           "price_per_night_cny": 500, "total_price_cny": 1000}
    hm._bind([poi], prices(row), "茂名")
    assert "quote" not in poi
    ref = poi["reference_price"]
    assert ref["price_per_night_cny"] == 500 and ref["total_price_cny"] == 1000
    assert ref["hotel_id"] == "4131889" and ref["distance_meters"] > 40000
    assert "参考" in ref["reason"] and "同名" in ref["reason"]
    assert poi["status"] == "已找到同名参考价"

    # 同名且坐标相近 → 走核验价，不再额外挂参考价
    near = dict(ROW, name=POI["name"])
    tip = POI.copy()
    hm._bind([tip], prices(near), "深圳")
    assert tip["quote"]["total_price_cny"] == 1100 and "reference_price" not in tip


def test_autonomous_prefecture_poi_county_city_is_same_city():
    """腾讯 ad_info.city 给州名（延边朝鲜族自治州），用户查州府延吉不能判成跨城。"""
    poi = {"name": "巴尔鲁娜酒店(延吉延边大学西市场店)", "city": "延边朝鲜族自治州",
           "address": "吉林省延边朝鲜族自治州延吉市海兰路171-3号",
           "location": {"lat": 42.9064, "lng": 129.5094}}
    row = {"name": "巴爾魯娜酒店(延吉延邊大學西市場店)", "location": {"lat": 42.9065, "lng": 129.5095},
           "price_per_night_cny": 300, "total_price_cny": 376}
    assert hm._poi_in_city(poi, "延吉")
    assert hm._evidence(poi, row, "延吉")
    other = {"name": "某酒店", "city": "深圳市", "address": "广东省深圳市福田区某路1号"}
    assert not hm._poi_in_city(other, "延吉")


def test_named_hotel_lookup_binds_unmatched_poi_with_coordinate_check(monkeypatch):
    """整城列表只有前 5 家时，未命中的 POI 按店名找 hotel_id 再查单店页。"""
    poi = {"name": "海友酒店(景德镇陶溪川店)", "city": "景德镇市",
           "address": "江西省景德镇市珠山区某路1号",
           "location": {"lat": 29.286227, "lng": 117.221811}}
    other = {"name": "嘉州里酒店", "city": "景德镇市", "address": "江西省景德镇市某路2号",
             "location": {"lat": 29.29, "lng": 117.21}}
    nearby = json.dumps({"results": [poi, other], "auto_extend": False})
    monkeypatch.setattr(hm.live_price, "_china_today", lambda: date(2026, 12, 20))
    monkeypatch.setattr(hm.maps, "search_nearby", lambda *a, **kw: nearby)
    monkeypatch.setattr(hm.live_price, "_hotel_search", lambda *a, **kw: json.dumps({
        "city_id": 305, "is_live": True, "currency": "CNY", "fetched_at": "2026-12-20T10:00",
        "source_url": "https://hk.trip.com/hotels/list?city=305",
        "hotels": [{"name": "無關酒店", "location": {"lat": 29.30, "lng": 117.20},
                    "price_per_night_cny": 200, "total_price_cny": 400}]}))
    calls = []

    def fake_candidates(city_id, queries, checkin, checkout):
        calls.append((city_id, list(queries)))
        return [{"query": queries[0], "keyword": "海友酒店（景德鎮陶溪川店）",
                 "hotel_id": "121052474", "city_id": 305}]

    def fake_named(city_id, hotel_id, word, checkin, checkout, adults, rooms):
        assert hotel_id == "121052474"
        return ([{"name": "海友酒店(景德鎮陶溪川店)", "hotel_id": "121052474",
                  "location": {"lat": 29.286227, "lng": 117.221811},
                  "price_per_night_cny": 169, "total_price_cny": 338,
                  "booking_url": "https://hk.trip.com/hotels/detail/?hotelId=121052474"}],
                "https://hk.trip.com/hotels/list?city=305&searchType=H")

    monkeypatch.setattr(hm.live_price, "keyword_hotel_candidates", fake_candidates)
    monkeypatch.setattr(hm.live_price, "search_named_hotel_rows", fake_named)
    data = json.loads(hm.search_nearby_prices("景德镇", "29.286227,117.221811", "2026-12-29", "2026-12-31"))
    assert calls and calls[0][0] == 305
    first, second = data["results"]
    # platform_name 是给用户看的：Trip 返回的繁体店名统一转简体
    assert first["quote"]["total_price_cny"] == 338 and first["quote"]["platform_name"] == "海友酒店(景德镇陶溪川店)"
    assert "quote" not in second and "reference_price" not in second
    # 店名相同但坐标对不上时仍不采信
    assert hm._evidence(poi, {"name": "海友酒店(景德鎮陶溪川店)",
                              "location": {"lat": 29.30, "lng": 117.20}}, "景德镇") is None


def _pair(city, meters):
    # 交接文档的店名、距离和总价。坐标只用于构造指定距离，不代表实际位置。
    if city == "汕尾":
        name, address = "LANTING澜庭·美居(汕尾城区店)", "汕尾市城区莲塘四街84号"
        platform, hid, total = "LANTING 瀾庭·美居（汕尾城區市政府店）", "134393048", 182
    else:
        name = "丹东富力万达嘉华酒店(锦山大街店)"
        address = "辽宁省丹东市振兴区花园街道锦山大街300号(万达广场旁)"
        platform, hid, total = "丹東富力萬達嘉華酒店（安東老街萬達廣場店）", "668037", 640
    poi = dict(name=name, address=address, city=city + "市", location=LOC)
    row = dict(name=platform, hotel_id=hid, total_price_cny=total,
               location=dict(LOC, lat=LOC["lat"] + meters / 111195))
    return poi, row


@pytest.mark.parametrize("city,meters", [("汕尾", 11.7), ("丹东", 221.6)])
def test_handover_hotel_from_short_keyword(monkeypatch, city, meters):
    poi, row = _pair(city, meters)
    main = hm._store_name(poi["name"], city)[0]
    query = f"{city} {main}"
    calls = []

    def candidates(cid, queries, *args):
        assert query in queries
        return [{"city_id": cid, "query": query, "hotel_id": row["hotel_id"]}]

    def detail(hid):
        calls.append(hid)
        return "錦山大街300號, 振興區, 丹東, 118002"

    monkeypatch.setattr(hm.live_price, "keyword_hotel_candidates", candidates)
    monkeypatch.setattr(hm.live_price, "search_named_hotel_rows", lambda *a: ([row], "url"))
    monkeypatch.setattr(hm.live_price, "trip_detail_address", detail)
    hm._bind_by_hotel_name([poi], dict(prices(), city_id=1), city, "2027-01-12", "2027-01-14", 2, 1)
    assert poi["quote"]["hotel_id"] == row["hotel_id"]
    assert poi["quote"]["total_price_cny"] == row["total_price_cny"]
    assert poi["quote"]["price_per_night_cny"] is None
    assert calls == (["668037"] if city == "丹东" else [])


@pytest.mark.parametrize("meters,detail", [
    (221.6, "锦山大街301号"), (221.6, "北锦山大街300号"), (221.6, ""),
    (221.6, "锦山大街300号, 元宝区, 丹东"), (221.6, "锦山大街300号, 振兴区, 其他市"),
    (221.6, "锦山大街30-0号"), (301, "锦山大街300号"),
])
def test_distant_requires_exact_address(monkeypatch, meters, detail):
    poi, row = _pair("丹东", meters)
    calls = []
    monkeypatch.setattr(hm.live_price, "trip_detail_address", lambda hid: calls.append(hid) or detail)
    hm._bind([poi], prices(row), "丹东")
    assert "quote" not in poi
    assert calls == ([] if meters > 300 else ["668037"])


@pytest.mark.parametrize("meters,platform", [
    (41, "LANTING 澜庭美居(汕尾城区市政府店)"),
    (12, "LANTING 澜庭美居(汕尾海滨店)"),
    (12, "LANTING 澜庭公寓(汕尾城区市政府店)"),
    (12, "LANTING 澜庭美居(汕尾城区2店)"),
])
def test_branch_conflicts(meters, platform):
    poi, row = _pair("汕尾", meters)
    hm._bind([poi], prices(dict(row, name=platform)), "汕尾")
    assert "quote" not in poi


def test_detail_cache_ambiguity(monkeypatch):
    poi, row = _pair("丹东", 221.6)
    other = poi.copy()
    calls = []
    monkeypatch.setattr(hm.live_price, "trip_detail_address", lambda hid: calls.append(hid) or "锦山大街300号")
    hm._bind([poi], prices(dict(row, total_price_cny=None)), "丹东")
    assert not calls and "quote" not in poi
    hm._bind([poi, other], prices(row), "丹东")
    assert calls == ["668037"]
    assert "quote" not in poi and "quote" not in other


def test_trip_detail_parser_and_timeout(monkeypatch):
    lp = hm.live_price
    data = {"@type": "Hotel", "url": "https://www.trip.com/hotels/dandong-hotel-detail-668037/wanda/",
            "address": {"streetAddress": "錦山大街300號, 振興區, 丹東"}}
    html = f'<script type="application/ld+json">{json.dumps(data)}</script>'
    assert lp._trip_detail_address(html, "668037") == data["address"]["streetAddress"]
    assert not lp._trip_detail_address(html, "66803")
    assert not lp._trip_detail_address("<p>錦山大街300號</p>", "668037")

    def timeout(*a, **kw):
        raise lp.requests.Timeout()

    monkeypatch.setattr(lp.requests, "get", timeout)
    assert not lp.trip_detail_address("668037")


def test_nearby_prices_meal_info_and_require(monkeypatch):
    """Trip.com 公开页不提供餐食信息：只标 unknown；明确要餐食时不保留无法确认的店。"""
    monkeypatch.setattr(hm.live_price, "_china_today", lambda: date(2026, 12, 20))
    a = {"name": "海景酒店", "address": "某路1号", "city": "深圳市",
         "location": {"lat": 22.54, "lng": 114.05}, "distance_meters": 100}
    b = {"name": "无价酒店", "address": "某路2号", "city": "深圳市",
         "location": {"lat": 22.541, "lng": 114.05}, "distance_meters": 200}
    monkeypatch.setattr(hm.maps, "search_nearby", lambda *a_, **kw: json.dumps({
        "results": [dict(a), dict(b)], "auto_extend": False}))
    row = {"name": "海景酒店", "location": {"lat": 22.54, "lng": 114.05},
           "price_per_night_cny": 300, "total_price_cny": 600, "hotel_id": "111",
           "currency": "CNY"}
    monkeypatch.setattr(hm.live_price, "_hotel_search",
                        lambda *a_, **kw: json.dumps(prices(row)))
    monkeypatch.setattr(hm.live_price, "keyword_hotel_candidates", lambda *a, **kw: [])

    args = ("深圳", "22.544638,114.091156", "2026-12-29", "2026-12-31")
    data = json.loads(hm.search_nearby_prices(*args, meal="info"))
    assert data["meal_mode"] == "info" and data["table_stage"] == "quoted"
    first, second = data["results"]
    assert first["meal"] == "unknown" and first["quote"]["source"] == "Trip.com"
    assert first["quote"]["hotel_id"] == "111"
    assert second["meal"] == "unknown" and "quote" not in second
    assert "Trip.com 公开页不提供餐食信息" in data["note"]

    data2 = json.loads(hm.search_nearby_prices(*args, meal="require"))
    assert data2["meal_filtered"] is True and data2["filtered_out"] == 2
    assert data2["results"] == []
    assert "只保留 meal=yes" in data2["note"]

    assert "error" in json.loads(hm.search_nearby_prices(*args, meal="bogus"))


def test_same_brand_alias_within_40m_and_branch_compatibility():
    """OTA 常把「维也纳国际酒店」写成「维也纳酒店」并带省名分店标签。"""
    poi = {"name": "维也纳国际酒店(茂名高铁火车站店)", "city": "茂名市",
           "location": {"lat": 21.66000, "lng": 110.94000},
           "address": "广东省茂名市茂南区站前路1号"}
    near = {"lat": 21.660216, "lng": 110.94000}  # 约 24m
    row = {"name": "维也纳酒店(广东茂名火车站店)", "location": near,
           "price_per_night_cny": 200, "total_price_cny": 400}
    hm._bind([poi], prices(row), "茂名")
    assert poi["quote"]["source"] == "Trip.com"
    assert "40米" in poi["quote"]["reason"]

    # 同品牌但分店标签不兼容（火车站 vs 万达广场）不能认
    wrong_branch = {"name": poi["name"], "city": poi["city"],
                    "location": dict(poi["location"]), "address": poi["address"]}
    row2 = dict(row, name="维也纳酒店(茂名万达广场店)")
    hm._bind([wrong_branch], prices(row2), "茂名")
    assert "quote" not in wrong_branch

    # 超过 40 米即使品牌主体相同也不能认
    far = {"name": poi["name"], "city": poi["city"],
           "location": dict(poi["location"]), "address": poi["address"]}
    row3 = dict(row, location={"lat": 21.6615, "lng": 110.94000})  # 167m
    hm._bind([far], prices(row3), "茂名")
    assert "quote" not in far

    # 无括号直接缀分店名（维也纳酒店广东茂名火车站店）也能拆出主体与分店
    plain = {"name": poi["name"], "city": poi["city"],
             "location": dict(poi["location"]), "address": poi["address"]}
    row4 = dict(row, name="维也纳酒店广东茂名火车站店")
    hm._bind([plain], prices(row4), "茂名")
    assert plain["quote"]["total_price_cny"] == 400
