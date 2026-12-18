"""``search`` 工具：找"去哪里找"，返回候选信息源（title / url / snippet）。

对应需求 FR-06（免 Key，含降级链）。设计要点：

**降级链**（按顺序尝试，第一个拿到结果的胜出）：

    1. ``bocha``  —— 博查 Web Search API（国内授权接口）。仅当 ``.env`` 里配了
       ``BOCHA_API_KEY`` 时启用。**排在免 Key 源之前**：它是正式授权接口
       （有配额、有 SLA、有条款），比"抓别人的结果页 HTML"稳定得多，
       且中文排序针对国内站点优化。响应解析见 :func:`parse_bocha_payload`。
    2. ``tavily`` —— 仅当配了 ``TAVILY_API_KEY`` 时启用。为 LLM 设计的搜索 API，
       返回最干净，但同样是付费 Key，且更偏英文语料，故排在博查之后。
    3. ``baidu``  —— 抓百度结果页，**中文相关性最好**，免 Key 时的主力。
       代价是它的结果链接是 ``baidu.com/link?url=...`` 跳转链，
       需要再发一次请求从 302 的 ``Location`` 里取回真实 URL。
    4. ``bing``   —— 抓 Bing 结果页。免 Key、URL 直接可用，
       但实测中文长查询的相关性明显弱于百度，故作为备源。
    5. ``ddgs``   —— DuckDuckGo（``ddgs`` 库）。免 Key，在能直连的网络下很好用；
       本机因代理不放行而不可达，故排在最后。

**"Key 优先 + 免 Key 保底"不是两个速度档，是两种性质**：读前面的那篇要慢一些 ——
Key 后端是"调用授权服务"（配额耗尽按规则停服），免 Key 后端是"无授权读取"
（随时可能被弹验证码，没有申诉渠道）。所以链子必须两者都有
（对应 docs/数据来源策略.md §3.2 与架构决策 D-11）。

**为什么把百度排在 Bing 前面**（实测依据）：同一查询下百度返回的是
「杭州灵隐寺 · 寺院公告」「2025杭州灵隐寺开放时间一览 · 本地宝」这类精确命中；
而 Bing 对 ``杭州 三日游 攻略`` 与 ``杭州 老人 旅游 景点 推荐`` 两个不同查询
给出了几乎相同的通用结果集。

任一源抛异常或返回空结果都**不中断**，继续试下一个；全部失败才返回错误 JSON。
这让"搜索不可用"变成一个模型看得见的普通事实，而不是把整个会话炸掉
（对应能力 A-11「异常不中断」）。返回里的 ``source`` 字段会**如实报出**
本次是哪个后端出的结果，trace 里能直接看到。
"""

from __future__ import annotations

import json
from typing import Any, Callable
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from agent_harness import tool_cache
from agent_harness.registry import tool
from agent_harness.tools._http import as_int, build_session, err, get_env, tidy_text

__all__ = [
    "search",
    "DEFAULT_MAX_RESULTS",
    "MAX_MAX_RESULTS",
    "parse_bing_html",
    "parse_baidu_html",
    "parse_bocha_payload",
    "bocha_pages",
    "bocha_error_message",
    "resolve_baidu_link",
    "readability_rank",
    "host_of",
    "diversify_by_host",
    "backend_chain",
    "BOCHA_ENDPOINT",
]

DEFAULT_MAX_RESULTS = 5
MAX_MAX_RESULTS = 10

#: 向后端索取的"候选池"大小（在排序与同域限流**之前**）。
#: 池子太小则重排形同虚设，池子太大则百度要多解若干次跳转链（每条一次请求）。
_MIN_POOL = 12
_MAX_POOL = 20

#: Bing 结果页每页大约 10 条
_BING_HOSTS = ("https://www.bing.com", "https://cn.bing.com")


# --------------------------------------------------------------------------- #
# 解析器（纯函数，可离线测试）
# --------------------------------------------------------------------------- #


