"""一次性探测脚本：验证机票数据源在"无头浏览器渲染"下能否拿到真实内容。

跑法：
    python scripts/probe_flight_source.py

它只做探测、不产出交付物。目的是回答一个问题：
    OTA 的 JSON 接口被风控拦死之后，用真实浏览器渲染它们的搜索结果页，
    能不能读到航班号 / 起飞时间 / 票价？

结论会决定 search_flight 工具怎么实现（真接口 or 渲染 or 放弃）。
"""

from __future__ import annotations

import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent_harness.tools.fetch_js import _render_html, playwright_available, chromium_available

TARGETS = [
    (
        "携程-国内单程列表",
        "https://flights.ctrip.com/online/list/oneway-bjs-sha?depdate=2026-10-20",
    ),
    (
        "去哪儿-单程列表",
        "https://flight.qunar.com/site/oneway_list.htm"
        "?searchDepartureAirport=%E5%8C%97%E4%BA%AC"
        "&searchArrivalAirport=%E4%B8%8A%E6%B5%B7"
        "&searchDepartureTime=2026-10-20&startSearch=true",
    ),
    (
        "去哪儿-低价透视",
        "https://flight.qunar.com/touch/domestic/list?dep=%E5%8C%97%E4%BA%AC"
        "&arr=%E4%B8%8A%E6%B5%B7&date=2026-10-20",
    ),
    ("飞常准-航班动态", "https://www.variflight.com/"),
]

#: 能在文本里出现的"机票特征"：航班号、价格、时间
PATTERNS = {
    "航班号": re.compile(r"\b(?:CA|MU|CZ|HU|MF|FM|ZH|3U|SC|GS|KN|PN|EU|TV|NS|KY|JD|GJ)\d{3,4}\b"),
    "价格": re.compile(r"[\u00a5\uffe5]\s?\d{3,5}"),
    "时刻": re.compile(r"\b\d{1,2}:\d{2}\b"),
}


def main() -> int:
    if not playwright_available() or not chromium_available():
        print("playwright / chromium 不可用，跳过探测")
        return 77

    for name, url in TARGETS:
        print("=" * 70)
        print(f"### {name}")
        print(f"    {url}")
        t0 = time.time()
        try:
            html, final_url, title = _render_html(url, 25000)
        except Exception as exc:  # noqa: BLE001
            print(f"    [渲染失败] {type(exc).__name__}: {str(exc)[:120]}")
            continue
        print(f"    渲染耗时 {time.time() - t0:.1f}s | html {len(html)} 字节 | 标题: {title!r}")
        print(f"    final_url: {final_url}")

        low = html.lower()
        blocked = [k for k in ("whaleguard", "captcha", "verify", "验证", "安全验证", "访问过于频繁")
                   if k in low]
        if blocked:
            print(f"    [疑似风控] 命中关键词: {blocked}")

        text = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", html)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text)
        print(f"    可见文本 {len(text)} 字")
        for label, pat in PATTERNS.items():
            hits = pat.findall(text)[:8]
            print(f"      {label}: 命中 {len(pat.findall(text))} 个 -> {hits}")
        print(f"    文本片段: {text[:300]}")
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
