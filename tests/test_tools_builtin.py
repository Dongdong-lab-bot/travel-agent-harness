"""内置工具：计算结果正确性 + calculator 的安全性（绝不能变成代码执行入口）。"""

from __future__ import annotations

import json

from agent_harness.tools.builtin import calculator, get_current_time


def _load(out: str) -> dict:
    return json.loads(out)


# ----------------------------------------------------------------------
# calculator
# ----------------------------------------------------------------------


def test_calculator_basic():
    assert _load(calculator("(600+300)*2+1200"))["result"] == 3000


def test_calculator_float():
    assert _load(calculator("10/4"))["result"] == 2.5


def test_calculator_power_and_mod():
    assert _load(calculator("2**10"))["result"] == 1024
    assert _load(calculator("10%3"))["result"] == 1


def test_calculator_unary_minus():
    assert _load(calculator("-5+8"))["result"] == 3


def test_calculator_rejects_code_injection():
    """AST 白名单：任何函数调用/属性访问都必须被拒绝。"""
    payload = _load(calculator("__import__('os').system('echo hacked')"))
    assert "error" in payload


def test_calculator_rejects_names():
    assert "error" in _load(calculator("open('x')"))


def test_calculator_div_zero():
    assert "error" in _load(calculator("1/0"))


def test_calculator_empty_expression():
    assert "error" in _load(calculator("   "))


def test_calculator_garbage():
    assert "error" in _load(calculator("1 +"))


def test_calculator_result_is_json_with_expression():
    payload = _load(calculator("1+1"))
    assert payload["expression"] == "1+1"
    assert payload["result"] == 2


# ----------------------------------------------------------------------
# get_current_time
# ----------------------------------------------------------------------


def test_get_current_time_default_timezone():
    payload = _load(get_current_time())
    assert payload["timezone"] == "Asia/Shanghai"
    assert payload["utc_offset_hours"] == 8


def test_get_current_time_has_readable_fields():
    payload = _load(get_current_time("Asia/Tokyo"))
    for key in ("timezone", "iso", "human", "weekday"):
        assert key in payload, f"缺少字段 {key}"
    assert payload["utc_offset_hours"] == 9


def test_get_current_time_unknown_timezone_returns_supported_list():
    payload = _load(get_current_time("Mars/Olympus"))
    assert "error" in payload
    assert payload["supported"], "应回传支持列表，让模型能自我纠正"


def test_get_current_time_blank_falls_back_to_default():
    assert _load(get_current_time("  "))["timezone"] == "Asia/Shanghai"


# ----------------------------------------------------------------------
# 注册进默认注册表
# ----------------------------------------------------------------------


def test_builtin_tools_registered(registry):
    names = set(registry.names())
    assert {"calculator", "get_current_time"} <= names
    for name in ("calculator", "get_current_time"):
        assert registry.get(name).effect == "read", "内置工具都是只读工具"
