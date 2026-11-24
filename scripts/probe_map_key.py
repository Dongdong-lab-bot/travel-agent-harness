"""百度地图 AK 体检：一把服务端、一把浏览器端，四类调用各打一次真接口。

    python scripts/probe_map_key.py            # 常规体检
    python scripts/probe_map_key.py --mask     # 额外打印 AK 掩码（确认读的是哪一把）

**只体检百度**：`PROVIDERS = ("baidu", "tencent", "amap")` 里百度是主力，也是唯一
能做折线的那家；腾讯/高德的 Key 配不配、通不通，都不影响本脚本的结论（脚本会提示这点）。

退出码：
    0   全部通过
    1   有硬失败（Key 无效 / 没勾服务 / IP 白名单 / Referer 白名单 / 参数拼错）
    77  没配 AK（或额度用尽这类**环境状况**）—— 不是代码缺陷

**为什么额度问题不算失败**：个人开发者地点检索只有 100 次/日，演示前一天跑过几次
就撞线了。把它当"失败"会让人去翻代码；真相是"等明天 0 点或买配额"。
但**配置问题必须当失败**：210（IP 白名单）与 220（Referer）不修，永远调不通。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent_harness.tools import _baidu  # noqa: E402
from agent_harness.tools import _geo  # noqa: E402

OK, FAIL, SKIP = 0, 1, 77

#: 额度类：环境状况，记"跳过"而不是"失败"。
_QUOTA = {4, 301, 302}


def _mask(key: str) -> str:
    """只露头尾，避免把 AK 打进日志/截图。"""
    if not key:
        return "(未配置)"
    if len(key) <= 8:
        return "**"
    return f"{key[:4]}...{key[-4:]}（{len(key)} 位）"


def _probe(name: str, payload, error) -> str:
    """跑一次调用并打印结论，返回 ``ok`` / ``skip`` / ``fail``。"""
    if error:
        print(f"  [失败] {name:<10} 请求没拿到 JSON：{error}")
        return "fail"
    message, hint = _baidu.check_status(payload)
    if not message:
        print(f"  [通过] {name:<10} status=0")
        return "ok"

    status = payload.get("status") if isinstance(payload, dict) else None
    tag = "跳过" if status in _QUOTA else "失败"
    print(f"  [{tag}] {name:<10} {message}")
    if hint:
        print(f"         -> {hint}")
    return "skip" if status in _QUOTA else "fail"


def check_server_key() -> list[str]:
    """服务端 AK：地理编码 / POI / 驾车 / 公交 各一次。"""
    print("=" * 68)
    print("一、服务端 AK（BAIDU_MAP_AK）—— 后端 Web 服务 API")
    print("=" * 68)

    key = _baidu.get_key()
    print(f"  AK：{_mask(key)}")
    if not key:
        print("  [跳过] 没配 BAIDU_MAP_AK")
        print("         -> 在 .env 里填服务端 AK（应用类型选「服务端」）")
        return ["skip"]

    results = [
        _probe("geocode", *_baidu.geocode("成都天府广场")),
        _probe("poi", *_baidu.poi_search("酒店", "region(成都,0)", page_size=1)),
        _probe("driving", *_baidu.route("driving", "30.630,104.142", "30.669,104.058")),
        _probe("transit", *_baidu.route("transit", "30.630,104.142", "30.669,104.058")),
    ]
    return results


def check_js_key() -> list[str]:
    """浏览器端 AK：只能确认"配没配"，能不能画图要靠真浏览器（W9）。"""
    print()
    print("=" * 68)
    print("二、浏览器端 AK（BAIDU_MAP_JS_AK）—— 网页底图 BMapGL")
    print("=" * 68)

    js_key = _baidu.get_js_key()
    print(f"  AK：{_mask(js_key)}")
    if not js_key:
        print("  [跳过] 没配 BAIDU_MAP_JS_AK -> 网页地图会走「没有 Key」的降级文案")
        print("         -> 再建一个应用，类型选「浏览器端」，Referer 白名单填 *")
        return ["skip"]
    if js_key == _baidu.get_key():
        print("  [失败] 两把 AK 是同一个值 —— 服务端 AK 不能用于 JS API（会报 203）")
        return ["fail"]

    print("  [通过] 已配置，且与服务端 AK 不同")
    print("         真实渲染要用浏览器开 app.main 的首页目视（playwright 冒烟脚本已随旧前端删除）")
    return ["ok"]


def show_quota_state() -> None:
    """今天被判定用尽的接口（进程内状态，本次体检刚产生的）。"""
    snapshot = _baidu.quota_snapshot()
    if not snapshot:
        return
    print()
    print("本次体检触发的熔断（同一进程内后续调用不会再打这些接口）：")
    for url, day in snapshot.items():
        print(f"  - {url}  @ {day}")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    print()
    print("百度地图 AK 体检（百度是主力；腾讯/高德为兜底，本脚本不体检它们）")
    print(f"  PROVIDERS：{_geo.PROVIDERS}")
    if not _baidu.get_key():
        # 只配了兜底那两家时，本脚本会一路"没配 AK"，而地图其实能用（除了折线）。
        # 这种误诊要在这里说清，否则用户会以为自己配错了。
        others = [name for name, ok in _geo.available().items() if ok and name != "baidu"]
        if others:
            print(f"  提示：没配百度 AK，但 {' / '.join(others)} 有 Key —— 地图工具可用；")
            print("        仅「真实路线折线」用不了（只有百度实现 route_path）。")
    print()

    results = check_server_key() + check_js_key()
    show_quota_state()

    print()
    if "fail" in results:
        print("[结果] 有硬失败。上面每条的「->」就是修法；修完再跑一次。")
        return FAIL
    if all(item == "skip" for item in results):
        print("[结果] 没配 AK（或额度用尽）。这不是代码问题，配好/等额度恢复再跑。")
        return SKIP
    if "skip" in results:
        print("[结果] 部分通过，其余被跳过（额度或未配置）。后端核心能力已可用。")
        return OK
    print("[结果] 全部通过。")
    return OK


if __name__ == "__main__":
    raise SystemExit(main())
