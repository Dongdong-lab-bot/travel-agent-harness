"""投影层测试：出处怎么抽、产物怎么映射、一轮的用量怎么算。

这一层的失败不会让回答坏掉，只会让"来源"和"花费"两个面板出错 ——
正因为它**不显眼**，才必须有测试盯着。
"""

from __future__ import annotations

import json

from agent_harness.events import Event
from app import project


# --------------------------------------------------------------------------- #
# 出处
# --------------------------------------------------------------------------- #


def _content(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def test_search_results_become_citations():
    content = _content(
        {
            "results": [
                {"title": "故宫博物院", "url": "https://www.dpm.org.cn/", "snippet": "..."},
                {"title": "百度百科", "url": "https://baike.baidu.com/item/故宫", "snippet": "..."},
            ]
        }
    )
    items = project.citations_from_tool("search", content)
    assert [i["url"] for i in items] == [
        "https://www.dpm.org.cn/",
        "https://baike.baidu.com/item/故宫",
    ]
    assert items[0]["kind"] == "official"
    assert items[0]["title"] == "故宫博物院"


def test_booking_url_is_marked_as_booking():
    content = _content(
        {"hotels": [{"name": "某某酒店", "booking_url": "https://hotels.ctrip.com/x"}]}
    )
    items = project.citations_from_tool("search_hotels", content)
    assert items[0]["kind"] == "booking"


def test_origin_of_a_photo_is_not_a_citation():
    """图床地址有防盗链、会过期，点开经常 403 —— 契约 6.5 明确不进来源面板。"""
    content = _content(
        {
            "photos": [
                {
                    "origin": "https://img.example/gugong.jpg",
                    "markdown": "![故宫](/assets/spots/abc.jpg)",
                }
            ]
        }
    )
    assert project.citations_from_tool("spot_photos", content) == []


def test_citations_are_deduped_and_capped():
    many = [{"title": str(i), "url": f"https://x.example/{i}"} for i in range(60)]
    many.append({"title": "dup", "url": "https://x.example/0"})
    items = project.citations_from_tool("search", _content({"results": many}))
    assert len(items) == project.MAX_CITATIONS
    assert len({i["url"] for i in items}) == len(items)


def test_plain_text_result_yields_nothing_instead_of_guessing():
    assert project.citations_from_tool("calculator", "12345") == []


# --------------------------------------------------------------------------- #
# 产物
# --------------------------------------------------------------------------- #


def test_itinerary_tool_becomes_an_itinerary_artifact():
    art = project.artifact_from_tool(
        "plan_itinerary",
        _content({"destination": "深圳", "days": 2, "itinerary": [{"day": 1}]}),
    )
    assert art["kind"] == "itinerary"
    assert art["title"] == "深圳"
    assert art["payload"]["days"] == 2


def test_an_unknown_tool_has_no_tab():
    assert project.artifact_from_tool("calculator", _content({"result": 3})) is None


def test_a_failed_tool_never_becomes_an_artifact():
    """失败的工具结果是错误对象，当成产物存进去会让选项卡显示一堆空壳。"""
    assert project.artifact_from_tool(
        "plan_itinerary", _content({"error": "ItineraryError"}), is_error=True
    ) is None


def test_transit_without_geometry_is_marked_in_the_artifact_only():
    """几何落库失败要留下痕迹，但**只留在产物里**。

    模型已经读过这份 JSON，多一个字段只会让它照着念；而前端必须能区分
    "这次没存下"（可重试）与"老产物当时就没存"（只能重排）——两者提示不同。
    """
    art = project.artifact_from_tool(
        "plan_route",
        _content({"mode": "transit", "segments": [{"kind": "walk"}]}),
    )
    assert art["payload"]["geometry_missing"] is True


def test_transit_with_geometry_is_not_marked():
    art = project.artifact_from_tool(
        "plan_route",
        _content({"mode": "transit", "geometry_key": "transit|transit|a|b|deadbeef1234"}),
    )
    assert "geometry_missing" not in art["payload"]


def test_driving_route_is_never_marked():
    """驾车/步行本来就不带产物几何（走 ``/api/route_path``），不算缺失。"""
    art = project.artifact_from_tool(
        "plan_route", _content({"mode": "driving", "distance_meters": 1200})
    )
    assert "geometry_missing" not in art["payload"]


# --------------------------------------------------------------------------- #
# 一轮的用量
# --------------------------------------------------------------------------- #


def _llm(prompt, completion, ms):
    return Event(
        type="llm_response",
        step=1,
        payload={
            "usage": {"prompt_tokens": prompt, "completion_tokens": completion},
            "llm_ms": ms,
        },
    )


def _tool(name, ms, ok=True):
    return Event(
        type="tool_result",
        step=1,
        payload={"name": name, "elapsed_ms": ms, "is_error": not ok},
    )


def test_accumulator_sums_across_multiple_round_trips():
    acc = project.RunAccumulator()
    acc.on_event(_llm(100, 20, 800))
    acc.on_event(_tool("search", 1200))
    acc.on_event(_llm(150, 30, 900))
    acc.on_event(_tool("plan_itinerary", 40))

    meta = acc.meta(run_id="r_1", total_ms=3000)
    assert meta["tokens"] == {"prompt": 250, "completion": 50, "total": 300}
    assert meta["thinking_ms"] == 1700
    assert meta["tool_ms"] == 1240
    assert meta["total_ms"] == 3000
    assert [t["name"] for t in meta["tools"]] == ["search", "plan_itinerary"]


def test_query_stats_keep_counts_and_safe_reasons():
    acc = project.RunAccumulator()
    hotel = _tool("search_nearby_prices", 32)
    hotel.payload["content"] = json.dumps({"results": [{"quote": {"amount": 100}}, {}]})
    acc.on_event(hotel)
    poi = _tool("poi_info", 15, False)
    poi.payload["content"] = json.dumps({"error": "PoiInfoSearchFailed: secret"})
    acc.on_event(poi)
    meta = acc.meta(run_id="sample")
    assert meta["tool_ms"] == 47
    assert meta["tools"][0]["matched"] == 1
    assert meta["tools"][0]["candidates"] == 2
    assert meta["tools"][1]["reason"] == "景点搜索失败"
    assert "secret" not in str(meta)


def test_cost_is_not_invented_when_no_price_is_configured():
    """单价没配就只报 token，不报钱 —— 给个假金额比不给更糟。"""
    acc = project.RunAccumulator()
    acc.on_event(_llm(1_000_000, 0, 10))
    assert acc.cost()["priced"] is False


def test_cost_follows_the_configured_unit_price():
    acc = project.RunAccumulator(price_in_per_m=2.0, price_out_per_m=8.0)
    acc.on_event(_llm(1_000_000, 500_000, 10))
    cost = acc.cost()
    assert cost["priced"] is True
    assert cost["amount"] == 6.0  # 2*1 + 8*0.5


def test_sources_are_counted_once_per_citation():
    acc = project.RunAccumulator()
    content = _content({"results": [{"url": "https://a/1"}, {"url": "https://b/2"}]})
    citations = project.citations_from_tool("search", content)
    acc.on_event(_tool("search", 10), citations=citations)
    assert acc.meta(run_id="r")["sources"] == 2


def test_an_error_event_is_recorded_but_does_not_raise():
    acc = project.RunAccumulator()
    acc.on_event(Event(type="error", step=2, payload={"message": "LLMError: timeout"}))
    assert acc.meta(run_id="r")["error"] == "LLMError: timeout"
