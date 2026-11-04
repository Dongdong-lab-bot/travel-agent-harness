"""酒店**报价替身**：把「真实 POI 身份」与「模拟交易字段」在数据层分开。

## 这个模块解决什么问题

真实 POI（腾讯 ``place/v1/search``）能给**真实**的店名、地址、坐标、电话，
但**给不了房型、房价、房态、取消政策**。国内 B2B 酒店聚合 API 又全部要商务签约，
没有自助沙箱。所以：

- **身份（identity）走真实 POI** —— 用户在地图上看到的是真的店；
- **交易字段（commerce）走本模块** —— 房型、价格、房量、取消政策全是算出来的。

调用方必须把两边**标注清楚**（见 ``mock_fields`` / ``real_fields``），
否则"假价格挂在真实酒店上"就会变成误导。分寸在标注，不在数据来源。

## 三条硬约束（每条都有用例守着）

1. **纯函数**：不联网、不读环境变量、不调 ``datetime.now()``。
   价格种子取 ``checkin`` 日期，所以**同参数必同结果** —— 否则价格断言会变成随机断言。
2. **确定性**：同一家店在同一天永远是同一个价。换个入住日才变（这就是"季节"）。
3. **不产生任何支付/订单概念**：没有订单号、没有支付状态、没有"锁房到几点"。
   本模块连"预订"这件事都不表达，只表达"如果要住，大概是这个价"。

## 价格是怎么算的（一眼可复算，不是黑箱）

    nightly = 城市基准价 x 酒店系数 x 房型系数 x 季节系数 x 周末系数

- **城市基准价**：来自 ``travel.CITY_COSTS`` 的 ``lodging_night``（一间标准间一晚），
  与 ``estimate_budget`` 用的是同一张表 —— 所以"预算里的住宿项"和"这家店的报价"
  不会互相打脸（FR-45）。
- **酒店系数** 0.78 ~ 1.62：由 ``md5(城市|店名)`` 决定。同城不同店价不同，
  但**每次运行都一样**。
- **房型系数**：标准大床 1.00 / 高级双床 1.12 / 家庭房 1.45。
- **季节系数**：1/2/7/8/10 月 1.18（旺季），4/5/9/11 月 1.00，3/6/12 月 0.92。
- **周末系数**：入住日是周五或周六时 1.10（只看入住日，不做逐夜拆分 —— 简化是有意的）。

所以任何一个价格都能被现场手算复现，这也是"演示数据"该有的样子：
**看得懂它怎么来的，就不会把它当真价。**
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime
from typing import Any

__all__ = [
    "ROOM_TYPES",
    "CANCEL_POLICIES",
    "PEAK_MONTHS",
    "SHOULDER_MONTHS",
    "MAX_NIGHTS",
    "DEFAULT_ANCHOR",
    "parse_iso_date",
    "nights_between",
    "hotel_factor",
    "season_factor",
    "weekend_factor",
    "rooms_left",
    "quote_hotel",
    "format_lat_lng",
]

#: ``(房型名, 床型, 价格系数, 是否含早)``。
ROOM_TYPES: tuple[tuple[str, str, float, bool], ...] = (
    ("标准大床房", "1 张 1.8m 大床", 1.00, False),
    ("高级双床房", "2 张 1.2m 单床", 1.12, True),
    ("家庭房", "1 张大床 + 1 张单床", 1.45, True),
)

#: 取消政策候选。按下标的哈希取一条，保证同一家店同一天口径一致。
CANCEL_POLICIES: tuple[str, ...] = (
    "入住前 1 天 18:00 前可免费取消，之后收取首晚房费",
    "预订后不可取消、不可改期（演示口径）",
    "入住前 3 天 18:00 前可免费取消，之后收取 50% 首晚房费",
)

#: 旺季 / 平季 / 淡季。系数见模块文档。
PEAK_MONTHS = frozenset({1, 2, 7, 8, 10})
SHOULDER_MONTHS = frozenset({4, 5, 9, 11})

#: 一次最多查 30 晚 —— 再长就不像"旅行"了，而且模型容易把它当成长期租赁。
MAX_NIGHTS = 30

#: 城市不在 ``CITY_COSTS`` 里时的兜底基准价（一间标准间一晚）。
#: **不报错**：真实 POI 覆盖全国，人为设一张城市白名单只会把可用范围做小。
DEFAULT_ANCHOR = 450


def _digest(text: str) -> int:
    """稳定哈希。**别用内置 ``hash()``** —— 它按进程加盐，跨进程结果不同。"""
    return int(hashlib.md5(text.encode("utf-8")).hexdigest()[:8], 16)


def parse_iso_date(text: Any) -> date:
    """把 ``YYYY-MM-DD`` 解析成 ``date``。解析不了抛 ``ValueError``。"""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("日期为空")
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"{raw} 不是 YYYY-MM-DD 格式") from exc


def nights_between(checkin: str, checkout: str) -> int:
    """算住几晚并校验区间。非法区间抛 ``ValueError``（消息可直接给用户看）。"""
    start = parse_iso_date(checkin)
    end = parse_iso_date(checkout)
    if end <= start:
        raise ValueError("离店日期必须晚于入住日期")
    nights = (end - start).days
    if nights > MAX_NIGHTS:
        raise ValueError(f"一次最多查 {MAX_NIGHTS} 晚，当前 {nights} 晚")
    return nights


def hotel_factor(city: str, name: str) -> tuple[float, int]:
    """由 ``md5(城市|店名)`` 推出 ``(价格系数, 估算星级)``。

    返回的星级是**估算值**，写在 ``mock_fields`` 里 —— 真实 POI 不提供星级。
    """
    offset = _digest(f"{city}|{name}") % 85
    factor = round(0.78 + offset / 100.0, 2)
    if factor >= 1.45:
        star = 5
    elif factor >= 1.15:
        star = 4
    else:
        star = 3
    return factor, star


def season_factor(checkin: str) -> tuple[float, str]:
    """按入住月份给季节系数与一句人能懂的解释。"""
    month = parse_iso_date(checkin).month
    if month in PEAK_MONTHS:
        return 1.18, "旺季"
    if month in SHOULDER_MONTHS:
        return 1.00, "平季"
    return 0.92, "淡季"


def weekend_factor(checkin: str) -> float:
    """入住日是周五 / 周六时上浮 10%（只看入住日，不逐夜拆分）。"""
    return 1.10 if parse_iso_date(checkin).weekday() in (4, 5) else 1.00


def rooms_left(city: str, name: str, checkin: str) -> int:
    """模拟房量 0 ~ 5。**0 表示满房**，调用方要把这家店跳过。"""
    return _digest(f"stock|{city}|{name}|{checkin}") % 6


def _round_price(value: float) -> int:
    """取整到 10 元，并不低于 88 —— 真实房价很少是 487 这种零头。"""
    return max(88, int(round(value / 10.0) * 10))


def format_lat_lng(location: Any) -> str:
    """POI 的 ``{"lat","lng"}`` -> ``"纬度,经度"``（GCJ-02，纬度在前）。"""
    if not isinstance(location, dict):
        return ""
    lat, lng = location.get("lat"), location.get("lng")
    if lat is None or lng is None:
        return ""
    try:
        return f"{float(lat):.6f},{float(lng):.6f}"
    except (TypeError, ValueError):
        return ""


def quote_hotel(
    poi: dict[str, Any],
    *,
    anchor_per_night: float,
    checkin: str,
    checkout: str,
    room_count: int = 1,
    city: str = "",
    location_source: str = "tencent_lbs (GCJ-02)",
) -> dict[str, Any] | None:
    """给一家**真实 POI** 编一份**模拟报价**。

    ``poi`` 需要含 ``name``（必填）与 ``address`` / ``location`` / ``district`` / ``tel``
    （可选，缺失就不占位）。满房时返回 ``None`` —— 调用方据此跳过并计数。

    ``location_source`` 说明坐标是哪家给的（``tencent_lbs`` / ``amap_lbs``）。
    **只有这一处拼这个字段** —— 换源之后还写 ``tencent_lbs`` 就是误导，
    而两份实现必然会有一份忘记改。

    返回的字典里，``name`` / ``address`` / ``location`` / ``district`` / ``tel``
    是**真实**的，其余交易字段都是**算出来的**。这个区分由调用方在顶层
    ``real_fields`` / ``mock_fields`` 里声明。
    """
    if not isinstance(poi, dict):
        return None
    name = str(poi.get("name") or "").strip()
    if not name:
        return None

    nights = nights_between(checkin, checkout)
    stock = rooms_left(city, name, checkin)
    if stock <= 0:
        return None

    factor, star = hotel_factor(city, name)
    season, season_label = season_factor(checkin)
    weekend = weekend_factor(checkin)
    base = float(anchor_per_night) * factor * season * weekend

    policy = CANCEL_POLICIES[_digest(f"cancel|{city}|{name}|{checkin}") % len(CANCEL_POLICIES)]

    rooms: list[dict[str, Any]] = []
    for index, (room_type, beds, room_factor, breakfast) in enumerate(ROOM_TYPES):
        price = _round_price(base * room_factor)
        rooms.append(
            {
                "room_type": room_type,
                "beds": beds,
                "breakfast": breakfast,
                "price_per_night": price,
                "currency": "CNY",
                "price_scope": "含税与服务费；不含城市税、押金、加床",
                "cancel_policy": policy,
                # 房量在房型之间递减一点，避免三档都写同一个数字（不真实）
                "rooms_left": max(1, stock - index),
            }
        )

    rooms.sort(key=lambda room: room["price_per_night"])
    cheapest = rooms[0]["price_per_night"]

    quote: dict[str, Any] = {
        "name": name,
        "star": star,
        "star_source": "estimated",
        "rooms": rooms,
        "nightly_from": cheapest,
        "total_estimate": cheapest * max(1, int(room_count)) * nights,
        "rate_basis": {
            "anchor_per_night": int(round(float(anchor_per_night))),
            "hotel_factor": factor,
            "season": season_label,
            "season_factor": season,
            "weekend_factor": weekend,
        },
    }

    address = str(poi.get("address") or "").strip()
    if address:
        quote["address"] = address
    district = str(poi.get("district") or "").strip()
    if district:
        quote["district"] = district
    location = format_lat_lng(poi.get("location"))
    if location:
        quote["location"] = location
        quote["location_source"] = location_source
    tel = str(poi.get("tel") or "").strip()
    if tel:
        quote["tel"] = tel

    return quote
