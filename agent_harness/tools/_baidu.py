"""百度地图 Web 服务 provider（多源里的**主力**，``_geo.PROVIDERS`` 的第一个）。

## 为什么选百度

三家商业地图的个人开发者额度都不大，差别在于**能不能买量**：

- 腾讯：买配额要营业执照，个人拿不到；
- 高德：要「技术服务许可」，个人同样拿不到（额度用完只能等次日 0 点）；
- 百度：**个人认证开发者可以直接买配额流量包**（《商用授权服务协议》第 1 条原文：
  "本协议下服务仅开放给个人认证开发者和已购买商用授权服务的企业认证开发者用户申请购买"），
  30 元/万次、372 天有效、按需购买无需审核。

所以它排第一、承担日常主力（腾讯与高德接在后面兜底，见 ``_geo``）。
个人开发者默认额度见 ``docs/数据来源策略.md``：
地理编码 5000/日、地点检索 100/日、公交/驾车/步行/骑行(轻量) 各 5000/日。

## 坐标系：内部口径 GCJ-02，而百度**只认 BD-09**（2026-11-20 实测）

百度文档说这两个开关能让它"收 GCJ-02、吐 GCJ-02"：

- ``ret_coordtype=gcj02``（地理编码、POI、路线出参）；
- ``coord_type=gcj02``（路线入参）。

**实测它们对 geocoding/place 完全无效** —— 传 ``gcj02`` 与传 ``bd09`` 拿回来的
数字一模一样（同一地名两次请求相差 0 m），而腾讯（原生 GCJ-02）比它偏 892 m，
偏移方向正是 BD-09 的特征。也就是说：百度吐的是 BD-09，被我们当成 GCJ-02 存了下来，
浏览器端又按 GCJ-02 转了一次 BD-09 —— **同一个偏移吃了两遍，约 900 m**。

这个错不会报错、也不会让界面看起来"坏掉"：城市级别看不出来，只有贴到海岸线、
湖边才露馅（"深圳湾公园"明明在绿道上，画出来却在海里 500 m）。

所以现在的口径是：**在这一层的边界上做一次换算，进出都按 BD-09 说话。**

- 出（geocode / poi）：百度给 BD-09 -> ``bd09_to_gcj02`` -> 交 GCJ-02 给上层；
- 入（route / reverse）：上层给 GCJ-02 -> ``gcj02_to_bd09`` -> ``coord_type=bd09``。

两头都写 ``bd09ll`` 是刻意的：万一哪天百度真的开始认这个开关，我们依然是对的。
**取值只能是 ``bd09ll``**（不是 ``bd09``）—— 写缩写会被判参数非法（``status=2``），
表现是"路线算不出来"，而不是"坐标偏了"。``gcj02`` 那个开关也不是没用，只是对
地理编码 / 地点检索这两个接口无效。

**不要在别处再转一次。** 浏览器端那一次（``webapp/route_map.js``）是唯一的一次，
它把 GCJ-02 变成 JS API GL 要的 BD-09。

## 归一化的四处（不多不少）

百度与腾讯的路线响应本来就同形（都是 ``result.routes[].distance/duration``，单位米/秒），
所以这里不做大改造，只抹平四处差异：

1. ``status`` 是**整数**（腾讯是字符串 ``"121"``）——判定统一走 ``as_int``；
2. POI 列表键名 ``results`` -> ``data``（上层 ``parse_stays`` 认的是后者）；
3. POI 字段名 ``name`` -> ``title``、``telephone`` -> ``tel``；
4. 行政区 ``city`` / ``area`` -> ``ad_info.city`` / ``ad_info.district``。

**不要顺手把 ``status`` 转成字符串**：``_geo.check_status`` 按 provider 分表，
百度这张表全是 int，转成字符串会让每一次成功都被判成"未知错误码"。

## 额度熔断

百度的额度类错误码有三个，含义不同但都该"今天别再试"：
``4``（服务当日调用次数已超限）、``301``（永久配额超限）、``302``（天配额超限）。

``401/402`` 是**并发**超限，歇一下就好，**不熔断** ——
否则一次并发抖动会被升级成"整天不可用"。
"""

from __future__ import annotations

import math
import re
from datetime import date
from typing import Any

from agent_harness.tools import _quota
from agent_harness.tools._http import as_int, build_session, get_env, get_json

__all__ = [
    "BAIDU_STATUS_HINTS",
    "DIRECTION_URLS",
    "EXHAUSTED_STATUS",
    "GEOCODE_URL",
    "NO_KEY_HINT",
    "PLACE_URL",
    "MAX_PATH_POINTS",
    "MAX_TRANSIT_SEGMENTS",
    "PATH_MODES",
    "ROUTE_MODES",
    "check_status",
    "bd09_to_gcj02",
    "downsample_path",
    "gcj02_to_bd09",
    "geocode",
    "get_key",
    "is_exhausted",
    "parse_path",
    "parse_transit_steps",
    "poi_search",
    "quota_snapshot",
    "reset_quota_state",
    "reverse_geocode",
    "route",
    "route_path",
]

