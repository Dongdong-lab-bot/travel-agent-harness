"""探测航司官网的"查询接口"：用真实浏览器打开官网，抓它自己发出的 XHR。

为什么必须这么做：航司官网都是 SPA，接口地址写在打包后的 JS 里，
静态抓 HTML 找不到。只有让浏览器真跑一遍，才能看到它请求了哪些接口。

跑法：
    python scripts/probe_airline_api.py

输出：每个航司官网加载期间发出的、URL 里像"查询类"接口的请求清单。
结论会决定 search_flight 有没有航司官方渠道可用。
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent_harness.tools._http import USER_AGENT

#: 值得关注的接口特征（票价 / 航班 / 查询类）
INTEREST = re.compile(
    r"(search|query|flight|fare|price|calend|lowest|itinerar|avail|list)", re.I
)
#: 排除静态资源与埋点
NOISE = re.compile(r"\.(js|css|png|jpe?g|gif|svg|woff2?|ico|mp4)(\?|$)|/collect|/log|/track|beacon|sensors|analytics", re.I)

TARGETS = [
    ("春秋航空", "https://www.ch.com/"),
    ("南方航空", "https://www.csair.com/"),
    ("深圳航空", "https://www.shenzhenair.com/szair_B2C/"),
    ("厦门航空", "https://www.xiamenair.com/zh-cn/"),
]

_INIT = "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
_ARGS = ("--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage", "--no-sandbox")

SETTLE_MS = 9000
NAV_TIMEOUT_MS = 30000


def probe_one(name: str, url: str) -> None:
    """渲染一个官网并打印它发出的可疑接口请求。整段放在工作线程里跑。"""
    from playwright.sync_api import sync_playwright

    box: dict[str, Any] = {}
    ready = threading.Event()

    def worker() -> None:
        driver = browser = None
        seen: list[str] = []
        try:
            driver = sync_playwright().start()
            browser = driver.chromium.launch(headless=True, args=list(_ARGS))
            context = browser.new_context(
                user_agent=USER_AGENT, locale="zh-CN",
                viewport={"width": 1440, "height": 900},
            )
            context.add_init_script(_INIT)

            def on_request(req) -> None:
                u = req.url
                if NOISE.search(u) or not INTEREST.search(u):
                    return
                line = f"{req.method} {u[:150]}"
                if line not in seen:
                    seen.append(line)

            def on_response(resp) -> None:
                u = resp.url
                if NOISE.search(u) or not INTEREST.search(u):
                    return
                ctype = (resp.headers or {}).get("content-type", "")
                if "json" not in ctype.lower():
                    return
                line = f"  <- JSON {resp.status} {u[:140]}"
                if line not in seen:
                    seen.append(line)

            page = context.new_page()
            page.on("request", on_request)
            page.on("response", on_response)
            page.goto(url, timeout=NAV_TIMEOUT_MS, wait_until="load")
            page.wait_for_timeout(SETTLE_MS)
            box["title"] = page.title()
            box["requests"] = seen
            context.close()
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc
            box["requests"] = seen
        finally:
            ready.set()
            for obj in (driver, browser):
                try:
                    if obj is not None:
                        obj.close()
                except Exception:  # noqa: BLE001
                    pass

    thread = threading.Thread(target=worker, daemon=True, name=f"probe-{name}")
    thread.start()
    if not ready.wait(NAV_TIMEOUT_MS / 1000 + 30):
        print(f"### {name}: 超时")
        return
    print("=" * 74)
    print(f"### {name}  ({url})")
    if "error" in box:
        print(f"    [渲染报错] {type(box['error']).__name__}: {str(box['error'])[:100]}")
    else:
        print(f"    标题: {box.get('title')!r}")
    reqs = box.get("requests") or []
    print(f"    命中接口类请求 {len(reqs)} 条:")
    for line in reqs[:18]:
        print(f"      {line}")
    if not reqs:
        print("      （没有发现查询类接口 —— 可能是首屏不加载，或接口名不含上述关键词）")
    print()


def main() -> int:
    try:
        import playwright  # noqa: F401
    except Exception:  # noqa: BLE001
        print("playwright 未安装，跳过")
        return 77

    for name, url in TARGETS:
        t0 = time.time()
        probe_one(name, url)
        print(f"    （耗时 {time.time() - t0:.1f}s）\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
