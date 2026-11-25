"""地图类工具的冒烟脚本：``plan_route``（路线）+ ``find_stay``（住宿）+ 三处购票链接。

对应 FR-29 / FR-30 / FR-31。已挂进 ``run_milestones.py`` 的 ``WEB_CHECKS`` 作 **W7**。

**为什么现在敢挂进去了**（早先特意没挂）：`run_milestones.py` 的 ``needs_key`` 判的是
**大模型 Key**，而地图用的是**另一把 Key**（``TENCENT_MAP_KEY``，还带每日配额）。
挂进去原本会出现"大模型配好了、地图配额不可用 → 验收报失败"的误报。
现在这个顾虑已经消除：本脚本遇到"没配 Key / 配额不可用"时返回 ``_common.SKIP_EXIT``(77)，
而 ``run_milestones.py`` 把 77 记为**「跳过」而不是「失败」**。
（W7 的 ``needs_key`` 也特意写 False —— 不拿大模型 Key 去判地图 Key。）

用法：``%PY% examples\\map_smoke.py``

## 三段设计（顺序是有意的）

1. **购票链接预览** —— 纯函数，**既不联网也不需要任何 Key**。
   所以哪怕地图配额用尽、甚至完全断网，这一段也能跑，是答辩时的兜底演示。
   （它才是"用户点得到官方入口"这件事的直接证据。）
2. **无 Key 就直接跳过**（退出码 77，``_common.SKIP_EXIT``）。
3. **有 Key 才真打腾讯接口**：先坐标对（省一次地理编码）、再地名对（触发地理编码）、
   再步行模式，最后试一条住宿。

## 关于"配额不可用"的退出码

地图接口的错误码装在 JSON 的 ``status`` 里（HTTP 恒 200）。
``121``（**账户额度没分配给该 Key**，或当日用尽）/ ``113``（功能未授权）属于**环境状况**，
不是代码缺陷 —— 这时本脚本按"跳过"退出并在屏幕上把**按顺序分岔**的原因与修复步骤写清楚
（``[跳过]`` 而不是 ``[通过]``），免得"额度没分配"被当成"功能坏掉了"。
其余失败一律按失败退 1。

> 实测提醒：控制台点完「配额分配」/「一键分配」后**要等一会儿才生效**，
> 不是立刻就能用（实测等了几分钟，期间仍报 121）。
"""

from __future__ import annotations

import json
import math

from _common import SKIP_EXIT, fail, ok, step, title

from agent_harness.tools import _geo, build_default_registry
from agent_harness.tools.flight import BOOKING_NOTE as FLIGHT_NOTE
from agent_harness.tools.flight import BOOKING_URL as FLIGHT_URL
from agent_harness.tools.stay import ctrip_booking_url
from agent_harness.tools.train import train_booking_url

#: 这些错误码代表"环境问题"而不是"代码问题"：
#: 腾讯：``121`` 是额度类（该 Key 当日用尽 / 额度没分配给该 Key）；
#: ``110`` / ``112`` 是来源与 IP 白名单；``113`` 是「没勾 WebServiceAPI」
#: —— 都是外部配置，不是代码坏掉，所以统一记「跳过」而不是「失败」。
_ENV_STATUS = {110, 112, 113, 121}

#: 用来演示的两个成都坐标（宽窄巷子 -> 太古里），纬度在前。
SPOT_A = "30.669,104.063"
SPOT_B = "30.657,104.081"


def preview_booking_links() -> None:
    """第一段：三条官方入口的链接预览。**不联网、不需要 Key。**"""
    step("1) 购票/预订跳转链接预览（纯函数，不联网、不需要 Key）")

    train_url = train_booking_url("成都东", "ICW", "西安北", "EAY", "2026-10-22")
    print("  火车（12306 官方查询页，已预填出发/到达/日期）")
    print(f"    {train_url}")

    print("\n  机票（南航官网预订页，**故意不预填**：其查询参数无公开口径）")
    print(f"    {FLIGHT_URL}")

    print("\n  住宿（携程官方列表页，预填日期；城市不预填，理由见 find_stay 文档）")
    print(f"    {ctrip_booking_url('2026-10-22', '2026-10-24')}")

    print("\n  免责说明（C-5 / FR-38：界面上必须看得见）")
    print(f"    机票：{FLIGHT_NOTE[-46:]}")
    print("    三个工具都只给入口：不下单、不支付、不持有任何购票凭据。")


