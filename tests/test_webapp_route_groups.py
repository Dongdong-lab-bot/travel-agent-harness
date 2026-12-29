"""路线抽屉的分方案分组与全程标题（2026-12-29 用户反馈）。

- 同一轮里既有高铁又有航班时，两套方案的门到门三段**分组**展示：每组一个
  「起点 → 终点 · N 段 · 查看全程」头 + 自己那三段（此前 6 段串成一列）。
- 标题行在「N 段 查看全程」前面加上「起点 → 终点」。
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


def test_cross_segments_carry_their_plan_group():
    """跨城段与拆出来的接驳段都带 planKey / planMode，分组才有依据。"""
    seg = _block("function routeSegments()", "function optList(")
    assert 'planKey: isCross ? key : ""' in seg
    assert 'planMode: isCross ? mode : ""' in seg
    split = _block("function splitCrossSeg(", "function expandCross(")
    # acc / 两段高铁 ride / 换站 xfer / egr 都要继承：否则拆完后会掉出方案组
    # （中转行程拆出 4 类卡片：接驳、ride1、xfer(可选)、ride2、出站接驳）
    assert split.count("planKey: cx.planKey || cx.key") == 4
    assert split.count("planMode: cx.planMode || cx.mode") == 4


def test_overlay_renders_groups_with_title_before_segment_count():
    """每组一个头：route-title（起点 → 终点）在段数之前，段数紧跟查看全程。"""
    ov = _block("function routeOverlayHtml(", "function sumText(")
    assert "segGroups(segs)" in ov
    assert "groupHeadHtml(" in ov
    # 第一组的头留在 sheet 顶层（也是拖拽把手），其余几组的头进 seg-list
    assert "topHeads.join" in ov
    head = _block("function groupHeadHtml(", "function segGroupTitle(")
    assert "route-title" in head and "route-count" in head
    assert 'data-gseg="' in head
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
    """两个方案组各有一个「查看全程」，只给第一个绑事件的话第二个点了没反应。"""
    assert '$$("#route-overlay .seg-all").forEach' in TABS
    assert 'addEventListener("click", showAllSegs)' in TABS


def test_group_heading_styles():
    assert "#route-sheet .route-sum b.route-title" in CSS
    assert ".route-sum.route-group-head" in CSS
    # 摘要行改为可换行：标题独占一行，段数/按钮/详情在第二行
    block = CSS.split("#route-sheet .route-sum {", 1)[1].split("}", 1)[0]
    assert "flex-wrap: wrap" in block


# ----------------------------------------------------------------------
# 纯函数行为：用 node 真跑 segGroups / segGroupTitle（无 node 则跳过）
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
const out = {
  groups: Tabs.segGroups(payload.segs),
  titles: (payload.titles || []).map(function (g) { return Tabs.segGroupTitle(g); }),
};
process.stdout.write(JSON.stringify(out));
"""


def _run(segs: list[dict], titles: list[list[dict]] | None = None) -> dict:
    env = dict(os.environ, TABS_PATH=str(ROOT / "webapp" / "tabs.js"))
    proc = subprocess.run(
        [NODE, "-e", _NODE_DRIVER],
        input=json.dumps({"segs": segs, "titles": titles or []}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
        check=True,
    )
    return json.loads(proc.stdout)


def _seg(name: str, mode: str, scope: str, plan_key: str, plan_mode: str, frm: str, to: str) -> dict:
    s = {
        "key": plan_key + "|" + name,
        "mode": mode,
        "scope": scope,
        "planKey": plan_key,
        "planMode": plan_mode,
        "from": {"name": frm, "lat": 22.7, "lng": 114.4},
        "to": {"name": to, "lat": 27.7, "lng": 107.0},
    }
    return s


def _door_to_door(plan_mode: str, frm: str, station_a: str, station_b: str, to: str) -> list[dict]:
    pk = plan_mode + "|from|to"
    return [
        _seg("acc", "transit", "city", pk, plan_mode, frm, station_a),
        _seg("ride", plan_mode, "cross", pk, plan_mode, station_a, station_b),
        _seg("egr", "transit", "city", pk, plan_mode, station_b, to),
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
def test_group_title_is_origin_to_destination():
    rail = _door_to_door("rail", "坪山区创景路", "深圳北站", "遵义站", "遵义市")
    got = _run(rail, titles=[rail])["titles"]
    assert got == ["坪山区创景路 → 遵义市"]
    # 终点带括号注释时去掉括号（与卡片上的 placeName 同一口径）
    with_note = _door_to_door("rail", "坪山区创景路", "深圳北站", "广州南站", "长隆野生动物世界（游客服务中心）")
    got2 = _run(with_note, titles=[with_note])["titles"]
    assert got2 == ["坪山区创景路 → 长隆野生动物世界"]
