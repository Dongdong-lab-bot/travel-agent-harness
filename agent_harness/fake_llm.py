"""脚本化的 LLM 替身。

作用：让 Agent Loop 在**没有 API Key、没有网络**的情况下被完整测试与演示。

放在包内（而不是 ``tests/``）的原因：``examples/`` 下的演示脚本也要用它。
若放进 ``tests/``，examples 就得反向依赖测试包，既脆弱又反常。

用法::

    llm = FakeLLM()
    llm.push_tool("calculator", {"expression": "(600+300)*2"})
    llm.push_final("总共 1800 元。")

它只依赖 ``models``，与 ``LLMClient.chat`` 保持同签名（duck typing），
因此可以直接塞进 ``AgentHarness(llm=...)``。
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Optional, Union

from agent_harness.models import LLMResponse, Message, ToolCall

__all__ = ["FakeLLM"]

ScriptItem = Union[LLMResponse, Exception]


class FakeLLM:
    """按预设队列逐次返回响应的假模型。"""

    def __init__(
        self,
        script: Optional[Iterable[ScriptItem]] = None,
        *,
        fallback_final: str = "(FakeLLM：脚本已耗尽，直接给出最终答案。)",
    ) -> None:
        self._queue: list[ScriptItem] = list(script or [])
        self.fallback_final = fallback_final
        #: 每次 chat 的请求快照，供测试断言"发给模型的东西对不对"
        self.calls: list[dict] = []
        self._seq = 0

    # ------------------------------------------------------------------
    # 脚本编排
    # ------------------------------------------------------------------

    @classmethod
    def from_script(cls, items: Iterable[ScriptItem]) -> "FakeLLM":
        return cls(items)

    def push(self, item: ScriptItem) -> "FakeLLM":
        """推入一个原始响应（或一个异常实例，用于测试错误路径）。"""
        self._queue.append(item)
        return self

    def push_tool(
        self,
        name: str,
        arguments: Union[dict, str, None] = None,
        *,
        call_id: Optional[str] = None,
    ) -> "FakeLLM":
        """推入一次"模型要求调用工具"的响应。

        ``call_id`` 默认按序号生成确定性 id（``call_01_fake``），
        便于测试断言 ``tool_call_id`` 与调用**精确对应**。
        """
        self._seq += 1
        if call_id is None:
            call_id = f"call_{self._seq:02d}_fake"
        if arguments is None:
            arg_str = "{}"
        elif isinstance(arguments, str):
            arg_str = arguments
        else:
            arg_str = json.dumps(arguments, ensure_ascii=False)
        self._queue.append(
            LLMResponse(
                content=None,
                tool_calls=[ToolCall(id=call_id, name=name, arguments=arg_str)],
                finish_reason="tool_calls",
            )
        )
        return self

    def push_tools(
        self,
        calls: Iterable[tuple[str, Union[dict, str, None]]],
    ) -> "FakeLLM":
        """推入**一轮里同时调用多个工具**的响应（用于验证并行调用逐个回填）。"""
        tool_calls = []
        for name, arguments in calls:
            self._seq += 1
            if arguments is None:
                arg_str = "{}"
            elif isinstance(arguments, str):
                arg_str = arguments
            else:
                arg_str = json.dumps(arguments, ensure_ascii=False)
            tool_calls.append(
                ToolCall(
                    id=f"call_{self._seq:02d}_fake",
                    name=name,
                    arguments=arg_str,
                )
            )
        self._queue.append(
            LLMResponse(content=None, tool_calls=tool_calls, finish_reason="tool_calls")
        )
        return self

    def push_final(
        self,
        content: str,
        *,
        finish_reason: str = "stop",
        reasoning_content: Optional[str] = None,
        usage: Optional[dict] = None,
        warning: Optional[str] = None,
    ) -> "FakeLLM":
        """推入一条"最终答案"响应（无工具调用，即终止条件①）。"""
        self._queue.append(
            LLMResponse(
                content=content,
                tool_calls=[],
                finish_reason=finish_reason,
                reasoning_content=reasoning_content,
                usage=usage,
                warning=warning,
            )
        )
        return self

    @property
    def remaining(self) -> int:
        return len(self._queue)

    # ------------------------------------------------------------------
    # 与 LLMClient.chat 同签名
    # ------------------------------------------------------------------

    def chat(
        self,
        messages: "Iterable[Message | dict]",
        *,
        tools: Optional[list[dict]] = None,
        tool_choice: Optional[str] = "auto",
        stream: bool = False,
        **overrides: Any,
    ) -> LLMResponse:
        self.calls.append(
            {
                "messages": [
                    m.to_dict() if isinstance(m, Message) else m for m in messages
                ],
                "tools": tools,
                "tool_choice": tool_choice,
                "overrides": overrides,
            }
        )

        if self._queue:
            item = self._queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        # 队列耗尽 -> 默认收敛，避免测试挂死
        return LLMResponse(content=self.fallback_final, tool_calls=[], finish_reason="stop")
