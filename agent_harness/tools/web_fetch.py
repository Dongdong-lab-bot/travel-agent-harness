"""``fetch`` 工具：读一个具体网页写了什么，返回正文。

对应需求 FR-07（网页抓取 + 正文抽取 + 截断）。

三个容易踩的坑，这里都处理了：

1. **编码**：中文站点常声明 GBK 或干脆不声明 charset，``requests`` 会退化成
   ISO-8859-1 导致整页乱码 → 用 ``apparent_encoding`` 修正。
2. **正文 vs 导航**：直接取 ``<body>`` 会混入菜单/页脚/广告。
   先用 ``trafilatura`` 抽正文（它专做这个），抽不出再降级到
   ``BeautifulSoup`` 去掉 script/style/nav/footer 等噪声标签。
3. **长文**：整页塞进 messages 会吃光 token 预算 → 按 ``max_chars`` 截断，
   并在返回里明确标注 ``truncated``，让模型知道"后面还有内容，可以换更精确的来源"。

**读取的分层策略：``requests`` 为主，Playwright 有条件兜底**（架构决策 D-11）。

``fetch`` 是本项目的"快读取器"（直接发 HTTP 拿 HTML），``fetch_js`` 是"重读取器"
（起无头 Chromium 渲染）。绝大多数页面用前者就够了，起浏览器是 1~3 秒起步的代价，
所以**不能无条件兜底** —— 只在两条判据命中时才兜，且判据本身是纯函数
（:func:`should_try_js_fallback`），可以离线锁住行为：

    - 抽不到正文，但**源码够大**（内容在 JS 里）；
    - 命中 **JS 挑战类**拦截页（Cloudflare 等，真浏览器能过关）。

反过来，"验证码类拦截"和"源码本身就空"都**不兜**：前者真浏览器也过不去，
后者本来就是登录墙/空页面 —— 这两种情况下起浏览器是确定性的浪费。

兜底**在 ``fetch`` 内部完成**，而不是指望模型自己想起来再调一次 ``fetch_js``。
理由是本项目的一条纪律：**能用确定性代码兜住的，不要押在提示词上**。
"""

from __future__ import annotations

import json
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlparse

import trafilatura
from bs4 import BeautifulSoup

from agent_harness.registry import tool
from agent_harness.tools._http import build_session, err, get_env, tidy_text

__all__ = [
    "fetch",
    "DEFAULT_MAX_CHARS",
    "MIN_MAX_CHARS",
    "MAX_MAX_CHARS",
    "should_try_js_fallback",
    "js_fallback_enabled",
]

DEFAULT_MAX_CHARS = 8000
MIN_MAX_CHARS = 500
MAX_MAX_CHARS = 20000

# 景点并发检索需保留表格、分栏时刻和票价，避免在后台批量拉起浏览器。
poi_static = ContextVar("poi_static", default=False)

#: 正文短于这个长度就认为"抽取失败"，尝试降级方案
_MIN_USEFUL_LEN = 120

#: 能当正文处理的 content-type 片段
_TEXTUAL_TYPES = ("text/", "application/xhtml", "application/xml", "application/json")

#: 抽取正文时要丢掉的噪声标签
_NOISE_TAGS = (
    "script",
    "style",
    "noscript",
    "nav",
    "footer",
    "header",
    "aside",
    "form",
    "iframe",
    "svg",
    "button",
)


def extract_with_bs4(html: str) -> str:
    """降级抽取：去掉噪声标签后取可见文本。纯函数，可离线测试。"""
    if not html:
        return ""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(list(_NOISE_TAGS)):
        tag.decompose()

    root = soup.find("article") or soup.find("main") or soup.body or soup
    lines = [line.strip() for line in root.stripped_strings]
    return "\n".join(line for line in lines if line)


def _usable_title(candidate: str) -> bool:
    """判断一个候选标题是否值得用。

    有些站点的 ``<h1>`` 是计数器、装饰或纯粹的数字，当成标题会给模型噪声
    （实测 ``hangzhou.gov.cn`` 的 ``<h1>`` 就是 ``"3535"``）。
    """
    candidate = candidate.strip()
    if len(candidate) < 2:
        return False
    return any(ch.isalnum() and not ch.isdigit() for ch in candidate)


