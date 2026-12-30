"""旅游工具箱（阶段四）的离线测试。

**全程不联网、不需要 API Key**：所有网络出口替换成假对象。
覆盖三类东西：

1. 纯函数 —— WMO 代码翻译、城市单价匹配、预算计算、抽句、行程编排；
2. 请求组装 —— 尤其锁住"**不把 amount 传给 Frankfurter**"这个真实踩过的坑
   （带了 amount 时它返回的是换算后的金额，当作汇率用会算错两个数量级）；
3. 错误路径 —— 未知城市、未知币种、HTTP 错误、网络异常、参数钳制，
   全部要求"返回错误 JSON、不抛异常"。
"""

from __future__ import annotations

import json

import pytest

from agent_harness.tools import travel

# ----------------------------------------------------------------------
# 假对象
# ----------------------------------------------------------------------


class FakeResponse:
    def __init__(
        self,
        payload: dict | None = None,
        status_code: int = 200,
        text: str = "",
    ):
        self._payload = payload
        self.status_code = status_code
        self.text = text or (json.dumps(payload) if payload is not None else "")

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeSession:
    """按 url 片段路由的假 Session。路由值为 FakeResponse 或异常实例。"""

    def __init__(self, routes: list[tuple[str, object]]):
        self.routes = routes
        self.calls: list[dict] = []

    def get(self, url: str, params: dict | None = None, timeout=None):
        self.calls.append({"url": url, "params": dict(params or {}), "timeout": timeout})
        for fragment, behavior in self.routes:
            if fragment in url:
                if isinstance(behavior, Exception):
                    raise behavior
                return behavior
        raise AssertionError(f"未预置该 url 的响应: {url}")


def _load(text: str) -> dict:
    return json.loads(text)


def geocode_payload(name: str = "杭州") -> dict:
    return {
        "results": [
            {
                "name": name,
                "latitude": 30.29365,
                "longitude": 120.16142,
                "country": "中国",
                "admin1": "浙江",
                "timezone": "Asia/Shanghai",
            }
        ]
    }


def forecast_payload(codes: list[int] | None = None) -> dict:
    codes = codes or [3, 61, 0]
    days = len(codes)
    return {
        "timezone": "Asia/Shanghai",
        "daily": {
            "time": [f"2026-10-{13 + i:02d}" for i in range(days)],
            "weather_code": codes,
            "temperature_2m_max": [28.0] * days,
            "temperature_2m_min": [17.0] * days,
            "precipitation_probability_max": [10] * days,
        },
    }


def _patch_weather(monkeypatch, routes: list[tuple[str, object]]) -> FakeSession:
    session = FakeSession(routes)
    monkeypatch.setattr(travel, "build_session", lambda: session)
    return session


# ----------------------------------------------------------------------
# 1) 纯函数：WMO 天气代码
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (0, "晴"),
        (3, "阴"),
        (61, "小雨"),
        (95, "雷阵雨"),
    ],
)
def test_wmo_to_chinese_known_codes(code, expected):
    assert travel.wmo_to_chinese(code) == expected


def test_wmo_to_chinese_unknown_code_is_descriptive():
    """未知代码要说清是"未知 + 代码几"，不能让模型以为是"晴"。"""
    assert travel.wmo_to_chinese(999) == "未知（代码 999）"


@pytest.mark.parametrize("bad", [None, "abc", ""])
def test_wmo_to_chinese_bad_input(bad):
    assert travel.wmo_to_chinese(bad) == "未知"


# ----------------------------------------------------------------------
# 2) 纯函数：城市匹配与档位
# ----------------------------------------------------------------------


def test_match_city_exact():
    key, cost, matched = travel.match_city("杭州")
    assert matched is True
    assert key == "杭州"
    assert cost["lodging_night"] == travel.CITY_COSTS["杭州"]["lodging_night"]


def test_match_city_tolerates_admin_suffix():
    assert travel.match_city("杭州市")[2] is True


def test_match_city_maps_hongkong_alias():
    """香港/澳门/台北是中国城市，用简称也要能命中。"""
    assert travel.match_city("香港")[0] == "中国香港"
    assert travel.match_city("澳门")[0] == "中国澳门"
    assert travel.match_city("Macau")[0] == "中国澳门"


def test_match_city_unknown_falls_back_to_default():
    key, cost, matched = travel.match_city("某个没收录的小县城")
    assert matched is False
    assert cost == travel._DEFAULT_COST, "未收录城市要用通用基准，而不是报错"


def test_match_city_empty():
    assert travel.match_city("   ")[2] is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("economy", "economy"),
        ("经济", "economy"),
        ("budget", "economy"),
        ("comfort", "comfort"),
        ("豪华", "luxury"),
        ("LUXURY", "luxury"),
    ],
)
def test_resolve_level_aliases(raw, expected):
    key, factor, known = travel.resolve_level(raw)
    assert key == expected
    assert known is True
    assert factor == travel.LEVEL_FACTORS[expected]


def test_resolve_level_reports_unknown():
    """无法识别的档位必须自报"不认识"，不能静默当成舒适档。"""
    key, factor, known = travel.resolve_level("超级豪华")
    assert key == "comfort"
    assert known is False


# ----------------------------------------------------------------------
# 3) 纯函数：预算计算
# ----------------------------------------------------------------------


def test_estimate_cost_totals_are_consistent():
    result = travel.estimate_cost("杭州", 3, 3, "comfort")
    assert result["total"] == sum(result["breakdown"].values())
    assert result["per_person"] == round(result["total"] / 3)
    assert result["nights"] == 2, "3 天应为 2 晚"
    assert result["rooms"] == 2, "3 人按 2 人一间应开 2 间房"


def test_estimate_cost_intercity_not_scaled_by_level():
    """机票/高铁不因住宿档次而变 —— 这是刻意的设计取舍。"""
    cheap = travel.estimate_cost("杭州", 3, 2, "economy")
    rich = travel.estimate_cost("杭州", 3, 2, "luxury")
    assert cheap["breakdown"]["intercity_roundtrip"] == rich["breakdown"]["intercity_roundtrip"]
    assert cheap["total"] < rich["total"], "其余项目应随档位变化"


def test_estimate_cost_economy_is_cheaper_than_luxury():
    cheap = travel.estimate_cost("杭州", 3, 3, "economy")
    rich = travel.estimate_cost("杭州", 3, 3, "luxury")
    assert cheap["breakdown"]["lodging"] < rich["breakdown"]["lodging"]


def test_estimate_cost_unknown_city_adds_note():
    result = travel.estimate_cost("没收录的地方", 2, 2)
    assert result["matched"] is False
    assert any("未收录" in note for note in result["notes"])


def test_estimate_cost_unknown_level_adds_note():
    result = travel.estimate_cost("杭州", 3, 2, "超级豪华")
    assert any("无法识别" in note for note in result["notes"])


def test_estimate_budget_clamps_day_and_traveler(registry):
    payload = _load(
        registry.execute(
            "estimate_budget",
            {"destination": "杭州", "days": 999, "travelers": 0},
        )
    )
    assert payload["days"] == 30, "天数应被钳到上限"
    assert payload["travelers"] == 1, "人数应被钳到下限"


def test_estimate_budget_rejects_empty_destination(registry):
    payload = _load(registry.execute("estimate_budget", {"destination": "  ", "days": 3, "travelers": 2}))
    assert "error" in payload


def test_estimate_budget_returns_json_string(registry):
    out = registry.execute("estimate_budget", {"destination": "杭州", "days": 3, "travelers": 3})
    assert isinstance(out, str)
    assert _load(out)["currency"] == "CNY"


