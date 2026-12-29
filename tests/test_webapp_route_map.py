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


def test_uses_tencent_gl():
    """底图是腾讯 GL（2026-11-25 停用百度）。SDK 地址与 Key 参数都不能再是百度那套。"""
    assert "https://map.qq.com/api/gljs" in RM
    assert "v=1.exp&key=" in RM and "encodeURIComponent(key)" in RM
    assert "BMapGL" not in RM, "百度 SDK 的调用点必须全部清掉"
    # 腾讯 GL **不需要 callback 参数**（百度那版要），照抄会让 onload 永不 resolve
    assert "script.onload" in RM
    assert "__bmapglReady" not in RM


def test_point_is_latitude_first():
    """``TMap.LatLng`` 是 (纬度, 经度) —— 与百度 ``Point`` 的 (经度, 纬度) **相反**。

    反了地图会飞到南半球，而且不报错。所有点都从 ``toPoint`` 一处产出，
    这里守住"唯一出口"，顺带守住参数顺序。
    """
    assert "new TMap.LatLng(Number(lat), Number(lng))" in RM
    occurrences = re.findall(r"new TMap\.LatLng\(([^)]*)\)", RM)
    assert occurrences
    for args in occurrences:
        first = args.split(",")[0].strip()
        assert "lat" in first, f"第一个参数必须是纬度，实际是：{args!r}"


def test_only_wgs84_conversion_remains():
    """artifacts / 后端折线 / 腾讯底图三者同为 GCJ-02，所以 BD-09 那层必须删掉；
    浏览器定位给的是 WGS-84，那一步仍然要转，且境外不能套国内加偏公式。"""
    assert "gcj02ToBd09" not in RM, "腾讯底图不需要 BD-09 换算，留着就是偏 900 米"
    assert "0.0065" not in RM and "X_PI" not in RM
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


def test_location_falls_back_to_city_center():
    """精确位置拿不到时退到"会话城市的地理中心"，而不是停在全国视图。"""
    assert "navigator.geolocation" in RM
    assert "未拿到精确定位" in RM, "拒绝授权/非 HTTPS 时不能写成「你拒绝了定位」"
    # 腾讯 GL 没有 LocalCity / Geocoder 组件，这两条 SDK 兜底必须删干净
    assert "LocalCity" not in RM
    assert "Geocoder" not in RM


def test_city_fallback_never_lands_on_the_whole_country():
    """两级兜底：精确定位 → **会话城市的地理中心**（服务端解析）。

    没有第二级时，浏览器禁定位 + 城市未知，地图会停在默认的全国视图，
    看起来像"地图坏了"。城市名由 tabs 从当前会话/常住城市带进来。
    """
    fallback = RM.split("function cityFallback()")[1].split("function locate(")[0]
    assert "cityCenter()" in fallback
    assert "setCity" in RM.split("window.RouteMap")[1]
    assert "payload.city" in RM, "show 自己也要接住城市，不能只靠 setCity"

    # 城市中心走**服务端**：浏览器 Key 未必勾了地理编码，SDK 那条还会静默不回调
    assert "/api/city_center" in RM
    assert "function cityCenter" in RM
    assert "fetchCity" in RM
    assert "centerOn(me.bd, 11)" in RM, "城市中心给 11 级；街道级会停在某个路口"

    # 同一批数据复用视野时才补定位（先点路线页、后打开会话），且只补一次
    assert "!me.tried) locate(false)" in RM

    # 城市由会话带来：chat 打开会话时记下，tabs 渲染路线页时传给地图
    assert "S.convCity" in CHAT
    assert "city: routeCity()" in TABS
    assert "home_city" in TABS, "会话还没打开就点路线页时，用常住城市兜底"


def test_my_location_is_pinned_with_projection():
    """我的位置画成 DOM 层 + ``projectToContainer``（腾讯 GL 的投影方法）。

    百度那版实测 Label 移除后 DOM 仍留在图上（重画会叠出多个蓝点）、Marker 的
    icon 也不渲染；DOM 层最稳，还能用 CSS 做光圈。换腾讯后这套原样保留，
    只把投影方法从 ``pointToPixel`` 换成 ``projectToContainer``。
    """
    assert "projectToContainer" in RM
    assert "pointToPixel" not in RM
    assert "me-dot" in RM and ".me-dot" in CSS
    assert "@keyframes me-pulse" in CSS
    assert "new TMap.MultiMarker" not in RM


def test_route_is_cased_with_polyline_border():
    """导航软件那种"路线包边"：腾讯用 ``PolylineStyle.borderWidth`` 描边。

    不再画第二根白线 —— 一个 MultiPolyline 图层里每段一条 geometry，
    白边由渲染器画，拐角处不会露怯，重画也只是 ``setGeometries([])``。

    描边宽度**跟着线宽走**：固定 5px 时，5px 的线套一圈 5px 白边，白边比线还宽，
    压淡的对照线就成了一根发白的水印。
    """
    assert "var border = rec.casing ? Math.max(2, Math.round(rec.weight / 3)) : 0;" in RM
    assert "borderWidth: border" in RM
    assert 'borderColor: "#ffffff"' in RM
    assert "new TMap.MultiPolyline" in RM
    assert "new BMapGL.Polyline" not in RM


def test_only_the_bold_line_gets_a_white_casing():
    """白边是不透明的，压在压淡的对照线外面只会把它糊得更看不清。"""
    block = RM.split("function pushLine", 1)[1].split("function flushLines", 1)[0]
    assert "casing: !opt.noCasing && opacity >= 1" in block


def test_fit_whole_route_inside_the_visible_area():
    """全览必须落在"抽屉以上"的可见区，否则整条路线有一半压在卡片底下。

    腾讯 GL 的 ``fitBounds(bounds, {padding})`` **原生支持四边独立留白**，
    所以百度那套"自己算墨卡托、把留白折成经纬度加进取景框"整段删掉了。
    这里守的是：四边留白真的传给了 fitBounds，且仍然按现场量的抽屉高度算。

    反例说明为什么值得一条用例：跨城 1900 km 那条线原来只占屏幕左边 1/4，
    右边全是海面，用户会以为地图坏了。
    """
    block = RM.split("function fitVisible", 1)[1].split("function boundsOf", 1)[0]
    assert "fitBounds(bounds, { padding: padding })" in block
    for side in ("top:", "left:", "right:", "bottom:"):
        assert side in block, f"padding 缺 {side}"
    assert "visibleBox" in RM
    # 抽屉高度仍然参与计算（现场量，不用回调传入的旧值）
    assert "currentInset()" in RM.split("function visibleBox", 1)[1][:400]
    assert "setBottomInset" in RM
    # 老路子上的东西一个都不该回来：setViewport 的 margins、异步 setZoom 后再量
    assert "setViewport" not in block
    assert "margins" not in block
    assert "pixelToPoint" not in block
    # 包围盒交给 SDK 累积，不再自己算墨卡托
    assert "LatLngBounds" in RM and "function merc(" not in RM


