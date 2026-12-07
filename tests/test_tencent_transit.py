"""腾讯公交（``direction/v1/transit``）的离线用例 —— **换乘链唯一能出数的那条路**。

为什么单独一个文件：百度的公交接口只有汇总（``routes[].{distance,duration}``），
"坐几号线、在哪换"要么从腾讯拿，要么就答不上。2026-11-02 真机实测：
百度这把 AK 对成都的查询恒返回 0 个 ``steps``，同一对坐标走腾讯有完整
``lines[]``。所以这段解析是"能不能报线路"的**全部依赖**，值得单独守。

三个坑，每条都有对应用例：

1. **``duration`` 单位是分钟，不是秒**。百度是秒，腾讯是分钟；照抄百度的
   ``_seconds_to_minutes`` 会把"地铁 8 分钟"算成 0 分钟，**而且不报错**。
2. **``geton`` / ``getoff`` 在 ``lines[]`` 里**，在 ``steps[]`` 上读永远是 ``None``，
   于是每条地铁都成了"从某站到某站"。
3. **``polyline`` 不许进 ``segments``**。压缩坐标串几百点，进上下文就是几万 token
   的噪音，模型只念站名。

**全程不联网**：``build_session`` 换成假 Session，``get_map_key`` 换成假 Key。
"""

from __future__ import annotations

import json

import pytest

from agent_harness.tools import _baidu, _geo, _tencent
from agent_harness.tools import map as map_tools


class FakeResponse:
    def __init__(self, payload: object = None, status_code: int = 200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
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
                return FakeResponse(behavior)
        raise AssertionError(f"未预置该 url 的响应: {url}")


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """假 Key + 只走腾讯 + 清熔断表。真 Key 在 .env 里，绝不能让用例打到真接口。"""
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "fake-tencent-key")
    monkeypatch.setattr(_tencent, "build_session", lambda: FakeSession([]))
    monkeypatch.setattr(_geo, "PROVIDERS", ("tencent",))
    _tencent.reset_quota_state()
    yield
    _tencent.reset_quota_state()


def _patch(monkeypatch, routes: list[tuple[str, object]]) -> FakeSession:
    session = FakeSession(routes)
    monkeypatch.setattr(_tencent, "build_session", lambda: session)
    return session


# ----------------------------------------------------------------------
# 样本：**腾讯原始形状**（``steps[].lines[]``，不是归一后的 segments）
# ----------------------------------------------------------------------

#: 一个换乘方案：步行 -> 地铁1号线 -> 步行换乘 -> 地铁3号线 -> 步行到目的地。
#:
#: ``duration`` 全部按**分钟**写（腾讯口径）。地铁路段刻意只给 ``lines[].duration``
#: 不给 ``steps[].duration`` —— 真实响应就是这样，取不到就得往下找一层。
TRANSIT_OK = {
    "status": 0,
    "result": {
        "routes": [
            {
                "distance": 6337,
                "duration": 35,
                "price": 300,
                "steps": [
                    {
                        "mode": "WALKING",
                        "distance": 143,
                        "duration": 2,
                        "direction": "东北",
                        "polyline": [30.657454, 104.065753, -882, 8],
                    },
                    {
                        "mode": "TRANSIT",
                        "lines": [
                            {
                                "vehicle": "SUBWAY",
                                "title": "地铁1号线",
                                "station_count": 3,
                                "duration": 8,
                                "geton": {
                                    "title": "天府广场",
                                    "location": {"lat": 30.65745, "lng": 104.065747},
                                    "exit": {"title": "C口"},
                                },
                                "getoff": {
                                    "title": "省体育馆",
                                    "location": {"lat": 30.633375, "lng": 104.066546},
                                },
                                "stations": [
                                    {"title": "锦江宾馆"},
                                    {"title": "华西坝"},
                                    {"title": "省体育馆"},
                                ],
                                "polyline": [30.657454, 104.065753, -882, 8],
                            }
                        ],
                    },
                    {
                        "mode": "WALKING",
                        "distance": 92,
                        "duration": 1,
                        "direction": "东",
                    },
                    {
                        "mode": "TRANSIT",
                        "lines": [
                            {
                                "vehicle": "SUBWAY",
                                "title": "地铁3号线",
                                "station_count": 2,
                                "duration": 7,
                                "geton": {"title": "省体育馆"},
                                "getoff": {"title": "高升桥"},
                            }
                        ],
                    },
                    {
                        "mode": "WALKING",
                        "distance": 952,
                        "duration": 14,
                        "direction": "东北",
                    },
                ],
            }
        ]
    },
}

