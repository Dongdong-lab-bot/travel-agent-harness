"""Milestone M4：Python 执行对应函数。

**默认离线演示，不需要 API Key。**

运行::

    python examples/m4_execute.py

通过标准：本地函数**被真实调用**并返回真实结果 ——
不是"我们声称会调用它"，而是拿得到计算结果。

这里断言的是 ``12*(3+4) == 84`` 这个具体数字，所以哪怕循环跑通了、
但工具根本没执行（比如返回了假数据），这个测试也会挂。
"""

from __future__ import annotations

import json

from _common import fail, ok, step, title

from agent_harness import AgentHarness, Config
from agent_harness.fake_llm import FakeLLM
from agent_harness.tools import build_default_registry

EXPRESSION = "12*(3+4)"
EXPECTED = 84


def main() -> int:
    title("M4 Python 执行对应函数")

    llm = (
        FakeLLM()
        .push_tool("calculator", {"expression": EXPRESSION})
        .push_final(f"结果是 {EXPECTED}。")
    )
    harness = AgentHarness(
        llm, build_default_registry(), Config(api_key="offline-demo")
    )
    harness.run(f"帮我算 {EXPRESSION}")

    step("工具执行事件（由 harness 记录）")
    results = [e for e in harness.events if e.type == "tool_result"]
    if not results:
        fail("M4 未通过：没有任何工具被执行")
        return 1

    payload = results[0].payload
    print(f"  工具名        : {payload['name']}")
    print(f"  耗时          : {payload['elapsed_ms']} ms")
    print(f"  是否错误      : {payload['is_error']}")
    print(f"  返回内容      : {payload['content']}")

    try:
        data = json.loads(payload["content"])
    except (json.JSONDecodeError, TypeError):
        fail("M4 未通过：工具返回的不是合法 JSON")
        return 1

    if data.get("result") != EXPECTED:
        fail(f"M4 未通过：期望 {EXPECTED}，实际 {data.get('result')}")
        return 1

    ok(f"M4 通过：本地函数被真实执行，返回 {EXPRESSION} = {EXPECTED}。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
