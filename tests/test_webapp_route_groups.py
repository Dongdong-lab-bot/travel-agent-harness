"""路线抽屉的方案分组、全程标题与互斥选中态（2026-12-29 用户反馈）。

- 同一轮里有多套可选方案时按方案分组：每组一个「起点 → 终点 · N 段 · 查看全程」头
  + 自己那几段。覆盖高铁 vs 航班、多个可选高铁方案（上车站 / 班次 / 换乘不同）、
  推荐两套游览路线。
- 标题行在「N 段 查看全程」前面加上「起点 → 终点」，方案角标区分同名起点终点。
- 多方案同时只让一组处于选中态（地图/抽屉都用 activePlanKey）。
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
RM = (ROOT / "webapp" / "route_map.js").read_text(encoding="utf-8")
CSS = (ROOT / "webapp" / "style.css").read_text(encoding="utf-8")
NODE = shutil.which("node")


def _block(start: str, end: str) -> str:
    return TABS[TABS.index(start) : TABS.index(end)]


def test_cross_segments_carry_their_plan_group():
    """跨城段与拆出来的接驳段都继承方案 key / 标签，分组才有依据。"""
    seg = _block("function routeSegments()", "function optList(")
    assert 'planKey: ""' in seg
    assert 'planMode: isCross ? mode : ""' in seg
    assert 'planTag: planLabel || (isCross ? planTagOf(mode, p) : "")' in seg
    assert "planSig:" in seg
    split = _block("function splitCrossSeg(", "function expandCross(")
    # acc / 两段高铁 ride / 换站 xfer / egr 都要继承：否则拆完后会掉出方案组
    # （中转行程拆出 4 类卡片：接驳、ride1、xfer(可选)、ride2、出站接驳）
    assert split.count("planKey: cx.planKey || cx.key") == 4
    assert split.count("planMode: cx.planMode || cx.mode") == 4
    assert split.count("planTag: cx.planTag || \"\"") == 4


def test_overlay_renders_groups_with_title_before_segment_count():
    """每组一个头：route-title（起点 → 终点）在段数之前，段数紧跟查看全程。"""
    ov = _block("function routeOverlayHtml(", "function sumText(")
    assert "segGroups(segs)" in ov
    assert "groupHeadHtml(" in ov
    # 所有组头（含第一组、跨城方案组）都在 seg-list 里，样式与游览路线组头完全一致；
    # 抽屉顶部只剩拖拽把手与版本条，不再让第一组独占顶部当“总标题”
    assert "topHeads" not in ov
    assert "groupHeadHtml(segs, g.items, true" in ov
    assert '<div class="seg-list">\' + cards' in ov
    head = _block("function groupHeadHtml(", "function segGroupTitle(")
    assert "route-title" in head and "route-count" in head
    assert 'data-gseg="' in head
    assert 'data-gkey="' in head, "组头要带组 key，查看全程/卡片选中靠它同步"
    assert "route-tag" in head, "多套同名起终点的方案要靠角标区分（车次/中转/标签）"
    # 只看拼出来的 HTML 顺序（allBtn 变量声明在函数前面，不能拿整段源码比下标）
    ret = head.split("return '<div class=\"route-sum", 1)[1]
    assert ret.index("route-title") < ret.index("route-count"), "标题要在「N 段」前面"
    assert ret.index("route-count") < ret.index("allBtn"), "查看全程要紧跟段数"
    assert ret.index("allBtn") < ret.index("route-detail"), "摘要在最后"
    title = _block("function segGroupTitle(", "/** 一张分段卡")
    assert "placeName(group[0].from)" in title
    assert "placeName(group[group.length - 1].to)" in title
    assert '" → "' in title


def test_every_group_show_all_button_is_bound():
    """多个方案组各有一个「查看全程」，只给第一个绑事件的话后面的点了没反应。"""
    assert '$$("#route-overlay .seg-all").forEach' in TABS
    assert 'addEventListener("click", showAllSegs)' in TABS


def test_group_heading_styles():
    assert "#route-sheet .route-sum b.route-title" in CSS
    assert ".route-sum.route-group-head" in CSS
    assert ".route-sum span.route-tag" in CSS
    # 第一组也在列表里，第一条虚线不要重复画
    assert "#route-sheet .seg-list > .route-sum.route-group-head:first-child" in CSS
    # 摘要行改为可换行：标题独占一行，段数/按钮/详情在第二行
    block = CSS.split("#route-sheet .route-sum {", 1)[1].split("}", 1)[0]
    assert "flex-wrap: wrap" in block
    # 组头不再兼任拖拽把手（都在可滚动的 .seg-list 里）
    assert "cursor: grab" not in block


def test_multi_plan_has_single_active_group_state():
    """多方案同时只能有一组处于选中态：抽屉标 is-on/off，地图按 activePlan 压淡别组。"""
    # 抽屉侧：默认选第一组；切换组时同步组头/卡片；地图拿到 activePlan
    assert "function initActivePlan(" in TABS
    assert "function applyGroupMarks(" in TABS
    assert "activePlan: segs.length ? activePlanKey : \"\"" in TABS
    assert 'h.classList.toggle("is-on"' in TABS
    assert 'card.classList.toggle("off"' in TABS
    marks = _block("function applyGroupMarks(", "function showAllSegs(")
    assert "info.ofSeg" in marks and "k !== key" in marks
    # 点某张卡/某一步 → 卡片所属组成为当前组
    assert "planGroupInfo(lastSegs).ofSeg[Number(i)]" in TABS
    # 地图侧：按 st.activePlan 把未选中方案组的线压淡，不画它们的站点/起终钉
    assert "activePlan: \"\"" in RM
    assert "function isPlanFar(i)" in RM
    assert "DIM_PLAN_OPACITY = 0.26" in RM
    push = RM.split("function pushLine", 1)[1].split("function flushLines", 1)[0]
    assert "var far = isPlanFar(i);" in push
    assert "opacity = DIM_PLAN_OPACITY;" in push
    # 视野只框当前组，不把几套方案一起缩进一屏
    pathpts = RM.split("function pathPoints()", 1)[1][:600]
    assert "if (isPlanFar(i)) return;" in pathpts
    # 组头/卡片选中态样式
    assert ".route-sum.is-on b.route-title" in CSS
    assert ".seg-card.off" in CSS


# ----------------------------------------------------------------------
# 纯函数行为：用 node 真跑 segGroups / segGroupTitle / splitChains（无 node 则跳过）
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
const pkRes = payload.planKeys ? Tabs.assignPlanKeys(payload.planKeys) : null;
const out = {
  groups: Tabs.segGroups(payload.segs),
  titles: (payload.titles || []).map(function (g) { return Tabs.segGroupTitle(g); }),
  chains: payload.chains ? Tabs.splitChains(payload.chains) : null,
  planInfo: payload.planInfo ? Tabs.planGroupInfo(payload.planInfo) : null,
  planKeys: pkRes ? pkRes.map(function (s) { return s.planKey; }) : null,
  afterGroups: pkRes ? (Tabs.segGroups(pkRes) || []) : null,
  dupDrop: payload.dupCase
    ? Tabs.dropDuplicatedDerived(payload.dupCase.parts, payload.dupCase.city, payload.dupCase.planKey)
        .map(function (p) { return p.key; })
    : null,
};
process.stdout.write(JSON.stringify(out));
"""


