"""Agent Loop 的离线验收。

这是整套测试的核心：**不需要 API Key、不需要网络**，就能断言
Milestone M3 / M4 / M5 / M7 与全部健壮性要求（死循环检测、异常不中断、
max_steps 收尾、消息裁剪）都是对的。

由 ``FakeLLM`` 脚本化地扮演模型。
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from agent_harness.config import Config
from agent_harness.fake_llm import FakeLLM
from agent_harness.harness import AgentHarness
from agent_harness.models import LLMResponse, Message, ToolCall
from agent_harness.registry import ToolRegistry, ToolSpec
from conftest import assert_messages_valid

_EMPTY_SCHEMA = {"type": "object", "properties": {}, "required": []}


def _events(harness: AgentHarness, event_type: str) -> list:
    return [e for e in harness.events if e.type == event_type]


def _tool_messages(harness: AgentHarness) -> list[Message]:
    return [m for m in harness.messages if m.role == "tool"]


def _registry_with(name: str, func, parameters=None) -> ToolRegistry:
    reg = ToolRegistry()
    reg.register(
        ToolSpec(
            name=name,
            description="test",
            parameters=parameters or _EMPTY_SCHEMA,
            func=func,
        )
    )
    return reg


# ======================================================================
# Milestone M3：模型主动产生 tool_call
# ======================================================================


def test_m3_model_emits_tool_call(dummy_config, registry):
    llm = FakeLLM().push_tool("calculator", {"expression": "1+1"}).push_final("等于 2")
    harness = AgentHarness(llm, registry, dummy_config)

    harness.run("1+1 等于几")

    responses = _events(harness, "llm_response")
    assert responses[0].payload["n_tool_calls"] >= 1
    assert responses[0].payload["finish_reason"] == "tool_calls"


# ======================================================================
# Milestone M4：Python 真的执行了对应函数
# ======================================================================


def test_m4_local_function_executed(dummy_config, registry):
    llm = FakeLLM().push_tool("calculator", {"expression": "(600+300)*2"}).push_final("1800")
    harness = AgentHarness(llm, registry, dummy_config)

    harness.run("算一下")

    results = _events(harness, "tool_result")
    assert len(results) == 1
    assert results[0].payload["is_error"] is False
    # 断言的是"真实执行结果"，而不是"调用过"这件事
    assert json.loads(results[0].payload["content"])["result"] == 1800


# ======================================================================
# Milestone M5：Tool Result 正确回填，且 id 精确对应
# ======================================================================


def test_m5_tool_call_id_exact(dummy_config, registry):
    llm = FakeLLM().push_tool("calculator", {"expression": "1+1"}).push_final("ok")
    harness = AgentHarness(llm, registry, dummy_config)

    harness.run("x")

    ids_from_calls: list[str] = []
    ids_from_tools: list[str] = []
    for message in harness.messages:
        if message.role == "assistant" and message.tool_calls:
            ids_from_calls.extend(c.id for c in message.tool_calls)
        if message.role == "tool":
            ids_from_tools.append(message.tool_call_id or "")

    assert ids_from_calls == ["call_01_fake"]
    assert ids_from_tools == ids_from_calls, "tool_call_id 必须精确对应"
    assert_messages_valid(harness.messages)


def test_m5_tool_message_is_string_content(dummy_config, registry):
    llm = FakeLLM().push_tool("calculator", {"expression": "1+1"}).push_final("ok")
    harness = AgentHarness(llm, registry, dummy_config)

    harness.run("x")

    for message in _tool_messages(harness):
        assert isinstance(message.content, str)
        assert message.tool_call_id


# ======================================================================
# Milestone M7：至少连续两次 Tool Calling
# ======================================================================


def test_m7_two_consecutive_tool_calls(dummy_config, registry):
    llm = (
        FakeLLM()
        .push_tool("calculator", {"expression": "2+2"})
        .push_tool("get_current_time", {"timezone": "Asia/Shanghai"})
        .push_final("都查到了")
    )
    harness = AgentHarness(llm, registry, dummy_config)

    answer = harness.run("先算个数，再告诉我现在几点")

    assert answer == "都查到了"

    results = _events(harness, "tool_result")
    assert len(results) >= 2, "M7 要求一次问答中至少发生两次工具调用"
    assert [e.payload["name"] for e in results] == ["calculator", "get_current_time"]

    assert len(_tool_messages(harness)) == 2
    assert _events(harness, "final_answer")[-1].payload["forced"] is False
    assert_messages_valid(harness.messages)


# ======================================================================
# M6 收敛：模型不再要工具 -> 正常结束
# ======================================================================


def test_loop_exits_on_no_tool_calls(dummy_config, registry):
    llm = FakeLLM().push_final("直接回答，不需要工具")
    harness = AgentHarness(llm, registry, dummy_config)

    answer = harness.run("你好")

    assert answer == "直接回答，不需要工具"
    assert _events(harness, "tool_result") == []
    final = _events(harness, "final_answer")[-1]
    assert final.payload["forced"] is False, "这是正常终止，不是强制收尾"
    assert_messages_valid(harness.messages)


# ======================================================================
# 一轮里同时调用多个工具
# ======================================================================


def test_multi_tool_calls_in_one_turn(dummy_config, registry):
    llm = (
        FakeLLM()
        .push_tools(
            [
                ("calculator", {"expression": "1+1"}),
                ("get_current_time", {"timezone": "Asia/Tokyo"}),
            ]
        )
        .push_final("都好了")
    )
    harness = AgentHarness(llm, registry, dummy_config)

    harness.run("并行调用")

    tools = _tool_messages(harness)
    assert len(tools) == 2, "一轮两个调用必须回填两条 tool 消息"
    assert [t.tool_call_id for t in tools] == ["call_01_fake", "call_02_fake"]
    assert_messages_valid(harness.messages)


# ======================================================================
# 健壮性：正文里的 DSML 工具调用标记不能当最终答案展示（2026-12-24）
# ======================================================================

_DSML_TEXT = """<｜｜DSML｜｜ calls>
<｜｜DSML｜｜ invoke name="calculator">
<｜｜DSML｜｜ parameter name="expression" string="true">1+1</｜｜DSML｜｜ parameter>
</｜｜DSML｜｜ invoke>
</｜｜DSML｜｜ calls>"""


class _LeakyLLM:
    """模拟把工具调用写进正文 / 收尾轮仍想调工具的模型。"""

    def __init__(self, *, leak_on_final: bool = False, leak_in_text: bool = False):
        self.leak_on_final = leak_on_final
        self.leak_in_text = leak_in_text

    def chat(self, messages, *, tools=None, tool_choice="auto", stream=False, **kw):
        if tool_choice == "none":
            if self.leak_on_final:
                return LLMResponse(
                    content="",
                    tool_calls=[ToolCall(id="c_forced", name="calculator", arguments='{"expression":"1+1"}')],
                )
            return LLMResponse(content="最后答案", tool_calls=[])
        if self.leak_in_text:
            return LLMResponse(content=_DSML_TEXT, tool_calls=[])
        return LLMResponse(
            content=None,
            tool_calls=[ToolCall(id="c_1", name="calculator", arguments='{"expression":"1+1"}')],
            finish_reason="tool_calls",
        )


def test_force_final_answer_does_not_show_dsml_or_empty_reply(dummy_config, registry):
    """步数用完时 tool_choice="none" 下模型仍想调工具 —— 丢弃调用、给兜底说明。"""
    cfg = replace(dummy_config, max_steps=1)
    harness = AgentHarness(_LeakyLLM(leak_on_final=True), registry, cfg)

    out = harness.run("查一下")

    assert "DSML" not in out and "<" not in out
    assert out.strip(), "不能把空字符串当最终答案"
    final = _events(harness, "final_answer")[-1]
    assert final.payload["forced"] is True
    assert final.payload["content"] == out
    assert_messages_valid(harness.messages)


def test_dsml_only_final_content_never_reaches_user(dummy_config, registry):
    """正文全是 DSML 标记（没有结构化 tool_calls）时，不能把乱码或空白发给用户。"""
    harness = AgentHarness(_LeakyLLM(leak_in_text=True), registry, dummy_config)

    out = harness.run("查一下")

    assert "DSML" not in out and "<｜" not in out
    assert out.strip()
    assert _events(harness, "final_answer")[-1].payload["content"] == out


# ======================================================================
# 健壮性：死循环检测（能力 A-10 / FR-14）
# ======================================================================


def test_loop_detection_triggers(dummy_config, registry):
    """max_repeats=2，第 3 次完全相同的调用应触发检测并强制收尾。"""
    llm = (
        FakeLLM()
        .push_tool("calculator", {"expression": "1+1"})
        .push_tool("calculator", {"expression": "1+1"})
        .push_tool("calculator", {"expression": "1+1"})
        .push_final("停下了")
    )
    harness = AgentHarness(llm, registry, dummy_config)

    harness.run("死循环")

    assert _events(harness, "loop_detected"), "重复调用必须被检测到"
    assert _events(harness, "final_answer")[-1].payload["forced"] is True
    # 关键：命中检测的那次调用**仍然**要有对应的 tool 消息
    assert_messages_valid(harness.messages)


def test_loop_detection_not_bypassed_by_key_order(dummy_config):
    """同样的参数换个键序或空白，必须仍被判为同一次调用。"""

    def probe(a: str = "", b: str = "") -> str:
        return json.dumps({"ok": True})

    reg = _registry_with(
        "probe",
        probe,
        {
            "type": "object",
            "properties": {"a": {"type": "string"}, "b": {"type": "string"}},
            "required": [],
        },
    )
    llm = (
        FakeLLM()
        .push_tool("probe", '{"a":"1","b":"2"}')
        .push_tool("probe", '{"b":"2","a":"1"}')
        .push_tool("probe", '{"a": "1", "b": "2"}')
        .push_final("停")
    )
    harness = AgentHarness(llm, reg, dummy_config)

    harness.run("试试绕过")

    assert _events(harness, "loop_detected"), "canonical json 必须归一化键序与空白"


# ======================================================================
# 健壮性：工具异常不中断 Loop（能力 A-11 / FR-08）
# ======================================================================


def test_tool_exception_does_not_break_loop(dummy_config):
    def boom() -> str:
        raise RuntimeError("工具炸了")

    reg = _registry_with("boom", boom)
    llm = FakeLLM().push_tool("boom", {}).push_final("我换个办法")
    harness = AgentHarness(llm, reg, dummy_config)

    answer = harness.run("调用会炸的工具")

    assert answer == "我换个办法", "循环必须继续，而不是整体崩溃"
    results = _events(harness, "tool_result")
    assert results[0].payload["is_error"] is True
    assert "RuntimeError" in results[0].payload["content"]
    assert_messages_valid(harness.messages)


def test_unknown_tool_is_reported_to_model(dummy_config, registry):
    llm = FakeLLM().push_tool("no_such_tool", {}).push_final("知道了")
    harness = AgentHarness(llm, registry, dummy_config)

    answer = harness.run("调用不存在的工具")

    assert answer == "知道了"
    assert "UnknownTool" in _events(harness, "tool_result")[0].payload["content"]


def test_bad_arguments_reported_to_model(dummy_config, registry):
    llm = FakeLLM().push_tool("calculator", "{oops").push_final("重来")
    harness = AgentHarness(llm, registry, dummy_config)

    harness.run("给错的参数")

    payload = json.loads(_events(harness, "tool_result")[0].payload["content"])
    assert "InvalidArgumentsJSON" in payload["error"]


# ======================================================================
# 健壮性：达到 max_steps 的强制收尾（FR-10 / 终止条件②）
# ======================================================================


def test_max_steps_forced_final(registry):
    config = Config(api_key="k", max_steps=2, max_repeats=99)
    llm = (
        FakeLLM()
        .push_tool("calculator", {"expression": "1+1"})
        .push_tool("calculator", {"expression": "2+2"})
        .push_final("强制收尾的答案")
    )
    harness = AgentHarness(llm, registry, config)

    answer = harness.run("一直调工具")

    assert answer == "强制收尾的答案"
    assert _events(harness, "max_steps_reached")
    assert _events(harness, "final_answer")[-1].payload["forced"] is True


def test_force_final_uses_tool_choice_none(registry):
    config = Config(api_key="k", max_steps=1, max_repeats=99)
    llm = FakeLLM().push_tool("calculator", {"expression": "1+1"}).push_final("收尾")
    harness = AgentHarness(llm, registry, config)

    harness.run("x")

    last_call = llm.calls[-1]
    assert last_call["tool_choice"] == "none", "强制收尾要显式禁止调用工具"
    assert last_call["tools"], "必须同时带上 tools，否则 tool_choice 会被丢弃"


# ======================================================================
# 健壮性：消息裁剪只改 content，绝不删除消息（能力 A-8 / FR-15）
# ======================================================================


def test_shrink_messages_only_rewrites_content(registry):
    harness = AgentHarness(FakeLLM(), registry, Config(api_key="k"))
    long_content = json.dumps({"blob": "x" * 500}, ensure_ascii=False)
    # 三轮对话：只有"最近 2 轮"之外的消息才允许被压缩
    harness.messages = [
        Message.system("sys"),
        # --- 第 1 轮（较早，应被压缩）---
        Message.user("第一问"),
        Message.assistant(None, [ToolCall(id="c1", name="calculator", arguments="{}")]),
        Message.tool("c1", long_content),
        Message.assistant("第一答"),
        # --- 第 2 轮 ---
        Message.user("第二问"),
        Message.assistant(None, [ToolCall(id="c2", name="calculator", arguments="{}")]),
        Message.tool("c2", "第二轮的短结果"),
        Message.assistant("第二答"),
        # --- 第 3 轮（最近，必须保持完整）---
        Message.user("第三问"),
        Message.assistant(None, [ToolCall(id="c3", name="calculator", arguments="{}")]),
        Message.tool("c3", "第三轮的短结果"),
        Message.assistant("第三答"),
    ]

    count_before = len(harness.messages)
    harness.memory_char_budget = 10  # 强制触发
    harness._shrink_messages()

    assert len(harness.messages) == count_before, "裁剪绝不能删除消息"
    assert '"compacted"' in (harness.messages[3].content or "")
    assert harness.messages[3].tool_call_id == "c1", "配对信息必须保留"
    assert harness.messages[7].content == "第二轮的短结果", "最近 2 轮不受影响"
    assert harness.messages[11].content == "第三轮的短结果", "最近 1 轮不受影响"
    assert_messages_valid(harness.messages)


def test_shrink_skipped_when_under_budget(dummy_config, registry):
    llm = FakeLLM().push_tool("calculator", {"expression": "1+1"}).push_final("ok")
    harness = AgentHarness(llm, registry, dummy_config)

    harness.run("x")
    count_before = len(harness.messages)
    harness._shrink_messages()

    assert len(harness.messages) == count_before
    assert all('"compacted"' not in (m.content or "") for m in harness.messages)


# ======================================================================
# 事件流
# ======================================================================


def test_event_sequence_shape(dummy_config, registry):
    llm = FakeLLM().push_tool("calculator", {"expression": "1+1"}).push_final("ok")
    harness = AgentHarness(llm, registry, dummy_config)

    harness.run("x")

    types = [e.type for e in harness.events]
    assert types[0] == "step_start"
    assert types[1] == "llm_response"
    assert "tool_result" in types
    assert types[-1] == "final_answer"
    for event in harness.events:
        assert isinstance(event.to_dict()["ts"], float)


def test_emitter_receives_events(dummy_config, registry):
    seen: list[str] = []
    llm = FakeLLM().push_tool("calculator", {"expression": "1+1"}).push_final("ok")
    harness = AgentHarness(
        llm, registry, dummy_config, emitter=lambda event: seen.append(event.type)
    )

    harness.run("x")

    assert seen == [e.type for e in harness.events]
    assert "tool_result" in seen


# ======================================================================
# 会话状态
# ======================================================================


def test_reset_clears_history_but_keeps_system(dummy_config, registry):
    llm = FakeLLM().push_final("第一次")
    harness = AgentHarness(llm, registry, dummy_config)

    harness.run("你好")
    assert len(harness.messages) > 1

    harness.reset()

    assert len(harness.messages) == 1
    assert harness.messages[0].role == "system"


def test_multi_turn_history_accumulates(dummy_config, registry):
    llm = FakeLLM().push_final("第一答").push_final("第二答")
    harness = AgentHarness(llm, registry, dummy_config)

    harness.run("第一问")
    harness.run("第二问")

    users = [m for m in harness.messages if m.role == "user"]
    assert [m.content for m in users] == ["第一问", "第二问"]
    assert llm.calls[1]["messages"][-1]["content"] == "第二问"


# ======================================================================
# 总护栏
# ======================================================================


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_messages_contract_invariant(dummy_config, registry, seed):
    """随机组合几种流程，全程都必须满足契约不变式。"""
    scripts = [
        FakeLLM().push_final("直接回答"),
        FakeLLM().push_tool("calculator", {"expression": "1+1"}).push_final("两"),
        FakeLLM()
        .push_tools(
            [
                ("calculator", {"expression": "3*3"}),
                ("get_current_time", {"timezone": "UTC"}),
            ]
        )
        .push_final("完成"),
    ]
    harness = AgentHarness(scripts[seed], registry, dummy_config)

    harness.run(f"场景 {seed}")

    assert_messages_valid(harness.messages)
