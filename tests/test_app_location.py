"""「用当前位置」的附言构造（app/runs.py）。

附言只发给模型看：用户原话在前，方括号附言在后；脏坐标一律忽略。
"""

from __future__ import annotations

from app.runs import _location_note, _with_location


def test_no_location_leaves_the_text_untouched():
    assert _with_location("我在哪", None) == "我在哪"
    assert _location_note(None) == ""
    assert _location_note({}) == ""


def test_note_carries_coords_label_and_accuracy():
    note = _location_note(
        {"lat": 22.53456, "lng": 113.93812, "accuracy": 35, "label": "南山区科技中一路"}
    )
    assert "22.53456" in note and "113.93812" in note
    assert "GCJ-02" in note
    assert "南山区科技中一路" in note
    assert "35 米" in note


def test_blank_label_and_zero_accuracy_are_omitted():
    note = _location_note({"lat": 22.5, "lng": 113.9, "accuracy": 0, "label": ""})
    assert "逆地址解析" not in note
    assert "误差" not in note
    assert "22.5" in note


def test_label_newlines_are_flattened_and_length_capped():
    note = _location_note({"lat": 22.5, "lng": 113.9, "label": "深圳\n" + "长" * 200})
    assert "\n长" not in note
    assert "长" * 81 not in note


def test_out_of_range_or_bad_location_is_ignored():
    assert _location_note({"lat": 999, "lng": 113}) == ""
    assert _location_note({"lat": "abc", "lng": 113}) == ""


def test_user_text_stays_first_then_the_note():
    out = _with_location("我在哪", {"lat": 22.5, "lng": 113.9})
    assert out.startswith("我在哪\n\n[")
    assert "本条消息附带位置" in out
