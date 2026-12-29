"""``plan_route``（腾讯位置服务路线规划）的离线测试。

**全程不联网、不需要 Key**：``_tencent`` 里的 ``build_session`` 与 ``get_map_key``
被换成假的，所以连"读 .env"这一步都走不到 —— 也就是说，
即使本机 ``.env`` 里配了真实 Key，这些用例也不会打出去。

（这不只是省事：本机 ``.env`` **确实**配了 ``TENCENT_MAP_KEY``，
如果不替换读 Key 的入口，"没配 Key 也要能给出准确提示"这条就永远测不到。）

要守住的三条：

1. **纬度在前**。腾讯的 ``from``/``to`` 是 ``纬度,经度``，写反了不报错，
   只会算出一段毫无意义的"路线"。
2. **单位原样**：``distance`` 是米、``duration`` 是分钟，工具不做换算。
3. **公交查不到就是查不到** —— 绝不能"补一条"出来。
"""

from __future__ import annotations

import json

import pytest

from agent_harness.tools import _geo, _tencent
from agent_harness.tools import map as map_tools


def test_mark_location_resolves_one_place(monkeypatch):
    monkeypatch.setattr(_geo, "has_any_key", lambda: True)
    loc = {"lat": 22.5437, "lng": 114.0596}

    def search(name, boundary, **kwargs):
        assert (name, boundary) == ("市民中心", "region(深圳,0)")
        return {"status": 0, "data": [{"title": "深圳市民中心", "location": loc}]}, None

    monkeypatch.setattr(_geo, "poi_search", search)
    data = json.loads(map_tools.mark_location("市民中心", "深圳"))
    assert data["mode"] == "point" and data["location"] == loc
    assert data["name"] == "深圳市民中心"
    assert not {"from", "to", "distance_meters", "duration_minutes"} & data.keys()


def test_mark_location_rejects_missing_place_and_invalid_coordinates(monkeypatch):
    monkeypatch.setattr(map_tools, "_readable_place", lambda *args: "")
    assert "error" in json.loads(map_tools.mark_location(" "))
    assert "error" in json.loads(map_tools.mark_location("1.1,2.2"))
    assert json.loads(map_tools.mark_location("22.54,114.05"))["location"]["lng"] == 114.05


def test_mark_location_marks_multiple_places_in_one_call(monkeypatch):
    """一次调用标多个地点：去重保序、返回 mode=points，坐标各自独立。"""
    monkeypatch.setattr(_geo, "has_any_key", lambda: True)
    calls = []

    def fake_end(place, kind, city):
        calls.append(place)
        return {
            "name": place,
            "address": "深圳" + place,
            "location": {"lat": 22.5 + 0.01 * len(calls), "lng": 114.0},
        }, None

    monkeypatch.setattr(map_tools, "_resolve_end", fake_end)
    data = json.loads(
        map_tools.mark_location(places=["市民中心", "深圳湾公园", "市民中心"], city="深圳")
    )
    assert data["mode"] == "points" and data["count"] == 2
    assert [p["name"] for p in data["points"]] == ["市民中心", "深圳湾公园"]
    assert calls == ["市民中心", "深圳湾公园"]
    assert "failed" not in data


def test_mark_location_multi_reports_partial_failures_without_inventing(monkeypatch):
    monkeypatch.setattr(_geo, "has_any_key", lambda: True)

    def fake_end(place, kind, city):
        if place == "不存在的地方":
            return None, map_tools.err("MapError: not found", place=place)
        return {"name": place, "location": {"lat": 22.54, "lng": 114.05}}, None

    monkeypatch.setattr(map_tools, "_resolve_end", fake_end)
    data = json.loads(
        map_tools.mark_location(places=["市民中心", "不存在的地方"], city="深圳")
    )
    assert data["mode"] == "points" and data["count"] == 1
    assert data["failed"] == [{"place": "不存在的地方", "error": "MapError: not found"}]
    assert "不要编造" in data["note"]


def test_mark_location_multi_limits_count(monkeypatch):
    monkeypatch.setattr(_geo, "has_any_key", lambda: True)
    data = json.loads(
        map_tools.mark_location(places=[f"地点{i}" for i in range(11)], city="深圳")
    )
    assert "too many places" in data["error"]
    assert data["max"] == map_tools.MAX_MARK_POINTS == 10


def test_mark_location_region_uses_geocoder_center_not_poi(monkeypatch):
    """行政区/区域走地理编码代表点，绝不用 POI 检索第一条（科技园/医院）代替。"""
    monkeypatch.setattr(_geo, "has_any_key", lambda: True)
    seen = {}

    def fake_geocode(query):
        seen["query"] = query
        return {
            "status": 0,
            "result": {
                "title": "福田区",
                "address": "广东省深圳市福田区",
                "location": {"lat": 22.520922, "lng": 114.055198},
                "level": 2,
                "deviation": 1000,
                "ad_info": {"adcode": "440304"},
            },
        }, None

    def no_poi(*args, **kwargs):
        raise AssertionError("region must not use POI search")

    monkeypatch.setattr(_geo, "geocode", fake_geocode)
    monkeypatch.setattr(_geo, "poi_search", no_poi)

    data = json.loads(map_tools.mark_location("福田区", "深圳"))
    assert seen["query"] == "深圳福田区"
    assert data["mode"] == "point" and data["region"] is True
    assert data["location"] == {"lat": 22.520922, "lng": 114.055198}
    assert data["adcode"] == "440304" and data["deviation_m"] == 1000
    assert "不是行政区边界" in data["note"]


