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
from urllib.parse import quote, urlparse

from agent_harness.registry import tool
from agent_harness.tools._http import USER_AGENT, err
from agent_harness.tools.web_fetch import (
    extract_title,
    extract_with_bs4,
    detect_block_page,
)

__all__ = [
    "fetch_js",
    "page_images",
    "search_images",
    "playwright_available",
    "chromium_available",
]

DEFAULT_MAX_CHARS = 8000
MIN_MAX_CHARS = 500
MAX_MAX_CHARS = 20000

#: 页面导航的硬超时（毫秒）。JS 页面加载慢，但不能让它拖死整个 Agent 循环。
DEFAULT_TIMEOUT_MS = 20000

#: 导航完成后再等一会儿，给异步渲染留时间（毫秒）。
_SETTLE_MS = 900

#: 收集图片时**先把页面滚到底再等一会儿**（毫秒）。中文内容站（搜狐、头条、
#: 本地宝）的正文图几乎都是懒加载：没进过可视区的图，``src`` 只有
#: ``statics.itc.cn/.../preload.png`` 这类占位符，``naturalWidth`` 是 0。
#: 不滚一遍，收回来的是三十二个占位图，正文图一张都拿不到（2026-11-11 实测）。
_LAZY_SCROLL_MS = 700

#: 懒加载往下翻几次。一次滚到底只能触发首屏到页尾那一屏 —— 中间那些
#: 视口高度之外的图片要分几次滚过去才会加载。
_LAZY_SCROLL_STEPS = 3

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

#: 整个进程同时最多渲染几个页面。每个渲染就是一个 Chromium + Xvfb 下的一堆子进程，
#: 内存几百 MB；2 GiB 的线上容器并发两个就可能把整机拖死，所以默认严格串行。
#: 名额要等 driver/browser 都关掉之后才释放，否则新旧浏览器会在收尾阶段重叠。
_MAX_BROWSER_RENDERS = 1
_BROWSER_SLOT_WAIT_S = 30.0
_BROWSER_SLOTS = threading.BoundedSemaphore(_MAX_BROWSER_RENDERS)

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


def _system_browser() -> str:
    """本机装了的 Chrome / Edge 的可执行文件路径（没有就空串）。

    为什么要找系统浏览器：``playwright install chromium`` 要额外下 ~130MB，而
    绝大多数 Windows / macOS 机器上本来就有 Chrome 或 Edge。复用它能省掉那一步，
    也让"只装了包、没跑过 install"的机器不至于整条取图链失效 —— 2026-11-11 实测：
    搜狐、头条的文章页是 JS 渲染，静态 HTML 里一张正文图都没有。
    """
    import os

    if os.name != "nt":
        return ""
    roots = [
        os.environ.get("PROGRAMFILES", r"C:\Program Files"),
        os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
        os.environ.get("LOCALAPPDATA", ""),
    ]
    relative = [
        ("Google", "Chrome", "Application", "chrome.exe"),
        ("Microsoft", "Edge", "Application", "msedge.exe"),
    ]
    for root in roots:
        if not root:
            continue
        for parts in relative:
            path = os.path.join(root, *parts)
            if os.path.isfile(path):
                return path
    return ""


def chromium_available() -> bool:
    """能不能开浏览器渲染页面。

    两条路，有其一即可：

    1. **系统 Chrome / Edge** —— 不用下载任何东西，直接拿来用；
    2. ``playwright install chromium`` 下载过的内核。

    **只做轻量探测**：不真的启动浏览器，避免每次调用都付几秒启动代价。
    真正的失败兜底在 ``_render_html`` 里 —— 启动不了会返回结构化错误。
    """
    import glob
    import os

    if _system_browser():
        return True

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


def _launch(driver: Any) -> Any:
    """开一个无头浏览器：系统 Chrome → 系统 Edge → playwright 自带内核。

    顺序是刻意的：前两个不用下载、启动也快；只有都没有时才落到 bundled chromium
    （没跑过 ``playwright install`` 时它会抛"Executable doesn't exist"，那才是
    真正该报给调用方的错）。
    """
    errors: list[str] = []
    attempts: list[dict[str, Any]] = []
    system = _system_browser()
    if system:
        # 用 ``channel`` 而不是 ``executable_path``：channel 会让 playwright 按
        # 该浏览器的默认配置启动（含内置的 UA 与版本适配），路径方式要自己兜这些。
        attempts.append(
            {"channel": "chrome" if "chrome" in system.lower() else "msedge"}
        )
    attempts.append({})
    for kwargs in attempts:
        try:
            return driver.chromium.launch(
                headless=True, args=list(_LAUNCH_ARGS), **kwargs
            )
        except Exception as exc:  # noqa: BLE001 —— 换下一个候选
            errors.append(f"{kwargs.get('channel') or 'bundled'}: {type(exc).__name__}")
    raise RuntimeError("browser launch failed: " + ", ".join(errors))


