"""百度百科开放接口：景点**摘要图** + 少量结构化卡片（免 Key）。

为什么单独成一个模块
--------------------
``poi_info`` 原本只做"搜索 + 读网页"，产出的是门票/开放时间这些**文字**。
要在回答里配一张"对得上景点"的图，缺的是一个**可信、境内可达、不侵权感强**的图源。
维基百科的 API 形态最干净（免 Key、CC 授权），但境内不可达 —— 图片是**浏览器**
去加载的，后端走代理也救不了。百度百科这条恰好补上：

| 这个接口给什么 | 取自哪个字段 |
|---|---|
| 摘要图（``isSummaryPic = y``，不是随便一张） | ``image`` |
| 门票价格 / 开放时间 / 地理位置 | ``card[]`` 里对应的 ``name`` |
| 一段百科摘要 | ``abstract`` |

三条边界（都是踩过或预判过才写的）
----------------------------------
1. **走官方 API，不抓网页。** ``baike.baidu.com`` 在 ``web_search._HARD_TO_READ``
   里，指的是**词条正文页**读不到（反爬）。同一域名下的 ``/api/openapi/`` 是公开
   接口，正常返回 —— 这不算"绕过反爬"，两条路径本质不同。
2. **没有就返回空，不猜。** 不存在的词条，接口返回的是 ``{}``（**空对象，不是错误**），
   冷门词条常见没有 ``image``。调用方必须容忍"没有图"，不能拿别的图顶替。
3. **异常一律转成错误字符串，绝不向上抛**（能力 A-11）。取图是附加信息，
   拿不到也不能连累 ``poi_info`` 的正文资料。

接口本身不需要申请 Key：``appid`` 是官方文档里的公开示例值。代价是**没有 SLA**
—— 可能限流、可能改字段。所以调用方一律按"尽力而为"对待。
"""

from __future__ import annotations

import html
import re
from typing import Any, Optional

from agent_harness.tools._http import TIMEOUT, build_session

__all__ = [
    "BAIKE_APP_ID",
    "BAIKE_URL",
    "CARD_FIELDS",
    "lookup",
    "lookup_best",
    "parse_card",
    "parse_payload",
]

#: 百度百科开放接口。**不需要申请**，``appid`` 用官方文档里的示例值即可。
BAIKE_URL = "https://baike.baidu.com/api/openapi/BaikeLemmaCardApi"
BAIKE_APP_ID = "379020"

#: 只挑对"要不要去、几点去、多少钱"有用的几项。
#:
#: 按 ``card[].name``（中文名）匹配，**不按 key 匹配** —— ``m219_entranceTicketPrice``
#: 和 ``m42_ticketprices`` 是同义不同 key（不同类目的词条用不同模板），
#: 只有 ``name`` 是稳定的"门票价格"。
CARD_FIELDS: tuple[str, ...] = (
    "门票价格",
    "开放时间",
    "地理位置",
    "建议游玩时长",
    "适宜游玩季节",
    "著名景点",
)

_TAG_RE = re.compile(r"<[^>]+>")
#: 百科正文里的角标引用长这样：``全年全天开放<sup>10</sup>``。
#: 只去标签会把它变成"全年全天开放10" —— 那个 10 是**参考文献编号**，
#: 留在句子里就是一个会让人读错的数字。所以整块删。
_SUP_RE = re.compile(r"<sup[^>]*>.*?</sup>", re.S | re.I)


def _plain(text: Any) -> str:
    """去 HTML 标签并反转义。

    百科的卡片值里夹着 ``<a target=_blank href="/item/断桥">断桥</a><sup>3</sup>``
    这类链接与角标，原样交给模型会污染正文。``format`` 字段同样带标签，只看 ``value``。
    """
    if not isinstance(text, str) or not text:
        return ""
    cleaned = _SUP_RE.sub("", text)
    cleaned = _TAG_RE.sub("", cleaned)
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def parse_card(raw_cards: Any) -> dict[str, str]:
    """把 ``card[]`` 收成 ``{中文名: 值}``，只保留 :data:`CARD_FIELDS` 里的几项。"""
    fields: dict[str, str] = {}
    for card in raw_cards if isinstance(raw_cards, list) else []:
        if not isinstance(card, dict):
            continue
        name = _plain(card.get("name"))
        if name not in CARD_FIELDS or name in fields:
            continue
        values = card.get("value")
        if not isinstance(values, list):
            continue
        text = "；".join(_plain(item) for item in values if _plain(item))
        if text:
            fields[name] = text
    return fields


