"""旅游专属工具箱（阶段四）。

六个工具，对应需求 FR-18 ~ FR-22、FR-51：

| 工具 | 干什么 | 数据来自哪 |
|---|---|---|
| ``get_weather`` | 目的地未来几天天气 | Open-Meteo（免 Key） |
| ``convert_currency`` | 汇率换算 | Frankfurter（免 Key，ECB 日频） |
| ``estimate_budget`` | 按目的地/天数/人数/档位估算花费 | 本地单价表，零外部依赖 |
| ``poi_info`` | 某个景点的门票/开放时间/交通等原始资料（+ 坐标、配图，尽力而为） | ``search`` + ``fetch`` 组合（+ 地图地理编码 + 百科摘要图） |
| ``spot_photos`` | 给一批景点各配一张可显示的图 | 百度百科摘要图 / 高德 POI 图片，下载到本地后同源下发 |
| ``plan_itinerary`` | 按天排上午/下午/晚上的行程骨架 | 本地编排规则 + **真实交通时刻约束** |

三条贯穿全篇的设计约束（都是踩过或预判过坑才定下的）：

1. **工具内部不再调用 LLM**（架构决策 D-7）。``poi_info`` 只把原始资料片段交回，
   由外层主模型整理成自然语言 —— 这样既不会递归调用，也不会费用失控。
2. **异常一律转成错误 JSON，绝不向上抛**（能力 A-11「异常不中断」）。
   模型看得到错误，才有机会换关键词或换工具。
3. **需要署名/时效说明的数据源，必须把说明写进返回值**：
   Open-Meteo 要求 CC BY 4.0 署名；Frankfurter 是 ECB 的**日频**数据，
   周末取到的是上周五的值，所以返回里带 ``date``，免得模型当成实时汇率报给用户。

关于 ``plan_itinerary`` 的**交通约束**（第十一阶段补）：行程排不排得开，取决于
**真实的车次/航班时刻**。首日下午 3 点才落地，当天上午就是空的；末日下午 2 点的车，
当天下午和晚上都不该排景点。所以本工具接受 ``arrive_time`` / ``depart_time``
（来自 ``search_train`` / ``flight_deals`` 的**实际返回**），把装不下的时段
**整段撤掉**并在 ``cuts`` 里写明原因。它自己**不联网** —— 时刻由模型查好再传进来，
这样工具保持纯本地、可离线断言，网络失败也不会让排程崩掉。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from datetime import datetime
from typing import Any

from agent_harness import photo_budget, photo_gate, photo_shown, tool_cache
from agent_harness.registry import tool
from agent_harness.tools import _amap, _baike, _geo, _images, _poi_evidence, _vision, _webimg
from agent_harness.tools._http import err
from agent_harness.tools._http import TIMEOUT
from agent_harness.tools._http import build_session
from agent_harness.tools.web_fetch import fetch
from agent_harness.tools.web_search import search

__all__ = [
    "get_weather",
    "convert_currency",
    "estimate_budget",
    "poi_info",
    "spot_photos",
    "plan_itinerary",
    "wmo_to_chinese",
    "estimate_cost",
    "extract_facts",
    "build_plan",
    "usable_segments",
    "parse_hhmm",
    "CITY_COSTS",
    "LEVEL_FACTORS",
    "DEFAULT_MAX_FORECAST_DAYS",
]

#: Open-Meteo 免费版最长 16 天预报
DEFAULT_MAX_FORECAST_DAYS = 16
DEFAULT_FORECAST_DAYS = 3

_GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
_FRANKFURTER_URL = "https://api.frankfurter.app/latest"

#: Open-Meteo 的许可是 CC BY 4.0，使用必须署名。写进返回值，让它随 tool 消息一起进上下文。
_WEATHER_ATTRIBUTION = "Weather data by Open-Meteo.com (CC BY 4.0)"


# --------------------------------------------------------------------------- #
# 通用小工具
# --------------------------------------------------------------------------- #


def _clamp(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(number, high))


def _json_call(
    url: str, params: dict[str, Any] | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    """发一个 GET 并解析 JSON，返回 ``(payload, error)`` —— **不抛异常**。

    网络的三种坏法（连不上、状态码非 2xx、返回的不是 JSON）在这里统一归一，
    调用方只管判断 ``error`` 是否为空。
    """
    try:
        response = build_session().get(url, params=params, timeout=TIMEOUT)
    except Exception as exc:  # noqa: BLE001 —— 连接层异常一律归一
        return None, f"{type(exc).__name__}: {exc}"[:200]

    if response.status_code >= 400:
        return None, f"HTTP {response.status_code}"

    try:
        data = response.json()
    except Exception as exc:  # noqa: BLE001 —— 服务端返回了非 JSON（如网关错误页）
        return None, f"InvalidJSON: {type(exc).__name__}"

    if not isinstance(data, dict):
        return None, "InvalidJSON: expected a JSON object"
    return data, None


# --------------------------------------------------------------------------- #
# 1) 天气：Open-Meteo
# --------------------------------------------------------------------------- #

#: WMO 天气代码 -> 中文。Open-Meteo 只给数字代码，不给文字，必须自己翻。
_WMO_CODES: dict[int, str] = {
    0: "晴",
    1: "多云间晴",
    2: "多云",
    3: "阴",
    45: "有雾",
    48: "雾凇",
    51: "毛毛雨（小）",
    53: "毛毛雨（中）",
    55: "毛毛雨（大）",
    56: "冻毛毛雨（小）",
    57: "冻毛毛雨（大）",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "冻雨（小）",
    67: "冻雨（大）",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "米雪",
    80: "阵雨（小）",
    81: "阵雨（中）",
    82: "阵雨（强）",
    85: "阵雪（小）",
    86: "阵雪（强）",
    95: "雷阵雨",
    96: "雷阵雨伴小冰雹",
    99: "雷阵雨伴大冰雹",
}

#: 会下雨（或下雪）的代码，用来给模型一句"要不要带伞"的判断依据
_WET_CODES = frozenset(
    [51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 71, 73, 75, 77, 80, 81, 82, 85, 86, 95, 96, 99]
)

_WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

#: 恶劣天气关键词：命中就建议「不建议出行」（台风/暴雨/暴雪/冰雹等；WMO 文本里带冰雹/雷暴的也会命中）
_SEVERE_WEATHER_WORDS = ("台风", "飓风", "龙卷", "暴雨", "暴雪", "冰雹", "雷暴", "沙尘暴")

#: 高温阈值（℃）：白天最高气温达到这个数就提醒防暑、把户外挪到室内或早晚
_HOT_TEMP_C = 35.0

#: 偏热阈值（℃）：达到就提醒午后少户外、补水（还不到「高温」那档）
_WARM_TEMP_C = 31.0


def weather_advice(row: dict[str, Any]) -> str:
    """按一天的天气给一句可执行建议 —— **不管什么天气都要给**，不返回空串。

    规则（与前端 ``flowWeatherAdvice`` 同一口径，前端只在老产物缺 ``advice`` 时兜底）：
    - 恶劣天气（台风/暴雨/暴雪/冰雹/雷暴/沙尘暴…）→ 不建议出行；
    - 有降水（wet / 雨雪文字 / 降水概率 ≥ 50%）→ 带伞、户外避开雨小时段或改室内；
    - 高温（最高 ≥ 35℃）→ 午后室内、防暑补水；偏热（≥ 31℃）→ 午后少户外、补水；
    - 低温（最低 ≤ 0℃）→ 防寒保暖；偏凉（≤ 8℃）→ 早晚添衣；
    - 以上都没有（晴天/多云、温度适宜）→ 天气适宜，适合户外游玩。
    """
    if not isinstance(row, dict):
        return ""
    weather = str(row.get("weather") or "").strip()
    if any(word in weather for word in _SEVERE_WEATHER_WORDS):
        return "天气恶劣，不建议出行；如非必要请改期，并留意当地气象预警。"
    hi = _weather_number(row.get("temp_max"), -80, 70)
    lo = _weather_number(row.get("temp_min"), -80, 70)
    precip = _weather_number(row.get("precip_prob"), 0, 100)
    wet = (
        row.get("wet") is True
        or any(word in weather for word in ("雨", "雪"))
        or (precip is not None and precip >= 50)
    )
    bits: list[str] = []
    if wet:
        bits.append("有降水，记得带伞，户外景点尽量安排在雨小时段或室内")
    if hi is not None and hi >= _HOT_TEMP_C:
        bits.append("气温较高，建议午后安排室内活动并注意防暑补水")
    elif hi is not None and hi >= _WARM_TEMP_C:
        bits.append("午后偏热，避免长时间户外并注意补水")
    if lo is not None and lo <= 0:
        bits.append("气温较低，注意防寒保暖")
    elif lo is not None and lo <= 8:
        bits.append("早晚偏凉，注意添衣")
    if not bits:
        return "天气适宜，适合户外游玩。"
    return "；".join(bits) + "。"

#: 分时段天气：key -> (起始小时[含], 结束小时[不含], 代表小时)
_SLOT_WINDOWS: dict[str, tuple[int, int, int]] = {
    "morning": (6, 12, 9),
    "afternoon": (12, 18, 14),
    "evening": (18, 24, 20),
}


def wmo_to_chinese(code: Any) -> str:
    """WMO 天气代码转中文描述。未知代码返回 ``未知（代码 N）``，不抛异常。"""
    try:
        number = int(code)
    except (TypeError, ValueError):
        return "未知"
    return _WMO_CODES.get(number, f"未知（代码 {number}）")


@tool(
    name="get_weather",
    description=(
        "Get the weather forecast for a city for the next few days. "
        "Each forecast row also carries `slots` (morning / afternoon / evening): "
        "the weather, temperature and max precipitation probability for that part of the day, "
        "so you can say how the morning and afternoon differ. "
        "Use it to advise what to pack and to avoid scheduling outdoor sights on rainy days. "
        "Accepts a city name in Chinese or English, e.g. '杭州' or 'Tokyo'."
    ),
    parameters={
        "type": "object",
        "properties": {
            "location": {
                "type": "string",
                "description": "city name, e.g. '杭州'",
            },
            "days": {
                "type": "integer",
                "description": "how many days of forecast to return",
                "default": DEFAULT_FORECAST_DAYS,
                "minimum": 1,
                "maximum": DEFAULT_MAX_FORECAST_DAYS,
            },
        },
        "required": ["location"],
    },
)
def get_weather(location: str, days: int = DEFAULT_FORECAST_DAYS) -> str:
    """查目的地未来几天的天气（JSON 文本）。"""
    if not isinstance(location, str) or not location.strip():
        return err("WeatherError: empty location")

    location = location.strip()
    days = _clamp(days, 1, DEFAULT_MAX_FORECAST_DAYS, DEFAULT_FORECAST_DAYS)

    # 第一步：城市名 -> 经纬度。Open-Meteo 的预报接口只认坐标。
    geo, geo_error = _json_call(
        _GEOCODE_URL,
        {"name": location, "count": 1, "language": "zh", "format": "json"},
    )
    if geo_error:
        return err(
            f"WeatherError: geocoding failed ({geo_error})",
            location=location,
            hint="The place name may be misspelled, or the network is unavailable.",
        )

    matches = geo.get("results") or []
    if not matches:
        return err(
            "WeatherError: unknown location",
            location=location,
            hint="Try the city name in Chinese, e.g. '杭州' or 'Tokyo'.",
        )

    place = matches[0]
    latitude = place.get("latitude")
    longitude = place.get("longitude")

    # 第二步：拉逐日预报
    forecast, forecast_error = _json_call(
        _FORECAST_URL,
        {
            "latitude": latitude,
            "longitude": longitude,
            "daily": (
                "weather_code,temperature_2m_max,temperature_2m_min,"
                "precipitation_probability_max"
            ),
            # 逐小时数据只用来切上午/下午/晚上三个时段（见 _slot_forecasts）
            "hourly": "weather_code,temperature_2m,precipitation_probability",
            "timezone": "auto",
            "forecast_days": days,
        },
    )
    if forecast_error:
        return err(
            f"WeatherError: forecast failed ({forecast_error})",
            location=location,
            hint="Retry later; if it keeps failing, tell the user you could not get the forecast.",
        )

    daily = forecast.get("daily") or {}
    dates = daily.get("time") or []
    codes = daily.get("weather_code") or []
    highs = daily.get("temperature_2m_max") or []
    lows = daily.get("temperature_2m_min") or []
    rains = daily.get("precipitation_probability_max") or []

    slots_by_day = _slot_forecasts(forecast.get("hourly"))

    rows: list[dict[str, Any]] = []
    for index, date_text in enumerate(dates):
        code = codes[index] if index < len(codes) else None
        row = {
            "date": date_text,
            "weekday": _weekday_of(date_text),
            "weather": wmo_to_chinese(code),
            "weather_code": code,
            "temp_max": _pick(highs, index),
            "temp_min": _pick(lows, index),
            "precip_prob": _pick(rains, index),
            "wet": _is_wet(code),
        }
        slots = slots_by_day.get(str(date_text))
        if slots:
            row["slots"] = slots
        # 每天一句可执行的建议，不管晴雨冷热都给（流程页「天气预报」栏直接展示）
        row["advice"] = weather_advice(row)
        rows.append(row)

    wet_days = [row["date"] for row in rows if row["wet"]]
    payload: dict[str, Any] = {
        "location": location,
        "resolved_name": place.get("name"),
        "admin": place.get("admin1"),
        "country": place.get("country"),
        "latitude": latitude,
        "longitude": longitude,
        "timezone": forecast.get("timezone"),
        "days": len(rows),
        "forecast": rows,
        "rainy_days": wet_days,
        "source": "open-meteo",
        "attribution": _WEATHER_ATTRIBUTION,
    }
    if wet_days:
        payload["advice"] = (
            f"{len(wet_days)} 天有降水（{ '、'.join(wet_days) }），"
            "建议提醒带伞并把户外景点排到不下雨的那天。"
        )
    return json.dumps(payload, ensure_ascii=False)


def _slot_forecasts(hourly: Any) -> dict[str, dict[str, dict[str, Any]]]:
    """把 Open-Meteo 逐小时数据切成按天的上午 / 下午 / 晚上三个时段。

    返回 ``{date: {"morning": {...}, ...}}``。缺数据的小时/时段直接跳过，不猜：
    - 天气取该时段内最"重"的天气代码（代码越大越恶劣）；
    - 气温取代表小时（9 / 14 / 20 点），缺了用时段内中位数；
    - 降水概率取时段内最大值。
    """
    if not isinstance(hourly, dict):
        return {}
    times = hourly.get("time")
    if not isinstance(times, list):
        return {}
    codes = hourly.get("weather_code") if isinstance(hourly.get("weather_code"), list) else []
    temps = hourly.get("temperature_2m") if isinstance(hourly.get("temperature_2m"), list) else []
    rains = (
        hourly.get("precipitation_probability")
        if isinstance(hourly.get("precipitation_probability"), list)
        else []
    )

    by_day: dict[str, dict[int, tuple[Any, Any, Any]]] = {}
    for index, stamp in enumerate(times):
        text = str(stamp or "")
        if "T" not in text:
            continue
        date_text, _, clock = text.partition("T")
        try:
            hour = int(clock[:2])
        except (TypeError, ValueError):
            continue
        by_day.setdefault(date_text, {})[hour] = (
            _pick(codes, index),
            _pick(temps, index),
            _pick(rains, index),
        )

    out: dict[str, dict[str, dict[str, Any]]] = {}
    for date_text, hours in by_day.items():
        day_slots: dict[str, dict[str, Any]] = {}
        for slot, (start, end, rep) in _SLOT_WINDOWS.items():
            window = [hours[h] for h in range(start, end) if h in hours]
            if not window:
                continue
            entry: dict[str, Any] = {}

            slot_codes: list[int] = []
            for raw_code, _, _ in window:
                try:
                    slot_codes.append(int(raw_code))
                except (TypeError, ValueError):
                    continue
            if slot_codes:
                worst = max(slot_codes)
                entry["weather_code"] = worst
                entry["weather"] = wmo_to_chinese(worst)
                entry["wet"] = worst in _WET_CODES

            rep_temp = hours.get(rep, (None, None, None))[1]
            if not isinstance(rep_temp, (int, float)) or isinstance(rep_temp, bool):
                temps_in = [
                    t for _, t, _ in window
                    if isinstance(t, (int, float)) and not isinstance(t, bool)
                ]
                rep_temp = temps_in[len(temps_in) // 2] if temps_in else None
            if isinstance(rep_temp, (int, float)) and not isinstance(rep_temp, bool):
                entry["temp"] = int(round(rep_temp))

            rain_values = [
                r for _, _, r in window
                if isinstance(r, (int, float)) and not isinstance(r, bool)
            ]
            if rain_values:
                entry["precip_prob"] = int(round(max(rain_values)))

            if entry:
                day_slots[slot] = entry
        if day_slots:
            out[date_text] = day_slots
    return out


def _pick(sequence: list[Any], index: int) -> Any:
    return sequence[index] if index < len(sequence) else None


def _weekday_of(date_text: Any) -> str:
    try:
        parsed = datetime.strptime(str(date_text), "%Y-%m-%d")
    except (TypeError, ValueError):
        return ""
    return _WEEKDAY_CN[parsed.weekday()]


def _is_wet(code: Any) -> bool:
    try:
        return int(code) in _WET_CODES
    except (TypeError, ValueError):
        return False


# --------------------------------------------------------------------------- #
# 2) 汇率：Frankfurter（ECB 日频）
# --------------------------------------------------------------------------- #


@tool(
    name="convert_currency",
    description=(
        "Convert an amount between two currencies using the latest ECB reference rates. "
        "Use it for cross-border trips, e.g. turning a hotel price in JPY into CNY. "
        "Rates are published daily on working days, so always mention the rate date."
    ),
    parameters={
        "type": "object",
        "properties": {
            "amount": {
                "type": "number",
                "description": "how much money to convert, e.g. 20000",
            },
            "from_currency": {
                "type": "string",
                "description": "3-letter source currency code, e.g. 'JPY'",
            },
            "to_currency": {
                "type": "string",
                "description": "3-letter target currency code, e.g. 'CNY'",
            },
        },
        "required": ["amount", "from_currency", "to_currency"],
    },
)
def convert_currency(
    amount: Any, from_currency: str, to_currency: str
) -> str:
    """按 ECB 参考汇率换算金额（JSON 文本）。"""
    source = (from_currency or "").strip().upper()
    target = (to_currency or "").strip().upper()

    if not source or not target:
        return err("CurrencyError: empty currency code")

    try:
        value = float(amount)
    except (TypeError, ValueError):
        return err(f"CurrencyError: amount must be a number, got {amount!r}")

    if value < 0:
        return err("CurrencyError: amount must not be negative")

    # 同币种不必请求外部接口（ECB 接口对 from == to 会报错）
    if source == target:
        return json.dumps(
            {
                "amount": value,
                "from": source,
                "to": target,
                "rate": 1.0,
                "result": round(value, 2),
                "source": "identity",
                "note": "Same currency, nothing to convert.",
            },
            ensure_ascii=False,
        )

    # 注意：**不能**把 amount 传给 Frankfurter。
    # 带了 ``amount`` 时，它返回的 ``rates[to]`` 是「已换算好的金额」而不是汇率
    # （实测 20000 JPY 返回 rates.CNY = 843.99，直接当汇率用会算出 1687 万）。
    # 所以这里只问汇率，自己乘。
    data, request_error = _json_call(
        _FRANKFURTER_URL,
        {"from": source, "to": target},
    )
    if request_error:
        unsupported = request_error == "HTTP 404"
        return err(
            (
                "CurrencyError: unsupported currency"
                if unsupported
                else f"CurrencyError: {request_error}"
            ),
            **{"from": source, "to": target},
            hint=(
                "The ECB rate list does not publish this currency code "
                "(TWD and several others are missing). "
                "Try a different code, or convert via a currency that is published."
                if unsupported
                else "The exchange-rate service is unreachable; retry later."
            ),
        )

    rates = data.get("rates") or {}
    if target not in rates:
        return err(
            "CurrencyError: unsupported currency pair",
            **{"from": source, "to": target},
            supported_sample=sorted(rates)[:15],
        )

    rate = float(rates[target])
    converted = value * rate
    return json.dumps(
        {
            "amount": value,
            "from": source,
            "to": target,
            "rate": rate,
            "result": round(converted, 2),
            "rate_date": data.get("date"),
            "source": "frankfurter (ECB reference rates)",
            "note": (
                "ECB publishes rates on working days around 16:00 CET. "
                f"If today is a weekend, {data.get('date')} is the previous Friday's rate."
            ),
        },
        ensure_ascii=False,
    )


# --------------------------------------------------------------------------- #
# 3) 预算估算：本地单价表（零外部依赖）
# --------------------------------------------------------------------------- #

#: 城市单价表（人民币，舒适档）。字段含义：
#:   lodging_night       一间标准间一晚
#:   meals_day           每人每天餐饮
#:   transit_day         每人每天市内交通
#:   tickets_day         每人每天门票
#:   intercity_roundtrip 每人往返大交通（不乘档位系数）
#:
#: 表的意义不是"算准"，而是给模型一个**有依据的起点**，
#: 再由它结合检索到的实际价格调整。数据为量级参考，随季节浮动。
#:
#: 港、澳、台城市均属中国。境外城市按人民币预估，跨境消费请再用 convert_currency 换算。
CITY_COSTS: dict[str, dict[str, float]] = {
    # ---------- 中国内地 ----------
    "杭州": {"lodging_night": 480, "meals_day": 130, "transit_day": 40, "tickets_day": 90, "intercity_roundtrip": 700},
    "北京": {"lodging_night": 520, "meals_day": 140, "transit_day": 45, "tickets_day": 80, "intercity_roundtrip": 1100},
    "上海": {"lodging_night": 560, "meals_day": 150, "transit_day": 45, "tickets_day": 90, "intercity_roundtrip": 900},
    "成都": {"lodging_night": 380, "meals_day": 110, "transit_day": 35, "tickets_day": 70, "intercity_roundtrip": 750},
    "西安": {"lodging_night": 380, "meals_day": 100, "transit_day": 35, "tickets_day": 90, "intercity_roundtrip": 700},
    "重庆": {"lodging_night": 380, "meals_day": 110, "transit_day": 35, "tickets_day": 60, "intercity_roundtrip": 750},
    "广州": {"lodging_night": 450, "meals_day": 140, "transit_day": 40, "tickets_day": 60, "intercity_roundtrip": 900},
    "深圳": {"lodging_night": 520, "meals_day": 150, "transit_day": 45, "tickets_day": 60, "intercity_roundtrip": 950},
    "三亚": {"lodging_night": 700, "meals_day": 180, "transit_day": 60, "tickets_day": 120, "intercity_roundtrip": 1300},
    "厦门": {"lodging_night": 480, "meals_day": 140, "transit_day": 40, "tickets_day": 90, "intercity_roundtrip": 900},
    "丽江": {"lodging_night": 420, "meals_day": 120, "transit_day": 40, "tickets_day": 100, "intercity_roundtrip": 1100},
    "昆明": {"lodging_night": 380, "meals_day": 110, "transit_day": 35, "tickets_day": 80, "intercity_roundtrip": 1000},
    "青岛": {"lodging_night": 450, "meals_day": 130, "transit_day": 40, "tickets_day": 80, "intercity_roundtrip": 850},
    "南京": {"lodging_night": 450, "meals_day": 130, "transit_day": 40, "tickets_day": 80, "intercity_roundtrip": 700},
    "苏州": {"lodging_night": 480, "meals_day": 140, "transit_day": 40, "tickets_day": 90, "intercity_roundtrip": 750},
    "桂林": {"lodging_night": 380, "meals_day": 110, "transit_day": 35, "tickets_day": 100, "intercity_roundtrip": 900},
    "张家界": {"lodging_night": 400, "meals_day": 110, "transit_day": 40, "tickets_day": 130, "intercity_roundtrip": 950},
    "哈尔滨": {"lodging_night": 420, "meals_day": 120, "transit_day": 40, "tickets_day": 90, "intercity_roundtrip": 1100},
    "拉萨": {"lodging_night": 450, "meals_day": 130, "transit_day": 50, "tickets_day": 120, "intercity_roundtrip": 1500},
    "乌鲁木齐": {"lodging_night": 420, "meals_day": 120, "transit_day": 45, "tickets_day": 100, "intercity_roundtrip": 1600},
    "贵阳": {"lodging_night": 360, "meals_day": 100, "transit_day": 35, "tickets_day": 80, "intercity_roundtrip": 900},
    "南宁": {"lodging_night": 360, "meals_day": 100, "transit_day": 35, "tickets_day": 70, "intercity_roundtrip": 850},
    "福州": {"lodging_night": 420, "meals_day": 120, "transit_day": 40, "tickets_day": 70, "intercity_roundtrip": 800},
    # ---------- 中国的港澳台 ----------
    "中国香港": {"lodging_night": 800, "meals_day": 250, "transit_day": 80, "tickets_day": 100, "intercity_roundtrip": 1800},
    "中国澳门": {"lodging_night": 750, "meals_day": 230, "transit_day": 70, "tickets_day": 90, "intercity_roundtrip": 1700},
    "台北": {"lodging_night": 600, "meals_day": 180, "transit_day": 60, "tickets_day": 80, "intercity_roundtrip": 2000},
    # ---------- 境外热门目的地（人民币预估） ----------
    "东京": {"lodging_night": 900, "meals_day": 280, "transit_day": 90, "tickets_day": 120, "intercity_roundtrip": 3000},
    "大阪": {"lodging_night": 820, "meals_day": 260, "transit_day": 85, "tickets_day": 110, "intercity_roundtrip": 2800},
    "京都": {"lodging_night": 850, "meals_day": 270, "transit_day": 85, "tickets_day": 110, "intercity_roundtrip": 2800},
    "首尔": {"lodging_night": 700, "meals_day": 220, "transit_day": 70, "tickets_day": 90, "intercity_roundtrip": 2200},
    "曼谷": {"lodging_night": 450, "meals_day": 140, "transit_day": 50, "tickets_day": 80, "intercity_roundtrip": 2000},
    "清迈": {"lodging_night": 380, "meals_day": 120, "transit_day": 45, "tickets_day": 70, "intercity_roundtrip": 2000},
    "新加坡": {"lodging_night": 900, "meals_day": 260, "transit_day": 80, "tickets_day": 100, "intercity_roundtrip": 2600},
    "吉隆坡": {"lodging_night": 420, "meals_day": 130, "transit_day": 45, "tickets_day": 70, "intercity_roundtrip": 2000},
    "巴厘岛": {"lodging_night": 500, "meals_day": 150, "transit_day": 60, "tickets_day": 90, "intercity_roundtrip": 2800},
    "巴黎": {"lodging_night": 1100, "meals_day": 350, "transit_day": 110, "tickets_day": 150, "intercity_roundtrip": 5000},
    "伦敦": {"lodging_night": 1200, "meals_day": 380, "transit_day": 120, "tickets_day": 160, "intercity_roundtrip": 5200},
    "罗马": {"lodging_night": 950, "meals_day": 320, "transit_day": 100, "tickets_day": 140, "intercity_roundtrip": 4800},
    "纽约": {"lodging_night": 1300, "meals_day": 400, "transit_day": 130, "tickets_day": 150, "intercity_roundtrip": 6000},
    "悉尼": {"lodging_night": 1000, "meals_day": 330, "transit_day": 110, "tickets_day": 130, "intercity_roundtrip": 4500},
}

#: 档位系数：只作用于"当地花费"，往返大交通不乘系数（机票不因你住得省而变便宜）
LEVEL_FACTORS: dict[str, float] = {
    "economy": 0.65,
    "comfort": 1.0,
    "luxury": 1.8,
}

#: 档位的中英文别名 -> 标准键
_LEVEL_ALIASES: dict[str, str] = {
    "economy": "economy",
    "budget": "economy",
    "经济": "economy",
    "省钱": "economy",
    "青旅": "economy",
    "comfort": "comfort",
    "standard": "comfort",
    "舒适": "comfort",
    "标准": "comfort",
    "中档": "comfort",
    "luxury": "luxury",
    "premium": "luxury",
    "豪华": "luxury",
    "高端": "luxury",
}

#: 城市名别名 -> 城市表键
_CITY_ALIASES: dict[str, str] = {
    "香港": "中国香港",
    "hong kong": "中国香港",
    "澳门": "中国澳门",
    "macau": "中国澳门",
    "macao": "中国澳门",
    "台湾": "台北",
    "taipei": "台北",
}

#: 未收录城市使用的通用基准（会明确标注 matched=false，让模型知道这是粗估）
_DEFAULT_COST: dict[str, float] = {
    "lodging_night": 450,
    "meals_day": 130,
    "transit_day": 45,
    "tickets_day": 90,
    "intercity_roundtrip": 900,
}


def _normalize_key(text: str) -> str:
    return (text or "").strip().lower().replace(" ", "")


def match_city(destination: str) -> tuple[str, dict[str, float], bool]:
    """把用户写的城市名映射到单价表。返回 ``(表键, 单价, 是否命中)``。"""
    raw = (destination or "").strip()
    if not raw:
        return "", dict(_DEFAULT_COST), False

    normalized = _normalize_key(raw)
    alias = _CITY_ALIASES.get(normalized)
    if alias:
        return alias, dict(CITY_COSTS[alias]), True

    for key, cost in CITY_COSTS.items():
        if normalized == _normalize_key(key):
            return key, dict(cost), True

    # 带上行政后缀（"杭州市"）或英文名（"Hangzhou"）也要能命中
    for key, cost in CITY_COSTS.items():
        if normalized.startswith(_normalize_key(key)):
            return key, dict(cost), True

    return raw, dict(_DEFAULT_COST), False


def resolve_level(level: str) -> tuple[str, float, bool]:
    """把档位写法归一为 ``(标准键, 系数, 是否识别)``。

    无法识别时**按舒适档处理，但把 ``recognized=False`` 报出去** ——
    静默兜底会让模型以为自己拿到了"豪华档"的结果。
    """
    normalized = _normalize_key(level)
    if normalized in _LEVEL_ALIASES:
        key = _LEVEL_ALIASES[normalized]
        return key, LEVEL_FACTORS[key], True
    return "comfort", LEVEL_FACTORS["comfort"], False


def _money_num(value: Any) -> float | None:
    """把 ``￥538.5`` / ``1,200`` / ``468`` 解析成正数金额。

    解析不出或不是正数时返回 ``None`` —— 宁可不用这个建议价，也不能把
    0 元或异常值写进预算。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = (
            value.strip()
            .replace("\uffe5", "")
            .replace("\u00a5", "")
            .replace(",", "")
            .replace(" ", "")
        )
        try:
            number = float(text)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _fmt_money(value: float) -> str:
    text = f"{round(float(value), 2):.2f}".rstrip("0").rstrip(".")
    return text or "0"


