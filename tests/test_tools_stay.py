"""``find_stay``（腾讯 POI 住宿候选 + 携程跳转）的离线测试。

**全程不联网、不需要 Key**：``_tencent`` 的 ``build_session`` / ``get_map_key``
被替换掉（本机 ``.env`` 里确实配了真 Key，不换掉就测不到"没配 Key"这条）。

这里最该守住的一条是 **N-9 的边界**：
地图 POI **拿不到房价**，所以返回里**一个价格字段都不能有** ——
一旦出现，"这个价格"就只能是编的。为此专门写了一条**结构性断言**：
递归扫过整份返回 JSON，把所有"像价格"的键名收集起来，
只允许 ``price_note``（那是一句免责说明，不是价格）。
"""

from __future__ import annotations

import json

import pytest

from agent_harness.tools import _geo, _tencent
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
    """假 Key + 把 ``PROVIDERS`` 钉回腾讯（理由同 ``test_tools_map._isolate``：
    本文件的用例照着腾讯的 URL 片段与错误码写，而工具层逻辑与 provider 无关）。"""
    monkeypatch.setattr(_geo, "PROVIDERS", ("tencent",))
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "fake-key")
    yield


def _patch(monkeypatch, routes: list[tuple[str, object]]) -> FakeSession:
    session = FakeSession(routes)
    monkeypatch.setattr(_tencent, "build_session", lambda: session)
    return session


def _no_key(monkeypatch) -> None:
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "")


# ----------------------------------------------------------------------
# 样本数据（结构照腾讯 place/v1/search 官方返回）
# ----------------------------------------------------------------------

PLACE_OK = {
    "status": 0,
    "message": "query ok",
    "count": 3,
    "data": [
        {
            "id": "1",
            "title": "成都春熙路亚朵酒店",
            "address": "成都市锦江区中纱帽街 8 号",
            "category": "住宿服务:宾馆酒店",
            "location": {"lat": 30.6570, "lng": 104.0810},
            "ad_info": {"district": "锦江区", "city": "成都市"},
            "tel": "028-8888-8888",
        },
        {
            "id": "2",
            "title": "某公寓式酒店",
            "address": "成都市锦江区东大街",
            "category": "住宿服务:宾馆酒店",
            "location": {"lat": 30.6590, "lng": 104.0870},
            "tel": "",
        },
        {
            # 没有坐标 —— 必须被丢掉（喂给地图前端会直接崩）
            "id": "3",
            "title": "没有坐标的条目",
            "address": "无",
            "location": {},
            "tel": "",
        },
    ],
}

PLACE_ROUTES = [("place/v1/search", PLACE_OK)]

#: "像价格"的键名。用子串匹配，中英文都覆盖。
_PRICE_KEY_HINTS = (
    "price",
    "rate",
    "cost",
    "fee",
    "amount",
    "money",
    "currency",
    "价格",
    "房价",
    "报价",
)


def _all_keys(node: object) -> set[str]:
    """递归收集一份 JSON 结构里出现过的所有键名。"""
    keys: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            keys.add(str(key))
            keys |= _all_keys(value)
    elif isinstance(node, list):
        for item in node:
            keys |= _all_keys(item)
    return keys


# ----------------------------------------------------------------------
# 1) 纯函数
# ----------------------------------------------------------------------


def test_parse_stays_keeps_whitelisted_fields():
    stays = stay_tools.parse_stays(PLACE_OK["data"])
    first = stays[0]
    assert first["name"] == "成都春熙路亚朵酒店"
    assert first["district"] == "锦江区"
    assert first["location"] == {"lat": 30.6570, "lng": 104.0810}
    assert first["tel"] == "028-8888-8888"
    # 内部字段不该进模型上下文
    assert "id" not in first
    assert "ad_info" not in first


def test_parse_stays_drops_entries_without_location():
    stays = stay_tools.parse_stays(PLACE_OK["data"])
    assert [s["name"] for s in stays] == ["成都春熙路亚朵酒店", "某公寓式酒店"]


def test_parse_stays_omits_empty_optional_fields():
    """空电话不要留一个 ``""`` 占位 —— 模型会以为"有电话但读不出来"。"""
    second = stay_tools.parse_stays(PLACE_OK["data"])[1]
    assert "tel" not in second
    assert "district" not in second


