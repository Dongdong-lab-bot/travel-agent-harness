"""高德 Web 服务（备用地图源）的离线测试。

**全程不联网、不需要 Key**：``get_key`` 与 ``build_session`` 都被换成假的。

这里守的是四个"**不报错但会给出错数字**"的坑（每一个都值得一条断言）：

1. **经纬顺序**：高德是 ``经度,纬度``，腾讯是 ``纬度,经度``。写反了接口照样返回，
   只是路线从成都开到了海里。夹具一律用 ``30.669 / 104.063`` 这种**不对称**值 ——
   用 ``0,0`` 或 ``31,121`` 那种近似对称的数，写反了也抓不住。
2. **耗时单位**：高德 ``duration`` 是**秒**，腾讯是分钟。``2644`` 不换算会被讲成
   "2644 分钟"。所以测试值取 ``2644``（不是 60 的整数倍、远大于 3600）。
3. **空字段是 ``[]``**：``str([])`` 会变成字面量 ``"[]"`` 进模型上下文。
4. **成功要两个条件**：``status == "1"`` **且** ``infocode == "10000"``。
"""

from __future__ import annotations

import json

import pytest

from agent_harness.tools import _amap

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

    def get(self, url: str, params: dict | None = None, timeout=None):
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
    """默认给一个假 Key；测"没 Key"的用例自己关掉。"""
    monkeypatch.setattr(_amap, "get_key", lambda: "fake-key")
    _amap.reset_quota_state()
    yield
    _amap.reset_quota_state()


def _patch(monkeypatch, routes: list[tuple[str, object]]) -> FakeSession:
    session = FakeSession(routes)
    monkeypatch.setattr(_amap, "build_session", lambda: session)
    return session


#: 高德的 ``location`` 是 ``经度,纬度``：经度 104.0632、纬度 30.6691。
GEOCODE_OK = {
    "status": "1",
    "info": "OK",
    "infocode": "10000",
    "count": "1",
    "geocodes": [
        {
            "formatted_address": "四川省成都市青羊区宽窄巷子",
            "province": "四川省",
            "city": "成都市",
            "district": "青羊区",
            "location": "104.0632,30.6691",
        }
    ],
}

PLACE_OK = {
    "status": "1",
    "info": "OK",
    "infocode": "10000",
    "count": "2",
    "pois": [
        {
            "name": "成都春熙路亚朵酒店",
            "address": "春熙路 12 号",
            "location": "104.0812,30.6523",
            "tel": "028-88886666",
            "type": "住宿服务;宾馆酒店",
            "adname": "锦江区",
        },
        {
            "name": "没有坐标的酒店",
            "address": [],
            "location": [],
            "tel": [],
            "type": [],
            "adname": [],
        },
    ],
}

DRIVING_OK = {
    "status": "1",
    "info": "OK",
    "infocode": "10000",
    "count": "1",
    "route": {
        "origin": "104.063,30.669",
        "destination": "104.081,30.652",
        "paths": [{"distance": "27558", "duration": "2644"}],
    },
}


# ----------------------------------------------------------------------
# geocode：经纬顺序 + 空结果
# ----------------------------------------------------------------------


def test_geocode_location_is_lng_lat(monkeypatch):
    _patch(monkeypatch, [("geocode/geo", GEOCODE_OK)])
    payload, error = _amap.geocode("成都宽窄巷子")
    assert error is None and payload is not None
    assert payload["status"] == 0
    location = payload["result"]["location"]
    # 写反了这里就是 lat=104.0632（超过 90，肉眼可见但接口不会报错）
    assert location["lat"] == pytest.approx(30.6691)
    assert location["lng"] == pytest.approx(104.0632)


def test_geocode_is_marked_as_amap(monkeypatch):
    _patch(monkeypatch, [("geocode/geo", GEOCODE_OK)])
    payload, _ = _amap.geocode("成都宽窄巷子")
    assert payload is not None and payload["_provider"] == "amap"


def test_geocode_keeps_title_and_address(monkeypatch):
    _patch(monkeypatch, [("geocode/geo", GEOCODE_OK)])
    payload, _ = _amap.geocode("宽窄巷子")
    assert payload["result"]["title"] == "四川省成都市青羊区宽窄巷子"
    assert payload["result"]["address"] == "四川省成都市青羊区宽窄巷子"
    assert payload["result"]["ad_info"]["district"] == "青羊区"


