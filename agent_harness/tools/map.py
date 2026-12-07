"""``plan_route`` 工具：算两点之间**真实的路程与耗时**。

对应需求扩展 FR-29 / FR-46。数据来自**地图服务**，按 ``_geo.PROVIDERS``
（2026-11-25 起是 ``("tencent",)``，即腾讯单源）的顺序依次尝试 ——
排序理由与"为什么停用百度"见 ``_geo`` 模块 docstring。
Key 落位与体检见 ``docs/数据来源策略.md`` §3.3 与 ``scripts/probe_tmap_key.py``。

## 这个工具解决什么问题

``plan_itinerary`` 只会把候选景点填进"上午/下午/晚上"三个槽位 —— 它
**不知道两个点之间要开多久车**。没有路程数据，"一天跑 4 个景点"就只是一张
纸面行程。本工具补上这个洞：给两个地点，回一段真实距离与耗时，
模型据此才判断得出"排不排得下"。

## 三条口径（对应 docs/数据契约.md 6.5）

1. **单位按官方原样**：``distance_meters`` 用**米**、``duration_minutes`` 用**分钟**。
   工具**不做换算** —— 换算是模型与前端的事；字段名带上单位就是为了不让人猜。
2. **坐标一律 GCJ-02**，形如 ``{"lat": .., "lng": ..}``，与腾讯 POI 返回同构，
   前端可以直接喂给地图 SDK。
3. **公交（``transit``）不一定有结果**：线路库覆盖不全时**如实返回错误，
   绝不伪造一条** —— 交通是用户会照着走的，编一条比报错危险得多。
4. **公交多一层换乘链 ``segments``**（可选字段）：只说"40 分钟"答不了"坐几号线"，
   所以 transit 会把 ``walk`` / ``ride`` 分段带回来，``ride`` 带线路名与上/下车站。
   **只报这里出现的线路名**，车次、方向、首末班一律不补 —— 那些接口不给。
   这条链**不含几何**：折线是给前端画的，走另一条通路 ——
   驾车/步行/骑行走 ``GET /api/route_path``，公交走 ``GET /api/transit_path``
   （后者按段给 ``polyline`` 与站点坐标）。工具这里只给"怎么坐"，不给"怎么画"。

## 两种入参写法（都是为了同一个目的：省配额、少歧义）

``from_place`` / ``to_place`` 既接受**地名**（"宽窄巷子"，内部先做一次正地理编码），
也接受 **``纬度,经度``**（"30.669,104.063"，直接调路线接口）。
坐标**无歧义**且少一次请求 —— "人民公园"全国有几十个，坐标只有一个。

形参名不叫 ``from`` 是因为 **``from`` 是 Python 关键字**（同 ``convert_currency``）。
"""

from __future__ import annotations

import json
from typing import Any

from agent_harness.registry import tool
from agent_harness.tools import _geo, _tencent
from agent_harness.tools._http import as_int, err
from agent_harness.tools._tencent import ROUTE_MODES

# 注意：**网络入口**一律走 ``_geo.xxx``（门面，内部再按模块属性调 ``_tencent`` /
# ``_amap``），不 ``from ... import xxx``。这样"读 Key / 发请求 / 选源"只有**一个**
# 可替换入口：离线用例只改 provider 一处，就能把整条网络路径摘掉。
# ``parse_lat_lng`` / ``format_lat_lng`` / ``ROUTE_MODES`` 是纯函数与常量，
# 不属于"可替换的网络入口"，留在 ``_tencent`` 里少一层转发。

__all__ = [
    "plan_route",
    "parse_route_payload",
    "resolve_mode",
    "ROUTE_MODES",
]

#: 模式别名 -> 标准模式。宽进严出：模型写"开车""步行""公交"都要能命中，
#: 但接口只认 driving / walking / transit。
_MODE_ALIASES: dict[str, str] = {
    "driving": "driving",
    "drive": "driving",
    "car": "driving",
    "驾车": "driving",
    "开车": "driving",
    "自驾": "driving",
    "walking": "walking",
    "walk": "walking",
    "foot": "walking",
    "步行": "walking",
    "走路": "walking",
    "transit": "transit",
    "bus": "transit",
    "public": "transit",
    "公交": "transit",
    "地铁": "transit",
    "公共交通": "transit",
}

DEFAULT_MODE = "driving"

