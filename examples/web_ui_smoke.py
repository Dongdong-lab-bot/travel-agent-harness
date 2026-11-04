"""网页界面冒烟（对应 6C.4 ~ 6C.11）：**用真实浏览器**打开页面，验证看得见的结果。

## 为什么必须有这么一条

后端 JSON 正确 ≠ 用户看到正确。踩过一次很典型的坑：数据层已经把 121 的真因
（额度没分配给 Key）写清楚了，但用户看到的还是旧文案 —— 中间隔着"提示词会不会照抄"
和"终端编码能不能显示"两层。网页同理：``tool_result`` 的 JSON 完全正确，
卡片却可能因为一个 JS 异常而根本不渲染。

所以这里不看 JSON，只看 DOM：卡片在不在、**"排不了"有没有显式画出来**、
"演示数据"角标有没有挂上、手机视口会不会横向溢出。

## 两种模式（外加自动降级）

- 默认：有地图 Key 时验证地图真的画出 canvas；
- ``--no-map``：**把地图 Key 摘掉**，验证 6C.11 的降级路径 ——
  页面照常打开、行程卡片照常显示、地图位置换成一句说明。
  这条不能只写在文档里，必须真的跑一遍。
- **自动降级**：没配 Key，或者探一次 POI 发现配额/授权不可用（``status=121`` 之类），
  就直接按 ``--no-map`` 口径验收，并把原因打出来。
  没有这一步时，外部配额用尽会让"酒店卡片必须存在"这条断言误红 ——
  2026-10-18 真发生过一次（W9 报 3 项失败，根因是 ``place/v1/search`` 当日额度用尽）。

用法::

    %PY% examples\\web_ui_smoke.py
    %PY% examples\\web_ui_smoke.py --no-map          # 验证无 Key 降级
    %PY% examples\\web_ui_smoke.py --shots D:\\shots  # 截图另存

退出码：0 通过 / 1 失败 / 77 跳过（未装 playwright）。
"""

from __future__ import annotations

import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

from _common import ROOT, SKIP_EXIT, fail, ok, step, title

#: 等页面把整个 demo 脚本跑完的上限。5 步 Agent 循环里有两步要联网
#: （天气、腾讯 POI），慢网下 20 秒也很正常，这里给足余量。
RUN_TIMEOUT_MS = 90000


def _parse(argv: list[str]) -> dict:
    opts = {"no_map": False, "shots": ""}
    for item in argv:
        if item == "--no-map":
            opts["no_map"] = True
        elif item.startswith("--shots="):
            opts["shots"] = item.split("=", 1)[1]
    return opts


class Checker:
    """收集"通过/失败"，最后统一决定退出码。

    失败项要能**一眼看出是哪一条**，所以每条都带一句人话说明，
    而不是只有一个 assert 的堆栈。
    """

    def __init__(self) -> None:
        self.failures: list[str] = []
        self.notes: list[str] = []

    def check(self, condition: bool, label: str, detail: str = "") -> bool:
        if condition:
            print(f"  [OK] {label}")
        else:
            print(f"  [NO] {label}{('  ' + detail) if detail else ''}")
            self.failures.append(label + (f"（{detail}）" if detail else ""))
        return bool(condition)

    def note(self, text: str) -> None:
        print(f"  [提示] {text}")
        self.notes.append(text)


METRICS_JS = """() => ({
  days: document.querySelectorAll('.day').length,
  cuts: document.querySelectorAll('.slot.cut').length,
  cutTexts: Array.from(document.querySelectorAll('.cut-reason')).map(e => e.textContent.trim()),
  hotels: document.querySelectorAll('.hotel-name').length,
  mockBadges: document.querySelectorAll('.mock-badge').length,
  bookBtns: document.querySelectorAll('.book-btn').length,
  mapCard: getComputedStyle(document.getElementById('plan-map')).display,
  fallbackShown: getComputedStyle(document.getElementById('map-fallback')).display,
  fallbackText: (document.getElementById('map-fallback').textContent || '').trim(),
  canvas: document.querySelectorAll('#mapbox canvas').length,
  planCount: (document.getElementById('plancount') || {}).textContent || '',
  toolChips: document.querySelectorAll('.toolchip').length,
  hOverflow: document.documentElement.scrollWidth - window.innerWidth
})"""


def _serve(opts: dict) -> tuple[object, str]:
    """起一个只监听回环的临时服务，端口交给系统分配（避免和 8000 撞车）。"""
    sys.path.insert(0, str(ROOT))
    import web_server
    from agent_harness.tools import _baidu

    if opts["no_map"]:
        # **两把 Key 都要摘**：服务端 AK 管取坐标，浏览器端 AK 管底图。
        # 只摘一把等于"无地图口径"失效 —— 酒店卡片照样出现，11 项断言随即错位。
        _baidu.get_key = lambda: ""
        _baidu.get_js_key = lambda: ""

    session = web_server.build_session(demo=True)
    web_server.Handler.session = session
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, f"http://127.0.0.1:{port}"


