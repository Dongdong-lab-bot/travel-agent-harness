"""**单轮工具结果缓存**：同一个工具用同一组参数重复调用时不再重复联网。

只在 ``AgentHarness.run()`` 的一轮内生效（contextvar），跨轮、跨线程互不共享。
没有 ``begin()`` 时所有函数都是透明的直通，脚本 / 单元测试直调工具不受影响。

为什么只缓存 ``search`` / ``poi_info`` 这类读工具：模型在同一轮里容易把同一个
查询重复问一遍，而这两条是 5~20 秒的联网重活；缓存结果可以让第二次调用瞬间
返回。带副作用的工具（写库、下载图片）不在这里自动缓存，各自有自己的幂等机制。
"""

from __future__ import annotations

import functools
import json
from contextvars import ContextVar
from typing import Any, Callable

__all__ = ["begin", "end", "get", "put", "cached", "MAX_ENTRIES"]

MAX_ENTRIES = 64

_ACTIVE: ContextVar[dict[str, str] | None] = ContextVar("agent_tool_cache", default=None)


def begin() -> None:
    """开始一轮：建立空的缓存表。"""
    _ACTIVE.set({})


def end() -> None:
    """结束一轮：丢掉缓存（异常路径也由 harness 的 finally 调用）。"""
    _ACTIVE.set(None)


def get(key: str) -> str | None:
    store = _ACTIVE.get()
    if store is None:
        return None
    return store.get(key)


def put(key: str, value: str) -> None:
    store = _ACTIVE.get()
    if store is None or not key or not isinstance(value, str):
        return
    if key not in store and len(store) >= MAX_ENTRIES:
        # 简单 FIFO 淘汰；单轮 64 条足够，重点是内存有上界。
        store.pop(next(iter(store)), None)
    store[key] = value


def make_key(tool: str, args: list[Any], kwargs: dict[str, Any]) -> str:
    """canonical JSON 作为 key；不能序列化返回空串（不缓存）。"""
    try:
        return json.dumps(
            [tool, args, kwargs],
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError):
        return ""


def cached(key_fn: Callable[..., str | None]) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """按 ``key_fn(*args, **kwargs)`` 缓存的轻量装饰器；返回 ``None`` 表示不缓存。

    装饰顺序：放在 ``@tool(...)`` 下面，让注册表拿到包装后的函数。
    """

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            key = key_fn(*args, **kwargs)
            if not key:
                return fn(*args, **kwargs)
            hit = get(key)
            if hit is not None:
                return hit
            result = fn(*args, **kwargs)
            put(key, result)
            return result

        return wrapper

    return decorator
