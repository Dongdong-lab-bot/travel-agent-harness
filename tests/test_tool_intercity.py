"""``plan_intercity``（门到门跨城）的离线测试。

**全程不联网**：12306（``_train_query``）、地理编码（``_place_point``）、
市内接驳（``_transit_legs``）全部换成假函数。

这里最该钉死的三件事：

1. **选车逻辑**：只要 G/D/C；不能因为"同城扩展"把邻站的车算成直达；
   早上 7–11 点优先。选错一趟车，用户就是照着错的时刻出门。
2. **"赶得上吗"的算术**：``must_leave_by`` = 发车 - 接驳 - 进站 - 缓冲。
   算错就是让人误车；算不出来时必须给 ``None``，不能蒙一个数。
3. **线段结构**：起点 → 车站 → 车站 → 终点，四段一条不缺。
   少一段地图上就会出现"悬在两座城市之间的线"。
"""

from __future__ import annotations

import json

import pytest

from agent_harness.tools import intercity


@pytest.fixture(autouse=True)
def _clean_cache():
    intercity.reset_cache()
    yield
    intercity.reset_cache()


SHENZHEN = {"name": "世界之窗", "lat": 22.5375, "lng": 113.9733}
BEIJING = {"name": "故宫博物院", "lat": 39.9163, "lng": 116.3972}


def _train(
    no="G79",
    frm="深圳北",
    to="北京西",
    depart="08:00",
    arrive="16:08",
    duration="08:08",
):
    return {
        "train_no": no,
        "from_station": frm,
        "to_station": to,
        "depart_time": depart,
        "arrive_time": arrive,
        "duration": duration,
        "seats": {"二等座": "有"},
    }


def _transfer_leg(
    code="G6011", frm="深圳北", to="广州南", depart="08:10", arrive="08:45",
    duration="00:35", seats=None,
):
    return {
        "code": code,
        "from_station": frm,
        "to_station": to,
        "depart": depart,
        "arrive": arrive,
        "duration": duration,
        "date": "2026-11-22",
        "seats": {"二等座": "有"} if seats is None else seats,
    }


def _transfer_plan(leg1, leg2, *, same_station=True, same_train=False, wait=20, total=200):
    return {
        "hub": leg1["to_station"] if same_station else f"{leg1['to_station']}-{leg2['from_station']}",
        "same_station": same_station,
        "same_train": same_train,
        "wait_minutes": wait,
        "total_minutes": total,
        "depart": leg1["depart"],
        "arrive": leg2["arrive"],
        "legs": [leg1, leg2],
    }


# ------------------------------------------------------------------ 纯函数


def test_haversine_matches_the_real_distance():
    """深圳 → 北京约 1940 km。差出几百公里就说明公式写错了（半径/角度）。"""
    km = intercity.haversine_km(SHENZHEN, BEIJING)
    assert 1900 < km < 2000


def test_parse_and_format_hhmm_round_trip():
    assert intercity.parse_hhmm("07:55") == 475
    assert intercity.parse_hhmm("8:5") == 485
    assert intercity.parse_hhmm("8") == 480
    assert intercity.fmt_hhmm(475) == "07:55"
    # 跨夜：05:20 的车要 23:40 前一天出发，格式化不能吐出 "-00:20"
    assert intercity.fmt_hhmm(-20) == "23:40"


@pytest.mark.parametrize("text", ["", None, "abc", "25:00", "12:60", "12:30:00:1x"])
def test_parse_hhmm_rejects_junk(text):
    assert intercity.parse_hhmm(text) is None


def test_city_short_strips_the_administrative_suffix():
    assert intercity.city_short("深圳市") == "深圳"
    assert intercity.city_short("北京市") == "北京"
    assert intercity.city_short("湘西土家族苗族自治州") == "湘西土家族苗族"
    assert intercity.city_short("") == ""


def test_resolve_mode_accepts_what_models_actually_write():
    assert intercity.resolve_mode("高铁") == "rail"
    assert intercity.resolve_mode("Flight") == "flight"
    assert intercity.resolve_mode("飞机") == "flight"
    assert intercity.resolve_mode("") == "auto"
    assert intercity.resolve_mode("bike") is None


# ------------------------------------------------------------------ 选车


@pytest.mark.parametrize(
    ("seats", "expected"),
    [
        ({"二等座": "有", "一等座": "无"}, True),
        ({"二等座": "12"}, True),
        ({"二等座": "无", "一等座": "无"}, False),
        ({"二等座": "0", "一等座": "无"}, False),
        ({"二等座": "候补"}, False),
        ({}, True),  # 缺席别信息不误杀
        (None, True),
    ],
)
def test_has_available_seat(seats, expected):
    assert intercity.has_available_seat({"seats": seats}) is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("二等座", "二等座"), ("二等", "二等座"), ("2等座", "二等座"),
        ("二等座票", "二等座"), ("second_class", "二等座"), ("", ""),
        ("不存在的席别", ""),
    ],
)
def test_normalize_seat_type(text, expected):
    assert intercity.normalize_seat_type(text) == expected


