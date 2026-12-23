"""附近景点发现（问题二）：腾讯地点检索的周边模式 + 官方参数 + 降级。

所有用例默认不联网：``_tencent.get_map_key`` 换成假 Key，``_geo.poi_search`` /
``_geo.geocode`` / ``_geo.route`` 按用例替换为假实现。
"""

from __future__ import annotations

import json

import pytest

from agent_harness import AgentHarness
from agent_harness.fake_llm import FakeLLM
from agent_harness.tools import _geo, _tencent
from agent_harness.tools import map as map_tools
from agent_harness.tools import map as map_module
from agent_harness.tools.map import search_nearby


CENTER = (22.703379, 114.398925)  # 深圳技术大学附近创景路（真实 GCJ-02）


@pytest.fixture(autouse=True)
def _fake_map_key(monkeypatch):
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "fake-key")


def _poi(name: str, distance: float, *, category: str = "旅游景点:公园", lat=None, lng=None, address="测试地址"):
    return {
        "id": f"poi-{name}",
        "title": name,
        "address": address,
        "category": category,
        "_distance": distance,
        "location": {
            "lat": CENTER[0] + 0.01 if lat is None else lat,
            "lng": CENTER[1] + 0.01 if lng is None else lng,
        },
    }


def test_stay_radius_and_type_are_strict_before_limiting(monkeypatch):
    def search(keyword, boundary, **kwargs):
        assert boundary.endswith(",500,0)")
        return {"status": 0, "data": [
            _poi("酒店停车场", 50, category="交通设施:停车场"),
            _poi("海滨酒店", 80, category="住宿服务:民宿"),
            _poi("超出范围酒店", 500.01, category="酒店:经济型酒店"),
            _poi("中心店", 500, category="住宿服务:酒店"),
            _poi("无距离酒店", None, category="酒店:星级酒店"),
        ]}, None

    monkeypatch.setattr(_geo, "poi_search", search)
    data = json.loads(search_nearby("酒店", *CENTER, radius=500, limit=1))
    assert data["max_distance_meters"] == 500 and not data["auto_extend"]
    assert data["total_candidates"] == 1
    assert data["results"][0]["name"] == "中心店"


def test_general_stays_sort_across_types_and_exclude_housing(monkeypatch):
    rows = [
        _poi("普通公寓", 10, category="房产小区:住宅区"),
        _poi("山水客栈", 700, category="住宿服务:民宿"),
        _poi("湖边宾馆", 500, category="酒店:宾馆"),
        _poi("星光青旅", 300, category="酒店:青年旅舍"),
        _poi("远处酒店", 1100, category="住宿:酒店"),
        _poi("短租公寓", 120, category="住宿:公寓"),
    ]
    monkeypatch.setattr(_geo, "poi_search", lambda *a, **k: ({"status": 0, "data": rows}, None))
    data = json.loads(search_nearby("住宿", *CENTER))
    assert data["max_distance_meters"] == 1000
    assert [r["stay_type"] for r in data["results"]] == ["公寓", "青年旅舍", "宾馆"]
    assert data["total_candidates"] == 4
    assert data["results"][0]["address"] == "测试地址"
    assert "address" in data["note"] and "具体地址" in data["note"]
    assert json.loads(search_nearby("民宿", *CENTER))["count"] == 1
    empty = json.loads(search_nearby("酒店", *CENTER))
    assert empty["results"] == [] and "fallback" not in empty
    assert "未查到" in empty["note"]


def test_tencent_lodging_categories_keep_specific_names(monkeypatch):
    rows = [
        _poi("岚珊酒店", 536, category="酒店宾馆:酒店宾馆"),
        _poi("中银花园的民宿", 799, category="酒店宾馆:其它酒店宾馆"),
        _poi("投资大厦宾馆", 838, category="酒店宾馆:星级酒店"),
        _poi("美梨民宿", 865, category="酒店宾馆:经济型酒店"),
        _poi("海蓝青年旅舍", 895, category="酒店宾馆:公寓式酒店"),
    ]
    monkeypatch.setattr(_geo, "poi_search", lambda *a, **k: ({"status": 0, "data": rows}, None))
    data = json.loads(search_nearby("住宿", *CENTER, limit=5))
    assert [r["stay_type"] for r in data["results"]] == ["酒店", "民宿", "宾馆", "民宿", "青年旅舍"]


