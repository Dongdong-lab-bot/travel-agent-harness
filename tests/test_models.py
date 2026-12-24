"""数据契约的三个必守点 —— 防止写错的第一道防线。"""

from __future__ import annotations

import json

from agent_harness.models import LLMResponse, Message, ToolCall, ToolResult
from conftest import assert_messages_valid


# ----------------------------------------------------------------------
# 铁律 1：arguments 恒为原始 JSON 字符串
# ----------------------------------------------------------------------


def test_toolcall_to_dict_arguments_is_str():
    raw = '{"query": "东京动物园"}'
    call = ToolCall(id="call_1", name="search", arguments=raw)

    out = call.to_dict()

    assert out["type"] == "function"
    assert out["function"]["name"] == "search"
    assert isinstance(out["function"]["arguments"], str)
    assert out["function"]["arguments"] == raw, "arguments 不允许被二次序列化"
    assert json.loads(out["function"]["arguments"]) == {"query": "东京动物园"}


def test_toolcall_from_api_keeps_arguments_string():
    call = ToolCall.from_api(
        {
            "id": "c1",
            "type": "function",
            "function": {"name": "f", "arguments": '{"a": 1}'},
        }
    )
    assert isinstance(call.arguments, str)
    assert call.arguments == '{"a": 1}'


def test_toolcall_from_api_coerces_dict_arguments():
    """少数实现会直接给 dict，必须收敛成字符串，否则下游不一致。"""
    call = ToolCall.from_api(
        {"id": "c1", "function": {"name": "f", "arguments": {"a": 1}}}
    )
    assert isinstance(call.arguments, str)
    assert json.loads(call.arguments) == {"a": 1}


# ----------------------------------------------------------------------
# 铁律 2：assistant 带工具时 content 必须是显式 None
# ----------------------------------------------------------------------


def test_assistant_with_tools_content_is_none_key_present():
    call = ToolCall(id="call_1", name="search", arguments='{"query":"x"}')
    out = Message.assistant(None, [call]).to_dict()

    assert "content" in out, "content 键必须存在"
    assert out["content"] is None, "必须是 None，不是空字符串，也不是省略"
    assert "tool_calls" in out
    assert len(out["tool_calls"]) == 1


# ----------------------------------------------------------------------
# 铁律 3：最终答案必须省略 tool_calls 键
# ----------------------------------------------------------------------


def test_assistant_final_has_no_tool_calls_key():
    out = Message.assistant("答完了").to_dict()
    assert out["content"] == "答完了"
    assert "tool_calls" not in out, "带上该键会让终止条件①失效，导致死循环"


# ----------------------------------------------------------------------
# tool 消息
# ----------------------------------------------------------------------


def test_tool_message_requires_tool_call_id():
    out = Message.tool("call_1", "结果").to_dict()
    assert out["role"] == "tool"
    assert out["tool_call_id"] == "call_1"
    assert isinstance(out["content"], str)


def test_tool_message_none_content_becomes_empty_string():
    out = Message.tool("call_1", None).to_dict()
    assert out["content"] == ""


# ----------------------------------------------------------------------
# parsed_arguments 的三种防御情形
# ----------------------------------------------------------------------


def test_parsed_arguments_empty_string():
    assert ToolCall(id="a", name="t", arguments="").parsed_arguments() == {}


def test_parsed_arguments_whitespace():
    assert ToolCall(id="a", name="t", arguments="   ").parsed_arguments() == {}


def test_parsed_arguments_invalid_json():
    assert ToolCall(id="a", name="t", arguments="{oops").parsed_arguments() == {}


def test_parsed_arguments_already_dict():
    call = ToolCall(id="a", name="t", arguments={"q": 1})
    assert call.parsed_arguments() == {"q": 1}


def test_parsed_arguments_non_dict_json_returns_empty():
    assert ToolCall(id="a", name="t", arguments="[1, 2]").parsed_arguments() == {}


# ----------------------------------------------------------------------
# LLMResponse
# ----------------------------------------------------------------------


def test_llmresponse_to_assistant_message():
    resp = LLMResponse(
        content=None,
        tool_calls=[ToolCall(id="c1", name="search", arguments="{}")],
        finish_reason="tool_calls",
    )
    assert resp.has_tool_calls is True

    msg = resp.to_assistant_message()
    assert msg.role == "assistant"
    assert msg.content is None
    assert msg.tool_calls and msg.tool_calls[0].id == "c1"


def test_llmresponse_from_api_full():
    data = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_x",
                            "type": "function",
                            "function": {"name": "search", "arguments": '{"query":"a"}'},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
    }

    resp = LLMResponse.from_api(data)

    assert resp.finish_reason == "tool_calls"
    assert resp.usage["total_tokens"] == 12
    assert resp.tool_calls[0].name == "search"
    assert isinstance(resp.tool_calls[0].arguments, str)
    assert resp.warning is None


