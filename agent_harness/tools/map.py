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
   这条链**不含几何**（折线是给前端画的，见下一条），但它和几何是**同一次
   上游响应**的两份投影，所以返回值额外带一个 ``geometry_key``：折线按这个键
   落在库里，前端拿它画线，卡片与地图从此不可能各说各话（2026-12-07 修）。
   折线本身**不进模型上下文**，键只是一个短字符串。

## 两种入参写法（都是为了同一个目的：省配额、少歧义）

``from_place`` / ``to_place`` 既接受**地名**（"宽窄巷子"，内部先做一次正地理编码），
也接受 **``纬度,经度``**（"30.669,104.063"，直接调路线接口）。
坐标**无歧义**且少一次请求 —— "人民公园"全国有几十个，坐标只有一个。

形参名不叫 ``from`` 是因为 **``from`` 是 Python 关键字**（同 ``convert_currency``）。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

from agent_harness.registry import tool
from agent_harness.tools import _geo, _tencent
from agent_harness.tools._http import as_int, clamp_int, err
from agent_harness.tools._tencent import ROUTE_MODES

# 注意：**网络入口**一律走 ``_geo.xxx``（门面，内部再按模块属性调 ``_tencent`` /
# ``_amap``），不 ``from ... import xxx``。这样"读 Key / 发请求 / 选源"只有**一个**
# 可替换入口：离线用例只改 provider 一处，就能把整条网络路径摘掉。
# ``parse_lat_lng`` / ``format_lat_lng`` / ``ROUTE_MODES`` 是纯函数与常量，
# 不属于"可替换的网络入口"，留在 ``_tencent`` 里少一层转发。

