"""终端可显示性门禁：项目文本文件必须能在 **cp936** 下编码。

## 为什么值得一条专门的用例

中文 Windows 的 cmd 默认是 cp936。项目早期踩过一次坑：源码/输出里混进了
cp936 编不出的字符（emoji、半角货币符号），结果在终端里变成 ``?`` 甚至抛
``UnicodeEncodeError``。这类问题的特点是**测试全绿、代码全对，只有用户看到乱码** ——
所以它最容易在"改完就提交"的流程里漏过去。

之前靠"改完手动扫一遍"来守，本轮又漏了 15 处（见 ``docs/里程碑对照.md`` 踩坑 #33）。
**能自动检查的事就不要靠记性**，所以把它变成一条用例。

## 检查口径

- 扫**所有作者产出的文本文件**（``.py`` / ``.md`` / ``.txt`` / ``.bat`` / ``.html`` / ``.json``）；
- 跳过虚拟环境、缓存、临时目录、``sessions/``（运行时产物）与二进制文件；
- 对每一行逐字符 ``.encode("cp936")``，编不出就记一处并指出**文件:行号:码点**。

失败信息里直接给出 ``U+XXXX`` 而不是字符本身 —— 否则失败信息自己就会在 cp936
终端里变成乱码，那就太讽刺了。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]

#: 不是"作者产出的文本"，或者扫起来没意义的目录
SKIP_DIRS = {
    ".git",
    ".workbuddy",
    ".pytest_tmp",
    ".pytest_cache",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    "sessions",  # 运行时产物，内容由模型决定，不归我们管
}

#: 二进制 / 非文本，跳过
SKIP_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".bmp", ".webp",
    ".pdf", ".zip", ".gz", ".7z",
    ".xlsx", ".xls", ".docx", ".pptx",
    ".pyc", ".pyo", ".so", ".dll", ".exe",
}

#: 只查这些扩展名（避免误扫未知格式）
CHECK_SUFFIXES = {
    ".py", ".md", ".txt", ".bat", ".cmd", ".html", ".htm", ".json", ".yaml", ".yml",
    # 网页前端也是"作者产出的文本"。它们跑在浏览器里（UTF-8，不受 cp936 影响），
    # 但同一个原因让我们把它们也扫上：写的时候顺手打进去的 emoji / 半角货币符号，
    # 会顺着"复制粘贴到终端输出"或"终端复现步骤"回流到 cmd 里。
    ".js", ".css",
}

#: 允许的例外：这些字符**故意**留在文件里，且不会被打印到终端。
#: （目前为空 —— 留着这个钩子是为了将来有正当例外时不必放宽整条规则。）
ALLOWED_EXCEPTIONS: dict[str, set[str]] = {}


def _iter_text_files() -> list[Path]:
    found: list[Path] = []
    for root, dirs, files in os.walk(PROJECT_ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            path = Path(root) / name
            if path.suffix.lower() in SKIP_SUFFIXES:
                continue
            if path.suffix.lower() not in CHECK_SUFFIXES:
                continue
            found.append(path)
    return found


def _offenders() -> list[str]:
    """返回形如 ``相对路径:行号: U+00A5`` 的清单；全部干净时为空列表。"""
    problems: list[str] = []
    for path in _iter_text_files():
        allowed = ALLOWED_EXCEPTIONS.get(path.name, set())
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue  # 非 UTF-8 文本不归本用例管
        for lineno, line in enumerate(text.splitlines(), 1):
            for char in line:
                if char in allowed:
                    continue
                try:
                    char.encode("cp936")
                except UnicodeEncodeError:
                    rel = path.relative_to(PROJECT_ROOT)
                    problems.append(f"{rel}:{lineno}: U+{ord(char):04X}")
                    break
    return problems


def test_text_files_are_all_cp936_encodable():
    """全项目文本文件在 cp936 下一个字符都不该卡住。"""
    problems = _offenders()
    if problems:
        shown = "\n".join(f"  - {item}" for item in problems[:40])
        more = "" if len(problems) <= 40 else f"\n  ...(还有 {len(problems) - 40} 处)"
        pytest.fail(
            f"发现 {len(problems)} 处 cp936 编不出的字符，"
            f"在中文 cmd 里会显示成 ?：\n{shown}{more}\n"
            "改法：换成等价的可编码写法（半角货币符号 -> 全角、U+2705 -> [OK]），"
            "或写成 U+XXXX 的转义/说明。"
        )


def test_console_safe_replacement_map_is_self_consistent():
    """替换表里的键必须真的是"cp936 编不出"的字符，值必须真的编得出。

    否则这张表会悄悄腐烂：要么留着一个根本不需要替换的键，
    要么把一个**替换完仍然编不出**的值塞进去（等于白替换）。
    """
    from agent_harness.cli import _CONSOLE_SAFE_MAP

    for key, value in _CONSOLE_SAFE_MAP.items():
        with pytest.raises(UnicodeEncodeError):
            key.encode("cp936")
        value.encode("cp936")  # 不抛异常即通过


def test_project_has_text_files_to_check():
    """防止检查本身"空转"（比如 SKIP 写错把整个项目都跳过了）。"""
    assert len(_iter_text_files()) >= 20
