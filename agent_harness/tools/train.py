"""``search_train`` 工具：查中国铁路 12306 的余票与票价。

对应需求扩展 FR-27（真实交通数据）。数据全部来自 **12306 官方站点**，免 Key。

## 这个工具解决什么问题

旅游助手的"往返大交通"过去只能靠 ``estimate_budget`` 的本地单价表粗估
（"北京往返按每人 1100 元"）。现在可以给出**真实车次、真实时刻、真实余票、
真实票价** —— 模型据此才能回答"坐高铁还是坐飞机""几点的车来得及"。

## 三个接口，两步走

| 步骤 | 接口 | 作用 |
|---|---|---|
| 0 | ``leftTicket/init`` | **必须先调**。它下发 ``JSESSIONID``，没有 Cookie 后面查不通 |
| 1 | ``resources/js/framework/station_name.js`` | 站名字典（约 3400 站）：中文站名 <-> 三字母电码 |
| 2 | ``leftTicket/query`` | 余票主查询：返回"竖线分隔串"数组 |
| 3 | ``leftTicket/queryTicketPrice`` | 真实票价（可选，每趟车一次请求） |

## 踩过的坑（都写进代码了）

1. **余票是"竖线分隔串"，不是对象。** 字段靠**下标**取，共 58 段。
   下标一旦错位，会把"一等座"读成"二等座"。本项目用真实响应交叉验证过：
   - ``G547`` 的 ``seat_types=9MOO``（商务/一等/二等）→ 下标 32/31/30 有值；
   - ``Z281`` 的 ``seat_types=1431``（硬座/软卧/硬卧）→ 下标 23/28/29 有值。
   两组数据互相印证，才敢定下 ``_SEAT_FIELDS``。

2. **失败时返回的是 HTML，不是 JSON。** 而且是**两种原因共用同一个错误页**
   （iOS 探测实测，"铁路客户服务中心　网络可能存在问题，请您重试一下！"）：
   - 日期超出售票期；② 短时间内请求过多被限流。
   所以本工具**先本地校验日期**（能不发的请求就不发），并对非 JSON 响应给出
   结构化错误 + 明确提示，而不是抛异常。

3. **HTML 响应没有 charset**，``requests`` 会按 ISO-8859-1 解码成乱码。
   必须自己用 ``response.content.decode("utf-8", "replace")`` 再判关键词。

4. **预售期是"今天 + 14 天"**（实测：10-14 查 10-28 成功、查 10-29 报错）。
   写成常量 ``MAX_ADVANCE_DAYS``，政策变了改一处。

5. **要主动限流**。连续快速请求会被拦。模块内做了最小间隔
   （``MIN_REQUEST_INTERVAL``），并且票价查询有次数上限。
   代价是多等零点几秒，换来的是"不会把用户查废"。
"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import date as _date
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

from agent_harness.registry import tool
from agent_harness.tools._http import TIMEOUT, build_session, clamp_int, err

__all__ = [
    "search_train",
    "search_transfer",
    "parse_transfer_plans",
    "resolve_station",
    "parse_tickets",
    "parse_station_cities",
    "load_station_index",
    "normalize_date",
    "parse_price_payload",
    "train_booking_url",
    "clear_station_cache",
    "BOOKING_URL_BASE",
    "MAX_ADVANCE_DAYS",
    "MAX_RESULTS",
    "SEAT_FIELDS",
]

_INIT_URL = "https://kyfw.12306.cn/otn/leftTicket/init"
_QUERY_URL = "https://kyfw.12306.cn/otn/leftTicket/query"
_PRICE_URL = "https://kyfw.12306.cn/otn/leftTicket/queryTicketPrice"
_STATION_URL = "https://kyfw.12306.cn/otn/resources/js/framework/station_name.js"

#: 12306 的**查询页**（不是下单页）。参数里预填出发/到达/日期，
#: 用户点开就是"那一天的这趟线路"，但**下单与支付都发生在官方页面上**。
#:
#: 这是本工具与"代购"的分界线（约束 C-5）：我们只给入口，
#: 不持有任何凭据、不发起任何订单。
BOOKING_URL_BASE = _INIT_URL


#: 请求头里的 Referer 必须带。12306 对没有来源页的请求会直接拒绝。
_HEADERS = {"Referer": _INIT_URL}

#: 预售期：实测「今天 + 14 天」可查，+15 天报错。政策调整时改这里。
MAX_ADVANCE_DAYS = 14

DEFAULT_MAX_RESULTS = 8
MAX_RESULTS = 20

#: 票价查询是"每趟车一次请求"，必须限量，否则又慢又容易被限流。
DEFAULT_PRICE_LIMIT = 6
MAX_PRICE_LIMIT = 10

#: 两次请求之间的最小间隔（秒）。12306 连续快打会返回错误页。
MIN_REQUEST_INTERVAL = 0.4

#: 余票串里"席别 -> 下标"的映射。
#:
#: 这些下标是**逐字段验证**过的，不是抄来的：
#:   - ``seat_types='9MOO'``（G547，商务/一等/二等）→ 32/31/30 有值；
#:   - ``seat_types='1431'``（Z281，硬座/软卧/硬卧）→ 23/28/29 有值；
#:   - ``seat_types='JOIO'``（D17 动卧）→ 23/28/26/30 有值（动卧复用软卧/硬卧槽位）。
#: 无法用响应交叉验证的 21/24/25 三条按 12306 公开字段规格补齐，已单独标注。
SEAT_FIELDS: tuple[tuple[int, str], ...] = (
    (21, "高级软卧"),  # 按公开字段规格，未在本次实测样本中出现
    (23, "软卧"),  # 动卧车次此位为「一等卧」
    (24, "软座"),  # 按公开字段规格，未在本次实测样本中出现
    (25, "特等座"),  # 按公开字段规格，未在本次实测样本中出现
    (26, "无座"),
    (28, "硬卧"),  # 动卧车次此位为「二等卧」
    (29, "硬座"),
    (30, "二等座"),
    (31, "一等座"),
    (32, "商务座"),
)

#: 票价接口返回的席别代码 -> 中文名。
#: 本次实测中**直接出现过**的：9 / M / O / 1 / 3 / 4 / WZ / MIN（见模块文档）。
#: 其余按 12306 公开席别代码表补齐，遇到不认识的代码时工具会原样回传代码本身，
#: 不会瞎猜名字。
SEAT_CODE_NAMES: dict[str, str] = {
    "9": "商务座",
    "P": "特等座",
    "M": "一等座",
    "O": "二等座",
    "S": "商务座",
    "D": "优选一等座",
    "F": "动卧",
    "1": "硬座",
    "2": "软座",
    "3": "硬卧",
    "4": "软卧",
    "6": "高级软卧",
    "I": "一等卧",
    "J": "二等卧",
    "WZ": "无座",
    "MIN": "最低价",
}

#: 非 JSON 响应里出现这些词，说明是 12306 的错误页而不是真实数据。
_ERROR_PAGE_MARKERS = ("网络可能存在问题", "铁路客户服务中心", "铁路12306")

# --------------------------------------------------------------------------- #
# 站名字典（进程内缓存）
# --------------------------------------------------------------------------- #

_station_lock = threading.Lock()
#: ``{"by_name": {中文名: 电码}, "by_code": {电码: 中文名}, "names": [...]}``
_station_index: dict[str, Any] | None = None


def clear_station_cache() -> None:
    """清空站名字典缓存。**测试用** —— 缓存跨用例会串状态。"""
    global _station_index
    with _station_lock:
        _station_index = None


def _parse_station_js(text: str) -> tuple[dict[str, str], dict[str, str]]:
    """解析 ``station_name.js``，返回 ``(站名->电码, 电码->站名)``。

    原始格式（``@`` 分隔每条，``|`` 分隔字段）::

        @bjb|北京北|VAP|beijingbei|bjb|0|0357|北京|||

    字段下标：1 = 站名，2 = 三字母电码，7 = 所属城市名。

    用 ``re.findall`` 一次抽干，比 ``split("@")`` 再 ``split("|")`` 稳 ——
    首段没有 ``@`` 前缀，切分会错位。
    """
    by_name: dict[str, str] = {}
    by_code: dict[str, str] = {}
    for match in re.finditer(r"@[a-z]+\|([^|]+)\|([A-Z]{3})\|", text or ""):
        name, code = match.group(1).strip(), match.group(2).strip()
        if not name or not code:
            continue
        by_name.setdefault(name, code)
        by_code.setdefault(code, name)
    return by_name, by_code


#: 站名里可能出现的后缀 —— 用于把用户写的"北京站"归到"北京"。
_CITY_SUFFIXES = ("站", "市", "火车站")


def parse_station_cities(text: str) -> dict[str, list[str]]:
    """解析出 ``城市 -> [站名...]``（12306 字典第 7 字段就是所属城市）。

    为什么需要：``search_train("深圳", ...)`` 会报"车站不明确"（深圳北/深圳/深圳东
    /福田 都算深圳），而跨城规划必须先把"城市"落到"具体车站"。有了这张表，
    候选站就能按"离起点多远"排序，而不是让模型猜一个。

    字段数不足 8 的段落直接跳过 —— 首段没有 ``@`` 前缀，``split("|")`` 只有 1 段。
    """
    by_city: dict[str, list[str]] = {}
    for chunk in (text or "").split("@"):
        parts = chunk.split("|")
        if len(parts) < 8:
            continue
        name = parts[1].strip()
        city = parts[7].strip()
        if not name or not city:
            continue
        bucket = by_city.setdefault(city, [])
        if name not in bucket:
            bucket.append(name)
    return by_city


def _load_stations(session: Any) -> tuple[dict[str, str], dict[str, str], str | None]:
    """取站名字典（带进程内缓存），返回 ``(by_name, by_code, error)``。"""
    index, error = load_station_index(session)
    if error:
        return {}, {}, error
    assert index is not None
    return index["by_name"], index["by_code"], None


def load_station_index(session: Any) -> tuple[dict[str, Any] | None, str | None]:
    """取完整的站名字典索引：``{by_name, by_code, by_city, names}``。

    ``by_city`` 是跨城规划要用的那一份（见 :func:`parse_station_cities`）：
    "从深圳去北京"要先知道深圳有哪些站，才能挑一个离出发点近的。
    缓存仍是进程级 —— 这份字典 3400 站、约 200 KB，每次重建都是浪费。
    """
    global _station_index
    with _station_lock:
        if _station_index is not None:
            return _station_index, None

    text, request_error = _get_text(session, _STATION_URL)
    if request_error:
        return None, f"station dictionary unavailable ({request_error})"

    by_name, by_code = _parse_station_js(text)
    if not by_name:
        return None, "station dictionary parsed to zero entries"

    index = {
        "by_name": by_name,
        "by_code": by_code,
        "by_city": parse_station_cities(text),
    }
    with _station_lock:
        _station_index = index
    return index, None


#: 站名归一化时剥掉的后缀（"杭州东站" / "杭州市" 都要能命中）
_STATION_SUFFIXES = ("站", "市", "火车站")


def resolve_station(
    text: str, by_name: dict[str, str], by_code: dict[str, str]
) -> tuple[str, str]:
    """把用户写的站名/电码解析成 ``(电码, 标准站名)``。

    命中顺序：电码 -> 完全同名 -> 剥后缀后同名 -> 唯一子串匹配。
    全都失败则抛 ``ValueError``，消息里带候选站名 —— 让模型能自己纠正
    （对应能力 A-11：错误要可见、可自救）。
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("\u7ad9\u540d\u4e3a\u7a7a")

    upper = raw.upper()
    if upper in by_code:
        return upper, by_code[upper]

    if raw in by_name:
        return by_name[raw], raw

    for suffix in _STATION_SUFFIXES:
        if raw.endswith(suffix):
            trimmed = raw[: -len(suffix)].strip()
            if trimmed in by_name:
                return by_name[trimmed], trimmed

    # 唯一子串匹配：用户写"杭州"而字典里只有"杭州东"时，能救回来。
    # 但若匹配到多个（"北京" -> 北京北/北京东/北京丰台…），必须报错让人选，
    # 静默挑一个会让用户坐到别的车站去。
    candidates = sorted(name for name in by_name if raw in name)
    if len(candidates) == 1:
        return by_name[candidates[0]], candidates[0]
    if not candidates:
        raise ValueError(f"\u672a\u77e5\u8f66\u7ad9\uff1a{raw}")
    raise ValueError(
        f"\u8f66\u7ad9\u4e0d\u660e\u786e\uff1a{raw}\uff08\u53ef\u80fd\u662f\uff1a"
        f"{'\u3001'.join(candidates[:6])}\uff09"
    )


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

