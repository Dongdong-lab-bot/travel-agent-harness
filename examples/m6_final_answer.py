"""Milestone M6：模型根据工具结果生成最终答案。

**默认离线演示，不需要 API Key**；加 ``--real`` 用真实模型。

运行::

    python examples/m6_final_answer.py
    python examples/m6_final_answer.py --real

通过标准：最终答案**引用了工具返回的具体事实**，而不是泛泛而谈。

这是"闭环"的证据：工具只提供了原始数字，最终那句话是由模型组织出来的。
"""

from __future__ import annotations

import sys

from _common import fail, ok, step, title

from agent_harness import AgentHarness, Config, ConfigError, LLMClient
from agent_harness.fake_llm import FakeLLM
from agent_harness.tools import build_default_registry

QUESTION = "杭州三天，住宿每天 600、门票 300、机票 1200，帮我算总共多少？"
EXPRESSION = "600*3 + 300*3 + 1200"
EXPECTED_TOTAL = 3900


def _answer_offline() -> tuple[AgentHarness, str]:
    llm = (
        FakeLLM()
        .push_tool("calculator", {"expression": EXPRESSION})
        .push_final(
            f"住宿 1800 元、门票 900 元、机票 1200 元，合计 {EXPECTED_TOTAL} 元。"
        )
    )
    harness = AgentHarness(
        llm, build_default_registry(), Config(api_key="offline-demo")
    )
    return harness, "[离线模式] 用 FakeLLM 扮演模型"


def _answer_real() -> tuple[AgentHarness, str]:
    config = Config.from_env()
    harness = AgentHarness(LLMClient(config), build_default_registry(), config)
    return harness, "[真实模式] 调用 DeepSeek"


def main() -> int:
    title("M6 模型根据工具结果生成最终答案")

    try:
        harness, mode = _answer_real() if "--real" in sys.argv else _answer_offline()
    except ConfigError as exc:
        print(exc)
        return 2

    print(mode)
    print(f"用户提问：{QUESTION}\n")

    answer = harness.run(QUESTION)

    step("最终答案")
    print(f"  {answer}")

    step("检查：答案是否真的用到了工具返回的事实")
    results = [e for e in harness.events if e.type == "tool_result"]
    if not results:
        fail("M6 未通过：没有工具调用，谈不上「根据结果」作答")
        return 1

    print(f"  工具返回：{results[0].payload['content']}")

    forced = [e for e in harness.events if e.type == "final_answer"][-1].payload["forced"]
    if forced:
        fail("M6 未通过：这是强制收尾的答案，不是模型自然给出的")
        return 1

    if str(EXPECTED_TOTAL) not in (answer or ""):
        fail(
            f"M6 未通过：最终答案里没有出现工具算出的 {EXPECTED_TOTAL}，"
            "说明它没有真正采用工具结果"
        )
        return 1

    ok(f"M6 通过：最终答案引用了工具返回的事实（{EXPECTED_TOTAL}），链路闭环。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