def test_visible_box_keeps_room_for_the_sheet():
    """可见区顶部让开状态条、底部让开抽屉，不能算出负数高度。"""
    block = RM.split("function visibleBox", 1)[1].split("function pixelBox", 1)[0]
    assert "var top = 56;" in block
    assert "H - currentInset() - 40" in block
    assert "Math.max(top + 120" in block, "窗口很矮时也不能算出零高度"
    # 抽屉高度必须现场量：回调传进来的值在首帧还停在默认的 240
    assert "sheet.offsetHeight" in RM.split("function currentInset", 1)[1][:400]


def test_dashed_fallback_is_visually_distinct():
    """虚线表示"这一段没有真实道路几何"。腾讯的虚线是 ``dashArray``，不是 strokeStyle。

    只在真需要虚线时才传：实线传 `[0, 0]` 是"零长虚线"，没意义。
    """
    block = RM.split("function lineStyleId", 1)[1].split("function clearAllOverlays", 1)[0]
    assert "if (rec.dashed) spec.dashArray = [10, 8];" in block
    assert "dashArray: rec.dashed" not in block, "实线别再传空 dashArray"
    assert "opacity: dashed ? 0.45 : 0.95" in RM
    assert 'strokeStyle: opt.dashed' not in RM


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


def test_basemap_uses_sdk_default_style():
    """腾讯 GL 的个性化样式要控制台建样式 ID，不能在代码里内联 JSON。

    百度那套 ``setMapStyleV2({styleJson})`` 没有对应物，所以这里守的是
    "别再拼一份 JSON 出来" —— 底图用 SDK 默认矢量底图，路线仍是视野里最跳的一层。
    """
    assert "setMapStyleV2" not in RM
    assert "styleJson" not in RM
    assert "baseMap: { type: \"vector\"" in RM


def test_poi_and_labels_stay_visible():
    """POI 与路名是"认得出这是哪"的主要信息源。

    腾讯把这两件事收进构造参数 ``baseMap.features``（``point`` / ``label``），
    不像百度那样另有一个 ``setDisplayOptions``；少写一个，底图就只剩路网。
    """
    assert re.search(r'features: \["base", "building3d", "point", "label"\]', RM)
    assert "setDisplayOptions" not in RM
    assert "showControl: true" in RM, "缩放控件/比例尺/审图号由 SDK 控件给"


def test_explains_blank_tiles():
    assert 'map.on("tilesloaded"' in RM
    assert "watchTiles" in RM
    assert "TILES_TIMEOUT_MS" in RM
    assert "JavaScript API GL" in RM, "瓦片出不来时要指到控制台勾选，而不是叫人去查网络"


def test_tabs_reads_route_artifacts_separately():
    """``list_artifacts`` 默认 limit=50 且所有 kind 共用，照片能把 route 挤出去。"""
    assert "/artifacts?kind=route" in TABS
    assert "loaded.routes" in TABS


def test_picks_latest_message_batch():
    """同一会话里两次不同行程混在一起会画出跨城的假线。"""
    assert "message_id" in TABS
    assert "MAX_ROUTE_ARTS" in TABS


def test_city_and_cross_city_segments_are_chained_separately():
    """跨城段是直线公里、市内段是路网公里，混在一个数组里串链会把两者相加。

    实测同名地点在两类段里的坐标差 945~1016 m（``世界之窗`` / ``故宫博物院``），
    接点根本对不上；所以按 ``scope`` 分组、各自 ``chainSegments`` 与截断。
    """
    assert 'scope: isCross ? "cross" : "city"' in TABS
    assert 'distance_kind === "straight_line"' in TABS
    assert 's.scope === "city"' in TABS
    assert 's.scope === "cross"' in TABS
    # 摘要只累加市内段，跨城段改为报段数
    assert "cityKm" in TABS and "crossCount" in TABS


def test_city_segments_straddle_the_cross_city_segment():
    """顺序必须是「进站前 → 跨城 → 出站后」。

    只按"市内在前、跨城在后"拼，混合会话会变成先跑完北京再坐高铁：
    实测 ``c_h0u4zsun4qjl`` 的原始顺序是 跨城 / 深圳段 / 北京段，拼完必须还原成
    深圳湾公园→世界之窗 、 世界之窗→故宫博物院（跨城）、 故宫博物院→景山公园。

    2026-12-24 又补了"门到门"口径：跨城段 from=创景路、to=长隆游客中心（含两端
    接驳的复合段），进站段是 *从* 跨城起点出发（坪山创景路→深圳北）、出站段是
    *到* 跨城终点结束（广州南站→长隆）。只认"市内段终点 == 跨城起点"时三段排成
    出站段 / 进站段 / 跨城 —— 所以两种口径都必须认。
    """
    assert "interleaveCityCross" in TABS
    # 跨类接点只能按地名找：两类产物的坐标差 945~1016 m，判等必然失败
    assert "samePlace(s.to, cx.from)" in TABS
    # 门到门口径：接驳段从跨城起点出发
    assert "samePlace(s.from, cx.from)" in TABS
    # 已到跨城终点的那段属于"出站后"，不能当进站前置
    assert "if (samePlace(s.to, cx.to)) continue;" in TABS
    # 找不到接点不许猜位置：剩下的市内段保持原顺序收在最后
    assert "out = out.concat(rest)" in TABS
    # 异地同名要挡掉：坐标相距 5 km 以上同名的不是同一处
    assert "> 5000" in TABS


def test_route_start_and_end_pins_mark_first_head_and_last_tail():
    """起 / 终必须钉在全程的头和尾：第一段起点、最后一段终点（2026-12-24）。

    以前拿 nodes[0] / nodes[last] 当起终点：顺序排错时"起"会落到半路的出站段上；
    跨城复合段（门到门）的端点与接驳段坐标差几百米、名字也不完全相等，
    合并不掉就会在起终点旁边再叠一颗重复编号钉。
    """
    draw = RM[RM.index("function drawAll("): RM.index("function segPointsOf")]
    # 多方案时起终点只标**当前方案组**的头和尾（planSegs = 非旁落方案的分段）
    assert "st.segs.forEach(function (seg, i) { if (!isPlanFar(i)) planSegs.push(seg); });" in draw
    assert "planSegs[0].from" in draw, "起点只能取当前方案组第一段的起点"
    assert "planSegs[planSegs.length - 1].to" in draw, "终点只能取当前方案组最后一段的终点"
    assert "sameNode(p, head)" in draw and "sameNode(p, foot)" in draw
    assert 'isStart ? "起"' in draw and 'isEnd ? "终"' in draw
    assert 'String(i);' in draw, "途经点编号从 1 开始，不能把起终算进去"

    # 跨城复合段在多段里只留"腿"：端点交给首段 / 末段，不再叠重复编号
    nodes = RM[RM.index("function collectNodes"): RM.index("/* 折线只有**一个**")]
    assert 's.scope === "cross"' in nodes and "segs.length > 1" in nodes
    assert "drop.from" in nodes and "drop.to" in nodes
    assert "sameNode(out[i], p)" in nodes, "坐标/地名同一处只留一颗"

    # 起终两钉要比途经点大一圈、层级更高，才不会被站点圆点或蓝点盖住
    start_rule = CSS.split(".route-stop.start, .route-stop.end", 1)[1].split("}", 1)[0]
    assert "width: 26px" in start_rule and "height: 26px" in start_rule
    assert ".route-pin.pin-start, .route-pin.pin-end { z-index: 6; }" in CSS


