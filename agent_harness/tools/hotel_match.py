"""附近住宿和公开报价的保守匹配。模型不能传入金额或自行配对。"""
from __future__ import annotations

import json
import re
import unicodedata

from agent_harness.registry import tool
from agent_harness.cancellation import checkpoint
from agent_harness.tools import _batch, _stayapi, _travel_cache, live_price, map as maps
from agent_harness.tools._http import err

try:
    from opencc import OpenCC
except ImportError:  # 已部署的旧环境仍可做同字形匹配
    _converter = None
else:
    _converter = OpenCC("t2s")


def _norm(text):
    text = unicodedata.normalize("NFKC", str(text or "")).translate(str.maketrans({"衞": "卫", "臺": "台"})).casefold()
    if _converter:
        text = _converter.convert(text)
    return re.sub(r"[\W_]+", "", text)


def _poi_in_city(poi, city):
    """POI 是否属于查询城市。

    腾讯的 ``ad_info.city`` 在自治州/地区是州名（如延边朝鲜族自治州），而用户查的
    是州府/县级市（延吉、大理）；这类情况再看具体地址里有没有城市名。
    """
    raw = poi.get("city")
    if not raw:
        return True
    name = _norm(raw).removesuffix("市")
    if name == city or (name and (name.startswith(city) or city.startswith(name))):
        return True
    address = _norm(poi.get("address"))
    return bool(city) and city in address


def _store_name(name, city):
    """只拆末尾的分店标签，保留 LANTING 瀾庭等主体内部的空格所连接的文字。"""
    text = unicodedata.normalize("NFKC", name).strip()
    match = re.search(r"(?:\(([^()]+店)\)|\s+([^\s()]+店))$", text)
    label = ""
    if match:
        label = _norm(match[1] or match[2]).removeprefix(city).removesuffix("店")
        text = text[:match.start()]
    return _norm(text).removeprefix(city + "市").removeprefix(city), label


def _door_address(raw):
    """腾讯会附上“(万达广场旁)”一类地标，保留楼栋、分号等实际地址信息。"""
    text = unicodedata.normalize("NFKC", raw or "").strip()
    return re.sub(r"(?<=号)\s*\([^()]*?(?:旁|附近|对面|隔壁|斜对面)\)$", "", text)


def _same_door(address, detail, city):
    """Trip 的街道排在区、市之前，腾讯通常是省市区在前。防止锦山大街与北锦山大街混淆。"""
    # 归一化会吞掉连字符，30-5 号不能与 305 号合并。
    if re.search(r"\d\s*[-－—/]\s*\d", address + " " + detail):
        return False
    address = _norm(address)
    parts = [_norm(part) for part in re.split(r"[,，]", detail)]
    street = parts[0]
    if not re.fullmatch(r".{2,}(?:街|路|道|巷|弄)[0-9]+号", street):
        return False
    if len(parts) >= 3 and parts[2].removesuffix("市") != city:
        return False
    if not address.endswith(street):
        return False
    prefix = address[:-len(street)]
    if prefix and not prefix.endswith(("省", "市", "区", "县", "镇", "乡", "街道")):
        return False
    if len(parts) >= 2 and parts[1].endswith(("区", "县")):
        district = re.search(r"([^市区县]+[区县])(?:[^区县]*街道)?$", prefix)
        if district and not district[1].endswith(parts[1]):
            return False
    return True


def _evidence(poi, row, city, *, details=None):
    """坐标接近只能佐证店名。不能用距离或品牌单独认定门店。"""
    if not _poi_in_city(poi, city):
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
        if distance > 300:
            return None
        if distance <= 40 or distance > 120:
            main, branch = _store_name(poi["name"], city)
            other, label = _store_name(row["name"], city)
            same_main = main == other and len(main) >= 4
            if distance > 120:
                # 远距离只核验有报价、有门牌号的 Trip 候选，单次附近查询最多补查两家。
                hid = str(row.get("hotel_id") or "")
                address = _door_address(poi.get("address"))
                if (not same_main or details is None or not hid
                        or not re.search(r"[街路道巷弄]\d+号$", _norm(address))
                        or not any((row.get(k) or 0) > 0 for k in ("price_per_night_cny", "total_price_cny"))):
                    return None
                if hid not in details and len(details) < 2:
                    details[hid] = live_price.trip_detail_address(hid)
                if _same_door(address, details.get(hid, ""), city):
                    return "名称主体一致，Trip.com 详情页街道及门牌号一致"
                return None
            if details is not None and same_main and branch and label and branch != label:
                short, long = sorted((branch, label), key=len)
                if len(short) >= 2 and long.startswith(short):
                    return "名称主体一致，分店标签为简称且坐标在40米内"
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
        # Booking 店名常把英文名与中文名直接拼在一起（如
        # "Atour Hotel ... Civic Center深圳福田CBD市民中心亚朵酒店"）：归一后
        # 一方是另一方的连续子串、坐标已在 120m 内且数字串一致，可认定同店。
        if min(len(a), len(b)) >= 6 and (a in b or b in a):
            return "名称包含且坐标相近"
        return None
    # Booking 通常只有地址。必须有门牌号，商圈、街道或同楼都不能单独作证。
    addr, other = _norm(poi.get("address")), _norm(row.get("address"))
    if (a == b and poi.get("city") and min(len(addr), len(other)) >= 6
            and (addr.endswith(other) or other.endswith(addr))
            and re.search(r"\d+号", other)):
        return "同名且门牌地址一致"
    return None


