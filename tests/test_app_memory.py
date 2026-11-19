"""偏好抽取测试（契约 9 的「记忆抽取」）。

守的重点是**不记错**：抽不到就空手而归，比抽一条错的强。
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from app import db, memory, persona, store
from app.config import AppConfig


@pytest.fixture
def appdb(tmp_path):
    cfg = replace(AppConfig(), db_path=tmp_path / "m.db")
    db.init_db(cfg)
    yield cfg
    db.reset_connections()


@pytest.fixture
def uid(appdb):
    return appdb.demo_user_id


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("我习惯早起，最好八点前出发", [("习惯", "早起")]),
        ("我不吃辣，随便找家店就行", [("忌口", "辣")]),
        ("我对海鲜过敏", [("过敏", "海鲜")]),
        ("带爸妈去杭州三天", []),  # 没写"我带"，不猜
        ("我带爸妈去杭州三天", [("同行人", "爸妈")]),
    ],
)
def test_extract_patterns(text, expected):
    assert memory.extract(text) == expected


def test_extract_ignores_questions_and_half_sentences():
    assert memory.extract("我喜欢什么呀？") == []
    assert memory.extract("我喜欢") == []
    assert memory.extract("") == []


def test_extract_caps_per_message():
    text = "我喜欢爬山，我喜欢看海，我喜欢吃面，我不吃香菜"
    assert len(memory.extract(text)) == memory.MAX_PER_MESSAGE


def test_extract_drops_overlong_values():
    long_text = "我喜欢" + "很" * 40
    assert memory.extract(long_text) == []


def test_remember_from_turn_writes_inferred_memory(appdb, uid):
    added = memory.remember_from_turn(uid, "我不吃辣")
    assert len(added) == 1
    item = store.list_memories(uid)[0]
    assert item["source"] == "inferred"
    assert item["confidence"] == memory.CONFIDENCE


def test_remember_from_turn_is_idempotent(appdb, uid):
    memory.remember_from_turn(uid, "我不吃辣")
    again = memory.remember_from_turn(uid, "我不吃辣")
    assert again == []
    assert len(store.list_memories(uid)) == 1


def test_extracted_memory_joins_next_turn_prompt(appdb, uid):
    """抽到的偏好要能进下一轮的 system prompt，否则记忆就是死的。"""
    memory.remember_from_turn(uid, "我对海鲜过敏")
    block = persona.for_user(uid)
    assert "过敏" in block and "海鲜" in block
    assert "我猜的" in block


def test_low_confidence_memory_stays_out_of_prompt(appdb, uid):
    store.add_memory(uid, "偏好", "喜欢山", source="inferred", confidence=0.5)
    assert persona.for_user(uid) == ""
