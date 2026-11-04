"""联网工具（search / fetch）的离线测试。

**全程不联网、不需要 API Key**：所有网络出入口都被替换成假对象，
因此 CI 或断网时同样能证明"降级链、解析、截断、异常包装"这些逻辑是对的。

真实联网只在 ``examples/`` 与手工冒烟时验证。
"""

from __future__ import annotations

import json

import pytest

from agent_harness.tools import web_fetch, web_search
from agent_harness.tools._http import tidy_text

# ----------------------------------------------------------------------
# 假对象
# ----------------------------------------------------------------------


class FakeResponse:
    def __init__(
        self,
        text: str = "",
        status_code: int = 200,
        url: str = "https://example.com/page",
        headers: dict | None = None,
        encoding: str = "utf-8",
        apparent_encoding: str = "utf-8",
        payload: dict | None = None,
    ):
        self.text = text
        self.status_code = status_code
        self.url = url
        self.headers = headers if headers is not None else {"Content-Type": "text/html"}
        self.encoding = encoding
        self.apparent_encoding = apparent_encoding
        self._payload = payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict:
        if self._payload is None:
            raise ValueError("响应体不是 JSON")
        return self._payload


class FakeSession:
    """替代 requests.Session：get()/post() 返回预设响应或抛预设异常。"""

    def __init__(self, response: FakeResponse | None = None, exc: Exception | None = None):
        self.response = response
        self.exc = exc
        self.calls: list[tuple[str, dict]] = []
        self.posts: list[tuple[str, dict]] = []

    def get(self, url: str, **kwargs):
        self.calls.append((url, kwargs))
        if self.exc is not None:
            raise self.exc
        assert self.response is not None, "FakeSession 未配置响应"
        return self.response

    def post(self, url: str, **kwargs):
        self.posts.append((url, kwargs))
        if self.exc is not None:
            raise self.exc
        assert self.response is not None, "FakeSession 未配置响应"
        return self.response


BING_HTML = """
<html><body><ol id="b_results">
  <li class="b_algo">
    <h2><a href="https://zhuanlan.zhihu.com/p/370378521">杭州<strong>旅游</strong> ： 西湖 十景怎么逛</a></h2>
    <div class="b_caption"><p>2023年6月14日 · 西湖十景的详细介绍与游览顺序。</p></div>
  </li>
  <li class="b_algo">
    <h2><a href="https://www.sohu.com/a/1034341072">2026 杭州旅游 实用 攻略</a></h2>
    <p>很多外地游客第一次来杭州，常常不知道景点怎么选。</p>
  </li>
  <li class="b_algo">
    <h2><a href="/local/redirect">相对链接应被跳过</a></h2>
    <p>这条不是绝对 URL。</p>
  </li>
  <li class="b_algo">
    <h2><a href="https://zhuanlan.zhihu.com/p/370378521">重复链接应被去重</a></h2>
    <p>同一个 URL 出现两次。</p>
  </li>
</ol></body></html>
"""


def _load(text: str) -> dict:
    return json.loads(text)


def _chain(*pairs):
    """构造一个假的后端链：[(名字, 行为), ...]，行为为 callable 或异常实例。"""

    def make(behavior):
        if isinstance(behavior, Exception):
            def boom(query, limit):  # noqa: ANN001
                raise behavior

            return boom
        return behavior

    return [(name, make(behavior)) for name, behavior in pairs]


# ----------------------------------------------------------------------
# 文本清理与 Bing 解析（纯函数）
# ----------------------------------------------------------------------


def test_tidy_text_removes_extra_spaces_around_chinese_punctuation():
    assert tidy_text("杭州旅游 ： 西湖 十景（内含 美食 ）") == "杭州旅游：西湖十景（内含美食）"


def test_tidy_text_keeps_english_words_separated():
    assert tidy_text("Ueno  Zoo   Official") == "Ueno Zoo Official"


def test_parse_bing_html_extracts_title_url_snippet():
    items = web_search.parse_bing_html(BING_HTML, limit=10)
    assert len(items) == 2, "应跳过相对链接并去重"
    first = items[0]
    assert first["url"] == "https://zhuanlan.zhihu.com/p/370378521"
    assert first["title"] == "杭州旅游：西湖十景怎么逛"
    assert "西湖十景" in first["snippet"]


def test_parse_bing_html_respects_limit():
    assert len(web_search.parse_bing_html(BING_HTML, limit=1)) == 1


def test_parse_bing_html_handles_empty_input():
    assert web_search.parse_bing_html("", limit=5) == []


def test_parse_bing_html_skips_blocks_without_anchor():
    html = '<li class="b_algo"><p>没有链接</p></li>'
    assert web_search.parse_bing_html(html, limit=5) == []


# ----------------------------------------------------------------------
# 百度：解析 + 跳转链还原
# ----------------------------------------------------------------------

BAIDU_HTML = """
<html><body>
  <div class="result c-container">
    <h3 class="t"><a href="https://www.baidu.com/link?url=abc">杭州灵隐寺 - 寺院公告</a></h3>
    <div class="c-abstract">杭州灵隐寺官方网站，发布寺院公告与法会信息。</div>
  </div>
  <div class="result c-container">
    <h3 class="t"><a href="https://www.baidu.com/link?url=def">2025杭州灵隐寺开放时间一览 - 杭州本地宝</a></h3>
    <div class="c-abstract">灵隐寺开放时间 06:30-18:00，售票截止 17:30。</div>
  </div>
</body></html>
"""


class FakeRedirect:
    """只关心 Location 头的假响应。"""

    def __init__(self, location: str = ""):
        self.headers = {"Location": location}


