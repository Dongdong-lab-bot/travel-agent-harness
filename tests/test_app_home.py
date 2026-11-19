"""首页接口与缓存（契约 4.5 / M6）。"""

from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app import db, home, store
from app.config import AppConfig
from app.runs import manager


@pytest.fixture(autouse=True)
def _clean_cache():
    home.reset_cache()
    yield
    home.reset_cache()


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    cfg = replace(AppConfig(), db_path=tmp_path / "home.db", dev_auto_login=True)
    db.init_db(cfg)

    from app.api import create_app

    app = create_app(cfg)
    with TestClient(app) as c:
        yield c

    manager._runs.clear()
    db.reset_connections()


# --------------------------------------------------------------------------- #
# 纯函数
# --------------------------------------------------------------------------- #


def test_known_city_has_three_recommendations_and_templates():
    payload = home.build_payload(city="杭州", nickname="东东")
    assert payload["city"] == "杭州"
    assert len(payload["recommendations"]) == 3
    assert {r["region"] for r in payload["recommendations"]} == {"杭州"}
    assert len(payload["templates"]) == 3
    assert "东东" in payload["subtitle"]


def test_unknown_city_still_gets_templates():
    """没有种子数据也不能空着 —— 空首页比保守模板更糟。"""
    payload = home.build_payload(city="景德镇")
    assert payload["recommendations"] == []
    assert payload["recommendation_source"] == "fallback"
    assert payload["city"] == "景德镇"
    assert len(payload["templates"]) == 3
    assert all("景德镇" in t["prompt"] for t in payload["templates"])


def test_home_city_used_when_no_city_given():
    payload = home.build_payload(home_city="成都")
    assert payload["city"] == "成都"
    assert payload["recommendations"][0]["name"] == "宽窄巷子"


def test_cache_counts_hits_and_misses():
    calls = {"n": 0}

    def build():
        calls["n"] += 1
        return {"v": calls["n"]}

    first = home.cached_payload("k", build)
    second = home.cached_payload("k", build)
    assert first == second
    assert calls["n"] == 1
    stats = home.stats()
    assert stats["miss"] == 1 and stats["hit"] == 1
    assert stats["hit_rate"] == 0.5


def test_cache_respects_ttl():
    home.cached_payload("k", lambda: {"v": 1}, ttl=0)
    home.cached_payload("k", lambda: {"v": 2}, ttl=0)
    assert home.stats()["hit"] == 0
    assert home.stats()["miss"] == 2


def test_empty_cache_stats_do_not_divide_by_zero():
    stats = home.stats()
    assert stats["hit_rate"] == 0.0


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #


def test_api_home_uses_query_city(client):
    res = client.get("/api/home?city=深圳")
    assert res.status_code == 200
    data = res.json()
    assert data["city"] == "深圳"
    assert data["recommendations"]
    assert set(data["cache"]) >= {"hit", "miss", "hit_rate", "ttl_seconds"}


def test_api_home_second_call_is_a_cache_hit(client):
    client.get("/api/home?city=杭州")
    data = client.get("/api/home?city=杭州").json()
    assert data["cache"]["hit"] >= 1


def test_api_home_falls_back_to_profile_city(client):
    client.patch("/api/me/profile", json={"home_city": "北京"})
    data = client.get("/api/home").json()
    assert data["city"] == "北京"
    assert data["recommendations"][0]["name"] == "故宫博物院"


def test_api_plan_builds_prompt_and_starts_run(client, monkeypatch):
    captured: dict = {}

    def fake_start(user_id, conversation_id, text):
        captured["text"] = text
        captured["cid"] = conversation_id
        captured["uid"] = user_id
        return {"run_id": "r_x", "user_message_id": "m_x", "assistant_message_id": "m_y"}

    monkeypatch.setattr("app.api.manager.start", fake_start)

    res = client.post(
        "/api/plan",
        json={
            "city": "杭州",
            "days": 3,
            "people": 2,
            "budget_level": "comfort",
            "transport": "transit",
            "must_go": ["西湖", "灵隐寺"],
        },
    )
    assert res.status_code == 202
    body = res.json()
    assert body["conversation_id"] == captured["cid"]
    text = captured["text"]
    assert "杭州" in text and "3天" in text and "2个人" in text
    assert "西湖" in text and "灵隐寺" in text
    assert store.get_conversation(captured["uid"], captured["cid"])


def test_api_plan_rejects_empty_city(client):
    res = client.post("/api/plan", json={"city": "", "days": 2, "people": 2})
    assert res.status_code == 422
