"""同一段行程短时间内重复提问：不再重新规划/查车次（2026-12-24）。"""

from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app import db, runs, store
from app.config import AppConfig


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    cfg = replace(AppConfig(), db_path=tmp_path / "repeat.db", dev_auto_login=True)
    db.init_db(cfg)

    from app.api import create_app

    app = create_app(cfg)
    with TestClient(app) as client:
        uid = client.get("/api/state").json()["user"]["id"]
        conv = client.post("/api/conversations", json={"title": "遵义"}).json()
        yield uid, conv["id"]

    runs.manager._runs.clear()
    db.reset_connections()


def test_repeat_route_request_returns_reminder_instead_of_replanning(env):
    uid, cid = env
    store.append_message(cid, "user", "要从现在的位置到遵义的全程")
    a1 = store.append_message(cid, "assistant", "路线已经给过了")
    store.add_artifact(cid, a1["id"], "route", {"from": {"name": "坪山区创景路"}, "to": {"name": "遵义站"}})

    first = runs._repeat_route_reply(uid, cid, "要从现在的位置到遵义的路线")
    assert "小游已经给出了哦，快去看看吧" in first

    # 换了目的地 / 换了出发地都不是同一段行程，照常重新规划
    assert runs._repeat_route_reply(uid, cid, "从现在的位置到贵阳的路线") == ""
    assert runs._repeat_route_reply(uid, cid, "从深圳北到遵义站的高铁") == ""
    # 不是行程类提问也不拦
    assert runs._repeat_route_reply(uid, cid, "遵义天气怎么样") == ""


def test_repeat_route_window_expires(env, monkeypatch):
    uid, cid = env
    store.append_message(cid, "user", "要从现在的位置到遵义的全程")
    a1 = store.append_message(cid, "assistant", "路线已经给过了")
    store.add_artifact(cid, a1["id"], "route", {"from": {"name": "坪山区创景路"}, "to": {"name": "遵义站"}})

    # 窗口设成负数相当于"已过期"：还是同一句话，但不能一直拦着
    monkeypatch.setattr(runs, "REPEAT_ROUTE_WINDOW_S", -1)
    assert runs._repeat_route_reply(uid, cid, "从现在的位置到遵义的路线") == ""


def test_repeat_route_needs_previous_route_or_train_artifact(env):
    uid, cid = env
    store.append_message(cid, "user", "从现在的位置到遵义的路线")
    store.append_message(cid, "assistant", "只说了文字、没有出路线")
    # 没有路线 / 车次产物 -> 不算"已经给出了"，要正常去规划
    assert runs._repeat_route_reply(uid, cid, "从现在的位置到遵义的路线") == ""


def test_repeat_route_followup_short_message_matches(env):
    uid, cid = env
    store.append_message(cid, "user", "要从现在的位置到遵义的全程")
    a1 = store.append_message(cid, "assistant", "路线已经给过了")
    store.add_artifact(cid, a1["id"], "route", {"from": {"name": "坪山区创景路"}, "to": {"name": "遵义站"}})

    # 短跟进（「要路线」）：本身就是行程意图，且上一轮刚给过路线
    assert "小游已经给出了哦" in runs._repeat_route_reply(uid, cid, "要路线")
