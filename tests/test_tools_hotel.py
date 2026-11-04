"""``search_hotels``（真实 POI 身份 + 模拟报价）的离线测试。

**全程不联网、不需要 Key**：``_tencent`` 的 ``build_session`` / ``get_map_key``
被替换掉（本机 ``.env`` 里确实配了真 Key，不换掉就会真打腾讯接口）。

这里守着三件事：

1. **确定性**：同参数两次调用必须字节级一致。价格种子取 ``checkin`` 而不是
   ``now()``，否则价格断言就退化成随机断言。
2. **过滤边界**：预算 / 星级 / 含早 / 人数都只做"符合就留、不符合就丢"，
   不做"稍微超一点也能接受"。
3. **假数据必须可识别**（C-7 / FR-44）：返回里 ``is_mock`` 与
   ``mock_fields`` 必须在顶层，且**一个支付 / 订单字段都不许有** ——
   后者用两条递归扫描守着，一条扫返回、一条扫全仓库实现。
"""

from __future__ import annotations

import json
import pathlib

import pytest

from agent_harness import mock_hotel
from agent_harness.tools import _geo, _tencent
from agent_harness.tools import hotel as hotel_tools
from agent_harness.tools.hotel import search_hotels

# ----------------------------------------------------------------------
# 假对象
# ----------------------------------------------------------------------


class FakeResponse:
    def __init__(self, payload: object = None, status_code: int = 200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class FakeSession:
    def __init__(self, routes: list[tuple[str, object]]):
        self.routes = routes
        self.calls: list[dict] = []

    def get(self, url: str, params: dict | None = None, timeout=None, headers=None):
        self.calls.append({"url": url, "params": dict(params or {})})
        for fragment, behavior in self.routes:
            if fragment in url:
                if isinstance(behavior, Exception):
                    raise behavior
                if isinstance(behavior, FakeResponse):
                    return behavior
                return FakeResponse(behavior)
        raise AssertionError(f"未预置该 url 的响应: {url}")


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """模块级夹具：给一个假 Key，并把 ``PROVIDERS`` 钉回腾讯。

    ``conftest.py`` 有一条更外层的 autouse 夹具，离线一律当"没配 Key"；
    它在包外先实例化，本夹具后生效覆盖它 —— 顺带由
    ``test_module_fixture_installs_a_fake_key`` 当守门人。

    钉回腾讯的理由同 ``test_tools_map._isolate``：本文件的 URL 片段与错误码
    是按腾讯写的，而工具层逻辑与 provider 无关；百度单源的真实路径由
    ``tests/test_baidu.py`` 的端到端用例守。
    """
    monkeypatch.setattr(_geo, "PROVIDERS", ("tencent",))
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "fake-key")
    yield


def _patch(monkeypatch, routes: list[tuple[str, object]]) -> FakeSession:
    session = FakeSession(routes)
    monkeypatch.setattr(_tencent, "build_session", lambda: session)
    return session


def _no_key(monkeypatch) -> None:
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "")


CHECKIN = "2026-11-10"
CHECKOUT = "2026-11-13"
NIGHTS = 3


def _poi(name: str, *, lat: float = 30.24, lng: float = 120.14, tel: str = "0571-88888888"):
    return {
        "title": name,
        "address": f"杭州市西湖区某路 1 号（{name}）",
        "category": "住宿服务;宾馆酒店",
        "location": {"lat": lat, "lng": lng},
        "ad_info": {"district": "西湖区"},
        "tel": tel,
    }


def _payload(names: list[str]) -> dict:
    return {"status": 0, "data": [_poi(name) for name in names]}


def _search(monkeypatch, names: list[str] | None = None, **kwargs) -> dict:
    if names is None:
        names = [f"杭州示例酒店{n}" for n in "ABCDEFGH"]
    _patch(monkeypatch, [("place/v1/search", _payload(names))])
    kwargs.setdefault("city", "杭州")
    kwargs.setdefault("checkin", CHECKIN)
    kwargs.setdefault("checkout", CHECKOUT)
    return json.loads(search_hotels(**kwargs))


# ----------------------------------------------------------------------
# 0. 夹具守门人
# ----------------------------------------------------------------------