#: 只有汇总、没有 ``steps`` —— 百度那把 AK 的真实表现，也是"说不出坐几号线"的根源。
#:
#: **这个样本只能喂给腾讯**：腾讯的 ``duration`` 是分钟。同一份数据给百度会被
#: 当成秒（35 秒 → 1 分钟），两家的单位不同，假响应不能混用。
TRANSIT_SUMMARY_ONLY = {
    "status": 0,
    "result": {"routes": [{"distance": 6337, "duration": 35}]},
}

#: 百度口径的同一份汇总（``duration`` 是**秒**）：2100 秒 = 35 分钟。
BAIDU_TRANSIT_SUMMARY_ONLY = {
    "status": 0,
    "result": {"routes": [{"distance": 6337, "duration": 2100}]},
}


def test_transit_segments_name_lines_and_stops(monkeypatch):
    """要说出"坐几号线、在哪上、在哪下、几站"，而不是只有一个总时长。"""
    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_OK)])
    data = json.loads(
        map_tools.plan_route("30.6573,104.0655", "30.6438,104.0483", "transit")
    )

    assert data["duration_minutes"] == 35
    assert data["transfer_count"] == 1, "两段乘车 = 换乘一次"
    assert [seg["kind"] for seg in data["segments"]] == [
        "walk",
        "ride",
        "walk",
        "ride",
        "walk",
    ]

    subway = data["segments"][1]
    assert subway["line"] == "地铁1号线"
    assert subway["from_stop"] == "天府广场"
    assert subway["to_stop"] == "省体育馆"
    assert subway["stop_count"] == 3
    assert subway["subway"] is True
    assert data["source"] == "tencent_lbs"


def test_transit_duration_is_taken_as_minutes_not_seconds(monkeypatch):
    """腾讯的 ``duration`` 已经是分钟，**再除 60 就全错**。

    这是本项目里最容易写错又最不报错的一处：百度同名字段是秒。
    真按百度那样换算，"地铁 8 分钟"变成 0、"步行 14 分钟"变成 0，
    ``status`` 依然 0，整条路线看起来快得像瞬移。
    """
    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_OK)])
    data = json.loads(
        map_tools.plan_route("30.6573,104.0655", "30.6438,104.0483", "transit")
    )
    minutes = [
        seg["duration_minutes"] for seg in data["segments"] if "duration_minutes" in seg
    ]
    assert minutes == [2, 8, 1, 7, 14], f"逐段分钟数被改坏了：{minutes}"


def test_transit_walk_text_is_a_sentence(monkeypatch):
    """腾讯只给方位词（"东北"），拼上距离才是人话。

    直接把 ``direction`` 当 ``text`` 透出去，模型会念"步行 2 分钟，东北"这种半句。
    """
    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_OK)])
    data = json.loads(
        map_tools.plan_route("30.6573,104.0655", "30.6438,104.0483", "transit")
    )
    first_walk = data["segments"][0]
    assert first_walk["text"] == "向东北步行143米"


def test_transit_segments_carry_no_geometry(monkeypatch):
    """``polyline`` / 途经站坐标**不许**进换乘链。"""
    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_OK)])
    data = json.loads(
        map_tools.plan_route("30.6573,104.0655", "30.6438,104.0483", "transit")
    )
    blob = json.dumps(data["segments"], ensure_ascii=False)
    assert "polyline" not in blob
    assert "location" not in blob and "lat" not in blob


