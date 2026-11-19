"""落库前的字面 ``<br>`` 规整。

用户看到的症状不是"换行丢了"，而是**页面上明晃晃地显示一排 ``<br>``**：
模型用 HTML 换行，前端旧版把整段先转义再拼标签，``<br>`` 就变成了字面文本。
前端已经改成先摊平再渲染，但 ``messages.content`` 是原始文本 —— 导出、转发、
搜索都绕过前端。所以真正的修法在写库那一刻。
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from app import db, store
from app.config import AppConfig
from app.text import normalize_markdown


@pytest.fixture
def appdb(tmp_path):
    cfg = replace(AppConfig(), db_path=tmp_path / "t.db")
    db.init_db(cfg)
    yield cfg
    db.reset_connections()


def test_br_becomes_a_real_newline():
    assert normalize_markdown("第一行<br>第二行") == "第一行\n第二行"
    assert normalize_markdown("A<br/>B<br />C") == "A\nB\nC"
    assert normalize_markdown("A<BR>B") == "A\nB"


def test_escaped_br_from_old_rows_is_also_fixed():
    """老消息里存的是 ``&lt;br&gt;``（被转义过一次），导出时同样是脏的。"""
    assert normalize_markdown("甲&lt;br&gt;乙") == "甲\n乙"
    assert normalize_markdown("甲&lt;br /&gt;乙") == "甲\n乙"


def test_trailing_spaces_and_nbsp_are_cleaned():
    assert normalize_markdown("甲<br> 乙") == "甲\n乙"
    assert normalize_markdown("甲&nbsp;乙") == "甲 乙"


def test_blank_runs_are_collapsed():
    assert normalize_markdown("甲<br><br><br><br>乙") == "甲\n\n乙"


def test_code_fence_is_left_alone():
    """解释 HTML 时写 ``<br>`` 是正文，不是换行 —— 围栏里一个字符都不许动。"""
    src = "看这段：\n```html\n第一行<br>第二行\n```\n就是这样"
    out = normalize_markdown(src)
    assert "<br>" in out
    assert "第一行<br>第二行" in out


def test_normalize_is_idempotent():
    once = normalize_markdown("甲<br>乙")
    assert normalize_markdown(once) == once


def test_store_writes_normalized_assistant_content(appdb):
    conv = store.create_conversation(appdb.demo_user_id, title="t")
    msg = store.append_message(conv["id"], "assistant", "甲<br>乙")
    assert msg["content"] == "甲\n乙"

    store.update_message(msg["id"], content="丙&lt;br&gt;丁")
    row = db.get_conn().execute(
        "SELECT content FROM messages WHERE id = ?", (msg["id"],)
    ).fetchone()
    assert row["content"] == "丙\n丁"


def test_user_message_is_not_touched(appdb):
    """用户自己打的 ``<br>`` 是原话，不许替人改。"""
    conv = store.create_conversation(appdb.demo_user_id, title="t")
    msg = store.append_message(conv["id"], "user", "我想看<br>这个")
    assert msg["content"] == "我想看<br>这个"