def test_mark_location_bare_region_requires_city(monkeypatch):
    """光秃秃的区县名全国重名（南山区→鹤岗）：不猜，先要城市，且不调接口。"""
    monkeypatch.setattr(_geo, "has_any_key", lambda: True)

    def no_call(*args, **kwargs):
        raise AssertionError("ambiguous region must not query any map API")

    monkeypatch.setattr(_geo, "geocode", no_call)
    monkeypatch.setattr(_geo, "poi_search", no_call)
    data = json.loads(map_tools.mark_location("南山区"))
    assert data["error"] == "MapError: region name is ambiguous (南山区)"
    assert data["need_city"] is True

    # 自带城市前缀的写法可以直接查，不能拼成「深圳北京朝阳区」
    assert map_tools._region_query("北京朝阳区", "深圳") == ("北京朝阳区", "深圳")
    assert map_tools._region_query("广东省", "深圳") == ("广东省", "")
    assert map_tools._region_query("朝阳区", "北京") == ("北京朝阳区", "北京")
    assert map_tools._region_query("北京朝阳区", "") == ("北京朝阳区", "")


def test_mark_location_region_rejects_city_mismatch(monkeypatch):
    monkeypatch.setattr(_geo, "has_any_key", lambda: True)
    monkeypatch.setattr(
        _geo,
        "geocode",
        lambda query: (
            {"status": 0, "result": {
                "title": "朝阳区", "address": "北京市朝阳区",
                "location": {"lat": 39.92, "lng": 116.44},
            }},
            None,
        ),
    )
    data = json.loads(map_tools.mark_location("朝阳区", "深圳"))
    assert "could not locate" in data["error"]


def test_mark_location_origin_coordinates_gives_straight_line_distance(monkeypatch):
    """问「离我多远」：传 origin 坐标，返回球面直线距离，不是路线。"""
    monkeypatch.setattr(_geo, "has_any_key", lambda: True)
    monkeypatch.setattr(
        map_tools,
        "_resolve_end",
        lambda place, kind, city: (
            {"name": place, "location": {"lat": 22.54, "lng": 114.06}}, None
        ),
    )
    data = json.loads(
        map_tools.mark_location("市民中心", "深圳", origin="22.54,114.05")
    )
    assert data["mode"] == "point"
    assert data["origin"]["resolved_by"] == "coordinates"
    expected = map_tools._haversine_meters(22.54, 114.05, 22.54, 114.06)
    assert data["distance_meters"] == pytest.approx(expected, abs=0.2)
    assert "直线距离" in data["distance_note"] and "不是步行或驾车路程" in data["distance_note"]
    assert not {"segments", "duration_minutes"} & data.keys()


def test_mark_location_multi_with_origin_distances_each_point(monkeypatch):
    monkeypatch.setattr(_geo, "has_any_key", lambda: True)
    coords = {"近点": (22.54, 114.05), "远点": (22.55, 114.05)}
    monkeypatch.setattr(
        map_tools,
        "_resolve_end",
        lambda place, kind, city: (
            {"name": place, "location": {"lat": coords[place][0], "lng": coords[place][1]}},
            None,
        ),
    )
    data = json.loads(
        map_tools.mark_location(places=["近点", "远点"], city="深圳", origin="22.54,114.05")
    )
    assert [p["distance_meters"] for p in data["points"]] == [0.0, pytest.approx(1111.95, abs=2)]
    assert data["origin"]["name"] == "我的位置"
    assert "直线距离" in data["distance_note"]


def test_mark_location_origin_place_name_is_resolved(monkeypatch):
    monkeypatch.setattr(_geo, "has_any_key", lambda: True)

    def fake_end(place, kind, city):
        if place == "我的酒店":
            return {"name": "我的酒店", "location": {"lat": 22.54, "lng": 114.05}}, None
        return {"name": place, "location": {"lat": 22.54, "lng": 114.06}}, None

    monkeypatch.setattr(map_tools, "_resolve_end", fake_end)
    data = json.loads(
        map_tools.mark_location("市民中心", "深圳", origin="我的酒店")
    )
    assert data["origin"]["name"] == "我的酒店"
    assert data["distance_meters"] > 1000


def test_mark_location_bad_origin_is_reported(monkeypatch):
    monkeypatch.setattr(_geo, "has_any_key", lambda: True)

    def fake_end(place, kind, city):
        if place == "不存在的地方":
            return None, map_tools.err("MapError: not found", place=place)
        return {"name": place, "location": {"lat": 22.54, "lng": 114.06}}, None

    monkeypatch.setattr(map_tools, "_resolve_end", fake_end)
    data = json.loads(map_tools.mark_location("市民中心", "深圳", origin="不存在的地方"))
    assert "not found" in data["error"] and data.get("place") == "不存在的地方"


def test_frontend_point_cards_can_focus_and_zoom_each_marker():
    """多点下方卡片可点击跳转到对应标记并放大（与路线分段同原理）。"""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    tabs = (root / "webapp" / "tabs.js").read_text(encoding="utf-8")
    rm = (root / "webapp" / "route_map.js").read_text(encoding="utf-8")
    css = (root / "webapp" / "style.css").read_text(encoding="utf-8")
    assert 'class="point-item" data-point="' in tabs
    assert "RouteMap.focusPoint(i)" in tabs
    assert "function focusPoint(i)" in rm
    assert "focusPoint: focusPoint" in rm
    assert "st.activePoint = i" in rm
    assert "centerOn(toPoint(p.lat, p.lng), NEAR_ZERO_ZOOM)" in rm
    assert ".point-item.on" in css and ".route-stop.on" in css


