"""地图展示层单测：坐标校验、折线缓存、降级 reason。

**不发真实请求**：``_geo.route_path`` / ``_geo.path_available`` 全部换掉。
"""

from __future__ import annotations

import pytest

from app import mapview

ORIGIN = "30.659800,104.063300"
DEST = "30.642100,104.083100"


@pytest.fixture(autouse=True)
def _clean_cache():
    # 持久层在这里**断开**：本文件只验内存缓存与上游取数，不建库。
    # 不断开的话，别处 create_app 注入过的挂钩会真写库（而本文件多数用例
    # 根本没初始化数据库），断言就变成"看测试执行顺序"的偶发红。
    mapview.bind_geometry(None, None)
    mapview.reset_cache()
    yield
    mapview.bind_geometry(None, None)
    mapview.reset_cache()


def _payload(points=None, provider="tencent"):
    pts = points if points is not None else [
        {"lat": 30.6598, "lng": 104.0633},
        {"lat": 30.6421, "lng": 104.0831},
    ]
    return {"status": 0, "_provider": provider, "result": {"path": pts}}


def test_parse_latlng_is_lat_first():
    assert mapview.parse_latlng("30.6598,104.0633") == (30.6598, 104.0633)
    # 很多人会写成"经度,纬度"—— 104 当纬度必须被拦下，而不是安静地画到海里
    assert mapview.parse_latlng("104.0633,30.6598") is None


@pytest.mark.parametrize("text", ["", "30.6", "x,y", "30.6,104.0,1", "nan,104", "0,0"])
def test_parse_latlng_rejects_junk(text):
    assert mapview.parse_latlng(text) is None


def test_fmt_kills_float_tails():
    assert mapview.fmt(30.659800000000004, 104.0633) == "30.659800,104.063300"
    assert mapview.fmt(30.6598, 104.0633) == mapview.fmt(30.659800000000004, 104.0633)


def test_route_path_ok(monkeypatch):
    monkeypatch.setattr(mapview._geo, "path_available", lambda: True)
    monkeypatch.setattr(mapview._geo, "route_path", lambda *a, **k: (_payload(), None))

    out = mapview.route_path("driving", ORIGIN, DEST)
    assert out["ok"] is True
    assert out["mode"] == "driving"
    assert out["source"] == "tencent_lbs"
    assert len(out["points"]) == 2
    assert out["cached"] is False


def test_route_path_caches_success(monkeypatch):
    calls = []

    def fake(mode, origin, destination, session=None):
        calls.append((mode, origin, destination))
        return _payload(), None

    monkeypatch.setattr(mapview._geo, "path_available", lambda: True)
    monkeypatch.setattr(mapview._geo, "route_path", fake)

    first = mapview.route_path("driving", ORIGIN, DEST)
    second = mapview.route_path("driving", ORIGIN, DEST)

    assert first["cached"] is False
    assert second["cached"] is True
    assert len(calls) == 1, "同一个点第二次必须命中缓存，不再打上游"


def test_transit_is_unsupported_without_touching_upstream(monkeypatch):
    called = []
    monkeypatch.setattr(mapview._geo, "route_path", lambda *a, **k: called.append(1))

    out = mapview.route_path("transit", ORIGIN, DEST)
    assert out["ok"] is False
    assert out["reason"] == "unsupported"
    assert called == []


def test_no_key_uses_path_available_gate(monkeypatch):
    """只配腾讯时 has_any_key() 为真，但折线画不出来 —— 必须报 no_key 而不是 network_error。"""
    monkeypatch.setattr(mapview._geo, "path_available", lambda: False)

    out = mapview.route_path("driving", ORIGIN, DEST)
    assert out["ok"] is False
    assert out["reason"] == "no_key"


def test_network_error_and_short_ttl(monkeypatch):
    calls = []

    def fake(mode, origin, destination, session=None):
        calls.append(1)
        return None, "timeout"

    monkeypatch.setattr(mapview._geo, "path_available", lambda: True)
    monkeypatch.setattr(mapview._geo, "route_path", fake)

    out = mapview.route_path("driving", ORIGIN, DEST)
    assert out["reason"] == "network_error"

    # 失败结论会缓存（防抖），但过了 FAIL_TTL 必须重新尝试
    mapview.route_path("driving", ORIGIN, DEST)
    assert len(calls) == 1

    monkeypatch.setattr(mapview, "FAIL_TTL", -1.0)
    mapview.reset_cache()
    mapview.route_path("driving", ORIGIN, DEST)
    mapview.route_path("driving", ORIGIN, DEST)
    assert len(calls) == 3


