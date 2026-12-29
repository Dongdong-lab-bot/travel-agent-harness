"""用户画像 / 记忆 → system prompt 的注入段（契约第 9 节）。

**为什么单独一层**：画像在 ``profiles`` 表、记忆在 ``memories`` 表，而模型只认
一段文字。把拼装逻辑放在这里，规则（只到区/街道、推断项要标注、最多 15 条）
就只有一个地方可改；散在 ``runs.py`` 里，下次调顺序就得翻两处。

**为什么不缓存**：契约 9 明确要求"删掉的记忆下一轮立即失效"。缓存成
``persona`` 对象等于给"删了还在用"埋雷 —— 每轮重拼一次，成本是两条 SQL。
"""

from __future__ import annotations

from typing import Any, Iterable

from app import store

__all__ = ["MAX_MEMORIES", "build_block", "for_user"]

#: 最多带多少条记忆。再多会挤占工具定义与历史消息的预算，收益也趋近于零。
MAX_MEMORIES = 15

_FIELD_LABEL = {
    "home_city": "常住城市",
    "home_place": "常住地址",
    "home_kind": "常住地址性质",
    "wake_habit": "作息",
    "transport_pref": "交通偏好",
    "budget_level": "预算档位",
    "diet": "饮食",
}

_VALUE_LABEL = {
    "home": "家（用户说「回家」就是回这里）",
    "school": "学校（用户说「回学校」就是回这里）",
    "work": "公司 / 单位",
    "other": "其他",
    "early": "早起型（上午安排更容易成行）",
    "normal": "正常作息",
    "late": "夜猫子（别把行程排太早）",
    "transit": "偏好公共交通",
    "walk": "愿意多走路",
    "drive": "偏好自驾",
    "mixed": "交通方式灵活",
    "economy": "经济档",
    "comfort": "舒适档",
    "luxury": "品质档",
}

_HEADER = "## 关于这位用户（长期有效，跨对话共享）"

_FOOTER = (
    "这些信息直接用，**不要**再问一遍（也不要念给用户听）。"
    "如果这一轮用户说了不一样的情况，以这一轮为准，并在回答里自然地带过。"
    "标了「我猜的」的条目**不能当成事实**讲给用户，只能帮你选默认值。"
)


def _clean(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def build_block(
    profile: dict[str, Any] | None,
    memories: Iterable[dict[str, Any]] | None = None,
) -> str:
    """拼出注入段；没有任何可用信息时返回空串（调用方据此跳过）。

    只收 ``source == "user"`` 或 ``confidence >= 0.8`` 的记忆 —— 契约 9 的
    "宁可少记，不要记错"：低置信度推断拿来当事实，推荐会跑偏。
    """
    lines: list[str] = []

    profile = profile or {}
    for key, label in _FIELD_LABEL.items():
        raw = _clean(profile.get(key))
        if not raw:
            continue
        if key in ("home_city", "home_place") and len(raw) > 20:
            continue  # 门牌级别的东西不往提示词里放
        lines.append(f"- {label}：{_VALUE_LABEL.get(raw, raw)}")

    # 最近一次「更新当前位置」自动存下的定位（/me 的「当前位置」也是它）。
    # 加“上次定位”是提醒模型：这是用户上一次发消息时定的，未必是现在；
    # 用户这一轮说了别处、或消息自带新的附带位置时，以当轮为准。
    current = _clean(profile.get("current_place"))
    if current:
        lines.append(
            f"- 上次定位的当前位置：{current[:60]}"
            "（用户说自己在别处或位置已变化时，以当轮说的为准）"
        )

    companions = profile.get("companions")
    if isinstance(companions, dict):
        parts = [f"{k} {v}" for k, v in companions.items() if _clean(v)]
        if parts:
            lines.append("- 同行人：" + "、".join(parts))

    kept = 0
    for item in memories or ():
        if kept >= MAX_MEMORIES:
            break
        key = _clean(item.get("key"))
        value = _clean(item.get("value"))
        if not key or not value:
            continue
        source = _clean(item.get("source"))
        confidence = item.get("confidence")
        if source != "user":
            if confidence is None or float(confidence) < 0.8:
                continue
            lines.append(f"- {key}：{value}（我猜的，未确认）")
            kept += 1
            continue
        lines.append(f"- {key}：{value}")
        kept += 1

    if not lines:
        return ""
    return "\n".join([_HEADER, *lines, "", _FOOTER])


def for_user(user_id: str) -> str:
    """按 user_id 现读现拼。任何一边读失败都当"没有信息"，不能挡住对话。"""
    try:
        profile = store.get_profile(user_id)
    except Exception:  # noqa: BLE001
        profile = {}
    try:
        memories = store.list_memories(user_id, limit=MAX_MEMORIES)
    except Exception:  # noqa: BLE001
        memories = []
    return build_block(profile, memories)