def test_stay_search_failure_does_not_suggest_unverified_web_results(monkeypatch):
    monkeypatch.setattr(_geo, "poi_search", lambda *a, **k: (None, "timeout"))
    data = json.loads(search_nearby("酒店", *CENTER))
    assert "error" in data and "无法核实附近住宿" in data["hint"]


def test_stays_beyond_map_radius_keep_user_cutoff(monkeypatch):
    def search(keyword, boundary, **kwargs):
        assert boundary.endswith(",1000,1)")
        return {"status": 0, "data": [
            _poi("甲酒店", 1500, category="酒店"),
            _poi("乙酒店", 2010, category="酒店"),
        ]}, None

    monkeypatch.setattr(_geo, "poi_search", search)
    data = json.loads(search_nearby("酒店", *CENTER, radius=2000))
    assert data["count"] == 1 and data["max_distance_meters"] == 2000
    assert "不保证覆盖" in data["note"]
    assert "error" in json.loads(search_nearby("酒店", *CENTER, radius=-1))


def test_unordered_poi_is_sorted_filtered_limited_and_uses_official_params(monkeypatch):
    calls: list[dict] = []

    def fake_poi_search(
        keyword, boundary, page_size=10, page_index=1, session=None, *, orderby=""
    ):
        calls.append(
            {
                "keyword": keyword,
                "boundary": boundary,
                "page_size": page_size,
                "page_index": page_index,
                "orderby": orderby,
            }
        )
        return (
            {
                "status": 0,
                "data": [
                    _poi("远公园", 1200),
                    # 名称不含“公园”，但腾讯类别是“旅游景点:公园”，应保留
                    _poi("日月园", 800, category="旅游景点:公园"),
                    # 名称与类别都不匹配关键字 → 过滤
                    _poi("某某酒店", 10, category="住宿服务:酒店"),
                    _poi("近公园", 200),
                    _poi("最近公园", 50),
                ],
            },
            None,
        )

    monkeypatch.setattr(_geo, "poi_search", fake_poi_search)
    data = json.loads(
        search_nearby(
            "公园",
            lat=CENTER[0],
            lng=CENTER[1],
            radius=1000,
            limit=3,
        )
    )

    assert len(calls) == 1, "周边发现只发一次地图请求"
    call = calls[0]
    assert call["keyword"] == "公园"
    assert call["boundary"] == "nearby(22.703379,114.398925,1000,1)"
    assert call["orderby"] == "_distance", "必须用腾讯官方排序参数名 _distance"
    assert call["page_size"] == 20 and call["page_index"] == 1

    names = [item["name"] for item in data["results"]]
    distances = [item["distance_meters"] for item in data["results"]]
    assert names == ["最近公园", "近公园", "日月园"]
    assert distances == sorted(distances) == [50.0, 200.0, 800.0]
    assert "某某酒店" not in names and "远公园" not in names, "按 keyword 过滤并受 limit 限制"
    assert data["count"] == 3 and data["total_candidates"] == 4
    for item in data["results"]:
        assert {"name", "address", "location", "distance_meters", "category"} <= set(item)
        assert set(item["location"]) == {"lat", "lng"}
    assert data["source"] == "tencent_lbs"
    assert data["auto_extend"] is True
    assert "不要逐个调用 poi_info" in data["note"]