_last_call_at = 0.0


def _throttle() -> None:
    """保证两次 12306 请求之间有最小间隔。

    连续快打会被 12306 拦（返回错误页），所以宁可整体慢一点。
    """
    global _last_call_at
    if MIN_REQUEST_INTERVAL <= 0:
        return
    wait = MIN_REQUEST_INTERVAL - (time.monotonic() - _last_call_at)
    if wait > 0:
        time.sleep(wait)
    _last_call_at = time.monotonic()


def _get_text(
    session: Any, url: str, params: dict[str, Any] | None = None
) -> tuple[str | None, str | None]:
    """发 GET 并返回 ``(文本, 错误)`` —— **不抛异常**。

    显式用 ``response.content`` 解码：12306 的错误页不带 charset，
    ``response.text`` 会按 ISO-8859-1 解成乱码，导致关键词判不出来。
    """
    _throttle()
    try:
        response = session.get(url, params=params, timeout=TIMEOUT, headers=_HEADERS)
    except Exception as exc:  # noqa: BLE001 —— 连接层异常统一归一
        return None, f"{type(exc).__name__}: {exc}"[:200]

    content = getattr(response, "content", None)
    if isinstance(content, (bytes, bytearray)):
        text = bytes(content).decode("utf-8", "replace")
    else:
        text = getattr(response, "text", "") or ""
    text = text.lstrip("\ufeff").strip()

    status = getattr(response, "status_code", 200)
    if status >= 400:
        return None, f"HTTP {status}"
    return text, None


