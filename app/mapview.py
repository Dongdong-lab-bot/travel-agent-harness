"""地图展示层：浏览器端 Key 与折线几何。

分工：``api.py`` 只管取参数、判权限；地图相关的判断与缓存都放这里。

三件事：

1. **只下发浏览器端 Key**。``TENCENT_MAP_JS_KEY``（没单独配就是
   ``TENCENT_MAP_KEY``）是给网页底图用的、靠 Referer 白名单保护；服务端那把
   绑的是 IP 白名单，绝不能出现在响应里。
2. **校验 ``"纬度,经度"``**。这条链上"经纬度写反"不会报错，只会把点丢到几百公里外，
   所以用中国大陆范围兜底（104 当纬度会立刻被 ``>54`` 拦下）。
3. **代理折线并缓存结论**。折线一条一两百个点，进模型上下文就是几万 token 的噪音，
   所以它只走这里、只给前端。几何是客观数据、与用户无关，缓存可以进程级共享；
   失败结论只钉 60 秒 —— 配额恢复后要能重试，不能被一次临时错误永久钉死。

坐标系统一了：腾讯与 artifacts 都是 **GCJ-02**，不再需要 BD-09 换算
（2026-11-25 停用百度底图后，前端那层 ``gcj02ToBd09`` 一并删掉）。
"""

from __future__ import annotations

import json
import math
import threading
import time
from collections import OrderedDict
from typing import Any

from agent_harness.tools import _geo, _tencent

__all__ = [
    "MODES",
    "bind_geometry",
    "browser_key",
    "city_point",
    "fmt",
    "geometry_key",
    "ip_point",
    "parse_latlng",
    "route_path",
    "reset_cache",
    "reverse_point",
    "stats",
    "transit_path",
]

#: 折线只支持这三种。公交**不走这里** —— 它的 `legs[].lines[]`
#: 结构与驾车完全不同（见 :func:`transit_path`），硬塞进同一条通路会让"哪段是
#: 步行、哪段是地铁"这层信息丢掉。有意的分工，不是遗漏。
MODES: tuple[str, ...] = tuple(_tencent.PATH_MODES)

#: 缓存条数。一条行程十几段，256 足够覆盖十几个会话；再多就是内存换不到命中率。
MAX_CACHE = 256

#: 单条几何落库的体积闸。三套公交方案一般 20~120 KB；到 256 KB 说明上游
#: 回了异常数据（整日轨迹之类），存进库既拖慢回读又没人看得完。
#: 注意：**超了只是不缓存，不影响这一轮画图** —— 缓存是优化，不是前置条件。
MAX_GEOMETRY_BYTES = 256 * 1024

#: 城市中心缓存条数。全国也就三百来个市，128 够用。
MAX_CITY_CACHE = 128

#: IP 定位缓存条数。一个 IP 一条，正常只有"本机出口"和若干客户端，64 足够。
MAX_IP_CACHE = 64

#: 逆地理缓存条数。按约 11 米的格网存，一次拖动选点的手势通常只落几个格子。
MAX_REV_CACHE = 256

#: 逆地理成功缓存多久（秒）。地址几乎不变，一天足够；换了地方就换了键，
#: 不靠过期来纠正。
REV_OK_TTL = 24 * 3600.0

#: IP 定位成功缓存多久（秒）。比城市中心长得多：IP -> 城市几乎不变，
#: 而它服务的场景（打开地图先落在对的城市）每次进页面都会问一次。
#: 网络换了 IP 就换了键，自然重新查，不需要靠过期来纠正。
IP_OK_TTL = 6 * 3600.0


#: 失败结论的存活时间（秒）。成功永久有效，失败过期可重试。
FAIL_TTL = 60.0

#: 中国大陆范围（含海南）。不追求精确国界，只拦"经纬度写反"这种一眼可见的错。
LAT_MIN, LAT_MAX = 3.0, 54.0
LNG_MIN, LNG_MAX = 73.0, 136.0

_lock = threading.Lock()
_cache: OrderedDict[tuple[str, str, str], dict[str, Any]] = OrderedDict()
_city_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
_ip_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
_rev_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()

