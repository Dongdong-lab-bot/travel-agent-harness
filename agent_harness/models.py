"""数据契约的唯一真源。

本模块每个 ``to_dict()`` 的产出都必须与 ``docs/数据契约.md`` 严格一致。
三条铁律（任何一条写错，接口都会直接 400 或让循环跑飞）：

  铁律 1：``ToolCall.arguments`` 恒为**原始 JSON 字符串**。
          绝不在 ``to_dict()`` 里再 ``json.dumps`` 一次 —— 二次序列化会让模型
          看到一层转义乱码。

  铁律 2：assistant 消息带工具调用且没有文本时，``content`` 必须是显式 ``None``
          （不是空字符串，也不是省略该键），且 ``tool_calls`` 键必须存在。

  铁律 3：**最终答案的 assistant 消息必须省略 ``tool_calls`` 键**。
          这正是 Agent Loop 终止条件①（模型不再要工具）的判定依据；
          误带上该键会导致死循环。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Optional

__all__ = ["ToolCall", "Message", "LLMResponse", "ToolResult"]

ROLE_SYSTEM = "system"
ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"
ROLE_TOOL = "tool"
VALID_ROLES = frozenset({ROLE_SYSTEM, ROLE_USER, ROLE_ASSISTANT, ROLE_TOOL})


@dataclass
class ToolCall:
    """模型发起的一次工具调用申请。

    ``arguments`` 保存的是 API 原样返回的 JSON **字符串**，不做任何加工。
    """

    id: str
    name: str
    arguments: str = "{}"
    type: str = "function"

    def to_dict(self) -> dict:
        """产出可直接放进请求体的结构（铁律 1：arguments 原样透传）。"""
        return {
            "id": self.id,
            "type": self.type,
            "function": {"name": self.name, "arguments": self.arguments},
        }

    def parsed_arguments(self) -> dict:
        """防御式解析参数。

        只用于死循环检测的签名计算；真正执行时仍把原始字符串交给
        ``ToolRegistry.execute()``，由它负责把非法 JSON 变成模型可见的错误 JSON。
        """
        raw = self.arguments
        # 情形三：已经是 dict（防御性——正常构造不会出现）
        if isinstance(raw, dict):
            return raw
        # 情形一：空串 / None / 纯空白
        if not isinstance(raw, str) or not raw.strip():
            return {}
        # 情形二：非法 JSON
        try:
            obj = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}
        return obj if isinstance(obj, dict) else {}

    @classmethod
    def from_api(cls, item: dict) -> "ToolCall":
        """从 API 响应里的 tool_calls[] 元素构造。"""
        fn = item.get("function") or {}
        args = fn.get("arguments")
        if not isinstance(args, str):
            # 极少数实现会直接给 dict；统一收敛为字符串，保证 downstream 一致
            args = json.dumps(args if args is not None else {}, ensure_ascii=False)
        return cls(
            id=item.get("id") or "",
            name=fn.get("name") or "",
            arguments=args,
            type=item.get("type") or "function",
        )


@dataclass
class Message:
    """对话记录本里的一条消息。"""

    role: str
    content: Optional[str] = None
    tool_calls: Optional[list[ToolCall]] = None
    tool_call_id: Optional[str] = None

    # ---------- 便捷构造 ----------

    @classmethod
    def system(cls, content: str) -> "Message":
        return cls(role=ROLE_SYSTEM, content=content)

    @classmethod
    def user(cls, content: str) -> "Message":
        return cls(role=ROLE_USER, content=content)

    @classmethod
    def assistant(
        cls, content: Optional[str], tool_calls: Optional[list[ToolCall]] = None
    ) -> "Message":
        return cls(
            role=ROLE_ASSISTANT,
            content=content,
            tool_calls=list(tool_calls) if tool_calls else None,
        )

    @classmethod
    def tool(cls, tool_call_id: str, content: str) -> "Message":
        return cls(role=ROLE_TOOL, content=content, tool_call_id=tool_call_id)

    # ---------- 序列化 ----------

    def to_dict(self) -> dict:
        """产出可直接进 payload 的 dict。三种 role 各有精确规则。"""
        if self.role == ROLE_TOOL:
            # 铁律 2 的延伸：tool 消息必须带 tool_call_id，content 必须是字符串
            return {
                "role": ROLE_TOOL,
                "tool_call_id": self.tool_call_id,
                "content": self.content if self.content is not None else "",
            }

        if self.role == ROLE_ASSISTANT:
            out: dict = {"role": ROLE_ASSISTANT, "content": self.content}
            # 铁律 2 / 3：仅在"确实有工具调用"时才写这个键
            if self.tool_calls:
                out["tool_calls"] = [tc.to_dict() for tc in self.tool_calls]
            return out

        # system / user
        return {"role": self.role, "content": self.content or ""}

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)


@dataclass
class LLMResponse:
    """对一次 ``/chat/completions`` 响应的归一化结果。"""

    content: Optional[str] = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: Optional[str] = None
    usage: Optional[dict] = None
    reasoning_content: Optional[str] = None
    warning: Optional[str] = None
    #: 这次往返的真实耗时（毫秒），由 harness 在 ``_call_llm`` 里填。
    #: 不放进 ``from_api``：它是**客户端侧的观测值**，不是 API 返回的字段。
    elapsed_ms: int = 0

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)

    def to_assistant_message(self) -> Message:
        """转成要回填进 messages 的 assistant 消息。

        注意：这里必须把 tool_calls 一起带上，否则下一轮模型对不上号。
        """
        return Message.assistant(self.content, self.tool_calls or None)

    @classmethod
    def from_api(cls, data: dict) -> "LLMResponse":
        """从 API 响应体归一化。"""
        choices = data.get("choices") or []
        if not choices:
            return cls(content=None, warning="响应中没有 choices 字段")

        choice = choices[0] or {}
        msg = choice.get("message") or {}
        finish_reason = choice.get("finish_reason")

        tool_calls = [ToolCall.from_api(tc) for tc in (msg.get("tool_calls") or [])]
        content = msg.get("content")

        # 模型偶尔把工具调用写成 DSML 文本标记塞进正文（实测在强制收尾轮）。
        # 不处理就会当最终答案直接展示给用户 —— 解析回真正的 tool_calls，正文删干净。
        if isinstance(content, str) and "DSML" in content.upper():
            from agent_harness import dsml

            if dsml.had_markup(content):
                content, leaked = dsml.extract(content)
                if leaked and not tool_calls:
                    tool_calls = leaked
                if not content.strip():
                    content = None

        warning = None
        if finish_reason == "length":
            warning = (
                "响应被 max_tokens 截断（finish_reason=length），tool_calls 可能不完整，"
                "建议调大 AGENT_MAX_TOKENS。"
            )

        return cls(
            content=content,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=data.get("usage"),
            reasoning_content=msg.get("reasoning_content"),
            warning=warning,
        )


@dataclass
class ToolResult:
    """一次工具执行的结果（harness 内部使用，同时是事件 payload 的形状）。"""

    name: str
    tool_call_id: str
    content: str
    is_error: bool = False
    elapsed_ms: int = 0

    def to_tool_message(self) -> Message:
        return Message.tool(self.tool_call_id, self.content)

    def to_event_payload(self) -> dict:
        return {
            "name": self.name,
            "tool_call_id": self.tool_call_id,
            "content": self.content,
            "is_error": self.is_error,
            "elapsed_ms": self.elapsed_ms,
        }