def main() -> int:
    title("冒烟：地图类工具（plan_route / find_stay）+ 购票跳转链接")

    registry = build_default_registry()
    print(f"已注册工具（{len(registry.names())}）: {registry.names()}")

    preview_booking_links()

    keys = _geo.available()
    if not any(keys.values()):
        print()
        print("-" * 68)
        print("[跳过] 没配腾讯地图 Key —— 路线与住宿两段无法联网验证。")
        print("       配置方法：项目根目录 .env 里填")
        print("                 TENCENT_MAP_KEY=<腾讯位置服务 Key>（产品勾 WebServiceAPI，")
        print("                                  白名单选「授权 IP」填 0.0.0.0/0）")
        print("                 TENCENT_MAP_JS_KEY=<底图 Key>（可留空，留空就复用上面那把）")
        print("       填好后再跑：python scripts\\probe_tmap_key.py 体检（用装好依赖的解释器）")
        print("       注意：这不是失败，是「本项被跳过」。")
        return SKIP_EXIT

    configured = "、".join(name for name, has in keys.items() if has)
    print(f"\n已配置的 Key：{configured}（当前唯一地图源）")

    # ---------- 2) 坐标对：省一次地理编码 ----------
    step("2) plan_route：坐标对（纬度,经度）—— 直接调路线接口，省一次配额")
    print(f"  {SPOT_A}  ->  {SPOT_B}")
    by_coords = json.loads(
        registry.execute(
            "plan_route", {"from_place": SPOT_A, "to_place": SPOT_B, "mode": "driving"}
        )
    )
    if "error" in by_coords:
        return _handle_error("plan_route（坐标对）", by_coords)

    print(f"  起点解析方式  : {by_coords['from']['resolved_by']}")
    print(f"  终点解析方式  : {by_coords['to']['resolved_by']}")
    print(f"  距离          : {by_coords['distance_meters']} 米（官方单位就是米）")
    print(f"  耗时          : {by_coords['duration_minutes']} 分钟")
    print(f"  数据来源      : {by_coords.get('source', '?')}")
    print(f"  换算示例      : {by_coords['distance_meters'] / 1000:.1f} 公里"
          f" / {by_coords['duration_minutes'] / 60:.1f} 小时（换算在模型侧做，工具不做）")

    # ---------- 3) 地名对：触发正地理编码 ----------
    step("3) plan_route：地名对 —— 内部先做一次地理编码，验证地名能落到坐标")
    by_name = json.loads(
        registry.execute(
            "plan_route", {"from_place": "成都 宽窄巷子", "to_place": SPOT_B}
        )
    )
    if "error" in by_name:
        return _handle_error("plan_route（地名对）", by_name)
    print(f"  「成都 宽窄巷子」解析为：{by_name['from']['name']}"
          f"（{by_name['from']['address']}）")
    print(f"  坐标：{by_name['from']['location']}  <- GCJ-02，前端可直接喂地图 SDK")
    print(f"  距离：{by_name['distance_meters']} 米 / {by_name['duration_minutes']} 分钟")
    if by_name["from"]["resolved_by"] != "geocoder":
        fail("地名没有走地理编码 —— 说明坐标识别把地名误判成了坐标")
        return 1

    # ---------- 4) 步行模式 ----------
    step("4) plan_route：步行模式（同一对点，数字应明显不同于驾车）")
    walking = json.loads(
        registry.execute(
            "plan_route", {"from_place": SPOT_A, "to_place": SPOT_B, "mode": "walking"}
        )
    )
    if "error" in walking:
        return _handle_error("plan_route（步行）", walking)
    print(f"  步行：{walking['distance_meters']} 米 / {walking['duration_minutes']} 分钟")
    if walking["duration_minutes"] <= by_coords["duration_minutes"]:
        fail("步行耗时不比驾车长 —— 模式参数可能没生效")
        return 1
    print("  （步行比驾车慢/短，符合预期 —— 说明 mode 真的传到了接口）")

    # ---------- 5) 住宿 ----------
    step("5) find_stay：住宿候选（只给位置/地址/片区，**没有房价**）")
    stay = json.loads(
        registry.execute(
            "find_stay",
            {"city": "成都", "area": "春熙路", "checkin": "2026-10-22", "max_results": 3},
        )
    )
    if "error" in stay:
        return _handle_error("find_stay", stay)

    print(f"  搜索范围：{stay['area_hint']}")
    for item in stay["stays"]:
        print(f"    {item['name']:<24} {item.get('district', ''):<6} {item['location']}")
    print(f"  免责：{stay['disclaimer']}")
    print(f"  预订入口：{stay['booking_url']}")

    # ---------- 6) 路线折线（FR-47） ----------
    step("6) 路线折线：腾讯 routes[0].polyline 解出来的点（地图上画的线是不是真路）")
    path_payload, path_error = _geo.route_path("driving", SPOT_A, SPOT_B)
    if path_error or path_payload is None:
        fail(f"取折线失败：{path_error}")
        return 1
    path_message, path_hint = _geo.check_status(path_payload)
    if path_message:
        return _handle_error("route_path", {"status": path_payload.get("status"),
                                            "error": path_message + " / " + path_hint})
    path_points = (path_payload.get("result") or {}).get("path") or []
    if len(path_points) < 2:
        fail("接口成功但折线为空 —— polyline 压缩串的解码假设不成立，回去看返回结构")
        return 1
    head = _rough_meters(path_points[0], *_latlng(SPOT_A))
    tail = _rough_meters(path_points[-1], *_latlng(SPOT_B))
    print(f"  折线点数：{len(path_points)}")
    print(f"  首点离起点 {head:.0f} m，末点离终点 {tail:.0f} m")
    # 腾讯这条线**不做抽稀**（前端一次画几百个点毫无压力）：
    # 这里只守一条上限，防的是"解码把差分累加错、点数翻倍"这类真 bug。
    if len(path_points) > 2000:
        fail(f"点数 {len(path_points)} 异常 —— 压缩串解码可能把差分累加错了")
        return 1
    if head > 800 or tail > 800:
        fail("首/末点离端点太远 —— 解码后的经纬度顺序可能读反了")
        return 1
    ok("折线首末点都对得上端点 —— 压缩串解码与坐标顺序都对")

    # ---------- 7) 关键：不出现价格 ----------
    if any("price" in k.lower() and k != "price_note" for k in _all_keys(stay)):
        fail("返回里出现了疑似价格字段 —— 地图 POI 拿不到房价，出现即造假（N-9）")
        return 1
    print("  （返回里没有任何价格字段：地图 POI 只回答「住哪一片」）")

    ok("地图类工具冒烟通过：路线距离/耗时、住宿候选、官方跳转链接均已验证")
    return 0