def _poi_unavailable_reason() -> str:
    """探一次 POI 搜索：能用返回空串，不能用返回人话原因（**探针花 1 次配额**）。

    走门面 —— 任何一家不可用都会体现在这次探针里，所以"探针失败"就等于
    "地图能力当前不可用"，这正是本脚本要判的东西。
    """
    sys.path.insert(0, str(ROOT))
    from agent_harness.tools import _geo

    try:
        payload, request_error = _geo.poi_search(
            "宽窄巷子", "region(成都,0)", page_size=1
        )
        if request_error:
            return f"请求失败：{request_error}"
        message, _hint = _geo.check_status(payload)
        if message:
            return message
        items = (payload or {}).get("data") or []
        if not isinstance(items, list) or not items:
            return "POI 搜索没有返回任何结果"
    except Exception as exc:  # noqa: BLE001 - 探针本身不许把验收带崩
        return f"{type(exc).__name__}: {exc}"
    return ""


def _auto_mode(opts: dict) -> dict:
    """没有可用地图能力时，自动转成 ``--no-map`` 口径。

    为什么需要这一步：``search_hotels`` 依赖地图 POI（百度），而 POI 的日额度很小
    （个人开发者 ``place/v1/search`` 只有 200 次）。额度用尽时工具**如实报错**，
    页面上本来就不会有酒店卡片 —— 但本脚本早期硬要求"酒店卡片必须存在"，
    于是把"外部配额用尽"判成了"前端坏了"（2026-10-18 真误红过一次：
    W9 报 3 项失败，其实 W7/W8 早已因 121 跳过）。

    降级必须**说出来**：静默跳过比误红更坏 —— 前者让人以为验过了。
    """
    if opts["no_map"]:
        return opts

    sys.path.insert(0, str(ROOT))
    from agent_harness.tools import _geo

    if not _geo.has_any_key():
        print("  [提示] 百度地图 Key 没配，自动按「无地图」口径验收。")
        return {**opts, "no_map": True}

    reason = _poi_unavailable_reason()
    if reason:
        print(f"  [提示] 地图能力当前不可用（{reason}）")
        print("         自动按「无地图」口径验收 —— 这是外部配额/授权问题，不是页面坏了；")
        print("         配额恢复后重跑，酒店与地图那几项会回来。")
        return {**opts, "no_map": True}
    return opts


