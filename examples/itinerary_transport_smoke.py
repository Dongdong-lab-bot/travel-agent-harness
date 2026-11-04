"""离线冒烟：**真实交通时刻如何约束行程**（不需要 Key、不需要网络）。

运行::

    python examples/itinerary_transport_smoke.py

为什么要有这个脚本：

``real_travel_agent.py`` 已经证明了端到端能跑通，但它**需要 Key + 网络**。
而这一能力真正的"卖点"是**排布规则本身**（几点落地就少排几段），
那部分是纯本地的、可复现的、不需要任何外部依赖 —— 所以单独做一个脚本，
在现场网络不通或没配 Key 的预案下照样能演示（对应 `docs/演示脚本.md` 的预案 A/B）。

脚本做的是**同一批景点、两次排布**的对比：

    第一次：不知道交通（改前的行为）
    第二次：知道 11:30 抵达 / 14:00 出发（改后的行为）

对比本身就是结论 —— 改前"下午 3 点才落地，它照样给你排一天景点"。
"""

from __future__ import annotations

import json

from _common import BAR, THIN, fail, ok, step, title

from agent_harness.tools import build_default_registry

DESTINATION = "上海"
DAYS = 3
SPOTS = ["外滩", "豫园", "南京路", "武康路", "西岸", "朱家角", "田子坊"]
INTERESTS = ["城市", "人文"]

#: 真实到站 / 发车时刻（在真实场景里由 search_train / flight_deals 提供）。
#: 这里写死只是为了离线可复现 —— 对应 G1 的 11:24 到、G8 的 08:00 发。
ARRIVE_TIME = "11:30"
DEPART_TIME = "14:00"


def _plan(registry, **extra) -> dict:
    args = {
        "destination": DESTINATION,
        "days": DAYS,
        "must_see": SPOTS,
        "interests": INTERESTS,
    }
    args.update(extra)
    return json.loads(registry.execute("plan_itinerary", args))


def _show(plan: dict, label: str) -> None:
    step(f"{label}")
    print(f"  {'日期':<6}{'上午':<18}{'下午':<24}{'晚上':<18}")
    print(f"  {THIN[:64]}")
    for day in plan["itinerary"]:
        slots = day["slots"]
        cells = []
        for key in ("morning", "afternoon", "evening"):
            value = slots.get(key) or []
            cells.append("（撤）" if not value else "、".join(value))
        print(f"  D{day['day']:<5}{cells[0]:<18}{cells[1]:<24}{cells[2]:<18}")
        for seg, reason in (day.get("cuts") or {}).items():
            print(f"        └─ {reason}")
    print(f"\n  未排进的地点: {plan['unplaced'] or '（无）'}")
    print(f"  是否含 transport 字段: {'transport' in plan}")


def main() -> int:
    title("离线冒烟：真实交通时刻约束行程")
    registry = build_default_registry()
    print(f"目的地 {DESTINATION} / {DAYS} 天 / 候选地点 {len(SPOTS)} 个")
    print(f"真实时刻（真实场景来自 search_train）: 抵达 {ARRIVE_TIME}、发车 {DEPART_TIME}")

    # ---------- 1) 不知道交通：改前的行为 ----------
    before = _plan(registry)
    _show(before, "1) 不知道交通（改前行为）—— 每天都排满三段时间")

    all_filled = all(
        all(day["slots"][key] for key in ("morning", "afternoon", "evening"))
        for day in before["itinerary"]
    )
    if not all_filled:
        fail("不传交通参数时，本应每天三段都有内容")
        return 1
    if "transport" in before or "cuts" in before["itinerary"][0]:
        fail("不传交通参数时，返回里不该出现 transport / cuts（向后兼容被破坏）")
        return 1
    print("\n  [OK] 三天三段全排满，且返回里没有 transport / cuts（向后兼容）")

    # ---------- 2) 知道交通：改后的行为 ----------
    after = _plan(registry, arrive_time=ARRIVE_TIME, depart_time=DEPART_TIME)
    _show(after, "2) 知道 11:30 抵达 / 14:00 出发（改后行为）—— 首尾自动收缩")

    first, last = after["itinerary"][0], after["itinerary"][-1]

    problems: list[str] = []
    if first["slots"]["morning"]:
        problems.append("首日上午本应被撤掉（11:30 才落地），却仍排了内容")
    if "morning" not in (first.get("cuts") or {}):
        problems.append("首日撤掉上午，却没有在 cuts 里写明原因")
    if last["slots"]["afternoon"] or last["slots"]["evening"]:
        problems.append("末日午后本应被撤掉（14:00 发车），却仍排了内容")
    if set(last.get("cuts") or {}) != {"afternoon", "evening"}:
        problems.append("末日应撤掉下午与晚上两段")
    # 中间那天不该被误伤
    if "cuts" in after["itinerary"][1]:
        problems.append("中间那天不该受交通约束影响")
    if not after.get("transport"):
        problems.append("传了交通参数，返回里却没有 transport 记录")
    else:
        if after["transport"]["arrive_time"] != ARRIVE_TIME:
            problems.append("transport.arrive_time 与传入值不一致")
        if after["transport"]["depart_time"] != DEPART_TIME:
            problems.append("transport.depart_time 与传入值不一致")

    # 最重要的一条：撤时段**不等于丢地点**
    placed = [
        name
        for day in after["itinerary"]
        for slot in day["slots"].values()
        for name in slot
        if name in SPOTS
    ]
    if sorted(placed + after["unplaced"]) != sorted(SPOTS):
        problems.append("撤掉时段之后有地点凭空消失（应当进 unplaced 交回给模型）")
    if len(placed) != len(set(placed)):
        problems.append("同一个地点被排了两次")

    if problems:
        fail("交通约束行为不符合预期：")
        for item in problems:
            print(f"    - {item}")
        return 1

    print("\n  [OK] 首日撤掉上午、末日撤掉下午+晚上，且都写明了原因")
    print("  [OK] 中间那天不受影响")
    print("  [OK] 撤时段没有丢地点：排下的 + unplaced = 全部候选")

    # ---------- 3) 错误路径：非法时刻要转成错误 JSON ----------
    step("3) 错误路径（非法时刻不抛异常，返回结构化错误）")
    for bad in ("25:00", "下午三点", "1130"):
        payload = json.loads(
            registry.execute(
                "plan_itinerary",
                {"destination": DESTINATION, "days": DAYS, "arrive_time": bad},
            )
        )
        if "error" not in payload:
            fail(f"非法时刻 {bad!r} 本应返回错误 JSON")
            return 1
        print(f"  {bad!r:<12} -> {payload['error']}")

    print(f"\n{BAR}")
    ok(
        f"离线冒烟通过：{len(SPOTS)} 个地点在 11:30 抵达 / 14:00 出发的约束下重新排布，"
        f"首尾共撤掉 3 段且无地点丢失"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