def test_cross_city_card_is_three_lines():
    """跨城段是"门到门"复合段，把它压成一行会读错。

    实测 G302：直线 1946.4 km，而接驳 10.1 km + 车上 + 接驳 6.9 km。
    所以跨城卡片拆三行（去车站 / 班次 / 从车站），且**不报直线公里**；
    ``duration_minutes`` 是门到门总时长（649 = 72 + 512 + 65），标「全程」。
    """
    assert "segMetaLines" in TABS
    assert '"去车站"' in TABS and '"从车站"' in TABS
    assert '"去机场"' in TABS and '"从机场"' in TABS, "航班也要有对应的措辞"
    assert "全程 " in TABS
    # 跨城分支里不许出现 km 拼接（那条 else 只服务市内段）
    cross_block = TABS.split('if (s && s.scope === "cross") {', 1)[1].split("if (s && s.km != null)", 1)[0]
    assert '" km"' not in cross_block, "跨城段不能复述直线公里"
    # 三行必须真占三行，不能靠 · 挤在一起
    assert ".seg-meta .leg { display: block; }" in CSS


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
    assert "(item.legs || []).forEach" in block
    assert "pushLine(points, style, i" in block, "每一段都要各自成线"
    assert "opt: item.variant" in block, "线要知道自己属于哪套方案"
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
    block = RM.split("function drawAll", 1)[1].split("function segPointsOf", 1)[0]
    # 键走 cacheKeyOf：产物自带几何时是 geometryKey，否则退回端点键
    assert "if (transitCache[cacheKeyOf(seg)])" in block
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


def test_map_labels_are_dom_pins():
    """标签必须是 DOM 层，不用 SDK 的 Label/Marker。

    百度那版实测：``removeOverlay(label)`` 只摘地图内部引用，对应的 div 还留在
    容器里 —— 每重画一次多叠一层，数据一换旧标签全浮出来（地图上同时两个"起"）。
    腾讯的 Label 没有这个毛病，但 DOM 这套已经跑通、样式更自由，换底图时原样保留：
    只把投影方法换成 ``projectToContainer``。
    """
    assert "new TMap.MultiLabel" not in RM
    for fn in ("addPin", "syncPins", "clearPins"):
        assert "function " + fn in RM, f"缺 {fn}"

    block = RM.split("function clearAllOverlays", 1)[1][:900]
    assert "clearPins()" in block, "重画前必须把上一批 pin 摘干净"

    # 地图一动就要重钉像素位置，否则标签会留在原地。
    # 腾讯的事件名是 pan/zoom/idle/bounds_changed（百度是 moveend/zoomend/moving/zooming）。
    bind = RM.split('["pan", "zoom", "idle", "bounds_changed"]', 1)[1][:220]
    assert "syncPins()" in bind
    assert "moveend" not in RM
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




# ----------------------------------------------------------------------
# 卡片与地图必须是同一套颜色（2026-11-26：用户反馈"颜色对不上"）
#
# 成因不是换底图引起的坐标问题，而是**换源之后地图的表达能力升级了、卡片没跟**：
# 腾讯的公交几何按 legs 逐段给（步行 / 公交 / 地铁），地图于是按每一小段上色
# （地铁 = 橙），而卡片那边 CSS 还写着 `.seg-mode.transit` 一片紫、文案一律「公交」。
# 同一条线在两处两个颜色，用户一眼就看出来。
# ----------------------------------------------------------------------


def test_palette_has_exactly_one_copy():
    """调色板只能有一份：route_map.js 挂到 window，tabs.js 读它。

    各写一份就一定会漂移 —— 这次漂移的正是"地铁橙"与"公交紫"。
    """
    assert "window.TravelPalette = { MODE: MODE, LEG: LEG }" in RM
    assert "window.TravelPalette" in TABS
    region = TABS.split("function legPalette", 1)[1].split("var SLOT_LABEL", 1)[0]
    assert not re.search(r"#[0-9a-fA-F]{6}", region), "卡片侧又抄了一份调色板"


def test_transit_card_mirrors_the_legs_on_the_map():
    """公交段卡片：色条与地图逐段同色，文字按链子说（地铁不再叫公交）。"""
    assert 'legs: mode === "transit" ? legChain(p.segments) : null' in TABS
    assert 'legs ? " has-legs" : ""' in TABS
    assert "legBar(legs)" in TABS
    assert 'l.kind === "subway" ? "地铁"' in TABS
    # 有色条就不能再挂着那根 currentColor 的虚短线
    assert ".seg-mode.has-legs::before { display: none; }" in CSS
    bar = CSS.split(".seg-bar {", 1)[1].split("}", 1)[0]
    assert "display: inline-flex" in bar


def test_leg_chain_accepts_both_shapes():
    """两种形状都要认：产物里的 ``subway: true`` 与几何接口的 ``vehicle: SUBWAY``。

    P6 把这套判断抽成了 ``legKind``（色条、逐步骤明细、地图上色共用一份），
    断言的落点跟着挪 —— 但"两种形状都认"这条约束不变。
    """
    kind = TABS.split("function legKind", 1)[1].split("function legChain", 1)[0]
    assert 'x.kind === "walk"' in kind
    assert "x.subway" in kind
    assert 'vehicle === "SUBWAY"' in kind

    block = TABS.split("function legChain", 1)[1].split("function legLabel", 1)[0]
    assert "var kind = legKind(x);" in block, "色条必须复用同一份判据，不能自己再写一遍"
    # 相邻同色必须合并，否则"步行-步行"会画成两截，色条与地图段数对不上
    assert "last.kind === kind" in block


def test_no_leg_chain_falls_back_to_one_colour():
    """没有换乘链就退回单色徽章 —— 与地图退回 ``MODE[transit]`` 紫线同一口径。"""
    assert "if (!Array.isArray(raw) || !raw.length) return null;" in TABS
    assert "var legs = s.legs;" in TABS
    assert "(legs && legLabel(legs)) || MODE_CN[s.mode] || s.mode" in TABS


def test_line_info_exposes_what_was_really_drawn():
    """把「真画出来的线」摊开给调试用（与 ``fitInfo`` 同一个理由）。

    2026-11-26 排查"颜色对不上"时，靠截图看不出地图上那根线到底是橙是紫；
    有了这张表就能直接对比卡片想表达的颜色与实际画出的颜色。
    """
    assert "lineInfo: function ()" in RM
    block = RM.split("lineInfo: function ()", 1)[1].split("wgs84ToGcj02", 1)[0]
    assert "color: rec.color" in block
    assert "dashed: !!rec.dashed" in block


# ----------------------------------------------------------------------
# 定位兜底（2026-11-27：浏览器定位在国内网络整条不通）
# ----------------------------------------------------------------------

def test_browser_geolocation_timeout_is_short():
    """等 9 秒才落回城市，用户看到的是"地图卡在全国视图"。

    实测这台机器上浏览器定位**永远**超时（error code 3），超时值直接决定
    空地图停在中国全图多久，所以必须短。
    """
    assert "timeout: 3500" in RM
    assert "}, 4000);" in RM


