"""高德开放平台 Web 服务（v3 REST）——**备用地图源**。

## 它为什么存在

腾讯 ``place/v1/search`` 个人开发者只有 **200 次/日**，跑两遍验收就见底；买配额要
营业执照，个人买不了。高德**只要个人实名**，POI 100/日、地理编码与路径规划各
5000/日 —— 额度结构正好和腾讯互补（腾讯 6000 / 6000，高德 5000 / 5000）。

## 本模块只做一件事：**把高德响应整形成腾讯形状**

上层（``plan_route`` / ``find_stay`` / ``search_hotels`` / ``poi_info`` / 网页取坐标）
的解析器都是照着腾讯的返回写的。如果让它们各自再认一套结构，等于把"哪家返回
什么"抄五份。所以归一化**全部收口在这里**：

    geocode   -> {"status": 0, "result": {"title", "address", "location": {"lat","lng"}}}
    poi       -> {"status": 0, "data": [{"title", "address", "location", ..., "tel", "category"}]}
    route     -> {"status": 0, "result": {"routes": [{"distance": 米, "duration": 分钟}]}}
    失败      -> {"status": <infocode>, "message": "infocode=... ..."}

归一后成功一律是 ``status: 0``，于是上层的 ``if payload["status"] == 0`` 逻辑对两家通用。

## 四个必踩的坑（每个都不报错，只会给出**错的数字**）

1. **经纬顺序相反**：高德是 ``"经度,纬度"``，腾讯是 ``"纬度,经度"``。
   写反了接口照常返回，只是路线从成都开到了海里。本模块**只在自己发 HTTP 时**换序，
   内部一律用 ``{"lat": .., "lng": ..}``。
2. **``duration`` 单位是秒**：腾讯是分钟。``2644`` 不换算会被讲成"2644 分钟"。
   统一 ``max(1, round(sec / 60))``。
3. **空字段是 ``[]`` 不是 ``""``**：``str([])`` 会变成字面量 ``"[]"`` 塞进模型上下文。
   所有文本字段走 ``_text()``。
4. **成功要两个条件**：``status == "1"`` **且** ``infocode == "10000"``。
   ``status`` 是字符串，``"0"`` 也是真值，不能用真值判断。

## 额度

``10003``（日额度封停）会记一笔熔断，当天不再打这个接口；``10004``（每分钟超限）
**不熔断** —— 下一分钟就恢复了，为它熔断一整天比多试一次贵得多。
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Optional

from agent_harness.tools import _quota
from agent_harness.tools._http import as_int, build_session, get_env, get_json

__all__ = [
    "AMAP_INFOCODE_HINTS",
    "BASE",
    "DIRECTION_URLS",
    "EXHAUSTED_INFOCODE",
    "GEOCODE_URL",
    "MAX_OFFSET",
    "NO_KEY_HINT",
    "PLACE_URL",
    "SUPPORTED_ROUTE_MODES",
    "check_status",
    "geocode",
    "get_key",
    "is_exhausted",
    "poi_search",
    "quota_snapshot",
    "reset_quota_state",
    "route",
]

BASE = "https://restapi.amap.com/v3"
GEOCODE_URL = f"{BASE}/geocode/geo"
PLACE_URL = f"{BASE}/place/text"
DIRECTION_URLS: dict[str, str] = {
    "driving": f"{BASE}/direction/driving",
    "walking": f"{BASE}/direction/walking",
    # 公交要 ``city``（城市编码），而 ``plan_route`` 只有两个地名/坐标、没有城市参数，
    # 所以**故意不实现** —— 见 ``route()`` 里那句明确的拒绝。
    "transit": f"{BASE}/direction/transit/integrated",
}

#: 高德 ```offset``（每页条数）上限 25。
MAX_OFFSET = 25

#: 本模块真正支持的路线模式（公交不在其中，理由见 ``route``）。
SUPPORTED_ROUTE_MODES: tuple[str, ...] = ("driving", "walking")

#: ``infocode`` -> 人能懂的一句话。**全项目唯一一份**，
#: 体检脚本与门面的 ``check_status`` 都读它，避免两边各写一套。
#:
#: 只收录我们真会遇到的那些（官方错误码表有 30 多个，全抄进来没人看）：
#: - ``10003`` 日额度封停（次日 0 点解封）—— **唯一触发熔断的**；
#: - ``10004`` 每分钟超限（下一分钟解封）—— **不熔断**；
#: - ``10009`` 用 JS API 的 Key 调 Web 服务（建 Key 时服务平台选错了）；
#: - ``10044`` 账号维度日超限：**官方错误码表里没查到，只在社区见过**，
#:   所以只给一句提示，**不放进熔断集合**（把未核实的码当"今天全死"，
#:   会把配置错误误判成配额问题 —— 那是本项目最忌讳的"证据消失"）。
AMAP_INFOCODE_HINTS: dict[int, str] = {
    10000: "请求正常",
    10001: "Key 不正确或已过期（对照控制台复制一遍，注意别多空格）",
    10002: (
        "没有权限使用该服务，或请求路径拼错。常见成因："
        "建 Key 时「服务平台」没选「Web 服务」"
    ),
    10003: (
        "该 Key 当日访问量已超限，系统自动封停，次日 0 点自动解封。"
        "高德个人开发者额度：POI 搜索 100/日、地理编码 5000/日、路径规划 5000/日"
    ),
    10004: "单位时间（1 分钟）内访问过于频繁，下一分钟自动解封",
    10005: "IP 白名单里没有本机出口 IP（控制台 > 配置 里改）",
    10006: "绑定的域名无效（控制台重新设置）",
    10007: "数字签名校验未通过（本项目不用签名，检查是否误开了该功能）",
    10009: (
        "Key 与请求平台不符：用「Web端(JS API)」的 Key 调了 Web 服务接口。"
        "请新建一个「服务平台 = Web服务」的 Key"
    ),
    10010: "单个 IP 访问量超限，且不会自动恢复（需在控制台或工单处理）",
    10012: "权限不足，服务请求被拒绝",
    10013: "Key 已被删除",
    10014: "QPS 超出限制（请求太快，歇一下）",
    10016: "服务器负载过高，稍后重试",
    10017: "所请求的资源不可用",
    10019: "某服务的总 QPS 超限",
    10020: "某 Key 对某接口的 QPS 超限",
    10021: "账号维度 QPS 超限",
    10026: "账号处于封禁状态",
    10044: "疑似账号维度日调用量超限（社区反馈，官方错误码表未收录，未能核实）",
    20000: "请求参数非法",
    20001: "缺少必填参数",
    20002: "请求协议非法",
    20003: "其他服务端未知错误",
}

#: 没配 Key 时统一给这一句。
NO_KEY_HINT = (
    "在项目根目录的 .env 里填 AMAP_KEY=<你的 Key>（个人实名即可，不需要营业执照），"
    "然后运行 scripts\\probe_map_keys.py 体检（用装好依赖的那个 Python，见 docs/如何运行.md §2）。"
    "建 Key 时「服务平台」必须选 **Web服务**，选成「Web端(JS API)」调 REST 会报 10009。"
)

#: 高德要的 ``经纬度`` 是**经度在前**；``region(成都,0)`` 里取出城市名。
_REGION_RE = re.compile(r"^\s*region\(\s*([^,，]+?)\s*,\s*\d+\s*\)\s*$")

#: ``infocode`` 里哪些表示"这个接口今天别再试了"。
EXHAUSTED_INFOCODE: frozenset[int] = frozenset({10003})

#: 高德自己一张熔断表（与腾讯那张互不相干）。
_QUOTA_EXHAUSTED: dict[str, str] = {}


def _today() -> str:
    return date.today().isoformat()


def get_key() -> str:
    """读高德 Key（走工具层同一入口，自动加载 ``.env``）。"""
    return get_env("AMAP_KEY")


def reset_quota_state() -> None:
    """清空高德侧的熔断状态（腾讯侧另有 ``_tencent.reset_quota_state``）。"""
    _quota.reset(_QUOTA_EXHAUSTED)


def is_exhausted(url: str) -> bool:
    """某个高德接口今天是否已判定用尽（门面与体检脚本读它）。"""
    return _quota.is_exhausted(_QUOTA_EXHAUSTED, url, _today())


def quota_snapshot() -> dict[str, str]:
    """今天被判定用尽的高德接口（url -> 日期）。"""
    return _quota.snapshot(_QUOTA_EXHAUSTED, _today())


def _text(value: Any) -> str:
    """高德的空字段常常是 ``[]`` / ``{}`` / ``None``，一律归成空串。"""
    return value.strip() if isinstance(value, str) else ""


def _photo_urls(photos: Any, limit: int = 3) -> list[str]:
    """``photos: [{title: [], url: "..."}]`` -> 可用的图片 URL 列表。

    两个坑：
    - 高德部分图给的是 ``http://``，页面是 https 时会被按混合内容拦掉，统一升到 https；
    - ``url`` 可能带 ``?type=pic`` 之类的参数，**原样保留** —— 去掉反而可能取不到图。
    """
    urls: list[str] = []
    for item in photos if isinstance(photos, list) else []:
        if not isinstance(item, dict):
            continue
        url = _text(item.get("url"))
        if url.startswith("http://"):
            url = "https://" + url[len("http://") :]
        if url.startswith("https://") and url not in urls:
            urls.append(url)
        if len(urls) >= limit:
            break
    return urls


def _split_lng_lat(text: Any) -> Optional[dict[str, float]]:
    """``"104.063,30.669"``（**经度在前**）-> ``{"lat": 30.669, "lng": 104.063}``。"""
    if not isinstance(text, str):
        return None
    parts = text.split(",")
    if len(parts) != 2:
        return None
    try:
        lng, lat = float(parts[0]), float(parts[1])
    except ValueError:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return None
    return {"lat": lat, "lng": lng}


def _lng_lat(text: Any) -> Optional[str]:
    """``"纬度,经度"``（本项目的内部口径）-> 高德要的 ``"经度,纬度"``。"""
    if not isinstance(text, str):
        return None
    parts = text.split(",")
    if len(parts) != 2:
        return None
    try:
        lat, lng = float(parts[0]), float(parts[1])
    except ValueError:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return None
    return f"{lng:.6f},{lat:.6f}"


def _city_from_boundary(boundary: Any) -> Optional[str]:
    """``region(成都,0)`` -> ``"成都"``；认不出来返回 ``None``。

    **认不出来就报错，绝不退化成全国搜索** —— 全国搜"酒店"会把别的城市的店
    排在前面，用户看不出问题，这比直接报错坏得多。
    """
    match = _REGION_RE.match(str(boundary or ""))
    return match.group(1).strip() if match else None


def check_status(payload: Any) -> tuple[str, str]:
    """检查**归一后**的响应，返回 ``(错误短语, 修复提示)``；成功两个都是空串。

    归一后的成功一律是 ``status: 0``（见模块文档），所以这里不需要知道原始
    ``status: "1"`` 那套；失败时 ``status`` 里放的是 ``infocode``。
    """
    if not isinstance(payload, dict):
        return "unexpected response (not a JSON object)", "接口地址或网络异常，稍后重试。"
    status = as_int(payload.get("status"))
    if status is None:
        return (
            "unexpected response (no usable status field)",
            "响应里没有可用的状态码，说明返回体结构变了；请对照官方文档检查接口。",
        )
    if status == 0:
        return "", ""
    message = _text(payload.get("message"))
    hint = AMAP_INFOCODE_HINTS.get(status, "未知错误码，请对照高德官方错误码表")
    detail = f"status={status}" + (f" {message}" if message else "")
    return detail, hint


def _failure(raw: dict[str, Any]) -> dict[str, Any]:
    """把一次"业务失败"整形成统一形状（``status`` 放 infocode）。"""
    infocode = as_int(raw.get("infocode"))
    info = _text(raw.get("info"))
    message = _text(raw.get("message"))
    if not message:
        message = f"infocode={infocode} {info}".strip() if infocode is not None else ""
    return {
        "status": infocode,
        "message": message,
        "_provider": "amap",
    }


def _is_ok(raw: Any) -> bool:
    """成功判定：``status == "1"`` **且** ``infocode == 10000``，两个条件缺一不可。"""
    if not isinstance(raw, dict):
        return False
    return _text(raw.get("status")) == "1" and as_int(raw.get("infocode")) == 10000


def _call(
    url: str, params: dict[str, Any], session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """带 Key 的 GET，返回 ``(raw_json, error)``；业务成败由调用方用 ``_is_ok`` 判。

    两道省配额的闸与腾讯那边对称：
    1. 今天这个接口已报过 10003 -> 直接返回错误，**不再发请求**；
    2. 这次是 10003 -> 记一笔。
    """
    key = get_key()
    if not key:
        return None, "no AMAP_KEY configured"

    if _quota.is_exhausted(_QUOTA_EXHAUSTED, url, _today()):
        return None, _quota.exhausted_error(url)

    raw, error = get_json(session or build_session(), url, dict(params, key=key))
    if error is None and isinstance(raw, dict):
        infocode = as_int(raw.get("infocode"))
        if infocode in EXHAUSTED_INFOCODE:
            _quota.mark_exhausted(_QUOTA_EXHAUSTED, url, _today())
    return raw, error


def geocode(
    address: str, session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """地址/地名 -> GCJ-02 坐标（归一成腾讯 ``result.location`` 形状）。

    **空结果是成功**（``status: 0`` + 没有 ``location``）：让上层的
    "没匹配到该地点"分支去处理，而不是报一条语义模糊的错误。
    """
    raw, error = _call(GEOCODE_URL, {"address": address}, session)
    if error:
        return None, error
    if not _is_ok(raw):
        return _failure(raw or {}), None

    geocodes = (raw or {}).get("geocodes")
    first = geocodes[0] if isinstance(geocodes, list) and geocodes else None
    if not isinstance(first, dict):
        return {"status": 0, "result": {}, "_provider": "amap"}, None

    formatted = _text(first.get("formatted_address"))
    result: dict[str, Any] = {
        # 腾讯那边标题是 ``title``；高德给的是完整地址，用它当标题最不误导
        "title": formatted or str(address or "").strip(),
        "address": formatted,
    }
    location = _split_lng_lat(first.get("location"))
    if location:
        result["location"] = location
    district = _text(first.get("district"))
    if district:
        result["ad_info"] = {"district": district}
    return {"status": 0, "result": result, "_provider": "amap"}, None


def poi_search(
    keyword: str,
    boundary: str,
    page_size: int = 10,
    page_index: int = 1,
    session: Any = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """地点检索（``place/text``），``boundary`` 仍用腾讯的 ``region(城市,0)`` 写法。

    ``region(城市,0)`` 里的城市名喂给高德的 ``city`` 并打开 ``citylimit``，
    这样"成都 + 春熙路酒店"仍然只搜成都。
    """
    city = _city_from_boundary(boundary)
    if city is None:
        return (
            None,
            f"unsupported boundary: {boundary!r} (expected 'region(<city>,<n>)')",
        )

    offset = max(1, min(int(page_size), MAX_OFFSET))
    params = {
        "keywords": keyword,
        "city": city,
        "citylimit": "true",
        "offset": offset,
        "page": max(1, int(page_index)),
        # ``all`` 才会带 ``photos`` / ``biz_ext``（评分、营业时间）。
        # **不多花额度**：同一个请求，只是返回体变大 —— 而高德的搜索类额度是
        # 个人 100 次/日，绝不能为了取图再单独发一次。
        "extensions": "all",
    }
    raw, error = _call(PLACE_URL, params, session)
    if error:
        return None, error
    if not _is_ok(raw):
        return _failure(raw or {}), None

    pois = (raw or {}).get("pois")
    data: list[dict[str, Any]] = []
    for poi in pois if isinstance(pois, list) else []:
        if not isinstance(poi, dict):
            continue
        entry: dict[str, Any] = {
            "title": _text(poi.get("name")),
            "address": _text(poi.get("address")),
            "category": _text(poi.get("type")),
        }
        location = _split_lng_lat(poi.get("location"))
        if location:
            entry["location"] = location
        district = _text(poi.get("adname"))
        if district:
            entry["ad_info"] = {"district": district}
        tel = _text(poi.get("tel"))
        if tel:
            entry["tel"] = tel
        photos = _photo_urls(poi.get("photos"))
        if photos:
            entry["photos"] = photos
        data.append(entry)
    return {"status": 0, "data": data, "_provider": "amap"}, None


def route(
    mode: str, origin: str, destination: str, session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """算两点之间的路线。``origin`` / ``destination`` 是 ``"纬度,经度"``（内部口径）。

    **公交（transit）不发请求**：高德的公交接口必须传 ``city``（城市编码），
    而 ``plan_route`` 只有两个地名/坐标。与其猜一个城市编码（猜错就是一条
    用户会照着走的错路线），不如明确说"备用源没有公交数据"。
    """
    if mode not in SUPPORTED_ROUTE_MODES:
        if mode == "transit":
            return None, "transit is not supported by the fallback provider"
        return None, f"unsupported mode: {mode}"

    origin_text = _lng_lat(origin)
    destination_text = _lng_lat(destination)
    if origin_text is None or destination_text is None:
        return None, "origin/destination must be '纬度,经度'"

    params = {
        "origin": origin_text,
        "destination": destination_text,
        "extensions": "base",
    }
    raw, error = _call(DIRECTION_URLS[mode], params, session)
    if error:
        return None, error
    if not _is_ok(raw):
        return _failure(raw or {}), None

    paths = ((raw or {}).get("route") or {}).get("paths")
    routes: list[dict[str, int]] = []
    for path in paths if isinstance(paths, list) else []:
        if not isinstance(path, dict):
            continue
        legs: dict[str, int] = {}
        distance = as_int(path.get("distance"))
        if distance is not None:
            legs["distance"] = distance
        seconds = as_int(path.get("duration"))
        if seconds is not None:
            # 高德是秒、腾讯是分钟；不换算就会被讲成"2644 分钟"，而且不报错
            legs["duration"] = max(1, int(round(seconds / 60)))
        if legs:
            routes.append(legs)
    return {"status": 0, "result": {"routes": routes}, "_provider": "amap"}, None
