"""Milestone M2：定义至少一个 function tool。

**不需要 API Key。**

运行::

    python examples/m2_tool_schema.py

通过标准：打印出合法的 tool schema JSON，含 name / description / parameters。

这里打印的就是发给模型的 ``tools`` 参数 —— 模型是读了这份"说明书"
才知道自己有哪些工具可用的。
"""

from __future__ import annotations

from _common import fail, ok, show_json, step, title

from agent_harness.tools import build_default_registry


def main() -> int:
    title("M2 定义 function tool")

    registry = build_default_registry()
    tools = registry.openai_tools()

    step(f"已注册 {len(tools)} 个工具：{', '.join(registry.names())}")
    show_json(tools)

    step("校验 schema 是否合法")
    problems: list[str] = []
    for item in tools:
        name = item.get("function", {}).get("name", "?")
        if item.get("type") != "function":
            problems.append(f"{name}: type 必须是 'function'")
        fn = item.get("function") or {}
        for key in ("name", "description", "parameters"):
            if key not in fn:
                problems.append(f"{name}: 缺少 {key}")
        if not fn.get("description"):
            problems.append(f"{name}: description 不能为空（模型靠它判断何时使用）")
        if fn.get("parameters", {}).get("type") != "object":
            problems.append(f"{name}: parameters.type 必须是 'object'")

    if problems:
        for problem in problems:
            print(f"  - {problem}")
        fail("M2 未通过：schema 不合法")
        return 1

    ok("M2 通过：工具 schema 合法（含 name / description / parameters）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
