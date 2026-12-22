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


def test_booking_requires_matching_street_number():
    poi = dict(POI, address="广东省深圳市福田区振华路60号")
    row = dict(ROW, name=POI["name"], location=None, address="福田区振华路61号")
    hm._bind([poi], prices(row), "深圳")
    assert "quote" not in poi
    row["address"] = "福田区振华路60号"
    hm._bind([poi], dict(prices(row), fallback=True), "深圳")
    assert poi["quote"]["source"] == "Booking.com"


def test_nearby_price_tool_only_returns_confirmed_rows(monkeypatch):
    assert build_default_registry().get("search_nearby_prices")
    monkeypatch.setattr(hm.live_price, "_china_today", lambda: date(2026, 12, 20))
    monkeypatch.setattr(hm.maps, "search_nearby", lambda *a, **kw: json.dumps({
        "results": [POI, dict(POI, name="同楼另一家酒店")], "auto_extend": False}))
    monkeypatch.setattr(hm.live_price, "_hotel_search", lambda *args:
                        json.dumps(prices(ROW, dict(ROW, name="无关酒店", price_per_night_cny=12))))
    monkeypatch.setattr(hm.live_price, "_stayapi_fallback_json", lambda *a, **kw: (None, "offline"))
    args = ("深圳", "22.544638,114.091156", "2026-12-29", "2026-12-31")
    data = json.loads(hm.search_nearby_prices(*args))
    assert data["matched_count"] == 1 and data["nights"] == 2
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
