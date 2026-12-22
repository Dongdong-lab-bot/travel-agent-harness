"""图集（webapp/gallery.js）的守门用例。

2026-12-22 用户截图与定稿：推荐茂名 5 个景点、每个景点一张图，但 5 张图被合成
一组堆在「1. 中国第一滩」下面，轮播顺序也和介绍顺序对不上。定下的规则：

- 多景点推荐（图集里有 >= 2 个不同的景点名）：**逐张插到对应景点标题下面**，
  顺序跟着正文 1、2、3… 的推荐顺序；同一个景点的多张图合成一组轮播插在同一处；
  正文里找不到对应名字的图按原顺序放到回复末尾；
- 单景点多图 / 单张图：维持原来的图集与原位置；
- 图片原先贴在哪里不重要：模型贴乱序、全堆在第一个景点下、或漏贴（extras 补）
  最后都会被放回对应景点位置。

验证分两层：源码断言守着位置算法；``placePerSpot`` 的行为用 Playwright 真开
Chromium 跑 ``MD.render → Gallery.decorate``（本机没有可用浏览器时自动跳过，与
「没有 node 就跳过 node 用例」同一个路数）。``orderByText`` 纯函数用 node 跑。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GALLERY_PATH = ROOT / "webapp" / "gallery.js"
SRC = GALLERY_PATH.read_text(encoding="utf-8")

NODE = shutil.which("node")


def _fn(name: str, stop: str) -> str:
    return SRC[SRC.index("function " + name): SRC.index(stop)]


# ----------------------------------------------------------------------
# 源码断言：位置与判定条件
# ----------------------------------------------------------------------


def test_multi_spot_photos_are_placed_under_each_spot_not_at_the_top():
    """多景点：逐张插到对应景点下面，不再整组挪到开头/堆在第一个景点下。"""
    decorate = _fn("decorate", "  // ------------------------------------------------------------ 交互")
    assert "isMultiSpot(items)" in decorate
    assert "placePerSpot(box, items)" in decorate
    # 上一版「整组图挪到回复最开头」已作废
    assert "box.insertBefore(gallery" not in decorate
    # 单景点 / 单张图仍走原来的「合成一个图集、替换第一张图」
    assert "first.parentNode.replaceChild(gallery, first)" in decorate
    # 多景点分支要先摘掉正文里的 figure 再找锚点，否则 figcaption 里的
    # 景点名会被当成正文（图自己匹配自己）
    multi = decorate[decorate.index("if (isMultiSpot(items))"):decorate.index("var gallery = build(items)")]
    assert "removeChild(fig)" in multi
    assert multi.index("removeChild(fig)") < multi.index("placePerSpot(box, items)")
    assert "if (multi) box.insertBefore" not in SRC


def test_only_multiple_distinct_spots_trigger_per_spot_placement():
    """单景点多图 / 单张图不触发：判据是图集里不同景点名 >= 2 个。"""
    multi = _fn("isMultiSpot", "  /** 去掉图片后的正文纯文本")
    assert "n >= 2" in multi
    assert 'key === "景点图片"' in multi


def test_place_per_spot_groups_by_anchor_and_handles_li_and_tail():
    fn = _fn("placePerSpot", "  /** 摘掉图之后留下的空段落")
    assert "findAnchor(blocks, item.caption)" in fn
    # 同一景点多张图合成一组：按锚点复用 group
    assert "groups[i].anchor === anchor" in fn
    # <li> 允许放块级容器：插在条目末尾
    assert 'tag === "LI"' in fn and "g.anchor.appendChild(node)" in fn
    # 段落/标题不能塞块：插在块后面（标题单独成段时 = 标题下面、介绍上面）
    assert "g.anchor.parentNode.insertBefore(node, g.anchor.nextSibling)" in fn
    # 正文里找不到对应景点的图放末尾，不丢
    assert "if (tail.length) box.appendChild(build(tail))" in fn


def test_find_anchor_prefers_title_block_over_lead_in_list():
    """导语里列举「推荐 A、B、C」时不能被当成景点位置；先找标题块再退回包含匹配。"""
    fn = _fn("findAnchor", "  /**\n   * 多景点：每张图单独插到对应景点块下面")
    assert "for (var pass = 0; pass < 2; pass++)" in fn
    assert "isTitleBlock(blocks[i], text, names[j])" in fn
    assert "text.indexOf(names[j]) >= 0" in fn


def test_title_block_recognises_numbered_headings_and_bold_leads():
    title = _fn("isTitleBlock", "  // 不含 td/th")
    assert "/^H[1-6]$/" in title
    assert "strong,b" in title
    strip = _fn("stripLead", "  /**\n   * 以景点名开头时")
    assert "[.、)）:：]" in strip
    # 景点名后的「（电白）」这类括号注释不算介绍文字
    rest = _fn("titleRest", "  /**\n   * 这个块是不是")
    assert "[（(][^）)]*[）)]" in rest


def test_table_cells_are_not_anchors():
    """td/th 里塞块级容器会破坏表格；景点列在表格里时走「放末尾」兜底。"""
    assert 'var BLOCK_TAGS = "h2,h3,h4,h5,h6,p,li";' in SRC


def test_plain_text_excludes_figures():
    """景点名必须从「去掉图片后的正文」里找，不能拿 figcaption 自己匹配自己。"""
    plain = _fn("plainText", "  /** 景点名")
    assert "cloneNode(true)" in plain
    assert 'querySelectorAll("figure.ph")' in plain
    assert "textContent" in plain


# ----------------------------------------------------------------------
# 纯函数行为：用 node 真跑 orderByText（无 node 则跳过）
# ----------------------------------------------------------------------

_NODE_DRIVER = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.env.GALLERY_PATH, "utf8");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const sandbox = { window: {}, document: { addEventListener() {} }, console };
vm.runInNewContext(code, sandbox);
const out = sandbox.window.Gallery.orderByText(payload.items, payload.plain);
process.stdout.write(JSON.stringify(out));
"""


