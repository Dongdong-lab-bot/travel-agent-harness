"""会话持久化与 resume 的离线测试。

核心不变式：**存盘 → 读回 → 继续对话** 之后，messages 必须逐字段一致。
特别是 ``tool_calls[].arguments`` 必须仍是原样 JSON 字符串、``tool_call_id``
必须精确匹配 —— 这两点任一处走样，恢复后的下一次请求就会 400。
"""

from __future__ import annotations

import json
import random
import time
from pathlib import Path

import pytest

from agent_harness.config import Config
from agent_harness.fake_llm import FakeLLM
from agent_harness.harness import AgentHarness
from agent_harness.models import Message, ToolCall
from agent_harness.session import (
    SCHEMA_VERSION,
    SessionError,
    SessionStore,
    new_session_id,
)
from agent_harness.tools import build_default_registry
from conftest import assert_messages_valid


@pytest.fixture
def store(tmp_path: Path) -> SessionStore:
    return SessionStore(tmp_path)


def _sample_messages() -> list[Message]:
    """一段含工具调用的典型对话。"""
    return [
        Message.system("你是旅游助手"),
        Message.user("1+1 等于几"),
        Message.assistant(
            None,
            [ToolCall(id="call_abc", name="calculator", arguments='{"expression": "1+1"}')],
        ),
        Message.tool("call_abc", '{"result": 2}'),
        Message.assistant("等于 2"),
    ]


# ======================================================================
# new_session_id
# ======================================================================


def test_new_session_id_format():
    sid = new_session_id(now=time.mktime(time.strptime("2026-10-13 11:33:55", "%Y-%m-%d %H:%M:%S")))
    assert sid.startswith("20261013-113355-")
    assert len(sid) == len("20261013-113355-") + 6


def test_new_session_id_is_unique():
    """同一秒内连发 200 个，不能撞号。

    **先播种 RNG**：这条用例检的是"后缀空间够不够大"，而不用"运气好不好"。
    不播种的话它本身就是个偶发用例 —— 早期后缀只有 4 位（36^4 ≈ 168 万），
    200 次采样的生日碰撞概率约 1.2%，平均每 85 次跑测就红一次，
    验收脚本里真实发生过（`assert 199 == 200`）。
    播种后结果可复现，"够不够大"这件事交给下面那条结构性用例来守。
    """
    rng_state = random.getstate()
    random.seed(20261014)
    try:
        ids = {new_session_id() for _ in range(200)}
    finally:
        random.setstate(rng_state)
    assert len(ids) == 200, "同一秒内连发 200 个 ID 不允许撞号"


def test_new_session_id_suffix_space_is_wide_enough():
    """结构性契约：后缀的**空间**必须足够大，不靠运气。

    这是"同一秒不撞号"这句话真正的支撑 —— 只要空间够大，撞号就是可忽略事件。
    改成可测的硬指标，而不是靠随机抽样碰运气：
    后缀 >= 6 位、字母表 >= 36 个符号 => 空间 >= 36^6 ≈ 21.8 亿，
    200 次采样的碰撞概率约 1e-5 量级。
    """
    from agent_harness import session as session_mod

    assert session_mod._SUFFIX_LEN >= 6
    assert len(set(session_mod._ALPHABET)) >= 36
    space = len(set(session_mod._ALPHABET)) ** session_mod._SUFFIX_LEN
    assert space >= 36**6


# ======================================================================
# save / load 往返
# ======================================================================


def test_save_then_load_roundtrip(store: SessionStore):
    sid = store.save("s1", _sample_messages(), model="deepseek-v4-flash", turns=1)
    assert sid == "s1"

    meta, restored = store.load("s1")
    assert meta.model == "deepseek-v4-flash"
    assert meta.turns == 1
    assert meta.n_messages == 5
    assert meta.n_tool_calls == 1
    assert meta.schema_version == SCHEMA_VERSION

    assert [m.role for m in restored] == [
        "system",
        "user",
        "assistant",
        "tool",
        "assistant",
    ]
    # 关键：tool_calls 被完整还原，不是丢失后只剩 content
    call = restored[2].tool_calls[0]
    assert call.id == "call_abc"
    assert call.name == "calculator"
    assert call.arguments == '{"expression": "1+1"}'
    assert call.type == "function"
    assert restored[3].tool_call_id == "call_abc"