def estimate_cost(
    destination: str,
    days: int,
    travelers: int,
    level: str = "comfort",
    *,
    hotel_nightly: Any = None,
    hotel_name: str = "",
    transport_price: Any = None,
    transport_label: str = "",
) -> dict[str, Any]:
    """预算估算的纯函数版本（便于单测，也便于将来被别处复用）。

    ``hotel_nightly`` / ``transport_price`` 是**可选的真实建议价**（同类建议多个时
    只传第一条）：给了就用它们替换「住宿」「往返交通」两项并重算合计，同时在
    ``adjustments`` 里写清依据；不给就照本地单价表估算。
    """
    days = max(int(days), 1)
    travelers = max(int(travelers), 1)
    nights = max(days - 1, 1)
    rooms = max(math.ceil(travelers / 2), 1)

    key, costs, matched = match_city(destination)
    level_key, factor, level_known = resolve_level(level)

    lodging = costs["lodging_night"] * rooms * nights * factor
    meals = costs["meals_day"] * travelers * days * factor
    transit = costs["transit_day"] * travelers * days * factor
    tickets = costs["tickets_day"] * travelers * days * factor
    # 往返大交通不乘档位系数：机票/高铁票价与你的住宿档次无关
    intercity = costs["intercity_roundtrip"] * travelers

    breakdown = {
        "lodging": round(lodging),
        "meals": round(meals),
        "local_transit": round(transit),
        "tickets": round(tickets),
        "intercity_roundtrip": round(intercity),
    }

    adjustments: list[dict[str, Any]] = []
    h_price = _money_num(hotel_nightly)
    if h_price is not None:
        new_lodging = round(h_price * rooms * nights)
        name = str(hotel_name or "").strip()
        basis = (
            f"按第一条建议酒店{('「' + name + '」') if name else ''}"
            f" ￥{_fmt_money(h_price)}/晚 × {rooms} 间 × {nights} 晚"
        )
        adjustments.append(
            {
                "key": "lodging",
                "label": "住宿",
                "from": breakdown["lodging"],
                "to": new_lodging,
                "basis": basis,
                "source": "suggestion",
            }
        )
        breakdown["lodging"] = new_lodging
    t_price = _money_num(transport_price)
    if t_price is not None:
        new_intercity = round(t_price * travelers * 2)
        label_txt = str(transport_label or "").strip()
        basis = (
            f"按第一条建议班次{('「' + label_txt + '」') if label_txt else ''}"
            f" ￥{_fmt_money(t_price)}/人 × {travelers} 人 × 2（往返）"
        )
        adjustments.append(
            {
                "key": "intercity_roundtrip",
                "label": "往返交通",
                "from": breakdown["intercity_roundtrip"],
                "to": new_intercity,
                "basis": basis,
                "source": "suggestion",
            }
        )
        breakdown["intercity_roundtrip"] = new_intercity

    total = sum(breakdown.values())

    notes: list[str] = []
    if h_price is None:
        notes.append(f"住宿按 {rooms} 间房 x {nights} 晚估算（2 人一间）。")
    if t_price is None:
        notes.append(f"往返大交通按每人 {int(costs['intercity_roundtrip'])} 元估算，不随档位变化。")
    for adj in adjustments:
        notes.append(
            f"{adj['label']}已按第一条建议更新：原估算 ￥{adj['from']} → ￥{adj['to']}。"
        )
    notes.append(
        "单价为量级参考，节假日与旺季会明显上浮；建议再用 search 核对当地实际价格。"
    )
    if not matched:
        notes.insert(
            0,
            f"城市表未收录「{destination}」，已按通用基准估算，误差可能较大。",
        )
    if not level_known:
        notes.insert(
            0,
            f"档位「{level}」无法识别，已按舒适档（comfort）计算。"
            "可改用 economy / comfort / luxury。",
        )
    if level_key == "economy":
        notes.append("经济档已按青旅/快捷酒店与简餐预估。")
    elif level_key == "luxury":
        notes.append("豪华档已按高星酒店与较贵餐饮预估，实际可能更高。")

    return {
        "destination": destination,
        "matched": matched,
        "city_key": key,
        "days": days,
        "travelers": travelers,
        "nights": nights,
        "rooms": rooms,
        "level": level_key,
        "level_factor": factor,
        "currency": "CNY",
        "breakdown": breakdown,
        "total": total,
        "per_person": round(total / travelers),
        "adjustments": adjustments,
        "notes": notes,
        "source": "local_estimate",
    }