def test_no_geometry_when_points_too_few(monkeypatch):
    monkeypatch.setattr(mapview._geo, "path_available", lambda: True)
    monkeypatch.setattr(
        mapview._geo, "route_path", lambda *a, **k: (_payload(points=[]), None)
    )

    out = mapview.route_path("walking", ORIGIN, DEST)
    assert out["ok"] is False
    assert out["reason"] == "no_geometry"


def test_provider_error_is_classified(monkeypatch):
    payload = {"status": 121, "_provider": "tencent", "message": "配额超限"}
    monkeypatch.setattr(mapview._geo, "path_available", lambda: True)
    monkeypatch.setattr(mapview._geo, "route_path", lambda *a, **k: (payload, None))
    monkeypatch.setattr(mapview._geo, "check_status", lambda _p: ("当日额度用尽", "明天再试"))
    monkeypatch.setattr(mapview._geo, "outcome_of", lambda _p: "quota_exhausted")

    out = mapview.route_path("driving", ORIGIN, DEST)
    assert out["ok"] is False
    assert out["reason"] == "quota_exhausted"
    assert out["error"] == "当日额度用尽"
    assert out["hint"] == "明天再试"


def test_failed_results_do_not_poison_stats(monkeypatch):
    monkeypatch.setattr(mapview._geo, "path_available", lambda: True)
    monkeypatch.setattr(mapview._geo, "route_path", lambda *a, **k: (_payload(), None))
    mapview.route_path("driving", ORIGIN, DEST)
    assert mapview.stats() == {
        "cached": 1, "ok": 1, "cities": 0, "ips": 0, "persisted": 0
    }


# ----------------------------------------------------------------------
# 城市中心（定位全失败时的最后一级兜底）
# ----------------------------------------------------------------------


def _geo_payload(lat=22.5484, lng=114.0645, provider="baidu"):
    return {"status": 0, "_provider": provider, "result": {"location": {"lat": lat, "lng": lng}}}


def _no_network(monkeypatch):
    """默认把"联网那一步"换成会炸的函数：用例只想验本地逻辑时不该发请求。"""

    def boom(*a, **k):
        raise AssertionError("不该联网")

    monkeypatch.setattr(mapview._geo, "geocode", boom)


def test_city_point_ok_and_cached(monkeypatch):
    calls = []

    def fake(address, session=None):
        calls.append(address)
        return _geo_payload(), None

    monkeypatch.setattr(mapview._geo, "has_any_key", lambda: True)
    monkeypatch.setattr(mapview._geo, "geocode", fake)

    first = mapview.city_point("深圳")
    assert first["ok"] is True
    assert (first["lat"], first["lng"]) == (22.5484, 114.0645)
    assert first["cached"] is False

    second = mapview.city_point("深圳")
    assert second["cached"] is True
    # 第二次必须命中缓存：地名解析是要钱的，而且"城市中心"一天也不会变
    assert calls == ["深圳"]


def test_city_point_needs_a_name(monkeypatch):
    _no_network(monkeypatch)
    assert mapview.city_point("")["reason"] == "bad_name"
    assert mapview.city_point("   ")["reason"] == "bad_name"


def test_city_point_without_map_key(monkeypatch):
    _no_network(monkeypatch)
    monkeypatch.setattr(mapview._geo, "has_any_key", lambda: False)
    out = mapview.city_point("深圳")
    assert out["ok"] is False
    assert out["reason"] == "no_key"
    assert "TENCENT_MAP_KEY" in out["error"], "报错要指名该填哪个变量"


def test_city_point_network_error(monkeypatch):
    monkeypatch.setattr(mapview._geo, "has_any_key", lambda: True)
    monkeypatch.setattr(mapview._geo, "geocode", lambda *a, **k: (None, "timeout"))
    out = mapview.city_point("深圳")
    assert out["ok"] is False
    assert out["reason"] == "network_error"


@pytest.mark.parametrize(
    "payload",
    [
        {"status": 0, "_provider": "tencent", "result": {}},                  # 没 location
        {"status": 0, "_provider": "tencent", "result": {"location": {"lat": "x"}}},
        _geo_payload(lat=104.06, lng=30.65),                                   # 经纬度写反
    ],
)
def test_city_point_rejects_unusable_coords(monkeypatch, payload):
    """坐标写反绝不能上图：宁可"没定位"，也不要把人丢到几百公里外。"""
    monkeypatch.setattr(mapview._geo, "has_any_key", lambda: True)
    monkeypatch.setattr(mapview._geo, "geocode", lambda *a, **k: (payload, None))

    out = mapview.city_point("深圳")
    assert out["ok"] is False
    assert out["reason"] == "no_geometry"