def parse_payload(payload: Any, keyword: str = "") -> dict[str, Any]:
    """把接口原始 JSON 收成稳定形状。

    **判存在性用 ``key``/``id``，不用"有没有 error"**：词条不存在时接口返回的是
    ``{}``（空对象），既没有 error 也没有内容。只判 ``if payload:`` 也一样不够 ——
    有些失败会带 ``errno``。
    """
    if not isinstance(payload, dict):
        return {}
    if payload.get("errno") not in (None, 0, "0"):
        return {}
    title = _plain(payload.get("key")) or _plain(payload.get("title"))
    if not title:
        return {}

    result: dict[str, Any] = {
        "title": title,
        "source": "百度百科",
        "url": _plain(payload.get("url")) or _plain(payload.get("totalUrl")) or "",
        "abstract": _plain(payload.get("abstract")),
        "card": parse_card(payload.get("card")),
    }

    image_url = _plain(payload.get("image"))
    if image_url:
        result["image"] = {
            "url": image_url,
            "width": payload.get("imageWidth"),
            "height": payload.get("imageHeight"),
            # ``y`` 表示这是词条摘要图（编辑挑过的那张），比正文里随便一张靠谱
            "summary": _plain(payload.get("isSummaryPic")).lower() in ("y", "yes", "true", "1"),
        }
    if not result["abstract"]:
        result.pop("abstract")
    if not result["card"]:
        result.pop("card")
    if keyword and keyword != title:
        result["keyword"] = keyword
    return result