def _same_name(poi, row, city):
    """两家店名是否同名（忽略城市前缀、标点与繁简/大小写差异）。

    只用于「同名但坐标相隔较远」的参考价判断，不能替代坐标核验。
    """
    if not _poi_in_city(poi, city):
        return False
    left, right = _norm(poi.get("name")), _norm(row.get("name"))
    if not left or not right:
        return False
    a, b = (name.removeprefix(city + "市").removeprefix(city) for name in (left, right))
    return bool(a) and len(a) >= 3 and a == b


def _bind(results, prices, city, *, details=None):
    """任一方向有多个可能的门店都不绑定。只把已确认的报价交给模型。"""
    if prices.get("is_live") is not True or prices.get("currency") != "CNY" or prices.get("is_mock"):
        return
    rows = prices.get("hotels") or []
    candidates = {}
    reverse = {}
    source = "Booking.com" if prices.get("fallback") else "Trip.com"
    if source == "Trip.com" and details is None:
        details = {}
    for i, poi in enumerate(results):
        for j, row in enumerate(rows):
            if row.get("is_mock") or row.get("currency", "CNY") != "CNY":
                continue
            reason = _evidence(poi, row, city, details=details if source == "Trip.com" else None)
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
        poi.pop("reference_price", None)
        poi["quote"] = {
            "reason": reason, "platform_name": row["name"],
            "source": source,
            "fetched_at": prices["fetched_at"], "currency": "CNY",
            "booking_url": row.get("booking_url") or prices.get("source_url"),
            "price_per_night_cny": row.get("price_per_night_cny"),
            "total_price_cny": row.get("total_price_cny"),
            "total_includes_taxes": row.get("total_includes_taxes"),
            "hotel_id": str(row.get("hotel_id") or ""),
        }

    # 同名但坐标明显对不上的：可能是同品牌其他门店，采纳为**参考价**而非本店核验价
    for i, poi in enumerate(results):
        if poi.get("quote"):
            continue
        p_loc = poi.get("location") or {}
        best = None
        for j, row in enumerate(rows):
            if row.get("is_mock") or row.get("currency", "CNY") != "CNY":
                continue
            if not _same_name(poi, row, city):
                continue
            if not any((row.get(k) or 0) > 0 for k in ("price_per_night_cny", "total_price_cny")):
                continue
            dist = None
            loc = row.get("location")
            if loc and p_loc:
                try:
                    dist = maps._haversine_meters(
                        p_loc["lat"], p_loc["lng"], loc["lat"], loc["lng"]
                    )
                except (KeyError, TypeError, ValueError):
                    dist = None
                # 坐标很近却没通过核验（例如有歧义）：不能降级成参考价，避免认错店
                if dist is not None and dist <= 120:
                    continue
            score = dist if dist is not None else 1e12
            if best is None or score < best[0]:
                best = (score, j, dist)
        if best is None:
            continue
        _score, j, dist = best
        row = rows[j]
        poi["status"] = "已找到同名参考价"
        ref = {
            "reason": "同名但坐标相距较远，可能是同品牌其他门店，仅供参考",
            "platform_name": row["name"],
            "source": source,
            "fetched_at": prices["fetched_at"], "currency": "CNY",
            "booking_url": row.get("booking_url") or prices.get("source_url"),
            "price_per_night_cny": row.get("price_per_night_cny"),
            "total_price_cny": row.get("total_price_cny"),
            "total_includes_taxes": row.get("total_includes_taxes"),
            "hotel_id": str(row.get("hotel_id") or ""),
        }
        if dist is not None:
            ref["distance_meters"] = round(dist, 1)
        poi["reference_price"] = ref