def _latlng(text: str) -> tuple[float, float]:
    """``"纬度,经度"`` -> ``(lat, lng)``（本文件里只有演示用的两个常量）。"""
    lat, lng = text.split(",")
    return float(lat), float(lng)


def _rough_meters(point: dict, lat: float, lng: float) -> float:
    """粗略距离（米）。1 度纬度约 111 km、成都一带 1 度经度约 96 km。

    只用来判"八百米内"这种粗口径，不需要 haversine —— 引入精确公式反而让人
    以为这里在做精度校验。
    """
    return math.hypot((point["lat"] - lat) * 111000.0, (point["lng"] - lng) * 96000.0)


def _all_keys(node: object) -> set[str]:
    keys: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            keys.add(str(key))
            keys |= _all_keys(value)
    elif isinstance(node, list):
        for item in node:
            keys |= _all_keys(item)
    return keys


def _handle_error(where: str, payload: dict) -> int:
    """统一处理失败：区分"环境问题"（跳过）与"真的坏了"（失败）。"""
    status = payload.get("status")
    print(f"\n  [错误] {where}: {payload['error']}")
    print(f"  提示：{payload.get('hint', '（无）')}")
    if payload.get("providers"):
        print(f"  尝试过的源：{' -> '.join(payload['providers'])}")
    if status in _ENV_STATUS:
        print()
        print("-" * 68)
        print(f"[跳过] 这不是失败，是**环境状况**（额度 / 授权）：status={status}。")
        print("       121    = 该 Key 当日用尽，**或**账户额度没分配给该 Key ——")
        print("                先去控制台「配额管理 -> 账户额度」看那一行的「已分配」是不是 0；")
        print("                不是 0 才是真用尽，次日 0 点自动重置（个人买不了腾讯配额）；")
        print("       110/112 = 白名单没放行（WebServiceAPI 选「授权 IP」并填 0.0.0.0/0）；")
        print("       113    = 这个 Key 没勾 WebServiceAPI（控制台 -> 启用产品）。")
        return SKIP_EXIT
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
