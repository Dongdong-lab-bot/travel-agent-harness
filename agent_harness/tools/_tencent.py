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

## Key（可以有多把）

``.env`` 里的 ``TENCENT_MAP_KEY``，与 ``BOCHA_API_KEY`` 同一套落位约定；
其后可以再写 ``TENCENT_MAP_KEY_2`` … ``TENCENT_MAP_KEY_9`` 作为备用，
**按编号顺序**优先使用。体检脚本 ``scripts/probe_tmap_key.py`` 也 import
本模块的错误码表，所以"体检说通了但工具读不出来"这种假阳性不可能发生。

### 为什么"用完一把换下一把"不能做成一维开关

腾讯的额度是 **``(Key, 接口)`` 二维**的：同一把 Key 下 ``place/v1/search``
200 次/日、``geocoder/v1`` 与 ``direction/v1`` 各 6000 次/日，互不相干。
2026-11-25 实测就撞上了：备用 Key 的 ``place`` 还能命中 636 条，``geocoder``
已经报 121。若按"这把 Key 废了就整把换掉"，那把 Key 剩下的 ``place``
（最紧的井）就白扔了。

所以熔断表记的是 **``(第几把 Key, 哪个接口)``**，见 ``_QUOTA_EXHAUSTED``。
"""

from __future__ import annotations

import math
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
    "PATH_MODES",
    "PATH_URLS",
    "PLACE_URL",
    "ROUTE_MODES",
    "TENCENT_STATUS_HINTS",
    "MAX_TRANSIT_LEGS",
    "MAX_TRANSIT_OPTIONS",
    "check_status",
    "decode_polyline",
    "format_lat_lng",
    "geocode",
    "get_js_key",
    "get_map_key",
    "get_map_keys",
    "ip_location",
    "is_exhausted",
    "parse_lat_lng",
    "parse_transit_steps",
    "poi_search",
    "quota_snapshot",
    "reset_quota_state",
    "reverse_geocode",
    "route",
    "route_path",
    "transit_path",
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

#: **折线**用的接口。与 ``ROUTE_MODES`` 分开：骑行（``riding``）只用来画线，
#: 不进 ``plan_route`` 的对外契约（那张表只承诺驾车/步行/公交）。
#: 腾讯这里叫 ``bicycling``，与百度的 ``riding`` 是同一件事的两种叫法。
PATH_URLS: dict[str, str] = {
    "driving": DIRECTION_URLS["driving"],
    "walking": DIRECTION_URLS["walking"],
    "riding": f"{BASE}/direction/v1/bicycling/",
}
PATH_MODES: tuple[str, ...] = tuple(PATH_URLS)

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
# 腾讯的额度是**按 (Key, 接口) 分池**的：个人开发者 ``place/v1/search`` 只有
# 200 次/日，而 ``geocoder/v1`` 与 ``direction/v1`` 是 6000 次/日
# （见 docs/数据来源策略.md）；配了多把 Key 时每一把各算一份。
# 额度用尽后接口一直报 121，但**调用方还是会一次次地试** —— 一次行程 12 个地名
# 就是 12 次无效请求：慢、日志脏，还会让人误以为"服务挂了"。
#
# 所以命中 121 之后就记一笔，本进程内不再用**这一把 Key** 打**这个接口**。
#
# **为什么只在进程内、且按自然日**：
# - 不落盘 —— 次日 0 点会重置，用户也可能临时提额；一个跨进程的"永黑名单"
#   比多试一次贵得多（错误恢复的成本远高于一次 HTTP）；
# - 两维分池 —— ``place`` 用尽**不影响** ``geocoder``（``/api/geocode`` 因此能
#   自动退到 6000/日 那条通道）；第 2 把的 ``geocoder`` 用尽**不影响**第 3 把
#   （这是多 Key 的全部意义）。合成一维就会把"还有额度的那一半"一起扔掉。

#: 哪些 status 表示"这个接口今天别再试了"。
#: **只收 121**：120 是"每秒频率超限"，歇一下就能继续，不该熔断一整天。
EXHAUSTED_STATUS: frozenset[int] = frozenset({121})

#: 最多认到第几把备用 Key（``TENCENT_MAP_KEY_2`` … ``_9``）。
#: 定成上限而不是"读到空就停"：中间漏填一个不该让后面的 Key 静默消失。
MAX_KEYS = 9

#: ``"<第几把>|<url>"`` -> 判定用尽的日期（``YYYY-MM-DD``）。**腾讯自己一张表**，
#: 与 ``_amap`` 的那张互不相干 —— 共用会把"腾讯额度用尽"变成"两家都不能用"。
_QUOTA_EXHAUSTED: dict[str, str] = {}


def _today() -> str:
    return date.today().isoformat()


def _extra_map_keys() -> list[str]:
    """备用 Key 的原文列表：``TENCENT_MAP_KEY_2`` … ``_9``，**按位次占位**。

    单独拆成一个函数是为了给测试留一个精确的关闸点：用例里把 ``get_map_key``
    换成假 Key 时，本机 ``.env`` 里真实存在的 ``_2`` / ``_3`` 仍会被读到 ——
    那就联网了。``tests/conftest.py`` 把它换成空表，与摘掉主 Key 是两件事。
    """
    return [get_env(f"TENCENT_MAP_KEY_{n}") for n in range(2, MAX_KEYS + 1)]


def get_map_keys() -> list[tuple[int, str]]:
    """读出**全部**腾讯 Key，按优先级排序：``[(1, key1), (2, key2), …]``。

    命名沿用 ``.env`` 的可读性：第一把是历史遗留的 ``TENCENT_MAP_KEY``（不带
    编号），其后是 ``TENCENT_MAP_KEY_2`` … ``TENCENT_MAP_KEY_9``。
    返回值里的**序号就是 ``.env`` 里的位次**（1 起），所以日志里看到 ``#3``
    就能直接去翻 ``TENCENT_MAP_KEY_3``；中间那把没填也不会让 `#3` 挪成 `#2`。

    三个刻意的细节：

    1. 主 Key 走 ``get_map_key()`` —— 那是**唯一**被测试普遍替换的入口，
       换掉它整条链就都换掉了（沿用旧写法，20 多处用例不用改）；
    2. **扫满 ``MAX_KEYS`` 而不是读到空就停** —— 中间空一个不该让后面填好的
       Key 静默失效，那种"明明配了却读不到"最难查；
    3. **同一把 Key 写两次只算一次** —— ``.env`` 里复制粘贴很容易重复，
       不去重的话"换下一把"会拿同一把 Key 重试，一次请求变两次无效请求，
       而且**不报错**。
    """
    raw: list[tuple[int, str]] = [(1, get_map_key())]
    raw += list(zip(range(2, MAX_KEYS + 1), _extra_map_keys()))

    keys: list[tuple[int, str]] = []
    seen: set[str] = set()
    for index, value in raw:
        key = (value or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        keys.append((index, key))
    return keys


def _slot(index: int, url: str) -> str:
    """熔断表里的复合键：``"2|https://…/geocoder/v1/"``。

    用**序号**而不是 Key 本身：``quota_snapshot()`` 会被体检脚本打印出来，
    把 Secret 写进日志或截图是最容易忽略的一次泄露。
    """
    return f"{index}|{url}"


def _is_exhausted_for(index: int, url: str) -> bool:
    """第 ``index`` 把 Key 的这个接口今天是否已判定用尽。"""
    return _quota.is_exhausted(_QUOTA_EXHAUSTED, _slot(index, url), _today())


def is_exhausted(url: str) -> bool:
    """这个接口是否**已经没有任何一把 Key 能用**了。

    门面 ``_geo`` 靠它决定"要不要整个跳过腾讯、直接换 provider"，所以这里问的
    必须是"全军覆没"而不是"某一把废了" —— 后者会让门面在第 2 把用尽时就放弃
    第 3 把。

    没配 Key 时返回 ``False``：那不是熔断，是没配置，两种情况的提示文案不同。
    """
    keys = get_map_keys()
    if not keys:
        return False
    return all(_is_exhausted_for(index, url) for index, _ in keys)


def _mark_exhausted(index: int, url: str) -> None:
    """记一笔"第 ``index`` 把 Key 的这个接口今天用尽了"。只该在真额度错误时调。"""
    _quota.mark_exhausted(_QUOTA_EXHAUSTED, _slot(index, url), _today())


def reset_quota_state() -> None:
    """清空腾讯侧的熔断状态（高德侧另有 ``_amap.reset_quota_state``）。

    进程内状态，清掉只影响"要不要再试一次"。测试用它保证用例之间不串状态
    （``tests/conftest.py`` 的 ``_disable_map_key`` 夹具会自动调）。
    """
    _quota.reset(_QUOTA_EXHAUSTED)


def quota_snapshot() -> dict[str, str]:
    """今天被判定用尽的槽位（``"第几把|url"`` -> 日期）。体检脚本与调试用。"""
    return _quota.snapshot(_QUOTA_EXHAUSTED, _today())



def get_map_key() -> str:
    """读**第一把**腾讯地图 Key（走工具层同一入口，自动加载 ``.env``）。

    它同时是"配置了没有"的判据（``_geo.has_any_key`` 那句 ``bool(...)``），
    也是 ``get_map_keys()`` 的第 1 项 —— 所以用例只要换掉这一个函数，
    整条链（包含发请求那一步）就都换成假 Key 了。
    """
    return get_env("TENCENT_MAP_KEY")


def get_js_key() -> str:
    """读**浏览器端**（腾讯地图 JS API GL 底图）用的 Key。

    腾讯的 Key 是"一个 Key 勾多个产品"：控制台里勾了 `WebServiceAPI` 才能走
    服务端接口，勾了 `JavaScript API GL` 才能当底图。所以正常情况下同一个值
    两边都能用 —— 这时 ``TENCENT_MAP_JS_KEY`` 留空即可（回落到第一把）。

    **但配了多把服务端 Key 之后，建议单独给底图一把。** 这个值会被
    ``/api/state`` 下发给浏览器，而服务端每一把都绑着 IP 白名单、带着
    ``WebServiceAPI`` 的额度 —— 把其中任何一把发到前端，等于把它的额度
    连同"谁能用"一起公开。专用于底图的那把只勾 `JavaScript API GL`、
    Referer 白名单填 ``*``，泄露了也调不动 WebService 接口。
    """
    return get_env("TENCENT_MAP_JS_KEY") or get_map_key()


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

    三件事都在这里，**上层（工具、前端接口）不需要知道**：

    1. 按 ``.env`` 里的顺序挑**第一把该接口今天还没用尽**的 Key；
    2. 撞上 121 就记一笔 ``(第几把|接口)``，**当场换下一把把这次请求补上** ——
       用户不该因为某一把 Key 到额度就丢掉一段路线；
    3. 全部 Key 都废了才认输。**第一次**把腾讯的 121 原文交回去（``check_status``
       里那段"先看已分配是不是 0"的排查文案就是这时候给的），此后直接返回
       "今日已熔断"，**一个请求都不再发**。

    **网络层错误不换 Key，直接返回**：连不上 / HTTP 4xx / 不是 JSON，换一把
    也是同一条网线，重试只会让错误更晚出现、还多花一次超时。

    顺序即优先级，没有轮询：总配额是各把之和，怎么分配都一样，而"按顺序挑第一
    把能用的"天然就是稳定的 —— 日志里看到 ``#1`` 就说明主 Key 还有额度。
    """
    keys = get_map_keys()
    if not keys:
        return None, "no TENCENT_MAP_KEY configured"

    #: 本次真试过、并撞了 121 的最后一份响应。全部试穿时交回它，
    #: 让上层走正常错误码路径（``TENCENT_STATUS_HINTS[121]`` 那段排查文案
    #: 比"今日已熔断"有用得多 —— 新 Key 九成是"配额没分配"，不是真用完）。
    last_quota_payload: dict[str, Any] | None = None

    for index, key in keys:
        if _is_exhausted_for(index, url):
            continue

        payload, error = get_json(
            session or build_session(), url, dict(params, key=key)
        )
        if error is not None:
            return payload, error

        status = as_int(payload.get("status")) if isinstance(payload, dict) else None
        if status in EXHAUSTED_STATUS:
            _mark_exhausted(index, url)
            last_quota_payload = payload
            continue

        return payload, None

    if last_quota_payload is not None:
        return last_quota_payload, None

    # 走到这里说明**发请求之前**所有 Key 就已经在熔断表里了。
    return None, _quota.exhausted_error(url)