def _run(segs=None, titles=None, chains=None, plan_info=None, plan_keys=None,
         dup_case=None) -> dict:
    env = dict(os.environ, TABS_PATH=str(ROOT / "webapp" / "tabs.js"))
    proc = subprocess.run(
        [NODE, "-e", _NODE_DRIVER],
        input=json.dumps({
            "segs": segs or [], "titles": titles or [],
            "chains": chains or [], "planInfo": plan_info or [],
            "planKeys": plan_keys or [], "dupCase": dup_case,
        }),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
        check=True,
    )
    return json.loads(proc.stdout)


# 各个地名的真实坐标（同城不同站、不同城市要拉开距离；samePlace 有 5km 否决）
_PT = {
    "坪山区创景路": (22.708, 114.355),
    "深圳北站": (22.612, 114.032),
    "深圳坪山站": (22.718, 114.334),
    "深圳宝安国际机场": (22.639, 113.812),
    "遵义站": (27.679, 106.931),
    "遵义会址": (27.693, 106.927),
    "红军山": (27.690, 106.920),
    "遵义新舟机场": (27.811, 107.099),
    "遵义市": (27.725, 107.031),
    "深圳": (22.543, 114.058),
    "重庆西站": (29.502, 106.437),
    "泸州站": (28.872, 105.443),
    "泸州市": (28.871, 105.442),
    "酒店": (22.543, 114.058),
    "景点A": (22.60, 114.10),
    "景点B": (22.65, 114.15),
    "景点C": (22.58, 114.02),
    "景点D": (22.62, 113.95),
    "上海虹桥站": (31.194, 121.321),
    "迪士尼乐园": (31.144, 121.660),
    "迪士尼小镇": (31.143, 121.667),
    "上海市": (31.230, 121.474),
}