#: 持久层挂钩（由 ``api.create_app`` 注入 ``store.geometry_get/put``）。
#:
#: **故意不做顶层 import**：``mapview`` 是纯展示层，单测里根本不建库。
#: 挂钩为空时它就是"只有内存缓存"的老行为，测试不用改一行；注入失败也只是
#: 退化成内存缓存，绝不能因为"存不了"而让地图画不出来。
_geom_load: Any = None
_geom_save: Any = None

#: 落库次数上限：同一进程里反复取同一段路的成功几何，只在第一次写库。
#: 内存缓存已经在前面挡掉了绝大多数重复，这里再挡一层，省掉每轮一次 UPDATE。
_saved_keys: set[str] = set()

#: 几何键 -> 上次落库时记的归属会话。
#: 同一条路换一个会话看，要把归属挪过去 —— 否则删那个会话时清不掉它
#: （hits 还在涨，``conversation_id`` 却指着上一个会话）。
_saved_owner: dict[str, str] = {}


def bind_geometry(load: Any, save: Any) -> None:
    """把持久层接上（幂等）。传 ``None`` 就是断开。"""
    global _geom_load, _geom_save
    _geom_load, _geom_save = load, save
    with _lock:
        _saved_keys.clear()
        _saved_owner.clear()


def geometry_key(kind: str, mode: str, origin: str, destination: str) -> str:
    """几何的**全局唯一键**：``<kind>|<mode>|<from>|<to>``。

    不含用户、不含会话、不含 artifact —— 几何是客观数据，一段路长什么样
    与"谁问的、哪一版方案"无关。所以同一个起终点在十个会话里被问过，
    库里也只有一行，回看任何历史版本都是零请求。

    ``origin`` / ``destination`` 必须是 ``fmt()`` 归一过的坐标；不归一的话
    ``30.659800000000004`` 与 ``30.6598`` 会算成两条路，同一段路反复烧配额。
    """
    return "|".join((str(kind), str(mode), str(origin), str(destination)))


def browser_key() -> str:
    """唯一允许下发前端的 Key。

    ``webapp/route_map.js`` 从 ``/api/state`` 的 ``map_key`` 拿它；
    服务端那把走 ``_tencent.get_map_key()``，**不经过任何响应体**。
    """
    return _tencent.get_js_key()


def fmt(lat: float, lng: float) -> str:
    """固定 6 位小数（≈0.1 米）。

    不这么做的话 ``30.659800000000004`` 与 ``30.6598`` 会是两条缓存 —— 同一个点
    每轮都 miss，缓存等于没做。
    """
    return f"{float(lat):.6f},{float(lng):.6f}"


def parse_latlng(text: str) -> tuple[float, float] | None:
    """``"纬度,经度"`` -> ``(lat, lng)``；不合法返回 ``None``。

    只认这一种写法：入参顺序与 ``plan_route`` 一致（纬度在前），而路线接口返回的
    折线是 ``[{"lat","lng"}]`` 对象数组（``_tencent.decode_polyline`` 出来就是这个
    形状）。一进一出顺序相反是这条链上最容易犯的错，所以这里不做任何"智能猜测"。
    """
    parts = str(text or "").strip().split(",")
    if len(parts) != 2:
        return None
    try:
        lat = float(parts[0])
        lng = float(parts[1])
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lat) and math.isfinite(lng)):
        return None
    if not (LAT_MIN <= lat <= LAT_MAX and LNG_MIN <= lng <= LNG_MAX):
        return None
    return lat, lng


def route_path(
    mode: str, origin: str, destination: str, *, conv: str = ""
) -> dict[str, Any]:
    """一段路线的折线几何（同步实现，由 API 层丢线程池调用）。

    ``origin`` / ``destination`` 必须是 ``fmt()`` 之后的 ``"纬度,经度"``。
    失败一律返回 ``ok=False`` + 机器可读的 ``reason``，让前端能分支；前端对任何
    失败都只是"这一段退回直线示意"，**不整块报错**。

    ``conv`` 只是归属（哪个会话在看），不进几何键 —— 一段路全站一份。
    """
    mode = str(mode or "driving")
    return _cached((mode, str(origin), str(destination)),
                   lambda: _fetch(mode, str(origin), str(destination)), conv=conv)


