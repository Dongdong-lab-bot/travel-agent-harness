"""``search_live_flights`` / ``search_live_hotels``：个人自用的公开页实时价格读取。

定位（2026-12-18 用户选定）：**第三方案 —— 本地可见浏览器自动化**。

- 机票：携程公开国内航班列表页（``flights.ctrip.com``），真实浏览器打开并读取
  页面已经展示的航班号、航司、起降时刻/机场、页面起价；不改价、不绕验证码、
  不登录抓取用户隐私数据。
- 酒店：Trip.com 中文酒店搜索公开页（``hk.trip.com``），优先读服务端返回的
  公开 HTML，页面没给酒店卡片时再打开同一个可见浏览器兜底；读取真实店名、
  房型页面展示的每晚价、连住含税总价。

这不是官方 API：页面结构/风控/价格展示随时可能变，所以工具**只返回本轮页面
真实展示的内容**，同时带 ``source_url``、``fetched_at``、``price_note`` 和
``is_live: true``。拿不到就明确报错或给空结果，绝不编一个价格。

浏览器配置（仅个人本机使用）：

- 需要 ``pip install -r requirements-web.txt``（含 Playwright），并装有
  Chrome / Edge。这里用**有头**浏览器，因为携程对无头自动化会返回空壳页；
  运行搜索时桌面会短暂弹出一个浏览器窗口，属于正常现象。
- 浏览器资料保存在 ``data/live_price_profile/``，临时目录在
  ``data/live_price_tmp/``，均被 ``.gitignore`` 忽略。首次遇到登录/验证时，
  可在弹出的窗口里手动完成（验证码不做任何绕过），之后可能靠该资料复用。
- 工具不执行下单、支付，也不保存账号密码；请遵守站点条款，仅个人低频使用。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import requests
from bs4 import BeautifulSoup

from agent_harness import tool_cache
from agent_harness.cancellation import checkpoint
from agent_harness.registry import tool
from agent_harness.tools import fetch_js
from agent_harness.tools._http import USER_AGENT, clamp_int, err

try:
    from opencc import OpenCC
except ImportError:  # 旧环境没有 opencc 时仍可做同字形比较
    _opencc_t2s = None
else:
    _opencc_t2s = OpenCC("t2s")

__all__ = [
    "search_live_flights",
    "search_live_hotels",
    "parse_ctrip_flights_html",
    "parse_trip_hotels_html",
    "resolve_airport_code",
    "resolve_hotel_city_id",
    "FLIGHT_SOURCE_URL",
    "HOTEL_HOST",
]

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_PROFILE_DIR = _PROJECT_ROOT / "data" / "live_price_profile"
_TEMP_DIR = _PROJECT_ROOT / "data" / "live_price_tmp"
_CITY_IDS_PATH = Path(__file__).with_name("_live_price_cities.json")
_DYNAMIC_CITY_IDS_PATH = _PROJECT_ROOT / "data" / "live_price_city_ids_dynamic.json"
_BROWSER_LOCK = threading.RLock()
_TZ_CN = timezone(timedelta(hours=8))

FLIGHT_SOURCE_URL = "https://flights.ctrip.com/online/list/oneway-{origin}-{destination}"
HOTEL_HOST = "hk.trip.com"
_KEYWORD_API_URL = f"https://{HOTEL_HOST}/restapi/soa2/34951/getHotelKeywords"

#: 用户输入的中文城市/地区名（含常见别名）→ 机场/城市 IATA 三字码。
#: Ctrip 的国内航班列表 URL 接受城市三字码（BJS/SHA/CTU…）或机场三字码。
#: 不在表里的城市请直接传三字码（如 SZX/HGH），不靠猜。
_AIRPORT_CODES: dict[str, str] = {
    "北京": "BJS", "北京市": "BJS", "上海": "SHA", "上海市": "SHA",
    "广州": "CAN", "广州市": "CAN", "深圳": "SZX", "深圳市": "SZX",
    "杭州": "HGH", "杭州市": "HGH", "成都": "CTU", "成都市": "CTU",
    "重庆": "CKG", "重庆市": "CKG", "西安": "XIY", "西安市": "XIY",
    "南京": "NKG", "南京市": "NKG", "武汉": "WUH", "武汉市": "WUH",
    "长沙": "CSX", "长沙市": "CSX", "厦门": "XMN", "厦门市": "XMN",
    "青岛": "TAO", "青岛市": "TAO", "天津": "TSN", "天津市": "TSN",
    "郑州": "CGO", "郑州市": "CGO", "济南": "TNA", "济南市": "TNA",
    "昆明": "KMG", "昆明市": "KMG", "三亚": "SYX", "三亚市": "SYX",
    "海口": "HAK", "海口市": "HAK", "福州": "FOC", "福州市": "FOC",
    "宁波": "NGB", "宁波市": "NGB", "无锡": "WUX", "无锡市": "WUX",
    "温州": "WNZ", "温州市": "WNZ", "珠海": "ZUH", "珠海市": "ZUH",
    "惠州": "HUZ", "惠州市": "HUZ", "汕头": "SWA", "汕头市": "SWA",
    "湛江": "ZHA", "湛江市": "ZHA", "佛山": "FUO", "佛山市": "FUO",
    "南宁": "NNG", "南宁市": "NNG", "桂林": "KWL", "桂林市": "KWL",
    "贵阳": "KWE", "贵阳市": "KWE", "兰州": "LHW", "兰州市": "LHW",
    "西宁": "XNN", "西宁市": "XNN", "银川": "INC", "银川市": "INC",
    "乌鲁木齐": "URC", "乌鲁木齐市": "URC", "拉萨": "LXA", "拉萨市": "LXA",
    "呼和浩特": "HET", "呼和浩特市": "HET", "哈尔滨": "HRB", "哈尔滨市": "HRB",
    "长春": "CGQ", "长春市": "CGQ", "沈阳": "SHE", "沈阳市": "SHE",
    "大连": "DLC", "大连市": "DLC", "石家庄": "SJW", "石家庄市": "SJW",
    "太原": "TYN", "太原市": "TYN", "合肥": "HFE", "合肥市": "HFE",
    "南昌": "KHN", "南昌市": "KHN", "张家界": "DYG", "张家界市": "DYG",
    "黄山": "TXN", "黄山市": "TXN", "洛阳": "LYA", "洛阳市": "LYA",
    "大同": "DAT", "大同市": "DAT", "丽江": "LJG", "丽江市": "LJG",
    "大理": "DLU", "大理市": "DLU", "西双版纳": "JHG", "西双版纳傣族自治州": "JHG",
    "泉州": "JJN", "泉州市": "JJN", "扬州": "YTY", "扬州市": "YTY",
    "常州": "CZX", "常州市": "CZX", "徐州": "XUZ", "徐州市": "XUZ",
    "南通": "NTG", "南通市": "NTG", "常州": "CZX", "金华": "YIW",
    "台州": "HYN", "台州市": "HYN", "舟山": "HSN", "舟山市": "HSN",
    "九江": "JIU", "九江市": "JIU", "景德镇": "JDZ", "景德镇市": "JDZ",
    "烟台": "YNT", "烟台市": "YNT", "威海": "WEH", "威海市": "WEH",
    "潍坊": "WEF", "潍坊市": "WEF", "临沂": "LYI", "临沂市": "LYI",
    "唐山": "TVS", "唐山市": "TVS", "秦皇岛": "BPE", "秦皇岛市": "BPE",
    "呼伦贝尔": "HLD", "呼伦贝尔市": "HLD", "延吉": "YNJ", "延吉市": "YNJ",
    "吉林": "JIL", "吉林市": "JIL", "丹东": "DDG", "丹东市": "DDG",
    "敦煌": "DNH", "敦煌市": "DNH", "喀什": "KHG", "喀什市": "KHG",
    "香港": "HKG", "香港特别行政区": "HKG", "澳门": "MFM", "澳门特别行政区": "MFM",
    "台北": "TPE", "台北市": "TPE", "高雄": "KHH", "高雄市": "KHH",
    "东京": "TYO", "大阪": "OSA", "京都": "OSA", "首尔": "SEL",
    "釜山": "PUS", "济州": "CJU", "济州市": "CJU", "曼谷": "BKK",
    "清迈": "CNX", "普吉岛": "HKT", "新加坡": "SIN", "吉隆坡": "KUL",
    "巴厘岛": "DPS", "马尼拉": "MNL", "河内": "HAN", "胡志明市": "SGN",
    "悉尼": "SYD", "墨尔本": "MEL", "伦敦": "LON", "巴黎": "PAR",
    "罗马": "ROM", "米兰": "MIL", "巴塞罗那": "BCN", "马德里": "MAD",
    "法兰克福": "FRA", "阿姆斯特丹": "AMS", "苏黎世": "ZRH", "纽约": "NYC",
    "洛杉矶": "LAX", "旧金山": "SFO", "温哥华": "YVR", "迪拜": "DXB",
}

_IATA_RE = re.compile(r"^[A-Za-z]{3}$")
_FLIGHT_NUMBER_RE = re.compile(r"\b[A-Z0-9]{2}\d{3,4}\b")
_TIME_RE = re.compile(r"\b(\d{1,2}):(\d{2})\b")
_YUAN_PRICE_RE = re.compile(r"[\u00a5￥]\s*([0-9][0-9,]*)")
_CNY_PRICE_RE = re.compile(r"(?:CNY|RMB)\s*([0-9][0-9,]*)", re.I)
_HOTEL_TOTAL_RE = re.compile(
    r"(?:Total price|總額|总额|總價|总价)\s*(?:[（(][^()（）]{1,40}[）)])?"
    r"\s*[:：]\s*(?:CNY|RMB)?\s*([0-9][0-9,]*)",
    re.I,
)
_BLOCKED_HINTS = (
    # 注意：不能单凭“验证码”三个字判拦截 —— 携程正常页脚就有“验证码登录”，
    # 会把“没有航班/正常登录入口”误判成验证码页。只认更具体的验证措辞。
    "安全验证",
    "访问验证",
    "人机验证",
    "滑動驗證",
    "滑动验证",
    "whaleguard",
    "Challenge Validation",
    "Access Denied",
)


def _load_hotel_city_ids() -> dict[str, int]:
    try:
        raw = json.loads(_CITY_IDS_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 —— 数据文件缺失时只影响城市名解析，工具会明确报错
        return {}
    out: dict[str, int] = {}
    for key, value in raw.items():
        try:
            out[str(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return out


_HOTEL_CITY_IDS: dict[str, int] = _load_hotel_city_ids()


def _clean_text(value: Any) -> str:
    return " ".join(str(value or "").replace("\xa0", " ").split())


def _to_simplified(value: Any) -> str:
    """Trip.com 的香港站（hk.trip.com）会把店名渲染成繁体（如「玩具總動員酒店」）。

    页面请求虽然带了 ``locale=zh-CN``，站点仍按 ``zh-HK`` 返回繁体；这里统一转成简体，
    带 near 时最终店名还会优先换成腾讯地图同名 POI 的规范名（见 ``_prefer_map_names``）。
    没装 opencc 的旧环境退回原文，至少不报错。
    """
    text = _clean_text(value)
    if text and _opencc_t2s is not None:
        text = _opencc_t2s.convert(text)
    return text


def _now_iso() -> str:
    return datetime.now(_TZ_CN).isoformat(timespec="seconds")


def _china_today() -> date:
    return datetime.now(_TZ_CN).date()


def _parse_date(value: Any, label: str) -> date:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise ValueError(f"{label} must be YYYY-MM-DD")
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{label} is not a valid date: {text}") from exc


def resolve_airport_code(value: Any) -> str:
    """城市名或三字码 → IATA 大写三字码；不认识返回空串（不猜）。"""
    text = _clean_text(value)
    if not text:
        return ""
    if _IATA_RE.fullmatch(text):
        return text.upper()
    compact = text.replace(" ", "")
    return _AIRPORT_CODES.get(compact) or _AIRPORT_CODES.get(text) or ""


def resolve_hotel_city_id(value: Any) -> int | None:
    """Trip.com 城市名 → cityId；也接受直接传纯数字 cityId。"""
    text = _clean_text(value)
    if not text:
        return None
    if text.isdigit():
        try:
            number = int(text)
        except ValueError:
            return None
        return number if number > 0 else None
    compact = text.replace(" ", "")
    for suffix in ("特别行政区", "特別行政區", "自治州", "自治县", "地区", "地区", "市", "省"):
        if compact.endswith(suffix) and len(compact) > len(suffix):
            stripped = compact[: -len(suffix)]
            if stripped in _HOTEL_CITY_IDS:
                return _HOTEL_CITY_IDS[stripped]
    return _HOTEL_CITY_IDS.get(compact) or _HOTEL_CITY_IDS.get(text)


def _city_key(value: Any) -> str:
    """城市/地区名归一：繁转简、去标点、去掉行政后缀，只用于同名比较。"""
    text = unicodedata.normalize("NFKC", str(value or "")).translate(str.maketrans({"衞": "卫", "臺": "台"})).strip().casefold()
    if _opencc_t2s is not None:
        text = _opencc_t2s.convert(text)
    text = re.sub(r"[\W_]+", "", text)
    for suffix in ("特别行政区", "自治州", "自治县", "地区", "盟", "市", "省"):
        if text.endswith(suffix) and len(text) > len(suffix):
            return text[: -len(suffix)]
    return text


def _load_dynamic_city_ids() -> dict[str, int]:
    try:
        raw = json.loads(_DYNAMIC_CITY_IDS_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 —— 运行时缓存缺失/损坏时按没有缓存处理
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for key, value in raw.items():
        try:
            out[str(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return out


def _save_dynamic_city_id(name: str, city_id: int) -> None:
    try:
        cache = _load_dynamic_city_ids()
        cache[name] = int(city_id)
        _DYNAMIC_CITY_IDS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _DYNAMIC_CITY_IDS_PATH.write_text(
            json.dumps(cache, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
        )
    except Exception:  # noqa: BLE001 —— 缓存写不进去不影响本次结果
        pass


_KEYWORD_FETCH_JS = """
async ([url, payloads]) => {
  const out = [];
  for (const payload of payloads) {
    try {
      const r = await fetch(url, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload),
        credentials: 'include'
      });
      out.push({status: r.status, text: await r.text()});
    } catch (e) {
      out.push({status: 0, text: String(e)});
    }
  }
  return out;
}
"""


def _keyword_dates(checkin: Any, checkout: Any) -> tuple[str, str]:
    try:
        start = _parse_date(checkin, "checkin")
        end = _parse_date(checkout, "checkout")
        if end <= start:
            raise ValueError("checkout must be after checkin")
        return start.isoformat(), end.isoformat()
    except Exception:  # noqa: BLE001 —— 关键词接口只借用日期上下文，缺省用明天起两晚
        start = _china_today() + timedelta(days=1)
        return start.isoformat(), (start + timedelta(days=2)).isoformat()


def _keyword_payload(keyword: str, city_id: int | None, checkin: str, checkout: str) -> dict[str, Any]:
    return {
        "queryInfo": {"keyword": keyword, "actionType": "destination"},
        "head": {
            "platform": "PC",
            "cver": "0",
            "cid": "1798108463626.3f71zwWBI3N3",
            "bu": "IBU",
            "group": "trip",
            "aid": "",
            "sid": "",
            "ouid": "",
            "locale": "zh-HK",
            "region": "HK",
            "timezone": "8",
            "currency": "CNY",
            "pageId": "10320668148",
            "vid": "1798108463626.3f71zwWBI3N3",
            "guid": "",
            "isSSR": False,
            "extension": [
                {"name": "cityId", "value": str(city_id or 38)},
                {"name": "checkIn", "value": checkin},
                {"name": "checkOut", "value": checkout},
            ],
        },
    }


def _parse_keyword_response(query: str, text: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(text or "")
    except (TypeError, ValueError):
        return []
    keywords = (
        ((data.get("data") or {}).get("mainKeywordList") or {}).get("keywords")
        if isinstance(data, dict)
        else None
    )
    if not isinstance(keywords, list):
        return []
    out: list[dict[str, Any]] = []
    for item in keywords:
        if not isinstance(item, dict):
            continue
        keyword = item.get("keyword") if isinstance(item.get("keyword"), dict) else {}
        info = keyword.get("keywordContentInfo") if isinstance(keyword.get("keywordContentInfo"), dict) else {}
        hotel = keyword.get("hotelInfo") if isinstance(keyword.get("hotelInfo"), dict) else {}
        control = item.get("controlInfo") if isinstance(item.get("controlInfo"), dict) else {}
        region = control.get("regionInfo") if isinstance(control.get("regionInfo"), dict) else {}
        basic = region.get("basicCityModel") if isinstance(region.get("basicCityModel"), dict) else {}
        display = region.get("displayCityModel") if isinstance(region.get("displayCityModel"), dict) else {}
        raw_city = basic.get("cityId")
        try:
            hit_city = int(raw_city) if raw_city is not None and str(raw_city).isdigit() else None
        except (TypeError, ValueError):
            hit_city = None
        out.append(
            {
                "query": query,
                "keyword": _clean_text(info.get("keyword")),
                "trip_type": _clean_text(info.get("tripType")),
                "hotel_id": _clean_text(hotel.get("hotelId")),
                "city_id": hit_city,
                "city_name": _clean_text(display.get("cityName")),
            }
        )
    return out


def keyword_lookup(
    keywords: list[str],
    *,
    city_id: int | None = None,
    checkin: str = "",
    checkout: str = "",
) -> list[dict[str, Any]]:
    """在持久化可见浏览器上下文内批量调用 Trip.com 关键词接口。

    直接 requests 请求该接口会被 whaleguard 以 HTTP 430 拦截，因此必须复用
    与实时报价同一条可见浏览器链路；只读公开联想结果，不绕过任何验证。
    """
    queries = [_clean_text(k) for k in keywords if _clean_text(k)]
    if not queries:
        return []
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "Playwright is not installed. Run: pip install -r requirements-web.txt"
        ) from exc
    ci, co = _keyword_dates(checkin, checkout)
    payloads = [_keyword_payload(q, city_id, ci, co) for q in queries]
    with _BROWSER_LOCK:
        if not fetch_js._BROWSER_SLOTS.acquire(timeout=fetch_js._BROWSER_SLOT_WAIT_S):
            raise RuntimeError("browser busy: another page is still rendering")
        try:
            checkpoint()
            _prepare_browser_env()
            with sync_playwright() as driver:
                context = _launch_persistent_context(driver)
                try:
                    context.add_init_script(fetch_js._INIT_SCRIPT)
                    page = context.pages[0] if context.pages else context.new_page()
                    page.goto(
                        _hotel_url(int(city_id or 38), ci, co, 2, 1),
                        timeout=45000,
                        wait_until="domcontentloaded",
                    )
                    page.wait_for_timeout(1500)
                    checkpoint()
                    responses = page.evaluate(_KEYWORD_FETCH_JS, [_KEYWORD_API_URL, payloads])
                finally:
                    try:
                        context.close()
                    except Exception:  # noqa: BLE001
                        pass
        finally:
            fetch_js._BROWSER_SLOTS.release()
    out: list[dict[str, Any]] = []
    if isinstance(responses, list):
        for query, response in zip(queries, responses):
            if isinstance(response, dict) and response.get("status") == 200:
                out.extend(_parse_keyword_response(query, str(response.get("text") or "")))
    return out


def resolve_hotel_city_id_dynamic(city: Any) -> int | None:
    """静态城市表查不到时，用 Trip.com 关键词接口动态解析并缓存 cityId。"""
    text = _clean_text(city)
    if not text or text.isdigit():
        return None
    compact = text.replace(" ", "")
    cached = _load_dynamic_city_ids()
    for key in (compact, _city_key(compact)):
        if key and key in cached:
            return cached[key]
    try:
        hits = keyword_lookup([compact], city_id=None)
    except Exception:  # noqa: BLE001 —— 浏览器不可用/网络失败时按未解析处理
        return None
    target = _city_key(compact)
    for hit in hits:
        if hit.get("trip_type") != "CT" or not hit.get("city_id"):
            continue
        name_key = _city_key(hit.get("city_name") or hit.get("keyword"))
        if target and name_key == target:
            _save_dynamic_city_id(compact, int(hit["city_id"]))
            return int(hit["city_id"])
    return None


def keyword_hotel_candidates(
    city_id: int,
    keywords: list[str],
    checkin: str,
    checkout: str,
) -> list[dict[str, Any]]:
    """按店名关键词找 Trip.com 酒店候选（只返回酒店条目 hotel_id）。"""
    hits = keyword_lookup(keywords, city_id=city_id, checkin=checkin, checkout=checkout)
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for hit in hits:
        if hit.get("trip_type") != "H" or not hit.get("hotel_id"):
            continue
        key = (str(hit.get("query") or ""), str(hit["hotel_id"]))
        if key in seen:
            continue
        seen.add(key)
        out.append(hit)
    return out


def _named_hotel_url(
    city_id: int,
    hotel_id: str,
    search_word: str,
    checkin: str,
    checkout: str,
    adults: int,
    rooms: int,
) -> str:
    query = urlencode(
        {
            "city": city_id,
            "checkin": checkin,
            "checkout": checkout,
            "adult": adults,
            "children": 0,
            "crn": rooms,
            "locale": "zh-CN",
            "curr": "CNY",
            "searchType": "H",
            "searchWord": search_word,
            "searchValue": f"31|{hotel_id}_31_{hotel_id}_1",
        }
    )
    return f"https://{HOTEL_HOST}/hotels/list?{query}"


def _trip_detail_address(html: str, hotel_id: str) -> str:
    """只读当前门店的结构化地址，忽略推荐酒店、评论和跳转到其他店的页面。"""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(tag.string or "")
        except ValueError:
            continue
        for item in data if isinstance(data, list) else [data]:
            if not isinstance(item, dict) or item.get("@type") != "Hotel":
                continue
            if not re.search(rf"-hotel-detail-{re.escape(hotel_id)}/", str(item.get("url"))):
                continue
            address = item.get("address")
            if isinstance(address, dict) and isinstance(address.get("streetAddress"), str):
                return address["streetAddress"].strip()
    return ""


def trip_detail_address(hotel_id: str) -> str:
    """按酒店编号核对地址，失败时保留原匹配结果。仅在本轮缓存地址，不缓存房价。"""
    if not re.fullmatch(r"[1-9][0-9]{0,15}", hotel_id):
        return ""
    checkpoint()
    key = "trip_detail_address:" + hotel_id
    cached = tool_cache.get(key)
    if cached is not None:
        return cached
    try:
        response = requests.get(
            f"https://{HOTEL_HOST}/hotels/detail/?hotelId={hotel_id}",
            headers={"User-Agent": USER_AGENT}, timeout=(2, 4), allow_redirects=False,
        )
        checkpoint()
        address = _trip_detail_address(response.text, hotel_id) if response.status_code == 200 else ""
    except requests.RequestException:
        address = ""
    tool_cache.put(key, address)
    return address


def search_named_hotel_rows(
    city_id: int,
    hotel_id: str,
    search_word: str,
    checkin: str,
    checkout: str,
    adults: int,
    rooms: int,
) -> tuple[list[dict[str, Any]], str]:
    """按已知 hotel_id 打开单店搜索页，返回解析到的卡片（通常 0 或 1 张）。

    只走静态 HTML：无房/无结果时直接返回空列表，不再为每家未命中酒店各开一次浏览器。
    """
    url = _named_hotel_url(city_id, hotel_id, search_word, checkin, checkout, adults, rooms)
    headers = {
        "User-Agent": USER_AGENT,
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    try:
        checkpoint()
        response = requests.get(url, headers=headers, timeout=(3, 6))
        response.raise_for_status()
    except Exception:  # noqa: BLE001 —— 单店查询失败按没查到处理，不中断整次附近比价
        return [], url
    html = response.text or ""
    if "hotel-card-versionb" not in html:
        return [], response.url
    try:
        rows = parse_trip_hotels_html(
            html,
            city_id=city_id,
            checkin=checkin,
            checkout=checkout,
            adults=adults,
            rooms=rooms,
            final_url=response.url,
            limit=5,
        )
    except Exception:  # noqa: BLE001
        rows = []
    return rows, response.url


def _prepare_browser_env() -> None:
    """把 Playwright 的临时目录固定到项目的可写目录。

    本机 DSH 运行环境的系统临时目录会被浏览器启动器拒绝（EPERM mkdtemp），
    所以不能依赖 ``%TEMP%`` 默认值。每次调用现设环境变量并更新 ``tempfile.tempdir``。
    """
    _TEMP_DIR.mkdir(parents=True, exist_ok=True)
    _PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    for name in ("TMP", "TEMP", "TMPDIR"):
        os.environ[name] = str(_TEMP_DIR)
    tempfile.tempdir = str(_TEMP_DIR)


def _browser_channel() -> str:
    system = fetch_js._system_browser()
    if not system:
        return ""
    return "chrome" if "chrome" in Path(system).name.lower() else "msedge"


def _launch_persistent_context(driver: Any) -> Any:
    """运行**可见**的浏览器并沿用资料目录；页面验证失败时不绕过验证。"""
    attempts: list[dict[str, Any]] = []
    channel = _browser_channel()
    if channel:
        attempts.append({"channel": channel})
    attempts.append({})
    failures: list[str] = []
    for extra in attempts:
        try:
            return driver.chromium.launch_persistent_context(
                str(_PROFILE_DIR),
                headless=False,
                args=list(fetch_js._LAUNCH_ARGS),
                locale="zh-CN",
                viewport={"width": 1440, "height": 1000},
                **extra,
            )
        except Exception as exc:  # noqa: BLE001 —— 换下一个启动候选
            failures.append(f"{extra.get('channel') or 'bundled'}: {type(exc).__name__}")
    raise RuntimeError("browser launch failed: " + ", ".join(failures))


def _render_live_page(url: str, selector: str) -> tuple[str, str, str, str]:
    """用可见浏览器打开公开页并等目标卡片出现；返回 ``(html, final_url, title, text)``。"""
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "Playwright is not installed. Run: pip install -r requirements-web.txt"
        ) from exc

    with _BROWSER_LOCK:
        # 与 fetch_js 共用同一个全进程浏览器名额：实时价用的也是有头 Chromium，
        # 不能和配图页渲染同时开，否则 2 GiB 容器直接被叠爆。
        if not fetch_js._BROWSER_SLOTS.acquire(timeout=fetch_js._BROWSER_SLOT_WAIT_S):
            raise RuntimeError("browser busy: another page is still rendering")
        try:
            checkpoint()
            _prepare_browser_env()
            with sync_playwright() as driver:
                context = _launch_persistent_context(driver)
                try:
                    context.add_init_script(fetch_js._INIT_SCRIPT)
                    page = context.pages[0] if context.pages else context.new_page()
                    page.goto(url, timeout=45000, wait_until="domcontentloaded")
                    try:
                        page.wait_for_selector(selector, timeout=25000)
                    except Exception:  # noqa: BLE001 —— 可能无结果/验证页/页面改版，下面按空结果处理
                        pass
                    page.wait_for_timeout(1200)
                    html = page.content()
                    final_url = page.url
                    title = page.title()
                    try:
                        text = _clean_text(page.locator("body").inner_text(timeout=3000))
                    except Exception:  # noqa: BLE001
                        text = ""
                    return html, final_url, title, text
                finally:
                    try:
                        context.close()
                    except Exception:  # noqa: BLE001
                        pass
        finally:
            fetch_js._BROWSER_SLOTS.release()


def _looks_blocked(text: str, title: str = "") -> bool:
    haystack = f"{text or ''} {title or ''}"
    return any(word.lower() in haystack.lower() for word in _BLOCKED_HINTS)


def _flight_url(origin_code: str, destination_code: str, day: str, passengers: int) -> str:
    base = FLIGHT_SOURCE_URL.format(
        origin=origin_code.lower(), destination=destination_code.lower()
    )
    # 这个查询串是 2026-12-18 对本机可见 Edge 实测能渲染出航班卡片的公开 URL。
    return (
        f"{base}?depdate={day}&cabin=y_s_c_f&adult={passengers}"
        f"&child=0&infant=0"
    )


def _flight_minutes(hhmm: str) -> int:
    match = _TIME_RE.search(hhmm or "")
    if not match:
        return 10**6
    return int(match.group(1)) * 60 + int(match.group(2))


def parse_ctrip_flights_html(html: str, limit: int = 5) -> list[dict[str, Any]]:
    """从携程国内航班列表页 HTML 中解析真实展示的航班卡片。"""
    soup = BeautifulSoup(html or "", "html.parser")
    rows: list[dict[str, Any]] = []
    for card in soup.select(".flight-item"):
        card_text = _clean_text(card.get_text(" ", strip=True))
        numbers: list[str] = []
        for node in card.select(".plane-No"):
            for code in _FLIGHT_NUMBER_RE.findall(_clean_text(node.get_text(" ", strip=True)).upper()):
                if code not in numbers:
                    numbers.append(code)
        if not numbers:
            # 有的卡片没有 .plane-No（例如某些活动/备用排版）——从整卡文本里找
            # 也找不到就不猜航班号，跳过该卡。
            for code in _FLIGHT_NUMBER_RE.findall(card_text.upper()):
                if code not in numbers:
                    numbers.append(code)
        if not numbers:
            continue

        airline = ""
        airline_el = card.select_one(".airline-name")
        if airline_el is not None:
            airline = _clean_text(airline_el.get_text(" ", strip=True))
        if not airline:
            logo = card.select_one(".airline-logo")
            airline = _clean_text(logo.get("alt") if logo is not None else "")

        time_els = card.select(".time")
        parsed_times: list[re.Match[str]] = []
        for node in time_els:
            match = _TIME_RE.search(_clean_text(node.get_text(" ", strip=True)))
            if match:
                parsed_times.append(match)
        if len(parsed_times) < 2:
            continue
        departure_time = f"{int(parsed_times[0].group(1)):02d}:{parsed_times[0].group(2)}"
        arrival_time = f"{int(parsed_times[1].group(1)):02d}:{parsed_times[1].group(2)}"
        arrival_raw = _clean_text(time_els[1].get_text(" ", strip=True))
        offset_match = re.search(r"\+(\d+)\s*天", arrival_raw)
        if not offset_match and time_els[1].parent is not None:
            # 个别卡片的“+1天”是时间 span 的兄弟节点，不在 .time 自身文本里。
            parent_raw = _clean_text(time_els[1].parent.get_text(" ", strip=True))
            offset_match = re.search(r"\+(\d+)\s*天", parent_raw)
        arrival_day_offset = int(offset_match.group(1)) if offset_match else 0

        airport_els = card.select(".airport")
        airports = [_clean_text(node.get_text(" ", strip=True)) for node in airport_els]
        if len(airports) < 2:
            continue

        price_el = card.select_one(".price")
        price_text = _clean_text(price_el.get_text(" ", strip=True)) if price_el is not None else ""
        price_match = _YUAN_PRICE_RE.search(price_text) or _CNY_PRICE_RE.search(price_text)
        if not price_match:
            continue
        try:
            price = int(price_match.group(1).replace(",", ""))
        except ValueError:
            continue
        if price <= 0:
            continue

        is_transfer = "通程" in card_text or "中转" in card_text or len(numbers) > 1
        rows.append(
            {
                "airline": airline,
                "flight_numbers": numbers,
                "is_direct": not is_transfer,
                "departure_time": departure_time,
                "arrival_time": arrival_time,
                "arrival_day_offset": arrival_day_offset,
                "departure_airport": airports[0],
                "arrival_airport": airports[1],
                "price_cny": price,
                "price_text": price_text,
            }
        )

    rows.sort(key=lambda row: (row["price_cny"], _flight_minutes(row["departure_time"])))
    return rows[: max(1, int(limit or 1))]


def _render_flights(url: str) -> tuple[str, str, str, str]:
    return _render_live_page(url, ".flight-item")


def _flight_cache_key(
    origin: str,
    destination: str,
    date: str,
    passengers: int = 1,
    limit: int = 5,
) -> str:
    return tool_cache.make_key(
        "search_live_flights",
        [str(origin).strip(), str(destination).strip(), str(date).strip()],
        {
            "passengers": clamp_int(passengers, 1, 9, 1),
            "limit": clamp_int(limit, 1, 10, 5),
        },
    )


@tool(
    name="search_live_flights",
    description=(
        "个人自用：用本机可见浏览器读取携程公开国内航班列表页的**当前展示价**。"
        "仅在用户已经给出出发城市、到达城市、出发日期时调用；返回真实航班号、航司、"
        "起降时刻/机场和页面展示的成人经济舱起价（CNY）。这是公开页实时读取，"
        "不是官方票价 API：价格可能因会员/优惠/税费与支付页不同，并可能遇到验证码。"
        "`date` 必须 YYYY-MM-DD；`passengers` 默认 1；`limit` 默认 5、最多 10。"
        "查询会短暂弹出一个 Edge/Chrome 窗口并花十几秒，同一路线/日期不要重复调。"
        "失败或为空时不要编价格，改用 flight_deals/官方查询链接并如实告诉用户。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "origin": {
                "type": "string",
                "description": "出发城市中文名（如 深圳）或 IATA 三字码（如 SZX）",
            },
            "destination": {
                "type": "string",
                "description": "到达城市中文名（如 杭州）或 IATA 三字码（如 HGH）",
            },
            "date": {
                "type": "string",
                "description": "出发日期 YYYY-MM-DD（当地时间）",
            },
            "passengers": {
                "type": "integer",
                "description": "成人数 1-9，默认 1",
                "default": 1,
            },
            "limit": {
                "type": "integer",
                "description": "返回价格最低的前几条，1-10，默认 5",
                "default": 5,
            },
        },
        "required": ["origin", "destination", "date"],
    },
)
@tool_cache.cached(_flight_cache_key)
def search_live_flights(
    origin: str,
    destination: str,
    date: str,
    passengers: int = 1,
    limit: int = 5,
) -> str:
    """用可见浏览器查询携程公开页当前展示的国内航班价格（JSON 文本）。"""
    try:
        origin_code = resolve_airport_code(origin)
        destination_code = resolve_airport_code(destination)
        if not _clean_text(origin) or not _clean_text(destination):
            return err(
                "LiveFlightError: origin and destination are required",
                hint="请告诉我要从哪里飞到哪里的城市名或三字码。",
            )
        if not origin_code or not destination_code:
            return err(
                "LiveFlightError: unknown airport/city code",
                origin=str(origin),
                destination=str(destination),
                hint=(
                    "无法从城市名解析三字码。请换用机场/城市三字码（例如 SZX、HGH、BJS、SHA），"
                    "或告诉用户查一下机场代码；不要猜代码。"
                ),
            )
        if origin_code == destination_code:
            return err(
                "LiveFlightError: origin and destination are the same",
                hint="请确认出发地和目的地是不是写反了或重复了。",
            )
        day = _parse_date(date, "date")
        today = _china_today()
        if day < today:
            return err(
                "LiveFlightError: date is in the past",
                date=day.isoformat(),
                hint=f"今天是 {today.isoformat()}，请选今天或之后的航班日期。",
            )
        pax = clamp_int(passengers, 1, 9, 1)
        lim = clamp_int(limit, 1, 10, 5)
        url = _flight_url(origin_code, destination_code, day.isoformat(), pax)
    except ValueError as exc:
        return err(f"LiveFlightError: {exc}", hint="日期格式应为 YYYY-MM-DD。")
    except Exception as exc:  # noqa: BLE001
        return err(f"LiveFlightError: {type(exc).__name__}: {exc}")

    try:
        html, final_url, title, text = _render_flights(url)
    except Exception as exc:  # noqa: BLE001 —— 浏览器/网络失败都变成模型看得见的错误
        return err(
            f"LiveFlightError: browser query failed: {type(exc).__name__}: {exc}"[:400],
            source_url=url,
            hint=(
                "未能读取实时航班页。请确认已安装 Playwright 与系统 Edge/Chrome，"
                "稍后重试；也可以把 source_url 给用户自己打开，并明确说实时价暂未查到。"
            ),
        )

    if _looks_blocked(text, title):
        return err(
            "LiveFlightError: 携程页面要求人机验证或登录，已停止自动读取",
            source_url=final_url or url,
            hint=(
                "不要绕过验证码。可以请用户打开 source_url 手动完成验证后重试；"
                "本次不得报任何未经页面确认的机票价。"
            ),
        )

    all_rows: list[dict[str, Any]] = []
    try:
        # 解析全部卡片后再截断，保证按价格排序对全页生效。
        all_rows = parse_ctrip_flights_html(html, limit=200)
    except Exception as exc:  # noqa: BLE001
        return err(
            f"LiveFlightError: 页面解析失败：{type(exc).__name__}",
            source_url=final_url or url,
        )
    rows = all_rows[:lim]
    for idx, row in enumerate(rows, start=1):
        row["rank"] = idx
        row["currency"] = "CNY"

    payload: dict[str, Any] = {
        "origin": _clean_text(origin),
        "origin_code": origin_code,
        "destination": _clean_text(destination),
        "destination_code": destination_code,
        "date": day.isoformat(),
        "passengers": pax,
        "flights": rows,
        "count": len(rows),
        "total_parsed": len(all_rows),
        "source": "携程公开国内航班列表页（本地可见浏览器读取，非官方 API）",
        "source_url": final_url or url,
        "fetched_at": _now_iso(),
        "currency": "CNY",
        "is_live": True,
        "price_note": (
            "price_cny 是该查询页展示的成人经济舱起价（人民币），通常是未含机建/燃油等"
            "税费的起价，会员价、优惠券与最终支付金额可能不同；必须注明"
            "“页面当前展示价，以支付页为准”。"
        ),
        "note": (
            "已按价格从低到高排序；只包含本地浏览器打开的本轮真实页面能读到的航班。"
            "页面里没有读到航班时不要断言“没有航班”，可能是日期未开售、页面改版或验证。"
        ),
    }
    if not rows:
        payload["note"] = (
            "本轮页面没有解析到航班卡片：可能无航班、日期未开售、页面结构变化或验证。"
            "请打开 source_url 人工确认，不要编造航班或价格。"
        )
    return json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 酒店实时公开页（Trip.com 中文站；本机实测可见浏览器/静态 HTML 都能读到卡片）
# ---------------------------------------------------------------------------


def _hotel_url(
    city_id: int,
    checkin: str,
    checkout: str,
    adults: int,
    rooms: int,
    host: str = HOTEL_HOST,
) -> str:
    query = urlencode(
        {
            "city": city_id,
            "checkin": checkin,
            "checkout": checkout,
            "adult": adults,
            "children": 0,
            # Trip.com/Ctrip 的房间数参数实测是 crn（不是 rooms/room）
            "crn": rooms,
            "locale": "zh-CN",
            "curr": "CNY",
        }
    )
    return f"https://{host}/hotels/list?{query}"


def _fetch_hotel_html(url: str) -> tuple[str, str, str]:
    """取酒店列表 HTML：先用公开页静态 HTML（快）；没卡片再用可见浏览器兜底。"""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    last_error = ""
    try:
        checkpoint()
        response = requests.get(url, headers=headers, timeout=30)
        response.raise_for_status()
        if "hotel-card-versionb" in response.text:
            return response.text, response.url, "http_html"
        last_error = "HTML 没有酒店卡片"
    except Exception as exc:  # noqa: BLE001 —— 继续尝试可见浏览器
        last_error = f"{type(exc).__name__}: {exc}"
    try:
        checkpoint()
        html, final_url, title, text = _render_live_page(url, ".hotel-card-versionb")
        return html, final_url, "browser"
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"静态请求失败({last_error}); 浏览器兜底失败({type(exc).__name__}: {exc})")


def _parse_money_int(match: re.Match[str] | None) -> int | None:
    if match is None:
        return None
    try:
        value = int(match.group(1).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _trip_locations(soup: BeautifulSoup) -> dict[str, dict[str, float]]:
    """只读公开页 JSON 中同一酒店编号下的 GCJ02 坐标，不执行网页脚本。"""
    locations = {}
    decoder = json.JSONDecoder()
    for script in soup.find_all("script"):
        text = (script.string or "").strip()
        if not text.startswith("self.__next_f.push(") or "mapCoordinate" not in text:
            continue
        try:
            chunk = decoder.raw_decode(text, text.index("(") + 1)[0][1]
            stack = [decoder.raw_decode(chunk.partition(":")[2])[0]]
        except (ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError):
            continue
        while stack:
            obj = stack.pop()
            if isinstance(obj, list):
                stack.extend(obj)
            elif isinstance(obj, dict):
                stack.extend(obj.values())
                info, summary = obj.get("positionInfo"), obj.get("summary")
                if not isinstance(info, dict) or not isinstance(summary, dict):
                    continue
                hid, coords = summary.get("hotelId"), info.get("mapCoordinate")
                if not hid or not isinstance(coords, list):
                    continue
                for pt in coords:
                    if not isinstance(pt, dict) or pt.get("gcoordType") != "GCJ02":
                        continue
                    try:
                        lat, lng = float(pt["latitude"]), float(pt["longitude"])
                    except (ValueError, TypeError, KeyError):
                        continue
                    if 3 < lat < 54 and 73 < lng < 136:
                        locations[str(hid)] = {"lat": lat, "lng": lng}
    return locations


def parse_trip_hotels_html(
    html: str,
    *,
    city_id: int | None = None,
    checkin: str = "",
    checkout: str = "",
    adults: int = 2,
    rooms: int = 1,
    final_url: str = "",
    limit: int = 5,
    min_price: int = 0,
    max_price: int = 0,
) -> list[dict[str, Any]]:
    """解析 Trip.com 酒店卡片：店名、每晚展示价、连住含税总价。"""
    soup = BeautifulSoup(html or "", "html.parser")
    host = urlsplit(final_url or "").netloc or HOTEL_HOST
    locations = _trip_locations(soup)
    rows: list[dict[str, Any]] = []
    for card in soup.select(".hotel-card-versionb"):
        name_el = card.select_one(".hotelName")
        if name_el is None:
            continue
        name = _to_simplified(name_el.get_text(" ", strip=True))
        if not name:
            continue
        room_el = card.select_one(".room-price") or card.select_one(".room-right-versionb")
        room_text = _clean_text(room_el.get_text(" ", strip=True)) if room_el is not None else ""
        sale_el = card.select_one(".sale")
        sale_text = _clean_text(sale_el.get_text(" ", strip=True)) if sale_el is not None else ""
        nightly = _parse_money_int(_CNY_PRICE_RE.search(sale_text) or _YUAN_PRICE_RE.search(sale_text))
        total_match = _HOTEL_TOTAL_RE.search(room_text)
        if nightly is None:
            before_total = room_text[:total_match.start()] if total_match else room_text
            nightly = _parse_money_int(_CNY_PRICE_RE.search(before_total) or _YUAN_PRICE_RE.search(before_total))
        total = _parse_money_int(total_match)
        if nightly is None and total is None:
            continue
        if min_price > 0 and (nightly is None or nightly < min_price):
            continue
        if max_price > 0 and (nightly is None or nightly > max_price):
            continue

        hotel_id = _clean_text(card.get("id") or "")
        if not hotel_id:
            exposure = card.get("data-exposure") or ""
            id_match = re.search(r'"(?:masterhotelid|hotelId)"\s*:\s*"?(\d+)', exposure)
            hotel_id = id_match.group(1) if id_match else ""
        detail_url = ""
        if hotel_id and city_id:
            detail_query = urlencode(
                {
                    "cityId": city_id,
                    "hotelId": hotel_id,
                    "checkIn": checkin,
                    "checkOut": checkout,
                    "adult": adults,
                    "children": 0,
                    "crn": rooms,
                    "locale": "zh-CN",
                    "curr": "CNY",
                }
            )
            detail_url = f"https://{host}/hotels/detail/?{detail_query}"
        full_text_lower = _clean_text(card.get_text(" ", strip=True)).lower()
        free_cancel = any(
            token.lower() in full_text_lower
            for token in ("免費取消", "免费取消", "Free Cancellation")
        )
        rows.append(
            {
                "name": name,
                "price_per_night_cny": nightly,
                "total_price_cny": total,
                "total_includes_taxes": ("連稅" in room_text or "连税" in room_text or "incl. taxes" in room_text.lower()),
                "free_cancellation": free_cancel,
                "hotel_id": hotel_id,
                "booking_url": detail_url,
                **({"location": locations[hotel_id]} if hotel_id in locations else {}),
            }
        )

    rows.sort(
        key=lambda row: (
            row["total_price_cny"]
            if row["total_price_cny"] is not None
            else row["price_per_night_cny"]
            if row["price_per_night_cny"] is not None
            else 10**12
        )
    )
    rows = rows[: max(1, int(limit or 1))]
    for idx, row in enumerate(rows, start=1):
        row["rank"] = idx
        row["currency"] = "CNY"
    return rows


def _hotel_cache_key(
    city: str,
    checkin: str,
    checkout: str,
    adults: int = 2,
    rooms: int = 1,
    limit: int = 5,
    min_price: int = 0,
    max_price: int = 0,
    near: str = "",
    radius: int = 5000,
) -> str:
    near_text = _clean_text(near)
    return tool_cache.make_key(
        "search_live_hotels",
        [str(city).strip(), str(checkin).strip(), str(checkout).strip(), near_text],
        {
            "adults": clamp_int(adults, 1, 9, 2),
            "rooms": clamp_int(rooms, 1, 5, 1),
            "limit": clamp_int(limit, 1, 5, 5),
            "min_price": max(0, clamp_int(min_price, 0, 100000, 0)),
            "max_price": max(0, clamp_int(max_price, 0, 100000, 0)),
            "radius": clamp_int(radius, 200, 30000, 5000) if near_text else 0,
        },
    )


def _resolve_near_anchor(near_text: str, city: str) -> dict[str, Any] | None:
    """把 near（景点/地标名或 GCJ-02 '纬度,经度'）解析成锚点坐标。"""
    from agent_harness.tools import map as maps

    coords = maps._tencent.parse_lat_lng(near_text)
    if coords:
        lat, lng = coords
        return {"name": near_text, "lat": lat, "lng": lng}
    try:
        origin = maps._resolve_by_city(near_text, _city_key(city) or _clean_text(city), "near")
    except Exception:  # noqa: BLE001 —— 地图失败按找不到处理，不中断本次查询
        origin = None
    if not isinstance(origin, dict):
        return None
    loc = origin.get("location") or {}
    try:
        lat, lng = float(loc.get("lat")), float(loc.get("lng"))
    except (TypeError, ValueError):
        return None
    return {"name": _clean_text(origin.get("name") or near_text), "lat": lat, "lng": lng}


def _near_candidate_hotels(
    city: str,
    city_id: int,
    anchor: dict[str, Any],
    radius_m: int,
    checkin: str,
    checkout: str,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """按景点/地标名联想 Trip.com 酒店条目，返回 ``({hotel_id: 单店搜索词}, 地图 POI 列表)``。

    Trip.com 对景点名的联想并不全（如「上海迪士尼乐园」漏了旁边的玩具总动员酒店），
    所以再用地图周边查到的酒店店名补一轮联想；地图店名既当搜索线索，也留着给
    ``_prefer_map_names`` 把最终店名换成腾讯地图的规范简体名（价格/坐标仍全部来自
    Trip.com 自己的页面，不用地图的数据拼价格）。
    """
    from agent_harness.tools import map as maps

    name = _clean_text(anchor.get("name") or "")
    city_text = _clean_text(city)
    queries: list[str] = [q for q in (name, f"{name} 酒店" if name else "") if q]
    try:
        nearby = json.loads(
            maps.search_nearby(
                "酒店",
                lat=anchor["lat"],
                lng=anchor["lng"],
                city=name or city_text,
                radius=clamp_int(radius_m, 100, 50000, 3000),
                limit=10,
            )
        )
    except Exception:  # noqa: BLE001 —— 地图失败时只用景点名联想
        nearby = {}
    pois: list[dict[str, Any]] = []
    for poi in (nearby.get("results") or [])[:10] if isinstance(nearby, dict) else []:
        if not isinstance(poi, dict):
            continue
        poi_name = _clean_text(poi.get("name"))
        if not poi_name:
            continue
        if isinstance(poi.get("location"), dict):
            pois.append(poi)
        queries.append(poi_name)
        if city_text and poi_name.startswith(city_text) and len(poi_name) > len(city_text):
            queries.append(poi_name[len(city_text):])
    queries = list(dict.fromkeys(queries))[:14]
    try:
        hits = keyword_hotel_candidates(city_id, queries, checkin, checkout)
    except Exception:  # noqa: BLE001 —— 关键词联想失败按没找到处理
        return {}, pois
    candidates: dict[str, str] = {}
    for hit in hits:
        if hit.get("city_id") not in (None, city_id):
            continue
        hid = str(hit.get("hotel_id") or "")
        if not re.fullmatch(r"[1-9][0-9]{0,15}", hid) or hid in candidates:
            continue
        candidates[hid] = _clean_text(hit.get("keyword") or hit.get("query") or name)
        if len(candidates) >= 16:
            break
    return candidates, pois


def _prefer_map_names(
    rows: list[dict[str, Any]],
    pois: list[dict[str, Any]],
    city: str,
) -> list[dict[str, Any]]:
    """把附近酒店的最终店名换成腾讯地图同名 POI 的规范简体名。

    Trip.com 香港站返回的是繁体或较长的写法（「玩具總動員酒店」），用户看到的页面
    上酒店名应取地图那一套简体规范名。只有店名 + 坐标能核验为同一家（复用
    ``hotel_match._evidence``）才替换；核验不上就保留已转简体的 Trip.com 店名，
    绝不把别家店的名字安上来。原 Trip.com 店名留在 ``platform_name`` 里。
    """
    if not rows:
        return rows
    from agent_harness.tools import hotel_match, map as maps

    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        trip_name = _to_simplified(item.get("platform_name") or item.get("name") or "")
        item["platform_name"] = trip_name or _clean_text(item.get("name"))
        item["name"] = trip_name
        loc = item.get("location") or {}
        best: tuple[float, dict[str, Any]] | None = None
        if pois and loc:
            for poi in pois:
                try:
                    reason = hotel_match._evidence(poi, item, city)
                except Exception:  # noqa: BLE001 —— 单家 POI 比对失败不影响其他候选
                    reason = None
                if not reason:
                    continue
                p_loc = poi.get("location") or {}
                try:
                    dist = maps._haversine_meters(
                        float(loc["lat"]), float(loc["lng"]),
                        float(p_loc["lat"]), float(p_loc["lng"]),
                    )
                except (TypeError, ValueError, KeyError):
                    continue
                if best is None or dist < best[0]:
                    best = (dist, poi)
        if best is not None:
            item["name"] = _to_simplified(best[1].get("name") or trip_name)
            item["name_source"] = "tencent_map"
            if best[1].get("poi_id"):
                item["poi_id"] = str(best[1]["poi_id"])
        else:
            item["name_source"] = "trip_com"
        out.append(item)
    return out


def _near_named_hotel_rows(
    city: str,
    city_id: int,
    anchor: dict[str, Any],
    radius_m: int,
    checkin: str,
    checkout: str,
    adults: int,
    rooms: int,
    low: int,
    high: int,
) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
    """逐家打开单店页拿 Trip.com 本轮展示价，保留半径内、坐标可核验的有价酒店。

    返回 ``(rows, candidate_count, map_pois)``；每行带 ``distance_m``（直线距离，米），
    ``map_pois`` 供最终店名取腾讯地图规范名用。
    """
    from agent_harness.tools import _batch, map as maps

    candidates, pois = _near_candidate_hotels(city, city_id, anchor, radius_m, checkin, checkout)
    if not candidates:
        return [], 0, pois

    def fetch_one(pair: tuple[str, str]) -> list[dict[str, Any]]:
        hid, word = pair
        rows, _url = search_named_hotel_rows(city_id, hid, word, checkin, checkout, adults, rooms)
        out: list[dict[str, Any]] = []
        for row in rows:
            if str(row.get("hotel_id") or "") != hid:
                continue
            loc = row.get("location") or {}
            try:
                lat, lng = float(loc["lat"]), float(loc["lng"])
            except (TypeError, ValueError, KeyError):
                continue
            dist = maps._haversine_meters(anchor["lat"], anchor["lng"], lat, lng)
            if dist > radius_m:
                continue
            nightly = row.get("price_per_night_cny")
            if low > 0 and (nightly is None or nightly < low):
                continue
            if high > 0 and (nightly is None or nightly > high):
                continue
            row = dict(row)
            row["distance_m"] = int(round(dist))
            out.append(row)
        return out

    rows = [row for group in _batch.collect(fetch_one, list(candidates.items()), 40) for row in group]
    return rows, len(candidates), pois


@tool(
    name="search_live_hotels",
    description=(
        "个人自用：读取 Trip.com 中文酒店公开搜索页的**当前展示价**。"
        "附近酒店只问位置/距离用 search_nearby；附近住宿要本店公开参考价用 search_nearby_prices。"
        "本工具在用户给出目的地城市、入住日期、离店日期（以及人数/房间数若有）时调用。"
        "返回真实酒店名（已转简体；带 near 时优先取腾讯地图同名 POI 的规范店名，"
        "`platform_name` 保留 Trip.com 原店名）、页面每晚展示价（人民币 CNY）、连住总价、"
        "免费取消信息、详情链接，"
        "带 near 时还返回每家的 distance_m（到该点的直线距离，米）；"
        "默认按总价从低到高返回最多 5 家。`city` 可传常见中文城市名或 Trip.com 数字城市 ID；"
        "`checkin`/`checkout` 格式 YYYY-MM-DD；`adults` 默认 2、`rooms` 默认 1、`limit` 最多 5；"
        "`max_price` 可限制每晚预算（CNY）。"
        "**按景点/地标找附近酒店（带价）**：传 `near`（景点/地标名如 上海迪士尼乐园，"
        "或 GCJ-02 '纬度,经度'）与 `radius`（直线半径米，默认 5000）——"
        "只返回该点 radius 米内、Trip.com 本轮有展示价且有坐标的酒店，按 distance_m 由近到远排序"
        "（rank=1 就是离该点最近的有价酒店），结果自带 `near` 回显景点名/坐标/半径；"
        "找不到或没结果就如实说，不要编造。不传 near 时按城市整城查询、按总价排序。"
        "返回的店名只可与本工具自己的返回对应："
        "不要把这些价格挂到 `search_nearby`/`find_stay` 等地图 POI 店名上。"
        "结果来自公开页而不是官方实时 API，"
        "价格/房态会变，必须注明参考价、来源与查询时间，以预订页支付金额为准；"
        "失败时不得用模拟价或猜测价冒充。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "city": {
                "type": "string",
                "description": "目的地城市名（如 杭州、上海）或 Trip.com 数字城市 ID",
            },
            "checkin": {"type": "string", "description": "入住日期 YYYY-MM-DD"},
            "checkout": {"type": "string", "description": "离店日期 YYYY-MM-DD（必须晚于入住）"},
            "adults": {"type": "integer", "description": "成人人数 1-9，默认 2", "default": 2},
            "rooms": {"type": "integer", "description": "房间数 1-5，默认 1", "default": 1},
            "limit": {"type": "integer", "description": "按排序返回前几家，1-5，默认 5", "default": 5},
            "min_price": {"type": "integer", "description": "每晚最低价 CNY（可选，0=不限）", "default": 0},
            "max_price": {"type": "integer", "description": "每晚最高价 CNY（可选，0=不限）", "default": 0},
            "near": {
                "type": "string",
                "description": (
                    "想住在旁边的景点/地标名（如 上海迪士尼乐园）或 GCJ-02 '纬度,经度'；"
                    "给了就只查该点 radius 米内的有价酒店并按直线距离由近到远排序；"
                    "不传则按城市整城查询、按总价排序"
                ),
                "default": "",
            },
            "radius": {
                "type": "integer",
                "description": "配合 near 使用的直线半径（米），200-30000，默认 5000；不传 near 时忽略",
                "default": 5000,
            },
        },
        "required": ["city", "checkin", "checkout"],
    },
)
@tool_cache.cached(_hotel_cache_key)
def search_live_hotels(
    city: str,
    checkin: str,
    checkout: str,
    adults: int = 2,
    rooms: int = 1,
    limit: int = 5,
    min_price: int = 0,
    max_price: int = 0,
    near: str = "",
    radius: int = 5000,
) -> str:
    """读取 Trip.com 公开酒店搜索页的当前展示价（JSON 文本）。

    只查 Trip.com：城市不认识、页面无价、被验证或解析失败时如实返回错误/空结果，
    不编价格、不切换其他报价源。给了 near 时只返回该点 radius 米内有价且有坐标的酒店，
    按直线距离由近到远排序。
    """
    return _hotel_search(city, checkin, checkout, adults, rooms,
                         clamp_int(limit, 1, 5, 5), min_price, max_price,
                         near, radius)


def _hotel_search(city, checkin, checkout, adults, rooms, limit, min_price=0, max_price=0,
                  near="", radius=5000):
    """展示只取前五，匹配可用同一次响应中所有有价酒店；给了 near 则按直线距离筛选排序。"""
    try:
        start = _parse_date(checkin, "checkin")
        end = _parse_date(checkout, "checkout")
        today = _china_today()
        if start < today:
            return err(
                "LiveHotelError: checkin date is in the past",
                checkin=start.isoformat(),
                hint=f"今天是 {today.isoformat()}，请选今天或之后的入住日期。",
            )
        if end <= start:
            return err("LiveHotelError: checkout must be after checkin")
        nights = (end - start).days
        if nights > 30:
            return err(
                "LiveHotelError: stay too long for this personal live-price lookup",
                nights=nights,
                hint="单次查询请控制在 30 晚以内；更长住宿请分段或直接查预订页。",
            )
        pax = clamp_int(adults, 1, 9, 2)
        room_count = clamp_int(rooms, 1, 5, 1)
        lim = clamp_int(limit, 1, 200, 5)
        low = max(0, clamp_int(min_price, 0, 100000, 0))
        high = max(0, clamp_int(max_price, 0, 100000, 0))
        if high and low and high < low:
            return err("LiveHotelError: max_price is smaller than min_price")
    except ValueError as exc:
        return err(f"LiveHotelError: {exc}", hint="日期格式应为 YYYY-MM-DD。")
    except Exception as exc:  # noqa: BLE001
        return err(f"LiveHotelError: {type(exc).__name__}: {exc}")

    city_id = resolve_hotel_city_id(city)
    if city_id is None:
        # 静态表覆盖热门城市+全国地级市；仍不认识的（县级市/别名）再用 Trip.com
        # 关键词接口动态解析一次并缓存到 data/，之后市内整城查询与店名兜底都能用。
        city_id = resolve_hotel_city_id_dynamic(city)
    if city_id is None:
        return err(
            "LiveHotelError: unknown city",
            city=str(city),
            hint=(
                "内置城市名主要覆盖热门城市；请换用中文城市名，或直接传 Trip.com 数字城市 ID"
                "（例如杭州=17、上海=2），不要猜价格。"
            ),
        )

    url = _hotel_url(city_id, start.isoformat(), end.isoformat(), pax, room_count)
    near_text = _clean_text(near)
    anchor: dict[str, Any] | None = None
    radius_m = 0
    if near_text:
        anchor = _resolve_near_anchor(near_text, _clean_text(city))
        if anchor is None:
            return err(
                "LiveHotelError: cannot locate the place given in near",
                near=near_text,
                hint=(
                    "请换成更完整的景点/地标名，或传 GCJ-02 '纬度,经度' 坐标；"
                    "确认不了地点就不要拿全城结果冒充附近酒店。"
                ),
            )
        radius_m = clamp_int(radius, 200, 30000, 5000)
    try:
        html, final_url, method = _fetch_hotel_html(url)
    except Exception as exc:  # noqa: BLE001
        return err(
            f"LiveHotelError: 读取酒店公开页失败：{type(exc).__name__}: {exc}"[:500],
            city_id=city_id,
            source_url=url,
            hint="公开页可能改版或要求验证。不要编价格，可让用户打开 source_url 手动查看。",
        )

    plain_text = _clean_text(BeautifulSoup(html or "", "html.parser").get_text(" ", strip=True))
    title_match = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.I | re.S)
    page_title = _clean_text(title_match.group(1)) if title_match else ""
    if _looks_blocked(plain_text[:20000], page_title):
        return err(
            "LiveHotelError: 酒店页面要求人机验证，已停止自动读取",
            blocked=True,
            source_url=final_url or url,
            hint="不要绕过验证，请用户手动打开链接后重试。",
        )

    try:
        all_rows = parse_trip_hotels_html(
            html,
            city_id=city_id,
            checkin=start.isoformat(),
            checkout=end.isoformat(),
            adults=pax,
            rooms=room_count,
            final_url=final_url,
            limit=200,
            min_price=low,
            max_price=high,
        )
    except Exception as exc:  # noqa: BLE001
        return err(
            f"LiveHotelError: 页面解析失败：{type(exc).__name__}: {exc}"[:300],
            city_id=city_id,
            source_url=final_url or url,
        )

    near_info: dict[str, Any] | None = None
    if anchor is not None:
        from agent_harness.tools import map as maps

        named_rows, named_candidates, nearby_pois = _near_named_hotel_rows(
            _clean_text(city),
            city_id,
            anchor,
            radius_m,
            start.isoformat(),
            end.isoformat(),
            pax,
            room_count,
            low,
            high,
        )
        kept: dict[str, dict[str, Any]] = {}
        for row in named_rows + all_rows:
            loc = row.get("location") or {}
            try:
                dist = maps._haversine_meters(
                    anchor["lat"], anchor["lng"], float(loc["lat"]), float(loc["lng"])
                )
            except (TypeError, ValueError, KeyError):
                continue
            if dist > radius_m:
                continue
            key = str(row.get("hotel_id") or "") or str(row.get("name") or "")
            if not key:
                continue
            # 单店页行（已核验 hotel_id 且自带坐标/价格）优先于整城页里同编号的行
            if key in kept and row.get("distance_m") is None:
                continue
            item = dict(row)
            item["distance_m"] = int(round(dist))
            item.pop("rank", None)
            kept[key] = item
        ranked = _prefer_map_names(
            sorted(
                kept.values(),
                key=lambda r: (
                    r["distance_m"],
                    r.get("total_price_cny")
                    if r.get("total_price_cny") is not None
                    else r.get("price_per_night_cny")
                    if r.get("price_per_night_cny") is not None
                    else 10**12,
                ),
            ),
            nearby_pois,
            _clean_text(city),
        )
        rows = []
        for idx, row in enumerate(ranked[:lim], start=1):
            row["rank"] = idx
            row["currency"] = "CNY"
            rows.append(row)
        near_info = {
            "query": near_text,
            "name": anchor["name"],
            "lat": anchor["lat"],
            "lng": anchor["lng"],
            "radius_m": radius_m,
            "candidates_checked": named_candidates + len(all_rows),
            "in_radius_count": len(ranked),
        }
    else:
        # 上面用 limit=200 排序全部，这里再取请求的条数；保持 rank 按请求顺序。
        rows = []
        for idx, row in enumerate(all_rows[:lim], start=1):
            row = dict(row)
            row["rank"] = idx
            rows.append(row)

    payload: dict[str, Any] = {
        "city": _clean_text(city),
        "city_id": city_id,
        "checkin": start.isoformat(),
        "checkout": end.isoformat(),
        "nights": nights,
        "adults": pax,
        "rooms": room_count,
        "min_price": low,
        "max_price": high,
        "hotels": rows,
        "count": len(rows),
        "source": "Trip.com 中文酒店公开搜索页（非官方实时 API）",
        "source_url": final_url or url,
        "fetched_at": _now_iso(),
        "currency": "CNY",
        "is_live": True,
        "read_method": method,
        "price_note": (
            "price_per_night_cny 是页面展示的房型售价（通常按 1 间房/1 晚展示），"
            f"total_price_cny 是 {nights} 晚、{room_count} 间房的页面总额（通常含税费，"
            "见 total_includes_taxes）。页面按 CNY 展示（请求参数 curr=CNY），"
            "所有价格已经是人民币，不需要再做汇率换算。价格随会员、优惠券、房态实时波动，最终以"
            "Trip.com 预订支付页为准；请同时告诉用户查询时间。"
        ),
        "note": (
            "已按连住总价从低到高排序；只包含公开页当前能读到的酒店。"
            "如果 hotels 为空，不要断言当地没酒店，可能是日期无房、页面改版或验证；"
            "请打开 source_url 确认。"
        ),
    }
    if near_info is not None:
        payload["near"] = near_info
        payload["sort"] = "distance"
        payload["price_note"] += (
            f"；distance_m 是各酒店到「{near_info['name']}」的球面直线距离（米），"
            "已按距离由近到远排序。"
        )
        payload["note"] = (
            f"只列出距「{near_info['name']}」直线 {radius_m} 米内、Trip.com 本轮有展示价且"
            "有坐标的酒店，按 distance_m 由近到远排序（rank=1 为最近的有价酒店）。"
            "没出现在列表里不代表附近没有酒店（可能无房、未收录、超出半径或页面未返回），"
            "不要编造店名或价格；可以加大 radius 再查。"
        )
        if not rows:
            payload["note"] += (
                " 本次半径内没有查到带展示价的酒店：如实说明，不要拿全城低价酒店顶替，"
                "可建议放大 radius 或换附近地标再查。"
            )
    else:
        payload["sort"] = "price"
    return json.dumps(payload, ensure_ascii=False)