def test_estimate_cost_uses_suggested_hotel_and_transport_prices():
    """给了第一条建议酒店/班次真实价：替换住宿与往返交通并写清依据。"""
    base = travel.estimate_cost("杭州", 3, 2, "comfort")
    assert base["adjustments"] == []
    out = travel.estimate_cost(
        "杭州", 3, 2, "comfort",
        hotel_nightly=468, hotel_name="西湖边酒店",
        transport_price="￥538.5", transport_label="G2930 二等座",
    )
    assert out["breakdown"]["lodging"] == 468 * out["rooms"] * out["nights"]
    assert out["breakdown"]["intercity_roundtrip"] == round(538.5 * 2 * 2)
    assert out["breakdown"]["meals"] == base["breakdown"]["meals"]
    assert out["total"] == sum(out["breakdown"].values())
    assert out["per_person"] == round(out["total"] / 2)
    assert [a["key"] for a in out["adjustments"]] == ["lodging", "intercity_roundtrip"]
    assert "西湖边酒店" in out["adjustments"][0]["basis"]
    assert "G2930 二等座" in out["adjustments"][1]["basis"]
    assert any("已按第一条建议更新" in n for n in out["notes"])


def test_estimate_cost_ignores_unusable_overrides():
    base = travel.estimate_cost("杭州", 3, 2, "comfort")
    for bad in (None, "", "abc", 0, -5, True):
        out = travel.estimate_cost("杭州", 3, 2, "comfort", hotel_nightly=bad, transport_price=bad)
        assert out["breakdown"] == base["breakdown"]
        assert out["adjustments"] == []


def test_estimate_budget_forwards_suggestion_prices(registry):
    out = _load(registry.execute(
        "estimate_budget",
        {
            "destination": "杭州", "days": 3, "travelers": 2, "level": "comfort",
            "hotel_nightly": 468, "hotel_name": "西湖边酒店",
            "transport_price": 538.5, "transport_label": "G2930 二等座",
        },
    ))
    assert out["breakdown"]["lodging"] == 936
    assert out["breakdown"]["intercity_roundtrip"] == 2154
    assert len(out["adjustments"]) == 2


# ----------------------------------------------------------------------
# 4) 纯函数：抽句
# ----------------------------------------------------------------------

POI_TEXT = (
    "灵隐寺门票 45 元，飞来峰景区门票 45 元。"
    "一、景区开放时间 06:30-18:00。"
    "寺内香花券 30 元，无需预约。"
    "这里风景非常优美，适合散步。"
    "建议早上前往，避开人流高峰。"
)


def test_extract_facts_keeps_key_sentences():
    facts = travel.extract_facts(POI_TEXT)
    joined = " ".join(facts)
    assert "门票" in joined
    assert "开放时间" in joined
    assert "建议" in joined


def test_extract_facts_drops_irrelevant_sentences():
    facts = travel.extract_facts(POI_TEXT)
    assert not any("风景非常优美" in fact for fact in facts)


def test_extract_facts_deduplicates():
    facts = travel.extract_facts("门票 45 元。门票 45 元。")
    assert len(facts) == 1


def test_extract_facts_respects_limit():
    text = "。".join(f"门票 {i} 元" for i in range(50)) + "。"
    assert len(travel.extract_facts(text, limit=5)) == 5


def test_extract_facts_truncates_long_sentence():
    long_sentence = "门票" + "很" * 500 + "。"
    facts = travel.extract_facts(long_sentence, max_chars=50)
    assert len(facts[0]) <= 51, "超长句子应被截断，避免一条就吃满上下文"


def test_extract_facts_on_empty_text():
    assert travel.extract_facts("") == []


def test_extract_facts_splits_on_newlines():
    facts = travel.extract_facts("门票 45 元\n交通 地铁 3 号线")
    assert len(facts) == 2


# ----------------------------------------------------------------------
# 5) 纯函数：行程编排
# ----------------------------------------------------------------------


def test_build_plan_creates_one_entry_per_day():
    plan = travel.build_plan("杭州", 3, ["自然"], "balanced", ["西湖"])
    assert len(plan["itinerary"]) == 3
    assert [day["day"] for day in plan["itinerary"]] == [1, 2, 3]


def test_build_plan_every_day_has_three_slots():
    plan = travel.build_plan("杭州", 2)
    for day in plan["itinerary"]:
        assert set(day["slots"]) == {"morning", "afternoon", "evening"}


def test_build_plan_pace_zero_slots():
    """紧凑与轻松节奏的槽位数不同，这是 pace 参数的实际作用。"""
    relaxed = travel.build_plan("杭州", 1, None, "relaxed")
    intensive = travel.build_plan("杭州", 1, None, "intensive")
    total = lambda plan: sum(len(v) for v in plan["itinerary"][0]["slots"].values())  # noqa: E731
    assert total(relaxed) < total(intensive)


def test_build_plan_assigns_must_see_in_order():
    plan = travel.build_plan("杭州", 1, None, "relaxed", ["灵隐寺", "西湖", "宋城"])
    day = plan["itinerary"][0]["slots"]
    assert day["morning"] == ["灵隐寺"]
    assert day["afternoon"] == ["西湖"]
    assert day["evening"] == ["宋城"]


def test_build_plan_spreads_must_see_across_days():
    """3 个点 / 2 天：不能把三个全堆在第一天、让第二天整天空着。

    用户看到"第二天全是自由安排"就等于没排 —— 所以按剩余天数均分。
    """
    plan = travel.build_plan("深圳", 2, ["海滨"], "balanced", ["深圳湾公园", "海上世界", "莲花山公园"])
    per_day = [
        [n for slot in day["slots"].values() for n in slot if "自由安排" not in n]
        for day in plan["itinerary"]
    ]
    assert all(per_day), per_day  # 每天都至少排进一个真实地点
    assert sorted(n for names in per_day for n in names) == ["海上世界", "深圳湾公园", "莲花山公园"]
    assert per_day[0] == ["深圳湾公园", "海上世界"]  # 顺序仍然是用户给的优先级


def test_build_plan_reports_unplaced_places():
    """排不下的地点不能悄悄丢掉，要交回给模型；但不要说成「没排进日程」让用户取舍。"""
    plan = travel.build_plan("杭州", 1, None, "relaxed", ["A", "B", "C", "D", "E"])
    assert plan["unplaced"] == ["D", "E"]
    assert any("以下候选这次未编入" in note for note in plan["notes"])
    assert not any("请与用户确认是否延长天数" in note for note in plan["notes"])


def test_build_plan_themes_cycle_through_interests():
    plan = travel.build_plan("杭州", 3, ["自然", "美食"])
    assert [day["theme"] for day in plan["itinerary"]] == ["自然", "美食", "自然"]


def test_build_plan_day_themes_take_priority():
    """模型给的每日标题必须优先于 interests 轮转，且一天一个。"""
    plan = travel.build_plan(
        "深圳",
        3,
        ["自然"],
        day_themes=["福田城市中轴", "海湾与文艺", "老城烟火"],
    )
    assert [day["theme"] for day in plan["itinerary"]] == [
        "福田城市中轴",
        "海湾与文艺",
        "老城烟火",
    ]


def test_build_plan_day_themes_fall_back_when_missing():
    """标题少给/给空串的天回退到 interests 轮转，再没有才是「综合」。"""
    plan = travel.build_plan(
        "杭州",
        4,
        ["自然", "美食"],
        day_themes=["西湖漫步", ""],
    )
    assert [day["theme"] for day in plan["itinerary"]] == [
        "西湖漫步",
        "美食",
        "自然",
        "美食",
    ]
    plain = travel.build_plan("杭州", 2, None, day_themes=["", "  "])
    assert [day["theme"] for day in plain["itinerary"]] == ["综合", "综合"]