def transit_path(origin: str, destination: str, *, conv: str = "") -> dict[str, Any]:
    """一段公交方案的**逐段几何**（步行接驳 + 每趟车 + 途经站）。

    与 ``route_path`` 的区别只在返回形状：公交一段里有"走 2 公里 → 坐 5 站 →
    再走 600 米"，每种交通方式要各自上色，所以给的是 ``legs`` 而不是一串点。
    前端拿到 ``legs`` 就一段一条线地画；拿不到就退回原来的直线示意。
    """
    return _cached(("transit", str(origin), str(destination)),
                   lambda: _fetch_transit(str(origin), str(destination)), conv=conv)


def _cached(key: tuple[str, ...], build: Any, *, conv: str = "") -> dict[str, Any]:
    """三级取数：内存 → 库 → 上游。成功落库，失败只在内存里钉 ``FAIL_TTL`` 秒。

    折线与公交几何共用这一个入口 —— 两条通路如果各自抄一遍淘汰逻辑，
    "失败要不要过期"这种口径迟早会分叉。

    **为什么库排在上游前面**：历史路线的回看不该再烧一次配额，也不该再等一秒。
    2026-11-26 之前几何只活在进程内存里，服务一重启、或者换个会话看同一段路，
    就得重新问腾讯 —— 用户说的"历史路线能不能存起来"就是这件事。
    """
    conv = str(conv or "")
    gkey = geometry_key(
        "transit" if key[0] == "transit" else "path", key[0], key[1], key[2]
    )

    with _lock:
        hit = _cache.get(key)
    if hit is not None and not _expired(hit):
        result = dict(hit["result"])
        result["cached"] = True
        # 内存命中不经过库，归属得在这里补：不然同一条路在新会话里看了半天，
        # 删这个会话时库里那行还挂着旧归属，清不掉。
        _save_geometry(gkey, key, result, conv=conv)
        return result

    stored = _load_geometry(gkey, conv=conv)
    if stored is not None and _legacy_geometry(stored):
        # 老结构（P3 之前落的库）：没有 options、腿没有 step。当成没命中重取，
        # 取到之后 upsert 覆盖同一行 —— 库里不会留两代结构，也不用换键。
        stored = None
    if stored is not None:
        with _lock:
            _cache[key] = {"ts": time.time(), "result": stored}
            _cache.move_to_end(key)
        result = dict(stored)
        result["cached"] = True
        result["persisted"] = True
        return result

    result = build()

    with _lock:
        _cache[key] = {"ts": time.time(), "result": result}
        _cache.move_to_end(key)
        while len(_cache) > MAX_CACHE:
            # 先进先出就够：这里不是热路径，没必要为它维护 LRU 计数器
            _cache.popitem(last=False)

    if result.get("ok"):
        _save_geometry(gkey, key, result, conv=conv)

    out = dict(result)
    out["cached"] = False
    return out


def _legacy_geometry(payload: dict[str, Any]) -> bool:
    """是不是 P3 之前落库的公交几何（结构不够用，该重取）。

    判据是**结构**，不是时间或版本号：``transit`` 的缓存必须带 ``options``，
    每条腿必须带 ``step``。缺了就是老结构 —— 多方案画不出来、底栏步号也对不上。

    重取之后会 upsert 覆盖同一行，所以库里不会同时存在两代结构，
    也就不用给几何键加版本前缀（那会让旧行永远留在库里没人清）。
    """
    if payload.get("mode") != "transit":
        return False
    if not payload.get("options"):
        return True
    legs = payload.get("legs") or []
    return any("step" not in leg for leg in legs if isinstance(leg, dict))


def _load_geometry(gkey: str, *, conv: str = "") -> dict[str, Any] | None:
    """库里的几何。任何异常都当成"没有" —— 存不了/读不了绝不能挡住画图。"""
    if _geom_load is None:
        return None
    try:
        payload = _geom_load(gkey, conv=conv)
    except Exception:  # noqa: BLE001 —— 见 docstring
        return None
    if not isinstance(payload, dict) or not payload.get("ok"):
        return None
    return payload


