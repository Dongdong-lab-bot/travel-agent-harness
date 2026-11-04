"""联网冒烟 W6：``flight_deals`` 查航司官网（南航）真实特价机票。

**不需要 API Key**，但**需要外网**（要连 ``b2c.csair.cn``）。

这个脚本要证明两件事 —— 第二件比第一件重要：

1. 能从**航司官方渠道**拿到真实机票价格（不是搜出来的二手信息）；
2. **拿不到时不说错话**。这个接口只覆盖航司放进促销位的航线，
   查不到某条航线**不等于没有航班**。返回值里必须把这条边界讲清楚，
   否则模型会理直气壮地告诉用户"那天没有飞机"。

OTA（携程/去哪儿）的机票接口在本机全部走不通（403 / whaleguard），
所以走航司官网是**唯一可行**的官方渠道 —— 详见 ``docs/数据来源策略.md``。
"""

from __future__ import annotations

import json

from _common import BAR, fail, ok, step, title

from agent_harness.tools import build_default_registry
from agent_harness.tools.flight import clear_cache


def main() -> int:
    title("联网冒烟 W6：flight_deals 查航司官网真实特价机票")

    registry = build_default_registry()
    print(f"已注册工具（{len(registry.names())}）: {registry.names()}")

    clear_cache()

    # ---------- 1) 全量：看这个数据源有多全 ----------
    step("1) 不筛选：看航司官网当前在售的促销航线规模")
    everything = json.loads(registry.execute("flight_deals", {"max_results": 5}))
    if "error" in everything:
        fail(f"取数失败：{everything['error']}")
        print(f"  提示：{everything.get('hint', '')}")
        return 1

    coverage = everything["coverage"]
    print(f"  承运人        : {everything['airline']}")
    print(f"  数据来源      : {everything['source']}")
    print(f"  出发城市数    : {coverage['departure_cities']}")
    print(f"  航线日期条目  : {coverage['routes_in_feed']}")
    print(f"  日期范围      : {coverage['date_range'][0]} ~ {coverage['date_range'][1]}")
    print(f"\n{BAR}\n最便宜的几条航线\n{BAR}")
    for deal in everything["deals"]:
        print(f"  {deal['date']}  {deal['from_city']} -> {deal['to_city']:<10} "
              f"{deal['currency']} {deal['price']}")

    if everything["count"] == 0:
        fail("航司官网返回了 0 条促销航线，接口可能改版了")
        return 1

    # ---------- 2) 定向筛选 ----------
    step("2) 筛北京 -> 上海（验证中文字段与城市归一）")
    beijing = json.loads(registry.execute("flight_deals", {"from_city": "北京", "max_results": 10}))
    if "error" in beijing:
        fail(f"筛选失败：{beijing['error']}")
        return 1
    print(f"  北京出发的促销航线: {beijing['count']} 条")
    for deal in beijing["deals"][:8]:
        print(f"    {deal['date']}  {deal['from_city']} -> {deal['to_city']:<10} "
              f"{deal['currency']} {deal['price']}")
    if beijing["count"] and not all(d["from_city"].startswith("北京") for d in beijing["deals"]):
        fail("筛选没生效：结果里出现了非北京出发的航线")
        return 1

    # ---------- 3) 关键：查不到时的措辞 ----------
    step("3) 查一条几乎不可能在促销列表里的航线，确认不会说成'没有航班'")
    missing = json.loads(registry.execute("flight_deals", {"from_city": "拉萨", "to_city": "三亚"}))
    if "error" in missing:
        fail(f"不该是错误，应该是 count=0 的正常结果：{missing['error']}")
        return 1
    print(f"  count          : {missing['count']}")
    print(f"  提示原话      : {missing['note'][:150]}...")
    print(f"  可选的出发城市: {missing['available_from_sample']}")
    if missing["count"] != 0:
        print("  （这条航线竟然在促销列表里，措辞检查跳过）")
    else:
        if "does NOT mean there is no flight" not in missing["note"]:
            fail("note 没有明确'查不到 != 没有航班'，模型可能会说错话")
            return 1
        if "search" not in missing["note"]:
            fail("note 没有给模型的下一步（改用 search）")
            return 1

    # ---------- 4) 结论 ----------
    step("4) 结论")
    print("  这个工具给的是**航司官方报价**，但只覆盖促销航线，且每条航线一个日期。")
    print("  模型必须在查不到时说'促销列表里没有'，再改用 search 查航班时刻。")

    ok(
        f"W6 通过：从航司官网取到 {coverage['departure_cities']} 个出发城市 / "
        f"{coverage['routes_in_feed']} 条促销航线，且查不到时的措辞正确"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