def test_city_point_classifies_provider_errors(monkeypatch):
    monkeypatch.setattr(mapview._geo, "has_any_key", lambda: True)
    payload = {"status": 121, "_provider": "tencent", "message": "配额超限"}
    monkeypatch.setattr(mapview._geo, "geocode", lambda *a, **k: (payload, None))
    monkeypatch.setattr(mapview._geo, "check_status", lambda _p: ("当日额度用尽", "明天再试"))
    monkeypatch.setattr(mapview._geo, "outcome_of", lambda _p: "quota_exhausted")

    out = mapview.city_point("深圳")
    assert out["reason"] == "quota_exhausted"
    assert out["hint"] == "明天再试"


# ---------------------------------------------------------------- 公交逐段几何


def _transit_payload(legs=None, provider="tencent"):
    raw = legs if legs is not None else [
        {
            "kind": "walk",
            "points": [{"lat": 30.6598, "lng": 104.0633}, {"lat": 30.6574, "lng": 104.0657}],
            "distance_meters": 143,
            "duration_minutes": 2,
        },
        {
            "kind": "ride",
            "vehicle": "subway",
            "line": "地铁1号线",
            "points": [{"lat": 30.6574, "lng": 104.0657}, {"lat": 30.6334, "lng": 104.0665}],
            "stops": [{"name": "锦江宾馆", "lat": 30.652, "lng": 104.065}],
            "from_stop": {"name": "天府广场", "lat": 30.6574, "lng": 104.0657},
            "to_stop": {"name": "省体育馆", "lat": 30.6334, "lng": 104.0665},
        },
    ]
    return {
        "status": 0,
        "_provider": provider,
        "result": {"legs": raw, "distance": 6337, "duration": 35},
    }


def test_transit_path_returns_legs(monkeypatch):
    monkeypatch.setattr(mapview._geo, "transit_path_available", lambda: True)
    monkeypatch.setattr(mapview._geo, "transit_path", lambda *a, **k: (_transit_payload(), None))

    out = mapview.transit_path(ORIGIN, DEST)
    assert out["ok"] is True
    assert out["mode"] == "transit"
    assert out["source"] == "tencent_lbs"
    assert [leg["kind"] for leg in out["legs"]] == ["walk", "ride"]
    assert out["legs"][1]["vehicle"] == "subway"
    assert out["distance_meters"] == 6337
    assert out["cached"] is False


def test_transit_path_caches_and_shares_one_bucket(monkeypatch):
    """公交与折线共用一个缓存入口：淘汰口径不能分叉。"""
    calls = []

    def fake(origin, destination, session=None):
        calls.append((origin, destination))
        return _transit_payload(), None

    monkeypatch.setattr(mapview._geo, "transit_path_available", lambda: True)
    monkeypatch.setattr(mapview._geo, "transit_path", fake)

    first = mapview.transit_path(ORIGIN, DEST)
    second = mapview.transit_path(ORIGIN, DEST)
    assert first["cached"] is False and second["cached"] is True
    assert len(calls) == 1
    assert mapview.stats()["ok"] == 1


def test_transit_path_uses_its_own_gate(monkeypatch):
    """只配百度时"能算公交方案"成立、"能画公交"不成立。

    用 ``transit_available`` 顶替会让前端一直请求、一直拿不到几何，
    每条公交都退化成直线 —— 看起来像"我们没做公交"。
    """
    monkeypatch.setattr(mapview._geo, "transit_available", lambda: True)
    monkeypatch.setattr(mapview._geo, "transit_path_available", lambda: False)
    monkeypatch.setattr(
        mapview._geo,
        "transit_path",
        lambda *a, **k: pytest.fail("没有几何能力就不该发请求"),
    )

    out = mapview.transit_path(ORIGIN, DEST)
    assert out["ok"] is False
    assert out["reason"] == "no_key"


def test_transit_path_reports_empty_legs_as_no_geometry(monkeypatch):
    monkeypatch.setattr(mapview._geo, "transit_path_available", lambda: True)
    monkeypatch.setattr(mapview._geo, "transit_path", lambda *a, **k: (_transit_payload([]), None))

    out = mapview.transit_path(ORIGIN, DEST)
    assert out["ok"] is False
    assert out["reason"] == "no_geometry"


def test_bad_points_are_dropped_one_by_one(monkeypatch):
    """一条线中间有一个越界点：剔掉那一个，别把整段扔掉。"""
    legs = _transit_payload()["result"]["legs"]
    legs[1]["points"].insert(1, {"lat": 113.9, "lng": 30.6})     # 经纬写反
    monkeypatch.setattr(mapview._geo, "transit_path_available", lambda: True)
    monkeypatch.setattr(
        mapview._geo, "transit_path", lambda *a, **k: (_transit_payload(legs), None)
    )

    out = mapview.transit_path(ORIGIN, DEST)
    points = out["legs"][1]["points"]
    assert len(points) == 2
    assert all(p["lat"] < 54 for p in points)