def test_has_available_seat_respects_requested_class():
    """用户指定二等座时，一等座有票不能顶替二等座售罄。"""
    train = {"seats": {"二等座": "无", "一等座": "有", "商务座": "有"}}
    assert intercity.has_available_seat(train, "二等座") is False
    assert intercity.has_available_seat(train, "一等座") is True
    assert intercity.has_available_seat(train) is True


def test_pick_train_skips_sold_out_trains():
    """节假日早班车全「无」票时，要选下午还有票的那趟，不能报早班无票车。"""
    sold_out = dict(_train(no="G79", depart="08:00", arrive="16:08"), seats={"二等座": "无"})
    open_train = dict(_train(no="G65", depart="13:00", arrive="21:00"), seats={"二等座": "3"})
    chosen = intercity.pick_train([sold_out, open_train], ["深圳北"], ["北京西"])
    assert chosen["train_no"] == "G65"


def test_pick_train_returns_none_when_every_train_is_sold_out():
    pool = [dict(_train(no="G79"), seats={"二等座": "无", "一等座": "无"})]
    assert intercity.pick_train(pool, ["深圳北"], ["北京西"]) is None


def test_pick_train_skips_trains_without_requested_seat_class():
    pool = [
        dict(_train(no="G79", depart="08:00", arrive="16:08"), seats={"二等座": "无", "一等座": "有"}),
        dict(_train(no="G65", depart="13:00", arrive="21:00"), seats={"二等座": "3", "一等座": "无"}),
    ]
    assert intercity.pick_train(pool, ["深圳北"], ["北京西"], seat_type="二等座")["train_no"] == "G65"
    assert intercity.pick_train(pool, ["深圳北"], ["北京西"], seat_type="一等座")["train_no"] == "G79"
    assert intercity.pick_train(pool, ["深圳北"], ["北京西"], seat_type="商务座") is None


def test_pick_train_ignores_slow_trains():
    """K/T/Z 跨城二十小时，与"今天去"是两回事 —— 宁可报"没有直达"。"""
    pool = [_train(no="K578", duration="24:10"), _train(no="Z97", duration="22:00")]
    assert intercity.pick_train(pool, ["深圳北"], ["北京西"]) is None


def test_pick_train_prefers_a_morning_departure():
    pool = [
        _train(no="G72", depart="06:00", arrive="14:00"),
        _train(no="G79", depart="08:00", arrive="16:08"),
        _train(no="G65", depart="13:00", arrive="21:00"),
    ]
    chosen = intercity.pick_train(pool, ["深圳北"], ["北京西"])
    assert chosen["train_no"] == "G79"


def test_pick_train_stays_inside_the_requested_stations():
    """同城扩展会带回"福田→北京西"的车。两端都在候选集合里的那趟更可信。"""
    pool = [
        _train(no="G80", frm="福田", to="北京西", depart="08:10", arrive="16:20"),
        _train(no="G79", frm="深圳北", to="北京西", depart="09:00", arrive="17:10"),
    ]
    chosen = intercity.pick_train(pool, ["深圳北"], ["北京西"])
    assert chosen["train_no"] == "G79"


def test_pick_train_honours_depart_after():
    pool = [
        _train(no="G79", depart="08:00", arrive="16:08"),
        _train(no="G65", depart="13:00", arrive="21:00"),
    ]
    chosen = intercity.pick_train(pool, ["深圳北"], ["北京西"], depart_after=12 * 60)
    assert chosen["train_no"] == "G65"


def test_pick_train_returns_none_when_everything_left_early():
    pool = [_train(depart="07:00")]
    assert intercity.pick_train(pool, ["深圳北"], ["北京西"], depart_after=18 * 60) is None


def test_pick_train_prefers_the_already_chosen_train():
    """地图侧拿产物里的 option.code 取接驳时，必须锁定同一趟车。

    否则 /api/intercity 会按"上午优先"重新挑一趟更早的车，中转行程的卡片
    就变成"还没到贵阳、却已发车"的错班次（2026-12-24 毕节中转实测）。
    """
    pool = [
        _train(no="G79", depart="08:00", arrive="16:08"),
        _train(no="G65", depart="13:00", arrive="21:00"),
    ]
    chosen = intercity.pick_train(pool, ["深圳北"], ["北京西"], prefer_code="G65")
    assert chosen["train_no"] == "G65"
    # 指定的车次不在候选里时退回正常挑法，不报错
    fallback = intercity.pick_train(pool, ["深圳北"], ["北京西"], prefer_code="G9999")
    assert fallback["train_no"] == "G79"


def test_named_station_only_matches_a_real_station_name():
    names = ["贵阳", "贵阳北", "贵阳东"]
    assert intercity._named_station("贵阳北站", names) == "贵阳北"
    assert intercity._named_station("贵阳东站", names) == "贵阳东"
    # 地点名/城市名不当成车站：深圳技术大学不能因为含"深圳"就被当成深圳站
    assert intercity._named_station("深圳技术大学", ["深圳", "深圳北"]) == ""
    assert intercity._named_station("贵阳市", names) == ""