def test_module_fixture_installs_a_fake_key():
    """确认假 Key 生效 —— 否则下面的用例会静默真打腾讯接口。"""
    assert _tencent.get_map_key() == "fake-key"


# ----------------------------------------------------------------------
# 1. 价格引擎：日期与晚数
# ----------------------------------------------------------------------


def test_nights_between_counts_nights():
    assert mock_hotel.nights_between("2026-11-10", "2026-11-13") == NIGHTS


def test_nights_between_rejects_reversed_range():
    with pytest.raises(ValueError):
        mock_hotel.nights_between("2026-11-13", "2026-11-10")


def test_nights_between_rejects_same_day():
    with pytest.raises(ValueError):
        mock_hotel.nights_between("2026-11-10", "2026-11-10")


def test_nights_between_rejects_over_limit():
    with pytest.raises(ValueError):
        mock_hotel.nights_between("2026-11-01", "2027-01-01")


def test_parse_iso_date_rejects_garbage():
    with pytest.raises(ValueError):
        mock_hotel.parse_iso_date("下周三")


# ----------------------------------------------------------------------
# 2. 价格引擎：因子
# ----------------------------------------------------------------------


def test_hotel_factor_is_deterministic():
    first = mock_hotel.hotel_factor("杭州", "杭州示例酒店A")
    second = mock_hotel.hotel_factor("杭州", "杭州示例酒店A")
    assert first == second


def test_hotel_factor_differs_between_hotels():
    factors = {mock_hotel.hotel_factor("杭州", f"杭州示例酒店{n}")[0] for n in "ABCDEF"}
    assert len(factors) > 1


def test_hotel_factor_in_documented_range():
    factor, star = mock_hotel.hotel_factor("杭州", "杭州示例酒店A")
    assert 0.78 <= factor <= 1.62
    assert star in (3, 4, 5)


def test_star_rises_with_factor():
    """星级由系数推出，所以高价店不会挂低星 —— 至少内部自洽。"""
    low = mock_hotel.hotel_factor("杭州", "杭州示例酒店A")
    assert (low[1] == 5) == (low[0] >= 1.45)


def test_season_factor_marks_peak_shoulder_low():
    assert mock_hotel.season_factor("2026-07-15") == (1.18, "旺季")
    assert mock_hotel.season_factor("2026-05-10") == (1.00, "平季")
    assert mock_hotel.season_factor("2026-03-10") == (0.92, "淡季")


def test_weekend_factor_only_looks_at_checkin_day():
    # 2026-11-13 是周五、2026-11-10 是周二
    assert mock_hotel.weekend_factor("2026-11-13") == 1.10
    assert mock_hotel.weekend_factor("2026-11-10") == 1.00


def test_rooms_left_is_deterministic_and_bounded():
    value = mock_hotel.rooms_left("杭州", "杭州示例酒店A", CHECKIN)
    assert value == mock_hotel.rooms_left("杭州", "杭州示例酒店A", CHECKIN)
    assert 0 <= value <= 5


def test_format_lat_lng_keeps_latitude_first():
    assert mock_hotel.format_lat_lng({"lat": 30.24, "lng": 120.14}) == "30.240000,120.140000"


def test_format_lat_lng_returns_empty_without_coordinates():
    assert mock_hotel.format_lat_lng({}) == ""
    assert mock_hotel.format_lat_lng(None) == ""


# ----------------------------------------------------------------------
# 3. 价格引擎：quote_hotel
# ----------------------------------------------------------------------


def _parsed_poi(name: str) -> dict:
    """POI 原始结构 -> ``parse_stays`` 解析后的结构（引擎要的是这一份）。

    直接借真实解析器，避免测试手搓一份和线上不一样的字段名
    （``title`` vs ``name``，踩过一次）。
    """
    from agent_harness.tools.stay import parse_stays

    return parse_stays([_poi(name)], 1)[0]


def _quote(**kwargs):
    poi = _parsed_poi("杭州示例酒店A")
    kwargs.setdefault("anchor_per_night", 480)
    kwargs.setdefault("checkin", CHECKIN)
    kwargs.setdefault("checkout", CHECKOUT)
    kwargs.setdefault("city", "杭州")
    return mock_hotel.quote_hotel(poi, **kwargs)


