"""``fetch_js`` 工具：用真实浏览器把页面渲染出来，再抽取正文。

它和 ``fetch`` 的分工，一句话就能说清：

    - ``fetch``    ：直接发 HTTP 请求拿 HTML。**快**，但拿不到 JS 动态渲染的内容；
    - ``fetch_js`` ：启动无头 Chromium，等页面渲染完再取 DOM。**慢**，但能读
      单页应用（SPA）、异步加载列表这类"源码里什么都没有"的页面。

**对模型来说，两者都只是"读一个网址"** —— 返回的都是纯文本，不是截图。
浏览器只是这个工具内部的"更高配的读取器"。所以 Agent 循环、messages 契约、
渲染层**一行都不用改**，这也正是分层设计想要的效果。

依赖是**可选的**，不装也能跑整个项目：

    pip install playwright && playwright install chromium

没装时本工具会返回**结构化错误 JSON**（而不是崩栈），模型可以据此改回
``fetch`` —— 这就是需求里那条「异常不中断」（A-11）的实际体现。

为什么不做"让模型点页面按钮"那种 browser agent：那是另一套东西
（截图 -> 视觉模型 -> 动作空间），要改 Agent 循环和 messages 契约，
且离线不可测。本项目要的是"更稳地读到页面内容"，不是"操作页面"。
"""

from __future__ import annotations

import json
import threading
from typing import Any
from urllib.parse import urlparse

from agent_harness.registry import tool
from agent_harness.tools._http import USER_AGENT, err
from agent_harness.tools.web_fetch import (
    extract_title,
    extract_with_bs4,
    detect_block_page,
)

__all__ = ["fetch_js", "page_images", "playwright_available", "chromium_available"]

DEFAULT_MAX_CHARS = 8000
MIN_MAX_CHARS = 500
MAX_MAX_CHARS = 20000

#: 页面导航的硬超时（毫秒）。JS 页面加载慢，但不能让它拖死整个 Agent 循环。
DEFAULT_TIMEOUT_MS = 20000

#: 导航完成后再等一会儿，给异步渲染留时间（毫秒）。
_SETTLE_MS = 900

#: 正文短于这个长度就认为"抽取失败"，尝试降级方案
_MIN_USEFUL_LEN = 120

#: 启动参数：降低被识别为自动化脚本的概率。
#: ``--disable-blink-features=AutomationControlled`` 是最关键的一个 ——
#: 没有它，``navigator.webdriver`` 会是 ``true``，很多站点据此直接拒绝。
_LAUNCH_ARGS = (
    "--disable-blink-features=AutomationControlled",
    "--disable-dev-shm-usage",
    "--no-sandbox",
)