def test_explicit_destination_station_is_preferred_over_morning_train_elsewhere(monkeypatch):
    """写明"贵阳北站"却挑到去贵阳东的车，会平白多出一段换站/重复规划。"""
    index = {
        "by_name": {"深圳北": "IOQ", "贵阳": "GIW", "贵阳北": "KQW", "贵阳东": "KWF"},
        "by_code": {"IOQ": "深圳北", "GIW": "贵阳", "KQW": "贵阳北", "KWF": "贵阳东"},
        "by_city": {"深圳": ["深圳北"], "贵阳": ["贵阳", "贵阳北", "贵阳东"]},
    }
    pool = [
        _train(no="G2942", frm="深圳北", to="贵阳东", depart="07:03", arrive="11:23"),
        _train(no="G2966", frm="深圳北", to="贵阳北", depart="08:08", arrive="12:50"),
    ]
    monkeypatch.setattr(intercity.train, "load_station_index", lambda session: (index, None))
    monkeypatch.setattr(intercity, "_train_query", lambda *a, **k: pool)
    monkeypatch.setattr(
        intercity, "_city_of",
        lambda point: "深圳" if point["lat"] < 30 else "贵阳",
    )
    monkeypatch.setattr(
        intercity, "_place_point",
        lambda name, city="": {"name": name, "lat": 22.6 if "深圳" in name else 26.6,
                               "lng": 114.0 if "深圳" in name else 106.6},
    )
    monkeypatch.setattr(intercity, "_transit_legs", lambda a, b: ([], 30))

    trip = intercity.build_trip(
        {"name": "深圳技术大学", "lat": 22.7, "lng": 114.4},
        {"name": "贵阳北站", "lat": 26.6, "lng": 106.6},
        mode="rail",
        date_text="2026-12-25",
        origin_city="深圳",
        destination_city="贵阳",
    )
    assert trip["option"]["to_station"] == "贵阳北"
    assert trip["option"]["code"] == "G2966"


# ------------------------------------------------------------------ 赶车时间


def test_timing_counts_backwards_from_departure():
    timing = intercity._timing("rail", 8 * 60, access_minutes=60, egress_minutes=40, arrive=16 * 60 + 8)
    # 08:00 - 60 接驳 - 30 进站 - 15 缓冲 = 06:15
    assert timing["must_leave_by"] == "06:15"
    assert timing["feasible"] is True
    assert timing["arrive_by"] == "16:08"
    assert timing["after_arrival_minutes"] == 40


def test_timing_says_impossible_instead_of_rounding_up():
    """05:00 的车、280 分钟接驳：要在前一天 22:05 出发才算赶得上。"""
    timing = intercity._timing("rail", 5 * 60, access_minutes=280, egress_minutes=30, arrive=13 * 60)
    assert timing["feasible"] is False
    assert timing["departs_previous_day"] is True
    # 赶不上就不能给一个"看起来能赶上"的时间
    assert timing["must_leave_by"] is None
    assert "前一天" in timing["note"]


def test_timing_warns_about_the_first_train_of_the_day():
    """05:55 出发打得到车，但那时候多数地铁还没开 —— 要提醒打车。"""
    timing = intercity._timing("rail", 7 * 60, access_minutes=20, egress_minutes=30, arrive=14 * 60)
    assert "early_warning" in timing
    assert "打车" in timing["early_warning"]


def test_timing_refuses_to_guess_without_a_departure_time():
    timing = intercity._timing("flight", None, access_minutes=50, egress_minutes=40, arrive=None)
    assert timing["feasible"] is None
    assert timing["must_leave_by"] is None


def test_timing_marks_an_overnight_arrival():
    """"18:25 发、06:32 到"是第二天清晨，不加"次日"会被读成当天到。"""
    timing = intercity._timing(
        "rail", 18 * 60 + 25, access_minutes=60, egress_minutes=65,
        arrive=6 * 60 + 32, arrive_next_day=True,
    )
    assert timing["arrive_by"] == "次日 06:32"


def test_timing_flags_a_train_that_has_already_left():
    """当天出发：算出来"16:40 该走"，而现在 17:10 —— 赶不上就得说赶不上。"""
    timing = intercity._timing(
        "rail", 18 * 60 + 25, access_minutes=60, egress_minutes=65,
        arrive=6 * 60 + 32, now_minutes=17 * 60 + 10,
    )
    assert timing["feasible"] is False
    assert timing["missed"] is True
    assert "来不及" in timing["note"]


# ------------------------------------------------------------------ 机场 / 车站


def test_pick_airport_skips_buildings_that_only_mention_the_airport(monkeypatch):
    """百度的 POI 里混着"机场东地铁站"和"城市航站楼"（后者在市区几十公里外）。"""
    items = [
        {"title": "深圳宝安国际机场", "location": {"lat": 22.639, "lng": 113.811},
         "category": "机场"},
        {"title": "机场东地铁站", "location": {"lat": 22.647, "lng": 113.818},
         "category": "地铁站"},
        {"title": "深圳宝安国际机场T3航站楼", "location": {"lat": 22.641, "lng": 113.813},
         "category": "机场"},
    ]
    monkeypatch.setattr(
        intercity._geo, "poi_search",
        lambda *a, **k: ({"status": 0, "data": items}, None),
    )
    chosen = intercity.pick_airport("深圳", SHENZHEN)
    assert chosen["name"] == "深圳宝安国际机场"


