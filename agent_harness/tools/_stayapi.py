"""StayAPI 酒店实时价兜底（Booking.com 公开数据）与多账号 Key 轮换。

## 为什么单独一个模块

``search_live_hotels`` 主路径读 Trip.com 中文公开页；它只认识内置城市表里的
约 117 个城市，小城市（如茂名、漳州）会直接报 ``unknown city``，页面改版/人机
验证时也会拿不到酒店。2026-12-21 用户选定的兜底方案：这些"没查到"的情况改走
StayAPI（``https://api.stayapi.com``），用 Booking.com 的公开搜索补一份真实
店名 + 当前展示总价。

## 规则（与 ``docs/数据契约.md`` 同口径）

- **只在主路径没结果时调用**：``live_price.search_live_hotels`` 决定是否进入
  这里；本模块不主动出现在系统提示词里，也不新增对外工具。
- **只报页面真展示的价格**：``price.amount`` 是整段住宿的展示总价（按请求的
  晚数/房间数）；``price_per_night_cny`` 由总价折算，不编造、不补价。
  ``total_includes_taxes`` 记 ``None``：Booking 的展示总价"通常含税费"但
  StayAPI 文档明说 *not guaranteed to include every charge*，不冒称含税。
- **多 Key 是账号额度池，不是同账号多 Key 叠加**：StayAPI 的额度按账号算，
  同一账号内建多把 Key 共享同一份额度；要"多份额度"必须来自不同账号。
  这里按 ``STAYAPI_KEY`` / ``STAYAPI_KEY_2`` … 顺序使用：某把返回
  402 ``free_tier_limit_reached``、429 ``quota_exceeded`` 或 401 无效时，
  本进程内记下它并换下一把；429 ``rate_limit_exceeded`` 只短暂冷却，不永久拉黑。
- **不泄露 Key**：错误文案只出现 Key 的位次（``key#2``），永不带明文。

## 中文城市名解析（2026-12-21 实测踩坑）

Booking 目的地解析 ``/v1/booking/destinations/lookup`` 默认语言是英文：
``query=茂名`` 会被模糊匹配到日本「名古屋市」（normalized_query 露馅）。
加 ``language=zh-cn`` 后建议里会出现 ``{dest_type: "CITY", label: "茂名, 广东, 中国"}``，
但**第一条建议可能是酒店**（``dest_type: HOTEL``）。所以必须：

1. 永远带 ``language=zh-cn``；
2. 从 ``suggestions`` 里挑 ``dest_type == "CITY"`` 且首段地名与查询对得上的那条，
   **不能直接拿 ``dest_id``**（顶层 dest_id 是第一条建议，可能是酒店）；
3. 找不到 CITY 就报错，不猜、不拿酒店当城市搜索。
"""

from __future__ import annotations

import copy
import json
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any

import requests

from agent_harness.tools._http import clamp_int, get_env
from agent_harness.cancellation import checkpoint

__all__ = [
    "BASE",
    "MAX_KEYS",
    "get_stayapi_keys",
    "has_keys",
    "lookup_booking_destination",
    "search_booking_hotels",
    "parse_booking_hotels",
    "hotel_meal_status",
    "reset_state",
    "snapshot",
]

BASE = "https://api.stayapi.com"
MAX_KEYS = 9

#: 搜索结果整段缓存 5 分钟：同一行程反复问不重复花 credit（每次城市查询 2 个：
#: 目的地解析 + 酒店搜索；目的地 ID 另缓存到进程结束）。
_RESULT_TTL_S = 300.0
_MAX_CACHE_ENTRIES = 64

#: 第几把 Key 已用尽 → 恢复时间戳（``float('inf')`` = 本进程内永久停用）。
_EXHAUSTED: dict[int, float] = {}
#: 第几把 Key 正在短时频率限制冷却 → 解除时间戳。
_RATE_UNTIL: dict[int, float] = {}
#: 城市名（归一后）→ 已核实的 Booking 目的地字典。目的地 ID 基本不变。
_DEST_CACHE: dict[str, dict[str, Any]] = {}
#: ``city|checkin|checkout|adults|rooms`` → (写入时间, raw payload 摘要)
_ROWS_CACHE: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
#: ``hotel_id|checkin|checkout|adults|rooms`` → (写入时间, yes/no/unknown)
_MEAL_CACHE: OrderedDict[str, tuple[float, str]] = OrderedDict()


