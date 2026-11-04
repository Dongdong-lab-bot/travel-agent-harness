"""``flight_deals`` 工具：查航司**官方渠道**发布的真实机票最低价。

对应需求扩展 FR-28（真实机票价格）。数据来自**中国南方航空官网**
（``csair.com``）首页的"最低价航线"接口，免 Key、无风控拦截。

## 为什么是航司官网，而不是携程/去哪儿

OTA 的机票接口实测**全部走不通**（见 ``docs/数据来源策略.md`` 的实测表）：

| 来源 | 实测结果 |
|---|---|
| 携程 JSON 接口 | 403 ``Operation Forbidden`` |
| 携程列表页 + 无头浏览器渲染 | 只回 168 字节，正文是 ``whaleguard block`` |
| 去哪儿新旧接口 | 旧接口已废弃 302 跳首页；touch API 返回错误页 |
| 航旅纵横 / 飞常准 | 403 / 502 |

**关键教训**：OTA 的风控按 TLS 指纹 + IP 信誉拦，**换成真实浏览器也过不去**。
所以"被 whaleguard 拦住的站"不要再试渲染，直接换源 —— 换成**航司官方渠道**。

## 这个工具能做什么、不能做什么（必须让模型知道）

**能**：给出南航官网当前**正在促销的航线**的真实最低价，例如
``北京大兴 -> 上海虹桥 10-17 ￥420``。覆盖 90+ 出发城市、数百条航线。

**不能**：这不是"全量航班搜索"。它只包含南航放进促销位的那批航线，
而且每条航线只给**一个日期**的最低价。

因此返回值里始终带一段 ``note`` 明确边界，并要求模型：
**查不到航线时不能说"没有航班"**，只能说"南航促销列表里没有该航线"，
然后改用 ``search`` 工具去找该航线的航班信息。

## 实现要点

- 接口返回的是 **JSONP**（``getMinPrice({...})``），要自己剥壳。
- 接口**忽略所有业务参数**（实测：加不加 dep/date 参数，返回体完全一致），
  所以"按城市和日期筛选"只能在**本地**做。这反而是好事：一次请求拿全量，
  本地过滤零成本。
- 全量响应约 148 KB，进程内按 TTL 缓存，避免每次对话都重下一遍。
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any

from agent_harness.registry import tool
from agent_harness.tools._http import TIMEOUT, build_session, clamp_int, err

__all__ = [
    "flight_deals",
    "parse_jsonp",
    "parse_deals",
    "city_matches",
    "clear_cache",
    "SOURCE_NAME",
    "BOOKING_URL",
    "BOOKING_NOTE",
]

#: 中国南方航空官网的"最低价航线"接口（JSONP）。
_FLIGHT_URL = "https://b2c.csair.cn/portal/minPrice/queryMinPriceInAirLines"
_REFERER = "https://www.csair.com/"

#: 南航官网的**机票预订搜索页**（实测 2026-10-14 HTTP 200）。
#:
#: **故意不做参数预填**：这个页面的查询参数没有公开口径，我们试过的写法
#: 都无法确认会被正确解析。而"填错的舱位/城市"比"没填"更糟 ——
#: 用户会以为链接已经带上了他要的航线。所以只给官方入口，让他在页面上选。
#: （对比：12306 的查询页参数是实测可用的，所以那边就预填了。）
BOOKING_URL = (
    "https://b2c.csair.com/B2C40/newTrips/static/main/page/search/index.html"
    "?orderChannel=YDXC"
)

#: 随 ``booking_url`` 返回的说明（约束 C-5：不售票、不支付）。
BOOKING_NOTE = (
    "跳转至中国南方航空官网的机票预订页。官方预订页不公开查询参数，"
    "因此**未做任何预填**，请在页面上选择出发/到达城市与日期。"
    "本工具仅提供航司官方入口与比价参考，不售票、不代购、不支付任何费用。"
)

#: JSONP 回调名。服务端会把响应包成 ``getMinPrice({...})``。
_CALLBACK = "getMinPrice"

SOURCE_NAME = "中国南方航空官网 (csair.com)"

DEFAULT_MAX_RESULTS = 10
MAX_RESULTS = 30

#: 全量数据缓存时长（秒）。促销价一天变几次，15 分钟足够新。
CACHE_TTL_SECONDS = 900

_cache_lock = threading.Lock()
_cache: dict[str, Any] = {"at": 0.0, "rows": None, "meta": None}


def clear_cache() -> None:
    """清空缓存。**测试用**。"""
    with _cache_lock:
        _cache["at"] = 0.0
        _cache["rows"] = None
        _cache["meta"] = None


# --------------------------------------------------------------------------- #
# 解析（纯函数，可离线测试）
# --------------------------------------------------------------------------- #


def parse_jsonp(text: str) -> dict[str, Any]:
    """剥掉 JSONP 外壳并解析，返回 dict；失败抛 ``ValueError``。

    形如 ``getMinPrice({"FROMOFLIGHTS": [...]})``。用**首个 ``(`` 到末个 ``)``**
    切分，比正则稳 —— 内部 JSON 里还含大量括号和引号。
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("empty response")

    start = raw.find("(")
    end = raw.rfind(")")
    if start == -1 or end == -1 or end <= start:
        # 有些网关出错时直接返回裸 JSON
        try:
            return json.loads(raw)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"not JSONP and not JSON: {exc}") from exc

    payload = json.loads(raw[start + 1 : end])
    if not isinstance(payload, dict):
        raise ValueError("JSONP payload is not an object")
    return payload