def test_pick_airport_prefers_the_one_closer_to_the_start(monkeypatch):
    """上海有两个场：住虹桥附近就该去虹桥，不该被"国际机场"三个字带去浦东。"""
    items = [
        {"title": "上海浦东国际机场", "location": {"lat": 31.144, "lng": 121.808}, "category": "机场"},
        {"title": "上海虹桥国际机场", "location": {"lat": 31.198, "lng": 121.336}, "category": "机场"},
    ]
    monkeypatch.setattr(
        intercity._geo, "poi_search",
        lambda *a, **k: ({"status": 0, "data": items}, None),
    )
    near_hongqiao = {"lat": 31.199, "lng": 121.33}
    assert intercity.pick_airport("上海", near_hongqiao)["name"] == "上海虹桥国际机场"


def test_station_place_name_adds_the_suffix_once():
    assert intercity._station_place_name("深圳北") == "深圳北站"
    assert intercity._station_place_name("深圳北站") == "深圳北站"


# ------------------------------------------------------------------ build_trip


def _stub_sources(monkeypatch, *, trains=None, board=None, alight=None):
    index = {
        "by_name": {"深圳北": "IOQ", "北京西": "BXP"},
        "by_code": {"IOQ": "深圳北", "BXP": "北京西"},
        "by_city": {"深圳": ["深圳北"], "北京": ["北京西"]},
    }
    monkeypatch.setattr(intercity.train, "load_station_index", lambda session: (index, None))
    # 直达无票时会自动查官方中转：默认没有中转方案，除非用例自己给
    monkeypatch.setattr(
        intercity.train, "search_transfer",
        lambda *a, **k: {"ok": True, "plans": [], "hubs": []},
    )
    monkeypatch.setattr(
        intercity, "_train_query",
        lambda *a, **k: trains if trains is not None else [_train()],
    )
    # 城市名由坐标反查（真实实现要联网）：按纬度粗分深圳/北京，够这两座城市用
    monkeypatch.setattr(
        intercity, "_city_of",
        lambda point: "深圳" if point["lat"] < 30 else "北京",
    )
    hub_points = {
        "广州南站": {"name": "广州南站", "lat": 22.989, "lng": 113.269},
        "广州站": {"name": "广州站", "lat": 23.149, "lng": 113.257},
    }

    def fake_place(name, city=""):
        if name == "深圳北站":
            return board
        if name == "北京西站":
            return alight
        if name in hub_points:
            return hub_points[name]
        return board if "深圳" in name else alight

    monkeypatch.setattr(intercity, "_place_point", fake_place)
    # 两端接驳各有两段：步行 + 地铁
    monkeypatch.setattr(
        intercity, "_transit_legs",
        lambda a, b: (
            [
                {"kind": "walk", "points": [{"lat": a["lat"], "lng": a["lng"]},
                                            {"lat": a["lat"] + 0.001, "lng": a["lng"]}]},
                {"kind": "ride", "vehicle": "subway", "line": "地铁2号线",
                 "points": [{"lat": a["lat"] + 0.001, "lng": a["lng"]},
                            {"lat": b["lat"], "lng": b["lng"]}]},
            ],
            45,
        ),
    )


RAIL_BOARD = {"name": "深圳北站", "lat": 22.6150, "lng": 114.0350}
RAIL_ALIGHT = {"name": "北京西站", "lat": 39.8949, "lng": 116.3212}


def test_build_trip_lays_out_the_whole_door_to_door_chain(monkeypatch):
    _stub_sources(monkeypatch, board=RAIL_BOARD, alight=RAIL_ALIGHT)
    trip = intercity.build_trip(
        SHENZHEN, BEIJING, mode="rail", date_text="2026-11-22",
        origin_city="深圳", destination_city="北京",
    )

    assert trip["ok"] is True
    assert trip["mode"] == "rail"
    assert trip["distance_kind"] == "straight_line", "跨城距离只能是直线"

    option = trip["option"]
    assert option["code"] == "G79"
    assert option["from_station"] == "深圳北"
    assert option["to_station"] == "北京西"
    assert option["estimated"] is False

    # 四段：接驳 2 + 城际 1 + 接驳 2
    legs = trip["legs"]
    assert len(legs) == 5
    assert legs[0]["kind"] == "walk"
    city_jump = [leg for leg in legs if leg.get("vehicle") == "rail"]
    assert len(city_jump) == 1
    jump = city_jump[0]
    assert jump["from_stop"]["name"] == "深圳北站"
    assert jump["to_stop"]["name"] == "北京西站"
    # 城际段只有两个点：一条直线，不伪造铁轨
    assert len(jump["points"]) == 2
    assert legs[-1]["points"][-1] == {"lat": BEIJING["lat"], "lng": BEIJING["lng"]}

    assert trip["access"]["minutes"] == 45
    assert trip["access"]["approx"] is False
    assert trip["egress"]["minutes"] == 45
    assert trip["timing"]["must_leave_by"] == "06:30"   # 08:00 - 45 - 30 - 15