def test_leg_with_too_few_points_is_dropped(monkeypatch):
    legs = [
        {"kind": "walk", "points": [{"lat": 30.66, "lng": 104.06}]},
        {"kind": "ride", "vehicle": "bus", "points": [
            {"lat": 30.66, "lng": 104.06}, {"lat": 30.64, "lng": 104.08}]},
    ]
    monkeypatch.setattr(mapview._geo, "transit_path_available", lambda: True)
    monkeypatch.setattr(
        mapview._geo, "transit_path", lambda *a, **k: (_transit_payload(legs), None)
    )

    out = mapview.transit_path(ORIGIN, DEST)
    assert len(out["legs"]) == 1
    assert out["legs"][0]["kind"] == "ride"


# ----------------------------------------------------------------------
# 持久层：库里有几何就别再打上游（2026-11-26 新增 route_geometry）
# ----------------------------------------------------------------------

def test_persisted_geometry_short_circuits_upstream(monkeypatch):
    """库里命中就**一次上游都不打**，并且标明 ``persisted``。

    这是"历史版本回看零请求"的核心保证：没有它，回看一版就要重取一次
    （重启、换会话、切版本都会重取），既烧 ``direction`` 配额又慢。
    """
    calls = []

    def boom(*a, **k):
        calls.append(a)
        raise AssertionError("命中库之后不该再打上游")

    load = lambda key, conv="": {"ok": True, "mode": "driving", "points": [
        {"lat": 30.6598, "lng": 104.0633}, {"lat": 30.6421, "lng": 104.0831}]}
    mapview.bind_geometry(load, lambda *a, **k: True)
    monkeypatch.setattr(mapview, "_fetch", boom)

    out = mapview.route_path("driving", ORIGIN, DEST)

    assert out["ok"] is True
    assert out.get("persisted") is True
    assert calls == []


def test_successful_fetch_is_written_back(monkeypatch):
    """成功取到的几何要落库一次；失败的不许落（否则一次故障被永久钉死）。"""
    saved = []
    mapview.bind_geometry(lambda key: None, lambda *a, **k: saved.append(k) or True)
    monkeypatch.setattr(mapview._geo, "path_available", lambda: True)
    monkeypatch.setattr(mapview._geo, "route_path", lambda *a, **k: (_payload(), None))

    mapview.route_path("driving", ORIGIN, DEST)

    assert len(saved) == 1
    assert saved[0]["mode"] == "driving"
    assert saved[0]["payload"]["ok"] is True
    # 统计字段不能顺手写进库：下次读出来会永远显示"命中缓存"
    assert "cached" not in saved[0]["payload"]


def test_failed_fetch_is_not_persisted(monkeypatch):
    saved = []
    mapview.bind_geometry(lambda key: None, lambda *a, **k: saved.append(k) or True)
    monkeypatch.setattr(mapview._geo, "path_available", lambda: True)
    monkeypatch.setattr(mapview._geo, "route_path", lambda *a, **k: (None, "boom"))

    out = mapview.route_path("driving", ORIGIN, DEST)

    assert out["ok"] is False
    assert saved == []


# ----------------------------------------------------------------------
# IP 兜底（浏览器定位在国内网络整条不通，见 2026-11-27 排查）
# ----------------------------------------------------------------------

def test_ip_point_is_cached_per_ip(monkeypatch):
    """同一个 IP 只问一次上游；第二次直接命中缓存。

    它服务的场景是"每次打开地图页都要知道城市"，不缓存等于每次进页面
    打一发腾讯，白白消耗配额。
    """
    calls = []

    def fake(ip=""):
        calls.append(ip)
        return {"ok": True, "city": "深圳市", "district": "坪山区",
                "lat": 22.69084, "lng": 114.34632}

    monkeypatch.setattr(mapview._tencent, "ip_location", fake)

    first = mapview.ip_point()
    second = mapview.ip_point()

    assert first["cached"] is False
    assert second["cached"] is True
    assert calls == [""], "第二次不该再打上游"
    assert mapview.stats()["ips"] == 1


def test_ip_point_passes_public_ip_through(monkeypatch):
    """有公网 IP 就传给它，定位才准；``127.0.0.1`` 由 api 层拦成空串。"""
    seen = []
    monkeypatch.setattr(
        mapview._tencent, "ip_location",
        lambda ip="": seen.append(ip) or {"ok": True, "lat": 1.0, "lng": 2.0},
    )

    mapview.ip_point("8.8.8.8")

    assert seen == ["8.8.8.8"]


