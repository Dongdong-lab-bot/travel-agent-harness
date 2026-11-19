"""首页数据：城市、推荐、模板（契约 4.5）。

**为什么推荐是"编辑种子 + 缓存"而不是现查**：首页要在 300ms 内出字。真去调
``poi_info`` 每张卡 2~4 秒、三个城市就十秒开外，等于让首页等外部站点。契约
4.5 允许取图但**必须缓存、且失败不阻塞**，文字版更该这样。种子是"往哪儿去"
的编辑意见，不是实时数据，所以不存在"过期报价"的问题。

**缓存要可观测**：``stats()`` 把命中/未命中报给 ``/api/home``，命中率低就说明
键设计有问题（比如把 user_id 拼进了本该跨用户共享的 city 键）。
"""

from __future__ import annotations

import threading
import time
from typing import Any

__all__ = [
    "TTL_SECONDS",
    "build_payload",
    "cached_payload",
    "stats",
    "greeting",
]

#: 组装好的首页 JSON 缓存多久。城市推荐一天之内不会变，10 分钟足够挡住
#: "刷新首页"这种高频重复，又不会让编辑改动迟迟不生效。
TTL_SECONDS = 600

#: 编辑推荐种子：城市 → 3 个"值得先去"的点。
#: 只放稳定地标，不放需要实时核对的开放时间/票价 —— 那是对话里查的。
_SEED: dict[str, list[dict[str, str]]] = {
    "深圳": [
        {"name": "深圳湾公园", "reason": "沿海骑行 15 公里，日落最好", "points": "免费·海边·骑行"},
        {"name": "莲花山公园", "reason": "山顶看福田 CBD 天际线，全程不累", "points": "免费·登高·1.5 小时"},
        {"name": "海上世界", "reason": "晚上音乐喷泉 + 吃饭一站解决", "points": "夜景·餐饮·地铁直达"},
    ],
    "杭州": [
        {"name": "西湖", "reason": "断桥到苏堤走一段就够，不必绕湖", "points": "免费·步行·半天"},
        {"name": "灵隐寺", "reason": "飞来峰与寺分开买票，早去人少", "points": "需门票·古建·上午"},
        {"name": "西溪湿地", "reason": "坐摇橹船比走路省力，适合带老人", "points": "需门票·游船·半天"},
    ],
    "成都": [
        {"name": "宽窄巷子", "reason": "早上去清净，中午人挤人", "points": "免费·小吃·1 小时"},
        {"name": "成都大熊猫繁育研究基地", "reason": "开园就进，十点后熊猫就睡了", "points": "需门票·亲子·半天"},
        {"name": "人民公园", "reason": "鹤鸣茶社喝盖碗茶，节奏慢下来", "points": "免费·茶馆·2 小时"},
    ],
    "北京": [
        {"name": "故宫博物院", "reason": "必须提前预约，中轴线走完要 4 小时", "points": "需预约·必去·半天"},
        {"name": "景山公园", "reason": "出故宫北门就能上，俯瞰整座紫禁城", "points": "需门票·登高·1 小时"},
        {"name": "颐和园", "reason": "从北宫门进少爬坡，昆明湖边慢走", "points": "需门票·湖景·半天"},
    ],
    "上海": [
        {"name": "外滩", "reason": "日落后半小时灯光最好，人也是最多", "points": "免费·夜景·1 小时"},
        {"name": "武康路", "reason": "梧桐树下压马路，咖啡馆密度高", "points": "免费·citywalk·2 小时"},
        {"name": "豫园", "reason": "园林与城隍庙小吃可以一起逛", "points": "需门票·古建·半天"},
    ],
    "广州": [
        {"name": "陈家祠", "reason": "砖雕木雕看细节，一小时能看完", "points": "需门票·古建·1 小时"},
        {"name": "沙面岛", "reason": "欧式建筑群，树荫多适合慢慢走", "points": "免费·拍照·1.5 小时"},
        {"name": "广州塔", "reason": "珠江夜游比登塔更值，视角也更全", "points": "需门票·夜景·2 小时"},
    ],
}

_DEFAULT_CITY = "深圳"

_lock = threading.Lock()
_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_hits = 0
_misses = 0


def greeting(now: float | None = None) -> str:
    """按小时给一句招呼。放后端是为了和前端 ``greeting()`` 用同一套话术。"""
    hour = time.localtime(now)[3] if now is not None else time.localtime()[3]
    if hour < 6:
        return "夜深啦，还想出去走走？"
    if hour < 11:
        return "早上好呀，今天想去哪儿玩？"
    if hour < 14:
        return "中午好，想去哪儿逛逛？"
    if hour < 18:
        return "下午好呀，安排一场小旅行？"
    return "晚上好，来计划下一次出发吧"


def _templates(city: str) -> list[dict[str, Any]]:
    """模板 = 一句可以直接发出去的话。前端点击就是 ``Chat.send(prompt)``。"""
    return [
        {
            "title": f"{city}一日游",
            "city": city,
            "days": 1,
            "prompt": f"{city}一日游怎么安排？我一个人，走轻松一点。",
        },
        {
            "title": f"{city}两日经典",
            "city": city,
            "days": 2,
            "prompt": f"帮我排一个{city}两天的行程，两个人，预算大概多少。",
        },
        {
            "title": f"{city}三日慢游",
            "city": city,
            "days": 3,
            "prompt": f"带爸妈去{city}三天，走慢一点，每天别超过两个点。",
        },
    ]


def build_payload(
    *,
    city: str | None = None,
    home_city: str | None = None,
    nickname: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """纯函数：给定城市与画像拼首页 JSON。查不到种子的城市给通用模板，
    而不是空着 —— 用户看到"这里什么都没有"比看到保守的模板更糟。"""
    resolved = (city or home_city or _DEFAULT_CITY).strip() or _DEFAULT_CITY
    spots = _SEED.get(resolved)
    source = "seed"
    if spots is None:
        # 未知城市：退回默认城市的推荐，但明确标注不是本地的
        spots = []
        source = "fallback"

    recommendations = [
        {
            "name": item["name"],
            "region": resolved,
            "reason": item["reason"],
            "points": item["points"],
            "photo": "",
        }
        for item in spots
    ]

    hello = greeting(now)
    return {
        "city": resolved,
        "greeting": hello,
        "subtitle": (
            f"{nickname}，想去哪儿？说一句就行，我来查资料、排路线、算预算。"
            if nickname
            else "说一句就行，我来查资料、排路线、算预算。"
        ),
        "recommendations": recommendations,
        "recommendation_source": source,
        "templates": _templates(resolved),
    }


def cached_payload(key: str, builder, *, ttl: int = TTL_SECONDS) -> dict[str, Any]:
    """带 TTL 的进程内缓存。``key`` 里**不要**放 user_id 以外的易变字段，
    否则命中率会掉到 0（城市已经足够区分）。"""
    global _hits, _misses
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl:
            _hits += 1
            return hit[1]
        _misses += 1

    value = builder()
    with _lock:
        _cache[key] = (now, value)
    return value


def stats() -> dict[str, Any]:
    with _lock:
        total = _hits + _misses
        return {
            "ttl_seconds": TTL_SECONDS,
            "hit": _hits,
            "miss": _misses,
            "hit_rate": round(_hits / total, 3) if total else 0.0,
            "entries": len(_cache),
        }


def reset_cache() -> None:
    """测试用：清缓存与计数。"""
    global _hits, _misses
    with _lock:
        _cache.clear()
        _hits = _misses = 0