def test_build_trip_falls_back_to_a_straight_transfer(monkeypatch):
    """接驳算不出来时用直线补，且明确标 approx —— 不能让整段跨城消失。"""
    _stub_sources(monkeypatch, board=RAIL_BOARD, alight=RAIL_ALIGHT)
    monkeypatch.setattr(intercity, "_transit_legs", lambda a, b: ([], None))

    trip = intercity.build_trip(
        SHENZHEN, BEIJING, mode="rail", date_text="2026-11-22",
        origin_city="深圳", destination_city="北京",
    )
    assert trip["access"]["approx"] is True
    assert trip["access"]["minutes"] > 0
    legs = trip["legs"]
    assert len(legs) == 3
    assert legs[0]["approx"] is True
    assert legs[0]["points"][0] == {"lat": SHENZHEN["lat"], "lng": SHENZHEN["lng"]}


def test_build_trip_refuses_same_city_for_auto_mode():
    """auto 且两端同城：这是市内出行，硬套跨城会去查一趟没有的车。"""
    near = {"name": "附近", "lat": 22.5400, "lng": 113.9800}
    out = intercity.build_trip(SHENZHEN, near, mode="auto")
    assert out["ok"] is False
    assert out["reason"] == "same_city"


def test_build_trip_raises_no_service_when_no_train_runs(monkeypatch):
    _stub_sources(monkeypatch, trains=[], board=RAIL_BOARD, alight=RAIL_ALIGHT)
    with pytest.raises(intercity.RailError) as excinfo:
        intercity.build_trip(
            SHENZHEN, BEIJING, mode="rail", date_text="2026-11-22",
            origin_city="深圳", destination_city="北京",
        )
    assert excinfo.value.reason == "no_service"
    assert "没有" in excinfo.value.message


def test_build_trip_raises_sold_out_when_every_direct_train_is_sold_out(monkeypatch):
    """余票全「无」不能当成可行方案；报 sold_out，让模型转入中转拆段。"""
    pool = [dict(_train(no="G79"), seats={"二等座": "无", "一等座": "无"})]
    _stub_sources(monkeypatch, trains=pool, board=RAIL_BOARD, alight=RAIL_ALIGHT)
    with pytest.raises(intercity.RailError) as excinfo:
        intercity.build_trip(
            SHENZHEN, BEIJING, mode="rail", date_text="2026-11-22",
            origin_city="深圳", destination_city="北京",
        )
    assert excinfo.value.reason == "sold_out"
    assert "售罄" in excinfo.value.message


def test_build_trip_flight_never_invents_a_schedule(monkeypatch):
    """航班没有班次来源：时刻一律留空、时长标 estimated。"""
    monkeypatch.setattr(
        intercity, "_city_of",
        lambda point: "深圳" if point["lat"] < 30 else "北京",
    )
    monkeypatch.setattr(intercity, "_transit_legs", lambda a, b: ([], 40))
    monkeypatch.setattr(
        intercity, "pick_airport",
        lambda city, near: (
            {"name": "深圳宝安国际机场", "lat": 22.639, "lng": 113.811}
            if "深圳" in city else {"name": "北京大兴国际机场", "lat": 39.509, "lng": 116.410}
        ),
    )
    trip = intercity.build_trip(
        SHENZHEN, BEIJING, mode="flight", date_text="2026-11-22",
        origin_city="深圳", destination_city="北京",
    )
    option = trip["option"]
    assert option["estimated"] is True
    assert option["code"] == ""
    assert option["depart"] == ""
    assert trip["timing"]["feasible"] is None
    assert "航班时刻没有真实来源" in trip["note"]


# ------------------------------------------------------------------ 工具外壳


def test_tool_returns_json_and_drops_the_geometry(monkeypatch):
    """几何（几百个点）只给地图接口；模型上下文里只留时刻与站名。"""
    _stub_sources(monkeypatch, board=RAIL_BOARD, alight=RAIL_ALIGHT)
    monkeypatch.setattr(
        intercity, "_resolve_end",
        lambda text: SHENZHEN if "世界" in text else BEIJING,
    )
    out = json.loads(intercity.plan_intercity("世界之窗", "故宫博物院", mode="rail"))
    assert out["ok"] is True
    assert "legs" not in out
    assert "plan_route" in out["note"]


def test_tool_rail_result_carries_12306_booking_link(monkeypatch):
    """每个高铁方案都带 12306 订票链接（预填上车站/下车站/日期），正文提到车次就用它。"""
    from urllib.parse import unquote

    _stub_sources(monkeypatch, board=RAIL_BOARD, alight=RAIL_ALIGHT)
    monkeypatch.setattr(
        intercity, "_resolve_end",
        lambda text: SHENZHEN if "世界" in text else BEIJING,
    )
    out = json.loads(intercity.plan_intercity(
        "世界之窗", "故宫博物院", mode="rail", date="2026-11-22", plan="方案一：G79 深圳北出发",
    ))
    assert out["ok"] is True
    url = unquote(out["booking_url"])
    assert url.startswith(intercity.train.BOOKING_URL_BASE)
    assert "fs=深圳北,IOQ" in url and "ts=北京西,BXP" in url and "date=2026-11-22" in url
    assert "不售票" in out["booking_note"]
    assert "booking_url" in out["note"]
    # 航班方案是估算时刻，不拼订票链接
    assert intercity._rail_booking_info({"mode": "flight", "option": {}}) == {}


