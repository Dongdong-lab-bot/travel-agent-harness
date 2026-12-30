"""流程页天气 / 路线卡片时间行（2026-12-29 用户反馈）。

1. 流程页（垂直时间线）太单调：加逐日/分时段天气预报（来自 ``plan_itinerary(weather=...)``）、
   交通时刻、被撤时段原因；流程项直接照抄工具返回的行程，不再显示「没排进日程」。
2. 每段路线要有「出发时间 → 到达时间」：市内侧由 ``plan_route(depart_time=...)``
   给出出发与预计到达；跨城拆出的接驳段用 ``timing.must_leave_by`` 建议出发 +
   接驳耗时算预计到达；高铁 / 航班直接抄班次发到时刻（不编时刻）。

纯函数行为用 node 真跑（与 test_webapp_route_groups.py 同一套驱动方式；无 node 则跳过）。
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
CSS = (ROOT / "webapp" / "style.css").read_text(encoding="utf-8")
NODE = shutil.which("node")


def _block(start: str, end: str) -> str:
    return TABS[TABS.index(start) : TABS.index(end)]


# ----------------------------------------------------------------------
# 源码层：字段、渲染位置与样式
# ----------------------------------------------------------------------


def test_cross_and_train_segments_write_time_fields():
    split = _block("function splitCrossSeg(", "function rideIndexAfter(")
    # 接驳段：建议出发 → 预计到达；高铁段：抄班次发到时刻；出站/换站段：到达 + 分钟
    assert "estTimeFields(timing.must_leave_by, accMins" in split
    assert "rideTimeFields(" in split
    assert 'estTimeFields(rideTime.arriveTime, xMins' in split
    assert "estTimeFields(opt.arrive, egrMins" in split
    assert split.count("arriveTime:") >= 4
    train = _block("function trainCrossSeg(", "function interleaveCityCross(")
    assert "rideTimeFields(depart, arrive" in train
    assert "departTime: railTime.departTime" in train


def test_card_renders_time_row_between_path_and_meta():
    card = _block("function segCardHtml(", "function optOf(")
    assert card.index("seg-path") < card.index("segTimeHtml(v)") < card.index("seg-meta")
    apply = _block("function applyTrip(", "function replanNote(")
    assert "segTimeHtml(view)" in apply
    assert 'querySelector(".seg-time")' in apply
    assert "insertAdjacentHTML" in apply
    view = _block("function segView(", "function segMinsText(")
    # 时间不随备选方案变：透传给按方案重建的视图
    assert "departTime: s.departTime" in view and "arriveTime: s.arriveTime" in view


def test_time_row_and_weather_styles_exist():
    assert ".seg-time {" in CSS
    assert ".seg-card.miss .seg-time" in CSS
    for rule in (".flow-overview", ".flow-weather-note", ".flow-weather-note.danger",
                 ".flow-cut", ".flow-stop-wx", ".flow-stop-idx",
                 ".flow-trips", ".flow-trip", ".flow-trip-wx", ".flow-trip-advice",
                 ".flow-trip-advice.danger"):
        assert rule in CSS, rule
    assert ".flow-day-weather" not in CSS  # 日头部的天气小框已去掉，天气统一放「天气预报」栏
    assert ".flow-unplaced" not in CSS  # 流程页不再说「没排进日程」


def test_flow_render_reads_weather_and_richer_fields():
    model = _block("function flowModel(", "function planVerBarHtml(")
    assert "Array.isArray(p.weather)" in model
    assert "rows[idx]" in model
    assert "day.cuts" in model
    assert "p.transport" in model
    assert "p.origin" in model
    assert "p.unplaced" not in model
    flow = _block("function renderFlow(", "function bindFlow(")
    assert "flowWeatherText(w)" in flow
    assert "flowSlotWeatherText" in flow
    assert "flowWeatherAdvice" in flow
    assert "flowTripsHtml(plan)" in flow
    assert "flow-stop-wx" in flow
    assert "flow-weather-note" in flow
    assert "flow-cut" in flow
    assert "flow-day-weather" not in flow  # 日头部不再挂天气小框
    assert "有雨带伞" not in flow
    assert "flow-unplaced" not in flow and "没排进" not in flow
    assert "flow-overview" in flow
    assert "planVerBarHtml()" in flow


def test_route_and_flow_buttons_keep_the_same_reply_in_sync():
    """同一条回复的「查看路线」与「查看流程」必须指向同一条回复的产物。

    点按钮时记住这条回复（focusMid），手动切到「路线」/「流程」页时跟着它走
    （followFocus）：内存里已有就直接切，没有才按这条回复的版本去取；这条回复
    没有对应产物就保持现状，不拿另一条回复的内容顶替。"""
    show_version = _block("function showVersion(", "async function loadLodgingBatch(")
    assert "focusMid = target;" in show_version
    show_plan = _block("async function showPlanVersion(", "function clearDots(")
    assert "loaded.routes" not in show_plan  # 切行程不直接改路线（回归：只换 loaded.itinerary）
    assert 'focusMid = String(mid || "");' in show_plan
    show_stay = _block("async function showStayVersion(", "async function loadPlanVersions(")
    assert "focusMid = String(mid)" in show_stay
    set_tab = _block("function setTab(", "function reset(")
    assert "followFocus(name)" in set_tab
    follow = _block("function followFocus(", "// ------------------------------------------------------------ 渲染入口")
    # 流程页：同一条回复的行程已在内存里就切版本号，没加载过才按版本取
    assert "if (planVersionOf(mid)) showPlanVersion(mid);" in follow
    assert "loaded.itinerary && loaded.itinerary.message_id === mid" in follow
    # 路线页：同一条回复的路线已在内存里就切，没加载过才按版本取
    assert "if (versionOf(mid)) showVersion(mid);" in follow
    assert "loaded.routes.every" in follow
    assert "detailRequest.tab === \"flow\"" in follow
    assert "routeRequest.mid === mid" in follow
    # 打开会话 / 切换会话回到最新一版
    load = _block("async function load(convId, seed, prefetched) {", "var versionsP = Promise.resolve(")
    assert 'focusMid = "";' in load
    reset = _block("function reset(convId) {", "async function load(convId, seed, prefetched) {")
    assert 'focusMid = "";' in reset


# ----------------------------------------------------------------------
# node 行为测试
# ----------------------------------------------------------------------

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
      esc: function (s) { return String(s == null ? "" : s); }, placeName: placeName,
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
(async function () {
  const out = {};
  if (payload.split) {
    const parts = Tabs.splitCrossSeg(payload.split.seg, payload.split.trip) || [];
    out.parts = parts.map(function (s) {
      return {
        key: s.key, mode: s.mode,
        departTime: s.departTime, arriveTime: s.arriveTime,
        arriveNextDay: s.arriveNextDay, departTag: s.departTag,
        arriveTag: s.arriveTag, timeVerb: s.timeVerb,
        text: Tabs.segTimeText(s),
      };
    });
  }
  if (payload.clock) {
    out.clock = payload.clock.map(function (c) {
      return Tabs.addMinutesHHMM(c.time, c.plus);
    });
  }
  await Tabs.load("c_test", [], {
    latest: payload.flowArt ? { itinerary: payload.flowArt } : {},
    itinerary_versions: [],
    stay_versions: [],
    routes: payload.routeArts || [],
    trains: [],
    lodgings: [],
    list: [],
  });
  out.flowModel = Tabs.flowModel();
  out.flowHtml = Tabs.renderFlow();
  out.segs = Tabs.routeSegments().map(function (s) {
    return {
      mode: s.mode, scope: s.scope,
      departTime: s.departTime, arriveTime: s.arriveTime,
      arriveNextDay: s.arriveNextDay, departTag: s.departTag,
      arriveTag: s.arriveTag, timeVerb: s.timeVerb,
      text: Tabs.segTimeText(s),
    };
  });
  process.stdout.write(JSON.stringify(out));
})().catch(function (e) {
  process.stderr.write(String(e && e.stack || e));
  process.exit(1);
});
"""


