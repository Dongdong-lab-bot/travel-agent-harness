"""演示脚本的公共小工具。

放在这里而不是每个脚本重复一遍，是为了让 m1~m7 专注于"演示什么"，
而不是"怎么打印"。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

# 让 `python examples/xxx.py` 能找到项目根下的 agent_harness 包
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BAR = "=" * 68
THIN = "-" * 68

#: 「本项被跳过」的约定退出码（不是失败）。
#:
#: 用于"可选依赖没装"这类情况：比如 fetch_js 需要 playwright，
#: 没装时该走跳过而不是报错 —— 否则"不装可选依赖也能全绿"就不成立了。
#: 沿用 autotools 的惯例值 77。
SKIP_EXIT = 77


def _safe_console() -> None:
    """让控制台在遇到「编码不出的字符」时替换而不是直接崩。

    中文 Windows 的 cmd 控制台用 cp936，某些符号（emoji、生僻字、
    网页原文里的异体字）编不进去。默认行为是抛 UnicodeEncodeError，
    一个字符就能让整个演示脚本挂掉 —— 这里降级成 ``?`` 更实用。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass


_safe_console()


def title(text: str) -> None:
    print(f"\n{BAR}\n{text}\n{BAR}")


def step(text: str) -> None:
    print(f"\n>>> {text}")
    print(THIN)


def show_json(data: Any, indent: int = 2) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=indent))


def ok(text: str) -> None:
    print(f"\n[通过] {text}")


def fail(text: str) -> None:
    print(f"\n[失败] {text}")


def has_real_key() -> bool:
    """是否配置了真实 Key（决定能否走联网模式）。"""
    from agent_harness import Config, ConfigError

    try:
        Config.from_env()
    except ConfigError:
        return False
    return True