class FakeRedirectSession:
    def __init__(self, location: str = "", exc: Exception | None = None):
        self.location = location
        self.exc = exc

    def get(self, url: str, **kwargs):
        if self.exc is not None:
            raise self.exc
        return FakeRedirect(self.location)


class FakeBaiduSession:
    """结果页返回固定 HTML，跳转链按顺序返回预设 Location。"""

    def __init__(self, search_html: str, locations: list[str]):
        self.search_html = search_html
        self.locations = list(locations)
        self.calls: list[str] = []

    def get(self, url: str, **kwargs):
        self.calls.append(url)
        if "baidu.com/s" in url:
            return FakeResponse(text=self.search_html)
        return FakeRedirect(self.locations.pop(0) if self.locations else "")


def test_parse_baidu_html_extracts_triples():
    items = web_search.parse_baidu_html(BAIDU_HTML)
    assert len(items) == 2
    title, link, snippet = items[0]
    assert title == "杭州灵隐寺 - 寺院公告"
    assert link.startswith("https://www.baidu.com/link")
    assert "寺院公告" in snippet


def test_parse_baidu_html_falls_back_to_block_text():
    html = (
        '<div class="result c-container"><h3><a href="https://x/link?url=1">标题</a></h3>'
        "摘要文字在这里</div>"
    )
    assert web_search.parse_baidu_html(html)[0][2] == "摘要文字在这里"


def test_parse_baidu_html_on_empty_input():
    assert web_search.parse_baidu_html("") == []


def test_resolve_baidu_link_follows_location_header():
    session = FakeRedirectSession("https://www.lingyinsi.org/list_57.html")
    got = web_search.resolve_baidu_link(session, "https://www.baidu.com/link?url=abc")
    assert got == "https://www.lingyinsi.org/list_57.html"


def test_resolve_baidu_link_passes_through_real_url():
    session = FakeRedirectSession()
    assert web_search.resolve_baidu_link(session, "https://a.com/x") == "https://a.com/x"


def test_resolve_baidu_link_returns_empty_on_network_error():
    session = FakeRedirectSession(exc=RuntimeError("blocked"))
    assert web_search.resolve_baidu_link(session, "https://www.baidu.com/link?url=x") == ""


def test_resolve_baidu_link_ignores_non_http_location():
    session = FakeRedirectSession("javascript:void(0)")
    assert web_search.resolve_baidu_link(session, "https://www.baidu.com/link?url=x") == ""


def test_resolve_baidu_link_rejects_relative_link():
    assert web_search.resolve_baidu_link(FakeRedirectSession(), "/link?url=1") == ""


def test_search_baidu_resolves_links_and_skips_baidu_hosts(monkeypatch):
    """百度自家聚合页（如 map.baidu.com）读了没内容，必须跳过。"""
    session = FakeBaiduSession(
        BAIDU_HTML,
        ["https://www.lingyinsi.org/list_57.html", "https://map.baidu.com/"],
    )
    monkeypatch.setattr(web_search, "build_session", lambda: session)
    results = web_search._search_baidu("灵隐寺 门票", 5)
    assert len(results) == 1
    assert results[0]["url"] == "https://www.lingyinsi.org/list_57.html"
    assert results[0]["title"].startswith("杭州灵隐寺")


def test_search_baidu_keeps_baijiahao_articles(monkeypatch):
    """百家号是真实文章页，**不能**被当成"百度自家页面"误杀。

    这是踩过的真实 bug：用 ``baidu.com`` 后缀匹配时，百家号全被过滤掉，
    导致百度源永远返回空结果、静默降级到 Bing。
    """
    session = FakeBaiduSession(
        BAIDU_HTML,
        [
            "https://baijiahao.baidu.com/s?id=1874298842288190423",
            "https://mbd.baidu.com/newspage/data/landingsuper?nid=dt_1",
        ],
    )
    monkeypatch.setattr(web_search, "build_session", lambda: session)
    results = web_search._search_baidu("杭州 三日游", 5)
    assert len(results) == 2, "百家号文章页必须保留"
    assert results[0]["url"].startswith("https://baijiahao.baidu.com/")


# ----------------------------------------------------------------------
# search：降级链
# ----------------------------------------------------------------------


def test_search_uses_first_working_backend(monkeypatch):
    good = lambda q, n: [{"title": "A", "url": "https://a.com", "snippet": "s"}]  # noqa: E731
    monkeypatch.setattr(web_search, "backend_chain", lambda: _chain(("primary", good)))
    payload = _load(web_search.search("杭州"))
    assert payload["source"] == "primary"
    assert payload["query"] == "杭州"
    assert len(payload["results"]) == 1


def test_search_falls_back_when_primary_raises(monkeypatch):
    good = lambda q, n: [{"title": "B", "url": "https://b.com", "snippet": ""}]  # noqa: E731
    monkeypatch.setattr(
        web_search,
        "backend_chain",
        lambda: _chain(("primary", RuntimeError("boom")), ("secondary", good)),
    )
    payload = _load(web_search.search("杭州"))
    assert payload["source"] == "secondary", "主源异常必须自动降级"


def test_search_falls_back_when_primary_returns_empty(monkeypatch):
    good = lambda q, n: [{"title": "B", "url": "https://b.com", "snippet": ""}]  # noqa: E731
    monkeypatch.setattr(
        web_search,
        "backend_chain",
        lambda: _chain(("primary", lambda q, n: []), ("secondary", good)),
    )
    assert _load(web_search.search("杭州"))["source"] == "secondary"


def test_search_all_sources_fail_returns_error_json(monkeypatch):
    monkeypatch.setattr(
        web_search,
        "backend_chain",
        lambda: _chain(("a", RuntimeError("x")), ("b", RuntimeError("y"))),
    )
    payload = _load(web_search.search("杭州"))
    assert payload["error"] == "AllSearchSourcesFailed"
    assert payload["results"] == []
    assert payload["source"] == "none"
    assert len(payload["attempts"]) == 2, "应记录每个源的失败原因，便于排查"
    assert "hint" in payload


