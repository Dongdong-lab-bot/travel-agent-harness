"""中转行程（方案 B）拆段的前端行为测试 —— 用 node 真跑 ``splitCrossSeg``。

- 直达：接驳 → 高铁 → 接驳（原逻辑不变）。
- 站内中转（同站换乘）：接驳 → 高铁1 → 高铁2 → 接驳（中间没有换站段，不出 xfer 卡）。
- 市内中转（跨站换乘）：接驳 → 高铁1 → 市内换站（地铁/公交）→ 高铁2 → 接驳，
  两段高铁各自显示自己的班次、时刻、上下站，中间夹一张 ``|xfer`` 市内段卡片。

后端 ``build_trip(allow_city_transfer=True)`` 产出的 ``trip`` 经 ``/api/intercity``
清洗后就是下面的形状（``option.legs`` 两段车次 + ``legs`` 里两条 rail 之间插换站腿）。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TABS = (ROOT / "webapp" / "tabs.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(not NODE, reason="本机没有 node，跳过拆段行为验证")


_NODE_DRIVER = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.env.TABS_PATH, "utf8");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const placeName = function (n) {
  return String((n && n.name) || "")
    .replace(/\s+/g, "")
    .replace(/[（(][^)）]*[)）]/g, "");
};
const noop = function () {};
const sandbox = {
  window: {
    App: {
      S: {}, api: noop, $: noop, $$: function () { return []; },
      esc: function (s) { return String(s); }, placeName: placeName,
      loadingHtml: function () { return ""; },
    },
    addEventListener: noop,
  },
  document: {
    addEventListener: noop,
    querySelector: function () { return null; },
    querySelectorAll: function () { return []; },
  },
  console: console,
  setTimeout: setTimeout, clearTimeout: clearTimeout,
  location: { pathname: "/" },
  fetch: noop,
  localStorage: { getItem: function () { return null; }, setItem: noop },
};
vm.runInNewContext(code, sandbox);
const Tabs = sandbox.window.Tabs;
const out = payload.cases.map(function (c) {
  return {
    rideIndex: Tabs.crossRideIndex(c.trip),
    parts: Tabs.splitCrossSeg(c.cx, c.trip),
  };
});
process.stdout.write(JSON.stringify(out));
"""


