"""``fetch_js`` 工具的测试。

分两档，彼此独立：

1. **纯逻辑档（永远跑）**：参数校验、非法 url、依赖缺失时的降级提示、
   正文抽取复用、工具 schema —— 这些不需要浏览器，任何环境都能验。
2. **浏览器档（装了就跑）**：真的起一次无头 Chromium，加载一个**本地 HTML**，
   证明"页面里的 JS 确实被执行了、渲染结果确实被读到了"。

   这一档用 ``skipif`` 守着：没装 playwright（或没下 chromium）时**整档跳过**，
   而不是失败。这样"不装可选依赖也全绿"这条承诺才成立。

浏览器档刻意用 ``file://`` + 直接调 ``_render_html``：
既避免联网带来的不确定性，也避免为了测试去放宽 ``fetch_js`` 的 url 校验
（线上只允许 http/https，不该为测试开口子）。
"""

from __future__ import annotations

import json

import pytest

from agent_harness.tools import fetch_js
from agent_harness.tools.fetch_js import (
    DEFAULT_MAX_CHARS,
    MIN_MAX_CHARS,
    MAX_MAX_CHARS,
)

# ----------------------------------------------------------------------
# 浏览器可用性探测（只在本文件收集时执行一次）
# ----------------------------------------------------------------------


def _browser_ready() -> bool:
    """依赖是否就位：包在 + 内核已下载。

    这里**刻意不真的启动一次浏览器** —— 那会在收集阶段就付一次冷启动代价，
    而且在受限环境里 ``browser.close()`` 可能卡住很久（实测可达两分钟）。
    判据与生产代码 ``fetch_js`` 的 ``chromium_available()`` 保持一致：
    装没装是"能不能跑"的前提；真启动不了时，工具会返回结构化错误，
    由 ``test_render_failure_is_wrapped_not_raised`` 那一档覆盖。
    """
    return fetch_js.playwright_available() and fetch_js.chromium_available()


requires_browser = pytest.mark.skipif(
    not _browser_ready(),
    reason=(
        "需要可选依赖 playwright + chromium："
        "pip install -r requirements-web.txt && playwright install chromium"
    ),
)


#: 本地页面：正文由**脚本动态写入**，源码里没有这段文字。
#: 字符串用拼接构造，确保它只可能来自 JS 执行结果。
_JS_PAGE = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>动态渲染测试页</title></head>
<body>
  <div id="app">正在加载...</div>
  <script>
    var parts = ['这是被渲染出来', '的动态正文内容，', '只有在浏览器里', '执行了脚本才看得到。'];
    var text = parts.join('');
    document.getElementById('app').textContent = text + text;
  </script>
</body></html>
"""


@pytest.fixture()
def js_page(tmp_path):
    """把动态页面写到临时目录，返回 file:// 地址。"""
    page = tmp_path / "dynamic.html"
    page.write_text(_JS_PAGE, encoding="utf-8")
    return page.as_uri()


# ----------------------------------------------------------------------
# 1. 纯逻辑档
# ----------------------------------------------------------------------


def test_rejects_empty_url():
    payload = json.loads(fetch_js.fetch_js(""))
    assert "error" in payload
    assert "empty url" in payload["error"]


def test_rejects_relative_url():
    payload = json.loads(fetch_js.fetch_js("/local/page"))
    assert "error" in payload
    assert "absolute http" in payload["error"]


def test_rejects_non_http_scheme(js_page):
    """file:// 这类非 http(s) 地址要被挡在门外（安全边界）。"""
    payload = json.loads(fetch_js.fetch_js(js_page))
    assert "error" in payload
    assert "absolute http" in payload["error"]


def test_missing_playwright_gives_actionable_error(monkeypatch):
    """没装依赖时，错误信息要能指导怎么装，而不是一句看不懂的报错。"""
    monkeypatch.setattr(fetch_js, "playwright_available", lambda: False)

    payload = json.loads(fetch_js.fetch_js("https://example.com"))
    assert "FetchJsUnavailable" in payload["error"]
    assert "pip install playwright" in payload["hint"]
    # 关键：要提示模型可以改用 fetch —— 这是"异常不中断"的落点
    assert "fetch" in payload["hint"]