def test_tencent_poi_search_sends_official_orderby_param(monkeypatch):
    """底层请求必须真的带上 ``orderby=_distance``；老调用不传时不多加字段。"""
    calls: list[tuple[str, dict]] = []

    def fake_call(url, params, session=None):
        calls.append((url, dict(params)))
        return {"status": 0, "data": []}, None

    monkeypatch.setattr(_tencent, "_call", fake_call)
    _tencent.poi_search(
        "公园",
        "nearby(22.703379,114.398925,1000,1)",
        page_size=20,
        page_index=1,
        orderby="_distance",
    )
    url, params = calls[-1]
    assert url == _tencent.PLACE_URL
    assert params == {
        "keyword": "公园",
        "boundary": "nearby(22.703379,114.398925,1000,1)",
        "page_size": 20,
        "page_index": 1,
        "orderby": "_distance",
    }

    # 原有按城市检索的请求形状不变：不显式传 orderby 就没有这个键
    _tencent.poi_search("公园", "region(成都,0)")
    assert "orderby" not in calls[-1][1]


def test_geo_poi_search_forwards_orderby_to_tencent(monkeypatch):
    captured: dict = {}

    def fake_tencent_poi_search(
        keyword, boundary, page_size=10, page_index=1, session=None, *, orderby=""
    ):
        captured.update(
            {
                "keyword": keyword,
                "boundary": boundary,
                "page_size": page_size,
                "page_index": page_index,
                "orderby": orderby,
            }
        )
        return {"status": 0, "data": []}, None

    monkeypatch.setattr(_tencent, "poi_search", fake_tencent_poi_search)
    payload, error = _geo.poi_search(
        "公园",
        "nearby(22.703379,114.398925,1000,1)",
        page_size=20,
        orderby="_distance",
    )
    assert error is None and payload is not None and payload["status"] == 0
    assert captured["orderby"] == "_distance" and captured["page_size"] == 20


def test_radius_and_limit_are_clamped_to_official_ranges(monkeypatch):
    calls: list[dict] = []

    def fake_poi_search(keyword, boundary, page_size=10, page_index=1, session=None, *, orderby=""):
        calls.append({"boundary": boundary})
        return {"status": 0, "data": [_poi(f"公园{i}", 100 + i) for i in range(8)]}, None

    monkeypatch.setattr(_geo, "poi_search", fake_poi_search)
    data = json.loads(
        search_nearby("公园", lat=CENTER[0], lng=CENTER[1], radius=5000, limit=99)
    )
    assert calls[0]["boundary"] == "nearby(22.703379,114.398925,1000,1)"
    assert data["radius_meters"] == 1000 and data["limit"] == 5
    assert len(data["results"]) == 5


def test_coordinates_skip_geocoding_and_use_label(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("有坐标时不应该调用地理编码")

    monkeypatch.setattr(_geo, "geocode", forbidden)
    monkeypatch.setattr(
        _geo,
        "poi_search",
        lambda *a, **k: ({"status": 0, "data": [_poi("公园", 300)]}, None),
    )
    data = json.loads(
        search_nearby(
            "公园",
            lat=CENTER[0],
            lng=CENTER[1],
            city="用户当前位置",
            radius=1000,
            limit=3,
        )
    )
    assert data["center"]["resolved_by"] == "coordinates"
    assert data["center"]["name"] == "用户当前位置"
    assert data["center"]["location"] == {"lat": CENTER[0], "lng": CENTER[1]}
    assert data["results"][0]["name"] == "公园"


def test_without_coordinates_resolves_city_by_geocoding(monkeypatch):
    geocode_calls: list[str] = []
    poi_calls: list[str] = []

    def fake_geocode(address, session=None):
        geocode_calls.append(address)
        return (
            {
                "status": 0,
                "result": {
                    "title": "创景路",
                    "address": "广东省深圳市坪山区创景路",
                    "location": {"lat": CENTER[0], "lng": CENTER[1]},
                },
            },
            None,
        )

    def fake_poi_search(keyword, boundary, page_size=10, page_index=1, session=None, *, orderby=""):
        poi_calls.append(boundary)
        return {"status": 0, "data": [_poi("坪山中心公园", 780)]}, None

    monkeypatch.setattr(_geo, "geocode", fake_geocode)
    monkeypatch.setattr(_geo, "poi_search", fake_poi_search)
    data = json.loads(search_nearby("公园", city="创景路", radius=1000, limit=3))

    assert geocode_calls == ["创景路"]
    assert len(poi_calls) == 1
    assert poi_calls[0] == "nearby(22.703379,114.398925,1000,1)"
    assert data["center"]["resolved_by"] == "geocoder"
    assert data["center"]["name"] == "创景路"
    assert data["center"]["address"] == "广东省深圳市坪山区创景路"
    assert data["results"][0]["name"] == "坪山中心公园"


def test_geocode_failure_returns_explicit_error_and_search_fallback_hint(monkeypatch):
    monkeypatch.setattr(
        _geo,
        "geocode",
        lambda address, session=None: ({"status": 347, "message": "no result"}, None),
    )
    monkeypatch.setattr(
        _geo,
        "poi_search",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("地理编码失败不应继续查周边")),
    )
    data = json.loads(search_nearby("公园", city="不存在的地方"))
    assert "error" in data
    assert "could not resolve" in data["error"]
    assert "search" in data["hint"]