def test_parse_stays_respects_limit():
    assert len(stay_tools.parse_stays(PLACE_OK["data"], limit=1)) == 1


@pytest.mark.parametrize("items", [None, [], "not a list", [{"location": {}}]])
def test_parse_stays_handles_junk(items):
    assert stay_tools.parse_stays(items) == []


def test_ctrip_booking_url_prefills_only_dates():
    url = stay_tools.ctrip_booking_url("2026-10-20", "2026-10-22")
    assert url == (
        "https://hotels.ctrip.com/hotels/list?checkin=2026-10-20&checkout=2026-10-22"
    )


def test_ctrip_booking_url_is_plain_without_dates():
    assert stay_tools.ctrip_booking_url() == stay_tools.CTRIP_LIST_URL


# ----------------------------------------------------------------------
# 2) find_stay：正常路径
# ----------------------------------------------------------------------


def test_find_stay_returns_candidates(monkeypatch):
    _patch(monkeypatch, PLACE_ROUTES)
    result = json.loads(stay_tools.find_stay("成都"))

    assert result["count"] == 2
    assert result["stays"][0]["name"] == "成都春熙路亚朵酒店"
    assert result["source"] == "tencent_lbs"
    assert result["stays"][0]["location"] == {"lat": 30.6570, "lng": 104.0810}


def test_find_stay_scopes_the_poi_search(monkeypatch):
    session = _patch(monkeypatch, PLACE_ROUTES)
    stay_tools.find_stay("成都", area="春熙路")

    params = session.calls[0]["params"]
    assert params["boundary"] == "region(成都,0)"
    assert params["keyword"] == "春熙路酒店"
    assert params["key"] == "fake-key"


def test_find_stay_uses_plain_keyword_without_area(monkeypatch):
    session = _patch(monkeypatch, PLACE_ROUTES)
    stay_tools.find_stay("成都")
    assert session.calls[0]["params"]["keyword"] == "酒店"


def test_find_stay_includes_area_hint(monkeypatch):
    _patch(monkeypatch, PLACE_ROUTES)
    result = json.loads(stay_tools.find_stay("成都", area="春熙路"))
    assert "成都" in result["area_hint"]
    assert "春熙路" in result["area_hint"]


# ----------------------------------------------------------------------
# 3) N-9：返回里不许出现价格
# ----------------------------------------------------------------------


def test_find_stay_output_has_no_price_field(monkeypatch):
    """**结构性断言**：整份返回 JSON 里"像价格"的键只允许 ``price_note``。

    地图 POI 没有房价，一旦返回里出现价格字段，就只能是编的。
    这条断言是"编造价格"这个 bug 的守门人 —— 递归扫，所以
    以后无论把价格塞进哪一层（顶层 / stays 里 / 新增的 metadata 里）都会被抓到。
    """
    _patch(monkeypatch, PLACE_ROUTES)
    result = json.loads(stay_tools.find_stay("成都"))

    price_like = {
        key
        for key in _all_keys(result)
        if any(hint in key.lower() for hint in _PRICE_KEY_HINTS)
    }
    assert price_like == {"price_note"}, f"出现了疑似价格字段：{sorted(price_like)}"


def test_find_stay_tells_the_model_prices_are_not_available(monkeypatch):
    _patch(monkeypatch, PLACE_ROUTES)
    result = json.loads(stay_tools.find_stay("成都"))
    assert "没有房价与房态" in result["price_note"]
    assert "不售卖" in result["disclaimer"]


# ----------------------------------------------------------------------
# 4) booking_url（FR-31 / C-5）
# ----------------------------------------------------------------------


def test_find_stay_booking_url_prefills_dates(monkeypatch):
    _patch(monkeypatch, PLACE_ROUTES)
    result = json.loads(
        stay_tools.find_stay("成都", checkin="2026-10-20", checkout="2026-10-22")
    )
    assert result["booking_url"].endswith(
        "checkin=2026-10-20&checkout=2026-10-22"
    )
    assert "2026-10-20" in result["booking_note"]


def test_find_stay_booking_url_works_without_dates(monkeypatch):
    _patch(monkeypatch, PLACE_ROUTES)
    result = json.loads(stay_tools.find_stay("成都"))
    assert result["booking_url"] == stay_tools.CTRIP_LIST_URL