def test_missing_chromium_gives_actionable_error(monkeypatch):
    monkeypatch.setattr(fetch_js, "playwright_available", lambda: True)
    monkeypatch.setattr(fetch_js, "chromium_available", lambda: False)

    payload = json.loads(fetch_js.fetch_js("https://example.com"))
    assert "FetchJsUnavailable" in payload["error"]
    assert "playwright install chromium" in payload["hint"]


def test_render_failure_is_wrapped_not_raised(monkeypatch):
    """渲染过程抛异常时，必须返回错误 JSON，绝不向上抛。"""
    monkeypatch.setattr(fetch_js, "playwright_available", lambda: True)
    monkeypatch.setattr(fetch_js, "chromium_available", lambda: True)

    def _boom(url, timeout_ms):
        raise RuntimeError("browser crashed")

    monkeypatch.setattr(fetch_js, "_render_html", _boom)

    payload = json.loads(fetch_js.fetch_js("https://example.com"))
    assert "FetchJsError" in payload["error"]
    assert "browser crashed" in payload["error"]


def test_max_chars_is_clamped(monkeypatch):
    """max_chars 超出范围时要被夹到边界，而不是原样传给下游。"""
    seen: dict = {}

    def _fake_render(url, timeout_ms):
        return "<html><body><p>hello</p></body></html>", url, "t"

    monkeypatch.setattr(fetch_js, "playwright_available", lambda: True)
    monkeypatch.setattr(fetch_js, "chromium_available", lambda: True)
    monkeypatch.setattr(fetch_js, "_render_html", _fake_render)

    original_extract = fetch_js._extract

    def _spy_extract(html, final_url):
        return "x" * (MAX_MAX_CHARS + 5000), "spy"

    monkeypatch.setattr(fetch_js, "_extract", _spy_extract)
    try:
        payload = json.loads(fetch_js.fetch_js("https://example.com", max_chars=10**9))
    finally:
        monkeypatch.setattr(fetch_js, "_extract", original_extract)

    # 超上限的 max_chars 被夹到 MAX_MAX_CHARS，于是截断发生
    assert payload["truncated"] is True
    assert payload["total_chars"] == MAX_MAX_CHARS + 5000
    assert len(payload["content"]) <= MAX_MAX_CHARS + 200  # 含截断提示尾巴


def test_small_max_chars_is_clamped_up(monkeypatch):
    monkeypatch.setattr(fetch_js, "playwright_available", lambda: True)
    monkeypatch.setattr(fetch_js, "chromium_available", lambda: True)
    monkeypatch.setattr(
        fetch_js,
        "_render_html",
        lambda url, timeout_ms: ("<html><body><p>hi</p></body></html>", url, "t"),
    )
    monkeypatch.setattr(fetch_js, "_extract", lambda html, final: ("y" * 5000, "spy"))

    payload = json.loads(fetch_js.fetch_js("https://example.com", max_chars=1))
    # 被抬到 MIN_MAX_CHARS，所以内容长度不会小于它
    assert len(payload["content"]) >= MIN_MAX_CHARS


def test_extract_reuses_shared_extractor():
    """抽取走的是 fetch 那套（trafilatura -> bs4），保证两个工具口径一致。"""
    html = "<html><body><article><p>" + ("西湖十景的游览顺序与交通建议。" * 20) + "</p></article></body></html>"
    text, extractor = fetch_js._extract(html, "https://example.com/a")
    assert "西湖十景" in text
    assert extractor in ("trafilatura", "bs4")


def test_tool_is_registered_with_schema():
    from agent_harness.tools import build_default_registry

    registry = build_default_registry()
    spec = registry.get("fetch_js")
    assert spec is not None, "fetch_js 应当已注册进默认注册表"
    props = spec.parameters["properties"]
    assert "url" in props
    assert "max_chars" in props
    assert spec.parameters["required"] == ["url"]
    # 网络类工具一律只读
    assert spec.effect == "read"