BASE = "https://api.map.baidu.com"
GEOCODE_URL = f"{BASE}/geocoding/v3/"
REVERSE_URL = f"{BASE}/reverse_geocoding/v3/"
PLACE_URL = f"{BASE}/place/v2/search"

#: 轻量级路线规划（DirectionLite）。比标准版少一些高级功能（多路线、未来出行），
#: 但额度与标准版同池（个人 5000/日），且**返回结构更接近腾讯**，归一化成本最低。
DIRECTION_URLS: dict[str, str] = {
    "driving": f"{BASE}/directionlite/v1/driving",
    "walking": f"{BASE}/directionlite/v1/walking",
    "transit": f"{BASE}/directionlite/v1/transit",
    "riding": f"{BASE}/directionlite/v1/riding",
}

#: 真的支持的模式（``riding`` 有接口，但本项目的 ``plan_route`` 只暴露这三种）。
ROUTE_MODES: tuple[str, ...] = ("driving", "walking", "transit")


#: 百度 BD-09 那套公式里的 "x_pi"（= π * 3000 / 180），名字照官方示例保留。
_X_PI = math.pi * 3000.0 / 180.0


def _outside_china(lng: float, lat: float) -> bool:
    """境外不做偏移：公式只在国内（GCJ-02 的定义域）成立。"""
    return not (73.66 < lng < 135.05 and 3.86 < lat < 53.55)


def gcj02_to_bd09(lng: float, lat: float) -> tuple[float, float]:
    """GCJ-02 -> BD-09。返回 ``(lng, lat)`` —— **经度在前**，跟上图那套一致。

    公式是百度官方示例的直译：先按极坐标把点转 0.00002 弧度 + 0.000003 弧度，
    再加固定偏移 ``(+0.0065, +0.006)``。这就是那 900 m 的来源。
    """
    lng_f, lat_f = float(lng), float(lat)
    if _outside_china(lng_f, lat_f):
        return lng_f, lat_f
    z = math.sqrt(lng_f * lng_f + lat_f * lat_f) + 0.00002 * math.sin(lat_f * _X_PI)
    theta = math.atan2(lat_f, lng_f) + 0.000003 * math.cos(lng_f * _X_PI)
    return z * math.cos(theta) + 0.0065, z * math.sin(theta) + 0.006


def bd09_to_gcj02(lng: float, lat: float) -> tuple[float, float]:
    """BD-09 -> GCJ-02（官方逆变换，误差在 1 m 内，够画图）。

    先减固定偏移、再做反向的极坐标修正。**顺序反了就错**：
    先转极坐标再减偏移，结果会偏十几米 —— 这种偏差在城市级别看不出来。
    """
    lng_f, lat_f = float(lng), float(lat)
    if _outside_china(lng_f, lat_f):
        return lng_f, lat_f
    x = lng_f - 0.0065
    y = lat_f - 0.006
    z = math.sqrt(x * x + y * y) - 0.00002 * math.sin(y * _X_PI)
    theta = math.atan2(y, x) - 0.000003 * math.cos(x * _X_PI)
    return z * math.cos(theta), z * math.sin(theta)


def _bd_pair_to_gcj(location: Any) -> dict[str, float] | None:
    """``{"lat": .., "lng": ..}``（BD-09）-> 同形状的 GCJ-02；缺字段返回 ``None``。"""
    if not isinstance(location, dict):
        return None
    try:
        lat = float(location["lat"])
        lng = float(location["lng"])
    except (KeyError, TypeError, ValueError):
        return None
    gcj_lng, gcj_lat = bd09_to_gcj02(lng, lat)
    return {"lat": round(gcj_lat, 6), "lng": round(gcj_lng, 6)}


def _gcj_pair_to_bd_text(text: Any) -> str:
    """``"纬度,经度"``（GCJ-02）-> 同样的字符串（BD-09）。

    解析不了就**原样返回**：让百度自己去报参数错，比在这里猜一个点强。
    """
    raw = str(text or "").strip()
    parts = raw.split(",")
    if len(parts) != 2:
        return raw
    try:
        lat = float(parts[0])
        lng = float(parts[1])
    except (TypeError, ValueError):
        return raw
    bd_lng, bd_lat = gcj02_to_bd09(lng, lat)
    return f"{bd_lat:.6f},{bd_lng:.6f}"