def _prepare_browser_temp() -> None:
    """把 Playwright 驱动的临时目录指到项目 ``data/playwright_tmp``。

    部分受限 Windows 环境（例如 DSH 沙箱）不允许在系统 ``%TEMP%`` 下
    ``mkdtemp``，浏览器会在启动时直接报 EPERM。必须在 ``sync_playwright()``
    启动 Node 驱动**之前**设置环境，Node 子进程才会继承到可写目录。
    """
    try:
        import os
        import tempfile
        from pathlib import Path

        target = Path(__file__).resolve().parents[2] / "data" / "playwright_tmp"
        target.mkdir(parents=True, exist_ok=True)
        for name in ("TMP", "TEMP", "TMPDIR"):
            os.environ[name] = str(target)
        tempfile.tempdir = str(target)
    except Exception:  # noqa: BLE001 —— 设不了就沿用系统默认，由启动失败路径报错
        pass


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
    """关闭一个 Playwright 对象（context / browser），失败也不抛。

    ``browser.close()`` 在某些受限环境（容器、安全策略拦截进程收尾）里会
    **先卡几十秒，再抛异常**。收尾失败不该影响已经拿到的页面内容，
    所以这里一律吞掉。**注意 Playwright 驱动对象不归它管**（驱动只有
    ``stop()``，没有 ``close()``），要停驱动用 ``_stop_driver_quietly``。
    """
    if obj is None:
        return
    try:
        obj.close()
    except Exception:  # noqa: BLE001 —— 收尾是尽力而为，失败不影响已取到的数据
        pass


def _stop_driver_quietly(driver: Any) -> None:
    """停掉 Playwright 驱动（node 子进程），失败也不抛。

    **必须是 ``stop()``，不是 ``close()``**：``sync_playwright().start()`` 返回的
    Playwright 对象只有 ``stop()``，没有 ``close()``。2026-12-21 线上事故：
    这里以前走 ``_close_quietly(driver)`` 调了 ``driver.close()``，AttributeError
    被吞掉 → 每次 ``_render`` 都留下一个 node 驱动（11 个线程）和它没关掉的
    chrome-headless 子进程；16 次渲染后 node×16 + chrome + 31 个僵尸把容器
    pids_limit=256 顶满，全站 500 ``can't start new thread``。
    """
    if driver is None:
        return
    try:
        driver.stop()
    except Exception:  # noqa: BLE001 —— 收尾是尽力而为，失败不影响已取到的数据
        pass