def extract_title(html: str) -> str:
    """取页面标题：优先 ``<h1>``，不可用则退回 ``<title>``。"""
    if not html:
        return ""
    soup = BeautifulSoup(html, "lxml")
    heading = soup.find("h1")
    if heading:
        title = tidy_text(heading.get_text(" ", strip=True))
        if _usable_title(title):
            return title
    if soup.title:
        return tidy_text(soup.title.get_text(" ", strip=True))
    return ""


def _normalize_encoding(response: Any) -> None:
    """修正中文站点常见的编码误判（不声明 charset 时 requests 默认 ISO-8859-1）。"""
    encoding = (response.encoding or "").lower()
    if encoding in ("", "iso-8859-1", "latin-1", "ascii"):
        apparent = response.apparent_encoding
        if apparent:
            response.encoding = apparent


def _looks_textual(content_type: str) -> bool:
    if not content_type:
        return True  # 服务端没给，先试
    lowered = content_type.lower()
    if any(token in lowered for token in _TEXTUAL_TYPES):
        return True
    return False


#: 反爬拦截页的特征词。
#:
#: 这类页面的阴险之处在于**返回 HTTP 200**，正文只有几十个字，
#: 若当成正常内容喂给模型，模型会以为"我读到了东西"，然后据此编答案。
#: （实测百家号返回 21 字："网络不给力，请稍后重试"，页面标题是"百度安全验证"。）
_BLOCK_HINTS = (
    "百度安全验证",
    "安全验证",
    "验证码",
    "网络不给力",
    "访问受限",
    "请稍后重试",
    "access denied",
    "attention required",
    "just a moment",
    "verify you are human",
    "checking your browser",
    "enable javascript and cookies",
    "robot check",
    "cf-browser-verification",
)


def detect_block_page(title: str, text: str) -> str:
    """如果是反爬拦截页，返回命中的特征词；否则返回空串。"""
    # 正文够长时，偶尔出现"验证码"字样属于正常内容，不做判定
    if len(text) > 600:
        return ""

    haystack = f"{title}\n{text}".lower()
    for hint in _BLOCK_HINTS:
        if hint.lower() in haystack:
            return hint

    # 兜底：超短页面 + 含"验证"字样。
    # 这类页面的标题往往不含上面任何一个词（如携程只返回 11 字"携程旅行验证"）。
    if len(text) < 80 and "验证" in haystack:
        return f"验证页（正文仅 {len(text)} 字）"
    return ""


def _clamp(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(number, high))


# --------------------------------------------------------------------------- #
# 浏览器兜底：``requests`` 为主，Playwright **有条件**兜底
# --------------------------------------------------------------------------- #

#: Cloudflare 那类 **JS 挑战页**：真实浏览器能自己过关，所以值得再试一次。
#: 必须与"验证码 / 人机校验"区分开 —— 后者真浏览器也过不去，
#: 兜底只会白花一次 Chromium 冷启动（1~3 秒、几百 MB 内存）。
_JS_CHALLENGE_MARKERS = frozenset(
    {
        "just a moment",
        "checking your browser",
        "enable javascript and cookies",
        "cf-browser-verification",
    }
)

#: 抽不到正文、但 HTML 有这么大时，才认为"这页要靠 JS 才有内容"。
#:
#: 门槛是必需的：登录墙、纯图片页的 HTML 往往也很小，无脑兜底会把
#: "本来就读不到"的页面也送进浏览器，代价却是确定的。
_JS_MIN_HTML = 1500

#: 兜底开关。默认开启；置 0 / false / no / off 关闭。
#: **离线测试必须关掉它**（``tests/conftest.py`` 有 autouse 夹具），
#: 否则用例会真去启动浏览器 —— 既不快也不可复现。
_JS_FALLBACK_ENV = "FETCH_JS_FALLBACK"