@pytest.mark.parametrize(
    "payload",
    [
        {"status": 0, "data": []},
        {"status": 347, "message": "no result", "data": []},
        {"status": 0, "data": [_poi("某某酒店", 100, category="住宿服务:酒店")]},
    ],
)
def test_no_matching_nearby_result_is_normal_empty_payload_with_web_fallback(
    monkeypatch, payload
):
    monkeypatch.setattr(_geo, "poi_search", lambda *a, **k: (payload, None))
    data = json.loads(search_nearby("公园", lat=CENTER[0], lng=CENTER[1]))

    assert "error" not in data, "无结果不是工具报错，模型应能正常回退网页搜索"
    assert data["results"] == [] and data["count"] == 0
    assert data["fallback"]["tool"] == "search"
    assert "公园" in data["fallback"]["query"]
    assert "search" in data["fallback"]["hint"]


def test_map_transport_failure_and_bad_center_are_explicit_errors(monkeypatch):
    monkeypatch.setattr(_geo, "poi_search", lambda *a, **k: (None, "network down"))
    data = json.loads(search_nearby("公园", lat=CENTER[0], lng=CENTER[1]))
    assert "error" in data and "place search failed" in data["error"]
    assert "search" in data["hint"]

    missing = json.loads(search_nearby("公园"))
    assert "error" in missing and "missing center" in missing["error"]

    bad = json.loads(search_nearby("公园", lat=91, lng=114))
    assert "error" in bad and "latitude out of range" in bad["error"]

    empty = json.loads(search_nearby("  ", lat=CENTER[0], lng=CENTER[1]))
    assert "error" in empty


def test_no_map_key_gives_actionable_error(monkeypatch):
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "")
    data = json.loads(search_nearby("公园", lat=CENTER[0], lng=CENTER[1]))
    assert "no map API key" in data["error"]
    assert "TENCENT_MAP_KEY" in data["hint"]


def test_registry_exposes_search_nearby_and_prompt_requires_it(registry):
    spec = registry.get("search_nearby")
    assert spec is not None
    assert spec.parameters["required"] == ["keyword"]
    assert {"keyword", "lat", "lng", "city", "radius", "limit"} <= set(
        spec.parameters["properties"]
    )
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT

    assert "search_nearby" in VACATION_SYSTEM_PROMPT
    assert "附近发现这一步" in VACATION_SYSTEM_PROMPT
    assert "逐字复制本轮工具" in VACATION_SYSTEM_PROMPT
    assert "16 位哈希" in VACATION_SYSTEM_PROMPT
    # 原有规则仍必须在
    assert "spot_photos" in VACATION_SYSTEM_PROMPT
    assert "/assets/spots/" in VACATION_SYSTEM_PROMPT
    assert "打不开" in VACATION_SYSTEM_PROMPT