def test_geocode_empty_result_is_success_not_error(monkeypatch):
    """高德查不到是 ``status: 1`` + 空数组 —— 这是"成功但没结果"，不是错误。"""
    _patch(monkeypatch, [("geocode/geo", {"status": "1", "infocode": "10000", "count": "0", "geocodes": []})])
    payload, error = _amap.geocode("不存在的地方")
    assert error is None and payload is not None
    assert payload["status"] == 0
    assert "location" not in payload["result"]


# ----------------------------------------------------------------------
# 额度：10003 熔断，10004 不熔断
# ----------------------------------------------------------------------


def test_daily_limit_trips_breaker(monkeypatch):
    session = _patch(monkeypatch, [("geocode/geo", {"status": "0", "info": "DAILY_QUERY_OVER_LIMIT", "infocode": "10003"})])
    payload, error = _amap.geocode("成都")
    assert error is None and payload is not None
    assert payload["status"] == 10003
    assert "10003" in payload["message"]

    payload2, error2 = _amap.geocode("重庆")
    assert payload2 is None and error2 is not None
    assert "exhausted" in error2
    assert len(session.calls) == 1, "熔断后不许再发请求"


def test_per_minute_limit_does_not_trip_breaker(monkeypatch):
    session = _patch(
        monkeypatch,
        [("geocode/geo", {"status": "0", "info": "ACCESS_TOO_FREQUENT", "infocode": "10004"})],
    )
    _amap.geocode("成都")
    _amap.geocode("重庆")
    assert len(session.calls) == 2, "10004 下一分钟就恢复，不该熔断一整天"


def test_breaker_expires_next_day(monkeypatch):
    session = _patch(monkeypatch, [("geocode/geo", {"status": "0", "info": "DAILY_QUERY_OVER_LIMIT", "infocode": "10003"})])
    _amap.geocode("成都")
    monkeypatch.setattr(_amap, "_today", lambda: "2099-01-01")
    _amap.geocode("成都")
    assert len(session.calls) == 2, "换了一天就应该重新允许尝试"


# ----------------------------------------------------------------------
# route：秒 -> 分钟、经纬换序、公交不兜底
# ----------------------------------------------------------------------


def test_route_duration_seconds_to_minutes(monkeypatch):
    _patch(monkeypatch, [("direction/driving", DRIVING_OK)])
    payload, error = _amap.route("driving", "30.669,104.063", "30.652,104.081")
    assert error is None and payload is not None
    legs = payload["result"]["routes"][0]
    assert legs["distance"] == 27558
    assert legs["duration"] == 44, "2644 秒必须变 44 分钟，不是 2644"


def test_route_duration_never_rounds_to_zero(monkeypatch):
    _patch(
        monkeypatch,
        [("direction/walking", {"status": "1", "infocode": "10000", "route": {"paths": [{"distance": "18", "duration": "20"}]}})],
    )
    payload, _ = _amap.route("walking", "30.669,104.063", "30.6691,104.0632")
    assert payload["result"]["routes"][0]["duration"] == 1, "20 秒不该被写成 0 分钟"


def test_route_sends_longitude_first(monkeypatch):
    session = _patch(monkeypatch, [("direction/driving", DRIVING_OK)])
    _amap.route("driving", "30.669,104.063", "30.652,104.081")
    params = session.calls[0]["params"]
    # 内部口径是"纬度,经度"，发给高德必须换成"经度,纬度"
    assert params["origin"] == "104.063000,30.669000"
    assert params["destination"] == "104.081000,30.652000"


def test_transit_is_not_supported(monkeypatch):
    session = _patch(monkeypatch, [])
    payload, error = _amap.route("transit", "30.669,104.063", "30.652,104.081")
    assert payload is None and error is not None
    assert "transit" in error
    assert session.calls == [], "公交要城市编码，我们没有 —— 不许瞎试"


def test_unknown_mode_is_rejected(monkeypatch):
    session = _patch(monkeypatch, [])
    payload, error = _amap.route("flying", "30.669,104.063", "30.652,104.081")
    assert payload is None and error is not None
    assert session.calls == []


def test_route_with_bad_coordinates_does_not_send(monkeypatch):
    session = _patch(monkeypatch, [])
    payload, error = _amap.route("driving", "宽窄巷子", "春熙路")
    assert payload is None and error is not None
    assert session.calls == []


# ----------------------------------------------------------------------
# poi：字段归一 + boundary 解析 + 空字段
# ----------------------------------------------------------------------