def test_plan_itinerary_accepts_day_themes(registry):
    payload = _load(
        registry.execute(
            "plan_itinerary",
            {
                "destination": "深圳",
                "days": 2,
                "day_themes": ["福田城市中轴", "老城烟火"],
                "must_see": ["市民中心", "东门老街"],
            },
        )
    )
    assert [day["theme"] for day in payload["itinerary"]] == ["福田城市中轴", "老城烟火"]


def test_build_plan_without_must_see_leaves_placeholders():
    plan = travel.build_plan("杭州", 1, ["亲子"], "relaxed")
    assert "自由安排" in plan["itinerary"][0]["slots"]["morning"][0]
    assert any("must_see" in note for note in plan["notes"])


@pytest.mark.parametrize(("raw", "expected"), [("轻松", "relaxed"), ("特种兵", "intensive"), ("适中", "balanced"), ("???", "balanced")])
def test_resolve_pace(raw, expected):
    assert travel.resolve_pace(raw) == expected


def test_plan_itinerary_clamps_days(registry):
    payload = _load(registry.execute("plan_itinerary", {"destination": "杭州", "days": 99}))
    assert payload["days"] == 15


def test_plan_itinerary_rejects_empty_destination(registry):
    assert "error" in _load(registry.execute("plan_itinerary", {"destination": " ", "days": 3}))


# ----------------------------------------------------------------------
# 5b) 交通约束行程（真实车次/航班时刻 -> 撤掉装不下的时段）
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("00:00", 0), ("9:05", 9 * 60 + 5), ("11:30", 11 * 60 + 30), ("23:59", 23 * 60 + 59)],
)
def test_parse_hhmm_accepts_h_mm_and_hh_mm(raw, expected):
    assert travel.parse_hhmm(raw) == expected


@pytest.mark.parametrize(
    "raw", ["25:00", "11:60", "下午三点", "1130", "", "11:30:00", None, 1130]
)
def test_parse_hhmm_rejects_anything_ambiguous(raw):
    """**故意不猜**：行程表差 12 小时是灾难，宁可让调用方重传。

    ``"1:30"`` 不猜是下午、``"1130"`` 不猜是 11:30 —— 只认带冒号的 24 小时制。
    """
    with pytest.raises(ValueError):
        travel.parse_hhmm(raw)


def test_usable_segments_without_transport_keeps_everything():
    usable, cuts = travel.usable_segments()
    assert usable == ["morning", "afternoon", "evening"]
    assert cuts == {}


def test_usable_segments_drops_morning_when_arriving_late():
    """11:30 抵达 + 90 分钟落地进城 = 13:00 才能开始，上午整段没了。"""
    usable, cuts = travel.usable_segments(arrive_minutes=travel.parse_hhmm("11:30"))
    assert "morning" not in usable
    assert usable == ["afternoon", "evening"]
    assert "morning" in cuts
    assert "11:30" in cuts["morning"]


def test_usable_segments_drops_tail_when_leaving_early():
    """14:00 出发、要提前 90 分钟到站 => 12:30 就得走，下午和晚上都排不了。"""
    usable, cuts = travel.usable_segments(depart_minutes=travel.parse_hhmm("14:00"))
    assert usable == ["morning"]
    assert set(cuts) == {"afternoon", "evening"}
    assert "14:00" in cuts["afternoon"]


def test_usable_segments_night_arrival_leaves_nothing():
    usable, cuts = travel.usable_segments(arrive_minutes=travel.parse_hhmm("22:40"))
    assert usable == []
    assert set(cuts) == {"morning", "afternoon", "evening"}


def test_usable_segments_same_day_round_trip_keeps_only_afternoon():
    """当天往返：两头的约束要**同时**生效，不是互相覆盖。"""
    usable, _ = travel.usable_segments(
        arrive_minutes=travel.parse_hhmm("11:30"),
        depart_minutes=travel.parse_hhmm("18:00"),
    )
    assert usable == ["afternoon"]


def test_usable_segments_too_tight_round_trip_leaves_nothing():
    usable, cuts = travel.usable_segments(
        arrive_minutes=travel.parse_hhmm("11:30"),
        depart_minutes=travel.parse_hhmm("13:00"),
    )
    assert usable == []
    assert len(cuts) == 3


def test_build_plan_day1_morning_is_empty_when_arriving_late():
    plan = travel.build_plan(
        "上海", 3, None, "relaxed", ["外滩", "豫园"],
        arrive_minutes=travel.parse_hhmm("11:30"),
    )
    day1 = plan["itinerary"][0]
    assert day1["slots"]["morning"] == []  # 空 = 排不了，不是"还没排"
    assert "morning" in day1["cuts"]
    assert "11:30" in day1["cuts"]["morning"]


def test_build_plan_last_day_drops_afternoon_and_evening():
    plan = travel.build_plan(
        "上海", 3, None, "relaxed", ["外滩"],
        depart_minutes=travel.parse_hhmm("14:00"),
    )
    last = plan["itinerary"][-1]
    assert last["slots"]["afternoon"] == []
    assert last["slots"]["evening"] == []
    assert set(last["cuts"]) == {"afternoon", "evening"}


def test_build_plan_middle_days_ignore_transport():
    """交通只约束首尾两天 —— 中间几天不该被误伤。"""
    plan = travel.build_plan(
        "上海", 3, None, "balanced", ["外滩"],
        arrive_minutes=travel.parse_hhmm("11:30"),
        depart_minutes=travel.parse_hhmm("14:00"),
    )
    middle = plan["itinerary"][1]
    assert "cuts" not in middle
    assert all(middle["slots"][s] for s in ("morning", "afternoon", "evening"))


def test_build_plan_without_transport_is_unchanged():
    """向后兼容：不传时刻时，返回里**不该**多出 transport 键。"""
    plan = travel.build_plan("杭州", 2, None, "balanced", ["西湖"])
    assert "transport" not in plan
    assert "cuts" not in plan["itinerary"][0]


def test_build_plan_transport_block_records_what_was_applied():
    plan = travel.build_plan(
        "上海", 2, None, "balanced", ["外滩"],
        arrive_minutes=travel.parse_hhmm("11:30"),
        depart_minutes=travel.parse_hhmm("14:00"),
    )
    assert plan["transport"]["arrive_time"] == "11:30"
    assert plan["transport"]["depart_time"] == "14:00"
    assert plan["transport"]["arrival_buffer_minutes"] == travel._ARRIVAL_BUFFER_MINUTES


def test_build_plan_never_silently_drops_must_see_when_transport_cuts_slots():
    """撤掉时段**不等于**把地点丢掉 —— 排不下的必须进 unplaced 交回给模型。

    这是"合法的空"和"东西丢了"的区别，必须有用例守着。
    """
    spots = ["A", "B", "C", "D", "E", "F", "G"]
    plan = travel.build_plan(
        "上海", 3, None, "balanced", spots,
        arrive_minutes=travel.parse_hhmm("11:30"),
        depart_minutes=travel.parse_hhmm("14:00"),
    )
    placed = [
        name
        for day in plan["itinerary"]
        for slot in day["slots"].values()
        for name in slot
        if name in spots
    ]
    assert sorted(placed + plan["unplaced"]) == sorted(spots)
    assert len(placed) == len(set(placed))  # 一个地点不能排两次


def test_build_plan_warns_when_a_day_has_no_usable_slot():
    plan = travel.build_plan(
        "上海", 2, None, "balanced", ["外滩"],
        arrive_minutes=travel.parse_hhmm("22:40"),
    )
    assert any("没有可用时段" in note for note in plan["notes"])


