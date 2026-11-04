"""``find_stay`` 工具：查一个城市的**住宿候选**，并给出官方预订入口。

对应需求扩展 FR-30（住宿候选）/ FR-31（``booking_url``）。
数据来自**地图服务的地点检索**：先腾讯（``place/v1/search``），腾讯不可用时切高德
（``place/text``）—— 判据见 ``agent_harness/tools/_geo.py``。两家都需要各自的 Key。

## 它回答"住哪一片"，**不回答"多少钱"**

腾讯的地点搜索只返回**地点类信息**：名称、地址、类别、坐标、电话。
它**没有房价与房态**。所以本工具：

- **返回里不出现任何价格字段** —— 一旦出现，"这个价格"就只能是编的。
  这是需求 N-9 明写的边界，也是 ``docs/数据契约.md`` 6.5 自己定的规矩；
- 用 ``price_note`` 明确告诉模型"价格以官方预订页为准"，
  让它**不要**拿 POI 列表编一个"参考价"出来；
- ``booking_url`` 只给**官方跳转入口**：工具**不下单、不支付、
  不持有任何购票凭据**（约束 C-5）。界面上还必须同时出现免责声明（FR-38）。

## 携程链接为什么不预填城市（实测结论，2026-10-14）

``https://hotels.ctrip.com/hotels/list?city=<携程内部城市编号>`` **确实生效**
（实测 成都=28、上海=2、重庆=4，页面标题会对上城市名）。但——

- 携程的城市编号是**它自己的内部编号**，腾讯 POI 不返回它；
- 我们**不掌握全量映射**，也不打算手写一张会过期的表；
- 填错一个数字 = 把用户送到**别的城市**的酒店列表，而且他未必发现。

所以只预填**日期**（``checkin`` / ``checkout`` 是官方接受的口径），
城市留给用户在页面上选。宁可让用户多点一下，也不给一个可能是错城市的链接。
（同一条纪律适用于"不要编"：**能确定才预填，不能确定就明说**。）
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlencode

from agent_harness.registry import tool
from agent_harness.tools import _geo
from agent_harness.tools._http import clamp_int, err
from agent_harness.tools.train import normalize_date

# 网络入口一律走门面 ``_geo.xxx``（同 ``map.py`` 的理由）：
# 离线用例只需替换 provider 一处，就能摘掉整条网络路径，
# 而且"腾讯用尽切高德"这件事不需要本工具知道。

__all__ = [
    "find_stay",
    "parse_stays",
    "ctrip_booking_url",
    "CTRIP_LIST_URL",
    "DEFAULT_MAX_RESULTS",
    "MAX_RESULTS",
]

#: 携程酒店列表页。实测 ``?checkin=YYYY-MM-DD&checkout=YYYY-MM-DD`` 能正常打开，
#: 且**不加 cityId 也不会被重定向到登录页**（简化的 ``?city=<id>`` 形态同样可用，
#: 只是我们拿不到 id）。
CTRIP_LIST_URL = "https://hotels.ctrip.com/hotels/list"

DEFAULT_MAX_RESULTS = 8
MAX_RESULTS = 20

#: 写进返回值的免责声明。C-5 要求在界面上必须看得见，所以也随结果一起进上下文，
#: 让模型在组织回答时能把它带上。
DISCLAIMER = (
    "跳转至官方平台预订住宿。本工具仅提供行程规划与快捷入口，"
    "不售卖、不代订、不支付，也不持有任何订单信息。"
)

_PRICE_NOTE = (
    "住宿 POI 只提供名称/地址/位置/类别/电话，**没有房价与房态**，"
    "所以本结果里没有任何价格字段。请勿据此推算房费；报价一律以官方预订页为准。"
)


def ctrip_booking_url(checkin: str = "", checkout: str = "") -> str:
    """拼携程酒店列表页的跳转链接（**只跳转，不代订**）。

    只预填**能确定**的条件：日期。城市不预填，理由见模块文档。
    """
    params: dict[str, str] = {}
    if checkin:
        params["checkin"] = checkin
    if checkout:
        params["checkout"] = checkout
    if not params:
        return CTRIP_LIST_URL
    return f"{CTRIP_LIST_URL}?{urlencode(params)}"


def parse_stays(items: Any, limit: int = DEFAULT_MAX_RESULTS) -> list[dict[str, Any]]:
    """把 ``place/v1/search`` 的 ``data`` 数组解析成住宿候选列表。

    **丢掉没有坐标的条目** —— 没有 ``location`` 的 POI 喂给地图前端会直接崩，
    而且"住哪一片"这个问题的答案本来就在坐标里。

    只取白名单字段：腾讯 POI 里还夹着一堆内部字段（``id`` / ``type`` /
    ``ad_info`` / ``distance``），原样塞给模型既占上下文又容易被误读成"距离用户多远"。
    最后按 ``limit`` 截断 —— 注意中文返回里 ``tel`` 常常是空串。
    """
    stays: list[dict[str, Any]] = []
    for raw in items or []:
        if not isinstance(raw, dict):
            continue
        location = raw.get("location") or {}
        lat, lng = location.get("lat"), location.get("lng")
        if lat is None or lng is None:
            continue

        entry: dict[str, Any] = {
            "name": str(raw.get("title") or "").strip(),
            "address": str(raw.get("address") or "").strip(),
            "category": str(raw.get("category") or "").strip(),
            "location": {"lat": float(lat), "lng": float(lng)},
        }
        district = str((raw.get("ad_info") or {}).get("district") or "").strip()
        if district:
            entry["district"] = district
        tel = str(raw.get("tel") or "").strip()
        if tel:
            entry["tel"] = tel
        if not entry["name"]:
            continue

        stays.append(entry)
        if len(stays) >= limit:
            break
    return stays


def _normalize_optional_date(value: Any, label: str) -> tuple[str, str | None]:
    """把可选的入住/离店日期归一成 ``YYYY-MM-DD``（复用 ``train`` 那份实现）。"""
    raw = str(value or "").strip()
    if not raw:
        return "", None
    try:
        return normalize_date(raw), None
    except ValueError as exc:
        return "", f"StayError: {label} is not a valid date ({exc})"


@tool(
    name="find_stay",
    description=(
        "Find where to stay in a city: returns hotel/accommodation POIs with name, "
        "address, district and GCJ-02 coordinates, so you can advise on which area to "
        "book in. Use it for questions like 'where should I stay in Chengdu' or "
        "'is there a hotel near 春熙路'. "
        "IMPORTANT: it returns NO prices and NO availability -- never quote a room rate "
        "from this tool, and tell the user rates must be checked on the booking page. "
        "It also returns a `booking_url` (an official Ctrip entry with your dates "
        "pre-filled, city not pre-filled) plus a `booking_note`. This tool never books "
        "or pays anything; pass that disclaimer on when you show the link."
    ),
    parameters={
        "type": "object",
        "properties": {
            "city": {
                "type": "string",
                "description": "city to look for accommodation in, e.g. '成都'",
            },
            "area": {
                "type": "string",
                "description": (
                    "optional district / landmark to narrow the search, "
                    "e.g. '春熙路' or '宽窄巷子'"
                ),
            },
            "checkin": {
                "type": "string",
                "description": (
                    "optional check-in date YYYY-MM-DD; only used to pre-fill the "
                    "booking link, the tool does not check availability"
                ),
            },
            "checkout": {
                "type": "string",
                "description": "optional check-out date YYYY-MM-DD",
            },
            "max_results": {
                "type": "integer",
                "description": "how many places to return",
                "default": DEFAULT_MAX_RESULTS,
                "minimum": 1,
                "maximum": MAX_RESULTS,
            },
        },
        "required": ["city"],
    },
)
def find_stay(
    city: str,
    area: str = "",
    checkin: str = "",
    checkout: str = "",
    max_results: int = DEFAULT_MAX_RESULTS,
) -> str:
    """查住宿候选 + 官方预订跳转链接（JSON 文本）。"""
    if not isinstance(city, str) or not city.strip():
        return err("StayError: empty city")

    city = city.strip()
    area = (area or "").strip()

    checkin_date, checkin_error = _normalize_optional_date(checkin, "checkin")
    if checkin_error:
        return err(checkin_error, hint="Use YYYY-MM-DD, e.g. 2026-10-20.")
    checkout_date, checkout_error = _normalize_optional_date(checkout, "checkout")
    if checkout_error:
        return err(checkout_error, hint="Use YYYY-MM-DD, e.g. 2026-10-22.")

    if not _geo.has_any_key():
        return err(
            "StayError: no map API key configured",
            hint=_geo.NO_KEY_HINT,
        )

    limit = clamp_int(max_results, 1, MAX_RESULTS, DEFAULT_MAX_RESULTS)

    # 关键字里带上片区，boundary 圈定城市 —— 两者叠加才能"成都 + 春熙路"同时生效
    keyword = f"{area}酒店" if area else "酒店"
    boundary = f"region({city},0)"

    payload, request_error = _geo.poi_search(keyword, boundary, page_size=limit)
    if request_error:
        return err(
            f"StayError: place search failed ({request_error})",
            city=city,
            hint="No map service could be reached; retry later.",
        )

    message, hint = _geo.check_status(payload)
    if message:
        return err(
            f"StayError: place search rejected: {message}",
            city=city,
            status=(payload or {}).get("status"),
            **_geo.error_extra(payload),
            hint=hint,
        )

    stays = parse_stays((payload or {}).get("data"), limit)
    booking_url = ctrip_booking_url(checkin_date, checkout_date)
    # ``booking_note`` 是**跟着链接走**的那句话，所以它自己就要说全：
    # 预填了什么、没预填什么、以及"我们不代订"（C-5）。
    # ``disclaimer`` 是同一句话的单列版本，给前端当显式的免责声明用（FR-38）。
    booking_note = (
        "跳转携程官方酒店列表页"
        + (f"，已预填入住 {checkin_date}" if checkin_date else "")
        + (f"、离店 {checkout_date}" if checkout_date else "")
        + "。**城市未预填**（携程用内部城市编号，我们无法可靠推导），"
        "请在页面上选择城市。链接与页面参数可能调整，请以官方页面显示为准。"
        + DISCLAIMER
    )

    if not stays:
        return json.dumps(
            {
                "city": city,
                "area": area,
                "keyword": keyword,
                "boundary": boundary,
                "count": 0,
                "stays": [],
                "price_note": _PRICE_NOTE,
                "booking_url": booking_url,
                "booking_note": booking_note,
                "source": _geo.source_name(payload),
                **_geo.source_extra(payload),
                "disclaimer": DISCLAIMER,
                "note": (
                    "No accommodation POI matched. Try a broader keyword (drop `area`), "
                    "or check the city name. Do not present this as 'no hotel exists'."
                ),
            },
            ensure_ascii=False,
        )

    area_hint = f"搜索范围：{city}（行政区全域），关键字「{keyword}」"
    if area:
        area_hint += f"，已用「{area}」收窄到该片区"
    area_hint += "。结果按地图服务的相关度排序，不在热门地段也可能排在后面。"

    return json.dumps(
        {
            "city": city,
            "area": area,
            "keyword": keyword,
            "boundary": boundary,
            "count": len(stays),
            "stays": stays,
            "area_hint": area_hint,
            "price_note": _PRICE_NOTE,
            "booking_url": booking_url,
            "booking_note": booking_note,
            "source": _geo.source_name(payload),
            **_geo.source_extra(payload),
            "disclaimer": DISCLAIMER,
            "note": (
                "坐标是 GCJ-02，可直接喂给地图 SDK。挑住宿时结合行程动线说理由"
                "（离地铁站近、离当天的景点近），并提醒用户价格要到官方页面看。"
            ),
        },
        ensure_ascii=False,
    )