def test_search_never_raises_even_on_unexpected_error(monkeypatch):
    monkeypatch.setattr(
        web_search,
        "backend_chain",
        lambda: _chain(("weird", ValueError("unexpected"))),
    )
    out = web_search.search("x")
    assert isinstance(out, str)
    assert "error" in _load(out)


def test_search_empty_query_returns_error():
    payload = _load(web_search.search("   "))
    assert "error" in payload
    assert payload["results"] == []


def test_search_clamps_max_results(monkeypatch):
    captured: list[int] = []

    def spy(query, limit):
        captured.append(limit)
        return [{"title": "t", "url": "https://x.com", "snippet": ""} for _ in range(limit)]

    monkeypatch.setattr(web_search, "backend_chain", lambda: _chain(("s", spy)))

    assert len(_load(web_search.search("q", max_results=999))["results"]) == web_search.MAX_MAX_RESULTS
    assert len(_load(web_search.search("q", max_results=0))["results"]) == 1
    web_search.search("q", max_results="not-a-number")

    # 后端收到的是"候选池"而不是 wanted —— 池子另有上下限
    assert captured, "应至少调用过后端一次"
    assert all(web_search._MIN_POOL <= size <= web_search._MAX_POOL for size in captured)


# ----------------------------------------------------------------------
# 候选池与同域限流（阶段四修复：W1 全候选都读不到的根因）
# ----------------------------------------------------------------------


def test_diversify_by_host_limits_same_domain():
    """有别的来源可选时，同一个域名不能占满结果。"""
    pool = [
        {"title": f"百家号{i}", "url": f"https://baijiahao.baidu.com/s?id={i}", "snippet": ""}
        for i in range(6)
    ] + [
        {"title": "本地宝", "url": "https://hz.bendibao.com/a", "snippet": ""},
        {"title": "搜狐", "url": "https://www.sohu.com/b", "snippet": ""},
    ]
    kept = web_search.diversify_by_host(pool, wanted=4)
    hosts = [web_search.host_of(item["url"]) for item in kept]
    assert hosts.count("baijiahao.baidu.com") == web_search._MAX_PER_HOST
    assert "hz.bendibao.com" in hosts and "www.sohu.com" in hosts


def test_diversify_by_host_backfills_when_sources_run_out():
    """来源本来就不够时要补回，不能因为限流把结果变少。"""
    pool = [
        {"title": f"t{i}", "url": f"https://same.com/p{i}", "snippet": ""}
        for i in range(5)
    ]
    assert len(web_search.diversify_by_host(pool, wanted=4)) == 4


def test_diversify_by_host_keeps_order_and_count():
    pool = [
        {"title": "a", "url": "https://a.com/1", "snippet": ""},
        {"title": "b", "url": "https://b.com/1", "snippet": ""},
        {"title": "c", "url": "https://c.com/1", "snippet": ""},
    ]
    kept = web_search.diversify_by_host(pool, wanted=2)
    assert [item["url"] for item in kept] == ["https://a.com/1", "https://b.com/1"]


def test_search_surfaces_readable_source_from_a_hostile_pool(monkeypatch):
    """阶段四真实现象：百度返回的前 8 条**全是百家号**，全部 `BlockedByAntiBot`。

    原来的实现按 wanted 直接截断，池子里可读的本来就一条没有，重排毫无意义。
    修法是把候选池放大（12~20 条），再排序 + 同域限流后截断。
    这个用例固定住"池子里有可读来源时，它必须出现在结果中"。
    """
    pool = [
        {"title": f"百家号{i}", "url": f"https://baijiahao.baidu.com/s?id={i}", "snippet": ""}
        for i in range(8)
    ] + [
        {"title": "本地宝", "url": "https://hz.bendibao.com/live/1.shtm", "snippet": ""},
        {"title": "政府网", "url": "https://www.hangzhou.gov.cn/art/1", "snippet": ""},
    ]
    monkeypatch.setattr(
        web_search, "backend_chain", lambda: _chain(("s", lambda q, n: list(pool)))
    )
    payload = _load(web_search.search("q", max_results=5))
    urls = [item["url"] for item in payload["results"]]

    assert len(urls) == 5, "候选池足够大时仍应返回 wanted 条"
    assert any("bendibao" in url or "hangzhou.gov.cn" in url for url in urls), (
        "池子里可读的来源必须浮到结果里，否则 fetch 阶段必然全军覆没"
    )


def test_search_requests_bigger_pool_than_wanted(monkeypatch):
    seen: dict[str, int] = {}

    def spy(query, limit):
        seen["limit"] = limit
        return [{"title": "t", "url": "https://x.com", "snippet": ""}]

    monkeypatch.setattr(web_search, "backend_chain", lambda: _chain(("s", spy)))
    web_search.search("q", max_results=3)
    assert seen["limit"] > 3, "要向后者多要一些候选，排序才有腾挪空间"


def test_search_result_matches_contract_shape(monkeypatch):
    item = {"title": "t", "url": "https://x.com", "snippet": "s"}
    monkeypatch.setattr(web_search, "backend_chain", lambda: _chain(("s", lambda q, n: [item])))
    payload = _load(web_search.search("q", max_results=3))
    assert set(payload) == {"query", "source", "results"}
    assert set(payload["results"][0]) == {"title", "url", "snippet"}