def _run(split=None, flow_art=None, route_arts=None, clock=None) -> dict:
    env = dict(os.environ, TABS_PATH=str(ROOT / "webapp" / "tabs.js"))
    proc = subprocess.run(
        [NODE, "-e", _NODE_DRIVER],
        input=json.dumps({
            "split": split, "flowArt": flow_art,
            "routeArts": route_arts or [], "clock": clock or [],
        }, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
        check=True,
    )
    return json.loads(proc.stdout)


pytestmark_node = pytest.mark.skipif(not NODE, reason="本机没有 node，跳过前端纯函数验证")


def _pt(name: str, lat: float, lng: float) -> dict:
    return {"name": name, "lat": lat, "lng": lng}


def _cross_seg() -> dict:
    return {
        "key": "rail|k", "artId": "a1", "mode": "rail", "scope": "cross",
        "planKey": "x:a1", "planMode": "rail", "planLabel": "", "planTag": "",
        "from": _pt("深圳酒店", 22.543, 114.058),
        "to": _pt("茂名景点", 21.663, 110.925),
        "date": "2026-12-30",
    }


def _trip_rail() -> dict:
    a = _pt("深圳北站", 22.612, 114.032)
    b = _pt("茂名站", 21.660, 110.918)
    return {
        "mode": "rail",
        "option": {
            "code": "G2930", "depart": "08:25", "arrive": "14:32",
            "from_station": "深圳北站", "to_station": "茂名站", "ride_minutes": 367,
        },
        "timing": {"must_leave_by": "07:05", "feasible": True},
        "access": {"minutes": 35, "distance_meters": 8200},
        "egress": {"minutes": 20, "distance_meters": 4100},
        "legs": [
            {"kind": "walk", "vehicle": "walk", "from_stop": _pt("深圳酒店", 22.543, 114.058),
             "to_stop": _pt("地铁站", 22.545, 114.058), "duration_minutes": 5},
            {"kind": "ride", "vehicle": "metro", "line": "4号线",
             "from_stop": _pt("地铁站", 22.545, 114.058), "to_stop": a, "duration_minutes": 30},
            {"kind": "ride", "vehicle": "rail", "line": "G2930",
             "from_stop": a, "to_stop": b, "duration_minutes": 367},
            {"kind": "walk", "vehicle": "walk", "from_stop": b,
             "to_stop": _pt("茂名景点", 21.663, 110.925), "duration_minutes": 20},
        ],
    }


@pytestmark_node
def test_cross_city_parts_get_departure_and_arrival_times():
    out = _run(split={"seg": _cross_seg(), "trip": _trip_rail()})["parts"]
    acc, ride, egr = out
    # 去车站：工具倒推的建议出发 → 加接驳耗时得到的预计到达
    assert acc["departTime"] == "07:05" and acc["arriveTime"] == "07:40"
    assert acc["departTag"] == "建议" and acc["arriveTag"] == "预计"
    assert acc["text"] == "建议 07:05 出发 → 预计 07:40 到达"
    # 高铁：直接抄班次发车与到站时刻
    assert ride["departTime"] == "08:25" and ride["arriveTime"] == "14:32"
    assert ride["timeVerb"] == "发车" and ride["arriveNextDay"] is False
    assert ride["text"] == "08:25 发车 → 14:32 到达"
    # 出站：到站时刻出发 → 预计到达目的地
    assert egr["departTime"] == "14:32" and egr["arriveTime"] == "14:52"
    assert egr["text"] == "14:32 出发 → 预计 14:52 到达"


@pytestmark_node
def test_overnight_rail_marks_next_day_arrival():
    trip = _trip_rail()
    trip["option"].update({"depart": "21:15", "arrive": "06:40", "arrive_next_day": True})
    trip["timing"]["must_leave_by"] = "19:50"
    out = _run(split={"seg": _cross_seg(), "trip": trip})["parts"]
    ride = out[1]
    assert ride["arriveNextDay"] is True
    assert ride["text"] == "21:15 发车 → 次日 06:40 到达"
    # 出站段从次日到站时刻起算，仍标预计到达
    assert out[2]["departTime"] == "06:40" and out[2]["arriveTime"] == "07:00"


@pytestmark_node
def test_estimated_flight_without_schedule_draws_no_time_row():
    """航班没有真实时刻（depart/arrive 为空）：宁可不画时间行，也不编一个时刻。"""
    seg = dict(_cross_seg(), mode="flight")
    trip = {
        "mode": "flight",
        "option": {"code": "", "depart": "", "arrive": "",
                   "from_station": "深圳宝安国际机场", "to_station": "湛江吴川机场",
                   "ride_minutes": 75, "estimated": True},
        "timing": {"must_leave_by": None},
        "access": {"minutes": 40}, "egress": {"minutes": 25},
        "legs": [
            {"kind": "ride", "vehicle": "metro",
             "from_stop": _pt("深圳酒店", 22.543, 114.058),
             "to_stop": _pt("深圳宝安国际机场", 22.639, 113.812), "duration_minutes": 40},
            {"kind": "ride", "vehicle": "flight",
             "from_stop": _pt("深圳宝安国际机场", 22.639, 113.812),
             "to_stop": _pt("湛江吴川机场", 21.215, 110.359), "duration_minutes": 75},
            {"kind": "ride", "vehicle": "metro",
             "from_stop": _pt("湛江吴川机场", 21.215, 110.359),
             "to_stop": _pt("湛江市区", 21.27, 110.36), "duration_minutes": 25},
        ],
    }
    out = _run(split={"seg": seg, "trip": trip})["parts"]
    for part in out:
        assert part["text"] == "", part


@pytestmark_node
def test_transfer_trip_xfer_segment_chains_from_previous_arrival():
    """中转：ride1 到站 → 市内换站段从 ride1 到站时刻出发，ride2 抄第二段车次时刻。"""
    a = _pt("深圳北站", 22.612, 114.032)
    b = _pt("广州南站", 22.989, 113.268)
    c = _pt("茂名站", 21.660, 110.918)
    trip = {
        "mode": "rail",
        "option": {
            "code": "G6011/G6083", "depart": "08:10", "arrive": "13:05",
            "from_station": "深圳北站", "to_station": "茂名站",
            "legs": [
                {"code": "G6011", "depart": "08:10", "arrive": "08:45",
                 "from_station": "深圳北站", "to_station": "广州南站", "ride_minutes": 35},
                {"code": "G6083", "depart": "10:20", "arrive": "13:05",
                 "from_station": "广州站", "to_station": "茂名站", "ride_minutes": 165},
            ],
        },
        "timing": {"must_leave_by": "07:20"},
        "access": {"minutes": 30}, "egress": {"minutes": 15},
        "legs": [
            {"kind": "ride", "vehicle": "metro", "from_stop": _pt("深圳酒店", 22.543, 114.058),
             "to_stop": a, "duration_minutes": 30},
            {"kind": "ride", "vehicle": "rail", "line": "G6011", "from_stop": a, "to_stop": b,
             "duration_minutes": 35},
            {"kind": "ride", "vehicle": "metro", "from_stop": b,
             "to_stop": _pt("广州站", 23.148, 113.257), "duration_minutes": 55},
            {"kind": "ride", "vehicle": "rail", "line": "G6083",
             "from_stop": _pt("广州站", 23.148, 113.257), "to_stop": c,
             "duration_minutes": 165},
            {"kind": "ride", "vehicle": "metro", "from_stop": c,
             "to_stop": _pt("茂名景点", 21.663, 110.925), "duration_minutes": 15},
        ],
    }
    out = _run(split={"seg": _cross_seg(), "trip": trip})["parts"]
    keys = [p["key"] for p in out]
    assert keys == ["rail|k|acc", "rail|k|ride1", "rail|k|xfer", "rail|k|ride2", "rail|k|egr"]
    acc, ride1, xfer, ride2, egr = out
    assert (acc["departTime"], acc["arriveTime"]) == ("07:20", "07:50")
    assert (ride1["departTime"], ride1["arriveTime"]) == ("08:10", "08:45")
    assert (xfer["departTime"], xfer["arriveTime"]) == ("08:45", "09:40")
    assert (ride2["departTime"], ride2["arriveTime"]) == ("10:20", "13:05")
    assert (egr["departTime"], egr["arriveTime"]) == ("13:05", "13:20")


@pytestmark_node
def test_add_minutes_handles_midnight_and_bad_input():
    out = _run(clock=[
        {"time": "23:50", "plus": 20},
        {"time": "09:00", "plus": 14},
        {"time": "9:05", "plus": 0},
        {"time": "09:00", "plus": None},
        {"time": "bad", "plus": 10},
    ])["clock"]
    assert out[0] == {"time": "00:10", "next": True}
    assert out[1] == {"time": "09:14", "next": False}
    assert out[2] == {"time": "09:05", "next": False}
    assert out[3] is None and out[4] is None


@pytestmark_node
def test_plan_route_segment_shows_departure_to_arrival():
    art = {
        "id": "a_route", "message_id": "m1", "kind": "route", "created_at": 1,
        "payload": {
            "mode": "walking", "distance_meters": 850, "duration_minutes": 12,
            "depart_time": "09:00", "arrive_time": "09:12", "source": "tencent_lbs",
            "from": {"name": "酒店", "location": {"lat": 22.543, "lng": 114.058}},
            "to": {"name": "仙人洞", "location": {"lat": 22.60, "lng": 110.90}},
        },
    }
    segs = _run(route_arts=[art])["segs"]
    assert len(segs) == 1
    assert segs[0]["departTime"] == "09:00" and segs[0]["arriveTime"] == "09:12"
    assert segs[0]["text"] == "09:00 出发 → 预计 09:12 到达"


def _itinerary_artifact(with_weather: bool = True) -> dict:
    payload = {
        "destination": "茂名",
        "days": 2,
        "pace": "balanced",
        "interests": ["自然风光", "人文"],
        "itinerary": [
            {
                "day": 1, "theme": "仙人洞探幽",
                "slots": {"morning": ["仙人洞"], "afternoon": ["中国第一滩"], "evening": []},
            },
            {
                "day": 2, "theme": "滨海踏浪",
                "slots": {"morning": ["自由安排（推荐方向：滨海踏浪）"], "afternoon": ["浪漫海岸"],
                          "evening": []},
                "cuts": {"evening": "晚上撤掉：18:30 出发，需提前 30 分钟到站，剩余不足 60 分钟。"},
            },
        ],
        "unplaced": ["放鸡岛"],
        "notes": ["内部备注不该出现在界面上"],
        "transport": {"arrive_time": "11:30", "depart_time": "18:30"},
    }
    if with_weather:
        payload["weather"] = [
            # 第 1 天流程只排了上午/下午（晚上为空）→ 只显示上午/下午两个时段的天气
            {"date": "2026-12-30", "weekday": "周三", "weather": "小雨",
             "temp_max": 14, "temp_min": 7, "precip_prob": 80, "wet": True,
             "slots": {
                 "morning": {"weather": "小雨", "temp": 9, "precip_prob": 80, "wet": True},
                 "afternoon": {"weather": "阴", "temp": 13, "precip_prob": 30, "wet": False},
                 "evening": {"weather": "雷阵雨", "temp": 10, "precip_prob": 90, "wet": True},
             }},
            # 第 2 天晚上被撤掉 → 晚上不算流程提到的时段，不显示晚上天气
            {"date": "2026-12-31", "weekday": "周四", "weather": "多云",
             "temp_max": 17, "temp_min": 9, "precip_prob": 20, "wet": False,
             "slots": {
                 "morning": {"weather": "多云", "temp": 10, "precip_prob": 20, "wet": False},
                 "afternoon": {"weather": "多云", "temp": 16, "precip_prob": 10, "wet": False},
                 "evening": {"weather": "阵雨", "temp": 11, "precip_prob": 60, "wet": True},
             }},
        ]
    return {"id": "a_plan", "message_id": "m1", "kind": "itinerary", "created_at": 1,
            "payload": payload}


@pytestmark_node
def test_flow_page_shows_daily_weather_and_richer_summary():
    out = _run(flow_art=_itinerary_artifact(True))
    html = out["flowHtml"]
    # 逐日天气：日头部不再挂天气小框，全部放进展开后的「天气预报」栏（日期/星期仍在头部）
    assert "12-30 周三" in html and "12-31 周四" in html
    assert "flow-day-weather" not in html
    assert "有雨带伞" not in html
    # 「天气预报」栏：天气 + 建议，不管晴雨都有建议
    assert "天气预报：小雨 7~14℃ 降水 80%。" in html
    assert "有降水，记得带伞" in html
    assert "早晚偏凉，注意添衣" in html
    assert "天气预报：多云 9~17℃ 降水 20%。天气适宜，适合户外游玩。" in html
    assert "18:30 出发，需提前 30 分钟到站" in html
    # 概览：目的地/天数/节奏/交通时刻/有雨天数/兴趣
    assert "茂名 · 2 天行程" in html
    assert "节奏 适中" in html
    assert "首日 11:30 抵达" in html and "末日 18:30 返程" in html
    assert "1 天有雨" in html
    assert "兴趣方向：自然风光 · 人文" in html
    # 每个地点都带一个天气小框：用该时段的天气（上午/下午/晚上各取自己的 slots）
    assert "小雨 9℃ · 降水 80%" in html
    assert "阴 13℃ · 降水 30%" in html
    assert "多云 10℃ · 降水 20%" in html
    assert "多云 16℃ · 降水 10%" in html
    assert html.count('class="flow-stop-wx') == 4
    assert "flow-stop-wx wet" in html, "该时段有雨要区分样式"
    assert "雷阵雨" not in html, "第 1 天晚上没排流程，不显示晚上天气"
    assert "阵雨" not in html, "第 2 天晚上被撤掉，不算提到的时段"
    # 没有跨城路线产物时，不出现「出发到达目的地」栏
    assert "flow-trips" not in html
    # 流程项直接照抄工具返回的行程，不再说「没排进日程」
    assert "放鸡岛" not in html
    assert "没排进" not in html and "flow-unplaced" not in html
    assert "内部备注不该出现在界面上" not in html
    assert out["flowModel"]["days"][0]["weather"]["weather"] == "小雨"
    assert out["flowModel"]["rainy"] == 1


@pytestmark_node
def test_flow_page_without_weather_does_not_invent_one():
    out = _run(flow_art=_itinerary_artifact(False))
    html = out["flowHtml"]
    assert "flow-day-weather" not in html
    assert "flow-stop-wx" not in html
    assert "℃" not in html
    assert "天气预报" not in html
    assert "flow-cut" in html  # 其它信息照常显示
    assert "茂名 · 2 天行程" in html


@pytestmark_node
def test_flow_page_with_daily_weather_only_falls_back_to_all_day_box():
    """只传了逐日天气没有 slots：每个地点仍有天气小框，但用当天天气并标「全天」，不编分时段。"""
    art = _itinerary_artifact(True)
    for row in art["payload"]["weather"]:
        row.pop("slots", None)
    out = _run(flow_art=art)
    html = out["flowHtml"]
    assert html.count('class="flow-stop-wx') == 4
    assert "全天 小雨 7~14℃ 降水 80%" in html
    assert "全天 多云 9~17℃ 降水 20%" in html
    assert "小雨 9℃" not in html and "阴 13℃" not in html
    # 天气预报栏的每日天气与建议照常显示
    assert "天气预报：小雨 7~14℃ 降水 80%。" in html
    assert "天气适宜，适合户外游玩。" in html


@pytestmark_node
def test_every_stop_in_the_same_slot_gets_its_own_weather_box():
    """同一时段有多个地点时，不是只给第一个地点挂天气，而是每个地点都带小框。"""
    art = _itinerary_artifact(True)
    art["payload"]["itinerary"][0]["slots"]["afternoon"] = ["中国第一滩", "浪漫海岸"]
    art["payload"]["itinerary"][1]["slots"]["afternoon"] = []
    out = _run(flow_art=art)
    html = out["flowHtml"]
    # day1: 上午 仙人洞；下午 中国第一滩、浪漫海岸；day2: 上午 自由安排
    assert "阴 13℃ · 降水 30%" in html
    assert html.count("阴 13℃ · 降水 30%") == 2, "同一时段两个地点各有一个天气框"
    assert html.count('class="flow-stop-wx') == 4


def _advice_artifact(rows: list[dict]) -> dict:
    art = _itinerary_artifact(True)
    art["payload"]["itinerary"] = [
        {"day": i + 1, "theme": "第 %d 天" % (i + 1),
         "slots": {"morning": ["景点%d" % (i + 1)], "afternoon": [], "evening": []}}
        for i in range(len(rows))
    ]
    art["payload"]["days"] = len(rows)
    art["payload"]["weather"] = [dict(row, date="2026-12-%02d" % (30 + i)) for i, row in enumerate(rows)]
    return art


@pytestmark_node
def test_weather_advice_covers_sunny_hot_rain_and_severe():
    """不管什么天气都有建议：晴好适合户外、高温防暑室内、台风/暴雨不建议出行。"""
    out = _run(flow_art=_advice_artifact([
        {"weekday": "周三", "weather": "晴", "temp_max": 22, "temp_min": 14, "precip_prob": 5, "wet": False},
        {"weekday": "周四", "weather": "晴", "temp_max": 36, "temp_min": 27, "precip_prob": 10, "wet": False},
        {"weekday": "周五", "weather": "台风", "temp_max": 27, "temp_min": 24, "precip_prob": 95, "wet": True},
    ]))
    html = out["flowHtml"]
    assert "天气适宜，适合户外游玩。" in html
    assert "气温较高，建议午后安排室内活动并注意防暑补水" in html
    assert "天气恶劣，不建议出行" in html
    assert "flow-weather-note wet danger" in html
    # 台风天也要给每个景点挂天气框
    assert "台风 24~27℃ 降水 95%" in html


@pytestmark_node
def test_weather_advice_prefers_backend_advice_field():
    """新产物自带 advice（后端规则算好）时直接展示，不在前端重复改写。"""
    art = _advice_artifact([
        {"weekday": "周三", "weather": "晴", "temp_max": 20, "temp_min": 12,
         "precip_prob": 0, "wet": False, "advice": "后端给的建议：天气很好，放心出门。"},
    ])
    out = _run(flow_art=art)
    assert "后端给的建议：天气很好，放心出门。" in out["flowHtml"]
    assert "天气适宜，适合户外游玩。" not in out["flowHtml"]


def _intercity_art(option: dict | None = None, date: str = "2026-12-30",
                   from_city: str = "深圳", to_city: str = "茂名") -> dict:
    opt = {
        "code": "G6011/G6083", "depart": "08:10", "arrive": "13:05",
        "from_station": "深圳北站", "to_station": "茂名站",
        "transfer_kind": "station", "via": ["广州南站"],
        "legs": [
            {"code": "G6011", "depart": "08:10", "arrive": "08:45",
             "from_station": "深圳北站", "to_station": "广州南站"},
            {"code": "G6083", "depart": "10:20", "arrive": "13:05",
             "from_station": "广州站", "to_station": "茂名站"},
        ],
    }
    if option:
        opt.update(option)
    return {
        "id": "a_trip", "message_id": "m1", "kind": "route", "created_at": 1,
        "payload": {
            "ok": True, "mode": "rail", "distance_kind": "straight_line",
            "distance_meters": 420000, "duration_minutes": 400,
            "date": date,
            "from": {"name": "深圳酒店", "location": {"lat": 22.543, "lng": 114.058}, "city": from_city},
            "to": {"name": "茂名景点", "location": {"lat": 21.663, "lng": 110.925}, "city": to_city},
            "option": opt,
            "plan": "方案一：G6011/G6083 深圳北出发",
        },
    }


def _cross_city_flow_art(origin_weather: list[dict] | None = None) -> dict:
    art = _itinerary_artifact(True)
    art["payload"]["origin"] = {
        "city": "深圳",
        "weather": origin_weather if origin_weather is not None else [
            {"date": "2026-12-30", "weekday": "周三", "weather": "晴",
             "temp_max": 22, "temp_min": 15, "precip_prob": 10, "wet": False},
        ],
    }
    return art


@pytestmark_node
def test_flow_shows_departure_arrival_section_for_cross_city_trip():
    """明确有跨城行程：加「出发到达目的地」栏——不按天分、只给起点站/终点站（不列中转站）、
    出发地与目的地城市天气、时段写成「具体哪天的上午」。"""
    out = _run(flow_art=_cross_city_flow_art(), route_arts=[_intercity_art()])
    html = out["flowHtml"]
    assert "出发到达目的地" in html
    assert "flow-trips" in html
    # 起点站 / 终点站，不要中转站（广州南站、广州站都不出现在这一栏）
    assert "深圳北站" in html and "茂名站" in html
    assert "广州南站" not in html and "广州站" not in html
    assert "G6011/G6083" in html and "08:10 开 → 13:05 到" in html
    # 「上午」写成具体哪天的上午
    assert "12月30日上午" in html
    # 出发地 + 目的地两城天气
    assert "出发地 深圳 · 晴 15~22℃ 降水 10%" in html
    assert "目的地 茂名 · 小雨 7~14℃ 降水 80%" in html
    # 目的地有雨给带伞建议（不是恶劣天气）
    trip = html[html.index('class="flow-trips"'):html.index('class="flow-list"')]
    assert "有降水，记得带伞" in trip
    assert "不建议出行" not in trip


@pytestmark_node
def test_departure_arrival_section_warns_when_either_city_is_severe():
    """出发地或目的地天气恶劣（如台风）→ 不建议出行。"""
    origin = [{"date": "2026-12-30", "weekday": "周三", "weather": "台风",
               "temp_max": 28, "temp_min": 24, "precip_prob": 95, "wet": True}]
    out = _run(flow_art=_cross_city_flow_art(origin), route_arts=[_intercity_art()])
    html = out["flowHtml"]
    trip = html[html.index('class="flow-trips"'):html.index('class="flow-list"')]
    assert "出发地或目的地天气恶劣，不建议出行" in trip
    assert "flow-trip-advice danger" in trip
    assert "flow-trip danger" in trip


@pytestmark_node
def test_flow_without_cross_city_routes_has_no_departure_section():
    out = _run(flow_art=_itinerary_artifact(True), route_arts=[{
        "id": "a_city", "message_id": "m1", "kind": "route", "created_at": 1,
        "payload": {"mode": "walking", "distance_meters": 850, "duration_minutes": 12,
                    "from": {"name": "酒店", "location": {"lat": 22.54, "lng": 114.05}},
                    "to": {"name": "景点", "location": {"lat": 22.55, "lng": 114.06}}},
    }])
    assert "flow-trips" not in out["flowHtml"]