# ---------------------------------------------------------------------------
# Key 池与额度状态
# ---------------------------------------------------------------------------


def _extra_keys() -> list[str]:
    """``STAYAPI_KEY_2`` … ``_9``，按位次占位（中间漏填不影响后面）。"""
    return [get_env(f"STAYAPI_KEY_{n}") for n in range(2, MAX_KEYS + 1)]


def get_stayapi_keys() -> list[tuple[int, str]]:
    """读全部 StayAPI Key：``[(1, key1), (2, key2), ...]``，去重保序。"""
    raw: list[tuple[int, str]] = [(1, get_env("STAYAPI_KEY"))]
    raw += list(zip(range(2, MAX_KEYS + 1), _extra_keys()))
    keys: list[tuple[int, str]] = []
    seen: set[str] = set()
    for index, value in raw:
        key = (value or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        keys.append((index, key))
    return keys


def has_keys() -> bool:
    return bool(get_stayapi_keys())


def reset_state() -> None:
    """清空额度状态与缓存（测试/重启用；不写任何密钥）。"""
    _EXHAUSTED.clear()
    _RATE_UNTIL.clear()
    _DEST_CACHE.clear()
    _ROWS_CACHE.clear()
    _MEAL_CACHE.clear()


def snapshot() -> dict[str, Any]:
    """调试快照：只暴露位次与状态，**不含 Key 明文**。"""
    now = time.time()
    return {
        "keys": len(get_stayapi_keys()),
        "exhausted": sorted(i for i, until in _EXHAUSTED.items() if until > now),
        "rate_limited": sorted(i for i, until in _RATE_UNTIL.items() if until > now),
        "dest_cached": len(_DEST_CACHE),
        "rows_cached": len(_ROWS_CACHE),
    }


def _parse_reset_ts(value: Any) -> float:
    """把 API 的 ``reset_at``（ISO-8601）转成时间戳；解析不了按永久停用。"""
    text = str(value or "").strip()
    if not text:
        return float("inf")
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(time.time(), dt.timestamp())
    except ValueError:
        return float("inf")


def _error_info(payload: Any) -> tuple[str, str, dict[str, Any]]:
    """从 StayAPI 错误体里取 ``(code, message, data)``，兼容几种嵌套。"""
    if not isinstance(payload, dict):
        return "", "", {}
    error = payload.get("error")
    if isinstance(error, dict):
        data = error.get("data") if isinstance(error.get("data"), dict) else {}
        code = str(error.get("code") or data.get("code") or "")
        msg = str(error.get("message") or data.get("message") or payload.get("message") or "")
        return code, msg, data
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    return (
        str(payload.get("code") or data.get("code") or ""),
        str(payload.get("message") or payload.get("error") or ""),
        data,
    )


def _retry_after(resp: Any, data: dict[str, Any]) -> float:
    """429 的等待秒数：优先 body 的 ``retry_after``，其次 ``Retry-After`` 头。"""
    for raw in (data.get("retry_after"), getattr(resp, "headers", {}).get("Retry-After")):
        try:
            seconds = float(raw)
        except (TypeError, ValueError):
            continue
        if seconds > 0:
            return min(seconds, 120.0)
    return 5.0


def _http_get(url: str, params: dict[str, Any], key: str) -> Any:
    """唯一网络出口（测试替换这里）。

    不用 ``build_session()``：它会对 429 自动重试两次，而 429 在我们这里意味着
    "这把 Key 的额度/频率到了，该换下一把"，原地重试只会白等两轮退避。
    """
    return requests.get(
        url,
        params=params,
        headers={"x-api-key": key, "Accept": "application/json"},
        timeout=(8.0, 45.0),
    )


def _request(path: str, params: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """带 Key 轮换的 GET。返回 ``(payload, error)``，永不抛异常、永不回显 Key。"""
    keys = get_stayapi_keys()
    if not keys:
        return None, "no STAYAPI_KEY configured"

    now = time.time()
    last_error = ""
    for index, key in keys:
        checkpoint()
        until = _EXHAUSTED.get(index)
        if until is not None:
            if until > now:
                continue
            _EXHAUSTED.pop(index, None)
        rate_until = _RATE_UNTIL.get(index)
        if rate_until is not None:
            if rate_until > now:
                last_error = f"key#{index} rate limited"
                continue
            _RATE_UNTIL.pop(index, None)

        try:
            resp = _http_get(BASE + path, params, key)
        except Exception as exc:  # noqa: BLE001 —— 网络层不换 Key，换也是同一条网线
            return None, f"StayAPI network error: {type(exc).__name__}"

        status = int(getattr(resp, "status_code", 0) or 0)
        payload: Any = None
        try:
            payload = resp.json()
        except Exception:  # noqa: BLE001
            text = str(getattr(resp, "text", "") or "")
            if text:
                try:
                    payload = json.loads(text)
                except Exception:  # noqa: BLE001
                    payload = None

        code, msg, data = _error_info(payload)
        code_l = code.lower()

        if status == 401 or status == 403 or code_l in {
            "invalid_api_key",
            "invalid_api_key_format",
            "account_blocked",
            "subscription_payment_required",
        }:
            # 401/403 基本都是这把 Key 废了：换下一把；订阅欠费也是账号级停用。
            _EXHAUSTED[index] = _parse_reset_ts(data.get("reset_at"))
            last_error = f"key#{index} rejected: HTTP {status} {code}".strip()
            continue

        if status == 402 or (
            status == 429 and code_l in {"quota_exceeded", "free_tier_limit_reached"}
        ):
            # 402 = 免费额度用尽/欠费；429 quota_exceeded = 付费周期额度用尽。
            _EXHAUSTED[index] = _parse_reset_ts(data.get("reset_at"))
            if code_l == "free_tier_limit_reached":
                _EXHAUSTED[index] = float("inf")  # 一次性免费额度，不会自己恢复
            last_error = f"key#{index} quota exhausted ({code or f'HTTP {status}'})".strip()
            continue

        if status == 429:
            wait = _retry_after(resp, data)
            _RATE_UNTIL[index] = now + wait
            last_error = f"key#{index} rate limited (retry after {int(wait)}s)"
            continue

        if status == 200 and isinstance(payload, dict) and payload.get("success") is not False:
            return payload, None

        # 其余 4xx / 5xx / success=false：参数或上游问题，换 Key 也没用。
        if status == 0:
            last_error = "StayAPI empty response"
        else:
            last_error = f"StayAPI HTTP {status} {code}".strip()
            if msg:
                last_error += f": {msg[:160]}"
        return None, last_error

    return None, last_error or "all STAYAPI keys unavailable"


# ---------------------------------------------------------------------------
# 目的地解析（中文名必须挑 CITY 建议，不能拿顶层 dest_id）
# ---------------------------------------------------------------------------


def _norm_place(value: Any) -> str:
    text = " ".join(str(value or "").split()).strip().lower()
    for suffix in ("特别行政区", "特別行政區", "自治州", "自治县", "地区", "省", "市"):
        if text.endswith(suffix) and len(text) > len(suffix):
            text = text[: -len(suffix)]
    return text


def _first_label_part(label: Any) -> str:
    return _norm_place(str(label or "").split(",")[0].strip())


def _pick_city_suggestion(
    city: str, payload: dict[str, Any]
) -> dict[str, Any] | None:
    """从 lookup 的 suggestions 里挑与查询城市对得上的 CITY。"""
    wanted = _norm_place(city)
    suggestions = payload.get("suggestions")
    candidates: list[dict[str, Any]] = []
    if isinstance(suggestions, list):
        candidates = [item for item in suggestions if isinstance(item, dict)]
    if not candidates:
        # 无 suggestions 时只有顶层字段可信；仍必须是 CITY
        candidates = [payload]
    for item in candidates:
        if str(item.get("dest_type") or "").upper() != "CITY":
            continue
        dest_id = item.get("dest_id")
        if dest_id is None:
            continue
        label = str(item.get("label") or item.get("normalized_query") or "")
        first = _first_label_part(label)
        if not first:
            continue
        if wanted and first != wanted:
            continue
        return {
            "dest_id": dest_id,
            "dest_type": "CITY",
            "label": label or str(city),
        }
    return None


def lookup_booking_destination(city: str) -> tuple[dict[str, Any] | None, str | None]:
    """城市名 → Booking ``dest_id``（只认 CITY；结果进程内缓存）。"""
    name = str(city or "").strip()
    if not name:
        return None, "empty city"
    cache_key = _norm_place(name)
    hit = _DEST_CACHE.get(cache_key)
    if hit is not None:
        return copy.deepcopy(hit), None

    payload, error = _request(
        "/v1/booking/destinations/lookup",
        {"query": name, "language": "zh-cn"},
    )
    if error is not None:
        return None, error
    if not isinstance(payload, dict):
        return None, "StayAPI destination lookup returned invalid payload"
    picked = _pick_city_suggestion(name, payload)
    if picked is None:
        return None, f"StayAPI 没匹配到城市：{name}"
    _DEST_CACHE[cache_key] = picked
    return copy.deepcopy(picked), None


# ---------------------------------------------------------------------------
# 酒店搜索与解析
# ---------------------------------------------------------------------------


def _parse_amount(value: Any) -> float | None:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    return amount if amount > 0 else None


def parse_booking_hotels(
    payload: dict[str, Any],
    *,
    nights: int,
    rooms: int,
    limit: int = 5,
    min_price: int = 0,
    max_price: int = 0,
) -> tuple[list[dict[str, Any]], str]:
    """把 StayAPI ``/v1/booking/search`` 响应转成统一酒店行（CNY）。

    返回 ``(rows, search_url)``。只保留有正数 CNY 展示价的酒店；总价除晚数、
    房间数折算每晚价（四舍五入到元），并按总价从低到高排序。
    """
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    raw_hotels = data.get("hotels") if isinstance(data.get("hotels"), list) else []
    search_url = str(data.get("search_url") or payload.get("url") or "")
    stay_nights = max(1, int(nights or 1))
    stay_rooms = max(1, int(rooms or 1))

    rows: list[dict[str, Any]] = []
    for item in raw_hotels:
        if not isinstance(item, dict):
            continue
        name = " ".join(str(item.get("name") or "").split())
        if not name:
            continue
        price = item.get("price") if isinstance(item.get("price"), dict) else {}
        currency = str(price.get("currency") or "").upper()
        amount = _parse_amount(price.get("amount"))
        if amount is None or currency != "CNY":
            continue
        total = int(round(amount))
        nightly = int(round(amount / stay_nights / stay_rooms))
        if nightly <= 0:
            continue
        if min_price > 0 and nightly < min_price:
            continue
        if max_price > 0 and nightly > max_price:
            continue
        rating = item.get("rating") if isinstance(item.get("rating"), dict) else {}
        try:
            row_lat = float(item.get("latitude"))
            row_lng = float(item.get("longitude"))
        except (TypeError, ValueError):
            row_lat = row_lng = None
        row: dict[str, Any] = {
            "name": name,
            "price_per_night_cny": nightly,
            "total_price_cny": total,
            "total_includes_taxes": None,
            "free_cancellation": bool(item.get("free_cancellation")),
            "hotel_id": str(item.get("hotel_id") or ""),
            "booking_url": search_url,
            "address": str(item.get("address") or ""),
            "star_rating": item.get("star_rating"),
            "guest_rating": rating.get("score"),
            "review_count": rating.get("review_count"),
            "room_name": str(item.get("room_name") or ""),
            "currency": "CNY",
        }
        # Booking 搜索结果自带经纬度：留给 hotel_match 做坐标核验与参考价距离。
        if row_lat is not None and row_lng is not None:
            row["location"] = {"lat": row_lat, "lng": row_lng}
        rows.append(row)

    rows.sort(key=lambda row: (row["total_price_cny"], row["name"]))
    rows = rows[: max(1, int(limit or 5))]
    for idx, row in enumerate(rows, start=1):
        row["rank"] = idx
    return rows, search_url


def _rows_cache_key(
    city_key: str,
    checkin: str,
    checkout: str,
    adults: int,
    rooms: int,
    max_pages: int = 1,
    page_size: int = 100,
) -> str:
    return (
        f"{city_key}|{checkin}|{checkout}|{adults}|{rooms}"
        f"|{int(max_pages)}|{int(page_size)}"
    )


def _fetch_booking_rows(
    city: str,
    checkin: str,
    checkout: str,
    adults: int,
    rooms: int,
    max_pages: int = 1,
    page_size: int = 100,
) -> tuple[dict[str, Any] | None, str | None]:
    """解析目的地并向 Booking 搜索，返回缓存友好的原始结果（不按 limit 截断）。

    Booking 搜索默认每页只给 25 家（深圳某日共 477 家 / 20 页）：只读第一页
    会漏掉绝大多数酒店，导致附近的店永远「未找到」。这里显式带
    ``rows_per_page``（最大 100）并按 ``pagination.has_next_page`` 翻页，
    ``max_pages`` 由调用方决定查几页（普通兜底 1 页；附近核验最多 5 页）。
    """
    city_key = _norm_place(city)
    pages = clamp_int(max_pages, 1, 10, 1)
    size = clamp_int(page_size, 1, 100, 100)
    cache_key = _rows_cache_key(
        city_key, checkin, checkout, adults, rooms, pages, size
    )
    now = time.time()
    hit = _ROWS_CACHE.get(cache_key)
    if hit is not None:
        ts, cached = hit
        if now - ts <= _RESULT_TTL_S:
            _ROWS_CACHE.move_to_end(cache_key)
            return copy.deepcopy(cached), None
        _ROWS_CACHE.pop(cache_key, None)

    dest, error = lookup_booking_destination(city)
    if error is not None or dest is None:
        return None, error or "destination not found"

    raw_hotels: list[Any] = []
    search_url = ""
    retrieved_at: Any = None
    pages_fetched = 0
    for page in range(pages):
        checkpoint()
        params = {
            "dest_id": str(dest["dest_id"]),
            "dest_type": "CITY",
            "checkin": checkin,
            "checkout": checkout,
            "adults": int(adults),
            "rooms": int(rooms),
            "children": 0,
            "market": "cn",
            "language": "zh-cn",
            "currency": "CNY",
            "rows_per_page": size,
            "offset": page * size,
        }
        payload, error = _request("/v1/booking/search", params)
        if error is not None:
            if page == 0:
                return None, error
            break  # 已有前几页：翻页失败不丢整批，按已拿到的候选核验
        if not isinstance(payload, dict):
            if page == 0:
                return None, "StayAPI hotel search returned invalid payload"
            break

        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        hotels = data.get("hotels") if isinstance(data.get("hotels"), list) else []
        if not raw_hotels:
            search_url = str(data.get("search_url") or payload.get("url") or "")
            retrieved_at = payload.get("retrieved_at")
        raw_hotels.extend(hotels)
        pages_fetched += 1
        pagination = (
            data.get("pagination")
            if isinstance(data.get("pagination"), dict)
            else {}
        )
        if not hotels or not pagination.get("has_next_page"):
            break

    result = {
        "dest": dest,
        "search_url": search_url,
        "raw_hotels": raw_hotels,
        "retrieved_at": retrieved_at,
        "pages_fetched": pages_fetched,
    }
    _ROWS_CACHE[cache_key] = (now, result)
    _ROWS_CACHE.move_to_end(cache_key)
    while len(_ROWS_CACHE) > _MAX_CACHE_ENTRIES:
        _ROWS_CACHE.popitem(last=False)
    return copy.deepcopy(result), None


def search_booking_hotels(
    city: str,
    checkin: str,
    checkout: str,
    adults: int = 2,
    rooms: int = 1,
    limit: int = 5,
    min_price: int = 0,
    max_price: int = 0,
    max_pages: int = 1,
) -> tuple[dict[str, Any] | None, str | None]:
    """Booking 实时公开价（供 ``search_live_hotels`` 兜底）。

    返回 ``(result, error)``；``result`` 含 ``hotels``（已按展示总价折算与排序）、
    ``source_url``、``dest_id``、``dest_label``。日期合法性由调用方先校验。
    """
    if not str(city or "").strip():
        return None, "empty city"
    try:
        start = datetime.strptime(str(checkin), "%Y-%m-%d").date()
        end = datetime.strptime(str(checkout), "%Y-%m-%d").date()
    except ValueError:
        return None, "dates must be YYYY-MM-DD"
    nights = (end - start).days
    if nights <= 0:
        return None, "checkout must be after checkin"

    pax = clamp_int(adults, 1, 9, 2)
    room_count = clamp_int(rooms, 1, 5, 1)
    # 对外展示上限由 search_live_hotels 控制；核对分店时需要整城候选（最多 500 家）。
    lim = clamp_int(limit, 1, 500, 5)
    low = max(0, clamp_int(min_price, 0, 100000, 0))
    high = max(0, clamp_int(max_price, 0, 100000, 0))

    fetched, error = _fetch_booking_rows(
        city, start.isoformat(), end.isoformat(), pax, room_count,
        max_pages=max_pages, page_size=100,
    )
    if error is not None or fetched is None:
        return None, error or "StayAPI search failed"

    # 复用 parse：传入一个临时 payload，把缓存的 raw_hotels 包回 data 形状
    rows, search_url = parse_booking_hotels(
        {"data": {"hotels": fetched["raw_hotels"], "search_url": fetched["search_url"]}},
        nights=nights,
        rooms=room_count,
        limit=lim,
        min_price=low,
        max_price=high,
    )
    dest = fetched["dest"]
    return {
        "hotels": rows,
        "count": len(rows),
        "source_url": search_url,
        "dest_id": dest.get("dest_id"),
        "dest_label": dest.get("label") or "",
        "nights": nights,
        "adults": pax,
        "rooms": room_count,
        "min_price": low,
        "max_price": high,
        "retrieved_at": fetched.get("retrieved_at") or "",
    }, None


def hotel_meal_status(
    hotel_id: str,
    checkin: str,
    checkout: str,
    adults: int = 2,
    rooms: int = 1,
) -> str:
    """查某家 Booking 酒店在所查日期是否查到含餐房价。

    返回 ``"yes"``（存在含早餐的房价方案）/ ``"no"``（查到房价但全部不含早）/
    ``"unknown"``（无酒店 id、接口失败、无房价或字段缺失，不能下结论）。

    实测字段：``/v1/booking/hotel/rooms`` 的 ``data.rates[].breakfast_included``
    （bool）与 ``mealplan``；一次查询约 1 个 credit，按酒店+日期缓存 5 分钟。
    """
    hid = str(hotel_id or "").strip()
    if not hid.isdigit():
        return "unknown"
    pax = clamp_int(adults, 1, 9, 2)
    room_count = clamp_int(rooms, 1, 5, 1)
    cache_key = f"{hid}|{checkin}|{checkout}|{pax}|{room_count}"
    now = time.time()
    cached = _MEAL_CACHE.get(cache_key)
    if cached and now - cached[0] < _RESULT_TTL_S:
        return cached[1]
    params = {
        "hotel_id": hid,
        "adults": pax,
        "rooms": room_count,
        "children": 0,
        "checkin": str(checkin),
        "checkout": str(checkout),
        "market": "cn",
        "country_market": "cn",
        "language": "zh-cn",
        "currency": "CNY",
    }
    payload, error = _request("/v1/booking/hotel/rooms", params)
    status = "unknown"
    if error is None and isinstance(payload, dict):
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        rates = data.get("rates")
        if isinstance(rates, list) and rates:
            flags = [
                bool(r.get("breakfast_included"))
                for r in rates
                if isinstance(r, dict) and r.get("breakfast_included") is not None
            ]
            if flags:
                status = "yes" if any(flags) else "no"
    if status != "unknown":
        _MEAL_CACHE[cache_key] = (now, status)
        while len(_MEAL_CACHE) > _MAX_CACHE_ENTRIES:
            _MEAL_CACHE.popitem(last=False)
    return status
