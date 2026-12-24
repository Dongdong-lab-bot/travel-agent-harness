"""``/api/intercity`` 的服务层：缓存口径、失败分类、几何清洗。

**不联网**：``intercity.build_trip`` 整个换掉。真实链路（12306 + 接驳）
在 ``.tmp-pytest`` 的验收脚本与真机截图里跑。
"""

from __future__ import annotations

import pytest

from agent_harness.tools import intercity
from app import intercity as app_intercity

ORIGIN = "22.537500,113.973300"
DEST = "39.916300,116.397200"


@pytest.fixture(autouse=True)
def _clean_cache():
    app_intercity.reset_cache()
    yield
    app_intercity.reset_cache()


def _trip(legs=None):
    return {
        "ok": True,
        "mode": "rail",
        "from": {"name": "起点", "location": {"lat": 22.5375, "lng": 113.9733}, "city": "深圳"},
        "to": {"name": "终点", "location": {"lat": 39.9163, "lng": 116.3972}, "city": "北京"},
        "distance_meters": 1943000,
        "duration_minutes": 480,
        "option": {"code": "G79", "depart": "08:00", "arrive": "16:08",
                   "from_station": "深圳北站", "to_station": "北京西站", "estimated": False},
        "timing": {"must_leave_by": "06:30", "feasible": True},
        "legs": legs if legs is not None else [
            {"kind": "walk", "points": [{"lat": 22.5375, "lng": 113.9733},
                                        {"lat": 22.54, "lng": 113.98}]},
            {"kind": "ride", "vehicle": "rail", "line": "G79",
             "points": [{"lat": 22.615, "lng": 114.035}, {"lat": 39.8949, "lng": 116.3212}],
             "from_stop": {"name": "深圳北站", "lat": 22.615, "lng": 114.035},
             "to_stop": {"name": "北京西站", "lat": 39.8949, "lng": 116.3212}},
            {"kind": "walk", "points": [{"lat": 39.8949, "lng": 116.3212},
                                        {"lat": 39.9163, "lng": 116.3972}]},
        ],
    }


def test_returns_the_legs_and_the_ticket(monkeypatch):
    monkeypatch.setattr(app_intercity.intercity, "build_trip", lambda *a, **k: _trip())
    out = app_intercity.intercity_path(ORIGIN, DEST, "rail", "2026-11-22")

    assert out["ok"] is True
    assert out["mode"] == "rail"
    assert len(out["legs"]) == 3
    assert out["option"]["code"] == "G79"
    assert out["timing"]["must_leave_by"] == "06:30"
    assert out["cached"] is False


def test_rejects_swapped_coordinates():
    """经纬度写反（104,30）是常见错，必须当场拦下而不是画到海里。"""
    out = app_intercity.intercity_path("113.9733,22.5375", DEST)
    assert out["ok"] is False
    assert out["reason"] == "bad_coords"


def test_rail_error_keeps_its_reason(monkeypatch):
    def boom(*a, **k):
        raise intercity.RailError("no_service", "这天没有直达车")
    monkeypatch.setattr(app_intercity.intercity, "build_trip", boom)

    out = app_intercity.intercity_path(ORIGIN, DEST)
    assert out["ok"] is False
    assert out["reason"] == "no_service"
    assert "没有直达车" in out["error"]


def test_unexpected_exception_becomes_network_error(monkeypatch):
    def boom(*a, **k):
        raise TimeoutError("connection reset")
    monkeypatch.setattr(app_intercity.intercity, "build_trip", boom)

    out = app_intercity.intercity_path(ORIGIN, DEST)
    assert out["ok"] is False
    assert out["reason"] == "network_error"


def test_bad_points_are_dropped_not_kept(monkeypatch):
    """越界点逐点剔除；一个合法点都不剩的段整段不要。"""
    legs = [
        {"kind": "walk", "points": [{"lat": 22.5375, "lng": 113.9733},
                                    {"lat": 999, "lng": 113.98},
                                    {"lat": 22.54, "lng": 113.98}]},
        {"kind": "ride", "vehicle": "rail",
         "points": [{"lat": 22.615, "lng": 114.035}]},          # 只剩一个点 -> 丢掉
    ]
    monkeypatch.setattr(app_intercity.intercity, "build_trip", lambda *a, **k: _trip(legs))

    out = app_intercity.intercity_path(ORIGIN, DEST)
    assert out["ok"] is True
    assert len(out["legs"]) == 1
    assert len(out["legs"][0]["points"]) == 2