def _save_geometry(
    gkey: str, key: tuple[str, ...], result: dict[str, Any], *, conv: str = ""
) -> None:
    """把成功的几何写库（每进程每条只写一次，覆盖由 SQL 的 upsert 保证）。

    注意 ``cached`` 这个字段是 ``_cached`` 自己加的，不能写进库 ——
    否则下次读出来会永远显示"命中缓存"，虽然无害，但语义就脏了。

    唯一会被重复写的情况是**归属会话变了**：每换一个会话看同一段路，写一次
    ``conversation_id``（payload 原样覆盖）。一次会话一次，忽略不计。
    """
    if _geom_save is None:
        return
    conv = str(conv or "")
    with _lock:
        wrote = gkey in _saved_keys
        owner = _saved_owner.get(gkey, "")
    if wrote and owner == conv:
        return
    body = {k: v for k, v in result.items() if k not in ("cached", "persisted")}
    if not body.get("ok"):
        return  # 失败不落库（内存命中的 result 也是成功态，这里兜一道）
    try:
        size = len(
            json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
    except (TypeError, ValueError):
        return
    if size > MAX_GEOMETRY_BYTES:
        # 超大几何不缓存：这一轮照样画（返回值里已经有它），下次重新取。
        # 存进去的代价是每次回读都解析几百 KB，换不到任何好处。
        return
    try:
        _geom_save(
            gkey,
            kind="transit" if key[0] == "transit" else "path",
            mode=key[0],
            origin=key[1],
            destination=key[2],
            payload=body,
            conversation_id=conv,
        )
    except Exception:  # noqa: BLE001
        return
    with _lock:
        _saved_keys.add(gkey)
        _saved_owner[gkey] = conv


def _fetch(mode: str, origin: str, destination: str) -> dict[str, Any]:
    """真正发请求的那一步（唯一联网的地方，测试直接换掉它）。"""
    if mode not in MODES:
        return {
            "ok": False,
            "reason": "unsupported",
            "error": f"折线暂不支持 {mode}（公交只给距离与耗时，没有站点几何）",
        }

    # **不能用 has_any_key()**：一家 provider 存在不等于它有折线能力（高德就没有），
    # 混成一个闸会把"没配折线源"误报成 network_error。
    if not _geo.path_available():
        return {
            "ok": False,
            "reason": "no_key",
            "error": "没有可用的折线源（TENCENT_MAP_KEY，且控制台要勾 WebServiceAPI）；地图会显示点与示意连线。",
        }

    payload, request_error = _geo.route_path(mode, origin, destination)
    if request_error:
        return {
            "ok": False,
            "reason": "network_error",
            "error": f"路线请求失败（{request_error}）",
        }
    if payload is None:
        return {
            "ok": False,
            "reason": "unexpected_response",
            "error": "路线接口没有返回内容。",
        }

    message, hint = _geo.check_status(payload)
    if message:
        out = {
            "ok": False,
            "reason": _geo.outcome_of(payload) or "unexpected_response",
            "error": message,
        }
        if hint:
            out["hint"] = hint
        return out

    points = (payload.get("result") or {}).get("path") or []
    if not isinstance(points, list) or len(points) < 2:
        return {
            "ok": False,
            "reason": "no_geometry",
            "error": "这一段接口成功但没有路径点（两地之间可能没有可通行道路）。",
        }

    return {
        "ok": True,
        "mode": mode,
        "source": _geo.source_name(payload),
        "points": points,
    }


def _fetch_transit(origin: str, destination: str) -> dict[str, Any]:
    """公交几何的真正取数（唯一联网的一步，测试直接换掉它）。"""
    # 与 ``path_available()`` 同理，这里必须用**公交几何专用**的闸：
    # 有地图能力不等于能画公交（本项目里只有腾讯出 ``legs``）。
    if not _geo.transit_path_available():
        return {
            "ok": False,
            "reason": "no_key",
            "error": "公交逐段路线只有腾讯地图提供（TENCENT_MAP_KEY），当前没有可用来源；"
                     "这一段会用直线示意。",
        }

    payload, request_error = _geo.transit_path(origin, destination)
    if request_error:
        return {"ok": False, "reason": "network_error", "error": f"公交路线请求失败（{request_error}）"}
    if payload is None:
        return {"ok": False, "reason": "unexpected_response", "error": "公交接口没有返回内容。"}

    message, hint = _geo.check_status(payload)
    if message:
        out = {
            "ok": False,
            "reason": _geo.outcome_of(payload) or "unexpected_response",
            "error": message,
        }
        if hint:
            out["hint"] = hint
        return out

    raw_result = payload.get("result") or {}
    raw_options = raw_result.get("options")
    if not isinstance(raw_options, list) or not raw_options:
        # 只给顶层 ``legs`` 的响应（老上游 / 测试桩）当成"只有一套方案"。
        # 这条兼容分支是 P3 的兜底：上游哪天只回一条，前端也不会突然空白。
        raw_options = [
            {
                "variant": 0,
                "legs": raw_result.get("legs"),
                "distance": raw_result.get("distance"),
                "duration": raw_result.get("duration"),
            }
        ]

    options: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_options[:_tencent.MAX_TRANSIT_OPTIONS]):
        if not isinstance(raw, dict):
            continue
        legs = sanitize_geometry(raw.get("legs"))
        if not legs:
            continue  # 空方案不占位：否则前端会出现"方案 2 · 什么都没有"的死 chip
        option: dict[str, Any] = {
            # variant 用原始下标：方案 1 被清洗掉之后，方案 2 仍叫 2，
            # 不会因为"前一条空了"而集体改号（前端选中的是编号，不是数组位）。
            "variant": int(raw.get("variant", idx)),
            "legs": legs,
        }
        distance = raw.get("distance")
        if isinstance(distance, int) and distance > 0:
            option["distance_meters"] = distance
        duration = raw.get("duration")
        if isinstance(duration, int) and duration > 0:
            option["duration_minutes"] = duration
        options.append(option)

    if not options:
        return {
            "ok": False,
            "reason": "no_geometry",
            "error": "这次没有取到公交方案的逐段路径（接口只给了距离与耗时）。",
        }

    first = options[0]
    result: dict[str, Any] = {
        "ok": True,
        "mode": "transit",
        "source": _geo.source_name(payload),
        # 顶层 = 第一套方案：P3 之前的前端、跨城模块都只读这三项
        "legs": first["legs"],
        "options": options,
    }
    for field in ("distance_meters", "duration_minutes"):
        if field in first:
            result[field] = first[field]
    return result


