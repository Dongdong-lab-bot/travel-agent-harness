"""真实端到端：**真实模型** + **真实联网工具** 回答一个旅游问题。

这是阶段三的"毕业考"：前面 ``web_smoke.py`` 只证明两个工具单独能用，
这里要证明的是 —— 模型会**自己**决定搜什么、点开哪个网页、要不要再搜一轮。

需要 API Key + 网络。运行::

    python examples/real_travel_agent.py
    python examples/real_travel_agent.py "帮我看看五月去成都玩四天怎么安排"

通过标准：
    1. 模型至少调用过一次**检索类**工具（证明它知道"不知道就去查"）；
    2. 一次 ``run()`` 中工具调用 >= 2 次（证明它在**自己推进任务**，即 M7）；
    3. 最终答案不是强制收尾产生的（模型自己决定什么时候收工）。

关于第 1 条：阶段三时"检索类"只有 ``search`` / ``fetch``，所以断言写的是"必须调用 search"。
阶段四加了 ``poi_info``（内部就是 search + fetch），模型很自然地改成直接调它 ——
这是**工具演进的结果，不是能力退化**，因此这里把判定放宽为
"search / fetch / poi_info 任意之一"。
"""

from __future__ import annotations

import json
import sys

from _common import BAR, THIN, fail, ok, step, title

from agent_harness import AgentHarness, Config, ConfigError, LLMClient
from agent_harness.tools import build_default_registry

#: 能拿到"外部资料"的工具。只认 ``search`` 会误判 —— 见上方说明。
#: 交通类工具（``search_train`` / ``flight_deals``）同样是联网取真实数据，
#: 也必须算进来：问"有哪些高铁、多少钱"时模型只调 ``search_train`` 就是**对的**，
#: 不该因为没调 ``search`` 就被判失败。
RETRIEVAL_TOOLS = frozenset(
    {"search", "fetch", "poi_info", "search_train", "flight_deals"}
)

DEFAULT_QUESTION = (
    "我爸妈七十多岁，打算十月去杭州玩三天，喜欢安静、不想走太多路。"
    "帮我看看该去哪些地方，大概要花多少钱。"
)


def _pretty_arguments(raw: str) -> str:
    """把 arguments 从 JSON 字符串变成人看得懂的紧凑形式。"""
    try:
        return json.dumps(json.loads(raw), ensure_ascii=False)
    except (json.JSONDecodeError, TypeError):
        return raw or "{}"


def _summarize(raw: str, limit: int = 160) -> str:
    text = " ".join((raw or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def main() -> int:
    title("真实端到端：模型 + 真实联网工具")

    try:
        config = Config.from_env()
    except ConfigError as exc:
        print(exc)
        return 2

    registry = build_default_registry()
    question = next((a for a in sys.argv[1:] if not a.startswith("-")), DEFAULT_QUESTION)

    print(f"模型  : {config.model}")
    print(f"工具  : {registry.names()}")
    print(f"上限  : max_steps={config.max_steps}  max_repeats={config.max_repeats}")
    print(f"\n{BAR}\n用户提问：\n{question}\n{BAR}")

    harness = AgentHarness(LLMClient(config), registry, config)
    answer = harness.run(question)

    # ---------- 轨迹：模型做了哪些工具调用 ----------
    step("模型自发做出的工具调用")
    calls: list[tuple[str, str]] = []
    for message in harness.messages:
        if message.role == "assistant" and message.tool_calls:
            for call in message.tool_calls:
                calls.append((call.name, call.arguments))
                print(f"  {len(calls):>2}. {call.name}")
                print(f"      {_pretty_arguments(call.arguments)}")

    if not calls:
        fail("模型一次工具都没调用 —— 它直接凭记忆回答了（这类问题不该靠记忆）")
        return 1

    # ---------- 轨迹：每次工具执行的结果 ----------
    step("每次工具执行的结果")
    tool_events = [e for e in harness.events if e.type == "tool_result"]
    for event in tool_events:
        payload = event.payload
        flag = "错误" if payload.get("is_error") else "正常"
        print(
            f"  step {event.step}  {payload['name']:<10} {payload['elapsed_ms']:>6} ms  "
            f"[{flag}]"
        )
        print(f"      {_summarize(payload.get('content', ''))}")

    step("逐步事件流")
    for event in harness.events:
        detail = ""
        if event.type == "llm_response":
            detail = f"   tool_calls={event.payload['n_tool_calls']}"
        elif event.type == "tool_result":
            detail = f"   {event.payload['name']}"
        print(f"  step {event.step}  {event.type}{detail}")

    # ---------- 最终答案 ----------
    # 先打印答案再断言：答案是这个脚本最有价值的产出，
    # 不该因为某条断言没过就看不到它（调试时尤其重要）。
    print(f"\n{BAR}\n最终答案\n{BAR}")
    print(answer)

    # ---------- 断言 ----------
    step("断言")
    names = [name for name, _ in calls]
    final_events = [e for e in harness.events if e.type == "final_answer"]
    forced = final_events[-1].payload["forced"] if final_events else True
    is_default_scenario = question == DEFAULT_QUESTION

    print(f"  工具调用总数 : {len(calls)}")
    print(f"  调用链       : {' -> '.join(names)}")
    print(f"  检索类工具   : {sorted(RETRIEVAL_TOOLS & set(names)) or '无'}")
    print(f"  是否强制收尾 : {forced}")

    problems: list[str] = []
    if not (RETRIEVAL_TOOLS & set(names)):
        problems.append(
            "没有调用过任何检索类工具（search / fetch / poi_info / search_train / flight_deals）"
        )
    # "至少两次调用"是 **M7（多工具协作）** 的验收口径，只有默认的综合场景才要求。
    # 换成单点问题（"查 10-20 北京到上海的高铁"）时，1 次 search_train 就拿到全部
    # 所需数据、直接收尾，那是**正确行为**，不该判失败。
    if is_default_scenario and len(calls) < 2:
        problems.append(f"工具调用只有 {len(calls)} 次，未达到连续两次（M7）")
    if forced:
        problems.append("最终答案是强制收尾产生的，不是模型自己收的")

    if problems:
        fail("；".join(problems))
        return 1

    if not is_default_scenario:
        detail = "（自定义问题：M7 的多次调用口径不适用）"
    else:
        detail = ""
    ok(
        f"真实端到端通过：{len(calls)} 次工具调用（{' -> '.join(names)}），"
        f"模型自主收尾{detail}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
