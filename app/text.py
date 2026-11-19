"""落库前的文本规整。

**为什么要在后端做，而不是只在前端渲染时兜底**

模型经常把换行写成字面 ``<br>``（提示词要求"每张图单独占一行"，它就用 HTML 换行
来实现）。前端 ``md.js`` 会把 ``<br>`` 摊平成 ``\\n``，看起来没事 —— 但
``messages.content`` 是**原始文本**：导出、飞书/微信转发、搜索结果、以及任何
不走 ``md.js`` 的消费方，看到的都是一排字面的 ``<br>``。

所以规整必须发生在**写库那一刻**，前端保留兜底只作为老数据的兼容层。

**只动换行，不动别的标签**：不认识的标签（``<div>``、``<span>``）一律原样保留。
把它们删掉会把"模型在演示 HTML"这类正常内容吃成空行；而换行标签在旅行回答里
从来不是内容本身。
"""

from __future__ import annotations

import re

__all__ = ["normalize_markdown"]

#: ``<br>`` / ``<br/>`` / ``<br />``，以及被转义过一次的 ``&lt;br&gt;``。
#: 后者是"模型抄了网页源码"或"上一版前端把 ``<br>`` 转义后又存回库里"的遗留。
_BR_RE = re.compile(r"&lt;\s*br\s*/?\s*&gt;|<\s*br\s*/?\s*>", re.I)

#: 不换行空格：Markdown 里它不会断行，还会让表格对不齐。
_NBSP_RE = re.compile(r"&nbsp;|&#160;", re.I)

#: 三个以上连续换行压成两个 —— 段落之间一个空行就够，多了只是白屏。
_BLANK_RE = re.compile(r"\n{3,}")

#: 行尾空白（含全角空格）：Markdown 行尾两个空格是"硬换行"，我们不靠它。
_TRAIL_RE = re.compile(r"[ \t\u3000]+$", re.M)

#: ``` 围栏。围栏内的内容一律不碰 —— 模型在解释 HTML 时写 ``<br>`` 是正文。
_FENCE_RE = re.compile(r"```.*?```", re.S)


def normalize_markdown(text: str) -> str:
    """把字面换行标签规整成真正的换行，其余内容保持原样。

    幂等：对已经规整过的文本再跑一次，结果不变。
    """
    if not text:
        return text or ""

    src = str(text).replace("\r\n", "\n").replace("\r", "\n")

    # 先切出代码围栏，围栏内原样保留
    out: list[str] = []
    pos = 0
    for match in _FENCE_RE.finditer(src):
        out.append(_plain(src[pos : match.start()]))
        out.append(match.group(0))
        pos = match.end()
    out.append(_plain(src[pos:]))

    return _BLANK_RE.sub("\n\n", "".join(out)).strip("\n")


def _plain(chunk: str) -> str:
    if not chunk:
        return chunk
    fixed = _BR_RE.sub("\n", chunk)
    fixed = _NBSP_RE.sub(" ", fixed)
    fixed = _TRAIL_RE.sub("", fixed)
    # ``<br>`` 前后常带空格（"上图<br> 下图"），换行后留下的是行首空格
    return re.sub(r"\n[ \t]+", "\n", fixed)
