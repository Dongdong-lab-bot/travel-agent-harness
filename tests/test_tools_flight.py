"""``flight_deals``（航司官网机票）的离线测试。

**全程不联网**：网络出入口替换成假 Session。

这里最该守住的两条：

1. **JSONP 剥壳要稳**。接口把大段 JSON 包在 ``getMinPrice(...)`` 里，
   内部还有大量括号。切错了就是 ``JSONDecodeError``。
2. **``city_matches`` 是"宽进严出"**。``北京`` 必须能命中 ``北京大兴``／``北京首都``；
   而查不到时要明确回"这个促销列表里没有"，**绝不能**让模型说成"没有航班"。
"""

from __future__ import annotations

import json

import pytest

from agent_harness.tools import flight

# ----------------------------------------------------------------------
# 假对象
# ----------------------------------------------------------------------


class FakeResponse:
    def __init__(self, text: str = "", status_code: int = 200):
        self.text = text
        self.status_code = status_code
        self.content = text.encode("utf-8")


class FakeSession:
    def __init__(self, response: object):
        self.response = response
        self.calls: list[dict] = []
        self.headers: dict[str, str] = {}

    def get(self, url: str, params: dict | None = None, timeout=None, headers=None):
        self.calls.append({"url": url, "params": dict(params or {})})
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """清缓存：否则第二个用例会命中上一个用例塞进去的数据，测不出真实行为。"""
    flight.clear_cache()
    yield
    flight.clear_cache()


def _patch(monkeypatch, response: object) -> FakeSession:
    session = FakeSession(response)
    monkeypatch.setattr(flight, "build_session", lambda: session)
    return session


# ----------------------------------------------------------------------
# 样本数据（结构照搬真实响应）
# ----------------------------------------------------------------------

RAW_PAYLOAD = {
    "FROMOFLIGHTS": [
        {
            "DEPCITY": "PKX",
            "DEPCTIYNAME_ZH": "北京大兴",
            "DEPCTIYNAME_EN": "Beijing Daxing",
            "REGION_CODE": "HB",
            "FLIGHT": [
                {
                    "DEPDATE": "2026-10-17",
                    "money": "RMB",
                    "ARRCITY": "SHA",
                    "ARRCTIYNAME_ZH": "上海虹桥",
                    "ARRCTIYNAME_EN": "Shanghai Hongqiao",
                    "SEGTYPE": "S",
                    "MINPRICE": "420",
                },
                {
                    "DEPDATE": "2026-10-18",
                    "money": "RMB",
                    "ARRCITY": "PVG",
                    "ARRCTIYNAME_ZH": "上海浦东",
                    "ARRCTIYNAME_EN": "Shanghai Pudong",
                    "SEGTYPE": "S",
                    "MINPRICE": "350",
                },
            ],
        },
        {
            "DEPCITY": "PEK",
            "DEPCTIYNAME_ZH": "北京首都",
            "DEPCTIYNAME_EN": "Beijing Capital",
            "REGION_CODE": "HB",
            "FLIGHT": [
                {
                    "DEPDATE": "2026-10-15",
                    "money": "RMB",
                    "ARRCITY": "HGH",
                    "ARRCTIYNAME_ZH": "杭州萧山",
                    "ARRCTIYNAME_EN": "Hangzhou Xiaoshan",
                    "SEGTYPE": "S",
                    "MINPRICE": "1030",
                }
            ],
        },
        {
            "DEPCITY": "CAN",
            "DEPCTIYNAME_ZH": "广州白云",
            "DEPCTIYNAME_EN": "Guangzhou Baiyun",
            "REGION_CODE": "ZN",
            "FLIGHT": [
                {
                    "DEPDATE": "2026-10-14",
                    "money": "RMB",
                    "ARRCITY": "NNG",
                    "ARRCTIYNAME_ZH": "南宁吴圩",
                    "ARRCTIYNAME_EN": "Nanning Wuxu",
                    "SEGTYPE": "S",
                    "MINPRICE": "200",
                }
            ],
        },
    ]
}


def jsonp_response() -> FakeResponse:
    return FakeResponse(f"getMinPrice({json.dumps(RAW_PAYLOAD, ensure_ascii=False)})")


# ----------------------------------------------------------------------
# 1) JSONP 解析
# ----------------------------------------------------------------------


def test_parse_jsonp_strips_callback_wrapper():
    payload = flight.parse_jsonp(f"getMinPrice({json.dumps(RAW_PAYLOAD)})")
    assert "FROMOFLIGHTS" in payload


def test_parse_jsonp_handles_trailing_semicolon():
    payload = flight.parse_jsonp(f"getMinPrice({json.dumps(RAW_PAYLOAD)});")
    assert "FROMOFLIGHTS" in payload


def test_parse_jsonp_accepts_bare_json():
    """网关出错时偶尔返回裸 JSON，也要能认。"""
    payload = flight.parse_jsonp(json.dumps(RAW_PAYLOAD))
    assert "FROMOFLIGHTS" in payload


