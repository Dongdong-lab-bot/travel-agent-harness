"""``plan_intercity`` 工具：跨城大交通（高铁 / 航班）的**门到门**规划。

## 为什么单独一个工具，而不是给 ``plan_route`` 加两个 mode

``plan_route`` 问的是"这两点之间多远、多久"，数据来自地图厂商的路线库；
它**没有铁路时刻表，也没有航班**。跨城要回答的是另一个问题：

    从「世界之窗」到「北京故宫」，几点从家出发、去哪个站、坐哪趟车、
    几点到、到了之后怎么进城 —— 中间还要留出进站/安检的时间。

这需要的三样东西地图厂商都给不了：12306 的车次与时刻、机场的位置、
以及"赶得上吗"这句判断。所以单开一个工具，让职责与数据源都对齐。

## 数据从哪来（全部是已有工具，不新接数据源）

| 用途 | 来源 | 已有实现 |
|---|---|---|
| 车次、时刻、余票、票价 | 12306 官方 | ``train.search_train`` |
| 两端城市 | 腾讯逆地址解析（``geocoder/v1`` 不给坐标那段） | ``_geo.reverse_geocode`` |
| 车站 / 机场的坐标 | 腾讯地理编码 / 地点检索 | ``_geo.geocode`` / ``_geo.poi_search`` |
| 两端市内接驳 | 腾讯公交逐段几何 | ``_geo.transit_path`` |
| 机票参考价（可选） | 南航官网促销位 | ``flight.flight_deals`` |

## 三条口径

1. **铁路段是真实数据，航班段是估算**。12306 给得出车次、发到时刻、历时，
   航班工具只给促销价、**没有具体班次** —— 所以航班的时间字段一律为 ``null``
   并带 ``estimated: true``，绝不编一个"08:20 起飞"。
2. **城际段只连直线，不画铁轨**。铁路与航路的几何不在任何一家的能力里，
   强行折线只会在两城之间抖出锯齿。地图上正确的是"从深圳北到北京西"这条
   虚线，两端各接一段真实市内路线。
3. **赶不上的话必须说出来**。``timing.feasible`` 由"接驳耗时 + 进站提前量 +
   缓冲"倒推，为 ``False`` 时 ``note`` 会写明最晚该几点出发。**不许把赶不上
   算成赶得上** —— 用户会照着这个时间出门。
"""

from __future__ import annotations

import json
import math
import threading
import time
from datetime import date as _date
from datetime import datetime, timedelta
from typing import Any

from agent_harness.registry import tool
from agent_harness.tools import _geo, _tencent, train
from agent_harness.tools._http import build_session, err

__all__ = [
    "build_trip",
    "plan_intercity",
    "INTERCITY_MODES",
    "CHECK_IN_MINUTES",
    "BUFFER_MINUTES",
    "haversine_km",
    "parse_hhmm",
    "RailError",
]

#: 这个工具只认这两种。市内出行请继续用 ``plan_route``。
INTERCITY_MODES: tuple[str, ...] = ("rail", "flight", "auto")

#: 模式别名：模型会写"高铁""动车""飞机"，都要能命中。
_MODE_ALIASES: dict[str, str] = {
    "rail": "rail", "train": "rail", "hsr": "rail", "highspeed": "rail",
    "high-speed": "rail", "高铁": "rail", "动车": "rail", "火车": "rail", "铁路": "rail",
    "flight": "flight", "plane": "flight", "air": "flight", "fly": "flight",
    "飞机": "flight", "航班": "flight", "机票": "flight",
    "auto": "auto", "any": "auto", "": "auto",
}

#: 到站后到发车的**最小提前量**（分钟）。高铁 30 分钟够取票/安检/找站台；
#: 航班国内线按 90 分钟（值机 + 安检 + 走到登机口）。
CHECK_IN_MINUTES: dict[str, int] = {"rail": 30, "flight": 90}

#: 路上波动缓冲。公交接驳的耗时是"畅通情况"，实际会抖，留 15 分钟。
BUFFER_MINUTES = 15

#: 这一段跨城**多长才值得坐飞机**（直线公里）。
#: 1200 km 以下高铁门到门通常更快（含两端进出城），以上航班优势明显。
FLIGHT_MIN_KM = 1200.0

#: 航班巡航速度（km/h）与起降附加时间（分钟）。**只用于估算**，不冒充时刻。
CRUISE_KMH = 750.0
TAKEOFF_LANDING_MINUTES = 30

#: 计算结果的缓存（秒）。同一段跨城在一次会话里会被模型与地图各问一次，
#: 12306 有限流（0.4 秒/次），缓存能省掉一半请求。
CACHE_TTL = 600.0
_MAX_CACHE = 64

#: 12306 偶发空表时的二次查询间隔（秒）。
EMPTY_RETRY_DELAY = 0.8

_cache_lock = threading.Lock()
_cache: dict[tuple, dict[str, Any]] = {}

#: 地点检索的每日额度很小（腾讯 200/日、百度 100/日，都是最紧的一口井），
#: 机场/车站这类"全国不变"的坐标必须长缓存。这里单独一张表，不跟行程结果一起过期。
_place_lock = threading.Lock()
_place_cache: dict[str, dict[str, Any] | None] = {}


