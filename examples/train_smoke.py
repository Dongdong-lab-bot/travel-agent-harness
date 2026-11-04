"""联网冒烟 W5：``search_train`` 查 12306 真实余票与票价。

**不需要 API Key**，但**需要外网**（要连 ``kyfw.12306.cn``）。

这个脚本要证明的不是"能连上"，而是三件具体的事：

    1. 站名字典能下下来，中文站名（"北京"）能解析成电码（``BJP``）；
    2. 同一条线路既拿得到**余票**，也拿得到**真实票价**；
    3. 日期超出售票期时**本地就拦下**，不发无谓的请求 ——
       这既省时间，也少一次被 12306 限流的机会。

票价那一项是本脚本的重点：过去预算只能靠本地单价表粗估，
现在能给出 12306 当场报价的数字。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from _common import BAR, fail, ok, step, title

from agent_harness.tools import build_default_registry
from agent_harness.tools.train import MAX_ADVANCE_DAYS, clear_station_cache


def main() -> int:
    title("联网冒烟 W5：search_train 查 12306 余票与票价")

    registry = build_default_registry()
    print(f"已注册工具（{len(registry.names())}）: {registry.names()}")

    clear_station_cache()
    today = datetime.now().date()
    tomorrow = (today + timedelta(days=1)).isoformat()
    too_far = (today + timedelta(days=MAX_ADVANCE_DAYS + 3)).isoformat()

    # ---------- 1) 余票 + 真实票价 ----------
    step(f"1) 北京 -> 上海  {tomorrow}（明天），带票价")
    result = json.loads(
        registry.execute(
            "search_train",
            {
                "from_station": "北京",
                "to_station": "上海",
                "date": tomorrow,
                "max_results": 5,
                "with_price": True,
            },
        )
    )
    if "error" in result:
        fail(f"查询失败：{result['error']}")
        print(f"  提示：{result.get('hint', '')}")
        return 1

    print(f"  线路      : {result['from']} -> {result['to']}   {result['date']}")
    print(f"  车次数    : {result['count']}")
    print(f"  取到票价  : {result.get('prices_fetched', 0)} 趟")
    print(f"\n{BAR}\n车次明细\n{BAR}")
    for item in result["trains"]:
        seats = " ".join(f"{k}={v}" for k, v in item["seats"].items())
        print(f"  {item['train_no']:<6} {item['depart_time']} -> {item['arrive_time']}  "
              f"历时 {item['duration']}")
        print(f"         席别: {seats}")
        if item.get("prices"):
            prices = "  ".join(f"{k} {v}" for k, v in item["prices"].items())
            print(f"         票价: {prices}")

    if result["count"] == 0:
        fail("北京->上海 是最繁忙的线路之一，不应该一辆车都没有")
        return 1
    if not any(item["seats"] for item in result["trains"]):
        fail("所有车次的席别都是空的，余票下标可能错位了")
        return 1

    priced = [item for item in result["trains"] if item.get("prices")]
    if not priced:
        fail("没有取到任何票价 —— 检查 queryTicketPrice 的 train_date 是否用了带横线的格式")
        return 1

    sample = priced[0]
    print(f"\n  票价样本：{sample['train_no']} -> {sample['prices']}")

    # ---------- 2) 出发时间过滤 ----------
    step("2) 只要 07:00 以后发车的（验证 earliest_depart）")
    filtered = json.loads(
        registry.execute(
            "search_train",
            {
                "from_station": "北京",
                "to_station": "上海",
                "date": tomorrow,
                "max_results": 3,
                "earliest_depart": "07:00",
            },
        )
    )
    if "error" in filtered:
        fail(f"过滤查询失败：{filtered['error']}")
        return 1
    print(f"  车次数    : {filtered['count']}")
    print(f"  被过滤掉  : {filtered.get('filtered_out_by_depart_time', 0)} 趟")
    for item in filtered["trains"]:
        print(f"    {item['train_no']:<6} {item['depart_time']}")
    if any(item["depart_time"] < "07:00" for item in filtered["trains"]):
        fail("过滤没生效：结果里仍有早于 07:00 的车次")
        return 1

    # ---------- 3) 错误路径 ----------
    step("3) 错误路径（确认失败也不抛异常、且提示可行动）")

    beyond = json.loads(
        registry.execute(
            "search_train",
            {"from_station": "北京", "to_station": "上海", "date": too_far},
        )
    )
    print(f"  超预售期({too_far}) -> {beyond.get('error')}")
    print(f"     提示 -> {beyond.get('hint', '')[:110]}...")
    if "booking window" not in str(beyond.get("error", "")):
        fail("超出售票期没有被本地拦下")
        return 1

    unknown = json.loads(
        registry.execute(
            "search_train",
            {"from_station": "霍格沃茨", "to_station": "上海", "date": tomorrow},
        )
    )
    print(f"  未知车站          -> {unknown.get('error')}")
    if "error" not in unknown:
        fail("未知车站应该返回结构化错误")
        return 1

    past = json.loads(
        registry.execute(
            "search_train",
            {"from_station": "北京", "to_station": "上海", "date": "2020-01-01"},
        )
    )
    print(f"  过去日期          -> {past.get('error')}")
    if "past" not in str(past.get("error", "")):
        fail("过去日期应该被拒绝")
        return 1

    ok(
        f"W5 通过：{result['from']}->{result['to']} 共 {result['count']} 趟车，"
        f"{len(priced)} 趟取到真实票价（样本 {sample['train_no']}）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