def test_plan_itinerary_accepts_arrive_and_depart_time(registry):
    payload = _load(
        registry.execute(
            "plan_itinerary",
            {
                "destination": "上海",
                "days": 3,
                "must_see": ["外滩", "豫园"],
                "arrive_time": "11:30",
                "depart_time": "14:00",
            },
        )
    )
    assert payload["transport"]["arrive_time"] == "11:30"
    assert payload["itinerary"][0]["slots"]["morning"] == []
    assert payload["itinerary"][-1]["slots"]["evening"] == []


@pytest.mark.parametrize("bad", ["25:00", "下午三点", "11:60"])
def test_plan_itinerary_returns_error_json_for_bad_time(registry, bad):
    """非法时刻要**转成错误 JSON**（不抛异常），让模型有机会重传。"""
    payload = _load(
        registry.execute("plan_itinerary", {"destination": "上海", "days": 2, "arrive_time": bad})
    )
    assert "ItineraryError" in payload["error"]


def test_plan_itinerary_schema_documents_transport_params(registry):
    params = registry.get("plan_itinerary").parameters
    props = params["properties"]
    assert props["arrive_time"]["type"] == "string"
    assert props["depart_time"]["type"] == "string"
    # 交通是**可选**的：不能因为加了它就让老调用方（只传 destination/days）失败。
    assert params["required"] == ["destination", "days"]
    # 参数的说明必须点明"来自真实工具"，否则模型会自己编一个时刻传进来。
    assert "search_train" in props["arrive_time"]["description"]
    assert "search_train" in props["depart_time"]["description"]


# ----------------------------------------------------------------------
# 6) get_weather：请求组装与错误路径
# ----------------------------------------------------------------------


def test_get_weather_returns_forecast_rows(monkeypatch):
    _patch_weather(
        monkeypatch,
        [
            ("geocoding-api", FakeResponse(geocode_payload())),
            ("/v1/forecast", FakeResponse(forecast_payload([3, 61, 0]))),
        ],
    )
    payload = _load(travel.get_weather("杭州", 3))
    assert payload["days"] == 3
    assert payload["forecast"][0]["weather"] == "阴"
    assert payload["forecast"][1]["weather"] == "小雨"
    assert payload["timezone"] == "Asia/Shanghai"


def test_get_weather_includes_attribution(monkeypatch):
    """Open-Meteo 是 CC BY 4.0，署名必须随结果一起回传。"""
    _patch_weather(
        monkeypatch,
        [
            ("geocoding-api", FakeResponse(geocode_payload())),
            ("/v1/forecast", FakeResponse(forecast_payload())),
        ],
    )
    payload = _load(travel.get_weather("杭州"))
    assert "Open-Meteo" in payload["attribution"]


def test_get_weather_flags_rainy_days(monkeypatch):
    _patch_weather(
        monkeypatch,
        [
            ("geocoding-api", FakeResponse(geocode_payload())),
            ("/v1/forecast", FakeResponse(forecast_payload([0, 61, 80]))),
        ],
    )
    payload = _load(travel.get_weather("杭州", 3))
    assert len(payload["rainy_days"]) == 2
    assert payload["forecast"][0]["wet"] is False
    assert "advice" in payload


def test_get_weather_passes_weekday_name(monkeypatch):
    _patch_weather(
        monkeypatch,
        [
            ("geocoding-api", FakeResponse(geocode_payload())),
            ("/v1/forecast", FakeResponse(forecast_payload([0]))),
        ],
    )
    # 2026-10-13 是周二
    assert _load(travel.get_weather("杭州", 1))["forecast"][0]["weekday"] == "周二"


def test_get_weather_clamps_days_in_request(monkeypatch):
    session = _patch_weather(
        monkeypatch,
        [
            ("geocoding-api", FakeResponse(geocode_payload())),
            ("/v1/forecast", FakeResponse(forecast_payload())),
        ],
    )
    travel.get_weather("杭州", 999)
    forecast_params = [c["params"] for c in session.calls if "/v1/forecast" in c["url"]][0]
    assert forecast_params["forecast_days"] == travel.DEFAULT_MAX_FORECAST_DAYS


def test_get_weather_unknown_location(monkeypatch):
    _patch_weather(monkeypatch, [("geocoding-api", FakeResponse({"results": []}))])
    payload = _load(travel.get_weather("不存在的地方"))
    assert payload["error"] == "WeatherError: unknown location"
    assert payload["hint"]


def test_get_weather_geocode_http_error(monkeypatch):
    _patch_weather(monkeypatch, [("geocoding-api", FakeResponse(None, status_code=503))])
    assert "error" in _load(travel.get_weather("杭州"))


def test_get_weather_forecast_http_error(monkeypatch):
    _patch_weather(
        monkeypatch,
        [
            ("geocoding-api", FakeResponse(geocode_payload())),
            ("/v1/forecast", FakeResponse(None, status_code=500)),
        ],
    )
    payload = _load(travel.get_weather("杭州"))
    assert "error" in payload
    assert "forecast failed" in payload["error"]


def test_get_weather_network_exception_returns_error(monkeypatch):
    _patch_weather(monkeypatch, [("geocoding-api", ConnectionError("proxy refused"))])
    payload = _load(travel.get_weather("杭州"))
    assert "error" in payload


def test_get_weather_non_json_response_returns_error(monkeypatch):
    _patch_weather(monkeypatch, [("geocoding-api", FakeResponse(None, text="<html>gateway</html>"))])
    assert "InvalidJSON" in _load(travel.get_weather("杭州"))["error"]


def test_get_weather_empty_location():
    assert "error" in _load(travel.get_weather("  "))


def _hourly_payload(date: str = "2026-10-13") -> dict:
    """24 小时逐小时数据：上午小雨/下午阴/晚上晴，温度与降水随小时变化。"""
    times = [f"{date}T{h:02d}:00" for h in range(24)]
    codes: list[int] = []
    temps: list[float] = []
    rains: list[int] = []
    for hour in range(24):
        if 6 <= hour < 12:
            codes.append(61)
            rains.append(80 if hour == 10 else 30)
        elif 12 <= hour < 18:
            codes.append(3)
            rains.append(20 if hour == 15 else 5)
        else:
            codes.append(0)
            rains.append(5)
        temps.append(18.0 + hour * 0.1)
    return {
        "hourly": {
            "time": times,
            "weather_code": codes,
            "temperature_2m": temps,
            "precipitation_probability": rains,
        }
    }


def test_get_weather_requests_hourly_and_builds_time_slot_weather(monkeypatch):
    payload = forecast_payload([61])
    payload.update(_hourly_payload("2026-10-13"))
    session = _patch_weather(
        monkeypatch,
        [("geocoding-api", FakeResponse(geocode_payload())), ("/v1/forecast", FakeResponse(payload))],
    )
    weather = _load(travel.get_weather("杭州", 1))
    forecast_params = [c["params"] for c in session.calls if "/v1/forecast" in c["url"]][0]
    assert "hourly" in forecast_params and "weather_code" in forecast_params["hourly"]
    slots = weather["forecast"][0]["slots"]
    assert slots["morning"]["weather"] == "小雨" and slots["morning"]["wet"] is True
    assert slots["morning"]["precip_prob"] == 80
    assert slots["morning"]["temp"] == 19  # 代表小时 9 点：18.9℃ 取整
    assert slots["afternoon"]["weather"] == "阴" and slots["afternoon"]["wet"] is False
    assert slots["afternoon"]["precip_prob"] == 20
    assert slots["evening"]["weather"] == "晴" and slots["evening"]["wet"] is False


