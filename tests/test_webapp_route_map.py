"""webapp「路线」页地图的守门用例：**读源码断言**，不需要浏览器。

为什么不做成真浏览器用例：下面这些约束都是"改一行就坏、但只有在地图上看才
看得出来"的类型（坐标顺序、坐标系、容器 0 宽、切 tab 重建实例）。文本断言
1 毫秒跑完，天天都跑；真浏览器那层另外由人工验收覆盖。

旧的 ``web/map.js`` 由 ``test_web_map.py`` 守着，两边互不影响。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RM = (ROOT / "webapp" / "route_map.js").read_text(encoding="utf-8")
TABS = (ROOT / "webapp" / "tabs.js").read_text(encoding="utf-8")
CHAT = (ROOT / "webapp" / "chat.js").read_text(encoding="utf-8")
HTML = (ROOT / "webapp" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "webapp" / "style.css").read_text(encoding="utf-8")


# ----------------------------------------------------------------------
# 底图与坐标
# ----------------------------------------------------------------------


def test_uses_bmapgl_webgl():
    assert "BMapGL" in RM
    assert "type=webgl" in RM, "百度 GL 版必须在 URL 里带 type=webgl"
    assert "ak=" in RM and "encodeURIComponent(key)" in RM


def test_point_is_longitude_first():
    """``BMapGL.Point`` 是 (经度, 纬度)。反了地图会飞到南半球。"""
    occurrences = re.findall(r"new BMapGL\.Point\(([^)]*)\)", RM)
    assert occurrences
    for args in occurrences:
        first = args.split(",")[0]
        assert "lng" in first, f"第一个参数必须是经度，实际是：{args!r}"


def test_converts_both_coordinate_systems():
    """artifacts 是 GCJ-02、底图要 BD-09；浏览器定位是 WGS-84。
    少转一层不会报错，只会整体偏 500~900 米。"""
    assert "gcj02ToBd09" in RM
    assert "0.0065" in RM and "0.006" in RM and "X_PI" in RM
    assert "wgs84ToGcj02" in RM
    assert "outOfChina" in RM, "境外坐标不能套国内加偏公式"


def test_sends_lat_lng_in_that_order_to_backend():
    """``/api/route_path`` 的 from/to 是 **纬度,经度**（与百度返回的 path 相反）。"""
    assert '"/api/route_path' in RM
    assert 'fix(seg.from.lat) + "," + fix(seg.from.lng)' in RM
    assert 'fix(seg.to.lat) + "," + fix(seg.to.lng)' in RM


def test_paths_come_from_backend():
    """折线必须从后端取：前端自己算会得到第二份距离/时长，与 plan_route 打架。"""
    assert "DrivingRoute" not in RM
    assert "BusLine" not in RM


# ----------------------------------------------------------------------
# 实例生命周期
# ----------------------------------------------------------------------


def test_guards_zero_width_container():
    """容器 0 宽时初始化 = 永久白图（面板折叠 / no-panel / 抽屉未滑入）。"""
    assert "offsetWidth" in RM
    assert "ensureMap" in RM


def test_observes_container_resize():
    """拖分隔条只改 CSS 变量，不触发 window.resize；移动端抽屉是 transform。"""
    assert "ResizeObserver" in RM
    assert "observe(" in RM


def test_map_survives_tab_switch():
    """地图容器必须是 #tab-body 的兄弟：那边每次切页都 innerHTML 重建。"""
    assert 'id="panel-body"' in HTML
    assert 'id="route-map"' in HTML
    assert 'id="route-canvas"' in HTML
    assert 'id="route-overlay"' in HTML
    assert "body.innerHTML = renderRoute" not in TABS
    assert 'classList.toggle("map-mode"' in TABS


def test_sdk_load_failure_can_retry():
    """超时后把 sdkPromise 置空，网络恢复还能画出来（不设永久失败标记）。"""
    assert "sdkPromise = null" in RM
    assert "sdkFailed" not in RM