def _run(opts: dict) -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(
            "[跳过] 未安装 playwright，无法做浏览器验收。\n"
            "       安装：pip install -r requirements-web.txt\n"
            "             然后再 PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright\n"
            "             python -m playwright install chromium"
        )
        return SKIP_EXIT

    opts = _auto_mode(opts)
    httpd, base = _serve(opts)
    shots = Path(opts["shots"]).resolve() if opts["shots"] else (
        ROOT / ".pytest_tmp" / f"web_ui_{time.strftime('%Y%m%d-%H%M%S')}"
    )
    shots.mkdir(parents=True, exist_ok=True)

    checker = Checker()
    page_errors: list[str] = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()

            # ---------------- 桌面：1440x900 ----------------
            step("桌面视口 1440x900：提问 -> 等 Agent 跑完 -> 读 DOM")
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.on("pageerror", lambda e: page_errors.append(f"pageerror: {e}"))
            page.on(
                "console",
                lambda m: page_errors.append(f"console.{m.type}: {m.text}")
                if m.type == "error"
                else None,
            )
            page.goto(base, wait_until="domcontentloaded")
            page.wait_for_selector("#input", timeout=20000)
            page.fill("#input", "帮我排成都三日游")
            page.click("#send")

            # 等"最后一条气泡不再是 pending"= final_answer 已落地
            page.wait_for_function(
                "() => !document.querySelector('.bubble.pending')",
                timeout=RUN_TIMEOUT_MS,
            )
            page.wait_for_selector(".day", state="attached", timeout=20000)
            time.sleep(3.0)  # 给地图 SDK 一点加载时间

            desk = page.evaluate(METRICS_JS)
            page.screenshot(path=str(shots / "desktop.png"))

            checker.check(desk["days"] == 3, "行程卡片按天渲染", f"days={desk['days']}")
            checker.check(
                desk["cuts"] >= 3,
                "被撤掉的时段显式标成「排不了」",
                f"cuts={desk['cuts']}（首日 1 + 末日 2）",
            )
            checker.check(
                # 注意 ``bool(list) and all(...)``：只写 ``all(...)`` 时，
                # 列表为空会返回 True —— "一条都没渲染"反而算通过（假绿，踩过一次）。
                bool(desk["cutTexts"]) and all(len(t) > 8 for t in desk["cutTexts"]),
                "「排不了」带了具体原因，不是空白",
                str(desk["cutTexts"])[:120],
            )
            checker.check(
                desk["hOverflow"] <= 0,
                "桌面无横向溢出",
                f"overflow={desk['hOverflow']}",
            )

            if opts["no_map"]:
                checker.check(
                    desk["fallbackShown"] != "none" and "地图未启用" in desk["fallbackText"],
                    "无 Key 时地图降级为说明文字（6C.11）",
                    desk["fallbackText"][:80],
                )
                checker.check(
                    desk["hotels"] == 0,
                    "无 Key 时不会伪造酒店卡片",
                    f"hotels={desk['hotels']}",
                )
            else:
                checker.check(
                    desk["hotels"] >= 1, "酒店卡片渲染出来", f"hotels={desk['hotels']}"
                )
                checker.check(
                    desk["mockBadges"] >= 1,
                    "「演示报价」角标挂在酒店卡片上（C-8）",
                    f"badges={desk['mockBadges']}",
                )
                checker.check(
                    desk["bookBtns"] >= 1, "预订/购票按钮存在", f"buttons={desk['bookBtns']}"
                )
                if desk["canvas"] >= 1:
                    checker.check(True, "百度 GL 地图已渲染", "canvas>=1")
                else:
                    # 地图降级是**允许**的路径（断网 / Key 未启用 JS API / 坐标解析不到），
                    # 所以这里给"提示"而不是"失败"；真正该失败的是卡片没出来。
                    checker.note(
                        "地图没有画出来，走的是降级路径："
                        + (desk["fallbackText"][:90] or "（无说明）")
                    )

            page.close()

            # ---------------- 手机：390x844 ----------------
            step("手机视口 390x844：tab 切换 + 触摸目标 + 横向溢出")
            mobile = browser.new_page(
                viewport={"width": 390, "height": 844},
                is_mobile=True,
                has_touch=True,
                user_agent=(
                    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
                    "Mobile/15E148 Safari/604.1"
                ),
            )
            mobile.on("pageerror", lambda e: page_errors.append(f"mobile pageerror: {e}"))
            mobile.goto(base, wait_until="domcontentloaded")
            mobile.wait_for_selector("#input", timeout=20000)
            mobile.fill("#input", "帮我排成都三日游")
            mobile.click("#send")
            mobile.wait_for_function(
                "() => !document.querySelector('.bubble.pending')",
                timeout=RUN_TIMEOUT_MS,
            )
            mobile.wait_for_selector(".day", state="attached", timeout=20000)
            time.sleep(2.0)

            tabbar = mobile.evaluate(
                "() => getComputedStyle(document.querySelector('.tabbar')).display"
            )
            checker.check(tabbar == "flex", "窄屏出现底部 tab", f"display={tabbar}")
            mobile.screenshot(path=str(shots / "mobile-chat.png"))

            # 切到"行程"：地图容器刚从 display:none 变可见，必须重新量尺寸
            mobile.click('[data-goto="plan"]')
            time.sleep(2.5)
            mob = mobile.evaluate(METRICS_JS)
            pane = mobile.evaluate(
                "() => getComputedStyle(document.querySelector('.pane-plan')).display"
            )
            mobile.screenshot(path=str(shots / "mobile-plan.png"))

            checker.check(pane == "flex", "切 tab 后行程面板可见", f"display={pane}")
            checker.check(mob["days"] == 3, "手机上行程同样完整", f"days={mob['days']}")
            checker.check(
                mob["hOverflow"] <= 0, "手机无横向溢出", f"overflow={mob['hOverflow']}"
            )
            tap = mobile.evaluate(
                """() => {
                  const b = document.querySelector('.tabbar button');
                  return b ? Math.round(b.getBoundingClientRect().height) : 0;
                }"""
            )
            checker.check(tap >= 44, "底部 tab 触摸目标不小于 44px", f"height={tap}")

            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()

    step("页面错误检查")
    checker.check(not page_errors, "没有 JS 异常 / console.error", "; ".join(page_errors[:3]))

    print(f"\n截图目录：{shots}")
    if checker.failures:
        fail(f"网页界面冒烟有 {len(checker.failures)} 项未通过")
        for item in checker.failures:
            print(f"  - {item}")
        return 1

    ok(f"网页界面冒烟全部通过（{len(checker.notes)} 条提示）")
    return 0


def main(argv: list[str] | None = None) -> int:
    opts = _parse(list(sys.argv[1:] if argv is None else argv))
    title(
        "网页界面冒烟（6C.4 ~ 6C.11）"
        + ("  —— 模式：无地图 Key，验证降级" if opts["no_map"] else "")
    )
    return _run(opts)


if __name__ == "__main__":
    raise SystemExit(main())
