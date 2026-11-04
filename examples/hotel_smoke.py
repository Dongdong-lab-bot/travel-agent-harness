"""住宿报价的冒烟脚本：``search_hotels``（真实 POI 身份 + 模拟报价）。

对应 FR-40 ~ FR-45。

## 三段设计（顺序是有意的）

1. **价格引擎演示** —— 纯计算，**既不联网也不需要任何 Key**。
   它把"这个价是怎么算出来的"当场摊开：基准价 x 酒店系数 x 房型系数 x 季节 x 周末。
   哪怕断网、哪怕百度额度用尽，这一段都能跑，是答辩时的兜底演示。
   （它同时是"演示数据"这件事的直接证据 —— 看得懂怎么来的，就不会把它当真价。）
2. **没配地图 Key 就跳过**（退出码 77，``_common.SKIP_EXIT``）。
3. **有 Key 才真打百度 POI**：拿真实店名/地址/坐标，再套上模拟报价，
   最后打印 ``real_fields`` 与 ``mock_fields`` —— 让"哪一半是真的"一眼可见。

## 关于退出码

``113``（功能未授权）/ ``121``（额度没分配给该 Key，或当日用尽）属于**环境状况**，
不是代码缺陷 —— 这时按"跳过"退出（77）并给出排查顺序，免得"配额没分配"被当成"功能坏了"。
其余失败一律按失败退 1。
"""

from __future__ import annotations

import json

from _common import SKIP_EXIT, fail, ok, step, title

from agent_harness import mock_hotel
from agent_harness.tools import _geo, build_default_registry
from agent_harness.tools.hotel import search_hotels

#: 这些错误码代表"环境问题"而不是"代码问题"：额度 / 授权。
#: 百度：4 / 301 / 302 额度类；210 IP 白名单、220 Referer —— 都是外部配置。
_ENV_STATUS = {4, 210, 220, 240, 301, 302}

CHECKIN = "2026-11-20"
CHECKOUT = "2026-11-23"

#: 演示用的酒店（**真实名字留到第 3 段**；这里用一份静态 POI 形状的数据，
#: 只为演示"给任何一家店都能算出报价"，不涉及任何联网）。
_DEMO_POIS = (
    {"name": "示例·湖滨智选假日", "address": "杭州市上城区延安路 1 号", "district": "上城区",
     "location": {"lat": 30.2530, "lng": 120.1660}},
    {"name": "示例·西湖畔精品酒店", "address": "杭州市西湖区北山街 2 号", "district": "西湖区",
     "location": {"lat": 30.2470, "lng": 120.1420}},
    {"name": "示例·钱江新城商务酒店", "address": "杭州市上城区富春路 3 号", "district": "上城区",
     "location": {"lat": 30.2410, "lng": 120.2100}},
)


def _pick_available(checkin: str):
    """挑一家当天**有房**的示例店（房量是 0~5 的确定性伪随机，可能全满）。"""
    for poi in _DEMO_POIS:
        if mock_hotel.rooms_left("杭州", poi["name"], checkin) > 0:
            return poi
    return None


def demo_price_engine() -> None:
    """第一段：把报价公式当场摊开。**不联网、不需要 Key。**"""
    step("1) 报价公式演示（纯计算，不联网、不需要 Key）")

    nights = mock_hotel.nights_between(CHECKIN, CHECKOUT)
    season, season_label = mock_hotel.season_factor(CHECKIN)
    weekend = mock_hotel.weekend_factor(CHECKIN)
    print(f"  入住 {CHECKIN} -> 离店 {CHECKOUT}，共 {nights} 晚")
    print(f"  季节系数 {season}（{season_label}）、周末系数 {weekend}")
    print(f"  城市基准价 480 元/晚（杭州，与 estimate_budget 共用同一张表）")

    poi = _pick_available(CHECKIN)
    if poi is None:
        print("  注意：示例店当天全部满房（房量是确定性伪随机），换一家或换日期即可。")
        return

    factor, star = mock_hotel.hotel_factor("杭州", poi["name"])
    quote = mock_hotel.quote_hotel(
        poi,
        anchor_per_night=480,
        checkin=CHECKIN,
        checkout=CHECKOUT,
        room_count=1,
        city="杭州",
    )
    if quote is None:
        print("  注意：这家店当天满房，跳过。")
        return

    print()
    print(f"  酒店：{quote['name']}")
    print(f"    酒店系数 {factor}（由 md5(城市|店名) 推出）、估算星级 {star} 星")
    print(f"    {480} x {factor} x {season} x {weekend} = "
          f"{480 * factor * season * weekend:.1f} 元/晚（基准房型）")
    print()
    print("  三档房型（价格已取整到 10 元）：")
    for room in quote["rooms"]:
        flags = []
        if room["breakfast"]:
            flags.append("含早")
        if room["rooms_left"] <= 2:
            flags.append(f"仅剩 {room['rooms_left']} 间")
        suffix = f"（{'、'.join(flags)}）" if flags else ""
        print(f"    {room['room_type']:<8} {room['beds']:<18} "
              f"￥{room['price_per_night']}{suffix}")

    print()
    print(f"  最低房价 ￥{quote['nightly_from']} x 1 间 x {nights} 晚 "
          f"= 总价估算 ￥{quote['total_estimate']}")
    print("  取整、系数、季节、周末全部可在 rate_basis 里复核 —— "
          "**看得懂怎么来的，就不会把它当真价**。")