def test_ip_fallback_is_asked_before_city_center():
    """IP 回答"你现在在哪"，城市中心回答"你住哪"—— 前者更该先问。"""
    assert "/api/ip_location" in RM
    body = RM[RM.index("function cityFallback") : RM.index("function zoomFor")]
    assert body.index("ipCity()") < body.index("cityCenter()")


def test_empty_route_does_not_shout_about_location():
    """空面板上弹"定位不可用"会被读成"这功能坏了"。

    只查**提示文案**（带全角冒号那版）；``retract`` 的注释里提到这个词是
    在讲历史，不是发给用户的话。
    """
    assert "定位不可用：" not in RM
    assert "没能获取你的位置" in RM


def test_city_level_fallback_does_not_draw_a_dot():
    """城市级坐标（IP 质心）误差几十公里，画点等于骗人说"你在这里"。

    只有 ``getCurrentPosition`` 成功那条路才 ``placeMe()``；兜底只挪视野。
    """
    body = RM[RM.index("function cityFallback") : RM.index("function zoomFor")]
    assert "placeMe()" not in body
    assert "centerOn(me.bd, 11)" in body


def test_only_precise_position_draws_the_dot():
    """``me.bd`` 有值 ≠ 有精确定位：城市级兜底也会写它。

    两个入口都要拦（``placeMe`` 与 ``syncMe``），否则 ``drawAll`` 时圆点又会
    冒出来 —— 用户看到的是"你在这里"，实际误差几十公里。
    """
    assert "if (!map || !me.bd || !me.precise) return;" in RM
    assert "if (!map || !me.bd || !me.precise) { el.style.display = \"none\"; return; }" in RM


# ----------------------------------------------------------------------
# 手动选点：桌面浏览器唯一能落到街道/楼的路
# ----------------------------------------------------------------------

PICK_BLOCK = RM[RM.index("function startPick") : RM.index("function locate(force)")]


def test_pick_pin_sits_at_container_center():
    """图钉钉在正中央、拖地图时天然不动，不是"点一下地图落个点"。

    手指按下去会盖住落点，点完想微调只能重来；居中图钉可以边拖边看，
    松手才落位 —— 和微信「发送位置」同一套交互。
    """
    assert "#route-overlay .pick-pin" in CSS
    assert "left: 50%; top: 50%" in CSS
    assert ".pick-bar" in CSS and ".pick-tip" in CSS


def test_pick_never_touches_browser_geolocation():
    """选点全程不碰 ``navigator.geolocation``。

    这正是它的价值：非 HTTPS 的局域网地址上 ``getCurrentPosition`` 会直接
    失败，而选点走的是自己服务端的逆地理接口，照样能用。
    """
    assert "navigator.geolocation" not in PICK_BLOCK
    assert "/api/reverse_geocode" in PICK_BLOCK


def test_pick_requests_are_debounced_and_sequenced():
    """拖动时 idle 很密：既要防抖，也要让"拖走之后回来的旧响应"作废。"""
    assert "setTimeout(readPick, 420)" in RM
    assert "seq !== pick.seq" in PICK_BLOCK


def test_pick_commits_a_precise_point():
    """确认后必须标成 precise，否则 ``syncMe`` 的闸门会把蓝点藏起来。"""
    commit = RM[RM.index("function commitPick") : RM.index("function saveMine")]
    assert "me.precise = true" in commit
    assert "me.manual = true" in commit
    assert "saveMine(pt, label)" in commit


def test_manual_point_beats_auto_locate():
    """手点的位置优先级最高：比注定超时的浏览器定位、只到城市的 IP 都可信。"""
    assert 'MINE_KEY = "lx_my_pos"' in RM
    assert "if (!me.manual) adoptMine();" in RM


def test_pick_entry_is_wired_on_the_bottom_bar():
    assert 'data-act="pick"' in TABS
    assert "startPick()" in TABS


def test_accuracy_circle_is_labelled():
    """蓝点外面那个圈是**误差半径**，必须配一句人话。

    实测反馈：用户点「定位」看到"点外面套一个大圈"，第一反应是"这是什么、
    是不是地图坏了"。圈本身是对的（``me.accuracy`` 就是浏览器报的误差），
    缺的是说明。
    """
    assert "已定位（误差约 " in RM
    assert "me.accuracy" in RM


def test_overlay_clips_dom_markers_to_the_map():
    """覆盖层必须裁剪，否则蓝点会溢到聊天区。

    2026-11-27 实测：拖动地图后，18px 的蓝点（pulse 还会撑到约 58px）
    出现在左侧对话内容上。原因不是 z-index，是 ``syncMe`` 用
    ``projectToContainer`` 换算像素，拖走之后 x 变成负数，而覆盖层
    ``overflow`` 默认可见 —— 点就顺着负坐标爬到面板外面去了。
    """
    start = CSS.index("#route-overlay {")
    block = CSS[start : CSS.index("}", start)]
    assert "overflow: hidden" in block


def test_me_dot_is_hidden_once_out_of_view():
    """视野外要显式 ``display:none``，不能只靠裁剪。

    裁剪保证"看不见"，但不保证"不存在"：点贴在容器边缘时会露出半截
    （pulse 半径约 29px），像地图边上长了个疙瘩。判断口径与 ``syncPins``
    一致，缓冲 40px。
    """
    block = RM[RM.index("function syncMe") : RM.index("function placeMe")]
    assert "px.x < -40" in block
    assert "px.x > w + 40" in block
    assert 'el.style.display = "none"' in block


def test_geometry_requests_carry_the_conversation():
    """取几何时要带上会话 id：服务端靠它记归属，删会话才能一起清。

    纯记账 —— 传空、传错都不影响画图，所以拼在 URL 末尾、有就带没有就不带。
    """
    assert "function convQuery" in RM
    assert RM.count("convQuery()") >= 2, "route_path 与 transit_path 都要带"
    assert "st.conv = String((payload && payload.conv) || \"\")" in RM
    assert "conv: currentConv || \"\"" in TABS



# ----------------------------------------------------------------------
# 多方案同画（P5）：一次请求带回 2~3 套走法，全画上去、选中的满色
# ----------------------------------------------------------------------

# 多方案同画（P5）：一次请求带回 2~3 套走法，全画上去、选中的满色
# ----------------------------------------------------------------------

def test_every_option_gets_its_own_lines():
    """三套方案都要画：只画第一套时，点「方案 2」卡片变了、地图没变，
    用户会以为切换没生效。"""
    block = RM.split("function drawTransitSeg", 1)[1].split("function drawSegLine", 1)[0]
    assert "variantList(seg)" in block
    assert "list.forEach" in block
    assert "activeOptOf(i)" in block


def test_active_option_is_handed_to_the_layer_last_so_it_sits_on_top():
    """`MultiPolyline` 里**后画的压在上面**，所以选中的那套必须最后交上去。

    踩过的坑：段 0 的选中方案先被推进 `st.lines`，段 1 的 0.45 参照线后推。
    图层按数组顺序画，段 1 的淡线就压在了段 0 的加粗橙线上，把中间 10 个
    设备像素冲成浅橙 —— 用户看到的是"橙色的地铁线很淡，几乎看不到"。
    现在由 `flushLines()` 按 rank 从大到小排序来保证：选中段的当前方案
    rank=0，排最后，画在最上面。
    """
    block = RM.split("function flushLines", 1)[1].split("function legPoints", 1)[0]
    assert "b.rank - a.rank" in block, "rank 0 必须排在最后（最后画=在最上面）"
    assert "st.active === i ? 0 : 2" in block, "选中段的线要排在其他段之后"
    assert "rec.opt === activeOptOf(i) ? 0 : 1" in block, "段内当前方案要排在其他方案之后"


