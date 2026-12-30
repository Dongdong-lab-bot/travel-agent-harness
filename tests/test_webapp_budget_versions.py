"""预算页多版本 + 聊天回复「查看预算」按钮 + 建议价调整展示（2026-12-29）。

- 只有真的算过预算（有 budget 产物）的回复才挂按钮：``budget_versions`` 只列预算产物，
  ``budgetCtaHtml`` 查不到版本就返回空串。
- 多版时预算页顶部出「第 N 版 / 共 M 版」，按 artifact_id 单条取旧版。
- 住宿/往返交通按同轮第一条建议酒店/班次更新后，预算页标出「按建议」与调整依据。

tabs.js 行为用 node 真跑（无 node 则跳过）；chat.js 做源码级接线断言。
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
CHAT = (ROOT / "webapp" / "chat.js").read_text(encoding="utf-8")
CSS = (ROOT / "webapp" / "style.css").read_text(encoding="utf-8")
NODE = shutil.which("node")


def test_chat_bubble_budget_button_is_wired_to_budget_versions():
    assert "applyBudgetVersions(pack.budget_versions || [])" in CHAT
    assert "budget_versions" in CHAT
    assert "budgetCtaHtml(m)" in CHAT
    assert "function budgetCtaHtml(m)" in CHAT
    assert "data-budget=" in CHAT
    assert "showBudgetVersion(el.dataset.budget)" in CHAT
    # 只有预算产物才建按钮：没算过预算的回复（如仅推荐景点）查不到版本 → 空串
    cta = CHAT[CHAT.index("function budgetCtaHtml(m)") : CHAT.index("function metaBar(m)")]
    assert "var v = budgetVer[m.id];" in cta
    assert 'if (!v) return "";' in cta


def test_tabs_budget_versions_and_adjustment_styles_exist():
    for token in (
        "budgetVersions", "budgetVerBarHtml", "showBudgetVersion",
        "bindBudget", "budgetVersionOf", "currentBudgetVersion",
    ):
        assert token in TABS, token
    assert "data-budget-ver" in TABS
    assert "adjByKey" in TABS and "bud-adj" in TABS and "bud-tag" in TABS
    for rule in (".bud-adj", ".bud-tag", ".route-cta.budget-cta", ".bud-row.adjusted"):
        assert rule in CSS, rule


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
const bodyEl = {
  innerHTML: "",
  querySelector: function () { return null; },
  classList: { add: noop, remove: noop, toggle: noop },
};
const S = {};
const sandbox = {
  window: {
    App: {
      S: S,
      api: async function (path) {
        if (path.endsWith("/budget_versions")) {
          return { items: payload.budgetVersions, total: payload.budgetVersions.length };
        }
        const m = path.match(/\/artifacts\/([^/?]+)/);
        if (m && payload.arts && payload.arts[m[1]]) return payload.arts[m[1]];
        return { items: [] };
      },
      $: function (sel) { return sel === "#tab-body" ? bodyEl : null; },
      $$: function () { return []; },
      esc: function (s) {
        return String(s == null ? "" : s)
          .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
      },
      placeName: placeName,
      loadingHtml: function (text) { return '<div role="status">' + text + "</div>"; },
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
  const bvers = payload.budgetVersions || [];
  await Tabs.load("c_test", [], {
    latest: payload.latest || {},
    budget_versions: bvers,
    itinerary_versions: [],
    stay_versions: [],
    routes: [],
    trains: [],
    lodgings: payload.lodgings || [],
    list: [],
  });
  S.tab = "budget";
  Tabs.renderTab();
  out.latestHtml = bodyEl.innerHTML;
  if (bvers.length) {
    await Tabs.showBudgetVersion(bvers[0].message_id);
    out.firstHtml = bodyEl.innerHTML;
    await Tabs.showBudgetVersion(bvers[bvers.length - 1].message_id);
    out.backHtml = bodyEl.innerHTML;
  }
  if (payload.showStays) {
    S.tab = "stays";
    Tabs.renderTab();
    out.staysHtml = bodyEl.innerHTML;
  }
  process.stdout.write(JSON.stringify(out));
})().catch(function (e) {
  process.stderr.write(String(e && e.stack || e));
  process.exit(1);
});
"""


def _budget_art(artifact_id, message_id, *, total, lodging, intercity, adjustments=None):
    return {
        "id": artifact_id,
        "message_id": message_id,
        "kind": "budget",
        "payload": {
            "destination": "杭州", "days": 3, "travelers": 2,
            "breakdown": {
                "lodging": lodging, "meals": 780, "local_transit": 270,
                "tickets": 540, "intercity_roundtrip": intercity,
            },
            "total": total,
            "per_person": round(total / 2),
            "adjustments": adjustments or [],
            "notes": [],
        },
    }