def test_saved_json_messages_match_api_format(store: SessionStore):
    """落盘的 messages 必须与 API 请求体逐字段一致，可直接粘贴复现。"""
    store.save("s2", _sample_messages())

    raw = json.loads(store.path_of("s2").read_text(encoding="utf-8"))
    messages = raw["messages"]

    assert messages[2]["content"] is None, "带 tool_calls 的 assistant，content 应为 None"
    assert isinstance(messages[2]["tool_calls"][0]["function"]["arguments"], str), (
        "arguments 必须是字符串（铁律 1）"
    )
    assert messages[3] == {
        "role": "tool",
        "tool_call_id": "call_abc",
        "content": '{"result": 2}',
    }
    assert "tool_calls" not in messages[4], "最终答案不能带 tool_calls 键（铁律 3）"


def test_roundtrip_preserves_message_contract(store: SessionStore):
    store.save("s3", _sample_messages())
    restored = store.load_messages("s3")
    assert_messages_valid(restored)


def test_roundtrip_is_idempotent(store: SessionStore):
    """存 → 读 → 再存，文件内容应完全一致（不引入漂移）。"""
    store.save("s4", _sample_messages())
    first = store.path_of("s4").read_text(encoding="utf-8")

    restored = store.load_messages("s4")
    store.save("s4", restored)
    second = store.path_of("s4").read_text(encoding="utf-8")

    # updated_at 会变，其余必须一致
    a = json.loads(first)
    b = json.loads(second)
    assert a["messages"] == b["messages"]
    assert a["n_tool_calls"] == b["n_tool_calls"]


def test_empty_messages_saved_and_loaded(store: SessionStore):
    store.save("s5", [])
    meta, restored = store.load("s5")
    assert meta.n_messages == 0
    assert restored == []


def test_unicode_session_id(store: SessionStore):
    """用户可能手输中文 ID（CLI 的 /save 我的行程）。"""
    store.save("我的会话 1", _sample_messages())
    assert store.exists("我的会话 1")
    assert store.load("我的会话 1")[0].n_messages == 5


def test_null_tool_content_becomes_empty_string(store: SessionStore):
    """tool 消息 content 为 None 时应落盘成空串 —— API 不接受 null。"""
    store.save("null-tool", [Message.system("s"), Message.tool("id1", None)])
    raw = json.loads(store.path_of("null-tool").read_text(encoding="utf-8"))
    assert raw["messages"][1]["content"] == ""


def test_large_conversation_roundtrip(store: SessionStore):
    messages = [Message.system("s")] + [
        Message.user(f"问题 {i}" * 50) for i in range(50)
    ]
    store.save("big", messages)
    meta, restored = store.load("big")
    assert meta.n_messages == 51
    assert restored[1].content == messages[1].content


def test_list_sessions_when_root_is_a_file(tmp_path: Path):
    """sessions 路径被占成普通文件时，列表应优雅返回空而不是崩栈。"""
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    assert SessionStore(blocker).list_sessions() == []


def test_save_generates_id_when_blank(store: SessionStore):
    sid = store.save("", _sample_messages())
    assert sid and store.exists(sid)


# ======================================================================
# list / latest / delete
# ======================================================================


def test_list_sessions_sorted_by_updated_at(store: SessionStore):
    store.save("old", _sample_messages(), turns=1)
    time.sleep(0.02)
    store.save("new", _sample_messages(), turns=2)

    sessions = store.list_sessions()
    assert [s.session_id for s in sessions] == ["new", "old"]


def test_list_sessions_skips_corrupt_files(store: SessionStore):
    store.save("good", _sample_messages())
    store.root.mkdir(parents=True, exist_ok=True)
    (store.root / "bad.json").write_text("{ 这不是 JSON", encoding="utf-8")

    sessions = store.list_sessions()
    assert [s.session_id for s in sessions] == ["good"]


def test_list_sessions_on_missing_dir(tmp_path: Path):
    assert SessionStore(tmp_path / "从未存在").list_sessions() == []


def test_latest_id(store: SessionStore):
    assert store.latest_id() is None
    store.save("only", _sample_messages())
    assert store.latest_id() == "only"


def test_delete_removes_both_files(store: SessionStore):
    store.save("gone", _sample_messages(), events=[])
    events_file = store.events_path_of("gone")
    if not events_file.exists():
        events_file.write_text("", encoding="utf-8")

    assert store.delete("gone") is True
    assert not store.path_of("gone").exists()
    assert not events_file.exists()


