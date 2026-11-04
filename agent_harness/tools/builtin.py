"""内置工具：用来验证 Agent Loop 能真实跑起来，而不是空转。

正式交付中保留这两个：
    - ``calculator``：PPT 明确提到过的示例工具，也是旅游预算计算的基础
    - ``get_current_time``：能证明工具确实读到了外部世界的信息（当前时间），
      也让"下周末""明天"这类相对时间有确定的解析依据

注意：``calculator`` 使用 **AST 白名单**求值，**严禁 eval()**。
"""

from __future__ import annotations

import ast
import json
import operator
from datetime import datetime, timedelta
from datetime import timezone as _timezone
from typing import Any

from agent_harness.registry import tool

__all__ = ["calculator", "get_current_time"]

_BIN_OPS: dict[type, Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Pow: operator.pow,
    ast.Mod: operator.mod,
    ast.FloorDiv: operator.floordiv,
}
_UNARY_OPS: dict[type, Any] = {ast.UAdd: operator.pos, ast.USub: operator.neg}

# 常见时区的固定 UTC 偏移（小时）。不依赖 zoneinfo 的时区数据库，
# 避免 Windows 上没有 tzdata 时直接报错。
_FIXED_OFFSETS: dict[str, float] = {
    "Asia/Shanghai": 8,
    "Asia/Hong_Kong": 8,
    "Asia/Taipei": 8,
    "Asia/Tokyo": 9,
    "Asia/Seoul": 9,
    "Asia/Singapore": 8,
    "Asia/Bangkok": 7,
    "Asia/Dubai": 4,
    "Asia/Kolkata": 5.5,
    "Europe/London": 0,
    "Europe/Paris": 2,
    "Europe/Berlin": 2,
    "Europe/Moscow": 3,
    "America/New_York": -4,
    "America/Los_Angeles": -7,
    "UTC": 0,
}

_WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def _eval_node(node: ast.AST) -> float:
    """只放行常量、二元运算、一元运算三类节点。"""
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise ValueError(f"unsupported constant: {node.value!r}")
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        return _BIN_OPS[type(node.op)](_eval_node(node.left), _eval_node(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_eval_node(node.operand))
    raise ValueError(f"unsupported expression: {type(node).__name__}")


@tool(
    name="calculator",
    description=(
        "Evaluate a safe arithmetic expression (+, -, *, /, **, %, parentheses). "
        "Use it for budget totals and any number crunching instead of guessing."
    ),
    parameters={
        "type": "object",
        "properties": {
            "expression": {
                "type": "string",
                "description": "arithmetic expression, e.g. '(600+300)*2 + 1200'",
            }
        },
        "required": ["expression"],
    },
)
def calculator(expression: str) -> str:
    """安全计算一个算术表达式，返回 JSON 文本。"""
    if not isinstance(expression, str) or not expression.strip():
        return json.dumps(
            {"error": "CalculatorError: empty expression"}, ensure_ascii=False
        )
    try:
        tree = ast.parse(expression, mode="eval")
        value = _eval_node(tree.body)
    except Exception as exc:  # noqa: BLE001 —— 一律转成错误 JSON，不向上抛
        return json.dumps({"error": f"CalculatorError: {exc}"}, ensure_ascii=False)
    return json.dumps(
        {"expression": expression, "result": value}, ensure_ascii=False
    )


@tool(
    name="get_current_time",
    description=(
        "Get the current date and time in a given time zone. Use it to resolve "
        "relative dates such as 'next weekend' or 'tomorrow', and to check today's "
        "date before planning an itinerary."
    ),
    parameters={
        "type": "object",
        "properties": {
            "timezone": {
                "type": "string",
                "description": "time zone name, e.g. 'Asia/Shanghai'",
                "default": "Asia/Shanghai",
            }
        },
        "required": [],
    },
)
def get_current_time(timezone: str = "Asia/Shanghai") -> str:
    """返回指定时区的当前日期时间，返回 JSON 文本。"""
    if not isinstance(timezone, str) or not timezone.strip():
        timezone = "Asia/Shanghai"
    timezone = timezone.strip()

    offset = _FIXED_OFFSETS.get(timezone)
    if offset is None:
        # 未收录的时区：给出可读的错误 + 已支持的清单，让模型能自我纠正
        return json.dumps(
            {
                "error": f"UnknownTimezone: {timezone}",
                "supported": sorted(_FIXED_OFFSETS),
            },
            ensure_ascii=False,
        )

    now = datetime.now(_timezone.utc) + timedelta(hours=offset)
    return json.dumps(
        {
            "timezone": timezone,
            "iso": now.strftime("%Y-%m-%dT%H:%M:%S"),
            "human": now.strftime("%Y-%m-%d %H:%M"),
            "weekday": _WEEKDAY_CN[now.weekday()],
            "utc_offset_hours": offset,
        },
        ensure_ascii=False,
    )