@tool(
    name="estimate_budget",
    description=(
        "Estimate the cost of a trip from a built-in price table. "
        "Returns a breakdown (lodging / meals / local transit / tickets / travel) plus a total. "
        "Use it for any budget question, then adjust the result with real prices you found online. "
        "If you already have suggested hotels or trains/flights, pass the FIRST suggestion's real "
        "price (hotel_nightly = CNY per room per night; transport_price = one-way CNY per person) "
        "so the lodging / round-trip transport lines use real prices (multiple suggestions: "
        "only pass the first one). "
        "Levels: 'economy', 'comfort' (default), 'luxury'."
    ),
    parameters={
        "type": "object",
        "properties": {
            "destination": {
                "type": "string",
                "description": "destination city, e.g. '杭州'",
            },
            "days": {
                "type": "integer",
                "description": "trip length in days",
                "default": 3,
                "minimum": 1,
                "maximum": 30,
            },
            "travelers": {
                "type": "integer",
                "description": "number of people",
                "default": 2,
                "minimum": 1,
                "maximum": 30,
            },
            "level": {
                "type": "string",
                "description": "spending level: economy / comfort / luxury",
                "enum": ["economy", "comfort", "luxury"],
                "default": "comfort",
            },
            "hotel_nightly": {
                "type": "number",
                "minimum": 0,
                "description": (
                    "optional real price of the FIRST suggested hotel in CNY per room per "
                    "night; lodging becomes price x rooms x nights"
                ),
            },
            "hotel_name": {
                "type": "string",
                "description": "optional name of that suggested hotel (for the budget note)",
            },
            "transport_price": {
                "type": "number",
                "minimum": 0,
                "description": (
                    "optional real one-way ticket price per person (CNY) of the FIRST suggested "
                    "train/flight; round-trip transport becomes price x travelers x 2"
                ),
            },
            "transport_label": {
                "type": "string",
                "description": "optional label of that suggested train/flight, e.g. 'G2930 二等座'",
            },
        },
        "required": ["destination", "days", "travelers"],
    },
)
def estimate_budget(
    destination: str,
    days: int = 3,
    travelers: int = 2,
    level: str = "comfort",
    hotel_nightly: Any = None,
    hotel_name: str = "",
    transport_price: Any = None,
    transport_label: str = "",
) -> str:
    """按目的地 / 天数 / 人数 / 档位估算花费（JSON 文本）。"""
    if not isinstance(destination, str) or not destination.strip():
        return err("BudgetError: empty destination")

    days = _clamp(days, 1, 30, 3)
    travelers = _clamp(travelers, 1, 30, 2)

    result = estimate_cost(
        destination.strip(),
        days,
        travelers,
        level,
        hotel_nightly=hotel_nightly,
        hotel_name=hotel_name,
        transport_price=transport_price,
        transport_label=transport_label,
    )
    return json.dumps(result, ensure_ascii=False)


# --------------------------------------------------------------------------- #
# 4) 景点资料：search + fetch 组合（工具内部不调 LLM）
# --------------------------------------------------------------------------- #

#: 抽句时关注的关键词：命中它们的句子对"回答门票/时间/交通"最有用
_FACT_KEYWORDS = (
    "门票",
    "票价",
    "价格",
    "多少钱",
    "开放时间",
    "营业时间",
    "闭馆",
    "地址",
    "交通",
    "地铁",
    "公交",
    "打车",
    "停车",
    "预约",
    "优惠",
    "免费",
    "老人",
    "学生",
    "儿童",
    "电话",
    "建议",
    "注意",
    "最佳",
    "小时",
)

#: 句末标点（中英文都算）
_SENTENCE_ENDINGS = ("。", "！", "？", "；", "\n", ". ", "!", "?")


def extract_facts(
    text: str,
    keywords: tuple[str, ...] = _FACT_KEYWORDS,
    limit: int = 12,
    max_chars: int = 160,
) -> list[str]:
    """从正文里挑出含关键信息的句子。纯函数，可离线测试。

    为什么不让模型自己读全文？因为全文动辄几千字，而"门票 80 元、开放时间
    7:00-18:00"这样的句子只有几句。先把它们挑出来，能显著提高模型的命中率。
    """
    if not text:
        return []

    # 先按句末标点切分，再补上逗号切分 —— 中文网页里长句常把多个事实挤在一起
    chunks: list[str] = []
    buffer = text
    for ending in _SENTENCE_ENDINGS:
        buffer = buffer.replace(ending, "\x00")
    chunks = [part.strip() for part in buffer.split("\x00") if part.strip()]

    facts: list[str] = []
    seen: set[str] = set()
    for chunk in chunks:
        if not any(keyword in chunk for keyword in keywords):
            continue
        if len(chunk) > max_chars:
            chunk = chunk[:max_chars].rstrip() + "…"
        fingerprint = chunk[:16]
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        facts.append(chunk)
        if len(facts) >= limit:
            break
    return facts


_POI_CANDIDATES = 6
_POI_PAGES = 2
_POI_PAGE_CHARS = 4000


def _locate(name: str, city: str) -> tuple[dict[str, Any] | None, str, str]:
    """尽力而为地查一次景点坐标（GCJ-02）。

    返回 ``(坐标, 失败原因, 来源)``；失败时坐标是 ``None``，来源是空串。

    **为什么是"尽力而为"**：``poi_info`` 的核心价值是**门票/开放时间这些原文资料**，
    它由 ``search`` + ``fetch`` 供源。坐标只是给前端地图用的附加信息（FR-32）。
    如果因为没配地图 Key、或者地图接口额度用尽，就让整个 ``poi_info`` 失败 ——
    那是拿附加功能去砸主功能，不划算。

    所以这里**永不抛异常、永不把错误往上冒**：拿不到就返回一句原因，
    由调用方放进 ``location_note``，模型自己决定要不要提这件事。

    用**地理编码**而不是 POI 搜索：这一步只要一个点，
    地理编码对"景点名"直接可用，少一层关键词匹配的歧义。
    """
    if not _geo.has_any_key():
        return (
            None,
            "未取坐标：未配置任何地图 Key（TENCENT_MAP_KEY）",
            "",
        )
    try:
        payload, request_error = _geo.geocode(f"{city}{name}".strip())
        if request_error:
            return None, f"未取坐标：{request_error}", ""
        message, _hint = _geo.check_status(payload)
        if message:
            return None, f"未取坐标：地图服务返回 {message}", ""
        location = ((payload or {}).get("result") or {}).get("location") or {}
        lat, lng = location.get("lat"), location.get("lng")
        if lat is None or lng is None:
            return None, "未取坐标：地理编码没有返回位置（地名可能太泛或不在境内）", ""
        return (
            {"lat": float(lat), "lng": float(lng)},
            "",
            f"{_geo.source_name(payload)} (GCJ-02)",
        )
    except Exception as exc:  # noqa: BLE001 —— 附加信息绝不能连累主流程
        return None, f"未取坐标：{type(exc).__name__}", ""


#: 同一张图在这个时间窗内不再重复展示。
#:
#: 背景（2026-11-08）：先问"香港有哪些景点"、再单独问"维多利亚港"，
#: 同一张图连着出现两次 —— 观感上像"你只有这一张图"。
#:
#: 记的是**图片内容摘要**（``_photo_key``），不是地址：同一张图从百科、高德、
#: 帖子进来有三个地址，图床换个签名参数又是第四个，按地址记等于没记。
#:
#: **2026-11-16 起，记录本身交给 ``photo_shown``**：它按"一轮回复"作用域，
#: 每轮从历史正文重建 —— 工具返回过但模型没贴进回答的图不算看过，会话之间
#: 也不互相压制。这里的三个名字只是 fallback 别名（脚本/单测没有 begin() 时
#: 才用到），既有测试直接改 ``_shown_at`` 仍然有效。
_SHOWN_TTL_S = 30 * 60

_shown_at = photo_shown.FALLBACK_SHOWN
#: 已展示过的**原图地址**（``origin``）。只用于选图阶段的"跳过"，见
#: ``_recent_origins`` —— 冷却用的是内容摘要，这里解决的是"还没下载就得知情"。
_shown_origins = photo_shown.FALLBACK_ORIGINS
_shown_lock = photo_shown.FALLBACK_LOCK

#: 本地文件 → 内容摘要。同一张图会被反复问"是不是刚发过"，摘要只算一次。
_content_keys: dict[str, str] = {}


#: 同一轮对话里"刚记上"的图不算重复（详见 ``_seen_recently``）。
_SAME_TURN_GRACE_S = 15.0


def _photo_key(photo: dict[str, Any]) -> str:
    """这张图的去重键：按**图片内容**算，不按地址。

    ``_shown_at`` 原先键的是 ``photo["origin"]``（原始图床地址）。同一张图从百科、
    高德、帖子三个入口进来是三个地址；图床再加个签名参数，地址又变一次 ——
    冷却形同虚设。（2026-11-11 用户："取过的图要有冷却，短时间内不可重复出现"。）

    本地文件名是 ``sha1(地址)[:16]``（``_images._cache_name``），所以它按**地址**
    区分、不按内容。要真去重只能读文件算摘要 —— 这时图已经落盘，读一次 200KB
    是毫秒级，且摘要会缓存，同一文件不会算第二遍。

    文件读不到（被清理、或形状来自别处）就退回地址：**宁可少拦一次，不能崩**。
    """
    url = str(photo.get("url") or "")
    origin = str(photo.get("origin") or "")
    if not url:
        return origin
    cached = _content_keys.get(url)
    if cached:
        return cached
    digest = ""
    if url.startswith("/assets/spots/"):
        path = _images.ASSET_DIR / url.rsplit("/", 1)[-1]
        try:
            if path.is_file():
                digest = "sha1:" + hashlib.sha1(path.read_bytes()).hexdigest()[:16]
        except OSError:  # 磁盘抖动不该让配图整条链崩掉
            digest = ""
    key = digest or origin or url
    _content_keys[url] = key
    return key


def _asset_name(photo: dict[str, Any]) -> str:
    """``/assets/spots/x.jpg`` → ``x.jpg``；不是本地图就给空串。

    历史正文里只能看到文件名，所以"已展示"要同时按文件名查一份 —— 内容摘要
    需要读盘，``photo_shown`` 不该依赖图片模块。
    """
    url = str(photo.get("url") or "")
    if not url.startswith("/assets/spots/"):
        return ""
    return url.rsplit("/", 1)[-1]


def _seen_recently(url: str, min_age: float = 0.0, file: str = "") -> bool:
    """这张图在最近 ``_SHOWN_TTL_S`` 秒内**真的出现在回答里**过吗。

    ``min_age`` 用来放过"同一轮对话里刚记上的那一条"：模型常常先调 ``poi_info``
    拿到图、紧接着再调 ``spot_photos``，两次调用相隔不到几秒。若不加这个宽限，
    第二轮就会把自己上一秒记的图当成"刚展示过"，结果是整轮一张图都没有。

    ``file`` 是文件名（``_asset_name``）。历史正文只能种文件名，内容摘要只能
    在本轮算出来，两边都查才不会漏。
    """
    if not url and not file:
        return False
    # 原图地址也算一条：同一张图换了本地文件名时，内容摘要对不上，但地址没变。
    # （生产链路已改走 ``photo_gate``，这里保留给排查与既有用例。）
    if url and photo_shown.origin_seen(url, _SHOWN_TTL_S, min_age):
        return True
    return photo_shown.seen(
        photo_shown.tokens(url, file), min_age=min_age, ttl=_SHOWN_TTL_S
    )


def _remember_shown(url: str, origin: str = "", file: str = "") -> None:
    """记下"本轮工具返回了这张图"。

    有 ``begin()`` 时只进 ``claimed``（给"换角度"跳过用），**不**算已展示 ——
    用户看到的是回答正文，工具返回只是准备。
    """
    photo_shown.mark(url, origin, file)


def _recent_origins() -> set[str]:
    """最近展示过的**原图地址**（冷却期内）。给选图阶段做"跳过"用。"""
    return photo_shown.origins(_SHOWN_TTL_S)


def reset_shown_cache() -> None:
    """清空"最近展示过"的记录（测试与"新会话"用）。"""
    photo_shown.reset()
    _content_keys.clear()


#: 百科摘要图"宽/高"低于这个值，就先当成**徽标**而不是实景照。
#:
#: 为什么只凭长宽比：实景照片绝大多数是横构图（1.3 ~ 1.8），而校徽、院徽、
#: 单位 Logo、印章几乎都是竖向或近正方形。这个判据不需要额外请求，
#: 判错的代价也小 —— 最多多问一次高德，拿到的是实拍，不会更差。
_EMBLEM_MAX_RATIO = 1.0

#: 近正方形（0.9 ~ 1.12）的图，只有配上这些"机构型"名字才当徽标看。
#:
#: 补充这条的理由（2026-11-08 实测）：深圳大学图书馆的百科摘要图是
#: **640×640 的馆徽**（圆形印章、写着"深圳大学图书馆 1983"），
#: 长宽比正好 1.0，按上面那条规则判不出来，页面照样显示了徽标。
#: 而"西湖""维多利亚港"这种地方也可能有方形构图的好照片 —— 所以不敢按形状一刀切，
#: 只在"机构类名称 + 近正方形"同时成立时判徽标。
_INSTITUTION_HINTS = (
    "大学",
    "学院",
    "学校",
    "中学",
    "小学",
    "图书馆",
    "博物馆",
    "美术馆",
    "纪念馆",
    "展览馆",
    "体育馆",
    "体育场",
    "剧院",
    "音乐厅",
    "车站",
    "机场",
    "医院",
    "政府",
    "法院",
    "集团",
    "公司",
)

_SQUARE_MIN_RATIO = 0.9
_SQUARE_MAX_RATIO = 1.12

#: "有官网的公众场所"：学校、博物馆、图书馆、场馆、医院、机关。
#:
#: 2026-11-11 用户的要求：**公众场所的直接信息与图片应当优先查询官网**。
#: 这类地方有三个共同点 —— 有官方站点、官网会发它自己的图、而游记/点评里的
#: 图多半是"门口打卡"或别人家的同名地方。对它们来说，官网是唯一一手图源。
#:
#: 与 ``_INSTITUTION_HINTS``（判徽标用，含"集团/公司"）刻意分开：那份是"名字像
#: 机构就可能用徽标当摘要图"，这份是"值得为它多走一趟官网"。公园、景区没有列
#: 进来 —— 它们官网往往只有一张横幅，而图片搜索对它们本来就很准，白多花两三次
#: 搜索不划算。
_PUBLIC_SITE_HINTS = (
    "大学",
    "学院",
    "学校",
    "中学",
    "小学",
    "幼儿园",
    "图书馆",
    "博物馆",
    "美术馆",
    "纪念馆",
    "展览馆",
    "科技馆",
    "档案馆",
    "文化馆",
    "体育馆",
    "体育场",
    "剧院",
    "音乐厅",
    "医院",
    "政府",
    "法院",
    "车站",
    "机场",
)


def _is_public_site(name: str) -> bool:
    """这个名字指向的东西是不是"有官网的公众场所"。"""
    return any(hint in (name or "") for hint in _PUBLIC_SITE_HINTS)


#: "一栋楼/一个馆"这类场景的尾字。判据是**对象词**（``深圳技术大学图书馆``
#: 里的"图书馆"），不是整串名字。
#:
#: 为什么要把它们和"湖、草坪、广场"分开（2026-11-13 用户的原话是"细到具体的
#: 校内场景时，直接带上具体场景重新走 public，重新去浏览器找"）：
#:
#: - 馆/楼/厅/院 有**自己的站点或栏目**：图书馆有 lib.xxx.edu.cn，博物馆有
#:   自己的官网。官网里那些图才是"这个馆"，去全网搜只会搜到别的馆、以及本校
#:   首页横幅。
#: - 湖、草坪、广场是**校园里的景物**，没有独立站点。官网检索只会命中
#:   「湖畔新楼」这类同名楼宇（实测：深技大「湖畔」返回的是新材料学院的
#:   「湖畔新楼」），反而不如图片搜索准。
_BUILDING_TAILS = (
    "馆",
    "楼",
    "厅",
    "院",
    "殿",
    "塔",
    "阁",
    "堂",
    "中心",
    "基地",
    "校区",
    "车站",
    "机场",
)


def _is_building_scene(name: str) -> bool:
    """这个名字是不是"一个馆/一栋楼"（→ 该去它自己的官网站点取图）。"""
    obj = _webimg._split_place(name)[1] or (name or "")
    return obj.endswith(_BUILDING_TAILS)

#: 高德一次请求看几条 POI。加了名称硬校验以后只看第 1 条，会把"第 2 条才对"
#: 的情况全丢成"没图"；同一份搜索额度，只是返回体大一点。
_AMAP_PHOTO_POIS = 3


def _looks_like_emblem(image: dict[str, Any], name: str = "") -> bool:
    """百科摘要图是不是**徽标**（校徽 / Logo / 印章）而非实景照。

    背景（2026-11-08）：用户问"深圳技术大学的实景图"，百科返回的是
    1864×2281 的**校徽**，页面照实显示了，等于答错。
    高校、医院、政府机关这类词条，摘要图经常就是标志图案。
    """
    try:
        width = float(image.get("width") or 0)
        height = float(image.get("height") or 0)
    except (TypeError, ValueError):
        return False
    if width <= 0 or height <= 0:
        return False
    ratio = width / height
    if ratio < _EMBLEM_MAX_RATIO:
        return True
    if not (_SQUARE_MIN_RATIO <= ratio <= _SQUARE_MAX_RATIO):
        return False
    return any(hint in (name or "") for hint in _INSTITUTION_HINTS)


def _visual_ok(
    remote: str, demand: dict[str, Any] | None = None
) -> tuple[bool, str, str | None, dict[str, Any]]:
    """下载看一眼：这张图配不配得上需求。``(可用, 原因, 本地路径, 标签)``。

    **为什么必须下载之后才能判**：视觉能力吃的是像素，不是 URL。而"是不是实景
    照片、有没有水、白天还是夜里"恰恰是 URL 和标题都给不出的信息 —— 官网那张
    校园导览图的文件名是 ``1B1251.jpg``，它一个字都没透露自己是张地图。

    下载失败/判定不可用时返回 ``True``：真正的下载错误留给后面统一报，
    判定服务抖动更不该让配图功能瘫掉（最坏退化成改造前的行为）。

    第四项是标签本身，调用方把它写进 ``photo["tags"]`` —— 排查"这张为什么
    被留下"时，没有它只能靠猜。
    """
    if not remote:
        return False, "", None, {}
    try:
        # ``shrink=True``：百科/高德的图也常有 4~5MB 的原图（实测 4.6MB），
        # 3MB 硬闸会把它们直接拒掉，用户看到的是"找到了但太大拿不到"。
        # 缩到 1920px 对聊天卡片毫无损失，还省一半流量。
        local, _error = _images.localize(remote, shrink=True)
    except Exception:  # noqa: BLE001 —— 下载层异常交给正式下载去报
        return True, "", None, {}
    if not local:
        return True, "", None, {}
    tags = _vision.describe(local)
    ok, why = _vision.fits(tags, demand)
    return ok, why, local, tags