def test_bus_line_gets_no_subway_tag(monkeypatch):
    """公交不是地铁，别挂 ``subway``。"""
    payload = {
        "status": 0,
        "result": {
            "routes": [
                {
                    "distance": 2000,
                    "duration": 20,
                    "steps": [
                        {
                            "mode": "TRANSIT",
                            "duration": 18,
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
                }
            ]
        },
    }
    plan = _tencent.parse_transit_steps(payload["result"]["routes"][0]["steps"])
    ride = plan["segments"][0]
    assert ride["line"] == "53路"
    assert "subway" not in ride


def test_first_named_line_wins_when_several_are_available():
    """一段可以有好几条可选线路（"53路 / 99路 都能坐"），取第一条有名字的。

    真实响应里 ``lines`` 是数组；死取 ``lines[0]`` 碰上没名字的那条会白丢一整段。
    """
    plan = _tencent.parse_transit_steps(
        [
            {
                "mode": "TRANSIT",
                "lines": [
                    {"vehicle": "BUS", "title": ""},
                    {"vehicle": "BUS", "title": "99路", "geton": {"title": "A站"}},
                ],
            }
        ]
    )
    assert plan["segments"][0]["line"] == "99路"


def test_long_itinerary_is_truncated_not_silently_dropped():
    """超过 12 段要截断并打 ``truncated`` —— 静默丢会让模型以为路线就这么多。"""
    steps = [
        {
            "mode": "TRANSIT",
            "lines": [{"vehicle": "BUS", "title": f"{i}路"}],
        }
        for i in range(1, 20)
    ]
    plan = _tencent.parse_transit_steps(steps)
    assert len(plan["segments"]) == _tencent.MAX_TRANSIT_SEGMENTS
    assert plan["truncated"] is True


def test_broken_structure_returns_empty_chain():
    """结构变了就给空链，不许抛 —— 公交解析失败不该让整条路线消失。"""
    assert _tencent.parse_transit_steps(None)["segments"] == []
    assert _tencent.parse_transit_steps("nope")["segments"] == []
    assert _tencent.parse_transit_steps([{"mode": "TRANSIT"}])["segments"] == []


# ----------------------------------------------------------------------
# 选源：百度给不出换乘链时，必须去问腾讯
# ----------------------------------------------------------------------


def test_transit_without_itinerary_falls_back_to_tencent(monkeypatch):
    """百度 status=0 但只有距离耗时 —— **继续问下一家**，别拿"35 分钟"交差。

    这是本轮修的核心：旧 ``_run`` 见到 ``status == 0`` 就返回，
    于是永远停在百度，永远答不出"坐几号线"。
    """
    monkeypatch.setattr(_geo, "PROVIDERS", ("baidu", "tencent"))
    monkeypatch.setattr(_baidu, "get_key", lambda: "fake-baidu-ak")
    monkeypatch.setattr(_baidu, "reset_quota_state", lambda: None)
    monkeypatch.setattr(
        _baidu,
        "build_session",
        lambda: FakeSession([("directionlite/v1/transit", BAIDU_TRANSIT_SUMMARY_ONLY)]),
    )
    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_OK)])

    data = json.loads(
        map_tools.plan_route("30.6573,104.0655", "30.6438,104.0483", "transit")
    )
    assert data["source"] == "tencent_lbs", "百度没换乘链，就该换腾讯"
    assert [s["line"] for s in data["segments"] if s["kind"] == "ride"] == [
        "地铁1号线",
        "地铁3号线",
    ]


def test_transit_all_providers_without_itinerary_still_returns_summary(monkeypatch):
    """两家都只说得出距离耗时：**降级返回那份汇总**，但仍不许编线路。

    有数字总比全空强（"35 分钟，但说不出坐几号线"是诚实的）。这一层看工具输出；
    "问过两家"的痕迹在 ``_geo.route`` 的 ``_attempts`` 里，由下一条用例守。
    """
    monkeypatch.setattr(_geo, "PROVIDERS", ("baidu", "tencent"))
    monkeypatch.setattr(_baidu, "get_key", lambda: "fake-baidu-ak")
    monkeypatch.setattr(_baidu, "reset_quota_state", lambda: None)
    monkeypatch.setattr(
        _baidu,
        "build_session",
        lambda: FakeSession([("directionlite/v1/transit", BAIDU_TRANSIT_SUMMARY_ONLY)]),
    )
    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_SUMMARY_ONLY)])

    data = json.loads(
        map_tools.plan_route("30.6573,104.0655", "30.6438,104.0483", "transit")
    )
    assert data["distance_meters"] == 6337
    assert data["duration_minutes"] == 35, "百度的秒被换算成分钟了"
    assert "segments" not in data, "没有换乘链就不许有 segments"
    assert "只给到汇总" in data["note"], "要提醒模型这时不许编换乘细节"


