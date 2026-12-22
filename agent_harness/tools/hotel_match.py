"""附近住宿和公开报价的保守匹配。模型不能传入金额或自行配对。"""
from __future__ import annotations

import json
import re
import unicodedata

from agent_harness.registry import tool
from agent_harness.tools import live_price, map as maps
from agent_harness.tools._http import err

try:
    from opencc import OpenCC
except ImportError:  # 已部署的旧环境仍可做同字形匹配
    _converter = None
else:
    _converter = OpenCC("t2s")


def _norm(text):
    text = unicodedata.normalize("NFKC", str(text or "")).casefold()
    if _converter:
        text = _converter.convert(text)
    return re.sub(r"[\W_]+", "", text)


def _evidence(poi, row, city):
    """坐标接近只能佐证店名。不能用距离或品牌单独认定门店。"""
    if poi.get("city") and _norm(poi["city"]).removesuffix("市") != city:
        return None
    left, right = _norm(poi["name"]), _norm(row.get("name"))
    if not left or not right:
        return None
    # 去掉城市前缀、标点，保留分店、品牌等级和数字。
    a, b = (name.removeprefix(city + "市").removeprefix(city) for name in (left, right))
    if not a or not b or re.findall(r"\d+", a) != re.findall(r"\d+", b):
        return None
    loc = row.get("location")
    if loc:
        p = poi["location"]
        distance = maps._haversine_meters(p["lat"], p["lng"], loc["lat"], loc["lng"])
        if distance > 120:
            return None
        if a == b and len(a) >= 3:
            return "同名且坐标相近"
        # 只容许顺序变化或不影响身份的省略，不接受相似字替换（东站/西站）。
        x, y = (s.replace(city, "").replace("酒店", "").removesuffix("店") for s in (a, b))
        if distance <= 60 and min(len(x), len(y)) >= 5:
            if x == y:
                return "名称主体一致且坐标相近"
            if any(x == y[i:] + y[:i] for i in range(1, len(y))):
                return "品牌与分店顺序不同，坐标相近"
        return None
    # Booking 通常只有地址。必须有门牌号，商圈、街道或同楼都不能单独作证。
    addr, other = _norm(poi.get("address")), _norm(row.get("address"))
    if (a == b and poi.get("city") and min(len(addr), len(other)) >= 6
            and (addr.endswith(other) or other.endswith(addr))
            and re.search(r"\d+号", other)):
        return "同名且门牌地址一致"
    return None


def _bind(results, prices, city):
    """任一方向有多个可能的门店都不绑定。只把已确认的报价交给模型。"""
    if prices.get("is_live") is not True or prices.get("currency") != "CNY" or prices.get("is_mock"):
        return
    rows = prices.get("hotels") or []
    candidates = {}
    reverse = {}
    for i, poi in enumerate(results):
        for j, row in enumerate(rows):
            if row.get("is_mock") or row.get("currency", "CNY") != "CNY":
                continue
            reason = _evidence(poi, row, city)
            if reason:
                candidates.setdefault(i, []).append((j, reason))
                reverse.setdefault(j, []).append(i)
    for i, hits in candidates.items():
        poi = results[i]
        if poi.get("quote"):
            continue
        if len(hits) != 1 or len(reverse[hits[0][0]]) != 1:
            poi["status"] = "无法唯一确认门店"
            continue
        j, reason = hits[0]
        row = rows[j]
        if not any((row.get(k) or 0) > 0 for k in ("price_per_night_cny", "total_price_cny")):
            continue
        poi["status"] = "已匹配"
        poi["quote"] = {
            "reason": reason, "platform_name": row["name"],
            "source": "Booking.com" if prices.get("fallback") else "Trip.com",
            "fetched_at": prices["fetched_at"], "currency": "CNY",
            "booking_url": row.get("booking_url") or prices.get("source_url"),
            "price_per_night_cny": row.get("price_per_night_cny"),
            "total_price_cny": row.get("total_price_cny"),
            "total_includes_taxes": row.get("total_includes_taxes"),
        }


