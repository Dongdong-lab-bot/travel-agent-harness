"""工具注册表：schema 生成、执行分发、四类错误的统一包装。"""

from __future__ import annotations

import json

from agent_harness.registry import ToolRegistry, ToolSpec, tool

_EMPTY_SCHEMA = {"type": "object", "properties": {}, "required": []}


def _register(reg: ToolRegistry, name: str, func, parameters=None) -> None:
    reg.register(
        ToolSpec(
            name=name,
            description="test tool",
            parameters=parameters or _EMPTY_SCHEMA,
            func=func,
        )
    )


# ----------------------------------------------------------------------
# schema 产出（Milestone M2）
# ----------------------------------------------------------------------


def test_openai_tools_shape(registry):
    tools = registry.openai_tools()

    assert tools, "默认注册表不应为空"
    for item in tools:
        assert item["type"] == "function"
        fn = item["function"]
        assert set(fn) >= {"name", "description", "parameters"}
        assert fn["parameters"]["type"] == "object"
        assert fn["description"], "工具描述不能为空，模型靠它判断何时使用"


def test_openai_tools_empty_registry():
    assert ToolRegistry().openai_tools() == []


def test_explicit_schema_is_used_verbatim(registry):
    spec = registry.get("calculator")
    props = spec.parameters["properties"]
    assert props["expression"]["type"] == "string"
    assert "description" in props["expression"]
    assert spec.parameters["required"] == ["expression"]


def test_auto_schema_from_signature():
    @tool(name="_auto_schema_probe", description="x")
    def probe(query: str, limit: int = 5) -> str:
        return "{}"

    schema = probe._tool_spec.parameters
    assert schema["properties"]["query"]["type"] == "string"
    assert schema["properties"]["limit"]["type"] == "integer"
    assert schema["properties"]["limit"]["default"] == 5
    assert schema["required"] == ["query"], "有默认值的参数不应进 required"


def test_tool_decorator_sets_effect_read_by_default():
    @tool(name="_effect_probe", description="x")
    def probe() -> str:
        return "{}"

    assert probe._tool_spec.effect == "read"


# ----------------------------------------------------------------------
# 执行（Milestone M4）
# ----------------------------------------------------------------------


def test_execute_valid_returns_str(registry):
    out = registry.execute("calculator", '{"expression": "1+1"}')
    assert isinstance(out, str)
    assert json.loads(out)["result"] == 2


def test_execute_accepts_dict_arguments(registry):
    out = registry.execute("calculator", {"expression": "2*3"})
    assert json.loads(out)["result"] == 6


def test_execute_empty_string_arguments_is_empty_dict(registry):
    """空串按 {} 处理；calculator 缺必填参数，应返回 MissingArguments。"""
    payload = json.loads(registry.execute("calculator", ""))
    assert "MissingArguments" in payload["error"]


def test_execute_non_str_result_is_serialized():
    reg = ToolRegistry()
    _register(reg, "dict_tool", lambda: {"a": 1})
    assert json.loads(reg.execute("dict_tool", "{}")) == {"a": 1}


# ----------------------------------------------------------------------
# 四类错误，一律不抛异常（FR-05 / FR-08 / 能力 A-11）
# ----------------------------------------------------------------------


def test_execute_unknown_tool(registry):
    payload = json.loads(registry.execute("no_such_tool", "{}"))
    assert "UnknownTool" in payload["error"]


def test_execute_invalid_json(registry):
    payload = json.loads(registry.execute("calculator", "{oops"))
    assert "InvalidArgumentsJSON" in payload["error"]


def test_execute_missing_required(registry):
    payload = json.loads(registry.execute("calculator", "{}"))
    assert "MissingArguments" in payload["error"]
    assert "expression" in payload["error"]


def test_execute_unknown_arguments(registry):
    payload = json.loads(
        registry.execute("calculator", '{"expression": "1+1", "extra": 1}')
    )
    assert "UnknownArguments" in payload["error"]


def test_execute_wrong_arguments_type(registry):
    payload = json.loads(registry.execute("calculator", "[1,2]"))
    assert "InvalidArgumentsType" in payload["error"]


def test_execute_tool_raises_is_wrapped():
    reg = ToolRegistry()

    def boom() -> str:
        raise RuntimeError("工具炸了")

    _register(reg, "boom", boom)
    payload = json.loads(reg.execute("boom", "{}"))
    assert "RuntimeError" in payload["error"]
    assert "工具炸了" in payload["error"]


def test_execute_never_raises_even_on_weird_tools():
    reg = ToolRegistry()

    def badder() -> str:
        raise KeyError("x")

    _register(reg, "badder", badder)
    out = reg.execute("badder", "{}")
    assert isinstance(out, str)
    assert "error" in json.loads(out)


# ----------------------------------------------------------------------
# 注册表实例隔离
# ----------------------------------------------------------------------


def test_fresh_registry_instances_are_independent():
    a = ToolRegistry()
    b = ToolRegistry()
    _register(a, "only_in_a", lambda: "{}")

    assert "only_in_a" in a.names()
    assert "only_in_a" not in b.names()


def test_get_returns_none_for_unknown(registry):
    assert registry.get("nope") is None


def test_names_lists_registered_tools(registry):
    names = set(registry.names())
    # 用「包含」而非「相等」：后续每加一个工具（阶段五的旅游工具）不必回头改这条测试，
    # 但核心工具一旦丢失会立刻报错。
    assert {"search", "fetch", "calculator", "get_current_time"} <= names
    assert names == set(registry.names()), "names() 不应有重复项"
    assert len(names) == len(registry.specs())