def test_backend_chain_puts_key_backends_first(monkeypatch):
    """配了 Key 的后端排最前；没配就**静默跳过**，免 Key 源保底。"""
    monkeypatch.setattr(web_search, "get_env", lambda name, default="": "fake-key")
    names = [name for name, _ in web_search.backend_chain()]
    assert names[:2] == ["bocha", "tavily"], (
        "博查排在最前：它是主力授权搜索接口，中文排序针对国内站点优化"
    )

    monkeypatch.setattr(web_search, "get_env", lambda name, default="": "")
    names = [name for name, _ in web_search.backend_chain()]
    assert "bocha" not in names, "没配 Key 时必须静默跳过，而不是报错"
    assert "tavily" not in names
    assert names[0] == "baidu", "没有 Key 时百度是主力源（中文相关性最好）"
    assert names.index("baidu") < names.index("bing"), "Bing 是备源，排在百度之后"


# ----------------------------------------------------------------------
# fetch：抽取 / 截断 / 异常
# ----------------------------------------------------------------------


def _patch_session(monkeypatch, **kwargs) -> FakeSession:
    session = FakeSession(**kwargs)
    monkeypatch.setattr(web_fetch, "build_session", lambda: session)
    return session


LONG_ARTICLE = (
    "<html><head><title>杭州三日游攻略</title></head><body>"
    "<nav>首页 关于 联系</nav>"
    "<article><h1>杭州三日游</h1>"
    + "<p>西湖是杭州最著名的景点，适合老年人慢慢游览，建议安排半天时间。</p>" * 20
    + "</article><footer>版权所有</footer></body></html>"
)


def test_fetch_extracts_article_text(monkeypatch):
    _patch_session(monkeypatch, response=FakeResponse(text=LONG_ARTICLE))
    payload = _load(web_fetch.fetch("https://example.com/a"))
    assert "西湖" in payload["content"]
    assert payload["extractor"] in ("trafilatura", "bs4")
    assert payload["truncated"] is False
    assert payload["total_chars"] == payload["chars"]


def test_fetch_returns_title(monkeypatch):
    _patch_session(monkeypatch, response=FakeResponse(text=LONG_ARTICLE))
    assert _load(web_fetch.fetch("https://example.com/a"))["title"] == "杭州三日游"


def test_fetch_truncates_long_content(monkeypatch):
    _patch_session(monkeypatch, response=FakeResponse(text=LONG_ARTICLE))
    payload = _load(web_fetch.fetch("https://example.com/a", max_chars=500))
    assert payload["truncated"] is True
    assert payload["total_chars"] > 500
    assert "truncated" in payload["content"], "应在正文里提示模型内容被截断"


def test_fetch_clamps_max_chars(monkeypatch):
    _patch_session(monkeypatch, response=FakeResponse(text=LONG_ARTICLE))
    payload = _load(web_fetch.fetch("https://example.com/a", max_chars=10_000_000))
    assert payload["truncated"] is False, "超范围值应被钳制而不是原样使用"


def test_fetch_rejects_relative_url():
    assert "error" in _load(web_fetch.fetch("/local/page"))


def test_fetch_rejects_non_http_scheme():
    assert "error" in _load(web_fetch.fetch("ftp://example.com/x"))


def test_fetch_rejects_empty_url():
    assert "error" in _load(web_fetch.fetch("   "))


def test_fetch_http_error_returns_error_json(monkeypatch):
    _patch_session(monkeypatch, response=FakeResponse(status_code=404, text=""))
    payload = _load(web_fetch.fetch("https://example.com/missing"))
    assert "error" in payload
    assert payload["hint"], "错误应给出下一步建议，让模型能换策略"


def test_fetch_network_exception_returns_error_json(monkeypatch):
    _patch_session(monkeypatch, exc=ConnectionError("proxy failed"))
    payload = _load(web_fetch.fetch("https://example.com/a"))
    assert "error" in payload


def test_fetch_rejects_binary_content_type(monkeypatch):
    _patch_session(
        monkeypatch,
        response=FakeResponse(text="%PDF-1.4", headers={"Content-Type": "application/pdf"}),
    )
    payload = _load(web_fetch.fetch("https://example.com/a.pdf"))
    assert payload["error"] == "UnsupportedContentType"


def test_fetch_empty_page_returns_error(monkeypatch):
    empty = "<html><head><script>var a=1;</script></head><body></body></html>"
    _patch_session(monkeypatch, response=FakeResponse(text=empty))
    assert web_fetch.fetch("https://example.com/empty")  # 不抛异常即可
    payload = _load(web_fetch.fetch("https://example.com/empty"))
    assert "error" in payload


def test_fetch_never_raises(monkeypatch):
    _patch_session(monkeypatch, exc=RuntimeError("unexpected"))
    assert isinstance(web_fetch.fetch("https://example.com/a"), str)


def test_extract_with_bs4_drops_noise_tags():
    text = web_fetch.extract_with_bs4(LONG_ARTICLE)
    assert "西湖" in text
    assert "首页 关于 联系" not in text, "导航应被剔除"
    assert "版权所有" not in text, "页脚应被剔除"


def test_normalize_encoding_fixes_iso_8859_1_guess():
    response = FakeResponse(encoding="iso-8859-1", apparent_encoding="gbk")
    web_fetch._normalize_encoding(response)
    assert response.encoding == "gbk"


def test_normalize_encoding_keeps_explicit_utf8():
    response = FakeResponse(encoding="utf-8", apparent_encoding="gbk")
    web_fetch._normalize_encoding(response)
    assert response.encoding == "utf-8"


def test_extract_title_prefers_h1():
    html = "<html><head><title>站点名</title></head><body><h1>真正的标题</h1></body></html>"
    assert web_fetch.extract_title(html) == "真正的标题"


def test_extract_title_falls_back_when_h1_is_junk():
    """实测 hangzhou.gov.cn 的 <h1> 是 "3535"，不能当标题用。"""
    html = '<html><head><title>杭州市人民政府门户网站</title></head><body><h1>3535</h1></body></html>'
    assert web_fetch.extract_title(html) == "杭州市人民政府门户网站"