def test_tool_reports_bad_mode_without_crashing():
    out = json.loads(intercity.plan_intercity("深圳", "北京", mode="bike"))
    assert "unsupported mode" in out["error"]
    assert "rail" in out["supported"]


def test_tool_reports_unlocatable_place(monkeypatch):
    monkeypatch.setattr(intercity, "_resolve_end", lambda text: None)
    out = json.loads(intercity.plan_intercity("火星基地", "故宫博物院"))
    assert "could not locate the start point" in out["error"]


def test_tool_surfaces_the_rail_error_reason(monkeypatch):
    _stub_sources(monkeypatch, trains=[], board=RAIL_BOARD, alight=RAIL_ALIGHT)
    monkeypatch.setattr(
        intercity, "_resolve_end",
        lambda text: SHENZHEN if "世界" in text else BEIJING,
    )
    out = json.loads(intercity.plan_intercity("世界之窗", "故宫博物院", mode="rail", date="2026-11-22"))
    assert out["reason"] == "no_service"
    assert "IntercityError" in out["error"]
    # 无直达时得提醒模型先走站内中转、再询问是否考虑市内中转
    assert "站内中转" in out["hint"] and "市内中转" in out["hint"]


def test_tool_hints_transfer_when_direct_trains_are_sold_out(monkeypatch):
    pool = [dict(_train(no="G79"), seats={"二等座": "无", "一等座": "无"})]
    _stub_sources(monkeypatch, trains=pool, board=RAIL_BOARD, alight=RAIL_ALIGHT)
    monkeypatch.setattr(
        intercity, "_resolve_end",
        lambda text: SHENZHEN if "世界" in text else BEIJING,
    )
    out = json.loads(intercity.plan_intercity("世界之窗", "故宫博物院", mode="rail", date="2026-11-22"))
    assert out["reason"] == "sold_out"
    assert "售罄" in out["error"]
    assert "站内中转" in out["hint"] and "市内中转" in out["hint"]


def test_build_trip_sold_out_message_names_the_requested_seat_class(monkeypatch):
    pool = [dict(_train(no="G79"), seats={"二等座": "无", "一等座": "有"})]
    _stub_sources(monkeypatch, trains=pool, board=RAIL_BOARD, alight=RAIL_ALIGHT)
    with pytest.raises(intercity.RailError) as excinfo:
        intercity.build_trip(
            SHENZHEN, BEIJING, mode="rail", date_text="2026-11-22",
            origin_city="深圳", destination_city="北京", seat_type="二等座",
        )
    assert excinfo.value.reason == "sold_out"
    assert "二等座" in excinfo.value.message


def _city_transfer_plan():
    """只有跨站（市内中转）方案：深圳北→广州南、广州→北京西。"""
    return _transfer_plan(
        _transfer_leg("G1", "深圳北", "广州南", "08:10", "08:45"),
        _transfer_leg("G2", "广州", "北京西", "09:45", "17:30", "07:45"),
        same_station=False, wait=60, total=560,
    )


def _station_transfer_plan():
    """站内中转方案：深圳北→广州南、广州南→北京西，同站换乘没地铁段。"""
    return _transfer_plan(
        _transfer_leg("G1", "深圳北", "广州南", "08:10", "08:45"),
        _transfer_leg("G2", "广州南", "北京西", "09:05", "17:00", "07:55"),
        same_station=True, wait=20, total=530,
    )


def test_station_transfer_sold_out_asks_user_before_city_transfer(monkeypatch):
    """直达与站内中转都没票、只有市内中转有票时：给 ask_user 询问，不许擅自查。"""
    pool = [dict(_train(no="G79"), seats={"二等座": "无", "一等座": "有"})]
    _stub_sources(monkeypatch, trains=pool, board=RAIL_BOARD, alight=RAIL_ALIGHT)
    monkeypatch.setattr(
        intercity.train, "search_transfer",
        lambda *a, **k: {"ok": True, "plans": [_city_transfer_plan()], "hubs": []},
    )
    monkeypatch.setattr(
        intercity, "_resolve_end",
        lambda text: SHENZHEN if "世界" in text else BEIJING,
    )
    out = json.loads(intercity.plan_intercity(
        "世界之窗", "故宫博物院", mode="rail", date="2026-11-22",
        seat_type="二等座",
    ))
    assert out["reason"] == "station_transfer_sold_out"
    assert out["city_transfer_available"] is True
    assert "二等座" in out["error"]
    assert "广州南" in out["ask_user"]
    assert "是否考虑市内中转" in out["ask_user"]
    assert "可以帮您查询市内中转" in out["ask_user"]
    assert "before they agree" in out["hint"]
    assert "allow_city_transfer=true" in out["hint"]