#: 路线接口的返回说明。写进返回值，让模型知道"这距离是开车算的还是走路算的"。
_MODE_CN = {"driving": "驾车", "walking": "步行", "transit": "公交"}


def resolve_mode(mode: Any) -> str | None:
    """把模式写法归一为 ``driving`` / ``walking`` / ``transit``；不认识返回 ``None``。

    **故意不兜底**：默认成 driving 会让"我想走路去"变成一个驾车耗时，
    而这两种数字差一个量级。不认识就报错，让调用方重传。
    """
    key = str(mode or "").strip().lower().replace(" ", "")
    if not key:
        return DEFAULT_MODE
    return _MODE_ALIASES.get(key)


#: 公交最多再带几条备选方案。**为什么需要备选**：腾讯按"综合推荐"排序，
#: 用户问"坐地铁怎么走"时，第一条常常是公交 —— 2026-11-02 实测天府广场→锦里，
#: 第一条是"53 路 45 分钟"，而第二、三、四条全是地铁，其中地铁 2 号线直达
#: 只要 40 分钟，**比排第一的还快**。只给第一条，就会把"坐地铁"答成"坐公交"。
#: 备选只对公交生效：问"多远"的驾车/步行不需要五条平行方案。
MAX_ROUTE_ALTERNATIVES = 2


def _legs_of(candidate: dict[str, Any]) -> dict[str, Any]:
    """把一条 ``routes[]`` 收成 ``distance_meters`` / ``duration_minutes`` / ``segments``。"""
    distance = as_int(candidate.get("distance"))
    duration = as_int(candidate.get("duration"))
    if distance is None and duration is None:
        return {}
    legs: dict[str, Any] = {}
    if distance is not None:
        legs["distance_meters"] = distance
    if duration is not None:
        legs["duration_minutes"] = duration
    segments = candidate.get("segments")
    if isinstance(segments, list) and segments:
        legs["segments"] = segments
        transfers = as_int(candidate.get("transfer_count"))
        if transfers is not None:
            legs["transfer_count"] = transfers
        if candidate.get("truncated"):
            legs["truncated"] = True
    return legs


def parse_route_payload(payload: Any) -> dict[str, Any]:
    """从 ``direction/v1`` 响应里取**第一条可用路线**的距离与耗时。

    返回 ``{}`` 表示**没有可用路线** —— 调用方必须如实报错，
    不能"补一条"补出来（公交覆盖不全时就是这么发生的）。

    单位原样保留：``distance`` 是米、``duration`` 是分钟（官方口径）。
    只认 ``result.routes``：腾讯把线路都装在 ``routes`` 数组里，
    第一条是推荐方案，也是用户最可能走的那条。

    **公交多带一个可选字段 ``segments``**（换乘链）。它由 provider 层的
    ``parse_transit_steps`` 生成，这里只做透传 —— 因为"怎么解析百度返回的
    ``buslines``"是 provider 的知识，门面不该知道。驾车/步行没有这个字段，
    所以下游必须按"可选"处理。

    **公交还会带 ``alternatives``**（最多 2 条）：provider 的排序是"综合推荐"，
    不是"按用户说的交通方式"。用户问地铁时第一条可能是公交，所以要把后面
    几条也交出去让模型挑 —— 只给第一条等于替用户决定了坐公交。驾车/步行不带。
    """
    if not isinstance(payload, dict):
        return {}
    routes = (payload.get("result") or {}).get("routes") or []
    usable: list[dict[str, Any]] = []
    for candidate in routes:
        if not isinstance(candidate, dict):
            continue
        legs = _legs_of(candidate)
        if legs:
            usable.append(legs)
        if len(usable) > MAX_ROUTE_ALTERNATIVES:
            break
    if not usable:
        return {}

    primary = usable[0]
    if "segments" in primary and len(usable) > 1:
        primary["alternatives"] = usable[1:]
    return primary


#: 带城市做 POI 检索时翻几条。只要第一条能定位就行，多翻没有意义 ——
#: "锦里"在成都检索出来的是"锦里古街 / 锦里 / 锦里古街-正门"，坐标都在几百米内。
POI_MATCH_LIMIT = 3


