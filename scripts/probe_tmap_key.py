"""腾讯地图 Key 体检：确认 ``.env`` 里的 ``TENCENT_MAP_KEY`` 真的能用。

读 Key 走**工具层同一入口**（``agent_harness.tools._tencent.get_map_keys``），
错误码表走**工具层同一份表**（``agent_harness.tools._tencent.TENCENT_STATUS_HINTS``），
所以这里通过 = 工具层一定拿得到这个 Key，且这里报的错就是工具会报的错。
依次打三个最小请求：

    1. 地点搜索   ``place/v1/search``        POI 检索（顺带验证域名白名单）
    2. 地址转坐标 ``geocoder/v1/``           正地理编码（地址 -> GCJ-02 坐标）
    3. 驾车路线   ``direction/v1/driving``   距离与耗时（行程规划要用它）

退出码：``0`` 三项全通过 / ``1`` 有 Key 但请求失败 / ``2`` 没配 Key。

用法：``%PY% scripts\\probe_tmap_key.py``        只体检**第一把**（日常）
      ``%PY% scripts\\probe_tmap_key.py --all``  逐把体检**全部** Key（加完 Key 用这个）

``--all`` 按 ``.env`` 的位次逐把跑，最后给一张汇总表 —— 加了几把 Key 之后
"哪把能用、哪把是 `121`"一眼就能看出来，不用一把一把改环境变量。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_harness.tools._http import TIMEOUT, build_session  # noqa: E402
from agent_harness.tools._tencent import (  # noqa: E402
    BASE,
    TENCENT_STATUS_HINTS,
    get_map_keys,
)


def _poi_summary(payload: dict) -> str:
    data = payload.get("data") or []
    first = data[0].get("title", "-") if data else "-"
    return f"命中 {payload.get('count', len(data))} 条，首条：{first}"


def _geocoder_summary(payload: dict) -> str:
    loc = (payload.get("result") or {}).get("location") or {}
    return f"坐标 GCJ-02：{loc.get('lng')},{loc.get('lat')}"


def _route_summary(payload: dict) -> str:
    routes = (payload.get("result") or {}).get("routes") or []
    if not routes:
        return "无可用路线"
    route = routes[0]
    # 官方口径：distance 单位「米」，duration 单位「分钟」（已核实）。
    km = (route.get("distance") or 0) / 1000.0
    return f"距离 {km:.1f} 公里，预估 {route.get('duration')} 分钟"


#: (名称, URL, 参数, 摘要函数)。``from`` / ``to`` 用 **纬度,经度**（注意纬度在前）。
_CHECKS: list[tuple[str, str, dict[str, Any], Callable[[dict], str]]] = [
    (
        "地点搜索  place/v1/search",
        f"{BASE}/place/v1/search",
        {"keyword": "故宫", "boundary": "region(北京,0)", "page_size": 3},
        _poi_summary,
    ),
    (
        "地址转坐标 geocoder/v1",
        f"{BASE}/geocoder/v1/",
        {"address": "北京市东城区景山前街4号"},
        _geocoder_summary,
    ),
    (
        "驾车路线  direction/v1/driving",
        f"{BASE}/direction/v1/driving/",
        {"from": "39.915285,116.403857", "to": "39.771075,116.351395"},
        _route_summary,
    ),
]


def _hit(
    session, name: str, url: str, params: dict, key: str, summarize, brief: bool = False
) -> bool:
    """打一个接口并判定成败。

    ``brief`` 用于 ``--all`` 的逐把模式：失败时只打短码，**不重复那 200 字的
    排查清单**（多把 Key 一起体检时它会出现 N 次，把汇总表淹掉）。完整清单
    在最后统一给一次。
    """
    t0 = time.perf_counter()
    try:
        resp = session.get(url, params=dict(params, key=key), timeout=TIMEOUT)
    except Exception as exc:  # noqa: BLE001 —— 体检脚本要能自己报告失败
        print(f"  [NO] {name}：连接失败 {type(exc).__name__}: {exc}")
        return False
    ms = (time.perf_counter() - t0) * 1000

    try:
        payload = resp.json()
    except ValueError:
        print(f"  [NO] {name}：HTTP {resp.status_code}，返回不是 JSON：{resp.text[:80]}")
        return False

    status = payload.get("status")
    if status == 0:
        print(f"  [OK] {name}：{ms:.0f} ms，{summarize(payload)}")
        return True

    if brief:
        print(f"  [NO] {name}：status={status} {payload.get('message')}")
        return False

    hint = TENCENT_STATUS_HINTS.get(status, "未知错误，请对照官方文档")
    print(f"  [NO] {name}：status={status} {payload.get('message')} —— {hint}")
    return False


def _probe_one(session, key: str, brief: bool = False) -> int:
    """体检一把 Key，返回通过项数。"""
    passed = 0
    for name, url, params, summarize in _CHECKS:
        if _hit(session, name, url, params, key, summarize, brief=brief):
            passed += 1
    return passed


def _mask(key: str) -> str:
    """``5STBZ****FBOS`` —— 报告里可以出现的前缀/后缀，够认人、不够用。"""
    return f"{key[:4]}****{key[-4:]}" if len(key) > 8 else "****"


def main() -> int:
    keys = get_map_keys()
    probe_all = any(arg in ("--all", "-a") for arg in sys.argv[1:])

    print("腾讯地图 Key 体检")
    print("-" * 46)
    if not keys:
        print("未检测到 TENCENT_MAP_KEY，跳过体检。")
        print()
        print("配置方法：打开项目根目录的 .env，把这一行填上你的 Key：")
        print("    TENCENT_MAP_KEY=")
        print("（.env 已被 .gitignore 忽略，不会进版本库。）")
        return 2

    targets = keys if probe_all else keys[:1]
    if len(keys) > 1 and not probe_all:
        print(f"检测到 {len(keys)} 把 Key，本次只体检第一把；加 --all 逐把体检。")
        print()

    session = build_session()
    results: list[tuple[int, str, int]] = []
    for index, key in targets:
        if len(targets) > 1:
            print(f"--- #{index}  {_mask(key)}（长度 {len(key)}）---")
        else:
            print(f"Key：{_mask(key)}（长度 {len(key)}）")
        print()
        results.append((index, key, _probe_one(session, key, brief=len(targets) > 1)))
        if len(targets) > 1:
            print()

    if len(results) > 1:
        print("汇总（# 就是 .env 里的位次：`#3` 对应 TENCENT_MAP_KEY_3）：")
        for index, key, passed in results:
            verdict = "三项全通" if passed == len(_CHECKS) else f"{passed}/{len(_CHECKS)} 项通过"
            print(f"  #{index}  {_mask(key)}  {verdict}")
        print()

    total = sum(passed for _, _, passed in results)
    full = len(_CHECKS) * len(results)
    print(f"结果：{total}/{full} 项通过")

    if total < full:
        print()
        print("排查顺序（`status=121` 的新 Key，九成是第 1 条）：")
        print("  1. 配额管理 -> 账户额度：确认目标接口那一行的「已分配」是否 > 0。")
        print("     若显示成「0 / 200」这类（已分配 0），说明账户有额度、但没分给这个 Key")
        print("     —— 点该行的「配额分配」，或点右上角「一键分配」（只有一个 Key 时用它最省事）。")
        print("     **点完要等一会儿才生效**（实测等了几分钟，期间仍报 121 —— 不是没生效，是还没传播到）。")
        print("     同一行的「并发量」也常是 0/5，要一起分；只分调用量会撞 120（时好时坏，最难查）。")
        print("     `/ws/direction/v1` 不在首屏，记得滚到底单独分 —— 否则症状是「地理编码好了、路线一直 121」。")
        print("     账号下有多把 Key 时别用「一键分配」（会在 Key 之间分摊），逐行指定给要用那把。")
        print("  2. 若「已分配」已经不为 0，那才是当日额度真的用尽：次日 0 点自动重置，不扣费。")
        print("     可用「配额管理 -> Key额度」按 Key 复核今日调用量。")
        print("  3. 应用管理 -> 你的应用 -> 该 Key 是否勾了 WebServiceAPI（没勾报的是 113，不是 121）。")
        print("  4. 鉴权方式若是「域名白名单」，输入框留空 = 不限制。")
    return 0 if total == full else 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:  # noqa: BLE001 —— 没有 reconfigure 的流就跳过
        pass
    raise SystemExit(main())
