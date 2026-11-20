"""API 层测试：路由形状、错误码、SSE 回放、静态文件。

**不发起真实的 Agent 运行**（那要几十秒并打外网）。run 相关的路径靠手动塞
状态来验证：``409 busy`` 塞一个 Run 进管理器，SSE 回放靠直接往 events 表写。
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app import db, store
from app.config import AppConfig
from app.runs import Run, manager


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    cfg = replace(AppConfig(), db_path=tmp_path / "api.db", dev_auto_login=True)
    db.init_db(cfg)

    from app.api import create_app

    app = create_app(cfg)
    with TestClient(app) as c:
        yield c

    manager._runs.clear()
    db.reset_connections()


def _new_conv(client, title="测试"):
    res = client.post("/api/conversations", json={"title": title})
    assert res.status_code == 200
    return res.json()


# --------------------------------------------------------------------------- #
# 基础
# --------------------------------------------------------------------------- #


def test_health_and_state(client):
    assert client.get("/api/health").json()["ok"] is True

    state = client.get("/api/state").json()
    assert state["user"]["id"] == "u_demo"
    assert len(state["tools"]) >= 10


def test_dev_mode_means_no_login_required(client):
    """契约 D-5：开发期不用登录，但代码里已经到处都有 user_id。"""
    assert client.get("/api/conversations").status_code == 200


# --------------------------------------------------------------------------- #
# 会话
# --------------------------------------------------------------------------- #


def test_create_list_get(client):
    conv = _new_conv(client, "深圳两天")
    assert conv["title"] == "深圳两天"

    listed = client.get("/api/conversations").json()["items"]
    assert [c["id"] for c in listed] == [conv["id"]]

    got = client.get(f"/api/conversations/{conv['id']}").json()
    assert got["messages"] == []
    assert got["running"] is False


def test_unknown_conversation_is_404_not_403(client):
    """403 会泄露"这个 id 存在"，所以越权统一按 404 处理。"""
    res = client.get("/api/conversations/c_nope")
    assert res.status_code == 404

    res = client.post("/api/conversations/c_nope/messages", json={"text": "在吗"})
    assert res.status_code == 404


def test_empty_text_is_rejected(client):
    conv = _new_conv(client)
    res = client.post(f"/api/conversations/{conv['id']}/messages", json={"text": "   "})
    assert res.status_code in (400, 422)


def test_a_second_run_in_the_same_conversation_returns_409(client):
    conv = _new_conv(client)
    manager._runs[conv["id"]] = Run(
        run_id="r_x",
        conversation_id=conv["id"],
        user_id="u_demo",
        assistant_message_id="m_x",
    )
    try:
        res = client.post(f"/api/conversations/{conv['id']}/messages", json={"text": "你好"})
        assert res.status_code == 409
        assert res.json()["error"] == "busy"
    finally:
        manager._runs.pop(conv["id"], None)


def test_the_title_follows_the_first_message(client):
    conv = _new_conv(client, title="新对话")
    # 只改标题，不发消息：验证"第一句当标题"用的纯函数没把长句塞爆
    title = store.title_from_text("我想去深圳玩两天，带爸妈一起，预算三千")
    assert title.startswith("我想去深圳玩两天")
    assert title.endswith("…") and len(title) <= 19
    assert len(store.title_from_text("a" * 100)) <= 19
    assert client.get(f"/api/conversations/{conv['id']}").json()["title"] == "新对话"


# --------------------------------------------------------------------------- #
# 搜索（回归：字面量路由不能被 /{id} 吃掉）
# --------------------------------------------------------------------------- #


def test_search_route_is_not_swallowed_by_the_id_route(client):
    conv = _new_conv(client)
    store.append_message(conv["id"], "user", "深圳技术大学图书馆怎么走")

    res = client.get("/api/conversations/search?q=技术大学")
    assert res.status_code == 200, "字面量路由必须注册在 /{conversation_id} 之前"
    assert len(res.json()["items"]) == 1


# --------------------------------------------------------------------------- #
# SSE
# --------------------------------------------------------------------------- #


def _seed_events(conv_id, n=3):
    for i in range(n):
        store.append_event(
            conv_id,
            "r_seed",
            "step_start" if i == 0 else "tool_result",
            i + 1,
            {"n": i},
            1000.0 + i,
        )


def test_sse_frame_carries_an_id_for_resume():
    """``id:`` 是断线续传的前提：浏览器重连时会把最后一个 id 放进 Last-Event-ID。"""
    from app.api import _sse

    frame = _sse({"id": 42, "type": "tool_result", "payload": {}})
    text = frame.decode("utf-8")
    assert text.startswith("id: 42\n")
    assert text.endswith("\n\n")
    assert json.loads(text.split("data: ", 1)[1])["type"] == "tool_result"

    # message_done 这类没有库内 id 的帧不能伪造成 0，否则续传会从头重放
    no_id = _sse({"type": "message_done", "payload": {}}).decode("utf-8")
    assert not no_id.startswith("id: ")


def test_events_can_be_replayed_from_the_database(client):
    """断线重连的数据基础：事件落库后能按 id 往后取。"""
    conv = _new_conv(client)
    _seed_events(conv["id"], 3)

    events = store.list_events_after("u_demo", conv["id"], after_id=0)
    assert [e["payload"]["n"] for e in events] == [0, 1, 2]

    later = store.list_events_after("u_demo", conv["id"], after_id=int(events[1]["id"]))
    assert [e["payload"]["n"] for e in later] == [2]


def test_stream_rejects_an_unknown_conversation(client):
    """流式端点也要过归属校验，否则可以靠它探测别人的会话是否存在。"""
    assert client.get("/api/conversations/c_nope/stream").status_code == 404


# --------------------------------------------------------------------------- #
# 产物 / 记忆
# --------------------------------------------------------------------------- #


def test_artifacts_are_listed_and_fetched_by_id(client):
    conv = _new_conv(client)
    art = store.add_artifact(conv["id"], None, "budget", {"total": 100}, title="估算")

    listed = client.get(f"/api/conversations/{conv['id']}/artifacts").json()["items"]
    assert listed[0]["kind"] == "budget"

    full = client.get(f"/api/artifacts/{art['id']}").json()
    assert full["payload"]["total"] == 100


def test_memories_add_and_delete(client):
    created = client.post("/api/me/memories", json={"key": "作息", "value": "早起"}).json()
    assert len(client.get("/api/me/memories").json()["items"]) == 1
    assert client.delete(f"/api/me/memories/{created['id']}").json()["ok"] is True
    assert client.get("/api/me/memories").json()["items"] == []


def test_profile_patch_returns_the_merged_view(client):
    client.patch("/api/me/profile", json={"home_city": "深圳"})
    body = client.patch("/api/me/profile", json={"transport_pref": "transit"}).json()
    assert body["home_city"] == "深圳"
    assert body["transport_pref"] == "transit"


# --------------------------------------------------------------------------- #
# 静态文件
# --------------------------------------------------------------------------- #


def test_spa_fallback_and_legacy_demo_both_serve(client):
    root = client.get("/")
    assert root.status_code == 200
    assert "旅小游" in root.text

    # /c/xxx 这种前端路由也要返回 shell（否则刷新就 404）
    deep = client.get("/c/c_abc")
    assert deep.status_code == 200
    assert "<!DOCTYPE html>" in deep.text

    legacy = client.get("/demo")
    assert legacy.status_code == 200
    assert "旅小游" in legacy.text or "<html" in legacy.text.lower()


def test_static_assets_are_served(client):
    for path in ("/app.js", "/style.css", "/md.js", "/chat.js", "/tabs.js", "/route_map.js"):
        assert client.get(path).status_code == 200, path


# --------------------------------------------------------------------------- #
# 地图（路线折线）
# --------------------------------------------------------------------------- #


def test_state_exposes_browser_map_key(client):
    """网页底图要的**浏览器端** AK 必须由 /api/state 下发，否则地图永远空着。"""
    state = client.get("/api/state").json()
    assert "map_key" in state
    assert isinstance(state["map_key"], str)


def test_state_exposes_home_city_for_map_fallback(client):
    """定位三级兜底的最后一级要城市名，前端启动时就得拿到（不然只能落到全国视图）。"""
    state = client.get("/api/state").json()
    assert "home_city" in state
    assert isinstance(state["home_city"], str)


def test_route_path_rejects_swapped_or_junk_coords(client):
    bad = [
        "?mode=driving&from=104.06,30.65&to=30.64,104.08",  # 经纬度写反
        "?mode=driving&from=x,y&to=30.64,104.08",
        "?mode=driving&from=30.64,104.08",                  # 缺 to
    ]
    for query in bad:
        assert client.get("/api/route_path" + query).status_code in (400, 422), query


def test_route_path_returns_geometry(client, monkeypatch):
    from app import mapview

    monkeypatch.setattr(
        mapview,
        "route_path",
        lambda mode, origin, destination: {
            "ok": True,
            "mode": mode,
            "source": "baidu_lbs",
            "points": [{"lat": 30.65, "lng": 104.06}, {"lat": 30.64, "lng": 104.08}],
            "cached": False,
        },
    )
    res = client.get("/api/route_path?mode=driving&from=30.65,104.06&to=30.64,104.08")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert len(body["points"]) == 2


def test_route_path_reports_unsupported_mode_without_failing_the_request(client):
    res = client.get("/api/route_path?mode=transit&from=30.65,104.06&to=30.64,104.08")
    assert res.status_code == 200
    assert res.json()["ok"] is False
    assert res.json()["reason"] == "unsupported"


def test_city_center_returns_point(client, monkeypatch):
    """定位全失败时前端靠这个接口落回城市，不能 404 也不能 500。"""
    from app import mapview

    monkeypatch.setattr(
        mapview,
        "city_point",
        lambda name: {
            "ok": True,
            "name": name,
            "lat": 22.5484,
            "lng": 114.0645,
            "source": "baidu_lbs",
            "cached": False,
        },
    )
    res = client.get("/api/city_center?name=深圳")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["name"] == "深圳"
    assert body["lat"] == 22.5484


def test_city_center_requires_a_name(client):
    assert client.get("/api/city_center").status_code == 422
    assert client.get("/api/city_center?name=").status_code == 422


def test_clear_memories_endpoint(client):
    """DELETE /api/me/memories 不能落到 /{memory_id} 那条路由上。"""
    client.post("/api/me/memories", json={"key": "作息", "value": "早起"})
    client.post("/api/me/memories", json={"key": "忌口", "value": "不吃辣"})
    res = client.delete("/api/me/memories")
    assert res.status_code == 200
    assert res.json()["deleted"] == 2
    assert client.get("/api/me/memories").json()["items"] == []


def test_artifact_list_exposes_message_id_for_bubble_fallback(client):
    """前端要靠 message_id 把配图挂回对应气泡（模型漏贴时的兜底）。"""
    conv = _new_conv(client)
    msg = store.append_message(conv["id"], "assistant", "图来啦")
    store.add_artifact(conv["id"], msg["id"], "photos", {"photos": []})

    items = client.get(f"/api/conversations/{conv['id']}/artifacts").json()["items"]
    assert items[0]["message_id"] == msg["id"]



def test_transit_path_returns_legs(client, monkeypatch):
    """公交走自己的接口：一段行程里有多种交通方式，``points`` 表达不了。"""
    from app import mapview

    monkeypatch.setattr(
        mapview,
        "transit_path",
        lambda origin, destination: {
            "ok": True,
            "mode": "transit",
            "source": "tencent_lbs",
            "legs": [
                {"kind": "walk", "points": [{"lat": 30.65, "lng": 104.06},
                                            {"lat": 30.657, "lng": 104.065}]},
                {"kind": "ride", "vehicle": "subway", "line": "地铁1号线",
                 "points": [{"lat": 30.657, "lng": 104.065},
                            {"lat": 30.633, "lng": 104.066}]},
            ],
            "cached": False,
        },
    )
    res = client.get("/api/transit_path?from=30.65,104.06&to=30.64,104.08")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert [leg["kind"] for leg in body["legs"]] == ["walk", "ride"]


def test_transit_path_rejects_swapped_or_junk_coords(client):
    bad = [
        "?from=104.06,30.65&to=30.64,104.08",   # 经纬度写反
        "?from=x,y&to=30.64,104.08",
        "?from=30.64,104.08",                    # 缺 to
    ]
    for query in bad:
        assert client.get("/api/transit_path" + query).status_code in (400, 422), query


def test_intercity_returns_the_whole_chain(client, monkeypatch):
    """跨城接口把一段"深圳→北京"展开成接驳 + 城际 + 接驳，票据信息一并带回。"""
    from app import intercity as app_intercity

    monkeypatch.setattr(
        app_intercity,
        "intercity_path",
        lambda origin, destination, mode, date: {
            "ok": True,
            "mode": "rail",
            "legs": [
                {"kind": "walk", "points": [{"lat": 22.5375, "lng": 113.9733},
                                            {"lat": 22.54, "lng": 113.98}]},
                {"kind": "ride", "vehicle": "rail", "line": "G79",
                 "points": [{"lat": 22.615, "lng": 114.035},
                            {"lat": 39.8949, "lng": 116.3212}]},
            ],
            "option": {"code": "G79", "depart": "08:00", "arrive": "16:08"},
            "timing": {"must_leave_by": "06:30", "feasible": True},
            "cached": False,
        },
    )
    res = client.get(
        "/api/intercity?from=22.5375,113.9733&to=39.9163,116.3972&mode=rail&date=2026-11-22"
    )
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert [leg["kind"] for leg in body["legs"]] == ["walk", "ride"]
    assert body["option"]["code"] == "G79"
    assert body["timing"]["must_leave_by"] == "06:30"


def test_intercity_rejects_bad_coords(client):
    for query in [
        "?from=113.9733,22.5375&to=39.9163,116.3972",   # 经纬度写反
        "?from=x,y&to=39.9163,116.3972",
        "?from=22.5375,113.9733",                        # 缺 to
    ]:
        assert client.get("/api/intercity" + query).status_code in (400, 422), query
