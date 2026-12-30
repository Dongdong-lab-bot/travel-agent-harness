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


def test_profile_stores_home_map_point_kind_current_location_and_tip_flag(client):
    """我的页：常住地址的地图点/性质、当前位置、提醒气泡关闭标记都能落库。"""
    body = client.patch(
        "/api/me/profile",
        json={
            "home_place": "南山区科技中一路",
            "home_kind": "school",
            "home_lat": 22.5345,
            "home_lng": 113.9381,
            "current_place": "福田区市民中心",
            "current_lat": 22.5412,
            "current_lng": 114.057,
            "current_updated_at": 1767000000.0,
            "me_tip_dismissed": True,
        },
    ).json()
    assert body["home_place"] == "南山区科技中一路"
    assert body["home_kind"] == "school"
    assert abs(body["home_lat"] - 22.5345) < 1e-6
    assert abs(body["home_lng"] - 113.9381) < 1e-6
    assert body["current_place"] == "福田区市民中心"
    assert abs(body["current_lat"] - 22.5412) < 1e-6
    assert abs(body["current_lng"] - 114.057) < 1e-6
    assert body["current_updated_at"] == 1767000000.0
    assert body["me_tip_dismissed"] is True

    # 只改一个字段不会把坐标和「不再显示」冲掉
    body2 = client.patch("/api/me/profile", json={"home_kind": "home"}).json()
    assert body2["home_kind"] == "home"
    assert abs(body2["home_lat"] - 22.5345) < 1e-6
    assert body2["me_tip_dismissed"] is True

    # 非法性质被模型层拦住
    assert client.patch("/api/me/profile", json={"home_kind": "castle"}).status_code == 422


# --------------------------------------------------------------------------- #
# 静态文件
# --------------------------------------------------------------------------- #


def test_spa_fallback_serves_shell(client):
    """未命中静态文件就发 shell：``/`` 与 ``/c/xxx`` 都必须能刷新。

    老的 ``/demo`` 随旧前端一起删了（2026-11-24）—— 它当年只是"留着给验收脚本"，
    现在验收脚本也已经删掉，没有任何调用方。
    """
    root = client.get("/")
    assert root.status_code == 200
    assert "旅小游" in root.text

    # /c/xxx 这种前端路由也要返回 shell（否则刷新就 404）
    deep = client.get("/c/c_abc")
    assert deep.status_code == 200
    assert "<!DOCTYPE html>" in deep.text

    # 老 /demo 没有专门路由了：它现在只是被 SPA 兜底接住（与任意未知路径一样），
    # 不再返回旧页面。这里只确认"不会再发出旧前端"。
    demo = client.get("/demo")
    assert demo.status_code == 200
    assert "/map.js" not in demo.text


def test_static_assets_are_served(client):
    for path in ("/app.js", "/style.css", "/md.js", "/chat.js", "/tabs.js", "/route_map.js"):
        assert client.get(path).status_code == 200, path

    # 光有 200 不够：``text/plain`` 在 ``nosniff`` 下会被浏览器**拒绝执行**，
    # 页面整片白屏而控制台只说 MIME mismatch。这条盯的就是那个坑。
    js = client.get("/app.js")
    assert js.headers["content-type"].split(";")[0] == "application/javascript"


def test_frontend_files_must_be_revalidated(client):
    """前端静态文件必须带 ``Cache-Control: no-cache``。

    ``no-cache`` ≠ 不缓存，而是"用之前回来验一次"：命中也只回 304，几十字节。
    为什么非要它：前端没有构建步骤、文件名也不带内容哈希（``tabs.js`` 永远叫
    ``tabs.js``），浏览器会按启发式规则直接复用旧文件 —— 2026-11-26 就因此
    白排查了一轮：代码已经改好（卡片显示"地铁 + 五段色条"），用户刷新看到的
    还是缓存里的旧 ``tabs.js``（"公交 + 紫线"），被当成没修。

    index.html 也要带：它是唯一引用那些脚本的地方，它不刷新，脚本改了也没用。
    """
    for path in ("/app.js", "/tabs.js", "/route_map.js", "/style.css", "/"):
        resp = client.get(path)
        assert resp.headers.get("cache-control") == "no-cache", path


def test_shell_ships_versioned_assets(client):
    """``index.html`` 里的 ``?v=__VER__`` 必须换成真实版本号，且**不能带 ETag**。

    前一条只管"用前验一次"，可 ``FileResponse`` 会给 index.html 挂 ETag：
    浏览器发条件请求、命中 304，于是拿回的仍是**旧壳**，而旧壳引用的是不带
    版本号的 ``style.css`` / ``tabs.js`` —— 整套前端被钉死在某个历史版本，
    改多少个文件都没用（2026-11-26 "地图文字又透在底栏上"就是这么来的）。

    换 ``HTMLResponse`` 就没有 ETag；``?v=<mtime>`` 让文件一改 URL 就变。
    """
    resp = client.get("/")
    assert "__VER__" not in resp.text
    assert "?v=" in resp.text
    version = resp.text.split("?v=")[1].split('"')[0]
    assert version.isdigit() and version != "0", version
    assert "etag" not in {k.lower() for k in resp.headers}


