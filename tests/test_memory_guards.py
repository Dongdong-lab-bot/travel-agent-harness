"""资源护栏测试：全局并发闸、单轮总超时、断线自动停止、浏览器并发闸。

这些护栏是为了 2 GiB 线上容器：并发两个 run、或网页抓图浏览器叠起来，
都可能把整机内存打满卡死。这里用假 Harness 不联网验证行为。
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace

import pytest

from app import db, store
from app import runs as app_runs
from app.config import AppConfig
from agent_harness import AgentHarness, Config as AgentConfig
from agent_harness.tools import build_default_registry
from agent_harness.tools import fetch_js


@pytest.fixture
def appdb(tmp_path):
    cfg = replace(AppConfig(), db_path=tmp_path / "guards.db")
    db.init_db(cfg)
    yield cfg
    db.reset_connections()


@pytest.fixture
def uid(appdb):
    return appdb.demo_user_id


def _manager(monkeypatch, harness_cls):
    monkeypatch.setattr(app_runs, "AgentHarness", harness_cls)
    m = app_runs.RunManager()
    m._llm = object()
    m._registry = build_default_registry()
    m._agent_config = AgentConfig(api_key="test-key")
    return m


def _wait_until(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _wait_idle(m, conv_id, timeout=5.0):
    assert _wait_until(lambda: not m.busy(conv_id), timeout)
    # worker 先 pop _runs 再在 _run_in_slot 的 finally 里释放名额，
    # 等名额真的归还，避免污染下一个用例。
    deadline = time.time() + timeout
    while time.time() < deadline:
        if m._slots.acquire(blocking=False):
            m._slots.release()
            return
        time.sleep(0.01)
    raise AssertionError("run slot not released")


def test_user_stop_is_immediate_and_late_worker_cannot_replace_next_turn(uid, monkeypatch):
    workers, history = [], []
    gates = [threading.Event(), threading.Event()]

    class BlockingHarness(AgentHarness):
        def run(self, text):
            index = len(workers)
            history.append([msg.content for msg in self.messages if msg.role == "user"])
            workers.append(threading.current_thread())
            gates[index].wait(5)
            return ["迟到的旧结果", "新结果"][index]

    m = _manager(monkeypatch, BlockingHarness)
    cid = store.create_conversation(uid, title="取消测试")["id"]
    store.append_message(cid, "user", "保留")
    store.append_message(cid, "assistant", "好的")
    try:
        old = m.start(uid, cid, "中断")
        assert _wait_until(lambda: len(workers) == 1)
        assert not m.stop("other", cid, old["run_id"])
        assert not m.stop(uid, cid, "wrong")
        assert m.stop(uid, cid, old["run_id"])
        assert not m.busy(cid)
        assert store.get_message(uid, old["assistant_message_id"])["status"] == "stopped"
        new = m.start(uid, cid, "继续")
        assert _wait_until(lambda: len(workers) == 2)
        assert history[1] == ["保留"]
        assert not m.stop(uid, cid, old["run_id"])
        gates[0].set()
        workers[0].join(3)
        assert not workers[0].is_alive() and m.busy(cid)
        msg = store.get_message(uid, old["assistant_message_id"])
        assert msg["status"] == "stopped" and not msg["content"]
    finally:
        for gate in gates:
            gate.set()
        for worker in workers:
            worker.join(3)
    assert store.get_message(uid, new["assistant_message_id"])["content"] == "新结果"


def test_stop_between_tools_rolls_back_turn(monkeypatch):
    from agent_harness.fake_llm import FakeLLM

    llm = FakeLLM().push_tools([("first", {}), ("second", {})])
    registry = build_default_registry()
    harness = AgentHarness(llm, registry, AgentConfig(api_key="test"))
    before = list(harness.messages)
    calls = []
    monkeypatch.setattr(registry, "execute", lambda name, args: calls.append(name) or "ok")
    harness.should_stop = lambda: bool(calls)
    assert harness.run("查询") == ""
    assert calls == ["first"] and harness.messages == before


def test_global_concurrency_limit_rejects_only_when_full(appdb, uid, monkeypatch):
    """并发上限：前 3 个会话可同时跑，第 4 个才 409（system）。

    以前是 1，用户开第二个聊天就「系统正忙」（2026-12-21 线上）；浏览器渲染
    另有 ``_BROWSER_SLOTS=1`` 串行闸，不需要整轮只许一个 run。
    """
    lock = threading.Lock()
    state = {"started": 0}
    all_started = threading.Event()
    release = threading.Event()

    class BlockingHarness(AgentHarness):
        def run(self, text):
            with lock:
                state["started"] += 1
                if state["started"] == app_runs.MAX_CONCURRENT_RUNS:
                    all_started.set()
            release.wait(5)
            return "好呀"

    m = _manager(monkeypatch, BlockingHarness)
    assert app_runs.MAX_CONCURRENT_RUNS == 3, "并发上限被改动了，同步改注释与容量评估"
    convs = [store.create_conversation(uid, title=f"并发{i}") for i in range(4)]
    try:
        for c in convs[:3]:
            m.start(uid, c["id"], "在吗")
        assert all_started.wait(5), "前 3 个会话应能同时跑起来"
        assert all(m.busy(c["id"]) for c in convs[:3])
        with pytest.raises(app_runs.Busy) as exc:
            m.start(uid, convs[3]["id"], "在吗")
        assert exc.value.reason == "system"
    finally:
        release.set()
        for c in convs[:3]:
            _wait_idle(m, c["id"])


def test_run_watchdog_stops_and_marks_timed_out(appdb, uid, monkeypatch):
    monkeypatch.setattr(app_runs, "RUN_TIMEOUT_S", 0.2)

    class WaitingHarness(AgentHarness):
        def run(self, text):
            deadline = time.time() + 5
            while time.time() < deadline:
                if self.should_stop and self.should_stop():
                    return "提前停下"
                time.sleep(0.02)
            return "没停下"

    m = _manager(monkeypatch, WaitingHarness)
    conv = store.create_conversation(uid, title="超时")
    m.start(uid, conv["id"], "帮我排行程")
    _wait_idle(m, conv["id"])
    rows = store.list_messages(uid, conv["id"])
    assistant = next(r for r in rows if r["role"] == "assistant")
    assert assistant["status"] == "stopped"
    assert assistant["meta"].get("timed_out") is True
    assert assistant["content"] == "提前停下"


def test_unsubscribe_stops_abandoned_run_after_grace(appdb, uid, monkeypatch):
    monkeypatch.setattr(app_runs, "IDLE_STOP_GRACE_S", 0.2)

    class WaitingHarness(AgentHarness):
        def run(self, text):
            deadline = time.time() + 5
            while time.time() < deadline:
                if self.should_stop and self.should_stop():
                    return "无人订阅，停下"
                time.sleep(0.02)
            return "没停下"

    m = _manager(monkeypatch, WaitingHarness)
    conv = store.create_conversation(uid, title="断线")
    q = m.subscribe(conv["id"])
    m.start(uid, conv["id"], "在吗")
    m.unsubscribe(conv["id"], q)
    _wait_idle(m, conv["id"])
    rows = store.list_messages(uid, conv["id"])
    assistant = next(r for r in rows if r["role"] == "assistant")
    assert assistant["status"] == "stopped"
    assert assistant["content"] == "无人订阅，停下"


def test_resubscribe_cancels_idle_stop_timer(appdb, uid, monkeypatch):
    monkeypatch.setattr(app_runs, "IDLE_STOP_GRACE_S", 0.25)

    class WaitingHarness(AgentHarness):
        def run(self, text):
            deadline = time.time() + 5
            while time.time() < deadline:
                if self.should_stop and self.should_stop():
                    return "已停止"
                time.sleep(0.02)
            return "完成"

    m = _manager(monkeypatch, WaitingHarness)
    conv = store.create_conversation(uid, title="重连")
    q1 = m.subscribe(conv["id"])
    m.start(uid, conv["id"], "在吗")
    m.unsubscribe(conv["id"], q1)
    time.sleep(0.05)
    q2 = m.subscribe(conv["id"])  # 宽限内重连：应取消自动停止定时器
    time.sleep(0.4)
    run = m._runs.get(conv["id"])
    assert run is not None and not run.stop_requested
    m.stop(uid, conv["id"])
    m.unsubscribe(conv["id"], q2)
    _wait_idle(m, conv["id"])
    rows = store.list_messages(uid, conv["id"])
    assistant = next(r for r in rows if r["role"] == "assistant")
    assert assistant["status"] == "stopped"


def test_render_rejects_when_browser_slot_is_busy(monkeypatch):
    """浏览器并发名额被占时，_render 立即失败让上层走 HTTP 降级，而不是叠 Chromium。"""
    assert fetch_js._BROWSER_SLOTS.acquire(blocking=False)
    monkeypatch.setattr(fetch_js, "_BROWSER_SLOT_WAIT_S", 0.05)
    try:
        with pytest.raises(TimeoutError, match="browser busy"):
            fetch_js._render("http://127.0.0.1:9/", 1000)
    finally:
        fetch_js._BROWSER_SLOTS.release()


def test_compose_pids_limit_has_thread_headroom():
    """2026-12-21 线上 pids_limit=256 被 Chromium + 并发请求顶满导致全站 500。

    理由：一个 Chromium 上百线程 + FastAPI 线程池 + 静态文件读取。256 太紧，
    至少要留到 384 以上，同时不能取消上限（否则崩漏会吃光宿主机）。
    """
    import re
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text(
        encoding="utf-8"
    )
    m = re.search(r"^\s*pids_limit:\s*(\d+)\s*$", text, re.M)
    assert m, "compose 必须保留 pids_limit 护栏"
    assert int(m.group(1)) >= 384


def test_render_stops_playwright_driver_with_stop():
    """Playwright 驱动只有 stop()，没有 close()（2026-12-21 线程泄漏根因）。

    以前 ``_close_quietly(driver)`` 调的是 ``driver.close()``，AttributeError
    被吞 → 每次渲染漏一个 node 驱动（11 线程）和它的 chrome 子进程，
    16 次渲染就把 pids_limit=256 顶满、全站 500。
    """
    import inspect

    class FakeDriver:
        def __init__(self):
            self.stopped = False

        def stop(self):
            self.stopped = True

    d = FakeDriver()
    fetch_js._stop_driver_quietly(d)
    assert d.stopped

    src = inspect.getsource(fetch_js._render)
    assert "_stop_driver_quietly(driver)" in src
    assert "_close_quietly(driver)" not in src


def test_container_reaps_zombies_only_as_pid1():
    """容器 PID 1 要 waitpid 收僵尸（线上 31 个僵尸占 pids 名额）。"""
    import inspect

    from app import api as app_api

    src = inspect.getsource(app_api._reap_zombies_forever)
    assert "waitpid(-1, os.WNOHANG)" in src
    assert "getpid() != 1" in src


def test_anyio_threadpool_is_capped_below_default():
    """lifespan 会把 AnyIO 默认线程池从 40 收到 _THREADPOOL_TOKENS（12）。"""
    import inspect

    from app import api as app_api

    assert 1 <= app_api._THREADPOOL_TOKENS < 40
    assert "current_default_thread_limiter" in inspect.getsource(app_api.create_app)

