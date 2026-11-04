"""阶段五冒烟：事件流与会话落盘（不需要 Key，不需要网络）。

运行::

    python examples/session_smoke.py

用一个脚本化的模型替身（``FakeLLM``）跑完整一轮含工具调用的对话，
然后把"落盘 → 恢复 → 继续追问"整条链路走一遍，证明：

1. 事件流按契约顺序产生，并被**逐行**写进 ``sessions/{id}.events.jsonl``；
2. ``sessions/{id}.json`` 里的 messages 与 API 请求体**逐字段一致**
   （可直接粘贴到任意 OpenAI 兼容工具复现）；
3. 恢复后的 messages 仍满足"tool_calls 与 tool 消息一一对应"的不变式；
4. 恢复后能带着历史继续对话（即 ``--resume`` 的语义）。

这里刻意**不联网、不调真实模型** —— 本阶段要验证的是"工程化旁路"，
与模型质量、网络状况无关，这样它在任何机器上都可复现。
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from _common import BAR, THIN, fail, ok, step, title

from agent_harness.config import Config
from agent_harness.events import EventBus, TraceLogger, read_events
from agent_harness.fake_llm import FakeLLM
from agent_harness.harness import AgentHarness
from agent_harness.session import SessionStore, new_session_id
from agent_harness.tools import build_default_registry

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
from conftest import assert_messages_valid  # noqa: E402


def main() -> int:
    title("阶段五冒烟：事件流 + 会话落盘 + resume")

    problems: list[str] = []
    config = Config(api_key="smoke-test-key")
    registry = build_default_registry()

    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        store = SessionStore(workdir / "sessions")
        session_id = new_session_id()
        print(f"临时会话目录 : {store.root}")
        print(f"会话 ID      : {session_id}")

        # ---------- 1) 跑一轮，事件实时落盘 ----------
        step("1) 跑一轮含工具调用的对话，事件实时追加到 jsonl")
        bus = EventBus()
        tracer = TraceLogger(session_id, store.root)
        bus.subscribe(tracer)

        llm = (
            FakeLLM()
            .push_tool("calculator", {"expression": "128*3"})
            .push_final("128 乘 3 等于 384")
        )
        with tracer:
            harness = AgentHarness(llm, registry, config, bus=bus)
            answer = harness.run("128 乘 3 等于几")

        print(f"  最终答案：{answer}")
        print(f"  messages 条数：{len(harness.messages)}")

        events = read_events(session_id, store.root)
        print(f"  落盘事件 ({len(events)}): {[e.type for e in events]}")
        expected_seq = [
            "step_start",
            "llm_response",
            "tool_result",
            "step_start",
            "llm_response",
            "final_answer",
        ]
        if [e.type for e in events] != expected_seq:
            problems.append(
                f"事件序列不符：{[e.type for e in events]} != {expected_seq}"
            )
        if not tracer.path.exists():
            problems.append("events.jsonl 没有生成")
        else:
            lines = [
                line
                for line in tracer.path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            for i, line in enumerate(lines):
                try:
                    json.loads(line)
                except json.JSONDecodeError as exc:
                    problems.append(f"events.jsonl 第 {i + 1} 行不是合法 JSON：{exc}")
            print(f"  jsonl 行数：{len(lines)}（逐行可解析）")

        # ---------- 2) 落盘 messages ----------
        step("2) 保存会话到 sessions/{id}.json")
        store.save(
            session_id,
            harness.messages,
            model=config.model,
            turns=1,
            events=harness.events,
        )
        saved = json.loads(store.path_of(session_id).read_text(encoding="utf-8"))
        print(f"  文件：{store.path_of(session_id).name}")
        print(
            f"  元信息：turns={saved['turns']} n_messages={saved['n_messages']} "
            f"n_tool_calls={saved['n_tool_calls']} schema={saved['schema_version']}"
        )

        # 与 API 格式一致性检查
        assistant_with_tools = next(
            m for m in saved["messages"] if m.get("tool_calls")
        )
        args = assistant_with_tools["tool_calls"][0]["function"]["arguments"]
        if not isinstance(args, str):
            problems.append("tool_calls.arguments 落盘后不是字符串，破坏了铁律 1")
        else:
            print(f"  arguments 仍是字符串：{args}")
        if assistant_with_tools["content"] is not None:
            problems.append("带 tool_calls 的 assistant，content 应为 None")
        final_msg = saved["messages"][-1]
        if "tool_calls" in final_msg:
            problems.append("最终答案的 assistant 不应带 tool_calls 键（铁律 3）")
        print("  API 格式一致性：PASS")

        # ---------- 3) 恢复 ----------
        step("3) 恢复会话，校验 messages 契约")
        meta, restored = store.load(session_id)
        print(f"  恢复 {meta.n_messages} 条消息：{[m.role for m in restored]}")
        try:
            assert_messages_valid(restored)
            print("  契约不变式（tool_calls 与 tool 一一对应）：PASS")
        except AssertionError as exc:
            problems.append(f"恢复后契约被破坏：{exc}")
            print(f"  契约校验失败：{exc}")

        # ---------- 4) 带着历史继续对话 ----------
        step("4) 用恢复出来的历史继续追问（--resume 语义）")
        llm2 = FakeLLM().push_final("你刚才问的是 128 乘 3")
        harness2 = AgentHarness(llm2, registry, config)
        harness2.load_messages(restored)
        answer2 = harness2.run("我刚才问的是什么")

        print(f"  追问答案：{answer2}")
        print(f"  恢复后 messages 条数：{len(harness2.messages)}（历史 + 新一问一答）")
        try:
            assert_messages_valid(harness2.messages)
        except AssertionError as exc:
            problems.append(f"续聊后契约被破坏：{exc}")
        if len(harness2.messages) != len(restored) + 2:
            problems.append(
                f"续聊后条数应为 {len(restored) + 2}，实际 {len(harness2.messages)}"
            )

        # ---------- 5) 会话列表 ----------
        step("5) 列出会话（按更新时间倒序）")
        for item in store.list_sessions():
            print(
                f"  - {item.session_id}  {item.n_messages} 条 / "
                f"{item.n_tool_calls} 次工具调用"
            )
        if not store.list_sessions():
            problems.append("list_sessions 没有返回刚落盘的会话")

        # ---------- 6) 错误路径 ----------
        step("6) 错误路径（读不存在的会话必须报可操作的错，而不是崩栈）")
        try:
            store.load("不存在的会话")
            problems.append("读取不存在的会话应当抛 SessionError")
        except Exception as exc:  # noqa: BLE001
            print(f"  已按预期拒绝：{type(exc).__name__}: {str(exc)[:80]}")

        print()
        print(BAR)
        if problems:
            print(f"失败 {len(problems)} 项：")
            for problem in problems:
                print(f"  - {problem}")
            return 1
        print("阶段五冒烟：全部通过")
        print(BAR)
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