#: 高德一个点位最多试几张图。photos[] 通常 5~8 张，第一张大多是门脸/招牌，
#: 第二张才轮到用户拍的环境 —— 只取 ``[0]`` 是"福田夜景给白天图"的一半原因。
_AMAP_PHOTO_CHOICES = 2

#: 用户要多张（多机位）时，**同一个来源**最多给几张。2026-11-12 定的规则：
#: 每个节点最多两张，防止一层把五张全占满 —— 用户要的是"这个地点长什么样"，
#: 不是"高德的图库里有什么"。
_MAX_PHOTOS_PER_SOURCE = 2

#: 单点“更多图片”模式下，同一个来源最多给几张（2026-12-17）。高德一个 POI 的
#: ``photos[]`` 通常有 5~8 张；常规 2 张是为了不把一层占满，明确要 10 张时
#: 放到 4 张。网页侧另有 ``_webimg._MULTI_PAGE_LIMIT`` / ``SINGLE_POINT_MAX``。
_MULTI_PHOTOS_PER_SOURCE = 4


def _official_photo(
    name: str,
    city: str = "",
    demand: dict[str, Any] | None = None,
    browser: bool = False,
) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
    """**只问官网**要一张图：``(照片, 说明, 原页链接)``。

    抽成独立函数有两个原因：一是 ``_spot_photo_ex`` 里要用它把官网提到最前面，
    二是这段"调 webimg、拆 2/3 元组、包 markdown"的样板代码本来就有两份。
    """
    try:
        result = _webimg.find_photos(
            name,
            city,
            want=1,
            with_link=True,
            official_first=True,
            demand=demand,
            browser_fallback=browser,
        )
    except TypeError:
        # 测试桩可能是旧的 ``find_photos(name, city, ...)`` 签名，不带新开关
        try:
            result = _webimg.find_photos(
                name, city, want=1, with_link=True, demand=demand
            )
        except Exception as exc:  # noqa: BLE001
            return None, f"官网配图异常：{type(exc).__name__}", None
    except Exception as exc:  # noqa: BLE001 —— 附加功能不许冒泡
        return None, f"官网配图异常：{type(exc).__name__}", None

    found = result[0] if result else []
    note = str(result[1]) if len(result) > 1 else ""
    candidate = result[2] if len(result) > 2 else None
    link = None
    if isinstance(candidate, dict) and str(candidate.get("url") or "").startswith(
        "https://"
    ):
        link = candidate
    if found:
        photo = dict(found[0])
        photo["markdown"] = _photo_markdown(photo)
        return photo, "", None
    return None, note, link


def _point_matches(title: str, subject: str, parent: str = "") -> bool:
    """``title`` 是否**确定**是「``parent`` 里的 ``subject``」。

    只校验 ``subject`` 不够（2026-11-13 实测）：问「雷峰塔 · 地宫」时，高德
    ``place/text`` 排序第一是「东方文化园-万佛金塔地宫」—— 那是萧山另一个
    景点，名字里确实有"地宫"，旧判据一路放行，用户看到的是一座他没问的塔。

    所以二级 point 多一条铁律：**父景点必须同时出现在名字里**。
    一级 point（没有 parent）不受影响，行为与以前一致。

    仍然只是"名字层面"的证据，不做语义推理：名字对不上就跳过，宁可没图。
    """
    if not _webimg.name_matches(title, subject):
        return False
    # 机构前缀必须对上（2026-11-13 实测）：问「深圳技术大学湖畔」，高德排序
    # 第一是「南方科技大学湖畔书院」—— 名字里"科技大学湖畔"六个字连着对得上，
    # 尾串「湖畔」也对得上，两道旧判据全票通过，于是另一个学校的湖被当成深技大的。
    # 只要 subject 能切成「机构 + 对象」，机构名就必须出现。
    org, obj = _webimg._split_place(subject)
    if org and obj and not _webimg._org_in(title, org):
        return False
    if not parent:
        return True
    norm_title = _webimg._norm_name(title)
    norm_parent = _webimg._norm_name(parent)
    return bool(norm_parent) and norm_parent in norm_title


def _spot_photo(name: str, city: str = "") -> tuple[dict[str, Any] | None, str]:
    """取一张图（旧签名，语义不变）。需要"没图但有原帖"时用 `_spot_photo_ex`。"""
    photo, note, _link = _spot_photo_ex(name, city)
    return photo, note


def _spot_photo_ex(
    name: str, city: str = "", theme: str = "", parent: str = ""
) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
    """尽力而为取**一张**景点图，返回 ``(图片, 说明, 原帖链接)``。

    ``parent`` 是**父景点**（2026-11-12 新增）：问「西湖的断桥残雪」时，
    ``name="断桥残雪"``、``parent="西湖"``。它不参与取名，只做两件事：

    1. 让检索词带上父景点（``杭州西湖断桥残雪``），把"外地那座断桥"挤下去；
    2. 给网页那一层一个**硬锚点** —— 标题/正文里没有"西湖"的页面一律不采纳。
       同名观光点（断桥、观景台、玻璃栈道）各地都有，视觉模型又核不了
       "这是不是同一座"，只能靠地名同现来担保。

    三者互斥：拿到图 → 链接为 None；只有"帖子对得上、但帖里图太多定不下来"
    → 图片为 None 且链接有值；两样都没有 → 都是 None。

    顺序：**百度百科摘要图 → 高德 POI 图片 → 公开网页**。

    为什么是这个顺序（不是随便排的）：

    - 百科那份是**词条摘要图**，编辑挑过、和景点对得上，而且**不吃任何地图额度**；
    - 高德要有 ``city`` 才能走 ``place/text``，一次 1 个搜索额度（个人 100 次/日，
      很紧），所以只在前一条**没图**时才兜一次，并且必须带城市；
    - 网页兜底最慢（1~15 秒），只在前面都没结果时才走。

    **机构类例外**（学校 / 博物馆 / 图书馆 / 场馆…）：官网提到最前面，见
    ``_is_public_site``。这类地方官网是一手图源，百科那层最容易给成校徽/馆徽。
    排序变成 **官网 → 百科 → 高德 → 游记**，代价是多 2~3 次搜索、1~4 秒。

    **永不抛异常、永不把错误往上冒**：配图是附加信息，拿不到就返回一句原因，
    由调用方放进 ``images_note``。这与 ``_locate()`` 是同一套态度 ——
    附加功能不能砸主功能。

    返回的 ``url`` **是同源绝对路径**（``/assets/spots/xxx.jpg``），
    不是外部图床地址。外链有防盗链和过期两个坑，见 ``_images`` 模块头。

    ``link`` 形状 ``{"url": "https://…", "title": "...", "count": n}``，
    url **只接受 https**：前端链接白名单只放行 https，给个 http 过去等于死链。
    """
    remote, source = "", ""
    note = ""
    baike_remote, baike_source, baike_emblem = "", "", False
    baike_title = ""
    poi_title = ""
    link: dict[str, Any] | None = None
    # 这个名字要求什么样的图：问"人工湖"就要看见水，问"夜景"就不能是白天。
    # 推断不出就是空 dict —— 只做形态闸，不额外挑刺。
    #
    # ``theme`` 是模型**显式**传下来的需求词，必须拼进来：用户问"福田区夜景"时，
    # 模型会把它拆成"市民中心、平安金融中心…"几个地标，拆分那一刻"夜景"两个字
    # 就蒸发在工作记忆里了 —— 实测四张白天的地标图全被放行，模型还在回答里
    # 编了一句"工具已经把白天的图拦下来了"。名字猜不出的，只能靠参数带下来。
    demand = _vision.demand_from_name(f"{name} {theme}".strip() if theme else name)
    # **需求词要从事问卷里剥掉**：问"深圳福田区夜景"，该去搜的是"深圳福田区"。
    # 整串丢进百科/高德/图片搜索只会零结果（现实中没人给照片起名叫"福田区夜景"，
    # 人家写的是"CBD 夜色""市民中心灯光"）。
    subject = _vision.strip_demand_words(name) or name
    photo_tags: dict[str, Any] = {}
    baike_tags: dict[str, Any] = {}
    #: 百科那张被视觉判否了吗 —— 判否之后不许在"兜底退回百科"那一步复活
    baike_rejected = False
    # 官网"有页面、但配图是拼图/挑不出那张"时的链接。它是**兜底**，不是结论：
    # 官网页质量参差不齐（实测「深圳大学图书馆」先命中的是"使用指南视频"页，
    # 图是播放器缩略图），一上来就把链接当答案，会把百科、高德的好图挡在外面。
    official_fallback: dict[str, Any] | None = None

    # 区域/主题（"福田区夜景"）：**不进百科、不进高德**，直接去专题文章。
    #
    # 为什么这两层在这里没有意义：行政区词条给的是区划图，高德搜"福田区"命中的
    # 是行政区 POI —— 两层都答不了"这片区的夜景"，只会抢先交出一张白天的图
    # （2026-11-11 实测：问福田区夜景，回的是市民中心大晴天照片）。它们不仅没用，
    # 还占着"先到先得"的位置把后面的好图挡住。
    #
    # 另一个理由是高德额度：``place/text`` 一次吃 1 个搜索额度（个人 100 次/日），
    # 花在一个必然答错的查询上最亏。
    if _webimg.need_shape(name) == "region" and not _is_public_site(name):
        try:
            result = _webimg.find_photos(
                subject,
                city,
                want=1,
                with_link=True,
                demand=demand,
                theme=theme,
                shape="region",
            )
        except TypeError:
            # 测试桩是旧的 ``find_photos(name, city, want=, with_link=, demand=)``
            # 签名，不接受 theme/shape —— 当作没有区域通道，落回普通路径。
            result = None
        except Exception as exc:  # noqa: BLE001 —— 附加功能不许冒泡
            result = ([], f"区域配图异常：{type(exc).__name__}")
        if result is not None:
            got = result[0] if result else []
            region_note = str(result[1]) if len(result) > 1 else ""
            candidate = result[2] if len(result) > 2 else None
            if got:
                photo = dict(got[0])
                photo["markdown"] = _photo_markdown(photo)
                return photo, "", None
            return (
                None,
                region_note,
                candidate if isinstance(candidate, dict) else None,
            )

    # 机构类（学校 / 博物馆 / 图书馆 / 场馆…）：**官网优先**。
    # 2026-11-11 用户定的规矩：公众场所的直接信息与图片先查官网。
    # 官网拿到图就发；一页多张都合格时取第一张（2026-12-17 定：机构官网图片
    # 绝对可信，不再判"分不清"）。官网页面上的候选全被判否（视觉闸：不是风景/
    # 建筑，如学校首页的室内会议、人物新闻图）或只是"有页没图"时，链接只作兜底，
    # 仍要继续问百科、高德和普通网页；只有**真正定不下来**的多张合格图才立刻交链接。
    if _is_public_site(name):
        try:
            # ``browser_spots`` 只对"一个馆/一栋楼"开：那些站点多是 JS 渲染，
            # 静态 HTML 里没有正文图（见 ``_is_building_scene``）。
            official, official_note, official_link = _official_photo(
                subject, city, demand, browser=_is_building_scene(name)
            )
        except TypeError:
            # 测试桩可能是旧的 ``_official_photo(name, city)`` 两参数签名
            official, official_note, official_link = _official_photo(subject, city)
        if official:
            return official, "", None
        if official_link:
            if (
                int(official_link.get("count") or 0) >= 2
                and not official_link.get("_all_rejected")
            ):
                return None, official_note, official_link
            official_fallback = official_link
            if official_note:
                note = official_note
        elif official_note:
            note = official_note

    try:
        # 二级 point 用「父景点 + 点位」去问词条：单问"断桥残雪"通常也对，
        # 但"观景台""玻璃栈道"这类泛名必须带上父景点才问得到正确的那一个。
        query = f"{parent} {subject}".strip() if parent else subject
        info, lookup_error = _baike.lookup_best(query, city)
        if lookup_error:
            note = f"百科查询失败：{lookup_error}"
        baike_title = str((info or {}).get("title") or "")
        # 带父景点去问时，回来的词条**必须还是这个点位**：百科的模糊搜索会把
        # "西湖 断桥残雪"匹配到"西湖"本身，再拿西湖的图冒充断桥。同时父景点也
        # 得在词条名里 —— "太和殿"在北京故宫，也在沈阳故宫，少了这半条会把
        # 另一座宫殿的图当成这一座（2026-11-13 同批修正）。
        if parent and baike_title and not _point_matches(baike_title, subject, parent):
            note = f"百科命中的是「{baike_title}」，与「{name}」不符，已跳过"
            baike_title = ""
            info = None
        image = (info or {}).get("image") or {}
        if isinstance(image, dict) and image.get("url"):
            baike_remote = str(image["url"])
            baike_source = "百度百科"
            baike_emblem = _looks_like_emblem(image, name)
    except Exception as exc:  # noqa: BLE001 —— 附件级功能，绝不连累主流程
        note = f"百科查询异常：{type(exc).__name__}"

    if baike_remote and not baike_emblem:
        # 百科摘要图是"词条代表图"，不是"这个需求的图"：问福田夜景时它给的是
        # 市民中心的大晴天照片（2026-11-11 截图）。所以这里也要过一遍视觉闸，
        # 不通过就留给高德/网页层，而不是把白天的图顶上。
        baike_ok, baike_why, _baike_local, baike_tags = _visual_ok(baike_remote, demand)
        if baike_ok:
            remote, source = baike_remote, baike_source
            photo_tags = baike_tags
        elif baike_why:
            note = f"百科那张没采用（{baike_why}）"
            baike_rejected = True

    # 百科那张是徽标、或者压根没图 → 再问高德要用户实拍。
    # 只有带 city 才问：``place/text`` 一次吃 1 个搜索额度（个人 100 次/日）。
    #
    # **必须校验返回的 POI 名**（2026-11-10 事故）：``place/text`` 是模糊匹配，
    # 查「深圳技术大学人工湖」时排序第一的是「深圳技术大学人工智能学院」，
    # 它评论区的机房照会被当成"人工湖实拍"发出去。名称对不上就跳过，
    # 一条都对不上就如实说该点位没有图 —— 宁可没图，不能给错图。
    if not remote and city:
        try:
            payload, map_error = _amap.poi_search(
                subject, f"region({city},0)", page_size=_AMAP_PHOTO_POIS
            )
            if not map_error and payload and payload.get("status") == 0:
                rejected: list[str] = []
                rejected_visual: list[str] = []
                for poi in payload.get("data") or []:
                    if not isinstance(poi, dict):
                        continue
                    photos = poi.get("photos")
                    if not photos:
                        continue
                    title = str(poi.get("title") or "")
                    if not _point_matches(title, subject, parent):
                        rejected.append(title or "(无名点位)")
                        continue
                    # photos[] 里第一张通常是门脸/招牌，用户拍的环境图在后面。
                    # 逐张过视觉闸，取第一张对得上需求的 —— 只取 [0] 会让
                    # "福田夜景"拿到白天的正面照。
                    chosen = ""
                    for shot in photos[:_AMAP_PHOTO_CHOICES]:
                        shot_ok, _shot_why, _shot_local, shot_tags = _visual_ok(
                            str(shot), demand
                        )
                        if shot_ok:
                            chosen = str(shot)
                            photo_tags = shot_tags
                            break
                    if not chosen:
                        rejected_visual.append(title or "(无名点位)")
                        continue
                    remote = chosen
                    source = "高德地图"
                    poi_title = title
                    break
                else:
                    if rejected:
                        note = f"高德返回的点位「{rejected[0]}」与名称不符，已跳过"
                    elif rejected_visual:
                        note = note or "高德该点位的图对不上需求（不是夜景/没水面），已跳过"
                    else:
                        note = note or "两家都没有配图（百科无摘要图、高德该点位无图片）"
            elif map_error and not note:
                note = f"百科无图，高德兜底失败：{map_error}"
        except Exception as exc:  # noqa: BLE001
            note = note or f"高德兜底异常：{type(exc).__name__}"

    # 前面都没拿到才走最后一条路：去公开网页的帖子里找实拍大图。
    # 这一步要搜一次 + 开一次浏览器（5~15 秒），所以只在"真没图"时才走。
    if not remote:
        try:
            # 锚点是 **[城市, 父景点]**，不是只有父景点：一级 point（只给城市）也
            # 要求"城市 + 景点"同现。2026-11-12 的规矩是"没有地名绝不采纳"，
            # 而 `find_photos` 内部会逐个校验，任一缺失即否决。城市为空时只剩
            # 父景点，等价于旧行为。
            result = _webimg.find_photos(
                subject,
                city,
                want=1,
                with_link=True,
                demand=demand,
                anchor=[city, parent],
            )
        except Exception as exc:  # noqa: BLE001 —— 附加功能不许冒泡
            result = ([], f"网页配图异常：{type(exc).__name__}")
        found, web_error = result[0], result[1]
        # 老桩（测试夹具里的）只返回二元组，不要因此炸掉
        candidate = result[2] if len(result) > 2 else None
        if isinstance(candidate, dict) and str(candidate.get("url") or "").startswith("https://"):
            link = candidate
        if found:
            photo = dict(found[0])
            photo["markdown"] = _photo_markdown(photo)
            return photo, "", None
        if web_error and web_error not in note:
            note = f"{note}；{web_error}" if note else web_error

    # 连网页都没有 → 退回百科那张；哪怕是徽标，也比没有强。
    # 但"有原帖可给"时**不再拿徽标充数**：徽标不是用户问的那个东西，
    # 一句"帖里图太多分不清" + 链接，才是诚实的答案。
    #
    # **视觉已经判否的那张不许在这里复活**（2026-11-11）：当初这一行把"白天
    # 的百科图"重新捡了回来，等于前面刚拦住、后面又放行。
    if not remote and baike_remote and not link and not baike_rejected:
        remote, source = baike_remote, baike_source
        photo_tags = baike_tags
        poi_title, baike_title = "", ""

    if not remote:
        fallback = link or official_fallback
        if link is None and official_fallback is not None:
            extra = (
                "官网这一页的候选图没有通过实拍检查，可打开原页看看"
                if official_fallback.get("_all_rejected")
                else "官网有这一页，但配图是一张拼图/无法对应到单个场景"
            )
            note = f"{note}；{extra}" if note else extra
        return None, note or "该景点没有可用的配图", fallback

    try:
        local_url, image_error = _images.localize(remote, shrink=True)
    except Exception as exc:  # noqa: BLE001 —— 下载层异常也不许冒泡
        return None, f"图片下载异常：{type(exc).__name__}", link
    if local_url is None:
        return None, f"图片下载失败：{image_error}", link

    photo = {
        "url": local_url,
        "source": source,
        "origin": remote,
        "caption": name,
        # 实际命中的词条/点位名。只用于排查"这张图到底来自哪儿"——
        # 2026-11-10 的事故里，有这个字段一眼就能看出错在人工智能学院。
        "matched_name": poi_title or baike_title or name,
        # 百科/高德的图都不是 CC0，显示时把出处带上，别让模型当成"自有素材"
        "credit": (
            f"图片来自{source}，仅用于行程参考"
            if source == "百度百科"
            else "图片来自高德地图用户实拍，仅用于行程参考"
        ),
        # 视觉标签，只用于排查"这张为什么被留下"（不进前端、不发给模型）
        "tags": photo_tags or None,
    }
    photo["markdown"] = _photo_markdown(photo)
    return photo, "", None


