"""腾讯位置服务（LBS）WebService 的共用设施。

为什么单独成模块：``plan_route``（路线规划）/ ``find_stay``（住宿 POI）/
``poi_info``（补坐标）都要用同一套「读 Key + 翻错误码 + 归一坐标」。
写一份才能保证"体检脚本说通了"和"工具真拿得到"是同一件事 ——
这是本项目的一贯做法：**同一件事只留一处实现**。

## 三条实测约定（写死在代码里，因为都有坑）

1. **错误码装在 JSON 的 ``status`` 里，HTTP 状态码恒为 200**。
   判定成功**必须看 body**：只看 ``response.status_code`` 会把
   "每日额度用尽"当成成功，然后把一个字都没有的结果交给模型。
   更要紧的是 ``status`` 缺失时**不能当成功** —— 那多半是响应体变了；
   本项目在博查那边就吃过"证据消失"的亏（错误信息的键名读错 → 只看到 None）。
2. **坐标一律 GCJ-02**，形如 ``{"lat": .., "lng": ..}``；
   传给路线接口时写作 ``纬度,经度`` —— **纬度在前**，写反了不会报错，
   只会算出一段毫无意义的"路线"。
3. ``direction/v1`` 的 ``distance`` 单位是**米**、``duration`` 单位是**分钟**，
   工具层**原样透出、不做换算**（换算是模型与前端的事；字段名带上单位是为了不让人猜）。

## Key

``.env`` 里的 ``TENCENT_MAP_KEY``，与 ``BOCHA_API_KEY`` 同一套落位约定。
体检脚本 ``scripts/probe_tmap_key.py`` 也 import 本模块的错误码表，
所以"体检说通了但工具读不出来"这种假阳性不可能发生。
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Optional

from agent_harness.tools import _quota
from agent_harness.tools._http import as_int, build_session, get_env, get_json

__all__ = [
    "BASE",
    "DIRECTION_URLS",
    "EXHAUSTED_STATUS",
    "GEOCODER_URL",
    "MAX_TRANSIT_SEGMENTS",
    "PLACE_URL",
    "ROUTE_MODES",
    "TENCENT_STATUS_HINTS",
    "check_status",
    "format_lat_lng",
    "geocode",
    "get_map_key",
    "is_exhausted",
    "parse_lat_lng",
    "parse_transit_steps",
    "poi_search",
    "quota_snapshot",
    "reset_quota_state",
    "route",
]

BASE = "https://apis.map.qq.com/ws"
GEOCODER_URL = f"{BASE}/geocoder/v1/"
PLACE_URL = f"{BASE}/place/v1/search"
DIRECTION_URLS: dict[str, str] = {
    "driving": f"{BASE}/direction/v1/driving/",
    "walking": f"{BASE}/direction/v1/walking/",
    "transit": f"{BASE}/direction/v1/transit/",
}
ROUTE_MODES: tuple[str, ...] = ("driving", "walking", "transit")

#: ``status`` -> 人能懂的一句话。**这是全项目唯一一份**，
#: 体检脚本 ``scripts/probe_tmap_key.py`` 直接 import，避免两边各写一套。
#:
#: 几个容易误判的（2026-10-14 实测修正）：
#: - ``190`` 无效的 Key（Key 填错了）；``301`` Key 字段缺失/重复（**不是"参数不合法"那种 300**）；
#: - ``113`` = **授权**问题（没勾 WebServiceAPI）；``121`` = **额度**问题
#:   （**账户额度没分配给该 Key**，或当日真用尽）。**两个码是两份不同的证据**，
#:   不要混成一句"授权或配额问题"，否则排查顺序会乱。
TENCENT_STATUS_HINTS: dict[int, str] = {
    110: "请求来源未被授权（Key 没带上，或域名白名单把本机挡了）",
    111: "签名校验失败（本项目不用签名校验，检查 Key 是否填错）",
    112: "IP 未被授权",
    113: "此功能未被授权（多半是没勾 WebServiceAPI，或该接口未在控制台开通）",
    120: "此 Key 每秒请求量已达上限",
    121: (
        "此 Key 每日调用量已达上限。两种成因，先查第一种："
        "①控制台「配额管理 -> 账户额度」里该接口那一行的「已分配」是 0（如显示 0/200）—— "
        "即账户有额度但没分配给这个 Key（新 Key 最常见），点该行「配额分配」或右上角「一键分配」即可"
        "（**分配后要等一会儿才生效**）；"
        "②「已分配」不为 0，那才是当日真的用尽，次日 0 点自动重置（超限只是停服，不自动扣费）"
    ),
    190: "无效的 Key（对照控制台复制一遍，注意别少了中间那几段横线）",
    300: "请求参数不合法",
    301: "必要字段 key 缺少或有多个（没带 key，或同一请求里带了两个 key）",
    303: "该 Key 不允许使用此功能",
    347: "无匹配数据",
    348: "请求参数错误",
    356: "没有权限使用该接口",
}

#: 没配 Key 时统一给这一句 —— 排查动作是确定的，不要每次现编。
NO_KEY_HINT = (
    "在项目根目录的 .env 里填 TENCENT_MAP_KEY=<你的 Key>（申请免费，"
    "个人开发者日额度见 docs/数据来源策略.md），然后运行 "
    "scripts\\probe_tmap_key.py 体检（用装好依赖的那个 Python，见 docs/如何运行.md §2）。"
)

#: ``纬度,经度``（也容忍中文逗号与多余空格）
_LAT_LNG_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*[,，]\s*(-?\d+(?:\.\d+)?)\s*$")

# ----------------------------------------------------------------------
# 当日额度熔断（省配额的第一道闸）
# ----------------------------------------------------------------------
#
# 腾讯的额度是**按接口分池**的：个人开发者 ``place/v1/search`` 只有 200 次/日，
# 而 ``geocoder/v1`` 与 ``direction/v1`` 是 6000 次/日（见 docs/数据来源策略.md）。
# 额度过期后接口一直报 121，但**调用方还是会一次次地试** —— 一次行程 12 个地名
# 就是 12 次无效请求：慢、日志脏，还会让人误以为"服务挂了"。
#
# 所以命中 121 之后就记一笔，本进程内不再打同一个接口。
#
# **为什么只在进程内、且按自然日**：
# - 不落盘 —— 次日 0 点会重置，用户也可能临时提额；一个跨进程的"永黑名单"
#   比多试一次贵得多（错误恢复的成本远高于一次 HTTP）；
# - 只按 URL 分池 —— place 用尽**不影响** geocoder，这正好是我们想要的行为
#   （`/api/geocode` 因此能自动退到 geocoder 那条 6000/日 的通道）。

#: 哪些 status 表示"这个接口今天别再试了"。
#: **只收 121**：120 是"每秒频率超限"，歇一下就能继续，不该熔断一整天。
EXHAUSTED_STATUS: frozenset[int] = frozenset({121})

#: url -> 判定用尽的日期（``YYYY-MM-DD``）。**腾讯自己一张表**，
#: 与 ``_amap`` 的那张互不相干 —— 共用会把"腾讯额度用尽"变成"两家都不能用"。
_QUOTA_EXHAUSTED: dict[str, str] = {}


def _today() -> str:
    return date.today().isoformat()


def _is_exhausted(url: str) -> bool:
    """这个接口今天已经被判定用尽了吗（日期一变自动失效）。"""
    return _quota.is_exhausted(_QUOTA_EXHAUSTED, url, _today())


def is_exhausted(url: str) -> bool:
    """公开版：某个腾讯接口今天是否已判定用尽（门面与体检脚本读它）。"""
    return _is_exhausted(url)


def _mark_exhausted(url: str) -> None:
    _quota.mark_exhausted(_QUOTA_EXHAUSTED, url, _today())


def reset_quota_state() -> None:
    """清空腾讯侧的熔断状态（高德侧另有 ``_amap.reset_quota_state``）。

    进程内状态，清掉只影响"要不要再试一次"。测试用它保证用例之间不串状态
    （``tests/conftest.py`` 的 ``_disable_map_key`` 夹具会自动调）。
    """
    _quota.reset(_QUOTA_EXHAUSTED)


def quota_snapshot() -> dict[str, str]:
    """今天被判定用尽的腾讯接口（url -> 日期）。体检脚本与调试用。"""
    return _quota.snapshot(_QUOTA_EXHAUSTED, _today())



def get_map_key() -> str:
    """读腾讯地图 Key（走工具层同一入口，自动加载 ``.env``）。"""
    return get_env("TENCENT_MAP_KEY")


def parse_lat_lng(text: Any) -> Optional[tuple[float, float]]:
    """把 ``"39.915285,116.403857"`` 解析成 ``(纬度, 经度)``；不是坐标就返回 ``None``。

    **顺序是纬度在前**，与腾讯接口一致。这里返回值故意带上中文名注释而不是
    一个裸元组 —— 调用方一看到 ``parse_lat_lng`` 就该想起"别写反"。
    """
    if not isinstance(text, str):
        return None
    match = _LAT_LNG_RE.match(text)
    if not match:
        return None
    lat, lng = float(match.group(1)), float(match.group(2))
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return None
    return lat, lng


def format_lat_lng(lat: Any, lng: Any) -> str:
    """拼成腾讯接口要的 ``"纬度,经度"``（保留 6 位小数，官方文档口径）。"""
    return f"{float(lat):.6f},{float(lng):.6f}"


def check_status(payload: Any) -> tuple[str, str]:
    """检查腾讯响应的 ``status``，返回 ``(错误短语, 修复提示)``。

    **成功时两个都是空串**。三类失败分开处理，因为处理动作完全不同：

    - ``status`` 不是 0 -> 用错误码表翻成人话；
    - ``status`` 缺失 / 不是数字 -> 报"响应结构异常"，**绝不默认成功**；
    - 整包不是 dict -> 同上。
    """
    if not isinstance(payload, dict):
        return "unexpected response (not a JSON object)", "接口地址或网络异常，稍后重试。"
    status = as_int(payload.get("status"))
    if status is None:
        return (
            "unexpected response (no usable status field)",
            "响应里没有 status 字段，说明返回体结构变了；请对照官方文档检查接口。",
        )
    if status == 0:
        return "", ""
    message = str(payload.get("message") or "").strip()
    hint = TENCENT_STATUS_HINTS.get(status, "未知错误码，请对照官方文档")
    detail = f"status={status}" + (f" {message}" if message else "")
    return detail, hint


def _call(
    url: str, params: dict[str, Any], session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """带 Key 的 GET：Key 从环境读，``session`` 只为测试注入。

    两道省配额的闸都在这里，**上层（工具、前端接口）不需要知道**：

    1. 今天这个接口已经报过 121 -> 直接返回错误，**不再发请求**；
    2. 这次响应是 121 -> 记一笔，后面的调用自然走第 1 条。
    """
    key = get_map_key()
    if not key:
        return None, "no TENCENT_MAP_KEY configured"

    if _is_exhausted(url):
        return None, _quota.exhausted_error(url)

    payload, error = get_json(session or build_session(), url, dict(params, key=key))
    if error is None and isinstance(payload, dict):
        status = as_int(payload.get("status"))
        if status in EXHAUSTED_STATUS:
            _mark_exhausted(url)
    return payload, error


def geocode(
    address: str, session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """地址/地名 -> GCJ-02 坐标。

    成功时 ``payload["result"]`` 形如::

        {"title": "成都", "address": "...", "location": {"lat": 30.57, "lng": 104.06},
         "ad_info": {...}}

    返回 ``(payload, error)``。**调用方必须再过一遍 ``check_status``** ——
    这个函数只管"拿到没拿到 JSON"，不管"业务上成不成功"。

    ``session`` 只为测试注入（离线用例塞假 Session 进来）。
    """
    return _call(GEOCODER_URL, {"address": address}, session)


#: 换乘链最多给几段。超过就截断并打 ``truncated`` —— 一条跨城公交方案能有
#: 二三十段，全塞进上下文既费 token、模型也念不完；用户真正要的是前面几段
#: "坐哪路、在哪换"。与 ``_baidu.MAX_TRANSIT_SEGMENTS`` 同值同义。
MAX_TRANSIT_SEGMENTS = 12

#: 步行提示截断长度（腾讯给的 ``direction`` 形如"向东步行143米"）。
MAX_WALK_HINT_CHARS = 40


def _stop_title(place: Any) -> str:
    """从 ``geton`` / ``getoff`` 里取站名；取不到返回空串。

    **不编"某站"**：站名是用户要照着走的东西，编一个比留空更难排查 ——
    留空时模型会说"上车站未知"，编一个时会让人走错站。与 ``_baidu._stop_name``
    同一条口径。
    """
    if not isinstance(place, dict):
        return ""
    value = place.get("title")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ""


def _line_name(line: dict[str, Any]) -> str:
    """取线路名（``地铁1号线`` / ``82路``）；取不到返回空串。"""
    value = line.get("title")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ""


def _minutes(raw: Any) -> int | None:
    """腾讯的 ``duration`` **本来就是分钟**，直接取用。

    这是与百度最要命的一处差异：百度的 ``steps[].duration`` 是**秒**，
    得走 ``_baidu._seconds_to_minutes`` 除 60；腾讯这边再除一次的话，
    "地铁 8 分钟"会变成 0 分钟、"步行 14 分钟"变成 0 分钟，**而且全程不报错**
    （``status`` 依然是 0），只是整条路线看起来快得像瞬移。
    凡是"两家同一个字段单位不同"的地方，都必须在各自模块里换算，
    绝不在门面层统一处理 —— 门面无从判断拿到的是哪一家。

    0 或负数视为无效信息，不写这个字段（缺失比"步行 0 分钟"诚实）。
    """
    value = as_int(raw)
    if value is None or value <= 0:
        return None
    return value


def parse_transit_steps(steps: Any) -> dict[str, Any]:
    """把 ``direction/v1/transit`` 的 ``routes[].steps`` 收成"用户能照着走"的分段链。

    返回 ``{"segments": [...], "transfer_count": n}``，截断时多一个 ``truncated``。
    每段只有两种 ``kind``（与 ``_baidu.parse_transit_steps`` **完全同形**，
    所以门面 ``parse_route_payload`` 不需要知道数据来自哪一家）：

    - ``walk``：``{"kind": "walk", "duration_minutes": 2, "distance_meters": 143, "text": "向东步行143米"}``
    - ``ride``：``{"kind": "ride", "line": "地铁1号线", "from_stop": "天府广场",
      "to_stop": "省体育馆", "stop_count": 3, "duration_minutes": 8, "subway": true}``

    四条口径，每条都对应一种"看起来正常但没用"的失败：

    1. **乘车段的判据是"有没有 ``lines``"**，不看 ``steps[].mode`` 的字符串。
       拿字段的有无做判据是稳的，拿枚举值做判据则随版本漂移 —— 这与百度那边
       "不看 ``type`` 数字"是同一条原则。
    2. **``geton`` / ``getoff`` 在 ``lines[]`` 里，不在 ``steps[]`` 里**。
       在 step 上读这两个键永远是 ``None``，于是每条地铁都成了"从某站到某站"。
    3. **一段可能有多条可选线路**（``lines`` 是数组，如"82路 / 99路 都能坐"）。
       取第一条有名字的，与百度取 ``buslines[0]`` 一致；全都没名字就跳过。
    4. **不返回几何**。``lines[].polyline`` 是压缩坐标串，动辄上百点，
       进上下文就是几万 token 的噪音。画线是另一条通路，与"报线路"分工不同。
    """
    segments: list[dict[str, Any]] = []
    if not isinstance(steps, list):
        return {"segments": segments, "transfer_count": 0}

    for step in steps:
        if not isinstance(step, dict):
            continue

        lines = step.get("lines")
        line = None
        if isinstance(lines, list):
            for candidate in lines:
                if isinstance(candidate, dict) and _line_name(candidate):
                    line = candidate
                    break

        if line is not None:
            title = _line_name(line)
            ride: dict[str, Any] = {
                "kind": "ride",
                "line": title,
                "from_stop": _stop_title(line.get("geton")),
                "to_stop": _stop_title(line.get("getoff")),
            }
            stop_count = as_int(line.get("station_count"))
            if stop_count is not None:
                ride["stop_count"] = stop_count
            minutes = _minutes(step.get("duration"))
            if minutes is None:
                minutes = _minutes(line.get("duration"))
            if minutes is not None:
                ride["duration_minutes"] = minutes
            vehicle = str(line.get("vehicle") or "").upper()
            # ``subway`` 只是给人看的标签（车型字段或名字含"地铁"），不参与任何判定：
            # 用户要的是"坐几号线"，公交/地铁的区别在名字里已经说清楚了。
            if "SUBWAY" in vehicle or "地铁" in title:
                ride["subway"] = True
            segments.append(ride)
            continue

        distance = as_int(step.get("distance"))
        minutes = _minutes(step.get("duration"))
        # 腾讯的 ``direction`` 只是**方位词**（"东北" / "东"），不是百度那种
        # 整句 ``instruction``。直接当 ``text`` 透出去，模型会念出"步行 2 分钟，
        # 东北"这种半句话；拼上距离才是人话（"向东北步行143米"）。
        bearing = str(step.get("direction") or "").strip()
        if bearing and distance is not None:
            text = f"向{bearing}步行{distance}米"
        elif bearing:
            text = f"向{bearing}步行"
        else:
            text = ""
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
    """公交时把 ``routes[].steps`` 收成 ``segments``；驾车/步行原样返回。

    **原样返回**是刻意的：驾车/步行没有换乘，凭空多一个空数组只会让契约变模糊
    （``parse_route_payload`` 是按"有 ``segments`` 就是公交"来判断的）。

    公交这边**只留必要字段**，不把整个 ``routes[]`` 透出去 —— 里面装着
    ``steps[].lines[].polyline``（压缩坐标串）和途经站坐标，进模型上下文就是
    几万 token 的噪音，而模型只念站名、不看坐标。
    """
    if mode != "transit":
        return payload
    routes = (payload.get("result") or {}).get("routes") or []
    out: list[dict[str, Any]] = []
    for raw in routes:
        if not isinstance(raw, dict):
            continue
        entry: dict[str, Any] = {}
        distance = as_int(raw.get("distance"))
        if distance is not None:
            entry["distance"] = distance
        duration = as_int(raw.get("duration"))
        if duration is not None:
            entry["duration"] = duration
        price = as_int(raw.get("price"))
        if price is not None and price >= 0:
            # 腾讯的 ``price`` 单位是**分**；-1 表示"未提供"，不是"免费"。
            entry["price_cents"] = price
        plan = parse_transit_steps(raw.get("steps"))
        if plan["segments"]:
            entry["segments"] = plan["segments"]
            entry["transfer_count"] = plan["transfer_count"]
            if plan.get("truncated"):
                entry["truncated"] = True
        out.append(entry)
    normalized = dict(payload)
    normalized["result"] = dict(payload.get("result") or {}, routes=out)
    return normalized


def route(
    mode: str, origin: str, destination: str, session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """算两点之间的路线。``origin`` / ``destination`` 是 ``"纬度,经度"`` 字符串。

    ``mode`` 必须是 ``ROUTE_MODES`` 里的一个（调用方先做别名归一）。

    公交（``transit``）多走一步 ``_normalize_route``：腾讯的换乘链在
    ``routes[].steps[].lines[]`` 里，不收出来上层就只能看到"35 分钟"，
    看不到"坐 1 号线到省体育馆换 3 号线"—— 而那才是用户问的。
    """
    url = DIRECTION_URLS.get(mode)
    if url is None:
        return None, f"unsupported mode: {mode}"
    payload, error = _call(url, {"from": origin, "to": destination}, session)
    if error or payload is None:
        return payload, error
    if as_int(payload.get("status")) != 0:
        # 业务失败：原样交出去，让门面的 ``check_status`` 走它自己的错误分表。
        # **不要**在这里归一化 —— 失败响应没有 ``result.routes``，硬塞一个空数组
        # 会把"算出错了"伪装成"算出来但没路线"。
        return payload, None
    return _normalize_route(payload, mode), None


def poi_search(
    keyword: str,
    boundary: str,
    page_size: int = 10,
    page_index: int = 1,
    session: Any = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """地点检索（POI 搜索）。``boundary`` 形如 ``region(成都,0)``。

    返回 ``(payload, error)``，命中结果在 ``payload["data"]`` 里。
    """
    return _call(
        PLACE_URL,
        {
            "keyword": keyword,
            "boundary": boundary,
            "page_size": max(1, min(int(page_size), 20)),
            "page_index": max(1, int(page_index)),
        },
        session,
    )
