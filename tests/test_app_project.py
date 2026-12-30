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
# 实时酒店 / 航班结果进产物
# --------------------------------------------------------------------------- #


def test_live_hotel_and_flight_results_become_artifacts():
    hotel = project.artifact_from_tool(
        "search_live_hotels",
        _content({"city": "杭州", "hotels": [{"name": "西湖边酒店", "price_per_night_cny": 468}]}),
    )
    assert hotel is not None
    assert hotel["kind"] == "stays" and hotel["title"] == "杭州"
    assert hotel["payload"]["hotels"][0]["name"] == "西湖边酒店"

    flight = project.artifact_from_tool(
        "search_live_flights",
        _content({"origin": "深圳", "destination": "杭州", "flights": [{"flight_no": "CZ3567"}]}),
    )
    assert flight is not None and flight["kind"] == "flights"
    # 空结果 / 报错不落产物（否则住宿页会挂在空表上）
    assert project.artifact_from_tool("search_live_hotels", _content({"city": "杭州", "hotels": []})) is None
    assert project.artifact_from_tool("search_live_hotels", _content({"error": "blocked"})) is None
    assert project.artifact_from_tool("search_live_flights", _content({"flights": []})) is None


# --------------------------------------------------------------------------- #
# 预算按同轮第一条建议酒店 / 班次更新
# --------------------------------------------------------------------------- #


def _budget_payload(**overrides):
    base = {
        "destination": "杭州",
        "days": 3,
        "travelers": 2,
        "nights": 2,
        "rooms": 1,
        "breakdown": {
            "lodging": 1560,
            "meals": 780,
            "local_transit": 270,
            "tickets": 540,
            "intercity_roundtrip": 1800,
        },
        "total": 4950,
        "per_person": 2475,
        "notes": ["住宿按估算"],
    }
    base.update(overrides)
    return base


def _live_hotels(name, nightly, *, rooms=1, nights=2, total=None):
    return {
        "kind": "stays",
        "title": "杭州",
        "payload": {
            "city": "杭州",
            "rooms": rooms,
            "nights": nights,
            "is_live": True,
            "hotels": [
                {
                    "name": name,
                    "price_per_night_cny": nightly,
                    "total_price_cny": total if total is not None else nightly * rooms * nights,
                }
            ],
        },
    }


def _trains(train_no, seat_price, *, seat="二等座"):
    return {
        "kind": "trains",
        "title": "杭州",
        "payload": {
            "from": "深圳",
            "to": "杭州",
            "trains": [
                {
                    "train_no": train_no,
                    "from_station": "深圳北",
                    "to_station": "杭州东",
                    "prices": {seat: f"￥{seat_price}"},
                }
            ],
        },
    }


def test_budget_uses_first_suggested_hotel_and_train_price():
    payload = _budget_payload()
    arts = [
        _live_hotels("西湖边酒店", 468),
        _trains("G2930", "538.5"),
    ]
    out = project.apply_budget_suggestions(payload, arts)

    # 住宿 = 468/晚 × 1 间 × 2 晚；往返交通 = 538.5/人 × 2 人 × 2（往返）
    assert out["breakdown"]["lodging"] == 936
    assert out["breakdown"]["intercity_roundtrip"] == 2154
    assert out["breakdown"]["meals"] == 780, "其余分项保持原估算"
    assert out["total"] == sum(out["breakdown"].values())
    assert out["per_person"] == round(out["total"] / 2)
    assert [a["key"] for a in out["adjustments"]] == ["lodging", "intercity_roundtrip"]
    hotel_adj, train_adj = out["adjustments"]
    assert hotel_adj["from"] == 1560 and hotel_adj["to"] == 936
    assert "西湖边酒店" in hotel_adj["basis"] and "468" in hotel_adj["basis"]
    assert train_adj["from"] == 1800 and train_adj["to"] == 2154
    assert "G2930" in train_adj["basis"] and "538.5" in train_adj["basis"]
    assert any("住宿已按第一条建议更新" in n for n in out["notes"])
    # 不改入参：原来的估算结果仍是原值
    assert payload["breakdown"]["lodging"] == 1560
    assert payload["total"] == 4950


def test_budget_takes_only_the_first_of_multiple_suggestions():
    arts = [
        {
            "kind": "stays",
            "payload": {
                "rooms": 1,
                "nights": 2,
                "hotels": [
                    {"name": "第一家", "price_per_night_cny": 468},
                    {"name": "第二家", "price_per_night_cny": 300},
                ],
            },
        },
        {
            "kind": "trains",
            "payload": {
                "trains": [
                    {"train_no": "G1", "prices": {"二等座": "￥538.5"}},
                    {"train_no": "G2", "prices": {"二等座": "￥400"}},
                ]
            },
        },
    ]
    out = project.apply_budget_suggestions(_budget_payload(), arts)
    assert out["breakdown"]["lodging"] == 468 * 2
    assert out["breakdown"]["intercity_roundtrip"] == 538.5 * 2 * 2
    assert "第一家" in out["adjustments"][0]["basis"]
    assert "G1" in out["adjustments"][1]["basis"]


