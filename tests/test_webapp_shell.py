"""应用外壳的守门用例：会话右键菜单、删除确认框。

跟 ``test_webapp_sheet.py`` 同一路数 —— **读源码断言**，不开浏览器。这里守的是
"DOM 有了、样式没跟上"这类只有真点上去才看得出来的问题：

2026-11-26 的现场：右键会话弹出菜单的代码已经写好（``app.js`` 的
``openConvMenu``），但 ``style.css`` 里没有 ``.ctx-menu`` —— 菜单是个
``position: static`` 的空 div，``display`` 也没控制，于是"点了没反应"。
同理 ``#confirm`` 没有遮罩样式，确认框会混在页面流里。

所以这组用例只问三件事：容器在不在、默认藏没藏、危险动作是不是红的。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = (ROOT / "webapp" / "app.js").read_text(encoding="utf-8")
TABS = (ROOT / "webapp" / "tabs.js").read_text(encoding="utf-8")
HTML = (ROOT / "webapp" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "webapp" / "style.css").read_text(encoding="utf-8")


def _rule(selector: str) -> str:
    """取一条 CSS 规则的内容（只用于单行/短块，够本文件用）。"""
    head, sep, tail = CSS.partition(selector + " {")
    assert sep, f"style.css 里找不到规则：{selector}"
    return tail.split("}", 1)[0]


# ----------------------------------------------------------------------
# 容器与默认态
# ----------------------------------------------------------------------


def test_shell_has_menu_and_confirm_containers():
    assert 'id="conv-menu"' in HTML, "右键菜单的落点丢了，openConvMenu 会静默 return"
    assert 'id="confirm"' in HTML, "确认框容器丢了，删除会变成「点了没反应」"


def test_ctx_menu_is_hidden_until_opened():
    """默认 display:none，`.on` 才出现。

    少了默认隐藏，页面一加载就会在左上角闪一个白框（菜单是 fixed + 0,0）。
    """
    assert re.search(r"display:\s*none", _rule(".ctx-menu"))
    assert re.search(r"display:\s*(block|flex)", _rule(".ctx-menu.on"))


def test_confirm_modal_is_hidden_until_opened():
    assert re.search(r"display:\s*none", _rule(".modal"))
    assert re.search(r"display:\s*flex", _rule(".modal.on"))


def test_modal_sits_above_the_menu():
    """确认框可能从菜单里弹出来，必须盖住菜单，否则红按钮被菜单压住点不到。"""
    menu_z = int(re.search(r"z-index:\s*(\d+)", _rule(".ctx-menu")).group(1))
    modal_z = int(re.search(r"z-index:\s*(\d+)", _rule(".modal")).group(1))
    assert modal_z > menu_z


# ----------------------------------------------------------------------
# 危险动作必须一眼看出来
# ----------------------------------------------------------------------


def test_delete_item_is_red():
    """「删除聊天」是红字，且 hover 有更浅的红底 —— 不靠图标、不靠位置。"""
    block = _rule(".ctx-menu .danger")
    assert "var(--danger)" in block
    assert "background" in _rule(".ctx-menu .danger:hover")


def test_confirm_button_is_red_and_solid():
    block = _rule(".modal-actions .danger-solid")
    assert "var(--danger)" in block
    assert "#fff" in block


# ----------------------------------------------------------------------
# 行为：右键绑定、硬删、不用 window.confirm
# ----------------------------------------------------------------------


def test_conv_item_binds_contextmenu_only_on_items():
    """只在会话项上拦右键，页面别处的右键（复制/检查元素）照常。"""
    assert "contextmenu" in APP
    assert "e.preventDefault()" in APP
    assert "openConvMenu(" in APP


def test_delete_uses_hard_delete():
    """UI 上的「删除聊天」必须带 `?hard=1`。

    后端默认是软删（只打 archived 标记），不带这个参数就会"删了还在"：
    URL 还能打开、列表刷新后偶尔又冒出来。
    """
    assert '?hard=1' in APP


def test_confirm_is_not_the_browser_native_dialog():
    """不用 ``window.confirm``：它挡不住误触（回车默认确定），也不能带会话名。"""
    assert "window.confirm(" not in APP
    assert "confirmDialog" in APP


# ----------------------------------------------------------------------
# 空态：六个 tab 说同一句话
# ----------------------------------------------------------------------

#: 空态的固定开头。**不是"还没有"**：用户要能一眼分清"这一条对话还没有"
#: 和"这条消息没有引用网页"—— 后者不是空会话，文案不能跟着统一。
EMPTY_PREFIX = "这一段对话还没有"

#: 允许不遵循统一句式的两条：它们是**数据边界**，不是空会话。
#: - 预算产物存在但分项为空（模型给了个空结构）
#: - 某条回答没有引用外部网页（会话里明明有别的来源）
NOT_CONVERSATION_EMPTY = {
    "预算结果里没有分项。",
    "这一条没有引用外部网页（可能是纯行程计算或本地估算）。",
}


def test_every_empty_tab_speaks_with_one_voice():
    """所有 ``empty(...)`` 都用「这一段对话还没有…」开头。

    以前是「还没有行程」「这次对话还没有配图」「还没有预算」各说各的 ——
    同一个空白状态三种人称，用户会以为是不同的东西。
    """
    msgs = re.findall(r'empty\("([^"]+)"', TABS)
    assert len(msgs) >= 5, "空态数量不对，检查是不是有 tab 忘了占位"
    for m in msgs:
        assert m.startswith(EMPTY_PREFIX) or m in NOT_CONVERSATION_EMPTY, m


def test_route_sheet_placeholder_matches_the_rest():
    """路线页的占位在抽屉里（不走 ``empty()``），但话必须一样。"""
    assert "这一段对话还没有路线" in TABS


def test_route_sheet_placeholder_is_gray_too():
    """抽屉里的占位也得是灰的。

    有条目时那个 ``<b>`` 是加粗摘要，没有条目时它只是占位 —— 不染灰的话，
    同一个"什么都没有"在抽屉里像标题、在面板里像提示，看着像两种状态。
    """
    assert 'class="is-empty"' in TABS
    block = _rule("#route-sheet.is-empty .route-sum b")
    assert "var(--muted)" in block



# ----------------------------------------------------------------------
# P4：气泡下的「查看路线」+ 版本切换
# ----------------------------------------------------------------------

CHAT_SRC = (ROOT / "webapp" / "chat.js").read_text(encoding="utf-8")


def _fn(src: str, name: str, stop: str) -> str:
    return src[src.index("function " + name): src.index(stop)]


def test_route_button_comes_from_the_versions_table():
    """入口挂在**消息**上，不挂在正文里。

    正文是模型写的：它漏写一句、换个说法，「查看路线」就没了。产物已经入库，
    按钮由版本表渲染，刷新页面也还在。
    """
    assert 'data-route="' in CHAT_SRC
    assert "routeVer[m.id]" in CHAT_SRC
    assert "路线已生成" in CHAT_SRC and "路线已更新" in CHAT_SRC


def test_orphan_running_message_is_not_rendered_as_spinner():
    """服务端遗留的 status="running" 孤儿不能一直转圈（2026-12-21 截图）。

    服务重启/线程起不来会在库里留下没有 run 的 running 占位：前端只有
    内存里确实在跑（S.running）且是当前那条时才画转圈卡片，其余按「中断」显示。
    """
    render = _fn(CHAT_SRC, "renderMessage", "  /** 产物里、但**正文没贴**的图。贴过的不能再补一遍。 */")
    assert "isLiveRunning(m)" in render
    live = _fn(CHAT_SRC, "isLiveRunning", "  function renderMessages()")
    assert "!S.running" in live and 'status !== "running"' in live
    bot = _fn(CHAT_SRC, "botHtml", "  function routeCtaHtml")
    assert 'm.status === "running"' in bot and "中断" in bot


def test_busy_reply_restores_the_draft():
    """409 忙 / 503 过载没被服务端接住时，把刚清空的输入框回填（发送时已清空）。"""
    send = _fn(CHAT_SRC, "send(text)", "  /** 本地占位 → 服务端消息")
    assert "e.status === 409 || e.status === 503" in send
    assert "restoreDraft(text)" in send
    draft = _fn(CHAT_SRC, "restoreDraft", "  async function send")
    assert "input.value = text" in draft and "input.value.trim()" in draft


def test_route_versions_are_loaded_before_rendering_messages():
    """``message_done`` 不会为历史消息回放，按钮只能静态渲染出来。

    所以打开会话时必须**先**拿到版本表再 ``renderMessages()``；反过来的话，
    第一次进会话、以及刷新页面之后，两个气泡下面都是空的。
    """
    open_inner = _fn(CHAT_SRC, "openInner", "  /** 服务器消息")
    assert open_inner.index("applyVersions") < open_inner.index("renderMessages()")
    # 打开会话只发一个聚合请求：不再在 openInner 里串旧的多段请求
    assert '"/opening"' in open_inner
    assert "/artifacts" not in open_inner


def test_opening_paints_photos_and_panel_from_the_same_bundle():
    """photos 产物以前被聊天区和右侧面板各拉一遍；现在共用同一个包。"""
    open_inner = _fn(CHAT_SRC, "openInner", "  /** 服务器消息")
    assert "applyPhotos(" in open_inner and "pack.artifacts" in open_inner
    assert "Tabs.load(convId, routeVers, pack.artifacts)" in open_inner

    load_fn = _fn(TABS, "load(", "    var list;")
    pf = load_fn.split("if (prefetched) {", 1)[1].split("    var versionsP", 1)[0]
    assert "loaded.photos = prefetched.photos || []" in pf
    assert "loaded.routes = prefetched.routes || []" in pf
    assert "renderTab()" in pf
    assert "api(" not in pf, "prefetched 分支不能再发请求"


def test_reply_done_refreshes_with_one_bundle_request():
    """回复结束后的刷新也不再分别 loadPhotos/loadRouteVer/Tabs.load 连发。"""
    done = _fn(CHAT_SRC, "onDone", "  // ------------------------------------------------------------ 轮询兜底")
    assert "refreshAfterRun(S.currentId)" in done
    assert "loadPhotos" not in done and "loadRouteVer" not in done
    assert "refreshTitle" not in done
    refresh = _fn(CHAT_SRC, "refreshAfterRun", "  /** 产物里、但**正文没贴**的图")
    assert '"/opening"' in refresh
    assert "applyPhotos" in refresh and "applyVersions" in refresh
    assert "Tabs.load(convId, vers, pack.artifacts)" in refresh


def test_clicking_route_button_pushes_the_panel_before_switching():
    """窄屏上面板是抽屉：先切版本、后面板才出来，等于往不可见的容器里渲染。"""
    bind = _fn(CHAT_SRC, "bindMessageEvents", "  function scrollBottom")
    assert bind.index("openPanel()") < bind.index("showVersion")


def test_switch_version_forces_a_redraw():
    """两版的分段可能一模一样（只换了顺序或细节），不能靠 dataKey 自然变化。"""
    show = _fn(TABS, "showVersion", "  function clearDots")
    assert 'lastRouteKey = ""' in show
    assert "loaded.routes = batch.routes" in show


def test_version_number_enters_the_datakey():
    """切版本时班次缓存、选中态都挂在 dataKey 上，不区分版本会画出混血图。"""
    layer = _fn(TABS, "renderRouteLayer", "  function routeOverlayHtml")
    assert '(viewMid || "latest")' in layer


def test_version_bar_only_when_there_are_several_versions():
    bar = _fn(TABS, "verBarHtml", "  /** 接驳那一段")
    assert "total < 2" in bar
    assert 'data-ver="-1"' in bar and 'data-ver="1"' in bar
    assert "版 / 共 " in bar


def test_dedup_uses_a_content_signature_not_endpoints_alone():
    """同起终点重新规划会得到不同的里程/耗时，那是另一块要画的东西。

    只按 ``mode|from|to`` 去重的话，"我说了改成地铁，图上却还是原来那条" ——
    重规划被当成重复静默吃掉了。真正该合并的只有内容逐字相同的重试。
    """
    segs = _fn(TABS, "routeSegments", "  function interleaveCityCross")
    assert "p.distance_meters" in segs.split("var sig =")[1].split(";")[0]
    assert 'seen[baseKey + "#" + sig]' in segs
    assert "seen[baseKey]" not in segs


def test_opening_a_conversation_goes_back_to_the_newest_version():
    """回看旧版只是临时视图。发一句新的再回来，停在旧版上会让人以为没生效。"""
    load_fn = _fn(TABS, "load(", "    var list;")
    assert 'viewMid = ""' in load_fn


def test_place_names_never_leak_raw_coordinates():
    """``plan_route`` 两端允许直接传 ``"22.48,113.91"``，产物里的 ``name``
    就原样是那串数字，而卡片直接显示 ``name``。

    2026-12-04 用户的原话是「下栏怎么显示数字了？这串数字是坐标吗？」
    —— 卡片上写着「22.482923,113.916454 → 蛇口价值工厂」。
    守两条：坐标认得出来、两个渲染点（卡片 / 地图标签）都必须走 ``placeName``。
    """
    assert "placeName: placeName" in APP, "app.js 没把它挂出去，tabs/route_map 拿不到"
    assert "COORD_RE" in APP and "地图选点" in APP

    card = _fn(TABS, "segCardHtml", "  /** 某一段**此刻**选中的方案号")
    assert "placeName(s.from)" in card and "placeName(s.to)" in card
    assert "s.from.name" not in card, "直接拼 name 会把经纬度摆到卡片上"

    segs = _fn(TABS, "routeSegments", "  function interleaveCityCross")
    assert 'placeName(p.from, "起点")' in segs
    assert 'placeName(p.to, "终点")' in segs


def test_route_cta_and_version_bar_have_styles():
    """DOM 有了、样式没跟上 = 点了看不见（2026-11-26 右键菜单的原样翻版）。"""
    assert "var(--brand)" in _rule(".route-cta button")
    assert "display: inline-flex" in _rule(".route-cta button")
    assert "place-items: center" in _rule("#route-sheet .ver-bar button")


def test_version_table_is_fetched_only_once_per_open():
    """打开一个会话只该请求一次版本表 —— 现在版本表随聚合包一起回来。

    ``chat.js`` 为了渲染气泡按钮必须先拿到版本表；以前 Tabs 再取一次的话，
    Network 里就是两条一模一样的 GET。现在 chat 把聚合包里的版本表交给
    ``Tabs.load(convId, 表, prefetched)``，Tabs 直接复用不再请求。
    """
    open_inner = _fn(CHAT_SRC, "openInner", "  /** 服务器消息")
    assert "Tabs.load(convId, routeVers, pack.artifacts)" in open_inner

    load_fn = _fn(TABS, "load(", "    var list;")
    assert "seed === undefined" in load_fn
    assert "routeVersions = seed || []" in load_fn
    assert "planVersions = prefetched.itinerary_versions || []" in load_fn


# ----------------------------------------------------------------------
# 行程版本：气泡下的「查看流程」+ 流程页版本条（与路线同一套机制）
# ----------------------------------------------------------------------


def test_plan_button_comes_from_the_versions_table():
    assert 'data-plan="' in CHAT_SRC
    assert "planVer[m.id]" in CHAT_SRC
    assert "行程已生成" in CHAT_SRC and "行程已更新" in CHAT_SRC
    assert "查看流程" in CHAT_SRC


def test_plan_versions_are_loaded_before_rendering_messages():
    open_inner = _fn(CHAT_SRC, "openInner", "  /** 服务器消息")
    assert open_inner.index("applyPlanVersions") < open_inner.index("renderMessages()")
    assert "pack.itinerary_versions" in open_inner
    refresh = _fn(CHAT_SRC, "refreshAfterRun", "  /** 产物里、但**正文没贴**的图")
    assert "applyPlanVersions" in refresh and "pack.itinerary_versions" in refresh


def test_clicking_plan_button_pushes_the_panel_before_switching():
    bind = _fn(CHAT_SRC, "bindMessageEvents", "  function scrollBottom")
    assert "data-plan" in bind
    assert bind.index("openPanel()") < bind.index("showPlanVersion")


def test_plan_version_bar_only_when_there_are_several_versions():
    bar = _fn(TABS, "planVerBarHtml", "  function renderFlow")
    assert "total < 2" in bar
    assert 'data-plan-ver="-1"' in bar and 'data-plan-ver="1"' in bar
    assert "版 / 共 " in bar
    flow = _fn(TABS, "renderFlow", "  function bindFlow")
    assert "planVerBarHtml()" in flow


def test_flow_version_bar_has_styles():
    assert "var(--brand)" in _rule(".flow-ver button:not(:disabled):hover")
    assert "place-items: center" in _rule(".flow-ver button")


def test_switch_plan_version_only_replaces_itinerary():
    """切行程版本只换 loaded.itinerary 并重绘流程页，不碰路线与其它产物。"""
    show = _fn(TABS, "showPlanVersion", "  function clearDots")
    assert "loaded.itinerary = art" in show
    assert 'setTab("flow")' in show
    assert "loaded.routes" not in show
    bind = _fn(TABS, "bindFlow", "  // ------------------------------------------------------------ 来源")
    assert "data-plan-ver" in bind
    assert "showPlanVersion" in bind


# ----------------------------------------------------------------------
# P5：方案 chip（卡片里放按钮，所以卡片必须是 div）
# ----------------------------------------------------------------------

def test_seg_card_is_a_div_so_buttons_can_nest():
    """``<button>`` 里放 ``<button>`` 是非法嵌套：浏览器会把内层丢出去，
    chip 点了没反应、或者把整张卡片触发一遍。"""
    assert '<div class="seg-card" role="button" tabindex="0" data-seg="' in TABS
    assert '<button type="button" class="seg-card"' not in TABS
    assert ".seg-card:focus-visible" in CSS, "换成 div 就没有原生键盘聚焦反馈了"


def test_option_chips_only_when_there_are_several():
    assert "opts.length < 2" in TABS
    assert 'data-opt="' in TABS and "方案" in TABS


def test_chip_click_does_not_bubble_into_the_card():
    """外层卡片的 click 是"选中这一段"。不拦住的话，点 chip 等于点了两下。"""
    bind = _fn(TABS, "bindRouteOverlay", "  function selectSeg")
    assert "ev.stopPropagation()" in bind
    assert "selectOption(i, v)" in bind


def test_chip_state_uses_aria_pressed():
    """选中态不能只靠颜色 —— 深色底、色弱、读屏都要能分辨。"""
    assert 'aria-pressed="' in TABS
    assert 'class="seg-opt' in TABS


# ----------------------------------------------------------------------
# P5：方案 chip（卡片里放按钮，所以卡片必须是 div）
# ----------------------------------------------------------------------

def test_seg_card_is_a_div_so_buttons_can_nest():
    """``<button>`` 里放 ``<button>`` 是非法嵌套：浏览器会把内层丢出去，
    chip 点了没反应、或者把整张卡片触发一遍。"""
    assert '<div class="seg-card" role="button" tabindex="0" data-seg="' in TABS
    assert '<button type="button" class="seg-card"' not in TABS
    assert ".seg-card:focus-visible" in CSS, "换成 div 就没有原生键盘聚焦反馈了"


def test_option_chips_only_when_there_are_several():
    assert "opts.length < 2" in TABS
    assert 'data-opt="' in TABS and "方案" in TABS


def test_chip_click_does_not_bubble_into_the_card():
    """外层卡片的 click 是"选中这一段"。不拦住的话，点 chip 等于点了两下。"""
    bind = _fn(TABS, "bindRouteOverlay", "  function selectSeg")
    assert "ev.stopPropagation()" in bind
    assert "selectOption(i, v)" in bind


def test_chip_state_uses_aria_pressed():
    """选中态不能只靠颜色 —— 深色底、色弱、读屏都要能分辨。"""
    assert 'aria-pressed="' in TABS
    assert 'class="seg-opt' in TABS


# ----------------------------------------------------------------------
# P6：底栏展开逐步骤明细
# ----------------------------------------------------------------------

def test_card_detail_is_folded_by_default():
    """明细默认折叠：抽屉只有 44% 屏高，一段公交七八步，全展开会把后面几段
    顶出可视区 —— 用户连"这趟一共几段"都看不到了。"""
    card = _fn(TABS, "segCardHtml", "  /** 逐步骤明细")
    assert 'class="seg-detail" hidden' in card
    assert '" aria-expanded="false">' in card


def test_only_expandable_cards_get_a_chevron():
    """没有步骤、也没有方案 chip 的段（驾车）不画箭头 —— 画了就是骗点。"""
    card = _fn(TABS, "segCardHtml", "  /** 逐步骤明细")
    assert "var expandable = !!(steps || opts);" in card
    assert "seg-chev" in card and 'aria-hidden="true"' in card


def test_steps_are_not_merged_like_the_colour_bar():
    """色条可以合并相邻同类，明细不行：合并掉就说不清在哪换乘。"""
    steps = _fn(TABS, "stepList", "  /** 一步怎么读")
    assert "legKind(x)" in steps, "明细与色条必须共用同一份判据"
    assert "last.kind" not in steps, "明细不能像 legChain 那样合并相邻同类"


def test_step_text_only_uses_fields_that_exist():
    """站数只在 >0 时写（缺字段写「0 站」比不写更误导）；
    没给线路名就退回「地铁/公交」，**不编线路**。"""
    text = _fn(TABS, "stepText", "  /** 公交段的文字按链子说清")
    assert "st.meters != null" in text
    assert "if (st.stops)" in text
    assert "LEG_CN[st.kind]" in text


def test_accordion_keeps_only_one_card_open():
    """同时只开一张；再点同一张收起，但**保持选中** —— 收起明细不该把地图上的
    高亮一起撤掉。"""
    tog = _fn(TABS, "toggleSeg", "  function setOpen")
    assert "setOpen(c, false)" in tog, "开新卡时要先收起其他卡，否则会同时展开多张"
    assert "selectSeg(i)" in tog
    assert '!target.classList.contains("open")' in tog


def test_card_events_are_delegated_to_the_list():
    """``applyTrip`` 在班次到货时会重写卡片内部 innerHTML；逐个节点绑定的话，
    重写一次点击就全失效（这正是 P6 加明细后会踩到的坑）。"""
    bind = _fn(TABS, "bindRouteOverlay", "  /** 点一张卡")
    assert 'list.addEventListener("click"' in bind
    assert '$$("#route-overlay .seg-card").forEach' not in bind


def test_step_swatch_uses_the_shared_palette():
    """色块与地图同源，不能另抄 hex —— 2026-11-26 的颜色事故就是抄出来的。"""
    html = _fn(TABS, "stepsHtml", "  /** 方案 chip")
    assert "legPalette()" in html
    assert "pal[st.kind]" in html


def test_step_list_does_not_open_a_second_scroller():
    """明细**不许**自己开滚动：整个抽屉只留 ``.seg-list`` 一个滚动面。

    2026-12-11 实测：明细当初有 ``max-height: 34vh; overflow-y: auto``，
    内容没超出时它不是可滚容器，滚轮压在它上面既不滚自己也不交给外层，
    于是展开一段明细后整块区域滚不动 —— 用户原话"想滚动看下面的路段，发现
    滚动不了"。把 ``overscroll-behavior`` 改成 ``auto`` 也没能接力
    （同页最小复现正常，说明是合成层把链掐断了），所以直接取消嵌套。
    """
    rule = _rule(".seg-steps")
    assert "overflow" not in rule, "明细不能再有自己的滚动条"
    assert "max-height" not in rule, "撑高由内容决定，滚由 .seg-list 负责"


def test_expanding_scrolls_the_card_into_view():
    """点最下面那张时，展开的内容会掉到抽屉可视区外 —— 等于没展开。

    用 ``nearest`` 只滚最近的可滚容器（.seg-list），不会把整页带跑。
    """
    tog = _fn(TABS, "toggleSeg", "  function setOpen")
    assert 'scrollIntoView({ block: "nearest" })' in tog


# ----------------------------------------------------------------------
# 切方案要把明细一起换掉（用户 2026-12-02 反馈）
#
# 在这之前 chip 只改地图高亮：线换到方案 2 了，下面还是方案 1 的换乘站
# （方案 2 在深大换 1 号线，明细却写着科苑换 2 号线）。三套方案的里程、
# 换乘次数、步数都不同，必须各占一栏。
# ----------------------------------------------------------------------

def test_each_option_carries_its_own_steps_and_legs():
    """``alternatives`` 里本来就有各自的 ``segments``，前端以前只取了里程和时长。

    方案 3 是观光巴士（3 步、0 次换乘），跟方案 1 的地铁完全不是一条线；
    不带上 steps，界面上就只能一直显示方案 1 的走法。
    """
    block = TABS.split("function optList(", 1)[1].split("function interleaveCityCross", 1)[0]
    assert "steps: stepList(segments)" in block
    assert "legs: legChain(segments)" in block
    assert "transfer: transfer || 0" in block


def test_one_step_column_per_option():
    """每套方案一栏：切换时只翻可见性，不用重算 DOM（也不会丢滚动位置）。"""
    block = TABS.split("function optsStepsHtml(", 1)[1].split("function stepsHtml(", 1)[0]
    assert "opts.map" in block
    assert "stepsHtml(o.steps, v)" in block
    assert "opts.length < 2" in block, "只有一套时别包一层无意义的 data-opt"


def test_other_columns_start_hidden():
    """除第一栏外全部 hidden —— 三套明细同时铺开会把抽屉顶满。"""
    block = TABS.split("function stepsHtml(", 1)[1].split("/** 方案 chip", 1)[0]
    assert 'opt === 0 ? "" : " hidden"' in block
    assert "data-opt=" in block


def test_switching_option_swaps_head_meta_and_steps():
    """段头（地铁/观光巴士）、里程换乘、明细，三处都得跟着换。

    只换其中一处就是自相矛盾：卡片写「8.8 km」、图上却是 6.4 km 那条。
    """
    block = TABS.split("function syncOption(", 1)[1].split("function selectSeg(", 1)[0]
    assert "optBySeg[i] = v;" in block
    assert "segModeHtml(view" in block
    assert "segMetaHtml(view" in block
    assert "cols[k].hidden" in block


def test_option_choice_is_not_overwritten_by_trip_arrival():
    """班次到货会重写 ``.seg-meta``。若按主方案重算，用户选好的方案 3 会

    在几秒后被写回方案 1 的里程 —— 卡片内部自相矛盾，且看不出是谁改的。
    """
    block = _fn(TABS, "applyTrip", "  function bindRouteOverlay")
    assert "segView(lastSegs[i] || {}, i)" in block


def test_option_choice_resets_with_the_batch():
    """换版本 / 换会话后旧下标可能越界，指向另一套方案。"""
    assert "optBySeg = {};" in TABS
    reset = _fn(TABS, "reset(convId)", "    loadSeq += 1;")
    assert "optBySeg = {};" in reset


# ----------------------------------------------------------------------
# 切方案要把明细一起换掉（用户 2026-12-02 反馈）
#
# 在这之前 chip 只改地图高亮：线换到方案 2 了，下面还是方案 1 的换乘站
# （方案 2 在深大换 1 号线，明细却写着科苑换 2 号线）。三套方案的里程、
# 换乘次数、步数都不同，必须各占一栏。
# ----------------------------------------------------------------------

def test_each_option_carries_its_own_steps_and_legs():
    """``alternatives`` 里本来就有各自的 ``segments``，前端以前只取了里程和时长。

    方案 3 是观光巴士（3 步、0 次换乘），跟方案 1 的地铁完全不是一条线；
    不带上 steps，界面上就只能一直显示方案 1 的走法。
    """
    block = TABS.split("function optList(", 1)[1].split("function interleaveCityCross", 1)[0]
    assert "steps: stepList(segments)" in block
    assert "legs: legChain(segments)" in block
    assert "transfer: transfer || 0" in block


def test_one_step_column_per_option():
    """每套方案一栏：切换时只翻可见性，不用重算 DOM（也不会丢滚动位置）。"""
    block = TABS.split("function optsStepsHtml(", 1)[1].split("function stepsHtml(", 1)[0]
    assert "opts.map" in block
    assert "stepsHtml(o.steps, v)" in block
    assert "opts.length < 2" in block, "只有一套时别包一层无意义的 data-opt"


def test_other_columns_start_hidden():
    """除第一栏外全部 hidden —— 三套明细同时铺开会把抽屉顶满。"""
    block = TABS.split("function stepsHtml(", 1)[1].split("/** 方案 chip", 1)[0]
    assert 'opt === 0 ? "" : " hidden"' in block
    assert "data-opt=" in block


def test_switching_option_swaps_head_meta_and_steps():
    """段头（地铁/观光巴士）、里程换乘、明细，三处都得跟着换。

    只换其中一处就是自相矛盾：卡片写「8.8 km」、图上却是 6.4 km 那条。
    """
    block = TABS.split("function syncOption(", 1)[1].split("function selectSeg(", 1)[0]
    assert "optBySeg[i] = v;" in block
    assert "segModeHtml(view" in block
    assert "segMetaHtml(view" in block
    assert "cols[k].hidden" in block


def test_option_choice_is_not_overwritten_by_trip_arrival():
    """班次到货会重写 ``.seg-meta``。若按主方案重算，用户选好的方案 3 会

    在几秒后被写回方案 1 的里程 —— 卡片内部自相矛盾，且看不出是谁改的。
    """
    block = _fn(TABS, "applyTrip", "  function bindRouteOverlay")
    assert "segView(lastSegs[i] || {}, i)" in block


def test_option_choice_resets_with_the_batch():
    """换版本 / 换会话后旧下标可能越界，指向另一套方案。"""
    assert "optBySeg = {};" in TABS
    reset = _fn(TABS, "reset(convId)", "    loadSeq += 1;")
    assert "optBySeg = {};" in reset


def test_summary_follows_the_selected_option():
    """抽屉摘要的「市内约 N km」也是各段之和，不重算就是卡片 6.4、摘要 8.8。"""
    block = TABS.split("function sumText(", 1)[1].split("function segCardHtml", 1)[0]
    assert "segView(s, i).km" in block
    sync = TABS.split("function syncOption(", 1)[1].split("function selectSeg(", 1)[0]
    assert "sumText(group)" in sync
    assert ".route-sum[data-gseg]" in sync


# ----------------------------------------------------------------------
# 老路线卡片的「重新规划」（P9 第二步）
#
# 守的是三件事：横幅只在"公交且没有产物几何"时出现、两种原因分开说、
# 按钮有自己的点击入口（否则会先触发卡片的展开/收起）。
# ----------------------------------------------------------------------


def test_replan_banner_only_for_transit_without_artifact_geometry():
    """有 ``geometryKey`` 的段一条提示都不该有 —— 那正是 P8 之后同源的情况。"""
    assert 'if (s.mode !== "transit" || s.geometryKey) return "";' in TABS


def test_replan_banner_tells_the_two_causes_apart():
    """``geomMissing``（这次没存下）与老产物（当时就没存）文案必须不同：
    前者重试可能好，后者只能重排。混成一句会让用户永远在问"为什么又没存"。"""
    assert "s.geomMissing" in TABS
    assert "这一版没能保存地图轨迹" in TABS
    assert "当时没有保存地图轨迹" in TABS
    assert "shortDate(s.artAt)" in TABS


def test_replan_button_does_not_toggle_the_card():
    """按钮在卡片内部，若不 stopPropagation 会连带展开/收起一次。"""
    assert 'ev.target.closest(".seg-replan-btn")' in TABS
    assert "replanSeg(Number(replanBtn.dataset.replan))" in TABS


def test_replan_calls_the_dedicated_endpoint_and_reloads():
    assert '/replan"' in TABS
    assert "origin: s.from.name" in TABS and "destination: s.to.name" in TABS
    # 城市未知时地名查不动（腾讯 status=348），要有坐标兜底
    assert "origin_point: q5(s.from.lat)" in TABS
    assert "return load(currentConv);" in TABS


def test_replan_banner_is_styled_and_not_red():
    """它是"这张图不是那天那份"，不是路线算错 —— 红色会让人以为结果错了。"""
    box = _rule(".seg-replan")
    assert "background" in box and "border" in box
    btn = _rule(".seg-replan-btn")
    assert "cursor: pointer" in btn


def test_route_segments_read_the_missing_marker_and_the_date():
    """前端要能分清"这次没存下"与"老产物" —— 判据就是这两个字段。"""
    assert "geomMissing: p.geometry_missing === true" in TABS
    assert "artAt: Number(art.created_at) || 0" in TABS


# ----------------------------------------------------------------------
# 点击即时反馈（2026-12-15）
# ----------------------------------------------------------------------


def test_open_paints_placeholder_before_awaiting_the_bundle():
    """点击会话到接口返回之间，旧面板不能还挂在那儿。

    顺序必须是：先 reset 面板 + 放加载动图 → 再 await /opening。反过来（等数据
    回来才清屏）在 400ms RTT 线路上就是"点了没反应"。
    """
    open_inner = _fn(CHAT_SRC, "openInner", "  /** 服务器消息")
    fetch_at = open_inner.index('api("/conversations/" + id + "/opening", { timeout:')
    reset_at = open_inner.index("Tabs.reset(id)")
    loading_at = open_inner.index('loadingHtml("正在加载聊天内容")')
    assert reset_at < fetch_at and loading_at < fetch_at
    # 早期清理后，数据到达时不再 reset 一次（那会把刚渲染的占位/面板状态清掉）
    assert open_inner.count("Tabs.reset(") == 1
    # 标题先用侧栏里已知的，不必等接口
    assert "earlyTitle" in open_inner
    # 面板也有加载动图提示，不会一闪"还没有行程"
    assert 'loadingHtml("正在加载内容", true)' in open_inner


def test_late_open_response_cannot_overwrite_the_newer_conversation():
    open_inner = _fn(CHAT_SRC, "openInner", "  /** 服务器消息")
    assert open_inner.count("S.currentId !== id") >= 1


def test_loading_mascot_is_a_looping_webp_with_static_fallback():
    """加载内容时显示循环小游动图（点击会话、右侧面板等待），减弱动效换静态图。"""
    from PIL import Image

    webp = ROOT / "webapp" / "assets" / "illustrations" / "xiaoyou-loading.webp"
    png = ROOT / "webapp" / "assets" / "illustrations" / "xiaoyou-loading.png"
    assert webp.is_file() and png.is_file()
    with Image.open(webp) as im:
        assert getattr(im, "n_frames", 1) >= 24
        assert im.info.get("loop") == 0
        im.seek(1)
        im.load()
        assert im.info.get("duration", 0) > 0
    with Image.open(png) as im:
        assert im.size == (240, 240)

    # 统一由一个 helper 输出：动图 + 减弱动效静态图 + 角色/播报语义
    assert "function loadingHtml(" in APP and "loadingHtml: loadingHtml" in APP
    assert 'source media="(prefers-reduced-motion: reduce)"' in APP
    assert "/assets/illustrations/xiaoyou-loading.webp" in APP
    assert "/assets/illustrations/xiaoyou-loading.png" in APP
    assert 'role="status" aria-live="polite"' in APP
    assert "正在加载聊天内容" in CHAT_SRC
    assert "function openingSkeleton" not in CHAT_SRC
    assert 'loadingHtml("正在加载内容", true)' in CHAT_SRC
    assert 'loadingHtml("正在加载地图数据", true)' in TABS
    assert 'loadingHtml("正在加载来源", true)' in TABS
    assert 'loadingHtml("正在加载" + label, true)' in TABS

    # 首屏就把动图收进缓存，点会话时不用现等一张 200KB 的图
    assert "xiaoyou-loading.webp" in HTML and 'rel="preload"' in HTML

    # 样式：聊天区大、面板小；旧骨架样式已移除
    assert ".xy-loading {" in CSS and ".xy-loading-img {" in CSS
    assert ".xy-loading.sm" in CSS and ".xy-loading.sm .xy-loading-img" in CSS
    assert ".open-skeleton" not in CSS


def test_stay_tab_table_versions_and_map_focus_are_wired():
    """住宿选项卡：路线与图片之间、表格两阶段/餐食列/版本条/地址跳地图/气泡按钮。"""
    html = (ROOT / "webapp" / "index.html").read_text(encoding="utf-8")
    route_at = html.index('data-tab="route"')
    stays_at = html.index('data-tab="stays"')
    photos_at = html.index('data-tab="photos"')
    assert route_at < stays_at < photos_at
    assert ">住宿</button>" in html

    assert '"flow", "route", "stays", "photos"' in TABS
    assert "function renderStays()" in TABS and "function bindStays()" in TABS
    assert "附近酒店" in TABS and "用户住宿要求" in TABS
    assert "是否提供" in TABS and "不确定" in TABS and "参考价" in TABS
    assert "未找到" in TABS
    assert "价格可能与实际到店询问价格不同" in TABS
    assert 'data-stay-idx="' in TABS and "focusStayOnMap" in TABS
    assert "RouteMap.focusPoint" in TABS and "stayFocus" in TABS
    assert "stayVerBarHtml" in TABS and "showStayVersion" in TABS
    assert "stay_versions" in TABS and "loaded.lodgings" in TABS

    assert "查看住宿" in CHAT_SRC and 'data-stay="' in CHAT_SRC
    assert "applyStayVersions" in CHAT_SRC and "showStayVersion" in CHAT_SRC

    css = (ROOT / "webapp" / "style.css").read_text(encoding="utf-8")
    assert ".stay-card" in css and ".stay-table" in css and ".stay-foot" in css


def test_composer_placeholders_rotate_as_xiaoyou_hints():
    """输入框灰字是 7 条“小游”轮播：初始第一条，每发出一句消息就换下一条。"""
    hints = [
        "小游已就绪",
        "不知道从哪问起？让小游帮你出个主意",
        "有什么能帮到你，随时告诉小游",
        "查景点、排路线、算预算，问小游就行",
        "想去哪些地方玩？小游帮你安排",
        "想去哪儿、玩几天、和谁一起？说给小游听",
        "还想去哪？告诉小游",
    ]
    assert HTML.count('placeholder="小游已就绪"') == 2  # 首页 + 对话页
    assert "这个湖多给几个角度" not in HTML

    block = re.search(r"var COMPOSER_HINTS = \[(.*?)\];", APP, re.S)
    assert block is not None
    assert re.findall(r'"([^"]+)"', block.group(1)) == hints
    assert len(hints) == 7
    assert "周末想去哪儿" not in APP

    # 两处输入框共用游标；每次真的发出去就推进，7 条轮完回到第一条
    assert '"#hero-input", "#chat-input"' in APP
    assert "composerHintIdx = (composerHintIdx + 1) % COMPOSER_HINTS.length" in APP
    assert "paintComposerHint();\n    bindAuth();" in APP
    assert "nextComposerHint: nextComposerHint" in APP

    send = _fn(CHAT_SRC, "send", "  /** 本地占位")
    assert "window.App.nextComposerHint();" in send
    # 空文本 / 还在回复中直接被挡下的，不能白白换掉一条
    assert send.index("if (!text || !S.currentId) return;") < send.index("nextComposerHint")
    assert send.index("if (S.running)") < send.index("nextComposerHint")


def test_running_copy_carries_xiaoyou_voice():
    """小游运行中提示：工具进行中用趣味口吻，主行是完整句子不再拼“正在”。"""
    chat = (ROOT / "webapp" / "chat.js").read_text(encoding="utf-8")
    assert "TOOL_ACTIVITY" in chat and "function activityText" in chat
    assert '"小游正在努力翻资料"' in chat          # 查找资料
    assert '"小游正在努力翻图片"' in chat          # 找图片
    assert '"小游正在帮你规划路线"' in chat        # 规划路线
    assert '"小游正在帮你核对住宿报价"' in chat
    assert "小游正在想想怎么帮你" in chat and "小游正在整理答案" in chat
    assert "小游正在理解你的问题" in chat
    assert "小游思考中" in chat and "小游回复中" in chat
    # 进行中的主行已经是完整句子，不能再在前面拼“正在”
    assert '正在\' + esc(currentActivity())' not in chat
    assert '正在" + esc(currentActivity())' not in chat
    assert "activityText(s.name)" in chat


def test_offline_states_use_cartoon_illustrations_not_error_popups():
    """弱网：聊天加载超时显示「连不上小游」插画；地图不可用去掉深色弹窗改插画。"""
    app_js = (ROOT / "webapp" / "app.js").read_text(encoding="utf-8")
    chat = (ROOT / "webapp" / "chat.js").read_text(encoding="utf-8")
    rm = (ROOT / "webapp" / "route_map.js").read_text(encoding="utf-8")
    tabs = (ROOT / "webapp" / "tabs.js").read_text(encoding="utf-8")
    css = (ROOT / "webapp" / "style.css").read_text(encoding="utf-8")

    # 两张无背景插画已在仓库里（/assets/illustrations/...）
    assert (ROOT / "webapp" / "assets" / "illustrations" / "xiaoyou-offline.png").is_file()
    assert (ROOT / "webapp" / "assets" / "illustrations" / "map-unavailable.png").is_file()

    # api 支持超时；打开会话带超时，断网/超时不出 toast 踢回首页
    assert "AbortController" in app_js and 'te.code = "timeout"' in app_js
    assert 'timeout: 12000' in chat
    assert ".showChatOffline" not in chat and "function showChatOffline" in chat
    assert "showChatOffline(id)" in chat
    assert "/assets/illustrations/xiaoyou-offline.png" in chat
    assert "连不上小游" in chat
    assert "网络好像不太稳定" in chat
    assert "重新连接" in chat and "chat-offline-retry" in chat
    # 「重新连接」要真的重发请求：打开失败后必须撤掉 pendingOpen 登记，
    # 否则 open(id) 会被"同一会话正在打开"的去重逻辑挡回那个已失败的旧 promise。
    assert "if (pendingOpen === entry) pendingOpen = null;" in chat
    assert "openInner(id, failed)" in chat
    assert ".chat-offline-img" in css

    # 地图不可用统一走 offline 级别，不再在状态条显示深色错误弹窗
    assert 'offline: 4' in rm
    assert 'emit("offline"' in rm
    assert '"offline"' in tabs and "mapOfflineHtml" in tabs
    assert "/assets/illustrations/map-unavailable.png" in tabs
    assert "地图暂时用不了" in tabs and "地图额度已用完" in tabs
    block = tabs.split("function routeStatus", 1)[1][:900]
    assert 'st.level === "offline"' in block
    assert "offline.hidden = false" in block
    assert "el.hidden = true" in block
    assert ".map-offline-img" in css


def test_brand_returns_home_and_home_hides_the_chat_list():
    """左上角「旅小游」回到首页；首页已带「最近的对话」，不再留左侧聊天列表。"""
    brand = HTML.split('<div class="brand">', 1)[1].split("</div>", 1)[0]
    assert '<a class="brand-home" href="/"' in brand
    assert 'title="回到首页"' in brand and "旅小游" in brand
    # 站内链接统一由 app.js 的路由接住（点 logo 不整页刷新、不丢状态）
    assert 'closest("a[href^=\'/\']")' in APP and "go(href)" in APP
    # 路由切到首页时在 body 打标记；首页样式把左侧列表和分隔条都收起来
    assert 'classList.toggle("home-view", name === "home")' in APP
    assert "body.home-view #app { --sb-w: 0px; --gut-l: 0px; }" in CSS
    assert "body.home-view #sidebar, body.home-view #gutter-left { display: none; }" in CSS
    assert ".brand-home" in CSS and ".brand-home:hover .brand-name" in CSS


def test_loading_mascot_fades_in_only_after_a_short_delay():
    """加载很快时动图不能闪一下：占位先放好，但延迟约 0.35s 才淡入。"""
    rule = _rule(".xy-loading")
    assert "opacity: 0" in rule
    assert "animation: xy-loading-in" in rule
    assert ".35s" in rule and "forwards" in rule
    assert "@keyframes xy-loading-in" in CSS


def test_new_content_dots_clear_when_tab_or_view_button_is_clicked():
    """红点：出现新方案时亮，点选项卡或气泡下「查看…」按钮（都会走 setTab）后立刻消失；
    打开会话时把已有产物记为已读，旧内容不再亮红点。"""
    set_tab = _fn(TABS, "setTab(", "  /** 手动切到「路线」")
    assert "markTabSeen(name)" in set_tab
    dots = _fn(TABS, "clearDots(", "  // ------------------------------------------------------------ 渲染入口")
    assert "function markTabSeen(" in dots and "removeDot(tab)" in dots
    assert "function seedDotsSeen(" in dots and "tabSeenSig[tab]" in dots
    assert "tabContentSig" in dots
    assert 'S.tab !== "route"' in dots and "newestRoute !== routeSeenId" in dots
    assert "sig !== tabSeenSig[tab]" in dots
    load_fn = _fn(TABS, "load(", "    var list;")
    assert "seedDotsSeen()" in load_fn
    reset_fn = _fn(TABS, "reset(", "  /**\n   * ``seed``")
    assert "tabSeenSig = {}" in reset_fn and "dotsSeeded = false" in reset_fn