def js_fallback_enabled() -> bool:
    """浏览器兜底是否开启（默认开启）。"""
    return not poi_static.get() and get_env(_JS_FALLBACK_ENV, "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def should_try_js_fallback(
    reason: str, html: str, marker: str = "", text_len: int = 0
) -> str:
    """判断该不该用真实浏览器兜底，返回理由字符串（空串 = 不兜）。

    纯函数，可离线断言。``reason`` 取 ``"thin"``（没抽到像样的正文）或
    ``"blocked"``（命中反爬拦截页）。

    这两条判据不是拍脑袋定的，而且**第一条是实测改出来的**：

    - ``"thin"``：正文短于 :data:`_MIN_USEFUL_LEN` **且** 源码够大
      （>= :data:`_JS_MIN_HTML`）。这里**不能**用 ``text == ""`` 判定 ——
      真实的单页应用外壳往往留一句占位文案（实测本地那个 SPA 演示页
      静态抽取拿到 7 个字："正在加载..."），按"空"判会**整条路径都漏掉**。
      而源码本身也空/极小，多半是登录墙或空页面，起浏览器是确定性的浪费。
    - ``"blocked"``：只认 **JS 挑战类**特征词。``百度安全验证`` 这种是
      IP 信誉拦截 + 验证码，真浏览器照样撞墙，不该兜。
    """
    if not js_fallback_enabled():
        return ""
    if reason == "blocked":
        return "js-challenge" if marker.strip().lower() in _JS_CHALLENGE_MARKERS else ""
    if reason == "thin":
        if text_len < _MIN_USEFUL_LEN and len(html or "") >= _JS_MIN_HTML:
            return "thin-text-but-html-is-big"
    return ""


def _try_js_fallback(
    url: str,
    limit: int,
    html: str,
    *,
    reason: str,
    marker: str = "",
    page_title: str = "",
    text_len: int = 0,
) -> str | None:
    """按策略尝试用真实浏览器重读一次。

    成功返回结果 JSON（形状与 ``fetch`` 一致，另加 ``js_fallback`` 说明原因）；
    不该兜、依赖缺失、浏览器也读不到时返回 ``None``，由调用方返回原本的错误。

    **为什么必须在 ``fetch`` 内部兜，而不是让模型自己再调一次 ``fetch_js``**：
    后者是"押在提示词上" —— 模型可能忘了、也可能不愿多花一次调用。
    能用确定性代码兜住的，不要押在提示词上（架构决策 D-11）。
    """
    why = should_try_js_fallback(reason, html, marker, text_len)
    if not why:
        return None

    # 懒加载：playwright 是可选依赖。模块顶层 import 它会让"没装依赖的环境"
    # 连 import agent_harness.tools 都崩（这条纪律写在项目约定里）。
    from agent_harness.tools.fetch_js import fetch_js

    raw = fetch_js(url, limit)
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(payload, dict) or "content" not in payload:
        # 浏览器也没读出来（登录墙、真验证码、没装依赖），
        # 那就如实返回原本的判据，不要用"兜底失败"覆盖掉真正的原因。
        return None

    # 渲染后**仍然是短正文**时，这次兜底算失败。
    #
    # 这一步是实测补上的：某条候选是搜狐的失效链接，渲染"成功"但只抽出 97 字
    # 站内导航（"404 您访问的页面已经不存在"）。若把它当正文返回，
    # 我们就白花了一次浏览器，还塞给模型一段垃圾 —— 模型会据此编答案，
    # 与反爬拦截页是同一类陷阱。宁可如实报"读不到"，让模型换一条来源。
    if len(str(payload.get("content") or "")) < _MIN_USEFUL_LEN:
        return None

    payload["js_fallback"] = why
    if page_title and not payload.get("title"):
        payload["title"] = page_title
    return json.dumps(payload, ensure_ascii=False)


