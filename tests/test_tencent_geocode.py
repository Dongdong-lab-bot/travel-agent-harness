"""腾讯正地理编码的离线用例 —— 守的是 ``address`` 这个"空了一年"的字段。

## 为什么单独一个文件

腾讯 ``geocoder/v1`` 的响应里**根本没有 ``address``**：它只给拆开的
``address_components.{province,city,district,street,street_number}``。
百度的 ``/geocoding/v3`` 同理（只给一个 ``level``）。所以 ``map.py`` 里
``result.get("address") or ""`` 从百度时代起就一直拿到空串 ——
``examples/map_smoke.py`` 实测打出过::

    「成都 宽窄巷子」解析为：宽窄巷子-7号楼（）

括号里本该是地址。这不是换腾讯引入的回归，是两家都没有这个字段、
而我们一直没拼。

## 四条约定，每条一个用例

1. 拼出来的地址要**连着写**（省市区街门牌），不是加逗号或空格；
2. 直辖市 ``province`` 与 ``city`` 同名，**只留一份**（否则"北京市北京市"）；
3. **已有 ``address`` 不许覆盖** —— provider 给的值比我们拼的准；
4. 失败包（``status != 0``）**原样透传** —— 归一化不许把错误码吃掉，
   否则 ``check_status`` 翻不出 ``121`` 这种人话。

**全程不联网**：``build_session`` 换成假 Session，``get_map_key`` 换成假 Key。
"""

from __future__ import annotations

import pytest

from agent_harness.tools import _tencent


class FakeResponse:
    def __init__(self, payload: object = None, status_code: int = 200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        return self.payload


class FakeSession:
    """只认一个包：第一次 ``get`` 返回它。记录调用参数供断言。"""

    def __init__(self, payload: object):
        self.payload = payload
        self.calls: list[dict] = []

    def get(self, url: str, params: dict | None = None, timeout: int | None = None, **kw):
        self.calls.append({"url": url, "params": dict(params or {})})
        return FakeResponse(self.payload)


@pytest.fixture(autouse=True)
def _fake_key(monkeypatch):
    """假 Key + 每次用例前把"今日已耗尽"的熔断表清干净。

    ``conftest.py`` 的 ``_disable_map_key`` 默认把所有 Key 当"没配"，这里
    覆盖成假 Key；熔断表是**进程内状态**，不清会让上一条用例的 121 串到
    下一条（``_call`` 看到熔断就直接返回，请求根本发不出去）。
    """
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "FAKE-TENCENT-KEY")
    _tencent.reset_quota_state()
    yield
    _tencent.reset_quota_state()


def _geocoded(**components) -> dict:
    return {
        "status": 0,
        "message": "Success",
        "result": {
            "title": "宽窄巷子-7号楼",
            "location": {"lng": 104.053308, "lat": 30.66359},
            "address_components": components,
            "ad_info": {"adcode": "510105"},
            "similarity": 0.99,
            "deviation": 1000,
            "reliability": 3,
            "level": 10,
        },
    }


def test_address_is_composed_from_address_components():
    """五个字段连着拼成一个地址串，不留分隔符、不留空隙。"""
    session = FakeSession(
        _geocoded(province="四川省", city="成都市", district="青羊区",
                  street="宽窄巷子", street_number="")
    )
    payload, error = _tencent.geocode("成都 宽窄巷子", session)

    assert error is None
    assert payload["result"]["address"] == "四川省成都市青羊区宽窄巷子"


def test_address_component_with_street_number():
    """有门牌号时门牌要接在街名后面（"武侯祠大街231号"），不能丢。"""
    session = FakeSession(
        _geocoded(province="四川省", city="成都市", district="武侯区",
                  street="武侯祠大街", street_number="231号")
    )
    payload, _ = _tencent.geocode("武侯祠", session)

    assert payload["result"]["address"] == "四川省成都市武侯区武侯祠大街231号"


def test_municipality_province_and_city_not_duplicated():
    """直辖市的 province 与 city 都是"北京市"，去掉紧邻重复段只留一份。"""
    session = FakeSession(
        _geocoded(province="北京市", city="北京市", district="朝阳区",
                  street="三里屯路", street_number="")
    )
    payload, _ = _tencent.geocode("三里屯", session)

    assert payload["result"]["address"] == "北京市朝阳区三里屯路"
    assert "北京市北京市" not in payload["result"]["address"]


def test_existing_address_is_not_overwritten():
    """provider 自己给了 address 就别拿拼出来的替换 —— 幂等、不降级。"""
    raw = _geocoded(province="四川省", city="成都市", district="青羊区")
    raw["result"]["address"] = "成都市青羊区金河路"
    payload, _ = _tencent.geocode("宽窄巷子", FakeSession(raw))

    assert payload["result"]["address"] == "成都市青羊区金河路"


def test_address_falls_back_to_ad_info():
    """``address_components`` 缺失时退到 ``ad_info``，别直接给空串。"""
    raw = _geocoded()
    raw["result"].pop("address_components")
    raw["result"]["ad_info"] = {"province": "四川省", "city": "成都市", "district": "青羊区"}
    payload, _ = _tencent.geocode("成都", FakeSession(raw))

    assert payload["result"]["address"] == "四川省成都市青羊区"


def test_address_key_present_but_empty_when_nothing_to_compose():
    """什么都没有时留**空串**而不是删键 —— 形状不随响应细节漂移。"""
    raw = _geocoded()
    raw["result"].pop("address_components")
    raw["result"]["ad_info"] = {"adcode": "510105"}
    payload, _ = _tencent.geocode("成都", FakeSession(raw))

    assert "address" in payload["result"]
    assert payload["result"]["address"] == ""


def test_error_payload_is_passed_through_untouched():
    """``status=121`` 原样透传：地址归一化不许把错误码吃掉。"""
    raw = {"status": 121, "message": "此key每日调用量已达到上限", "result": None}
    payload, error = _tencent.geocode("成都", FakeSession(raw))

    assert error is None
    assert payload["status"] == 121
    assert payload["result"] is None


def test_location_and_title_survive_normalisation():
    """归一化只加字段：坐标、title、ad_info 一个都不能丢。"""
    session = FakeSession(
        _geocoded(province="四川省", city="成都市", district="青羊区", street="宽窄巷子")
    )
    payload, _ = _tencent.geocode("成都 宽窄巷子", session)
    result = payload["result"]

    assert result["title"] == "宽窄巷子-7号楼"
    assert (result["location"]["lat"], result["location"]["lng"]) == (30.66359, 104.053308)
    assert result["ad_info"]["adcode"] == "510105"


def test_map_tool_reports_the_address(monkeypatch):
    """端到端：``plan_route`` 内部解析出的 ``from.address`` 不再是空串。

    走真链路 ``_resolve_end -> _geo.geocode -> _tencent.geocode``，只把最底下
    那个 ``build_session`` 换成假 Session（``_resolve_end`` 自己没有 session
    参数，所以注入点只能在这一层）。
    """
    from agent_harness.tools import map as map_tools

    session = FakeSession(
        _geocoded(province="四川省", city="成都市", district="青羊区", street="宽窄巷子")
    )
    monkeypatch.setattr(_tencent, "build_session", lambda: session)

    value, error = map_tools._resolve_end("宽窄巷子", "from")

    assert error is None
    assert value["address"] == "四川省成都市青羊区宽窄巷子"
    assert value["name"] == "宽窄巷子-7号楼"