def parse_deals(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """把接口原始 payload 拍平成"一条航线一个日期一个价"的列表。"""
    rows: list[dict[str, Any]] = []
    for group in payload.get("FROMOFLIGHTS") or []:
        if not isinstance(group, dict):
            continue
        dep_code = str(group.get("DEPCITY") or "").strip()
        dep_zh = str(group.get("DEPCTIYNAME_ZH") or "").strip()
        dep_en = str(group.get("DEPCTIYNAME_EN") or "").strip()
        for item in group.get("FLIGHT") or []:
            if not isinstance(item, dict):
                continue
            price = _to_int(item.get("MINPRICE"))
            rows.append(
                {
                    "from_city": dep_zh or dep_code,
                    "from_code": dep_code,
                    "from_city_en": dep_en,
                    "to_city": str(item.get("ARRCTIYNAME_ZH") or "").strip(),
                    "to_code": str(item.get("ARRCITY") or "").strip(),
                    "to_city_en": str(item.get("ARRCTIYNAME_EN") or "").strip(),
                    "date": str(item.get("DEPDATE") or "").strip(),
                    "price": price,
                    "currency": str(item.get("money") or "CNY").strip(),
                    "trip_type": "one_way" if item.get("SEGTYPE") == "S" else item.get("SEGTYPE"),
                }
            )
    return [row for row in rows if row["price"] is not None and row["date"]]


def _to_int(value: Any) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _normalize(text: str) -> str:
    return (text or "").strip().lower().replace(" ", "")


def city_matches(query: str, code: str, zh: str, en: str) -> bool:
    """判断用户写的城市是否命中这条航线的一端。

    命中规则（宽进严出，宁可多给几条也不能漏）：
    1. 三字母电码完全相等（``CAN`` = ``CAN``）；
    2. 中文名**互为子串**：``北京`` 命中 ``北京大兴``/``北京首都``；
    3. 英文名互为子串且不区分大小写。

    注意"互"：用户可能写全称 ``北京大兴``，而数据里是 ``北京大兴``；
    也可能用户只写 ``北京``。两个方向都要判。
    """
    if not query:
        return True

    raw = (query or "").strip()
    if raw.upper() == (code or "").strip().upper() and code:
        return True

    needle = _normalize(raw)
    if not needle:
        return True

    haystack_zh = _normalize(zh)
    haystack_en = _normalize(en)
    return needle in haystack_zh or haystack_zh in needle or needle in haystack_en


# --------------------------------------------------------------------------- #
# 取数
# --------------------------------------------------------------------------- #


def _fetch_rows(session: Any) -> tuple[list[dict[str, Any]] | None, dict[str, Any], str | None]:
    """取全量促销航线（带 TTL 缓存），返回 ``(rows, meta, error)``。"""
    now = time.monotonic()
    with _cache_lock:
        if _cache["rows"] is not None and (now - _cache["at"]) < CACHE_TTL_SECONDS:
            return _cache["rows"], _cache["meta"] or {}, None

    try:
        response = session.get(
            _FLIGHT_URL,
            params={"jsoncallback": _CALLBACK, "inter": "N", "callback": _CALLBACK},
            timeout=TIMEOUT,
            headers={"Referer": _REFERER},
        )
    except Exception as exc:  # noqa: BLE001 —— 连接层异常统一归一
        return None, {}, f"{type(exc).__name__}: {exc}"[:200]

    status = getattr(response, "status_code", 200)
    content = getattr(response, "content", None)
    if isinstance(content, (bytes, bytearray)):
        text = bytes(content).decode("utf-8", "replace")
    else:
        text = getattr(response, "text", "") or ""

    if status >= 400:
        return None, {}, f"HTTP {status}"

    try:
        payload = parse_jsonp(text)
    except ValueError as exc:
        return None, {}, f"invalid payload: {exc}"[:160]

    rows = parse_deals(payload)
    if not rows:
        return None, {}, "the airline returned zero routes (its deal list may be empty)"

    dates = sorted({row["date"] for row in rows})
    meta = {
        "airline": "中国南方航空",
        "dep_cities": len({row["from_code"] for row in rows if row["from_code"]}),
        "route_dates": len(rows),
        "date_from": dates[0],
        "date_to": dates[-1],
    }

    with _cache_lock:
        _cache["at"] = time.monotonic()
        _cache["rows"] = rows
        _cache["meta"] = meta
    return rows, meta, None


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #


@tool(
    name="flight_deals",
    description=(
        "Look up REAL discounted air fares published by China Southern Airlines (南航) on its "
        "own website. Use it whenever the user asks what a flight costs on a domestic route. "
        "Pass the cities you care about and it returns the cheapest quoted price per route and "
        "date. IMPORTANT: this is the airline's promotional deal list, NOT a complete flight "
        "search -- it covers many routes but only one date per route. If a route is missing, "
        "say so and use the `search` tool for that route's schedule instead; never conclude "
        "that no flight exists. "
        "The result also carries a `booking_url` (China Southern's official booking page, "
        "with nothing pre-filled) and a `booking_note`: offer the link when the user wants "
        "to buy, and pass the 'this tool does not sell tickets' disclaimer on."
    ),
    parameters={
        "type": "object",
        "properties": {
            "from_city": {
                "type": "string",
                "description": "departure city, Chinese or 3-letter code, e.g. '北京' or 'PKX'",
            },
            "to_city": {
                "type": "string",
                "description": "arrival city, Chinese or 3-letter code, e.g. '上海' or 'SHA'",
            },
            "date": {
                "type": "string",
                "description": "optional travel date YYYY-MM-DD; omit to see all dates on offer",
            },
            "max_results": {
                "type": "integer",
                "description": "how many deals to return, cheapest first",
                "default": DEFAULT_MAX_RESULTS,
                "minimum": 1,
                "maximum": MAX_RESULTS,
            },
        },
        "required": [],
    },
)
def flight_deals(
    from_city: str = "",
    to_city: str = "",
    date: str = "",
    max_results: int = DEFAULT_MAX_RESULTS,
) -> str:
    """查航司官网的真实促销机票价（JSON 文本）。"""
    limit = clamp_int(max_results, 1, MAX_RESULTS, DEFAULT_MAX_RESULTS)

    rows, meta, request_error = _fetch_rows(build_session())
    if request_error:
        return err(
            f"FlightError: {request_error}",
            source=SOURCE_NAME,
            hint=(
                "The airline site could not be reached or returned an unexpected body. "
                "Use the `search` tool to find flight information instead."
            ),
        )

    matched = [
        row
        for row in rows
        if city_matches(from_city, row["from_code"], row["from_city"], row["from_city_en"])
        and city_matches(to_city, row["to_code"], row["to_city"], row["to_city_en"])
    ]

    date_text = (date or "").strip()
    if date_text:
        matched = [row for row in matched if row["date"] == date_text]

    matched.sort(key=lambda row: (row["price"], row["date"]))

    if not matched:
        # 查不到也要给模型"下一步怎么办"的依据，不能只回一句"没结果"
        sample_from = sorted({row["from_city"] for row in rows})[:12]
        sample_to = sorted({row["to_city"] for row in rows})[:12]
        return json.dumps(
            {
                "count": 0,
                "from_city": from_city,
                "to_city": to_city,
                "date": date_text,
                "airline": meta.get("airline"),
                "available_from_sample": sample_from,
                "available_to_sample": sample_to,
                "booking_url": BOOKING_URL,
                "booking_note": BOOKING_NOTE,
                "source": SOURCE_NAME,
                "note": (
                    "No promotional fare matched. This does NOT mean there is no flight: "
                    f"{meta.get('airline')} only lists {meta.get('route_dates')} routes in this "
                    "deal feed, one date each. Tell the user no official promo fare was found "
                    "for that route/date, then use the `search` tool for the schedule."
                ),
            },
            ensure_ascii=False,
        )

    results = matched[:limit]
    payload: dict[str, Any] = {
        "from_city": from_city,
        "to_city": to_city,
        "date": date_text,
        "count": len(results),
        "matched_total": len(matched),
        "deals": results,
        "airline": meta.get("airline"),
        "coverage": {
            "departure_cities": meta.get("dep_cities"),
            "routes_in_feed": meta.get("route_dates"),
            "date_range": [meta.get("date_from"), meta.get("date_to")],
        },
        "booking_url": BOOKING_URL,
        "booking_note": BOOKING_NOTE,
        "source": SOURCE_NAME,
        "note": (
            "Prices are the cheapest fare China Southern quotes on its own site for that "
            "route and date, one-way, taxes may vary at booking. "
            "The feed only lists promotional routes (one date per route), so treat a missing "
            "route as 'not in this feed', not as 'no flight'."
        ),
    }
    return json.dumps(payload, ensure_ascii=False)