def test_tool_default_matches_constant():
    from agent_harness.tools import build_default_registry

    registry = build_default_registry()
    spec = registry.get("fetch_js")
    default = spec.parameters["properties"]["max_chars"]["default"]
    assert default == DEFAULT_MAX_CHARS


# ----------------------------------------------------------------------
# 2. 浏览器档（没装可选依赖就跳过）
# ----------------------------------------------------------------------


@requires_browser
def test_renders_javascript_generated_content(js_page):
    """核心证明：JS 动态写入的内容，能被渲染引擎读到。"""
    html, final_url, title = fetch_js._render_html(js_page, timeout_ms=15000)

    assert "被渲染出来的动态正文内容" in html, "JS 没有被执行，渲染失败"
    assert final_url.startswith("file://")
    assert "动态渲染测试页" in title


@requires_browser
def test_raw_file_does_not_contain_rendered_text(js_page, tmp_path):
    """反证：这段文字在源码里不存在 —— 否则上面的断言就说明不了任何问题。"""
    from urllib.parse import urlparse
    from urllib.request import url2pathname

    raw_path = url2pathname(urlparse(js_page).path)
    raw = open(raw_path, encoding="utf-8").read()
    assert "被渲染出来的动态正文内容" not in raw


@requires_browser
def test_available_flags_are_true_when_installed():
    """装了就该探测为 True —— 否则工具会在可用时误报不可用。"""
    assert fetch_js.playwright_available() is True
    assert fetch_js.chromium_available() is True


# --------------------------------------------------------------------------- #
# 浏览器图搜：把 Edge 里那一屏结果读出来（纯逻辑，不需要真浏览器）
# --------------------------------------------------------------------------- #


def test_search_images_reads_the_rendered_result_page(monkeypatch):
    """渲染后的结果页里，每条结果是 ``a.iusc`` 上的 JSON —— 解析它。"""
    payload = json.dumps(
        {
            "murl": "https://img.example/gugong.jpg",
            "purl": "https://www.dpm.org.cn/explore/buildings.html",
            "t": "建筑 - 故宫博物院",
            "turl": "https://ts1.mm.bing.net/thumb",
        }
    )
    monkeypatch.setattr(fetch_js, "playwright_available", lambda: True)
    monkeypatch.setattr(fetch_js, "chromium_available", lambda: True)
    monkeypatch.setattr(
        fetch_js,
        "_render",
        lambda *_a, **_k: {"script_result": [payload, "not json", '{"murl": ""}']},
    )

    items, error = fetch_js.search_images("故宫")

    assert error == ""
    assert items == [
        {
            "src": "https://img.example/gugong.jpg",
            "title": "建筑 - 故宫博物院",
            "page": "https://www.dpm.org.cn/explore/buildings.html",
            "thumb": "https://ts1.mm.bing.net/thumb",
        }
    ]


def test_search_images_says_why_when_the_browser_is_missing(monkeypatch):
    """没装浏览器时返回原因，调用方据此退回 HTTP —— 不许抛异常。"""
    monkeypatch.setattr(fetch_js, "playwright_available", lambda: False)

    items, error = fetch_js.search_images("故宫")

    assert items == [] and error == "NoPlaywright"


def test_search_images_keeps_the_page_order(monkeypatch):
    """顺序即相关度：用户在 Edge 里看到的第一张，就是这里的第一张。"""
    rows = [
        json.dumps({"murl": f"https://img.example/{i}.jpg", "t": f"标题{i}"})
        for i in range(3)
    ]
    monkeypatch.setattr(fetch_js, "playwright_available", lambda: True)
    monkeypatch.setattr(fetch_js, "chromium_available", lambda: True)
    monkeypatch.setattr(fetch_js, "_render", lambda *_a, **_k: {"script_result": rows})

    items, _error = fetch_js.search_images("故宫")

    assert [item["src"] for item in items] == [
        "https://img.example/0.jpg",
        "https://img.example/1.jpg",
        "https://img.example/2.jpg",
    ]
