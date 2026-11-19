"""配图"已展示"记录的作用域与时机（2026-11-16 修复）。

守的是这条口径：**只有真正出现在助手回答正文里的图，才算用户看过。**
工具返回只是候选，不能因此把后面的会话/轮次全压住。
"""

from __future__ import annotations

import json

import pytest

from agent_harness import photo_shown


@pytest.fixture(autouse=True)
def _clean():
    photo_shown.reset()
    yield
    photo_shown.reset()


def test_tool_output_alone_does_not_count_as_shown():
    """工具结果里有图、助手正文没贴 —— 用户其实没看到，不能算已展示。"""
    tool = json.dumps(
        {"photos": [{"url": "/assets/spots/a.jpg", "origin": "https://x/a.jpg"}]}
    )
    photo_shown.begin([("tool", tool)])
    assert photo_shown.seen(["f:a.jpg"]) is False


def test_assistant_text_counts_and_is_immediate():
    photo_shown.begin([("assistant", "看图：![深圳湾公园](/assets/spots/a.jpg)")])
    assert photo_shown.seen(["f:a.jpg"]) is True
    # 种子的时间戳必须跨过"同轮 15 秒宽限"，否则下一轮开头 15 秒还会重复给
    assert photo_shown.seen(["f:a.jpg"], min_age=15) is True


def test_two_conversations_do_not_suppress_each_other():
    photo_shown.begin([("assistant", "![x](/assets/spots/a.jpg)")])
    assert photo_shown.seen(["f:a.jpg"]) is True

    photo_shown.end()
    photo_shown.begin([])  # 另一个会话：没有任何历史
    assert photo_shown.seen(["f:a.jpg"]) is False


def test_mark_is_not_treated_as_shown_inside_a_run():
    """本轮工具返回的图只进 claimed：同一轮的第二次调用还能拿到（宽限语义）。"""
    photo_shown.begin([])
    photo_shown.mark("sha1:abc", "https://x/a.jpg", "a.jpg")
    assert photo_shown.seen(["sha1:abc", "f:a.jpg"]) is False
    # 但选图阶段要能知道"这张刚发过"，用于换角度
    assert "https://x/a.jpg" in photo_shown.origins()


def test_mark_counts_without_begin():
    """脚本 / 单测直调工具时没有 begin()，退回旧语义：记了就算看过。"""
    photo_shown.mark("k1", "", "a.jpg")
    assert photo_shown.seen(["k1"]) is True
    assert photo_shown.seen(["f:a.jpg"]) is True


def test_origins_only_include_pictures_that_were_actually_shown():
    """``tool`` 里的 url→origin 映射只给正文出现过的文件名配 origin。"""
    tool = json.dumps(
        {
            "photos": [
                {"url": "/assets/spots/a.jpg", "origin": "https://x/a.jpg"},
                {"url": "/assets/spots/b.jpg", "origin": "https://x/b.jpg"},
            ]
        }
    )
    photo_shown.begin([("tool", tool), ("assistant", "![a](/assets/spots/a.jpg)")])
    got = photo_shown.origins()
    assert "https://x/a.jpg" in got
    assert "https://x/b.jpg" not in got


def test_end_clears_context():
    photo_shown.begin([("assistant", "![x](/assets/spots/a.jpg)")])
    photo_shown.end()
    assert photo_shown.is_active() is False
    assert photo_shown.seen(["f:a.jpg"]) is False