def sanitize_geometry(legs: Any) -> list[dict[str, Any]]:
    """一组腿逐条过清洗（坏点逐点剔除、不足两点的腿丢掉）。

    抽出来是因为"一套方案"和"多套方案"要过同一道关：写两份清洗逻辑，
    迟早出现"方案 1 的点被剔了、方案 2 的没剔"这种只在地图上看得见的差别。
    """
    out: list[dict[str, Any]] = []
    for raw in legs or []:
        leg = _clean_leg(raw)
        if leg is not None:
            out.append(leg)
    return out


def _ok_point(raw: Any) -> bool:
    """一个点是否在服务范围内（与 ``parse_latlng`` 同一道校验，只是不走字符串）。"""
    if not isinstance(raw, dict):
        return False
    try:
        lat = float(raw["lat"])
        lng = float(raw["lng"])
    except (KeyError, TypeError, ValueError):
        return False
    if not (math.isfinite(lat) and math.isfinite(lng)):
        return False
    return LAT_MIN <= lat <= LAT_MAX and LNG_MIN <= lng <= LNG_MAX


def _clean_leg(raw: Any) -> dict[str, Any] | None:
    """过一道坐标校验再交给前端。

    坏点**逐点剔除**而不是整段丢弃：一条地铁线中间有一个越界点，
    丢掉整段等于让这段路从地图上消失；剔掉那一个点，线还是连的。
    """
    if not isinstance(raw, dict):
        return None
    points = [p for p in (raw.get("points") or []) if _ok_point(p)]
    if len(points) < 2:
        return None

    leg: dict[str, Any] = {
        "kind": "ride" if raw.get("kind") == "ride" else "walk",
        "points": points,
    }
    for field in ("line", "vehicle", "from_stop", "to_stop",
                  "distance_meters", "duration_minutes", "station_count"):
        if raw.get(field) not in (None, "", []):
            leg[field] = raw[field]

    # ``step`` 是 P3 加的稳定步号（原始 steps 下标）。单独校验：它是整数，
    # 走上面那条"非空就抄"的规则会把 "3"/True 之类也放进去，前端按下标对不上。
    step = raw.get("step")
    if isinstance(step, int) and not isinstance(step, bool) and step >= 0:
        leg["step"] = step

    stops = []
    for stop in raw.get("stops") or []:
        if isinstance(stop, dict) and _ok_point(stop):
            stops.append({
                "name": str(stop.get("name") or ""),
                "lat": float(stop["lat"]),
                "lng": float(stop["lng"]),
            })
    if stops:
        leg["stops"] = stops

    for side in ("from_stop", "to_stop"):
        stop = leg.get(side)
        if isinstance(stop, dict) and not _ok_point(stop):
            leg.pop(side, None)
    return leg


