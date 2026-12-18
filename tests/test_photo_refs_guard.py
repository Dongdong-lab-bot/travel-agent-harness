"""本地配图幻觉的三层防线（问题一，2026-12-17）。

覆盖：
1. 无工具调用却编造 ``/assets/spots/<hash>.jpg`` → 生成端拦截并纠正重试一次；
2. 第二次仍是假图 → 落库前删掉破图 markdown，不让不存在路径进入最终答案；
3. 真实存在的历史图片地址 → 原样放行，不触发重试；
4. 重试次数上限、max_steps、should_stop；
5. ``_remember_shown_photos`` 只登记真实文件或本轮 photos 产物里的文件。
"""

from __future__ import annotations

from conftest import assert_messages_valid

from agent_harness import AgentHarness, photo_refs
from agent_harness.config import Config
from agent_harness.fake_llm import FakeLLM
from agent_harness.tools import _images
from app import runs as app_runs
from app.runs import Run


FAKE = "7a0e8a0a9e6f6b5c.jpg"
FAKE2 = "3e1f6d4f4a2c9b7e.jpg"
REAL = "0123456789abcdef.jpg"


def _real_asset(name: str = REAL, tmp_path=None) -> str:
    _images.ASSET_DIR.mkdir(parents=True, exist_ok=True)
    path = _images.ASSET_DIR / name
    path.write_bytes(b"\xff\xd8\xff\xe0" + name.encode("utf-8"))
    return name


def _events(harness: AgentHarness, event_type: str):
    return [event for event in harness.events if event.type == event_type]


def test_fake_photo_triggers_one_retry_then_real_markdown_wins(registry, dummy_config):
    real = _real_asset()
    llm = FakeLLM()
    llm.push_final(f"这是深圳大学的图片：\n\n![深圳大学](/assets/spots/{FAKE})")
    llm.push_final(f"找到啦，这是实景图：\n\n![深圳大学](/assets/spots/{real})")

    harness = AgentHarness(llm, registry, dummy_config)
    answer = harness.run("深圳大学的图片")

    assert len(llm.calls) == 2, "只应纠正重试一次"
    assert FAKE not in answer
    assert f"![深圳大学](/assets/spots/{real})" in answer

    # 纠正的那次请求里：假回答仍在上下文中，后面跟着明确的校验提示
    second_messages = llm.calls[1]["messages"]
    assert any(
        m["role"] == "assistant" and FAKE in (m.get("content") or "")
        for m in second_messages
    )
    assert any(
        m["role"] == "user"
        and "图片引用校验未通过" in (m.get("content") or "")
        and FAKE in (m.get("content") or "")
        and "spot_photos" in (m.get("content") or "")
        for m in second_messages
    )

    invalids = _events(harness, "photo_ref_invalid")
    assert len(invalids) == 1
    assert invalids[0].payload["action"] == "retry"
    assert invalids[0].payload["missing"] == [FAKE]
    assert _events(harness, "final_answer")[-1].payload["content"] == answer

    # 重试成功后，中间那条假回答也应从 harness 上下文里清掉，避免下一轮继续模仿
    assistant_texts = [
        m.content or "" for m in harness.messages if m.role == "assistant"
    ]
    assert all(FAKE not in text for text in assistant_texts)
    assert_messages_valid(harness.messages)


def test_two_fake_answers_are_stripped_and_retry_is_capped(registry, dummy_config):
    llm = FakeLLM()
    llm.push_final(
        f"先看这张图：\n\n![深圳大学](/assets/spots/{FAKE})\n\n这条不应该成为最终答案。"
    )
    llm.push_final(
        f"还是这张图：\n\n![深圳大学](/assets/spots/{FAKE})\n\n"
        "这次没找到合适的图，你可以去学校官网看看。"
    )

    harness = AgentHarness(llm, registry, dummy_config)
    answer = harness.run("深圳大学的更多图片")

    assert len(llm.calls) == 2, "一次纠正机会用完后必须停止，不能无限重试"
    assert "/assets/spots/" not in answer
    assert FAKE not in answer
    assert "学校官网" in answer, "只删除假图，保留正常文字"
    assert _events(harness, "final_answer")[-1].payload["content"] == answer
    assert _events(harness, "final_answer")[-1].payload.get("photos_sanitized") is True

    invalids = _events(harness, "photo_ref_invalid")
    assert [event.payload["action"] for event in invalids] == ["retry", "removed"]
    assert invalids[1].payload["missing"] == [FAKE]
    # 两个 assistant 中间回答里的假链都清掉（纠正提示消息本身还会提到文件名）
    assistant_texts = [
        m.content or "" for m in harness.messages if m.role == "assistant"
    ]
    assert all(FAKE not in text for text in assistant_texts)
    assert_messages_valid(harness.messages)


