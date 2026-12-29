"""跨城段的地图展开：把「一段高铁/航班」补成**门到门三段**。

    [起点] --市内接驳(真实公交几何)--> [高铁站/机场]
           --城际(一条直线, 带时刻)--> [到达站/机场]
           --市内接驳(真实公交几何)--> [终点]

## 为什么在服务端补，而不是让模型多调几次 ``plan_route``

模型要自己拼出这条链，得先知道"深圳北站在哪、从世界之窗到那儿怎么走"，
而它手里只有 12306 给的**站名**（没有坐标）。让它为了画图去反查坐标、
再算两段市内路线，既费 token 又容易把站名写错一个字。

所以分工是：模型只负责"这段跨城怎么走"（``plan_intercity`` 给它时刻与站名），
**地图拿到坐标后自己补齐两端**。同一份 ``build_trip`` 被两边共用，
时刻与站点不会出现"模型说 07:55、图上标 08:20"。

## 缓存口径

与 ``mapview`` 一致：成功永久有效、失败只钉 60 秒。行程数据（车次）本身
有日期维度，``key`` 里带上 ``date`` 就不会串。
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Any

from agent_harness.tools import intercity
from app import mapview

__all__ = ["intercity_path", "reset_cache", "stats"]

#: 缓存条数。一次行程最多几段跨城，64 足够。
MAX_CACHE = 64

#: 失败结论存活时间（秒）。12306 限流或网络抖动时，60 秒后要能重试。
FAIL_TTL = 60.0

_lock = threading.Lock()
_cache: OrderedDict[tuple[str, ...], dict[str, Any]] = OrderedDict()


def intercity_path(
    origin: str, destination: str, mode: str = "rail", date_text: str = "",
    train: str = "", depart_after: str = "", seat_type: str = "",
    allow_city_transfer: bool = False,
) -> dict[str, Any]:
    """一段跨城的**全程几何**（含两端市内接驳），供路线页绘制。

    ``origin`` / ``destination`` 是 ``"纬度,经度"``（与 ``/api/route_path`` 一致）。
    返回 ``{ok, mode, legs, option, timing, ...}``；失败给机器可读的 ``reason``，
    前端把这一段退回"两端直线"，整块不报错 —— 跨城段本来就没有沿路几何。

    ``train`` / ``depart_after`` 来自产物里模型已选定的班次（``option.code`` /
    ``option.depart``）：不带它们时地图会按"上午出发优先"重新挑一趟，中转行程里
    就会出现"11:23 才到贵阳、卡片上却是 08:10 的车"这种换不上的假方案。
    """
    mode = "flight" if str(mode or "").lower() == "flight" else "rail"
    train = str(train or "").strip().upper()
    depart_after = str(depart_after or "").strip()
    key = (
        mode, str(origin), str(destination), str(date_text or ""), train, depart_after,
        str(seat_type or ""), "city" if allow_city_transfer else "",
    )

    with _lock:
        hit = _cache.get(key)
        if hit is not None and not _expired(hit):
            result = _copy(hit["result"])
            result["cached"] = True
            return result

    result = _fetch(
        origin, destination, mode, date_text, train=train, depart_after=depart_after,
        seat_type=seat_type, allow_city_transfer=allow_city_transfer,
    )

    with _lock:
        _cache[key] = {"ts": time.time(), "result": result}
        _cache.move_to_end(key)
        while len(_cache) > MAX_CACHE:
            _cache.popitem(last=False)

    out = _copy(result)
    out["cached"] = False
    return out


def _copy(result: dict[str, Any]) -> dict[str, Any]:
    """浅拷贝 + **另起一份 legs 列表**。

    ``legs`` 里是几百个点，深拷贝不值当；但列表本身必须换一份 ——
    调用方（前端接口 / 测试）一旦往列表里塞东西，缓存里的同一条行程就被改坏了。
    """
    out = dict(result)
    legs = out.get("legs")
    if isinstance(legs, list):
        out["legs"] = list(legs)
    return out


def _fetch(
    origin: str, destination: str, mode: str, date_text: str,
    *, train: str = "", depart_after: str = "", seat_type: str = "",
    allow_city_transfer: bool = False,
) -> dict[str, Any]:
    """真正算一次（唯一联网的地方，测试直接换掉它）。"""
    start = mapview.parse_latlng(origin)
    end = mapview.parse_latlng(destination)
    if start is None or end is None:
        return {"ok": False, "reason": "bad_coords", "error": "坐标不合法"}

    try:
        trip = intercity.build_trip(
            {"name": "起点", "lat": start[0], "lng": start[1]},
            {"name": "终点", "lat": end[0], "lng": end[1]},
            mode=mode,
            date_text=date_text,
            depart_after=intercity.parse_hhmm(depart_after),
            prefer_code=train,
            seat_type=seat_type,
            allow_city_transfer=allow_city_transfer,
            with_legs=True,
        )
    except intercity.RailError as exc:
        return {
            "ok": False,
            "reason": exc.reason,
            "mode": mode,
            "error": exc.message,
        }
    except Exception as exc:  # noqa: BLE001 —— 网络/解析异常统一归一
        return {
            "ok": False,
            "reason": "network_error",
            "mode": mode,
            "error": f"跨城规划失败（{type(exc).__name__}: {exc}）"[:200],
        }

    if not trip.get("ok"):
        return {
            "ok": False,
            "reason": str(trip.get("reason") or "no_service"),
            "mode": mode,
            "error": str(trip.get("error") or "跨城路线没算出来"),
        }

    raw_legs = trip.pop("legs", []) or []
    legs: list[dict[str, Any]] = []
    for raw in raw_legs:
        leg = mapview.clean_leg(raw)
        if leg is not None:
            legs.append(leg)

    if not legs:
        return {
            "ok": False,
            "reason": "no_geometry",
            "mode": mode,
            "error": "跨城路线没有可画的点",
        }

    return {"ok": True, "mode": mode, "legs": legs, **trip}


def _expired(entry: dict[str, Any]) -> bool:
    if entry["result"].get("ok"):
        return False
    return time.time() - float(entry["ts"]) > FAIL_TTL


def reset_cache() -> None:
    """清空缓存（测试用）。"""
    with _lock:
        _cache.clear()


def stats() -> dict[str, int]:
    with _lock:
        total = len(_cache)
        ok = sum(1 for item in _cache.values() if item["result"].get("ok"))
    return {"cached": total, "ok": ok}