__all__ = [
    "plan_route",
    "mark_location",
    "MAX_MARK_POINTS",
    "search_nearby",
    "parse_route_payload",
    "resolve_mode",
    "bind_geometry_sink",
    "geometry_fingerprint",
    "MAX_ROUTE_ALTERNATIVES",
    "ROUTE_MODES",
    "NEARBY_RADIUS_MIN",
    "NEARBY_RADIUS_MAX",
    "NEARBY_DEFAULT_RADIUS",
    "NEARBY_DEFAULT_LIMIT",
    "NEARBY_MAX_LIMIT",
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

#: ``plan_route`` 的 depart_time 只收 24 小时制 HH:MM。
_ROUTE_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

#: 腾讯 ``place/v1/search`` 周边检索（官方文档）：radius 单位米，取值 10~1000；
#: 不写 auto_extend 时默认 1，会在范围内结果不足时按 1/2/5 公里逐步扩大范围。
NEARBY_RADIUS_MIN = 10
NEARBY_RADIUS_MAX = 1000
NEARBY_DEFAULT_RADIUS = 1000
NEARBY_DEFAULT_LIMIT = 3
NEARBY_MAX_LIMIT = 5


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


#: 几何旁路（由 ``app.api.create_app`` 注入 ``store.geometry_put``）。
#:
#: **为什么折线不走返回值**：返回值要进模型上下文，一份公交几何 20~120 KB、
#: 三套方案几万个坐标 —— 模型看的是"几号线、几分钟"，从不看坐标。
#: 所以折线在这里落库，返回值只带一个 ``geometry_key``。
#:
#: **为什么要落库**：明细与折线本是**同一次响应**，以前却各走一条路（明细进
#: 产物、折线由前端按起终点现取并永久缓存）。2026-12-07 实测：同一对起终点
#: 隔十几天再查，腾讯首推从"9 号线 6.4 km"变成"13 号线 11.3 km"，于是卡片说
#: 9 号线、地图画 13 号线，点某一步还能对上另一条线 —— 谁都没错，只是两份快照
#: 不同时。落库之后，产物自带"当时那份折线"，前端不必再去问一次。
#:
#: 挂钩为空时（CLI 单跑、工具单测）什么都不做 —— 前端退回按起终点现取。
_geometry_sink: Any = None


def bind_geometry_sink(sink: Any) -> None:
    """接上几何的持久层（幂等）。传 ``None`` 就是断开。"""
    global _geometry_sink
    _geometry_sink = sink


def geometry_fingerprint(options: Any) -> str:
    """一套方案的内容指纹（12 位十六进制），用来区分"同起终点的不同走法"。

    取**整套 options 的规范化 JSON**，而不是"第一条的线路名"：线路名相同、
    站序不同的两套走法也必须分开（同一条线两端各换乘一次是常见事）。
    """
    try:
        raw = json.dumps(
            options, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
    except (TypeError, ValueError):
        return ""
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _geometry_sidecar(
    payload: Any, origin: str, destination: str
) -> tuple[str, dict[str, Any]] | None:
    """这次响应里的逐段折线 -> ``(几何键, 可直接画的几何)``；凑不出返回 ``None``。

    返回的形状与 ``/api/transit_path`` **完全一致**（``legs`` + ``options``），
    前端两条通路共用一套渲染，不需要知道这份几何是刚取的还是产物自带的。

    键里带指纹：同起终点重新规划得到的是**另一行** —— 不这样的话，重排一次就
    又回到"卡片一套、地图另一套"的老毛病。
    """
    routes = (payload.get("result") or {}).get("routes") or []
    if not isinstance(routes, list):
        return None

    options: list[dict[str, Any]] = []
    for idx, raw in enumerate(routes[:_tencent.MAX_TRANSIT_OPTIONS]):
        if not isinstance(raw, dict):
            continue
        # 只要画得出来的腿：上游偶尔只给站名不给折线，那种腿在图上是一条
        # 「凭空出现」的短线。与 ``mapview.sanitize_geometry`` 同一条口径。
        raw_legs = raw.get("geometry")
        legs = [
            leg
            for leg in (raw_legs if isinstance(raw_legs, list) else [])
            if isinstance(leg, dict) and len(leg.get("points") or []) >= 2
        ]
        if not legs:
            continue
        option: dict[str, Any] = {"variant": idx, "legs": legs}
        distance = as_int(raw.get("distance"))
        if distance is not None and distance > 0:
            option["distance_meters"] = distance
        duration = as_int(raw.get("duration"))
        if duration is not None and duration > 0:
            option["duration_minutes"] = duration
        options.append(option)

    if not options:
        return None

    first = options[0]
    body: dict[str, Any] = {
        "ok": True,
        "mode": "transit",
        "source": _geo.source_name(payload),
        "legs": first["legs"],
        "options": options,
    }
    for field in ("distance_meters", "duration_minutes"):
        if field in first:
            body[field] = first[field]

    fingerprint = geometry_fingerprint(options)
    if not fingerprint:
        return None
    key = "|".join(("transit", "transit", str(origin), str(destination), fingerprint))
    return key, body


def _emit_geometry(
    key: str, body: dict[str, Any], origin: str, destination: str
) -> bool:
    """把几何交给旁路落库。存不了只是"没有产物自带几何"，**绝不拖垮算路线**。"""
    if _geometry_sink is None:
        return False
    try:
        return bool(
            _geometry_sink(
                key=key,
                kind="transit",
                mode="transit",
                origin=origin,
                destination=destination,
                payload=body,
            )
        )
    except Exception:  # noqa: BLE001 —— 见 docstring
        return False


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


#: 一次最多同时标记多少个地点。再多地图上的标签会糊成一片，模型也来不及把
#: 地址都念清楚；超过直接报错，让模型分批或先问用户。
MAX_MARK_POINTS = 10

#: 行政区/区域类地名的后缀（如「福田区」「婺源县」「粤海街道」）。
#: 注意把较长的后缀排在前面，匹配时优先吃掉「自治县」「自治区」「新区」。
_REGION_SUFFIX_RE = re.compile(r"(?:自治区|自治县|自治州|新区|街道|区|县|旗|省|市)$")

#: 长得像行政区、其实是普通地物/商圈的词尾 —— 这些仍走 POI 检索（如
#: 「宽窄巷子景区」不能用地理编码取景区中心，会偏到街道中心）。
_REGION_NOT_ADMIN_RE = re.compile(
    r"(?:景区|风景区|小区|园区|校区|厂区|片区|街区|社区|城区|市区|郊区|地区"
    r"|灾区|库区|营区|院区|展区|赛区|专区|辖区|疫区|禁区|老区|商业区|商务区"
    r"|住宅区|工业区|生活区|休闲区|度假区|旅游区|示范区|保税区|超市|菜市|夜市"
    r"|集市|花市|门市)$"
)


def _is_admin_region(text: str) -> bool:
    """判断地名是不是行政区/区域（区、县、旗、街道、省、市）。

    只认后缀并排除「景区/小区/商圈」等普通地物。真正的歧义不在这里处理，
    而在 ``_region_query``：同一个区名全国可能重名（实测 ``geocode("南山区")``
    会落到黑龙江鹤岗），必须先锁定城市。
    """
    raw = text.strip()
    if len(raw) < 2 or not _REGION_SUFFIX_RE.search(raw):
        return False
    return not _REGION_NOT_ADMIN_RE.search(raw)


def _region_query(raw: str, city: str) -> tuple[str, str] | None:
    """给行政区地名补全城市，返回 ``(地理编码用的查询串, 用于校验的城市简称)``。

    没有城市上下文时，只有自带足够地名信息的写法才放行（如「深圳市南山区」
    「北京朝阳区」「广东省」「都江堰市」）；**光秃秃的区/县/街道名**（「福田区」
    「南山区」）一律返回 ``None``，让调用方先问清城市再查 —— 宁可多问一句，
    也不能把「南山区」标到外省同名区去。
    """
    raw = raw.strip()
    city = city.strip()
    base = _REGION_SUFFIX_RE.sub("", raw)
    if city:
        short = re.sub(r"市$", "", city) or city
        if raw.startswith(city) or (short and raw.startswith(short)):
            return raw, short
        # 省/市名本身已完整（「广东省」「都江堰市」），不拿对话里的城市去拼
        # 「深圳广东省」；这类地名也不需要再按城市校验。
        if raw.endswith("省") or raw.endswith("市"):
            return raw, ""
        # 自带城市/区划前缀的完整写法（「北京朝阳区」「深圳市南山区」）
        # 直接查原词，城市只用于校验：对不上就报错，不拼成「深圳北京朝阳区」。
        if len(base) >= 3:
            return raw, short
        return f"{city}{raw}", short

    # 省/市名本身自带完整信息（「广东省」「都江堰市」），不需要再补城市
    if raw.endswith("省") or raw.endswith("市"):
        return raw, ""

    # 区/县/街道名本身只有 2 个字（「南山」「福田」「粤海」）—— 全国重名太多
    if len(base) >= 3:
        return raw, ""
    return None


def _resolve_admin_region(
    raw: str, city: str = ""
) -> tuple[dict[str, Any] | None, str | None]:
    """行政区/区域 -> 腾讯地理编码返回的**中心代表点**（GCJ-02）。

    为什么不能用 POI 搜索：``_resolve_by_city`` 取第一条 POI，实测「南山区」
    会取到「南山区科技园」、「朝阳区」会取到「朝阳区中医医院」—— 拿一栋楼
    代表整个区是错的。腾讯地理编码对行政区会返回一个代表点（``level=2``、
    ``deviation≈1000``），并给出 ``address`` / ``adcode``；它**不返回边界**，
    所以产物里带 ``region: true`` 与 ``note``，回答也必须说明这是区中心大致
    位置、不是行政区边界。
    """
    built = _region_query(raw, city)
    if built is None:
        return None, err(
            f"MapError: region name is ambiguous ({raw})",
            place=raw,
            need_city=True,
            hint=(
                "Ask the user which city this district/county belongs to, then call "
                "mark_location again with city (e.g. city='深圳'). Do not guess."
            ),
        )

    query, city_short = built
    payload, request_error = _geo.geocode(query)
    if request_error:
        return None, err(
            f"MapError: geocoding failed for place ({request_error})",
            place=raw,
            hint="No map service could be reached; retry later.",
        )

    message, hint = _geo.check_status(payload)
    if message:
        return None, err(
            f"MapError: geocoding rejected for place: {message}",
            place=raw,
            status=(payload or {}).get("status"),
            **_geo.error_extra(payload),
            hint=hint,
        )

    result = (payload or {}).get("result") or {}
    location = result.get("location") or {}
    lat, lng = location.get("lat"), location.get("lng")
    if lat is None or lng is None:
        return None, err(
            f"MapError: could not locate place",
            place=raw,
            hint="Pass a fuller name with city, e.g. '深圳市南山区'.",
        )

    address = str(result.get("address") or "")
    title = str(result.get("title") or raw)
    # 城市对不上 / 查到的根本不是这个区（比如问的是区却返回了某个村）→ 宁可报错
    if city_short and city_short not in address:
        return None, err(
            f"MapError: could not locate {raw} in {city}",
            place=raw,
            city=city,
            address=address,
            hint="The region name may not belong to this city; confirm with the user.",
        )
    base = _REGION_SUFFIX_RE.sub("", raw)
    if base and base not in title and base not in address:
        return None, err(
            f"MapError: could not locate region {raw}",
            place=raw,
            address=address,
            hint="Pass the official district/county name, e.g. '福田区'.",
        )

    ad_info = result.get("ad_info") or {}
    return (
        {
            "name": title,
            "address": address,
            "location": {"lat": float(lat), "lng": float(lng)},
            "resolved_by": "geocoder",
            "region": True,
            "level": result.get("level"),
            "deviation_m": result.get("deviation"),
            "adcode": ad_info.get("adcode") if isinstance(ad_info, dict) else None,
            "note": "行政区中心代表点（腾讯地理编码），不是行政区边界或范围",
        },
        None,
    )


def _resolve_origin(
    raw: str, city: str = ""
) -> tuple[dict[str, Any] | None, str | None]:
    """把「离我多远」的参照点解析成坐标：支持 lat,lng 或地名。"""
    raw = raw.strip()
    if not raw:
        return None, err("MapError: origin is empty")
    latlng = _tencent.parse_lat_lng(raw)
    if latlng:
        lat, lng = float(latlng[0]), float(latlng[1])
        if not (3 < lat < 54 and 73 < lng < 136):
            return None, err(
                "MapError: origin outside supported map area",
                origin=raw,
                hint="Use the user's GCJ-02 coordinates from [本条消息附带位置].",
            )
        return {
            "name": "我的位置",
            "location": {"lat": lat, "lng": lng},
            "resolved_by": "coordinates",
        }, None
    try:
        if _is_admin_region(raw):
            point, error = _resolve_admin_region(raw, city)
        else:
            point, error = _resolve_end(raw, "place", city)
    except (KeyError, TypeError, ValueError):
        point, error = None, err("MapError: invalid origin", origin=raw)
    if error or not point or not isinstance(point.get("location"), dict):
        return None, error or err(
            "MapError: could not locate origin",
            origin=raw,
            hint="Ask the user for their location or a reference place.",
        )
    loc = point["location"]
    try:
        lat, lng = float(loc["lat"]), float(loc["lng"])
    except (KeyError, TypeError, ValueError):
        return None, err("MapError: invalid origin", origin=raw)
    if not (3 < lat < 54 and 73 < lng < 136):
        return None, err("MapError: origin outside supported map area", origin=raw)
    return {
        "name": point.get("name") or raw,
        "address": point.get("address") or "",
        "location": {"lat": lat, "lng": lng},
        "resolved_by": point.get("resolved_by") or "geocoder",
    }, None


@tool(
    name="mark_location",
    description=(
        "Show one or more places on the map without directions. Use for '在哪里' or "
        "'标出来'. For several places in one request pass `places` (up to 10) so they "
        "are marked together and the map fits all of them. For an administrative "
        "region (district/county/street, e.g. 福田区) pass its `city`: it is marked at "
        "the region's representative centre from geocoding, NOT its boundary; if the "
        "city is unknown ask the user first. If the user asks how far a place is from "
        "them (or from another reference point), pass `origin` ('lat,lng' from the "
        "attached user location, or a place name): each result then carries "
        "`distance_meters`, a straight-line (great-circle) distance, NOT a walking or "
        "driving distance. Never invent another stop. For directions use plan_route."
    ),
    parameters={
        "type": "object",
        "properties": {
            "place": {
                "type": "string",
                "description": "One place name or GCJ-02 'lat,lng' (latitude first)",
            },
            "places": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Several places to mark in one call (max 10), e.g. "
                    "['福田区市民中心', '深圳湾公园', '世界之窗']"
                ),
            },
            "city": {
                "type": "string",
                "description": (
                    "City if known, e.g. 深圳. Required to disambiguate a bare "
                    "district/county/street name (e.g. 福田区)."
                ),
            },
            "origin": {
                "type": "string",
                "description": (
                    "Optional reference point for a straight-line distance: the "
                    "user's GCJ-02 'lat,lng' (from [本条消息附带位置], latitude first) "
                    "or a place name. When given, results include distance_meters."
                ),
            },
        },
    },
)
def mark_location(
    place: str = "",
    city: str = "",
    places: list[str] | None = None,
    origin: str = "",
) -> str:
    """标一个或多个地点，不请求路径；区/县/街道走地理编码取中心代表点。

    传 `origin` 时给每个点补 `distance_meters`（球面直线距离，不是路程）。
    """
    city = city.strip() if isinstance(city, str) else ""
    origin = origin.strip() if isinstance(origin, str) else ""

    raws: list[str] = []
    if isinstance(place, str) and place.strip():
        raws.append(place.strip())
    if isinstance(places, str) and places.strip():
        # 模型偶尔把数组写成逗号串，宽容当成一项，总比直接报错强
        raws.append(places.strip())
    elif isinstance(places, list):
        for item in places:
            if isinstance(item, str) and item.strip():
                raws.append(item.strip())

    # 去重保序：同一次调用里重复写同一个地点只标一次
    uniq: list[str] = []
    seen: set[str] = set()
    for raw in raws:
        key = re.sub(r"\s+", "", raw)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(raw)

    if not uniq:
        return err("MapError: place or places is required")
    if len(uniq) > MAX_MARK_POINTS:
        return err(
            f"MapError: too many places (max {MAX_MARK_POINTS})",
            count=len(uniq),
            max=MAX_MARK_POINTS,
            hint="Mark at most 10 places per call; ask the user to narrow the list.",
        )

    if not _geo.has_any_key() and not all(
        _tencent.parse_lat_lng(raw) for raw in uniq
    ):
        return err("MapError: no map API key configured", hint=_geo.NO_KEY_HINT)

    single = len(uniq) == 1
    points: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    for raw in uniq:
        try:
            if _is_admin_region(raw):
                point, error = _resolve_admin_region(raw, city)
            else:
                point, error = _resolve_end(raw, "place", city)
        except (KeyError, TypeError, ValueError):
            point, error = None, err("MapError: invalid location", place=raw)
        if error:
            if single:
                return error
            raw_error = error
            try:
                parsed = json.loads(error)
                if isinstance(parsed, dict) and parsed.get("error"):
                    raw_error = str(parsed["error"])
            except (TypeError, ValueError):
                pass
            failed.append({"place": raw, "error": raw_error})
            continue
        if not point or not isinstance(point.get("location"), dict):
            if single:
                return err("MapError: invalid location", place=raw)
            failed.append({"place": raw, "error": "MapError: invalid location"})
            continue
        loc = point["location"]
        if not (3 < float(loc["lat"]) < 54 and 73 < float(loc["lng"]) < 136):
            if single:
                return err("MapError: location outside supported map area")
            failed.append(
                {"place": raw, "error": "MapError: location outside supported map area"}
            )
            continue
        item = dict(point)
        item.setdefault("name", raw)
        points.append(item)

    if not points:
        return err(
            "MapError: could not locate any of the places",
            failed=failed,
            hint="Check the place names or ask the user to clarify.",
        )

    origin_point: dict[str, Any] | None = None
    if origin:
        origin_point, origin_error = _resolve_origin(origin, city)
        if origin_error:
            return origin_error
        o_loc = origin_point["location"]
        for item in points:
            p_loc = item["location"]
            item["distance_meters"] = round(
                _haversine_meters(
                    float(o_loc["lat"]),
                    float(o_loc["lng"]),
                    float(p_loc["lat"]),
                    float(p_loc["lng"]),
                ),
                1,
            )

    if single:
        # 保持单点产物形状不变：老版本前端与历史产物都按 mode="point" 读
        out = {"mode": "point", **points[0]}
        if origin_point:
            out["origin"] = origin_point
            out["distance_note"] = (
                "distance_meters 是按两点坐标计算的球面直线距离（估算），"
                "不是步行或驾车路程。"
            )
        return json.dumps(out, ensure_ascii=False)

    out = {
        "mode": "points",
        "count": len(points),
        "points": points,
        "note": f"已标记 {len(points)} 处，地图会自动缩放到全部标记点。",
    }
    if origin_point:
        out["origin"] = origin_point
        out["distance_note"] = (
            "每个点的 distance_meters 是按两点坐标计算的球面直线距离（估算），"
            "不是步行或驾车路程。"
        )
    if failed:
        out["failed"] = failed
        out["note"] += f" 另有 {len(failed)} 处没有找到，未标记；不要编造它们的位置。"
    return json.dumps(out, ensure_ascii=False)


