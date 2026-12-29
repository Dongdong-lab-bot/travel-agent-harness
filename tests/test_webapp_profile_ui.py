"""「我的」页个性化改造守门：气泡提醒、常住地址地图选点、当前位置联动。

只读源码断言（与 test_webapp_shell 同一路数）：DOM 在不在、样式有没有、
PATCH 的字段名对不对、地图与定位有没有复用现有能力。
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "webapp" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "webapp" / "style.css").read_text(encoding="utf-8")
APP = (ROOT / "webapp" / "app.js").read_text(encoding="utf-8")
RM = (ROOT / "webapp" / "route_map.js").read_text(encoding="utf-8")


def test_me_link_is_a_visible_pill_with_cartoon_tip_bubble():
    assert 'class="me-link"' in HTML and 'href="/me"' in HTML
    assert "我的" in HTML
    # 气泡：蓝底白字、无黑框，与「＋ 新对话」按钮同一套配色
    assert 'id="me-tip"' in HTML and "hidden" in HTML.split('id="me-tip"', 1)[1][:80]
    assert "在这里可以设置常住地址和出行偏好" in HTML
    assert 'id="me-tip-never"' in HTML and "我已知道，不再显示" in HTML
    tip_css = CSS.split(".me-tip {", 1)[1].split("}", 1)[0]
    btn_new_css = CSS.split(".btn-new {", 1)[1].split("}", 1)[0]
    assert "background: var(--brand)" in tip_css
    assert "color: #fff" in tip_css
    assert "border: 1px solid var(--brand)" in tip_css
    assert "background: var(--brand)" in btn_new_css and "color: #fff" in btn_new_css
    assert "#1f2937" not in CSS and "#fffbe8" not in CSS
    assert ".me-tip:hover .me-tip-never" in CSS
    # 触屏没有 hover，直接显示小字，否则手机用户关不掉
    assert "@media (hover: none)" in CSS
    # 新用户（没点过「不再显示」）一直显示，不再定时闪现；点了按账号永久关闭
    assert "function dismissMeTip" in APP
    assert "me_tip_dismissed: true" in APP
    assert "S.profile.me_tip_dismissed" in APP
    assert "function syncMeTip" in APP
    assert "tip.hidden = !meTipAllowed()" in APP
    assert "180000" not in APP and "startMeTip" not in APP
    # 首页自己带「最近的对话」；「我的」页本身也不用再提醒
    assert 'classList.contains("home-view")' in APP
    assert 'pathname.indexOf("/me") === 0' in APP


def test_home_address_uses_map_picker_instead_of_plain_text_input():
    assert "常住区域" not in APP and "常住区域" not in HTML
    assert "常住地址" in APP
    assert 'for="me-home-kind"' in APP and "地址性质" in APP
    for kind in ('data-kind="home"', 'data-kind="school"', 'data-kind="work"', 'data-kind="other"'):
        assert kind in HTML
    assert "回家 / 回学校" in APP

    # 弹窗：地图 + 图钉 + 定位按钮 + 腾讯返回的地址文本输入框
    for marker in (
        'id="addr-picker"',
        'id="addr-map"',
        'id="addr-locate"',
        'id="addr-text"',
        'id="addr-save"',
        'class="addr-pin"',
    ):
        assert marker in HTML, marker
    assert ".addr-map-box" in CSS and ".addr-pin" in CSS and ".addr-locate" in CSS
    assert "new TMap.Map" in APP and "RouteMap.loadSdk" in APP
    assert "/reverse_geocode" in APP
    assert 'id="me-pick-addr"' in APP and "地图标记" in APP
    # 保存的是地址文本 + 地图坐标 + 性质，并同步常住城市
    assert "home_place:" in APP and "home_lat:" in APP and "home_lng:" in APP
    assert "home_kind" in APP and "patch.home_city" in APP
    assert 'addrMap.on("idle"' in APP


def test_current_location_is_bound_to_chat_location():
    assert 'for="me-current-place"' in APP and "当前位置" in APP
    assert 'id="me-locate-now"' in APP
    # 定位用路线页同一套浏览器定位（RouteMap.locateFresh），不拿 IP 城市冒充
    block = APP.split("async function locateCurrentForProfile", 1)[1].split(
        "// ---------------------------------------------------------------- 常住地址地图选点", 1
    )[0]
    assert "RouteMap.locateFresh" in block
    assert "/reverse_geocode" in block
    assert "current_place" in block and "current_lat" in block and "current_lng" in block
    assert '"/me/profile"' in block
    # 聊天发带位置的消息时由服务端写进同一个字段（见 app/api.py ask）
    assert 'id="me-current-place"' in APP
    assert "带位置发消息后，这里会自动更新" in APP