def test_geo_route_records_both_providers_when_nobody_has_itinerary(monkeypatch):
    """``_geo.route`` 的 ``_attempts`` 要能看出"问过两家、都没换乘链"。"""
    monkeypatch.setattr(_geo, "PROVIDERS", ("baidu", "tencent"))
    monkeypatch.setattr(_baidu, "get_key", lambda: "fake-baidu-ak")
    monkeypatch.setattr(_baidu, "reset_quota_state", lambda: None)
    monkeypatch.setattr(
        _baidu,
        "build_session",
        lambda: FakeSession([("directionlite/v1/transit", BAIDU_TRANSIT_SUMMARY_ONLY)]),
    )
    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_SUMMARY_ONLY)])

    payload, error = _geo.route("transit", "30.6573,104.0655", "30.6438,104.0483")
    assert error is None and payload is not None
    attempts = payload.get("_attempts") or []
    providers = [item.get("provider") for item in attempts]
    assert providers == ["baidu", "tencent"], f"两家都要留痕：{providers}"
    outcomes = [item.get("outcome") for item in attempts]
    assert outcomes == ["no_itinerary", "no_itinerary"], outcomes


# ----------------------------------------------------------------------
# 公交**几何**（``transit_path``）：同一份响应的另一种投影
#
# 上面所有用例守的是"给模型读的换乘链"，下面这组守"给地图画的折线"。
# 两者是同一个接口的两次投影，谁都不能替谁：合并了要么上下文被坐标灌爆，
# 要么地图没东西可画。
# ----------------------------------------------------------------------

#: 一条真的能画出来的方案：步行 -> 地铁（带站点坐标和折线）-> 步行换乘 -> 高铁。
#:
#: ``polyline`` 是腾讯的压缩格式：``[lat0, lng0, dlat, dlng, ...]``，差分单位 1e-6 度。
TRANSIT_GEO = {
    "status": 0,
    "result": {
        "routes": [
            {
                "distance": 120000,
                "duration": 96,
                "steps": [
                    {
                        "mode": "WALKING",
                        "distance": 143,
                        "duration": 2,
                        "polyline": [30.657454, 104.065753, 882, -8],
                    },
                    {
                        "mode": "TRANSIT",
                        "lines": [
                            {
                                "vehicle": "SUBWAY",
                                "title": "地铁1号线",
                                "station_count": 3,
                                "distance": 3200,
                                "duration": 8,
                                "geton": {
                                    "title": "天府广场",
                                    "location": {"lat": 30.657454, "lng": 104.065753},
                                },
                                "getoff": {
                                    "title": "省体育馆",
                                    "location": {"lat": 30.633375, "lng": 104.066546},
                                },
                                "stations": [
                                    {"title": "锦江宾馆", "location": {"lat": 30.652, "lng": 104.065}},
                                    {"title": "华西坝", "location": {"lat": 30.641, "lng": 104.066}},
                                    {"title": "省体育馆", "location": {"lat": 30.633375, "lng": 104.066546}},
                                ],
                                "polyline": [30.657454, 104.065753, -5000, 400, -5000, 400],
                            }
                        ],
                    },
                    {
                        "mode": "WALKING",
                        "distance": 92,
                        "duration": 1,
                        "polyline": [30.633375, 104.066546, 300, 0],
                    },
                    {
                        "mode": "TRANSIT",
                        "lines": [
                            {
                                "vehicle": "RAIL",
                                "title": "G382",
                                "station_count": 2,
                                "duration": 86,
                                "geton": {
                                    "title": "成都东",
                                    "location": {"lat": 30.6334, "lng": 104.0666},
                                },
                                "getoff": {
                                    "title": "重庆北",
                                    "location": {"lat": 29.6091, "lng": 106.5523},
                                },
                                "stations": [
                                    {"title": "成都东", "location": {"lat": 30.6334, "lng": 104.0666}},
                                    {"title": "重庆北", "location": {"lat": 29.6091, "lng": 106.5523}},
                                ],
                                "polyline": [30.6334, 104.0666, -1024300, 2485700],
                            }
                        ],
                    },
                ],
            }
        ]
    },
}


def test_decode_polyline_treats_everything_after_the_first_point_as_deltas():
    """首点是绝对坐标，其后是相对**前一点**的差分（单位 1e-6 度）。

    这条断言来自 2026-11-19 的实测：深圳湾公园 -> 后海站 的两点折线是
    ``[22.509555, 113.959669, 7590, -19478]``，加出来正好是 ``geton`` 的坐标。
    把差分当绝对坐标读不会报错，只会把整条线画到赤道附近。
    """
    points = _tencent.decode_polyline([22.509555, 113.959669, 7590, -19478])
    assert len(points) == 2
    assert (round(points[1]["lat"], 6), round(points[1]["lng"], 6)) == (22.517145, 113.940191)


@pytest.mark.parametrize("raw", [None, [], [1.0], ["x", "y", 1, 2], {"lat": 1}])
def test_decode_polyline_refuses_to_guess(raw):
    """格式不对就返回空数组，不"猜一个" —— 猜出来的线会出现在地图上，
    而没人会想到去怀疑它。"""
    assert _tencent.decode_polyline(raw) == []