#: ``status`` -> 人能懂的一句话。**全项目唯一一份**，
#: 体检脚本 ``scripts/probe_map_key.py`` 直接 import，避免两边各写一套。
#:
#: 几个最容易误判的（2026-10-19 对照官方附录确认）：
#: - ``4`` 不是"参数错误"，是**当日调用次数已超限**（和 ``302`` 同义，只是措辞不同）；
#: - ``210`` 是 **IP 白名单**问题（本地宽带 IP 会变，白名单要填 ``0.0.0.0/0``）；
#: - ``220`` 是 **Referer** 问题，只有浏览器端 AK 才会报；
#: - ``240`` 是"这个应用**没勾**对应的服务"——不是 Key 无效，别看错。
BAIDU_STATUS_HINTS: dict[int, str] = {
    0: "正常",
    1: "服务器内部错误（百度侧超时或异常，重试一次）",
    2: "请求参数非法（多半是我们自己的参数拼错了）",
    3: "权限校验失败",
    4: (
        "服务当日调用次数已超限。个人开发者默认额度很小（地点检索 100/日、"
        "地理编码与路线各 5000/日），超限后次日 0 点重置；"
        "要长期跑就在控制台买配额流量包（个人认证即可购买）"
    ),
    5: "AK 不存在或非法（检查 AK 是否填错、是否已被删除）",
    8: "数据解析失败（query 里可能有特殊字符或全角符号）",
    9: "高级权限校验失败",
    101: "请求没有携带 AK 参数",
    102: "缺少 MCODE 参数（Mobile 类型应用才需要，本项目不该出现）",
    200: "APP 不存在或 AK 有误（AK 与创建的应用对不上）",
    201: "APP 被禁用（到控制台解禁）",
    202: "APP 被管理员删除",
    203: (
        "APP 类型错误 —— 用**服务端 AK** 调 Web 服务、用**浏览器端 AK** 调 JS API，"
        "两者不能混用（当前调用方拿错了 AK）"
    ),
    210: (
        "IP 校验失败 —— 服务端 AK 的 IP 白名单里没有本机出口 IP。"
        "本地宽带是动态 IP，建议把白名单填成 0.0.0.0/0"
    ),
    211: "SN 校验失败（本项目不用 SN 校验；若开了要同时填 SK）",
    220: (
        "Referer 校验失败 —— 浏览器端 AK 的 Referer 白名单没放行当前页面。"
        "本地端口会变，白名单填 * 最省事"
    ),
    230: "MCODE 校验失败",
    240: (
        "该应用禁用了这项服务 —— 到「应用管理 -> 你的应用 -> 启用服务」把"
        "「地点检索 / 地理编码 / 驾车路线规划 / 步行路线规划 / 公交路线规划(轻量)」勾上。"
        "注意**驾车、步行、公交是三独立的勾**：只勾了步行与公交时，"
        "驾车接口照样报 240（2026-10-19 实测）"
    ),
    250: "用户不存在",
    251: "用户未激活",
    252: "用户被加入黑名单",
    260: "服务不存在（接口路径拼错，或该服务未上线）",
    261: "服务被禁用",
    301: "永久配额超限（需要购买配额或提升账号权益）",
    302: (
        "天配额超限 —— 当天该接口的免费额度用完了，次日 0 点重置；"
        "买配额流量包可继续用（个人认证即可购买）"
    ),
    401: "并发超限（每秒请求太多，降低频率即可，不用等明天）",
    402: "并发超限（且服务总并发也满了，降低频率）",
}

#: 错误码分组。**全项目只在这里定义一次**，``_geo._classify`` 直接引用 ——
#: 早期为了"不依赖 provider 内部常量"在门面里抄了一份，结果单源下那份副本
#: 对行为没有任何影响（熔断发生在 ``_call`` 里），改坏了也没人发现。
#: 一处定义 + 一条行为断言，比两处"看起来更解耦"的副本可靠。

#: 额度类：今天别再试（命中即熔断）。
QUOTA_STATUS: frozenset[int] = frozenset({4, 301, 302})
#: 配置类：Key / 权限 / IP 白名单 / Referer / 没勾服务。
CONFIG_STATUS: frozenset[int] = frozenset(
    {
        3, 5, 9,
        101, 102,
        200, 201, 202, 203,
        210, 211, 220, 230,
        240,
        250, 251, 252,
        260, 261,
    }
)
#: 并发类：歇一下就好，**不熔断**（否则一次抖动会升级成"整天不可用"）。
RATE_STATUS: frozenset[int] = frozenset({401, 402})
#: 参数类：我们自己的 bug，必须暴露。
PARAM_STATUS: frozenset[int] = frozenset({2, 8})

#: 哪些 status 表示"这个接口今天别再试了"（``_call`` 里用它）。
EXHAUSTED_STATUS: frozenset[int] = QUOTA_STATUS

#: 没配 AK 时统一给这一句 —— 排查动作是确定的，不要每次现编。
NO_KEY_HINT = (
    "在项目根目录的 .env 里填 BAIDU_MAP_AK=<服务端 AK>"
    "（网页底图另需 BAIDU_MAP_JS_AK=<浏览器端 AK>），然后运行 "
    "scripts\\probe_map_key.py 体检（用装好依赖的那个 Python，见 docs/如何运行.md §2）。"
)

#: ``region(成都,0)`` -> ``成都``。腾讯用 ``boundary`` 表达检索范围，百度只要城市名。
_REGION_RE = re.compile(r"region\(\s*([^,()]+?)\s*(?:,\s*\d+\s*)?\)")