def test_get_weather_without_hourly_has_no_slots(monkeypatch):
    _patch_weather(
        monkeypatch,
        [("geocoding-api", FakeResponse(geocode_payload())), ("/v1/forecast", FakeResponse(forecast_payload([0])))],
    )
    forecast = _load(travel.get_weather("杭州", 1))["forecast"][0]
    assert forecast["weather"] == "晴"
    assert "slots" not in forecast  # 没有逐小时数据就不编分时段天气


# ----------------------------------------------------------------------
# 7) convert_currency
# ----------------------------------------------------------------------


def _patch_currency(monkeypatch, behavior) -> FakeSession:
    session = FakeSession([("frankfurter", behavior)])
    monkeypatch.setattr(travel, "build_session", lambda: session)
    return session


def test_convert_currency_multiplies_rate_by_amount(monkeypatch):
    _patch_currency(
        monkeypatch,
        FakeResponse({"amount": 1.0, "base": "JPY", "date": "2026-10-12", "rates": {"CNY": 0.0422}}),
    )
    payload = _load(travel.convert_currency(20000, "JPY", "CNY"))
    assert payload["rate"] == 0.0422
    assert payload["result"] == pytest.approx(844.0, rel=0.01)


def test_convert_currency_does_not_send_amount_to_api(monkeypatch):
    """真实踩过的坑：带了 amount，Frankfurter 返回的 rates 是"换算后的金额"而非汇率。

    实测 20000 JPY 会返回 rates.CNY = 843.99，直接当汇率乘就得到 1687 万。
    所以请求里**必须**没有 amount，由我们自己乘。
    """
    session = _patch_currency(
        monkeypatch,
        FakeResponse({"amount": 1.0, "base": "JPY", "date": "2026-10-12", "rates": {"CNY": 0.0422}}),
    )
    travel.convert_currency(20000, "JPY", "CNY")
    assert "amount" not in session.calls[0]["params"]


def test_convert_currency_reports_rate_date(monkeypatch):
    """ECB 是日频数据，周末拿到上周五的值 —— 必须把日期带出去。"""
    _patch_currency(
        monkeypatch,
        FakeResponse({"date": "2026-10-09", "rates": {"CNY": 7.1}}),
    )
    payload = _load(travel.convert_currency(100, "USD", "CNY"))
    assert payload["rate_date"] == "2026-10-09"
    assert "working days" in payload["note"]


def test_convert_currency_same_currency_skips_network(monkeypatch):
    session = _patch_currency(monkeypatch, FakeResponse({"rates": {}}))
    payload = _load(travel.convert_currency(100, "CNY", "CNY"))
    assert payload["source"] == "identity"
    assert payload["result"] == 100.0
    assert session.calls == [], "同币种不应发起请求（ECB 接口也不接受）"


def test_convert_currency_normalizes_lowercase_code(monkeypatch):
    _patch_currency(monkeypatch, FakeResponse({"date": "2026-10-12", "rates": {"CNY": 7.0}}))
    payload = _load(travel.convert_currency(1, "usd", "cny"))
    assert payload["from"] == "USD"
    assert payload["to"] == "CNY"


def test_convert_currency_unsupported_code(monkeypatch):
    _patch_currency(monkeypatch, FakeResponse(None, status_code=404))
    payload = _load(travel.convert_currency(1000, "CNY", "TWD"))
    assert "unsupported currency" in payload["error"]
    assert "TWD" in payload["hint"]


def test_convert_currency_missing_target_rate(monkeypatch):
    _patch_currency(monkeypatch, FakeResponse({"date": "2026-10-12", "rates": {}}))
    assert "unsupported currency pair" in _load(travel.convert_currency(1, "USD", "XXX"))["error"]


def test_convert_currency_network_error(monkeypatch):
    _patch_currency(monkeypatch, RuntimeError("proxy failed"))
    assert "error" in _load(travel.convert_currency(1, "USD", "CNY"))


@pytest.mark.parametrize("bad_amount", ["abc", None])
def test_convert_currency_rejects_non_numeric_amount(bad_amount):
    payload = _load(travel.convert_currency(bad_amount, "USD", "CNY"))
    assert "amount must be a number" in payload["error"]


def test_convert_currency_rejects_negative_amount():
    assert "negative" in _load(travel.convert_currency(-5, "USD", "CNY"))["error"]


def test_convert_currency_rejects_empty_code():
    assert "error" in _load(travel.convert_currency(1, " ", "CNY"))


# ----------------------------------------------------------------------
# 8) poi_info：内部组合 search + fetch
# ----------------------------------------------------------------------


def _patch_poi(monkeypatch, search_result, fetch_result):
    monkeypatch.setattr(travel, "search", lambda query, max_results=5: json.dumps(search_result))
    monkeypatch.setattr(travel, "fetch", lambda url, max_chars=4000: json.dumps(fetch_result))


SEARCH_OK = {
    "query": "杭州 灵隐寺 门票 开放时间 交通 攻略",
    "source": "baidu",
    "results": [
        {"title": "灵隐寺官网", "url": "https://www.lingyinsi.org/a", "snippet": "..."},
        {"title": "本地宝", "url": "https://hz.bendibao.com/b", "snippet": "..."},
    ],
}

FETCH_OK = {
    "url": "https://www.lingyinsi.org/a",
    "title": "杭州灵隐寺",
    "content": "灵隐寺门票 45 元。开放时间 06:30-18:00。这里风景优美。",
    "chars": 40,
    "truncated": False,
}


def test_poi_info_returns_extracted_facts(monkeypatch):
    _patch_poi(monkeypatch, SEARCH_OK, FETCH_OK)
    payload = _load(travel.poi_info("灵隐寺", "杭州"))
    assert payload["name"] == "灵隐寺"
    assert payload["city"] == "杭州"
    assert len(payload["pages"]) == 2
    joined = " ".join(payload["pages"][0]["facts"])
    assert "门票" in joined


def test_poi_info_does_not_summarise(monkeypatch):
    """工具内部不调 LLM（架构决策 D-7）：返回里只有原始句子，没有结论。"""
    _patch_poi(monkeypatch, SEARCH_OK, FETCH_OK)
    payload = _load(travel.poi_info("灵隐寺"))
    assert "not a summary" in payload["note"]
    assert "summary" not in payload, "不应出现任何由工具自己写的总结字段"


def test_poi_info_records_skipped_pages(monkeypatch):
    monkeypatch.setattr(travel, "search", lambda query, max_results=5: json.dumps(SEARCH_OK))

    def flaky(url, max_chars=4000):
        if "bendibao" in url:
            return json.dumps({"error": "BlockedByAntiBot", "url": url})
        return json.dumps(FETCH_OK)

    monkeypatch.setattr(travel, "fetch", flaky)
    payload = _load(travel.poi_info("灵隐寺"))
    assert len(payload["pages"]) == 1
    assert any("BlockedByAntiBot" in item["error"] for item in payload["skipped"])


def test_poi_info_reports_when_search_fails(monkeypatch):
    monkeypatch.setattr(
        travel,
        "search",
        lambda query, max_results=5: json.dumps({"error": "AllSearchSourcesFailed", "results": []}),
    )
    payload = _load(travel.poi_info("灵隐寺"))
    assert payload["error"] == "PoiInfoSearchFailed"
    assert payload["hint"]


def test_poi_info_reports_when_no_page_readable(monkeypatch):
    monkeypatch.setattr(travel, "search", lambda query, max_results=5: json.dumps(SEARCH_OK))
    monkeypatch.setattr(
        travel,
        "fetch",
        lambda url, max_chars=4000: json.dumps({"error": "BlockedByAntiBot"}),
    )
    payload = _load(travel.poi_info("灵隐寺"))
    assert payload["error"] == "PoiInfoNoReadableSource"
    assert len(payload["skipped"]) == 2