def test_extract_title_handles_missing_title():
    assert web_fetch.extract_title("") == ""
    assert web_fetch.extract_title("<html><body><p>无标题</p></body></html>") == ""


# ----------------------------------------------------------------------
# 可读性排序（只排序、不过滤）
# ----------------------------------------------------------------------


def test_readability_rank_flags_known_hard_hosts():
    assert web_search.readability_rank("https://zhuanlan.zhihu.com/p/1") == 1
    assert web_search.readability_rank("https://baijiahao.baidu.com/s?id=1") == 1
    assert web_search.readability_rank("https://www.sohu.com/a/1") == 0
    assert web_search.readability_rank("https://m.hz.bendibao.com/mip/1.shtm") == 0


def test_search_puts_hard_to_read_hosts_last(monkeypatch):
    pool = [
        {"title": "知乎", "url": "https://zhuanlan.zhihu.com/p/1", "snippet": ""},
        {"title": "搜狐", "url": "https://www.sohu.com/a/1", "snippet": ""},
        {"title": "百家号", "url": "https://baijiahao.baidu.com/s?id=1", "snippet": ""},
        {"title": "本地宝", "url": "https://m.hz.bendibao.com/mip/1.shtm", "snippet": ""},
    ]
    monkeypatch.setattr(
        web_search, "backend_chain", lambda: _chain(("s", lambda q, n: list(pool)))
    )
    payload = _load(web_search.search("q", max_results=4))
    urls = [item["url"] for item in payload["results"]]

    assert urls[0] == "https://www.sohu.com/a/1", "通常可读的应排在前面"
    assert urls[1] == "https://m.hz.bendibao.com/mip/1.shtm"
    assert set(urls[2:]) == {
        "https://zhuanlan.zhihu.com/p/1",
        "https://baijiahao.baidu.com/s?id=1",
    }
    assert len(urls) == 4, "只排序不过滤：四条候选必须全部保留"


# ----------------------------------------------------------------------
# 反爬拦截页识别
# ----------------------------------------------------------------------

BAIDU_BLOCK_PAGE = (
    "<html><head><title>百度安全验证</title></head><body>"
    "<p>网络不给力，请稍后重试</p><p>返回首页 问题反馈</p></body></html>"
)


def test_fetch_detects_antibot_page(monkeypatch):
    """拦截页会返回 HTTP 200 + 二十来字——绝不能当成正文喂给模型。"""
    _patch_session(monkeypatch, response=FakeResponse(text=BAIDU_BLOCK_PAGE))
    payload = _load(web_fetch.fetch("https://baijiahao.baidu.com/s?id=1"))
    assert payload["error"] == "BlockedByAntiBot"
    assert payload["marker"], "应说明命中了哪个特征词，便于排查"
    assert payload["hint"], "应提示模型换个来源"


def test_detect_block_page_ignores_long_articles():
    """长文里偶尔出现"验证码"字样是正常内容，不能误判。"""
    text = "本文介绍杭州旅游。景区购票需要手机验证码。" * 60
    assert len(text) > 600
    assert web_fetch.detect_block_page("杭州三日游攻略", text) == ""


def test_detect_block_page_passes_normal_short_page():
    assert web_fetch.detect_block_page("杭州三日游", "西湖是杭州最著名的景点。") == ""


def test_detect_block_page_catches_english_challenge():
    html_title = "Just a moment..."
    assert web_fetch.detect_block_page(html_title, "Checking your browser") != ""


def test_detect_block_page_catches_short_captcha_page():
    """携程只返回 11 字"携程旅行验证"，标题里没有上面任何一个特征词。"""
    assert web_fetch.detect_block_page("携程旅行验证", "携程旅行验证 请完成验证") != ""


def test_fetch_flags_short_captcha_page_as_blocked(monkeypatch):
    page = (
        "<html><head><title>携程旅行验证</title></head>"
        "<body><div>携程旅行验证 请稍候</div></body></html>"
    )
    _patch_session(monkeypatch, response=FakeResponse(text=page))
    payload = _load(web_fetch.fetch("https://you.ctrip.com/sight/hangzhou14.html"))
    assert payload["error"] == "BlockedByAntiBot"


# ----------------------------------------------------------------------
# 注册进默认注册表
# ----------------------------------------------------------------------


def test_web_tools_registered(registry):
    names = set(registry.names())
    assert {"search", "fetch"} <= names
    assert registry.get("search").effect == "read"
    assert registry.get("fetch").effect == "read"


def test_search_schema_matches_contract(registry):
    params = registry.get("search").parameters
    assert params["required"] == ["query"]
    assert params["properties"]["max_results"]["default"] == 5
    assert params["properties"]["max_results"]["maximum"] == 10


def test_fetch_schema_requires_url(registry):
    params = registry.get("fetch").parameters
    assert params["required"] == ["url"]
    assert params["properties"]["max_chars"]["default"] == 8000


def test_registry_execute_validates_before_calling(registry):
    """缺参数时应在注册表层拦下，不进入工具函数。"""
    payload = _load(registry.execute("search", "{}"))
    assert "MissingArguments" in payload["error"]


@pytest.mark.parametrize("bad_json", ["{not json", "[]", "123"])
def test_registry_handles_malformed_arguments(registry, bad_json):
    payload = _load(registry.execute("search", bad_json))
    assert "error" in payload


# ----------------------------------------------------------------------
# 博查搜索后端（国内授权搜索接口）
# ----------------------------------------------------------------------