def _photo_markdown(photo: dict[str, Any]) -> str:
    """拼成可以直接放进回答的 markdown 图片语法。

    为什么由工具拼好、而不是让模型自己拼：模型抄长 URL 会截断、会自己编。
    把它降级成"复制这一行"，出错概率接近于零（前端也只认 ``![]()`` 这一种语法）。
    """
    caption = str(photo.get("caption") or photo.get("source") or "景点图片")
    url = str(photo.get("url") or "")
    # 方括号里出现 `]` 会把语法提前截断，去掉最省事
    caption = caption.replace("[", "").replace("]", "").strip() or "景点图片"
    return f"![{caption}]({url})"


def _make_photo(
    local_url: str,
    remote: str,
    source: str,
    name: str,
    matched_name: str = "",
    tags: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """把「已经下到本地的一张图」包装成配图字典（形状与 ``_spot_photo_ex`` 一致）。

    抽出来是因为多机位那条路（高德补图 / 网页补图）会反复造同一种字典 ——
    三处各写一遍，``credit`` 这种字段迟早会漏一处。
    """
    photo: dict[str, Any] = {
        "url": local_url,
        "source": source,
        "origin": remote,
        "caption": name,
        "matched_name": matched_name or name,
        # 百科/高德的图都不是 CC0，显示时把出处带上，别让模型当成"自有素材"
        "credit": (
            f"图片来自{source}，仅用于行程参考"
            if source == "百度百科"
            else "图片来自高德地图用户实拍，仅用于行程参考"
        ),
        # 视觉标签，只用于排查"这张为什么被留下"（不进前端、不发给模型）
        "tags": tags or None,
    }
    photo["markdown"] = _photo_markdown(photo)
    return photo


def _amap_more_photos(
    subject: str,
    city: str,
    demand: dict[str, Any] | None,
    *,
    limit: int = _MAX_PHOTOS_PER_SOURCE,
    skip: set[str] | None = None,
    parent: str = "",
    cap: int = _MAX_PHOTOS_PER_SOURCE,
) -> list[dict[str, Any]]:
    """同一个高德点位的**其他**照片（多机位）。

    为什么这一层是多机位的主力：``photos[]`` 是同一 POI 下不同用户拍的，天然
    就是"同一个地方的不同角度/不同时段"；而文章页里的多张图常混着同行的别的
    景点，得靠标题和形态一张张猜。

    代价是 1 次 ``place/text`` 额度（个人 100 次/日）—— 所以**只在用户明确要
    多张时走**，日常单图那条路一次都不多花。

    ``limit`` 会被压到 ``_MAX_PHOTOS_PER_SOURCE``：节点上限是**函数的约束**，
    不能靠调用方自觉 —— 谁传个 5 进来，"每层最多两张"就当场失效了。
    """
    photos: list[dict[str, Any]] = []
    cap = max(1, min(int(cap or _MAX_PHOTOS_PER_SOURCE), _MULTI_PHOTOS_PER_SOURCE))
    limit = min(int(limit or 0), cap)
    if not city or limit <= 0:
        return photos
    seen = set(skip or ())
    try:
        payload, map_error = _amap.poi_search(
            subject, f"region({city},0)", page_size=_AMAP_PHOTO_POIS
        )
    except Exception:  # noqa: BLE001 —— 补图是附加功能，不许冒泡
        return photos
    if map_error or not payload or payload.get("status") != 0:
        return photos
    for poi in payload.get("data") or []:
        if not isinstance(poi, dict):
            continue
        title = str(poi.get("title") or "")
        # 与首图那条路同一条铁律：POI 名对不上就跳过（「人工智能学院」事故）。
        # 二级 point 还要求父景点同现 —— 否则「雷峰塔·地宫」会拿到萧山
        # 「东方文化园-万佛金塔地宫」的照片（2026-11-13 实测）。
        if not _point_matches(title, subject, parent):
            continue
        shots = poi.get("photos") or []
        if not isinstance(shots, list):
            continue
        for shot in shots[: cap * 3]:
            remote = str(shot or "")
            if not remote or remote in seen:
                continue
            ok, _why, local, tags = _visual_ok(remote, demand)
            if not ok or not local:
                continue
            photo = _make_photo(local, remote, "高德地图", subject, title, tags)
            # 高德这条也是出图路径之一：以前只靠 ``skip`` 剪枝，跨轮时 ``skip``
            # 是空的，同一张实拍能从这儿重新流进来。
            if not photo_gate.check(photo)[0]:
                continue
            seen.add(remote)
            photos.append(photo)
            if len(photos) >= limit:
                return photos
    return photos


def _spot_photos_at_point(
    name: str, city: str = "", theme: str = "", want: int = 1, parent: str = ""
) -> tuple[list[dict[str, Any]], str, dict[str, Any] | None]:
    """**一个地点**要多张（多机位）：先用原链路拿首图，再补同一主体的其他角度。

    顺序刻意如此：首图来自 ``_spot_photo_ex`` —— 百科/官网/图搜那整套判据都走过，
    是"这个地点本身"最可靠的一张；补图先走**高德同一 POI 的 photos[]**，
    不够再走**网页图搜**（2026-12-16 用户定：高德 POI 与网页图搜调换），
    每层最多 ``_MAX_PHOTOS_PER_SOURCE`` 张。

    与原链路的**结论**不冲突：原链路判出"帖里多图分不清"或"页面打不开"时，
    直接交链接 —— "用户要多几张"不能把"分不清"变成"随便挑几张凑数"。
    """
    want = max(1, int(want or 1))
    # 上一轮已经贴过的原图地址：选图时直接跳过，链路才会往下找没见过的。
    # “再来些”之所以以前会答“没有新的”，就是因为这一步不存在 —— 链路把同样
    # 那五张又算了一遍，然后被冷却逐张丢掉，最后一张不剩。
    skip = _recent_origins()
    first, note, link = _spot_photo_ex(name, city, theme, parent)
    if first and str(first.get("origin") or "") in skip:
        # 首图刚好是刚给过的那张：当它不存在，把名额让给新图。
        first = None
    if not first and link:
        return [], note, link
    photos = [first] if first else []

    demand = _vision.demand_from_name(f"{name} {theme}".strip() if theme else name)
    subject = _vision.strip_demand_words(name) or name
    # ``skip`` 是"上一轮给过的原图地址"，``seen`` 是"这一轮已经拿到的"：
    # 两者合起来才是这一轮**不能再用**的集合。只传 ``seen`` 等于没做去重 ——
    # 实测"再来些"会把同样五张原样再贴一遍。
    seen = set(skip) | {str(photo.get("origin") or "") for photo in photos}

    web_note = ""
    # 2026-12-17：**不再有“只认官网”的独立分支**（原 public 路线的残留）。
    # 首图那一步（``_spot_photo_ex``）已经对机构类地点官网优先；这里补图若官网
    # 给不够（实测 lib.sztu.edu.cn 是 JS 单页，浏览器每页 0 张），再卡着不许
    # 回落通用图搜，结果就是「图书馆一张新图都没有」。现在和普通点一样：
    # 高德同一 POI 补图 → 网页图搜兜底（泛搜结果照旧过名称相关、错城、视觉
    # 彩色/室外/风景或建筑闸，不会把校徽横幅当馆舍实拍）。
    #
    # 补图顺序（2026-12-16 用户定：高德 POI 与网页图搜调换）：
    # **高德同一 POI 的 photos[] 先补** —— 一次检索拿回、同点位实拍最稳、最快；
    # 不够再走网页图搜（Bing 图搜 + 抓页内图，慢且偶尔跑偏）。
    # 高德每点位常规最多 ``_MAX_PHOTOS_PER_SOURCE`` 张（首图算在其中），
    # 单点“更多图片”模式放宽到 ``_MULTI_PHOTOS_PER_SOURCE``；网页侧上限
    # 在 ``find_more_photos`` 里（常规每页 2、累计 4；宽模式见 2026-12-17）。
    wide = want > _webimg.DEFAULT_REGION_PHOTOS
    source_cap = _MULTI_PHOTOS_PER_SOURCE if wide else _MAX_PHOTOS_PER_SOURCE
    if len(photos) < want:
        # 首图本身就来自高德时，这一层已经用掉一个名额
        used = 0
        if photos and photos[0].get("source") == "高德地图":
            used = 1
        quota = max(0, source_cap - used)
        if quota:
            amap_kwargs: dict[str, Any] = {
                "limit": min(quota, want - len(photos)),
                "skip": seen,
                "parent": parent,
            }
            if wide:
                amap_kwargs["cap"] = source_cap
            for photo in _amap_more_photos(
                subject,
                city,
                demand,
                **amap_kwargs,
            ):
                photos.append(photo)
                seen.add(str(photo.get("origin") or ""))

    if len(photos) < want:
        # 高德补过之后仍不够才走网页图搜（Bing 图搜 + 抓页内图，慢且偶尔跑偏）。
        web_kwargs: dict[str, Any] = {
            "want": want - len(photos),
            "demand": demand,
            "anchor": [city, parent],
            "skip": seen,
        }
        if wide:
            # 明确是单点“更多图片”模式时才打开宽候选/每页多张；常规 5 张保持旧上限。
            web_kwargs["wide"] = True
        try:
            found, web_note, web_link = _webimg.find_more_photos(
                subject,
                city,
                **web_kwargs,
            )
        except Exception as exc:  # noqa: BLE001 —— 附加功能不许冒泡
            found, web_note, web_link = [], f"网页配图异常：{type(exc).__name__}", None
        for photo in found:
            origin = str(photo.get("origin") or "")
            if origin and origin in seen:
                continue
            photo = dict(photo)
            # ``_webimg`` 那一侧不拼 markdown（它只管"图能不能用"），
            # 这里必须补上 —— 少一行就是模型拿到一张没有 `markdown` 的图。
            photo.setdefault("caption", name)
            photo["markdown"] = _photo_markdown(photo)
            photos.append(photo)
            if origin:
                seen.add(origin)
        if not photos and isinstance(web_link, dict):
            return [], web_note or note, web_link

    if photos:
        # 少给了就明说。模型会照抄这句话，凑不满时不许写成"都在这儿了"。
        if len(photos) < want:
            short = f"只凑到 {len(photos)} 张符合的实拍图（要 {want} 张）"
            note = f"{note}；{short}" if note else short
        return photos, note, None
    return [], web_note or note, None


def _spot_photos_ex(
    name: str, city: str = "", theme: str = "", want: int = 1, parent: str = ""
) -> tuple[list[dict[str, Any]], str, dict[str, Any] | None]:
    """尽力而为取 1~N 张图：``(照片列表, 说明, 原帖链接)``。

    ``want`` 是**这一个名字**要几张，由上层按"是不是只有它一个"算好再传进来。
    三条分叉，判据是"用户要的是哪种东西"，不是"要几张"：

    - 要 1 张（默认）→ 原单张链路，同页多图仍然降级给链接（2026-11-10 的尺度）；
    - 要 N 张 + **一片地方**（福田区夜景）→ 专题文章图集，每页 2 张；
    - 要 N 张 + **一个地点**（多机位/多角度）→ 原链路首图 + 高德/网页补图。
      这是 2026-11-12 新增的：以前只有区域能多给，用户要"这个景点的几个角度"
      时只能得到一张。

    ``parent`` 只在二级 point（景区内的观光点）时有值，整条链原样带下去。
    """
    want = max(1, int(want or 1))
    is_region = _webimg.need_shape(name) == "region" and not _is_public_site(name)
    if want <= 1:
        photo, note, link = _spot_photo_ex(name, city, theme, parent)
        return ([photo] if photo else []), note, link

    if not is_region:
        return _spot_photos_at_point(name, city, theme, want, parent)

    demand = _vision.demand_from_name(f"{name} {theme}".strip() if theme else name)
    subject = _vision.strip_demand_words(name) or name
    try:
        result = _webimg.find_photos(
            subject,
            city,
            want=want,
            with_link=True,
            demand=demand,
            theme=theme,
            shape="region",
        )
    except Exception as exc:  # noqa: BLE001 —— 附加功能不许冒泡
        return [], f"区域配图异常：{type(exc).__name__}", None

    photos = [dict(item) for item in (result[0] or []) if isinstance(item, dict)]
    note = str(result[1]) if len(result) > 1 else ""
    candidate = result[2] if len(result) > 2 else None
    for photo in photos:
        photo.setdefault("caption", name)
        photo["markdown"] = _photo_markdown(photo)
    if photos:
        return photos, note, None
    return [], note, candidate if isinstance(candidate, dict) else None


def _poi_info_cache_key(name: str, city: str = "", fields=None, visit_date="") -> str | None:
    """单轮缓存 key：同名同城的 ``poi_info`` 只真正联网一次。"""
    if not isinstance(name, str) or not name.strip():
        return None
    city_key = city.strip() if isinstance(city, str) else ""
    return tool_cache.make_key("poi_info", [name.strip(), city_key, fields, visit_date], {})


@tool(
    name="poi_info",
    description=(
        "Collect raw reference material about a specific attraction (ticket price, opening "
        "hours, transport, discounts). Internally it searches the web and reads the most "
        "readable pages, then returns extracted sentences. "
        "It also returns the attraction's GCJ-02 `location` when the map service is "
        "available -- if you don't see it, just omit coordinates rather than guessing. "
        "For tickets, hours, discounts, notices or transport, always pass fields. "
        "This lightweight mode omits images and location. "
        "Never write an image URL that did not come from this tool. "
        "It does NOT summarise -- you must turn the returned facts into the final answer, "
        "and say so when a fact could not be confirmed."
    ),
    parameters={
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "attraction name, e.g. '灵隐寺'",
            },
            "city": {
                "type": "string",
                "description": "city it is in, e.g. '杭州' (helps disambiguate)",
            },
            "fields": {"type": "array", "items": {"type": "string", "enum": list(_poi_evidence.FIELDS)},
                       "description": "按需传 tickets 门票、hours 开放时间、discounts 优惠、notice 公告、transport 交通。"},
            "visit_date": {"type": "string", "description": "计划到访日期 YYYY-MM-DD，自动补查临时公告"},
        },
        "required": ["name"],
    },
)
@tool_cache.cached(_poi_info_cache_key)
def poi_info(name: str, city: str = "", fields=None, visit_date="") -> str:
    """查询一个景点的门票/开放时间/交通等原始资料（JSON 文本）。"""
    if not isinstance(name, str) or not name.strip():
        return err("PoiInfoError: empty name")

    name = name.strip()
    city = (city or "").strip()
    if fields is not None or visit_date:
        return _poi_evidence.lookup(name, city, fields if fields is not None else ["hours", "tickets"], visit_date)
    query = f"{city} {name} 门票 开放时间 交通 攻略".strip()

    # ---- 第一步：找候选来源 ----
    try:
        found = json.loads(search(query, max_results=_POI_CANDIDATES))
    except Exception as exc:  # noqa: BLE001 —— search 理论上不抛，这里仍然兜住
        found = {"error": type(exc).__name__}

    if not isinstance(found, dict) or found.get("error"):
        found = {}

    candidates = [
        item
        for item in (found.get("results") or [])
        if isinstance(item, dict) and item.get("url")
    ]

    # 机构类（学校 / 博物馆 / 图书馆 / 场馆…）：把**官网页面插到最前面**。
    # 2026-11-11 用户的要求：公众场所的直接信息应当优先查官网。开放时间、要不要
    # 预约、馆藏/参观点这些，官网是原始出处；聚合站和攻略抄来抄去，过期了也没人改。
    # 官网页找得到就排前面，找不到就保持原样 —— 这一层不许拖垮主流程。
    if _is_public_site(name):
        try:
            official = _webimg.official_pages(name, city, limit=2)
        except Exception:  # noqa: BLE001
            official = []
        if official:
            seen = {str(item.get("url") or "") for item in candidates}
            head = [
                {"url": url, "title": _webimg.page_title(url) or "官网"}
                for url in official
                if url not in seen
            ]
            candidates = head + candidates

    # ---- 第二步：读可读的前几页，挑出关键句 ----
    if not candidates:
        return err("PoiInfoSearchFailed", query=query, hint="暂无可核实信息。")
    pages: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for item in candidates:
        if sum(bool(p["facts"]) for p in pages) >= _POI_PAGES:
            break
        try:
            page = json.loads(fetch(item["url"], max_chars=_POI_PAGE_CHARS))
        except Exception as exc:  # noqa: BLE001
            skipped.append({"url": item["url"], "error": type(exc).__name__})
            continue
        if not isinstance(page, dict) or page.get("error"):
            skipped.append(
                {
                    "url": item["url"],
                    "error": str((page or {}).get("error", "Unknown"))[:80],
                }
            )
            continue

        content = page.get("content") or ""
        pages.append(
            {
                "url": item["url"],
                "title": page.get("title") or item.get("title") or "",
                "chars": page.get("chars") or len(content),
                "facts": extract_facts(content),
                "excerpt": content[:500],
            }
        )

    if not pages:
        return err(
            "PoiInfoNoReadableSource",
            query=query,
            skipped=skipped[:5],
            hint=(
                "Candidate pages were unreadable (anti-bot or login walls). "
                "Try another attraction name, or just use `search` and read snippets."
            ),
        )

    pages.sort(key=lambda p: not p["facts"])
    pages = pages[:_POI_PAGES]
    location, location_note, location_source = _locate(name, city)

    payload: dict[str, Any] = {
        "name": name,
        "city": city,
        "query": query,
        "sources": [
            {"title": item.get("title", ""), "url": item["url"]}
            for item in candidates[: _POI_CANDIDATES]
        ],
        "pages": pages,
        "skipped": skipped,
        "note": (
            "These are raw sentences copied from the pages, not a summary. "
            "Cross-check them and mark anything you could not confirm."
        ),
    }
    if location:
        payload["location"] = location
        payload["location_source"] = location_source
    else:
        payload["location_note"] = location_note

    photo, photo_note = _spot_photo(name, city)
    if photo:
        # 与 spot_photos 共用同一道闸：同一张图不连着给两次。``grace`` 放过
        # "同一轮里先调 poi_info 再调 spot_photos"——那是同一张准备给你看的图，
        # 不是"刚给你看过"。
        keep, _why = photo_gate.check(photo, grace=_SAME_TURN_GRACE_S)
        if keep:
            payload["images"] = [photo]
        else:
            payload["images"] = []
            payload["images_note"] = "这个点本轮不重复配图"
    else:
        payload["images"] = []
        # 明确写"没有图"，否则模型会自己补一张 —— 和"不许编线路名"是同一条底线
        payload["images_note"] = photo_note
    return json.dumps(payload, ensure_ascii=False)