#: 跨城模块也要过同一道清洗（坏点逐点剔除、缺坐标的站不画）。
#: 公开别名是为了让 ``app/intercity.py`` 复用，而不是再抄一份 —— 两个文件对
#: "什么算合法坐标"一旦有分歧，图上就会出现"一段连得上、一段断掉"的怪现象。
clean_leg = _clean_leg


def city_point(name: str) -> dict[str, Any]:
    """城市名 -> 城市中心 ``{lat, lng}``（**GCJ-02**，与 artifacts、腾讯底图同一坐标系）。

    这是地图定位的**最后一级兜底**：浏览器定位被拒（非 HTTPS、用户点了拒绝）、
    前端拿不到城市中心时，地图会停在默认的全国视图 —— 用户看到的是"地图坏了"，
    而不是"没定位到"。

    ## 为什么不放在前端做

    浏览器端的地理编码依赖 Key 上勾选的产品权限，回调静默不来时前端只能靠超时兜住，
    一级级等下去就是十几秒的白屏。服务端这条用的是 Web 服务 Key，稳定，
    而且结果与用户无关、可以进程级缓存。
    """
    name = str(name or "").strip()
    if not name:
        return {"ok": False, "reason": "bad_name", "error": "没有城市名"}

    with _lock:
        hit = _city_cache.get(name)
    if hit is not None and not _expired(hit):
        out = dict(hit["result"])
        out["cached"] = True
        return out

    result = _city_lookup(name)

    with _lock:
        _city_cache[name] = {"ts": time.time(), "result": result}
        _city_cache.move_to_end(name)
        while len(_city_cache) > MAX_CITY_CACHE:
            _city_cache.popitem(last=False)

    out = dict(result)
    out["cached"] = False
    return out


def _city_lookup(name: str) -> dict[str, Any]:
    """真正去问地理编码的那一步（测试直接换掉它）。"""
    if not _geo.has_any_key():
        return {
            "ok": False,
            "reason": "no_key",
            "error": "没有可用的地名解析源（TENCENT_MAP_KEY）。",
        }

    payload, request_error = _geo.geocode(name)
    if request_error:
        return {"ok": False, "reason": "network_error", "error": f"地名解析失败（{request_error}）"}
    if payload is None:
        return {"ok": False, "reason": "unexpected_response", "error": "地名接口没有返回内容。"}

    message, hint = _geo.check_status(payload)
    if message:
        out = {
            "ok": False,
            "reason": _geo.outcome_of(payload) or "unexpected_response",
            "error": message,
        }
        if hint:
            out["hint"] = hint
        return out

    location = ((payload.get("result") or {}).get("location") or {})
    try:
        lat = float(location["lat"])
        lng = float(location["lng"])
    except (KeyError, TypeError, ValueError):
        return {"ok": False, "reason": "no_geometry", "error": f"「{name}」没有解析出坐标。"}

    # 与折线走同一道校验：坐标不对时宁可让前端退到"没定位"，也不要画到国境外
    if parse_latlng(fmt(lat, lng)) is None:
        return {"ok": False, "reason": "no_geometry", "error": f"「{name}」的坐标不在服务范围内。"}

    return {"ok": True, "name": name, "lat": lat, "lng": lng, "source": _geo.source_name(payload)}


