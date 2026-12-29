"""个性化注入测试（契约第 9 节）。

守三件事：
1. 该进的进（画像字段、用户明说的记忆）；
2. 不该进的不进（低置信度推断、门牌级信息）；
3. 每轮重拼 —— 删掉的记忆下一轮立刻不出现（不缓存 persona）。
"""

from __future__ import annotations

from dataclasses import replace

import pytest

import time

import time

from app import db, persona, store
from app.config import AppConfig
from app.runs import manager
from app.runs import manager
from agent_harness import AgentHarness, Config as AgentConfig
from agent_harness.tools import build_default_registry


@pytest.fixture
def appdb(tmp_path):
    cfg = replace(AppConfig(), db_path=tmp_path / "t.db")
    db.init_db(cfg)
    yield cfg
    db.reset_connections()


@pytest.fixture
def uid(appdb):
    return appdb.demo_user_id


# --------------------------------------------------------------------------- #
# 拼装
# --------------------------------------------------------------------------- #


def test_empty_profile_and_memories_produce_nothing():
    assert persona.build_block({}, []) == ""
    assert persona.build_block(None, None) == ""


def test_profile_fields_carry_labels_and_readable_values():
    block = persona.build_block(
        {"home_city": "深圳", "wake_habit": "early", "transport_pref": "transit"}
    )
    assert "常住城市：深圳" in block
    assert "作息：早起型" in block
    assert "交通偏好：偏好公共交通" in block
    assert persona._HEADER in block


def test_door_number_level_place_is_dropped():
    """契约 9「禁止存」：home_place 只到区/街道，超长的不进提示词。"""
    block = persona.build_block({"home_place": "南山区科技园某某花园 3 栋 1201 室"})
    assert block == ""


def test_home_kind_and_saved_current_location_are_described():
    """常住地址性质（家/学校）与上次定位的当前位置都要进画像。"""
    block = persona.build_block(
        {
            "home_place": "南山区科技中一路",
            "home_kind": "school",
            "current_place": "福田区市民中心",
        }
    )
    assert "常住地址：南山区科技中一路" in block
    assert "常住地址性质：学校（用户说「回学校」就是回这里）" in block
    assert "上次定位的当前位置：福田区市民中心" in block
    assert "以当轮说的为准" in block


def test_user_memories_are_included():
    block = persona.build_block({}, [{"key": "忌口", "value": "不吃辣", "source": "user"}])
    assert "忌口：不吃辣" in block


def test_inferred_memory_needs_confidence_and_is_labelled():
    low = persona.build_block(
        {}, [{"key": "偏好", "value": "喜欢山", "source": "inferred", "confidence": 0.5}]
    )
    assert low == ""  # < 0.8 不参与

    high = persona.build_block(
        {}, [{"key": "偏好", "value": "喜欢山", "source": "inferred", "confidence": 0.9}]
    )
    assert "喜欢山（我猜的，未确认）" in high


def test_memories_are_capped():
    many = [
        {"key": f"k{i}", "value": f"v{i}", "source": "user"} for i in range(40)
    ]
    block = persona.build_block({}, many)
    assert block.count("\n- ") == persona.MAX_MEMORIES


# --------------------------------------------------------------------------- #
# 注入到 harness
# --------------------------------------------------------------------------- #


def _harness():
    return AgentHarness(object(), build_default_registry(), AgentConfig(api_key="test-key"))


def test_set_persona_appends_to_system_message():
    h = _harness()
    h.set_persona("## 关于这位用户\n- 常住城市：深圳")
    assert h.messages[0].role == "system"
    assert h.system_prompt.endswith("- 常住城市：深圳")
    assert h.messages[0].content == h.system_prompt


def test_set_persona_does_not_stack_across_turns():
    h = _harness()
    base_len = len(h._base_prompt)
    h.set_persona("- 常住城市：深圳")
    h.set_persona("- 常住城市：深圳")
    assert h.system_prompt.count("常住城市") == 1
    assert len(h.system_prompt) - base_len < 100


def test_set_persona_empty_restores_base_prompt():
    h = _harness()
    h.set_persona("- 常住城市：深圳")
    h.set_persona("")
    assert h.system_prompt == h._base_prompt


def test_deleted_memory_disappears_next_turn(appdb, uid):
    """契约 9「可删」：删掉之后重拼，下一轮的提示词里不能再有它。"""
    mem = store.add_memory(uid, "忌口", "不吃辣", source="user")
    assert "不吃辣" in persona.for_user(uid)

    assert store.delete_memory(uid, mem["id"])
    assert "不吃辣" not in persona.for_user(uid)


# --------------------------------------------------------------------------- #
# 接线：一轮 run 开始前把 persona 拼进去
# --------------------------------------------------------------------------- #


def test_run_start_injects_persona(appdb, uid, monkeypatch):
    """守的是 ``runs.start`` 里那一次 ``set_persona`` 调用 —— 少了它，
    /me 里填的偏好与记忆永远不会进模型，页面看着有、实际不生效。"""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    store.add_memory(uid, "忌口", "不吃辣", source="user")
    conv = store.create_conversation(uid, title="接线测试")
    seen: dict = {}

    class StubHarness(AgentHarness):
        def run(self, text):  # 不真的打模型
            seen["prompt"] = self.system_prompt
            return "好呀"

    monkeypatch.setattr("app.runs.AgentHarness", StubHarness)
    manager.configure(appdb)
    manager._harnesses.clear()
    try:
        manager.start(uid, conv["id"], "帮我排行程")
        deadline = time.time() + 10
        while manager.busy(conv["id"]) and time.time() < deadline:
            time.sleep(0.05)
    finally:
        manager._runs.clear()
        manager._harnesses.clear()

    assert "不吃辣" in seen.get("prompt", "")


# --------------------------------------------------------------------------- #
# 接线：一轮 run 开始前把 persona 拼进去
# --------------------------------------------------------------------------- #


def test_run_start_injects_persona(appdb, uid, monkeypatch):
    """守的是 ``runs.start`` 里那一次 ``set_persona`` 调用 —— 少了它，
    /me 里填的偏好与记忆永远不会进模型，页面看着有、实际不生效。"""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    store.add_memory(uid, "忌口", "不吃辣", source="user")
    conv = store.create_conversation(uid, title="接线测试")
    seen: dict = {}

    class StubHarness(AgentHarness):
        def run(self, text):  # 不真的打模型
            seen["prompt"] = self.system_prompt
            return "好呀"

    monkeypatch.setattr("app.runs.AgentHarness", StubHarness)
    manager.configure(appdb)
    manager._harnesses.clear()
    try:
        manager.start(uid, conv["id"], "帮我排行程")
        deadline = time.time() + 10
        while manager.busy(conv["id"]) and time.time() < deadline:
            time.sleep(0.05)
    finally:
        manager._runs.clear()
        manager._harnesses.clear()

    assert "不吃辣" in seen.get("prompt", "")