# ----------------------------------------------------------------------
# 定位
# ----------------------------------------------------------------------


def test_location_falls_back_to_city_then_route():
    assert "navigator.geolocation" in RM
    assert "BMapGL.LocalCity" in RM
    assert "未拿到精确定位" in RM, "拒绝授权/非 HTTPS 时不能写成「你拒绝了定位」"


def test_city_fallback_never_lands_on_the_whole_country():
    """三级兜底：精确定位 → IP 城市 → **会话城市的地理中心**。

    没有第三级时，浏览器禁定位 + LocalCity 不回调（它偶发不回调），地图会停在
    全国视图，看起来像"地图坏了"。城市名由 tabs 从当前会话/常住城市带进来。
    """
    assert "BMapGL.Geocoder" in RM and "cityCenter" in RM
    fallback = RM.split("function cityFallback()")[1].split("function locate(")[0]
    assert "localCity()" in fallback and "cityCenter()" in fallback, "两级兜底要串起来"
    assert "setCity" in RM.split("window.RouteMap")[1]
    assert "payload.city" in RM, "show 自己也要接住城市，不能只靠 setCity"

    # 城市中心走**服务端**解析：浏览器 AK 可能根本没勾「地理编码」，SDK 的
    # getPoint 会静默不回调，前端只能干等超时
    assert "/api/city_center" in RM
    assert RM.index("/api/city_center") < RM.index("BMapGL.Geocoder"), "服务端那条要先试"

    # 同一批数据复用视野时才补定位（先点路线页、后打开会话），且只补一次
    assert "!me.tried) locate(false)" in RM

    # 城市由会话带来：chat 打开会话时记下，tabs 渲染路线页时传给地图
    assert "S.convCity" in CHAT
    assert re.search(r"city:\s*routeCity\(\)", TABS)
    assert "home_city" in TABS, "会话还没打开就点路线页时，用常住城市兜底"


def test_my_location_is_pinned_with_projection():
    """我的位置画成 DOM 层 + ``pointToPixel``。

    实测 Label 被 removeOverlay 后 DOM 仍留在图上（重画会叠出多个蓝点），
    Marker 的 ``icon`` 在这版 SDK 里也没渲染出来。DOM 层最稳，还能用 CSS 做光圈。
    """
    assert "pointToPixel" in RM
    assert "me-dot" in RM and ".me-dot" in CSS
    assert "@keyframes me-pulse" in CSS
    assert "new BMapGL.Marker" not in RM


# ----------------------------------------------------------------------
# 画线与视野
# ----------------------------------------------------------------------


def test_route_is_cased_with_two_polylines():
    """导航软件那种"路线包边"是两条线叠出来的：下层宽浅、上层窄深。"""
    assert RM.count("new BMapGL.Polyline") >= 2
    assert "style.weight + 5" in RM
    assert 'strokeColor: "#ffffff"' in RM


def test_fit_whole_route_with_margins():
    """全览必须给下方抽屉留白，否则"整条路线"有一半压在卡片底下。"""
    assert "setViewport" in RM
    assert "margins: [56, 24, Math.round(insetBottom) + 40, 24]" in RM
    assert "setBottomInset" in RM


def test_dashed_fallback_is_visually_distinct():
    assert 'strokeStyle: dashed ? "dashed" : "solid"' in RM
    assert "strokeOpacity: dashed ? 0.45 : 0.95" in RM


def test_transit_never_requests_geometry():
    """公交只有换乘汇总，没有站点几何；硬请求白烧一次配额。"""
    assert 'if (seg.mode === "transit") return;' in RM


def test_caps_and_serialises_path_requests():
    """百度 Web 服务 3 次/秒：串行 + 上限，别一次铺开十几段。"""
    assert "MAX_PATH_FETCH = 12" in RM
    assert "toFixed(6)" in RM, "缓存键浮点长尾会让后端几乎永不命中"
    assert "st.seq !== seq" in RM, "数据换了以后旧请求必须整批作废"