def test_quote_returns_three_room_types_sorted_by_price():
    quote = _quote()
    prices = [room["price_per_night"] for room in quote["rooms"]]
    assert len(prices) == len(mock_hotel.ROOM_TYPES)
    assert prices == sorted(prices)


def test_quote_prices_are_rounded_to_ten_yuan():
    for room in _quote()["rooms"]:
        assert room["price_per_night"] % 10 == 0
        assert room["price_per_night"] >= 88


def test_quote_total_multiplies_nights_and_rooms():
    quote = _quote(room_count=2)
    cheapest = quote["nightly_from"]
    assert quote["total_estimate"] == cheapest * 2 * NIGHTS


def test_quote_every_price_carries_currency_and_scope():
    """金额不许裸奔：只有一个数字，模型就会自己脑补"含早"。"""
    for room in _quote()["rooms"]:
        assert room["currency"] == "CNY"
        assert room["price_scope"]


def test_quote_keeps_real_identity_fields():
    quote = _quote()
    assert quote["name"] == "杭州示例酒店A"
    assert quote["address"].startswith("杭州市西湖区")
    assert quote["location"] == "30.240000,120.140000"
    assert quote["location_source"].startswith("tencent_lbs")


def test_quote_does_not_keep_empty_optional_fields():
    poi = {"name": "只有名字的酒店", "location": {"lat": 30.0, "lng": 120.0}, "tel": ""}
    quote = mock_hotel.quote_hotel(
        poi,
        anchor_per_night=480,
        checkin=CHECKIN,
        checkout=CHECKOUT,
        city="杭州",
    )
    assert "tel" not in quote
    assert "address" not in quote


def test_quote_returns_none_when_sold_out(monkeypatch):
    monkeypatch.setattr(mock_hotel, "rooms_left", lambda *args, **kwargs: 0)
    assert _quote() is None


def test_quote_is_identical_for_same_inputs():
    assert _quote() == _quote()


def test_quote_changes_with_checkin_date():
    """换入住日就换价 —— 说明季节/周末因子真的在起作用。"""
    peak = _quote(checkin="2026-07-15", checkout="2026-07-18")
    low = _quote(checkin="2026-03-10", checkout="2026-03-13")
    assert peak["nightly_from"] != low["nightly_from"]


# ----------------------------------------------------------------------
# 4. 工具：参数校验
# ----------------------------------------------------------------------


def test_search_hotels_rejects_empty_city(monkeypatch):
    payload = json.loads(search_hotels(city="", checkin=CHECKIN, checkout=CHECKOUT))
    assert "empty city" in payload["error"]


def test_search_hotels_requires_checkin(monkeypatch):
    payload = json.loads(search_hotels(city="杭州", checkin="", checkout=CHECKOUT))
    assert "checkin is required" in payload["error"]


def test_search_hotels_requires_checkout(monkeypatch):
    payload = json.loads(search_hotels(city="杭州", checkin=CHECKIN, checkout="  "))
    assert "checkout is required" in payload["error"]


def test_search_hotels_rejects_bad_date_format(monkeypatch):
    payload = json.loads(search_hotels(city="杭州", checkin="2026/13/45", checkout=CHECKOUT))
    assert "not a valid date" in payload["error"]


def test_search_hotels_rejects_reversed_range(monkeypatch):
    payload = json.loads(search_hotels(city="杭州", checkin=CHECKOUT, checkout=CHECKIN))
    assert "error" in payload
    assert "晚于" in payload["error"]


def test_search_hotels_accepts_relative_dates(monkeypatch):
    result = _search(monkeypatch, checkin="明天", checkout="后天")
    assert result["nights"] == 1


def test_search_hotels_without_map_key_reports_configuration(monkeypatch):
    _no_key(monkeypatch)
    payload = json.loads(search_hotels(city="杭州", checkin=CHECKIN, checkout=CHECKOUT))
    assert "no map API key configured" in payload["error"]
    # 变量清单来自 ``_geo.NO_KEY_HINT``（一处定义，四家工具共用）
    assert "BAIDU_MAP_AK" in payload["hint"]
    assert "TENCENT_MAP_KEY" in payload["hint"] and "AMAP_KEY" in payload["hint"]