def test_non_admin_region_like_words_still_use_place_search():
    """景区/商圈/小区不是行政区，不能被地理编码的「区中心」吞掉。"""
    for word in ["宽窄巷子景区", "华强北商业区", "科技园区", "解放碑步行街", "深圳市民中心"]:
        assert not map_tools._is_admin_region(word)
    for word in ["福田区", "南山区", "婺源县", "粤海街道", "广东省", "都江堰市"]:
        assert map_tools._is_admin_region(word)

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
    """按 url 片段路由的假 Session。路由值是 FakeResponse / dict / 异常。"""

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
    """默认给一个假 Key —— 真 Key 在 .env 里，测"没 Key"的用例得自己关掉。

    另外把 ``_geo.PROVIDERS`` 临时钉回腾讯：本文件的历史用例是照着腾讯的
    URL 片段（``geocoder/v1``）与错误码（``121``）写的，而**工具层的逻辑与
    provider 无关** —— 它们要测的是"坐标怎么解析、错误 JSON 怎么拼"。
    生产已改为百度单源，百度路径由 ``tests/test_baidu.py`` 的端到端用例守着。
    """
    monkeypatch.setattr(_geo, "PROVIDERS", ("tencent",))
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "fake-key")
    # 坐标补名的缓存是模块级的：不清就会让后面的用例"没发请求也算通过"
    map_tools._COORD_NAME_CACHE.clear()
    yield
    map_tools._COORD_NAME_CACHE.clear()


def _patch(monkeypatch, routes: list[tuple[str, object]]) -> FakeSession:
    session = FakeSession(routes)
    monkeypatch.setattr(_tencent, "build_session", lambda: session)
    return session


def _no_key(monkeypatch) -> None:
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "")


# ----------------------------------------------------------------------
# 样本数据（结构照腾讯官方返回）
# ----------------------------------------------------------------------

GEOCODER_OK = {
    "status": 0,
    "message": "query ok",
    "result": {
        "title": "宽窄巷子",
        "address": "成都市青羊区金河路",
        "location": {"lat": 30.6691, "lng": 104.0632},
        "ad_info": {"city": "成都市", "province": "四川省"},
    },
}

#: 逆地理（``geocoder/v1`` 传 ``location``）—— 给"坐标入参补可读名"用。
REVERSE_OK = {
    "status": 0,
    "message": "query ok",
    "result": {
        "address": "四川省成都市青羊区金河路",
        "address_component": {
            "province": "四川省",
            "city": "成都市",
            "district": "青羊区",
        },
    },
}

DRIVING_OK = {
    "status": 0,
    "message": "query ok",
    "result": {
        "routes": [
            {"mode": "driving", "distance": 3200, "duration": 14},
            {"mode": "driving", "distance": 4100, "duration": 21},
        ]
    },
}

WALKING_OK = {
    "status": 0,
    "message": "query ok",
    "result": {"routes": [{"mode": "walking", "distance": 850, "duration": 12}]},
}

ROUTES = [
    ("geocoder/v1", GEOCODER_OK),
    ("direction/v1/driving", DRIVING_OK),
]


# ----------------------------------------------------------------------
# 1) 纯函数：坐标 / 模式 / 路线解析
# ----------------------------------------------------------------------


def test_parse_lat_lng_is_latitude_first():
    """**纬度在前** —— 这条写反了不会报错，只会算出荒唐的路线。"""
    assert _tencent.parse_lat_lng("30.669,104.063") == (30.669, 104.063)


def test_parse_lat_lng_tolerates_fullwidth_comma_and_spaces():
    assert _tencent.parse_lat_lng(" 30.669 ， 104.063 ") == (30.669, 104.063)


@pytest.mark.parametrize("raw", ["", "abc", "30.669", "104.063,30.669,1", None])
def test_parse_lat_lng_rejects_non_coordinates(raw):
    assert _tencent.parse_lat_lng(raw) is None


@pytest.mark.parametrize("raw", ["91,104", "-91,104", "30,181", "30,-181"])
def test_parse_lat_lng_rejects_out_of_range(raw):
    """超出经纬度范围的数字不是坐标，是用户写错了 —— 不能拿它去请求。"""
    assert _tencent.parse_lat_lng(raw) is None


def test_format_lat_lng_keeps_six_decimals():
    assert _tencent.format_lat_lng(30.6691, 104.0632) == "30.669100,104.063200"


def test_resolve_mode_accepts_aliases():
    assert map_tools.resolve_mode("driving") == "driving"
    assert map_tools.resolve_mode("开车") == "driving"
    assert map_tools.resolve_mode("步行") == "walking"
    assert map_tools.resolve_mode("公交") == "transit"
    assert map_tools.resolve_mode("TRANSIT") == "transit"


def test_resolve_mode_defaults_only_on_empty():
    """空 = 没传，走默认；给了但不认识 = 报错。

    把"不认识"也默认成 driving 会让"我想走路去"变成驾车耗时，
    这两种数字能差一个量级。
    """
    assert map_tools.resolve_mode("") == "driving"
    assert map_tools.resolve_mode(None) == "driving"
    assert map_tools.resolve_mode("飞机") is None
    assert map_tools.resolve_mode("cycling") is None


def test_parse_route_payload_keeps_official_units():
    """**原样透出**：米与分钟。工具不做换算（换算是模型和前端的事）。"""
    legs = map_tools.parse_route_payload(DRIVING_OK)
    assert legs == {"distance_meters": 3200, "duration_minutes": 14}
    assert "distance_km" not in legs
    assert "duration_hours" not in legs


def test_parse_route_payload_takes_first_route():
    assert map_tools.parse_route_payload(DRIVING_OK)["distance_meters"] == 3200


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"result": {}},
        {"result": {"routes": []}},
        {"result": {"routes": [{"mode": "transit"}]}},
        None,
        "not a dict",
    ],
)
def test_parse_route_payload_returns_empty_when_no_usable_route(payload):
    assert map_tools.parse_route_payload(payload) == {}


def test_check_status_flags_a_missing_status_field():
    """``status`` 缺失**不能当成功** —— 那多半是返回体结构变了。

    本项目在博查那边吃过一次"证据消失"的亏（错误信息的键名读错，
    只看到 None），所以这里宁可报错也不默认通过。
    """
    message, hint = _tencent.check_status({})
    assert "no usable status field" in message
    assert hint


def test_check_status_translates_quota_error():
    message, hint = _tencent.check_status(
        {"status": "121", "message": "此key每日调用量已达到上限"}
    )
    # code 实测是**字符串**，用 isinstance(int) 判定会静默漏掉
    assert "status=121" in message
    assert "每日调用量已达上限" in hint