def _looks_like_error_page(text: str) -> bool:
    """判断响应是不是 12306 的错误页（非 JSON）。"""
    head = (text or "")[:400]
    if head.startswith("{") or head.startswith("["):
        return False
    return any(marker in text for marker in _ERROR_PAGE_MARKERS) or head.startswith("<")


# --------------------------------------------------------------------------- #
# 日期
# --------------------------------------------------------------------------- #

_RELATIVE_DAYS = {
    "today": 0, "今天": 0, "今日": 0,
    "tomorrow": 1, "明天": 1, "明日": 1,
    "后天": 2, "後天": 2,
}


def normalize_date(text: Any, today: _date | None = None) -> str:
    """把各种日期写法归一成 ``YYYY-MM-DD``。

    支持 ``2026-10-20`` / ``2026/10/20`` / ``20261020`` / ``2026年10月20日``
    以及 ``今天`` / ``明天`` / ``后天``（英文 today / tomorrow 同义）。

    ``today`` 只用于测试注入 —— 不传就取系统当天。
    解析不了抛 ``ValueError``。
    """
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("\u65e5\u671f\u4e3a\u7a7a")

    base = today or datetime.now().date()

    key = raw.lower().replace(" ", "")
    if key in _RELATIVE_DAYS:
        return (base + timedelta(days=_RELATIVE_DAYS[key])).isoformat()

    # "10月20日" 这种缺年份的，按今年补
    match = re.fullmatch(r"(\d{1,2})\u6708(\d{1,2})\u65e5?", raw)
    if match:
        month, day = int(match.group(1)), int(match.group(2))
        raw = f"{base.year:04d}-{month:02d}-{day:02d}"

    for pattern in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d", "%Y\u5e74%m\u6708%d\u65e5"):
        try:
            return datetime.strptime(raw, pattern).date().isoformat()
        except ValueError:
            continue

    raise ValueError(f"\u65e5\u671f\u65e0\u6cd5\u8bc6\u522b\uff1a{text!r}")


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #


