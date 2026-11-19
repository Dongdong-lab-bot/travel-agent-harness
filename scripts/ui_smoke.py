"""界面冒烟：用真浏览器打开页面、问一句、等回复、截图。

    python scripts/ui_smoke.py [--url http://127.0.0.1:8001] [--keep-open]

它不是 pytest 用例：真实运行要 30~90 秒并且打外网（模型 + 图片源），放进
测试套件会让"跑一次全量"从两分钟变成五分钟，还会因配额波动而偶发红。
放这里，改完前端手动跑一遍。

产物落在 ``data/ui-shots/``：``home.png`` / ``chat.png`` / ``artifacts.png``。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8001")
    parser.add_argument(
        "--question",
        default="帮我排一个深圳两天的行程，想去深圳湾公园、海上世界、莲花山公园，两个人，预算大概多少",
    )
    parser.add_argument("--timeout", type=int, default=240)
    parser.add_argument("--keep-open", action="store_true")
    args = parser.parse_args()

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("没装 playwright：pip install -r requirements-web.txt")
        return 2

    shots = ROOT / "data" / "ui-shots"
    shots.mkdir(parents=True, exist_ok=True)
    problems: list[str] = []

    # 复用本机 Chrome/Edge：playwright 自带内核大多没跑过 `playwright install`，
    # 而项目里抓取工具本来就是"系统浏览器优先"（fetch_js._launch）。
    from agent_harness.tools.fetch_js import _system_browser

    system = _system_browser()
    launch_kwargs: dict = {}
    if system:
        launch_kwargs["channel"] = "chrome" if "chrome" in system.lower() else "msedge"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, **launch_kwargs)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.on(
            "console",
            lambda m: problems.append(f"console.{m.type}: {m.text}")
            if m.type == "error"
            else None,
        )
        page.on("pageerror", lambda e: problems.append(f"pageerror: {e}"))

        page.goto(args.url, wait_until="networkidle", timeout=30000)
        if page.title() != "旅小游":
            problems.append(f"标题不对：{page.title()}")
        page.screenshot(path=str(shots / "home.png"))
        print("[1/4] 首页已截图")

        page.fill("#hero-input", args.question)
        page.click("#hero-send")
        page.wait_for_selector("#view-chat.on", timeout=20000)
        print("[2/4] 已进入对话页")

        # 运行卡片出现 → 再消失，说明一轮跑完了
        try:
            page.wait_for_selector("#running-card", timeout=20000)
        except Exception:
            problems.append("没看到运行中的进度卡")
        try:
            page.wait_for_selector("#running-card", state="detached", timeout=args.timeout * 1000)
        except Exception:
            problems.append("等回复超时")
        print("[3/4] 回复完成")

        page.wait_for_selector(".bubble-bot", timeout=10000)
        page.screenshot(path=str(shots / "chat.png"))

        # 选项卡
        page.click('#tabs button[data-tab="itinerary"]')
        page.wait_for_timeout(400)
        page.screenshot(path=str(shots / "artifacts.png"))

        counts = page.evaluate(
            """() => ({
              msgs: document.querySelectorAll('.msg-wrap').length,
              users: document.querySelectorAll('.bubble-user').length,
              bots: document.querySelectorAll('.bubble-bot').length,
              meta: document.querySelectorAll('.meta-bar').length,
              tabs: document.querySelectorAll('#tabs button').length,
              itin: document.querySelectorAll('.itin-day').length,
              budget: 0,
              flow: 0,
            })"""
        )

        # 逐个选项卡收集"有没有内容"，空选项卡说明工具没跑或产物没入库
        for tab, key, sel in (
            ("budget", "budget", ".bud-row"),
            ("flow", "flow", ".flow-svg"),
        ):
            page.click('#tabs button[data-tab="%s"]' % tab)
            page.wait_for_timeout(350)
            counts[key] = page.evaluate("() => document.querySelectorAll('%s').length" % sel)
            page.screenshot(path=str(shots / ("tab-%s.png" % tab)))

        print("[4/4] 计数：", counts)

        if counts["bots"] == 0:
            problems.append("没有助手气泡")
        if counts["meta"] == 0:
            problems.append("没有元信息条（来源/耗时/tokens）")
        # 只问了一句，用户气泡就该只有一条；多出来的是本地占位和服务器消息叠了
        if counts["users"] != 1:
            problems.append("用户气泡 %d 条（应为 1 条）" % counts["users"])
        if counts["itin"] == 0:
            problems.append("规划选项卡是空的（模型没调 plan_itinerary？）")
        if counts["budget"] == 0:
            problems.append("预算选项卡是空的（模型没调 estimate_budget？）")
        if counts["flow"] == 0:
            problems.append("流程图没画出来")

        if args.keep_open:
            page.wait_for_timeout(600000)

        browser.close()

    if problems:
        print("\n发现问题：")
        for item in problems[:20]:
            print("  -", item)
        return 1

    print("\n界面正常，截图在", shots)
    return 0


if __name__ == "__main__":
    sys.exit(main())