def test_check_status_is_empty_on_success():
    assert _tencent.check_status({"status": 0}) == ("", "")


# ----------------------------------------------------------------------
# 2) plan_route：入参解析
# ----------------------------------------------------------------------


def test_plan_route_coordinates_skip_geocoding(monkeypatch):
    """传坐标时**不做正地理编码**（不发 ``address``），只补一次逆地理给名字。

    ``name`` 不能留成 ``"30.669,104.063"``：卡片和地图标签直接显示它，
    界面上就会冒出「22.482923,113.916454 → 蛇口价值工厂」这种半截数字
    （用户 2026-12-04 反馈）。所以入参是坐标时补一次逆地理 —— 这是
    ``geocoder/v1`` 的**反查**（带 ``location``），不是正查（带 ``address``）。
    """
    session = _patch(
        monkeypatch, [("geocoder/v1", REVERSE_OK), ("direction/v1/driving", DRIVING_OK)]
    )
    result = json.loads(map_tools.plan_route("30.669,104.063", "30.657,104.081"))

    geo_calls = [c for c in session.calls if "geocoder/v1" in c["url"]]
    assert len(geo_calls) == 2, "两端各补一次逆地理"
    assert all("address" not in c["params"] for c in geo_calls), "坐标不该走正地理编码"
    assert all("location" in c["params"] for c in geo_calls)

    assert result["from"]["resolved_by"] == "coordinates"
    # 省市前缀剥掉：卡片上"四川省成都市青羊区金河路"读起来太长
    assert result["from"]["name"] == "青羊区金河路"
    assert result["from"]["query"] == "30.669,104.063", "原始入参留着，方便对账"


def test_plan_route_coordinate_name_falls_back_to_raw_when_reverse_fails(monkeypatch):
    """逆地理失败**不许编地名** —— 退回坐标，宁可难看也不能指错地方。"""
    session = _patch(
        monkeypatch,
        [
            ("geocoder/v1", FakeResponse({}, status_code=500)),
            ("direction/v1/driving", DRIVING_OK),
        ],
    )
    result = json.loads(map_tools.plan_route("30.669,104.063", "30.657,104.081"))
    assert result["from"]["name"] == "30.669,104.063"
    assert "direction/v1/driving" in session.calls[-1]["url"]


def test_plan_route_sends_latitude_first(monkeypatch):
    session = _patch(monkeypatch, ROUTES)
    map_tools.plan_route("30.669,104.063", "30.657,104.081")
    # 补名的逆地理也走 geocoder/v1，所以按 url 找路线那次
    call = next(c for c in session.calls if "direction/v1/driving" in c["url"])
    params = call["params"]
    assert params["from"] == "30.669000,104.063000"
    assert params["to"] == "30.657000,104.081000"
    assert params["key"] == "fake-key"


def test_plan_route_geocodes_place_names(monkeypatch):
    session = _patch(monkeypatch, ROUTES)
    result = json.loads(map_tools.plan_route("宽窄巷子", "30.657,104.081"))

    # 1 次正地理（地名）+ 1 次逆地理（坐标那端补名）+ 1 次路线
    assert len(session.calls) == 3
    assert "geocoder/v1" in session.calls[0]["url"]
    assert session.calls[0]["params"]["address"] == "宽窄巷子"
    # 名字用地理编码返回的标题（"宽窄巷子"），比用户输入更规范
    assert result["from"]["name"] == "宽窄巷子"
    assert result["from"]["resolved_by"] == "geocoder"
    assert result["to"]["resolved_by"] == "coordinates"


def test_plan_route_accepts_chinese_mode_aliases(monkeypatch):
    _patch(
        monkeypatch,
        [("geocoder/v1", GEOCODER_OK), ("direction/v1/walking", WALKING_OK)],
    )
    result = json.loads(map_tools.plan_route("宽窄巷子", "30.657,104.081", mode="步行"))
    assert result["mode"] == "walking"
    assert result["distance_meters"] == 850


# ----------------------------------------------------------------------
# 3) plan_route：返回形状
# ----------------------------------------------------------------------


def test_plan_route_returns_contract_shape(monkeypatch):
    _patch(monkeypatch, ROUTES)
    result = json.loads(map_tools.plan_route("30.669,104.063", "30.657,104.081"))

    assert result["mode"] == "driving"
    assert result["distance_meters"] == 3200
    assert result["duration_minutes"] == 14
    assert result["source"] == "tencent_lbs"
    assert result["from"]["location"] == {"lat": 30.669, "lng": 104.063}
    assert result["to"]["location"] == {"lat": 30.657, "lng": 104.081}
    # 提醒模型"单位要自己换"，否则很容易把 3200 念成"3200 公里"
    assert "米" in result["note"] and "分钟" in result["note"]


# ----------------------------------------------------------------------
# 4) plan_route：错误路径（都不能抛异常）
# ----------------------------------------------------------------------


def test_plan_route_reports_missing_key(monkeypatch):
    _no_key(monkeypatch)
    result = json.loads(map_tools.plan_route("成都", "宽窄巷子"))
    assert "no map API key configured" in result["error"]
    # 变量名只在 ``_geo.NO_KEY_HINT`` 里定义一次，工具把整句放进 hint。
    # 三个变量都要点到：手上只有腾讯或高德 Key 的人不该被劝去申请百度。
    assert "TENCENT_MAP_KEY" in result["hint"]
    assert "TENCENT_MAP_KEY" in result["hint"]


@pytest.mark.parametrize(
    ("field", "value"),
    [("from_place", ""), ("to_place", ""), ("from_place", None), ("to_place", 5)],
)
def test_plan_route_rejects_empty_endpoints(monkeypatch, field, value):
    _patch(monkeypatch, ROUTES)
    kwargs = {"from_place": "成都", "to_place": "宽窄巷子", field: value}
    result = json.loads(map_tools.plan_route(**kwargs))
    assert "error" in result