def show_labels(payload: dict) -> None:
    """把"哪一半是真的"打印出来。这是本工具最该被看见的东西。"""
    print()
    print("  真实部分（百度 POI）：")
    print(f"    {', '.join(payload.get('real_fields') or [])}")
    print("  模拟部分（本机规则算的演示数据）：")
    print(f"    {', '.join(payload.get('mock_fields') or [])}")


def run_real() -> int:
    step("3) 真实 POI + 模拟报价（联网，需要 BAIDU_MAP_AK）")
    print(f"  查询：杭州 西湖 {CHECKIN} -> {CHECKOUT}，最多 3 家")
    raw = search_hotels(
        city="杭州",
        checkin=CHECKIN,
        checkout=CHECKOUT,
        area="西湖",
        limit=3,
    )
    payload = json.loads(raw)

    if "error" in payload:
        status = payload.get("status")
        print(f"\n  [错误] search_hotels: {payload['error']}")
        print(f"  提示：{payload.get('hint', '（无）')}")
        try:
            status_int = int(str(status))
        except (TypeError, ValueError):
            status_int = None
        if status_int in _ENV_STATUS:
            print()
            print("-" * 68)
            print(f"[跳过] 这不是失败，是**环境状况**：status={status}。")
            print("       百度：302/4 额度用完（次日重置或买配额）/ 210 IP 白名单 / 240 没勾服务。")
            print("       高德：10003 当日额度（次日 0 点解封）/ 10009 Key 平台选错。")
            print("       两家都不可用就等重置，或改配置后重跑。")
            return SKIP_EXIT
        print(f"\n[失败] 详情见上。")
        return 1

    if payload["count"] == 0:
        print(f"\n  没有符合条件的房源。提示：{payload.get('hint')}")
        print(f"  另有满房 {payload.get('skipped_sold_out', 0)} 家、"
              f"被条件筛掉 {payload.get('skipped_filtered', 0)} 家。")
        show_labels(payload)
        ok("候选为空但没有报错 —— '真的没有' 与 '坏了' 是两件事")
        return 0

    print(f"\n  命中 {payload['count']} 家（按每晚价升序）：")
    for hotel in payload["hotels"]:
        print(f"    {hotel['name']}（{hotel['star']} 星，估算）")
        print(f"      地址：{hotel.get('address', '（POI 未提供）')}")
        print(f"      坐标：{hotel.get('location', '（无）')}")
        print(f"      最低 ￥{hotel['nightly_from']}/晚，"
              f"{payload['nights']} 晚合计约 ￥{hotel['total_estimate']}")
        print(f"      房型：{len(hotel['rooms'])} 档；"
              f"跳转：{hotel['booking_url']}")

    show_labels(payload)
    print()
    print(f"  报价说明：{payload['price_note'][:60]}...")
    print(f"  免责声明：{payload['disclaimer'][:40]}...")

    keys = {key.lower() for key in _all_keys(payload)}
    forbidden = {"order_id", "payment_url", "pay_status", "hold_until", "deposit"}
    if keys & forbidden:
        fail(f"返回里出现了支付/订单字段：{sorted(keys & forbidden)}")
        return 1
    ok("返回里没有任何支付/订单字段（C-7）")
    ok(f"真实店名 + 模拟报价，{len(payload['hotels'])} 家全部可跳转官方页面")
    return 0


def _all_keys(node) -> set[str]:
    keys: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            keys.add(str(key))
            keys |= _all_keys(value)
    elif isinstance(node, list):
        for item in node:
            keys |= _all_keys(item)
    return keys


def main() -> int:
    title("冒烟：住宿报价（search_hotels：真实 POI + 模拟报价）")

    registry = build_default_registry()
    print(f"已注册工具（{len(registry.names())}）: {registry.names()}")

    demo_price_engine()

    if not _geo.has_any_key():
        print()
        print("-" * 68)
        print("[跳过] 腾讯与高德都没配 Key —— 第 3 段（真实 POI）无法联网验证。")
        print("       配置方法：.env 里填 BAIDU_MAP_AK=<百度服务端 AK>（两把可只填这一把）")
        print("       填好后再跑：python scripts\\probe_map_keys.py 体检（用装好依赖的解释器）")
        print("       第 1 段已经跑过，说明报价逻辑本身不依赖网络。")
        return SKIP_EXIT

    return run_real()


if __name__ == "__main__":
    raise SystemExit(main())