def test_budget_prefers_tool_provided_prices_and_skips_those_keys():
    """模型在 estimate_budget 里显式传的建议价优先；只补还没定下来的项。"""
    payload = _budget_payload(
        breakdown={
            "lodging": 999,
            "meals": 780,
            "local_transit": 270,
            "tickets": 540,
            "intercity_roundtrip": 1800,
        },
        adjustments=[
            {"key": "lodging", "label": "住宿", "from": 1560, "to": 999,
             "basis": "按第一条建议酒店「指定酒店」￥500/晚 × 1 间 × 2 晚"}
        ],
    )
    out = project.apply_budget_suggestions(payload, [_live_hotels("另一家", 468), _trains("G2930", 538.5)])
    assert out["breakdown"]["lodging"] == 999, "已有 adjustments 的项不被产物覆盖"
    assert out["breakdown"]["intercity_roundtrip"] == 2154
    assert [a["key"] for a in out["adjustments"]] == ["lodging", "intercity_roundtrip"]


def test_budget_without_suggestions_is_left_untouched():
    payload = _budget_payload()
    out = project.apply_budget_suggestions(payload, [])
    assert out is payload
    # 只有没标价的附近搜索 / 无票价班次，也不算建议
    no_price = [
        {"kind": "lodging", "payload": {"results": [{"name": "某酒店", "status": "暂未查到对应报价"}]}},
        {"kind": "trains", "payload": {"trains": [{"train_no": "G9"}]}},
    ]
    assert project.apply_budget_suggestions(payload, no_price) is payload
    # 非预算结构 / 脏数据不崩
    assert project.apply_budget_suggestions({"foo": 1}, no_price) == {"foo": 1}
    assert project.apply_budget_suggestions(None, None) is None


def test_budget_uses_nearby_quote_and_scales_rooms():
    payload = _budget_payload(travelers=3, rooms=2, nights=2)
    arts = [
        {
            "kind": "lodging",
            "payload": {
                "rooms": 1,
                "nights": 2,
                "table_stage": "quoted",
                "results": [
                    {"name": "没报价的", "status": "暂未查到对应报价"},
                    {"name": "维也纳", "quote": {"price_per_night_cny": 350, "total_price_cny": 700}},
                    {"name": "后面的", "quote": {"price_per_night_cny": 200, "total_price_cny": 400}},
                ],
            },
        }
    ]
    out = project.apply_budget_suggestions(payload, arts)
    # 350/晚 × 2 间 × 2 晚（不是按 1 间的 total 700）
    assert out["breakdown"]["lodging"] == 350 * 2 * 2
    assert "维也纳" in out["adjustments"][0]["basis"]


def test_budget_matches_train_price_to_plan_intercity_suggestion():
    """plan_intercity 自己不带票价：按车次号对上同轮 search_train 的真实票价。"""
    arts = [
        {
            "kind": "route",
            "payload": {
                "mode": "rail",
                "option": {"code": "G2930", "from_station": "深圳北", "to_station": "杭州东"},
            },
        },
        _trains("G2930", "538.5"),
    ]
    out = project.apply_budget_suggestions(_budget_payload(), arts)
    assert out["breakdown"]["intercity_roundtrip"] == 538.5 * 2 * 2
    assert "G2930" in out["adjustments"][0]["basis"]
    assert "深圳北→杭州东" in out["adjustments"][0]["basis"]


def test_budget_prefers_plan_intercity_choice_over_raw_search_list():
    """同轮既有车次列表又有城际建议时，按建议的那趟算，不按列表第一趟。"""
    raw_list = {
        "kind": "trains",
        "payload": {
            "trains": [
                {
                    "train_no": "K3126",
                    "from_station": "深圳北",
                    "to_station": "杭州东",
                    "prices": {"二等座": "￥579.0"},
                },
                {
                    "train_no": "G270",
                    "from_station": "深圳北",
                    "to_station": "杭州东",
                    "prices": {"二等座": "￥775.0"},
                },
            ]
        },
    }
    chosen = {
        "kind": "route",
        "payload": {
            "mode": "rail",
            "option": {"code": "G270", "from_station": "深圳北", "to_station": "杭州东"},
        },
    }
    out = project.apply_budget_suggestions(_budget_payload(), [raw_list, chosen])
    assert out["breakdown"]["intercity_roundtrip"] == 775 * 2 * 2
    assert "G270" in out["adjustments"][0]["basis"]
    assert "K3126" not in out["adjustments"][0]["basis"]


def test_budget_flags_mock_hotel_price():
    arts = [
        {
            "kind": "stays",
            "payload": {
                "is_mock": True,
                "rooms": 1,
                "nights": 2,
                "hotels": [{"name": "模拟酒店", "nightly_from": 400}],
            },
        }
    ]
    out = project.apply_budget_suggestions(_budget_payload(), arts)
    assert out["breakdown"]["lodging"] == 800
    assert "演示价" in out["adjustments"][0]["basis"]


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