#: 车次号形状（G/D/C/K/T/Z + 数字）。市内公交/地铁不会有这种线路名。
_TRAIN_SERVICE_RE = re.compile(r"^[GDCKTZ]\d{1,5}$")


def _rail_service_line(legs: dict[str, Any]) -> str:
    """公交方案里出现车次号就返回它（主方案与备选都看），没有返回空串。

    只认 ``kind == "ride"`` 的 ``line`` —— 步行段没有 line；地铁"2号线"、
    "M175路" 都不会误命中。
    """
    variants = [legs] + list((legs or {}).get("alternatives") or [])
    for variant in variants:
        for seg in (variant or {}).get("segments") or []:
            if not isinstance(seg, dict) or seg.get("kind") != "ride":
                continue
            line = str(seg.get("line") or "").strip().upper()
            if _TRAIN_SERVICE_RE.match(line):
                return line
    return ""


def _route_depart_window(depart_text: str, duration_minutes: Any) -> tuple[str, str, bool] | None:
    """把 ``HH:MM`` + 耗时换成 (出发, 预计到达, 是否次日)；格式不对返回 None。"""
    match = _ROUTE_HHMM.match(str(depart_text or "").strip())
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2))
    start = hour * 60 + minute
    try:
        span = float(duration_minutes)
    except (TypeError, ValueError):
        span = 0
    if not math.isfinite(span) or span < 0:
        span = 0
    total = start + int(round(span))
    next_day = total >= 24 * 60
    total %= 24 * 60
    return (
        f"{start // 60:02d}:{start % 60:02d}",
        f"{total // 60:02d}:{total % 60:02d}",
        next_day,
    )