def test_basemap_style_is_optional():
    """样式接口没权限（或 AK 没开个性化地图）不能连画线一起崩掉。"""
    block = RM.split("function applyStyle", 1)[1].split("function applyDisplay", 1)[0]
    assert "try {" in block and "setMapStyleV2" in block
    assert "catch (e) { /* 默认底图 */ }" in block


def test_basemap_style_uses_v2_grammar():
    """V2 的三条坑：8 位色、没有 ``poi``、道路按等级拆开。"""
    block = RM.split("function applyStyle", 1)[1].split("function applyDisplay", 1)[0]
    colors = re.findall(r'color: "(#[0-9a-fA-F]+)"', block)
    assert colors, "样式表里总得有颜色"
    assert all(len(c) == 9 for c in colors), (
        f"V2 只认 #RRGGBBAA，6 位会被静默忽略：{sorted(set(c for c in colors if len(c) != 9))}"
    )
    assert 'featureType: "poi"' not in block, "V2 没有 poi 要素，写了也不生效"
    for name in ("highway", "arterial", "local"):
        assert f'featureType: "{name}"' in block, f"道路没按等级拆：缺 {name}"


def test_poi_stays_visible():
    """POI 是"认得出这是哪"的主要信息源 —— 只压色，不隐藏。"""
    block = RM.split("function applyStyle", 1)[1].split("function applyDisplay", 1)[0]
    assert 'featureType: "poilabel"' in block
    assert not re.search(r'poilabel[\s\S]{0,120}visibility: "off"', block), (
        "POI 又被关了，底图会退回只剩路网"
    )
    assert "setDisplayOptions" in RM, "内容开关没调，样式表管不到 POI 的显隐"
    assert re.search(r"poi:\s*true", RM)
    assert re.search(r"labelMargin:\s*\d+", RM), "不设标注间距，POI 文字会挤成一团"


def test_explains_blank_tiles():
    assert 'addEventListener("tilesloaded"' in RM
    assert "watchTiles" in RM
    assert "TILES_TIMEOUT_MS" in RM
    assert "jsapi底图" in RM


# ----------------------------------------------------------------------
# 数据来源与取下限
# ----------------------------------------------------------------------


def test_tabs_reads_route_artifacts_separately():
    """``list_artifacts`` 默认 limit=50 且所有 kind 共用，照片能把 route 挤出去。"""
    assert "/artifacts?kind=route" in TABS
    assert "loaded.routes" in TABS


def test_picks_latest_message_batch():
    """同一会话里两次不同行程混在一起会画出跨城的假线。"""
    assert "message_id" in TABS
    assert "MAX_ROUTE_ARTS" in TABS


def test_tabs_does_not_autoswitch_to_route():
    """规划落库只加红点，不抢当前页（用户已确认）。"""
    assert 'newestRoute !== routeSeenId' in TABS
    assert 'S.tab !== "route"' in TABS
    assert "markRouteSeen" in TABS


# ----------------------------------------------------------------------
# 抽屉与合规
# ----------------------------------------------------------------------


def test_sheet_is_draggable_without_dragging_the_map():
    assert 'data-snap="half"' in TABS
    assert "pointerdown" in TABS
    assert "e.stopPropagation();" in TABS
    assert "bindSheetDrag" in TABS


def test_sheet_keeps_baidu_logo_visible():
    """浮层不许压住百度 logo 与版权：底部固定留 28px。"""
    block = CSS.split("#route-sheet {", 1)[1][:400]
    assert "bottom: 28px" in block


def test_sheet_has_three_snaps():
    assert '#route-sheet[data-snap="peek"]' in CSS
    assert '#route-sheet[data-snap="half"]' in CSS
    assert '#route-sheet[data-snap="full"]' in CSS


def test_script_order_loads_route_map_before_tabs():
    assert HTML.index("/route_map.js") < HTML.index("/tabs.js")