def test_station_rings_only_for_the_selected_option():
    """三套各标一遍站点，同一个站会套三个圈 —— 地图变成一片麻点。
    未选中的方案组也不标站点（两套方案的站名叠一起看不出在看哪套）。"""
    block = RM.split("function drawTransitSeg", 1)[1].split("function drawSegLine", 1)[0]
    assert "if (isAct) drawStations(leg, style, farPlan);" in block
    assert "if (skip) return;" in RM.split("function drawStations", 1)[1][:120]


def test_active_segment_dims_other_options_not_hides_them():
    """同段的其他方案压到 0.3：留着做对照，但不能和选中的抢。

    三档透明度在 `pushLine` 里定，不在画完后再改 —— 事后改样式实测改不动
    （rec 和 geometry.styleId 都变了，画面还是基础宽度）。
    """
    block = RM.split("function pushLine", 1)[1].split("function flushLines", 1)[0]
    assert "optNo === activeOptOf(i)" in block
    assert "opacity = DIM_OPT_OPACITY" in block
    assert "DIM_OPT_OPACITY = 0.3" in RM, "0.18 在浅色底图上几乎看不见"
    assert "opacity = DIM_SEG_OPACITY" in block, "整段不是重点时也要压淡"
    assert "DIM_SEG_OPACITY = 0.45" in RM, "0.2 时用户原话是\"几乎看不出路线\""


def test_other_options_are_dimmed_even_before_any_segment_is_picked():
    """**没点任何段**的时候也要分档，不能三条方案一起按原样式画。

    打开「路线」页的第一眼就是这个状态：一段公交带回 2~3 套走法，全部按原样
    叠上去，看起来就是"一根发灰的细线"（用户原话"这条线依然非常淡"）。
    所以判据是"是不是本段当前方案"，而不是"有没有选中段"。
    """
    block = RM.split("function pushLine", 1)[1].split("function flushLines", 1)[0]
    # 分档不能被包在 if (st.active >= 0) 里面 —— 那样默认态就没有第二档了
    tier = block.split("var isAct = optNo === activeOptOf(i);", 1)[1]
    tier = tier.split("var rec = {", 1)[0]
    assert "else if (!isAct)" in tier
    assert "weight = baseWeight + 3;" in tier, "当前方案默认就加粗，不用等用户点"


def test_selected_segment_weight_is_decided_before_drawing():
    """选中段加粗 3px 必须在构造 geometry 时就定好。

    这里是用户报的「点第一段看不到线」的落点：当时靠 `applyActive()` 事后
    换 styleId + `updateGeometries()`，数据全对、画面不动。现在 weight 在
    `pushLine` 里就写进样式，图层拿到的第一版就是 8px。
    """
    block = RM.split("function pushLine", 1)[1].split("function flushLines", 1)[0]
    assert "var selected = st.active === i;" in block
    assert "weight = baseWeight + 3;" in block
    assert "rec.styleId = lineStyleId(rec);" in block


def test_lines_are_handed_to_the_layer_in_one_batch():
    """一批线只在 `flushLines` 里 `setGeometries` 一次。

    逐条 `add()` 实测会让先画的那一段整段不渲染（geometry 都在图层里、坐标也
    投得出来，就是画不出），用户看到的就是「第一段没有线」。
    """
    push = RM.split("function pushLine", 1)[1].split("function flushLines", 1)[0]
    assert ".add(" not in push, "pushLine 只登记，不自己塞图层"
    flush = RM.split("function flushLines", 1)[1].split("function legPoints", 1)[0]
    assert "setGeometries(all)" in flush
    assert "setStyles(lineStyles)" in flush
    # 样式表先落地、几何后设置：同一帧里连着调，部分线拿不到刚建的样式
    assert flush.index("setStyles") < flush.index("setGeometries")


def test_default_option_falls_back_to_the_first_real_number():
    """后端 `variant` 用原始下标、空方案会被跳过，编号可能从 1 开始。

    写死 0 时"默认选中那套"一根线也匹配不上，整段会被当成"其他方案"压到
    0.3 —— 卡片显示得好好的，地图上那段却淡得像没画。
    """
    block = RM.split("function activeOptOf", 1)[1].split("function drawSegLine", 1)[0]
    assert "return v == null ? 0 : v" not in block, "不能写死 0"
    assert "list[0].variant" in block, "缺省应当取列表里第一个真实编号"


def test_segment_switch_redraws_instead_of_patching_styles():
    """切段整层重画，不走 `updateGeometries`。

    `updateGeometries` 会把 geometry 重复塞进图层：清空后仍残留 25 条
    （计划 28），多出来的就是它们。`applyActive` 因此整个删掉了。
    """
    assert "function applyActive" not in RM, "死代码留着会被再抄一次"
    block = RM.split("function focusSegment", 1)[1].split("function ", 1)[0]
    assert "drawAll();" in block
    assert "applyActive" not in block


def test_switching_option_redraws_because_markers_follow_it():
    """站点环和换乘点只属于选中那套，光改透明度搬不动它们。"""
    block = RM.split("function selectOption", 1)[1].split("function currentInset", 1)[0]
    assert "st.activeOpt[i] = v;" in block
    assert "drawAll();" in block
    assert "variantPoints(seg, v)" in block, "正被选中时要跟到那套方案上"


def test_option_switch_needs_no_extra_request():
    """三套几何在第一次取几何时就一起回来了，切方案不能再打上游。"""
    block = RM.split("function selectOption", 1)[1].split("function currentInset", 1)[0]
    assert "fetch(" not in block
    assert "transit_path" not in block


def test_variant_list_keeps_backward_compatibility():
    """缓存统一成 `{variants:[...]}`；只给 legs 的老形状也要能画，不能整段消失。"""
    block = RM.split("function variantList", 1)[1].split("function activeOptOf", 1)[0]
    assert "entry.variants" in block
    assert "entry.legs" in block
    assert '[{ variant: 0, legs: entry.legs }]' in block


def test_fit_all_only_covers_the_current_option():
    """全览只框**当前方案**，不是三套的并集。

    2026-12-07 改口径（P7 的一部分）：三套方案方向差得远时，并集会把视野拉远到
    整条线只有几像素高，"点一下更看不清"。切方案本来就会把视野跟过去
    （``selectOption`` 自己 fit），所以全览没有理由替用户看另外两套。

    编号对不上（老几何 / 后端跳号）时退回第一套，别让视野落空 —— 但那是
    **同一套**的兜底，不是把三套都框进来。
    """
    block = RM.split("function segPointsOf", 1)[1].split("function pathPoints", 1)[0]
    assert "activeOptOf(i)" in block
    assert "variantPoints(seg, v)" in block
    assert "list.forEach" not in block
    assert "variantPoints(seg, list[0].variant)" in block