def test_search_hotels_reports_request_failure(monkeypatch):
    _patch(monkeypatch, [("place/v1/search", ConnectionError("boom"))])
    payload = json.loads(search_hotels(city="杭州", checkin=CHECKIN, checkout=CHECKOUT))
    assert "place search failed" in payload["error"]


def test_search_hotels_reports_tencent_status(monkeypatch):
    _patch(monkeypatch, [("place/v1/search", {"status": "121", "message": "quota"})])
    payload = json.loads(search_hotels(city="杭州", checkin=CHECKIN, checkout=CHECKOUT))
    assert "rejected" in payload["error"]
    assert payload["status"] == "121"


# ----------------------------------------------------------------------
# 5. 工具：正常返回
# ----------------------------------------------------------------------


def test_search_hotels_marks_result_as_mock(monkeypatch):
    result = _search(monkeypatch)
    assert result["is_mock"] is True
    assert result["source"] == "mock_hotel_api"
    assert result["price_note"]


def test_search_hotels_declares_real_and_mock_fields(monkeypatch):
    """两层标注是本工具的核心：让"哪一半是真的"机器可读。"""
    result = _search(monkeypatch)
    assert set(result["real_fields"]) == {
        "name",
        "address",
        "location",
        "district",
        "tel",
    }
    assert "nightly_from" in result["mock_fields"]
    assert "rooms[].price_per_night" in result["mock_fields"]


def test_search_hotels_returns_sorted_by_nightly_price(monkeypatch):
    result = _search(monkeypatch)
    prices = [hotel["nightly_from"] for hotel in result["hotels"]]
    assert prices == sorted(prices)


def test_search_hotels_keeps_real_hotel_name_from_poi(monkeypatch):
    result = _search(monkeypatch, names=["杭州西湖国宾馆"])
    assert result["hotels"][0]["name"] == "杭州西湖国宾馆"


def test_search_hotels_carries_coordinates(monkeypatch):
    result = _search(monkeypatch)
    hotel = result["hotels"][0]
    assert hotel["location"] == "30.240000,120.140000"
    assert hotel["location_source"].startswith("tencent_lbs")


def test_search_hotels_uses_city_cost_as_anchor(monkeypatch):
    """与 estimate_budget 共用同一张表 —— 报价与预算不能互相打脸（FR-45）。"""
    result = _search(monkeypatch)
    assert result["rate_basis"]["anchor_per_night"] == 480
    assert result["rate_basis"]["anchor_source"] == "CITY_COSTS[杭州]"


def test_search_hotels_falls_back_to_default_anchor_for_unknown_city(monkeypatch):
    result = _search(monkeypatch, city="某某县城")
    assert result["rate_basis"]["anchor_per_night"] == mock_hotel.DEFAULT_ANCHOR
    assert result["rate_basis"]["anchor_source"] == "default"


def test_search_hotels_total_matches_rooms_and_nights(monkeypatch):
    result = _search(monkeypatch, rooms=2)
    hotel = result["hotels"][0]
    assert hotel["total_estimate"] == hotel["nightly_from"] * 2 * NIGHTS


def test_search_hotels_returns_identical_json_for_same_inputs(monkeypatch):
    first = _search(monkeypatch)
    second = _search(monkeypatch)
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_search_hotels_respects_guests_for_room_type(monkeypatch):
    result = _search(monkeypatch, guests=3)
    for hotel in result["hotels"]:
        for room in hotel["rooms"]:
            assert room["room_type"] != "标准大床房"


def test_search_hotels_limit_is_clamped(monkeypatch):
    result = _search(monkeypatch, limit=99)
    assert result["count"] <= hotel_tools.MAX_LIMIT


def test_search_hotels_breakfast_filter(monkeypatch):
    result = _search(monkeypatch, breakfast=True)
    for hotel in result["hotels"]:
        for room in hotel["rooms"]:
            assert room["breakfast"] is True


def test_search_hotels_max_price_filter(monkeypatch):
    result = _search(monkeypatch, max_price=200)
    assert result["count"] == 0
    assert "hint" in result


def test_search_hotels_star_filter(monkeypatch):
    result = _search(monkeypatch, star=5)
    for hotel in result["hotels"]:
        assert hotel["star"] >= 5