def test_auto_station_transfer_when_direct_is_sold_out(monkeypatch):
    """直达售罄 → 工具自动用站内中转方案（两段高铁，无地铁段）。"""
    pool = [dict(_train(no="G79"), seats={"二等座": "无", "一等座": "有"})]
    _stub_sources(monkeypatch, trains=pool, board=RAIL_BOARD, alight=RAIL_ALIGHT)
    monkeypatch.setattr(
        intercity.train, "search_transfer",
        lambda *a, **k: {"ok": True, "plans": [_station_transfer_plan()], "hubs": []},
    )
    trip = intercity.build_trip(
        SHENZHEN, BEIJING, mode="rail", date_text="2026-11-22",
        origin_city="深圳", destination_city="北京", seat_type="二等座",
    )
    assert trip["ok"] is True
    option = trip["option"]
    assert option["transfer_kind"] == "station"
    assert option["code"] == "G1/G2"
    assert option["via"] == ["广州南"]
    assert [leg["code"] for leg in option["legs"]] == ["G1", "G2"]
    # 两条城际腿：深圳北站→广州南站、广州南站→北京西站；中间没有换站段
    rails = [leg for leg in trip["legs"] if leg.get("vehicle") == "rail"]
    assert len(rails) == 2
    assert rails[0]["from_stop"]["name"] == "深圳北站"
    assert rails[0]["to_stop"]["name"] == "广州南站"
    assert rails[1]["from_stop"]["name"] == "广州南站"
    assert rails[1]["to_stop"]["name"] == "北京西站"


def test_allow_city_transfer_returns_two_trains_with_metro_between(monkeypatch):
    """用户同意市内中转后：两段高铁之间插入真实的市内换站段。"""
    pool = [dict(_train(no="G79"), seats={"二等座": "无", "一等座": "有"})]
    _stub_sources(monkeypatch, trains=pool, board=RAIL_BOARD, alight=RAIL_ALIGHT)
    monkeypatch.setattr(
        intercity.train, "search_transfer",
        lambda *a, **k: {"ok": True, "plans": [_city_transfer_plan()], "hubs": []},
    )
    trip = intercity.build_trip(
        SHENZHEN, BEIJING, mode="rail", date_text="2026-11-22",
        origin_city="深圳", destination_city="北京", seat_type="二等座",
        allow_city_transfer=True,
    )
    option = trip["option"]
    assert option["transfer_kind"] == "city"
    assert option["code"] == "G1/G2"
    assert option["via"] == ["广州南", "广州"]
    assert option["transfer_minutes"] == 45
    kinds = [leg.get("vehicle") or leg.get("kind") for leg in trip["legs"]]
    # 接驳(2) + 高铁 + 换站公交(2) + 高铁 + 接驳(2)
    assert kinds == ["walk", "subway", "rail", "walk", "subway", "rail", "walk", "subway"]
    rails = [leg for leg in trip["legs"] if leg.get("vehicle") == "rail"]
    assert rails[0]["to_stop"]["name"] == "广州南站"
    assert rails[1]["from_stop"]["name"] == "广州站"


def test_city_transfer_is_skipped_when_metro_cannot_make_the_connection(monkeypatch):
    """换站地铁 45 分钟、两段车间隔只有 20 分钟 → 这方案赶不上，不能返回。"""
    pool = [dict(_train(no="G79"), seats={"二等座": "无", "一等座": "有"})]
    _stub_sources(monkeypatch, trains=pool, board=RAIL_BOARD, alight=RAIL_ALIGHT)
    tight = _transfer_plan(
        _transfer_leg("G1", "深圳北", "广州南", "08:10", "08:45"),
        _transfer_leg("G2", "广州", "北京西", "09:05", "17:00", "07:55"),
        same_station=False, wait=20, total=520,
    )
    monkeypatch.setattr(
        intercity.train, "search_transfer",
        lambda *a, **k: {"ok": True, "plans": [tight], "hubs": []},
    )
    with pytest.raises(intercity.RailError) as excinfo:
        intercity.build_trip(
            SHENZHEN, BEIJING, mode="rail", date_text="2026-11-22",
            origin_city="深圳", destination_city="北京", seat_type="二等座",
            allow_city_transfer=True,
        )
    # 市内中转全赶不上 → 退回直达错误（售罄），不返回一个换不上的方案
    assert excinfo.value.reason == "sold_out"


def test_candidate_transfers_split_station_and_city_sorted(monkeypatch):
    station = _station_transfer_plan()
    city = _city_transfer_plan()
    broken = _transfer_plan(
        _transfer_leg("G9", "深圳北", "广州南", "08:10", "08:45",
                      seats={"二等座": "无", "一等座": "有"}),
        _transfer_leg("G10", "广州南", "北京西", "09:05", "17:00", "07:55"),
        same_station=True, wait=20, total=500,
    )
    st, ct = intercity.candidate_transfers(
        [station, city, broken], ["深圳北"], ["北京西"], seat_type="二等座",
    )
    assert [p["legs"][0]["code"] for p in st] == ["G1"]
    assert [p["legs"][0]["code"] for p in ct] == ["G1"]
    assert st and ct and st[0] is not ct[0]


