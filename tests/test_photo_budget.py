"""一轮回复的配图额度：用户 2026-11-13 定的「一个对话内上限五张」。

两个层次都要验：

1. 额度本身（``agent_harness.photo_budget``）—— 计数、清零、没有额度时无限；
2. ``spot_photos`` 真的照它办 —— 超了要 ``deferred`` 而不是说"没找到图"，
   因为模型会把"没找到"照抄成"这个地方没有照片"，那是**假话**。
"""

from __future__ import annotations

import json

import pytest

from agent_harness import photo_budget
from agent_harness.tools import travel


@pytest.fixture(autouse=True)
def _clean_budget():
    """额度是 contextvar，用例之间必须清干净，否则会串状态。"""
    photo_budget.end()
    yield
    photo_budget.end()


def _stub_photos(monkeypatch, calls: list[str]) -> None:
    """替身：每个点回一张图，并记下问过谁。"""

    def _ex(name, city="", theme="", want=1, parent=""):
        calls.append(name)
        url = f"/assets/spots/{name}.jpg"
        return (
            [
                {
                    "url": url,
                    "origin": f"https://x/{name}.jpg",
                    "source": "百度百科",
                    "markdown": f"![{name}]({url})",
                }
            ],
            "",
            None,
        )

    monkeypatch.setattr(travel, "_spot_photos_ex", _ex)


# --------------------------------------------------------------------------- #
# 额度本身
# --------------------------------------------------------------------------- #


def test_no_begin_means_no_limit():
    """脚本/测试直调没有"一轮"的概念 —— 不能因为没人开额度就一张不给。"""
    assert photo_budget.remaining() is None

    photo_budget.spend(99)  # 没有额度时花钱是空操作

    assert photo_budget.remaining() is None
    assert photo_budget.used() is None


def test_a_reply_gets_five_and_then_none_left():
    photo_budget.begin()
    assert photo_budget.remaining() == photo_budget.PHOTO_BUDGET == 5

    photo_budget.spend(3)
    assert photo_budget.remaining() == 2

    photo_budget.spend(2)
    assert photo_budget.remaining() == 0


def test_end_clears_the_budget():
    photo_budget.begin()
    photo_budget.spend(5)
    photo_budget.end()

    assert photo_budget.remaining() is None


# --------------------------------------------------------------------------- #
# spot_photos 照它办
# --------------------------------------------------------------------------- #


def test_without_a_budget_every_call_still_gets_its_pictures(monkeypatch):
    """没有额度时连续调两次、每次 3 个点，两次都要有图。"""
    calls: list[str] = []
    _stub_photos(monkeypatch, calls)
    points = [
        {"region": "杭州", "spot": "断桥残雪"},
        {"region": "杭州", "spot": "苏堤春晓"},
        {"region": "杭州", "spot": "雷峰塔"},
    ]

    first = json.loads(travel.spot_photos(points=points))
    second = json.loads(travel.spot_photos(points=points))

    assert len(first["photos"]) == 3
    assert len(second["photos"]) == 3


def test_the_second_call_in_one_reply_only_gets_what_is_left(monkeypatch):
    """一轮里先给 3 张，再要 3 个点 → 只补 2 张，剩下一个进 ``deferred``。"""
    calls: list[str] = []
    _stub_photos(monkeypatch, calls)
    photo_budget.begin()

    first = json.loads(
        travel.spot_photos(
            points=[
                {"region": "杭州", "spot": "断桥残雪"},
                {"region": "杭州", "spot": "苏堤春晓"},
                {"region": "杭州", "spot": "雷峰塔"},
            ]
        )
    )
    second = json.loads(
        travel.spot_photos(
            points=[
                {"region": "北京", "spot": "故宫"},
                {"region": "北京", "spot": "天坛"},
                {"region": "北京", "spot": "颐和园"},
            ]
        )
    )

    assert len(first["photos"]) == 3
    assert len(second["photos"]) == 2
    assert second["deferred"] == ["颐和园"]
    # 额度满了就不再联网 —— 第三个点根本没被问过
    assert "颐和园" not in calls