@tool(
    name="plan_route",
    description=(
        "Measure the real distance and travel time between two places using a map "
        "service (Tencent first, Amap as a fallback). "
        "For a single map pin use mark_location instead. "
        "Call it when the user explicitly asks for a route / how to get between two "
        "places / how far or how long, when they accept your offer to draw a planned "
        "itinerary on the map, or when another tool's flow requires route checks "
        "(e.g. `search_nearby` candidates). "
        "Use it for in-city sightseeing routes and legs. Cross-city public transport "
        "belongs to `plan_intercity`; use `plan_route(mode='driving')` across cities only "
        "when the user explicitly asks to drive. Follow the route rules in your instructions: "
        "give the routes a cross-city trip or sightseeing plan requires directly (one "
        "`plan` label per option so each option is grouped separately) -- never end by "
        "asking whether to draw the route on the map. Do not silently 'verify' an "
        "itinerary's feasibility with extra calls. "
        "When drawing a multi-stop itinerary, call it once per consecutive pair of "
        "stops (arrival/hotel -> first stop, then stop -> stop each day), in the same "
        "turn. The stops must be exactly the places of the same reply's itinerary (same "
        "names, count and order) -- never draw a different set of stops than the plan the "
        "reply describes. "
        "Both `from_place` and `to_place` accept a place name ('宽窄巷子') or "
        "'lat,lng' coordinates ('30.669,104.063', latitude first). Pass the place "
        "NAME when you already have one (e.g. from `search_nearby` / `poi_info`) so "
        "the route card can show the spot name; use 'lat,lng' only when the place "
        "has no name. "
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
        "invent a distance or duration. "
        "When the leg is part of a schedule (e.g. drawing a day-by-day itinerary), pass "
        "`depart_time` ('HH:MM'): the result echoes it and returns the predicted "
        "`arrive_time` (departure + duration), which the route card shows as "
        "departure -> arrival. Chain legs with the previous leg's `arrive_time`."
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
            "plan": {
                "type": "string",
                "description": (
                    "optional label when recommending several alternative routes "
                    "(e.g. '路线一：亲子轻松线' / '路线二：山海风光线'); call once per leg "
                    "with the same label for one route -- the route page groups legs with "
                    "the same label and shows different labels as separate selectable plans"
                ),
                "default": "",
            },
            "depart_time": {
                "type": "string",
                "description": (
                    "optional planned departure time 'HH:MM' for this leg. Pass it when the "
                    "leg is part of a schedule (e.g. a day-by-day itinerary): the result "
                    "echoes `depart_time` and returns the predicted `arrive_time` "
                    "(departure + duration). Chain legs with the previous leg's `arrive_time`."
                ),
                "default": "",
            },
        },
        "required": ["from_place", "to_place"],
    },
)
def plan_route(
    from_place: str, to_place: str, mode: str = DEFAULT_MODE, city: str = "",
    plan: str = "", depart_time: str = "",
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

    depart_text = str(depart_time or "").strip()
    if depart_text and not _ROUTE_HHMM.match(depart_text):
        return err(
            "MapError: invalid depart_time, expected HH:MM",
            depart_time=depart_time,
            hint="Pass the planned departure time as 24h 'HH:MM', e.g. '09:00'.",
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

    # 先落成字符串：几何键与上游请求必须用**同一个**坐标文本，否则产物自带的
    # 几何和"按起终点现取"那条通路会算出两个键。
    origin_text = _tencent.format_lat_lng(
        origin["location"]["lat"], origin["location"]["lng"]
    )
    destination_text = _tencent.format_lat_lng(
        destination["location"]["lat"], destination["location"]["lng"]
    )

    payload, request_error = _geo.route(mode_key, origin_text, destination_text)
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

    # 公交方案里冒出车次号（G3432 / D... / C...）→ 这是跨城铁路，不是市内公交。
    # 腾讯偶尔把城际列车当"公交线路"返回；照常当市内段落地，地图上就只剩一张
    # "公交 · 45 分钟"卡片、没有高铁线（2026-12-24 贵阳北→遵义实测）。
    # 直接挡回去，让模型改用 plan_intercity 拿真实车次并画跨城段。
    if mode_key == "transit":
        train_line = _rail_service_line(legs)
        if train_line:
            return err(
                "MapError: this segment is a cross-city train, not local transit",
                mode=mode_key,
                line=train_line,
                **{"from": origin["name"], "to": destination["name"]},
                hint=(
                    "Call plan_intercity(from_place=..., to_place=..., mode='rail') for "
                    "cross-city rail legs (including transfer-city legs such as "
                    "贵阳北→遵义). It returns real 12306 trains and draws the rail "
                    "segment on the map; plan_route is only for trips within one city."
                ),
            )

    # 公交：把这次响应里的折线随产物落库，返回值只留一个键。
    # 落库失败（没有挂钩 / 库写不进去）就不给键 —— 前端退回按起终点现取，
    # 功能不受影响，只是又回到"可能不同源"的老行为。
    geometry_key = ""
    if mode_key == "transit":
        sidecar = _geometry_sidecar(payload, origin_text, destination_text)
        if sidecar is not None:
            candidate, body = sidecar
            if _emit_geometry(candidate, body, origin_text, destination_text):
                geometry_key = candidate

    out: dict[str, Any] = {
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
    }
    if geometry_key:
        # 地图据此取"这一次排的折线"，与上面 segments 同源。
        # 模型看不到它指向的坐标，只看到一个键。
        out["geometry_key"] = geometry_key
    plan_label = str(plan or "").strip()[:60]
    if plan_label:
        # 多套备选路线（推荐两套游览路线）时模型给每套路线一个标签：
        # 路线页据此把同标签的各段归为一组、不同标签分成可选方案。
        out["plan"] = plan_label
    if depart_text:
        window = _route_depart_window(depart_text, legs.get("duration_minutes"))
        if window:
            out["depart_time"], out["arrive_time"], next_day = window
            if next_day:
                out["arrive_next_day"] = True
            out["note"] += (
                " depart_time 是这段路的计划出发时间，arrive_time 是按耗时推算的预计到达时间。"
            )
    return json.dumps(out, ensure_ascii=False)


# ----------------------------------------------------------------------
# search_nearby：地图周边的候选发现（不是逐个 poi_info）
# ----------------------------------------------------------------------


def _nearby_float(value: Any) -> float | None:
    """宽容转成有限浮点数；脏值返回 None（不把它当 0）。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _haversine_meters(
    origin_lat: float, origin_lng: float, lat: float, lng: float
) -> float:
    """两点 GCJ-02 的球面直线距离（米）。只在腾讯没给 ``_distance`` 时补算。"""
    earth_radius = 6371000.0
    p1, p2 = math.radians(origin_lat), math.radians(lat)
    dp = p2 - p1
    dl = math.radians(lng - origin_lng)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * earth_radius * math.asin(min(1.0, math.sqrt(a)))


_STAY_TYPES = {
    "公寓": ("酒店式公寓", "公寓酒店", "公寓式酒店", "短租公寓", "服务式公寓"),
    "青年旅舍": ("青年旅舍", "青旅", "青年旅社"),
    "民宿": ("民宿", "客栈"),
    "宾馆": ("宾馆", "旅馆", "招待所"),
    "酒店": ("酒店",),
}


def _stay_type(title: str, category: str) -> str:
    """先排除非住宿，再用具体店名纠正腾讯的泛类目（如「其它酒店宾馆」）。"""
    if any(word in title for word in ("餐厅", "自助餐", "停车场", "宴会厅", "会议室", "健身房")):
        return ""
    if category and not category.startswith(("住宿", "酒店", "宾馆", "民宿", "旅馆", "客栈", "青旅", "青年旅舍", "公寓式酒店")):
        return ""
    detail = category.split(":")[-1]
    if detail in ("酒店宾馆", "其它酒店宾馆", "其他酒店宾馆"):
        detail = ""
    for text in (title, detail):
        # 名称中的“酒店”不如民宿、青旅等明确，留到最后兜底。
        for kind in ("民宿", "青年旅舍", "宾馆"):
            if any(word in text for word in _STAY_TYPES[kind]):
                return kind
        if "公寓" in text and category.startswith(("住宿", "酒店")):
            return "公寓"
        if any(word in text for word in _STAY_TYPES["公寓"]):
            return "公寓"
    if "酒店" in title or "酒店" in detail or category.startswith("酒店"):
        return "酒店"
    return "住宿" if category.startswith("住宿") else ""


def _nearby_matches_keyword(title: str, category: str, keyword: str) -> bool:
    """名称或腾讯类别包含关键字才算命中。

    统一去空白、忽略大小写。腾讯会把「日月园」这类公园归到「旅游景点:公园」，
    只看名称会把合法公园全过滤掉；而只看类别又会放进周边无关餐饮。
    两个字段任一命中是关键字的真实子串即可。
    """
    needle = "".join(keyword.split()).casefold()
    if not needle:
        return False
    haystack = "".join(f"{title} {category}".split()).casefold()
    return needle in haystack


def _nearby_fallback(center_name: str, keyword: str, reason: str) -> dict[str, Any]:
    """地图周边没有结果时给模型的降级指引（正常 JSON，不写 ``error``）。"""
    return {
        "tool": "search",
        "query": f"{center_name}附近 {keyword}".strip(),
        "reason": reason,
        "hint": (
            "地图周边没有可用结果。请改用 search 搜网页找候选，再用 plan_route "
            "核实距离；不要猜附近有哪些地点，也不要编造距离。"
        ),
    }


@tool(
    name="search_nearby",
    description=(
        "Discover real nearby places around a point using Tencent Map POI nearby search. "
        "Use this FIRST for '附近/周边还有什么公园、景点、博物馆、吃的…' instead of web "
        "search or repeated poi_info calls. Give `keyword` (one concrete category, e.g. "
        "'公园' or '博物馆'), and the center either as `lat`+`lng` (prefer the user's "
        "browser location coordinates from the message) or as `city` (a place name or "
        "address such as '深圳技术大学' / '创景路' that can be geocoded). "
        "`radius` is in metres (10-1000, default 1000); Tencent automatically expands "
        "the area when results are sparse. For lodging use 酒店, 民宿, 宾馆, 青年旅舍, "
        "公寓 or 住宿 (all types). Lodging uses a strict straight-line cutoff "
        "(default 1000 m); report the cutoff and ask before expanding. "
        "For a normal nearby question keep `limit` "
        "at 3 (do NOT raise it to 5 unless the user explicitly asks for more than "
        "three candidates; hard max 5) "
        "places sorted by real straight-line distance, each with name, address, "
        "location ({lat,lng}, GCJ-02), distance_meters and category. "
        "Results carry NO prices: never attach hotel prices from another tool "
        "(e.g. search_live_hotels) to these POI names, and do not claim these are "
        "the cheapest or price-ranked places. "
        "For lodging only call plan_route if directions are requested. "
        "For other places call plan_route for the nearest 2-3 results in ONE assistant turn "
        "(parallel tool calls) to get real travel distance/time; do NOT call poi_info "
        "for each candidate during nearby discovery. If results is empty or the map "
        "fails, fall back to web search only for non-lodging queries."
    ),
    parameters={
        "type": "object",
        "properties": {
            "keyword": {
                "type": "string",
                "description": (
                    "one concrete place category to look for nearby, e.g. '公园', "
                    "'博物馆', '景点', '餐厅' (max 96 UTF-8 bytes)"
                ),
            },
            "lat": {
                "type": "number",
                "description": (
                    "center latitude (GCJ-02, same as Tencent Map). Prefer this + lng "
                    "when the user's location coordinates are known."
                ),
            },
            "lng": {
                "type": "number",
                "description": "center longitude (GCJ-02); must be supplied together with lat",
            },
            "city": {
                "type": "string",
                "description": (
                    "center place name / address when lat,lng are not supplied, e.g. "
                    "'深圳技术大学' or '创景路'. It can also serve as a readable label "
                    "when coordinates are supplied."
                ),
                "default": "",
            },
            "radius": {
                "type": "integer",
                "description": (
                    "nearby search radius in metres, 10-1000 (default 1000). "
                    "For lodging pass the user's full distance in metres even above 1000; "
                    "coverage beyond 1000 depends on map expansion."
                ),
                "default": NEARBY_DEFAULT_RADIUS,
            },
            "limit": {
                "type": "integer",
                "description": "how many nearest matches to return: 1-5 (default 3)",
                "default": NEARBY_DEFAULT_LIMIT,
            },
        },
        "required": ["keyword"],
    },
)
def search_nearby(
    keyword: str,
    lat: float | None = None,
    lng: float | None = None,
    city: str = "",
    radius: int = NEARBY_DEFAULT_RADIUS,
    limit: int = NEARBY_DEFAULT_LIMIT,
    *, _price_pool: bool = False,
) -> str:
    """用腾讯地点检索的周边模式找最近的候选 POI（JSON 文本）。"""
    if not isinstance(keyword, str) or not keyword.strip():
        return err(
            "NearbyError: empty keyword",
            hint="Pass a concrete category to look for, e.g. '公园' or '博物馆'.",
        )
    keyword = keyword.strip()
    keyword = {"青旅": "青年旅舍", "旅馆": "宾馆", "客栈": "民宿"}.get(keyword, keyword)
    lodging = keyword == "住宿" or keyword in _STAY_TYPES
    fallback_hint = (
        "请说明本次无法核实附近住宿和距离，不要用网页或全城结果补齐。"
        if lodging else "Fall back to the web `search` tool for candidates; never invent nearby places or distances."
    )
    if lodging and (type(radius) is not int or radius <= 0):
        return err("NearbyError: 住宿搜索范围必须是正整数，单位为米")
    if len(keyword.encode("utf-8")) > 96:
        return err(
            "NearbyError: keyword too long",
            hint="腾讯地点检索 keyword 最多 96 个字节，请缩短关键词（例如只写「公园」）。",
        )

    if not _geo.has_any_key():
        return err(
            "NearbyError: no map API key configured",
            hint=_geo.NO_KEY_HINT + " " + fallback_hint,
        )

    lat_value = _nearby_float(lat) if lat is not None else None
    lng_value = _nearby_float(lng) if lng is not None else None
    if (lat is not None and lat_value is None) or (lng is not None and lng_value is None):
        return err(
            "NearbyError: invalid coordinates",
            hint="lat/lng must be finite numbers; omit both and use city instead.",
        )
    if (lat_value is None) != (lng_value is None):
        return err(
            "NearbyError: both lat and lng are required together",
            hint="Pass both lat and lng, or omit both and pass city='place name'.",
        )
    if lat_value is not None and not (-90.0 <= lat_value <= 90.0):
        return err("NearbyError: latitude out of range (must be -90..90)")
    if lng_value is not None and not (-180.0 <= lng_value <= 180.0):
        return err("NearbyError: longitude out of range (must be -180..180)")

    city_key = city.strip() if isinstance(city, str) else ""
    if lat_value is not None and lng_value is not None:
        center: dict[str, Any] = {
            "name": city_key or "用户提供的位置",
            "location": {"lat": lat_value, "lng": lng_value},
            "resolved_by": "coordinates",
        }
    else:
        if not city_key:
            return err(
                "NearbyError: missing center",
                hint=(
                    "Pass the user's lat and lng, or pass city='place name/address' "
                    "(e.g. '深圳技术大学'). Do not guess the user's position."
                ),
            )
        origin, origin_error = _resolve_end(city_key, "city", "")
        if origin_error or not origin:
            # 无法确定中心点时优先请求坐标。
            return err(
                "NearbyError: could not resolve the center place",
                city=city_key,
                hint=(
                    "Map geocoding could not locate that place. If the user's lat/lng "
                    "is available, call search_nearby again with coordinates; otherwise "
                    + fallback_hint
                ),
            )
        center = {
            "name": origin.get("name") or city_key,
            "address": origin.get("address") or "",
            "location": origin.get("location") or {},
            "resolved_by": origin.get("resolved_by") or "geocoder",
            "query": city_key,
        }

    radius_used = clamp_int(
        radius, NEARBY_RADIUS_MIN, NEARBY_RADIUS_MAX, NEARBY_DEFAULT_RADIUS
    )
    limit_used = 20 if lodging and _price_pool else clamp_int(limit, 1, NEARBY_MAX_LIMIT, NEARBY_DEFAULT_LIMIT)
    center_location = center.get("location") or {}
    center_lat = float(center_location["lat"])
    center_lng = float(center_location["lng"])

    # 周边检索官方 boundary：nearby(lat,lng,radius[,auto_extend])。
    # 腾讯单次半径上限 1000 米。更远的住宿只从扩圈候选中选，仍按用户上限过滤。
    auto_extend = not lodging or radius > NEARBY_RADIUS_MAX
    boundary = (
        f"nearby({center_lat:.6f},{center_lng:.6f},{radius_used},{int(auto_extend)})"
    )
    payload, request_error = _geo.poi_search(
        "公寓式酒店" if keyword == "公寓" else keyword,
        boundary,
        page_size=20,
        page_index=1,
        orderby="_distance",
    )
    if request_error:
        return err(
            f"NearbyError: place search failed ({request_error})",
            hint=fallback_hint,
        )
    if payload is None:
        return err(
            "NearbyError: place search returned no payload",
            hint=fallback_hint,
        )

    message, hint = _geo.check_status(payload)
    status = as_int((payload or {}).get("status"))
    if message and status != 347:  # 347 = 无匹配数据，走普通空结果降级
        return err(
            f"NearbyError: place search rejected: {message}",
            status=(payload or {}).get("status"),
            **_geo.error_extra(payload),
            hint=(hint + " " if hint else "") + fallback_hint,
        )

    raw_items = (payload or {}).get("data")
    raw_items = raw_items if isinstance(raw_items, list) else []
    candidates: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        category = str(item.get("category") or "").strip()
        if not title:
            continue
        if lodging:
            kind = _stay_type(title, category)
            if not kind or keyword not in ("住宿", kind):
                continue
        elif not _nearby_matches_keyword(title, category, keyword):
            continue
        location = item.get("location") or {}
        if not isinstance(location, dict):
            continue
        item_lat = _nearby_float(location.get("lat"))
        item_lng = _nearby_float(location.get("lng"))
        if item_lat is None or item_lng is None:
            continue
        distance = _nearby_float(item.get("_distance"))
        distance_from = "provider"
        if distance is None or distance < 0:
            distance = _haversine_meters(center_lat, center_lng, item_lat, item_lng)
            distance_from = "calculated_straight_line"
        if lodging and distance > radius:
            continue
        # 同一门店可能有多个地图条目。仅合并同名且坐标几乎重合的记录。
        if lodging and any(
            prev["name"] == title and _haversine_meters(
                prev["location"]["lat"], prev["location"]["lng"], item_lat, item_lng
            ) < 15 for prev in candidates
        ):
            continue
        candidates.append(
            {
                "name": title,
                "address": str(item.get("address") or "").strip(),
                "location": {"lat": item_lat, "lng": item_lng},
                "distance_meters": round(distance, 1),
                "category": category,
                "distance_source": distance_from,
                **({"stay_type": kind, "city": item["ad_info"].get("city", "")
                    if isinstance(item.get("ad_info"), dict) else ""}
                   if lodging else {}),
                **(
                    {"poi_id": str(item.get("id"))}
                    if item.get("id") is not None
                    else {}
                ),
            }
        )

    # 即使上游已经按 orderby=_distance 排过，仍按数值稳定排序：mock / 后备源
    # 未必守约，而模型的“最近三个”必须真的按距离升序。
    candidates.sort(key=lambda row: row["distance_meters"])
    results = candidates[:limit_used]
    base: dict[str, Any] = {
        "keyword": keyword,
        "center": center,
        "radius_meters": radius_used,
        "auto_extend": auto_extend,
        "limit": limit_used,
        "total_candidates": len(candidates),
        "results": results,
        "count": len(results),
        "source": _geo.source_name(payload),
        **_geo.source_extra(payload),
    }
    if lodging:
        base["max_distance_meters"] = radius
        base["table_stage"] = "nearby"
        base["note"] = (
            f"请说明搜索中心和直线距离上限 {radius} 米，按实际命中数量列出类型、距离和每条结果自带的 address（具体地址；为空则省略，不能编造或补全门牌号）。"
            "结果会同步到「住宿」选项卡的「附近酒店」表格；回复概述结果，并询问用户是否需要查询这几家的参考价"
            "（用户本轮已明确同时要价格时，直接接着调用 search_nearby_prices，不要先问）。"
            "不提供房价，仅在用户要求路线时调用 plan_route。"
        )
        if auto_extend:
            base["note"] += "回复必须注明「地图从1公里起搜，不保证覆盖整个指定范围」。"
        if not results:
            base["note"] += (
                f"本轮请直接回答：本次在该地点直线 {radius} 米内未查到符合要求的{keyword}，"
                "是否扩大搜索范围？不要补充历史距离、店名或推测。"
            )
        return json.dumps(base, ensure_ascii=False)
    if not results:
        base["fallback"] = _nearby_fallback(
            str(center.get("name") or city_key or "当前位置"), keyword, "no_result"
        )
    base["note"] = (
        "distance_meters 是地图返回的直线距离（米），不是步行/驾车里程。"
        "请对最近的 2-3 个结果分别调用 plan_route 核实真实路程；"
        "附近发现阶段不要逐个调用 poi_info（只有用户继续问门票/开放时间等详情时才用）。"
        "如需配图，只调用一次 spot_photos，把候选作为一个 points 列表传入。"
        "results 为空或地图查不到时用 search 网页搜索回退；"
        "不要编造候选、距离或班次。"
    )
    return json.dumps(base, ensure_ascii=False)