def _render(
    url: str,
    timeout_ms: int,
    *,
    collect_images: bool = False,
    scroll: bool = False,
    script: str = "",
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
    # 全局浏览器并发闸：拿不到名额就直接抛错，让上层走 fetch/HTTP 降级，
    # 绝不在 2 GiB 机器上叠第二个 Chromium。
    if not _BROWSER_SLOTS.acquire(timeout=_BROWSER_SLOT_WAIT_S):
        raise TimeoutError("browser busy: another page is still rendering")
    try:
        _prepare_browser_temp()
        from playwright.sync_api import sync_playwright
    except BaseException:
        _BROWSER_SLOTS.release()
        raise

    box: dict[str, Any] = {}
    ready = threading.Event()

    def _worker() -> None:
        driver = None
        browser = None
        context = None
        try:
            driver = sync_playwright().start()
            browser = _launch(driver)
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
            if collect_images or scroll:
                # 先把页面滚下去：中文内容站的正文图几乎都是懒加载，没进过可视区
                # 的图 ``src`` 还是 preload 占位符、``naturalWidth`` 是 0。
                # 图片搜索结果页同理 —— 不滚就只有第一屏那十几条。
                try:
                    for _step in range(_LAZY_SCROLL_STEPS):
                        page.evaluate(
                            "() => window.scrollBy(0, Math.max(window.innerHeight, 600))"
                        )
                        page.wait_for_timeout(_LAZY_SCROLL_MS // _LAZY_SCROLL_STEPS)
                except Exception:  # noqa: BLE001 —— 滚不动就按当前状态收
                    pass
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
            if script:
                try:
                    box["script_result"] = page.evaluate(script)
                except Exception:  # noqa: BLE001 —— 取不到就当空列表
                    box["script_result"] = []
        except BaseException as exc:  # noqa: BLE001 —— 交给主线程决定怎么报
            box["error"] = exc
        finally:
            # 先放行主线程：数据（或错误）已经就绪，收尾慢不该让调用方等。
            ready.set()
            # 慢收尾：在**创建它自己的线程**里做，所以合法。
            # 顺序：先关上下文/浏览器，再停驱动（driver.stop() 会连带回收 node
            # 与浏览器进程）。**驱动只能 stop()，不能 close()** —— 见
            # _stop_driver_quietly 的注释（2026-12-21 线程泄漏事故）。
            _close_quietly(context)  # 毫秒级：释放页面与渲染进程资源
            _close_quietly(browser)
            _stop_driver_quietly(driver)
            # 浏览器进程都收完了才归还名额，下一个渲染才能开始。
            _BROWSER_SLOTS.release()

    try:
        threading.Thread(target=_worker, daemon=True, name="fetch-js-render").start()
    except BaseException:
        _BROWSER_SLOTS.release()
        raise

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


#: 图片搜索结果页。``form=HDRSC2`` 是"图片"频道的稳定入口，``first=1`` 从第一屏开始。
_BING_IMAGE_PAGE = "https://cn.bing.com/images/search?q={query}&form=HDRSC2&first=1"

#: 结果页里每条结果都是一个 ``<a class="iusc" m='{"murl":…,"purl":…,"t":…}'>``。
#: 渲染完直接读 DOM 里的 ``m`` —— 浏览器已经解过 HTML 实体，不用再解一遍。
_GRAB_IMAGE_ITEMS_JS = (
    "() => Array.from(document.querySelectorAll('a.iusc'))"
    ".map(a => a.getAttribute('m')).filter(Boolean)"
)


def search_images(
    query: str,
    *,
    limit: int = 40,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
) -> tuple[list[dict[str, Any]], str]:
    """用**真浏览器**搜一次图片，按页面顺序返回候选。

    返回 ``(items, error)``，``items`` 是 ``[{src, title, page, thumb}]``，
    顺序就是结果页上的顺序（也就是用户在 Edge 里看到的那一屏），
    ``src`` 是原图、``thumb`` 是搜索引擎自己的缩略图。

    **为什么不用 HTTP 直接打 ``/images/async``**：那个端点在无 JS 时偶尔退回
    "热门图片"兜底块 —— 实测「深圳大学文山湖」返回 35 条泛深圳城市图，而浏览器
    里同一个查询第一屏就是搜狐的湖景图集。用户的原话是"Edge 浏览器明明有那么多
    图"，那就在同一个浏览器里搜，差别从根上消失。

    **代价**：起一次浏览器 2~5 秒。所以调用方（``_webimg``）只在两种情况用：
    机构/校园这类"官网和文字搜索都容易跑偏"的地方优先走它；普通地名先走
    HTTP，HTTP 给不出可用候选时才用它兜底。

    失败不抛异常：没装 playwright、浏览器起不来、页面没渲染出结果，都返回空
    列表加一句原因，让调用方退回 HTTP 那条路。
    """
    query = (query or "").strip()
    if not query:
        return [], "EmptyQuery"
    if not playwright_available():
        return [], "NoPlaywright"
    if not chromium_available():
        return [], "NoBrowser"

    url = _BING_IMAGE_PAGE.format(query=quote(query))
    try:
        box = _render(url, timeout_ms, scroll=True, script=_GRAB_IMAGE_ITEMS_JS)
    except Exception as exc:  # noqa: BLE001 —— 搜不到图要能降级，不能中断
        return [], f"{type(exc).__name__}"
    if "error" in box:
        return [], f"{type(box['error']).__name__}"

    raw = box.get("script_result")
    if not isinstance(raw, list):
        return [], "NoResults"

    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        try:
            meta = json.loads(item)
        except ValueError:
            continue
        if not isinstance(meta, dict):
            continue
        src = str(meta.get("murl") or "").strip()
        if not src.startswith(("http://", "https://")) or src in seen:
            continue
        seen.add(src)
        rows.append(
            {
                "src": src,
                "title": str(meta.get("t") or "").strip(),
                "page": str(meta.get("purl") or "").strip(),
                "thumb": str(meta.get("turl") or "").strip(),
            }
        )
        if len(rows) >= limit:
            break
    return rows, ("" if rows else "NoResults")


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