#: 拼地址用的字段，顺序即书写顺序。``ad_info`` 里也有前三个，所以同一个
#: 函数两份输入都能吃。
_ADDRESS_KEYS = ("province", "city", "district", "street", "street_number")


def _geocode_address(component: Any) -> str:
    """把 ``address_components``（或 ``ad_info``）拼成一行给人看的地址。

    **腾讯正地理编码的响应里没有 ``address`` 字段**，只有拆开的
    ``{province, city, district, street, street_number}``；百度的
    ``/geocoding/v3`` 同样没有（只给一个 ``level`` 说"门牌号/道路"）。
    于是 ``map.py`` 里那句 ``result.get("address") or ""`` 从百度时代起
    就一直拿到空串，冒烟脚本打出过 ``宽窄巷子-7号楼（）`` —— 括号里本该
    是地址。拼在 provider 这一层，上层（工具、前端接口）两边都一样。

    直辖市要注意：``province`` 与 ``city`` 都是"北京市"，直接连着写会得到
    "北京市北京市朝阳区"，所以**只去掉紧邻的重复段**。
    """
    if not isinstance(component, dict):
        return ""
    parts: list[str] = []
    for key in _ADDRESS_KEYS:
        part = str(component.get(key) or "").strip()
        if part and (not parts or parts[-1] != part):
            parts.append(part)
    return "".join(parts)