def _pt(name: str) -> dict:
    lat, lng = _PT.get(name, (22.7, 114.4))
    return {"name": name, "lat": lat, "lng": lng}


def _seg(name: str, mode: str, scope: str, plan_key: str, plan_mode: str,
         frm: str, to: str, tag: str = "", label: str = "") -> dict:
    s = {
        "key": plan_key + "|" + name,
        "mode": mode,
        "scope": scope,
        "planKey": plan_key,
        "planMode": plan_mode,
        "planTag": tag,
        "planLabel": label,
        "from": _pt(frm),
        "to": _pt(to),
    }
    return s


def _door_to_door(plan_mode: str, frm: str, station_a: str, station_b: str, to: str,
                  plan_key: str = "", tag: str = "") -> list[dict]:
    pk = plan_key or (plan_mode + "|from|to")
    return [
        _seg("acc", "transit", "city", pk, plan_mode, frm, station_a, tag),
        _seg("ride", plan_mode, "cross", pk, plan_mode, station_a, station_b, tag),
        _seg("egr", "transit", "city", pk, plan_mode, station_b, to, tag),
    ]


pytestmark_node = pytest.mark.skipif(not NODE, reason="本机没有 node，跳过分组纯函数验证")


@pytestmark_node
def test_rail_and_flight_form_two_groups_of_three():
    """高铁 + 航班同轮：拆成两组各 3 段，不再 6 段串成一列。"""
    rail = _door_to_door("rail", "坪山区创景路", "深圳北站", "遵义站", "遵义市")
    flight = _door_to_door("flight", "坪山区创景路", "深圳宝安国际机场", "遵义新舟机场", "遵义市")
    got = _run(rail + flight)["groups"]
    assert [g["mode"] for g in got] == ["rail", "flight"]
    assert [g["items"] for g in got] == [[0, 1, 2], [3, 4, 5]]
    # 没有显式角标时用交通方式兜底
    assert [g["tag"] for g in got] == ["高铁", "航班"]


@pytestmark_node
def test_multiple_rail_options_form_separate_groups_with_tags():
    """同一段路的两趟车 / 不同上车站：各自成组，靠角标区分，不被并成一条。"""
    a = _door_to_door("rail", "坪山区创景路", "深圳北站", "遵义站", "遵义市",
                      plan_key="x:a", tag="G2930 · 深圳北出发")
    b = _door_to_door("rail", "坪山区创景路", "深圳坪山站", "遵义站", "遵义市",
                      plan_key="x:b", tag="G2944 · 深圳坪山出发")
    got = _run(a + b)["groups"]
    assert len(got) == 2, "同起终点的两个高铁方案不能并成一组"
    assert [g["items"] for g in got] == [[0, 1, 2], [3, 4, 5]]
    assert [g["tag"] for g in got] == ["G2930 · 深圳北出发", "G2944 · 深圳坪山出发"]
    # 标题都是同一条「起点 → 终点」，区分全靠角标
    assert _run(a + b, titles=[a, b])["titles"] == [
        "坪山区创景路 → 遵义市", "坪山区创景路 → 遵义市",
    ]


@pytestmark_node
def test_two_sightseeing_loops_sharing_start_stay_separate_groups():
    """推荐两套游览路线（同一酒店出发、各自环线）：按组分开，不能串成一条。"""
    r1 = [
        _seg("a1", "transit", "city", "c:0", "transit", "酒店", "景点A", "路线一：亲子轻松线"),
        _seg("a2", "transit", "city", "c:0", "transit", "景点A", "景点B", "路线一：亲子轻松线"),
        _seg("a3", "transit", "city", "c:0", "transit", "景点B", "酒店", "路线一：亲子轻松线"),
    ]
    r2 = [
        _seg("b1", "transit", "city", "c:1", "transit", "酒店", "景点C", "路线二：山海风光线"),
        _seg("b2", "transit", "city", "c:1", "transit", "景点C", "景点D", "路线二：山海风光线"),
        _seg("b3", "transit", "city", "c:1", "transit", "景点D", "酒店", "路线二：山海风光线"),
    ]
    got = _run(r1 + r2)["groups"]
    assert len(got) == 2, "共享起点的两条环线是两套方案，不是前后两段"
    assert [g["items"] for g in got] == [[0, 1, 2], [3, 4, 5]]
    assert [g["tag"] for g in got] == ["路线一：亲子轻松线", "路线二：山海风光线"]


