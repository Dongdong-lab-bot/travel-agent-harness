"""前端底图的守门用例：**读源码断言**，不需要浏览器。

为什么不做成真浏览器用例：下面这几条约束都是「改一行就坏、但只有在地图上看
才看得出来」的类型，而真浏览器用例（W9）要 playwright、跑 40 秒、缺依赖时还会
被跳过 —— 跳过的那一刻它就不再守任何东西了。文本断言 1 毫秒，天天都跑。

真浏览器那层仍然有（``examples/web_ui_smoke.py`` 会检查 canvas 渲染出来了），
这里守的是**换源时最容易漏掉的那几行**。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAP_JS = (ROOT / "web" / "map.js").read_text(encoding="utf-8")
WEB_SERVER = (ROOT / "web_server.py").read_text(encoding="utf-8")


def test_map_js_uses_bmapgl():
    """底图必须走百度 BMapGL。"""
    assert "BMapGL" in MAP_JS
    assert "type=webgl" in MAP_JS, "百度 GL 版必须在 URL 里带 type=webgl"


def test_map_js_no_longer_uses_tmap():
    """腾讯那一套必须彻底清掉。

    留着 ``window.TMap`` 之类的残留不会报错 —— 它只会在没有腾讯 Key 时
    让 ``loadSdk`` 直接 reject，于是地图永久静默不显示。
    """
    assert "TMap" not in MAP_JS
    assert "map.qq.com" not in MAP_JS


def test_map_js_converts_gcj02_to_bd09():
    """后端给的是 GCJ-02，百度底图要 BD-09 —— 必须转，且方向要对。

    不转的后果不是报错，是**所有点整体偏移约 900 米**（实测天府广场
    GCJ-02 (104.0633, 30.6598) -> BD-09 (104.0698, 30.6659)，偏移 917 米）。
    在成都市图上看起来就像"酒店订到隔壁区了"。
    """
    assert "gcj02ToBd09" in MAP_JS
    # 加偏公式的两个特征常数，缺一个就不是 GCJ-02 -> BD-09
    assert "0.0065" in MAP_JS
    assert "0.006" in MAP_JS
    assert "X_PI" in MAP_JS


def test_map_js_point_is_longitude_first():
    """``BMapGL.Point`` 是 **(经度, 纬度)**，与腾讯 ``LatLng(纬度, 经度)`` 相反。

    这条反了地图会飞到南半球 —— 是"一眼可见"的错，但前提是有人去看。
    断言写法故意盯着"把转换结果的 lng 放在第一个参数"这件事。
    """
    occurrences = re.findall(r"new BMapGL\.Point\(([^)]*)\)", MAP_JS)
    assert occurrences, "至少要有一处 BMapGL.Point"
    for args in occurrences:
        first = args.split(",")[0]
        assert "lng" in first, f"第一个参数必须是经度，实际是：{args!r}"


def test_sdk_url_carries_the_ak():
    """Key 必须通过 URL 的 ``ak`` 参数传（百度没有别的加载方式）。"""
    assert "ak=" in MAP_JS
    assert "encodeURIComponent(key)" in MAP_JS


def test_map_key_in_api_state_is_the_browser_side_one():
    """``/api/state`` 只能下发**浏览器端** AK。

    服务端 AK 绑的是 IP 白名单，泄露等于把配额送人；而且它调不动 JS API
    （会报 203 APP 类型错误）。所以这里断言的是 ``get_js_key()`` 而不是 ``get_key()``。
    """
    assert "_baidu.get_js_key()" in WEB_SERVER
    assert "_baidu.get_key()" not in WEB_SERVER.split("def state")[1].split("def ")[0]


# ----------------------------------------------------------------------
# 真实路线（/api/route）—— 2026-10-19 新增
# ----------------------------------------------------------------------


def test_map_js_asks_the_backend_for_real_paths():
    """折线必须**从后端取**，不在浏览器里再算一遍。

    前端自己算（``BMapGL.DrivingRoute``）会得到第二份距离/时长，与
    ``plan_route`` 的数字打架；而且成绩单上"数据来自服务端工具"这句话就不成立了。
    """
    assert '"/api/route' in MAP_JS
    assert "DrivingRoute" not in MAP_JS
    assert "BusLine" not in MAP_JS


def test_map_js_sends_lat_lng_in_that_order():
    """``/api/route`` 的 ``from`` / ``to`` 是 **纬度,经度**（与百度返回的 path 相反）。

    写成 ``lng,lat`` 也不会报错 —— 后端会把 104 当纬度直接 400，
    于是所有段都退回虚线，看起来像"路线功能没做"。
    """
    assert 'fix(a.lat) + "," + fix(a.lng)' in MAP_JS
    assert 'fix(b.lat) + "," + fix(b.lng)' in MAP_JS


def test_map_js_keeps_a_dashed_fallback():
    """取不到折线时留虚线示意，并**和真路线视觉上分得开**。

    分不开的话，用户会把"两点之间直着画"当成"这条路能走"，那是比没有地图更糟的错。
    """
    assert 'strokeStyle: "dashed"' in MAP_JS
    # 真路线更粗更实，虚线更细更淡 —— 两个 strokeOpacity 必须有区分
    assert "strokeOpacity: 0.9" in MAP_JS
    assert "strokeOpacity: 0.45" in MAP_JS


def test_map_js_caps_how_many_segments_it_fetches():
    """一次行程最多取 N 段折线：每段一次调用，不能随着行程变长无限放大。"""
    assert "MAX_ROUTE_SEGMENTS" in MAP_JS
    assert "queue.slice(0, MAX_ROUTE_SEGMENTS)" in MAP_JS


def test_map_js_drops_stale_route_responses():
    """行程改了以后，上一份行程的折线不能补到新地图上（串台）。"""
    assert "routeState.seq !== seq" in MAP_JS


def test_route_endpoint_is_dispatched_on_get():
    """``/api/route`` 要在 ``do_GET`` 里真的有分支，否则前端一直拿 404 退虚线。"""
    assert 'elif path == "/api/route"' in WEB_SERVER
    assert "ROUTE_PATH_MODES" in WEB_SERVER
    # 公交不画折线：三种模式里不许出现 transit
    modes = re.search(r"ROUTE_PATH_MODES[^\n]*= \(([^)]*)\)", WEB_SERVER)
    assert modes, "ROUTE_PATH_MODES 应当是一个元组常量"
    assert "transit" not in modes.group(1)


# ----------------------------------------------------------------------
# 底图瓦片 403：空白网格必须自己解释，不能"看起来像我们画错了"
# ----------------------------------------------------------------------
#
# 2026-11-02 用户截图：红点、蓝线都在，底下一片空白网格。
# 真浏览器一查，`apimaponline*.bdimg.com/pvd/?qt=vtile&v=gl` 全是 **403**
# （响应头 `X-Error-Info: auth_remote`），换个 Referer 也一样 —— 是那把浏览器端 AK
# 没拿到底图鉴权（没勾 `jsapi底图`，或校验方式不是 Referer 白名单）。
#
# **代码没错，但用户只看到一张空白图**，只能理解成"地图坏了"。
# 所以这里守一件事：图上不去的时候，页面要自己说清楚，而且不能误报。

MAP_JS_TILES = MAP_JS  # 别名：这一段读的是同一个文件，名字只为可读
CARDS_JS = (ROOT / "web" / "cards.js").read_text(encoding="utf-8")


def test_map_js_watches_tilesloaded():
    """必须监听官方事件 `tilesloaded` —— 瓦片 403 时它**不会触发**，
    这正是我们能区分"底图好了"和"底图挂了"的唯一信号（实测 7 秒零事件）。"""
    assert 'addEventListener("tilesloaded"' in MAP_JS_TILES
    assert "watchTiles" in MAP_JS_TILES
    assert "TILES_TIMEOUT_MS" in MAP_JS_TILES


def test_map_js_only_warns_when_tiles_really_missing():
    """事件一到就清计时器：网络慢几百毫秒不该闪一句"底图没加载"。"""
    listener = MAP_JS_TILES.split('addEventListener("tilesloaded"', 1)[1][:400]
    assert "tilesOk = true" in listener
    assert "clearTimeout(tilesTimer)" in listener

    watcher = MAP_JS_TILES.split("function watchTiles", 1)[1][:400]
    assert "if (tilesOk || tilesTimer) return;" in watcher, "已加载过 / 已有计时器就不再排"
    assert "if (tilesOk) return;" in watcher, "到点时再确认一次，别误报"


def test_cards_js_explains_blank_basemap():
    """提示要落在页面上，并且说清"该去改哪里"——否则用户只会以为地图坏了。"""
    assert "onTilesFail" in CARDS_JS
    assert "底图没加载出来" in CARDS_JS
    # 两个可操作的方向：勾服务、改校验方式/白名单
    # 注意：控制台的勾选项**叫 `jsapi底图`，没有「JavaScript API GL」这个名字**
    # （2026-11-02 用户截图确认），所以提示必须写对，否则用户找不到。
    assert "jsapi底图" in CARDS_JS
    assert "Referer" in CARDS_JS