def _resolve_by_city(
    raw: str, city: str, label: str
) -> dict[str, Any] | None:
    """在**指定城市**里检索这个地名，拿第一条有坐标的 POI。

    为什么不能只靠地理编码：``geocoding`` 是一条"把字符串当地址"的接口，
    **没有城市上下文就会给出全国任意一处同名点**。2026-11-02 实测：
    ``geocode("锦里")`` → 上海（121.377, 31.288），``geocode("宽窄巷子")`` →
    北京（116.596, 40.051），于是"天府广场到锦里"算出来 1675 公里。
    换成 ``place`` 检索并限定 ``region(成都)``，三条都精确落在成都市区。

    检索不到就返回 ``None``（**不是错误**），让调用方退回地理编码 ——
    跨城路线（"成都到西安"）本来就不该被限定在一个城市里。
    """
    payload, request_error = _geo.poi_search(
        raw, f"region({city},0)", page_size=POI_MATCH_LIMIT
    )
    if request_error or payload is None:
        return None
    message, _hint = _geo.check_status(payload)
    if message:
        return None

    for item in payload.get("data") or []:
        if not isinstance(item, dict):
            continue
        location = item.get("location") or {}
        lat, lng = location.get("lat"), location.get("lng")
        if lat is None or lng is None:
            continue
        return {
            "name": str(item.get("title") or raw),
            "address": str(item.get("address") or ""),
            "location": {"lat": float(lat), "lng": float(lng)},
            "resolved_by": "poi_search",
        }
    return None


#: 坐标入参的"可读名"缓存。同一个点会被反复规划（换模式、换方案、重算），
#: 不缓存的话 ``geocoder/v1`` 的 6000 次/日额度会按调用次数烧掉。
#: 按 4 位小数（约 11 米）归并 —— 挪十几米地址本来也不会变。
_COORD_NAME_CACHE: dict[tuple[float, float], str] = {}
_COORD_NAME_CACHE_MAX = 256


def _short_address(result: dict[str, Any]) -> str:
    """逆地理的 ``address`` -> 卡片上能用的一句（``"南山区工业二路"``）。

    剥掉省、市前缀：``"广东省深圳市南山区工业二路"`` 里前两截对
    "这一段从哪到哪"没有信息量，留着只会把卡片挤满。
    直辖市会出现 ``province == city``，所以三个前缀分开试，不能只拼一个。
    """
    address = str(result.get("address") or "").strip()
    province = str(result.get("province") or "").strip()
    city = str(result.get("city") or "").strip()
    district = str(result.get("district") or "").strip()
    for prefix in (province + city, province, city):
        if prefix and address.startswith(prefix):
            address = address[len(prefix):].strip()
            break
    return address or district or city or ""


def _readable_place(lat: float, lng: float) -> str:
    """坐标 -> 一句能读的地点名；拿不到就返回空串。

    ## 为什么必须有这一步

    ``from_place`` 允许直接传 ``"22.48,113.91"``（无歧义、省一次正地理编码），
    但**产物里的 ``name`` 会原样变成那串数字**，而卡片和地图标签直接显示
    ``name`` —— 界面上于是出现「22.482923,113.916454 → 蛇口价值工厂」这种
    半截数字（用户 2026-12-04 反馈）。

    所以入参是坐标时补一次逆地理，把数字换成地名。**失败返回空串**，
    调用方退回坐标：宁可显示数字，也不能编一个地名 —— 用户会照着走。
    """
    key = (round(float(lat), 4), round(float(lng), 4))
    if key in _COORD_NAME_CACHE:
        return _COORD_NAME_CACHE[key]

    payload, error = _geo.reverse_geocode(lat, lng)
    name = ""
    if not error and payload:
        message, _hint = _geo.check_status(payload)
        if not message:
            name = _short_address(payload.get("result") or {})
    if name:
        if len(_COORD_NAME_CACHE) >= _COORD_NAME_CACHE_MAX:
            _COORD_NAME_CACHE.clear()
        _COORD_NAME_CACHE[key] = name
    return name