def test_poi_info_survives_search_exception(monkeypatch):
    def boom(query, max_results=5):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(travel, "search", boom)
    assert "error" in _load(travel.poi_info("灵隐寺"))


def test_poi_info_rejects_empty_name():
    assert "error" in _load(travel.poi_info("  "))


# ----------------------------------------------------------------------
# 8b) poi_info 的坐标（FR-32）：尽力而为，绝不连累正文资料
# ----------------------------------------------------------------------


class _MapSession:
    """腾讯地理编码的假 Session（只认 geocoder/v1）。"""

    def __init__(self, payload: object):
        self.payload = payload
        self.calls: list[dict] = []

    def get(self, url: str, params: dict | None = None, timeout=None, headers=None):
        self.calls.append({"url": url, "params": dict(params or {})})

        class _Resp:
            status_code = 200

            def __init__(self, payload):
                self._payload = payload

            def json(self):
                if isinstance(self._payload, Exception):
                    raise self._payload
                return self._payload

        return _Resp(self.payload)


def _with_map(monkeypatch, payload: object) -> _MapSession:
    """给 ``poi_info`` 的地图取坐标能力装一条假链路。

    ``PROVIDERS`` 钉回腾讯：本文件构造的 payload 是腾讯形状（``result.title``），
    而 ``poi_info`` 只关心"拿到没拿到坐标"。生产是百度单源，百度路径由
    ``tests/test_baidu.py`` 守。
    """
    from agent_harness.tools import _geo, _tencent

    session = _MapSession(payload)
    monkeypatch.setattr(_geo, "PROVIDERS", ("tencent",))
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "fake-key")
    monkeypatch.setattr(_tencent, "build_session", lambda: session)
    return session


GEOCODE_POI_OK = {
    "status": 0,
    "result": {
        "title": "灵隐寺",
        "address": "杭州市西湖区法云弄1号",
        "location": {"lat": 30.2409, "lng": 120.1010},
    },
}


def test_poi_info_offline_default_returns_no_location(monkeypatch):
    """**离线默认必须是"没配 Key"**（见 conftest 的 ``_disable_map_key``）。

    本机 ``.env`` 里是有真 Key 的。这条用例如果红了，说明那条 autouse 夹具
    没生效 —— 而后果是**每个离线用例都可能在真打腾讯接口**（慢、且随配额状态变化）。
    所以它同时是"坐标功能"和"离线保证"两条的守门人。
    """
    _patch_poi(monkeypatch, SEARCH_OK, FETCH_OK)
    payload = _load(travel.poi_info("灵隐寺", "杭州"))
    assert "location" not in payload
    assert "TENCENT_MAP_KEY" in payload["location_note"]
    # 正文资料照旧 —— 取不到坐标绝不能影响主功能
    assert len(payload["pages"]) == 2


def test_poi_info_includes_location_when_map_key_present(monkeypatch):
    _patch_poi(monkeypatch, SEARCH_OK, FETCH_OK)
    session = _with_map(monkeypatch, GEOCODE_POI_OK)
    payload = _load(travel.poi_info("灵隐寺", "杭州"))

    assert payload["location"] == {"lat": 30.2409, "lng": 120.1010}
    assert "GCJ-02" in payload["location_source"]
    assert "location_note" not in payload
    # 城市名要带上，否则"灵隐寺"在别处可能重名
    assert session.calls[0]["params"]["address"] == "杭州灵隐寺"


def test_poi_info_survives_map_quota_error(monkeypatch):
    """地图额度用尽时，**正文资料照旧返回** —— 附加功能不砸主功能。"""
    _patch_poi(monkeypatch, SEARCH_OK, FETCH_OK)
    _with_map(monkeypatch, {"status": 121, "message": "此key每日调用量已达到上限"})
    payload = _load(travel.poi_info("灵隐寺", "杭州"))

    assert "location" not in payload
    assert "未取坐标" in payload["location_note"]
    assert "每日调用量" in payload["location_note"]
    assert payload["pages"][0]["facts"]


def test_poi_info_survives_map_transport_error(monkeypatch):
    _patch_poi(monkeypatch, SEARCH_OK, FETCH_OK)
    _with_map(monkeypatch, RuntimeError("boom"))
    payload = _load(travel.poi_info("灵隐寺", "杭州"))
    assert "location" not in payload
    assert "未取坐标" in payload["location_note"]


# ----------------------------------------------------------------------
# 9) 注册进默认注册表 + schema 契约
# ----------------------------------------------------------------------


def test_travel_tools_registered(registry):
    names = set(registry.names())
    assert {"get_weather", "convert_currency", "estimate_budget", "poi_info", "plan_itinerary"} <= names


def test_all_travel_tools_are_read_only(registry):
    for name in ("get_weather", "convert_currency", "estimate_budget", "poi_info", "plan_itinerary"):
        assert registry.get(name).effect == "read"


def test_registry_contains_core_tool_groups(registry):
    """工具清单的**分组**要齐，但**不要写死总数**。

    这条踩过两次坑（里程碑对照里的 #17 / #23）：把数量写进断言，
    每加一个工具就要改几处测试和文档，而且很容易漏改。
    这里改成校验"每组都在"，数量交给 ``len(registry.names())`` 自己算。
    """
    names = set(registry.names())
    assert {"search", "fetch", "fetch_js"} <= names  # 联网层
    assert {
        "get_weather",
        "convert_currency",
        "estimate_budget",
        "poi_info",
        "plan_itinerary",
    } <= names  # 旅游工具箱
    assert {"search_train", "flight_deals"} <= names  # 真实交通数据
    assert {"calculator", "get_current_time"} <= names  # 内建
    assert len(names) == len(registry.names())  # 没有重名导致的互相覆盖


def test_weather_schema_contract(registry):
    params = registry.get("get_weather").parameters
    assert params["required"] == ["location"]
    assert params["properties"]["days"]["maximum"] == travel.DEFAULT_MAX_FORECAST_DAYS


def test_estimate_budget_schema_contract(registry):
    params = registry.get("estimate_budget").parameters
    assert set(params["required"]) == {"destination", "days", "travelers"}
    assert params["properties"]["level"]["enum"] == ["economy", "comfort", "luxury"]
    # 可选的建议酒店/班次真实价入参（不改变 required）
    for key in ("hotel_nightly", "hotel_name", "transport_price", "transport_label"):
        assert key in params["properties"], key
    assert params["properties"]["hotel_nightly"]["type"] == "number"
    assert params["properties"]["transport_price"]["type"] == "number"


def test_plan_itinerary_schema_contract(registry):
    params = registry.get("plan_itinerary").parameters
    assert params["required"] == ["destination", "days"]
    assert params["properties"]["pace"]["enum"] == ["relaxed", "balanced", "intensive"]
    assert params["properties"]["must_see"]["type"] == "array"
    assert params["properties"]["day_themes"]["type"] == "array"
    assert params["properties"]["day_themes"]["items"]["type"] == "string"


def test_prompt_requires_day_themes_for_plan_itinerary():
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT

    assert "day_themes" in VACATION_SYSTEM_PROMPT
    assert "「流程 / 路线」" in VACATION_SYSTEM_PROMPT