def test_step_points_matches_by_line_name_not_only_by_number():
    """卡片明细与地图几何**可能是两次请求**，``step`` 编号会错开。

    实测「P6 验收」会话：卡片写「地铁13号线」、图上画的是「地铁2号线」直达
    （几何缓存按起终点存，两次规划共用一份）。只按编号匹配的话，点"13号线"
    会把视野框到 2 号线那一段 —— 比不框更糟。所以编号之后还要按线路名兜底。
    """
    block = RM.split("function stepPointsOf", 1)[1].split("function focusStep", 1)[0]
    assert "legFitsStep(legs[j], meta)" in block, "编号匹配后要校验线路名"
    assert 'String(legs[m].line || "").trim() === want' in block, "编号错开时按名字找"
    assert "walkOrdinalOf(seg, v, step)" in block, "步行段没名字，只能按第几个对"


def test_step_points_returns_empty_instead_of_framing_a_wrong_step():
    """对不上就返回空：卡片不高亮，用户看到的是"这一步没有图"。

    以前会 `item = list[0]` / `leg = legs[Number(step)]` 硬取一条 —— 屏幕上
    确实动了，但动到的是另一套方案/另一个步上。
    """
    block = RM.split("function stepPointsOf", 1)[1].split("function focusStep", 1)[0]
    assert "if (!item) return [];" in block
    assert "list[0]" not in block
    assert "if (!leg) return [];" in block


def test_step_kind_words_differ_between_card_and_geometry():
    """卡片把乘车细分成 subway / bus / rail（``legKind``），几何只有 walk / ride。

    拿 ``meta.kind === "ride"`` 比，乘车步一次都命中不了 —— 实测表现是
    "步行步能框、地铁步点了没反应"，排查时很容易以为是几何缺数据。
    """
    fit = RM.split("function legFitsStep", 1)[1].split("function walkOrdinalOf", 1)[0]
    assert 'var wantRide = meta.kind !== "walk";' in fit
    assert 'meta.kind === "ride"' not in fit

    block = RM.split("function stepPointsOf", 1)[1].split("function focusStep", 1)[0]
    assert 'meta.kind !== "walk" && meta.line' in block
    assert 'meta.kind === "walk"' in block


def test_step_click_only_marks_when_the_map_actually_moved():
    """高亮只在 ``focusStep`` 返回 true 之后才加。

    这一步没有可用几何（腿被清洗丢了、两份数据错配）时显示成选中，等于告诉
    用户"正在看这一步"，而他看的还是上一段的视野。
    """
    block = TABS.split("function focusStepIn", 1)[1].split("function routeStatus", 1)[0]
    assert "window.RouteMap.focusStep(i, v, k)" in block
    assert 'row.classList.add("on")' in block


def test_step_click_does_not_toggle_the_card():
    """点明细里的某一步时 ``stopPropagation``：否则外层卡片的"展开/收起"
    会跟着跑一遍，刚框到的视野又被收回整段。"""
    block = TABS.split('list.addEventListener("click"', 1)[1].split('list.addEventListener("keydown"', 1)[0]
    assert 'closest(".seg-step")' in block
    assert "ev.stopPropagation();" in block
    assert "focusStepIn(row);" in block


def test_option_state_resets_with_the_batch():
    """换一批数据（切版本）后方案选择回到第一套：旧下标可能指向不存在的方案。"""
    show_block = RM.split("function show(payload)", 1)[1]
    assert "st.activeOpt = [];" in show_block.split("st.seq += 1;")[0]


# ----------------------------------------------------------------------
# 产物自带几何（P8，2026-12-07）
# ----------------------------------------------------------------------
#
# 病根：明细来自 ``plan_route`` 那一刻的响应、折线由前端按起终点另取一次并
# 永久缓存 —— 两份快照可以差十几天（实测 9 号线 vs 13 号线），于是卡片和地图
# 各说各话，点某一步还对不上任何一条线。
# 修法：折线随产物落库，产物里带 ``geometry_key``，前端按键取。


def test_transit_prefers_the_geometry_that_came_with_the_artifact():
    """有 ``geometryKey`` 就按键取：那份折线和卡片明细是同一份响应。"""
    block = RM[RM.index("function fetchTransit") : RM.index("function fetchTransitLive")]
    assert "seg.geometryKey" in block
    assert "/api/geometry?key=" in RM
    assert "function fetchStoredGeom" in RM
    # 读不到必须退回现取 —— 老产物、库被清、键失效都要能画
    assert "return fetchTransitLive(seg);" in block


def test_stored_geometry_reports_missing_without_raising():
    """后端读不到给的是 ``ok=False``：前端据此退回现取，不当成错误刷状态条。

    这里守的是"不重试"：``missing`` 不是限流，重试只会在同一秒打三次。
    """
    block = RM[RM.index("function fetchStoredGeom") : RM.index("function fetchTransitLive")]
    assert 'reason: (data && data.reason) || "missing"' in block
    assert "PATH_RETRYABLE" not in block


def test_geometry_cache_is_keyed_by_the_artifact_not_the_endpoints():
    """缓存键必须能区分"哪一版走法"，否则同起终点的两次规划互相覆盖。

    ``seg.key`` 只有 ``mode|from|to``：换成地铁再排一次，两版共用一格缓存，
    后到的把先到的盖掉 —— 卡片换了一版、地图还是上一版。
    """
    assert "function cacheKeyOf" in RM
    assert "transitCache[seg.key]" not in RM
    assert "transitCache[cacheKeyOf(seg)]" in RM


def test_artifact_geometry_key_reaches_the_map():
    """产物里的 ``geometry_key`` 要一路传到 seg 上，否则地图拿不到。"""
    assert "geometryKey: String(p.geometry_key || \"\")" in TABS
    assert "seg.geometryKey" in RM


# ----------------------------------------------------------------------
# 卡片与地图不同源时要明说（P8 止血，2026-12-07）
# ----------------------------------------------------------------------
#
# 静默的不一致最贵：用户点了 9 号线那一行没反应，也没框到 13 号线，
# 只会以为"点击坏了"。修完数据源之后，老产物仍可能对不上（它们是按起终点
# 现取的），所以这一层提示必须留着。


def test_fit_check_compares_ride_line_names():
    """只比乘车段的线路名序列：步行段没有名字，数量本来就因方案而异。"""
    block = RM[RM.index("function cardMapFit") : RM.index("function stepMetaOf")]
    assert 's.kind === "walk"' in block
    assert 'leg.kind !== "ride"' in block
    assert 'card.join(">") === map.join(">")' in block
    # 比不出来（老几何缺 line）不能算"不匹配"，否则老会话天天弹提示
    assert "if (!card.length || !map.length) return null;" in block


def test_mismatch_is_reported_once_per_segment():
    """drawAll 每次都重画，提示必须只发一次，否则状态条被同一句话刷满。"""
    block = RM[RM.index("function noteFit") : RM.index("function drawSegLine")]
    assert "if (st.fitWarn[i]) return;" in block
    assert "st.fitWarn = {};" in RM, "换一批数据要清掉上一批的标记"
    assert "noteFit(seg, i, act);" in RM