def lookup(
    keyword: str,
    *,
    length: int = 200,
    session: Any = None,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """按词条名查一次。返回 ``(结果, 错误)``。

    没有这个词条不算错误 —— 返回 ``(None, None)``，由调用方决定说"没有图"还是
    干脆不提。网络/解析问题才给错误字符串。
    """
    name = (keyword or "").strip()
    if not name:
        return None, "BaikeError: empty keyword"

    params = {
        "scope": 103,
        "format": "json",
        "appid": BAIKE_APP_ID,
        "bk_key": name,
        "bk_length": max(50, min(int(length), 600)),
    }
    http = session
    try:
        if http is None:
            http = build_session()
        response = http.get(BAIKE_URL, params=params, timeout=TIMEOUT)
    except Exception as exc:  # noqa: BLE001 —— 连接层异常统一归一
        return None, f"{type(exc).__name__}: {exc}"[:200]

    status = getattr(response, "status_code", 200)
    if status >= 400:
        return None, f"HTTP {status}"

    try:
        payload = response.json()
    except Exception as exc:  # noqa: BLE001 —— 网关错误页常返回 HTML
        return None, f"InvalidJSON: {type(exc).__name__}"

    parsed = parse_payload(payload, name)
    if not parsed:
        # 词条不存在 / 词条存在但无内容，都走这里：**不是错误**
        return None, None
    return parsed, None


# --------------------------------------------------------------------------- #
# 消歧：同一个名字可能指好几个东西
# --------------------------------------------------------------------------- #

#: 标题里出现这些字样，基本可以判定命中的**不是**一个能去的地方。
#: 背景（2026-11-08）：用户问"星光大道（香港）"，`bk_key=星光大道` 命中的是
#: **央视同名节目**，配图是那张红色节目 Logo —— 地图/搜索都对，图完全不对。
_NON_PLACE_HINTS: tuple[str, ...] = (
    "节目",
    "综艺",
    "栏目",
    "电视剧",
    "电影",
    "歌曲",
    "专辑",
    "小说",
    "游戏",
    "软件",
    "漫画",
    "动画",
    "品牌",
)


def _aspect_penalty(info: dict[str, Any]) -> float:
    """近正方形/竖构图的摘要图多半是**徽标、海报、封面**，不是实景。

    只扣分不排除：真到了没得选的时候，一张方形实景也比没有强。
    """
    image = info.get("image") or {}
    try:
        width = float(image.get("width") or 0)
        height = float(image.get("height") or 0)
    except (TypeError, ValueError):
        return 0.0
    if width <= 0 or height <= 0:
        return 0.0
    ratio = width / height
    if ratio < 1.0:
        return -1.5
    if 0.85 <= ratio <= 1.18:  # 正方形：海报、封面、Logo 的典型形状
        return -1.0
    return 0.0


def _scenic_stem(name: str) -> str:
    """把"景名式"观光点还原成它真正的地名：``断桥残雪`` → ``断桥``。

    "西湖十景"这类命名法是个固定套路：**两字地名 + 两字意境**（断桥残雪、
    雷峰夕照、苏堤春晓、曲院风荷、柳浪闻莺、花港观鱼、三潭印月、平湖秋月、
    南屏晚钟、双峰插云）。百科词条往往只收地名那半截 —— "苏堤春晓"查不到，
    "苏堤"有；"断桥残雪"有，但"苏堤春晓"没有。

    只在**带了 ``parent``（所属景区）时**才用它降级查询：脱离景区上下文去剥
    尾字太危险（"黄鹤楼"没有尾字，"橘子洲头"剥成"橘子洲"还算对，但"东方明珠"
    剥成"东方明"就废了）。所以 ``_SCENIC_TAILS`` 只收这些对仗的意境词。
    """
    text = (name or "").strip()
    for tail in _SCENIC_TAILS:
        if len(text) > len(tail) and text.endswith(tail):
            return text[: -len(tail)]
    return ""


def _place_score(
    info: dict[str, Any],
    name: str,
    city: str,
    order: int,
    parent: str = "",
) -> float:
    """给一条候选打分：越像"用户说的那个地方"分越高。"""
    title = str(info.get("title") or "")
    score = 0.0
    if title == name:
        score += 2.0  # 精确命中，但也可能是同名不同物（星光大道就是）
    elif name and name in title:
        score += 2.5  # "香港星光大道" 含 "星光大道"，比精确命中更说明问题
    if city and city in title:
        score += 3.0  # 带城市的那条几乎不会错
    # 景区里的观光点："断桥残雪"词条不写"杭州"，但正文/别名常带"西湖"。
    # 权重低于城市：景区名可能只是词条里提了一句，城市则是归属硬证据。
    if parent and parent in title:
        score += 1.5
    if any(hint in title for hint in _NON_PLACE_HINTS):
        score -= 6.0
    if not (info.get("image") or {}).get("url"):
        score -= 0.5  # 没图的那条对我们没用
    score += _aspect_penalty(info)
    score -= order * 0.1  # 同分时按试的顺序（城市前缀优先）
    return score


def lookup_best(
    keyword: str,
    city: str = "",
    *,
    session: Any = None,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """带城市时先试"城市+名字"，在几条候选里挑最像**地点**的那条。

    为什么要多查几次：百科是**按词条名精确匹配**的，``星光大道`` 直接命中央视
    节目，而用户要的是香港那条，词条名其实叫 ``香港星光大道``。
    换句话说，消歧不能靠"猜测意图"，只能**多试几个名字再比**。

    代价是没额度的（百科接口免 Key），所以多查两次可以接受。
    """
    name = (keyword or "").strip()
    city = (city or "").strip()
    if not name:
        return None, "BaikeError: empty keyword"

    candidates: list[str] = []
    for key in (f"{city}{name}" if city else "", name, f"{name}{city}" if city else ""):
        if key and key not in candidates:
            candidates.append(key)

    best: Optional[dict[str, Any]] = None
    best_score = float("-inf")
    last_error: Optional[str] = None

    for order, key in enumerate(candidates):
        info, error = lookup(key, session=session)
        if error:
            last_error = error
            continue
        if not info:
            continue
        score = _place_score(info, name, city, order)
        if score > best_score:
            best, best_score = info, score

    if best is not None:
        if name not in best.get("title", ""):
            best.setdefault("keyword", name)
        return best, None
    return None, last_error