def test_ip_point_failure_is_retried(monkeypatch):
    """失败结论只钉 60 秒：定位服务临时抽风后要能自愈，不能被永久钉死。"""
    calls = []
    monkeypatch.setattr(mapview, "FAIL_TTL", -1.0)
    monkeypatch.setattr(
        mapview._tencent, "ip_location",
        lambda ip="": calls.append(ip) or {"ok": False, "reason": "network_error", "error": "boom"},
    )

    mapview.ip_point()
    mapview.ip_point()

    assert len(calls) == 2


# ---- 逆地理：给"地图上手动选点"用 ----
# 桌面浏览器拿不到 Wi-Fi 指纹定位，IP 只到城市级。用户自己在地图上指一个点，
# 是唯一能把位置落到街道/楼的路。指完必须换回一句人话，否则用户没法核对。


def test_reverse_point_returns_short_label(monkeypatch):
    monkeypatch.setattr(
        mapview,
        "_reverse_lookup",
        lambda lat, lng: {
            "ok": True,
            "lat": lat,
            "lng": lng,
            "province": "广东省",
            "city": "深圳市",
            "district": "福田区",
            "address": "广东省深圳市福田区福中三路",
            "label": "福田区福中三路",
        },
    )

    out = mapview.reverse_point(22.5431, 114.0579)

    assert out["ok"] is True
    assert out["label"] == "福田区福中三路"
    assert out["cached"] is False


def test_reverse_point_is_cached_on_11m_grid(monkeypatch):
    """拖动时 idle 很密，按 4 位小数归并，十几米以内不要重复问上游。

    不归并的话，一次选点就能把 6000/日的 geocoder 配额吃掉几百。
    """
    calls = []

    def fake(lat, lng):
        calls.append((lat, lng))
        return {"ok": True, "lat": lat, "lng": lng, "label": "same"}

    monkeypatch.setattr(mapview, "_reverse_lookup", fake)

    mapview.reverse_point(22.54311, 114.05791)
    second = mapview.reverse_point(22.54312, 114.05792)

    assert len(calls) == 1, "同一个格网不该再问一次"
    assert second["cached"] is True


def test_reverse_point_rejects_point_outside_china():
    out = mapview.reverse_point(35.68, 139.76)   # 东京
    assert out["ok"] is False
    assert out["reason"] == "out_of_china"


def test_reverse_point_rejects_bad_coords():
    assert mapview.reverse_point("x", 1)["reason"] == "bad_point"


def test_reverse_lookup_without_map_key(monkeypatch):
    monkeypatch.setattr(mapview._geo, "has_any_key", lambda: False)
    out = mapview._reverse_lookup(22.5, 114.0)
    assert out["ok"] is False
    assert out["reason"] == "no_key"


def test_reverse_lookup_surfaces_provider_status(monkeypatch):
    monkeypatch.setattr(mapview._geo, "has_any_key", lambda: True)
    monkeypatch.setattr(
        mapview._geo,
        "reverse_geocode",
        lambda lat, lng: ({"status": 311, "message": "key格式错误"}, None),
    )
    out = mapview._reverse_lookup(22.5, 114.0)
    assert out["ok"] is False
    assert out["reason"] == "rejected"
    assert "key格式错误" in out["error"]


def test_short_address_drops_administrative_prefix():
    """完整地址在底栏小胶囊里放不下，省市两段也没有信息量。"""
    label = mapview._short_address(
        "广东省深圳市南山区科技中一路", "广东省", "深圳市", "南山区"
    )
    assert label == "南山区科技中一路"


def test_short_address_falls_back_to_district():
    label = mapview._short_address("", "广东省", "深圳市", "南山区")
    assert label == "南山区"


def test_reverse_lookup_treats_sea_as_no_address(monkeypatch):
    """海上/未收录的点返回 ``province="中国区域"``、市区皆空。

    2026-11-27 实测：深圳湾海面就是这个响应。它不是错误码，但也**不是地址** ——
    当门牌显示给用户，用户会以为"我选的这个地方叫中国区域"。
    """
    monkeypatch.setattr(mapview._geo, "has_any_key", lambda: True)
    monkeypatch.setattr(
        mapview._geo,
        "reverse_geocode",
        lambda lat, lng: (
            {
                "status": 0,
                "result": {"address": "中国区域", "province": "中国区域", "city": "", "district": ""},
            },
            None,
        ),
    )

    out = mapview._reverse_lookup(22.505, 113.963)

    assert out["ok"] is False
    assert out["reason"] == "no_address"
    assert out["lat"] == 22.505


# ---- 归属：几何记住"哪个会话在用"（P2） ----
# 几何是全站共享的一份（所以省配额），但必须记住最后谁在用，否则
# 删会话时清不掉它 —— 库里会一直挂着几 MB 没人认领的折线。