#: 官方文档示例的形态：``webPages`` 在**顶层**。
BOCHA_TOP_LEVEL = {
    "_type": "SearchResponse",
    "queryContext": {"originalQuery": "成都三日游"},
    "webPages": {
        "totalEstimatedMatches": 606721,
        "value": [
            {
                "name": "成都三日游攻略",
                "url": "https://www.example.com/cd",
                "siteName": "示例网",
                "snippet": "第一天宽窄巷子，第二天大熊猫繁育研究基地。",
                "summary": "很长的 AI 摘要，这里省略。",
                "datePublished": "2026-01-01T00:00:00+08:00",
            }
        ],
    },
}

#: 多数第三方集成文档的形态：``webPages`` 在 ``data.`` 下，且条目没有 snippet。
BOCHA_NESTED = {
    "code": 200,
    "log_id": "abc",
    "msg": None,
    "data": {
        "webPages": {
            "totalEstimatedMatches": 12,
            "value": [
                {
                    "name": "故宫博物院",
                    "url": "https://www.dpm.org.cn/",
                    "summary": "故宫博物院开放时间：淡季 8:30-16:30。",
                }
            ],
        }
    },
}

#: 失败响应（实测原文）。
BOCHA_QUOTA_ERROR = {
    "message": "You do not have enough money or package quota",
    "log_id": "6250a5d71fe0ea18",
    "code": "403",
}


def _patch_post(monkeypatch, **kwargs) -> FakeSession:
    session = FakeSession(**kwargs)
    monkeypatch.setattr(web_search, "build_session", lambda: session)
    return session


def test_bocha_pages_accepts_both_shapes():
    """webPages 在顶层、在 data 下，两种都得认（否则换个文档抄就踩空）。"""
    assert web_search.bocha_pages(BOCHA_TOP_LEVEL)["totalEstimatedMatches"] == 606721
    assert web_search.bocha_pages(BOCHA_NESTED)["totalEstimatedMatches"] == 12
    assert web_search.bocha_pages({"code": 200}) == {}


def test_parse_bocha_payload_reads_top_level_shape():
    items = web_search.parse_bocha_payload(BOCHA_TOP_LEVEL)
    assert len(items) == 1
    assert items[0] == {
        "title": "成都三日游攻略",
        "url": "https://www.example.com/cd",
        "snippet": "第一天宽窄巷子，第二天大熊猫繁育研究基地。",
    }
    assert set(items[0]) == {"title", "url", "snippet"}, "必须与其它后端同一形状"


def test_parse_bocha_payload_falls_back_to_summary_when_snippet_missing():
    items = web_search.parse_bocha_payload(BOCHA_NESTED)
    assert items[0]["title"] == "故宫博物院"
    assert "开放时间" in items[0]["snippet"], "没有 snippet 时要回落到 summary"


def test_parse_bocha_payload_skips_unusable_entries():
    payload = {
        "webPages": {
            "value": [
                "不是字典",
                {"name": "无 url"},
                {"name": "相对链接", "url": "/local"},
                {"name": "好的", "url": "https://ok.com", "snippet": "s"},
            ]
        }
    }
    items = web_search.parse_bocha_payload(payload)
    assert [item["url"] for item in items] == ["https://ok.com"]


def test_parse_bocha_payload_on_empty_payload():
    assert web_search.parse_bocha_payload({}) == []


def test_bocha_error_message_prefers_message_key():
    """博查的键是 message 不是 msg —— 按 msg 读会只看到 None（踩过一次）。"""
    assert "package quota" in web_search.bocha_error_message(BOCHA_QUOTA_ERROR)
    assert web_search.bocha_error_message({"msg": "别的平台写法"}) == "别的平台写法"
    assert web_search.bocha_error_message({"code": "403"}) == ""


def test_search_bocha_raises_when_key_missing(monkeypatch):
    monkeypatch.setattr(web_search, "get_env", lambda name, default="": "")
    with pytest.raises(RuntimeError, match="BochaNotConfigured"):
        web_search._search_bocha("成都", 5)


def test_search_bocha_treats_http_403_as_failure(monkeypatch):
    monkeypatch.setattr(web_search, "get_env", lambda name, default="": "k")
    _patch_post(
        monkeypatch,
        response=FakeResponse(status_code=403, payload=BOCHA_QUOTA_ERROR),
    )
    with pytest.raises(RuntimeError, match="BochaHttp403"):
        web_search._search_bocha("成都", 5)


def test_search_bocha_treats_string_code_as_failure(monkeypatch):
    """``code`` 是**字符串** "403"；用 isinstance(x, int) 判定会漏掉、把失败当成功。"""
    monkeypatch.setattr(web_search, "get_env", lambda name, default="": "k")
    _patch_post(
        monkeypatch,
        # HTTP 200，但 body 里回了一个非 200 的字符串 code
        response=FakeResponse(status_code=200, payload=BOCHA_QUOTA_ERROR),
    )
    with pytest.raises(RuntimeError, match="BochaHttp403"):
        web_search._search_bocha("成都", 5)


def test_get_env_strips_and_falls_back(monkeypatch):
    """整条 Key 加载链都指望这个行为：粘贴时带的首尾空白必须被吃掉。

    （上一版我把假 ``get_env`` 写成不 strip 的 lambda，于是断言失败 —— 说明
    "strip 是谁的责任"这件事必须写在用例里，否则下次还会搞混。）
    """
    from agent_harness.tools._http import get_env

    monkeypatch.setenv("PROBE_ONLY_KEY", "  abc  ")
    assert get_env("PROBE_ONLY_KEY") == "abc"

    monkeypatch.delenv("PROBE_ONLY_KEY", raising=False)
    assert get_env("PROBE_ONLY_KEY") == ""
    assert get_env("PROBE_ONLY_KEY", "fallback") == "fallback"