def _run(cases: list[dict]) -> list[dict]:
    env = dict(os.environ, TABS_PATH=str(ROOT / "webapp" / "tabs.js"))
    proc = subprocess.run(
        [NODE, "-e", _NODE_DRIVER],
        input=json.dumps({"cases": cases}, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
        check=True,
    )
    return json.loads(proc.stdout)


# ----------------------------------------------------------------------
# 造数据
# ----------------------------------------------------------------------

ORIGIN = {"name": "坪山区创景路", "lat": 22.70, "lng": 114.33}
DEST = {"name": "茂名市", "lat": 21.66, "lng": 110.92}
SHENZHEN_NORTH = {"name": "深圳北站", "lat": 22.609, "lng": 114.029}
GUANGZHOU = {"name": "广州站", "lat": 23.149, "lng": 113.257}
GUANGZHOU_SOUTH = {"name": "广州南站", "lat": 22.989, "lng": 113.269}
MAOMING = {"name": "茂名站", "lat": 21.666, "lng": 110.925}


def _pt(name: str, lat: float, lng: float) -> dict:
    return {"name": name, "lat": lat, "lng": lng}


def _walk(frm: dict, to: dict, minutes: int, meters: int) -> dict:
    return {
        "kind": "walk",
        "points": [frm, to],
        "from_stop": frm,
        "to_stop": to,
        "duration_minutes": minutes,
        "distance_meters": meters,
    }


def _rail(frm: dict, to: dict, line: str, minutes: int, meters: int) -> dict:
    return {
        "kind": "ride",
        "points": [frm, to],
        "vehicle": "rail",
        "line": line,
        "from_stop": frm,
        "to_stop": to,
        "duration_minutes": minutes,
        "distance_meters": meters,
        "station_count": 3,
    }


def _subway(frm: dict, to: dict, line: str, minutes: int, meters: int) -> dict:
    return {
        "kind": "ride",
        "points": [frm, to],
        "vehicle": "subway",
        "line": line,
        "from_stop": frm,
        "to_stop": to,
        "duration_minutes": minutes,
        "distance_meters": meters,
        "station_count": 14,
    }


def _cx(from_: dict, to: dict) -> dict:
    return {
        "key": "c1|ride",
        "artId": "a1",
        "mode": "rail",
        "scope": "cross",
        "planKey": "rail|p1",
        "planMode": "rail",
        "from": from_,
        "to": to,
        "date": "2026-10-01",
    }


def _spec(code: str, a: dict, b: dict, depart: str, arrive: str, minutes: int) -> dict:
    return {
        "code": code,
        "from_station": a["name"],
        "to_station": b["name"],
        "depart": depart,
        "arrive": arrive,
        "ride_minutes": minutes,
        "seats": {"二等座": "有"},
    }


def _city_transfer_trip() -> dict:
    """深圳北 →广州（G6011），地铁2号线 广州站→广州南站，G6083 广州南→茂名。"""
    legs = [
        _walk(ORIGIN, SHENZHEN_NORTH, 35, 32000),
        _rail(SHENZHEN_NORTH, GUANGZHOU, "G6011", 37, 102000),
        _walk(GUANGZHOU, _pt("广州火车站地铁站", 23.148, 113.258), 5, 350),
        _subway(
            _pt("广州火车站地铁站", 23.148, 113.258),
            _pt("广州南站地铁站", 22.988, 113.268),
            "地铁2号线",
            36,
            20000,
        ),
        _rail(GUANGZHOU_SOUTH, MAOMING, "G6083", 140, 350000),
        _walk(MAOMING, DEST, 12, 4000),
    ]
    return {
        "mode": "rail",
        "option": {
            "code": "G6011/G6083",
            "depart": "08:10",
            "arrive": "12:50",
            "from_station": "深圳北",
            "to_station": "茂名",
            "transfer_kind": "city",
            "via": ["广州", "广州南"],
            "transfer_wait_minutes": 103,
            "transfer_minutes": 46,
            "ride_minutes": 177,
            "legs": [
                _spec("G6011", SHENZHEN_NORTH, GUANGZHOU, "08:10", "08:47", 37),
                _spec("G6083", GUANGZHOU_SOUTH, MAOMING, "10:30", "12:50", 140),
            ],
        },
        "timing": {},
        "legs": legs,
    }


def _station_transfer_trip() -> dict:
    """站内中转：两段高铁都在广州南站，中间没有换站腿，不该多出 xfer 卡。"""
    legs = [
        _walk(ORIGIN, SHENZHEN_NORTH, 35, 32000),
        _rail(SHENZHEN_NORTH, GUANGZHOU_SOUTH, "G6011", 30, 102000),
        _rail(GUANGZHOU_SOUTH, MAOMING, "G6083", 140, 350000),
        _walk(MAOMING, DEST, 12, 4000),
    ]
    return {
        "mode": "rail",
        "option": {
            "code": "G6011/G6083",
            "depart": "08:10",
            "arrive": "12:50",
            "from_station": "深圳北",
            "to_station": "茂名",
            "transfer_kind": "station",
            "via": ["广州南"],
            "transfer_wait_minutes": 100,
            "legs": [
                _spec("G6011", SHENZHEN_NORTH, GUANGZHOU_SOUTH, "08:10", "08:40", 30),
                _spec("G6083", GUANGZHOU_SOUTH, MAOMING, "10:20", "12:50", 140),
            ],
        },
        "timing": {},
        "legs": legs,
    }


def _direct_trip() -> dict:
    legs = [
        _walk(ORIGIN, SHENZHEN_NORTH, 35, 32000),
        _rail(SHENZHEN_NORTH, MAOMING, "G6083", 175, 452000),
        _walk(MAOMING, DEST, 12, 4000),
    ]
    return {
        "mode": "rail",
        "option": {
            "code": "G6083",
            "depart": "08:10",
            "arrive": "12:50",
            "from_station": "深圳北",
            "to_station": "茂名",
            "ride_minutes": 175,
            "via": ["广州南"],
        },
        "timing": {},
        "legs": legs,
    }


# ----------------------------------------------------------------------
# 用例
# ----------------------------------------------------------------------


def test_city_transfer_splits_into_five_segments_with_metro_between():
    got = _run([{"cx": _cx(ORIGIN, DEST), "trip": _city_transfer_trip()}])[0]
    parts = got["parts"]
    assert [p["key"] for p in parts] == [
        "c1|ride|acc",
        "c1|ride|ride1",
        "c1|ride|xfer",
        "c1|ride|ride2",
        "c1|ride|egr",
    ]
    assert [p["mode"] for p in parts] == ["transit", "rail", "transit", "rail", "transit"]
    # 五段同属一个方案组，分组展示时不会被拆散
    assert {p["planKey"] for p in parts} == {"rail|p1"}
    assert got["rideIndex"] == 1

    ride1, xfer, ride2 = parts[1], parts[2], parts[3]
    assert ride1["from"]["name"] == "深圳北站"
    assert ride1["to"]["name"] == "广州站"
    assert ride1["minutes"] == 37
    assert ride1["trip"]["option"]["code"] == "G6011"
    assert ride1["trip"]["option"]["depart"] == "08:10"
    assert ride1["rideOnly"] is True and ride1["via"] == []

    # 中间的换站段：一张普通市内公交卡，带地铁线路与逐步骤
    assert xfer["scope"] == "city" and xfer["derived"] is True
    assert xfer["from"]["name"] == "广州站"
    assert xfer["to"]["name"] == "广州南站"
    assert xfer["minutes"] == 41
    assert xfer["km"] == 20.4
    assert [c["kind"] for c in xfer["legs"]] == ["walk", "subway"]
    assert any(s["line"] == "地铁2号线" for s in xfer["steps"])
    assert xfer["steps"][1]["from"] == "广州火车站地铁站"
    assert xfer["steps"][1]["to"] == "广州南站地铁站"

    assert ride2["from"]["name"] == "广州南站"
    assert ride2["to"]["name"] == "茂名站"
    assert ride2["minutes"] == 140
    assert ride2["trip"]["option"]["code"] == "G6083"
    assert ride2["trip"]["option"]["depart"] == "10:30"
    # 第一段的高铁卡不能被第二段认领（否则两段会都显示 G6083）
    assert ride1["trip"]["option"]["code"] != ride2["trip"]["option"]["code"]

    assert parts[0]["from"]["name"] == "坪山区创景路"
    assert parts[0]["to"]["name"] == "深圳北站"
    assert parts[4]["from"]["name"] == "茂名站"
    assert parts[4]["to"]["name"] == "茂名市"


def test_station_transfer_has_no_city_transfer_card():
    got = _run([{"cx": _cx(ORIGIN, DEST), "trip": _station_transfer_trip()}])[0]
    parts = got["parts"]
    assert [p["key"] for p in parts] == [
        "c1|ride|acc",
        "c1|ride|ride1",
        "c1|ride|ride2",
        "c1|ride|egr",
    ]
    assert parts[1]["trip"]["option"]["code"] == "G6011"
    assert parts[2]["trip"]["option"]["code"] == "G6083"
    # 同站换乘：第一段下车站就是第二段上车站
    assert parts[1]["to"]["name"] == parts[2]["from"]["name"] == "广州南站"
    assert all(p.get("key") != "c1|ride|xfer" for p in parts)


def test_direct_trip_keeps_the_old_three_segments():
    got = _run([{"cx": _cx(ORIGIN, DEST), "trip": _direct_trip()}])[0]
    parts = got["parts"]
    assert [p["key"] for p in parts] == ["c1|ride|acc", "c1|ride|ride", "c1|ride|egr"]
    ride = parts[1]
    assert ride["trip"]["option"]["code"] == "G6083"
    assert ride["minutes"] == 175
    assert ride["via"] == ["广州南"]
    assert parts[2]["km"] == 4.0


def test_unrecognised_second_leg_returns_null_instead_of_guessing():
    """trip 里认不出第二段高铁时整段不拆（宁可原样显示复合段，也不编）。"""
    trip = _city_transfer_trip()
    trip["legs"] = trip["legs"][:2]  # 只剩第一段高铁，没有 G6083
    got = _run([{"cx": _cx(ORIGIN, DEST), "trip": trip}])[0]
    assert got["parts"] is None