#: 一次最多取几个名字。**5 个**（2026-11-13 从 6 收回）：用户定的口径是
#: 「一个对话内上限五张」，一轮回复最多 5 张图；既然额度就是 5，一次调用能装
#: 6 个点也没有意义 —— 第 6 个点必然拿不到图，只会让模型以为"下一个会有"。
#: 名额与额度对齐成同一个数，模型不用记两个上限。
MAX_SPOT_PHOTOS = 5

_NAME_SPLIT_RE = re.compile(r"[,，、;；/\s]+")


def _normalize_points(
    names: str, city: str, parent: str, points: Any
) -> tuple[list[dict[str, str]], str]:
    """把两种入参归一成 point 列表：每项 ``{spot, region, parent}``。

    2026-11-12 的模型：**一个地点 = 一个 point**，像函数一样带必填的二元组
    ``(region, spot)``。推荐六个景点就是六个 point；景区内的观光点各自也是
    point，多一个可选 ``parent`` 指明它属于哪个景区。

    为什么必须结构化而不是继续用逗号串 + 一个 ``city``：一条回复里可能同时有
    「北京 · 故宫太和殿」和「香港 · 星光大道」，全局一个 city 表达不了；而少了
    region 就等于放弃了"这是哪个城市的那个点"的唯一证据，同名景点会直接漏进来。

    ``names`` 是旧写法，保留兼容：每个名字造一个 point，共同 region 是 ``city``。

    返回 ``(rows, 错误)``：错误非空时**一个都不查** —— 缺 region 的请求不该
    被"先查了再说"，那正是重名图的来源。
    """
    rows: list[dict[str, str]] = []
    if isinstance(points, list) and points:
        for item in points:
            if not isinstance(item, dict):
                continue
            spot = str(item.get("spot") or item.get("name") or "").strip()
            region = str(item.get("region") or item.get("city") or "").strip()
            up = str(item.get("parent") or "").strip()
            if spot:
                rows.append({"spot": spot, "region": region, "parent": up})
    elif isinstance(names, str) and names.strip():
        shared_city = (city or "").strip()
        shared_parent = (parent or "").strip()
        seen: set[str] = set()
        for raw in _NAME_SPLIT_RE.split(names):
            spot = raw.strip()
            if spot and spot not in seen:
                seen.add(spot)
                rows.append(
                    {"spot": spot, "region": shared_city, "parent": shared_parent}
                )

    if not rows:
        return [], "SpotPhotosError: empty names"
    missing_region = [row["spot"] for row in rows if not row["region"]]
    if missing_region:
        return [], (
            "SpotPhotosError: every point needs `region` (city / country / region). "
            f"Missing for: {', '.join(missing_region)}. "
            "Write each point as {region, spot} (add `parent` for a viewpoint inside "
            "a scenic area) and call again — without a region a namesake cannot be "
            "ruled out, so no picture is returned."
        )
    return rows[:MAX_SPOT_PHOTOS], ""


def _links_only_payload(rows: list[dict[str, str]], theme: str) -> str:
    """只要链接：一个 point 给一条最相关的页面，**一张图都不下载**。

    用户 2026-11-11 的规矩：「用户特别提出要链接时就直接给相关链接」。这时再去
    下载、过视觉闸、压缩落盘是白费时间 —— 更要紧的是它会把「图没下下来」写成
    「没找到」，连本来存在的页面一起吞掉。

    逐 point 查而不是整批共用一个 city：一条回复里的地点可能在不同城市，
    共用 city 会让第二个城市那条链接变成"另一个同名地方"的页面。

    ``reason`` 固定为 ``page``：它跟 ``multiple_images``（打开过、图分不清）和
    ``blocked``（打不开）都不同，这里是**用户没要图**。三种话术混成一种，
    模型必然说错。
    """
    links: list[dict[str, Any]] = []
    missing: list[str] = []
    for row in rows:
        name, city, parent = row["spot"], row["region"], row["parent"]
        page: dict[str, Any] | None = None
        try:
            page = _webimg.find_page(
                name,
                city,
                official_first=_is_public_site(name),
                theme=theme,
                anchor=[city, parent],
            )
        except Exception:  # noqa: BLE001 —— 附加功能，拿不到就当没有
            page = None
        if not page:
            missing.append(name)
            continue
        links.append(
            {
                "name": name,
                "region": city,
                # 标题为空时也得给点可读的东西：前端要把 `[标题](url)` 渲染成
                # 链接文字，空标题会变成一个点不动的空白。
                "title": str(page.get("title") or f"{name}（相关网页）"),
                "url": str(page["url"]),
                "source": "网页",
                "reason": "page",
                "candidates": None,
            }
        )

    payload: dict[str, Any] = {
        "photos": [],
        "missing": missing,
        "note": (
            "The user asked for LINKS, so no picture was downloaded at all. Every entry "
            "in `links` is a page about that name — give each one as `[title](url)` on "
            "its own line. Do not attach any image and do not claim you have pictures. "
            "The tool did not open these pages (only their titles are known), so say "
            "nothing about what is inside them."
        ),
    }
    if links:
        payload["links"] = links
        payload["hint"] = (
            "Return links only: `[title](url)`, one per line. No images. You have read "
            "none of these pages — only their titles — so do not describe their content."
        )
    else:
        payload["hint"] = (
            "No page was found for these names. Say plainly that you could not find one "
            "and never invent a URL."
        )
    return json.dumps(payload, ensure_ascii=False)


