"""把模型误输出到正文里的 DSML 工具调用标记收回来 / 清干净。

## 为什么需要它

DeepSeek 工具调用走原生 ``tool_calls`` 字段，正常情况下 ``content`` 里只有文字。
但实测在 ``tool_choice="none"`` 的强制收尾轮（以及个别模型抽风时），模型会把
工具调用写成**文本标记**塞进正文：

    <｜｜DSML｜｜ calls>
    <｜｜DSML｜｜ invoke name="search">
    <｜｜DSML｜｜ parameter name="query" string="true">珠海长隆 水上乐园</｜｜DSML｜｜ parameter>
    </｜｜DSML｜｜ invoke>
    </｜｜DSML｜｜ calls>

不处理的话：``tool_calls`` 是空的 → harness 把它当成最终答案 → 用户看到一屏乱码，
而正文里想调的工具一个都没跑（2026-12-24 实测，12 步耗尽后的收尾轮）。

所以这里做两件事：

1. ``extract()``：把完整标记解析回真正的 :class:`ToolCall`，正文删掉标记 ——
   模型想调的工具照常执行，用户一个字都看不到标记；
2. ``strip()``：只删标记（含被截断的残缺块），给收尾路径与兜底用。

标记的括号可能是全角 ``｜`` 也可能是半角 ``|``，开闭标签都可能带空格，统一按
``<[｜|]+DSML[｜|]+ ...>`` 宽松匹配。
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

from agent_harness.models import ToolCall

__all__ = ["extract", "strip", "had_markup"]

#: 标记前缀：``<｜｜DSML｜｜`` / ``<｜DSML｜>`` / ``</｜｜DSML｜｜`` 等写法都认。
_MARK = r"<\s*/?\s*[|｜]+\s*DSML\s*[|｜]+\s*"
_MARK_RE = re.compile(_MARK, re.I)

_CALLS_BLOCK = re.compile(_MARK + r"calls\s*>.*?" + _MARK + r"calls\s*>", re.S | re.I)
_INVOKE_BLOCK = re.compile(
    _MARK + r"invoke\b([^>]*)>(.*?)" + _MARK + r"invoke\s*>", re.S | re.I
)
_PARAM_BLOCK = re.compile(
    _MARK + r"parameter\b([^>]*)>(.*?)" + _MARK + r"parameter\s*>", re.S | re.I
)
_ANY_TAG = re.compile(_MARK + r"[^>]*>", re.I)
_NAME_ATTR = re.compile(r'name\s*=\s*"([^"]*)"', re.I)
_STRING_ATTR = re.compile(r'string\s*=\s*"(true|false)"', re.I)


def had_markup(text: Any) -> bool:
    """这段文字里有没有 DSML 标记（不是只出现 ``DSML`` 四个字母）。"""
    return isinstance(text, str) and bool(_MARK_RE.search(text))


def _parse_value(raw: str, is_string: bool) -> Any:
    if is_string:
        return raw
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return raw.strip()


def _parse_invoke(attrs: str, body: str) -> ToolCall | None:
    match = _NAME_ATTR.search(attrs or "")
    if not match:
        return None
    name = match.group(1).strip()
    if not name:
        return None
    args: dict[str, Any] = {}
    for param in _PARAM_BLOCK.finditer(body or ""):
        p_attrs, p_body = param.group(1), param.group(2)
        key_match = _NAME_ATTR.search(p_attrs)
        if not key_match:
            continue
        key = key_match.group(1).strip()
        if not key:
            continue
        s_match = _STRING_ATTR.search(p_attrs)
        is_string = (s_match.group(1).lower() != "false") if s_match else True
        args[key] = _parse_value(p_body, is_string)
    return ToolCall(
        id=f"call_dsml_{uuid.uuid4().hex[:16]}",
        name=name,
        arguments=json.dumps(args, ensure_ascii=False),
    )


def _strip_text(text: str) -> str:
    cleaned = _CALLS_BLOCK.sub("", text)
    cleaned = _INVOKE_BLOCK.sub("", cleaned)
    # 完整块都摘掉后还剩标记 = 残缺块（生成到一半被 max_tokens 截断，或标签没闭合）：
    # 从第一处残留标记起整段丢掉，留着只会把半截标签和参数名当正文显示出来。
    leftover = _MARK_RE.search(cleaned)
    if leftover:
        cleaned = cleaned[: leftover.start()]
    cleaned = _ANY_TAG.sub("", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def extract(text: Any) -> tuple[str, list[ToolCall]]:
    """返回 ``(清理后的正文, 解析出的工具调用)``。非字符串原样返回。"""
    if not isinstance(text, str) or not had_markup(text):
        return text, []
    calls: list[ToolCall] = []
    for match in _INVOKE_BLOCK.finditer(text):
        call = _parse_invoke(match.group(1), match.group(2))
        if call is not None:
            calls.append(call)
    return _strip_text(text), calls


def strip(text: Any) -> str:
    """只删掉 DSML 标记（不解析调用）。非字符串按空串处理。"""
    if not isinstance(text, str):
        return ""
    if not had_markup(text):
        return text
    return _strip_text(text)