def test_clicking_a_step_without_a_matching_leg_says_why():
    """点了一步却没有对应的线：要说出原因，不能静默 return false。"""
    block = RM[RM.index("function focusStep") : RM.index("function selectOption")]
    assert "cardMapFit(seg, opt)" in block
    assert "找不到对应的线" in block
    assert '"focus-" + i' in block
    # 别说"这一版"：抽屉顶上就有「第 N 版 / 共 M 版」，会读串
    assert "卡片排的是" in block and "地图画的是" in block
    assert "这一版排的是" not in RM[RM.index("function noteFit") : RM.index("function drawSegLine")]


# ----------------------------------------------------------------------
# 方案编号：卡片这一套要能对上地图那一套（2026-12-07）
# ----------------------------------------------------------------------
#
# 实测病案（会话 c_lho7nfz42k0j，深圳湾公园 -> 海上世界）：
#   地图 option 1 = 13号线 -> 9号线 -> 12号线，卡片「方案2」显示的正是这一套，
#   可提示写的是「这一版排的是 13号线、2号线」—— 那是**方案1**。
#   于是点「地铁9号线」找不到线、不高亮，看着像地图缺数据。
# 病根：optList 造方案对象时没写 variant，stepPoolOf 匹配不上就落到最后一行
# 静默取 seg.steps（永远是第一套）。


def test_card_options_carry_their_own_variant_number():
    """每套方案都要带上地图侧的编号，别只靠数组下标这层暗约定。"""
    block = TABS[TABS.index("function optList") : TABS.index("function interleaveCityCross")]
    assert "function one(variant," in block, "one() 必须收编号"
    assert "variant: variant," in block, "编号要写进方案对象"
    assert "one(0, p.distance_meters" in block, "首套固定 0"
    # 跳过备选时空号不能留洞，否则 chip 顺序和几何编号错位
    assert "one(list.length, a.distance_meters" in block


def test_step_pool_never_silently_falls_back_to_the_first_option():
    """有 opts 就必须落在某一套上；落空给 null，**不许**悄悄换成第一套。

    悄悄退回第一套是最坏的失败方式：提示里"这一版"和用户正看的那一套无关，
    点步还会拿错线路名，最后表现为"地图上找不到这条线"。
    """
    block = RM[RM.index("function stepPoolOf") : RM.index("function variantLegs")]
    assert "if (!opts.length) return (seg && seg.steps) || null;" in block
    assert "return null;" in block
    # 编号缺失时按下标兜底：老页面/老 opts 也能对上
    assert "opts[k].variant != null ? Number(opts[k].variant) : k" in block


def test_step_lookup_compares_variant_numerically():
    """`data-opt` 从 DOM 读回来可能是字符串，编号比较不能靠 `===`。"""
    block = RM[RM.index("function stepPointsOf") : RM.index("function focusStep")]
    assert "Number(list[k].variant) === Number(v)" in block
    assert "list[k].variant === v" not in RM


# ----------------------------------------------------------------------
# 0 米换乘步行（2026-12-07 用户实测）：
# ----------------------------------------------------------------------
#
# 会话 c_lho7nfz42k0j 方案 2 的第 5 行，卡片只有一个"步行"（距离 0、没有耗时），
# 点了地图停在南油站里、放大到 19 级街道图 —— 用户以为"最后一段步行"没被框到。
# 两件事都要修：那一步其实是**站内换乘**（不写清就会被当普通步行找），
# 而跨度 0 的边界框交给 fitBounds 只会把 SDK 顶到最大级别。


def test_zero_length_walk_between_rides_reads_as_a_transfer():
    """0 米步行夹在两条乘车之间 = 站内换乘；起点/终点那条不这么叫。"""
    block = TABS[TABS.index("function stepText") : TABS.index("function legLabel")]
    assert "st.meters0 && betweenRides" in block
    assert '"站内换乘"' in block
    assert 'prev.kind !== "walk" && !!next && next.kind !== "walk"' in block
    # 明细行要把"第几步、整套步骤"传进去，否则判不出前后是不是乘车段
    assert "stepText(st, k, steps)" in TABS


def test_step_list_marks_zero_distance_separately_from_missing():
    """``distance_meters: 0`` 与"没给距离"是两件事，不能都塌成 null。"""
    assert "meters0: isFinite(meters) && meters <= 0" in TABS


def test_degenerate_step_does_not_fit_bounds_to_max_zoom():
    """跨度趋近 0 的步段：居中定级，不要 fitBounds（会一路放大到 19 级）。"""
    block = RM[RM.index("function focusPoints") : RM.index("function fitVisible")]
    assert "spanOf(pts)" in block
    assert "span < NEAR_ZERO_SPAN" in block
    assert "centerOn(mid, NEAR_ZERO_ZOOM)" in block
    # 正常步段仍走框选
    assert "fitVisible(pts);" in block
    assert "NEAR_ZERO_SPAN = 0.0006;" in RM
    assert "NEAR_ZERO_ZOOM = 17;" in RM
    # focusStep 必须走新入口，别绕过它
    focus = RM[RM.index("function focusStep") : RM.index("function selectOption")]
    assert "focusPoints(pts);" in focus
    assert "fitVisible(pts);" not in focus


# ----------------------------------------------------------------------
# 跨城"门到门"复合段拆三段（2026-12-24 用户反馈）：
# 高铁段只要头尾（+ 中转站），两端市内接驳照市内公交卡片
# ----------------------------------------------------------------------


def test_cross_city_composite_splits_into_three_segments():
    """拆的是展示，不是重新算：用的就是 /api/intercity 回来的 trip.legs。"""
    assert "splitCrossSeg" in TABS and "expandCross" in TABS
    assert "expandCross(assignPlanKeys(interleaveCityCross(city, cross)))" in TABS
    for suffix in ("|acc", "|ride", "|egr"):
        assert suffix in TABS
    assert "rideOnly: true" in TABS
    # 城际腿必须按 mode + 班次首尾站认：出站接驳里也可能坐城际铁路
    #（实测珠海站→珠海长隆站就是 rail，取"第一条 rail"会拆错）
    block = TABS[TABS.index("function crossRideIndex") : TABS.index("function nameLike")]
    assert "from_station" in block and "to_station" in block
    assert "from_stop" in block and "to_stop" in block
    # 接驳段带 legs/steps（照市内公交卡片展开），城际段不报公里
    block = TABS[TABS.index("function splitCrossSeg") : TABS.index("function expandCross")]
    assert "tripSteps(accLegs)" in block and "tripSteps(egrLegs)" in block
    assert "legChain(accLegs)" in block and "legChain(egrLegs)" in block
    assert "km: null" in block
    # 拆分要挂在班次到货之后（trip 只有那时才有）
    apply_block = TABS[TABS.index("function applyTrip") : TABS.index("function replanNote")]
    assert "splitCrossSeg(seg, trip)" in apply_block
    assert "renderRouteLayer();" in apply_block


