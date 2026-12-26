"""有限并发。按输入顺序返回已完成的结果，保留取消信号和单轮上下文。"""
from concurrent.futures import ThreadPoolExecutor, wait
from contextvars import copy_context
from time import monotonic

from agent_harness.cancellation import checkpoint, RunCancelled

# 不在同一线程池中递归提交任务。
_workers = ThreadPoolExecutor(max_workers=5, thread_name_prefix="travel_lookup")


def collect(fn, items, timeout):
    checkpoint()
    futures = [_workers.submit(copy_context().run, fn, item) for item in items]
    end = monotonic() + timeout
    pending = set(futures)
    try:
        while pending and (remaining := end - monotonic()) > 0:
            checkpoint()
            _, pending = wait(pending, timeout=min(.25, remaining))
        out = []
        for future in futures:
            if future not in pending:
                try:
                    out.append(future.result())
                except RunCancelled:
                    raise
                except Exception:
                    continue
        checkpoint()
        return out
    finally:
        for f in pending:
            f.cancel()