def reverse_point(lat: float, lng: float) -> dict[str, Any]:
    """坐标 -> 一句能读的地址（**逆地理**）。给"在地图上手动选点"用。

    ## 为什么需要这一条

    桌面浏览器拿不到 Wi-Fi 指纹定位（Google / Mozilla 的定位服务在境内
    整条不通，见 2026-11-27 排查），IP 定位只到城市级。想落到街道或楼下，
    唯一不依赖境外服务的办法是让用户自己在图上指一下。

    但只给一个坐标，用户没法确认"指对了没有" —— 所以要把它换回
    「南山区科技中一路」这种能读的文本，让用户自己核。

    ## 为什么按格网缓存

    ``idle`` 在拖动时很密（松手一次可能连着来两三条，缩放动画期间更多）。
    一个点问一次的话，6000 次/日的 ``geocoder`` 配额会被一次选点消耗掉几百。
    按 **4 位小数（约 11 米）** 归并：挪十几米以内算同一个地方，地址本来
    也不会变。
    """
    try:
        lat_f = float(lat)
        lng_f = float(lng)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "bad_point", "error": "坐标格式不对"}

    if not (LAT_MIN <= lat_f <= LAT_MAX and LNG_MIN <= lng_f <= LNG_MAX):
        return {
            "ok": False,
            "reason": "out_of_china",
            "error": "这个位置不在国内地图的覆盖范围内",
        }

    key = f"{lat_f:.4f},{lng_f:.4f}"

    with _lock:
        hit = _rev_cache.get(key)
    if hit is not None:
        ttl = REV_OK_TTL if hit["result"].get("ok") else FAIL_TTL
        if time.time() - float(hit["ts"]) <= ttl:
            out = dict(hit["result"])
            out["cached"] = True
            return out

    result = _reverse_lookup(lat_f, lng_f)

    with _lock:
        _rev_cache[key] = {"ts": time.time(), "result": result}
        _rev_cache.move_to_end(key)
        while len(_rev_cache) > MAX_REV_CACHE:
            _rev_cache.popitem(last=False)

    out = dict(result)
    out["cached"] = False
    return out


def _reverse_lookup(lat: float, lng: float) -> dict[str, Any]:
    """真正去问逆地理的那一步（测试直接换掉它）。"""
    if not _geo.has_any_key():
        return {
            "ok": False,
            "reason": "no_key",
            "error": "没有可用的地址解析源（TENCENT_MAP_KEY）。",
        }

    payload, request_error = _geo.reverse_geocode(lat, lng)
    if request_error:
        return {
            "ok": False,
            "reason": "network_error",
            "error": f"地址解析失败（{request_error}）",
        }
    if payload is None:
        return {
            "ok": False,
            "reason": "unexpected_response",
            "error": "地址接口没有返回内容。",
        }

    try:
        status = int(payload.get("status") or 0)
    except (TypeError, ValueError):
        status = -1
    if status != 0:
        message = str(payload.get("message") or f"status={status}")
        return {"ok": False, "reason": "rejected", "error": f"地址解析失败（{message}）"}

    result = payload.get("result") or {}
    if not isinstance(result, dict):
        result = {}

    province = str(result.get("province") or "").strip()
    city = str(result.get("city") or "").strip()
    district = str(result.get("district") or "").strip()
    address = str(result.get("address") or "").strip()

    # 海上、未收录的点腾讯会回 ``province="中国区域"``，市和区都是空 ——
    # 不是错误码，但也**不是地址**。当成"没查到"下发，前端才会说
    # 「没查到门牌，确认后只记坐标」，而不是把"中国区域"当门牌显示出来
    # （实测：深圳湾海面就返回这个）。
    if not city and not district:
        return {
            "ok": False,
            "reason": "no_address",
            "error": "这个位置没有更细的地址",
            "lat": round(lat, 6),
            "lng": round(lng, 6),
        }

    return {
        "ok": True,
        "lat": round(lat, 6),
        "lng": round(lng, 6),
        "province": province,
        "city": city,
        "district": district,
        "address": address,
        "label": _short_address(address, province, city, district),
    }