def _normalize_geocode(payload: dict[str, Any]) -> dict[str, Any]:
    """补一个 ``address`` 字段，**其余原样保留**（不改形状、不动坐标）。

    只在缺的时候补：provider 真给了地址就不拿拼出来的替换它。所以这个函数
    对"已经带 address 的响应"是幂等的，测试里的假包（``{"title": …,
    "address": "青羊区"}``）也照旧走通。

    拼不出来（``address_components`` 与 ``ad_info`` 都没有可用字段）时留
    **空串而不是删键** —— 键在，``map.py`` 的 ``.get("address") or ""``
    与前端拿到的 JSON 形状就都不随响应细节漂移。
    """
    result = payload.get("result")
    if not isinstance(result, dict):
        return payload
    address = str(result.get("address") or "").strip()
    if not address:
        address = _geocode_address(result.get("address_components")) or _geocode_address(
            result.get("ad_info")
        )
    return {**payload, "result": {**result, "address": address}}


def geocode(
    address: str, session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """地址/地名 -> GCJ-02 坐标。

    成功时 ``payload["result"]`` 形如::

        {"title": "宽窄巷子-7号楼", "location": {"lat": 30.66, "lng": 104.05},
         "address": "四川省成都市青羊区宽窄巷子", "address_components": {...},
         "ad_info": {"adcode": "510105"}, "level": 10, "reliability": 3}

    注意 ``address`` **是我们拼的，不是腾讯给的** —— 见 ``_normalize_geocode``。
    腾讯原包只有拆开的 ``address_components``，直接把原包往上传的话
    ``map.py`` 里 ``result.get("address")`` 永远是空串。

    返回 ``(payload, error)``。**调用方必须再过一遍 ``check_status``** ——
    这个函数只管"拿到没拿到 JSON"，不管"业务上成不成功"（失败包原样透传，
    错误码才不会被归一化吃掉）。

    ``session`` 只为测试注入（离线用例塞假 Session 进来）。
    """
    payload, error = _call(GEOCODER_URL, {"address": address}, session)
    if error or payload is None:
        return payload, error
    if as_int(payload.get("status")) != 0:
        return payload, None
    return _normalize_geocode(payload), None


def reverse_geocode(
    lat: float, lng: float, session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """坐标 -> 行政区（**逆地址解析**），用来判断"这个点在哪座城市"。

    与正向共用 ``geocoder/v1``：传 ``address`` 是正查，传 ``location`` 是反查。
    归一成与 ``_baidu.reverse_geocode`` **同一个形状**，上层不用分 provider::

        {"status": 0, "result": {"city": "深圳市", "province": "广东省",
                                 "district": "南山区", "address": "..."}}

    ## 为什么在腾讯这边也要有一份

    2026-11-20 实测：百度那把服务端 AK **没有勾「逆地理编码」**，返回
    ``status=240``。而跨城规划的第一步就是"两端是哪两座城市"。腾讯这把
    Key 本来就在给公交几何用，反查是同一个 ``geocoder/v1``，零新增依赖。

    城市名**原样保留"市"后缀**（``深圳市``）—— 12306 的站名字典里写的是
    ``深圳``，剥后缀是调用方（``intercity.city_short``）的事。
    """
    payload, error = _call(
        GEOCODER_URL, {"location": f"{float(lat):.6f},{float(lng):.6f}"}, session
    )
    if error or payload is None:
        return payload, error
    if as_int(payload.get("status")) != 0:
        return payload, None

    result = payload.get("result") or {}
    component = result.get("address_component") or {}
    if not isinstance(component, dict):
        component = {}
    city = str(component.get("city") or "").strip()
    province = str(component.get("province") or "").strip()
    # 直辖市在部分响应里 city 为空，只有 province（与百度同一现象）
    if not city and province in _MUNICIPALITIES:
        city = province

    return {
        "status": 0,
        "result": {
            "city": city,
            "province": province,
            "district": str(component.get("district") or "").strip(),
            "address": str(result.get("address") or "").strip(),
        },
    }, None


#: 直辖市：``address_component.city`` 可能为空，此时 province 就是城市名。
_MUNICIPALITIES = frozenset({"北京市", "上海市", "天津市", "重庆市"})

IP_LOCATION_URL = f"{BASE}/location/v1/ip"


def _as_float(value: Any) -> float | None:
    """宽容转 float：腾讯的坐标偶尔是字符串，``isinstance(x, float)`` 会漏判。"""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def ip_location(ip: str = "", session: Any = None) -> dict[str, Any]:
    """IP -> 城市（含城市中心坐标，GCJ-02）。

    **为什么不传 ``ip`` 也能用**：腾讯按"请求来源 IP"定位，服务端不带 ``ip``
    参数时它看到的就是本机出口地址。本机开发（浏览器与服务同机）正是靠这一点
    才能定位到用户所在的城市 —— 传 ``127.0.0.1`` 只会得到"未知"。

    精度只有**城市级**（区县有时也不准）：它回答的是"你在哪个城市"，不是
    "你站在哪条街"。所以它只当地图落点的兜底，绝不能替代浏览器精确定位。

    返回 ``{"ok": True, "city", "province", "district", "lat", "lng", "adcode"}``
    或 ``{"ok": False, "reason", "error"}``。**不抛异常**：定位失败不该让页面挂掉。
    """
    params: dict[str, Any] = {}
    ip = str(ip or "").strip()
    if ip:
        params["ip"] = ip

    payload, error = _call(IP_LOCATION_URL, params, session)
    if error is not None:
        return {"ok": False, "reason": "network_error", "error": error}

    detail, hint = check_status(payload)
    if detail:
        return {"ok": False, "reason": "status", "error": detail, "hint": hint}

    result = payload.get("result") or {}
    if not isinstance(result, dict):
        return {"ok": False, "reason": "bad_payload", "error": "响应里没有 result"}

    location = result.get("location") or {}
    ad_info = result.get("ad_info") or {}
    if not isinstance(location, dict) or not isinstance(ad_info, dict):
        return {"ok": False, "reason": "bad_payload", "error": "location/ad_info 结构异常"}

    lat = _as_float(location.get("lat"))
    lng = _as_float(location.get("lng"))
    if lat is None or lng is None:
        return {"ok": False, "reason": "no_point", "error": "IP 定位没有返回坐标"}

    return {
        "ok": True,
        "ip": str(result.get("ip") or ip or ""),
        "city": str(ad_info.get("city") or "").strip(),
        "province": str(ad_info.get("province") or "").strip(),
        "district": str(ad_info.get("district") or "").strip(),
        "adcode": str(ad_info.get("adcode") or "").strip(),
        "lat": lat,
        "lng": lng,
    }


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

    for step_idx, step in enumerate(steps):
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
                # 稳定序号：同一份响应有两个投影（这个给模型、``_transit_legs``
                # 给地图），前端要按它把"第几步"对到"图上哪条腿"。用数组下标
                # 会在任一侧跳过坏 step 时错位，所以记的是**原始 steps 的位置**。
                "step": step_idx,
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
        walk: dict[str, Any] = {"kind": "walk", "step": step_idx}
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


#: 一条公交方案最多画多少段（步行 + 乘车）。跨城方案常有十几段，
#: 再多就是"换乘十几次"的怪方案 —— 画出来没人看得懂，还撑爆响应体。
MAX_TRANSIT_LEGS = 24

#: 一次公交请求最多留几套方案。腾讯的 ``routes`` 一般给 3 条（推荐 / 少换乘 /
#: 时间短），再往后多是"多绕几站"的变体。**它们都在同一个响应里**，多留几条
#: 不多烧一次配额 —— 这也正是"多条方案"能做得起的原因。
MAX_TRANSIT_OPTIONS = 3

#: 每条线路最多带多少个途经站。跨省高铁能有三十几站，全画出来地图就糊了；
#: 前端本来就只给中间站画小圆点，只需要"这条线经过哪些站"的轮廓。
MAX_LEG_STOPS = 40

#: 高铁车次号（``G382`` / ``D1026`` / ``C7012``）。只认 G/D/C 三个前缀：
#: ``K`` / ``T`` / ``Z`` 既可能是普速列车也可能是公交线路（深圳有 ``K578``），
#: 靠形状猜会把公交画成高铁 —— 那种情况交给 ``vehicle`` 字段判。
_HIGH_SPEED_NO = re.compile(r"^[GDC]\d{1,4}$")


def decode_polyline(raw: Any) -> list[dict[str, float]]:
    """腾讯的压缩坐标串 -> ``[{"lat","lng"}, ...]``。

    格式是 ``[lat0, lng0, dlat, dlng, dlat, dlng, ...]``：前两个是**绝对坐标**，
    之后每两个是相对**前一个点**的差分，单位 ``1e-6`` 度。实测（2026-11-19，
    深圳湾公园 -> 后海站）一条两点折线是 ``[22.509555, 113.959669, 7590, -19478]``，
    加出来正好是 ``22.517145 / 113.940191`` —— 与 ``geton`` 的坐标完全一致。

    先绝对、后差分是这里最容易写错的地方：把差分也当绝对坐标读**不会报错**，
    只会把整条线画到赤道附近。所以宁可返回空数组，也不逐个"猜"。
    """
    if not isinstance(raw, list) or len(raw) < 4:
        return []
    try:
        lat = float(raw[0])
        lng = float(raw[1])
    except (TypeError, ValueError):
        return []

    out: list[dict[str, float]] = [{"lat": round(lat, 6), "lng": round(lng, 6)}]
    for i in range(2, len(raw) - 1, 2):
        try:
            lat += float(raw[i]) / 1e6
            lng += float(raw[i + 1]) / 1e6
        except (TypeError, ValueError):
            break
        out.append({"lat": round(lat, 6), "lng": round(lng, 6)})
    return out


def _point(raw: Any) -> dict[str, float] | None:
    """``{"lat": .., "lng": ..}`` -> 干净的 float 点；不合法返回 ``None``。"""
    if not isinstance(raw, dict):
        return None
    try:
        lat = float(raw.get("lat"))
        lng = float(raw.get("lng"))
    except (TypeError, ValueError):
        return None
    if not (lat == lat and lng == lng):          # NaN 自比
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return None
    return {"lat": round(lat, 6), "lng": round(lng, 6)}


def _place(raw: Any) -> dict[str, Any] | None:
    """``geton`` / ``getoff`` -> ``{name, lat, lng}``（没坐标就返回 ``None``）。"""
    if not isinstance(raw, dict):
        return None
    point = _point(raw.get("location"))
    if point is None:
        return None
    return {"name": _stop_title(raw), **point}


def _vehicle_kind(line: dict[str, Any]) -> str:
    """这条线是地铁、高铁还是公交 —— 前端按它配色。

    不能只看 ``vehicle``：实测同一份响应里地铁是 ``SUBWAY``、跨城高铁是
    ``RAIL``（``title`` 写的是车次号 ``G382``），而市内公交**根本没有这个字段**。
    所以三级判断：``vehicle`` → 名字里的"地铁/轻轨/高铁" → 车次号形状。
    """
    vehicle = str(line.get("vehicle") or "").upper()
    title = _line_name(line)
    if "SUBWAY" in vehicle or "地铁" in title or "轻轨" in title:
        return "subway"
    if "RAIL" in vehicle or "TRAIN" in vehicle:
        return "rail"
    if any(word in title for word in ("高铁", "动车", "城际", "列车", "火车", "铁路")):
        return "rail"
    if _HIGH_SPEED_NO.match(title):
        return "rail"
    return "bus"


def _ride_leg(line: dict[str, Any]) -> dict[str, Any] | None:
    """一条线路（地铁/公交/高铁） -> 画线用的一段。"""
    points = decode_polyline(line.get("polyline"))
    stops: list[dict[str, Any]] = []
    raw_stops = line.get("stations")
    if isinstance(raw_stops, list):
        for raw in raw_stops[:MAX_LEG_STOPS]:
            point = _point((raw or {}).get("location") if isinstance(raw, dict) else None)
            if point is None:
                continue
            stops.append({"name": _stop_title(raw), **point})

    origin = _place(line.get("geton"))
    target = _place(line.get("getoff"))

    # 没有折线（部分公交只给站名）就退化成"上车站 -> 下车站"，前端那边
    # 直接连直线；**不留空段**，否则那一段会从地图上凭空消失。
    if len(points) < 2:
        if origin and target:
            points = [{"lat": origin["lat"], "lng": origin["lng"]},
                      {"lat": target["lat"], "lng": target["lng"]}]
        elif len(stops) >= 2:
            points = [{"lat": stops[0]["lat"], "lng": stops[0]["lng"]},
                      {"lat": stops[-1]["lat"], "lng": stops[-1]["lng"]}]

    leg: dict[str, Any] = {
        "kind": "ride",
        "vehicle": _vehicle_kind(line),
        "line": _line_name(line),
        "points": points,
        "stops": stops,
        "from_stop": origin,
        "to_stop": target,
    }
    station_count = as_int(line.get("station_count"))
    if station_count is not None:
        leg["station_count"] = station_count
    distance = as_int(line.get("distance"))
    if distance is not None:
        leg["distance_meters"] = distance
    minutes = _minutes(line.get("duration"))
    if minutes is not None:
        leg["duration_minutes"] = minutes
    return leg


def _walk_leg(step: dict[str, Any]) -> dict[str, Any] | None:
    """一段步行接驳。只有起终点的长距离步行也是合法的（接口就这么给）。"""
    points = decode_polyline(step.get("polyline"))
    if len(points) < 2:
        return None
    leg: dict[str, Any] = {"kind": "walk", "points": points}
    distance = as_int(step.get("distance"))
    if distance is not None:
        leg["distance_meters"] = distance
    minutes = _minutes(step.get("duration"))
    if minutes is not None:
        leg["duration_minutes"] = minutes
    return leg


def _transit_legs(route: Any) -> list[dict[str, Any]]:
    """``routes[].steps`` -> 逐段几何（步行段 + 乘车段，保持原有顺序）。

    与 ``parse_transit_steps`` 是**同一份响应的两种投影**，谁也不替代谁：

    - 那个给模型读（几号线、坐几站、多少分钟），不带坐标；
    - 这个给地图画（折线、站点、换乘点），不进模型上下文。

    合并成一个函数的后果是"要么模型上下文被坐标灌爆，要么地图没东西画"。
    """
    legs: list[dict[str, Any]] = []
    if not isinstance(route, dict):
        return legs

    for step_idx, step in enumerate(route.get("steps") or []):
        if not isinstance(step, dict):
            continue

        lines = step.get("lines")
        line = None
        if isinstance(lines, list):
            for candidate in lines:
                if isinstance(candidate, dict) and _line_name(candidate):
                    line = candidate
                    break

        leg = _ride_leg(line) if line is not None else _walk_leg(step)
        if leg is not None:
            # 与 ``parse_transit_steps`` 用的是同一个编号（原始 steps 下标）：
            # 前端"底栏第 3 步"和"图上第 3 条腿"必须指的是同一件事。
            leg["step"] = step_idx
            legs.append(leg)
        if len(legs) >= MAX_TRANSIT_LEGS:
            break
    return legs


def _normalize_route(payload: dict[str, Any], mode: str = "") -> dict[str, Any]:
    """公交时把 ``routes[].steps`` 收成 ``segments``；驾车/步行原样返回。

    **原样返回**是刻意的：驾车/步行没有换乘，凭空多一个空数组只会让契约变模糊
    （``parse_route_payload`` 是按"有 ``segments`` 就是公交"来判断的）。

    公交这边**只留必要字段**，不把整个 ``routes[]`` 透出去 —— 里面装着
    ``steps[].lines[].polyline``（压缩坐标串）和途经站坐标，进模型上下文就是
    几万 token 的噪音，而模型只念站名、不看坐标。

    ## 2026-12-07：折线改在 ``geometry`` 里带上，但**不进模型**

    以前折线只走 ``transit_path()``（前端现取），明细走这里 —— 同一个响应被拆
    成两半、各自冻在不同时刻，于是"卡片说 9 号线、地图画 13 号线"（实测见
    ``map.plan_route`` 的 ``geometry_key``）。现在把 ``_transit_legs()`` 的结果
    挂到每条 route 的 ``geometry`` 上，让上层能把它随产物落库。

    它**仍然进不了模型上下文**：``map.parse_route_payload`` 只挑
    ``distance`` / ``duration`` / ``segments``，不认这个字段。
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
        # 同一份 ``steps`` 的另一投影：给地图画的折线。**不塞进 segments** ——
        # 那条链是要进模型上下文的（见 docstring）。
        geometry = _transit_legs(raw)
        if geometry:
            entry["geometry"] = geometry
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


def route_path(
    mode: str, origin: str, destination: str, session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """一段路线的**折线几何**（只给前端画线，不进模型上下文）。

    返回 ``{"status": 0, "result": {"path": [{"lat","lng"}, ...]}}`` —— 与
    ``route()`` / ``transit_path()`` 同形（都有 ``status`` / ``result``），所以
    门面的 ``check_status`` / ``outcome_of`` / ``attempts`` 全都能照用。

    ## 与 ``route()`` 的分工

    ``route()`` 的返回值进模型上下文，一条路线的 ``steps`` 塞进去就是几万 token
    的纯噪音，而模型从不看坐标（它念的是"驾车 40 分钟"）。所以两条通路各自
    投影：那边**丢**坐标，这边**只**要坐标。

    ## 怎么取几何

    腾讯把整条线的点压成一个压缩串 ``routes[0].polyline``（首点绝对、其后差分），
    解码见 :func:`decode_polyline`。**不是**从 ``steps[].polyline`` 拼 —— 分段拼
    会在换乘/转向处出现重影，而顶层那条本来就是连续的一整条。

    骑行走 ``bicycling``（腾讯的叫法），与百度的 ``riding`` 是同义词。
    """
    url = PATH_URLS.get(mode)
    if url is None:
        return None, f"unsupported mode for path: {mode}"

    payload, error = _call(url, {"from": origin, "to": destination}, session)
    if error or payload is None:
        return payload, error
    if as_int(payload.get("status")) != 0:
        # 业务失败原样交出去：门面要靠原始 ``status`` 走错误分表与熔断。
        # 硬塞一个空 path 会把"算错了"伪装成"算出来但没路"。
        return payload, None

    routes = (payload.get("result") or {}).get("routes") or []
    route = routes[0] if isinstance(routes, list) and routes else {}
    route = route if isinstance(route, dict) else {}
    normalized = dict(payload)
    normalized["result"] = {
        "path": decode_polyline(route.get("polyline")),
        "distance": route.get("distance"),
        "duration": route.get("duration"),
    }
    return normalized, None


def transit_path(
    origin: str, destination: str, session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """公交方案的**逐段几何**（只给地图画线，不进模型上下文）。

    返回 ``{"status": 0, "result": {"legs": [...], "distance": .., "duration": ..}}``
    —— 与 ``route_path`` 同形（都有 ``status`` / ``result``），所以 ``check_status``
    / ``outcome_of`` / ``attempts`` 全都能照用。

    ## 为什么不给 ``route`` 加个参数

    ``route`` 的返回值要进模型上下文。一条公交方案带几百个坐标点，就是几千
    token 的纯噪音，而模型从不看坐标（它念的是"坐 2 号线到水湾"）。所以两条
    通路各自投影，互不掺和 —— 这与 ``_normalize_route`` 里"只留必要字段"是
    同一条口径，只是方向相反：那边**丢**坐标，这边**只**要坐标。

    正文里的 ``polyline`` 是压缩串（首点绝对、其后差分），解码见 ``decode_polyline``。
    """
    payload, error = _call(
        DIRECTION_URLS["transit"], {"from": origin, "to": destination}, session
    )
    if error or payload is None:
        return payload, error
    if as_int(payload.get("status")) != 0:
        # 业务失败原样交出去，理由同 ``route``：硬塞一个空 legs 会把
        # "算错了"伪装成"算出来但没路线"。
        return payload, None

    routes = (payload.get("result") or {}).get("routes") or []
    if not isinstance(routes, list):
        routes = []

    # 一次请求里腾讯就把几条方案都给了，所以"多方案"是白捡的 —— 但只留前
    # ``MAX_TRANSIT_OPTIONS`` 条：第六条开始是"多绕十站"的变体，画在地图上
    # 只是把三条线糊成一片。
    options: list[dict[str, Any]] = []
    for idx, route in enumerate(routes[:MAX_TRANSIT_OPTIONS]):
        if not isinstance(route, dict):
            continue
        options.append(
            {
                "variant": idx,
                "legs": _transit_legs(route),
                "distance": route.get("distance"),
                "duration": route.get("duration"),
            }
        )

    first = options[0] if options else {}
    normalized = dict(payload)
    normalized["result"] = {
        # 顶层三个字段 = **第一套方案**：老调用（前端 P3 之前、跨城模块）只认
        # 这一层，保留它们就等于零改动兼容。
        "legs": first.get("legs") or [],
        "distance": first.get("distance"),
        "duration": first.get("duration"),
        "options": options,
    }
    return normalized, None


def poi_search(
    keyword: str,
    boundary: str,
    page_size: int = 10,
    page_index: int = 1,
    session: Any = None,
    *,
    orderby: str = "",
) -> tuple[dict[str, Any] | None, str | None]:
    """地点检索（POI 搜索）。``boundary`` 形如 ``region(成都,0)``。

    返回 ``(payload, error)``，命中结果在 ``payload["data"]`` 里。

    周边检索用官方写法 ``boundary=nearby(lat,lng,radius[,auto_extend])``：
    ``lat,lng`` 纬度在前，``radius`` 单位米、取值 10~1000；``auto_extend=1``
    （不写时的默认值）在范围内结果不足时按 1 / 2 / 5 公里逐步扩大范围。
    ``orderby="_distance"`` 按距离由近到远排序（官方文档：
    https://lbs.qq.com/service/webService/webServiceGuide/search/webServiceSearch）。
    ``orderby`` 只在调用方显式传入时才写进请求，老的按城市检索请求形状不变。
    """
    params: dict[str, Any] = {
        "keyword": keyword,
        "boundary": boundary,
        "page_size": max(1, min(int(page_size), 20)),
        "page_index": max(1, int(page_index)),
    }
    if str(orderby or "").strip():
        params["orderby"] = str(orderby).strip()
    return _call(
        PLACE_URL,
        params,
        session,
    )
