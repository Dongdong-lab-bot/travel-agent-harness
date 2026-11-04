"""Milestone M7：支持至少连续两次 Tool Calling。

**默认离线演示，不需要 API Key**；加 ``--real`` 走真实模型。

运行::

    python examples/m7_multi_tool.py
    python examples/m7_multi_tool.py --real

通过标准：一次 ``run()`` 中发生 **>= 2 次工具调用**。

这一条被 PPT 单独列为最后一条验收，是因为它是**分界线**：

    单次工具调用 = 模型会用工具（本质上是一次函数调用演示）
    连续多次调用 = 模型在**自己推进任务**（缺什么就再查什么）—— 这才是 Agent

下面刻意用两个不同类型的工具（时间 + 计算），证明的不是"同一个工具调两次"，
而是模型能在多轮之间组合不同工具。
"""

from __future__ import annotations

import sys

from _common import fail, ok, step, title

from agent_harness import AgentHarness, Config, ConfigError, LLMClient
from agent_harness.fake_llm import FakeLLM
from agent_harness.tools import build_default_registry

QUESTION = "现在几点了？另外帮我算一下 3 个人玩 4 天、每天 500，一共要多少。"


def run_offline() -> int:
    llm = (
        FakeLLM()
        .push_tool("get_current_time", {"timezone": "Asia/Shanghai"})
        .push_tool("calculator", {"expression": "3*4*500"})
        .push_final("住宿预算合计 6000 元。")
    )
    harness = AgentHarness(
        llm, build_default_registry(), Config(api_key="offline-demo")
    )
    print("[离线模式] 用 FakeLLM 扮演模型")
    harness.run(QUESTION)
    return _check(harness)


def run_real() -> int:
    config = Config.from_env()
    harness = AgentHarness(LLMClient(config), build_default_registry(), config)
    print("[真实模式] 调用 DeepSeek")
    harness.run(QUESTION)
    return _check(harness)


def _check(harness: AgentHarness) -> int:
    step("逐步事件（每一轮都看得见）")
    for event in harness.events:
        detail = ""
        if event.type == "tool_result":
            detail = f"  ->  {event.payload['name']}  ({event.payload['elapsed_ms']} ms)"
        elif event.type == "llm_response":
            detail = f"  ->  tool_calls={event.payload['n_tool_calls']}"
        print(f"  step {event.step}  {event.type}{detail}")

    results = [e for e in harness.events if e.type == "tool_result"]
    names = [e.payload["name"] for e in results]

    step("断言")
    print(f"  工具调用次数 : {len(results)}")
    print(f"  调用顺序     : {names}")

    if len(results) < 2:
        fail(f"M7 未通过：只发生了 {len(results)} 次工具调用，未达到连续两次")
        return 1

    tool_messages = [m for m in harness.messages if m.role == "tool"]
    if len(tool_messages) != len(results):
        fail("M7 未通过：tool 消息条数与工具调用次数不一致（配对被破坏）")
        return 1

    final = [e for e in harness.events if e.type == "final_answer"][-1]
    if final.payload["forced"]:
        fail("M7 未通过：这是强制收尾的答案")
        return 1

    ok(
        f"M7 通过：一次问答中连续发生了 {len(results)} 次工具调用"
        f"（{' -> '.join(names)}），并以模型自己给出的答案收尾。"
    )
    return 0


def main() -> int:
    title("M7 至少连续两次 Tool Calling")
    try:
        return run_real() if "--real" in sys.argv else run_offline()
    except ConfigError as exc:
        print(exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