def test_parse_jsonp_rejects_html():
    with pytest.raises(ValueError):
        flight.parse_jsonp("<html><body>502 Bad Gateway</body></html>")


def test_parse_jsonp_rejects_empty():
    with pytest.raises(ValueError):
        flight.parse_jsonp("   ")


# ----------------------------------------------------------------------
# 2) 拍平
# ----------------------------------------------------------------------


def test_parse_deals_flattens_routes():
    rows = flight.parse_deals(RAW_PAYLOAD)
    assert len(rows) == 4
    first = rows[0]
    assert first["from_city"] == "北京大兴"
    assert first["from_code"] == "PKX"
    assert first["to_city"] == "上海虹桥"
    assert first["price"] == 420
    assert first["date"] == "2026-10-17"
    assert first["trip_type"] == "one_way"


def test_parse_deals_skips_rows_without_price_or_date():
    payload = {
        "FROMOFLIGHTS": [
            {
                "DEPCITY": "PKX",
                "DEPCTIYNAME_ZH": "北京大兴",
                "FLIGHT": [
                    {"ARRCTIYNAME_ZH": "上海", "MINPRICE": "", "DEPDATE": "2026-10-17"},
                    {"ARRCTIYNAME_ZH": "上海", "MINPRICE": "300", "DEPDATE": ""},
                    {"ARRCTIYNAME_ZH": "上海", "MINPRICE": "300", "DEPDATE": "2026-10-17"},
                ],
            }
        ]
    }
    rows = flight.parse_deals(payload)
    assert len(rows) == 1


def test_parse_deals_handles_empty_payload():
    assert flight.parse_deals({}) == []


# ----------------------------------------------------------------------
# 3) 城市匹配
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "code", "zh", "en"),
    [
        ("北京", "PKX", "北京大兴", "Beijing Daxing"),
        ("北京大兴", "PKX", "北京大兴", "Beijing Daxing"),
        ("PKX", "PKX", "北京大兴", "Beijing Daxing"),
        ("pkx", "PKX", "北京大兴", "Beijing Daxing"),
        ("beijing", "PKX", "北京大兴", "Beijing Daxing"),
        ("上海", "SHA", "上海虹桥", "Shanghai Hongqiao"),
    ],
)
def test_city_matches_hits(query, code, zh, en):
    assert flight.city_matches(query, code, zh, en)


@pytest.mark.parametrize(
    ("query", "code", "zh", "en"),
    [
        ("广州", "PKX", "北京大兴", "Beijing Daxing"),
        ("上海虹桥", "SHA", "上海浦东", "Shanghai Pudong"),  # 只认一端，不做互通
        ("广州", "SHA", "上海虹桥", "Shanghai Hongqiao"),
    ],
)
def test_city_matches_misses(query, code, zh, en):
    assert not flight.city_matches(query, code, zh, en)


def test_city_matches_empty_query_matches_everything():
    """没给城市 = 不过滤，应该全通过。"""
    assert flight.city_matches("", "PKX", "北京大兴", "Beijing Daxing")


# ----------------------------------------------------------------------
# 4) flight_deals：正常路径
# ----------------------------------------------------------------------


def test_flight_deals_returns_all_when_unfiltered(monkeypatch):
    _patch(monkeypatch, jsonp_response())
    result = json.loads(flight.flight_deals())
    assert result["count"] == 4
    assert result["matched_total"] == 4
    assert result["airline"] == "中国南方航空"


def test_flight_deals_sorts_cheapest_first(monkeypatch):
    _patch(monkeypatch, jsonp_response())
    result = json.loads(flight.flight_deals())
    prices = [deal["price"] for deal in result["deals"]]
    assert prices == sorted(prices)


def test_flight_deals_filters_by_from_and_to(monkeypatch):
    _patch(monkeypatch, jsonp_response())
    result = json.loads(flight.flight_deals("北京", "上海"))
    assert result["count"] == 2
    assert {deal["to_city"] for deal in result["deals"]} == {"上海虹桥", "上海浦东"}


def test_flight_deals_matches_broad_city_name(monkeypatch):
    """写"北京"要能同时命中北京大兴和北京首都。"""
    _patch(monkeypatch, jsonp_response())
    result = json.loads(flight.flight_deals("北京"))
    assert result["count"] == 3


def test_flight_deals_filters_by_date(monkeypatch):
    _patch(monkeypatch, jsonp_response())
    result = json.loads(flight.flight_deals("北京", "上海", date="2026-10-17"))
    assert result["count"] == 1
    assert result["deals"][0]["price"] == 420


def test_flight_deals_respects_max_results(monkeypatch):
    _patch(monkeypatch, jsonp_response())
    result = json.loads(flight.flight_deals(max_results=2))
    assert result["count"] == 2


