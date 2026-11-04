"""事件流与 trace 落盘 —— Agent 的"黑匣子"。

Harness 每完成一步就发一个 ``Event``。这个模块负责两件事：

1. **定义事件本身**（``Event``）—— 它是 CLI 渲染、落盘、测试三方的共同语言。
   字段结构严格对齐 ``docs/数据契约.md`` 第 7 节。
2. **把事件送到该去的地方**（``EventBus`` / ``TraceLogger``）—— 一个事件可以
   同时被"打印到终端"和"追加到 jsonl 文件"，互不干扰；任何一路出错都不能
   影响主循环。

设计取舍：
- ``Event`` 是纯数据类（``to_dict()`` 产出可 JSON 序列化的 dict），不持有文件句柄，
  这样它才能被自由地传给测试断言。
- ``TraceLogger`` 只负责写盘，**不做格式化**；想怎么展示是 CLI 的事。
- 订阅者抛异常时吞掉并记一条 stderr 警告 —— 观测链路坏掉不该让用户的任务失败。
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

__all__ = [
    "Event",
    "EventBus",
    "TraceLogger",
    "EVENT_TYPES",
    "DEFAULT_SESSIONS_DIR",
]

logger = logging.getLogger(__name__)

#: 所有合法事件类型（与 docs/数据契约.md 第 7 节表格一一对应）
EVENT_TYPES = (
    "step_start",  # 每轮循环开始
    "llm_response",  # 模型返回后
    "tool_result",  # 单个工具执行完毕
    "loop_detected",  # 检测到重复调用
    "max_steps_reached",  # 达到步数上限
    "final_answer",  # 产出最终答案
    "error",  # 不可恢复错误
)

#: 会话文件默认目录（相对当前工作目录）
DEFAULT_SESSIONS_DIR = "sessions"

#: 订阅者回调：收到一个 Event，不返回值
Subscriber = Callable[["Event"], None]


@dataclass
class Event:
    """一步执行的可观测记录。

    ``ts`` 用 ``time.time()``（epoch 秒，float）—— 与 jsonl 落盘、CLI 时间戳
    展示都兼容，且不依赖本机是否装了 tzdata。
    """

    type: str
    step: int
    payload: dict = field(default_factory=dict)
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "type": self.type,
            "step": self.step,
            "ts": self.ts,
            "payload": self.payload,
        }

    def to_json(self) -> str:
        """产出一行 jsonl（不含换行符）。"""
        return json.dumps(self.to_dict(), ensure_ascii=False)

    def is_error(self) -> bool:
        """这个事件是否代表一次失败。

        只认显式标记，不靠猜 payload 的内容 —— 工具返回的正常数据里
        也可能出现 "error" 字样。
        """
        if self.type == "error":
            return True
        if self.type == "tool_result":
            return bool(self.payload.get("is_error"))
        return False


class EventBus:
    """事件分发中心：一个事件广播给若干订阅者。

    订阅者按注册顺序依次收到事件。任何订阅者抛异常都被吞掉并写一条
    stderr 警告 —— **观测链路的故障不能连累主循环**。
    """

    def __init__(self, subscribers: Optional[Iterable[Subscriber]] = None) -> None:
        self._subscribers: list[Subscriber] = list(subscribers or [])

    def subscribe(self, subscriber: Subscriber) -> Subscriber:
        """注册一个订阅者，返回它本身（便于当装饰器用）。"""
        self._subscribers.append(subscriber)
        return subscriber

    def unsubscribe(self, subscriber: Subscriber) -> None:
        """移除订阅者；不存在时静默忽略。"""
        try:
            self._subscribers.remove(subscriber)
        except ValueError:
            pass

    @property
    def subscribers(self) -> list[Subscriber]:
        return list(self._subscribers)

    def emit(self, event: Event) -> None:
        for subscriber in self._subscribers:
            try:
                subscriber(event)
            except Exception as exc:  # noqa: BLE001 —— 观测失败不上抛
                print(
                    f"[events] 订阅者 {getattr(subscriber, '__name__', subscriber)} "
                    f"处理事件失败：{type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )


class TraceLogger:
    """把事件逐行追加到 ``{sessions_dir}/{session_id}.events.jsonl``。

    一行一个 JSON，可以直接 ``jq`` 复盘整轮对话。每次写入都立即 flush：
    崩溃或 Ctrl-C 时已发生的事件不会丢 —— 死循环排查最需要的就是这部分。
    """

    def __init__(
        self,
        session_id: str,
        sessions_dir: str | os.PathLike[str] = DEFAULT_SESSIONS_DIR,
        *,
        echo: bool = False,
    ) -> None:
        self.session_id = session_id
        self.dir = Path(sessions_dir)
        self.path = self.dir / f"{session_id}.events.jsonl"
        self.echo = echo
        self._fh: Optional[Any] = None

    # ---------- 上下文管理器 ----------

    def open(self) -> "TraceLogger":
        """打开（必要时创建）文件。重复调用是幂等的。"""
        if self._fh is None:
            self.dir.mkdir(parents=True, exist_ok=True)
            self._fh = open(self.path, "a", encoding="utf-8")
        return self

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.flush()
            finally:
                self._fh.close()
                self._fh = None

    def __enter__(self) -> "TraceLogger":
        return self.open()

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ---------- 订阅者接口 ----------

    def __call__(self, event: Event) -> None:
        """作为 ``EventBus`` 的订阅者使用。"""
        self.write(event)

    def write(self, event: Event) -> None:
        self.open()
        assert self._fh is not None
        self._fh.write(event.to_json() + "\n")
        self._fh.flush()
        if self.echo:
            print(event.to_json(), file=sys.stdout)


def read_events(
    session_id: str, sessions_dir: str | os.PathLike[str] = DEFAULT_SESSIONS_DIR
) -> list[Event]:
    """把一份 events.jsonl 读回成 ``Event`` 列表。

    坏行（半截 JSON —— 例如被强杀时写了一半）会被跳过，不让一行脏数据
    毁掉整份 trace。
    """
    path = Path(sessions_dir) / f"{session_id}.events.jsonl"
    if not path.exists():
        return []

    events: list[Event] = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            events.append(
                Event(
                    type=str(obj.get("type") or ""),
                    step=int(obj.get("step") or 0),
                    payload=obj.get("payload") or {},
                    ts=float(obj.get("ts") or 0.0),
                )
            )
    return events