def test_static_path_traversal_falls_back_to_shell(client):
    """``webapp/`` 外面的文件一发都不能出去。

    原来靠"后缀白名单 + 目录前缀"两道闸（``web_server.resolve_static``），现在只剩
    前缀判断这一道：``target.startswith(webapp)``。既然少了一道，就得有用例盯着 ——
    ``.env`` 里是两把 Key，``sessions/*.json`` 是别人的对话记录，漏一个都算事故。

    断言的不是 404：解析失败会**回落 shell**（History API 要求未知路径也能刷新），
    所以判据是"返回的是页面，且不含任何配置内容"。
    """
    for path in ("/../.env", "/%2e%2e/.env", "/..%2f.env", "/sub/../../.env"):
        res = client.get(path)
        assert res.status_code == 200, path
        assert "<!DOCTYPE html>" in res.text, path
        assert "TENCENT_MAP_KEY" not in res.text, path
        assert "BAIDU_MAP_AK" not in res.text, path
        assert "DEEPSEEK_API_KEY" not in res.text, path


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
        lambda mode, origin, destination, conv="": {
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
        lambda origin, destination, conv="": {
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


# ----------------------------------------------------------------------
# IP 定位（浏览器定位在国内网络整条不通时的自动兜底）
# ----------------------------------------------------------------------

def test_ip_location_endpoint_returns_payload(client, monkeypatch):
    """接口把 ``mapview.ip_point`` 的结果原样给出；本机地址要传空串。"""
    from app import mapview

    seen = []
    monkeypatch.setattr(
        mapview, "ip_point",
        lambda ip="": seen.append(ip) or {"ok": True, "city": "深圳市", "lat": 22.6, "lng": 114.0},
    )

    res = client.get("/api/ip_location")

    assert res.status_code == 200
    assert res.json()["city"] == "深圳市"
    assert seen == [""], "testclient 的 host 不是 IP，应归为空串（让腾讯按出口 IP 定位）"


def test_ip_location_prefers_forwarded_for(client, monkeypatch):
    """反向代理后面取 XFF 第一段；第二段是内网代理地址，不能用。"""
    from app import mapview

    seen = []
    monkeypatch.setattr(
        mapview, "ip_point", lambda ip="": seen.append(ip) or {"ok": False, "reason": "x"}
    )

    client.get("/api/ip_location", headers={"X-Forwarded-For": "8.8.8.8, 10.1.1.1"})

    assert seen == ["8.8.8.8"]


def test_private_addresses_are_not_sent_upstream():
    """``127.0.0.1`` / ``10.x`` / ``192.168.x`` 传给腾讯只会得到"未知"。"""
    from app.api import _client_ip

    class _Client:
        def __init__(self, host):
            self.host = host

    class _Req:
        def __init__(self, host):
            self.client = _Client(host)
            self.headers = {}

    for host in ("127.0.0.1", "10.0.0.5", "192.168.1.4", "172.16.0.2", "testclient"):
        assert _client_ip(_Req(host)) == "", host
    assert _client_ip(_Req("183.11.219.56")) == "183.11.219.56"


def test_reverse_geocode_endpoint_passes_coords(client, monkeypatch):
    """地图手动选点的落点 -> 地址。坐标原样透传，返回原样给出。"""
    from app import mapview

    seen = []
    monkeypatch.setattr(
        mapview,
        "reverse_point",
        lambda lat, lng: seen.append((lat, lng)) or {"ok": True, "label": "福田区福中三路"},
    )

    res = client.get("/api/reverse_geocode?lat=22.5431&lng=114.0579")

    assert res.status_code == 200
    assert res.json()["label"] == "福田区福中三路"
    assert seen == [(22.5431, 114.0579)]


def test_reverse_geocode_rejects_impossible_latitude(client):
    """纬度超出 ±90 直接 422，不把脏参数带到上游配额里。"""
    res = client.get("/api/reverse_geocode?lat=999&lng=114")
    assert res.status_code == 422


def test_route_path_passes_conv_through(client, monkeypatch):
    """""哪个会话在看"只是归属，不影响取数；不传也照常返回几何。"""
    from app import mapview

    seen = {}
    monkeypatch.setattr(
        mapview, "route_path",
        lambda mode, origin, destination, conv="": seen.update(conv=conv) or {
            "ok": True, "points": [{"lat": 30.65, "lng": 104.06}],
        },
    )

    res = client.get(
        "/api/route_path?mode=driving&from=30.65,104.06&to=30.64,104.08&conv=c_9"
    )

    assert res.status_code == 200
    assert seen["conv"] == "c_9"


def test_transit_path_passes_conv_through(client, monkeypatch):
    from app import mapview

    seen = {}
    monkeypatch.setattr(
        mapview, "transit_path",
        lambda origin, destination, conv="": seen.update(conv=conv) or {
            "ok": True, "legs": [],
        },
    )

    client.get("/api/transit_path?from=30.65,104.06&to=30.64,104.08&conv=c_9")

    assert seen["conv"] == "c_9"


def test_conv_longer_than_a_conversation_id_is_rejected(client):
    res = client.get(
        "/api/route_path?mode=driving&from=30.65,104.06&to=30.64,104.08&conv=" + "x" * 65
    )
    assert res.status_code == 422


def test_route_path_passes_conv_through(client, monkeypatch):
    """""哪个会话在看"只是归属，不影响取数；不传也照常返回几何。"""
    from app import mapview

    seen = {}
    monkeypatch.setattr(
        mapview, "route_path",
        lambda mode, origin, destination, conv="": seen.update(conv=conv) or {
            "ok": True, "points": [{"lat": 30.65, "lng": 104.06}],
        },
    )

    res = client.get(
        "/api/route_path?mode=driving&from=30.65,104.06&to=30.64,104.08&conv=c_9"
    )

    assert res.status_code == 200
    assert seen["conv"] == "c_9"


def test_transit_path_passes_conv_through(client, monkeypatch):
    from app import mapview

    seen = {}
    monkeypatch.setattr(
        mapview, "transit_path",
        lambda origin, destination, conv="": seen.update(conv=conv) or {
            "ok": True, "legs": [],
        },
    )

    client.get("/api/transit_path?from=30.65,104.06&to=30.64,104.08&conv=c_9")

    assert seen["conv"] == "c_9"


def test_conv_longer_than_a_conversation_id_is_rejected(client):
    res = client.get(
        "/api/route_path?mode=driving&from=30.65,104.06&to=30.64,104.08&conv=" + "x" * 65
    )
    assert res.status_code == 422


def test_route_versions_endpoint_numbers_plans(client):
    from app import store

    conv = store.create_conversation("u_demo")
    msg = store.append_message(conv["id"], "user", "规划")
    store.add_artifact(conv["id"], msg["id"], "route", {"segments": [{"mode": "driving"}]})

    res = client.get(f"/api/conversations/{conv['id']}/route_versions")

    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 1
    assert body["items"][0]["no"] == 1
    assert body["items"][0]["message_id"] == msg["id"]


def test_stay_versions_endpoint_lists_versions(client):
    from app import store

    conv = store.create_conversation("u_demo")
    msg = store.append_message(conv["id"], "user", "附近酒店")
    store.add_artifact(conv["id"], msg["id"], "lodging", {
        "keyword": "酒店", "results": [{"name": "某酒店"}]})

    res = client.get(f"/api/conversations/{conv['id']}/stay_versions")
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 1 and body["items"][0]["no"] == 1
    assert body["items"][0]["message_id"] == msg["id"]
    assert body["items"][0]["count"] == 1


def test_stay_versions_404_for_unknown_conversation(client):
    assert client.get("/api/conversations/c_nope/stay_versions").status_code == 404


def test_route_versions_404_for_unknown_conversation(client):
    assert client.get("/api/conversations/c_nope/route_versions").status_code == 404


def test_itinerary_versions_endpoint_lists_versions(client):
    """每次重新规划一版，带 artifact_id 供前端按需取那一版正文。"""
    from app import store

    conv = store.create_conversation("u_demo")
    m1 = store.append_message(conv["id"], "assistant", "第一版行程")
    m2 = store.append_message(conv["id"], "assistant", "第二版行程")
    a1 = store.add_artifact(
        conv["id"], m1["id"], "itinerary",
        {"days": 1, "itinerary": [{"day": 1}]},
    )
    a2 = store.add_artifact(
        conv["id"], m2["id"], "itinerary",
        {"days": 2, "itinerary": [{"day": 1}, {"day": 2}]},
    )

    res = client.get(f"/api/conversations/{conv['id']}/itinerary_versions")
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 2
    assert [v["message_id"] for v in body["items"]] == [m1["id"], m2["id"]]
    assert [v["no"] for v in body["items"]] == [1, 2]
    assert [v["artifact_id"] for v in body["items"]] == [a1["id"], a2["id"]]
    assert [v["days"] for v in body["items"]] == [1, 2]
    # 按 artifact_id 能取回那一版正文
    old = client.get(f"/api/artifacts/{a1['id']}").json()
    assert old["payload"]["days"] == 1


def test_itinerary_versions_404_for_unknown_conversation(client):
    assert client.get("/api/conversations/c_nope/itinerary_versions").status_code == 404


def test_budget_versions_endpoint_lists_versions(client):
    conv = store.create_conversation("u_demo")
    m1 = store.append_message(conv["id"], "assistant", "第一版预算")
    m2 = store.append_message(conv["id"], "assistant", "第二版预算")
    a1 = store.add_artifact(conv["id"], m1["id"], "budget", {"total": 3000, "breakdown": {"lodging": 1000}})
    a2 = store.add_artifact(conv["id"], m2["id"], "budget", {"total": 2600, "breakdown": {"lodging": 800}})

    res = client.get(f"/api/conversations/{conv['id']}/budget_versions")
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 2
    assert [v["message_id"] for v in body["items"]] == [m1["id"], m2["id"]]
    assert [v["no"] for v in body["items"]] == [1, 2]
    assert [v["artifact_id"] for v in body["items"]] == [a1["id"], a2["id"]]
    assert [v["total"] for v in body["items"]] == [3000, 2600]
    # 按 artifact_id 能取回那一版正文
    old = client.get(f"/api/artifacts/{a1['id']}").json()
    assert old["payload"]["total"] == 3000


def test_budget_versions_404_for_unknown_conversation(client):
    assert client.get("/api/conversations/c_nope/budget_versions").status_code == 404


def test_opening_keeps_latest_budget_even_with_many_photos(client):
    """图多了把预算挤出前 50 条产物时，opening 仍要带最新一版预算。"""
    conv = _new_conv(client)
    m1 = store.append_message(conv["id"], "assistant", "旧预算")
    store.add_artifact(conv["id"], m1["id"], "budget", {"total": 1000})
    m2 = store.append_message(conv["id"], "assistant", "新预算")
    newest = store.add_artifact(conv["id"], m2["id"], "budget", {"total": 2000})
    for _ in range(60):
        store.add_artifact(conv["id"], m2["id"], "photos", {"photos": []})

    pack = client.get(f"/api/conversations/{conv['id']}/opening").json()
    assert pack["artifacts"]["latest"]["budget"]["id"] == newest["id"]
    assert pack["artifacts"]["latest"]["budget"]["payload"]["total"] == 2000
    assert [v["message_id"] for v in pack["budget_versions"]] == [m1["id"], m2["id"]]


# --------------------------------------------------------------------------- #
# 产物自带的几何（2026-12-07）
# --------------------------------------------------------------------------- #
#
# 为什么要有这个接口：``plan_route`` 把"排这条路那一刻"的折线随产物落库了，
# 前端按键取回来画，卡片明细和地图折线必然是同一份快照。以前前端按起终点
# 另取一次，隔十几天腾讯首推从 9 号线变成 13 号线，两边就对不上了。


def _store_transit_geometry(key: str) -> None:
    store.geometry_put(
        key,
        kind="transit",
        mode="transit",
        origin="22.504090,113.953110",
        destination="22.478520,113.913370",
        payload={
            "ok": True,
            "mode": "transit",
            "source": "tencent",
            "legs": [
                {"kind": "ride", "line": "地铁9号线", "step": 1,
                 "points": [{"lat": 22.50409, "lng": 113.95311},
                            {"lat": 22.51, "lng": 113.95}]}
            ],
            "options": [
                {"variant": 0, "legs": [
                    {"kind": "ride", "line": "地铁9号线", "step": 1,
                     "points": [{"lat": 22.50409, "lng": 113.95311},
                                {"lat": 22.51, "lng": 113.95}]}
                ]}
            ],
        },
    )


def test_geometry_endpoint_returns_the_saved_snapshot(client):
    key = "transit|transit|22.504090,113.953110|22.478520,113.913370|abc123def456"
    _store_transit_geometry(key)

    res = client.get("/api/geometry", params={"key": key})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["options"][0]["legs"][0]["line"] == "地铁9号线"


def test_geometry_endpoint_reports_missing_without_404(client):
    """读不到要能让前端分支：返回 ``ok=False``，不是 404。"""
    res = client.get(
        "/api/geometry",
        params={"key": "transit|transit|1.000000,1.000000|2.000000,2.000000|ffffffffffff"},
    )
    assert res.status_code == 200
    assert res.json()["ok"] is False
    assert res.json()["reason"] == "missing"


def test_geometry_endpoint_rejects_foreign_keys(client):
    """这个接口不是任意 KV 读：只认自家两种前缀。"""
    assert client.get("/api/geometry", params={"key": "foo"}).status_code == 400
    assert client.get("/api/geometry", params={"key": "user|u_demo"}).status_code == 400


def test_create_app_binds_the_geometry_sink(client):
    """``create_app`` 必须把旁路接到 ``store``，否则产物永远拿不到 ``geometry_key``。"""
    from agent_harness.tools import map as tool_map

    assert tool_map._geometry_sink is not None
    assert tool_map._geometry_sink(
        key="transit|transit|22.504090,113.953110|22.478520,113.913370|bind000000001",
        kind="transit",
        mode="transit",
        origin="22.504090,113.953110",
        destination="22.478520,113.913370",
        payload={"ok": True, "legs": [], "options": []},
    ) is True
    got = client.get(
        "/api/geometry",
        params={"key": "transit|transit|22.504090,113.953110|22.478520,113.913370|bind000000001"},
    )
    assert got.json()["ok"] is True


# --------------------------------------------------------------------------- #
# 老卡片的「重新规划」（P9 第二步）
# --------------------------------------------------------------------------- #


def _fake_replan_payload(key="transit|transit|22.504090,113.953110|22.478520,113.913370|abc123def456"):
    body = {
        "from": {"name": "深圳湾公园", "location": {"lat": 22.50409, "lng": 113.95311}},
        "to": {"name": "海上世界", "location": {"lat": 22.47852, "lng": 113.91337}},
        "mode": "transit",
        "distance_meters": 6435,
        "duration_minutes": 35,
        "segments": [{"kind": "ride", "line": "地铁9号线", "stop_count": 1}],
        "source": "tencent_lbs",
    }
    if key:
        body["geometry_key"] = key
    return json.dumps(body, ensure_ascii=False)


def test_replan_creates_a_new_version_with_geometry(client, monkeypatch):
    """点「重新规划」= 直接产出新一版，不走模型（省一轮十几秒的对话）。"""
    from agent_harness.tools import map as tool_map

    monkeypatch.setattr(tool_map, "plan_route", lambda *a, **k: _fake_replan_payload())
    conv = _new_conv(client)

    res = client.post(
        f"/api/conversations/{conv['id']}/replan",
        json={"origin": "深圳湾公园", "destination": "海上世界", "mode": "transit"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["has_geometry"] is True

    # 版本表按 message_id 分组：没有消息就没有"第 N 版"，所以必须落一条
    versions = client.get(f"/api/conversations/{conv['id']}/route_versions").json()["items"]
    assert [v["message_id"] for v in versions] == [data["message_id"]]

    art = client.get(f"/api/artifacts/{data['artifact_id']}").json()
    assert art["payload"]["mode"] == "transit"
    assert art["payload"]["geometry_key"].endswith("abc123def456")


def test_replan_reports_when_geometry_still_missing(client, monkeypatch):
    """落库失败（没有键）时不能说"已重新规划"就完事 —— 前端要能提示仍不同源。"""
    from agent_harness.tools import map as tool_map

    monkeypatch.setattr(tool_map, "plan_route", lambda *a, **k: _fake_replan_payload(key=""))
    conv = _new_conv(client)

    data = client.post(
        f"/api/conversations/{conv['id']}/replan",
        json={"origin": "深圳湾公园", "destination": "海上世界"},
    ).json()
    assert data["has_geometry"] is False

    art = client.get(f"/api/artifacts/{data['artifact_id']}").json()
    assert art["payload"]["geometry_missing"] is True


def test_replan_surfaces_the_tool_error(client, monkeypatch):
    """地图侧失败（没 Key / 配额）要带上原因，不要一句"重新规划失败"。"""
    from agent_harness.tools import map as tool_map

    monkeypatch.setattr(
        tool_map,
        "plan_route",
        lambda *a, **k: json.dumps({"error": "MapError: no map API key configured"}),
    )
    conv = _new_conv(client)

    res = client.post(
        f"/api/conversations/{conv['id']}/replan",
        json={"origin": "A", "destination": "B"},
    )
    assert res.status_code == 502
    assert "no map API key" in res.json()["detail"]


def test_replan_is_scoped_to_the_owner(client):
    """别人的会话一律 404（不返回 403 —— 那会泄露"这个 id 存在"）。"""
    res = client.post(
        "/api/conversations/c_not_mine/replan",
        json={"origin": "A", "destination": "B"},
    )
    assert res.status_code == 404


# --------------------------------------------------------------------------- #
# 「用当前位置」：随消息带上的可选定位
# --------------------------------------------------------------------------- #


def test_ask_forwards_location_with_reverse_geocoded_label(client, monkeypatch):
    """点「用当前位置」发的那条消息：坐标翻成地名后交给 run，正文仍是原话。"""
    from app import mapview

    seen = {}
    monkeypatch.setattr(
        mapview,
        "reverse_point",
        lambda lat, lng: {"ok": True, "label": "南山区科技中一路"},
    )

    def fake_start(user_id, conversation_id, text, location=None):
        seen.update(text=text, location=location)
        return {"run_id": "r_loc", "user_message_id": "m_u", "assistant_message_id": "m_a"}

    monkeypatch.setattr(manager, "start", fake_start)
    conv = _new_conv(client)

    res = client.post(
        f"/api/conversations/{conv['id']}/messages",
        json={"text": "我在哪", "location": {"lat": 22.5345, "lng": 113.9381, "accuracy": 35}},
    )
    assert res.status_code == 202
    assert seen["text"] == "我在哪"
    assert seen["location"] == {
        "lat": 22.5345,
        "lng": 113.9381,
        "accuracy": 35.0,
        "label": "南山区科技中一路",
    }
    # 带位置发消息时，画像里的「当前位置」自动更新（我的页无需再单独点定位）
    profile = client.get("/api/me/profile").json()
    assert profile["current_place"] == "南山区科技中一路"
    assert abs(profile["current_lat"] - 22.5345) < 1e-6
    assert abs(profile["current_lng"] - 113.9381) < 1e-6
    assert profile["current_updated_at"] is not None


def test_ask_without_location_passes_none(client, monkeypatch):
    """不点按钮 = 旧行为，location 是 None。"""
    seen = {}

    def fake_start(user_id, conversation_id, text, location=None):
        seen.update(location=location)
        return {"run_id": "r_no", "user_message_id": "m_u", "assistant_message_id": "m_a"}

    monkeypatch.setattr(manager, "start", fake_start)
    conv = _new_conv(client)

    res = client.post(f"/api/conversations/{conv['id']}/messages", json={"text": "你好"})
    assert res.status_code == 202
    assert seen["location"] is None
    # 没带位置时不能凭空建「当前位置」
    assert client.get("/api/me/profile").json()["current_place"] is None


def test_ask_returns_friendly_503_when_thread_cannot_start(client, monkeypatch):
    """容器线程数到顶（2026-12-21 线上）→ 503 + 人话，而不是裸 500。"""
    def boom(*_args, **_kwargs):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(manager, "start", boom)
    conv = _new_conv(client)

    res = client.post(f"/api/conversations/{conv['id']}/messages", json={"text": "你好"})

    assert res.status_code == 503
    body = res.json()
    assert body["error"] == "busy"
    assert "再试" in body["message"]


def test_ask_thread_start_failure_marks_placeholder_error(client, monkeypatch):
    """线程起不来时除了 503，还要把刚写的空 running 占位收成 error。

    否则用户重发一次就多一对「问题 + 永远转圈的正在想一想」（2026-12-21 截图）。
    """
    import threading
    import types

    class BoomThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    # 只换 ``app.runs`` 这个模块命名空间里的 threading（真线程启动失败），
    # 不能全局改 threading.Thread.start —— 那样 TestClient/AnyIO 自己也起不了线程。
    fake_threading = types.SimpleNamespace(
        **{k: getattr(threading, k) for k in dir(threading) if not k.startswith("__")}
    )
    fake_threading.Thread = BoomThread
    monkeypatch.setattr("app.runs.threading", fake_threading)
    conv = _new_conv(client)

    res = client.post(
        f"/api/conversations/{conv['id']}/messages", json={"text": "漳州有什么好玩的"}
    )

    assert res.status_code == 503
    got = client.get(f"/api/conversations/{conv['id']}").json()
    assert [m["role"] for m in got["messages"]] == ["user", "assistant"]
    ai = got["messages"][-1]
    assert ai["status"] == "error"
    assert "can't start new thread" in (ai["meta"].get("error") or "")
    assert got["running"] is False

    manager._runs.clear()


def test_opening_settles_orphan_running_message_on_display(client):
    """库里残留的 running（线程没起来/进程重启）在读取时按中断展示，不转圈。"""
    conv = _new_conv(client)
    msg = store.append_message(
        conv["id"], "assistant", "", status="running", meta={"run_id": "r_old"}
    )

    pack = client.get(f"/api/conversations/{conv['id']}/opening").json()
    assert pack["conversation"]["running"] is False
    assert pack["conversation"]["messages"][-1]["status"] == "error"

    got = client.get(f"/api/conversations/{conv['id']}").json()
    assert got["messages"][-1]["status"] == "error"
    # 展示层兜底只改返回副本，不写库：库里仍是原状，由启动清理/跑完的 run 负责
    assert store.get_message("u_demo", msg["id"])["status"] == "running"


def test_startup_closes_messages_left_running_by_previous_process(tmp_path, monkeypatch):
    """进程重启后：上次留下的 running 孤儿在启动时统一收成 error。"""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    cfg = replace(AppConfig(), db_path=tmp_path / "stale.db", dev_auto_login=True)
    db.init_db(cfg)
    conv = store.create_conversation("u_demo")
    stale = store.append_message(conv["id"], "assistant", "", status="running")

    from app.api import create_app

    create_app(cfg)  # 模拟进程重启：启动清理在 create_app 里跑

    back = store.get_message("u_demo", stale["id"])
    assert back["status"] == "error"
    assert back["meta"]["interrupted"] is True
    manager._runs.clear()
    manager._harnesses.clear()


def test_ask_rejects_out_of_range_location(client):
    """脏坐标不流到逆地理和提示词里：模型层直接 422。"""
    conv = _new_conv(client)
    res = client.post(
        f"/api/conversations/{conv['id']}/messages",
        json={"text": "我在哪", "location": {"lat": 999, "lng": 113.9}},
    )
    assert res.status_code == 422


def test_ask_survives_reverse_geocode_failure(client, monkeypatch):
    """逆地理挂了也不能挡住消息：没地名就只带坐标。"""
    from app import mapview

    monkeypatch.setattr(mapview, "reverse_point", lambda lat, lng: {"ok": False, "reason": "no_key"})
    seen = {}

    def fake_start(user_id, conversation_id, text, location=None):
        seen.update(location=location)
        return {"run_id": "r_rev", "user_message_id": "m_u", "assistant_message_id": "m_a"}

    monkeypatch.setattr(manager, "start", fake_start)
    conv = _new_conv(client)

    res = client.post(
        f"/api/conversations/{conv['id']}/messages",
        json={"text": "附近有什么", "location": {"lat": 22.53, "lng": 113.94}},
    )
    assert res.status_code == 202
    assert seen["location"]["label"] == ""
    assert seen["location"]["lat"] == 22.53


# --------------------------------------------------------------------------- #
# 打开会话聚合接口 /opening（2026-12-15）
# --------------------------------------------------------------------------- #
#
# 为什么要有它：点开一个会话原来要串 6~7 轮 GET（每轮一个 RTT，跨境线路上
# 就是好几秒），而且 photos 产物被聊天区和右侧面板各拉了一遍。这里守两件事：
# 一次请求数据齐全、与旧接口同语义（最新一条各类、全部照片、最新一批路线）。


def test_opening_returns_everything_in_one_request(client):
    conv = _new_conv(client, "打开一次")
    msg = store.append_message(conv["id"], "user", "深圳怎么玩")
    store.add_artifact(
        conv["id"], msg["id"], "photos", {"photos": [{"url": "/assets/spots/a.jpg"}]}
    )
    store.add_artifact(conv["id"], msg["id"], "itinerary", {"itinerary": [{"day": 1}]})
    store.add_artifact(conv["id"], msg["id"], "route", {"from": {"name": "A"}, "segments": []})
    store.add_artifact(conv["id"], msg["id"], "route", {"from": {"name": "B"}, "segments": []})

    res = client.get(f"/api/conversations/{conv['id']}/opening")
    assert res.status_code == 200
    body = res.json()

    assert body["conversation"]["id"] == conv["id"]
    assert body["conversation"]["running"] is False
    assert [m["content"] for m in body["conversation"]["messages"]] == ["深圳怎么玩"]

    arts = body["artifacts"]
    assert len(arts["list"]) == 4
    assert "payload" not in arts["list"][0], "元数据列表不能带 payload"
    assert "photos" not in arts["latest"] and "route" not in arts["latest"]
    assert arts["latest"]["itinerary"]["payload"]["itinerary"][0]["day"] == 1
    assert arts["photos"][0]["payload"]["photos"][0]["url"] == "/assets/spots/a.jpg"
    # 同一条消息里的两段路线按工具调用顺序带回来
    assert [r["payload"]["from"]["name"] for r in arts["routes"]] == ["A", "B"]

    assert body["route_versions"][0]["message_id"] == msg["id"]
    assert body["route_versions"][0]["seg_count"] == 2

    assert body["itinerary_versions"][0]["artifact_id"] == arts["latest"]["itinerary"]["id"]

    # 预算版本：一条回复一版，opening 同时给版本表与最新一版完整预算
    bmsg = store.append_message(conv["id"], "assistant", "算一下预算")
    b1 = store.add_artifact(conv["id"], bmsg["id"], "budget", {"total": 3200, "breakdown": {"lodging": 900}})
    store.add_artifact(conv["id"], bmsg["id"], "budget", {"total": 2800, "breakdown": {"lodging": 700}})
    body3 = client.get(f"/api/conversations/{conv['id']}/opening").json()
    assert len(body3["budget_versions"]) == 1
    assert body3["budget_versions"][0]["message_id"] == bmsg["id"]
    assert body3["budget_versions"][0]["total"] == 2800
    assert body3["budget_versions"][0]["artifact_id"] != b1["id"]
    assert body3["artifacts"]["latest"]["budget"]["payload"]["total"] == 2800

    # 住宿表格：最新一版（同一消息的搜索+报价）进 artifacts.lodgings，并单独给版本表
    lmsg = store.append_message(conv["id"], "assistant", "附近酒店")
    store.add_artifact(conv["id"], lmsg["id"], "lodging", {
        "keyword": "酒店", "table_stage": "nearby", "results": [{"name": "A"}]})
    store.add_artifact(conv["id"], lmsg["id"], "lodging", {
        "keyword": "酒店", "table_stage": "quoted", "results": [{"name": "A"}]})
    body2 = client.get(f"/api/conversations/{conv['id']}/opening").json()
    assert "lodging" not in body2["artifacts"]["latest"]
    assert [a["payload"]["table_stage"] for a in body2["artifacts"]["lodgings"]] == [
        "nearby", "quoted"
    ]
    assert body2["stay_versions"][0]["message_id"] == lmsg["id"]


def test_opening_keeps_latest_itinerary_even_with_many_photos(client):
    """默认 50 条产物是全部 kind 共用的：图多了不能把最新行程挤出去。"""
    conv = _new_conv(client)
    m1 = store.append_message(conv["id"], "assistant", "旧行程")
    store.add_artifact(conv["id"], m1["id"], "itinerary", {"days": 1, "itinerary": [{"day": 1}]})
    m2 = store.append_message(conv["id"], "assistant", "新行程")
    newest = store.add_artifact(
        conv["id"], m2["id"], "itinerary", {"days": 1, "itinerary": [{"day": 1}]}
    )
    for _ in range(60):
        store.add_artifact(conv["id"], m2["id"], "photos", {"photos": []})

    body = client.get(f"/api/conversations/{conv['id']}/opening").json()
    arts = body["artifacts"]
    assert arts["latest"]["itinerary"]["id"] == newest["id"]
    assert [v["message_id"] for v in body["itinerary_versions"]] == [m1["id"], m2["id"]]


def test_opening_only_carries_the_latest_route_batch(client):
    """同一会话里先问 A 再问 B：只带最新那条回复的路线，别把两条拼成假线。"""
    conv = _new_conv(client)
    m1 = store.append_message(conv["id"], "user", "第一问")
    store.add_artifact(conv["id"], m1["id"], "route", {"from": {"name": "旧"}, "segments": []})
    m2 = store.append_message(conv["id"], "user", "第二问")
    store.add_artifact(conv["id"], m2["id"], "route", {"from": {"name": "新1"}, "segments": []})
    store.add_artifact(conv["id"], m2["id"], "route", {"from": {"name": "新2"}, "segments": []})

    arts = client.get(f"/api/conversations/{conv['id']}/opening").json()["artifacts"]
    assert [r["payload"]["from"]["name"] for r in arts["routes"]] == ["新1", "新2"]


def test_opening_carries_trains_of_the_same_reply(client):
    """与路线同一条回复里的车次产物要一起带给前端。

    2026-12-24 实测：模型只调了 search_train + plan_route，没调
    plan_intercity，路线页只剩市内段、高铁站之间没线。前端需要同轮车次
    把两个已出现的车站连起来（默认第一班车）。
    """
    conv = _new_conv(client)
    m1 = store.append_message(conv["id"], "user", "旧问")
    store.add_artifact(conv["id"], m1["id"], "route", {"from": {"name": "旧段"}, "segments": []})
    store.add_artifact(conv["id"], m1["id"], "trains", {"trains": [{"train_no": "OLD"}]})
    m2 = store.append_message(conv["id"], "user", "坪山去东莞")
    store.add_artifact(conv["id"], m2["id"], "trains", {"trains": [{"train_no": "D1"}]})
    store.add_artifact(conv["id"], m2["id"], "route", {"from": {"name": "市内1"}, "segments": []})
    store.add_artifact(conv["id"], m2["id"], "trains", {"trains": [{"train_no": "D2"}]})

    arts = client.get(f"/api/conversations/{conv['id']}/opening").json()["artifacts"]
    assert [r["payload"]["from"]["name"] for r in arts["routes"]] == ["市内1"]
    # 只带与路线同一条回复的两条车次，旧问那条不要，且按调用顺序排
    assert [t["payload"]["trains"][0]["train_no"] for t in arts["trains"]] == ["D1", "D2"]


def test_opening_limits_photos_to_twelve_latest(client):
    conv = _new_conv(client)
    for i in range(14):
        store.add_artifact(conv["id"], None, "photos", {"photos": [{"url": f"/assets/spots/{i}.jpg"}]})

    arts = client.get(f"/api/conversations/{conv['id']}/opening").json()["artifacts"]
    assert len(arts["photos"]) == 12


def test_opening_404_for_unknown_conversation(client):
    assert client.get("/api/conversations/c_nope/opening").status_code == 404


def test_get_artifacts_many_is_scoped_to_the_user(client):
    """批量取产物同样按 owner 过滤：别人的会话产物取不到。"""
    from app import auth

    other, _ = auth.register("other@example.com", "password123", "Other")
    conv = store.create_conversation(other["id"])
    art = store.add_artifact(conv["id"], None, "budget", {"total": 1})

    assert store.get_artifacts_many("u_demo", [art["id"]]) == {}
    got = store.get_artifacts_many(other["id"], [art["id"], "a_missing"])
    assert list(got) == [art["id"]]
    assert got[art["id"]]["payload"]["total"] == 1
    assert store.get_artifacts_many(other["id"], []) == {}


def test_run_finish_updates_budget_from_same_turn_suggestions(client):
    """一轮里先算预算、后查酒店/车次：落库前按同轮第一条建议真实价更新预算。"""
    import time

    from app.project import artifact_from_tool

    conv = _new_conv(client)
    msg = store.append_message(conv["id"], "assistant", "", status="running")
    budget_art = artifact_from_tool(
        "estimate_budget",
        json.dumps(
            {
                "destination": "杭州", "days": 3, "travelers": 2,
                "nights": 2, "rooms": 1,
                "breakdown": {
                    "lodging": 1560, "meals": 780, "local_transit": 270,
                    "tickets": 540, "intercity_roundtrip": 1800,
                },
                "total": 4950, "per_person": 2475, "notes": [],
            },
            ensure_ascii=False,
        ),
    )
    hotel_art = artifact_from_tool(
        "search_live_hotels",
        json.dumps(
            {
                "city": "杭州", "rooms": 1, "nights": 2,
                "hotels": [
                    {"name": "西湖边酒店", "price_per_night_cny": 468, "total_price_cny": 936}
                ],
            },
            ensure_ascii=False,
        ),
    )
    train_art = artifact_from_tool(
        "search_train",
        json.dumps(
            {
                "from": "深圳", "to": "杭州",
                "trains": [
                    {
                        "train_no": "G2930", "from_station": "深圳北",
                        "to_station": "杭州东", "prices": {"二等座": "￥538.5"},
                    }
                ],
            },
            ensure_ascii=False,
        ),
    )
    assert budget_art and hotel_art and train_art
    run = Run(
        run_id="r_budget",
        conversation_id=conv["id"],
        user_id="u_demo",
        assistant_message_id=msg["id"],
        artifacts=[budget_art, hotel_art, train_art],
    )
    manager._runs[conv["id"]] = run
    try:
        manager._finish(run, time.perf_counter(), "预算如下", "", "帮我做杭州三天旅游规划")
    finally:
        manager._runs.pop(conv["id"], None)

    saved = store.list_artifacts("u_demo", conv["id"], kind="budget")
    assert len(saved) == 1
    payload = store.get_artifact("u_demo", saved[0]["id"])["payload"]
    assert payload["breakdown"]["lodging"] == 936
    assert payload["breakdown"]["intercity_roundtrip"] == 2154
    assert payload["total"] == 936 + 780 + 270 + 540 + 2154
    assert [a["key"] for a in payload["adjustments"]] == ["lodging", "intercity_roundtrip"]
    assert store.list_budget_versions("u_demo", conv["id"])[0]["total"] == payload["total"]


def test_one_reply_can_fill_itinerary_route_stays_and_budget_pages(client):
    """「整个旅游规划」只发一条聊天：四页（流程/路线/住宿/预算）都有内容。"""
    from app.project import artifact_from_tool

    conv = _new_conv(client, "杭州三天整段规划")
    store.append_message(conv["id"], "user", "帮我做杭州三天整个旅游规划，出行住宿门票预算都算上")
    assistant = store.append_message(conv["id"], "assistant", "已经帮你做好完整规划", status="done")

    def add(tool, payload):
        art = artifact_from_tool(tool, json.dumps(payload, ensure_ascii=False))
        assert art is not None, tool
        store.add_artifact(
            conv["id"], assistant["id"], art["kind"], art["payload"], title=art["title"]
        )
        return art

    add(
        "plan_intercity",
        {
            "mode": "rail",
            "from": {"name": "深圳北站", "location": {"lat": 22.609, "lng": 114.029}},
            "to": {"name": "杭州东站", "location": {"lat": 30.29, "lng": 120.21}},
            "option": {
                "code": "G100", "depart": "08:00", "arrive": "15:00",
                "from_station": "深圳北", "to_station": "杭州东",
            },
        },
    )
    add(
        "search_train",
        {
            "from": "深圳", "to": "杭州",
            "trains": [{"train_no": "G100", "prices": {"二等座": "￥600"}}],
        },
    )
    add(
        "search_live_hotels",
        {
            "city": "杭州", "rooms": 1, "nights": 2, "is_live": True,
            "hotels": [
                {"name": "西湖边酒店", "price_per_night_cny": 450, "total_price_cny": 900}
            ],
        },
    )
    add(
        "search_nearby",
        {
            "keyword": "酒店",
            "center": {"name": "西湖", "location": {"lat": 30.25, "lng": 120.15}},
            "results": [{"name": "西湖边酒店", "address": "某路 1 号", "distance_meters": 200}],
        },
    )
    add(
        "plan_itinerary",
        {"destination": "杭州", "days": 3, "itinerary": [{"day": 1}], "weather": []},
    )
    add(
        "plan_route",
        {
            "mode": "walking",
            "from": {"name": "西湖", "location": {"lat": 30.25, "lng": 120.15}},
            "to": {"name": "灵隐寺", "location": {"lat": 30.24, "lng": 120.10}},
        },
    )
    add(
        "estimate_budget",
        {
            "destination": "杭州", "days": 3, "travelers": 2,
            "breakdown": {
                "lodging": 900, "meals": 780, "local_transit": 270,
                "tickets": 540, "intercity_roundtrip": 2400,
            },
            "total": 4890, "per_person": 2445, "notes": [],
        },
    )

    pack = client.get(f"/api/conversations/{conv['id']}/opening").json()
    arts = pack["artifacts"]
    assert pack["itinerary_versions"] and arts["latest"]["itinerary"]["payload"]["days"] == 3
    assert pack["route_versions"] and arts["routes"]
    assert pack["stay_versions"] and arts["lodgings"]
    assert arts["latest"]["stays"]["payload"]["hotels"][0]["name"] == "西湖边酒店"
    assert pack["budget_versions"] and arts["latest"]["budget"]["payload"]["breakdown"]
    assert arts["trains"]