@pytestmark_node
def test_single_mode_does_not_split_even_with_transfer_legs():
    """只有一种方式（含中转联程两段高铁）照旧平铺成一条链，不分组。"""
    rail = _door_to_door("rail", "深圳", "深圳北站", "遵义站", "遵义市")
    assert _run(rail)["groups"] is None
    # 泸州实测：两段高铁（深圳北→重庆西、重庆西→泸州）都是 rail，且来自两个计划
    leg1 = _door_to_door("rail", "深圳", "深圳北站", "重庆西站", "重庆西站")
    pk2 = "rail|chongqing|luzhou"
    leg2 = [
        _seg("ride", "rail", "cross", pk2, "rail", "重庆西站", "泸州站"),
        _seg("egr", "transit", "city", pk2, "rail", "泸州站", "泸州市"),
    ]
    assert _run(leg1 + leg2)["groups"] is None


@pytestmark_node
def test_split_chains_separates_two_loops_from_the_same_hotel():
    """没打 plan 标签时，市内两套环线也能按首尾相接自动拆成两条链（闭环收尾）。"""
    raw = [
        _seg("a1", "transit", "city", "", "", "酒店", "景点A"),
        _seg("a2", "transit", "city", "", "", "景点A", "景点B"),
        _seg("a3", "transit", "city", "", "", "景点B", "酒店"),
        _seg("b1", "transit", "city", "", "", "酒店", "景点C"),
        _seg("b2", "transit", "city", "", "", "景点C", "景点D"),
        _seg("b3", "transit", "city", "", "", "景点D", "酒店"),
    ]
    chains = _run(chains=raw)["chains"]
    assert [len(c) for c in chains] == [3, 3]
    assert [[s["key"] for s in c] for c in chains] == [
        ["|a1", "|a2", "|a3"], ["|b1", "|b2", "|b3"],
    ]


@pytestmark_node
def test_group_title_is_origin_to_destination():
    rail = _door_to_door("rail", "坪山区创景路", "深圳北站", "遵义站", "遵义市")
    got = _run(rail, titles=[rail])["titles"]
    assert got == ["坪山区创景路 → 遵义市"]
    # 终点带括号注释时去掉括号（与卡片上的 placeName 同一口径）
    with_note = _door_to_door("rail", "坪山区创景路", "深圳北站", "广州南站", "长隆野生动物世界（游客服务中心）")
    got2 = _run(with_note, titles=[with_note])["titles"]
    assert got2 == ["坪山区创景路 → 长隆野生动物世界"]


@pytestmark_node
def test_assign_plan_keys_keeps_two_rail_options_apart():
    """同起终点的两趟车（上车站/班次不同）：两个跨城产物各自成方案。"""
    a = _seg("ride", "rail", "cross", "", "rail", "深圳北站", "遵义站", "G2930 · 深圳北出发")
    a["artId"] = "artA"
    a["planStationFrom"] = "深圳北站"
    a["planStationTo"] = "遵义站"
    b = _seg("ride", "rail", "cross", "", "rail", "深圳坪山站", "遵义站", "G2944 · 深圳坪山出发")
    b["artId"] = "artB"
    b["planStationFrom"] = "深圳坪山站"
    b["planStationTo"] = "遵义站"
    keys = _run(plan_keys=[a, b])["planKeys"]
    assert keys == ["x:artA", "x:artB"]


@pytestmark_node
def test_assign_plan_keys_joins_consecutive_cross_legs_into_one_plan():
    """A→B、B→C 各调一次 plan_intercity：首尾相接的两段是同一套方案。"""
    one = _seg("ride", "rail", "cross", "", "rail", "深圳北站", "重庆西站")
    one["artId"] = "a1"
    two = _seg("ride", "rail", "cross", "", "rail", "重庆西站", "泸州站")
    two["artId"] = "a2"
    keys = _run(plan_keys=[one, two])["planKeys"]
    assert keys == ["x:a1", "x:a1"]