def test_no_usable_geometry_is_reported_not_drawn(monkeypatch):
    legs = [{"kind": "walk", "points": [{"lat": 999, "lng": 999}]}]
    monkeypatch.setattr(app_intercity.intercity, "build_trip", lambda *a, **k: _trip(legs))

    out = app_intercity.intercity_path(ORIGIN, DEST)
    assert out["ok"] is False
    assert out["reason"] == "no_geometry"


def test_success_is_cached_forever(monkeypatch):
    calls = []

    def build(*a, **k):
        calls.append(1)
        return _trip()
    monkeypatch.setattr(app_intercity.intercity, "build_trip", build)

    first = app_intercity.intercity_path(ORIGIN, DEST, "rail", "2026-11-22")
    second = app_intercity.intercity_path(ORIGIN, DEST, "rail", "2026-11-22")

    assert first["cached"] is False
    assert second["cached"] is True
    assert len(calls) == 1
    # 车次有日期维度：换一天不能命中同一条缓存
    app_intercity.intercity_path(ORIGIN, DEST, "rail", "2026-11-23")
    assert len(calls) == 2


def test_chosen_train_and_depart_time_are_forwarded_and_cached_separately(monkeypatch):
    """地图侧按产物里的 option 锁定车次：中转行程不能用重新挑的早班车。"""
    seen = []

    def build(*a, **k):
        seen.append(k)
        return _trip()

    monkeypatch.setattr(app_intercity.intercity, "build_trip", build)
    app_intercity.intercity_path(ORIGIN, DEST, "rail", "2026-11-22", train="G8790", depart_after="12:38")
    assert seen[-1]["prefer_code"] == "G8790"
    assert seen[-1]["depart_after"] == 12 * 60 + 38

    # 另一趟车不能命中上一趟的缓存（否则图上仍是旧班次）
    app_intercity.intercity_path(ORIGIN, DEST, "rail", "2026-11-22", train="C5874", depart_after="11:30")
    assert len(seen) == 2
    assert seen[-1]["prefer_code"] == "C5874"


def test_failure_is_retried_once_the_ttl_passes(monkeypatch):
    """12306 限流是暂时的：失败结论只钉 60 秒，之后要能重新问。

    这里用 ``FAIL_TTL = -1`` 表示"已经过期"，不靠 ``time.time()`` 推进 ——
    Windows 上 ``time.time()`` 的粒度约 15 ms，插入后立刻读会算出 0.0 秒差，
    ``> 0`` 不成立，测试会假绿/假红。
    """
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise intercity.RailError("network_error", "连不上")
    monkeypatch.setattr(app_intercity.intercity, "build_trip", boom)

    app_intercity.intercity_path(ORIGIN, DEST)
    app_intercity.intercity_path(ORIGIN, DEST)
    assert len(calls) == 1, "60 秒内的重复请求不该再打一次 12306"

    monkeypatch.setattr(app_intercity, "FAIL_TTL", -1)
    again = app_intercity.intercity_path(ORIGIN, DEST)
    assert again["cached"] is False
    assert len(calls) == 2


def test_mode_is_normalised_to_rail_or_flight(monkeypatch):
    seen = {}

    def build(origin, destination, *, mode="auto", **kwargs):
        seen["mode"] = mode
        return _trip()
    monkeypatch.setattr(app_intercity.intercity, "build_trip", build)

    app_intercity.intercity_path(ORIGIN, DEST, "Flight", "")
    assert seen["mode"] == "flight"

    app_intercity.reset_cache()
    app_intercity.intercity_path(ORIGIN, DEST, "tesla", "")
    assert seen["mode"] == "rail"


def test_hit_does_not_mutate_the_cached_copy(monkeypatch):
    """调用方拿到的是副本：改一次返回值不能把缓存里的 legs 改坏。"""
    monkeypatch.setattr(app_intercity.intercity, "build_trip", lambda *a, **k: _trip())

    first = app_intercity.intercity_path(ORIGIN, DEST)
    first["legs"].clear()
    second = app_intercity.intercity_path(ORIGIN, DEST)
    assert len(second["legs"]) == 3