def parse_inline_prices(yp_info_new: str) -> dict[str, str]:
    """解析余票行第 39 列 ``yp_info_new`` 里自带的票价。

    12306 的余票查询响应里，每趟车已经带了票价串（实测 2026-12-30 仍有效）::

        G270 二等座 775、一等座 1239、商务座 2492
        "9249200011M123900021O077500021O077503000"

    每 10 个字符一段：第 1 位是席别代码，第 2~6 位是价格×10（分位），
    第 7 位是标记（``3`` 表示无座，与同段其他席别同价）。官方网站前端
    也是按这个规则解码（``bJ`` 函数），比另外调 ``queryTicketPrice`` 更稳 ——
    该接口 2026-12-30 实测对任何车次都只回 ``{"status":true,"data":{}}``。

    返回值与 ``parse_price_payload`` 同口径：``{席别名: "￥775.0"}``。
    """
    result: dict[str, str] = {}
    text = yp_info_new or ""
    for start in range(0, len(text) - len(text) % 10, 10):
        chunk = text[start : start + 10]
        code = chunk[0]
        digits = chunk[1:6]
        if not digits.isdigit():
            continue
        price = int(digits) / 10.0
        if price <= 0:
            continue
        flag = chunk[6] if len(chunk) > 6 else ""
        if flag == "3":
            code = "W"  # 无座，价格与同段二等座/硬座相同
        name = SEAT_CODE_NAMES.get(code) or (
            "无座" if code == "W" else f"席别代码{code}"
        )
        if name in result:
            continue
        result[name] = f"\uffe5{price:.1f}"
    return result


def parse_price_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """把票价接口的 ``data`` 解析成 ``{席别名: "￥123.0"}``。

    两个要点：

    - 只认**以货币符号开头的值**。同一席别可能同时出现 ``"9": "19950"``（原始值）
      和 ``"A9": "[-]1995.0"``（带符号的价），只取后者才不会被 "19950" 骗到。
    - 键可能带 ``A`` 前缀（``A9`` / ``A3``），含义与不带前缀的相同，统一剥掉。

    **返回前会把半角货币符号（U+00A5）归一成全角（U+FFE5）**，原因见函数内的注释。
    """
    result: dict[str, Any] = {}
    for key, value in (payload or {}).items():
        if not isinstance(value, str) or not value.startswith("\u00a5"):
            continue
        code = key[1:] if len(key) > 1 and key.startswith("A") else key
        name = SEAT_CODE_NAMES.get(code)
        # 12306 用的是**半角**货币符号（U+00A5），而中文 Windows 的 cmd 是 cp936
        # 编码、这个字符**编不出来** —— 原样返回会在控制台变成 "?553.0"。
        # 归一成全角符号（U+FFE5，cp936 里有它）既不动金额，又能正确显示。
        result[name or f"\u5e2d\u522b\u4ee3\u7801{code}"] = value.replace(
            "\u00a5", "\uffe5"
        )
    return result