def _run(payload: dict) -> dict:
    env = dict(os.environ, TABS_PATH=str(ROOT / "webapp" / "tabs.js"))
    proc = subprocess.run(
        [NODE, "-e", _NODE_DRIVER],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
        check=True,
    )
    return json.loads(proc.stdout)


@pytest.mark.skipif(not NODE, reason="本机没有 node，跳过前端行为验证")
def test_budget_tab_switches_versions_and_shows_adjustments():
    old = _budget_art("b1", "m1", total=4950, lodging=1560, intercity=1800)
    new = _budget_art(
        "b2", "m2", total=3210, lodging=936, intercity=2154,
        adjustments=[
            {"key": "lodging", "label": "住宿", "from": 1560, "to": 936,
             "basis": "按第一条建议酒店「西湖边酒店」￥468/晚 × 1 间 × 2 晚"},
            {"key": "intercity_roundtrip", "label": "往返交通", "from": 1800, "to": 2154,
             "basis": "按第一条建议班次「G2930 二等座」￥538.5/人 × 2 人 × 2（往返）"},
        ],
    )
    versions = [
        {"message_id": "m1", "no": 1, "total": 4950, "artifact_id": "b1"},
        {"message_id": "m2", "no": 2, "total": 3210, "artifact_id": "b2"},
    ]
    out = _run({
        "budgetVersions": versions,
        "latest": {"budget": new},
        "arts": {"b1": old, "b2": new},
    })
    latest = out["latestHtml"]
    assert "第 2 版 / 共 2 版" in latest
    assert "合计 ￥3210" in latest
    assert "按建议" in latest
    assert "西湖边酒店" in latest and "G2930 二等座" in latest
    assert "原估算 ￥1560 → ￥936" in latest
    assert "原估算 ￥1800 → ￥2154" in latest
    assert "已按本轮第一条建议酒店/班次更新住宿、往返交通" in latest

    first = out["firstHtml"]
    assert "第 1 版 / 共 2 版" in first
    assert "合计 ￥4950" in first
    assert "按建议" not in first and "bud-adj" not in first
    assert "这是估算值，不是实时报价" in first

    # 点回最新一版能切回来
    assert "第 2 版 / 共 2 版" in out["backHtml"]
    assert "合计 ￥3210" in out["backHtml"]


@pytest.mark.skipif(not NODE, reason="本机没有 node，跳过前端行为验证")
def test_budget_tab_empty_state_without_budget():
    out = _run({"budgetVersions": [], "latest": {}, "arts": {}})
    assert "这一段对话还没有预算" in out["latestHtml"]
    assert "第 1 版" not in out["latestHtml"]
    assert "bud-adj" not in out["latestHtml"]


@pytest.mark.skipif(not NODE, reason="本机没有 node，跳过前端行为验证")
def test_stays_tab_shows_live_hotel_suggestions_without_lodging_table():
    """没有附近住宿表格时，住宿页也要显示 search_live_hotels 的推荐酒店与价格。"""
    stays = {
        "id": "s1",
        "message_id": "m9",
        "kind": "stays",
        "created_at": 200,
        "payload": {
            "city": "杭州", "checkin": "2026-12-29", "checkout": "2026-12-31",
            "nights": 2, "is_live": True,
            "near": {"query": "西湖", "name": "西湖", "radius_m": 3000},
            "hotels": [
                {"name": "西湖边酒店", "price_per_night_cny": 468,
                 "total_price_cny": 936, "rank": 1, "distance_m": 856,
                 "booking_url": "https://example.com/h/1"},
                {"name": "河坊街客栈", "price_per_night_cny": 388,
                 "total_price_cny": 776, "rank": 2},
            ],
        },
    }
    out = _run({"budgetVersions": [], "latest": {"stays": stays}, "arts": {}, "showStays": True})
    html = out["staysHtml"]
    assert "推荐酒店" in html
    assert "西湖边酒店" in html and "￥468/晚" in html and "全程 ￥936" in html
    assert "河坊街客栈" in html
    assert "Trip.com 公开页参考价" in html
    assert "按距 西湖 由近到远" in html and "直线 3.0 公里内" in html
    assert "距西湖 约 856 米" in html
    assert "这一段对话还没有附近住宿表格" not in html