def test_fake_llm_nearby_flow_is_one_search_three_routes_zero_poi_info(
    registry, dummy_config, monkeypatch
):
    """集成（fake LLM）：一次 search_nearby → 三个 plan_route → 直接回答。"""
    poi_calls: list[str] = []
    route_calls: list[tuple[str, str, str]] = []

    def fake_poi_search(keyword, boundary, page_size=10, page_index=1, session=None, *, orderby=""):
        poi_calls.append(boundary)
        return (
            {
                "status": 0,
                "data": [
                    _poi("甲社区公园", 400, lat=22.705, lng=114.400),
                    _poi("乙湿地公园", 800, lat=22.708, lng=114.401),
                    _poi("丙街心公园", 300, lat=22.704, lng=114.402),
                    _poi("丁远郊公园", 5000, lat=22.75, lng=114.45),
                ],
            },
            None,
        )

    def fake_reverse_geocode(lat, lng, session=None):
        return (
            {"status": 0, "result": {"address": f"深圳测试路{lat:.3f}", "province": "广东省", "city": "深圳市", "district": "坪山区"}},
            None,
        )

    def fake_route(mode, origin, destination, session=None):
        route_calls.append((mode, origin, destination))
        # 同一模式的固定真实结构（只是 mock 的“地图返回”，单位 米/分钟）
        return (
            {
                "status": 0,
                "result": {"routes": [{"distance": 620, "duration": 9}]},
            },
            None,
        )

    monkeypatch.setattr(_geo, "poi_search", fake_poi_search)
    monkeypatch.setattr(_geo, "reverse_geocode", fake_reverse_geocode)
    monkeypatch.setattr(_geo, "route", fake_route)
    monkeypatch.setattr(
        map_module,
        "_geo",
        _geo,
    )

    llm = FakeLLM()
    llm.push_tool(
        "search_nearby",
        {"keyword": "公园", "lat": 22.703379, "lng": 114.398925, "limit": 3},
    )
    # 模型在同一个 assistant turn 里对最近三个候选各发一个 plan_route
    llm.push_tools(
        [
            (
                "plan_route",
                {
                    "from_place": "22.703379,114.398925",
                    "to_place": "22.704,114.402",
                    "mode": "walking",
                    "city": "深圳",
                },
            ),
            (
                "plan_route",
                {
                    "from_place": "22.703379,114.398925",
                    "to_place": "22.705,114.400",
                    "mode": "walking",
                    "city": "深圳",
                },
            ),
            (
                "plan_route",
                {
                    "from_place": "22.703379,114.398925",
                    "to_place": "22.708,114.401",
                    "mode": "walking",
                    "city": "深圳",
                },
            ),
        ]
    )
    llm.push_final("附近最近的三个公园是丙街心公园、甲社区公园、乙湿地公园，步行约 9 分钟。")

    harness = AgentHarness(llm, registry, dummy_config)
    answer = harness.run("附近还有什么公园")

    tool_events = [e for e in harness.events if e.type == "tool_result"]
    names = [e.payload["name"] for e in tool_events]
    assert names.count("search_nearby") == 1
    assert names.count("plan_route") == 3
    assert names.count("poi_info") == 0
    assert names.count("search") == 0, "有地图时不应先走网页搜索"
    assert len(names) == 4, "总工具调用受控：1 次周边 + 3 次路线"
    assert all(not e.payload["is_error"] for e in tool_events)
    assert len(llm.calls) == 3
    assert len(poi_calls) == 1 and len(route_calls) == 3
    # 传给地图的终点是最近三个（距离 300/400/800），5000 米的那个被 limit=3 排除
    assert {call[2] for call in route_calls} == {
        "22.704000,114.402000",
        "22.705000,114.400000",
        "22.708000,114.401000",
    }
    assert "丙街心公园" in answer
    nearby_result = json.loads(
        next(e for e in tool_events if e.payload["name"] == "search_nearby").payload["content"]
    )
    assert [x["name"] for x in nearby_result["results"]] == [
        "丙街心公园",
        "甲社区公园",
        "乙湿地公园",
    ]
