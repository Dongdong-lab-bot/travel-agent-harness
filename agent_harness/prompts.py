"""旅游助手的 system prompt。

它决定了助手"像不像样"。核心约定与能力 A-4（工具只给事实、回答由模型组织）、
A-2（信息不足时追问）、A-11（异常不中断）一一对应。
"""

from __future__ import annotations

import re

from . import prompt_sections as rules

__all__ = ["VACATION_SYSTEM_PROMPT", "prompt_for_turn"]

_ORDER = ("CORE", "ATTRACTION", "PHOTOS", "TRANSPORT", "ITINERARY", "NEARBY", "HOTELS", "RESPONSE")
VACATION_SYSTEM_PROMPT = "".join(getattr(rules, k) for k in _ORDER)


def prompt_for_turn(text: str) -> str:
    """仅为明确的单项查询裁剪指令。短追问、复杂规划、未知意图保留全部能力。"""
    if not text or re.search(r"行程|安排|规划|旅游攻略|日游|怎么玩|预算|推荐景点|打卡|介绍|照片|配图|图片|长什么样|看看.*图", text):
        return VACATION_SYSTEM_PROMPT
    hotel = re.search(r"酒店|旅馆|民宿|宾馆|住宿|住宿费|青旅|住哪|房价|含早|客栈", text)
    poi = re.search(r"门票|开放时间|营业时间|几点开|几点关|闭馆|闭园|优惠政策|学生票|预约参观", text)
    if not (hotel or poi):
        return VACATION_SYSTEM_PROMPT
    include = {"CORE", "RESPONSE", "ATTRACTION", "TRANSPORT"}
    if hotel:
        include.update(("NEARBY", "HOTELS"))
    if re.search(r"怎么去|交通|路线|导航|地铁|打车|多远|位置|地图|怎么走|到达|在哪", text):
        include.add("ITINERARY")
    if re.search(r"附近|周边", text) and poi:
        include.update(("NEARBY", "PHOTOS", "ITINERARY"))
    return "".join(getattr(rules, k) for k in _ORDER if k in include)
