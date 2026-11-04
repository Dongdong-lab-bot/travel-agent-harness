"""阶段四冒烟：真实联网验证 5 个旅游工具。

**不需要 API Key**（不调用模型），**需要网络**。

运行::

    python examples/travel_smoke.py

走的是模型将来会走的同一条路径 —— ``registry.execute(name, arguments)``。

通过标准：
    1. ``get_weather`` 拿到非空预报，且带 Open-Meteo 署名；
    2. ``convert_currency`` 的结果落在**合理量级**内
       （这条同时是回归测试：一旦把 amount 传给 Frankfurter，
       20000 日元会被算成上千万，区间断言会立刻抓住）；
    3. ``estimate_budget`` 明细之和等于总额；
    4. ``plan_itinerary`` 排出与天数相同的条目；
    5. ``poi_info`` 能拿到候选来源；读不到正文（反爬）只警告不判失败。
"""

from __future__ import annotations

import json

from _common import BAR, fail, ok, step, title

from agent_harness.tools import build_default_registry


def main() -> int:
    title("阶段四冒烟：旅游工具箱（5 个工具，真实联网）")
    registry = build_default_registry()
    print(f"已注册工具 ({len(registry.names())}): {registry.names()}")

    problems: list[str] = []

    # ---------- 1) get_weather ----------
    step("1) get_weather(location='杭州', days=3)  -> Open-Meteo")
    weather = json.loads(registry.execute("get_weather", {"location": "杭州", "days": 3}))
    if "error" in weather:
        problems.append(f"get_weather: {weather['error']}")
        print(f"  失败：{weather['error']}")
    else:
        for row in weather["forecast"]:
            print(
                f"  {row['date']} {row['weekday']}  {row['weather']:<12}"
                f"{row['temp_min']}~{row['temp_max']}℃  降水 {row['precip_prob']}%"
            )
        print(f"  署名：{weather['attribution']}")
        if weather.get("advice"):
            print(f"  提示：{weather['advice']}")
        if not weather["forecast"]:
            problems.append("get_weather 返回了空预报")
        if "Open-Meteo" not in weather.get("attribution", ""):
            problems.append("get_weather 缺少 CC BY 4.0 署名")

    # ---------- 2) convert_currency ----------
    step("2) convert_currency(20000, 'JPY', 'CNY')  -> Frankfurter")
    money = json.loads(registry.execute("convert_currency", {"amount": 20000, "from_currency": "JPY", "to_currency": "CNY"}))
    if "error" in money:
        problems.append(f"convert_currency: {money['error']}")
        print(f"  失败：{money['error']}")
    else:
        print(f"  1 {money['from']} = {money['rate']} {money['to']}  （数据日期 {money['rate_date']}）")
        print(f"  20000 {money['from']} = {money['result']} {money['to']}")
        # 2 万日元应在千元人民币量级。若把 amount 传给了接口，这里会是上千万。
        if not (100 < money["result"] < 10000):
            problems.append(f"convert_currency 结果量级异常：{money['result']}（疑似把 amount 传给了接口）")

    # ---------- 3) estimate_budget ----------
    step("3) estimate_budget('杭州', 3, 3, 'economy')  -> 本地规则")
    budget = json.loads(
        registry.execute("estimate_budget", {"destination": "杭州", "days": 3, "travelers": 3, "level": "economy"})
    )
    if "error" in budget:
        problems.append(f"estimate_budget: {budget['error']}")
        print(f"  失败：{budget['error']}")
    else:
        for name, value in budget["breakdown"].items():
            print(f"  {name:<20} {value:>8}")
        print(f"  {'合计':<20} {budget['total']:>8}   （人均 {budget['per_person']}）")
        if sum(budget["breakdown"].values()) != budget["total"]:
            problems.append("estimate_budget 明细之和与总额不一致")

    # ---------- 4) plan_itinerary ----------
    step("4) plan_itinerary('杭州', 3, pace='relaxed', must_see=[...])  -> 本地编排")
    plan = json.loads(
        registry.execute(
            "plan_itinerary",
            {
                "destination": "杭州",
                "days": 3,
                "interests": ["自然", "人文"],
                "pace": "relaxed",
                "must_see": ["灵隐寺", "西湖", "宋城"],
            },
        )
    )
    if "error" in plan:
        problems.append(f"plan_itinerary: {plan['error']}")
        print(f"  失败：{plan['error']}")
    else:
        for day in plan["itinerary"]:
            slots = " / ".join(f"{k}:{'、'.join(v)}" for k, v in day["slots"].items())
            print(f"  第 {day['day']} 天（{day['theme']}）  {slots}")
        if len(plan["itinerary"]) != 3:
            problems.append("plan_itinerary 产出的天数与请求不符")

    # ---------- 5) poi_info（组合 search + fetch） ----------
    step("5) poi_info(name='灵隐寺', city='杭州')  -> search + fetch")
    poi = json.loads(registry.execute("poi_info", {"name": "灵隐寺", "city": "杭州"}))
    if "error" in poi:
        problems.append(f"poi_info: {poi['error']}")
        print(f"  失败：{poi['error']}")
    else:
        print(f"  候选来源 {len(poi['sources'])} 条，可读页面 {len(poi['pages'])} 个")
        for item in poi["sources"][:4]:
            print(f"    - {item['title'][:46]}")
        for page in poi["pages"]:
            print(f"  [{page['title'][:30]}] 抽出 {len(page['facts'])} 条要点：")
            for fact in page["facts"][:5]:
                print(f"      * {fact[:90]}")
        if not poi["sources"]:
            problems.append("poi_info 没有拿到任何候选来源")
        if not poi["pages"]:
            print(
                "  警告：候选页面都读不到正文（反爬/需登录）。这是外部站点的行为，"
                "工具已如实报错而不绕过，不计为失败。"
            )

    # ---------- 6) 错误路径 ----------
    step("6) 错误路径（确认失败也只返回错误 JSON、不抛异常）")
    bad_location = json.loads(registry.execute("get_weather", {"location": "zzz不存在的地方"}))
    bad_currency = json.loads(registry.execute("convert_currency", {"amount": 100, "from_currency": "CNY", "to_currency": "TWD"}))
    print(f"  未知地点   -> {bad_location['error']}")
    print(f"  未收录币种 -> {bad_currency['error']}")
    if "error" not in bad_location or "error" not in bad_currency:
        problems.append("错误路径没有返回错误 JSON")

    # ---------- 汇总 ----------
    print(f"\n{BAR}")
    if problems:
        fail("阶段四冒烟失败：")
        for item in problems:
            print(f"    - {item}")
        return 1

    ok("阶段四冒烟通过：天气 / 汇率 / 预算 / 行程 / 景点资料 五个工具均可用")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