#: 注入脚本：把最常被检测的几个自动化特征抹掉。
#: 这不是"对抗反爬"，只是让无头浏览器看起来像普通浏览器，
#: 否则连正常页面都会被拒。真要拦的站（验证码）仍然拦得住。
_INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
window.chrome = window.chrome || { runtime: {} };
Object.defineProperty(navigator, 'languages', { get: () => ['zh-CN', 'zh', 'en'] });
Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3] });
"""


def playwright_available() -> bool:
    """playwright 这个 Python 包是否装了（不代表浏览器已下载）。"""
    try:
        import playwright  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


def chromium_available() -> bool:
    """浏览器内核是否已下载（``playwright install chromium`` 是否跑过）。

    只做**轻量探测**：不真的启动浏览器，避免每次调用都付几秒启动代价。
    真正的失败兜底在 ``_render_html`` 里 —— 启动不了会返回结构化错误。
    """
    import glob
    import os

    candidates: list[str] = []
    env_path = os.getenv("PLAYWRIGHT_BROWSERS_PATH")
    if env_path:
        candidates.append(env_path)

    home = os.path.expanduser("~")
    # Windows / macOS / Linux 的默认位置各写一条，不依赖 playwright 内部 API
    candidates.extend(
        [
            os.path.join(home, "AppData", "Local", "ms-playwright"),
            os.path.join(home, "Library", "Caches", "ms-playwright"),
            os.path.join(home, ".cache", "ms-playwright"),
        ]
    )
    for base in candidates:
        if base and glob.glob(os.path.join(base, "chromium*")):
            return True
    return False


def _clamp(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(number, high))


def _extract(html: str, final_url: str) -> tuple[str, str]:
    """从渲染后的 HTML 里抽正文，返回 ``(text, extractor)``。

    这里刻意**不引入 trafilatura 之外的新逻辑**：渲染后的 DOM 就是一个普通
    HTML 文档，复用 ``fetch`` 那套抽取器（trafilatura -> bs4 降级）即可，
    保证两个工具的"读出来的东西"口径一致。
    """
    text = ""
    extractor = "none"
    try:
        import trafilatura

        extracted = trafilatura.extract(
            html, include_comments=False, include_tables=True, url=final_url
        )
        if extracted:
            text = extracted
            extractor = "trafilatura"
    except Exception:  # noqa: BLE001 —— 抽取失败不是致命错误，走降级
        text = ""

    if len(text) < _MIN_USEFUL_LEN:
        fallback = extract_with_bs4(html)
        if len(fallback) > len(text):
            text = fallback
            extractor = "bs4"

    return text.strip(), extractor


#: 除导航超时外，额外给"启动浏览器 + 取 DOM"留的余量（秒）。
#: 冷启动 Chromium 要 1~3 秒，网络慢时也不能卡住主线程。
_RENDER_WAIT_MARGIN_S = 20.0


def _close_quietly(obj: Any) -> None:
    """关闭一个 Playwright 对象，失败也不抛。

    ``browser.close()`` / ``driver.stop()`` 在某些受限环境（容器、安全策略
    拦截进程收尾）里会**先卡几十秒，再抛异常**。收尾失败不该影响已经拿到的
    页面内容，所以这里一律吞掉。
    """
    if obj is None:
        return
    try:
        obj.close()
    except Exception:  # noqa: BLE001 —— 收尾是尽力而为，失败不影响已取到的数据
        pass


def _render(
    url: str,
    timeout_ms: int,
    *,
    collect_images: bool = False,
) -> dict[str, Any]:
    """启动无头浏览器渲染页面，返回一个 ``box``（html / final_url / title / images）。

    可能抛异常（没装浏览器 / 超时 / 网络不通），由调用方统一转成错误 JSON。

    **为什么要用一个工作线程，而不是直接在本线程里 `with sync_playwright()`：**

    因为"渲染"和"收尾"的耗时完全不成比例 —— 实测渲染只要 ~3 秒，而
    ``browser.close()`` 在受限环境里要**卡几十秒到两分钟才返回**（且常常失败）。
    如果在调用线程里顺序执行，一次 3 秒的抓取会被硬生生拖成 3 分钟的等待，
    用户和模型都会以为工具挂了。

    所以：把整段"启动 -> 渲染 -> 收尾"放进工作线程，主线程只等**内容就绪**
    这一个信号。数据一到手立刻返回，工作线程继续在后台把浏览器关干净。

    注意收尾**必须在同一个线程里做** —— Playwright 的同步 API 不允许跨线程
    调用（从别的线程去 ``close()`` 会立刻抛错，反而关不掉、泄漏进程）。
    这也是"整段放进一个线程"而不是"只把 close 挪出去"的原因。
    """
    from playwright.sync_api import sync_playwright

    box: dict[str, Any] = {}
    ready = threading.Event()

    def _worker() -> None:
        driver = None
        browser = None
        try:
            driver = sync_playwright().start()
            browser = driver.chromium.launch(headless=True, args=list(_LAUNCH_ARGS))
            context = browser.new_context(
                user_agent=USER_AGENT,
                locale="zh-CN",
                viewport={"width": 1366, "height": 900},
            )
            context.add_init_script(_INIT_SCRIPT)
            page = context.new_page()
            page.goto(url, timeout=timeout_ms, wait_until="load")
            # 给异步请求 / 前端框架留一点渲染时间
            page.wait_for_timeout(_SETTLE_MS)
            box["html"] = page.content()
            box["final_url"] = page.url
            box["title"] = page.title()
            if collect_images:
                # ``currentSrc`` 才是浏览器最终加载的那个（``src`` 可能是占位图）；
                # ``naturalWidth/Height`` 是真实像素，用来筛掉图标与 1x1 追踪像素。
                try:
                    box["images"] = page.eval_on_selector_all(
                        "img",
                        "els => els.map(e => ({"
                        " src: e.currentSrc || e.src || '',"
                        " w: e.naturalWidth || 0,"
                        " h: e.naturalHeight || 0,"
                        " alt: e.alt || ''}))",
                    )
                except Exception:  # noqa: BLE001 —— 取不到图不影响取正文
                    box["images"] = []
            _close_quietly(context)  # 毫秒级：释放页面与渲染进程资源
        except BaseException as exc:  # noqa: BLE001 —— 交给主线程决定怎么报
            box["error"] = exc
        finally:
            # 先放行主线程：数据（或错误）已经就绪，收尾慢不该让调用方等。
            ready.set()
            # 慢收尾：在**创建它自己的线程**里做，所以合法。
            # 先停驱动（它会连带回收浏览器进程），再关浏览器（此时通常立即失败）。
            _close_quietly(driver)
            _close_quietly(browser)

    threading.Thread(target=_worker, daemon=True, name="fetch-js-render").start()

    if not ready.wait(timeout_ms / 1000.0 + _RENDER_WAIT_MARGIN_S):
        raise TimeoutError(
            f"browser render exceeded {timeout_ms / 1000.0:.0f}s + margin"
        )
    return box


def _render_html(url: str, timeout_ms: int) -> tuple[str, str, str]:
    """``_render`` 的薄封装：只要正文三件套，失败就抛。"""
    box = _render(url, timeout_ms)
    if "error" in box:
        raise box["error"]
    return box.get("html", ""), box.get("final_url", url), box.get("title", "")


def page_images(
    url: str,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
) -> tuple[list[dict[str, Any]], str]:
    """用真浏览器打开页面，只取里面的图片地址（带真实像素尺寸）。

    返回 ``(images, error)``，**不抛异常** —— 拿不到就当成"这页没图"。
    给"百科查不到图上哪、只能去网页里找实拍"那条路用（见 ``_webimg``）。
    """
    try:
        box = _render(url, timeout_ms, collect_images=True)
    except Exception as exc:  # noqa: BLE001 —— 抓图失败要能降级，不能中断
        return [], f"{type(exc).__name__}"
    images = box.get("images")
    if not isinstance(images, list):
        return [], "NoImages"
    return [item for item in images if isinstance(item, dict)], ""


@tool(
    name="fetch_js",
    description=(
        "Fetch a web page by RENDERING it in a real headless browser, then return the "
        "main text. Use this instead of `fetch` when a page looks empty or says it needs "
        "JavaScript -- single-page apps, infinite-scroll lists and content that only "
        "appears after scripts run. It is slower than `fetch` (a few seconds), so prefer "
        "`fetch` for ordinary articles. Long pages are truncated."
    ),
    parameters={
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "description": "absolute http(s) url to render and read",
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
def fetch_js(url: str, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """渲染网页并返回正文（JSON 文本）。"""
    if not isinstance(url, str) or not url.strip():
        return err("FetchJsError: empty url", url=url)

    url = url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return err(
            "FetchJsError: url must be an absolute http(s) url",
            url=url,
            hint="Use the `search` tool to find a valid url first.",
        )

    limit = _clamp(max_chars, MIN_MAX_CHARS, MAX_MAX_CHARS, DEFAULT_MAX_CHARS)

    # ---------- 依赖可用性：不可用要说清"怎么装"，且提示模型可改用 fetch ----------
    if not playwright_available():
        return err(
            "FetchJsUnavailable: playwright is not installed",
            url=url,
            hint=(
                "Install it with `pip install playwright` then "
                "`playwright install chromium`; meanwhile use the `fetch` tool instead."
            ),
        )
    if not chromium_available():
        return err(
            "FetchJsUnavailable: chromium browser is not downloaded",
            url=url,
            hint=(
                "Run `playwright install chromium` to download it; "
                "meanwhile use the `fetch` tool instead."
            ),
        )

    # ---------- 渲染 ----------
    try:
        html, final_url, page_title = _render_html(url, DEFAULT_TIMEOUT_MS)
    except Exception as exc:  # noqa: BLE001 —— 一律转错误 JSON，绝不向上抛
        return err(
            f"FetchJsError: {type(exc).__name__}: {exc}"[:300],
            url=url,
            hint="The page could not be rendered. Try the `fetch` tool instead.",
        )

    if not html:
        return err(
            "EmptyContent",
            url=url,
            hint="The browser returned an empty document.",
        )

    # ---------- 抽取正文 ----------
    text, extractor = _extract(html, final_url)
    if not text:
        return err(
            "EmptyContent",
            url=url,
            final_url=final_url,
            hint=(
                "Rendered the page but found no readable text "
                "(it may be a login wall or a paywall)."
            ),
        )

    # ---------- 反爬拦截页识别（与 fetch 同一套判据） ----------
    title = page_title or extract_title(html)
    marker = detect_block_page(title, text)
    if marker:
        return err(
            "BlockedByAntiBot",
            url=url,
            final_url=final_url,
            page_title=title,
            marker=marker,
            hint=(
                "Even a real browser got a verification page here. "
                "Read a different url from the search results instead."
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
        "final_url": final_url,
        "title": title,
        "content": text,
        "chars": len(text),
        "total_chars": total_chars,
        "truncated": truncated,
        "extractor": extractor,
        "rendered": True,
    }
    return json.dumps(payload, ensure_ascii=False)
