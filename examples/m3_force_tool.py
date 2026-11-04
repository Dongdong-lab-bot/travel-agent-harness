"""Milestone M3：让模型主动产生 tool_call。

**默认离线演示，不需要 API Key**；加 ``--real`` 用真实模型走一遍。

运行::

    python examples/m3_force_tool.py
    python examples/m3_force_tool.py --real

通过标准：某一轮返回的 ``tool_calls`` 非空，且 ``function.name``
属于已注册的工具。

关键区别：这一步证明的不是"你定义了工具"，而是"模型看懂说明书后，
自己决定要调用它"。
"""

from __future__ import annotations

import sys

from _common import fail, ok, step, title

from agent_harness import AgentHarness, Config, ConfigError, LLMClient
from agent_harness.fake_llm import FakeLLM
from agent_harness.tools import build_default_registry

QUESTION = "帮我算一下 12 乘以 (3+4) 等于多少。"


def _events(harness, event_type: str) -> list:
    return [e for e in harness.events if e.type == event_type]


def run_offline() -> int:
    llm = (
        FakeLLM()
        .push_tool("calculator", {"expression": "12*(3+4)"})
        .push_final("等于 84。")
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
    step("逐步事件")
    for event in harness.events:
        print(f"  step {event.step}  {event.type}")

    responses = _events(harness, "llm_response")
    if not responses:
        fail("M3 未通过：没有收到任何模型响应")
        return 1

    tool_call_count = responses[0].payload["n_tool_calls"]
    print(f"\n第 1 轮模型返回的 tool_calls 数量：{tool_call_count}")

    names: list[str] = []
    for message in harness.messages:
        if message.role == "assistant" and message.tool_calls:
            names.extend(call.name for call in message.tool_calls)

    if tool_call_count < 1:
        fail("M3 未通过：模型没有主动产生 tool_call")
        return 1

    registered = set(build_default_registry().names())
    unknown = [name for name in names if name not in registered]
    if unknown:
        fail(f"M3 未通过：模型调用了未注册的工具 {unknown}")
        return 1

    ok(f"M3 通过：模型主动产生了 tool_call —— {', '.join(names)}")
    return 0


def main() -> int:
    title("M3 让模型主动产生 tool_call")
    try:
        if "--real" in sys.argv:
            return run_real()
        return run_offline()
    except ConfigError as exc:
        print(exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
