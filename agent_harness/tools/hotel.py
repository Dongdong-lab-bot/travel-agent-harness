"""``search_hotels`` 工具：**真实 POI 的身份** + **模拟的交易字段**。

对应需求 FR-40 ~ FR-45（住宿与预订）。

## 它和 ``find_stay`` 有什么区别

| | ``find_stay`` | ``search_hotels`` |
|---|---|---|
| 回答 | 这一带**有哪些**酒店（住哪一片） | 住哪家、几晚、**多少钱** |
| 身份 | 地图服务 POI（真实） | 地图服务 POI（真实，同一份解析） |
| 价格 | **零价格字段** | 有，但**顶层强制 ``is_mock: true``** |
| 房型/房态 | 无 | 有（模拟） |

两个工具共用 ``parse_stays`` 与 ``ctrip_booking_url``，所以"店名怎么解析"
"链接怎么拼"只有一份实现。

## 为什么价格不能塞进 ``find_stay``

``find_stay`` 有一条递归结构性断言守着"返回里不许出现价格类字段"，
它的价值是**防止模型编房价**。一旦允许它带模拟价格，模拟数据就会顺着
**真实数据通道**流进回答，边界就没了。所以宁可多一个工具。

## 两层标注（这是本工具最重要的一条设计）

真实 POI 提供**真店名**，价格却是算出来的 —— 这正是"假价格挂在真酒店上"
的风险点。解决办法不是不这么做，而是**让返回自己说清楚哪一半是真的**：

    real_fields  = 店名 / 地址 / 坐标 / 区县 / 电话
    mock_fields  = 星级 / 房型 / 每晚价 / 房量 / 取消政策 / 总价

两个字段都是**机器可读**的数组，不是一句"仅供参考"的散文 ——
所以前端能据此打角标，测试也能据此断言。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from agent_harness import mock_hotel
from agent_harness.registry import tool
from agent_harness.tools import _geo
from agent_harness.tools._http import clamp_int, err
from agent_harness.tools.stay import DISCLAIMER, ctrip_booking_url, parse_stays
from agent_harness.tools.train import normalize_date
from agent_harness.tools.travel import match_city

__all__ = [
    "search_hotels",
    "PRICE_NOTE",
    "REAL_FIELDS",
    "MOCK_FIELDS",
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
]

DEFAULT_LIMIT = 5
MAX_LIMIT = 10
MAX_ROOMS_PER_BOOKING = 5
DEFAULT_GUESTS = 2
MAX_GUESTS = 6
#: 一次向 POI 要多少条候选。要比 ``limit`` 多，因为过滤（星级/预算/含早）会砍掉一些。
POI_PAGE_SIZE = 20
#: 3 人及以上不推荐"标准大床房"（一张 1.8m 床睡不下三个人）。
_FAMILY_MIN_GUESTS = 3
_SMALLEST_ROOM = "标准大床房"

#: 哪些字段来自真实 POI —— 前端与测试据此区分真假。
REAL_FIELDS: tuple[str, ...] = ("name", "address", "location", "district", "tel")
#: 哪些字段是算出来的（演示数据）。
MOCK_FIELDS: tuple[str, ...] = (
    "star",
    "rooms[].room_type",
    "rooms[].price_per_night",
    "rooms[].rooms_left",
    "rooms[].cancel_policy",
    "nightly_from",
    "total_estimate",
)

PRICE_NOTE = (
    "报价是**演示数据**，不是真实房价与房态。它由本机规则算出："
    "城市基准价 x 酒店系数 x 房型系数 x 季节系数 x 周末系数，"
    "逐项因子都写在 `rate_basis` 里，可以手工复核。"
    "店名/地址/坐标/电话来自地图 POI（腾讯位置服务），是**真实**的；"
    "星级、房型、每晚价、房量与取消政策是**模拟**的（见 `mock_fields`）。"
    "实际价格与房态一律以官方预订页为准。"
)


def hotel_id(city: str, name: str) -> str:
    """给一家店一个**本地稳定 id**，便于跨轮指代。

    不是腾讯 POI 的 id（那份解析里我们没用它），也不是携程的编号 ——
    前缀 ``HQ-`` 就是为了让人看出"这是我们自己算的"。
    """
    digest = hashlib.md5(f"{city}|{name}".encode("utf-8")).hexdigest()[:8]
    return f"HQ-{digest}"


def hotel_booking_note(name: str, checkin: str, checkout: str) -> str:
    """每家店一条跳转说明：预填了什么、没预填什么、到页面后怎么找这家店。"""
    return (
        f"跳转携程官方酒店列表页（已预填入住 {checkin}、离店 {checkout}），"
        f"进入后先选择城市，再在结果页搜索「{name}」。"
        "**城市未预填**（携程使用内部城市编号，我们无法可靠推导），"
        "链接与页面参数也可能调整。"
        "价格为演示数据，请以官方页面为准。" + DISCLAIMER
    )


def _normalize_date_input(value: Any, label: str) -> tuple[str, str | None]:
    raw = str(value or "").strip()
    if not raw:
        return "", f"HotelError: {label} is required (YYYY-MM-DD)"
    try:
        return normalize_date(raw), None
    except ValueError as exc:
        return "", f"HotelError: {label} is not a valid date ({exc})"


def _prune_rooms(
    rooms: list[dict[str, Any]],
    *,
    guests: int,
    breakfast_only: bool,
    max_price: int,
) -> list[dict[str, Any]]:
    """按人数 / 含早 / 预算裁剪房型。**只保留符合条件的，不做"稍微超一点"**。"""
    kept = []
    for room in rooms:
        if guests >= _FAMILY_MIN_GUESTS and room.get("room_type") == _SMALLEST_ROOM:
            continue
        if breakfast_only and not room.get("breakfast"):
            continue
        if max_price > 0 and int(room.get("price_per_night") or 0) > max_price:
            continue
        kept.append(room)
    return kept


@tool(
    name="search_hotels",
    description=(
        "Get nightly room rates and room types for real hotels in a city, so you can "
        "compare options and total up the lodging cost for a trip. Use it whenever the "
        "user asks how much a hotel costs, how many nights to book, or which hotel to "
        "pick. "
        "IMPORTANT: hotel identity (name, address, GCJ-02 coordinates, phone) is REAL "
        "(Tencent POI), but star rating, room types, nightly rates, availability and "
        "cancellation policy are SIMULATED demo data. `is_mock` is true and "
        "`mock_fields` lists exactly which fields are fake -- you MUST tell the user the "
        "prices are demo data and must be checked on the booking page. Never present a "
        "rate from this tool as a real quote. "
        "Each hotel carries a `booking_url` (official Ctrip list page with dates "
        "pre-filled; city NOT pre-filled) and a `booking_note`. This tool never books, "
        "holds rooms or takes payment."
    ),
    parameters={
        "type": "object",
        "properties": {
            "city": {
                "type": "string",
                "description": "city to search hotels in, e.g. '杭州'",
            },
            "checkin": {
                "type": "string",
                "description": "check-in date YYYY-MM-DD (required, drives nights and pricing)",
            },
            "checkout": {
                "type": "string",
                "description": "check-out date YYYY-MM-DD (required, must be later than checkin)",
            },
            "area": {
                "type": "string",
                "description": (
                    "optional district / landmark to narrow the search, "
                    "e.g. '西湖' or '春熙路'"
                ),
            },
            "guests": {
                "type": "integer",
                "description": "number of guests, used to drop rooms too small for the party",
                "default": DEFAULT_GUESTS,
                "minimum": 1,
                "maximum": MAX_GUESTS,
            },
            "rooms": {
                "type": "integer",
                "description": "how many rooms to book; multiplies the total",
                "default": 1,
                "minimum": 1,
                "maximum": MAX_ROOMS_PER_BOOKING,
            },
            "max_price": {
                "type": "integer",
                "description": "per-night budget cap in CNY; 0 means no cap",
                "default": 0,
                "minimum": 0,
            },
            "star": {
                "type": "integer",
                "description": "minimum star rating (3/4/5); 0 means no filter. Star is estimated.",
                "default": 0,
                "minimum": 0,
                "maximum": 5,
            },
            "breakfast": {
                "type": "boolean",
                "description": "only keep room types that include breakfast",
                "default": False,
            },
            "limit": {
                "type": "integer",
                "description": "how many hotels to return",
                "default": DEFAULT_LIMIT,
                "minimum": 1,
                "maximum": MAX_LIMIT,
            },
        },
        "required": ["city", "checkin", "checkout"],
    },
)
def search_hotels(
    city: str,
    checkin: str,
    checkout: str,
    area: str = "",
    guests: int = DEFAULT_GUESTS,
    rooms: int = 1,
    max_price: int = 0,
    star: int = 0,
    breakfast: bool = False,
    limit: int = DEFAULT_LIMIT,
) -> str:
    """查住宿报价（真实 POI 身份 + 模拟价格），返回 JSON 文本。"""
    if not isinstance(city, str) or not city.strip():
        return err("HotelError: empty city")
    city = city.strip()
    area = str(area or "").strip()

    checkin_date, checkin_error = _normalize_date_input(checkin, "checkin")
    if checkin_error:
        return err(checkin_error, hint="Use YYYY-MM-DD, e.g. 2026-10-20.")
    checkout_date, checkout_error = _normalize_date_input(checkout, "checkout")
    if checkout_error:
        return err(checkout_error, hint="Use YYYY-MM-DD, e.g. 2026-10-23.")

    try:
        nights = mock_hotel.nights_between(checkin_date, checkout_date)
    except ValueError as exc:
        return err(
            f"HotelError: {exc}",
            hint=(
                "checkout must be later than checkin, and a single search covers at "
                f"most {mock_hotel.MAX_NIGHTS} nights."
            ),
        )

    guests = clamp_int(guests, 1, MAX_GUESTS, DEFAULT_GUESTS)
    room_count = clamp_int(rooms, 1, MAX_ROOMS_PER_BOOKING, 1)
    max_price = max(0, clamp_int(max_price, 0, 100000, 0))
    star = clamp_int(star, 0, 5, 0)
    breakfast_only = bool(breakfast)
    limit = clamp_int(limit, 1, MAX_LIMIT, DEFAULT_LIMIT)

    if not _geo.has_any_key():
        return err(
            "HotelError: no map API key configured",
            hint=_geo.NO_KEY_HINT,
        )

    # 城市基准价与 ``estimate_budget`` 共用同一张表 —— 报价与预算不会互相打脸（FR-45）
    anchor_city, costs, matched = match_city(city)
    anchor = float(costs.get("lodging_night") or mock_hotel.DEFAULT_ANCHOR)

    keyword = f"{area}酒店" if area else "酒店"
    boundary = f"region({city},0)"
    payload, request_error = _geo.poi_search(keyword, boundary, page_size=POI_PAGE_SIZE)
    if request_error:
        return err(
            f"HotelError: place search failed ({request_error})",
            city=city,
            hint="No map service could be reached; retry later or use find_stay.",
        )

    message, hint = _geo.check_status(payload)
    if message:
        return err(
            f"HotelError: place search rejected: {message}",
            city=city,
            status=(payload or {}).get("status"),
            **_geo.error_extra(payload),
            hint=hint,
        )

    pois = parse_stays((payload or {}).get("data"), POI_PAGE_SIZE)

    hotels: list[dict[str, Any]] = []
    sold_out = 0
    filtered_out = 0
    for poi in pois:
        quote = mock_hotel.quote_hotel(
            poi,
            anchor_per_night=anchor,
            checkin=checkin_date,
            checkout=checkout_date,
            room_count=room_count,
            city=city,
            # 坐标是哪家给的就说哪家 —— 换源后还写 tencent_lbs 等于误导
            location_source=f"{_geo.source_name(payload)} (GCJ-02)",
        )
        if quote is None:
            sold_out += 1
            continue
        if star > 0 and int(quote.get("star") or 0) < star:
            filtered_out += 1
            continue

        kept = _prune_rooms(
            quote.get("rooms") or [],
            guests=guests,
            breakfast_only=breakfast_only,
            max_price=max_price,
        )
        if not kept:
            filtered_out += 1
            continue

        cheapest = int(kept[0]["price_per_night"])
        name = str(quote.get("name") or "")
        hotels.append(
            {
                "hotel_id": hotel_id(city, name),
                "name": name,
                "star": quote.get("star"),
                "star_source": "estimated",
                "address": quote.get("address", ""),
                "district": quote.get("district", ""),
                "location": quote.get("location", ""),
                "location_source": quote.get("location_source", ""),
                "tel": quote.get("tel", ""),
                "rooms": kept,
                "nightly_from": cheapest,
                "total_estimate": cheapest * room_count * nights,
                "rate_basis": quote.get("rate_basis"),
                "booking_url": ctrip_booking_url(checkin_date, checkout_date),
                "booking_note": hotel_booking_note(name, checkin_date, checkout_date),
            }
        )

    # 去掉空字符串占位（POI 的 tel 在中文结果里常为空）
    for hotel in hotels:
        for key in ("address", "district", "location", "location_source", "tel"):
            if hotel.get(key) == "":
                hotel.pop(key, None)

    hotels.sort(key=lambda item: item["nightly_from"])
    hotels = hotels[:limit]

    query = {
        "city": city,
        "checkin": checkin_date,
        "checkout": checkout_date,
        "area": area,
        "guests": guests,
        "rooms": room_count,
        "max_price": max_price,
        "star": star,
        "breakfast": breakfast_only,
    }
    base: dict[str, Any] = {
        "source": "mock_hotel_api",
        "is_mock": True,
        "real_fields": list(REAL_FIELDS),
        "mock_fields": list(MOCK_FIELDS),
        "query": query,
        "nights": nights,
        "price_note": PRICE_NOTE,
        "disclaimer": DISCLAIMER,
        "rate_basis": {
            "anchor_per_night": int(round(anchor)),
            "anchor_source": f"CITY_COSTS[{anchor_city}]" if matched else "default",
            "season_factor": mock_hotel.season_factor(checkin_date)[0],
        },
    }

    if not hotels:
        if not pois:
            base["hint"] = (
                "No hotel POI matched. Try a broader keyword (drop `area`), "
                "or check the city name. Do not present this as 'no hotel exists'."
            )
        elif filtered_out:
            base["hint"] = (
                f"{len(pois)} 家候选里有 {filtered_out} 家不符合筛选条件"
                f"（星级>={star} / 每晚<={max_price} / 含早），"
                f"另有 {sold_out} 家满房。建议放宽预算或去掉含早条件。"
            )
        else:
            base["hint"] = f"{len(pois)} 家候选全部满房，建议换日期或换片区。"
        base["count"] = 0
        base["hotels"] = []
        base["skipped_sold_out"] = sold_out
        base["skipped_filtered"] = filtered_out
        return json.dumps(base, ensure_ascii=False)

    base["count"] = len(hotels)
    base["hotels"] = hotels
    base["skipped_sold_out"] = sold_out
    base["skipped_filtered"] = filtered_out
    base["note"] = (
        "报价按每晚价升序。挑店时结合行程动线说理由（离地铁近、离次日景点近），"
        f"并算清 {nights} 晚的总价（total_estimate = 最低房价 x {room_count} 间 x {nights} 晚）。"
        "报价是演示数据，回答里必须说明这一点，并引导用户到官方页面核对。"
    )
    return json.dumps(base, ensure_ascii=False)