@pytest.mark.parametrize(
    "line,kind",
    [
        ({"vehicle": "SUBWAY", "title": "地铁2号线"}, "subway"),
        ({"vehicle": "RAIL", "title": "G382"}, "rail"),
        ({"title": "城际铁路"}, "rail"),
        ({"title": "82路"}, "bus"),
        # K578 可能是公交也可能普速列车：只有 G/D/C 才按车次号判，别猜
        ({"title": "K578"}, "bus"),
    ],
)
def test_vehicle_kind_drives_the_colour(line, kind):
    assert _tencent._vehicle_kind(line) == kind


def test_transit_path_returns_one_leg_per_transport_mode(monkeypatch):
    """步行/地铁/步行/高铁 —— 四段四种颜色，这是"一段交通方式一条线"的数据基础。"""
    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_GEO)])

    payload, error = _tencent.transit_path("30.6573,104.0655", "30.6438,104.0483")
    assert error is None and payload is not None

    legs = payload["result"]["legs"]
    assert [leg["kind"] for leg in legs] == ["walk", "ride", "walk", "ride"]
    assert [leg.get("vehicle") for leg in legs] == [None, "subway", None, "rail"]

    subway = legs[1]
    assert subway["line"] == "地铁1号线"
    assert len(subway["points"]) == 3
    assert [stop["name"] for stop in subway["stops"]] == ["锦江宾馆", "华西坝", "省体育馆"]
    assert subway["from_stop"]["name"] == "天府广场"
    assert subway["to_stop"]["name"] == "省体育馆"
    assert subway["distance_meters"] == 3200
    assert subway["duration_minutes"] == 8

    rail = legs[3]
    assert rail["line"] == "G382"
    assert rail["to_stop"]["name"] == "重庆北"


def test_transit_path_never_touches_the_model_facing_segments(monkeypatch):
    """几何只走 ``transit_path``：``route()`` 的 segments 里不许出现坐标。"""
    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_GEO)])

    payload, _ = _tencent.transit_path("30.6573,104.0655", "30.6438,104.0483")
    assert "points" in payload["result"]["legs"][0]

    summary, _ = _tencent.route("transit", "30.6573,104.0655", "30.6438,104.0483")
    for segment in summary["result"]["routes"][0]["segments"]:
        assert "points" not in segment
        assert "polyline" not in segment


def test_transit_path_keeps_business_failure_shape(monkeypatch):
    """算错了就是算错了：不要塞一个空 legs 把它伪装成"算出来但没路线"。"""
    _patch(monkeypatch, [("direction/v1/transit", {"status": 311, "message": "key格式错误"})])

    payload, error = _tencent.transit_path("30.6573,104.0655", "30.6438,104.0483")
    assert error is None and payload is not None
    assert payload["status"] == 311
    assert "legs" not in (payload.get("result") or {})


def test_stations_without_coordinates_are_skipped_not_invented():
    """真实响应里确实有站点只给名字；没有坐标就不画，绝不编一个位置。"""
    legs = _tencent._transit_legs(TRANSIT_OK["result"]["routes"][0])
    subway = legs[1]
    assert subway["stops"] == []          # 样本里的三个站都没有 location
    assert subway["from_stop"]["name"] == "天府广场"   # 上车站有坐标就用

    # 第二趟车（地铁3号线）连 geton/getoff 都没有坐标：只留站名，不编位置
    nameless = legs[2]
    assert nameless["from_stop"] is None
    assert nameless["to_stop"] is None
    assert nameless["points"] == []       # 没折线也没坐标：这一段画不出来，前端会跳过


# ----------------------------------------------------------------------
# 多方案：一次请求里腾讯就把几条都给了
# ----------------------------------------------------------------------

def _walk_step(delta: int) -> dict:
    return {
        "mode": "WALKING",
        "distance": 143,
        "duration": 2,
        "polyline": [30.657454, 104.065753, delta, -8],
    }


