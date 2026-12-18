"""单轮工具缓存：重复 search / poi_info 不重复联网（问题二 P1）。"""

from __future__ import annotations

import json

import pytest

from agent_harness import tool_cache
from agent_harness.tools import travel, web_search


@pytest.fixture(autouse=True)
def _reset_cache():
    tool_cache.end()
    yield
    tool_cache.end()


def test_search_same_query_cached_only_inside_one_harness_turn(monkeypatch):
    calls: list[str] = []

    def fake_backend(query, pool):
        calls.append(query)
        return [{"title": "测试结果", "url": "https://example.com/a", "snippet": "s"}]

    monkeypatch.setattr(web_search, "backend_chain", lambda: [("fake", fake_backend)])

    # 不在 run 里：不缓存，每个测试/脚本调用都真实执行
    web_search.search("深圳 公园", 3)
    web_search.search("深圳 公园", 3)
    assert len(calls) == 2

    tool_cache.begin()
    first = web_search.search("深圳 公园", 3)
    second = web_search.search("  深圳 公园  ", 3)
    assert first == second
    assert len(calls) == 3, "同一轮内相同查询（去空白后）只请求一次"
    # 不同查询仍是另一条缓存
    web_search.search("深圳 博物馆", 3)
    assert len(calls) == 4
    tool_cache.end()

    web_search.search("深圳 公园", 3)
    assert len(calls) == 5, "一轮结束后缓存必须丢弃"


def test_poi_info_same_name_and_city_cached_inside_turn(monkeypatch):
    calls = {"search": 0, "fetch": 0}

    def fake_search(query, max_results=5):
        calls["search"] += 1
        return json.dumps(
            {
                "results": [
                    {
                        "title": "测试景点介绍",
                        "url": "https://example.com/poi",
                        "snippet": "门票与开放时间",
                    }
                ]
            },
            ensure_ascii=False,
        )

    def fake_fetch(url, max_chars=2000):
        calls["fetch"] += 1
        return json.dumps(
            {
                "title": "测试景点介绍",
                "content": "门票 40 元。开放时间 08:00-18:00。交通便利。",
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(travel, "search", fake_search)
    monkeypatch.setattr(travel, "fetch", fake_fetch)
    monkeypatch.setattr(travel, "_locate", lambda name, city: (None, "", ""))
    monkeypatch.setattr(travel, "_spot_photo", lambda name, city: (None, "test"))
    monkeypatch.setattr(travel, "_is_public_site", lambda name: False)

    tool_cache.begin()
    first = travel.poi_info("测试景点", "测试市")
    second = travel.poi_info(" 测试景点 ", " 测试市 ")
    assert first == second
    assert calls == {"search": 1, "fetch": 1}
    tool_cache.end()

    travel.poi_info("测试景点", "测试市")
    assert calls == {"search": 2, "fetch": 2}, "跨轮不缓存"