def test_plan_route_rejects_unknown_mode(monkeypatch):
    _patch(monkeypatch, ROUTES)
    result = json.loads(map_tools.plan_route("成都", "宽窄巷子", mode="骑马"))
    assert "unsupported travel mode" in result["error"]
    assert result["supported"] == ["driving", "walking", "transit"]


def test_plan_route_reports_geocoding_quota_error(monkeypatch):
    _patch(
        monkeypatch,
        [("geocoder/v1", {"status": 121, "message": "此key每日调用量已达到上限"})],
    )
    result = json.loads(map_tools.plan_route("成都", "30.657,104.081"))
    assert "geocoding rejected" in result["error"]
    assert result["status"] == 121
    assert "每日调用量已达上限" in result["hint"]


def test_plan_route_reports_route_quota_error(monkeypatch):
    _patch(
        monkeypatch,
        [
            ("geocoder/v1", GEOCODER_OK),
            ("direction/v1/driving", {"status": 121, "message": "额度用尽"}),
        ],
    )
    result = json.loads(map_tools.plan_route("宽窄巷子", "30.657,104.081"))
    assert "route query rejected" in result["error"]


def test_plan_route_reports_unlocatable_place(monkeypatch):
    _patch(monkeypatch, [("geocoder/v1", {"status": 0, "result": {}})])
    result = json.loads(map_tools.plan_route("不存在的鬼地方", "30.657,104.081"))
    assert "could not locate" in result["error"]
    assert "latitude first" in result["hint"]


def test_plan_route_transit_without_route_is_an_error(monkeypatch):
    """**公交查不到就报错** —— 交通是用户会照着走的，编一条比报错危险得多。"""
    _patch(
        monkeypatch,
        [
            ("geocoder/v1", GEOCODER_OK),
            ("direction/v1/transit", {"status": 0, "result": {"routes": []}}),
        ],
    )
    result = json.loads(
        map_tools.plan_route("宽窄巷子", "30.657,104.081", mode="transit")
    )
    assert "no route found" in result["error"]
    assert "distance_meters" not in result
    assert "duration_minutes" not in result
    assert "Never make up" in result["hint"]


def test_plan_route_reports_missing_status(monkeypatch):
    """响应体里没有 status -> 报错，而不是默认成功。"""
    _patch(monkeypatch, [("direction/v1/driving", {"foo": "bar"})])
    result = json.loads(map_tools.plan_route("30.669,104.063", "30.657,104.081"))
    assert "MapError" in result["error"]


@pytest.mark.parametrize("boom", [RuntimeError("boom"), ValueError("bad json")])
def test_plan_route_wraps_transport_errors(monkeypatch, boom):
    _patch(monkeypatch, [("direction/v1/driving", boom)])
    result = json.loads(map_tools.plan_route("30.669,104.063", "30.657,104.081"))
    assert "MapError" in result["error"]


def test_plan_route_never_raises_on_http_error(monkeypatch):
    _patch(monkeypatch, [("direction/v1/driving", FakeResponse(None, status_code=502))])
    result = json.loads(map_tools.plan_route("30.669,104.063", "30.657,104.081"))
    assert "HTTP 502" in result["error"]


# ----------------------------------------------------------------------
# 5) 注册与 schema
# ----------------------------------------------------------------------


def test_tool_is_registered():
    from agent_harness.tools import build_default_registry

    registry = build_default_registry()
    assert "plan_route" in registry.names()
    spec = registry.get("plan_route")
    assert spec.parameters["required"] == ["from_place", "to_place"]
    assert spec.parameters["properties"]["mode"]["enum"] == [
        "driving",
        "walking",
        "transit",
    ]


def test_formal_parameter_names_avoid_python_keyword():
    """形参不能叫 ``from`` —— 那是 Python 关键字，直接语法错误。"""
    from agent_harness.tools import build_default_registry

    spec = build_default_registry().get("plan_route")
    properties = spec.parameters["properties"]
    assert "from" not in properties
    assert "from_place" in properties and "to_place" in properties


def test_module_fixture_installs_a_fake_key():
    """守门人：本模块的 autouse 夹具必须**晚于** ``conftest._disable_map_key`` 生效。

    两个都是 autouse，靠的是 pytest "外层 conftest 先实例化"的顺序。
    万一哪天顺序颠倒，这条会红（而不是变成一串看不懂的失败）。
    """
    assert _tencent.get_map_key() == "fake-key"


# ----------------------------------------------------------------------
# 地名歧义：传了 city 就走 POI 检索，**别只信地理编码**
# ----------------------------------------------------------------------
#
# 为什么值得单独测：``geocoding`` 是"把字符串当地址"的接口，没有城市上下文
# 就会给出全国任意一处同名点。2026-11-02 真机实测：
#   geocode("锦里")     -> 上海 (121.377, 31.288)
#   geocode("宽窄巷子") -> 北京 (116.596, 40.051)
# 于是"天府广场到锦里"算出 1675 公里 / 850 分钟，而且全程不报错。
# 换成 ``place`` 检索 + ``region(成都)``，三条都精确落在成都市区。

CITY_POI_OK = {
    "status": 0,
    "data": [
        {
            "title": "锦里古街",
            "address": "武侯区武侯祠大街",
            "location": {"lat": 30.653791, "lng": 104.055393},
        },
        {
            "title": "锦里",
            "address": "武侯区",
            "location": {"lat": 30.651206, "lng": 104.056268},
        },
    ],
}


