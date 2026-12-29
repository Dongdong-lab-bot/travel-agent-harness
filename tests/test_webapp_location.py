"""「用当前位置」前端守门：DOM 有了、样式没跟上、发出去忘了带 —— 都在这里拦。"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "webapp" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "webapp" / "style.css").read_text(encoding="utf-8")
CHAT = (ROOT / "webapp" / "chat.js").read_text(encoding="utf-8")
RM = (ROOT / "webapp" / "route_map.js").read_text(encoding="utf-8")


def test_both_composers_have_button_and_chip():
    assert 'id="loc-btn"' in HTML and 'id="loc-chip"' in HTML
    assert 'id="hero-loc-btn"' in HTML and 'id="hero-loc-chip"' in HTML
    assert HTML.count('class="loc-chip"') == 2
    assert HTML.count(" hidden></span>") >= 2


def test_chip_hidden_rule_wins_over_inline_flex():
    """inline-flex 会盖掉浏览器默认的 [hidden]，必须显式写一条。"""
    assert ".loc-chip[hidden] { display: none; }" in CSS
    assert ".loc-btn" in CSS and ".loc-bar" in CSS


def test_send_attaches_location_and_clears_it_after():
    assert "payload.location" in CHAT
    assert "locAttach = null" in CHAT
    # 没点按钮时不能凭空造一个 location 出来
    assert "if (locAttach)" in CHAT


def test_buttons_are_wired_in_init():
    assert "LOC_BTNS" in CHAT
    assert 'addEventListener("click", attachLoc)' in CHAT


def test_route_map_exposes_ensure_pos():
    assert "ensurePos: ensurePos" in RM


def test_geo_only_never_falls_back_to_city():
    """定位失败必须是 null —— 不能拿 IP/城市中心冒充当"你的位置"。"""
    block = RM.split("function geoOnly()", 1)[1].split("function currentPos()", 1)[0]
    assert "cityFallback" not in block
    assert "resolve(null)" in block


def test_button_copy_is_update_current_location():
    """"用当前位置" 改为 "更新当前位置"，让用户知道点它是刷新位置。"""
    assert HTML.count("更新当前位置") >= 2
    assert "用当前位置" not in HTML
    assert 'locAttach ? "已用当前位置" : "更新当前位置"' in CHAT


def test_route_map_exposes_sdk_loader_and_fresh_locate_for_me_page():
    """我的页的地图选点/定位复用路线地图的 SDK 加载与浏览器定位。"""
    assert "loadSdk: function () { return loadSdk(); }" in RM
    assert "locateFresh: geoOnly" in RM
    assert "if (!key) key = readKey();" in RM


def test_current_pos_rejects_city_level_point():
    block = RM.split("function currentPos()", 1)[1].split("function ensurePos()", 1)[0]
    assert "me.precise" in block and "me.manual" in block
    assert block.rstrip().endswith("null;\n  }".strip()) or "return null;" in block
