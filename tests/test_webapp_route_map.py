"""webapp「路线」页地图的守门用例：**读源码断言**，不需要浏览器。

为什么不做成真浏览器用例：下面这些约束都是"改一行就坏、但只有在地图上看才
看得出来"的类型（坐标顺序、坐标系、容器 0 宽、切 tab 重建实例）。文本断言
1 毫秒跑完，天天都跑；真浏览器那层另外由人工验收覆盖。

2026-11-24 起旧前端 ``web/map.js`` 与它的 ``test_web_map.py`` 已整体删除，
这里是**唯一**的地图前端测试。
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
    assert "weight + 5" in RM
    assert 'strokeColor: "#ffffff"' in RM


def test_fit_whole_route_inside_the_visible_area():
    """全览必须落在"抽屉以上"的可见区，否则整条路线有一半压在卡片底下。

    **不再依赖 setViewport 的 margins**：实测这版 BMapGL 在 Chrome 上完全忽略
    它（传与不传得到的中心、缩放一模一样），整条线会偏到一边。现在的做法是
    "造一个比内容更大的取景框，再交给 setViewport" —— 一次算完缩放与居中。

    反例说明为什么值得一条用例：跨城 1900 km 那条线原来只占屏幕左边 1/4，
    右边全是海面，用户会以为地图坏了。
    """
    block = RM.split("function fitVisible", 1)[1].split("function fitAll", 1)[0]
    assert "setViewport(frame.concat(pts))" in block, "取景框要连同真实点一起交给 setViewport"
    assert "padT" in block and "padB" in block and "padL" in block and "padR" in block
    assert "function merc(" in RM and "function invMerc(" in RM
    assert "visibleBox" in RM
    # 抽屉高度仍然参与计算（只是换成现场量）
    assert "currentInset()" in RM.split("function visibleBox", 1)[1][:400]
    assert "setBottomInset" in RM
    # 这三条是踩过的坑：margins 不认、setZoom 异步、pixelToPoint 另一套坐标。
    # 出现任何一个都说明有人在往老路上退。
    assert "margins" not in block
    assert "setZoom" not in block
    assert "pixelToPoint" not in block


def test_visible_box_keeps_room_for_the_sheet():
    """可见区顶部让开状态条、底部让开抽屉，不能算出负数高度。"""
    block = RM.split("function visibleBox", 1)[1].split("function pixelBox", 1)[0]
    assert "var top = 56;" in block
    assert "H - currentInset() - 40" in block
    assert "Math.max(top + 120" in block, "窗口很矮时也不能算出零高度"
    # 抽屉高度必须现场量：回调传进来的值在首帧还停在默认的 240
    assert "sheet.offsetHeight" in RM.split("function currentInset", 1)[1][:400]


def test_dashed_fallback_is_visually_distinct():
    assert 'strokeStyle: opt.dashed ? "dashed" : "solid"' in RM
    assert "opacity: dashed ? 0.45 : 0.95" in RM


def test_transit_now_fetches_leg_geometry():
    """公交改走 ``/api/transit_path``：一段行程里有多种交通方式，一串点表达不了。

    这条断言是**反向**的：以前这里守着"公交不许请求几何"，因为接口只给站名；
    现在腾讯给了 polyline + 站点坐标，再守住旧行为就等于把功能锁死在"一条直线"。
    """
    assert "/api/transit_path" in RM
    assert "function fetchTransit" in RM
    assert "transitCache" in RM
    assert 'if (seg.mode === "transit") return;' not in RM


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


# ---------------------------------------------------------------- 折线请求节流
# 这两条对应一组"看起来像地图做得糙、其实是被限流降级"的问题。放在一起，
# 因为它们是恶性循环：限速缺失造成直线，状态条覆盖又把这个证据藏起来。


def test_path_requests_are_throttled():
    """串行 ≠ 限速：段与段之间必须有间隔。

    百度路线规划限 3 QPS。上一段 200ms 就返回时，一秒照样能打五六发，
    第四发被拒，那一段就**永久**停在直线示意上 —— 失败不进缓存，
    而同一批数据不会再走一遍 `upgradePaths`。
    """
    gap = int(re.search(r"PATH_GAP_MS = (\d+)", RM).group(1))
    assert gap >= 300, f"间隔 {gap}ms 压不住 3 QPS"
    assert "setTimeout(function () { step(k + 1); }, PATH_GAP_MS)" in RM


def test_rate_limited_is_retried_once():
    """限流/断网重试有用；没 Key、没路可走重试只是白烧配额。"""
    assert re.search(r"PATH_RETRYABLE = \{[^}]*rate_limited", RM)
    assert "PATH_RETRYABLE = {" in RM and "rate_limited" in RM
    assert "fetchGeomWithRetry" in RM
    assert "PATH_RETRY_DELAY" in RM, "立刻重试等于在同一个时间窗里再撞一次"


def test_failure_reasons_cover_rate_limit():
    """只报"真实路线没取到"等于没说：限流和没配 Key 的处理方式完全不同。"""
    block = RM.split("function reasonText", 1)[1][:900]
    for reason in ("rate_limited", "config_error", "quota_exhausted"):
        assert reason in block, f"缺 {reason} 的说明"


def test_failures_are_reported_once_per_batch():
    """每段喊一句会把状态条刷成瀑布，用户也看不出影响范围。"""
    block = RM.split("function reportPathFailures", 1)[1][:700]
    assert "items.length" in block and "段路只能画直线" in block


# ---------------------------------------------------------------- 状态条多消息


def test_status_shows_most_severe_not_latest():
    """状态条按级别取，不是「最后到的那条」。

    否则"某段只能画直线"会被几十毫秒后的"已显示深圳"冲掉，
    用户看不到真原因，排查也会被带偏。
    """
    assert "LEVEL_RANK" in RM
    block = RM.split("function pickStatus", 1)[1][:700]
    assert "LEVEL_RANK" in block
    assert "more:" in block and "all:" in block, "剩下的提示要能被展开看到"


def test_status_can_retract_one_kind():
    """定位成功只撤定位提示，不能顺手清空 —— 那会抹掉同时发生的折线失败。"""
    assert "function retract" in RM
    assert 'retract("locate")' in RM
    assert 'emit("", "")' not in RM, "空文本通道已废弃，改成按 key 撤销"


def test_status_list_is_rendered_not_overwritten():
    block = TABS.split("function routeStatus", 1)[1][:1800]
    assert "route-status-list" in block
    assert "st.all" in block
    assert "el.textContent = text;" not in block, "又退回单槽覆盖了"


def test_status_list_has_style():
    assert ".route-status-list" in CSS
    assert ".route-status-more" in CSS


# ---------------------------------------------------------------- 公交逐段几何
# 一条公交方案里混着"走 2 公里 → 坐 5 站 → 再走 600 米"。画一根线表达不了
# 这层结构，所以后端给 ``legs``、前端一段交通方式一条线。


def test_each_transport_mode_has_its_own_colour():
    """颜色本身是信息：蓝车、绿走、橙地铁、玫红高铁、青航班。"""
    block = RM.split("var MODE = {", 1)[1].split("};", 1)[0]
    for mode in ("driving", "walking", "transit", "rail", "flight"):
        assert mode + ":" in block, f"MODE 缺 {mode}"

    leg = RM.split("var LEG = {", 1)[1].split("};", 1)[0]
    for kind in ("walk", "bus", "subway", "rail", "flight"):
        assert kind + ":" in leg, f"LEG 缺 {kind}"

    # 地铁和高铁必须是**不同**颜色，否则"这段是地铁还是高铁"看不出来
    assert 'subway: { color: "#e8590c"' in leg
    assert 'rail: { color: "#c2255c"' in leg


def test_long_distance_modes_are_dashed_straight_lines():
    """高铁/航班是跨城的：不画铁路/航路，只连一条**直虚线**。

    虚线是用户要的（"标出车站机场再连个虚线"）：它表达"这两点之间是直连的
    示意"，而不是"我们没取到路线"。为了不跟兜底虚线混，跨城虚线是满不透明、
    按交通方式上色；兜底虚线是半透明细线，并且状态条会写明原因。
    """
    assert re.search(r"STRAIGHT_MODES = \{ rail: 1, flight: 1 \}", RM)
    block = RM.split("function drawSegLine", 1)[1][:800]
    assert "STRAIGHT_MODES[seg.mode]" in block
    assert "dashed: true" in block

    transit_block = RM.split("function drawTransitSeg", 1)[1].split("function drawSegLine", 1)[0]
    assert "dashed: hop" in transit_block
    assert "hop = !!STRAIGHT_MODES[kind]" in transit_block


def test_transit_legs_draw_one_line_each_with_station_dots():
    block = RM.split("function drawTransitSeg", 1)[1].split("function drawSegLine", 1)[0]
    assert "legs.forEach" in block
    assert "pushLine(points, style, i" in block, "每一段都要各自成线"
    assert "drawStations" in block
    assert "markTransfers" in block
    assert "LEG[kind] || LEG.bus" in block


def test_transfers_use_a_ring_not_another_solid_dot():
    """实心点 = 沿途的站，环点 = 在这里换乘 —— 两种含义不能长得一样。"""
    assert ".route-station" in CSS and ".route-transfer" in CSS
    assert "border-radius: 50%" in CSS.split(".route-transfer", 1)[1][:200]
    node = CSS.split(".route-transfer", 1)[1].split("}", 1)[0]
    assert "background: transparent" in node, "换乘点必须是空心的"
    assert 'class="route-transfer"' in RM


def test_station_names_are_capped_for_long_lines():
    """跨省高铁三十几站，全写出来地图就是电话簿。"""
    block = RM.split("function drawStations", 1)[1][:1600]
    assert "list.length <= 8" in block
    assert "labelAll" in block


def test_cross_city_ends_are_pinned_even_without_stops():
    """跨城段没有中途站，只有上下车站 —— 这颗点不画，图上就没有"深圳北站"。

    12306 与机场数据都只给站名/坐标，不给沿途站点，所以 `leg.stops` 是空的。
    只看 `stops` 就等于把跨城段最关键的信息（从哪个站走、到哪个站）丢了。
    """
    block = RM.split("function drawStations", 1)[1].split("function markTransfers", 1)[0]
    assert "leg.from_stop, leg.to_stop" in block
    assert "if (!list.length) return;" in block, "别再用 stops 为空提前 return"
    assert "seen[key]" in block, "上下车点也出现在 stops 里时不能叠第二颗"


def test_no_legs_falls_back_to_a_straight_line():
    """拿不到 legs 时仍然画原来那根示意线，不能留一片空白。

    判据是"**有没有逐段几何**"，不是"是不是公交"：跨城段也走 transitCache
    （它的 legs 是"接驳 + 城际直线 + 接驳"三段）。
    """
    block = RM.split("function drawAll", 1)[1].split("function applyActive", 1)[0]
    assert "if (transitCache[seg.key])" in block
    # 没有 legs 就落到 drawSegLine，走 MODE[mode] 的虚线兜底
    assert "drawSegLine(seg, i);" in block


# ---------------------------------------------------------------- tabs 侧


def test_segment_modes_accept_rail_and_flight():
    """``plan_route`` 只认三种模式，但跨城行程里高铁/航班是真实存在的。

    认不出的 mode 一律按驾车 —— 颜色可能不准，但整段不能从地图上消失。
    """
    assert "MODE_ALIAS" in TABS
    block = TABS.split("var MODE_ALIAS", 1)[1].split("};", 1)[0]
    for alias in ("rail", "flight", "train", "plane"):
        assert alias in block
    assert 'rail: "高铁"' in TABS and 'flight: "航班"' in TABS
    assert '|| "driving";' in TABS


def test_cross_city_cards_say_why_it_is_a_straight_line():
    """卡片上写"跨城 · 直线"，免得用户以为是地图画得糙。"""
    assert "跨城 · 直线" in TABS


def test_map_labels_are_dom_pins_not_bmap_labels():
    """标签必须是 DOM 层：这版 SDK 的 ``removeOverlay`` 摘不掉 Label 的 div。

    实测症状：每次 ``drawAll`` 都重新 add 一遍，旧标签留在容器里；数据一换
    （比如从深圳行程切到跨城演示）旧标签全浮出来，地图上同时两个"起"。
    和"我的位置"用 DOM + ``pointToPixel`` 是同一个理由。
    """
    assert "new BMapGL.Label" not in RM
    for fn in ("addPin", "syncPins", "clearPins"):
        assert "function " + fn in RM, f"缺 {fn}"

    block = RM.split("function clearAllOverlays", 1)[1][:900]
    assert "clearPins()" in block, "重画前必须把上一批 pin 摘干净"

    # 地图一动就要重钉像素位置，否则标签会留在原地
    bind = RM.split('["moveend", "zoomend", "moving", "zooming"]', 1)[1][:220]
    assert "syncPins()" in bind


def test_pins_do_not_swallow_map_drag():
    """标签层盖在地图上：没有 ``pointer-events:none`` 就拖不动地图。"""
    node = CSS.split(".route-pin", 1)[1].split("}", 1)[0]
    assert "position: absolute" in node
    assert "pointer-events: none" in node


def test_map_labels_are_dom_pins_not_bmap_labels():
    """标签必须是 DOM 层：这版 SDK 的 ``removeOverlay`` 摘不掉 Label 的 div。

    实测症状：每次 ``drawAll`` 都重新 add 一遍，旧标签留在容器里；数据一换
    （比如从深圳行程切到跨城演示）旧标签全浮出来，地图上同时两个"起"。
    和"我的位置"用 DOM + ``pointToPixel`` 是同一个理由。
    """
    assert "new BMapGL.Label" not in RM
    for fn in ("addPin", "syncPins", "clearPins"):
        assert "function " + fn in RM, f"缺 {fn}"

    block = RM.split("function clearAllOverlays", 1)[1][:900]
    assert "clearPins()" in block, "重画前必须把上一批 pin 摘干净"

    # 地图一动就要重钉像素位置，否则标签会留在原地
    bind = RM.split('["moveend", "zoomend", "moving", "zooming"]', 1)[1][:220]
    assert "syncPins()" in bind


def test_pins_do_not_swallow_map_drag():
    """标签层盖在地图上：没有 ``pointer-events:none`` 就拖不动地图。"""
    node = CSS.split(".route-pin", 1)[1].split("}", 1)[0]
    assert "position: absolute" in node
    assert "pointer-events: none" in node


def test_pins_are_deduped_within_one_draw():
    """两条分段常常共用同一段地铁（来回都坐 2 号线）。

    同一个站画两遍，白描边叠两层，那几颗圆点会比别处粗一圈。
    """
    block = RM.split("function addPin", 1)[1][:700]
    assert "PIN_KEYS" in block
    assert "if (PIN_KEYS[key]) return null;" in block
    assert "PIN_KEYS = {};" in RM.split("function clearPins", 1)[1][:300]


def test_pins_are_deduped_within_one_draw():
    """两条分段常常共用同一段地铁（来回都坐 2 号线）。

    同一个站画两遍，白描边叠两层，那几颗圆点会比别处粗一圈。
    """
    block = RM.split("function addPin", 1)[1][:700]
    assert "PIN_KEYS" in block
    assert "if (PIN_KEYS[key]) return null;" in block
    assert "PIN_KEYS = {};" in RM.split("function clearPins", 1)[1][:300]