def _short_address(address: str, province: str, city: str, district: str) -> str:
    """把「广东省深圳市南山区科技中一路」削成「南山区科技中一路」。

    完整地址在底栏那条小胶囊里放不下，而且省、市两段对"我现在在哪"没有
    信息量 —— 用户的视野本来就在这座城市里。
    """
    tail = address
    for prefix in (province, city):
        if prefix and tail.startswith(prefix):
            tail = tail[len(prefix) :]
    tail = tail.strip()
    return tail or district or city or address


def ip_point(client_ip: str = "") -> dict[str, Any]:
    """客户端 IP -> 城市（含城市中心坐标，**GCJ-02**）。

    这是"浏览器拿不到定位"时的**自动**兜底，也是本机开发唯一能自动知道
    "用户在哪个城市"的办法：浏览器定位要依赖 Google/Mozilla 的定位服务
    （国内网络不可达，实测 9 秒超时，见 2026-11-27 排查），而这条走的是
    服务端出口 —— 腾讯看到的 IP 就是用户所在网络的出口地址。

    **精度只到城市**：它回答"你在哪个城市"，不回答"你站在哪条街"。
    所以前端的优先顺序是「手动设的点 → 浏览器精确定位 → 会话城市 →
    IP 定位」，IP 只负责"别让地图停在全国视图"。

    ## 为什么 ``client_ip`` 为空也有用

    本机开发时浏览器和服务在同一个进程所在机器，``request.client.host`` 是
    ``127.0.0.1`` —— 传给腾讯只会得到"未知"。此时**不传 ip**，让腾讯按
    "请求来源 IP"定位，拿到的正是本机出口地址（实测：183.11.219.56 → 深圳市坪山区）。
    """
    key = str(client_ip or "").strip() or "self"

    with _lock:
        hit = _ip_cache.get(key)
    if hit is not None:
        ttl = IP_OK_TTL if hit["result"].get("ok") else FAIL_TTL
        if time.time() - float(hit["ts"]) <= ttl:
            out = dict(hit["result"])
            out["cached"] = True
            return out

    result = _tencent.ip_location("" if key == "self" else key)

    with _lock:
        _ip_cache[key] = {"ts": time.time(), "result": result}
        _ip_cache.move_to_end(key)
        while len(_ip_cache) > MAX_IP_CACHE:
            _ip_cache.popitem(last=False)

    out = dict(result)
    out["cached"] = False
    return out


def _expired(entry: dict[str, Any]) -> bool:
    """成功永久有效，失败只钉 ``FAIL_TTL`` 秒。"""
    if entry["result"].get("ok"):
        return False
    return time.time() - float(entry["ts"]) > FAIL_TTL


def reset_cache() -> None:
    """清空缓存（测试与"换 Key 后重试"用）。**不动库** —— 库里的几何是资产。"""
    with _lock:
        _cache.clear()
        _city_cache.clear()
        _ip_cache.clear()
        _rev_cache.clear()
        _saved_keys.clear()
        _saved_owner.clear()


def stats() -> dict[str, int]:
    """给调试面板/测试看：缓存了多少条，其中成功多少，落库了多少条。"""
    with _lock:
        total = len(_cache)
        ok = sum(1 for item in _cache.values() if item["result"].get("ok"))
        cities = len(_city_cache)
        ips = len(_ip_cache)
        persisted = len(_saved_keys)
    return {"cached": total, "ok": ok, "cities": cities, "ips": ips, "persisted": persisted}
