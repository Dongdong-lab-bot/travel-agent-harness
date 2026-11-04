"""PWA 冒烟（对应 6C.12）：**在真浏览器里装一次、断网重载一次**。

## 为什么这条非有不可

"写了 manifest 和 service worker" 和 "真的能离线打开" 之间差着好几件事：
SW 注册失败、预缓存某个文件 404、``caches.keys()`` 里有东西但 ``match`` 不到、
页面靠 SSE 才能渲染而离线时白屏……这些在单元测试里都是绿的
（``tests/test_pwa.py`` 只验文件与顺序），只有真断网重载才看得见。

## 验的六件事

1. SW 真的注册并**接管**了页面（``navigator.serviceWorker.controller`` 有值）；
2. 预缓存里**有页面骨架**（``/index.html``、``/app.js`` …）；
3. 预缓存里**没有任何 ``/api/`` 条目** —— 这是"不缓存 SSE 流"最直接的证据；
4. 断网后重载，页面**照常打开**（标题、输入框、三栏都在）；
5. 断网后 ``/api/state`` 真的取不到（证明"离线"不是假的）；
6. 断网时页面**没有 JS 异常** —— 网络失败被 ``.catch`` 接住了，而不是崩掉。

用法::

    %PY% examples\\pwa_smoke.py

退出码：0 通过 / 1 失败 / 77 跳过（未装 playwright）。
"""

from __future__ import annotations

import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

from _common import ROOT, SKIP_EXIT, fail, ok, step, title

#: SW 的注册 + 预缓存都在页面的 load 之后异步发生，给它一点时间。
SW_TIMEOUT_MS = 30000


def _serve() -> tuple[object, str]:
    """起一个只监听回环的临时服务，端口交给系统分配。"""
    sys.path.insert(0, str(ROOT))
    import web_server

    session = web_server.build_session(demo=True)
    web_server.Handler.session = session
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{port}"


CACHE_JS = """async () => {
  const names = await caches.keys();
  const out = { names, entries: [] };
  for (const name of names) {
    const cache = await caches.open(name);
    const keys = await cache.keys();
    out.entries = out.entries.concat(keys.map(r => new URL(r.url).pathname));
  }
  out.entries = Array.from(new Set(out.entries)).sort();
  return out;
}"""


def _run() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(
            "[跳过] 未安装 playwright，无法做 PWA 验收。\n"
            "       安装：pip install -r requirements-web.txt"
        )
        return SKIP_EXIT

    httpd, base = _serve()
    failures: list[str] = []
    notes: list[str] = []
    js_errors: list[str] = []

    def check(condition: bool, label: str, detail: str = "") -> bool:
        if condition:
            print(f"  [OK] {label}")
        else:
            print(f"  [NO] {label}{('  ' + detail) if detail else ''}")
            failures.append(label + (f"（{detail}）" if detail else ""))
        return bool(condition)

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            page = context.new_page()
            # 只收 JS 异常。离线时的 console.error 多半是 "Failed to load resource"，
            # 那是**我们预期之内**的（网络真断了），不算页面崩了。
            page.on("pageerror", lambda e: js_errors.append(str(e)))

            step("第一次打开：等 service worker 注册并接管")
            page.goto(base, wait_until="domcontentloaded")
            page.wait_for_selector("#input", timeout=20000)
            registered = True
            try:
                page.wait_for_function(
                    "() => navigator.serviceWorker && navigator.serviceWorker.controller",
                    timeout=SW_TIMEOUT_MS,
                )
            except Exception:  # noqa: BLE001
                registered = False
            check(registered, "service worker 已注册并接管页面（controller 存在）")

            step("清单与图标：浏览器真的能取到")
            manifest = page.evaluate(
                """async () => {
                  const r = await fetch('/manifest.webmanifest');
                  return { status: r.status, body: await r.json() };
                }"""
            )
            check(manifest["status"] == 200, "manifest 可取", f"status={manifest['status']}")
            check(
                manifest["body"].get("display") == "standalone",
                "manifest 的 display 是 standalone",
                str(manifest["body"].get("display")),
            )
            icon_status = page.evaluate(
                "async () => (await fetch('/icon-192.png')).status"
            )
            check(icon_status == 200, "图标可取", f"status={icon_status}")

            step("预缓存内容：骨架要有，接口一个都不能有")
            cached = page.evaluate(CACHE_JS)
            entries = cached["entries"]
            for need in ("/index.html", "/app.js", "/cards.js", "/map.js"):
                check(need in entries, f"预缓存包含 {need}", f"实际 {entries}")
            api_entries = [e for e in entries if e.startswith("/api/")]
            check(
                not api_entries,
                "预缓存里没有任何 /api/ 条目（不缓存 SSE 流）",
                str(api_entries),
            )

            step("断网重载：页面必须还能打开")
            context.set_offline(True)
            reloaded = True
            try:
                page.reload(wait_until="domcontentloaded", timeout=30000)
            except Exception as exc:  # noqa: BLE001
                reloaded = False
                notes.append(f"断网重载异常：{type(exc).__name__}")
            check(reloaded, "断网时页面能重载")

            if reloaded:
                title_text = page.title()
                check("旅游" in title_text, "断网后标题正常", title_text)
                has_input = page.evaluate(
                    "() => { const e = document.getElementById('input');"
                    " return !!(e && e.offsetHeight > 0); }"
                )
                check(has_input, "断网后输入框可见（页面骨架从缓存来）")
                panes = page.evaluate(
                    "() => document.querySelectorAll('.pane').length"
                )
                check(panes >= 3, "断网后三栏结构还在", f"panes={panes}")
                offline_state = page.evaluate(
                    """async () => {
                      try { await fetch('/api/state'); return 'ok'; }
                      catch (_e) { return 'offline'; }
                    }"""
                )
                check(
                    offline_state == "offline",
                    "断网时 /api/state 确实取不到（证明离线不是假装的）",
                    offline_state,
                )
                # 落到 docs/images/ 而不是临时目录：这张图本身就是"断网也能打开"的证据，
                # 讲稿和文档可以直接引用（和 make_snapshot.py 写 docs/ 是同一个思路）。
                shots = ROOT / "docs" / "images"
                shots.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(shots / "pwa-offline.png"))
                print(f"  [提示] 断网截图：{shots / 'pwa-offline.png'}")

            context.set_offline(False)
            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()

    step("JS 异常检查")
    check(not js_errors, "没有未捕获的 JS 异常", "; ".join(js_errors[:3]))

    if failures:
        fail(f"PWA 冒烟有 {len(failures)} 项未通过")
        for item in failures:
            print(f"  - {item}")
        return 1

    ok(f"PWA 冒烟全部通过（{len(notes)} 条提示）")
    for note in notes:
        print(f"  [提示] {note}")
    return 0


def main(argv: list[str] | None = None) -> int:
    title("PWA 冒烟（6C.12）：安装 + 断网重载")
    return _run()


if __name__ == "__main__":
    raise SystemExit(main())