@tool(
    name="search_nearby_prices",
    description=(
        "查附近住宿的参考价，包括追问刚才附近几家多少钱。沿用同一中心、范围和类型，"
        "日期不明先问。只可引用各条 quote，未匹配不得从整城结果补价。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "city": {"type": "string", "description": "所在城市的中文名，如深圳"},
            "center": {"type": "string", "description": "具体地点全名或已知的 GCJ-02 纬度,经度"},
            "checkin": {"type": "string", "description": "入住 YYYY-MM-DD"},
            "checkout": {"type": "string", "description": "离店 YYYY-MM-DD"},
            "keyword": {"type": "string", "enum": ["住宿", *maps._STAY_TYPES], "default": "酒店"},
            "radius": {"type": "integer", "description": "直线距离上限，米", "default": 1000},
            "limit": {"type": "integer", "minimum": 1, "maximum": 5, "default": 3},
            "adults": {"type": "integer", "default": 2},
            "rooms": {"type": "integer", "default": 1},
        },
        "required": ["city", "center", "checkin", "checkout"],
    },
)
def search_nearby_prices(city, center, checkin, checkout, keyword="酒店", radius=1000,
                         limit=3, adults=2, rooms=1):
    city_key = _norm(city).removesuffix("市")
    if not city_key or city_key.isdigit() or not isinstance(center, str) or not center.strip():
        return err("请提供城市和附近检索的中心点。")
    if keyword not in ("住宿", *maps._STAY_TYPES):
        return err("请指定住宿类型。")
    if not (type(adults) is int and 1 <= adults <= 9 and type(rooms) is int and 1 <= rooms <= 5):
        return err("请核实人数及房间数。")
    try:
        first = live_price._parse_date(checkin, "checkin")
        nights = (live_price._parse_date(checkout, "checkout") - first).days
        if first < live_price._china_today() or not 1 <= nights <= 30:
            return err("请确认入住日不早于今天且入住 1 至 30 晚。")
    except (TypeError, ValueError):
        return err("请提供有效的入住和离店日期。")
    # 单纯地理编码会丢分店名，先限定城市查 POI。追问沿用已有坐标。
    coords = maps._tencent.parse_lat_lng(center.strip())
    if coords:
        lat, lng = coords
        label = center
    else:
        origin = maps._resolve_by_city(center.strip(), city_key, "center")
        if not origin:
            return err("无法确认搜索中心，请提供更完整的地名或坐标。")
        lat, lng = origin["location"]["lat"], origin["location"]["lng"]
        label = origin["name"]
    nearby = json.loads(maps.search_nearby(keyword, lat=lat, lng=lng, city=label,
                                          radius=radius, limit=limit))
    results = nearby.get("results")
    if not results:
        return json.dumps(nearby, ensure_ascii=False)
    if any(p.get("city") and _norm(p["city"]).removesuffix("市") != city_key for p in results):
        return err("地图结果与查询城市不一致，请核实城市和中心点。")
    for poi in results:
        poi["status"] = "暂未查到对应报价"
    prices = json.loads(live_price._hotel_search(city_key, checkin, checkout, adults, rooms, 200))
    _bind(results, prices, city_key)
    if prices.get("hotels") and not prices.get("fallback") and any("quote" not in p for p in results):
        extra, _ = live_price._stayapi_fallback_json(
            city_key, city_id=prices.get("city_id"), checkin=checkin, checkout=checkout,
            nights=nights, adults=adults, rooms=rooms, limit=200, min_price=0, max_price=0,
            reason="unmatched_nearby",
        )
        if extra:
            _bind(results, json.loads(extra), city_key)
    if prices.get("error"):
        for poi in results:
            poi["status"] = "本次报价查询失败"
    nearby.update(
        checkin=checkin, checkout=checkout, adults=adults, rooms=rooms, nights=nights,
        matched_count=sum("quote" in p for p in results),
        note="按直线距离列出。仅 quote 可报公开参考价，注明来源、时间、链接，以预订页为准。"
             "优先报 total_price_cny 全程总价，含税标记只适用于总价，不能说每晚展示价已含税。"
             "其余照写 status，不代表无房，禁止补价。"
             + ("地图不保证覆盖整个范围。" if nearby["auto_extend"] else ""),
    )
    return json.dumps(nearby, ensure_ascii=False)
