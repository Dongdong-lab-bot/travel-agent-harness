"""一轮回复里的配图额度 —— 用户 2026-11-13 定的「一个对话内上限五张」。

为什么要有这个模块，而不是在 ``spot_photos`` 里写死 5
------------------------------------------------------
``spot_photos`` **一次**最多给 5 张，可模型一轮回复里会调它两三次（先推荐四个
景点、再补两个）。按"次"限 5，实际能贴出 10 张，用户看到的就是图墙。额度必须
挂在**一轮**上，不是挂在一次工具调用上。

为什么用 ``ContextVar`` 而不是模块级全局变量
--------------------------------------------
- 全局变量在 Web 服务里被所有会话共享 —— 甲问一次就把乙的额度用光了；
- ``ContextVar`` 绑在"当前执行上下文"。``AgentHarness.run()`` 在哪个线程跑，
  额度就属于哪个线程；多个会话各跑各的线程，互不影响。
- Web 服务在**新线程**里跑 ``run()``，而新线程不会继承调用方的 contextvars，
  所以 ``begin()`` 必须写在 ``run()`` 里面（而不是请求处理那一侧）。

**没有 ``begin()`` 时额度是无限的**
----------------------------------
脚本、单元测试直接调 ``travel.spot_photos`` 时没有"一轮"的概念，此时
``remaining()`` 返回 ``None``，调用方按"不限额"处理。这样测试不会因为
"上一次调用用光了额度"而莫名其妙地变成空结果。
"""

from __future__ import annotations

import contextvars

__all__ = [
    "PHOTO_BUDGET",
    "begin",
    "end",
    "limit",
    "raise_limit",
    "remaining",
    "spend",
    "used",
]

#: 一轮回复最多贴几张图。用户原话：「是一个对话内上限五张」。
#:
#: 5 这个数不是随手取的：一次推荐"西湖十景"里的五六个点，正好是一屏能扫完的
#: 量；再多就盖住了文字。它同时是 ``spot_photos`` 单次调用的上限（见
#: ``travel.MAX_SPOT_PHOTOS``）—— 两个数一致，模型不用记两个口径。
PHOTO_BUDGET = 5

_BUDGET: contextvars.ContextVar[dict[str, int] | None] = contextvars.ContextVar(
    "photo_budget", default=None
)


def begin(limit: int = PHOTO_BUDGET) -> None:
    """开启一轮新的额度（``AgentHarness.run()`` 每轮调一次）。"""
    _BUDGET.set({"limit": max(0, int(limit)), "used": 0})


def end() -> None:
    """关掉额度（回到"不限额"）。异常路径上用，避免状态带到下一轮。"""
    _BUDGET.set(None)


def limit() -> int:
    """这一轮当前的额度上限；没有开启额度时返回默认的 ``PHOTO_BUDGET``。"""
    box = _BUDGET.get()
    if box is None:
        return PHOTO_BUDGET
    return max(0, int(box["limit"]))


def raise_limit(new_limit: int) -> None:
    """把这一轮的额度上限**抬高**到至少 ``new_limit``（单点“更多图片”专用）。

    只抬不降：用户明确要 10 张某个地点时，``spot_photos`` 会先把本轮额度从默认
    5 抬到 10；已经用掉的张数照常计入，不会因此多给一轮。没有开启额度
    （脚本/测试直调）时是空操作，保持"不限额"语义。
    """
    box = _BUDGET.get()
    if box is None:
        return
    box["limit"] = max(int(box["limit"]), max(0, int(new_limit)))


def remaining() -> int | None:
    """这轮还能贴几张；``None`` = 没有额度概念（脚本 / 测试直调）。"""
    box = _BUDGET.get()
    if box is None:
        return None
    return max(0, box["limit"] - box["used"])


def spend(count: int) -> None:
    """记下这轮已经贴出去几张。"""
    box = _BUDGET.get()
    if box is None or count <= 0:
        return
    box["used"] += int(count)


def used() -> int | None:
    """这轮已经贴出去几张；``None`` = 不限额。"""
    box = _BUDGET.get()
    if box is None:
        return None
    return int(box["used"])