def test_transit_path_returns_every_option_from_one_request(monkeypatch):
    """``routes`` 有几条就给几条：**同一发请求**，不多烧一次配额。

    这是"多条方案"能做得起的前提 —— 如果每条方案各发一次请求，三个方案
    就是三倍 ``direction`` 消耗，用户点开一次路线页就吃掉一天配额的零头。
    """
    routes = [
        {"distance": 1000, "duration": 10, "steps": [_walk_step(100)]},
        {"distance": 2000, "duration": 20, "steps": [_walk_step(200)]},
        {"distance": 3000, "duration": 30, "steps": [_walk_step(300)]},
    ]
    session = _patch(
        monkeypatch,
        [("direction/v1/transit", {"status": 0, "result": {"routes": routes}})],
    )

    payload, _ = _tencent.transit_path("30.6573,104.0655", "30.6438,104.0483")

    result = payload["result"]
    assert [o["variant"] for o in result["options"]] == [0, 1, 2]
    assert [o["distance"] for o in result["options"]] == [1000, 2000, 3000]
    # 顶层三项 = 第一套方案：P3 之前的前端只读这一层
    assert result["legs"] == result["options"][0]["legs"]
    assert result["distance"] == 1000
    assert result["duration"] == 10
    assert len(session.calls) == 1


def test_transit_path_keeps_at_most_three_options(monkeypatch):
    """第四条开始是"多绕十站"的变体，画上去只是把三条线糊成一片。"""
    routes = [
        {"distance": i, "duration": i, "steps": [_walk_step(i)]} for i in range(1, 6)
    ]
    _patch(monkeypatch, [("direction/v1/transit", {"status": 0, "result": {"routes": routes}})])

    payload, _ = _tencent.transit_path("30.6573,104.0655", "30.6438,104.0483")

    assert len(payload["result"]["options"]) == _tencent.MAX_TRANSIT_OPTIONS
    assert payload["result"]["distance"] == 1


def test_step_index_is_the_original_step_position():
    """两个投影（给模型 / 给地图）必须给同一个编号。

    中间有一步画不出来（没有 ``polyline``）时，**后面的步不能往前挪号** ——
    否则"底栏第 2 步"和"图上第 2 条腿"指的就不是同一件事。
    """
    route = {
        "steps": [
            {"mode": "WALKING"},  # 没有折线：两个投影都会跳过它
            {"mode": "WALKING", "distance": 100, "duration": 2,
             "polyline": [30.657454, 104.065753, 882, -8], "direction": "东北"},
            {
                "mode": "TRANSIT",
                "lines": [{
                    "title": "地铁1号线",
                    "duration": 8,
                    "geton": {"title": "天府广场", "location": {"lat": 30.65745, "lng": 104.065747}},
                    "getoff": {"title": "省体育馆", "location": {"lat": 30.6334, "lng": 104.0665}},
                    "polyline": [30.65745, 104.065747, 0, 0],
                }],
            },
        ]
    }

    legs = _tencent._transit_legs(route)
    plan = _tencent.parse_transit_steps(route["steps"])

    assert [leg["step"] for leg in legs] == [1, 2]
    assert [seg["step"] for seg in plan["segments"]] == [1, 2]


def test_normalize_route_carries_geometry_per_option(monkeypatch):
    """``route()`` 也要把折线留在 ``routes[].geometry`` 里。

    这是"卡片与地图同源"的前提：明细（``segments``）和折线（``geometry``）必须是
    **同一次响应**的两份投影。2026-12-07 之前折线只走 ``transit_path()``，
    前端按起终点另取一次，于是同一段路在卡片上是 9 号线、地图上画成 13 号线
    （隔十几天腾讯首推变了），点某一步还没反应。
    """
    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_GEO)])
    payload, _ = _tencent.route("transit", "30.6573,104.0655", "30.6438,104.0483")
    entry = payload["result"]["routes"][0]

    assert entry["geometry"], "折线要跟着 routes 一起回来"
    assert [leg["kind"] for leg in entry["geometry"]] == [
        seg["kind"] for seg in entry["segments"]
    ], "两份投影的段数/顺序必须一致"
    # 编号同源：底栏第 N 步点的就是图上第 N 条腿
    assert [leg.get("step") for leg in entry["geometry"]] == [
        seg.get("step") for seg in entry["segments"]
    ]


def test_normalize_route_geometry_never_leaks_into_model_segments(monkeypatch):
    """折线只挂在 route 上，**不许**混进 ``segments`` —— 那一条要进模型上下文。"""
    _patch(monkeypatch, [("direction/v1/transit", TRANSIT_GEO)])
    payload, _ = _tencent.route("transit", "30.6573,104.0655", "30.6438,104.0483")

    for segment in payload["result"]["routes"][0]["segments"]:
        assert "points" not in segment
        assert "geometry" not in segment