def _resolve_end(
    text: str, label: str, city: str = ""
) -> tuple[dict[str, Any] | None, str | None]:
    """把一端解析成 ``{"name", "location", "resolved_by"}``。

    返回 ``(值, 错误 JSON)``。错误 JSON 已经是可以直接交给模型的成品，
    所以调用方失败时直接 ``return`` 它 —— 错误信息里带着是哪一端出的问题。

    ``city`` 非空时**优先**在该城市里做 POI 检索，检索不到再退回地理编码。
    顺序是刻意的：地理编码对"锦里"这种商圈名会给出外省的坐标，
    而 POI 检索在有城市约束时几乎不会错。
    """
    raw = text.strip()

    # 先试坐标：成了就省一次地理编码（也省一次配额），而且没有重名歧义
    coordinates = _tencent.parse_lat_lng(raw)
    if coordinates:
        # name 不能留成 "22.48,113.91"：卡片、地图标签都直接显示它（见 _readable_place）
        return (
            {
                "name": _readable_place(coordinates[0], coordinates[1]) or raw,
                "location": {"lat": coordinates[0], "lng": coordinates[1]},
                "resolved_by": "coordinates",
                # 原始入参留着：用户问"你算的是哪个点"时对得上
                "query": raw,
            },
            None,
        )

    if city.strip():
        found = _resolve_by_city(raw, city.strip(), label)
        if found is not None:
            return found, None

    payload, request_error = _geo.geocode(raw)
    if request_error:
        return None, err(
            f"MapError: geocoding failed for {label} ({request_error})",
            **{label: raw},
            hint="No map service could be reached; retry later.",
        )

    message, hint = _geo.check_status(payload)
    if message:
        return None, err(
            f"MapError: geocoding rejected for {label}: {message}",
            **{label: raw, "status": (payload or {}).get("status")},
            **_geo.error_extra(payload),
            hint=hint,
        )

    result = (payload or {}).get("result") or {}
    location = result.get("location") or {}
    lat, lng = location.get("lat"), location.get("lng")
    if lat is None or lng is None:
        return None, err(
            f"MapError: could not locate {label}",
            **{label: raw},
            hint=(
                "The place name was not recognised. Pass '纬度,经度' coordinates "
                "instead (latitude first), or use a fuller name, e.g. '成都 宽窄巷子'."
            ),
        )

    return (
        {
            "name": result.get("title") or raw,
            "address": result.get("address") or "",
            "location": {"lat": float(lat), "lng": float(lng)},
            "resolved_by": "geocoder",
        },
        None,
    )