def test_llmresponse_from_api_length_warns():
    data = {"choices": [{"message": {"content": "截断了"}, "finish_reason": "length"}]}
    assert LLMResponse.from_api(data).warning, "被 max_tokens 截断必须告警"


def test_llmresponse_from_api_empty_choices():
    resp = LLMResponse.from_api({"choices": []})
    assert resp.content is None
    assert resp.warning


# ----------------------------------------------------------------------
# DSML 泄漏（模型把工具调用写成正文标记）
# ----------------------------------------------------------------------

_DSML_SAMPLE = """\n\n<｜｜DSML｜｜ calls>
<｜｜DSML｜｜ invoke name="search">
<｜｜DSML｜｜ parameter name="query" string="true">珠海长隆 水上乐园 冬季 开放时间</｜｜DSML｜｜ parameter>
<｜｜DSML｜｜ parameter name="max_results" string="false">8</｜｜DSML｜｜ parameter>
</｜｜DSML｜｜ invoke>
<｜｜DSML｜｜ invoke name="fetch">
<｜｜DSML｜｜ parameter name="url" string="true">https://www.chimelong.com/zh/waterpark/index.html</｜｜DSML｜｜ parameter>
</｜｜DSML｜｜ invoke>
</｜｜DSML｜｜ calls>"""


def test_llmresponse_from_api_recovers_dsml_tool_calls():
    """实测 2026-12-24：收尾轮 content 里全是 DSML 标记、tool_calls 为空。

    必须把标记解析回真正的 tool_calls、正文清空 —— 否则乱码会被当最终答案展示。
    """
    data = {"choices": [{"message": {"content": _DSML_SAMPLE}, "finish_reason": "stop"}]}

    resp = LLMResponse.from_api(data)

    assert resp.content is None
    assert resp.has_tool_calls
    assert [c.name for c in resp.tool_calls] == ["search", "fetch"]
    assert json.loads(resp.tool_calls[0].arguments) == {
        "query": "珠海长隆 水上乐园 冬季 开放时间",
        "max_results": 8,
    }
    assert json.loads(resp.tool_calls[1].arguments) == {
        "url": "https://www.chimelong.com/zh/waterpark/index.html"
    }
    assert all(c.id for c in resp.tool_calls)


def test_llmresponse_from_api_strips_dsml_but_keeps_prose():
    text = "先帮你查一下。" + _DSML_SAMPLE
    data = {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}

    resp = LLMResponse.from_api(data)

    assert resp.content == "先帮你查一下。"
    assert [c.name for c in resp.tool_calls] == ["search", "fetch"]


def test_llmresponse_from_api_truncated_dsml_never_reaches_content():
    """被截断的残缺标记解析不出调用，但也不能留在正文里。"""
    text = '答案在这里<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="search">\n<｜｜DSML｜｜ parameter name="query"'
    data = {"choices": [{"message": {"content": text}, "finish_reason": "length"}]}

    resp = LLMResponse.from_api(data)

    assert resp.content == "答案在这里"
    assert resp.tool_calls == []


def test_dsml_single_bar_and_string_false_types():
    from agent_harness import dsml

    text = '查一下。<｜DSML｜invoke name="search"><｜DSML｜parameter name="q">abc</｜DSML｜parameter>'
    text += '<｜DSML｜parameter name="limit" string="false">5</｜DSML｜parameter></｜DSML｜invoke> 完了'
    cleaned, calls = dsml.extract(text)

    assert cleaned == "查一下。 完了"
    assert len(calls) == 1
    assert json.loads(calls[0].arguments) == {"q": "abc", "limit": 5}


# ----------------------------------------------------------------------
# ToolResult
# ----------------------------------------------------------------------


def test_toolresult_payload_and_message():
    result = ToolResult(
        name="search", tool_call_id="c1", content="{}", is_error=False, elapsed_ms=5
    )
    payload = result.to_event_payload()
    assert payload["name"] == "search"
    assert payload["elapsed_ms"] == 5
    assert payload["is_error"] is False
    assert result.to_tool_message().tool_call_id == "c1"


# ----------------------------------------------------------------------
# 整体护栏
# ----------------------------------------------------------------------


def test_full_sequence_passes_contract_check():
    messages = [
        Message.system("sys"),
        Message.user("hi"),
        Message.assistant(None, [ToolCall(id="c1", name="t", arguments="{}")]),
        Message.tool("c1", "{}"),
        Message.assistant("答完了"),
    ]
    assert_messages_valid(messages)