@tool(
    name="fetch",
    description=(
        "Fetch a web page and return its main text content. "
        "Use when you already know a specific url (usually from `search`) and want "
        "to read WHAT it says. Long pages are truncated; the result tells you how "
        "much was cut so you can pick a more specific source if needed."
    ),
    parameters={
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "description": "absolute http(s) url to read",
            },
            "max_chars": {
                "type": "integer",
                "description": "maximum characters of extracted text to return",
                "default": DEFAULT_MAX_CHARS,
                "minimum": MIN_MAX_CHARS,
                "maximum": MAX_MAX_CHARS,
            },
        },
        "required": ["url"],
    },
)
def fetch(url: str, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """抓取网页并返回正文（JSON 文本）。"""
    if not isinstance(url, str) or not url.strip():
        return err("FetchError: empty url", url=url)

    url = url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return err(
            "FetchError: url must be an absolute http(s) url",
            url=url,
            hint="Use the `search` tool to find a valid url first.",
        )

    limit = _clamp(max_chars, MIN_MAX_CHARS, MAX_MAX_CHARS, DEFAULT_MAX_CHARS)

    # ---------- 抓取 ----------
    try:
        response = build_session().get(url, timeout=(3, 5) if poi_static.get() else 25, allow_redirects=True)
    except Exception as exc:  # noqa: BLE001 —— 一律转错误 JSON
        return err(f"FetchError: {type(exc).__name__}: {exc}"[:300], url=url)

    if response.status_code >= 400:
        return err(
            f"HttpError: {response.status_code}",
            url=url,
            hint="The page refused the request. Try another source.",
        )

    _normalize_encoding(response)
    html = response.text or ""

    if not _looks_textual(response.headers.get("Content-Type", "")):
        return err(
            "UnsupportedContentType",
            url=url,
            content_type=response.headers.get("Content-Type", ""),
            hint="Only html/text pages can be read. This looks like a binary file.",
        )

    # ---------- 抽取正文 ----------
    text = ""
    extractor = "none"
    try:
        if poi_static.get():
            soup = BeautifulSoup(html, "html.parser")
            for tag in soup(list(_NOISE_TAGS)):
                tag.decompose()
            extracted = "\n".join((soup.body or soup).stripped_strings)
        else:
            extracted = trafilatura.extract(
                html,
                include_comments=False,
                include_tables=True,
                url=response.url,
            )
        if extracted:
            text = extracted
            extractor = "poi_static" if poi_static.get() else "trafilatura"
    except Exception:  # noqa: BLE001 —— 抽取失败不是致命错误，走降级
        text = ""

    if len(text) < _MIN_USEFUL_LEN:
        fallback = extract_with_bs4(html)
        if len(fallback) > len(text):
            text = fallback
            extractor = "bs4"

    text = text.strip()

    # 正文短到不像正文 = 没抽到内容。
    #
    # 注意判据是"短"而不是"空"：真实单页应用的外壳常留一句占位文案
    # （实测抽出 7 个字："正在加载..."），若当成正文返回，模型会以为读到了东西
    # 然后据此编答案 —— 与反爬拦截页是同一类陷阱。
    if len(text) < _MIN_USEFUL_LEN:
        page_title = extract_title(html)
        # 短正文 + 源码不小 = 内容在 JS 里，值得用浏览器再读一次
        recovered = _try_js_fallback(
            url,
            limit,
            html,
            reason="thin",
            page_title=page_title,
            text_len=len(text),
        )
        if recovered is not None:
            return recovered
        # 只有"源码明显不小"才判定为读不到；源码本身也小，可能真是一篇极短的
        # 页面，那就照旧把已有的文字当正文返回（不改变既有行为）。
        if not text or len(html) >= _JS_MIN_HTML:
            return err(
                "EmptyContent",
                url=url,
                page_title=page_title,
                chars=len(text),
                hint=(
                    "No readable article text found (the page may need JavaScript, or is "
                    "a login/paywall page). Try the `fetch_js` tool, or a different url."
                ),
            )

    # ---------- 反爬拦截页识别 ----------
    # 必须放在截断之前、且绝不能把拦截页当正文返回（详见 _BLOCK_HINTS 的说明）。
    page_title = extract_title(html)
    marker = detect_block_page(page_title, text)
    if marker:
        # JS 挑战类（Cloudflare 等）真浏览器能过关，值得兜一次；
        # 验证码类兜了也是白兜，直接如实报错。
        recovered = _try_js_fallback(
            url, limit, html, reason="blocked", marker=marker, page_title=page_title
        )
        if recovered is not None:
            return recovered
        return err(
            "BlockedByAntiBot",
            url=url,
            page_title=page_title,
            marker=marker,
            hint=(
                "This site served an anti-bot verification page, not the article. "
                "Read a different url from the search results instead -- news portals, "
                "government sites and official pages are usually readable."
            ),
        )

    # ---------- 截断 ----------
    total_chars = len(text)
    truncated = total_chars > limit
    if truncated:
        text = text[:limit].rstrip() + (
            f"\n\n[... truncated: showed first {limit} of {total_chars} characters; "
            f"ask for a more specific page or a narrower query if you need the rest]"
        )

    payload: dict[str, Any] = {
        "url": url,
        "final_url": response.url,
        "title": page_title,
        "content": text,
        "chars": len(text),
        "total_chars": total_chars,
        "truncated": truncated,
        "extractor": extractor,
    }
    return json.dumps(payload, ensure_ascii=False)