def _keyword_query(city, poi):
    """腾讯 POI 店名 → Trip.com 关键词查询串（去公司后缀/括号，必要时补城市名）。"""
    name = str(poi.get("name") or "").strip()
    name = re.sub(r"(有限责任公司|有限公司)$", "", name)
    name = re.sub(r"[()（）\[\]【】·\u30fb|丨/\\]+", " ", name)
    name = " ".join(name.split())
    if not name:
        return ""
    return name if city in name else f"{city} {name}"


def _identity(city, poi, platform):
    return [platform, city, poi.get("poi_id"), poi["name"], poi.get("address"), poi.get("location")]


def _bind_by_hotel_name(results, prices, city_key, checkin, checkout, adults, rooms, *, details=None, target=5):
    """整城列表只有前几张卡时，对未命中的 POI 按店名定向查 Trip.com 单店页。

    先用关键词接口找 hotel_id，再用 searchType=H 的单店搜索页拿带坐标的卡片，
    最后仍交给 `_bind`/`_evidence` 做同名 + 坐标核验，不凭店名相近直接采信。
    """
    if (prices.get("blocked") or prices.get("fallback_reason") == "trip_blocked"
            or prices.get("is_mock") or "人机验证" in str(prices.get("error", ""))
            or prices.get("currency", "CNY") != "CNY"):
        return
    city_id = prices.get("city_id") or live_price.resolve_hotel_city_id(city_key)
    unmatched = [
        p for p in results
        if not p.get("quote") and p.get("status") != "无法唯一确认门店"
    ]
    if not city_id or not unmatched or sum("quote" in p for p in results) >= target:
        return
    if details is None:
        details = {}
    tried = set()

    def fetch_one(pair):
        hid, word = pair
        rows, url = live_price.search_named_hotel_rows(
            city_id, hid, word, checkin, checkout, adults, rooms
        )
        return [dict(row, booking_url=row.get("booking_url") or url)
                for row in rows if str(row.get("hotel_id")) == hid]

    def bind_batch(pairs):
        if not pairs:
            return
        tried.update(pairs)
        offers = [r for group in _batch.collect(fetch_one, pairs.items(), 10) for r in group]
        if offers:
            _bind(results, {"hotels": offers, "is_live": True, "currency": "CNY",
                            "fetched_at": live_price._now_iso()}, city_key, details=details)

    # 历史 ID 只作查询线索，每次重新核验当前报价与门店。
    cached = {}
    for poi in unmatched[:6]:
        record = _travel_cache.get("hotel", _identity(city_key, poi, "Trip.com"))
        if record and str(record.get("id", "")).isdigit():
            cached[record["id"]] = record.get("name") or poi["name"]
    bind_batch(cached)
    if sum("quote" in p for p in results) >= target:
        return
    unmatched = [p for p in unmatched if not p.get("quote") and p.get("status") != "无法唯一确认门店"][:6]
    queries = {}
    for poi in unmatched:
        query = _keyword_query(city_key, poi)
        if query:
            queries[id(poi)] = [query]
            # 平台可能只收录另一种分店名，补一次主体名联想，共用原来的浏览器批次。
            main, label = _store_name(poi["name"], city_key)
            if label and len(main.removesuffix("酒店")) >= 4:
                queries[id(poi)].append(f"{city_key} {main}")
    if not queries:
        return
    try:
        hits = live_price.keyword_hotel_candidates(
            city_id, list(dict.fromkeys(q for group in queries.values() for q in group)), checkin, checkout
        )
    except Exception:  # noqa: BLE001 —— 浏览器/接口失败不能把主流程报价打断
        return
    by_query = {}
    for hit in hits:
        if hit.get("city_id") not in (None, city_id):
            continue
        by_query.setdefault(hit.get("query"), []).append(hit)
    groups = []
    for poi in unmatched:
        candidates = {}
        for query in queries.get(id(poi), []):
            for hit in by_query.get(query, []):
                candidates.setdefault(str(hit.get("hotel_id") or ""), hit)
        groups.append(list(candidates.items())[:3])
    pairs = {}
    for rank in range(3):
        for group in groups:
            if rank < len(group):
                hid, hit = group[rank]
                if hid and hid not in tried and len(pairs) < 6:
                    pairs[hid] = hit.get("keyword") or hit["query"]
    bind_batch(pairs)


