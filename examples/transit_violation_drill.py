"""违例演练：把本轮三处关键逻辑各自改坏一次，确认对应用例真的会红。

不是"跑一遍看绿"，是**确认护栏会响**。三处：
1. 腾讯 ``_minutes`` 照百度那样除 60 —— 分钟被当秒。
2. ``_transit_itinerary_missing`` 恒返回 False —— 百度没换乘链也不再换源。
3. ``_resolve_by_city`` 恒返回 None —— city 参数形同不存在。

每处改坏 -> 跑指定用例 -> 必须红 -> 按**原字节**还原。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable

CASES = [
    (
        "腾讯 duration 当成秒（除以 60）",
        ROOT / "agent_harness/tools/_tencent.py",
        "    value = as_int(raw)\n    if value is None or value <= 0:\n        return None\n    return value",
        "    value = as_int(raw)\n    if value is None or value <= 0:\n        return None\n    return max(1, int(round(value / 60)))",
        "tests/test_tencent_transit.py::test_transit_duration_is_taken_as_minutes_not_seconds",
    ),
    (
        "无换乘链也直接返回（不换源）",
        ROOT / "agent_harness/tools/_geo.py",
        "    routes = (payload.get(\"result\") or {}).get(\"routes\") or []\n    for candidate in routes:\n        if not isinstance(candidate, dict):\n            continue\n        segments = candidate.get(\"segments\")\n        if isinstance(segments, list) and segments:\n            return False\n    return True",
        "    return False",
        "tests/test_tencent_transit.py::test_transit_without_itinerary_falls_back_to_tencent",
    ),
    (
        "city 参数被忽略（永远只走地理编码）",
        ROOT / "agent_harness/tools/map.py",
        "    if city.strip():\n        found = _resolve_by_city(raw, city.strip(), label)",
        "    if False:\n        found = _resolve_by_city(raw, city.strip(), label)",
        "tests/test_tools_map.py::test_plan_route_with_city_uses_poi_search",
    ),
    (
        "公交换乘链不给备选（问地铁被答成公交）",
        ROOT / "agent_harness/tools/map.py",
        '    if "segments" in primary and len(usable) > 1:\n        primary["alternatives"] = usable[1:]',
        "    if False:\n        primary[\"alternatives\"] = usable[1:]",
        "tests/test_tools_map.py::test_transit_payload_carries_alternatives",
    ),
]


def main() -> int:
    failures = 0
    for name, path, old, new, test in CASES:
        original = path.read_bytes()  # 按字节留底：CRLF / BOM 都不能被改写
        text = original.decode("utf-8")
        # 本仓的 .py 是 **CRLF**（Windows 检出）。锚点按 \n 写、按文件实际换行匹配 ——
        # 不然会报"锚点出现 0 次"的假失败（2026-10-19 就是这么踩过一次）。
        if "\r\n" in text:
            old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
        if old not in text:
            print(f"[跳过] {name}：锚点没找到（说明代码已变，先更新演练）")
            failures += 1
            continue
        try:
            path.write_bytes(text.replace(old, new, 1).encode("utf-8"))
            result = subprocess.run(
                [PY, "-m", "pytest", test, "-x", "-q"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            red = result.returncode != 0
            print(f"[{'会红' if red else '仍然绿（护栏失效！）'}] {name}")
            if not red:
                failures += 1
        finally:
            path.write_bytes(original)

    print()
    if failures:
        print(f"{failures} 项不符：有护栏没拦住改动")
        return 1
    print(f"{len(CASES)}/{len(CASES)} 违例都会红，已按原字节还原")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