def test_plan_route_with_city_uses_poi_search(monkeypatch):
    """传了 city：两端都先在该城市检索，**一次地理编码都不发**。"""
    session = _patch(
        monkeypatch,
        [("place/v1/search", CITY_POI_OK), ("direction/v1/driving", DRIVING_OK)],
    )
    result = json.loads(map_tools.plan_route("天府广场", "锦里", "driving", "成都"))

    poi_calls = [c for c in session.calls if "place/v1/search" in c["url"]]
    geocoder_calls = [c for c in session.calls if "geocoder/v1" in c["url"]]
    assert len(poi_calls) == 2, "两端各检索一次"
    assert geocoder_calls == [], "有城市就不该再走那条会跑到外省的地理编码"
    assert all(c["params"]["boundary"] == "region(成都,0)" for c in poi_calls)
    assert result["from"]["resolved_by"] == "poi_search"
    assert result["to"]["resolved_by"] == "poi_search"
    assert result["to"]["name"] == "锦里古街", "取检索结果里的正式名称"


def test_plan_route_without_city_keeps_geocoding(monkeypatch):
    """不传 city 时行为不变（仍走地理编码）—— 跨城路线不该被钉在一个城市里。"""
    session = _patch(monkeypatch, ROUTES)
    result = json.loads(map_tools.plan_route("宽窄巷子", "30.657,104.081"))
    assert any("geocoder/v1" in c["url"] for c in session.calls)
    assert result["from"]["resolved_by"] == "geocoder"


def test_plan_route_with_city_falls_back_to_geocoding_when_poi_misses(monkeypatch):
    """城市里检索不到（跨城路线就是这种）退回地理编码，**不是直接报错**。"""
    session = _patch(
        monkeypatch,
        [
            ("place/v1/search", {"status": 0, "data": []}),
            ("geocoder/v1", GEOCODER_OK),
            ("direction/v1/driving", DRIVING_OK),
        ],
    )
    result = json.loads(map_tools.plan_route("宽窄巷子", "30.657,104.081", "driving", "西安"))

    assert any("place/v1/search" in c["url"] for c in session.calls), "先试城市检索"
    assert result["from"]["resolved_by"] == "geocoder", "检索不到才退回地理编码"


# ----------------------------------------------------------------------
# 公交备选方案：用户问"坐地铁"时，第一条可能是公交
# ----------------------------------------------------------------------
#
# 2026-11-02 实测天府广场 → 锦里：腾讯返回 5 条，第一条是"53 路 45 分钟"，
# 第二、三、四条全是地铁，其中地铁 2 号线直达只要 40 分钟 —— **比排第一的还快**。
# 只把第一条交出去，就会把"坐地铁怎么走"答成"坐公交"，还慢 5 分钟。

TRANSIT_MULTI = {
    "status": 0,
    "result": {
        "routes": [
            {
                "distance": 4199,
                "duration": 45,
                "steps": [
                    {
                        "mode": "TRANSIT",
                        "duration": 30,
                        "lines": [
                            {
                                "vehicle": "BUS",
                                "title": "53路",
                                "station_count": 3,
                                "geton": {"title": "太升南路"},
                                "getoff": {"title": "小南街南"},
                            }
                        ],
                    }
                ],
            },
            {
                "distance": 3211,
                "duration": 40,
                "steps": [
                    {
                        "mode": "TRANSIT",
                        "duration": 12,
                        "lines": [
                            {
                                "vehicle": "SUBWAY",
                                "title": "地铁2号线",
                                "station_count": 1,
                                "geton": {"title": "天府广场"},
                                "getoff": {"title": "人民公园"},
                            }
                        ],
                    }
                ],
            },
            {
                "distance": 3612,
                "duration": 40,
                "steps": [
                    {
                        "mode": "TRANSIT",
                        "duration": 20,
                        "lines": [
                            {
                                "vehicle": "SUBWAY",
                                "title": "地铁17号线",
                                "station_count": 1,
                                "geton": {"title": "人民公园"},
                                "getoff": {"title": "小南街"},
                            }
                        ],
                    }
                ],
            },
        ]
    },
}


def test_transit_payload_carries_alternatives(monkeypatch):
    """公交要给备选，且备选里要能看到地铁 —— 否则"坐地铁"会被答成"坐公交"。"""
    _patch(
        monkeypatch,
        [
            ("geocoder/v1", GEOCODER_OK),
            ("direction/v1/transit", TRANSIT_MULTI),
            ("direction/v1/driving", DRIVING_OK),
        ],
    )
    data = json.loads(map_tools.plan_route("天府广场", "锦里", "transit"))

    assert data["segments"][0]["line"] == "53路", "主方案仍是 provider 的推荐（第一条）"
    alternatives = data["alternatives"]
    assert len(alternatives) == 2, "最多带 2 条备选"
    lines = [
        seg["line"]
        for alt in alternatives
        for seg in alt["segments"]
        if seg["kind"] == "ride"
    ]
    assert "地铁2号线" in lines, f"备选里要有地铁：{lines}"
    assert alternatives[0]["duration_minutes"] == 40


def test_driving_payload_has_no_alternatives(monkeypatch):
    """驾车/步行**不带**备选：问"多远"不需要几条平行方案，只会挤上下文。"""
    _patch(monkeypatch, [("direction/v1/driving", DRIVING_OK)])
    data = json.loads(map_tools.plan_route("30.630,104.142", "30.669,104.058"))
    assert "alternatives" not in data
    assert data["distance_meters"] == 3200


# ----------------------------------------------------------------------
# 几何随产物落库（2026-12-07）：明细与折线必须同源
# ----------------------------------------------------------------------
#
# 背景：同一次上游响应里既有换乘链（给模型/卡片）也有折线（给地图）。以前
# 折线只走 ``/api/transit_path``（前端按起终点另取一次并永久缓存），于是
# 同一段路，卡片上是 9 号线、地图上画的是 13 号线 —— 隔十几天腾讯首推变了。
# 现在 ``plan_route`` 把这次响应的折线交给旁路落库，返回值只带 ``geometry_key``。

