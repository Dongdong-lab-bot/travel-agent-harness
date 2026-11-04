"""工具注册表。

把「普通 Python 函数」和「给模型看的 JSON Schema」绑在一起：
    - ``@tool`` 装饰器：注册 + 自动生成 schema（可显式覆盖）
    - ``openai_tools()``：产出请求体的 ``tools`` 参数
    - ``execute()``：解析参数 -> 校验 -> 调用 -> 序列化，**永不抛异常**

设计取舍：``execute()`` 把所有失败（未知工具 / JSON 非法 / 缺参数 / 工具内部异常）
统一归一成 ``{"error": "..."}`` 字符串返回，而不是向上抛。这样模型能"看见"错误
并自行换关键词或换工具 —— 这正是需求里的能力 A-11「异常不中断」。
"""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from typing import Any, Callable, Optional

__all__ = ["ToolSpec", "ToolRegistry", "tool", "EFFECT_READ", "EFFECT_WRITE"]

#: 只读工具：查询类，无副作用
EFFECT_READ = "read"
#: 写工具：会产生副作用，需要更严格的授权（本项目暂无，字段保留以对齐能力形态）
EFFECT_WRITE = "write"

_TYPE_MAP: dict[Any, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
}

#: 字符串形式的注解（文件里写了 ``from __future__ import annotations`` 时，
#: 注解不会被求值，取到的是 "int" 这样的字符串）
_TYPE_NAME_MAP: dict[str, str] = {
    "str": "string",
    "int": "integer",
    "float": "number",
    "bool": "boolean",
    "list": "array",
    "dict": "object",
}


def _json_type(annotation: Any) -> str:
    if annotation is inspect.Parameter.empty:
        return "string"
    if isinstance(annotation, str):
        return _TYPE_NAME_MAP.get(annotation.strip(), "string")
    return _TYPE_MAP.get(annotation, "string")


def _err(message: str) -> str:
    """统一的错误形状（见 docs/数据契约.md 第 6 节）。"""
    return json.dumps({"error": message}, ensure_ascii=False)


def _schema_from_signature(fn: Callable[..., Any]) -> dict:
    """兜底：从类型注解生成"最小可用 schema"。

    只在没有显式传 ``parameters`` 时使用。契约要求的高质量 schema
    （逐字段 description、minimum/maximum、enum）无法从注解推断，应显式传。
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {"type": "object", "properties": {}, "required": []}

    properties: dict[str, dict] = {}
    required: list[str] = []
    for pname, param in sig.parameters.items():
        if pname in ("self", "cls"):
            continue
        item: dict = {"type": _json_type(param.annotation)}
        if param.default is inspect.Parameter.empty or param.default is None:
            required.append(pname)
        else:
            item["default"] = param.default
        properties[pname] = item

    return {"type": "object", "properties": properties, "required": required}


@dataclass
class ToolSpec:
    """一个工具的完整描述：函数 + 说明书。"""

    name: str
    description: str
    parameters: dict
    func: Callable[..., Any]
    effect: str = EFFECT_READ

    def to_openai(self) -> dict:
        """产出 OpenAI ``tools`` 数组里的一项。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolRegistry:
    """工具注册表。测试请用 ``build_default_registry()`` 新建实例，避免状态串扰。"""

    def __init__(self) -> None:
        self._specs: dict[str, ToolSpec] = {}

    # ---------- 注册 ----------

    def register(self, spec: ToolSpec) -> None:
        self._specs[spec.name] = spec

    def get(self, name: str) -> Optional[ToolSpec]:
        return self._specs.get(name)

    def names(self) -> list[str]:
        return list(self._specs)

    def specs(self) -> list[ToolSpec]:
        return list(self._specs.values())

    # ---------- 给模型看 ----------

    def openai_tools(self) -> list[dict]:
        return [spec.to_openai() for spec in self._specs.values()]

    # ---------- 执行 ----------

    def execute(self, name: str, arguments: "str | dict") -> str:
        """执行一个工具。**任何情况下都返回字符串，绝不抛异常。**"""
        spec = self._specs.get(name)
        if spec is None:
            return _err(f"UnknownTool: {name}")

        # 1) 反序列化参数
        if isinstance(arguments, str):
            raw = arguments.strip()
            if not raw:
                args: Any = {}
            else:
                try:
                    args = json.loads(raw)
                except (json.JSONDecodeError, ValueError) as exc:
                    return _err(f"InvalidArgumentsJSON: {exc}")
        elif isinstance(arguments, dict):
            args = arguments
        else:
            return _err(f"InvalidArgumentsType: {type(arguments).__name__}")

        if not isinstance(args, dict):
            return _err(
                f"InvalidArgumentsType: expected object, got {type(args).__name__}"
            )

        # 2) 基本校验：必填项 / 多余参数
        schema = spec.parameters or {}
        properties = schema.get("properties") or {}
        required = schema.get("required") or []

        missing = [key for key in required if key not in args]
        if missing:
            return _err(f"MissingArguments: {missing}")

        if properties:
            unknown = [key for key in args if key not in properties]
            if unknown:
                return _err(f"UnknownArguments: {unknown}")

        # 3) 调用（工具内部异常一律包装，不向上抛）
        try:
            output = spec.func(**args)
        except Exception as exc:  # noqa: BLE001 —— 这里就是要兜住一切
            return _err(f"{type(exc).__name__}: {exc}")

        # 4) 统一序列化为字符串
        if isinstance(output, str):
            return output
        try:
            return json.dumps(output, ensure_ascii=False, default=str)
        except (TypeError, ValueError) as exc:
            return _err(f"UnserializableResult: {exc}")


#: 装饰即注册的默认表。仅供 `@tool` 装饰器写入，业务代码不要直接读它。
_DEFAULT_REGISTRY = ToolRegistry()


def tool(
    name: Optional[str] = None,
    description: Optional[str] = None,
    parameters: Optional[dict] = None,
    effect: str = EFFECT_READ,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """把一个函数注册为工具。

    用法::

        @tool(
            name="calculator",
            description="Evaluate a safe arithmetic expression.",
            parameters={...},          # 省略则从类型注解自动生成
        )
        def calculator(expression: str) -> str:
            ...
    """

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        spec = ToolSpec(
            name=name or fn.__name__,
            description=(description or (fn.__doc__ or "")).strip(),
            parameters=(
                parameters if parameters is not None else _schema_from_signature(fn)
            ),
            func=fn,
            effect=effect,
        )
        # 挂到函数上，便于 build_default_registry() 用元数据重建独立注册表
        fn._tool_spec = spec  # type: ignore[attr-defined]
        _DEFAULT_REGISTRY.register(spec)
        return fn

    return decorator