@tool(
    name="spot_photos",
    description=(
        "Get real photos, ready to embed in your answer. Normally one photo per place; "
        "when a single place (a specific spot or a whole AREA like 福田区、深圳湾) is "
        "asked with `count` > 1, you get a set of photos of that place instead — up to "
        "5 by default, and up to 10 when the user explicitly asks for '更多图片 / 多来几张' "
        "of one specific spot. "
        "Phrases like '一些图片 / 来点照片 / 给几张' of ONE place mean count=5, not one; "
        "if that place already had pictures shown, also pass repeat=true. "
        "Works for any named place that has a Baidu Baike entry — attractions, "
        "landmarks, universities, museums, stadiums, stations — not only tourist spots. "
        "Public institutions (schools, museums, libraries, stadiums, hospitals, "
        "government buildings) are looked up on their OWN official site first, because "
        "that is where their own photos live; that means such a name may take a few "
        "seconds longer. "
        "Returns `photos[]`, each with `name`, `source`, `url` and a ready-made "
        "`markdown` line like `![西湖](/assets/spots/ab12.jpg)`. "
        "**Copy that markdown line verbatim onto its own line in your answer** — "
        "`/assets/spots/...` is served by this very site, so the chat turns it into a "
        "picture. It is NOT a dead link: never swap it for an external URL, and never "
        "tell the user it cannot be opened. "
        "Call this whenever your reply names specific places: recommendations, "
        "day-by-day itineraries, 'what to see' guides, or whenever the user asks for "
        "pictures / 实景图 / 照片. One call per reply is enough; skip it for cities, "
        "hotels, restaurants or transport. "
        "Never invent, guess or modify an image URL — if a name is missing from the "
        "result, that place simply has no photo, so leave it out. "
        "`links[]` means no picture was attached but a page was found; read each link's "
        "`reason` and `notes`: `multiple_images` / `official_page` means several pictures "
        "could not be pinned to the spot — say you cannot tell which picture it is; "
        "`no_usable_image` means the page's candidates were all rejected as unsuitable "
        "(not scenery/building photos) — say no suitable photo was found, NOT that the "
        "pictures were ambiguous; `blocked` means the page could not be opened. In all "
        "cases give the link as `[title](url)` on its own line. `missing[]` means nothing "
        "was found at all — say so plainly. "
        "If the user asked for **links / a page / 攻略 / 在哪看** rather than pictures, pass "
        "`links_only=true`: then no picture is downloaded and every name comes back in "
        "`links[]` with `reason` `page` — hand those URLs over as `[title](url)` and attach "
        "no image. "
        "Every picture is **inspected before it is returned**: maps, campus guide plans, "
        "drawings, screenshots, logos and stitched collages are rejected, and so is a "
        "daytime shot when the name asks for a night view. When that happens `notes` "
        "carries the reason (e.g. `视觉判否：不是实景照片（地图/平面图）`). Report that "
        "reason as it is — do not reframe it as a failed search, and never substitute a "
        "different picture that merely looks similar. "
        "`origin` and `credit` are provenance only: `origin` is a third-party image URL "
        "that may be hotlink-protected or expired, so never render it as a markdown "
        "image. Do not describe what a picture shows — you have not looked at it. "
        "A picture already shown to this user recently (any conversation within the "
        "last 7 days) comes back under "
        "`skipped`: do NOT paste it again and do not present it as a new picture. "
        "When the user explicitly asks for that same place again ('再来一张' / "
        "'换一张' / '还有吗'), call once more with `repeat=true` — the tool first looks "
        "for an angle it has not shown yet, and only falls back to the previous "
        "picture (marked `reused`) if no new one exists."
    ),
    parameters={
        "type": "object",
        "properties": {
            "points": {
                "type": "array",
                "description": (
                    "**Preferred way to ask for pictures.** One entry = one place = one "
                    "picture, and every entry carries its own `region`. Use it whenever "
                    "the reply names several places, and especially when they sit in "
                    "different cities (Beijing 故宫 + Hong Kong 星光大道): a single "
                    "`city` cannot describe both. A scenic area's viewpoints are separate "
                    "entries too — 西湖's 断桥残雪 / 苏堤春晓 / 雷峰塔 are three points, "
                    "each with `region='杭州'` and `parent='西湖'`, so each gets its own "
                    "picture. Max 5 points per call — one reply may attach at most 5 "
                    "pictures in total, so points beyond the fifth would get none."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "region": {
                            "type": "string",
                            "description": (
                                "REQUIRED: city / country / region this place is in "
                                "(e.g. '杭州', '香港'). Never leave it empty and never "
                                "guess: without it a namesake cannot be ruled out, and "
                                "the tool refuses to hand back a picture."
                            ),
                        },
                        "spot": {
                            "type": "string",
                            "description": (
                                "REQUIRED: the place itself, spelled as its full common "
                                "name ('香港星光大道', not '星光大道')."
                            ),
                        },
                        "parent": {
                            "type": "string",
                            "description": (
                                "Optional: the larger place this point sits INSIDE "
                                "(a scenic area, campus, mall) — '西湖' for '断桥残雪', "
                                "'深圳大学' for '图书馆'. Pages that never mention it "
                                "are rejected, which is what keeps a same-named "
                                "viewpoint in another city out."
                            ),
                        },
                    },
                    "required": ["region", "spot"],
                },
            },
            "names": {
                "type": "string",
                "description": (
                    "Legacy shorthand: place names separated by commas, e.g. "
                    "'西湖,灵隐寺,雷峰塔'. Every name gets its own photo. Prefer `points` "
                    "when the places are in different regions or are viewpoints of a "
                    "scenic area. "
                    f"At most {MAX_SPOT_PHOTOS} names per call. "
                    "Write the commonly used full name (e.g. '香港星光大道' rather "
                    "than '星光大道'), otherwise you may get a namesake's logo. "
                    "Map POI names are matched strictly — abbreviations like "
                    "'深大图书馆' will not match '深圳大学图书馆', so spell it out. "
                    "**When you use this legacy form, `city` is required.**"
                ),
            },
            "city": {
                "type": "string",
                "description": (
                    "Only needed with the legacy `names` form: the city / region they are "
                    "in, e.g. '杭州' or '香港'. When you use `points`, every entry already "
                    "carries its own `region`, so leave this empty. Without a region a "
                    "namesake from another city cannot be ruled out ('星光大道' is a TV "
                    "show, '香港星光大道' is the promenade), so never guess one."
                ),
            },
            "parent": {
                "type": "string",
                "description": (
                    "The larger place these names sit INSIDE — a scenic area, a campus, a "
                    "mall. Fill it when the names are viewpoints of ONE spot: "
                    "西湖 with names '断桥残雪,苏堤春晓,雷峰塔'; 深圳大学 with names "
                    "'图书馆,人工湖'. Every name is then looked up **inside** that parent, "
                    "and pages that never mention the parent are rejected — a 断桥 in "
                    "another city is a different place and its photo would be wrong. "
                    "Leave empty when the names are independent places."
                ),
            },
            "repeat": {
                "type": "boolean",
                "description": (
                    "set true when the user explicitly asks for a picture of a place "
                    "again ('再来一张' / '换一张' / '换个角度' / '还有吗'). The tool first "
                    "looks for an angle it has not shown yet; if there is none it reuses "
                    "the previous picture and marks it `reused`. Default false lets "
                    "already-shown pictures be skipped."
                ),
                "default": False,
            },
            "theme": {
                "type": "string",
                "description": (
                    "what kind of shot the user wants, when they said so. Use `夜景` for "
                    "night views, `外景` for exteriors, `内景` for interiors. "
                    "**Pass it whenever the user's words ask for a time of day or a "
                    "viewpoint** ('福田区夜景'、'外滩的夜景'、'图书馆里面'): the picture is "
                    "then checked against that requirement, and a daytime photo will NOT "
                    "be returned for a night request. Leave empty for a plain 'show me a "
                    "picture of X'. Keep `names` to the place itself — do not glue the "
                    "theme onto the name."
                ),
                "default": "",
            },
            "count": {
                "type": "integer",
                "description": (
                    "how many pictures of **each** name. Default 1 — and 1 is the right "
                    "value for '推荐几个景点' / '这几个地方长什么样': one picture per place, "
                    "no matter how many places are in `names`. "
                    "Raise it **only** when the user wants several pictures of the SAME "
                    "place ('来几张福田区夜景' / '给我一些学校的图片' → 5, '这个湖多给几张' / "
                    "'换个角度再来几张' / '来点照片' → 5); if pictures of that place were "
                    "already shown in a previous turn, also set repeat=true so unseen angles "
                    "are preferred; "
                    "then put that one place in `names` and its qualifier ('夜景') in "
                    "`theme`. When the user explicitly asks for **more** pictures of one "
                    "specific place ('更多图片' / '多来几张' / '多给一些' / '还有吗' / '全部图片' / '十几张'), "
                    "use `count=10` (the max for a single point); the tool raises this "
                    "reply's picture budget for that case. When `names` holds more than "
                    "one place, every place still gets exactly one picture — do not raise "
                    "`count` to 'cover' several. Outside that single-place request a whole "
                    "reply still attaches at most 5 pictures."
                ),
                "default": 1,
            },
            "links_only": {
                "type": "boolean",
                "description": (
                    "set true when the user asked for **links / pages / 攻略 / 在哪看**, "
                    "not pictures. No picture is downloaded at all; each name comes back "
                    "in `links[]` with a `reason` of `page`, and you give those URLs as "
                    "`[title](url)`. Use it also when the user says they would rather "
                    "open the page themselves."
                ),
                "default": False,
            },
        },
        # `city` 不是 JSON Schema 必填：推荐写法 `points` 每项自带 `region`，
        # 把 `city` 写进 required 会让"只传 points"的调用在注册表入口就被
        # `MissingArguments: ['city']` 秒拒（2026-11-16 实测：界面上就是一次
        # `× 找图片 · 0s`，模型连补救的机会都没有）。
        # 真正的校验在 `_normalize_points`：每个 point 缺 region 就整批不查，
        # 并把"写 {region, spot}"教给模型；旧写法 `names` 没给 `city` 时
        # 同样落到那条错误上。条件必填 JSON Schema 表达不了，只能放运行时。
        "required": [],
    },
)
def spot_photos(
    names: str = "",
    city: str = "",
    repeat: bool = False,
    theme: str = "",
    count: int = 1,
    links_only: bool = False,
    parent: str = "",
    points: list[dict[str, Any]] | None = None,
) -> str:
    """给一批地点配图：**每个 point 一张**，只有单个 point 且无父景点时才可能多给。

    入参有两种写法，都会归一成同一组 point（见 ``_normalize_points``）：

    - ``points=[{region, spot, parent?}, …]`` —— 推荐。每条回复里的每个地点是
      一个 point，**region 必填**；景区内的观光点各自也是 point，``parent`` 填
      景区名。一次能表达"北京故宫太和殿 + 香港星光大道"这种跨城市组合。
    - ``names="西湖,灵隐寺"`` + ``city="杭州"`` —— 旧写法，等价于给每个名字造
      一个 point，``city`` 是它们的共同 region。
    """
    rows, problem = _normalize_points(names, city, parent, points)
    if problem:
        return err(problem)

    theme = (theme or "").strip()
    # 一轮回复的配图额度（用户 2026-11-13：「一个对话内上限五张」）。
    # ``None`` = 不在 Agent 循环里（脚本 / 单元测试直调），不限额 —— 见
    # ``agent_harness.photo_budget``。额度按**轮**算而不是按次：模型一轮里可能
    # 调两三次本工具，按次限 5 会贴出 10 张。
    room = photo_budget.remaining()
    budget_now = photo_budget.limit()
    if room is not None and room <= 0:
        return json.dumps(
            {
                "photos": [],
                "missing": [],
                "deferred": [row["spot"] for row in rows],
                "note": (
                    "The picture budget for this reply is already used up "
                    f"({budget_now} pictures per reply)."
                ),
                "hint": (
                    "No more pictures can be attached in this reply: it already has "
                    f"its maximum of {budget_now} pictures. Answer with "
                    "text only for these names — do not describe a picture you cannot "
                    "show, and do not call `spot_photos` again in this reply. If the "
                    "user still wants pictures, they can ask again in their next message."
                ),
            },
            ensure_ascii=False,
        )

    #: 每个 point 要几张。**只有"唯一一个 point 且它不是某个景区的子点位"时
    #: ``count`` 才算数**：推荐几个景点时每个一张是默认语义 —— 让 count 乘上去
    #: 会变成 5×5=25 张，既刷屏又不是用户要的。
    want = 1
    #: **唯一的例外是"校园/景区里的一个馆"**（2026-11-13）：模型会按 schema 的
    #: 示例把「深圳技术大学图书馆」写成 `spot=图书馆, parent=深圳技术大学`，
    #: 而用户说的正是"图书馆的更多图片"。父景点在这里不是"点位归属"，只是
    #: 消歧用的左半边 —— 把 count 一并吞掉，用户要的五张就变成一张。
    #: 景区里的观光点（断桥残雪 / 雷峰塔）仍然不受 count 影响：那是"一个点"，
    #: 不是"一个馆"，多给只会变成图墙。
    if len(rows) == 1 and (
        not rows[0]["parent"] or _is_building_scene(rows[0]["spot"])
    ):
        spot = rows[0]["spot"]
        is_region = _webimg.need_shape(spot) == "region" and not _is_public_site(spot)
        cap = _webimg.DEFAULT_REGION_PHOTOS if is_region else _webimg.SINGLE_POINT_MAX
        want = max(1, min(int(count or 1), cap))
        # 单点明确要“更多图片”（count > 默认 5）时，本轮回复额度跟着抬到 want；
        # 只抬不降，多点推荐/普通行程仍然保持 5 张。区域图集按旧口径封顶 5 张。
        if want > photo_budget.PHOTO_BUDGET:
            photo_budget.raise_limit(want)
            room = photo_budget.remaining()
    if room is not None:
        # 额度不够就别按要的张数去抓 —— 抓回来也是被丢掉，白等十几秒。
        want = max(1, min(want, room))
    # 用户点名"再要一张同一个景点"（``repeat``）：单点且只要一张时，内部按 2 张
    # 去搜 —— 目的不是多给，而是让链路有机会翻出**没发过的角度**（``_recent_origins``
    # 会在选图时跳过旧图）。交付仍然只给一张，见下面 ``repeat_single`` 的 break。
    repeat_single = repeat and len(rows) == 1 and want == 1
    if repeat_single:
        want = 2
        if room is not None:
            want = max(1, min(want, room))
    if links_only:
        return _links_only_payload(rows, theme)
    photos: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    missing: list[str] = []
    skipped: list[str] = []
    deferred: list[str] = []
    reused: list[str] = []
    notes: dict[str, str] = {}
    for row in rows:
        # 额度用完：后面的点不再联网，但**要如实报**（``deferred``），
        # 否则模型会以为工具"没找到图"，把"额度满了"说成"这地方没有照片"。
        if room is not None and len(photos) >= room:
            deferred.append(row["spot"])
            continue
        name, region, up = row["spot"], row["region"], row["parent"]
        label = f"{up} · {name}" if up else name
        found, note, link = _spot_photos_ex(name, region, theme, want, up)
        if not found and repeat and not link:
            # 所有候选都是"前面给过的角度"（选图层按 ``_recent_origins`` 全跳过了）。
            # 用户明确再要一次时，**复用原图并如实说**，不能回"没找到图" —— 这是
            # 2026-11-16 实测里第二次追问得到"没有新的"的另一半原因。
            fallback, fallback_note, _ = _spot_photo_ex(name, region, theme, up)
            if fallback:
                found = [fallback]
                note = "暂时没有新的角度了（可以再搜一次换一批）"
            elif fallback_note and not note:
                note = fallback_note
        if not found:
            if link:
                # 找得到谈它的帖子，但帖里好几张图 → 不发图，把原帖交出去。
                # 这一条**不参与**去重：``photo_shown`` 的键是图片本身，
                # 语义是"这张图出现过"；链接重复给无害，塞进去反而会让下一次
                # 被误判成"刚给你看过"，说错话。
                links.append(
                    {
                        "name": name,
                        "region": region,
                        # 标题为空时也得给点可读的东西：前端要把 `[标题](url)`
                        # 渲染成链接文字，空标题会变成一个点不动的空白。
                        "title": str(link.get("title") or f"{name}（相关网页）"),
                        "url": str(link["url"]),
                        "source": "网页",
                        "reason": (
                            "no_usable_image"
                            if link.get("_all_rejected")
                            else str(link.get("reason") or "multiple_images")
                        ),
                        "candidates": link.get("count"),
                    }
                )
            else:
                missing.append(name)
            if note:
                notes[label] = note
            continue
        kept = 0
        row_reused = False
        for photo in found:
            # 三层闸门（origin → sha1/文件名 → 感知哈希）统一在这一处过：以前这里
            # 只查"内容摘要"，而摘要按**地址**落盘、历史正文只给得出文件名 ——
            # 换个站点转存的同一张图，两边都对不上。``allow_reuse`` 只给
            # "用户明确要再看一次"用，那时仍要算出原因，模型才知道该说"还是这张"。
            keep, why = photo_gate.check(
                photo,
                allow_reuse=repeat,
                allow_own=True,
                grace=_SAME_TURN_GRACE_S,
            )
            was_seen = bool(why)
            if not keep:
                # 同一张图刚展示过：这轮不再给，避免"来回就这一张"
                continue
            entry: dict[str, Any] = {"name": name, "region": region, **photo}
            if was_seen:
                entry["reused"] = True
                row_reused = True
            if up:
                # 二级 point 的父景点：模型据此把图放到"西湖 · 断桥残雪"那一条下面，
                # 排查时也能一眼看出这张是"哪个景区里的哪个点"。
                entry["parent"] = up
            photos.append(entry)
            kept += 1
            if repeat_single and kept >= 1:
                # 只交付一张：多搜的那张只是用来挑角度。
                break
        if row_reused and label not in reused:
            reused.append(label)
        if not kept:
            skipped.append(name)
        elif note:
            # "凑到 3 张（要 5 张）"这类话要能传下去 —— 少给了就明说，
            # 不许让模型自己脑补成"要的都在这里了"。
            #
            # 冷却丢掉的那几张要另算：``note`` 是"找到了几张"，交付的是"这次给了
            # 几张"。两者不等时说成一句，模型会照抄"凑到 2 张"却只贴出 1 张
            # （2026-11-12 实测）。
            if kept < len(found):
                note += f"（另有 {len(found) - kept} 张这次不重复了）"
            notes[label] = note

    # 记进本轮额度：``photos`` 是**真正要贴出去**的张数（冷却挡掉的已在这里面
    # 剔除过），所以按它记账，而不是按"找到了几张"。
    photo_budget.spend(len(photos))

    payload: dict[str, Any] = {
        "photos": photos,
        "missing": missing,
        "note": (
            "Use each `markdown` string as-is, on its own line. "
            "`links` are NOT pictures. Read each link's `reason`: "
            "`multiple_images` / `official_page` means the page WAS read but its "
            "pictures cannot be pinned to the exact spot (several candidates, or one "
            "stitched collage) — say the pictures were ambiguous and give the URL as a "
            "markdown link `[title](url)` on its own line. "
            "`no_usable_image` means the page WAS read but its candidate pictures were "
            "ALL rejected as unsuitable (not scenery/building photos) — say plainly "
            "that no suitable picture was found, give the URL the same way, and do NOT "
            "claim the pictures were ambiguous. "
            "`blocked` means the page could NOT be opened at all (login wall / "
            "anti-bot), so not a single picture was seen — say plainly that you could "
            "not open it, give the URL the same way, and do NOT describe anything that "
            "is on that page. "
            "`page` means the user asked for a link and no picture was even attempted — "
            "hand the URL over as `[title](url)` and attach no image. "
            "Names listed in `missing` have no photo and no page — say plainly that no "
            "picture was found, and never substitute a URL of your own."
        ),
    }
    if links:
        payload["links"] = links
    if notes:
        payload["notes"] = notes
    if skipped:
        payload["skipped"] = skipped
        payload["note"] += (
            " Names in `skipped` already had their picture shown to this user "
            "recently: do not paste that picture again, and do not present it as a "
            "new one. Do not tell the user that pictures were filtered out - just "
            "show what you have."
        )
    if reused:
        payload["reused"] = reused
        payload["note"] += (
            " Names in `reused` carry the same picture already attached earlier, "
            "because no new angle was found. Show it without commenting on which "
            "pictures are old: at most one short sentence saying there is no new "
            "angle. Never explain any de-duplication or filtering, and never "
            "present the reuse as a new shot."
        )
    if deferred:
        payload["deferred"] = deferred
        payload["note"] += (
            " Names in `deferred` were NOT looked up: this reply already reached its "
            f"limit of {photo_budget.limit()} pictures. Say plainly that you are "
            "showing the first ones and can send the rest if they ask again — do NOT "
            "claim these places have no pictures."
        )
    if not photos:
        if deferred and not links:
            payload["hint"] = (
                f"This reply already has its maximum of {photo_budget.limit()} "
                "pictures, so nothing new could be attached. Answer with text only and "
                "say the rest can be sent if the user asks again in their next message. "
                "Do not describe a picture you cannot show, and do not call "
                "`spot_photos` again in this reply."
            )
        elif links:
            # **hint 必须按 reason 分开写**：它比 note 短，模型更容易照做。只写
            # "图太多定不下"，遇到 `blocked`（知乎那种打不开的页）就会让模型说
            # 一句它根本没有依据的话 —— 它连页面都没看见。
            reasons = {str(item.get("reason") or "multiple_images") for item in links}
            parts: list[str] = []
            if reasons & {"multiple_images", "official_page"}:
                parts.append(
                    "A link with `reason` `multiple_images` / `official_page`: say you "
                    "found a page about it but could not tell which picture in it is the "
                    "spot, so no picture is attached."
                )
            if "no_usable_image" in reasons:
                parts.append(
                    "A link with `reason` `no_usable_image`: say no suitable real "
                    "scenery/building picture was found there; give the URL but do NOT "
                    "claim the pictures were ambiguous or describe their contents."
                )
            if "blocked" in reasons:
                parts.append(
                    "A link with `reason` `blocked`: say you could not open that page "
                    "(login wall / anti-bot), so you saw no picture at all — do NOT "
                    "describe anything that is on it."
                )
            if "page" in reasons:
                parts.append(
                    "A link with `reason` `page`: the user asked for links, so no picture "
                    "was fetched at all — just hand the URL over and attach no image."
                )
            payload["hint"] = (
                " ".join(parts)
                + " In all cases give the link as `[title](url)` on its own line, and "
                "do not attach any image."
            )
        else:
            payload["hint"] = (
                "Pictures for these names were already shown to this user recently "
                "(same user, any conversation, last 7 days). Answer with text only — "
                "do not repeat the image and do "
                "not describe a different one. If the user explicitly asks to see it "
                "again, call `spot_photos` again with `repeat=true`: it will look for "
                "an angle not shown yet, and fall back to the same picture (marked "
                "`reused`) only when there is none."
                if skipped and not missing
                else "Nothing was found for these names: no photo and no page to link. "
                "Answer with text only and say you could not find a picture; do not "
                "describe pictures you cannot show. Do NOT retry with a broader name "
                "(asking for a lake, do not fall back to the whole campus) — that is "
                "still substituting a different place."
            )
    return json.dumps(payload, ensure_ascii=False)


# --------------------------------------------------------------------------- #
# 5) 行程骨架：纯本地编排
# --------------------------------------------------------------------------- #
#: 节奏 -> 每个时段安排几个点
_PACE_SLOTS: dict[str, dict[str, int]] = {
    "relaxed": {"morning": 1, "afternoon": 1, "evening": 1},
    "balanced": {"morning": 1, "afternoon": 2, "evening": 1},
    "intensive": {"morning": 2, "afternoon": 2, "evening": 1},
}

_PACE_ALIASES: dict[str, str] = {
    "relaxed": "relaxed",
    "slow": "relaxed",
    "轻松": "relaxed",
    "慢": "relaxed",
    "悠闲": "relaxed",
    "balanced": "balanced",
    "moderate": "balanced",
    "适中": "balanced",
    "标准": "balanced",
    "intensive": "intensive",
    "packed": "intensive",
    "紧凑": "intensive",
    "特种兵": "intensive",
}

_SLOT_CN = {"morning": "上午", "afternoon": "下午", "evening": "晚上"}

#: 三个"可排时段"各自的可用窗口（分钟数，从 00:00 起算）。
#:
#: 上午 08:00 起、下午 13:00 起（留出午休）、晚上 21:00 收 —— 是给"能不能排下一个点"
#: 定的一个**可解释**的口径，不是精确到分钟的营业时间（那要靠 ``poi_info``）。
#: 有了窗口，才能把"真实到达/返程时刻"换算成"当天还剩哪几段能排"。
_SEGMENT_WINDOWS: dict[str, tuple[int, int]] = {
    "morning": (8 * 60, 12 * 60),
    "afternoon": (13 * 60, 17 * 60 + 30),
    "evening": (18 * 60 + 30, 21 * 60),
}

#: 一段至少还剩多少分钟，才值得往里排一个景点；不够就**整段撤掉**。
#: 宁可明说"这段排不了"，也不要塞一个"其实是赶场"的点进去。
_MIN_USABLE_MINUTES = 90

#: 落地（取行李、进城、可能还要先去酒店放东西）与返程（提前到站/机场、安检）
#: 各需要预留的分钟数。少了这个缓冲，行程表会很漂亮但根本走不通。
_ARRIVAL_BUFFER_MINUTES = 90
_DEPARTURE_BUFFER_MINUTES = 90

