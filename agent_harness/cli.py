"""终端渲染层：把 ``Event`` 变成人看得懂的一屏。

设计要点：

1. **rich 优先，但绝不依赖它**。没装 rich（或指定 ``--no-color``）时自动降级为
   纯文本 —— 因为这个渲染层同时被离线测试使用，而测试不该被迫装一个"漂亮但可缺"的库。
2. **渲染与业务分离**：本模块只消费 ``Event``，不知道工具是什么、模型是谁。
   想换一种展示风格，只改这一个文件。
3. **超长内容必须截断**：工具返回的正文动辄几千字，全打到屏幕上会把
   关键信息（工具名、耗时、是否报错）冲走。这里只显示摘要 + 首几行。
4. **打到终端之前要过一遍"显示安全"翻译**（见 :func:`console_safe`）。
   中文 cmd 是 cp936，有些字符编不出来 —— 不翻译就会看到一屏 ``?``。

所有 ``render_*`` 函数都接受一个 ``out``（默认 ``print``），因此测试可以
注入一个列表收集器来断言输出，不依赖 capsys。
"""

from __future__ import annotations

import json
import shutil
import sys
from typing import Any, Callable, Optional

from agent_harness.events import Event
from agent_harness.models import Message

__all__ = ["Renderer", "make_renderer", "terminal_width", "console_safe"]

#: 工具结果预览的最多行数
_PREVIEW_LINES = 6
#: 单行最多字符数（防止一段超长 JSON 撑爆屏幕）
_PREVIEW_CHARS = 160
#: 工具 arguments 单行最多字符数
_ARGS_CHARS = 200

Writer = Callable[[str], None]

#: 常见"终端编不出"字符的**等价可见写法**。
#:
#: 最要命的是**半角货币符号**（U+00A5）：12306 返回的是半角，模型写金额时
#: 也几乎总是写半角 —— 实测一次真实端到端，最终答案里 24 个半角、0 个全角，
#: 而中文 cmd 编不出半角，整段报价会变成 ``?598``。全角货币符号（U+FFE5）
#: 在 cp936 里是有的，金额一个字不差，所以换掉它。
#:
#: 这张表只是**常见项的快路**，真正的兜底在 :func:`console_safe` 里 ——
#: 表里没列到的字符也会被逐字符检查出来，不会漏网。
#:
#: 注释里刻意用 ``U+XXXX`` 而不是字符本身：本文件要保证在 cp936 下也完全干净
#: （否则一旦有异常打到这些行，回溯信息会在中文 cmd 里变成乱码）。
_CONSOLE_SAFE_MAP: dict[str, str] = {
    "\u00a5": "\uffe5",  # U+00A5 -> U+FFE5（半角 -> 全角货币符号）
    "\u2705": "[OK]",  # U+2705 白色粗勾
    "\u274c": "[NO]",  # U+274C 叉号
    "\u26a0": "[!]",  # U+26A0 警告
    "\ufe0f": "",  # U+FE0F 变体选择符（单独出现没有意义）
    "\u2714": "[v]",  # U+2714 重勾
    "\u2716": "[x]",  # U+2716 重叉
}


def console_safe(text: str, encoding: Optional[str] = None) -> str:
    """把**当前终端编码编不出**的字符换成可见写法。

    为什么要有这一步、又为什么放在渲染层：

    - 单靠"写代码时记得别用"是不可靠的 —— 模型生成的内容、外部接口返回的数据
      都会往里塞字符，我们控制不了；
    - 但**数据与显示要分开**：落盘的会话、事件流、网页前端都是 UTF-8，不该被改；
      只有真正要打到终端时才翻译。所以放在渲染层，不放数据层。

    ``encoding`` 显式传入时按它判断（测试用），否则取 ``sys.stdout.encoding``。

    **翻译是有条件的**：先整体试编码，编得出就原样返回（UTF-8 终端因此一个字符都不动）；
    只有编不出时才逐字符处理 —— 表里有等价写法的用等价写法，没有的退化成 ``?``。
    **绝不因为显示问题把整个答案打断**。
    """
    enc = encoding or getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        text.encode(enc)
        return text  # 快路：目标编码显示得出，一个字符都不用换
    except (UnicodeEncodeError, LookupError):
        pass

    safe: list[str] = []
    for char in text:
        try:
            char.encode(enc)
        except (UnicodeEncodeError, LookupError):
            safe.append(_CONSOLE_SAFE_MAP.get(char, "?"))
        else:
            safe.append(char)
    return "".join(safe)