TRANSIT_WITH_GEOM = {
    "status": 0,
    "result": {
        "routes": [
            {
                "distance": 6337,
                "duration": 35,
                "steps": [
                    {
                        "mode": "WALKING",
                        "distance": 540,
                        "duration": 8,
                        "polyline": [22.504090, 113.953110, 300, -100],
                    },
                    {
                        "mode": "TRANSIT",
                        "duration": 9,
                        "lines": [
                            {
                                "vehicle": "SUBWAY",
                                "title": "地铁9号线",
                                "station_count": 1,
                                "geton": {
                                    "title": "深圳湾公园",
                                    "location": {"lat": 22.504090, "lng": 113.953110},
                                },
                                "getoff": {
                                    "title": "红树湾南",
                                    "location": {"lat": 22.510000, "lng": 113.950000},
                                },
                                "polyline": [22.504090, 113.953110, 6000, -3000],
                            }
                        ],
                    },
                    {
                        "mode": "WALKING",
                        "distance": 260,
                        "duration": 4,
                        "polyline": [22.510000, 113.950000, 100, 100],
                    },
                ],
            },
            {
                "distance": 11319,
                "duration": 60,
                "steps": [
                    {
                        "mode": "TRANSIT",
                        "duration": 20,
                        "lines": [
                            {
                                "vehicle": "SUBWAY",
                                "title": "地铁13号线",
                                "station_count": 3,
                                "geton": {
                                    "title": "深圳湾口岸",
                                    "location": {"lat": 22.502945, "lng": 113.950629},
                                },
                                "getoff": {
                                    "title": "后海",
                                    "location": {"lat": 22.526000, "lng": 113.945000},
                                },
                                "polyline": [22.502945, 113.950629, 8000, -2000],
                            }
                        ],
                    },
                    {
                        "mode": "WALKING",
                        "distance": 120,
                        "duration": 2,
                        "polyline": [22.526000, 113.945000, 50, 50],
                    },
                ],
            },
        ]
    },
}


@pytest.fixture
def geom_sink(monkeypatch):
    """接一个只记录的旁路；用例结束时断开，免得污染别的用例。"""
    saved: list[dict] = []

    def sink(**kwargs):
        saved.append(kwargs)
        return True

    monkeypatch.setattr(map_tools, "_geometry_sink", sink, raising=False)
    return saved


def test_transit_route_carries_geometry_key_from_the_same_response(
    monkeypatch, geom_sink
):
    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_WITH_GEOM)])
    data = json.loads(
        map_tools.plan_route("22.504090,113.953110", "22.478520,113.913370", "transit")
    )

    assert len(geom_sink) == 1, "一次成功规划只落一份几何"
    call = geom_sink[0]
    assert call["kind"] == "transit" and call["mode"] == "transit"
    assert call["key"].startswith("transit|transit|22.504090,113.953110|22.478520,113.913370|")
    assert data["geometry_key"] == call["key"], "产物里的键就是落库的那个键"

    body = call["payload"]
    assert body["ok"] is True
    assert len(body["options"]) == 2, "两套走法各存一份，不合并"
    assert [leg["line"] for leg in body["options"][0]["legs"] if leg["kind"] == "ride"] == [
        "地铁9号线"
    ]
    # 卡片那一条与几何那一条是**同一份响应的两个投影**
    assert data["segments"][1]["line"] == "地铁9号线"
    assert body["options"][0]["legs"][1]["step"] == data["segments"][1]["step"]


def test_geometry_never_enters_the_model_facing_json(monkeypatch, geom_sink):
    """坐标不许出现在返回值里：那串东西要进模型上下文。"""
    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_WITH_GEOM)])
    text = map_tools.plan_route(
        "22.504090,113.953110", "22.478520,113.913370", "transit"
    )
    assert '"points"' not in text
    assert '"geometry"' not in text
    assert "113.950629" not in text, "坐标一位都不许漏进模型"


def test_geometry_key_is_stable_for_the_same_plan(monkeypatch, geom_sink):
    """同一套方案重复规划 -> 同一个键：库里不会因为重算一次就多一行。"""
    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_WITH_GEOM)])
    first = json.loads(
        map_tools.plan_route("22.504090,113.953110", "22.478520,113.913370", "transit")
    )["geometry_key"]

    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_WITH_GEOM)])
    second = json.loads(
        map_tools.plan_route("22.504090,113.953110", "22.478520,113.913370", "transit")
    )["geometry_key"]

    assert first == second


def test_geometry_key_changes_when_the_plan_changes(monkeypatch, geom_sink):
    """首推从 9 号线变成 13 号线 -> **另一行**，不能覆盖掉旧产物的那份。"""
    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_WITH_GEOM)])
    base = json.loads(
        map_tools.plan_route("22.504090,113.953110", "22.478520,113.913370", "transit")
    )["geometry_key"]

    swapped = json.loads(json.dumps(TRANSIT_WITH_GEOM))
    swapped["result"]["routes"] = list(reversed(swapped["result"]["routes"]))
    _patch(monkeypatch, [("direction/v1/transit", swapped)])
    other = json.loads(
        map_tools.plan_route("22.504090,113.953110", "22.478520,113.913370", "transit")
    )["geometry_key"]

    assert base != other


def test_no_sink_means_no_key(monkeypatch):
    """没接持久层（CLI 单跑）就不给键：前端退回按起终点现取，功能不缺。"""
    monkeypatch.setattr(map_tools, "_geometry_sink", None, raising=False)
    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_WITH_GEOM)])
    data = json.loads(
        map_tools.plan_route("22.504090,113.953110", "22.478520,113.913370", "transit")
    )
    assert "geometry_key" not in data
    assert data["duration_minutes"] == 35, "落不了库不影响算路线"


def test_sink_failure_does_not_break_the_route(monkeypatch):
    """存不下几何是缓存问题，不是算路线失败 —— 绝不能把异常抛给对话。"""
    def boom(**_kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(map_tools, "_geometry_sink", boom, raising=False)
    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_WITH_GEOM)])
    data = json.loads(
        map_tools.plan_route("22.504090,113.953110", "22.478520,113.913370", "transit")
    )
    assert "geometry_key" not in data
    assert data["distance_meters"] == 6337