@pytestmark_node
def test_assign_plan_keys_groups_sightseeing_routes_by_plan_label():
    """推荐两套游览路线：plan 标签相同的段同组，不同标签各自成方案。"""
    r1 = [
        _seg("a1", "transit", "city", "", "transit", "酒店", "景点A", "路线一：亲子轻松线",
             "路线一：亲子轻松线"),
        _seg("a2", "transit", "city", "", "transit", "景点A", "景点B", "路线一：亲子轻松线",
             "路线一：亲子轻松线"),
    ]
    r2 = [
        _seg("b1", "transit", "city", "", "transit", "酒店", "景点C", "路线二：山海风光线",
             "路线二：山海风光线"),
    ]
    keys = _run(plan_keys=r1 + r2)["planKeys"]
    assert keys == ["plan:transit:路线一：亲子轻松线", "plan:transit:路线一：亲子轻松线",
                    "plan:transit:路线二：山海风光线"]


@pytestmark_node
def test_assign_plan_keys_does_not_absorb_a_sightseeing_chain_into_cross_plan():
    """到达站出发的多段游览链不能被并进跨城方案（跨城与游览分开成组）。"""
    ride = _seg("ride", "rail", "cross", "", "rail", "深圳北站", "遵义站")
    ride["artId"] = "artA"
    ride["planStationFrom"] = "深圳北站"
    ride["planStationTo"] = "遵义站"
    c1 = _seg("s1", "transit", "city", "", "transit", "遵义站", "遵义会址")
    c1["_chain"] = 0
    c2 = _seg("s2", "transit", "city", "", "transit", "遵义会址", "红军山")
    c2["_chain"] = 0
    keys = _run(plan_keys=[ride, c1, c2])["planKeys"]
    assert keys == ["x:artA", "c:0", "c:0"]


@pytestmark_node
def test_sightseeing_chain_starting_at_arrival_station_is_its_own_group():
    """跨城方案终点=到达站、游览链起点也是到达站：仍分两组，不按首尾相接合并。"""
    ride = _seg("ride", "rail", "cross", "x:artA", "rail", "深圳北站", "遵义站")
    c1 = _seg("s1", "transit", "city", "c:0", "transit", "遵义站", "遵义会址")
    c2 = _seg("s2", "transit", "city", "c:0", "transit", "遵义会址", "红军山")
    got = _run([ride, c1, c2])["groups"]
    assert got is not None and len(got) == 2
    assert [g["items"] for g in got] == [[0], [1, 2]]
    # 线上的标签不同也各自成组
    r1 = [
        _seg("a1", "rail", "cross", "", "rail", "深圳北站", "遵义站", "前往一：G2930 深圳北出发",
             "前往一：G2930 深圳北出发"),
    ]
    r2 = [
        _seg("b1", "transit", "city", "", "transit", "遵义站", "遵义会址", "游览一：红色经典线",
             "游览一：红色经典线"),
        _seg("b2", "transit", "city", "", "transit", "遵义会址", "红军山", "游览一：红色经典线",
             "游览一：红色经典线"),
    ]
    keys = _run(plan_keys=r1 + r2)["planKeys"]
    assert keys == ["plan:rail:前往一：G2930 深圳北出发", "plan:transit:游览一：红色经典线",
                    "plan:transit:游览一：红色经典线"]


@pytestmark_node
def test_assign_plan_keys_merges_a_city_access_leg_into_the_only_matching_cross_plan():
    """单独排的进站市内段（终点=某方案的上车站）唯一命中时并入该方案。"""
    acc = _seg("acc", "transit", "city", "", "", "坪山区创景路", "深圳北站")
    acc["_chain"] = 0
    a = _seg("ride", "rail", "cross", "", "rail", "深圳北站", "遵义站", "G2930 · 深圳北出发")
    a["artId"] = "artA"
    a["planStationFrom"] = "深圳北站"
    a["planStationTo"] = "遵义站"
    b = _seg("ride", "rail", "cross", "", "rail", "深圳坪山站", "遵义站", "G2944 · 深圳坪山出发")
    b["artId"] = "artB"
    b["planStationFrom"] = "深圳坪山站"
    b["planStationTo"] = "遵义站"
    keys = _run(plan_keys=[acc, a, b])["planKeys"]
    assert keys == ["x:artA", "x:artA", "x:artB"]


