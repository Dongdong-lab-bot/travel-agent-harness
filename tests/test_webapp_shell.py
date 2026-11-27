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

