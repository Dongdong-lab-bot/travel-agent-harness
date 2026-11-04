"""Milestone M5：Tool Result 正确放回 messages。

**默认离线演示，不需要 API Key。**

运行::

    python examples/m5_tool_result.py

通过标准：messages 里存在 ``{"role": "tool", "tool_call_id": <id>}``，
并且这个 ``tool_call_id`` 与上面 assistant 消息里的调用 ``id`` **完全一致**。

这是整条链路里最容易写错的一步：id 错一个字符，接口就直接 400。
"""

from __future__ import annotations

from _common import fail, ok, show_json, step, title

from agent_harness import AgentHarness, Config, Message
from agent_harness.fake_llm import FakeLLM
from agent_harness.tools import build_default_registry


def main() -> int:
    title("M5 Tool Result 正确放回 messages")

    llm = (
        FakeLLM()
        .push_tool("calculator", {"expression": "(600+300)*2 + 1200"})
        .push_final("总共 3000 元。")
    )
    harness = AgentHarness(
        llm, build_default_registry(), Config(api_key="offline-demo")
    )
    harness.run("住宿 600、门票 300，两个人的话加上机票 1200，一共多少？")

    step("完整的 messages（这就是要交付的可复现记录）")
    show_json([m.to_dict() for m in harness.messages])

    step("配对校验")
    ids_from_calls: list[str] = []
    ids_from_tools: list[str] = []
    for message in harness.messages:
        if message.role == "assistant" and message.tool_calls:
            ids_from_calls.extend(call.id for call in message.tool_calls)
        if message.role == "tool":
            ids_from_tools.append(message.tool_call_id or "")

    print(f"  assistant 声明的调用 id : {ids_from_calls}")
    print(f"  tool 消息携带的 id      : {ids_from_tools}")

    if not ids_from_calls:
        fail("M5 未通过：没有找到任何工具调用")
        return 1

    if ids_from_calls != ids_from_tools:
        fail("M5 未通过：tool_call_id 与调用 id 不一致")
        return 1

    if any(not isinstance(m.content, str) for m in harness.messages if m.role == "tool"):
        fail("M5 未通过：tool 消息的 content 必须是字符串")
        return 1

    assert isinstance(harness.messages[-1], Message)
    ok(f"M5 通过：{len(ids_from_tools)} 条 tool 消息，id 与调用精确对应。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