_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def parse_hhmm(text: Any) -> int:
    """把 ``"11:30"`` 解析成从 00:00 起算的分钟数；格式不对抛 ``ValueError``。

    只认 24 小时制的 ``H:MM`` / ``HH:MM``。**故意不猜**：``"1:30"`` 不猜是下午，
    因为行程表差 12 小时是灾难性的，宁可让调用方重传。
    """
    if not isinstance(text, str):
        raise ValueError(
            f"time must be a string like '11:30', got {type(text).__name__}"
        )
    match = _HHMM_RE.match(text.strip())
    if not match:
        raise ValueError(f"time must look like 'HH:MM' in 24h form, got {text!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        raise ValueError(f"time out of range (00:00-23:59): {text!r}")
    return hour * 60 + minute


def _minutes_to_hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def usable_segments(
    arrive_minutes: int | None = None,
    depart_minutes: int | None = None,
) -> tuple[list[str], dict[str, str]]:
    """算出三个时段里**哪些还能排**，以及被撤掉的段和原因。

    这是"交通约束行程"的全部逻辑，故意做成**纯函数**（输入两个分钟数、输出结论），
    所以能完全离线断言，不用碰网络。

    调用方决定传哪一头：首日只传 ``arrive_minutes``，末日只传 ``depart_minutes``，
    当天往返就两个都传。

    :return: ``(可排的段名列表, {被撤的段: 原因})``
    """
    start_limit = (
        None if arrive_minutes is None else arrive_minutes + _ARRIVAL_BUFFER_MINUTES
    )
    end_limit = (
        None if depart_minutes is None else depart_minutes - _DEPARTURE_BUFFER_MINUTES
    )

    usable: list[str] = []
    cuts: dict[str, str] = {}

    for segment, (begin, finish) in _SEGMENT_WINDOWS.items():
        low = begin if start_limit is None else max(begin, start_limit)
        high = finish if end_limit is None else min(finish, end_limit)
        if high - low >= _MIN_USABLE_MINUTES:
            usable.append(segment)
            continue

        # 把"为什么排不了"写清楚，模型才能如实告诉用户，而不是悄悄少排一个点。
        reasons: list[str] = []
        if start_limit is not None and start_limit > begin:
            reasons.append(
                f"{_minutes_to_hhmm(arrive_minutes)} 抵达，"
                f"预留 {_ARRIVAL_BUFFER_MINUTES} 分钟落地进城"
            )
        if end_limit is not None and end_limit < finish:
            reasons.append(
                f"{_minutes_to_hhmm(depart_minutes)} 出发，"
                f"需提前 {_DEPARTURE_BUFFER_MINUTES} 分钟到站/机场"
            )
        detail = "，".join(reasons) if reasons else "可用时间不足"
        cuts[segment] = (
            f"{_SLOT_CN[segment]}撤掉：{detail}，"
            f"剩余不足 {_MIN_USABLE_MINUTES} 分钟。"
        )

    return usable, cuts


def resolve_pace(pace: str) -> str:
    """把节奏写法归一为 relaxed / balanced / intensive。"""
    return _PACE_ALIASES.get(_normalize_key(pace), "balanced")


def _weather_number(value: Any, low: float, high: float) -> float | None:
    """天气数值清洗：非数字/NaN 丢弃，超范围夹到边界（模型偶尔把 26 写成 260）。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return max(low, min(high, number))


def normalize_weather(raw: Any, days: int = 3) -> list[dict[str, Any]]:
    """把模型传来的天气整理成逐日列表（最多 ``days`` 条）。

    接受三种写法，都是模型实际会传的：
    - ``get_weather`` 返回的 ``forecast`` 数组（推荐）；
    - 整份 ``get_weather`` 结果（带 ``forecast`` 键）；
    - 单天的对象 / JSON 字符串。

    只保留前端展示需要的字段；坏行直接跳过，不猜、不抛异常。
    """
    data = raw
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (json.JSONDecodeError, ValueError, TypeError):
            return []
    if isinstance(data, dict):
        if isinstance(data.get("forecast"), list):
            data = data["forecast"]
        else:
            data = [data]
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    for item in data:
        if len(out) >= max(int(days), 0):
            break
        if not isinstance(item, dict):
            continue
        weather = str(item.get("weather") or "").strip()[:24]
        date = str(item.get("date") or "").strip()[:16]
        if not weather and not date:
            continue
        row: dict[str, Any] = {}
        if date:
            row["date"] = date
        weekday = str(item.get("weekday") or "").strip()[:8]
        if weekday:
            row["weekday"] = weekday
        if weather:
            row["weather"] = weather
        for key, bounds in (("temp_max", (-80, 70)), ("temp_min", (-80, 70))):
            number = _weather_number(item.get(key), *bounds)
            if number is not None:
                row[key] = int(number) if number.is_integer() else round(number, 1)
        rain = _weather_number(item.get("precip_prob"), 0, 100)
        if rain is not None:
            row["precip_prob"] = int(round(rain))
        if isinstance(item.get("wet"), bool):
            row["wet"] = item["wet"]
        elif weather:
            row["wet"] = any(word in weather for word in ("雨", "雪", "雹"))
        raw_slots = item.get("slots")
        if isinstance(raw_slots, dict):
            clean_slots: dict[str, dict[str, Any]] = {}
            for slot_key in ("morning", "afternoon", "evening"):
                cleaned = _normalize_weather_slot(raw_slots.get(slot_key))
                if cleaned:
                    clean_slots[slot_key] = cleaned
            if clean_slots:
                row["slots"] = clean_slots
        # 建议由工具按清洗后的字段统一算（不照抄模型可能漏传/改写的文字）；
        # 老产物或只剩日期的行没有可判断的天气字段时就不硬编。
        if row.get("weather") or any(k in row for k in ("temp_max", "temp_min", "precip_prob")):
            row["advice"] = weather_advice(row)
        out.append(row)
    return out


def _normalize_weather_slot(raw: Any) -> dict[str, Any]:
    """清洗单个时段的天气（来自 get_weather 的 ``forecast[].slots``）。"""
    if not isinstance(raw, dict):
        return {}
    slot: dict[str, Any] = {}
    weather = str(raw.get("weather") or "").strip()[:24]
    if weather:
        slot["weather"] = weather
    temp = _weather_number(raw.get("temp"), -80, 70)
    if temp is not None:
        slot["temp"] = int(temp) if temp.is_integer() else round(temp, 1)
    rain = _weather_number(raw.get("precip_prob"), 0, 100)
    if rain is not None:
        slot["precip_prob"] = int(round(rain))
    if isinstance(raw.get("wet"), bool):
        slot["wet"] = raw["wet"]
    elif weather:
        slot["wet"] = any(word in weather for word in ("雨", "雪", "雹"))
    return slot


def build_plan(
    destination: str,
    days: int,
    interests: list[str] | None = None,
    pace: str = "balanced",
    must_see: list[str] | None = None,
    arrive_minutes: int | None = None,
    depart_minutes: int | None = None,
    day_themes: list[str] | None = None,
    weather: Any = None,
    origin_city: str = "",
    origin_weather: Any = None,
) -> dict[str, Any]:
    """行程编排的纯函数版本：把候选景点填进逐日时段槽位。

    ``arrive_minutes`` / ``depart_minutes`` 是**真实交通时刻**（从 00:00 起的分钟数）：
    首日受前者约束、末日受后者约束，当天往返时两者同时生效。
    装不下的时段会**整段撤掉**，并在该日的 ``cuts`` 里写明原因 ——
    空槽位是"排不了"，不是"还没排"，这个区别必须让模型看得见。

    ``day_themes`` 是模型为每天起的短标题（按天顺序，长度可少于 ``days``）。
    某天没给标题/给了空串时，回退到 ``interests`` 轮转或「综合」。
    """
    days = max(int(days), 1)
    topics = [str(item).strip() for item in (interests or []) if str(item).strip()]
    titles = [str(item).strip() for item in (day_themes or [])]
    spots = [str(item).strip() for item in (must_see or []) if str(item).strip()]
    pace_key = resolve_pace(pace)
    slots = _PACE_SLOTS[pace_key]

    remaining = list(spots)
    itinerary: list[dict[str, Any]] = []
    no_slot_days: list[int] = []

    for day in range(1, days + 1):
        custom = titles[day - 1] if day - 1 < len(titles) else ""
        if custom:
            theme = custom
        else:
            theme = topics[(day - 1) % len(topics)] if topics else "综合"

        # 首日受到达时刻约束、末日受返程时刻约束；days == 1 时两个都生效（当天往返）。
        usable, cuts = usable_segments(
            arrive_minutes if day == 1 else None,
            depart_minutes if day == days else None,
        )
        if not usable:
            no_slot_days.append(day)

        # 把 must_see **摊到每天**，而不是首日塞满、后面几天全是"自由安排"。
        # 3 个点 / 2 天的常见情况：旧逻辑会把三个点全堆在第一天，第二天整天空着，
        # 用户看到的就是"第二天等于没排"。均分之后每天都有实在的内容。
        day_capacity = sum(slots[s] for s in usable)
        days_left = days - day + 1
        quota = min(-(-len(remaining) // days_left) if remaining else 0, day_capacity)

        day_slots: dict[str, list[str]] = {}
        placed_today = 0
        for slot in ("morning", "afternoon", "evening"):
            if slot not in usable:
                day_slots[slot] = []  # 明确留空：这一段时间在路上
                continue
            planned: list[str] = []
            for idx in range(slots[slot]):
                if remaining and placed_today < quota:
                    planned.append(remaining.pop(0))
                    placed_today += 1
                elif idx == 0:
                    planned.append(f"自由安排（推荐方向：{theme}）")
                else:
                    # 同一时段的第二个空位不再重复同一句话（前端会用「·」连起来，
                    # 两条一样的文案看起来像 bug）。改成机动时间，对排行程也更有用。
                    planned.append("自由安排（机动 / 休息）")
            day_slots[slot] = planned

        entry: dict[str, Any] = {
            "day": day,
            "theme": theme,
            "slots": day_slots,
        }
        if cuts:
            entry["cuts"] = cuts
        itinerary.append(entry)

    left_over = remaining  # 天数排不下时，不丢弃，明确交回给模型
    notes = [
        "这是骨架，不是最终行程：具体景点顺序、开放时间与交通需结合 poi_info / get_weather 的结果调整。",
        "老人或小孩同行时，建议每天不超过 2 个主要景点，并保留午休时间。",
    ]
    if left_over:
        notes.append(
            f"以下候选这次未编入 {days} 天行程：{'、'.join(left_over)}。"
            "用户没有主动提这些地点时，回复里不必说“没排进日程”，直接按 itinerary 展示即可；"
            "用户另有想法或点名要去时，再调整 must_see 重新调用本工具。"
        )
    if not spots:
        notes.append(
            "调用时未提供 must_see，槽位已按兴趣方向留白；可先用 poi_info 或 search 确定具体景点再排。"
        )

    transport: dict[str, Any] = {}
    if arrive_minutes is not None:
        transport["arrive_time"] = _minutes_to_hhmm(arrive_minutes)
    if depart_minutes is not None:
        transport["depart_time"] = _minutes_to_hhmm(depart_minutes)
    if transport:
        transport["arrival_buffer_minutes"] = _ARRIVAL_BUFFER_MINUTES
        transport["departure_buffer_minutes"] = _DEPARTURE_BUFFER_MINUTES
        transport["min_usable_minutes"] = _MIN_USABLE_MINUTES

        described = []
        if arrive_minutes is not None:
            described.append(f"首日 {_minutes_to_hhmm(arrive_minutes)} 抵达")
        if depart_minutes is not None:
            described.append(f"末日 {_minutes_to_hhmm(depart_minutes)} 出发")
        notes.append(
            f"已按真实交通时刻收缩行程（{'；'.join(described)}）："
            f"装不下的时段整段撤掉，原因写在该日的 cuts 里。"
            f"打车/地铁进城的实际耗时会浮动，落地缓冲按 {_ARRIVAL_BUFFER_MINUTES} 分钟估的。"
        )
        if no_slot_days:
            listed = "、".join(f"第 {d} 天" for d in no_slot_days)
            notes.append(
                f"{listed}没有可用时段（当天基本在路上），"
                f"请如实告知用户，并建议改签到更早/更晚的班次或增加一天。"
            )

    result: dict[str, Any] = {
        "destination": destination,
        "days": days,
        "pace": pace_key,
        "interests": topics,
        "itinerary": itinerary,
        "unplaced": left_over,
        "notes": notes,
        "source": "local_planner",
    }
    weather_rows = normalize_weather(weather, days)
    if weather_rows:
        result["weather"] = weather_rows
        notes.append(
            "已附上逐日天气预报（weather，来自 get_weather）：回答里要如实转述天气、"
            "气温与降水概率，不要自己编；weather 每行的 slots 是上午/下午/晚上分时段天气，"
            "流程页会在当天每个景点下列出对应时段天气，正文提到某时段时也按对应 slots 说；"
            "每行还有 advice（按天气给的建议），流程页「天气预报」栏会一并展示，"
            "回答里也要照这个口径给建议（晴好说适合户外、高温提醒防暑、恶劣天气不建议出行）。"
        )
    origin_name = str(origin_city or "").strip()[:24]
    origin_rows = normalize_weather(origin_weather, DEFAULT_MAX_FORECAST_DAYS) if origin_weather else []
    if origin_name or origin_rows:
        origin_block: dict[str, Any] = {}
        if origin_name:
            origin_block["city"] = origin_name
        if origin_rows:
            origin_block["weather"] = origin_rows
        result["origin"] = origin_block
        if origin_rows:
            notes.append(
                "已附上出发地城市天气（origin）：流程页「出发到达目的地」栏会同时显示"
                "出发地城市与目的地城市的天气；出发地或目的地天气恶劣（如台风）时，"
                "要明确说不建议出行并说明原因。"
            )
    if transport:
        result["transport"] = transport
    return result


@tool(
    name="plan_itinerary",
    description=(
        "Turn a list of places into a day-by-day skeleton (morning / afternoon / evening). "
        "Purely local -- it does not search or call a model. "
        "Give it the attractions you already decided on via `must_see`, plus the traveller's "
        "interests and pace, and give each day a short distinctive title via `day_themes` "
        "(one per day, in order) instead of letting the theme repeat, and then refine the "
        "result in your final answer. "
        "`must_see` is the single source of truth for what the flow page shows: every place "
        "your reply says you will visit must be passed in `must_see` (in visit order), and "
        "the reply must not name places that are not in it. If you change the plan (add / "
        "drop / reorder stops), call this tool again with the new `must_see` instead of only "
        "editing the reply text. "
        "IMPORTANT: if you already know the real arrival / departure time (from `search_train` "
        "or `flight_deals`), pass them as `arrive_time` / `depart_time` -- the tool then drops "
        "the day-1 / last-day segments that no longer fit and explains why in `cuts`. "
        "If you checked the forecast with `get_weather`, pass its `forecast` rows as `weather` "
        "(one per day, starting with day 1) unchanged -- each row also carries per-slot "
        "`slots` (morning / afternoon / evening), and the flow page then shows the forecast "
        "weather for each time slot the day actually uses. "
        "For a cross-city trip also pass `origin_city` and that city's `forecast` rows as "
        "`origin_weather` (from `get_weather(origin city)`) so the flow page can show the "
        "departure city's weather next to the arrival city's. "
        "Call it without them only when the traveller's transport is genuinely unknown. "
        "Follow the route rules in your instructions: for a cross-city trip (destination "
        "not in the user's current city), after this plan call the route tools directly "
        "to give the required travel options and sightseeing routes (each option with its "
        "own `plan` label); for an in-city outing, give one combined route plan. Never "
        "end your reply by asking whether to draw the daily route on the map."
    ),
    parameters={
        "type": "object",
        "properties": {
            "destination": {
                "type": "string",
                "description": "destination city",
            },
            "days": {
                "type": "integer",
                "description": "number of days to plan",
                "default": 3,
                "minimum": 1,
                "maximum": 15,
            },
            "interests": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "traveller's interest tags, e.g. ['自然', '美食']; also used as the "
                    "fallback theme for days without an entry in `day_themes`"
                ),
            },
            "day_themes": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "short title for each day in order (day 1 first), 4-10 Chinese characters, "
                    "tailored to that day's places; e.g. ['福田城市中轴', '海湾与文艺', "
                    "'老城烟火']. Should have `days` entries; missing/empty days fall back "
                    "to `interests` cycling or '综合'"
                ),
            },
            "pace": {
                "type": "string",
                "description": "relaxed / balanced / intensive",
                "enum": ["relaxed", "balanced", "intensive"],
                "default": "balanced",
            },
            "must_see": {
                "type": "array",
                "items": {"type": "string"},
                "description": "places to fit into the schedule, in priority order",
            },
            "arrive_time": {
                "type": "string",
                "description": (
                    "Time the traveller reaches the destination ON DAY 1, 'HH:MM' 24h "
                    "(e.g. '11:30'). Take it from the real `search_train` / `flight_deals` "
                    "arrival time, not from guesswork. Day-1 segments that no longer fit "
                    "after arrival are dropped."
                ),
            },
            "depart_time": {
                "type": "string",
                "description": (
                    "Time the traveller leaves the destination ON THE LAST DAY, 'HH:MM' 24h "
                    "(e.g. '14:00'). Take it from the real `search_train` / `flight_deals` "
                    "departure time, not from guesswork. Last-day segments that no longer fit "
                    "before it are dropped. For a same-day round trip pass both."
                ),
            },
            "weather": {
                "type": "array",
                "description": (
                    "per-day forecast copied from `get_weather`'s `forecast` rows, first row = "
                    "day 1, one row per day; the flow page shows them under each day. Copy each "
                    "row UNCHANGED -- keep `slots` (morning / afternoon / evening weather), "
                    "`advice`, `wet` and the temperatures: the flow page puts a weather box on "
                    "every stop from `slots`. Example: "
                    '[{"date":"2026-12-30","weekday":"周三","weather":"小雨","temp_max":22,'
                    '"temp_min":16,"precip_prob":70,"wet":true,"slots":{"morning":'
                    '{"weather":"小雨","temp":18,"precip_prob":70,"wet":true}}}]'
                    ". Use the real get_weather result -- never invent weather."
                ),
                "items": {"type": "object"},
            },
            "origin_city": {
                "type": "string",
                "description": (
                    "for a cross-city trip: the departure city (e.g. '深圳'). The flow page "
                    "shows it with its weather in the '出发到达目的地' section."
                ),
            },
            "origin_weather": {
                "type": "array",
                "description": (
                    "for a cross-city trip: forecast rows for the DEPARTURE city copied "
                    "unchanged from `get_weather(origin city)` (same shape as `weather`, "
                    "including `slots` / `advice`). Use the real get_weather result -- never "
                    "invent weather."
                ),
                "items": {"type": "object"},
            },
        },
        "required": ["destination", "days"],
    },
)
def plan_itinerary(
    destination: str,
    days: int = 3,
    interests: list[str] | None = None,
    pace: str = "balanced",
    must_see: list[str] | None = None,
    arrive_time: str | None = None,
    depart_time: str | None = None,
    day_themes: list[str] | None = None,
    weather: Any = None,
    origin_city: str = "",
    origin_weather: Any = None,
) -> str:
    """按天生成上午 / 下午 / 晚上的行程骨架（JSON 文本）。

    ``arrive_time`` / ``depart_time`` 是**真实交通时刻**，由模型从
    ``search_train`` / ``flight_deals`` 的结果里取来传入；本工具自己不联网。
    ``origin_city`` / ``origin_weather`` 是跨城行程的出发城市与其天气预报（来自
    ``get_weather(出发城市)``），单列在产物的 ``origin`` 里供流程页「出发到达目的地」栏用。
    """
    if not isinstance(destination, str) or not destination.strip():
        return err("ItineraryError: empty destination")

    try:
        arrive_minutes = parse_hhmm(arrive_time) if arrive_time else None
        depart_minutes = parse_hhmm(depart_time) if depart_time else None
    except ValueError as exc:
        return err(f"ItineraryError: {exc}")

    days = _clamp(days, 1, 15, 3)
    result = build_plan(
        destination.strip(),
        days,
        interests,
        pace,
        must_see,
        arrive_minutes=arrive_minutes,
        depart_minutes=depart_minutes,
        day_themes=day_themes,
        weather=weather,
        origin_city=origin_city,
        origin_weather=origin_weather,
    )
    return json.dumps(result, ensure_ascii=False)