def test_an_exhausted_budget_says_so_instead_of_no_picture(monkeypatch):
    """额度用完 ≠ 没找到图。说错这一句，模型就会告诉用户"这里没有照片"。"""
    calls: list[str] = []
    _stub_photos(monkeypatch, calls)
    photo_budget.begin()
    photo_budget.spend(5)

    payload = json.loads(
        travel.spot_photos(points=[{"region": "北京", "spot": "故宫"}])
    )

    assert payload["photos"] == []
    assert payload["deferred"] == ["故宫"]
    assert payload["missing"] == []
    assert "5" in payload["hint"] and "maximum" in payload["hint"]
    assert calls == [], "额度用完后不该再联网"


def test_a_multi_shot_request_is_clamped_to_what_is_left(monkeypatch):
    """要 5 张、只剩 2 张额度 → 只按 2 张去抓，别抓回来再丢掉。"""
    asked: list[int] = []

    def _ex(name, city="", theme="", want=1, parent=""):
        asked.append(want)
        return ([], "", None)

    monkeypatch.setattr(travel, "_spot_photos_ex", _ex)
    photo_budget.begin()
    photo_budget.spend(3)

    travel.spot_photos(points=[{"region": "杭州", "spot": "西湖"}], count=5)

    assert asked == [2]


# --------------------------------------------------------------------------- #
# 单点“更多图片”：2026-12-17 放宽到 10 张，且只抬单点请求的额度
# --------------------------------------------------------------------------- #


def _many_photos(name: str, n: int = 10) -> list[dict]:
    return [
        {
            "url": f"/assets/spots/{name}{i}.jpg",
            "origin": f"https://x/{name}{i}.jpg",
            "source": "百度百科",
            "markdown": f"![{name}](/assets/spots/{name}{i}.jpg)",
        }
        for i in range(n)
    ]


def test_single_point_more_images_raises_the_reply_budget(monkeypatch):
    """单点明确要 10 张：want=10，本轮额度抬到 10，10 张都能贴出去。"""
    asked: list[int] = []

    def _ex(name, city="", theme="", want=1, parent=""):
        asked.append(want)
        return _many_photos(name, want), "", None

    monkeypatch.setattr(travel, "_spot_photos_ex", _ex)
    photo_budget.begin()

    payload = json.loads(
        travel.spot_photos(
            points=[{"region": "深圳", "spot": "市民中心"}], count=10
        )
    )

    assert asked == [10]
    assert len(payload["photos"]) == 10
    assert photo_budget.limit() == 10
    assert photo_budget.used() == 10
    assert photo_budget.remaining() == 0


def test_single_point_more_images_is_capped_at_ten(monkeypatch):
    seen: list[int] = []

    def _ex(name, city="", theme="", want=1, parent=""):
        seen.append(want)
        return _many_photos(name, want), "", None

    monkeypatch.setattr(travel, "_spot_photos_ex", _ex)
    photo_budget.begin()

    travel.spot_photos(points=[{"region": "深圳", "spot": "市民中心"}], count=99)

    assert seen == [10]


def test_multi_point_request_does_not_raise_the_budget(monkeypatch):
    """几个地点一起推荐时 count 仍被忽略：额度保持 5，每点一张。"""
    seen: dict[str, int] = {}

    def _ex(name, city="", theme="", want=1, parent=""):
        seen[name] = want
        return _many_photos(name, 1), "", None

    monkeypatch.setattr(travel, "_spot_photos_ex", _ex)
    photo_budget.begin()

    payload = json.loads(
        travel.spot_photos(
            points=[
                {"region": "深圳", "spot": "市民中心"},
                {"region": "深圳", "spot": "莲花山"},
            ],
            count=10,
        )
    )

    assert seen == {"市民中心": 1, "莲花山": 1}
    assert photo_budget.limit() == 5
    assert len(payload["photos"]) == 2


def test_region_still_capped_at_five_even_if_count_is_ten(monkeypatch):
    """区域图集本轮先不动：福田区 count=10 仍按 5 张封顶，额度也不抬。"""
    seen: list[int] = []

    def _ex(name, city="", theme="", want=1, parent=""):
        seen.append(want)
        return _many_photos(name, want), "", None

    monkeypatch.setattr(travel, "_spot_photos_ex", _ex)
    photo_budget.begin()

    travel.spot_photos(points=[{"region": "深圳", "spot": "福田区"}], count=10)

    assert seen == [5]
    assert photo_budget.limit() == 5