def test_existing_local_photo_is_valid_without_retry(registry, dummy_config):
    real = _real_asset()
    answer_in = f"给你看这张实景图：\n\n![深圳大学](/assets/spots/{real})"
    llm = FakeLLM().push_final(answer_in)
    harness = AgentHarness(llm, registry, dummy_config)

    answer = harness.run("深圳大学的图片")

    assert len(llm.calls) == 1
    assert answer == answer_in
    assert _events(harness, "photo_ref_invalid") == []
    assert _events(harness, "final_answer")[-1].payload["content"] == answer_in


def test_max_steps_prevents_retry_and_returns_sanitized(registry):
    cfg = Config(api_key="test-key", max_steps=1)
    llm = FakeLLM().push_final(
        f"图片：\n\n![假图](/assets/spots/{FAKE})\n\n就这些啦。"
    )
    harness = AgentHarness(llm, registry, cfg)

    answer = harness.run("深圳大学的更多图片")

    assert len(llm.calls) == 1, "max_steps 用完时不再额外请求模型"
    assert "/assets/spots/" not in answer and FAKE not in answer
    assert "就这些啦" in answer
    invalids = _events(harness, "photo_ref_invalid")
    assert len(invalids) == 1 and invalids[0].payload["action"] == "removed"


def test_should_stop_is_respected_before_photo_retry(registry, dummy_config):
    llm = FakeLLM().push_final(f"![假图](/assets/spots/{FAKE})")
    original_chat = llm.chat
    state = {"stopped": False}

    def chat(*args, **kwargs):
        response = original_chat(*args, **kwargs)
        if len(llm.calls) == 1:
            state["stopped"] = True
        return response

    llm.chat = chat  # type: ignore[method-assign]
    harness = AgentHarness(llm, registry, dummy_config)
    harness.should_stop = lambda: state["stopped"]

    answer = harness.run("深圳大学的更多图片")

    assert answer == ""
    assert len(llm.calls) == 1, "用户已停止时绝不能再发一次纠正请求"
    assert _events(harness, "error")[-1].payload.get("stopped") is True


def test_strip_invalid_local_photos_variants(registry):
    # registry 只是让 conftest 的 autouse 夹具把 ASSET_DIR 指到 tmp_path
    _real_asset("keep.jpg")
    text = (
        "保留开头\n"
        "![真图](/assets/spots/keep.jpg)\n"
        "![假图带标题](/assets/spots/missing.jpg \"标题\")\n"
        "[假链接](/assets/spots/gone.png)\n"
        "裸地址 /assets/spots/ghost.webp?x=1\n\n\n"
        "保留结尾"
    )
    cleaned, missing = photo_refs.strip_invalid_local_photos(text)

    assert missing == ["missing.jpg", "gone.png", "ghost.webp"]
    assert "![真图](/assets/spots/keep.jpg)" in cleaned
    assert "缺失应保留的文字" not in cleaned
    assert "keep.jpg" in cleaned and "保留开头" in cleaned and "保留结尾" in cleaned
    assert "missing.jpg" not in cleaned and "gone.png" not in cleaned
    assert "ghost.webp" not in cleaned and "/assets/spots/ghost" not in cleaned
    assert "假链接" in cleaned, "普通链接只删目标：链接文字仍可读"
    assert "\n\n\n" not in cleaned
    assert cleaned == cleaned.strip()
    # 幂等：再清一次不会继续变化
    again, more = photo_refs.strip_invalid_local_photos(cleaned)
    assert again == cleaned and more == []


