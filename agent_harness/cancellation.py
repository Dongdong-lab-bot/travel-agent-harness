"""每轮独立的取消信号，供同步工具在发起下一次请求前检查。"""
from contextvars import ContextVar
from threading import Event


signal: ContextVar[Event | None] = ContextVar("run_cancel", default=None)


class RunCancelled(Exception):
    pass


def checkpoint() -> None:
    event = signal.get()
    if event is not None and event.is_set():
        raise RunCancelled()