#: url -> 判定用尽的日期（``YYYY-MM-DD``）。
_QUOTA_EXHAUSTED: dict[str, str] = {}


def _today() -> str:
    return date.today().isoformat()


def is_exhausted(url: str) -> bool:
    """这个接口今天已经被判定用尽了吗（日期一变自动失效）。"""
    return _quota.is_exhausted(_QUOTA_EXHAUSTED, url, _today())


def _mark_exhausted(url: str) -> None:
    _quota.mark_exhausted(_QUOTA_EXHAUSTED, url, _today())


def reset_quota_state() -> None:
    """清空百度侧的熔断状态。

    进程内状态，清掉只影响"要不要再试一次"。``tests/conftest.py`` 的
    ``_disable_map_key`` 夹具会自动调，保证用例之间不串状态。
    """
    _quota.reset(_QUOTA_EXHAUSTED)


def quota_snapshot() -> dict[str, str]:
    """今天被判定用尽的百度接口（url -> 日期）。体检脚本与调试用。"""
    return _quota.snapshot(_QUOTA_EXHAUSTED, _today())


def get_key() -> str:
    """读百度**服务端** AK（Web 服务 API 用）。

    注意：浏览器端 AK 是另一个（``BAIDU_MAP_JS_AK``），两者不能互换 ——
    拿错会报 ``203 APP 类型错误``。
    """
    return get_env("BAIDU_MAP_AK")


def get_js_key() -> str:
    """读百度**浏览器端** AK（网页底图 BMapGL 用）。

    这是唯一允许下发给前端的 Key：它在浏览器里本来就是公开的，靠 Referer 白名单
    约束。**服务端 AK 绝不能走这条路** —— 它绑的是 IP 白名单，泄露出去等于把
    配额送给别人。
    """
    return get_env("BAIDU_MAP_JS_AK")


def parse_region(boundary: Any) -> str:
    """把腾讯风格的 ``region(成都,0)`` 解析成 ``成都``。

    认不出就原样返回（百度会用自己的错误码告诉我们参数不对），
    **绝不退化成全国搜索** —— 那会返回一堆跨城的同名酒店。
    """
    text = str(boundary or "").strip()
    if not text:
        return ""
    matched = _REGION_RE.search(text)
    if matched:
        return matched.group(1).strip()
    return text