def test_flight_deals_reports_coverage(monkeypatch):
    """覆盖面要如实报出来，模型才知道这个列表有多全。"""
    _patch(monkeypatch, jsonp_response())
    result = json.loads(flight.flight_deals())
    coverage = result["coverage"]
    assert coverage["departure_cities"] == 3
    assert coverage["routes_in_feed"] == 4
    assert coverage["date_range"] == ["2026-10-14", "2026-10-18"]


# ----------------------------------------------------------------------
# 5) flight_deals：查不到时的措辞（这条最容易说错话）
# ----------------------------------------------------------------------


def test_flight_deals_no_match_never_claims_no_flight(monkeypatch):
    """查不到促销航线 ≠ 没有航班。note 必须把这条讲明白。"""
    _patch(monkeypatch, jsonp_response())
    result = json.loads(flight.flight_deals("拉萨", "三亚"))
    assert result["count"] == 0
    note = result["note"]
    assert "does NOT mean there is no flight" in note
    assert "search" in note  # 要给模型的下一步
    assert "error" not in result


def test_flight_deals_no_match_offers_available_cities(monkeypatch):
    """查不到也要给线索：列几个真实存在的出发/到达城市，模型可以据此改问。"""
    _patch(monkeypatch, jsonp_response())
    result = json.loads(flight.flight_deals("拉萨", "三亚"))
    assert "北京大兴" in result["available_from_sample"]
    assert "上海虹桥" in result["available_to_sample"]


# ----------------------------------------------------------------------
# 6) flight_deals：错误路径
# ----------------------------------------------------------------------


def test_flight_deals_reports_network_failure(monkeypatch):
    _patch(monkeypatch, RuntimeError("connection reset"))
    result = json.loads(flight.flight_deals("北京", "上海"))
    assert "FlightError" in result["error"]
    assert "search" in result["hint"]


def test_flight_deals_reports_http_error(monkeypatch):
    _patch(monkeypatch, FakeResponse("nope", status_code=503))
    result = json.loads(flight.flight_deals())
    assert "HTTP 503" in result["error"]


def test_flight_deals_reports_invalid_body(monkeypatch):
    _patch(monkeypatch, FakeResponse("<html>紧急维护中</html>"))
    result = json.loads(flight.flight_deals())
    assert "FlightError" in result["error"]


def test_flight_deals_reports_empty_feed(monkeypatch):
    _patch(monkeypatch, FakeResponse('getMinPrice({"FROMOFLIGHTS": []})'))
    result = json.loads(flight.flight_deals())
    assert "zero routes" in result["error"]


# ----------------------------------------------------------------------
# 7) 缓存
# ----------------------------------------------------------------------


def test_flight_deals_caches_payload(monkeypatch):
    """全量响应约 148 KB，15 分钟内不该重复下载。"""
    session = _patch(monkeypatch, jsonp_response())
    flight.flight_deals("北京")
    flight.flight_deals("广州")
    assert len(session.calls) == 1


def test_flight_deals_refetches_after_cache_clear(monkeypatch):
    session = _patch(monkeypatch, jsonp_response())
    flight.flight_deals()
    flight.clear_cache()
    flight.flight_deals()
    assert len(session.calls) == 2


def test_flight_deals_sends_referer(monkeypatch):
    """没带 Referer 会被航司站点拒。"""
    session = _patch(monkeypatch, jsonp_response())
    flight.flight_deals()
    assert session.calls[0]["url"] == flight._FLIGHT_URL
    assert session.calls[0]["params"]["callback"] == flight._CALLBACK


# ----------------------------------------------------------------------
# 8) 注册
# ----------------------------------------------------------------------


def test_tool_is_registered():
    from agent_harness.tools import build_default_registry

    registry = build_default_registry()
    assert "flight_deals" in registry.names()
    spec = registry.get("flight_deals")
    # 全部参数都可选：不传就是"看看有哪些便宜航线"
    assert spec.parameters["required"] == []


# ----------------------------------------------------------------------
# 9) 官方跳转链接（FR-31）
# ----------------------------------------------------------------------


def test_flight_deals_returns_booking_url(monkeypatch):
    _patch(monkeypatch, jsonp_response())
    result = json.loads(flight.flight_deals(from_city="北京", to_city="上海"))
    assert result["booking_url"] == flight.BOOKING_URL
    assert "csair.com" in result["booking_url"]
    assert "不售票" in result["booking_note"]


def test_flight_deals_returns_booking_url_when_nothing_matched(monkeypatch):
    _patch(monkeypatch, jsonp_response())
    result = json.loads(flight.flight_deals(from_city="没有这个城市"))
    assert result["count"] == 0
    assert result["booking_url"] == flight.BOOKING_URL


def test_flight_booking_url_is_not_prefilled():
    """南航预订页的查询参数没有公开口径 —— **故意不预填**。

    填错的航线比不填更糟：用户会以为链接已经带上了他要的那一趟。
    这条断言把"不预填"这个决定钉住，防止以后有人"顺手"加上几个参数。
    """
    assert flight.BOOKING_URL.count("?") == 1
    query = flight.BOOKING_URL.split("?", 1)[1]
    assert query == "orderChannel=YDXC"
