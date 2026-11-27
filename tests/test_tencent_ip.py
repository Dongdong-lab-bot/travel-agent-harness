"""腾讯 IP 定位的离线用例。

## 为什么需要它

网页定位依赖浏览器的定位服务（Chrome 走 Google、Firefox 走 Mozilla）。
2026-11-27 实测：**权限 granted，但 9 秒超时（error code 3）**，两个域名都
``http=000`` 不可达 —— 国内网络里这条路整个是断的。腾讯的 IP 定位走服务端出口，
实测可用（``183.11.219.56`` -> 深圳市坪山区），因此它成了"自动定位"唯一的兜底。

## 四条约定

1. **不传 ip 也能用**：不带 ``ip`` 参数时腾讯按"请求来源 IP"定位，本机开发正是靠这条；
2. 成功时坐标必须是 float（腾讯偶尔给字符串，``isinstance(x, float)`` 会漏判）；
3. ``status != 0`` 要带上 ``hint``，让上层能说清是"没授权"还是"额度用完"；
4. 网络错误与"没有坐标"都要返回 ``ok=False``，**绝不抛异常** —— 定位失败不该让页面挂掉。

**全程不联网**：``get_json`` 换成假实现，Key 池换成假 Key。
"""

from __future__ import annotations

from typing import Any

import pytest

from agent_harness.tools import _tencent


@pytest.fixture(autouse=True)
def _fake_key(monkeypatch):
    """假 Key + 清熔断表（熔断是进程内状态，会串到下一条用例）。"""
    monkeypatch.setattr(_tencent, "get_map_keys", lambda: [(1, "FAKE-TENCENT-KEY")])
    monkeypatch.setattr(_tencent, "build_session", lambda: object())
    _tencent.reset_quota_state()
    yield
    _tencent.reset_quota_state()


def _stub(monkeypatch, payload: Any, error: str | None = None) -> list[dict]:
    calls: list[dict] = []

    def fake_get_json(session, url, params):
        calls.append({"url": url, "params": dict(params)})
        return payload, error

    monkeypatch.setattr(_tencent, "get_json", fake_get_json)
    return calls


def _payload(lat: Any = 22.69084, lng: Any = 114.34632) -> dict:
    return {
        "status": 0,
        "message": "Success",
        "result": {
            "ip": "183.11.219.56",
            "location": {"lat": lat, "lng": lng},
            "ad_info": {
                "nation": "中国",
                "province": "广东省",
                "city": "深圳市",
                "district": "坪山区",
                "adcode": 440310,
            },
        },
    }


def test_parses_city_and_point(monkeypatch):
    """城市、区县、坐标都要落到扁平字段上 —— 前端只认这几个键。"""
    _stub(monkeypatch, _payload())

    out = _tencent.ip_location()

    assert out["ok"] is True
    assert out["city"] == "深圳市"
    assert out["district"] == "坪山区"
    assert out["adcode"] == "440310"
    assert out["lat"] == pytest.approx(22.69084)
    assert out["lng"] == pytest.approx(114.34632)


def test_omits_ip_param_when_unknown(monkeypatch):
    """不传 ip 时不带该参数：腾讯按"请求来源 IP"定位，本机开发靠的就是这条。"""
    calls = _stub(monkeypatch, _payload())

    _tencent.ip_location()

    assert "ip" not in calls[0]["params"]
    assert calls[0]["url"].endswith("/ws/location/v1/ip")


def test_passes_ip_when_given(monkeypatch):
    calls = _stub(monkeypatch, _payload())

    _tencent.ip_location("1.2.4.8")

    assert calls[0]["params"]["ip"] == "1.2.4.8"


def test_string_coordinates_are_coerced(monkeypatch):
    """腾讯偶尔把坐标给成字符串；不转成数字前端会算出 NaN 的经纬度。"""
    _stub(monkeypatch, _payload(lat="22.5", lng="114.0"))

    out = _tencent.ip_location()

    assert isinstance(out["lat"], float) and isinstance(out["lng"], float)


def test_status_error_carries_hint(monkeypatch):
    """``113`` 是"该功能未被授权"，hint 必须带上 —— 否则只剩一个数字。"""
    _stub(monkeypatch, {"status": 113, "message": "此功能未被授权"})

    out = _tencent.ip_location()

    assert out["ok"] is False
    assert out["reason"] == "status"
    assert "113" in out["error"]
    assert out["hint"]


def test_network_error_is_not_an_exception(monkeypatch):
    _stub(monkeypatch, None, error="connection reset")

    out = _tencent.ip_location()

    assert out["ok"] is False
    assert out["reason"] == "network_error"
    assert "connection reset" in out["error"]


def test_missing_point_is_reported(monkeypatch):
    """有 city 没坐标也算失败：只给城市名无法把地图移过去。"""
    payload = _payload()
    payload["result"]["location"] = {}
    _stub(monkeypatch, payload)

    out = _tencent.ip_location()

    assert out["ok"] is False
    assert out["reason"] == "no_point"