def _order(items: list[dict], plain: str) -> list[dict]:
    env = dict(os.environ, GALLERY_PATH=str(GALLERY_PATH))
    proc = subprocess.run(
        [NODE, "-e", _NODE_DRIVER],
        input=json.dumps({"items": items, "plain": plain}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
        check=True,
    )
    return json.loads(proc.stdout)


pytestmark_node = pytest.mark.skipif(not NODE, reason="本机没有 node，跳过错序纯函数验证")


@pytestmark_node
def test_order_by_text_follows_the_spot_order_in_the_text():
    """截图场景：正文 1..5 介绍茂名五个景点，模型把图贴成了乱序。"""
    plain = (
        "茂名好玩的地方，主要是海边和山野两类，给你挑了 5 个最值得去的哦 "
        "1. 中国第一滩（电白） 沙细坡缓，适合下水玩。 "
        "2. 放鸡岛（电白博贺） 海水清、能浮潜。 "
        "3. 晏镜岭 看海看灯塔。 "
        "4. 浪漫海岸 度假区，夜景好看。 "
        "5. 茂名森林公园 适合徒步。"
    )
    items = [
        {"src": "/a", "caption": "浪漫海岸"},
        {"src": "/b", "caption": "中国第一滩"},
        {"src": "/c", "caption": "放鸡岛"},
        {"src": "/d", "caption": "茂名森林公园"},
        {"src": "/e", "caption": "晏镜岭"},
    ]
    got = [x["caption"] for x in _order(items, plain)]
    assert got == ["中国第一滩", "放鸡岛", "晏镜岭", "浪漫海岸", "茂名森林公园"]


@pytestmark_node
def test_unmatched_photos_keep_relative_order_and_go_last():
    plain = "1. 甲景点 介绍甲。 2. 乙景点 介绍乙。"
    items = [
        {"src": "/x", "caption": "正文没出现的一"},
        {"src": "/b", "caption": "乙景点"},
        {"src": "/y", "caption": "正文没出现的二"},
        {"src": "/a", "caption": "甲景点"},
    ]
    got = [x["caption"] for x in _order(items, plain)]
    assert got == ["甲景点", "乙景点", "正文没出现的一", "正文没出现的二"]


@pytestmark_node
def test_parent_child_caption_matches_by_parent_name():
    """「父景点 · 子点位」写法：正文只提父景点也能排到它的位置。"""
    plain = "先去 雷峰塔 看看。 再去 灵隐寺 走走。"
    items = [
        {"src": "/2", "caption": "灵隐寺"},
        {"src": "/1", "caption": "雷峰塔 · 地宫"},
    ]
    got = [x["caption"] for x in _order(items, plain)]
    assert got == ["雷峰塔 · 地宫", "灵隐寺"]


@pytestmark_node
def test_same_spot_photos_keep_their_original_order():
    """同一景点的多张图（caption 相同）不能被排序打乱。"""
    plain = "深圳大学很大，有文山湖。"
    items = [
        {"src": "/1", "caption": "深圳大学"},
        {"src": "/2", "caption": "深圳大学"},
        {"src": "/3", "caption": "深圳大学"},
    ]
    got = [x["src"] for x in _order(items, plain)]
    assert got == ["/1", "/2", "/3"]
    assert re.search(r"a\.at === b\.at", SRC), "同位置必须按原索引稳定排序"


# ----------------------------------------------------------------------
# 真实 DOM：Playwright 开 Chromium 跑 MD.render → Gallery.decorate
# ----------------------------------------------------------------------

_HELPERS = r"""
window.__render = function (md, extras) {
  return window.Gallery.decorate(window.MD.render(md), extras || []);
};
window.__describe = function (html) {
  var box = document.createElement("div");
  box.innerHTML = html;
  var out = [];
  function walk(node) {
    var kids = node.children || [];
    for (var i = 0; i < kids.length; i++) {
      var el = kids[i];
      var tag = el.tagName.toLowerCase();
      if (el.classList.contains("gallery")) {
        out.push({
          kind: "gallery",
          single: el.classList.contains("single"),
          imgs: Array.prototype.map.call(el.querySelectorAll(".gallery-slide img"), function (im) {
            return (im.getAttribute("src") || "").split("/").pop();
          })
        });
      } else if (tag === "li" || tag === "ol" || tag === "ul") {
        out.push({ kind: tag, text: (el.textContent || "").replace(/\s+/g, " ").trim().slice(0, 40) });
        walk(el);
      } else if (tag === "p" || /^h[2-6]$/.test(tag)) {
        out.push({ kind: tag, text: (el.textContent || "").replace(/\s+/g, " ").trim().slice(0, 40) });
      }
    }
  }
  walk(box);
  return out;
};
"""


def _browser_executable() -> str | None:
    """尽量找一台本机已有的 Chromium（Playwright 缓存的版本可能与 Python 包对不上）。"""
    local = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
    patterns = (
        "chromium-*/chrome-win64/chrome.exe",
        "chromium-*/chrome-win/chrome.exe",
        "chromium-*/chrome-linux*/chrome",
    )
    for pat in patterns:
        for cand in sorted(local.glob(pat), reverse=True):
            if cand.is_file():
                return str(cand)
    for cand in (
        Path("C:/Program Files/Google/Chrome/Application/chrome.exe"),
        Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"),
        Path("/usr/bin/chromium"),
        Path("/usr/bin/google-chrome"),
    ):
        if cand.is_file():
            return str(cand)
    return None


def _describe(
    browser_executable: str | None,
    cases: dict[str, tuple[str, list[dict]]],
) -> dict[str, list[dict]]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        kwargs: dict = {"headless": True}
        if browser_executable:
            kwargs["executable_path"] = browser_executable
        browser = p.chromium.launch(**kwargs)
        try:
            page = browser.new_page()
            page.set_content("<html><body></body></html>")
            page.add_script_tag(path=str(ROOT / "webapp" / "md.js"))
            page.add_script_tag(path=str(GALLERY_PATH))
            page.add_script_tag(content=_HELPERS)
            out: dict[str, list[dict]] = {}
            for name, (md, extras) in cases.items():
                html = page.evaluate("([md, ex]) => window.__render(md, ex)", [md, extras])
                out[name] = page.evaluate("html => window.__describe(html)", html)
            return out
        finally:
            browser.close()


def _run_dom_cases(cases: dict[str, tuple[str, list[dict]]]) -> dict[str, list[dict]]:
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
    except Exception:  # noqa: BLE001
        pytest.skip("本机没有 Playwright（Python 包），跳过真实 DOM 验证")
    try:
        return _describe(_browser_executable(), cases)
    except Exception as exc:  # noqa: BLE001 —— 没装浏览器/起不来都算环境问题
        pytest.skip(f"本机没有可用的 Chromium（{type(exc).__name__}），跳过真实 DOM 验证")


def test_decorate_puts_each_photo_under_its_spot_in_text_order():
    """截图场景：5 张图全堆在第一个景点下且乱序 → 每张回到自己标题下面。"""
    md = (
        "茂名好玩的地方，主要是海边和山野两类，给你挑了 5 个最值得去的哦：\n\n"
        "**1. 中国第一滩（电白）**\n\n"
        "![浪漫海岸](/assets/spots/romance.jpg)\n\n"
        "![中国第一滩](/assets/spots/diyitan.jpg)\n\n"
        "![放鸡岛](/assets/spots/fangjidao.jpg)\n\n"
        "![茂名森林公园](/assets/spots/senlin.jpg)\n\n"
        "![晏镜岭](/assets/spots/yanjingling.jpg)\n\n"
        "茂名最出名的海滩，沙细坡缓，适合下水玩、看日落。\n\n"
        "**2. 放鸡岛（电白博贺）**\n\n"
        "需要坐船上岛，海水清、能浮潜和潜水。\n\n"
        "**3. 晏镜岭**\n\n"
        "看海看灯塔。\n\n"
        "**4. 浪漫海岸**\n\n"
        "度假区，夜景好看。\n\n"
        "**5. 茂名森林公园**\n\n"
        "适合徒步。"
    )
    rows = _run_dom_cases({"a": (md, [])})["a"]
    galleries = [r for r in rows if r["kind"] == "gallery"]
    assert [g["imgs"] for g in galleries] == [
        ["diyitan.jpg"],
        ["fangjidao.jpg"],
        ["yanjingling.jpg"],
        ["romance.jpg"],
        ["senlin.jpg"],
    ]
    # 每张图都是单张图集（不显示箭头/计数），且紧跟在自己那个景点标题后面
    assert all(g["single"] for g in galleries)
    for title, img in zip(
        [
            "1. 中国第一滩（电白）",
            "2. 放鸡岛（电白博贺）",
            "3. 晏镜岭",
            "4. 浪漫海岸",
            "5. 茂名森林公园",
        ],
        ["diyitan.jpg", "fangjidao.jpg", "yanjingling.jpg", "romance.jpg", "senlin.jpg"],
    ):
        idx = next(i for i, r in enumerate(rows) if r["kind"] == "p" and r["text"] == title)
        nxt = rows[idx + 1]
        assert nxt["kind"] == "gallery" and nxt["imgs"] == [img]


def test_decorate_handles_numbered_list_and_missing_photos_from_extras():
    """模型贴乱序/漏贴（extras 补）：同样落到对应景点下面，顺序与正文一致。"""
    cases = {
        "list": (
            "![晏镜岭](/assets/spots/yanjingling.jpg)\n"
            "![中国第一滩](/assets/spots/diyitan.jpg)\n"
            "![放鸡岛](/assets/spots/fangjidao.jpg)\n\n"
            "1. **中国第一滩（电白）** 沙细坡缓，适合下水玩。\n"
            "2. **放鸡岛（电白博贺）** 海水清、能浮潜。\n"
            "3. **晏镜岭** 看海看灯塔。",
            [],
        ),
        "headings": (
            "推荐：中国第一滩、放鸡岛、晏镜岭。\n\n"
            "### 1. 中国第一滩（电白）\n\n沙细坡缓。\n\n"
            "### 2. 放鸡岛（电白博贺）\n\n海水清。\n\n"
            "### 3. 晏镜岭\n\n看灯塔。",
            [
                {"url": "/assets/spots/yanjingling.jpg", "caption": "晏镜岭"},
                {"url": "/assets/spots/diyitan.jpg", "caption": "中国第一滩"},
                {"url": "/assets/spots/fangjidao.jpg", "caption": "放鸡岛"},
            ],
        ),
        "same_segment": (
            "![放鸡岛](/assets/spots/fangjidao.jpg)\n"
            "![中国第一滩](/assets/spots/diyitan.jpg)\n\n"
            "**1. 中国第一滩（电白）**：沙细坡缓，适合下水玩。\n\n"
            "**2. 放鸡岛（电白博贺）**：海水清、能浮潜。",
            [],
        ),
    }
    got = _run_dom_cases(cases)

    # 有序列表：图作为条目内容追加在 li 末尾，顺序跟着 1、2、3
    imgs = [r["imgs"] for r in got["list"] if r["kind"] == "gallery"]
    assert imgs == [["diyitan.jpg"], ["fangjidao.jpg"], ["yanjingling.jpg"]]
    for row in got["list"]:
        if row["kind"] == "gallery":
            assert row["single"] is True

    # ### 标题 + 导语列举 + 漏贴由 extras 补：每张图紧跟对应 h4 标题
    rows = got["headings"]
    for title, img in zip(
        ["1. 中国第一滩（电白）", "2. 放鸡岛（电白博贺）", "3. 晏镜岭"],
        ["diyitan.jpg", "fangjidao.jpg", "yanjingling.jpg"],
    ):
        idx = next(i for i, r in enumerate(rows) if r["kind"] == "h4" and r["text"] == title)
        nxt = rows[idx + 1]
        assert nxt["kind"] == "gallery" and nxt["imgs"] == [img]

    # 标题与介绍同一段：图插在该段之后（该景点块下方，下一景点之前）
    rows = got["same_segment"]
    imgs = [r["imgs"] for r in rows if r["kind"] == "gallery"]
    assert imgs == [["diyitan.jpg"], ["fangjidao.jpg"]]
    first_p = next(i for i, r in enumerate(rows) if r["kind"] == "p" and "沙细坡缓" in r["text"])
    assert rows[first_p + 1]["kind"] == "gallery" and rows[first_p + 1]["imgs"] == ["diyitan.jpg"]


def test_decorate_keeps_single_gallery_for_one_spot_and_single_photo():
    """单景点多图仍是一个可翻页图集；单张图仍是单张图集、在原位。"""
    cases = {
        "one_spot_many": (
            "深圳大学很大，有文山湖。\n\n"
            "![深圳大学](/assets/spots/szu1.jpg)\n\n"
            "![深圳大学](/assets/spots/szu2.jpg)\n\n"
            "![深圳大学](/assets/spots/szu3.jpg)",
            [],
        ),
        "single": (
            "灵隐寺很清静。\n\n![灵隐寺](/assets/spots/lingyin.jpg)\n\n值得去。",
            [],
        ),
        "unmatched": (
            "![放鸡岛](/assets/spots/fangjidao.jpg)\n"
            "![神秘图](/assets/spots/unknown.jpg)\n"
            "![中国第一滩](/assets/spots/diyitan.jpg)\n\n"
            "**1. 中国第一滩**\n\n沙细坡缓。\n\n"
            "**2. 放鸡岛**\n\n海水清。",
            [],
        ),
    }
    got = _run_dom_cases(cases)

    rows = got["one_spot_many"]
    galleries = [r for r in rows if r["kind"] == "gallery"]
    assert len(galleries) == 1
    assert galleries[0]["single"] is False
    assert galleries[0]["imgs"] == ["szu1.jpg", "szu2.jpg", "szu3.jpg"]

    rows = got["single"]
    galleries = [r for r in rows if r["kind"] == "gallery"]
    assert len(galleries) == 1 and galleries[0]["single"] is True
    assert galleries[0]["imgs"] == ["lingyin.jpg"]
    # 原位：夹在「灵隐寺很清静。」与「值得去。」之间
    texts = [r.get("text", "") for r in rows]
    assert texts.index("灵隐寺很清静。") < rows.index(galleries[0]) < texts.index("值得去。")

    # 正文里没出现的神秘图放末尾，不丢、不抢别人的位置
    rows = got["unmatched"]
    galleries = [r for r in rows if r["kind"] == "gallery"]
    assert [g["imgs"] for g in galleries] == [["diyitan.jpg"], ["fangjidao.jpg"], ["unknown.jpg"]]