def test_conv_is_passed_to_load_and_save(monkeypatch):
    seen = []
    mapview.bind_geometry(
        lambda key, conv="": seen.append(("load", conv)) or None,
        lambda key, **kw: seen.append(("save", kw.get("conversation_id"))) or True,
    )
    monkeypatch.setattr(
        mapview, "_fetch",
        lambda *a: {"ok": True, "mode": "driving",
                    "points": [{"lat": 30.65, "lng": 104.06}, {"lat": 30.64, "lng": 104.08}]},
    )

    mapview.route_path("driving", ORIGIN, DEST, conv="c_42")

    assert seen == [("load", "c_42"), ("save", "c_42")]


def test_conv_does_not_enter_the_geometry_key():
    """归属不进键：同一段路在两个会话里必须命中同一行，否则等于没省配额。"""
    assert mapview.geometry_key("path", "driving", "a", "b") == "path|driving|a|b"


def test_memory_hit_still_moves_the_owner(monkeypatch):
    """第二次取同一段路走的是**内存**，不经过库 —— 归属在这里也要跟着挪。

    漏了这一步的现象很隐蔽：B 会话里明明一直能画出这条线，删 B 却清不掉
    库里那行（``conversation_id`` 还指着 A），要等服务重启才"自愈"。
    """
    saves = []
    mapview.bind_geometry(
        lambda key, conv="": None,
        lambda key, **kw: saves.append(kw.get("conversation_id")) or True,
    )
    monkeypatch.setattr(
        mapview, "_fetch",
        lambda *a: {"ok": True, "mode": "driving",
                    "points": [{"lat": 30.65, "lng": 104.06}, {"lat": 30.64, "lng": 104.08}]},
    )

    mapview.route_path("driving", ORIGIN, DEST, conv="c_1")
    again = mapview.route_path("driving", ORIGIN, DEST, conv="c_2")

    assert again["cached"] is True
    assert saves == ["c_1", "c_2"]


# ---- 归属：几何记住"哪个会话在用"（P2） ----
# 几何是全站共享的一份（所以省配额），但必须记住最后谁在用，否则
# 删会话时清不掉它 —— 库里会一直挂着几 MB 没人认领的折线。


def test_conv_is_passed_to_load_and_save(monkeypatch):
    seen = []
    mapview.bind_geometry(
        lambda key, conv="": seen.append(("load", conv)) or None,
        lambda key, **kw: seen.append(("save", kw.get("conversation_id"))) or True,
    )
    monkeypatch.setattr(
        mapview, "_fetch",
        lambda *a: {"ok": True, "mode": "driving",
                    "points": [{"lat": 30.65, "lng": 104.06}, {"lat": 30.64, "lng": 104.08}]},
    )

    mapview.route_path("driving", ORIGIN, DEST, conv="c_42")

    assert seen == [("load", "c_42"), ("save", "c_42")]


def test_conv_does_not_enter_the_geometry_key():
    """归属不进键：同一段路在两个会话里必须命中同一行，否则等于没省配额。"""
    assert mapview.geometry_key("path", "driving", "a", "b") == "path|driving|a|b"


def test_memory_hit_still_moves_the_owner(monkeypatch):
    """第二次取同一段路走的是**内存**，不经过库 —— 归属在这里也要跟着挪。

    漏了这一步的现象很隐蔽：B 会话里明明一直能画出这条线，删 B 却清不掉
    库里那行（``conversation_id`` 还指着 A），要等服务重启才"自愈"。
    """
    saves = []
    mapview.bind_geometry(
        lambda key, conv="": None,
        lambda key, **kw: saves.append(kw.get("conversation_id")) or True,
    )
    monkeypatch.setattr(
        mapview, "_fetch",
        lambda *a: {"ok": True, "mode": "driving",
                    "points": [{"lat": 30.65, "lng": 104.06}, {"lat": 30.64, "lng": 104.08}]},
    )

    mapview.route_path("driving", ORIGIN, DEST, conv="c_1")
    again = mapview.route_path("driving", ORIGIN, DEST, conv="c_2")

    assert again["cached"] is True
    assert saves == ["c_1", "c_2"]


# ---- 多方案：一次公交请求里带回来的几条线（P3） ----

def _transit_options_payload(options=None):
    legs = _transit_payload()["result"]["legs"]
    return {
        "status": 0,
        "_provider": "tencent",
        "result": {
            "legs": legs,
            "distance": 6337,
            "duration": 35,
            "options": options if options is not None else [
                {"variant": 0, "legs": legs, "distance": 6337, "duration": 35},
                {"variant": 1, "legs": [legs[0]], "distance": 5100, "duration": 42},
                {"variant": 2, "legs": [], "distance": 6000, "duration": 50},
            ],
        },
    }


