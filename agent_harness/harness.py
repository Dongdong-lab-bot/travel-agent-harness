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
    ROLE_ASSISTANT,
    ROLE_TOOL,
    ROLE_USER,
    LLMResponse,
    Message,
    ToolCall,
    ToolResult,
)
from agent_harness import dsml, photo_budget, photo_refs, photo_shown, tool_cache
from agent_harness.prompts import VACATION_SYSTEM_PROMPT, prompt_for_turn
from agent_harness.registry import ToolRegistry

__all__ = ["AgentHarness", "MEMORY_CHAR_BUDGET"]

logger = logging.getLogger(__name__)

#: messages 序列化后的字符预算；超过就压缩较早的工具结果
MEMORY_CHAR_BUDGET = 24000

#: 压缩后替换进 content 的提示里，保留多少字符原文
_COMPACT_PREVIEW_CHARS = 200

#: 正文里只剩模型误输出的工具调用标记（DSML）时，给用户的兜底说明。
#: 宁可说"没查全"，也不能把一屏标记发给用户或回一个空气泡。
_DSML_EMPTY_FALLBACK = (
    "小游这次没能把资料查全，先不给你编答案。"
    "可以补充一下日期、预算或具体想去的地方，小游再帮你查一次。"
)

#: 强制收尾（步数用完 / 命中死循环）时模型仍想调工具：不执行，回一句实话。
_FORCE_FINAL_FALLBACK = (
    "这个问题查到的信息还不够完整，小游先不下结论。"
    "可以补一句更具体的条件（比如日期、人数或想去的景点），小游再帮你接着查。"
)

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
        #: 不带画像的原始 prompt。``set_persona`` 反复调用时都从这里重新拼，
        #: 否则上一轮的画像段会越叠越长。
        self._base_prompt = system_prompt
        self.memory_char_budget = memory_char_budget

        self.messages: list[Message] = [Message.system(system_prompt)]
        self.events: list[Event] = []
        self.bus = bus if bus is not None else EventBus()
        if emitter is not None:
            # 兼容老写法：单回调等价于一个订阅者
            self.bus.subscribe(emitter)
        self._call_counts: dict[str, int] = {}

        #: 外部注入的停止判断（serve 层用：用户点了"停止"）。
        #: 在模型与工具调用前后检查，中断时回滚这一轮未配对的消息。
        self.should_stop: Optional[Callable[[], bool]] = None

        #: 本会话的"看过哪些图"种子（Web 层注入：读 ``shown_photos`` 表里
        #: conversation_id 等于当前会话的记录）。CLI 与测试不注入，去重就只按
        #: 当前会话的历史正文算 —— 与改造前一致。**每个聊天的图片互相独立**
        #: （2026-12-18 用户定），新开聊天不继承旧聊天的去重状态。
        #: **用回调而不是直接 import app.store**：harness 不该依赖应用层，
        #: 而 store 是"用户维度"的，只有 serve 层知道 user_id。
        self.photo_seed: Optional[Callable[[], list[dict]]] = None

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------

    def reset(self) -> None:
        """清空对话历史（保留 system prompt），用于开启新一轮会话。"""
        self.messages = [Message.system(self.system_prompt)]
        self.events = []
        self._call_counts = {}

    def set_persona(self, block: str) -> None:
        """把画像/记忆段拼到 system prompt 末尾（契约 9「注入」）。

        每轮开跑前调一次，**不缓存**：用户刚在 /me 删掉的记忆，下一轮就必须
        不再生效。已经开跑的轮次不受影响（system prompt 在 run 开始时定下）。
        """
        block = (block or "").strip()
        self.system_prompt = (
            f"{self._base_prompt}\n\n{block}" if block else self._base_prompt
        )
        if self.messages and self.messages[0].role == "system":
            self.messages[0] = Message.system(self.system_prompt)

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
        # 一轮 = 一次用户提问到最终答案。配图额度挂在这里，**不是**挂在单次工具
        # 调用上：模型一轮里可能调两三次 ``spot_photos``，按次限 5 实际能贴 15 张。
        # 放在 run() 而不是请求处理那一侧，是因为 Web 服务在新线程里跑本方法，
        # 新线程不继承调用方的 contextvars。
        photo_budget.begin()
        # 配图去重也挂在一轮上，但口径与额度相反：**只有历史回答正文里出现过的
        # 图才算"看过"**。所以这里从 messages 重新种入，而不是沿用上一轮工具
        # 返回时记下的东西 —— 模型漏抄那行 markdown 时，用户其实没看到图，下一轮
        # 就该重新给（2026-11-16 的「没有看到图片」就是这个口径错了）。
        photo_shown.begin(self._recent_history(), extra=self._photo_seed_rows())
        # 同一轮里重复的 search / poi_info 直接命中缓存，不再重复联网。
        tool_cache.begin()
        previous = list(self.messages) if self.should_stop else None
        try:
            if self._base_prompt == VACATION_SYSTEM_PROMPT:
                persona = self.system_prompt[len(self._base_prompt):]
                self.messages[0] = Message.system(prompt_for_turn(user_input) + persona)
            return self._run_turn(user_input)
        finally:
            if self._base_prompt == VACATION_SYSTEM_PROMPT:
                self.messages[0] = Message.system(self.system_prompt)
            if previous is not None and self.should_stop and self.should_stop():
                self.messages = previous
            # **必须收尾**：额度是 contextvar，同一线程里下一轮会沿用同一个上下文。
            # 不清掉，"上一轮用掉了 5 张"会变成"这一轮一开始就没额度"。
            photo_budget.end()
            # 展示记录也不需要提交：下一轮会从 messages 重新种入。
            photo_shown.end()
            tool_cache.end()

    def _stopped(self, step: int) -> bool:
        if self.should_stop and self.should_stop():
            self._emit("error", step, {"message": "用户停止", "stopped": True})
            return True
        return False

    def _run_turn(self, user_input: str) -> str:
        # 本轮追加的消息从这里开始；最后清理假图链时只碰本轮 assistant 文本。
        turn_start = len(self.messages)
        self.messages.append(Message.user(user_input))
        photo_retry_used = False

        for step in range(1, self.config.max_steps + 1):
            if self._stopped(step):
                return ""

            self._emit("step_start", step)

            response = self._call_llm(step)
            if self._stopped(step):
                return ""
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
                    # 思考时长（契约 7.1）：只有这里知道 LLM 往返的真实耗时。
                    # 用事件时间戳相减会把排队与调度算进去。
                    "llm_ms": int(getattr(response, "elapsed_ms", 0) or 0),
                },
            )

            # 终止条件①：模型不再要求调用工具
            if not response.has_tool_calls:
                raw_content = response.content or ""
                content = dsml.strip(raw_content)
                if raw_content.strip() and not content.strip():
                    # 正文全是误输出的工具调用标记（可能被截断、解析不出调用）：
                    # 不能把空白当最终答案发出去
                    logger.warning("final content only had DSML markup; using fallback")
                    content = _DSML_EMPTY_FALLBACK
                missing = photo_refs.missing_local_photos(content)
                if missing:
                    # 生成端第一道闸：模型没调工具、却凭历史格式编了本地图链。
                    # 把它当作“还要继续”的回答，给模型一次带纠正提示的重试机会。
                    if not photo_retry_used and step < self.config.max_steps:
                        if self.should_stop is not None and self.should_stop():
                            self._emit("error", step, {"message": "用户停止", "stopped": True})
                            return ""
                        photo_retry_used = True
                        self._emit(
                            "photo_ref_invalid",
                            step,
                            {
                                "missing": missing,
                                "action": "retry",
                                "attempt": 1,
                            },
                        )
                        self.messages.append(Message.user(self._photo_correction(missing)))
                        self._shrink_messages()
                        continue

                    # 重试用完（或已到 max_steps）：不再让模型续写。进入落库兜底：
                    # 把不存在的图链从最终正文及本轮上下文里删干净。
                    cleaned, _ = photo_refs.strip_invalid_local_photos(content)
                    self._emit(
                        "photo_ref_invalid",
                        step,
                        {
                            "missing": missing,
                            "action": "removed",
                            "attempt": 2 if photo_retry_used else 1,
                        },
                    )
                    self._clean_invalid_photo_messages(turn_start)
                    self._emit(
                        "final_answer",
                        step,
                        {
                            "content": cleaned,
                            "forced": False,
                            "photos_sanitized": True,
                        },
                    )
                    return cleaned

                # 重试成功：把刚才那条带假图的 assistant 中间消息也清掉，
                # 否则下一轮（harness 缓存还在）模型会继续模仿它。
                if photo_retry_used:
                    self._clean_invalid_photo_messages(turn_start)
                self._emit(
                    "final_answer",
                    step,
                    {"content": content, "forced": False},
                )
                return content

            step_has_loop = False
            for call in response.tool_calls:
                if self._stopped(step):
                    return ""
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
                if self._stopped(step):
                    return ""
                self.messages.append(result.to_tool_message())
                self._emit("tool_result", step, result.to_event_payload())

            if step_has_loop:
                return self._force_final_answer(step, turn_start)

            self._shrink_messages()

        # 终止条件②：达到 max_steps
        self._emit("max_steps_reached", self.config.max_steps)
        return self._force_final_answer(self.config.max_steps, turn_start)

    # ------------------------------------------------------------------
    # 内部：调模型
    # ------------------------------------------------------------------

    def _call_llm(self, step: int) -> LLMResponse:
        started = time.perf_counter()
        try:
            response = self.llm.chat(
                self.messages,
                tools=self.registry.openai_tools(),
                tool_choice="auto",
            )
        except Exception as exc:  # noqa: BLE001
            self._emit("error", step, {"message": f"{type(exc).__name__}: {exc}"})
            raise

        # 思考时长：把往返耗时挂在响应上，由 ``_run_turn`` 写进事件 payload。
        # 放在这里而不是外面，是因为这里才是"发出去到收回来"的唯一区间。
        response.elapsed_ms = int((time.perf_counter() - started) * 1000)

        if response.warning:
            logger.warning(response.warning)
        return response

    def _photo_correction(self, missing: list[str]) -> str:
        """模型引用不存在的本地图片时追加的纠正提示（本轮内有效）。"""
        shown = "、".join(missing[:10])
        if len(missing) > 10:
            shown += f" 等 {len(missing)} 个"
        return (
            "【图片引用校验未通过】你上一条回答引用了不存在的本地图片："
            f"{shown}。本轮还没有从工具拿到这些图片。请调用 spot_photos 获取对应地点的"
            "真实图片（points 每项写清 region 和 spot，必要时带 parent/count）；"
            "正文里所有 ![名称](/assets/spots/...) 只能**逐字复制本轮 spot_photos "
            "返回的 markdown**，不许自己写、拼接或猜测 16 位哈希文件名。"
            "如果工具拿不到，就如实说没找到或给页面链接，绝对不要再贴这些无效地址。"
        )

    def _clean_invalid_photo_messages(self, turn_start: int) -> None:
        """把本轮 assistant 文本里不存在的本地图链删掉（保留消息和工具配对）。"""
        for message in self.messages[turn_start:]:
            if (
                message.role == ROLE_ASSISTANT
                and not message.tool_calls
                and message.content
            ):
                cleaned, missing = photo_refs.strip_invalid_local_photos(message.content)
                if missing:
                    message.content = cleaned

    def _force_final_answer(self, step: int, turn_start: int = 0) -> str:
        """去掉工具调用的可能，强行让模型给出一个收尾答案。"""
        if self._stopped(step):
            return ""
        try:
            response = self.llm.chat(
                self.messages,
                tools=self.registry.openai_tools(),
                tool_choice="none",
            )
        except Exception as exc:  # noqa: BLE001
            self._emit("error", step, {"message": f"{type(exc).__name__}: {exc}"})
            raise

        if self._stopped(step):
            return ""
        content = dsml.strip(response.content or "")
        if not content.strip():
            # tool_choice="none" 下模型仍想调工具时会把调用写成 DSML 正文，
            # 解析出来已被 from_api 收进 tool_calls（下面丢弃），这里只剩空白
            content = _FORCE_FINAL_FALLBACK
        cleaned, missing = photo_refs.strip_invalid_local_photos(content)
        if missing:
            self._emit(
                "photo_ref_invalid",
                step,
                {"missing": missing, "action": "removed", "attempt": 1},
            )

        if response.tool_calls:
            # tool_choice="none" 时理论上不会发生；真发生就只保留文本，
            # 避免在 messages 里留下一条没有回填结果的 tool_calls。
            self._emit(
                "error",
                step,
                {"message": "强制收尾时模型仍返回了 tool_calls，已丢弃其调用部分。"},
            )
            message = Message.assistant(cleaned)
        else:
            message = response.to_assistant_message()
            message.content = cleaned

        self.messages.append(message)
        # 强制收尾时也要清掉本轮早先那条带假图链的 assistant 消息。
        self._clean_invalid_photo_messages(turn_start)
        self._emit(
            "final_answer",
            step,
            {
                "content": cleaned,
                "forced": True,
                **({"photos_sanitized": True} if missing else {}),
            },
        )
        return cleaned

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

    def _photo_seed_rows(self) -> list[dict]:
        """跨会话的"看过"记录；没注入就返回空（CLI / 单测）。

        **异常吞掉**：读表失败最多是"这一轮跨会话去重不生效"，不该让整轮问答
        500。这也是 serve 层所有附加动作的统一态度。
        """
        provider = getattr(self, "photo_seed", None)
        if not callable(provider):
            return []
        try:
            rows = provider() or []
        except Exception:  # noqa: BLE001
            logger.warning("photo seed failed", exc_info=True)
            return []
        return [row for row in rows if isinstance(row, dict)]

    def _recent_history(self, limit: int = 60) -> list[tuple[str, str]]:
        """给配图去重用的历史快照：``[(role, content), ...]``。

        只保留 assistant 与 tool 两类：

        - assistant 正文决定"哪些图真的出现过"（用户看到的就是这段文字）；
        - tool 正文只用来建立 ``url -> origin`` 映射，供"换一张角度"跳过用。

        条数上限是"最近展示过"的代理指标 —— 会话里没有消息时间戳，而正常会话
        一屏历史也就几十条；更久远的图重复出现并不算问题。
        """
        items: list[tuple[str, str]] = []
        for message in self.messages[-limit:]:
            role = getattr(message, "role", "")
            if role not in ("assistant", "tool"):
                continue
            items.append((role, getattr(message, "content", "") or ""))
        return items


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