@tool(
    name="search_nearby_prices",
    description=(
        "查附近住宿的参考价，包括追问刚才附近几家多少钱。沿用同一中心、范围和类型，"
        "日期不明先问。只可引用各条 quote（本店已核验）与 reference_price"
        "（同名但坐标相距较远的参考价，可能是连锁分店），未匹配不得从整城结果补价。"
        "用户提到餐饮时传 meal='info'（每店标注 meal：yes/no/unknown），"
        "明确要求提供餐食/含早时传 meal='require'（只保留 meal=yes 的店）。"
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
            "prefer_priced": {"type": "boolean", "default": False,
                              "description": "仅首次推荐并询价时为 true。最近、指定或追问原店时为 false。"},
            "poi_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 5,
                        "description": "追问原店时按原顺序传地图 poi_id，只返回这些店。"},
            "hotel_name": {"type": "string", "description": "用户点名且没有 poi_id 时的门店全名，含分店。"},
            "meal": {
                "type": "string",
                "enum": ["none", "info", "require"],
                "default": "none",
                "description": (
                    "餐食：none=不查（默认）；info=标注是否提供（yes/no/unknown）；"
                    "require=只要提供餐食（meal=yes）的酒店"
                ),
            },
        },
        "required": ["city", "center", "checkin", "checkout"],
    },
)
def search_nearby_prices(city, center, checkin, checkout, keyword="酒店", radius=1000,
                         limit=3, adults=2, rooms=1, meal="none", prefer_priced=False, poi_ids=None,
                         hotel_name=""):
    if type(limit) is not int or not 1 <= limit <= 5:
        return err("请指定 1 到 5 家住宿。")
    if poi_ids is not None and (not isinstance(poi_ids, list) or not 1 <= len(poi_ids) <= 5
                                or not all(isinstance(i, str) and i.strip() for i in poi_ids)):
        return err("请提供原门店的地图编号。")
    if not isinstance(hotel_name, str) or (hotel_name and (not _norm(hotel_name) or poi_ids)):
        return err("请用原门店编号或门店全名指定酒店，不要同时传两者。")
    recommend = prefer_priced is True and not poi_ids and not hotel_name
    city_key = _norm(city).removesuffix("市")
    if not city_key or city_key.isdigit() or not isinstance(center, str) or not center.strip():
        return err("请提供城市和附近检索的中心点。")
    if keyword not in ("住宿", *maps._STAY_TYPES):
        return err("请指定住宿类型。")
    if not (type(adults) is int and 1 <= adults <= 9 and type(rooms) is int and 1 <= rooms <= 5):
        return err("请核实人数及房间数。")
    meal = str(meal or "none").strip().lower()
    if meal not in ("none", "info", "require"):
        return err("meal 参数只能是 none / info / require。")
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
                                          radius=radius, limit=limit, _price_pool=recommend or bool(poi_ids or hotel_name)))
    results = nearby.get("results")
    if not results:
        return json.dumps(nearby, ensure_ascii=False)
    if hotel_name:
        results = [p for p in results if _same_name(p, {"name": hotel_name}, city_key)]
        if len(results) != 1:
            return err("附近未能唯一确认指定门店，请核对分店名或地址，不能换店。")
        limit = 1
    if poi_ids:
        indexed = {p.get("poi_id"): p for p in results}
        results = [indexed[i] for i in dict.fromkeys(poi_ids) if i in indexed]
        nearby["missing_count"] = len(set(poi_ids)) - len(results)
        if not results:
            return err("没有找到原门店，不能用其他酒店替代。")
        limit = len(results)
    if recommend:
        results = [p for p in results if _poi_in_city(p, city_key)]
    if not results or any(p.get("city") and not _poi_in_city(p, city_key) for p in results):
        return err("地图结果与查询城市不一致，请核实城市和中心点。")
    for poi in results:
        poi["status"] = "暂未查到对应报价"

    if meal != "none":
        # 餐食状态要用 Booking 的 hotel_id 查 rooms 接口，所以这条路直接走 StayAPI
        book_json, _ = live_price._stayapi_fallback_json(
            city_key, city_id=None, checkin=checkin, checkout=checkout,
            nights=nights, adults=adults, rooms=rooms, limit=500, min_price=0, max_price=0,
            reason="meal_lookup", max_pages=5,
        )
        if book_json:
            prices = json.loads(book_json)
        else:
            prices = json.loads(
                live_price._hotel_search(city_key, checkin, checkout, adults, rooms, 200)
            )
    else:
        prices = json.loads(
            live_price._hotel_search(city_key, checkin, checkout, adults, rooms, 200)
        )
    checkpoint()
    details = {}
    _bind(results, prices, city_key, details=details)
    target = limit if recommend else len(results)
    if meal == "none" or (meal == "info" and not prices.get("fallback")):
        _bind_by_hotel_name(results, prices, city_key, checkin, checkout, adults, rooms,
                            details=details, target=target)
    checkpoint()
    if meal == "none" and prices.get("hotels") and not prices.get("fallback") and sum("quote" in p for p in results) < target:
        extra, _ = live_price._stayapi_fallback_json(
            city_key, city_id=prices.get("city_id"), checkin=checkin, checkout=checkout,
            nights=nights, adults=adults, rooms=rooms, limit=500, min_price=0, max_price=0,
            reason="unmatched_nearby", max_pages=5,
        )
        if extra:
            _bind(results, json.loads(extra), city_key)

    for poi in results:
        quote = poi.get("quote")
        if quote and quote.get("hotel_id"):
            _travel_cache.put("hotel", _identity(city_key, poi, quote["source"]),
                              {"id": quote["hotel_id"], "name": quote["platform_name"],
                               "checked_at": quote["fetched_at"]}, 30 * 86400)
    nearby["pool_count"] = len(results)
    nearby["pool_matched"] = sum("quote" in p for p in results)
    if recommend:
        results.sort(key=lambda p: "quote" not in p)
    if meal != "none":
        confirmed_meals = 0
        for poi in results if meal == "require" else results[:limit]:
            # 同名分店的含早状态不能用来筛选本店。
            info = poi.get("quote") or {}
            hid = str(info.get("hotel_id") or "")
            if info.get("source") == "Booking.com" and hid.isdigit():
                poi["meal"] = _stayapi.hotel_meal_status(
                    hid, checkin, checkout, adults=adults, rooms=rooms
                )
                if poi["meal"] == "yes":
                    confirmed_meals += 1
                    if meal == "require" and confirmed_meals >= limit:
                        break
            else:
                poi["meal"] = "unknown"
        if meal == "require":
            kept = [p for p in results if p.get("meal") == "yes"]
            nearby["meal_filtered"] = True
            nearby["filtered_out"] = len(results) - len(kept)
            nearby["results"] = kept
            nearby["count"] = len(kept)
            results = kept

    if prices.get("error"):
        for poi in results:
            if not poi.get("quote") and not poi.get("reference_price"):
                poi["status"] = "本次报价查询失败"
    results = results[:limit]
    nearby.update(results=results, count=len(results), limit=limit, prefer_priced=recommend)
    note = (
        "按直线距离列出，每条带 address 具体地址（为空则省略，不能编造）。"
        "仅 quote 可报本店已核验的公开参考价，reference_price 是同名但坐标相距较远的参考价"
        "（可能是连锁分店，必须说明参考性质，不能当成本店确认报价），"
        "两者都没有就如实说可能是平台暂时没收录、没找到报价，不代表无房，禁止补价。"
        "优先报 total_price_cny 全程总价，含税标记只适用于总价，不能说每晚展示价已含税。"
    )
    if meal != "none":
        note += (
            "每条的 meal 为是否提供餐食：yes=是、no=否、unknown=不确定，不能编造。"
        )
        if meal == "require":
            note += "已按用户要求只保留 meal=yes 的酒店；没有剩余就如实说明没查到提供餐食的酒店。"
    if recommend or poi_ids:
        order = "优先推荐有本店报价的酒店，同组按距离排序。" if recommend else "按原门店顺序列出。"
        note = order + note.replace("按直线距离列出，", "")
    if nearby.get("missing_count"):
        note += "部分原门店本次未找到，请说明缺失数量，不要换店。"
    nearby.update(
        checkin=checkin, checkout=checkout, adults=adults, rooms=rooms, nights=nights,
        matched_count=sum("quote" in p for p in results),
        reference_count=sum("reference_price" in p for p in results),
        table_stage="quoted",
        meal_mode=meal,
        note=note + ("地图不保证覆盖整个范围。" if nearby["auto_extend"] else ""),
    )
    return json.dumps(nearby, ensure_ascii=False)