@tool(
    name="plan_route",
    description=(
        "Measure the real distance and travel time between two places using a map "
        "service (Tencent first, Amap as a fallback). "
        "Use it to check whether a plan is physically possible (e.g. can you visit two "
        "attractions in one afternoon), not for sightseeing content. "
        "Both `from_place` and `to_place` accept a place name ('宽窄巷子') or "
        "'lat,lng' coordinates ('30.669,104.063', latitude first) -- coordinates are "
        "unambiguous and skip one geocoding request, so prefer them when you already "
        "have them from an earlier tool result. "
        "`mode` is driving / walking / transit. The result is in METERS and MINUTES, "
        "exactly as the service returns them -- do the unit conversion yourself. "
        "**Always pass `city`** (e.g. '成都') when both ends are in the same city as "
        "the trip you are planning. Without it, a bare name like '锦里' can resolve to "
        "a same-named place in another province and the distance will be nonsense "
        "('锦里' without a city resolves to Shanghai). "
        "For transit the result also carries `segments`: an ordered chain of `walk` and "
        "`ride` steps, each ride naming the line ('地铁1号线') and its boarding / alighting "
        "stops. Quote those names as given; never add trains, directions or timetables "
        "that are not in `segments`. "
        "If it returns an error for transit, say the route could not be found; never "
        "invent a distance or duration."
    ),
    parameters={
        "type": "object",
        "properties": {
            "from_place": {
                "type": "string",
                "description": (
                    "start point: a place name, or 'lat,lng' with latitude first "
                    "(e.g. '30.669,104.063')"
                ),
            },
            "to_place": {
                "type": "string",
                "description": (
                    "end point: a place name, or 'lat,lng' with latitude first"
                ),
            },
            "mode": {
                "type": "string",
                "description": "travel mode: driving / walking / transit",
                "enum": list(ROUTE_MODES),
                "default": DEFAULT_MODE,
            },
            "city": {
                "type": "string",
                "description": (
                    "city both places are in, e.g. '成都'. Pass it whenever you know it "
                    "-- it disambiguates names like '锦里' that exist in several provinces"
                ),
                "default": "",
            },
        },
        "required": ["from_place", "to_place"],
    },
)
def plan_route(
    from_place: str, to_place: str, mode: str = DEFAULT_MODE, city: str = ""
) -> str:
    """算两个地点之间的距离与耗时（JSON 文本）。"""
    if not isinstance(from_place, str) or not from_place.strip():
        return err("MapError: empty from_place")
    if not isinstance(to_place, str) or not to_place.strip():
        return err("MapError: empty to_place")

    mode_key = resolve_mode(mode)
    if mode_key is None:
        return err(
            "MapError: unsupported travel mode",
            mode=mode,
            supported=list(ROUTE_MODES),
            hint="Use one of: driving, walking, transit.",
        )

    if not _geo.has_any_key():
        return err(
            # 短错误只说"没配 Key"；**填哪个变量**放在 hint 里，且只在
            # ``_geo.NO_KEY_HINT`` 定义一次 —— 四家地图工具各抄一份的话，
            # 加回一家 provider 就会漏改其中几处（2026-10-19 三家启用时正是这样）。
            "MapError: no map API key configured",
            hint=_geo.NO_KEY_HINT,
        )

    # 公交只有**部分** provider 有：高德要城市编码，而本工具没有城市参数。
    # 当前生产走百度（有公交），这条分支走不到；判据用能力矩阵而不是"百度有没有 Key"，
    # 所以将来把 PROVIDERS 改窄时它仍然正确。**不许猜** —— 猜错就是一条用户会照着走的路线。
    if mode_key == "transit" and not _geo.transit_available():
        return err(
            "MapError: transit route is unavailable right now",
            mode="transit",
            reason="transit_not_supported_by_fallback",
            hint=(
                "Transit data comes only from the primary map provider. The backup "
                "provider has no transit coverage, so no route can be measured. Tell "
                "the user transit could not be checked and offer driving / walking; "
                "never estimate a distance or a duration."
            ),
        )

    city_key = city.strip() if isinstance(city, str) else ""
    origin, origin_error = _resolve_end(from_place, "from_place", city_key)
    if origin_error:
        return origin_error
    destination, destination_error = _resolve_end(to_place, "to_place", city_key)
    if destination_error:
        return destination_error

    assert origin is not None and destination is not None  # 上面已提前返回

    payload, request_error = _geo.route(
        mode_key,
        _tencent.format_lat_lng(origin["location"]["lat"], origin["location"]["lng"]),
        _tencent.format_lat_lng(
            destination["location"]["lat"], destination["location"]["lng"]
        ),
    )
    if request_error:
        return err(
            f"MapError: route query failed ({request_error})",
            mode=mode_key,
            hint="No map service could be reached; retry later.",
        )

    message, hint = _geo.check_status(payload)
    if message:
        return err(
            f"MapError: route query rejected: {message}",
            mode=mode_key,
            status=(payload or {}).get("status"),
            **_geo.error_extra(payload),
            hint=hint,
        )

    legs = parse_route_payload(payload)
    if not legs:
        return err(
            "MapError: no route found",
            mode=mode_key,
            **{"from": origin["name"], "to": destination["name"]},
            hint=(
                "No transit itinerary was returned for this pair -- report "
                "that the route could not be found and try another mode or another "
                "pair of places. Never make up a distance or a duration."
                if mode_key == "transit"
                else "No route was returned for this pair; check that both places are "
                "in mainland China and retry, or try another mode."
            ),
        )

    return json.dumps(
        {
            "from": origin,
            "to": destination,
            "mode": mode_key,
            **legs,
            "source": _geo.source_name(payload),
            **_geo.source_extra(payload),
            "note": (
                f"{_MODE_CN[mode_key]}路线，第一条推荐方案。距离单位是**米**、"
                "耗时单位是**分钟**，请自行换算后再讲给用户（例如 1280 米约 1.3 公里）。"
                "坐标是 GCJ-02。实际路况会有浮动，重要赶车/赶机的安排要留富余时间。"
                + (
                    "`segments` 是换乘链（walk / ride 交替）：ride 段带线路名与上/下车站，"
                    "**只报这里出现的线路名**，不要自行补车次、方向、首末班时间或票价；"
                    "取不到站名时如实说未知。没有 `segments` 说明这条方案只给到汇总，"
                    "此时不要编换乘细节。"
                    "`alternatives` 是另外几条候选方案（最多 2 条），结构与本条相同："
                    "**用户点名了交通方式就按它挑** —— 问「坐地铁」就选 `subway` 为 true 的，"
                    "问「坐公交」就选不是地铁的；本条不是那个方式时，用备选那一条回答，"
                    "并把它的距离耗时一起报出来。都没有符合的，才如实说没有该方式的方案。"
                    if mode_key == "transit"
                    else ""
                )
            ),
        },
        ensure_ascii=False,
    )
