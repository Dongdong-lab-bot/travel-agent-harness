"""从用户的话里抽"明确的偏好句"（契约第 9 节「记忆抽取」）。

**为什么是规则而不是每轮调模型**：契约里已经否掉了"每轮异步抽取" —— 成本高、
结果不稳定、错了很难查。这里只认几种句式（我习惯/我喜欢/我不吃/我对…过敏/
我带爸妈…），抽不到就什么都不记。宁可少记，不要记错。

抽出来的一律 ``source=inferred``：``/me`` 里标"我猜的"，用户看一眼能删；
而 ``confidence=0.85`` 刚好过 0.8 的注入门槛（persona.build_block 的判据）。
"""

from __future__ import annotations

import re
from typing import Any

from app import store

__all__ = ["CONFIDENCE", "MAX_PER_MESSAGE", "extract", "remember_from_turn"]

#: 过 0.8 才参与推荐/注入，见 app/persona.py。
CONFIDENCE = 0.85

#: 一句话里最多记两条。再多说明这句更像聊天，不像偏好。
MAX_PER_MESSAGE = 2

#: 值太长就不是偏好了（多半是整段叙述），丢掉。
_MAX_VALUE = 30

_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"我对([^，。；！？\s]{1,12}?)过敏"), "过敏"),
    (re.compile(r"我不(?:吃|能接受)([^，。；！？\s]{1,12})"), "忌口"),
    (re.compile(r"我(?:不太)?喜欢([^，。；！？\s]{1,14})"), "偏好"),
    (re.compile(r"我(?:习惯|通常|一般会)([^，。；！？\s]{1,14})"), "习惯"),
    (re.compile(r"我带(爸妈|父母|老人|小孩|孩子|宝宝)(?:一起|出行|去|旅游)?"), "同行人"),
]

#: 各规则里 ``{1,N}`` 的上限。抽到的值正好等于上限，说明后面还有字没抽完
#: （"我喜欢很很很很…"），那是半截话，不能记。
_CAPS = {"过敏": 12, "忌口": 12, "偏好": 14, "习惯": 14}

#: 这些词出现在"喜欢的对象"里说明句子没说完，抽出来会是半截话。
_JUNK = ("什么", "怎么", "哪", "吗", "呢", "吧", "的话")


def _clean(value: str) -> str:
    value = value.strip(" ，。；！？、")
    return value


def extract(text: str) -> list[tuple[str, str]]:
    """返回 ``[(key, value), ...]``，保序去重，最多 ``MAX_PER_MESSAGE`` 条。"""
    if not text:
        return []
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for pattern, key in _RULES:
        cap = _CAPS.get(key, 0)
        for match in pattern.finditer(text):
            value = _clean(match.group(1))
            if not value or len(value) > _MAX_VALUE:
                continue
            if cap and len(value) >= cap:
                continue  # 顶到正则上限 = 被截断
            if any(junk in value for junk in _JUNK):
                continue
            token = key + "=" + value
            if token in seen:
                continue
            seen.add(token)
            found.append((key, value))
            if len(found) >= MAX_PER_MESSAGE:
                return found
    return found


def remember_from_turn(user_id: str, text: str) -> list[dict[str, Any]]:
    """跑完一轮后调用：把抽到的偏好写进 memories。

    已存在同样的 (key, value) 就不重复写 —— 同一句偏好说五次不该变成五条，
    否则 ``/me`` 会变成垃圾场，注入段也会被它挤满。
    """
    picked = extract(text)
    if not picked:
        return []

    try:
        existing = {
            (str(m.get("key")), str(m.get("value")))
            for m in store.list_memories(user_id, limit=200)
        }
    except Exception:  # noqa: BLE001
        existing = set()

    added: list[dict[str, Any]] = []
    for key, value in picked:
        if (key, value) in existing:
            continue
        try:
            added.append(
                store.add_memory(
                    user_id, key, value, source="inferred", confidence=CONFIDENCE
                )
            )
        except Exception:  # noqa: BLE001 —— 记不住偏好不能影响回答
            continue
    return added
