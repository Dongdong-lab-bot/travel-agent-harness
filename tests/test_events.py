"""事件流与 trace 落盘的离线测试。

不需要 Key、不需要网络。重点守住三件事：
1. ``Event.to_dict()`` 的结构与 ``docs/数据契约.md`` 第 7 节一致；
2. ``TraceLogger`` 写出的是**可逐行解析**的 jsonl，且崩溃前已发生的事件不丢；
3. 观测链路的故障**不能**连累主循环（订阅者抛异常必须被吞掉）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agent_harness.config import Config
from agent_harness.events import (
    EVENT_TYPES,
    Event,
    EventBus,
    TraceLogger,
    read_events,
)
from agent_harness.fake_llm import FakeLLM
from agent_harness.harness import AgentHarness
from agent_harness.tools import build_default_registry


# ======================================================================
# Event
# ======================================================================


def test_event_to_dict_shape():
    event = Event(type="tool_result", step=2, payload={"name": "search"}, ts=123.5)
    assert event.to_dict() == {
        "type": "tool_result",
        "step": 2,
        "ts": 123.5,
        "payload": {"name": "search"},
    }


def test_event_defaults_are_independent():
    a, b = Event(type="x", step=1), Event(type="y", step=1)
    a.payload["k"] = 1
    assert b.payload == {}, "payload 默认值不能共享同一个 dict（可变默认值陷阱）"


def test_event_to_json_is_single_line_and_utf8():
    event = Event(type="final_answer", step=1, payload={"content": "杭州三日游"})
    line = event.to_json()
    assert "\n" not in line
    assert "杭州三日游" in line, "不能把中文转成 \\uXXXX 转义"
    assert json.loads(line)["payload"]["content"] == "杭州三日游"


def test_event_is_error_detection():
    assert Event(type="error", step=1).is_error() is True
    assert Event(type="tool_result", step=1, payload={"is_error": True}).is_error() is True
    assert Event(type="tool_result", step=1, payload={"is_error": False}).is_error() is False
    # 正文里出现 error 字样不算错误：只认显式标记
    assert Event(
        type="tool_result", step=1, payload={"content": '{"error_rate": 0.1}'}
    ).is_error() is False


def test_event_types_cover_contract():
    """契约文档里列出的 7 种事件类型必须都在常量里。"""
    for expected in (
        "step_start",
        "llm_response",
        "tool_result",
        "loop_detected",
        "max_steps_reached",
        "final_answer",
        "error",
    ):
        assert expected in EVENT_TYPES


# ======================================================================
# EventBus
# ======================================================================


def test_event_bus_broadcasts_in_order():
    received: list[str] = []
    bus = EventBus()
    bus.subscribe(lambda e: received.append("first:" + e.type))
    bus.subscribe(lambda e: received.append("second:" + e.type))

    bus.emit(Event(type="step_start", step=1))

    assert received == ["first:step_start", "second:step_start"]


def test_event_bus_survives_bad_subscriber():
    """一个订阅者炸了，其他订阅者仍应收到事件。"""
    received: list[str] = []

    def broken(event):
        raise RuntimeError("我坏了")

    bus = EventBus([broken])
    bus.subscribe(lambda e: received.append(e.type))

    bus.emit(Event(type="llm_response", step=1))

    assert received == ["llm_response"]


def test_event_bus_unsubscribe_and_idempotent_removal():
    received: list[str] = []

    def handler(event):
        received.append(event.type)

    bus = EventBus()
    bus.subscribe(handler)
    bus.unsubscribe(handler)
    bus.unsubscribe(handler)  # 再删一次不应报错
    bus.emit(Event(type="x", step=1))
    assert received == []


def test_subscribe_returns_the_callable():
    bus = EventBus()

    @bus.subscribe
    def handler(event):
        return None

    assert handler in bus.subscribers


# ======================================================================
# TraceLogger
# ======================================================================


def test_trace_logger_writes_jsonl(tmp_path: Path):
    logger = TraceLogger("s1", tmp_path)
    with logger:
        logger.write(Event(type="step_start", step=1))
        logger.write(Event(type="final_answer", step=1, payload={"content": "ok"}))

    raw = (tmp_path / "s1.events.jsonl").read_text(encoding="utf-8")
    lines = [line for line in raw.splitlines() if line.strip()]
    assert len(lines) == 2
    assert json.loads(lines[0])["type"] == "step_start"
    assert json.loads(lines[1])["payload"]["content"] == "ok"


def test_trace_logger_creates_missing_directory(tmp_path: Path):
    nested = tmp_path / "a" / "b" / "c"
    assert not nested.exists()
    with TraceLogger("s2", nested) as logger:
        logger.write(Event(type="step_start", step=1))
    assert (nested / "s2.events.jsonl").exists()


def test_trace_logger_appends_across_reopen(tmp_path: Path):
    """两次 session 打开同一文件应追加而不是覆盖 —— 崩溃后重启不丢历史。"""
    with TraceLogger("s3", tmp_path) as logger:
        logger.write(Event(type="step_start", step=1))
    with TraceLogger("s3", tmp_path) as logger:
        logger.write(Event(type="final_answer", step=1))

    events = read_events("s3", tmp_path)
    assert [e.type for e in events] == ["step_start", "final_answer"]


def test_trace_logger_is_idempotent_open(tmp_path: Path):
    logger = TraceLogger("s4", tmp_path)
    logger.open()
    logger.open()  # 重复 open 不应截断已写内容
    logger.write(Event(type="step_start", step=1))
    logger.close()
    logger.close()  # 重复 close 不应报错
    assert len(read_events("s4", tmp_path)) == 1


def test_trace_logger_callable_as_subscriber(tmp_path: Path):
    bus = EventBus()
    logger = TraceLogger("s5", tmp_path)
    bus.subscribe(logger)
    with logger:
        bus.emit(Event(type="llm_response", step=1))
    assert read_events("s5", tmp_path)[0].type == "llm_response"


def test_trace_logger_echo_to_stdout(tmp_path: Path, capsys):
    with TraceLogger("s6", tmp_path, echo=True) as logger:
        logger.write(Event(type="step_start", step=1))
    captured = capsys.readouterr()
    assert "step_start" in captured.out


# ======================================================================
# read_events
# ======================================================================


def test_read_events_missing_file_returns_empty(tmp_path: Path):
    assert read_events("不存在", tmp_path) == []


def test_read_events_skips_corrupt_lines(tmp_path: Path):
    """被强杀时可能写下半截 JSON；一行脏数据不该毁掉整份 trace。"""
    path = tmp_path / "s7.events.jsonl"
    path.write_text(
        '{"type":"step_start","step":1,"ts":1.0,"payload":{}}\n'
        '{"type":"llm_response"  <- 半截\n'
        "\n"
        '{"type":"final_answer","step":1,"ts":2.0,"payload":{}}\n',
        encoding="utf-8",
    )
    events = read_events("s7", tmp_path)
    assert [e.type for e in events] == ["step_start", "final_answer"]


# ======================================================================
# 与 harness 集成
# ======================================================================


def test_harness_emits_full_event_sequence_to_logger(tmp_path: Path, dummy_config):
    """一轮含工具调用的对话，事件应完整落盘且顺序正确。"""
    bus = EventBus()
    logger = TraceLogger("s8", tmp_path)
    bus.subscribe(logger)

    llm = (
        FakeLLM()
        .push_tool("calculator", {"expression": "1+1"})
        .push_final("等于 2")
    )
    with logger:
        harness = AgentHarness(
            llm, build_default_registry(), dummy_config, bus=bus
        )
        assert harness.run("1+1") == "等于 2"

    types = [e.type for e in read_events("s8", tmp_path)]
    assert types == [
        "step_start",
        "llm_response",
        "tool_result",
        "step_start",
        "llm_response",
        "final_answer",
    ]


def test_harness_keeps_working_when_logger_is_broken(dummy_config, tmp_path):
    """落盘失败（只读目录的等价物）不能让用户的任务失败。"""
    def explode(event):
        raise OSError("磁盘满了")

    bus = EventBus([explode])
    llm = FakeLLM().push_final("照常回答")
    harness = AgentHarness(llm, build_default_registry(), dummy_config, bus=bus)

    assert harness.run("你好") == "照常回答"


def test_harness_still_accepts_legacy_emitter(dummy_config):
    """老的单回调写法必须继续可用（examples 与文档里还在用）。"""
    seen: list[str] = []
    llm = FakeLLM().push_final("ok")
    harness = AgentHarness(
        llm, build_default_registry(), dummy_config, emitter=lambda e: seen.append(e.type)
    )
    harness.run("hi")
    assert "step_start" in seen and "final_answer" in seen


def test_harness_logs_error_event_on_llm_failure(dummy_config):
    """模型抛异常时，error 事件要先于异常被记录（否则 trace 断了线索）。"""
    from agent_harness.registry import ToolRegistry

    class BoomLLM:
        def chat(self, *args, **kwargs):
            raise RuntimeError("网络断了")

    harness = AgentHarness(BoomLLM(), ToolRegistry(), dummy_config)
    with pytest.raises(RuntimeError):
        harness.run("hi")

    assert [e.type for e in harness.events] == ["step_start", "error"]
    assert "网络断了" in harness.events[-1].payload["message"]