def parse_bing_html(html: str, limit: int) -> list[dict[str, str]]:
    """从 Bing 结果页 HTML 里抽出候选来源。

    实测选择器：每条结果是一个 ``<li class="b_algo">``，
    标题在 ``h2 a``，摘要在第一个 ``<p>``。
    """
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    items: list[dict[str, str]] = []
    seen: set[str] = set()

    for block in soup.select("li.b_algo"):
        anchor = block.select_one("h2 a")
        if anchor is None:
            continue
        url = (anchor.get("href") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        if url in seen:
            continue
        seen.add(url)

        node = block.select_one("p")
        items.append(
            {
                "title": tidy_text(anchor.get_text(" ", strip=True)),
                "url": url,
                "snippet": tidy_text(node.get_text(" ", strip=True)) if node else "",
            }
        )
        if len(items) >= limit:
            break

    return items


def _clip(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _first_str(raw: dict[str, Any], *keys: str) -> str:
    """按顺序取第一个非空字段。各搜索源字段名不统一，这里做兼容。"""
    for key in keys:
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


#: 实测这些域名对程序化抓取会返回 403 或"安全验证"页 —— 不是"内容不好"，
#: 而是**根本读不到**。把它们在候选里后置，能明显提高 ``search -> fetch``
#: 的端到端成功率。
#:
#: 注意：这里只**排序**、不**过滤**。模型仍然能看到全部候选，
#: 工具只是把"更可能读得到"的排在前面。这样既不隐瞒信息，又提高了任务成功率。
_HARD_TO_READ = (
    "baijiahao.baidu.com",
    "mbd.baidu.com",
    "zhihu.com",
    "zhuanlan.zhihu.com",
    "baike.baidu.com",
    "xiaohongshu.com",
    "weibo.com",
    "douban.com",
    "csdn.net",
    "jianshu.com",
)


def readability_rank(url: str) -> int:
    """0 = 通常读得到，1 = 通常读不到（反爬）。仅用于排序。"""
    host = urlparse(url).netloc.lower()
    for domain in _HARD_TO_READ:
        if host == domain or host.endswith("." + domain):
            return 1
    return 0


#: 同一个域名最多保留几条候选。
#:
#: 这一步是必需的：百度结果里百家号、知乎这类"读不到"的站点经常**占掉一半以上**，
#: 只做排序的话，池子里可读的本来就没几条，重排完前 N 条依然可能全是百家号
#: （实测过：8 条候选里 8 条都是 `baijiahao.baidu.com`，重排毫无作用）。
#: 限制同域条数，能把不同来源铺开，显著提高"至少有一条读得到"的概率。
_MAX_PER_HOST = 2


def host_of(url: str) -> str:
    return urlparse(url or "").netloc.lower()


def diversify_by_host(
    results: list[dict[str, str]], wanted: int, max_per_host: int = _MAX_PER_HOST
) -> list[dict[str, str]]:
    """限制同域名条数，把来源铺开；不足 ``wanted`` 时再用被挤掉的补回。

    输入应**已按可读性排好序**，本函数保持相对顺序（稳定）。
    纯函数，可离线测试。

    关于"补回"：限流的目的是"让别的来源有机会露头"，**不是**"结果变少"。
    所以当池子里翻来覆去只有一个域名时，同域条数会超过 ``max_per_host`` ——
    这是刻意的取舍：宁可来源集中，也不让返回条数凭空缩水。
    """
    kept: list[dict[str, str]] = []
    overflow: list[dict[str, str]] = []
    counts: dict[str, int] = {}

    for item in results:
        if len(kept) >= wanted:
            overflow.append(item)
            continue
        host = host_of(item.get("url", ""))
        if counts.get(host, 0) < max_per_host:
            counts[host] = counts.get(host, 0) + 1
            kept.append(item)
        else:
            overflow.append(item)

    if len(kept) < wanted:
        kept.extend(overflow[: wanted - len(kept)])
    return kept[:wanted]


# --------------------------------------------------------------------------- #
# 各后端（每个都返回 list[dict]；失败就抛异常，由上层决定是否降级）
# --------------------------------------------------------------------------- #


def _search_tavily(query: str, max_results: int) -> list[dict[str, str]]:
    api_key = get_env("TAVILY_API_KEY")
    if not api_key:
        raise RuntimeError("TavilyNotConfigured")

    response = build_session().post(
        "https://api.tavily.com/search",
        json={
            "api_key": api_key,
            "query": query,
            "max_results": max_results,
            "search_depth": "basic",
            "include_answer": False,
        },
        timeout=25,
    )
    response.raise_for_status()
    payload = response.json()

    items: list[dict[str, str]] = []
    for raw in payload.get("results") or []:
        url = _first_str(raw, "url")
        if not url:
            continue
        items.append(
            {
                "title": tidy_text(_first_str(raw, "title")),
                "url": url,
                "snippet": _clip(tidy_text(_first_str(raw, "content", "snippet")), 400),
            }
        )
    return items[:max_results]


#: 明确"读了也没有正文"的页面，直接跳过、不再浪费一次 fetch。
#:
#: 必须用**精确域名**判断。早前用了 ``baidu.com`` 后缀匹配，
#: 结果把 ``baijiahao.baidu.com``（百家号文章页，有真实正文）也一起误杀了，
#: 导致百度源永远返回空结果、静默降级到 Bing。这是一次代价很大的教训。
_SKIP_HOSTS = frozenset(
    {
        "map.baidu.com",  # 地图，纯前端渲染
        "map.360.cn",
        "wappass.baidu.com",  # 百度验证/登录页
        "passport.baidu.com",
        "www.baidu.com",  # 站内
        "baidu.com",
    }
)

#: 百度结果页里摘要的常见容器（版本多变，逐个试）
_BAIDU_SNIPPET_SELECTORS = (
    "div.c-abstract",
    "span.content-right_8Zs40",
    "span.c-color-text",
    "div.c-span-last",
)


def parse_baidu_html(html: str) -> list[tuple[str, str, str]]:
    """从百度结果页抽出 ``(标题, 链接, 摘要)``。

    注意：这里拿到的是 ``https://www.baidu.com/link?url=...`` **跳转链**，
    真实 URL 要由 :func:`resolve_baidu_link` 再解一次。
    """
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()

    for block in soup.select("div.result.c-container, div.result"):
        anchor = block.select_one("h3 a")
        if anchor is None:
            continue
        link = (anchor.get("href") or "").strip()
        title = tidy_text(anchor.get_text(" ", strip=True))
        if not link or not title or link in seen:
            continue
        seen.add(link)

        snippet = ""
        for selector in _BAIDU_SNIPPET_SELECTORS:
            node = block.select_one(selector)
            if node is not None:
                snippet = tidy_text(node.get_text(" ", strip=True))
                if snippet:
                    break
        if not snippet:
            # 兜底：用整块文本减掉标题，剩下的通常就是摘要
            whole = tidy_text(block.get_text(" ", strip=True))
            snippet = whole[len(title):].strip() if whole.startswith(title) else whole

        out.append((title, link, snippet))
    return out


def resolve_baidu_link(
    session: Any, link: str, referer: str = "https://www.baidu.com/"
) -> str:
    """把百度的跳转链解成真实 URL；解不出就返回空串。

    百度对这类请求回 302，真实地址在 ``Location`` 头里。
    注意 ``Referer`` 必须是纯 ASCII —— HTTP 头只能承载 latin-1，
    带中文的 URL 会直接抛 ``UnicodeEncodeError``（踩过一次）。
    """
    if not link.startswith(("http://", "https://")):
        return ""
    if "baidu.com/link" not in link:
        return link  # 已经是真实链接
    try:
        response = session.get(
            link, headers={"Referer": referer}, timeout=12, allow_redirects=False
        )
    except Exception:  # noqa: BLE001 —— 解不出就当这条不可用
        return ""
    location = response.headers.get("Location") or ""
    return location if location.startswith(("http://", "https://")) else ""


def _search_baidu(query: str, max_results: int) -> list[dict[str, str]]:
    session = build_session()
    response = session.get(
        "https://www.baidu.com/s",
        params={"wd": query, "rn": str(max(max_results * 2, 10))},
        headers={"Referer": "https://www.baidu.com/"},
        timeout=20,
    )
    response.raise_for_status()

    results: list[dict[str, str]] = []
    for title, link, snippet in parse_baidu_html(response.text):
        if len(results) >= max_results:
            break
        real_url = resolve_baidu_link(session, link)
        if not real_url:
            continue
        host = urlparse(real_url).netloc.lower()
        if host in _SKIP_HOSTS:
            continue  # 地图/验证页这类，读了也没内容
        results.append(
            {"title": title, "url": real_url, "snippet": _clip(snippet, 400)}
        )
    return results


def _search_bing(query: str, max_results: int) -> list[dict[str, str]]:
    session = build_session()
    last_error: Exception | None = None

    for host in _BING_HOSTS:
        try:
            response = session.get(
                f"{host}/search",
                params={
                    "q": query,
                    "setlang": "zh-Hans",
                    "count": str(min(max(max_results, 10), 20)),
                    "form": "QBLH",
                },
                timeout=20,
            )
            response.raise_for_status()
            items = parse_bing_html(response.text, max_results)
            if items:
                return items
            last_error = RuntimeError("BingEmptyResult")
        except Exception as exc:  # noqa: BLE001 —— 换下一个 host
            last_error = exc

    if last_error is not None:
        raise last_error
    return []


def _search_ddgs(query: str, max_results: int) -> list[dict[str, str]]:
    from ddgs import DDGS

    with DDGS(timeout=15) as client:
        try:
            raw_items = client.text(query, max_results=max_results, region="cn-zh")
        except TypeError:
            # 老版本不认识 region 关键字
            raw_items = client.text(query, max_results=max_results)

    items: list[dict[str, str]] = []
    for raw in raw_items or []:
        if not isinstance(raw, dict):
            continue
        url = _first_str(raw, "href", "url", "link")
        if not url:
            continue
        items.append(
            {
                "title": tidy_text(_first_str(raw, "title")),
                "url": url,
                "snippet": _clip(
                    tidy_text(_first_str(raw, "body", "snippet", "description")), 400
                ),
            }
        )
    return items[:max_results]


# --------------------------------------------------------------------------- #
# 博查 Web Search（国内授权搜索接口，需 BOCHA_API_KEY）
# --------------------------------------------------------------------------- #

BOCHA_ENDPOINT = "https://api.bochaai.com/v1/web-search"

#: 博查单次最多返回 50 条。我们的候选池上限是 20，远在它之下 ——
#: 这点比百度强：百度结果页一次只给 10 条左右，池子其实是"凑"出来的。
_BOCHA_MAX_COUNT = 50


def bocha_error_message(payload: dict) -> str:
    """取博查的错误说明。

    **实测坑**：它的键是 ``message``，不是 ``msg``。第一版体检脚本按 ``msg`` 读，
    结果控制台上只看到 ``msg=None``，白跑一轮才知道是额度问题。
    """
    return str(payload.get("message") or payload.get("msg") or "").strip()


def bocha_pages(payload: dict) -> dict:
    """取响应里的 ``webPages`` 字典。

    **实测坑**：它的位置有两种说法 —— 官方示例放在**顶层**，
    而多数第三方集成文档写在 ``data.`` 下面。两边都兜，取到就返回。
    只按一种写法实现的话，换一份文档抄就会踩空。
    """
    for candidate in (payload.get("data"), payload):
        if isinstance(candidate, dict) and isinstance(candidate.get("webPages"), dict):
            return candidate["webPages"]
    return {}


def parse_bocha_payload(payload: dict) -> list[dict[str, str]]:
    """把博查响应体转成统一的候选列表 ``[{title, url, snippet}]``。

    纯函数，可离线测试（:mod:`scripts.probe_bocha_key` 也复用它，
    这样"体检脚本"和"工具实现"永远同一套判据）。
    """
    items: list[dict[str, str]] = []
    for raw in bocha_pages(payload).get("value") or []:
        if not isinstance(raw, dict):
            continue
        url = _first_str(raw, "url")
        if not url.startswith(("http://", "https://")):
            continue
        # 预览优先用 snippet（短、稳定）；为空时回落到 summary。
        # 请求里之所以带 ``summary: true``：同一个调用不加钱、也不变慢，
        # 而部分结果不给 snippet —— 此时长摘要是唯一可用的预览，
        # 有它模型常常不必再 fetch 一次（读公开攻略正是这个场景）。
        preview = _first_str(raw, "snippet") or _first_str(raw, "summary")
        items.append(
            {
                "title": tidy_text(_first_str(raw, "name", "title")),
                "url": url,
                "snippet": _clip(tidy_text(preview), 400),
            }
        )
    return items


def _search_bocha(query: str, max_results: int) -> list[dict[str, str]]:
    api_key = get_env("BOCHA_API_KEY")
    if not api_key:
        raise RuntimeError("BochaNotConfigured")

    response = build_session().post(
        BOCHA_ENDPOINT,
        json={
            "query": query,
            "count": max(1, min(int(max_results), _BOCHA_MAX_COUNT)),
            "freshness": "noLimit",
            "summary": True,
        },
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        timeout=25,
    )

    # 失败形态**两处都要看**：既可能改 HTTP 状态码，也可能在 body 里回 ``code``；
    # 而 ``code`` 是**字符串**（实测 ``"403"``）—— 用 isinstance(x, int) 会漏判，
    # 把"额度耗尽"当成成功。失败一律抛异常，由上层降级链记录并换下一个源。
    try:
        payload = response.json()
    except ValueError:
        payload = {}

    status = response.status_code
    code = as_int(payload.get("code"))
    bad = status != 200 or (code is not None and code not in (0, 200))
    if bad:
        effective = code if code not in (None, 0, 200) else status
        raise RuntimeError(
            f"BochaHttp{effective}: {bocha_error_message(payload) or 'no message'}"
        )

    return parse_bocha_payload(payload)[:max_results]


def backend_chain() -> list[tuple[str, Callable[[str, int], list[dict[str, str]]]]]:
    """按优先级给出本次可用的后端列表。

    "有 Key 才进链"是这套机制的关键：没配 Key 的后端**静默跳过**，
    而不是报错 —— 所以既支持"只用免 Key 源"，也支持"Key 为主、免 Key 保底"。
    """
    chain: list[tuple[str, Callable[[str, int], list[dict[str, str]]]]] = []
    if get_env("BOCHA_API_KEY"):
        chain.append(("bocha", _search_bocha))
    if get_env("TAVILY_API_KEY"):
        chain.append(("tavily", _search_tavily))
    chain.append(("baidu", _search_baidu))
    chain.append(("bing", _search_bing))
    chain.append(("ddgs", _search_ddgs))
    return chain


# --------------------------------------------------------------------------- #
# 工具本体
# --------------------------------------------------------------------------- #


def _search_cache_key(query: str, max_results: int = DEFAULT_MAX_RESULTS) -> str | None:
    """单轮缓存 key：查询去首尾空白、条数钳到合法范围后再归一。"""
    if not isinstance(query, str) or not query.strip():
        return None
    try:
        wanted = int(max_results)
    except (TypeError, ValueError):
        wanted = DEFAULT_MAX_RESULTS
    wanted = max(1, min(wanted, MAX_MAX_RESULTS))
    return tool_cache.make_key("search", [query.strip(), wanted], {})


@tool(
    name="search",
    description=(
        "Web search. Returns candidate sources (title/url/snippet). "
        "Use when you don't know WHERE to find information, then read the most "
        "promising url with the `fetch` tool. Prefer several short keyword queries."
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "search keywords, e.g. '杭州 西湖 老人 游览路线'",
            },
            "max_results": {
                "type": "integer",
                "description": "how many candidate sources to return (1-10)",
                "default": DEFAULT_MAX_RESULTS,
                "minimum": 1,
                "maximum": MAX_MAX_RESULTS,
            },
        },
        "required": ["query"],
    },
)
@tool_cache.cached(_search_cache_key)
def search(query: str, max_results: int = DEFAULT_MAX_RESULTS) -> str:
    """搜索网页，返回候选来源列表（JSON 文本）。"""
    if not isinstance(query, str) or not query.strip():
        return err("SearchError: empty query", query=query, source="none", results=[])

    query = query.strip()
    try:
        wanted = int(max_results)
    except (TypeError, ValueError):
        wanted = DEFAULT_MAX_RESULTS
    wanted = max(1, min(wanted, MAX_MAX_RESULTS))

    # 先向后端要多一些候选，排序 + 同域限流之后再截断到 wanted。
    # 直接按 wanted 取会让"重排"失去意义：池子里可读的本来就没几条。
    pool = min(max(wanted * 2, _MIN_POOL), _MAX_POOL)

    attempts: list[dict[str, str]] = []
    for source, backend in backend_chain():
        try:
            results = backend(query, pool)
        except Exception as exc:  # noqa: BLE001 —— 降级，不中断
            attempts.append(
                {"source": source, "error": f"{type(exc).__name__}: {exc}"[:300]}
            )
            continue

        if not results:
            attempts.append({"source": source, "error": "EmptyResult"})
            continue

        # 稳定排序：只把"通常读不到"的挪到后面，组内保持源原顺序
        ordered = sorted(results, key=lambda item: readability_rank(item["url"]))
        ordered = diversify_by_host(ordered, wanted)
        return json.dumps(
            {"query": query, "source": source, "results": ordered},
            ensure_ascii=False,
        )

    return json.dumps(
        {
            "error": "AllSearchSourcesFailed",
            "hint": (
                "Search is unavailable right now. If you already know a URL, "
                "call `fetch` directly; otherwise tell the user what you could not verify."
            ),
            "query": query,
            "source": "none",
            "results": [],
            "attempts": attempts,
        },
        ensure_ascii=False,
    )