class RailError(Exception):
    """12306 这一层给不出结果。``reason`` 是机器可读的分类。

    ``extra`` 装附加给模型的字段（如 ``city_transfer_available`` / ``ask_user``）：
    售罄不是单纯的错误，还要告诉模型下一步该问用户什么。
    """

    def __init__(self, reason: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.extra = extra


# --------------------------------------------------------------------------- #
# 纯函数（可离线测试）
# --------------------------------------------------------------------------- #


def haversine_km(a: dict[str, float], b: dict[str, float]) -> float:
    """两点球面距离（公里）。跨城用直线估算足够，**不做路网修正**。"""
    lat1, lng1 = math.radians(a["lat"]), math.radians(a["lng"])
    lat2, lng2 = math.radians(b["lat"]), math.radians(b["lng"])
    dlat, dlng = lat2 - lat1, lng2 - lng1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return 2 * 6371.0 * math.asin(min(1.0, math.sqrt(h)))


def parse_hhmm(text: Any) -> int | None:
    """``"07:55"`` -> 475（分钟）；``"8:5"`` / ``"8"`` 也认。无效返回 ``None``。

    只认 ``HH[:MM]`` 两段。多出来的段（``"12:30:00"`` 这种带秒的）一律判无效 ——
    这个函数被用来解析**发车时刻**，把秒当成"没写"往下传，会把 12:30 和 12:30:59
    当成同一个点，而用户的判断依据正是这几分钟。
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    parts = raw.split(":")
    if len(parts) > 2:
        return None
    try:
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
    except (TypeError, ValueError):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def fmt_hhmm(minutes: int) -> str:
    """分钟 -> ``HH:MM``（超过 24 小时按 24 取模，并由调用方标注"次日"）。"""
    minutes = int(minutes) % (24 * 60)
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _duration_minutes(text: Any) -> int | None:
    """12306 的 ``"08:32"``（历时）-> 512 分钟。"""
    value = parse_hhmm(text)
    return value


def resolve_mode(mode: Any) -> str | None:
    """模式别名 -> ``rail`` / ``flight`` / ``auto``；不认识返回 ``None``。"""
    key = str(mode or "").strip().lower().replace(" ", "")
    return _MODE_ALIASES.get(key)


#: 逆地理编码给的是"深圳市"，12306 的站名字典里是"深圳"。
_CITY_SUFFIXES = ("特别行政区", "自治州", "地区", "盟", "市", "省", "自治区")


def city_short(name: Any) -> str:
    """``"深圳市"`` -> ``"深圳"``；``"北京市"`` -> ``"北京"``。"""
    text = str(name or "").strip()
    for suffix in _CITY_SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix):
            return text[: -len(suffix)]
    return text


# --------------------------------------------------------------------------- #
# 地理与站点
# --------------------------------------------------------------------------- #


def _fmt_point(point: dict[str, float]) -> str:
    return f"{point['lat']:.6f},{point['lng']:.6f}"


def _city_of(point: dict[str, float]) -> str:
    """坐标 -> 短城市名。失败返回空串（调用方不许瞎猜）。"""
    payload, request_error = _geo.reverse_geocode(point["lat"], point["lng"])
    if request_error or payload is None:
        return ""
    message, _hint = _geo.check_status(payload)
    if message:
        return ""
    return city_short((payload.get("result") or {}).get("city"))


def _place_point(name: str, city: str = "") -> dict[str, Any] | None:
    """车站/机场名 -> ``{name, lat, lng}``（带长缓存）。"""
    key = f"{city}|{name}"
    with _place_lock:
        if key in _place_cache:
            cached = _place_cache[key]
            return dict(cached) if cached else None

    result = _lookup_place(name, city)
    with _place_lock:
        if len(_place_cache) > 256:
            _place_cache.clear()
        _place_cache[key] = result
    return dict(result) if result else None


def _lookup_place(name: str, city: str) -> dict[str, Any] | None:
    """先地理编码，再用"城市内地点检索"兜底。

    顺序是实测定的：``geocode("深圳北站")`` 一次就落在 22.615,114.035（车站广场），
    而地点检索容易返回"深圳北站-东广场""深圳北站(地铁)"这类附属点。
    只有地理编码落空时才去检索 —— 那一次多花的额度是必要的。
    """
    payload, request_error = _geo.geocode(name)
    if not request_error and payload is not None:
        if not _geo.check_status(payload)[0]:
            location = (payload.get("result") or {}).get("location") or {}
            lat, lng = location.get("lat"), location.get("lng")
            if lat is not None and lng is not None:
                return {"name": name, "lat": float(lat), "lng": float(lng)}

    if not city:
        return None
    payload, request_error = _geo.poi_search(name, f"region({city},0)", page_size=5)
    if request_error or payload is None or _geo.check_status(payload)[0]:
        return None
    for item in payload.get("data") or []:
        location = item.get("location") or {}
        lat, lng = location.get("lat"), location.get("lng")
        if lat is None or lng is None:
            continue
        return {"name": str(item.get("title") or name), "lat": float(lat), "lng": float(lng)}
    return None


#: 机场 POI 的排除词。按"机场"做地点检索时，排在前面的一堆**不是机场本身**：
#: "机场东地铁站""机场公交站"，还有"XX 国际机场 T3 航站楼-国内出发"和
#: "XX 机场城市航站楼(草桥站)" —— 城市航站楼甚至在市区几十公里外，拿它当端点会画错。
#: 这张表是**按关键词筛**的，与哪家 provider 无关，换源不用改。
_NOT_AIRPORT = (
    "地铁", "公交", "巴士", "停车场", "高速", "入口", "出口", "酒店", "宾馆",
    "航站楼", "城市航站楼", "出发", "到达", "码头", "货运",
)


def pick_airport(city: str, near: dict[str, float]) -> dict[str, Any] | None:
    """城市 -> **离 ``near`` 最近的那个机场**（一城多场时用它决定虹桥还是浦东）。"""
    if not city:
        return None

    payload, request_error = _geo.poi_search("机场", f"region({city},0)", page_size=20)
    if request_error or payload is None or _geo.check_status(payload)[0]:
        return None

    best: tuple[float, dict[str, Any]] | None = None
    for item in payload.get("data") or []:
        name = str(item.get("title") or "").strip()
        category = str(item.get("category") or "")
        if not name or "机场" not in name:
            continue
        if any(word in name for word in _NOT_AIRPORT):
            continue
        # 类别里带"机场"的更可信；不带也不算错（百度 tagging 不稳定）
        location = item.get("location") or {}
        lat, lng = location.get("lat"), location.get("lng")
        if lat is None or lng is None:
            continue
        point = {"lat": float(lat), "lng": float(lng)}
        distance = haversine_km(near, point)
        # "国际机场"优先一档：城市里常有"XX 通用机场"（飞不了干线）
        penalty = 0.0 if "国际机场" in name else 15.0
        if "机场" in category:
            penalty -= 5.0
        score = distance + penalty
        if best is None or score < best[0]:
            best = (score, {"name": name, "lat": point["lat"], "lng": point["lng"]})
    return best[1] if best else None


def _station_place_name(name: str) -> str:
    """``"深圳北"`` -> ``"深圳北站"``；已经带"站"的原样返回。

    12306 的站名一律不带"站"，而地理编码对"深圳北站"的命中率明显更高
    （"深圳北"会被解析到深圳北站的地铁口或片区）。
    """
    text = str(name or "").strip()
    return text if text.endswith("站") else f"{text}站"


def _station_candidates(index: dict[str, Any], city: str) -> list[str]:
    """城市 -> 该城市的站名列表（12306 字典第 7 字段）。"""
    by_city: dict[str, list[str]] = index.get("by_city") or {}
    names = by_city.get(city) or []
    if names:
        return list(names)
    # 少数城市在字典里带"市"或写法不同，退一步做"城市名是站名前缀"的匹配
    return sorted(name for name in index.get("by_name") or {} if name.startswith(city))


def _core_stations(city: str, names: list[str]) -> list[str]:
    """只留"主城站"：站名等于城市名或以城市名开头。

    12306 的 by_city 会把**下辖县市**的站也算进这座城市 —— 实测"遵义"是
    ``[桐梓北, 桐梓东, 遵义, 遵义西, 娄山关南, 乌江寨]``，排第一的是桐梓北。
    以前直接拿 ``names[0]`` 当查询站、也拿整张表当"到达候选"，结果
    ``贵阳北站 → 遵义站`` 会挑出一趟开往**桐梓东**的车（不属于遵义主城），
    地图上就变成 贵阳东→桐梓东 + 再接一段到遵义（2026-12-24 实测）。
    主城站一个都没有时才退回全表，不猜。
    """
    core = [name for name in names if name == city or name.startswith(city)]
    return core or list(names)


def _named_station(place_name: Any, names: list[str]) -> str:
    """端点名写着具体站（``"贵阳北站"``）时，把它认成候选里的那座站。

    认不出来（餐厅名、景点名、城市名）返回空串 —— 只有**以"站"结尾且去掉"站"
    正好是候选站名**才算，避免"深圳技术大学"因为含"深圳"被当成深圳站。
    """
    raw = str(place_name or "").strip()
    if not raw.endswith("站"):
        return ""
    base = raw[:-1].strip()
    return base if base in names else ""


def _train_query(
    from_station: str, to_station: str, date_text: str, limit: int = 20,
    earliest_depart: str = "",
) -> list[dict[str, Any]]:
    """调一次 12306，把工具返回的 JSON 拆成车次列表。

    **不重复实现抓取**：站名字典、Cookie、限流、错误页识别都在 ``train`` 里，
    这里只负责"挑哪一趟"。12306 的余票查询会做**同城扩展**（查"深圳北→北京西"
    也会返回"福田→北京西"的车），所以一次查询就能覆盖整座城市。

    ``earliest_depart`` 必须透传给 ``search_train``：它先按出发时间过滤、再截断到
    ``limit``；反过来（只拿最早 20 趟回来再筛）会让 11:30 之后的车全部落到第 20 趟
    之外，明明有车却报"没有直达"（2026-12-24 贵阳北→毕节实测）。
    """
    raw = train.search_train(
        from_station, to_station, date_text,
        max_results=limit, earliest_depart=earliest_depart,
    )
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        raise RailError("bad_response", "12306 返回了无法解析的内容") from None

    if payload.get("error"):
        reason = "no_service"
        message = str(payload.get("error") or "")
        low = message.lower()
        if "booking window" in low:
            reason = "date_out_of_window"
        elif "in the past" in low:
            reason = "date_in_past"
        elif "unreachable" in low or "network" in low:
            reason = "network_error"
        raise RailError(reason, message)

    trains = payload.get("trains") or []
    if not isinstance(trains, list):
        raise RailError("bad_response", "12306 返回的车次列表格式异常")
    return [item for item in trains if isinstance(item, dict)]


#: 只考虑高铁/动车/城际。普速（K/T/Z）跨城动辄 20 小时，与"赶得上"是两回事；
#: 而且它们停的是深圳东/北京丰台这种站，图上连起来会误导。
_FAST_PREFIX = ("G", "D", "C")

#: 优先选的发车时段（旅行常规：上午出发，下午到）。找不到才退到全天最早。
_PREFERRED_DEPART = (7 * 60, 11 * 60)


#: 用户口中的席别写法 -> 12306 ``seats`` 字典里的键名。
#: "查二等座的票" 时只认二等座有票，一等座有票不能顶替。
_SEAT_ALIASES: dict[str, str] = {
    "二等": "二等座", "二等座": "二等座", "2等": "二等座", "2等座": "二等座",
    "second": "二等座", "secondclass": "二等座", "second_class": "二等座", "2nd": "二等座",
    "一等": "一等座", "一等座": "一等座", "1等": "一等座", "1等座": "一等座",
    "first": "一等座", "firstclass": "一等座", "first_class": "一等座", "1st": "一等座",
    "商务": "商务座", "商务座": "商务座", "business": "商务座",
    "特等座": "特等座", "优选一等座": "优选一等座",
    "无座": "无座", "站票": "无座",
    "硬座": "硬座", "软座": "软座",
    "硬卧": "硬卧", "软卧": "软卧", "高级软卧": "高级软卧",
    "动卧": "动卧", "一等卧": "一等卧", "二等卧": "二等卧",
}


def normalize_seat_type(text: Any) -> str:
    """把用户说的席别归一成 12306 席别名；空/不认识返回空串（不限席别）。"""
    raw = str(text or "").strip().lower().replace(" ", "").replace("票", "")
    return _SEAT_ALIASES.get(raw, "")


def _seat_value_available(value: Any) -> bool:
    """单个席别余票字段是否有票：「有」或正整数算有票，「无」/0/候补算没票。"""
    text = str(value or "").strip()
    if not text or text == "无":
        return False
    if text == "有":
        return True
    try:
        return int(text) > 0
    except ValueError:
        # 「候补」等非数字标记不算有票
        return False


def has_available_seat(item: dict[str, Any], seat_type: str = "") -> bool:
    """这趟车是否还有票；指定 ``seat_type`` 时只看那一个席别。

    12306 的 ``seats`` 里「无」= 售罄，「有」或正整数 = 有票；空串表示该席别不存在。
    节假日直达车常整列售罄（``{"二等座": "无", "一等座": "无"}``），
    以前 ``pick_train`` 只看车次前缀和站名，会把买不到票的车当可行方案返回。
    缺 ``seats`` 字段时按有票处理（兼容内部桩与异常返回），不误杀。
    """
    seats = item.get("seats")
    if not isinstance(seats, dict) or not seats:
        return True
    want = normalize_seat_type(seat_type)
    if want:
        return _seat_value_available(seats.get(want))
    return any(_seat_value_available(value) for value in seats.values())


def _sold_out_only(
    trains: list[dict[str, Any]],
    from_names: list[str],
    to_names: list[str],
    depart_after: int | None,
    seat_type: str = "",
) -> bool:
    """查到的可坐车次是否全都因为余票售罄被剔除（而不是压根没有车）。"""
    from_set, to_set = set(from_names), set(to_names)
    fast = [
        item
        for item in trains
        if str(item.get("train_no") or "")[:1].upper() in _FAST_PREFIX
        and (not from_set or item.get("from_station") in from_set)
        and (not to_set or item.get("to_station") in to_set)
        and (
            depart_after is None
            or (parse_hhmm(item.get("depart_time")) or 0) >= depart_after
        )
    ]
    return bool(fast) and all(not has_available_seat(item, seat_type) for item in fast)


def pick_train(
    trains: list[dict[str, Any]],
    from_names: list[str],
    to_names: list[str],
    depart_after: int | None = None,
    prefer_code: str = "",
    seat_type: str = "",
) -> dict[str, Any] | None:
    """从车次列表里挑一趟"能坐的"。

    筛选顺序（每一步都写下来，因为任何一步反过来都会选出怪结果）：

    1. 只要 G/D/C，且按 ``seat_type``（有指定就只看该席别，否则任一席别）有票；
    2. 上车站/下车站必须落在两端的**候选集合**里（同城扩展会带回邻站的车）；
    3. 若给了 ``prefer_code``（模型已经选定的那趟），命中就原样返回；
    4. 若给了 ``depart_after``，丢掉更早的；
    5. 优先 07:00–11:00 的最早一趟，否则全天最早。

    返回 ``None`` 表示"这条线路没有可坐的车" —— 调用方必须如实报
    ``no_service`` 或 ``sold_out``，**不许拿一条普速车/邻站车/售罄车充数**。
    """
    fast = [
        item
        for item in trains
        if str(item.get("train_no") or "")[:1].upper() in _FAST_PREFIX
        and has_available_seat(item, seat_type)
    ]
    if not fast:
        return None

    from_set = set(from_names)
    to_set = set(to_names)
    tight = [
        item
        for item in fast
        if (not from_set or item.get("from_station") in from_set)
        and (not to_set or item.get("to_station") in to_set)
    ]
    pool = tight or fast

    if prefer_code:
        want = str(prefer_code).strip().upper()
        for item in pool:
            if str(item.get("train_no") or "").strip().upper() == want:
                return item

    if depart_after is not None:
        pool = [
            item
            for item in pool
            if (parse_hhmm(item.get("depart_time")) or 0) >= depart_after
        ]
    if not pool:
        return None

    morning = [
        item
        for item in pool
        if _PREFERRED_DEPART[0] <= (parse_hhmm(item.get("depart_time")) or 0) <= _PREFERRED_DEPART[1]
    ]
    candidate = morning or pool
    candidate.sort(key=lambda item: str(item.get("depart_time") or "99:99"))
    return candidate[0]


# --------------------------------------------------------------------------- #
# 接驳
# --------------------------------------------------------------------------- #


def _transit_legs(
    origin: dict[str, float], destination: dict[str, float]
) -> tuple[list[dict[str, Any]], int | None]:
    """一段市内接驳的真实几何与耗时，返回 ``(legs, minutes)``。

    失败不抛异常：这一段会退化成"两点直线"，由地图层用虚线补上 ——
    **整条跨城不能因为一段公交算不出来就消失**。
    """
    payload, request_error = _geo.transit_path(
        _fmt_point(origin), _fmt_point(destination)
    )
    if request_error or payload is None:
        return [], None
    if _geo.check_status(payload)[0]:
        return [], None

    result = payload.get("result") or {}
    legs = [leg for leg in (result.get("legs") or []) if isinstance(leg, dict)]

    total = 0
    for leg in legs:
        value = leg.get("duration_minutes")
        if isinstance(value, int) and value > 0:
            total += value
    minutes = total or result.get("duration")
    return legs, int(minutes) if isinstance(minutes, int) and minutes > 0 else None


def _straight_leg(
    origin: dict[str, Any],
    destination: dict[str, Any],
    *,
    minutes: int | None,
) -> dict[str, Any]:
    """接驳算不出几何时的兜底：一条直线，``aproximate: true``。"""
    return {
        "kind": "ride",
        "vehicle": "bus",
        "points": [
            {"lat": origin["lat"], "lng": origin["lng"]},
            {"lat": destination["lat"], "lng": destination["lng"]},
        ],
        "distance_meters": int(haversine_km(origin, destination) * 1000),
        "duration_minutes": minutes,
        "approx": True,
    }


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #


def _today_text() -> str:
    """默认出行日：晚上 8 点后问"怎么去"，指的是明天的车。"""
    now = datetime.now()
    if now.hour >= 20:
        return (now.date() + timedelta(days=1)).isoformat()
    return now.date().isoformat()


def _resolve_end(text: str) -> dict[str, Any] | None:
    """地名或 ``"lat,lng"`` -> ``{name, lat, lng}``。"""
    raw = str(text or "").strip()
    if not raw:
        return None

    coordinates = _tencent.parse_lat_lng(raw)
    if coordinates:
        return {"name": raw, "lat": coordinates[0], "lng": coordinates[1]}

    payload, request_error = _geo.geocode(raw)
    if request_error or payload is None:
        return None
    if _geo.check_status(payload)[0]:
        return None
    location = (payload.get("result") or {}).get("location") or {}
    lat, lng = location.get("lat"), location.get("lng")
    if lat is None or lng is None:
        return None
    title = (payload.get("result") or {}).get("title") or raw
    return {"name": str(title), "lat": float(lat), "lng": float(lng)}


def _rail_plan(
    origin: dict[str, Any],
    destination: dict[str, Any],
    origin_city: str,
    destination_city: str,
    date_text: str,
    depart_after: int | None,
    prefer_code: str = "",
    seat_type: str = "",
) -> dict[str, Any]:
    """高铁方案：选站、查车次、定位车站、算两端接驳与赶车时间。"""
    # 城市名拿不到就不能往下走：``_station_candidates("")`` 会退回"所有站名"，
    # 于是出发站与到达站都被选成排序第一的那个（北京西），报出来是"出发与到达
    # 是同一座车站" —— 一个错误的原因比没有原因更糟，用户会去改日期。
    if not origin_city or not destination_city:
        raise RailError(
            "unknown_city",
            f"认不出两端分别是哪座城市（起点「{origin_city or '?'}」/ 终点「{destination_city or '?'}」）",
        )

    index, station_error = train.load_station_index(build_session())
    if station_error or index is None:
        raise RailError("station_dict", f"12306 站名字典不可用（{station_error}）")

    from_names = _core_stations(origin_city, _station_candidates(index, origin_city))
    to_names = _core_stations(destination_city, _station_candidates(index, destination_city))
    if not from_names or not to_names:
        raise RailError(
            "unknown_city",
            f"12306 站名字典里找不到「{origin_city or '?'}」或「{destination_city or '?'}」的车站",
        )

    from_code, from_station = train.resolve_station(from_names[0], index["by_name"], index["by_code"])
    to_code, to_station = train.resolve_station(to_names[0], index["by_name"], index["by_code"])
    if from_code == to_code:
        raise RailError("same_city", "出发与到达被解析成了同一座车站")

    earliest = fmt_hhmm(depart_after) if depart_after is not None else ""
    want_from = _named_station(origin.get("name"), from_names)
    want_to = _named_station(destination.get("name"), to_names)

    def choose(pool: list[dict[str, Any]]) -> dict[str, Any] | None:
        use = pool
        fn, tn = from_names, to_names
        # 端点明确写了某座站（"贵阳北站"）就优先落在那座站；该站没有车再退回全城。
        # 不筛的话 destination=贵阳北站 会挑到 G2942 到贵阳东，模型只好再补一段
        # 换站甚至重复规划，地图上就多出一条重复的高铁/换乘（2026-12-24 实测）。
        if want_from or want_to:
            narrowed = [
                item for item in pool
                if (not want_from or item.get("from_station") == want_from)
                and (not want_to or item.get("to_station") == want_to)
            ]
            if narrowed:
                use = narrowed
                if want_from:
                    fn = [want_from]
                if want_to:
                    tn = [want_to]
        return pick_train(use, fn, tn, depart_after, prefer_code=prefer_code, seat_type=seat_type)

    trains = _train_query(from_station, to_station, date_text, earliest_depart=earliest)
    chosen = choose(trains)
    if chosen is None and not trains:
        # 12306 偶尔会对明明有车的线路返回空表（限流/波动）。实测 2026-12-24
        # 贵阳北→毕节 第一遍空表、第二遍 10 趟；一次回落就判"无直达"会把中转
        # 方案打断成只用 search_train，地图上缺整段高铁。隔一下重查一次再下结论。
        # 已经查到车次但全售罄时不必重查，余票不会因为等 0.8 秒变出来。
        time.sleep(EMPTY_RETRY_DELAY)
        trains = _train_query(from_station, to_station, date_text, earliest_depart=earliest)
        chosen = choose(trains)
    if chosen is None:
        want = normalize_seat_type(seat_type)
        if _sold_out_only(trains, from_names, to_names, depart_after, seat_type):
            raise RailError(
                "sold_out",
                f"{date_text} 从{origin_city}到{destination_city}的高铁/动车直达车次"
                f"{want + ' ' if want else ''}余票均已售罄",
            )
        raise RailError(
            "no_service",
            f"{date_text} 没有从{origin_city}到{destination_city}的高铁/动车直达车次",
        )

    board_name = str(chosen.get("from_station") or from_station)
    alight_name = str(chosen.get("to_station") or to_station)
    board = _place_point(_station_place_name(board_name), origin_city)
    alight = _place_point(_station_place_name(alight_name), destination_city)
    if board is None or alight is None:
        raise RailError("station_point", f"车站坐标没解析出来（{board_name} / {alight_name}）")

    depart = parse_hhmm(chosen.get("depart_time"))
    arrive = parse_hhmm(chosen.get("arrive_time"))
    ride = _duration_minutes(chosen.get("duration"))
    if ride is None and depart is not None and arrive is not None:
        # 12306 的 arrive 是"当日时刻"，跨夜车（Z/K）不在这里，但 G 车跨 24 点也存在
        ride = (arrive - depart) % (24 * 60)

    return {
        "mode": "rail",
        "option": {
            "code": str(chosen.get("train_no") or ""),
            "depart": str(chosen.get("depart_time") or ""),
            "arrive": str(chosen.get("arrive_time") or ""),
            "ride_minutes": ride,
            "from_station": board_name,
            "to_station": alight_name,
            "seats": chosen.get("seats") or {},
            "estimated": False,
        },
        "board": board,
        "alight": alight,
        "source": "12306.cn",
    }


#: 中转方案里两段车次之间的最少换乘等待（分钟）。同车换座（``same_train``）
#: 不需要下车，3 分钟也合理；不同车次低于这个数就是"跑不到站台"。
_MIN_STATION_WAIT = 10

#: 同城异站（市内中转）在地铁/公交耗时之外还要留的余量（分钟）：找入口、安检、
#: 进站提前量。12306 给的换乘等待必须 >= 公交耗时 + 这个余量才算赶得上。
_CITY_TRANSFER_BUFFER = 10

#: 市内中转最多尝试几种候选方案（每种都要查一次换站公交，不能无限试）。
_MAX_CITY_TRIES = 4

#: 直达与中转都无票时给模型的提示：别再重复查了。
_NO_TRANSFER_HINT = (
    "No direct or transfer (站内中转/市内中转) train with available seats. "
    "Suggest another date, another seat class, or a flight; do not invent a train."
)


def _leg_minutes(leg: dict[str, Any]) -> int | None:
    """一段腿的乘车分钟：优先 ``duration``（HH:MM），否则用发到时刻差。"""
    value = _duration_minutes(leg.get("duration"))
    if value is not None:
        return value
    depart = parse_hhmm(leg.get("depart"))
    arrive = parse_hhmm(leg.get("arrive"))
    if depart is not None and arrive is not None:
        return (arrive - depart) % (24 * 60)
    return None


def _leg_available(leg: dict[str, Any], seat_type: str = "") -> bool:
    seats = leg.get("seats")
    if not isinstance(seats, dict) or not seats:
        return True
    want = normalize_seat_type(seat_type)
    if want:
        return _seat_value_available(seats.get(want))
    return any(_seat_value_available(value) for value in seats.values())


def _transfer_wait(plan: dict[str, Any]) -> int | None:
    """中转等待分钟：优先 12306 的 ``wait_minutes``，缺了用两段发到时刻算。"""
    wait = plan.get("wait_minutes")
    if isinstance(wait, int):
        return wait
    legs = plan.get("legs") or []
    if len(legs) != 2:
        return None
    arrive = parse_hhmm(legs[0].get("arrive"))
    depart = parse_hhmm(legs[1].get("depart"))
    if arrive is None or depart is None:
        return None
    return (depart - arrive) % (24 * 60)


def _transfer_kind(plan: dict[str, Any]) -> str:
    """``station``（站内同站换乘）或 ``city``（同城异站/市内中转）。"""
    legs = plan.get("legs") or []
    if len(legs) != 2:
        return "city"
    same_name = legs[0].get("to_station") == legs[1].get("from_station")
    return "station" if plan.get("same_station") and same_name else "city"


def candidate_transfers(
    plans: list[dict[str, Any]],
    from_names: list[str],
    to_names: list[str],
    *,
    depart_after: int | None = None,
    seat_type: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """把 12306 中转方案分成「可坐的站内中转」「可坐的市内中转」两组，已排序。

    - 两段都得有票（给了 ``seat_type`` 就只看该席别）；
    - 第一段从出发城市的候选站开出，第二段到到达城市的候选站；
    - 第一段发车不早于 ``depart_after``；
    - 不同车次的换乘等待不能低于 ``_MIN_STATION_WAIT``（同车换座除外）。
    排序：总历时短的在前，同历时早发车的在前。
    """
    from_set, to_set = set(from_names or []), set(to_names or [])
    station: list[dict[str, Any]] = []
    city: list[dict[str, Any]] = []
    for plan in plans or []:
        legs = plan.get("legs") or []
        if len(legs) != 2:
            continue
        leg1, leg2 = legs[0], legs[1]
        if from_set and leg1.get("from_station") not in from_set:
            continue
        if to_set and leg2.get("to_station") not in to_set:
            continue
        if not _leg_available(leg1, seat_type) or not _leg_available(leg2, seat_type):
            continue
        depart = parse_hhmm(leg1.get("depart"))
        if depart is None:
            continue
        if depart_after is not None and depart < depart_after:
            continue
        wait = _transfer_wait(plan)
        same_train = bool(plan.get("same_train"))
        if not same_train and wait is not None and wait < _MIN_STATION_WAIT:
            continue
        kind = _transfer_kind(plan)
        item = dict(plan)
        item["_depart_min"] = depart
        item["_wait"] = wait
        (station if kind == "station" else city).append(item)

    def sort_key(item: dict[str, Any]) -> tuple[int, int]:
        total = item.get("total_minutes")
        total = total if isinstance(total, int) else 10 ** 6
        return total, item.get("_depart_min") or 0

    station.sort(key=sort_key)
    city.sort(key=sort_key)
    return station, city


def _rail_leg_specs(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """中转方案的两段车次，统一成 option.legs 的形状（前端按段出一张卡）。"""
    out: list[dict[str, Any]] = []
    for leg in (plan.get("legs") or [])[:2]:
        out.append(
            {
                "code": str(leg.get("code") or ""),
                "from_station": str(leg.get("from_station") or ""),
                "to_station": str(leg.get("to_station") or ""),
                "depart": str(leg.get("depart") or ""),
                "arrive": str(leg.get("arrive") or ""),
                "ride_minutes": _leg_minutes(leg),
                "date": str(leg.get("date") or ""),
                "seats": dict(leg.get("seats") or {}),
            }
        )
    return out


def _transfer_rail_plan(
    origin: dict[str, Any],
    destination: dict[str, Any],
    origin_city: str,
    destination_city: str,
    date_text: str,
    depart_after: int | None,
    *,
    prefer_code: str = "",
    seat_type: str = "",
    allow_city_transfer: bool = False,
    direct_error: RailError | None = None,
) -> dict[str, Any] | None:
    """直达无票时的自动中转：先站内（同站换乘），市内（跨站）需用户同意。

    数据来自 12306 官方中转查询（``train.search_transfer``，一次请求）。
    返回与 ``_rail_plan`` 同形的 plan（option 多 ``transfer_kind`` / ``via`` /
    ``legs``）。没有可坐方案时：若是因为「只有市内中转有票但用户还没同意」，
    抛 ``station_transfer_sold_out``（带 ``ask_user`` / ``city_transfer_available``）；
    其余情况抛回 ``direct_error`` 并标 ``transfer_checked``。
    """
    index, station_error = train.load_station_index(build_session())
    if station_error or index is None:
        return None
    from_names = _core_stations(origin_city, _station_candidates(index, origin_city))
    to_names = _core_stations(destination_city, _station_candidates(index, destination_city))
    if not from_names or not to_names:
        return None

    payload = train.search_transfer(from_names[0], to_names[0], date_text)
    if not isinstance(payload, dict) or not payload.get("ok"):
        if direct_error is not None:
            raise direct_error
        return None

    plans = payload.get("plans") or []
    station_plans, city_plans = candidate_transfers(
        plans, from_names, to_names, depart_after=depart_after, seat_type=seat_type,
    )

    def _preferred(pool: list[dict[str, Any]]) -> dict[str, Any] | None:
        code = str(prefer_code or "").strip().upper()
        if "/" in code:
            first, second = [part.strip() for part in code.split("/", 1)]
            for item in pool:
                legs = item.get("legs") or []
                if len(legs) == 2 and legs[0].get("code", "").upper() == first \
                        and legs[1].get("code", "").upper() == second:
                    return item
        return None

    def _same_point_plan(plan: dict[str, Any]) -> dict[str, Any] | None:
        """把一条中转方案落成坐标与接驳，失败（车站定位不到等）返回 None。"""
        legs = plan.get("legs") or []
        if len(legs) != 2:
            return None
        first, second = legs[0], legs[1]
        kind = _transfer_kind(plan)
        board = _place_point(_station_place_name(first.get("from_station", "")), origin_city)
        alight1 = _place_point(_station_place_name(first.get("to_station", "")), "")
        board2 = (
            alight1
            if kind == "station"
            else _place_point(_station_place_name(second.get("from_station", "")), "")
        )
        alight = _place_point(_station_place_name(second.get("to_station", "")), destination_city)
        if board is None or alight1 is None or board2 is None or alight is None:
            return None

        transit_legs: list[dict[str, Any]] = []
        transit_minutes: int | None = 0
        if kind == "city":
            transit_legs, transit_minutes = _transit_legs(alight1, board2)
            if transit_minutes is None:
                # 换站公交算不出来：用直线兜底（标 approx），但耗时按 20km/h 粗估
                transit_minutes = max(
                    10, int(haversine_km(alight1, board2) / 20.0 * 60)
                )
                transit_legs = [_straight_leg(alight1, board2, minutes=transit_minutes)]
            wait = plan.get("_wait")
            if wait is not None and wait < transit_minutes + _CITY_TRANSFER_BUFFER:
                return None  # 赶不上换站，换下一种

        specs = _rail_leg_specs(plan)
        wait = plan.get("_wait")
        if wait is None:
            wait = _transfer_wait(plan)
        total = plan.get("total_minutes")
        if not isinstance(total, int):
            depart = parse_hhmm(specs[0].get("depart"))
            arrive = parse_hhmm(specs[1].get("arrive"))
            total = ((arrive - depart) % (24 * 60)) if depart is not None and arrive is not None else 0
        via = (
            [first.get("to_station", "")]
            if kind == "station"
            else [first.get("to_station", ""), second.get("from_station", "")]
        )
        option = {
            "code": f"{specs[0]['code']}/{specs[1]['code']}",
            "depart": specs[0]["depart"],
            "arrive": specs[1]["arrive"],
            "ride_minutes": total,
            "from_station": first.get("from_station", ""),
            "to_station": second.get("to_station", ""),
            "seats": dict(first.get("seats") or {}),
            "estimated": False,
            "transfer_kind": kind,
            "via": [name for name in via if name],
            "transfer_wait_minutes": wait,
            "transfer_minutes": transit_minutes if kind == "city" else 0,
            "legs": specs,
        }
        return {
            "mode": "rail",
            "option": option,
            "board": board,
            "alight": alight,
            "transfer": {
                "kind": kind,
                "from": alight1,
                "to": board2,
                "legs": transit_legs,
                "minutes": transit_minutes if kind == "city" else 0,
            },
            "source": "12306.cn",
        }

    # 第一级：站内中转（同站换乘）
    ordered = []
    preferred = _preferred(station_plans)
    if preferred is not None:
        ordered.append(preferred)
    ordered.extend(p for p in station_plans if p is not preferred)
    for plan in ordered:
        built = _same_point_plan(plan)
        if built is not None:
            return built

    # 第二级：市内中转（跨站换乘）—— 必须已得到用户同意
    if allow_city_transfer:
        ordered = []
        preferred = _preferred(city_plans)
        if preferred is not None:
            ordered.append(preferred)
        ordered.extend(p for p in city_plans if p is not preferred)
        for plan in ordered[:_MAX_CITY_TRIES]:
            built = _same_point_plan(plan)
            if built is not None:
                return built

    # 站内没有、市内跨站有票但还没同意：要模型先问用户
    if city_plans and not allow_city_transfer:
        example = city_plans[0]
        legs = example.get("legs") or []
        seat_note = f"{normalize_seat_type(seat_type)} " if normalize_seat_type(seat_type) else ""
        example_text = ""
        if len(legs) == 2:
            example_text = (
                f"（例如 {legs[0].get('from_station')}→{legs[0].get('to_station')}，"
                f"再 {legs[1].get('from_station')}→{legs[1].get('to_station')}，中间需市内换站）"
            )
        ask = (
            f"直达和站内中转（同站换乘）都没有{seat_note}余票。"
            f"是否考虑市内中转（跨站换乘，需要坐地铁/公交换站）{example_text}？"
            "我可以帮您查询市内中转方案。"
        )
        raise RailError(
            "station_transfer_sold_out",
            f"{date_text} 从{origin_city}到{destination_city}的直达与站内中转"
            f"{seat_note}余票均已售罄",
            city_transfer_available=True,
            ask_user=ask,
        )

    if direct_error is not None:
        raise RailError(direct_error.reason, direct_error.message, transfer_checked=True)
    return None


def _flight_plan(
    origin: dict[str, Any],
    destination: dict[str, Any],
    origin_city: str,
    destination_city: str,
    date_text: str,
) -> dict[str, Any]:
    """航班方案：定位两端机场，用球面距离估算飞行时间（**没有具体班次**）。"""
    board = pick_airport(origin_city, origin)
    alight = pick_airport(destination_city, destination)
    if board is None or alight is None:
        raise RailError(
            "airport_point",
            f"机场没定位出来（{origin_city or '?'} / {destination_city or '?'}）",
        )

    km = haversine_km(board, alight)
    ride = max(50, int(round((km / CRUISE_KMH * 60 + TAKEOFF_LANDING_MINUTES) / 5.0)) * 5)

    return {
        "mode": "flight",
        "option": {
            "code": "",
            "depart": "",
            "arrive": "",
            "ride_minutes": ride,
            "from_station": board["name"],
            "to_station": alight["name"],
            "estimated": True,
        },
        "board": board,
        "alight": alight,
        "source": "airport location only (no timetable)",
        "note": (
            "航班时刻没有真实来源：南航工具只给促销价，不给班次。"
            "飞行时长按直线距离估算，仅供规划参考。"
        ),
    }


def _timing(
    mode: str,
    depart: int | None,
    access_minutes: int | None,
    egress_minutes: int | None,
    arrive: int | None,
    *,
    arrive_next_day: bool = False,
    now_minutes: int | None = None,
) -> dict[str, Any]:
    """倒推"最晚几点从起点出发"，并判断赶不赶得上。

    公式：``发车 - 接驳 - 进站提前量 - 缓冲``。任一项缺失就给 ``null`` ——
    **宁可说不知道，也不能给一个会让人误车的数字**。
    """
    check_in = CHECK_IN_MINUTES.get(mode, 30)
    arrive_text = None
    if arrive is not None:
        # 深圳 18:25 发、次日 06:32 到：只写"06:32"会让人以为当晚就到
        arrive_text = ("次日 " if arrive_next_day else "") + fmt_hhmm(arrive)
    out: dict[str, Any] = {
        "check_in_minutes": check_in,
        "buffer_minutes": BUFFER_MINUTES,
        "must_leave_by": None,
        "feasible": None,
        "arrive_by": arrive_text,
    }

    if depart is None or access_minutes is None:
        out["note"] = (
            "没有发车时刻，" + ("只能给出提前量建议" if mode == "flight" else "无法倒推出发时间")
        )
        return out

    leave = depart - access_minutes - check_in - BUFFER_MINUTES
    out["must_leave_by"] = fmt_hhmm(leave) if leave >= 0 else None
    out["departs_previous_day"] = leave < 0
    out["feasible"] = leave >= 0
    if leave < 0:
        out["note"] = (
            f"按公交接驳 {access_minutes} 分钟算，赶 {fmt_hhmm(depart)} 的车"
            f"要在前一天 {fmt_hhmm(leave)} 出发 —— 当天赶不上，换更晚的车次或提前一晚。"
        )
    else:
        out["note"] = (
            f"要在 {fmt_hhmm(leave)} 前从起点出发：接驳 {access_minutes} 分钟 + "
            f"进站 {check_in} 分钟 + 缓冲 {BUFFER_MINUTES} 分钟。"
        )
        # 早班车是"算得出来但坐不上"的典型：公交路线全天有效，首班车却没这么早。
        # 这里只提醒，不改数字 —— 打车仍然赶得上，把选择权留给用户。
        if leave < 6 * 60:
            out["early_warning"] = (
                f"{fmt_hhmm(leave)} 早于多数地铁/公交的首班车，"
                "这一程建议打车去车站（耗时按公交算，打车只会更快）。"
            )
            out["note"] += " " + out["early_warning"]
    # 当天出发：计算出来的"该走了"如果已经过去，这趟车就是赶不上的。
    # **必须说出来** —— 用户看到"16:40 前出发"而此刻已是 17:10，会以为还来得及。
    if now_minutes is not None and leave < now_minutes:
        out["feasible"] = False
        out["missed"] = True
        out["note"] = (
            f"现在已是 {fmt_hhmm(now_minutes)}，赶 {fmt_hhmm(depart)} 的这趟车需要 "
            f"{fmt_hhmm(leave)} 出发 —— 已经来不及，换更晚的车次或改天。"
        )
    if egress_minutes is not None:
        out["after_arrival_minutes"] = egress_minutes
    return out


def _rail_ride_leg(
    spec: dict[str, Any], start: dict[str, Any], end: dict[str, Any], fallback_minutes: Any = None
) -> dict[str, Any]:
    """一段城际铁路腿（direct 的 option 或中转 option.legs[i] 都用它拼）。"""
    return {
        "kind": "ride",
        "vehicle": "rail",
        "line": spec.get("code") or spec.get("from_station") or "",
        "points": [
            {"lat": start["lat"], "lng": start["lng"]},
            {"lat": end["lat"], "lng": end["lng"]},
        ],
        "from_stop": {"name": start["name"], "lat": start["lat"], "lng": start["lng"]},
        "to_stop": {"name": end["name"], "lat": end["lat"], "lng": end["lng"]},
        "distance_meters": int(haversine_km(start, end) * 1000),
        "duration_minutes": spec.get("ride_minutes", fallback_minutes),
        "depart": spec.get("depart") or "",
        "arrive": spec.get("arrive") or "",
        "station_count": 2,
        "estimated": bool(spec.get("estimated")),
    }


def build_trip(
    origin: dict[str, Any],
    destination: dict[str, Any],
    *,
    mode: str = "auto",
    date_text: str = "",
    depart_after: int | None = None,
    prefer_code: str = "",
    origin_city: str = "",
    destination_city: str = "",
    with_legs: bool = True,
    seat_type: str = "",
    allow_city_transfer: bool = False,
) -> dict[str, Any]:
    """规划一段跨城行程，返回可直接上图/进上下文的字典。

    ``origin`` / ``destination`` 是 ``{name, lat, lng}``。这是工具与地图接口的
    **唯一共用入口** —— 两边各写一套"选站 + 算接驳"的话，一定会分叉成
    "模型说要 06:28 出发、地图标的是 06:40"。
    """
    date_text = (date_text or "").strip() or _today_text()
    try:
        date_text = train.normalize_date(date_text)
    except ValueError:
        date_text = _today_text()

    origin_city = city_short(origin_city) or _city_of(origin)
    destination_city = city_short(destination_city) or _city_of(destination)

    straight_km = haversine_km(origin, destination)
    wanted = resolve_mode(mode) or "auto"
    if wanted == "auto":
        wanted = "flight" if straight_km >= FLIGHT_MIN_KM else "rail"
        # 同城不该走跨城工具：交给调用方（模型）自己判断
        if straight_km < 20:
            return {
                "ok": False,
                "reason": "same_city",
                "error": "两端相距不到 20 公里，这是市内出行，请用 plan_route。",
            }

    if wanted == "rail":
        try:
            plan = _rail_plan(
                origin, destination, origin_city, destination_city,
                date_text, depart_after, prefer_code=prefer_code, seat_type=seat_type,
            )
        except RailError as direct_error:
            if direct_error.reason not in ("no_service", "sold_out"):
                raise
            # 直达无票 → 自动查中转：先站内（同站换乘），用户同意后才查市内（跨站）
            plan = _transfer_rail_plan(
                origin, destination, origin_city, destination_city,
                date_text, depart_after,
                prefer_code=prefer_code, seat_type=seat_type,
                allow_city_transfer=allow_city_transfer, direct_error=direct_error,
            )
            if plan is None:
                raise
    else:
        plan = _flight_plan(origin, destination, origin_city, destination_city, date_text)

    option = plan["option"]
    board = plan["board"]
    alight = plan["alight"]

    access_legs, access_minutes = _transit_legs(origin, board)
    egress_legs, egress_minutes = _transit_legs(alight, destination)
    if access_minutes is None:
        # 接驳算不出耗时：用直线距离 / 20km/h 粗估，并明确标 approx
        access_minutes = max(10, int(haversine_km(origin, board) / 20.0 * 60))
    if egress_minutes is None:
        egress_minutes = max(10, int(haversine_km(alight, destination) / 20.0 * 60))

    depart = parse_hhmm(option.get("depart"))
    arrive = parse_hhmm(option.get("arrive"))
    ride = option.get("ride_minutes") or 0

    # 跨夜车（深圳 18:25 发、次日 06:32 到）：到达时刻小于发车时刻 = 第二天到。
    # 不标出来，卡片上"18:25–06:32"会被读成当天清晨到。
    arrive_next_day = bool(
        arrive is not None and depart is not None and arrive < depart
    )
    if arrive_next_day:
        option["arrive_next_day"] = True

    # 只有"今天出发"才需要跟当前钟点比：别的日期问的是"那天几点走"。
    now_minutes = None
    if date_text == datetime.now().date().isoformat():
        now = datetime.now()
        now_minutes = now.hour * 60 + now.minute

    timing = _timing(
        wanted, depart, access_minutes, egress_minutes, arrive,
        arrive_next_day=arrive_next_day, now_minutes=now_minutes,
    )
    if wanted == "flight":
        timing["note"] = (
            f"航班没有真实班次，只能给提前量：起飞前 {CHECK_IN_MINUTES['flight']} 分钟到机场，"
            f"从起点到机场公交约 {access_minutes} 分钟，再留 {BUFFER_MINUTES} 分钟缓冲。"
        )
        timing["feasible"] = None

    duration = access_minutes + int(ride or 0) + egress_minutes

    legs: list[dict[str, Any]] = []
    transfer = plan.get("transfer") if wanted == "rail" else None
    leg_specs = option.get("legs") if isinstance(option.get("legs"), list) else None
    if with_legs:
        if access_legs:
            legs.extend(access_legs)
        else:
            legs.append(_straight_leg(origin, board, minutes=access_minutes))

        if transfer and leg_specs and len(leg_specs) == 2:
            # 中转：第一段高铁（上车站 → 中转到达站）+（跨站时）市内换站段 + 第二段高铁
            legs.append(_rail_ride_leg(leg_specs[0], board, transfer["from"]))
            if transfer.get("kind") == "city":
                city_legs = transfer.get("legs") or []
                if city_legs:
                    legs.extend(city_legs)
                else:
                    legs.append(
                        _straight_leg(transfer["from"], transfer["to"], minutes=transfer.get("minutes"))
                    )
            legs.append(_rail_ride_leg(leg_specs[1], transfer["to"], alight))
        elif wanted == "rail":
            legs.append(_rail_ride_leg(option, board, alight, fallback_minutes=ride))
        else:
            legs.append(
                {
                    "kind": "ride",
                    "vehicle": wanted,
                    "line": option.get("code") or option.get("from_station") or "",
                    "points": [
                        {"lat": board["lat"], "lng": board["lng"]},
                        {"lat": alight["lat"], "lng": alight["lng"]},
                    ],
                    "from_stop": {"name": board["name"], "lat": board["lat"], "lng": board["lng"]},
                    "to_stop": {"name": alight["name"], "lat": alight["lat"], "lng": alight["lng"]},
                    "distance_meters": int(haversine_km(board, alight) * 1000),
                    "duration_minutes": ride,
                    "depart": option.get("depart") or "",
                    "arrive": option.get("arrive") or "",
                    "station_count": 2,
                    "estimated": bool(option.get("estimated")),
                }
            )

        if egress_legs:
            legs.extend(egress_legs)
        else:
            legs.append(_straight_leg(alight, destination, minutes=egress_minutes))

    payload: dict[str, Any] = {
        "ok": True,
        "from": {
            "name": origin.get("name") or "起点",
            "location": {"lat": origin["lat"], "lng": origin["lng"]},
            "city": origin_city,
        },
        "to": {
            "name": destination.get("name") or "终点",
            "location": {"lat": destination["lat"], "lng": destination["lng"]},
            "city": destination_city,
        },
        "mode": wanted,
        # 跨城距离只能是直线：路网/航路几何不在数据源里，这里明确标出来
        "distance_meters": int(straight_km * 1000),
        "distance_kind": "straight_line",
        "duration_minutes": duration,
        "duration_kind": "door_to_door",
        "option": option,
        "access": {
            "minutes": access_minutes,
            "distance_meters": int(haversine_km(origin, board) * 1000),
            "approx": not bool(access_legs),
        },
        "egress": {
            "minutes": egress_minutes,
            "distance_meters": int(haversine_km(alight, destination) * 1000),
            "approx": not bool(egress_legs),
        },
        "timing": timing,
        "date": date_text,
        "seat_type": normalize_seat_type(seat_type) or None,
        "source": plan.get("source") or "",
        "note": (
            "跨城段在地图上是一条直线：铁路/航路的走向没有可靠数据源。"
            "两端各接一段真实的市内公交路线；站点与时刻（高铁）取自 12306。"
            "接驳耗时与线路按**当前时刻**的公交方案算，实际发车时间不同会变，"
            "进站提前量与缓冲已经算进 timing。"
        ),
    }
    if plan.get("note"):
        payload["note"] = f"{payload['note']} {plan['note']}"
    if with_legs:
        payload["legs"] = legs
    return payload


def _cached(key: tuple, build: Any) -> dict[str, Any]:
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and (now - hit["at"]) < CACHE_TTL:
            result = dict(hit["value"])
            result["cached"] = True
            return result

    result = build()
    with _cache_lock:
        if len(_cache) > _MAX_CACHE:
            _cache.clear()
        _cache[key] = {"at": time.monotonic(), "value": result}
    out = dict(result)
    out["cached"] = False
    return out


def reset_cache() -> None:
    """清空缓存（测试与"换日期后重试"用）。"""
    with _cache_lock:
        _cache.clear()
    with _place_lock:
        _place_cache.clear()


def _rail_booking_info(result: dict[str, Any]) -> dict[str, str]:
    """给铁路方案拼 12306 官方查询链接（预填上车站 / 下车站与乘车日期）。

    直达取 ``option.from_station`` / ``to_station``；中转取第一段上车站与最后一段
    下车站。站名解析不出电码时宁可省略链接，也不拼一个打不开的 URL。
    """
    if result.get("mode") != "rail":
        return {}
    option = result.get("option") or {}
    legs = option.get("legs") if isinstance(option.get("legs"), list) else None
    if legs and len(legs) >= 2:
        from_name = str(legs[0].get("from_station") or "")
        to_name = str(legs[-1].get("to_station") or "")
    else:
        from_name = str(option.get("from_station") or "")
        to_name = str(option.get("to_station") or "")
    date_text = str(result.get("date") or "")
    if not from_name or not to_name or not date_text:
        return {}
    try:
        index, error = train.load_station_index(build_session())
        if error or not isinstance(index, dict):
            return {}
        from_code, from_std = train.resolve_station(
            from_name, index["by_name"], index["by_code"]
        )
        to_code, to_std = train.resolve_station(
            to_name, index["by_name"], index["by_code"]
        )
    except Exception:  # noqa: BLE001 —— 站名字典不可用不影响主流程，只是少一个链接
        return {}
    return {
        "booking_url": train.train_booking_url(from_std, from_code, to_std, to_code, date_text),
        "booking_note": train.BOOKING_NOTE,
    }


@tool(
    name="plan_intercity",
    description=(
        "Plan a LONG-DISTANCE trip between two cities by high-speed rail or by air, "
        "door to door: which station/airport, which train, what time to leave home, "
        "and how to get to the station from the start point and into town from the "
        "arrival station. Use this instead of `plan_route` whenever the two places are "
        "in different cities (plan_route has no train timetable and no flights). "
        "It queries real 12306 schedules and real station/airport coordinates. "
        "`mode` is rail / flight / auto (auto picks flight above ~1200 km straight-line). "
        "Pass `date` (YYYY-MM-DD, default today) for train availability. "
        "The result carries `option` (train number, departure/arrival time, stations), "
        "`access`/`egress` (local transfer minutes) and `timing` with `must_leave_by` "
        "and `feasible`. If `timing.feasible` is false the user cannot catch that train "
        "on the same day -- say so plainly instead of pretending it works. "
        "For rail it also carries `booking_url` (12306 official query page with "
        "boarding/alighting stations and date pre-filled) and `booking_note` -- always "
        "include `booking_url` in the reply whenever you mention a train code from this "
        "result (each option when comparing several plans). "
        "`seat_type` (e.g. '二等座') restricts availability to that seat class; sold-out "
        "trains are skipped. The tool follows the ladder itself: direct train, then "
        "automatic same-station transfer (站内中转). If only a city transfer (市内中转, "
        "cross-station metro/bus) has seats it returns "
        "`reason='station_transfer_sold_out'` with an `ask_user` text -- ask the user "
        "first; only after they agree call again with `allow_city_transfer=true`. "
        "Transfers are returned as one trip with option.legs (two trains) and "
        "option.transfer_kind = 'station' | 'city'. "
        "When the user wants to choose among several rail options (different train, "
        "boarding station or transfer), call plan_intercity again for each option with "
        "a different `train_code` and a distinct `plan` label -- the route page groups "
        "each labelled plan separately. "
        "Flights have NO real timetable here: flight times are estimated and marked "
        "`estimated: true`; never quote them as a real departure time. "
        "By default plan ONLY the outbound trip to the destination city: do NOT call "
        "this tool for the return leg unless the user explicitly asks for a return "
        "route/plan (return train or flight numbers can still be quoted in the reply)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "from_place": {
                "type": "string",
                "description": "start point: place name or 'lat,lng' (latitude first)",
            },
            "to_place": {
                "type": "string",
                "description": "end point: place name or 'lat,lng' (latitude first)",
            },
            "mode": {
                "type": "string",
                "description": "rail (高铁/动车) / flight (飞机) / auto",
                "enum": list(INTERCITY_MODES),
                "default": "auto",
            },
            "date": {
                "type": "string",
                "description": "travel date YYYY-MM-DD; defaults to today (tomorrow after 20:00)",
                "default": "",
            },
            "depart_after": {
                "type": "string",
                "description": "optional HH:MM; ignore trains leaving before this",
                "default": "",
            },
            "seat_type": {
                "type": "string",
                "description": "optional seat class the user asked for, e.g. '二等座' / '一等座'; only trains with that class available are considered",
                "default": "",
            },
            "allow_city_transfer": {
                "type": "boolean",
                "description": "set true ONLY after the user agrees to a city transfer (市内中转, cross-station transfer with metro/bus) when the tool returned station_transfer_sold_out",
                "default": False,
            },
            "train_code": {
                "type": "string",
                "description": "optional: pin a specific train (e.g. 'G2930') or a transfer combo ('G6011/G6083') when the user wants to compare several rail options; use with distinct `plan` labels on repeated calls",
                "default": "",
            },
            "plan": {
                "type": "string",
                "description": "optional label for this option when the same trip is planned several times for the user to choose from (e.g. '方案一：G2930 深圳北出发' / '方案二：G2944 深圳坪山出发'); the route page groups segments with the same label together and shows different labels as separate selectable options",
                "default": "",
            },
        },
        "required": ["from_place", "to_place"],
    },
)
def plan_intercity(
    from_place: str,
    to_place: str,
    mode: str = "auto",
    date: str = "",
    depart_after: str = "",
    seat_type: str = "",
    allow_city_transfer: bool = False,
    train_code: str = "",
    plan: str = "",
) -> str:
    """跨城门到门规划（JSON 文本）。"""
    if not str(from_place or "").strip():
        return err("IntercityError: empty from_place")
    if not str(to_place or "").strip():
        return err("IntercityError: empty to_place")

    wanted = resolve_mode(mode)
    if wanted is None:
        return err(
            "IntercityError: unsupported mode",
            mode=mode,
            supported=list(INTERCITY_MODES),
        )

    origin = _resolve_end(from_place)
    if origin is None:
        return err(
            "IntercityError: could not locate the start point",
            **{"from_place": from_place},
            hint="Pass 'lat,lng' (latitude first) or a fuller place name.",
        )
    destination = _resolve_end(to_place)
    if destination is None:
        return err(
            "IntercityError: could not locate the end point",
            **{"to_place": to_place},
            hint="Pass 'lat,lng' (latitude first) or a fuller place name.",
        )

    if isinstance(allow_city_transfer, bool):
        allow_city = allow_city_transfer
    else:
        allow_city = str(allow_city_transfer or "").strip().lower() in ("1", "true", "yes", "y", "是")

    prefer_code = str(train_code or "").strip().upper()
    plan_label = str(plan or "").strip()[:60]

    try:
        result = _cached(
            (
                "trip", from_place, to_place, wanted, date, depart_after,
                normalize_seat_type(seat_type), "city" if allow_city else "", prefer_code,
            ),
            lambda: build_trip(
                origin,
                destination,
                mode=wanted,
                date_text=date,
                depart_after=parse_hhmm(depart_after),
                prefer_code=prefer_code,
                seat_type=seat_type,
                allow_city_transfer=allow_city,
            ),
        )
    except RailError as exc:
        extra: dict[str, Any] = {"reason": exc.reason}
        extra.update(getattr(exc, "extra", {}) or {})
        want = normalize_seat_type(seat_type)
        if exc.reason == "station_transfer_sold_out":
            # 直达与站内中转都没票、但市内中转（跨站换乘）有票：先问用户要不要考虑，
            # 并明确说可以帮用户查；用户同意后才能带 allow_city_transfer=true 再查。
            extra["reason"] = "station_transfer_sold_out"
            extra["city_transfer_available"] = True
            extra["hint"] = (
                "Direct and same-station transfer (站内中转) sold out, but a city transfer "
                "(市内中转, cross-station metro/bus) has seats. Ask the user whether they "
                "want it and offer to look it up using the `ask_user` text. Do NOT search "
                "city transfers before they agree; after they agree, call plan_intercity "
                "again with allow_city_transfer=true and the same place/date/seat_type."
            )
        elif exc.reason in ("no_service", "sold_out"):
            # 直达没有/售罄，自动中转也没查到能坐的方案（或市内中转也没票）。
            # 不要改用 search_train 手写无票车次，否则地图上缺整段高铁与卡片。
            extra["hint"] = (
                "No direct or transfer (站内中转/市内中转) train with available "
                f"{want + ' ' if want else ''}seats. Tell the user plainly and suggest "
                "another date, another seat class, or a flight. Do not rely on search_train "
                "alone: without intercity legs the route map has no rail line or ticket card."
            )
        return err(f"IntercityError: {exc.message}", **extra)
    except Exception as exc:  # noqa: BLE001 —— 网络/解析异常统一归一给模型
        return err(f"IntercityError: {type(exc).__name__}: {exc}"[:220])

    # 工具输出要进模型上下文：几何（几百个点）只留给地图接口，
    # 这里把 `legs` 剥掉，只保留摘要 —— 模型读的是时刻与站名。
    result.pop("legs", None)
    if plan_label:
        result["plan"] = plan_label
    if result.get("ok"):
        result.update(_rail_booking_info(result))
        result["note"] = (
            f"{result.get('note', '')} 地图上的全程路线（含两端市内接驳）由路线页自动补齐；"
            "不要再用 plan_route 算这两座城市之间的距离。"
            "只要在正文里向用户推荐了具体车次，就要把本条结果的 booking_url 一起给出。"
        )
    return json.dumps(result, ensure_ascii=False)