def test_prompt_fixes_when_routes_are_given(registry):
    """路线分跨城/市内两类：跨城两套前往+两套游览，市内一个方案；直接给不问。"""
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT

    assert "路线什么时候给（固定规则" in VACATION_SYSTEM_PROMPT
    assert "用户**明确要路线**" in VACATION_SYSTEM_PROMPT
    assert "路线分两种" in VACATION_SYSTEM_PROMPT
    assert "前往目的城市景点的交通/自驾路线两套方案" in VACATION_SYSTEM_PROMPT
    assert "默认只给前往\n              目的城市" in VACATION_SYSTEM_PROMPT
    assert "不给返程方案" in VACATION_SYSTEM_PROMPT
    assert "游览多个景点的路线两套方案" in VACATION_SYSTEM_PROMPT
    assert "只有一个景点**时不加游览方案" in VACATION_SYSTEM_PROMPT
    assert "也不要调 `plan_route` 给「到达站→景点」" in VACATION_SYSTEM_PROMPT
    assert "不要为返程再调 `plan_intercity`" in VACATION_SYSTEM_PROMPT
    intercity_desc = registry.get("plan_intercity").description
    assert "plan ONLY the outbound trip" in intercity_desc
    assert "do NOT call this tool for the return leg" in intercity_desc
    assert "不要为返程调 `plan_intercity` 或生成返程方案" in VACATION_SYSTEM_PROMPT
    assert "景点、酒店、餐厅" in VACATION_SYSTEM_PROMPT
    assert "用户当前就在目的城市（市内）" in VACATION_SYSTEM_PROMPT
    assert "交通方式怎么选" in VACATION_SYSTEM_PROMPT
    assert "不要问「要不要把路线画到地图上」" in VACATION_SYSTEM_PROMPT
    assert "要画路线随时说一声" in VACATION_SYSTEM_PROMPT
    assert "不要改用\n        `search` / `fetch` / `fetch_js` 去网页补查" in VACATION_SYSTEM_PROMPT
    assert "整段规划里 `search` / `fetch` 合计" in VACATION_SYSTEM_PROMPT
    assert "必须实际生成**游览多个景点的路线两套方案**" in VACATION_SYSTEM_PROMPT
    assert "不要问「要不要把路线画到地图上」" in VACATION_SYSTEM_PROMPT
    assert "要不要我把每天的路线画到地图上？" not in VACATION_SYSTEM_PROMPT
    route_desc = registry.get("plan_route").description
    assert "never end by" in route_desc and "asking whether to draw" in route_desc
    assert "plan_intercity" in route_desc
    plan_desc = registry.get("plan_itinerary").description
    assert "Never end your reply by asking" in plan_desc
    assert "own `plan` label" in plan_desc


def test_prompt_puts_each_multi_spot_photo_under_its_own_spot():
    """推荐多个景点时，每个景点的图贴在自己那个景点下面，顺序与介绍顺序一致。

    2026-12-22 用户定稿：逐张插在对应景点标题下面 —— 不是整组挪到回复开头，
    也不是全部堆在第一个景点下面。前端 gallery.js 另有按景点名归位的兜底。
    """
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT

    assert "每个景点的图贴在自己那个景点下面" in VACATION_SYSTEM_PROMPT
    assert "一个景点一张、图上文下" in VACATION_SYSTEM_PROMPT
    assert "不要全部" in VACATION_SYSTEM_PROMPT
    assert "堆在回复开头" in VACATION_SYSTEM_PROMPT
    assert "全部堆在第一个景点下面" in VACATION_SYSTEM_PROMPT
    assert "必须与景点介绍的先后顺序一致" in VACATION_SYSTEM_PROMPT
    # 上一版「整组图统一放回复开头、不要逐张插在标题下」的规则已作废
    assert "统一放在回复开头" not in VACATION_SYSTEM_PROMPT
    assert "不要逐张插在各景点标题下面" not in VACATION_SYSTEM_PROMPT


def test_travel_tools_reject_unknown_arguments(registry):
    payload = _load(registry.execute("get_weather", {"location": "杭州", "nope": 1}))
    assert "UnknownArguments" in payload["error"]


# ----------------------------------------------------------------------
# 流程页逐日天气预报（weather 参数）
# ----------------------------------------------------------------------


WEATHER_ROWS = [
    {
        "date": "2026-12-30",
        "weekday": "周三",
        "weather": "小雨",
        "weather_code": 61,
        "temp_max": 18.4,
        "temp_min": 12.2,
        "precip_prob": 75,
        "wet": True,
        "slots": {
            "morning": {"weather": "小雨", "temp": 14, "precip_prob": 75, "wet": True},
            "afternoon": {"weather": "阴", "temp": 18, "precip_prob": 30, "wet": False},
            "evening": {"weather": "多云", "temp": 13, "precip_prob": 10, "wet": False},
        },
    },
    {
        "date": "2026-12-31",
        "weekday": "周四",
        "weather": "多云",
        "temp_max": 21,
        "temp_min": 14,
        "precip_prob": 10,
        "wet": False,
    },
]


def test_normalize_weather_keeps_display_fields_and_fills_wet():
    rows = travel.normalize_weather(WEATHER_ROWS, days=3)
    assert len(rows) == 2
    assert rows[0]["weather"] == "小雨" and rows[0]["wet"] is True
    assert rows[0]["temp_max"] == 18.4 and rows[0]["temp_min"] == 12.2
    assert rows[0]["precip_prob"] == 75
    # wet 缺失时按天气文字判：含「雨」就是有降水
    assert travel.normalize_weather([{"date": "2026-12-30", "weather": "中雨"}])[0]["wet"] is True
    assert travel.normalize_weather([{"date": "2026-12-30", "weather": "晴"}])[0]["wet"] is False


def test_normalize_weather_accepts_whole_get_weather_payload_and_caps_days():
    """模型图省事把 get_weather 整份结果传进来也认；天数最多取 days 条。"""
    rows = travel.normalize_weather({"forecast": WEATHER_ROWS}, days=1)
    assert len(rows) == 1 and rows[0]["weather"] == "小雨"
    # 模型偶尔传 JSON 字符串（工具结果被原样贴回来）
    assert travel.normalize_weather(json.dumps(WEATHER_ROWS), days=2)[1]["weather"] == "多云"


def test_normalize_weather_drops_garbage_without_inventing():
    rows = travel.normalize_weather(
        [
            "不是对象",
            {},
            {"temp_max": 20},                     # 只有温度没有日期/天气 → 跳过
            {"date": "2026-12-30", "weather": "晴", "temp_max": "hot", "temp_min": None,
             "precip_prob": 999},
        ],
        days=3,
    )
    assert len(rows) == 1
    # 非数字温度丢掉；超范围的降水概率夹到 100（不照抄 999%）
    assert "temp_max" not in rows[0] and "temp_min" not in rows[0]
    assert rows[0]["precip_prob"] == 100


def test_build_plan_attaches_weather_only_when_given():
    plain = travel.build_plan("茂名", 2, must_see=["仙人洞", "中国第一滩"])
    assert "weather" not in plain
    assert not any("天气预报" in note for note in plain["notes"])

    planned = travel.build_plan("茂名", 2, must_see=["仙人洞", "中国第一滩"], weather=WEATHER_ROWS)
    assert [row["weather"] for row in planned["weather"]] == ["小雨", "多云"]
    assert planned["weather"][0]["wet"] is True and planned["weather"][1]["wet"] is False
    assert any("天气预报" in note for note in planned["notes"])


def test_normalize_weather_keeps_time_slots_and_cleans_them():
    rows = travel.normalize_weather(
        [
            {
                "date": "2026-12-30",
                "weather": "小雨",
                "slots": {
                    "morning": {"weather": "小雨", "temp": "16.4", "precip_prob": 70},
                    "afternoon": {"weather": "多云", "temp": 19, "precip_prob": 999},
                    "evening": {"weather": "", "precip_prob": None},  # 空时段丢掉
                    "noon": {"weather": "晴", "temp": 20},           # 不认识的时段丢掉
                },
            }
        ],
        days=1,
    )
    slots = rows[0]["slots"]
    assert set(slots) == {"morning", "afternoon"}
    assert slots["morning"]["temp"] == 16.4 and slots["morning"]["wet"] is True
    assert slots["afternoon"]["precip_prob"] == 100 and slots["afternoon"]["wet"] is False


