"""Agent Harness —— 本项目的主体。

这就是课程 PPT 第 5 页那段伪代码的完整实现::

    messages = [system] + [user]
    for step in 1..max_steps:
        resp = call_llm(messages, tools)
        messages.append(resp.message)
        if not resp.tool_calls:
            return resp.content            # 终止条件①：模型不再要工具
        for call in resp.tool_calls:
            result = execute_tool(call.name, parse(call.arguments))
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
    else:
        return force_final_answer()        # 终止条件②：达到 max_steps

**三处最容易翻车的地方**（都在下面处理了，并有测试守住）：

1. 死循环检测命中时，**仍然要为那个 tool_call 回填一条 ``role=tool`` 消息**。
   跳过执行不等于可以少一条消息 —— 少一条就破坏了"每个 tool_call 恰好一条
   tool 消息"的不变式，下一轮请求会直接 400。
2. 消息裁剪**只替换 content，绝不删除消息**。原因同上。
3. 强制收尾用 ``tools`` + ``tool_choice="none"``，而不是整个去掉 tools。
   另外注意：``LLMClient._build_body`` 只在带 tools 时才写 ``tool_choice``，
   所以这里必须把 tools 一起传，否则 ``tool_choice`` 会被静默丢弃。

事件（``Event``）定义在 ``events.py``，与 TraceLogger / jsonl 落盘同住。
本模块通过 ``EventBus`` 分发事件：既可直接传一个回调，也可传整个总线。
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable, Optional

from agent_harness.config import Config
from agent_harness.events import Event, EventBus
from agent_harness.models import (
    ROLE_TOOL,
    ROLE_USER,
    LLMResponse,
    Message,
    ToolCall,
    ToolResult,
)
from agent_harness.prompts import VACATION_SYSTEM_PROMPT
from agent_harness.registry import ToolRegistry

__all__ = ["AgentHarness", "MEMORY_CHAR_BUDGET"]

logger = logging.getLogger(__name__)

#: messages 序列化后的字符预算；超过就压缩较早的工具结果
MEMORY_CHAR_BUDGET = 24000

#: 压缩后替换进 content 的提示里，保留多少字符原文
_COMPACT_PREVIEW_CHARS = 200

#: 死循环检测命中时，回填给模型的提示（它同时也是"这条 tool_call 的结果"）
_LOOP_REMINDER = json.dumps(
    {
        "error": "LoopDetected",
        "hint": "你已经用完全相同的参数调用过这个工具了，请换一个策略或直接给出结论。",
    },
    ensure_ascii=False,
)


class AgentHarness:
    """把 LLM、工具注册表、消息与循环规则组装起来。"""

    def __init__(
        self,
        llm: Any,
        registry: ToolRegistry,
        config: Config,
        *,
        system_prompt: str = VACATION_SYSTEM_PROMPT,
        bus: Optional[EventBus] = None,
        emitter: Optional[Callable[[Event], None]] = None,
        memory_char_budget: int = MEMORY_CHAR_BUDGET,
    ) -> None:
        self.llm = llm
        self.registry = registry
        self.config = config
        self.system_prompt = system_prompt
        self.memory_char_budget = memory_char_budget

        self.messages: list[Message] = [Message.system(system_prompt)]
        self.events: list[Event] = []
        self.bus = bus if bus is not None else EventBus()
        if emitter is not None:
            # 兼容老写法：单回调等价于一个订阅者
            self.bus.subscribe(emitter)
        self._call_counts: dict[str, int] = {}

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------

    def reset(self) -> None:
        """清空对话历史（保留 system prompt），用于开启新一轮会话。"""
        self.messages = [Message.system(self.system_prompt)]
        self.events = []
        self._call_counts = {}

    def load_messages(self, messages: list[Message]) -> None:
        """用历史消息恢复上下文（``--resume`` 用）。

        规则：
        - 传入的列表若首条是 system，则用**本项目当前的** system prompt 替换它
          （配置可能变过，不能沿用旧 prompt）；
        - 若首条不是 system，则在前面补一条当前 system prompt；
        - 不做删除、不截断：恢复的 messages 必须与存盘时逐字段一致，
          否则 tool_calls / tool_call_id 配对会断裂。
        """
        restored = list(messages)
        if restored and restored[0].role == "system":
            restored[0] = Message.system(self.system_prompt)
        else:
            restored.insert(0, Message.system(self.system_prompt))

        self.messages = restored
        self.events = []
        self._call_counts = {}

    def run(self, user_input: str) -> str:
        """跑完一轮完整问答，返回最终答案文本。"""
        self.messages.append(Message.user(user_input))

        for step in range(1, self.config.max_steps + 1):
            self._emit("step_start", step)

            response = self._call_llm(step)
            self.messages.append(response.to_assistant_message())
            self._emit(
                "llm_response",
                step,
                {
                    "content": response.content,
                    "n_tool_calls": len(response.tool_calls),
                    "finish_reason": response.finish_reason,
                    "usage": response.usage,
                    "warning": response.warning,
                },
            )

            # 终止条件①：模型不再要求调用工具
            if not response.has_tool_calls:
                self._emit(
                    "final_answer",
                    step,
                    {"content": response.content, "forced": False},
                )
                return response.content or ""

            step_has_loop = False
            for call in response.tool_calls:
                signature = self._signature(call)
                self._call_counts[signature] = self._call_counts.get(signature, 0) + 1

                if self._call_counts[signature] > self.config.max_repeats:
                    # 命中死循环：不执行，但**必须**回填一条 tool 消息维持配对
                    self.messages.append(Message.tool(call.id, _LOOP_REMINDER))
                    self._emit(
                        "loop_detected",
                        step,
                        {
                            "name": call.name,
                            "arguments": call.arguments,
                            "count": self._call_counts[signature],
                        },
                    )
                    step_has_loop = True
                    continue

                result = self._execute_one(call)
                self.messages.append(result.to_tool_message())
                self._emit("tool_result", step, result.to_event_payload())

            if step_has_loop:
                return self._force_final_answer(step)

            self._shrink_messages()

        # 终止条件②：达到 max_steps
        self._emit("max_steps_reached", self.config.max_steps)
        return self._force_final_answer(self.config.max_steps)

    # ------------------------------------------------------------------
    # 内部：调模型
    # ------------------------------------------------------------------

    def _call_llm(self, step: int) -> LLMResponse:
        try:
            response = self.llm.chat(
                self.messages,
                tools=self.registry.openai_tools(),
                tool_choice="auto",
            )
        except Exception as exc:  # noqa: BLE001
            self._emit("error", step, {"message": f"{type(exc).__name__}: {exc}"})
            raise

        if response.warning:
            logger.warning(response.warning)
        return response

    def _force_final_answer(self, step: int) -> str:
        """去掉工具调用的可能，强行让模型给出一个收尾答案。"""
        try:
            response = self.llm.chat(
                self.messages,
                tools=self.registry.openai_tools(),
                tool_choice="none",
            )
        except Exception as exc:  # noqa: BLE001
            self._emit("error", step, {"message": f"{type(exc).__name__}: {exc}"})
            raise

        if response.tool_calls:
            # tool_choice="none" 时理论上不会发生；真发生就只保留文本，
            # 避免在 messages 里留下一条没有回填结果的 tool_calls。
            self._emit(
                "error",
                step,
                {"message": "强制收尾时模型仍返回了 tool_calls，已丢弃其调用部分。"},
            )
            message = Message.assistant(response.content)
        else:
            message = response.to_assistant_message()

        self.messages.append(message)
        self._emit(
            "final_answer", step, {"content": response.content, "forced": True}
        )
        return response.content or ""

    # ------------------------------------------------------------------
    # 内部：执行工具
    # ------------------------------------------------------------------

    def _execute_one(self, call: ToolCall) -> ToolResult:
        started = time.perf_counter()
        try:
            content = self.registry.execute(call.name, call.arguments)
        except Exception as exc:  # noqa: BLE001 —— 双保险，正常路径不会走到
            content = json.dumps(
                {"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False
            )
        elapsed_ms = int((time.perf_counter() - started) * 1000)

        return ToolResult(
            name=call.name,
            tool_call_id=call.id,  # 原样赋值，杜绝任何字符串加工
            content=content,
            is_error=_is_error_payload(content),
            elapsed_ms=elapsed_ms,
        )

    def _signature(self, call: ToolCall) -> str:
        """死循环检测用的调用指纹。

        必须用 canonical JSON（排序键 + 去空白），否则模型只要换个键序
        就能绕过检测。
        """
        canonical = json.dumps(
            call.parsed_arguments(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return f"{call.name}:{canonical}"

    # ------------------------------------------------------------------
    # 内部：消息裁剪
    # ------------------------------------------------------------------

    def _estimate_chars(self) -> int:
        total = 0
        for message in self.messages:
            total += len(json.dumps(message.to_dict(), ensure_ascii=False))
        return total

    def _keep_from_index(self, rounds: int = 2) -> int:
        """最近 ``rounds`` 轮对话的起始下标；这个下标之后的消息保持完整。"""
        user_positions = [
            i for i, m in enumerate(self.messages) if m.role == ROLE_USER
        ]
        if len(user_positions) <= rounds:
            return 1  # 只剩 system 需要保护
        return user_positions[-rounds]

    def _shrink_messages(self) -> None:
        """压缩**较早**的工具结果。只改 content，绝不删除消息。"""
        if self._estimate_chars() <= self.memory_char_budget:
            return

        keep_from = self._keep_from_index(2)
        for message in self.messages[1:keep_from]:
            if (
                message.role == ROLE_TOOL
                and message.content
                and len(message.content) > _COMPACT_PREVIEW_CHARS
            ):
                message.content = json.dumps(
                    {
                        "compacted": True,
                        "note": "earlier tool result truncated to save context",
                        "preview": message.content[:_COMPACT_PREVIEW_CHARS],
                    },
                    ensure_ascii=False,
                )

    # ------------------------------------------------------------------
    # 内部：事件
    # ------------------------------------------------------------------

    def _emit(self, event_type: str, step: int, payload: Optional[dict] = None) -> None:
        event = Event(type=event_type, step=step, payload=payload or {})
        self.events.append(event)
        self.bus.emit(event)


def _is_error_payload(content: str) -> bool:
    """判断工具返回是否是一个错误。

    只在"能解析成带 ``error`` 键的 dict"时才算错误 ——
    这样工具返回的 Markdown 正文或正常 JSON 结果不会被误判。
    """
    try:
        obj = json.loads(content)
    except (json.JSONDecodeError, TypeError, ValueError):
        return False
    return isinstance(obj, dict) and "error" in obj