def parse_tickets(
    result_rows: list[str], station_map: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    """把"竖线分隔串"列表解析成结构化车次列表。

    ``station_map`` 是响应里的 ``data.map``（电码 -> 站名），用来把
    ``VNP`` / ``AOH`` 还原成中文站名。
    """
    station_map = station_map or {}
    trains: list[dict[str, Any]] = []

    for raw in result_rows or []:
        if not isinstance(raw, str):
            continue
        fields = raw.split("|")
        if len(fields) < 36:
            continue

        seats: dict[str, str] = {}
        for index, name in SEAT_FIELDS:
            if index >= len(fields):
                continue
            value = (fields[index] or "").strip()
            # 空串 = 该车次没有这种席别，不入表；"无"/"有"/数字 都是有意义的
            if value:
                seats[name] = value

        from_code = fields[6].strip()
        to_code = fields[7].strip()
        trains.append(
            {
                "train_no": fields[3].strip(),
                "from_station": station_map.get(from_code, from_code),
                "to_station": station_map.get(to_code, to_code),
                "start_station": station_map.get(fields[4].strip(), fields[4].strip()),
                "end_station": station_map.get(fields[5].strip(), fields[5].strip()),
                "depart_time": fields[8].strip(),
                "arrive_time": fields[9].strip(),
                "duration": fields[10].strip(),
                "bookable_online": fields[11].strip().upper() == "Y",
                "date": _format_compact_date(fields[13].strip()),
                "seats": seats,
                # 后面拉票价时要用，先存着；对外输出时删掉
                "_internal": {
                    "train_no": fields[2].strip(),
                    "from_station_no": fields[16].strip(),
                    "to_station_no": fields[17].strip(),
                    "seat_types": fields[35].strip(),
                    # 余票查询响应第 39 列 yp_info_new 自带票价，能解析出来就先用它
                    "prices": parse_inline_prices(
                        fields[39].strip() if len(fields) > 39 else ""
                    ),
                },
            }
        )
    return trains


def _format_compact_date(text: str) -> str:
    """``20261020`` -> ``2026-10-20``；认不出来就原样返回。"""
    if re.fullmatch(r"\d{8}", text or ""):
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text


# --------------------------------------------------------------------------- #
# 官方跳转链接（FR-31）
# --------------------------------------------------------------------------- #

#: 随 ``booking_url`` 一起返回的说明。**必须带上"不售票"这句**（约束 C-5），
#: 而且要说明"链接是查询页、不是订单页" —— 否则用户会以为点开就锁定了座位。
BOOKING_NOTE = (
    "跳转至 12306 官方查询页，已预填出发站、到达站与乘车日期。"
    "车次、余票与票价一律以官方页面显示为准（官方页面参数偶尔调整，"
    "若未自动带出请手动选择）。本工具仅提供查询与快捷入口，"
    "不售票、不代购、不支付任何费用。"
)


def train_booking_url(
    from_name: str, from_code: str, to_name: str, to_code: str, date_text: str
) -> str:
    """拼 12306 官方查询页的跳转链接。

    参数口径来自官方查询页的实际用法（实测可打开）::

        leftTicket/init?linktypeid=dc&fs=<站名>,<电码>&ts=<站名>,<电码>&date=YYYY-MM-DD&flag=N,N,Y

    ``fs`` / ``ts`` 里的**逗号必须保持字面量**（官方页面按第一个逗号切分站名与电码），
    所以这里用 ``quote_via=quote, safe=","`` 而不是默认的 ``quote_plus``：
    默认写法会把逗号转成 ``%2C``，也可能把空格变成 ``+``。
    """
    query = urlencode(
        {
            "linktypeid": "dc",
            "fs": f"{from_name},{from_code}",
            "ts": f"{to_name},{to_code}",
            "date": date_text,
            "flag": "N,N,Y",
        },
        quote_via=quote,
        safe=",",
    )
    return f"{BOOKING_URL_BASE}?{query}"


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #


def _query_prices(
    session: Any, train: dict[str, Any], date_text: str, limit: int
) -> dict[str, Any] | None:
    """查一趟车的真实票价。失败返回 ``None``（票价拿不到不该毁掉整个结果）。

    这条坑很隐蔽，所以专门加了一条用例锁死：``train_date`` **必须传带横线的
    ``YYYY-MM-DD``**。实测同一个接口，
    传 ``20261020`` 会返回 HTML 错误页，传 ``2026-10-20`` 才返回 JSON ——
    这个差异没有任何文档写明，只能靠对比实测发现。
    """
    internal = train.get("_internal") or {}
    text, request_error = _get_text(
        session,
        _PRICE_URL,
        {
            "train_no": internal.get("train_no", ""),
            "from_station_no": internal.get("from_station_no", ""),
            "to_station_no": internal.get("to_station_no", ""),
            "seat_types": internal.get("seat_types", ""),
            "train_date": date_text,
        },
    )
    if request_error:
        return None
    try:
        payload = json.loads(text or "")
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    prices = parse_price_payload(payload.get("data") or {})
    return prices or None


@tool(
    name="search_train",
    description=(
        "Query real China Railway (12306) train schedules for a route and date: "
        "departure/arrival time, duration, seat availability and real ticket prices. "
        "Always use this instead of guessing train times or fares. "
        "Station names can be Chinese ('北京', '杭州东') or 3-letter 12306 codes ('BJP'). "
        "Set with_price=true when the user asks about cost or budget. "
        "The result includes a `booking_url` with the route and date pre-filled plus a "
        "`booking_note` -- ALWAYS include this link whenever you mention any train code "
        "from the result (not only when the user says they want to buy), and pass the "
        "'this tool does not sell tickets' disclaimer on."
    ),
    parameters={
        "type": "object",
        "properties": {
            "from_station": {
                "type": "string",
                "description": "departure station or city, e.g. '北京' or 'BJP'",
            },
            "to_station": {
                "type": "string",
                "description": "arrival station or city, e.g. '上海' or 'SHH'",
            },
            "date": {
                "type": "string",
                "description": (
                    "travel date, YYYY-MM-DD (also accepts 20261020, "
                    "'今天' / '明天' / '后天'). Must be within the booking window."
                ),
            },
            "max_results": {
                "type": "integer",
                "description": "how many trains to return after filtering",
                "default": DEFAULT_MAX_RESULTS,
                "minimum": 1,
                "maximum": MAX_RESULTS,
            },
            "with_price": {
                "type": "boolean",
                "description": (
                    "also fetch real ticket prices (a few extra requests, slightly slower)"
                ),
                "default": False,
            },
            "earliest_depart": {
                "type": "string",
                "description": "optional HH:MM; drop trains departing before this time",
            },
        },
        "required": ["from_station", "to_station", "date"],
    },
)
def search_train(
    from_station: str,
    to_station: str,
    date: str,
    max_results: int = DEFAULT_MAX_RESULTS,
    with_price: bool = False,
    earliest_depart: str = "",
) -> str:
    """查 12306 指定线路某天的余票（JSON 文本），可选带真实票价。"""
    if not isinstance(from_station, str) or not from_station.strip():
        return err("TrainError: empty from_station")
    if not isinstance(to_station, str) or not to_station.strip():
        return err("TrainError: empty to_station")

    # ---- 日期先本地校验：能不发的请求就不发（也少一次被限流的机会）----
    try:
        date_text = normalize_date(date)
    except ValueError as exc:
        return err(f"TrainError: {exc}", hint="Use YYYY-MM-DD, e.g. 2026-10-20.")

    today = datetime.now().date()
    travel = datetime.strptime(date_text, "%Y-%m-%d").date()
    delta = (travel - today).days
    if delta < 0:
        return err(
            "TrainError: date is in the past",
            date=date_text,
            today=today.isoformat(),
            hint="Ticket availability only exists for today or later.",
        )
    if delta > MAX_ADVANCE_DAYS:
        return err(
            "TrainError: outside the booking window",
            date=date_text,
            today=today.isoformat(),
            max_advance_days=MAX_ADVANCE_DAYS,
            hint=(
                f"12306 sells tickets at most today + {MAX_ADVANCE_DAYS} days. "
                f"The latest bookable date is "
                f"{(today + timedelta(days=MAX_ADVANCE_DAYS)).isoformat()}. "
                "Tell the user the date is not on sale yet."
            ),
        )

    limit = clamp_int(max_results, 1, MAX_RESULTS, DEFAULT_MAX_RESULTS)

    session = build_session()
    session.headers.update(_HEADERS)

    # ---- 站名字典（进程内缓存，通常只有第一次要请求）----
    by_name, by_code, station_error = _load_stations(session)
    if station_error:
        return err(
            f"TrainError: {station_error}",
            hint="The 12306 station list could not be downloaded; retry later.",
        )

    try:
        from_code, from_name = resolve_station(from_station, by_name, by_code)
        to_code, to_name = resolve_station(to_station, by_name, by_code)
    except ValueError as exc:
        return err(
            f"TrainError: {exc}",
            hint=(
                "Station names must match 12306 (e.g. '北京', '上海虹桥', '杭州东'). "
                "Try the city name without a district suffix."
            ),
        )

    if from_code == to_code:
        return err(
            "TrainError: departure and arrival are the same station",
            **{"from": from_name, "to": to_name},
        )

    # ---- 拿 Cookie：没有 JSESSIONID，余票接口查不通 ----
    _, init_error = _get_text(session, _INIT_URL)
    if init_error:
        return err(
            f"TrainError: could not start a 12306 session ({init_error})",
            hint="The 12306 site is unreachable; retry later or use `search` instead.",
        )

    # ---- 余票主查询 ----
    text, request_error = _get_text(
        session,
        _QUERY_URL,
        {
            "leftTicketDTO.train_date": date_text,
            "leftTicketDTO.from_station": from_code,
            "leftTicketDTO.to_station": to_code,
            "purpose_codes": "ADULT",
        },
    )
    if request_error:
        return err(
            f"TrainError: availability query failed ({request_error})",
            hint="The 12306 service is unreachable right now; retry later.",
        )

    if _looks_like_error_page(text or ""):
        return err(
            "TrainError: 12306 refused the query",
            date=date_text,
            hint=(
                "12306 answered with an error page instead of data. This happens when the "
                "date is outside the sale window or when requests come too fast. "
                "Wait a few seconds and retry, or pick another date."
            ),
        )

    try:
        payload = json.loads(text or "")
    except (ValueError, TypeError):
        return err(
            "TrainError: 12306 returned a non-JSON body",
            date=date_text,
            hint="Retry in a few seconds; if it keeps failing, tell the user availability is unavailable.",
        )

    data = payload.get("data") or {}
    if not payload.get("httpstatus") == 200 or not isinstance(data, dict):
        return err(
            "TrainError: unexpected 12306 payload",
            httpstatus=payload.get("httpstatus"),
            messages=str(payload.get("messages"))[:120],
        )

    trains = parse_tickets(data.get("result") or [], data.get("map") or {})

    # ---- 可选的出发时间过滤（模型常问"有没有早上的车"）----
    cutoff = _normalize_hhmm(earliest_depart)
    filtered_out = 0
    if cutoff:
        kept = [t for t in trains if t["depart_time"] >= cutoff]
        filtered_out = len(trains) - len(kept)
        trains = kept

    trains = trains[:limit]

    # ---- 可选的真实票价 ----
    # 优先用余票行里自带的 yp_info_new 票价（免费、每趟车都有）；
    # 只有没带的才去调 queryTicketPrice（该接口现在常返回空 data，只作兜底）。
    priced = 0
    if with_price and trains:
        price_limit = min(len(trains), DEFAULT_PRICE_LIMIT)
        for index, train in enumerate(trains):
            inline = (train.get("_internal") or {}).get("prices") or {}
            prices = inline or None
            if not prices and index < price_limit:
                prices = _query_prices(session, train, date_text, price_limit)
            if prices:
                train["prices"] = prices
                priced += 1

    # ``_internal`` 是内部字段，不该进模型的上下文
    for train in trains:
        train.pop("_internal", None)

    # 无论查没查到车次，都给一个"去官方页面自己看一眼"的入口 ——
    # 本工具只截至查询为止，买票这一步在官方站点完成（C-5）。
    booking_url = train_booking_url(from_name, from_code, to_name, to_code, date_text)

    if not trains:
        return json.dumps(
            {
                "from": from_name,
                "to": to_name,
                "date": date_text,
                "count": 0,
                "trains": [],
                "note": (
                    "No direct train was found for this route and date. "
                    "Tell the user there is no direct service and offer to look for a "
                    "transfer city, or check another date."
                ),
                "booking_url": booking_url,
                "booking_note": BOOKING_NOTE,
                "source": "12306.cn",
            },
            ensure_ascii=False,
        )

    payload_out: dict[str, Any] = {
        "from": from_name,
        "to": to_name,
        "date": date_text,
        "count": len(trains),
        "trains": trains,
        "booking_url": booking_url,
        "booking_note": BOOKING_NOTE,
        "source": "12306.cn",
        "note": (
            "Seat values are 12306 availability: a number = tickets left, "
            "'有' = available, '无' = none left. "
            "Prices, when present, are the adult second-class/hard-seat fares "
            "actually quoted by 12306."
        ),
    }
    if filtered_out:
        payload_out["filtered_out_by_depart_time"] = filtered_out
    if with_price:
        payload_out["prices_fetched"] = priced
        if priced == 0:
            payload_out["price_note"] = (
                "12306 did not return fares for these trains this time. "
                "Tell the user the fare is not available right now and they can "
                "check it on the 12306 page; do not guess a price."
            )
        elif priced < len(trains):
            payload_out["price_note"] = (
                f"Fares are available for {priced} of {len(trains)} trains; "
                "the others only show seat availability."
            )
    else:
        payload_out["price_hint"] = (
            "Call again with with_price=true to get real ticket prices for this route."
        )

    return json.dumps(payload_out, ensure_ascii=False)


# --------------------------------------------------------------------------- #
# 中转换乘（官方 lcquery/queryG）
# --------------------------------------------------------------------------- #

#: 12306「中转换乘」查询。**免登录、不需要 cookie**（与余票接口不同），
#: 参数名是 ``from_station_telecode`` / ``to_station_telecode``（不是余票接口的
#: ``leftTicketDTO.*``）—— 传错会得到 ``{"status": false, "errorMsg": "系统忙…”}``。
#: 2026-12-29 实测：深圳北→茂名 一次返回 10 条方案，含同站换乘（``same_station=0``）
#: 与同城异站（``same_station=1``，如 广州南-广州）。
_TRANSFER_URL = "https://kyfw.12306.cn/lcquery/queryG"

#: 中转方案里每一段腿的余票字段 -> 席别名（与 ``SEAT_FIELDS`` 同一套中文名）。
_TRANSFER_SEAT_FIELDS: tuple[tuple[str, str], ...] = (
    ("swz_num", "商务座"),
    ("tz_num", "特等座"),
    ("zy_num", "一等座"),
    ("ze_num", "二等座"),
    ("wz_num", "无座"),
    ("gr_num", "高级软卧"),
    ("rw_num", "软卧"),
    ("yw_num", "硬卧"),
    ("rz_num", "软座"),
    ("yz_num", "硬座"),
)


def _int_or_none(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _transfer_seats(row: dict[str, Any]) -> dict[str, str]:
    """把一行中转腿的 ``*_num`` 字段收成 ``{席别: 余票}``；``--`` 表示无此席别。"""
    seats: dict[str, str] = {}
    for key, label in _TRANSFER_SEAT_FIELDS:
        value = str(row.get(key) or "").strip()
        if value and value != "--":
            seats[label] = value
    return seats


def parse_transfer_plans(middle_list: Any) -> list[dict[str, Any]]:
    """把 12306 中转响应的 ``middleList`` 解析成结构化方案列表（纯函数、可离线测）。

    每条方案：``{hub, same_station, same_train, wait_minutes, total_minutes,
    depart, arrive, legs:[{code, train_no, from_station, to_station, from_code,
    to_code, depart, arrive, duration, date, seats}]}``。
    ``same_station`` 在 12306 里是字符串 ``"0"``（同站）/``"1"``（同城异站）。
    """
    plans: list[dict[str, Any]] = []
    if not isinstance(middle_list, list):
        return plans
    for item in middle_list:
        if not isinstance(item, dict):
            continue
        rows = [row for row in (item.get("fullList") or []) if isinstance(row, dict)]
        if len(rows) < 2:
            continue
        legs: list[dict[str, Any]] = []
        for row in rows[:2]:
            legs.append(
                {
                    "code": str(row.get("station_train_code") or ""),
                    "train_no": str(row.get("train_no") or ""),
                    "from_station": str(row.get("from_station_name") or ""),
                    "to_station": str(row.get("to_station_name") or ""),
                    "from_code": str(row.get("from_station_telecode") or ""),
                    "to_code": str(row.get("to_station_telecode") or ""),
                    "depart": str(row.get("start_time") or ""),
                    "arrive": str(row.get("arrive_time") or ""),
                    "duration": str(row.get("lishi") or ""),
                    "date": _format_compact_date(str(row.get("start_train_date") or "")),
                    "seats": _transfer_seats(row),
                }
            )
        plans.append(
            {
                "hub": str(item.get("middle_station_name") or ""),
                "same_station": str(item.get("same_station") or "0") == "0",
                "same_train": str(item.get("same_train") or "N").upper() == "Y",
                "wait_minutes": _int_or_none(item.get("wait_time_minutes")),
                "total_minutes": _int_or_none(item.get("all_lishi_minutes")),
                "depart": str(item.get("start_time") or legs[0]["depart"]),
                "arrive": str(item.get("arrive_time") or legs[-1]["arrive"]),
                "legs": legs,
            }
        )
    return plans


def search_transfer(
    from_station: str,
    to_station: str,
    date: str,
    hub: str = "",
    result_index: str | int = "0",
) -> dict[str, Any]:
    """查 12306 官方中转换乘方案（换乘一次），返回结构化字典（不抛异常）。

    ``hub`` 为空 = 官方默认候选；传站名/电码 = 强制枚举该枢纽。
    返回 ``{ok, from, to, date, plans, hubs, can_query, next_index}``；
    失败返回 ``{ok: False, error, hint?}``。
    """
    if not isinstance(from_station, str) or not from_station.strip():
        return {"ok": False, "error": "TrainError: empty from_station"}
    if not isinstance(to_station, str) or not to_station.strip():
        return {"ok": False, "error": "TrainError: empty to_station"}

    try:
        date_text = normalize_date(date)
    except ValueError as exc:
        return {"ok": False, "error": f"TrainError: {exc}", "hint": "Use YYYY-MM-DD, e.g. 2026-10-20."}

    today = datetime.now().date()
    travel = datetime.strptime(date_text, "%Y-%m-%d").date()
    delta = (travel - today).days
    if delta < 0:
        return {"ok": False, "error": "TrainError: date is in the past", "date": date_text}
    if delta > MAX_ADVANCE_DAYS:
        return {
            "ok": False,
            "error": "TrainError: outside the booking window",
            "date": date_text,
            "hint": f"12306 sells tickets at most today + {MAX_ADVANCE_DAYS} days.",
        }

    session = build_session()
    session.headers.update(_HEADERS)

    by_name, by_code, station_error = _load_stations(session)
    if station_error:
        return {"ok": False, "error": f"TrainError: {station_error}"}
    try:
        from_code, from_name = resolve_station(from_station, by_name, by_code)
        to_code, to_name = resolve_station(to_station, by_name, by_code)
    except ValueError as exc:
        return {"ok": False, "error": f"TrainError: {exc}"}
    if from_code == to_code:
        return {"ok": False, "error": "TrainError: departure and arrival are the same station"}

    hub_code = ""
    if str(hub or "").strip():
        try:
            hub_code, _hub_name = resolve_station(str(hub), by_name, by_code)
        except ValueError as exc:
            return {"ok": False, "error": f"TrainError: {exc}"}

    index_text = str(result_index if result_index not in (None, "") else "0")
    if not index_text.isdigit():
        index_text = "0"

    text, request_error = _get_text(
        session,
        _TRANSFER_URL,
        {
            "train_date": date_text,
            "from_station_telecode": from_code,
            "to_station_telecode": to_code,
            "middle_station": hub_code,
            "result_index": index_text,
            "can_query": "Y",
            "isShowWZ": "N",
            "purpose_codes": "00",
            "channel": "E",
        },
    )
    if request_error:
        return {"ok": False, "error": f"TrainError: transfer query failed ({request_error})"}
    if _looks_like_error_page(text or ""):
        return {
            "ok": False,
            "error": "TrainError: 12306 refused the transfer query",
            "hint": "12306 answered with an error page; retry later.",
        }
    try:
        payload = json.loads(text or "")
    except (ValueError, TypeError):
        return {"ok": False, "error": "TrainError: 12306 returned a non-JSON transfer body"}
    if payload.get("status") is not True and payload.get("errorMsg"):
        return {"ok": False, "error": f"TrainError: {payload.get('errorMsg')}"}

    data = payload.get("data")
    if not isinstance(data, dict):
        data = {}
    plans = parse_transfer_plans(data.get("middleList") or [])
    hubs: list[str] = []
    for entry in data.get("middleStationList") or []:
        raw = str(entry or "")
        if "#" in raw:
            hubs.append(raw.split("#", 1)[1])
    next_index = _int_or_none(data.get("result_index"))
    return {
        "ok": True,
        "from": from_name,
        "to": to_name,
        "date": date_text,
        "plans": plans,
        "hubs": hubs,
        "can_query": str(data.get("can_query") or "").upper() == "Y",
        "next_index": next_index,
        "source": "12306.cn",
    }


def _normalize_hhmm(text: Any) -> str:
    """把 ``"7"`` / ``"07:00"`` / ``"7:5"`` 归一成 ``HH:MM``；无效返回空串。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    match = re.fullmatch(r"(\d{1,2})(?::(\d{1,2}))?", raw)
    if not match:
        return ""
    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return ""
    return f"{hour:02d}:{minute:02d}"