def test_remember_shown_photos_only_records_real_or_delivered_files(monkeypatch):
    _real_asset("real.jpg")
    _real_asset("artifact.jpg")  # 真实文件，模拟本轮 photos 产物已交付
    captured: list[dict] = []

    def fake_add(user_id, conversation_id, message_id, rows):
        captured.extend(rows)
        return len(rows)

    monkeypatch.setattr(app_runs.store, "add_shown_photos", fake_add)
    run = Run(
        run_id="r_test",
        conversation_id="c_test",
        user_id="u_test",
        assistant_message_id="m_test",
    )
    run.artifacts.append(
        {
            "kind": "photos",
            "payload": {
                "photos": [
                    {
                        "url": "/assets/spots/artifact.jpg",
                        "origin": "https://example.com/artifact.jpg",
                        "caption": "交付过的图",
                    }
                ]
            },
        }
    )
    answer = (
        "![真图](/assets/spots/real.jpg)\n"
        "![产物图](/assets/spots/artifact.jpg)\n"
        f"![假图](/assets/spots/{FAKE})\n"
        f"![另一张假图](/assets/spots/{FAKE2})"
    )

    app_runs._remember_shown_photos(run, answer)

    files = [row["file"] for row in captured]
    assert files == ["real.jpg", "artifact.jpg"]
    assert FAKE not in files and FAKE2 not in files


def test_remember_shown_photos_accepts_artifact_even_if_alias_path_missing(monkeypatch):
    """文档口径「真实存在或在 photos 产物里」：产物里登记过的文件允许入库。"""
    captured: list[dict] = []
    monkeypatch.setattr(
        app_runs.store,
        "add_shown_photos",
        lambda _u, _c, _m, rows: captured.extend(rows) or len(rows),
    )
    run = Run("r", "c", "u", "m")
    run.artifacts.append(
        {
            "kind": "photos",
            "payload": {
                "photos": [
                    {"url": "/assets/spots/from-artifact.jpg", "origin": "https://x/a.jpg"}
                ]
            },
        }
    )
    app_runs._remember_shown_photos(run, "![图](/assets/spots/from-artifact.jpg)")
    assert [row["file"] for row in captured] == ["from-artifact.jpg"]


def test_old_history_and_seed_rows_drop_fake_photos_when_restoring(
    registry, monkeypatch
):
    """旧库里已污染的正文/展示记录：恢复上下文前清理，不让模型继续照抄。"""
    from app import store

    _real_asset(REAL)
    manager = app_runs.RunManager()
    manager._llm = object()
    manager._registry = registry
    manager._agent_config = Config(api_key="test-key")
    monkeypatch.setattr(
        store,
        "list_messages",
        lambda *_a, **_k: [
            {
                "role": "assistant",
                "content": f"旧回答：\n\n![深圳大学](/assets/spots/{FAKE})\n\n保留文字",
            },
            {"role": "user", "content": "之前的问题"},
        ],
    )
    monkeypatch.setattr(
        store,
        "list_shown_photos",
        lambda *_a, **_k: [
            {"file": FAKE, "origin": "https://fake.example/a.jpg"},
            {"file": REAL, "origin": "https://real.example/a.jpg"},
        ],
    )

    harness = manager._harness_for("u_test", "c_test")

    assistant_messages = [m for m in harness.messages if m.role == "assistant"]
    assert len(assistant_messages) == 1
    assert FAKE not in (assistant_messages[0].content or "")
    assert "保留文字" in (assistant_messages[0].content or "")
    # 旧 shown_photos 里的假记录不再作为去重种子；真实落盘的那条保留
    seed_rows = harness.photo_seed() if harness.photo_seed else []
    assert [row["file"] for row in seed_rows] == [REAL]


def test_old_history_display_sanitized_without_touching_user_messages():
    from app.api import _sanitize_history_for_display

    messages = [
        {
            "role": "assistant",
            "content": f"旧图：\n\n![假图](/assets/spots/{FAKE})\n\n保留说明",
        },
        # 用户消息不做图链校验：即使用户原话里带了字面地址，也不能改他的输入
        {"role": "user", "content": f"这是一段用户原话 /assets/spots/{FAKE}"},
    ]
    _sanitize_history_for_display(messages)

    assert FAKE not in messages[0]["content"]
    assert "保留说明" in messages[0]["content"]
    assert messages[1]["content"] == f"这是一段用户原话 /assets/spots/{FAKE}"