def _call(
    url: str, params: dict[str, Any], session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """带 AK 的 GET：AK 从环境读，``session`` 只为测试注入。

    两道省额度的闸都在这里，上层不需要知道：

    1. 今天这个接口已经报过额度类错误 -> 直接返回错误，**不再发请求**；
    2. 这次响应命中额度类错误 -> 记一笔，后面的调用自然走第 1 条。
    """
    key = get_key()
    if not key:
        return None, "no BAIDU_MAP_AK configured"

    if is_exhausted(url):
        return None, _quota.exhausted_error(url)

    payload, error = get_json(
        session or build_session(), url, dict(params, ak=key, output="json")
    )
    if error is None and isinstance(payload, dict):
        status = as_int(payload.get("status"))
        if status in EXHAUSTED_STATUS:
            _mark_exhausted(url)
    return payload, error


def _ok(payload: dict[str, Any]) -> bool:
    return as_int(payload.get("status")) == 0


def check_status(payload: Any) -> tuple[str, str]:
    """判定业务成败，返回 ``(message, hint)``；成功时两者都是空串。

    **不能只看 HTTP 码**：百度与腾讯/高德一样，业务错误码在 body 的 ``status`` 里，
    HTTP 恒为 200。也**不能把缺失的 status 当成功**。
    """
    if not isinstance(payload, dict):
        return (
            "unexpected response (not a JSON object)",
            "返回体不是 JSON 对象，说明网关或接口变了。",
        )
    status = as_int(payload.get("status"))
    if status is None:
        return (
            "unexpected response (no usable status field)",
            "响应里没有 status 字段，说明返回体结构变了；请对照官方文档检查接口。",
        )
    if status == 0:
        return "", ""
    message = str(payload.get("message") or "").strip()
    hint = BAIDU_STATUS_HINTS.get(status, "未知错误码，请对照官方文档")
    detail = f"status={status}" + (f" {message}" if message else "")
    return detail, hint


def _normalize_geocode(payload: dict[str, Any]) -> dict[str, Any]:
    """把 ``geocoding/v3`` 的结果收成腾讯 ``geocoder/v1`` 的形状。

    两家的坐标都装在 ``result.location.{lat,lng}``，键名一致，所以这里只做三件事：
    确保是 float、**把 BD-09 换成 GCJ-02**（百度不接受 ``ret_coordtype``，见模块开头）、
    把百度的 ``level``（"门牌号"/"道路"）换个名字留着给模型看。
    """
    result = payload.get("result") or {}
    location = result.get("location") or {}
    lat, lng = location.get("lat"), location.get("lng")
    if lat is None or lng is None:
        # 百度偶尔返回 status=0 但没有坐标：当成"没有匹配"交给上层，而不是编一个点。
        return {"status": 0, "result": {}}

    point = _bd_pair_to_gcj({"lat": lat, "lng": lng})
    if point is None:
        return {"status": 0, "result": {}}

    normalized: dict[str, Any] = {"location": point}
    level = str(result.get("level") or "").strip()
    if level:
        normalized["level"] = level
    confidence = as_int(result.get("confidence"))
    if confidence is not None:
        normalized["confidence"] = confidence
    return {"status": 0, "result": normalized}


def geocode(
    address: str, session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """地址/地名 -> GCJ-02 坐标。

    成功时 ``payload["result"]["location"]`` 形如 ``{"lat": 30.57, "lng": 104.06}``。
    返回 ``(payload, error)``；**调用方必须再过一遍 ``check_status``** ——
    这个函数只管"拿到没拿到 JSON、结构对不对"，不管"业务上成不成功"。
    """
    payload, error = _call(
        GEOCODE_URL, {"address": str(address), "ret_coordtype": "bd09ll"}, session
    )
    if error or payload is None:
        return payload, error
    if not _ok(payload):
        return payload, None
    return _normalize_geocode(payload), None


def reverse_geocode(
    lat: float, lng: float, session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """坐标 -> 行政区（**城市名**为主），用于"这个点在哪座城市"。

    为什么需要它：跨城交通的第一步是"知道两端是哪两座城市" —— 12306 的站名
    字典按城市归并、机场检索要 ``region(城市)``，都缺不了这一环。靠前端传城市
    只能覆盖起点（会话城市），目的地那一端拿不到。

    入参是 **GCJ-02**（与项目内部口径一致），百度只要 BD-09，所以先
    ``gcj02_to_bd09`` 再发 —— **别指望 ``coord_type`` 参数**，它对地理编码无效。

    返回 ``{"status": 0, "result": {"city": "深圳市", "province": "广东省",
    "district": "南山区", "address": "..."}}``。城市名**原样保留"市"后缀**，
    剥后缀是调用方的事（``深圳市`` 与 ``深圳`` 在 12306 字典里写法不同）。
    """
    bd_lng, bd_lat = gcj02_to_bd09(float(lng), float(lat))
    payload, error = _call(
        REVERSE_URL,
        {"location": f"{bd_lat:.6f},{bd_lng:.6f}", "ret_coordtype": "bd09ll"},
        session,
    )
    if error or payload is None:
        return payload, error
    if not _ok(payload):
        return payload, None

    result = payload.get("result") or {}
    component = result.get("addressComponent") or {}
    if not isinstance(component, dict):
        component = {}
    city = str(component.get("city") or "").strip()
    province = str(component.get("province") or "").strip()
    # 直辖市（北京/上海/天津/重庆）的 city 字段在海淀这类查询里可能是空串，
    # 此时 province 就是城市名。**不猜**：两个都空就当没解析出来。
    if not city and province in _MUNICIPALITIES:
        city = province

    return {
        "status": 0,
        "result": {
            "city": city,
            "province": province,
            "district": str(component.get("district") or "").strip(),
            "address": str(result.get("formatted_address") or "").strip(),
        },
    }, None


#: 直辖市：``addressComponent.city`` 在部分响应里为空，只有 province。
_MUNICIPALITIES = frozenset({"北京市", "上海市", "天津市", "重庆市"})


def _normalize_poi(payload: dict[str, Any]) -> dict[str, Any]:
    """把 ``place/v2/search`` 的 ``results`` 收成腾讯 ``place/v1/search`` 的 ``data``。

    四处改名都在这里：``name`` -> ``title``、``telephone`` -> ``tel``、
    ``city``/``area`` -> ``ad_info``、``detail_info.tag`` -> ``category``。
    **丢掉没有坐标的条目** —— 没有坐标的 POI 喂给地图前端会直接崩。
    """
    data: list[dict[str, Any]] = []
    for raw in payload.get("results") or []:
        if not isinstance(raw, dict):
            continue
        location = raw.get("location") or {}
        lat, lng = location.get("lat"), location.get("lng")
        if lat is None or lng is None:
            continue

        detail = raw.get("detail_info") or {}
        title = str(raw.get("name") or "").strip()
        if not title:
            continue
        point = _bd_pair_to_gcj({"lat": lat, "lng": lng})
        if point is None:
            continue

        item: dict[str, Any] = {
            "title": title,
            "address": str(raw.get("address") or "").strip(),
            "location": point,
            "category": str(detail.get("tag") or detail.get("type") or "").strip(),
            "ad_info": {
                "city": str(raw.get("city") or "").strip(),
                "district": str(raw.get("area") or "").strip(),
            },
        }
        tel = str(raw.get("telephone") or "").strip()
        if tel:
            item["tel"] = tel
        data.append(item)

    normalized: dict[str, Any] = {"status": 0, "data": data}
    total = as_int(payload.get("total"))
    if total is not None:
        normalized["total"] = total
    return normalized


def poi_search(
    keyword: str,
    boundary: str,
    page_size: int = 10,
    page_index: int = 1,
    session: Any = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """地点检索。``boundary`` 沿用腾讯写法 ``region(成都,0)``，这里转成百度的 ``region``。

    两级「少打 POI」的约束：``page_size`` 上限 20（百度硬限），``scope=2``
    才有 ``detail_info.tag``（``category`` 的来源）。``page_num`` **从 0 开始**，
    而调用方习惯传 1-based，所以这里减 1。
    """
    region = parse_region(boundary)
    if not region:
        return None, "empty region: poi_search needs a city name"

    params = {
        "query": str(keyword),
        "region": region,
        "page_size": max(1, min(int(page_size), 20)),
        "page_num": max(0, int(page_index) - 1),
        "scope": 2,
        "ret_coordtype": "bd09ll",
    }
    payload, error = _call(PLACE_URL, params, session)
    if error or payload is None:
        return payload, error
    if not _ok(payload):
        return payload, None
    return _normalize_poi(payload), None


#: 一条公交方案最多保留几段。换乘十几次的方案对用户没有意义，而每段都要进模型
#: 上下文 —— 截断时置 ``truncated``，**不静默丢**。
MAX_TRANSIT_SEGMENTS = 12

#: 步行说明最多留这么多字。百度的 ``instruction`` 常带一长串路名，
#: 整句塞进上下文只会挤掉真正有用的站名。
MAX_WALK_HINT_CHARS = 40

#: 站名的三种历史写法（百度不同版本用过），按顺序认。
_STOP_NAME_KEYS: tuple[str, ...] = ("name", "wname", "stop_name")


def _stop_name(stop: Any) -> str:
    """从 ``depart_stop`` / ``arrive_stop`` 里取站名；取不到返回空串。

    **不编"某站"**：站名是用户要照着走的东西，编一个比留空更难排查 ——
    留空时模型会说"上车站未知"，编一个时会让人走错站。
    """
    if not isinstance(stop, dict):
        return ""
    for key in _STOP_NAME_KEYS:
        value = stop.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _line_name(busline: dict[str, Any]) -> str:
    """取线路名（``地铁1号线`` / ``82路``）；取不到返回空串。"""
    for key in ("busline_name", "name"):
        value = busline.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _seconds_to_minutes(raw: Any) -> int | None:
    """秒 -> 分钟，``max(1, ..)`` 保住"不到 1 分钟"。

    公交的 ``duration`` 与驾车**同样是秒**，这是本项目里最著名的一个坑：
    不换算会写出"40 小时"，而且 ``status`` 依然是 0。
    """
    seconds = as_int(raw)
    if seconds is None:
        return None
    return max(1, int(round(seconds / 60)))


def parse_transit_steps(steps: Any) -> dict[str, Any]:
    """把公交 ``routes[].steps`` 收成"用户能照着走"的分段链。

    返回 ``{"segments": [...], "transfer_count": n}``，截断时多一个 ``truncated``。
    每段只有两种 ``kind``：

    - ``walk``：``{"kind": "walk", "duration_minutes": 4, "distance_meters": 300, "text": "步行至天府广场"}``
    - ``ride``：``{"kind": "ride", "line": "地铁1号线", "from_stop": "天府广场",
      "to_stop": "省体育馆", "stop_count": 4, "duration_minutes": 15, "subway": true}``

    三条口径，每条都对应一种"看起来正常但没用"的失败：

    1. **不返回几何**。一条公交方案的折线动辄上百个点，进上下文就是几万 token 的
       噪音，而模型只念站名、不看坐标。画线是另一条通路（``route_path``），
       且当前**不支持公交**（见 ``PATH_MODES``）—— 这是有意的分工，不是遗漏。
    2. **没有 ``buslines`` 的就是步行段**，靠"有没有线路"判定，**不猜 step 的数字
       ``type``**：那个字段的含义各家版本不一致，猜错会把地铁讲成步行。
    3. **认不出的一律跳过，不抛异常**。少一段还能把剩下的讲清楚；
       抛出去就是整条路线都没有 —— 与 ``parse_path`` 放过坏点同一个理由。

    ``subway`` 只是**给人看的标签**（名字里含"地铁"），不参与任何判定：
    用户要的是"坐几号线"，而公交/地铁的区别在名字里已经说清楚了。
    """
    segments: list[dict[str, Any]] = []
    if not isinstance(steps, list):
        return {"segments": segments, "transfer_count": 0}

    for step in steps:
        if not isinstance(step, dict):
            continue

        buslines = step.get("buslines")
        first = buslines[0] if isinstance(buslines, list) and buslines else None
        busline = first if isinstance(first, dict) else None

        if busline is not None:
            line = _line_name(busline)
            if not line:
                # 有 buslines 却没有线路名：这段没法讲，跳过比编一个好
                continue
            ride: dict[str, Any] = {
                "kind": "ride",
                "line": line,
                "from_stop": _stop_name(busline.get("depart_stop")),
                "to_stop": _stop_name(busline.get("arrive_stop")),
            }
            stop_count = as_int(busline.get("stop_num"))
            if stop_count is None:
                stop_count = as_int(step.get("stop_num"))
            if stop_count is not None:
                ride["stop_count"] = stop_count
            minutes = _seconds_to_minutes(step.get("duration"))
            if minutes is None:
                minutes = _seconds_to_minutes(busline.get("duration"))
            if minutes is not None:
                ride["duration_minutes"] = minutes
            if "地铁" in line:
                ride["subway"] = True
            segments.append(ride)
            continue

        distance = as_int(step.get("distance"))
        minutes = _seconds_to_minutes(step.get("duration"))
        text = str(step.get("instruction") or "").strip()
        if distance is None and minutes is None and not text:
            continue
        walk: dict[str, Any] = {"kind": "walk"}
        if minutes is not None:
            walk["duration_minutes"] = minutes
        if distance is not None:
            walk["distance_meters"] = distance
        if text:
            walk["text"] = text[:MAX_WALK_HINT_CHARS]
        segments.append(walk)

    truncated = len(segments) > MAX_TRANSIT_SEGMENTS
    if truncated:
        segments = segments[:MAX_TRANSIT_SEGMENTS]

    rides = sum(1 for segment in segments if segment["kind"] == "ride")
    plan: dict[str, Any] = {
        "segments": segments,
        "transfer_count": max(0, rides - 1),
    }
    if truncated:
        plan["truncated"] = True
    return plan


def _normalize_route(payload: dict[str, Any], mode: str = "") -> dict[str, Any]:
    """把 ``directionlite/v1/{mode}`` 收成腾讯 ``direction/v1`` 的形状。

    **``duration`` 必须在这里从秒换成分钟**。腾讯的 ``duration`` 单位是**分钟**，
    百度的单位是**秒**，而上层 ``parse_route_payload`` 是照腾讯写的 ——
    不换算的话 2400 秒会被当成 2400 分钟（"40 分钟的路"写成"40 小时"），
    而且**全程不报错**。``max(1, ...)`` 是为了"不到 1 分钟"不写成 0。

    ``distance`` 两家都是米，不用动。

    **公交多收一层 ``segments``**（``mode == "transit"`` 时）：换乘链是用户真正
    要照着走的东西，而它在 ``routes[].steps`` 里 —— 不在这里收，上层就再也拿不到
    （``parse_route_payload`` 只看 ``routes[].distance/duration``）。
    驾车/步行**不加这个字段**：它们没有换乘，凭空多一个空数组只会让契约变模糊。
    """
    routes = (payload.get("result") or {}).get("routes") or []
    out: list[dict[str, Any]] = []
    for raw in routes:
        if not isinstance(raw, dict):
            continue
        entry: dict[str, Any] = {}
        distance = as_int(raw.get("distance"))
        if distance is not None:
            entry["distance"] = distance
        seconds = as_int(raw.get("duration"))
        if seconds is not None:
            entry["duration"] = max(1, int(round(seconds / 60)))
        if mode == "transit":
            plan = parse_transit_steps(raw.get("steps"))
            if plan["segments"]:
                entry["segments"] = plan["segments"]
                entry["transfer_count"] = plan["transfer_count"]
                if plan.get("truncated"):
                    entry["truncated"] = True
        out.append(entry)
    return {"status": 0, "result": {"routes": out}}


def route(
    mode: str, origin: str, destination: str, session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """算两点之间的路线。``origin`` / ``destination`` 是 ``"纬度,经度"`` 字符串。

    内部口径是 GCJ-02，而百度只认 BD-09：两端先换算，``coord_type`` 明写 ``bd09``。
    结果是**距离与耗时**，不含坐标，所以出参不用再换回来（几何在 ``route_path``）。
    """
    url = DIRECTION_URLS.get(mode)
    if url is None:
        return None, f"unsupported mode: {mode}"

    payload, error = _call(
        url,
        {
            "origin": _gcj_pair_to_bd_text(origin),
            "destination": _gcj_pair_to_bd_text(destination),
            "coord_type": "bd09ll",
            "ret_coordtype": "bd09ll",
        },
        session,
    )
    if error or payload is None:
        return payload, error
    if not _ok(payload):
        return payload, None
    return _normalize_route(payload, mode), None


#: 折线最多给前端的点数。一条 20 公里的驾车路线，原始 ``path`` 常有一两百个点；
#: 全传过去既费流量，前端逐点画也慢。抽稀到 50 点，肉眼看不出差别。
MAX_PATH_POINTS = 50

#: 能取到折线的模式。**公交不在里面**：``directionlite/v1/transit`` 的 ``steps``
#: 结构与驾车差得远（含 ``buslines``、上下车站），折线要另外解析一层 ——
#: 那和"坐几号线、在哪换乘"是同一个待办，属于新功能，不是顺手能带出来的。
PATH_MODES: tuple[str, ...] = ("driving", "walking", "riding")


def parse_path(text: Any) -> list[dict[str, float]]:
    """把 ``steps[].path`` 解析成 ``[{"lat": .., "lng": ..}, ...]``。

    注意这里**只是解析，不做坐标系换算**：百度吐的是 BD-09，换回 GCJ-02 在
    ``route_path`` 里做（也就是唯一知道"这段几何从哪来"的地方）。
    单独一个函数的好处是它纯粹、可离线断言，坏点也能逐点丢掉。

    ## 两个"不报错、但整条线都错"的陷阱

    1. **点序是 ``lng,lat``，而入参 ``origin`` 是 ``lat,lng``** —— 同一个接口
       一进一出顺序相反。官方返回示例是
       ``"path": "116.33964557069,40.01051873416;..."``（116 在前是北京经度）。
       搞反了整条线会跑到几百公里外，而 ``status`` 仍然是 0。
    2. 分隔符是**英文分号**、点内是**英文逗号**。全角分号或多余空格会在解析处
       静默产生坏点，地图上表现为"线断了一截"。

    坏段**直接跳过、不抛异常**：少一段折线还能把剩下的画完，抛出去就是整张图不画。
    """
    points: list[dict[str, float]] = []
    for chunk in str(text or "").split(";"):
        piece = chunk.strip()
        if not piece:
            continue
        parts = piece.split(",")
        if len(parts) != 2:
            continue
        try:
            lng = float(parts[0])
            lat = float(parts[1])
        except (TypeError, ValueError):
            continue
        if -180.0 <= lng <= 180.0 and -90.0 <= lat <= 90.0:
            points.append({"lat": lat, "lng": lng})
    return points


def downsample_path(
    points: list[dict[str, float]], limit: int = MAX_PATH_POINTS
) -> list[dict[str, float]]:
    """等距抽稀，**首尾必留**。

    首尾被抽掉的话，线头线尾各缩进一格，看着像"没到终点" —— 这种偏差很难
    归因到"抽稀"上，于是会被当成路线算错了。所以首尾是硬约定。
    """
    if len(points) <= limit:
        return list(points)
    if limit <= 2:
        return [points[0], points[-1]]
    step = (len(points) - 1) / float(limit - 1)
    indices = {0, len(points) - 1}
    for index in range(limit):
        indices.add(min(len(points) - 1, max(0, int(round(index * step)))))
    ordered = sorted(indices)
    if len(ordered) > limit:
        # 索引撞在一起时会少于 limit；撞不开时会多出来，从尾部砍但最后一个必留
        ordered = ordered[: limit - 1] + [ordered[-1]]
    return [points[index] for index in ordered]


def route_path(
    mode: str, origin: str, destination: str, session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """取一段路线的**折线几何**（给网页画线用）。

    返回 ``{"status": 0, "result": {"path": [{"lat","lng"}, ...]}}`` —— 形状与
    ``route()`` 一致，所以门面的归类 / 熔断 / ``attempts`` 全都能照用。

    ## 为什么单独开一个函数，而不是塞进 ``route()``

    ``route()`` 的返回值会进工具结果、进而进模型上下文。一条 20 公里驾车折线
    一两百个点，塞进去就是几万 token 的噪音 —— 模型不看坐标，它只要"距离与耗时"。
    分工是：``route()`` 给模型（数字），``route_path()`` 给前端（几何）。

    折线**本来就在 ``directionlite`` 的返回里**（``steps[].path``），不需要换完整版
    接口，也不用多勾服务、多花一次调用 —— 原来只是被 ``_normalize_route`` 丢掉了。
    公交不在这里，原因见 ``PATH_MODES``。
    """
    if mode not in PATH_MODES:
        return None, f"unsupported mode for path: {mode}"
    url = DIRECTION_URLS.get(mode)
    if url is None:
        return None, f"unsupported mode: {mode}"

    payload, error = _call(
        url,
        {
            "origin": _gcj_pair_to_bd_text(origin),
            "destination": _gcj_pair_to_bd_text(destination),
            "coord_type": "bd09ll",
            "ret_coordtype": "bd09ll",
        },
        session,
    )
    if error or payload is None:
        return payload, error
    if not _ok(payload):
        return payload, None

    points: list[dict[str, float]] = []
    for raw in (payload.get("result") or {}).get("routes") or []:
        if not isinstance(raw, dict):
            continue
        for step in raw.get("steps") or []:
            if isinstance(step, dict):
                for point in parse_path(step.get("path")):
                    shifted = _bd_pair_to_gcj(point)
                    if shifted is not None:
                        points.append(shifted)
        if points:
            # 只画第一条方案：几条备选叠在一起会变成一团乱线
            break
    return {"status": 0, "result": {"path": downsample_path(points)}}, None