def test_transit_returns_every_option_and_skips_empty(monkeypatch):
    monkeypatch.setattr(mapview._geo, "transit_path_available", lambda: True)
    monkeypatch.setattr(
        mapview._geo, "transit_path", lambda *a, **k: (_transit_options_payload(), None)
    )

    out = mapview.transit_path(ORIGIN, DEST)

    assert [o["variant"] for o in out["options"]] == [0, 1], "空方案不该占位"
    assert out["options"][1]["distance_meters"] == 5100
    # 老字段 = 第一套方案：P3 之前的前端一行不改也能画
    assert out["legs"] == out["options"][0]["legs"]
    assert out["distance_meters"] == 6337


def test_transit_option_numbering_survives_a_dropped_option(monkeypatch):
    """第一条方案清洗后空了，第二条仍叫 2 —— 编号是稳定标识，不是数组下标。"""
    bogus = [{"kind": "walk", "points": [{"lat": 999, "lng": 104}, {"lat": 30, "lng": 104}]}]
    monkeypatch.setattr(mapview._geo, "transit_path_available", lambda: True)
    monkeypatch.setattr(
        mapview._geo,
        "transit_path",
        lambda *a, **k: (
            _transit_options_payload([
                {"variant": 0, "legs": bogus, "distance": 1, "duration": 1},
                {"variant": 1, "legs": _transit_payload()["result"]["legs"]},
            ]),
            None,
        ),
    )

    out = mapview.transit_path(ORIGIN, DEST)

    assert [o["variant"] for o in out["options"]] == [1]
    assert out["legs"] == out["options"][0]["legs"]
    assert "distance_meters" not in out, "第一套被丢了，不能把它的距离留下"


def test_oversized_geometry_is_drawn_but_not_persisted(monkeypatch):
    """体积闸只管缓存：这一轮照样能画，只是不写库、下次重取。

    把闸调成 10 字节来模拟"异常大"的响应，断言两件事同时成立：
    ``ok=True``（图能画）且没有任何一次落库（库不撑大）。
    """
    saved = []
    mapview.bind_geometry(
        lambda key, conv="": None,
        lambda key, **kw: saved.append(kw) or True,
    )
    monkeypatch.setattr(mapview, "MAX_GEOMETRY_BYTES", 10)
    monkeypatch.setattr(mapview._geo, "transit_path_available", lambda: True)
    monkeypatch.setattr(
        mapview._geo, "transit_path", lambda *a, **k: (_transit_payload(), None)
    )

    out = mapview.transit_path(ORIGIN, DEST)

    assert out["ok"] is True
    assert out["legs"], "画图用的腿还在"
    assert saved == []


def test_legacy_transit_geometry_is_refetched(monkeypatch):
    """P3 之前落库的公交几何没有 ``options``：当 miss 重取，不能拿旧结构糊过去。

    缓存是**永久**的（成功不设过期），不主动判结构的话，用户永远看不到多方案
    —— 除非手动清库。判结构而不是判时间，是因为"哪一代结构"是确定的。
    """
    calls = []
    legacy = {
        "ok": True, "mode": "transit",
        "legs": [{"kind": "walk",
                  "points": [{"lat": 30.6598, "lng": 104.0633},
                             {"lat": 30.6574, "lng": 104.0657}]}],
    }
    mapview.bind_geometry(lambda key, conv="": legacy, lambda key, **kw: True)
    monkeypatch.setattr(mapview._geo, "transit_path_available", lambda: True)

    def fake(*a, **k):
        calls.append(1)
        return _transit_options_payload(), None

    monkeypatch.setattr(mapview._geo, "transit_path", fake)

    out = mapview.transit_path(ORIGIN, DEST)

    assert len(calls) == 1, "老结构必须重取"
    assert out["options"], "重取之后要带回多方案"
    assert out.get("persisted") is not True, "这一轮是新取的，不是库里的"


def test_geometry_with_options_but_no_step_is_refetched(monkeypatch):
    """``step`` 是 P3 加的：腿没有它，底栏步号与图上对不上，同样算老结构。"""
    old = {
        "ok": True, "mode": "transit",
        "legs": [{"kind": "walk",
                  "points": [{"lat": 30.6598, "lng": 104.0633},
                             {"lat": 30.6574, "lng": 104.0657}]}],
        "options": [{"variant": 0, "legs": [{"kind": "walk",
                                             "points": [{"lat": 30.6598, "lng": 104.0633},
                                                        {"lat": 30.6574, "lng": 104.0657}]}]}],
    }
    assert mapview._legacy_geometry(old) is True

    fresh = {"ok": True, "mode": "transit",
             "legs": [{"kind": "walk", "step": 0,
                       "points": [{"lat": 30.6598, "lng": 104.0633},
                                  {"lat": 30.6574, "lng": 104.0657}]}],
             "options": [{"variant": 0, "legs": [{"kind": "walk", "step": 0,
                                                  "points": [{"lat": 30.6, "lng": 104.0},
                                                             {"lat": 30.7, "lng": 104.1}]}]}]}
    assert mapview._legacy_geometry(fresh) is False