def test_poi_location_is_lng_lat(monkeypatch):
    _patch(monkeypatch, [("place/text", PLACE_OK)])
    payload, error = _amap.poi_search("酒店", "region(成都,0)")
    assert error is None and payload is not None
    first = payload["data"][0]
    assert first["title"] == "成都春熙路亚朵酒店"
    assert first["category"] == "住宿服务;宾馆酒店"
    assert first["tel"] == "028-88886666"
    assert first["ad_info"]["district"] == "锦江区"
    assert first["location"]["lat"] == pytest.approx(30.6523)
    assert first["location"]["lng"] == pytest.approx(104.0812)


def test_poi_empty_list_fields_become_empty_string(monkeypatch):
    """高德用 ``[]`` 表示空字段；``str([])`` 会变成字面量 "[]" 塞进模型上下文。"""
    _patch(monkeypatch, [("place/text", PLACE_OK)])
    payload, _ = _amap.poi_search("酒店", "region(成都,0)")
    second = payload["data"][1]
    assert second["address"] == ""
    assert second["category"] == ""
    assert "tel" not in second  # 空电话干脆不给这个键
    dumped = json.dumps(payload, ensure_ascii=False)
    assert '"[]"' not in dumped


def test_boundary_region_parsed_to_city(monkeypatch):
    session = _patch(monkeypatch, [("place/text", PLACE_OK)])
    _amap.poi_search("春熙路酒店", "region(成都,0)")
    params = session.calls[0]["params"]
    assert params["city"] == "成都"
    assert params["citylimit"] == "true"
    assert params["keywords"] == "春熙路酒店"


def test_boundary_clamps_offset(monkeypatch):
    session = _patch(monkeypatch, [("place/text", PLACE_OK)])
    _amap.poi_search("酒店", "region(成都,0)", page_size=50)
    assert session.calls[0]["params"]["offset"] == _amap.MAX_OFFSET


def test_unknown_boundary_is_error_without_request(monkeypatch):
    """认不出城市就报错 —— **绝不退化成全国搜索**（会返回别的城市的酒店）。"""
    session = _patch(monkeypatch, [])
    payload, error = _amap.poi_search("酒店", "circle(30,104,5000)")
    assert payload is None and error is not None
    assert "boundary" in error
    assert session.calls == []


def test_poi_empty_result_is_success(monkeypatch):
    _patch(monkeypatch, [("place/text", {"status": "1", "infocode": "10000", "count": "0", "pois": []})])
    payload, error = _amap.poi_search("酒店", "region(成都,0)")
    assert error is None and payload is not None
    assert payload["status"] == 0 and payload["data"] == []


# ----------------------------------------------------------------------
# 其它：没 Key / 网络失败 / check_status
# ----------------------------------------------------------------------


def test_no_key_returns_error(monkeypatch):
    monkeypatch.setattr(_amap, "get_key", lambda: "")
    session = _patch(monkeypatch, [])
    payload, error = _amap.geocode("成都")
    assert payload is None and error == "no AMAP_KEY configured"
    assert session.calls == []


def test_network_error_is_normalized(monkeypatch):
    _patch(monkeypatch, [("geocode/geo", TimeoutError("slow"))])
    payload, error = _amap.geocode("成都")
    assert payload is None and "TimeoutError" in str(error)


def test_http_error_is_normalized(monkeypatch):
    _patch(monkeypatch, [("geocode/geo", FakeResponse({}, status_code=502))])
    payload, error = _amap.geocode("成都")
    assert payload is None and error == "HTTP 502"


def test_check_status_reads_normalized_payload():
    assert _amap.check_status({"status": 0, "_provider": "amap"}) == ("", "")
    message, hint = _amap.check_status({"status": 10009, "message": "infocode=10009"})
    assert "status=10009" in message
    assert "Web服务" in hint


def test_check_status_missing_status_is_not_success():
    message, _hint = _amap.check_status({"info": "OK"})
    assert message, "没有状态码不能当成功"


def test_status_string_0_is_failure(monkeypatch):
    """``status`` 是字符串，``"0"`` 也是真值 —— 不能用真值判断成功。"""
    _patch(monkeypatch, [("geocode/geo", {"status": "0", "infocode": "10000", "geocodes": []})])
    payload, _error = _amap.geocode("成都")
    assert payload is not None
    assert payload["status"] != 0, "status=0 且 infocode=10000 不是合法成功"