def test_search_hotels_reports_sold_out_without_failing(monkeypatch):
    monkeypatch.setattr(mock_hotel, "rooms_left", lambda *args, **kwargs: 0)
    result = _search(monkeypatch)
    assert result["count"] == 0
    assert result["skipped_sold_out"] == 8
    assert "满房" in result["hint"]


def test_search_hotels_empty_poi_is_not_an_error(monkeypatch):
    result = _search(monkeypatch, names=[])
    assert result["count"] == 0
    assert "error" not in result
    assert "No hotel POI matched" in result["hint"]


def test_search_hotels_every_hotel_has_booking_link_and_note(monkeypatch):
    result = _search(monkeypatch)
    for hotel in result["hotels"]:
        assert hotel["booking_url"].startswith("https://hotels.ctrip.com/")
        assert f"checkin={CHECKIN}" in hotel["booking_url"]
        assert hotel["name"] in hotel["booking_note"]
        assert "不代订" in hotel["booking_note"]


def test_search_hotels_booking_url_does_not_prefill_city(monkeypatch):
    """找不到可靠城市编号就不填 —— 宁可让用户多点一下（同 stage 十三 的结论）。"""
    result = _search(monkeypatch)
    assert "city=" not in result["hotels"][0]["booking_url"]


def test_search_hotels_sends_area_into_keyword(monkeypatch):
    session = _patch(monkeypatch, [("place/v1/search", _payload(["杭州示例酒店A"]))])
    search_hotels(city="杭州", checkin=CHECKIN, checkout=CHECKOUT, area="西湖")
    params = session.calls[0]["params"]
    assert params["keyword"] == "西湖酒店"
    assert params["boundary"] == "region(杭州,0)"


# ----------------------------------------------------------------------
# 6. 负向断言：不许有支付 / 订单（C-7 / FR-43）
# ----------------------------------------------------------------------

_FORBIDDEN_KEYS = {
    "order_id",
    "payment_url",
    "pay_status",
    "hold_until",
    "deposit",
    "checkout_url",
    "trade_no",
}

#: 实现里出现这些字样就说明"可能在做支付"，不只是嘴上说不做。
_FORBIDDEN_MARKERS = (
    "payment_url",
    "pay_status",
    "hold_until",
    "order_id",
    "trade_no",
    "stripe",
    "alipay",
    "wxpay",
    "weixinpay",
    "收银台",
    "支付回调",
)


def _all_keys(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield str(key)
            yield from _all_keys(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _all_keys(item)


def test_search_hotels_output_has_no_payment_or_order_field(monkeypatch):
    result = _search(monkeypatch)
    keys = {key.lower() for key in _all_keys(result)}
    assert keys & _FORBIDDEN_KEYS == set()


def test_repository_has_no_payment_implementation():
    """扫全仓库实现，出现支付字样即失败 —— 把 C-7 从口头约定变成会红的测试。

    ``tests/`` 目录不扫：这些字样本来就是上面那两条断言的断言内容。
    """
    root = pathlib.Path(__file__).resolve().parents[1]
    targets = list(root.glob("agent_harness/**/*.py"))
    targets += list(root.glob("web/**/*.js")) + list(root.glob("web/**/*.html"))
    targets.append(root / "web_server.py")

    offenders = []
    for path in targets:
        if not path.exists() or path.name == pathlib.Path(__file__).name:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore").lower()
        for marker in _FORBIDDEN_MARKERS:
            if marker in text:
                offenders.append(f"{path.relative_to(root)}: {marker}")
    assert offenders == []


# ----------------------------------------------------------------------
# 7. 注册与 schema
# ----------------------------------------------------------------------


def test_search_hotels_is_registered():
    from agent_harness.tools import build_default_registry

    assert "search_hotels" in build_default_registry().names()


def test_search_hotels_schema_requires_dates_and_city():
    schema = hotel_tools.search_hotels._tool_spec.parameters
    assert set(schema["required"]) == {"city", "checkin", "checkout"}


def test_search_hotels_description_warns_about_demo_prices():
    description = hotel_tools.search_hotels._tool_spec.description
    assert "SIMULATED" in description
    assert "mock_fields" in description