def test_plan_itinerary_tool_accepts_weather_and_shows_it(registry):
    payload = _load(
        registry.execute(
            "plan_itinerary",
            {
                "destination": "茂名",
                "days": 2,
                "must_see": ["仙人洞", "中国第一滩", "露天矿生态公园"],
                "day_themes": ["仙人洞探幽", "滨海踏浪"],
                "weather": WEATHER_ROWS,
            },
        )
    )
    assert "error" not in payload
    assert [row["weather"] for row in payload["weather"]] == ["小雨", "多云"]
    assert payload["itinerary"][0]["theme"] == "仙人洞探幽"
    assert payload["weather"][0]["slots"]["morning"]["weather"] == "小雨"
    assert "slots" in registry.get("plan_itinerary").description
    assert "slots" in registry.get("get_weather").description


def test_plan_itinerary_schema_documents_weather(registry):
    params = registry.get("plan_itinerary").parameters
    assert "weather" in params["properties"]
    assert "weather" not in params.get("required", [])
    assert "forecast" in registry.get("plan_itinerary").description


def test_prompt_keeps_reply_itinerary_and_route_on_the_same_places(registry):
    """同一条回复的正文、行程、路线必须来自同一套地点（茂名仙人洞不一致的回归）。"""
    from agent_harness.prompts import VACATION_SYSTEM_PROMPT

    assert "**正文、行程、路线必须是同一套内容**" in VACATION_SYSTEM_PROMPT
    assert "正文里写到的**每一个景点**都要放进" in VACATION_SYSTEM_PROMPT
    assert "`unplaced`" in VACATION_SYSTEM_PROMPT
    # 流程项直接抄工具返回的，不必说「没排进日程」
    assert "流程项直接照抄工具返回的 `itinerary`" in VACATION_SYSTEM_PROMPT
    assert "不必说“没排进日程”" in VACATION_SYSTEM_PROMPT
    # 改行程必须重新调 plan_itinerary，不能只在正文里改口
    assert "重新调用** `plan_itinerary`" in VACATION_SYSTEM_PROMPT
    # 查过天气要把 forecast 传进 plan_itinerary(weather=...)，分时段天气也一起带过去
    assert "`forecast` 数组原样传给 `plan_itinerary`" in VACATION_SYSTEM_PROMPT
    assert "`slots` 带上午 / 下午 /" in VACATION_SYSTEM_PROMPT
    # 路线与同一回复的行程逐点一致，并逐段传 depart_time
    assert "路线必须与**同一回复**里的行程/正文一致" in VACATION_SYSTEM_PROMPT
    assert "`depart_time`" in VACATION_SYSTEM_PROMPT
    assert "`timing.must_leave_by`" in VACATION_SYSTEM_PROMPT
    plan_desc = registry.get("plan_itinerary").description
    assert "single source of truth for what the flow page shows" in plan_desc
    assert "call this tool again with the new `must_see`" in plan_desc
    route_desc = registry.get("plan_route").description
    assert "same reply's itinerary" in route_desc
    assert "never draw a different set of stops" in route_desc


# ----------------------------------------------------------------------
# 行程页天气改版（2026-12-30）：每天都有建议 + 出发地/目的地城市天气
# ----------------------------------------------------------------------


def test_weather_advice_always_returns_an_actionable_line():
    """不管什么天气都要给建议：晴好适合户外、高温防暑、有雨带伞、低温保暖、恶劣不建议出行。"""
    mild = travel.weather_advice({"weather": "晴", "temp_max": 22, "temp_min": 14, "precip_prob": 5, "wet": False})
    assert "天气适宜，适合户外游玩" in mild
    hot = travel.weather_advice({"weather": "晴", "temp_max": 36, "temp_min": 27, "precip_prob": 10, "wet": False})
    assert "气温较高" in hot and "室内" in hot and "防暑" in hot
    warm = travel.weather_advice({"weather": "多云", "temp_max": 32, "temp_min": 24, "precip_prob": 10, "wet": False})
    assert "午后偏热" in warm
    rain = travel.weather_advice({"weather": "小雨", "temp_max": 18, "temp_min": 12, "precip_prob": 80, "wet": True})
    assert "记得带伞" in rain
    cold = travel.weather_advice({"weather": "阴", "temp_max": 4, "temp_min": -3, "precip_prob": 2, "wet": False})
    assert "气温较低" in cold and "防寒保暖" in cold
    severe = travel.weather_advice({"weather": "台风", "temp_max": 27, "temp_min": 24, "precip_prob": 95, "wet": True})
    assert "不建议出行" in severe
    # 任何一类都不返回空串
    assert all(travel.weather_advice({"weather": w}) for w in ("晴", "多云", "小雨", "雷阵雨伴大冰雹", "未知"))


def test_get_weather_rows_carry_advice_for_every_day(monkeypatch):
    _patch_weather(monkeypatch, [
        ("geocoding-api", FakeResponse(geocode_payload())),
        ("/v1/forecast", FakeResponse(forecast_payload([0, 61, 96]))),
    ])
    payload = _load(travel.get_weather("杭州", 3))
    rows = payload["forecast"]
    assert len(rows) == 3
    assert all(row.get("advice") for row in rows), "每一天都要有建议，不管什么天气"
    assert "天气适宜，适合户外游玩" in rows[0]["advice"]
    assert "记得带伞" in rows[1]["advice"]
    assert "不建议出行" in rows[2]["advice"]


def test_normalize_weather_attaches_advice_from_real_fields():
    rows = travel.normalize_weather(WEATHER_ROWS, days=3)
    assert "记得带伞" in rows[0]["advice"]
    assert "天气适宜，适合户外游玩" in rows[1]["advice"]
    # 只剩日期、没有天气内容的行不硬编建议
    assert "advice" not in travel.normalize_weather([{"date": "2026-12-30"}])[0]


def test_plan_itinerary_accepts_origin_city_and_weather(registry):
    origin_rows = [{
        "date": "2026-12-30", "weekday": "周三", "weather": "晴",
        "temp_max": 22, "temp_min": 15, "precip_prob": 10, "wet": False,
        "slots": {"morning": {"weather": "晴", "temp": 18, "precip_prob": 5, "wet": False}},
    }]
    payload = _load(registry.execute("plan_itinerary", {
        "destination": "茂名", "days": 1, "must_see": ["仙人洞"],
        "origin_city": "深圳", "origin_weather": origin_rows,
        "weather": WEATHER_ROWS[:1],
    }))
    assert "error" not in payload
    assert payload["origin"]["city"] == "深圳"
    assert payload["origin"]["weather"][0]["weather"] == "晴"
    assert "天气适宜，适合户外游玩" in payload["origin"]["weather"][0]["advice"]
    assert "slots" in payload["origin"]["weather"][0]
    params = registry.get("plan_itinerary").parameters
    assert "origin_city" in params["properties"] and "origin_weather" in params["properties"]
    assert "origin_city" not in params.get("required", [])
    desc = registry.get("plan_itinerary").description
    assert "origin_weather" in desc and "unchanged" in desc


def test_plan_itinerary_without_origin_has_no_origin_block(registry):
    payload = _load(registry.execute("plan_itinerary", {
        "destination": "茂名", "days": 1, "must_see": ["仙人洞"],
    }))
    assert "origin" not in payload