def terminal_width(default: int = 88) -> int:
    """终端宽度；拿不到时给个保守默认值（测试/重定向场景）。"""
    try:
        width = shutil.get_terminal_size((default, 24)).columns
    except Exception:  # noqa: BLE001
        return default
    return max(60, min(width, 120))


def _truncate_line(text: str, limit: int = _PREVIEW_CHARS) -> str:
    """把可能含换行的超长文本压成一行并截断。"""
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


def _preview_block(text: str, max_lines: int = _PREVIEW_LINES) -> list[str]:
    """取前几行做预览。"""
    lines = [line.rstrip() for line in str(text).splitlines() if line.strip()]
    head = [_truncate_line(line) for line in lines[:max_lines]]
    if len(lines) > max_lines:
        head.append(f"...（还有 {len(lines) - max_lines} 行，已省略）")
    return head or ["（空）"]


def pretty_json(raw: str) -> str:
    """把 arguments JSON 字符串整理成一行紧凑展示；非法 JSON 原样返回。"""
    try:
        obj = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return _truncate_line(raw, _ARGS_CHARS)
    if isinstance(obj, dict) and not obj:
        return "{}"
    compact = json.dumps(obj, ensure_ascii=False)
    return _truncate_line(compact, _ARGS_CHARS)


class Renderer:
    """把事件渲染到终端。``plain=True`` 时完全不使用 rich。"""

    def __init__(
        self,
        *,
        out: Optional[Writer] = None,
        plain: bool = False,
        width: Optional[int] = None,
    ) -> None:
        self._out: Writer = out if out is not None else print
        self.width = width or terminal_width()
        self.plain = plain or not self._rich_available()
        self._console = None
        if not self.plain:
            from rich.console import Console

            self._console = Console(highlight=False, soft_wrap=False)

    # ---------- 基础输出 ----------

    @staticmethod
    def _rich_available() -> bool:
        try:
            import rich  # noqa: F401
        except Exception:  # noqa: BLE001
            return False
        return True

    def write(self, text: str = "") -> None:
        self._out(console_safe(text))

    def _rule(self, title: str = "") -> None:
        if self._console is not None:
            self._console.rule(console_safe(title) if title else None, style="dim")
            return
        if title:
            bar = "-" * max(4, self.width - len(title) - 3)
            self.write(f"--- {title} {bar}"[: self.width])
        else:
            self.write("-" * min(self.width, 68))

    def _panel(self, title: str, body: str, style: str = "green") -> None:
        if self._console is not None:
            from rich.panel import Panel

            self._console.print(
                Panel(
                    console_safe(body),
                    title=console_safe(title),
                    border_style=style,
                    expand=False,
                )
            )
            return
        self._rule(title)
        self.write(body)
        self._rule()

    # ---------- 事件渲染 ----------

    def render(self, event: Event) -> None:
        """事件总入口：按类型分派。未知类型静默忽略（前向兼容）。"""
        handler = getattr(self, f"_on_{event.type}", None)
        if handler is None:
            return
        handler(event)

    def _on_step_start(self, event: Event) -> None:
        self.write()
        self._rule(f"Step {event.step}")

    def _on_llm_response(self, event: Event) -> None:
        payload = event.payload
        n_calls = payload.get("n_tool_calls") or 0
        usage = payload.get("usage") or {}
        tokens = usage.get("total_tokens")
        bits = [f"模型返回：{n_calls} 个工具调用"]
        if payload.get("finish_reason"):
            bits.append(f"finish_reason={payload['finish_reason']}")
        if tokens:
            bits.append(f"tokens={tokens}")
        self.write("  " + " | ".join(bits))
        if payload.get("warning"):
            self.write(f"  [警告] {payload['warning']}")

    def _on_tool_result(self, event: Event) -> None:
        payload = event.payload
        name = payload.get("name") or "?"
        is_error = bool(payload.get("is_error"))
        elapsed = payload.get("elapsed_ms")
        content = payload.get("content") or ""
        mark = "错误" if is_error else "完成"
        suffix = f"（{elapsed} ms）" if elapsed is not None else ""
        self.write(f"  [{mark}] {name} {suffix}  {len(content)} 字符")
        for line in _preview_block(content):
            self.write(f"      {line}")

    def _on_loop_detected(self, event: Event) -> None:
        payload = event.payload
        self.write(
            f"  [死循环] {payload.get('name')} 用相同参数调用了 "
            f"{payload.get('count')} 次，已注入提醒并准备收尾"
        )

    def _on_max_steps_reached(self, event: Event) -> None:
        self.write(f"  [上限] 已达 max_steps={event.step}，强制收尾")

    def _on_error(self, event: Event) -> None:
        self.write(f"  [错误] {event.payload.get('message')}")

    def _on_final_answer(self, event: Event) -> None:
        content = event.payload.get("content") or "（空）"
        forced = bool(event.payload.get("forced"))
        title = "最终答案（强制收尾）" if forced else "最终答案"
        self.write()
        self._panel(title, content, style="green" if not forced else "yellow")

    # ---------- 工具调用预览（在 Step 面板里展示 arguments）----------

    def tool_call_line(self, name: str, arguments: str) -> None:
        self.write(f"  -> 调用 {name}  {pretty_json(arguments)}")

    # ---------- 其他面板 ----------

    def banner(self, model: str, session_id: str, n_tools: int, resumed: bool = False) -> None:
        lines = [
            "旅游 LLM Agent Harness —— 交互式终端",
            f"模型      : {model}",
            f"会话 ID   : {session_id}" + ("（已恢复历史）" if resumed else "（新建）"),
            f"已注册工具: {n_tools} 个",
            "输入问题开始对话；输入 /help 查看命令，/exit 退出。",
        ]
        self._panel("旅游助手", "\n".join(lines), style="cyan")

    def info(self, text: str) -> None:
        self.write(f"[提示] {text}")

    def warn(self, text: str) -> None:
        self.write(f"[警告] {text}")

    def error(self, text: str) -> None:
        self.write(f"[错误] {text}")

    def help_text(self, commands: list[tuple[str, str]]) -> None:
        width = max((len(name) for name, _ in commands), default=8)
        body = "\n".join(f"  {name.ljust(width)}  {desc}" for name, desc in commands)
        self._panel("可用命令", body, style="cyan")

    def tools_table(self, tools: list[tuple[str, str]]) -> None:
        width = max((len(name) for name, _ in tools), default=8)
        body = "\n".join(f"  {name.ljust(width)}  {desc}" for name, desc in tools)
        self._panel(f"已注册工具（{len(tools)}）", body, style="cyan")

    def sessions_table(self, rows: list[tuple[str, str, str]]) -> None:
        if not rows:
            self.info("还没有任何会话记录。")
            return
        body = "\n".join(f"  {sid}  {turns}  {n}" for sid, turns, n in rows)
        self._panel("历史会话（最近在前）", body, style="cyan")

    # ---------- /trace ----------

    def trace(self, messages: list[Message], events: list[Event]) -> None:
        """打印完整 messages（含 role / tool_calls / tool_call_id）与事件序列。"""
        self._rule("完整 messages")
        for index, message in enumerate(messages):
            self.write(self.format_message(index, message))
        self.write()
        self._rule(f"事件序列（{len(events)} 条）")
        for event in events:
            self.write(f"  {event.step:>2}  {event.type}")

    @staticmethod
    def format_message(index: int, message: Message) -> str:
        """一条消息的可读形式（与 API 字段一一对应）。"""
        head = f"[{index}] role={message.role}"
        lines = [head]
        if message.content is not None:
            lines.append(f"      content: {_truncate_line(message.content, 200)}")
        else:
            lines.append("      content: null")
        if message.tool_calls:
            for call in message.tool_calls:
                lines.append(
                    f"      tool_call id={call.id} name={call.name} "
                    f"args={pretty_json(call.arguments)}"
                )
        if message.tool_call_id:
            lines.append(f"      tool_call_id: {message.tool_call_id}")
        return "\n".join(lines)

    def dump_messages(self, messages: list[Message]) -> str:
        """完整 messages 的 JSON 文本（用于 ``/save`` 或粘贴复现）。

        用 ``Message.to_dict()`` —— 即 API 格式，可直接进请求体。
        """
        return json.dumps(
            [m.to_dict() for m in messages], ensure_ascii=False, indent=1
        )


def make_renderer(
    *,
    out: Optional[Writer] = None,
    plain: bool = False,
    width: Optional[int] = None,
) -> Renderer:
    """构造一个渲染器（工厂函数，便于将来换实现）。"""
    return Renderer(out=out, plain=plain, width=width)