def test_legs_without_points_are_not_stored(monkeypatch, geom_sink):
    """上游只给站名不给折线：这种腿存进去只会画出一条凭空出现的短线。"""
    blind = json.loads(json.dumps(TRANSIT_WITH_GEOM))
    for route in blind["result"]["routes"]:
        for step in route["steps"]:
            step.pop("polyline", None)
            for line in step.get("lines") or []:
                line.pop("polyline", None)
                line.pop("geton", None)
                line.pop("getoff", None)

    _patch(monkeypatch, [("direction/v1/transit", blind)])
    data = json.loads(
        map_tools.plan_route("22.504090,113.953110", "22.478520,113.913370", "transit")
    )
    assert "geometry_key" not in data, "一条都画不出来就别给键，让前端走现取"
    assert geom_sink == []


def test_driving_route_has_no_geometry_key(monkeypatch, geom_sink):
    """只有公交有"折线不行就换直线"的问题；驾车/步行的现取通路照旧。"""
    _patch(monkeypatch, [("direction/v1/driving", DRIVING_OK)])
    data = json.loads(map_tools.plan_route("30.630,104.142", "30.669,104.058"))
    assert "geometry_key" not in data
    assert geom_sink == []


def test_mark_location_tool_registration_points_to_mark_location():
    """装饰器必须挂在 mark_location 本身：曾错挂到 _resolve_origin，
    模型按 schema 传 place/places 时直接 TypeError，地图永远标不上。"""
    import inspect

    from agent_harness.tools import build_default_registry

    spec = build_default_registry().get("mark_location")
    assert spec is not None
    assert spec.func is map_tools.mark_location
    params = inspect.signature(spec.func).parameters
    assert set(spec.parameters["properties"]) <= set(params)
    assert "raw" not in spec.parameters["properties"]


# ----------------------------------------------------------------------
# 跨城铁路被公交接口当"公交线"返回：必须挡回去，改用 plan_intercity
# ----------------------------------------------------------------------

#: 2026-12-24 实测：plan_route("贵阳北站", "遵义站", "transit") 从腾讯拿到
#: 一张 "公交 · 45 分钟"、乘车段 line=G3432。照单落库会变成普通市内段卡片，
#: 地图上没有高铁线。
INTERCITY_RAIL_AS_TRANSIT = {
    "status": 0,
    "result": {
        "routes": [
            {
                "distance": 119433,
                "duration": 45,
                "steps": [
                    {
                        "mode": "TRANSIT",
                        "duration": 45,
                        "lines": [
                            {
                                "vehicle": "TRAIN",
                                "title": "G3432",
                                "station_count": 1,
                                "geton": {"title": "贵阳北"},
                                "getoff": {"title": "遵义"},
                            }
                        ],
                    }
                ],
            }
        ]
    },
}


def test_plan_route_rejects_cross_city_train_as_local_transit(monkeypatch):
    _patch(monkeypatch, [("direction/v1/transit", INTERCITY_RAIL_AS_TRANSIT)])
    result = json.loads(
        map_tools.plan_route("26.619448,106.674437", "27.664388,106.947542", "transit")
    )
    assert "cross-city train" in result["error"]
    assert result["line"] == "G3432"
    assert "plan_intercity" in result["hint"]
    # 挡回去就不能再给距离/耗时，否则模型会照常当市内公交讲
    assert "distance_meters" not in result
    assert "duration_minutes" not in result


def test_plan_route_echoes_the_plan_label_so_routes_group(monkeypatch):
    """两套游览路线：每段带同一个 plan 标签，路线页据此把同标签各段归为一组。"""
    _patch(monkeypatch, ROUTES)
    labelled = json.loads(map_tools.plan_route(
        "30.669,104.063", "30.657,104.081", plan="  路线一：亲子轻松线  "
    ))
    assert labelled["plan"] == "路线一：亲子轻松线"

    plain = json.loads(map_tools.plan_route("30.669,104.063", "30.657,104.081"))
    assert "plan" not in plain


def test_plan_route_schema_exposes_plan_label():
    from agent_harness.tools import build_default_registry

    spec = build_default_registry().get("plan_route")
    assert "plan" in spec.parameters["properties"]


def test_plan_route_depart_time_gives_predicted_arrival(monkeypatch):
    """每段路线要能写出「几点出发 → 预计几点到达」：出发时间原样回传，到达按耗时推算。"""
    _patch(monkeypatch, ROUTES)
    result = json.loads(
        map_tools.plan_route("30.669,104.063", "30.657,104.081", depart_time="09:00")
    )
    assert result["depart_time"] == "09:00"
    assert result["arrive_time"] == "09:14"  # 驾车 14 分钟
    assert "arrive_next_day" not in result


def test_plan_route_depart_time_crossing_midnight_marks_next_day(monkeypatch):
    _patch(monkeypatch, ROUTES)
    result = json.loads(
        map_tools.plan_route("30.669,104.063", "30.657,104.081", depart_time="23:50")
    )
    assert result["depart_time"] == "23:50"
    assert result["arrive_time"] == "00:04"
    assert result["arrive_next_day"] is True


@pytest.mark.parametrize("bad", ["9点", "25:00", "12:60", "abc"])
def test_plan_route_rejects_bad_depart_time(monkeypatch, bad):
    _patch(monkeypatch, ROUTES)
    result = json.loads(
        map_tools.plan_route("30.669,104.063", "30.657,104.081", depart_time=bad)
    )
    assert "invalid depart_time" in result["error"]
    assert "distance_meters" not in result


def test_plan_route_without_depart_time_has_no_times(monkeypatch):
    _patch(monkeypatch, ROUTES)
    result = json.loads(map_tools.plan_route("30.669,104.063", "30.657,104.081"))
    assert "depart_time" not in result
    assert "arrive_time" not in result


def test_plan_route_schema_exposes_depart_time():
    from agent_harness.tools import build_default_registry

    spec = build_default_registry().get("plan_route")
    assert "depart_time" in spec.parameters["properties"]
