"""地图展示层：浏览器端 AK 与折线几何。

分工：``api.py`` 只管取参数、判权限；地图相关的判断与缓存都放这里。

三件事：

1. **只下发浏览器端 AK**。``BAIDU_MAP_JS_AK`` 是给网页底图用的、靠 Referer 白名单
   保护；服务端 AK（``BAIDU_MAP_AK``）绝不能出现在响应里。
2. **校验 ``"纬度,经度"``**。这条链上"经纬度写反"不会报错，只会把点丢到几百公里外，
   所以用中国大陆范围兜底（104 当纬度会立刻被 ``>54`` 拦下）。
3. **代理折线并缓存结论**。折线一条一两百个点，进模型上下文就是几万 token 的噪音，
   所以它只走这里、只给前端。几何是客观数据、与用户无关，缓存可以进程级共享；
   失败结论只钉 60 秒 —— 配额恢复后要能重试，不能被一次临时错误永久钉死。
"""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict
from typing import Any

from agent_harness.tools import _baidu, _geo

__all__ = [
    "MODES",
    "browser_key",
    "city_point",
    "fmt",
    "parse_latlng",
    "route_path",
    "reset_cache",
    "stats",
]

#: 折线只支持这三种（公交只给换乘汇总，没有站点几何）。
MODES: tuple[str, ...] = tuple(_baidu.PATH_MODES)

#: 缓存条数。一条行程十几段，256 足够覆盖十几个会话；再多就是内存换不到命中率。
MAX_CACHE = 256

#: 城市中心缓存条数。全国也就三百来个市，128 够用。
MAX_CITY_CACHE = 128

#: 失败结论的存活时间（秒）。成功永久有效，失败过期可重试。
FAIL_TTL = 60.0

#: 中国大陆范围（含海南）。不追求精确国界，只拦"经纬度写反"这种一眼可见的错。
LAT_MIN, LAT_MAX = 3.0, 54.0
LNG_MIN, LNG_MAX = 73.0, 136.0

_lock = threading.Lock()
_cache: OrderedDict[tuple[str, str, str], dict[str, Any]] = OrderedDict()
_city_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()


def browser_key() -> str:
    """唯一允许下发前端的 Key。

    ``web/map.js`` 与 ``webapp/route_map.js`` 都从 ``/api/state`` 的 ``map_key`` 拿它；
    服务端 AK 走 ``_baidu.get_key()``，**不经过任何响应体**。
    """
    return _baidu.get_js_key()


def fmt(lat: float, lng: float) -> str:
    """固定 6 位小数（≈0.1 米）。

    不这么做的话 ``30.659800000000004`` 与 ``30.6598`` 会是两条缓存 —— 同一个点
    每轮都 miss，缓存等于没做。
    """
    return f"{float(lat):.6f},{float(lng):.6f}"


def parse_latlng(text: str) -> tuple[float, float] | None:
    """``"纬度,经度"`` -> ``(lat, lng)``；不合法返回 ``None``。

    只认这一种写法：入参顺序与 ``plan_route`` 一致（纬度在前），而百度返回的折线
    是 ``经度,纬度``（在 ``_baidu.parse_path`` 里已经换过）。一进一出顺序相反是
    这条链上最容易犯的错，所以这里不做任何"智能猜测"。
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


def route_path(mode: str, origin: str, destination: str) -> dict[str, Any]:
    """一段路线的折线几何（同步实现，由 API 层丢线程池调用）。

    ``origin`` / ``destination`` 必须是 ``fmt()`` 之后的 ``"纬度,经度"``。
    失败一律返回 ``ok=False`` + 机器可读的 ``reason``，让前端能分支；前端对任何
    失败都只是"这一段退回直线示意"，**不整块报错**。
    """
    mode = str(mode or "driving")
    key = (mode, str(origin), str(destination))

    with _lock:
        hit = _cache.get(key)
    if hit is not None and not _expired(hit):
        result = dict(hit["result"])
        result["cached"] = True
        return result

    result = _fetch(mode, str(origin), str(destination))

    with _lock:
        _cache[key] = {"ts": time.time(), "result": result}
        _cache.move_to_end(key)
        while len(_cache) > MAX_CACHE:
            # 先进先出就够：这里不是热路径，没必要为它维护 LRU 计数器
            _cache.popitem(last=False)

    out = dict(result)
    out["cached"] = False
    return out


def _fetch(mode: str, origin: str, destination: str) -> dict[str, Any]:
    """真正发请求的那一步（唯一联网的地方，测试直接换掉它）。"""
    if mode not in MODES:
        return {
            "ok": False,
            "reason": "unsupported",
            "error": f"折线暂不支持 {mode}（公交只给距离与耗时，没有站点几何）",
        }

    # **不能用 has_any_key()**：腾讯/高德没有折线能力，只配它们时"地图可用"成立、
    # "画真实路线"不成立，混成一个闸会把"没配百度"误报成 network_error。
    if not _geo.path_available():
        return {
            "ok": False,
            "reason": "no_key",
            "error": "折线只有百度地图提供（BAIDU_MAP_AK），当前没有可用的折线源；地图会显示点与示意连线。",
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


def city_point(name: str) -> dict[str, Any]:
    """城市名 -> 城市中心 ``{lat, lng}``（GCJ-02，前端再转 BD-09 上图）。

    这是地图定位的**最后一级兜底**：浏览器定位被拒（非 HTTPS、用户点了拒绝）、
    百度 ``LocalCity`` 又拿不到中心时，地图会停在默认的全国视图 —— 用户看到的是
    "地图坏了"，而不是"没定位到"。

    ## 为什么不放在前端做

    GL SDK 的 ``Geocoder().getPoint()`` 依赖 AK 上勾选的「地理编码」服务权限。
    实测某些 AK 上这个回调**根本不来**（不是返回错误，是静默不回调），前端只能靠
    超时兜住，一级级等下去就是十几秒的白屏。服务端这条用的是 Web 服务 AK，稳定，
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
    if not _geo.available().get("baidu"):
        return {
            "ok": False,
            "reason": "no_key",
            "error": "地理编码只有百度地图提供（BAIDU_MAP_AK），当前没有可用的地名解析源。",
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


def _expired(entry: dict[str, Any]) -> bool:
    """成功永久有效，失败只钉 ``FAIL_TTL`` 秒。"""
    if entry["result"].get("ok"):
        return False
    return time.time() - float(entry["ts"]) > FAIL_TTL


def reset_cache() -> None:
    """清空缓存（测试与"换 Key 后重试"用）。"""
    with _lock:
        _cache.clear()
        _city_cache.clear()


def stats() -> dict[str, int]:
    """给调试面板/测试看：缓存了多少条，其中成功多少。"""
    with _lock:
        total = len(_cache)
        ok = sum(1 for item in _cache.values() if item["result"].get("ok"))
        cities = len(_city_cache)
    return {"cached": total, "ok": ok, "cities": cities}