def test_plan_intercity_ok_for_station_transfer(monkeypatch):
    """工具层：直达售罄但站内中转有票 → 直接返回 ok（transfer_kind=station）。"""
    pool = [dict(_train(no="G79"), seats={"二等座": "无", "一等座": "有"})]
    _stub_sources(monkeypatch, trains=pool, board=RAIL_BOARD, alight=RAIL_ALIGHT)
    monkeypatch.setattr(
        intercity.train, "search_transfer",
        lambda *a, **k: {
            "ok": True,
            "plans": [
                _transfer_plan(
                    _transfer_leg("G1", "深圳北", "广州南", "08:10", "08:45"),
                    _transfer_leg("G2", "广州南", "北京西", "09:05", "17:00", "07:55"),
                    same_station=True, wait=20, total=530,
                )
            ],
            "hubs": [],
        },
    )
    monkeypatch.setattr(
        intercity, "_resolve_end",
        lambda text: SHENZHEN if "世界" in text else BEIJING,
    )
    out = json.loads(intercity.plan_intercity(
        "世界之窗", "故宫博物院", mode="rail", date="2026-11-22",
        seat_type="二等座",
    ))
    assert out["ok"] is True
    assert out["option"]["transfer_kind"] == "station"
    assert [leg["code"] for leg in out["option"]["legs"]] == ["G1", "G2"]


def test_tool_passes_depart_after_into_the_12306_query(monkeypatch):
    """只拿最早 20 趟回来再筛，会把 11:30 之后的车全截掉，误报"没有直达"。

    2026-12-24 实测：贵阳北→毕节 11:30 之后有 C5874/C6382 等多趟，
    但 ``search_train`` 默认只回最早 20 趟（最晚 11:18），下午全被丢掉。
    """
    _stub_sources(monkeypatch, trains=[], board=RAIL_BOARD, alight=RAIL_ALIGHT)
    seen = []

    def fake_query(from_station, to_station, date_text, limit=20, earliest_depart=""):
        seen.append(earliest_depart)
        return [_train(no="C5874", depart="11:30", arrive="12:45")]

    monkeypatch.setattr(intercity, "_train_query", fake_query)
    monkeypatch.setattr(
        intercity, "_resolve_end",
        lambda text: SHENZHEN if "世界" in text else BEIJING,
    )
    out = json.loads(
        intercity.plan_intercity(
            "世界之窗", "故宫博物院", mode="rail", date="2026-11-22", depart_after="11:30"
        )
    )
    assert out.get("ok") is True, out
    assert seen and seen[0] == "11:30"
    assert out["option"]["code"] == "C5874"


def test_core_stations_drop_county_stations():
    """by_city 会把下辖县的站也算进来：遵义排第一的是桐梓北。

    不筛掉的话 贵阳北站→遵义站 会挑到开往桐梓东的车（2026-12-24 实测）。
    """
    assert intercity._core_stations("遵义", ["桐梓北", "桐梓东", "遵义", "遵义西"]) == [
        "遵义",
        "遵义西",
    ]
    assert intercity._core_stations("深圳", ["福田", "深圳北", "深圳"]) == ["深圳北", "深圳"]
    # 一个主城站都没有才退回全表（不猜）
    assert intercity._core_stations("某地", ["甲", "乙"]) == ["甲", "乙"]


def test_plan_intercity_pins_the_requested_train_and_echoes_plan_label(monkeypatch):
    """多趟高铁供选择：train_code 钉住指定车次，plan 标签原样回传给路线页分组。"""
    pool = [
        _train(no="G79", depart="08:00", arrive="16:08"),
        _train(no="G2944", depart="09:10", arrive="17:20"),
    ]
    _stub_sources(monkeypatch, trains=pool, board=RAIL_BOARD, alight=RAIL_ALIGHT)
    monkeypatch.setattr(
        intercity, "_resolve_end",
        lambda text: SHENZHEN if "世界" in text else BEIJING,
    )

    first = json.loads(intercity.plan_intercity(
        "世界之窗", "故宫博物院", mode="rail", date="2026-11-22",
        plan="方案一：G79 深圳北出发",
    ))
    assert first.get("ok") is True, first
    assert first["option"]["code"] == "G79"
    assert first["plan"] == "方案一：G79 深圳北出发"

    second = json.loads(intercity.plan_intercity(
        "世界之窗", "故宫博物院", mode="rail", date="2026-11-22",
        train_code=" g2944 ", plan="方案二：G2944 深圳北出发",
    ))
    assert second.get("ok") is True, second
    assert second["option"]["code"] == "G2944"
    assert second["plan"] == "方案二：G2944 深圳北出发"

    # 缓存 key 带上 prefer_code：同参数再次调用仍选中 G2944；不带 train_code 的调用
    # 仍选最早一班 G79，且不会残留上一次的 plan 标签。
    again = json.loads(intercity.plan_intercity(
        "世界之窗", "故宫博物院", mode="rail", date="2026-11-22",
        train_code="G2944",
    ))
    assert again["option"]["code"] == "G2944"
    plain = json.loads(intercity.plan_intercity(
        "世界之窗", "故宫博物院", mode="rail", date="2026-11-22",
    ))
    assert plain["option"]["code"] == "G79"
    assert "plan" not in plain


def test_intercity_schema_exposes_train_code_and_plan():
    from agent_harness.tools import build_default_registry

    spec = build_default_registry().get("plan_intercity")
    assert spec is not None
    props = spec.parameters["properties"]
    assert "train_code" in props
    assert "plan" in props
    assert props["train_code"].get("default") == ""
    assert props["plan"].get("default") == ""