def test_legacy_transit_geometry_is_refetched(monkeypatch):
    """P3 之前落库的公交几何没有 ``options``：当 miss 重取，不能拿旧结构糊过去。

    缓存是**永久**的（成功不设过期），不主动判结构的话，用户永远看不到多方案
    —— 除非手动清库。判结构而不是判时间，是因为"哪一代结构"是确定的。
    """
    calls = []
    legacy = {
        "ok": True, "mode": "transit",
        "legs": [{"kind": "walk",
                  "points": [{"lat": 30.6598, "lng": 104.0633},
                             {"lat": 30.6574, "lng": 104.0657}]}],
    }
    mapview.bind_geometry(lambda key, conv="": legacy, lambda key, **kw: True)
    monkeypatch.setattr(mapview._geo, "transit_path_available", lambda: True)

    def fake(*a, **k):
        calls.append(1)
        return _transit_options_payload(), None

    monkeypatch.setattr(mapview._geo, "transit_path", fake)

    out = mapview.transit_path(ORIGIN, DEST)

    assert len(calls) == 1, "老结构必须重取"
    assert out["options"], "重取之后要带回多方案"
    assert out.get("persisted") is not True, "这一轮是新取的，不是库里的"


def test_geometry_with_options_but_no_step_is_refetched(monkeypatch):
    """``step`` 是 P3 加的：腿没有它，底栏步号与图上对不上，同样算老结构。"""
    old = {
        "ok": True, "mode": "transit",
        "legs": [{"kind": "walk",
                  "points": [{"lat": 30.6598, "lng": 104.0633},
                             {"lat": 30.6574, "lng": 104.0657}]}],
        "options": [{"variant": 0, "legs": [{"kind": "walk",
                                             "points": [{"lat": 30.6598, "lng": 104.0633},
                                                        {"lat": 30.6574, "lng": 104.0657}]}]}],
    }
    assert mapview._legacy_geometry(old) is True

    fresh = {"ok": True, "mode": "transit",
             "legs": [{"kind": "walk", "step": 0,
                       "points": [{"lat": 30.6598, "lng": 104.0633},
                                  {"lat": 30.6574, "lng": 104.0657}]}],
             "options": [{"variant": 0, "legs": [{"kind": "walk", "step": 0,
                                                  "points": [{"lat": 30.6, "lng": 104.0},
                                                             {"lat": 30.7, "lng": 104.1}]}]}]}
    assert mapview._legacy_geometry(fresh) is False


def test_clean_leg_keeps_the_stable_step_number():
    """清洗层是白名单复制字段：漏一个 ``step``，前端"第几步"就永远对不上。

    2026-11-29 实测踩过：``_transit_legs`` 加了 step，``_clean_leg`` 没抄过去，
    接口返回的每条腿 ``step`` 都是 ``None`` —— 前端只能退回按数组下标猜。
    """
    leg = mapview._clean_leg({
        "kind": "walk", "step": 3,
        "points": [{"lat": 30.6, "lng": 104.0}, {"lat": 30.7, "lng": 104.1}],
    })
    assert leg["step"] == 3

    # 非整数一律不收：宁可没有，也不要 "3" 这种让 indexOf 失配的值
    bad = mapview._clean_leg({
        "kind": "walk", "step": "3",
        "points": [{"lat": 30.6, "lng": 104.0}, {"lat": 30.7, "lng": 104.1}],
    })
    assert "step" not in bad


def test_clean_leg_keeps_the_stable_step_number():
    """清洗层是白名单复制字段：漏一个 ``step``，前端"第几步"就永远对不上。

    2026-11-29 实测踩过：``_transit_legs`` 加了 step，``_clean_leg`` 没抄过去，
    接口返回的每条腿 ``step`` 都是 ``None`` —— 前端只能退回按数组下标猜。
    """
    leg = mapview._clean_leg({
        "kind": "walk", "step": 3,
        "points": [{"lat": 30.6, "lng": 104.0}, {"lat": 30.7, "lng": 104.1}],
    })
    assert leg["step"] == 3

    # 非整数一律不收：宁可没有，也不要 "3" 这种让 indexOf 失配的值
    bad = mapview._clean_leg({
        "kind": "walk", "step": "3",
        "points": [{"lat": 30.6, "lng": 104.0}, {"lat": 30.7, "lng": 104.1}],
    })
    assert "step" not in bad