def test_find_stay_booking_note_says_city_is_not_prefilled(monkeypatch):
    """不预填城市是**刻意的**（携程用内部编号，我们拿不到）——
    这一点必须写在返回里，否则用户会以为链接指到了他要的城市。"""
    _patch(monkeypatch, PLACE_ROUTES)
    result = json.loads(stay_tools.find_stay("成都"))
    assert "城市未预填" in result["booking_note"]
    assert "不代订" in result["booking_note"]


@pytest.mark.parametrize("raw", ["2026-10-20", "20261020", "2026/10/20", "明天"])
def test_find_stay_accepts_various_date_formats(monkeypatch, raw):
    _patch(monkeypatch, PLACE_ROUTES)
    result = json.loads(stay_tools.find_stay("成都", checkin=raw))
    assert "checkin=" in result["booking_url"]


def test_find_stay_rejects_bad_date(monkeypatch):
    _patch(monkeypatch, PLACE_ROUTES)
    result = json.loads(stay_tools.find_stay("成都", checkin="下个月"))
    assert "StayError" in result["error"]


# ----------------------------------------------------------------------
# 5) find_stay：错误路径
# ----------------------------------------------------------------------


def test_find_stay_reports_missing_key(monkeypatch):
    _no_key(monkeypatch)
    result = json.loads(stay_tools.find_stay("成都"))
    assert "no map API key configured" in result["error"]
    # 变量名只在 ``_geo.NO_KEY_HINT`` 里定义一次（工具不各抄一份）
    assert "BAIDU_MAP_AK" in result["hint"]
    assert "TENCENT_MAP_KEY" in result["hint"] and "AMAP_KEY" in result["hint"]


@pytest.mark.parametrize("city", ["", "   ", None, 5])
def test_find_stay_rejects_empty_city(monkeypatch, city):
    _patch(monkeypatch, PLACE_ROUTES)
    result = json.loads(stay_tools.find_stay(city))
    assert "StayError" in result["error"]


def test_find_stay_reports_quota_error(monkeypatch):
    _patch(
        monkeypatch,
        [("place/v1/search", {"status": 121, "message": "此key每日调用量已达到上限"})],
    )
    result = json.loads(stay_tools.find_stay("成都"))
    assert "place search rejected" in result["error"]
    assert result["status"] == 121
    assert "每日调用量已达上限" in result["hint"]


def test_find_stay_empty_result_keeps_the_booking_link(monkeypatch):
    """没搜到候选也要给官方入口 —— 用户想订还是能订。"""
    _patch(monkeypatch, [("place/v1/search", {"status": 0, "data": []})])
    result = json.loads(stay_tools.find_stay("某个小城"))
    assert result["count"] == 0
    assert result["booking_url"] == stay_tools.CTRIP_LIST_URL
    assert "no hotel exists" in result["note"]


def test_find_stay_wraps_transport_errors(monkeypatch):
    _patch(monkeypatch, [("place/v1/search", RuntimeError("boom"))])
    result = json.loads(stay_tools.find_stay("成都"))
    assert "StayError" in result["error"]


@pytest.mark.parametrize(
    ("given", "expected"),
    [(0, 1), (999, stay_tools.MAX_RESULTS), ("abc", stay_tools.DEFAULT_MAX_RESULTS)],
)
def test_find_stay_clamps_max_results(monkeypatch, given, expected):
    session = _patch(monkeypatch, PLACE_ROUTES)
    stay_tools.find_stay("成都", max_results=given)
    assert session.calls[0]["params"]["page_size"] == expected


# ----------------------------------------------------------------------
# 6) 注册与 schema
# ----------------------------------------------------------------------


def test_tool_is_registered():
    from agent_harness.tools import build_default_registry

    registry = build_default_registry()
    assert "find_stay" in registry.names()
    spec = registry.get("find_stay")
    assert spec.parameters["required"] == ["city"]
    assert spec.parameters["properties"]["max_results"]["maximum"] == stay_tools.MAX_RESULTS


def test_tool_description_warns_about_no_prices():
    """模型看不见工具实现，只能看 description —— 这句必须写在它看得见的地方。"""
    from agent_harness.tools import build_default_registry

    description = build_default_registry().get("find_stay").description
    assert "NO prices" in description
    assert "never books" in description


def test_module_fixture_installs_a_fake_key():
    """守门人：本模块的 autouse 夹具必须**晚于** ``conftest._disable_map_key`` 生效。"""
    assert _tencent.get_map_key() == "fake-key"
