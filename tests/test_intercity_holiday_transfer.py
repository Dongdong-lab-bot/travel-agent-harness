"""节假日「直达售罄 → 站内中转 / 市内中转」的离线假数据回归测试。

场景来自用户反馈：深圳坪山 → 茂名，直达车次余票全「无」，
但 深圳北→广州南（或 广州）、广州南→茂名 分别有票。

已落地的漏斗（方案 B）：
- 按用户指定席别（如二等座）筛余票；
- 直达无票时工具自动调用 12306 中转查询（``train.search_transfer``）：
  有站内中转（同站换乘）直接返回 ``transfer_kind="station"``；
  只有市内中转（跨站换乘）有票时返回 ``station_transfer_sold_out`` 与 ``ask_user``
  询问文案，用户同意后带 ``allow_city_transfer=True`` 再查，返回
  ``transfer_kind="city"``，两段高铁之间插入真实的市内换站段。
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from agent_harness.tools import intercity, train

ROOT = Path(__file__).resolve().parent.parent

# 假 12306 站名字典：只放这次用到的站
_STATIONS = {
    "深圳": ["深圳", "深圳北", "深圳东", "福田", "光明城"],
    "广州": ["广州", "广州东", "广州南", "广州北", "庆盛"],
    "茂名": ["茂名", "茂名西"],
}
_COORDS = {
    "深圳北站": (22.6150, 114.0350),
    "广州站": (23.1490, 113.2570),
    "广州南站": (22.9890, 113.2690),
    "茂名站": (21.6760, 110.9250),
}
_TRAVEL_DAY = (date.today() + timedelta(days=3)).isoformat()


def _index() -> dict[str, object]:
    by_name: dict[str, str] = {}
    by_code: dict[str, str] = {}
    by_city: dict[str, list[str]] = {}
    for seq, (city, names) in enumerate(_STATIONS.items(), start=1):
        by_city[city] = list(names)
        for name in names:
            code = f"X{seq:02d}"
            by_name[name] = code
            by_code[code] = name
    return {"by_name": by_name, "by_code": by_code, "by_city": by_city}


def _train(no, frm, to, depart, arrive, duration, seats):
    return {
        "train_no": no, "from_station": frm, "to_station": to,
        "start_station": frm, "end_station": to,
        "depart_time": depart, "arrive_time": arrive, "duration": duration,
        "bookable_online": True, "date": _TRAVEL_DAY, "seats": seats,
    }


def _fake_search(from_station, to_station, date_text, max_results=8,
                 with_price=False, earliest_depart=""):
    """节假日：深圳→茂名 直达全部售罄；深圳北→广州、广州南→茂名 有票。"""
    from_city = next((c for c, ns in _STATIONS.items() if from_station in ns), "")
    to_city = next((c for c, ns in _STATIONS.items() if to_station in ns), "")
    trains: list[dict] = []
    if from_city == "深圳" and to_city == "茂名":
        trains = [
            _train("G6080", "深圳北", "茂名", "08:30", "11:10", "02:40",
                   {"二等座": "无", "一等座": "无"}),
            _train("G6082", "深圳北", "茂名", "13:05", "15:50", "02:45", {"二等座": "无"}),
        ]
    elif from_city == "深圳" and to_city == "广州":
        trains = [
            _train("G6011", "深圳北", "广州", "08:10", "08:45", "00:35",
                   {"二等座": "有", "一等座": "有"}),
        ]
    elif from_city == "广州" and to_city == "茂名":
        trains = [
            _train("G6081", "广州南", "茂名", "09:20", "11:40", "02:20", {"二等座": "12"}),
            _train("G6083", "广州南", "茂名", "10:30", "12:50", "02:20", {"二等座": "有"}),
        ]
    if earliest_depart:
        trains = [item for item in trains if item["depart_time"] >= earliest_depart]
    return json.dumps(
        {"from": from_station, "to": to_station, "date": date_text,
         "count": len(trains), "trains": trains, "source": "fake-12306"},
        ensure_ascii=False,
    )


def _leg(code, frm, to, depart, arrive, duration, second_class="有"):
    return {
        "code": code, "from_station": frm, "to_station": to,
        "depart": depart, "arrive": arrive, "duration": duration,
        "date": _TRAVEL_DAY, "seats": {"二等座": second_class},
    }


def _station_transfer_plan():
    """站内中转：深圳北→广州南、广州南→茂名，同站换乘。"""
    return {
        "hub": "广州南", "same_station": True, "same_train": False,
        "wait_minutes": 105, "total_minutes": 280,
        "depart": "08:10", "arrive": "12:50",
        "legs": [
            _leg("G6011", "深圳北", "广州南", "08:10", "08:45", "00:35"),
            _leg("G6083", "广州南", "茂名", "10:30", "12:50", "02:20"),
        ],
    }


def _city_transfer_plan():
    """市内中转：深圳北→广州站、广州站→广州南站（地铁 46 分钟）、广州南→茂名。"""
    return {
        "hub": "广州-广州南", "same_station": False, "same_train": False,
        "wait_minutes": 105, "total_minutes": 280,
        "depart": "08:10", "arrive": "12:50",
        "legs": [
            _leg("G6011", "深圳北", "广州", "08:10", "08:45", "00:35"),
            _leg("G6083", "广州南", "茂名", "10:30", "12:50", "02:20"),
        ],
    }


@pytest.fixture(autouse=True)
def _holiday_12306(monkeypatch):
    intercity.reset_cache()
    monkeypatch.setattr(train, "load_station_index", lambda session: (_index(), None))
    monkeypatch.setattr(train, "search_train", _fake_search)
    # 直达无票时会自动查 12306 官方中转；默认没有中转方案，中转用例自己给
    monkeypatch.setattr(
        train, "search_transfer",
        lambda *a, **k: {"ok": True, "plans": [], "hubs": [], "can_query": False},
    )
    monkeypatch.setattr(
        intercity, "_place_point",
        lambda name, city="": (
            {"name": name, "lat": _COORDS[name][0], "lng": _COORDS[name][1]}
            if name in _COORDS else None
        ),
    )
    monkeypatch.setattr(
        intercity, "_transit_legs",
        lambda a, b: (
            [
                {"kind": "walk", "points": [{"lat": a["lat"], "lng": a["lng"]},
                                            {"lat": a["lat"] + 0.001, "lng": a["lng"]}]},
                {"kind": "ride", "vehicle": "subway", "line": "地铁2号线",
                 "points": [{"lat": a["lat"] + 0.001, "lng": a["lng"]},
                            {"lat": b["lat"], "lng": b["lng"]}]},
            ] if 15 < intercity.haversine_km(a, b) < 25 else [],
            46 if 15 < intercity.haversine_km(a, b) < 25 else 18,
        ),
    )
    monkeypatch.setattr(
        intercity, "_city_of",
        lambda point: "茂名" if point["lat"] < 22.3 else ("广州" if point["lat"] > 22.9 else "深圳"),
    )
    yield
    intercity.reset_cache()


def test_sold_out_direct_never_becomes_a_ticketless_plan():
    """坪山创景路→茂名：直达 G6080/G6082 全「无」，不能再返回 ok 的无票方案。"""
    out = json.loads(intercity.plan_intercity(
        "22.6890,114.3400", "21.6600,110.9200", mode="rail", date=_TRAVEL_DAY,
    ))
    assert out.get("ok") is not True
    assert out["reason"] == "sold_out"
    assert "售罄" in out["error"]
    assert "G6080" not in json.dumps(out, ensure_ascii=False)
    # 回退也查过中转（站内 + 市内）仍无票时才给这个提示
    assert "站内中转" in out["hint"] and "市内中转" in out["hint"]


def test_auto_station_transfer_on_holiday(monkeypatch):
    """直达售罄，但站内中转有票：工具一次调用直接返回两段高铁行程。"""
    monkeypatch.setattr(
        train, "search_transfer",
        lambda *a, **k: {"ok": True, "plans": [_station_transfer_plan()], "hubs": []},
    )
    intercity.reset_cache()
    trip = intercity.build_trip(
        {"name": "坪山创景路", "lat": 22.6890, "lng": 114.3400},
        {"name": "长隆野生动物园", "lat": 21.6600, "lng": 110.9200},
        mode="rail", date_text=_TRAVEL_DAY, origin_city="深圳", destination_city="茂名",
        seat_type="二等座",
    )
    option = trip["option"]
    assert option["transfer_kind"] == "station"
    assert option["code"] == "G6011/G6083"
    assert option["via"] == ["广州南"]
    assert [(leg["code"], leg["from_station"], leg["to_station"]) for leg in option["legs"]] == [
        ("G6011", "深圳北", "广州南"),
        ("G6083", "广州南", "茂名"),
    ]
    # 两段高铁腿（同站换乘没有换站段）
    rails = [leg for leg in trip["legs"] if leg.get("vehicle") == "rail"]
    assert len(rails) == 2
    assert rails[0]["from_stop"]["name"] == "深圳北站"
    assert rails[0]["to_stop"]["name"] == "广州南站"
    assert rails[1]["from_stop"]["name"] == "广州南站"
    assert rails[1]["to_stop"]["name"] == "茂名站"


def test_city_transfer_needs_consent_then_returns_metro_between_trains(monkeypatch):
    """只有市内中转有票：先问用户；同意后带 allow_city_transfer=True 返回高铁+地铁+高铁。"""
    monkeypatch.setattr(
        train, "search_transfer",
        lambda *a, **k: {"ok": True, "plans": [_city_transfer_plan()], "hubs": []},
    )
    intercity.reset_cache()

    ask = json.loads(intercity.plan_intercity(
        "22.6890,114.3400", "21.6600,110.9200", mode="rail", date=_TRAVEL_DAY,
        seat_type="二等座",
    ))
    assert ask.get("ok") is not True
    assert ask["reason"] == "station_transfer_sold_out"
    assert ask["city_transfer_available"] is True
    assert "是否考虑市内中转" in ask["ask_user"]
    assert "可以帮您查询市内中转" in ask["ask_user"]
    assert "广州南" in ask["ask_user"]

    intercity.reset_cache()
    out = json.loads(intercity.plan_intercity(
        "22.6890,114.3400", "21.6600,110.9200", mode="rail", date=_TRAVEL_DAY,
        seat_type="二等座", allow_city_transfer=True,
    ))
    assert out["ok"] is True
    option = out["option"]
    assert option["transfer_kind"] == "city"
    assert option["code"] == "G6011/G6083"
    assert option["via"] == ["广州", "广州南"]
    assert option["transfer_minutes"] == 46
    assert [(leg["from_station"], leg["to_station"]) for leg in option["legs"]] == [
        ("深圳北", "广州"),
        ("广州南", "茂名"),
    ]

    # 几何：第一段高铁 → 地铁换站段 → 第二段高铁
    intercity.reset_cache()
    trip = intercity.build_trip(
        {"name": "坪山创景路", "lat": 22.6890, "lng": 114.3400},
        {"name": "长隆野生动物园", "lat": 21.6600, "lng": 110.9200},
        mode="rail", date_text=_TRAVEL_DAY, origin_city="深圳", destination_city="茂名",
        seat_type="二等座", allow_city_transfer=True,
    )
    rails = [leg for leg in trip["legs"] if leg.get("vehicle") == "rail"]
    assert [r["from_stop"]["name"] for r in rails] == ["深圳北站", "广州南站"]
    assert [r["to_stop"]["name"] for r in rails] == ["广州站", "茂名站"]
    i1 = trip["legs"].index(rails[0])
    i2 = trip["legs"].index(rails[1])
    between = trip["legs"][i1 + 1:i2]
    assert len(between) == 2 and between[-1]["vehicle"] == "subway"
    assert between[-1]["line"] == "地铁2号线"
    # 换站段从到达站（广州站）出发、到下一段的上车站（广州南站）
    assert between[0]["points"][0] == {"lat": 23.149, "lng": 113.257}
    assert between[-1]["points"][-1] == {"lat": 22.989, "lng": 113.269}


def test_split_transfer_legs_are_bookable():
    """单独调两段（非自动中转路径）也有票：深圳北→广州、广州南→茂名。"""
    leg1 = json.loads(intercity.plan_intercity(
        "22.6150,114.0350", "23.1490,113.2570", mode="rail", date=_TRAVEL_DAY,
    ))
    assert leg1["ok"] is True
    assert leg1["option"]["code"] == "G6011"
    assert (leg1["option"]["from_station"], leg1["option"]["to_station"]) == ("深圳北", "广州")
    assert leg1["option"]["arrive"] == "08:45"

    intercity.reset_cache()
    leg2 = json.loads(intercity.plan_intercity(
        "22.9890,113.2690", "21.6760,110.9250", mode="rail", date=_TRAVEL_DAY,
        depart_after="09:50",
    ))
    assert leg2["ok"] is True
    assert leg2["option"]["code"] == "G6083"
    assert (leg2["option"]["from_station"], leg2["option"]["to_station"]) == ("广州南", "茂名")
    assert leg2["timing"]["feasible"] is True


def test_seat_class_filters_and_triggers_transfer(monkeypatch):
    """用户说「查二等座」，直达只剩一等座有票时也要走中转。"""
    def search_first_class_only(f, t, d, max_results=8, with_price=False, earliest_depart=""):
        raw = json.loads(_fake_search(f, t, d, max_results, with_price, earliest_depart))
        for item in raw["trains"]:
            if item["train_no"] == "G6080":
                item["seats"] = {"二等座": "无", "一等座": "有"}
        return json.dumps(raw, ensure_ascii=False)

    monkeypatch.setattr(train, "search_train", search_first_class_only)
    intercity.reset_cache()
    no_second = json.loads(intercity.plan_intercity(
        "22.6890,114.3400", "21.6600,110.9200", mode="rail", date=_TRAVEL_DAY,
        seat_type="二等座",
    ))
    assert no_second["reason"] == "sold_out"
    assert "二等座" in no_second["error"]
    assert "G6080" not in json.dumps(no_second, ensure_ascii=False)

    intercity.reset_cache()
    first_ok = json.loads(intercity.plan_intercity(
        "22.6890,114.3400", "21.6600,110.9200", mode="rail", date=_TRAVEL_DAY,
        seat_type="一等座",
    ))
    assert first_ok["ok"] is True
    assert first_ok["option"]["code"] == "G6080"
    assert first_ok["seat_type"] == "一等座"


def test_transfer_plans_must_have_the_requested_seat_class(monkeypatch):
    """中转方案也按席别筛：只有一等座有票的中转不算可坐。"""
    plan = _station_transfer_plan()
    for leg in plan["legs"]:
        leg["seats"] = {"二等座": "无", "一等座": "有"}
    monkeypatch.setattr(
        train, "search_transfer",
        lambda *a, **k: {"ok": True, "plans": [plan], "hubs": []},
    )
    intercity.reset_cache()
    out = json.loads(intercity.plan_intercity(
        "22.6890,114.3400", "21.6600,110.9200", mode="rail", date=_TRAVEL_DAY,
        seat_type="二等座",
    ))
    assert out.get("ok") is not True
    assert out["reason"] == "sold_out"


def test_prompt_guides_model_on_sold_out():
    prompt = (ROOT / "agent_harness" / "prompt_sections.py").read_text(encoding="utf-8")
    assert "直达 → 站内中转 → 市内中转" in prompt
    assert "seat_type" in prompt
    assert "allow_city_transfer" in prompt
    assert "可以帮用户查询市内中转" in prompt