def test_split_cross_city_card_only_stations_and_train():
    """拆出来的城际段只写班次与头尾站（有中转站就串进去），不再写"去车站/从车站"。"""
    block = TABS[TABS.index("function segMetaLines") : TABS.index("function segMetaHtml")]
    ride_block = block.split('s.scope === "cross" && s.rideOnly', 1)[1].split('if (s && s.scope === "cross")', 1)[0]
    assert "去车站" not in ride_block and "从车站" not in ride_block
    assert "opt.from_station" in ride_block and "opt.to_station" in ride_block
    assert 'stops.join(" → ")' in ride_block
    # 未拆开的复合段仍保留三行兜底（取不到班次时不能让卡片空掉）
    assert '"去车站"' in TABS and '"从车站"' in TABS
    # 「全程」只留给未拆开的复合段；城际段写的就是车上时间
    assert 's.scope === "cross" && !s.rideOnly' in TABS


def test_split_cross_city_access_legs_are_drawn_like_city_transit():
    # 拆出的接驳段有几何来源，不该弹"当时没有保存地图轨迹"的重新规划横幅
    assert 'if (s.derived) return "";' in TABS
    # 展开后的几何随段带进地图（preloaded），不再重复请求 /api/intercity
    show = RM[RM.index("function show(") : RM.index("window.RouteMap = {")]
    assert "seg.preloaded" in show and "transitCache[cacheKeyOf(seg)]" in show
    assert "if (seg && seg.trip) storeTrip(i, seg.trip);" in show
    # 城际段两端是车站：必须留在编号节点表里（1 深圳北站 / 2 珠海站）
    nodes = RM[RM.index("function collectNodes") : RM.index("/* 折线只有**一个**")]
    assert 's.scope === "cross" && !s.rideOnly && segs.length > 1' in nodes
    # 站点名与编号节点同名时不再叠一颗标签
    stations = RM.split("function drawStations", 1)[1].split("function markTransfers", 1)[0]
    assert "nodeNames[nodeName({ name: s.name })]" in stations
    # 城际段的站点由编号节点标出，不再叠站点圆点
    transit = RM.split("function drawTransitSeg", 1)[1].split("function drawSegLine", 1)[0]
    assert "seg.rideOnly" in transit



# ----------------------------------------------------------------------
# 只查了车次（trains）没有跨城路线：连出默认高铁段（2026-12-24）
# ----------------------------------------------------------------------


def test_trains_only_reply_connects_the_stations_already_on_map():
    """模型只调 search_train + 两端市内 plan_route 时，两个高铁站都在图上。

    路线页只读 route 产物，于是中间缺一条铁轨线、卡片只剩公交/地铁。
    车次参考本来就已经查到了：取第一班、按它的首尾站补一条普通高铁段
    （与 plan_intercity 掉落的 rideOnly 段同形），不请求 /api/intercity。
    """
    seg = TABS[TABS.index("function routeSegments"):TABS.index("function optList")]
    assert "loaded.trains" in seg
    assert "trainCrossSeg(city, loaded.trains" in seg
    assert "interleaveCityCross(city, [trainCross])" in seg
    # 有真正的跨城产物时走原路，不能被车次段重复画一遍
    assert seg.index("if (cross.length) return expandCross") < seg.index("trainCrossSeg(city")

    block = TABS[TABS.index("function trainCrossSeg"):TABS.index("\n  /**\n   * 市内段按")]
    assert 'mode: "rail"' in block and 'scope: "cross"' in block
    assert "rideOnly: true" in block
    assert "from_station: a.name" in block and "to_station: b.name" in block
    assert "arrive_next_day" in block
    assert "preloaded: [ride]" in block
    # 没出现在市内段端点里的站（虎门）不凭空猜坐标画线
    assert "if (!a || !b) continue;" in block
    # 找到第一班就停
    assert "if (found) return;" in block
    # 站名判等必须严格：samePlace 的包含判定会让「东莞」吞掉「东莞南」
    key = TABS[TABS.index("function stationKey"):TABS.index("function hhmmMinutes")]
    assert 'charAt(s.length - 1) === "站"' in key
    assert "indexOf" not in key


def test_train_rail_station_endpoints_stay_in_the_numbered_nodes():
    # 补出的高铁段是普通跨城段，端点交给两边的市内段（站名一致、坐标相同）
    nodes = RM[RM.index("function collectNodes"):RM.index("/* 折线只有**一个**")]
    assert 's.scope === "cross" && !s.rideOnly && segs.length > 1' in nodes


def test_tabs_keeps_trains_in_sync_when_switching_versions_and_loading():
    # 切版本、旧加载路由都要把同轮车次换上，否则回看旧版会拿新版车次连线
    show = TABS[TABS.index("  async function showVersion"):TABS.index("  // ------------------------------------------------------------ 住宿表格")]
    assert "loaded.trains = batch.trains" in show
    load = TABS[TABS.index("  async function load("):TABS.index("  /** 正在看的是第几版")]
    assert "loaded.trains = batch.trains" in load
    assert "loaded.trains = prefetched.trains" in load
    batch = TABS[TABS.index("async function loadRouteBatch"):TABS.index("async function loadTrainBatch")]
    assert "loadTrainBatch(convId, seq, mid)" in batch


def test_split_cross_city_skips_empty_access_when_start_is_the_station():
    """起点就是上车车站时不要多出一张「公交 0 km 深圳北站→深圳北站」空卡片（2026-12-24）。"""
    block = TABS[TABS.index("function splitCrossSeg"):TABS.index("function expandCross")]
    assert "samePlace(cx.from, boardPt)" in block
    assert "samePlace(alightPt, cx.to)" in block
    assert "if (accLegs.length && !samePlace(cx.from, boardPt))" in block
    assert "if (egrLegs.length && !samePlace(alightPt, cx.to))" in block


def test_map_locks_the_train_chosen_by_the_planner():
    """路线页取接驳几何时要带上产物里的车次，不能让它重新挑一趟早班车。

    中转衔接时（11:23 到贵阳、12:38 再走）一旦重挑，卡片会显示 08:10 的车，
    地图也画到另一座车站 —— 看起来就是"中转段接不上/缺了一段"。
    """
    seg = TABS[TABS.index("function routeSegments"):TABS.index("function optList")]
    assert "trainCode:" in seg and "departAfter:" in seg
    fetch = RM[RM.index("function fetchIntercity"):RM.index("function fetchGeom")]
    assert "&train=" in fetch and "seg.trainCode" in fetch
    assert "depart_after=" in fetch and "seg.departAfter" in fetch


def test_repeated_identical_cross_plans_keep_only_the_last_but_distinct_ones_stay():
    """逐字相同的重复跨城计划（重试/重查）只留最后一次；但不同班次 / 上车站 /
    换乘方式是不同的可选方案（指纹不同），必须都留着并分组给用户选。

    以前按「同起终点」一刀切只留最后一条，会把"多趟车供选择"全吃掉。
    """
    seg = TABS[TABS.index("function routeSegments"):TABS.index("function optList")]
    assert "lastCross[s.planSig]" in seg
    assert 'return s.scope !== "cross" || lastCross[s.planSig] === s;' in seg
    assert "planSig:" in seg, "跨城方案必须带内容指纹（班次/上车站/换乘/起终点/日期）"
    # 去重必须发生在串链之前，否则重复段会先被串成两条并排的跨城段
    assert seg.index("lastCross[s.planSig]") < seg.index("orderCityPlans(")