def test_delete_missing_returns_false(store: SessionStore):
    assert store.delete("没有这个") is False


# ======================================================================
# 错误处理
# ======================================================================


def test_load_missing_raises_with_actionable_message(store: SessionStore):
    with pytest.raises(SessionError) as excinfo:
        store.load("不存在")
    message = str(excinfo.value)
    assert "不存在" in message
    assert "/sessions" in message, "错误提示应告诉用户怎么去看已有会话"


def test_load_corrupt_raises_session_error(store: SessionStore):
    store.root.mkdir(parents=True, exist_ok=True)
    store.path_of("broken").write_text("{ 半截", encoding="utf-8")
    with pytest.raises(SessionError):
        store.load("broken")


def test_load_wrong_structure_raises(store: SessionStore):
    store.root.mkdir(parents=True, exist_ok=True)
    store.path_of("weird").write_text('{"foo": 1}', encoding="utf-8")
    with pytest.raises(SessionError):
        store.load("weird")


def test_save_is_atomic_no_tmp_left_behind(store: SessionStore):
    store.save("atomic", _sample_messages())
    leftovers = list(store.root.glob("*.tmp"))
    assert leftovers == [], f"临时文件没清干净：{leftovers}"


# ======================================================================
# 事件落盘
# ======================================================================


def test_save_with_events_writes_jsonl(store: SessionStore):
    from agent_harness.events import Event, read_events

    events = [
        Event(type="step_start", step=1, ts=1.0),
        Event(type="final_answer", step=1, ts=2.0, payload={"content": "ok"}),
    ]
    store.save("with-events", _sample_messages(), events=events)

    read_back = read_events("with-events", store.root)
    assert [e.type for e in read_back] == ["step_start", "final_answer"]
    assert read_back[1].payload["content"] == "ok"


# ======================================================================
# 与 harness 集成：resume 后继续对话
# ======================================================================


def test_resume_then_continue_conversation(store: SessionStore, dummy_config: Config):
    """完整走一遍：跑一轮 → 落盘 → 新进程恢复 → 继续追问，契约不破。"""
    registry = build_default_registry()
    llm = FakeLLM().push_tool("calculator", {"expression": "128*3"}).push_final("384")
    first = AgentHarness(llm, registry, dummy_config)
    assert first.run("128 乘 3") == "384"

    store.save("session-a", first.messages, model=dummy_config.model, turns=1)

    # 模拟"换了台机器/重开进程"：全新的 harness 实例
    llm2 = FakeLLM().push_final("你刚才问 128 乘 3")
    second = AgentHarness(llm2, registry, dummy_config)
    second.load_messages(store.load_messages("session-a"))

    assert second.run("我刚才问的是什么") == "你刚才问 128 乘 3"
    assert_messages_valid(second.messages)
    # 历史 5 条 + 新 user + 新 assistant = 7
    assert len(second.messages) == 7


def test_load_messages_replaces_system_prompt(store: SessionStore, dummy_config: Config):
    """恢复时应使用当前 harness 的 system prompt，而不是旧文件里的。"""
    old = _sample_messages()  # 首条为 "你是旅游助手"
    store.save("session-b", old)

    harness = AgentHarness(
        FakeLLM(),
        build_default_registry(),
        dummy_config,
        system_prompt="新的系统提示词",
    )
    harness.load_messages(store.load_messages("session-b"))

    assert harness.messages[0].role == "system"
    assert harness.messages[0].content == "新的系统提示词"
    assert len(harness.messages) == len(old), "只替换首条，不能增删消息"


def test_load_messages_inserts_system_when_absent(store: SessionStore, dummy_config: Config):
    harness = AgentHarness(FakeLLM(), build_default_registry(), dummy_config)
    harness.load_messages([Message.user("没有 system 的历史")])
    assert harness.messages[0].role == "system"
    assert harness.messages[1].role == "user"


def test_load_messages_resets_loop_counters(store: SessionStore, dummy_config: Config):
    """恢复后死循环计数必须清零，否则上一轮的重复会被误判。"""
    harness = AgentHarness(FakeLLM(), build_default_registry(), dummy_config)
    harness._call_counts["calculator:{}"] = 99
    harness.load_messages(_sample_messages())
    assert harness._call_counts == {}
