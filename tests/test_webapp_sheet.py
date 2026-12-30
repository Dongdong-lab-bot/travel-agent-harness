"""底栏（路线抽屉）与输入框的守门用例：**读源码断言**，不需要浏览器。

这一组全部来自 2026-11-26 的现场反馈，四条症状压在同一条根因上：

- 「底栏点了没反应、像不存在」；
- 「地图文字透在卡片上」；
- 「鼠标放在底栏上滚轮，地图却在放大」；
- 「没按左键地图也跟着鼠标动」。

前三条是同一个原因：腾讯 GL 在 ``#route-canvas`` 里塞了一个 ``z-index: 1000``
的图层，而 ``#route-overlay`` 只有 5 —— 底栏整块被压在地图下面，
``elementFromPoint`` 命中的是地图的 DIV。浏览器实测过，不是推测。

第四条是拖拽状态没被收回（松手落在拖拽容器之外，地图收不到 mouseup）。

这些约束的共同点：**改一个数字就坏，而且只有真点上图才看得出来**。所以用
字符串断言把它们钉住，1 毫秒跑完。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RM = (ROOT / "webapp" / "route_map.js").read_text(encoding="utf-8")
TABS = (ROOT / "webapp" / "tabs.js").read_text(encoding="utf-8")
APP = (ROOT / "webapp" / "app.js").read_text(encoding="utf-8")
HTML = (ROOT / "webapp" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "webapp" / "style.css").read_text(encoding="utf-8")


# ----------------------------------------------------------------------
# 层级：底栏必须在地图图层之上
# ----------------------------------------------------------------------


def test_overlay_sits_above_the_map_layers():
    """覆盖层 z-index 必须**大于腾讯自己那个 1000**。

    这是「底栏像不存在」的总根因。写回 5 或 10 会立刻复发：卡片点不动、
    滚轮缩放地图、地图文字透在卡片上。
    """
    block = CSS.split("#route-overlay {", 1)[1].split("}", 1)[0]
    z = int(re.search(r"z-index:\s*(\d+)", block).group(1))
    assert z > 1000, f"覆盖层 z-index={z}，压不过腾讯地图内部的 1000"


def test_map_canvas_is_walled_off():
    """地图容器必须自建层叠上下文（``isolation: isolate`` + ``z-index``）。

    光把 overlay 抬到 1200 是"跟腾讯比数字"：它今天写 1000，明天可以写 2000，
    而且部分机器上它把 WebGL 画布提升成独立合成层，地名会被合成到 DOM 之上 ——
    表现就是 2026-11-26 复发的"地图文字又透在底栏上"，换机器/换窗口尺寸才现。

    ``#route-canvas`` 一旦 ``isolation: isolate``，它内部写多大都封在容器里，
    外面只要压过容器本身，就是**结构性**保证，不再靠猜。
    """
    block = CSS.split("#route-canvas {", 1)[1].split("}", 1)[0]
    assert "isolation: isolate" in block
    assert re.search(r"z-index:\s*\d+", block), "容器要给个具体 z-index，不能 auto"


def test_sheet_is_its_own_compositing_layer():
    """底栏自己提升成合成层：和地图画布同处 GPU 队列时，层序偶尔被打乱。

    ``translateZ(0)`` 让它稳定在地图之上。副作用只有一点点显存，可接受。
    """
    block = CSS.split("#route-sheet {", 1)[1].split("}", 1)[0]
    assert "translateZ(0)" in block
    assert "isolation: isolate" in block


def test_sheet_is_solid_not_translucent():
    """底栏是不透明白。

    原来是 ``rgba(255,255,255,.96)``：配上层级问题，看上去就是"地图文字透视"。
    就算层级修好了，半透明底在花底图上也会脏字 —— 这条要求实心。
    """
    block = CSS.split("#route-sheet {", 1)[1].split("}", 1)[0]
    assert "background: #fff" in block
    assert "rgba(255, 255, 255" not in block


def test_sheet_stops_scroll_chaining():
    """滚到底/滚到顶时不要把滚动链丢给地图（否则又变成缩放地图）。"""
    block = CSS.split("#route-sheet {", 1)[1].split("}", 1)[0]
    assert "overscroll-behavior: contain" in block
    seg = CSS.split("#route-sheet .seg-list {", 1)[1].split("}", 1)[0]
    assert "overscroll-behavior: contain" in seg


# ----------------------------------------------------------------------
# 滚轮：底栏自己吃掉
# ----------------------------------------------------------------------


def test_sheet_eats_the_wheel():
    """悬在底栏上滚轮，只能是"滚列表"，不能是"放大底图"。

    底栏是浮在地图上的一块，事件一冒泡出去腾讯地图就当"在地图上滚"。
    这里在底栏自己身上截住；``seg-list`` 的内部滚动不受影响。
    """
    assert 'sheet.addEventListener("wheel", function (e) { e.stopPropagation(); }' in TABS
    assert "{ passive: true }" in TABS.split('sheet.addEventListener("wheel"', 1)[1][:120]


# ----------------------------------------------------------------------
# 可调高度：拖到哪儿停哪儿，靠近吸附点才归位
# ----------------------------------------------------------------------


def test_sheet_height_is_free_with_magnetic_snaps():
    """三档吸附之外要支持"任意高度"。

    原来松手一律吸到 peek/half/full，用户拖到一半的高度会被吃掉 ——
    反馈里的"可调高度"就是这一条。
    """
    assert "SNAP_PEEK = 96" in TABS
    assert "SNAP_MAGNET" in TABS
    assert 'sheet.dataset.snap = h <= SNAP_PEEK + 4 ? "peek" : "free"' in TABS


def test_top_handle_and_version_bar_are_drag_handles():
    """顶部把手 + 版本条当拖拽区；组头/摘要都在可滚动列表里，不能再当把手。"""
    assert 'sheet.querySelector(".grab")' in TABS
    assert 'sheet.querySelector(".ver-bar")' in TABS
    assert 'sheet.querySelector(".route-sum")' not in TABS
    assert "cursor: grab" in CSS.split("#route-sheet .ver-bar {", 1)[1].split("}", 1)[0]


def test_pointer_capture_goes_to_the_sheet():
    """捕获挂在 sheet 上，从把手拖到地图区域也不会被地图抢走指针。"""
    assert "sheet.setPointerCapture(e.pointerId)" in TABS
    assert 'document.addEventListener("pointermove", onMove, true)' in TABS


# ----------------------------------------------------------------------
# 拖拽粘手：地图只在地图上
# ----------------------------------------------------------------------


def test_map_never_keeps_following_the_mouse():
    """松手落在拖拽容器之外时，地图必须自己收手。

    腾讯地图只在容器里收 mouseup。松手落到底栏、窗口外、或者切走应用时，
    它仍认为手指按着 —— 之后每一次 mousemove 都在平移地图，也就是用户说的
    "我没按左键，地图跟着我动"。
    """
    assert "function bindUnstick" in RM
    assert 'map.on("dragend"' in RM
    assert "map.stopMoving()" in RM
    # 四个"松手"来源都要覆盖：指针抬起、取消、鼠标抬起、触摸结束
    assert '["pointerup", "pointercancel", "mouseup", "touchend"]' in RM
    # 收手要延后一拍，否则会抢在 map 自己的 handler 之前，把惯性也掐掉
    assert "setTimeout(unstick, 0)" in RM
    assert 'window.addEventListener("blur", later)' in RM


# ----------------------------------------------------------------------
# 聊天输入框
# ----------------------------------------------------------------------


def test_composer_can_be_dragged_taller():
    """输入框高度可拖，且拖出来的高度不会被 autoGrow 顶回去。

    ``max-height: 160px`` 那版写死上限：一段"从 X 到 Y 怎么走、要能画线"的要求
    写到六七行就开始内部滚动。改成按视口算上限 + 记住用户拖出来的下限。
    """
    assert 'id="composer-grab"' in HTML
    assert ".composer-grab {" in CSS
    assert "function bindComposerResize" in APP
    assert "bindComposerResize();" in APP
    # 下限来自用户拖拽（S.inputMin），上限来自视口
    assert "Math.max(h, S.inputMin || 0)" in APP
    assert "window.innerHeight * 0.45" in APP
    assert "max-height: 160px" not in CSS


def test_composer_height_survives_a_reload():
    """拖出来的高度记在 localStorage：刷新页面不该白拖一次。"""
    assert 'var KEY = "travel.composerH"' in APP
    assert "localStorage.setItem(KEY" in APP
    assert "localStorage.getItem(KEY" in APP
    # 双击把手 = 回到自动高度，给一条后悔的路
    assert 'grab.addEventListener("dblclick"' in APP


# ----------------------------------------------------------------------
# 层内顺序：地图标记（蓝点/序号/地名）不能画到抽屉卡片上
# ----------------------------------------------------------------------


def _block(sel: str) -> str:
    return CSS.split(sel + " {", 1)[1].split("}", 1)[0]


def _z(sel: str) -> int:
    m = re.search(r"z-index:\s*(\d+)", _block(sel))
    assert m, f"{sel} 必须给出具体 z-index，不能靠 DOM 顺序"
    return int(m.group(1))


def test_map_markers_stay_under_the_sheet():
    """拖动地图时蓝点、途经点、地名标签不能盖在底栏卡片上。

    2026-12-15 现场：抽屉与标记都在 ``#route-overlay``（自身 z-index:1200 建了
    层叠上下文）里。蓝点有 ``z-index: 6``、pin 有 ``z-index: 4``，而抽屉是
    ``auto`` —— 标记又是后 append 进 overlay 的，于是拖动地图时点直接画在
    白色卡片上（截图里那个悬在空卡片里的蓝点）。抽屉必须给出比 6 更大的值。
    """
    sheet_z = _z("#route-sheet")
    dot_z = _z(".me-dot")
    pin_z = _z(".route-pin")
    assert sheet_z > max(dot_z, pin_z), (
        f"抽屉 z-index={sheet_z} 压不过蓝点({dot_z})/标记({pin_z})，拖动地图时会透到卡片上"
    )


def test_overlay_chrome_keeps_its_order_inside_overlay():
    """overlay 内部的浮层顺序：标记 < 抽屉 < 状态条 < 工具条 < 选点层。"""
    assert _z(".route-pin") < _z("#route-sheet")
    assert _z("#route-sheet") < _z(".route-status")
    assert _z(".route-status") < _z("#route-overlay .route-bar")
    assert _z("#route-overlay .route-bar") < _z("#route-overlay .pick-layer")

# ----------------------------------------------------------------------
# 摘要行「查看全程」：一键回到全部路段同时显示、卡片无选中
# ----------------------------------------------------------------------


def test_summary_has_show_all_button_for_multi_segment():
    """「2 段」右边要有个按钮，作用等于聊天里那个查看路线的入口。

    点任一卡片后只聚焦这一段（另一段压淡），想回头同时看两段的时候，
    聊天区的「查看路线」不在眼前 —— 就地给一个。只有多段才画。
    段数前面是「起点 → 终点」全程标题；多方案时每组各有一份（见
    test_webapp_route_groups）。
    """
    assert "data-show-all" in TABS
    assert "查看全程" in TABS
    assert "group.length > 1" in TABS.split("var allBtn", 1)[1][:120]
    # 必须画在非空态的摘要行里、紧跟段数 <b> 之后
    ret = TABS.split("function groupHeadHtml", 1)[1].split("function segGroupTitle", 1)[0]
    row = ret.split('route-count"', 1)[1]
    assert "allBtn" in row.split("</b>", 1)[1].split("span", 1)[0]


def test_show_all_button_clears_cards_and_map_selection():
    """点了之后：卡片去 on、收起明细、步骤条清掉，地图回到"这一组全段同显"。"""
    block = TABS.split("function showAllSegs", 1)[1][:900]
    assert "setOpen(c, false)" in block
    assert 'classList.remove("on")' in block
    assert "clearStepMarks()" in block
    assert "RouteMap.showAll(key)" in block
    assert "applyGroupMarks(key)" in block, "这一组要成为选中方案组，别组卡片/线压淡"
    # 绑定挂在重绘后的按钮上
    assert '$("#route-overlay .seg-all")' in TABS
    assert 'addEventListener("click", showAllSegs)' in TABS
    # 地图侧：清 active、按组重画样式、框这一组
    assert "showAll: showAll" in RM
    map_block = RM.split("function showAll(planKey)", 1)[1][:500]
    assert "st.active = -1" in map_block
    assert "st.activePlan = planKey" in map_block
    assert "drawAll()" in map_block
    assert "fitAll()" in map_block


def test_summary_button_is_not_a_drag_handle():
    """摘要行整体是拖拽把手；按钮按下要是被当成拖拽，click 就没了。"""
    block = TABS.split('handle.addEventListener("pointerdown"', 1)[1][:500]
    assert 'e.target.closest("button")' in block


def test_show_all_button_has_styles():
    assert "#route-sheet .route-sum .seg-all" in CSS
    assert "#route-sheet .route-sum .seg-all:hover" in CSS



# ----------------------------------------------------------------------
# 来源页不递归触发自身（2026-12-15 浏览器实测：一次点击刷出 240+ 请求）
# ----------------------------------------------------------------------


def test_sources_tab_does_not_retrigger_itself():
    """renderSourcesTab -> showSources -> setTab("sources") -> renderTab 是死循环。"""
    show = TABS.split("async function showSources", 1)[1].split("function renderSourcesTab", 1)[0]
    assert 'if (S.tab !== "sources") setTab("sources")' in show