@pytestmark_node
def test_labeled_single_access_leg_is_added_to_cross_plans_not_a_tour_group():
    """单景点实测（2026-12-30）：模型给「到达站→景点」这一段打上「游览：…」单段标签。
    它只是跨城出站接驳，不算一套游览路线：并进到达同一站的每套前往方案，
    两套前往方案各接一份，跨城组与游览组不再多出一组。"""
    def cross(art, label):
        s = _seg("ride", "rail", "cross", "", "rail", "深圳北站", "上海虹桥站", label, label)
        s["artId"] = art
        s["planStationFrom"] = "深圳北站"
        s["planStationTo"] = "上海虹桥站"
        return s

    r1 = cross("artA", "前往一：G270 深圳北出发")
    r2 = cross("artB", "前往二：T2790 深圳出发")
    leg = _seg("leg", "transit", "city", "", "", "上海虹桥站", "迪士尼乐园",
               "游览：迪士尼乐园两天一晚", "游览：迪士尼乐园两天一晚")
    res = _run(plan_keys=[r1, r2, leg])
    assert res["planKeys"] == [
        "plan:rail:前往一：G270 深圳北出发",
        "plan:rail:前往二：T2790 深圳出发",
        "plan:rail:前往一：G270 深圳北出发",
        "plan:rail:前往二：T2790 深圳出发",
    ]
    got = res["afterGroups"]
    assert len(got) == 2
    assert [g["items"] for g in got] == [[0, 2], [1, 3]]
    assert got[0]["label"].startswith("前往一")
    assert got[1]["label"].startswith("前往二")
    assert all("游览" not in g["label"] for g in got)


@pytestmark_node
def test_labeled_single_city_leg_away_from_station_keeps_its_own_plan_key():
    """标签单段的两端接不上任何跨城方案的上下车站时，仍保留自己的方案组。"""
    r1 = _seg("ride", "rail", "cross", "", "rail", "深圳北站", "上海虹桥站",
              "前往一：G270 深圳北出发", "前往一：G270 深圳北出发")
    r1["artId"] = "artA"
    r1["planStationFrom"] = "深圳北站"
    r1["planStationTo"] = "上海虹桥站"
    leg = _seg("leg", "transit", "city", "", "", "迪士尼乐园", "迪士尼小镇",
               "游览：小镇散步", "游览：小镇散步")
    res = _run(plan_keys=[r1, leg])
    assert res["planKeys"] == [
        "plan:rail:前往一：G270 深圳北出发",
        "plan:transit:游览：小镇散步",
    ]


@pytestmark_node
def test_expand_cross_drops_derived_egress_when_access_leg_was_merged():
    """跨城展开成 接驳+车次+出站接驳 时，若同起终点的进入站接驳已并入本方案，
    派生出来的出站接驳不再重复出卡（保留模型 plan_route 那一段）。"""
    pk = "plan:rail:前往一：G270 深圳北出发"
    parts = [
        {"key": "acc", "derived": True, "scope": "city", "planKey": pk,
         "from": _pt("深圳北站"), "to": _pt("上海虹桥站")},
        {"key": "ride", "derived": False, "scope": "cross", "planKey": pk,
         "from": _pt("上海虹桥站"), "to": _pt("上海虹桥站")},
        {"key": "egr", "derived": True, "scope": "city", "planKey": pk,
         "from": _pt("上海虹桥站"), "to": _pt("迪士尼乐园")},
    ]
    city = [{"key": "leg", "derived": False, "scope": "city", "planKey": pk,
             "from": _pt("上海虹桥站"), "to": _pt("迪士尼乐园")}]
    got = _run(dup_case={"parts": parts, "city": city, "planKey": pk})
    assert got["dupDrop"] == ["acc", "ride"]
    # 起终点不同的出站接驳（或别的方案）不受影响
    other = [{"key": "leg", "derived": False, "scope": "city", "planKey": "other",
              "from": _pt("上海虹桥站"), "to": _pt("迪士尼乐园")}]
    assert _run(dup_case={"parts": parts, "city": other, "planKey": pk})["dupDrop"] == \
        ["acc", "ride", "egr"]