def test_search_bocha_sends_bearer_auth_and_returns_candidates(monkeypatch):
    monkeypatch.setattr(web_search, "get_env", lambda name, default="": "sk-bocha-x")
    session = _patch_post(
        monkeypatch, response=FakeResponse(status_code=200, payload=BOCHA_TOP_LEVEL)
    )

    items = web_search._search_bocha("成都三日游", 5)

    url, kwargs = session.posts[0]
    assert url == web_search.BOCHA_ENDPOINT
    assert kwargs["headers"]["Authorization"] == "Bearer sk-bocha-x"
    assert kwargs["headers"]["Content-Type"] == "application/json"
    assert kwargs["json"]["query"] == "成都三日游"
    assert kwargs["json"]["summary"] is True, "要长摘要：不加钱，还能省一次 fetch"
    assert items[0]["title"] == "成都三日游攻略"


def test_search_bocha_clamps_count_to_bocha_max(monkeypatch):
    monkeypatch.setattr(web_search, "get_env", lambda name, default="": "k")
    session = _patch_post(
        monkeypatch, response=FakeResponse(status_code=200, payload=BOCHA_TOP_LEVEL)
    )
    web_search._search_bocha("q", 999)
    assert session.posts[0][1]["json"]["count"] == web_search._BOCHA_MAX_COUNT


def test_search_surfaces_bocha_source_and_degrades_when_it_fails(monkeypatch):
    """端到端：博查成功时报 source=bocha；失败时如实降级到下一个源。"""
    monkeypatch.setattr(web_search, "get_env", lambda name, default="": "k")
    session = FakeSession(response=FakeResponse(status_code=200, payload=BOCHA_TOP_LEVEL))
    monkeypatch.setattr(web_search, "build_session", lambda: session)

    payload = _load(web_search.search("成都三日游"))
    assert payload["source"] == "bocha"
    assert payload["results"][0]["url"] == "https://www.example.com/cd"

    monkeypatch.setattr(
        web_search,
        "build_session",
        lambda: FakeSession(response=FakeResponse(status_code=403, payload=BOCHA_QUOTA_ERROR)),
    )
    fallback = lambda q, n: [{"title": "b", "url": "https://b.com", "snippet": ""}]  # noqa: E731
    monkeypatch.setattr(
        web_search,
        "backend_chain",
        lambda: _chain(("bocha", web_search._search_bocha), ("baidu", fallback)),
    )
    degraded = _load(web_search.search("成都三日游"))
    assert degraded["source"] == "baidu", "博查额度耗尽必须落到免 Key 源，而不是整条链失败"


# ----------------------------------------------------------------------
# fetch 的浏览器兜底（requests 为主 + Playwright 有条件兜底）
# ----------------------------------------------------------------------

#: 一个"外壳在、内容靠 JS 填"的页面：源码够大，但静态抽取拿不到正文。
SPA_SHELL = (
    '<html><head><title>加载中</title><script>var app=1;'
    + "x" * 1600
    + '</script></head><body><div id="app"></div></body></html>'
)


def _fake_fetch_js(monkeypatch, result: dict | str) -> list[str]:
    """把 fetch_js 换成假的（返回预设 JSON），并记录调用过的 url。"""
    from agent_harness.tools import fetch_js as fetch_js_module

    seen: list[str] = []

    def fake(url, max_chars=8000):
        seen.append(url)
        if isinstance(result, str):
            return result
        return json.dumps(result, ensure_ascii=False)

    monkeypatch.setattr(fetch_js_module, "fetch_js", fake)
    return seen


def test_js_fallback_is_off_during_offline_tests():
    """守 conftest 的夹具：夹具一旦被删，用例就会开始真启动 Chromium。"""
    assert web_fetch.js_fallback_enabled() is False


def test_should_try_js_fallback_needs_big_html(monkeypatch):
    monkeypatch.setenv("FETCH_JS_FALLBACK", "1")
    assert web_fetch.should_try_js_fallback("thin", "x" * 100, text_len=0) == "", (
        "源码本身就空/极小（登录墙、空页面）不该起浏览器"
    )
    assert (
        web_fetch.should_try_js_fallback("thin", "x" * web_fetch._JS_MIN_HTML, text_len=0)
        == "thin-text-but-html-is-big"
    )


def test_should_try_js_fallback_treats_placeholder_text_as_thin(monkeypatch):
    """实测教训：SPA 外壳会留一句"正在加载..."，抽出 7 个字。

    用 ``text == ""`` 当判据会**整条路径都漏掉** —— 本地冒烟页就是这么抓到
    这个 bug 的。所以判据必须是"短于有用阈值"，而不是"空"。
    """
    monkeypatch.setenv("FETCH_JS_FALLBACK", "1")
    big_html = "x" * web_fetch._JS_MIN_HTML

    assert web_fetch.should_try_js_fallback("thin", big_html, text_len=7), (
        "7 个字是占位符，不是正文"
    )
    assert (
        web_fetch.should_try_js_fallback(
            "thin", big_html, text_len=web_fetch._MIN_USEFUL_LEN
        )
        == ""
    ), "够长的正文不该再起浏览器"


def test_should_try_js_fallback_only_for_js_challenges(monkeypatch):
    monkeypatch.setenv("FETCH_JS_FALLBACK", "1")
    assert web_fetch.should_try_js_fallback("blocked", "", "Just a moment") == "js-challenge"
    assert (
        web_fetch.should_try_js_fallback("blocked", "", "Checking your browser")
        == "js-challenge"
    )
    assert web_fetch.should_try_js_fallback("blocked", "", "百度安全验证") == "", (
        "验证码类是 IP 信誉拦截，真浏览器也过不去"
    )
    assert web_fetch.should_try_js_fallback("other", "x" * 9999) == ""


