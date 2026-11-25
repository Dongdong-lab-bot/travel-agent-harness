"""地图门面切换判据（当前生产：百度 -> 腾讯 -> 高德）的离线测试。

这里守的是**切换判据**，不是某个 provider 的字段映射（那在 ``test_amap.py`` / ``test_baidu.py``）。

为什么要单独一个文件：切换逻辑里每一条分支都是"**出错也不报错**"的类型 ——
本该切却不切，用户拿到一个错误；不该切却切了，配错的 Key 被兜底悄悄掩盖，
从此再没人修。两种都不会抛异常，只能靠断言。

判据表（与 ``_geo`` 的模块文档一致）：

| 腾讯情况 | 切高德 | outcome |
|---|---|---|
| 没 Key / 已熔断 | 是（不发请求） | no_key / breaker_open |
| 网络失败 / 结构异常 | 是 | network_error / unexpected_response |
| 121 额度 | 是 + 熔断 | quota_exhausted |
| 347 无匹配（geocode / poi） | 是 | no_result |
| 110/113/190 等配置问题 | **是**（必须留痕） | config_error |
| 120 每秒限流 | **否** | rate_limited |
| 300/348 参数错误 | **否** | rejected |
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from agent_harness import mock_hotel
from agent_harness.tools import _amap, _geo, _tencent
from agent_harness.tools import hotel as hotel_tools
from agent_harness.tools import map as map_tools
from agent_harness.tools import stay as stay_tools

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
    def __init__(self, name: str, routes: list[tuple[str, object]]):
        self.name = name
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
        raise AssertionError(f"[{self.name}] 未预置该 url 的响应: {url}")


TEN_GEOCODE_OK = {
    "status": 0,
    "result": {"title": "宽窄巷子", "address": "青羊区", "location": {"lat": 30.6691, "lng": 104.0632}},
}
TEN_DRIVING_OK = {
    "status": 0,
    "result": {"routes": [{"distance": 12800, "duration": 45}]},
}
TEN_PLACE_OK = {
    "status": 0,
    "data": [{"title": "腾讯酒店", "address": "某路 1 号", "location": {"lat": 30.65, "lng": 104.08}}],
}

AMAP_GEOCODE_OK = {
    "status": "1",
    "infocode": "10000",
    "geocodes": [{"formatted_address": "成都宽窄巷子", "location": "104.0632,30.6691"}],
}
AMAP_PLACE_OK = {
    "status": "1",
    "infocode": "10000",
    "count": "1",
    "pois": [{"name": "高德酒店", "address": "另一路 2 号", "location": "104.0812,30.6523", "type": "宾馆酒店"}],
}
AMAP_DRIVING_OK = {
    "status": "1",
    "infocode": "10000",
    "route": {"paths": [{"distance": "27558", "duration": "2644"}]},
}


def _tencent_fail(status: int, message: str = "") -> dict:
    return {"status": status, "message": message}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """两家都给假 Key，并清空两边熔断表（跨用例串状态会制造偶发红）。

    **还要把 ``PROVIDERS`` 显式钉成两家**：生产是三家（百度 -> 腾讯 -> 高德，见
    ``_geo`` 模块 docstring），而这个文件测的是**腾讯与高德之间**那段切换 ——
    钉成两家是为了让每条用例的 ``attempts`` 只有它自己关心的那两家，
    不掺百度的 ``no_key``（本文件没给百度配假 Key）。这段机制在生产里真的会跑，
    它是"百度也断了"之后的第二段兜底。
    """
    monkeypatch.setattr(_geo, "PROVIDERS", ("tencent", "amap"))
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "fake-tencent")
    monkeypatch.setattr(_amap, "get_key", lambda: "fake-amap")
    _tencent.reset_quota_state()
    _amap.reset_quota_state()
    yield
    _tencent.reset_quota_state()
    _amap.reset_quota_state()


def _wire(
    monkeypatch,
    tencent_routes: list[tuple[str, object]],
    amap_routes: list[tuple[str, object]],
) -> tuple[FakeSession, FakeSession]:
    tencent = FakeSession("tencent", tencent_routes)
    amap = FakeSession("amap", amap_routes)
    monkeypatch.setattr(_tencent, "build_session", lambda: tencent)
    monkeypatch.setattr(_amap, "build_session", lambda: amap)
    return tencent, amap


# ----------------------------------------------------------------------
# 正常路径
# ----------------------------------------------------------------------


def test_tencent_success_never_calls_amap(monkeypatch):
    tencent, amap = _wire(monkeypatch, [("geocoder/v1", TEN_GEOCODE_OK)], [])
    payload, error = _geo.geocode("成都宽窄巷子")
    assert error is None and payload is not None
    assert payload["_provider"] == "tencent"
    assert amap.calls == [], "主源成功却打了备用源 = 白烧一份额度"
    assert _geo.source_name(payload) == "tencent_lbs"
    assert _geo.source_extra(payload) == {}


def test_tencent_payload_status_is_not_rewritten(monkeypatch):
    """腾讯的 ``status`` 原样保留 —— 有老断言按字符串 ``"121"`` 判它。"""
    _wire(
        monkeypatch,
        [("place/v1/search", {"status": "121", "message": "limit"})],
        [("place/text", {"status": "0", "info": "DAILY_QUERY_OVER_LIMIT", "infocode": "10003"})],
    )
    payload, _error = _geo.poi_search("酒店", "region(成都,0)")
    assert payload is not None and payload["status"] == "121"


# ----------------------------------------------------------------------
# 121：切 + 留痕 + 熔断
# ----------------------------------------------------------------------


def test_quota_exhausted_switches_and_is_labelled(monkeypatch):
    tencent, amap = _wire(
        monkeypatch,
        [("place/v1/search", _tencent_fail(121, "每日调用量已达上限"))],
        [("place/text", AMAP_PLACE_OK)],
    )
    payload, error = _geo.poi_search("酒店", "region(成都,0)")
    assert error is None and payload is not None
    assert payload["_provider"] == "amap"
    assert len(amap.calls) == 1
    assert _geo.source_name(payload) == "amap_lbs"

    note = _geo.source_extra(payload)["source_note"]
    assert "腾讯" in note and "121" in note, "兜底必须是可见的，不能静默"
    assert payload["_attempts"][0]["outcome"] == "quota_exhausted"


def test_breaker_skips_tencent_on_the_next_call(monkeypatch):
    tencent, amap = _wire(
        monkeypatch,
        [("place/v1/search", _tencent_fail(121, "每日调用量已达上限"))],
        [("place/text", AMAP_PLACE_OK)],
    )
    _geo.poi_search("酒店", "region(成都,0)")
    assert len(tencent.calls) == 1

    payload, _error = _geo.poi_search("酒店", "region(重庆,0)")
    assert payload is not None and payload["_provider"] == "amap"
    assert len(tencent.calls) == 1, "熔断后不许再打腾讯（省一次超时）"
    assert payload["_attempts"][0]["outcome"] == "breaker_open"


def test_breakers_are_per_provider(monkeypatch):
    """腾讯熔断不能把高德一起熔断 —— 否则兜底链永远走不到。"""
    _wire(
        monkeypatch,
        [("place/v1/search", _tencent_fail(121, "limit"))],
        [("place/text", AMAP_PLACE_OK)],
    )
    _geo.poi_search("酒店", "region(成都,0)")
    assert _tencent.quota_snapshot(), "腾讯这张表该有记录"
    assert _amap.quota_snapshot() == {}, "高德那张表必须还是空的"


def test_both_exhausted_reports_both_attempts(monkeypatch):
    _wire(
        monkeypatch,
        [("place/v1/search", _tencent_fail(121, "limit"))],
        [("place/text", {"status": "0", "info": "DAILY_QUERY_OVER_LIMIT", "infocode": "10003"})],
    )
    payload, error = _geo.poi_search("酒店", "region(成都,0)")
    assert error is None and payload is not None
    assert payload["status"] == 121, "返回链上第一条失败 payload，status 保持原样"

    extra = _geo.error_extra(payload)
    assert extra["providers"] == ["tencent", "amap"]
    assert [item["status"] for item in extra["attempts"]] == [121, 10003]
    assert [item["outcome"] for item in extra["attempts"]] == [
        "quota_exhausted",
        "quota_exhausted",
    ]

    message, hint = _geo.check_status(payload)
    assert "status=121" in message
    # 只报一家会让人以为另一家还能用
    assert "备用源也失败" in hint and "10003" in hint


# ----------------------------------------------------------------------
# 配置类错误：**切**，但必须留痕
# ----------------------------------------------------------------------


@pytest.mark.parametrize("status", [110, 113, 190, 301, 356])
def test_config_error_switches_but_is_labelled(monkeypatch, status):
    _wire(
        monkeypatch,
        [("place/v1/search", _tencent_fail(status, "config"))],
        [("place/text", AMAP_PLACE_OK)],
    )
    payload, error = _geo.poi_search("酒店", "region(成都,0)")
    assert error is None and payload is not None
    assert payload["_provider"] == "amap"
    assert payload["_attempts"][0]["outcome"] == "config_error"

    note = _geo.source_extra(payload)["source_note"]
    assert str(status) in note, "配置问题不许被兜底掩盖，必须写出腾讯报了什么"
    assert "配置" in note
    # **这条是可执行的那一半**：只说"配置有问题"等于没说，还得告诉人去修。
    # 光断言"配置"两个字时，把"需要修一下"那句删掉用例照样绿（实测过）。
    assert "修" in note, "配置类错误切了也要提示去修 Key，否则会一直走兜底"


# ----------------------------------------------------------------------
# 不该切的情况
# ----------------------------------------------------------------------


def test_per_second_limit_does_not_switch(monkeypatch):
    tencent, amap = _wire(
        monkeypatch,
        [("place/v1/search", _tencent_fail(120, "每秒请求量已达上限"))],
        [("place/text", AMAP_PLACE_OK)],
    )
    payload, _error = _geo.poi_search("酒店", "region(成都,0)")
    assert payload is not None and payload["status"] == 120
    assert amap.calls == [], "120 是秒级的，下一秒就好；切过去只会让来源漂移"
    assert payload["_attempts"][0]["outcome"] == "rate_limited"


@pytest.mark.parametrize("status", [300, 348])
def test_param_error_does_not_switch(monkeypatch, status):
    tencent, amap = _wire(
        monkeypatch,
        [("place/v1/search", _tencent_fail(status, "bad params"))],
        [("place/text", AMAP_PLACE_OK)],
    )
    payload, _error = _geo.poi_search("酒店", "region(成都,0)")
    assert payload is not None and payload["status"] == status
    assert amap.calls == [], "参数拼错是我们自己的 bug，不许用兜底盖住"
    assert payload["_attempts"][0]["outcome"] == "rejected"


def test_no_result_switches_for_geocode(monkeypatch):
    tencent, amap = _wire(
        monkeypatch,
        [("geocoder/v1", _tencent_fail(347, "无匹配数据"))],
        [("geocode/geo", AMAP_GEOCODE_OK)],
    )
    payload, _error = _geo.geocode("成都宽窄巷子")
    assert payload is not None and payload["_provider"] == "amap"
    assert len(amap.calls) == 1
    assert payload["_attempts"][0]["outcome"] == "no_result"


def test_no_result_does_not_switch_for_route(monkeypatch):
    tencent, amap = _wire(
        monkeypatch,
        [("direction/v1/driving", _tencent_fail(347, "无匹配数据"))],
        [("direction/driving", AMAP_DRIVING_OK)],
    )
    payload, _error = _geo.route("driving", "30.669,104.063", "30.652,104.081")
    assert payload is not None and payload["status"] == 347
    assert amap.calls == [], "驾车没有路线通常是真的没有，换一家大概率一样"


# ----------------------------------------------------------------------
# 环境类失败：没 Key / 网络 / 结构异常
# ----------------------------------------------------------------------


def test_only_amap_key_still_works(monkeypatch):
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "")
    tencent, amap = _wire(monkeypatch, [], [("geocode/geo", AMAP_GEOCODE_OK)])
    payload, error = _geo.geocode("成都宽窄巷子")
    assert error is None and payload is not None
    assert payload["_provider"] == "amap"
    assert payload["_attempts"][0]["outcome"] == "no_key"
    assert tencent.calls == []
    assert len(amap.calls) == 1
    assert _geo.has_any_key() is True


def test_no_key_at_all_returns_error_without_any_request(monkeypatch):
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "")
    monkeypatch.setattr(_amap, "get_key", lambda: "")
    tencent, amap = _wire(monkeypatch, [], [])
    payload, error = _geo.geocode("成都")
    assert payload is None and error is not None
    assert "no key configured" in error
    assert tencent.calls == [] and amap.calls == []
    assert _geo.has_any_key() is False
    assert _geo.available() == {"tencent": False, "amap": False}


def test_network_error_switches(monkeypatch):
    _wire(
        monkeypatch,
        [("geocoder/v1", TimeoutError("slow"))],
        [("geocode/geo", AMAP_GEOCODE_OK)],
    )
    payload, error = _geo.geocode("成都")
    assert error is None and payload is not None
    assert payload["_provider"] == "amap"
    assert payload["_attempts"][0]["outcome"] == "network_error"


def test_http_error_switches(monkeypatch):
    _wire(
        monkeypatch,
        [("geocoder/v1", FakeResponse({}, status_code=502))],
        [("geocode/geo", AMAP_GEOCODE_OK)],
    )
    payload, _error = _geo.geocode("成都")
    assert payload is not None and payload["_provider"] == "amap"


def test_unexpected_response_switches(monkeypatch):
    """腾讯返回体里没有 status（结构变了）时也要切，不能直接失败。"""
    _wire(monkeypatch, [("geocoder/v1", {"result": {}})], [("geocode/geo", AMAP_GEOCODE_OK)])
    payload, _error = _geo.geocode("成都")
    assert payload is not None and payload["_provider"] == "amap"
    assert payload["_attempts"][0]["outcome"] == "unexpected_response"


# ----------------------------------------------------------------------
# 公交：不兜底
# ----------------------------------------------------------------------


def test_transit_never_touches_amap(monkeypatch):
    tencent, amap = _wire(
        monkeypatch,
        [("direction/v1/transit", _tencent_fail(121, "limit"))],
        [("direction/transit/integrated", AMAP_DRIVING_OK)],
    )
    payload, _error = _geo.route("transit", "30.669,104.063", "30.652,104.081")
    assert payload is not None and payload["status"] == 121
    assert amap.calls == [], "高德公交要城市编码，我们没有 —— 不许瞎试"
    assert [item["provider"] for item in payload["_attempts"]] == ["tencent"]


def test_transit_available_follows_tencent_key(monkeypatch):
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "")
    assert _geo.transit_available() is False
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "fake-tencent")
    assert _geo.transit_available() is True


def test_transit_available_false_after_breaker(monkeypatch):
    _wire(monkeypatch, [("direction/v1/transit", _tencent_fail(121, "limit"))], [])
    _geo.route("transit", "30.669,104.063", "30.652,104.081")
    assert _geo.transit_available() is False


# ----------------------------------------------------------------------
# 状态不串：attempts 必须是局部变量
# ----------------------------------------------------------------------


def test_attempts_do_not_leak_between_calls(monkeypatch):
    """第一次兜底过，第二次主源恢复 → 第二次的返回里**不能**带上一轮的 attempts。"""
    tencent = FakeSession("tencent", [("geocoder/v1", _tencent_fail(121, "limit"))])
    amap = FakeSession("amap", [("geocode/geo", AMAP_GEOCODE_OK)])
    monkeypatch.setattr(_tencent, "build_session", lambda: tencent)
    monkeypatch.setattr(_amap, "build_session", lambda: amap)

    first, _ = _geo.geocode("成都")
    assert first is not None and _geo.is_fallback(first)

    tencent.routes = [("geocoder/v1", TEN_GEOCODE_OK)]
    _tencent.reset_quota_state()
    second, _ = _geo.geocode("成都")
    assert second is not None
    assert second["_provider"] == "tencent"
    assert "_attempts" not in second
    assert _geo.is_fallback(second) is False


def test_check_status_uses_the_right_table(monkeypatch):
    tencent_hint = _geo.check_status({"status": 121})[1]
    amap_hint = _geo.check_status({"status": 10003, "_provider": "amap"})[1]
    assert "每日调用量" in tencent_hint
    assert "当日访问量" in amap_hint
    assert tencent_hint != amap_hint


def test_source_name_defaults_to_tencent_for_raw_payloads():
    """老用例手写 ``{"status": 121}``（没有 ``_provider``）时按腾讯算。"""
    assert _geo.source_name({"status": 121}) == "tencent_lbs"
    assert _geo.source_name(None) == "tencent_lbs"


# ======================================================================
# 工具层：只配一把 Key 也要能用，且来源必须跟着换
# ======================================================================

AMAP_PLACE_HOTELS = {
    "status": "1",
    "infocode": "10000",
    "count": "2",
    "pois": [
        {
            "name": "成都测试酒店A",
            "address": "某路 1 号",
            "location": "104.0812,30.6523",
            "type": "住宿服务;宾馆酒店",
            "adname": "锦江区",
        },
        {
            "name": "成都测试酒店B",
            "address": "某路 2 号",
            "location": "104.0813,30.6524",
            "type": "住宿服务;宾馆酒店",
            "adname": "锦江区",
        },
    ],
}


def _only_amap(monkeypatch, routes: list[tuple[str, object]]) -> FakeSession:
    """把腾讯 Key 摘掉、只留高德，并给高德一套假响应。"""
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "")
    tencent = FakeSession("tencent", [])
    amap = FakeSession("amap", routes)
    monkeypatch.setattr(_tencent, "build_session", lambda: tencent)
    monkeypatch.setattr(_amap, "build_session", lambda: amap)
    return amap


def test_find_stay_works_with_only_amap_key(monkeypatch):
    """只配了高德也要能查住宿 —— 旧闸判的是 ``TENCENT_MAP_KEY``，会直接报"没配 Key"。"""
    amap = _only_amap(monkeypatch, [("place/text", AMAP_PLACE_HOTELS)])
    data = json.loads(stay_tools.find_stay("成都"))
    assert data["source"] == "amap_lbs"
    assert data["count"] == 2
    assert "source_note" in data
    assert data["stays"][0]["location"] == pytest.approx({"lat": 30.6523, "lng": 104.0812})
    assert "place/text" in amap.calls[0]["url"]


def test_search_hotels_marks_location_source_as_amap(monkeypatch):
    """坐标是哪家给的就说哪家 —— 换源后还写 tencent_lbs 等于误导。"""
    _only_amap(monkeypatch, [("place/text", AMAP_PLACE_HOTELS)])
    monkeypatch.setattr(mock_hotel, "rooms_left", lambda *a, **k: 3)
    data = json.loads(
        hotel_tools.search_hotels("成都", "2026-10-20", "2026-10-22", limit=2)
    )
    assert data["hotels"], "至少得有一家候选，否则这条断言等于没跑"
    assert all(
        hotel["location_source"].startswith("amap_lbs") for hotel in data["hotels"]
    )


def test_plan_route_driving_falls_back_to_amap(monkeypatch):
    _only_amap(monkeypatch, [("direction/driving", AMAP_DRIVING_OK)])
    data = json.loads(map_tools.plan_route("30.669,104.063", "30.652,104.081", "driving"))
    assert data["source"] == "amap_lbs"
    assert data["distance_meters"] == 27558
    assert data["duration_minutes"] == 44, "秒没换算成分钟就会写成 2644"
    assert "source_note" in data


def test_plan_route_transit_reports_unavailable_instead_of_guessing(monkeypatch):
    """公交只有腾讯有；腾讯没 Key 时要**明说**，不能让它变成"两地不通公交"。"""
    _only_amap(monkeypatch, [])
    data = json.loads(map_tools.plan_route("30.669,104.063", "30.652,104.081", "transit"))
    assert data["reason"] == "transit_not_supported_by_fallback"
    assert data["mode"] == "transit"
    # 不许"补"出任何数字 —— 用户会照着走去
    assert "distance_meters" not in data and "duration_minutes" not in data


def test_plan_route_without_any_key_names_the_variable_to_fill(monkeypatch):
    """一个 Key 都没配时，提示必须**指明填哪个变量** —— "没配 Key"是废话。

    断言的是**工具层的文案**，与 fixture 钉的 ``PROVIDERS`` 无关：
    文案讲"该去哪儿配"，不是"当前走哪家"。现在只走腾讯，所以点的是
    ``TENCENT_MAP_KEY``；底图那把（``TENCENT_MAP_JS_KEY``）可选，缺省复用同一把。
    """
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "")
    monkeypatch.setattr(_amap, "get_key", lambda: "")
    data = json.loads(map_tools.plan_route("30.669,104.063", "30.652,104.081", "driving"))
    assert "no map API key configured" in data["error"]
    # 变量清单只在 ``_geo.NO_KEY_HINT`` 里定义一次，工具把它放进 hint ——
    # 所以断言要看 hint，不能要求每个工具各自把变量名抄进短错误里。
    hint = data.get("hint", "")
    assert "TENCENT_MAP_KEY" in hint
    # 底图 Key 与 Web 服务 Key 是两种产品权限，文案要都说清楚
    assert "TENCENT_MAP_JS_KEY" in hint and "JavaScript API GL" in hint


# ----------------------------------------------------------------------
# 夹具本身的守护（"离线"不能靠运气）
# ----------------------------------------------------------------------


def test_conftest_masks_both_providers_and_both_breakers():
    """``_disable_map_key`` 必须**两家都摘、两张表都清**。

    漏掉高德那一半时，本机只要在 ``.env`` 里配过 ``AMAP_KEY``，
    "离线用例"就会悄悄去打真接口 —— **这类假离线最难发现，因为它只在别人的机器上红**。
    同理漏清高德的熔断表会让用例之间串台（逐个跑绿、一起跑红）。

    这条断言是**故意做一次违例验证过的**：把 conftest 里那两行删掉，它会立即变红。
    """
    source = (Path(__file__).with_name("conftest.py")).read_text(encoding="utf-8")
    assert 'monkeypatch.setattr(_tencent, "get_map_key", lambda: "")' in source
    assert 'monkeypatch.setattr(_amap, "get_key", lambda: "")' in source, (
        "conftest 没摘高德 Key：本机配过 AMAP_KEY 时，离线用例会打真接口"
    )
    assert "_tencent.reset_quota_state()" in source
    assert "_amap.reset_quota_state()" in source, "两张熔断表都要清，否则用例之间会串台"


# ----------------------------------------------------------------------
# W11 演练脚本本身（它不在 pytest 的默认范围里，所以单独守一条）
# ----------------------------------------------------------------------


def test_w11_drill_script_runs_green():
    """``examples/map_fallback_smoke.py`` 必须真能跑绿。

    为什么需要这一条：``pytest tests`` **不会**跑 ``examples/``，
    而 W11 只挂在 ``run_milestones.py --web`` 里。2026-10-19 把 ``PROVIDERS``
    收成 ``("baidu",)`` 之后，这个演练脚本因为没钉 ``PROVIDERS`` 而**默默红了** ——
    离线验收（不含 W11）全绿，直到跑快照才暴露。

    用**子进程**而不是 import：脚本会直接给 ``_baidu`` / ``_tencent`` / ``_amap``
    的函数赋值，在同一个进程里跑会把假 session 泄漏给后续用例（单独跑绿、一起跑红）。
    """
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, str(root / "examples" / "map_fallback_smoke.py")],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    # 脚本必须把"演练链"与"生产链"分开交代 —— 单源之后这两条不再是同一条
    assert "演练把 PROVIDERS 钉成" in proc.stdout
    assert "7 段全部通过" in proc.stdout


def test_w11_drill_pins_three_providers_on_purpose():
    """演练脚本**必须显式钉住三家**（结构断言，比看输出可靠）。

    这里 2026-11-25 反过来了，原因不是"为了让用例变绿"：
    生产从"百度优先、三家轮流"收成了**单源腾讯**，而 ``_run`` 里那套
    切源判定 / ``attempts`` 留痕 / ``source_note`` / "没有能力就跳过且不记
    attempt" 的代码**一行都没删**。单源下这些分支平时走不到，于是：

    - 生产链（单源）由 ``test_tencent.py`` 与同目录下的单源用例守；
    - 演练脚本守**机制本身**，所以必须先把顺序钉成三家，否则演练根本跑不起来。

    两种偷懒都要挡住：① 只留个 docstring 说"三家"却忘了真的赋值；
    ② 把生产配置也改成三家（那等于用演练的配置冒充生产）。
    """
    source = (Path(__file__).resolve().parents[1] / "examples" / "map_fallback_smoke.py").read_text(
        encoding="utf-8"
    )
    assert re.search(r"^\s*_geo\.PROVIDERS\s*=\s*DRILL_PROVIDERS", source, re.M), (
        "演练脚本要显式钉住三家，否则单源下走不到任何切换"
    )
    assert re.search(r'^DRILL_PROVIDERS\s*=\s*\("baidu", "tencent", "amap"\)', source, re.M)
    # 生产侧仍然是单源：这条把"演练配置"和"生产配置"钉成两件事。
    # 读源码而不是读 ``_geo.PROVIDERS``：本文件有 autouse 夹具会把它临时钉成两家，
    # 属性值在这里已经被改过了 —— 想断言"生产写的是什么"，只能看源码。
    geo_src = (Path(__file__).resolve().parents[1] / "agent_harness" / "tools" / "_geo.py").read_text(
        encoding="utf-8"
    )
    assert re.search(r'^PROVIDERS: tuple\[str, \.\.\.\] = \("tencent",\)$', geo_src, re.M), (
        "生产只能走腾讯；想加回百度就改这一行（并同步 docs 与本用例）"
    )