def test_should_try_js_fallback_off_switch_wins(monkeypatch):
    monkeypatch.setenv("FETCH_JS_FALLBACK", "0")
    assert web_fetch.should_try_js_fallback("thin", "x" * 9999, text_len=0) == ""
    assert web_fetch.should_try_js_fallback("blocked", "", "Just a moment") == ""


def test_fetch_js_fallback_recovers_rendered_page(monkeypatch):
    monkeypatch.setenv("FETCH_JS_FALLBACK", "1")
    _patch_session(monkeypatch, response=FakeResponse(text=SPA_SHELL))
    _fake_fetch_js(
        monkeypatch,
        {
            "url": "https://spa.example.com/x",
            "final_url": "https://spa.example.com/x",
            "title": "成都三日游",
            "content": "宽窄巷子是成都的著名景点，适合安排半天。" * 10,
            "chars": 200,
            "total_chars": 200,
            "truncated": False,
            "extractor": "trafilatura",
            "rendered": True,
        },
    )

    payload = _load(web_fetch.fetch("https://spa.example.com/x"))

    assert payload["js_fallback"] == "thin-text-but-html-is-big"
    assert "宽窄巷子" in payload["content"]
    assert payload["rendered"] is True, "要如实标出这条内容来自渲染，而不是静态抓取"


def test_fetch_does_not_start_browser_when_shell_is_small(monkeypatch):
    """源码也小 → 登录墙/空页面，兜底是确定性的浪费，一次都不该调。"""
    monkeypatch.setenv("FETCH_JS_FALLBACK", "1")
    _patch_session(monkeypatch, response=FakeResponse(text="<html><body></body></html>"))
    seen = _fake_fetch_js(monkeypatch, {})

    payload = _load(web_fetch.fetch("https://example.com/empty"))

    assert payload["error"] == "EmptyContent"
    assert seen == [], "不该启动浏览器"


def test_fetch_keeps_original_error_when_browser_also_fails(monkeypatch):
    """兜底失败不能覆盖真正的原因 —— 否则模型会以为"是渲染问题"。"""
    monkeypatch.setenv("FETCH_JS_FALLBACK", "1")
    _patch_session(monkeypatch, response=FakeResponse(text=SPA_SHELL))
    _fake_fetch_js(monkeypatch, {"error": "EmptyContent", "hint": "登录墙"})

    payload = _load(web_fetch.fetch("https://spa.example.com/x"))

    assert payload["error"] == "EmptyContent"
    assert "js_fallback" not in payload


def test_fetch_rejects_rendered_result_that_is_still_thin(monkeypatch):
    """实测教训：某条搜狐失效链接渲染"成功"，但只抽出 97 字站内导航。

    兜底的意义是"换个更厉害的读取器"，不是"无论如何都要返回点什么"。
    渲染后仍然是短正文 → 算兜底失败，如实报读不到，让模型换一条来源。
    """
    monkeypatch.setenv("FETCH_JS_FALLBACK", "1")
    _patch_session(monkeypatch, response=FakeResponse(text=SPA_SHELL))
    _fake_fetch_js(
        monkeypatch,
        {
            "url": "https://sohu.example.com/gone",
            "title": "404,您访问的页面已经不存在!",
            "content": "搜狐首页 新闻 体育 汽车 房产 旅游 您访问的页面不见了！" * 3,
            "chars": 97,
            "total_chars": 97,
            "truncated": False,
            "extractor": "trafilatura",
            "rendered": True,
        },
    )

    payload = _load(web_fetch.fetch("https://sohu.example.com/gone"))

    assert payload["error"] == "EmptyContent", "渲染后仍是短正文，不算兜底成功"
    assert "js_fallback" not in payload, "没拿到像样的正文就不能宣称走了兜底"


def test_fetch_does_not_use_browser_for_captcha_block(monkeypatch):
    monkeypatch.setenv("FETCH_JS_FALLBACK", "1")
    _patch_session(monkeypatch, response=FakeResponse(text=BAIDU_BLOCK_PAGE))
    seen = _fake_fetch_js(monkeypatch, {})

    payload = _load(web_fetch.fetch("https://baijiahao.baidu.com/s?id=1"))

    assert payload["error"] == "BlockedByAntiBot"
    assert payload["marker"] == "百度安全验证"
    assert seen == [], "验证码类拦截不该触发浏览器兜底"


def test_captcha_fixture_stays_below_js_html_threshold():
    """守上一条用例的前提：验证码页必须"短且源码小"。

    一旦它长过 ``_JS_MIN_HTML``，就会先命中 ``thin`` 分支而不再是
    ``BlockedByAntiBot`` —— 那时上一条用例的绿是假的。
    """
    assert len(BAIDU_BLOCK_PAGE) < web_fetch._JS_MIN_HTML


def test_fetch_uses_browser_for_js_challenge_page(monkeypatch):
    """Cloudflare 那类挑战页：真浏览器能过关，值得兜一次。"""
    monkeypatch.setenv("FETCH_JS_FALLBACK", "1")
    challenge = "<html><head><title>Just a moment...</title></head><body>Checking your browser</body></html>"
    _patch_session(monkeypatch, response=FakeResponse(text=challenge))
    _fake_fetch_js(
        monkeypatch,
        {
            "url": "https://cf.example.com/a",
            "final_url": "https://cf.example.com/a",
            "title": "西湖旅游攻略",
            "content": "西湖十景的游览顺序与最佳季节。" * 20,
            "chars": 260,
            "total_chars": 260,
            "truncated": False,
            "extractor": "trafilatura",
            "rendered": True,
        },
    )

    payload = _load(web_fetch.fetch("https://cf.example.com/a"))

    assert payload["js_fallback"] == "js-challenge"
    assert "西湖十景" in payload["content"]
